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
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

SOURCE = Path(__file__).resolve().parent
GATEWAY = SOURCE.parent
if str(GATEWAY) not in sys.path:
    sys.path.insert(0, str(GATEWAY))
import context_usage

TOKENS_IN = 137
TOKENS_OUT = 11
REPLY = "Fixture context usage reply."
CLI_PROMPT = "Fixture CLI usage probe."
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
            "general": {"model": "local-gateway/auto#high"},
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


def run_cli(binary, root, env, prompt, model):
    result = subprocess.run(
        [str(binary), "run", "--standalone", "--format", "json",
         "--title", "Context usage fixture", "--model", model, prompt],
        cwd=root / "project", env=env, stdin=subprocess.DEVNULL,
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
        assert audit["requests"][0]["observed_sampling"]["reasoning_effort"] == "low"
        assert CLI_PROMPT not in json.dumps(audit), "Sampling audit retained prompt text"

        # Unsupported variant fails before any provider request.
        before = len(provider.requests)
        bad_result, _ = run_cli(
            binary, root, env, "Fixture rejected variant probe.",
            f"local-gateway/auto#{UNSUPPORTED_VARIANT}")
        bad_output = bad_result.stdout + bad_result.stderr
        assert bad_result.returncode != 0, bad_output[-1200:]
        assert UNSUPPORTED_VARIANT in bad_output.lower(), bad_output[-1200:]
        assert len(provider.requests) == before, "Unsupported variant reached provider"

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
        status_result = subprocess.run(
            [sys.executable, "-B", str(GATEWAY / "context_usage.py"), "status",
             "--config", str(config_path), "--usage", str(usage_path),
             "--session", session, "--limit-usd", "0.75",
             "--next-dispatch-usd", "0.1", "--stop-on-limit"],
            capture_output=True, text=True, timeout=30)
        assert status_result.returncode == 3, (status_result.returncode, status_result.stderr)
        status = json.loads(status_result.stdout)
        assert status["dispatch"]["decision"] == "stop", status["dispatch"]
        assert status["usage"]["tokens"]["prompt_tokens"]["total"] == TOKENS_IN + 19

        # Requested recap is local, names pending decisions and active work,
        # and makes no provider call or compaction.
        sprint_path = root / "handoff.md"
        sprint_path.write_text(
            "# Sprint handoff\n## Decisions\n- [ ] Pending decision: keep recap local.\n"
            "## Work State\n### Active\n- Verify OpenCode probe.\n")
        before_recap = len(provider.requests)
        recap_result = subprocess.run(
            [sys.executable, "-B", str(GATEWAY / "context_usage.py"), "recap",
             "--sprint", str(sprint_path), "--session", session],
            capture_output=True, text=True, timeout=30)
        assert recap_result.returncode == 0, (recap_result.returncode, recap_result.stderr)
        recap = json.loads(recap_result.stdout)
        assert "Pending decision: keep recap local." in recap["pending_decisions"], recap
        assert "Verify OpenCode probe." in recap["active_work"], recap
        assert recap["provider_calls"] == 0 and recap["compaction_performed"] is False
        assert len(provider.requests) == before_recap, "Recap triggered a provider request"
        print(f"OpenCode {version or 'unknown'} context usage fixture passed: null limits, "
              "supported/unsupported variants, CLI/API tokens, advisory stop and local recap.")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
