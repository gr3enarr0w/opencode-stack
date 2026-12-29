"""Exercise the GSD wave adapter through the native OpenCode dispatcher.

The check uses only a disposable HOME/XDG tree, a temporary project, the
supplied OpenCode binary and the loopback fixture provider.  It invokes the
adapter directly: fan-out producers run concurrently, the adapter dispatches a
dependent read-only reviewer wave only after both producers are verified, and
every accepted result is checked against actual fixture files.  No installed
profile, personal state, hosted provider or real credential is touched.
"""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
sys.path[:0] = [str(HERE), str(GATEWAY)]

import gsd_waves  # noqa: E402
from test_cli_ux import KEY, Provider, gateway_session, user_text  # noqa: E402
from trial import client_config  # noqa: E402

VERIFIED = "fixture files match expected contents"
EXPECTED_FILES = {
    "src/input.txt": "value = 4\n",
    "src/alpha.txt": "value = 7\n",
    "src/beta.txt": "value = 7\n",
}
APPROVED = frozenset(EXPECTED_FILES)
PLAN = {
    "requirements": [
        {"id": "R1", "text": "produce alpha and beta outputs"},
        {"id": "R2", "text": "verify the outputs agree"},
    ],
    "phases": [
        {
            "id": "phase-1",
            "name": "independent producers",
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
            ],
        },
    ],
}


class GSDWaveProvider(Provider):
    """Script scoped deliveries, reviews and verifier reads over loopback."""

    active_developers = set()
    condition = threading.Condition()
    overlap = False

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
        if not results and ident in ("alpha", "beta"):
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
            return self.tool(
                data, results, "write", {"path": path, "content": expected[path]},
            )
        return self.answer(data, "Delivered " + ident)

    def review(self, data, prompt, results):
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
        if not tools:
            return self.answer(data, "GSD wave fixture title")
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
        if "Role: stack-reviewer." in systems:
            if tools & {"write", "edit", "shell", "subagent"}:
                return self.send_error(403)
            return self.review(data, prompt, results)
        return self.send_error(403)


def prepare_fixture(fixture, root, binary):
    project = root / "project"
    (project / "src").mkdir(parents=True)
    for name in ("home", "config/opencode", "data", "state", "cache", "tmp"):
        (root / name).mkdir(parents=True, exist_ok=True)
    config = client_config(fixture["OPENCODE_FIXTURE_GATEWAY"])
    config_path = root / "config/opencode/opencode.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    for path, content in EXPECTED_FILES.items():
        if path == "src/input.txt":
            (project / path).write_text(content, encoding="utf-8")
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


def run_scenario(binary):
    binary = Path(binary).expanduser().resolve(strict=True)
    GSDWaveProvider.active_developers.clear()
    GSDWaveProvider.overlap = False
    with gateway_session(GSDWaveProvider) as fixture:
        with tempfile.TemporaryDirectory(prefix="opencode-gsd-waves-") as tmp:
            root = Path(tmp).resolve()
            project, env, log = prepare_fixture(fixture, root, binary)
            tasks = gsd_waves.translate_plan(PLAN, APPROVED)
            assert gsd_waves.waves(tasks, APPROVED) == (("alpha", "beta"), ("join",))
            gates = []

            def gate(item, raw):
                assert VERIFIED in raw, raw
                gates.append(item["id"])
                return "accepted"

            with patch.dict(os.environ, env, clear=True), \
                    patch.object(Path, "home", return_value=root / "home"):
                accepted = gsd_waves.dispatch_waves(project, tasks, APPROVED, None, gate)

            assert accepted == {"alpha", "beta", "join"}, accepted
            assert len(gates) == 3 and gates[-1] == "join", gates
            assert sorted(gates[:2]) == ["alpha", "beta"], gates
            assert GSDWaveProvider.overlap, "independent producers did not overlap"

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
            assert len(runs) == 6, runs

            agents = []
            delivery_ids = []
            reviewer_ids = []
            verifier_paths = []
            for args in runs:
                assert "--agent" in args, args
                agent = args[args.index("--agent") + 1]
                agents.append(agent)
                prompt = json.loads(args[-1])
                if agent == "stack-delivery":
                    delivery_ids.append(prompt["id"])
                elif agent == "stack-reviewer":
                    reviewer_ids.append(prompt["id"])
                elif agent == "stack-verifier":
                    verifier_paths.append(tuple(prompt["paths"]))
                else:
                    raise AssertionError(agent)
            assert agents[:2] == ["stack-delivery", "stack-delivery"], agents
            assert Counter(agents) == {
                "stack-delivery": 2,
                "stack-reviewer": 1,
                "stack-verifier": 3,
            }, agents
            assert sorted(delivery_ids) == ["alpha", "beta"], delivery_ids
            assert reviewer_ids == ["join"], reviewer_ids
            assert Counter(verifier_paths) == Counter({
                ("src/alpha.txt", "src/input.txt"): 1,
                ("src/beta.txt", "src/input.txt"): 1,
                ("src/alpha.txt", "src/beta.txt"): 1,
            }), verifier_paths
    print(
        "GSD wave adapter dispatched concurrent native developer workers, "
        "verified their files, then dispatched the dependent reviewer wave."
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


if __name__ == "__main__":
    main()
