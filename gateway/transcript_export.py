#!/usr/bin/env python3
"""Export a native OpenCode transcript locally with predictable handling.

The exporter reads the JSON produced by ``opencode session export`` (or a
plain Markdown transcript) and writes either readable Markdown or JSON.  Code
fences, tool inputs/outputs and child-session sections are preserved verbatim.
``--sanitize`` redacts common credential values in every text surface without
dropping the surrounding prose, code blocks, tool results or child activity.

An existing destination file is never replaced without explicit ``--force``
(or ``force=True``/``confirm=True`` from Python).  Writes are private (0600),
atomic when replacing, and refuse symbolic links.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile

REDACTED = "[redacted]"
FORMATS = ("markdown", "json")
DEFAULT_MODE = 0o600

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
    re.DOTALL,
)
_AUTH_HEADER = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*(?:bearer|basic)\s+)(?!\[redacted\])\S+"
)
_BEARER = re.compile(
    r"(?i)\b(bearer\s+)(?!\[redacted\])([A-Za-z0-9._~+/=-]{8,})"
)
_STACK_GATEWAY_KEY = r"OPENCODE_(?:GATEWAY|ORCHESTRATOR)_KEY"
_ASSIGNMENT = re.compile(
    r"""(?i)\b(authorization|bearer|api[_-]?key|access[_-]?token|refresh[_-]?token|"""
    r"""auth[_-]?token|private[_-]?key|password|passwd|secret|credential|"""
    rf"""{_STACK_GATEWAY_KEY})\b"""
    r"""([\"']?)(\s*[:=]\s*)(?P<quote>["']?)(?!\[redacted\])([^\s"'`,;}]+)"""
)
_TOKEN_PATTERNS = (
    re.compile(r"\b(?:sk-(?:proj-|live-|test-)?|gh[pousr]_|github_pat_|AKIA)[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
)
_SENSITIVE_KEY = re.compile(
    r"(?i)(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"private[_-]?key|client[_-]?secret|password|passwd|secret|credential|"
    rf"authorization|^token$|^auth$|^{_STACK_GATEWAY_KEY}$)"
)
_SENSITIVE_PART_TYPES = {
    "tool", "tool_use", "tool-use", "tool_call", "tool-call",
    "tool-invocation", "tool_result", "tool-result",
}
_MESSAGE_ROLES = {
    "user": "User",
    "assistant": "Assistant",
    "tool": "Tool",
    "system": "System",
}


class TranscriptExportError(ValueError):
    """The transcript cannot be loaded, rendered or written safely."""


class OverwriteBlocked(TranscriptExportError):
    """The destination exists and overwrite confirmation was not supplied."""


# Descriptive aliases for callers that only need the refusal condition.
ExistingDestinationError = OverwriteBlocked
DestinationExists = OverwriteBlocked
OverwriteRefused = OverwriteBlocked
OverwriteError = OverwriteBlocked


def redact_text(text):
    """Redact common credential forms in one string.

    Only matching credential values are replaced; formatting, code fences and
    non-sensitive surrounding text are kept unchanged.
    """
    if text is None:
        return text
    if not isinstance(text, str):
        text = str(text)
    text = _PRIVATE_KEY.sub(REDACTED, text)
    text = _AUTH_HEADER.sub(lambda match: match.group(1) + REDACTED, text)
    text = _BEARER.sub(lambda match: match.group(1) + REDACTED, text)
    text = _ASSIGNMENT.sub(
        lambda match: (
            match.group(1) + match.group(2) + match.group(3)
            + match.group("quote") + REDACTED
        ),
        text,
    )
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


sanitize_text = redact_text
sanitize = redact_text
redact = redact_text


def _redact_sensitive_value(value):
    """Redact every leaf beneath a sensitive key while keeping its shape."""
    if isinstance(value, dict):
        return {
            key: _redact_sensitive_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_sensitive_value(item) for item in value]
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (str, int, float)):
        return REDACTED if str(value) else value
    return REDACTED if value is not None else value


def _sanitize_json_string(text):
    """Redact credentials inside JSON-encoded strings without dropping keys."""
    if text.count('"') < 2:
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if not isinstance(parsed, (dict, list)):
        return text
    cleaned = sanitize_data(parsed)
    if cleaned == parsed:
        return text
    return json.dumps(cleaned, ensure_ascii=False)


def sanitize_data(value):
    """Recursively redact credential values in parsed transcript data."""
    if isinstance(value, str):
        return redact_text(_sanitize_json_string(value))
    if isinstance(value, list):
        return [sanitize_data(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_data(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            key_text = str(key)
            if _SENSITIVE_KEY.search(key_text):
                result[key] = _redact_sensitive_value(item)
            else:
                result[key] = sanitize_data(item)
        return result
    return value


sanitize_transcript = sanitize_data


def parse_transcript(text):
    """Parse JSON, JSONL or retain raw Markdown text as a transcript value."""
    if not isinstance(text, str):
        raise TranscriptExportError("transcript input must be text")
    stripped = text.strip()
    if not stripped:
        raise TranscriptExportError("transcript input is empty")
    try:
        return json.loads(stripped)
    except ValueError:
        pass
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    try:
        rows = [json.loads(line) for line in lines]
    except ValueError:
        return text
    if len(rows) == 1:
        return rows[0]
    return rows


def _is_sqlite_store(path):
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            return False
        with open(path, "rb") as handle:
            return handle.read(16) == b"SQLite format 3\x00"
    except (OSError, TypeError, ValueError):
        return False


def _is_sqlite_store_path(value):
    if not isinstance(value, (str, os.PathLike)):
        return False
    if isinstance(value, str) and value == "-":
        return False
    try:
        return Path(value).expanduser().is_file() and _is_sqlite_store(value)
    except (OSError, TypeError, ValueError):
        return False


def _as_source_list(children):
    """Normalize ``children`` to a list of sources.

    A SQLite store path is one source, not an iterable of characters.  A plain
    string or Path is a single JSON/Markdown transcript path.
    """
    if children is None:
        return []
    if _is_sqlite_store_path(children):
        return [children]
    if isinstance(children, (str, os.PathLike, dict)) or hasattr(children, "read"):
        return [children]
    try:
        return list(children)
    except TypeError:
        return [children]


def load_transcript(source, *, session_id=None):
    """Load a transcript from a path, open stream, string or parsed object.

    A local OpenCode SQLite session store (identified by its file signature) is
    read as a complete transcript, including child sessions bound by parent ID.
    """
    if session_id is not None and (
        isinstance(source, (dict, list)) or hasattr(source, "read") or source == "-"
    ):
        raise TranscriptExportError(
            "--session-id requires a local SQLite session store"
        )
    if isinstance(source, (dict, list)):
        return source
    if hasattr(source, "read"):
        return parse_transcript(source.read())
    if isinstance(source, (str, os.PathLike)):
        if isinstance(source, str) and source == "-":
            return parse_transcript(sys.stdin.read())
        path = Path(source).expanduser()
        if _is_sqlite_store(path):
            return load_session_store(path, session_id=session_id)
        if path.is_symlink():
            raise TranscriptExportError(
                "refusing to read a symlinked transcript source"
            )
        if session_id is not None:
            raise TranscriptExportError(
                "--session-id requires a local SQLite session store"
            )
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as error:
            raise TranscriptExportError(
                "could not read transcript: " + (error.strerror or str(error))
            ) from error
        return parse_transcript(raw)
    raise TranscriptExportError("unsupported transcript source")


def _fenced(value, language=""):
    if not isinstance(value, str):
        value = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False)
    runs = re.findall(r"`+", value)
    size = max([3] + [len(run) + 1 for run in runs])
    marker = "`" * size
    body = value
    if body and not body.endswith("\n"):
        body += "\n"
    return marker + language + "\n" + body + marker


def _as_json_block(value, language=""):
    if isinstance(value, str):
        return _fenced(value, language)
    if isinstance(value, (dict, list, tuple, int, float, bool)) or value is None:
        return _fenced(value, "json")
    return _fenced(str(value), language)


def _first(mapping, names, default=None):
    if not isinstance(mapping, dict):
        return default
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _render_content(value, out, heading_level):
    """Keep arbitrary tool payloads intact, including fields named type or parts."""
    if isinstance(value, dict):
        if set(value) == {"parts"} and isinstance(value["parts"], list) and value["parts"]:
            return _render_content(value["parts"], out, heading_level)
        if set(value) == {"part"} and isinstance(value["part"], dict):
            return _render_content(value["part"], out, heading_level)
        if set(value) == {"type", "text"} and value["type"] == "text" and isinstance(value["text"], str):
            out.append(value["text"])
            return
    if isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
        for item in value:
            _render_content(item, out, heading_level)
        return
    out.append(_as_json_block(value))


def _render_tool(part, out, heading_level):
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    name = _first(part, ("tool", "toolName", "tool_name", "name"))
    if not name:
        name = _first(state, ("tool", "name"), "tool")
    title = _first(part, ("title",), _first(state, ("title",)))
    status = _first(part, ("status",), _first(state, ("status",)))
    label = str(name)
    if title:
        label += " - " + str(title)
    if status:
        label += " (" + str(status) + ")"
    out.append("#" * min(heading_level, 6) + " Tool: " + label)
    tool_input = _first(part, ("input", "arguments", "args", "parameters"))
    if tool_input is None:
        tool_input = _first(state, ("input", "arguments", "args"))
    if tool_input is not None and tool_input != {} and tool_input != "":
        out.append("**Input**")
        _render_content(tool_input, out, heading_level)
    output = _first(part, ("output", "result", "content"))
    if output is None:
        output = _first(state, ("output", "result", "content"))
    error = _first(part, ("error",), _first(state, ("error",)))
    if output is not None and output != "":
        out.append("**Output**")
        _render_content(output, out, heading_level)
    if error is not None and error != "":
        out.append("**Error**")
        _render_content(error, out, heading_level)


def _render_part(part, out, heading_level):
    if isinstance(part, str):
        out.append(part)
        return
    if isinstance(part, (list, tuple)):
        for item in part:
            _render_part(item, out, heading_level)
        return
    if not isinstance(part, dict):
        if part is not None:
            out.append(str(part))
        return
    kind = str(_first(part, ("type", "kind"), "text")).lower()
    if kind in _SENSITIVE_PART_TYPES:
        _render_tool(part, out, heading_level)
        return
    if kind in ("text", "output", "message", "content", "reasoning"):
        text = _first(part, ("text", "content", "value"))
        if text is None and kind == "reasoning":
            text = _first(part, ("reasoning", "summary"))
        if text is None and "source" in part:
            text = _first(part.get("source") or {}, ("content",))
        if text is None and kind in ("text", "content") and "part" in part:
            _render_part(part.get("part"), out, heading_level)
            return
        if isinstance(text, (dict, list, tuple)):
            _render_content(text, out, heading_level)
        elif text is not None and str(text) != "":
            if kind == "reasoning":
                out.append("**Reasoning**\n\n" + str(text))
            else:
                out.append(str(text))
        return
    if "part" in part and isinstance(part.get("part"), (dict, list)):
        nested = part["part"]
        if isinstance(nested, list):
            for item in nested:
                _render_part(item, out, heading_level)
        else:
            _render_part(nested, out, heading_level)
        return
    # Preserve unknown content-bearing parts rather than dropping them.
    for key in ("output", "text", "content", "result"):
        value = part.get(key)
        if value not in (None, ""):
            if isinstance(value, (dict, list)):
                out.append(_as_json_block(value))
            else:
                out.append(str(value))
            return
    out.append(_as_json_block(part))


def _render_message(message, out, heading_level, fallback_role="Assistant"):
    if not isinstance(message, dict):
        if message not in (None, ""):
            out.append(str(message))
        return
    info = message.get("info") if isinstance(message.get("info"), dict) else {}
    role = _first(message, ("role",), _first(info, ("role",), fallback_role))
    if message.get("type") in ("tool_use", "tool_call") and "part" in message:
        role = fallback_role
    label = _MESSAGE_ROLES.get(str(role).lower(), str(role).capitalize())
    out.append("#" * min(heading_level, 6) + " " + label)

    event_part = message.get("part") if isinstance(message.get("part"), dict) else None
    parts = _first(message, ("parts",))
    if parts is None and isinstance(message.get("content"), list):
        parts = message.get("content")
    if event_part is not None:
        parts = [event_part]
    rendered = False
    if isinstance(parts, list):
        for part in parts:
            _render_part(part, out, heading_level + 1)
            rendered = True
    elif parts not in (None, ""):
        _render_part(parts, out, heading_level + 1)
        rendered = True

    content = _first(message, ("content",))
    if isinstance(content, str):
        if content.strip() and (not rendered or content not in out):
            out.append(content)
    elif content is not None and not isinstance(content, list):
        out.append(_as_json_block(content))

    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        wrapped = {
            "type": "tool_use",
            "tool": _first(call, ("name",), _first(function, ("name",), "tool")),
            "arguments": _first(call, ("arguments",), _first(function, ("arguments",))),
            "id": _first(call, ("id",)),
        }
        _render_tool(wrapped, out, heading_level + 1)

    if not rendered and not content and not message.get("tool_calls"):
        text = _first(message, ("text", "output"))
        if text not in (None, ""):
            _render_part({"type": "text", "text": text}, out, heading_level + 1)


def _messages_of(session):
    if isinstance(session, list):
        return session
    if not isinstance(session, dict):
        return []
    for key in ("messages", "turns", "events", "history", "items"):
        value = session.get(key)
        if isinstance(value, list):
            return value
    if any(key in session for key in ("role", "parts", "content", "part")):
        return [session]
    return []


def _quote_identifier(name):
    return '"' + str(name).replace('"', '""') + '"'


def _rows_as_dicts(connection, table, order_columns):
    columns = [
        row[1] for row in connection.execute(
            "PRAGMA table_info(" + _quote_identifier(table) + ")"
        )
    ]
    if not columns:
        return []
    ordering = [name for name in order_columns if name in columns]
    query = "SELECT * FROM " + _quote_identifier(table)
    if ordering:
        query += " ORDER BY " + ", ".join(
            _quote_identifier(name) for name in ordering
        )
    return [dict(zip(columns, row)) for row in connection.execute(query)]


def _decode_data_column(row):
    raw = row.get("data")
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except ValueError:
            return {"text": raw}
        return decoded if isinstance(decoded, dict) else decoded
    return raw if isinstance(raw, dict) else {}


def _column_value(row, *names):
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            return value
    return None


def _guess_session(row, data, sessions):
    """Find a session ID embedded in a legacy row or its JSON payload."""
    candidates = []
    for key in ("sessionID", "sessionId", "session_id"):
        value = data.get(key)
        if isinstance(value, str):
            candidates.append(value)
    for value in row.values():
        if isinstance(value, str) and value in sessions:
            candidates.append(value)
        elif isinstance(value, bytes):
            try:
                text = value.decode("utf-8")
            except UnicodeDecodeError:
                continue
            for candidate in sessions:
                if candidate in text:
                    candidates.append(candidate)
    for candidate in candidates:
        if candidate in sessions:
            return candidate
    return None


def _flatten_json_sources(value, depth=0, max_depth=6):
    """Yield the value and JSON-encoded nested objects it wraps."""
    if depth > max_depth:
        return
    yield value
    if isinstance(value, dict):
        for key in ("data", "info", "message", "metadata", "payload", "content", "text"):
            nested = value.get(key)
            if isinstance(nested, str) and nested.lstrip()[:1] in ("{", "["):
                try:
                    nested = json.loads(nested)
                except ValueError:
                    continue
            if isinstance(nested, (dict, list)):
                for item in _flatten_json_sources(nested, depth + 1, max_depth):
                    yield item
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                for nested in _flatten_json_sources(item, depth + 1, max_depth):
                    yield nested


def _session_meta_from_sources(sources):
    """Extract session id/parent/title from any nested JSON wrapper."""
    row_id = parent_id = title = None
    for source in sources:
        if not isinstance(source, dict):
            continue
        if row_id is None:
            value = _first(source, ("id", "session_id", "sessionID", "sessionId"))
            if isinstance(value, str) and value:
                row_id = value
        if parent_id is None:
            value = _first(source, (
                "parent_id", "parentID", "parentId", "parent",
                "parentSessionID", "parentSessionId",
            ))
            if isinstance(value, str) and value:
                parent_id = value
        if title is None:
            value = _first(source, ("title", "name"))
            if isinstance(value, str) and value:
                title = value
    return row_id, parent_id, title


def _session_id_from_sources(sources):
    for source in sources:
        if not isinstance(source, dict):
            continue
        value = _first(source, ("sessionID", "sessionId", "session_id"))
        if isinstance(value, str) and value:
            return value
    return None


def _message_id_from_sources(sources):
    for source in sources:
        if not isinstance(source, dict):
            continue
        value = _first(source, ("messageID", "messageId", "message_id"))
        if isinstance(value, str) and value:
            return value
    return None


def _is_part_payload(sources):
    for source in sources:
        if not isinstance(source, dict):
            continue
        if any(key in source for key in (
            "tool", "toolName", "tool_name", "state",
            "reasoning", "summary", "partID", "partId",
        )):
            return True
        if source.get("type") in {
            "text", "tool", "tool_use", "tool-use", "tool_call", "tool-call",
            "tool_result", "tool-result", "reasoning", "thinking", "step-start",
            "step-finish", "patch", "file", "image", "snapshot",
        }:
            return True
    return False


def _merge_payload(sources):
    """Merge the nested JSON wrappers into one shallow dict for rendering."""
    merged = {}
    for source in reversed(sources):
        if isinstance(source, dict):
            merged.update(source)
    return merged


def _build_message(row_id, role, data):
    """Build one rendered message from role plus stored message payload."""
    message = {
        "id": row_id,
        "role": role,
    }
    sources = list(_flatten_json_sources(data))
    for source in reversed(sources):
        if not isinstance(source, dict):
            continue
        for key in ("title", "agent", "model"):
            value = source.get(key)
            if isinstance(value, str) and value and key not in message:
                message[key] = value
    merged = _merge_payload(sources)
    parts = data.get("parts") if isinstance(data, dict) else None
    if isinstance(parts, list):
        message["parts"] = parts
    content = data.get("content") if isinstance(data, dict) else None
    if content is None and isinstance(data, dict):
        content = data.get("text")
    if isinstance(content, list) and content:
        if "parts" not in message:
            message["parts"] = content
    elif isinstance(content, str) and content:
        stripped = content.lstrip()
        nested = None
        if stripped[:1] in "[{":
            try:
                nested = json.loads(content)
            except ValueError:
                nested = None
        if isinstance(nested, list) and nested:
            message.setdefault("parts", nested)
        elif isinstance(nested, dict) and any(
            key in nested for key in ("type", "text", "state", "tool")
        ):
            message.setdefault("parts", [nested])
        if not message.get("parts"):
            message["content"] = content
    if "parts" not in message and "content" not in message:
        # Older stores keep the part list in a nested payload key.
        for source in sources:
            if isinstance(source, dict) and isinstance(source.get("parts"), list):
                message["parts"] = source["parts"]
                break
    return message


def _attach_part_row(
    row, sessions, message_index, last_message_by_session,
    session_of_message, session_index_by_message, *,
    forced_session=None, forced_message=None,
):
    """Attach one SQLite part row to its message/session."""
    data = _decode_data_column(row)
    if not isinstance(data, dict):
        return
    sources = [item for item in _flatten_json_sources(data) if isinstance(item, dict)]
    merged = _merge_payload(sources)
    session_id = forced_session or _column_value(
        row, "session_id", "sessionID", "sessionId",
    ) or _session_id_from_sources(sources)
    message_id = forced_message or _column_value(
        row, "message_id", "messageID", "messageId",
    ) or _message_id_from_sources(sources)
    if session_id is None and message_id is not None:
        session_id = session_of_message.get(message_id)
    if session_id is None and isinstance(row.get("id"), str):
        session_id = session_index_by_message.get(row["id"])
    if session_id is None:
        session_id = _guess_session(row, data, sessions)
    if session_id not in sessions:
        return
    text = _first(merged, ("text", "content", "output"))
    part_type = _first(merged, ("type",)) or _column_value(row, "type")
    if (
        not part_type
        and (_first(merged, ("tool", "toolName", "tool_name")) is not None
             or "state" in merged)
    ):
        part_type = "tool"
    if not part_type and isinstance(text, str):
        part_type = "text"
    if isinstance(part_type, str) and part_type:
        if part_type.casefold() in ("text", "tool", "reasoning", "step-start",
                                    "step-finish", "patch", "file", "image",
                                    "snapshot", "tool_use", "tool_call"):
            part = merged
            part["type"] = part_type
        else:
            part = merged
    else:
        part = merged
    if "id" not in part and isinstance(row.get("id"), str) and row.get("id"):
        part["id"] = row["id"]
    if session_id and not part.get("sessionID"):
        part["sessionID"] = session_id
    for key in ("tool", "state", "text", "content", "output", "input",
                "arguments", "reasoning", "summary"):
        value = row.get(key)
        if key not in part and value not in (None, ""):
            part[key] = value
    if not part:
        return

    message = None
    if message_id is not None:
        entry = message_index.get(message_id)
        if entry is not None:
            message = entry[1]
    if message is None:
        message = last_message_by_session.get(session_id)
    if message is not None:
        parts = message.setdefault("parts", [])
        if isinstance(parts, list):
            parts.append(part)
        return
    message = {
        "id": row.get("id") or ("synthetic-" + str(len(sessions[session_id]["messages"]))),
        "role": "assistant",
        "parts": [part],
    }
    sessions[session_id]["messages"].append(message)
    last_message_by_session[session_id] = message
    if isinstance(message["id"], str):
        message_index[message["id"]] = (session_id, message)
        session_index_by_message[message["id"]] = session_id


def load_session_store(database, session_id=None):
    """Build a transcript from a local OpenCode SQLite session store.

    Reads the store read-only (``mode=ro``), never follows a symlink, and
    reconstructs every session, its ordered messages and its parts so explicit
    child transcripts can be bound by session ID.  Returns the root session
    dict, with related sessions nested under ``children``.
    """
    path = Path(database).expanduser()
    try:
        info = os.lstat(path)
    except OSError as error:
        raise TranscriptExportError(
            "could not read session store: " + (error.strerror or str(error))
        ) from error
    if stat.S_ISLNK(info.st_mode):
        raise TranscriptExportError("refusing to read a symlinked session store")
    if not stat.S_ISREG(info.st_mode):
        raise TranscriptExportError("session store is not a regular file")
    import sqlite3
    from contextlib import closing
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5,
        )
    except sqlite3.Error as error:
        raise TranscriptExportError(
            "could not open session store: " + str(error)
        ) from error
    try:
        with closing(connection):
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            candidates = [
                name for name in ("session", "session_v2") if name in tables
            ]
            session_table = None
            for name in candidates:
                try:
                    count = connection.execute(
                        "SELECT count(*) FROM " + _quote_identifier(name)
                    ).fetchone()[0]
                except sqlite3.Error:
                    count = 0
                if count:
                    session_table = name
                    break
            if session_table is None and candidates:
                session_table = candidates[0]
            if session_table is None or not ({"session_message", "message"} & tables):
                raise TranscriptExportError(
                    "session store is missing session tables"
                )
            session_rows = _rows_as_dicts(
                connection, session_table, ("time_created", "id"),
            )
            message_table = "session_message" if "session_message" in tables else "message"
            message_rows = _rows_as_dicts(
                connection, message_table,
                ("time_created", "seq", "id"),
            )
            part_rows = (
                _rows_as_dicts(connection, "session_part", ())
                if "session_part" in tables else []
            )
            # Older stores keep message/part rows in tables other than the v2
            # pair; collect them read-only while the connection is open.
            extra_rows = []
            for table in sorted(tables):
                if table in {
                    session_table, message_table, "session_message", "session_part",
                    "session", "sqlite_sequence",
                }:
                    continue
                if not table.startswith(("message", "part")):
                    continue
                try:
                    columns = [
                        row[1] for row in connection.execute(
                            "PRAGMA table_info(" + _quote_identifier(table) + ")"
                        )
                    ]
                    if "data" not in columns and not any(
                        name in columns for name in ("text", "content", "output")
                    ):
                        continue
                    for row in _rows_as_dicts(
                        connection, table, ("time_created", "id")
                    ):
                        if "data" not in row:
                            payload = {
                                key: value for key, value in row.items()
                                if key not in {"id", "session_id"}
                            }
                            row["data"] = json.dumps(payload)
                        extra_rows.append(row)
                except sqlite3.Error:
                    continue
    except sqlite3.Error as error:
        raise TranscriptExportError(
            "could not read session store: " + str(error)
        ) from error
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass

    sessions = {}
    order = []
    for row in session_rows:
        sources = list(_flatten_json_sources(_decode_data_column(row)))
        if row.get("data") is not None and not isinstance(row.get("data"), (str, bytes)):
            sources.extend(
                ({"value": row.get("data")},)
            )
        sources.append(row)
        row_id, parent_id, title = _session_meta_from_sources(sources)
        if not row_id:
            meta_columns = {
                key: value for key, value in row.items()
                if key not in {"data"} and value not in (None, "")
            }
            if not isinstance(row.get("data"), (dict, list)):
                meta_columns["extra"] = row.get("data")
            row_id, parent_id, title = _session_meta_from_sources(
                [meta_columns]
            )
        if not row_id:
            continue
        sessions[row_id] = {
            "id": row_id,
            "parentID": parent_id,
            "title": title,
            "messages": [],
        }
        order.append(row_id)

    # Order every row chronologically before grouping, so NAT-traversal
    # insertion order (SQLite rowid) cannot place children before parents.
    message_rows = sorted(
        message_rows,
        key=lambda row: (
            row.get("time_created") if isinstance(row.get("time_created"), (int, float)) else 0,
            str(row.get("id") or ""),
        ),
    )
    last_message_by_session = {}
    message_index = {}
    _session_of_message = {}
    session_index_by_message = {}
    pending_extra = []

    def _tables_are_session_v2():
        return "session_v2" in tables and "session_message" in tables

    for row in message_rows:
        row_id = _column_value(row, "id")
        data = _decode_data_column(row)
        if not isinstance(data, dict):
            data = {}
        sources = list(_flatten_json_sources(data))
        row_session_id = _column_value(
            row, "session_id", "sessionID", "sessionId",
        ) or _session_id_from_sources(sources)
        role = _column_value(row, "role", "type")
        if not role:
            role = _first(data, ("role",))
        role_value = role.casefold() if isinstance(role, str) else ""
        if role_value in ("user", "assistant", "system") or (
            role_value == "tool" and not _tables_are_session_v2()
        ):
            message = _build_message(row_id, role, data)
            if row_session_id in sessions:
                sessions[row_session_id]["messages"].append(message)
                last_message_by_session[row_session_id] = message
            if isinstance(row_id, str):
                message_index[row_id] = (row_session_id, message)
                _session_of_message[row_id] = row_session_id
                session_index_by_message[row_id] = row_session_id
            continue
        # Part-shaped row inside the message table (v2 stores type='tool' or
        # part rows here).
        pending_extra.append((row, row_session_id, row_id))

    for row in sorted(part_rows, key=lambda r: str(r.get("id") or "")):
        _attach_part_row(
            row, sessions, message_index, last_message_by_session,
            _session_of_message, session_index_by_message,
        )

    for row in sorted(extra_rows, key=lambda r: str(r.get("time_created") or "")):
        data = _decode_data_column(row)
        if not isinstance(data, dict):
            continue
        sources = list(_flatten_json_sources(data))
        row_session_id = _column_value(
            row, "session_id", "sessionID", "sessionId",
        ) or _session_id_from_sources(sources)
        message_id = _column_value(
            row, "message_id", "messageID", "messageId",
        ) or _message_id_from_sources(sources)
        if row_session_id is None and message_id is not None:
            row_session_id = _session_of_message.get(message_id)
        if row_session_id is None:
            row_session_id = _guess_session(row, data, sessions)
        if row_session_id not in sessions:
            continue
        role = _column_value(row, "role")
        if not role:
            role = _first(data, ("role",))
        role_value = role.casefold() if isinstance(role, str) else ""
        if role_value in ("user", "assistant", "system") or (
            role_value == "tool" and not _tables_are_session_v2()
        ):
            message = _build_message(row.get("id"), role, data)
            sessions[row_session_id]["messages"].append(message)
            last_message_by_session[row_session_id] = message
            if isinstance(row.get("id"), str):
                message_index[row["id"]] = (row_session_id, message)
                _session_of_message[row["id"]] = row_session_id
                session_index_by_message[row["id"]] = row_session_id
            continue
        _attach_part_row(
            row, sessions, message_index, last_message_by_session,
            _session_of_message, session_index_by_message,
            forced_session=row_session_id, forced_message=message_id,
        )

    for row, row_session_id, row_id in pending_extra:
        _attach_part_row(
            row, sessions, message_index, last_message_by_session,
            _session_of_message, session_index_by_message,
            forced_session=row_session_id, forced_message=row_id,
        )

    # v2 stores can keep roleless message rows (type='tool') whose parts arrive
    # through session_part; make sure their chronologically stored content is
    # not silently dropped.
    for store_session_id, session in sessions.items():
        messages = session["messages"]
        if messages:
            last_message_by_session[store_session_id] = messages[-1]
        if not messages and session.get("extra_messages"):
            session["messages"] = session["extra_messages"]

    children_by_parent = {}
    for store_session_id in order:
        parent_id = sessions[store_session_id].get("parentID")
        if parent_id:
            children_by_parent.setdefault(parent_id, []).append(
                sessions[store_session_id]
            )

    def attach(session_id, seen):
        session = sessions[session_id]
        session["children"] = [
            attach(child["id"], seen | {session_id})
            for child in children_by_parent.get(session_id, [])
            if child["id"] not in seen and child["id"] != session_id
        ]
        return session

    if session_id is not None:
        if str(session_id) not in sessions:
            raise TranscriptExportError(
                "requested session is not present in the session store"
            )
        return attach(str(session_id), set())
    roots = [sessions[sid] for sid in order if not sessions[sid].get("parentID")]
    if len(roots) != 1:
        raise TranscriptExportError(
            "session store must identify the parent session"
        )
    return attach(roots[0]["id"], set())


def _session_meta(session):
    if not isinstance(session, dict):
        return {}
    meta = session.get("session") if isinstance(session.get("session"), dict) else None
    if meta is None and isinstance(session.get("info"), dict):
        meta = session.get("info")
    if meta is None:
        meta = session
    return meta if isinstance(meta, dict) else {}


def _is_session_container(value):
    if not isinstance(value, dict):
        return False
    return any(key in value for key in ("messages", "turns", "events", "history", "session", "info"))


def _session_list(data):
    """Return (root_sessions, child_sessions) for common export shapes."""
    if isinstance(data, list):
        if data and all(_is_session_container(item) for item in data) and any(
            "messages" in item for item in data if isinstance(item, dict)
        ):
            sessions = list(data)
        else:
            sessions = [{"messages": data}]
    elif isinstance(data, dict):
        nested = None
        for key in ("sessions", "children", "child_sessions", "childSessions", "subagents"):
            value = data.get(key)
            if isinstance(value, list) and value:
                nested = value
                if key != "sessions":
                    break
                if all(isinstance(item, dict) for item in value):
                    break
            elif isinstance(value, dict) and value:
                nested = list(value.values())
                break
        root = data if _messages_of(data) or any(
            key in data for key in ("session", "info", "id", "title")
        ) else None
        if nested is None:
            sessions = [data]
            root = None
        elif root is not None:
            children = []
            root_ids = {
                str(_first(_session_meta(root), ("id", "sessionID", "sessionId"), "")),
                str(_first(root, ("sessionID", "sessionId", "id"), "")),
            }
            for item in nested:
                meta = _session_meta(item)
                item_id = str(_first(meta, ("id", "sessionID", "sessionId"), ""))
                if item is root or (item_id and item_id in root_ids):
                    continue
                children.append(item)
            return [root], children
        else:
            sessions = nested
    else:
        sessions = [{"messages": [data]}]

    root_sessions = []
    children = []
    for item in sessions:
        meta = _session_meta(item)
        parent = _first(meta, ("parentID", "parentId", "parent_id", "parent"))
        if parent is not None and str(parent) != "":
            children.append(item)
        elif not root_sessions:
            root_sessions.append(item)
        else:
            # Multiple top-level sessions in one export are shown as separate
            # sections rather than dropped.
            children.append(item)
    if not root_sessions and sessions:
        root_sessions = [sessions[0]]
    return root_sessions, children


def _render_session(session, out, *, heading_level=2, label=None):
    meta = _session_meta(session)
    session_id = _first(meta, ("id", "sessionID", "sessionId"))
    parent_id = _first(meta, ("parentID", "parentId", "parent_id", "parent"))
    title = _first(meta, ("title", "name"))
    if label:
        heading = label
        if session_id:
            heading += ": " + str(session_id)
        if parent_id:
            heading += " (parent: " + str(parent_id) + ")"
        out.append("#" * min(heading_level, 6) + " " + heading)
        if title:
            out.append("Title: " + str(title))
        heading_level += 1
    for index, message in enumerate(_messages_of(session)):
        role = _first(message, ("role",), "assistant") if isinstance(message, dict) else "assistant"
        fallback = "Assistant" if str(role).lower() == "assistant" else "Tool"
        _render_message(message, out, heading_level, fallback_role=fallback)


def render_markdown(data, *, sanitize=False):
    """Render parsed transcript data as readable Markdown.

    Existing code fences and tool output are preserved; text is sanitized only
    when requested.
    """
    if isinstance(data, str):
        return redact_text(data) if sanitize else data
    if sanitize:
        data = sanitize_data(data)
    roots, children = _session_list(data)
    root = roots[0] if roots else {"messages": []}
    meta = _session_meta(root)
    title = _first(meta, ("title", "name"), _first(root if isinstance(root, dict) else {}, ("title",), "Transcript"))
    session_id = _first(meta, ("id", "sessionID", "sessionId"))
    lines = ["# Transcript: " + str(title or "Transcript")]
    if session_id:
        lines.append("Session: " + str(session_id))
    lines.append("")
    _render_session(root, lines, heading_level=2)

    for extra in roots[1:]:
        extra_meta = _session_meta(extra)
        extra_id = _first(extra_meta, ("id", "sessionID", "sessionId"))
        extra_title = _first(extra_meta, ("title", "name"), extra_id or "Session")
        _render_session(extra, lines, heading_level=2, label="Session: " + str(extra_title))

    seen = set()
    for session in roots:
        seen.add(id(session))
        session_id = _first(_session_meta(session), ("id", "sessionID", "sessionId"))
        if session_id:
            seen.add(("id", str(session_id)))

    from collections import deque
    pending = deque(children)
    while pending:
        child = pending.popleft()
        identity = id(child)
        child_meta = _session_meta(child)
        child_id = _first(child_meta, ("id", "sessionID", "sessionId"))
        if identity in seen or (
            child_id and ("id", str(child_id)) in seen
        ):
            continue
        seen.add(identity)
        if child_id:
            seen.add(("id", str(child_id)))
        child_title = _first(child_meta, ("title", "name"))
        label = "Child Session"
        if child_title:
            label += " - " + str(child_title)
        _render_session(child, lines, heading_level=2, label=label)
        for key in (
            "children", "child_sessions", "childSessions", "subagents",
            "sessions",
        ):
            nested = child.get(key) if isinstance(child, dict) else None
            if isinstance(nested, dict):
                nested = list(nested.values())
            if isinstance(nested, list):
                pending.extend(nested)

    text = "\n\n".join(part for part in lines if part is not None)
    if not text.endswith("\n"):
        text += "\n"
    return redact_text(text) if sanitize else text


def render_json(data, *, sanitize=False):
    """Serialize transcript data as stable JSON, optionally sanitized."""
    value = sanitize_data(data) if sanitize else data
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def render(data, *, format="markdown", sanitize=False):
    fmt = str(format or "markdown").lower()
    if fmt in ("md", "markdown"):
        return render_markdown(data, sanitize=sanitize)
    if fmt in ("json", "json-pretty"):
        return render_json(data, sanitize=sanitize)
    raise TranscriptExportError("unsupported export format: " + str(format))


def _normalize_format(fmt):
    value = str(fmt or "markdown").lower()
    if value in ("md", "markdown", "json"):
        return "markdown" if value == "md" else value
    raise TranscriptExportError("unsupported export format: " + str(fmt))


def write_export(destination, text, *, force=False, confirm=False, mode=DEFAULT_MODE):
    """Write exported text to a private local file without silent overwrite."""
    if not isinstance(text, str):
        raise TranscriptExportError("export text must be a string")
    try:
        path = Path(destination).expanduser()
    except TypeError as error:
        raise TranscriptExportError("invalid export destination") from error
    if str(path) == "-":
        raise TranscriptExportError("write_export requires a file destination")
    allow_overwrite = bool(force or confirm)
    parent = path.parent
    try:
        parent_info = os.lstat(parent)
    except OSError as error:
        raise TranscriptExportError(
            "destination directory is unavailable: " + (error.strerror or str(error))
        ) from error
    if not stat.S_ISDIR(parent_info.st_mode):
        raise TranscriptExportError("destination parent is not a directory")

    exists = False
    try:
        info = os.lstat(path)
        exists = True
    except FileNotFoundError:
        info = None
    except OSError as error:
        raise TranscriptExportError(
            "destination is unavailable: " + (error.strerror or str(error))
        ) from error
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            raise TranscriptExportError("refusing to write through a symbolic link")
        if not stat.S_ISREG(info.st_mode):
            raise TranscriptExportError("destination is not a regular file")
        if not allow_overwrite:
            raise OverwriteBlocked(
                "destination already exists; pass --force to overwrite: " + str(path)
            )

    payload = text.encode("utf-8")
    if not exists:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags, mode)
        except OSError as error:
            if error.errno == 17:
                raise OverwriteBlocked(
                    "destination already exists; pass --force to overwrite: " + str(path)
                ) from error
            raise TranscriptExportError(
                "could not create destination: " + (error.strerror or str(error))
            ) from error
        try:
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            if descriptor is not None:
                os.close(descriptor)
            try:
                path.unlink()
            except OSError:
                pass
            raise
        return str(path)

    descriptor, temporary = tempfile.mkstemp(
        dir=str(parent), prefix="." + path.name + ".", suffix=".tmp",
    )
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return str(path)


