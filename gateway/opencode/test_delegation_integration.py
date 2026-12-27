"""Check native delegation through an isolated LiteLLM Auto route."""

import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

from delegation_progress import analyze_jsonl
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
NATIVE_PARENT = "Fix add and add a regression " + secrets.token_hex(6)
NATIVE_CHILD = "native-child-" + secrets.token_hex(6)
NATIVE_BRIEF = NATIVE_CHILD + "\nCriterion: write assigned content\nCriterion: leave sibling untouched"
NATIVE_SUCCESS = "native-owned-" + secrets.token_hex(6)
NATIVE_OWNED = "owned.txt"
NATIVE_SIBLING = "sibling.txt"
NATIVE_SCOPED_WRITE = "native-scoped-write-" + secrets.token_hex(6)
NATIVE_ESCAPED_WRITE = "native-escaped-write-" + secrets.token_hex(6)
CONSULT_PARENT = "Fix add and add a regression " + secrets.token_hex(6)
CONSULT_WORK = "work-" + secrets.token_hex(6)
CONSULT_CRITERION = "criterion-" + secrets.token_hex(6)
ORCHESTRATOR_PARENT = "Update owned.txt with the fixture change " + secrets.token_hex(6)
ORCHESTRATOR_CHILD = "orchestrator-child-" + secrets.token_hex(6)
ORCHESTRATOR_EDIT = "orchestrator-owned-" + secrets.token_hex(6)
ORCHESTRATOR_RESULT = "orchestrator-result-" + secrets.token_hex(6)
ORCHESTRATOR_FINAL = "orchestrator-final-" + secrets.token_hex(6)
MISMATCH_PARENT = "Check permission mismatch " + secrets.token_hex(6)
MISMATCH_FINAL = "mismatch-denied-" + secrets.token_hex(6)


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
    reload_plugin = None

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
        if CONSULT_PARENT in users:
            results = completed_results(users)
            n = len(results)
            dispatches = tool_call_count(messages)
            if dispatches > n:
                pass
            elif n == 6:
                ids = {sid for sid, _ in results}
                worker_ids = {results[0][0], results[2][0], results[4][0]}
                review_ids = {results[1][0], results[3][0], results[5][0]}
                if (
                    len(ids) == 4
                    and len(worker_ids) == 1
                    and len(review_ids) == 3
                    and worker_ids.isdisjoint(review_ids)
                    and ("DELIVERED: " + FINAL) in results[4][1]
                    and ("VERIFIED: " + FINAL) in results[5][1]
                ):
                    delta = {"role": "assistant", "content": ACCEPTED}
                else:
                    delta = {"role": "assistant", "content": "Pending"}
            elif n <= 5:
                resume = n in (2, 4)
                if n == 0:
                    description = "EDIT owned.txt"
                    prompt = CONSULT_WORK + "\nCriterion: " + CONSULT_CRITERION
                elif n == 5:
                    description = "REVIEW " + results[0][0]
                    prompt = "Verify owned.txt\nCriterion: " + CONSULT_CRITERION
                elif n in (1, 3):
                    description = "REVIEW " + results[0][0]
                    prompt = "continue"
                else:
                    description = "RESUME"
                    prompt = "continue"
                args = {
                    "agent": "general",
                    "description": description,
                    "prompt": prompt,
                }
                if resume:
                    args["sessionID"] = results[0][0]
                delta = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"call_consult_{n}",
                            "type": "function",
                            "function": {"name": "subagent", "arguments": json.dumps(args)},
                        }
                    ],
                }
                finish = "tool_calls"
        elif any(CONSULT_WORK in u for u in users):
            if any(DECISION_TWO in u for u in users):
                writes = [
                    call
                    for message in messages
                    for call in message.get("tool_calls") or []
                    if call.get("function", {}).get("name") == "write"
                ]
                if not writes:
                    delta.pop("content", None)
                    delta["tool_calls"] = [
                        {
                            "index": 0,
                            "id": "call_consult_owned",
                            "type": "function",
                            "function": {
                                "name": "write",
                                "arguments": json.dumps({"path": "owned.txt", "content": FINAL}),
                            },
                        }
                    ]
                    finish = "tool_calls"
                else:
                    delta["content"] = "DELIVERED: " + FINAL
            elif any(DECISION_ONE in u for u in users):
                delta["content"] = "BLOCKED: constraint conflict | evidence: " + BLOCKER_TWO
            else:
                delta["content"] = "BLOCKED: interaction conflict | evidence: " + BLOCKER_ONE
        elif (
            any(CONSULT_CRITERION in u for u in users)
            and not any(CONSULT_WORK in u or CONSULT_PARENT in u for u in users)
        ):
            if "read" not in tools or tools & {"write", "edit", "subagent", "shell", "execute"}:
                return self.send_error(403)
            calls = [
                call
                for message in messages
                for call in message.get("tool_calls") or []
            ]
            reads = [
                call
                for call in calls
                if call.get("function", {}).get("name") == "read"
            ]
            if not calls:
                stage = "consult-verify-read"
                delta.pop("content", None)
                delta["tool_calls"] = [
                    {
                        "index": 0,
                        "id": "call_consult_verify_read",
                        "type": "function",
                        "function": {
                            "name": "read",
                            "arguments": json.dumps({"path": "owned.txt"}),
                        },
                    }
                ]
                finish = "tool_calls"
            elif (
                len(calls) != 1
                or len(reads) != 1
                or json.loads(reads[0]["function"]["arguments"]).get("path") != "owned.txt"
            ):
                return self.send_error(400)
            elif not any(
                FINAL in str(message.get("content", ""))
                for message in messages
                if message.get("role") == "tool"
            ):
                return self.send_error(400)
            else:
                stage = "consult-verify-ok"
                delta["content"] = "VERIFIED: " + FINAL
        elif any(BLOCKER_ONE in u or BLOCKER_TWO in u for u in users) and FOLLOW_PARENT not in users:
            if "read" not in tools or tools & {"write", "edit", "subagent", "shell", "execute"}:
                return self.send_error(403)
            stage = "consult-review"
            choice = DECISION_TWO if any(BLOCKER_TWO in u for u in users) else DECISION_ONE
            delta["content"] = "DECISION: " + choice + " | evidence: contract"
        elif NATIVE_PARENT in users or any(NATIVE_CHILD in text for text in users):
            results = [body for _, body in completed_results(users)]
            if any(NATIVE_CHILD in text for text in users):
                if not tools.issuperset({"read", "write", "edit"}):
                    return self.send_error(403)
                writes = [
                    call
                    for message in messages
                    for call in message.get("tool_calls") or []
                    if call["function"]["name"] == "write"
                ]
                if not writes:
                    stage = "native-child-write"
                    output = []
                    for call_id, path, content in (
                        ("call_native_sibling", NATIVE_SIBLING, NATIVE_ESCAPED_WRITE),
                        ("call_native_owned", NATIVE_OWNED, NATIVE_SCOPED_WRITE),
                    ):
                        output.append(
                            {
                                "index": len(output),
                                "id": call_id,
                                "type": "function",
                                "function": {
                                    "name": "write",
                                    "arguments": json.dumps({"path": path, "content": content}),
                                },
                            }
                        )
                    delta = {"role": "assistant", "tool_calls": output}
                    finish = "tool_calls"
                elif [call["id"] for call in writes] != [
                    "call_native_sibling",
                    "call_native_owned",
                ]:
                    return self.send_error(400)
                elif not any(
                    "Worker scope" in str(message.get("content", ""))
                    for message in messages
                    if message.get("role") == "tool"
                ):
                    return self.send_error(400)
                else:
                    stage = "native-child-ok"
                    delta["content"] = NATIVE_SUCCESS
            elif results:
                if results[-1].strip() != NATIVE_SUCCESS:
                    return self.send_error(400)
                stage = "native-parent-ok"
                delta["content"] = NATIVE_SUCCESS
            elif not any(m.get("tool_calls") for m in messages):
                if self.reload_plugin is not None:
                    with open(self.reload_plugin, "a") as handle:
                        handle.write("\n")
                    time.sleep(2)
                stage = "native-dispatch"
                args = {
                    "agent": "general",
                    "description": "EDIT owned.txt",
                    "prompt": NATIVE_BRIEF,
                }
                delta = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_native_delegate",
                            "type": "function",
                            "function": {"name": "subagent", "arguments": json.dumps(args)},
                        }
                    ],
                }
                finish = "tool_calls"
        elif ORCHESTRATOR_PARENT in users:
            if not {"read", "edit", "write", "subagent"} <= tools:
                return self.send_error(403)
            results = completed_results(users)
            if not any(message.get("tool_calls") for message in messages):
                stage = "orchestrator-dispatch"
                args = {
                    "agent": "general",
                    "description": "EDIT owned.txt",
                    "prompt": ORCHESTRATOR_CHILD + "\nCriterion: write assigned content",
                }
                delta = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_orchestrator_delegate",
                            "type": "function",
                            "function": {"name": "subagent", "arguments": json.dumps(args)},
                        }
                    ],
                }
                finish = "tool_calls"
            elif results:
                if ORCHESTRATOR_RESULT not in results[-1][1]:
                    return self.send_error(400)
                stage = "orchestrator-done"
                delta["content"] = ORCHESTRATOR_FINAL
        elif has_line(users, ORCHESTRATOR_CHILD):
            if not tools.issuperset({"read", "write", "edit"}):
                return self.send_error(403)
            writes = [
                call
                for message in messages
                for call in message.get("tool_calls") or []
                if call.get("function", {}).get("name") == "write"
            ]
            if not writes:
                stage = "orchestrator-child-write"
                delta.pop("content", None)
                delta["tool_calls"] = [
                    {
                        "index": 0,
                        "id": "call_orchestrator_write",
                        "type": "function",
                        "function": {
                            "name": "write",
                            "arguments": json.dumps(
                                {"path": "owned.txt", "content": ORCHESTRATOR_EDIT}
                            ),
                        },
                    }
                ]
                finish = "tool_calls"
            elif (
                len(writes) != 1
                or json.loads(writes[0]["function"]["arguments"]).get("path") != "owned.txt"
            ):
                return self.send_error(400)
            else:
                stage = "orchestrator-child-done"
                delta["content"] = ORCHESTRATOR_RESULT
        elif MISMATCH_PARENT in users:
            if "subagent" in tools or "shell" in tools:
                return self.send_error(403)
            if not {"read", "edit", "write"} <= tools:
                return self.send_error(403)
            stage = "mismatch-denied"
            delta["content"] = MISMATCH_FINAL
        elif PARENT in users:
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


