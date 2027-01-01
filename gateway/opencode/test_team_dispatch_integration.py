"""Collect independent evidence about native OpenCode team/delegation controls.

This probe uses a real installed OpenCode binary against isolated loopback
fixtures. It records what the effective profile, scripted provider requests,
tool schemas, and TUI actually expose. It does not change profiles, plugins,
permissions, or activation, and it does not claim unobserved team controls.
"""

import argparse
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

import team_dispatch  # noqa: E402
if __package__:
    from .verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from verified_versions import SUPPORTED_VERSIONS, canonical_version
from test_cli_ux import (
    KEY, Provider, gateway_session, terminal, user_text,
)
try:
    from mini_screen import COLUMNS, ROWS, MiniScreen
except ImportError:
    from .mini_screen import COLUMNS, ROWS, MiniScreen
from test_delegation_integration import (
    completed_results,
    generated_orchestrator_config,
    prepare_cli_session,
    run_cli,
)

SMALL_PARENT = "team-small-fix-" + secrets.token_hex(6)
SMALL_CHILD = "team-small-child-" + secrets.token_hex(6)
SMALL_EDIT = "team-small-value-" + secrets.token_hex(6)
SMALL_RESULT = "team-small-result-" + secrets.token_hex(6)
SMALL_FINAL = "team-small-final-" + secrets.token_hex(6)

BASELINE_PARENT = "team-baseline-investigate-" + secrets.token_hex(6)
BASELINE_CHILD = "team-baseline-child-" + secrets.token_hex(6)
BASELINE_RESULT = "team-baseline-result-" + secrets.token_hex(6)
BASELINE_FINAL = "team-baseline-final-" + secrets.token_hex(6)

PARALLEL_PARENT = "team-parallel-investigate-" + secrets.token_hex(6)
PARALLEL_OWNER_A = "team-owner-alpha-" + secrets.token_hex(6)
PARALLEL_OWNER_B = "team-owner-beta-" + secrets.token_hex(6)
PARALLEL_RESULT_A = "team-result-alpha-" + secrets.token_hex(6)
PARALLEL_RESULT_B = "team-result-beta-" + secrets.token_hex(6)
PARALLEL_FINAL = "team-parallel-final-" + secrets.token_hex(6)

FOLLOW_PARENT = "team-followup-parent-" + secrets.token_hex(6)
FOLLOW_CHILD = "team-followup-child-" + secrets.token_hex(6)
FOLLOW_FIRST_CONTENT = "team-followup-first-" + secrets.token_hex(6)
FOLLOW_RESULT_ONE = "team-followup-result-one-" + secrets.token_hex(6)
FOLLOW_UPDATE = "team-followup-update-" + secrets.token_hex(6)
FOLLOW_SECOND_CONTENT = "team-followup-second-" + secrets.token_hex(6)
FOLLOW_RESULT_TWO = "team-followup-result-two-" + secrets.token_hex(6)
FOLLOW_FINAL = "team-followup-final-" + secrets.token_hex(6)

WRITERS_PARENT = "team-parallel-writers-" + secrets.token_hex(6)
WRITER_A = "team-writer-alpha-" + secrets.token_hex(6)
WRITER_B = "team-writer-beta-" + secrets.token_hex(6)
WRITER_CONTENT_A = "team-writer-content-alpha-" + secrets.token_hex(6)
WRITER_CONTENT_B = "team-writer-content-beta-" + secrets.token_hex(6)
WRITER_RESULT_A = "team-writer-result-alpha-" + secrets.token_hex(6)
WRITER_RESULT_B = "team-writer-result-beta-" + secrets.token_hex(6)
WRITERS_FINAL = "team-writers-final-" + secrets.token_hex(6)

TUI_PROMPT = "probe-tui-effective-profile-" + secrets.token_hex(6)
TUI_CHILD = "probe-tui-read-child-" + secrets.token_hex(6)
TUI_SCOPE = "probe-tui-scope-" + secrets.token_hex(6)
TUI_RESULT = "probe-tui-result-" + secrets.token_hex(6)
TUI_REPLY = "probe-tui-reply-" + secrets.token_hex(6)
NAV_PARENT = "team-navigation-parent-" + secrets.token_hex(6)
NAV_CHILD = "team-navigation-child-" + secrets.token_hex(6)
NAV_RESULT = "team-navigation-result-" + secrets.token_hex(6)
NAV_FINAL = "team-navigation-final-" + secrets.token_hex(6)
NAV_FOLLOW = "team-navigation-followup-" + secrets.token_hex(6)
NAV_FOLLOW_RESULT = "team-navigation-followup-result-" + secrets.token_hex(6)
NAV_FOLLOW_FINAL = "team-navigation-followup-final-" + secrets.token_hex(6)
NAV_OWNER = "nav-owner-" + secrets.token_hex(4)
NAV_WORKTREE = "team-navigation-worktree-" + secrets.token_hex(6)

BOUNDED_PARENT = "Run the approved bounded team plan"
BOUNDED_FINAL = "Bounded team fixture reconciled"
BOUNDED_DIRECT_START = BOUNDED_PARENT + "."
BOUNDED_DIRECT_READY = "The bounded fixture team is active."
BOUNDED_DIRECT_COLLECT = "Collect the bounded team result"
BOUNDED_WORKER = "team-bounded-worker:"
BOUNDED_INPUT_LIMIT = 24000
BOUNDED_MARKERS = {
    "budgetee": "budgetee completed despite budget",
    "breach": "out-of-contract completion escaped the relay",
    "cancelme": "cancelme completed despite cancellation",
    "late": "late completed despite deadline",
    "survivor": "survivor completed",
    "writer-a": "writer-a completed",
    "writer-b": "writer-b completed",
}

SCRIPTED_INPUT_TOKENS = 100
SCRIPTED_OUTPUT_TOKENS = 10
RECORD_LOCK = threading.Lock()
TEAM_CONTROL_WORDS = (
    "team", "peer", "message", "inbox", "board", "owner", "budget",
    "cancel", "abort", "navigate", "session", "child", "worktree",
)


def calls_in(messages):
    result = []
    for message in messages:
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            arguments = function.get("arguments")
            try:
                parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
            except (TypeError, ValueError):
                parsed = arguments
            result.append({
                "id": call.get("id"),
                "name": function.get("name"),
                "args": parsed,
            })
    return result


def named_calls(messages, name):
    return [call for call in calls_in(messages) if call["name"] == name]


def tool_results(messages):
    return [str(message.get("content", "")) for message in messages
            if message.get("role") == "tool"]


