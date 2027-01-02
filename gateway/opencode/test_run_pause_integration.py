"""Isolated process-group checks and an installed loopback OpenCode scenario."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from io import BytesIO
import json
import os
import socket
from unittest.mock import patch
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from threading import Event
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
for entry in (ROOT, ROOT / "gateway", ROOT / "gateway" / "opencode"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from gateway.run_pause import (  # noqa: E402
    PAUSED, UNCERTAIN, OwnedProcess, RunBudget, RunSupervisor, serve_control,
)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class NativeEditWitnessTests(unittest.TestCase):
    def test_repeated_lines_cannot_move_a_witnessed_edit(self):
        from delivery_revision import derive_revision_digest
        from managed_dispatch import _matches_native_edits

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            path = root / "approved.txt"
            path.write_text("a\na\n")
            path.chmod(0o644)
            baseline = [derive_revision_digest(root, [path.name]), 0o644]
            receipt = "--- approved.txt\n+++ approved.txt\n@@ -1,1 +1,1 @@\n-a\n+b\n"
            effects = [("edit", receipt)]
            self.assertTrue(_matches_native_edits(path.name, "b\na\n", effects, baseline))
            self.assertFalse(_matches_native_edits(path.name, "a\nb\n", effects, baseline))

    def test_insertion_deletion_and_missing_terminal_newline(self):
        from managed_dispatch import _reverse_native_patch

        receipt = ("--- file\n+++ file\n@@ -0,0 +1,1 @@\n+first\n"
                   "@@ -2,2 +3,1 @@\n-deleted\n-last\n\\ No newline at end of file\n"
                   "+final\n\\ No newline at end of file\n")
        self.assertEqual(_reverse_native_patch("first\nkeep\nfinal", receipt), "keep\ndeleted\nlast")


class OwnedProcessIntegrationTests(unittest.TestCase):
    def spawn(self):
        code = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(60)'])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        self.addCleanup(self.cleanup, proc)
        descendant = int(proc.stdout.readline())
        return proc, descendant

    @staticmethod
    def cleanup(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
        proc.stdout.close()

    def test_bound_process_resumed_without_redundant_callback(self):
        clock = Clock()
        managed = RunSupervisor(clock, lambda _: False)
        run_id = managed.add("owner", "project", RunBudget(100, clock, 500))
        proc, descendant = self.spawn()
        managed.bind_process("owner", "project", run_id, OwnedProcess(proc.pid, proc.pid))
        self.assertEqual(managed.pause("owner", "project"), {run_id: PAUSED})
        rev = managed.revision("owner", "project", run_id)
        self.assertTrue(managed.resume("owner", "project", run_id, rev, (), 1, 600))
        self.assertEqual(OwnedProcess._state(descendant, proc.pid), "running")

    def test_supervisor_starts_binds_pauses_resumes_and_closes_child_group(self):
        clock = Clock()
        managed = RunSupervisor(clock, lambda _: False)
        run_id = managed.add("owner", "project", RunBudget(100, clock, 500))
        code = (
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(60)'])\n"
            "time.sleep(60)\n"
        )
        handle = managed.start_process(
            "owner", "project", run_id,
            [sys.executable, "-c", code], stdin=subprocess.DEVNULL,
        )
        try:
            time.sleep(0.1)
            self.assertEqual(
                managed.pause("owner", "project"), {run_id: PAUSED})
            self.assertEqual(OwnedProcess._state(handle.pid, handle.pid), "stopped")
            rev = managed.revision("owner", "project", run_id)
            self.assertTrue(managed.resume(
                "owner", "project", run_id, rev, (), 1, 600))
            self.assertEqual(OwnedProcess._state(handle.pid, handle.pid), "running")
            with self.assertRaises(ValueError):
                managed.start_process("owner", "project", run_id, ["fixture"])
        finally:
            self.assertTrue(managed.close_process("owner", "project", run_id))
        self.assertIsNotNone(handle.poll())
        self.assertFalse(managed.close_process("owner", "project", run_id))

    def test_exited_leader_anchors_live_descendant_through_pause_and_drain(self):
        clock = Clock()
        supervisor = RunSupervisor(clock, lambda _: False)
        scope = ("owner", "project")
        run = supervisor.add(*scope, RunBudget(10, clock, 500))

        def await_witness(read):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if result := read():
                    return result
                time.sleep(.02)
            self.fail("unreaped leader or descendant witness unavailable")

        code = """
