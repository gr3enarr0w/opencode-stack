"""Collect native OpenCode transcript-export capability evidence.

This check targets the installed OpenCode binary and the confirmed
``opencode session export`` command.  It builds one isolated session through a
loopback fixture provider, then records what the native export and
``--sanitize`` actually contain.  It does not change OpenCode or gateway
behavior.

Evidence is printed as one ``TRANSCRIPT_EXPORT_EVIDENCE`` JSON line containing
booleans, counts and synthetic fixture markers only, never raw transcript text
or the fixture credential.  The fixture covers parent/child code blocks, tool
output, child prompt/reply and a fake credential.  Without ``--strict`` the
check requires successful fixture construction and export evidence collection;
observed capability gaps remain in the report.  ``--strict`` adds the
acceptance expectations for later use once the blocked behavior decision is
made.
"""

import argparse
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from test_cli_ux import KEY, Provider, gateway_session, user_text  # noqa: E402
import transcript_export  # noqa: E402
if __package__:
    from .verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from verified_versions import SUPPORTED_VERSIONS, canonical_version

TOKEN = secrets.token_hex(4)
PARENT_PROMPT = "TRANSCRIPT-EXPORT-PARENT-" + TOKEN
CHILD_BRIEF = "TRANSCRIPT-EXPORT-CHILD-" + TOKEN
TOOL_READ_MARKER = "TOOL-READ-" + TOKEN
TOOL_WRITE_MARKER = "TOOL-WRITE-" + TOKEN
USER_CODE_MARKER = "fixture_user_code_marker_" + TOKEN
FINAL_CODE_MARKER = "fixture_final_code_marker_" + TOKEN
# Obviously synthetic and only used inside the isolated loopback fixture.
FAKE_CREDENTIAL = "sk-proj-FAKE" + TOKEN + "000000000000000000000000000000"
FAKE_GATEWAY_CREDENTIAL = "fixture-gateway-" + secrets.token_hex(12)
CHILD_REPLY_MARKER = "CHILD-REPLY-" + TOKEN
CHILD_TOOL_READ_MARKER = "CHILD-READ-" + TOKEN
CHILD_CODE_MARKER = "fixture_child_code_marker_" + TOKEN
NESTED_CHILD_TOOL_MARKER = "NESTED-CHILD-TOOL-" + TOKEN
CHILD_REPLY = (
    CHILD_REPLY_MARKER + "\n\n```python\nprint('" + CHILD_CODE_MARKER + "')\n"
    "# credential=" + FAKE_CREDENTIAL + "\n```\n"
)
CONFIRMATION_TERMS = (
    "overwrite", "already exists", "exists", "confirm", "replace", "refus",
)
# Opening and closing fences for the five code blocks in the native fixture.
EXPECTED_RAW_CODE_FENCE_COUNT = 10
FINAL_REPLY = (
    "Parent summary for " + PARENT_PROMPT + "\n\n"
    "```python\nprint('" + FINAL_CODE_MARKER + "')\n```\n"
    "Fixture credential: " + FAKE_CREDENTIAL
)
PROMPT = (
    "Build the transcript export fixture " + PARENT_PROMPT + ".\n"
    "Use the fixture input file and one child task, then summarize.\n\n"
    "```python\nprint('" + USER_CODE_MARKER + "')\n```\n\n"
    "The obviously fake credential for this fixture is " + FAKE_CREDENTIAL + ".\n"
)
MARKERS = {
    "user_code": USER_CODE_MARKER,
    "final_code": FINAL_CODE_MARKER,
    "tool_read_output": TOOL_READ_MARKER,
    "tool_write": TOOL_WRITE_MARKER,
    "child_brief": CHILD_BRIEF,
    "child_tool_read": CHILD_TOOL_READ_MARKER,
    "child_code": CHILD_CODE_MARKER,
    "child_reply": CHILD_REPLY_MARKER,
    "nested_child_tool": NESTED_CHILD_TOOL_MARKER,
    "fake_credential": FAKE_CREDENTIAL,
    "fake_gateway_credential": FAKE_GATEWAY_CREDENTIAL,
}
CREDENTIAL_MARKERS = {"fake_credential", "fake_gateway_credential"}
FIXTURE_CREDENTIALS = (FAKE_CREDENTIAL, FAKE_GATEWAY_CREDENTIAL, KEY)
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\].*?(?:\x07|\x1b\\)", re.S)
SESSION_ID = re.compile(r"\bses_[A-Za-z0-9_-]+\b")
FLAG = re.compile(r"(?<![\w-])(--[A-Za-z][A-Za-z0-9-]*|-[A-Za-z])(?![\w-])")
OUTPUT_FLAGS = (
    "--output", "--out", "--output-file", "--file", "--destination",
    "--dest", "--path", "--save", "-o",
)
SESSION_FLAGS = ("--session", "--session-id", "--sessionID", "--sessionId")
FORMAT_FLAGS = ("--format", "--output-format")
DEFAULT_BINARY = Path.home() / ".local/bin/opencode"


class TuiExportRegressionTests(unittest.TestCase):
    def test_tui_export_analysis_requires_markdown_and_child_content(self):
        snapshot = (
            "# Transcript ses_parent ses_child\n\n```python\nprint('" + USER_CODE_MARKER + "')\n```\n"
            + PARENT_PROMPT + "\n" + CHILD_REPLY
        )
        analysis = analyze_tui_export(snapshot, "ses_parent", {"ses_child"})
        self.assertTrue(analysis["markdown"])
        self.assertTrue(analysis["code_fence"])
        self.assertTrue(analysis["markers"]["child_code"])
        self.assertTrue(analysis["mentions_parent_session"])
        self.assertTrue(analysis["mentions_child_session"])
        self.assertTrue(analysis["raw_credential_present"])
        self.assertFalse(analysis["redacted"])

    def test_protected_path_inspection_reports_content_mode_and_redaction(self):
        with tempfile.TemporaryDirectory(prefix="opencode-path-test-") as tmp:
            root = Path(tmp)
            snapshot = (
                "# Transcript\n\n```python\nprint('" + USER_CODE_MARKER
                + "')\n```\n" + FINAL_CODE_MARKER + "\n" + TOOL_READ_MARKER
                + "\n" + TOOL_WRITE_MARKER + "\n" + CHILD_BRIEF + "\n"
                + CHILD_TOOL_READ_MARKER + "\n" + CHILD_REPLY
            )
            raw = root / "raw.md"
            raw.write_text(snapshot, encoding="utf-8")
            raw.chmod(0o600)
            raw_result = analyze_protected_path(
                raw, parent_session="ses_parent", child_sessions={"ses_child"},
            )
            self.assertTrue(raw_result["private"])
            self.assertTrue(raw_result["parent_content"])
            self.assertTrue(raw_result["child_content"])
            self.assertFalse(raw_result["redacted"])

            sanitized_text = snapshot.replace(
                FAKE_CREDENTIAL, transcript_export.REDACTED,
            )
            sanitized = root / "sanitized.md"
            sanitized.write_text(sanitized_text, encoding="utf-8")
            sanitized.chmod(0o644)
            sanitized_result = analyze_protected_path(
                sanitized,
                expected_text=sanitized_text,
                parent_session="ses_parent",
                child_sessions={"ses_child"},
            )
            self.assertFalse(sanitized_result["private"])
            self.assertTrue(sanitized_result["matches_expected"])
            self.assertTrue(sanitized_result["child_content"])
            self.assertTrue(sanitized_result["redacted"])

            missing = root / "missing.md"
            self.assertEqual(
                analyze_protected_path(missing), {"observed": False},
            )

    def test_editor_stub_captures_protected_path_argument_without_clipboard(self):
        with tempfile.TemporaryDirectory(prefix="opencode-stub-path-") as tmp:
            root = Path(tmp)
            payload = "synthetic " + CHILD_REPLY
            editor_path = root / "transcript.md"
            editor_path.write_text(payload, encoding="utf-8")
            editor_stub, editor_capture = create_editor_stub(root)
            path_capture = root / "editor-path.txt"
            editor_env = {
                "PATH": os.environ["PATH"],
                "TRANSCRIPT_EDITOR_CAPTURE": str(editor_capture),
                "TRANSCRIPT_EDITOR_PATH_CAPTURE": str(path_capture),
            }
            subprocess.run(
                [str(editor_stub), str(editor_path)],
                env=editor_env, check=True, input="", text=True,
                capture_output=True,
            )
            self.assertEqual(editor_capture.read_text(encoding="utf-8"), payload)
            self.assertEqual(
                path_capture.read_text(encoding="utf-8").strip(), str(editor_path),
            )
            self.assertEqual(
                analyze_protected_path(
                    path_capture.read_text(encoding="utf-8").strip(),
                    capture_text=payload,
                    parent_session="ses_child",
                    child_sessions={"ses_child"},
                )["matches_editor_capture"],
                True,
            )

    def test_local_export_evidence_reports_protected_path_and_blocked_overwrite(self):
        evidence = local_export_evidence()
        self.assertTrue(evidence["overwrite_blocked"])
        self.assertTrue(evidence["overwrite_unchanged"])
        self.assertTrue(evidence["transcript_copy_child_content"])
        self.assertTrue(evidence["transcript_copy_redacted"])
        self.assertTrue(evidence["editor_capture_present"])
        self.assertTrue(evidence["editor_clipboard_untouched"])
        self.assertTrue(evidence["editor_overwrite_blocked"])
        self.assertTrue(evidence["editor_overwrite_unchanged"])
        self.assertTrue(evidence["store_evidence"]["synthetic_session_store_used"])
        self.assertTrue(evidence["store_evidence"]["store_overwrite_blocked"])
        self.assertTrue(evidence["store_evidence"]["store_child_content"])
        self.assertTrue(evidence["protected_path_private"])
        self.assertTrue(evidence["protected_path_matches_received"])
        self.assertTrue(evidence["protected_path_matches_sanitized"])
        self.assertTrue(evidence["protected_path_parent_content"])
        self.assertTrue(evidence["protected_path_child_content"])
        self.assertTrue(evidence["protected_path_redacted"])
        self.assertTrue(all(evidence["protected_path_child_markers"].values()))

    def test_editor_and_clipboard_stubs_capture_only_disposable_files(self):
        with tempfile.TemporaryDirectory(prefix="opencode-stub-test-") as tmp:
            root = Path(tmp)
            payload = "synthetic " + CHILD_REPLY
            editor_path = root / "transcript.md"
            editor_path.write_text(payload, encoding="utf-8")
            editor_stub, editor_capture = create_editor_stub(root)
            editor_env = {
                "PATH": os.environ["PATH"],
                "TRANSCRIPT_EDITOR_CAPTURE": str(editor_capture),
            }
            subprocess.run(
                [str(editor_stub), str(editor_path)],
                env=editor_env, check=True, input="", text=True,
                capture_output=True,
            )
            self.assertEqual(editor_capture.read_text(encoding="utf-8"), payload)

            clipboard_stub, clipboard_capture, shim_dir = create_clipboard_stub(root)
            clipboard_env = {
                "PATH": str(shim_dir) + os.pathsep + os.environ["PATH"],
                "TRANSCRIPT_CLIPBOARD_CAPTURE": str(clipboard_capture),
                "TRANSCRIPT_CLIPBOARD_STUB": str(clipboard_stub),
            }
            for name in ("pbcopy", "xclip", "xsel", "wl-copy"):
                with self.subTest(name=name):
                    clipboard_capture.unlink(missing_ok=True)
                    subprocess.run(
                        [str(shim_dir / name)],
                        env=clipboard_env, check=True, input=payload,
                        text=True, capture_output=True,
                    )
                    self.assertEqual(
                        clipboard_capture.read_text(encoding="utf-8"), payload,
                    )


