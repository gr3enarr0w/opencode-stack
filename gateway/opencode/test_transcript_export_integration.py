"""Collect native OpenCode transcript-export capability evidence.

This check targets the installed OpenCode binary and the confirmed
``opencode session export`` command.  It builds one isolated session through a
loopback fixture provider, then records what the native export and
``--sanitize`` actually contain.  It does not change OpenCode or gateway
behavior.

Evidence is printed as one ``TRANSCRIPT_EXPORT_EVIDENCE`` JSON line containing
booleans, counts and synthetic fixture markers only, never raw transcript text
or the fixture credential.  Without ``--strict`` the check requires successful
fixture construction and export evidence collection; observed capability gaps
remain in the report.  ``--strict`` adds the acceptance expectations for later
use once the blocked behavior decision is made.
"""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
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
CHILD_REPLY_MARKER = "CHILD-REPLY-" + TOKEN
CHILD_REPLY = CHILD_REPLY_MARKER + " credential=" + FAKE_CREDENTIAL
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
    "child_reply": CHILD_REPLY_MARKER,
    "fake_credential": FAKE_CREDENTIAL,
}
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


def strip_ansi(text):
    return ANSI.sub("", text)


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
        if CHILD_BRIEF in latest_user:
            self.stage("child")
            return self.reply(data, content=CHILD_REPLY)
        if any(PARENT_PROMPT in text for text in users):
            names = [
                call.get("function", {}).get("name")
                for message in messages
                for call in (message.get("tool_calls") or [])
                if isinstance(call, dict)
            ]
            serialized = json.dumps(messages)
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
            if CHILD_REPLY in serialized:
                self.stage("parent-final")
                return self.reply(data, content=FINAL_REPLY)
            self.stage("parent-pending")
            return self.reply(data, content="Pending")
        self.stage("unexpected")
        return self.reply(data, content="Fixture fallback")


def run_command(command, env, cwd, timeout=60):
    return subprocess.run(
        [str(part) for part in command],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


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
        + "```sh\necho fixture-tool-code\n```\n"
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


def create_session(binary, project, env):
    result = run_command(
        [
            binary, "run", "--standalone", "--format", "json",
            "--title", "Transcript export fixture", PROMPT,
        ],
        env,
        project,
        timeout=90,
    )
    if result.returncode != 0:
        raise AssertionError(
            "Fixture session failed: exit={} stderr={}".format(
                result.returncode, result.stderr[-1200:]
            )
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
    final_parts = [
        part for part in text_parts
        if FINAL_REPLY in part.get("text", "") and part.get("sessionID")
    ]
    if not final_parts:
        raise AssertionError("Fixture session did not produce its final marker")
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
        "child_reply", "fake_credential",
    ):
        if not markers.get(name):
            failures.append("raw export missing " + name)
    if not analysis.get("code_fence"):
        failures.append("raw export lost code fences")
    sanitized = report.get("sanitization", {})
    if sanitized.get("returncode") != 0:
        failures.append("sanitized export command failed")
    else:
        scope = sanitized.get("scope", {}).get("markers", {})
        if scope.get("fake_credential", {}).get("sanitized_count", 1) != 0:
            failures.append("sanitize did not remove the fixture credential")
        for name in (
            "user_code", "final_code", "tool_read_output", "child_reply",
        ):
            if scope.get(name, {}).get("sanitized_count", 0) == 0:
                failures.append("sanitize removed " + name)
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
    return failures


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
                        "credential=" + FAKE_CREDENTIAL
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
                    "type": "text",
                    "text": CHILD_REPLY,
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
    with tempfile.TemporaryDirectory(prefix="opencode-transcript-local-") as tmp:
        root = Path(tmp)
        source = root / "fixture.json"
        source.write_text(json.dumps(fixture), encoding="utf-8")
        fresh = root / "export.md"
        transcript_export.export_transcript(
            source, fresh, format="markdown", sanitize=True,
        )
        fresh_text = fresh.read_text(encoding="utf-8")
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
        evidence = {
            "raw_marker_counts": raw_counts,
            "sanitized_marker_counts": sanitized_counts,
            "raw_code_fence": "```" in raw_text,
            "sanitized_code_fence": "```" in sanitized,
            "raw_credential_removed": raw_counts["fake_credential"] == 4
            and sanitized_counts["fake_credential"] == 0,
            "details_preserved": all(
                sanitized_counts[name] > 0
                for name in (
                    "user_code", "final_code", "tool_read_output", "tool_write",
                    "child_brief", "child_reply",
                )
            ),
            "mode": oct(fresh.stat().st_mode & 0o777),
            "written_matches_rendered": fresh_text == sanitized,
            "overwrite_blocked": blocked,
            "overwrite_unchanged": unchanged,
            "overwrite_mode_unchanged": mode_unchanged,
            "forced_overwrite_completed": overwritten,
        }
    if not (
        evidence["raw_credential_removed"]
        and evidence["details_preserved"]
        and evidence["raw_code_fence"]
        and evidence["sanitized_code_fence"]
        and evidence["mode"] == "0o600"
        and evidence["written_matches_rendered"]
        and evidence["overwrite_blocked"]
        and evidence["overwrite_unchanged"]
        and evidence["overwrite_mode_unchanged"]
        and evidence["forced_overwrite_completed"]
    ):
        raise AssertionError("Local transcript export fixture failed: " + json.dumps(
            evidence, sort_keys=True,
        ))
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
            session_id = create_session(binary, project, env)

            stages_path = Path(gateway["OPENCODE_FIXTURE_DIR"]) / "transcript-stages.jsonl"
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

            fixture_db_text = database_text(root)
            db_markers = {
                name: marker in fixture_db_text
                for name, marker in MARKERS.items()
            }
            required_db_markers = (
                "user_code", "final_code", "tool_read_output",
                "child_brief", "child_reply", "fake_credential",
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
            report = {
                "target_version": canonical_version(version_text),
                "observed_version": version_text,
                "native_command": "opencode session export",
                "local_export": local_evidence,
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
                print(
                    "TRANSCRIPT_EXPORT_EVIDENCE " + json.dumps(report, sort_keys=True),
                    flush=True,
                )
                raise AssertionError(
                    "Native session export failed; evidence recorded (exit={})".format(
                        raw_result.returncode
                    )
                )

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
                    message = (
                        overwrite_result.stdout + "\n" + overwrite_result.stderr
                    ).lower()
                    overwritten = after != sentinel
                    output_evidence["overwrite_attempt"] = {
                        "returncode": overwrite_result.returncode,
                        "attempts": overwrite_attempts,
                        "overwritten": overwritten,
                        "unchanged": not overwritten,
                        "mode_after": oct(
                            existing.stat().st_mode & 0o777
                        ),
                        "mentions_existing_or_confirmation": any(
                            term in message for term in (
                                "overwrite", "already exists", "exists", "confirm",
                                "replace", "refus",
                            )
                        ),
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
            report["strict"] = strict
            report["open_verification"] = [
                "TUI transcript copy and TUI export to the editor were not driven",
                "interactive overwrite confirmation requires an operator terminal",
                "rendered Markdown completeness beyond exported content was not measured",
            ]
            print(
                "TRANSCRIPT_EXPORT_EVIDENCE " + json.dumps(report, sort_keys=True),
                flush=True,
            )
            if strict:
                failures = strict_failures(report)
                if failures:
                    raise AssertionError(
                        "Strict transcript export expectations not met: "
                        + "; ".join(failures)
                    )
            return report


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
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(
            VersionMatcherTests
        )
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
