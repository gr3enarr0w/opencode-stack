#!/usr/bin/env python3
"""Exercise the private streaming gateway from real OpenCode clients.

Uses a disposable HOME/XDG profile, a loopback GatewayAdapter prepared from a
real install_plan preview, a scripted loopback upstream and disposable scoped
credentials. No hosted provider, production profile, personal state or real
secret is used. The second client is an independently launched OpenCode
process using the prepared desktop settings and desktop credential; it is not
the Desktop GUI application.
"""

import argparse
import copy
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

import gateway_stream as gs  # noqa: E402
import install_plan  # noqa: E402
from test_cli_ux import terminal, user_text  # noqa: E402
from test_gateway_stream import IDENTITY, local_plan  # noqa: E402

NETWORK_TOOLS = {"webfetch", "fetch", "websearch", "browse", "browser"}
PERMISSIONS = [
    {"action": "*", "resource": "*", "effect": "deny"},
    {"action": "read", "resource": "*", "effect": "allow"},
]


def tool_text(value):
    if isinstance(value, list):
        return "".join(
            part.get("text", "")
            for part in value
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return value if isinstance(value, str) else ""


class StreamProvider(BaseHTTPRequestHandler):
    """Scripted upstream emitting valid streaming tool and text responses."""

    def log_message(self, *args):
        pass

    def send_stream(self, model, deltas, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        completion_id = "chatcmpl-gateway-stream-" + secrets.token_hex(6)
        meta = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": 1,
            "model": model or "auto",
        }
        for delta in deltas:
            chunk = {
                **meta,
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": None}
                ],
            }
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
            self.wfile.flush()
        chunk = {
            **meta,
            "choices": [
                {"index": 0, "delta": {}, "finish_reason": finish}
            ],
        }
        self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        self.wfile.flush()
        usage = {
            "choices": [],
            "usage": {
                "prompt_tokens": 21,
                "completion_tokens": 5,
                "total_tokens": 26,
            },
        }
        self.wfile.write(b"data: " + json.dumps({**meta, **usage}).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def fail(self, message):
        with self.server.lock:
            if self.server.failure is None:
                self.server.failure = message
        return self.send_stream(
            self.server.last_model,
            [{"role": "assistant", "content": self.server.failure_marker}],
            "stop",
        )

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw)
        except ValueError:
            self.send_error(400)
            return
        if not isinstance(data, dict):
            self.send_error(400)
            return
        model = data.get("model")
        self.server.last_model = model
        tools = {}
        for item in data.get("tools", []) or []:
            function = item.get("function") if isinstance(item, dict) else None
            if not isinstance(function, dict) or not isinstance(
                function.get("name"), str
            ):
                continue
            schema = function.get("parameters", {})
            tools[function["name"]] = schema if isinstance(schema, dict) else {}
        messages = data.get("messages", [])
        users = [
            user_text(message.get("content")).strip()
            for message in messages
            if isinstance(message, dict) and message.get("role") == "user"
        ]
        results = [
            tool_text(message.get("content"))
            for message in messages
            if isinstance(message, dict) and message.get("role") == "tool"
        ]
        prompt = next(
            (
                text
                for text in reversed(users)
                if not text.startswith("<background-result")
            ),
            "",
        )
        record = {
            "path": self.path,
            "headers": {
                name.lower(): value for name, value in self.headers.items()
            },
            "body": data,
            "model": model,
            "prompt": prompt,
            "tools": sorted(tools),
            "tool_results": list(results),
        }
        with self.server.lock:
            self.server.requests.append(record)

        # Title generation carries no tool catalog; never let it count as a turn.
        if not tools:
            return self.send_stream(
                model,
                [{"role": "assistant", "content": "Fixture title"}],
                "stop",
            )

        if self.server.tui_token in prompt:
            if not results:
                schema = tools.get("read")
                if not isinstance(schema, dict):
                    return self.fail("TUI request did not offer the permitted read tool")
                properties = (
                    schema.get("properties", {})
                    if isinstance(schema, dict)
                    else {}
                )
                key = "filePath" if "filePath" in properties else "path"
                arguments = {key: "evidence.txt"}
                call = {
                    "index": 0,
                    "id": "call_gateway_read",
                    "type": "function",
                    "function": {
                        "name": "read",
                        "arguments": json.dumps(arguments),
                    },
                }
                return self.send_stream(
                    model,
                    [{"role": "assistant", "tool_calls": [call]}],
                    "tool_calls",
                )
            combined = "\n".join(results)
            if self.server.tui_evidence not in combined:
                return self.fail(
                    "TUI read result did not contain the evidence sentinel"
                )
            final = self.server.tui_final
            return self.send_stream(
                model,
                [
                    {"role": "assistant", "content": final[:5]},
                    {"content": final[5:]},
                ],
                "stop",
            )

        if self.server.worker_token in prompt:
            return self.send_stream(
                model,
                [{"role": "assistant", "content": self.server.worker_final}],
                "stop",
            )

        return self.send_stream(
            model,
            [{"role": "assistant", "content": "Fixture response"}],
            "stop",
        )


