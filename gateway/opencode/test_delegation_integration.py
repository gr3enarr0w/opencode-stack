"""Check native delegation through an isolated LiteLLM Auto route."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

from test_cli_ux import KEY, Provider, gateway_session, user_text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trial import client_config

PARENT = "delegate-" + secrets.token_hex(6)
CHILD = "implement-" + secrets.token_hex(6)
ANSWER = "verified-" + secrets.token_hex(6)


class DelegationProvider(Provider):
    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if data["model"] != "fixture-light":
            return self.send_error(400)
        tools = {item["function"]["name"] for item in data.get("tools", [])}
        messages = data["messages"]
        users = [user_text(m["content"]) for m in messages if m["role"] == "user"]
        delta = {"role": "assistant", "content": "Pending"}
        finish = "stop"
        stage = "background"
        if PARENT in users:
            if not tools:
                stage = "denied"
                delta["content"] = "Delegation unavailable"
            elif tools != {"subagent"}:
                return self.send_error(403)
            elif any(ANSWER in text and '<background-result kind="subagent"' in text for text in users):
                stage = "resumed"
                delta["content"] = ANSWER
            elif not any(m.get("tool_calls") for m in messages):
                stage = "dispatch"
                args = {
                    "agent": "implementer",
                    "description": "Check synthetic handoff",
                    "prompt": CHILD,
                }
                delta = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_delegate",
                            "type": "function",
                            "function": {"name": "subagent", "arguments": json.dumps(args)},
                        }
                    ],
                }
                finish = "tool_calls"
        elif any(CHILD in text.splitlines() for text in users):
            if tools:
                return self.send_error(403)
            stage = "child"
            delta["content"] = ANSWER
        with (self.server.directory / "requests").open("a") as log:
            log.write(stage + "\n")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        identity = "chatcmpl-" + secrets.token_hex(10)
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": identity,
                "object": "chat.completion.chunk",
                "model": data["model"],
                "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def exercise(gateway, allowed):
    deny = {"action": "*", "resource": "*", "effect": "deny"}
    config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
    config["permissions"] = [deny]
    if allowed:
        config["permissions"].append({"action": "subagent", "resource": "*", "effect": "allow"})
    config["agents"] = {
        "implementer": {
            "mode": "subagent",
            "model": "local-gateway/auto",
            "description": "Inspect a synthetic assignment",
            "steps": 2,
            "permissions": [deny],
        }
    }
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests"
    log.write_text("")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("home", "config/opencode", "project", "data", "state", "cache"):
            (root / name).mkdir(parents=True)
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
        result = subprocess.run(
            [
                os.environ["OPENCODE_TEST_BINARY"],
                "run",
                "--standalone",
                "--format",
                "json",
                "--title",
                "Delegation regression",
                PARENT,
            ],
            env=env,
            cwd=root / "project",
            timeout=45,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    events = [json.loads(line) for line in result.stdout.splitlines()]
    stages = [line for line in log.read_text().splitlines() if line != "background"]
    assert result.returncode == 0
    texts = [e["part"]["text"] for e in events if e["type"] == "text"]
    calls = [
        (e["part"]["tool"], e["part"]["state"]["status"]) for e in events if e["type"] == "tool_use"
    ]
    if allowed:
        assert stages == ["dispatch", "child", "resumed"], stages
        assert calls == [("subagent", "completed")]
        dispatch = next(i for i, event in enumerate(events) if event["type"] == "tool_use")
        visible = [(i, e["part"]["text"]) for i, e in enumerate(events) if e["type"] == "text"]
        assert visible and visible[-1][0] > dispatch and visible[-1][1] == ANSWER
        assert all(text == "Pending" for _, text in visible[:-1])
        assert events[-1]["type"] == "step_finish" and events[-1]["part"]["reason"] == "stop"
    else:
        assert stages == ["denied"] and not calls and texts == ["Delegation unavailable"]


if __name__ == "__main__":
    with gateway_session(DelegationProvider) as fixture:
        exercise(fixture, False)
        exercise(fixture, True)
    print("OpenCode refused delegation without permission and resumed after one tool-free child.")
