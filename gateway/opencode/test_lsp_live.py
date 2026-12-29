"""Explicit isolated probe against an installed Python language server.

Unlike ``test_lsp_integration.py``, which uses a deterministic local language
server fixture, this opt-in probe starts a real local language server (for
example ``/opt/anaconda3/bin/pylsp``) in a disposable workspace with a
temporary home. It checks diagnostics, definition, references and clearing
directly through the scoped bridge, and optionally runs the same server through
isolated OpenCode CLI and TUI sessions with a scripted loopback provider.

No installed profile, hosted provider, personal memory or live service is used.
"""

import argparse
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import sys
import tempfile
import threading

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

import lsp
from lsp import LspBridge, running_server
from test_lsp_integration import (
    LspProvider,
    NOTES,
    WORKING_REQUIRED,
    check_version,
    configure_session,
    default_binary,
    extract_outcome,
    latest_record,
    prepare_project,
    reset,
    run_cli,
    run_tui,
)

LIVE_LIBRARY = "def helper(value):\n    return value\n"
LIVE_BROKEN_APP = (
    "from library import helper\n"
    "\n"
    "\n"
    "def run():\n"
    "    return helper(1)\n"
    "\n"
    "\n"
    "def broken():\n"
    "    return missing_name\n"
)
LIVE_GOOD_APP = LIVE_BROKEN_APP.replace("return missing_name", "return 1")
LIVE_PLAN = (
    "lsp_status",
    "lsp_diagnostics",
    "lsp_definition",
    "lsp_references",
    "edit",
    "lsp_diagnostics",
)


def prepare_live_project(base, name):
    root = prepare_project(base, name)
    project = root / "project"
    (project / "app.py").write_text(LIVE_BROKEN_APP, encoding="utf-8")
    (project / "library.py").write_text(LIVE_LIBRARY, encoding="utf-8")
    (project / "notes.txt").write_text(NOTES, encoding="utf-8")
    return root


@contextmanager
def isolated_server_home(root):
    """Give the language server a disposable HOME and temporary directory."""
    temporary = root / "server-tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    updates = {"HOME": str(root / "home"), "TMPDIR": str(temporary)}
    previous = {key: os.environ.get(key) for key in updates}
    os.environ.update(updates)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def resolve_server(value):
    if value:
        command = shlex.split(value)
        if not command:
            raise ValueError("--server-command is empty")
    else:
        command = []
        for _name, candidate in lsp.SERVER_CANDIDATES:
            if shutil.which(candidate[0]):
                command = list(candidate)
                break
        if not command:
            raise ValueError(
                "No Python language server was detected on PATH; "
                "pass --server-command /opt/anaconda3/bin/pylsp"
            )
    executable = command[0]
    if "/" in executable or "\\" in executable:
        candidate = Path(executable).expanduser()
        found = candidate.is_file() and os.access(candidate, os.X_OK)
    else:
        found = shutil.which(executable) is not None
    if not found:
        raise ValueError(f"Language server executable was not found: {executable}")
    return command


class LiveProvider(LspProvider):
    """Scripted provider that exercises the real-server live fixture."""

    def plan(self, mode, tools):
        if mode != "working":
            return super().plan(mode, tools)
        edit_schema = tools.get("edit", {})
        edit_properties = (
            edit_schema.get("properties", {})
            if isinstance(edit_schema, dict)
            else {}
        )
        old_key = "oldString" if "oldString" in edit_properties else "old_string"
        new_key = "newString" if "newString" in edit_properties else "new_string"
        return [
            ("lsp_status", {}),
            ("lsp_diagnostics", {"path": "app.py"}),
            ("lsp_definition", {"path": "app.py", "line": 5, "character": 14}),
            ("lsp_references", {"path": "app.py", "line": 5, "character": 14}),
            (
                "edit",
                {
                    self.path_key(tools, "edit"): "app.py",
                    old_key: "return missing_name",
                    new_key: "return 1",
                },
            ),
            ("lsp_diagnostics", {"path": "app.py"}),
        ]


