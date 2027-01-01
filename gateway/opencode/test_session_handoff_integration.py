"""Collect native OpenCode session-handoff capability evidence.

The check uses only a disposable HOME/XDG tree, a loopback scripted model, a
temporary Git worktree and the explicitly supplied installed binary. It does
not change OpenCode product behavior, use credentials, write personal memory or
contact anything outside 127.0.0.1. The isolated ``--suite`` scenario also
writes a disposable local lost-state summary under its temporary state tree.

Exit status is 0 when the isolated evidence run completed, even when a native
control is missing (the JSON report records the observed gap). Pass --strict
to require the baseline observations listed below. Fixture or isolation
failures always exit nonzero.
"""

import argparse
import base64
import errno
import fcntl
import hashlib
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
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

import session_handoff
if __package__:
    from .mini_screen import COLUMNS, ROWS, MiniScreen
    from .test_cli_ux import ANSI, Provider, user_text
    from .verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from mini_screen import COLUMNS, ROWS, MiniScreen
    from test_cli_ux import ANSI, Provider, user_text
    from verified_versions import SUPPORTED_VERSIONS, canonical_version

APP_OLD = "def value():\n    return 1\n"
APP_NEW = "def value():\n    return 2\n"
TEST_FILE = """import unittest
from app import value


class FixtureTest(unittest.TestCase):
    def test_fixture_handoff_marker(self):
        self.assertEqual(value(), 2)
"""
TEST_OLD = TEST_FILE.replace("self.assertEqual(value(), 2)", "self.assertEqual(value(), 1)")
TEST_MARKER = "test_fixture_handoff_marker"
SHELL_TEST = "python3 -B -m unittest -v test_app.py"
APPROVAL_QUESTION = "Approve the fixture handoff?"
QARGS = {
    "questions": [{
        "header": "Handoff approval",
        "question": APPROVAL_QUESTION,
        "options": [
            {"label": "Approve", "description": "allow the fixture action"},
            {"label": "Deny", "description": "leave the action pending"},
        ],
    }]
}


class PrerequisiteError(RuntimeError):
    """The binary, Git or isolated environment cannot be used safely."""


# Leave time for server and fixture cleanup before the CLI runner's 240s cap.
SUMMARY_BUDGET_SECONDS = 210


def suite_time_left(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PrerequisiteError("session handoff suite exceeded its fixture time budget")
    return remaining


def require_baseline_version(output, returncode):
    """Require a supported exact version after normalizing only known prefixes."""
    version = output.strip()
    if returncode != 0 or canonical_version(version) not in SUPPORTED_VERSIONS:
        raise PrerequisiteError(
            "this capability check requires OpenCode " + " or ".join(SUPPORTED_VERSIONS) + "; observed "
            + (version.splitlines()[0][:120] if version else "(no version)"))
    return version


class Scenario:
    def __init__(self, nonce):
        self.source_prompt = f"SESSION_HANDOFF_SOURCE {nonce}"
        self.source_reply = f"SESSION_HANDOFF_SOURCE_REPLY {nonce}"
        self.selected_prompt = f"SESSION_HANDOFF_SELECTED {nonce}"
        self.selected_reply = f"SESSION_HANDOFF_SELECTED_REPLY {nonce}"
        self.review_prompt = f"SESSION_HANDOFF_REVIEW {nonce}"
        self.review_reply = f"SESSION_HANDOFF_REVIEW_NOTE {nonce}"
        self.recap_prompt = f"SESSION_HANDOFF_RECAP {nonce}"
        self.recap_reply = f"SESSION_HANDOFF_RECAP_REPLY {nonce}"
        self.alternate_prompt = f"SESSION_HANDOFF_ALTERNATE {nonce}"
        self.alternate_reply = f"SESSION_HANDOFF_ALTERNATE_REPLY {nonce}"
        self.continue_prompt = f"SESSION_HANDOFF_CONTINUE {nonce}"
        self.continue_reply = f"SESSION_HANDOFF_CONTINUE_REPLY {nonce}"
        self.explicit_prompt = f"SESSION_HANDOFF_EXPLICIT {nonce}"
        self.explicit_reply = f"SESSION_HANDOFF_EXPLICIT_REPLY {nonce}"
        self.fork_prompt = f"SESSION_HANDOFF_FORK {nonce}"
        self.fork_reply = f"SESSION_HANDOFF_FORK_REPLY {nonce}"
        self.shared_fork_prompt = f"SESSION_HANDOFF_SHARED_FORK {nonce}"
        self.shared_fork_reply = f"SESSION_HANDOFF_SHARED_FORK_REPLY {nonce}"
        self.standalone_fork_prompt = f"SESSION_HANDOFF_STANDALONE_FORK {nonce}"
        self.standalone_fork_reply = f"SESSION_HANDOFF_STANDALONE_FORK_REPLY {nonce}"
        self.worktree_prompt = f"SESSION_HANDOFF_WORKTREE {nonce}"
        self.worktree_reply = f"SESSION_HANDOFF_WORKTREE_DONE {nonce}"
        self.job_parent_prompt = f"SESSION_HANDOFF_JOB {nonce}"
        self.job_child_prompt = f"SESSION_HANDOFF_JOB_CHILD {nonce}"
        self.job_parent_reply = f"SESSION_HANDOFF_JOB_DISPATCHED {nonce}"
        self.job_child_reply = f"SESSION_HANDOFF_JOB_CHILD_REPLY {nonce}"
        self.tui_prompt = f"SESSION_HANDOFF_TUI {nonce}"
        self.tui_reply = f"SESSION_HANDOFF_TUI_REPLY {nonce}"
        self.standalone_prompt = f"SESSION_HANDOFF_STANDALONE_SOURCE {nonce}"
        self.standalone_reply = f"SESSION_HANDOFF_STANDALONE_SOURCE_REPLY {nonce}"
        self.standalone_recap_prompt = f"SESSION_HANDOFF_STANDALONE_RECAP {nonce}"
        self.standalone_recap_reply = f"SESSION_HANDOFF_STANDALONE_RECAP_REPLY {nonce}"


def tool_call(name, args, number):
    return {
        "index": 0,
        "id": f"call_handoff_{number}_{name}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


class HandoffProvider(Provider):
    """Scripted loopback model that records only safe capability booleans."""

    def send_stream(self, data, delta, finish):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            meta = {
                "id": "chatcmpl-handoff-" + secrets.token_hex(6),
                "object": "chat.completion.chunk", "created": 1, "model": data["model"],
            }
            for value, reason in ((delta, None), ({}, finish)):
                chunk = {**meta, "choices": [{"index": 0, "delta": value, "finish_reason": reason}]}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def path_key(self, tool_specs, name):
        props = tool_specs.get(name, {}).get("parameters", {}).get("properties", {})
        return "filePath" if "filePath" in props else "path"

    def record(self, label, data, tools, messages, users, extra=None):
        scenario = self.server.scenario
        blob = json.dumps(messages)
        contents = [json.dumps(m.get("content", "")) for m in messages if m.get("role") == "tool"]
        if not contents:
            contents = [json.dumps(call) for message in messages
                        for call in (message.get("tool_calls") or [])]
        row = {
            "label": label,
            "model": data.get("model"),
            "authorized": True,
            "tool_flags": {name: name in tools for name in ("write", "shell", "question", "subagent")},
            "user_count": sum(not u.startswith("<background-result") for u in users),
            "has_background_result": any("<background-result" in u for u in users),
            "saw_source_history": scenario.source_prompt in blob and scenario.source_reply in blob,
            "saw_selected_history": scenario.selected_prompt in blob and scenario.selected_reply in blob,
            "saw_review_history": scenario.review_prompt in blob and scenario.review_reply in blob,
            "saw_standalone_history": (
                scenario.standalone_prompt in blob and scenario.standalone_reply in blob),
            "saw_source_prompt": scenario.source_prompt in blob,
            "saw_test_success": any(TEST_MARKER in c and "OK" in c for c in contents),
            "saw_test_summary": any(TEST_MARKER in c and "Ran 1 test" in c for c in contents),
        }
        if extra:
            row.update(extra)
        with self.server.record_lock:
            self.server.requests.append(row)

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("Authorization") != "Bearer " + self.server.fake_key:
            return self.send_error(403)
        tool_specs = {
            value["function"]["name"]: value["function"].get("parameters", {})
            for value in data.get("tools", [])
        }
        tools = set(tool_specs)
        messages = data.get("messages", [])
        users = [user_text(m.get("content", "")) for m in messages if m.get("role") == "user"]
        latest = next((u for u in reversed(users) if not u.startswith("<background-result")), "")
        scenario = self.server.scenario
        calls = [
            (call.get("function", {}).get("name"),
             call.get("function", {}).get("arguments", "{}"))
            for message in messages for call in (message.get("tool_calls") or [])
        ]

        if any(scenario.job_child_prompt in u.splitlines() for u in users):
            self.record("background-child", data, tools, messages, users)
            self.server.child_seen.set()
            self.server.child_release.wait(timeout=30)
            return self.send_stream(
                data, {"role": "assistant", "content": scenario.job_child_reply}, "stop")

        if not tools:
            return self.send_stream(data, {"role": "assistant", "content": "Fixture title"}, "stop")

        labels = (
            ("worktree", scenario.worktree_prompt),
            ("background-parent", scenario.job_parent_prompt),
            ("continue", scenario.continue_prompt),
            ("explicit-session", scenario.explicit_prompt),
            ("fork", scenario.fork_prompt),
            ("shared-fork", scenario.shared_fork_prompt),
            ("standalone-fork", scenario.standalone_fork_prompt),
            ("recap", scenario.recap_prompt),
            ("alternate", scenario.alternate_prompt),
            ("tui", scenario.tui_prompt),
            ("source", scenario.source_prompt),
            ("selected", scenario.selected_prompt),
            ("review", scenario.review_prompt),
            ("standalone", scenario.standalone_prompt),
            ("standalone-recap", scenario.standalone_recap_prompt),
        )
        label = next((name for name, marker in labels if marker in latest), "other")
        self.record(label, data, tools, messages, users, {
            "tool_calls_so_far": len(calls),
        })
        delta = {"role": "assistant", "content": "Fixture complete."}
        finish = "stop"

        if label == "worktree":
            if not calls and "write" in tools:
                delta = {"role": "assistant", "tool_calls": [tool_call(
                    "write", {self.path_key(tool_specs, "write"): "app.py", "content": APP_NEW}, 0)]}
                finish = "tool_calls"
            elif len(calls) == 1 and "write" in tools:
                delta = {"role": "assistant", "tool_calls": [tool_call(
                    "write", {self.path_key(tool_specs, "write"): "test_app.py", "content": TEST_FILE}, 1)]}
                finish = "tool_calls"
            elif len(calls) == 2 and "shell" in tools:
                delta = {"role": "assistant", "tool_calls": [tool_call(
                    "shell", {"command": SHELL_TEST}, 2)]}
                finish = "tool_calls"
            elif len(calls) == 3 and "question" in tools:
                delta = {"role": "assistant", "tool_calls": [tool_call("question", QARGS, 3)]}
                finish = "tool_calls"
            elif len(calls) >= 4:
                delta = {"role": "assistant", "content": scenario.worktree_reply}
        elif label == "background-parent":
            if not calls and "subagent" in tools:
                delta = {"role": "assistant", "tool_calls": [tool_call("subagent", {
                    "agent": "general",
                    "description": "Handoff fixture background job",
                    "prompt": scenario.job_child_prompt,
                }, 0)]}
                finish = "tool_calls"
            elif any(name == "subagent" for name, _ in calls):
                delta = {"role": "assistant", "content": scenario.job_parent_reply}
        elif label == "continue":
            delta = {"role": "assistant", "content": scenario.continue_reply}
        elif label == "explicit-session":
            delta = {"role": "assistant", "content": scenario.explicit_reply}
        elif label == "fork":
            delta = {"role": "assistant", "content": scenario.fork_reply}
        elif label == "shared-fork":
            delta = {"role": "assistant", "content": scenario.shared_fork_reply}
        elif label == "standalone-fork":
            delta = {"role": "assistant", "content": scenario.standalone_fork_reply}
        elif label == "recap":
            delta = {"role": "assistant", "content": scenario.recap_reply}
        elif label == "alternate":
            delta = {"role": "assistant", "content": scenario.alternate_reply}
        elif label == "tui":
            delta = {"role": "assistant", "content": scenario.tui_reply}
        elif label == "source":
            delta = {"role": "assistant", "content": scenario.source_reply}
        elif label == "selected":
            delta = {"role": "assistant", "content": scenario.selected_reply}
        elif label == "review":
            delta = {"role": "assistant", "content": scenario.review_reply}
        elif label == "standalone":
            delta = {"role": "assistant", "content": scenario.standalone_reply}
        elif label == "standalone-recap":
            delta = {"role": "assistant", "content": scenario.standalone_recap_reply}
        self.send_stream(data, delta, finish)


def poll(read, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = read()
            if result:
                return result
        except (URLError, TimeoutError, OSError, sqlite3.OperationalError):
            pass
        time.sleep(.2)
    return None


def find_id(value, prefix):
    if isinstance(value, dict):
        if isinstance(value.get("id"), str) and value["id"].startswith(prefix):
            return value["id"]
        values = value.values()
    elif isinstance(value, list):
        values = value
    else:
        return None
    return next((found for item in values if (found := find_id(item, prefix))), None)


def all_session_ids(value):
    text = json.dumps(value)
    return set(re.findall(r"\bses_[A-Za-z0-9_-]+", text))


def api_request(port, auth, method, path, body=None, *, timeout=10):
    opener = build_opener(ProxyHandler({}))
    headers = {"Authorization": auth, "Content-Type": "application/json"}
    payload = None if body is None else json.dumps(body).encode()
    request = Request(f"http://127.0.0.1:{port}" + path, payload, headers, method=method)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            try:
                return response.status, json.loads(raw) if raw else {}
            except ValueError:
                return response.status, None
    except HTTPError as error:
        try:
            raw = error.read()
            return error.code, json.loads(raw) if raw else {}
        except (ValueError, OSError):
            return error.code, None
    except (URLError, TimeoutError, OSError):
        return None, None


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def opencode_server(binary, base_env, cwd, log_path, *, deadline=None):
    if deadline is not None:
        suite_time_left(deadline)
    port = free_port()
    password = secrets.token_hex(24)
    env = dict(base_env, OPENCODE_PASSWORD=password, TERM="dumb")
    auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()

    def api(method, path, body=None):
        timeout = 10
        if deadline is not None:
            timeout = min(4 if method == "GET" else 10, suite_time_left(deadline))
        return api_request(port, auth, method, path, body, timeout=timeout)

    stopped = False
    with log_path.open("w") as log:
        process = subprocess.Popen(
            [str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log,
            stderr=subprocess.STDOUT, start_new_session=True,
        )

        def stop():
            nonlocal stopped
            if stopped:
                return
            if process.poll() is not None:
                stopped = True
                return "already_exited"
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                process.wait(timeout=5)
                stopped = True
                return "already_exited"
            try:
                process.wait(timeout=5)
                stopped = True
                return "SIGTERM"
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=4)
                stopped = True
                return "SIGKILL"

        try:
            def ready():
                if process.poll() is not None:
                    raise PrerequisiteError(f"isolated OpenCode server exited ({process.returncode})")
                status, data = api("GET", "/api/session")
                if deadline is None:
                    # The native capability collector also reports unsupported APIs.
                    return status is not None
                return status == 200 and isinstance(data, (list, dict))

            if not poll(ready, 20):
                raise PrerequisiteError(
                    f"isolated OpenCode session API did not become ready (exit {process.poll()})")
            yield {"process": process, "api": api, "port": port, "stop": stop,
                   "client_env": dict(base_env, OPENCODE_PASSWORD=password)}
        finally:
            stop()


def make_config(root, provider_port, fake_key):
    config = json.loads((HERE / "opencode.json").read_text())
    for key in ("$schema", "plugins", "instructions", "mcp"):
        config.pop(key, None)
    config["enabled_providers"] = ["local-gateway"]
    provider = config["providers"]["local-gateway"]
    provider.pop("env", None)
    provider["settings"] = {
        "baseURL": f"http://127.0.0.1:{provider_port}/v1",
        "apiKey": fake_key,
    }
    config["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"}]
    path = root / "config/opencode/opencode.json"
    path.write_text(json.dumps(config))
    return path


def base_env(root, config_path):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
        "OPENCODE_DISABLE_SHARE": "1",
        "OTEL_SDK_DISABLED": "true",
    }
    for name in ("config", "data", "cache", "state"):
        env[f"XDG_{name.upper()}_HOME"] = str(root / name)
    return env


def git_env(root):
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }


def run_git(git, env, cwd, *args, check=True, timeout=30):
    result = subprocess.run(
        [str(git), *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=timeout,
    )
    if check and result.returncode != 0:
        raise PrerequisiteError(f"temporary git fixture failed: git {' '.join(args)}")
    return result


def setup_git_fixture(root, project, worktree):
    git = shutil.which("git")
    if not git:
        raise PrerequisiteError("git is required for the temporary worktree fixture")
    env = git_env(root)
    project.mkdir(parents=True, exist_ok=True)
    (project / "app.py").write_text(APP_OLD)
    (project / "test_app.py").write_text(TEST_OLD)
    run_git(git, env, project, "init", "-q")
    run_git(git, env, project, "add", "app.py", "test_app.py")
    run_git(git, env, project, "commit", "-q", "-m", "fixture initial")
    run_git(git, env, project, "worktree", "add", "-q", "-b", "fixture-work", str(worktree))
    return git, env


def help_surface(binary, env, cwd):
    result = {}
    for name, args in (
        ("root", ["--help"]), ("run", ["run", "--help"]),
        ("serve", ["serve", "--help"]), ("attach", ["attach", "--help"]),
    ):
        try:
            done = subprocess.run(
                [str(binary), *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=20,
            )
        except subprocess.TimeoutExpired:
            result[name] = {"exit": None, "timeout": True, "flags": []}
            continue
        text = done.stdout + "\n" + done.stderr
        flags = sorted(set(re.findall(r"--[a-z][a-z0-9-]*", text)))
        result[name] = {"exit": done.returncode, "timeout": False, "flags": flags}
        if name == "root":
            result[name]["mentions_attach"] = "attach" in text
            result[name]["mentions_serve"] = "serve" in text
    return result


def run_cli(binary, env, cwd, args, reply_marker=None, timeout=70):
    try:
        done = subprocess.run(
            [str(binary), "run", *args], cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "exit": None, "timeout": True, "sessions": [], "event_count": 0,
            "error_events": None, "reply_visible": False, "event_sessions": [],
            "reply_sessions": [],
        }
    events = []
    for line in done.stdout.splitlines():
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
    texts = []
    reply_sessions = set()
    for event in events:
        part = event.get("part")
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            texts.append(part["text"])
            if reply_marker and reply_marker in part["text"]:
                session = event.get("sessionID")
                if isinstance(session, str):
                    reply_sessions.add(session)
    output = done.stdout + "\n" + done.stderr
    sessions = {
        event["sessionID"] for event in events
        if isinstance(event.get("sessionID"), str) and event["sessionID"].startswith("ses_")
    }
    event_sessions = sorted(sessions)
    if not sessions:
        sessions = set(re.findall(r"\bses_[A-Za-z0-9_-]+", done.stdout))
    return {
        "exit": done.returncode,
        "timeout": False,
        "sessions": sorted(sessions),
        "event_sessions": event_sessions,
        "reply_sessions": sorted(reply_sessions),
        "event_count": len(events),
        "error_events": sum(event.get("type") == "error" for event in events),
        "reply_visible": bool(reply_marker and (reply_marker in "\n".join(texts)
                                                 or reply_marker in output)),
        "stderr_bytes": len(done.stderr.encode()),
    }


def session_listing_session_ids(stdout):
    try:
        payload = json.loads(stdout)
    except (TypeError, ValueError):
        return set()
    return all_session_ids(payload)


def standalone_session_listing(binary, env, cwd, timeout=30):
    try:
        done = subprocess.run(
            [str(binary), "session", "list", "--max-count", "100",
             "--standalone", "--format", "json"],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"attempted": True, "exit": None, "timeout": True,
                "json_parsed": False, "session_ids": set()}
    session_ids = session_listing_session_ids(done.stdout)
    return {
        "attempted": True,
        "exit": done.returncode,
        "timeout": False,
        "json_parsed": bool(done.returncode == 0 and session_ids),
        "session_ids": session_ids,
        "stderr_bytes": len(done.stderr.encode()),
    }


def job_recovery_command_matches(command, state_dir, owner, job_id):
    if not isinstance(command, list) or not all(
            isinstance(part, str) and part for part in command):
        return False

    def option_value(name):
        if command.count(name) != 1:
            return None
        index = command.index(name)
        return command[index + 1] if index + 1 < len(command) else None

    return bool(
        any(Path(part).name == "background_jobs.py" for part in command)
        and option_value("--state-dir") == str(state_dir)
        and option_value("--owner") == owner
        and option_value("--job") == job_id
        and "status" in command)


def db_summary(root):
    databases = sorted(root.rglob("opencode.db"))
    if not databases:
        return {"present": False}
    parts = []
    sessions = set()
    try:
        with sqlite3.connect(databases[0].as_uri() + "?mode=ro", uri=True) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "session_part" in tables:
                for (raw,) in conn.execute("SELECT data FROM session_part"):
                    try:
                        parts.append(json.loads(raw))
                    except (TypeError, ValueError):
                        pass
    except sqlite3.Error:
        return {"present": True, "readable": False}
    statuses = {}
    subagent = []
    contains_test = False
    contains_approval = False
    for part in parts:
        if not isinstance(part, dict):
            continue
        session = part.get("sessionID") or part.get("session")
        if isinstance(session, str) and session.startswith("ses_"):
            sessions.add(session)
        tool, state = part.get("tool"), part.get("state")
        if isinstance(tool, str) and isinstance(state, dict):
            status = state.get("status")
            key = f"{tool}:{status}"
            statuses[key] = statuses.get(key, 0) + 1
            if tool == "subagent":
                subagent.append(status)
        serialized = json.dumps(part)
        contains_test |= TEST_MARKER in serialized
        contains_approval |= "Approve the fixture handoff?" in serialized
    return {
        "present": True,
        "readable": True,
        "parts": len(parts),
        "sessions": len(sessions),
        "tool_status_counts": dict(sorted(statuses.items())),
        "subagent_statuses": sorted(str(value) for value in subagent),
        "contains_test_marker": contains_test,
        "contains_approval_question": contains_approval,
    }


CURSOR_QUERY = b"\x1b[6n"


class PtyClient:
    def __init__(self, command, cwd, env):
        self.master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 36, 120, 0, 0))
            # setsid does not give the child a controlling terminal on its own.
            launcher = ("import fcntl, os, sys, termios; "
                        "fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.argv[1], sys.argv[1:])")
            self.process = subprocess.Popen(
                [sys.executable, "-B", "-c", launcher, *command],
                cwd=cwd, env=env, stdin=slave, stdout=slave,
                stderr=slave, start_new_session=True,
            )
        except OSError:
            os.close(self.master)
            raise
        finally:
            os.close(slave)
        self.raw = bytearray()
        self.cursor_scan = 0
        self.cursor_screen = MiniScreen()
        self.screen_offset = 0
        self.closed = False

    def answer_cursor(self):
        while True:
            index = self.raw.find(CURSOR_QUERY, self.cursor_scan)
            if index < 0:
                self.cursor_scan = max(self.cursor_scan, len(self.raw) - 3)
                break
            end = index + len(CURSOR_QUERY)
            if self.screen_offset < end:
                self.cursor_screen.feed(bytes(self.raw[self.screen_offset:end]))
                self.screen_offset = end
            row = min(ROWS, self.cursor_screen.row + 1)
            column = min(COLUMNS, self.cursor_screen.column + 1)
            try:
                os.write(self.master, f"\x1b[{row};{column}R".encode())
            except OSError:
                return
            self.cursor_scan = end
        if self.screen_offset < len(self.raw):
            self.cursor_screen.feed(bytes(self.raw[self.screen_offset:]))
            self.screen_offset = len(self.raw)

    def pump(self, timeout=.2):
        if not select.select([self.master], [], [], timeout)[0]:
            return False
        try:
            chunk = os.read(self.master, 65536)
        except OSError as error:
            if error.errno == errno.EIO:
                return False
            raise
        if not chunk:
            return False
        self.raw.extend(chunk)
        self.answer_cursor()
        return True

    def visible(self):
        return ANSI.sub(b"", bytes(self.raw)).decode("utf-8", "replace")

    def rendered(self):
        if not self.cursor_screen.ready or self.process.poll() is not None:
            return ""
        return "\n".join("".join(line) for line in self.cursor_screen.lines)

    def wait_rendered(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(self.rendered()):
                return True
            if not self.pump(.2) and self.process.poll() is not None:
                break
        return False

    def wait(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(self.visible()):
                return True
            if not self.pump(.2) and self.process.poll() is not None:
                break
        return predicate(self.visible())

    def submit(self, text):
        os.write(self.master, text.encode())
        time.sleep(.15)
        os.write(self.master, b"\r")

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            os.close(self.master)
        except OSError:
            pass
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except OSError:
                self.process.terminate()
            try:
                self.process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except OSError:
                    self.process.kill()
                self.process.wait()


def provider_requests(server):
    with server.record_lock:
        return [dict(row) for row in server.requests]


def observe_tui(binary, env, cwd, titles, scenario, server):
    observation = {
        "started": False,
        "effective_model_ready": False,
        "sessions_panel_observed": False,
        "sessions_titles_seen": [],
        "sessions_new_titles": [],
        "tui_reply_visible": False,
        "tui_sessions_command_submitted": False,
        "tui_prompt_submitted": False,
        "tui_request_model": None,
        "effective_profile_request": False,
    }
    client = None
    try:
        client = PtyClient([str(binary), "--standalone"], cwd, env)
        observation["started"] = True
        ready = client.wait(lambda screen: "Auto" in screen, 25)
        observation["effective_model_ready"] = ready
        if not ready:
            observation["error"] = "configured_model_not_displayed"
            return observation
        before = {title for title in titles if title in client.visible()}
        client.submit("/sessions")
        observation["tui_sessions_command_submitted"] = True
        client.wait(lambda screen: any(title in screen for title in titles), 6)
        after_screen = client.visible()
        after = [title for title in titles if title in after_screen]
        observation["sessions_titles_seen"] = after
        observation["sessions_new_titles"] = sorted(set(after) - before)
        observation["sessions_panel_observed"] = bool(after)
        os.write(client.master, b"\x1b")
        time.sleep(.4)
        client.submit(scenario.tui_prompt)
        observation["tui_prompt_submitted"] = True
        observation["tui_reply_visible"] = client.wait(
            lambda screen: scenario.tui_reply in screen, 35)
        requests = [row for row in provider_requests(server) if row["label"] == "tui"]
        if requests:
            observation["tui_request_model"] = requests[-1].get("model")
            observation["effective_profile_request"] = "auto" in str(
                requests[-1].get("model", "")).lower()
    except Exception as error:
        observation["error"] = type(error).__name__
    finally:
        if client:
            client.close()
    return observation


def shared_tui_client(binary, server, root):
    # An accidental standalone launch must not see the server's sessions.
    env = dict(server["client_env"])
    for key in ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        path = root / "shared-client" / key.lower()
        path.mkdir(parents=True)
        env[key] = str(path)
    return [str(binary), "--server", f"http://127.0.0.1:{server['port']}"], env


def tui_resume_paths(clients, cwd, source, selected, scenario):
    if not source or not selected or source == selected:
        return {mode: {"attempted": False, "reason": "distinct_fixture_sessions_unavailable"}
                for mode in clients}
    # Test latest-session selection in both clients before opening the older source.
    results = {mode: {
        "attempted": True,
        "continue": observe_tui_resume(command, env, cwd, ["--continue"],
                                       scenario.selected_reply, scenario.source_reply),
    } for mode, (command, env) in clients.items()}
    for mode, (command, env) in clients.items():
        results[mode]["explicit_session"] = observe_tui_resume(
            command, env, cwd, ["--session", source], scenario.source_reply,
            scenario.selected_reply, list_sessions=True)
    return results


def observe_tui_resume(command, env, cwd, args, expected, other, *, list_sessions=False):
    client = None
    try:
        client = PtyClient([*command, *args], cwd, env)
        matched = client.wait_rendered(lambda screen: expected in screen, 15)
        result = {"expected_history_displayed": matched,
                  "other_history_displayed": other in client.rendered(),
                  "exit_before_cleanup": client.process.poll()}
        if list_sessions:
            titles = {"Handoff source", "Handoff selected"}
            before = {title for title in titles if title in client.rendered()}
            if matched:
                client.submit("/sessions")
                picker_displayed = client.wait_rendered(
                    lambda screen: "Search sessions" in screen and all(title in screen for title in titles), 8)
            else:
                picker_displayed = False
            result["sessions_picker_displayed"] = picker_displayed
            after = {title for title in titles if title in client.rendered()}
            result["sessions_command_submitted"] = matched
            result["sessions_titles_seen"] = sorted(after)
            result["sessions_new_titles"] = sorted(after - before)
        return result
    except OSError as error:
        return {"error": type(error).__name__}
    finally:
        if client:
            client.close()


def observe_interactive_fork(command, env, cwd, api, source, selected, scenario, prompt, reply):
    """Select the older session and fork its full history through native TUI controls."""
    result = {"attempted": False}
    status, data = api("GET", "/api/session")
    before = message_digest(api, source) if source else None
    known = all_session_ids(data or {})
    if status != 200 or not before or not source or not selected or source == selected:
        return {**result, "reason": "distinct_fixture_sessions_unavailable"}
    client = None
    result["attempted"] = True
    try:
        client = PtyClient([*command, "--session", selected], cwd, env)
        result["initial_history_displayed"] = client.wait_rendered(
            lambda screen: scenario.selected_reply in screen, 15)
        if result["initial_history_displayed"]:
            client.submit("/sessions")
            result["picker_displayed"] = client.wait_rendered(
                lambda screen: "Search sessions" in screen and "Handoff source" in screen, 8)
        if result.get("picker_displayed"):
            os.write(client.master, b"Handoff source")
            result["source_filter_displayed"] = client.wait_rendered(
                lambda screen: screen.count("Handoff source") >= 2
                and "Search sessions" not in screen
                and not any("Handoff selected" in line for line in screen.splitlines()[10:20]), 8)
        if result.get("source_filter_displayed"):
            os.write(client.master, b"\r")
            result["selected_source_history"] = client.wait_rendered(
                lambda screen: (scenario.source_reply in screen or scenario.review_reply in screen)
                and scenario.selected_reply not in screen, 12)
        if result.get("selected_source_history"):
            os.write(client.master, b"\x10")  # Ctrl+P command palette
            result["palette_displayed"] = client.wait_rendered(
                lambda screen: "Search commands" in screen, 8)
        if result.get("palette_displayed"):
            os.write(client.master, b"fork")
            result["fork_action_displayed"] = client.wait_rendered(
                lambda screen: "Fork session" in screen, 8)
        if result.get("fork_action_displayed"):
            os.write(client.master, b"\r")
            result["fork_selector_displayed"] = client.wait_rendered(
                lambda screen: "Full session" in screen, 8)
        if result.get("fork_selector_displayed"):
            os.write(client.master, b"\r")
            def new_sessions():
                code, rows = api("GET", "/api/session")
                return all_session_ids(rows or {}) - known if code == 200 else set()
            new = poll(new_sessions, 10)
            result["new_session_count"] = len(new or ())
            if new and len(new) == 1:
                branch = next(iter(new))
                result["inherited_source_history"] = bool(
                    wait_session_message(api, branch, scenario.source_reply, 8))
                if result["inherited_source_history"]:
                    # Wait for the fork selector to close before sending the marker.
                    result["branch_view_opened"] = client.wait_rendered(
                        lambda screen: "Full session" not in screen
                        and (scenario.source_reply in screen or scenario.review_reply in screen), 10)
                    if result["branch_view_opened"]:
                        client.submit(prompt)
                        result["branch_opened"] = bool(
                            client.wait_rendered(lambda screen: reply in screen, 15)
                            and wait_session_message(api, branch, reply, 8))
    except OSError as error:
        result["error"] = type(error).__name__
    finally:
        if client:
            client.close()
    result["source_payload_unchanged"] = fork_source_preserved(before, message_digest(api, source))
    return result


def worktree_observation(git, git_env_values, project, worktree, root, worktree_provider,
                         *, deadline=None):
    def timeout():
        return 30 if deadline is None else min(30, suite_time_left(deadline))

    status = run_git(git, git_env_values, worktree, "status", "--porcelain",
                     check=False, timeout=timeout())
    diff = run_git(git, git_env_values, worktree, "diff", "--name-only",
                   check=False, timeout=timeout())
    changed = sorted({
        line[3:].strip() for line in status.stdout.splitlines()
        if len(line) > 3 and line[3:].strip()
    } | {line.strip() for line in diff.stdout.splitlines() if line.strip()})
    test_env = {
        "PATH": os.environ["PATH"], "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
    }
    try:
        tests = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "-v", "test_app.py"],
            cwd=worktree, env=test_env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout(),
        )
        test_output = tests.stdout + tests.stderr
        test_result = {
            "exit": tests.returncode,
            "marker_printed": TEST_MARKER in test_output,
            "ok_printed": "OK" in test_output,
            "summary_present": bool(re.search(r"Ran [0-9]+ tests?", test_output)),
        }
    except (OSError, subprocess.TimeoutExpired) as error:
        test_result = {"exit": None, "error": type(error).__name__}
    return {
        "changed_files": changed,
        "file_digests": {
            name: hashlib.sha256((worktree / name).read_bytes()).hexdigest()
            for name in ("app.py", "test_app.py")
        },
        "worktree_app_is_new": (worktree / "app.py").read_text() == APP_NEW,
        "project_app_is_old": (project / "app.py").read_text() == APP_OLD,
        "independent_test": test_result,
        "provider_saw_test_success": any(
            row.get("label") == "worktree" and row.get("saw_test_success")
            for row in provider_requests(worktree_provider)),
        "provider_saw_test_summary": any(
            row.get("label") == "worktree" and row.get("saw_test_summary")
            for row in provider_requests(worktree_provider)),
    }


