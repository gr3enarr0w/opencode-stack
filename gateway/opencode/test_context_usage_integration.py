"""Exercise context usage diagnostics against an isolated OpenCode fixture.

The fixture uses only a disposable HOME/XDG profile, a loopback stub provider
and local files. It verifies missing limits, model variants, native CLI/API
token usage, parent/child aggregation with an advisory stop, and local recap
without any provider call from the diagnostics module.
"""
from __future__ import annotations

import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import secrets
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

SOURCE = Path(__file__).resolve().parent
GATEWAY = SOURCE.parent
sys.path[:0] = [str(SOURCE), str(GATEWAY)]
import context_usage
from mini_screen import MiniScreen

TOKENS_IN = 137
TOKENS_OUT = 11
REPLY = "Fixture context usage reply."
CLI_PROMPT = "Fixture CLI usage probe."
AGENT_PROMPT = "Fixture agent body probe."
SWITCH_PROMPT = "Fixture model switch probe."
API_PROMPT = "Fixture API usage probe."
UNSUPPORTED_VARIANT = "unsupported"


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and part.get("type") == "text")
    return ""


def user_texts(body):
    return [message_text(message.get("content")).strip()
            for message in body.get("messages", [])
            if message.get("role") == "user"]


def exact_requests(server, prompt):
    return [entry for entry in server.requests
            if prompt in user_texts(entry["body"])]


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append({
            "body": data,
            "headers": {key.lower(): value for key, value in self.headers.items()},
        })
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        meta = {
            "id": "chatcmpl-context-" + secrets.token_hex(4),
            "object": "chat.completion.chunk",
            "created": 1,
            "model": data.get("model", "auto"),
        }
        for payload in (
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": REPLY},
                          "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": TOKENS_IN,
                                      "completion_tokens": TOKENS_OUT,
                                      "total_tokens": TOKENS_IN + TOKENS_OUT}},
        ):
            self.wfile.write(("data: " + json.dumps({**meta, **payload}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def fixture_config(port):
    return {
        "default_agent": "orchestrator",
        "model": "local-gateway/auto",
        "small_model": "local-gateway/auto",
        "enabled_providers": ["local-gateway"],
        "providers": {
            "local-gateway": {
                "name": "Local Gateway",
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {
                    "baseURL": f"http://127.0.0.1:{port}/v1",
                    "apiKey": "fixture-only",
                },
                "models": {
                    "auto": {
                        "name": "Auto",
                        "limit": {"context": 65536, "input": 57344, "output": 8192},
                        "capabilities": {
                            "tools": True, "input": ["text"], "output": ["text"],
                        },
                        "variants": [
                            {"id": "low", "body": {"reasoning_effort": "low"}},
                            {"id": "high", "body": {"reasoning_effort": "high"}},
                        ],
                    },
                    "nolimit": {
                        "name": "No Limits",
                        "capabilities": {
                            "tools": True, "input": ["text"], "output": ["text"],
                        },
                    },
                },
            },
        },
        "agents": {
            "orchestrator": {"mode": "primary"},
            "general": {
                "mode": "primary",
                "model": "local-gateway/auto#high",
                "body": {"temperature": 0.25},
            },
        },
        "compaction": {
            "auto": True, "buffer": "20%", "keep": {"tokens": 12000}, "prune": False,
        },
        "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
    }


def fixture_env(root):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "OPENCODE_CONFIG": str(root / "config/opencode/opencode.json"),
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }
    env.update({f"XDG_{name.upper()}_HOME": str(root / name)
                for name in ("config", "data", "cache", "state")})
    return env


PALETTE_OPEN_TERMS = (
    "commands", "command palette", "search commands", "new session",
    "session list", "model list", "agent list", "switch model",
    "compact", "export", "undo", "redo", "help", "exit",
)
CURSOR_QUERY = b"\x1b[6n"


def _screen_lines(screen):
    return [" ".join(line.split()) for line in screen.splitlines() if line.strip()]


def _looks_like_palette(screen, before):
    """Repository TUI probe convention: real palette rows appear after a key."""
    if not screen or screen == before:
        return False
    previous = set(_screen_lines(before))
    new_lines = [line for line in _screen_lines(screen) if line not in previous]
    if len(new_lines) < 2:
        return False
    hits = sum(1 for line in new_lines
               if any(term in line.lower() for term in PALETTE_OPEN_TERMS))
    return hits >= 2


def _screen_text(screen):
    return "\n".join("".join(row).rstrip() for row in screen.lines)


def probe_command_palette(binary, root, env):
    """Open the native command palette in a disposable PTY and inspect drawn text."""
    master, slave = pty.openpty()
    try:
        import fcntl
        import termios
        import tty
        tty.setraw(slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 36, 120, 0, 0))
        process = subprocess.Popen(
            [str(binary), "--standalone"], cwd=root / "project", env=env,
            stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
            close_fds=True,
        )
        os.close(slave)
        slave = None
        raw = bytearray()
        screen = MiniScreen()
        cursor_screen = MiniScreen()
        cursor_scan = 0
        screen_offset = 0

        def pump(timeout):
            nonlocal cursor_scan, screen_offset
            ready, _, _ = select.select([master], [], [], timeout)
            if not ready:
                return False
            try:
                chunk = os.read(master, 65536)
            except OSError:
                return False
            if not chunk:
                return False
            raw.extend(chunk)
            while True:
                index = raw.find(CURSOR_QUERY, cursor_scan)
                if index < 0:
                    cursor_scan = max(cursor_scan, len(raw) - (len(CURSOR_QUERY) - 1))
                    break
                end = index + len(CURSOR_QUERY)
                if screen_offset < end:
                    cursor_screen.feed(bytes(raw[screen_offset:end]))
                    screen_offset = end
                row = min(36, cursor_screen.row + 1)
                column = min(120, cursor_screen.column + 1)
                cursor_scan = end
                try:
                    os.write(master, f"\x1b[{row};{column}R".encode())
                except OSError:
                    pass
            if screen_offset < len(raw):
                cursor_screen.feed(bytes(raw[screen_offset:]))
                screen_offset = len(raw)
            screen.feed(chunk)
            return True

        def drain(seconds):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                if not pump(min(0.1, max(0.01, deadline - time.monotonic()))):
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

        def screen_text():
            return _screen_text(screen)

        try:
            drain(2.0)
            attempts = {}
            for label, key in (("ctrl+p", b"\x10"), ("ctrl+k", b"\x0b")):
                before = screen_text()
                os.write(master, key)
                drain(1.2)
                opened = screen_text()
                palette_open = _looks_like_palette(opened, before)
                opened_evidence = context_usage.palette_evidence(opened)
                attempt = {
                    "opened": opened_evidence,
                    "observed_rows": opened_evidence["observed_rows"][:10],
                    "palette_open": palette_open,
                }
                if palette_open:
                    # Search only inside a detected palette; never type into
                    # the normal composer when hovered/pressed keys did not open it.
                    before_search = opened
                    os.write(master, b"budget")
                    drain(1.2)
                    searched = screen_text()
                    changed = searched != before_search
                    attempt["searched_budget"] = context_usage.palette_evidence(
                        searched, searched=changed)
                    # Toggle the palette closed, falling back to Escape only
                    # while the palette is still visibly open.
                    os.write(master, key)
                    drain(0.4)
                    if _looks_like_palette(screen_text(), before):
                        os.write(master, b"\x1b")
                        drain(0.4)
                    if _looks_like_palette(screen_text(), before):
                        os.write(master, b"\x1b")
                        drain(0.4)
                attempts[label] = attempt
        finally:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        return {"attempts": attempts}
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)