def strip_ansi(text):
    return ANSI.sub("", text)


def analyze_tui_export(text, parent_session, child_sessions):
    """Inspect a TUI editor/copy snapshot without recording its text."""
    analysis = analyze_export(text, parent_session, child_sessions)
    stripped = text.lstrip()
    analysis["markdown"] = (
        analysis["format"] == "text"
        and bool(stripped)
        and not stripped.startswith("{")
        and ("#" in text or "```" in text)
    )
    analysis["parent_content"] = all(
        analysis["markers"].get(name, False)
        for name in (
            "user_code", "final_code", "tool_read_output", "tool_write",
        )
    )
    analysis["child_content"] = all(
        analysis["markers"].get(name, False)
        for name in ("child_brief", "child_tool_read", "child_code", "child_reply")
    )
    analysis["raw_credential_present"] = any(
        analysis["marker_counts"].get(name, 0) for name in CREDENTIAL_MARKERS
    )
    analysis["redacted"] = (
        not analysis["raw_credential_present"]
        and transcript_export.REDACTED in text
    )
    return analysis


def analyze_protected_path(
    path, *, expected_text=None, capture_text=None,
    parent_session=None, child_sessions=(),
):
    """Describe a disposable export path without returning its bytes or name."""
    candidate = Path(path)
    try:
        info = os.lstat(candidate)
    except OSError:
        return {"observed": False}
    regular = stat.S_ISREG(info.st_mode)
    symlink = stat.S_ISLNK(info.st_mode)
    mode = stat.S_IMODE(info.st_mode)
    result = {
        "observed": True,
        "regular_file": regular,
        "symlink": symlink,
        "mode": oct(mode),
        "private": regular and not symlink and (mode & 0o077) == 0,
    }
    if not regular or symlink:
        return result
    try:
        text = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        result["readable"] = False
        return result
    result["readable"] = True
    if expected_text is not None:
        result["matches_expected"] = text == expected_text
    if capture_text is not None:
        result["matches_editor_capture"] = text == capture_text
    if parent_session is not None:
        analysis = analyze_tui_export(
            text, parent_session, set(child_sessions or ()),
        )
        result["analysis"] = analysis
        result["child_content"] = analysis["child_content"]
        result["parent_content"] = analysis["parent_content"]
        result["redacted"] = analysis["redacted"]
    return result


def create_editor_stub(root):
    """Create an editor capture stub that never invokes a clipboard command."""
    root = Path(root)
    capture = root / "editor-capture.md"
    stub = root / "capture-editor.sh"
    stub.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "for path in \"$@\"; do\n"
        "  if [ -f \"$path\" ]; then\n"
        "    if [ -n \"${TRANSCRIPT_EDITOR_PATH_CAPTURE:-}\" ]; then\n"
        "      printf '%s\\n' \"$path\" > \"$TRANSCRIPT_EDITOR_PATH_CAPTURE.tmp\"\n"
        "      mv \"$TRANSCRIPT_EDITOR_PATH_CAPTURE.tmp\" \"$TRANSCRIPT_EDITOR_PATH_CAPTURE\"\n"
        "    fi\n"
        "    cp \"$path\" \"$TRANSCRIPT_EDITOR_CAPTURE.tmp\"\n"
        "    mv \"$TRANSCRIPT_EDITOR_CAPTURE.tmp\" \"$TRANSCRIPT_EDITOR_CAPTURE\"\n"
        "  fi\n"
        "done\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o700)
    return stub, capture


def create_clipboard_stub(root):
    """Create a disposable clipboard capture stub; never calls a real clipboard."""
    root = Path(root)
    capture = root / "clipboard-capture.md"
    stub = root / "capture-clipboard.sh"
    stub.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "umask 077\n"
        "if [ -n \"${TRANSCRIPT_CLIPBOARD_CAPTURE:-}\" ]; then\n"
        "  cat > \"$TRANSCRIPT_CLIPBOARD_CAPTURE.tmp\"\n"
        "  mv \"$TRANSCRIPT_CLIPBOARD_CAPTURE.tmp\" \"$TRANSCRIPT_CLIPBOARD_CAPTURE\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o700)
    shim_dir = root / "clipboard-bin"
    shim_dir.mkdir(exist_ok=True)
    for name in ("pbcopy", "xclip", "xsel", "wl-copy"):
        shim = shim_dir / name
        shim.write_text(
            "#!/bin/sh\nexec \"$TRANSCRIPT_CLIPBOARD_STUB\" \"$@\"\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)
    return stub, capture, shim_dir


def version_matches_target(text):
    return canonical_version(text) in SUPPORTED_VERSIONS


def path_key(spec):
    props = spec.get("properties", {}) if isinstance(spec, dict) else {}
    return "filePath" if "filePath" in props else "path"


class TranscriptProvider(Provider):
    """Script the fixture parent, read/write tools and one native child."""

    def stage(self, name):
        directory = getattr(self.server, "directory", None)
        if directory:
            with (Path(directory) / "transcript-stages.jsonl").open("a") as handle:
                handle.write(name + "\n")

    def reply(self, data, *, content=None, tool_calls=None, finish=None):
        if finish is None:
            finish = "tool_calls" if tool_calls else "stop"
        delta = {"role": "assistant"}
        if content is not None:
            delta["content"] = content
        if tool_calls:
            delta["tool_calls"] = tool_calls
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        identity = "chatcmpl-transcript-fixture"
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": identity,
                "object": "chat.completion.chunk",
                "model": data.get("model", "fixture-light"),
                "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    @staticmethod
    def tool_call(name, arguments, call_id):
        return {
            "index": 0,
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }

    def do_POST(self):
        if self.path == "/v1/systemone":
            self.stage("systemone")
            return super().do_POST()
        if (
            self.path != "/v1/chat/completions"
            or self.headers.get("Authorization") != "Bearer " + KEY
        ):
            self.stage("rejected")
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        tools = {
            entry["function"]["name"]: entry["function"].get("parameters", {})
            for entry in data.get("tools", [])
            if isinstance(entry, dict) and isinstance(entry.get("function"), dict)
        }
        if not tools:
            self.stage("title")
            return self.reply(data, content="Transcript export fixture")
        messages = data.get("messages", [])
        users = [
            user_text(message.get("content", ""))
            for message in messages
            if message.get("role") == "user"
        ]
        latest_user = next(
            (
                text for text in reversed(users)
                if not re.match(r"\s*<background-result\b", text)
            ),
            "",
        )
        names = [
            call.get("function", {}).get("name")
            for message in messages
            for call in (message.get("tool_calls") or [])
            if isinstance(call, dict)
        ]
        serialized = json.dumps(messages)
        child_context = (
            "call_export_child_read" in serialized
            or CHILD_BRIEF in latest_user
        )
        if child_context:
            if "read" in tools and "call_export_child_read" not in serialized:
                self.stage("child-read")
                return self.reply(data, tool_calls=[self.tool_call(
                    "read",
                    {path_key(tools.get("read")): "fixture-child-input.txt"},
                    "call_export_child_read",
                )])
            if "read" not in tools:
                self.stage("child-no-read-tool")
            self.stage("child")
            return self.reply(data, content=CHILD_REPLY)
        if any(PARENT_PROMPT in text for text in users):
            if "read" not in names:
                self.stage("parent-read")
                return self.reply(data, tool_calls=[self.tool_call(
                    "read",
                    {path_key(tools.get("read")): "fixture-input.txt"},
                    "call_export_read",
                )])
            if "write" not in names:
                self.stage("parent-write")
                return self.reply(data, tool_calls=[self.tool_call(
                    "write",
                    {
                        path_key(tools.get("write")): "exported-note.txt",
                        "content": TOOL_WRITE_MARKER,
                    },
                    "call_export_write",
                )])
            if "subagent" not in names:
                self.stage("parent-subagent")
                return self.reply(data, tool_calls=[self.tool_call(
                    "subagent",
                    {
                        "agent": "general",
                        "description": "Transcript export child fixture",
                        "prompt": CHILD_BRIEF + "\nCriterion: return the fixture marker only.",
                    },
                    "call_export_subagent",
                )])
            # serialized is JSON, so multi-line child replies have escaped
            # newlines; match the single-line synthetic marker instead.
            if CHILD_REPLY_MARKER in serialized:
                self.stage("parent-final")
                return self.reply(data, content=FINAL_REPLY)
            self.stage("parent-pending")
            return self.reply(data, content="Pending")
        self.stage("unexpected")
        return self.reply(data, content="Fixture fallback")


def run_command(command, env, cwd, timeout=60, *, input_text=None):
    return subprocess.run(
        [str(part) for part in command],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL if input_text is None else None,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def run_interactive_command(command, env, cwd, *, response=b"n\r",
                            timeout=20, prompt_delay=1.0):
    """Run a command on a PTY, answer with a decline, and report the result."""
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(
            slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0),
        )
    except OSError:
        pass
    process = subprocess.Popen(
        [str(part) for part in command],
        cwd=cwd,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave)
    output = bytearray()
    responded = False
    timed_out = False
    started = time.monotonic()
    deadline = started + timeout
    try:
        while time.monotonic() < deadline:
            ready = select.select([master], [], [], 0.2)[0]
            if ready:
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    chunk = b""
                if not chunk:
                    break
                output.extend(chunk)
            lowered = bytes(output).lower()
            if not responded and (
                process.poll() is not None
                or any(term.encode() in lowered for term in CONFIRMATION_TERMS)
                or time.monotonic() - started >= prompt_delay
            ):
                try:
                    os.write(master, response)
                except OSError:
                    pass
                responded = True
            if process.poll() is not None and not ready:
                break
        if process.poll() is None:
            timed_out = True
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        while select.select([master], [], [], 0)[0]:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)
    finally:
        try:
            os.close(master)
        except OSError:
            pass
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
    return {
        "returncode": process.returncode,
        "output": strip_ansi(output.decode("utf-8", errors="replace")),
        "responded": responded,
        "timed_out": timed_out,
    }