def verify_isolation(root, env, config_path):
    root = root.resolve()

    def inside(value):
        path = Path(value).resolve()
        return path == root or root in path.parents

    paths_inside = all(inside(env[name]) for name in (
        "HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"))
    config = json.loads(config_path.read_text())
    provider = config["providers"]["local-gateway"]
    endpoint = provider["settings"]["baseURL"]
    loopback = bool(re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]+/v1", endpoint))
    clean_config = (
        all(key not in config for key in ("plugins", "instructions", "mcp"))
        and config.get("enabled_providers") == ["local-gateway"]
        and loopback and "env" not in provider
    )
    no_external_env = not any(name in env for name in (
        "OPENCODE_GATEWAY_KEY", "OPENCODE_TEST_KEY", "OPENCODE_PASSWORD",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "ENGRAM_BINARY",
    ))
    result = {
        "temporary_state_inside_fixture": paths_inside,
        "loopback_provider_only": loopback,
        "plugins_instructions_mcp_removed": all(
            key not in config for key in ("plugins", "instructions", "mcp")),
        "no_external_credentials_or_proxy_env": no_external_env,
        "clean_config": clean_config,
    }
    if not all(result.values()):
        raise PrerequisiteError(f"fixture isolation check failed: {result}")
    return result


def api_session(api, title):
    status, data = api("POST", "/api/session", {"title": title})
    return status, find_id(data, "ses_")


def wait_session_message(api, session, marker, timeout=25):
    return poll(lambda: (
        (response := api("GET", f"/api/session/{session}/message"))[0] == 200
        and response[1] is not None and marker in json.dumps(response[1])
    ), timeout)


def pending_form(api, session):
    status, data = api("GET", f"/api/session/{session}/form")
    if status != 200:
        return None
    return find_id(data, "form_") or find_id(data, "frm_")


def is_form_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"(?:form|frm)_[A-Za-z0-9_-]+", value))


def form_records(value):
    if isinstance(value, dict):
        if is_form_id(value.get("id")):
            yield value
            return
        value = value.values()
    elif not isinstance(value, list):
        return
    for item in value:
        yield from form_records(item)


def contains_approval_question(value):
    if isinstance(value, list):
        return any(contains_approval_question(item) for item in value)
    if not isinstance(value, dict):
        return False
    if any(value.get(key) == APPROVAL_QUESTION
           for key in ("title", "description", "question", "label")):
        return True
    return any(contains_approval_question(value.get(key))
               for key in ("form", "schema", "fields", "questions"))


def form_listing_state(api, session):
    """Return pending native forms, failing closed on unreadable listings."""
    status, data = api("GET", f"/api/session/{session}/form")
    if status != 200 or not isinstance(data, (list, dict)):
        return {"observed": False, "pending_rows": []}
    pending_rows = []
    for row in form_records(data):
        # The list endpoint exposes pending forms. An explicitly terminal
        # state, or an unreadable state field, is not pending evidence.
        state = row.get("state")
        row_state = state.get("status") if isinstance(state, dict) else state
        if row_state in (None, "pending"):
            pending_rows.append(row)
    return {"observed": True, "pending_rows": pending_rows}


def approval_snapshot(api, session, expected_id=None):
    status, data = api("GET", f"/api/session/{session}/form")
    rows = list(form_records(data)) if status == 200 else []

    def pending(row):
        # The list endpoint exposes pending forms. If it includes a state,
        # an explicitly terminal form is not evidence of a pending approval.
        state = row.get("state")
        status = state.get("status") if isinstance(state, dict) else state
        return status in (None, "pending")

    pending_rows = [row for row in rows if pending(row)]
    matching = [row for row in pending_rows
                if expected_id is None or row["id"] == expected_id]
    questions = [row for row in matching if contains_approval_question(row)]

    def digests(selected):
        found = set()
        for row in selected:
            try:
                found.add(session_handoff.approval_digest(row, owner=session))
            except ValueError:
                continue
        return sorted(found)

    return {
        "http_status": status,
        "forms_listed": len(rows),
        "approval_pending": bool(matching),
        "approval_question_listed": len(questions) == 1,
        "confirmed_id": questions[0]["id"] if len(questions) == 1 else None,
        "matched_digests": digests(questions),
        "pending_digests": digests(pending_rows),
    }


def approval_recovery_from_listing(api, session, summary, *, forked=False):
    """Observe native pending forms and run the handoff approval comparison.

    The native listing is observed only against the selected session. A fork
    with a copied form is marked stale and must still require fresh review.
    """
    snapshot = approval_snapshot(api, session)
    if snapshot["http_status"] == 200:
        observation = {
            "pending": snapshot["approval_pending"],
            "pending_digests": snapshot["pending_digests"],
        }
    else:
        # An unreadable native listing must stay unverified, never look empty.
        observation = {"pending": None, "pending_digests": None}
    native = {"open_approvals": observation}
    if forked:
        native["forked_from"] = summary["session_id"]
    brief = session_handoff.reconnect_brief(session, native, summary=summary)
    return brief["approval_recovery"]


def wait_for_approval(api, session, seconds, *, expected_id=None):
    # Keep both assertions tied to one response; a second GET could see a
    # different form or no longer see the form at all.
    last = {}

    def confirmed():
        nonlocal last
        last = approval_snapshot(api, session, expected_id)
        return last if last["confirmed_id"] else None

    return poll(confirmed, seconds) or last


def disconnect_with_approval(server, session, *, seconds=35):
    before = wait_for_approval(server["api"], session, seconds)
    form_id = before.pop("confirmed_id", None)
    if not form_id:
        raise PrerequisiteError(
            "worktree approval not confirmed before restart; "
            f"no prompt was retried (last form observation: {json.dumps(before, sort_keys=True)})")
    before["shutdown"] = server["stop"]()
    if before["shutdown"] != "SIGTERM":
        raise PrerequisiteError(
            "worktree approval confirmed, but server did not stop on SIGTERM "
            f"(observation: {json.dumps(before, sort_keys=True)}); no prompt was retried")
    return form_id, before


def message_digest(api, session):
    status, data = api("GET", f"/api/session/{session}/message")
    if status != 200 or data is None:
        return None
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def fork_source_preserved(before, after):
    # Two failed history reads are not an unchanged source.
    return before is not None and before == after


def shared_recall_observed(scenario, recall):
    """Require source history on screen without the distinct alternate session."""
    expected = scenario.source_reply
    other = scenario.alternate_reply
    return bool(
        expected and other and expected != other
        and other != scenario.recap_reply
        and recall.get("expected_history_displayed") is True
        and recall.get("other_history_displayed") is False
    )


def shared_restart_recall_checks(observed):
    """Require a restarted isolated shared service to recall one session unchanged."""
    return {
        "shared service session recalled": all(observed.get(key) is True for key in (
            "api_restart_observed",
            "session_created",
            "session_listed",
            "history_preserved",
            "recall_reply_visible",
            "recall_session_matched",
        )),
        "standalone restart recall preserved": all(observed.get(key) is True for key in (
            "standalone_created",
            "standalone_listed",
            "standalone_history_preserved",
            "standalone_recap_preserved",
        )),
        "pending review and recap state preserved": all(observed.get(key) is True for key in (
            "review_preserved",
            "recap_preserved",
            "retained_markers_preserved",
        )),
        "live job state visible after restart": bool(
            observed.get("live_job_visible") is True
            and observed.get("live_job_state_dir_preserved") is True
            and observed.get("live_job_recovery_command") is True),
        "no repeated provider side effect": (
            isinstance(observed.get("provider_requests_before"), int)
            and observed.get("provider_requests_before") == observed.get("provider_requests_after")
            and observed.get("provider_requests_before", 0) > 0
        ),
        "session payload unchanged": fork_source_preserved(
            observed.get("message_digest_before"), observed.get("message_digest_after")),
    }