import os, sys, time
from pathlib import Path
pid = os.fork()
if pid:
    Path(sys.argv[1]).write_text(str(pid))
    os._exit(0)
while not Path(sys.argv[2]).exists():
    with Path(sys.argv[3]).open("ab") as marker:
        marker.write(b".")
    time.sleep(.02)
os._exit(0)
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity, release, beats = (root / path for path in ("identity", "release", "beats"))
            handle = supervisor.start_process(
                *scope, run, [sys.executable, "-B", "-c", code, *map(str, (identity, release, beats))],
            )
            try:
                descendant = int(await_witness(lambda: identity.exists() and identity.read_text()))
                await_witness(lambda: (
                    (OwnedProcess._rows() or {}).get(handle.pid, ("", "", ""))[1].startswith("Z")
                    and beats.exists()
                ))
                self.assertFalse(supervisor.process_drained(*scope, run))
                self.assertIsNone(handle.returncode)
                self.assertEqual(supervisor.pause(*scope, run), {run: PAUSED})
                self.assertEqual(OwnedProcess._state(descendant, handle.pid), "stopped")
                count = beats.stat().st_size
                time.sleep(.09)
                self.assertEqual(beats.stat().st_size, count)
                self.assertTrue(supervisor.resume(
                    *scope, run, supervisor.revision(*scope, run), (), 1, 500,
                ))
                await_witness(lambda: beats.stat().st_size > count)
                release.touch()
                await_witness(lambda: supervisor.process_drained(*scope, run))
                self.assertIsNone(handle.returncode)
            finally:
                self.assertTrue(supervisor.close_process(*scope, run, force=True))
            self.assertEqual(handle.returncode, 0)
            self.assertIsNone(OwnedProcess._state(descendant, handle.pid))

    def test_verified_group_descendants_and_restart(self):
        proc, descendant = self.spawn()
        owned = OwnedProcess(proc.pid, proc.pid)
        self.assertEqual(owned.stop(), True)
        self.assertEqual(OwnedProcess._state(proc.pid, proc.pid), "stopped")
        self.assertEqual(OwnedProcess._state(descendant, proc.pid), "stopped")
        reopened = OwnedProcess(proc.pid, proc.pid, expected_start=owned.expected_start)
        self.assertEqual(reopened.resume(), True)
        self.assertEqual(OwnedProcess._state(descendant, proc.pid), "running")
        with self.assertRaises(ValueError):
            OwnedProcess(proc.pid, proc.pid, expected_start="not-the-recorded-start")

    def test_supervisor_requires_bound_acknowledgment_and_persists_handler_need(self):
        clock = Clock()
        managed = RunSupervisor(clock, lambda _: False, local_resume=lambda _: False)
        run_id = managed.add("owner", "project", RunBudget(100, clock, 500))
        proc, _ = self.spawn()
        managed.bind_process("owner", "project", run_id, OwnedProcess(proc.pid, proc.pid))
        self.assertEqual(managed.pause("owner", "project"), {run_id: PAUSED})
        with tempfile.TemporaryDirectory() as directory:
            managed.save_checkpoint(directory, "owner", "project")
            restored = RunSupervisor(clock, lambda _: False)
            restored.load_checkpoint(directory, "owner", "project")
            restored.reconcile("owner", "project", run_id)
            revision = restored.revision("owner", "project", run_id)
            self.assertFalse(restored.resume(
                "owner", "project", run_id, revision, (), 1, 600))
            self.assertEqual(
                restored.summary("owner", "project")["runs"][0]["state"], PAUSED)

    def test_live_control_with_descendant_heartbeats_and_lost_remote_ack(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, ExitStack() as jobs:
            root = Path(directory)
            supervisor = RunSupervisor(clock, lambda _: False, checkpoint_directory=root)
            scope = ("owner", directory)
            # Each heartbeat runs in a real descendant; the provider runs in its own group.
            code = "import time,sys\nwhile True:\n with open(sys.argv[1], 'ab') as f: f.write(b'.')\n time.sleep(.03)"
            leader = "import subprocess,sys; subprocess.Popen(sys.argv[1:]).wait()"

            def start(owner, name, **options):
                path = root / name
                run = supervisor.add(owner, directory, RunBudget(1500 if name == "local" else 60000, clock, 500),
                                     remote=bool(options))
                supervisor.start_process(owner, directory, run,
                                         [sys.executable, "-c", leader, sys.executable,
                                          "-c", code, str(path)], **options)
                return run, path

            def count(path):
                return path.stat().st_size if path.exists() else 0

            def advances(path):
                before = count(path)
                until = time.monotonic() + 5
                while count(path) == before and time.monotonic() < until:
                    time.sleep(.02)
                self.assertGreater(count(path), before)

            with patch.object(OwnedProcess, "resume", autospec=True,
                              side_effect=OwnedProcess.resume) as resumed:
                provider, provider_path = start("provider", "provider")
                jobs.callback(supervisor.close_process, "provider", directory, provider)
                local, local_path = start("owner", "local")
                jobs.callback(supervisor.close_process, *scope, local)
                remote, remote_path = start("owner", "remote", remote_send=lambda *_: True,
                                            remote_status=lambda *_: "running" if count(provider_path) else None)
                jobs.callback(supervisor.close_process, *scope, remote)
                effects = []
                supervisor.run_step(*scope, local, "edit", effects.append, effectful=True)
                for path in (provider_path, local_path, remote_path):
                    advances(path)
                clock.now += 100
                grant = [(), 1, 500]
                with serve_control(supervisor, root, *scope, lambda _: grant) as endpoint:
                    def request(action, run_id=None, revision=None):
                        with socket.socket(socket.AF_UNIX) as connection:
                            connection.settimeout(5)
                            connection.connect(endpoint)
                            connection.sendall((json.dumps(dict(action=action, project=directory,
                                                                run_id=run_id, revision=revision)) + "\n").encode())
                            with connection.makefile() as reply:
                                return json.loads(reply.readline())

                    paused = request("pause", local)["summary"]["runs"][0]
                    self.assertEqual(paused["state"], PAUSED)
                    self.assertEqual(paused["completed_steps"], 1)
                    snapshot = count(local_path)
                    for _ in range(2):
                        advances(remote_path)
                        self.assertEqual(count(local_path), snapshot)
                    clock.now += 13 * 3600
                    self.assertEqual(request("status")["summary"]["runs"][0], paused)
                    self.assertIn("error", request("resume", local, paused["revision"]))
                    grant[2] = clock.now + 600
                    self.assertIn("summary", request("resume", local, paused["revision"]))
                    self.assertIn("error", request("resume", local, paused["revision"]))
                    resumed.assert_called_once()
                    advances(local_path)
                    self.assertFalse(supervisor.run_step(*scope, local, "edit", effects.append,
                                                         effectful=True))
                    self.assertEqual(len(effects), 1)
                    rows = request("pause")["summary"]["runs"]
                    self.assertEqual([row["state"] for row in rows], [PAUSED, UNCERTAIN])
                    snapshot = count(remote_path)
                    for _ in range(2):
                        advances(provider_path)
                        self.assertEqual(count(remote_path), snapshot)
                    self.assertIn("error", request("resume", remote, rows[1]["revision"]))
                    self.assertFalse(supervisor.reconcile(*scope, remote))

    def test_remote_pause_and_resume_require_explicit_acknowledgment(self):
        clock = Clock()
        calls = []

        def send(action, pid, start, owner):
            calls.append((action, pid, start, owner))
            return action == "pause"

        proc, _ = self.spawn()
        remote = OwnedProcess(
            proc.pid, proc.pid, owner_id="owner", remote_send=send,
            remote_status=lambda *_: "stopped")
        supervisor = RunSupervisor(clock, lambda _: False)
        run_id = supervisor.add(
            "owner", "project", RunBudget(100, clock, 500), (), remote=True)
        supervisor.bind_process("owner", "project", run_id, remote)
        self.assertEqual(
            supervisor.pause("owner", "project"), {run_id: PAUSED})
        self.assertEqual(
            supervisor.pause("owner", "project"), {run_id: PAUSED})
        self.assertEqual(
            calls, [("pause", proc.pid, remote.expected_start, "owner")])
        self.assertEqual(
            supervisor.summary("owner", "project")["runs"][0]["state"], PAUSED)
        rev = supervisor.revision("owner", "project", run_id)
        # Pause was acknowledged, but resume is not: never send it twice and
        # treat the run as uncertain until reconciliation.
        self.assertFalse(supervisor.resume(
            "owner", "project", run_id, rev, (), 1, 600))
        self.assertEqual(
            calls[1:], [("resume", proc.pid, remote.expected_start, "owner")])
        self.assertEqual(
            supervisor.summary("owner", "project")["runs"][0]["state"], UNCERTAIN)
        self.assertFalse(supervisor.resume(
            "owner", "project", run_id,
            supervisor.revision("owner", "project", run_id), (), 2, 700))
        self.assertEqual(len(calls), 2)

    def test_missing_remote_acknowledgment_is_uncertain_without_replay(self):
        calls = []

        def send(action, pid, start, owner):
            calls.append((action, pid, start, owner))
            return False

        proc, _ = self.spawn()
        remote = OwnedProcess(proc.pid, proc.pid, owner_id="owner", remote_send=send)
        self.assertFalse(remote.send_remote("pause", "owner"))
        self.assertEqual(len(calls), 1)
        self.assertFalse(remote.send_remote("resume", "other"))
        self.assertEqual(len(calls), 1)
        clock = Clock()
        supervisor = RunSupervisor(clock, lambda _: True)
        run_id = supervisor.add(
            "owner", "project", RunBudget(100, clock, 500), (), remote=True)
        self.assertEqual(supervisor.pause("owner", "project"), {run_id: UNCERTAIN})
        self.assertEqual(supervisor.pause("owner", "project"), {run_id: UNCERTAIN})
        self.assertEqual(len(calls), 1)


class ManagedDispatchIntegrationTests(unittest.TestCase):
    def test_native_command_reconciles_uncertain_provider_before_resuming(self):
        from managed_dispatch import ManagedDispatch

        clock = Clock()
        provider_acks = False
        with tempfile.TemporaryDirectory(prefix="oc507-", dir="/tmp") as directory:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            subprocess.run(["git", "init", "-qb", "main"], cwd=project, check=True)
            target = project / "source"
            target.write_text("approved")
            subprocess.run(["git", "add", "source"], cwd=project, check=True)
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                            "commit", "-qm", "Initial"], cwd=project, check=True)
            runtime = ManagedDispatch(
                project, root / "run-pause.sock", clock=clock, wall_clock=clock,
                provider_idle=lambda *_: provider_acks,
            )
            item = {"id": "fixture", "reads": ["source"], "writes": [], "criteria": ["done"]}
            started = root / "started"
            release = root / "release"
            effects = root / "effects"
            code = (
                "from pathlib import Path\nimport sys, time\n"
                "Path(sys.argv[1]).touch()\n"
                "while not Path(sys.argv[2]).exists(): time.sleep(.02)\n"
                "with Path(sys.argv[3]).open('a') as out: out.write('effect\\n')\n"
                "print('finished')"
            )
            command = [sys.executable, "-B", "-c", code, str(started), str(release), str(effects)]

            def control(action, run_id=None, revision=None):
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(5)
                    client.connect(str(root / "run-pause.sock"))
                    packet = dict(action=action, project=str(project), run_id=run_id, revision=revision)
                    client.sendall((json.dumps(packet) + "\n").encode())
                    with client.makefile() as reply:
                        return json.loads(reply.readline())

            def result(action="status", run_id=None, revision=None):
                return control(action, run_id, revision)["summary"]["runs"][0]

            with runtime.listen(), ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(runtime.run, item, "worker", command, project,
                                     os.environ, 1500, lambda completed: completed.stdout.strip())
                try:
                    until = time.monotonic() + 5
                    while not started.exists() and time.monotonic() < until:
                        time.sleep(.01)
                    self.assertTrue(started.exists())
                    ident = result()["run_id"]
                    self.assertEqual(result("pause", ident)["state"], UNCERTAIN)
                    self.assertEqual(result("reconcile", ident)["recovery"], "verify_remote_stop")
                    revision = result()["revision"]
                    self.assertIn("error", control("resume", ident, revision))
                    self.assertFalse(effects.exists())
                    provider_acks = True
                    self.assertEqual(result("reconcile", ident)["state"], PAUSED)
                    paused = result()
                    clock.now += 13 * 3600
                    self.assertEqual(result(), paused)
                    target.write_text("changed while paused")
                    self.assertIn("error", control("resume", ident, paused["revision"]))
                    target.write_text("approved")
                    self.assertEqual(result("resume", ident, paused["revision"])["state"], "active")
                    self.assertIn("error", control("resume", ident, paused["revision"]))
                    release.touch()
                    self.assertEqual(future.result(timeout=5), "finished")
                    self.assertEqual(result()["state"], "completed")
                    self.assertEqual(effects.read_text(), "effect\n")
                finally:
                    runtime.cancelled.set()
                    release.touch()


    def test_empty_scope_hold_and_overnight_approval_expiry_without_rejection(self):
        from managed_dispatch import ManagedDispatch
        from test_gsd_waves_integration import fixture_git

        clock, wall = Clock(), Clock()
        with tempfile.TemporaryDirectory(prefix="oc507-approval-", dir="/tmp") as directory:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            fixture_git(project, os.environ, "init", "-b", "main")
            (project / "source").write_text("verified source", encoding="utf-8")
            fixture_git(project, os.environ, "add", "source")
            fixture_git(project, os.environ, "commit", "-m", "Fixture baseline")
            endpoint = str(root / "run-pause.sock")
            runtime = ManagedDispatch(project, endpoint, clock=clock, wall_clock=wall)
            item = {"id": "fixture", "reads": ["source"], "writes": [], "criteria": ["source is verified"]}
            began, old_answer = Event(), Event()
            calls = []

            def action():
                calls.append(wall.now)
                if len(calls) == 1:
                    began.set()
                    if not old_answer.wait(5):
                        raise AssertionError("first form did not receive a fixture answer")
                return "accepted"

            def request(action, **fields):
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(4)
                    sock.connect(endpoint)
                    packet = {"action": action, "project": str(project), **fields}
                    sock.sendall((json.dumps(packet) + "\n").encode())
                    with sock.makefile() as reply:
                        return json.loads(reply.readline())

            with runtime.listen(), ThreadPoolExecutor(max_workers=1) as pool:
                hold = request("pause")["summary"]["hold"]
                future = pool.submit(runtime.approval, item, "verified observation", action)
                try:
                    self.assertFalse(began.wait(.12))
                    self.assertEqual(request("status")["summary"]["runs"], [])
                    self.assertIn("error", request("resume-all", revision=hold["revision"] - 1))
                    self.assertFalse(began.is_set())
                    released = request("resume-all", revision=hold["revision"])["summary"]["hold"]
                    self.assertFalse(released["held"])
                    self.assertTrue(began.wait(4))
                    row = request("status")["summary"]["runs"][0]
                    ident = row["run_id"]
                    paused = request("pause", run_id=ident)["summary"]["runs"][0]
                    self.assertEqual(paused["state"], PAUSED)
                    self.assertEqual(paused["approval"]["state"], "pending")
                    wall.now += 13 * 3600
                    clock.now += 13 * 3600
                    old_answer.set()
                    expired = request("status")["summary"]["runs"][0]
                    self.assertEqual(expired["state"], PAUSED)
                    self.assertEqual(expired["approval"]["state"], "expired")
                    self.assertEqual(expired["remaining"], paused["remaining"])
                    self.assertEqual(calls, [100.0])
                    self.assertFalse(future.done())
                    resumed = request("resume", run_id=ident, revision=expired["revision"])
                    self.assertIn("summary", resumed)
                    self.assertEqual(future.result(timeout=5), "accepted")
                    self.assertEqual(calls, [100.0, wall.now])
                    completed = request("status")["summary"]["runs"]
                    self.assertEqual(len(completed), 1)
                    self.assertEqual(completed[0]["state"], "completed")
                    self.assertEqual(completed[0]["completed_steps"], 1)
                    self.assertEqual((project / "source").read_text(), "verified source")
                finally:
                    runtime.cancelled.set()
                    old_answer.set()

    def test_dispatcher_restart_reopens_verified_approval_without_replaying_tasks(self):
        self._verify_restarted_approval(registered=True)

    def test_dispatcher_restart_after_verification_before_approval_registration(self):
        self._verify_restarted_approval(registered=False)

    def _verify_restarted_approval(self, *, registered):
        from test_gsd_waves_integration import fixture_git

        with tempfile.TemporaryDirectory(prefix="oc507-restart-", dir="/tmp") as directory:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            env = {**os.environ, "OPENCODE_RUN_PAUSE_SOCKET": str(root / "run-pause.sock")}
            env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "gateway/opencode"), str(ROOT / "gateway")])
            fixture_git(project, env, "init", "-b", "main")
            (project / "source").write_text("original", encoding="utf-8")
            fixture_git(project, env, "add", "source")
            fixture_git(project, env, "commit", "-m", "Fixture baseline")
            head = fixture_git(project, env, "rev-parse", "HEAD")
            script = root / "owner.py"
            script.write_text(
                """
import json
from pathlib import Path
import pwd
import sys
import os
import dispatch

root = Path(sys.argv[1])
project = root / "project"
log = root / "effects"

def mark(effect):
    with log.open("a") as output:
        output.write(effect + "\\n")

def execute(_project, item, *_args, **kwargs):
    mark("edit")
    (project / "source").write_text("changed")
    return item, "changed the scoped file"

def verify(_project, _item, criteria, _alias):
    mark("verify")
    return json.dumps({"checks": [
        {"index": n, "status": "passed", "observation": "verified bytes"}
        for n, _ in enumerate(criteria)
    ]})

def gate(_item, evidence):
    mark("approval")
    (root / ("approval-" + sys.argv[3])).write_text(evidence)
    return sys.stdin.readline().strip()

dispatch._preflight = lambda _: None
dispatch._execute, dispatch._verify, dispatch._gate = execute, verify, gate
if sys.argv[3] == "before-form":
    dispatch.ManagedDispatch.approval = lambda *_args, **_kwargs: os._exit(73)
plan = {"phases": [{"id": "phase", "tasks": [{
    "id": "fixture", "objective": "edit source", "writes": ["source"],
    "checks": ["source has the new content"], "source_requirements": ["Edit the scoped file"],
}]}]}
raise SystemExit(dispatch.orchestrate_approved_plan(
    "edit source", ["source"], plan, project=project, state_dir=str(root / "state"),
    owner=pwd.getpwuid(os.getuid()).pw_name, authorized=True, branch="main", head=sys.argv[2],
))
""", encoding="utf-8",
            )

            def start(label):
                return subprocess.Popen(
                    [sys.executable, "-B", str(script), str(root), head, label],
                    env=env, cwd=project, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True,
                )

            def request(action, **fields):
                try:
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.settimeout(4)
                        sock.connect(env["OPENCODE_RUN_PAUSE_SOCKET"])
                        packet = {"action": action, "project": str(project), **fields}
                        sock.sendall((json.dumps(packet) + "\n").encode())
                        with sock.makefile() as reply:
                            return json.loads(reply.readline())
                except (FileNotFoundError, ConnectionRefusedError):
                    return {}

            def await_value(process, observe):
                stop = time.monotonic() + 12
                while time.monotonic() < stop and process.poll() is None:
                    if value := observe():
                        return value
                    time.sleep(.04)
                if process.poll() is not None:
                    self.fail(process.communicate()[1])
                self.fail("owned approval observation timed out")

            def approval_row(state):
                return next((row for row in request("status").get("summary", {}).get("runs", [])
                             if row.get("phase") == "approval" and row["state"] == state), None)

            first = start("first" if registered else "before-form")
            paused = None
            try:
                if registered:
                    await_value(first, lambda: (root / "approval-first").exists())
                    row = await_value(first, lambda: approval_row("active"))
                    paused = request("pause", run_id=row["run_id"])["summary"]["runs"][0]
                    self.assertEqual(paused["state"], PAUSED)
                else:
                    _, error = first.communicate(timeout=12)
                    self.assertEqual(first.returncode, 73, error)
            finally:
                if first.poll() is None:
                    first.kill()
                    first.communicate(timeout=5)

            second = start("second")
            try:
                restored = await_value(second, lambda: (
                    candidate if (candidate := approval_row(PAUSED))
                    and (paused is None or candidate["revision"] > paused["revision"]) else None
                ))
                run_id = restored["run_id"]
                self.assertFalse((root / "approval-second").exists())
                if paused is not None:
                    self.assertEqual(run_id, paused["run_id"])
                    self.assertEqual(restored["remaining"], paused["remaining"])
                    self.assertIn("error", request("resume", run_id=run_id, revision=paused["revision"]))
                self.assertIn("summary", request("resume", run_id=run_id, revision=restored["revision"]))
                await_value(second, lambda: (root / "approval-second").exists())
                self.assertIn("Restored verification", (root / "approval-second").read_text())
                stdout, stderr = second.communicate("accepted\n", timeout=12)
                self.assertEqual(second.returncode, 0, stderr)
                self.assertIn("accepted: fixture", stdout)
                expected = ["edit", "verify", "approval"]
                if registered:
                    expected.append("approval")
                self.assertEqual((root / "effects").read_text().splitlines(), expected)
            finally:
                if second.poll() is None:
                    second.kill()
                    second.communicate(timeout=5)


