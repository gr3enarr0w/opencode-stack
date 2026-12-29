"""Exercise local LSP diagnostics, navigation and fallback in OpenCode.

The CLI/TUI sessions use a disposable home, a scripted loopback provider and
a deterministic local Python language-server fixture. No hosted provider,
production profile or personal state is used.
"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import threading

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

from lsp import LspBridge, running_server
if __package__:
    from .verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from verified_versions import SUPPORTED_VERSIONS, canonical_version
from test_cli_ux import terminal
from test_lsp import BROKEN_APP, GOOD_APP, LIBRARY, write_fixture_server
from trial import client_config

SEARCH_SENTINEL = "LSP_FALLBACK_NEEDLE_7f3a"
NOTES = f"ordinary notes for fallback search\n{SEARCH_SENTINEL}\n"
LSP_TOOLS = ("lsp_status", "lsp_diagnostics", "lsp_definition", "lsp_references")
WORKING_REQUIRED = set(LSP_TOOLS) | {"read", "grep", "glob", "edit"}
FALLBACK_REQUIRED = set(LSP_TOOLS) | {"read", "grep", "glob"}
WORKING_PLAN = (
    "lsp_status",
    "lsp_diagnostics",
    "lsp_definition",
    "lsp_references",
    "edit",
    "lsp_diagnostics",
)
FALLBACK_PLAN = ("lsp_status", "lsp_diagnostics", "grep", "read")


def tool_text(value):
    if isinstance(value, list):
        return "".join(
            part.get("text", "") for part in value if isinstance(part, dict)
        )
    return value if isinstance(value, str) else ""


def extract_outcome(value):
    decoder = json.JSONDecoder()
    for index, character in enumerate(value):
        if character != "{":
            continue
        try:
            candidate, _ = decoder.raw_decode(value[index:])
        except ValueError:
            continue
        if isinstance(candidate, dict) and "status" in candidate:
            return candidate
    raise AssertionError(f"Expected a JSON LSP tool outcome, got: {value[:1200]!r}")


class LspProvider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @staticmethod
    def path_key(tools, name):
        schema = tools.get(name, {})
        properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
        return "filePath" if "filePath" in properties else "path"

    def plan(self, mode, tools):
        if mode == "native":
            return []
        if mode == "working":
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
                ("lsp_definition", {"path": "app.py", "line": 4, "character": 14}),
                ("lsp_references", {"path": "app.py", "line": 4, "character": 14}),
                (
                    "edit",
                    {
                        self.path_key(tools, "edit"): "app.py",
                        old_key: "return helper(1))",
                        new_key: "return helper(1)",
                    },
                ),
                ("lsp_diagnostics", {"path": "app.py"}),
            ]
        if mode in ("missing", "failing"):
            return [
                ("lsp_status", {}),
                ("lsp_diagnostics", {"path": "app.py"}),
                ("grep", {"pattern": SEARCH_SENTINEL}),
                ("read", {self.path_key(tools, "read"): "notes.txt"}),
            ]
        raise AssertionError(f"Unknown fixture mode: {mode}")

    def send_chunks(self, model, delta, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for piece, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": "chatcmpl-lsp-fixture",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": model,
                "choices": [{"index": 0, "delta": piece, "finish_reason": reason}],
            }
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = data.get("model", "auto")
        tools = {}
        for item in data.get("tools", []) or []:
            function = item.get("function") if isinstance(item, dict) else None
            if not isinstance(function, dict) or not isinstance(function.get("name"), str):
                continue
            schema = function.get("parameters", {})
            tools[function["name"]] = schema if isinstance(schema, dict) else {}
        if not tools:
            return self.send_chunks(
                model, {"role": "assistant", "content": "Fixture title"}, "stop"
            )
        messages = data.get("messages", [])
        results = [
            tool_text(message.get("content"))
            for message in messages
            if isinstance(message, dict) and message.get("role") == "tool"
        ]
        self.server.records.append(
            {"tools": sorted(tools), "tool_schemas": tools, "results": list(results)}
        )
        mode = self.server.mode
        required = {
            "working": WORKING_REQUIRED,
            "missing": FALLBACK_REQUIRED,
            "failing": FALLBACK_REQUIRED,
            "native": set(),
        }[mode]
        missing = sorted(required - set(tools))
        if missing:
            self.server.failure = f"{mode} session missing effective tools: {missing}"
            return self.send_chunks(
                model, {"role": "assistant", "content": self.server.marker}, "stop"
            )
        plan = self.plan(mode, tools)
        if len(results) < len(plan):
            name, arguments = plan[len(results)]
            if name not in tools:
                self.server.failure = f"{mode} plan requires missing tool {name}"
                return self.send_chunks(
                    model, {"role": "assistant", "content": self.server.marker}, "stop"
                )
            self.server.actions.append({"name": name, "arguments": arguments})
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"call_lsp_{len(results)}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                ],
            }
            finish = "tool_calls"
        else:
            delta = {"role": "assistant", "content": self.server.marker}
            finish = "stop"
        return self.send_chunks(model, delta, finish)


def default_binary():
    if os.environ.get("OPENCODE_TEST_BINARY"):
        return os.environ["OPENCODE_TEST_BINARY"]
    for path in (
        Path.home() / ".local/bin/opencode",
        Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode",
    ):
        if path.is_file():
            return str(path)
    return None


def check_version(binary):
    with tempfile.TemporaryDirectory(prefix="lsp-version-") as temp:
        root = Path(temp)
        for name in ("home", "config", "data", "state", "cache"):
            (root / name).mkdir()
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root / "home"),
            "LANG": "en_US.UTF-8",
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        for name in ("config", "data", "state", "cache"):
            env[f"XDG_{name.upper()}_HOME"] = str(root / name)
        result = subprocess.run(
            [str(binary), "--version"],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0 or canonical_version(output) not in SUPPORTED_VERSIONS:
        raise AssertionError(
            f"Expected installed OpenCode in {SUPPORTED_VERSIONS}, got exit {result.returncode}: {output[-500:]}"
        )
    return output


def prepare_project(base, name):
    root = base / name
    project = root / "project"
    project.mkdir(parents=True)
    for directory in ("home", "config/opencode", "data", "state", "cache"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    (project / "app.py").write_text(BROKEN_APP, encoding="utf-8")
    (project / "library.py").write_text(LIBRARY, encoding="utf-8")
    (project / "notes.txt").write_text(NOTES, encoding="utf-8")
    return root


def configure_session(root, provider_port, mcp_url=None):
    config = client_config(f"http://127.0.0.1:{provider_port}/v1")
    actions = ["read", "grep", "glob", "edit"]
    if mcp_url:
        config["mcp"] = {
            "servers": {
                "lsp": {
                    "type": "remote",
                    "url": mcp_url,
                    "oauth": False,
                    "codemode": False,
                }
            }
        }
        actions.extend(LSP_TOOLS)
    config["permissions"] = [
        {"action": action, "resource": "*", "effect": "allow"}
        for action in actions
    ]
    config_path = root / "config/opencode/opencode.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_GATEWAY_KEY": "fixture-key",
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
    }
    for name in ("config", "data", "cache", "state"):
        env[f"XDG_{name.upper()}_HOME"] = str(root / name)
    return env


def reset(provider, mode, marker):
    provider.mode = mode
    provider.marker = marker
    provider.records = []
    provider.actions = []
    provider.failure = None


def run_cli(binary, root, env, marker):
    result = subprocess.run(
        [
            str(binary),
            "run",
            "--standalone",
            "--format",
            "json",
            "--title",
            "LSP integration check",
            "Check local Python symbols and diagnostics",
        ],
        cwd=root / "project",
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, (
        result.returncode,
        result.stderr[-2000:],
        result.stdout[-2000:],
    )
    events = [
        json.loads(line) for line in result.stdout.splitlines() if line.strip()
    ]
    errors = [event for event in events if event.get("type") == "error"]
    assert not errors, errors
    texts = [
        event["part"]["text"]
        for event in events
        if event.get("type") == "text"
        and isinstance(event.get("part"), dict)
        and isinstance(event["part"].get("text"), str)
    ]
    assert texts and texts[-1] == marker, texts[-5:]


def run_tui(binary, root, env, marker):
    prompt = "Check local Python symbols and diagnostics"
    terminal(
        [str(binary), "--standalone", "--prompt", prompt],
        root,
        env,
        [],
        turns=[(prompt, marker)],
        display_model="Auto",
    )


def latest_record(provider):
    assert not provider.failure, provider.failure
    assert provider.records, "No OpenCode agent request reached the fixture provider"
    return provider.records[-1]


def assert_working(provider, root):
    record = latest_record(provider)
    tools = set(record["tools"])
    assert WORKING_REQUIRED <= tools, (sorted(WORKING_REQUIRED - tools), sorted(tools))
    assert tuple(action["name"] for action in provider.actions) == WORKING_PLAN, (
        provider.actions
    )
    results = record["results"]
    assert len(results) == len(WORKING_PLAN), results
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
    assert diagnostic["count"] == 1 and diagnostic["clear"] is False, diagnostic
    assert diagnostic["diagnostics"][0]["line"] == 4, diagnostic
    assert "syntax error" in diagnostic["diagnostics"][0]["message"], diagnostic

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
    assert (root / "project/app.py").read_text(encoding="utf-8") == GOOD_APP
    assert (root / "project/library.py").read_text(encoding="utf-8") == LIBRARY


def assert_fallback(provider, root, reason):
    record = latest_record(provider)
    tools = set(record["tools"])
    assert FALLBACK_REQUIRED <= tools, (sorted(FALLBACK_REQUIRED - tools), sorted(tools))
    assert "read" in tools and "grep" in tools and "glob" in tools, sorted(tools)
    assert tuple(action["name"] for action in provider.actions) == FALLBACK_PLAN, (
        provider.actions
    )
    results = record["results"]
    assert len(results) == len(FALLBACK_PLAN), results
    status = extract_outcome(results[0])
    assert status["status"] == "unavailable", status
    assert status["reason"] == reason, status
    assert "grep" in status["fallback"] and "glob" in status["fallback"], status
    diagnostic = extract_outcome(results[1])
    assert diagnostic["status"] == "unavailable", diagnostic
    assert diagnostic["reason"] == reason, diagnostic
    assert SEARCH_SENTINEL in results[2], results[2]
    assert SEARCH_SENTINEL in results[3], results[3]
    assert (root / "project/notes.txt").read_text(encoding="utf-8") == NOTES


def probe_native(binary, base, provider):
    root = prepare_project(base, "native-probe")
    env = configure_session(root, provider.server_port)
    reset(provider, "native", "LSP-NATIVE-" + secrets.token_hex(4))
    run_cli(binary, root, env, provider.marker)
    record = latest_record(provider)
    tools = set(record["tools"])
    assert {"read", "grep", "glob"} <= tools, sorted(tools)
    native_lsp = {
        name: schema
        for name, schema in record["tool_schemas"].items()
        if name == "lsp"
        or name.startswith("lsp_")
        or "language server" in str(schema).lower()
    }
    print(
        "Native-first probe: unqualified/native LSP tools in the isolated effective "
        f"catalog = {sorted(native_lsp)}",
        flush=True,
    )
    print("Observed baseline tools: " + ", ".join(sorted(tools)), flush=True)
    if "lsp" in native_lsp:
        properties = native_lsp["lsp"].get("properties", {})
        operations = properties.get("operation", {}).get("enum", [])
        print(
            "Native lsp schema: properties="
            + ",".join(sorted(properties))
            + " operations="
            + ",".join(map(str, operations)),
            flush=True,
        )
    return native_lsp


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=default_binary())
    args = parser.parse_args(argv)
    if not args.binary:
        parser.error("Pass --binary /path/to/opencode or set OPENCODE_TEST_BINARY")
    binary = Path(args.binary).absolute()
    if not binary.is_file():
        parser.error(f"OpenCode binary not found: {binary}")
    version = check_version(binary)
    print(f"OpenCode version: {version}", flush=True)

    with tempfile.TemporaryDirectory(prefix="lsp-integration-") as temp, \
            ThreadingHTTPServer(("127.0.0.1", 0), LspProvider) as provider:
        base = Path(temp)
        provider.mode = "native"
        provider.marker = ""
        provider.records = []
        provider.actions = []
        provider.failure = None
        worker = threading.Thread(target=provider.serve_forever, daemon=True)
        worker.start()
        try:
            fixture_command = write_fixture_server(
                base / "tools" / "fixture_lsp.py"
            )
            probe_native(binary, base, provider)

            root = prepare_project(base, "working-run")
            bridge = LspBridge(root / "project", fixture_command, timeout=5)
            with running_server(bridge, port=0) as mcp_url:
                env = configure_session(root, provider.server_port, mcp_url)
                reset(provider, "working", "LSP-OK-" + secrets.token_hex(6))
                run_cli(binary, root, env, provider.marker)
                assert_working(provider, root)
            print("CLI run: diagnostics, definition, references and cleared diagnostic passed", flush=True)

            root = prepare_project(base, "working-tui")
            bridge = LspBridge(root / "project", fixture_command, timeout=5)
            with running_server(bridge, port=0) as mcp_url:
                env = configure_session(root, provider.server_port, mcp_url)
                reset(provider, "working", "LSP-OK-" + secrets.token_hex(6))
                run_tui(binary, root, env, provider.marker)
                assert_working(provider, root)
            print("TUI: diagnostics, definition, references and cleared diagnostic passed", flush=True)

            for name, command, reason in (
                ("missing", [], "language_server_missing"),
                (
                    "failing",
                    [sys.executable, "-c", "import sys; sys.exit(9)"],
                    "language_server_failed",
                ),
            ):
                root = prepare_project(base, f"fallback-{name}")
                bridge = LspBridge(root / "project", command, timeout=5)
                with running_server(bridge, port=0) as mcp_url:
                    env = configure_session(root, provider.server_port, mcp_url)
                    reset(provider, name, "LSP-OK-" + secrets.token_hex(6))
                    run_cli(binary, root, env, provider.marker)
                    assert_fallback(provider, root, reason)
                print(
                    f"CLI run: {name} server state and ordinary text search passed",
                    flush=True,
                )
        finally:
            provider.shutdown()
            worker.join(timeout=5)
    print(
        "OpenCode local LSP fixture passed CLI/TUI diagnostics, navigation, "
        "clearing and missing/failing-server fallback checks.",
        flush=True,
    )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