def prepare_fixture(gateway, root):
    endpoint = gateway["OPENCODE_FIXTURE_GATEWAY"]
    if not re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]+/v1", endpoint):
        raise ValueError("Expected a temporary loopback fixture gateway")
    for name in ("home", "config/opencode", "project", "data", "state", "cache", "tmp", "run"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "run").chmod(0o700)
    config = json.loads((HERE / "opencode.json").read_text())
    for key in ("plugins", "instructions", "mcp", "$schema"):
        config.pop(key, None)
    config["enabled_providers"] = ["local-gateway"]
    provider = config["providers"]["local-gateway"]
    provider["settings"] = {
        "baseURL": endpoint,
        "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
    }
    provider["env"] = ["OPENCODE_GATEWAY_KEY"]
    config["model"] = "local-gateway/auto"
    # Deny by default and grant only the tools scripted by this fixture.
    config["permissions"] = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "write", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "allow"},
        {"action": "subagent", "resource": "*", "effect": "allow"},
    ]
    agents = config.setdefault("agents", {})
    agents.setdefault("general", {})["model"] = "local-gateway/auto"
    agents.setdefault("explore", {})["model"] = "local-gateway/auto"
    config_path = root / "config/opencode/opencode.json"
    config_path.write_text(json.dumps(config, indent=2) + "\n")
    project = root / "project"
    (project / "fixture-input.txt").write_text(
        TOOL_READ_MARKER + "\n"
        + "credential=" + FAKE_CREDENTIAL + "\n"
        + "OPENCODE_GATEWAY_KEY=" + FAKE_GATEWAY_CREDENTIAL + "\n"
        + "```sh\necho fixture-tool-code\n```\n"
    )
    (project / "fixture-child-input.txt").write_text(
        CHILD_TOOL_READ_MARKER + "\n"
        + "credential=" + FAKE_CREDENTIAL + "\n"
        + "```sh\necho fixture-child-tool-code\n```\n"
    )
    env = {
        "HOME": str(root / "home"),
        "PATH": os.environ["PATH"],
        "TMPDIR": str(root / "tmp"),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TERM": "xterm-256color",
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_RUNTIME_DIR": str(root / "run"),
    }
    return project, env, config_path


def database_text(root):
    paths = [path for path in root.rglob("opencode.db") if path.is_file()]
    if not paths:
        raise AssertionError("Fixture did not create an opencode.db session store")
    chunks = []
    for path in paths:
        with sqlite3.connect(str(path)) as conn:
            tables = [
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            ]
            for table in tables:
                if table.startswith("sqlite_"):
                    continue
                quoted = '"' + table.replace('"', '""') + '"'
                try:
                    rows = conn.execute("SELECT * FROM " + quoted).fetchall()
                except sqlite3.Error:
                    continue
                for row in rows:
                    for cell in row:
                        if isinstance(cell, bytes):
                            chunks.append(cell.decode("utf-8", errors="replace"))
                        elif isinstance(cell, str):
                            chunks.append(cell)
                        elif cell is not None:
                            chunks.append(str(cell))
    return "\n".join(chunks)


def safe_failure_excerpt(text, limit=600):
    """Bound diagnostic text and redact fixture credentials before reporting."""
    cleaned = strip_ansi(text)
    secrets_to_redact = sorted(
        (
            value for value in FIXTURE_CREDENTIALS
            if isinstance(value, str) and value
        ),
        key=len,
        reverse=True,
    )
    for secret in secrets_to_redact:
        cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "[redacted]", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[:max(1, limit - 3)].rstrip() + "..."
    return cleaned


def fixture_session_diagnostics(
    result, events, text_parts, stages_path=None,
):
    """Summarize a failed fixture run with counts, markers and safe text only."""
    event_types = {}
    for event in events:
        kind = event.get("type")
        if isinstance(kind, str):
            event_types[kind] = event_types.get(kind, 0) + 1
    text = "\n".join(
        part.get("text", "")
        for part in text_parts
        if isinstance(part.get("text"), str)
    )
    session_ids = {
        part.get("sessionID")
        for part in text_parts
        if isinstance(part.get("sessionID"), str)
    }
    stages = []
    if stages_path is not None and Path(stages_path).is_file():
        stages = Path(stages_path).read_text().splitlines()
    stderr_lower = result.stderr.lower()
    diagnostics = {
        "returncode": result.returncode,
        "stdout_bytes": len(result.stdout.encode("utf-8", errors="replace")),
        "stderr_bytes": len(result.stderr.encode("utf-8", errors="replace")),
        "stdout_lines": len(result.stdout.splitlines()),
        "json_event_count": len(events),
        "event_types": event_types,
        "text_part_count": len(text_parts),
        "text_session_count": len(session_ids),
        "marker_presence": {
            "parent_prompt": PARENT_PROMPT in text,
            "final_reply": FINAL_REPLY in text,
            "final_code": FINAL_CODE_MARKER in text,
            "child_brief": CHILD_BRIEF in text,
            "child_reply": CHILD_REPLY_MARKER in text,
            "child_code": CHILD_CODE_MARKER in text,
            "tool_read": TOOL_READ_MARKER in text,
            "tool_write": TOOL_WRITE_MARKER in text,
        },
        "stderr_flags": {
            "nonempty": bool(result.stderr.strip()),
            "mentions_error": "error" in stderr_lower,
            "mentions_permission": "permission" in stderr_lower,
            "mentions_credential": any(value in result.stderr for value in FIXTURE_CREDENTIALS),
        },
        "stderr_excerpt": safe_failure_excerpt(result.stderr),
        "provider_stages": stages[-40:],
    }
    rendered = json.dumps(diagnostics, sort_keys=True)
    if any(value in rendered for value in FIXTURE_CREDENTIALS):
        raise AssertionError("Fixture session diagnostics exposed a credential")
    return diagnostics


def create_session(binary, project, env, stages_path=None):
    result = run_command(
        [
            binary, "run", "--standalone", "--format", "json",
            "--title", "Transcript export fixture", PROMPT,
        ],
        env,
        project,
        timeout=90,
    )
    events = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    text_parts = [
        event.get("part", {})
        for event in events
        if event.get("type") == "text" and isinstance(event.get("part"), dict)
    ]
    if result.returncode != 0:
        diagnostics = fixture_session_diagnostics(
            result, events, text_parts, stages_path,
        )
        raise AssertionError(
            "Fixture session failed: " + json.dumps(diagnostics, sort_keys=True)
        )
    final_parts = [
        part for part in text_parts
        if FINAL_REPLY in part.get("text", "") and part.get("sessionID")
    ]
    if not final_parts:
        diagnostics = fixture_session_diagnostics(
            result, events, text_parts, stages_path,
        )
        raise AssertionError(
            "Fixture session did not produce its final marker: "
            + json.dumps(diagnostics, sort_keys=True)
        )
    session_id = final_parts[-1]["sessionID"]
    if not SESSION_ID.fullmatch(session_id):
        raise AssertionError("Fixture session returned an unexpected identifier")
    note = project / "exported-note.txt"
    if not note.is_file() or note.read_text() != TOOL_WRITE_MARKER:
        raise AssertionError("Fixture write tool did not create the expected file")
    return session_id


def collect_help(binary, project, env):
    texts = {}
    codes = {}
    for name, args in (
        ("root", ["--help"]),
        ("session", ["session", "--help"]),
        ("export", ["session", "export", "--help"]),
    ):
        result = run_command([binary, *args], env, project, timeout=30)
        codes[name] = result.returncode
        texts[name] = strip_ansi(result.stdout + "\n" + result.stderr)
    export_text = texts["export"]
    lowered = export_text.lower()
    unavailable = (
        not export_text.strip()
        or "export" not in lowered
        or any(
            phrase in lowered for phrase in (
                "unknown command", "unrecognized command", "command not found",
                "invalid command", "unknown subcommand", "invalid subcommand",
                "no such command",
            )
        )
    )
    if unavailable:
        raise AssertionError(
            "Native command `opencode session export` is unavailable in this binary"
        )
    flags = set(FLAG.findall(export_text))
    format_mentions = sorted(
        word for word in ("json", "markdown", "text")
        if re.search(r"\b" + word + r"\b", export_text, re.IGNORECASE)
    )
    return {
        "returncodes": codes,
        "flags": flags,
        "export_text": export_text,
        "format_mentions": format_mentions,
    }


def find_flag(flags, candidates):
    for candidate in candidates:
        if candidate in flags:
            return candidate
    return None


def find_output_flag(flags):
    return find_flag(flags, OUTPUT_FLAGS)


def find_format_flag(flags):
    explicit = find_flag(flags, FORMAT_FLAGS)
    if explicit:
        return explicit
    for token in sorted(flags):
        if token.startswith("--") and "format" in token:
            return token
    return None


def find_session_flag(flags):
    return find_flag(flags, SESSION_FLAGS)