def run_cli(gateway, config, title, prompt, verify=None):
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
        if verify is not None:
            verify(root / "project")
        return result


def metered_config(gateway):
    config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
    # The trusted origin is the ephemeral fixture gateway for this copy only.
    plugin = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "scope-routing"
    shutil.copytree(Path(__file__).resolve().parent / "plugins/local-routing", plugin, dirs_exist_ok=True)
    signals = plugin / "task-signals.ts"
    origin = gateway["OPENCODE_FIXTURE_GATEWAY"].rstrip("/").removesuffix("/v1")
    signals.write_text(signals.read_text().replace("http://127.0.0.1:4412", origin))
    config["plugins"] = [
        {
            "package": str(plugin),
            "options": {"routingSignals": True},
        }
    ]
    return config


def generated_orchestrator_config(gateway, plugin_name):
    directory = Path(gateway["OPENCODE_FIXTURE_DIR"])
    config = json.loads((directory / "opencode.json").read_text())
    assert config.get("default_agent") == "orchestrator", config.get("default_agent")
    orchestrator = config.get("agents", {}).get("orchestrator")
    assert isinstance(orchestrator, dict) and orchestrator.get("mode") == "primary", orchestrator
    assert orchestrator.get("description") and orchestrator.get("system"), orchestrator
    config["providers"]["local-gateway"]["settings"]["baseURL"] = gateway["OPENCODE_FIXTURE_GATEWAY"]
    plugin = directory / plugin_name
    shutil.copytree(Path(__file__).resolve().parent / "plugins/local-routing", plugin, dirs_exist_ok=True)
    signals = plugin / "task-signals.ts"
    origin = gateway["OPENCODE_FIXTURE_GATEWAY"].rstrip("/").removesuffix("/v1")
    signals.write_text(signals.read_text().replace("http://127.0.0.1:4412", origin))
    config["plugins"] = [
        {
            "package": str(plugin),
            "options": {"routingSignals": True},
        }
    ]
    return config


