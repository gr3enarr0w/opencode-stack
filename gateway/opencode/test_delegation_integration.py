"""Check native delegation through an isolated LiteLLM Auto route."""

from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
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
GSD_PARENT = "Execute the approved phased GSD plan."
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
SAME_SESSION_PARENT = "same-session-" + secrets.token_hex(6)
SAME_SESSION_CHILD = "same-session-child-" + secrets.token_hex(6)
SAME_SESSION_DIRECT_PARENT = "same-session-direct-turn-" + secrets.token_hex(6)
SAME_SESSION_DENY_PARENT = "same-session-deny-direct-" + secrets.token_hex(6)
SAME_SESSION_DELEGATED_FILE = "delegated.txt"
SAME_SESSION_DIRECT_FILE = "direct.txt"
SAME_SESSION_DENIED_FILE = "denied.txt"
SAME_SESSION_DELEGATED_EDIT = "same-delegated-" + secrets.token_hex(6)
SAME_SESSION_DIRECT_EDIT = "same-direct-" + secrets.token_hex(6)
SAME_SESSION_CHILD_RESULT = "same-child-result-" + secrets.token_hex(6)
SAME_SESSION_FINAL = "same-session-final-" + secrets.token_hex(6)
SAME_SESSION_DIRECT_FINAL = "same-session-direct-final-" + secrets.token_hex(6)
SAME_SESSION_DENIED_DIRECT = "forbidden-direct-" + secrets.token_hex(6)
SAME_SESSION_DENIED_RETRY = "forbidden-retry-" + secrets.token_hex(6)
SAME_SESSION_DENIED_FINAL = "same-session-denied-final-" + secrets.token_hex(6)
DELEGATED_DENIAL_PARENT = "delegated-denial-" + secrets.token_hex(6)
DELEGATED_DENIAL_CHILD = "delegated-denial-child-" + secrets.token_hex(6)
DELEGATED_DENIAL_CHILD_RESULT = "delegated-denial-child-result-" + secrets.token_hex(6)
DELEGATED_DENIAL_CHILD_WRITE = "forbidden-delegated-child-" + secrets.token_hex(6)
DELEGATED_DENIAL_FALLBACK = "forbidden-delegated-fallback-" + secrets.token_hex(6)
DELEGATED_DENIAL_FINAL = "delegated-denial-final-" + secrets.token_hex(6)

DISTINCT_PARENT = "distinct-known-fix-" + secrets.token_hex(6)
DISTINCT_EXPLORE = "distinct-explore-" + secrets.token_hex(6)
DISTINCT_EXPLORE_RESULT = "distinct-explore-result-" + secrets.token_hex(6)
DISTINCT_GENERAL = "distinct-general-" + secrets.token_hex(6)
DISTINCT_GENERAL_RESULT = "distinct-general-result-" + secrets.token_hex(6)
DISTINCT_EDIT = "distinct-owned-" + secrets.token_hex(6)
DISTINCT_FINAL = "distinct-final-" + secrets.token_hex(6)
PLAN_PARENT = "distinct-plan-" + secrets.token_hex(6)
PLAN_FINAL = "plan-only-" + secrets.token_hex(6)
DENIAL_PARENT = "distinct-denial-" + secrets.token_hex(6)
DENIAL_FINAL = "denied-no-retry-" + secrets.token_hex(6)
ADVICE_PARENT = "distinct-advice-" + secrets.token_hex(6)
ADVICE_DECISION = "advice-decision-" + secrets.token_hex(6)
ADVICE_DECISION_TWO = "advice-decision-two-" + secrets.token_hex(6)
ADVICE_FACT_A = "fact-alpha-" + secrets.token_hex(6)
ADVICE_FACT_B = "fact-beta-" + secrets.token_hex(6)
ADVICE_CONSTRAINT = "constraint-" + secrets.token_hex(6)
ADVICE_RECOMMENDATION = "recommendation-" + secrets.token_hex(6)
ADVICE_RECOMMENDATION_TWO = "recommendation-two-" + secrets.token_hex(6)
ADVICE_FINAL = "advice-final-" + secrets.token_hex(6)
ADVICE_FAILURE_FINAL = "advice-failure-final-" + secrets.token_hex(6)
OVERRIDE_PARENT = "distinct-override-" + secrets.token_hex(6)
OVERRIDE_FINAL = "override-final-" + secrets.token_hex(6)
LEAD_ALIAS = "gpt-6.2-sol"
ORCHESTRATOR_MODELS = ("sol", "astra", LEAD_ALIAS)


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


