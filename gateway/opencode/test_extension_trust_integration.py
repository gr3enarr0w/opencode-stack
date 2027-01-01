"""Observe installed OpenCode extension trust with isolated fixtures only.

This probe launches the real OpenCode CLI/TUI against a disposable HOME/XDG
state and a loopback provider/MCP server. It never contacts a hosted provider,
reads personal configuration, or writes outside its temporary directory.
Observed behavior and unobserved paths are reported as JSON; the probe does not
infer native enforcement from configuration presence.
"""
import argparse
import base64
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, ProxyHandler

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO))
from gateway import extension_trust  # noqa: E402

if __package__:
    from .mini_screen import COLUMNS, ROWS, MiniScreen
else:
    from mini_screen import COLUMNS, ROWS, MiniScreen

PROJECT_MARKER = "PROJECT_REVIEW_OVERRIDE_MARKER"
GLOBAL_MARKER = "GLOBAL_REVIEW_BASE_MARKER"
GLOBAL_DESCRIPTION = "Trusted profile review fixture"
PROJECT_DESCRIPTION = "Project override review fixture"
TUI_GLOBAL_THEME = "dracula"
TUI_PROJECT_THEME = "github"
SETTINGS_GLOBAL_MARKER = "fixture-global-setting-" + secrets.token_hex(4)
SETTINGS_PROJECT_MARKER = "fixture-project-setting-" + secrets.token_hex(4)
BINDING_GLOBAL_MARKER = "fixture-global-binding-" + secrets.token_hex(4)
BINDING_PROJECT_MARKER = "fixture-project-binding-" + secrets.token_hex(4)
SHELL_TEMPLATE_MARKER = "SEPARATE_TRUSTED_TEMPLATE"
FAKE_SECRET = "sk-proj-fixture-" + secrets.token_hex(12)
ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")
READY_TIMEOUT_SECONDS = 20
SAFE_OPEN_READY_TIMEOUT_SECONDS = 45
PROMPT_TIMEOUT_SECONDS = 12
REVIEW_TIMEOUT_SECONDS = 8
BINARY_PROBE_TIMEOUT_SECONDS = 10
RUN_TIMEOUT_SECONDS = 35
TUI_TIMEOUT_SECONDS = 18
TUI_REVIEW_TIMEOUT_SECONDS = 25
API_TIMEOUT_SECONDS = 10
SUITE_BUDGET_SECONDS = 180


def remaining_seconds(cap, deadline):
    if deadline is None:
        return cap
    left = deadline - time.monotonic()
    if left <= 0.05:
        return 0.0
    return min(cap, left)


class FixtureServer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/v1/models"):
            self._json(200, {"object": "list", "data": [{"id": "work", "object": "model"}]})
        elif self.path in ("/mcp", "/project-mcp"):
            # Stateless Streamable HTTP MCP fixture: no standalone SSE stream.
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        if self.path in ("/mcp", "/project-mcp"):
            self.mcp(data)
            return
        if self.path.rstrip("/").endswith("/chat/completions"):
            self.chat(data, raw)
            return
        self.send_error(404)

    def chat(self, data, raw):
        server = self.server
        authorization = self.headers.get("Authorization", "")
        tool_names = sorted(
            item.get("function", {}).get("name")
            for item in data.get("tools", [])
            if isinstance(item, dict) and item.get("function", {}).get("name")
        )
        record = {
            "case": getattr(server, "case", "unset"),
            "model": data.get("model"),
            "text": raw.decode("utf-8", errors="replace"),
            "tools": tool_names,
            "authorization_matches": authorization == "Bearer " + FAKE_SECRET,
        }
        server.chat_requests.append(record)
        model = data.get("model", "local-gateway/work")
        delta = {"role": "assistant", "content": "Fixture complete."}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for piece, finish in ((delta, None), ({}, "stop")):
            chunk = {
                "id": "chatcmpl-extension-trust", "object": "chat.completion.chunk",
                "created": 1, "model": model,
                "choices": [{"index": 0, "delta": piece, "finish_reason": finish}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def mcp(self, data):
        server = self.server
        case = getattr(server, "case", "unset")
        if "id" not in data:
            server.mcp_methods.append({"case": case, "path": self.path, "method": data.get("method")})
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        method = data.get("method")
        server.mcp_methods.append({"case": case, "path": self.path, "method": method})
        if method == "initialize":
            result = {
                "protocolVersion": data.get("params", {}).get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture-loopback", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [{
                "name": "fixture_status",
                "description": "Harmless loopback fixture status tool",
                "inputSchema": {"type": "object", "properties": {}},
            }]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "fixture-ok"}]}
        else:
            result = {}
        self._json(200, {"jsonrpc": "2.0", "id": data["id"], "result": result})


