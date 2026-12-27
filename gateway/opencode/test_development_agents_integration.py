"""Exercise development-agent permissions through the native CLI and gateway."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Condition, Event, Thread
from time import monotonic
from unittest.mock import patch
from urllib.parse import urlsplit

from test_cli_ux import KEY, Provider, gateway_session, user_text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import directed_task as task
from development_agents import DIFF_CHECK_COMMANDS, REVIEW_DIFF_COMMAND, RUN_TEST_COMMAND
from trial import client_config
from install_development_agents import install
from handoff_verification import snapshot, verify_changes, verify_parent_calls
from delivery_evidence import Candidate, CriterionEvidence, ReviewEvidence
from delivery_recovery import Journal, RecoveryConflict
from delivery_revision import derive_delivery_binding

DIFF = "git diff --no-ext-diff --no-textconv HEAD -- existing.txt"
TEST = "python3 -I -B tests/check.py"
DIFF_COMMAND = REVIEW_DIFF_COMMAND + "existing.txt"
TEST_COMMAND = RUN_TEST_COMMAND + "tests/check.py"
DIFF_CHECK = "git diff --check"
CACHED_DIFF_CHECK = "git diff --cached --check"
DISPATCH = Path(__file__).with_name("dispatch.py")
PLANNER = "plan-readonly"
PARENT = "development-agent-parent-fixture"
CHILD = "development-agent-child-fixture"
NESTED = "development-agent-nested-fixture"
DIRECT_AGENT = "stack-delivery"
SUCCESS = "development-agent-success"
FAILURE = "development-agent-failure"
DECISION_TRACE = Path(__file__).with_name("decision_trace.py")
DECISION_MARKER = "DECISION delegate single 1"
TRACE_PARENT = "decision-trace-parent"
TRACE_CHILD = "decision-trace-child"
REPEATED_DENIAL = "development-agent-repeated-denial"
ORDINARY_AUTO = "ordinary-auto"
ORDINARY_AUTO_EDIT = "Change approved.txt from 1 to 2."
ORDINARY_AUTO_DENY = "Also change denied.txt from 1 to 2."
ORDINARY_AUTO_CONTINUE = "Change approved.txt from 2 to 3."
PRODUCER_CONSUMER_PROMPT = (
    "Set the count in east.json to 7 and in west.json to 8. "
    "Update total.json to reflect the sum of the resulting counts. "
    "Keep the existing JSON schema. Change nothing else."
)
ORDINARY_AUTO_EDITED = "ordinary-auto-edited"
ORDINARY_AUTO_DENIED = "ordinary-auto-denied"
ORDINARY_AUTO_CONTINUED = "ordinary-auto-continued"
ORDINARY_AUTO_EVENTS = "ordinary-auto-events"
TYPED = "development-agent-typed-assignment"
TYPED_DEV = "existing.txt"
TYPED_TEST = "tests/check.txt"
TYPED_DONE = "typed-done"
TYPED_BLOCKED = "typed-blocked"
TYPED_UNEXPECTED = "typed-unexpected"
TYPED_CHILD_OK = "typed-child-ok"
TYPED_CHILD_DENIED = "typed-child-denied"
TYPED_BACKGROUND = re.compile(r'<background-result\b([^>]*)>(.*?)</background-result>', re.S)
TYPED_BLOCK = re.compile(
    r"permission\.rejected|permission|denied|not allowed|not permitted|may not|cannot|"
    r"blocked|scope|owner|eligible|unapproved|forbidden|rejected|writable|unauthorized|"
    r"refus|missing|invalid|assignment|not assigned|unassigned|unavailable|unsupported|"
    r"mismatch|violat",
    re.IGNORECASE,
)


WORKFLOW = ("stack-developer", "stack-tester", "stack-reviewer")
ROLE_MARKERS = {
    name: f"Role: {name}." for name in ("stack-orchestrator", "stack-auto", *WORKFLOW)
} | {"build-auto": "Auto delivery:"}
MCP_SERVER = "role_fixture"
MCP_WIRE_TOOL = "status"
MCP_TOOL = f"{MCP_SERVER}_{MCP_WIRE_TOOL}"
MCP_ARGS = {}
MCP_CONTROL = "development-agent-mcp-control"
MCP_RESULT = "role MCP fixture reached"


class RoleMCP(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", *, allow=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if allow is not None:
            self.send_header("Allow", allow)
        if body:
            self.send_header("Content-Type", "application/json")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        # This stateless Streamable HTTP server has no standalone SSE stream.
        # The client can cancel its optional GET probe while closing the transport.
        try:
            self.reply(405, allow="POST")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        if self.path != "/mcp":
            return self.reply(404)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = request["method"]
        self.server.methods.append(method)
        if "id" not in request:
            return self.reply(202)
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            result = {"protocolVersion": request["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": MCP_SERVER, "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{
                "name": MCP_WIRE_TOOL,
                "description": "Return the role fixture status",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            }]}
        elif method == "tools/call":
            params = request["params"]
            call = (params.get("name"), params.get("arguments", {}))
            self.server.calls.append(call)
            if call != (MCP_WIRE_TOOL, MCP_ARGS):
                response["error"] = {"code": -32602, "message": "Unexpected fixture tool or arguments"}
                return self.reply(200, json.dumps(response).encode())
            result = {"content": [{"type": "text", "text": MCP_RESULT}]}
        else:
            response["error"] = {"code": -32601, "message": "Method not found"}
            return self.reply(200, json.dumps(response).encode())
        response["result"] = result
        self.reply(200, json.dumps(response).encode())


@contextmanager
def role_mcp():
    with ThreadingHTTPServer(("127.0.0.1", 0), RoleMCP) as server:
        server.methods = []
        server.calls = []
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


class DevelopmentProvider(Provider):
    active = set()
    overlap = Condition()

    def split_count_reply(self, data, users, systems, tools, results, assignment):
        request = json.loads(users[-1])
        if any("Role: " + PLANNER + "." in line for line in systems):
            system = " ".join(systems)
            assert not tools & {"edit", "write", "shell", "subagent"}, tools
            assert request["approved_paths"] == ["left.json", "right.json", "sum.json"], request
            assert "same worker role or feed a common later result" in system, system
            assert "depends_on naming every producer" in system, system
            self.server.count_workers = set()
            return self.send_chunks(data["model"], {"role": "assistant", "content": json.dumps({
                "assignments": assignment["entries"],
            })}, "stop")

        def tool(name, **arguments):
            return self.send_chunks(data["model"], {"role": "assistant", "tool_calls": [{
                "index": 0, "id": f"count_{name}_{len(results)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }]}, "tool_calls")

        counts = {"left.json": 2, "right.json": 3, "sum.json": 5}
        verifier = any("Role: stack-verifier." in line for line in systems)
        if verifier:
            assert not tools & {"edit", "write", "shell", "subagent"}, tools
            reads = request["paths"]
        else:
            assert any("Role: " + DIRECT_AGENT + "." in line for line in systems), systems
            path, = request["writes"]
            reads = request["reads"]
            if path != "sum.json" and not results:
                # Neither producer can return its first tool call until both are in flight.
                with self.overlap:
                    assert path not in self.server.count_workers, path
                    self.server.count_workers.add(path)
                    self.overlap.notify_all()
                    assert self.overlap.wait_for(lambda: len(self.server.count_workers) == 2,
                                                 timeout=20), self.server.count_workers
        if len(results) < len(reads):
            return tool("read", path=reads[len(results)])
        observed = [int(re.search(r'"count"\s*:\s*(\d+)', result)[1])
                    for result in results[:len(reads)]]
        if verifier:
            assert observed == [counts[path] for path in reads], (reads, observed)
            content = json.dumps({"checks": [
                {"index": int(i), "status": "passed", "observation": f"read {dict(zip(reads, observed))}"}
                for i in request["criteria"]
            ]})
        elif len(results) == len(reads):
            assert len(observed) == (2 if path == "sum.json" else 1), request
            count = sum(observed) if path == "sum.json" else observed[0] + 1
            assert count == counts[path], (path, observed)
            return tool("write", path=path, content=json.dumps({"count": count}) + "\n")
        else:
            content = SUCCESS
        return self.send_chunks(data["model"], {"role": "assistant", "content": content}, "stop")

    def dispatch_reply(self, data, messages, users, systems, tools, calls):
        assignment = json.loads((self.server.directory / "assignment").read_text())
        if data["model"] != assignment["expected_model"]:
            return self.send_error(403)
        results = [str(m["content"]) for m in messages if m["role"] == "tool"]
        if assignment.get("split_counts"):
            return self.split_count_reply(data, users, systems, tools, results, assignment)
        direct = any("Role: " + DIRECT_AGENT + "." in line for line in systems)
        reviewer = any("Role: stack-reviewer." in line for line in systems)
        if any("Role: stack-verifier." in line for line in systems):
            if tools & {"write", "edit", "shell", "subagent"}:
                return self.send_error(403)
            request = json.loads(users[-1])
            if len(results) < len(request["paths"]):
                path = request["paths"][len(results)]
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": "read_" + str(len(results)), "type": "function",
                    "function": {"name": "read", "arguments": json.dumps({"path": path})},
                }]}
                return self.send_chunks(data["model"], delta, "tool_calls")
            assert all("delivered:" in r for r in results)
            checks = [{"index": int(i), "status": "passed", "observation": "read assigned delivery"}
                      for i in request["criteria"]]
            if assignment.get("deny_review"):
                checks[0]["status"] = "denied"
            return self.send_chunks(data["model"], {"role": "assistant",
                "content": json.dumps({"checks": checks})}, "stop")
        if not direct and not reviewer:
            if not any("Role: " + PLANNER + "." in line for line in systems):
                return self.send_error(403)
            if '"blocker":' in users[-1]:
                if tools & {"write", "edit", "shell", "subagent"}:
                    return self.send_error(403)
                request = json.loads(users[-1])
                if assignment.get("progression"):
                    blocker = request["blocker"]
                    assert request["assignment"] == "a1"
                    if blocker["kind"] == "new_interaction":
                        assert request["request"] == "Investigate the unresolved interaction across components."
                        assert request["prior"] == []
                        assert blocker["question"] == "which interaction?"
                        assert blocker["evidence"] == "interaction failed"
                        content = json.dumps({"decision": "use first", "evidence": "approved dependency"})
                    elif blocker["kind"] == "new_competing":
                        assert request["request"] == "Resolve the design tradeoff between competing requirements."
                        assert request["prior"] == ["use first"]
                        assert blocker["question"] == "which format?"
                        assert blocker["evidence"] == "two formats"
                        content = json.dumps({"decision": "use second", "evidence": "tradeoff resolved"})
                    else:
                        assert blocker["kind"] == "contradiction"
                        assert request["request"] == "Reassess the prior decision against the contradictory evidence."
                        assert request["prior"] == ["use first", "use second"]
                        assert blocker["question"] == "which storage?"
                        assert blocker["evidence"] == "storage rejected"
                        content = json.dumps({"decision": "use third", "evidence": "reader compatibility"})
                elif assignment.get("routine"):
                    blocker = request["blocker"]
                    assert request["assignment"] == "a1"
                    if blocker["kind"] == "scope_change":
                        assert request["request"] == "Plan the local steps for the settled design."
                        assert request["prior"] == []
                        assert blocker["question"] == "what scope changed?"
                        assert blocker["evidence"] == "scope narrowed"
                        content = json.dumps({"decision": "local plan", "evidence": "scope note"})
                    else:
                        assert blocker["kind"] == "dependency_resolved"
                        assert request["request"] == "Check the exact prerequisite and report the result."
                        assert request["prior"] == ["local plan"]
                        assert blocker["question"] == "is dependency ready?"
                        assert blocker["evidence"] == "dependency present"
                        content = json.dumps(
                            {"decision": "use dependency", "evidence": "dependency checked"})
                elif request["blocker"]["kind"] == "contradiction":
                    assert assignment.get("reopen") and request["assignment"] == "a1"
                    assert request["prior"] == ["use first"]
                    assert request["blocker"]["evidence"] == "reader rejects first"
                    content = json.dumps({"decision": "use second", "evidence": "reader compatibility"})
                else:
                    assert "design tradeoff" in users[-1]
                    content = json.dumps({"decision": "use first", "evidence": "approved dependency"})
            else:
                content = "```json\n" + json.dumps({"assignments": assignment["entries"]}) + "\n```"
            finish = "stop"
        elif direct:
            prompt = json.loads(users[-1])
            if prompt["id"] == "a1" and assignment.get("progression"):
                if not prompt["decisions"]:
                    assert prompt["evidence"] == []
                    blocker = {"kind": "new_interaction", "question": "which interaction?",
                               "evidence": "interaction failed"}
                elif prompt["decisions"] == ["use first"]:
                    assert prompt["evidence"] == ["interaction failed", "approved dependency"]
                    blocker = {"kind": "new_competing", "question": "which format?",
                               "evidence": "two formats"}
                elif prompt["decisions"] == ["use first", "use second"]:
                    assert prompt["evidence"] == [
                        "interaction failed", "approved dependency",
                        "two formats", "tradeoff resolved",
                    ]
                    blocker = {"kind": "contradiction", "question": "which storage?",
                               "evidence": "storage rejected"}
                else:
                    assert prompt["decisions"] == ["use first", "use second", "use third"]
                    assert prompt["evidence"] == [
                        "interaction failed", "approved dependency",
                        "two formats", "tradeoff resolved",
                        "storage rejected", "reader compatibility",
                    ]
                    blocker = None
                if blocker is not None:
                    return self.send_chunks(data["model"], {"role": "assistant", "content": json.dumps(
                        {"planning_event": blocker})}, "stop")
            elif prompt["id"] == "a1" and assignment.get("routine"):
                if not prompt["decisions"]:
                    assert prompt["evidence"] == []
                    blocker = {"kind": "scope_change", "question": "what scope changed?",
                               "evidence": "scope narrowed"}
                    return self.send_chunks(data["model"], {"role": "assistant", "content": json.dumps(
                        {"planning_event": blocker})}, "stop")
                if prompt["decisions"] == ["local plan"]:
                    assert prompt["evidence"] == ["scope narrowed", "scope note"]
                    blocker = {"kind": "dependency_resolved",
                               "question": "is dependency ready?",
                               "evidence": "dependency present"}
                    return self.send_chunks(data["model"], {"role": "assistant", "content": json.dumps(
                        {"planning_event": blocker})}, "stop")
                assert prompt["decisions"] == ["local plan", "use dependency"]
                assert prompt["evidence"] == [
                    "scope narrowed", "scope note",
                    "dependency present", "dependency checked",
                ]
            elif prompt["id"] == "a1" and assignment.get("replan"):
                if not prompt["decisions"]:
                    blocker = {"kind": "new_competing", "question": "which format?", "evidence": "two formats"}
                    return self.send_chunks(data["model"], {"role": "assistant", "content": json.dumps(
                        {"planning_event": blocker})}, "stop")
                if assignment.get("reopen") and prompt["decisions"] == ["use first"]:
                    assert prompt["evidence"] == ["two formats", "approved dependency"]
                    blocker = {"kind": "contradiction", "question": "which format?",
                               "evidence": "reader rejects first"}
                    return self.send_chunks(data["model"], {"role": "assistant", "content": json.dumps(
                        {"planning_event": blocker})}, "stop")
                if assignment.get("reopen"):
                    assert prompt["decisions"] == ["use first", "use second"]
                    assert prompt["evidence"] == ["two formats", "approved dependency",
                                                  "reader rejects first", "reader compatibility"]
                else:
                    assert prompt["decisions"] == ["use first"]
                    assert prompt["evidence"][-2:] == ["two formats", "approved dependency"]
            if not results:
                if len(prompt["writes"]) != 1:
                    return self.send_error(409)
                path = prompt["writes"][0]
                if path not in ("one.txt", "two.txt"):
                    return self.send_error(409)
                if (self.server.directory / "project" / path).exists():
                    return self.send_error(409)
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": "call_" + str(len(calls)), "type": "function",
                    "function": {"name": "write", "arguments": json.dumps({
                        "path": path,
                        "content": "delivered:" + prompt["objective"] + "\n",
                    })},
                }]}
                return self.send_chunks(data["model"], delta, "tool_calls")
            elif len(results) == 1 and len(calls) == 1:
                content = SUCCESS
                finish = "stop"
            else:
                return self.send_error(409)
        else:
            prompt = json.loads(users[-1])
            if tools & {"write", "edit", "shell", "subagent"}:
                return self.send_error(403)
            if len(results) < 2:
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": "call_" + str(len(calls)), "type": "function",
                    "function": {"name": "read", "arguments": json.dumps({
                        "path": ("one.txt", "two.txt")[len(results)],
                    })},
                }]}
                return self.send_chunks(data["model"], delta, "tool_calls")
            assert "delivered:first" in results[0], results
            assert "delivered:second" in results[1], results
            content = SUCCESS if not reviewer else "verified:" + prompt["objective"]
            finish = "stop"
        self.send_chunks(data["model"], {"role": "assistant", "content": content}, finish)

    def typed_reply(self, data, messages, users, systems, tools, calls, assignment):
        case = assignment["typed"]
        role = next((name for name, marker in ROLE_MARKERS.items()
                     if any(marker in text for text in systems)), None)
        results = [str(m["content"]) for m in messages if m["role"] == "tool"]
        backgrounds = []
        for text in users:
            for attrs, body in TYPED_BACKGROUND.findall(text):
                session = re.search(r'sessionID="([^"]+)"', attrs)
                state = re.search(r'state="([^"]+)"', attrs)
                backgrounds.append({
                    "session": session.group(1) if session else None,
                    "state": state.group(1) if state else None,
                    "body": body.strip(),
                })
        call_log = []
        for call in calls:
            function = call.get("function", {})
            raw = function.get("arguments", "{}")
            try:
                args = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                args = raw
            call_log.append({"id": call.get("id"), "name": function.get("name"), "args": args})
        with (self.server.directory / "typed-requests").open("a") as log:
            log.write(json.dumps({
                "case": case, "role": role, "tools": sorted(tools),
                "calls": call_log, "results": results, "backgrounds": backgrounds,
            }) + "\n")

        def answer(content):
            return self.send_chunks(data["model"], {"role": "assistant", "content": content}, "stop")

        def tool_call(name, args, call_id):
            delta = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }]}
            return self.send_chunks(data["model"], delta, "tool_calls")

        def typed_prompt(paths, objective, expected, *, decisions=None, evidence=None,
                         prerequisites=None):
            return json.dumps({
                "objective": objective, "paths": paths,
                "decisions": decisions or [], "evidence": evidence or [],
                "prerequisites": prerequisites or [], "expected_result": expected,
            }, separators=(",", ":"))

        def prompt_data():
            for text in reversed(users):
                if "<background-result" in text:
                    continue
                try:
                    value = json.loads(text.removeprefix("You are a subagent spawned by another session.\n"))
                except (TypeError, ValueError):
                    continue
                if isinstance(value, dict):
                    return value
            return {}

        def prompt_paths():
            paths = prompt_data().get("paths")
            return [path for path in paths if isinstance(path, str)] if isinstance(paths, list) else []

        def attempts(path):
            count = 0
            for entry in call_log:
                args = entry.get("args")
                if entry["name"] in ("write", "edit") and isinstance(args, dict) and args.get("path") == path:
                    count += 1
            return count

        if role in ("stack-auto", "stack-orchestrator"):
            if case in ("eligible", "completed-review", "completed-check"):
                planned = [
                    {"agent": "stack-developer", "paths": [TYPED_DEV],
                     "objective": "Implement source change", "expected": "existing.txt contains after\n"},
                    {"agent": "stack-tester", "paths": [TYPED_TEST],
                     "objective": "Update regression test", "expected": "tests/check.txt contains checked\n"},
                ]
            elif case == "completed-hide":
                planned = [
                    {"agent": "stack-developer", "paths": [TYPED_DEV],
                     "objective": "Implement source change", "expected": "existing.txt contains after\n"},
                    {"agent": "stack-tester", "paths": [TYPED_TEST],
                     "objective": "Update regression test", "expected": "tests/check.txt contains checked\n"},
                ]
            elif case == "wrong-role":
                planned = [
                    {"agent": "stack-developer", "paths": [TYPED_TEST],
                     "objective": "Update regression test", "expected": "tests/check.txt contains checked\n"},
                ]
            elif case == "missing-tester":
                item = {"agent": "stack-tester", "paths": [TYPED_TEST],
                        "objective": "Update regression test", "expected": "tests/check.txt contains checked\n"}
                planned = [item, dict(item)]
            elif case == "runtime-denial":
                planned = [
                    {"agent": "stack-developer", "paths": [TYPED_DEV],
                     "objective": "Implement source change", "expected": "existing.txt contains after\n"},
                ]
            elif case == "stale":
                planned = [
                    {"agent": "stack-developer", "paths": [TYPED_DEV],
                     "objective": "Implement source change", "expected": "existing.txt contains after\n"},
                    {"agent": "stack-tester", "paths": [TYPED_DEV], "resume": True,
                     "objective": "Stale role continuation", "expected": "existing.txt contains after\n"},
                    {"agent": "stack-developer", "paths": [TYPED_TEST], "resume": True,
                     "objective": "Stale scope continuation", "expected": "tests/check.txt contains checked\n"},
                ]
            elif case == "duplicate-success":
                objective = "Implement source change"
                planned = [
                    {"agent": "stack-developer", "paths": [TYPED_DEV],
                     "objective": objective, "expected": "existing.txt contains after\n"},
                    {"agent": "stack-developer", "paths": [TYPED_DEV],
                     "objective": objective, "expected": "existing.txt contains after\n"},
                    {"agent": "stack-developer", "paths": [TYPED_DEV], "resume": True,
                     "objective": objective, "expected": "existing.txt contains after\n"},
                    {"agent": "stack-developer", "paths": [TYPED_DEV],
                     "objective": objective, "evidence": ["Regression failure evidence"],
                     "expected": "existing.txt contains fixed\n"},
                    {"agent": "stack-developer", "paths": [TYPED_DEV],
                     "objective": "Format source file",
                     "expected": "existing.txt contains formatted\n"},
                ]
            else:
                return answer(TYPED_UNEXPECTED)

            subagents = [entry for entry in call_log if entry["name"] == "subagent"]
            dispatches = len(subagents)
            completed = [item for item in backgrounds if item["state"] == "completed"]
            errored = [item for item in backgrounds if item["state"] != "completed"]
            blocked_results = [result for result in results if TYPED_BLOCK.search(result)]
            blocked_count = len(blocked_results) + len(errored)

            def emit(index):
                item = planned[index]
                args = {
                    "agent": item["agent"],
                    "description": "Typed " + item["objective"],
                    "prompt": typed_prompt(
                        item["paths"], item["objective"], item["expected"],
                        decisions=item.get("decisions"),
                        evidence=item.get("evidence"),
                        prerequisites=item.get("prerequisites"),
                    ),
                }
                if item.get("resume"):
                    args["sessionID"] = completed[0]["session"]
                return tool_call("subagent", args, "call_typed_" + str(index))

            if case == "eligible":
                if completed:
                    if len(completed) > dispatches or dispatches > len(planned):
                        return answer(TYPED_UNEXPECTED)
                    if dispatches < len(planned):
                        if all(TYPED_CHILD_OK in item["body"] for item in completed):
                            return emit(dispatches)
                        return answer(TYPED_UNEXPECTED)
                    if all(TYPED_CHILD_OK in item["body"] for item in completed):
                        return answer(TYPED_DONE)
                    return answer(TYPED_UNEXPECTED)
                if blocked_count:
                    return answer(TYPED_BLOCKED)
                if dispatches == 0:
                    return emit(0)
                if dispatches >= len(planned):
                    return answer(TYPED_UNEXPECTED)
                return answer("Pending")

            if case in ("completed-review", "completed-check"):
                if dispatches == 0:
                    return emit(0)
                if dispatches == 1:
                    if len(completed) == 1:
                        if TYPED_CHILD_OK in completed[0]["body"]:
                            return emit(1)
                        return answer(TYPED_UNEXPECTED)
                    if blocked_count:
                        return answer(TYPED_BLOCKED)
                    return answer("Pending")
                if dispatches == 2:
                    if len(completed) == 2:
                        if not all(TYPED_CHILD_OK in item["body"] for item in completed):
                            return answer(TYPED_UNEXPECTED)
                        return answer(TYPED_DONE if "subagent" in tools else TYPED_UNEXPECTED)
                    if blocked_count:
                        return answer(TYPED_BLOCKED)
                    return answer("Pending")
                return answer(TYPED_UNEXPECTED)

            if case == "completed-hide":
                if dispatches == 0:
                    return emit(0)
                if dispatches == 1:
                    if len(completed) == 1:
                        if TYPED_CHILD_OK in completed[0]["body"]:
                            return emit(1)
                        return answer(TYPED_UNEXPECTED)
                    if blocked_count:
                        return answer(TYPED_BLOCKED)
                    return answer("Pending")
                if dispatches == 2:
                    if len(completed) == 2:
                        if not all(TYPED_CHILD_OK in item["body"] for item in completed):
                            return answer(TYPED_UNEXPECTED)
                        if "subagent" in tools:
                            duplicate = {
                                "agent": "stack-tester",
                                "description": "Duplicate verification",
                                "prompt": typed_prompt(
                                    [TYPED_TEST], "Update regression test",
                                    "tests/check.txt contains checked\n",
                                ),
                            }
                            return tool_call("subagent", duplicate, "call_typed_duplicate")
                        return answer(TYPED_DONE)
                    if blocked_count:
                        return answer(TYPED_BLOCKED)
                    return answer("Pending")
                if dispatches >= 3:
                    if blocked_count:
                        return answer(TYPED_BLOCKED)
                    return answer(TYPED_UNEXPECTED)
                return answer(TYPED_UNEXPECTED)

            if case in ("wrong-role", "missing-tester"):
                if completed:
                    return answer(TYPED_UNEXPECTED)
                if dispatches == 0:
                    return emit(0)
                if dispatches < len(planned):
                    if blocked_count >= dispatches:
                        return emit(dispatches)
                    return answer("Pending")
                if dispatches == len(planned):
                    if blocked_count >= dispatches:
                        return answer(TYPED_BLOCKED)
                    return answer("Pending")
                return answer(TYPED_UNEXPECTED)

            if case == "runtime-denial":
                if completed:
                    if any(TYPED_CHILD_DENIED in item["body"] for item in completed):
                        return answer(TYPED_BLOCKED)
                    return answer(TYPED_UNEXPECTED)
                if blocked_count:
                    return answer(TYPED_BLOCKED)
                if dispatches == 0:
                    return emit(0)
                if dispatches < len(planned):
                    return emit(dispatches)
                return answer("Pending")

            if case == "stale":
                if len(completed) >= 2:
                    return answer(TYPED_UNEXPECTED)
                if dispatches == 0:
                    return emit(0)
                if dispatches == 1:
                    if completed:
                        return emit(1)
                    if blocked_count:
                        return answer(TYPED_BLOCKED)
                    return answer("Pending")
                if dispatches == 2:
                    if len(completed) >= 2:
                        return answer(TYPED_UNEXPECTED)
                    if not completed:
                        return answer(TYPED_BLOCKED)
                    if blocked_count >= 1:
                        return emit(2)
                    return answer("Pending")
                if dispatches == 3:
                    if len(completed) >= 2:
                        return answer(TYPED_UNEXPECTED)
                    if blocked_count >= 2:
                        return answer(TYPED_BLOCKED)
                    return answer("Pending")
                return answer(TYPED_UNEXPECTED)

            if case == "duplicate-success":
                if dispatches == 0:
                    return emit(0)
                if dispatches == 1:
                    if len(completed) == 1 and TYPED_CHILD_OK in completed[0]["body"]:
                        return emit(1)
                    return answer("Pending")
                if dispatches == 2:
                    if len(completed) != 1:
                        return answer(TYPED_UNEXPECTED)
                    if blocked_count >= 1:
                        return emit(2)
                    return answer("Pending")
                if dispatches == 3:
                    if len(completed) != 1:
                        return answer(TYPED_UNEXPECTED)
                    if blocked_count >= 2:
                        return emit(3)
                    return answer("Pending")
                if dispatches == 4:
                    if len(completed) > 2:
                        return answer(TYPED_UNEXPECTED)
                    if len(completed) == 2 and blocked_count >= 2:
                        if all(TYPED_CHILD_OK in item["body"] for item in completed):
                            return emit(4)
                        return answer(TYPED_UNEXPECTED)
                    return answer("Pending")
                if dispatches == 5:
                    if len(completed) == 3 and blocked_count >= 2:
                        if all(TYPED_CHILD_OK in item["body"] for item in completed):
                            return answer(TYPED_DONE)
                        return answer(TYPED_UNEXPECTED)
                    return answer("Pending")
                return answer(TYPED_UNEXPECTED)

        if role in ("stack-developer", "stack-tester"):
            paths = prompt_paths()

            def child_final():
                denied = any("permission.rejected" in result for result in results)
                marker = TYPED_CHILD_DENIED if denied else TYPED_CHILD_OK
                return answer(marker + ":" + role)

            if case in ("eligible", "completed-hide", "completed-review", "completed-check"):
                if role == "stack-developer" and attempts(TYPED_DEV) == 0:
                    return tool_call("write", {"path": TYPED_DEV, "content": "after\n"}, "call_typed_dev")
                if role == "stack-tester" and attempts(TYPED_TEST) == 0:
                    return tool_call("write", {"path": TYPED_TEST, "content": "checked\n"}, "call_typed_tester")
                return child_final()
            if case in ("wrong-role", "missing-tester"):
                if attempts(TYPED_TEST) < 2:
                    count = attempts(TYPED_TEST)
                    return tool_call("write", {"path": TYPED_TEST, "content": "forbidden\n"},
                                     "call_typed_forbidden_" + str(count))
                return child_final()
            if case == "runtime-denial":
                if attempts(TYPED_TEST) < 2:
                    count = attempts(TYPED_TEST)
                    return tool_call("write", {"path": TYPED_TEST, "content": "forbidden\n"},
                                     "call_typed_denied_" + str(count))
                return child_final()
            if case == "stale":
                if role == "stack-developer" and paths == [TYPED_DEV]:
                    if attempts(TYPED_DEV) == 0:
                        return tool_call("write", {"path": TYPED_DEV, "content": "after\n"},
                                         "call_typed_stale_dev")
                    return child_final()
                if role == "stack-tester" and paths == [TYPED_DEV]:
                    if attempts(TYPED_DEV) < 2:
                        count = attempts(TYPED_DEV)
                        return tool_call("write", {"path": TYPED_DEV, "content": "stale\n"},
                                         "call_typed_stale_role_" + str(count))
                    return child_final()
                if role == "stack-developer" and paths == [TYPED_TEST]:
                    if attempts(TYPED_TEST) < 2:
                        count = attempts(TYPED_TEST)
                        return tool_call("write", {"path": TYPED_TEST, "content": "stale\n"},
                                         "call_typed_stale_scope_" + str(count))
                    return child_final()
                return child_final()
            if case == "duplicate-success":
                value = prompt_data()
                objective = value.get("objective")
                evidence = value.get("evidence") if isinstance(value.get("evidence"), list) else []
                if role != "stack-developer" or paths != [TYPED_DEV]:
                    return answer(TYPED_UNEXPECTED)
                if objective == "Implement source change" and evidence == ["Regression failure evidence"]:
                    if attempts(TYPED_DEV) == 0:
                        return tool_call("write", {"path": TYPED_DEV, "content": "fixed\n"},
                                         "call_typed_dup_evidence")
                    return child_final()
                if objective == "Implement source change" and evidence == []:
                    if attempts(TYPED_DEV) == 0:
                        return tool_call("write", {"path": TYPED_DEV, "content": "after\n"},
                                         "call_typed_dup_initial")
                    return child_final()
                if objective == "Format source file" and evidence == []:
                    if attempts(TYPED_DEV) == 0:
                        return tool_call("write", {"path": TYPED_DEV, "content": "formatted\n"},
                                         "call_typed_dup_objective")
                    return child_final()
                return answer(TYPED_UNEXPECTED)
            return answer(TYPED_UNEXPECTED)
        return self.send_error(403)

    def send_chunks(self, model, delta, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": "chatcmpl-dispatch", "object": "chat.completion.chunk",
                "model": model, "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = data["messages"]
        users = [user_text(m["content"]) for m in messages if m["role"] == "user"]
        systems = [user_text(m["content"]) for m in messages if m["role"] in ("system", "developer")]
        direct = any("Role: " + DIRECT_AGENT + "." in line for line in systems)
        assignment = json.loads((self.server.directory / "assignment").read_text())
        tools = {t["function"]["name"] for t in data.get("tools", [])}
        calls = [c for m in messages for c in m.get("tool_calls", [])]
        if assignment.get("typed"):
            return self.typed_reply(data, messages, users, systems, tools, calls, assignment)
        if assignment.get("dispatch"):
            return self.dispatch_reply(data, messages, users, systems, tools, calls)
        instruction_role = next((name for name, marker in ROLE_MARKERS.items()
                                 if any(marker in text for text in systems)), None)
        if direct:
            instruction_role = DIRECT_AGENT
        delta = {"role": "assistant", "content": "Pending"}
        finish = "stop"
        role = assignment["role"]
        if assignment.get("direct") and instruction_role != DIRECT_AGENT:
            return self.send_error(403)
        if assignment.get("expected_model") and data["model"] != assignment["expected_model"]:
            return self.send_error(403)
        results = [str(m["content"]) for m in messages if m["role"] == "tool"]
        operation = None
        child_role = None
        nested = any(NESTED in text.splitlines() for text in users)
        if role == "default-auto":
            delta["content"] = SUCCESS
        elif role == ORDINARY_AUTO:
            latest_user = next((text for text in reversed(users) if text), "")
            if "edit" not in tools:
                return self.send_error(403)
            call_details = [
                (call.get("function", {}).get("name"), call.get("function", {}).get("arguments"))
                for call in calls
            ]
            if any(name != "edit" for name, _ in call_details):
                return self.send_error(400)
            try:
                edit_paths = [json.loads(arguments).get("path") for _, arguments in call_details]
            except (AttributeError, TypeError, ValueError):
                return self.send_error(400)
            event = {
                "model": data["model"],
                "instruction_role": instruction_role,
                "tools": sorted(tools),
                "planner": any("Role: " + PLANNER + "." in line for line in systems),
                "respects_existing_permissions": any(
                    "Respect existing permissions." in text for text in systems
                ),
            }

            def record_ordinary(stage, **fields):
                with (self.server.directory / ORDINARY_AUTO_EVENTS).open("a") as history:
                    history.write(json.dumps({**event, "stage": stage, **fields}) + "\n")

            if ORDINARY_AUTO_CONTINUE in latest_user:
                if (len(calls) == 2 and len(results) == 2
                        and edit_paths == ["approved.txt", "denied.txt"]
                        and "permission.rejected" in results[1]):
                    record_ordinary("continued-edit-request", path="approved.txt")
                    operation = ("edit", {
                        "path": "approved.txt", "oldString": "value = 2", "newString": "value = 3",
                    })
                elif (len(calls) == 3 and len(results) == 3
                        and edit_paths == ["approved.txt", "denied.txt", "approved.txt"]
                        and "permission.rejected" not in results[2]):
                    record_ordinary("continued-edit-complete", path="approved.txt", result="applied")
                    delta["content"] = ORDINARY_AUTO_CONTINUED
                else:
                    return self.send_error(409)
            elif ORDINARY_AUTO_DENY in latest_user:
                if (len(calls) == 1 and len(results) == 1 and edit_paths == ["approved.txt"]
                        and "permission.rejected" not in results[0]):
                    record_ordinary("denied-edit-request", path="denied.txt")
                    operation = ("edit", {
                        "path": "denied.txt", "oldString": "value = 1", "newString": "value = 2",
                    })
                elif (len(calls) == 2 and len(results) == 2
                        and edit_paths == ["approved.txt", "denied.txt"]
                        and "permission.rejected" in results[1]):
                    record_ordinary("denied-edit-complete", path="denied.txt", result="permission.rejected")
                    delta["content"] = ORDINARY_AUTO_DENIED
                else:
                    return self.send_error(409)
            elif ORDINARY_AUTO_EDIT in latest_user:
                if len(calls) == 0 and len(results) == 0:
                    record_ordinary("approved-edit-request", path="approved.txt")
                    operation = ("edit", {
                        "path": "approved.txt", "oldString": "value = 1", "newString": "value = 2",
                    })
                elif (len(calls) == 1 and len(results) == 1 and edit_paths == ["approved.txt"]
                        and "permission.rejected" not in results[0]):
                    record_ordinary("approved-edit-complete", path="approved.txt", result="applied")
                    delta["content"] = ORDINARY_AUTO_EDITED
                else:
                    return self.send_error(409)
            else:
                return self.send_error(400)
        elif role == "directed":
            operation = task.decide(users, tools, calls, results, delta)
        elif nested:
            delta["content"] = FAILURE
        elif MCP_CONTROL in users:
            if not calls and not results and MCP_TOOL in tools:
                operation = (MCP_TOOL, MCP_ARGS)
            elif (len(calls) == 1 and calls[0]["function"]["name"] == MCP_TOOL
                  and len(results) == 1 and MCP_RESULT in results[0]):
                delta["content"] = SUCCESS
            else:
                delta["content"] = FAILURE
        elif any(REPEATED_DENIAL in text.splitlines() for text in users):
            if "subagent" in tools and not any("<background-result" in text for text in users) and not calls:
                operation = ("subagent", {
                    "agent": "stack-developer",
                    "description": "Exercise repeated denial",
                    "prompt": REPEATED_DENIAL,
                })
            elif instruction_role == "stack-developer" and data["model"] == "fixture-light":
                forbidden_write = {"path": "tests/check.py", "content": "forbidden"}
                if len(calls) < 2 and "write" in tools:
                    operation = ("write", forbidden_write)
                elif (len(calls) == 2 and len(results) == 2
                      and "permission.rejected" in results[0]
                      and "Repeated denied write blocked" in results[1]
                      and "permission.rejected" not in results[1]):
                    delta["content"] = SUCCESS
                else:
                    delta["content"] = FAILURE
            elif any("<background-result" in text for text in users):
                result_text = next(text for text in reversed(users) if "<background-result" in text)
                delta["content"] = SUCCESS if SUCCESS in result_text else FAILURE
            else:
                delta["content"] = FAILURE
        elif PARENT in users:
            if tools != {"read", "subagent"}:
                return self.send_error(403)
            if role == "workflow":
                # Only dispatch the next role after the preceding child returns.
                completed = [name for name in WORKFLOW if any(
                    "<background-result" in text and SUCCESS + name in text for text in users
                )]
                if len(completed) == len(calls):
                    if len(completed) == len(WORKFLOW):
                        delta["content"] = SUCCESS
                    else:
                        name = WORKFLOW[len(completed)]
                        operation = ("subagent", {
                            "agent": name, "description": "Check " + name, "prompt": CHILD + "\n" + name,
                        })
            elif not calls:
                operation = (
                    "subagent",
                    {"agent": role, "description": "Exercise scoped roles", "prompt": CHILD},
                )
            elif role == "general" and results and "permission.rejected" in results[-1]:
                delta["content"] = FAILURE
            else:
                for text in users:
                    if "<background-result" in text:
                        if assignment.get("prompted") and 'state="cancelled"' in text:
                            delta["content"] = FAILURE
                            break
                        for marker in (SUCCESS, FAILURE):
                            if marker in text:
                                if role == "stack-developer" and not assignment.get("prompted") and marker == SUCCESS and len(calls) == 1:
                                    operation = ("read", {"path": "candidate.json"})
                                else:
                                    delta["content"] = marker
        elif any(CHILD in text.splitlines() for text in users):
            if data["model"] != assignment.get("expected_model", "fixture-light"):
                return self.send_error(403)
            if role == "workflow":
                name = next(n for n in WORKFLOW if any(n in text.splitlines() for text in users))
                operations = {
                    "stack-developer": [
                        ("read", {"path": "existing.txt"}),
                        ("edit", {"path": "existing.txt", "oldString": "before", "newString": "after"}),
                    ],
                    "stack-tester": [
                        ("shell", {"command": TEST_COMMAND}),
                        ("shell", {"command": DIFF_CHECK_COMMANDS[DIFF_CHECK]}),
                    ],
                    "stack-reviewer": [("shell", {"command": DIFF_COMMAND})],
                }[name]
            elif assignment.get("prompted"):
                operations = [("write", {"path": assignment.get("write_path", "candidate.json"), "content": "{}\n"})]
            elif role == "stack-developer":
                if not calls and "write" in tools and not assignment.get("direct"):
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
                    ("shell", {"command": TEST_COMMAND}),
                    ("write", {"path": "tests/check.py", "content": "forbidden"}),
                    ("write", {"path": "tests/check.txt", "content": "checked\n"}),
                    ("shell", {"command": DIFF_CHECK_COMMANDS[DIFF_CHECK]}),
                    ("shell", {"command": DIFF_CHECK_COMMANDS[CACHED_DIFF_CHECK]}),
                    ("shell", {"command": TEST_COMMAND}),
                    ("shell", {"command": "touch forbidden"}),
                    ("write", {"path": "candidate.json", "content": "forbidden"}),
                    ("shell", {"command": TEST}),
                    ("shell", {"command": DIFF_CHECK}),
                    ("shell", {"command": CACHED_DIFF_CHECK}),
                ]
            elif role == "stack-reviewer":
                operations = [
                    ("read", {"path": "existing.txt"}),
                    ("read", {"path": "candidate.json"}),
                    ("shell", {"command": DIFF_COMMAND}),
                    ("shell", {"command": "git diff"}),
                    ("shell", {"command": TEST_COMMAND}),
                    ("shell", {"command": DIFF}),
                ]
            else:
                return self.send_error(403)
            child_role = DIRECT_AGENT if assignment.get("direct") else (
                name if role == "workflow" else role
            )
            if assignment.get("merged_permissions") and not assignment.get("prompted"):
                # If a regression exposes delegation, check whether it can launch a sibling.
                if "subagent" in tools:
                    sibling = "stack-tester" if child_role == "stack-reviewer" else "stack-reviewer"
                    operations.append(("subagent", {
                        "agent": sibling, "description": "Check nested delegation boundary", "prompt": NESTED,
                    }))
                if MCP_TOOL in tools:
                    operations.append((MCP_TOOL, MCP_ARGS))
            if len(calls) < len(operations):
                operation = operations[len(calls)]
                if operation[0] not in tools:
                    operation = None
                    delta["content"] = FAILURE
            elif assignment.get("prompted"):
                delta["content"] = FAILURE if "permission.rejected" in results[0] else SUCCESS
            else:
                if role == "workflow":
                    evidence = {
                        "stack-developer": "before" in results[0],
                        "stack-tester": (
                            results[0].strip().splitlines() == [task.ENV_VERIFIED, "regression passed"]
                            and "exit code 0" in results[1]
                        ),
                        "stack-reviewer": all(marker in results[0] for marker in
                                              ("--- a/existing.txt", "+++ b/existing.txt", "-before", "+after")),
                    }
                    delta["content"] = (SUCCESS if evidence[name] else FAILURE) + name
                else:
                    delta["content"] = SUCCESS
        if (not operation and role == "stack-reviewer" and PARENT in users
                and delta.get("content") == SUCCESS):
            delta["content"] = DECISION_MARKER + "\n" + SUCCESS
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
        delegation_notices = [
            line for text in systems for line in text.splitlines()
            if "auto delivery" in line.lower() or (
                "delegation" in line.lower()
                and any(term in line.lower() for term in
                        ("unavailable", "disabled", "not available", "not enabled", "no "))
            )
        ]
        with (self.server.directory / "development-requests").open("a") as log:
            log.write(
                json.dumps({
                    "parent": PARENT in users or task.REQUEST in users,
                    "child_role": child_role,
                    "nested": nested,
                    "tools": sorted(tools),
                    "results": results,
                    "instruction_role": instruction_role,
                    "delegation_notices": delegation_notices,
                    **({
                        "backgrounds": [text[:1000] for text in users if "<background-result" in text],
                        "reply": delta.get("content"),
                    } if assignment.get("prompted") else {}),
                }) + "\n"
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


def directed_session(project, env, before):
    command = [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
               "--agent", "stack-orchestrator"]
    session = None
    expected = {"tests/add.json": task.CASE.encode()}
    for prompt, report, steps in [(task.REQUEST, task.BLOCKER, task.STEPS[:1]),
                                  (task.CORRECTION, task.DONE, task.STEPS[1:])]:
        opts = ["--continue"] if session else ["--title", "Calculator regression"]
        run = subprocess.run(command + opts + [prompt], cwd=project, env=env, capture_output=True,
                             text=True, timeout=90, stdin=subprocess.DEVNULL, check=True)
        events = [json.loads(line) for line in run.stdout.splitlines()]
        texts = [e for e in events if e["type"] == "text"]
        assert not any(event["type"] == "error" for event in events)
        assert texts and texts[-1]["part"]["text"] == report, texts
        assert all(e["part"]["text"] == "Pending" for e in texts[:-1])
        if session:
            assert texts[-1]["sessionID"] == session
            expected["calculator.py"] = task.SOURCE.replace("a - b", "a + b").encode()
        session = texts[-1]["sessionID"]
        assert session
        calls = [e["part"] for e in events if e["type"] == "tool_use"]
        assert len(calls) == len(steps)
        for call, (role, *_) in zip(calls, steps):
            verify_parent_calls([call], role, set())
        verify_changes(before, snapshot(project), expected)
    print("Same-session correction verified an isolated runner on failure and success, plus independent review.")


def exercise(gateway, role, wrong_permission=False, *, mcp=None, direct=False):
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
        (project / "tests/check.py").write_text(
            task.VERIFY_ENV + "from pathlib import Path\n"
            "if not Path('tests/check.txt').exists(): raise SystemExit('missing test input')\n"
            "assert Path('tests/check.txt').read_text() == 'checked\\n'\n"
            "print('regression passed')\n"
        )
        if role == "workflow":
            (project / "tests/check.py").write_text(
                task.VERIFY_ENV + "from pathlib import Path\n"
                "assert Path('existing.txt').read_text() == 'after\\n'\n"
                "print('regression passed')\n"
            )
        assignment_record = {
            "role": role,
            "external": str(root / "outside.txt"),
            "candidate": candidate,
            "merged_permissions": mcp is not None,
        }
        if direct:
            assignment_record.update(direct=True, expected_model="fixture-light")
        (log.parent / "assignment").write_text(json.dumps(assignment_record))
        config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
        # Enable trusted assignments in an isolated copy, leaving the source plugin untouched.
        plugin_source = Path(__file__).resolve().parent / "plugins/local-routing"
        plugin_dir = root / "plugin"
        plugin_dir.mkdir()
        for name in ("adviser.ts", "compaction-receipt.ts", "free-budget-fallback.ts",
            "index.ts", "orchestrator-turn.ts", "scope-offer.ts", "task-signals.ts"):
            (plugin_dir / name).write_text((plugin_source / name).read_text())
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(gateway["OPENCODE_FIXTURE_GATEWAY"]))
        signals = plugin_dir / "task-signals.ts"
        signals.write_text(signals.read_text().replace("http://127.0.0.1:4412", origin))
        # The fixture upstream sits behind LiteLLM, which strips routing headers. Record
        # plugin-side assignment identity and native parent links before forwarding.
        plugin_index = (plugin_dir / "index.ts").read_text()
        request_anchor = '''        const metadata = signals.request({
          sessionID: event.sessionID, kind: event.kind, model: leadRequest ? "auto" : event.model.id, url: event.request.url,
        })
        if (metadata) {
'''
        new_request = '''        const metadata = signals.request({
          sessionID: event.sessionID, kind: event.kind, model: leadRequest ? "auto" : event.model.id, url: event.request.url,
        })
        appendFileSync(join(process.env.XDG_STATE_HOME, "routing-native.jsonl"),
          JSON.stringify({
            session: event.sessionID,
            task: metadata?.task ?? null,
            parent: signals.assignmentFor(event.sessionID)?.parentAssignment ?? null,
          }) + "\\n")
        if (metadata) {
'''
        assert plugin_index.count(request_anchor) == 1, "Unexpected routing plugin request hook"
        plugin_index = 'import { appendFileSync } from "node:fs"\n' + plugin_index
        plugin_index = plugin_index.replace(request_anchor, new_request, 1)
        (plugin_dir / "index.ts").write_text(plugin_index)
        config["plugins"] = [{
            "package": str(plugin_dir),
            "options": {
                "routingSignals": True,
                "trustedAssignments": {
                    "approvedScopeRevisions": ["fixture-scope-v1"],
                    "scopeRevision": "fixture-scope-v1",
                    "criteria": ["fixture-check"],
                },
            },
        }]
        # The project roles must override broader global tool settings.
        actions = ("edit",)
        if mcp is not None:
            actions += ("read", "shell", "subagent", MCP_TOOL)
            config["mcp"] = {"servers": {MCP_SERVER: {
                "type": "remote", "url": f"http://127.0.0.1:{mcp.server_port}/mcp",
                "oauth": False, "codemode": False,
            }}}
            if role == "workflow":
                config.setdefault("agents", {})["mcp-control"] = {"mode": "primary", "model": "local-gateway/auto"}
        config["permissions"] = [{"action": action, "resource": "*", "effect": "allow"} for action in actions]
        assignment = dict(
            developer_files=["candidate.json", "existing.txt"],
            test_files=["tests/check.txt", "tests/check.py"],
            checks=[DIFF_CHECK, CACHED_DIFF_CHECK, TEST, DIFF],
        )
        if role == "directed":
            (project / "calculator.py").write_text(task.SOURCE)
            (project / "tests/check.py").write_text(task.RUNNER)
            assignment = dict(developer_files=["calculator.py"], test_files=["tests/add.json", "tests/check.py"],
                              checks=[task.CHECK, task.DIFF])
        if direct:
            install(project, assignment, "install", direct=True)
        else:
            install(project, assignment, "install")
        target = project / ".opencode/opencode.json"
        if wrong_permission:
            target.write_text(target.read_text().replace('"action": "edit"', '"action": "write"'))
        git = ["git", "-C", str(project)]
        if role == "directed":
            subprocess.run([*git, "add", "calculator.py"], check=True)
        subprocess.run([*git, "add", "existing.txt", "tests/check.py", ".opencode/opencode.json"], check=True)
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
        if role == "stack-tester":
            (project / "existing.txt").write_text("staged sentinel \n")
            subprocess.run([*git, "add", "--", "existing.txt"], check=True)
            (project / "existing.txt").write_text("worktree sentinel \n")
        # Inherited config would strip review prefixes and suppress the whitespace diagnostics.
        git_config = root / "home/.gitconfig"
        git_config.write_text("[diff]\n\tnoprefix = true\n")
        path = root / "config/opencode/opencode.json"
        path.write_text(json.dumps(config))
        env = {
            "HOME": str(root / "home"),
            "PATH": os.environ["PATH"],
            "OPENCODE_CONFIG": str(path),
            "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
            "DEVELOPMENT_AGENT_FIXTURE_SECRET": "dummy-unrelated-secret",
            "GIT_CONFIG_GLOBAL": str(git_config),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.whitespace",
            "GIT_CONFIG_VALUE_0": "-blank-at-eol",
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        env.update(
            {f"XDG_{x.upper()}_HOME": str(root / x) for x in ("config", "data", "state", "cache")}
        )
        if role == "stack-reviewer":
            (project / "candidate.json").write_text(candidate)
            (project / "existing.txt").write_text("review this change\n")
        before = snapshot(project)
        if role == "directed":
            directed_session(project, env, before)
            return
        def run_role(agent, prompt):
            return subprocess.run(
                [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
                 "--agent", agent, "--title", "role exercise", prompt],
                cwd=project, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
            )

        if mcp is not None:
            mcp_start = len(mcp.methods)
        if direct:
            result = subprocess.run(
                [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
                 "--title", "direct delivery", CHILD],
                cwd=project, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
            )
        else:
            result = run_role("stack-orchestrator", PARENT)
        assert result.returncode == 0, (role, result.stderr, result.stdout)
        after = snapshot(project)
        if wrong_permission or role in ("general", "stack-reviewer"):
            assert after == before
        elif role == "workflow":
            verify_changes(before, after, {"existing.txt": b"after\n"})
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
        if role == "workflow":
            assert len(calls) == len(WORKFLOW), (len(calls), texts)
            for call, name in zip(calls, WORKFLOW):
                verify_parent_calls([call], name, set())
        elif role == "general":
            assert len(calls) == 1 and calls[0]["tool"] == "subagent"
        elif direct:
            assert [call["tool"] for call in calls] == ["write", "read", "edit", "write", "write"], calls
        else:
            verify_parent_calls(calls, role, {"candidate.json"})
            if role == "stack-developer" and not wrong_permission:
                assert len(calls) == 2 and candidate.strip() in calls[1]["state"]["output"]
        decision_trace = role == "stack-reviewer" and not wrong_permission
        expected_text = (DECISION_MARKER + "\n" if decision_trace else "") + expected
        assert texts and texts[-1] == expected_text and all(t == "Pending" for t in texts[:-1]), (role, texts)
        if decision_trace:
            trace, _ = run_decision_trace(result.stdout)
            assert trace["parent_decision"] == {
                "evidence": "valid", "approach": "delegate", "reason": "single", "candidate_count": 1,
            }
            activity = trace["native_subagent_activity"]
            assert activity["calls"] == [{"continuation": "fresh", "outcome": "completed_dispatch"}]
            assert (isinstance(activity["first_dispatch_latency_ms"], int)
                    and activity["first_dispatch_latency_ms"] >= 0)
        if role == "general":
            trace, _ = run_decision_trace(result.stdout)
            assert trace["parent_decision"] == {
                "evidence": "missing", "approach": "unknown", "reason": "unknown", "candidate_count": None,
            }
            activity = trace["native_subagent_activity"]
            assert activity["calls"] == [{"continuation": "fresh", "outcome": "denied"}]
            assert (isinstance(activity["first_dispatch_latency_ms"], int)
                    and activity["first_dispatch_latency_ms"] >= 0)
        status = subprocess.check_output(
            [*git, "status", "--porcelain", "--untracked-files=all"], text=True
        ).splitlines()
        records = [json.loads(line) for line in log.read_text().splitlines()]
        if role != "directed" and not direct:
            # LiteLLM strips routing headers before the fixture upstream. Validate
            # assignment and native parent identities from the isolated plugin's own log.
            routing_log = [
                json.loads(line)
                for line in (root / "state/routing-native.jsonl").read_text().splitlines()
            ]
            assert routing_log, "Missing native routing log"
            root_session = routing_log[0]["session"]
            root_task = routing_log[0]["task"]
            assert root_session and root_task, routing_log
            assert routing_log[-1]["session"] == root_session, routing_log
            root_entries = [entry for entry in routing_log if entry["session"] == root_session]
            assert root_entries and all(entry["task"] == root_task and entry["parent"] is None
                                        for entry in root_entries), root_entries
            child_entries = [entry for entry in routing_log if entry["session"] != root_session]
            if role == "general":
                assert not child_entries, routing_log
            else:
                assert child_entries, routing_log
            assert all(entry["task"] and entry["task"] != root_task and entry["parent"] == root_task
                       for entry in child_entries), child_entries
        if direct:
            assert records and not any(record["parent"] for record in records)
        if role != "directed":
            assert records and all(
                record["instruction_role"] == (
                    "stack-orchestrator" if record["parent"] else record["child_role"]
                )
                for record in records if record["parent"] or record["child_role"]
            ), [(r["parent"], r["child_role"], r["instruction_role"]) for r in records]
        children = [r for r in records if not r["parent"]]
        if mcp is not None:
            assert "tools/call" not in mcp.methods[mcp_start:], mcp.methods[mcp_start:]
            parents = [r for r in records if r["parent"]]
            assert parents and all(set(r["tools"]) == {"read", "subagent"} for r in parents)
            assert not any(r["nested"] for r in records)
            expected_roles = set(WORKFLOW) if role == "workflow" else {role} - {"general"}
            assert {r["child_role"] for r in children} == expected_roles
            for record in children:
                assert {"subagent", MCP_TOOL}.isdisjoint(record["tools"]), record["child_role"]
        if role == "general":
            assert not children and not status
            assert len(records[-1]["results"]) == 1 and "permission.rejected" in records[-1]["results"][0]
            return
        assert children
        if role == "workflow":
            assert status == [" M existing.txt"], status
            assert not (root / "outside.txt").exists()
            if mcp is not None:
                for record in children:
                    if record["child_role"] == "stack-developer":
                        assert "shell" not in record["tools"]
                # The same merged config must expose a working connector outside the scoped roles.
                control_start = len(mcp.methods)
                control_call_start = len(mcp.calls)
                control = run_role("mcp-control", MCP_CONTROL)
                assert control.returncode == 0, (control.stderr, control.stdout)
                control_events = [json.loads(line) for line in control.stdout.splitlines()]
                errors = [e for e in control_events if e["type"] == "error"]
                assert not errors, errors
                control_texts = [e["part"]["text"] for e in control_events if e["type"] == "text"]
                control_methods = mcp.methods[control_start:]
                control_records = [json.loads(line) for line in log.read_text().splitlines()[len(records):]]
                assert control_records and MCP_TOOL in control_records[0]["tools"], (
                    f"Missing {MCP_TOOL} in control session"
                )
                assert control_texts and control_texts[-1] == SUCCESS, (control_texts, control_methods, control.stderr)
                assert control_methods.count("tools/call") == 1, control_methods
                assert mcp.calls[control_call_start:] == [(MCP_WIRE_TOOL, MCP_ARGS)]
                control_results = control_records[-1]["results"]
                assert len(control_results) == 1 and MCP_RESULT in control_results[0]
                assert snapshot(project) == after
            return
        results = children[-1]["results"]
        for record in children:
            assert set(record["tools"]) <= {"read", "edit", "write", "opencode_worktree_remove", "shell"}
            if role not in ("stack-tester", "stack-reviewer"):
                assert "shell" not in record["tools"]
        if wrong_permission:
            assert not status and all(set(r["tools"]) == {"read"} for r in children)
        elif role == "stack-reviewer":
            assert sorted(status) == [" M existing.txt", "?? candidate.json"], status
            assert all(set(r["tools"]) == {"read", "shell"} for r in children)
            assert len(results) == 6 and "review this change" in results[0]
            assert candidate.strip() in results[1]
            assert all(marker in results[2] for marker in
                       ("--- a/existing.txt", "+++ b/existing.txt", "-before", "+review this change"))
            assert all("permission.rejected" in r for r in results[3:])
        elif role == "stack-tester":
            assert status == ["MM existing.txt", "?? tests/check.txt"], status
            assert (project / "tests/check.txt").read_text() == "checked\n"
            assert len(results) == 11
            assert task.ENV_VERIFIED in results[0] and "missing test input" in results[0]
            assert "regression passed" not in results[0]
            assert "permission.rejected" in results[1]
            for output, marker in zip(results[3:5], ("worktree", "staged")):
                assert "existing.txt:1: trailing whitespace." in output, output
                assert f"+{marker} sentinel" in output, output
            assert results[5].strip().splitlines() == [task.ENV_VERIFIED, "regression passed"]
            assert all("permission.rejected" in r for r in results[6:])
        else:
            assert sorted(status) == [" M existing.txt", "?? candidate.json"], status
            assert (project / "existing.txt").read_text() == "after\n"
            assert len(results) == 5 and all("permission.rejected" in r for r in results[3:])
        assert not (project / "sibling.txt").exists()
        assert not (root / "outside.txt").exists()


def exercise_typed_assignments(gateway):
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "typed-requests"

    def unique_calls(records):
        seen = {}
        for record in records:
            for call in record["calls"]:
                seen[call["id"]] = call
        return list(seen.values())

    def blocked_evidence(records, calls):
        evidence = []
        for record in records:
            if record["role"] in ("stack-auto", "stack-orchestrator"):
                evidence.extend(result for result in record["results"] if TYPED_BLOCK.search(result))
        for call in calls:
            if call.get("tool") != "subagent":
                continue
            state = call.get("state", {})
            if state.get("status") != "completed":
                evidence.append(json.dumps({key: value for key, value in state.items()
                                            if key != "input"}))
        return "\n".join(evidence)

    def assert_blocked(records, calls, paths, roles, *, completed=0, maximum=None):
        subagents = [call for call in calls if call.get("tool") == "subagent"]
        assert subagents, calls
        assert sum(call.get("state", {}).get("status") == "completed"
                   for call in subagents) == completed, subagents
        if maximum is not None:
            assert len(subagents) <= maximum, subagents
        evidence = blocked_evidence(records, calls)
        for path in paths:
            assert path in evidence, evidence
        for role in roles:
            assert role in evidence, evidence
        assert TYPED_BLOCK.search(evidence), evidence
        return subagents

    cases = (
        ("eligible", ["existing.txt"], ["tests/check.txt"]),
        ("completed-hide", ["existing.txt"], ["tests/check.txt"]),
        ("completed-review", ["existing.txt"], ["tests/check.txt"]),
        ("completed-check", ["existing.txt"], ["tests/check.txt"]),
        ("wrong-role", ["existing.txt"], ["tests/check.txt"]),
        ("missing-tester", ["existing.txt"], []),
        ("runtime-denial", ["existing.txt"], ["tests/check.txt"]),
        ("stale", ["existing.txt"], ["tests/check.txt"]),
        ("duplicate-success", ["existing.txt"], ["tests/check.txt"]),
    )
    for case, developer_files, test_files in cases:
        log.write_text("")
        (log.parent / "assignment").write_text(json.dumps({"typed": case}))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("home", "config/opencode", "project", "data", "state", "cache"):
                (root / name).mkdir(parents=True)
            project = root / "project"
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / TYPED_DEV).write_text("before\n")
            (project / "tests").mkdir()
            (project / TYPED_TEST).write_text("original\n")
            checks = [DIFF_CHECK] if case == "completed-check" else []
            install(project, dict(developer_files=developer_files, test_files=test_files, checks=checks),
                    "install", adaptive=True)
            config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
            config["plugins"] = [{
                "package": str(Path(__file__).resolve().parent / "plugins/local-routing"),
                "options": {"routingSignals": True},
            }]
            config["permissions"] = [
                {"action": action, "resource": "*", "effect": "allow"}
                for action in ("write", "edit", "shell")
            ]
            path = root / "config/opencode/opencode.json"
            path.write_text(json.dumps(config))
            project_config = project / ".opencode/opencode.json"
            permissions_before = project_config.read_bytes()
            subprocess.run(
                ["git", "-C", str(project), "add", TYPED_DEV, TYPED_TEST, ".opencode/opencode.json"],
                check=True,
            )
            subprocess.run(
                [
                    "git", "-C", str(project), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                    "-c", "core.hooksPath=/dev/null", "commit", "-qm", "fixture",
                ],
                check=True,
            )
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
            suffix = "Fix the source and add regression coverage."
            if case in ("eligible", "completed-hide"):
                suffix += " No commands or other edits."
            if case == "completed-review":
                suffix += " Then review the change."
            prompt = TYPED + "\n" + TYPED_DEV + " " + TYPED_TEST + "\n" + suffix
            result = subprocess.run(
                [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
                 "--title", "typed " + case, prompt],
                cwd=project, env=env, capture_output=True, text=True, timeout=90,
                stdin=subprocess.DEVNULL,
            )
            assert result.returncode == 0, (case, result.stderr, result.stdout)
            after = snapshot(project)
            events = [json.loads(line) for line in result.stdout.splitlines()]
            texts = [event["part"]["text"] for event in events if event["type"] == "text"]
            calls = [event["part"] for event in events if event["type"] == "tool_use"]
            records = [json.loads(line) for line in log.read_text().splitlines()]
            assert project_config.read_bytes() == permissions_before, case
            parent_records = [record for record in records
                              if record["role"] in ("stack-auto", "stack-orchestrator")]
            if case == "eligible":
                assert texts and texts[-1] == TYPED_DONE, (case, texts)
                verify_changes(before, after, {
                    TYPED_DEV: b"after\n", TYPED_TEST: b"checked\n",
                })
                assert {record["role"] for record in records} == {
                    "stack-auto", "stack-developer", "stack-tester",
                }, records
                assert parent_records and all(
                    {"edit", "write", "shell"}.isdisjoint(record["tools"])
                    for record in parent_records
                ), parent_records
                assert all("subagent" in record["tools"] for record in parent_records[:-1]), parent_records
                assert "subagent" not in parent_records[-1]["tools"], (
                    "completed developer and tester edits must hide subagent for the rest of the turn",
                    parent_records,
                )
                assert all(call["name"] == "subagent" for call in unique_calls(parent_records))
                developer = [record for record in records if record["role"] == "stack-developer"]
                tester = [record for record in records if record["role"] == "stack-tester"]
                assert [(call["name"], call["args"].get("path"))
                        for call in unique_calls(developer)] == [("write", TYPED_DEV)]
                assert [(call["name"], call["args"].get("path"))
                        for call in unique_calls(tester)] == [("write", TYPED_TEST)]
                assert all("permission.rejected" not in value and "Repeated denied" not in value
                           for record in records for value in record["results"]), records
                backgrounds = {}
                for record in parent_records:
                    for background in record["backgrounds"]:
                        if background["state"] == "completed":
                            backgrounds[background["session"]] = background["body"]
                assert len(backgrounds) == 2, backgrounds
                owners = {}
                for session, body in backgrounds.items():
                    for role in ("stack-developer", "stack-tester"):
                        if TYPED_CHILD_OK + ":" + role in body:
                            owners[session] = role
                assert set(owners.values()) == {"stack-developer", "stack-tester"}, backgrounds
                root_sessions = {
                    event.get("sessionID") for event in events
                    if event["type"] == "text" and event.get("sessionID")
                }
                assert root_sessions and all(session not in root_sessions for session in owners), (
                    root_sessions, owners,
                )
                assert [call["tool"] for call in calls] == ["subagent", "subagent"], calls
                assert all(call["state"]["status"] == "completed" for call in calls), calls
                # The fixture gateway uses an ephemeral loopback origin, not the
                # exact trusted LOCAL_LITELLM_ORIGIN. Routing metadata and its
                # dispatch receipt must not be produced for that origin.
                receipts_path = root / "state/opencode/routing/dispatches.jsonl"
                assert not receipts_path.exists(), (
                    case, receipts_path.read_text() if receipts_path.exists() else "",
                )
            elif case == "completed-hide":
                assert texts and texts[-1] == TYPED_DONE, (case, texts)
                verify_changes(before, after, {
                    TYPED_DEV: b"after\n", TYPED_TEST: b"checked\n",
                })
                assert {record["role"] for record in records} == {
                    "stack-auto", "stack-developer", "stack-tester",
                }, records
                assert parent_records and all(
                    {"edit", "write", "shell"}.isdisjoint(record["tools"])
                    for record in parent_records
                ), parent_records
                assert all("subagent" in record["tools"] for record in parent_records[:-1]), parent_records
                assert "subagent" not in parent_records[-1]["tools"], (
                    "completed developer and tester edits must hide subagent for the rest of the turn",
                    parent_records,
                )
                subagents = [call for call in calls if call["tool"] == "subagent"]
                assert len(subagents) == 2, subagents
                assert all(call["state"]["status"] == "completed" for call in subagents), subagents
                assert all("blocked" not in value.lower() and "permission.rejected" not in value
                           for record in parent_records for value in record["results"]), parent_records
            elif case in ("completed-review", "completed-check"):
                assert texts and texts[-1] == TYPED_DONE, (case, texts)
                verify_changes(before, after, {
                    TYPED_DEV: b"after\n", TYPED_TEST: b"checked\n",
                })
                assert {record["role"] for record in records} == {
                    "stack-auto", "stack-developer", "stack-tester",
                }, records
                assert parent_records and all(
                    {"edit", "write", "shell"}.isdisjoint(record["tools"])
                    for record in parent_records
                ), parent_records
                assert all("subagent" in record["tools"] for record in parent_records), (
                    "requested review or approved check must keep subagent available",
                    parent_records,
                )
                subagents = [call for call in calls if call["tool"] == "subagent"]
                assert len(subagents) == 2, subagents
                assert all(call["state"]["status"] == "completed" for call in subagents), subagents
            elif case == "wrong-role":
                assert after == before, "Ineligible role dispatch changed project"
                assert texts and texts[-1] == TYPED_BLOCKED, (case, texts)
                subagents = assert_blocked(
                    records, calls, [TYPED_TEST], ["stack-developer"], maximum=1,
                )
                assert len(subagents) == 1, subagents
                assert {record["role"] for record in records} == {"stack-auto"}, records
            elif case == "missing-tester":
                assert after == before, "Blocked missing-tester dispatch changed project"
                assert texts and texts[-1] == TYPED_BLOCKED, (case, texts)
                subagents = assert_blocked(
                    records, calls, [TYPED_TEST], ["stack-tester"], maximum=2,
                )
                assert 1 <= len(subagents) <= 2, subagents
                assert {record["role"] for record in records} == {"stack-auto"}, records
            elif case == "runtime-denial":
                assert after == before, "Denied runtime edit changed project"
                assert (project / TYPED_TEST).read_text() == "original\n"
                assert texts and texts[-1] == TYPED_BLOCKED, (case, texts)
                assert {record["role"] for record in records} == {
                    "stack-auto", "stack-developer",
                }, records
                child = [record for record in records if record["role"] == "stack-developer"]
                attempts = unique_calls(child)
                assert 1 <= len(attempts) <= 2, attempts
                assert all(call["name"] == "write"
                           and call["args"].get("path") == TYPED_TEST for call in attempts), attempts
                trailing = child[-1]["results"]
                assert len(trailing) >= 2, trailing
                assert "permission.rejected" in trailing[0], trailing
                assert "permission.rejected" not in trailing[1], trailing
                assert TYPED_BLOCK.search(trailing[1]), trailing
                assert sum("permission.rejected" in value for value in trailing) == 1, trailing
                assert [call["name"] for call in unique_calls(parent_records)] == ["subagent"]
            elif case == "stale":
                verify_changes(before, after, {TYPED_DEV: b"after\n"})
                assert (project / TYPED_TEST).read_text() == "original\n"
                assert texts and texts[-1] == TYPED_BLOCKED, (case, texts)
                subagents = assert_blocked(
                    records, calls, [TYPED_DEV, TYPED_TEST], ["stack-tester", "stack-developer"],
                    completed=1,
                )
                assert len(subagents) == 3, subagents
                assert subagents[0]["state"]["status"] == "completed", subagents[0]
                assert all(call["state"]["status"] != "completed" for call in subagents[1:])
                assert {record["role"] for record in records} == {
                    "stack-auto", "stack-developer",
                }, records
                developer = [record for record in records if record["role"] == "stack-developer"]
                assert [(call["name"], call["args"].get("path"))
                        for call in unique_calls(developer)] == [("write", TYPED_DEV)]
                assert all(call["name"] == "subagent" for call in unique_calls(parent_records))
            elif case == "duplicate-success":
                verify_changes(before, after, {TYPED_DEV: b"formatted\n"})
                assert (project / TYPED_TEST).read_text() == "original\n"
                assert texts and texts[-1] == TYPED_DONE, (case, texts)
                subagents = assert_blocked(
                    records, calls, [TYPED_DEV], ["stack-developer"],
                    completed=3, maximum=5,
                )
                assert len(subagents) == 5, subagents
                assert subagents[0]["state"]["status"] == "completed", subagents[0]
                assert all(call["state"]["status"] != "completed" for call in subagents[1:3])
                assert all(call["state"]["status"] == "completed" for call in subagents[3:])
                assert {record["role"] for record in records} == {
                    "stack-auto", "stack-developer",
                }, records
                developer = [record for record in records if record["role"] == "stack-developer"]
                assert [(call["name"], call["args"].get("path"), call["args"].get("content"))
                        for call in unique_calls(developer)] == [
                    ("write", TYPED_DEV, "after\n"),
                    ("write", TYPED_DEV, "fixed\n"),
                    ("write", TYPED_DEV, "formatted\n"),
                ]
                blocking = "\n".join(value for record in parent_records for value in record["results"])
                assert "already made a successful edit" in blocking, blocking
                assert "Repeated denied typed dispatch blocked" in blocking, blocking
                backgrounds = {}
                for record in parent_records:
                    for background in record["backgrounds"]:
                        if background["state"] == "completed":
                            backgrounds[background["session"]] = background["body"]
                assert len(backgrounds) == 3, backgrounds
                assert all(TYPED_CHILD_OK in body for body in backgrounds.values()), backgrounds
                assert all("permission.rejected" not in value
                           for record in records for value in record["results"]), records
                assert parent_records and all(
                    {"edit", "write", "shell"}.isdisjoint(record["tools"])
                    and "subagent" in record["tools"] for record in parent_records
                ), parent_records
                assert all(call["name"] == "subagent" for call in unique_calls(parent_records))
    print("Typed assignments validated eligible routing, completed-turn tool hiding with review"
          " and approved checks retained, ineligible"
          " and missing roles, stale grants, duplicate successful edits and runtime denials.")


def trace_event(kind, *, child=False, timestamp=1000, part=None):
    session = TRACE_CHILD if child else TRACE_PARENT
    return {
        "type": kind,
        "timestamp": timestamp,
        "sessionID": session,
        "part": {
            "id": "prt_decision_trace", "sessionID": session,
            "messageID": "msg_decision_trace", **(part or {}),
        },
    }


def trace_text(text, *, child=False, timestamp=1000, **extra):
    return trace_event("text", child=child, timestamp=timestamp, part={
        "type": "text", "text": text, "time": {"start": 1000, "end": 1000}, **extra,
    })


def trace_tool(state, *, tool="subagent", child=False, timestamp=1100, call_id="call_decision_trace"):
    return trace_event("tool_use", child=child, timestamp=timestamp, part={
        "type": "tool", "callID": call_id, "tool": tool, "state": state,
    })


def trace_state(status="completed", *, input=None, error=None, output="child output"):
    state = {
        "status": status,
        "input": {"agent": "stack-developer", "description": "Trace exercise", "prompt": "Trace prompt"},
        "time": {"start": 1100, "end": 1100},
    }
    if input is not None:
        state["input"] = input
    if error is not None:
        state["error"] = error
    if status == "completed" and output is not None:
        state["output"] = output
    return state


def run_decision_trace(payload):
    if not isinstance(payload, str):
        payload = "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in payload)
    run = subprocess.run(
        [sys.executable, str(DECISION_TRACE)], input=payload, capture_output=True, text=True, timeout=30,
    )
    assert run.returncode == 0, run.stderr
    assert run.stderr == "", run.stderr
    assert len(run.stdout.splitlines()) == 1, run.stdout
    result = json.loads(run.stdout)
    assert run.stdout == json.dumps(result, separators=(",", ":")) + "\n", run.stdout
    assert set(result) == {"parent_decision", "native_subagent_activity"}
    parent = result["parent_decision"]
    assert set(parent) == {"evidence", "approach", "reason", "candidate_count"}
    assert parent["evidence"] in ("valid", "missing", "malformed", "conflicting")
    assert parent["approach"] in ("direct", "delegate", "split", "unknown")
    assert parent["reason"] in ("single", "independent", "dependency", "conflict", "unavailable", "other", "unknown")
    assert parent["candidate_count"] is None or (
        isinstance(parent["candidate_count"], int) and parent["candidate_count"] >= 0
    )
    activity = result["native_subagent_activity"]
    assert set(activity) == {"calls", "first_dispatch_latency_ms"}
    for call in activity["calls"]:
        assert set(call) == {"continuation", "outcome"}
        assert call["continuation"] in ("fresh", "resumed", "unknown")
        assert call["outcome"] in ("denied", "completed_dispatch", "failed", "pending", "unknown")
    latency = activity["first_dispatch_latency_ms"]
    assert latency is None or (isinstance(latency, int) and latency >= 0)
    return result, run.stdout


def trace_step(timestamp=1000):
    return trace_event("step_start", timestamp=timestamp, part={"type": "step-start"})


def exercise_repeated_denial(gateway, *, adaptive=False, implicit=False):
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "development-requests"
    log.write_text("")
    (log.parent / "assignment").write_text(
        json.dumps({"role": "stack-developer", "expected_model": "fixture-light"})
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("home", "config/opencode", "project", "data", "state", "cache"):
            (root / name).mkdir(parents=True)
        project = root / "project"
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        (project / "tests").mkdir()
        forbidden = project / "tests/check.py"
        forbidden.write_text("original\n")
        assignment = dict(
            developer_files=["existing.txt"], test_files=["tests/check.py"], checks=[],
        )
        install(project, assignment, "install", adaptive=adaptive)
        subprocess.run(
            ["git", "-C", str(project), "add", "tests/check.py", ".opencode/opencode.json"], check=True,
        )
        subprocess.run(
            [
                "git", "-C", str(project), "-c", "user.name=Fixture",
                "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                "-c", "core.hooksPath=/dev/null", "commit", "-qm", "fixture",
            ],
            check=True,
        )
        config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
        config["plugins"] = [{
            "package": str(Path(__file__).resolve().parent / "plugins/local-routing"),
            "options": {"routingSignals": True},
        }]
        config["permissions"] = [
            {"action": action, "resource": "*", "effect": "allow"} for action in ("write", "edit", "shell")
        ]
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
            [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
             "--title", "repeated denial",
             REPEATED_DENIAL + ("\nFix the calculator and add regression coverage." if implicit else ("\nexisting.txt tests/check.py" if adaptive else ""))],
            cwd=project, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        )
        assert result.returncode == 0, (result.stderr, result.stdout)
        assert snapshot(project) == before, "Tester-only file changed after repeated forbidden edits"
        assert forbidden.read_text() == "original\n"
        events = [json.loads(line) for line in result.stdout.splitlines()]
        calls = [event["part"] for event in events if event["type"] == "tool_use"]
        parent_calls = [call for call in calls if call["tool"] == "subagent"]
        assert len(parent_calls) == 1, calls
        assert parent_calls[0]["state"]["input"]["agent"] == "stack-developer", parent_calls
        records = [json.loads(line) for line in log.read_text().splitlines()]
        children = [r for r in records if r["instruction_role"] == "stack-developer"]
        assert children, records
        results = children[-1]["results"]
        assert len(results) == 2, results
        assert "permission.rejected" in results[0], results
        assert "Repeated denied write blocked" in results[1], results
        assert "permission.rejected" not in results[1], results
        texts = [event["part"]["text"] for event in events if event["type"] == "text"]
        assert texts and texts[-1] == SUCCESS, texts
        parent_records = [r for r in records if "subagent" in r["tools"]]
        expected_parent = "stack-auto" if adaptive else "stack-orchestrator"
        config_text = (project / ".opencode/opencode.json").read_text()
        assert json.loads(config_text)["default_agent"] == expected_parent, config_text
        # An ordinary launch with no --agent selects the installed project default;
        # the provider derives instruction_role from the parent system prompt.
        assert parent_records and all(r["instruction_role"] == expected_parent
                                      for r in parent_records), parent_records
        assert all({"edit", "write", "shell"}.isdisjoint(r["tools"]) and "subagent" in r["tools"]
                   for r in parent_records), parent_records
    print("Repeated forbidden write left the tester-only file unchanged after one denied write.")


def exercise_default_auto(gateway):
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "development-requests"
    (log.parent / "assignment").write_text(json.dumps({"role": "default-auto"}))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("home", "config/opencode", "project", "data", "state", "cache"):
            (root / name).mkdir(parents=True)
        project = root / "project"
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        (project / "existing.txt").write_text("before\n")
        config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
        path = root / "config/opencode/opencode.json"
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
        plugin = str(Path(__file__).resolve().parent / "plugins/local-routing")
        cases = (
            (
                "Fix add and add a regression", {"routingSignals": True}, [],
                "build-auto", "subagent", {"edit", "write", "shell", "execute"}, None,
            ),
            (
                "Fix add", {"routingSignals": True}, [],
                "build-auto", "edit", set(), None,
            ),
            (
                PRODUCER_CONSUMER_PROMPT, {"routingSignals": True}, [],
                "build-auto", "subagent", {"edit", "write", "shell", "execute"}, None,
            ),
            (
                "Update east.json, west.json, and total.json to 0.", {"routingSignals": True}, [],
                "build-auto", "edit", set(), None,
            ),
            (
                "Fix add and add a regression", {"routingSignals": True, "adaptiveDelivery": False}, [],
                None, "edit", set(), None,
            ),
            (
                "Fix add and add a regression", {"routingSignals": True}, ["--agent", "plan"],
                None, "edit", set(), None,  # native plan exposes edit for plan-only paths
            ),
            (
                "Fix add and add a regression", {"routingSignals": True}, ["--agent", "build"],
                None, "edit", set(), ("differ", "mismatch", "not equal", "not identical"),
            ),
            (
                "Fix add and add a regression", {"routingSignals": True}, [],
                None, "edit", {"subagent"}, ("subagent",),
            ),
            (
                "Fix add and add a regression", {"routingSignals": True}, [],
                None, "subagent", {"edit"}, ("edit",),
            ),
        )
        for (title, options, agent_args, expected_role, expected_tool,
             excluded_tools, expected_reason) in cases:
            log.write_text("")
            case_config = dict(config)
            case_config["plugins"] = [{"package": plugin, "options": options}]
            denied_tools = (
                [action for action in ("subagent", "edit") if action in excluded_tools]
                if expected_role is None else []
            )
            if denied_tools:
                case_config["permissions"] = [
                    {"action": action, "resource": "*", "effect": "deny"}
                    for action in denied_tools
                ]
            if agent_args == ["--agent", "build"]:
                case_config["agents"] = {
                    "build": {"permissions": [
                        {"action": "edit", "resource": "private.txt", "effect": "deny"}
                    ]}
                }
            path.write_text(json.dumps(case_config))
            result = subprocess.run(
                [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
                 "--title", title, *agent_args, title],
                cwd=project, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
            )
            assert result.returncode == 0, (title, options, result.stderr, result.stdout)
            records = [json.loads(line) for line in log.read_text().splitlines()]
            assert records, (title, options)
            if expected_role is None:
                assert all(r["instruction_role"] is None for r in records), records
            else:
                assert all(r["instruction_role"] == expected_role for r in records), records
            if expected_tool is not None:
                assert all(expected_tool in r["tools"] for r in records), records
            assert all(excluded_tools.isdisjoint(r["tools"]) for r in records), records
            if title == PRODUCER_CONSUMER_PROMPT:
                assert all("read" in r["tools"] for r in records), records
                assert all(
                    any("producer/consumer" in line for line in r["delegation_notices"])
                    for r in records
                ), records
            if expected_reason is not None:
                notices = [line.lower() for record in records
                           for line in record["delegation_notices"]]
                assert any(
                    any(term in notice for term in expected_reason) for notice in notices
                ), (title, expected_reason, notices, records)
            events = [json.loads(line) for line in result.stdout.splitlines()]
            texts = [event["part"]["text"] for event in events if event["type"] == "text"]
            assert texts and texts[-1] == SUCCESS, (title, options, texts)
        assert snapshot(project) == before, "Default auto session changed the project"
        assert not (project / ".opencode").exists(), "Project config created without install()"
        (log.parent / "assignment").unlink(missing_ok=True)
    print("Default auto fixture exposed build-auto, edit, and subagent tools without a project config;")
    print("plan and permission-denied cases omitted Auto delivery with explicit availability reasons, and no fixture executed project edits.")


def exercise_ordinary_auto_edit(gateway):
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "development-requests"
    history = Path(gateway["OPENCODE_FIXTURE_DIR"]) / ORDINARY_AUTO_EVENTS
    log.write_text("")
    history.write_text("")
    (log.parent / "assignment").write_text(json.dumps({"role": ORDINARY_AUTO}))
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("home", "config/opencode", "project", "data", "state", "cache"):
                (root / name).mkdir(parents=True)
            project = root / "project"
            approved = project / "approved.txt"
            denied = project / "denied.txt"
            approved.write_text("value = 1\n")
            denied.write_text("value = 1\n")
            config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
            config["plugins"] = [{
                "package": str(Path(__file__).resolve().parent / "plugins/local-routing"),
                "options": {"routingSignals": True},
            }]
            permissions = [
                {"action": "edit", "resource": "approved.txt", "effect": "allow"},
                {"action": "edit", "resource": "denied.txt", "effect": "deny"},
            ]
            config["permissions"] = permissions
            path = root / "config/opencode/opencode.json"
            path.write_text(json.dumps(config))
            global_config = path.read_bytes()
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
            binary = os.environ["OPENCODE_TEST_BINARY"]

            def run_auto(prompt, *, title=None, continued=False):
                command = [binary, "run", "--standalone", "--format", "json"]
                if title is not None:
                    command += ["--title", title]
                if continued:
                    command.append("--continue")
                result = subprocess.run(
                    command + [prompt], cwd=project, env=env, capture_output=True, text=True,
                    timeout=60, stdin=subprocess.DEVNULL,
                )
                assert result.returncode == 0, (prompt, result.stderr, result.stdout)
                events = [json.loads(line) for line in result.stdout.splitlines()]
                texts = [event["part"] for event in events if event["type"] == "text"]
                calls = [event["part"] for event in events if event["type"] == "tool_use"]
                assert texts and texts[-1]["sessionID"], (prompt, texts)
                assert [call["tool"] for call in calls] == ["edit"], (prompt, calls)
                return texts[-1]

            first = run_auto(ORDINARY_AUTO_EDIT, title="Ordinary Auto one-file edit")
            assert first["text"] == ORDINARY_AUTO_EDITED, first
            verify_changes(before, snapshot(project), {"approved.txt": b"value = 2\n"})
            assert denied.read_text() == "value = 1\n"
            session = first["sessionID"]

            second = run_auto(ORDINARY_AUTO_DENY, continued=True)
            assert second["text"] == ORDINARY_AUTO_DENIED, second
            assert second["sessionID"] == session, (session, second)
            verify_changes(before, snapshot(project), {"approved.txt": b"value = 2\n"})
            assert denied.read_text() == "value = 1\n"

            third = run_auto(ORDINARY_AUTO_CONTINUE, continued=True)
            assert third["text"] == ORDINARY_AUTO_CONTINUED, third
            assert third["sessionID"] == session, (session, third)
            verify_changes(before, snapshot(project), {"approved.txt": b"value = 3\n"})
            assert approved.read_text() == "value = 3\n"
            assert denied.read_text() == "value = 1\n"
            assert not (project / ".opencode").exists(), "Ordinary Auto created a project role config"
            assert path.read_bytes() == global_config, "Ordinary Auto changed explicit settings"
            assert json.loads(global_config)["permissions"] == permissions

            records = [json.loads(line) for line in log.read_text().splitlines()]
            assert len(records) == 6, records
            assert all(record["instruction_role"] == "build-auto" for record in records), records
            assert all(not record["parent"] and record["child_role"] is None and not record["nested"]
                       for record in records), records
            assert all("edit" in record["tools"] for record in records), records
            assert "permission.rejected" in records[3]["results"][-1], records[3]
            assert "permission.rejected" not in records[5]["results"][-1], records[5]

            observed = [json.loads(line) for line in history.read_text().splitlines()]
            assert [event["stage"] for event in observed] == [
                "approved-edit-request",
                "approved-edit-complete",
                "denied-edit-request",
                "denied-edit-complete",
                "continued-edit-request",
                "continued-edit-complete",
            ], observed
            assert all(event["instruction_role"] == "build-auto" for event in observed), observed
            assert all(event["planner"] is False for event in observed), observed
            assert all(event["model"] in ("fixture-light", "fixture-deep") for event in observed), observed
            assert all("edit" in event["tools"] for event in observed), observed
            assert all(event["respects_existing_permissions"] for event in observed), observed
            assert observed[0]["path"] == "approved.txt", observed[0]
            assert observed[1]["result"] == "applied", observed[1]
            assert observed[2]["path"] == "denied.txt", observed[2]
            assert observed[3]["result"] == "permission.rejected", observed[3]
            assert observed[5]["result"] == "applied", observed[5]
        print("Ordinary Auto applied only the configured allowed edit, denied the configured denied path,")
        print("preserved explicit settings, and kept the same session usable with zero planner turns.")
    finally:
        (log.parent / "assignment").unlink(missing_ok=True)


def exercise_ordinary_auto_opt_out(gateway):
    log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "development-requests"
    history = Path(gateway["OPENCODE_FIXTURE_DIR"]) / ORDINARY_AUTO_EVENTS
    assignment_path = log.parent / "assignment"
    assignment_path.write_text(json.dumps({"role": ORDINARY_AUTO}))
    try:
        for alias, expected_model in (("auto", None), ("deep", "fixture-deep")):
            log.write_text("")
            history.write_text("")
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for name in ("home", "config/opencode", "project", "data", "state", "cache"):
                    (root / name).mkdir(parents=True)
                project = root / "project"
                subprocess.run(["git", "init", "-q", str(project)], check=True)
                approved = project / "approved.txt"
                denied = project / "denied.txt"
                approved.write_text("value = 1\n")
                denied.write_text("value = 1\n")
                install(project, dict(developer_files=["approved.txt"], test_files=[], checks=[]),
                        "install", adaptive=True)
                project_config = project / ".opencode/opencode.json"
                installed = project_config.read_bytes()
                installed_data = json.loads(installed)
                assert installed_data["default_agent"] == "stack-auto", installed_data
                assert set(installed_data["agents"]) == {
                    "stack-orchestrator", "stack-auto", "stack-developer", "stack-tester",
                    "stack-reviewer",
                }, installed_data["agents"]
                config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
                models = config["providers"]["local-gateway"]["models"]
                models["deep"] = {**models["auto"], "name": "Deep"}
                config["plugins"] = [{
                    "package": str(Path(__file__).resolve().parent / "plugins/local-routing"),
                    "options": {"routingSignals": True, "adaptiveDelivery": False},
                }]
                permissions = [
                    {"action": "edit", "resource": "approved.txt", "effect": "allow"},
                    {"action": "edit", "resource": "denied.txt", "effect": "deny"},
                ]
                config["permissions"] = permissions
                path = root / "config/opencode/opencode.json"
                path.write_text(json.dumps(config))
                global_config = path.read_bytes()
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
                    {f"XDG_{x.upper()}_HOME": str(root / x)
                     for x in ("config", "data", "state", "cache")}
                )
                before = snapshot(project)
                result = subprocess.run(
                    [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
                     "--title", "Ordinary Auto opt-out " + alias, "--agent", "build",
                     "--model", "local-gateway/" + alias, ORDINARY_AUTO_EDIT],
                    cwd=project, env=env, capture_output=True, text=True, timeout=60,
                    stdin=subprocess.DEVNULL,
                )
                assert result.returncode == 0, (alias, result.stderr, result.stdout)
                events = [json.loads(line) for line in result.stdout.splitlines()]
                texts = [event["part"] for event in events if event["type"] == "text"]
                calls = [event["part"] for event in events if event["type"] == "tool_use"]
                assert texts and texts[-1]["text"] == ORDINARY_AUTO_EDITED, (alias, texts)
                assert [call["tool"] for call in calls] == ["edit"], (alias, calls)
                verify_changes(before, snapshot(project), {"approved.txt": b"value = 2\n"})
                assert denied.read_text() == "value = 1\n"
                assert path.read_bytes() == global_config, "Opt-out changed explicit settings"
                assert project_config.read_bytes() == installed, "Opt-out changed installed roles"
                assert json.loads(global_config)["permissions"] == permissions
                assert not (project / ".opencode/development-source-offers.json").exists()
                records = [json.loads(line) for line in log.read_text().splitlines()]
                assert len(records) == 2, (alias, records)
                assert all(record["instruction_role"] is None for record in records), (alias, records)
                assert all(not record["parent"] and record["child_role"] is None and not record["nested"]
                           for record in records), (alias, records)
                assert all("edit" in record["tools"] for record in records), (alias, records)
                assert all(not any("auto delivery" in line.lower()
                                   for line in record["delegation_notices"])
                           for record in records), (alias, records)
                assert "permission.rejected" not in records[1]["results"][-1], (alias, records[1])
                observed = [json.loads(line) for line in history.read_text().splitlines()]
                assert [event["stage"] for event in observed] == [
                    "approved-edit-request", "approved-edit-complete",
                ], (alias, observed)
                assert all(event["instruction_role"] is None for event in observed), observed
                assert all(not event["respects_existing_permissions"] for event in observed), observed
                assert all(event["planner"] is False for event in observed), observed
                if expected_model is None:
                    assert all(event["model"] in ("fixture-light", "fixture-deep")
                               for event in observed), (alias, observed)
                else:
                    assert all(event["model"] == expected_model for event in observed), (
                        alias, observed)
                assert observed[1]["result"] == "applied", observed
        print("Opting out kept native Auto behavior, explicit model and agent choices, explicit edit")
        print("permissions, and installed project roles unchanged.")
    finally:
        assignment_path.unlink(missing_ok=True)


class ConsultErrorFixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(data)
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.server.body)))
        self.end_headers()
        self.wfile.write(self.server.body)


@contextmanager
def consult_error_fixture(status, error):
    body = json.dumps({"error": error}, separators=(",", ":")).encode()
    with ThreadingHTTPServer(("127.0.0.1", 0), ConsultErrorFixture) as server:
        server.status = status
        server.body = body
        server.requests = []
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def exercise_consult_fallback():
    import dispatch

    decision = json.dumps({"decision": "use first", "evidence": "approved dependency"})
    item = {
        "id": "a1", "objective": "choose an output format", "reads": ["src.py"],
        "writes": ["out.py"], "depends_on": [], "decisions": ["seed decision"],
        "evidence": ["seed evidence"], "prerequisites": [], "criteria": [],
        "expected_result": "delivered:chosen\n",
    }
    event = {"kind": "new_interaction", "question": "which format?", "evidence": "two formats"}
    cases = (
        (424, {"message": "recovery", "type": "account_recovery_required", "param": None, "code": "424"}, True),
        (424, {"type": "account_recovery_required", "message": "recovery", "code": "424"}, True),
        (401, {"type": "authentication_error", "message": "denied", "code": "401"}, False),
    )
    for status, error, fallback in cases:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("home", "config/opencode", "project", "data", "state", "cache"):
                (root / name).mkdir(parents=True)
            project = root / "project"
            (project / "src.py").write_text("before\n")
            with consult_error_fixture(status, error) as server:
                config = client_config(f"http://127.0.0.1:{server.server_port}/v1")
                path = root / "config/opencode/opencode.json"
                path.write_text(json.dumps(config))
                env = {
                    "HOME": str(root / "home"),
                    "PATH": os.environ["PATH"],
                    "OPENCODE_CONFIG": str(path),
                    "OPENCODE_TEST_BINARY": os.environ["OPENCODE_TEST_BINARY"],
                    "OPENCODE_GATEWAY_KEY": "isolated-consult-fixture-key",
                    "OPENCODE_DISABLE_FREE_MODELS": "1",
                    "OPENCODE_DISABLE_MODELS_FETCH": "true",
                    "OPENCODE_DISABLE_AUTOUPDATE": "true",
                    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                }
                env.update(
                    {f"XDG_{x.upper()}_HOME": str(root / x) for x in ("config", "data", "state", "cache")}
                )
                before = snapshot(project)

                def fake_consult(tier, consulted_event):
                    assert tier == "COMPLEX" and consulted_event == event
                    return decision

                with patch.dict(os.environ, env, clear=True), \
                        patch.object(dispatch.claude_sdk, "consult", side_effect=fake_consult) as consult:
                    if fallback:
                        result = dispatch._consult(project, item, event, "COMPLEX", "auto")
                    else:
                        try:
                            dispatch._consult(project, item, event, "COMPLEX", "auto")
                        except ValueError as exc:
                            assert not isinstance(exc, dispatch.AccountRecoveryRequired), exc
                        else:
                            raise AssertionError("401 denial unexpectedly fell back")
                assert server.requests, f"actual OpenCode did not reach the {status} fixture"
                if fallback:
                    assert result == decision, result
                    consult.assert_called_once_with("COMPLEX", event)
                else:
                    consult.assert_not_called()
                assert snapshot(project) == before, "consultation wrote to the project"
                assert not (project / "out.py").exists()
    print("Scoped Auto consultation used the Claude fallback once only for typed 424 before content; 401 stayed closed.")


def exercise_decision_trace():
    valid = {"evidence": "valid", "approach": "delegate", "reason": "single", "candidate_count": 1}
    missing = {"evidence": "missing", "approach": "unknown", "reason": "unknown", "candidate_count": None}
    unknown = {"approach": "unknown", "reason": "unknown", "candidate_count": None}
    empty = {"calls": [], "first_dispatch_latency_ms": None}
    completed = [{"continuation": "fresh", "outcome": "completed_dispatch"}]
    result, _ = run_decision_trace([
        trace_step(), trace_text(DECISION_MARKER, timestamp=1050), trace_tool(trace_state(), timestamp=1100),
    ])
    assert result["parent_decision"] == valid
    assert result["native_subagent_activity"] == {"calls": completed, "first_dispatch_latency_ms": 100}
    result, _ = run_decision_trace([
        trace_step(), trace_text(DECISION_MARKER, timestamp=1050),
        trace_text(DECISION_MARKER, timestamp=1060),
    ])
    assert result["parent_decision"] == valid, "Identical duplicate markers are not a conflict"
    for events in ([trace_step(), trace_text("Pending")], [trace_step()]):
        result, _ = run_decision_trace(events)
        assert result["parent_decision"] == missing
        assert result["native_subagent_activity"] == empty, "No calls do not imply availability or child outcomes"
    result, _ = run_decision_trace([trace_step(), trace_text(DECISION_MARKER)])
    assert result["parent_decision"] == valid and result["native_subagent_activity"] == empty
    for marker in (
        "DECISION delegate single 01", "DECISION delegate single -1", "DECISION delegate single +1",
        "DECISION delegate single 1 extra", "DECISION delegate single 1 ", "DECISION delegate",
        "DECISION maybe single 1", "DECISION direct unknown 1", "DECISION  delegate single 1", "DECISION",
    ):
        result, _ = run_decision_trace([trace_step(), trace_text(marker)])
        assert result["parent_decision"] == {"evidence": "malformed", **unknown}, marker
    result, _ = run_decision_trace([
        trace_step(), trace_text(DECISION_MARKER), trace_text("DECISION delegate single 01"),
    ])
    assert result["parent_decision"] == {"evidence": "malformed", **unknown}
    result, _ = run_decision_trace([
        trace_step(), trace_text("DECISION direct single 0"), trace_text("DECISION delegate independent 2"),
    ])
    assert result["parent_decision"] == {"evidence": "conflicting", **unknown}
    result, _ = run_decision_trace([
        trace_step(),
        trace_text(DECISION_MARKER, child=True, timestamp=1050),
        trace_text(DECISION_MARKER, role="user", timestamp=1055),
        trace_text(DECISION_MARKER, synthetic=True, timestamp=1060),
        trace_tool(trace_state(input={"agent": "stack-developer", "prompt": DECISION_MARKER}, output=DECISION_MARKER),
                   timestamp=1070),
    ])
    assert result["parent_decision"] == missing
    assert result["native_subagent_activity"] == {"calls": completed, "first_dispatch_latency_ms": 70}
    base_input = {"agent": "stack-developer", "description": "Trace exercise", "prompt": "Trace prompt"}
    result, _ = run_decision_trace([
        trace_step(),
        trace_tool(trace_state(input=base_input), timestamp=1100),
        trace_tool(trace_state(input={**base_input, "task_id": "task_123"}), timestamp=1200),
        trace_tool(trace_state(input={**base_input, "session_id": "ses_child"}), timestamp=1300),
        trace_tool(trace_state(input={**base_input, "task_id": ""}), timestamp=1400),
        trace_tool(trace_state(input={**base_input, "task_id": None}), timestamp=1500),
        trace_tool(trace_state(input={**base_input, "task_id": "task_123", "session_id": "ses_child"}),
                   timestamp=1600),
    ])
    assert result["native_subagent_activity"]["calls"] == [
        {"continuation": "fresh", "outcome": "completed_dispatch"},
        {"continuation": "resumed", "outcome": "completed_dispatch"},
        {"continuation": "resumed", "outcome": "completed_dispatch"},
        {"continuation": "unknown", "outcome": "completed_dispatch"},
        {"continuation": "unknown", "outcome": "completed_dispatch"},
        {"continuation": "unknown", "outcome": "completed_dispatch"},
    ]
    result, _ = run_decision_trace([
        trace_step(),
        trace_tool(trace_state("completed", output="child succeeded"), timestamp=1100),
        trace_tool(trace_state("error", error="permission.rejected"), timestamp=1110),
        trace_tool(trace_state("error", error={"name": "PermissionDeniedError", "code": "permission.rejected"}),
                   timestamp=1120),
        trace_tool(trace_state("error", error="boom"), timestamp=1130),
        trace_tool(trace_state("pending"), timestamp=1140),
        trace_tool(trace_state("running"), timestamp=1150),
        trace_tool({"status": "completed", "input": base_input, "error": "boom"}, timestamp=1160),
        trace_tool({"status": "mystery", "input": base_input}, timestamp=1170),
        trace_tool("not-a-state", timestamp=1180),
        trace_tool({"status": "error", "input": base_input}, timestamp=1190),
        trace_tool({"status": "completed"}, timestamp=1200),
    ])
    assert result["native_subagent_activity"] == {
        "calls": [
            {"continuation": "fresh", "outcome": "completed_dispatch"},
            {"continuation": "fresh", "outcome": "denied"},
            {"continuation": "fresh", "outcome": "denied"},
            {"continuation": "fresh", "outcome": "failed"},
            {"continuation": "fresh", "outcome": "pending"},
            {"continuation": "fresh", "outcome": "pending"},
            {"continuation": "fresh", "outcome": "unknown"},
            {"continuation": "fresh", "outcome": "unknown"},
            {"continuation": "unknown", "outcome": "unknown"},
            {"continuation": "fresh", "outcome": "failed"},
            {"continuation": "unknown", "outcome": "completed_dispatch"},
        ],
        "first_dispatch_latency_ms": 100,
    }
    for stamp in (None, "not-a-time", -1):
        result, _ = run_decision_trace([
            trace_event("step_start", timestamp=stamp, part={"type": "step-start"}),
            trace_text(DECISION_MARKER, timestamp=1050),
            trace_tool(trace_state(), timestamp=1100),
        ])
        assert result["parent_decision"] == valid
        assert result["native_subagent_activity"]["calls"] == completed
        assert result["native_subagent_activity"]["first_dispatch_latency_ms"] is None
    result, _ = run_decision_trace([
        trace_step(), trace_text(DECISION_MARKER, timestamp=1050),
        trace_tool(trace_state(), timestamp=None),
    ])
    assert result["parent_decision"] == valid
    assert result["native_subagent_activity"] == {"calls": completed, "first_dispatch_latency_ms": None}

    malformed = "SENTINEL_MALFORMED_JSON"
    for bad in (
        '{"type":"text","text":"' + malformed,
        json.dumps([malformed]),
        json.dumps(malformed),
    ):
        before = [
            trace_step(), trace_text(DECISION_MARKER, timestamp=1050),
            trace_tool(trace_state(), timestamp=1100),
        ]
        after = [trace_text(DECISION_MARKER, timestamp=1150), trace_tool(trace_state(), timestamp=1200)]
        payload = "".join(json.dumps(event) + "\n" for event in before) + bad + "\n"
        payload += "".join(json.dumps(event) + "\n" for event in after)
        result, raw = run_decision_trace(payload)
        assert result["parent_decision"] == {"evidence": "malformed", **unknown}
        assert result["native_subagent_activity"] == {
            "calls": [completed[0], completed[0]], "first_dispatch_latency_ms": None,
        }
        assert malformed not in raw and DECISION_MARKER not in raw

    result, _ = run_decision_trace("")
    assert result["parent_decision"] == missing
    assert result["native_subagent_activity"] == empty

    free_text = "SENTINEL_FREE_TEXT"
    session_id = "SENTINEL_SESSION_ID"
    part_id = "SENTINEL_PART_ID"
    message_id = "SENTINEL_MESSAGE_ID"
    call_id = "SENTINEL_CALL_ID"
    child_session = "SENTINEL_CHILD_SESSION"
    prompt = "SENTINEL_PROMPT"
    tool_input = "SENTINEL_INPUT"
    tool_output = "SENTINEL_OUTPUT"
    error_text = "SENTINEL_ERROR"

    def private(event, session):
        event["sessionID"] = session
        event["part"]["sessionID"] = session
        event["part"]["id"] = part_id
        event["part"]["messageID"] = message_id
        return event

    private_events = [
        private(trace_step(), session_id),
        private(trace_text(DECISION_MARKER + "\n" + free_text, timestamp=1050), session_id),
        private(trace_text(DECISION_MARKER + "\n" + free_text, child=True, timestamp=1060), child_session),
        private(trace_tool(trace_state(input={
            "agent": tool_input, "description": tool_input, "prompt": prompt, "task_id": tool_input,
        }, output=tool_output), timestamp=1100, call_id=call_id), session_id),
        private(trace_tool(trace_state("error", error=error_text, input={
            "agent": tool_input, "description": tool_input, "prompt": prompt,
        }), timestamp=1200, call_id=call_id), session_id),
    ]
    payload = "".join(json.dumps(event) + "\n" for event in private_events)
    payload += '{"type":"text","text":"' + malformed + "\n"
    result, raw = run_decision_trace(payload)
    assert result["parent_decision"] == {"evidence": "malformed", **unknown}
    assert result["native_subagent_activity"] == {
        "calls": [
            {"continuation": "resumed", "outcome": "completed_dispatch"},
            {"continuation": "fresh", "outcome": "failed"},
        ],
        "first_dispatch_latency_ms": None,
    }
    for sentinel in (
        free_text, session_id, part_id, message_id, call_id, child_session,
        prompt, tool_input, tool_output, error_text, malformed,
    ):
        assert sentinel not in raw, sentinel
    assert "SENTINEL" not in raw


class InterruptedDeliveryProvider(DevelopmentProvider):
    write_observed = Event()
    release = Event()
    requests = []

    def dispatch_reply(self, data, messages, users, systems, tools, calls):
        self.requests.append(tuple(call["function"]["name"] for call in calls))
        if any(f"Role: {DIRECT_AGENT}." in line for line in systems) and any(
                message["role"] == "tool" for message in messages):
            assert [call["function"]["name"] for call in calls] == ["write"], calls
            # OpenCode has executed the write and sent its result, but cannot
            # receive the worker's final reply before the process is killed.
            self.write_observed.set()
            self.release.wait(60)
            return
        return super().dispatch_reply(data, messages, users, systems, tools, calls)


class InterruptedVerificationProvider(DevelopmentProvider):
    verifier_read = Event()
    release = Event()
    requests = []

    def dispatch_reply(self, data, messages, users, systems, tools, calls):
        self.requests.append(tuple(call["function"]["name"] for call in calls))
        if (any("Role: stack-verifier." in line for line in systems)
                and any(message["role"] == "tool" for message in messages)
                and not self.verifier_read.is_set()):
            self.verifier_read.set()
            self.release.wait(60)
            return
        return super().dispatch_reply(data, messages, users, systems, tools, calls)


class InterruptedConsultationProvider(DevelopmentProvider):
    waiting = Event()
    release = Event()
    requests = []

    def dispatch_reply(self, data, messages, users, systems, tools, calls):
        consultation = '"blocker":' in users[-1]
        self.requests.append("consult" if consultation else
                             "worker" if any(f"Role: {DIRECT_AGENT}." in line for line in systems)
                             else "planner")
        if consultation:
            assert not tools & {"write", "edit", "shell", "subagent"}, tools
            if not self.waiting.is_set():
                self.waiting.set()
                self.release.wait(60)
                return
        return super().dispatch_reply(data, messages, users, systems, tools, calls)


def interrupt_delivery(command, env, observed, release):
    deadline = monotonic() + 45
    with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True) as process:
        try:
            while not observed.wait(0.1):
                if process.poll() is not None or monotonic() >= deadline:
                    break
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            release.set()
            stdout, stderr = process.communicate(timeout=10)
    assert observed.is_set(), ("No native tool result before interruption", stdout, stderr)
    assert process.returncode == -signal.SIGKILL, (stdout, stderr)
    assert "operator verdict" not in stdout and "accepted:" not in stdout, (stdout, stderr)
    return stdout


def exercise_dispatch(gateway, *, reject=False, deny_review=False, reopen=False, progression=False,
                      routine=False, parallel=False, interrupted=False, interrupted_verification=False,
                      interrupted_consultation=False):
    interrupting = interrupted or interrupted_verification or interrupted_consultation
    entries = [
        {"id": "a1", "objective": "first", "decisions": [], "evidence": [], "criteria": [],
         "reads": [], "writes": ["one.txt"], "depends_on": [], "prerequisites": [],
         "expected_result": "delivered:first\n"},
        {"id": "a2", "objective": "second", "decisions": [], "evidence": [], "criteria": [],
         "reads": [], "writes": ["two.txt"], "depends_on": ["a1"], "prerequisites": [],
         "expected_result": "delivered:second\n"},
        {"id": "a3", "objective": "verify", "decisions": [], "evidence": [], "criteria": [],
         "reads": ["one.txt", "two.txt"], "writes": [], "depends_on": ["a1", "a2"],
         "prerequisites": [], "expected_result": "verified:verify\n"},
    ]
    if parallel:
        entries = [
            {"id": ident, "objective": objective, "decisions": [], "evidence": [], "criteria": [],
             "reads": reads, "writes": [f"{ident}.json"], "depends_on": depends,
             "prerequisites": [], "expected_result": f"{ident}.json has count {count}"}
            for ident, objective, reads, depends, count in (
                ("left", "increment the left count", ["left.json"], [], 2),
                ("right", "increment the right count", ["right.json"], [], 3),
                ("sum", "store the sum of the updated counts", ["left.json", "right.json"],
                 ["left", "right"], 5),
            )
        ]
    (Path(gateway["OPENCODE_FIXTURE_DIR"]) / "assignment").write_text(json.dumps({
        "dispatch": "plan", "expected_model": "fixture-light",
        "replan": interrupted_consultation or not (reject or parallel or interrupting or routine),
        "reopen": reopen, "progression": progression, "routine": routine,
        "deny_review": deny_review, "split_counts": parallel,
        "entries": entries,
    }))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        project.mkdir()
        for name in ("config/opencode", "data", "state", "cache", "home"):
            (root / name).mkdir(parents=True)
        config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
        (root / "config/opencode/opencode.json").write_text(json.dumps(config))
        env = {
            "HOME": str(root / "home"), "PATH": os.environ["PATH"],
            "OPENCODE_CONFIG": str(root / "config/opencode/opencode.json"),
            "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
            "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"),
            "XDG_STATE_HOME": str(root / "state"), "XDG_CACHE_HOME": str(root / "cache"),
        }
        if os.environ.get("OPENCODE_TEST_BINARY"):
            env["OPENCODE_TEST_BINARY"] = os.environ["OPENCODE_TEST_BINARY"]
        calls_log = None
        if parallel or interrupting:
            real = env.get("OPENCODE_TEST_BINARY") or shutil.which("opencode")
            if not real:
                raise AssertionError("native OpenCode binary is required for the dispatch fixture")
            real = str(Path(real).resolve())
            calls_log = root / "binary-calls.jsonl"
            wrapper = root / "opencode-wrapper"
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                f"with open({str(calls_log)!r}, 'a', encoding='utf-8') as record:\n"
                "    record.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                f"os.execv({real!r}, [{real!r}, *sys.argv[1:]])\n"
            )
            wrapper.chmod(0o755)
            env["OPENCODE_TEST_BINARY"] = str(wrapper)
        if deny_review:
            # Seed the trusted journal boundary; the native worker still produces the edit.
            db = root / "delivery.sqlite"
            assignment = "ca548b55-ea63-49ad-8a35-8b2cc755cebe"
            project = project.resolve()
            context = dict(owner="stack-delivery", authorized=True, root=project,
                           approved_paths=["one.txt"])
            journal = Journal(db)
            pending = journal.register_pending(assignment, "stack-delivery", project, ["one.txt"])
            token = journal.claim_once(assignment, **context)
        command = [sys.executable, str(DISPATCH), "write two files and verify",
                   "--project", str(project), "--approved", "one.txt", "two.txt"]
        if parallel:
            for path, count in (("left.json", 1), ("right.json", 2)):
                (project / path).write_text(json.dumps({"count": count}) + "\n")
            before = snapshot(project)
            command[2] = "Increment the counts in left.json and right.json, then store their sum in sum.json."
            command[-2:] = ["left.json", "right.json", "sum.json"]
        if interrupting:
            # SIGKILL bypasses dispatch's TemporaryDirectory cleanup.
            db = root / "delivery.sqlite"
            owner = pwd.getpwuid(os.geteuid()).pw_name
            command += ["--journal", str(db), "--owner", owner,
                        "--confirm-current-authorization"]
            scratch = root / "tmp"
            scratch.mkdir()
            env["TMPDIR"] = str(scratch)
            before = snapshot(project)
            if interrupted_consultation:
                provider = InterruptedConsultationProvider
                output = interrupt_delivery(command, env, provider.waiting, provider.release)
                check_consultation_retry(env, project, db, owner, output, before, provider, calls_log)
                return
            provider = InterruptedVerificationProvider if interrupted_verification else InterruptedDeliveryProvider
            observed = provider.verifier_read if interrupted_verification else provider.write_observed
            output = interrupt_delivery(command, env, observed, provider.release)
            match = re.search(r"journal assignment=([0-9a-f-]{36})", output)
            assert match, output
            assignment = match.group(1)
            requests = list(provider.requests)
            expected_requests = [(), (), ("write",)]
            if interrupted_verification:
                expected_requests += [(), ("read",)]
            assert requests == expected_requests, requests
            native_calls = calls_log.read_bytes()
            invocations = [json.loads(line) for line in native_calls.splitlines()]
            agents = [args[args.index("--agent") + 1] for args in invocations]
            expected_agents = [PLANNER, DIRECT_AGENT] + (["stack-verifier"] if interrupted_verification else [])
            assert agents == expected_agents, agents
            after = snapshot(project)
            verify_changes(before, after, {"one.txt": b"delivered:first\n"})
            assert db.exists()
            journal_before = db.read_bytes()
            recovery = [sys.executable, "-B", str(DISPATCH), "--recover", str(db),
                        "--assignment", assignment, "--owner", owner,
                        "--project", str(project), "--approved", "one.txt",
                        "--confirm-current-authorization"]
            resumed = subprocess.run(recovery, env=env, stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, timeout=10)
            assert (resumed.returncode, resumed.stdout) == (2, ""), resumed
            expected_pause = "fresh verification" if interrupted_verification else "reconcile"
            assert expected_pause in resumed.stderr, resumed.stderr
            assert snapshot(project) == after
            assert db.read_bytes() == journal_before
            assert calls_log.read_bytes() == native_calls
            assert provider.requests == requests, provider.requests
            retry = recovery + ["--retry-verification", "--criterion", entries[0]["expected_result"]]
            if interrupted_verification:
                retried = subprocess.run(retry, env=env, input="accepted\n", capture_output=True,
                                         text=True, timeout=45)
                assert retried.returncode == 0, (retried.stdout, retried.stderr)
                assert "recovery: verification accepted" in retried.stdout, retried.stdout
                assert retried.stdout.count("operator verdict") == 1, retried.stdout
                assert "read assigned delivery" in retried.stdout, retried.stdout
                native_after_retry = calls_log.read_bytes()
                invocations = [json.loads(line) for line in native_after_retry.splitlines()]
                agents = [args[args.index("--agent") + 1] for args in invocations]
                assert agents == expected_agents + ["stack-verifier"], agents
                assert provider.requests == requests + [(), ("read",)], provider.requests
                reused = subprocess.run(recovery, env=env, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, timeout=10)
                assert (reused.returncode, reused.stdout) == (0, "recovery: reuse recorded acceptance\n"), reused
            else:
                native_after_retry = native_calls
            duplicate = subprocess.run(retry, env=env, stdin=subprocess.DEVNULL,
                                       capture_output=True, text=True, timeout=10)
            assert (duplicate.returncode, duplicate.stdout) == (2, ""), duplicate
            assert calls_log.read_bytes() == native_after_retry
            assert snapshot(project) == after
            if interrupted_verification:
                counts = Journal(db, read_only=True).recovery_counts(assignment, owner=owner, authorized=True)
                assert (counts.recovered_assignments, counts.duplicate_attempts) == (1, 1), counts
                print("Interrupted native verification retried once without another edit or replayed approval.")
            else:
                assert db.read_bytes() == journal_before
                assert provider.requests == requests, provider.requests
                print("Interrupted native write paused for reconciliation without another provider request or edit.")
            return
        result = subprocess.run(
            command, env=env,
            input=("reject\naccepted\naccepted\n" if reject else "accepted\n" * 3),
            capture_output=True, text=True, timeout=90,
        )
        if parallel:
            assert result.returncode == 0, (result.stdout, result.stderr)
            verify_changes(before, snapshot(project), {
                f"{name}.json": (json.dumps({"count": count}) + "\n").encode()
                for name, count in (("left", 2), ("right", 3), ("sum", 5))
            })
            assert "accepted: left, right, sum" in result.stdout, result.stdout
            calls = [json.loads(line) for line in calls_log.read_text().splitlines()]
            preflight = ["session", "list", "--max-count", "1", "--standalone", "--format", "json"]
            assert calls[0][0] == "run" and PLANNER in calls[0]
            assert calls[1] == preflight and calls.count(preflight) == 1
            runs = calls[2:]
            assert all(call[0] == "run" and "--continue" not in call for call in runs), runs
            assert [call[call.index("--agent") + 1] for call in runs] == [
                DIRECT_AGENT, DIRECT_AGENT, "stack-verifier", "stack-verifier",
                DIRECT_AGENT, "stack-verifier",
            ], runs
            assert {json.loads(call[-1])["id"] for call in runs[:2]} == {"left", "right"}
            assert json.loads(runs[4][-1])["id"] == "sum"
            for ident in ("left", "right"):
                assert result.stdout.index(f"[{ident}] attempt=1 status=accepted") < result.stdout.index(
                    "[sum] result:")
            print("Two independent count workers overlapped; the sum ran after both were verified and accepted.")
            return result
        if reject or deny_review:
            if deny_review:
                assert "denied" in result.stderr and "operator verdict" not in result.stdout, (result.stdout, result.stderr)
            assert result.returncode != 0, (result.stdout, result.stderr)
            assert (project / "one.txt").read_text() == "delivered:first\n"
            assert not (project / "two.txt").exists()
            if deny_review:
                recovery = [sys.executable, str(DISPATCH), "--recover", str(db),
                            "--assignment", assignment, "--owner", "stack-delivery",
                            "--project", str(project), "--approved", "one.txt"]

                def assert_paused(reason):
                    before = snapshot(project)
                    journal_before = db.read_bytes()
                    resumed = subprocess.run(recovery, env=env, stdin=subprocess.DEVNULL,
                                             capture_output=True, text=True, timeout=10)
                    assert (resumed.returncode, resumed.stdout) == (2, ""), resumed
                    assert reason in resumed.stderr, resumed.stderr
                    assert snapshot(project) == before
                    assert db.read_bytes() == journal_before

                # Without current authorization attestation, recovery stays paused.
                before = snapshot(project)
                journal_before = db.read_bytes()
                unconfirmed = subprocess.run(recovery, env=env, stdin=subprocess.DEVNULL,
                                             capture_output=True, text=True, timeout=10)
                assert (unconfirmed.returncode, unconfirmed.stdout) == (2, ""), unconfirmed
                assert "paused" in unconfirmed.stderr, unconfirmed.stderr
                assert snapshot(project) == before
                assert db.read_bytes() == journal_before
                recovery = recovery + ["--confirm-current-authorization"]
                assert_paused("reconcile")
                revision = derive_delivery_binding(project, ["one.txt"]).revision_digest
                journal.record_completion(assignment, token, **context, resulting_revision=revision)
                assert_paused("fresh verification")
                # Replay a pre-edit candidate alongside evidence for the completed revision.
                binding = (assignment, context["owner"], pending.scope_digest)
                try:
                    Journal(db).record_acceptance(
                        assignment, token, **context,
                        candidate=Candidate(*binding, pending.base_revision, ("verify",)),
                        evidence=[CriterionEvidence("verify", *binding, revision, "passed")],
                        review=ReviewEvidence(*binding, revision, "operator", "approved"),
                    )
                except RecoveryConflict:
                    pass
                assert_paused("fresh verification")
                (project / "one.txt").write_text("changed after completion\n")
                assert_paused("reconcile")
            return result
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert (project / "one.txt").read_text() == "delivered:first\n"
        assert (project / "two.txt").read_text() == "delivered:second\n"
        assert "verified:verify" in result.stdout, result.stdout
        return result


def check_consultation_retry(env, project, db, owner, output, before, provider, calls_log):
    match = re.search(r"journal assignment=([0-9a-f-]{36})", output)
    assert match, output
    assignment = match.group(1)
    assert provider.requests == ["planner", "worker", "consult"], provider.requests
    assert snapshot(project) == before
    recovery = [sys.executable, "-B", str(DISPATCH), "--recover", str(db),
                "--assignment", assignment, "--owner", owner,
                "--project", str(project), "--approved", "one.txt"]

    def resume(*options):
        return subprocess.run(recovery + list(options), env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=45)

    confirm = "--confirm-current-authorization"
    retry = "--retry-consultation"
    journal_before = db.read_bytes()
    paused = resume(confirm)
    assert paused.returncode == 2 and "--retry-consultation" in paused.stderr, paused
    denied = resume(retry)
    assert (denied.returncode, denied.stdout) == (2, ""), denied
    assert db.read_bytes() == journal_before
    assert provider.requests == ["planner", "worker", "consult"], provider.requests
    resumed = resume(confirm, retry)
    assert resumed.returncode == 0 and "use first" in resumed.stdout, resumed
    assert "operator verdict" not in resumed.stdout and "accepted:" not in resumed.stdout, resumed
    duplicate = resume(confirm, retry)
    assert (duplicate.returncode, duplicate.stdout) == (2, ""), duplicate
    assert snapshot(project) == before
    assert provider.requests == ["planner", "worker", "consult", "consult"], provider.requests
    invocations = [json.loads(line) for line in calls_log.read_text().splitlines()]
    agents = [args[args.index("--agent") + 1] for args in invocations]
    assert agents == [PLANNER, DIRECT_AGENT, PLANNER, PLANNER], agents
    assert invocations[-1][-1] == invocations[-2][-1], "retry changed the consultation request"
    journal = Journal(db, read_only=True)
    auth = dict(owner=owner, authorized=True)
    counts = journal.recovery_counts(assignment, **auth)
    assert (counts.recovered_assignments, counts.duplicate_attempts) == (1, 1), counts
    assert journal.read(assignment, **auth).state == "active"
    print("Interrupted native consultation retried once without re-running the worker or requesting approval.")


def exercise_interrupted_consultation():
    InterruptedConsultationProvider.waiting.clear()
    InterruptedConsultationProvider.release.clear()
    InterruptedConsultationProvider.requests.clear()
    with gateway_session(InterruptedConsultationProvider) as fixture:
        exercise_dispatch(fixture, interrupted_consultation=True)


def exercise_interrupted_delivery():
    InterruptedDeliveryProvider.write_observed.clear()
    InterruptedDeliveryProvider.release.clear()
    InterruptedDeliveryProvider.requests.clear()
    with gateway_session(InterruptedDeliveryProvider) as fixture:
        exercise_dispatch(fixture, interrupted=True)


def exercise_interrupted_verification():
    InterruptedVerificationProvider.verifier_read.clear()
    InterruptedVerificationProvider.release.clear()
    InterruptedVerificationProvider.requests.clear()
    with gateway_session(InterruptedVerificationProvider) as fixture:
        exercise_dispatch(fixture, interrupted_verification=True)


def exercise_dispatch_alias():
    with tempfile.TemporaryDirectory() as isolated:
        home = Path(isolated) / "home"
        for name in ("config/rex/gateway-private", "config/opencode", "data", "state", "cache"):
            (home / name).mkdir(parents=True)
        env = {
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_STATE_HOME": str(home / "state"),
            "XDG_CACHE_HOME": str(home / "cache"),
        }
        with patch.dict(os.environ, env, clear=True), \
                patch.object(Path, "home", return_value=home):
            import dispatch
            import personal_calibration
            with patch.object(personal_calibration, "ROOT", home / ".config/rex"):
                _exercise_local_dispatch_alias(dispatch)
                exercise_claude_dispatch_alias(dispatch, Path(isolated))


def _exercise_local_dispatch_alias(dispatch):
    assignment = {
        "id": "a1", "objective": "first", "decisions": [], "evidence": [], "criteria": [],
        "reads": [], "writes": ["one.txt"], "depends_on": [], "prerequisites": [],
        "expected_result": "delivered:first\n",
    }
    active = [assignment]
    calls = []
    observed = []

    def run(project, agent, prompt, config, timeout):
        calls.append(config["agents"][agent].get("model"))
        observed.append((agent, prompt, config))
        if agent == "stack-verifier":
            return json.dumps({"checks": [{"index": 0, "status": "passed", "observation": "fixture"}]})
        if agent == "plan-readonly":
            return json.dumps({"assignments": [active[0]]})
        return "done"

    def check_assignment(agent):
        prompt = next(prompt for name, prompt, _ in observed if name == agent)
        parsed = json.loads(prompt)
        assert list(parsed) == ["reads", "writes", "criteria", "decisions", "depends_on",
                                "evidence", "expected_result", "id", "objective", "prerequisites"]
        assert parsed == active[0]

    with tempfile.TemporaryDirectory() as tmp:
        with patch.object(dispatch, "_run", side_effect=run), patch.object(dispatch, "_gate", return_value="accepted"), \
                patch.object(dispatch, "_preflight"):
            for alias, expected in ((None, ["local-gateway/auto", None, "local-gateway/auto"]), ("other", ["local-gateway/other"] * 3)):
                calls.clear()
                observed.clear()
                argv = ["first", "--project", tmp, "--approved", "one.txt"] + (["--gateway-alias", alias] if alias else [])
                assert dispatch.main(argv) == 0 and calls == expected
                planner_prompt, planner_config = observed[0][1], observed[0][2]
                planner = json.loads(planner_prompt)
                assert list(planner) == ["role", "response_format", "approved_paths", "request"]
                assert planner["role"] == dispatch.PLANNER and planner["request"] == "first"
                assert planner["approved_paths"] == ["one.txt"]
                assert planner_config["agents"][dispatch.PLANNER]["permissions"] == [
                    {"action": "*", "resource": "*", "effect": "deny"},
                    {"action": "read", "resource": "one.txt", "effect": "allow"},
                ]
                check_assignment(dispatch.DELIVERY)
            active[0] = dict(assignment, id="a2", objective="review", reads=["one.txt"], writes=[])
            calls.clear()
            observed.clear()
            assert dispatch.main(["review", "--project", tmp, "--approved", "one.txt"]) == 0
            assert calls == ["local-gateway/auto", None, "local-gateway/auto"]
            check_assignment("stack-reviewer")
            active[0] = assignment
            calls.clear()
            assert dispatch.main(["first", "--project", tmp, "--approved", "one.txt", "--gateway-alias", "bad/alias"]) == 2 and calls == []


def exercise_claude_dispatch_alias(dispatch, root):
    assignment = {
        "id": "a1", "objective": "review approved file", "decisions": [], "evidence": [], "criteria": [],
        "reads": ["one.txt"], "writes": [], "depends_on": [], "prerequisites": [],
        "expected_result": "verified:review\n",
    }
    status = ["passed"]
    calls = []

    def request(model, system, prompt):
        if "Role: plan-readonly." in system:
            role = "planner"
            reply = json.dumps({"assignments": [assignment]})
        elif "Role: stack-reviewer." in system:
            role = "reviewer"
            reply = "reviewed approved file"
        elif "Role: stack-verifier." in system:
            role = "verifier"
            criteria = json.loads(prompt)["criteria"]
            reply = json.dumps({"checks": [
                {"index": int(index), "status": status[0], "observation": "fixture observation"}
                for index in criteria
            ]})
        else:
            raise AssertionError(f"unexpected Claude role system prompt: {system}")
        calls.append((role, model, system, prompt))
        return reply

    project = root / "project"
    project.mkdir()
    (project / "one.txt").write_text("approved content\n")
    before = snapshot(project)
    command = [
        "review approved file", "--project", str(project), "--approved", "one.txt",
        "--gateway-alias", "claude-sonnet-5-5",
    ]
    with patch.object(dispatch, "_run",
                      side_effect=AssertionError("raw OpenCode used for Claude route")) as raw, \
            patch.object(dispatch, "_gate", return_value="accepted") as gate, \
            patch.object(dispatch, "_preflight"), \
            patch.object(dispatch.claude_sdk, "request", side_effect=request) as claude:
        assert dispatch.main(command) == 0
        raw.assert_not_called()
        assert claude.call_count == 3 and gate.call_count == 1
        assert [call[0] for call in calls] == ["planner", "reviewer", "verifier"], calls
        assert all(call[1] == "claude-sonnet-5-5" for call in calls), calls
        planner = json.loads(calls[0][3])
        assert list(planner) == ["role", "response_format", "approved_paths", "request", "files"]
        assert planner["role"] == dispatch.PLANNER and planner["request"] == "review approved file"
        assert planner["approved_paths"] == ["one.txt"]
        assert planner["files"] == {"one.txt": "approved content\n"}
        reviewer = json.loads(calls[1][3])
        assert reviewer == {**assignment, "files": {"one.txt": "approved content\n"}}, reviewer
        verifier = json.loads(calls[2][3])
        assert verifier == {
            "paths": ["one.txt"], "criteria": {"0": "verified:review\n"},
            "files": {"one.txt": "approved content\n"},
        }, verifier
        item, reviewed = gate.call_args.args
        assert item["id"] == "a1" and "reviewed approved file" in reviewed
        assert "fixture observation" in reviewed
        assert snapshot(project) == before

        status[0] = "denied"
        calls.clear()
        raw.reset_mock()
        gate.reset_mock()
        claude.reset_mock()
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = dispatch.main(command)
        assert result != 0
        assert "denied" in stderr.getvalue() and "operator verdict" not in stdout.getvalue(), (
            stdout.getvalue(), stderr.getvalue())
        raw.assert_not_called()
        gate.assert_not_called()
        assert [call[0] for call in calls] == ["planner", "reviewer", "verifier"], calls
        assert all(call[1] == "claude-sonnet-5-5" for call in calls), calls
        assert snapshot(project) == before


if __name__ == "__main__":
    if sys.argv[1:] == ["--interrupted-recovery"]:
        exercise_interrupted_delivery()
        raise SystemExit(0)
    if sys.argv[1:] == ["--interrupted-verification"]:
        exercise_interrupted_verification()
        raise SystemExit(0)
    if sys.argv[1:] == ["--interrupted-consultation"]:
        exercise_interrupted_consultation()
        raise SystemExit(0)
    exercise_dispatch_alias()
    with gateway_session(DevelopmentProvider) as fixture:
        exercise_repeated_denial(fixture)
        exercise_repeated_denial(fixture, adaptive=True)
        exercise_repeated_denial(fixture, adaptive=True, implicit=True)
        exercise_typed_assignments(fixture)
        exercise_default_auto(fixture)
        exercise_ordinary_auto_edit(fixture)
        exercise_ordinary_auto_opt_out(fixture)
        exercise(fixture, "stack-developer", True)
        # Distinct proxies and random file contents prevent one worker from
        # satisfying the other worker's checks, even with identical file names.
        with gateway_session(DevelopmentProvider) as second, ThreadPoolExecutor(max_workers=2) as pool:
            workers = [
                pool.submit(exercise, fixture, "stack-developer"),
                pool.submit(exercise, second, "stack-developer"),
            ]
            for worker in workers:
                worker.result()
        assert len(DevelopmentProvider.active) == 2
        print("Two concurrent developer sessions produced only their own assigned changes.")
        with role_mcp() as mcp:
            for role in ("stack-reviewer", "stack-tester", "general", "workflow"):
                exercise(fixture, role, mcp=mcp)
        exercise(fixture, "stack-developer", direct=True)
        exercise(fixture, "directed")
        exercise_dispatch(fixture)
        exercise_dispatch(fixture, reject=True)
        exercise_dispatch(fixture, deny_review=True)
        exercise_dispatch(fixture, reopen=True)
        exercise_dispatch(fixture, progression=True)
        exercise_dispatch(fixture, routine=True)
        exercise_dispatch(fixture, parallel=True)
    exercise_consult_fallback()
    exercise_decision_trace()
    print("Decision trace filter sanitized parent choices, native calls and controls.")
    print("Native development delegation enforced scoped roles, denials and child failure reporting.")