def default_binary():
    if os.environ.get("OPENCODE_TEST_BINARY"):
        return os.environ["OPENCODE_TEST_BINARY"]
    for path in (
        Path.home() / ".local/bin/opencode",
        Path.home()
        / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode",
    ):
        if path.is_file():
            return str(path)
    return shutil.which("opencode")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def prepared_client_config(prepared, surface, default_alias):
    settings = prepared[surface]
    provider = prepared["provider"]
    return {
        "model": f"{provider}/{default_alias}",
        "small_model": f"{provider}/{default_alias}",
        "enabled_providers": [provider],
        "providers": {
            provider: {
                "name": "Local Gateway",
                "package": "@opencode/ai/providers/openai-compatible",
                "env": list(prepared["env"]),
                "settings": {
                    "apiKey": settings["api_key"],
                    "baseURL": prepared["endpoint"],
                },
                "models": {
                    "auto": {
                        "name": "Auto",
                        "capabilities": {
                            "input": ["text"],
                            "output": ["text"],
                            "tools": True,
                        },
                    },
                    "work": {
                        "name": "Work",
                        "capabilities": {
                            "input": ["text"],
                            "output": ["text"],
                            "tools": True,
                        },
                    },
                },
            }
        },
        "policies": copy.deepcopy(settings["policies"]),
        "permissions": copy.deepcopy(PERMISSIONS),
    }


def prepare_client_root(base, name, prepared, surface, default_alias, token):
    root = base / name
    for folder in (
        "home",
        "config/opencode",
        "data",
        "cache",
        "state",
        "project",
    ):
        (root / folder).mkdir(parents=True, exist_ok=True)
    config = prepared_client_config(prepared, surface, default_alias)
    config_path = root / "config/opencode/opencode.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_GATEWAY_KEY": token,
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
    }
    for folder in ("config", "data", "cache", "state"):
        env[f"XDG_{folder.upper()}_HOME"] = str(root / folder)
    raw = config_path.read_bytes()
    assert token not in raw.decode("utf-8")
    assert "{env:OPENCODE_GATEWAY_KEY}" in raw.decode("utf-8")
    return root, env, config_path, raw


def run_cli(binary, root, env, prompt):
    command = [
        str(binary),
        "run",
        "--standalone",
        "--format",
        "json",
        "--title",
        "Gateway stream fixture",
        prompt,
    ]
    result = subprocess.run(
        command,
        cwd=root / "project",
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=90,
    )
    events = []
    for line in result.stdout.splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return result, events


def assert_cli_success(result, events, marker):
    output = result.stdout + result.stderr
    errors = [
        event
        for event in events
        if isinstance(event, dict) and event.get("type") == "error"
    ]
    assert result.returncode == 0 and not errors and marker in output, (
        result.returncode,
        errors,
        output[-1500:],
    )


def assert_cli_denied(result, events):
    output = result.stdout + result.stderr
    errors = [
        event
        for event in events
        if isinstance(event, dict) and event.get("type") == "error"
    ]
    assert result.returncode != 0 or errors, (result.returncode, output[-1500:])
    rendered = (output + "\n" + json.dumps(events)).lower()
    assert (
        "not scoped" in rendered
        or "model_not_granted" in rendered
        or "403" in rendered
    ), rendered[-2000:]