def export_transcript(
    source,
    destination=None,
    *,
    format="markdown",
    sanitize=False,
    force=False,
    confirm=False,
    mode=DEFAULT_MODE,
    session_id=None,
):
    """Load, render and optionally write a transcript export.

    With no destination (or ``-``) the rendered text is returned.  Otherwise
    the destination path is written and returned.  A local SQLite session store
    is accepted as ``source``; ``session_id`` selects its root session.
    """
    data = load_transcript(source, session_id=session_id)
    fmt = _normalize_format(format)
    text = render(data, format=fmt, sanitize=sanitize)
    if destination is None or str(destination) == "-":
        return text
    return write_export(
        destination, text, force=force, confirm=confirm, mode=mode,
    )


def export_markdown(
    source, destination=None, *, sanitize=False, force=False, confirm=False,
    session_id=None,
):
    return export_transcript(
        source, destination, format="markdown", sanitize=sanitize,
        force=force, confirm=confirm, session_id=session_id,
    )


def _session_identifier(data):
    return _first(_session_meta(data), ("id", "sessionID", "sessionId"))


def _validate_child_binding(parent_data, child_data, *, parent_id=None, child_id=None):
    actual_parent = _session_identifier(parent_data)
    if not actual_parent:
        raise TranscriptExportError(
            "parent transcript is missing a session identifier"
        )
    if parent_id is not None and str(actual_parent) != str(parent_id):
        raise TranscriptExportError(
            "parent transcript ID does not match the requested parent"
        )
    actual_child = _session_identifier(child_data)
    if not actual_child:
        raise TranscriptExportError(
            "child transcript is missing a session identifier"
        )
    if child_id is not None and str(actual_child) != str(child_id):
        raise TranscriptExportError(
            "child transcript ID does not match the requested child"
        )
    declared_parent = _first(
        _session_meta(child_data),
        ("parentID", "parentId", "parent_id", "parent"),
    )
    if not declared_parent:
        raise TranscriptExportError(
            "child transcript is not bound to a parent session"
        )
    if str(declared_parent) != str(actual_parent):
        raise TranscriptExportError(
            "child transcript parent ID does not match the parent session"
        )
    if str(actual_child) == str(actual_parent):
        raise TranscriptExportError(
            "child transcript must be a distinct session from its parent"
        )
    for label, data in (("parent", parent_data), ("child", child_data)):
        messages = _messages_of(data)
        def has_rendered_content(message):
            if not isinstance(message, dict):
                return False
            # Native lifecycle parts are bookkeeping, not transcript content.
            message = copy.deepcopy(message)
            def lifecycle(part):
                return (isinstance(part, dict) and part.get("type") in
                        ("step-start", "step-finish", "snapshot"))

            for key in ("parts", "content"):
                if isinstance(message.get(key), list):
                    message[key] = [part for part in message[key] if not lifecycle(part)]
            if lifecycle(message.get("part")):
                message.pop("part")
            rendered = []
            _render_message(message, rendered, 3)
            return any(str(item).strip() for item in rendered[1:])

        if not messages or not any(has_rendered_content(message) for message in messages):
            raise TranscriptExportError(
                label + " transcript has no message content; refusing incomplete binding"
            )
    return str(actual_parent), str(actual_child)


