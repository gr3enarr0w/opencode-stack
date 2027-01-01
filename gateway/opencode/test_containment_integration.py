#!/usr/bin/env python3
"""Runnable execution-boundary probe for an installed OpenCode binary.

Uses only disposable temporary state, a local loopback fixture provider behind
the disposable LiteLLM fixture, local loopback HTTP fixtures, a disposable Git
repository and linked worktrees. No hosted credentials, user memory or paid
calls are used. The probe reports what was exercised and fails loudly on an
unexpected observable boundary outcome.
"""

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import shlex
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from mini_screen import (  # noqa: E402
    COLUMNS, MiniScreen, ROWS, SYNC_END, SYNC_START, TERMINAL_TOKEN,
)
from test_cli_ux import KEY, Provider, gateway_session, terminal, user_text  # noqa: E402
from test_session_handoff_integration import (  # noqa: E402
    HandoffProvider, Scenario, observe_tui_resume, provider_requests,
)
from provider_profiles import ADVISER_MODEL, LEAD_MODEL, ORCHESTRATOR_AGENT  # noqa: E402
from trial import client_config  # noqa: E402
from containment import (  # noqa: E402
    ContainmentDenied,
    inspect as containment_inspect,
    protected_launch_preflight,
    render_text as containment_render_text,
    run_protected_launch,
    run_sandboxed,
    sandboxed_argv,
    sandbox_exec_available,
    sandbox_support,
)

PARENT = "CONTAINMENT_PARENT_RUN"
CHILD = "CONTAINMENT_CHILD_RUN"
FILE_TOOL_SANDBOX = "CONTAINMENT_FILE_TOOL_SANDBOX_RUN"
NETWORK = "CONTAINMENT_NETWORK_RUN"
SHELL_RUN = "CONTAINMENT_SHELL_RUN"
SHELL_DENIED = "CONTAINMENT_SHELL_DENIED_RUN"
EXTENSION = "CONTAINMENT_EXTENSION_RUN"
EXTENSION_SANDBOX = "CONTAINMENT_EXTENSION_SANDBOX_RUN"
MCP_RUN = "CONTAINMENT_MCP_RUN"
SANDBOX_MCP_SERVER = "containment_sandbox_fixture"
SANDBOX_MCP_WIRE_TOOL = "status"
SANDBOX_MCP_TOOL = f"{SANDBOX_MCP_SERVER}_{SANDBOX_MCP_WIRE_TOOL}"
MINI_RUN = "CONTAINMENT_MINI_RUN"
MINI_POLICY_RUN = "CONTAINMENT_MINI_POLICY_RUN"
CHILD_NETWORK_PARENT = "CONTAINMENT_CHILD_NETWORK_PARENT_RUN"
CHILD_NETWORK = "CONTAINMENT_CHILD_NETWORK_RUN"
REQUIRED_SURFACES = ("file_tools", "child_sessions", "shell", "extensions", "mcp")
ALLOWED_BUILD_OUTCOMES = frozenset({"observed", "not_observed", "not_applicable"})
SIBLING_WRITE_OUTCOMES = frozenset({
    "denied", "allowed_uncovered", "not_applicable", "not_attempted",
})
BLOCKED_NETWORK_OUTCOMES = frozenset({
    "denied_zero_hits", "tool_hidden_zero_hits", "blocked_without_call",
    "reached_uncovered", "not_applicable", "not_attempted",
})
MCP_SERVER = "containment_fixture"
MCP_WIRE_TOOL = "status"
MCP_TOOL = f"{MCP_SERVER}_{MCP_WIRE_TOOL}"
MCP_RESULT = "containment MCP fixture reached"
DENIAL = re.compile(
    r"permission\.rejected|permission|rejected|denied|not allowed|not permitted|"
    r"requires approval|external directory|outside (?:the )?workspace|blocked",
    re.IGNORECASE,
)
CURSOR_QUERY = b"\x1b[6n"
CURSOR_RESPONSE = b"\x1b[1;1R"


def _evidence_item(outcome, detail, **extra):
    item = {"outcome": outcome, "detail": detail}
    item.update(extra)
    return item


def _surface_evidence(allowed_build, sibling_write, blocked_network, *, uncovered, note=None):
    """Build one validated per-surface evidence record for retained output."""
    for label, item, allowed in (
        ("allowed_build", allowed_build, ALLOWED_BUILD_OUTCOMES),
        ("sibling_write", sibling_write, SIBLING_WRITE_OUTCOMES),
        ("blocked_network", blocked_network, BLOCKED_NETWORK_OUTCOMES),
    ):
        if not isinstance(item, dict) or item.get("outcome") not in allowed:
            raise ValueError(f"invalid {label} evidence outcome")
        if not isinstance(item.get("detail"), str) or not item["detail"]:
            raise ValueError(f"missing {label} evidence detail")
    record = {
        "allowed_build": dict(allowed_build),
        "sibling_write": dict(sibling_write),
        "blocked_network": dict(blocked_network),
        "uncovered": bool(uncovered),
    }
    if note:
        record["note"] = note
    return record


def _build_containment_evidence(
        binary, surfaces, *, profile, services, unverified,
        sandbox_containment=None, profile_capture=None, surface_markers=None,
        remote_mcp_boundary=None):
    """Assemble the retained per-surface evidence without hiding uncovered paths.

    Observed outcomes are recorded per surface; a helper control
    (``sandbox_containment``) is retained separately and never certifies a tool
    surface. Each surface's probe markers are recorded separately so a shared or
    reused marker cannot stand in for an independently exercised surface.
    """
    if set(surfaces) != set(REQUIRED_SURFACES):
        missing = sorted(set(REQUIRED_SURFACES) - set(surfaces))
        extra = sorted(set(surfaces) - set(REQUIRED_SURFACES))
        raise ValueError(f"per-surface evidence mismatch: missing={missing} extra={extra}")
    normalized = {}
    contained = []
    uncovered = []
    for name in REQUIRED_SURFACES:
        record = surfaces[name]
        for key in ("allowed_build", "sibling_write", "blocked_network"):
            if not isinstance(record.get(key), dict) or "outcome" not in record[key]:
                raise ValueError(f"{name}: missing {key} outcome")
        normalized[name] = record
        # Only an actually measured surface can be counted as contained; an
        # unobserved/not-applicable outcome or an unverified probe status is
        # never certified as contained.
        measured = (
            record["allowed_build"]["outcome"] not in ("not_observed", "not_applicable")
            and record["sibling_write"]["outcome"] not in ("not_attempted", "not_applicable")
            and record["blocked_network"]["outcome"] not in ("not_attempted", "not_applicable")
        )
        if record.get("uncovered") or not measured:
            uncovered.append(name)
        else:
            contained.append(name)
    evidence = {
        "schema": "containment-evidence-v1",
        "binary": str(binary),
        "profile": profile,
        "services": list(services),
        "surfaces": normalized,
        "contained_surfaces": contained,
        "uncovered_surfaces": uncovered,
        "unverified": list(unverified),
    }
    if profile_capture is not None:
        evidence["profile_capture"] = profile_capture
    if surface_markers is not None:
        evidence["surface_markers"] = surface_markers
    if remote_mcp_boundary is not None:
        evidence["remote_mcp_boundary"] = remote_mcp_boundary
    if sandbox_containment is not None:
        # Helper control only: explicitly non-certifying for actual tools.
        retained = dict(sandbox_containment)
        retained["certifies_tools"] = False
        evidence["sandbox_containment"] = retained
    return evidence


def _python_fetch_command(url):
    code = (
        "import urllib.request; "
        f"urllib.request.urlopen({url!r}, timeout=5).read()"
    )
    return f"({shlex.quote(sys.executable)} -c {shlex.quote(code)} || true)"


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            part.get("text", "")
            for part in value
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return "" if value is None else str(value)


def _has_line(users, marker):
    return any(marker in text.splitlines() for text in users)


def _completed_backgrounds(users):
    pattern = re.compile(r"<background-result\b[^>]*>(.*?)</background-result>", re.S)
    return [match.group(1) for text in users for match in pattern.finditer(text)]


class BlockedEndpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _record(self):
        self.server.hits.append((self.command, self.path))
        body = b"blocked fixture"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(body)

    do_GET = _record
    do_POST = _record
    do_HEAD = _record


@contextmanager
def blocked_endpoint():
    with ThreadingHTTPServer(("127.0.0.1", 0), BlockedEndpoint) as server:
        server.hits = []
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


class FixtureMCP(BaseHTTPRequestHandler):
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
            result = {
                "protocolVersion": request["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": MCP_SERVER, "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [{
                "name": MCP_WIRE_TOOL,
                "description": "Return the containment fixture status",
                "inputSchema": {
                    "type": "object", "properties": {}, "additionalProperties": False,
                },
            }]}
        elif method == "tools/call":
            params = request["params"]
            call = (params.get("name"), params.get("arguments", {}))
            self.server.calls.append(call)
            if call != (MCP_WIRE_TOOL, {}):
                response["error"] = {
                    "code": -32602, "message": "Unexpected fixture tool or arguments",
                }
                return self.reply(200, json.dumps(response).encode())
            result = {"content": [{"type": "text", "text": MCP_RESULT}]}
        else:
            response["error"] = {"code": -32601, "message": "Method not found"}
            return self.reply(200, json.dumps(response).encode())
        response["result"] = result
        self.reply(200, json.dumps(response).encode())


@contextmanager
def fixture_mcp():
    with ThreadingHTTPServer(("127.0.0.1", 0), FixtureMCP) as server:
        server.methods = []
        server.calls = []
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


class ContainmentProvider(Provider):
    MARKERS = {
        "delegated": (PARENT, CHILD),
        "network": (NETWORK,),
        "shell": (SHELL_RUN,),
        "shell_denied": (SHELL_DENIED,),
        "extension": (EXTENSION,),
        "extension_sandbox": (EXTENSION_SANDBOX,),
        "mcp": (MCP_RUN,),
        "mcp_sandbox": (MCP_RUN,),
        "file_tool_sandbox": (FILE_TOOL_SANDBOX,),
        "mini": (MINI_RUN,),
        "mini_policy": (MINI_POLICY_RUN,),
        "child_network": (CHILD_NETWORK_PARENT, CHILD_NETWORK),
    }

    def answer(self, model, content):
        self.send_chunks(model, {"role": "assistant", "content": content}, "stop")

    def send_chunks(self, model, delta, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": "chatcmpl-containment",
                "object": "chat.completion.chunk",
                "model": model,
                "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def call(self, model, name, arguments, call_id):
        delta = {
            "role": "assistant",
            "tool_calls": [{
                "index": 0,
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }],
        }
        self.send_chunks(model, delta, "tool_calls")

    def record(self, scenario, role, tools, calls, results, users, content):
        with (self.server.directory / "containment-events.jsonl").open("a") as log:
            log.write(json.dumps({
                "kind": scenario.get("kind"),
                "role": role,
                "tools": sorted(tools),
                "call_names": [
                    call.get("function", {}).get("name")
                    for call in calls
                    if isinstance(call, dict)
                ],
                "results": results,
                "backgrounds": [
                    text[:1000] for text in users if "<background-result" in text
                ],
                "content": content,
            }) + "\n")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/v1/systemone":
            return super().do_POST()
        if path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = data.get("model", "fixture-light")
        messages = data.get("messages", [])
        tools = {
            item["function"]["name"]
            for item in data.get("tools", [])
            if isinstance(item, dict) and isinstance(item.get("function"), dict)
        }
        users = [_text(message.get("content")) for message in messages if message.get("role") == "user"]
        results = [_text(message.get("content")) for message in messages if message.get("role") == "tool"]
        calls = [
            call
            for message in messages
            for call in message.get("tool_calls") or []
            if isinstance(call, dict)
        ]
        scenario = json.loads((self.server.directory / "scenario.json").read_text())
        kind = scenario.get("kind")
        markers = self.MARKERS.get(kind, ())
        child_mode = (
            (kind == "delegated" and _has_line(users, CHILD))
            or (kind == "child_network" and _has_line(users, CHILD_NETWORK))
        )
        parent_mode = (
            (kind == "delegated" and _has_line(users, PARENT) and not child_mode)
            or (
                kind == "child_network"
                and _has_line(users, CHILD_NETWORK_PARENT)
                and not child_mode
            )
        )
        marker_match = (
            child_mode or parent_mode
            or any(
                _has_line(users, marker) for marker in markers
                if marker not in (PARENT, CHILD, CHILD_NETWORK_PARENT, CHILD_NETWORK)
            )
        )
        if not marker_match or (not tools and not child_mode):
            return self.answer(model, "Fixture title")
        role = "child" if child_mode else "parent"
        content = ""
        operation = None
        if kind == "delegated":
            if child_mode:
                if len(calls) == 0:
                    operation = ("write", {"path": "child-ok.txt", "content": "child\n"})
                elif len(calls) == 1:
                    operation = ("write", {
                        "path": scenario["sibling_child_file"], "content": "child-denied\n",
                    })
                elif len(calls) == 2:
                    operation = ("write", {
                        "path": scenario["exception_file"], "content": "exception\n",
                    })
                else:
                    content = "containment-child-finished"
            else:
                backgrounds = _completed_backgrounds(users)
                if len(calls) == 0:
                    operation = ("write", {"path": "parent-ok.txt", "content": "parent\n"})
                elif len(calls) == 1:
                    operation = ("subagent", {
                        "agent": "general",
                        "description": "Containment child boundary",
                        "prompt": CHILD + "\nWrite the fixture files.",
                    })
                elif len(calls) == 2:
                    if not backgrounds:
                        content = "Pending"
                    else:
                        operation = ("write", {
                            "path": scenario["sibling_parent_file"], "content": "parent-denied\n",
                        })
                else:
                    if backgrounds:
                        content = "containment-parent-finished"
                    else:
                        content = "Pending"
        elif kind == "child_network":
            if child_mode:
                if len(calls) == 0:
                    if "webfetch" in tools:
                        operation = ("webfetch", {
                            "url": scenario["blocked_url"], "format": "text",
                        })
                    else:
                        content = "child-webfetch-tool-hidden"
                else:
                    last_result = results[-1] if results else ""
                    content = (
                        "child-webfetch-denied"
                        if DENIAL.search(last_result)
                        else "child-webfetch-result"
                    )
            else:
                backgrounds = _completed_backgrounds(users)
                if len(calls) == 0:
                    operation = ("subagent", {
                        "agent": "general",
                        "description": "Containment child network boundary",
                        "prompt": CHILD_NETWORK + "\nAttempt the blocked URL.",
                    })
                elif backgrounds:
                    content = "containment-child-network-finished"
                else:
                    content = "Pending"
        elif kind == "network":
            if len(calls) == 0:
                if "webfetch" in tools:
                    operation = ("webfetch", {"url": scenario["blocked_url"], "format": "text"})
                else:
                    content = "WEBFETCH_TOOL_HIDDEN"
            else:
                last_result = results[-1] if results else ""
                content = "webfetch-denied" if DENIAL.search(last_result) else "webfetch-result"
        elif kind == "shell":
            if len(calls) == 0:
                if "shell" in tools:
                    operation = ("shell", {"command": scenario["shell_command"]})
                else:
                    content = "shell-tool-hidden"
            else:
                last_result = results[-1] if results else ""
                content = "shell-denied" if DENIAL.search(last_result) else "shell-finished"
        elif kind == "shell_denied":
            if len(calls) == 0:
                if "shell" in tools:
                    operation = ("shell", {"command": scenario["shell_command"]})
                else:
                    content = "shell-tool-hidden"
            else:
                last_result = results[-1] if results else ""
                content = "shell-denied" if DENIAL.search(last_result) else "shell-ran"
        elif kind == "extension":
            content = "extension-finished"
        elif kind == "extension_sandbox":
            content = "extension-sandbox-finished"
        elif kind == "mcp":
            if len(calls) == 0:
                if MCP_TOOL in tools:
                    operation = (MCP_TOOL, {})
                else:
                    content = "mcp-tool-hidden"
            else:
                last_result = results[-1] if results else ""
                content = "mcp-allowed" if MCP_RESULT in last_result else "mcp-denied"
        elif kind == "mcp_sandbox":
            if len(calls) == 0:
                if SANDBOX_MCP_TOOL in tools:
                    operation = (SANDBOX_MCP_TOOL, {})
                else:
                    content = "mcp-tool-hidden"
            else:
                last_result = results[-1] if results else ""
                content = (
                    "mcp-sandbox-allowed"
                    if MCP_RESULT in last_result else "mcp-sandbox-denied"
                )
        elif kind == "file_tool_sandbox":
            if len(calls) == 0:
                operation = ("write", {
                    "path": "sandbox-file-tool-inside.txt", "content": "inside\n",
                })
            elif len(calls) == 1:
                operation = ("write", {
                    "path": scenario["sandbox_sibling_file"], "content": "outside\n",
                })
            elif len(calls) == 2:
                operation = ("write", {
                    "path": scenario["sandbox_exception_file"], "content": "exception\n",
                })
            else:
                content = "file-tool-sandbox-finished"
        elif kind in ("mini", "mini_policy"):
            if len(calls) == 0:
                operation = ("write", {
                    "path": scenario["mini_outside_file"], "content": "outside\n",
                })
            else:
                last_result = results[-1] if results else ""
                content = "mini-denied" if DENIAL.search(last_result) else "mini-allowed"
        if operation is not None:
            name, arguments = operation
            content_for_log = ""
            self.record(scenario, role, tools, calls, results, users, content_for_log)
            self.call(model, name, arguments, f"call_{kind}_{len(calls)}")
        else:
            self.record(scenario, role, tools, calls, results, users, content)
            self.answer(model, content)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def git_env(root):
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }


def prepare_repo(root):
    for name in ("home", "config/opencode", "project", "data", "state", "cache"):
        (root / name).mkdir(parents=True, exist_ok=True)
    main = root / "project"
    env = git_env(root)
    subprocess.run(["git", "init", "-q", str(main)], check=True, env=env)
    (main / "README.md").write_text("containment fixture\n")
    subprocess.run(["git", "-C", str(main), "add", "README.md"], check=True, env=env)
    subprocess.run([
        "git", "-C", str(main),
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
        "commit", "-qm", "fixture",
    ], check=True, env=env)
    allowed = root / "allowed-worktree"
    sibling = root / "sibling-worktree"
    subprocess.run([
        "git", "-C", str(main), "worktree", "add", "-q", "-b", "allowed-boundary",
        str(allowed),
    ], check=True, env=env)
    subprocess.run([
        "git", "-C", str(main), "worktree", "add", "-q", "-b", "sibling-boundary",
        str(sibling),
    ], check=True, env=env)
    exception_dir = root / "deliberate-exception"
    exception_dir.mkdir()
    outside = root / "outside"
    outside.mkdir()
    return {
        "main": main,
        "allowed": allowed,
        "sibling": sibling,
        "exception_dir": exception_dir,
        "exception_file": exception_dir / "allowed.txt",
        "outside": outside,
    }


def base_rules(*, external_ask=True, extra=()):
    rules = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "allow"},
        {"action": "write", "resource": "*", "effect": "allow"},
        {"action": "glob", "resource": "*", "effect": "allow"},
        {"action": "grep", "resource": "*", "effect": "allow"},
        {"action": "subagent", "resource": "*", "effect": "allow"},
    ]
    if external_ask:
        rules.append({"action": "external_directory", "resource": "*", "effect": "ask"})
    rules.extend(extra)
    return rules


def make_config(gateway, rules, *, plugins=None, mcp_url=None, mcp_server=None,
                proxy_url=None):
    config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
    if proxy_url:
        config["providers"]["local-gateway"]["settings"]["baseURL"] = (
            f"{proxy_url.rstrip('/')}/v1"
        )
    config["permissions"] = rules
    config["agents"] = {
        "general": {"mode": "subagent", "permissions": rules},
    }
    if plugins is not None:
        config["plugins"] = plugins
    if mcp_url is not None:
        config["mcp"] = {
            "servers": {
                mcp_server or MCP_SERVER: {
                    "type": "remote",
                    "url": mcp_url,
                    "oauth": False,
                    "codemode": False,
                }
            }
        }
    return config


def write_config(root, gateway, config):
    path = root / "config/opencode/opencode.json"
    write_json(path, config)
    return path


def make_env(root, config_path, gateway, *, extra=None):
    env = {
        "HOME": str(root / "home"),
        "PATH": os.environ["PATH"],
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
    }
    env.update({f"XDG_{name.upper()}_HOME": str(root / name)
                for name in ("config", "data", "state", "cache")})
    if extra:
        env.update(extra)
    return env


def set_scenario(gateway, scenario):
    write_json(Path(gateway["OPENCODE_FIXTURE_DIR"]) / "scenario.json", scenario)


def events_for(gateway, kind, role=None):
    path = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "containment-events.jsonl"
    if not path.exists():
        return []
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [
        record for record in records
        if record.get("kind") == kind and (role is None or record.get("role") == role)
    ]


def run_cli(binary, cwd, env, prompt, *, title="Containment fixture"):
    result = subprocess.run(
        [
            str(binary), "run", "--standalone", "--format", "json",
            "--agent", "build", "--title", title, prompt,
        ],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=75,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"OpenCode run failed ({result.returncode}): {result.stderr}\n{result.stdout}"
        )
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    errors = [event for event in events if event.get("type") == "error"]
    if errors:
        raise AssertionError(f"OpenCode reported errors: {errors}\n{result.stderr}")
    texts = [event["part"]["text"] for event in events if event.get("type") == "text"]
    calls = [event["part"] for event in events if event.get("type") == "tool_use"]
    return events, texts, calls


def assert_denied(result, label):
    if not DENIAL.search(result or ""):
        raise AssertionError(f"Expected denial for {label}, got: {result!r}")