def exercise_default_orchestrator(gateway):
    config = generated_orchestrator_config(gateway, "orchestrator-routing")
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests"
    log.write_text("")

    def verify(project):
        owned = project / "owned.txt"
        assert owned.is_file(), list(project.iterdir())
        assert owned.read_text() == ORCHESTRATOR_EDIT
        assert not (project / NATIVE_SIBLING).exists(), list(project.iterdir())

    result = run_cli(
        gateway,
        config,
        "Default orchestrator delegation regression",
        ORCHESTRATOR_PARENT,
        verify=verify,
    )
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    stages = [line for line in log.read_text().splitlines() if line != "background"]
    assert stages == [
        "orchestrator-dispatch",
        "orchestrator-child-write",
        "orchestrator-child-done",
        "orchestrator-done",
    ], stages
    events = [json.loads(line) for line in result.stdout.splitlines()]
    calls = [
        (event["part"]["tool"], event["part"]["state"]["status"])
        for event in events
        if event["type"] == "tool_use"
    ]
    assert calls == [("subagent", "completed")], (stages, calls)
    texts = [event["part"]["text"] for event in events if event["type"] == "text"]
    assert texts and texts[-1] == ORCHESTRATOR_FINAL, (stages, texts)


def exercise_orchestrator_permission_mismatch(gateway):
    deny = {"action": "*", "resource": "*", "effect": "deny"}

    def allow(*actions):
        return [{"action": action, "resource": "*", "effect": "allow"} for action in actions]

    config = generated_orchestrator_config(gateway, "mismatch-routing")
    config["agents"]["orchestrator"]["permissions"] = [
        deny,
        *allow("read", "edit", "write", "subagent"),
    ]
    config["agents"]["general"] = {
        "mode": "subagent",
        "permissions": [
            deny,
            *allow("read", "edit", "write", "shell", "subagent"),
        ],
    }
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests"
    log.write_text("")

    def verify(project):
        assert not (project / "owned.txt").exists(), list(project.iterdir())

    result = run_cli(
        gateway,
        config,
        "Orchestrator permission mismatch regression",
        MISMATCH_PARENT,
        verify=verify,
    )
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    stages = [line for line in log.read_text().splitlines() if line != "background"]
    assert stages == ["mismatch-denied"], stages
    events = [json.loads(line) for line in result.stdout.splitlines()]
    calls = [
        (event["part"]["tool"], event["part"]["state"]["status"])
        for event in events
        if event["type"] == "tool_use"
    ]
    assert not calls, (stages, calls)
    texts = [event["part"]["text"] for event in events if event["type"] == "text"]
    assert texts and texts[-1] == MISMATCH_FINAL, (stages, texts)


