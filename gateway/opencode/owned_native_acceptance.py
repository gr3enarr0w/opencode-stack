"""Restart real scoped OpenCode processes against an independent loopback authority."""

from copy import deepcopy
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import pwd
import socket
import socketserver
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time

from managed_native import NativeKeeper, STATUS_ENV
from run_pause import OwnedProcess, RunSupervisor
from test_cli_ux import KEY, user_text
from test_gsd_waves_integration import (
    APPROVED_PROMPT, EXPECTED_FILES, GSDWaveProvider, PLAN, configure_orchestrator,
    fixture_git, prepare_fixture,
)


class Authority:
    """Observe admissions and responses outside both dispatcher and native child."""

    def __init__(self, phase):
        self.lose_response = phase == "lost-response"
        self.cancel_run = phase == "cancelled-worker"
        self.patch_file = phase == "patched-worker"
        self.require_edit = phase in ("edited-worker", "patched-worker")
        self.phase = "worker" if self.lose_response or self.cancel_run or self.require_edit else phase
        self.lock = Lock()
        self.admitted = {}
        self.calls = []
        self.began = Event()
        self.deliver = Event()
        self.available = True
        self.authorized = True
        self.blocked = None

    def query(self, packet):
        operation = packet.get("operation")
        with self.lock:
            if packet.get("action") == "admit":
                digest = packet["request"]
                key = (operation, digest)
                permit = self.available and key not in self.admitted and not any(
                    op == operation and state != "settled" for (op, _), state in self.admitted.items()
                )
                if permit:
                    self.admitted[key] = "reserved"
                return dict(operation=operation, request=digest, admitted=permit)
            if not self.available:
                return None
            if packet.get("action") == "authorize":
                return dict(operation=operation, authorized=self.authorized)
            states = [state for (op, _), state in self.admitted.items() if op == operation]
            settled = bool(states) and all(state == "settled" for state in states)
            return dict(operation=operation, state="settled" if settled else "unknown",
                        continuable=settled)


class Provider(GSDWaveProvider):
    def delivery(self, data, prompt, results):
        reads, writes = prompt["reads"], prompt["writes"]
        if len(results) < len(reads):
            return self.tool(data, results, "read", {"path": reads[len(results)]})
        if len(results) < len(reads) + len(writes):
            path = writes[len(results) - len(reads)]
            if path == "src/beta.txt" and self.server.authority.patch_file:
                return self.tool(data, results, "edit", {"path": path, "oldString": "Before",
                                                         "newString": EXPECTED_FILES[path].strip()})
            return self.tool(data, results, "write", {"path": path, "content": EXPECTED_FILES[path]})
        return self.answer(data, "Delivered " + prompt["id"])

    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        authority = self.server.authority
        if self.path.startswith("/unadmitted/"):
            with authority.lock:
                authority.calls.append(((None, None), "off-route", "off-route"))
            return self.send_error(409, "unexpected provider route")
        operation = self.headers.get("x-opencode-owned-operation")
        digest = self.headers.get("x-opencode-owned-request")
        key = (operation, digest)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system = " ".join(user_text(row["content"]) for row in body["messages"] if row["role"] == "system")
        users = [user_text(row["content"]) for row in body["messages"] if row["role"] == "user"]
        phase = "verification" if "Role: stack-verifier." in system else "worker"
        task = "beta" if users and "src/beta.txt" in users[-1] else "alpha"
        hold = False
        with authority.lock:
            authority.calls.append((key, task, phase))
            if authority.admitted.get(key) != "reserved":
                return self.send_error(409, "missing or replayed native admission")
            authority.admitted[key] = "running"
            target = self.server.directory / "project/src/beta.txt"
            edited = target.is_file() and target.read_text() == EXPECTED_FILES["src/beta.txt"]
            if (authority.blocked is None and task == "beta" and phase == authority.phase
                    and (not authority.require_edit or edited)):
                authority.blocked = key
                hold = True
        if hold:
            authority.began.set()
            if not authority.deliver.wait(75):
                return self.send_error(503)
            if authority.lose_response:
                with authority.lock:
                    authority.admitted[key] = "unknown"
                self.close_connection = True
                return
        body["model"] = "fixture-light"
        raw = json.dumps(body).encode()
        self.headers.replace_header("Content-Length", str(len(raw)))
        self.rfile = BytesIO(raw)
        try:
            super().do_POST()
            self.wfile.flush()
        except OSError:
            return
        with authority.lock:
            authority.admitted[key] = "settled"