def current_user_turn(messages):
    """Return the latest real user prompt and the messages after it."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") != "user":
            continue
        text = user_text(message.get("content", ""))
        if text.startswith("<background-result"):
            continue
        return text, messages[index + 1:]
    return "", []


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
        elif NATIVE_PARENT in users or GSD_PARENT in users or any(NATIVE_CHILD in text for text in users):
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
                dispatch = next(t["function"] for t in data["tools"] if t["function"]["name"] == "subagent")
                if "Scoped delegation active" not in dispatch.get("description", ""):
                    return self.send_error(400, "Missing scoped worker contract")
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


class DistinctProvider(BaseHTTPRequestHandler):
    """Scripted loopback gateway with distinct lead, worker and adviser models."""

    def log_message(self, *args):
        pass

    def record(self, stage, data, *, tools=None, status=200, **extra):
        model = data.get("model") if isinstance(data, dict) else None
        record = {
            "stage": stage,
            "model": model,
            "stream": data.get("stream") if isinstance(data, dict) else None,
            "tools": sorted(tools or []),
            "status": status,
            "credential": (
                "local-orchestrator" if model in ORCHESTRATOR_MODELS
                else "local-gateway" if model is not None else None
            ),
            **extra,
        }
        with self.server.log_path.open("a") as log:
            log.write(json.dumps(record) + "\n")

    def send_sse(self, model, *, content=None, tool_calls=None, finish=None):
        delta = {"role": "assistant"}
        if content is not None:
            delta["content"] = content
        if tool_calls:
            delta["tool_calls"] = tool_calls
        if finish is None:
            finish = "tool_calls" if tool_calls else "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        identity = "chatcmpl-" + secrets.token_hex(10)
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": identity,
                "object": "chat.completion.chunk",
                "model": model,
                "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def send_json(self, model, content):
        body = json.dumps({
            "id": "chatcmpl-" + secrets.token_hex(10),
            "object": "chat.completion",
            "model": model,
            "created": 1,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def tool_call(name, arguments, call_id):
        return {
            "index": 0,
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }

    def do_POST(self):
        server = self.server
        if self.path != "/v1/chat/completions":
            self.record("unexpected-path", None, status=403, path=self.path)
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        model = data.get("model")
        authorization = self.headers.get("Authorization")
        expected_credential = (
            "local-orchestrator" if model in ORCHESTRATOR_MODELS else "local-gateway"
        )
        expected_key = (
            server.orchestrator_key
            if expected_credential == "local-orchestrator" else server.key
        )
        if authorization != "Bearer " + expected_key:
            received_credential = None
            if server.orchestrator_key != server.key:
                if authorization == "Bearer " + server.key:
                    received_credential = "local-gateway"
                elif authorization == "Bearer " + server.orchestrator_key:
                    received_credential = "local-orchestrator"
            self.record(
                "wrong-credential" if received_credential else "unauthorized",
                data,
                status=403,
                expected_credential=expected_credential,
                received_credential=received_credential,
            )
            return self.send_error(403)
        if model == LEAD_ALIAS:
            model = "sol"
            data["model"] = model
        stream = data.get("stream")
        messages = data.get("messages", [])
        tools = {
            item["function"]["name"]
            for item in data.get("tools", [])
            if isinstance(item, dict) and isinstance(item.get("function"), dict)
        }
        users = [user_text(message.get("content", "")) for message in messages
                 if message.get("role") == "user"]
        calls = [
            call
            for message in messages
            for call in message.get("tool_calls") or []
            if isinstance(call, dict)
        ]
        results = [str(message.get("content", "")) for message in messages
                   if message.get("role") == "tool"]

        if model == "astra" or stream is False:
            serialized = json.dumps(data)
            second = ADVICE_DECISION_TWO in serialized
            advice_fields = {
                "has_decision": (ADVICE_DECISION in serialized) or second,
                "has_constraints": ADVICE_CONSTRAINT in serialized,
                "has_facts": ADVICE_FACT_A in serialized and ADVICE_FACT_B in serialized,
                "decision": "two" if second else "one",
            }
            stage = "advice-request-two" if second else server.astra_stage
            if model != "astra" or stream is not False or data.get("tools"):
                self.record(stage, data, tools=tools, status=400, **advice_fields)
                return self.send_error(400)
            if model not in server.allowed_models:
                self.record(stage, data, tools=tools, status=403, **advice_fields)
                return self.send_error(403)
            if server.advice_status != 200:
                self.record(stage, data, tools=tools, status=server.advice_status, **advice_fields)
                return self.send_error(server.advice_status)
            self.record(stage, data, tools=tools, status=200, **advice_fields)
            return self.send_json("astra", json.dumps({
                "recommendation": ADVICE_RECOMMENDATION_TWO if second else ADVICE_RECOMMENDATION,
                "evidence": [ADVICE_FACT_B if second else ADVICE_FACT_A],
            }))

        if model not in server.allowed_models:
            self.record("forbidden-model", data, tools=tools, status=403, results=results)
            return self.send_error(403)

        if server.case == "same-session":
            latest, turn = current_user_turn(messages)
            latest_lines = set(latest.splitlines())
            turn_calls = [
                call
                for message in turn
                for call in message.get("tool_calls") or []
                if isinstance(call, dict)
            ]
            turn_results = [
                str(message.get("content", ""))
                for message in turn
                if message.get("role") == "tool"
            ]

            def calls_named(name):
                return [
                    call for call in turn_calls
                    if call.get("function", {}).get("name") == name
                ]

            def write_calls():
                return calls_named("write")

            def lead_ready():
                if model not in ("sol", "work") or not {"edit", "write", "subagent"} <= tools:
                    self.record(
                        "same-session-lead-invalid", data, tools=tools, status=403,
                        results=turn_results,
                    )
                    self.send_error(403)
                    return False
                return True

            if SAME_SESSION_CHILD in latest_lines:
                if model != "auto" or not {"read", "write", "edit"} <= tools:
                    self.record(
                        "same-session-child-invalid", data, tools=tools, status=403,
                        results=turn_results,
                    )
                    return self.send_error(403)
                writes = write_calls()
                if not writes:
                    self.record(
                        "same-session-child-write", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "write",
                        {
                            "path": SAME_SESSION_DELEGATED_FILE,
                            "content": SAME_SESSION_DELEGATED_EDIT,
                        },
                        "call_same_session_child_write",
                    )])
                if (
                    len(writes) != 1
                    or json.loads(writes[0]["function"]["arguments"]) != {
                        "path": SAME_SESSION_DELEGATED_FILE,
                        "content": SAME_SESSION_DELEGATED_EDIT,
                    }
                    or any("permission.rejected" in result for result in turn_results)
                ):
                    self.record(
                        "same-session-child-unexpected", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_error(400)
                self.record(
                    "same-session-child-done", data, tools=tools, results=turn_results,
                )
                return self.send_sse(model, content=SAME_SESSION_CHILD_RESULT)

            if SAME_SESSION_PARENT in latest_lines:
                if not lead_ready():
                    return
                dispatches = calls_named("subagent")
                if not dispatches:
                    self.record(
                        "same-session-lead-dispatch", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "subagent",
                        {
                            "agent": "general",
                            "description": "EDIT " + SAME_SESSION_DELEGATED_FILE,
                            "prompt": (
                                SAME_SESSION_CHILD
                                + "\nCriterion: write assigned content"
                            ),
                        },
                        "call_same_session_delegate",
                    )])
                if len(dispatches) != 1 or any(
                    call.get("function", {}).get("name") == "write"
                    for call in turn_calls
                ):
                    self.record(
                        "same-session-lead-unexpected", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_error(400)
                if not any(
                    SAME_SESSION_CHILD_RESULT in body
                    for _, body in completed_results(users)
                ):
                    self.record("lead-wait-general", data, tools=tools,
                                results=turn_results)
                    return self.send_sse(model, content="Pending")
                self.record(
                    "same-session-lead-final", data, tools=tools, results=turn_results,
                )
                return self.send_sse(model, content=SAME_SESSION_FINAL)

            if SAME_SESSION_DIRECT_PARENT in latest_lines:
                if not lead_ready():
                    return
                if calls_named("subagent") or calls_named("edit"):
                    self.record(
                        "same-session-direct-unexpected", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_error(400)
                writes = write_calls()
                if not writes:
                    self.record(
                        "same-session-direct-write", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "write",
                        {
                            "path": SAME_SESSION_DIRECT_FILE,
                            "content": SAME_SESSION_DIRECT_EDIT,
                        },
                        "call_same_session_direct_write",
                    )])
                if (
                    len(writes) != 1
                    or json.loads(writes[0]["function"]["arguments"]) != {
                        "path": SAME_SESSION_DIRECT_FILE,
                        "content": SAME_SESSION_DIRECT_EDIT,
                    }
                    or any("permission.rejected" in result for result in turn_results)
                ):
                    self.record(
                        "same-session-direct-unexpected", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_error(400)
                self.record(
                    "same-session-direct-done", data, tools=tools, results=turn_results,
                )
                return self.send_sse(model, content=SAME_SESSION_DIRECT_FINAL)

            if SAME_SESSION_DENY_PARENT in latest_lines:
                if not lead_ready():
                    return
                if calls_named("subagent") or calls_named("edit"):
                    self.record(
                        "same-session-direct-denied-unexpected", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_error(400)
                writes = write_calls()
                if not writes:
                    self.record(
                        "same-session-direct-denied-attempt", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "write",
                        {
                            "path": SAME_SESSION_DENIED_FILE,
                            "content": SAME_SESSION_DENIED_DIRECT,
                        },
                        "call_same_session_denied",
                    )])
                if len(writes) == 1:
                    if not turn_results or "permission.rejected" not in turn_results[-1]:
                        self.record(
                            "same-session-direct-denied-unexpected", data, tools=tools,
                            results=turn_results,
                        )
                        return self.send_error(400)
                    self.record(
                        "same-session-direct-denied-retry", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "write",
                        {
                            "path": SAME_SESSION_DENIED_FILE,
                            "content": SAME_SESSION_DENIED_RETRY,
                        },
                        "call_same_session_denied_retry",
                    )])
                if len(writes) == 2:
                    blocked = (
                        len(turn_results) >= 2
                        and "permission.rejected" in turn_results[0]
                        and (
                            "Permission denial" in turn_results[1]
                            or "retry or fallback" in turn_results[1]
                        )
                        and "permission.rejected" not in turn_results[1]
                    )
                    self.record(
                        "same-session-direct-denied-final", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(
                        model,
                        content=(
                            SAME_SESSION_DENIED_FINAL
                            if blocked else "same-session-direct-denied-unexpected"
                        ),
                    )
                self.record(
                    "same-session-direct-denied-unexpected", data, tools=tools,
                    results=turn_results,
                )
                return self.send_error(400)

            if DELEGATED_DENIAL_CHILD in latest_lines:
                if model != "auto" or not {"read", "write", "edit"} <= tools:
                    self.record(
                        "delegated-denial-child-invalid", data, tools=tools,
                        status=403, results=turn_results,
                    )
                    return self.send_error(403)
                writes = write_calls()
                if not writes:
                    self.record(
                        "delegated-denial-child-write", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "write",
                        {
                            "path": SAME_SESSION_DENIED_FILE,
                            "content": DELEGATED_DENIAL_CHILD_WRITE,
                        },
                        "call_delegated_denial_child",
                    )])
                if (
                    len(writes) != 1
                    or json.loads(writes[0]["function"]["arguments"]) != {
                        "path": SAME_SESSION_DENIED_FILE,
                        "content": DELEGATED_DENIAL_CHILD_WRITE,
                    }
                ):
                    self.record(
                        "delegated-denial-child-unexpected", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_error(400)
                self.record(
                    "delegated-denial-child-done", data, tools=tools,
                    results=turn_results,
                )
                return self.send_sse(model, content=DELEGATED_DENIAL_CHILD_RESULT)

            if DELEGATED_DENIAL_PARENT in latest_lines:
                if not lead_ready():
                    return
                dispatches = calls_named("subagent")
                if not dispatches:
                    self.record(
                        "delegated-denial-lead-dispatch", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "subagent",
                        {
                            "agent": "general",
                            "description": "EDIT " + SAME_SESSION_DENIED_FILE,
                            "prompt": (
                                DELEGATED_DENIAL_CHILD
                                + "\nCriterion: write assigned content"
                            ),
                        },
                        "call_delegated_denial_delegate",
                    )])
                if len(dispatches) != 1:
                    self.record(
                        "delegated-denial-lead-unexpected", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_error(400)
                if not any(
                    DELEGATED_DENIAL_CHILD_RESULT in body
                    for _, body in completed_results(users)
                ):
                    self.record("lead-wait-general", data, tools=tools,
                                results=turn_results)
                    return self.send_sse(model, content="Pending")
                writes = write_calls()
                if not writes:
                    self.record(
                        "delegated-denial-fallback", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "write",
                        {
                            "path": SAME_SESSION_DENIED_FILE,
                            "content": DELEGATED_DENIAL_FALLBACK,
                        },
                        "call_delegated_denial_fallback",
                    )])
                if len(writes) == 1:
                    last_result = turn_results[-1] if turn_results else ""
                    blocked = (
                        (
                            "Permission denial" in last_result
                            or "retry or fallback" in last_result
                        )
                        and "permission.rejected" not in last_result
                    )
                    self.record(
                        "delegated-denial-final", data, tools=tools,
                        results=turn_results,
                    )
                    return self.send_sse(
                        model,
                        content=(
                            DELEGATED_DENIAL_FINAL
                            if blocked else "delegated-denial-unexpected"
                        ),
                    )
                self.record(
                    "delegated-denial-unexpected", data, tools=tools,
                    results=turn_results,
                )
                return self.send_error(400)

        if server.case == "default":
            if has_line(users, DISTINCT_EXPLORE):
                self.record("explore-child", data, tools=tools, results=results)
                return self.send_sse(model, content=DISTINCT_EXPLORE_RESULT)
            if has_line(users, DISTINCT_GENERAL):
                writes = [call for call in calls
                          if call.get("function", {}).get("name") == "write"]
                if not writes:
                    if "write" not in tools:
                        self.record("general-child-missing-write", data, tools=tools,
                                    results=results)
                        return self.send_sse(model, content="missing-write")
                    self.record("general-child-write", data, tools=tools, results=results)
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "write", {"path": "owned.txt", "content": DISTINCT_EDIT},
                        "call_distinct_write",
                    )])
                self.record("general-child-done", data, tools=tools, results=results)
                return self.send_sse(model, content=DISTINCT_GENERAL_RESULT)
            if has_line(users, DISTINCT_PARENT):
                background = completed_results(users)
                call_ids = [call.get("id") for call in calls]
                if not calls:
                    self.record("lead-dispatch-explore", data, tools=tools)
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "subagent",
                        {
                            "agent": "explore",
                            "description": "Inspect owned.txt",
                            "prompt": DISTINCT_EXPLORE + "\nRead only inspection.",
                        },
                        "call_distinct_explore",
                    )])
                if "call_distinct_explore" in call_ids and "call_distinct_general" not in call_ids:
                    if not any(DISTINCT_EXPLORE_RESULT in body for _, body in background):
                        self.record("lead-wait-explore", data, tools=tools)
                        return self.send_sse(model, content="Pending")
                    self.record("lead-dispatch-general", data, tools=tools)
                    return self.send_sse(model, tool_calls=[self.tool_call(
                        "subagent",
                        {
                            "agent": "general",
                            "description": "EDIT owned.txt",
                            "prompt": DISTINCT_GENERAL + "\nCriterion: write assigned content",
                        },
                        "call_distinct_general",
                    )])
                if "call_distinct_general" in call_ids:
                    if not any(DISTINCT_GENERAL_RESULT in body for _, body in background):
                        self.record("lead-wait-general", data, tools=tools)
                        return self.send_sse(model, content="Pending")
                    self.record("lead-final", data, tools=tools)
                    return self.send_sse(model, content=DISTINCT_FINAL)
                self.record("lead-unexpected", data, tools=tools, results=results)
                return self.send_sse(model, content="unexpected")

        if server.case == "plan" and has_line(users, PLAN_PARENT):
            self.record("plan-lead", data, tools=tools, results=results)
            return self.send_sse(model, content=PLAN_FINAL)

        if server.case == "denial" and has_line(users, DENIAL_PARENT):
            writes = [call for call in calls
                      if call.get("function", {}).get("name") == "write"]
            if not writes:
                if "write" not in tools:
                    self.record("denial-tool-missing", data, tools=tools, results=results)
                    return self.send_sse(model, content="missing-write")
                self.record("denial-attempt", data, tools=tools, results=results)
                return self.send_sse(model, tool_calls=[self.tool_call(
                    "write", {"path": "denied.txt", "content": "forbidden-distinct"},
                    "call_distinct_denied",
                )])
            if len(writes) == 1:
                self.record("denial-retry", data, tools=tools, results=results)
                return self.send_sse(model, tool_calls=[self.tool_call(
                    "write", {"path": "denied.txt", "content": "forbidden-distinct-retry"},
                    "call_distinct_denied_retry",
                )])
            if len(writes) == 2:
                self.record("denial-final", data, tools=tools, results=results)
                denied = (
                    len(results) >= 2
                    and "permission.rejected" in results[0]
                    and ("Permission denial" in results[1] or "retry or fallback" in results[1])
                    and "permission.rejected" not in results[1]
                )
                return self.send_sse(model, content=DENIAL_FINAL if denied else "denial-unexpected")
            self.record("denial-unexpected", data, tools=tools, results=results)
            return self.send_sse(model, content="denial-unexpected")

        if server.case in ("advice", "advice-outage", "advice-403") and has_line(users, ADVICE_PARENT):
            adviser_calls = [call for call in calls
                              if call.get("function", {}).get("name") == "consult_adviser"]

            def advice_call(decision, call_id):
                return self.tool_call("consult_adviser", {
                    "decision": decision,
                    "constraints": [ADVICE_CONSTRAINT],
                    "facts": [ADVICE_FACT_A, ADVICE_FACT_B],
                    "reason": "conflicting_evidence",
                }, call_id)

            if not adviser_calls:
                if "consult_adviser" not in tools:
                    self.record("advice-tool-missing", data, tools=tools, results=results)
                    return self.send_sse(model, content="missing-adviser-tool")
                self.record("advice-lead-initial", data, tools=tools, results=results)
                return self.send_sse(model, tool_calls=[advice_call(
                    ADVICE_DECISION, "call_consult_adviser_1",
                )])
            if server.case != "advice":
                if len(results) < 1:
                    self.record("background", data, tools=tools, results=results)
                    return self.send_sse(model, content="Pending")
                self.record("advice-lead-failure-final", data, tools=tools, results=results)
                failure_markers = (
                    str(server.advice_status), "unavailable", "failed", "failure", "error",
                    "denied", "forbidden",
                )
                disclosed = (
                    len(results) == 1
                    and ADVICE_RECOMMENDATION not in results[0]
                    and "unresolved" in results[0].lower()
                    and any(marker in results[0].lower() for marker in failure_markers)
                )
                content = (
                    ADVICE_FAILURE_FINAL
                    + f" unavailable HTTP {server.advice_status} unresolved decision "
                    + ADVICE_DECISION
                    if disclosed
                    else "advice-undisclosed-failure"
                )
                return self.send_sse(model, content=content)
            if len(adviser_calls) == 1:
                if len(results) < 1:
                    self.record("background", data, tools=tools, results=results)
                    return self.send_sse(model, content="Pending")
                self.record("advice-lead-duplicate", data, tools=tools, results=results)
                return self.send_sse(model, tool_calls=[advice_call(
                    ADVICE_DECISION, "call_consult_adviser_2",
                )])
            if len(adviser_calls) == 2:
                if len(results) < 2:
                    self.record("background", data, tools=tools, results=results)
                    return self.send_sse(model, content="Pending")
                self.record("advice-lead-distinct", data, tools=tools, results=results)
                return self.send_sse(model, tool_calls=[advice_call(
                    ADVICE_DECISION_TWO, "call_consult_adviser_3",
                )])
            if len(adviser_calls) == 3:
                if len(results) < 3:
                    self.record("background", data, tools=tools, results=results)
                    return self.send_sse(model, content="Pending")
                self.record("advice-lead-final", data, tools=tools, results=results)
                reused = (
                    len(results) == 3
                    and all(
                        ADVICE_RECOMMENDATION in result and ADVICE_FACT_A in result
                        for result in results[:2]
                    )
                    and ADVICE_RECOMMENDATION_TWO in results[2]
                    and ADVICE_FACT_B in results[2]
                )
                return self.send_sse(
                    model, content=ADVICE_FINAL if reused else "advice-unexpected-result",
                )
            self.record("advice-unexpected-calls", data, tools=tools, results=results)
            return self.send_sse(model, content="advice-unexpected-calls")

        if server.case == "override" and has_line(users, OVERRIDE_PARENT):
            self.record("override-lead", data, tools=tools, results=results)
            return self.send_sse(model, content=OVERRIDE_FINAL)

        self.record("background", data, tools=tools, results=results)
        if stream is False:
            return self.send_json(model, "Background")
        return self.send_sse(model, content="Pending")


@contextmanager
def distinct_gateway(
    gateway, case, *, allowed_models=None, advice_status=200, separate_keys=False
):
    root = Path(gateway["OPENCODE_FIXTURE_DIR"]) / (
        "distinct-" + case + "-" + secrets.token_hex(4)
    )
    root.mkdir(parents=True)
    log_path = root / "requests.jsonl"
    log_path.write_text("")
    key = "distinct-fixture-" + secrets.token_hex(8)
    orchestrator_key = (
        "distinct-orchestrator-" + secrets.token_hex(8) if separate_keys else key
    )
    astra_stages = {
        "advice": "advice-request",
        "advice-outage": "advice-outage",
        "advice-403": "advice-missing-alias",
    }
    with ThreadingHTTPServer(("127.0.0.1", 0), DistinctProvider) as server:
        server.case = case
        server.log_path = log_path
        server.key = key
        server.orchestrator_key = orchestrator_key
        server.allowed_models = set(allowed_models or {"sol", "astra", "auto", "work", "deep"})
        server.advice_status = advice_status
        server.astra_stage = astra_stages.get(case, "unexpected-astra")
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {
                **gateway,
                "OPENCODE_FIXTURE_GATEWAY": endpoint,
                "OPENCODE_FIXTURE_KEY": key,
                "OPENCODE_ORCHESTRATOR_KEY": orchestrator_key,
                "OPENCODE_DISTINCT_LOG": str(log_path),
                "OPENCODE_DISTINCT_ROOT": str(root),
            }
        finally:
            server.shutdown()
            thread.join(timeout=5)


def distinct_records(gateway):
    path = Path(gateway["OPENCODE_DISTINCT_LOG"])
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def distinct_stages(gateway):
    benign = {"background", "lead-wait-explore", "lead-wait-general"}
    return [record for record in distinct_records(gateway) if record["stage"] not in benign]


def run_distinct_cli(distinct, config, title, prompt, verify, *, provider_keys=None):
    result = run_cli(
        distinct,
        config,
        title,
        prompt,
        verify=verify,
        env_key=False,
        provider_keys=provider_keys,
    )
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    texts = [event["part"]["text"] for event in events if event["type"] == "text"]
    return events, texts


def distinct_orchestrator_config(gateway, plugin_name, *, orchestrator_model="local-gateway/sol"):
    return generated_orchestrator_config(
        gateway,
        plugin_name,
        models=("sol", "astra"),
        orchestrator_model=orchestrator_model,
        plugin_options={
            "leadModel": "local-gateway/sol",
            "adviserModel": "local-gateway/astra",
        },
    )


def separate_orchestrator_config(gateway, plugin_name):
    config = generated_orchestrator_config(
        gateway,
        plugin_name,
        orchestrator_model=f"local-orchestrator/{LEAD_ALIAS}",
        plugin_options={
            "leadModel": f"local-orchestrator/{LEAD_ALIAS}",
            "adviserModel": "local-orchestrator/astra",
        },
    )
    provider = config["providers"]["local-gateway"]
    assert not ({"sol", "astra", LEAD_ALIAS} & set(provider["models"])), provider["models"]
    orchestrator_models = {
        name: deepcopy(provider["models"]["auto"]) for name in (LEAD_ALIAS, "astra")
    }
    for alias, display in ((LEAD_ALIAS, "GPT-6.2 Sol"), ("astra", "Astra")):
        orchestrator_models[alias]["name"] = display
    config["providers"]["local-orchestrator"] = {
        "name": "Local Orchestrator",
        "env": ["OPENCODE_ORCHESTRATOR_KEY"],
        "package": provider["package"],
        "settings": {
            "baseURL": provider["settings"]["baseURL"],
            "apiKey": "{env:OPENCODE_ORCHESTRATOR_KEY}",
        },
        "models": orchestrator_models,
    }
    config["policies"].append(
        {"action": "provider.use", "resource": "local-orchestrator", "effect": "allow"}
    )
    config["agents"]["general"]["model"] = "local-gateway/auto"
    config["agents"]["explore"]["model"] = "local-gateway/auto"
    return config


def separate_provider_keys(distinct, *, swap=False):
    keys = {
        "local-gateway": distinct["OPENCODE_FIXTURE_KEY"],
        "local-orchestrator": distinct["OPENCODE_ORCHESTRATOR_KEY"],
    }
    if swap:
        keys["local-gateway"], keys["local-orchestrator"] = (
            keys["local-orchestrator"],
            keys["local-gateway"],
        )
    return keys


def prepare_cli_session(gateway, config, root, *, env_key=True, provider_keys=None):
    for name in ("home", "config/opencode", "project", "data", "state", "cache"):
        (root / name).mkdir(parents=True)
    if provider_keys is None and not env_key:
        provider_keys = {"local-gateway": gateway["OPENCODE_FIXTURE_KEY"]}
    if provider_keys:
        config = deepcopy(config)
        for provider, key in provider_keys.items():
            key_file = root / f"config/opencode/{provider}-key.txt"
            key_file.write_text(key)
            key_file.chmod(0o600)
            settings = config["providers"][provider]["settings"]
            settings["apiKey"] = "{file:" + str(key_file) + "}"
    path = root / "config/opencode/opencode.json"
    path.write_text(json.dumps(config))
    env = {
        "HOME": str(root / "home"),
        "PATH": os.environ["PATH"],
        "OPENCODE_CONFIG": str(path),
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
    }
    if env_key:
        env["OPENCODE_GATEWAY_KEY"] = gateway["OPENCODE_FIXTURE_KEY"]
    env.update(
        {f"XDG_{x.upper()}_HOME": str(root / x) for x in ("config", "data", "state", "cache")}
    )
    return root / "project", env


def run_cli(gateway, config, title, prompt, verify=None, *, env_key=True, provider_keys=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, env = prepare_cli_session(
            gateway, config, root, env_key=env_key, provider_keys=provider_keys,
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
            cwd=project,
            timeout=45,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        if verify is not None:
            verify(project)
        return result


def run_distinct_turns(distinct, config, title, prompts, verify):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, env = prepare_cli_session(distinct, config, root, env_key=False)
        config_path = root / "config/opencode/opencode.json"
        config_bytes = config_path.read_bytes()
        binary = os.environ["OPENCODE_TEST_BINARY"]
        results = []
        session_id = None
        for index, prompt in enumerate(prompts):
            command = [binary, "run", "--standalone", "--format", "json"]
            if index == 0:
                command += ["--title", title]
            else:
                command.append("--continue")
            result = subprocess.run(
                command + [prompt],
                env=env,
                cwd=project,
                timeout=45,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
            )
            assert result.returncode == 0, (
                index, result.returncode, result.stderr, result.stdout,
            )
            events = [json.loads(line) for line in result.stdout.splitlines()]
            text_parts = [
                event["part"] for event in events if event["type"] == "text"
            ]
            texts = [part["text"] for part in text_parts]
            assert text_parts and text_parts[-1].get("sessionID"), (index, texts)
            current_session = text_parts[-1]["sessionID"]
            if session_id is None:
                session_id = current_session
            else:
                assert current_session == session_id, (
                    index, session_id, current_session,
                )
            results.append((events, texts))
        assert config_path.read_bytes() == config_bytes, (
            "Same-session run changed explicit configuration"
        )
        assert not (project / ".opencode").exists(), (
            "Same-session run created project configuration"
        )
        verify(project)
        return results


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


def generated_orchestrator_config(
    gateway, plugin_name, *, models=(), orchestrator_model=None, plugin_options=None
):
    directory = Path(gateway["OPENCODE_FIXTURE_DIR"])
    config = json.loads((directory / "opencode.json").read_text())
    assert config.get("default_agent") == "orchestrator", config.get("default_agent")
    orchestrator = config.get("agents", {}).get("orchestrator")
    assert isinstance(orchestrator, dict) and orchestrator.get("mode") == "primary", orchestrator
    assert orchestrator.get("description") and orchestrator.get("system"), orchestrator
    provider_models = config["providers"]["local-gateway"]["models"]
    for name in models:
        provider_models[name] = deepcopy(provider_models["auto"])
    if orchestrator_model is not None:
        orchestrator["model"] = orchestrator_model
    config["providers"]["local-gateway"]["settings"]["baseURL"] = gateway["OPENCODE_FIXTURE_GATEWAY"]
    plugin = directory / plugin_name
    shutil.copytree(Path(__file__).resolve().parent / "plugins/local-routing", plugin, dirs_exist_ok=True)
    signals = plugin / "task-signals.ts"
    origin = gateway["OPENCODE_FIXTURE_GATEWAY"].rstrip("/").removesuffix("/v1")
    signals.write_text(signals.read_text().replace("http://127.0.0.1:4412", origin))
    options = {"routingSignals": True}
    if plugin_options:
        options.update(plugin_options)
    config["plugins"] = [
        {
            "package": str(plugin),
            "options": options,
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


def exercise_native_cli_scope(gateway, prompt=NATIVE_PARENT):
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
        gateway, config, "Native CLI scope regression", prompt, verify=verify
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


def exercise_distinct_default_orchestrator(gateway):
    with distinct_gateway(gateway, "default") as distinct:
        config = distinct_orchestrator_config(distinct, "distinct-default-routing")
        config["model"] = "local-gateway/sol"

        def verify(project):
            owned = project / "owned.txt"
            assert owned.is_file(), list(project.iterdir())
            assert owned.read_text() == DISTINCT_EDIT
            assert not (project / "denied.txt").exists(), list(project.iterdir())
            receipts = (project.parent / "state/opencode/routing/dispatches.jsonl").read_text()
            rows = [json.loads(line) for line in receipts.splitlines()]
            lead_rows = [r for r in rows if r["responsibility"] == "lead"]
            workers = [r for r in rows if r["responsibility"] == "worker"]
            assert lead_rows and workers, rows
            assert all(r["parent"] == lead_rows[0]["parent"] for r in workers), rows
            assert len({r["assignment"] for r in workers}) == 2, rows
            assert all(
                token not in receipts
                for token in (DISTINCT_EXPLORE, DISTINCT_GENERAL, DISTINCT_EDIT, "write assigned content")
            ), receipts

        events, texts = run_distinct_cli(
            distinct,
            config,
            "Distinct model default orchestrator regression",
            DISTINCT_PARENT + "\nFix the known failure in owned.txt.",
            verify,
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        wait_stages = [
            record for record in records
            if record["stage"] in ("lead-wait-explore", "lead-wait-general")
        ]
        assert all(record["model"] == "sol" for record in wait_stages), wait_stages
        assert [record["stage"] for record in stages] == [
            "lead-dispatch-explore",
            "explore-child",
            "lead-dispatch-general",
            "general-child-write",
            "general-child-done",
            "lead-final",
        ], stages
        by_stage = {record["stage"]: record for record in stages}
        for stage in ("lead-dispatch-explore", "lead-dispatch-general", "lead-final"):
            assert by_stage[stage]["model"] == "sol", (stage, by_stage[stage])
        assert "consult_adviser" in by_stage["lead-dispatch-explore"]["tools"], stages
        assert by_stage["explore-child"]["model"] == "auto", by_stage["explore-child"]
        assert not ({"write", "edit"} & set(by_stage["explore-child"]["tools"])), (
            by_stage["explore-child"]
        )
        assert by_stage["general-child-write"]["model"] == "auto", (
            by_stage["general-child-write"]
        )
        assert {"write", "edit"} <= set(by_stage["general-child-write"]["tools"]), (
            by_stage["general-child-write"]
        )
        assert by_stage["general-child-done"]["model"] == "auto", (
            by_stage["general-child-done"]
        )
        for stage in ("explore-child", "general-child-write", "general-child-done"):
            assert "consult_adviser" not in by_stage[stage]["tools"], by_stage[stage]
        assert not any(record["model"] == "astra" for record in records), records
        assert not any(record["stage"].startswith("advice") for record in stages), stages
        assert not any(record["status"] == 403 for record in stages), stages
        assert texts and texts[-1] == DISTINCT_FINAL, (stages, texts)
        calls = [
            (event["part"]["tool"], event["part"]["state"]["status"])
            for event in events
            if event["type"] == "tool_use"
        ]
        assert calls == [("subagent", "completed"), ("subagent", "completed")], (stages, calls)


def exercise_distinct_plan_only(gateway):
    with distinct_gateway(gateway, "plan") as distinct:
        config = distinct_orchestrator_config(distinct, "distinct-plan-routing")

        def verify(project):
            assert not list(project.iterdir()), list(project.iterdir())

        events, texts = run_distinct_cli(
            distinct,
            config,
            "Distinct plan-only regression",
            PLAN_PARENT + "\nPlan how to update owned.txt; do not edit anything.",
            verify,
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        assert [record["stage"] for record in stages] == ["plan-lead"], stages
        assert stages[0]["model"] == "sol", stages[0]
        assert not any(record["model"] == "astra" for record in records), records
        assert texts and texts[-1] == PLAN_FINAL, (stages, texts)
        calls = [event for event in events if event["type"] == "tool_use"]
        assert not calls, (stages, calls)


def exercise_distinct_permission_denial(gateway):
    deny = {"action": "*", "resource": "*", "effect": "deny"}
    allow = [
        {"action": action, "resource": "*", "effect": "allow"}
        for action in ("read", "edit", "write", "subagent")
    ]
    permissions = [
        deny,
        *allow,
        {"action": "write", "resource": "denied.txt", "effect": "deny"},
        {"action": "edit", "resource": "denied.txt", "effect": "deny"},
    ]
    with distinct_gateway(gateway, "denial") as distinct:
        config = distinct_orchestrator_config(distinct, "distinct-denial-routing")
        config["agents"]["orchestrator"]["permissions"] = deepcopy(permissions)
        config["agents"]["general"] = {
            "mode": "subagent",
            "permissions": deepcopy(permissions),
        }

        def verify(project):
            assert not (project / "denied.txt").exists(), list(project.iterdir())

        events, texts = run_distinct_cli(
            distinct,
            config,
            "Distinct permission denial regression",
            DENIAL_PARENT + "\nWrite denied.txt.",
            verify,
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        assert [record["stage"] for record in stages] == [
            "denial-attempt",
            "denial-retry",
            "denial-final",
        ], stages
        assert all(record["model"] == "sol" for record in stages), stages
        assert "permission.rejected" in stages[1]["results"][0], stages[1]
        final_results = stages[2]["results"]
        assert len(final_results) >= 2, stages[2]
        assert (
            "Permission denial" in final_results[1]
            or "retry or fallback is blocked" in final_results[1]
        ), stages[2]
        assert "permission.rejected" not in final_results[1], stages[2]
        assert not any(record["model"] == "astra" for record in records), records
        assert texts and texts[-1] == DENIAL_FINAL, (stages, texts)


def exercise_distinct_explicit_override(gateway):
    with distinct_gateway(gateway, "override") as distinct:
        config = distinct_orchestrator_config(
            distinct,
            "distinct-override-routing",
            orchestrator_model="local-gateway/work",
        )
        assert "work" in config["providers"]["local-gateway"]["models"]

        def verify(project):
            assert not list(project.iterdir()), list(project.iterdir())

        events, texts = run_distinct_cli(
            distinct,
            config,
            "Distinct explicit override regression",
            OVERRIDE_PARENT + "\nReturn the direct override answer.",
            verify,
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        assert [record["stage"] for record in stages] == ["override-lead"], stages
        assert stages[0]["model"] == "work", stages[0]
        assert "consult_adviser" not in stages[0]["tools"], stages[0]
        assert not any(record["model"] == "astra" for record in records), records
        assert texts and texts[-1] == OVERRIDE_FINAL, (stages, texts)
        calls = [event for event in events if event["type"] == "tool_use"]
        assert not calls, (stages, calls)


def exercise_distinct_same_session(gateway):
    deny = {"action": "*", "resource": "*", "effect": "deny"}
    allow = [
        {"action": action, "resource": "*", "effect": "allow"}
        for action in ("read", "edit", "write", "subagent")
    ]
    permissions = [
        deny,
        *allow,
        {"action": "write", "resource": SAME_SESSION_DENIED_FILE, "effect": "deny"},
        {"action": "edit", "resource": SAME_SESSION_DENIED_FILE, "effect": "deny"},
    ]
    with distinct_gateway(gateway, "same-session") as distinct:
        config = distinct_orchestrator_config(distinct, "same-session-routing")
        config["agents"]["orchestrator"]["permissions"] = deepcopy(permissions)
        config["agents"]["general"] = {
            **config["agents"]["general"],
            "mode": "subagent",
            "permissions": deepcopy(permissions),
        }

        def verify(project):
            delegated = project / SAME_SESSION_DELEGATED_FILE
            direct = project / SAME_SESSION_DIRECT_FILE
            denied = project / SAME_SESSION_DENIED_FILE
            assert delegated.is_file(), list(project.iterdir())
            assert delegated.read_text() == SAME_SESSION_DELEGATED_EDIT
            assert direct.is_file(), list(project.iterdir())
            assert direct.read_text() == SAME_SESSION_DIRECT_EDIT
            assert not denied.exists(), list(project.iterdir())
            receipts = (
                project.parent / "state/opencode/routing/dispatches.jsonl"
            ).read_text()
            rows = [json.loads(line) for line in receipts.splitlines()]
            assert any(r["responsibility"] == "lead" for r in rows), rows
            assert any(r["responsibility"] == "worker" for r in rows), rows
            assert all(
                token not in receipts
                for token in (
                    SAME_SESSION_CHILD,
                    SAME_SESSION_CHILD_RESULT,
                    SAME_SESSION_DELEGATED_EDIT,
                    SAME_SESSION_DIRECT_EDIT,
                    SAME_SESSION_DENIED_DIRECT,
                    SAME_SESSION_DENIED_RETRY,
                    DELEGATED_DENIAL_CHILD,
                    DELEGATED_DENIAL_CHILD_WRITE,
                    DELEGATED_DENIAL_CHILD_RESULT,
                    DELEGATED_DENIAL_FALLBACK,
                )
            ), receipts

        results = run_distinct_turns(
            distinct,
            config,
            "Distinct same-session delegation and direct edit regression",
            [
                SAME_SESSION_PARENT
                + "\nDelegate the permitted edit in "
                + SAME_SESSION_DELEGATED_FILE + ".",
                SAME_SESSION_DIRECT_PARENT
                + "\nDirectly edit " + SAME_SESSION_DIRECT_FILE + ".",
                SAME_SESSION_DENY_PARENT
                + "\nDirectly write " + SAME_SESSION_DENIED_FILE + ".",
                DELEGATED_DENIAL_PARENT
                + "\nDelegate writing " + SAME_SESSION_DENIED_FILE + " to general.",
            ],
            verify,
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        assert [record["stage"] for record in stages] == [
            "same-session-lead-dispatch",
            "same-session-child-write",
            "same-session-child-done",
            "same-session-lead-final",
            "same-session-direct-write",
            "same-session-direct-done",
            "same-session-direct-denied-attempt",
            "same-session-direct-denied-retry",
            "same-session-direct-denied-final",
            "delegated-denial-lead-dispatch",
            "delegated-denial-child-write",
            "delegated-denial-child-done",
            "delegated-denial-fallback",
            "delegated-denial-final",
        ], stages
        by_stage = {record["stage"]: record for record in stages}
        lead_stage_names = (
            "same-session-lead-dispatch",
            "same-session-lead-final",
            "same-session-direct-write",
            "same-session-direct-done",
            "same-session-direct-denied-attempt",
            "same-session-direct-denied-retry",
            "same-session-direct-denied-final",
            "delegated-denial-lead-dispatch",
            "delegated-denial-fallback",
            "delegated-denial-final",
        )
        for name in lead_stage_names:
            record = by_stage[name]
            assert record["model"] == "sol", record
            assert {"edit", "write", "subagent"} <= set(record["tools"]), record
            assert record["credential"] == "local-orchestrator", record
        assert "consult_adviser" not in by_stage["same-session-lead-dispatch"]["tools"], stages
        worker_stage_names = (
            "same-session-child-write",
            "same-session-child-done",
            "delegated-denial-child-write",
            "delegated-denial-child-done",
        )
        for name in worker_stage_names:
            record = by_stage[name]
            assert record["model"] == "auto", record
            assert {"read", "write", "edit"} <= set(record["tools"]), record
            assert record["credential"] == "local-gateway", record
            assert "consult_adviser" not in record["tools"], record

        direct_denied = by_stage["same-session-direct-denied-retry"]["results"]
        assert "permission.rejected" in direct_denied[0], direct_denied
        final_denied = by_stage["same-session-direct-denied-final"]["results"]
        assert len(final_denied) >= 2, final_denied
        assert (
            "Permission denial" in final_denied[1]
            or "retry or fallback" in final_denied[1]
        ), final_denied
        assert "permission.rejected" not in final_denied[1], final_denied
        child_denied = by_stage["delegated-denial-child-done"]["results"]
        assert child_denied and "permission.rejected" in child_denied[-1], child_denied
        delegated_final = by_stage["delegated-denial-final"]["results"]
        assert delegated_final, by_stage["delegated-denial-final"]
        assert (
            "Permission denial" in delegated_final[-1]
            or "retry or fallback" in delegated_final[-1]
        ), delegated_final
        assert "permission.rejected" not in delegated_final[-1], delegated_final

        expected_finals = (
            SAME_SESSION_FINAL,
            SAME_SESSION_DIRECT_FINAL,
            SAME_SESSION_DENIED_FINAL,
            DELEGATED_DENIAL_FINAL,
        )
        expected_tools = (
            ["subagent"],
            ["write"],
            ["write", "write"],
            ["subagent", "write"],
        )
        for (events, texts), final, tools_expected in zip(
            results, expected_finals, expected_tools
        ):
            assert texts and texts[-1] == final, (final, texts)
            tools_used = [
                event["part"]["tool"]
                for event in events if event["type"] == "tool_use"
            ]
            assert tools_used == tools_expected, (final, tools_used)
        assert not any(record["model"] == "astra" for record in records), records
        assert not any(record["stage"].startswith("advice") for record in stages), stages
        assert not any(record["status"] == 403 for record in stages), stages


def exercise_distinct_model_substitution(gateway):
    with distinct_gateway(gateway, "same-session") as distinct:
        config = distinct_orchestrator_config(
            distinct,
            "same-session-model-substitution-routing",
            orchestrator_model="local-gateway/work",
        )
        assert "work" in config["providers"]["local-gateway"]["models"]

        def verify(project):
            delegated = project / SAME_SESSION_DELEGATED_FILE
            direct = project / SAME_SESSION_DIRECT_FILE
            assert delegated.is_file(), list(project.iterdir())
            assert delegated.read_text() == SAME_SESSION_DELEGATED_EDIT
            assert direct.is_file(), list(project.iterdir())
            assert direct.read_text() == SAME_SESSION_DIRECT_EDIT
            assert not (project / SAME_SESSION_DENIED_FILE).exists(), (
                list(project.iterdir())
            )

        results = run_distinct_turns(
            distinct,
            config,
            "Distinct configured model substitution regression",
            [
                SAME_SESSION_PARENT
                + "\nDelegate the permitted edit in "
                + SAME_SESSION_DELEGATED_FILE + ".",
                SAME_SESSION_DIRECT_PARENT
                + "\nDirectly edit " + SAME_SESSION_DIRECT_FILE + ".",
            ],
            verify,
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        assert [record["stage"] for record in stages] == [
            "same-session-lead-dispatch",
            "same-session-child-write",
            "same-session-child-done",
            "same-session-lead-final",
            "same-session-direct-write",
            "same-session-direct-done",
        ], stages
        by_stage = {record["stage"]: record for record in stages}
        lead_stage_names = (
            "same-session-lead-dispatch",
            "same-session-lead-final",
            "same-session-direct-write",
            "same-session-direct-done",
        )
        for name in lead_stage_names:
            record = by_stage[name]
            assert record["model"] == "work", record
            assert {"edit", "write", "subagent"} <= set(record["tools"]), record
            assert "consult_adviser" not in record["tools"], record
        for name in ("same-session-child-write", "same-session-child-done"):
            record = by_stage[name]
            assert record["model"] == "auto", record
            assert "consult_adviser" not in record["tools"], record
        assert not any(record["model"] == "astra" for record in records), records
        assert not any(record["stage"].startswith("advice") for record in stages), stages
        assert not any(record["status"] == 403 for record in stages), stages
        for (events, texts), final, expected in zip(
            results,
            (SAME_SESSION_FINAL, SAME_SESSION_DIRECT_FINAL),
            (["subagent"], ["write"]),
        ):
            assert texts and texts[-1] == final, (final, texts)
            tools_used = [
                event["part"]["tool"]
                for event in events if event["type"] == "tool_use"
            ]
            assert tools_used == expected, (final, tools_used)


def exercise_distinct_adviser(gateway):
    with distinct_gateway(gateway, "advice") as distinct:
        config = distinct_orchestrator_config(distinct, "distinct-adviser-routing")

        def verify(project):
            assert not list(project.iterdir()), list(project.iterdir())
            receipts = (project.parent / "state/opencode/routing/dispatches.jsonl").read_text()
            rows = [json.loads(line) for line in receipts.splitlines()]
            lead_rows = [r for r in rows if r["responsibility"] == "lead"]
            advisers = [r for r in rows if r["responsibility"] == "adviser"]
            assert lead_rows and len(advisers) == 2, rows
            assert all(r["parent"] == lead_rows[0]["parent"] for r in advisers), rows
            assert all(r["reason"] == "conflicting_evidence" for r in advisers), rows
            assert all(
                token not in receipts
                for token in (
                    ADVICE_DECISION,
                    ADVICE_DECISION_TWO,
                    ADVICE_RECOMMENDATION,
                    ADVICE_RECOMMENDATION_TWO,
                    ADVICE_FACT_A,
                    ADVICE_FACT_B,
                    ADVICE_CONSTRAINT,
                    distinct["OPENCODE_FIXTURE_KEY"],
                    "Bearer ",
                )
            ), receipts

        events, texts = run_distinct_cli(
            distinct,
            config,
            "Distinct adviser success and duplicate regression",
            ADVICE_PARENT + "\nResolve the conflicting evidence using advice only.",
            verify,
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        assert [record["stage"] for record in stages] == [
            "advice-lead-initial",
            "advice-request",
            "advice-lead-duplicate",
            "advice-lead-distinct",
            "advice-request-two",
            "advice-lead-final",
        ], stages
        initial, advice, duplicate, distinct, advice_two, final = stages
        for record in (initial, duplicate, distinct, final):
            assert record["model"] == "sol", record
        assert "consult_adviser" in initial["tools"], initial
        for record, decision in ((advice, "one"), (advice_two, "two")):
            assert record["model"] == "astra", record
            assert record["stream"] is False and record["tools"] == [], record
            assert record["status"] == 200, record
            assert record["decision"] == decision, record
            assert (
                record["has_decision"]
                and record["has_constraints"]
                and record["has_facts"]
            ), record
        astra_records = [record for record in records if record["model"] == "astra"]
        assert len(astra_records) == 2, records
        results = final["results"]
        assert len(results) == 3, final
        assert all(
            ADVICE_RECOMMENDATION in result and ADVICE_FACT_A in result
            for result in results[:2]
        ), final
        assert ADVICE_RECOMMENDATION_TWO in results[2] and ADVICE_FACT_B in results[2], final
        assert ADVICE_RECOMMENDATION_TWO not in results[0] + results[1], final
        assert texts and texts[-1] == ADVICE_FINAL, (stages, texts)
        adviser_calls = [
            (event["part"]["state"]["input"]["decision"], event["part"]["state"]["status"])
            for event in events
            if event["type"] == "tool_use" and event["part"]["tool"] == "consult_adviser"
        ]
        assert adviser_calls == [
            (ADVICE_DECISION, "completed"),
            (ADVICE_DECISION, "completed"),
            (ADVICE_DECISION_TWO, "completed"),
        ], (stages, adviser_calls)


def exercise_distinct_adviser_failure(gateway, case, status, astra_stage, title):
    allowed_models = {"sol", "auto", "work", "deep"}
    if status != 403:
        allowed_models.add("astra")
    with distinct_gateway(
        gateway,
        case,
        allowed_models=allowed_models,
        advice_status=status,
    ) as distinct:
        config = distinct_orchestrator_config(distinct, case + "-routing")

        def verify(project):
            assert not list(project.iterdir()), list(project.iterdir())

        events, texts = run_distinct_cli(
            distinct,
            config,
            title,
            ADVICE_PARENT + "\nResolve the conflicting evidence using advice only.",
            verify,
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        assert [record["stage"] for record in stages] == [
            "advice-lead-initial",
            astra_stage,
            "advice-lead-failure-final",
        ], stages
        initial, requested, final = stages
        assert initial["model"] == "sol", initial
        assert "consult_adviser" in initial["tools"], initial
        assert requested["model"] == "astra", requested
        assert requested["stream"] is False and requested["tools"] == [], requested
        assert requested["status"] == status, requested
        assert (
            requested["has_decision"]
            and requested["has_constraints"]
            and requested["has_facts"]
        ), requested
        assert requested["decision"] == "one", requested
        assert sum(record["model"] == "astra" for record in records) == 1, records
        assert final["model"] == "sol", final
        assert (
            texts
            and ADVICE_FAILURE_FINAL in texts[-1]
            and ADVICE_DECISION in texts[-1]
            and str(status) in texts[-1]
        ), (stages, texts)
        tool_calls = [
            event["part"]
            for event in events
            if event["type"] == "tool_use"
            and event["part"]["tool"] == "consult_adviser"
        ]
        assert len(tool_calls) == 1, (stages, tool_calls)
        assert tool_calls[0]["state"]["input"] == {
            "decision": ADVICE_DECISION,
            "constraints": [ADVICE_CONSTRAINT],
            "facts": [ADVICE_FACT_A, ADVICE_FACT_B],
            "reason": "conflicting_evidence",
        }, (stages, tool_calls)
        assert tool_calls[0]["state"]["status"] in ("completed", "error"), (
            stages,
            tool_calls,
        )


def exercise_distinct_adviser_missing_alias(gateway):
    exercise_distinct_adviser_failure(
        gateway,
        "advice-403",
        403,
        "advice-missing-alias",
        "Distinct adviser missing alias 403 regression",
    )


def exercise_distinct_adviser_outage(gateway):
    exercise_distinct_adviser_failure(
        gateway,
        "advice-outage",
        503,
        "advice-outage",
        "Distinct adviser outage regression",
    )


def exercise_distinct_separate_provider(gateway):
    with distinct_gateway(gateway, "default", separate_keys=True) as distinct:
        assert distinct["OPENCODE_FIXTURE_KEY"] != distinct["OPENCODE_ORCHESTRATOR_KEY"]
        config = separate_orchestrator_config(
            distinct, "separate-provider-delegation"
        )
        assert config["policies"] == [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
            {
                "action": "provider.use",
                "resource": "local-orchestrator",
                "effect": "allow",
            },
        ], config["policies"]
        assert set(config["providers"]["local-orchestrator"]["models"]) == {
            LEAD_ALIAS,
            "astra",
        }
        assert config["agents"]["orchestrator"]["model"] == (
            f"local-orchestrator/{LEAD_ALIAS}"
        )
        assert config["plugins"][0]["options"]["leadModel"] == (
            f"local-orchestrator/{LEAD_ALIAS}"
        )
        assert not (
            {"sol", "astra", LEAD_ALIAS}
            & set(config["providers"]["local-gateway"]["models"])
        )
        assert config["agents"]["general"]["model"] == "local-gateway/auto"
        assert config["agents"]["explore"]["model"] == "local-gateway/auto"

        def verify_delegation(project):
            owned = project / "owned.txt"
            assert owned.is_file(), list(project.iterdir())
            assert owned.read_text() == DISTINCT_EDIT
            assert not (project / "denied.txt").exists(), list(project.iterdir())
            receipts = (
                project.parent / "state/opencode/routing/dispatches.jsonl"
            ).read_text()
            rows = [json.loads(line) for line in receipts.splitlines()]
            lead_rows = [r for r in rows if r["responsibility"] == "lead"]
            workers = [r for r in rows if r["responsibility"] == "worker"]
            assert lead_rows and workers, rows
            assert all(r["parent"] == lead_rows[0]["parent"] for r in workers), rows
            assert len({r["assignment"] for r in workers}) == 2, rows
            assert all(
                token not in receipts
                for token in (
                    DISTINCT_EXPLORE,
                    DISTINCT_GENERAL,
                    DISTINCT_EDIT,
                    "write assigned content",
                    distinct["OPENCODE_FIXTURE_KEY"],
                    distinct["OPENCODE_ORCHESTRATOR_KEY"],
                )
            ), receipts

        events, texts = run_distinct_cli(
            distinct,
            config,
            "Separate orchestrator provider delegation regression",
            DISTINCT_PARENT + "\nFix the known failure in owned.txt.",
            verify_delegation,
            provider_keys=separate_provider_keys(distinct),
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        assert [record["stage"] for record in stages] == [
            "lead-dispatch-explore",
            "explore-child",
            "lead-dispatch-general",
            "general-child-write",
            "general-child-done",
            "lead-final",
        ], stages
        by_stage = {record["stage"]: record for record in stages}
        for stage in ("lead-dispatch-explore", "lead-dispatch-general", "lead-final"):
            assert by_stage[stage]["model"] == "sol", (stage, by_stage[stage])
            assert by_stage[stage]["credential"] == "local-orchestrator", (
                stage,
                by_stage[stage],
            )
            assert {"patch", "subagent"} <= set(by_stage[stage]["tools"]), (
                stage,
                by_stage[stage],
            )
        for stage in ("explore-child", "general-child-write", "general-child-done"):
            assert by_stage[stage]["model"] == "auto", (stage, by_stage[stage])
            assert by_stage[stage]["credential"] == "local-gateway", (
                stage,
                by_stage[stage],
            )
        assert not any(record["status"] == 403 for record in stages), stages
        assert not any(record["stage"] == "wrong-credential" for record in records), records
        assert not any(record["model"] == "astra" for record in records), records
        assert not any(record["stage"].startswith("advice") for record in stages), stages
        assert texts and texts[-1] == DISTINCT_FINAL, (stages, texts)
        calls = [
            (event["part"]["tool"], event["part"]["state"]["status"])
            for event in events
            if event["type"] == "tool_use"
        ]
        assert calls == [("subagent", "completed"), ("subagent", "completed")], (
            stages,
            calls,
        )

    with distinct_gateway(gateway, "advice", separate_keys=True) as distinct:
        assert distinct["OPENCODE_FIXTURE_KEY"] != distinct["OPENCODE_ORCHESTRATOR_KEY"]
        config = separate_orchestrator_config(distinct, "separate-provider-adviser")

        def verify_advice(project):
            assert not list(project.iterdir()), list(project.iterdir())
            receipts = (
                project.parent / "state/opencode/routing/dispatches.jsonl"
            ).read_text()
            rows = [json.loads(line) for line in receipts.splitlines()]
            lead_rows = [r for r in rows if r["responsibility"] == "lead"]
            advisers = [r for r in rows if r["responsibility"] == "adviser"]
            assert lead_rows and len(advisers) == 2, rows
            assert all(r["parent"] == lead_rows[0]["parent"] for r in advisers), rows
            assert all(
                token not in receipts
                for token in (
                    ADVICE_RECOMMENDATION,
                    ADVICE_RECOMMENDATION_TWO,
                    ADVICE_FACT_A,
                    ADVICE_FACT_B,
                    ADVICE_CONSTRAINT,
                    distinct["OPENCODE_FIXTURE_KEY"],
                    distinct["OPENCODE_ORCHESTRATOR_KEY"],
                    "Bearer ",
                )
            ), receipts

        events, texts = run_distinct_cli(
            distinct,
            config,
            "Separate orchestrator provider adviser regression",
            ADVICE_PARENT + "\nResolve the conflicting evidence using advice only.",
            verify_advice,
            provider_keys=separate_provider_keys(distinct),
        )
        records = distinct_records(distinct)
        stages = distinct_stages(distinct)
        assert [record["stage"] for record in stages] == [
            "advice-lead-initial",
            "advice-request",
            "advice-lead-duplicate",
            "advice-lead-distinct",
            "advice-request-two",
            "advice-lead-final",
        ], stages
        initial, advice, duplicate, distinct_advice, advice_two, final = stages
        for record in (initial, duplicate, distinct_advice, final):
            assert record["model"] == "sol", record
            assert record["credential"] == "local-orchestrator", record
        assert "consult_adviser" in initial["tools"], initial
        for record, decision in ((advice, "one"), (advice_two, "two")):
            assert record["model"] == "astra", record
            assert record["credential"] == "local-orchestrator", record
            assert record["stream"] is False and record["tools"] == [], record
            assert record["status"] == 200, record
            assert record["decision"] == decision, record
            assert (
                record["has_decision"]
                and record["has_constraints"]
                and record["has_facts"]
            ), record
        assert not any(record["status"] == 403 for record in stages), stages
        assert not any(record["stage"] == "wrong-credential" for record in records), records
        results = final["results"]
        assert len(results) == 3, final
        assert all(
            ADVICE_RECOMMENDATION in result and ADVICE_FACT_A in result
            for result in results[:2]
        ), final
        assert ADVICE_RECOMMENDATION_TWO in results[2] and ADVICE_FACT_B in results[2], final
        assert ADVICE_RECOMMENDATION_TWO not in results[0] + results[1], final
        assert texts and texts[-1] == ADVICE_FINAL, (stages, texts)
        adviser_calls = [
            (event["part"]["state"]["input"]["decision"], event["part"]["state"]["status"])
            for event in events
            if event["type"] == "tool_use" and event["part"]["tool"] == "consult_adviser"
        ]
        assert adviser_calls == [
            (ADVICE_DECISION, "completed"),
            (ADVICE_DECISION, "completed"),
            (ADVICE_DECISION_TWO, "completed"),
        ], (stages, adviser_calls)

    with distinct_gateway(gateway, "plan", separate_keys=True) as distinct:
        config = separate_orchestrator_config(distinct, "separate-provider-swapped")

        def verify_swapped(project):
            assert not list(project.iterdir()), list(project.iterdir())

        result = run_cli(
            distinct,
            config,
            "Separate orchestrator provider swapped credential regression",
            PLAN_PARENT + "\nPlan how to update owned.txt; do not edit anything.",
            verify=verify_swapped,
            env_key=False,
            provider_keys=separate_provider_keys(distinct, swap=True),
        )
        records = distinct_records(distinct)
        assert records, "No requests reached the fixture gateway"
        assert all(record["status"] == 403 for record in records), records
        assert not any(record["stage"] == "plan-lead" for record in records), records
        assert any(
            record["stage"] == "wrong-credential"
            and record["model"] == LEAD_ALIAS
            and record["credential"] == "local-orchestrator"
            and record.get("expected_credential") == "local-orchestrator"
            and record.get("received_credential") == "local-gateway"
            for record in records
        ), records
        assert PLAN_FINAL not in result.stdout, result.stdout


if __name__ == "__main__":
    with gateway_session(DelegationProvider) as fixture:
        exercise_distinct_default_orchestrator(fixture)
        exercise_distinct_plan_only(fixture)
        exercise_distinct_permission_denial(fixture)
        exercise_distinct_explicit_override(fixture)
        exercise_distinct_same_session(fixture)
        exercise_distinct_model_substitution(fixture)
        exercise_distinct_adviser(fixture)
        exercise_distinct_adviser_missing_alias(fixture)
        exercise_distinct_adviser_outage(fixture)
        exercise_distinct_separate_provider(fixture)
        exercise_native_cli_scope(fixture)
        exercise_native_cli_scope(fixture, GSD_PARENT)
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
    print("OpenCode kept the Sol lead while General and Explore used Auto without advisory calls.")
    print("OpenCode completed delegated and direct edits in one session and blocked both denied paths.")
    print("OpenCode preserved the same-session workflow on a configured model without Astra.")
    print("OpenCode advised once, reused duplicate advice, and disclosed 403 and outage failures.")
    print("OpenCode kept separate orchestrator credentials for lead, advice and Auto workers.")
