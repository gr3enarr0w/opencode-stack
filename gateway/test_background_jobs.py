from contextlib import nullcontext, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import pty
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import background_jobs

from opencode.test_background_jobs_integration import (
    PTY_PREFIX, TIMEOUT_CALL_ID, WORKER, disposable_pty_worker, disposable_replay_for_owner,
    inventory, manual_replay_baseline, manual_timeout, manual_timeout_reconnected, manual_tui, process,
    pty_read_until, pty_receipt, replay_matches, supervised_scenario, timeout_tool_result, worker_status,
)

SCRIPT = Path(__file__).with_name("background_jobs.py").resolve()


class NativeInventoryTests(unittest.TestCase):
    def test_inventory_checks_documented_experimental_job_list(self):
        api = Mock()
        api.request.return_value = (404, None)
        with redirect_stdout(io.StringIO()):
            inventory(api)
        api.request.assert_any_call("/api/experimental/job")

LONG_WORKER = r'''
import pathlib, sys, time
path = pathlib.Path(sys.argv[1])
starts = path.parent / (path.name + ".starts")
with starts.open("a") as stream:
    stream.write("start\n")
print("442-SUPERVISED-RECENT-" + path.name, flush=True)
heartbeat = path.parent / (path.name + ".heartbeat")
for tick in range(400):
    heartbeat.write_text(str(tick))
    time.sleep(.05)
'''

IGNORE_TERM_WORKER = r'''
import pathlib, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
path = pathlib.Path(sys.argv[1])
starts = path.parent / (path.name + ".starts")
with starts.open("a") as stream:
    stream.write("start\n")
print("442-IGNORE-TERM-RECENT", flush=True)
heartbeat = path.parent / (path.name + ".heartbeat")
for tick in range(400):
    heartbeat.write_text(str(tick))
    time.sleep(.05)
'''

QUICK_WORKER = r'''
import pathlib, sys
path = pathlib.Path(sys.argv[1])
starts = path.parent / (path.name + ".starts")
with starts.open("a") as stream:
    stream.write("start\n")
print("442-QUICK-RECENT", flush=True)
'''

FAILING_WORKER = QUICK_WORKER + "raise SystemExit(7)\n"

PTY_WORKER = r'''
import pathlib, sys, time
path = pathlib.Path(sys.argv[1])
with path.with_name(path.name + ".starts").open("a") as stream:
    stream.write("start\n")
print("442-PTY-RECENT-" + path.name, flush=True)
if path.name.startswith("pty-input"):
    line = sys.stdin.readline().strip()
    path.parent.joinpath(path.name + ".received").write_text(line)
    print("442-PTY-RECEIPT:" + line, flush=True)
for tick in range(400):
    time.sleep(.05)
'''


class BackgroundJobsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = self.root / "state"
        self.owner = "ses_fixture_build_owner"
        self.other_owner = "ses_fixture_other_owner"
        self.jobs = []
        self.addCleanup(self.cleanup_jobs)

    def cleanup_jobs(self):
        seen = set()
        for owner, job in reversed(self.jobs):
            if (owner, job) in seen:
                continue
            seen.add((owner, job))
            try:
                self.cli("cancel", "--owner", owner, "--job", job, "--grace", "0.2",
                         ok=False, timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass

    def cli(self, *args, ok=True, cwd=None, timeout=15):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--state-dir", str(self.state), *map(str, args)],
            cwd=str(cwd or self.root), capture_output=True, text=True, timeout=timeout,
        )
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def start(self, owner, source, name, *extra):
        result = self.cli(
            "start", "--owner", owner, "--label", name, *extra,
            "--", sys.executable, "-c", source, self.root / name,
        )
        row = json.loads(result.stdout)
        self.jobs.append((owner, row["job"]))
        return row

    def start_long(self, owner, name, *extra):
        return self.start(owner, LONG_WORKER, name, *extra)

    def status(self, owner, job, ok=True):
        result = self.cli("status", "--owner", owner, "--job", job, ok=ok)
        return json.loads(result.stdout) if ok else result

    def output(self, owner, job, tail=None):
        args = ["output", "--owner", owner, "--job", job]
        if tail is not None:
            args += ["--tail", str(tail)]
        return json.loads(self.cli(*args).stdout)

    def wait_for(self, predicate, message, seconds=8):
        deadline = time.monotonic() + seconds
        last = None
        while time.monotonic() < deadline:
            last = predicate()
            if last:
                return last
            time.sleep(.05)
        self.fail(f"{message}; last={last!r}")

    def wait_status(self, owner, job, check, message, seconds=8):
        def sample():
            row = self.status(owner, job)
            return row if check(row) else None

        return self.wait_for(sample, message, seconds)

    def wait_heartbeat(self, name, *, after=None, seconds=6):
        path = self.root / f"{name}.heartbeat"

        def sample():
            try:
                value = int(path.read_text())
            except (ValueError, FileNotFoundError):
                return None
            if after is not None and value <= after:
                return None
            return value

        return self.wait_for(sample, f"heartbeat did not advance for {name}", seconds)

    def start_count(self, name):
        path = self.root / f"{name}.starts"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def test_native_timeout_requires_a_correlated_tool_result(self):
        marker = "Command aborted after exceeding timeout"
        self.assertFalse(timeout_tool_result([
            {"role": "assistant", "content": marker},
            {"role": "tool", "tool_call_id": "call_other", "content": marker},
            {"role": "tool", "tool_call_id": TIMEOUT_CALL_ID, "content": "Permission denied"},
        ]))
        self.assertTrue(timeout_tool_result([
            {"role": "tool", "tool_call_id": TIMEOUT_CALL_ID,
             "content": [{"type": "text", "text": marker}]},
        ]))

    def test_manual_timeout_requires_correlated_result_and_live_single_worker(self):
        worker = self.root / "fixture_build.py"
        worker.write_text(WORKER)
        with subprocess.Popen([sys.executable, "-B", str(worker), "timeout"], cwd=self.root) as child:
            try:
                self.wait_for(lambda: (self.root / "timeout.heartbeat").exists(),
                              "timeout fixture did not start")
                self.assertIsNone(child.poll(), "fixture worker exited before the timeout check")
                model = type("FixtureModel", (), {"timeout_returned": True})()
                active, tick = manual_timeout(self.root, model)
                self.assertTrue(active)
                self.assertGreaterEqual(tick, 0)
                self.assertEqual(self.start_count("timeout"), 1)
                receipt = (self.owner, 2, tick)
                model.timeout_returned = False
                active, _ = manual_timeout(self.root, model)
                self.assertFalse(active)
                self.assertTrue(manual_timeout_reconnected(self.root, receipt, self.owner, 3))
                self.assertFalse(manual_timeout_reconnected(self.root, receipt, self.owner, 2))
                self.assertFalse(manual_timeout_reconnected(self.root, receipt, self.other_owner, 3))
                self.assertFalse(manual_timeout_reconnected(self.root, None, self.owner, 3))
                (self.root / "timeout.starts").write_text("first\nsecond\n")
                self.assertFalse(manual_timeout_reconnected(self.root, receipt, self.owner, 3))
            finally:
                (self.root / "timeout.finish").touch()
            self.assertEqual(child.wait(timeout=5), 0)

    def test_manual_launcher_submits_timeout_only_once_and_under_its_owner(self):
        timeout_owner = "ses_fixture_timeout_owner"
        launcher = sys.modules[manual_tui.__module__]
        api = Mock()
        model = Mock(commands={"pty-input": "input command", "pty-replay": "replay command"})
        client = Mock()
        client.wait.return_value = 0
        with patch.object(launcher, "create_session", side_effect=[
                 self.owner, self.other_owner, "ses_fixture_completed_owner", timeout_owner]), \
             patch.object(launcher, "attach_command"), \
             patch.object(launcher, "process", return_value=nullcontext(client)), \
             patch("builtins.input", side_effect=["timeout-prompt", "4", "timeout-prompt",
                                                  "timeout-prompt", "1", "timeout-after", "q"]), \
             redirect_stdout(io.StringIO()) as output:
            manual_tui("unused-binary", api, self.root, {}, model)
        api.prompt.assert_called_once_with(timeout_owner, "442-timeout")
        rows = [json.loads(line.removeprefix("JOBS_442 ")) for line in output.getvalue().splitlines()
                if line.startswith("JOBS_442 ")]
        self.assertEqual([(row["owner"], row["outcome"]) for row in rows
                          if row["probe"] == "manual_timeout_prompt"],
                         [(self.owner, "not_verified"), (timeout_owner, "observed"),
                          (timeout_owner, "not_verified")])
        self.assertEqual(rows[-2]["reason"], "wrong_owner_or_no_prompt")

    def test_manual_launcher_does_not_corroborate_reconnect_after_failed_client(self):
        timeout_owner = "ses_fixture_timeout_owner"
        launcher = sys.modules[manual_tui.__module__]
        api = Mock()
        model = Mock(commands={"pty-input": "input command", "pty-replay": "replay command"},
                     timeout_returned=True)
        client = Mock()
        client.wait.side_effect = [0, 0, 0, 1, 0, 0]
        with patch.object(launcher, "create_session", side_effect=[
                 self.owner, self.other_owner, "ses_fixture_completed_owner", timeout_owner]), \
             patch.object(launcher, "attach_command"), \
             patch.object(launcher, "process", return_value=nullcontext(client)), \
             patch.object(launcher, "wait_for"), \
             patch.object(launcher, "manual_timeout", return_value=(True, 5)), \
             patch.object(launcher, "manual_timeout_reconnected", return_value=True) as corroborate, \
             patch("builtins.input", side_effect=["4", "timeout-prompt", "timeout-before",
                                                  "timeout-after", "timeout-after", "q"]), \
             redirect_stdout(io.StringIO()) as output:
            manual_tui("unused-binary", api, self.root, {}, model)
        corroborate.assert_called_once_with(self.root, (timeout_owner, 3, 5), timeout_owner, 5)
        rows = [json.loads(line.removeprefix("JOBS_442 ")) for line in output.getvalue().splitlines()
                if line.startswith("JOBS_442 ")]
        self.assertTrue(any(row["probe"] == "manual_tui_exit" and row["outcome"] == "failed"
                            and row["attachment"] == 4 and row["exit"] == 1 for row in rows))
        self.assertTrue(any(row["probe"] == "manual_launcher_action" and row["outcome"] == "not_verified"
                            and row["action"] == "timeout-after" and row["reason"] == "tui_exit_nonzero"
                            for row in rows))
        self.assertEqual([row["attachment"] for row in rows if row["probe"] == "manual_timeout_after"
                          and row["outcome"] == "observed"], [5])

    def test_native_worker_status_distinguishes_flat_heartbeat_from_exit(self):
        label = "timeout"
        witness = self.root / f"{label}.alive"
        with witness.open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            self.assertEqual(worker_status(self.root, label), "unknown")
            (self.root / f"{label}.heartbeat").write_text("0")
            self.assertEqual(worker_status(self.root, label), "active")
        self.assertEqual(worker_status(self.root, label), "stopped")
        witness.unlink()
        self.assertEqual(worker_status(self.root, label), "unknown")

    def test_replay_requires_same_owner_pane_and_marker_on_a_later_attachment(self):
        before = (self.owner, "fixture-pane", "old-marker", 2)
        self.assertTrue(replay_matches(before, self.owner, "fixture-pane", "old-marker", 3))
        for current in (
            (self.owner, "fixture-pane", "old-marker", 2),
            (self.other_owner, "fixture-pane", "old-marker", 3),
            (self.owner, "different-pane", "old-marker", 3),
            (self.owner, "fixture-pane", "new-marker", 3),
        ):
            self.assertFalse(replay_matches(before, *current))
        self.assertFalse(replay_matches(None, self.owner, "fixture-pane", "old-marker", 3))

    def test_manual_replay_baseline_uses_worker_witnesses_without_a_transcript(self):
        worker = self.root / "fixture_build.py"
        worker.write_text(WORKER)
        with disposable_pty_worker(self.root, "pty-replay") as (master, _):
            rendered = pty_read_until(master, b"\n")
            self.assertIn(PTY_PREFIX["pty-replay"].encode(), rendered)
            token = (self.root / "pty-replay.token").read_text()
            marker = PTY_PREFIX["pty-replay"] + token
            self.assertIn(marker.encode(), rendered)
            args = (self.root, self.owner, "build", "fixture-pane", marker, 2)
            self.assertIsNone(manual_replay_baseline(*args), "missing build worker")
            with process([sys.executable, "-B", str(worker), "build"], cwd=self.root, env=os.environ):
                self.wait_heartbeat("build")
                baseline = manual_replay_baseline(*args)
                self.assertEqual(baseline, (self.owner, "fixture-pane", marker, 2))
                self.assertTrue(replay_matches(baseline, self.owner, "fixture-pane", marker, 3))
                (self.root / "build.starts").write_text("first\nsecond\n")
                self.assertIsNone(manual_replay_baseline(*args), "multiple build starts")
            self.assertEqual(worker_status(self.root, "build"), "stopped")
            self.assertIsNone(manual_replay_baseline(*args), "stopped build worker")

    def test_terminal_fixtures_keep_replay_and_input_separate(self):
        worker = self.root / "fixture_build.py"
        worker.write_text(WORKER)
        for label, ready in (("pty-replay", b"442-PTY-REPLAY:"), ("pty-input", b"442-PTY-INPUT-READY")):
            with self.subTest(label=label):
                master, slave = pty.openpty()
                try:
                    with subprocess.Popen([sys.executable, "-B", str(worker), label], cwd=self.root,
                                          stdin=slave, stdout=slave, stderr=slave) as child:
                        output = b""

                        def read_until(marker):
                            nonlocal output
                            deadline = time.monotonic() + 4
                            while marker not in output and time.monotonic() < deadline:
                                if select.select([master], [], [], .1)[0]:
                                    output += os.read(master, 4096)
                            self.assertIn(marker, output)

                        try:
                            read_until(ready)
                            token = (self.root / f"{label}.token").read_text()
                            marker = PTY_PREFIX[label] + token
                            if label == "pty-input":
                                self.assertFalse(pty_receipt(self.root, label, marker))
                                os.write(master, b"fixture-input\n")
                            read_until(marker.encode())
                            self.assertTrue(pty_receipt(self.root, label, marker))
                            self.assertFalse(pty_receipt(self.root, label, "fixture-input"))
                            if label == "pty-replay":
                                self.assertFalse((self.root / f"{label}.received").exists())
                            (self.root / f"{label}.starts").write_text("first\nsecond\n")
                            self.assertFalse(pty_receipt(self.root, label, marker))
                        finally:
                            (self.root / f"{label}.finish").touch()
                            try:
                                child.wait(timeout=4)
                            except subprocess.TimeoutExpired:
                                child.kill()
                                raise
                        self.assertEqual(child.returncode, 0)
                finally:
                    os.close(slave)
                    os.close(master)

    def test_disposable_replay_checks_owner_and_marker_after_reconnect(self):
        stub = self.root / "fixture-tui-stub"
        stub.write_text("#!/usr/bin/env python3\n"
                        "import time\nfrom pathlib import Path\n"
                        "print(Path('fake-tui-output').read_text(), flush=True)\n"
                        "time.sleep(10)\n")
        stub.chmod(0o755)
        api = type("FixtureAPI", (), {"url": "http://127.0.0.1:1"})()
        title = "442 disposable replay owner"
        for index, output, expected in ((0, title, True), (1, "other owner", False)):
            with self.subTest(expected=expected):
                project = self.root / f"replay-project-{index}"
                project.mkdir()
                (project / "fixture_build.py").write_text(WORKER)
                (project / "fake-tui-output").write_text(output + "\n")
                report = io.StringIO()
                with redirect_stdout(report):
                    observed = disposable_replay_for_owner(
                        stub, api, self.owner, project, dict(os.environ), title, seconds=.5)
                self.assertEqual(observed, expected)
                rows = [json.loads(line.removeprefix("JOBS_442 "))
                        for line in report.getvalue().splitlines()]
                self.assertEqual(rows[-1]["outcome"],
                                 "fixture_observed_native_unverified" if expected else "not_verified")
                self.assertFalse(rows[-1]["native_pty_replay_verified"])
                self.assertEqual(rows[-1]["clients"], ["tui", "fixture_pty"])
                self.assertEqual(rows[-1]["starts"], 1)

    def test_only_demonstrably_missing_controls_are_offered_for_owned_supervised_jobs(self):
        job = self.start_long(self.owner, "tail-only")
        job = self.wait_status(self.owner, job["job"], lambda row: row["active"],
                               "fallback job did not start")
        native = {"owner": True, "state": True, "recent_output": False,
                  "approval": True, "cancel": True}
        self.assertEqual(background_jobs.missing_controls(job, native), ("recent_output",))
        self.assertEqual(background_jobs.missing_controls(job, native | {"recent_output": True}), ())
        self.assertEqual(background_jobs.missing_controls(job, native | {"recent_output": None}), ())
        self.assertEqual(background_jobs.missing_controls(None, native), ())
        self.assertEqual(background_jobs.missing_controls(job, {"approval": False}), ())

    def test_supervised_scenario_reports_cancellation_outcomes(self):
        (self.root / "fixture_build.py").write_text(WORKER)
        output = io.StringIO()
        with redirect_stdout(output):
            supervised_scenario((self.owner, self.other_owner, "ses_fixture_completed_owner"), self.root)

        records = {}
        recovered = {}
        for line in output.getvalue().splitlines():
            self.assertTrue(line.startswith("JOBS_442 "), line)
            row = json.loads(line.removeprefix("JOBS_442 "))
            records[row["probe"]] = row
            if row["probe"] == "supervisor_output_recovery":
                recovered[row["label"]] = row
        self.assertEqual(set(recovered), {"sup-build", "sup-sibling"})
        for label, owner in (("sup-build", self.owner), ("sup-sibling", self.other_owner)):
            self.assertEqual(recovered[label]["owner"], owner)
            self.assertEqual(recovered[label]["state"], "running")
            self.assertTrue(recovered[label]["heartbeat_progressed_after_read"])
        for probe, cancel_outcome in (
            ("supervisor_cancel_scope", "cancelled"),
            ("supervisor_cancel_replay", "already_terminal"),
            ("supervisor_completed_cancel", "already_terminal"),
            ("supervisor_timeout_cancel", "cancelled"),
        ):
            with self.subTest(probe=probe):
                self.assertEqual(records[probe]["outcome"], "observed")
                self.assertEqual(records[probe]["cancel_outcome"], cancel_outcome)
                self.assertFalse(records[probe]["restarted"])
        replay = records["supervisor_cancel_replay"]
        self.assertFalse(replay["signalled"])
        self.assertTrue(replay["sibling_progressed"])
        self.assertTrue(replay["same_owner_timeout_progressed"])
        self.assertEqual(replay["cross_owner_denied_exit"], 3)
        timeout = records["supervisor_timeout_cancel"]
        self.assertTrue(timeout["timed_out"])
        self.assertFalse(timeout["active"])
        self.assertTrue(timeout["retry_allowed"])
        self.assertTrue(timeout["sibling_progressed"])
        self.assertEqual(timeout["replay_outcome"], "already_terminal")
        self.assertFalse(timeout["replay_restarted"])
        self.assertTrue(timeout["replay_sibling_progressed"])
        self.assertEqual(timeout["completed_replay_outcome"], "already_terminal")
        scope = records["supervisor_cancel_scope"]
        self.assertTrue(scope["same_owner_timeout_progressed"])
        completed = records["supervisor_completed_cancel"]
        self.assertTrue(completed["sibling_progressed"])
        self.assertFalse(completed["restarted"])

    def test_owner_scoped_list_output_cancel_and_sibling_preserved(self):
        build = self.start_long(self.owner, "build")
        same_owner_sibling = self.start_long(self.owner, "same-sibling")
        other_owner_sibling = self.start_long(self.other_owner, "other-sibling")
        for name in ("build", "same-sibling", "other-sibling"):
            self.wait_heartbeat(name)
        for owner, row in ((self.owner, build), (self.owner, same_owner_sibling),
                           (self.other_owner, other_owner_sibling)):
            self.wait_status(owner, row["job"], lambda status: status["state"] == "running"
                             and status["active"], "job did not reach running state")

        owner_jobs = json.loads(self.cli("list", "--owner", self.owner).stdout)["jobs"]
        self.assertEqual({row["job"] for row in owner_jobs},
                         {build["job"], same_owner_sibling["job"]})
        other_jobs = json.loads(self.cli("list", "--owner", self.other_owner).stdout)["jobs"]
        self.assertEqual({row["job"] for row in other_jobs}, {other_owner_sibling["job"]})

        denied = self.status(self.other_owner, build["job"], ok=False)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("denied", denied.stderr)
        self.assertNotEqual(self.cli("cancel", "--owner", self.other_owner,
                                     "--job", build["job"], ok=False).returncode, 0)
        self.assertTrue(self.status(self.owner, build["job"])["active"])

        # A new client invocation recovers persisted recent output.
        other_cwd = self.root / "reconnected-client"
        other_cwd.mkdir()
        recovered = json.loads(self.cli("output", "--owner", self.owner, "--job",
                                        build["job"], "--tail", "4096", cwd=other_cwd).stdout)
        self.assertIn("442-SUPERVISED-RECENT-build", recovered["output"])

        same_before = self.wait_heartbeat("same-sibling")
        other_before = self.wait_heartbeat("other-sibling")
        cancelled = json.loads(self.cli("cancel", "--owner", self.owner,
                                        "--job", build["job"], "--grace", "1").stdout)
        self.assertEqual(cancelled["outcome"], "cancelled")
        self.assertTrue(cancelled["signalled"])
        self.assertFalse(cancelled["restarted"])
        status = self.status(self.owner, build["job"])
        self.assertEqual(status["state"], "cancelled")
        self.assertFalse(status["active"])
        self.assertTrue(status["retry_allowed"])

        self.wait_heartbeat("same-sibling", after=same_before)
        self.wait_heartbeat("other-sibling", after=other_before)
        self.assertEqual(self.start_count("build"), 1)
        self.assertIn("442-SUPERVISED-RECENT-build", self.output(
            self.owner, build["job"])["output"])

        # Cancelling an already cancelled job is a no-op, not a restart.
        repeated = json.loads(self.cli("cancel", "--owner", self.owner,
                                       "--job", build["job"]).stdout)
        self.assertEqual(repeated["outcome"], "already_terminal")
        self.assertFalse(repeated["signalled"])
        self.assertFalse(repeated["restarted"])
        self.assertEqual(self.start_count("build"), 1)
        self.wait_heartbeat("same-sibling", after=same_before)
        self.wait_heartbeat("other-sibling", after=other_before)

        tail = self.output(self.owner, build["job"], tail=4)
        self.assertTrue(tail["truncated"])
        self.assertEqual(len(tail["output"].encode("utf-8")), 4)

    def test_timeout_status_reports_active_process_and_blocks_retry(self):
        job = self.start_long(self.owner, "timed", "--timeout", "0.3")
        self.wait_heartbeat("timed")
        status = self.wait_status(
            self.owner, job["job"],
            lambda row: row["state"] == "timed_out" and row["active"],
            "timeout was not reported while the process remained active",
        )
        self.assertTrue(status["timed_out"])
        self.assertFalse(status["retry_allowed"])
        before = self.wait_heartbeat("timed")
        self.wait_heartbeat("timed", after=before)
        self.assertEqual(self.start_count("timed"), 1)

        cancelled = json.loads(self.cli("cancel", "--owner", self.owner,
                                        "--job", job["job"], "--grace", "1").stdout)
        self.assertEqual(cancelled["outcome"], "cancelled")
        status = self.status(self.owner, job["job"])
        self.assertEqual(status["state"], "cancelled")
        self.assertFalse(status["active"])
        self.assertTrue(status["timed_out"])
        self.assertTrue(status["retry_allowed"])
        self.assertEqual(self.start_count("timed"), 1)

    def test_descendant_keeps_timed_out_job_active_and_writing_after_command_exits(self):
        # The original command exits immediately; the child inherits its group and log.
        launcher = ("import subprocess, sys; "
                    f"subprocess.Popen([sys.executable, '-c', {IGNORE_TERM_WORKER!r}, sys.argv[1]])")
        job = self.start(self.owner, launcher, "descendant", "--timeout", "0.3")
        before = self.wait_heartbeat("descendant")
        self.wait_heartbeat("descendant", after=before)
        status = self.wait_status(self.owner, job["job"], lambda row: row["timed_out"],
                                  "descendant deadline not observed")
        self.assertEqual(status["state"], "timed_out")
        self.assertTrue(status["active"])
        self.assertFalse(status["retry_allowed"])
        self.assertIn("442-IGNORE-TERM-RECENT", self.output(self.owner, job["job"])["output"])

        cancelled = json.loads(self.cli("cancel", "--owner", self.owner, "--job",
                                        job["job"], "--grace", "0.2").stdout)
        self.assertEqual(cancelled["outcome"], "cancelled")
        self.assertTrue(cancelled["escalated"])
        self.assertFalse(cancelled["job"]["active"])
        self.assertTrue(cancelled["job"]["retry_allowed"])
        self.assertEqual(self.start_count("descendant"), 1)

    def test_completed_cancel_is_noop_without_restart_or_sibling_impact(self):
        sibling = self.start_long(self.other_owner, "completed-sibling")
        self.wait_heartbeat("completed-sibling")
        quick = self.start(self.owner, QUICK_WORKER, "quick")
        completed = self.wait_status(
            self.owner, quick["job"],
            lambda row: row["state"] == "completed" and not row["active"],
            "quick job did not complete",
        )
        self.assertEqual(completed["exit_code"], 0)
        self.assertTrue(completed["retry_allowed"])
        before = self.wait_heartbeat("completed-sibling")
        cancelled = json.loads(self.cli("cancel", "--owner", self.owner,
                                        "--job", quick["job"]).stdout)
        self.assertEqual(cancelled["outcome"], "already_terminal")
        self.assertFalse(cancelled["signalled"])
        self.assertFalse(cancelled["restarted"])
        self.assertEqual(self.start_count("quick"), 1)
        self.assertEqual(self.status(self.owner, quick["job"])["state"], "completed")
        self.assertIn("442-QUICK-RECENT", self.output(self.owner, quick["job"])["output"])
        self.wait_heartbeat("completed-sibling", after=before)

    def test_failed_job_and_cancel_escalation_are_scoped(self):
        failed = self.start(self.owner, FAILING_WORKER, "failing")
        failed_status = self.wait_status(
            self.owner, failed["job"],
            lambda row: row["state"] == "failed" and not row["active"],
            "failing job did not finish",
        )
        self.assertEqual(failed_status["exit_code"], 7)
        self.assertTrue(failed_status["retry_allowed"])

        stubborn = self.start(self.owner, IGNORE_TERM_WORKER, "stubborn")
        self.start_long(self.other_owner, "escalation-sibling")
        self.wait_heartbeat("stubborn")
        self.wait_heartbeat("escalation-sibling")
        self.wait_status(self.owner, stubborn["job"], lambda row: row["active"],
                         "stubborn job was not active")
        before = self.wait_heartbeat("escalation-sibling")
        cancelled = json.loads(self.cli("cancel", "--owner", self.owner,
                                        "--job", stubborn["job"], "--grace", "0.2").stdout)
        self.assertEqual(cancelled["outcome"], "cancelled")
        self.assertTrue(cancelled["signalled"])
        self.assertTrue(cancelled["escalated"])
        self.assertEqual(self.status(self.owner, stubborn["job"])["state"], "cancelled")
        self.assertIn("442-IGNORE-TERM-RECENT", self.output(
            self.owner, stubborn["job"])["output"])
        self.wait_heartbeat("escalation-sibling", after=before)

    def test_output_recovery_does_not_require_process_inspection(self):
        job_dir = self.state / "jobs" / "job_0123456789abcdef"
        job_dir.mkdir(parents=True)
        job_id = job_dir.name
        (job_dir / "meta.json").write_text(json.dumps({
            "version": 1, "job": job_id, "owner": self.owner,
            "state": "running", "pgid": 123,
        }))
        (job_dir / "output.log").write_bytes(b"older\nrecent\n")
        with patch.object(background_jobs, "_group_has_workers",
                          side_effect=background_jobs.BackgroundJobError("inspection unavailable")):
            with self.assertRaisesRegex(background_jobs.BackgroundJobError, "inspection unavailable"):
                background_jobs._refresh_job(self.state, self.owner, job_id)
            result = background_jobs.read_output(self.state, self.owner, job_id, tail=7)
            self.assertEqual(result["output"], "recent\n")
            self.assertTrue(result["truncated"])
            with self.assertRaises(background_jobs.JobDenied):
                background_jobs.read_output(self.state, self.other_owner, job_id)

    def test_supervisor_ready_failure_does_not_record_worker_exit(self):
        job_dir = self.state / "jobs" / "job_0123456789abcdef"
        job_dir.mkdir(parents=True)
        job_id = job_dir.name
        meta = {"version": 1, "job": job_id, "owner": self.owner, "state": "starting",
                "command": [sys.executable], "cwd": str(self.root), "timeout_seconds": 1}
        (job_dir / "meta.json").write_text(json.dumps(meta))
        real_open = background_jobs.os.open

        def fail_ready(path, *args, **kwargs):
            if path == job_dir / "ready":
                raise OSError("fixture ready failure")
            return real_open(path, *args, **kwargs)

        with (patch.object(background_jobs.os, "open", side_effect=fail_ready),
              patch.object(background_jobs.signal, "signal"),
              patch.object(background_jobs.subprocess, "Popen") as popen,
              patch.object(background_jobs, "_process_identity", return_value="recorded"),
              patch.object(background_jobs, "_now", side_effect=[10, 12]),
              patch.object(background_jobs, "_group_has_workers", return_value=True)):
            popen.return_value.pid = 123
            with self.assertRaisesRegex(OSError, "fixture ready failure"):
                background_jobs._supervise(str(self.state), job_id)
            status = background_jobs._refresh_job(self.state, self.owner, job_id)
            self.assertEqual(status["state"], "timed_out")
            self.assertTrue(status["active"])
            self.assertFalse(status["retry_allowed"])

    def test_timeout_with_missing_supervisor_stays_non_retryable(self):
        job_dir = self.state / "jobs" / "job_0123456789abcdef"
        job_dir.mkdir(parents=True)
        job_id = job_dir.name
        (job_dir / "meta.json").write_text(json.dumps({
            "version": 1, "job": job_id, "owner": self.owner,
            "state": "running", "pid": 123, "pgid": 123, "identity": "recorded", "deadline": 1,
        }))
        with (patch.object(background_jobs, "_group_has_workers", side_effect=[True, True, True, False]),
              patch.object(background_jobs, "_process_identity", return_value="recorded"),
              patch.object(background_jobs.os, "killpg") as signal_group):
            active = background_jobs._refresh_job(self.state, self.owner, job_id)
            self.assertEqual(active["state"], "timed_out")
            self.assertTrue(active["active"])
            self.assertFalse(active["retry_allowed"])
            with self.assertRaisesRegex(background_jobs.BackgroundJobError, "supervisor unavailable"):
                background_jobs.cancel_job(self.state, self.owner, job_id)
            signal_group.assert_not_called()
            lost = background_jobs._refresh_job(self.state, self.owner, job_id)
            self.assertEqual(lost["state"], "lost")
            self.assertFalse(lost["retry_allowed"])

    def test_cancel_refuses_unverified_process_groups(self):
        job_dir = self.state / "jobs" / "job_0123456789abcdef"
        job_dir.mkdir(parents=True)
        meta = {"version": 1, "job": job_dir.name, "owner": self.owner,
                "state": "running", "pid": 123, "pgid": 123, "identity": "recorded"}
        for changes, live_identity, live_group in (
            ({"identity": None}, None, 123),
            ({}, "changed", 123),
            ({}, "recorded", 456),
        ):
            with self.subTest(changes=changes, identity=live_identity, group=live_group):
                (job_dir / "meta.json").write_text(json.dumps(meta | changes))
                with (patch.object(background_jobs, "_lock_held", return_value=True),
                      patch.object(background_jobs, "_group_has_workers", return_value=True),
                      patch.object(background_jobs, "_process_identity", return_value=live_identity),
                      patch.object(background_jobs.os, "getpgid", return_value=live_group),
                      patch.object(background_jobs.os, "killpg") as signal_group):
                    with self.assertRaises(background_jobs.BackgroundJobError):
                        background_jobs.cancel_job(self.state, self.owner, job_dir.name)
                    signal_group.assert_not_called()

    def test_concurrent_starts_can_share_first_use_state_directories(self):
        real_mkdir = background_jobs.os.mkdir
        jobs_dir = self.state / "jobs"
        raced = []

        def mkdir_after_other_start(path, mode):
            if path in (self.state, jobs_dir):
                # Another start creates the directory after our existence check.
                real_mkdir(path, mode)
                raced.append(path)
            return real_mkdir(path, mode)

        with patch.object(background_jobs.os, "mkdir", side_effect=mkdir_after_other_start):
            self.assertEqual(background_jobs._jobs_dir(self.state), jobs_dir)
        self.assertEqual(raced, [self.state, jobs_dir])
        for path in raced:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)

    def test_validation_private_permissions_and_missing_jobs(self):
        self.assertNotEqual(self.cli("list", ok=False).returncode, 0)
        self.assertNotEqual(self.cli("start", "--owner", self.owner,
                                     "--", ok=False).returncode, 0)
        self.assertNotEqual(self.cli("start", "--owner", " bad", "--", "true",
                                     ok=False).returncode, 0)
        self.assertNotEqual(self.cli("start", "--owner", self.owner, "--timeout", "0",
                                     "--", sys.executable, "-c", "pass", ok=False).returncode, 0)
        job = self.start(self.owner, QUICK_WORKER, "private")
        self.wait_status(self.owner, job["job"], lambda row: row["state"] == "completed",
                         "private job did not complete")
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        job_dir = self.state / "jobs" / job["job"]
        self.assertEqual(stat.S_IMODE(job_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((job_dir / "meta.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((job_dir / "output.log").stat().st_mode), 0o600)

        missing = self.cli("status", "--owner", self.owner, "--job",
                           "job_0000000000000000", ok=False)
        self.assertEqual(missing.returncode, 4)
        traversal = self.cli("status", "--owner", self.owner, "--job", "../meta.json", ok=False)
        self.assertEqual(traversal.returncode, 2)
        self.assertEqual(self.cli("output", "--owner", self.owner, "--job", job["job"],
                                  "--tail", "0", ok=False).returncode, 2)
        self.assertEqual(self.cli("output", "--owner", self.owner, "--job", job["job"],
                                  "--tail", "999999", ok=False).returncode, 2)

    def test_pty_supervisor_drains_final_output_before_completion(self):
        self.check_final_pty_chunk(fail_write=False)

    def test_pty_supervisor_reports_incomplete_replay_on_drain_failure(self):
        self.check_final_pty_chunk(fail_write=True)

    def check_final_pty_chunk(self, *, fail_write):
        job_dir = self.state / "jobs" / "job_0123456789abcdef"
        job_dir.mkdir(parents=True)
        source = ("from pathlib import Path; import time; "
                  "print('442-READY', flush=True); "
                  "exec('while not Path(\"finish\").exists():\\n time.sleep(.01)'); "
                  "print('442-FINAL-MARKER', flush=True)")
        (job_dir / "meta.json").write_text(json.dumps({
            "version": 1, "job": job_dir.name, "owner": self.owner, "state": "starting",
            "command": [sys.executable, "-c", source], "cwd": str(self.root), "pty": True,
        }))
        wrapper = r'''
import os, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
import background_jobs
write = os.write

def delayed(fd, data):
    if b"442-FINAL-MARKER" in bytes(data):
        Path("relay-at-final").touch()
        while not Path("release-relay").exists():
            time.sleep(.01)
        if sys.argv[4] == "True":
            raise OSError("fixture output failure")
    return write(fd, data)

os.write = delayed
sys.exit(background_jobs._supervise(sys.argv[2], sys.argv[3]))
'''
        with subprocess.Popen([sys.executable, "-B", "-c", wrapper, str(SCRIPT),
                               str(self.state), job_dir.name, str(fail_write)],
                              cwd=self.root, start_new_session=True) as supervisor:
            try:
                self.wait_for(lambda: "442-READY" in self.output(self.owner, job_dir.name)["output"],
                              "fixture did not print its first marker")
                (self.root / "finish").touch()
                self.wait_for((self.root / "relay-at-final").exists, "relay missed final chunk")
                with self.assertRaises(subprocess.TimeoutExpired):
                    supervisor.wait(timeout=.3)
                self.assertEqual(self.status(self.owner, job_dir.name)["state"], "running")
            finally:
                (self.root / "finish").touch()
                (self.root / "release-relay").touch()
                try:
                    supervisor.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    supervisor.kill()
                    raise
        self.assertEqual(supervisor.returncode, 0)
        replay = background_jobs.pty_replay(self.state, self.owner, job_dir.name, pane="pane-1")
        self.assertEqual(replay["state"], "completed")
        self.assertIn("442-READY", replay["output"])
        self.assertEqual(replay["replay_complete"], not fail_write)
        if fail_write:
            self.assertIn("fixture output failure", replay["replay_error"])
            self.assertNotIn("442-FINAL-MARKER", replay["output"])
        else:
            self.assertIsNone(replay["replay_error"])
            self.assertIn("442-FINAL-MARKER", replay["output"])

    def test_pty_exit_after_enqueue_is_not_delivery(self):
        # Stop only the fixture supervisor so the append cannot race the relay.
        source = ("import pathlib, sys, time; "
                  "p = pathlib.Path(sys.argv[1]); print('READY', flush=True); "
                  "exec('while not p.exists():\\n time.sleep(.01)')")
        job = self.start(self.owner, source, "exit-before-relay", "--pty")
        job_id = job["job"]
        job_dir = self.state / "jobs" / job_id
        self.wait_for(lambda: "READY" in self.output(self.owner, job_id)["output"],
                      "fixture did not become ready")
        background_jobs.pty_attach(self.state, self.owner, job_id, pane="pane-1")
        pid = self.status(self.owner, job_id)["pid"]
        os.kill(pid, signal.SIGSTOP)
        try:
            row = background_jobs.pty_input(self.state, self.owner, job_id,
                                            pane="pane-1", text="never-consumed")
            self.assertEqual((job_dir / "pty.input").read_bytes(), b"never-consumed\n")
            (self.root / "exit-before-relay").touch()
            self.wait_for(lambda: not background_jobs._group_has_workers(pid),
                          "worker did not exit while the relay was stopped")
        finally:
            (self.root / "exit-before-relay").touch()
            os.kill(pid, signal.SIGCONT)
        self.wait_status(self.owner, job_id, lambda status: status["state"] == "completed",
                         "fixture did not finish")
        self.assertFalse(row["delivered"])
        self.assertEqual(row["outcome"], "queued")
        replay = background_jobs.pty_replay(self.state, self.owner, job_id, pane="pane-1")
        self.assertEqual(replay["input_written_bytes"], 0)
        self.assertNotIn("never-consumed", replay["output"])

    def test_pty_replay_and_input_do_not_deadlock_on_meta_lock(self):
        job_id = self.start(self.owner, PTY_WORKER, "pty-input-lock", "--pty")["job"]
        job_dir = self.state / "jobs" / job_id
        self.wait_for(lambda: (job_dir / "output.log").exists() and
                      b"442-PTY-RECENT-pty-input-lock" in (job_dir / "output.log").read_bytes(),
                      "worker did not enter its terminal")

        def run_in_thread(fn):
            result = {}

            def target():
                try:
                    result["value"] = fn()
                except BaseException as exc:
                    result["error"] = exc

            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive(), "PTY control blocked on metadata lock")
            if "error" in result:
                raise result["error"]
            return result["value"]

        replay = run_in_thread(lambda: background_jobs.pty_replay(
            self.state, self.owner, job_id, pane="pane-1", tail=4096))
        self.assertIn("442-PTY-RECENT-pty-input-lock", replay["output"])
        self.assertFalse(replay["input_available"])
        with self.assertRaises(background_jobs.JobDenied):
            background_jobs.pty_input(self.state, self.owner, job_id, pane="pane-1", text="bad")
        background_jobs.pty_attach(self.state, self.owner, job_id, pane="pane-1")
        self.assertEqual(replay["pane"], "pane-1")
        self.assertFalse(replay["input_replayed"])
        with self.assertRaises(background_jobs.JobDenied):
            background_jobs.pty_replay(self.state, self.other_owner, job_id, pane="pane-1")
        with self.assertRaises(background_jobs.JobDenied):
            background_jobs.pty_replay(self.state, self.owner, job_id, pane="pane-other")
        sent = run_in_thread(lambda: background_jobs.pty_input(
            self.state, self.owner, job_id, pane="pane-1", text="fixture-input"))
        self.assertEqual(sent["delivered"], sent["input_written_bytes"] >= sent["input_end_offset"])
        self.assertEqual(sent["outcome"], "delivered" if sent["delivered"] else "queued")
        self.assertFalse(sent["input_replayed"])
        self.assertEqual((job_dir / "pty.input").read_text(), "fixture-input\n")
        self.wait_for(lambda: background_jobs.pty_replay(
            self.state, self.owner, job_id, pane="pane-1")["input_written_bytes"]
            == sent["input_end_offset"], "relay did not confirm the full PTY write")
        with self.assertRaises(background_jobs.JobDenied):
            background_jobs.pty_input(self.state, self.other_owner, job_id,
                                      pane="pane-1", text="bad")
        with self.assertRaises(background_jobs.JobDenied):
            background_jobs.pty_input(self.state, self.owner, job_id,
                                      pane="pane-other", text="bad")

    def test_pty_fallback_replays_by_owner_and_pane_after_reconnect_without_new_start(self):
        job = self.start(self.owner, PTY_WORKER, "pty-replay-job", "--pty")
        self.assertTrue(job["pty"]["supported"])
        self.wait_for(lambda: "442-PTY-RECENT-pty-replay-job" in
                      json.loads(self.cli("pty", "replay", "--owner", self.owner,
                                          "--job", job["job"], "--pane", "pane-1").stdout)["output"],
                      "pty replay did not recover terminal output")
        seen = self.cli("pty", "replay", "--owner", self.owner, "--job", job["job"],
                        "--pane", "pane-1", "--tail", "4096")
        replay = json.loads(seen.stdout)
        self.assertEqual((replay["owner"], replay["job"], replay["pane"]),
                         (self.owner, job["job"], "pane-1"))
        self.assertIn("442-PTY-RECENT-pty-replay-job", replay["output"])
        self.assertTrue(replay["active"])
        self.assertFalse(replay["input_replayed"])
        self.assertEqual(self.start_count("pty-replay-job"), 1)
        # Same owner and pane replay after a disconnect returns the same recovered bytes.
        replay_cwd = self.root / "pty-reconnected-client"
        replay_cwd.mkdir()
        again = json.loads(self.cli("pty", "replay", "--owner", self.owner, "--job", job["job"],
                                    "--pane", "pane-1", "--tail", "4096", cwd=replay_cwd).stdout)
        self.assertEqual(again["output"], replay["output"])
        self.assertEqual(self.start_count("pty-replay-job"), 1)
        # Cross-owner and wrong-pane accesses are denied and never expose output.
        denied = self.cli("pty", "replay", "--owner", self.other_owner, "--job", job["job"],
                          "--pane", "pane-1", ok=False)
        self.assertEqual(denied.returncode, 3)
        self.assertEqual(denied.stdout, "")
        wrong_pane = self.cli("pty", "replay", "--owner", self.owner, "--job", job["job"],
                              "--pane", "pane-other", ok=False)
        self.assertEqual(wrong_pane.returncode, 3)
        self.assertEqual(wrong_pane.stdout, "")
        # Replay bound the owner's pane above, and a same-owner attach on that
        # pane remains compatible; a different pane still cannot attach or input.
        self.assertEqual(self.cli("pty", "attach", "--owner", self.owner, "--job", job["job"],
                                  "--pane", "pane-other", ok=False).returncode, 3)
        self.assertEqual(self.cli("pty", "attach", "--owner", self.owner, "--job", job["job"],
                                  "--pane", "pane-1").returncode, 0)
        self.wait_status(self.owner, job["job"], lambda row: row["state"] == "running",
                         "pty replay job did not reach running")
        self.assertEqual(self.cli("pty", "input", "--owner", self.owner, "--job", job["job"],
                                  "--pane", "pane-1", "--text", "replay-owner-input").returncode, 0)
        self.cli("cancel", "--owner", self.owner, "--job", job["job"], "--grace", "1")
        tail = json.loads(self.cli("pty", "replay", "--owner", self.owner, "--job", job["job"],
                                   "--pane", "pane-1").stdout)
        self.assertIn("442-PTY-RECENT-pty-replay-job", tail["output"])
        self.assertFalse(tail["active"])

    def test_pty_fallback_input_is_owner_pane_scoped_and_rejects_sibling_or_unsupported_job(self):
        job = self.start(self.owner, PTY_WORKER, "pty-input-job", "--pty")
        sibling = self.start(self.other_owner, LONG_WORKER, "pty-input-sibling")
        self.wait_heartbeat("pty-input-sibling")
        self.assertTrue(job["pty"]["supported"])
        attached = self.cli("pty", "attach", "--owner", self.owner, "--job", job["job"],
                            "--pane", "pane-input")
        self.assertEqual(attached.returncode, 0)
        self.wait_status(self.owner, job["job"], lambda row: row["state"] == "running",
                         "pty input job did not reach running")
        sent = json.loads(self.cli("pty", "input", "--owner", self.owner, "--job", job["job"],
                                   "--pane", "pane-input", "--text", "fixture-input").stdout)
        self.assertEqual((sent["job"], sent["pane"], sent["input"]),
                         (job["job"], "pane-input", "fixture-input"))
        self.assertEqual(sent["delivered"], sent["input_written_bytes"] >= sent["input_end_offset"])
        self.assertFalse(sent["input_replayed"])
        self.wait_for(lambda: self.status(self.owner, job["job"])["pty"]["input_written_bytes"]
                      == sent["input_end_offset"], "relay did not acknowledge the entire line")
        self.wait_for(lambda: (self.root / "pty-input-job.received").exists()
                      and (self.root / "pty-input-job.received").read_text() == "fixture-input",
                      "pty input was not received by the fixture worker")
        # Replay recovers worker output/receipt and never replays or duplicates input.
        self.wait_for(lambda: "442-PTY-RECEIPT:fixture-input" in
                      json.loads(self.cli("pty", "replay", "--owner", self.owner, "--job",
                                          job["job"], "--pane", "pane-input").stdout)["output"],
                      "pty receipt was not replayed")
        replayed = json.loads(self.cli("pty", "replay", "--owner", self.owner, "--job", job["job"],
                                       "--pane", "pane-input").stdout)
        self.assertEqual(replayed["input_replayed"], False)
        self.assertEqual((self.root / "pty-input-job.received").read_text(), "fixture-input")
        # A different owner or pane cannot input into this job, and siblings keep running.
        denied = self.cli("pty", "input", "--owner", self.other_owner, "--job", job["job"],
                          "--pane", "pane-input", "--text", "bad", ok=False)
        self.assertEqual(denied.returncode, 3)
        wrong_pane = self.cli("pty", "input", "--owner", self.owner, "--job", job["job"],
                              "--pane", "pane-other", "--text", "bad", ok=False)
        self.assertEqual(wrong_pane.returncode, 3)
        # Unsupported jobs (started without --pty) expose no input control.
        plain = self.start(self.owner, LONG_WORKER, "non-pty")
        self.wait_heartbeat("non-pty")
        self.assertFalse(plain["pty"]["supported"])
        unsupported = self.cli("pty", "input", "--owner", self.owner, "--job", plain["job"],
                               "--pane", "pane-input", "--text", "bad", ok=False)
        self.assertNotEqual(unsupported.returncode, 0)
        self.assertIn("unsupported", unsupported.stderr.lower())
        self.assertTrue(self.status(self.other_owner, sibling["job"])["active"])
        self.assertEqual(self.start_count("pty-input-job"), 1)
        self.assertEqual(self.start_count("pty-input-sibling"), 1)
        # Cancelling the job releases its PTY controls and replay still reads the persisted tail.
        self.cli("cancel", "--owner", self.owner, "--job", job["job"], "--grace", "1")
        closed = self.cli("pty", "input", "--owner", self.owner, "--job", job["job"],
                          "--pane", "pane-input", "--text", "bad", ok=False)
        self.assertNotEqual(closed.returncode, 0)
        tail = json.loads(self.cli("pty", "replay", "--owner", self.owner, "--job", job["job"],
                                   "--pane", "pane-input").stdout)
        self.assertIn("442-PTY-RECEIPT:fixture-input", tail["output"])
        self.assertFalse(tail["active"])
        self.assertTrue(self.status(self.other_owner, sibling["job"])["active"])


if __name__ == "__main__":
    unittest.main()