def export_variants(
    binary, session_id, *, sanitize=False, session_flag=None, format_flag=None,
    output_flag=None, output_path=None, format_value=None,
):
    options = []
    if sanitize:
        options.append("--sanitize")
    if format_value:
        options.extend([format_flag or "--format", format_value])
    if output_flag and output_path is not None:
        options.extend([output_flag, str(output_path)])
    identifiers = [[session_id]]
    if session_flag:
        identifiers.append([session_flag, session_id])
    variants = []
    for identifier in identifiers:
        variants.extend([
            [binary, "session", "export", *identifier, *options, "--standalone"],
            [binary, "session", "export", "--standalone", *identifier, *options],
            [binary, "session", "export", *identifier, *options],
            [binary, "session", "export", *options, *identifier],
        ])
    if options or session_flag:
        variants.append(
            [binary, "--standalone", "session", "export", session_id, *options]
        )
    unique = []
    for variant in variants:
        if variant not in unique:
            unique.append(variant)
    return unique


def invoke_export(
    binary, session_id, project, env, *, sanitize=False, session_flag=None,
    format_flag=None, output_flag=None, output_path=None, format_value=None,
    clear_output=False, timeout=60,
):
    last = None
    attempts = 0
    for command in export_variants(
        binary, session_id, sanitize=sanitize, session_flag=session_flag,
        format_flag=format_flag, output_flag=output_flag,
        output_path=output_path, format_value=format_value,
    ):
        if clear_output and output_path is not None:
            Path(output_path).unlink(missing_ok=True)
        attempts += 1
        result = run_command(command, env, project, timeout=timeout)
        last = result
        if result.returncode == 0:
            return result, attempts
    return last, attempts


def classify_format(text):
    stripped = text.strip()
    if not stripped:
        return "empty"
    try:
        value = json.loads(stripped)
    except ValueError:
        pass
    else:
        if isinstance(value, dict):
            return "json-object"
        if isinstance(value, list):
            return "json-array"
        return "json-scalar"
    lines = [line for line in stripped.splitlines() if line.strip()]
    try:
        for line in lines:
            json.loads(line)
    except ValueError:
        return "text"
    return "jsonl"


def analyze_export(text, parent_session, child_sessions):
    markers = {}
    counts = {}
    for name, marker in MARKERS.items():
        counts[name] = text.count(marker)
        markers[name] = counts[name] > 0
    ids = set(SESSION_ID.findall(text))
    return {
        "bytes": len(text.encode("utf-8", errors="replace")),
        "format": classify_format(text),
        "code_fence": "```" in text,
        "code_fence_count": text.count("```"),
        "markers": markers,
        "marker_counts": counts,
        "distinct_session_ids": len(ids),
        "mentions_parent_session": parent_session in text,
        "mentions_child_session": bool(child_sessions & ids),
    }


def export_record(result, attempts, parent_session, child_sessions):
    record = {
        "returncode": result.returncode,
        "attempts": attempts,
        "stdout_bytes": len(result.stdout.encode("utf-8", errors="replace")),
        "stderr_bytes": len(result.stderr.encode("utf-8", errors="replace")),
    }
    if result.returncode == 0:
        record["analysis"] = analyze_export(result.stdout, parent_session, child_sessions)
    else:
        record["error_kind"] = (
            "usage" if "usage" in result.stderr.lower()
            or "usage" in result.stdout.lower() else "failure"
        )
    return record


def sanitization_scope(raw_text, sanitized_text):
    scope = {}
    for name, marker in MARKERS.items():
        raw_count = raw_text.count(marker)
        sanitized_count = sanitized_text.count(marker)
        scope[name] = {
            "raw_count": raw_count,
            "sanitized_count": sanitized_count,
            "changed": raw_count != sanitized_count,
        }
    return {
        "changed_output": raw_text != sanitized_text,
        "raw_code_fence_count": raw_text.count("```"),
        "sanitized_code_fence_count": sanitized_text.count("```"),
        "code_fence_preserved": (
            raw_text.count("```") == sanitized_text.count("```")
        ),
        "markers": scope,
    }


def strict_failures(report):
    failures = []
    raw = report.get("raw_export", {})
    analysis = raw.get("analysis") or {}
    if raw.get("returncode") != 0:
        failures.append("raw export command failed")
    if not str(analysis.get("format", "")).startswith("json"):
        failures.append("raw export was not JSON")
    markers = analysis.get("markers", {})
    for name in (
        "user_code", "final_code", "tool_read_output", "tool_write",
        "child_brief", "child_tool_read", "child_code", "child_reply",
        "nested_child_tool", "fake_credential",
    ):
        if not markers.get(name):
            failures.append("raw export missing " + name)
    if not analysis.get("code_fence"):
        failures.append("raw export lost code fences")
    if analysis.get("code_fence_count", 0) < EXPECTED_RAW_CODE_FENCE_COUNT:
        failures.append("raw export lost code block occurrences")
    sanitized = report.get("sanitization", {})
    if sanitized.get("returncode") != 0:
        failures.append("sanitized export command failed")
    else:
        sanitized_scope = sanitized.get("scope", {})
        scope = sanitized_scope.get("markers", {})
        if scope.get("fake_credential", {}).get("sanitized_count", 1) != 0:
            failures.append("sanitize did not remove the fixture credential")
        for name in (
            "user_code", "final_code", "tool_read_output", "tool_write",
            "child_brief", "child_tool_read", "child_code", "child_reply",
            "nested_child_tool",
        ):
            if scope.get(name, {}).get("sanitized_count", 0) == 0:
                failures.append("sanitize removed " + name)
        if not sanitized_scope.get("code_fence_preserved"):
            failures.append("sanitize changed code fence coverage")
    overwrite = report.get("overwrite_attempt")
    if not overwrite:
        failures.append("overwrite behavior was not exercised")
    else:
        if overwrite.get("overwritten"):
            failures.append(
                "existing fixture export was overwritten without confirmation"
            )
        if not overwrite.get("mentions_existing_or_confirmation"):
            failures.append(
                "overwrite refusal or confirmation was not observed in the message"
            )
        interactive = overwrite.get("interactive_attempt")
        if not interactive:
            failures.append("interactive overwrite behavior was not exercised")
        else:
            if not interactive.get("unchanged"):
                failures.append(
                    "interactive decline did not preserve the existing fixture export"
                )
            if interactive.get("overwritten"):
                failures.append(
                    "existing fixture export was overwritten after interactive decline"
                )
    local = report.get("local_export") or {}
    if not local.get("overwrite_blocked"):
        failures.append("local export did not block the existing destination")
    if not local.get("overwrite_unchanged"):
        failures.append("local export changed the blocked existing destination")
    store = local.get("store_evidence") or {}
    if not store.get("synthetic_session_store_used"):
        failures.append("synthetic session store evidence was not collected")
    if not store.get("store_child_content"):
        failures.append("synthetic session store export omitted child content")
    if not store.get("store_redacted"):
        failures.append("synthetic session store export was not redacted")
    if not store.get("store_overwrite_blocked"):
        failures.append("synthetic session store overwrite was not blocked")
    if not store.get("store_overwrite_unchanged"):
        failures.append("blocked store overwrite changed the destination")
    if not local.get("protected_path_matches_received"):
        failures.append(
            "local editor export did not deliver the protected path content"
        )
    if not local.get("protected_path_matches_sanitized"):
        failures.append(
            "local editor protected path did not match the sanitized export"
        )
    if not local.get("protected_path_private"):
        failures.append("local editor protected path was not private")
    if not local.get("protected_path_parent_content"):
        failures.append(
            "local editor protected path omitted parent content"
        )
    if not local.get("protected_path_child_content"):
        failures.append(
            "local editor protected path omitted child content"
        )
    if not local.get("protected_path_redacted"):
        failures.append("local editor protected path was not redacted")
    tui = report.get("tui_export") or {}
    if tui.get("captured"):
        if not tui.get("protected_path_matches_received"):
            failures.append(
                "TUI export did not deliver the captured protected path content"
            )
        if not tui.get("protected_path_private"):
            failures.append("TUI export protected path was not private")
        if not tui.get("protected_path_parent_content"):
            failures.append("TUI export protected path omitted parent content")
        if not tui.get("protected_path_child_content"):
            failures.append(
                "TUI export protected path omitted child content"
            )
        if not tui.get("protected_path_redacted"):
            failures.append("TUI export protected path was not redacted")
    return failures


def create_session_store(root, parent_id, child_ids):
    """Build a synthetic SQLite fixture, not a captured OpenCode store."""
    import sqlite3
    from contextlib import closing

    path = Path(root) / "fixture-opencode.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, "
            "title TEXT, time_created INTEGER, time_updated INTEGER)"
        )
        conn.execute(
            "CREATE TABLE session_message (id TEXT PRIMARY KEY, "
            "session_id TEXT, role TEXT, time_created INTEGER, data TEXT)"
        )
        conn.execute(
            "CREATE TABLE session_part (id TEXT PRIMARY KEY, "
            "session_id TEXT, message_id TEXT, type TEXT, data TEXT)"
        )
        conn.executemany(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?)", (
                (parent_id, None, "Native fixture parent", 1, 10),
                (child_ids[0], parent_id, "Native fixture child", 2, 20),
            ),
        )
        conn.executemany(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?)", (
                ("msg_parent", parent_id, "assistant", 3,
                 json.dumps({"role": "assistant"})),
                ("msg_child", child_ids[0], "assistant", 4,
                 json.dumps({"role": "assistant"})),
            ),
        )
        parent_parts = [
            ("prt_prompt", parent_id, "msg_parent", "text", {
                "type": "text", "text": PROMPT,
            }),
            ("prt_read", parent_id, "msg_parent", "tool", {
                "type": "tool", "tool": "read",
                "state": {
                    "status": "completed",
                    "input": {"filePath": "fixture-input.txt"},
                    "output": (
                        TOOL_READ_MARKER + "\ncredential=" + FAKE_CREDENTIAL
                        + "\n```sh\necho fixture-tool-code\n```\n"
                    ),
                },
            }),
            ("prt_write", parent_id, "msg_parent", "tool", {
                "type": "tool", "tool": "write",
                "state": {
                    "status": "completed",
                    "input": {
                        "filePath": "exported-note.txt",
                        "content": TOOL_WRITE_MARKER,
                    },
                    "output": "Wrote " + TOOL_WRITE_MARKER,
                },
            }),
            ("prt_final", parent_id, "msg_parent", "text", {
                "type": "text", "text": FINAL_REPLY,
            }),
            ("prt_child_brief", child_ids[0], "msg_child", "text", {
                "type": "text", "text": CHILD_BRIEF + " child prompt",
            }),
            ("prt_child_read", child_ids[0], "msg_child", "tool", {
                "type": "tool", "tool": "read",
                "state": {
                    "status": "completed",
                    "input": {"filePath": "fixture-child-input.txt"},
                    "output": (
                        CHILD_TOOL_READ_MARKER + "\ncredential="
                        + FAKE_CREDENTIAL
                        + "\n```sh\necho fixture-child-tool-code\n```\n"
                    ),
                },
            }),
            ("prt_child_final", child_ids[0], "msg_child", "text", {
                "type": "text", "text": CHILD_REPLY,
            }),
        ]
        conn.executemany(
            "INSERT INTO session_part VALUES (?, ?, ?, ?, ?)",
            [
                (pid, sid, mid, kind, json.dumps(data))
                for pid, sid, mid, kind, data in parent_parts
            ],
        )
        conn.commit()
    path.chmod(0o600)
    return path


