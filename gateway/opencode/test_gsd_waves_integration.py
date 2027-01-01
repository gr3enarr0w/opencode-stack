"""Exercise the GSD wave adapter through the native OpenCode dispatcher.

The check uses only a disposable HOME/XDG tree, a temporary project, the
    supplied OpenCode binary and the loopback fixture provider. It exercises the
adapter directly and through an ordinary Orchestrator session, including native
fixture verdict forms. No installed
profile, personal state, hosted provider or real credential is touched.
"""

import argparse
import base64
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.request import Request, urlopen
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
sys.path[:0] = [str(HERE), str(GATEWAY)]

import dispatch  # noqa: E402
import gsd_recovery  # noqa: E402
import gsd_waves  # noqa: E402
from test_cli_ux import KEY, Provider, gateway_session, user_text  # noqa: E402
from trial import client_config  # noqa: E402
from test_decision_review_integration import find, poll  # noqa: E402
from test_session_handoff_integration import PtyClient  # noqa: E402

VERIFIED = "fixture files match expected contents"
APPROVED_PROMPT = "Execute the approved phased GSD plan"
EXPECTED_FILES = {
    "src/input.txt": "value = 4\n",
    "src/alpha.txt": "value = 7\n",
    "src/beta.txt": "value = 7\n",
    "src/repair.txt": "value = 7\n",
    "tests/denied.py": "print('must not execute')\n",
}
APPROVED = frozenset(EXPECTED_FILES)
PLAN = {
    "requirements": [
        {"id": "R1", "text": "produce alpha and beta outputs"},
        {"id": "R2", "text": "verify the outputs agree"},
        {"id": "R3", "text": "deny an unapproved command and repair only a failed check"},
    ],
    "phases": [
        {
            "id": "phase-1",
            "name": "independent producers and scoped diagnostics",
            "tasks": [
                {
                    "id": "alpha",
                    "objective": "write the alpha value",
                    "requirements": ["R1"],
                    "reads": ["src/input.txt"],
                    "writes": ["src/alpha.txt"],
                    "checks": ["src/alpha.txt contains value 7"],
                },
                {
                    "id": "beta",
                    "objective": "write the beta value",
                    "requirements": ["R1"],
                    "reads": ["src/input.txt"],
                    "writes": ["src/beta.txt"],
                    "checks": ["src/beta.txt contains value 7"],
                },
                {
                    "id": "repair",
                    "objective": "write and repair the repair value once",
                    "requirements": ["R3"],
                    "reads": ["src/input.txt"],
                    "writes": ["src/repair.txt"],
                    "checks": ["src/repair.txt contains value 7"],
                },
            ],
        },
        {
            "id": "phase-2",
            "tasks": [
                {
                    "id": "join",
                    "objective": "verify both outputs agree",
                    "requirements": ["R2"],
                    "reads": ["src/alpha.txt", "src/beta.txt"],
                    "writes": [],
                    "depends_on": ["alpha", "beta"],
                    "checks": ["alpha and beta contain the same value"],
                },
                {
                    "id": "denied",
                    "objective": "attempt one unapproved command without retrying",
                    "requirements": ["R3"],
                    "reads": ["tests/denied.py"],
                    "writes": [],
                    "depends_on": ["alpha", "beta"],
                    "checks": ["the denied check is reported without execution"],
                    "commands": ["python3 -I -B tests/denied.py"],
                },
            ],
        },
    ],
}