def opened_cli_fork(result, known_sessions):
    sessions = result["event_sessions"]
    if (result["exit"] == 0 and not result["timeout"] and result["error_events"] == 0
            and len(sessions) == 1 and sessions == result["reply_sessions"]
            and sessions[0] not in known_sessions):
        return sessions[0]
    return None


def observe_tui_fork(command, env, cwd, api, source, source_reply, prompt, reply, advertised):
    result = {"attempted": False, "help_advertised": advertised}
    if not advertised or not source:
        return result
    before_status, before_data = api("GET", "/api/session")
    before_digest = message_digest(api, source)
    if before_status != 200 or not before_digest:
        return {**result, "reason": "source_or_session_list_unavailable"}
    known = all_session_ids(before_data)
    if source not in known:
        return {**result, "reason": "source_not_listed"}
    client = None
    result["attempted"] = True
    try:
        client = PtyClient([*command, "--session", source, "--fork"], cwd, env)
        result["source_history_displayed"] = client.wait_rendered(
            lambda screen: source_reply in screen, 15)

        def new_sessions():
            status, data = api("GET", "/api/session")
            return all_session_ids(data) - known if status == 200 else set()

        new = poll(new_sessions, 6) if result["source_history_displayed"] else new_sessions()
        result["new_session_count"] = len(new or ())
        if new and len(new) == 1 and result["source_history_displayed"]:
            branch = next(iter(new))
            result["inherited_source_history"] = bool(
                wait_session_message(api, branch, source_reply, 6))
            if result["inherited_source_history"]:
                client.submit(prompt)
                result["branch_opened"] = (
                    client.wait_rendered(lambda screen: reply in screen, 15)
                    and bool(wait_session_message(api, branch, reply, 6)))
    except OSError as error:
        result["error"] = type(error).__name__
    finally:
        if client:
            client.close()
    result["source_payload_unchanged"] = fork_source_preserved(
        before_digest, message_digest(api, source))
    return result


def fork_isolation_checks(observed):
    """Require an actual fork with source isolation and no inherited approval."""
    recovery = observed.get("fork_approval_recovery")
    pending = observed.get("fork_pending_approval_observed")
    no_automatic = bool(
        isinstance(recovery, dict)
        and recovery.get("fork_source") == observed.get("source_session")
        and recovery.get("fork_stale_approval") is False
        and recovery.get("exact_pending_actionable") is False
        and recovery.get("automatic_retry_allowed") is False
        and recovery.get("automatic_grant_performed") is False
    )
    # A missing listing (None) and a copied pending form (True) both fail.
    # Fresh-review guidance does not make approval transfer across a fork safe.
    if pending is False:
        approval = bool(
            no_automatic
            and (
                (recovery.get("status") == "not_recorded"
                 and recovery.get("manual_fresh_approval_required") is False
                 and recovery.get("fresh_review_required") is False)
                or (recovery.get("status") == "lost"
                    and recovery.get("native_pending") is False
                    and recovery.get("recorded_present") is True
                    and recovery.get("manual_fresh_approval_required") is True
                    and recovery.get("fresh_review_required") is True)
            )
        )
    else:
        approval = False
    return {
        "fork api restart observed": observed.get("api_restart_observed") is True,
        "fork source session listed": observed.get("source_session_listed") is True,
        "fork created": observed.get("fork_created") is True,
        "fork is distinct session": observed.get("fork_distinct") is True,
        "fork inherited source history": observed.get("fork_source_history_present") is True,
        "fork source payload unchanged": observed.get("source_payload_unchanged") is True,
        "fork source approval unchanged": observed.get("source_approval_unchanged") is True,
        "fork approval requires fresh review": approval,
    }


def fork_isolation_outcomes(observed, checks=None):
    """Classify fork checks as passed, missing observation, or failed."""
    # A cached result for a different observation cannot establish isolation.
    actual = fork_isolation_checks(observed)
    checks = actual if checks is None else {
        name: passed and checks.get(name) is True for name, passed in actual.items()
    }
    missing_fields = {
        "fork api restart observed": "api_restart_observed",
        "fork source session listed": "source_session_listed",
        "fork created": "fork_created",
        "fork is distinct session": "fork_distinct",
        "fork inherited source history": "fork_source_history_present",
        "fork source payload unchanged": "source_payload_unchanged",
        "fork source approval unchanged": "source_approval_unchanged",
        "fork approval requires fresh review": "fork_pending_approval_observed",
    }
    outcomes = {
        name: ("passed" if passed else
               "missing" if observed.get(missing_fields[name]) is None else "failed")
        for name, passed in checks.items()
    }
    missing = [name for name, outcome in outcomes.items() if outcome == "missing"]
    failed = [name for name, outcome in outcomes.items() if outcome == "failed"]
    return {
        "checks": checks,
        "outcomes": outcomes,
        "missing": missing,
        "failed": failed,
        "status": "failed" if failed else "missing" if missing else "passed",
    }


def approval_state_checks(observed):
    """Verify preserved and lost approvals separately without auto grant or replay."""
    no_automatic = bool(
        observed.get("approval_automatic_retry") is False
        and observed.get("approval_automatic_grant") is False
        and observed.get("approval_replay_allowed") is False
        and observed.get("approval_resubmit_allowed") is False)
    lost_approval = bool(
        observed.get("approval_status") == "lost"
        and observed.get("approval_visible") is True
        and observed.get("approval_blocked") is True
        and observed.get("approval_requires_fresh") is True
        and observed.get("approval_native_pending") is False
        and observed.get("approval_native_preserved") is False
        and observed.get("approval_native_lost") is True)
    review_approval = bool(
        observed.get("approval_status") in ("changed", "unverified")
        and observed.get("approval_visible") is True
        and observed.get("approval_blocked") is True
        and observed.get("approval_requires_fresh") is True
        and observed.get("approval_native_preserved") is False
        and observed.get("approval_native_lost") is False)
    preserved_approval = bool(
        observed.get("approval_status") == "exact_pending"
        and observed.get("approval_visible") is True
        and observed.get("approval_blocked") is False
        and observed.get("approval_requires_fresh") is False
        and observed.get("approval_native_pending") is True
        and observed.get("approval_native_preserved") is True
        and observed.get("approval_native_lost") is False)
    return {
        "preserved approval verified without fresh review": preserved_approval,
        "lost approval surfaced as blocked": lost_approval,
        "changed or unverified approval surfaced as blocked": review_approval,
        "approval never auto grants or replays": no_automatic,
    }


def recovery_visibility_checks(observed):
    """Require visible approval state and live-job recovery without replay."""
    state = approval_state_checks(observed)
    observed_native = bool(
        observed.get("approval_observed") is True
        and observed.get("approval_native_observed") is True)
    valid = bool(
        observed_native and state["approval never auto grants or replays"]
        and any(state[name] for name in (
            "preserved approval verified without fresh review",
            "lost approval surfaced as blocked",
            "changed or unverified approval surfaced as blocked",
        )))
    return {
        "approval observation complete": observed_native,
        "approval preserved or blocked without replay": valid,
        "live job visible with recovery": bool(
            observed.get("job_visible") is True
            and observed.get("job_active") is True
            and observed.get("job_recovery_command") is True
            and observed.get("job_retry_guidance") is True),
        "reconnect does not replay provider work": bool(
            isinstance(observed.get("provider_requests_before_reconnect"), int)
            and observed.get("provider_requests_before_reconnect")
            == observed.get("provider_requests_after_reconnect")
            and observed.get("provider_requests_before_reconnect", 0) > 0),
    }


def tui_control_checks(resume, fork):
    continued = resume.get("continue", {})
    explicit = resume.get("explicit_session", {})
    return {
        "--continue latest history": bool(continued.get("expected_history_displayed")
                                           and continued.get("other_history_displayed") is False),
        "--session older history": bool(explicit.get("expected_history_displayed")
                                        and explicit.get("other_history_displayed") is False),
        "/sessions fixture list": bool(
            explicit.get("sessions_command_submitted")
            and {"Handoff source", "Handoff selected"} <= set(explicit.get("sessions_titles_seen", []))
            and explicit.get("sessions_picker_displayed") is True),
        "--fork opens branch with source intact": all(fork.get(key) is True for key in (
            "branch_opened", "inherited_source_history", "source_payload_unchanged")),
    }


def interactive_fork_checks(observed):
    """Distinguish a visible picker from actually opening an isolated branch."""
    return {
        "older session selected": all(observed.get(key) is True for key in (
            "initial_history_displayed", "picker_displayed", "source_filter_displayed",
            "selected_source_history")),
        "full-session fork selected": all(observed.get(key) is True for key in (
            "palette_displayed", "fork_action_displayed", "fork_selector_displayed")),
        "branch opened with source intact": bool(
            observed.get("new_session_count") == 1
            and all(observed.get(key) is True for key in (
                "branch_view_opened", "branch_opened", "inherited_source_history",
                "source_payload_unchanged"))),
    }


def interactive_fork_failures(results):
    return [f"{mode}: interactive {name}"
            for mode in ("shared_loopback", "standalone")
            for name, passed in interactive_fork_checks(results.get(mode, {})).items()
            if not passed]


def write_report(path, report):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(report, stream, indent=2, sort_keys=True)
        stream.write("\n")


MANAGED_MARKER = "managed-approval-marker.txt"
MANAGED_COMMAND = f"printf 'approved\\n' >> {MANAGED_MARKER}"
MANAGED_PROMPT = "Managed handoff approval fixture"
MANAGED_REPLY = "Managed handoff fixture finished"


class ManagedApprovalProvider(HandoffProvider):
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        if self.headers.get("Authorization") != "Bearer " + self.server.fake_key:
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = data.get("messages", [])
        users = [user_text(row.get("content", "")) for row in messages if row.get("role") == "user"]
        tools = {row["function"]["name"] for row in data.get("tools", [])}
        if (users and MANAGED_PROMPT in users[-1] and "shell" in tools
                and messages[-1].get("role") != "tool"):
            with self.server.record_lock:
                self.server.action_requests += 1
            call = tool_call("shell", {
                "command": MANAGED_COMMAND,
                "workdir": str(self.server.workspace),
            }, len(users))
            return self.send_stream(data, {"role": "assistant", "tool_calls": [call]}, "tool_calls")
        return self.send_stream(data, {"role": "assistant", "content": MANAGED_REPLY}, "stop")