def assert_bridge(bridge):
    status = bridge.call_tool("status", {})
    assert status["status"] == "ready", status
    assert status["language"] == "python", status
    assert status["capabilities"] == {
        "diagnostics": True,
        "definition": True,
        "references": True,
    }, status

    diagnostic = bridge.call_tool("diagnostics", {"path": "app.py"})
    assert diagnostic["status"] == "ok", diagnostic
    assert diagnostic["count"] >= 1 and diagnostic["clear"] is False, diagnostic
    assert any(
        item["line"] == 9 and "missing_name" in item["message"]
        for item in diagnostic["diagnostics"]
    ), diagnostic

    definition = bridge.call_tool(
        "definition", {"path": "app.py", "line": 5, "character": 14}
    )
    assert definition["status"] == "ok", definition
    assert any(
        location.get("path") == "library.py" and location.get("line") == 1
        for location in definition["definitions"]
    ), definition

    references = bridge.call_tool(
        "references", {"path": "app.py", "line": 5, "character": 14}
    )
    assert references["status"] == "ok", references
    assert {"app.py", "library.py"} <= {
        location.get("path") for location in references["references"]
    }, references

    (bridge.root / "app.py").write_text(LIVE_GOOD_APP, encoding="utf-8")
    cleared = bridge.call_tool("diagnostics", {"path": "app.py"})
    assert cleared["status"] == "ok", cleared
    assert cleared["count"] == 0 and cleared["clear"] is True, cleared

    unchanged = bridge.call_tool("diagnostics", {"path": "app.py"})
    assert unchanged["status"] == "ok", unchanged
    assert unchanged["count"] == 0 and unchanged["clear"] is True, unchanged
    return {
        "capabilities": status["capabilities"],
        "diagnostic_count": diagnostic["count"],
        "diagnostic_line": next(
            item["line"]
            for item in diagnostic["diagnostics"]
            if "missing_name" in item["message"]
        ),
        "diagnostic_message": next(
            item["message"]
            for item in diagnostic["diagnostics"]
            if "missing_name" in item["message"]
        ),
        "definition_paths": sorted(
            {item.get("path", "") for item in definition["definitions"]}
        ),
        "reference_paths": sorted(
            {item.get("path", "") for item in references["references"]}
        ),
        "cleared_count": cleared["count"],
    }


def assert_session(provider, root):
    record = latest_record(provider)
    tools = set(record["tools"])
    assert WORKING_REQUIRED <= tools, (sorted(WORKING_REQUIRED - tools), sorted(tools))
    assert tuple(action["name"] for action in provider.actions) == LIVE_PLAN, (
        provider.actions
    )
    results = record["results"]
    assert len(results) == len(LIVE_PLAN), results

    status = extract_outcome(results[0])
    assert status["status"] == "ready", status
    assert status["language"] == "python", status
    assert status["capabilities"] == {
        "diagnostics": True,
        "definition": True,
        "references": True,
    }, status

    diagnostic = extract_outcome(results[1])
    assert diagnostic["status"] == "ok", diagnostic
    assert diagnostic["count"] >= 1 and diagnostic["clear"] is False, diagnostic
    assert any(
        item["line"] == 9 and "missing_name" in item["message"]
        for item in diagnostic["diagnostics"]
    ), diagnostic

    definition = extract_outcome(results[2])
    assert definition["status"] == "ok", definition
    assert any(
        location.get("path") == "library.py" and location.get("line") == 1
        for location in definition["definitions"]
    ), definition

    references = extract_outcome(results[3])
    assert references["status"] == "ok", references
    assert {"app.py", "library.py"} <= {
        location.get("path") for location in references["references"]
    }, references

    cleared = extract_outcome(results[5])
    assert cleared["status"] == "ok", cleared
    assert cleared["count"] == 0 and cleared["clear"] is True, cleared
    assert (root / "project/app.py").read_text(encoding="utf-8") == LIVE_GOOD_APP
    assert (root / "project/library.py").read_text(encoding="utf-8") == LIVE_LIBRARY
    return {
        "capabilities": status["capabilities"],
        "diagnostic_count": diagnostic["count"],
        "diagnostic_line": next(
            item["line"]
            for item in diagnostic["diagnostics"]
            if "missing_name" in item["message"]
        ),
        "diagnostic_message": next(
            item["message"]
            for item in diagnostic["diagnostics"]
            if "missing_name" in item["message"]
        ),
        "definition_paths": sorted(
            {item.get("path", "") for item in definition["definitions"]}
        ),
        "reference_paths": sorted(
            {item.get("path", "") for item in references["references"]}
        ),
        "cleared_count": cleared["count"],
    }