def local_session_store_evidence():
    """Export synthetic fixture content from the disposable store.

    This complements the native probes: native failures stay recorded in the
    report, while this evidence shows the supported protected local export
    against the synthetic session data, including child content, code
    fences/tool output, redaction and overwrite refusal.
    """
    parent_id = "ses_store_parent"
    child_ids = ["ses_store_child"]
    with tempfile.TemporaryDirectory(prefix="opencode-transcript-store-") as tmp:
        root = Path(tmp)
        store = create_session_store(root, parent_id, child_ids)
        destination = root / "store-export.md"
        transcript_export.export_local_transcript(
            store, destination=destination, session_id=parent_id,
        )
        written = destination.read_text(encoding="utf-8")
        analysis = analyze_tui_export(written, parent_id, set(child_ids))
        required = {
            "user_code": USER_CODE_MARKER,
            "final_code": FINAL_CODE_MARKER,
            "tool_read_output": TOOL_READ_MARKER,
            "tool_write": TOOL_WRITE_MARKER,
            "child_brief": CHILD_BRIEF,
            "child_tool_read": CHILD_TOOL_READ_MARKER,
            "child_code": CHILD_CODE_MARKER,
            "child_reply": CHILD_REPLY_MARKER,
        }
        markers_present = {
            name: marker in written for name, marker in required.items()
        }
        sentinel = b"STORE FIXTURE EXPORT SENTINEL\n"
        destination.write_bytes(sentinel)
        destination.chmod(0o600)
        blocked = False
        try:
            transcript_export.export_local_transcript(
                store, destination=destination, session_id=parent_id,
            )
        except transcript_export.OverwriteBlocked:
            blocked = True
        unchanged = destination.read_bytes() == sentinel
        mode_unchanged = destination.stat().st_mode & 0o777 == 0o600
        transcript_export.export_local_transcript(
            store, destination=destination, session_id=parent_id, force=True,
        )
        recovered = FAKE_CREDENTIAL not in destination.read_text(encoding="utf-8")
        evidence = {
            "synthetic_session_store_used": True,
            "store_markers": markers_present,
            "store_code_fence": "```" in written,
            "store_code_fence_count": written.count("```"),
            "store_markdown": analysis["markdown"],
            "store_parent_content": analysis["parent_content"],
            "store_child_content": analysis["child_content"],
            "store_redacted": analysis["redacted"],
            "store_mode": oct(destination.stat().st_mode & 0o777),
            "store_overwrite_blocked": blocked,
            "store_overwrite_unchanged": unchanged,
            "store_overwrite_mode_unchanged": mode_unchanged,
            "store_forced_overwrite_recovered": recovered,
        }
    rendered = json.dumps(evidence, sort_keys=True)
    if FAKE_CREDENTIAL in rendered:
        raise AssertionError("Store evidence exposed the fixture credential")
    return evidence