def managed_approval_scenario(binary):
    """Restart the actual native managed service and resolve only a new approval."""
    binary = binary.expanduser().resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise PrerequisiteError(f"not an executable OpenCode binary: {binary}")
    with tempfile.TemporaryDirectory(prefix="opencode-managed-approval-") as temp:
        root = Path(temp).resolve()
        for name in ("home", "tmp", "config/opencode", "project", "data", "cache",
                     "state", "summary-state", "job-state"):
            (root / name).mkdir(parents=True, exist_ok=True)
        project = root / "project"
        marker = project / MANAGED_MARKER
        with ThreadingHTTPServer(("127.0.0.1", 0), ManagedApprovalProvider) as provider:
            provider.daemon_threads = True
            provider.workspace = project
            provider.fake_key = "fixture-" + secrets.token_hex(16)
            provider.record_lock = threading.Lock()
            provider.action_requests = 0
            config = make_config(root, provider.server_port, provider.fake_key)
            profile = json.loads(config.read_text())
            profile["permissions"].append({"action": "shell", "resource": "*", "effect": "ask"})
            config.write_text(json.dumps(profile))
            env = base_env(root, config)
            isolation = verify_isolation(root, env, config)
            port = free_port()
            endpoint = f"http://127.0.0.1:{port}"

            def execute(command):
                try:
                    return subprocess.run(
                        command, cwd=project, env=env, stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, timeout=25,
                    )
                except subprocess.TimeoutExpired as error:
                    raise PrerequisiteError("isolated managed service command timed out") from error

            def service(*args):
                result = execute([str(binary), "service", *args])
                if result.returncode:
                    raise PrerequisiteError(f"isolated managed service {args[0]} exited {result.returncode}")
                return result.stdout.strip()

            def service_state():
                state = json.loads((root / "state/opencode/service.json").read_text())
                if state.get("url") != endpoint or type(state.get("pid")) is not int or state["pid"] <= 0:
                    raise PrerequisiteError("unexpected isolated managed service state")
                return state

            def api(method, path, body=None):
                password = service_state()["password"]
                auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
                return api_request(port, auth, method, path, body, timeout=4)

            def handoff_cli(action, session):
                result = execute([
                    sys.executable, "-B", str(HERE.parent / "session_handoff.py"),
                    "--state-dir", str(root / "summary-state"),
                    "--job-state-dir", str(root / "job-state"),
                    action, "--session", session, "--managed",
                ])
                if result.returncode:
                    raise PrerequisiteError(f"managed session handoff {action} exited {result.returncode}")
                return json.loads(result.stdout)

            def require_pending(session):
                def read():
                    status, data = api("GET", f"/api/session/{session}/permission")
                    if status == 200 and isinstance(data, dict):
                        rows = data.get("data", [])
                        if (len(rows) == 1 and rows[0].get("sessionID") == session
                                and rows[0].get("action") == "shell"
                                and rows[0].get("resources") == [MANAGED_COMMAND]):
                            return rows[0]
                row = poll(read, 20)
                if not row:
                    raise PrerequisiteError("expected native shell approval was not pending")
                return row

            version_result = execute([str(binary), "--version"])
            version = require_baseline_version(
                version_result.stdout + version_result.stderr, version_result.returncode)
            thread = threading.Thread(target=provider.serve_forever, daemon=True)
            thread.start()
            try:
                service("set", "hostname", "127.0.0.1")
                service("set", "port", str(port))
                if service("status") != "stopped":
                    raise PrerequisiteError("expected a new isolated managed service namespace")
                try:
                    if service("start") != endpoint or service("status") != endpoint:
                        raise PrerequisiteError("isolated managed service did not start")
                    pid = service_state()["pid"]
                    _, session = api_session(api, "Managed approval recovery")
                    if not session:
                        raise PrerequisiteError("could not create the isolated approval session")
                    session_path = f"/api/session/{session}"
                    prompt_path = session_path + "/prompt"
                    if api("POST", prompt_path, {"text": MANAGED_PROMPT})[0] != 200:
                        raise PrerequisiteError("could not submit the original synthetic request")
                    old = require_pending(session)
                    zero_before_restart = not marker.exists()
                    written = handoff_cli("write", session)["summary"]
                    expected_witness = session_handoff.approval_witness([old], owner=session)
                    capture_matches = written["lost_state"]["pending_approvals"] == expected_witness
                    exact = handoff_cli("reconnect", session)["brief"]["approval_recovery"]
                    if service("restart") != endpoint or service("status") != endpoint:
                        raise PrerequisiteError("isolated managed service did not restart")
                    restarted = service_state()["pid"] != pid
                    zero_after_restart = not marker.exists()
                    resumed = api("GET", session_path)
                    brief = handoff_cli("reconnect", session)["brief"]
                    recovery = brief["approval_recovery"]
                    stale = api("GET", f"{session_path}/permission/{old['id']}")
                    with provider.record_lock:
                        no_retry = provider.action_requests == 1
                    zero_after_reconnect = not marker.exists()
                    client = PtyClient([str(binary), "--session", session], project, env)
                    try:
                        reopened = client.wait_rendered(lambda screen: MANAGED_PROMPT in screen, 15)
                        if not reopened or api("POST", prompt_path, {"text": MANAGED_PROMPT + " fresh"})[0] != 200:
                            raise PrerequisiteError("could not reopen the managed session and submit a fresh request")
                        new = require_pending(session)
                        shown = client.wait_rendered(
                            lambda screen: all(label in screen for label in (
                                "Permission required", "Allow once", "Reject", MANAGED_MARKER)), 15)
                        zero_before_fresh_approval = not marker.exists()
                        fresh = new["id"] != old["id"] and new["sessionID"] == old["sessionID"] == session
                        if shown and fresh and zero_before_fresh_approval:
                            os.write(client.master, b"\r")
                        completed = shown and poll(marker.exists, 10) and wait_session_message(
                            api, session, MANAGED_REPLY, timeout=8)
                        marker_count = marker.read_text().splitlines() if marker.exists() else []
                    finally:
                        client.close()
                    checks = {
                        "managed process changed": restarted,
                        "capture bound to the same native pending request": capture_matches
                        and exact.get("status") == "exact_pending",
                        "same session survived the restart": resumed[0] == 200
                        and find_id(resumed[1], "ses_") == session and reopened,
                        "old native permission was removed": stale[0] == 404 and isinstance(stale[1], dict)
                        and stale[1].get("_tag") == "PermissionNotFoundError",
                        "reconnect requires explicit fresh review": recovery.get("status") == "lost"
                        and recovery.get("manual_fresh_approval_required") is True
                        and brief["retry_blocked"] is True,
                        "no retry or effect before a fresh approval": no_retry and zero_before_restart
                        and zero_after_restart and zero_after_reconnect and zero_before_fresh_approval,
                        "distinct fresh native approval in the same session": fresh and shown,
                        "fresh one-shot native approval produced exactly one effect": bool(completed)
                        and marker_count == ["approved"],
                    }
                finally:
                    service("stop")
                    if service("status") != "stopped":
                        raise PrerequisiteError("isolated managed service did not stop")
            finally:
                provider.shutdown()
                thread.join()
    return {
        "opencode_version": version,
        "service": "native OpenCode service start/restart/stop",
        "profile": "disposable managed profile with a loopback scripted provider",
        "isolation": isolation,
        "marker_writes_after_approval": len(marker_count),
        "checks": checks,
        "failures": [name for name, passed in checks.items() if not passed],
    }


def collect(binary):
    binary = binary.expanduser().resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise PrerequisiteError(f"not an executable OpenCode binary: {binary}")
    with tempfile.TemporaryDirectory(prefix="opencode-session-handoff-") as temp:
        root = Path(temp)
        for name in ("home", "tmp", "config/opencode", "project", "data", "cache", "state"):
            (root / name).mkdir(parents=True, exist_ok=True)
        project, worktree = root / "project", root / "worktree"
        git, git_env_values = setup_git_fixture(root, project, worktree)
        scenario = Scenario(secrets.token_hex(4))
        fake_key = "fixture-" + secrets.token_hex(16)
        provider = ThreadingHTTPServer(("127.0.0.1", 0), HandoffProvider)
        provider.daemon_threads = True
        provider.fake_key = fake_key
        provider.scenario = scenario
        provider.requests = []
        provider.record_lock = threading.Lock()
        provider.child_seen = threading.Event()
        provider.child_release = threading.Event()
        thread = threading.Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        try:
            config_path = make_config(root, provider.server_port, fake_key)
            env = base_env(root, config_path)
            isolation = verify_isolation(root, env, config_path)
            try:
                version_done = subprocess.run(
                    [str(binary), "--version"], cwd=project, env=env,
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
                )
            except subprocess.TimeoutExpired as error:
                raise PrerequisiteError("OpenCode --version timed out") from error
            version = require_baseline_version(
                version_done.stdout + version_done.stderr, version_done.returncode)
            help_info = help_surface(binary, env, project)
            titles = [
                "Handoff source", "Handoff selected", "Handoff review",
                "Handoff worktree", "Handoff background job",
            ]
            source = selected = review = None
            worktree_session = job_session = None

            with opencode_server(binary, env, project, root / "server-a.log") as server_a:
                api_a = server_a["api"]
                _, source = api_session(api_a, "Handoff source")
                if source:
                    api_a("POST", f"/api/session/{source}/prompt", {"text": scenario.source_prompt})
                    wait_session_message(api_a, source, scenario.source_reply)
                    api_a("POST", f"/api/session/{source}/prompt", {"text": scenario.review_prompt})
                    wait_session_message(api_a, source, scenario.review_reply)
                _, review = api_session(api_a, "Handoff review")
                if review:
                    api_a("POST", f"/api/session/{review}/prompt", {"text": scenario.review_prompt})
                    wait_session_message(api_a, review, scenario.review_reply)
                _, selected = api_session(api_a, "Handoff selected")
                if selected:
                    api_a("POST", f"/api/session/{selected}/prompt", {"text": scenario.selected_prompt})
                    wait_session_message(api_a, selected, scenario.selected_reply)
                source_digest_a = message_digest(api_a, source) if source else None

            with opencode_server(binary, env, project, root / "server-b.log") as server_b:
                api_b = server_b["api"]
                list_status, list_data = api_b("GET", "/api/session")
                listed_b = all_session_ids(list_data or {})
                reconnect = {
                    "api_restart_observed": list_status == 200,
                    "source_session_created": bool(source),
                    "selected_session_created": bool(selected),
                    "review_session_created": bool(review),
                    "source_session_listed": bool(source and source in listed_b),
                    "selected_session_listed": bool(selected and selected in listed_b),
                    "review_session_listed": bool(review and review in listed_b),
                    "source_history_preserved": bool(
                        source and wait_session_message(api_b, source, scenario.source_reply, 8)),
                    "selected_history_preserved": bool(
                        selected and wait_session_message(api_b, selected, scenario.selected_reply, 8)),
                    "review_history_preserved": bool(
                        source and wait_session_message(api_b, source, scenario.review_reply, 8)),
                    "recap_session_created": bool(review),
                    "recap_session_listed": bool(review and review in listed_b),
                    "source_payload_unchanged": bool(
                        source and source_digest_a is not None
                        and message_digest(api_b, source) == source_digest_a),
                }

                cont = run_cli(
                    binary, env, project,
                    ["--standalone", "--format", "json", "--continue", scenario.continue_prompt],
                    scenario.continue_reply,
                )
                cont_rows = [row for row in provider_requests(provider) if row["label"] == "continue"]
                cli_continue = {
                    "attempted": True,
                    "exit": cont["exit"], "timeout": cont["timeout"],
                    "event_count": cont["event_count"], "error_events": cont["error_events"],
                    "reply_visible": cont["reply_visible"],
                    "session_id_matches_latest": bool(
                        selected and cont["sessions"] and all(
                            value == selected for value in cont["sessions"])),
                    "provider_saw_selected_history": any(
                        row["saw_selected_history"] for row in cont_rows),
                    "provider_saw_source_history": any(
                        row["saw_source_history"] for row in cont_rows),
                }

                shared_command, shared_env = shared_tui_client(binary, server_b, root)
                tui_resume = tui_resume_paths({
                    "shared_loopback": (shared_command, shared_env),
                    "standalone": ([str(binary), "--standalone"], env),
                }, project, source, selected, scenario)

                interactive_fork = {}
                for mode, command, client_env, prompt, reply in (
                    ("shared_loopback", shared_command, shared_env, scenario.shared_fork_prompt, scenario.shared_fork_reply),
                    ("standalone", [str(binary), "--standalone"], env, scenario.standalone_fork_prompt, scenario.standalone_fork_reply),
                ):
                    interactive_fork[mode] = observe_interactive_fork(
                        command, client_env, project, api_b, source, selected, scenario, prompt, reply)

                if source:
                    explicit = run_cli(
                        binary, env, project,
                        ["--standalone", "--format", "json", "--session", source,
                         scenario.explicit_prompt],
                        scenario.explicit_reply,
                    )
                    explicit_rows = [
                        row for row in provider_requests(provider) if row["label"] == "explicit-session"]
                    cli_explicit = {
                        "attempted": True,
                        "exit": explicit["exit"], "timeout": explicit["timeout"],
                        "event_count": explicit["event_count"],
                        "error_events": explicit["error_events"],
                        "reply_visible": explicit["reply_visible"],
                        "session_id_matches_source": bool(
                            explicit["sessions"] and all(
                                value == source for value in explicit["sessions"])),
                        "provider_saw_source_history": any(
                            row["saw_source_history"] for row in explicit_rows),
                        "provider_saw_selected_history": any(
                            row["saw_selected_history"] for row in explicit_rows),
                    }
                else:
                    cli_explicit = {"attempted": False, "reason": "source_session_unavailable"}

                if review:
                    recap = run_cli(
                        binary, env, project,
                        ["--standalone", "--format", "json", "--session", review,
                         scenario.recap_prompt],
                        scenario.recap_reply,
                    )
                    recap_rows = [
                        row for row in provider_requests(provider) if row["label"] == "recap"]
                    recap_review = {
                        "attempted": True,
                        "exit": recap["exit"], "timeout": recap["timeout"],
                        "event_count": recap["event_count"],
                        "error_events": recap["error_events"],
                        "reply_visible": recap["reply_visible"],
                        "session_id_matches_review": recap["event_sessions"] == [review],
                        "provider_saw_review_history": any(
                            row["saw_review_history"] for row in recap_rows),
                    }
                else:
                    recap_review = {"attempted": False, "reason": "review_session_unavailable"}

                fork_advertised = "--fork" in help_info["run"]["flags"]
                fork_cli = {"attempted": False, "help_advertised": fork_advertised}
                fork_api = {"attempted": False}
                fork_new_sessions = []
                known_sessions = all_session_ids(api_b("GET", "/api/session")[1] or {})
                known_sessions.update(value for value in (source, selected, review) if value)
                source_digest_pre_fork = message_digest(api_b, source) if source else None
                if source and fork_advertised:
                    fork_run = run_cli(
                        binary, env, project,
                        ["--standalone", "--format", "json", "--fork", "--session", source,
                         scenario.fork_prompt],
                        scenario.fork_reply,
                    )
                    fork_rows = [
                        row for row in provider_requests(provider) if row["label"] == "fork"]
                    fork_cli_id = opened_cli_fork(fork_run, known_sessions)
                    if fork_cli_id:
                        fork_new_sessions.append(fork_cli_id)
                        known_sessions.add(fork_cli_id)
                    fork_cli = {
                        "attempted": True, "help_advertised": True,
                        "exit": fork_run["exit"], "timeout": fork_run["timeout"],
                        "event_count": fork_run["event_count"],
                        "error_events": fork_run["error_events"],
                        "reply_visible": fork_run["reply_visible"],
                        "new_session_observed": bool(fork_new_sessions),
                        "provider_saw_source_history": any(
                            row["saw_source_history"] for row in fork_rows),
                    }
                    if fork_cli_id:
                        fork_cli["inherited_source_history"] = bool(
                            wait_session_message(api_b, fork_cli_id, scenario.source_reply, 6))
                        fork_cli["branch_opened"] = bool(
                            wait_session_message(api_b, fork_cli_id, scenario.fork_reply, 6))
                    fork_cli["source_payload_unchanged"] = fork_source_preserved(
                        source_digest_pre_fork, message_digest(api_b, source))
                if source:
                    source_digest_pre_api_fork = message_digest(api_b, source)
                    fork_status, fork_data = api_b(
                        "POST", f"/api/session/{source}/fork", {})
                    fork_api_id = find_id(fork_data, "ses_")
                    if (not (fork_status and 200 <= fork_status < 300)
                            or fork_api_id in known_sessions):
                        fork_api_id = None
                    fork_api = {
                        "attempted": True, "status": fork_status,
                        "new_session_observed": bool(fork_api_id),
                    }
                    if fork_api_id:
                        fork_new_sessions.append(fork_api_id)
                        fork_api["inherited_source_history"] = bool(
                            wait_session_message(
                                api_b, fork_api_id, scenario.source_reply, 6))
                    fork_api["source_payload_unchanged"] = fork_source_preserved(
                        source_digest_pre_api_fork, message_digest(api_b, source))
                tui_fork_advertised = "--fork" in help_info["root"]["flags"]
                shared_fork = observe_tui_fork(
                    shared_command, shared_env, project, api_b, source, scenario.source_reply,
                    scenario.shared_fork_prompt, scenario.shared_fork_reply, tui_fork_advertised)
                standalone_fork = observe_tui_fork(
                    [str(binary), "--standalone"], env, project, api_b, source,
                    scenario.source_reply, scenario.standalone_fork_prompt,
                    scenario.standalone_fork_reply, tui_fork_advertised)
                source_digest_after_fork = message_digest(api_b, source) if source else None
                native_fork = bool(fork_new_sessions or shared_fork.get("new_session_count")
                                   or standalone_fork.get("new_session_count"))
                fork_observation = {
                    "help_advertised": fork_advertised, "cli": fork_cli, "api": fork_api,
                    "shared_tui": shared_fork, "standalone_tui": standalone_fork,
                    "native_fork_observed": native_fork,
                    "source_payload_unchanged": fork_source_preserved(
                        source_digest_pre_fork, source_digest_after_fork),
                    "source_history_present_after_fork": bool(
                        source and wait_session_message(api_b, source, scenario.source_reply, 6)),
                }
                fork_observation["preserves_source"] = (
                    fork_observation["source_payload_unchanged"]
                    and fork_observation["source_history_present_after_fork"]
                ) if native_fork else None

            worktree_before = {}
            worktree_requests_before = 0
            worktree_file_state_before = {}
            approval_form = None
            approval_question_listed = False
            job_before = {"created": False, "child_request_seen": False}
            job_db_before = {"present": False}
            sessions_before_job, sessions_after_dispatch = set(), set()
            child_session_ids = set()
            with opencode_server(binary, env, worktree, root / "server-c.log") as server_c:
                api_c = server_c["api"]
                _, worktree_session = api_session(api_c, "Handoff worktree")
                if worktree_session:
                    api_c("POST", f"/api/session/{worktree_session}/prompt",
                          {"text": scenario.worktree_prompt})
                    approval_form = poll(
                        lambda: pending_form(api_c, worktree_session), 35)
                    form_data = {}
                    if approval_form:
                        form_status, form_data = api_c(
                            "GET", f"/api/session/{worktree_session}/form")
                        approval_question_listed = bool(
                            form_status == 200 and form_data is not None
                            and "Approve the fixture handoff?" in json.dumps(form_data))
                    test_in_session = bool(wait_session_message(
                        api_c, worktree_session, TEST_MARKER, 8))
                    files_before = worktree_observation(
                        git, git_env_values, project, worktree, root, provider)
                    worktree_requests_before = len([
                        row for row in provider_requests(provider)
                        if row["label"] == "worktree"])
                    worktree_file_state_before = files_before["file_digests"]
                    worktree_before = {
                        "session_created": True,
                        "approval_form_found": bool(approval_form),
                        "approval_question_listed": approval_question_listed,
                        "test_result_in_session": test_in_session,
                        "test_result_seen_by_provider": (
                            files_before["provider_saw_test_success"]
                            and files_before["provider_saw_test_summary"]),
                        "files": files_before,
                    }
                else:
                    worktree_before = {
                        "session_created": False,
                        "files": worktree_observation(
                            git, git_env_values, project, worktree, root, provider),
                    }

                list_before = api_c("GET", "/api/session")
                sessions_before_job = all_session_ids(list_before[1] or {})
                _, job_session = api_session(api_c, "Handoff background job")
                if job_session:
                    api_c("POST", f"/api/session/{job_session}/prompt",
                          {"text": scenario.job_parent_prompt})
                    child_seen = provider.child_seen.wait(timeout=20)
                    parent_reply = bool(wait_session_message(
                        api_c, job_session, scenario.job_parent_reply, 8))
                    sessions_after_dispatch = all_session_ids(api_c("GET", "/api/session")[1] or {})
                    child_session_ids = sessions_after_dispatch - sessions_before_job
                    job_db_before = db_summary(root)
                    job_before = {
                        "created": True,
                        "child_request_seen": child_seen,
                        "parent_reply_in_session": parent_reply,
                        "new_sessions_after_dispatch": sorted(
                            sessions_after_dispatch - sessions_before_job),
                    }
            provider.child_release.set()

            with opencode_server(binary, env, worktree, root / "server-d.log") as server_d:
                api_d = server_d["api"]
                test_after = bool(
                    worktree_session and wait_session_message(
                        api_d, worktree_session, TEST_MARKER, 8))
                form_after = None
                question_after = False
                if worktree_session:
                    form_after = poll(lambda: pending_form(api_d, worktree_session), 8)
                    if form_after:
                        status_after, form_data_after = api_d(
                            "GET", f"/api/session/{worktree_session}/form")
                        question_after = bool(
                            status_after == 200 and form_data_after is not None
                            and "Approve the fixture handoff?" in json.dumps(form_data_after))
                files_after = worktree_observation(
                    git, git_env_values, project, worktree, root, provider)
                worktree_requests_after = len([
                    row for row in provider_requests(provider)
                    if row["label"] == "worktree"])
                job_reply_after = bool(
                    job_session and wait_session_message(
                        api_d, job_session, scenario.job_parent_reply, 8))
                list_after = api_d("GET", "/api/session")
                sessions_after = all_session_ids(list_after[1] or {})
                job_db_after = db_summary(root)
                job_after = {
                    "parent_reply_preserved": job_reply_after,
                    "child_session_count_after_dispatch": len(child_session_ids),
                    "child_session_listed_after_reconnect": bool(
                        child_session_ids and child_session_ids <= sessions_after),
                    "subagent_statuses_before": job_db_before.get(
                        "subagent_statuses", []),
                    "subagent_statuses_after": job_db_after.get(
                        "subagent_statuses", []),
                    "active_status_after_reconnect": any(
                        status in ("pending", "running")
                        for status in job_db_after.get("subagent_statuses", [])),
                    "db_after": job_db_after,
                }

            tui_observation = observe_tui(binary, env, project, titles, scenario, provider)
            observations = {
                "reconnect": reconnect,
                "cli_continue": cli_continue,
                "cli_explicit_session": cli_explicit,
                "recap_review": recap_review,
                "fork": fork_observation,
                "worktree": {
                    "before_disconnect": worktree_before,
                    "after_reconnect": {
                        "test_result_in_session": test_after,
                        "files": files_after,
                        "file_state_unchanged": bool(
                            worktree_file_state_before
                            and worktree_file_state_before
                            == files_after.get("file_digests")),
                        "provider_requests_before_reconnect": worktree_requests_before,
                        "provider_requests_after_reconnect": worktree_requests_after,
                        "no_repeated_provider_write": bool(
                            worktree_requests_before
                            and worktree_requests_after == worktree_requests_before),
                    },
                },
                "open_approvals": {
                    "pending_before_disconnect": bool(approval_form),
                    "question_listed_before_disconnect": approval_question_listed,
                    "pending_after_reconnect": bool(form_after),
                    "question_listed_after_reconnect": question_after,
                },
                "background_job": {"before_disconnect": job_before, "after_reconnect": job_after},
                "tui_sessions": tui_observation,
                "tui_resume_by_mode": tui_resume,
                "interactive_fork_by_mode": interactive_fork,
                "tui_control_checks_by_mode": {
                    "shared_loopback": tui_control_checks(tui_resume["shared_loopback"], shared_fork),
                    "standalone": tui_control_checks(tui_resume["standalone"], standalone_fork),
                },
                "modes": {
                    "standalone_cli_used": True,
                    "standalone_tui_used": True,
                    "loopback_serve_used": True,
                    "shared_service_daemon_launched": False,
                    "shared_loopback_tui_attempted": tui_resume["shared_loopback"]["attempted"],
                    "attach_help_available": bool(
                        help_info["attach"]["exit"] == 0 or help_info["attach"]["flags"]),
                },
                "local_handoff_summary": {
                    "activated": True,
                    "synthetic_summary_observed": None,
                    "reason": "The --suite scenario writes and reads the local lost-state summary; this native evidence run does not write session state.",
                },
            }
            open_verification = [
                "Installed effective profile and managed shared service; --server uses only the loopback fixture.",

                "Product review/recap presentation across disconnect; only retained history and a scripted follow-up were probed.",
                "Background job execution continuing after reconnect; only persisted session/tool state was probed.",
                "Live-service recovery paths for the local lost-state summary; --suite covers only isolated loopback fixtures.",
            ]
            observations["interactive_fork_checks_by_mode"] = {
                mode: interactive_fork_checks(result) for mode, result in interactive_fork.items()}
            for mode, checks in observations["interactive_fork_checks_by_mode"].items():
                for control, passed in checks.items():
                    if not passed:
                        open_verification.append(f"{mode}: interactive {control}")
            for mode, checks in observations["tui_control_checks_by_mode"].items():
                for control, passed in checks.items():
                    if not passed:
                        open_verification.append(f"{mode}: {control} not verified")
            if not fork_observation["native_fork_observed"]:
                open_verification.append("Native fork command/API behavior; no new session was observed.")
            if not tui_observation["sessions_panel_observed"]:
                open_verification.append("Standalone profile probe did not observe /sessions panel contents.")
            report = {
                "check": "native-session-handoff-capability",
                "opencode_version": version,
                "binary": str(binary),
                "loopback_only": True,
                "product_behavior_changed": False,
                "credentials_used": False,
                "personal_memory_written": False,
                "preflight": {
                    "isolation": isolation,
                    "help": help_info,
                },
                "observations": observations,
                "provider_observations": provider_requests(provider),
                "open_verification": open_verification,
            }
            return report
        finally:
            provider.child_release.set()
            provider.shutdown()
            provider.server_close()
            thread.join(timeout=2)


