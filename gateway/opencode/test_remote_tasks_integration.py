"""Independent supported-version and simulated-worker capability check for remote tasks.

No product behavior is changed here. The check exercises:
- the installed OpenCode binary in temporary isolated HOME/XDG directories against
  loopback-only fixtures (shared loopback serve mode, TUI/run --standalone);
- CLI help output for native attach/dispatch capability discovery;
- a local in-process simulated worker over loopback for a proposed managed pilot
  lifecycle: checkout provisioning, status, disconnect recovery, cancellation,
  diff/artifact retrieval, a user-review gate, failure/unreachable visibility,
  scoped task credentials, source/path enforcement, and teardown.

The simulated worker is a fixture, not managed hosting or native OpenCode support.
"""

import argparse
import base64
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import remote_tasks
import test_cli_ux as ux


PLAIN_PROMPT = "Return the synthetic native capability marker."
REPLY = "CAPABILITY_REPLY"
TOOL_PROMPT = "Create the synthetic host-owned file."
REPLY_DONE = "CAPABILITY_TOOL_DONE"
if __package__:
    from .verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from verified_versions import SUPPORTED_VERSIONS, canonical_version


def default_binary():
    if os.environ.get("OPENCODE_TEST_BINARY"):
        return os.environ["OPENCODE_TEST_BINARY"]
    for candidate in (
        Path.home() / ".local/bin/opencode",
        Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode",
    ):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("opencode")