def bind_child_transcript(
    parent_data, child_data, *, parent_id=None, child_id=None,
):
    """Return a parent transcript with an explicit child bound by session IDs.

    The child transcript must carry its own session ID and a parent ID that
    matches the parent transcript.  Any partial child entry with the same ID is
    replaced so explicit child tool output and code blocks are not lost to
    renderer deduplication.
    """
    _, actual_child = _validate_child_binding(
        parent_data, child_data, parent_id=parent_id, child_id=child_id,
    )
    roots, existing = _session_list(parent_data)
    if len(roots) != 1:
        raise TranscriptExportError(
            "parent transcript must contain exactly one root session"
        )
    root = copy.deepcopy(roots[0])
    if not isinstance(root, dict):
        raise TranscriptExportError("parent transcript must be a session object")
    for key in (
        "sessions", "children", "child_sessions", "childSessions", "subagents",
    ):
        root.pop(key, None)
    kept_children = [
        copy.deepcopy(child)
        for child in existing
        if str(_session_identifier(child) or "") != actual_child
    ]
    root["children"] = kept_children + [copy.deepcopy(child_data)]
    return root


def _load_bound_transcript(
    parent_source, *, child_source=None, children=None, parent_id=None,
    child_id=None, session_id=None,
):
    """Load a parent transcript and bind any explicitly supplied children."""
    data = load_transcript(parent_source, session_id=session_id)
    if session_id is not None:
        actual_root = _session_identifier(data)
        if actual_root is not None and str(actual_root) != str(session_id):
            raise TranscriptExportError(
                "session store root does not match the requested session"
            )
    explicit_sources = []
    if child_source is not None:
        explicit_sources.append(child_source)
    explicit_sources.extend(_as_source_list(children))
    if (parent_id is not None or child_id is not None) and not explicit_sources:
        raise TranscriptExportError(
            "binding IDs require at least one explicit child transcript"
        )
    if child_id is not None and len(explicit_sources) != 1:
        raise TranscriptExportError("a child ID requires exactly one child transcript")
    if explicit_sources:
        roots, _ = _session_list(data)
        root_parent_id = _session_identifier(roots[0]) if len(roots) == 1 else None
        if parent_id is None:
            parent_id = root_parent_id
        for source in explicit_sources:
            if _is_sqlite_store_path(source) and child_id is not None:
                child_data = load_transcript(source, session_id=child_id)
            else:
                child_data = load_transcript(source)
            data = bind_child_transcript(
                data,
                child_data,
                parent_id=parent_id,
                child_id=child_id,
            )
    return data


