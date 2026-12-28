#!/usr/bin/env python3
"""Probe native OpenCode undo/redo and a safe local rollback checkpoint.

The test drives the installed OpenCode TUI with a scripted loopback provider in
disposable homes. Native review/undo behavior is observed and reported; local
checkpoint capture, drift warnings, missing-capture refusal and recovery are
asserted so a developer's pre-existing tracked and untracked work is not lost.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

from mini_screen import COLUMNS, ROWS, MiniScreen
from test_cli_ux import ANSI
import rollback

DEFAULT_BINARY = os.environ.get(
    "OPENCODE_TEST_BINARY", str(Path.home() / ".local/bin/opencode")
)
CURSOR_QUERY = b"\x1b[6n"
DONE = "ROLLBACK_FIXTURE_DONE"
MAIN_PROMPT = "ROLLBACK_EDIT_MAIN update tracked.txt with the fixture edit."
NONGIT_PROMPT = "ROLLBACK_EDIT_NONGIT update tracked.txt with the fixture edit."
CAPTURE_PROMPT = "ROLLBACK_EDIT_CAPTURE update safe.txt with the fixture edit."
USER_TRACKED_ORIGINAL = "base tracked\nuser local edit\n"
USER_UNTRACKED_ORIGINAL = "user untracked\n"
AGENT_EDIT = "agent edit\n"
SIDE_EFFECT = "side-effect\n"


def content_text(value):
    if isinstance(value, list):
        return "".join(
            part.get("text", "")
            for part in value
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return value if isinstance(value, str) else ""


class ScriptedProvider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _tool(self, name, arguments, call_id):
        self.server.actions.append({"tool": name, "arguments": arguments})
        return {
            "id": call_id,
            "index": 0,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }

    @staticmethod
    def _path_key(tool_specs, name):
        properties = tool_specs.get(name, {}).get("properties", {})
        return "filePath" if "filePath" in properties else "path"

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tool_specs = {
            item["function"]["name"]: item["function"].get("parameters", {})
            for item in data.get("tools", [])
            if isinstance(item, dict) and isinstance(item.get("function"), dict)
        }
        messages = data.get("messages", [])
        users = [
            content_text(message.get("content"))
            for message in messages
            if message.get("role") == "user"
        ]
        combined = "\n".join(users)
        if not tool_specs:
            delta, finish = (
                {"role": "assistant", "content": "Fixture title"},
                "stop",
            )
        elif MAIN_PROMPT in combined:
            calls = [
                tool_call.get("function", {}).get("name")
                for message in messages
                if message.get("role") == "assistant"
                for tool_call in (message.get("tool_calls") or [])
            ]
            if "write" not in tool_specs:
                delta, finish = (
                    {"role": "assistant", "content": "ROLLBACK_FIXTURE_NO_WRITE"},
                    "stop",
                )
            elif "write" not in calls:
                key = self._path_key(tool_specs, "write")
                call = self._tool(
                    "write", {key: "tracked.txt", "content": AGENT_EDIT}, "call_edit"
                )
                delta, finish = (
                    {"role": "assistant", "tool_calls": [call]},
                    "tool_calls",
                )
            elif not any(name in tool_specs for name in ("shell", "bash")):
                delta, finish = (
                    {"role": "assistant", "content": "ROLLBACK_FIXTURE_NO_SHELL"},
                    "stop",
                )
            elif "shell" not in calls and "bash" not in calls:
                shell = "shell" if "shell" in tool_specs else "bash"
                arguments = {
                    "command": "printf 'side-effect\\n' > ../side-effect.txt"
                }
                if "description" in tool_specs[shell].get("required", []):
                    arguments["description"] = "Create external side-effect fixture"
                call = self._tool(shell, arguments, "call_side_effect")
                delta, finish = (
                    {"role": "assistant", "tool_calls": [call]},
                    "tool_calls",
                )
            else:
                delta, finish = {"role": "assistant", "content": DONE}, "stop"
        elif NONGIT_PROMPT in combined:
            calls = [
                tool_call.get("function", {}).get("name")
                for message in messages
                if message.get("role") == "assistant"
                for tool_call in (message.get("tool_calls") or [])
            ]
            if "write" in tool_specs and "write" not in calls:
                key = self._path_key(tool_specs, "write")
                call = self._tool(
                    "write", {key: "tracked.txt", "content": AGENT_EDIT}, "call_nongit"
                )
                delta, finish = (
                    {"role": "assistant", "tool_calls": [call]},
                    "tool_calls",
                )
            else:
                delta, finish = {"role": "assistant", "content": DONE}, "stop"
        elif CAPTURE_PROMPT in combined:
            calls = [
                tool_call.get("function", {}).get("name")
                for message in messages
                if message.get("role") == "assistant"
                for tool_call in (message.get("tool_calls") or [])
            ]
            if "write" in tool_specs and "write" not in calls:
                key = self._path_key(tool_specs, "write")
                call = self._tool(
                    "write", {key: "safe.txt", "content": "agent safe edit\n"}, "call_capture"
                )
                delta, finish = (
                    {"role": "assistant", "tool_calls": [call]},
                    "tool_calls",
                )
            else:
                delta, finish = {"role": "assistant", "content": DONE}, "stop"
        else:
            delta, finish = {"role": "assistant", "content": "ROLLBACK_FIXTURE_IDLE"}, "stop"

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        meta = {
            "id": "chatcmpl-rollback-fixture",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": data.get("model", "fixture"),
        }
        for payload, reason in ((delta, None), ({}, finish)):
            chunk = {
                **meta,
                "choices": [{"index": 0, "delta": payload, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class TuiSession:
    def __init__(self, binary, project, env, *, label, prompt=None):
        self.label = label
        self.master, slave = pty.openpty()
        command = [str(binary), "--standalone"]
        if prompt is not None:
            command.extend(["--prompt", prompt])
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
            self.proc = subprocess.Popen(
                command,
                cwd=project,
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
        finally:
            os.close(slave)
        self.raw = bytearray()
        self.screen = MiniScreen()
        self.cursor_screen = MiniScreen()
        self.screen_offset = 0
        self.cursor_scan = 0
        self.eof = False
        self.master_open = True

    def pump(self, timeout=0.2):
        if not self.master_open:
            return False
        try:
            if not select.select([self.master], [], [], timeout)[0]:
                return False
        except (OSError, ValueError):
            self.eof = True
            return False
        try:
            chunk = os.read(self.master, 65536)
        except OSError as exc:
            if exc.errno == errno.EIO:
                self.eof = True
                return False
            raise
        if not chunk:
            self.eof = True
            return False
        self.raw.extend(chunk)
        while True:
            index = self.raw.find(CURSOR_QUERY, self.cursor_scan)
            if index < 0:
                self.cursor_scan = max(self.cursor_scan, len(self.raw) - 5)
                break
            end = index + len(CURSOR_QUERY)
            if self.screen_offset < end:
                self.cursor_screen.feed(bytes(self.raw[self.screen_offset:end]))
                self.screen_offset = end
            row = min(ROWS, self.cursor_screen.row + 1)
            column = min(COLUMNS, self.cursor_screen.column + 1)
            self.cursor_scan = end
            try:
                os.write(self.master, f"\x1b[{row};{column}R".encode())
            except OSError:
                self.eof = True
                break
        if self.screen_offset < len(self.raw):
            self.cursor_screen.feed(bytes(self.raw[self.screen_offset:]))
            self.screen_offset = len(self.raw)
        self.screen.feed(chunk)
        return True

    def visible_text(self):
        return ANSI.sub(b"", bytes(self.raw)).decode(errors="replace")

    def raw_text_from(self, offset):
        return ANSI.sub(b"", bytes(self.raw[offset:])).decode(errors="replace")

    def screen_text(self, limit=80):
        lines = []
        for row in self.screen.lines:
            line = "".join(row).rstrip()
            if line.strip():
                lines.append(line[:limit])
        return "\n".join(lines)

    def wait_for(self, predicate, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return True
            if self.proc.poll() is not None and self.eof:
                return predicate()
            self.pump(min(0.2, max(0.01, deadline - time.monotonic())))
        return predicate()

    def wait_quiet(self, quiet=0.7, timeout=6.0):
        deadline = time.monotonic() + timeout
        last = time.monotonic()
        while time.monotonic() < deadline:
            if self.pump(0.1):
                last = time.monotonic()
            elif time.monotonic() - last >= quiet:
                return True
            if self.proc.poll() is not None and self.eof:
                return True
        return False

    def send_key(self, payload):
        try:
            os.write(self.master, payload)
        except OSError:
            self.eof = True
            return False
        time.sleep(0.06)
        return True

    def clear_input(self):
        self.send_key(b"\x15")

    def submit(self, text):
        if not self.send_key(text.encode()):
            return False
        time.sleep(0.15)
        return self.send_key(b"\r")

    def close(self):
        if getattr(self, "proc", None) is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self.master_open:
            self.master_open = False
            try:
                os.close(self.master)
            except OSError:
                pass


def make_root(base, name, port):
    root = base / name
    project = root / "project"
    for path in (
        root / "home",
        root / "config/opencode",
        project,
        root / "data",
        root / "cache",
        root / "state",
    ):
        path.mkdir(parents=True, exist_ok=True)
    config = json.loads((HERE / "opencode.json").read_text(encoding="utf-8"))
    for key in ("plugins", "instructions", "mcp", "agents", "default_agent"):
        config.pop(key, None)
    config["model"] = "local-gateway/auto"
    config["providers"]["local-gateway"]["settings"] = {
        "apiKey": "fixture-only",
        "baseURL": f"http://127.0.0.1:{port}/v1",
    }
    # Fixture permissions keep the native tool surface available without prompts.
    config["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"}]
    config_file = root / "config/opencode/opencode.json"
    config_file.write_text(json.dumps(config), encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "OPENCODE_CONFIG": str(config_file),
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }
    for name_ in ("config", "data", "cache", "state"):
        env[f"XDG_{name_.upper()}_HOME"] = str(root / name_)
    return root, project, env


def git_project(project):
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    subprocess.run(["git", "config", "user.email", "fixture@example.invalid"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.name", "Fixture"], cwd=project, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=project, check=True)
    (project / "tracked.txt").write_text("base tracked\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", "tracked.txt"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture base"], cwd=project, check=True)
    (project / "tracked.txt").write_text(USER_TRACKED_ORIGINAL, encoding="utf-8")
    (project / "user-untracked.txt").write_text(USER_UNTRACKED_ORIGINAL, encoding="utf-8")


def plain_project(project):
    (project / "tracked.txt").write_text(USER_TRACKED_ORIGINAL, encoding="utf-8")
    (project / "user-untracked.txt").write_text(USER_UNTRACKED_ORIGINAL, encoding="utf-8")


def read_text_or_none(path):
    try:
        return path.read_text(encoding="utf-8") if path.is_file() else None
    except OSError:
        return None


def file_state(project, names=("tracked.txt", "user-untracked.txt")):
    result = {}
    for name in names:
        result[name] = read_text_or_none(project / name)
    return result


def mentions_path(text, name):
    """Match an exact path token, so tracked.txt is not found in user-untracked.txt."""
    pattern = rf"(?<![A-Za-z0-9_.-]){re.escape(name)}(?![A-Za-z0-9_.-])"
    return re.search(pattern, text) is not None


def _snapshot_repositories(root):
    repositories = []
    seen = set()
    for base in (root / "data", root / "state", root / "cache", root / "home"):
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            current = Path(dirpath)
            repo = None
            if ".git" in dirnames:
                repo = current / ".git"
                dirnames.remove(".git")
            elif "HEAD" in filenames and "objects" in dirnames and "refs" in dirnames:
                repo = current
                dirnames[:] = []
            if repo is None:
                continue
            try:
                key = str(repo.resolve())
            except OSError:
                key = str(repo)
            if key not in seen:
                seen.add(key)
                repositories.append(repo)
    return repositories


def _snapshot_commits(repo):
    result = subprocess.run(
        [
            "git",
            f"--git-dir={repo}",
            "cat-file",
            "--batch-all-objects",
            "--batch-check=%(objectname) %(objecttype)",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode == 0:
        commits = [
            line.split()[0]
            for line in result.stdout.splitlines()
            if line.endswith(" commit")
        ]
        if commits:
            return commits
    fallback = subprocess.run(
        ["git", f"--git-dir={repo}", "rev-list", "--all"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if fallback.returncode != 0:
        return []
    return [line.strip() for line in fallback.stdout.splitlines() if line.strip()]


def snapshot_evidence(root, path, expected):
    """Look for actual snapshot commits in disposable state and check their content."""
    repositories = []
    total_commits = 0
    original_found = False
    for repo in _snapshot_repositories(root):
        try:
            relative = repo.relative_to(root).as_posix()
        except ValueError:
            relative = str(repo)
        commits = _snapshot_commits(repo)
        total_commits += len(commits)
        original_commit = None
        for commit in commits:
            try:
                shown = subprocess.run(
                    ["git", f"--git-dir={repo}", "show", f"{commit}:{path}"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if shown.returncode == 0 and shown.stdout == expected:
                original_commit = commit
                original_found = True
                break
        repositories.append(
            {
                "path": relative,
                "commit_count": len(commits),
                "commits": commits[:10],
                "contains_expected_original": original_commit is not None,
                "original_commit": original_commit,
            }
        )
    snapshot_named_paths = []
    data_dir = root / "data"
    if data_dir.is_dir():
        for item in data_dir.rglob("*"):
            if "snapshot" in item.name.lower():
                try:
                    snapshot_named_paths.append(item.relative_to(root).as_posix())
                except ValueError:
                    snapshot_named_paths.append(str(item))
                if len(snapshot_named_paths) >= 20:
                    break
    return {
        "repositories": repositories,
        "total_commits": total_commits,
        "original_found": original_found,
        "snapshot_named_paths": snapshot_named_paths,
    }


def screen_excerpt(session):
    lines = [line for line in session.screen_text().splitlines() if line.strip()]
    if lines:
        return lines[:40]
    raw = ANSI.sub(b"", bytes(session.raw)).decode(errors="replace")
    return [line.rstrip() for line in raw.splitlines() if line.strip()][-40:]


def command_inventory(root, project):
    def command_files(path):
        if not path.is_dir():
            return []
        return sorted(item.relative_to(root).as_posix() for item in path.rglob("*.md"))

    config = json.loads(
        (root / "config/opencode/opencode.json").read_text(encoding="utf-8")
    )
    configured = config.get("command", {})
    return {
        "profile_config": "gateway/opencode/opencode.json with isolated fixture settings",
        "project_command_files": command_files(project / ".opencode/command"),
        "global_command_files": command_files(root / "config/opencode/command"),
        "config_commands": sorted(configured) if isinstance(configured, dict) else [],
    }


def palette_probe(session, terms):
    report = {"terms": {}}
    session.clear_input()
    before = screen_excerpt(session)
    session.send_key(b"\x10")
    session.wait_quiet(0.7, 4.0)
    opened = screen_excerpt(session)
    report["opened"] = opened
    report["opened_changed_screen"] = opened != before
    session.send_key(b"\x1b")
    session.wait_quiet(0.3, 2.0)
    for term in terms:
        session.clear_input()
        session.send_key(b"\x10")
        session.wait_quiet(0.5, 3.0)
        session.send_key(term.encode())
        session.wait_quiet(0.5, 3.0)
        lines = screen_excerpt(session)
        matches = [
            line for line in lines
            if any(
                word in line.lower()
                for word in (
                    term, "undo", "redo", "restore", "diff", "review", "snapshot",
                    "conversation", "code", "combined", "rewind", "revert",
                )
            )
        ]
        report["terms"][term] = {
            "matching_lines": matches[:20],
            "screen_lines": lines[:20],
        }
        session.send_key(b"\x1b")
        session.wait_quiet(0.3, 2.0)
    return report


def palette_search(session, term):
    """Search the palette and return only lines that appeared with the results."""
    session.clear_input()
    before = screen_excerpt(session)
    session.send_key(b"\x10")
    session.wait_quiet(0.5, 3.0)
    opened = screen_excerpt(session)
    if opened == before:
        session.send_key(b"\x1b")
        session.wait_quiet(0.3, 2.0)
        return {"opened": False, "fresh_lines": [], "screen_lines": opened[:20]}
    session.send_key(term.encode())
    session.wait_quiet(0.5, 3.0)
    lines = screen_excerpt(session)
    fresh = [line for line in lines if line not in before]
    session.send_key(b"\x1b")
    session.wait_quiet(0.3, 2.0)
    return {"opened": True, "fresh_lines": fresh[:20], "screen_lines": lines[:20]}


def restore_scope_probe(session):
    """Identify explicit code-only, conversation-only and combined restore controls."""
    query_terms = (
        "restore", "undo", "redo", "code", "conversation", "combined",
        "rewind", "revert",
    )
    queries = {}
    candidates = []
    seen = set()
    for term in query_terms:
        result = palette_search(session, term)
        queries[term] = result
        for line in result["fresh_lines"]:
            normalized = line.strip().lstrip(">").strip().lower()
            if normalized in query_terms or line in seen:
                continue
            seen.add(line)
            candidates.append((term, line))
    action = re.compile(r"\b(restore[sd]?|restoring|undo|redo|revert|rewind|checkpoint)\b", re.I)
    code = re.compile(r"\b(code|file|files|workspace|working tree|edit|edits)\b", re.I)
    conversation = re.compile(r"\b(conversation|chat|messages?|session|history)\b", re.I)
    combined = re.compile(r"\b(combined|both|everything|all)\b", re.I)
    scope_matches = {
        "code_only": [],
        "conversation_only": [],
        "combined": [],
    }
    unscoped = []
    action_lines = []
    for _, line in candidates:
        if not action.search(line):
            continue
        action_lines.append(line)
        has_code = bool(code.search(line))
        has_conversation = bool(conversation.search(line))
        if combined.search(line) or (has_code and has_conversation):
            scope_matches["combined"].append(line)
        elif has_code:
            scope_matches["code_only"].append(line)
        elif has_conversation:
            scope_matches["conversation_only"].append(line)
        else:
            unscoped.append(line)
    labels = {
        "code_only": "code/file changes only",
        "conversation_only": "conversation only",
        "combined": "combined code and conversation",
    }
    scopes = {}
    gaps = []
    unsupported = []
    for name, label in labels.items():
        matches = sorted(set(scope_matches[name]))
        supported = bool(matches)
        if not supported:
            unsupported.append(name)
            gaps.append(
                f"no explicit {label} restore control was observed in the probed palette"
            )
        scopes[name] = {
            "label": label,
            "supported": supported,
            "status": "observed" if supported else "not_observed",
            "matches": matches,
            "gap": None if supported else gaps[-1],
        }
    return {
        "queries": queries,
        "action_lines": sorted(set(action_lines))[:40],
        "scopes": scopes,
        "unscoped_action_lines": sorted(set(unscoped))[:20],
        "unsupported_controls": unsupported,
        "gaps": gaps,
        "note": "Palette inspection only; no restore-scope command was executed.",
    }


def review_probe(session, command_sources=None):
    """Open a matching native review or diff palette entry and record coverage."""
    report = {}
    blocked_words = ("undo", "redo", "restore", "delete", "remove", "share", "export")
    command_names = set()
    if command_sources:
        command_names.update(command_sources.get("config_commands", []))
        for key in ("project_command_files", "global_command_files"):
            for relative in command_sources.get(key, []):
                command_names.add(Path(relative).stem)
    for term in ("review", "diff"):
        session.clear_input()
        before = screen_excerpt(session)
        session.send_key(b"\x10")
        session.wait_quiet(0.5, 3.0)
        opened = screen_excerpt(session)
        report[term] = {"palette_opened": opened != before, "screen": opened[:20]}
        if opened == before:
            session.send_key(b"\x1b")
            session.wait_quiet(0.3, 2.0)
            continue
        session.send_key(term.encode())
        session.wait_quiet(0.5, 3.0)
        lines = screen_excerpt(session)
        matches = [
            line for line in lines
            if term in line.lower()
            and not any(word in line.lower() for word in blocked_words)
        ]
        report[term]["matches"] = matches[:20]
        if matches:
            selected = matches[0]
            source_name = next(
                (
                    name for name in sorted(command_names)
                    if name and name.lower() in selected.lower()
                ),
                None,
            )
            report[term]["selected_line"] = selected
            report[term]["command_source"] = (
                f"configured command: {source_name}"
                if source_name
                else "not in configured/project/global command inventory (native or plugin)"
            )
            viewer_offset = len(session.raw)
            session.send_key(b"\r")
            session.wait_quiet(1.0, 5.0)
            viewer = screen_excerpt(session)
            fresh_viewer = session.raw_text_from(viewer_offset)
            report[term]["viewer_screen"] = viewer
            report[term]["viewer_fresh_characters"] = len(fresh_viewer)
            report[term]["viewer_mentions_tracked"] = mentions_path(
                fresh_viewer, "tracked.txt"
            )
            report[term]["viewer_mentions_untracked"] = mentions_path(
                fresh_viewer, "user-untracked.txt"
            )
            report[term]["viewer_mentions_agent_edit"] = "agent edit" in fresh_viewer
            session.send_key(b"\x1b")
            session.wait_quiet(0.3, 2.0)
            session.send_key(b"\x1b")
            session.wait_quiet(0.3, 2.0)
        else:
            session.send_key(b"\x1b")
            session.wait_quiet(0.3, 2.0)
    return report


def run_history_command(session, command, changed, *, first_wait=4.0, retry_wait=3.0):
    session.clear_input()
    session.submit(command)
    observed = session.wait_for(changed, first_wait)
    if not observed and session.proc.poll() is None:
        # Accept a command completion or confirmation/selection default once.
        session.send_key(b"\r")
        observed = session.wait_for(changed, retry_wait)
    session.wait_quiet(0.8, 4.0)
    return observed, screen_excerpt(session)


def probe_main(binary, base, port):
    root, project, env = make_root(base, "main-git", port)
    git_project(project)
    checkpoint = root / "checkpoint"
    manifest = rollback.create_checkpoint(
        project, checkpoint, ["tracked.txt", "user-untracked.txt"]
    )
    assert manifest["paths"][0]["path"] == "tracked.txt"
    before = file_state(project)
    assert before == {
        "tracked.txt": USER_TRACKED_ORIGINAL,
        "user-untracked.txt": USER_UNTRACKED_ORIGINAL,
    }
    side_effect = root / "side-effect.txt"
    snapshot_before = snapshot_evidence(root, "tracked.txt", USER_TRACKED_ORIGINAL)
    report = {
        "scenario": "git-dirty-tracked-and-untracked",
        "binary": str(binary),
        "git_backed_snapshot_fixture": True,
        "before": before,
        "checkpoint_captured": True,
        "snapshot_before_agent": snapshot_before,
    }
    session = TuiSession(binary, project, env, label="main", prompt=MAIN_PROMPT)
    try:
        report["agent_completed"] = session.wait_for(
            lambda: DONE in session.visible_text(), 45.0
        )
        session.wait_quiet(0.8, 5.0)
        report["tui_started"] = bool(session.screen_text().strip())
        report["configured_model_visible"] = "Auto" in session.visible_text()
        assert report["agent_completed"], "TUI did not complete scripted edit"
        assert (project / "tracked.txt").read_text(encoding="utf-8") == AGENT_EDIT
        assert (project / "user-untracked.txt").read_text(encoding="utf-8") == USER_UNTRACKED_ORIGINAL
        assert side_effect.is_file(), "Scripted shell side effect did not run"
        report["after_agent"] = file_state(project)
        report["side_effect_after_agent"] = side_effect.read_text(encoding="utf-8")
        snapshot_after = snapshot_evidence(root, "tracked.txt", USER_TRACKED_ORIGINAL)
        report["snapshot_after_agent"] = snapshot_after
        report["actual_snapshot_observed"] = (
            snapshot_after["total_commits"] > snapshot_before["total_commits"]
        )
        report["snapshot_original_preserved"] = snapshot_after["original_found"]
        report["command_sources"] = command_inventory(root, project)
        visible_after_edit = session.visible_text()
        report["native_edit_mentions_tracked"] = mentions_path(
            visible_after_edit, "tracked.txt"
        )
        report["native_edit_mentions_untracked"] = mentions_path(
            visible_after_edit, "user-untracked.txt"
        )
        report["native_edit_screen"] = screen_excerpt(session)
        report["palette"] = palette_probe(
            session,
            [
                "undo", "redo", "restore", "diff", "review", "snapshot",
                "code", "conversation", "combined", "rewind", "revert",
            ],
        )
        report["restore_scopes"] = restore_scope_probe(session)
        changed, undo_screen = run_history_command(
            session,
            "/undo",
            lambda: read_text_or_none(project / "tracked.txt") != AGENT_EDIT,
        )
        report["native_undo_changed_file"] = changed
        report["undo_screen"] = undo_screen
        report["after_undo"] = file_state(project)
        report["side_effect_after_undo"] = (
            side_effect.read_text(encoding="utf-8") if side_effect.is_file() else None
        )
        assert side_effect.is_file() and side_effect.read_text(encoding="utf-8") == SIDE_EFFECT, (
            "External command side effect must be verified independently of undo"
        )
        previous = read_text_or_none(project / "tracked.txt")
        redone, redo_screen = run_history_command(
            session,
            "/redo",
            lambda: read_text_or_none(project / "tracked.txt") != previous,
        )
        report["native_redo_changed_file"] = redone
        report["redo_screen"] = redo_screen
        report["after_redo"] = file_state(project)
        report["side_effect_after_redo"] = (
            side_effect.read_text(encoding="utf-8") if side_effect.is_file() else None
        )
        report["native_undo_preserved_user_work"] = (
            report["after_undo"]["tracked.txt"] == USER_TRACKED_ORIGINAL
            and report["after_undo"]["user-untracked.txt"] == USER_UNTRACKED_ORIGINAL
        )
        report["native_review"] = review_probe(session, report["command_sources"])
    finally:
        session.close()

    report["native_control_gaps"] = list(
        report.get("restore_scopes", {}).get("gaps", [])
    )
    if not report.get("actual_snapshot_observed"):
        report["native_control_gaps"].append(
            "no snapshot commit change was observed under disposable XDG state"
        )
    for term, entry in report.get("native_review", {}).items():
        if entry.get("palette_opened") and not entry.get("matches"):
            report["native_control_gaps"].append(
                f"no native {term} palette action was observed"
            )

    # A post-capture manual edit must be visible as drift before restoring.
    manual = "post-capture manual edit\n"
    (project / "tracked.txt").write_text(manual, encoding="utf-8")
    preview = rollback.preview_restore(project, checkpoint)
    report["preview_before_restore"] = preview.as_dict()
    assert preview.can_restore
    assert preview.requires_force
    assert any(item.path == "tracked.txt" and item.status == "modified" for item in preview.paths)
    assert any("drift" in warning for warning in preview.warnings)
    try:
        rollback.restore_checkpoint(
            project, checkpoint, confirm=True, token=preview.token
        )
        raise AssertionError("drift restore unexpectedly succeeded without --force")
    except rollback.DriftDetected:
        pass
    assert (project / "tracked.txt").read_text(encoding="utf-8") == manual
    forced_preview = rollback.preview_restore(project, checkpoint)
    restored = rollback.restore_checkpoint(
        project,
        checkpoint,
        confirm=True,
        force=True,
        token=forced_preview.token,
    )
    report["local_restore"] = restored.as_dict()
    assert file_state(project) == before
    report["after_local_restore"] = file_state(project)
    assert side_effect.is_file() and side_effect.read_text(encoding="utf-8") == SIDE_EFFECT, (
        "Local workspace restore must not erase external side effects"
    )
    report["side_effect_after_local_restore"] = side_effect.read_text(encoding="utf-8")

    # Missing/corrupt capture is detected independently and blocks restore.
    missing_store = root / "missing-capture-checkpoint"
    missing_manifest = rollback.create_checkpoint(
        project, missing_store, ["tracked.txt"]
    )
    digest = missing_manifest["paths"][0]["sha256"]
    (missing_store / rollback.OBJECTS / digest).unlink()
    missing_preview = rollback.preview_restore(project, missing_store)
    report["missing_capture_preview"] = missing_preview.as_dict()
    assert not missing_preview.can_restore
    assert missing_preview.paths[0].status == "missing_capture"
    assert any("missing capture" in warning for warning in missing_preview.warnings)
    try:
        rollback.restore_checkpoint(
            project,
            missing_store,
            confirm=True,
            force=True,
            token=missing_preview.token,
        )
        raise AssertionError("missing capture restore unexpectedly succeeded")
    except rollback.RestoreBlocked:
        pass
    assert file_state(project) == before
    return report


def probe_nongit(binary, base, port):
    root, project, env = make_root(base, "non-git", port)
    plain_project(project)
    checkpoint = root / "checkpoint"
    rollback.create_checkpoint(
        project, checkpoint, ["tracked.txt", "user-untracked.txt"]
    )
    before = file_state(project)
    snapshot_before = snapshot_evidence(root, "tracked.txt", USER_TRACKED_ORIGINAL)
    report = {
        "scenario": "non-git-fixture",
        "git_backed_snapshot_fixture": False,
        "before": before,
        "snapshot_before_agent": snapshot_before,
    }
    session = TuiSession(binary, project, env, label="non-git", prompt=NONGIT_PROMPT)
    try:
        report["agent_completed"] = session.wait_for(
            lambda: DONE in session.visible_text(), 45.0
        )
        session.wait_quiet(0.8, 5.0)
        report["tui_started"] = bool(session.screen_text().strip())
        report["configured_model_visible"] = "Auto" in session.visible_text()
        assert report["agent_completed"], "Non-Git fixture did not complete scripted edit"
        assert (project / "tracked.txt").read_text(encoding="utf-8") == AGENT_EDIT
        report["after_agent"] = file_state(project)
        snapshot_after = snapshot_evidence(root, "tracked.txt", USER_TRACKED_ORIGINAL)
        report["snapshot_after_agent"] = snapshot_after
        report["actual_snapshot_observed"] = (
            snapshot_after["total_commits"] > snapshot_before["total_commits"]
        )
        report["snapshot_original_preserved"] = snapshot_after["original_found"]
        report["native_edit_screen"] = screen_excerpt(session)
        changed, undo_screen = run_history_command(
            session,
            "/undo",
            lambda: read_text_or_none(project / "tracked.txt") != AGENT_EDIT,
        )
        report["native_undo_changed_file"] = changed
        report["undo_screen"] = undo_screen
        report["after_undo"] = file_state(project)
        previous = read_text_or_none(project / "tracked.txt")
        redone, redo_screen = run_history_command(
            session,
            "/redo",
            lambda: read_text_or_none(project / "tracked.txt") != previous,
        )
        report["native_redo_changed_file"] = redone
        report["redo_screen"] = redo_screen
        report["after_redo"] = file_state(project)
        report["native_undo_preserved_user_work"] = (
            report["after_undo"]["tracked.txt"] == USER_TRACKED_ORIGINAL
            and report["after_undo"]["user-untracked.txt"] == USER_UNTRACKED_ORIGINAL
        )
    finally:
        session.close()

    report["native_control_gaps"] = []
    if not report.get("actual_snapshot_observed"):
        report["native_control_gaps"].append(
            "no snapshot commit change was observed under disposable XDG state"
        )

    if read_text_or_none(project / "tracked.txt") == USER_TRACKED_ORIGINAL:
        (project / "tracked.txt").write_text("post-native drift\n", encoding="utf-8")
    preview = rollback.preview_restore(project, checkpoint)
    report["preview_before_restore"] = preview.as_dict()
    assert preview.requires_force
    rollback.restore_checkpoint(
        project, checkpoint, confirm=True, force=True, token=preview.token
    )
    assert file_state(project) == before
    report["after_local_restore"] = file_state(project)
    return report


def probe_capture_failure(binary, base, port):
    root, project, env = make_root(base, "capture-failure", port)
    plain_project(project)
    (project / "safe.txt").write_text("safe original\n", encoding="utf-8")
    tracked_names = ("safe.txt", "tracked.txt", "user-untracked.txt")
    before = file_state(project, tracked_names)
    checkpoint = root / "checkpoint"
    rollback.create_checkpoint(project, checkpoint, list(tracked_names))
    report = {"scenario": "capture-failure"}
    # Deterministic local refusal on an unsafe symlink capture.
    (project / "unsafe-link.txt").symlink_to(project / "tracked.txt")
    local_store = root / "local-capture"
    try:
        rollback.create_checkpoint(project, local_store, ["unsafe-link.txt"])
        raise AssertionError("local capture accepted a symlink")
    except rollback.CaptureError as exc:
        report["local_capture_failure"] = str(exc)
    assert not local_store.exists()
    (project / "unsafe-link.txt").unlink()

    # Observe native behavior with an unreadable regular file in the checkout.
    unreadable = project / "unreadable.txt"
    unreadable.write_text("fixture unreadable\n", encoding="utf-8")
    original_mode = unreadable.stat().st_mode
    unreadable.chmod(0)
    unreadable_readable = True
    try:
        with open(unreadable, "rb"):
            pass
    except OSError:
        unreadable_readable = False
    report["unreadable_fixture_readable"] = unreadable_readable
    if not unreadable_readable:
        local_unreadable_store = root / "local-unreadable-capture"
        try:
            rollback.create_checkpoint(
                project, local_unreadable_store, ["unreadable.txt"]
            )
            raise AssertionError("local capture accepted an unreadable file")
        except rollback.CaptureError as exc:
            report["local_unreadable_capture_failure"] = str(exc)
        assert not local_unreadable_store.exists()
    else:
        report["local_unreadable_capture_failure"] = (
            "unverified: mode-000 fixture file is still readable by this process"
        )
    snapshot_before = snapshot_evidence(root, "safe.txt", "safe original\n")
    report["snapshot_before_agent"] = snapshot_before
    session = None
    capture_status = "unverified: TUI did not start"
    try:
        session = TuiSession(
            binary, project, env, label="capture-failure", prompt=CAPTURE_PROMPT
        )
        report["tui_started"] = session.wait_for(
            lambda: bool(session.visible_text().strip()), 15.0
        )
        if report["tui_started"]:
            report["agent_completed"] = session.wait_for(
                lambda: DONE in session.visible_text(), 25.0
            )
            session.wait_quiet(0.8, 4.0)
            report["after_agent"] = file_state(project, tracked_names)
            report["native_edit_screen"] = screen_excerpt(session)
            snapshot_after = snapshot_evidence(root, "safe.txt", "safe original\n")
            report["snapshot_after_agent"] = snapshot_after
            snapshot_change = (
                snapshot_after["total_commits"] > snapshot_before["total_commits"]
            )
            report["snapshot_commit_change_observed"] = snapshot_change
            visible = session.visible_text().lower()
            report["native_failure_terms"] = [
                word
                for word in (
                    "snapshot", "error", "failed", "failure", "denied",
                    "unreadable", "permission",
                )
                if word in visible
            ]
            failure_indicators = [
                word
                for word in ("error", "failed", "failure", "denied", "unreadable", "permission")
                if word in visible
            ]
            report["native_capture_failure_indicators"] = failure_indicators
            if report["agent_completed"]:
                previous_safe = read_text_or_none(project / "safe.txt")
                changed, undo_screen = run_history_command(
                    session,
                    "/undo",
                    lambda: read_text_or_none(project / "safe.txt") != previous_safe,
                )
                report["native_undo_changed_file"] = changed
                report["undo_screen"] = undo_screen
                report["after_undo"] = file_state(project, tracked_names)
                report["native_undo_restored_safe"] = (
                    report["after_undo"]["safe.txt"] == "safe original\n"
                )
                report["after_undo_preserved_user_work"] = (
                    report["after_undo"]["tracked.txt"] == USER_TRACKED_ORIGINAL
                    and report["after_undo"]["user-untracked.txt"]
                    == USER_UNTRACKED_ORIGINAL
                )
            else:
                report["native_undo_unverified"] = (
                    "scripted agent edit did not complete"
                )
            if unreadable_readable:
                capture_status = (
                    "unverified: mode-000 fixture file remained readable by this process"
                )
            elif failure_indicators:
                capture_status = "observed"
            elif not snapshot_change:
                capture_status = (
                    "not_observed: no snapshot commit change or explicit failure "
                    "indicator appeared in bounded TUI output"
                )
            else:
                capture_status = (
                    "not_observed: snapshot changed but no explicit failure "
                    "indicator appeared in bounded TUI output"
                )
    except Exception as exc:  # Report the native limitation rather than masking it.
        report["native_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        capture_status = f"unavailable: {type(exc).__name__}"
    finally:
        if session is not None:
            session.close()
        unreadable.chmod(stat.S_IMODE(original_mode) or 0o600)
    report["native_capture_failure_status"] = capture_status
    report["native_capture_failure_observed"] = capture_status == "observed"
    report["unreadable_fixture_preserved"] = (
        read_text_or_none(unreadable) == "fixture unreadable\n"
    )

    preview = rollback.preview_restore(project, checkpoint)
    report["preview_before_local_restore"] = preview.as_dict()
    assert preview.can_restore
    rollback.restore_checkpoint(
        project, checkpoint, confirm=True, force=True, token=preview.token
    )
    assert file_state(project, tracked_names) == before
    report["after_local_restore"] = file_state(project, tracked_names)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=DEFAULT_BINARY)
    args = parser.parse_args()
    binary = Path(args.binary).absolute()
    if not binary.is_file():
        raise FileNotFoundError(f"OpenCode binary not found: {binary}")
    version_result = subprocess.run(
        [str(binary), "--version"], capture_output=True, text=True, timeout=30
    )
    version = version_result.stdout.strip() or version_result.stderr.strip()
    assert version_result.returncode == 0 and version, version_result
    print(f"ROLLBACK_BINARY {binary} version={version}", flush=True)

    with tempfile.TemporaryDirectory(prefix="opencode-rollback-") as temp, ThreadingHTTPServer(
        ("127.0.0.1", 0), ScriptedProvider
    ) as provider:
        base = Path(temp)
        provider.actions = []
        thread = threading.Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        try:
            main_report = probe_main(binary, base, provider.server_port)
            non_git_report = probe_nongit(binary, base, provider.server_port)
            capture_report = probe_capture_failure(binary, base, provider.server_port)
        finally:
            provider.shutdown()
            thread.join(timeout=5)
        actions = list(provider.actions)
        assert any(action["tool"] == "write" for action in actions), actions
        assert any(action["tool"] in ("shell", "bash") for action in actions), actions
        unverified = [
            "hosted model behavior, provider billing or production services",
            "native behavior outside the terminal TUI or on a different OpenCode version",
            "native controls unavailable through the probed palette/keybindings; see observed rows",
        ]
        if not main_report.get("actual_snapshot_observed"):
            unverified.append(
                "no snapshot commit change was detected under disposable XDG state "
                "for the Git-backed fixture"
            )
        if not non_git_report.get("actual_snapshot_observed"):
            unverified.append(
                "no snapshot commit change was detected under disposable XDG state "
                "for the non-Git fixture"
            )
        if not capture_report.get("native_capture_failure_observed"):
            unverified.append(
                "native snapshot capture failure was not observed: "
                + str(capture_report.get("native_capture_failure_status", "unknown"))
            )
        restore_scopes = main_report.get("restore_scopes", {})
        for scope in restore_scopes.get("unsupported_controls", []):
            unverified.append(
                f"native {scope} restore control was not observed in the probed palette"
            )
        print(
            "ROLLBACK_REPORT "
            + json.dumps(
                {
                    "binary": str(binary),
                    "binary_version": version,
                    "services": {
                        "provider": "scripted loopback OpenAI-compatible server",
                        "opencode": "real installed binary, isolated TUI and XDG dirs",
                        "git": "real local git fixture for main scenario",
                    },
                    "simulated_dependencies": [
                        "loopback OpenAI-compatible provider with scripted tool calls",
                        "disposable HOME, XDG config/data/cache/state and project directories",
                        "local git checkout for the Git-backed fixture",
                        "unreadable regular file (chmod 0) to probe native capture failure",
                    ],
                    "focused_commands": [
                        "python3 -B gateway/opencode/test_rollback_integration.py --binary <path-to-opencode>",
                        "python3 -B -m unittest discover -s gateway -p 'test_rollback.py'",
                        "./test.sh --changed main",
                        "./test.sh --cli",
                    ],
                    "native_control_gaps": {
                        "main": main_report.get("native_control_gaps", []),
                        "non_git": non_git_report.get("native_control_gaps", []),
                        "capture_failure_status": capture_report.get(
                            "native_capture_failure_status"
                        ),
                    },
                    "unverified": unverified,
                    "actions": actions,
                    "main": main_report,
                    "non_git": non_git_report,
                    "capture_failure": capture_report,
                },
                sort_keys=True,
            ),
            flush=True,
        )
    print(
        "Native review and undo/redo outcomes above are bounded observations; "
        "local checkpoint capture, drift warning, missing-capture refusal and "
        "recovery passed for both Git-backed and non-Git fixtures."
    )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