def local_export_evidence():
    """Exercise the local exporter against the same synthetic fixture content."""
    fixture = {
        "session": {"id": "ses_fixture_parent", "title": "Local export fixture"},
        "messages": [
            {
                "role": "user",
                "parts": [{
                    "type": "text",
                    "text": (
                        "Fixture prompt " + PARENT_PROMPT + "\n\n"
                        "```python\nprint('" + USER_CODE_MARKER + "')\n```\n"
                        "credential=" + FAKE_CREDENTIAL + "\n"
                        "OPENCODE_GATEWAY_KEY=" + FAKE_GATEWAY_CREDENTIAL
                    ),
                }],
            },
            {
                "role": "assistant",
                "parts": [{
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "input": {"filePath": "fixture-input.txt"},
                        "output": (
                            TOOL_READ_MARKER + "\n"
                            "credential=" + FAKE_CREDENTIAL + "\n"
                            "```sh\necho fixture-tool-code\n```\n"
                        ),
                    },
                }, {
                    "type": "tool",
                    "tool": "write",
                    "state": {
                        "status": "completed",
                        "input": {
                            "filePath": "exported-note.txt",
                            "content": TOOL_WRITE_MARKER,
                        },
                        "output": "Wrote " + TOOL_WRITE_MARKER,
                    },
                }],
            },
            {
                "role": "assistant",
                "parts": [{
                    "type": "text",
                    "text": (
                        "Parent reply " + PARENT_PROMPT + "\n\n"
                        "```python\nprint('" + FINAL_CODE_MARKER + "')\n```\n"
                        "Fixture credential: " + FAKE_CREDENTIAL
                    ),
                }],
            },
        ],
        "children": [{
            "session": {
                "id": "ses_fixture_child",
                "parentID": "ses_fixture_parent",
                "title": "Fixture child",
            },
            "messages": [{
                "role": "user",
                "parts": [{
                    "type": "text",
                    "text": CHILD_BRIEF + "\nCriterion: return the fixture marker only.",
                }],
            }, {
                "role": "assistant",
                "parts": [{
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "input": {"filePath": "fixture-child-input.txt"},
                        "output": (
                            CHILD_TOOL_READ_MARKER + "\n"
                            "credential=" + FAKE_CREDENTIAL + "\n"
                            "```sh\necho fixture-child-tool-code\n```\n"
                        ),
                    },
                }, {
                    "type": "text",
                    "text": CHILD_REPLY,
                }],
            }],
            "children": [{
                "session": {
                    "id": "ses_fixture_nested_child",
                    "parentID": "ses_fixture_child",
                    "title": "Nested fixture child",
                },
                "messages": [{
                    "role": "assistant",
                    "parts": [{
                        "type": "tool",
                        "tool": "read",
                        "state": {
                            "status": "completed",
                            "output": (
                                NESTED_CHILD_TOOL_MARKER + "\n"
                                "credential=" + FAKE_CREDENTIAL + "\n"
                                "```sh\necho fixture-nested-tool-code\n```\n"
                            ),
                        },
                    }],
                }],
            }],
        }],
    }
    raw_text = transcript_export.render_markdown(fixture)
    sanitized = transcript_export.render_markdown(fixture, sanitize=True)
    raw_counts = {
        name: raw_text.count(marker) for name, marker in MARKERS.items()
    }
    sanitized_counts = {
        name: sanitized.count(marker) for name, marker in MARKERS.items()
    }
    raw_code_fence_count = raw_text.count("```")
    sanitized_code_fence_count = sanitized.count("```")
    with tempfile.TemporaryDirectory(prefix="opencode-transcript-local-") as tmp:
        root = Path(tmp)
        source = root / "fixture.json"
        source.write_text(json.dumps(fixture), encoding="utf-8")
        # Exercise the managed entry point without a binary, service or user state.
        managed = [sys.executable, "-B", str(HERE / "opencode_stack.py"),
                   "protected-export", str(source)]
        managed_output = root / "managed.md"
        managed_env = {"HOME": str(root), "PATH": ""}
        result = subprocess.run([*managed, str(managed_output)], env=managed_env,
                                capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(managed_output)
        managed_text = managed_output.read_text(encoding="utf-8")
        assert all(marker in managed_text for name, marker in MARKERS.items()
                   if name not in CREDENTIAL_MARKERS)
        assert all(MARKERS[name] not in managed_text for name in CREDENTIAL_MARKERS)
        assert transcript_export.REDACTED in managed_text
        assert managed_output.stat().st_mode & 0o777 == 0o600
        refused = subprocess.run([*managed, str(managed_output)], env=managed_env,
                                 capture_output=True, text=True, check=False)
        assert refused.returncode == 3, refused.stderr
        assert managed_output.read_text(encoding="utf-8") == managed_text
        fresh = root / "export.md"
        transcript_export.export_transcript(
            source, fresh, format="markdown", sanitize=True,
        )
        fresh_text = fresh.read_text(encoding="utf-8")
        copy_text = transcript_export.export_transcript(
            source, format="markdown", sanitize=True,
        )
        copy_analysis = analyze_tui_export(
            copy_text,
            "ses_fixture_parent",
            {"ses_fixture_child", "ses_fixture_nested_child"},
        )
        existing = root / "existing.md"
        sentinel = b"LOCAL FIXTURE EXPORT SENTINEL\n"
        existing.write_bytes(sentinel)
        existing.chmod(0o600)
        blocked = False
        try:
            transcript_export.export_transcript(
                source, existing, format="markdown", sanitize=True,
            )
        except transcript_export.OverwriteBlocked:
            blocked = True
        unchanged = existing.read_bytes() == sentinel
        mode_unchanged = existing.stat().st_mode & 0o777 == 0o600
        transcript_export.export_transcript(
            source, existing, format="markdown", sanitize=True, force=True,
        )
        overwritten = existing.read_bytes() != sentinel
        editor_stub, editor_capture = create_editor_stub(root)
        editor_path_capture = root / "editor-path.txt"
        clipboard_stub, clipboard_capture, shim_dir = create_clipboard_stub(root)
        editor_env = {
            "PATH": str(shim_dir) + os.pathsep + os.environ.get("PATH", ""),
            "EDITOR": str(editor_stub),
            "TRANSCRIPT_EDITOR_CAPTURE": str(editor_capture),
            "TRANSCRIPT_EDITOR_PATH_CAPTURE": str(editor_path_capture),
            "TRANSCRIPT_CLIPBOARD_CAPTURE": str(clipboard_capture),
            "TRANSCRIPT_CLIPBOARD_STUB": str(clipboard_stub),
        }
        # The user-facing editor path receives the child as an explicit bound
        # input rather than relying on whatever the parent transcript embeds.
        parent_only = dict(fixture)
        parent_only.pop("children", None)
        child_only = fixture["children"][0]
        parent_file = root / "parent.json"
        child_file = root / "child.json"
        parent_file.write_text(json.dumps(parent_only), encoding="utf-8")
        child_file.write_text(json.dumps(child_only), encoding="utf-8")
        managed_editor = root / "managed-editor.md"
        editor_result = subprocess.run(
            [sys.executable, "-B", str(HERE / "opencode_stack.py"),
             "protected-export", str(parent_file), str(managed_editor),
             "--editor", "--local-child", str(child_file),
             "--parent-id", "ses_fixture_parent", "--child-id", "ses_fixture_child"],
            env={**managed_env, **editor_env}, capture_output=True, text=True, check=False,
        )
        assert editor_result.returncode == 0, editor_result.stderr
        captured_editor = editor_capture.read_text(encoding="utf-8")
        assert CHILD_CODE_MARKER in captured_editor and CHILD_TOOL_READ_MARKER in captured_editor
        assert FAKE_CREDENTIAL not in captured_editor and transcript_export.REDACTED in captured_editor
        editor_capture.unlink()
        editor_dir = root / "editor"
        editor_dir.mkdir()
        editor_destination = editor_dir / "transcript-export.md"
        editor_sentinel = b"EDITOR FIXTURE EXPORT SENTINEL\n"
        editor_destination.write_bytes(editor_sentinel)
        editor_destination.chmod(0o600)
        editor_overwrite_blocked = False
        try:
            transcript_export.export_to_editor(
                parent_only,
                editor_destination,
                editor=str(editor_stub),
                children=[child_only],
                parent_id="ses_fixture_parent",
                child_id="ses_fixture_child",
                env=editor_env,
            )
        except transcript_export.OverwriteBlocked:
            editor_overwrite_blocked = True
        editor_overwrite_unchanged = (
            editor_destination.read_bytes() == editor_sentinel
        )
        editor_destination.unlink()
        editor_path = transcript_export.export_to_editor(
            parent_only,
            editor_destination,
            editor=str(editor_stub),
            children=[child_only],
            parent_id="ses_fixture_parent",
            child_id="ses_fixture_child",
            env=editor_env,
        )
        editor_text = editor_capture.read_text(encoding="utf-8")
        editor_counts = {
            name: editor_text.count(marker) for name, marker in MARKERS.items()
        }
        editor_details_preserved = all(
            editor_counts[name] > 0
            for name in (
                "user_code", "final_code", "tool_read_output", "tool_write",
                "child_brief", "child_tool_read", "child_code", "child_reply",
                "nested_child_tool",
            )
        )
        editor_path_arg = (
            editor_path_capture.read_text(encoding="utf-8").strip()
            if editor_path_capture.is_file() else None
        )
        protected_path = analyze_protected_path(
            editor_path,
            expected_text=sanitized,
            capture_text=editor_text,
            parent_session="ses_fixture_parent",
            child_sessions={"ses_fixture_child", "ses_fixture_nested_child"},
        )
        protected_path_analysis = protected_path.get("analysis", {})
        evidence = {
            "raw_marker_counts": raw_counts,
            "sanitized_marker_counts": sanitized_counts,
            "raw_code_fence": "```" in raw_text,
            "sanitized_code_fence": "```" in sanitized,
            "raw_code_fence_count": raw_code_fence_count,
            "sanitized_code_fence_count": sanitized_code_fence_count,
            "code_block_credential_redacted": (
                "# credential=" + transcript_export.REDACTED in sanitized
            ),
            "raw_credential_removed": raw_counts["fake_credential"] == 6
            and raw_counts["fake_gateway_credential"] == 1
            and all(sanitized_counts[name] == 0 for name in CREDENTIAL_MARKERS),
            "details_preserved": all(
                sanitized_counts[name] > 0
                for name in (
                    "user_code", "final_code", "tool_read_output", "tool_write",
                    "child_brief", "child_tool_read", "child_code", "child_reply",
                    "nested_child_tool",
                )
            ),
            "mode": oct(fresh.stat().st_mode & 0o777),
            "written_matches_rendered": fresh_text == sanitized,
            "transcript_copy_matches_sanitized": copy_text == sanitized,
            "transcript_copy_markdown": copy_analysis["markdown"],
            "transcript_copy_parent_content": copy_analysis["parent_content"],
            "transcript_copy_child_content": copy_analysis["child_content"],
            "transcript_copy_redacted": copy_analysis["redacted"],
            "overwrite_blocked": blocked,
            "overwrite_unchanged": unchanged,
            "overwrite_mode_unchanged": mode_unchanged,
            "forced_overwrite_completed": overwritten,
            "editor_export_mode": oct(Path(editor_path).stat().st_mode & 0o777),
            "editor_details_preserved": editor_details_preserved,
            "editor_credential_removed": (
                all(editor_counts[name] == 0 for name in CREDENTIAL_MARKERS)
                and transcript_export.REDACTED in editor_text
            ),
            "editor_capture_present": editor_capture.is_file(),
            "editor_clipboard_untouched": not clipboard_capture.is_file(),
            "editor_path_matches_returned": editor_path_arg == editor_path,
            "editor_overwrite_blocked": editor_overwrite_blocked,
            "editor_overwrite_unchanged": editor_overwrite_unchanged,
            "store_evidence": local_session_store_evidence(),
            "protected_path": protected_path,
            "protected_path_private": protected_path.get("private") is True,
            "protected_path_child_content": protected_path.get("child_content", False),
            "protected_path_parent_content": protected_path.get("parent_content", False),
            "protected_path_redacted": protected_path.get("redacted", False),
            "protected_path_matches_received": (
                protected_path.get("matches_editor_capture") is True
            ),
            "protected_path_matches_sanitized": (
                protected_path.get("matches_expected") is True
            ),
            "protected_path_child_markers": {
                name: protected_path_analysis.get("markers", {}).get(name, False)
                for name in (
                    "child_brief", "child_tool_read", "child_code", "child_reply",
                    "nested_child_tool",
                )
            },
        }
    evidence_line = json.dumps(evidence, sort_keys=True)
    if any(value in evidence_line for value in FIXTURE_CREDENTIALS):
        raise AssertionError("Local transcript export evidence exposed fixture credential")
    if not (
        evidence["raw_credential_removed"]
        and evidence["details_preserved"]
        and evidence["raw_code_fence"]
        and evidence["sanitized_code_fence"]
        and evidence["raw_code_fence_count"] == evidence["sanitized_code_fence_count"]
        and evidence["code_block_credential_redacted"]
        and evidence["mode"] == "0o600"
        and evidence["written_matches_rendered"]
        and evidence["transcript_copy_matches_sanitized"]
        and evidence["transcript_copy_markdown"]
        and evidence["transcript_copy_parent_content"]
        and evidence["transcript_copy_child_content"]
        and evidence["transcript_copy_redacted"]
        and evidence["overwrite_blocked"]
        and evidence["overwrite_unchanged"]
        and evidence["overwrite_mode_unchanged"]
        and evidence["forced_overwrite_completed"]
        and evidence["editor_export_mode"] == "0o600"
        and evidence["editor_details_preserved"]
        and evidence["editor_credential_removed"]
        and evidence["editor_capture_present"]
        and evidence["editor_clipboard_untouched"]
        and evidence["editor_path_matches_returned"]
        and evidence["editor_overwrite_blocked"]
        and evidence["editor_overwrite_unchanged"]
        and evidence["protected_path"]["private"]
        and evidence["protected_path"]["matches_expected"]
        and evidence["protected_path"]["matches_editor_capture"]
        and evidence["protected_path_child_content"]
        and evidence["protected_path_parent_content"]
        and evidence["protected_path_redacted"]
        and all(evidence["protected_path_child_markers"].values())
    ):
        raise AssertionError("Local transcript export fixture failed: " + evidence_line)
    return evidence


def collect_evidence(binary, strict):
    with tempfile.TemporaryDirectory(prefix="opencode-transcript-export-") as tmp:
        root = Path(tmp)
        with gateway_session(provider=TranscriptProvider) as gateway:
            project, env, _ = prepare_fixture(gateway, root)
            version_result = run_command([binary, "--version"], env, project, timeout=30)
            version_text = strip_ansi(
                (version_result.stdout + version_result.stderr).strip()
            )
            if version_result.returncode != 0 or not version_matches_target(version_text):
                raise AssertionError(
                    "This capability check targets installed OpenCode "
                    + ", ".join(SUPPORTED_VERSIONS) + "; observed: "
                    + (version_text or "no version output")
                )
            help_info = collect_help(binary, project, env)
            stages_path = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "transcript-stages.jsonl"
            session_id = create_session(binary, project, env, stages_path)

            stages = stages_path.read_text().splitlines() if stages_path.exists() else []
            required_stages = {
                "parent-read", "parent-write", "parent-subagent", "child", "parent-final",
            }
            missing_stages = sorted(required_stages - set(stages))
            if missing_stages or "rejected" in stages:
                raise AssertionError(
                    "Fixture provider stages incomplete: missing={} rejected={}".format(
                        missing_stages, "rejected" in stages
                    )
                )
            if (
                "child-read" not in stages
                and "child-no-read-tool" not in stages
            ):
                raise AssertionError(
                    "Fixture child neither attempted a read tool nor recorded its absence"
                )

            fixture_db_text = database_text(root)
            db_markers = {
                name: marker in fixture_db_text
                for name, marker in MARKERS.items()
            }
            required_db_markers = (
                "user_code", "final_code", "tool_read_output",
                "child_brief", "child_code", "child_reply", "fake_credential",
                "fake_gateway_credential",
            )
            missing_db = [
                name for name in required_db_markers if not db_markers.get(name)
            ]
            if missing_db:
                raise AssertionError(
                    "Fixture session store missing markers: " + ", ".join(missing_db)
                )
            db_session_ids = set(SESSION_ID.findall(fixture_db_text))
            child_sessions = db_session_ids - {session_id}
            if not child_sessions:
                raise AssertionError(
                    "Fixture did not store a distinct native child session"
                )

            flags = help_info["flags"]
            output_flag = find_output_flag(flags)
            format_flag = find_format_flag(flags)
            session_flag = find_session_flag(flags)
            format_mentions = help_info["format_mentions"]
            format_value = None
            before_export_stages = (
                len(stages_path.read_text().splitlines())
                if stages_path.exists() else 0
            )

            raw_result, raw_attempts = invoke_export(
                binary, session_id, project, env, session_flag=session_flag,
            )
            raw_text = raw_result.stdout
            raw_format = (
                classify_format(raw_text)
                if raw_result.returncode == 0 else "failure"
            )
            if (
                raw_result.returncode == 0
                and not raw_format.startswith("json")
                and format_flag
                and "json" in format_mentions
            ):
                retry, retry_attempts = invoke_export(
                    binary, session_id, project, env,
                    session_flag=session_flag, format_flag=format_flag,
                    format_value="json",
                )
                if retry.returncode == 0:
                    raw_result = retry
                    raw_attempts += retry_attempts
                    raw_text = retry.stdout
                    raw_format = classify_format(raw_text)
                    format_value = "json"

            local_evidence = local_export_evidence()
            # Feed the actual native JSON exports through the managed command.
            native_managed = {"attempted": False}
            if raw_result.returncode == 0 and raw_format.startswith("json"):
                parent_file = root / "native-parent.json"
                parent_file.write_text(raw_text, encoding="utf-8")
                child_id = sorted(child_sessions)[0]
                child_result, _ = invoke_export(
                    binary, child_id, project, env, session_flag=session_flag,
                )
                child_file = root / "native-child.json"
                child_file.write_text(child_result.stdout, encoding="utf-8")
                output = root / "managed-native.md"
                command = [sys.executable, "-B", str(HERE / "opencode_stack.py"),
                           "protected-export", str(parent_file), str(output),
                           "--local-child", str(child_file),
                           "--parent-id", session_id, "--child-id", child_id]
                managed_result = subprocess.run(command, env=env, capture_output=True,
                                                text=True, timeout=30, check=False)
                native_managed = {"attempted": True, "child_export_returncode": child_result.returncode,
                                  "returncode": managed_result.returncode}
                if managed_result.returncode == 0:
                    text = output.read_text(encoding="utf-8")
                    native_managed.update({
                        "child_reply": CHILD_REPLY_MARKER in text,
                        "child_code": CHILD_CODE_MARKER in text,
                        "child_tool_read": CHILD_TOOL_READ_MARKER in text,
                        "redacted": FAKE_CREDENTIAL not in text,
                        "private": output.stat().st_mode & 0o777 == 0o600,
                    })
                    retry = subprocess.run(command, env=env, capture_output=True,
                                           text=True, timeout=30, check=False)
                    native_managed["overwrite_blocked"] = retry.returncode == 3
                    native_managed["overwrite_unchanged"] = output.read_text(encoding="utf-8") == text
                else:
                    native_managed["error"] = managed_result.stderr.strip()
            assert native_managed.get("returncode") == 0, native_managed
            for key in ("child_reply", "child_code", "child_tool_read", "redacted",
                        "private", "overwrite_blocked", "overwrite_unchanged"):
                assert native_managed.get(key) is True, native_managed
            report = {
                "target_version": canonical_version(version_text),
                "observed_version": version_text,
                "native_command": "opencode session export",
                "local_export": local_evidence,
                "native_managed_export": native_managed,
                "help": {
                    "session_export_available": True,
                    "returncodes": help_info["returncodes"],
                    "flags": sorted(flags),
                    "sanitize_flag": "--sanitize" in flags,
                    "output_flag": output_flag,
                    "session_flag": session_flag,
                    "format_flag": format_flag,
                    "format_mentions": format_mentions,
                },
                "fixture": {
                    "isolated_home_xdg": True,
                    "loopback_only": True,
                    "provider_stages": stages,
                    "db_markers": db_markers,
                    "child_sessions_discovered": len(child_sessions),
                },
                "raw_export": export_record(
                    raw_result, raw_attempts, session_id, child_sessions,
                ),
            }

            if raw_result.returncode != 0:
                report["open_verification"] = [
                    "raw session export did not complete",
                    "sanitize scope, child coverage and overwrite behavior unverified",
                ]
                evidence_line = (
                    "TRANSCRIPT_EXPORT_EVIDENCE "
                    + json.dumps(report, sort_keys=True)
                )
                if any(value in evidence_line for value in FIXTURE_CREDENTIALS):
                    raise AssertionError("Evidence output exposed a fixture credential")
                print(evidence_line, flush=True)
                raise AssertionError(
                    "Native session export failed; evidence recorded (exit={})".format(
                        raw_result.returncode
                    )
                )

            local_result = run_command(
                [sys.executable, "-B", transcript_export.__file__, "-", "--format", "json"],
                env, project, input_text=raw_text,
            )
            if local_result.returncode != 0:
                raise AssertionError("Local sanitizer failed for native session export")
            local_scope = sanitization_scope(raw_text, local_result.stdout)
            if not local_scope["markers"]["fake_gateway_credential"]["raw_count"]:
                raise AssertionError("Native export did not include the gateway credential fixture")
            if not local_scope["code_fence_preserved"] or any(
                marker["changed"] for name, marker in local_scope["markers"].items()
                if name not in CREDENTIAL_MARKERS
            ):
                raise AssertionError("Local sanitizer changed native transcript content")
            if any(value in local_result.stdout + local_result.stderr
                   for value in FIXTURE_CREDENTIALS):
                raise AssertionError("Local sanitizer exposed a fixture credential")
            report["locally_sanitized_native_export"] = local_scope

            sanitized_result, sanitized_attempts = invoke_export(
                binary, session_id, project, env, sanitize=True,
                session_flag=session_flag, format_flag=format_flag,
                format_value=format_value,
            )
            report["sanitization"] = export_record(
                sanitized_result, sanitized_attempts, session_id, child_sessions,
            )
            report["sanitization"]["advertised"] = "--sanitize" in flags
            if sanitized_result.returncode == 0:
                scope = sanitization_scope(raw_text, sanitized_result.stdout)
                report["sanitization"]["scope"] = scope
                report["sanitization"]["changed_output"] = scope["changed_output"]
                if "analysis" in report["sanitization"]:
                    report["sanitization"]["analysis"].pop("marker_counts", None)

            if output_flag:
                export_dir = root / "exports"
                export_dir.mkdir()
                fresh = export_dir / "fresh-export.json"
                output_result, output_attempts = invoke_export(
                    binary, session_id, project, env, session_flag=session_flag,
                    format_flag=format_flag, output_flag=output_flag,
                    output_path=fresh, format_value=format_value,
                    clear_output=True,
                )
                created = fresh.is_file()
                output_evidence = {
                    "flag": output_flag,
                    "returncode": output_result.returncode,
                    "attempts": output_attempts,
                    "file_created": created,
                }
                if created:
                    output_evidence["mode"] = oct(
                        fresh.stat().st_mode & 0o777
                    )
                    output_text = fresh.read_text()
                    output_evidence["analysis"] = analyze_export(
                        output_text, session_id, child_sessions,
                    )
                    existing = export_dir / "existing-export.json"
                    sentinel = b"LOCAL FIXTURE EXPORT SENTINEL\n"
                    existing.write_bytes(sentinel)
                    existing.chmod(0o600)
                    overwrite_result, overwrite_attempts = invoke_export(
                        binary, session_id, project, env,
                        session_flag=session_flag, format_flag=format_flag,
                        output_flag=output_flag, output_path=existing,
                        format_value=format_value,
                    )
                    after = existing.read_bytes()
                    mode_after = oct(existing.stat().st_mode & 0o777)
                    message = (
                        overwrite_result.stdout + "\n" + overwrite_result.stderr
                    ).lower()
                    overwritten = after != sentinel

                    # Reset the fixture sentinel, then exercise a decline on a
                    # real pseudo-terminal with the same successful command.
                    existing.write_bytes(sentinel)
                    existing.chmod(0o600)
                    interactive_command = [
                        str(existing) if str(part) == str(fresh) else str(part)
                        for part in output_result.args
                    ]
                    interactive = run_interactive_command(
                        interactive_command, env, project,
                    )
                    interactive_after = existing.read_bytes()
                    interactive_message = interactive["output"].lower()
                    interactive_overwritten = interactive_after != sentinel
                    output_evidence["overwrite_attempt"] = {
                        "returncode": overwrite_result.returncode,
                        "attempts": overwrite_attempts,
                        "overwritten": overwritten,
                        "unchanged": not overwritten,
                        "mode_after": mode_after,
                        "mentions_existing_or_confirmation": any(
                            term in message for term in CONFIRMATION_TERMS
                        ),
                        "interactive_attempt": {
                            "returncode": interactive["returncode"],
                            "responded": interactive["responded"],
                            "timed_out": interactive["timed_out"],
                            "overwritten": interactive_overwritten,
                            "unchanged": not interactive_overwritten,
                            "mode_after": oct(
                                existing.stat().st_mode & 0o777
                            ),
                            "mentions_existing_or_confirmation": any(
                                term in interactive_message
                                for term in CONFIRMATION_TERMS
                            ),
                        },
                    }
                    report["overwrite_attempt"] = output_evidence["overwrite_attempt"]
                report["output_file_export"] = output_evidence
            else:
                report["output_file_export"] = {
                    "unverified": "no output destination flag advertised in help",
                }

            if format_flag and "markdown" in format_mentions:
                markdown_result, markdown_attempts = invoke_export(
                    binary, session_id, project, env,
                    session_flag=session_flag, format_flag=format_flag,
                    format_value="markdown",
                )
                markdown_record = {
                    "returncode": markdown_result.returncode,
                    "attempts": markdown_attempts,
                }
                if markdown_result.returncode == 0:
                    markdown_record["analysis"] = analyze_export(
                        markdown_result.stdout, session_id, child_sessions,
                    )
                report["markdown_export"] = markdown_record
            else:
                report["markdown_export"] = {
                    "unverified": "CLI help did not advertise a markdown format",
                }

            after_export_stages = (
                len(stages_path.read_text().splitlines()) if stages_path.exists() else 0
            )
            report["provider_requests_during_export"] = (
                after_export_stages - before_export_stages
            )
            report["tui_export"] = tui_export_evidence(
                binary, project, env, session_id, child_sessions,
            )
            report["skipped_surfaces"] = {
                "tui_transcript_copy": "skipped: requires desktop clipboard; never accessed",
                "interactive_overwrite_confirmation": "skipped: operator terminal required",
                "effective_profile_behavior": "skipped: isolated disposable profile only",
            }
            report["strict"] = strict
            report["open_verification"] = [
                "TUI transcript copy skipped to avoid accessing the real clipboard",
                "confirming an interactive overwrite and effective-profile behavior remain manual",
                "rendered text completeness beyond the captured editor export was not measured",
            ]
            evidence_line = (
                "TRANSCRIPT_EXPORT_EVIDENCE " + json.dumps(report, sort_keys=True)
            )
            if any(value in evidence_line for value in FIXTURE_CREDENTIALS):
                raise AssertionError("Evidence output exposed a fixture credential")
            print(evidence_line, flush=True)
            if strict:
                failures = strict_failures(report)
                if failures:
                    raise AssertionError(
                        "Strict transcript export expectations not met: "
                        + "; ".join(failures)
                    )
            return report


def run_tui_editor_export(
    binary, args, env, cwd, capture_path, *, key_sequence=b"/export",
    capture_timeout=8.0, exit_delay=0.5,
):
    """Drive the TUI on a PTY with the isolated editor capture stub.

    No clipboard command is used; only the editor capture file is inspected.
    """
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(
            slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0),
        )
    except OSError:
        pass
    process = subprocess.Popen(
        [str(part) for part in [binary, *args]],
        cwd=cwd,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave)
    output = bytearray()
    sent_keys = False
    saved = False
    existing = set(Path(cwd).glob("session-*.md"))
    started = time.monotonic()
    deadline = started + capture_timeout
    try:
        while time.monotonic() < deadline:
            ready = select.select([master], [], [], 0.2)[0]
            if ready:
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    chunk = b""
                if not chunk:
                    break
                output.extend(chunk)
            if not sent_keys and time.monotonic() - started >= 3.0:
                try:
                    os.write(master, key_sequence)
                    time.sleep(0.35)
                    os.write(master, b"\r")
                except OSError:
                    pass
                sent_keys = True
            if sent_keys and not saved:
                visible = strip_ansi(output.decode("utf-8", errors="replace")).lower()
                if "save to file" in visible and "export session" in visible:
                    os.write(master, b"\r")
                    saved = True
            if capture_path.is_file():
                time.sleep(exit_delay)
                break
            if process.poll() is not None and not ready:
                break
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
    finally:
        try:
            os.close(master)
        except OSError:
            pass
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
    captured = (
        capture_path.read_text(encoding="utf-8", errors="replace")
        if capture_path.is_file() else None
    )
    files = set(Path(cwd).glob("session-*.md")) - existing
    source = "editor" if captured is not None else None
    created_file_path = None
    if saved and captured is None and len(files) == 1:
        path = files.pop()
        created_file_path = str(path)
        if path.is_file() and not path.is_symlink() and path.stat().st_size < 2097152:
            captured = path.read_text(encoding="utf-8")
            source = "save-to-file"
    screen = strip_ansi(output.decode("utf-8", errors="replace"))
    return {
        "returncode": process.returncode,
        "sent_keys": sent_keys,
        "captured": captured,
        "source": source,
        "created_file_path": created_file_path,
        "screen_mentions_editor": any(
            term in screen.lower()
            for term in ("editor", "export", "copy", "transcript")
        ),
    }