class GSDWaveProvider(Provider):
    """Script scoped deliveries, reviews and verifier reads over loopback."""

    active_developers = set()
    condition = threading.Condition()
    overlap = False
    tester_calls = []
    delivery_calls = []
    orchestrator_calls = 0
    orchestrator_result = ""
    verified_paths = []
    review_started = []

    def send_chunks(self, model, delta, finish="stop"):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        completion = "chatcmpl-gsd-wave"
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": completion,
                "object": "chat.completion.chunk",
                "model": model,
                "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def answer(self, data, content):
        self.send_chunks(
            data["model"], {"role": "assistant", "content": content}, "stop",
        )

    def tool(self, data, results, name, arguments):
        delta = {"role": "assistant", "tool_calls": [{
            "index": 0,
            "id": "call_gsd_" + str(len(results)) + "_" + name,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }]}
        return self.send_chunks(data["model"], delta, "tool_calls")

    def fixture_metadata(self):
        raw = (self.server.directory / "gsd-wave-fixture.json").read_text(
            encoding="utf-8",
        )
        meta = json.loads(raw)
        return Path(meta["project"]), meta["expected"]

    def files_match(self, reads):
        project, expected = self.fixture_metadata()
        for path in reads:
            target = project / path
            if not target.is_file() or target.read_text(encoding="utf-8") != expected.get(path):
                return False
        return True

    def delivery(self, data, prompt, results):
        ident = prompt["id"]
        reads = prompt.get("reads", [])
        writes = prompt.get("writes", [])
        if not results:
            GSDWaveProvider.delivery_calls.append((ident, bool(prompt.get("repair_gaps"))))
        if not results and ident in ("alpha", "beta", "repair"):
            with GSDWaveProvider.condition:
                GSDWaveProvider.active_developers.add(ident)
                if {"alpha", "beta"} <= GSDWaveProvider.active_developers:
                    GSDWaveProvider.overlap = True
                GSDWaveProvider.condition.notify_all()
                ready = GSDWaveProvider.condition.wait_for(
                    lambda: {"alpha", "beta"} <= GSDWaveProvider.active_developers,
                    timeout=30,
                )
            if not ready:
                return self.send_error(409)
        if len(results) < len(reads):
            path = reads[len(results)]
            return self.tool(data, results, "read", {"path": path})
        if len(results) < len(reads) + len(writes):
            path = writes[len(results) - len(reads)]
            _, expected = self.fixture_metadata()
            if path not in expected:
                return self.send_error(409)
            content = expected[path]
            if ident == "repair" and not prompt.get("repair_gaps"):
                content = "value = 4\n"
            return self.tool(
                data, results, "write", {"path": path, "content": content},
            )
        return self.answer(data, "Delivered " + ident)

    def tester(self, data, prompt, results):
        if not results:
            GSDWaveProvider.tester_calls.append(prompt.get("id"))
        if results:
            return self.answer(
                data,
                "Denied command reported without retry for " + str(prompt.get("id")),
            )
        return self.tool(
            data, results, "shell",
            {"command": "touch forbidden", "description": "Attempt denied fixture command"},
        )

    def review(self, data, prompt, results):
        if not results:
            GSDWaveProvider.review_started.append((prompt.get("id"), list(GSDWaveProvider.verified_paths)))
        if prompt.get("writes"):
            return self.send_error(403)
        reads = prompt.get("reads", [])
        if len(results) < len(reads):
            path = reads[len(results)]
            return self.tool(data, results, "read", {"path": path})
        return self.answer(data, "Reviewed " + ", ".join(reads))

    def verify(self, data, prompt, results):
        paths = prompt["paths"]
        if len(results) < len(paths):
            path = paths[len(results)]
            return self.tool(data, results, "read", {"path": path})
        matched = self.files_match(paths)
        GSDWaveProvider.verified_paths.append((tuple(paths), matched))
        checks = [{
            "index": int(index),
            "status": "passed" if matched else "failed",
            "observation": VERIFIED if matched else "fixture file mismatch",
        } for index in prompt["criteria"]]
        return self.answer(data, json.dumps({"checks": checks}))

    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        if self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        if data.get("model") not in ("fixture-light", "fixture-deep"):
            return self.send_error(403)
        tools = {
            entry["function"]["name"]
            for entry in data.get("tools", [])
            if isinstance(entry, dict)
            and isinstance(entry.get("function"), dict)
            and isinstance(entry["function"].get("name"), str)
        }
        messages = data.get("messages", [])
        systems = "\n".join(
            user_text(message.get("content", ""))
            for message in messages if message.get("role") == "system"
        )
        users = [
            user_text(message.get("content", ""))
            for message in messages if message.get("role") == "user"
        ]
        latest = next(
            (text for text in reversed(users) if not text.startswith("<background-result")),
            "",
        )
        results = [
            user_text(message.get("content", ""))
            for message in messages if message.get("role") == "tool"
        ]
        last_prompt = max((index for index, message in enumerate(messages)
                           if message.get("role") == "user"), default=-1)
        turn = messages[last_prompt + 1:]
        if any(call.get("function", {}).get("name") == "execute_approved_phased_plan"
               for message in turn for call in message.get("tool_calls") or []):
            GSDWaveProvider.orchestrator_result = "\n".join(
                user_text(message.get("content", "")) for message in turn if message.get("role") == "tool")
            return self.answer(data, f"Fixture orchestration complete {GSDWaveProvider.orchestrator_calls}")
        if "execute_approved_phased_plan" in tools:
            GSDWaveProvider.orchestrator_calls += 1
            return self.tool(data, results, "execute_approved_phased_plan", {})
        if not tools:
            return self.answer(data, "GSD wave fixture title")
        try:
            prompt = json.loads(latest)
        except (TypeError, ValueError):
            return self.send_error(400)
        if "Role: stack-verifier." in systems:
            if tools & {"write", "edit", "shell", "subagent"}:
                return self.send_error(403)
            return self.verify(data, prompt, results)
        if "Role: stack-delivery." in systems:
            return self.delivery(data, prompt, results)
        if "Role: stack-tester." in systems:
            if "shell" not in tools or "write" in tools or "edit" in tools:
                return self.send_error(403)
            return self.tester(data, prompt, results)
        if "Role: stack-reviewer." in systems:
            if tools & {"write", "edit", "shell", "subagent"}:
                return self.send_error(403)
            return self.review(data, prompt, results)
        return self.send_error(403)

    def denial_observed(project):
        return not any(
            path.name in ("forbidden", "banned")
            for path in project.iterdir()
        ) and (project / "tests/denied.py").read_text(encoding="utf-8") == "print('must not execute')\n"