def tool_call(name, arguments, call_id, index=0):
    return {
        "index": index,
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


class TeamDispatchProvider(Provider):
    """Scripted loopback provider that records roles, tools, owners and timings."""

    def record(self, model, *, scenario, role, owner, started, tools, tool_specs,
               messages, users, calls, system, session_id=None, directory=None, max_tokens=None):
        finished = time.monotonic()
        entry = {
            "scenario": scenario,
            "role": role,
            "owner": owner,
            "session_id": session_id,
            "directory": directory,
            "started_at": started,
            "finished_at": finished,
            "elapsed_ms": int(round((finished - started) * 1000)),
            "model": model,
            "max_tokens": max_tokens,
            "tools": sorted(tools),
            "tool_parameters": {
                name: sorted(((spec or {}).get("parameters") or {}).get("properties", {}))
                for name, spec in tool_specs.items()
            },
            "calls": calls,
            "tool_results": tool_results(messages),
            "system_has_orchestrator": (
                "Single concise conversational entry point" in system
                or "delegate implementation and tests to general" in system
            ),
            "scripted_usage": {
                "prompt_tokens": SCRIPTED_INPUT_TOKENS,
                "completion_tokens": SCRIPTED_OUTPUT_TOKENS,
                "total_tokens": SCRIPTED_INPUT_TOKENS + SCRIPTED_OUTPUT_TOKENS,
            },
            "users": users,
        }
        serialized = json.dumps(entry) + "\n"
        with RECORD_LOCK:
            for name in ("team-records.jsonl", "team-all-records.jsonl"):
                with (self.server.directory / name).open("a") as handle:
                    handle.write(serialized)

    def send_sse(self, model, *, content=None, tool_calls=None, finish=None, input_tokens=SCRIPTED_INPUT_TOKENS):
        delta = {"role": "assistant"}
        if content is not None:
            delta["content"] = content
        if tool_calls:
            delta["tool_calls"] = tool_calls
        if finish is None:
            finish = "tool_calls" if tool_calls else "stop"
        identity = "chatcmpl-team-" + secrets.token_hex(8)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunks = (
            {"id": identity, "object": "chat.completion.chunk", "model": model,
             "created": 1, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"id": identity, "object": "chat.completion.chunk", "model": model,
             "created": 1, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {"id": identity, "object": "chat.completion.chunk", "model": model,
             "created": 1, "choices": [],
             "usage": {"prompt_tokens": input_tokens,
                       "completion_tokens": SCRIPTED_OUTPUT_TOKENS,
                       "total_tokens": input_tokens + SCRIPTED_OUTPUT_TOKENS}},
        )
        for chunk in chunks:
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        if self.path != "/v1/chat/completions":
            return self.send_error(403)
        if self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        request_session = None
        for header in ("x-opencode-session-id", "x-session-id", "x-opencode-session"):
            value = self.headers.get(header)
            if value:
                request_session = value
                break
        request_directory = self.headers.get("x-opencode-directory")
        model = data.get("model")
        if model not in ("fixture-light", "fixture-deep", "gpt-6.2-sol"):
            return self.send_error(400)
        started = time.monotonic()
        messages = data.get("messages") or []
        tool_specs = {
            item["function"]["name"]: item["function"].get("parameters", {})
            for item in data.get("tools", [])
            if isinstance(item.get("function"), dict) and item["function"].get("name")
        }
        tools = set(tool_specs)
        users = [user_text(message.get("content", "")) for message in messages
                 if message.get("role") == "user"]
        system = "\n".join(user_text(message.get("content", "")) for message in messages
                           if message.get("role") == "system")
        calls = calls_in(messages)
        subagent_calls = named_calls(messages, "subagent")
        all_users = "\n".join(users)
        scenario = "background"
        role = "background"
        owner = None
        content = None
        tool_calls = None
        finish = "stop"

        if not tools:
            # Title/background generation never counts as a role request.
            return self.send_sse(model, content="Fixture title")

        if any(text.startswith(BOUNDED_PARENT) for text in users):
            scenario, role = "bounded_team", "lead"
            results = tool_results(messages)
            team_calls = [call["name"] for call in calls if call["name"].endswith("bounded_team")
                          or call["name"] == "cancel_bounded_team_child"]
            if not team_calls:
                if "start_bounded_team" not in tools:
                    return self.send_error(400, "Bounded launcher absent")
                tool_calls = [tool_call("start_bounded_team", {}, "call_bounded_start")]
            elif results and '"type":"error"' in results[-1]:
                content = results[-1]
            elif "cancel cancelme" in all_users and "cancel_bounded_team_child" not in team_calls:
                marker = self.server.directory / "bounded-cancel-worker-started"
                until = time.monotonic() + 5
                while not marker.exists() and time.monotonic() < until:
                    time.sleep(0.02)
                tool_calls = [tool_call("cancel_bounded_team_child", {"owner": "cancelme"}, "call_bounded_cancel")]
            elif BOUNDED_DIRECT_START in users and BOUNDED_DIRECT_COLLECT not in users:
                content = BOUNDED_DIRECT_READY
            elif "collect_bounded_team" not in team_calls:
                if results and '"status":"cancelled"' in results[-1]:
                    (self.server.directory / "bounded-cancel-confirmed").touch()
                tool_calls = [tool_call("collect_bounded_team", {}, "call_bounded_collect")]
            else:
                content = BOUNDED_FINAL
            finish = "tool_calls" if tool_calls else "stop"
        elif BOUNDED_WORKER in all_users:
            scenario, role = "bounded_team", "child"
            owner = re.search(BOUNDED_WORKER + r"([a-z-]+)", all_users)[1]
            assert owner in BOUNDED_MARKERS, owner
            target = "fixture.txt" if owner not in {"writer-a", "writer-b"} else owner + ".txt"
            first = not any(call["name"] in ("read", "write") for call in calls)
            if first:
                tool = "write" if owner.startswith("writer-") else "read"
                args = {"path": target}
                if tool == "write":
                    args["content"] = owner + " owned change"
                tool_calls = [tool_call(tool, args, "call_bounded_" + owner.replace("-", "_"))]
            else:
                content = BOUNDED_MARKERS[owner]
            finish = "tool_calls" if tool_calls else "stop"
            if owner == "cancelme":
                (self.server.directory / "bounded-cancel-worker-started").touch()
            if first and owner == "survivor":
                marker = self.server.directory / "bounded-cancel-confirmed"
                until = time.monotonic() + 10
                while not marker.exists() and time.monotonic() < until:
                    time.sleep(0.02)
                if not marker.exists():
                    return self.send_error(409, "Sibling cancellation was not confirmed")
            if first and owner in {"cancelme", "late"}:
                # Capture the admitted in-flight request, then let the bridge
                # hit the real stop while a completion remains pending.
                self.record(model, scenario=scenario, role=role, owner=owner,
                            started=started, tools=tools, tool_specs=tool_specs,
                            messages=messages, users=users, calls=calls, system=system,
                            max_tokens=data.get("max_tokens"))
                time.sleep(8)
                try:
                    return self.send_sse(model, content=content, tool_calls=tool_calls, finish=finish)
                except (BrokenPipeError, ConnectionResetError):
                    return
        elif TUI_PROMPT in all_users:
            scenario, role = "tui_effective_profile", "lead"
            if not {"read", "subagent"} <= tools:
                return self.send_error(403)
            results = completed_results(users)
            if not subagent_calls:
                tool_calls = [tool_call(
                    "subagent",
                    {
                        "agent": "explore",
                        "description": "Read scoped fixture",
                        "prompt": TUI_CHILD + "\nCriterion: inspect scope.txt read-only.",
                    },
                    "call_tui_delegate",
                )]
                finish = "tool_calls"
            elif results:
                if TUI_RESULT not in results[-1][1]:
                    return self.send_error(400)
                content = TUI_REPLY
            else:
                content = "Pending"
        elif TUI_CHILD in all_users:
            scenario, role = "tui_effective_profile", "child"
            owner = "explore"
            if not {"read"} <= tools or tools & {"edit", "write", "subagent"}:
                return self.send_error(403)
            reads = named_calls(messages, "read")
            if not reads:
                tool_calls = [tool_call(
                    "read",
                    {"path": "scope.txt"},
                    "call_tui_read",
                )]
                finish = "tool_calls"
            elif len(reads) == 1:
                if reads[0]["args"].get("path") != "scope.txt":
                    return self.send_error(400)
                content = TUI_RESULT
            else:
                return self.send_error(400)
        elif SMALL_PARENT in all_users:
            scenario, role = "small_fix", "lead"
            if not {"read", "edit", "write", "subagent"} <= tools:
                return self.send_error(403)
            results = completed_results(users)
            if not subagent_calls:
                tool_calls = [tool_call(
                    "subagent",
                    {
                        "agent": "general",
                        "description": "Fix fixture value",
                        "prompt": SMALL_CHILD + "\nCriterion: write " + SMALL_EDIT,
                    },
                    "call_small_delegate",
                )]
                finish = "tool_calls"
            elif results:
                if SMALL_RESULT not in results[-1][1]:
                    return self.send_error(400)
                content = SMALL_FINAL
            else:
                content = "Pending"
        elif SMALL_CHILD in all_users:
            scenario, role = "small_fix", "child"
            if not {"read", "write", "edit"} <= tools:
                return self.send_error(403)
            writes = named_calls(messages, "write")
            if not writes:
                tool_calls = [tool_call(
                    "write",
                    {"path": "fixture.txt", "content": SMALL_EDIT},
                    "call_small_write",
                )]
                finish = "tool_calls"
            elif (
                len(writes) == 1
                and writes[0]["args"] == {"path": "fixture.txt", "content": SMALL_EDIT}
            ):
                content = SMALL_RESULT
            else:
                return self.send_error(400)
        elif NAV_PARENT in all_users:
            scenario, role = "navigation", "lead"
            if not {"read", "edit", "write", "subagent"} <= tools:
                return self.send_error(403)
            results = completed_results(users)
            if not subagent_calls:
                tool_calls = [tool_call(
                    "subagent",
                    {
                        "agent": "general",
                        "description": "Owner " + NAV_OWNER,
                        "prompt": (
                            NAV_CHILD
                            + "\nOwner: " + NAV_OWNER
                            + "\nWorktree: " + NAV_WORKTREE
                            + "\nCriterion: return the fixture evidence."
                        ),
                    },
                    "call_nav_child",
                )]
                finish = "tool_calls"
            elif len(subagent_calls) == 1:
                if results:
                    if NAV_RESULT not in results[-1][1]:
                        return self.send_error(400)
                    content = (
                        NAV_FINAL + "\nParent owner: orchestrator"
                        + "\nParent worktree: " + NAV_WORKTREE
                        + "\nChild owner: " + NAV_OWNER
                    )
                else:
                    content = "Pending"
            elif len(subagent_calls) == 2:
                if len(results) < 2:
                    content = "Pending"
                elif (
                    subagent_calls[1]["args"].get("sessionID") == results[0][0]
                    and NAV_FOLLOW_RESULT in results[-1][1]
                ):
                    content = (
                        NAV_FOLLOW_FINAL + "\nParent owner: orchestrator"
                        + "\nParent worktree: " + NAV_WORKTREE
                    )
                else:
                    return self.send_error(400)
            else:
                return self.send_error(400)
        elif NAV_FOLLOW in all_users or NAV_CHILD in all_users:
            scenario, role = "navigation", "child"
            owner = NAV_OWNER
            if not {"read", "write", "edit"} <= tools:
                return self.send_error(403)
            if NAV_FOLLOW in all_users:
                if NAV_RESULT not in json.dumps(messages):
                    return self.send_error(400)
                content = NAV_FOLLOW_RESULT
            else:
                content = (
                    NAV_RESULT + "\nChild owner: " + NAV_OWNER
                    + "\nChild worktree: " + NAV_WORKTREE
                )
        elif FOLLOW_PARENT in all_users:
            scenario, role = "id_followup", "lead"
            if not {"read", "edit", "write", "subagent"} <= tools:
                return self.send_error(403)
            results = completed_results(users)
            if not subagent_calls:
                tool_calls = [tool_call(
                    "subagent",
                    {
                        "agent": "general",
                        "description": "Create follow-up fixture",
                        "prompt": (
                            FOLLOW_CHILD
                            + "\nCriterion: write "
                            + FOLLOW_FIRST_CONTENT
                            + " to followup.txt"
                        ),
                    },
                    "call_followup_first",
                )]
                finish = "tool_calls"
            elif len(subagent_calls) == 1:
                if not results:
                    content = "Pending"
                else:
                    tool_calls = [tool_call(
                        "subagent",
                        {
                            "sessionID": results[0][0],
                            "agent": "general",
                            "description": "Follow up on fixture",
                            "prompt": (
                                FOLLOW_UPDATE
                                + "\nCriterion: update followup.txt to "
                                + FOLLOW_SECOND_CONTENT
                            ),
                        },
                        "call_followup_second",
                    )]
                    finish = "tool_calls"
            elif len(subagent_calls) == 2:
                if len(results) < 2:
                    content = "Pending"
                else:
                    if (
                        {session_id for session_id, _ in results} != {results[0][0]}
                        or FOLLOW_RESULT_ONE not in results[0][1]
                        or FOLLOW_RESULT_TWO not in results[1][1]
                    ):
                        return self.send_error(400)
                    content = FOLLOW_FINAL
            else:
                return self.send_error(400)
        elif FOLLOW_UPDATE in all_users or FOLLOW_CHILD in all_users:
            scenario, role = "id_followup", "child"
            if not {"read", "write", "edit"} <= tools:
                return self.send_error(403)
            writes = named_calls(messages, "write")
            history = json.dumps(messages)
            if FOLLOW_UPDATE in all_users:
                if FOLLOW_CHILD not in history or FOLLOW_RESULT_ONE not in history:
                    return self.send_error(400)
                if len(writes) == 1:
                    tool_calls = [tool_call(
                        "write",
                        {"path": "followup.txt", "content": FOLLOW_SECOND_CONTENT},
                        "call_followup_write_two",
                    )]
                    finish = "tool_calls"
                elif (
                    len(writes) == 2
                    and writes[-1]["args"] == {
                        "path": "followup.txt",
                        "content": FOLLOW_SECOND_CONTENT,
                    }
                ):
                    content = FOLLOW_RESULT_TWO
                else:
                    return self.send_error(400)
            elif not writes:
                tool_calls = [tool_call(
                    "write",
                    {"path": "followup.txt", "content": FOLLOW_FIRST_CONTENT},
                    "call_followup_write_one",
                )]
                finish = "tool_calls"
            elif (
                len(writes) == 1
                and writes[0]["args"] == {
                    "path": "followup.txt",
                    "content": FOLLOW_FIRST_CONTENT,
                }
            ):
                content = FOLLOW_RESULT_ONE
            else:
                return self.send_error(400)
        elif BASELINE_PARENT in all_users:
            scenario, role = "baseline_investigation", "lead"
            if "subagent" not in tools:
                return self.send_error(403)
            results = completed_results(users)
            if not subagent_calls:
                tool_calls = [tool_call(
                    "subagent",
                    {
                        "agent": "explore",
                        "description": "Solo baseline investigation",
                        "prompt": BASELINE_CHILD + "\nCriterion: inspect both fixture areas read-only.",
                    },
                    "call_baseline_investigate",
                )]
                finish = "tool_calls"
            elif results:
                if BASELINE_RESULT not in results[-1][1]:
                    return self.send_error(400)
                content = BASELINE_FINAL
            else:
                content = "Pending"
        elif BASELINE_CHILD in all_users:
            scenario, role = "baseline_investigation", "child"
            if not {"read"} <= tools or tools & {"write", "edit"}:
                return self.send_error(403)
            time.sleep(0.05)
            content = BASELINE_RESULT
        elif PARALLEL_PARENT in all_users:
            scenario, role = "parallel_investigation", "lead"
            if "subagent" not in tools:
                return self.send_error(403)
            results = completed_results(users)
            if not subagent_calls:
                tool_calls = [
                    tool_call(
                        "subagent",
                        {
                            "agent": "explore",
                            "description": "Owner alpha fixture",
                            "prompt": PARALLEL_OWNER_A + "\nCriterion: inspect area alpha read-only.",
                        },
                        "call_parallel_alpha",
                        index=0,
                    ),
                    tool_call(
                        "subagent",
                        {
                            "agent": "explore",
                            "description": "Owner beta fixture",
                            "prompt": PARALLEL_OWNER_B + "\nCriterion: inspect area beta read-only.",
                        },
                        "call_parallel_beta",
                        index=1,
                    ),
                ]
                finish = "tool_calls"
            elif len(subagent_calls) != 2:
                return self.send_error(400)
            elif len(results) < 2:
                content = "Pending"
            else:
                bodies = [body for _, body in results]
                if (
                    len({session_id for session_id, _ in results}) != 2
                    or not any(PARALLEL_RESULT_A in body for body in bodies)
                    or not any(PARALLEL_RESULT_B in body for body in bodies)
                ):
                    return self.send_error(400)
                content = PARALLEL_FINAL + " " + PARALLEL_RESULT_A + " " + PARALLEL_RESULT_B
        elif PARALLEL_OWNER_A in all_users or PARALLEL_OWNER_B in all_users:
            scenario, role = "parallel_investigation", "child"
            owner = "alpha" if PARALLEL_OWNER_A in all_users else "beta"
            if not {"read"} <= tools or tools & {"write", "edit"}:
                return self.send_error(403)
            time.sleep(1.0)
            content = PARALLEL_RESULT_A if owner == "alpha" else PARALLEL_RESULT_B
        elif WRITERS_PARENT in all_users:
            scenario, role = "parallel_writers", "lead"
            if "subagent" not in tools:
                return self.send_error(403)
            results = completed_results(users)
            if not subagent_calls:
                tool_calls = [
                    tool_call(
                        "subagent",
                        {
                            "agent": "general",
                            "description": "Writer owner alpha",
                            "prompt": (
                                WRITER_A
                                + "\nCriterion: write "
                                + WRITER_CONTENT_A
                                + " to shared.txt"
                            ),
                        },
                        "call_writer_alpha",
                        index=0,
                    ),
                    tool_call(
                        "subagent",
                        {
                            "agent": "general",
                            "description": "Writer owner beta",
                            "prompt": (
                                WRITER_B
                                + "\nCriterion: write "
                                + WRITER_CONTENT_B
                                + " to shared.txt"
                            ),
                        },
                        "call_writer_beta",
                        index=1,
                    ),
                ]
                finish = "tool_calls"
            elif len(subagent_calls) != 2:
                return self.send_error(400)
            elif len(results) < 2:
                content = "Pending"
            else:
                bodies = [body for _, body in results]
                if (
                    len({session_id for session_id, _ in results}) != 2
                    or not any(WRITER_RESULT_A in body for body in bodies)
                    or not any(WRITER_RESULT_B in body for body in bodies)
                ):
                    return self.send_error(400)
                content = WRITERS_FINAL
        elif WRITER_A in all_users or WRITER_B in all_users:
            scenario, role = "parallel_writers", "child"
            owner = "alpha" if WRITER_A in all_users else "beta"
            expected = WRITER_CONTENT_A if owner == "alpha" else WRITER_CONTENT_B
            result = WRITER_RESULT_A if owner == "alpha" else WRITER_RESULT_B
            if not {"read", "write", "edit"} <= tools:
                return self.send_error(403)
            writes = named_calls(messages, "write")
            if not writes:
                tool_calls = [tool_call(
                    "write",
                    {"path": "shared.txt", "content": expected},
                    "call_writer_write_" + owner,
                )]
                finish = "tool_calls"
            elif (
                len(writes) == 1
                and writes[0]["args"] == {"path": "shared.txt", "content": expected}
            ):
                content = result
            else:
                return self.send_error(400)
        else:
            return self.send_error(400)

        self.record(
            model,
            scenario=scenario,
            role=role,
            owner=owner,
            started=started,
            tools=tools,
            tool_specs=tool_specs,
            messages=messages,
            users=users,
            calls=calls,
            system=system,
            session_id=request_session,
            directory=request_directory,
            max_tokens=data.get("max_tokens"),
        )
        return self.send_sse(
            model, content=content, tool_calls=tool_calls, finish=finish,
            input_tokens=BOUNDED_INPUT_LIMIT + 1 if owner == "breach" else SCRIPTED_INPUT_TOKENS,
        )


def default_binary():
    if os.environ.get("OPENCODE_TEST_BINARY"):
        return os.environ["OPENCODE_TEST_BINARY"]
    for path in (
        Path.home() / ".local/bin/opencode",
        Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode",
    ):
        if path.is_file():
            return str(path)
    return shutil.which("opencode")


def reset_records(gateway):
    path = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "team-records.jsonl"
    path.write_text("")


def read_records(gateway):
    path = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "team-records.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def scenario_records(gateway, scenario):
    return [record for record in read_records(gateway)
            if record.get("scenario") == scenario]


def tool_control_probe(gateway):
    path = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "team-all-records.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    all_tools = sorted({tool for record in records for tool in record["tools"]})
    parameters = {}
    for record in records:
        for name, keys in record["tool_parameters"].items():
            parameters.setdefault(name, set()).update(keys)
    subagent_parameters = sorted(parameters.get("subagent", []))
    lowered_subagent = {key.lower() for key in subagent_parameters}
    team_tools = sorted(
        tool for tool in all_tools
        if any(word in tool.lower() for word in TEAM_CONTROL_WORDS)
    )
    worktree_tools = sorted(tool for tool in all_tools if "worktree" in tool.lower())
    worktree_create_tools = sorted(
        tool for tool in worktree_tools
        if not any(word in tool.lower() for word in ("remove", "delete", "cleanup", "list"))
    )
    peer_tools = sorted(
        tool for tool in all_tools
        if any(word in tool.lower() for word in ("peer", "message", "inbox"))
    )
    board_tools = sorted(
        tool for tool in all_tools
        if any(word in tool.lower() for word in ("board", "shared", "team"))
    )
    cancel_tools = sorted(
        tool for tool in all_tools
        if any(word in tool.lower() for word in ("cancel", "abort", "interrupt"))
    )
    timeout_parameter = bool(lowered_subagent & {
        "timeout", "timeoutms", "ttl", "deadline", "maxseconds",
    })
    budget_parameter = bool(lowered_subagent & {
        "budget", "maxtokens", "tokenbudget", "costlimit", "maxcost",
    })
    cancellation_control = bool(
        cancel_tools
        or lowered_subagent & {"cancel", "abort", "interrupt"}
    )
    team_visibility_tools = sorted(
        tool for tool in team_tools
        if any(word in tool.lower() for word in ("team", "session", "child", "owner", "peer", "board"))
    )
    child_navigation_evidence = bool(
        team_visibility_tools
        or any("child" in tool.lower() or "session" in tool.lower() for tool in all_tools)
    )
    return {
        "all_tools": all_tools,
        "subagent_parameters": subagent_parameters,
        "team_tools": team_tools,
        "worktree_tools": worktree_tools,
        "worktree_create_tools": worktree_create_tools,
        "peer_messaging_tools": peer_tools,
        "shared_board_tools": board_tools,
        "cancellation_tools": cancel_tools,
        "timeout_or_deadline": timeout_parameter,
        "budget": budget_parameter,
        "cancellation": cancellation_control,
        "team_visibility": team_visibility_tools,
        "child_navigation": child_navigation_evidence,
    }


def session_ids_from_parent(records):
    ids = []
    for record in records:
        if record["role"] != "lead":
            continue
        for session_id, _ in completed_results(record["users"]):
            if session_id not in ids:
                ids.append(session_id)
    return ids


def final_calls(records, role):
    matching = [record for record in records if record["role"] == role]
    assert matching, f"Missing provider records for {role}"
    return matching[-1]["calls"]


def scripted_tokens(records):
    total = len(records) * (SCRIPTED_INPUT_TOKENS + SCRIPTED_OUTPUT_TOKENS)
    return {
        "total": total,
        "source": "scripted_fixture_usage",
        "note": "Not hosted token accounting; the fixture emits fixed usage values.",
    }


def exercise_profile_and_small_fix(gateway, summary):
    profile = json.loads((Path(gateway["OPENCODE_FIXTURE_DIR"]) / "opencode.json").read_text())
    shipped = json.loads((HERE / "opencode.json").read_text())
    assert profile.get("default_agent") == "orchestrator", profile.get("default_agent")
    assert profile["agents"]["orchestrator"].get("mode") == "primary"
    assert profile["agents"]["general"].get("model") == "local-gateway/auto"
    assert profile["agents"]["explore"].get("model") == "local-gateway/auto"
    assert shipped.get("default_agent") == "orchestrator"
    assert shipped["agents"]["general"].get("model") == "local-gateway/auto"
    assert shipped["agents"]["explore"].get("model") == "local-gateway/auto"
    config = generated_orchestrator_config(
        gateway, "team-small-routing", plugin_options={"boundedTeamPlan": bounded_fixture_plan()},
    )
    reset_records(gateway)
    checked = []

    def verify(project):
        target = project / "fixture.txt"
        assert target.is_file(), list(project.iterdir())
        assert target.read_text() == SMALL_EDIT
        checked.append(True)

    started = time.monotonic()
    result = run_cli(gateway, config, "Team dispatch small fixture fix", SMALL_PARENT, verify=verify)
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    assert checked == [True]
    events = [json.loads(line) for line in result.stdout.splitlines()]
    texts = [event["part"]["text"] for event in events if event["type"] == "text"]
    assert texts and texts[-1] == SMALL_FINAL, texts
    calls = [(event["part"]["tool"], event["part"]["state"]["status"])
             for event in events if event["type"] == "tool_use"]
    assert calls == [("subagent", "completed")], calls
    records = scenario_records(gateway, "small_fix")
    leads = [record for record in records if record["role"] == "lead"]
    children = [record for record in records if record["role"] == "child"]
    assert leads and children, records
    assert {"read", "edit", "write", "subagent"} <= set(leads[-1]["tools"])
    assert {"read", "write", "edit"} <= set(children[-1]["tools"])
    bounded_tools = {"start_bounded_team", "collect_bounded_team", "cancel_bounded_team_child"}
    assert all(not bounded_tools.intersection(record["tools"]) for record in records), records
    assert {call["name"] for call in final_calls(records, "lead")} == {"subagent"}
    assert {call["name"] for call in final_calls(records, "child")} == {"write"}
    ids = session_ids_from_parent(records)
    assert len(ids) == 1, ids
    summary["profile"] = {
        "default_agent": profile["default_agent"],
        "orchestrator_mode": profile["agents"]["orchestrator"]["mode"],
        "general_model": profile["agents"]["general"]["model"],
        "explore_model": profile["agents"]["explore"]["model"],
        "shipped_profile_matches_defaults": True,
    }
    summary["small_fix"] = {
        "completed": True,
        "elapsed_ms": elapsed_ms,
        "provider_requests": len(records),
        "child_sessions": len(ids),
        "child_session_ids": ids,
        "subagent_dispatches": len(named_calls_from_record(leads[-1], "subagent")),
        "team_tool_calls_observed": [],
        "scripted_tokens": scripted_tokens(records),
        "rework": 0,
    }


def named_calls_from_record(record, name):
    return [call for call in record["calls"] if call["name"] == name]


def exercise_baseline_investigation(gateway, summary):
    config = generated_orchestrator_config(gateway, "team-baseline-routing")
    reset_records(gateway)

    def verify(project):
        assert not list(project.iterdir()), list(project.iterdir())

    started = time.monotonic()
    result = run_cli(
        gateway, config, "Team baseline investigation", BASELINE_PARENT, verify=verify,
    )
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    texts = [event["part"]["text"] for event in events if event["type"] == "text"]
    assert texts and texts[-1] == BASELINE_FINAL, texts
    calls = [(event["part"]["tool"], event["part"]["state"]["status"])
             for event in events if event["type"] == "tool_use"]
    assert calls == [("subagent", "completed")], calls
    records = scenario_records(gateway, "baseline_investigation")
    leads = [record for record in records if record["role"] == "lead"]
    children = [record for record in records if record["role"] == "child"]
    assert leads and children, records
    assert {"write", "edit"}.isdisjoint(children[-1]["tools"]), children[-1]["tools"]
    ids = session_ids_from_parent(records)
    assert len(ids) == 1, ids
    summary["solo_investigation_baseline"] = {
        "completed": True,
        "elapsed_ms": elapsed_ms,
        "provider_requests": len(records),
        "child_sessions": len(ids),
        "subagent_dispatches": len(named_calls_from_record(leads[-1], "subagent")),
        "scripted_tokens": scripted_tokens(records),
        "rework": 0,
    }


def exercise_parallel_investigation(gateway, summary):
    config = generated_orchestrator_config(gateway, "team-parallel-routing")
    reset_records(gateway)

    def verify(project):
        assert not list(project.iterdir()), list(project.iterdir())

    started = time.monotonic()
    result = run_cli(
        gateway, config, "Team parallel investigation", PARALLEL_PARENT, verify=verify,
    )
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    texts = [event["part"]["text"] for event in events if event["type"] == "text"]
    assert texts, "Missing parent text events"
    assert (
        PARALLEL_FINAL in texts[-1]
        and PARALLEL_RESULT_A in texts[-1]
        and PARALLEL_RESULT_B in texts[-1]
    ), texts
    calls = [(event["part"]["tool"], event["part"]["state"]["status"])
             for event in events if event["type"] == "tool_use"]
    assert len(calls) == 2 and all(call == ("subagent", "completed") for call in calls), calls
    records = scenario_records(gateway, "parallel_investigation")
    leads = [record for record in records if record["role"] == "lead"]
    children = [record for record in records if record["role"] == "child"]
    assert leads and len({record["owner"] for record in children}) == 2, records
    assert all({"write", "edit"}.isdisjoint(record["tools"]) for record in children)
    child_owners = sorted(record["owner"] for record in children)
    assert child_owners == ["alpha", "beta"], child_owners
    ids = session_ids_from_parent(records)
    assert len(ids) == 2, ids
    parent_calls = named_calls_from_record(leads[-1], "subagent")
    descriptions = sorted(call["args"].get("description") for call in parent_calls)
    assert descriptions == ["Owner alpha fixture", "Owner beta fixture"], descriptions
    intervals = [(record["started_at"], record["finished_at"]) for record in children]
    overlapped = bool(
        len(intervals) == 2
        and max(start for start, _ in intervals) < min(end for _, end in intervals)
    )
    summary["parallel_investigation"] = {
        "completed": True,
        "elapsed_ms": elapsed_ms,
        "provider_requests": len(records),
        "child_sessions": len(ids),
        "child_session_ids": ids,
        "named_owners": descriptions,
        "overlapped_children": overlapped,
        "reconciled_result": True,
        "subagent_dispatches": len(parent_calls),
        "scripted_tokens": scripted_tokens(records),
        "rework": 0,
    }


def native_baseline_comparison(summary):
    """Compare the native parallel investigation with the solo baseline."""
    baseline = summary["solo_investigation_baseline"]
    parallel = summary["parallel_investigation"]

    def metrics(block):
        return {
            "elapsed_ms": block["elapsed_ms"],
            "tokens": block["scripted_tokens"]["total"],
            "rework": block["rework"],
            "child_count": block["child_sessions"],
        }

    comparison = team_dispatch.compare_to_solo_baseline(
        metrics(parallel), metrics(baseline),
    )
    comparison["solo_source"] = "solo_investigation_baseline"
    comparison["team_source"] = "parallel_investigation"
    comparison["accounting_source"] = "scripted_fixture_usage"
    return comparison


def exercise_id_followup(gateway, summary):
    config = generated_orchestrator_config(gateway, "team-followup-routing")
    reset_records(gateway)
    checked = []

    def verify(project):
        target = project / "followup.txt"
        assert target.is_file(), list(project.iterdir())
        assert target.read_text() == FOLLOW_SECOND_CONTENT
        checked.append(True)

    started = time.monotonic()
    result = run_cli(
        gateway, config, "Team ID follow-up", FOLLOW_PARENT, verify=verify,
    )
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    assert checked == [True]
    events = [json.loads(line) for line in result.stdout.splitlines()]
    texts = [event["part"]["text"] for event in events if event["type"] == "text"]
    assert texts and texts[-1] == FOLLOW_FINAL, texts
    calls = [(event["part"]["tool"], event["part"]["state"]["status"])
             for event in events if event["type"] == "tool_use"]
    assert calls == [("subagent", "completed")] * 2, calls
    records = scenario_records(gateway, "id_followup")
    leads = [record for record in records if record["role"] == "lead"]
    children = [record for record in records if record["role"] == "child"]
    assert leads and len(children) >= 2, records
    ids = session_ids_from_parent(records)
    assert len(ids) == 1, ids
    parent_calls = named_calls_from_record(leads[-1], "subagent")
    assert len(parent_calls) == 2, parent_calls
    assert parent_calls[1]["args"].get("sessionID") == ids[0], parent_calls
    followup_children = [
        record for record in children
        if FOLLOW_UPDATE in "\n".join(record["users"])
    ]
    assert followup_children, children
    last_child = followup_children[-1]
    writes = named_calls_from_record(last_child, "write")
    assert len(writes) == 2, writes
    assert writes[0]["args"] == {
        "path": "followup.txt", "content": FOLLOW_FIRST_CONTENT,
    }
    assert writes[-1]["args"] == {
        "path": "followup.txt", "content": FOLLOW_SECOND_CONTENT,
    }
    summary["id_followup"] = {
        "completed": True,
        "elapsed_ms": elapsed_ms,
        "provider_requests": len(records),
        "child_sessions": len(ids),
        "child_session_ids": ids,
        "follow_up_used_same_session_id": True,
        "subagent_dispatches": len(parent_calls),
        "scripted_tokens": scripted_tokens(records),
        "rework": 0,
    }


def exercise_parallel_writers(gateway, summary):
    config = generated_orchestrator_config(gateway, "team-writers-routing")
    reset_records(gateway)
    observed = []

    def verify(project):
        target = project / "shared.txt"
        assert target.is_file(), list(project.iterdir())
        content = target.read_text()
        assert content in (WRITER_CONTENT_A, WRITER_CONTENT_B), content
        observed.append(content)

    started = time.monotonic()
    result = run_cli(
        gateway, config, "Team parallel writers", WRITERS_PARENT, verify=verify,
    )
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
    assert observed
    events = [json.loads(line) for line in result.stdout.splitlines()]
    texts = [event["part"]["text"] for event in events if event["type"] == "text"]
    assert texts and texts[-1] == WRITERS_FINAL, texts
    calls = [(event["part"]["tool"], event["part"]["state"]["status"])
             for event in events if event["type"] == "tool_use"]
    assert len(calls) == 2 and all(call == ("subagent", "completed") for call in calls), calls
    records = scenario_records(gateway, "parallel_writers")
    leads = [record for record in records if record["role"] == "lead"]
    children = [record for record in records if record["role"] == "child"]
    assert leads and len({record["owner"] for record in children}) == 2, records
    ids = session_ids_from_parent(records)
    assert len(ids) == 2, ids
    writes = []
    for child in children:
        writes.extend(call["args"] for call in named_calls_from_record(child, "write")
                      if isinstance(call["args"], dict) and call["args"].get("path") == "shared.txt")
    assert len({json.dumps(args, sort_keys=True) for args in writes}) == 2, writes
    summary["parallel_writers"] = {
        "completed": True,
        "elapsed_ms": elapsed_ms,
        "provider_requests": len(records),
        "child_sessions": len(ids),
        "child_session_ids": ids,
        "shared_path_writes_observed": len(writes),
        "final_content": "alpha" if observed[-1] == WRITER_CONTENT_A else "beta",
        "separate_worktree_isolation_observed": False,
        "scripted_tokens": scripted_tokens(records),
        "rework": 0,
    }


class NavigationTerminal:
    """Small PTY harness that sends real keys and composites stable screen text."""

    CURSOR_QUERY = b"\x1b[6n"

    def __init__(self, command, root, env):
        self.raw = bytearray()
        self.screen = MiniScreen()
        self.cursor_scan = 0
        self.screen_offset = 0
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        self.proc = subprocess.Popen(
            command, cwd=root, env=env, stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        self.inputs = []

    def pump(self, timeout):
        if not select.select([self.master], [], [], max(0.0, timeout))[0]:
            return False
        try:
            chunk = os.read(self.master, 65536)
        except OSError as exc:
            if exc.errno == errno.EIO:
                return False
            raise
        if not chunk:
            return False
        self.raw.extend(chunk)
        while True:
            at = self.raw.find(self.CURSOR_QUERY, self.cursor_scan)
            if at < 0:
                self.cursor_scan = max(0, len(self.raw) - (len(self.CURSOR_QUERY) - 1))
                break
            end = at + len(self.CURSOR_QUERY)
            if self.screen_offset < end:
                self.screen.feed(bytes(self.raw[self.screen_offset:end]))
                self.screen_offset = end
            row = min(ROWS, self.screen.row + 1)
            column = min(COLUMNS, self.screen.column + 1)
            try:
                os.write(self.master, f"\x1b[{row};{column}R".encode())
            except OSError:
                pass
            self.cursor_scan = end
        if self.screen_offset < len(self.raw):
            self.screen.feed(bytes(self.raw[self.screen_offset:]))
            self.screen_offset = len(self.raw)
        return True

    def wait_for(self, predicate, timeout, settle=0.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            self.pump(min(0.15, max(0.0, remaining)))
            if self.screen.ready and predicate(self):
                if settle <= 0:
                    return True
                settle_deadline = time.monotonic() + settle
                while time.monotonic() < settle_deadline:
                    self.pump(min(0.1, max(0.0, settle_deadline - time.monotonic())))
                return bool(predicate(self))
            if self.proc.poll() is not None:
                break
        return bool(self.screen.ready and predicate(self))

    def contains(self, marker):
        return self.screen.contains(marker)

    def text(self):
        return "\n".join("".join(line).rstrip() for line in self.screen.lines)

    def send(self, payload, label):
        if isinstance(payload, str):
            payload = payload.encode()
        stamp = int(time.time() * 1000)
        while payload:
            written = os.write(self.master, payload)
            if not written:
                raise OSError("PTY did not accept input")
            payload = payload[written:]
        self.inputs.append({"label": label, "epoch_ms": stamp})

    def submit(self, text, label):
        self.send(text, label + ".text")
        if not self.wait_for(lambda self: self.contains(text), 10):
            raise AssertionError("Prompt text did not appear in the TUI: " + label)
        time.sleep(0.15)
        self.send("\r", label + ".enter")
        time.sleep(0.1)

    def chord(self, leader, key, label, wait=0.7):
        self.send(leader, label + ".leader")
        self.wait_for(lambda _: False, 0.25)
        self.send(key, label + ".key")
        self.wait_for(lambda _: False, wait)

    def terminate(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    self.proc.kill()
                self.proc.wait()
        try:
            os.close(self.master)
        except OSError:
            pass


def session_records_for(records, role):
    return [record for record in records if record.get("role") == role]


def exercise_navigation(gateway, summary):
    config = generated_orchestrator_config(gateway, "team-navigation-routing")
    reset_records(gateway)
    checked = []
    project = root = None

    with tempfile.TemporaryDirectory(prefix="opencode-team-navigation-") as tmp:
        root = Path(tmp)
        project, env = prepare_cli_session(gateway, config, root, env_key=False)
        env.update({
            "TERM": "xterm-256color",
            "LANG": "en_US.UTF-8",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
        })
        session = NavigationTerminal(
            [os.environ["OPENCODE_TEST_BINARY"], "--standalone", "--prompt", NAV_PARENT],
            project, env,
        )
        try:
            started = session.wait_for(lambda s: s.contains("Auto"), 35)
            assert started, "TUI did not show configured model name Auto"
            parent_ready = session.wait_for(
                lambda s: s.contains(NAV_FINAL) and s.contains(NAV_WORKTREE), 35,
                settle=0.8,
            )
            assert parent_ready, "Parent completion was not visible"
            parent_before = session.text()
            session.chord(b"\x18", b"\x1b[C", "session_child_cycle")
            child_ready = session.wait_for(
                lambda s: s.contains(NAV_RESULT) and not s.contains(NAV_FINAL),
                10, settle=0.8,
            )
            if not child_ready:
                for row, line in enumerate(session.screen.lines, 1):
                    col = "".join(line).find("General finished")
                    if col >= 0:
                        for suffix in ("M", "m"):
                            session.send(f"\x1b[<0;{col+3};{row}{suffix}", "child_row")
                        child_ready = session.wait_for(
                            lambda s: s.contains(NAV_RESULT) and not s.contains(NAV_FINAL), 5)
                        break
            child_state = {
                "session_id": "ses_navigation_child_pending",
                "text": session.text(),
                "source": "tui_child_view",
            }
            assert child_ready, (
                "TUI child navigation did not expose the child view; "
                "child=" + session.text()[-1600:]
            )
            if session.contains("Subagents") and session.contains("esc"):
                session.send(b"\x1b", "dismiss_child_view")
            else:
                session.chord(b"\x18", b"\x1b[A", "session_parent")
            parent_returned = session.wait_for(
                lambda s: s.contains(NAV_FINAL) and s.contains("orchestrator"), 10,
                settle=0.8,
            )
            if not parent_returned:
                session.send(b"\x1b", "dismiss_child_view")
                parent_returned = session.wait_for(
                    lambda s: s.contains(NAV_FINAL) and s.contains("orchestrator"), 5)
            parent_after = session.text()
            records = scenario_records(gateway, "navigation")
            parents = session_records_for(records, "lead")
            children = session_records_for(records, "child")
            assert parents and children, records
            parent_session_id = parents[-1].get("session_id")
            child_session_id = children[-1].get("session_id")
            # Provider headers are optional. Bind this isolated pair to the
            # exact rendered messages and the parent's completed task receipt.
            import sqlite3
            from contextlib import closing
            db, = root.rglob("opencode.db")
            assert db.resolve().is_relative_to(root.resolve())
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                def observed_id(marker):
                    ids = {sid for sid, data in conn.execute(
                        "SELECT session_id, data FROM session_part WHERE type='text'"
                    ) if marker in data}
                    assert len(ids) == 1, ("ambiguous navigation marker", len(ids))
                    return ids.pop()
                parent_id = observed_id(NAV_FINAL)
                child_id = observed_id(NAV_RESULT)
            assert parent_id != child_id
            assert parent_session_id in (None, parent_id)
            assert child_session_id in (None, child_id)
            assert session_ids_from_parent(records) == [child_id]
            parent_session_id, child_session_id = parent_id, child_id
            assert NAV_RESULT in child_state["text"] and NAV_FINAL not in child_state["text"]
            child_state["session_id"] = child_session_id
            assert parent_returned, parent_after[-1600:]
            nav = team_dispatch.summarize_tui_navigation(
                parent_before + "\n" + parent_after,
                parent_session_ids=[parent_session_id],
                child_session_ids=[child_session_id],
                session_bindings={
                    parent_session_id: {
                        "owner": "orchestrator",
                        "worktree": NAV_WORKTREE,
                    },
                    child_session_id: {
                        "owner": NAV_OWNER,
                        "worktree": NAV_WORKTREE,
                    },
                },
                visible_states=[
                    {"session_id": parent_session_id, "text": parent_before},
                    child_state,
                    {"session_id": parent_session_id, "text": parent_after},
                ],
            )
            assert nav["parent_visible"], nav
            assert nav["child_visible"], nav
            assert nav["ownership_matches"], nav
            assert nav["child_navigation_driven"], nav
            assert nav["team_visibility_driven"], nav
            checked.append(True)
        finally:
            session.terminate()

    assert checked == [True]
    summary["navigation"] = {
        "completed": True,
        "parent_session_id": parent_session_id,
        "child_session_id": child_session_id,
        "owner": NAV_OWNER,
        "worktree": NAV_WORKTREE,
        "parent_view_visible": True,
        "child_view_visible": True,
        "returned_to_parent": True,
        "child_navigation_driven": nav["child_navigation_driven"],
        "team_visibility_driven": nav["team_visibility_driven"],
        "ownership_matches": nav["ownership_matches"],
    }


def exercise_tui_effective_profile(gateway, summary):
    config = generated_orchestrator_config(gateway, "probe-tui-routing")
    reset_records(gateway)
    with tempfile.TemporaryDirectory(prefix="opencode-probe-tui-") as tmp:
        root = Path(tmp)
        project, env = prepare_cli_session(gateway, config, root, env_key=False)
        (project / "scope.txt").write_text(TUI_SCOPE)
        env.update({
            "TERM": "xterm-256color",
            "LANG": "en_US.UTF-8",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
        })
        rendered_screen = terminal(
            [os.environ["OPENCODE_TEST_BINARY"], "--standalone", "--prompt", TUI_PROMPT],
            root,
            env,
            Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests",
            turns=[(TUI_PROMPT, TUI_REPLY)], capture_screen=True,
        )
        assert project.is_dir()
    assert rendered_screen and TUI_REPLY in rendered_screen, "Missing reply in rendered TUI capture"
    records = scenario_records(gateway, "tui_effective_profile")
    assert records, "TUI did not reach the scripted provider"
    leads = [record for record in records if record["role"] == "lead"]
    children = [record for record in records if record["role"] == "child"]
    # One child session sends a request before the read and another with its result.
    assert leads and len(children) == 2, "Expected one two-turn scoped reader"
    assert not named_calls_from_record(children[0], "read")
    lead = leads[-1]
    child = children[-1]
    assert any(TUI_SCOPE in result for result in child["tool_results"]), "Missing scoped file content"
    assert {"read", "subagent"} <= set(lead["tools"]), lead["tools"]
    assert "read" in child["tools"] and {"edit", "write", "subagent"}.isdisjoint(child["tools"]), child["tools"]
    parent_calls = named_calls_from_record(lead, "subagent")
    assert len(parent_calls) == 1, parent_calls
    assert parent_calls[0]["args"].get("agent") == "explore", parent_calls
    read_calls = named_calls_from_record(child, "read")
    assert len(read_calls) == 1 and read_calls[0]["args"].get("path") == "scope.txt", read_calls
    ids = session_ids_from_parent(records)
    assert len(ids) == 1, ids
    # Use only IDs observed in this capture, not child IDs from other scenarios.
    navigation = team_dispatch.summarize_tui_navigation(
        rendered_screen, parent_session_ids=[], child_session_ids=ids,
    )
    navigation.pop("excerpt", None)
    navigation["observation_source"] = "installed_tui_capture"
    navigation["known_child_session_ids"] = ids
    summary["tui_effective_profile"] = {
        "rendered_reply": True,
        "provider_model": lead["model"],
        "orchestrator_prompt_observed": lead["system_has_orchestrator"],
        "tool_count": len(lead["tools"]),
        "child_role": child["role"],
        "child_tools": sorted(child["tools"]),
        "child_owner": child.get("owner"),
        "child_session_ids": ids,
        "subagent_dispatches": len(parent_calls),
        "scoped_read_paths": [call["args"].get("path") for call in read_calls],
        "child_navigation_driven": navigation["child_navigation_driven"],
        "team_visibility_driven": navigation["team_visibility_driven"],
        "team_visibility_observation": navigation,
    }



def bounded_fixture_plan(writers=False):
    owners = ("writer-a", "writer-b") if writers else ("budgetee", "breach", "cancelme", "late", "survivor")
    return {
        "kind": "parallel_writers" if writers else "parallel_investigation",
        "objective": "Independent fixture tasks",
        "max_seconds": 20,
        "max_tokens": 130000,
        "input_token_limit": BOUNDED_INPUT_LIMIT,
        "max_output_tokens": 35,
        "assignments": [
            {"owner": owner, "objective": BOUNDED_WORKER + owner,
             "reads": ["fixture.txt"] if not writers else [],
             "writes": [owner + ".txt"] if writers else [],
             "token_budget": BOUNDED_INPUT_LIMIT + (10 if owner == "budgetee" else 800),
             "timeout_seconds": 5 if owner == "late" else 16}
            for owner in owners
        ],
    }


class SplitProviderBoundary(TeamDispatchProvider):
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(403)
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        model = json.loads(body).get("model")
        auth = self.headers.get("Authorization")
        if model == "gpt-6.2-sol":
            if auth != "Bearer " + KEY:
                return self.send_error(403)
            # The existing scripted provider reads the request body itself.
            import io
            self.rfile = io.BytesIO(body)
            return super().do_POST()
        if model != "auto" or auth != "Bearer " + self.server.gateway_key:
            return self.send_error(403)
        self.server.accepted_auto.append(1)
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + self.server.gateway_key}
        headers.update({name: value for name, value in self.headers.items()
                        if name.lower().startswith("x-opencode-")})
        request = Request(self.server.gateway_url + "/chat/completions", data=body,
                          headers=headers)
        with urlopen(request, timeout=30) as response:
            self.send_response(response.status)
            self.send_header("Content-Type", response.headers.get("Content-Type"))
            self.end_headers()
            while chunk := response.read(8192):
                self.wfile.write(chunk)


@contextmanager
def split_provider_config(gateway, plan):
    # Generate the installed provider layout using production profile code.
    # Both providers share one loopback origin, with distinct fixture keys.
    # Auto requests are forwarded to the real fixture proxy.
    from fixture_proxy import generate_inputs
    from provider_profiles import generate
    with ThreadingHTTPServer(("127.0.0.1", 0), SplitProviderBoundary) as server:
        server.directory = Path(gateway["OPENCODE_FIXTURE_DIR"])
        server.accepted_auto = []
        gateway["split_accepted_auto"] = server.accepted_auto
        server.gateway_url = gateway["OPENCODE_FIXTURE_GATEWAY"]
        server.gateway_key = gateway["OPENCODE_FIXTURE_KEY"]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            profile, environ = generate_inputs(endpoint, KEY)
            for route in profile["routes"][:2]:
                route["capabilities"]["tools"] = True
            profile["routes"].append({
                "profile": "fixture", "alias": "gpt-6.2-sol", "model": "openai/fixture-sol",
                "capabilities": {"tools": True, "limit": {"context": 1000000, "output": 65536}},
            })
            profile["routes"].append({
                "profile": "fixture", "alias": "gpt-6.3-astra", "model": "openai/fixture-astra",
                "capabilities": {"tools": True, "limit": {"context": 1000000, "output": 65536}},
            })
            _, config = generate(
                profile["profiles"], profile["routes"], environ=environ,
                allow_paid=False, routing=profile["routing"],
                lead_policy={"scoped_models": ["auto", "work", "gpt-6.2-sol", "gpt-6.3-astra"],
                             "lead": "gpt-6.2-sol", "adviser": "gpt-6.3-astra",
                             "separate_provider": True},
            )
            # Match the installed public inventory; metadata and keys remain synthetic.
            worker_models = config["providers"]["local-gateway"]["models"]
            config["providers"]["local-gateway"]["models"] = {"auto": worker_models["auto"]}
            assert set(config["providers"]["local-orchestrator"]["models"]) == {
                "gpt-6.2-sol", "gpt-6.3-astra"}
            config["providers"]["local-gateway"]["settings"]["baseURL"] = endpoint
            config["providers"]["local-orchestrator"]["settings"]["baseURL"] = endpoint
            plugin = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "bounded-split-routing"
            shutil.copytree(HERE / "plugins/local-routing", plugin, dirs_exist_ok=True)
            signals = plugin / "task-signals.ts"
            origin = gateway["OPENCODE_FIXTURE_GATEWAY"].rstrip("/").removesuffix("/v1")
            signals.write_text(signals.read_text().replace("http://127.0.0.1:4412", origin))
            config["plugins"][0]["package"] = str(plugin)
            config["plugins"][0]["options"]["boundedTeamPlan"] = plan
            yield config
        finally:
            server.shutdown()


def exercise_bounded_orchestrator(gateway, summary, *, writers=False, split_config=None, denied=False):
    plan = bounded_fixture_plan(writers)
    owners = [item["owner"] for item in plan["assignments"]]
    config = split_config or generated_orchestrator_config(
        gateway, "bounded-team-native", plugin_options={"boundedTeamPlan": plan},
    )
    if denied:
        assert split_config
        config["policies"] = [rule for rule in config["policies"]
                              if rule.get("resource") != "local-gateway"]
        config["policies"].append({"action": "provider.use", "resource": "local-gateway", "effect": "deny"})
        gateway["split_accepted_auto"].clear()
    approvals = [{"action": "*", "resource": "*", "effect": "deny"},
                 {"action": "read", "resource": "*", "effect": "allow"},
                 {"action": "edit", "resource": "*", "effect": "allow"}]
    for agent in ("orchestrator", "general", "explore"):
        config["agents"][agent]["permissions"] = approvals
    config["agents"]["orchestrator"]["permissions"] = approvals + [
        {"action": tool, "resource": "*", "effect": "allow"}
        for tool in ("start_bounded_team", "collect_bounded_team", "cancel_bounded_team_child")
    ]
    reset_records(gateway)
    paths = []
    with tempfile.TemporaryDirectory(prefix="opencode-bounded-team-e2e-") as temporary:
        root = Path(temporary)
        keys = ({"local-gateway": gateway["OPENCODE_FIXTURE_KEY"],
                 "local-orchestrator": KEY} if split_config else None)
        project, env = prepare_cli_session(gateway, config, root, env_key=not split_config,
                                           provider_keys=keys)
        for filename in ("fixture.txt", "writer-a.txt", "writer-b.txt"):
            (project / filename).write_text(filename + " original")
        def git(*args):
            completed = subprocess.run(["git", "-C", str(project), *args], env=env,
                                       capture_output=True, text=True, check=True, timeout=15)
            return completed.stdout
        git("init")
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "initial")
        env["OPENCODE_STACK_TEAM_RUNNER"] = str(HERE.parent / "team_dispatch.py")
        env["OPENCODE_STACK_PYTHON"] = sys.executable
        prompt = BOUNDED_PARENT if writers else BOUNDED_PARENT + " and cancel cancelme"
        try:
            result = subprocess.run(
                [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
                 "--title", "Installed bounded team fixture", prompt],
                cwd=project, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
            )
            assert result.returncode == 0, (result.stdout, result.stderr)
            events = [json.loads(line) for line in result.stdout.splitlines()]
            tools = [event["part"] for event in events if event["type"] == "tool_use"]
            for part in tools:
                if part["tool"] == "start_bounded_team" and part["state"]["status"] == "completed":
                    paths.extend(Path(path) for path in json.loads(part["state"]["output"])["worktrees"].values())
            if denied:
                assert tools and tools[0]["tool"] == "start_bounded_team", tools
                assert tools[0]["state"]["status"] == "error", tools
                assert not gateway["split_accepted_auto"], gateway["split_accepted_auto"]
                assert not [item for item in scenario_records(gateway, "bounded_team")
                            if item["role"] == "child"]
                summary["bounded_split_provider_denied"] = {
                    "start_status": "error", "accepted_auto_requests": 0,
                }
                return
            expected = ["start_bounded_team"]
            if not writers:
                expected.append("cancel_bounded_team_child")
            expected.append("collect_bounded_team")
            assert [(part["tool"], part["state"]["status"]) for part in tools] == [
                (tool, "completed") for tool in expected
            ], (tools, result.stderr, result.stdout)
            reports = [json.loads(part["state"]["output"]) for part in tools]
            reconciled = reports[-1]
            children = {item["owner"]: item for item in reconciled["children"]}
            assert list(children) == list(owners), reconciled
            assert all(item["process_stopped"] for item in children.values()), reconciled
            assert [event["part"]["text"] for event in events if event["type"] == "text"][-1] == BOUNDED_FINAL, events
            records = scenario_records(gateway, "bounded_team")
            lead = [item for item in records if item["role"] == "lead"]
            worker = [item for item in records if item["role"] == "child"]
            assert lead and all("subagent" not in item["tools"] for item in lead), lead
            assert all(not {"subagent", "shell"}.intersection(item["tools"]) for item in worker), worker
            if split_config:
                assert len(lead) == 3 and all(item["model"] == "gpt-6.2-sol" for item in lead), lead
                assert worker and {item["owner"] for item in worker} == set(owners), worker
                assert all(item["model"] == "fixture-light" for item in worker), worker
                accepted_auto = len(gateway["split_accepted_auto"])
                assert accepted_auto >= len(worker), (accepted_auto, worker)
                summary["bounded_split_provider"] = {
                    "lead_model": "gpt-6.2-sol", "worker_model": "auto",
                    "lead_requests": len(lead), "accepted_auto_requests": accepted_auto,
                    "reconciliation_count": sum(part["tool"] == "collect_bounded_team" for part in tools),
                    "owners": owners, "reconciled": reconciled,
                }
            if writers:
                assert len(paths) == len(set(paths)) == 2, reconciled
                for owner, child in children.items():
                    path = Path(child["worktree"])
                    other = "writer-b" if owner == "writer-a" else "writer-a"
                    assert child["status"] == "completed" and child["sibling_write_denials"] == 1, reconciled
                    assert child["changed_paths"] == [owner + ".txt"], reconciled
                    assert (path / (owner + ".txt")).read_text() == owner + " owned change"
                    assert (path / (other + ".txt")).read_text() == other + ".txt original"
                assert not git("status", "--porcelain"), git("status", "--porcelain")
            else:
                assert {owner: item["status"] for owner, item in children.items()} == {
                    "budgetee": "budget_exceeded", "breach": "failed", "cancelme": "cancelled",
                    "late": "timed_out", "survivor": "completed",
                }, (reconciled, worker)
                assert reports[1]["status"] == "cancelled" and reports[1]["process_stopped"], reports
                for stopped in ("budgetee", "breach", "cancelme", "late"):
                    admitted = [item for item in worker if item["owner"] == stopped]
                    assert len(admitted) == 1, (stopped, worker)
                    assert not children[stopped]["output"], reconciled
                assert next(item for item in worker if item["owner"] == "budgetee")["max_tokens"] == 10, worker
                assert children["budgetee"]["tokens"] == 110, reconciled
                assert children["breach"]["unconfirmed_tokens"] > BOUNDED_INPUT_LIMIT, reconciled
                assert children["survivor"]["output"] == BOUNDED_MARKERS["survivor"], reconciled
            summary["bounded_writers" if writers else "bounded_investigation"] = {
                "controls_observed": True, **reconciled,
            }
        finally:
            for path in paths:
                git("worktree", "remove", "--force", str(path))
                if not any(path.parent.iterdir()):
                    path.parent.rmdir()


def exercise_direct_bounded_cancel(gateway, summary):
    plan = bounded_fixture_plan()
    plan["assignments"] = [item for item in plan["assignments"] if item["owner"] in {"cancelme", "survivor"}]
    config = generated_orchestrator_config(
        gateway, "bounded-team-direct", plugin_options={"boundedTeamPlan": plan},
    )
    fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
    for marker in ("bounded-cancel-worker-started", "bounded-cancel-confirmed"):
        (fixture / marker).unlink(missing_ok=True)
    reset_records(gateway)
    with tempfile.TemporaryDirectory(prefix="opencode-direct-team-") as temporary:
        project, env = prepare_cli_session(gateway, config, Path(temporary))
        (project / "fixture.txt").write_text("disposable direct cancellation fixture")
        env["OPENCODE_STACK_TEAM_RUNNER"] = str(HERE.parent / "team_dispatch.py")
        env["OPENCODE_STACK_PYTHON"] = sys.executable
        env["OPENCODE_PASSWORD"] = secrets.token_urlsafe(20)
        binary = os.environ["OPENCODE_TEST_BINARY"]
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        endpoint = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryFile() as output:
            server = subprocess.Popen(
                [binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                cwd=project, env=env, stdout=output, stderr=output, stdin=subprocess.DEVNULL,
            )
            try:
                ready = f"server listening on {endpoint}".encode()
                until = time.monotonic() + 8
                while (time.monotonic() < until and server.poll() is None
                       and ready not in os.pread(output.fileno(), 65536, 0).splitlines()):
                    time.sleep(0.02)
                assert ready in os.pread(output.fileno(), 65536, 0).splitlines()

                def operator(prompt, session=None):
                    attached = [binary, "run", "--server", endpoint, "--format", "json"]
                    attached.extend(["--session", session] if session else ["--title", "Bounded operator cancellation"])
                    return subprocess.run(
                        [*attached, prompt], cwd=project, env=env,
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
                    )

                opened = operator(BOUNDED_DIRECT_START)
                assert opened.returncode == 0 and BOUNDED_DIRECT_READY in opened.stdout, (opened.stdout, opened.stderr)
                session = json.loads(opened.stdout.splitlines()[0])["sessionID"]
                marker = fixture / "bounded-cancel-worker-started"
                until = time.monotonic() + 8
                while not marker.exists() and time.monotonic() < until:
                    time.sleep(0.02)
                assert marker.exists(), "the target child never started"
                before_cancel = [item for item in scenario_records(gateway, "bounded_team") if item["role"] == "lead"]
                stopped = operator("Cancel bounded team child cancelme", session)
                receipt_text = stopped.stdout + stopped.stderr
                assert "Bounded team child control" in receipt_text and "process_stopped" in receipt_text, receipt_text
                assert "cancelled" in receipt_text and "cancelme" in receipt_text, receipt_text
                after_cancel = [item for item in scenario_records(gateway, "bounded_team") if item["role"] == "lead"]
                assert before_cancel == after_cancel, "direct cancellation reached the parent model"
                (fixture / "bounded-cancel-confirmed").touch()
                collected = operator(BOUNDED_DIRECT_COLLECT, session)
                assert collected.returncode == 0 and BOUNDED_FINAL in collected.stdout, (collected.stdout, collected.stderr)
                events = [json.loads(line) for line in collected.stdout.splitlines()]
                parts = [event["part"] for event in events if event["type"] == "tool_use"]
                assert [part["tool"] for part in parts] == ["collect_bounded_team"], parts
                reconciled = json.loads(parts[0]["state"]["output"])
                assert [(item["owner"], item["status"], item["process_stopped"])
                        for item in reconciled["children"]] == [
                            ("cancelme", "cancelled", True), ("survivor", "completed", True),
                        ], reconciled
                summary["direct_bounded_cancel"] = {"parent_model_called": False, **reconciled}
            finally:
                if server.poll() is None:
                    server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


def exercise_opt_in_helper_fixture():
    """Exercise the local opt-in helper with simulated transports only."""
    with tempfile.TemporaryDirectory(prefix="opencode-team-helper-") as tmp:
        root = Path(tmp)
        repo = root / "repo"
        repo.mkdir()
        (repo / "base.txt").write_text("base\n")
        profile_bytes = (HERE / "opencode.json").read_bytes()
        profile = json.loads(profile_bytes)
        assert profile.get("permissions") and profile.get("policies"), profile
        (repo / "opencode.json").write_bytes(profile_bytes)
        worktree_root = root / "worktrees"

        def small_transport(request):
            return {"output": "small fixture fixed", "tokens": 6, "rework": 0}

        small = team_dispatch.dispatch(
            team_dispatch.DispatchRequest(
                "small_fix", "small fixture fix",
                (team_dispatch.Assignment(
                    "solo", "general", "fix fixture.txt",
                    writes=("fixture.txt",),
                ),),
            ),
            transport=small_transport, opt_in=True,
            max_seconds=2, max_tokens=100, repo=repo,
        )

        def investigation_transport(request):
            time.sleep(0.03)
            return {
                "output": request.owner + " evidence",
                "tokens": 20,
                "rework": 0,
                "session_id": "ses_" + request.owner,
            }

        investigation = team_dispatch.dispatch(
            team_dispatch.DispatchRequest(
                "parallel_investigation", "independent fixture areas",
                (
                    team_dispatch.Assignment(
                        "alpha", "explore", "inspect alpha",
                        reads=("base.txt",),
                    ),
                    team_dispatch.Assignment(
                        "beta", "explore", "inspect beta",
                        reads=("base.txt",),
                    ),
                ),
            ),
            transport=investigation_transport, opt_in=True,
            max_seconds=2, max_tokens=100,
        )

        def solo_baseline_transport(request):
            time.sleep(0.03)
            return {"output": "solo baseline evidence", "tokens": 15, "rework": 0}

        solo_baseline = team_dispatch.dispatch(
            team_dispatch.DispatchRequest(
                "small_fix", "solo investigation baseline",
                (team_dispatch.Assignment(
                    "solo", "explore", "inspect alpha and beta",
                    reads=("base.txt",),
                ),),
            ),
            transport=solo_baseline_transport,
            max_seconds=2, max_tokens=100,
        )
        comparison = team_dispatch.compare_to_solo_baseline(
            investigation, solo_baseline,
        )

        cancelled = {}

        def slow_transport(request):
            cancelled[request.owner] = request.cancel.wait(2.0)
            return {"output": "late", "tokens": 1}

        timeout = team_dispatch.dispatch(
            team_dispatch.DispatchRequest(
                "parallel_investigation", "fixture timeout",
                (
                    team_dispatch.Assignment(
                        "alpha", "explore", "inspect alpha",
                        reads=("base.txt",),
                    ),
                    team_dispatch.Assignment(
                        "beta", "explore", "inspect beta",
                        reads=("base.txt",),
                    ),
                ),
            ),
            transport=slow_transport, opt_in=True,
            max_seconds=0.05, max_tokens=100, cancel_grace_seconds=0.2,
        )

        workdirs = []

        def fake_factory(repo_arg, destination, *, writer, owned, base, env):
            destination.mkdir(parents=True)
            workdirs.append(destination)
            return {
                "writer": writer,
                "path": str(destination),
                "owned_paths": list(owned),
                "base_commit": base,
            }

        def writer_transport(request):
            (request.workdir / request.writes[0]).write_text(request.owner + "\n")
            return {
                "output": request.owner + " changed " + request.writes[0],
                "tokens": 10,
                "changed_paths": list(request.writes),
            }

        writers = team_dispatch.dispatch(
            team_dispatch.DispatchRequest(
                "parallel_writers", "isolated fixture edits",
                (
                    team_dispatch.Assignment(
                        "alpha", "general", "edit a.txt", writes=("a.txt",),
                    ),
                    team_dispatch.Assignment(
                        "beta", "general", "edit b.txt", writes=("b.txt",),
                    ),
                ),
            ),
            transport=writer_transport, opt_in=True,
            max_seconds=2, max_tokens=100, repo=repo,
            worktree_root=worktree_root, worktree_factory=fake_factory,
        )

        conflict_request = team_dispatch.DispatchRequest(
            "parallel_writers", "conflicting fixture edits",
            (
                team_dispatch.Assignment(
                    "alpha", "general", "edit shared", writes=("shared.txt",),
                ),
                team_dispatch.Assignment(
                    "beta", "general", "edit shared", writes=("shared.txt",),
                ),
            ),
        )
        try:
            team_dispatch.select_mode(conflict_request, opt_in=True)
            conflict_rejected = False
        except team_dispatch.OwnershipConflict:
            conflict_rejected = True

        denied_request = team_dispatch.DispatchRequest(
            "parallel_investigation", "unopted fixture",
            (
                team_dispatch.Assignment(
                    "alpha", "explore", "inspect alpha", reads=("base.txt",),
                ),
                team_dispatch.Assignment(
                    "beta", "explore", "inspect beta", reads=("base.txt",),
                ),
            ),
        )
        try:
            team_dispatch.dispatch(
                denied_request, transport=investigation_transport,
                opt_in=False, max_seconds=2, max_tokens=100,
            )
            opt_in_denied = False
        except team_dispatch.TeamNotOptedIn:
            opt_in_denied = True

        return {
            "simulated_transport": True,
            "small_fix_solo": (
                small.mode == "solo" and not small.team_launched
            ),
            "small_fix_elapsed_ms": small.metrics["elapsed_ms"],
            "parallel_investigation_completed": investigation.status == "completed",
            "parallel_named_owners": [
                child.owner for child in investigation.children
            ],
            "parallel_reconciled": (
                "alpha evidence" in investigation.reconciled["output"]
                and "beta evidence" in investigation.reconciled["output"]
            ),
            "parallel_limits": investigation.metrics["limits"],
            "parallel_elapsed_ms": investigation.metrics["elapsed_ms"],
            "parallel_tokens": investigation.metrics["tokens"],
            "parallel_rework": investigation.metrics["rework"],
            "solo_baseline_elapsed_ms": solo_baseline.metrics["elapsed_ms"],
            "solo_baseline_tokens": solo_baseline.metrics["tokens"],
            "solo_baseline_rework": solo_baseline.metrics["rework"],
            "baseline_comparison": comparison,
            "baseline_comparison_recorded": (
                comparison["team"]["elapsed_ms"] == investigation.metrics["elapsed_ms"]
                and comparison["solo"]["elapsed_ms"] == solo_baseline.metrics["elapsed_ms"]
                and comparison["delta"]["tokens"]
                == investigation.metrics["tokens"] - solo_baseline.metrics["tokens"]
                and comparison["delta"]["rework"]
                == investigation.metrics["rework"] - solo_baseline.metrics["rework"]
                and comparison["delta"]["child_count"]
                == investigation.metrics["child_count"]
                - solo_baseline.metrics["child_count"]
            ),
            "existing_profile_permissions_preserved": (
                (repo / "opencode.json").read_bytes() == profile_bytes
            ),
            "timeout_status": timeout.status,
            "timeout_cancellation_observed": (
                timeout.status == "timed_out"
                and cancelled == {"alpha": True, "beta": True}
            ),
            "writers_separate_worktrees": (
                writers.status == "completed"
                and len(workdirs) == 2
                and len({str(path) for path in workdirs}) == 2
            ),
            "writers_disjoint_ownership": (
                writers.reconciled["changed_paths"]
                == {"alpha": ["a.txt"], "beta": ["b.txt"]}
            ),
            "writers_original_repo_unchanged": (
                not (repo / "a.txt").exists()
                and not (repo / "b.txt").exists()
                and (repo / "base.txt").read_text() == "base\n"
                and (repo / "opencode.json").read_bytes() == profile_bytes
            ),
            "ownership_conflict_rejected": conflict_rejected,
            "opt_in_denied": opt_in_denied,
            "native_profile_changed": False,
            "auto_activated": False,
        }


def probe_cli_help(binary):
    with tempfile.TemporaryDirectory(prefix="opencode-team-help-") as tmp:
        root = Path(tmp)
        for name in ("home", "config", "data", "state", "cache"):
            (root / name).mkdir(parents=True)
        env = {
            "HOME": str(root / "home"),
            "PATH": os.environ["PATH"],
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
        }
        env.update({
            f"XDG_{name.upper()}_HOME": str(root / name)
            for name in ("config", "data", "state", "cache")
        })
        result = subprocess.run(
            [str(binary), "--help"],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        text = (result.stdout + result.stderr).lower()
        return {
            "returncode": result.returncode,
            "mentions": {
                word: word in text
                for word in ("session", "team", "task", "worktree",
                             "cancel", "child", "agent")
            },
        }


def check_version(binary, expected):
    with tempfile.TemporaryDirectory(prefix="opencode-team-version-") as tmp:
        root = Path(tmp)
        env = {
            "HOME": str(root),
            "PATH": os.environ["PATH"],
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
        }
        result = subprocess.run(
            [str(binary), "--version"],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = (result.stdout + result.stderr).strip()
        assert result.returncode == 0, (result.returncode, output)
        actual = canonical_version(output)
        assert actual in SUPPORTED_VERSIONS, (
            result.returncode,
            output,
            actual,
            sorted(SUPPORTED_VERSIONS),
        )
        if expected is not None:
            expected_version = canonical_version(expected)
            assert actual == expected_version, (
                result.returncode,
                output,
                actual,
                expected_version,
            )
        return output.splitlines()[0].strip()


def print_summary(summary):
    print("TEAM_DISPATCH_EVIDENCE " + json.dumps(summary, sort_keys=True), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=default_binary())
    parser.add_argument(
        "--expected-version", default=None,
        help="Require this specific supported version; by default accept a version in the shared verified registry (2.7.0 was exercised).",
    )
    parser.add_argument(
        "--require-team-controls",
        action="store_true",
        help="Fail if observed evidence does not include the required team controls.",
    )
    parser.add_argument("--bounded-only", action="store_true")
    parser.add_argument("--split-provider-only", action="store_true")
    parser.add_argument("--direct-cancel-only", action="store_true")
    args = parser.parse_args()
    if not args.binary:
        parser.error("Supply --binary /path/to/opencode for the installed OpenCode binary")
    binary = Path(args.binary).expanduser().absolute()
    if not binary.is_file():
        parser.error(f"OpenCode binary not found: {binary}")
    os.environ["OPENCODE_TEST_BINARY"] = str(binary)
    summary = {
        "binary": str(binary),
        "requested_version": args.expected_version,
    }
    summary["version"] = check_version(binary, args.expected_version)
    summary["cli_help"] = probe_cli_help(binary)
    sandbox = team_dispatch.containment.sandbox_support()
    summary["bounded_sandbox"] = sandbox
    if (args.bounded_only or args.direct_cancel_only or args.split_provider_only) and not sandbox["supported"]:
        parser.error(sandbox["reason"])
    with gateway_session(TeamDispatchProvider) as gateway:
        if args.split_provider_only:
            with split_provider_config(gateway, bounded_fixture_plan(writers=True)) as config:
                exercise_bounded_orchestrator(gateway, summary, writers=True, split_config=config)
                exercise_bounded_orchestrator(gateway, summary, writers=True, split_config=config, denied=True)
            print_summary(summary)
            return
        if args.direct_cancel_only:
            exercise_direct_bounded_cancel(gateway, summary)
            print_summary(summary)
            return
        if sandbox["supported"]:
            with split_provider_config(gateway, bounded_fixture_plan(writers=True)) as config:
                exercise_bounded_orchestrator(gateway, summary, writers=True, split_config=config)
                exercise_bounded_orchestrator(gateway, summary, writers=True, split_config=config, denied=True)
            exercise_bounded_orchestrator(gateway, summary)
            exercise_bounded_orchestrator(gateway, summary, writers=True)
            exercise_direct_bounded_cancel(gateway, summary)
        if args.bounded_only:
            print_summary(summary)
            return
        exercise_profile_and_small_fix(gateway, summary)
        exercise_baseline_investigation(gateway, summary)
        exercise_parallel_investigation(gateway, summary)
        summary["investigation_comparison"] = native_baseline_comparison(summary)
        exercise_id_followup(gateway, summary)
        exercise_parallel_writers(gateway, summary)
        exercise_navigation(gateway, summary)
        exercise_tui_effective_profile(gateway, summary)
        controls = tool_control_probe(gateway)
    summary["controls"] = controls
    summary["opt_in_helper"] = exercise_opt_in_helper_fixture()
    missing = []
    if not summary.get("bounded_investigation", {}).get("controls_observed"):
        missing.append("timeout_or_deadline")
    if not summary.get("bounded_investigation", {}).get("controls_observed"):
        missing.append("budget")
    if not summary.get("direct_bounded_cancel"):
        missing.append("cancellation")
    tui_observation = summary["tui_effective_profile"]["team_visibility_observation"]
    navigation = summary["navigation"]
    verified_pair = (navigation["completed"] and navigation["returned_to_parent"]
                     and navigation["parent_session_id"] != navigation["child_session_id"]
                     and len(navigation["ownership_matches"]) == 2)
    if not (verified_pair and navigation["team_visibility_driven"]):
        missing.append("team_visibility")
    if not (verified_pair and navigation["child_navigation_driven"]):
        missing.append("child_navigation")
    if not summary.get("bounded_writers", {}).get("controls_observed"):
        missing.append("worktree_isolation")
    summary["missing_team_controls"] = missing
    summary["evidence_only"] = True
    summary["activation_ready"] = not missing and summary["tui_effective_profile"][
        "orchestrator_prompt_observed"
    ]
    print(
        "OpenCode "
        + summary["version"]
        + " loopback evidence collected; missing team controls: "
        + (", ".join(missing) if missing else "none"),
        flush=True,
    )
    print_summary(summary)
    if args.require_team_controls and missing:
        raise AssertionError("Missing required team controls: " + ", ".join(missing))
    if args.require_team_controls and not summary["parallel_investigation"][
        "overlapped_children"
    ]:
        raise AssertionError("Parallel investigation children did not overlap in time")
    if args.require_team_controls and not summary["tui_effective_profile"][
        "orchestrator_prompt_observed"
    ]:
        raise AssertionError("TUI did not observe the configured Orchestrator prompt")
    tui_observation = summary["tui_effective_profile"]["team_visibility_observation"]
    if args.require_team_controls and not (verified_pair and navigation["team_visibility_driven"]):
        raise AssertionError("TUI did not drive real parent and child team visibility")
    if not args.require_team_controls and summary["tui_effective_profile"][
        "orchestrator_prompt_observed"
    ] and controls["team_visibility"] and not tui_observation["team_visibility_driven"]:
        summary["tui_visibility_note"] = (
            "tool metadata mentions team visibility but TUI navigation did not show it"
        )


if __name__ == "__main__":
    main()