def native_control_scenario(binary):
    """Pause a real GSD delivery at its verified operator checkpoint from another TUI."""
    from test_cli_ux import gateway_session
    from test_decision_review_integration import find, poll
    from test_gsd_waves_integration import (
        APPROVED_PROMPT, GSDWaveProvider, PLAN, PtyClient, configure_orchestrator,
        drive_orchestrator, fixture_git, orchestrator_server, pending_form,
        prepare_fixture, reset_provider,
    )

    class NoControlProvider(GSDWaveProvider):
        forwarded_controls = []

        def do_POST(self):
            source = self.rfile
            body = source.read(int(self.headers.get("Content-Length", "0")))
            if b"/owned-run " in body:
                self.forwarded_controls.append(self.path)
            self.rfile = BytesIO(body)
            try:
                return super().do_POST()
            finally:
                self.rfile = source

    reset_provider()
    plan = deepcopy(PLAN)
    plan["phases"] = plan["phases"][:1]
    plan["phases"][0]["tasks"] = plan["phases"][0]["tasks"][:2]
    approved = {"src/input.txt", "src/alpha.txt", "src/beta.txt"}
    with gateway_session(NoControlProvider) as fixture, tempfile.TemporaryDirectory(
        prefix="oc507-", dir="/tmp",
    ) as directory:
        root = Path(directory).resolve()
        project, env, _ = prepare_fixture(fixture, root, binary)
        fixture_git(project, env, "init", "-b", "main")
        fixture_git(project, env, "add", ".")
        fixture_git(project, env, "commit", "-m", "Disposable pause scope")
        env.update(OPENCODE_RUN_PAUSE_SOCKET=str(root / "run-pause.sock"),
                   TERM="xterm-256color", LANG="en_US.UTF-8")
        configure_orchestrator(fixture, root, env, {
            "objective": APPROVED_PROMPT, "approved": sorted(approved), "plan": plan,
            "recovery": {"stateDir": str(root / "recovery"), "profile": "work"},
        })

        def status():
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(str(root / "run-pause.sock"))
                request = {"action": "status", "project": str(project)}
                client.sendall((json.dumps(request) + "\n").encode())
                with client.makefile() as reply:
                    return json.loads(reply.readline())["summary"]["runs"]

        with orchestrator_server(binary, project, env, root / "server.log") as (api, address):
            def session(title):
                return poll(lambda: find(api("/api/session", {"title": title}), "ses_"))

            delivery = session("Pause fixture delivery")
            control = session("Pause fixture control")
            ref = "/api/session/" + delivery
            api(ref + "/prompt", {"text": APPROVED_PROMPT})
            poll(lambda: pending_form(api, ref, set()), seconds=90)
            baseline = status()
            approval = next(row for row in baseline if row.get("phase") == "approval")
            assert approval["state"] == "active", baseline
            for phase in ("worker", "verification"):
                assert any(row.get("phase") == phase and row["state"] == "completed"
                           for row in baseline), baseline
            client = PtyClient([str(binary), "--server", address, "--session", control], project, env)
            try:
                assert client.wait_rendered(lambda text: "Pause fixture control" in text, 25)
                def send(command, expected):
                    before = len(client.visible())
                    client.submit(command)
                    assert client.wait(lambda visible: "Owned run control" in visible[before:]
                                       and expected in visible[before:], 15), client.rendered()

                run_id = approval["run_id"]
                send("/owned-run pause " + run_id, "paused")
                paused = next(row for row in status() if row["run_id"] == run_id)
                before = list(GSDWaveProvider.delivery_calls)
                assert paused["state"] == PAUSED, paused
                send("/owned-run status", "paused")
                assert next(row for row in status() if row["run_id"] == run_id) == paused
                send(f"/owned-run resume {run_id} {approval['revision']}", "resume rejected")
                send("/owned-run resume-all 0", "scope resume rejected")
                send(f"/owned-run resume {run_id} {paused['revision']}", "active")
                assert next(row for row in status() if row["run_id"] == run_id)["state"] == "active"
                assert GSDWaveProvider.delivery_calls == before
            finally:
                client.close()
            answered = drive_orchestrator(api, ref, lambda: bool(GSDWaveProvider.orchestrator_result))
            assert len(answered) == 2, answered
            assert GSDWaveProvider.delivery_calls == before
            assert len(GSDWaveProvider.delivery_calls) == 2
            assert not NoControlProvider.forwarded_controls
    print("RUN_PAUSE_NATIVE worker and verifier completed; selected TUI pause, frozen budget, stale resume refusal, resume and no repeated delivery", flush=True)


def installed_client_version(binary):
    with tempfile.TemporaryDirectory(prefix="oc507-version-") as directory:
        env = {**os.environ, "HOME": directory}
        for key in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
            env[key] = directory
        version = subprocess.run([binary, "--version"], capture_output=True, text=True,
                                 timeout=15, check=True, env=env).stdout.strip()
    if not version:
        raise AssertionError("installed client did not report a version")
    print(f"OpenCode CLI: {version}", flush=True)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--binary")
    restart_cases = ("worker", "edited-worker", "patched-worker", "verification", "lost-response", "cancelled-worker")
    parser.add_argument("--restart-native-only", choices=restart_cases)
    args, unittest_args = parser.parse_known_args()
    if args.binary:
        installed_client_version(args.binary)
        from owned_native_acceptance import run_scenario
        binary = Path(args.binary).resolve(strict=True)
        if args.restart_native_only:
            run_scenario(binary, args.restart_native_only)
            raise SystemExit(0)
        native_control_scenario(binary)
        for phase in restart_cases:
            run_scenario(binary, phase)
    unittest.main(argv=[sys.argv[0], *unittest_args])