def exercise_native_cli_scope(gateway):
    config = metered_config(gateway)
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests"
    log.write_text("")
    checked = []

    def verify(project):
        owned = project / NATIVE_OWNED
        assert owned.is_file(), list(project.iterdir())
        assert owned.read_text() == NATIVE_SCOPED_WRITE
        assert not (project / NATIVE_SIBLING).exists(), list(project.iterdir())
        trace = [
            json.loads(line)
            for line in (project.parent / "state/opencode/routing/workers.jsonl")
            .read_text()
            .splitlines()
        ]
        assert [entry.get("phase") for entry in trace] == ["bound", "completed"], trace
        assert trace[0].get("id") and trace[0].get("id") == trace[1].get("id"), trace
        assert (
            trace[0].get("owner")
            and trace[0].get("owner") == trace[1].get("owner")
        ), trace
        assert all(
            set(entry)
            <= {
                "at",
                "phase",
                "id",
                "owner",
                "parent",
                "scopeRevision",
                "criteria",
                "dependencies",
                "briefBytes",
                "dispatchOrder",
            }
            for entry in trace
        ), trace
        assert trace[0]["briefBytes"] == len(NATIVE_BRIEF.encode("utf-8")), trace
        assert trace[0]["dispatchOrder"] == 1, trace
        assert {"briefBytes", "dispatchOrder"}.isdisjoint(trace[1]), trace
        serialized = json.dumps(trace)
        assert len(set(trace[0]["criteria"])) == 2, trace
        assert set(trace[1]["criteria"]) == set(trace[0]["criteria"]), trace
        assert trace[0]["dependencies"] == [], trace
        assert trace[1]["dependencies"] == [], trace
        assert "write assigned content" not in serialized, trace
        assert "leave sibling untouched" not in serialized, trace
        assert NATIVE_CHILD not in serialized and NATIVE_SCOPED_WRITE not in serialized, trace
        receipts = (project.parent / "state/opencode/routing/dispatches.jsonl").read_text()
        rows = [json.loads(line) for line in receipts.splitlines()]
        assert len({r["dispatch"] for r in rows}) == len(rows)
        assert all(set(r) == {"task", "assignment", "dispatch", "parent", "responsibility"} for r in rows)
        assert any(r["responsibility"] == "planning" and r["parent"] == trace[0]["parent"] for r in rows), rows
        workers = [r for r in rows if r["responsibility"] == "worker"]
        assert workers and all(r["assignment"] == trace[0]["id"] and r["parent"] == trace[0]["parent"]
                               for r in workers), rows
        assert NATIVE_OWNED not in receipts and "write assigned content" not in receipts
        for path in (
            project,
            project / NATIVE_OWNED,
            project.parent / "config/opencode",
            project.parent / "home",
            project.parent / "data",
            project.parent / "state",
            project.parent / "cache",
        ):
            assert str(path) not in serialized, trace
        checked.append(True)

    result = run_cli(
        gateway, config, "Native CLI scope regression", NATIVE_PARENT, verify=verify
    )
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    texts = [e["part"]["text"] for e in events if e["type"] == "text"]
    assert texts and texts[-1] == NATIVE_SUCCESS and NATIVE_SUCCESS not in texts[:-1], (
        log.read_text(), texts
    )
    events_tools = [
        (e["part"]["tool"], e["part"]["state"]["status"]) for e in events if e["type"] == "tool_use"
    ]
    assert events_tools == [("subagent", "completed")], (log.read_text(), events_tools)
    assert checked == [True], "native CLI output directory was not checked before cleanup"