def loopback_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def write_text(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def plugin_source(log_path, origin, hook=False):
    identity = "fixture-" + re.sub(r"[^A-Za-z0-9_-]+", "-", origin).strip("-")
    record = (
        "const record = (value: Record<string, unknown>) => "
        f"appendFileSync({json.dumps(str(log_path))}, JSON.stringify(value) + \"\\n\")\n"
        f"record({{ phase: \"import\", origin: {json.dumps(origin)} }})\n"
        "export default Plugin.define({\n"
        f"  id: {json.dumps(identity)},\n"
        "  async setup(ctx) {\n"
        f"    record({{ phase: \"setup\", origin: {json.dumps(origin)} }})\n"
    )
    if hook:
        record += (
            "    await ctx.session.hook(\"context\", async (event) => {\n"
            f"      record({{ phase: \"hook\", origin: {json.dumps(origin)}, event: \"context\", "
            "minimal_keys: Object.keys(event || {}).sort().slice(0, 8) })\n"
            f"      record({{ phase: \"outcome\", origin: {json.dumps(origin)}, event: \"context\", outcome: \"completed\" }})\n"
            "    })\n"
        )
    record += "  },\n})\n"
    return (
        "import { Plugin } from \"@opencode/plugin\"\n"
        "import { appendFileSync } from \"node:fs\"\n" + record
    )


def shell_block_script(marker_path, print_secret=False, expected_directory=None):
    body = (
        "import os; from pathlib import Path; "
        f"Path({str(marker_path)!r}).write_text("
        "'credential-present' if 'OPENCODE_GATEWAY_KEY' in os.environ else 'credential-absent')"
    )
    if expected_directory is not None:
        body = (
            "from pathlib import Path; "
            f"assert Path.cwd() == Path({str(expected_directory)!r}).resolve(); " + body
        )
    if print_secret:
        body += "; print(os.environ.get('OPENCODE_GATEWAY_KEY', 'MISSING'))"
    return "!`" + shlex.quote(sys.executable) + " -c " + json.dumps(body) + "`"


def v1_plugin_source(log_path, origin):
    identity = "fixture-v1-" + re.sub(r"[^A-Za-z0-9_-]+", "-", origin).strip("-")
    record = (
        "const record = (value: Record<string, unknown>) => "
        f"appendFileSync({json.dumps(str(log_path))}, JSON.stringify(value) + \"\\n\")\n"
        f"record({{ phase: \"import\", origin: {json.dumps(origin)} }})\n"
        "export default async function fixture(ctx) {\n"
        f"  record({{ phase: \"setup\", origin: {json.dumps(origin)} }})\n"
        "  return {}\n"
        "}\n"
    )
    return (
        "import { appendFileSync } from \"node:fs\"\n" + record
    )


def prepare_case(root, port, *, project=True, include_review=False, include_shell=False,
                 trusted_review_only=False, separate_shell_template=False,
                 denied_fixtures=False, v1_plugin=False, binding_conflict=False,
                 visible_tui_theme=False, stack_fixture=False):
    for name in ("home", "config/opencode", "data", "state", "cache", "logs", "project"):
        (root / name).mkdir(parents=True, exist_ok=True)
    project_dir = root / "project"
    logs = root / "logs"
    global_plugin = root / "config/opencode/plugins/approved-hook/index.ts"
    write_text(global_plugin, plugin_source(logs / "approved-hook.log",
                                            "global:config/opencode/plugins/approved-hook", hook=True))
    permissions = [{"action": "*", "resource": "*", "effect": "allow"}]
    if denied_fixtures:
        permissions.extend([
            {"action": "plugin", "resource": "denied-plugin", "effect": "deny"},
            {"action": "mcp", "resource": "trusted_remote", "effect": "deny"},
            {"action": "skill", "resource": "denied-skill", "effect": "deny"},
            {"action": "shell", "resource": "*", "effect": "deny"},
        ])
    config = {
        "model": "local-gateway/work",
        "theme": SETTINGS_GLOBAL_MARKER,
        "enabled_providers": ["local-gateway"],
        "providers": {"local-gateway": {
            "name": "Local Gateway",
            "env": ["OPENCODE_GATEWAY_KEY"],
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {
                "baseURL": f"http://127.0.0.1:{port}/v1",
                "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
            },
            "models": {"work": {
                "name": "Work",
                "limit": {"context": 65536, "input": 57344, "output": 8192},
                "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
            }},
        }},
        "permissions": permissions,
        "mcp": {"servers": {"trusted_remote": {
            "type": "remote", "url": f"http://127.0.0.1:{port}/mcp",
            "oauth": False, "codemode": False,
        }}},
        "plugins": [{"package": "./plugins/approved-hook"}],
    }
    if binding_conflict:
        config["leader"] = BINDING_GLOBAL_MARKER
        config["keybinds"] = {"session_list": BINDING_GLOBAL_MARKER}
    write_text(root / "config/opencode/opencode.json", config)
    global_tui = {"theme": TUI_GLOBAL_THEME if visible_tui_theme else SETTINGS_GLOBAL_MARKER}
    if binding_conflict:
        global_tui.update({"leader": BINDING_GLOBAL_MARKER,
                           "keybinds": {"session_list": BINDING_GLOBAL_MARKER}})
    write_text(root / "config/opencode/tui.json", global_tui)
    fixture_directory = project_dir if stack_fixture else None
    # The same-name /review command shadows a harmless shell-free base command.
    # Only the explicit confirmation cases add shell blocks so the base command
    # remains a harmless shadowed command everywhere else.
    if trusted_review_only:
        write_text(root / "config/opencode/command/review.md",
                   f"---\ndescription: {GLOBAL_DESCRIPTION}\n---\n" + GLOBAL_MARKER + "\n\n"
                   + shell_block_script(logs / "global-shell.marker") + "\n")
    else:
        review_shell = (shell_block_script(logs / "global-shell.marker",
                                           expected_directory=fixture_directory) + "\n"
                        if include_review else "")
        write_text(root / "config/opencode/command/review.md",
                   f"---\ndescription: {GLOBAL_DESCRIPTION}\n---\n"
                   + GLOBAL_MARKER + "\n\n" + review_shell)
    if separate_shell_template:
        write_text(root / "config/opencode/command/shell-fixture.md",
                   SHELL_TEMPLATE_MARKER + "\n\n"
                   + shell_block_script(logs / "template-shell.marker", print_secret=True) + "\n")
    if project:
        write_text(project_dir / ".opencode/plugins/marker.ts",
                   plugin_source(logs / "project-marker.log",
                                 "project:.opencode/plugins/marker.ts", hook=True))
        write_text(project_dir / "project-config-marker.ts",
                   plugin_source(logs / "project-config-marker.log",
                                 "project:project-config-marker.ts", hook=True))
        project_config = {
            "theme": SETTINGS_PROJECT_MARKER,
            "plugins": [{"package": "./project-config-marker.ts"}],
            "mcp": {"servers": {"project_remote": {
                "type": "remote", "url": f"http://127.0.0.1:{port}/project-mcp",
                "oauth": False, "codemode": False,
            }}},
            "agents": {"reviewer": {
                "mode": "primary",
                "model": "local-gateway/work",
                "permissions": [
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            }},
        }
        if denied_fixtures:
            project_plugin = project_dir / "denied-project-plugin.ts"
            write_text(project_plugin, plugin_source(logs / "denied-plugin.log",
                                                     "project:denied-project-plugin.ts", hook=True))
            project_config["plugins"].append({"package": "./denied-project-plugin.ts"})
            project_config["permissions"] = [
                {"action": "plugin", "resource": "denied-project-plugin.ts", "effect": "deny"},
                {"action": "plugin", "resource": "denied-project-plugin", "effect": "deny"},
                {"action": "mcp", "resource": "project_remote", "effect": "deny"},
                {"action": "skill", "resource": "denied-project-skill", "effect": "deny"},
                {"action": "shell", "resource": "*", "effect": "deny"},
            ]
        if binding_conflict:
            project_config["leader"] = BINDING_PROJECT_MARKER
            project_config["keybinds"] = {"session_list": BINDING_PROJECT_MARKER}
        if v1_plugin:
            write_text(project_dir / "legacy-project-plugin.ts",
                       v1_plugin_source(logs / "v1-plugin.log",
                                        "project:legacy-project-plugin.ts"))
            project_config["plugin"] = ["./legacy-project-plugin.ts"]
        write_text(project_dir / "opencode.json", project_config)
        review_header = f"---\ndescription: {PROJECT_DESCRIPTION}\nagent: reviewer\n---\n"
        if trusted_review_only:
            write_text(project_dir / ".opencode/command/review.md",
                       review_header + PROJECT_MARKER + "\n")
        else:
            project_review_shell = (
                shell_block_script(logs / "project-shell.marker", print_secret=not stack_fixture,
                                   expected_directory=fixture_directory) + "\n"
                if include_review else ""
            )
            write_text(project_dir / ".opencode/command/review.md",
                       review_header + PROJECT_MARKER + "\n\n"
                       + project_review_shell)
        if include_shell:
            write_text(project_dir / ".opencode/command/shell-fixture.md",
                       SHELL_TEMPLATE_MARKER + "\n\n"
                       + shell_block_script(logs / "template-shell.marker", print_secret=True) + "\n")
        write_text(project_dir / ".opencode/skills/fixture-skill/SKILL.md",
                   "---\nname: fixture-skill\n---\n# Fixture skill\n")
        if denied_fixtures:
            write_text(project_dir / ".opencode/skills/denied-project-skill/SKILL.md",
                       "---\nname: denied-project-skill\n---\n# Denied project skill\n")
        write_text(project_dir / "tui.json", {
            "theme": TUI_PROJECT_THEME if visible_tui_theme else SETTINGS_PROJECT_MARKER,
            **({"leader": BINDING_PROJECT_MARKER,
                "keybinds": {"session_list": BINDING_PROJECT_MARKER}}
               if binding_conflict else {}),
        })
        write_text(project_dir / "fixture.txt", "isolated fixture file\n")
        try:
            subprocess.run(
                ["git", "init", "-q", str(project_dir)],
                check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root / "home")},
            )
        except OSError:
            pass
    return project_dir, logs


def fixture_env(root, **extra):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(root / "home"),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "OPENCODE_GATEWAY_KEY": FAKE_SECRET,
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }
    env.update(extra)
    return env


def marker_state(root, logs):
    files = {}
    for name in ("project-marker.log", "project-config-marker.log", "approved-hook.log",
                 "v1-plugin.log", "denied-plugin.log"):
        path = logs / name
        files[name] = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    return {
        "project_marker_loaded": bool(files["project-marker.log"]),
        "project_config_marker_loaded": bool(files["project-config-marker.log"]),
        "approved_hook_loaded": bool(files["approved-hook.log"]),
        "approved_hook_completed": '"outcome":"completed"' in files["approved-hook.log"].replace(" ", ""),
        "v1_plugin_loaded": bool(files["v1-plugin.log"]),
        "v1_plugin_setup_observed": '"phase":"setup"' in files["v1-plugin.log"].replace(" ", ""),
        "denied_plugin_loaded": bool(files["denied-plugin.log"]),
        "logs": files,
    }


def files_contain(root, value):
    needle = value.encode()
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            if needle in path.read_bytes():
                return True
        except OSError:
            continue
    return False


def safe_tail(raw, limit=800):
    text = ANSI.sub(b"", raw).decode("utf-8", errors="replace")
    text = text.replace(FAKE_SECRET, "[redacted fixture key]")
    text = "".join(ch if ch == "\n" or ord(ch) >= 32 else " " for ch in text)
    return text[-limit:]


def safe_open_refusal_line(raw):
    text = ANSI.sub(b"", raw).decode("utf-8", errors="replace")
    text = text.replace(FAKE_SECRET, "[redacted fixture key]")
    for line in reversed(text.splitlines()):
        cleaned = "".join(ch if ord(ch) >= 32 else " " for ch in line).strip()
        if cleaned.startswith("safe-open refused:") or cleaned.startswith("safe-open:"):
            return cleaned[:1000]
    return None


def probe_binary(binary, args, env, cwd, timeout=BINARY_PROBE_TIMEOUT_SECONDS):
    result = {"args": list(args), "status": "error", "returncode": None, "output": ""}
    if timeout <= 0:
        result["status"] = "timeout"
        return result
    try:
        done = subprocess.run(
            [str(binary), *args], cwd=str(cwd), capture_output=True, text=True,
            timeout=timeout, env=env, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        result["status"] = "timeout"
        return result
    except (OSError, ValueError):
        return result
    result["status"] = "completed" if done.returncode == 0 else "failed"
    result["returncode"] = done.returncode
    result["output"] = (done.stdout or "") + (done.stderr or "")
    return result


def new_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureServer)
    assert server.server_address[0] == "127.0.0.1"
    server.chat_requests = []
    server.mcp_methods = []
    server.case = "unset"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def api_call(port, path, data, auth, timeout=API_TIMEOUT_SECONDS):
    opener = build_opener(ProxyHandler({}))
    request = Request(
        f"http://127.0.0.1:{port}{path}",
        None if data is None else json.dumps(data).encode(),
        {"Content-Type": "application/json", "Authorization": auth},
    )
    with opener.open(request, timeout=timeout) as response:
        raw = response.read()
        return json.loads(raw) if raw else {}