def export_local_transcript(
    parent_source,
    child_source=None,
    destination=None,
    *,
    children=None,
    parent_id=None,
    child_id=None,
    session_id=None,
    format="markdown",
    sanitize=True,
    force=False,
    confirm=False,
    mode=DEFAULT_MODE,
):
    """Render or write a protected local export with optional explicit children.

    Unlike the raw native export path, a child transcript ignored or reduced by
    native export can be supplied explicitly.  Each explicit child is bound to
    the parent session and its own session ID before rendering.  A local
    SQLite OpenCode session store can be the parent and/or an explicit child
    source.  Sanitization is enabled by default for this local path, code
    blocks are preserved by the Markdown renderer, and writes use the private,
    overwrite-blocking writer.
    """
    data = _load_bound_transcript(
        parent_source,
        child_source=child_source,
        children=children,
        parent_id=parent_id,
        child_id=child_id,
        session_id=session_id,
    )
    fmt = _normalize_format(format)
    text = render(data, format=fmt, sanitize=sanitize)
    if destination is None or str(destination) == "-":
        return text
    return write_export(
        destination, text, force=force, confirm=confirm, mode=mode,
    )


export_local = export_local_transcript


def export_json(
    source, destination=None, *, sanitize=False, force=False, confirm=False,
    session_id=None,
):
    return export_transcript(
        source, destination, format="json", sanitize=sanitize,
        force=force, confirm=confirm, session_id=session_id,
    )