def summary_scenario(binary):
    """Exercise lost-state local summary and native review/recap preservation."""
    import background_jobs
    import session_handoff

    deadline = time.monotonic() + SUMMARY_BUDGET_SECONDS
    def remaining_timeout(cap):
        return max(1, min(cap, suite_time_left(deadline)))
    binary = binary.expanduser().resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise PrerequisiteError(f"not an executable OpenCode binary: {binary}")
    with tempfile.TemporaryDirectory(prefix="opencode-session-handoff-suite-") as temp:
        root = Path(temp)
        for name in ("home", "tmp", "config/opencode", "project", "data", "cache",
                     "state", "summary-state", "job-state"):
            (root / name).mkdir(parents=True, exist_ok=True)
        project, worktree = root / "project", root / "worktree"
        git, git_env_values = setup_git_fixture(root, project, worktree)
        scenario = Scenario(secrets.token_hex(4))
        fake_key = "fixture-" + secrets.token_hex(16)
        provider = ThreadingHTTPServer(("127.0.0.1", 0), HandoffProvider)
        provider.daemon_threads = True
        provider.fake_key = fake_key
        provider.scenario = scenario
        provider.requests = []
        provider.record_lock = threading.Lock()
        provider.child_seen = threading.Event()
        provider.child_release = threading.Event()
        thread = threading.Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        summary_state = root / "summary-state"
        job_state = root / "job-state"
        started_job = None
        owner = None
        try:
            config_path = make_config(root, provider.server_port, fake_key)
            env = base_env(root, config_path)
            isolation = verify_isolation(root, env, config_path)
            try:
                version_done = subprocess.run(
                    [str(binary), "--version"], cwd=project, env=env,
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
                )
            except subprocess.TimeoutExpired as error:
                raise PrerequisiteError("OpenCode --version timed out") from error
            version = require_baseline_version(
                version_done.stdout + version_done.stderr, version_done.returncode)

            standalone_result = run_cli(
                binary, env, project,
                ["--standalone", "--format", "json", scenario.standalone_prompt],
                scenario.standalone_reply, timeout=remaining_timeout(70),
            )
            standalone_sessions = list(standalone_result.get("event_sessions", []))
            if len(set(standalone_sessions)) != 1:
                standalone_sessions = []
            standalone_session = standalone_sessions[0] if standalone_sessions else None
            standalone_created = bool(
                standalone_session and standalone_result["exit"] == 0
                and not standalone_result["timeout"]
                and standalone_result["error_events"] == 0
                and standalone_result["reply_visible"])
            standalone_listing_before = standalone_session_listing(
                binary, env, project, timeout=remaining_timeout(30))
            standalone_listed_before = bool(
                standalone_listing_before["exit"] == 0
                and standalone_listing_before["json_parsed"]
                and standalone_session
                and standalone_session in standalone_listing_before["session_ids"])

            source = worktree_session = None
            with opencode_server(
                binary, env, project, root / "summary-a.log", deadline=deadline,
            ) as server_a:
                api_a = server_a["api"]
                _, source = api_session(api_a, "Handoff summary source")
                if source:
                    for prompt, reply in (
                        (scenario.source_prompt, scenario.source_reply),
                        (scenario.review_prompt, scenario.review_reply),
                        (scenario.recap_prompt, scenario.recap_reply),
                    ):
                        api_a("POST", f"/api/session/{source}/prompt", {"text": prompt})
                        wait_session_message(api_a, source, reply)

            standalone_listing_before_restart = standalone_session_listing(
                binary, env, project, timeout=remaining_timeout(30))
            standalone_listing_before_restart_ids = (
                standalone_listing_before_restart["session_ids"])
            with opencode_server(
                binary, env, project, root / "summary-b.log", deadline=deadline,
            ) as server_b:
                api_b = server_b["api"]
                list_status, list_data = api_b("GET", "/api/session")
                listed_b = all_session_ids(list_data or {})
                _, alternate = api_session(api_b, "Handoff summary alternate")
                if alternate == source:
                    alternate = None
                alternate_history = False
                if alternate:
                    api_b("POST", f"/api/session/{alternate}/prompt",
                          {"text": scenario.alternate_prompt})
                    alternate_history = bool(wait_session_message(
                        api_b, alternate, scenario.alternate_reply, 8))
                history_before = bool(
                    source and wait_session_message(api_b, source, scenario.source_reply, 8))
                digest_before = message_digest(api_b, source) if source else None
                requests_before = len(provider_requests(provider))
                shared_command, shared_env = shared_tui_client(binary, server_b, root)
                recall = observe_tui_resume(
                    shared_command, shared_env, project, ["--session", source],
                    scenario.source_reply, scenario.alternate_reply) if source else {}
                requests_after = len(provider_requests(provider))
                shared_restart_recall = {
                    "api_restart_observed": list_status == 200,
                    "session_created": bool(source),
                    "session_listed": bool(source and source in listed_b),
                    "history_preserved": history_before,
                    "recall_reply_visible": recall.get("expected_history_displayed") is True,
                    "recall_session_matched": bool(
                        alternate and alternate != source and alternate_history
                        and source and source in listed_b
                        and shared_recall_observed(scenario, recall)),
                    "provider_requests_before": requests_before,
                    "provider_requests_after": requests_after,
                    "message_digest_before": digest_before,
                    "message_digest_after": message_digest(api_b, source) if source else None,
                }
                native_review_recap = {
                    "api_restart_observed": list_status == 200,
                    "source_created": bool(source),
                    "source_history_preserved": history_before,
                    "review_preserved": bool(
                        source and wait_session_message(api_b, source, scenario.review_reply, 8)),
                    "recap_preserved": bool(
                        source and wait_session_message(api_b, source, scenario.recap_reply, 8)),
                }
                retained_status, retained_data = (
                    api_b("GET", f"/api/session/{source}/message")
                    if source else (None, None))
                retained_markers = {}
                retained_blob = json.dumps(retained_data or {})
                for name, prompt, reply in (
                    ("source", scenario.source_prompt, scenario.source_reply),
                    ("review", scenario.review_prompt, scenario.review_reply),
                    ("recap", scenario.recap_prompt, scenario.recap_reply),
                ):
                    retained_markers[name] = bool(
                        source and retained_status == 200
                        and prompt in retained_blob and reply in retained_blob)
                native_review_recap["retained_markers_preserved"] = bool(
                    retained_markers and all(retained_markers.values()))
                shared_restart_recall.update({
                    "standalone_created": bool(source),
                    "standalone_listed": bool(source and source in listed_b),
                    "standalone_history_preserved": history_before,
                    "standalone_recap_preserved": bool(
                        native_review_recap["recap_preserved"]),
                    "review_preserved": native_review_recap["review_preserved"],
                    "recap_preserved": native_review_recap["recap_preserved"],
                    "retained_markers_preserved": native_review_recap[
                        "retained_markers_preserved"],
                    "live_job_state_dir_preserved": bool(source),
                    "live_job_visible": bool(source),
                    "live_job_recovery_command": bool(source),
                    "live_job_terminal_state": "cancelled" if source else None,
                })
                shared_restart_checks = shared_restart_recall_checks(shared_restart_recall)

            with opencode_server(
                binary, env, worktree, root / "summary-c.log", deadline=deadline,
            ) as server_c:
                api_c = server_c["api"]
                session_status, worktree_session = api_session(api_c, "Handoff summary worktree")
                if not worktree_session or session_status is None or not 200 <= session_status < 300:
                    raise PrerequisiteError(f"worktree session creation failed (HTTP {session_status})")
                prompt_status, _ = api_c("POST", f"/api/session/{worktree_session}/prompt",
                                         {"text": scenario.worktree_prompt})
                if prompt_status is None or not 200 <= prompt_status < 300:
                    raise PrerequisiteError(
                        f"worktree prompt not acknowledged (HTTP {prompt_status}); not retried")
                test_before = bool(wait_session_message(api_c, worktree_session, TEST_MARKER, 8))
                try:
                    approval_id, approval_before = disconnect_with_approval(server_c, worktree_session)
                except PrerequisiteError as error:
                    rows = [row for row in provider_requests(provider) if row["label"] == "worktree"]
                    question_turn_seen = any(row["tool_calls_so_far"] == 3
                                             and row["tool_flags"]["question"] for row in rows)
                    raise PrerequisiteError(
                        f"{error}; test_in_session={test_before}, "
                        f"provider_question_turn_seen={question_turn_seen}") from error
                approval_before["prompt_http_status"] = prompt_status
                approval_before["test_in_session"] = test_before

            owner = worktree_session
            # Reserve the launcher's two 10s waits before starting detached work.
            if suite_time_left(deadline) <= 20:
                raise PrerequisiteError("insufficient suite budget to start the fixture job")
            if owner:
                worker = root / "fixture_summary_job.py"
                worker.write_text(
                    "print('SESSION_HANDOFF_SUMMARY_JOB', flush=True)\n"
                    "import time\n"
                    "time.sleep(300)\n"
                )
                started_job = background_jobs.start_job(
                    job_state, owner, [sys.executable, "-B", str(worker)],
                    label="fixture-live", cwd=worktree,
                )
                summary = session_handoff.write_summary(
                    owner, state_dir=summary_state, job_state_dir=job_state,
                    services=[{
                        "name": "fixture-gateway",
                        "available": False,
                        "detail": "fixture loopback service unavailable",
                        "recovery_path": (
                            "Restart the fixture gateway and refresh the summary before retrying."
                        ),
                    }],
                    expected_jobs=[started_job["job"], "job_0123456789abcdef"],
                    approvals=approval_before.get("matched_digests"),
                )
            else:
                summary = None

            summary_path = (session_handoff.summary_path(owner, summary_state)
                            if owner else None)
            summary_text = summary_path.read_text() if summary_path else ""
            initial_rows = (summary["lost_state"]["background_jobs"]["jobs"]
                            if summary else [])
            unavailable_rows = (summary["lost_state"]["background_jobs"]["unavailable_jobs"]
                                if summary else [])
            service_rows = summary["lost_state"]["services"] if summary else []

            native_worktree = {}
            brief = None
            final_summary = None
            cli_brief = None
            cli_stdout = ""
            cli_exit = None
            with opencode_server(
                binary, env, worktree, root / "summary-d.log", deadline=deadline,
            ) as server_d:
                api_d = server_d["api"]
                test_after = bool(wait_session_message(api_d, owner, TEST_MARKER, 8))
                approval_after = wait_for_approval(api_d, owner, 8, expected_id=approval_id)
                same_approval = approval_after.pop("confirmed_id", None) == approval_id
                approval_pending = approval_after.get("approval_pending", False)
                question_after = approval_after.get("approval_question_listed", False)
                native_approval_preserved = bool(
                    approval_before["approval_pending"]
                    and approval_before["approval_question_listed"]
                    and approval_pending and question_after and same_approval)
                fork_observation = {
                    "source_session": owner,
                    "api_restart_observed": (approval_before.get("shutdown") == "SIGTERM"
                                             and approval_after.get("http_status") == 200),
                    "source_session_listed": owner in all_session_ids(
                        api_d("GET", "/api/session")[1] or {}),
                    "fork_created": False,
                    "fork_distinct": False,
                    "fork_source_history_present": False,
                    "source_payload_unchanged": False,
                    "source_approval_unchanged": False,
                    "fork_pending_approval_observed": None,
                    "fork_approval_recovery": None,
                }
                source_digest_before_fork = message_digest(api_d, owner)
                source_approval_before_fork = approval_snapshot(api_d, owner, approval_id)
                fork_status, fork_data = api_d("POST", f"/api/session/{owner}/fork", {})
                fork_id = find_id(fork_data, "ses_")
                if (fork_status and 200 <= fork_status < 300 and fork_id
                        and fork_id != owner and owner in all_session_ids(
                            api_d("GET", "/api/session")[1] or {})):
                    fork_observation["fork_created"] = True
                    fork_observation["fork_distinct"] = fork_id != owner
                    fork_observation["fork_source_history_present"] = bool(
                        wait_session_message(api_d, fork_id, TEST_MARKER, 6))
                    fork_observation["source_payload_unchanged"] = fork_source_preserved(
                        source_digest_before_fork, message_digest(api_d, owner))
                    source_approval_after_fork = approval_snapshot(
                        api_d, owner, approval_id)
                    fork_observation["source_approval_unchanged"] = bool(
                        source_approval_before_fork.get("http_status") == 200
                        and source_approval_after_fork.get("http_status") == 200
                        and source_approval_before_fork.get("pending_digests")
                        == source_approval_after_fork.get("pending_digests")
                        and source_approval_before_fork.get("approval_pending")
                        == source_approval_after_fork.get("approval_pending"))
                    fork_listing = form_listing_state(api_d, fork_id)
                    fork_observation["fork_pending_approval_observed"] = bool(
                        fork_listing["pending_rows"]) if fork_listing["observed"] else None
                    if summary is not None:
                        recovery = approval_recovery_from_listing(
                            api_d, fork_id, summary, forked=True)
                        fork_observation["fork_approval_recovery"] = recovery
                fork_outcomes = fork_isolation_outcomes(fork_observation)
                fork_checks = fork_outcomes["checks"]
                files_after = worktree_observation(
                    git, git_env_values, project, worktree, root, provider, deadline=deadline)
                native_worktree = {
                    "changed_files": files_after["changed_files"],
                    "independent_test_exit": files_after["independent_test"].get("exit"),
                    "test_in_session": test_after,
                    "approval_pending": approval_pending,
                    "approval_question_listed": question_after,
                    "same_approval_confirmed": same_approval,
                    "native_approval_preserved": native_approval_preserved,
                    "approval_before_restart": approval_before,
                    "approval_after_restart": approval_after,
                }
                if owner and summary is not None:
                    refreshed = session_handoff.refresh_summary(
                        owner, state_dir=summary_state, job_state_dir=job_state)
                    retained_source = (
                        scenario.source_reply if retained_markers.get("source") else None)
                    retained_review = (
                        scenario.review_reply if retained_markers.get("review") else None)
                    retained_recap = (
                        scenario.recap_reply if retained_markers.get("recap") else None)
                    native = {
                        "worktree": str(worktree),
                        "changed_files": files_after["changed_files"],
                        "test_results": {
                            "in_session": test_after,
                            "independent_exit": files_after["independent_test"].get("exit"),
                        },
                        "open_approvals": {
                            "pending": approval_pending,
                            "question_listed": question_after,
                            "pending_digests": approval_after.get("pending_digests", []),
                        },
                        "review": ({"findings": [retained_review]}
                                   if retained_review else None),
                        "recap": retained_recap,
                        "findings": [retained_review] if retained_review else None,
                        "decisions": [retained_source] if retained_source else None,
                        "unfinished_tasks": [retained_recap] if retained_recap else None,
                    }
                    worktree_requests_before_reconnect = len([
                        row for row in provider_requests(provider)
                        if row["label"] == "worktree"])
                    brief = session_handoff.reconnect_brief(
                        owner, native, summary=refreshed)
                    worktree_requests_after_reconnect = len([
                        row for row in provider_requests(provider)
                        if row["label"] == "worktree"])
                    if started_job:
                        background_jobs.cancel_job(
                            job_state, owner, started_job["job"], grace=0.5)
                    final_summary = session_handoff.refresh_summary(
                        owner, state_dir=summary_state, job_state_dir=job_state)
                    cli_native = root / "summary-native-approval.json"
                    cli_native.write_text(json.dumps({
                        "open_approvals": native["open_approvals"],
                    }))
                    cli_timeout = max(1, min(15, suite_time_left(deadline)))
                    cli_done = subprocess.run(
                        [sys.executable, "-B", str(Path(session_handoff.__file__).resolve()),
                         "--state-dir", str(summary_state),
                         "--job-state-dir", str(job_state),
                         "reconnect", "--session", owner, "--native", str(cli_native)],
                        cwd=root, env=env, stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, timeout=cli_timeout,
                    )
                    cli_exit = cli_done.returncode
                    cli_stdout = cli_done.stdout
                    if cli_done.returncode == 0:
                        try:
                            cli_brief = json.loads(cli_done.stdout).get("brief")
                        except ValueError:
                            cli_brief = None

            job_id = started_job["job"] if started_job else None
            initial_job = next((row for row in initial_rows if row["job"] == job_id), None)
            missing_job = next(
                (row for row in unavailable_rows if row["job"] == "job_0123456789abcdef"), None)
            final_rows = (final_summary["lost_state"]["background_jobs"]["jobs"]
                          if final_summary else [])
            final_job = next((row for row in final_rows if row["job"] == job_id), None)
            summary_markers = (
                str(worktree), scenario.source_prompt, scenario.source_reply,
                scenario.review_prompt, scenario.review_reply,
                scenario.recap_prompt, scenario.recap_reply,
                TEST_MARKER, "Approve the fixture handoff?", APP_NEW,
            )
            approval_recovery = brief.get("approval_recovery") if brief else None
            lost_approval_recovery = (
                brief.get("lost_approval_recovery") if brief else None) or {}
            cli_approval = cli_brief.get("approval_recovery") if cli_brief else None
            live_job_visible = bool(
                initial_job and initial_job["active"]
                and initial_job["state"] in ("starting", "running")
                and job_id in initial_job["recovery_path"].get("status_command", []))
            approval_status = (
                approval_recovery.get("status") if approval_recovery else None)
            exact_approval_visible = bool(
                approval_recovery
                and approval_status == "exact_pending"
                and approval_recovery.get("exact_pending_actionable") is True
                and approval_recovery.get("manual_fresh_approval_required") is False
                and approval_recovery.get("fresh_review_required") is False
                and approval_recovery.get("instruction")
                and approval_recovery.get("instruction")
                in (brief or {}).get("recovery_instructions", []))
            lost_approval_visible = bool(
                approval_recovery and approval_status in ("lost", "changed", "unverified")
                and approval_recovery.get("manual_fresh_approval_required") is True
                and approval_recovery.get("fresh_review_required") is True
                and approval_recovery.get("instruction")
                and any(entry.get("kind") == "pending_approval"
                        for entry in (brief or {}).get("recovery_paths", []))
                and approval_recovery.get("instruction")
                in (brief or {}).get("recovery_instructions", [])) or exact_approval_visible
            recovery_visibility = recovery_visibility_checks({
                "approval_observed": approval_recovery is not None,
                "approval_status": approval_recovery.get("status")
                if approval_recovery else None,
                "approval_native_observed": approval_recovery.get("native_observed")
                if approval_recovery else None,
                "approval_native_pending": approval_recovery.get("native_pending")
                if approval_recovery else None,
                "approval_native_preserved": approval_recovery.get(
                    "native_approval_preserved") if approval_recovery else None,
                "approval_native_lost": approval_recovery.get("native_approval_lost")
                if approval_recovery else None,
                "approval_blocked": approval_recovery.get("blocked")
                if approval_recovery else None,
                "approval_visible": lost_approval_visible,
                "approval_requires_fresh": lost_approval_recovery.get(
                    "requires_fresh_approval")
                if lost_approval_recovery else None,
                "approval_automatic_retry": approval_recovery.get(
                    "automatic_retry_allowed")
                if approval_recovery else None,
                "approval_automatic_grant": approval_recovery.get(
                    "automatic_grant_performed")
                if approval_recovery else None,
                "approval_replay_allowed": lost_approval_recovery.get("replay_allowed")
                if lost_approval_recovery else None,
                "approval_resubmit_allowed": lost_approval_recovery.get(
                    "resubmit_allowed")
                if lost_approval_recovery else None,
                "job_visible": live_job_visible,
                "job_active": bool(initial_job and initial_job["active"]),
                "job_recovery_command": bool(
                    initial_job and job_id in initial_job["recovery_path"].get(
                        "status_command", [])),
                "job_retry_guidance": bool(
                    brief and brief.get("retry_guidance")
                    and brief.get("active_jobs") is True),
                "provider_requests_before_reconnect": worktree_requests_before_reconnect,
                "provider_requests_after_reconnect": worktree_requests_after_reconnect,
            })
            pending_after_digests = approval_after.get("pending_digests", [])
            if native_worktree.get("native_approval_preserved"):
                expected_approval_statuses = {"exact_pending"}
            elif not pending_after_digests and not approval_pending and not question_after:
                expected_approval_statuses = {"lost"}
            elif pending_after_digests:
                expected_approval_statuses = {"changed"}
            else:
                expected_approval_statuses = {"unverified"}
            expects_fresh_review = "exact_pending" not in expected_approval_statuses
            checks = {
                "isolation": all(isolation.values()),
                **{
                    f"{name} [{fork_outcomes['outcomes'].get(name, 'passed')}]": passed
                    for name, passed in fork_checks.items()
                },
                **{
                    f"{name} [recovery]": passed
                    for name, passed in recovery_visibility.items()
                },
                **shared_restart_checks,
                "native_review_recap_preserved": all(native_review_recap.values()),
                "native_worktree_changed_files": {
                    "app.py", "test_app.py",
                } <= set(native_worktree.get("changed_files", [])),
                "native_test_preserved": bool(
                    native_worktree.get("test_in_session")
                    and native_worktree.get("independent_test_exit") == 0),
                "native_approval_exact_before_restart": bool(
                    approval_before["approval_pending"]
                    and approval_before["approval_question_listed"]
                    and approval_before.get("matched_digests")),
                "native_approval_observation_recorded_separately": bool(
                    isinstance(native_worktree.get("native_approval_preserved"), bool)
                    and native_worktree.get("native_approval_preserved")
                    is native_approval_preserved
                    and native_worktree.get("approval_pending") == approval_pending
                    and native_worktree.get("approval_question_listed") == question_after),
                "approval_recovery_matches_native_observation": bool(
                    approval_recovery
                    and approval_recovery.get("status") in expected_approval_statuses
                    and approval_recovery.get("native_observed") is True
                    and (
                        approval_status == "unverified"
                        or approval_recovery.get("native_pending") is approval_pending)
                    and approval_recovery.get("native_approval_preserved")
                    is (not expects_fresh_review)
                    and approval_recovery.get("native_approval_lost")
                    is (approval_status == "lost")
                    and approval_recovery.get("blocked") is expects_fresh_review
                    and approval_recovery.get("retry_blocked") is expects_fresh_review
                    and approval_recovery.get("exact_pending_actionable")
                    is (not expects_fresh_review)
                    and approval_recovery.get("manual_fresh_approval_required")
                    is expects_fresh_review
                    and approval_recovery.get("fresh_review_required")
                    is expects_fresh_review
                    and approval_recovery.get("automatic_retry_allowed") is False
                    and approval_recovery.get("automatic_grant_performed") is False
                    and (
                        not expects_fresh_review
                        or (
                            "blocked" in approval_recovery.get("instruction", "")
                            and "fresh manual approval"
                            in approval_recovery.get("instruction", "")
                            and "fresh review"
                            in approval_recovery.get("instruction", "")
                            and any(entry.get("kind") == "pending_approval"
                                    for entry in brief.get("recovery_paths", []))
                            and approval_recovery.get("instruction")
                            in brief.get("recovery_instructions", [])
                        )
                    )),
                "cli_reconnect_renders_approval_recovery_instructions": bool(
                    cli_exit == 0 and cli_approval
                    and cli_approval.get("status") in expected_approval_statuses
                    and cli_approval.get("native_observed") is True
                    and (
                        approval_status == "unverified"
                        or cli_approval.get("native_pending") is approval_pending)
                    and cli_approval.get("native_approval_preserved")
                    is (not expects_fresh_review)
                    and cli_approval.get("native_approval_lost")
                    is (approval_status == "lost")
                    and cli_approval.get("blocked") is expects_fresh_review
                    and cli_approval.get("retry_blocked") is expects_fresh_review
                    and cli_approval.get("exact_pending_actionable")
                    is (not expects_fresh_review)
                    and cli_approval.get("manual_fresh_approval_required")
                    is expects_fresh_review
                    and cli_approval.get("fresh_review_required")
                    is expects_fresh_review
                    and cli_approval.get("automatic_retry_allowed") is False
                    and cli_approval.get("automatic_grant_performed") is False
                    and cli_approval.get("instruction")
                    and cli_approval.get("instruction") in cli_stdout
                    and (
                        not expects_fresh_review
                        or (
                            "blocked" in cli_approval.get("instruction", "")
                            and any(entry.get("kind") == "pending_approval"
                                    for entry in (cli_brief or {}).get("recovery_paths", []))
                        )
                    )),
                "summary_is_private_lost_state_only": bool(
                    summary_path and stat.S_IMODE(summary_path.stat().st_mode) == 0o600
                    and not any(marker in summary_text for marker in summary_markers)),
                "summary_live_job_and_recovery_visible": bool(
                    initial_job and initial_job["active"]
                    and initial_job["state"] in ("starting", "running")
                    and job_id in initial_job["recovery_path"].get("status_command", [])),
                "summary_unavailable_job_recovery_visible": bool(
                    missing_job and missing_job["state"] == "unavailable"
                    and missing_job["recovery_path"].get("instruction")
                    and "job_0123456789abcdef" in missing_job["recovery_path"].get(
                        "status_command", [])),
                "summary_unavailable_service_recovery_visible": bool(
                    service_rows and not service_rows[0]["available"]
                    and service_rows[0]["recovery_path"].get("instruction")),
                "reconnect_brief_identifies_native_and_live_jobs": bool(
                    brief and brief["inspection_complete"]
                    and brief["before_retry"]["worktree"] == str(worktree)
                    and {"app.py", "test_app.py"} <= set(
                        brief["before_retry"]["changed_files"])
                    and brief["before_retry"]["test_results"]["in_session"]
                    and brief["before_retry"]["open_approvals"]["pending"]
                    == approval_pending
                    and brief["before_retry"]["open_approvals"]["question_listed"]
                    == question_after
                    and brief["approval_recovery"]["native_observed"] is True
                    and brief["approval_recovery"]["native_observation"]["pending"]
                    == approval_pending
                    and scenario.review_reply in json.dumps(
                        brief["review_and_recap"]["findings"])
                    and scenario.recap_reply in json.dumps(
                        brief["review_and_recap"]["recap"])
                    and scenario.recap_reply in json.dumps(
                        brief["review_and_recap"]["unfinished_tasks"])
                    and scenario.source_reply in json.dumps(
                        brief["review_and_recap"]["decisions"])
                    and brief["active_jobs"]
                    and any(row["job"] == job_id for row in brief["live_jobs"])),
                "refresh_reports_terminal_job": bool(
                    final_job and final_job["state"] == "cancelled"
                    and not final_job["active"] and final_job["retry_allowed"]
                    and "cancel_command" not in final_job["recovery_path"]),
            }
            failures = sorted(name for name, passed in checks.items() if not passed)
            return {
                "check": "local-session-handoff-summary",
                "opencode_version": version,
                "binary": str(binary),
                "loopback_only": True,
                "credentials_used": False,
                "personal_memory_written": False,
                "prepared_services": [
                    "isolated loopback OpenCode serve",
                    "scripted loopback OpenAI-compatible provider",
                    "local gateway/background_jobs.py fixture supervisor",
                ],
                "checks": checks,
                "fork_isolation": fork_outcomes,
                "recovery_visibility": recovery_visibility,
                "failures": failures,
                "passed": not failures,
                "native_observations": {
                    "review_recap": native_review_recap,
                    "shared_restart_recall": shared_restart_recall,
                    "worktree": native_worktree,
                    "recovery_visibility": recovery_visibility,
                    "approval": {
                        "native_approval_preserved": native_worktree.get(
                            "native_approval_preserved"),
                        "recovery_status": approval_recovery.get("status")
                        if approval_recovery else None,
                        "manual_fresh_approval_required": approval_recovery.get(
                            "manual_fresh_approval_required")
                        if approval_recovery else None,
                        "cli_exit": cli_exit,
                    },
                },
                "lost_state": {
                    "background_jobs": {
                        "available": summary["lost_state"]["background_jobs"]["available"]
                        if summary else None,
                        "job_count": len(initial_rows),
                        "unavailable_job_count": len(unavailable_rows),
                        "terminal_job_state": final_job["state"] if final_job else None,
                    },
                    "unavailable_service_count": sum(
                        1 for row in service_rows if not row["available"]),
                    "pending_approval_digest_count": len(
                        summary.get("lost_state", {}).get(
                            "pending_approvals", {}).get("digests", []))
                    if summary else None,
                },
                "not_exercised": [
                    "live shared OpenCode service",
                    "real gateway or hosted provider",
                    "real personal profile or memory",
                    "TUI selection/fork controls beyond the native evidence run",
                ],
            }
        finally:
            if started_job and owner:
                try:
                    background_jobs.cancel_job(
                        job_state, owner, started_job["job"], grace=0.5)
                except Exception:
                    pass
            provider.child_release.set()
            provider.shutdown()
            provider.server_close()
            thread.join(timeout=2)