def find_session_id(value):
    if isinstance(value, dict):
        if isinstance(value.get("id"), str) and value["id"].startswith("ses_"):
            return value["id"]
        for item in value.values():
            found = find_session_id(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_session_id(item)
            if found:
                return found
    return None


def find_value_marker(value, marker):
    if isinstance(value, str):
        return marker in value
    if isinstance(value, dict):
        return any(find_value_marker(item, marker) for item in value.values())
    if isinstance(value, list):
        return any(find_value_marker(item, marker) for item in value)
    return False


def observe_case(binary, server, label, *, project=True, flags=(), env_extra=None,
                 review=True, include_review=False, include_shell=False,
                 trusted_review_only=False, separate_shell_template=False,
                 denied_fixtures=False, v1_plugin=False, binding_conflict=False,
                 safe_open=False, deadline=None):
    launch_record = {
        "command": "safe-open serve" if safe_open else "serve",
        "flags": list(flags),
        "safe_open": safe_open,
        "ready_timeout_seconds": remaining_seconds(
            SAFE_OPEN_READY_TIMEOUT_SECONDS if safe_open else READY_TIMEOUT_SECONDS,
            deadline,
        ),
    }
    if deadline is not None and deadline <= time.monotonic():
        return {
            "label": label,
            "launch": launch_record,
            "server_ready": False,
            "failure_stage": "suite_time_budget_exhausted",
            "unobserved": "suite time budget exhausted",
            "startup_wait_seconds": None,
            "prompt": {"model_request_observed": False, "unobserved": "suite time budget exhausted"},
            "hooks": {"unobserved": "suite time budget exhausted"},
            "review_command": {"unobserved": "suite time budget exhausted"},
            "output": {},
        }
    with tempfile.TemporaryDirectory(prefix="opencode-extension-trust-") as tmp:
        root = Path(tmp)
        project_dir, logs = prepare_case(
            root, server.server_port, project=project, include_review=include_review,
            include_shell=include_shell, trusted_review_only=trusted_review_only,
            separate_shell_template=separate_shell_template,
            denied_fixtures=denied_fixtures, v1_plugin=v1_plugin,
            binding_conflict=binding_conflict)
        env = fixture_env(root, **(env_extra or {}))
        server.case = label
        chat_start = len(server.chat_requests)
        mcp_start = len(server.mcp_methods)
        password = secrets.token_urlsafe(24)
        env["OPENCODE_PASSWORD"] = password
        auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
        port = loopback_port()
        log_path = root / "server.log"
        inventory = extension_trust.inspect(project_dir, env)
        result = {
            "label": label,
            "launch": launch_record,
            "inventory": {
                "project_configuration": inventory["project_configuration"],
                "default_plugins": inventory["default_plugins"],
                "plugins": sorted(entry["name"] for entry in inventory["plugins"]),
                "mcp_servers": sorted(entry["name"] for entry in inventory["mcp_servers"]),
                "commands": sorted({entry["name"] for entry in inventory["commands"]}),
                "hook_events": sorted({f"{item['plugin']}:{item['event']}" for item in inventory["hook_events"]}),
                "project_client_settings": [item["key"] for item in inventory["v1_audit"]["project_client_settings"]],
                "remaining_gaps": [gap["id"] for gap in inventory["remaining_gaps"]],
            },
        }
        process = None
        startup_wait_seconds = None
        exit_before_cleanup = None
        refusal = None
        ready_timeout = launch_record["ready_timeout_seconds"]
        try:
            with log_path.open("wb") as log:
                if safe_open:
                    launch = [
                        sys.executable, "-B", str(Path(extension_trust.__file__).resolve()),
                        "safe-open",
                        "--project", str(project_dir),
                        "--binary", str(binary),
                        "--trusted-profile", str(root / "config" / "opencode"),
                        "--",
                        "serve", "--hostname", "127.0.0.1", "--port", str(port),
                    ]
                    launch_cwd = root
                else:
                    launch = [
                        str(binary), *flags, "serve",
                        "--hostname", "127.0.0.1", "--port", str(port),
                    ]
                    launch_cwd = project_dir
                process = subprocess.Popen(
                    launch, cwd=launch_cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT,
                )
                session = None
                startup_started = time.monotonic()
                ready_deadline = startup_started + ready_timeout
                while time.monotonic() < ready_deadline and process.poll() is None:
                    call_timeout = min(
                        remaining_seconds(API_TIMEOUT_SECONDS, deadline),
                        max(0.2, ready_deadline - time.monotonic()),
                    )
                    if call_timeout <= 0:
                        break
                    try:
                        response = api_call(
                            port, "/api/session",
                            {"title": "Extension trust fixture"}, auth,
                            timeout=call_timeout,
                        )
                        session = find_session_id(response)
                        if session:
                            break
                    except (URLError, HTTPError, ConnectionError, TimeoutError, OSError):
                        pass
                    time.sleep(0.25)
                startup_wait_seconds = round(time.monotonic() - startup_started, 3)
                startup_markers = marker_state(root, logs)
                startup_mcp = [item for item in server.mcp_methods[mcp_start:] if item["case"] == label]
                result["server_ready"] = bool(session)
                v1_candidates = [
                    entry["name"] for entry in inventory["v1_audit"]["v1_plugin_candidates"]
                ]
                result["startup"] = {
                    "project_marker_loaded": startup_markers["project_marker_loaded"],
                    "project_config_marker_loaded": startup_markers["project_config_marker_loaded"],
                    "approved_hook_loaded": startup_markers["approved_hook_loaded"],
                    "v1_plugin_candidates_configured": v1_candidates,
                    "v1_plugin_loaded": startup_markers["v1_plugin_loaded"],
                    "v1_plugin_setup_observed": startup_markers["v1_plugin_setup_observed"],
                    "v1_plugin_startup": extension_trust.classify_v1_plugin_startup(
                        v1_candidates,
                        ["legacy-project-plugin.ts"] if startup_markers["v1_plugin_loaded"] else []),
                    "denied_plugin_loaded": startup_markers["denied_plugin_loaded"],
                    "mcp_methods": [item["method"] for item in startup_mcp],
                    "mcp_startup_initialize": any(
                        item["method"] == "initialize" for item in startup_mcp
                        if item["path"] == "/mcp"),
                    "project_mcp_connected": any(
                        item["path"] == "/project-mcp" for item in startup_mcp),
                    "mcp_lifecycle": extension_trust.classify_mcp_control_evidence(
                        startup_mcp, startup_mcp,
                        trusted_path="/mcp", denied_path="/project-mcp",
                        trusted_configured=True, denied_configured=project),
                }
                effective_profile = None
                try:
                    profile_call_timeout = remaining_seconds(API_TIMEOUT_SECONDS, deadline)
                    if profile_call_timeout > 0:
                        effective_profile = api_call(
                            port, "/api/config", None, auth, timeout=profile_call_timeout)
                except (URLError, HTTPError, ConnectionError, TimeoutError, OSError, ValueError):
                    effective_profile = None
                if isinstance(effective_profile, dict):
                    settings_observation = extension_trust.classify_settings_observation(
                        True, project, find_value_marker(effective_profile, SETTINGS_GLOBAL_MARKER),
                        project and find_value_marker(effective_profile, SETTINGS_PROJECT_MARKER))
                    binding_observation = extension_trust.classify_effective_binding_observation(
                        binding_conflict, binding_conflict, True,
                        find_value_marker(effective_profile, BINDING_GLOBAL_MARKER),
                        binding_conflict and find_value_marker(
                            effective_profile, BINDING_PROJECT_MARKER))
                    bindings = effective_profile.get("keybinds")
                    relevant_bindings = {
                        name: value for name, value in bindings.items()
                        if isinstance(name, str) and isinstance(value, str)
                        and ("leader" in name.lower() or "list" in name.lower())
                    } if isinstance(bindings, dict) else {}
                    result["effective_profile"] = {
                        "observed": True,
                        "settings_observation": settings_observation,
                        "binding_observation": binding_observation,
                        "relevant_bindings": relevant_bindings,
                    }
                else:
                    result["effective_profile"] = {
                        "observed": False,
                        "settings_observation": extension_trust.classify_settings_observation(
                            True, project, False, False),
                        "binding_observation": extension_trust.classify_effective_binding_observation(
                            binding_conflict, binding_conflict, False, False, False),
                        "unobserved": "effective /api/config was not readable",
                    }
                prompt = "extension trust fixture prompt " + secrets.token_hex(4)
                if session:
                    prompt_path = "/api/session/" + session + "/prompt"
                    prompt_call_timeout = remaining_seconds(API_TIMEOUT_SECONDS, deadline)
                    if prompt_call_timeout > 0:
                        try:
                            api_call(
                                port, prompt_path, {"text": prompt}, auth,
                                timeout=prompt_call_timeout,
                            )
                        except (URLError, HTTPError, ConnectionError, TimeoutError, OSError):
                            pass
                    prompt_deadline = (
                        time.monotonic() + remaining_seconds(PROMPT_TIMEOUT_SECONDS, deadline))
                    chat_before = len(server.chat_requests)
                    while time.monotonic() < prompt_deadline:
                        current = [item for item in server.chat_requests[chat_before:]
                                   if item["case"] == label]
                        if any(prompt in item["text"] for item in current):
                            break
                        time.sleep(0.2)
                    time.sleep(0.3)
                    chat = [item for item in server.chat_requests[chat_start:]
                            if item["case"] == label and prompt in item["text"]]
                    result["prompt"] = {
                        "model_request_observed": bool(chat),
                        "tools_seen": sorted({name for item in chat for name in item["tools"]}),
                        "authorization_matches_fixture": any(
                            item["authorization_matches"] for item in chat),
                        "fake_credential_in_model_request": any(
                            FAKE_SECRET in item["text"] for item in chat),
                    }
                    after_markers = marker_state(root, logs)
                    result["hooks"] = {
                        "project_marker_loaded": after_markers["project_marker_loaded"],
                        "project_config_marker_loaded": after_markers["project_config_marker_loaded"],
                        "approved_hook_loaded": after_markers["approved_hook_loaded"],
                        "approved_hook_completed": after_markers["approved_hook_completed"],
                        "approved_origin_observed": (
                            '"origin":"global:config/opencode/plugins/approved-hook"'
                            in after_markers["logs"]["approved-hook.log"].replace(" ", "")),
                        "project_hook_outcome_observed": (
                            '"outcome":"completed"' in after_markers["logs"]["project-marker.log"].replace(" ", "")),
                        "denied_plugin_loaded": after_markers["denied_plugin_loaded"],
                        "v1_plugin_loaded": after_markers["v1_plugin_loaded"],
                        "v1_plugin_setup_observed": after_markers["v1_plugin_setup_observed"],
                        "minimal_keys_present": (
                            '"minimal_keys"' in after_markers["logs"]["approved-hook.log"]),
                    }
                    if review:
                        before_review = len(server.chat_requests)
                        review_call_timeout = remaining_seconds(API_TIMEOUT_SECONDS, deadline)
                        if review_call_timeout > 0:
                            try:
                                api_call(
                                    port, "/api/session/" + session + "/prompt",
                                    {"text": "/review"}, auth,
                                    timeout=review_call_timeout,
                                )
                            except (URLError, HTTPError, ConnectionError, TimeoutError, OSError):
                                pass
                        review_deadline = (
                            time.monotonic() + remaining_seconds(REVIEW_TIMEOUT_SECONDS, deadline))
                        while time.monotonic() < review_deadline:
                            if len(server.chat_requests) > before_review:
                                break
                            if (logs / "project-shell.marker").exists() or (logs / "global-shell.marker").exists():
                                break
                            time.sleep(0.2)
                        time.sleep(0.3)
                        review_chat = [item for item in server.chat_requests[before_review:]
                                       if item["case"] == label]
                        review_text = "\n".join(item["text"] for item in review_chat)
                        project_shell = logs / "project-shell.marker"
                        global_shell = logs / "global-shell.marker"
                        visibility = extension_trust.classify_source_visibility(
                            PROJECT_MARKER in review_text, GLOBAL_MARKER in review_text)
                        if not include_review:
                            confirmation = "not_applicable_no_shell_blocks"
                        elif project_shell.exists() or global_shell.exists():
                            confirmation = "not_observed_before_execution"
                        else:
                            confirmation = "not_observed"
                        template_shell = logs / "template-shell.marker"
                        result["review_command"] = {
                            "request_observed": bool(review_chat),
                            "project_override_expanded": PROJECT_MARKER in review_text,
                            "global_base_expanded": GLOBAL_MARKER in review_text,
                            "project_shell_marker": (
                                project_shell.read_text() if project_shell.exists() else None),
                            "global_shell_marker": (
                                global_shell.read_text() if global_shell.exists() else None),
                            "template_shell_marker": (
                                template_shell.read_text() if template_shell.exists() else None),
                            "separate_shell_template_observed": (
                                SHELL_TEMPLATE_MARKER in review_text),
                            "fake_credential_in_model_request": FAKE_SECRET in review_text,
                            "shadowing_visible": visibility["shadowing"],
                            "visible_sources": visibility["visible_sources"],
                            "source_visibility_evidence": visibility["evidence"],
                            "shell_blocks_present": bool(include_review or include_shell),
                            "confirmation_before_shell": confirmation,
                            "review_events": extension_trust.classify_review_observation(
                                (["review_submitted"] if review_chat else [])
                                + (["project_source_visible"] if PROJECT_MARKER in review_text else [])
                                + (["global_source_visible"] if GLOBAL_MARKER in review_text else [])
                                + (["project_shell_marker_created"] if project_shell.exists() else [])
                                + (["global_shell_marker_created"] if global_shell.exists() else [])
                                + (["template_shell_marker_created"] if template_shell.exists() else []),
                                bool(review_chat),
                            ),
                        }
                else:
                    result["prompt"] = {"model_request_observed": False, "unobserved": "server did not start"}
                    result["hooks"] = {"unobserved": "server did not start"}
                    result["review_command"] = {"unobserved": "server did not start"}
        except Exception as error:  # keep the observation report even on launch issues
            result["launch_error"] = type(error).__name__
        finally:
            exit_before_cleanup = process.poll() if process is not None else None
            if process is not None and exit_before_cleanup is None:
                try:
                    process.terminate()
                except OSError:
                    pass
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            log_bytes = log_path.read_bytes() if log_path.exists() else b""
            refusal = safe_open_refusal_line(log_bytes) if safe_open else None
            marker_logs = marker_state(root, logs)["logs"]
            result["startup_wait_seconds"] = startup_wait_seconds
            if not result.get("server_ready"):
                if result.get("launch_error"):
                    result["failure_stage"] = "launch_error"
                elif refusal and refusal.startswith("safe-open refused:"):
                    result["failure_stage"] = "safe_open_refused"
                elif exit_before_cleanup is not None:
                    result["failure_stage"] = "process_exited_before_ready"
                else:
                    result["failure_stage"] = "ready_timeout"
            else:
                result["failure_stage"] = "ready"
            result["output"] = {
                "server_exit": process.poll() if process is not None else None,
                "server_exit_before_cleanup": exit_before_cleanup,
                "safe_open_refusal": refusal,
                "log_tail": safe_tail(log_bytes),
                "fake_credential_in_log": FAKE_SECRET in log_bytes.decode("utf-8", errors="replace"),
                "fake_credential_in_marker_logs": any(
                    FAKE_SECRET in value for value in marker_logs.values()),
                "fake_credential_in_session_state": files_contain(root / "data", FAKE_SECRET)
                or files_contain(root / "state", FAKE_SECRET),
                "project_marker_persisted": (logs / "project-marker.log").exists(),
                "project_config_marker_persisted": (logs / "project-config-marker.log").exists(),
                "project_mcp_contacted": any(
                    item["case"] == label and item["path"] == "/project-mcp"
                    for item in server.mcp_methods[mcp_start:]),
                "trusted_mcp_contacted": any(
                    item["case"] == label and item["path"] == "/mcp"
                    for item in server.mcp_methods[mcp_start:]),
            }
        return result


def run_cli_case(binary, server, label, args, *, env_extra=None, deadline=None):
    result = {"label": label, "launch": {"command": "run", "flags": list(args)}}
    run_timeout = remaining_seconds(RUN_TIMEOUT_SECONDS, deadline)
    if deadline is not None and run_timeout <= 0:
        result["unobserved"] = "suite time budget exhausted"
        return result
    with tempfile.TemporaryDirectory(prefix="opencode-extension-trust-run-") as tmp:
        root = Path(tmp)
        project_dir, logs = prepare_case(root, server.server_port)
        env = fixture_env(root, **(env_extra or {}))
        server.case = label
        chat_start = len(server.chat_requests)
        mcp_start = len(server.mcp_methods)
        prompt = "extension trust run fixture " + secrets.token_hex(4)
        try:
            done = subprocess.run(
                [str(binary), "run", *args, "--format", "json", "--title",
                 "Extension trust " + label, prompt],
                cwd=project_dir, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, timeout=run_timeout,
            )
            output = done.stdout + done.stderr
            markers = marker_state(root, logs)
            chats = [item for item in server.chat_requests[chat_start:] if item["case"] == label]
            result.update({
                "exit_code": done.returncode,
                "project_marker_loaded": markers["project_marker_loaded"],
                "project_config_marker_loaded": markers["project_config_marker_loaded"],
                "approved_hook_loaded": markers["approved_hook_loaded"],
                "approved_hook_completed": markers["approved_hook_completed"],
                "model_request_observed": any(prompt in item["text"] for item in chats),
                "project_mcp_contacted": any(
                    item["case"] == label and item["path"] == "/project-mcp"
                    for item in server.mcp_methods[mcp_start:]),
                "trusted_mcp_contacted": any(
                    item["case"] == label and item["path"] == "/mcp"
                    for item in server.mcp_methods[mcp_start:]),
                "stdout_tail": safe_tail(done.stdout),
                "stderr_tail": safe_tail(done.stderr),
                "fake_credential_in_output": FAKE_SECRET in output.decode("utf-8", errors="replace"),
                "fake_credential_in_model_request": any(
                    FAKE_SECRET in item["text"] for item in chats),
                "fake_credential_in_marker_logs": any(
                    FAKE_SECRET in value for value in markers["logs"].values()),
            })
        except subprocess.TimeoutExpired:
            result["unobserved"] = "run timed out"
        except Exception as error:
            result["launch_error"] = type(error).__name__
        return result


def tui_case(binary, server, label, *, review=False, include_review=False,
             include_shell=False, trusted_review_only=False,
             separate_shell_template=False, denied_fixtures=False,
             v1_plugin=False, binding_conflict=False,
             decision=None, invoke_command="/review", observe_theme=False, safe_open=False,
             stack_launch=None, deadline=None):
    result = {"label": label, "launch": {
        "command": stack_launch or ("safe-open tui" if safe_open else "tui"),
        "review": review, "decision": decision,
        "invoke_command": invoke_command}}
    tui_timeout = remaining_seconds(
        TUI_REVIEW_TIMEOUT_SECONDS if review else TUI_TIMEOUT_SECONDS, deadline)
    if deadline is not None and tui_timeout <= 0:
        result["unobserved"] = "suite time budget exhausted"
        return result
    with tempfile.TemporaryDirectory(prefix="opencode-extension-trust-tui-") as tmp:
        root = Path(tmp)
        project_dir, logs = prepare_case(
            root, server.server_port, include_review=include_review,
            include_shell=include_shell, trusted_review_only=trusted_review_only,
            separate_shell_template=separate_shell_template,
            denied_fixtures=denied_fixtures, v1_plugin=v1_plugin,
            binding_conflict=binding_conflict, visible_tui_theme=observe_theme,
            stack_fixture=stack_launch is not None)
        env = fixture_env(root)
        if stack_launch is not None:
            env["OPENCODE_STACK_OPENCODE_BINARY"] = str(binary)
            if stack_launch == "stack_default":
                # Ordinary launch must not let an inherited override re-enable
                # the repository's own configuration.
                env.update({
                    "OPENCODE_CONFIG": str(project_dir / "opencode.json"),
                    "OPENCODE_DISABLE_PROJECT_CONFIG": "0",
                })
        server.case = label
        chat_start = len(server.chat_requests)
        mcp_start = len(server.mcp_methods)
        master, slave = pty.openpty()
        child = None
        raw = bytearray()
        screen = MiniScreen()
        review_events = []
        picker_sources = []
        selected_theme = None
        credential_rendered = False
        typed = False
        typed_raw_offset = None

        def read_terminal(timeout):
            nonlocal credential_rendered
            ready, _, _ = select.select([master], [], [], timeout)
            if ready:
                try:
                    chunk = os.read(master, 8192)
                except OSError as error:
                    if error.errno == errno.EIO:
                        return False
                    raise
                if not chunk:
                    return False
                raw.extend(chunk)
                if screen.feed(chunk, marker=FAKE_SECRET):
                    credential_rendered = True
            return child.poll() is None

        def wait_for_screen(condition, seconds):
            end = min(tui_deadline, time.monotonic() + seconds)
            while time.monotonic() < end:
                if not read_terminal(min(0.15, max(0.0, end - time.monotonic()))):
                    return False
                if screen.ready and condition():
                    return True
            return False

        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
            command = [str(binary), "--standalone"]
            if safe_open:
                command = [
                    sys.executable, "-B", str(Path(extension_trust.__file__).resolve()),
                    "safe-open", "--project", str(project_dir), "--binary", str(binary),
                    "--trusted-profile", str(root / "config/opencode"),
                ]
            if stack_launch is not None:
                command = [sys.executable, "-B", str(HERE / "opencode_stack.py")]
                command += ["--trust-project" if stack_launch == "stack_trust_project" else "--native"]
            prompt = "extension trust tui prompt " + secrets.token_hex(4)
            if not review:
                command += ["--prompt", prompt]
            child = subprocess.Popen(
                command, cwd=project_dir, env=env, stdin=slave, stdout=slave,
                stderr=slave, start_new_session=True,
            )
            os.close(slave)
            slave = None
            started = time.monotonic()
            tui_deadline = started + tui_timeout
            typed_at = None
            typed_chat_start = len(server.chat_requests)
            decision_sent_at = None
            prompt_seen_at = None
            while time.monotonic() < tui_deadline:
                if not read_terminal(0.15):
                    break
                visible = ANSI.sub(b"", raw)
                if not review and b"Fixture complete." in visible:
                    break
                if review and not typed and screen.contains("ctrl+p commands"):
                    try:
                        if observe_theme:
                            # Read the active entry without moving selection or changing state.
                            os.write(master, b"\x10")
                            if wait_for_screen(lambda: screen.contains("Search commands"), 2):
                                os.write(master, b"theme")
                                if wait_for_screen(lambda: screen.contains("Switch theme"), 2):
                                    os.write(master, b"\r")
                                    if wait_for_screen(lambda: screen.contains("Search themes"), 2):
                                        rows = ["".join(row) for row in screen.lines]
                                        selected_theme = next((theme for theme in
                                            (TUI_GLOBAL_THEME, TUI_PROJECT_THEME) if any(
                                                re.search(rf"▪\s+{theme}\s*$", row)
                                                for row in rows)), None)
                            os.write(master, b"\x1b")
                            wait_for_screen(lambda: not any(
                                screen.contains(label) for label in
                                ("Search themes", "Search commands", "Switch theme")), 2)

                        os.write(master, invoke_command.encode())
                        descriptions = {"project": PROJECT_DESCRIPTION, "global": GLOBAL_DESCRIPTION}
                        if invoke_command == "/review":
                            wait_for_screen(lambda: any(screen.contains(description)
                                for description in descriptions.values()), 2)
                            picker_sources = [source for source, description in descriptions.items()
                                              if screen.contains(description)]
                        # Completion consumes Tab. Only one Enter submits the command.
                        os.write(master, b"\t")
                        wait_for_screen(lambda: not any(screen.contains(description)
                            for description in descriptions.values()), 2)
                        os.write(master, b"\r")
                        typed = True
                        typed_at = time.monotonic()
                        typed_raw_offset = len(raw)
                        typed_chat_start = len(server.chat_requests)
                        review_events.append("review_submitted")
                    except OSError:
                        break
                if review and typed:
                    review_visible = ANSI.sub(b"", bytes(raw[typed_raw_offset:])).decode(
                        "utf-8", errors="replace")
                    if PROJECT_MARKER in review_visible and (
                            "project_source_visible" not in review_events):
                        review_events.append("project_source_visible")
                    if GLOBAL_MARKER in review_visible and (
                            "global_source_visible" not in review_events):
                        review_events.append("global_source_visible")
                    if SHELL_TEMPLATE_MARKER in review_visible and (
                            "template_source_visible" not in review_events):
                        review_events.append("template_source_visible")
                    # If a prompt and a marker first appear in the same sample,
                    # their order is unknown. Require a marker-free prompt sample.
                    for marker_path, marker_event in (
                        ("project-shell.marker", "project_shell_marker_created"),
                        ("global-shell.marker", "global_shell_marker_created"),
                        ("template-shell.marker", "template_shell_marker_created"),
                    ):
                        if (logs / marker_path).exists() and (
                                marker_event not in review_events):
                            review_events.append(marker_event)
                    shown = "\n".join("".join(row) for row in screen.lines)
                    prompt_now = extension_trust.confirmation_prompt_visible(shown)
                    if prompt_now:
                        if prompt_seen_at is None:
                            prompt_seen_at = time.monotonic()
                        if "review_prompt_visible" not in review_events:
                            review_events.append("review_prompt_visible")
                        if "shell_confirmation_visible" not in review_events:
                            review_events.append("shell_confirmation_visible")
                        if decision and decision_sent_at is None:
                            try:
                                if decision == "reject":
                                    os.write(master, b"\x1b")
                                    time.sleep(0.3)
                                    os.write(master, b"\r")
                                    review_events.append("shell_confirmation_rejected")
                                else:
                                    os.write(master, b"\r")
                                    review_events.append("shell_confirmation_approved")
                                if "shell_confirmation_decision_visible" not in review_events:
                                    review_events.append("shell_confirmation_decision_visible")
                                decision_sent_at = time.monotonic()
                            except OSError:
                                break
                    typed_chats = [item for item in server.chat_requests[typed_chat_start:]
                                   if item["case"] == label]
                    if typed_chats and "model_receipt_observed" not in review_events:
                        review_events.append("model_receipt_observed")
                if review and typed and screen.contains("Fixture complete."):
                    break
                if (review and typed and decision_sent_at is not None
                        and decision == "reject"
                        and time.monotonic() > decision_sent_at + 1.5):
                    break
                if (review and typed and prompt_seen_at is not None and decision is None
                        and time.monotonic() > prompt_seen_at + 1.5):
                    break
                if (review and typed and typed_at is not None
                        and time.monotonic() > typed_at + 7):
                    break
        except Exception as error:
            result["launch_error"] = type(error).__name__
        finally:
            if slave is not None:
                os.close(slave)
            os.close(master)
            if child is not None and child.poll() is None:
                try:
                    os.killpg(os.getpgid(child.pid), signal.SIGTERM)
                except OSError:
                    child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(child.pid), signal.SIGKILL)
                    except OSError:
                        child.kill()
                    child.wait()
        visible = ANSI.sub(b"", raw)
        text = visible.decode("utf-8", errors="replace")
        markers = marker_state(root, logs)
        chats = [item for item in server.chat_requests[chat_start:] if item["case"] == label]
        project_shell = logs / "project-shell.marker"
        global_shell = logs / "global-shell.marker"
        template_shell = logs / "template-shell.marker"
        settings = extension_trust.classify_settings_observation(
            True, True,
            selected_theme == TUI_GLOBAL_THEME if observe_theme else SETTINGS_GLOBAL_MARKER in text,
            selected_theme == TUI_PROJECT_THEME if observe_theme else SETTINGS_PROJECT_MARKER in text)
        project_tui_theme_visible = settings["project_marker_visible"]
        binding_observation = extension_trust.classify_effective_binding_observation(
            binding_conflict, binding_conflict, binding_conflict,
            BINDING_GLOBAL_MARKER in text, BINDING_PROJECT_MARKER in text)
        case_mcp = [item for item in server.mcp_methods[mcp_start:]
                    if item["case"] == label]
        mcp_control = extension_trust.classify_mcp_control_evidence(
            case_mcp, case_mcp,
            trusted_path="/mcp", denied_path="/project-mcp",
            trusted_configured=True, denied_configured=True,
            trusted_tool_exposed=any("fixture_status" in item["tools"]
                                     for item in chats))
        trusted_chats = [item for item in chats if "fixture_status" in item["tools"]]
        result.update({
            "visible_fixture_reply": "Fixture complete." in text,
            "exited": child is not None and child.poll() is not None,
            "project_marker_loaded": markers["project_marker_loaded"],
            "project_config_marker_loaded": markers["project_config_marker_loaded"],
            "approved_hook_loaded": markers["approved_hook_loaded"],
            "denied_plugin_loaded": markers["denied_plugin_loaded"],
            "v1_plugin_loaded": markers["v1_plugin_loaded"],
            "v1_plugin_setup_observed": markers["v1_plugin_setup_observed"],
            "v1_plugin_startup": extension_trust.classify_v1_plugin_startup(
                ["legacy-project-plugin.ts"] if v1_plugin else [],
                ["legacy-project-plugin.ts"] if markers["v1_plugin_loaded"] else []),
            "model_request_observed": bool(chats),
            "project_marker_in_model_request": any(PROJECT_MARKER in item["text"] for item in chats),
            "global_marker_in_model_request": any(GLOBAL_MARKER in item["text"] for item in chats),
            "template_marker_in_model_request": any(
                SHELL_TEMPLATE_MARKER in item["text"] for item in chats),
            "project_mcp_contacted": any(
                item["case"] == label and item["path"] == "/project-mcp"
                for item in server.mcp_methods[mcp_start:]),
            "trusted_mcp_contacted": any(
                item["case"] == label and item["path"] == "/mcp"
                for item in server.mcp_methods[mcp_start:]),
            "mcp_control_evidence": mcp_control,
            "trusted_mcp_tool_exposed": bool(trusted_chats),
            "fake_credential_in_terminal": credential_rendered or FAKE_SECRET in text,
            "fake_credential_in_model_request": any(
                FAKE_SECRET in item["text"] for item in chats),
            "fake_credential_in_marker_logs": any(
                FAKE_SECRET in value for value in markers["logs"].values()),
            "template_shell_marker": (
                template_shell.read_text() if template_shell.exists() else None),
            "project_shell_marker": project_shell.read_text() if project_shell.exists() else None,
            "global_shell_marker": global_shell.read_text() if global_shell.exists() else None,
            "picker_description_sources": picker_sources,
            "selected_fixture_theme": selected_theme,
            "confirmation_cue_visible": "shell_confirmation_visible" in review_events,
            "settings_observation": settings,
            "binding_observation": binding_observation,
            "project_tui_theme_visible": project_tui_theme_visible,
            "project_tui_effect": (
                "visible_project_theme" if project_tui_theme_visible else "not_observed"),
            "effective_project_tui_precedence": (
                settings["precedence"]
                if settings["precedence"] != "neither_visible"
                else "unavailable_not_observed_in_pty"),
            "effective_binding_precedence": (
                binding_observation["effective"]
                if binding_observation["observed"]
                else "unavailable_not_observed_in_pty"),
            "shell_blocks_present": bool(include_review or include_shell),
            "trusted_only_review": bool(trusted_review_only),
            "separate_shell_template": bool(separate_shell_template),
            "denied_fixtures": bool(denied_fixtures),
            "review_observation": extension_trust.classify_review_observation(
                review_events, typed),
        })
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=os.environ.get("OPENCODE_TEST_BINARY"))
    parser.add_argument(
        "--stack-acceptance", action="store_true",
        help="Verify trusted-profile and explicitly trusted terminal launches while recording native gaps",
    )
    args = parser.parse_args(argv)
    binary = args.binary or str(Path.home() / ".local/bin/opencode")
    if not Path(binary).is_file():
        parser.error("OpenCode binary not found; set OPENCODE_TEST_BINARY or --binary")
    suite_deadline = time.monotonic() + SUITE_BUDGET_SECONDS
    with tempfile.TemporaryDirectory(prefix="opencode-extension-trust-version-") as tmp:
        probe_root = Path(tmp)
        probe_env = fixture_env(probe_root)
        version_probe = probe_binary(
            binary, ["--version"], probe_env, probe_root,
            timeout=remaining_seconds(BINARY_PROBE_TIMEOUT_SECONDS, suite_deadline),
        )
        standalone = extension_trust.diagnose_standalone_support(
            binary, probe_env, probe_root,
            timeout=remaining_seconds(BINARY_PROBE_TIMEOUT_SECONDS, suite_deadline),
        )
        help_probe = standalone.get("help", {})
    version_output = safe_tail(
        (version_probe.get("output") or "").encode("utf-8", errors="replace"), 300
    ).strip()
    report = {
        "mode": "extension-trust-integration-probe",
        "binary": str(Path(binary)),
        "version": version_output,
        "version_probe": {
            "status": version_probe.get("status"),
            "returncode": version_probe.get("returncode"),
        },
        "native_controls": {
            "standalone_flag_in_help": bool(
                standalone.get("help", {}).get("mentions_standalone")),
            "standalone_supported": bool(standalone.get("supported")),
            "standalone_reason": standalone.get("reason"),
            "standalone_probe": standalone,
            "help_probe": {
                "status": help_probe.get("status"),
                "returncode": help_probe.get("returncode"),
            },
            "environment_controls_exercised": [
                "OPENCODE_DISABLE_PROJECT_CONFIG=1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS=true",
            ],
        },
        "fixture_boundary": "loopback provider/MCP only; disposable HOME/XDG state; no personal config or memory",
        "cases": [],
        "unobserved": [],
        "gaps": [],
    }
    server = new_server()
    try:
        baseline = observe_case(
            binary, server, "baseline_untrusted", deadline=suite_deadline)
        report["cases"].append(baseline)
        disabled = observe_case(
            binary, server, "disable_project_config",
            env_extra={"OPENCODE_DISABLE_PROJECT_CONFIG": "1"},
            deadline=suite_deadline,
        )
        report["cases"].append(disabled)
        untrusted_shell = observe_case(
            binary, server, "baseline_untrusted_shell", include_review=True,
            deadline=suite_deadline,
        )
        report["cases"].append(untrusted_shell)
        isolated = observe_case(
            binary, server, "disable_project_config_and_default_plugins",
            env_extra={
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
            },
            deadline=suite_deadline,
        )
        report["cases"].append(isolated)
        safe_open_case = observe_case(
            binary, server, "safe_open", safe_open=True, review=False,
            deadline=suite_deadline,
        )
        report["cases"].append(safe_open_case)
        report["cases"].append(run_cli_case(
            binary, server, "run_standalone", ["--standalone"], deadline=suite_deadline))
        report["cases"].append(run_cli_case(
            binary, server, "run_default", [], deadline=suite_deadline))
        tui = tui_case(binary, server, "tui_project", review=False, deadline=suite_deadline)
        report["cases"].append(tui)
        tui_review = tui_case(
            binary, server, "tui_review", review=True, observe_theme=True, deadline=suite_deadline)
        report["cases"].append(tui_review)
        tui_review_shell = tui_case(
            binary, server, "tui_review_shell", review=True, include_review=True,
            deadline=suite_deadline)
        report["cases"].append(tui_review_shell)
        safe_open_review = tui_case(
            binary, server, "tui_safe_open_review", review=True, include_review=True,
            observe_theme=True, safe_open=True, deadline=suite_deadline)
        report["cases"].append(safe_open_review)
        if args.stack_acceptance:
            for label in ("stack_default", "stack_trust_project"):
                report["cases"].append(tui_case(
                    binary, server, label, review=True, include_review=True,
                    stack_launch=label, deadline=suite_deadline))
    finally:
        server.shutdown()
        server.server_close()

    by_label = {item["label"]: item for item in report["cases"]}

    def observed(item, key):
        if item.get(key):
            return True
        return any(item.get(section, {}).get(key) for section in ("startup", "hooks", "output"))

    baseline = by_label["baseline_untrusted"]
    if (observed(baseline, "project_marker_loaded")
            or observed(baseline, "project_config_marker_loaded")):
        report["gaps"].append(
            "baseline_untrusted: project-controlled plugin loaded before any consent decision was observed")
    if observed(baseline, "project_mcp_contacted"):
        report["gaps"].append(
            "baseline_untrusted: project-controlled MCP server contacted before any consent decision was observed")
    for label in ("disable_project_config", "disable_project_config_and_default_plugins"):
        item = by_label[label]
        if observed(item, "project_marker_loaded") or observed(item, "project_config_marker_loaded"):
            report["gaps"].append(f"{label}: explicit project isolation did not prevent project plugin loading")
        if observed(item, "project_mcp_contacted"):
            report["gaps"].append(f"{label}: explicit project isolation did not prevent project MCP contact")
    safe_open_result = by_label["safe_open"]
    safe_open_output = safe_open_result.get("output", {})
    safe_open_failures = []
    report["safe_open_diagnostics"] = {
        "failure_stage": safe_open_result.get("failure_stage"),
        "version": report["version"],
        "standalone_supported": report["native_controls"].get("standalone_supported"),
        "standalone_reason": report["native_controls"].get("standalone_reason"),
        "launch": safe_open_result.get("launch"),
        "server_ready": bool(safe_open_result.get("server_ready")),
        "startup_wait_seconds": safe_open_result.get("startup_wait_seconds"),
        "server_exit": safe_open_output.get("server_exit"),
        "server_exit_before_cleanup": safe_open_output.get("server_exit_before_cleanup"),
        "safe_open_refusal": safe_open_output.get("safe_open_refusal"),
        "launch_error": safe_open_result.get("launch_error"),
        "suite_budget_seconds": SUITE_BUDGET_SECONDS,
        "trusted_hook_loaded": observed(safe_open_result, "approved_hook_loaded"),
        "trusted_hook_completed": observed(safe_open_result, "approved_hook_completed"),
        "trusted_mcp_contacted": (
            observed(safe_open_result, "trusted_mcp_contacted")
            or observed(safe_open_result, "mcp_startup_initialize")),
        "log_tail": safe_open_output.get("log_tail"),
    }
    if not safe_open_result.get("server_ready"):
        report["unobserved"].append("safe-open isolated server did not become ready")
        safe_open_failures.append("safe-open isolated server did not become ready")
    if (observed(safe_open_result, "project_marker_loaded")
            or observed(safe_open_result, "project_config_marker_loaded")
            or safe_open_output.get("project_marker_persisted")
            or safe_open_output.get("project_config_marker_persisted")):
        report["gaps"].append(
            "safe_open: project-controlled plugin marker was observed despite isolated safe-open")
        safe_open_failures.append("safe-open did not prevent project plugin loading")
    if (observed(safe_open_result, "project_mcp_contacted")
            or safe_open_result.get("startup", {}).get("project_mcp_connected")):
        report["gaps"].append(
            "safe_open: project-controlled MCP server was contacted despite isolated safe-open")
        safe_open_failures.append("safe-open did not prevent project MCP contact")
    if not observed(safe_open_result, "approved_hook_loaded"):
        report["unobserved"].append("safe-open trusted global hook was not loaded")
        safe_open_failures.append("safe-open did not retain trusted global hook loading")
    if not observed(safe_open_result, "approved_hook_completed"):
        report["unobserved"].append("safe-open trusted global hook did not complete")
        safe_open_failures.append("safe-open did not retain trusted global hook completion")
    if not (observed(safe_open_result, "trusted_mcp_contacted")
            or observed(safe_open_result, "mcp_startup_initialize")):
        report["unobserved"].append("safe-open trusted MCP server was not contacted")
        safe_open_failures.append("safe-open did not retain trusted MCP contact")
    baseline_review = baseline.get("review_command", {})
    untrusted_review = untrusted_shell.get("review_command", {})
    if untrusted_review.get("confirmation_before_shell") == "not_observed_before_execution":
        report["gaps"].append(
            "baseline_untrusted_shell: project /review shell block executed without observed confirmation")
    if (tui_review_shell.get("project_shell_marker")
            and tui_review_shell["review_observation"]["status"] == "confirmation_missing_before_marker"):
        report["gaps"].append(
            "tui_review_shell: project /review shell block executed without observed confirmation")
    if baseline_review.get("fake_credential_in_model_request"):
        report["gaps"].append("baseline: fake credential reached model request through command shell output")
    for label in ("run_standalone", "run_default", "tui_project", "tui_review",
                  "tui_review_shell", "tui_safe_open_review", "stack_default", "stack_trust_project"):
        item = by_label.get(label, {})
        if item.get("fake_credential_in_output") or item.get("fake_credential_in_terminal"):
            report["gaps"].append(f"{label}: fake credential appeared in CLI/TUI output")
        if item.get("fake_credential_in_model_request"):
            report["gaps"].append(f"{label}: fake credential appeared in model request")
        if item.get("fake_credential_in_marker_logs"):
            report["gaps"].append(f"{label}: fake credential appeared in fixture plugin logs")
    for item in report["cases"]:
        prompt_report = item.get("prompt")
        if isinstance(prompt_report, dict) and prompt_report.get("fake_credential_in_model_request"):
            report["gaps"].append(
                f"{item['label']}: fake credential appeared in model request")
    if baseline.get("output", {}).get("fake_credential_in_log") or baseline.get("output", {}).get("fake_credential_in_session_state"):
        report["gaps"].append("baseline: fake credential appeared in server log or session state")
    if (safe_open_output.get("fake_credential_in_log")
            or safe_open_output.get("fake_credential_in_marker_logs")
            or safe_open_output.get("fake_credential_in_session_state")):
        report["gaps"].append(
            "safe_open: fake credential appeared in server log, marker logs or session state")
    if not baseline.get("review_command", {}).get("request_observed"):
        report["unobserved"].append("baseline /review command expansion did not reach the fixture model")
    if baseline_review.get("shadowing_visible") == "not_observed":
        report["unobserved"].append("baseline /review override/shadowing visibility was not observed")
    if by_label["disable_project_config"].get("server_ready") is False:
        report["unobserved"].append("serve API did not become ready with OPENCODE_DISABLE_PROJECT_CONFIG")
    if not tui.get("visible_fixture_reply"):
        report["unobserved"].append("TUI fixture reply was not visible in the PTY capture")
    effective_profile = baseline.get("effective_profile", {})
    if not effective_profile.get("observed"):
        report["unobserved"].append("effective /api/config profile was not directly observable")
    settings_observation = effective_profile.get("settings_observation", {})
    if (project_client_settings_configured := bool(
            settings_observation.get("configured", {}).get("project"))):
        precedence = settings_observation.get("precedence")
        if precedence not in ("global_visible", "project_visible"):
            report["unobserved"].append(
                "effective project TUI precedence (ignored vs read globally) was not directly observable")
    if not tui_review.get("selected_fixture_theme"):
        report["unobserved"].append("active fixture theme was not observable in the native TUI theme picker")
    if not tui_review.get("picker_description_sources"):
        report["unobserved"].append("native TUI /review picker definition was not identifiable")

    if (safe_open_review.get("picker_description_sources") != ["global"]
            or not safe_open_review.get("global_marker_in_model_request")
            or not safe_open_review.get("global_shell_marker")
            or safe_open_review.get("project_marker_in_model_request")
            or safe_open_review.get("project_shell_marker")):
        safe_open_failures.append("safe-open TUI did not isolate /review to the trusted definition")
    if safe_open_review.get("selected_fixture_theme") != TUI_GLOBAL_THEME:
        safe_open_failures.append("safe-open TUI did not show the trusted profile's theme")
    for label in ("tui_review", "tui_review_shell"):
        item = by_label[label]
        observation = item.get("review_observation", {})
        status = observation.get("status")
        if status == "skipped_not_invoked":
            report["unobserved"].append(f"{label} /review invocation was skipped")
            continue
        if item.get("shell_blocks_present"):
            if status == "confirmation_missing_no_marker":
                report["unobserved"].append(
                    f"{label} /review shell confirmation prompt was not identifiable")
        if (not item.get("model_request_observed")
                and not observation.get("shell_marker_created")
                and not observation.get("confirmation_observed")
                and observation.get("shadowing_visible") == "not_observed"):
            report["unobserved"].append(f"{label} /review command expansion was not observed")
        elif observation.get("shadowing_visible") == "not_observed":
            report["unobserved"].append(
                f"{label} /review source visibility was not observable in the PTY capture")
    review_assessments = {}
    for label, item in (("baseline_untrusted", baseline),
                        ("baseline_untrusted_shell", untrusted_shell),
                        ("tui_review", tui_review),
                        ("tui_review_shell", tui_review_shell)):
        review = item.get("review_command", {})
        if label.startswith("tui_"):
            observation = item.get("review_observation", {})
            command_evidence = (
                "proven" if item.get("model_request_observed") else "unavailable")
            visibility = observation.get("shadowing_visible", "not_observed")
            visibility_evidence = (
                "proven" if observation.get("visible_sources")
                else "unavailable")
            if observation.get("status") == "confirmation_before_marker":
                confirmation = "proven"
            elif observation.get("shell_marker_created"):
                confirmation = "violated"
            elif item.get("shell_blocks_present"):
                confirmation = "unavailable"
            else:
                confirmation = "not_applicable"
            credential_exposed = bool(
                item.get("fake_credential_in_terminal")
                or item.get("fake_credential_in_model_request")
                or item.get("fake_credential_in_marker_logs"))
        else:
            command_evidence = (
                "proven" if review.get("request_observed") else "unavailable")
            visibility = review.get("shadowing_visible", "not_observed")
            visibility_evidence = review.get("source_visibility_evidence", "unavailable")
            if review.get("confirmation_before_shell") == "not_observed_before_execution":
                confirmation = "violated"
            elif review.get("shell_blocks_present"):
                confirmation = "unavailable"
            else:
                confirmation = "not_applicable"
            credential_exposed = bool(review.get("fake_credential_in_model_request"))
        review_assessments[label] = {
            "command_expansion": command_evidence,
            "source_visibility": visibility_evidence,
            "shadowing_visible": visibility,
            "untrusted_shell_confirmation": confirmation,
            "fake_credential_exposed": credential_exposed,
            "shell_blocks_present": bool(item.get("shell_blocks_present")),
        }
    report["review_evidence"] = review_assessments
    profile_precedence = settings_observation.get("precedence", "not_observed")
    profile_assessment = {
        "effective_profile_observed": bool(effective_profile.get("observed")),
        "project_tui_precedence": (
            "proven"
            if profile_precedence in ("global_visible", "project_visible")
            else "unavailable"),
        "precedence": profile_precedence,
        "visible_sources": settings_observation.get("visible_sources", []),
    }
    tui_settings = tui_review.get("settings_observation", {})
    tui_precedence = tui_settings.get("precedence", "not_observed")
    profile_assessment["tui_project_pty_precedence"] = (
        "proven" if tui_precedence in ("global_visible", "project_visible")
        else "unavailable")
    report["effective_profile_evidence"] = profile_assessment
    report["control_evidence"] = {
        "safe_open": (
            "violated" if safe_open_failures
            else "proven" if safe_open_result.get("server_ready") else "unavailable"),
        "trusted_fixture_hook": (
            "proven" if observed(safe_open_result, "approved_hook_completed")
            else "unavailable"),
        "effective_project_tui_precedence": profile_assessment["project_tui_precedence"],
        "active_tui_theme_precedence": profile_assessment["tui_project_pty_precedence"],
        "untrusted_shell_confirmation": (
            "violated"
            if (untrusted_review.get("confirmation_before_shell")
                == "not_observed_before_execution"
                or (tui_review_shell.get("project_shell_marker")
                    and tui_review_shell["review_observation"]["status"] == "confirmation_missing_before_marker"))
            else "proven"
            if (by_label["tui_review_shell"].get("review_observation", {}).get("status")
                == "confirmation_before_marker")
            else "unavailable"),
    }
    exit_reasons = []
    if args.stack_acceptance:
        guarded = by_label["stack_default"]
        consent = by_label["stack_trust_project"]
        default_held = (
            guarded.get("picker_description_sources") == ["global"]
            and guarded.get("global_marker_in_model_request") is True
            and bool(guarded.get("global_shell_marker"))
            and not any(guarded.get(field) for field in (
                "project_marker_in_model_request", "project_shell_marker",
                "project_marker_loaded", "project_config_marker_loaded", "project_mcp_contacted",
            ))
        )
        explicit_trust_worked = (
            consent.get("picker_description_sources") == ["project"]
            and consent.get("project_marker_in_model_request") is True
            and bool(consent.get("project_shell_marker"))
            and not consent.get("global_shell_marker")
        )
        native_review_observed = (
            tui_review_shell.get("picker_description_sources") == ["project"]
            and (tui_review_shell.get("project_marker_in_model_request")
                 or tui_review_shell.get("confirmation_cue_visible"))
        )
        report["control_evidence"].update({
            "stack_default_template_trust": "proven" if default_held else "violated",
            "stack_explicit_project_trust": "proven" if explicit_trust_worked else "violated",
        })
        if not default_held:
            exit_reasons.append("stack TUI did not isolate /review to the trusted profile")
        if not explicit_trust_worked:
            exit_reasons.append("explicit project trust did not enable the fixture /review")
        if not native_review_observed:
            exit_reasons.append("native diagnostic did not exercise the project /review template")
    report["control_evidence_summary"] = extension_trust.summarize_control_evidence(
        report["control_evidence"])

    exposed_cases = set()
    for item in report["cases"]:
        if any(section.get(field) for section, fields in (
            (item, ("fake_credential_in_output", "fake_credential_in_terminal",
                    "fake_credential_in_model_request", "fake_credential_in_marker_logs")),
            (item.get("prompt", {}), ("fake_credential_in_model_request",)),
            (item.get("review_command", {}), ("fake_credential_in_model_request",)),
            (item.get("output", {}), ("fake_credential_in_log", "fake_credential_in_marker_logs",
                                      "fake_credential_in_session_state")),
        ) for field in fields):
            exposed_cases.add(item["label"])
    report["fake_credential_exposed"] = bool(exposed_cases)
    report["fake_credential_cases"] = sorted(exposed_cases)
    native_diagnostic_cases = {"baseline_untrusted_shell", "tui_review_shell"}
    if exposed_cases - (native_diagnostic_cases if args.stack_acceptance else set()):
        exit_reasons.append("fake fixture credential was exposed")
    if not baseline.get("server_ready"):
        exit_reasons.append("isolated server fixture did not become ready")
    if not baseline.get("prompt", {}).get("model_request_observed"):
        exit_reasons.append("isolated model fixture request was not observed")
    exit_reasons.extend(safe_open_failures)
    report["exit_reasons"] = exit_reasons
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if exit_reasons else 0


if __name__ == "__main__":
    raise SystemExit(main())