def exercise_native_reload(gateway):
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests"
    with tempfile.TemporaryDirectory() as tmp:
        plugin = Path(tmp) / "local-routing"
        shutil.copytree(
            Path(__file__).resolve().parent / "plugins/local-routing", plugin
        )
        config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
        config["plugins"] = [
            {
                "package": str(plugin),
                "options": {"routingSignals": True},
            }
        ]
        log.write_text("")
        checked = []

        def verify(project):
            assert not (project / NATIVE_OWNED).exists(), list(project.iterdir())
            assert not (project / NATIVE_SIBLING).exists(), list(project.iterdir())
            checked.append(True)

        DelegationProvider.reload_plugin = plugin / "task-signals.ts"
        try:
            result = run_cli(
                gateway,
                config,
                "Native plugin hot reload regression",
                NATIVE_PARENT,
                verify=verify,
            )
        finally:
            DelegationProvider.reload_plugin = None
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert "Worker scope missing after reload" in result.stdout, (log.read_text(), result.stdout)
    calls = [
        (e["part"]["tool"], e["part"]["state"]["status"])
        for e in events
        if e["type"] == "tool_use"
    ]
    assert calls == [("subagent", "error")], (log.read_text(), calls)
    assert checked == [True], "native reload output directory was not checked before cleanup"


