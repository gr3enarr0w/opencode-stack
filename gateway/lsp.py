"""Scoped, read-only local LSP tools for the Python pilot over loopback MCP.

Production profiles are not changed by this module. An operator starts the
loopback MCP server for one workspace and opts a profile into it explicitly.
If the language server is missing or fails, tool calls report that state and
the loopback server keeps serving so ordinary OpenCode text search remains
available.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import shlex
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit


PILOT = "python"
PILOT_EXTENSIONS = (".py", ".pyi")
SERVER_CANDIDATES = (
    ("basedpyright", ["basedpyright-langserver", "--stdio"]),
    ("pyright", ["pyright-langserver", "--stdio"]),
    ("pylsp", ["pylsp"]),
)
MAX_REQUEST_BYTES = 4 * 1024 * 1024
FALLBACK_NOTE = (
    "Ordinary OpenCode text search (grep, glob and read) remains available."
)
TOOL_SPECS = (
    {
        "name": "status",
        "description": (
            "Report whether the scoped local Python language server is available "
            "for this workspace. Does not modify files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "diagnostics",
        "description": (
            "Return current local language-server diagnostics for one Python file "
            "inside the scoped workspace, using its current on-disk contents."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Workspace-relative path to a .py or .pyi file",
                }
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "definition",
        "description": (
            "Find the definition of the Python symbol at a 1-based line and "
            "character inside a scoped workspace file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Workspace-relative path to a .py or .pyi file",
                },
                "line": {"type": "integer", "minimum": 1},
                "character": {"type": "integer", "minimum": 1},
            },
            "required": ["path", "line", "character"],
            "additionalProperties": False,
        },
    },
    {
        "name": "references",
        "description": (
            "Find references to the Python symbol at a 1-based line and character "
            "inside the scoped workspace."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Workspace-relative path to a .py or .pyi file",
                },
                "line": {"type": "integer", "minimum": 1},
                "character": {"type": "integer", "minimum": 1},
                "include_declaration": {
                    "type": "boolean",
                    "description": "Include the declaration itself (default true)",
                },
            },
            "required": ["path", "line", "character"],
            "additionalProperties": False,
        },
    },
)
TOOLS_BY_NAME = {spec["name"]: spec for spec in TOOL_SPECS}


class LspError(Exception):
    pass


class ToolError(LspError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class LspRequestError(LspError):
    pass


class ServerUnavailable(LspError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def detect_servers(which=None):
    """Report Python language-server candidates available on PATH."""
    if which is None:
        which = shutil.which
    servers = []
    for name, command in SERVER_CANDIDATES:
        servers.append(
            {
                "name": name,
                "command": list(command),
                "available": which(command[0]) is not None,
            }
        )
    return {
        "pilot": PILOT,
        "extensions": list(PILOT_EXTENSIONS),
        "servers": servers,
        "available": [item["name"] for item in servers if item["available"]],
    }


def resolve_workspace_file(root: Path, value):
    """Resolve one path without allowing traversal, symlink escape or other languages."""
    if not isinstance(value, str) or not value.strip():
        raise ToolError("invalid_path", "Provide a workspace-relative Python file path.")
    root_resolved = Path(root).resolve()
    try:
        candidate = Path(value)
    except (TypeError, ValueError):
        raise ToolError("invalid_path", "Provide a valid workspace-relative Python file path.")
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise ToolError("file_not_found", "The requested workspace file does not exist.")
    except ValueError:
        raise ToolError("invalid_path", "Provide a valid workspace-relative Python file path.")
    except OSError:
        raise ToolError("file_not_found", "The requested workspace file could not be resolved.")
    if not resolved.is_relative_to(root_resolved):
        raise ToolError(
            "path_outside_workspace",
            "Only files inside the scoped workspace are available.",
        )
    if resolved.suffix not in PILOT_EXTENSIONS:
        raise ToolError(
            "unsupported_language",
            "The Python pilot accepts only .py and .pyi files.",
        )
    if not resolved.is_file():
        raise ToolError("file_not_found", "The requested workspace entry is not a regular file.")
    return resolved, resolved.relative_to(root_resolved).as_posix()


def _safe_command(command):
    result = []
    for index, part in enumerate(command or []):
        if index == 0 or "/" in part or "\\" in part:
            result.append(Path(part).name)
        else:
            result.append(part)
    return result


def _server_environment():
    env = {}
    for key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT"):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    return env


class LspBridge:
    """Minimal LSP stdio client exposing diagnostics, definition and references."""

    def __init__(self, root: Path, command=None, *, timeout: float = 10.0):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError("Workspace root must be an existing directory")
        self.command = list(command) if command else []
        self.timeout = float(timeout)
        self.lock = threading.RLock()
        self.proc = None
        self.queue = queue.Queue()
        self.reader = None
        self.sequence = 0
        self.next_id = 0
        self.documents = {}
        self.diagnostics = {}
        self.failure = None
        self.initialized = False
        self.capabilities = {}

    def _mark_failure(self, reason, detail, *, terminate=False):
        if self.failure is None:
            self.failure = (reason, detail)
        if terminate:
            self._terminate_process()

    def _terminate_process(self):
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
        except OSError:
            pass

    def _exit_detail(self, prefix):
        detail = prefix
        code = None
        if self.proc is not None:
            try:
                code = self.proc.poll()
                if code is None:
                    code = self.proc.wait(timeout=0.2)
            except (subprocess.TimeoutExpired, OSError):
                code = self.proc.poll()
        if code is not None:
            detail += f" (status {code})"
        return detail

    def _send_message(self, payload):
        if self.proc is None:
            detail = "The local language server is not running."
            self._mark_failure("language_server_failed", detail)
            raise ServerUnavailable("language_server_failed", detail)
        if self.proc.poll() is not None:
            detail = self._exit_detail(
                "The local language server exited unexpectedly"
            )
            self._mark_failure("language_server_failed", detail, terminate=True)
            raise ServerUnavailable("language_server_failed", detail)
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        try:
            self.proc.stdin.write(header + body)
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            detail = self._exit_detail(
                "The local language server closed its input unexpectedly"
            )
            self._mark_failure(
                "language_server_failed",
                detail,
                terminate=True,
            )
            raise ServerUnavailable(
                "language_server_failed",
                detail,
            )

    def _send_notification(self, method, params):
        self._send_message({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method, params, *, timeout=None):
        self.next_id += 1
        request_id = self.next_id
        self._send_message(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        return self._wait_response(request_id, deadline)

    def _reader_loop(self, stream):
        try:
            while True:
                headers = {}
                while True:
                    line = stream.readline()
                    if not line:
                        return
                    if line in (b"\r\n", b"\n"):
                        break
                    key, _, value = line.decode("ascii", "replace").partition(":")
                    headers[key.strip().lower()] = value.strip()
                length_text = headers.get("content-length")
                if not length_text:
                    continue
                try:
                    length = int(length_text)
                except ValueError:
                    return
                if length <= 0 or length > MAX_REQUEST_BYTES:
                    return
                body = bytearray()
                while len(body) < length:
                    chunk = stream.read(length - len(body))
                    if not chunk:
                        return
                    body.extend(chunk)
                try:
                    message = json.loads(bytes(body).decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if isinstance(message, dict):
                    self.queue.put(message)
        finally:
            self.queue.put(None)

    def _ensure_started(self):
        if self.failure is not None:
            raise ServerUnavailable(*self.failure)
        if self.proc is not None:
            code = self.proc.poll()
            if code is None and self.initialized:
                return
            if code is not None:
                detail = self._exit_detail(
                    "The local language server exited unexpectedly"
                )
                self._mark_failure("language_server_failed", detail)
                raise ServerUnavailable("language_server_failed", detail)
        if not self.command:
            detail = (
                "No local Python language server was configured or detected on PATH. "
                "Install basedpyright, pyright or pylsp, or pass --server-command."
            )
            self._mark_failure("language_server_missing", detail)
            raise ServerUnavailable("language_server_missing", detail)
        if self.proc is not None:
            self._terminate_process()
            self.proc = None
        try:
            self.proc = subprocess.Popen(
                self.command,
                cwd=self.root,
                env=_server_environment(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            detail = "The configured local language server executable was not found."
            self._mark_failure("language_server_missing", detail)
            raise ServerUnavailable("language_server_missing", detail)
        except OSError:
            detail = "The configured local language server could not be started."
            self._mark_failure("language_server_failed", detail)
            raise ServerUnavailable("language_server_failed", detail)
        self.reader = threading.Thread(
            target=self._reader_loop, args=(self.proc.stdout,), daemon=True
        )
        self.reader.start()
        root_uri = self.root.as_uri()
        try:
            result = self._request(
                "initialize",
                {
                    "processId": os.getpid(),
                    "rootUri": root_uri,
                    "rootPath": str(self.root),
                    "workspaceFolders": [{"uri": root_uri, "name": self.root.name}],
                    "clientInfo": {"name": "opencode-stack-lsp", "version": "1"},
                    "capabilities": {
                        "textDocument": {
                            "synchronization": {"didSave": False},
                            "publishDiagnostics": {"relatedInformation": False},
                            "definition": {"linkSupport": True},
                            "references": {},
                        }
                    },
                },
                timeout=max(self.timeout, 5.0),
            )
            self.capabilities = (
                result.get("capabilities", {}) if isinstance(result, dict) else {}
            )
            self._send_notification("initialized", {})
            self.initialized = True
        except LspRequestError as exc:
            detail = str(exc)
            self._mark_failure("language_server_failed", detail, terminate=True)
            raise ServerUnavailable("language_server_failed", detail)
        except ServerUnavailable as exc:
            if self.failure is None:
                self._mark_failure(exc.reason, str(exc))
            self._terminate_process()
            raise

    def _next_message(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = "Timed out waiting for the local language server."
            self._mark_failure("language_server_timeout", detail, terminate=True)
            raise ServerUnavailable("language_server_timeout", detail)
        try:
            message = self.queue.get(timeout=remaining)
        except queue.Empty:
            detail = "Timed out waiting for the local language server."
            self._mark_failure("language_server_timeout", detail, terminate=True)
            raise ServerUnavailable("language_server_timeout", detail)
        if message is None:
            code = None
            if self.proc is not None:
                try:
                    code = self.proc.poll()
                    if code is None:
                        code = self.proc.wait(timeout=0.2)
                except (subprocess.TimeoutExpired, OSError):
                    code = self.proc.poll()
            detail = "The local language server exited unexpectedly"
            if code is not None:
                detail += f" with status {code}"
            detail += "."
            self._mark_failure("language_server_failed", detail, terminate=True)
            raise ServerUnavailable("language_server_failed", detail)
        return message

    def _continue_incoming(self, message):
        method = message.get("method")
        if not isinstance(method, str):
            return False
        if "id" in message:
            self._answer_server_request(message)
        else:
            self._handle_notification(message)
        return True

    def _drain_incoming(self):
        while True:
            try:
                message = self.queue.get_nowait()
            except queue.Empty:
                return
            if message is None:
                self.queue.put(None)
                return
            self._continue_incoming(message)

    def _answer_server_request(self, message):
        method = message["method"]
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        response = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "workspace/configuration":
            items = params.get("items")
            count = len(items) if isinstance(items, list) else 0
            response["result"] = [{} for _ in range(count)]
        elif method == "workspace/workspaceFolders":
            response["result"] = [
                {"uri": self.root.as_uri(), "name": self.root.name}
            ]
        elif method in (
            "client/registerCapability",
            "client/unregisterCapability",
            "window/workDoneProgress/create",
        ):
            response["result"] = None
        elif method == "workspace/applyEdit":
            response["result"] = {"applied": False}
        else:
            response["error"] = {
                "code": -32601,
                "message": "Unsupported server request in the read-only LSP bridge",
            }
        try:
            self._send_message(response)
        except ServerUnavailable:
            pass

    def _handle_notification(self, message):
        if message.get("method") != "textDocument/publishDiagnostics":
            return
        params = message.get("params")
        if not isinstance(params, dict):
            return
        uri = params.get("uri")
        if not isinstance(uri, str):
            return
        items = params.get("diagnostics")
        if not isinstance(items, list):
            items = []
        version = params.get("version")
        if type(version) is not int:
            version = None
        stored = self.diagnostics.get(uri)
        stored_version = stored.get("version") if stored is not None else None
        if (
            version is not None
            and isinstance(stored_version, int)
            and version < stored_version
        ):
            return
        self.sequence += 1
        self.diagnostics[uri] = {
            "diagnostics": items,
            "version": version,
            "seq": self.sequence,
        }

    def _wait_response(self, request_id, deadline):
        while True:
            message = self._next_message(deadline)
            if self._continue_incoming(message):
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                error = message.get("error")
                detail = error.get("message") if isinstance(error, dict) else str(error)
                raise LspRequestError(
                    f"Language server rejected the request: {str(detail)[:300]}"
                )
            return message.get("result")

    def _wait_diagnostics(self, uri, version, start_seq, deadline):
        while True:
            stored = self.diagnostics.get(uri)
            if stored is not None:
                stored_version = stored.get("version")
                if stored_version is None:
                    if stored["seq"] > start_seq:
                        return stored
                elif stored_version >= version:
                    return stored
            message = self._next_message(deadline)
            if self._continue_incoming(message):
                continue

    def _sync_document(self, path: Path):
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            raise ToolError(
                "file_unreadable",
                "The workspace file could not be read as UTF-8 text.",
            )
        uri = path.resolve().as_uri()
        self._drain_incoming()
        previous = self.documents.get(uri)
        start_seq = self.sequence
        if previous is None:
            version = 1
            self._send_notification(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": PILOT,
                        "version": version,
                        "text": text,
                    }
                },
            )
            self.documents[uri] = {
                "version": version,
                "text": text,
                "synced_seq": start_seq,
            }
            return uri, version, True, start_seq
        if previous["text"] != text:
            version = previous["version"] + 1
            self._send_notification(
                "textDocument/didChange",
                {
                    "textDocument": {"uri": uri, "version": version},
                    "contentChanges": [{"text": text}],
                },
            )
            self.documents[uri] = {
                "version": version,
                "text": text,
                "synced_seq": start_seq,
            }
            return uri, version, True, start_seq
        return (
            uri,
            previous["version"],
            False,
            previous.get("synced_seq", start_seq),
        )

    def _normalize_diagnostics(self, items):
        normalized = []
        for item in items:
            if not isinstance(item, dict):
                continue
            span = item.get("range")
            if not isinstance(span, dict):
                span = {}
            start = span.get("start")
            if not isinstance(start, dict):
                start = {}
            end = span.get("end")
            if not isinstance(end, dict):
                end = start
            try:
                line = int(start.get("line", 0)) + 1
                character = int(start.get("character", 0)) + 1
                end_line = int(end.get("line", start.get("line", 0))) + 1
                end_character = int(end.get("character", start.get("character", 0))) + 1
            except (TypeError, ValueError):
                continue
            record = {
                "line": max(line, 1),
                "character": max(character, 1),
                "end_line": max(end_line, 1),
                "end_character": max(end_character, 1),
                "message": str(item.get("message", "")),
            }
            if isinstance(item.get("severity"), int):
                record["severity"] = item["severity"]
            if item.get("source"):
                record["source"] = str(item["source"])[:200]
            if item.get("code") is not None:
                record["code"] = str(item["code"])[:100]
            normalized.append(record)
        return normalized

    def _path_record(self, uri):
        parsed = urlsplit(uri)
        if parsed.scheme != "file":
            return {"uri": uri}, False
        try:
            resolved = Path(unquote(parsed.path)).resolve()
            relative = resolved.relative_to(self.root)
            return {"path": relative.as_posix()}, True
        except (OSError, ValueError):
            return {"outside_workspace": True, "name": Path(unquote(parsed.path)).name}, False

    def _normalize_locations(self, result):
        if result is None:
            return []
        items = result if isinstance(result, list) else [result]
        locations = []
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("uri"), str):
                uri = item["uri"]
                span = item.get("range")
            elif isinstance(item.get("targetUri"), str):
                uri = item["targetUri"]
                span = item.get("targetSelectionRange") or item.get("targetRange")
            else:
                continue
            if not isinstance(span, dict):
                span = {}
            start = span.get("start")
            if not isinstance(start, dict):
                start = {}
            try:
                line = int(start.get("line", 0)) + 1
                character = int(start.get("character", 0)) + 1
            except (TypeError, ValueError):
                continue
            location, _ = self._path_record(uri)
            location.update({"line": max(line, 1), "character": max(character, 1)})
            key = (
                location.get("path"),
                location.get("name"),
                location["line"],
                location["character"],
            )
            if key in seen:
                continue
            seen.add(key)
            locations.append(location)
        locations.sort(
            key=lambda item: (
                item.get("path") or item.get("name") or "",
                item["line"],
                item["character"],
            )
        )
        return locations

    def _position_args(self, args, *, allow_declaration=False):
        allowed = {"path", "line", "character"}
        if allow_declaration:
            allowed.add("include_declaration")
        unexpected = set(args) - allowed
        if unexpected:
            raise ToolError(
                "invalid_arguments",
                "Unexpected argument: " + ", ".join(sorted(map(str, unexpected))),
            )
        path, relative = resolve_workspace_file(self.root, args.get("path"))
        line = args.get("line")
        character = args.get("character")
        if type(line) is not int or line < 1 or type(character) is not int or character < 1:
            raise ToolError(
                "invalid_position",
                "Provide 1-based integer line and character positions.",
            )
        include_declaration = args.get("include_declaration", True)
        if type(include_declaration) is not bool:
            raise ToolError(
                "invalid_arguments", "include_declaration must be a boolean."
            )
        return path, relative, line - 1, character - 1, include_declaration

    def status(self):
        with self.lock:
            base = {
                "language": PILOT,
                "extensions": list(PILOT_EXTENSIONS),
                "fallback": FALLBACK_NOTE,
                "detected": detect_servers()["available"],
            }
            try:
                self._ensure_started()
            except ServerUnavailable as exc:
                return {
                    **base,
                    "status": "unavailable",
                    "reason": exc.reason,
                    "message": str(exc),
                }
            return {
                **base,
                "status": "ready",
                "server": {"command": _safe_command(self.command)},
                "capabilities": {
                    "diagnostics": True,
                    "definition": bool(
                        self.capabilities.get("definitionProvider", False)
                    ),
                    "references": bool(
                        self.capabilities.get("referencesProvider", False)
                    ),
                },
            }

    def diagnostics_for(self, path: Path, relative: str):
        uri, version, _changed, start_seq = self._sync_document(path)
        deadline = time.monotonic() + self.timeout
        stored = self._wait_diagnostics(uri, version, start_seq, deadline)
        diagnostics = self._normalize_diagnostics(stored["diagnostics"])
        return {
            "status": "ok",
            "path": relative,
            "diagnostics": diagnostics,
            "count": len(diagnostics),
            "clear": len(diagnostics) == 0,
        }

    def definition_at(self, path: Path, relative: str, line: int, character: int):
        uri, _version, _changed, _start_seq = self._sync_document(path)
        result = self._request(
            "textDocument/definition",
            {
                "textDocument": {"uri": uri},
                "position": {"line": line, "character": character},
            },
        )
        locations = self._normalize_locations(result)
        return {
            "status": "ok",
            "path": relative,
            "definitions": locations,
            "count": len(locations),
        }

    def references_at(
        self,
        path: Path,
        relative: str,
        line: int,
        character: int,
        include_declaration: bool,
    ):
        uri, _version, _changed, _start_seq = self._sync_document(path)
        result = self._request(
            "textDocument/references",
            {
                "textDocument": {"uri": uri},
                "position": {"line": line, "character": character},
                "context": {"includeDeclaration": include_declaration},
            },
        )
        locations = self._normalize_locations(result)
        return {
            "status": "ok",
            "path": relative,
            "references": locations,
            "count": len(locations),
        }

    def call_tool(self, name, args):
        if name not in TOOLS_BY_NAME:
            return {
                "status": "error",
                "reason": "unknown_tool",
                "message": "Unknown LSP tool.",
                "fallback": FALLBACK_NOTE,
            }
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return {
                "status": "error",
                "reason": "invalid_arguments",
                "message": "Tool arguments must be an object.",
                "fallback": FALLBACK_NOTE,
            }
        try:
            with self.lock:
                if name == "status":
                    if args:
                        raise ToolError(
                            "invalid_arguments", "status does not accept arguments."
                        )
                    return self.status()
                if name == "diagnostics":
                    if set(args) != {"path"}:
                        raise ToolError(
                            "invalid_arguments",
                            "diagnostics requires only a path argument.",
                        )
                    path, relative = resolve_workspace_file(self.root, args.get("path"))
                    self._ensure_started()
                    try:
                        return self.diagnostics_for(path, relative)
                    except ServerUnavailable as exc:
                        return self._unavailable(exc)
                    except LspRequestError as exc:
                        return self._request_error(exc)
                if name == "definition":
                    path, relative, line, character, _ = self._position_args(args)
                    self._ensure_started()
                    try:
                        return self.definition_at(path, relative, line, character)
                    except ServerUnavailable as exc:
                        return self._unavailable(exc)
                    except LspRequestError as exc:
                        return self._request_error(exc)
                if name == "references":
                    path, relative, line, character, include = self._position_args(
                        args, allow_declaration=True
                    )
                    self._ensure_started()
                    try:
                        return self.references_at(
                            path, relative, line, character, include
                        )
                    except ServerUnavailable as exc:
                        return self._unavailable(exc)
                    except LspRequestError as exc:
                        return self._request_error(exc)
        except ToolError as exc:
            return {
                "status": "error",
                "reason": exc.reason,
                "message": str(exc),
                "fallback": FALLBACK_NOTE,
            }
        except ServerUnavailable as exc:
            return self._unavailable(exc)
        return {
            "status": "error",
            "reason": "unknown_tool",
            "message": "Unknown LSP tool.",
            "fallback": FALLBACK_NOTE,
        }

    def _unavailable(self, exc):
        return {
            "status": "unavailable",
            "reason": exc.reason,
            "message": str(exc),
            "language": PILOT,
            "fallback": FALLBACK_NOTE,
        }

    def _request_error(self, exc):
        return {
            "status": "error",
            "reason": "language_server_request_failed",
            "message": str(exc),
            "language": PILOT,
            "fallback": FALLBACK_NOTE,
        }

    def close(self):
        with self.lock:
            proc = self.proc
            if proc is not None and proc.poll() is None and self.initialized:
                try:
                    self._request("shutdown", None, timeout=1.0)
                    self._send_notification("exit", None)
                except (LspError, OSError, ValueError):
                    pass
            self._terminate_process()
            for stream in (
                getattr(proc, "stdin", None),
                getattr(proc, "stdout", None),
            ):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
            reader = self.reader
            if reader is not None and reader.is_alive():
                reader.join(timeout=0.5)
            self.proc = None
            self.initialized = False
            self.documents = {}
            self.diagnostics = {}
            self.queue = queue.Queue()


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _McpHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_empty(self, status, extra=None):
        try:
            self.send_response(status)
            if extra:
                for key, value in extra.items():
                    self.send_header(key, value)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self._send_empty(405, {"Allow": "POST"})

    def do_POST(self):
        if urlsplit(self.path).path != "/mcp":
            self._send_empty(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_REQUEST_BYTES:
            self._send_json(
                413,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid request size"},
                },
            )
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Invalid JSON"},
                },
            )
            return
        if not isinstance(data, dict):
            self._send_json(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid request"},
                },
            )
            return
        if "id" not in data:
            self._send_empty(202)
            return
        request_id = data.get("id")
        method = data.get("method")
        params = data.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            version = params.get("protocolVersion")
            result = {
                "protocolVersion": version if isinstance(version, str) else "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "lsp", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": list(TOOL_SPECS)}
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(name, str) or name not in TOOLS_BY_NAME:
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32602, "message": "Unknown LSP tool"},
                    },
                )
                return
            if not isinstance(arguments, dict):
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32602, "message": "Invalid tool arguments"},
                    },
                )
                return
            outcome = self.server.bridge.call_tool(name, arguments)
            text = json.dumps(outcome, sort_keys=True)
            result = {"content": [{"type": "text", "text": text}]}
        elif method == "ping":
            result = {}
        else:
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": "Method not found"},
                },
            )
            return
        self._send_json(200, {"jsonrpc": "2.0", "id": request_id, "result": result})


@contextmanager
def running_server(bridge: LspBridge, host="127.0.0.1", port=0):
    """Serve one bridge over loopback HTTP MCP for the life of the context."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("The LSP MCP bridge only binds a loopback address")
    httpd = _LoopbackServer((host, port), _McpHandler)
    httpd.bridge = bridge
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    actual_host = "127.0.0.1" if host == "localhost" else host
    if ":" in actual_host:
        actual_host = f"[{actual_host}]"
    url = f"http://{actual_host}:{httpd.server_port}/mcp"
    try:
        yield url
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)
        bridge.close()


