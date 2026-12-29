"""Focused checks for the scoped local Python LSP bridge.

The language server used here is a local deterministic fixture. It speaks real
LSP stdio framing and exercises diagnostics, definitions, references, document
changes and failure paths without requiring an installed Python server.
"""

from contextlib import redirect_stdout
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lsp
from tooling_changes import affects_cli


FIXTURE_LSP = r'''#!/usr/bin/env python3
"""Deterministic Python language-server fixture over LSP stdio."""
import ast
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

OMIT_VERSION = "--omit-version" in sys.argv
DEFER_CHANGE_DIAGNOSTICS = "--defer-change-diagnostics" in sys.argv
PUBLISH_AFTER_NAVIGATION = "--publish-after-navigation" in sys.argv
REPLAY_STALE_DIAGNOSTICS = "--replay-stale-diagnostics" in sys.argv
SKIP_DIAGNOSTICS = "--skip-diagnostics" in sys.argv
REJECT_INITIALIZE = "--reject-initialize" in sys.argv
OMIT_CAPABILITIES = "--omit-capabilities" in sys.argv
FALSE_CAPABILITIES = "--false-capabilities" in sys.argv
ROOT = Path(os.getcwd()).resolve()
DOCUMENTS = {}
PENDING_PUBLISH = []
PUBLISHED = {}
OUT = sys.stdout.buffer


def send(message):
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    OUT.write(b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body)
    OUT.flush()


def receive():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        key, _, value = line.decode("ascii", "replace").partition(":")
        headers[key.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    if length <= 0:
        return None
    body = bytearray()
    while len(body) < length:
        chunk = sys.stdin.buffer.read(length - len(body))
        if not chunk:
            return None
        body.extend(chunk)
    return json.loads(bytes(body).decode("utf-8"))


def uri_path(uri):
    parsed = urlsplit(uri)
    if parsed.scheme == "file":
        return Path(unquote(parsed.path)).resolve()
    return (ROOT / uri).resolve()


def path_uri(path):
    return Path(path).resolve().as_uri()


def publish(uri, text, version):
    if SKIP_DIAGNOSTICS:
        return
    diagnostics = []
    try:
        ast.parse(text)
    except SyntaxError as exc:
        line = max((exc.lineno or 1) - 1, 0)
        character = max((exc.offset or 1) - 1, 0)
        diagnostics.append({
            "range": {
                "start": {"line": line, "character": character},
                "end": {"line": line, "character": character + 1},
            },
            "severity": 1,
            "source": "fixture",
            "message": "syntax error: " + str(exc.msg),
        })
    params = {"uri": uri, "diagnostics": diagnostics}
    if not OMIT_VERSION:
        params["version"] = version
    if isinstance(version, int):
        PUBLISHED[version] = params
    send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": params})


def python_files():
    return sorted(path for path in ROOT.rglob("*.py") if path.is_file())


def word_at(text, line, character):
    lines = text.splitlines()
    if line < 0 or line >= len(lines) or not lines[line]:
        return None
    row = lines[line]
    position = min(max(character, 0), len(row) - 1)
    valid = lambda index: 0 <= index < len(row) and (row[index].isalnum() or row[index] == "_")
    if not valid(position):
        for candidate in (position - 1, position + 1):
            if valid(candidate):
                position = candidate
                break
        else:
            return None
    start = position
    while start > 0 and valid(start - 1):
        start -= 1
    end = position + 1
    while end < len(row) and valid(end):
        end += 1
    return row[start:end]


def definitions(name):
    locations = []
    for path in python_files():
        try:
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text)
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        lines = text.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if node.name != name:
                continue
            row = lines[node.lineno - 1] if node.lineno - 1 < len(lines) else ""
            character = row.find(name, max(node.col_offset, 0))
            if character < 0:
                character = node.col_offset
            locations.append((path, node.lineno - 1, character))
    return locations


def references(name, include_declaration):
    declarations = {
        (str(path.resolve()), line, character)
        for path, line, character in definitions(name)
    }
    locations = []
    pattern = re.compile(r"\b" + re.escape(name) + r"\b")
    for path in python_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for match in pattern.finditer(text):
            line = text.count("\n", 0, match.start())
            start = text.rfind("\n", 0, match.start()) + 1
            character = match.start() - start
            key = (str(path.resolve()), line, character)
            if not include_declaration and key in declarations:
                continue
            locations.append((path, line, character))
    locations.sort(key=lambda item: (str(item[0]), item[1], item[2]))
    return locations


def as_location(path, line, character, length):
    return {
        "uri": path_uri(path),
        "range": {
            "start": {"line": line, "character": character},
            "end": {"line": line, "character": character + length},
        },
    }


def document_text(uri):
    if uri in DOCUMENTS:
        return DOCUMENTS[uri]["text"]
    try:
        return uri_path(uri).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def handle_request(method, params):
    if method == "initialize":
        capabilities = {"textDocumentSync": 1}
        if not OMIT_CAPABILITIES:
            capabilities["definitionProvider"] = not FALSE_CAPABILITIES
            capabilities["referencesProvider"] = not FALSE_CAPABILITIES
        return {
            "capabilities": capabilities,
            "serverInfo": {"name": "fixture-python", "version": "1"},
        }
    if method == "shutdown":
        return None
    if method == "textDocument/definition":
        uri = params["textDocument"]["uri"]
        position = params["position"]
        name = word_at(document_text(uri), position["line"], position["character"])
        if not name:
            return []
        return [as_location(path, line, character, len(name))
                for path, line, character in definitions(name)]
    if method == "textDocument/references":
        uri = params["textDocument"]["uri"]
        position = params["position"]
        name = word_at(document_text(uri), position["line"], position["character"])
        if not name:
            return []
        include = bool(params.get("context", {}).get("includeDeclaration", True))
        return [as_location(path, line, character, len(name))
                for path, line, character in references(name, include)]
    return None


def main():
    while True:
        message = receive()
        if message is None:
            return
        method = message.get("method")
        params = message.get("params") or {}
        if method == "exit":
            return
        if method == "initialized":
            continue
        if method == "textDocument/didOpen":
            document = params["textDocument"]
            DOCUMENTS[document["uri"]] = {
                "text": document["text"],
                "version": document.get("version", 1),
            }
            publish(document["uri"], document["text"], document.get("version", 1))
            continue
        if method == "textDocument/didChange":
            uri = params["textDocument"]["uri"]
            version = params["textDocument"]["version"]
            changes = params.get("contentChanges") or []
            if changes:
                text = changes[-1].get("text", "")
                DOCUMENTS[uri] = {"text": text, "version": version}
                if DEFER_CHANGE_DIAGNOSTICS:
                    PENDING_PUBLISH.append((uri, text, version))
                else:
                    publish(uri, text, version)
            continue
        if method == "textDocument/didClose":
            DOCUMENTS.pop(params.get("textDocument", {}).get("uri"), None)
            continue
        if method == "initialize" and REJECT_INITIALIZE:
            if "id" in message:
                send({
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {
                        "code": -32603,
                        "message": "fixture initialize rejected",
                    },
                })
            continue
        result = handle_request(method, params)
        if "id" in message:
            navigation = method in (
                "textDocument/definition",
                "textDocument/references",
            )
            if navigation and REPLAY_STALE_DIAGNOSTICS:
                versions = sorted(
                    version for version in PUBLISHED if isinstance(version, int)
                )
                if versions:
                    send({
                        "jsonrpc": "2.0",
                        "method": "textDocument/publishDiagnostics",
                        "params": PUBLISHED[versions[0]],
                    })
            send({"jsonrpc": "2.0", "id": message["id"], "result": result})
            if navigation and PUBLISH_AFTER_NAVIGATION:
                uri = params.get("textDocument", {}).get("uri")
                document = DOCUMENTS.get(uri)
                if document is not None:
                    publish(uri, document["text"], document["version"])
            while PENDING_PUBLISH:
                uri, text, version = PENDING_PUBLISH.pop(0)
                publish(uri, text, version)


if __name__ == "__main__":
    main()
'''