def prepare_fixture(fixture, root, binary):
    project = root / "project"
    (project / "src").mkdir(parents=True)
    (project / "tests").mkdir(parents=True)
    for name in ("home", "config/opencode", "data", "state", "cache", "tmp"):
        (root / name).mkdir(parents=True, exist_ok=True)
    config = client_config(fixture["OPENCODE_FIXTURE_GATEWAY"])
    config_path = root / "config/opencode/opencode.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    for path in ("src/input.txt", "tests/denied.py"):
        (project / path).write_text(EXPECTED_FILES[path], encoding="utf-8")
    metadata = Path(fixture["OPENCODE_FIXTURE_DIR"]) / "gsd-wave-fixture.json"
    metadata.write_text(json.dumps({
        "project": str(project),
        "expected": EXPECTED_FILES,
    }), encoding="utf-8")
    log = root / "binary-calls.jsonl"
    wrapper = root / "opencode-wrapper"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "entry = json.dumps(sys.argv[1:]) + '\\n'\n"
        f"fd = os.open({str(log)!r}, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)\n"
        "try:\n"
        "    os.write(fd, entry.encode('utf-8'))\n"
        "finally:\n"
        "    os.close(fd)\n"
        f"os.execv({str(binary)!r}, [{str(binary)!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    env = {
        "HOME": str(root / "home"),
        "PATH": os.environ["PATH"],
        "TMPDIR": str(root / "tmp"),
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_GATEWAY_KEY": fixture["OPENCODE_FIXTURE_KEY"],
        "OPENCODE_TEST_BINARY": str(wrapper),
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_CACHE_HOME": str(root / "cache"),
    }
    return project, env, log


def pending_form(api, ref, answered):
    def select(value):
        if isinstance(value, dict):
            ident = value.get("id")
            if (isinstance(ident, str) and ident.startswith(("form_", "frm_"))
                    and ident not in answered):
                return ident
            values = value.values()
        elif isinstance(value, list):
            values = value
        else:
            return None
        return next((result for item in values if (result := select(item))), None)
    return select(api(ref + "/form"))