def tui_export_evidence(binary, project, env, parent_session, child_sessions):
    """Capture TUI editor and clipboard exports via isolated stubs."""
    tui_root = Path(env["TMPDIR"]).parent / "tui-export"
    tui_root.mkdir(parents=True, exist_ok=True)
    stub, capture = create_editor_stub(tui_root)
    editor_path_capture = tui_root / "editor-path.txt"
    clipboard_stub, clipboard_capture, shim_dir = create_clipboard_stub(tui_root)
    tui_env = dict(env)
    tui_env["EDITOR"] = str(stub)
    tui_env["TRANSCRIPT_EDITOR_CAPTURE"] = str(capture)
    tui_env["TRANSCRIPT_EDITOR_PATH_CAPTURE"] = str(editor_path_capture)
    tui_env["TRANSCRIPT_CLIPBOARD_CAPTURE"] = str(clipboard_capture)
    tui_env["TRANSCRIPT_CLIPBOARD_STUB"] = str(clipboard_stub)
    tui_env["PATH"] = str(shim_dir) + os.pathsep + env.get("PATH", "")
    tui_env["OPENCODE_DISABLE_CLIPBOARD"] = "true"
    try:
        attempt = run_tui_editor_export(
            binary, ["--standalone", "--session", parent_session], tui_env, project, capture,
        )
    except Exception as error:  # pragma: no cover - environment dependent
        return {
            "unverified": "TUI editor export failed to launch: "
            + safe_failure_excerpt(str(error)),
            "clipboard_accessed": False,
        }
    evidence = {
        "clipboard_accessed": False,
        "clipboard_stub": clipboard_stub.name,
        "editor_stub": stub.name,
        "source": attempt["source"],
        "capture_present": attempt["captured"] is not None,
        "clipboard_capture_present": clipboard_capture.is_file(),
        "sent_keys": attempt["sent_keys"],
        "returncode": attempt["returncode"],
        "screen_mentions_export_control": attempt["screen_mentions_editor"],
    }
    editor_path_arg = (
        editor_path_capture.read_text(encoding="utf-8").strip()
        if editor_path_capture.is_file() else None
    )
    if editor_path_arg is None and attempt.get("created_file_path"):
        editor_path_arg = attempt["created_file_path"]
    for name, text in (
        ("editor", attempt["captured"]),
        (
            "clipboard",
            clipboard_capture.read_text(encoding="utf-8", errors="replace")
            if clipboard_capture.is_file() else None,
        ),
    ):
        if text is None:
            continue
        analysis = analyze_tui_export(text, parent_session, child_sessions)
        evidence[name + "_analysis"] = analysis
        evidence[name + "_markdown_and_child_content"] = (
            analysis["markdown"]
            and analysis["code_fence"]
            and analysis["child_content"]
            and analysis["parent_content"]
        )
        evidence[name + "_redacted"] = analysis["redacted"]
    if attempt["captured"] is not None:
        analysis = evidence["editor_analysis"]
        evidence["analysis"] = analysis
        evidence["markdown_and_child_content"] = (
            evidence["editor_markdown_and_child_content"]
        )
        protected = analyze_protected_path(
            editor_path_arg,
            capture_text=attempt["captured"],
            parent_session=parent_session,
            child_sessions=child_sessions,
        ) if editor_path_arg else {"observed": False}
        evidence["protected_path"] = protected
        evidence["protected_path_matches_received"] = (
            protected.get("matches_editor_capture") is True
        )
        evidence["protected_path_private"] = protected.get("private") is True
        evidence["protected_path_child_content"] = protected.get(
            "child_content", False,
        )
        evidence["protected_path_parent_content"] = protected.get(
            "parent_content", False,
        )
        evidence["protected_path_redacted"] = protected.get("redacted", False)
    elif evidence["clipboard_capture_present"]:
        evidence["source"] = "clipboard-stub"
        evidence["captured"] = True
        analysis = evidence["clipboard_analysis"]
        evidence["analysis"] = analysis
        evidence["markdown_and_child_content"] = (
            evidence["clipboard_markdown_and_child_content"]
        )
    else:
        evidence["captured"] = False
        evidence["unverified"] = (
            "No new transcript file, editor capture or clipboard capture was observed"
        )
    rendered = json.dumps(evidence, sort_keys=True)
    if any(value in rendered for value in FIXTURE_CREDENTIALS):
        raise AssertionError("TUI transcript export evidence exposed credential")
    return evidence