def isolated_environment(root, *, key=None, password=None):
    """Return only fixture settings, never ambient host credentials or config."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(root / "home"),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_CONFIG": str(root / "config/opencode/opencode.json"),
    }
    for name in ("config", "data", "cache", "state"):
        env[f"XDG_{name.upper()}_HOME"] = str(root / name)
    if key is not None:
        env["OPENCODE_GATEWAY_KEY"] = key
    if password is not None:
        env["OPENCODE_PASSWORD"] = password
    return env


def make_native_root(base, name, config):
    root = base / name
    for part in ("home", "config/opencode", "project", "data", "cache", "state"):
        (root / part).mkdir(parents=True)
    (root / "calls").touch()
    path = root / "config/opencode/opencode.json"
    path.write_text(json.dumps(config))
    return root, path


def native_config(port, *, permissions=None):
    """Use the tracked effective model/profile shape with only loopback overrides."""
    tracked = json.loads((HERE / "opencode.json").read_text())
    provider = tracked["providers"]["local-gateway"]
    provider["settings"] = {
        "baseURL": f"http://127.0.0.1:{port}/v1",
        "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
    }
    config = {
        "model": "local-gateway/auto",
        "enabled_providers": ["local-gateway"],
        "providers": {"local-gateway": provider},
        "policies": tracked.get("policies", []),
    }
    if permissions is not None:
        config["permissions"] = permissions
    return config


def message_text(content):
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return content if isinstance(content, str) else ""


class CapabilityProvider(BaseHTTPRequestHandler):
    """Loopback OpenAI-compatible fixture for the real OpenCode binary."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw)
        except ValueError:
            self.send_error(400)
            return
        authorized = self.headers.get("Authorization") == "Bearer " + self.server.token
        tools = {}
        for item in data.get("tools", []):
            function = item.get("function") if isinstance(item, dict) else None
            if isinstance(function, dict) and function.get("name"):
                tools[function["name"]] = function.get("parameters", {})
        messages = data.get("messages", [])
        users = "\n".join(
            message_text(message.get("content"))
            for message in messages
            if isinstance(message, dict) and message.get("role") == "user"
        )
        self.server.requests.append({
            "model": data.get("model"),
            "authorized": authorized,
            "tools": sorted(tools),
        })
        if not authorized:
            self.send_error(403)
            return
        if not tools:
            delta, finish = {"role": "assistant", "content": "Fixture title"}, "stop"
        elif TOOL_PROMPT in users and "write" in tools:
            if messages and messages[-1].get("role") == "tool":
                delta, finish = {"role": "assistant", "content": REPLY_DONE}, "stop"
            else:
                properties = tools["write"].get("properties", {})
                key = "filePath" if "filePath" in properties else "path"
                arguments = {key: "created-by-host.txt", "content": "host fixture\n"}
                self.server.actions.append({"tool": "write", "path": "created-by-host.txt"})
                delta, finish = {
                    "role": "assistant",
                    "tool_calls": [{
                        "index": 0, "id": "call_capability", "type": "function",
                        "function": {"name": "write", "arguments": json.dumps(arguments)},
                    }],
                }, "tool_calls"
        else:
            delta, finish = {"role": "assistant", "content": REPLY}, "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for fragment, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": "chatcmpl-capability",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": data.get("model") or "auto",
                "choices": [{"index": 0, "delta": fragment, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def poll(callback, seconds=25, stage="fixture condition"):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = callback()
            if result:
                return result
        except (URLError, OSError, HTTPException):
            pass
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {stage}")


def free_loopback_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def api_request(port, auth, path, data=None, method=None):
    body = None if data is None else json.dumps(data).encode()
    request = Request(
        f"http://127.0.0.1:{port}" + path,
        body,
        method=method,
        headers={"Authorization": auth, "Content-Type": "application/json"},
    )
    with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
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


def state_files(root):
    files = []
    for name in ("data", "state", "home"):
        base = root / name
        if base.exists():
            files.extend(path for path in base.rglob("*") if path.is_file() and not path.is_symlink())
    return files


def isolated_state_contains(root, needle):
    encoded = needle.encode()
    for path in state_files(root):
        try:
            if encoded in path.read_bytes():
                return True
        except OSError:
            continue
    return False


def stop_process(process):
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def probe_cli(binary):
    """Observe version and help text without contacting any network service."""
    with tempfile.TemporaryDirectory(prefix="remote-tasks-help-") as tmp:
        root = Path(tmp)
        for part in ("home", "config/opencode", "project", "data", "cache", "state"):
            (root / part).mkdir(parents=True)
        env = isolated_environment(root)
        env.pop("OPENCODE_CONFIG", None)

        def run(args):
            result = subprocess.run(
                [str(binary), *args], cwd=root / "project", env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
            )
            return result.returncode, result.stdout + result.stderr

        version_rc, version_text = run(["--version"])
        version = canonical_version(version_text)
        if version_rc != 0 or version not in SUPPORTED_VERSIONS:
            raise AssertionError(
                f"Expected a supported OpenCode version, observed rc={version_rc} output={version_text.strip()!r}"
            )
        top_rc, top_text = run(["--help"])
        serve_rc, serve_text = run(["serve", "--help"])
        attach_rc, attach_text = run(["attach", "--help"])
        if top_rc != 0 or not top_text.strip():
            raise AssertionError("OpenCode --help did not report usable command output")
        combined = "\n".join((top_text, serve_text, attach_text)).lower()
        commands = {
            name: bool(re.search(rf"\b{re.escape(name)}\b", top_text))
            for name in ("run", "serve", "attach", "mini", "web", "acp")
        }
        capabilities = {
            "version_output": version_text.strip(),
            "top_help_ok": top_rc == 0,
            "serve_help_ok": serve_rc == 0,
            "serve_help_hostname": "--hostname" in serve_text or "hostname" in serve_text.lower(),
            "serve_help_port": "--port" in serve_text or "port" in serve_text.lower(),
            "attach_help_ok": attach_rc == 0,
            "attach_help_mentions_url": bool(
                re.search(r"http://|https://|\burl\b|\bserver\b", attach_text.lower())
            ),
            "top_level_commands": commands,
            "standalone_mentioned": "--standalone" in combined,
            "remote_terms_mentioned": {
                term: term in combined
                for term in ("remote", "dispatch", "worker", "task", "attach")
            },
        }
        print("CAPABILITY_CLI " + json.dumps(capabilities, sort_keys=True), flush=True)
        return capabilities


def native_capabilities(binary):
    """Exercise the real binary in isolated TUI, serve, and standalone modes."""
    token = "fixture-key-" + secrets.token_hex(12)
    with ThreadingHTTPServer(("127.0.0.1", 0), CapabilityProvider) as provider:
        provider.token = token
        provider.requests = []
        provider.actions = []
        Thread(target=provider.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(prefix="remote-tasks-native-") as tmp:
                base = Path(tmp)

                # 1. Installed TUI with --standalone in an isolated profile and pty.
                root, config_path = make_native_root(
                    base, "tui-standalone", native_config(provider.server_port)
                )
                env = isolated_environment(root, key=token)
                provider.requests.clear()
                provider.actions.clear()
                ux.terminal(
                    [str(binary), "--standalone", "--prompt", PLAIN_PROMPT],
                    root, env, root / "calls", display_model="Auto",
                    turns=[(PLAIN_PROMPT, REPLY)],
                )
                assert provider.requests and all(r["authorized"] for r in provider.requests), provider.requests
                assert any(r.get("model") for r in provider.requests), provider.requests
                assert token not in config_path.read_text(), "Fixture credential leaked into config"
                assert state_files(root), "No isolated session state written under temp HOME/XDG"
                print("Native TUI --standalone produced an observed reply and isolated local state.", flush=True)

                # 2. Shared loopback service mode with a host-side tool call.
                root, config_path = make_native_root(
                    base, "shared-serve",
                    native_config(provider.server_port, permissions=[
                        {"action": "edit", "resource": "*", "effect": "allow"}
                    ]),
                )
                password = secrets.token_urlsafe(24)
                env = isolated_environment(root, key=token, password=password)
                port = free_loopback_port()
                auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
                provider.requests.clear()
                provider.actions.clear()
                with (root / "server.log").open("w+") as log:
                    process = subprocess.Popen(
                        [str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                        cwd=root / "project", env=env, stdout=log, stderr=subprocess.STDOUT,
                    )
                    try:
                        session = poll(
                            lambda: find_session_id(api_request(
                                port, auth, "/api/session", {"title": "Synthetic capability fixture"}
                            )),
                            25, "OpenCode loopback serve session",
                        )
                        session_path = "/api/session/" + session
                        api_request(port, auth, session_path + "/prompt", {"text": TOOL_PROMPT})
                        poll(
                            lambda: (root / "project/created-by-host.txt").is_file(),
                            25, "host-side fixture tool write",
                        )
                        assert (root / "project/created-by-host.txt").read_text() == "host fixture\n"
                        poll(
                            lambda: REPLY_DONE in json.dumps(api_request(port, auth, session_path + "/message")),
                            20, "host-side tool completion",
                        )
                        assert poll(
                            lambda: isolated_state_contains(root, session),
                            10, "session state under isolated XDG/HOME",
                        ), "Session state was not found under isolated temp directories"
                        assert provider.requests and all(r["authorized"] for r in provider.requests), provider.requests
                        assert provider.actions and provider.actions[-1]["path"] == "created-by-host.txt", provider.actions
                        assert token not in config_path.read_text(), "Fixture credential leaked into config"
                        print("Shared loopback serve owned session state and ran the tool only in the isolated worktree.", flush=True)
                    except BaseException:
                        log.flush()
                        log.seek(0)
                        print("\n".join(log.read().splitlines()[-16:]), flush=True)
                        raise
                    finally:
                        stop_process(process)

                # 3. Standalone run with edit denied: host removes write/edit tools.
                root, config_path = make_native_root(
                    base, "standalone-denied",
                    native_config(provider.server_port, permissions=[
                        {"action": "edit", "resource": "*", "effect": "deny"}
                    ]),
                )
                env = isolated_environment(root, key=token)
                provider.requests.clear()
                provider.actions.clear()
                result = subprocess.run(
                    [str(binary), "run", "--standalone", "--format", "json",
                     "--title", "Synthetic capability denial", TOOL_PROMPT],
                    cwd=root / "project", env=env, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=60,
                )
                assert result.returncode == 0, (result.returncode, result.stderr[-1000:], result.stdout[-1000:])
                assert not (root / "project/created-by-host.txt").exists(), "Denied host write occurred"
                assert provider.requests and all(r["authorized"] for r in provider.requests), provider.requests
                exposed = any(
                    {"write", "edit"} & set(request["tools"])
                    for request in provider.requests
                )
                if exposed:
                    assert provider.actions, "Model was not offered the denied write path"
                    assert REPLY_DONE in result.stdout, result.stdout[-1000:]
                else:
                    assert not provider.actions, provider.actions
                    assert REPLY in result.stdout, result.stdout[-1000:]
                assert token not in config_path.read_text(), "Fixture credential leaked into config"
                assert state_files(root), "No isolated session state written under temp HOME/XDG"
                print(
                    "Standalone denial left the isolated worktree unchanged "
                    f"(edit/write tools exposed={exposed}).",
                    flush=True,
                )

                # 4. Actual loopback attach: the disposable server owns the session
                # and its denied-edit approval boundary remains in force.
                attach_approval_boundary(binary, base, provider, token)
        finally:
            provider.shutdown()

def attach_approval_boundary(binary, base, provider, token):
    """Attach the real TUI to a disposable denied-edit loopback server."""
    root, config_path = make_native_root(
        base, "loopback-attach",
        native_config(provider.server_port, permissions=[
            {"action": "edit", "resource": "*", "effect": "deny"}
        ]),
    )
    password = secrets.token_urlsafe(24)
    env = isolated_environment(root, key=token, password=password)
    port = free_loopback_port()
    url = f"http://127.0.0.1:{port}"
    auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
    provider.requests.clear()
    provider.actions.clear()
    with (root / "server.log").open("w+") as log:
        process = subprocess.Popen(
            [str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
            cwd=root / "project", env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            session = poll(
                lambda: find_session_id(api_request(
                    port, auth, "/api/session", {"title": "Loopback attach boundary"}
                )),
                25, "OpenCode attach target session",
            )
            session_path = "/api/session/" + session
            api_request(port, auth, session_path + "/prompt", {"text": TOOL_PROMPT})
            poll(
                lambda: REPLY in json.dumps(api_request(port, auth, session_path + "/message"))
                or REPLY_DONE in json.dumps(api_request(port, auth, session_path + "/message")),
                25, "denied-edit server turn",
            )
            assert not (root / "project/created-by-host.txt").exists(), "Denied host write occurred"
            assert provider.requests and all(r["authorized"] for r in provider.requests), provider.requests
            exposed = any(
                {"write", "edit"} & set(request["tools"])
                for request in provider.requests
            )
            if exposed:
                assert provider.actions, "Model was not offered the denied write path"
                assert REPLY_DONE in json.dumps(
                    api_request(port, auth, session_path + "/message")
                )
            else:
                assert not provider.actions, provider.actions

            provider.requests.clear()
            provider.actions.clear()
            command = remote_tasks.native_server_command(binary, url)
            ux.terminal(
                command + ["--prompt", PLAIN_PROMPT],
                root, env, root / "calls", display_model="Auto",
                turns=[(PLAIN_PROMPT, REPLY)],
            )
            assert provider.requests and all(r["authorized"] for r in provider.requests)
            assert any(r.get("model") for r in provider.requests)
            def fresh_attached_session():
                sessions = api_request(port, auth, "/api/session")
                ids = set(re.findall(r"\bses_[A-Za-z0-9_-]+", json.dumps(sessions)))
                for sid in ids - {session}:
                    history = json.dumps(api_request(port, auth, f"/api/session/{sid}/message"))
                    if PLAIN_PROMPT in history and REPLY in history:
                        return sid
            poll(fresh_attached_session, 10, "attached turn in server history")
            assert not provider.actions
            assert not (root / "project/created-by-host.txt").exists(), "Attach wrote the denied file"
            assert token not in config_path.read_text(), "Fixture credential leaked into config"
            assert poll(
                lambda: isolated_state_contains(root, session),
                10, "session state under isolated XDG/HOME after attach",
            ), "Session state was not found under isolated temp directories"
            print(
                "Loopback attach reached the disposable serve instance with isolated auth; "
                "the denied-edit approval boundary kept the worktree unchanged "
                f"(edit/write tools exposed={exposed}).",
                flush=True,
            )
        except BaseException:
            log.flush()
            log.seek(0)
            print("\n".join(log.read().splitlines()[-16:]), flush=True)
            raise
        finally:
            stop_process(process)


# --- simulated managed worker fixture ---


safe_child = remote_tasks.safe_child
SimulatedWorkerStore = remote_tasks.SimulatedWorkerStore
WorkerServer = remote_tasks.WorkerServer
WorkerHandler = remote_tasks.WorkerHandler
start_worker = remote_tasks.start_worker
stop_worker = remote_tasks.stop_worker
request_json = remote_tasks.request_json

# --- simulated worker scenario ---


def simulated_worker_lifecycle():
    """Run the opt-in loopback-only simulated lifecycle from gateway/remote_tasks.py."""
    report = remote_tasks.simulated_worker_lifecycle()
    assert report["mode"] == "simulated-loopback-only"
    assert report["execution_owner"] == "local-mac"
    assert report["remote_execution_enabled"] is False
    assert report["shell_used"] is False
    assert report["tasks"]["completed"]["status"] == "completed"
    assert report["tasks"]["completed"]["attempts"] == 1
    assert report["tasks"]["completed"]["disconnect_outcome"] == "outcome-unknown"
    assert report["tasks"]["completed"]["idempotent_replay"] is True
    assert report["tasks"]["completed"]["teardown"] == "torn_down"
    assert report["tasks"]["cancelled"] == {"status": "cancelled", "start_conflict": 409}
    assert report["tasks"]["failed"]["status"] == "failed"
    assert report["tasks"]["failed"]["attempts"] == 1
    assert report["tasks"]["failed"]["idempotent_replay"] is True
    assert report["unreachable_status"] == {
        "status": "outcome-unknown",
        "reachable": False,
        "retry_allowed": False,
    }
    assert report["credentials"] == {"task_scoped": True, "plaintext_persisted": False}
    assert report["review"]["source_unchanged"] is True
    assert report["review"]["staged_outside_source"] is True
    assert report["teardown"]["repeated_safe"] is True
    assert report["teardown"]["checkout_removed"] is True
    assert report["teardown"]["source_notes_unchanged"] is True
    assert "worker-task-" not in json.dumps(report)
    print(
        "Simulated managed pilot fixture passed isolated provisioning, status, "
        "disconnect recovery, unreachable/failed visibility, retry-safe idempotency, "
        "cancellation, diff/artifact retrieval, scoped credentials, path enforcement, "
        "review gating and teardown.",
        flush=True,
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=default_binary())
    args = parser.parse_args()
    if not args.binary:
        parser.error("Supply --binary /path/to/opencode (verified OpenCode 2.7.0 or later required)")
    binary = Path(args.binary).absolute()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"OpenCode binary is not an executable file: {binary}")
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    probe_cli(binary)
    native_capabilities(binary)
    simulated_worker_lifecycle()
    print(
        "Remote tasks capability check completed with simulated local lifecycle only.",
        flush=True,
    )


if __name__ == "__main__":
    main()