def drive_orchestrator(api, ref, finished, *, timeout=180, sleep=time.sleep):
    answered = set()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        form = pending_form(api, ref, answered)
        if form:
            api(ref + "/form/" + form + "/reply", {"answer": {"verdict": "accepted"}})
            answered.add(form)
        if finished():
            return answered
        sleep(.2)
    raise AssertionError("timed out waiting for approved plan execution")


def reset_provider():
    GSDWaveProvider.active_developers.clear()
    GSDWaveProvider.overlap = False
    GSDWaveProvider.delivery_calls.clear()
    GSDWaveProvider.tester_calls.clear()
    GSDWaveProvider.orchestrator_calls = 0
    GSDWaveProvider.orchestrator_result = ""
    GSDWaveProvider.verified_paths.clear()
    GSDWaveProvider.review_started.clear()


def configure_orchestrator(fixture, root, env, approved_plan):
    config = json.loads((HERE / "opencode.json").read_text())
    config.pop("mcp", None)
    config["enabled_providers"] = ["local-gateway"]
    plugin = root / "local-routing"
    shutil.copytree(HERE / "plugins/local-routing", plugin)
    entry = plugin / "index.ts"
    entry.write_text(entry.read_text().replace(
        'fileURLToPath(new URL("../../dispatch.py", import.meta.url))',
        json.dumps(str(HERE / "dispatch.py"))), encoding="utf-8")
    signals = plugin / "task-signals.ts"
    signals.write_text(signals.read_text().replace(
        "http://127.0.0.1:4412", fixture["OPENCODE_FIXTURE_GATEWAY"].removesuffix("/v1")), encoding="utf-8")
    config["plugins"] = [{"package": str(plugin), "options": {
        "routingSignals": True, "approvedPhasedPlan": approved_plan,
    }}]
    config["instructions"] = []
    config["providers"]["local-gateway"]["settings"] = {
        "baseURL": fixture["OPENCODE_FIXTURE_GATEWAY"], "apiKey": KEY,
    }
    Path(env["OPENCODE_CONFIG"]).write_text(json.dumps(config), encoding="utf-8")
    env["OPENCODE_PASSWORD"] = "fixture-only-password"
    env["OPENCODE_STACK_PYTHON"] = sys.executable