def export_to_editor(
    source,
    destination=None,
    *,
    editor=None,
    directory=None,
    child_source=None,
    children=None,
    parent_id=None,
    child_id=None,
    session_id=None,
    format="markdown",
    sanitize=True,
    force=False,
    confirm=False,
    mode=DEFAULT_MODE,
    env=None,
):
    """Write a sanitized protected local export and open it in the editor.

    Explicit child transcripts are bound by session ID (``parent_id`` and
    ``child_id`` are enforced when given) and included with their code and tool
    output.  A local SQLite OpenCode session store can be read directly.  The
    editor is launched directly with the private export path as its only
    argument and the supplied environment (the real clipboard is never read or
    written).  An existing destination is refused before the editor starts
    unless explicit ``force``/``confirm`` confirmation is supplied.
    """
    data = _load_bound_transcript(
        source,
        child_source=child_source,
        children=children,
        parent_id=parent_id,
        child_id=child_id,
        session_id=session_id,
    )
    fmt = _normalize_format(format)
    text = render(data, format=fmt, sanitize=sanitize)
    effective_env = os.environ if env is None else env
    editor_command = (
        editor or effective_env.get("EDITOR") or effective_env.get("VISUAL")
    )
    if not editor_command or not str(editor_command).strip():
        raise TranscriptExportError(
            "no editor configured; pass --editor or set EDITOR"
        )
    if destination is None or str(destination) == "-":
        base = Path(directory or tempfile.gettempdir()).expanduser()
        suffix = ".json" if fmt == "json" else ".md"
        destination = base / ("transcript-export" + suffix)
    path = write_export(
        destination, text, force=force, confirm=confirm, mode=mode,
    )
    run_env = dict(os.environ if env is None else env)
    try:
        command = shlex.split(str(editor_command)) + [path]
        completed = subprocess.run(command, env=run_env, check=False)
    except OSError as error:
        raise TranscriptExportError(
            "could not launch editor: " + (error.strerror or str(error))
        ) from error
    if completed.returncode != 0:
        raise TranscriptExportError(
            "editor exited with status " + str(completed.returncode)
        )
    return path