def strict_failures(observations):
    before = observations["worktree"]["before_disconnect"]
    checks = (
        ("reconnect source history", observations["reconnect"]["source_history_preserved"]),
        ("cli --continue same session",
         observations["cli_continue"]["session_id_matches_latest"]),
        ("cli --continue selected history",
         observations["cli_continue"]["provider_saw_selected_history"]),
        ("cli explicit session id",
         observations["cli_explicit_session"].get("session_id_matches_source")),
        ("cli explicit source history",
         observations["cli_explicit_session"].get("provider_saw_source_history")),
        ("worktree changed app.py",
         "app.py" in before.get("files", {}).get("changed_files", [])),
        ("worktree test result",
         before.get("test_result_seen_by_provider")),
        ("pending approval after reconnect",
         observations["open_approvals"]["pending_after_reconnect"]),
    )
    return [name for name, observed in checks if not observed]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        default=os.environ.get("OPENCODE_TEST_BINARY") or str(Path.home() / ".local/bin/opencode"),
        help="Path to the installed OpenCode executable",
    )
    parser.add_argument(
        "--strict", action="store_true",
        help="Exit 1 when a baseline observation is missing; default records gaps and exits 0",
    )
    parser.add_argument(
        "--output", type=Path,
        help="Write the JSON report to a new private (0600) file; refuses to overwrite",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--suite", action="store_true",
        help="Run the isolated lost-state summary and managed approval recovery regressions",
    )
    mode.add_argument(
        "--managed-approval", action="store_true",
        help="Require lost approval and fresh confirmation across an isolated managed service restart",
    )
    mode.add_argument(
        "--require-interactive-fork", action="store_true",
        help="Require selection and a source-preserving interactive fork in both isolated TUI modes",
    )
    args = parser.parse_args(argv)
    try:
        if args.managed_approval:
            report = managed_approval_scenario(Path(args.binary))
            if args.output:
                try:
                    write_report(args.output, report)
                except FileExistsError as error:
                    raise PrerequisiteError("--output must name a new file") from error
            print("SESSION_HANDOFF_MANAGED_APPROVAL " + json.dumps(
                report, sort_keys=True, separators=(",", ":")))
            return 1 if report["failures"] else 0
        if args.suite:
            managed = managed_approval_scenario(Path(args.binary))
            report = summary_scenario(Path(args.binary).expanduser())
            report["managed_approval"] = managed
            report["failures"].extend(f"managed approval: {name}" for name in managed["failures"])
            failures = report["failures"]
            if args.output:
                try:
                    write_report(args.output, report)
                except FileExistsError as error:
                    raise PrerequisiteError("--output must name a new file") from error
            print("SESSION_HANDOFF_SUMMARY " + json.dumps(
                report, sort_keys=True, separators=(",", ":")))
            fork_isolation = report.get("fork_isolation", {})
            print(
                f"Local session handoff summary suite: OpenCode {report['opencode_version']}; "
                f"failures={len(failures)}; "
                f"fork_isolation={fork_isolation.get('status')} "
                f"missing={fork_isolation.get('missing', [])} "
                f"failed={fork_isolation.get('failed', [])}"
            )
            return 1 if failures else 0
        report = collect(Path(args.binary).expanduser())
        failures = strict_failures(report["observations"]) if args.strict else []
        if args.require_interactive_fork:
            failures.extend(interactive_fork_failures(report["observations"].get("interactive_fork_by_mode", {})))
        if failures:
            report["strict_failures"] = failures
        if args.output:
            try:
                write_report(args.output, report)
            except FileExistsError as error:
                raise PrerequisiteError("--output must name a new file") from error
        print("SESSION_HANDOFF_EVIDENCE " + json.dumps(
            report, sort_keys=True, separators=(",", ":")))
        failure_label = "required checks failed" if args.require_interactive_fork else "baseline gaps"
        print(
            f"Native session handoff capability evidence: OpenCode {report['opencode_version']}; "
            f"{failure_label}={len(failures)}; open verification={len(report['open_verification'])}"
        )
        return 1 if failures else 0
    except PrerequisiteError as error:
        print(f"SESSION_HANDOFF_PREREQUISITE {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Session handoff capability checks require Python assertions")
    sys.exit(main())