class VersionMatcherTests(unittest.TestCase):
    def test_accepts_installed_opencode_v_prefix_and_exact_version(self):
        for text in (
            "opencode v2.6.7", "opencode 2.6.7", "v2.6.7\n",
            "opencode v2.7.0", "opencode 2.7.0", "v2.7.0\n",
        ):
            with self.subTest(text=text):
                self.assertTrue(version_matches_target(strip_ansi(text)))

    def test_rejects_other_or_inexact_versions(self):
        for text in (
            "opencode v2.6.70", "opencode v2.6.7-beta", "opencode v2.6.7.1",
            "opencode 12.6.7", "opencode xv2.6.7", "opencode v2.6.8",
            "opencode 2.6", "opencode v2.7.00", "opencode v2.7.0-beta",
            "opencode 12.7.0", "opencode v2.7.1", "no version output",
        ):
            with self.subTest(text=text):
                self.assertFalse(version_matches_target(text))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        default=os.environ.get("OPENCODE_TEST_BINARY", str(DEFAULT_BINARY)),
        help="Absolute path to an installed supported OpenCode binary",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Enforce acceptance expectations after collecting evidence",
    )
    parser.add_argument(
        "--unit",
        action="store_true",
        help="Run the version matcher regression only",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run only the isolated local exporter fixture (no OpenCode session)",
    )
    args = parser.parse_args()
    if args.unit:
        suite = unittest.TestSuite()
        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(
            VersionMatcherTests
        ))
        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(
            TuiExportRegressionTests
        ))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        raise SystemExit(not result.wasSuccessful())
    if args.local:
        evidence = local_export_evidence()
        print(
            "TRANSCRIPT_EXPORT_LOCAL_EVIDENCE "
            + json.dumps(evidence, sort_keys=True),
            flush=True,
        )
        print(
            "Local transcript export fixture passed: redacted="
            f"{evidence['raw_credential_removed']} "
            f"details={evidence['details_preserved']} "
            f"overwrite_blocked={evidence['overwrite_blocked']}",
            flush=True,
        )
        return
    binary = Path(args.binary).expanduser()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error("Supply an executable supported OpenCode binary with --binary")
    binary = binary.resolve()
    report = collect_evidence(binary, args.strict)
    raw = report["raw_export"].get("analysis", {})
    print(
        f"Collected native OpenCode {report['target_version']} session export evidence: "
        f"format={raw.get('format')} code_fence={raw.get('code_fence')} "
        f"sanitize_rc={report.get('sanitization', {}).get('returncode')} "
        f"overwrite={report.get('overwrite_attempt')}",
        flush=True,
    )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