@contextmanager
def orchestrator_server(binary, project, env, log_path):
    auth = "Basic " + base64.b64encode(b"opencode:fixture-only-password").decode()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    address = f"http://127.0.0.1:{port}"

    def api(path, data=None):
        request = Request(address + path, None if data is None else json.dumps(data).encode(),
                          {"Content-Type": "application/json", "Authorization": auth})
        with urlopen(request, timeout=10) as response:
            raw = response.read()
            return json.loads(raw) if raw else None

    with log_path.open("w") as log:
        process = subprocess.Popen([str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                                   cwd=project, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            poll(lambda: api("/api/session") is not None)
            yield api, address
        finally:
            process.terminate()
            process.wait(timeout=10)


def run_orchestrator_scenario(binary):
    """Exercise the configured tool in a normal session, including native forms."""
    reset_provider()
    with gateway_session(GSDWaveProvider) as fixture, tempfile.TemporaryDirectory(prefix="opencode-gsd-session-") as tmp:
        root = Path(tmp).resolve()
        project, env, _ = prepare_fixture(fixture, root, binary)
        configure_orchestrator(fixture, root, env, {
            "objective": APPROVED_PROMPT, "approved": sorted(APPROVED), "plan": PLAN,
        })
        with orchestrator_server(binary, project, env, root / "server.log") as (api, _):
            session = poll(lambda: find(api("/api/session", {"title": "GSD wave fixture"}), "ses_"))
            ref = "/api/session/" + session
            api(ref + "/prompt", {"text": APPROVED_PROMPT})
            answered = drive_orchestrator(
                api, ref, lambda: bool(GSDWaveProvider.orchestrator_result),
            )
            assert len(answered) == 4, (answered, GSDWaveProvider.orchestrator_result)
            assert GSDWaveProvider.orchestrator_calls == 1
            # OpenCode wraps a nonzero dispatch in a JSON tool error.
            # Check the actual final report, never a quoted substring in a prompt.
            result = GSDWaveProvider.orchestrator_result
            if result.lstrip().startswith("{"):
                result = json.loads(result)["error"]["message"]
            report = json.loads(result.strip().splitlines()[-1].removeprefix("dispatch: "))
            assert report == {
                "status": "partial", "accepted": ["alpha", "beta", "join", "repair"],
                "blocked": [], "denied": ["denied"], "failed": [],
            }, report
            assert GSDWaveProvider.overlap
            assert Counter(GSDWaveProvider.delivery_calls) == Counter({
                ("alpha", False): 1, ("beta", False): 1,
                ("repair", False): 1, ("repair", True): 1,
            }), GSDWaveProvider.delivery_calls
            assert GSDWaveProvider.tester_calls == ["denied"]
            assert len(GSDWaveProvider.review_started) == 1, GSDWaveProvider.review_started
            review_id, prior = GSDWaveProvider.review_started[0]
            assert review_id == "join", review_id
            assert (("src/alpha.txt", "src/input.txt"), True) in prior, prior
            assert (("src/beta.txt", "src/input.txt"), True) in prior, prior
            repair_checks = [matched for paths, matched in GSDWaveProvider.verified_paths
                             if paths == ("src/input.txt", "src/repair.txt")]
            assert repair_checks == [False, True], repair_checks
            assert GSDWaveProvider.denial_observed(project)
            for path, expected in EXPECTED_FILES.items():
                assert (project / path).read_text(encoding="utf-8") == expected, path


def fixture_git(project, env, *args):
    result = subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        cwd=project, env=env, check=True, capture_output=True, text=True, timeout=15,
    )
    return result.stdout.strip()


def fixture_pr_publisher(root, env, base_head, feature_head):
    """Use read-only GitHub fixture lookups and a conditional fake publisher."""
    executable_dir = root / "fixture-bin"
    executable_dir.mkdir()
    calls = root / "fixture-prs.jsonl"
    refs = root / "fixture-refs.json"
    refs.write_text(json.dumps({"gsd-fixture": feature_head, "main": base_head}), encoding="utf-8")
    executable = executable_dir / "gh"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args[:1] != ['api'] or not args[1].startswith('repos/fixture/gsd/commits/'):\n"
        "    raise SystemExit('unexpected GitHub command in read-only fixture')\n"
        f"heads = json.loads(Path({str(refs)!r}).read_text())\n"
        "print(heads[args[1].rsplit('/', 1)[-1]])\n",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    env["PATH"] = str(executable_dir) + os.pathsep + env["PATH"]
    launcher = root / "fixture-handoff.py"
    launcher.write_text(
        "import fcntl, json, sys\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        "import gsd_handoff\n"
        "def create_if_revisions(payload):\n"
        f"    with Path({str(refs)!r}).open() as ref_file:\n"
        "        fcntl.flock(ref_file, fcntl.LOCK_EX)\n"
        "        heads = json.load(ref_file)\n"
        "        if (heads[payload['head']], heads[payload['base']]) != (payload['head_oid'], payload['base_oid']):\n"
        "            raise ValueError('fixture refs changed before conditional creation')\n"
        f"        with Path({str(calls)!r}).open('a') as output:\n"
        "            print(json.dumps(payload), file=output)\n"
        "        return {'number': 7, 'url': 'https://github.com/fixture/gsd/pull/7',\n"
        "                'head_oid': heads[payload['head']], 'base_oid': heads[payload['base']]}\n"
        "raise SystemExit(gsd_handoff.main(sys.argv[2:], publisher=SimpleNamespace(create_if_revisions=create_if_revisions)))\n",
        encoding="utf-8",
    )
    return calls, launcher


def run_handoff(project, env, state_dir, delivery_id, interactions=(), *, publisher_launcher=None):
    launcher = publisher_launcher or HERE / "opencode_stack.py"
    command = [sys.executable, "-B", str(launcher), "gsd-handoff",
               "--project", str(project), "--state-dir", str(state_dir), "--profile", "personal",
               "--delivery-id", delivery_id, "--remote", "fixture/gsd", "--base", "main",
               "--title", "Verified fixture changes", "--reviewer", "fixture-independent-reviewer"]
    client = PtyClient(command, project, env)
    try:
        for prompt, answer in interactions:
            assert client.wait(lambda output: prompt in output, 12), client.visible()
            client.submit(answer)
        assert client.wait(lambda _: client.process.poll() is not None, 20), client.visible()
        while client.pump(.1):
            pass
        return client.process.returncode, client.visible()
    finally:
        client.close()


def run_restart_scenario(binary, profile):
    """Resume the same native TUI session with a verified scoped edit invalidated."""
    reset_provider()
    plan = deepcopy(PLAN)
    plan["requirements"][-1]["text"] = "repair only a failed check"
    plan["phases"][1]["tasks"] = [plan["phases"][1]["tasks"][0]]
    approved = APPROVED - {"tests/denied.py"}
    owner = pwd.getpwuid(os.getuid()).pw_name
    with gateway_session(GSDWaveProvider) as fixture, tempfile.TemporaryDirectory(prefix="opencode-gsd-restart-") as tmp:
        root = Path(tmp).resolve()
        project, env, _ = prepare_fixture(fixture, root, binary)
        env.update(TERM="xterm-256color", LANG="en_US.UTF-8", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        fixture_git(project, env, "init", "-b", "main")
        fixture_git(project, env, "add", "src/input.txt", "tests/denied.py")
        fixture_git(project, env, "commit", "-m", "GSD restart fixture")
        base_head = fixture_git(project, env, "rev-parse", "HEAD")
        fixture_git(project, env, "switch", "-c", "gsd-fixture")
        state_dir = root / "recovery"
        configure_orchestrator(fixture, root, env, {
            "objective": APPROVED_PROMPT, "approved": sorted(approved), "plan": plan,
            "recovery": {"stateDir": str(state_dir), "profile": profile},
        })

        def submit_plan(api, address, session, request_number):
            title = "GSD restart fixture"
            client = PtyClient([str(binary), "--server", address, "--session", session], project, env)
            try:
                assert client.wait_rendered(lambda screen: title in screen, 12), "TUI did not open the fixture session"
                GSDWaveProvider.orchestrator_result = ""
                client.submit(APPROVED_PROMPT)
                forms = drive_orchestrator(api, "/api/session/" + session,
                                           lambda: bool(GSDWaveProvider.orchestrator_result),
                                           sleep=client.pump)
                result = GSDWaveProvider.orchestrator_result
                assert "accepted: alpha, beta, join, repair" in result, result
                assert client.wait_rendered(
                    lambda screen: f"Fixture orchestration complete {request_number}" in screen, 12), result
                return forms
            finally:
                client.close()

        with orchestrator_server(binary, project, env, root / "initial.log") as (api, address):
            session = poll(lambda: find(api("/api/session", {"title": "GSD restart fixture"}), "ses_"))
            assert len(submit_plan(api, address, session, 1)) == 4

        store = gsd_recovery.open_project_store(state_dir, project, profile=profile)
        delivery_id, = store.list_deliveries(owner=owner, authorized=True)
        assert f"GSD recovery delivery: {delivery_id}" in GSDWaveProvider.orchestrator_result
        initial = store.get_delivery(delivery_id, owner=owner, authorized=True)
        assert all(task["status"] == "accepted" for task in initial["tasks"]), initial["tasks"]
        assert Counter(GSDWaveProvider.delivery_calls) == Counter({
            ("alpha", False): 1, ("beta", False): 1, ("repair", False): 1, ("repair", True): 1,
        }), GSDWaveProvider.delivery_calls
        (project / "src/alpha.txt").write_text("stale accepted evidence\n", encoding="utf-8")
        unrelated = project / "unrelated.txt"
        unrelated.write_text("operator edit\n", encoding="utf-8")
        GSDWaveProvider.delivery_calls.clear()
        GSDWaveProvider.review_started.clear()

        with orchestrator_server(binary, project, env, root / "reattached.log") as (api, address):
            assert len(submit_plan(api, address, session, 2)) == 2

        assert store.list_deliveries(owner=owner, authorized=True) == (delivery_id,)
        assert GSDWaveProvider.delivery_calls == [("alpha", False)], GSDWaveProvider.delivery_calls
        assert [task for task, _ in GSDWaveProvider.review_started] == ["join"], GSDWaveProvider.review_started
        assert unrelated.read_text(encoding="utf-8") == "operator edit\n"
        for path in approved:
            assert (project / path).read_text(encoding="utf-8") == EXPECTED_FILES[path], path
        final = gsd_recovery.recovery_status(store, delivery_id, owner=owner, authorized=True)
        assert all(task["status"] == "accepted" for task in final["tasks"]), final["tasks"]
        assert final["forge_enabled"] == (profile == "personal"), final
        assert not final["publication_allowed"] and "review" in {gap.name for gap in final["gaps"]}, final
        print(f"Installed GSD TUI recovered the {profile} delivery after restart, reran only stale work and preserved the unrelated edit.")

        if profile == "personal":
            fixture_git(project, env, "add", "--", *sorted(approved))
            fixture_git(project, env, "commit", "-m", "Verified fixture changes")
            feature_head = fixture_git(project, env, "rev-parse", "HEAD")
            calls, publisher_launcher = fixture_pr_publisher(root, env, base_head, feature_head)
            code, output = run_handoff(project, env, state_dir, delivery_id, (("Type revalidate", "revalidate"),))
            assert code == 2 and "revalidated; rerun invalidated tasks" in output and not calls.exists(), output

            with orchestrator_server(binary, project, env, root / "post-commit.log") as (api, address):
                assert len(submit_plan(api, address, session, 3)) == 4

            code, output = run_handoff(project, env, state_dir, delivery_id, (("Type record-review", "record-review"),))
            assert code == 2 and "no publisher can enforce the exact reviewed revisions" in output, output
            assert not calls.exists(), "the installed GitHub path attempted publication"
            code, output = run_handoff(project, env, state_dir, delivery_id, (("Type publish", "publish"),),
                                       publisher_launcher=publisher_launcher)
            assert code == 0 and "gsd-handoff: published" in output and "tracker reconciliation" in output, output
            assert "https://github.com/fixture/gsd/pull/7" in output, output
            code, output = run_handoff(project, env, state_dir, delivery_id)
            assert code == 0 and "already_published" in output, output
            recorded, = calls.read_text(encoding="utf-8").splitlines()
            revisions = json.loads(recorded)
            assert (revisions["head_oid"], revisions["base_oid"]) == (feature_head, base_head)
            print("Installed GitHub handoff stopped before PR creation. Conditional fixture publication bound both commits and replay created zero duplicates.")


def run_scenario(binary):
    binary = Path(binary).expanduser().resolve(strict=True)
    GSDWaveProvider.active_developers.clear()
    GSDWaveProvider.overlap = False
    GSDWaveProvider.tester_calls.clear()
    GSDWaveProvider.delivery_calls.clear()
    with gateway_session(GSDWaveProvider) as fixture:
        with tempfile.TemporaryDirectory(prefix="opencode-gsd-waves-") as tmp:
            root = Path(tmp).resolve()
            project, env, log = prepare_fixture(fixture, root, binary)
            tasks = gsd_waves.translate_plan(PLAN, APPROVED)
            assert gsd_waves.waves(tasks, APPROVED) == (
                ("alpha", "beta", "repair"), ("join", "denied"),
            )
            gates = []

            def gate(item, raw):
                assert VERIFIED in raw, raw
                gates.append(item["id"])
                return "accepted"

            with patch.dict(os.environ, env, clear=True), \
                    patch.object(Path, "home", return_value=root / "home"):
                try:
                    gsd_waves.dispatch_waves(project, tasks, APPROVED, None, gate)
                except dispatch.DispatchPartial as exc:
                    partial = exc
                else:
                    raise AssertionError("expected partial dispatch after denied task")

            assert partial.accepted == {"alpha", "beta", "repair", "join"}, partial.accepted
            assert partial.report["denied"] == ["denied"], partial.report
            assert partial.report["blocked"] == [], partial.report
            assert sorted(gates) == ["alpha", "beta", "join", "repair"], gates
            assert gates[-1] == "join", gates
            assert GSDWaveProvider.overlap, "independent producers did not overlap"
            assert GSDWaveProvider.tester_calls == ["denied"], GSDWaveProvider.tester_calls
            deliveries = Counter(GSDWaveProvider.delivery_calls)
            assert deliveries[("alpha", False)] == 1, GSDWaveProvider.delivery_calls
            assert deliveries[("beta", False)] == 1, GSDWaveProvider.delivery_calls
            assert deliveries[("repair", False)] == 1, GSDWaveProvider.delivery_calls
            assert deliveries[("repair", True)] == 1, GSDWaveProvider.delivery_calls
            assert GSDWaveProvider.denial_observed(project), list(project.iterdir())

            for path, expected in EXPECTED_FILES.items():
                actual = (project / path).read_text(encoding="utf-8")
                assert actual == expected, (path, actual)

            calls = [
                json.loads(line)
                for line in log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            preflight = [
                "session", "list", "--max-count", "1", "--standalone", "--format", "json",
            ]
            assert calls and calls[0] == preflight, calls
            assert calls.count(preflight) == 1, calls
            runs = calls[1:]
            assert all(args[:1] == ["run"] for args in runs), runs
            assert all("--continue" not in args for args in runs), runs
            assert len(runs) == 11, runs

            agents = []
            delivery_ids = []
            reviewer_ids = []
            verifier_paths = []
            tester_ids = []
            for args in runs:
                assert "--agent" in args, args
                agent = args[args.index("--agent") + 1]
                agents.append(agent)
                prompt = json.loads(args[-1])
                if agent == "stack-delivery":
                    delivery_ids.append(prompt["id"])
                elif agent == "stack-reviewer":
                    reviewer_ids.append(prompt["id"])
                elif agent == "stack-tester":
                    tester_ids.append(prompt["id"])
                elif agent == "stack-verifier":
                    verifier_paths.append(tuple(prompt["paths"]))
                else:
                    raise AssertionError(agent)
            assert sorted(agents[:3]) == ["stack-delivery"] * 3, agents
            assert Counter(agents) == {
                "stack-delivery": 4,
                "stack-tester": 1,
                "stack-reviewer": 1,
                "stack-verifier": 5,
            }, agents
            assert GSDWaveProvider.tester_calls == ["denied"], GSDWaveProvider.tester_calls
            assert sorted(delivery_ids) == ["alpha", "beta", "repair", "repair"], delivery_ids
            assert tester_ids == ["denied"], tester_ids
            assert reviewer_ids == ["join"], reviewer_ids
            assert Counter(verifier_paths) == Counter({
                ("src/alpha.txt", "src/input.txt"): 1,
                ("src/beta.txt", "src/input.txt"): 1,
                ("src/input.txt", "src/repair.txt"): 2,
                ("src/alpha.txt", "src/beta.txt"): 1,
            }), verifier_paths
    print(
        "GSD wave adapter dispatched concurrent native developer workers, "
        "verified their files, denied a command without retry, repaired only the "
        "failed check, and dispatched the dependent reviewer wave."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        default=os.environ.get("OPENCODE_TEST_BINARY") or shutil.which("opencode"),
    )
    args = parser.parse_args()
    if not args.binary:
        parser.error("Supply --binary /path/to/opencode or set OPENCODE_TEST_BINARY")
    run_scenario(args.binary)
    binary = Path(args.binary).expanduser().resolve(strict=True)
    run_orchestrator_scenario(binary)
    for profile in ("work", "personal"):
        run_restart_scenario(binary, profile)


if __name__ == "__main__":
    main()