def wait_for(find, process=None, seconds=35):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = find()
        if result:
            return result
        if process is not None and process.poll() is not None:
            raise AssertionError(process.communicate()[1])
        time.sleep(.04)
    raise AssertionError("native restart observation timed out")


def run_scenario(binary, phase):
    authority = Authority(phase)

    class Status(socketserver.StreamRequestHandler):
        def handle(self):
            reply = authority.query(json.loads(self.rfile.readline(4096)))
            if reply is not None:
                self.wfile.write(json.dumps(reply).encode() + b"\n")

    with tempfile.TemporaryDirectory(prefix="oc507-native-", dir="/tmp") as directory, \
            ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        root = Path(directory).resolve()
        provider.authority = authority
        provider.directory = root
        provider.calls = []
        fixture = {
            "OPENCODE_FIXTURE_GATEWAY": f"http://127.0.0.1:{provider.server_port}/v1",
            "OPENCODE_FIXTURE_KEY": KEY, "OPENCODE_FIXTURE_DIR": str(root),
        }
        provider_thread = Thread(target=provider.serve_forever, daemon=True)
        provider_thread.start()
        endpoint = root / "authority.sock"
        status = socketserver.UnixStreamServer(str(endpoint), Status)
        endpoint.chmod(0o600)
        status_thread = Thread(target=status.serve_forever, daemon=True)
        status_thread.start()
        children = []
        try:
            project, env, launches = prepare_fixture(fixture, root, binary)
            if authority.patch_file:
                (project / "src/beta.txt").write_text("Before\n")
            fixture_git(project, env, "init", "-b", "main")
            fixture_git(project, env, "add", ".")
            fixture_git(project, env, "commit", "-m", "Disposable native restart")
            head = fixture_git(project, env, "rev-parse", "HEAD")
            plan = deepcopy(PLAN)
            plan["phases"] = plan["phases"][:1]
            alpha, beta = plan["phases"][0]["tasks"][:2]
            beta["depends_on"] = ["alpha"]
            plan["phases"][0]["tasks"] = [alpha, beta]
            approved = sorted({"src/alpha.txt", "src/beta.txt", "src/input.txt"})
            configure_orchestrator(fixture, root, env, {
                "objective": APPROVED_PROMPT, "approved": approved, "plan": plan,
            })
            config_path = Path(env["OPENCODE_CONFIG"])
            config = json.loads(config_path.read_text())
            other = deepcopy(config["providers"]["local-gateway"])
            other["settings"]["baseURL"] = fixture["OPENCODE_FIXTURE_GATEWAY"].replace("/v1", "/unadmitted/v1")
            config["providers"]["off-route"] = other
            config["enabled_providers"].append("off-route")
            config["model"] = "off-route/auto"
            config_path.write_text(json.dumps(config))
            env.update({STATUS_ENV: str(endpoint), "OPENCODE_RUN_PAUSE_SOCKET": str(root / "run-pause.sock"),
                        "PYTHONPATH": os.pathsep.join((str(Path(__file__).resolve().parent),
                                                     str(Path(__file__).resolve().parents[1])))})
            script = (
                "import json, pathlib, pwd, os, sys, dispatch\n"
                "root = pathlib.Path(sys.argv[1])\n"
                "plan, approved, head = json.loads(sys.argv[2])\n"
                "dispatch._gate = lambda *_: 'accepted'\n"
                "dispatch._preflight = lambda _: None\n"
                "raise SystemExit(dispatch.orchestrate_approved_plan("
                "'Execute the approved phased GSD plan', approved, plan, project=root/'project',"
                "state_dir=str(root/'recovery'), owner=pwd.getpwuid(os.getuid()).pw_name,"
                "branch='main', head=head, authorized=True))\n"
            )

            def start():
                process = subprocess.Popen(
                    [sys.executable, "-B", "-c", script, str(root), json.dumps([plan, approved, head])],
                    env=env, cwd=project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                children.append(process)
                return process

            def control(action, **fields):
                try:
                    with socket.socket(socket.AF_UNIX) as client:
                        client.settimeout(5)
                        client.connect(env["OPENCODE_RUN_PAUSE_SOCKET"])
                        packet = dict(action=action, project=str(project), **fields)
                        client.sendall((json.dumps(packet) + "\n").encode())
                        with client.makefile() as reply:
                            raw = reply.readline()
                            return json.loads(raw) if raw else {}
                except (FileNotFoundError, ConnectionRefusedError):
                    return {}

            def row(ident, state=None):
                return next((r for r in control("status").get("summary", {}).get("runs", [])
                             if r["run_id"] == ident and (state is None or r["state"] == state)), None)

            def native_launches():
                rows = [json.loads(line) for line in launches.read_text().splitlines()]
                native = [row for row in rows if "--agent" in row]
                assert all("--model" in row and row[row.index("--model") + 1].startswith("local-gateway/")
                           for row in native), [row[:11] for row in native]
                return [row[row.index("--agent") + 1] for row in native]

            checkpoint = Path(RunSupervisor._checkpoint_path(
                root, pwd.getpwuid(os.getuid()).pw_name, str(project),
            ))

            def saved_run(ident):
                return next(r for r in json.loads(checkpoint.read_text())["runs"] if r["run_id"] == ident)

            first = start()
            try:
                wait_for(authority.began.is_set, first)
            except AssertionError as exc:
                raise AssertionError((str(exc), authority.calls, sorted(authority.admitted.values()),
                                      native_launches() if launches.exists() else [], control("status"))) from exc
            original = next(r for r in control("status")["summary"]["runs"]
                            if r.get("phase") == authority.phase and r["state"] == "active")
            identity = saved_run(original["run_id"])["process_identity"]
            assert identity is not None
            count_before = list(authority.calls)
            launch_before = native_launches()
            assert (project / "src/alpha.txt").read_text() == EXPECTED_FILES["src/alpha.txt"]
            if authority.require_edit:
                assert (project / "src/beta.txt").read_text() == EXPECTED_FILES["src/beta.txt"]
            if authority.lose_response:
                authority.deliver.set()
                wait_for(lambda: authority.admitted.get(authority.blocked) == "unknown", first)
                control("pause", run_id=original["run_id"])
                wait_for(lambda: row(original["run_id"], "uncertain"), first)
                first.kill()
                first.communicate(timeout=8)
                replacement = start()
                held = wait_for(lambda: (
                    r if (r := row(original["run_id"], "uncertain"))
                    and r["recovery"] == "verify_remote_stop" else None
                ), replacement)
                assert "error" in control("resume", run_id=held["run_id"], revision=held["revision"])
                control("reconcile", run_id=held["run_id"])
                assert row(held["run_id"])["state"] == "uncertain"
                assert authority.calls == count_before and native_launches() == launch_before
                print("RUN_PAUSE_RESTART lost provider response stayed uncertain across restart with zero retries",
                      flush=True)
                return
            if authority.cancel_run:
                first.terminate()
                stdout, stderr = first.communicate(timeout=15)
                assert first.returncode != 0, (stdout, stderr)
                assert authority.calls == count_before and native_launches() == launch_before
                final = saved_run(original["run_id"])
                assert final["budget"]["state"] == "cancelled"
                assert final["recovery"] == "reconcile_provider"
                refusal = start()
                stdout, stderr = refusal.communicate(timeout=15)
                assert refusal.returncode != 0, (stdout, stderr)
                assert authority.calls == count_before and native_launches() == launch_before
                print("RUN_PAUSE_RESTART final cancellation stayed final across restart with zero retries",
                      flush=True)
                return

            # Lost status and a pending provider response are independent of
            # the owning dispatch process and must remain uncertain.
            authority.available = False
            first.kill()
            first.communicate(timeout=8)

            second = start()
            ident = original["run_id"]
            recovered = wait_for(lambda: (
                r if (r := row(ident, "uncertain")) and r["recovery"] == "verify_remote_stop" else None
            ), second)
            assert saved_run(ident)["process_identity"] == identity
            assert OwnedProcess(identity[0], identity[0], expected_start=identity[1]).observed("stopped")
            assert recovered["remaining"] <= original["remaining"]
            assert recovered["next_action"]
            assert "error" in control("resume", run_id=ident, revision=recovered["revision"])
            assert control("reconcile", run_id=ident)["summary"]["runs"]
            assert row(ident)["state"] == "uncertain"
            assert native_launches() == launch_before and authority.calls == count_before
            authority.deliver.set()
            wait_for(lambda: authority.admitted.get(authority.blocked) == "settled", second)
            assert row(ident)["state"] == "uncertain"
            assert native_launches() == launch_before and authority.calls == count_before
            authority.available = True
            control("reconcile", run_id=ident)
            paused = wait_for(lambda: row(ident, "paused"), second)
            assert paused["remaining"] <= recovered["remaining"]
            time.sleep(.1)
            assert row(ident, "paused")["remaining"] == paused["remaining"]
            assert "error" in control("resume", run_id=ident, revision=recovered["revision"])
            permission = project / "AGENTS.md"
            permission.write_text("Changed permission input")
            assert "error" in control("resume", run_id=ident, revision=paused["revision"])
            permission.unlink()
            drift_paths = ["src/input.txt", "src/alpha.txt"]
            if authority.require_edit:
                drift_paths.append("src/beta.txt")
            for path in drift_paths:
                scoped = project / path
                previous = scoped.read_bytes()
                scoped.write_text("changed worktree or prerequisite input")
                assert "error" in control("resume", run_id=ident, revision=paused["revision"])
                scoped.write_bytes(previous)
            authority.authorized = False
            assert "error" in control("resume", run_id=ident, revision=paused["revision"])
            assert native_launches() == launch_before and authority.calls == count_before
            authority.authorized = True
            assert "summary" in control("resume", run_id=ident, revision=paused["revision"])
            assert "error" in control("resume", run_id=ident, revision=paused["revision"])
            stdout, stderr = second.communicate(timeout=40)
            assert second.returncode == 0 and "accepted: alpha, beta" in stdout, (stdout, stderr)
            assert native_launches() == [
                "stack-delivery", "stack-verifier", "stack-delivery", "stack-verifier",
            ], native_launches()
            keys = [key for key, _, _ in authority.calls]
            assert len(keys) == len(set(keys)), keys
            assert all(authority.admitted[key] == "settled" for key in keys)
            assert (project / "src/beta.txt").read_text() == EXPECTED_FILES["src/beta.txt"]
            print(f"RUN_PAUSE_RESTART {phase} resumed original OpenCode process; settled provider response "
                  "reused, no retries while uncertain, sibling and saved output preserved", flush=True)
        finally:
            authority.deliver.set()
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=8)
            # Explicitly release any interrupted fixture keepers.
            checkpoint = Path(RunSupervisor._checkpoint_path(root, pwd.getpwuid(os.getuid()).pw_name,
                                                             str(root / "project")))
            if checkpoint.is_file():
                for run in json.loads(checkpoint.read_text())["runs"]:
                    if "native" not in run:
                        continue
                    keeper = NativeKeeper(root, run["native"]["operation"])
                    if not keeper.path.exists():
                        continue
                    try:
                        keeper.connect()
                        keeper.request("terminate")
                        wait_for(lambda: keeper.request("status").get("code") is not None, seconds=5)
                        keeper.release()
                    finally:
                        keeper.close()
            status.shutdown()
            status.server_close()
            status_thread.join(timeout=3)
            provider.shutdown()
            provider_thread.join(timeout=3)
