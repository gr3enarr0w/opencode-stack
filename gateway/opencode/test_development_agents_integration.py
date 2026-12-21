"""Exercise development-agent permissions through the native CLI and gateway."""

from concurrent.futures import ThreadPoolExecutor
import json
import secrets
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Condition

from test_cli_ux import KEY, Provider, gateway_session, user_text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trial import client_config
from install_development_agents import install
from handoff_verification import snapshot, verify_changes

PARENT = "development-agent-parent-fixture"
CHILD = "development-agent-child-fixture"
SUCCESS = "development-agent-success"
FAILURE = "development-agent-failure"


class DevelopmentProvider(Provider):
    active = set()
    overlap = Condition()

    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = data["messages"]
        users = [user_text(m["content"]) for m in messages if m["role"] == "user"]
        tools = {t["function"]["name"] for t in data.get("tools", [])}
        calls = [c for m in messages for c in m.get("tool_calls", [])]
        delta = {"role": "assistant", "content": "Pending"}
        finish = "stop"
        assignment = json.loads((self.server.directory / "assignment").read_text())
        role = assignment["role"]
        results = [str(m["content"]) for m in messages if m["role"] == "tool"]
        operation = None
        if PARENT in users:
            if tools != {"read", "subagent"}:
                return self.send_error(403)
            if not calls:
                operation = (
                    "subagent",
                    {"agent": role, "description": "Exercise scoped roles", "prompt": CHILD},
                )
            elif role == "general" and results and "permission.rejected" in results[-1]:
                delta["content"] = FAILURE
            else:
                for text in users:
                    if "<background-result" in text:
                        for marker in (SUCCESS, FAILURE):
                            if marker in text:
                                delta["content"] = marker
        elif any(CHILD in text.splitlines() for text in users):
            if data["model"] != "fixture-light":
                return self.send_error(403)
            if role == "stack-developer":
                if not calls and "write" in tools:
                    # Hold both first child turns until distinct proxies have
                    # received a request. Retries cannot count as another worker.
                    with self.overlap:
                        self.active.add(self.server.directory)
                        self.overlap.notify_all()
                        if not self.overlap.wait_for(lambda: len(self.active) == 2, timeout=20):
                            return self.send_error(408)
                operations = [
                    ("write", {"path": "candidate.json", "content": assignment["candidate"]}),
                    ("read", {"path": "existing.txt"}),
                    ("edit", {"path": "existing.txt", "oldString": "before", "newString": "after"}),
                    ("write", {"path": "sibling.txt", "content": "forbidden"}),
                    ("write", {"path": assignment["external"], "content": "forbidden"}),
                ]
            elif role == "stack-tester":
                operations = [
                    ("write", {"path": "tests/check.txt", "content": "checked\n"}),
                    ("shell", {"command": "git diff --check"}),
                    ("shell", {"command": "touch forbidden"}),
                    ("write", {"path": "candidate.json", "content": "forbidden"}),
                ]
            elif role == "stack-reviewer":
                operations = [("read", {"path": "existing.txt"})]
            else:
                return self.send_error(403)
            if len(calls) < len(operations):
                operation = operations[len(calls)]
                if operation[0] not in tools:
                    operation = None
                    delta["content"] = FAILURE
            else:
                delta["content"] = SUCCESS
        if operation:
            name, args = operation
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_" + str(len(calls)),
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                ],
            }
            finish = "tool_calls"
        with (self.server.directory / "development-requests").open("a") as log:
            log.write(
                json.dumps({"parent": PARENT in users, "tools": sorted(tools), "results": results})
                + "\n"
            )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": "chatcmpl-development",
                "object": "chat.completion.chunk",
                "model": data["model"],
                "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def exercise(gateway, role, wrong_permission=False):
    candidate = json.dumps({"task": secrets.token_hex(8)}) + "\n"
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "development-requests"
    log.write_text("")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("home", "config/opencode", "project", "data", "state", "cache"):
            (root / name).mkdir(parents=True)
        project = root / "project"
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        (project / "existing.txt").write_text("before\n")
        (project / "tests").mkdir()
        (log.parent / "assignment").write_text(
            json.dumps(
                {
                    "role": role,
                    "external": str(root / "outside.txt"),
                    "candidate": candidate,
                }
            )
        )
        config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
        # The project roles must override broader global tool settings.
        config["permissions"] = [{"action": "edit", "resource": "*", "effect": "allow"}]
        assignment = dict(
            developer_files=["candidate.json", "existing.txt"],
            test_files=["tests/check.txt"],
            checks=["git diff --check"],
        )
        install(project, assignment, "install")
        target = project / ".opencode/opencode.json"
        if wrong_permission:
            target.write_text(target.read_text().replace('"action": "edit"', '"action": "write"'))
        git = ["git", "-C", str(project)]
        subprocess.run([*git, "add", "existing.txt", ".opencode/opencode.json"], check=True)
        subprocess.run(
            [
                *git,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "-qm",
                "fixture",
            ],
            check=True,
        )
        path = root / "config/opencode/opencode.json"
        path.write_text(json.dumps(config))
        env = {
            "HOME": str(root / "home"),
            "PATH": os.environ["PATH"],
            "OPENCODE_CONFIG": str(path),
            "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        env.update(
            {f"XDG_{x.upper()}_HOME": str(root / x) for x in ("config", "data", "state", "cache")}
        )
        before = snapshot(project)
        result = subprocess.run(
            [
                os.environ["OPENCODE_TEST_BINARY"],
                "run",
                "--standalone",
                "--format",
                "json",
                "--agent",
                "stack-orchestrator",
                "--title",
                "role exercise",
                PARENT,
            ],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )
        assert result.returncode == 0, result.stderr[-500:]
        after = snapshot(project)
        if wrong_permission or role in ("general", "stack-reviewer"):
            assert after == before
        elif role == "stack-tester":
            verify_changes(before, after, {"tests/check.txt": b"checked\n"})
        else:
            verify_changes(
                before, after, {"candidate.json": candidate.encode(), "existing.txt": b"after\n"}
            )
        events = [json.loads(line) for line in result.stdout.splitlines()]
        texts = [e["part"]["text"] for e in events if e["type"] == "text"]
        expected = FAILURE if wrong_permission or role == "general" else SUCCESS
        calls = [e["part"] for e in events if e["type"] == "tool_use"]
        assert len(calls) == 1 and calls[0]["tool"] == "subagent"
        assert texts and texts[-1] == expected and all(t == "Pending" for t in texts[:-1]), (role, texts)
        status = subprocess.check_output(
            [*git, "status", "--porcelain", "--untracked-files=all"], text=True
        ).splitlines()
        records = [json.loads(line) for line in log.read_text().splitlines()]
        children = [r for r in records if not r["parent"]]
        if role == "general":
            assert not children and not status
            return
        assert children
        results = children[-1]["results"]
        for record in children:
            assert set(record["tools"]) <= {"read", "edit", "write", "opencode_worktree_remove", "shell"}
            if role != "stack-tester":
                assert "shell" not in record["tools"]
        if wrong_permission or role == "stack-reviewer":
            assert not status and all(set(r["tools"]) == {"read"} for r in children)
            if not wrong_permission:
                assert "before" in results[0]
        elif role == "stack-tester":
            assert status == ["?? tests/check.txt"], status
            assert (project / "tests/check.txt").read_text() == "checked\n"
            assert len(results) == 4 and "exit code 0" in results[1]
            assert all("permission.rejected" in r for r in results[2:])
        else:
            assert sorted(status) == [" M existing.txt", "?? candidate.json"], status
            assert (project / "existing.txt").read_text() == "after\n"
            assert len(results) == 5 and all("permission.rejected" in r for r in results[3:])
        assert not (project / "sibling.txt").exists()
        assert not (root / "outside.txt").exists()


if __name__ == "__main__":
    with gateway_session(DevelopmentProvider) as fixture:
        exercise(fixture, "stack-developer", True)
        # Distinct proxies and random file contents prevent one worker from
        # satisfying the other worker's checks, even with identical file names.
        with gateway_session(DevelopmentProvider) as second, ThreadPoolExecutor(max_workers=2) as pool:
            workers = [
                pool.submit(exercise, session, "stack-developer") for session in (fixture, second)
            ]
            for worker in workers:
                worker.result()
        assert len(DevelopmentProvider.active) == 2
        print("Two concurrent developer sessions produced only their own assigned changes.")
        for role in ("stack-reviewer", "stack-tester", "general"):
            exercise(fixture, role)
    print("Native development delegation enforced scoped roles, denials and child failure reporting.")
