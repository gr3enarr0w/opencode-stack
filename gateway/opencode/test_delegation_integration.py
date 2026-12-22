"""Check native delegation through an isolated LiteLLM Auto route."""

import json
import os
from pathlib import Path
import re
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
FOLLOW_PARENT = "followup-" + secrets.token_hex(6)
ASSIGNMENT = "assignment-" + secrets.token_hex(6)
DECISION_ONE = "decision-one-" + secrets.token_hex(6)
DECISION_TWO = "decision-two-" + secrets.token_hex(6)
BLOCKER_ONE = "blocker-one-" + secrets.token_hex(6)
BLOCKER_TWO = "blocker-two-" + secrets.token_hex(6)
FINAL = "final-" + secrets.token_hex(6)
ACCEPTED = "accepted-" + secrets.token_hex(6)


def has_line(users, text):
    return any(text in user.splitlines() for user in users)


COMPLETED = re.compile(
    r'<background-result kind="subagent" sessionID="(ses_[^"]+)" state="completed"[^>]*>'
    r'(.*?)</background-result>',
    re.DOTALL,
)
FOLLOW_RESULTS = (BLOCKER_ONE, BLOCKER_TWO, FINAL)
FOLLOW_DISPATCHES = (
    ("follow-dispatch", "Inspect synthetic blocker", ASSIGNMENT),
    ("follow-followup-1", "Resolve first blocker", DECISION_ONE),
    ("follow-followup-2", "Resolve second blocker", DECISION_TWO),
)


def completed_results(users):
    return [match.groups() for user in users for match in COMPLETED.finditer(user)]


def tool_call_count(messages):
    return sum(len(message.get("tool_calls") or []) for message in messages)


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
        elif FOLLOW_PARENT in users:
            if tools != {"subagent"}:
                return self.send_error(403)
            results = completed_results(users)
            completed = len(results)
            dispatches = tool_call_count(messages)
            result_order = [tuple(token for token in FOLLOW_RESULTS if token in body)
                            for _, body in results]
            if (
                result_order != [(token,) for token in FOLLOW_RESULTS[:completed]]
                or len({session_id for session_id, _ in results}) > 1
                or dispatches not in (completed, completed + 1)
                or dispatches > len(FOLLOW_DISPATCHES)
            ):
                with (self.server.directory / "requests").open("a") as log:
                    log.write(f"follow-invalid: {dispatches=} {results=}\n")
                return self.send_error(400)
            # The CLI can prompt the parent before the in-flight worker reports back.
            if dispatches == completed + 1:
                pass  # Keep Pending and do not dispatch again.
            elif completed == len(FOLLOW_RESULTS):
                stage = "follow-accepted"
                delta["content"] = ACCEPTED
            else:
                stage, description, prompt = FOLLOW_DISPATCHES[completed]
                args = {"agent": "implementer", "description": description, "prompt": prompt}
                if results:
                    args["sessionID"] = results[-1][0]
                call_id = f"call_followup_{completed}"
                delta = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "subagent", "arguments": json.dumps(args)},
                        }
                    ],
                }
                finish = "tool_calls"
        elif (
            has_line(users, ASSIGNMENT)
            or has_line(users, DECISION_ONE)
            or has_line(users, DECISION_TWO)
        ):
            if tools or any(message.get("tool_calls") for message in messages):
                return self.send_error(403)
            history = "\n".join(str(message.get("content", "")) for message in messages)
            if has_line(users, DECISION_TWO):
                if not all(
                    token in history
                    for token in (ASSIGNMENT, BLOCKER_ONE, DECISION_ONE, BLOCKER_TWO)
                ):
                    return self.send_error(400)
                stage = "follow-child-3"
                delta["content"] = FINAL
            elif has_line(users, DECISION_ONE):
                if ASSIGNMENT not in history or BLOCKER_ONE not in history:
                    return self.send_error(400)
                stage = "follow-child-2"
                delta["content"] = BLOCKER_TWO
            else:
                stage = "follow-child-1"
                delta["content"] = BLOCKER_ONE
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


def run_cli(gateway, config, title, prompt):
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
        return subprocess.run(
            [
                os.environ["OPENCODE_TEST_BINARY"],
                "run",
                "--standalone",
                "--format",
                "json",
                "--title",
                title,
                prompt,
            ],
            env=env,
            cwd=root / "project",
            timeout=45,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )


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
    result = run_cli(gateway, config, "Delegation regression", PARENT)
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


def exercise_followups(gateway):
    deny = {"action": "*", "resource": "*", "effect": "deny"}
    config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
    config["permissions"] = [
        deny,
        {"action": "subagent", "resource": "*", "effect": "allow"},
    ]
    config["agents"] = {
        "implementer": {
            "mode": "subagent",
            "model": "local-gateway/auto",
            "description": "Inspect a synthetic assignment",
            "steps": 4,
            "permissions": [deny],
        }
    }
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests"
    log.write_text("")
    result = run_cli(gateway, config, "Delegation follow-up regression", FOLLOW_PARENT)
    stages = log.read_text().splitlines()
    assert result.returncode == 0, (stages, result.returncode, result.stderr, result.stdout)
    assert [stage for stage in stages if stage != "background"] == [
        "follow-dispatch",
        "follow-child-1",
        "follow-followup-1",
        "follow-child-2",
        "follow-followup-2",
        "follow-child-3",
        "follow-accepted",
    ], stages
    events = [json.loads(line) for line in result.stdout.splitlines()]
    calls = [
        (e["part"]["tool"], e["part"]["state"]["status"]) for e in events if e["type"] == "tool_use"
    ]
    assert calls == [("subagent", "completed")] * 3, (stages, calls)
    texts = [e["part"]["text"] for e in events if e["type"] == "text"]
    assert texts and texts[-1] == ACCEPTED and ACCEPTED not in texts[:-1], (stages, texts)
    last = events[-1]
    assert last["type"] == "step_finish" and last["part"]["reason"] == "stop", (stages, last)


if __name__ == "__main__":
    with gateway_session(DelegationProvider) as fixture:
        exercise(fixture, False)
        exercise(fixture, True)
        exercise_followups(fixture)
    print("OpenCode refused delegation without permission and resumed after one tool-free child.")
    print("OpenCode continued one worker through two blockers to a final accepted result.")
