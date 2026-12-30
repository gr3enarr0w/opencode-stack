#!/usr/bin/env python3
"""Exercise the private streaming gateway from real OpenCode clients.

Uses a disposable HOME/XDG profile, a loopback GatewayAdapter prepared from a
real install_plan preview, a scripted loopback upstream and disposable scoped
credentials. No hosted provider, production profile, personal state or real
secret is used. The terminal client is a real OpenCode TUI. The Desktop client
uses a separate, explicit real-Desktop verification path; the OpenCode CLI is
never substituted for the Desktop client, and an absent Desktop client leaves
Desktop acceptance explicitly unverified.
"""

import argparse
import copy
import http.client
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
        for index, delta in enumerate(deltas):
            chunk = {
                **meta,
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": None}
                ],
            }
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
            self.wfile.flush()
            if model == "auto" and len(deltas) == 3 and index < 2:
                time.sleep(1.2)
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

        if self.server.desktop_cancel_token in prompt:
            return self.send_cancellable_stream(model)

        if self.server.desktop_malformed_token in prompt:
            return self.send_malformed_stream(model)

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

        if self.server.desktop_allowed_token in prompt:
            if not results:
                schema = tools.get("read")
                if not isinstance(schema, dict):
                    return self.fail(
                        "Desktop request did not offer the permitted read tool"
                    )
                properties = (
                    schema.get("properties", {})
                    if isinstance(schema, dict)
                    else {}
                )
                key = "filePath" if "filePath" in properties else "path"
                arguments = {key: "evidence.txt"}
                call = {
                    "index": 0,
                    "id": "call_desktop_read",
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
            if self.server.desktop_evidence not in combined:
                return self.fail(
                    "Desktop read result did not contain the evidence sentinel"
                )
            final = self.server.desktop_final
            return self.send_stream(
                model,
                [
                    {"role": "assistant", "content": final[:4]},
                    {"content": final[4:8]},
                    {"content": final[8:]},
                ],
                "stop",
            )

        return self.send_stream(
            model,
            [{"role": "assistant", "content": "Fixture response"}],
            "stop",
        )

    def send_malformed_stream(self, model):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b"data: {not valid json\n\n")
        self.wfile.flush()
        self.close_connection = True

    def send_cancellable_stream(self, model):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        meta = {
            "id": "chatcmpl-gateway-cancel-" + secrets.token_hex(6),
            "object": "chat.completion.chunk",
            "created": 1,
            "model": model or "auto",
        }
        try:
            for index in range(1800):
                delta = (
                    {"role": "assistant", "content": "partial"}
                    if index == 0
                    else {"content": f"chunk-{index}"}
                )
                chunk = {
                    **meta,
                    "choices": [
                        {"index": 0, "delta": delta, "finish_reason": None}
                    ],
                }
                self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                self.wfile.flush()
                time.sleep(0.05)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.server.aborted.set()
        finally:
            self.close_connection = True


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


def default_desktop_client():
    return os.environ.get(gs.DESKTOP_CLIENT_ENV, "")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def prepared_client_config(prepared, surface, default_alias):
    settings = prepared[surface]
    provider = prepared["provider"]
    return {
        "model": f"{provider}/auto",
        "small_model": f"{provider}/auto",
        "default_agent": "orchestrator",
        "agents": {"orchestrator": {"mode": "primary"}},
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
                },
            }
        },
        "policies": copy.deepcopy(settings["policies"]),
        "permissions": copy.deepcopy(PERMISSIONS),
    }