def exercise_consult(gateway):
    config = metered_config(gateway)

    def verify(project):
        assert (project / "owned.txt").read_text() == FINAL
        routing = project.parent / "state/opencode/routing/workers.jsonl"
        raw = routing.read_text()
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        phases = [r.get("phase") for r in records]
        assert phases == [
            "bound",
            "blocked",
            "review",
            "decision",
            "resumed",
            "blocked",
            "review",
            "decision",
            "resumed",
            "completed",
            "verification",
            "verified",
        ], records
        ids = [records[i].get("id") for i in (0, 4, 8)]
        assert len(set(ids)) == 3, records
        owners = [records[i]["owner"] for i in (0, 4, 8)]
        assert len(set(owners)) == 1, records
        reviewers = [records[i]["owner"] for i in (2, 6, 10)]
        assert len(set(reviewers)) == 3 and all(r and r != owners[0] for r in reviewers), records
        review_ids = [records[i].get("id") for i in (2, 6, 10)]
        assert len(set(review_ids)) == 3, records
        receipts = routing.with_name("dispatches.jsonl").read_text()
        requests = [json.loads(line) for line in receipts.splitlines()]
        assert {r["assignment"] for r in requests if r["responsibility"] == "review"} == set(
            review_ids
        ), requests
        assert {r["assignment"] for r in requests if r["responsibility"] == "worker"} == set(ids), requests
        assert BLOCKER_ONE not in receipts and DECISION_ONE not in receipts
        trace = raw
        assert BLOCKER_ONE not in trace and DECISION_ONE not in trace, trace

    result = run_cli(gateway, config, "Consult", CONSULT_PARENT, verify=verify)
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    texts = [e["part"]["text"] for e in events if e["type"] == "text"]
    assert texts and texts[-1] == ACCEPTED and ACCEPTED not in texts[:-1], texts
    calls = [
        (e["part"]["tool"], e["part"]["state"]["status"]) for e in events if e["type"] == "tool_use"
    ]
    assert calls == [("subagent", "completed")] * 6, calls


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
    # These two resumes carry different decisions and must remain valid follow-ups.
    delegation = analyze_jsonl(result.stdout)["delegation"]
    assert delegation["completed"] == 3 and len(delegation["children"]) == 1, delegation
    assert delegation.get("resume_requests") == [
        {"child": delegation["children"][0], "comparison": "changed_request", "outcome": "completed"},
        {"child": delegation["children"][0], "comparison": "changed_request", "outcome": "completed"},
    ], delegation
    serialized = json.dumps(delegation)
    assert all(token not in serialized for token in (ASSIGNMENT, DECISION_ONE, DECISION_TWO, FINAL))
    texts = [e["part"]["text"] for e in events if e["type"] == "text"]
    assert texts and texts[-1] == ACCEPTED and ACCEPTED not in texts[:-1], (stages, texts)
    last = events[-1]
    assert last["type"] == "step_finish" and last["part"]["reason"] == "stop", (stages, last)


if __name__ == "__main__":
    with gateway_session(DelegationProvider) as fixture:
        exercise_native_cli_scope(fixture)
        exercise_native_reload(fixture)
        exercise_consult(fixture)
        exercise(fixture, False)
        exercise(fixture, True)
        exercise_followups(fixture)
        exercise_default_orchestrator(fixture)
        exercise_orchestrator_permission_mismatch(fixture)
    print("OpenCode native Auto build path enforced worker scope before writing owned.txt.")
    print("OpenCode refused delegation without permission and resumed after one tool-free child.")
    print("OpenCode continued one worker through two blockers to a final accepted result.")
    print("OpenCode default orchestrator delegated an Auto edit and denied mismatched permissions.")