BROKEN_APP = "from library import helper\n\ndef run():\n    return helper(1))\n"
GOOD_APP = "from library import helper\n\ndef run():\n    return helper(1)\n"
LIBRARY = "def helper(value):\n    return value\n"


def write_fixture_server(path: Path, *, omit_version: bool = False, flags=()):
    script = Path(path)
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(FIXTURE_LSP, encoding="utf-8")
    command = [sys.executable, "-u", str(script)]
    if omit_version:
        command.append("--omit-version")
    command.extend(flags)
    return command


def fixture_workspace(base: Path):
    root = base / "workspace"
    root.mkdir()
    (root / "app.py").write_text(BROKEN_APP, encoding="utf-8")
    (root / "library.py").write_text(LIBRARY, encoding="utf-8")
    (root / "notes.txt").write_text("ordinary text\n", encoding="utf-8")
    (base / "outside.py").write_text("outside = True\n", encoding="utf-8")
    command = write_fixture_server(base / "tools" / "fixture_lsp.py")
    return root, command


def post_mcp(port, payload, *, path="/mcp", method="POST", timeout=3):
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        body = None if payload is None else json.dumps(payload)
        connection.request(method, path, body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        raw = response.read()
        if not raw:
            return response.status, None
        try:
            return response.status, json.loads(raw)
        except ValueError:
            return response.status, raw
    finally:
        connection.close()


def mcp_rpc(port, request_id, method, params=None, *, notify=False, timeout=3):
    payload = {"jsonrpc": "2.0", "method": method}
    if not notify:
        payload["id"] = request_id
    if params is not None:
        payload["params"] = params
    return post_mcp(port, payload, timeout=timeout)


class ToolingSelectionTests(unittest.TestCase):
    def test_lsp_paths_select_cli_regressions(self):
        self.assertTrue(affects_cli("gateway/lsp.py"))
        self.assertTrue(affects_cli("gateway/test_lsp.py"))
        self.assertTrue(affects_cli("gateway/opencode/test_lsp_integration.py"))
        self.assertTrue(affects_cli("gateway/opencode/test_lsp_live.py"))
        self.assertFalse(affects_cli("docs/lsp.md"))


class WorkspacePathTests(unittest.TestCase):
    def test_paths_are_scoped_to_python_files_in_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, _ = fixture_workspace(base)
            path, relative = lsp.resolve_workspace_file(root, "app.py")
            self.assertEqual(relative, "app.py")
            self.assertTrue(path.is_absolute())
            os.symlink(base / "outside.py", root / "link.py")
            cases = (
                (None, "invalid_path"),
                ("", "invalid_path"),
                ("../outside.py", "path_outside_workspace"),
                (str(base / "outside.py"), "path_outside_workspace"),
                ("link.py", "path_outside_workspace"),
                ("notes.txt", "unsupported_language"),
                ("missing.py", "file_not_found"),
            )
            for value, reason in cases:
                with self.subTest(value=value):
                    with self.assertRaises(lsp.ToolError) as caught:
                        lsp.resolve_workspace_file(root, value)
                    self.assertEqual(caught.exception.reason, reason)


class BridgeTests(unittest.TestCase):
    def test_diagnostics_definition_references_and_clear(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, command = fixture_workspace(base)
            bridge = lsp.LspBridge(root, command, timeout=5)
            try:
                status = bridge.call_tool("status", {})
                self.assertEqual(status["status"], "ready", status)
                self.assertEqual(status["language"], "python")
                self.assertTrue(status["capabilities"]["definition"])
                self.assertTrue(status["capabilities"]["references"])
                self.assertTrue(status["capabilities"]["diagnostics"])

                diagnostic = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(diagnostic["status"], "ok", diagnostic)
                self.assertEqual(diagnostic["path"], "app.py")
                self.assertEqual(diagnostic["count"], 1, diagnostic)
                self.assertFalse(diagnostic["clear"])
                item = diagnostic["diagnostics"][0]
                self.assertEqual(item["line"], 4)
                self.assertIn("syntax error", item["message"])

                definition = bridge.call_tool(
                    "definition", {"path": "app.py", "line": 4, "character": 14}
                )
                self.assertEqual(definition["status"], "ok", definition)
                self.assertGreaterEqual(definition["count"], 1)
                self.assertEqual(definition["definitions"][0]["path"], "library.py")
                self.assertEqual(definition["definitions"][0]["line"], 1)

                references = bridge.call_tool(
                    "references", {"path": "app.py", "line": 4, "character": 14}
                )
                self.assertEqual(references["status"], "ok", references)
                paths = {item.get("path") for item in references["references"]}
                self.assertEqual(paths, {"app.py", "library.py"})
                self.assertGreaterEqual(references["count"], 3)

                without_declaration = bridge.call_tool(
                    "references",
                    {
                        "path": "app.py",
                        "line": 4,
                        "character": 14,
                        "include_declaration": False,
                    },
                )
                self.assertEqual(without_declaration["count"], 2, without_declaration)
                self.assertEqual(
                    {item.get("path") for item in without_declaration["references"]},
                    {"app.py"},
                )

                (root / "app.py").write_text(GOOD_APP, encoding="utf-8")
                cleared = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(cleared["status"], "ok", cleared)
                self.assertEqual(cleared["count"], 0)
                self.assertTrue(cleared["clear"])

                unchanged = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(unchanged["count"], 0)
                self.assertTrue(unchanged["clear"])

                no_symbol = bridge.call_tool(
                    "definition", {"path": "app.py", "line": 4, "character": 4}
                )
                self.assertEqual(no_symbol["status"], "ok")
                self.assertEqual(no_symbol["count"], 0)
            finally:
                bridge.close()

    def test_unversioned_diagnostics_use_notification_sequence(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, _ = fixture_workspace(base)
            command = write_fixture_server(
                base / "tools" / "fixture_lsp_unversioned.py", omit_version=True
            )
            bridge = lsp.LspBridge(root, command, timeout=5)
            try:
                broken = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(broken["count"], 1, broken)
                (root / "app.py").write_text(GOOD_APP, encoding="utf-8")
                cleared = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(cleared["count"], 0, cleared)
                self.assertTrue(cleared["clear"])
            finally:
                bridge.close()

    def test_unversioned_navigation_sync_refreshes_queued_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, _ = fixture_workspace(base)
            command = write_fixture_server(
                base / "tools" / "fixture_lsp.py",
                omit_version=True,
                flags=["--defer-change-diagnostics"],
            )
            bridge = lsp.LspBridge(root, command, timeout=5)
            try:
                broken = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(broken["count"], 1, broken)
                (root / "app.py").write_text(GOOD_APP, encoding="utf-8")
                navigated = bridge.call_tool(
                    "definition", {"path": "app.py", "line": 4, "character": 14}
                )
                self.assertEqual(navigated["status"], "ok", navigated)
                cleared = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(cleared["status"], "ok", cleared)
                self.assertEqual(cleared["count"], 0, cleared)
                self.assertTrue(cleared["clear"])
            finally:
                bridge.close()

    def test_unversioned_prechange_notification_is_not_treated_as_fresh(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, _ = fixture_workspace(base)
            command = write_fixture_server(
                base / "tools" / "fixture_lsp.py",
                omit_version=True,
                flags=["--publish-after-navigation"],
            )
            bridge = lsp.LspBridge(root, command, timeout=5)
            try:
                broken = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(broken["count"], 1, broken)
                navigated = bridge.call_tool(
                    "definition", {"path": "app.py", "line": 4, "character": 14}
                )
                self.assertEqual(navigated["status"], "ok", navigated)
                deadline = time.monotonic() + 2
                while bridge.queue.empty() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(bridge.queue.empty())
                (root / "app.py").write_text(GOOD_APP, encoding="utf-8")
                cleared = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(cleared["status"], "ok", cleared)
                self.assertEqual(cleared["count"], 0, cleared)
                self.assertTrue(cleared["clear"])
            finally:
                bridge.close()

    def test_out_of_order_versioned_diagnostics_keep_newer_result(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, _ = fixture_workspace(base)
            command = write_fixture_server(
                base / "tools" / "fixture_lsp.py",
                flags=["--replay-stale-diagnostics"],
            )
            bridge = lsp.LspBridge(root, command, timeout=1)
            try:
                broken = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(broken["count"], 1, broken)
                (root / "app.py").write_text(GOOD_APP, encoding="utf-8")
                cleared = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(cleared["status"], "ok", cleared)
                self.assertEqual(cleared["count"], 0, cleared)
                navigated = bridge.call_tool(
                    "definition", {"path": "app.py", "line": 4, "character": 14}
                )
                self.assertEqual(navigated["status"], "ok", navigated)
                unchanged = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(unchanged["status"], "ok", unchanged)
                self.assertEqual(unchanged["count"], 0, unchanged)
                self.assertTrue(unchanged["clear"])
            finally:
                bridge.close()

    def test_status_reports_only_declared_capabilities(self):
        for flag in ("--omit-capabilities", "--false-capabilities"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                root, _ = fixture_workspace(base)
                command = write_fixture_server(
                    base / "tools" / "fixture_lsp.py", flags=[flag]
                )
                bridge = lsp.LspBridge(root, command, timeout=5)
                try:
                    status = bridge.call_tool("status", {})
                    self.assertEqual(status["status"], "ready", status)
                    self.assertFalse(status["capabilities"]["definition"], status)
                    self.assertFalse(status["capabilities"]["references"], status)
                    self.assertTrue(status["capabilities"]["diagnostics"], status)
                finally:
                    bridge.close()

    def test_argument_and_scope_errors_are_reported_with_fallback_note(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, _ = fixture_workspace(base)
            bridge = lsp.LspBridge(root, [], timeout=1)
            cases = (
                ("status", {"unexpected": True}, "invalid_arguments"),
                ("diagnostics", {"path": "../outside.py"}, "path_outside_workspace"),
                ("diagnostics", {"path": "notes.txt"}, "unsupported_language"),
                ("definition", {"path": "app.py", "line": 0, "character": 1}, "invalid_position"),
                ("definition", {"path": "app.py", "line": 1, "character": 1, "x": 1}, "invalid_arguments"),
                ("missing", {}, "unknown_tool"),
            )
            for name, args, reason in cases:
                with self.subTest(name=name, args=args):
                    outcome = bridge.call_tool(name, args)
                    self.assertEqual(outcome["status"], "error", outcome)
                    self.assertEqual(outcome["reason"], reason, outcome)
                    self.assertIn("grep", outcome["fallback"])
            self.assertEqual(bridge.call_tool("status", {})["reason"], "language_server_missing")

    def test_missing_server_reports_state_and_keeps_fallback_note(self):
        with tempfile.TemporaryDirectory() as temp:
            root = fixture_workspace(Path(temp))[0]
            bridge = lsp.LspBridge(root, [], timeout=1)
            try:
                status = bridge.call_tool("status", {})
                self.assertEqual(status["status"], "unavailable")
                self.assertEqual(status["reason"], "language_server_missing")
                self.assertIn("grep", status["fallback"])
                self.assertIn("glob", status["fallback"])
                self.assertIn("read", status["fallback"])
                diagnostic = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(diagnostic["status"], "unavailable")
                self.assertEqual(diagnostic["reason"], "language_server_missing")
                self.assertIn("grep", diagnostic["fallback"])
                self.assertEqual(bridge.call_tool("status", {})["reason"], "language_server_missing")
            finally:
                bridge.close()

    def test_failing_server_reports_exit_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root = fixture_workspace(Path(temp))[0]
            command = [sys.executable, "-c", "import sys; sys.exit(7)"]
            bridge = lsp.LspBridge(root, command, timeout=2)
            try:
                status = bridge.call_tool("status", {})
                self.assertEqual(status["status"], "unavailable", status)
                self.assertEqual(status["reason"], "language_server_failed")
                self.assertIn("status 7", status["message"])
                definition = bridge.call_tool(
                    "definition", {"path": "app.py", "line": 4, "character": 14}
                )
                self.assertEqual(definition["status"], "unavailable")
                self.assertEqual(definition["reason"], "language_server_failed")
                self.assertIn("grep", definition["fallback"])
            finally:
                bridge.close()

    def test_hung_diagnostics_report_timeout(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, _ = fixture_workspace(base)
            command = write_fixture_server(
                base / "tools" / "fixture_lsp.py",
                flags=["--skip-diagnostics"],
            )
            bridge = lsp.LspBridge(root, command, timeout=0.3)
            try:
                outcome = bridge.call_tool("diagnostics", {"path": "app.py"})
                self.assertEqual(outcome["status"], "unavailable", outcome)
                self.assertEqual(outcome["reason"], "language_server_timeout", outcome)
                self.assertIn("Timed out", outcome["message"])
                self.assertIn("grep", outcome["fallback"])
                followup = bridge.call_tool("status", {})
                self.assertEqual(followup["status"], "unavailable", followup)
                self.assertEqual(followup["reason"], "language_server_timeout")
            finally:
                bridge.close()

    def test_initialize_rejection_reports_request_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, _ = fixture_workspace(base)
            command = write_fixture_server(
                base / "tools" / "fixture_lsp.py",
                flags=["--reject-initialize"],
            )
            bridge = lsp.LspBridge(root, command, timeout=2)
            try:
                status = bridge.call_tool("status", {})
                self.assertEqual(status["status"], "unavailable", status)
                self.assertEqual(status["reason"], "language_server_failed")
                self.assertIn("fixture initialize rejected", status["message"])
                definition = bridge.call_tool(
                    "definition", {"path": "app.py", "line": 4, "character": 14}
                )
                self.assertEqual(definition["status"], "unavailable")
                self.assertEqual(definition["reason"], "language_server_failed")
                self.assertIn("grep", definition["fallback"])
            finally:
                bridge.close()


class LoopbackMcpTests(unittest.TestCase):
    def test_tools_and_unavailable_outcomes_over_loopback_http(self):
        with tempfile.TemporaryDirectory() as temp:
            root = fixture_workspace(Path(temp))[0]
            bridge = lsp.LspBridge(root, [], timeout=1)
            with lsp.running_server(bridge, port=0) as url:
                parsed = urlsplit(url)
                self.assertEqual(parsed.scheme, "http")
                self.assertEqual(parsed.hostname, "127.0.0.1")
                self.assertEqual(parsed.path, "/mcp")
                port = parsed.port
                status, init = mcp_rpc(
                    port,
                    1,
                    "initialize",
                    {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                )
                self.assertEqual(status, 200)
                self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
                status, _ = mcp_rpc(port, None, "notifications/initialized", notify=True)
                self.assertEqual(status, 202)
                status, listing = mcp_rpc(port, 2, "tools/list", {})
                self.assertEqual(status, 200)
                names = {tool["name"] for tool in listing["result"]["tools"]}
                self.assertEqual(names, {"status", "diagnostics", "definition", "references"})
                status, called = mcp_rpc(
                    port, 3, "tools/call", {"name": "status", "arguments": {}}
                )
                self.assertEqual(status, 200)
                outcome = json.loads(called["result"]["content"][0]["text"])
                self.assertEqual(outcome["status"], "unavailable")
                self.assertEqual(outcome["reason"], "language_server_missing")
                self.assertIn("grep", outcome["fallback"])
                status, unknown = mcp_rpc(
                    port, 4, "tools/call", {"name": "ops", "arguments": {}}
                )
                self.assertEqual(status, 200)
                self.assertEqual(unknown["error"]["code"], -32602)
                status, _ = post_mcp(port, None, method="GET")
                self.assertEqual(status, 405)
                status, _ = post_mcp(port, {"jsonrpc": "2.0", "id": 5}, path="/other")
                self.assertEqual(status, 404)


class CommandLineTests(unittest.TestCase):
    def test_detect_reports_candidates_and_honors_require(self):
        with patch.object(lsp.shutil, "which", return_value=None):
            output = io.StringIO()
            with redirect_stdout(output):
                code = lsp.main(["detect", "--require"])
            self.assertEqual(code, 1)
            report = json.loads(output.getvalue())
            self.assertEqual(report["pilot"], "python")
            self.assertEqual(report["available"], [])
        with patch.object(
            lsp.shutil,
            "which",
            side_effect=lambda name: "/bin/" + name if name == "pylsp" else None,
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                code = lsp.main(["detect", "--require"])
            self.assertEqual(code, 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["available"], ["pylsp"])

    def test_serve_command_reports_ready_and_serves_mcp(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root, command = fixture_workspace(base)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(Path(lsp.__file__)),
                    "serve",
                    "--root",
                    str(root),
                    "--port",
                    str(port),
                    "--server-command",
                    shlex.join(command),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 10
                outcome = None
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        stdout, stderr = process.communicate(timeout=2)
                        self.fail(f"serve exited {process.returncode}: {stderr} {stdout}")
                    try:
                        status, called = mcp_rpc(
                            port,
                            1,
                            "tools/call",
                            {"name": "status", "arguments": {}},
                            timeout=1,
                        )
                        if status == 200:
                            outcome = json.loads(called["result"]["content"][0]["text"])
                            break
                    except (OSError, ValueError, KeyError, IndexError):
                        time.sleep(0.1)
                self.assertIsNotNone(outcome, "serve did not become ready")
                self.assertEqual(outcome["status"], "ready", outcome)
                process.terminate()
                stdout, stderr = process.communicate(timeout=5)
                report = json.loads(stdout.splitlines()[0])
                self.assertEqual(report["state"], "ready")
                self.assertEqual(report["language"], "python")
                self.assertEqual(report["url"], f"http://127.0.0.1:{port}/mcp")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