def run_bridge_probe(base, command, timeout):
    root = prepare_live_project(base, "live-bridge")
    bridge = LspBridge(root / "project", command, timeout=timeout)
    with isolated_server_home(root):
        try:
            summary = assert_bridge(bridge)
        finally:
            bridge.close()
    print(
        "Real LSP bridge probe passed: " + json.dumps(summary, sort_keys=True),
        flush=True,
    )


def run_opencode_probe(base, binary, command, timeout, provider, *, tui):
    label = "live-tui" if tui else "live-cli"
    root = prepare_live_project(base, label)
    bridge = LspBridge(root / "project", command, timeout=timeout)
    with isolated_server_home(root):
        with running_server(bridge, port=0) as mcp_url:
            env = configure_session(root, provider.server_port, mcp_url)
            reset(provider, "working", "LSP-LIVE-" + secrets.token_hex(6))
            if tui:
                run_tui(binary, root, env, provider.marker)
            else:
                run_cli(binary, root, env, provider.marker)
            summary = assert_session(provider, root)
    print(
        f"OpenCode {'TUI' if tui else 'CLI'} real-server session passed: "
        + json.dumps(summary, sort_keys=True),
        flush=True,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--server-command",
        help=(
            "Real language server command, for example '/opt/anaconda3/bin/pylsp'. "
            "Defaults to the first supported candidate on PATH."
        ),
    )
    parser.add_argument(
        "--binary",
        default=default_binary(),
        help="Installed OpenCode binary (defaults to OPENCODE_TEST_BINARY or installed path)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Language-server request timeout in seconds",
    )
    parser.add_argument(
        "--server-only",
        action="store_true",
        help="Probe the real server through the bridge without launching OpenCode",
    )
    parser.add_argument(
        "--no-tui",
        action="store_true",
        help="Run the OpenCode CLI session but skip the TUI session",
    )
    args = parser.parse_args(argv)
    try:
        command = resolve_server(args.server_command)
    except ValueError as exc:
        parser.error(str(exc))

    binary = None
    if not args.server_only:
        if not args.binary:
            parser.error(
                "Pass --binary /path/to/opencode, set OPENCODE_TEST_BINARY, "
                "or use --server-only"
            )
        binary = Path(args.binary).expanduser().absolute()
        if not binary.is_file():
            parser.error(f"OpenCode binary not found: {binary}")
        version = check_version(binary)
        print(f"OpenCode version: {version}", flush=True)
    print(
        "Language server command: " + " ".join(lsp._safe_command(command)),
        flush=True,
    )
    print(
        "Detected server candidates: "
        + ", ".join(lsp.detect_servers()["available"] or ["none"]),
        flush=True,
    )

    with tempfile.TemporaryDirectory(prefix="lsp-live-") as temp:
        base = Path(temp)
        run_bridge_probe(base, command, args.timeout)
        if binary is not None:
            with ThreadingHTTPServer(("127.0.0.1", 0), LiveProvider) as provider:
                provider.mode = "working"
                provider.marker = ""
                provider.records = []
                provider.actions = []
                provider.failure = None
                worker = threading.Thread(target=provider.serve_forever, daemon=True)
                worker.start()
                try:
                    run_opencode_probe(
                        base, binary, command, args.timeout, provider, tui=False
                    )
                    if not args.no_tui:
                        run_opencode_probe(
                            base, binary, command, args.timeout, provider, tui=True
                        )
                finally:
                    provider.shutdown()
                    worker.join(timeout=5)
    print(
        "Real language server probe passed with isolated workspace, home and "
        "loopback sessions.",
        flush=True,
    )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Live LSP probe requires Python assertions")
    main()