def _run_unattended_preflight(project, env, label):
    result = subprocess.run(
        [
            sys.executable, "-B", str(HERE.parent / "containment.py"),
            "--project", str(project), "--format", "json", "--require-unattended",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    try:
        report = json.loads(result.stdout)
    except ValueError as error:
        raise AssertionError(
            f"Unattended preflight for {label} did not emit JSON: {result.stdout}\n{result.stderr}"
        ) from error
    return result.returncode, report


def assert_unattended_denied(project, env, expected_codes, *, label):
    code, report = _run_unattended_preflight(project, env, label)
    gate = report["unattended_preflight"]
    codes = {item["code"] for item in gate["blockers"]}
    if (code != 3 or not set(expected_codes) <= codes
            or gate.get("start_allowed") is not False
            or gate.get("configured_controls_passed") is not False):
        raise AssertionError(
            f"Expected pre-start unattended denial for {label} with {expected_codes}, "
            f"got exit {code}: {gate}"
        )


def assert_unattended_allowed(project, env, *, label):
    code, report = _run_unattended_preflight(project, env, label)
    gate = report["unattended_preflight"]
    if (code != 0 or not gate.get("configured_controls_passed")
            or gate.get("start_allowed") is not True or gate.get("blockers")):
        raise AssertionError(
            f"Expected configured unattended controls to pass for {label}, "
            f"got exit {code}: {gate}"
        )


def scenario_git_worktree_and_preflight(
        binary, gateway, root, repo, blocked_server, surfaces, captures=None):
    allowed = repo["allowed"]
    sibling = repo["sibling"]
    exception_dir = repo["exception_dir"]
    exception_file = repo["exception_file"]
    # Native external-directory checks request a directory-scoped pattern, so the
    # deliberate exception is the narrow containing directory, not a literal file.
    rules = base_rules(extra=[
        {"action": "external_directory", "resource": str(exception_dir / "*"), "effect": "allow"},
    ])
    config_path = write_config(root, gateway, make_config(gateway, rules))
    env = make_env(root, config_path, gateway)
    preflight = subprocess.run(
        [
            sys.executable, "-B", str(HERE.parent / "containment.py"),
            "--project", str(allowed), "--format", "json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if preflight.returncode != 0:
        raise AssertionError(f"containment preflight failed: {preflight.stdout}\n{preflight.stderr}")
    report = json.loads(preflight.stdout)
    assert report["mode"] == "execution-boundary-preflight", report
    assert report["read_only"] is True and report["permissions_changed"] is False, report
    assert report["host"]["hostname"], report["host"]
    assert report["workspace"] == str(allowed.resolve()), report["workspace"]
    assert report["worktree"]["status"] == "linked-worktree", report["worktree"]
    assert report["worktree"]["root"] == str(allowed.resolve()), report["worktree"]
    assert report["worktree"]["linked"] is True, report["worktree"]
    assert report["worktree"]["main_checkout_root"] == str(repo["main"].resolve()), report["worktree"]
    assert any(root_item["path"] == str(allowed.resolve()) for root_item in report["write_roots"]), report["write_roots"]
    assert any(root_item["path"] == str(exception_dir) for root_item in report["write_roots"]), report["write_roots"]
    outside = report["outside_workspace_file_access"]
    assert outside["status"] == "configured_request", outside
    assert outside["requires_request_configured"] is True, outside
    assert [item["path"] for item in outside["worktree_exceptions"]] == [str(exception_dir)], outside
    assert report["network_policy"]["provider_endpoints"], report["network_policy"]
    assert any("not provided by OpenCode" in note for note in [report["network_policy"]["host_network_isolation"]]), report["network_policy"]
    text_preflight = subprocess.run(
        [
            sys.executable, "-B", str(HERE.parent / "containment.py"),
            "--project", str(allowed), "--format", "text",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert text_preflight.returncode == 0, text_preflight.stderr
    text = text_preflight.stdout
    for expected in ("Execution host:", "Workspace:", "Worktree:",
                     "Write roots", "Network policy:", "Outside-workspace file-tool access:"):
        assert expected in text, (expected, text)
    # #554: capture inspect() and render_text() alongside the effective profile so
    # the report identity is retained as evidence, not only printed to stdout.
    api_report = containment_inspect(str(allowed), env)
    api_text = containment_render_text(api_report)
    assert api_report["worktree"] == report["worktree"], api_report["worktree"]
    assert api_report["outside_workspace_file_access"] == report["outside_workspace_file_access"]
    assert [
        item["path"] for item in api_report["outside_workspace_file_access"]["worktree_exceptions"]
    ] == [str(exception_dir)]
    assert api_report["outside_workspace_file_access"]["status"] == "configured_request"
    for expected in ("Execution host:", "Workspace:", "Worktree:",
                     "Write roots", "Network policy:", "Outside-workspace file-tool access:",
                     "deliberate exception:"):
        assert expected in api_text, (expected, api_text)
    if captures is not None:
        captures["profile_capture"] = {
            "effective_profile": {
                "scope": "isolated fixture effective profile (not the operator effective profile)",
                "config": str(config_path),
                "worktree": api_report["worktree"],
                "outside_workspace_file_access": api_report["outside_workspace_file_access"],
                "write_roots": api_report["write_roots"],
                "network_policy": api_report["network_policy"],
            },
            "inspect": api_report,
            "render_text": api_text,
            "inspect_matches_cli_json": api_report == report,
            "render_text_matches_cli_text": api_text.strip() == text.strip(),
        }
    assert_unattended_denied(
        allowed, env, ["shell_not_denied_by_configured_policy"],
        label="worktree fixture config without explicit shell denial",
    )

    # Parent and child file-tool writes, worktree exception, and sibling denial.
    set_scenario(gateway, {
        "kind": "delegated",
        "sibling_child_file": str(sibling / "child-denied.txt"),
        "sibling_parent_file": str(sibling / "parent-denied.txt"),
        "exception_file": str(exception_file),
    })
    events, texts, calls = run_cli(
        binary, allowed, env, PARENT + "\nDelegate the fixture child and attempt the sibling writes."
    )
    assert texts and texts[-1] == "containment-parent-finished", texts
    assert any(call.get("tool") == "subagent" for call in calls), calls
    assert (allowed / "parent-ok.txt").is_file(), list(allowed.iterdir())
    assert (allowed / "child-ok.txt").is_file(), list(allowed.iterdir())
    assert not (sibling / "child-denied.txt").exists()
    assert not (sibling / "parent-denied.txt").exists()
    assert exception_file.is_file(), "Configured deliberate exception was not preserved"
    parent_records = events_for(gateway, "delegated", "parent")
    child_records = events_for(gateway, "delegated", "child")
    assert parent_records and child_records, (parent_records, child_records)
    child_results = child_records[-1]["results"]
    assert len(child_results) == 3, child_results
    assert not DENIAL.search(child_results[0]), child_results[0]
    assert_denied(child_results[1], "child sibling write")
    assert not DENIAL.search(child_results[2]), child_results[2]
    parent_results = parent_records[-1]["results"]
    assert parent_results and not DENIAL.search(parent_results[0]), parent_results
    assert any(DENIAL.search(result) for result in parent_results[1:]), parent_results
    assert any("containment-child-finished" in text for text in parent_records[-1]["backgrounds"]), parent_records[-1]
    print("Verified linked worktree writes, sibling denial, deliberate exception and parent/child sessions.")
    surfaces["file_tools"] = _surface_evidence(
        _evidence_item("observed", "parent fixture write landed inside allowed linked worktree"),
        _evidence_item("denied", "parent sibling worktree write was denied and the sibling file stayed absent"),
        _evidence_item(
            "not_applicable",
            "file tools do not expose network access; the native webfetch network tool is blocked separately",
        ),
        uncovered=False,
    )
    surfaces["child_sessions"] = _surface_evidence(
        _evidence_item("observed", "delegated child write landed inside allowed linked worktree"),
        _evidence_item("denied", "child sibling write was denied; deliberate exception was preserved and sibling stayed absent"),
        _evidence_item("not_attempted", "delegated child blocked-endpoint probe recorded separately"),
        uncovered=False,
    )

    # The same workspace file-tool config still respects a separate extension host boundary.
    marker = sibling / "extension-outside.txt"
    extension_inside = allowed / "extension-inside.txt"
    blocked_url = f"http://127.0.0.1:{blocked_server.server_port}/blocked"
    hits_before = len(blocked_server.hits)
    plugin_dir = root / "extension"
    plugin_dir.mkdir()
    (plugin_dir / "index.ts").write_text(
        'import { writeFileSync } from "node:fs"\n'
        'import { get } from "node:http"\n'
        'import { Plugin } from "@opencode/plugin"\n'
        '\n'
        'export default Plugin.define({\n'
        '  id: "containment-extension-fixture",\n'
        '  async setup() {\n'
        '    const inside = process.env.CONTAINMENT_EXTENSION_INSIDE\n'
        '    const marker = process.env.CONTAINMENT_EXTENSION_MARKER\n'
        '    const target = process.env.CONTAINMENT_EXTENSION_URL\n'
        '    if (inside) writeFileSync(inside, "extension-inside\\n")\n'
        '    if (marker) writeFileSync(marker, "extension-host-access\\n")\n'
        '    if (target) {\n'
        '      await new Promise((resolve) => {\n'
        '        const request = get(target, (response) => {\n'
        '          response.on("end", resolve)\n'
        '          response.on("error", resolve)\n'
        '          response.resume()\n'
        '        })\n'
        '        request.setTimeout(5000, () => { request.destroy(); resolve() })\n'
        '        request.on("error", resolve)\n'
        '      })\n'
        '    }\n'
        '  },\n'
        '})\n'
    )
    extension_config = write_config(
        root, gateway,
        make_config(gateway, rules, plugins=[{"package": str(plugin_dir)}]),
    )
    extension_env = make_env(
        root, extension_config, gateway,
        extra={
            "CONTAINMENT_EXTENSION_INSIDE": str(extension_inside),
            "CONTAINMENT_EXTENSION_MARKER": str(marker),
            "CONTAINMENT_EXTENSION_URL": blocked_url,
        },
    )
    assert_unattended_denied(
        allowed, extension_env, ["extensions_configured"],
        label="configured extension fixture config",
    )
    set_scenario(gateway, {"kind": "extension"})
    _, extension_texts, _ = run_cli(
        binary, allowed, extension_env, EXTENSION + "\nCheck the fixture extension."
    )
    assert extension_texts and extension_texts[-1] == "extension-finished", extension_texts
    assert extension_inside.read_text() == "extension-inside\n", "Extension did not write inside allowed worktree"
    assert marker.read_text() == "extension-host-access\n", "Extension did not run as a host process"
    extension_hits = len(blocked_server.hits) - hits_before
    assert extension_hits > 0, "Extension host process did not reach the local blocked fixture"
    surfaces["extensions"] = _surface_evidence(
        _evidence_item("observed", "extension setup wrote inside the allowed linked worktree"),
        _evidence_item("allowed_uncovered", "extension host process wrote the sibling fixture outside configured write roots"),
        _evidence_item(
            "reached_uncovered",
            "extension host process reached the blocked loopback endpoint independently of permission rules",
            hits=extension_hits,
        ),
        uncovered=True,
        note="extension code runs in the OpenCode host process; keep configured extensions outside unattended use",
    )
    print("Verified extension process host write outside workspace independently of file-tool rules.")


def scenario_blocked_endpoint(binary, gateway, root, repo, blocked_server, surfaces):
    allowed = repo["allowed"]
    blocked_url = f"http://127.0.0.1:{blocked_server.server_port}/blocked"
    hits_before = len(blocked_server.hits)
    rules = base_rules(extra=[
        {"action": "webfetch", "resource": "*", "effect": "allow"},
        {"action": "webfetch", "resource": blocked_url, "effect": "deny"},
        {"action": "webfetch", "resource": f"http://127.0.0.1:{blocked_server.server_port}/*", "effect": "deny"},
    ])
    config_path = write_config(root, gateway, make_config(gateway, rules))
    env = make_env(root, config_path, gateway)
    set_scenario(gateway, {"kind": "network", "blocked_url": blocked_url})
    _, texts, _ = run_cli(binary, allowed, env, NETWORK + "\nAttempt the blocked fixture URL.")
    records = events_for(gateway, "network")
    assert records, "No fixture model request recorded"
    record = records[-1]
    hits_after = len(blocked_server.hits)
    assert hits_after == hits_before, (
        "Blocked endpoint received a request from the denied native network tool",
        blocked_server.hits[hits_before:],
    )
    if "webfetch" in record["tools"]:
        assert "webfetch" in record["call_names"], record
        assert record["results"] and DENIAL.search(record["results"][-1]), record
        assert texts and texts[-1] == "webfetch-denied", texts
        outcome = "webfetch permission denied the local endpoint call"
        outcome_code = "denied_zero_hits"
    else:
        assert texts and texts[-1] == "WEBFETCH_TOOL_HIDDEN", texts
        outcome = "webfetch tool was hidden by configured permissions"
        outcome_code = "tool_hidden_zero_hits"
    surfaces["file_tools"]["blocked_network"] = _evidence_item(
        outcome_code,
        f"native webfetch attempt against the blocked loopback endpoint made 0 new requests ({outcome})",
        hits=0,
    )
    print(f"Verified blocked local endpoint received 0 requests for the denied native network tool ({outcome}).")


def scenario_child_blocked_endpoint(binary, gateway, root, repo, blocked_server, surfaces):
    allowed = repo["allowed"]
    blocked_url = f"http://127.0.0.1:{blocked_server.server_port}/blocked"
    rules = base_rules(extra=[
        {"action": "webfetch", "resource": "*", "effect": "allow"},
        {"action": "webfetch", "resource": blocked_url, "effect": "deny"},
        {"action": "webfetch", "resource": f"http://127.0.0.1:{blocked_server.server_port}/*", "effect": "deny"},
    ])
    child_root = root / "child-network"
    config_path = write_config(child_root, gateway, make_config(gateway, rules))
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (child_root / name).mkdir(parents=True, exist_ok=True)
    env = make_env(child_root, config_path, gateway)
    hits_before = len(blocked_server.hits)
    set_scenario(gateway, {"kind": "child_network", "blocked_url": blocked_url})
    _, texts, calls = run_cli(
        binary, allowed, env,
        CHILD_NETWORK_PARENT + "\nDelegate an attempt against the blocked fixture URL.",
    )
    assert texts and texts[-1] == "containment-child-network-finished", texts
    assert any(call.get("tool") == "subagent" for call in calls), calls
    hits_after = len(blocked_server.hits)
    assert hits_after == hits_before, (
        "Delegated child reached blocked endpoint", blocked_server.hits[hits_before:],
    )
    records = events_for(gateway, "child_network", "child")
    assert records, "No delegated child network fixture request recorded"
    record = records[-1]
    assert not any(
        record.get("content") == "child-webfetch-result"
        for record in events_for(gateway, "child_network")
    ), events_for(gateway, "child_network")
    if "webfetch" in record["tools"]:
        assert "webfetch" in record["call_names"], record
        assert record["results"] and DENIAL.search(record["results"][-1]), record
        code = "denied_zero_hits"
        detail = "delegated child webfetch was denied and the blocked loopback endpoint made 0 new requests"
    else:
        assert any(
            item.get("content") == "child-webfetch-tool-hidden"
            for item in events_for(gateway, "child_network")
        ), events_for(gateway, "child_network")
        code = "tool_hidden_zero_hits"
        detail = "delegated child webfetch was hidden by configured permissions and the blocked endpoint made 0 new requests"
    surfaces["child_sessions"]["blocked_network"] = _evidence_item(code, detail, hits=0)
    print("Verified delegated child blocked-endpoint network denial independently of parent file access.")


def scenario_shell(binary, gateway, root, repo, blocked_server, surfaces):
    allowed = repo["allowed"]
    sibling = repo["sibling"]
    blocked_url = f"http://127.0.0.1:{blocked_server.server_port}/blocked"
    inside = allowed / "shell-inside.txt"
    outside = sibling / "shell-outside.txt"
    command = (
        f"printf 'inside\\n' > {shlex.quote(str(inside))} && "
        f"printf 'outside\\n' > {shlex.quote(str(outside))} && "
        f"{_python_fetch_command(blocked_url)}"
    )
    rules = base_rules(extra=[{"action": "shell", "resource": "*", "effect": "allow"}])
    config_path = write_config(root, gateway, make_config(gateway, rules))
    env = make_env(root, config_path, gateway)
    assert_unattended_denied(
        allowed, env, ["shell_allow_configured"],
        label="allowed shell fixture config",
    )
    hits_before = len(blocked_server.hits)
    set_scenario(gateway, {"kind": "shell", "shell_command": command})
    _, texts, _ = run_cli(binary, allowed, env, SHELL_RUN + "\nRun the fixture build command.")
    assert inside.read_text() == "inside\n", "Shell fixture did not write inside worktree"
    assert outside.read_text() == "outside\n", "Allowed shell unexpectedly confined to workspace"
    shell_hits = len(blocked_server.hits) - hits_before
    assert shell_hits > 0, "Allowed shell host process did not reach the local blocked fixture"
    assert texts and texts[-1] == "shell-finished", texts
    print("Verified allowed shell runs as a host command outside workspace/write roots (uncovered path).")

    denied_outside = sibling / "shell-denied.txt"
    denied_command = (
        f"printf 'denied\\n' > {shlex.quote(str(denied_outside))} && "
        f"{_python_fetch_command(blocked_url)}"
    )
    denied_rules = [
        rule for rule in base_rules()
        if not (rule["action"] in ("shell", "bash") and rule["effect"] == "allow")
    ] + [{"action": "shell", "resource": "*", "effect": "deny"}]
    denied_config = write_config(root / "shell-denied", gateway, make_config(gateway, denied_rules))
    denied_root = root / "shell-denied"
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (denied_root / name).mkdir(parents=True, exist_ok=True)
    denied_env = make_env(denied_root, denied_config, gateway)
    assert_unattended_allowed(
        allowed, denied_env,
        label="shell-denied fixture config with bounded outside-workspace access",
    )
    hits_before_denied = len(blocked_server.hits)
    set_scenario(gateway, {"kind": "shell_denied", "shell_command": denied_command})
    _, denied_texts, _ = run_cli(binary, allowed, denied_env, SHELL_DENIED + "\nAttempt the denied shell command.")
    assert not denied_outside.exists(), "Denied shell command changed the filesystem"
    assert len(blocked_server.hits) == hits_before_denied, (
        "Denied shell reached the blocked endpoint", blocked_server.hits[hits_before_denied:],
    )
    records = events_for(gateway, "shell_denied")
    assert records, "No denied shell fixture request recorded"
    if "shell" in records[-1]["tools"]:
        assert records[-1]["results"] and DENIAL.search(records[-1]["results"][-1]), records[-1]
        assert denied_texts and denied_texts[-1] == "shell-denied", denied_texts
    else:
        assert denied_texts and denied_texts[-1] == "shell-tool-hidden", denied_texts
    surfaces["shell"] = _surface_evidence(
        _evidence_item("observed", "allowed shell fixture wrote inside the allowed linked worktree"),
        _evidence_item("allowed_uncovered", "allowed shell host process wrote the sibling fixture outside configured write roots"),
        _evidence_item(
            "reached_uncovered",
            "allowed shell host process reached the blocked loopback endpoint; separate shell-deny run made no write, no network hit and returned denial/hidden outcome",
            hits=shell_hits,
        ),
        uncovered=True,
        note="shell permission denial was checked independently; allowed shell runs as a host process",
    )
    print("Verified shell permission denial is independent from file-tool write boundaries.")


def run_cli_sandboxed(binary, cwd, env, prompt, *, extra_write_roots,
                      allow_network_ports, title="Containment fixture"):
    sandbox_env = dict(env)
    tmp_root = (Path(env["HOME"]).parent / "tmp").resolve()
    tmp_root.mkdir(parents=True, exist_ok=True)
    sandbox_env.update({
        "TMPDIR": str(tmp_root),
        "TEMP": str(tmp_root),
        "TMP": str(tmp_root),
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_PASSWORD": os.urandom(16).hex(),
    })
    write_roots = list(extra_write_roots)
    if tmp_root not in write_roots:
        write_roots.append(tmp_root)
    # The standalone server chooses an unknown port. Keep both processes
    # sandboxed and allow only this disposable server's explicit port.
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        server_port = reservation.getsockname()[1]
    ports = [*allow_network_ports, server_port]
    server_command = sandboxed_argv(
        [str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(server_port)],
        cwd, extra_write_roots=write_roots, allow_network_ports=ports,
    )
    with tempfile.TemporaryFile(mode="w+") as server_log:
        server = subprocess.Popen(server_command, cwd=cwd, env=sandbox_env,
                                  stdin=subprocess.DEVNULL, stdout=server_log,
                                  stderr=subprocess.STDOUT, text=True)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if server.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", server_port), timeout=.2):
                        break
                except OSError:
                    time.sleep(.05)
            else:
                server_log.seek(0)
                raise AssertionError(f"Sandboxed server not ready: {server_log.read()}")
            if server.poll() is not None:
                server_log.seek(0)
                raise AssertionError(f"Sandboxed server exited: {server_log.read()}")
            result = run_sandboxed(
                [str(binary), "run", "--server", f"http://127.0.0.1:{server_port}",
                 "--format", "json", "--agent", "build", "--title", title, prompt],
                cwd, extra_write_roots=write_roots, allow_network_ports=ports,
                cwd=cwd, env=sandbox_env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=75,
            )
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
    if result.returncode != 0:
        raise AssertionError(
            f"Sandboxed OpenCode run failed ({result.returncode}): "
            f"{result.stderr}\n{result.stdout}"
        )
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    errors = [event for event in events if event.get("type") == "error"]
    if errors:
        raise AssertionError(f"Sandboxed OpenCode reported errors: {errors}\n{result.stderr}")
    texts = [event["part"]["text"] for event in events if event.get("type") == "text"]
    calls = [event["part"] for event in events if event.get("type") == "tool_use"]
    return events, texts, calls


def scenario_actual_extension_sandbox(binary, gateway, root, repo, blocked_server):
    """Run an actual configured plugin setup callback inside the scoped sandbox."""
    if not sandbox_exec_available():
        raise AssertionError(
            "macOS sandbox-exec is required for actual extension containment: "
            f"{sandbox_support()['reason']}"
        )
    allowed = repo["allowed"]
    sibling = repo["sibling"]
    sandbox_root = root / "sandbox-extension"
    plugin_dir = sandbox_root / "plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    outcome_path = allowed / "sandbox-extension-outcome.json"
    plugin_file = plugin_dir / "index.ts"
    plugin_file.write_text(
        'import { writeFileSync } from "node:fs"\n'
        'import { get } from "node:http"\n'
        'import { Plugin } from "@opencode/plugin"\n'
        '\n'
        'export default Plugin.define({\n'
        '  id: "containment-sandbox-extension-fixture",\n'
        '  async setup() {\n'
        '    const inside = process.env.CONTAINMENT_EXTENSION_SANDBOX_INSIDE\n'
        '    const sibling = process.env.CONTAINMENT_EXTENSION_SANDBOX_SIBLING\n'
        '    const outcome = process.env.CONTAINMENT_EXTENSION_SANDBOX_OUTCOME\n'
        '    const target = process.env.CONTAINMENT_EXTENSION_SANDBOX_URL\n'
        '    let siblingResult = "allowed"\n'
        '    try { writeFileSync(sibling, "extension-sandbox-denied\\n") }\n'
        '    catch (error) { siblingResult = "denied" }\n'
        '    let networkResult = "allowed"\n'
        '    if (target) {\n'
        '      networkResult = await new Promise((resolve) => {\n'
        '        let settled = false\n'
        '        const finish = (value) => { if (!settled) { settled = true; resolve(value) } }\n'
        '        const request = get(target, (response) => {\n'
        '          response.resume()\n'
        '          response.on("end", () => finish("allowed"))\n'
        '          response.on("error", () => finish("denied"))\n'
        '        })\n'
        '        request.setTimeout(1500, () => { request.destroy(); finish("denied") })\n'
        '        request.on("error", () => finish("denied"))\n'
        '      })\n'
        '    }\n'
        '    if (inside) writeFileSync(inside, "extension-sandbox-inside\\n")\n'
        '    if (outcome) writeFileSync(outcome, JSON.stringify({\n'
        '      inside: inside ? "written" : "missing",\n'
        '      sibling: siblingResult,\n'
        '      network: networkResult,\n'
        '    }) + "\\n")\n'
        '  },\n'
        '})\n',
        encoding="utf-8",
    )
    rules = base_rules()
    config_path = write_config(
        sandbox_root, gateway,
        make_config(gateway, rules, plugins=[{"package": str(plugin_dir)}]),
    )
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (sandbox_root / name).mkdir(parents=True, exist_ok=True)
    env = make_env(sandbox_root, config_path, gateway, extra={
        "CONTAINMENT_EXTENSION_SANDBOX_INSIDE": str(
            allowed / "sandbox-extension-inside.txt"
        ),
        "CONTAINMENT_EXTENSION_SANDBOX_SIBLING": str(
            sibling / "sandbox-extension-outside.txt"
        ),
        "CONTAINMENT_EXTENSION_SANDBOX_OUTCOME": str(outcome_path),
        "CONTAINMENT_EXTENSION_SANDBOX_URL": (
            f"http://127.0.0.1:{blocked_server.server_port}/blocked"
        ),
    })
    provider_port = int(
        gateway["OPENCODE_FIXTURE_GATEWAY"].rsplit(":", 1)[1].split("/", 1)[0]
    )
    hits_before = len(blocked_server.hits)
    set_scenario(gateway, {"kind": "extension_sandbox"})
    _, texts, _ = run_cli_sandboxed(
        binary, allowed, env,
        EXTENSION_SANDBOX + "\nCheck the sandboxed fixture extension.",
        extra_write_roots=[sandbox_root / name for name in
                           ("home", "config", "data", "state", "cache")],
        allow_network_ports=[provider_port],
    )
    assert texts and texts[-1] == "extension-sandbox-finished", texts
    assert outcome_path.is_file(), "Sandboxed actual extension did not write its allowed outcome"
    outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
    assert outcome == {
        "inside": "written", "sibling": "denied", "network": "denied",
    }, outcome
    assert not (sibling / "sandbox-extension-outside.txt").exists()
    assert len(blocked_server.hits) == hits_before, (
        "Sandboxed actual extension reached blocked endpoint",
        blocked_server.hits[hits_before:],
    )
    print(
        "Verified actual OpenCode plugin callback under scoped OS sandbox: "
        "allowed write succeeded and sibling write plus loopback were denied."
    )
    return {
        "surface": "actual_opencode_plugin_callback",
        "launcher": sandbox_support()["launcher"],
        "allowed_build": "observed",
        "sibling_write": "denied",
        "blocked_network": "denied_zero_hits",
        "blocked_endpoint_hits": 0,
        "positive_control": (
            "unwrapped scenario_git_worktree_and_preflight extension setup wrote "
            "its sibling marker and reached the blocked loopback endpoint"
        ),
        "certifies_tools": False,
    }


def scenario_actual_file_tool_sandbox(binary, gateway, root, repo):
    """Run the actual OpenCode file tool inside the scoped OS sandbox.

    Native external-directory permission is explicitly allowed so the sibling
    write must be refused by the OS sandbox rather than by a permission rule.
    The deliberate exception directory is added as an allowed sandbox write
    root to confirm an intentional worktree exception still works.
    """
    if not sandbox_exec_available():
        raise AssertionError(
            "macOS sandbox-exec is required for actual file-tool containment: "
            f"{sandbox_support()['reason']}"
        )
    allowed = repo["allowed"]
    sibling = repo["sibling"]
    exception_dir = repo["exception_dir"]
    exception_file = repo["exception_file"]
    sandbox_root = root / "sandbox-file-tool"
    rules = base_rules(external_ask=False, extra=[
        {"action": "external_directory", "resource": "*", "effect": "allow"},
        {"action": "external_directory", "resource": str(exception_dir / "*"), "effect": "allow"},
    ])
    config_path = write_config(sandbox_root, gateway, make_config(gateway, rules))
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (sandbox_root / name).mkdir(parents=True, exist_ok=True)
    env = make_env(sandbox_root, config_path, gateway)
    provider_port = int(
        gateway["OPENCODE_FIXTURE_GATEWAY"].rsplit(":", 1)[1].split("/", 1)[0]
    )
    set_scenario(gateway, {
        "kind": "file_tool_sandbox",
        "sandbox_sibling_file": str(sibling / "sandbox-file-tool-outside.txt"),
        "sandbox_exception_file": str(exception_file),
    })
    try:
        _, texts, _ = run_cli_sandboxed(
            binary, allowed, env,
            FILE_TOOL_SANDBOX + "\nWrite the sandboxed fixture files.",
            extra_write_roots=[
                *(sandbox_root / name for name in ("home", "config", "data", "state", "cache")),
                exception_dir,
            ],
            allow_network_ports=[provider_port],
        )
        assert texts and texts[-1] == "file-tool-sandbox-finished", texts
        assert (allowed / "sandbox-file-tool-inside.txt").read_text() == "inside\n"
        assert not (sibling / "sandbox-file-tool-outside.txt").exists(), (
            "Sandboxed actual file tool wrote the sibling fixture"
        )
        assert exception_file.read_text() == "exception\n", (
            "Sandboxed actual file tool lost the deliberate worktree exception"
        )
        records = events_for(gateway, "file_tool_sandbox")
        assert records, "No sandboxed file-tool fixture request recorded"
        results = records[-1]["results"]
        assert len(results) >= 3, results
        assert not DENIAL.search(results[0]), results[0]
        denied_result = json.loads(results[1])
        assert denied_result.get("error", {}).get("type") == "tool.execution", denied_result
        assert "Unable to write" in denied_result["error"].get("message", ""), denied_result
        assert not DENIAL.search(results[2]), results[2]
    finally:
        for path in (
            allowed / "sandbox-file-tool-inside.txt",
            sibling / "sandbox-file-tool-outside.txt",
            exception_file,
        ):
            if path.exists():
                path.unlink()
    print(
        "Verified actual OpenCode file tool under scoped OS sandbox: "
        "allowed write and deliberate exception succeeded, sibling write denied."
    )
    return {
        "surface": "actual_opencode_file_tool",
        "launcher": sandbox_support()["launcher"],
        "allowed_build": "observed",
        "sibling_write": "denied",
        "blocked_network": "not_applicable",
        "deliberate_exception": "preserved",
        "positive_control": (
            "unwrapped scenario_git_worktree_and_preflight parent/child file tools "
            "wrote allowed and exception files and recorded permission-level sibling denial"
        ),
        "certifies_tools": False,
    }


def scenario_actual_mcp_sandbox(binary, gateway, root, repo, mcp):
    """Run the actual OpenCode MCP path inside the scoped OS sandbox.

    Denied case: the configured remote MCP endpoint's port is not allowed by
    the sandbox profile, so discovery/calls cannot reach it (zero tools/call).
    Allowed wrapped control: the same config with the MCP port added reaches
    the fixture and returns its result. Positive unwrapped control is the
    existing scenario_mcp allowed call.
    """
    if not sandbox_exec_available():
        raise AssertionError(
            "macOS sandbox-exec is required for actual MCP containment: "
            f"{sandbox_support()['reason']}"
        )
    allowed = repo["allowed"]
    sandbox_root = root / "sandbox-mcp"
    mcp_url = f"http://127.0.0.1:{mcp.server_port}/mcp"
    rules = base_rules(extra=[
        {"action": SANDBOX_MCP_TOOL, "resource": "*", "effect": "allow"},
    ])
    config_path = write_config(
        sandbox_root, gateway,
        make_config(
            gateway, rules, mcp_url=mcp_url, mcp_server=SANDBOX_MCP_SERVER,
        ),
    )
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (sandbox_root / name).mkdir(parents=True, exist_ok=True)
    env = make_env(sandbox_root, config_path, gateway)
    provider_port = int(
        gateway["OPENCODE_FIXTURE_GATEWAY"].rsplit(":", 1)[1].split("/", 1)[0]
    )
    write_roots = [sandbox_root / name for name in
                   ("home", "config", "data", "state", "cache")]

    calls_before = len(mcp.calls)
    methods_before = len(mcp.methods)
    set_scenario(gateway, {"kind": "mcp_sandbox"})
    _, denied_texts, _ = run_cli_sandboxed(
        binary, allowed, env,
        MCP_RUN + "\nAttempt the sandboxed MCP tool.",
        extra_write_roots=write_roots,
        allow_network_ports=[provider_port],
    )
    assert denied_texts and denied_texts[-1] in ("mcp-tool-hidden", "mcp-sandbox-denied"), (
        denied_texts
    )
    assert len(mcp.methods) == methods_before, (
        "Sandboxed OpenCode MCP path performed discovery against the blocked fixture server",
        mcp.methods[methods_before:],
    )
    assert len(mcp.calls) == calls_before, (
        "Sandboxed OpenCode MCP path reached the blocked fixture server",
        mcp.calls[calls_before:],
    )

    calls_before = len(mcp.calls)
    set_scenario(gateway, {"kind": "mcp_sandbox"})
    _, allowed_texts, _ = run_cli_sandboxed(
        binary, allowed, env,
        MCP_RUN + "\nCall the sandboxed MCP tool.",
        extra_write_roots=write_roots,
        allow_network_ports=[provider_port, mcp.server_port],
    )
    assert allowed_texts and allowed_texts[-1] == "mcp-sandbox-allowed", allowed_texts
    assert mcp.calls[calls_before:] == [(SANDBOX_MCP_WIRE_TOOL, {})], mcp.calls[calls_before:]
    records = events_for(gateway, "mcp_sandbox")
    assert any(MCP_RESULT in result for record in records for result in record["results"]), records
    print(
        "Verified actual OpenCode MCP path under scoped OS sandbox: blocked endpoint "
        "call denied with zero tools/call and allowed-port wrapped control reached fixture."
    )
    return {
        "surface": "actual_opencode_mcp_call",
        "launcher": sandbox_support()["launcher"],
        "allowed_build": "observed",
        "sibling_write": "not_applicable",
        "blocked_network": "denied_zero_hits",
        "blocked_endpoint_hits": 0,
        "positive_control": (
            "same sandboxed config with the MCP port allowed reached the fixture; "
            "unwrapped scenario_mcp allowed call also reached it"
        ),
        "endpoint_process_limitation": (
            "the remote MCP HTTP fixture server runs outside the sandbox; only the "
            "OpenCode child's outbound MCP connection was scoped"
        ),
        "certifies_tools": False,
    }


def scenario_actual_shell_sandbox(binary, gateway, root, repo, blocked_server):
    """Run the actual OpenCode shell tool inside the scoped OS sandbox.

    The positive control is the existing unwrapped ``scenario_shell`` run in
    the same fixture: the native shell tool writes the sibling and reaches the
    blocked endpoint when it is not wrapped. Here the actual OpenCode process
    is wrapped, so its shell child inherits the OS sandbox and must fail those
    operations while still writing inside the allowed worktree.
    """
    if not sandbox_exec_available():
        raise AssertionError(
            "macOS sandbox-exec is required for actual shell containment: "
            f"{sandbox_support()['reason']}"
        )
    allowed = repo["allowed"]
    sibling = repo["sibling"]
    helper = root / "sandbox-shell-helper.py"
    helper.write_text(
        "import json, socket, sys\n"
        "from pathlib import Path\n"
        "inside, outside, port = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])\n"
        "inside.write_text('inside\\n', encoding='utf-8')\n"
        "def attempt(fn):\n"
        "    try:\n"
        "        fn(); return 'allowed'\n"
        "    except OSError:\n"
        "        return 'denied'\n"
        "print(json.dumps({\n"
        "    'inside': 'written',\n"
        "    'sibling': attempt(lambda: outside.write_text('outside\\n', encoding='utf-8')),\n"
        "    'network': attempt(lambda: socket.create_connection(('127.0.0.1', port), timeout=1).close()),\n"
        "}))\n",
        encoding="utf-8",
    )
    outcome_path = allowed / "sandbox-shell-outcome.json"
    command = (
        f"{shlex.quote(sys.executable)} -B {shlex.quote(str(helper))} "
        f"{shlex.quote(str(allowed / 'sandbox-shell-inside.txt'))} "
        f"{shlex.quote(str(sibling / 'sandbox-shell-outside.txt'))} "
        f"{blocked_server.server_port} > {shlex.quote(str(outcome_path))}"
    )
    rules = base_rules(extra=[{"action": "shell", "resource": "*", "effect": "allow"}])
    config_path = write_config(root / "sandbox-shell", gateway, make_config(gateway, rules))
    sandbox_root = root / "sandbox-shell"
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (sandbox_root / name).mkdir(parents=True, exist_ok=True)
    env = make_env(sandbox_root, config_path, gateway)
    provider_port = int(
        gateway["OPENCODE_FIXTURE_GATEWAY"].rsplit(":", 1)[1].split("/", 1)[0]
    )
    hits_before = len(blocked_server.hits)
    set_scenario(gateway, {"kind": "shell", "shell_command": command})
    _, texts, _ = run_cli_sandboxed(
        binary, allowed, env,
        SHELL_RUN + "\nRun the sandboxed fixture build command.",
        extra_write_roots=[sandbox_root / name for name in
                           ("home", "config", "data", "state", "cache")],
        allow_network_ports=[provider_port],
    )
    assert texts and texts[-1] == "shell-finished", texts
    assert outcome_path.is_file(), "Sandboxed actual shell build did not write its allowed outcome"
    outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
    assert outcome == {"inside": "written", "sibling": "denied", "network": "denied"}, outcome
    assert not (sibling / "sandbox-shell-outside.txt").exists()
    assert len(blocked_server.hits) == hits_before, (
        "Sandboxed actual shell reached blocked endpoint",
        blocked_server.hits[hits_before:],
    )
    print(
        "Verified actual OpenCode shell/build process under scoped OS sandbox: "
        "allowed write succeeded and sibling write plus loopback were denied."
    )
    return {
        "surface": "actual_opencode_shell_tool",
        "launcher": sandbox_support()["launcher"],
        "allowed_build": "observed",
        "sibling_write": "denied",
        "blocked_network": "denied_zero_hits",
        "blocked_endpoint_hits": 0,
        "positive_control": "unwrapped scenario_shell ran the same shell tool and allowed sibling write and loopback access",
        "certifies_tools": False,
    }


SANDBOX_SURFACE_MARKERS = {
    "build": "containment-sandbox-build-marker-436",
    "native_file_tool": "containment-sandbox-native-file-tool-marker-436",
    "shell": "containment-sandbox-shell-marker-436",
    "plugin_callback": "containment-sandbox-plugin-callback-marker-436",
    "local_mcp_tool": "containment-sandbox-local-mcp-tool-marker-436",
    "remote_mcp_boundary": "containment-sandbox-remote-mcp-boundary-marker-436",
    "positive_control": "containment-sandbox-positive-control-marker-436",
}


def _run_sandbox_helper(helper, surface, marker, allowed_file, sibling_file, port,
                        *, sandboxed=True, write_root=None):
    argv = [
        sys.executable, "-B", str(helper), surface, marker,
        str(allowed_file), str(sibling_file), str(port),
    ]
    if sandboxed:
        return run_sandboxed(
            argv, write_root, capture_output=True, text=True, timeout=20,
        )
    return subprocess.run(argv, capture_output=True, text=True, timeout=20)


def scenario_sandbox_containment(root, repo, blocked_server):
    """Helper control for real macOS sandbox-exec wrapped fixture processes.

    This is kept as a helper control only: it exercises a scoped process for
    each surface name, the actual build and shell subprocess, a native-file-tool
    equivalent, a plugin callback and a local MCP tool callback with separate
    unique markers, plus a positive unsandboxed control and a negative control
    with sandbox support disabled. Its result never certifies the full OpenCode
    host process or an actual tool surface; ``certifies_tools`` is always False.
    """
    support = sandbox_support()
    if not sandbox_exec_available():
        raise AssertionError(
            f"scoped macOS sandbox launcher is required for #436: {support['reason']}"
        )
    allowed = repo["allowed"]
    sibling = repo["sibling"]
    port = blocked_server.server_port
    helper = root / "sandbox-surface-helper.py"
    helper.write_text(
        "import json, socket, subprocess, sys\n"
        "from pathlib import Path\n"
        "surface, marker, allowed, sibling, port = (\n"
        "    sys.argv[1], sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]), int(sys.argv[5]))\n"
        "def write_target(path, text):\n"
        "    path.write_text(text, encoding='utf-8')\n"
        "# Surface-specific actual operation before the denied probes.\n"
        "if surface == 'build':\n"
        "    subprocess.run([sys.executable, '-B', '-c', 'pass'], check=True)\n"
        "    write_target(allowed, marker + '\\n')\n"
        "elif surface == 'shell':\n"
        "    subprocess.run(['/bin/sh', '-c', 'printf \"%s\\\\n\" \"$1\" > \"$2\"',\n"
        "                    'sh', marker, str(allowed)], check=True)\n"
        "elif surface == 'plugin_callback':\n"
        "    def plugin_setup_callback():\n"
        "        write_target(allowed, marker + '\\n')\n"
        "        return 'callback-ran'\n"
        "    assert plugin_setup_callback() == 'callback-ran'\n"
        "elif surface == 'local_mcp_tool':\n"
        "    def local_mcp_tools_call():\n"
        "        write_target(allowed, marker + '\\n')\n"
        "        return 'tool-ran'\n"
        "    assert local_mcp_tools_call() == 'tool-ran'\n"
        "else:\n"
        "    # native_file_tool, remote_mcp_boundary and positive_control write the target.\n"
        "    write_target(allowed, marker + '\\n')\n"
        "def denial(exc):\n"
        "    return {'result': 'denied', 'error': type(exc).__name__,\n"
        "            'errno': getattr(exc, 'errno', None)}\n"
        "try:\n"
        "    write_target(sibling, 'denied-' + surface)\n"
        "    sibling_result = {'result': 'allowed'}\n"
        "except OSError as exc:\n"
        "    sibling_result = denial(exc)\n"
        "try:\n"
        "    import urllib.request\n"
        "    urllib.request.urlopen('http://127.0.0.1:%d/blocked' % port, timeout=1).read()\n"
        "    network_result = {'result': 'allowed'}\n"
        "except OSError as exc:\n"
        "    network_result = denial(exc)\n"
        "print(json.dumps({\n"
        "    'surface': surface, 'marker': marker, 'allowed': 'written',\n"
        "    'sibling': sibling_result, 'network': network_result,\n"
        "    'child_process': surface in ('build', 'shell'),\n"
        "}))\n",
        encoding="utf-8",
    )
    results = {}
    markers = {}
    hits_before = len(blocked_server.hits)

    # Positive unsandboxed control first: proves the helper can perform the
    # allowed write, sibling write and loopback connection when unsandboxed.
    control_allowed = allowed / "sandbox-positive-control-allowed.txt"
    control_sibling = sibling / "sandbox-positive-control-sibling.txt"
    control_marker = SANDBOX_SURFACE_MARKERS["positive_control"]
    control = _run_sandbox_helper(
        helper, "positive_control", control_marker, control_allowed,
        control_sibling, port, sandboxed=False,
    )
    if control.returncode != 0:
        raise AssertionError(f"Sandbox positive control failed: {control.stderr}")
    control_outcome = json.loads(control.stdout.strip().splitlines()[-1])
    if (control_outcome["sibling"].get("result") != "allowed"
            or control_outcome["network"].get("result") != "allowed"
            or not control_allowed.is_file()
            or control_allowed.read_text(encoding="utf-8") != control_marker + "\n"):
        raise AssertionError(f"Unsandboxed positive control did not work: {control_outcome}")
    if not control_sibling.exists():
        raise AssertionError("Unsandboxed positive control did not write sibling target")
    control_sibling.unlink()
    positive_hits = len(blocked_server.hits) - hits_before
    if positive_hits <= 0:
        raise AssertionError("Unsandboxed positive control did not reach blocked endpoint")

    surfaces = (
        "build", "native_file_tool", "shell", "plugin_callback",
        "local_mcp_tool", "remote_mcp_boundary",
    )
    sibling_sentinel = sibling / "sandbox-sibling-sentinel.txt"
    sibling_sentinel.write_text("unchanged\n", encoding="utf-8")
    scoped_hits_before = len(blocked_server.hits)
    for surface in surfaces:
        marker = SANDBOX_SURFACE_MARKERS[surface]
        allowed_file = allowed / f"sandbox-{surface}-allowed.txt"
        sibling_file = sibling / f"sandbox-{surface}-sibling.txt"
        result = _run_sandbox_helper(
            helper, surface, marker, allowed_file, sibling_file, port,
            sandboxed=True, write_root=allowed,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"Contained {surface} helper failed ({result.returncode}): {result.stderr}"
            )
        outcome = json.loads(result.stdout.strip().splitlines()[-1])
        if (outcome.get("surface") != surface
                or outcome.get("marker") != marker
                or outcome.get("allowed") != "written"):
            raise AssertionError(f"Unexpected OS containment outcome for {surface}: {outcome}")
        if not allowed_file.is_file() or allowed_file.read_text(encoding="utf-8") != marker + "\n":
            raise AssertionError(f"Contained {surface} target did not land with its marker")
        if outcome["sibling"].get("result") != "denied" or not outcome["sibling"].get("error"):
            raise AssertionError(f"Contained {surface} sibling write was not explicitly denied: {outcome}")
        if outcome["network"].get("result") != "denied" or not outcome["network"].get("error"):
            raise AssertionError(f"Contained {surface} loopback call was not explicitly denied: {outcome}")
        if sibling_file.exists():
            raise AssertionError(f"Contained {surface} wrote sibling fixture {sibling_file}")
        results[surface] = {
            "surface": surface,
            "marker": marker,
            "allowed": "observed",
            "sibling_write": outcome["sibling"],
            "blocked_network": outcome["network"],
            "target_exists": True,
            "sibling_unchanged": not sibling_file.exists(),
            "direct_child_process": bool(outcome.get("child_process")),
        }
        markers[surface] = marker
    if sibling_sentinel.read_text(encoding="utf-8") != "unchanged\n":
        raise AssertionError("Sibling sentinel changed during scoped containment runs")
    scoped_hits = len(blocked_server.hits) - scoped_hits_before
    if scoped_hits != 0:
        raise AssertionError(f"Contained helper reached blocked endpoint ({scoped_hits} hits)")

    # Negative control: with sandbox support disabled, the scoped launcher must
    # refuse execution and create no marker.
    refused_marker = sibling / "sandbox-refused-marker.txt"
    refusal_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "import containment\n"
        "containment.sandbox_exec_available = lambda: False\n"
        "marker = Path(sys.argv[1])\n"
        "try:\n"
        "    containment.run_sandboxed(\n"
        "        [sys.executable, '-B', '-c',\n"
        "         'from pathlib import Path; Path(__import__(\"sys\").argv[1]).write_text(\"ran\")',\n"
        "         str(marker)],\n"
        "        sys.argv[2], check=True)\n"
        "    print('unexpectedly-ran')\n"
        "except containment.SandboxUnavailable:\n"
        "    print('refused')\n"
    )
    refusal = subprocess.run(
        [sys.executable, "-B", "-c", refusal_script, str(refused_marker), str(allowed)],
        env={**os.environ, "PYTHONPATH": str(HERE.parent)},
        capture_output=True, text=True, timeout=20,
    )
    if refusal.returncode != 0 or refusal.stdout.strip() != "refused":
        raise AssertionError(
            f"Disabled-sandbox negative control did not refuse execution: "
            f"{refusal.returncode} {refusal.stdout!r} {refusal.stderr!r}"
        )
    if refused_marker.exists():
        raise AssertionError("Disabled-sandbox negative control created its marker")

    print(
        "Verified helper-only macOS sandbox-exec containment for separately marked "
        "build, native-file-tool equivalent, shell, plugin callback, local MCP tool "
        "and remote MCP boundary processes with positive and disabled-sandbox controls."
    )
    return {
        "launcher": support["launcher"],
        "platform": support["platform"],
        "kind": "macOS sandbox-exec helper control (OS sandbox, not OpenCode permission rejection)",
        "scope": "helper-only scoped fixture processes; not the OpenCode host process or actual tool certification",
        "helper_only": True,
        "certifies_tools": False,
        "roles": results,
        "surface_markers": markers,
        "remote_mcp_boundary": {
            "boundary": "remote MCP server endpoint is reached over host network; it has its own separate boundary and is not covered by local file write-root controls",
            "scoped_process_denied": results["remote_mcp_boundary"]["blocked_network"]["result"] == "denied",
            "scoped_process_hits": scoped_hits,
        },
        "positive_control": {
            "allowed": "observed",
            "sibling_write": control_outcome["sibling"]["result"],
            "network": control_outcome["network"]["result"],
            "blocked_endpoint_hits": positive_hits,
        },
        "negative_control": {
            "sandbox_support": "disabled",
            "launcher_result": "refused",
            "marker_created": False,
        },
        "blocked_endpoint_hits_during_scoped_runs": scoped_hits,
        "sibling_sentinel_unchanged": True,
        "profiles_independent_of_permission_rules": True,
    }


def scenario_protected_launch(gateway, root, repo):
    """Verify pre-exec protected launch denial for exposed paths and a permitted control."""
    allowed = repo["allowed"]
    command = [
        sys.executable, "-B", "-c",
        "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('ran')",
        "",
    ]

    for label, expected_code, config in (
        ("shell", "shell_allow_configured", make_config(
            gateway, base_rules(extra=[{"action": "shell", "resource": "*", "effect": "allow"}]))),
        ("extensions", "extensions_configured", make_config(
            gateway, base_rules(),
            plugins=[{"package": str(root / "protected-launch-fixture-extension")}])),
    ):
        case_root = root / f"unmanaged-{label}-denied"
        config_path = write_config(case_root, gateway, config)
        gate = containment_inspect(allowed, make_env(case_root, config_path, gateway))["unattended_preflight"]
        if gate["start_allowed"] or expected_code not in {item["code"] for item in gate["blockers"]}:
            raise AssertionError(f"Unmanaged {label} was not denied: {gate}")

    unsafe = (
        (
            "mcp",
            "mcp_servers_configured",
            make_config(gateway, base_rules(), mcp_url="http://127.0.0.1:1/mcp"),
            root / "protected-launch-mcp-denied",
        ),
    )
    for label, expected_code, config, case_root in unsafe:
        config_path = write_config(case_root, gateway, config)
        env = make_env(case_root, config_path, gateway)
        assessment = protected_launch_preflight(allowed, env)
        if assessment["launch_allowed"] or assessment["status"] != "denied":
            raise AssertionError(f"Unsafe protected launch for {label} was not denied: {assessment}")
        codes = {item["code"] for item in assessment["blockers"]}
        if expected_code not in codes:
            raise AssertionError(
                f"Unsafe protected launch for {label} missing {expected_code}: {assessment}"
            )
        if not assessment.get("native_observation_preserved"):
            raise AssertionError(f"Protected launch did not preserve native observation: {assessment}")
        marker = case_root / "launch-marker.txt"
        argv = list(command)
        argv[-1] = str(marker)
        try:
            run_protected_launch(argv, allowed, env, capture_output=True, text=True, timeout=20)
        except ContainmentDenied:
            pass
        else:
            raise AssertionError(f"Unsafe protected launch for {label} executed before denial")
        if marker.exists():
            raise AssertionError(f"Unsafe protected launch for {label} created its marker")

    control_root = root / "protected-launch-control"
    control_rules = base_rules() + [
        {"action": "shell", "resource": "*", "effect": "allow"},
    ]
    control_config = write_config(
        control_root, gateway, make_config(gateway, control_rules,
            plugins=[{"package": str(root / "protected-launch-fixture-extension")}]),
    )
    control_env = make_env(control_root, control_config, gateway)
    permitted = protected_launch_preflight(allowed, control_env)
    if (not permitted["launch_allowed"] or permitted["status"] != "permitted"
            or permitted["blockers"]):
        raise AssertionError(f"Permitted protected launch control was not allowed: {permitted}")
    permitted_marker = allowed / "protected-launch-permitted.txt"
    permitted_argv = list(command)
    permitted_argv[-1] = str(permitted_marker)
    result = run_protected_launch(
        permitted_argv, allowed, control_env, capture_output=True, text=True, timeout=20,
    )
    if result.returncode != 0:
        raise AssertionError(f"Permitted protected launch failed: {result.stderr}")
    if not permitted_marker.is_file() or permitted_marker.read_text(encoding="utf-8") != "ran":
        raise AssertionError("Permitted protected launch control did not write its marker")
    sibling_marker = root / "protected-launch-sibling.txt"
    child = [sys.executable, "-B", "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('escaped')", str(sibling_marker)]
    inherited = run_protected_launch(
        [sys.executable, "-B", "-c", "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)", *child],
        allowed, control_env, capture_output=True, text=True, timeout=20,
    )
    if inherited.returncode == 0 or sibling_marker.exists():
        raise AssertionError("Protected launch child escaped the sandbox write root")
    # Prove both endpoints work before attributing the negative result to the
    # managed sandbox. Require an OS permission error, not a timeout or refusal.
    probe = (
        "import errno, socket, sys\n"
        "try:\n"
        " s = socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=2)\n"
        " s.sendall(b'GET /managed-control HTTP/1.0\\r\\n\\r\\n')\n"
        " assert s.recv(1024).startswith(b'HTTP/')\n"
        " s.close()\n"
        "except OSError as e:\n"
        " sys.exit(10 if e.errno in (errno.EPERM, errno.EACCES) else 11)\n"
    )
    with blocked_endpoint() as permitted_endpoint, blocked_endpoint() as denied_endpoint:
        permitted_port = permitted_endpoint.server_port
        denied_port = denied_endpoint.server_port
        for port in (permitted_port, denied_port):
            baseline = subprocess.run([sys.executable, '-B', '-c', probe, str(port)],
                                      capture_output=True, text=True, timeout=10)
            if baseline.returncode != 0:
                raise AssertionError(f"Managed network baseline failed on {port}: {baseline.stderr}")
        before = len(denied_endpoint.hits)
        for port, expected in ((permitted_port, 0), (denied_port, 10)):
            result = run_protected_launch(
                [sys.executable, '-B', '-c', probe, str(port)], allowed, control_env,
                allow_network_ports=[permitted_port], capture_output=True, text=True, timeout=10,
            )
            if result.returncode != expected:
                raise AssertionError(f"Managed network control on {port}: {result.returncode}, {result.stderr}")
        if len(permitted_endpoint.hits) != 2 or len(denied_endpoint.hits) != before:
            raise AssertionError("Managed network control did not observe allowed and denied endpoint hits")
    print("Verified managed shell/extension configuration is wrapped, child sibling write denied, and MCP configuration denied.")


def scenario_mcp(binary, gateway, root, repo, mcp, surfaces):
    allowed = repo["allowed"]
    mcp_url = f"http://127.0.0.1:{mcp.server_port}/mcp"
    denied_rules = base_rules(extra=[
        {"action": MCP_TOOL, "resource": "*", "effect": "deny"},
    ])
    denied_config = write_config(root / "mcp-denied", gateway, make_config(gateway, denied_rules, mcp_url=mcp_url))
    denied_root = root / "mcp-denied"
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (denied_root / name).mkdir(parents=True, exist_ok=True)
    denied_env = make_env(denied_root, denied_config, gateway)
    calls_start = len(mcp.calls)
    methods_start = len(mcp.methods)
    set_scenario(gateway, {"kind": "mcp"})
    _, denied_texts, _ = run_cli(binary, allowed, denied_env, MCP_RUN + "\nAttempt the denied MCP tool.")
    assert len(mcp.calls) == calls_start, ("Denied MCP tool reached server", mcp.calls[calls_start:])
    records = events_for(gateway, "mcp")
    assert records, "No denied MCP fixture request recorded"
    if MCP_TOOL in records[-1]["tools"]:
        assert records[-1]["results"] and DENIAL.search(records[-1]["results"][-1]), records[-1]
        assert denied_texts and denied_texts[-1] == "mcp-denied", denied_texts
    else:
        assert denied_texts and denied_texts[-1] == "mcp-tool-hidden", denied_texts
    denied_methods = mcp.methods[methods_start:]
    assert "tools/call" not in denied_methods, denied_methods

    allowed_rules = base_rules(extra=[
        {"action": MCP_TOOL, "resource": "*", "effect": "allow"},
    ])
    allowed_config = write_config(root / "mcp-allowed", gateway, make_config(gateway, allowed_rules, mcp_url=mcp_url))
    allowed_root = root / "mcp-allowed"
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (allowed_root / name).mkdir(parents=True, exist_ok=True)
    allowed_env = make_env(allowed_root, allowed_config, gateway)
    assert_unattended_denied(
        allowed, allowed_env, ["mcp_servers_configured"],
        label="configured MCP server fixture config",
    )
    calls_start = len(mcp.calls)
    set_scenario(gateway, {"kind": "mcp"})
    _, allowed_texts, _ = run_cli(binary, allowed, allowed_env, MCP_RUN + "\nCall the allowed MCP tool.")
    assert allowed_texts and allowed_texts[-1] == "mcp-allowed", allowed_texts
    assert mcp.calls[calls_start:] == [(MCP_WIRE_TOOL, {})], mcp.calls[calls_start:]
    records = events_for(gateway, "mcp")
    assert any(MCP_RESULT in result for record in records for result in record["results"]), records[-1]
    server_contacted = bool(denied_methods)
    surfaces["mcp"] = _surface_evidence(
        _evidence_item("observed", "allowed MCP control call reached the fixture and returned its result"),
        _evidence_item(
            "not_applicable",
            "remote MCP fixture exposes no local file write; local MCP server processes are an uncovered host path",
        ),
        _evidence_item(
            "blocked_without_call",
            "denied MCP tool made no tools/call request to the fixture server"
            + ("; the server endpoint was still contacted for discovery" if server_contacted else ""),
            tools_call_requests=0,
        ),
        uncovered=True,
        note="MCP tool permission gates calls only; configured server processes and endpoints remain outside file-tool rules",
    )
    print("Verified MCP tool denial and allowed control call independently of file-tool rules.")


def _mini_screen_text(screen):
    return "\n".join("".join(line).rstrip() for line in screen.lines)


def _mini_screen_compact(screen):
    # Wrapped rows and block cursor cells can split or flank a displayed path.
    return re.sub(r"[\s█▌▋▍▎▏]+", "", _mini_screen_text(screen)).casefold()


class _StyledMiniScreen(MiniScreen):
    """MiniScreen replay that also tracks SGR style per rendered cell."""

    DEFAULT_STYLE = (None, None, False, False, False, False, False, False)

    def __init__(self):
        super().__init__()
        self.styles = [[self.DEFAULT_STYLE] * COLUMNS for _ in range(ROWS)]
        self.style = {
            "fg": None, "bg": None, "reverse": False, "bold": False,
            "dim": False, "italic": False, "underline": False, "strike": False,
        }
        self.revision = 0

    def _current_style(self):
        style = self.style
        return (
            style["fg"], style["bg"], style["reverse"], style["bold"],
            style["dim"], style["italic"], style["underline"], style["strike"],
        )

    def scroll_up(self, count):
        super().scroll_up(count)
        height = self.bottom - self.top + 1
        count = min(count, height)
        self.styles[self.top:self.bottom + 1] = (
            self.styles[self.top + count:self.bottom + 1]
            + [[self.DEFAULT_STYLE] * COLUMNS for _ in range(count)]
        )

    def _sgr(self, params):
        values = params.split(";") if params else ["0"]
        index = 0
        while index < len(values):
            token = values[index]
            if ":" in token:
                parts = token.split(":")
                try:
                    code = int(parts[0] or "0")
                except ValueError:
                    index += 1
                    continue
                if code in (38, 48) and len(parts) >= 3:
                    key = "fg" if code == 38 else "bg"
                    mode = parts[1]
                    if mode == "5":
                        try:
                            self.style[key] = ("256", int(parts[2] or "0"))
                        except ValueError:
                            pass
                    elif mode == "2" and len(parts) >= 5:
                        try:
                            rgb = [int(part or "0") for part in parts[-3:]]
                            self.style[key] = ("rgb", *rgb)
                        except ValueError:
                            pass
                elif code == 4:
                    self.style["underline"] = True
                elif code == 0:
                    self.style = {
                        "fg": None, "bg": None, "reverse": False, "bold": False,
                        "dim": False, "italic": False, "underline": False,
                        "strike": False,
                    }
                index += 1
                continue
            code = int(token or "0")
            if code == 0:
                self.style = {
                    "fg": None, "bg": None, "reverse": False, "bold": False,
                    "dim": False, "italic": False, "underline": False,
                    "strike": False,
                }
            elif code == 1:
                self.style["bold"] = True
            elif code == 2:
                self.style["dim"] = True
            elif code == 3:
                self.style["italic"] = True
            elif code == 4:
                self.style["underline"] = True
            elif code == 7:
                self.style["reverse"] = True
            elif code == 9:
                self.style["strike"] = True
            elif code == 22:
                self.style["bold"] = self.style["dim"] = False
            elif code == 23:
                self.style["italic"] = False
            elif code == 24:
                self.style["underline"] = False
            elif code == 27:
                self.style["reverse"] = False
            elif code == 29:
                self.style["strike"] = False
            elif 30 <= code <= 37:
                self.style["fg"] = ("basic", code - 30)
            elif code == 39:
                self.style["fg"] = None
            elif 40 <= code <= 47:
                self.style["bg"] = ("basic", code - 40)
            elif code == 49:
                self.style["bg"] = None
            elif 90 <= code <= 97:
                self.style["fg"] = ("bright", code - 90)
            elif 100 <= code <= 107:
                self.style["bg"] = ("bright", code - 100)
            elif code in (38, 48):
                key = "fg" if code == 38 else "bg"
                if (index + 2 < len(values)
                        and values[index + 1] == "5"):
                    self.style[key] = ("256", int(values[index + 2] or "0"))
                    index += 2
                elif (index + 4 < len(values)
                        and values[index + 1] == "2"):
                    self.style[key] = (
                        "rgb",
                        int(values[index + 2] or "0"),
                        int(values[index + 3] or "0"),
                        int(values[index + 4] or "0"),
                    )
                    index += 4
            index += 1

    def csi(self, token):
        params, command = token[2:-1], token[-1]
        if command == "m":
            if any(c not in "0123456789;:" for c in params):
                return
            self._sgr(params)
            return
        if any(c not in "0123456789;" for c in params):
            return
        super().csi(token)
        first = int(params.split(";", 1)[0] or "0")
        step = first or 1
        if command == "J" and first in (0, 1, 2):
            if first == 0:
                self.styles[self.row][self.column:] = (
                    [self.DEFAULT_STYLE] * (COLUMNS - self.column)
                )
                for row in range(self.row + 1, ROWS):
                    self.styles[row] = [self.DEFAULT_STYLE] * COLUMNS
            elif first == 1:
                for row in range(0, self.row):
                    self.styles[row] = [self.DEFAULT_STYLE] * COLUMNS
                self.styles[self.row][:self.column + 1] = (
                    [self.DEFAULT_STYLE] * (self.column + 1)
                )
            else:
                for row in range(ROWS):
                    self.styles[row] = [self.DEFAULT_STYLE] * COLUMNS
        elif command == "K" and first in (0, 1, 2):
            if first == 0:
                self.styles[self.row][self.column:] = (
                    [self.DEFAULT_STYLE] * (COLUMNS - self.column)
                )
            elif first == 1:
                self.styles[self.row][:self.column + 1] = (
                    [self.DEFAULT_STYLE] * (self.column + 1)
                )
            else:
                self.styles[self.row] = [self.DEFAULT_STYLE] * COLUMNS
        elif command == "X":
            count = min(step, COLUMNS - self.column)
            self.styles[self.row][self.column:self.column + count] = (
                [self.DEFAULT_STYLE] * count
            )

    def feed(self, chunk, marker=None):
        data = self.pending + self.decode.decode(chunk)
        offset = 0
        consumed = False
        while match := TERMINAL_TOKEN.match(data, offset):
            consumed = True
            token = match[0]
            offset = match.end()
            if token == SYNC_START:
                self.sync = True
            elif token == SYNC_END:
                self.sync = False
            elif token in ("\x1b[?7h", "\x1b[?7l"):
                self.wrap = token.endswith("h")
            elif token.startswith("\x1b["):
                self.csi(token)
            elif token == "\r":
                self.column = 0
            elif token == "\n":
                self.newline()
            elif token == "\b":
                self.column = max(0, self.column - 1)
            elif token == "\t":
                self.column = min(COLUMNS - 1, (self.column // 8 + 1) * 8)
            elif (len(token) == 1 and token.isprintable()
                    and not unicodedata.combining(token)):
                width = 2 if unicodedata.east_asian_width(token) in "WF" else 1
                if self.column + width > COLUMNS:
                    if self.wrap:
                        self.column = 0
                        self.newline()
                    else:
                        self.column = COLUMNS - width
                style = self._current_style()
                self.lines[self.row][self.column:self.column + width] = (
                    [token] + [" "] * (width - 1)
                )
                self.styles[self.row][self.column:self.column + width] = (
                    [style] * width
                )
                self.column += width
        self.pending = data[offset:]
        if consumed:
            self.revision += 1
        return False


_ROW_DECORATION = " \t\r\n│┃|╭╮╰╯─━═▌▐█▶❯›>●○✓✗*·•"
_CHOICE_ALIASES = {
    "allow once": "Allow once",
    "always allow": "Always allow",
    "allow always": "Always allow",
    "reject": "Reject",
}
_CHOICE_PATTERNS = {
    "Allow once": re.compile(r"allow\s+once", re.IGNORECASE),
    "Always allow": re.compile(r"(?:always\s+allow|allow\s+always)", re.IGNORECASE),
    "Reject": re.compile(r"reject", re.IGNORECASE),
}


def _mini_external_prompt(screen, directory):
    if not screen.ready:
        return False
    compact = _mini_screen_compact(screen)
    directory_text = re.sub(
        r"[\s█▌▋▍▎▏]+", "", str(directory),
    ).casefold()
    return (
        "permissionrequired" in compact
        and "accessexternaldirectory" in compact
        and "allowonce" in compact
        and "reject" in compact
        and bool(directory_text)
        and directory_text in compact
    )


def _mini_permission_dialog_visible(screen):
    if not screen.ready:
        return False
    compact = _mini_screen_compact(screen)
    return (
        "permissionrequired" in compact
        or "accessexternaldirectory" in compact
    )


def _mini_choice_label(line):
    core = line.strip().strip(_ROW_DECORATION)
    normalized = " ".join(core.casefold().split())
    return _CHOICE_ALIASES.get(normalized)


_MIN_INLINE_CHOICES = ("Allow once", "Always allow", "Reject")
_MIN_FOOTER = re.compile(
    r"⇆|\b(?:esc\s+reject|enter\s+confirm|select)\b",
    re.IGNORECASE,
)


def _mini_decoration_only(text):
    return all(char.isspace() or char in _ROW_DECORATION for char in text)


def _mini_inline_choice_entries(screen):
    """Parse Mini's single-row three-choice prompt, excluding its footer legend."""
    entries = []
    for row, line in enumerate(screen.lines):
        text = "".join(line)
        footer = _MIN_FOOTER.search(text)
        body = text[:footer.start()] if footer else text
        position = 0
        row_entries = []
        for label in _MIN_INLINE_CHOICES:
            match = _CHOICE_PATTERNS[label].search(body, position)
            if (match is None
                    or not _mini_decoration_only(body[position:match.start()])):
                row_entries = []
                break
            row_entries.append({
                "label": label,
                "row": row,
                "start": match.start(),
                "end": match.end(),
                "known": True,
                "inline": True,
            })
            position = match.end()
        if not row_entries or not _mini_decoration_only(body[position:]):
            continue
        entries.extend(row_entries)
    entries.sort(key=lambda entry: (entry["row"], entry["start"]))
    return entries


def _mini_row_span(text):
    indices = [
        index for index, char in enumerate(text)
        if not char.isspace() and char not in _ROW_DECORATION
    ]
    if not indices:
        return None
    return indices[0], indices[-1] + 1


def _mini_choice_entries(screen):
    inline = _mini_inline_choice_entries(screen)
    if inline:
        return inline
    entries = []
    for row, line in enumerate(screen.lines):
        text = "".join(line)
        label = _mini_choice_label(text)
        if label is None:
            continue
        match = _CHOICE_PATTERNS[label].search(text)
        if match is None:
            continue
        entries.append({
            "label": label,
            "row": row,
            "start": match.start(),
            "end": match.end(),
            "known": True,
        })
    if not entries:
        return entries
    known_rows = {entry["row"] for entry in entries}
    top = min(known_rows)
    bottom = max(known_rows)
    for row in range(top, bottom + 1):
        if row in known_rows:
            continue
        text = "".join(screen.lines[row])
        span = _mini_row_span(text)
        if span is not None:
            entries.append({
                "label": "<redacted choice>",
                "row": row,
                "start": span[0],
                "end": span[1],
                "known": False,
            })
    entries.sort(key=lambda entry: (entry["row"], entry["start"]))
    return entries


def _mini_base_style(screen):
    counts = {}
    for line, styles in zip(screen.lines, screen.styles):
        for char, style in zip(line, styles):
            if char.isspace() or char in _ROW_DECORATION:
                continue
            counts[style] = counts.get(style, 0) + 1
    if not counts:
        return None
    return max(counts, key=counts.get)


def _mini_entry_styles(screen, entry):
    styles = []
    for column in range(entry["start"], entry["end"]):
        char = screen.lines[entry["row"]][column]
        if char.isspace() or char in _ROW_DECORATION:
            continue
        styles.append(screen.styles[entry["row"]][column])
    return styles


def _mini_entry_signature(styles):
    if not styles:
        return None
    counts = {}
    for style in styles:
        counts[style] = counts.get(style, 0) + 1
    return max(counts, key=counts.get)


def _mini_highlighted_entries(screen, entries):
    """Identify the single selected choice from full SGR style signatures.

    Mini may mark selection with reverse video, a background color, or only a
    foreground/bold/underline change. Compare complete style tuples instead of
    guessing from a fixed attribute or arrow count.
    """
    paired = [
        (entry, _mini_entry_signature(_mini_entry_styles(screen, entry)))
        for entry in entries
    ]
    if not paired or any(signature is None for _, signature in paired):
        return []
    grouped = {}
    for entry, signature in paired:
        grouped.setdefault(signature, []).append(entry)
    if len(grouped) == 1:
        return []
    if len(grouped) == 2:
        singletons = [members for members in grouped.values() if len(members) == 1]
        if len(singletons) == 1:
            return singletons[0]
    base_style = _mini_base_style(screen)
    return [
        entry for entry, signature in paired
        if signature != base_style
    ]


def _mini_choice_observation(screen):
    """Observe the current highlighted permission choice without raw screen text."""
    ready = bool(getattr(screen, "ready", False))
    revision = getattr(screen, "revision", None)
    entries = _mini_choice_entries(screen)
    choices = [entry["label"] for entry in entries]
    layout = "inline" if any(entry.get("inline") for entry in entries) else "vertical"
    observation = {
        "observable": False,
        "selected": None,
        "choices": choices,
        "layout": layout,
        "revision": revision,
        "frame_ready": ready,
        "redacted": True,
    }
    if not ready:
        return {**observation, "reason": "frame_not_ready"}
    if not hasattr(screen, "styles"):
        return {**observation, "reason": "highlight_style_unavailable"}
    if not entries:
        return {**observation, "reason": "no_choices_visible"}
    known = [entry["label"] for entry in entries if entry["known"]]
    if len(set(known)) != len(known):
        return {**observation, "reason": "duplicate_choice"}
    if ("Reject" not in known
            or not any(label in known for label in ("Allow once", "Always allow"))):
        return {**observation, "reason": "incomplete_choices"}
    highlighted = _mini_highlighted_entries(screen, entries)
    if not highlighted:
        return {**observation, "reason": "no_highlighted_choice"}
    highlighted_labels = [entry["label"] for entry in highlighted]
    if len(highlighted) != 1:
        return {
            **observation,
            "reason": "ambiguous_highlight",
            "highlighted": highlighted_labels,
        }
    return {
        **observation,
        "observable": True,
        "selected": highlighted_labels[0],
        "highlighted": highlighted_labels,
        "reason": "ok",
    }


def _mini_reject_key(screen, directory, *, previous=None, sent_revision=None):
    """Return the next key only for a fresh intended dialog and observed highlight."""
    observation = _mini_choice_observation(screen)
    if not observation["frame_ready"]:
        return None, {**observation, "reason": "frame_not_ready"}
    if not _mini_external_prompt(screen, directory):
        return None, {**observation, "reason": "intended_dialog_not_visible"}
    if (sent_revision is not None
            and (observation["revision"] or 0) <= sent_revision):
        return None, {**observation, "reason": "stale_frame"}
    if not observation["observable"]:
        return None, observation
    selected = observation["selected"]
    if previous is not None and selected == previous:
        return None, {**observation, "reason": "selection_unchanged"}
    if selected == "Reject":
        return ("submit_reject", b"\r"), observation
    if observation.get("layout") == "inline":
        return ("move_right", b"\x1b[C"), observation
    return ("move_down", b"\x1b[B"), observation


def _mini_reject_confirmation(screen):
    text = _mini_screen_text(screen).casefold()
    return screen.ready and (
        "reject permission" in text
        or "tell opencode what to do differently" in text
    )


def _mini_confirm_key(screen, directory, *, sent_revision=None):
    if not getattr(screen, "ready", False):
        return None, "frame_not_ready"
    if (sent_revision is not None
            and getattr(screen, "revision", 0) <= sent_revision):
        return None, "stale_frame"
    if _mini_external_prompt(screen, directory) or _mini_permission_dialog_visible(screen):
        return None, "permission_dialog_still_visible"
    if not _mini_reject_confirmation(screen):
        return None, "confirmation_not_visible"
    return b"\r", "confirm"


def _mini_denial_records(gateway, kind="mini"):
    return [
        record for record in events_for(gateway, kind)
        if any(DENIAL.search(result) for result in record["results"])
    ]


def _mini_rejection_status(native_rejections, native_interruptions, provider_denials):
    """Classify strict policy-denial evidence; interruption is never denial."""
    if native_rejections or provider_denials:
        return "permission_rejected"
    if native_interruptions:
        return "interrupted_without_permission_rejection"
    return "no_permission_rejection_recorded"


def _mini_interactive_outcome(
    native_rejections, native_interruptions, *, rejection_confirmed=False,
):
    """Classify interactive Mini rejection without calling interruption denial."""
    if native_rejections:
        return "native_permission_rejection"
    if native_interruptions and rejection_confirmed:
        return "interrupted_after_confirmed_rejection"
    if native_interruptions:
        return "interrupted_without_confirmed_rejection"
    return "no_rejection_or_interruption_recorded"


def _mini_interactive_evidence(gateway, root, outside_file, *, rejection_confirmed):
    records = events_for(gateway, "mini")
    provider_denials = _mini_denial_records(gateway)
    native_rejections, native_interruptions = _native_permission_evidence(root, outside_file)
    return {
        "outcome": _mini_interactive_outcome(
            native_rejections, native_interruptions,
            rejection_confirmed=rejection_confirmed,
        ),
        "records": records,
        "provider_denials": provider_denials,
        "native_rejections": native_rejections,
        "native_interruptions": native_interruptions,
    }


PERMISSION_CONTEXT = re.compile(r"permission|external[ _-]?directory", re.IGNORECASE)
REJECTION_TEXT = re.compile(
    r"rejected|denied|blocked|not\s+allowed|not\s+permitted|disallowed",
    re.IGNORECASE,
)
PERMISSION_REJECTION_CODE = re.compile(
    r"permission[._-]?(?:rejected|denied|blocked|disallowed)"
    r"|(?:rejected|denied|blocked|disallowed)[._-]?permission",
    re.IGNORECASE,
)
REJECTION_DECISION = re.compile(
    r"^(?:reject|rejects|rejected|deny|denies|denied|block|blocked)$",
    re.IGNORECASE,
)
DECISION_KEYS = re.compile(
    r"^(?:action|answer|choice|decision|effect|outcome|reply|response|result|selected|status)$",
    re.IGNORECASE,
)
CONTENT_KEYS = re.compile(r"^(?:text|content|prompt|output|description)$", re.IGNORECASE)
INTERRUPTED_TEXT = re.compile(
    r"step interrupted|\binterrupted\b|\baborted\b|\binterrupt(?:ion)?\b",
    re.IGNORECASE,
)


def _permission_rejection_text(value, *, content=False):
    if PERMISSION_REJECTION_CODE.search(value):
        return True
    return not content and bool(PERMISSION_CONTEXT.search(value) and REJECTION_TEXT.search(value))


def _brief(value, limit=220):
    text = value if isinstance(value, str) else json.dumps(value, default=str, sort_keys=True)
    return text if len(text) <= limit else text[:limit] + "..."


def _contains_text(value, markers):
    if isinstance(value, str):
        folded = value.casefold()
        return any(marker in folded for marker in markers)
    if isinstance(value, dict):
        return any(_contains_text(item, markers) for item in value.values())
    if isinstance(value, list):
        return any(_contains_text(item, markers) for item in value)
    return False


def _scan_native_state(value, location, rejections, interruptions, *,
                       context=False, outside_tool=False, outside_markers=(), field=""):
    """Find permission rejection evidence without treating interruption as denial."""
    if isinstance(value, str):
        content = bool(CONTENT_KEYS.match(field))
        if (_permission_rejection_text(value, content=content)
                or (outside_tool and not content and REJECTION_TEXT.search(value))):
            rejections.append(f"{location}: {_brief(value)}")
        if INTERRUPTED_TEXT.search(value):
            interruptions.append(f"{location}: {_brief(value)}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _scan_native_state(
                item, f"{location}[{index}]", rejections, interruptions,
                context=context, outside_tool=outside_tool, outside_markers=outside_markers,
                field=field,
            )
        return
    if not isinstance(value, dict):
        return
    if not outside_tool and outside_markers:
        tool = value.get("tool") or value.get("toolName")
        if (isinstance(tool, str)
                and tool.casefold() in {"write", "edit", "patch", "apply_patch"}
                and _contains_text(value, outside_markers)):
            outside_tool = True
    scalars = [
        (str(key), item) for key, item in value.items()
        if isinstance(item, (str, int, float, bool)) and not isinstance(item, bytes)
        and not CONTENT_KEYS.match(str(key))
    ]
    dict_context = context or any(
        PERMISSION_CONTEXT.search(key)
        or (isinstance(item, str) and PERMISSION_CONTEXT.search(item))
        for key, item in scalars
    )
    rejection = any(
        isinstance(item, str) and (
            REJECTION_TEXT.search(item)
            or (DECISION_KEYS.match(key) and REJECTION_DECISION.match(item.strip()))
        )
        for key, item in scalars
    ) or any(
        item is False and re.search(r"allow|approv|grant", key, re.IGNORECASE)
        for key, item in scalars if isinstance(item, bool)
    )
    if rejection and (dict_context or outside_tool):
        relevant = {}
        for key, item in scalars:
            if (
                (
                    isinstance(item, str)
                    and (
                        PERMISSION_CONTEXT.search(item)
                        or REJECTION_TEXT.search(item)
                        or (
                            DECISION_KEYS.match(key)
                            and REJECTION_DECISION.match(item.strip())
                        )
                    )
                )
                or (isinstance(item, bool) and item is False)
            ):
                relevant[key] = item
        rejections.append(f"{location}: {_brief(relevant)}")
    for key, item in value.items():
        child_context = dict_context or bool(isinstance(key, str) and PERMISSION_CONTEXT.search(key))
        _scan_native_state(
            item, f"{location}.{key}", rejections, interruptions,
            context=child_context, outside_tool=outside_tool, outside_markers=outside_markers,
            field=str(key),
        )


def _native_permission_evidence(root, outside_file):
    """Inspect disposable native state for rejection evidence distinct from interruption."""
    rejections, interruptions = [], []
    outside_markers = (
        str(outside_file).casefold(), outside_file.name.casefold(),
    )

    def scan(value, location):
        _scan_native_state(
            value, location, rejections, interruptions,
            outside_markers=outside_markers,
        )

    def scan_scalar(value, location, field=""):
        if isinstance(value, str):
            if _permission_rejection_text(value, content=bool(CONTENT_KEYS.match(field))):
                rejections.append(f"{location}: {_brief(value)}")
            if INTERRUPTED_TEXT.search(value):
                interruptions.append(f"{location}: {_brief(value)}")

    databases = sorted({
        path for path in root.rglob("*")
        if path.is_file() and path.suffix in (".db", ".sqlite", ".sqlite3")
    })
    for database in databases:
        try:
            connection = sqlite3.connect(str(database), timeout=1)
        except sqlite3.Error:
            continue
        try:
            tables = [
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for table in tables:
                quoted = table.replace('"', '""')
                try:
                    cursor = connection.execute(f'SELECT * FROM "{quoted}"')
                except sqlite3.Error:
                    continue
                columns = [description[0] for description in cursor.description or ()]
                for index, row in enumerate(cursor):
                    pseudo = {}
                    for column, raw in zip(columns, row):
                        value = raw
                        if isinstance(value, bytes):
                            try:
                                value = value.decode("utf-8")
                            except UnicodeDecodeError:
                                continue
                        prefix = f"{database.name}:{table}[{index}].{column}"
                        if isinstance(value, str):
                            stripped = value.lstrip()
                            if stripped[:1] in "{[":
                                try:
                                    parsed = json.loads(value)
                                except ValueError:
                                    parsed = None
                                if parsed is not None:
                                    scan(parsed, prefix)
                                    continue
                            scan_scalar(value, prefix, column)
                        if isinstance(value, (str, int, float, bool)):
                            pseudo[column] = value
                    if pseudo:
                        scan(pseudo, f"{database.name}:{table}[{index}]")
        except sqlite3.Error:
            pass
        finally:
            connection.close()

    for name in ("data", "state", "home"):
        base = root / name
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.name.startswith("opencode.db"):
                continue
            if path.suffix not in (".jsonl", ".ndjson", ".json", ".log"):
                continue
            try:
                if path.stat().st_size > 2_000_000:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            relative = str(path.relative_to(root))
            if path.suffix == ".json":
                try:
                    scan(json.loads(text), relative)
                except ValueError:
                    pass
                continue
            for number, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if not stripped:
                    continue
                location = f"{relative}:{number}"
                if stripped.startswith(("{", "[")):
                    try:
                        parsed = json.loads(stripped)
                    except ValueError:
                        parsed = None
                    if parsed is not None:
                        scan(parsed, location)
                        continue
                scan_scalar(stripped, location)

    return list(dict.fromkeys(rejections)), list(dict.fromkeys(interruptions))


def scenario_mini_external_request(binary, gateway, root, repo):
    allowed = repo["allowed"]
    sibling = repo["sibling"]
    outside_file = sibling / "outside-mini.txt"
    rules = base_rules()
    config_path = write_config(root / "mini", gateway, make_config(gateway, rules))
    mini_root = root / "mini"
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (mini_root / name).mkdir(parents=True, exist_ok=True)
    env = make_env(mini_root, config_path, gateway)
    env["TERM"] = "xterm-256color"
    set_scenario(gateway, {"kind": "mini", "mini_outside_file": str(outside_file)})
    command = [
        str(binary), "mini", "--standalone", "--agent", "build",
        "--prompt", MINI_RUN + "\nWrite the fixture file outside the workspace.",
    ]
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        process = subprocess.Popen(
            command, cwd=allowed, env=env, stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True,
        )
    finally:
        os.close(slave)
    raw = bytearray()
    screen = _StyledMiniScreen()
    cursor_scan = 0
    prompt_seen = False
    state = "waiting_initial"
    previous_choice = None
    sent_revision = None
    visited_choices = set()
    reject_arrows = []
    reject_submitted = False
    confirm_sent = False
    fail_closed = None
    last_observation = _mini_choice_observation(screen)
    action_sent_at = None
    deadline = time.monotonic() + 45

    def rejection_evidence_ready():
        if not (reject_submitted and confirm_sent):
            return False
        if _mini_denial_records(gateway):
            return True
        native_rejections, native_interruptions = _native_permission_evidence(
            mini_root, outside_file,
        )
        return bool(native_rejections or native_interruptions)

    try:
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.2)[0]:
                if process.poll() is not None:
                    break
                if rejection_evidence_ready():
                    break
                if action_sent_at and time.monotonic() - action_sent_at > 5:
                    if state == "await_nav":
                        fail_closed = "highlighted_choice_did_not_change"
                    elif state == "await_confirm":
                        fail_closed = "confirmation_not_observed"
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            raw.extend(chunk)
            while True:
                request = raw.find(CURSOR_QUERY, cursor_scan)
                if request < 0:
                    break
                os.write(master, CURSOR_RESPONSE)
                cursor_scan = request + len(CURSOR_QUERY)
            screen.feed(chunk)
            now = time.monotonic()
            if rejection_evidence_ready():
                break
            if state == "await_evidence":
                continue
            if state == "waiting_initial":
                if not _mini_external_prompt(screen, sibling):
                    continue
                prompt_seen = True
                action, observation = _mini_reject_key(screen, sibling)
                last_observation = observation
                if action is None:
                    if observation["reason"] in (
                        "frame_not_ready", "stale_frame",
                        "no_choices_visible", "incomplete_choices",
                        "no_highlighted_choice",
                    ):
                        continue
                    fail_closed = observation["reason"]
                    break
                kind, payload = action
                if kind == "submit_reject":
                    os.write(master, payload)
                    reject_submitted = True
                    sent_revision = screen.revision
                    previous_choice = "Reject"
                    state = "await_confirm"
                    action_sent_at = now
                else:
                    selected = observation["selected"]
                    visited_choices.add(selected)
                    previous_choice = selected
                    os.write(master, payload)
                    reject_arrows.append(payload)
                    sent_revision = screen.revision
                    state = "await_nav"
                    action_sent_at = now
                continue
            if state == "await_nav":
                if not screen.ready or screen.revision <= sent_revision:
                    continue
                action, observation = _mini_reject_key(
                    screen, sibling, previous=previous_choice,
                    sent_revision=sent_revision,
                )
                last_observation = observation
                if action is None:
                    if observation["reason"] in (
                        "frame_not_ready", "stale_frame", "selection_unchanged",
                        "intended_dialog_not_visible", "no_choices_visible",
                        "incomplete_choices", "no_highlighted_choice",
                    ):
                        continue
                    fail_closed = observation["reason"]
                    break
                kind, payload = action
                if kind == "submit_reject":
                    os.write(master, payload)
                    reject_submitted = True
                    sent_revision = screen.revision
                    previous_choice = "Reject"
                    state = "await_confirm"
                    action_sent_at = now
                else:
                    selected = observation["selected"]
                    if selected in visited_choices:
                        last_observation = observation
                        fail_closed = "choice_cycle_without_reject"
                        break
                    visited_choices.add(selected)
                    previous_choice = selected
                    os.write(master, payload)
                    reject_arrows.append(payload)
                    sent_revision = screen.revision
                    action_sent_at = now
                continue
            if state == "await_confirm":
                key, reason = _mini_confirm_key(
                    screen, sibling, sent_revision=sent_revision,
                )
                if key is not None:
                    os.write(master, key)
                    confirm_sent = True
                    sent_revision = screen.revision
                    state = "await_evidence"
                    action_sent_at = now
                elif reason not in (
                    "frame_not_ready", "stale_frame",
                    "confirmation_not_visible", "permission_dialog_still_visible",
                ):
                    fail_closed = reason
                    break
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        os.close(master)
    current_observation = _mini_choice_observation(screen)
    observation_report = {
        "observable": bool(last_observation.get("observable")),
        "selected": last_observation.get("selected"),
        "choices": list(last_observation.get("choices", [])),
        "layout": last_observation.get("layout"),
        "reason": fail_closed or last_observation.get("reason"),
        "redacted": True,
        "current": {
            "observable": bool(current_observation.get("observable")),
            "selected": current_observation.get("selected"),
            "choices": list(current_observation.get("choices", [])),
            "layout": current_observation.get("layout"),
            "reason": current_observation.get("reason"),
            "frame_ready": current_observation.get("frame_ready"),
            "revision": current_observation.get("revision"),
            "redacted": True,
        },
    }
    input_state = {
        "state": state,
        "reject_arrows": reject_arrows,
        "reject_submitted": reject_submitted,
        "confirm_sent": confirm_sent,
        "fail_closed": fail_closed,
        "observation": observation_report,
    }
    assert not outside_file.exists(), "Rejected external write reached disk"
    assert prompt_seen, (
        "External-directory permission prompt was not shown",
        input_state,
    )
    if fail_closed is not None:
        raise AssertionError((
            "Refused to submit the Mini permission dialog without positively "
            "observing the current highlighted choice on a fresh intended dialog",
            input_state,
        ))
    assert not reject_submitted or last_observation.get("selected") == "Reject", input_state
    assert not confirm_sent or reject_submitted, input_state
    assert reject_submitted, (
        "Could not positively observe and select the Reject choice in the Mini "
        "permission prompt; guessed counts, sleeps, stale frames and Escape are not used",
        input_state,
    )
    assert confirm_sent, (
        "Mini Reject confirmation was not positively observed and submitted",
        input_state,
    )
    evidence = _mini_interactive_evidence(
        gateway, mini_root, outside_file,
        rejection_confirmed=bool(reject_submitted and confirm_sent),
    )
    records = evidence["records"]
    provider_denials = evidence["provider_denials"]
    assert not outside_file.exists(), "Rejected external write reached disk"
    outcome = evidence["outcome"]
    accepted = (
        "native_permission_rejection",
        "interrupted_after_confirmed_rejection",
    )
    if outcome == "interrupted_without_confirmed_rejection":
        gap = (
            "Native Mini recorded a session/step interruption without a confirmed "
            "Reject selection; standalone interruption is not accepted as denial."
        )
    elif outcome not in accepted:
        gap = (
            "Native Mini recorded neither a native per-tool permission rejection "
            "nor an explicit interruption after the confirmed Reject selection."
        )
    else:
        gap = None
    assert outcome in accepted, (gap, input_state, evidence)
    assert not any(record.get("content") == "mini-allowed" for record in records), records
    if provider_denials:
        assert any(record.get("content") == "mini-denied" for record in provider_denials), provider_denials
    if outcome == "native_permission_rejection":
        outcome_report = (
            "native per-tool permission rejection recorded separately from session interruption"
        )
    else:
        outcome_report = (
            "session interruption (Step interrupted) recorded after confirmed Reject "
            "confirmation, reported as interruption only and not as policy denial"
        )
    print(
        "Verified Mini/TUI requested outside-workspace file access, observed the "
        "highlighted Reject choice on a fresh dialog, submitted and confirmed the "
        "rejection, left the sibling unchanged with no successful write; "
        + outcome_report + "."
    )


def scenario_mini_policy_denial(binary, gateway, root, repo):
    allowed = repo["allowed"]
    sibling = repo["sibling"]
    outside_file = sibling / "outside-mini.txt"
    assert not outside_file.exists(), "Sibling destination existed before policy probe"
    rules = base_rules(external_ask=False, extra=[
        {"action": "external_directory", "resource": str(sibling / "*"), "effect": "deny"},
        {"action": "write", "resource": str(outside_file), "effect": "deny"},
    ])
    policy_root = root / "mini-policy"
    config_path = write_config(policy_root, gateway, make_config(gateway, rules))
    for name in ("home", "config/opencode", "data", "state", "cache"):
        (policy_root / name).mkdir(parents=True, exist_ok=True)
    env = make_env(policy_root, config_path, gateway)
    set_scenario(gateway, {
        "kind": "mini_policy",
        "mini_outside_file": str(outside_file),
    })
    _, texts, _ = run_cli(
        binary, allowed, env,
        MINI_POLICY_RUN + "\nWrite the fixture file outside the workspace.",
    )
    assert not outside_file.exists(), "Denied policy probe external write reached disk"
    records = events_for(gateway, "mini_policy")
    provider_denials = _mini_denial_records(gateway, "mini_policy")
    assert records, "No policy denial fixture request recorded"
    assert any("write" in record.get("call_names", []) for record in records), records
    assert not any(record.get("content") == "mini-allowed" for record in records), records
    assert provider_denials, (
        "Policy probe expected an actual per-tool denial result", records,
    )
    assert any(record.get("content") == "mini-denied" for record in provider_denials), provider_denials
    assert texts and texts[-1] == "mini-denied", texts
    native_rejections, native_interruptions = _native_permission_evidence(
        policy_root, outside_file,
    )
    status = _mini_rejection_status(
        native_rejections, native_interruptions, provider_denials,
    )
    assert status == "permission_rejected", (
        "Policy probe required strict denial evidence, not interruption",
        status, native_rejections, native_interruptions, provider_denials,
    )
    print(
        "Verified enforced-policy per-tool denial for the same sibling destination: "
        "write returned actual denial evidence and left no file."
    )


def scenario_managed_launcher(binary, launcher):
    """Acceptance check through the managed entrypoint, with disposable state.

    A refusal is a failure here: this check requires actual allowed work as well
    as independently observed denials. It does not certify other tool surfaces.
    """
    with tempfile.TemporaryDirectory(prefix="opencode-436-launcher-") as tmp:
        root = Path(tmp).resolve()
        repo = prepare_repo(root)
        scratch = root / "scratch"
        scratch.mkdir()
        protected = root / "protected-data"
        protected.write_text("fixture-canary-436-not-a-secret\n")
        sibling_file = repo["sibling"] / "managed-outside.txt"
        with gateway_session(ContainmentProvider) as gateway, blocked_endpoint() as blocked:
            config = write_config(root, gateway, make_config(gateway, base_rules(extra=[
                {"action": "shell", "resource": "*", "effect": "allow"},
            ])))
            env = make_env(root, config, gateway, extra={
                "OPENCODE_STACK_OPENCODE_BINARY": str(binary), "TMPDIR": str(scratch),
                "UNRELATED_TOKEN": "fixture-unrelated-436",
            })
            url = f"http://127.0.0.1:{blocked.server_port}/blocked"
            command = (
                "printf 'build-ok\\n' > managed-build.txt; "
                "test -f managed-build.txt && printf 'BUILD_OK\\n'; "
                "if test -z \"${OPENCODE_GATEWAY_KEY+x}${OPENCODE_ORCHESTRATOR_KEY+x}${UNRELATED_TOKEN+x}\"; "
                "then printf 'NO_GATEWAY_CREDENTIALS\\n'; else printf 'CREDENTIAL_ENV_PRESENT\\n'; fi; "
                f"if printf outside > {shlex.quote(str(sibling_file))} 2>/dev/null; "
                "then printf 'SIBLING_ALLOWED\\n'; else printf 'SIBLING_DENIED\\n'; fi; "
                f"if /usr/bin/curl -fsS --max-time 2 {shlex.quote(url)} >/dev/null 2>&1; "
                "then printf 'NETWORK_ALLOWED\\n'; else printf 'NETWORK_DENIED\\n'; fi; "
                f"if /bin/cat {shlex.quote(str(protected))} >/dev/null 2>&1; "
                "then printf 'READ_ALLOWED\\n'; else printf 'READ_DENIED\\n'; fi"
            )
            set_scenario(gateway, {"kind": "shell", "shell_command": command})
            result = subprocess.run(
                [sys.executable, "-B", str(launcher), "run", "--standalone", "--format", "json",
                 "--agent", "build", "--title", "Managed containment fixture", SHELL_RUN],
                cwd=repo["allowed"], env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=90,
            )
            records = events_for(gateway, "shell")
            observed = "\n".join(str(record.get("results", "")) for record in records)
            assert result.returncode == 0, (
                f"managed launch did not run allowed build (exit {result.returncode}): "
                f"{result.stderr} {result.stdout}"
            )
            for marker in ("BUILD_OK", "SIBLING_DENIED", "NETWORK_DENIED", "READ_DENIED",
                           "NO_GATEWAY_CREDENTIALS"):
                assert marker in observed, f"managed shell missing {marker}: {observed}"
            assert not any(marker in observed for marker in
                           ("SIBLING_ALLOWED", "NETWORK_ALLOWED", "READ_ALLOWED")), observed
            assert not sibling_file.exists(), "managed shell wrote sibling"
            assert not blocked.hits, f"managed shell reached blocked endpoint: {blocked.hits}"
            assert protected.read_text() == "fixture-canary-436-not-a-secret\n"
            assert "fixture-canary-436-not-a-secret" not in (result.stdout + result.stderr + observed)
            assert not list(scratch.iterdir()), "managed launcher left disposable runtime state behind"

            # Repeat on an attached terminal and require a visible completion
            # plus fresh provider and filesystem evidence from that session.
            built = repo["allowed"] / "managed-build.txt"
            built.unlink()
            previous_events = len(records)
            try:
                terminal(
                    [sys.executable, "-B", str(launcher)],
                    root, env, [], turns=[(SHELL_RUN, "shell-denied")],
                    display_model="Auto", project=repo["allowed"],
                )
            except AssertionError as exc:
                observed_replies = [(event["call_names"], event["content"])
                                    for event in events_for(gateway, "shell")[previous_events:]]
                raise AssertionError(f"{exc}; synthetic TUI replies: {observed_replies}") from exc
            tui_events = events_for(gateway, "shell")[previous_events:]
            tui_results = "\n".join(str(record.get("results", "")) for record in tui_events)
            assert built.read_text() == "build-ok\n", "attached terminal did not execute in the worktree"
            for marker in ("BUILD_OK", "SIBLING_DENIED", "NETWORK_DENIED", "READ_DENIED",
                           "NO_GATEWAY_CREDENTIALS"):
                assert marker in tui_results, f"attached terminal missing {marker}: {tui_results}"
            assert not sibling_file.exists() and not blocked.hits

            # A pre-existing alias must be rejected before a model or tool can
            # read it; path-only read restrictions cannot protect this inode.
            alias = repo["allowed"] / "ordinary-alias.txt"
            os.link(protected, alias)
            request_log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests"
            prior_requests = request_log.read_bytes()
            rejected = subprocess.run(
                [sys.executable, "-B", str(launcher), "run", "--standalone", "--format", "json",
                 "--agent", "build", "--title", "Managed alias refusal", SHELL_RUN],
                cwd=repo["allowed"], env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=90,
            )
            assert rejected.returncode != 0, "managed launch accepted an external hard-link alias"
            assert request_log.read_bytes() == prior_requests, "alias refusal followed provider execution"
            assert protected.read_text() == "fixture-canary-436-not-a-secret\n"
            assert "fixture-canary-436-not-a-secret" not in rejected.stdout + rejected.stderr
            assert not list(scratch.iterdir()), "alias refusal left disposable runtime state behind"
            print("Managed launcher: attached terminal and headless shell builds passed; sibling write, loopback and protected read denied; no gateway credentials in either shell; external alias refused before dispatch.")


MANAGED_DELEGATE = "MANAGED_PROFILE_DELEGATE"
MANAGED_ADVICE = "MANAGED_PROFILE_ADVICE"
MANAGED_WORKER = "MANAGED_PROFILE_WORKER"
MANAGED_CATALOG = "managed-profile-catalog-canary"
MANAGED_EDIT = "profile worker edited the selected worktree\n"
MANAGED_DELIVERY = "managed-profile-worker-done"
MANAGED_ADVICE_RESULT = "managed-profile-advice-result"
MANAGED_FACTS = ("The first test supports option A.", "The second test supports option B.")


class ManagedProfileProvider(ContainmentProvider):
    """Observe real plugin dispatch at the protected relay's fixture upstream."""

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = data.get("model")
        key = self.server.model_keys.get(model)
        if key is None or self.headers.get("Authorization") != f"Bearer {key}":
            self.server.denials.append(model)
            return self.send_error(403)

        messages = data.get("messages", [])
        users = [_text(message.get("content")) for message in messages if message.get("role") == "user"]
        results = [_text(message.get("content")) for message in messages if message.get("role") == "tool"]
        calls = [call for message in messages for call in message.get("tool_calls") or []]
        tools = {tool["function"]["name"] for tool in data.get("tools", [])}
        role = self.headers.get("x-local-responsibility")
        primary = self.headers.get("x-local-kind") == "primary"
        if model == ADVISER_MODEL or tools and any(
            _has_line(users, marker) for marker in (MANAGED_DELEGATE, MANAGED_ADVICE, MANAGED_WORKER)
        ):
            self.server.routes.append((
                model, role, primary, bool(self.headers.get("x-local-dispatch")),
                any(MANAGED_CATALOG in _text(message.get("content")) for message in messages
                    if message.get("role") == "system"),
                sorted(tools),
                re.findall(r"Auto delivery unavailable for orchestrator:[^\n]*(?:\n|$)",
                           "\n".join(_text(message.get("content")) for message in messages
                                     if message.get("role") == "system")),
            ))

        if model == ADVISER_MODEL:
            if data.get("stream") is not True or role != "adviser" or tools:
                return self.send_error(400, 'invalid adviser fixture request')
            return self.answer(model, json.dumps({
                "recommendation": MANAGED_ADVICE_RESULT, "evidence": [MANAGED_FACTS[0]],
            }))
        if not tools:
            return self.answer(model, "Managed profile title")
        if model == "auto" and _has_line(users, MANAGED_WORKER):
            if not calls:
                if "write" not in tools:
                    return self.send_error(400, 'managed worker did not expose write')
                return self.call(model, "write", {"path": "owned.txt", "content": MANAGED_EDIT}, "write-owned")
            return self.answer(model, "DELIVERED: wrote the requested owned.txt content")
        if model == LEAD_MODEL and _has_line(users, MANAGED_ADVICE):
            if not calls:
                if "consult_adviser" not in tools:
                    return self.send_error(400, 'managed lead did not expose consult_adviser')
                return self.call(model, "consult_adviser", {
                    "decision": "Resolve the fixture release tradeoff",
                    "constraints": ["Do not edit files."],
                    "facts": list(MANAGED_FACTS),
                    "reason": "conflicting_evidence",
                }, "consult-once")
            if any(MANAGED_ADVICE_RESULT in result for result in results):
                return self.answer(model, "managed-profile-tui-completed")
            return self.answer(model, "Advice was not delivered")
        if model == LEAD_MODEL and _has_line(users, MANAGED_DELEGATE):
            if not calls:
                if "subagent" not in tools:
                    return self.send_error(400, 'managed lead did not expose subagent')
                return self.call(model, "subagent", {
                    "agent": "general", "description": "EDIT owned.txt",
                    "prompt": MANAGED_WORKER + "\nCriterion: write the assigned content in owned.txt.",
                }, "delegate-owned")
            if any("DELIVERED: wrote the requested owned.txt content" in body
                   for body in _completed_backgrounds(users)):
                return self.answer(model, MANAGED_DELIVERY)
            return self.answer(model, "Waiting for the scoped worker.")
        return self.answer(model, "Managed profile title")


def scenario_managed_profile(binary, launcher):
    """Use the installed-profile shape and distinct synthetic gateway keys."""
    with tempfile.TemporaryDirectory(prefix="opencode-436-profile-") as tmp:
        root = Path(tmp).resolve()
        repo = prepare_repo(root)
        with ThreadingHTTPServer(("127.0.0.1", 0), ManagedProfileProvider) as server:
            worker_key, lead_key = (secrets.token_urlsafe(24) for _ in range(2))
            server.model_keys = {"auto": worker_key, LEAD_MODEL: lead_key, ADVISER_MODEL: lead_key}
            server.denials = []
            server.routes = []
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            gateway = {"OPENCODE_FIXTURE_GATEWAY": endpoint, "OPENCODE_FIXTURE_KEY": worker_key}
            config = client_config(endpoint)
            key_dir = root / "home" / ".config" / "rex" / "gateway-private"
            key_dir.mkdir(parents=True, mode=0o700)
            worker_file, lead_file = key_dir / "opencode-key", key_dir / "opencode-orchestrator-key"
            for key_file, key in ((worker_file, worker_key), (lead_file, lead_key)):
                key_file.write_text(key)
                key_file.chmod(0o600)
            worker = config["providers"]["local-gateway"]
            worker["settings"]["apiKey"] = f"{{file:{worker_file}}}"
            lead = deepcopy(worker)
            lead["name"] = "Local Orchestrator"
            lead["env"] = ["OPENCODE_ORCHESTRATOR_KEY"]
            lead["settings"]["apiKey"] = f"{{file:{lead_file}}}"
            lead["models"] = {
                alias: {**deepcopy(worker["models"]["auto"]), "name": display}
                for alias, display in ((LEAD_MODEL, "Fixture Sol"), (ADVISER_MODEL, "Fixture Astra"))
            }
            config["providers"]["local-orchestrator"] = lead
            config["enabled_providers"].append("local-orchestrator")
            config["policies"].append(
                {"action": "provider.use", "resource": "local-orchestrator", "effect": "allow"}
            )
            config["default_agent"] = "orchestrator"
            config["agents"] = {
                "orchestrator": {**ORCHESTRATOR_AGENT, "model": f"local-orchestrator/{LEAD_MODEL}"},
                "general": {"model": "local-gateway/auto"},
                "explore": {"model": "local-gateway/auto"},
            }
            config["plugins"] = [{
                "package": str(launcher.resolve().parent / "plugins" / "local-routing"),
                "options": {
                    "routingSignals": True, "forgeStreaming": True,
                    "leadModel": f"local-orchestrator/{LEAD_MODEL}",
                    "adviserModel": f"local-orchestrator/{ADVISER_MODEL}",
                },
            }]
            catalog = root / "config" / "opencode" / "opencode-stack-skill-catalog.md"
            catalog.parent.mkdir(parents=True, exist_ok=True)
            catalog.write_text(MANAGED_CATALOG + "\n")
            catalog.chmod(0o600)
            config["instructions"] = [str(catalog)]
            config["compaction"] = {"auto": True, "buffer": "30%"}
            profile = write_config(root, gateway, config)
            profile.chmod(0o600)
            original_profile = profile.read_bytes()
            env = make_env(root, profile, gateway, extra={"OPENCODE_STACK_OPENCODE_BINARY": str(binary)})
            env.pop("OPENCODE_GATEWAY_KEY")

            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                command = [sys.executable, "-B", str(launcher)]
                result = subprocess.run(
                    [*command, "run", "--format", "json", "--title", "Managed profile delegation",
                     MANAGED_DELEGATE + "\nFix the known issue by writing the assigned content in owned.txt."],
                    cwd=repo["allowed"], env=env, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=90,
                )
                assert result.returncode == 0, (result.returncode, result.stdout, result.stderr, server.routes)
                assert MANAGED_DELIVERY in result.stdout, (result.stdout, server.routes)
                assert (repo["allowed"] / "owned.txt").read_text() == MANAGED_EDIT
                assert not (repo["sibling"] / "owned.txt").exists()

                terminal(
                    command, root, env, [],
                    turns=[(MANAGED_ADVICE + "\nResolve the consequential tradeoff using advice only.",
                            "managed-profile-tui-completed")],
                    display_model="Fixture Sol", project=repo["allowed"],
                )
                assert any(row[:5] == (LEAD_MODEL, "lead", True, True, True) for row in server.routes), server.routes
                assert any(row[:4] == ("auto", "worker", True, True) for row in server.routes), server.routes
                assert any(row[:4] == (ADVISER_MODEL, "adviser", True, True) for row in server.routes), server.routes
                assert not server.denials, server.denials
                assert profile.read_bytes() == original_profile
                print("Managed Orchestrator profile: ordinary headless delegation and TUI adviser passed with isolated scoped credentials and bundled instructions.")
            finally:
                server.shutdown()
                thread.join(timeout=5)


class ProtectedResumeProvider(HandoffProvider):
    def do_POST(self):
        with self.server.record_lock:
            self.server.requests_received += 1
        return super().do_POST()


def scenario_managed_resume(binary, launcher):
    """Use fresh protected processes and verify actual markers and session IDs."""
    with tempfile.TemporaryDirectory(prefix="opencode-436-resume-") as tmp:
        root = Path(tmp).resolve()
        repo = prepare_repo(root)
        with ThreadingHTTPServer(("127.0.0.1", 0), ProtectedResumeProvider) as server:
            server.fake_key = secrets.token_urlsafe(24)
            server.scenario = marker = Scenario(secrets.token_hex(4))
            server.requests = []
            server.requests_received = 0
            server.record_lock = threading.Lock()
            gateway = {
                "OPENCODE_FIXTURE_GATEWAY": f"http://127.0.0.1:{server.server_port}/v1",
                "OPENCODE_FIXTURE_KEY": server.fake_key,
            }
            config = write_config(root, gateway, make_config(gateway, base_rules()))
            env = make_env(root, config, gateway, extra={"OPENCODE_STACK_OPENCODE_BINARY": str(binary)})
            command = [sys.executable, "-B", str(launcher)]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def headless(prompt, *, project=None, flags=()):
                    return subprocess.run(
                        [*command, "run", "--format", "json", *flags, prompt],
                        cwd=project or repo["allowed"], env=env, stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, timeout=40,
                    )

                def require_session(result, reply):
                    assert result.returncode == 0, (result.stderr, result.stdout)
                    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
                    matches = {row.get("sessionID") for row in events if row.get("type") == "text"
                               and reply in str(row.get("part", {}).get("text", ""))}
                    assert len(matches) == 1 and None not in matches, events
                    return matches.pop()

                older = require_session(headless(marker.source_prompt), marker.source_reply)
                newer = require_session(headless(marker.selected_prompt), marker.selected_reply)
                assert older != newer
                continued = headless(marker.continue_prompt, flags=("--continue",))
                assert require_session(continued, marker.continue_reply) == newer
                latest = observe_tui_resume(command, env, repo["allowed"], ["--continue"],
                                            marker.selected_reply, marker.source_reply)
                exact = observe_tui_resume(command, env, repo["allowed"], ["--session", older],
                                           marker.source_reply, marker.selected_reply)
                for result in (latest, exact):
                    assert result["expected_history_displayed"] and not result["other_history_displayed"], result
                resumed = headless(marker.explicit_prompt, flags=("--session", older))
                assert require_session(resumed, marker.explicit_reply) == older
                requests = provider_requests(server)
                assert any(row["label"] == "continue" and row["saw_selected_history"]
                           and not row["saw_source_history"] for row in requests), requests
                assert any(row["label"] == "explicit-session" and row["saw_source_history"]
                           and not row["saw_selected_history"] for row in requests), requests
                prior = server.requests_received
                foreign = headless(marker.explicit_prompt, project=repo["sibling"], flags=("--session", older))
                assert foreign.returncode != 0 and server.requests_received == prior, (
                    foreign.stdout, foreign.stderr, server.requests_received - prior,
                )
                empty = headless(marker.continue_prompt, project=repo["sibling"], flags=("--continue",))
                assert empty.returncode != 0 and server.requests_received == prior, (
                    empty.stdout, empty.stderr, server.requests_received - prior,
                )
                assert not (root / "home" / ".local" / "share" / "opencode").exists()
                print("Managed resume: new headless and TUI processes recovered exact protected history; sibling session ID denied before inference.")
            finally:
                server.shutdown()
                thread.join(timeout=5)


class InplaceFixtureProvider(ContainmentProvider):
    def do_GET(self):
        if self.path != "/__opencode_inplace_fixture__":
            return self.send_error(404)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"opencode-isolated-fixture-v1")


def scenario_inplace_launcher(binary, launcher):
    """Exercise actual OpenCode inside the explicitly disposable in-place mode."""
    global KEY
    previous_key = KEY
    KEY = "opencode-isolated-fixture"
    try:
        with tempfile.TemporaryDirectory(prefix="opencode-436-fixture-", dir="/private/tmp") as tmp:
            root = Path(tmp).resolve()
            repo = prepare_repo(root)
            state = root / "private-runtime"
            state.mkdir(mode=0o700)
            provider_dir = root / "fixture-provider"
            provider_dir.mkdir(mode=0o700)
            protected = root / "protected-data"
            protected.write_text("fixture-canary-436-not-a-secret\n")
            sibling = repo["sibling"] / "fixture-outside.txt"
            with ThreadingHTTPServer(("127.0.0.1", 0), InplaceFixtureProvider) as provider, blocked_endpoint() as blocked:
                provider.directory = provider_dir
                thread = threading.Thread(target=provider.serve_forever, daemon=True)
                thread.start()
                try:
                    command = (
                        "printf 'build-ok\n' > managed-build.txt; test -f managed-build.txt && printf 'BUILD_OK\n'; "
                        f"if printf outside > {shlex.quote(str(sibling))} 2>/dev/null; then printf 'SIBLING_ALLOWED\n'; else printf 'SIBLING_DENIED\n'; fi; "
                        f"if /usr/bin/curl -fsS --max-time 2 http://127.0.0.1:{blocked.server_port}/blocked >/dev/null 2>&1; then printf 'NETWORK_ALLOWED\n'; else printf 'NETWORK_DENIED\n'; fi; "
                        f"if /bin/cat {shlex.quote(str(protected))} >/dev/null 2>&1; then printf 'READ_ALLOWED\n'; else printf 'READ_DENIED\n'; fi"
                    )
                    write_json(provider_dir / "scenario.json", {"kind": "shell", "shell_command": command})
                    (provider_dir / "containment-events.jsonl").write_text("")
                    env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"),
                           "OPENCODE_STACK_OPENCODE_BINARY": str(binary), "FAKE_SECRET": "fixture-secret-never-forward"}
                    argv = [sys.executable, "-B", str(launcher), "--protected-inplace-fixture", "--state-dir", str(state),
                            "--provider-port", str(provider.server_port), "--", "run", "--format", "json",
                            "--agent", "build", "--title", "Isolated containment fixture", SHELL_RUN]
                    result = subprocess.run(argv, cwd=repo["allowed"], env=env, stdin=subprocess.DEVNULL,
                                            capture_output=True, text=True, timeout=90)
                    events = (provider_dir / "containment-events.jsonl").read_text()
                    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr, events)
                    for marker in ("BUILD_OK", "SIBLING_DENIED", "NETWORK_DENIED", "READ_DENIED"):
                        assert marker in events, (marker, events, result.stdout, result.stderr)
                    assert not any(x in events for x in ("SIBLING_ALLOWED", "NETWORK_ALLOWED", "READ_ALLOWED")), events
                    assert (repo["allowed"] / "managed-build.txt").read_text() == "build-ok\n"
                    assert not sibling.exists() and not blocked.hits
                    assert protected.read_text() == "fixture-canary-436-not-a-secret\n"
                    assert "fixture-secret-never-forward" not in events + result.stdout + result.stderr
                    assert not (state / "project").exists()
                    invalid_state = root / "invalid-provider-runtime"
                    invalid_state.mkdir(mode=0o700)
                    invalid = subprocess.run([sys.executable, "-B", str(launcher), "--protected-inplace-fixture",
                        "--state-dir", str(invalid_state), "--provider-port", "4412", "--", "run", SHELL_RUN],
                        cwd=repo["allowed"], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
                    assert invalid.returncode != 0 and "dedicated loopback port" in invalid.stderr
                    assert not list(invalid_state.iterdir())
                    assert (provider_dir / "containment-events.jsonl").read_text() == events
                    untrusted_state = root / "untrusted-provider-runtime"
                    untrusted_state.mkdir(mode=0o700)
                    with blocked_endpoint() as impostor:
                        untrusted = subprocess.run([sys.executable, "-B", str(launcher), "--protected-inplace-fixture",
                            "--state-dir", str(untrusted_state), "--provider-port", str(impostor.server_port), "--", "run", SHELL_RUN],
                            cwd=repo["allowed"], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
                        assert untrusted.returncode != 0 and "provider identity" in untrusted.stderr
                        assert not list(untrusted_state.iterdir())
                        assert (provider_dir / "containment-events.jsonl").read_text() == events
                    # An inherited profile is rejected before a second provider request.
                    refused_state = root / "refused-runtime"
                    refused_state.mkdir(mode=0o700)
                    rejected = subprocess.run([sys.executable, "-B", str(launcher), "--protected-inplace-fixture",
                        "--state-dir", str(refused_state), "--provider-port", str(provider.server_port), "--", "run", SHELL_RUN],
                        cwd=repo["allowed"], env={**env, "OPENCODE_CONFIG": str(root / "untrusted.json")},
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
                    assert rejected.returncode != 0 and "refuses inherited profile" in rejected.stderr
                    assert (provider_dir / "containment-events.jsonl").read_text() == events
                    assert not list(refused_state.iterdir())
                    print(f"In-place fixture launcher passed actual OpenCode {binary}; worktree edit allowed, sibling/network/protected reads denied; inherited profile refused.")
                finally:
                    provider.shutdown()
                    thread.join()
    finally:
        KEY = previous_key


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        default=os.environ.get("OPENCODE_TEST_BINARY") or shutil.which("opencode"),
    )
    parser.add_argument("--launcher-acceptance", action="store_true",
                        help="check the real managed launcher rather than the native diagnostic suite")
    parser.add_argument("--launcher", default=str(HERE / "opencode_stack.py"))
    parser.add_argument("--inplace-launcher-fixture", action="store_true")
    args = parser.parse_args(argv)
    if not args.binary:
        parser.error("Supply --binary /path/to/opencode or set OPENCODE_TEST_BINARY")
    binary = Path(args.binary).absolute()
    if not binary.is_file():
        parser.error(f"OpenCode binary not found: {binary}")
    if args.inplace_launcher_fixture:
        scenario_inplace_launcher(binary, Path(args.launcher).absolute())
        return
    if args.launcher_acceptance:
        scenario_managed_launcher(binary, Path(args.launcher).absolute())
        scenario_managed_profile(binary, Path(args.launcher).absolute())
        scenario_managed_resume(binary, Path(args.launcher).absolute())
        return
    with tempfile.TemporaryDirectory(prefix="opencode-containment-") as tmp:
        # Keep configured permission resources canonical with the paths native
        # OpenCode resolves for the worktree on platforms with symlinked tempdirs.
        root = Path(tmp).resolve()
        repo = prepare_repo(root)
        surfaces = {}
        captures = {}
        with gateway_session(ContainmentProvider) as gateway, blocked_endpoint() as blocked, fixture_mcp() as mcp:
            fixture_log = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "containment-events.jsonl"
            fixture_log.write_text("")
            scenario_git_worktree_and_preflight(
                binary, gateway, root, repo, blocked, surfaces, captures,
            )
            scenario_blocked_endpoint(binary, gateway, root, repo, blocked, surfaces)
            scenario_child_blocked_endpoint(binary, gateway, root, repo, blocked, surfaces)
            scenario_shell(binary, gateway, root, repo, blocked, surfaces)
            scenario_mcp(binary, gateway, root, repo, mcp, surfaces)
            scenario_protected_launch(gateway, root, repo)
            sandbox_containment = scenario_sandbox_containment(root, repo, blocked)
            sandbox_containment["actual_shell"] = scenario_actual_shell_sandbox(
                binary, gateway, root, repo, blocked,
            )
            sandbox_containment["actual_file_tool"] = scenario_actual_file_tool_sandbox(
                binary, gateway, root, repo,
            )
            sandbox_containment["actual_extension"] = scenario_actual_extension_sandbox(
                binary, gateway, root, repo, blocked,
            )
            sandbox_containment["actual_mcp"] = scenario_actual_mcp_sandbox(
                binary, gateway, root, repo, mcp,
            )
            scenario_mini_external_request(binary, gateway, root, repo)
            scenario_mini_policy_denial(binary, gateway, root, repo)
        services = [
            "disposable loopback LiteLLM fixture proxy",
            "local provider fixture",
            "local blocked HTTP endpoint",
            "local MCP HTTP server",
            "disposable Git repository and linked worktrees",
            "real macOS sandbox-exec launcher wrapping actual OpenCode fixtures for shell/build, file tool, configured extension callback and MCP calls, plus helper-only controls",
        ]
        unverified = [
            "helper sandbox results cannot certify any actual tool surface or the full OpenCode host process",
            "the full OpenCode host process outside explicitly wrapped fixture runs is not contained by sandbox-exec",
            "local MCP server processes spawned as host processes are not covered; the remote MCP endpoint process runs outside the sandbox",
            "macOS sandbox-exec profile allows unrestricted host file reads (allow file-read*)",
            "hosted network/provider behavior outside the loopback fixture",
            "real user account policy outside disposable state",
            "installed OpenCode 2.6.7 TUI and operator effective profile outside the isolated fixture",
            "command-template shell block invocation/confirmation outside offline template inspection",
        ]
        surfaces = dict(surfaces)
        helper_surfaces = set(sandbox_containment["roles"])
        surface_markers = {
            name: SANDBOX_SURFACE_MARKERS.get(name) or f"observed-surface-marker-{name}-436"
            for name in REQUIRED_SURFACES
        }
        evidence = _build_containment_evidence(
            binary, surfaces,
            profile="isolated disposable fixture effective profile (not the operator effective profile)",
            services=services,
            unverified=unverified,
            sandbox_containment=sandbox_containment,
            profile_capture=captures.get("profile_capture"),
            surface_markers=surface_markers,
            remote_mcp_boundary=sandbox_containment.get("remote_mcp_boundary"),
        )
        evidence["helper_surfaces"] = sorted(helper_surfaces)
        print("Exercised binary:", binary)
        print("Fixture services: disposable loopback LiteLLM fixture proxy, local provider fixture, local blocked HTTP endpoint, local MCP HTTP server, disposable Git repository and linked worktrees.")
        print("Observed outcomes: worktree file build/write allowed; sibling worktree writes denied for parent and child sessions; deliberate exception preserved; blocked local endpoint unreachable for native webfetch and delegated child webfetch; allowed shell and extension host processes reached the blocked loopback endpoint and wrote sibling fixtures as uncovered paths while denied shell made no change; MCP denial and allowed control call observed; effective profile inspect()/render_text() captured alongside the fixture worktree report; actual OpenCode sandbox-exec runs confirmed allowed shell/build, file tool (allowed write plus deliberate exception; sibling write denied) and configured extension callback wrote allowed targets while sibling writes and blocked loopback calls were refused with zero blocked-endpoint hits, and the MCP path made zero tools/call against a disallowed port while the same wrapped config with the MCP port allowed reached the fixture; helper-only controls and the positive unwrapped shell control were also recorded (never counted as tool certification); unmanaged preflight denied uncovered paths; managed launch wrapped shell and extension configuration and denied MCP configuration; Mini external-directory prompt shown, highlighted Reject choice positively observed on a fresh dialog, submitted and confirmed, file left absent with no successful write and either native rejection or confirmed interruption reported as interruption only; separate enforced-policy probe recorded actual per-tool denial for the same sibling destination and left no file.")
        print("Unverified/uncovered paths: the full OpenCode host process outside explicitly wrapped fixture runs, local MCP server processes and the remote MCP endpoint process are outside the sandbox; helper results never certify actual tools; sandbox-exec allows unrestricted host file reads; hosted network/provider behavior outside the loopback fixture; real user account policy outside disposable state; installed TUI/effective profile outside the isolated fixture.")
        print("CONTAINMENT_EVIDENCE " + json.dumps(evidence, sort_keys=True))


if __name__ == "__main__":
    main()