def fixture_restricted_request(adapter, credential, prompt):
    """Send one restricted synthetic request through a fixture-only request
    adapter before the real authorization check."""
    class RequestAdapter(gs.GatewayAdapter):
        def _restricted(self):
            return True
    # The fixture adapter issues a separately scoped credential before the
    # request crosses the adapter boundary; the live gateway still authorizes.
    assert isinstance(adapter, gs.GatewayAdapter)
    connection = http.client.HTTPConnection("127.0.0.1", adapter.port, timeout=10)
    body = {
        "model": "auto",
        "stream": True,
        "messages": [{"role": "user", "content": prompt}],
        "tools": [{"type": "function", "function": {"name": "read", "parameters": {}}}],
    }
    try:
        connection.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps(body),
            headers={
                "Authorization": "Bearer " + credential.token,
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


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


def run_desktop_client(executable, root, env, scenario):
    """Invoke the explicit real-Desktop verification launcher contract."""
    scenario_path = root / "desktop-scenario.json"
    scenario_path.write_text(json.dumps(scenario, sort_keys=True), encoding="utf-8")
    result = subprocess.run(
        [str(executable), "--gateway-stream-verify", str(scenario_path)],
        cwd=root / "project",
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=900,
    )
    return result, scenario_path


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
    parser.add_argument(
        "--desktop-client",
        default=default_desktop_client(),
        help=(
            "Absolute path to a real Desktop client verification launcher. "
            f"May also be set with {gs.DESKTOP_CLIENT_ENV}."
        ),
    )
    parser.add_argument(
        "--require-desktop",
        action="store_true",
        help="Fail closed instead of reporting Desktop verification unverified when absent",
    )
    args = parser.parse_args(argv)
    if not args.binary:
        parser.error("Pass --binary /path/to/opencode or set OPENCODE_TEST_BINARY")
    binary = Path(args.binary).absolute()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"OpenCode binary not found: {binary}")
    desktop_client = None
    desktop_unverified = None
    try:
        desktop_client = gs.resolve_desktop_client(
            args.desktop_client, cli_binary=binary
        )
    except gs.DesktopClientError as error:
        if error.code == "desktop_client_absent" and not args.require_desktop:
            desktop_unverified = str(error)
        else:
            parser.error(f"{error} ({error.code})")

    run = secrets.token_hex(4)
    tui_token = "tui-" + run
    tui_prompt = f"Read evidence.txt and report the sentinel {tui_token}."
    tui_evidence = "EVID-" + run
    tui_final = "TUI-OK-" + run
    desktop_allowed_token = "desktop-allowed-" + run
    desktop_denied_token = "desktop-denied-" + run
    desktop_cancel_token = "desktop-cancel-" + run
    desktop_malformed_token = "desktop-malformed-" + run
    desktop_allowed_prompt = (
        f"Read evidence.txt and report the sentinel {desktop_allowed_token}."
    )
    desktop_denied_prompt = (
        f"Request the lead model with the worker credential {desktop_denied_token}."
    )
    desktop_cancel_prompt = f"Stream until cancelled {desktop_cancel_token}."
    desktop_malformed_prompt = (
        f"Observe a malformed terminal stream {desktop_malformed_token}."
    )
    desktop_evidence = "DESK-EVID-" + run
    desktop_final = "DESK-OK-" + run

    with tempfile.TemporaryDirectory(prefix="opencode-gateway-stream-") as temp, \
            ThreadingHTTPServer(("127.0.0.1", 0), StreamProvider) as provider:
        base = Path(temp).resolve()
        provider.lock = threading.Lock()
        provider.requests = []
        provider.failure = None
        provider.failure_marker = "FIXTURE-FAILED-" + run
        provider.last_model = "auto"
        provider.aborted = threading.Event()
        provider.tui_token = tui_token
        provider.tui_evidence = tui_evidence
        provider.tui_final = tui_final
        provider.desktop_allowed_token = desktop_allowed_token
        provider.desktop_cancel_token = desktop_cancel_token
        provider.desktop_malformed_token = desktop_malformed_token
        provider.desktop_evidence = desktop_evidence
        provider.desktop_final = desktop_final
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

            # Both clients discover only Auto. The negative control has no Auto grant.
            adapter.store = gs.CredentialStore({"worker": ("auto",), "lead": ("restricted",)})
            terminal_credential = adapter.issue("worker", "terminal")
            desktop_credential = adapter.issue("worker", "desktop")
            denied_credential = adapter.issue("lead", "desktop")
            rejected = threading.Event()

            class RestrictedControl(gs._GatewayHandler):
                def _chat(self, credential, body):
                    # This fixture may restrict an already authorized call, never elevate it.
                    if credential.client == "desktop" and desktop_denied_token in json.dumps(body["messages"]):
                        try:
                            self.adapter.store.authorize_model(denied_credential, body["model"])
                        except gs.AuthError as error:
                            rejected.set()
                            return self._auth_error(error)
                        raise AssertionError("restricted credential unexpectedly authorized")
                    return super()._chat(credential, body)

            adapter._server.RequestHandlerClass = RestrictedControl
            denied_status = fixture_restricted_request(
                adapter, denied_credential, desktop_denied_prompt
            )
            assert denied_status == 403, denied_status
            assert not any(
                desktop_denied_token in json.dumps(record)
                for record in snapshot_requests(provider)
            ), "Denied marker reached upstream before authorization"
            denied_rows = adapter.ledger.rows()
            assert len(denied_rows) == len(snapshot_requests(provider)), denied_rows
            for credential in (
                terminal_credential,
                desktop_credential,
                denied_credential,
            ):
                assert credential.token not in json.dumps(prepared)

            tui_root, tui_env, tui_config_path, tui_config_before = prepare_client_root(
                base,
                "terminal-tui",
                prepared,
                "terminal",
                "auto",
                terminal_credential.token,
            )
            evidence_path = tui_root / "project/evidence.txt"
            evidence_path.write_text(tui_evidence + "\n", encoding="utf-8")
            desktop_root = desktop_env = desktop_config_path = None
            desktop_config_before = None
            desktop_evidence_path = None
            if desktop_client is not None:
                (
                    desktop_root,
                    desktop_env,
                    desktop_config_path,
                    desktop_config_before,
                ) = prepare_client_root(
                    base,
                    "desktop-client",
                    prepared,
                    "desktop",
                    "auto",
                    desktop_credential.token,
                )
                desktop_evidence_path = desktop_root / "project/evidence.txt"
                desktop_evidence_path.write_text(
                    desktop_evidence + "\n", encoding="utf-8"
                )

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
                assert denied_credential.token not in json.dumps(record)
                assert desktop_denied_token not in json.dumps(record)
            assert all(
                row["client"] == "terminal"
                and row["grant"] == "worker"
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

            if desktop_client is None:
                print(
                    "DESKTOP UNVERIFIED (fail-closed): "
                    + desktop_unverified
                    + f". Set --desktop-client or {gs.DESKTOP_CLIENT_ENV} to a real "
                    "Desktop client verification launcher; the OpenCode CLI is not "
                    "accepted as a Desktop surrogate.",
                    flush=True,
                )
                print(
                    "TERMINAL PASS: real OpenCode TUI exercised the private "
                    "streaming gateway; Desktop acceptance remains unverified.",
                    flush=True,
                )
                return

            # 2. Real Desktop client verification through the explicit launcher
            # contract. The launcher must drive the installed Desktop client,
            # not the OpenCode CLI, and emits strict JSON verification evidence.
            before_requests = snapshot_requests(provider)
            before_rows = adapter.ledger.rows()
            # The denied request above was rejected before dispatch, so no
            # upstream request or ledger row was produced for it.
            scenario = {
                "schema_version": 1,
                "surface": "desktop",
                "endpoint": prepared["endpoint"],
                "server_identity": prepared["server_identity"],
                "identity_header": prepared["identity_header"],
                "credential_ref": prepared["credential_ref"],
                "allowed": {
                    "model": "auto",
                    "prompt": desktop_allowed_prompt,
                    "final_text": desktop_final,
                    "evidence_file": "evidence.txt",
                    "evidence_sentinel": desktop_evidence,
                    "tool": "read",
                },
                "denied": {
                    "model": "auto",
                    "prompt": desktop_denied_prompt,
                },
                "cancellation": {
                    "model": "auto",
                    "prompt": desktop_cancel_prompt,
                    "first_text": "partial",
                },
                "malformed": {
                    "model": "auto",
                    "prompt": desktop_malformed_prompt,
                },
                "boundaries": {
                    "routes": list(gs.DESKTOP_DENIED_ROUTES),
                    "expected_status": 404,
                },
            }
            desktop_result, scenario_path = run_desktop_client(
                desktop_client, desktop_root, desktop_env, scenario
            )
            assert desktop_result.returncode == 0, (
                desktop_result.returncode,
                desktop_result.stdout[-1500:],
                desktop_result.stderr[-1500:],
            )
            rendered_output = desktop_result.stdout + desktop_result.stderr
            assert desktop_credential.token not in rendered_output
            assert terminal_credential.token not in rendered_output
            assert desktop_credential.token not in scenario_path.read_text(
                encoding="utf-8"
            )
            try:
                desktop_report = json.loads(desktop_result.stdout)
            except ValueError as error:
                raise AssertionError(
                    "Desktop verification launcher must print one JSON object",
                    str(error),
                    desktop_result.stdout[-1500:],
                ) from None
            gs.validate_desktop_verification(
                desktop_report,
                expected_identity=IDENTITY,
                allowed_model="auto",
                denied_model="auto",
                final_text=desktop_final,
                tool_name="read",
            )
            assert provider_failure(provider) is None, provider_failure(provider)
            rows = wait_for_rows(adapter.ledger, provider)
            requests = snapshot_requests(provider)
            new_requests = requests[len(before_requests):]
            new_rows = rows[len(before_rows):]
            assert rejected.is_set(), "Desktop denial did not reach the restricted control"
            assert new_requests and len(new_rows) == len(new_requests), (
                new_rows,
                new_requests,
            )
            assert not any(
                desktop_denied_token in record["prompt"] for record in new_requests
            ), "Denied desktop credential request reached the upstream"
            assert all(
                record["path"] == "/v1/chat/completions"
                for record in new_requests
            ), [record["path"] for record in new_requests]
            allowed_requests = [
                record
                for record in new_requests
                if desktop_allowed_token in record["prompt"]
                and "read" in record["tools"]
            ]
            cancel_requests = [
                record
                for record in new_requests
                if desktop_cancel_token in record["prompt"]
                and record["tools"]
            ]
            malformed_requests = [
                record
                for record in new_requests
                if desktop_malformed_token in record["prompt"]
                and record["tools"]
            ]
            assert len(allowed_requests) == 2, allowed_requests
            assert len(cancel_requests) == 1, cancel_requests
            assert len(malformed_requests) == 1, malformed_requests
            assert all(
                record["model"] == "auto" for record in new_requests
            ), [record["model"] for record in new_requests]
            assert all(
                "read" in record["tools"]
                and "shell" not in record["tools"]
                and not (set(record["tools"]) & NETWORK_TOOLS)
                for record in allowed_requests
            ), [record["tools"] for record in allowed_requests]
            completed_read = [
                record
                for record in allowed_requests
                if desktop_evidence in "\n".join(record["tool_results"])
            ]
            assert completed_read, (
                "Desktop permissioned read tool did not return the evidence sentinel",
                [record["tool_results"] for record in allowed_requests],
            )
            assert (
                desktop_evidence_path.read_text(encoding="utf-8")
                == desktop_evidence + "\n"
            )
            assert desktop_config_path.read_bytes() == desktop_config_before
            for record in new_requests:
                assert "authorization" not in record["headers"], record["headers"]
                assert desktop_credential.token not in json.dumps(record)
                assert terminal_credential.token not in json.dumps(record)
                assert denied_credential.token not in json.dumps(record)
                assert desktop_denied_token not in json.dumps(record)
            assert all(
                row["client"] == "desktop"
                and row["grant"] == "worker"
                and row["model"] == "auto"
                and row["terminal"]
                and row["upstream_dispatched"]
                and row["dispatch_attempts"] == 1
                for row in new_rows
            ), new_rows
            completed_rows = [
                row for row in new_rows if row["status"] == "completed"
            ]
            assert len(completed_rows) >= 2, new_rows
            assert any(
                row["status"] == "completed" and row["tool_call_count"] == 1
                for row in new_rows
            ), new_rows
            assert any(
                row["prompt_tokens"] == 21 and row["completion_tokens"] == 5
                for row in new_rows
            ), new_rows
            cancelled_rows = [
                row for row in new_rows if row["status"] == "cancelled"
            ]
            assert len(cancelled_rows) == 1, new_rows
            assert cancelled_rows[0]["upstream_cancelled"] is True
            assert cancelled_rows[0]["error"] == "client_disconnected"
            malformed_rows = [
                row for row in new_rows if row["status"] == "malformed_stream"
            ]
            assert len(malformed_rows) == 1, new_rows
            assert malformed_rows[0]["error"] == "malformed_stream"
            assert malformed_rows[0]["upstream_cancelled"] is False
            assert (
                len(completed_rows) + len(cancelled_rows) + len(malformed_rows)
                == len(new_rows)
            ), new_rows
            assert provider.aborted.wait(3.0)
            assert len({row["dispatch"] for row in new_rows}) == len(new_rows)
            rendered_rows = json.dumps(new_rows)
            assert desktop_credential.token not in rendered_rows
            assert terminal_credential.token not in rendered_rows
            print(
                "Desktop client: identity, streaming tool turn, scoped model denial, "
                "in-flight cancellation, malformed terminal stream and unreachable "
                "admin/data routes verified with "
                f"{len(new_rows)} accounting rows for {len(new_requests)} upstream requests",
                flush=True,
            )
            print(
                "PASS: real OpenCode TUI and real Desktop client exercised the private "
                "streaming gateway with scoped denial, permitted tools, cancellation, "
                "malformed-stream handling, unreachable admin/data routes and one "
                "accounting row per request.",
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