def run_cli(binary, root, env, prompt, model=None, agent=None):
    command = [str(binary), "run", "--standalone", "--format", "json",
               "--title", "Context usage fixture"]
    if agent:
        command += ["--agent", agent]
    if model:
        command += ["--model", model]
    command.append(prompt)
    result = subprocess.run(
        command, cwd=root / "project", env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=60,
    )
    events = []
    for line in result.stdout.splitlines():
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return result, events


def run_status(config_path, *args):
    result = subprocess.run(
        [sys.executable, "-B", str(GATEWAY / "context_usage.py"), "status",
         "--config", str(config_path), *args],
        capture_output=True, text=True, timeout=30,
    )
    report = json.loads(result.stdout) if result.stdout.strip() else None
    return result, report


def find_session(value):
    if isinstance(value, dict):
        ident = value.get("id")
        if isinstance(ident, str) and ident.startswith("ses_"):
            return ident
        values = value.values()
    elif isinstance(value, list):
        values = value
    else:
        return None
    return next((found for item in values if (found := find_session(item))), None)


def poll(read, seconds=25):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = read()
            if result:
                return result
        except (URLError, OSError):
            pass
        time.sleep(0.2)
    return None


def probe_api_usage(binary, root, env, provider):
    password = secrets.token_urlsafe(24)
    auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    opener = build_opener(ProxyHandler({}))

    def api(path, data=None):
        request = Request(
            f"http://127.0.0.1:{port}" + path,
            None if data is None else json.dumps(data).encode(),
            {"Content-Type": "application/json", "Authorization": auth},
        )
        with opener.open(request, timeout=10) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}

    api_env = {**env, "OPENCODE_PASSWORD": password}
    with (root / "server.log").open("w") as log:
        process = subprocess.Popen(
            [str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
            cwd=root / "project", env=api_env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            session = poll(lambda: find_session(
                api("/api/session", {"title": "Context usage API fixture"})), 20)
            assert session, "Isolated OpenCode API server did not start"
            ref = "/api/session/" + session
            api(ref + "/prompt", {"text": API_PROMPT})
            assert poll(lambda: exact_requests(provider, API_PROMPT), 20), (
                "No provider request for API prompt")
            assert poll(lambda: REPLY in json.dumps(api(ref + "/message")), 20), (
                "No API assistant reply")
            history = api(ref + "/message")
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    return session, history


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary",
                        default=os.environ.get("OPENCODE_TEST_BINARY",
                                               str(Path.home() / ".local/bin/opencode")))
    args = parser.parse_args()
    binary = Path(args.binary).expanduser().absolute()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"Not an executable file: {binary}")
    with tempfile.TemporaryDirectory(prefix="opencode-context-usage-") as temp, \
            ThreadingHTTPServer(("127.0.0.1", 0), Model) as provider:
        provider.requests = []
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        root = Path(temp)
        for name in ("home", "config/opencode", "project", "data", "cache", "state"):
            (root / name).mkdir(parents=True, exist_ok=True)
        config_path = root / "config/opencode/opencode.json"
        config = fixture_config(provider.server_port)
        config_path.write_text(json.dumps(config))
        env = fixture_env(root)
        version = subprocess.run([str(binary), "--version"], env=env, capture_output=True,
                                 text=True, timeout=30).stdout.strip()

        # Missing limits, supported variants and unsupported variants.
        missing = context_usage.capacity_status(config, model="local-gateway/nolimit",
                                                used_tokens=512)
        assert missing["limits"] == {"context": None, "input": None, "output": None}, missing
        assert missing["remaining_tokens"] is None and missing["over_limit_tokens"] is None, missing
        assert "context_limit" in missing["missing"], missing
        absent = context_usage.capacity_status(config, model="local-gateway/absent")
        assert absent["model_configured"] is False and absent["limits"] == {
            "context": None, "input": None, "output": None}, absent
        supported = context_usage.capacity_status(config, model="local-gateway/auto#low",
                                                  used_tokens=1024)
        assert supported["variant_supported"] is True, supported
        assert supported["variant_body"] == {"reasoning_effort": "low"}, supported
        assert supported["remaining_tokens"] == 65536 - 1024, supported
        unsupported = context_usage.capacity_status(
            config, model=f"local-gateway/auto#{UNSUPPORTED_VARIANT}")
        assert unsupported["variant_supported"] is False, unsupported
        assert unsupported["variant_body"] is None and "variant" in unsupported["missing"], unsupported

        # Supported variant reaches the synthetic provider with effective effort.
        low_result, low_events = run_cli(
            binary, root, env, CLI_PROMPT, "local-gateway/auto#low")
        assert low_result.returncode == 0, (low_result.returncode, low_result.stderr[-1200:])
        low_requests = exact_requests(provider, CLI_PROMPT)
        assert low_requests, "Supported CLI variant made no provider request"
        assert low_requests[-1]["body"].get("reasoning_effort") == "low", low_requests[-1]["body"]
        cli_usage = context_usage.token_usage_from_events(low_events)
        assert cli_usage is not None, low_events
        assert cli_usage["prompt_tokens"] == TOKENS_IN, cli_usage
        assert cli_usage["output_tokens"] == TOKENS_OUT, cli_usage
        audit = context_usage.audit_sampling(config, [{
            "agent": "orchestrator",
            "model_ref": "local-gateway/auto#low",
            "body": low_requests[-1]["body"],
        }])
        assert audit["complete"] and audit["matched"] == 1, audit
        low_body = low_requests[-1]["body"]
        low_detail = audit["requests"][0]
        assert low_detail["observed_sampling"]["reasoning_effort"] == "low"
        assert low_detail["configured_output_limit"] == 8192, low_detail
        observed_cap = next((field for field in ("max_completion_tokens", "max_tokens")
                             if field in low_body), None)
        if observed_cap is not None:
            assert low_body[observed_cap] == 8192, low_body
            assert low_detail["implicit_output_cap"] == {
                "field": observed_cap, "value": 8192,
            }, low_detail
        else:
            assert low_detail["implicit_output_cap"] is None, low_detail
        assert CLI_PROMPT not in json.dumps(audit), "Sampling audit retained prompt text"

        # Wrong, unconfigured and explicitly overridden caps remain mismatches.
        wrong_cap = context_usage.audit_sampling(config, [{
            "agent": "orchestrator",
            "model_ref": "local-gateway/auto#low",
            "body": {"reasoning_effort": "low", "max_completion_tokens": 4096},
        }])
        assert not wrong_cap["complete"] and wrong_cap["mismatched"] == 1, wrong_cap
        assert wrong_cap["requests"][0]["implicit_output_cap"] is None, wrong_cap
        assert wrong_cap["requests"][0]["unexpected_sampling_fields"] == [
            "max_completion_tokens"], wrong_cap

        unconfigured_config = json.loads(json.dumps(config))
        unconfigured_config["providers"]["local-gateway"]["models"]["auto"]["limit"].pop("output")
        unconfigured_cap = context_usage.audit_sampling(unconfigured_config, [{
            "agent": "orchestrator",
            "model_ref": "local-gateway/auto#low",
            "body": {"reasoning_effort": "low", "max_completion_tokens": 8192},
        }])
        assert not unconfigured_cap["complete"] and unconfigured_cap["mismatched"] == 1, (
            unconfigured_cap)
        assert unconfigured_cap["requests"][0]["unexpected_sampling_fields"] == [
            "max_completion_tokens"], unconfigured_cap

        overridden_config = json.loads(json.dumps(config))
        overridden_config["agents"]["general"]["body"]["max_tokens"] = 4096
        overridden_cap = context_usage.audit_sampling(overridden_config, [{
            "agent": "general",
            "body": {"reasoning_effort": "high", "temperature": 0.25,
                     "max_tokens": 4096, "max_completion_tokens": 8192},
        }])
        assert not overridden_cap["complete"] and overridden_cap["mismatched"] == 1, (
            overridden_cap)
        assert overridden_cap["requests"][0]["implicit_output_cap"] is None, overridden_cap
        assert overridden_cap["requests"][0]["unexpected_sampling_fields"] == [
            "max_completion_tokens"], overridden_cap

        extra_sampling = context_usage.audit_sampling(config, [{
            "agent": "orchestrator",
            "model_ref": "local-gateway/auto#low",
            "body": {"reasoning_effort": "low", "max_completion_tokens": 8192,
                     "temperature": 0.2},
        }])
        assert not extra_sampling["complete"] and extra_sampling["mismatched"] == 1, (
            extra_sampling)
        assert extra_sampling["requests"][0]["unexpected_sampling_fields"] == [
            "temperature"], extra_sampling
        assert extra_sampling["requests"][0]["implicit_output_cap"] == {
            "field": "max_completion_tokens", "value": 8192,
        }, extra_sampling

        config_only = context_usage.audit_sampling(config, [{
            "agent": "orchestrator",
            "model_ref": "local-gateway/auto#low",
            "body": {"reasoning_effort": "low", "max_completion_tokens": 8192,
                     "allowed_openai_params": ["reasoning_effort"]},
        }])
        assert not config_only["complete"] and config_only["mismatched"] == 1, config_only
        assert config_only["requests"][0]["unexpected_sampling_fields"] == [
            "allowed_openai_params"], config_only

        # Switching to the fixture general agent routes its configured model.
        # OpenCode 2.6.7 forwards the variant's reasoning_effort and implicit
        # output cap but omits the configured agent-body temperature; the audit
        # must flag that missing configured field as a mismatch.
        agent_result, agent_events = run_cli(
            binary, root, env, AGENT_PROMPT, agent="general")
        assert agent_result.returncode == 0, (agent_result.returncode, agent_result.stderr[-1200:])
        agent_requests = exact_requests(provider, AGENT_PROMPT)
        assert agent_requests, "Agent-level fixture made no provider request"
        agent_body = agent_requests[-1]["body"]
        assert agent_body.get("reasoning_effort") == "high", agent_body
        assert "temperature" not in agent_body, agent_body
        agent_usage = context_usage.token_usage_from_events(agent_events)
        assert agent_usage is not None, agent_events
        agent_capacity = context_usage.capacity_status(
            config, agent="general", used_tokens=agent_usage["prompt_tokens"])
        assert agent_capacity["active_agent"] == "general", agent_capacity
        assert agent_capacity["model_ref"] == "local-gateway/auto#high", agent_capacity
        assert agent_capacity["used_tokens"] == TOKENS_IN, agent_capacity
        assert agent_capacity["remaining_tokens"] == 65536 - TOKENS_IN, agent_capacity
        assert agent_capacity["variant_body"] == {"reasoning_effort": "high"}, agent_capacity
        agent_status_result, agent_status = run_status(
            config_path, "--agent", "general",
            "--used-tokens", str(agent_usage["prompt_tokens"]))
        assert agent_status_result.returncode == 0, (
            agent_status_result.returncode, agent_status_result.stderr[-1200:])
        assert agent_status["capacity"]["active_agent"] == "general", agent_status["capacity"]
        assert agent_status["capacity"]["model_ref"] == "local-gateway/auto#high", (
            agent_status["capacity"])
        assert agent_status["capacity"]["used_tokens"] == TOKENS_IN, agent_status["capacity"]
        assert agent_status["capacity"]["remaining_tokens"] == 65536 - TOKENS_IN, (
            agent_status["capacity"])
        assert agent_status["capacity"]["variant_body"] == {
            "reasoning_effort": "high"}, agent_status["capacity"]
        agent_audit = context_usage.audit_sampling(config, [{
            "agent": "general",
            "body": agent_body,
        }])
        assert not agent_audit["complete"] and agent_audit["mismatched"] == 1, agent_audit
        observed_agent = agent_audit["requests"][0]
        assert observed_agent["status"] == "mismatch", observed_agent
        assert observed_agent["observed_sampling"]["reasoning_effort"] == "high"
        assert "temperature" not in observed_agent["observed_sampling"], observed_agent
        assert observed_agent["missing_fields"] == ["temperature"], observed_agent
        assert observed_agent["omitted_fields"] == ["temperature"], observed_agent
        assert observed_agent["effective_sampling"] == {
            "reasoning_effort": "high", "temperature": 0.25,
        }, observed_agent
        assert observed_agent["observed_sampling"].get("temperature") is None, observed_agent
        assert observed_agent["mismatches"] == [], observed_agent
        configured_agent_capacity = context_usage.capacity_status(config, agent="general")
        assert configured_agent_capacity["effective_sampling"] == {
            "reasoning_effort": "high", "temperature": 0.25,
        }, configured_agent_capacity
        assert observed_agent["configured_output_limit"] == 8192, observed_agent
        assert observed_agent["expected_wire_body"] == {
            "reasoning_effort": "high", "temperature": 0.25,
        }, observed_agent
        agent_cap = next((field for field in ("max_completion_tokens", "max_tokens")
                          if field in agent_body), None)
        if agent_cap is not None:
            assert agent_body[agent_cap] == 8192, agent_body
            assert observed_agent["implicit_output_cap"] == {
                "field": agent_cap, "value": 8192,
            }, observed_agent
        else:
            assert observed_agent["implicit_output_cap"] is None, observed_agent

        # A synthetic body that also carries the configured agent temperature
        # verifies the good exact-match path for audit_sampling.
        synthetic_agent_body = dict(agent_body)
        synthetic_agent_body["temperature"] = 0.25
        synthetic_audit = context_usage.audit_sampling(config, [{
            "agent": "general",
            "body": synthetic_agent_body,
        }])
        assert synthetic_audit["complete"] and synthetic_audit["matched"] == 1, synthetic_audit
        synthetic_detail = synthetic_audit["requests"][0]
        assert synthetic_detail["status"] == "match", synthetic_detail
        expected_sampling = {"reasoning_effort": "high", "temperature": 0.25}
        if agent_cap is not None:
            expected_sampling[agent_cap] = 8192
        assert synthetic_detail["observed_sampling"] == expected_sampling, synthetic_detail
        assert synthetic_detail["missing_fields"] == [], synthetic_detail
        assert synthetic_detail["omitted_fields"] == [], synthetic_detail
        assert synthetic_detail["mismatches"] == [], synthetic_detail
        assert synthetic_detail["expected_wire_body"] == {
            "reasoning_effort": "high", "temperature": 0.25,
        }, synthetic_detail
        if agent_cap is not None:
            assert synthetic_detail["implicit_output_cap"] == {
                "field": agent_cap, "value": 8192,
            }, synthetic_detail
        else:
            assert synthetic_detail["implicit_output_cap"] is None, synthetic_detail

        # An actual model switch reports unknown capacity explicitly.
        switch_result, switch_events = run_cli(
            binary, root, env, SWITCH_PROMPT, model="local-gateway/nolimit")
        assert switch_result.returncode == 0, (
            switch_result.returncode, switch_result.stderr[-1200:])
        switch_requests = exact_requests(provider, SWITCH_PROMPT)
        assert switch_requests, "Model switch made no provider request"
        switch_usage = context_usage.token_usage_from_events(switch_events)
        assert switch_usage is not None, switch_events
        switch_capacity = context_usage.capacity_status(
            config, model="local-gateway/nolimit",
            used_tokens=switch_usage["prompt_tokens"])
        assert switch_capacity["active_agent"] == "orchestrator", switch_capacity
        assert switch_capacity["model_ref"] == "local-gateway/nolimit", switch_capacity
        assert switch_capacity["used_tokens"] == TOKENS_IN, switch_capacity
        assert switch_capacity["limits"] == {
            "context": None, "input": None, "output": None}, switch_capacity
        assert switch_capacity["remaining_tokens"] is None, switch_capacity
        assert "context_limit" in switch_capacity["missing"], switch_capacity
        switch_status_result, switch_status = run_status(
            config_path, "--model", "local-gateway/nolimit",
            "--used-tokens", str(switch_usage["prompt_tokens"]))
        assert switch_status_result.returncode == 0, (
            switch_status_result.returncode, switch_status_result.stderr[-1200:])
        switch_display = switch_status["capacity"]
        assert switch_display["active_agent"] == "orchestrator", switch_display
        assert switch_display["model_ref"] == "local-gateway/nolimit", switch_display
        assert switch_display["used_tokens"] == TOKENS_IN, switch_display
        assert switch_display["remaining_tokens"] is None, switch_display
        assert switch_display["limits"]["context"] is None, switch_display
        assert "context_limit" in switch_display["missing"], switch_display

        # Unsupported variant fails before any provider request.
        before = len(provider.requests)
        bad_result, _ = run_cli(
            binary, root, env, "Fixture rejected variant probe.",
            f"local-gateway/auto#{UNSUPPORTED_VARIANT}")
        bad_output = bad_result.stdout + bad_result.stderr
        assert bad_result.returncode != 0, bad_output[-1200:]
        assert UNSUPPORTED_VARIANT in bad_output.lower(), bad_output[-1200:]
        assert len(provider.requests) == before, "Unsupported variant reached provider"

        # Native disposable PTY command-palette probe for budget/cost controls.
        palette = probe_command_palette(binary, root, env)
        palette_attempts = palette["attempts"]
        for label, attempt in palette_attempts.items():
            assert isinstance(attempt["observed_rows"], list), (label, attempt)
            assert isinstance(attempt["opened"]["palette_observed"], bool), (label, attempt)
            assert isinstance(attempt["opened"]["query_seen"], bool), (label, attempt)
            assert isinstance(attempt["opened"]["no_match"], bool), (label, attempt)
        assert set(palette_attempts) == {"ctrl+p", "ctrl+k"}, palette
        for label, attempt in palette_attempts.items():
            assert "searched_budget" not in attempt or attempt["palette_open"], (
                label, attempt)
            for stage, report in attempt.items():
                if stage in ("palette_open", "observed_rows"):
                    continue
                assert report["status"] in ("supported", "not_observed", "unsupported"), (
                    label, stage, report)
                assert isinstance(report["visible_actions"], list), (
                    label, stage, report)
                if report["status"] != "supported":
                    assert report["visible_actions"] == [], (label, stage, report)
                else:
                    assert report["visible_actions"], (label, stage, report)

        # Native API message history also exposes the same token accounting.
        session, history = probe_api_usage(binary, root, env, provider)
        api_usage = context_usage.token_usage_from_messages(history)
        assert api_usage is not None, history
        assert api_usage["prompt_tokens"] == TOKENS_IN, api_usage
        assert api_usage["output_tokens"] == TOKENS_OUT, api_usage

        # Parent/child usage aggregation and advisory dispatch stop.
        rows = [
            {"session": session, "prompt_tokens": api_usage["prompt_tokens"],
             "output_tokens": api_usage["output_tokens"], "billed_usd": 0.4},
            {"session": "ses_fixture_child", "parent_session": session,
             "prompt_tokens": 19, "output_tokens": 3, "billed_usd": 0.3},
        ]
        aggregate = context_usage.aggregate_usage(
            rows, root=session, group_by="session", limit_usd=0.75,
            next_dispatch_usd=0.1)
        assert aggregate["root_known"] and aggregate["scope"] == "root", aggregate
        assert aggregate["total"]["row_count"] == 2, aggregate["total"]
        assert aggregate["total"]["tokens"]["prompt_tokens"]["total"] == TOKENS_IN + 19
        assert aggregate["total"]["tokens"]["output_tokens"]["total"] == TOKENS_OUT + 3
        assert aggregate["dispatch"]["decision"] == "stop", aggregate["dispatch"]
        assert aggregate["dispatch"]["reason"] == "projected_at_or_above_limit"
        assert aggregate["dispatch"]["advisory"] is True
        assert aggregate["dispatch"]["enforced"] is False
        assert aggregate["dispatch"]["overshoot_risk"] is True
        assert abs(aggregate["dispatch"]["overshoot_usd"] - 0.05) < 1e-9
        assert aggregate["dispatch"]["cost_basis"] == "billed_usd"
        continue_decision = context_usage.aggregate_usage(
            rows, root=session, group_by="session", limit_usd=1.0,
            next_dispatch_usd=0.1)
        assert continue_decision["dispatch"]["decision"] == "continue"
        assert continue_decision["dispatch"]["overshoot_risk"] is False

        usage_path = root / "usage.jsonl"
        usage_path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        session_hash = context_usage.reference("session", session)
        receipt_rows = [
            {"event": "request", "session": session_hash, "id": "primary",
             "kind": "primary", "alias": "auto", "messages": 3, "tools": 5},
            {"event": "response", "session": session_hash, "id": "primary",
             "status": 200, "latency_ms": 50.0},
            {"event": "request", "session": session_hash, "id": "summary",
             "kind": "compaction", "stage": "summary", "alias": "auto",
             "messages": 11, "tools": 7, "at": "2026-01-01T00:00:00Z"},
            {"event": "response", "session": session_hash, "id": "summary",
             "status": 200, "latency_ms": 321.0},
            {"event": "request",
             "session": context_usage.reference("session", "ses_other_fixture"),
             "id": "other", "kind": "summary", "stage": "summary"},
        ]
        receipts_path = root / "compaction.jsonl"
        receipts_path.write_text(
            "\n".join(json.dumps(row) for row in receipt_rows) + "\n")
        status_result = subprocess.run(
            [sys.executable, "-B", str(GATEWAY / "context_usage.py"), "status",
             "--config", str(config_path), "--usage", str(usage_path),
             "--receipts", str(receipts_path),
             "--session", session, "--limit-usd", "0.75",
             "--next-dispatch-usd", "0.1", "--stop-on-limit"],
            capture_output=True, text=True, timeout=30)
        assert status_result.returncode == 3, (status_result.returncode, status_result.stderr)
        status = json.loads(status_result.stdout)
        assert status["dispatch"]["decision"] == "stop", status["dispatch"]
        assert status["usage"]["tokens"]["prompt_tokens"]["total"] == TOKENS_IN + 19
        compaction = status["compaction"]
        assert compaction["observed"] is True, compaction
        assert compaction["summary_request_count"] == 1, compaction
        assert compaction["session_filtered"] is True, compaction
        assert compaction["latest"]["kind"] == "compaction", compaction["latest"]
        assert compaction["latest"]["stage"] == "summary", compaction["latest"]
        assert compaction["latest"]["messages"] == 11, compaction["latest"]
        assert compaction["latest"]["tools"] == 7, compaction["latest"]
        assert compaction["latest"]["status"] == 200, compaction["latest"]
        assert compaction["latest"]["latency_ms"] == 321.0, compaction["latest"]
        assert status["task_budget"]["limit_usd"] == 0.75, status["task_budget"]
        assert status["task_budget"]["dispatch"]["decision"] == "stop", (
            status["task_budget"])
        assert status["task_budget"]["usage"]["tokens"]["prompt_tokens"]["total"] == (
            TOKENS_IN + 19), status["task_budget"]
        assert session not in status_result.stdout, "Status leaked the raw session identifier"

        # Requested recap is local, names pending decisions and active work,
        # and makes no provider call or compaction.
        sprint_path = root / "handoff.md"
        sprint_path.write_text(
            "# Sprint handoff\n## Decisions\n- [ ] Pending decision: keep recap local.\n"
            "## Work State\n### Active\n- Verify OpenCode probe.\n")
        summary_path = root / "summary.md"
        summary_path.write_text(
            "## Decisions\n- [ ] Unresolved decision: confirm recap scope.\n"
            "## Work State\n### Active\n- Recheck fixture capacity after compaction.\n")
        before_recap = len(provider.requests)
        before_receipts = receipts_path.read_text()
        before_compaction = context_usage.latest_compaction(
            [json.loads(line) for line in before_receipts.splitlines() if line.strip()],
            session=session)
        recap_result = subprocess.run(
            [sys.executable, "-B", str(GATEWAY / "context_usage.py"), "recap",
             "--sprint", str(sprint_path), "--summary", str(summary_path),
             "--session", session],
            capture_output=True, text=True, timeout=30)
        assert recap_result.returncode == 0, (recap_result.returncode, recap_result.stderr)
        recap = json.loads(recap_result.stdout)
        assert "Pending decision: keep recap local." in recap["pending_decisions"], recap
        assert "Unresolved decision: confirm recap scope." in recap["pending_decisions"], recap
        assert "Verify OpenCode probe." in recap["active_work"], recap
        assert "Recheck fixture capacity after compaction." in recap["active_work"], recap
        assert recap["provider_calls"] == 0 and recap["compaction_performed"] is False
        assert len(provider.requests) == before_recap, "Recap triggered a provider request"
        assert receipts_path.read_text() == before_receipts, (
            "Recap modified compaction receipts")
        after_compaction = context_usage.latest_compaction(
            [json.loads(line) for line in receipts_path.read_text().splitlines()
             if line.strip()], session=session)
        assert after_compaction == before_compaction, (
            "Recap changed the observed compaction state")
        ctrl_p = palette_attempts["ctrl+p"]
        ctrl_k = palette_attempts["ctrl+k"]["opened"]
        searched_budget = ctrl_p.get("searched_budget") or {
            "status": "not_observed", "visible_actions": []}
        print(f"OpenCode {version or 'unknown'} context usage fixture passed: null limits, "
              "supported/unsupported variants, agent body, model switch status, CLI/API "
              "tokens, native palette budget/cost controls "
              f"(ctrl+p opened {ctrl_p['opened']['status']} with "
              f"{len(ctrl_p['observed_rows'])} drawn rows, budget search "
              f"{searched_budget['status']} with {len(searched_budget['visible_actions'])} "
              f"visible actions and {len(searched_budget.get('observed_rows', []))} rows, "
              f"ctrl+k {ctrl_k['status']} with "
              f"{len(ctrl_k['visible_actions'])} visible actions), latest compaction, "
              "advisory stop and local recap without compaction.")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