export = export_transcript
render_transcript = render


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "export":
        arguments = arguments[1:]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Transcript JSON/JSONL/Markdown path, or - for stdin")
    parser.add_argument("destination", nargs="?", help="Destination path; omit or - for stdout")
    parser.add_argument(
        "--format", "--output-format", dest="format", default="markdown",
        help="Output format: markdown (default) or json",
    )
    parser.add_argument(
        "--output", "-o", dest="output_option",
        help="Destination path (alternative to the positional destination)",
    )
    sanitize_group = parser.add_mutually_exclusive_group()
    sanitize_group.add_argument(
        "--sanitize", action="store_true",
        help="Redact common credential values while preserving surrounding content (default)",
    )
    sanitize_group.add_argument(
        "--unsafe-raw", action="store_true",
        help="Disable sanitization and export raw transcript content",
    )
    parser.add_argument(
        "--force", "--overwrite", dest="force", action="store_true",
        help="Explicitly allow replacing an existing destination file",
    )
    parser.add_argument(
        "--confirm", action="store_true",
        help="Explicit confirmation to replace an existing destination file",
    )
    parser.add_argument(
        "--editor", action="store_true",
        help=(
            "Open the sanitized local export in $EDITOR (no clipboard access); "
            "combines with --local-child/--parent-id/--child-id"
        ),
    )
    parser.add_argument(
        "--local-child", action="append", default=None,
        help="Explicit child transcript bound to --parent-id/--child-id for a protected local export",
    )
    parser.add_argument(
        "--parent-id",
        help="Expected parent session ID when binding explicit local child transcripts",
    )
    parser.add_argument(
        "--child-id",
        help="Expected child session ID when binding one explicit local child transcript",
    )
    parser.add_argument(
        "--session-id",
        help="Root session ID to export from a local SQLite OpenCode session store",
    )
    args = parser.parse_args(arguments)
    destination = args.output_option or args.destination
    try:
        if args.local_child is None and (
            args.parent_id is not None or args.child_id is not None
        ):
            raise TranscriptExportError(
                "--parent-id/--child-id require --local-child"
            )
        if args.session_id is not None and args.local_child is not None:
            raise TranscriptExportError(
                "--session-id selects a root session and cannot be combined "
                "with --local-child"
            )
        if args.local_child is not None and args.editor:
            text = export_to_editor(
                args.source,
                destination,
                children=args.local_child,
                parent_id=args.parent_id,
                child_id=args.child_id,
                session_id=args.session_id,
                format=args.format,
                sanitize=not args.unsafe_raw,
                force=args.force,
                confirm=args.confirm,
            )
        elif args.local_child is not None:
            text = export_local_transcript(
                args.source,
                destination=destination,
                children=args.local_child,
                parent_id=args.parent_id,
                child_id=args.child_id,
                session_id=args.session_id,
                format=args.format,
                sanitize=not args.unsafe_raw,
                force=args.force,
                confirm=args.confirm,
            )
        elif args.editor:
            text = export_to_editor(
                args.source,
                destination,
                session_id=args.session_id,
                format=args.format,
                sanitize=not args.unsafe_raw,
                force=args.force,
                confirm=args.confirm,
            )
        else:
            text = export_transcript(
                args.source,
                destination,
                session_id=args.session_id,
                format=args.format,
                sanitize=not args.unsafe_raw,
                force=args.force,
                confirm=args.confirm,
            )
    except OverwriteBlocked as error:
        print("transcript-export: " + str(error), file=sys.stderr)
        return 3
    except (TranscriptExportError, OSError, ValueError) as error:
        print("transcript-export: " + str(error), file=sys.stderr)
        return 2
    if args.editor:
        print(str(text))
    elif destination is None or str(destination) == "-":
        sys.stdout.write(text)
    else:
        print(str(destination))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