def wait_for_rows(ledger, provider, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with provider.lock:
            request_count = len(provider.requests)
        if len(ledger.rows()) == request_count:
            return ledger.rows()
        time.sleep(0.05)
    with provider.lock:
        request_count = len(provider.requests)
    raise AssertionError(
        f"Expected one accounting row per upstream request, got "
        f"{len(ledger.rows())} rows for {request_count} requests"
    )


def snapshot_requests(provider):
    with provider.lock:
        return list(provider.requests)


def provider_failure(provider):
    with provider.lock:
        return provider.failure


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=default_binary())
    args = parser.parse_args(argv)
    if not args.binary:
        parser.error("Pass --binary /path/to/opencode or set OPENCODE_TEST_BINARY")
    binary = Path(args.binary).absolute()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"OpenCode binary not found: {binary}")

    run = secrets.token_hex(4)
    tui_token = "tui-" + run
    worker_token = "work-" + run
    tui_prompt = f"Read evidence.txt and report the sentinel {tui_token}."
    tui_evidence = "EVID-" + run
    tui_final = "TUI-OK-" + run
    worker_prompt = f"Report the permitted worker route {worker_token}."
    worker_final = "WORK-OK-" + run

    with tempfile.TemporaryDirectory(prefix="opencode-gateway-stream-") as temp, \
            ThreadingHTTPServer(("127.0.0.1", 0), StreamProvider) as provider:
        base = Path(temp).resolve()
        provider.lock = threading.Lock()
        provider.requests = []
        provider.failure = None
        provider.failure_marker = "FIXTURE-FAILED-" + run
        provider.last_model = "auto"
        provider.tui_token = tui_token
        provider.worker_token = worker_token
        provider.tui_evidence = tui_evidence
        provider.tui_final = tui_final
        provider.worker_final = worker_final
        worker = threading.Thread(target=provider.serve_forever, daemon=True)
        worker.start()
        adapter = None
        try:
            upstream_url = f"http://127.0.0.1:{provider.server_port}/v1"
            plan_home = base / "plan-home"
            plan_home.mkdir(mode=0o700)
            for _attempt in range(5):
                port = free_port()
                endpoint = f"http://127.0.0.1:{port}/v1"
                plan = local_plan(endpoint=endpoint)
                plan["services"]["client"]["adopt"] = True
                report = install_plan.preview(plan, plan_home)
                assert report["status"] == "ready" and not report["blocked"], report
                prepared = gs.prepare_clients(report, server_identity=IDENTITY)
                try:
                    adapter = gs.prepare_adapter(
                        report,
                        upstream_url,
                        server_identity=IDENTITY,
                        port=port,
                        upstream_timeout=15.0,
                    ).start()
                except OSError:
                    adapter = None
                    continue
                break
            assert adapter is not None, "Could not bind a loopback fixture gateway port"
            assert adapter.endpoint == prepared["endpoint"], (
                adapter.endpoint,
                prepared["endpoint"],
            )
            assert prepared["terminal"] == prepared["desktop"]
            assert prepared["terminal"]["server_identity"] == IDENTITY
            with provider.lock:
                provider.requests = []
                provider.failure = None

            terminal_credential = adapter.issue("lead", "terminal")
            desktop_credential = adapter.issue("worker", "desktop")
            for credential in (terminal_credential, desktop_credential):
                assert credential.token not in json.dumps(prepared)

            tui_root, tui_env, tui_config_path, tui_config_before = prepare_client_root(
                base,
                "terminal-tui",
                prepared,
                "terminal",
                "auto",
                terminal_credential.token,
            )
            denied_root, denied_env, denied_config_path, denied_config_before = (
                prepare_client_root(
                    base,
                    "desktop-denied",
                    prepared,
                    "desktop",
                    "auto",
                    desktop_credential.token,
                )
            )
            allowed_root, allowed_env, allowed_config_path, allowed_config_before = (
                prepare_client_root(
                    base,
                    "desktop-allowed",
                    prepared,
                    "desktop",
                    "work",
                    desktop_credential.token,
                )
            )
            evidence_path = tui_root / "project/evidence.txt"
            evidence_path.write_text(tui_evidence + "\n", encoding="utf-8")

            # 1. Real OpenCode TUI using the terminal lead credential: one
            # permitted read tool and one terminal accounting row per request.
            terminal(
                [str(binary), "--standalone", "--prompt", tui_prompt],
                tui_root,
                tui_env,
                [],
                turns=[(tui_prompt, tui_final)],
                display_model="Auto",
            )
            assert provider_failure(provider) is None, provider_failure(provider)
            rows = wait_for_rows(adapter.ledger, provider)
            requests = snapshot_requests(provider)
            assert rows and len(rows) == len(requests)
            main_records = [record for record in requests if record["tools"]]
            assert main_records, "TUI made no tool-capable provider request"
            first = main_records[0]
            assert first["model"] == "auto", first["model"]
            assert "read" in first["tools"], first["tools"]
            assert "shell" not in first["tools"], first["tools"]
            assert not (set(first["tools"]) & NETWORK_TOOLS), first["tools"]
            assert not first["tool_results"], first["tool_results"]
            completed_read = [
                record
                for record in main_records
                if tui_evidence in "\n".join(record["tool_results"])
            ]
            assert completed_read, (
                "TUI permissioned read tool did not return the evidence sentinel",
                [record["tool_results"] for record in main_records],
            )
            assert evidence_path.read_text(encoding="utf-8") == tui_evidence + "\n"
            assert tui_config_path.read_bytes() == tui_config_before
            for record in requests:
                assert record["model"] == "auto", record["model"]
                assert "authorization" not in record["headers"], record["headers"]
                assert terminal_credential.token not in json.dumps(record)
                assert desktop_credential.token not in json.dumps(record)
            assert all(
                row["client"] == "terminal"
                and row["grant"] == "lead"
                and row["model"] == "auto"
                for row in rows
            ), rows
            assert all(
                row["terminal"]
                and row["upstream_dispatched"]
                and row["dispatch_attempts"] == 1
                and row["status"] in ("completed", "cancelled")
                for row in rows
            ), rows
            assert any(
                row["status"] == "completed" and row["tool_call_count"] == 1
                for row in rows
            ), rows
            assert any(row["prompt_tokens"] == 21 and row["completion_tokens"] == 5
                       for row in rows), rows
            assert len({row["dispatch"] for row in rows}) == len(rows)
            rendered_rows = json.dumps(rows)
            assert terminal_credential.token not in rendered_rows
            assert desktop_credential.token not in rendered_rows
            print(
                "TUI: permitted read tool, unchanged local permissions and "
                f"{len(rows)} terminal accounting rows for {len(requests)} upstream requests",
                flush=True,
            )

            # 2. Independently launched OpenCode process using the prepared
            # desktop settings and desktop worker credential: the default lead
            # model is denied at the gateway before any upstream dispatch.
            before_requests = snapshot_requests(provider)
            before_rows = adapter.ledger.rows()
            denied_result, denied_events = run_cli(
                binary,
                denied_root,
                denied_env,
                "Request the lead model with the desktop worker credential.",
            )
            assert_cli_denied(denied_result, denied_events)
            assert snapshot_requests(provider) == before_requests
            assert adapter.ledger.rows() == before_rows
            assert denied_config_path.read_bytes() == denied_config_before
            assert provider_failure(provider) is None, provider_failure(provider)
            print(
                "Desktop credential: out-of-grant model denied with no upstream "
                "dispatch or accounting row",
                flush=True,
            )

            # 3. The same desktop credential may use its granted work model.
            before_count = len(before_requests)
            before_row_count = len(before_rows)
            allowed_result, allowed_events = run_cli(
                binary,
                allowed_root,
                allowed_env,
                worker_prompt,
            )
            assert_cli_success(allowed_result, allowed_events, worker_final)
            assert provider_failure(provider) is None, provider_failure(provider)
            rows = wait_for_rows(adapter.ledger, provider)
            requests = snapshot_requests(provider)
            new_requests = requests[before_count:]
            new_rows = rows[before_row_count:]
            assert new_requests and all(
                record["model"] == "work" and "read" in record["tools"]
                for record in new_requests
            ), new_requests
            assert len(new_rows) == len(new_requests), (new_rows, new_requests)
            assert all(
                row["client"] == "desktop"
                and row["grant"] == "worker"
                and row["model"] == "work"
                and row["status"] == "completed"
                and row["terminal"]
                and row["dispatch_attempts"] == 1
                for row in new_rows
            ), new_rows
            assert allowed_config_path.read_bytes() == allowed_config_before
            for record in new_requests:
                assert "authorization" not in record["headers"], record["headers"]
                assert desktop_credential.token not in json.dumps(record)
            print(
                "Desktop credential: permitted work model completed with "
                f"{len(new_rows)} accounting rows for {len(new_requests)} upstream requests",
                flush=True,
            )
            print(
                "PASS: real OpenCode TUI and independently launched desktop-credential "
                "client exercised the private streaming gateway with scoped denial, "
                "permitted tools and one accounting row per request.",
                flush=True,
            )
        finally:
            if adapter is not None:
                adapter.stop()
            provider.shutdown()
            provider.server_close()
            worker.join(timeout=5)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