def _resolve_command(value):
    if value:
        command = shlex.split(value)
        if not command:
            raise ValueError("Empty --server-command")
        return command
    for name, command in SERVER_CANDIDATES:
        if shutil.which(command[0]):
            return list(command)
    return []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)

    detect = subparsers.add_parser(
        "detect", help="Report Python language servers available on PATH"
    )
    detect.add_argument(
        "--require",
        action="store_true",
        help="Exit 1 when no supported Python language server is found",
    )

    serve = subparsers.add_parser(
        "serve", help="Run the read-only loopback MCP server for one workspace"
    )
    serve.add_argument("--root", type=Path, required=True)
    serve.add_argument("--port", type=int, default=4488)
    serve.add_argument(
        "--server-command",
        help="Override the language server command, for example 'pyright-langserver --stdio'",
    )
    serve.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Language server request timeout in seconds",
    )
    args = parser.parse_args(argv)

    if args.action == "detect":
        report = detect_servers()
        print(json.dumps(report, indent=2, sort_keys=True))
        if args.require and not report["available"]:
            return 1
        return 0

    try:
        command = _resolve_command(args.server_command)
        bridge = LspBridge(args.root, command, timeout=args.timeout)
        with running_server(bridge, host="127.0.0.1", port=args.port) as url:
            state = bridge.status()
            print(
                json.dumps(
                    {
                        "url": url,
                        "root": str(Path(args.root).resolve()),
                        "language": PILOT,
                        "server": state.get("server", {}),
                        "detected": state.get("detected", []),
                        "state": state["status"],
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
            try:
                while True:
                    time.sleep(1.0)
            except KeyboardInterrupt:
                pass
    except (OSError, ValueError) as exc:
        print(f"LSP bridge failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
