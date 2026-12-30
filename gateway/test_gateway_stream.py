import copy
import http.client
import json
import os
from pathlib import Path
import select
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import gateway_stream as gs
import install_plan
from tooling_changes import affects_cli

IDENTITY = "gateway-fixture"


def local_plan(endpoint="http://127.0.0.1:4412/v1"):
    return {
        "schema_version": 1,
        "profile": "local",
        "name": "fixture-gateway-stream",
        "hosts": [{"id": "mac", "kind": "local"}],
        "services": {
            "client": {
                "host": "mac",
                "ownership": "managed",
                "version": "@opencode/cli@latest",
                "endpoint": endpoint,
                "provider": "local-gateway",
                "model": "local-gateway/auto",
                "gateway_key_ref": "env:OPENCODE_GATEWAY_KEY",
                "data_paths": [".config/opencode", ".local/state/opencode"],
            },
            "litellm": {
                "host": "mac",
                "ownership": "managed",
                "version": "litellm[proxy]==1.113.4",
                "endpoint": endpoint,
                "data_paths": [".config/rex/gateway/runtime"],
            },
            "classification": {
                "host": "mac",
                "ownership": "managed",
                "version": "strands-decider:2b-nvfp4",
                "endpoint": "http://127.0.0.1:11434/v1/systemone",
                "model": "strands-decider:2b-nvfp4",
                "data_paths": [".config/rex/gateway/runtime/classifier"],
            },
            "storage": {
                "host": "mac",
                "ownership": "managed",
                "version": "18.3",
                "data_paths": [".config/rex/gateway/runtime/postgres"],
            },
            "secrets": {
                "host": "mac",
                "ownership": "managed",
                "version": "service-references-v1",
                "backend": "keychain",
                "references": [
                    "env:OPENCODE_GATEWAY_KEY",
                    "keychain:opencode-stack/database-url",
                    "keychain:opencode-stack/litellm-master-key",
                ],
            },
            "accounting": {
                "host": "mac",
                "ownership": "managed",
                "version": "ledger-v1",
                "data_paths": [".config/rex/gateway/runtime/work-task-usage.jsonl"],
            },
        },
        "providers": [
            {
                "id": "local-ollama",
                "endpoint": "http://127.0.0.1:11434/v1",
                "paid": False,
                "credential_ref": None,
            }
        ],
    }


def split_plan():
    plan = local_plan("https://forge.internal:4412/v1")
    plan["profile"] = "split"
    plan["name"] = "fixture-split-gateway-stream"
    plan["hosts"] = [
        {"id": "mac", "kind": "local"},
        {"id": "forge", "kind": "remote", "address": "forge.internal"},
    ]
    plan["services"]["litellm"].update(
        host="forge",
        endpoint="https://forge.internal:4412/v1",
        data_paths=["/srv/opencode/gateway/runtime"],
    )
    plan["services"]["classification"].update(
        host="forge",
        data_paths=["/srv/opencode/gateway/runtime/classifier"],
    )
    plan["services"]["storage"].update(
        host="forge",
        data_paths=["/srv/opencode/postgres"],
    )
    plan["services"]["secrets"].update(
        host="forge",
        references=[
            "env:OPENCODE_GATEWAY_KEY",
            "keychain:opencode-stack/database-url",
            "keychain:opencode-stack/litellm-master-key",
        ],
    )
    plan["services"]["accounting"].update(
        host="forge",
        data_paths=["/srv/opencode/gateway/runtime/work-task-usage.jsonl"],
    )
    return plan


def fresh_home(root, *, permissions=False):
    home = root / "home"
    home.mkdir(mode=0o700)
    (home / "unrelated.txt").write_text("leave untouched\n", encoding="utf-8")
    if permissions:
        config = home / ".config" / "opencode"
        config.mkdir(parents=True)
        (config / "opencode.json").write_text(
            json.dumps({
                "permission": {
                    "edit": "ask",
                    "bash": "deny",
                    "webfetch": "deny",
                }
            }),
            encoding="utf-8",
        )
    return home


def tree_snapshot(root):
    result = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            result[relative] = ("link", os.readlink(path))
        elif path.is_dir():
            result[relative] = ("dir", stat.S_IMODE(path.lstat().st_mode))
        else:
            result[relative] = (
                "file", stat.S_IMODE(path.lstat().st_mode), path.read_bytes()
            )
    return result


def sse(event):
    data = json.dumps(event, separators=(",", ":")).encode("utf-8")
    return b"data: " + data + b"\n\n"


def prompt_of(record):
    body = record.get("body")
    if not isinstance(body, dict):
        return ""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if (
            isinstance(message, dict)
            and message.get("role") == "user"
            and isinstance(message.get("content"), str)
        ):
            return message["content"]
    return ""


TOOL_EVENTS = [
    {
        "id": "chatcmpl-stream",
        "object": "chat.completion.chunk",
        "model": "auto",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hel"}}],
    },
    {"choices": [{"index": 0, "delta": {"content": "lo"}}]},
    {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"path":',
                            },
                        }
                    ]
                },
            }
        ]
    },
    {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {"index": 0, "function": {"arguments": '"notes.txt"}'}}
                    ]
                },
            }
        ]
    },
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    {
        "choices": [],
        "usage": {
            "prompt_tokens": 12,
            "completion_tokens": 7,
            "total_tokens": 19,
            "completion_tokens_details": {"reasoning_tokens": 2},
            "prompt_tokens_details": {"cached_tokens": 3},
        },
    },
]


def send_raw(handler, status, data, *, content_type="application/json", headers=None):
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(data)))
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.end_headers()
    if data:
        handler.wfile.write(data)
        handler.wfile.flush()


def send_json(handler, status, payload):
    send_raw(handler, status, json.dumps(payload).encode("utf-8"))


def send_stream(handler, blocks, *, delay=0.0, done=True):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    for block in blocks:
        if isinstance(block, str):
            block = block.encode("utf-8")
        handler.wfile.write(block)
        handler.wfile.flush()
        if delay:
            time.sleep(delay)
    if done:
        handler.wfile.write(b"data: [DONE]\n\n")
        handler.wfile.flush()


def default_script(handler, record):
    body = record["body"]
    if not isinstance(body, dict):
        send_json(handler, 400, {"error": {"message": "invalid fixture request"}})
        return
    prompt = prompt_of(record)
    stream = bool(body.get("stream"))

    if prompt == "deny":
        send_json(handler, 403, {"error": {"message": "synthetic provider denial"}})
        return
    if prompt == "upstream-error":
        send_json(handler, 500, {"error": {"message": "synthetic provider failure"}})
        return
    if stream:
        if prompt == "stream-tools":
            send_stream(handler, [sse(event) for event in TOOL_EVENTS], done=True)
            return
        if prompt == "incremental-text":
            events = [
                {"choices": [{"index": 0, "delta": {"content": "first"}}]},
                {"choices": [{"index": 0, "delta": {"content": "second"}}]},
            ]
            send_stream(handler, [sse(event) for event in events], delay=0.15, done=True)
            return
        if prompt == "malformed-json":
            send_stream(handler, [b"data: {not-json}\n\n"], done=False)
            return
        if prompt == "missing-done":
            event = {"choices": [{"index": 0, "delta": {"content": "partial"}}]}
            send_stream(handler, [sse(event)], done=False)
            return
        if prompt == "truncated-event":
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            handler.wfile.write(b'data: {"choices":[]}')
            handler.wfile.flush()
            return
        if prompt == "bad-sse-line":
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            handler.wfile.write(b"not-an-sse-field\n\n")
            handler.wfile.flush()
            return
        if prompt == "slow-cancel":
            first = {"choices": [{"index": 0, "delta": {"content": "first"}}]}
            rest = [
                {"choices": [{"index": 0, "delta": {"content": f"chunk-{index}"}}]}
                for index in range(30)
            ]
            send_stream(handler, [sse(first)] + [sse(event) for event in rest],
                        delay=0.05, done=True)
            return
        event = {"choices": [{"index": 0, "delta": {"content": "ok"}}]}
        send_stream(handler, [sse(event)], done=True)
        return

    if prompt == "nonstream-tools":
        send_json(handler, 200, {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "model": "auto",
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "done",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path":"a.txt"}',
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {
                "prompt_tokens": 9,
                "completion_tokens": 4,
                "total_tokens": 13,
                "completion_tokens_details": {"reasoning_tokens": 2},
            },
        })
        return
    if prompt == "nonstream-malformed":
        send_raw(handler, 200, b"{bad")
        return
    if prompt == "nonstream-bad-choices":
        send_json(handler, 200, {"object": "chat.completion", "choices": "not-a-list"})
        return
    send_json(handler, 200, {
        "id": "chatcmpl-simple",
        "object": "chat.completion",
        "model": body.get("model"),
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    })


class _UpstreamHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def __init__(self, address, script):
        self.script = script
        self.requests = []
        self.lock = threading.Lock()
        self.aborted = threading.Event()
        super().__init__(address, _UpstreamHandler)


class _UpstreamHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        record = {
            "path": self.path,
            "headers": {name.lower(): value for name, value in self.headers.items()},
            "body": body,
        }
        with self.server.lock:
            self.server.requests.append(record)
        try:
            self.server.script(self, record)
        except (OSError, socket.timeout):
            self.server.aborted.set()
        self.close_connection = True


class ScriptedUpstream:
    def __init__(self, script=default_script):
        self.script = script
        self.server = None
        self.thread = None
        self.endpoint = None

    @property
    def requests(self):
        with self.server.lock:
            return list(self.server.requests)

    @property
    def aborted(self):
        return self.server.aborted

    def start(self):
        self.server = _UpstreamHTTPServer(("127.0.0.1", 0), self.script)
        port = self.server.server_address[1]
        self.endpoint = f"http://127.0.0.1:{port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        if self.server is None:
            return
        self.server.shutdown()
        self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2)
        self.server = None


class _RogueHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        data = b'{"object":"list","data":[]}'
        self.send_response(200)
        if self.server.identity is not None:
            self.send_header(gs.IDENTITY_HEADER, self.server.identity)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def raw_request(adapter, method, path, *, token=None, body=None, headers=None):
    info = gs.parse_endpoint(adapter.endpoint)
    connection = http.client.HTTPConnection(info["host"], info["port"], timeout=3)
    request_headers = dict(headers or {})
    if token is not None:
        request_headers["Authorization"] = "Bearer " + token
    payload = None
    if body is not None:
        request_headers.setdefault("Content-Type", "application/json")
        payload = json.dumps(body).encode("utf-8")
    try:
        connection.request(method, path, payload, request_headers)
        response = connection.getresponse()
        raw = response.read(1024 * 1024)
        return response.status, dict(response.getheaders()), raw
    finally:
        connection.close()


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _openssl(*args):
    result = subprocess.run(
        ["openssl", *args],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr or result.stdout)


def generate_tls_material(root):
    """Create disposable CA and server certificates through local openssl."""
    if shutil.which("openssl") is None:
        raise unittest.SkipTest("openssl is required for the TLS fixture")
    ca_config = root / "ca.cnf"
    ca_config.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_ca\n"
        "prompt = no\n"
        "[dn]\n"
        "CN = Disposable Fixture CA\n"
        "[v3_ca]\n"
        "basicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier = hash\n",
        encoding="utf-8",
    )
    request_config = root / "request.cnf"
    request_config.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "prompt = no\n"
        "[dn]\n"
        "CN = gateway-fixture\n",
        encoding="utf-8",
    )
    good_ext = root / "good.ext"
    good_ext.write_text(
        "basicConstraints = critical,CA:FALSE\n"
        "keyUsage = critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectAltName = DNS:localhost,IP:127.0.0.1\n",
        encoding="utf-8",
    )
    wrong_ext = root / "wrong.ext"
    wrong_ext.write_text(
        "basicConstraints = critical,CA:FALSE\n"
        "keyUsage = critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectAltName = DNS:other.internal\n",
        encoding="utf-8",
    )
    ca_cert = root / "ca.crt"
    ca_key = root / "ca.key"
    _openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "2",
        "-config", str(ca_config), "-keyout", str(ca_key), "-out", str(ca_cert),
    )
    material = {"ca_cert": ca_cert}
    for name, extension, serial in (
        ("good", good_ext, "1"),
        ("wrong", wrong_ext, "2"),
    ):
        key = root / f"{name}.key"
        csr = root / f"{name}.csr"
        cert = root / f"{name}.crt"
        _openssl(
            "req", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256",
            "-config", str(request_config), "-keyout", str(key), "-out", str(csr),
        )
        _openssl(
            "x509", "-req", "-in", str(csr), "-CA", str(ca_cert),
            "-CAkey", str(ca_key), "-set_serial", serial, "-days", "2",
            "-sha256", "-extfile", str(extension), "-out", str(cert),
        )
        material[f"{name}_cert"] = cert
        material[f"{name}_key"] = key
    return material


def server_tls_context(cert, key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    return context


class _FakeRawResponse:
    """Streaming response surface mirroring http.client.HTTPResponse."""

    def __init__(self, *, read=None, readline=None, close=None):
        self._read = read
        self._readline = readline
        self._close = close
        self.closed = False

    def read(self, limit=-1):
        if self._read is None:
            raise OSError("synthetic response read unavailable")
        return self._read(limit)

    def readline(self, limit=-1):
        if self._readline is None:
            raise OSError("synthetic response readline unavailable")
        return self._readline(limit)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self._close is not None:
            self._close()


class _FakeConnection:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeResponse:
    """Mimics UpstreamResponse: wrapper, streaming body, cancel and close."""

    def __init__(self, mode):
        self.mode = mode
        self.status = 200
        self.headers = {}
        self.response = _FakeRawResponse(
            read=self._read,
            readline=self._readline,
            close=self._close_raw,
        )
        self.connection = _FakeConnection()
        self.closed = False
        self.cancelled = False
        self.calls = 0
        self._lock = threading.Lock()

    def _read(self, limit=-1):
        if self.mode == "read-interrupt":
            raise ConnectionResetError("synthetic non-stream interruption")
        data = json.dumps({
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }],
        }).encode("utf-8")
        return data if limit is None or limit < 0 else data[:limit]

    def _readline(self, limit=-1):
        self.calls += 1
        if self.calls == 1:
            line = b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n'
        elif self.calls == 2:
            line = b"\n"
        else:
            raise ConnectionResetError("synthetic stream interruption")
        return line if limit is None or limit < 0 else line[:limit]

    def _close_raw(self):
        pass

    def read_all(self, limit):
        raw = self.response.read(limit + 1)
        if len(raw) > limit:
            raise gs.SSEProtocolError("upstream response too large")
        return raw

    def cancel(self):
        with self._lock:
            if self.cancelled or self.closed:
                self.cancelled = True
                return
            self.cancelled = True

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
        for closer in (self.response.close, self.connection.close):
            try:
                closer()
            except (OSError, ValueError, RuntimeError):
                pass


class _FakeTransport:
    def __init__(self, mode):
        self.mode = mode
        self.dispatches = 0
        self.response = None

    def dispatch(self, body, *, stream=False, timeout=None):
        self.dispatches += 1
        if self.mode == "dispatch":
            raise ConnectionResetError("synthetic dispatch interruption")
        self.response = _FakeResponse(self.mode)
        return self.response


class _CancelRaceResponse:
    """Mimics UpstreamResponse with an unblockable in-flight readline race."""

    def __init__(self):
        self.started = threading.Event()
        self.released = threading.Event()
        self.status = 200
        self.headers = {}
        self.response = _FakeRawResponse(
            read=self._read,
            readline=self._readline,
            close=self._close_raw,
        )
        self.connection = _FakeConnection()
        self.closed = False
        self.cancelled = False
        self._lock = threading.Lock()

    def _read(self, limit=-1):
        raise OSError("synthetic read unavailable")

    def _readline(self, limit=-1):
        self.started.set()
        if not self.released.wait(2.0):
            raise ConnectionResetError("synthetic read timeout")
        raise RuntimeError("synthetic concurrent close race")

    def _close_raw(self):
        pass

    def read_all(self, limit):
        raw = self.response.read(limit + 1)
        if len(raw) > limit:
            raise gs.SSEProtocolError("upstream response too large")
        return raw

    def cancel(self):
        with self._lock:
            if self.cancelled or self.closed:
                self.cancelled = True
                return
            self.cancelled = True
        self.released.set()

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
        self.released.set()
        for closer in (self.response.close, self.connection.close):
            try:
                closer()
            except (OSError, ValueError, RuntimeError):
                pass


class _CancelRaceTransport:
    def __init__(self):
        self.dispatches = 0
        self.response = None

    def dispatch(self, body, *, stream=False, timeout=None):
        self.dispatches += 1
        self.response = _CancelRaceResponse()
        return self.response


class GatewayStreamTestCase(unittest.TestCase):
    def make_stack(self, script=default_script, *, grants=None, identity=IDENTITY,
                   ledger=None, timeout=3.0, ssl_context=None):
        upstream = ScriptedUpstream(script).start()
        self.addCleanup(upstream.stop)
        transport = gs.HttpUpstream(upstream.endpoint, timeout=timeout)
        adapter = gs.GatewayAdapter(
            transport,
            identity=identity,
            grants=grants,
            ledger=ledger,
            upstream_timeout=timeout,
            ssl_context=ssl_context,
        ).start()
        self.addCleanup(adapter.stop)
        return upstream, adapter

    def client(self, adapter, credential, *, expected_identity=IDENTITY, surface=None):
        return gs.GatewayClient(
            adapter.endpoint,
            credential.token,
            expected_identity=expected_identity,
            surface=surface or credential.client,
        )


class ConfigTests(GatewayStreamTestCase):
    def test_prepare_clients_from_preview_is_equivalent_read_only_and_secret_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = fresh_home(root)
            before = tree_snapshot(home)
            report = install_plan.preview(local_plan(), home)
            self.assertEqual(report["status"], "ready")
            original = copy.deepcopy(report)
            config = gs.prepare_clients(report, server_identity=IDENTITY)
            self.assertEqual(report, original)
            self.assertEqual(tree_snapshot(home), before)
            self.assertEqual(config["endpoint"], "http://127.0.0.1:4412/v1")
            self.assertTrue(config["endpoint_local"])
            self.assertFalse(config["remote_gateway"])
            self.assertFalse(config["network_contacted"])
            self.assertEqual(config["provider"], "local-gateway")
            self.assertEqual(config["model_alias"], "auto")
            self.assertEqual(config["credential_ref"], "env:OPENCODE_GATEWAY_KEY")
            self.assertEqual(config["api_key"], "{env:OPENCODE_GATEWAY_KEY}")
            self.assertEqual(config["grants"], {
                "lead": ["auto", "work"],
                "worker": ["work"],
            })
            self.assertTrue(config["equivalent"])
            self.assertEqual(config["terminal"], config["desktop"])
            self.assertEqual(config["terminal"]["server_identity"], IDENTITY)
            self.assertEqual(config["terminal"]["identity_header"], gs.IDENTITY_HEADER)
            self.assertEqual(config["terminal"]["provider_access"], "gateway-only")
            self.assertEqual(config["terminal"]["direct_provider_access"], False)
            self.assertEqual(config["terminal"]["policies"], [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
            ])
            rendered = json.dumps(config, sort_keys=True)
            self.assertNotIn("gws_", rendered)
            self.assertNotIn("Bearer ", rendered)

    def test_prepare_clients_renders_split_remote_gateway_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = fresh_home(root)
            before = tree_snapshot(home)
            report = install_plan.preview(split_plan(), home)
            self.assertEqual(report["status"], "ready", report["conflicts"])
            self.assertTrue(report["topology"]["remote_gateway"])
            config = gs.prepare_clients(report, server_identity=IDENTITY)
            self.assertEqual(config["endpoint"], "https://forge.internal:4412/v1")
            self.assertFalse(config["endpoint_local"])
            self.assertTrue(config["remote_gateway"])
            self.assertEqual(config["transport"], "https")
            self.assertEqual(config["terminal"], config["desktop"])
            self.assertFalse(config["terminal"]["direct_provider_access"])
            self.assertEqual(config["terminal"]["api_key"], "{env:OPENCODE_GATEWAY_KEY}")
            self.assertFalse(config["network_contacted"])
            self.assertEqual(tree_snapshot(home), before)

    def test_prepare_clients_rejects_blocked_and_tampered_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = fresh_home(root)
            blocked_plan = local_plan()
            blocked_plan["services"]["client"]["endpoint"] = "http://127.0.0.1:9999/v1"
            blocked = install_plan.preview(blocked_plan, home)
            self.assertTrue(blocked["blocked"])
            with self.assertRaisesRegex(gs.ConfigError, "blocked"):
                gs.prepare_clients(blocked, server_identity=IDENTITY)

            report = install_plan.preview(local_plan(), home)
            mutations = {
                "direct access": lambda item: item["topology"].update(
                    direct_client_provider_access=True
                ),
                "non-local client": lambda item: item["topology"].update(client_local=False),
                "provider access": lambda item: item["client_endpoints"].update(
                    provider_access="direct"
                ),
                "endpoint mismatch": lambda item: item["client_endpoints"]["gateway"].update(
                    url="http://127.0.0.1:4413/v1"
                ),
                "not equivalent": lambda item: item["client_settings"].update(equivalent=False),
                "desktop differs": lambda item: item["client_settings"]["desktop"].update(
                    model="local-gateway/other"
                ),
                "direct client setting": lambda item: [
                    item["client_settings"]["terminal"].update(direct_provider_access=True),
                    item["client_settings"]["desktop"].update(direct_provider_access=True),
                ],
                "direct provider access setting": lambda item: [
                    item["client_settings"]["terminal"].update(provider_access="direct"),
                    item["client_settings"]["desktop"].update(provider_access="direct"),
                ],
                "policy allows extra provider": lambda item: [
                    item["client_settings"]["terminal"]["policies"].append(
                        {"action": "provider.use", "resource": "other", "effect": "allow"}
                    ),
                    item["client_settings"]["desktop"]["policies"].append(
                        {"action": "provider.use", "resource": "other", "effect": "allow"}
                    ),
                ],
                "policy missing wildcard deny": lambda item: [
                    item["client_settings"]["terminal"].update(
                        policies=item["client_settings"]["terminal"]["policies"][1:]
                    ),
                    item["client_settings"]["desktop"].update(
                        policies=item["client_settings"]["desktop"]["policies"][1:]
                    ),
                ],
                "remote gateway loopback": lambda item: item["topology"].update(
                    remote_gateway=True
                ),
                "keychain client key": lambda item: [
                    item["client_settings"]["terminal"].update(
                        credential_ref="keychain:fixture/gateway",
                        api_key="{env:OPENCODE_GATEWAY_KEY}",
                    ),
                    item["client_settings"]["desktop"].update(
                        credential_ref="keychain:fixture/gateway",
                        api_key="{env:OPENCODE_GATEWAY_KEY}",
                    ),
                ],
                "wrong env template": lambda item: [
                    item["client_settings"]["terminal"].update(api_key="{env:OTHER_KEY}"),
                    item["client_settings"]["desktop"].update(api_key="{env:OTHER_KEY}"),
                ],
                "blocked status": lambda item: item.update(status="blocked"),
                "wrong mode": lambda item: item.update(mode="apply"),
                "unexpected client field": lambda item: [
                    item["client_settings"]["terminal"].update(api_key_value="secret"),
                    item["client_settings"]["desktop"].update(api_key_value="secret"),
                ],
                "local flag mismatch": lambda item: item["client_endpoints"]["gateway"].update(
                    local=False
                ),
                "remote flag mismatch": lambda item: item["client_endpoints"]["gateway"].update(
                    remote_gateway=True
                ),
            }
            for name, mutate in mutations.items():
                with self.subTest(name=name):
                    candidate = copy.deepcopy(report)
                    mutate(candidate)
                    with self.assertRaises(gs.ConfigError):
                        gs.prepare_clients(candidate, server_identity=IDENTITY)

    def test_grants_are_distinct_and_validated(self):
        self.assertEqual(gs.default_grants("auto"), {"lead": ("auto", "work"),
                                                     "worker": ("work",)})
        with self.assertRaises(gs.ConfigError):
            gs.normalize_grants(gs.default_grants("work"))
        with self.assertRaises(gs.ConfigError):
            gs.normalize_grants({"lead": ["auto"], "worker": ["auto"]})
        with self.assertRaises(gs.ConfigError):
            gs.normalize_grants({"lead": ["auto"]})
        with self.assertRaises(gs.ConfigError):
            gs.normalize_grants({
                "lead": ["auto"], "worker": ["work"], "admin": ["auto"],
            })
        with self.assertRaises(gs.ConfigError):
            gs.normalize_grants({"lead": ["*"], "worker": ["work"]})
        with self.assertRaises(gs.ConfigError):
            gs.normalize_grants({"lead": ["auto"], "worker": []})
        normalized = gs.normalize_grants({
            "lead": ["auto", "work", "auto"],
            "worker": ["work"],
        })
        self.assertEqual(normalized["lead"].models, ("auto", "work"))

    def test_cli_prepares_ready_and_reports_blocked_without_writing_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = fresh_home(root)
            before = tree_snapshot(home)
            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps(local_plan()), encoding="utf-8")
            script = Path(__file__).with_name("gateway_stream.py")
            command = [
                sys.executable, "-B", str(script),
                "--plan", str(plan_path),
                "--home", str(home),
                "--identity", IDENTITY,
            ]
            env = {"HOME": str(home), "PATH": os.environ.get("PATH", "")}
            result = subprocess.run(
                command, cwd=str(script.parent), env=env,
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["mode"], "client-config")
            self.assertTrue(payload["equivalent"])
            self.assertEqual(payload["grants"]["worker"], ["work"])
            self.assertNotIn("gws_", result.stdout)
            self.assertEqual(tree_snapshot(home), before)

            blocked_plan = local_plan()
            blocked_plan["services"]["client"]["endpoint"] = "http://127.0.0.1:9999/v1"
            blocked_path = root / "blocked.json"
            blocked_path.write_text(json.dumps(blocked_plan), encoding="utf-8")
            blocked = subprocess.run(
                [arg if arg != str(plan_path) else str(blocked_path) for arg in command],
                cwd=str(script.parent), env=env,
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
            blocked_payload = json.loads(blocked.stdout)
            self.assertTrue(blocked_payload["blocked"])
            self.assertIn("conflict", blocked_payload["conflict_codes"])
            self.assertEqual(tree_snapshot(home), before)

    def test_gateway_stream_paths_select_cli_regressions(self):
        for path in (
            "gateway/gateway_stream.py",
            "gateway/test_gateway_stream.py",
            "gateway/opencode/test_gateway_stream_integration.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))
        self.assertFalse(affects_cli("docs/gateway_stream.md"))

    def test_prepare_adapter_uses_plan_derived_grants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = fresh_home(root)
            report = install_plan.preview(local_plan(), home)
            upstream = ScriptedUpstream().start()
            self.addCleanup(upstream.stop)
            adapter = gs.prepare_adapter(
                report, upstream.endpoint, server_identity=IDENTITY
            ).start()
            self.addCleanup(adapter.stop)
            lead = adapter.issue("lead", "terminal")
            worker = adapter.issue("worker", "desktop")
            lead_client = self.client(adapter, lead)
            worker_client = self.client(adapter, worker)
            self.assertEqual(
                [item["id"] for item in lead_client.models()["data"]],
                ["auto", "work"],
            )
            self.assertEqual(
                [item["id"] for item in worker_client.models()["data"]],
                ["work"],
            )


class AuthenticationAndBoundaryTests(GatewayStreamTestCase):
    def test_missing_invalid_and_revoked_credentials_are_rejected(self):
        upstream, adapter = self.make_stack()
        status, _headers, raw = raw_request(adapter, "GET", "/v1/models")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)["error"]["code"], "missing_credentials")

        status, _headers, raw = raw_request(
            adapter, "GET", "/v1/models", headers={"Authorization": "Basic abc"}
        )
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)["error"]["code"], "invalid_credentials")

        status, _headers, raw = raw_request(
            adapter, "GET", "/v1/models", token="not-a-real-token"
        )
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)["error"]["code"], "invalid_credentials")

        body = {
            "model": "auto",
            "messages": [{"role": "user", "content": "nonstream-simple"}],
        }
        status, _headers, raw = raw_request(
            adapter, "POST", "/v1/chat/completions", body=body
        )
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)["error"]["code"], "missing_credentials")
        self.assertEqual(upstream.requests, [])

        credential = adapter.issue("lead", "terminal")
        status, _headers, raw = raw_request(
            adapter, "GET", "/v1/models", token=credential.token
        )
        self.assertEqual(status, 200)
        self.assertNotIn(credential.token.encode("utf-8"), raw)
        adapter.store.revoke(credential.id)
        status, _headers, raw = raw_request(
            adapter, "GET", "/v1/models", token=credential.token
        )
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)["error"]["code"], "revoked_credentials")
        self.assertEqual(adapter.ledger.rows(), [])

    def test_lead_and_worker_grants_scope_models_and_requests(self):
        upstream, adapter = self.make_stack()
        lead = adapter.issue("lead", "terminal")
        worker = adapter.issue("worker", "terminal")
        lead_client = self.client(adapter, lead)
        worker_client = self.client(adapter, worker)
        self.assertEqual(
            [item["id"] for item in lead_client.models()["data"]],
            ["auto", "work"],
        )
        self.assertEqual(
            [item["id"] for item in worker_client.models()["data"]],
            ["work"],
        )
        with self.assertRaises(gs.GatewayClientError) as denied:
            worker_client.chat({
                "model": "auto",
                "messages": [{"role": "user", "content": "nonstream-simple"}],
            })
        self.assertEqual(denied.exception.status, 403)
        self.assertEqual(denied.exception.code, "model_not_granted")
        self.assertEqual(upstream.requests, [])
        self.assertEqual(adapter.ledger.rows(), [])

        worker_response = worker_client.chat({
            "model": "work",
            "messages": [{"role": "user", "content": "nonstream-simple"}],
        })
        self.assertEqual(worker_response["choices"][0]["message"]["content"], "ok")
        lead_response = lead_client.chat({
            "model": "auto",
            "messages": [{"role": "user", "content": "nonstream-simple"}],
        })
        self.assertEqual(lead_response["choices"][0]["message"]["content"], "ok")
        self.assertEqual([item["body"]["model"] for item in upstream.requests],
                         ["work", "auto"])
        rows = adapter.ledger.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["grant"] for row in rows], ["worker", "lead"])
        self.assertTrue(all(row["status"] == "completed" for row in rows))

    def test_server_identity_is_required_on_success_and_errors(self):
        _upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        wrong = gs.GatewayClient(
            adapter.endpoint, credential.token,
            expected_identity="wrong-gateway-identity",
        )
        with self.assertRaises(gs.IdentityError) as mismatch:
            wrong.models()
        self.assertEqual(mismatch.exception.code, "identity_mismatch")
        self.assertEqual(mismatch.exception.status, 200)

        bad_token = gs.GatewayClient(
            adapter.endpoint, "invalid-token",
            expected_identity="wrong-gateway-identity",
        )
        with self.assertRaises(gs.IdentityError) as error_mismatch:
            bad_token.models()
        self.assertEqual(error_mismatch.exception.code, "identity_mismatch")
        self.assertEqual(error_mismatch.exception.status, 401)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _RogueHandler)
        server.identity = None
        server.block_on_close = False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        endpoint = f"http://127.0.0.1:{server.server_address[1]}/v1"
        missing = gs.GatewayClient(endpoint, credential.token, expected_identity=IDENTITY)
        with self.assertRaises(gs.IdentityError) as no_header:
            missing.models()
        self.assertEqual(no_header.exception.code, "identity_mismatch")

    def test_admin_and_data_routes_are_unreachable(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        for method, path in (
            ("GET", "/v1/admin"),
            ("GET", "/v1/data"),
            ("GET", "/v1/usage"),
            ("GET", "/v1/accounts"),
            ("GET", "/admin"),
            ("GET", "/v1/chat/completions"),
            ("HEAD", "/v1/models"),
            ("HEAD", "/v1/admin"),
            ("POST", "/v1/admin"),
            ("POST", "/v1/data"),
            ("POST", "/v1/providers"),
            ("POST", "/chat/completions"),
            ("PUT", "/v1/models"),
            ("DELETE", "/v1/data"),
            ("PATCH", "/v1/models"),
            ("OPTIONS", "/v1/models"),
        ):
            with self.subTest(method=method, path=path):
                body = {} if method == "POST" else None
                status, _headers, raw = raw_request(
                    adapter, method, path, token=credential.token, body=body
                )
                self.assertEqual(status, 404)
                if method != "HEAD":
                    self.assertEqual(json.loads(raw)["error"]["code"], "unknown_endpoint")
        self.assertEqual(upstream.requests, [])
        self.assertEqual(adapter.ledger.rows(), [])

    def test_client_from_config_checks_surface_and_consistency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = fresh_home(root)
            report = install_plan.preview(local_plan(), home)
            config = gs.prepare_clients(report, server_identity=IDENTITY)
            store = gs.CredentialStore(config["grants"])
            terminal = store.issue("lead", "terminal")
            desktop = store.issue("worker", "desktop")
            client = gs.client_from_config(config, "terminal", terminal)
            self.assertEqual(client.endpoint, config["endpoint"])
            self.assertEqual(client.surface, "terminal")
            with self.assertRaises(gs.ConfigError):
                gs.client_from_config(config, "desktop", terminal)
            with self.assertRaises(gs.ConfigError):
                gs.client_from_config(config, "terminal", desktop)
            broken = copy.deepcopy(config)
            broken["terminal"]["endpoint"] = "http://127.0.0.1:4413/v1"
            with self.assertRaises(gs.ConfigError):
                gs.client_from_config(broken, "terminal", terminal)


class StreamingAndToolTests(GatewayStreamTestCase):
    def test_recovery_stream_cancel_before_iteration_never_opens_transport(self):
        upstream, adapter = self.make_stack()
        for surface in gs.CLIENT_SURFACES:
            with self.subTest(surface=surface):
                client = self.client(adapter, adapter.issue("lead", surface))
                stream = gs._RecoveryDispatch(client).stream_chat({
                    "model": "auto", "stream": True,
                    "messages": [{"role": "user", "content": "never send"}],
                })
                controller = threading.Thread(target=stream.cancel)
                controller.start()
                controller.join(timeout=2)
                self.assertFalse(controller.is_alive())
                self.assertEqual(list(stream), [])
        self.assertEqual(upstream.requests, [])
        self.assertEqual(adapter.ledger.rows(), [])

    def test_controller_cancels_while_gateway_headers_are_pending(self):
        from concurrent.futures import ThreadPoolExecutor
        from outage_recovery import OutageRecovery, reconcile_existing

        for surface in gs.CLIENT_SURFACES:
            with self.subTest(surface=surface), tempfile.TemporaryDirectory() as tmp:
                entered, release = threading.Event(), threading.Event()

                def script(handler, _record):
                    entered.set()
                    if release.wait(5):
                        send_stream(handler, [sse(TOOL_EVENTS[0])])

                upstream, adapter = self.make_stack(script, timeout=6)
                issued = adapter.issue("lead", surface)
                path = Path(tmp) / "journal.sqlite"
                body = {"model": "auto", "stream": True, "messages": []}
                body["messages"].append({"role": "user", "content": "hold headers"})
                seen = []
                with OutageRecovery(path, enabled=True) as recovery:
                    client = gs.GatewayClient(
                        adapter.endpoint, issued.token, expected_identity=IDENTITY,
                        surface=surface, recovery=recovery, timeout=6,
                    )
                    with ThreadPoolExecutor(max_workers=1) as worker:
                        pending = worker.submit(client.stream_chat, body,
                                                request_id="headers", on_event=seen.append)
                        try:
                            self.assertTrue(entered.wait(2))
                            self.assertEqual(client.cancel("headers").state, "cancelled")
                            with self.assertRaises(gs.GatewayClientError) as cancelled:
                                pending.result(timeout=2)
                            self.assertEqual(cancelled.exception.code, "request_cancelled")
                        finally:
                            release.set()
                    report = reconcile_existing(path, "headers", client, enabled=True)
                    self.assertEqual((report.state, report.work, report.attempts),
                                     ("cancelled", "uncertain", 1))
                self.assertEqual(seen, [])
                self.assertEqual(len(upstream.requests), 1)
                self.assertTrue(wait_until(lambda: bool(adapter.ledger.rows())))
                self.assertEqual(adapter.ledger.rows()[0]["status"], "cancelled")

    def test_journaled_chat_is_opt_in_and_duplicate_replay_cannot_resend(self):
        import outage_recovery

        upstream, adapter = self.make_stack()
        client = self.client(adapter, adapter.issue("lead", "terminal"))
        desktop = self.client(adapter, adapter.issue("lead", "desktop"))
        body = {
            "model": "auto",
            "messages": [{"role": "user", "content": "journaled-chat"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            with outage_recovery.OutageRecovery(
                Path(tmp) / "journal.sqlite", enabled=True
            ) as recovery:
                first = client.journaled_chat("journal-1", body, recovery)
                self.assertEqual(first.state, "completed")
                self.assertEqual(len(upstream.requests), 1)
                events = []
                with self.assertRaises(outage_recovery.OutageConflict):
                    client.journaled_chat(
                        "journal-1", body, recovery, on_event=events.append
                    )
                self.assertEqual(len(upstream.requests), 1)
                self.assertEqual(events, [])
                self.assertEqual(
                    desktop.journaled_chat("journal-2", body, recovery).state,
                    "completed",
                )
        with self.assertRaises(gs.ConfigError):
            client.journaled_chat("journal-3", body, None)
        no_surface = gs.GatewayClient(
            adapter.endpoint, adapter.issue("lead", "terminal").token,
            expected_identity=IDENTITY,
        )
        with self.assertRaises(gs.ConfigError):
            no_surface.journaled_chat("journal-4", body, object())

    def test_configured_recovery_owns_ordinary_chat_and_stream_requests(self):
        import outage_recovery

        upstream, adapter = self.make_stack()
        body = {
            "model": "auto",
            "messages": [{"role": "user", "content": "incremental-text"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            with outage_recovery.OutageRecovery(
                Path(tmp) / "journal.sqlite", enabled=True
            ) as recovery:
                for surface in gs.CLIENT_SURFACES:
                    with self.subTest(surface=surface):
                        issued = adapter.issue("lead", surface)
                        config = {
                            "mode": "client-config",
                            "endpoint": adapter.endpoint,
                            "server_identity": IDENTITY,
                            surface: {"endpoint": adapter.endpoint, "server_identity": IDENTITY},
                        }
                        client = gs.client_from_config(
                            config, surface, issued, recovery=recovery,
                        )
                        chat_id, stream_id = surface + "-chat", surface + "-stream"
                        before = len(upstream.requests)
                        self.assertIn("choices", client.chat(body, request_id=chat_id))
                        self.assertEqual(recovery.report(chat_id).state, "completed")
                        with self.assertRaises(outage_recovery.OutageConflict):
                            client.chat(body, request_id=chat_id)
                        events = []
                        stream = client.stream_chat(
                            dict(body, stream=True), request_id=stream_id,
                            on_event=events.append,
                        )
                        self.assertEqual([event["choices"][0]["delta"]["content"]
                                          for event in events], ["first", "second"])
                        self.assertEqual(stream.collect()["text"], "firstsecond")
                        self.assertEqual(recovery.report(stream_id).state, "completed")
                        with self.assertRaises(outage_recovery.OutageConflict):
                            client.stream_chat(dict(body, stream=True), request_id=stream_id)
                        self.assertEqual(len(upstream.requests), before + 2)

    def test_configured_recovery_cancels_inflight_stream_for_both_clients(self):
        import outage_recovery

        upstream, adapter = self.make_stack()
        body = {
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "slow-cancel"}],
        }
        expected_rows = 0
        for surface in gs.CLIENT_SURFACES:
            with self.subTest(surface=surface), tempfile.TemporaryDirectory() as tmp:
                issued = adapter.issue("lead", surface)
                with outage_recovery.OutageRecovery(
                    Path(tmp) / "journal.sqlite", enabled=True
                ) as recovery:
                    client = gs.GatewayClient(
                        adapter.endpoint, issued.token, expected_identity=IDENTITY,
                        surface=surface, recovery=recovery,
                    )
                    request_id = "cancel-" + surface
                    seen = []

                    def on_event(event):
                        seen.append(event)
                        if len(seen) == 1:
                            client.cancel(request_id)

                    before = len(upstream.requests)
                    with self.assertRaises(gs.GatewayClientError) as cancelled:
                        client.stream_chat(
                            body, request_id=request_id, on_event=on_event,
                        )
                    self.assertEqual(cancelled.exception.code, "request_cancelled")
                    self.assertEqual(len(seen), 1)
                    report = recovery.report(request_id)
                    self.assertEqual(
                        (report.state, report.work, report.acknowledgement),
                        ("cancelled", "uncertain", "cancelled"),
                    )
                    with self.assertRaises(outage_recovery.OutageConflict):
                        client.stream_chat(body, request_id=request_id)
                    self.assertEqual(len(upstream.requests), before + 1)
                    expected_rows += 1
                    self.assertTrue(wait_until(
                        lambda: len(adapter.ledger.rows()) == expected_rows
                    ))
                    row = adapter.ledger.rows()[-1]
                    self.assertEqual(row["status"], "cancelled")
                    self.assertTrue(row["terminal"])
                    self.assertTrue(row["upstream_cancelled"])
                    self.assertEqual(row["dispatch_attempts"], 1)
                    self.assertTrue(client.cancel(request_id).state == "cancelled")
                    self.assertEqual(len(upstream.requests), before + 1)

    def test_configured_recovery_reconnect_denies_revoked_authorization_without_dispatch(self):
        import outage_recovery

        upstream, adapter = self.make_stack()
        body = {"model": "auto", "messages": [{"role": "user", "content": "ok"}]}
        for surface in gs.CLIENT_SURFACES:
            with self.subTest(surface=surface), tempfile.TemporaryDirectory() as tmp:
                issued = adapter.issue("lead", surface)
                with outage_recovery.OutageRecovery(
                    Path(tmp) / "journal.sqlite", enabled=True
                ) as recovery:
                    client = gs.GatewayClient(
                        adapter.endpoint, issued.token, expected_identity=IDENTITY,
                        surface=surface, recovery=recovery,
                    )
                    request_id = "revoked-" + surface
                    recovery.prepare(request_id, client=client, body=body)
                    recovery.disconnect(request_id, "before_dispatch")
                    adapter.store.revoke(issued.id)
                    before = len(upstream.requests)
                    with self.assertRaises(PermissionError):
                        recovery.reconnect(request_id, client)
                    denied = recovery.report(request_id)
                    self.assertEqual(
                        (denied.work, denied.route_status, denied.next_action, denied.reason),
                        ("unsent", "denied", "cancel", "revoked_credentials"),
                    )
                    with self.assertRaises(PermissionError):
                        client.chat(body, request_id=request_id)
                    self.assertEqual(len(upstream.requests), before)
                    self.assertEqual(recovery.report(request_id).route_status, "denied")

    def test_configured_recovery_does_not_replay_uncertain_requests(self):
        import outage_recovery

        upstream, adapter = self.make_stack()
        issued = adapter.issue("lead", "desktop")

        def client(recovery):
            return gs.GatewayClient(
                adapter.endpoint, issued.token, expected_identity=IDENTITY,
                surface="desktop", recovery=recovery,
            )

        with tempfile.TemporaryDirectory() as tmp:
            with outage_recovery.OutageRecovery(
                Path(tmp) / "journal.sqlite", enabled=True
            ) as recovery:
                enabled = client(recovery)
                for stream, prompt in ((False, "nonstream-malformed"), (True, "missing-done")):
                    with self.subTest(stream=stream):
                        body = {
                            "model": "auto", "stream": stream,
                            "messages": [{"role": "user", "content": prompt}],
                        }
                        send = enabled.stream_chat if stream else enabled.chat
                        before = len(upstream.requests)
                        with self.assertRaises(gs.GatewayClientError):
                            send(body, request_id=prompt)
                        self.assertEqual(recovery.report(prompt).state, "uncertain")
                        with self.assertRaises(outage_recovery.OutageConflict):
                            send(body, request_id=prompt)
                        self.assertEqual(len(upstream.requests), before + 1)

        disabled = client(False)
        body = {"model": "auto", "messages": [{"role": "user", "content": "ok"}]}
        before = len(upstream.requests)
        self.assertIn("choices", disabled.chat(body, request_id="direct"))
        self.assertEqual(
            disabled.stream_chat(dict(body, stream=True), request_id="direct").collect()["text"],
            "ok",
        )
        self.assertEqual(len(upstream.requests), before + 2)

    def test_model_discovery_is_incremental_and_streams_are_bounded(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        body = {
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "incremental-text"}],
        }
        start = time.monotonic()
        stream = client.stream_chat(body)
        iterator = iter(stream)
        first = next(iterator)
        first_at = time.monotonic() - start
        second = next(iterator)
        second_at = time.monotonic() - start
        remainder = list(iterator)
        self.assertEqual(first["choices"][0]["delta"]["content"], "first")
        self.assertEqual(second["choices"][0]["delta"]["content"], "second")
        self.assertEqual(remainder, [])
        self.assertGreaterEqual(second_at - first_at, 0.08)
        self.assertLess(first_at, second_at)
        self.assertTrue(stream.saw_done)
        self.assertIsNone(stream.error_event)
        self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) == 1))
        rows = adapter.ledger.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "completed")
        self.assertFalse(rows[0]["upstream_cancelled"])
        self.assertEqual(len(upstream.requests), 1)

    def test_fragmented_tool_arguments_usage_and_single_accounting_record(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        result = client.stream_chat({
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "stream-tools"}],
            "tools": [{
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "read one repository file",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                },
            }],
        }).collect()
        self.assertIsNone(result["error"])
        self.assertEqual(result["text"], "Hello")
        self.assertEqual(result["finish_reason"], "tool_calls")
        self.assertEqual(result["tool_calls"], [{
            "index": 0,
            "id": "call_1",
            "name": "read_file",
            "arguments": '{"path":"notes.txt"}',
        }])
        self.assertEqual(result["usage"]["prompt_tokens"], 12)
        self.assertEqual(result["usage"]["completion_tokens"], 7)
        self.assertEqual(result["usage"]["output_tokens"], 7)
        self.assertEqual(result["usage"]["total_tokens"], 19)
        self.assertEqual(result["usage"]["reasoning_tokens"], 2)
        self.assertEqual(result["usage"]["cache_read_input_tokens"], 3)
        self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) == 1))
        rows = adapter.ledger.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["terminal"])
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["stream"], True)
        self.assertEqual(row["grant"], "lead")
        self.assertEqual(row["client"], "terminal")
        self.assertEqual(row["model"], "auto")
        self.assertTrue(row["upstream_dispatched"])
        self.assertFalse(row["upstream_cancelled"])
        self.assertEqual(row["dispatch_attempts"], 1)
        self.assertEqual(row["prompt_tokens"], 12)
        self.assertEqual(row["completion_tokens"], 7)
        self.assertEqual(row["output_tokens"], 7)
        self.assertEqual(row["total_tokens"], 19)
        self.assertEqual(row["reasoning_tokens"], 2)
        self.assertEqual(row["cache_read_input_tokens"], 3)
        self.assertEqual(row["tool_call_count"], 1)
        self.assertIsNone(row["error"])
        self.assertRegex(row["dispatch"], r"^[a-f0-9]{32}$")
        self.assertRegex(row["attempt_id"], r"^[a-f0-9]{64}$")
        self.assertNotIn(credential.token, json.dumps(row))
        self.assertEqual(len(upstream.requests), 1)
        self.assertEqual(upstream.requests[0]["body"]["model"], "auto")
        self.assertEqual(len(upstream.requests[0]["body"]["tools"]), 1)
        self.assertNotIn("authorization", upstream.requests[0]["headers"])

    def test_nonstream_tool_response_usage_and_request_validation(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        response = client.chat({
            "model": "auto",
            "messages": [{"role": "user", "content": "nonstream-tools"}],
        })
        self.assertEqual(response["choices"][0]["message"]["content"], "done")
        self.assertEqual(
            response["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"],
            '{"path":"a.txt"}',
        )
        rows = adapter.ledger.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "completed")
        self.assertEqual(rows[0]["stream"], False)
        self.assertEqual(rows[0]["tool_call_count"], 1)
        self.assertEqual(rows[0]["prompt_tokens"], 9)
        self.assertEqual(rows[0]["completion_tokens"], 4)
        self.assertEqual(rows[0]["reasoning_tokens"], 2)

        with self.assertRaises(gs.GatewayClientError) as invalid:
            client.chat({
                "model": "auto",
                "messages": [{"role": "user", "content": "nonstream-simple"}],
                "unsupported_field": True,
            })
        self.assertEqual(invalid.exception.status, 400)
        self.assertEqual(invalid.exception.code, "invalid_request")
        self.assertEqual(len(upstream.requests), 1)

        with self.assertRaises(gs.ConfigError):
            client.chat({
                "model": "auto",
                "stream": True,
                "messages": [{"role": "user", "content": "x"}],
            })
        with self.assertRaises(gs.ConfigError):
            client.stream_chat({
                "model": "auto",
                "stream": False,
                "messages": [{"role": "user", "content": "x"}],
            })

    def test_reasoning_effort_is_allowed_and_validated(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        base = {
            "model": "auto",
            "messages": [{"role": "user", "content": "nonstream-simple"}],
        }
        for effort in ("none", "minimal", "low", "medium", "high", "xhigh"):
            with self.subTest(effort=effort):
                body = dict(base, reasoning_effort=effort)
                self.assertEqual(gs._validate_chat_request(body), body)
        response = client.chat(dict(base, reasoning_effort="medium"))
        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(len(upstream.requests), 1)
        self.assertEqual(upstream.requests[0]["body"]["reasoning_effort"], "medium")
        invalid = (
            None, True, 1, [], ["medium"], {}, {"level": "medium"},
            "", "MEDIUM", "ultra", " medium",
        )
        for effort in invalid:
            with self.subTest(invalid=effort):
                with self.assertRaises(ValueError):
                    gs._validate_chat_request(dict(base, reasoning_effort=effort))
        with self.assertRaises(ValueError):
            gs._validate_chat_request(dict(base, unsupported_field=True))
        with self.assertRaises(gs.GatewayClientError) as rejected:
            client.chat(dict(base, reasoning_effort="ultra"))
        self.assertEqual(rejected.exception.status, 400)
        self.assertEqual(rejected.exception.code, "invalid_request")
        self.assertEqual(len(upstream.requests), 1)

    def test_worker_native_title_prompt_is_denied_without_ledger(self):
        upstream, adapter = self.make_stack()
        client = self.client(adapter, adapter.issue("worker", "desktop"))
        prefix = "You name conversations so the user can find them later in a list of past sessions."
        title_messages = (
            [{"role": "system", "content": prefix + " Use a short title."}, {"role": "user", "content": "hello"}],
            [{"role": "developer", "content": [{"type": "text", "text": prefix}]}, {"role": "user", "content": "hello"}],
        )
        for messages in title_messages:
            with self.subTest(messages=messages):
                with self.assertRaises(gs.GatewayClientError) as rejected:
                    client.chat({"model": "work", "messages": messages})
                self.assertEqual(rejected.exception.status, 403)
                self.assertEqual(rejected.exception.code, "worker_title_not_granted")
        self.assertEqual(len(upstream.requests), 0)
        self.assertEqual(len(adapter.ledger.rows()), 0)
        response = client.chat({
            "model": "work",
            "messages": [{"role": "user", "content": prefix + " ordinary question"}],
            "stream": False,
        })
        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(len(upstream.requests), 1)

    def test_nonstream_malformed_responses_are_terminal(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        for index, prompt in enumerate(("nonstream-malformed", "nonstream-bad-choices"), 1):
            with self.subTest(prompt=prompt):
                with self.assertRaises(gs.GatewayClientError) as malformed:
                    client.chat({
                        "model": "auto",
                        "messages": [{"role": "user", "content": prompt}],
                    })
                self.assertEqual(malformed.exception.status, 502)
                self.assertEqual(malformed.exception.code, "malformed_response")
                self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) >= index))
        rows = adapter.ledger.rows()
        self.assertEqual([row["status"] for row in rows],
                         ["malformed_response", "malformed_response"])
        self.assertTrue(all(row["terminal"] for row in rows))
        self.assertEqual(len(upstream.requests), 2)

    def test_malformed_stream_variants_are_terminal_and_not_retried(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        prompts = ("malformed-json", "missing-done", "truncated-event", "bad-sse-line")
        for index, prompt in enumerate(prompts, 1):
            with self.subTest(prompt=prompt):
                result = client.stream_chat({
                    "model": "auto",
                    "stream": True,
                    "messages": [{"role": "user", "content": prompt}],
                }).collect()
                self.assertIsNotNone(result["error"])
                self.assertEqual(result["error"]["code"], "malformed_stream")
                self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) >= index))
        rows = adapter.ledger.rows()
        self.assertEqual([row["status"] for row in rows],
                         ["malformed_stream"] * len(prompts))
        self.assertTrue(all(row["terminal"] for row in rows))
        self.assertTrue(all(row["dispatch_attempts"] == 1 for row in rows))
        self.assertEqual(len(upstream.requests), len(prompts))

    def test_malformed_stream_raw_http_is_terminal(self):
        from http.client import HTTPConnection
        from urllib.parse import urlsplit

        upstream, adapter = self.make_stack()
        credential = adapter.issue("worker", "desktop")
        endpoint = urlsplit(adapter.endpoint)
        connection = HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)
        try:
            connection.request(
                "POST",
                "/v1/chat/completions",
                body='{"model":"work","stream":true,"messages":[{"role":"user","content":"malformed-json"}]}',
                headers={"Authorization": f"Bearer {credential.token}"},
            )
            response = connection.getresponse()
            body = response.read()
        finally:
            connection.close()
        self.assertEqual(response.status, 502)
        self.assertEqual(response.getheader("x-should-retry"), "false")
        self.assertEqual(response.getheader(gs.IDENTITY_HEADER), IDENTITY)
        self.assertEqual(json.loads(body)["error"]["code"], "malformed_stream")
        self.assertEqual(len(upstream.requests), 1)
        rows = adapter.ledger.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "malformed_stream")
        self.assertTrue(rows[0]["terminal"])
        self.assertEqual(rows[0]["dispatch_attempts"], 1)

    def test_upstream_denial_is_reported_and_accounted(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        with self.assertRaises(gs.GatewayClientError) as nonstream:
            client.chat({
                "model": "auto",
                "messages": [{"role": "user", "content": "deny"}],
            })
        self.assertEqual(nonstream.exception.status, 403)
        self.assertEqual(nonstream.exception.code, "upstream_denied")
        with self.assertRaises(gs.GatewayClientError) as streaming:
            client.stream_chat({
                "model": "auto",
                "stream": True,
                "messages": [{"role": "user", "content": "deny"}],
            })
        self.assertEqual(streaming.exception.status, 403)
        self.assertEqual(streaming.exception.code, "upstream_denied")
        rows = adapter.ledger.rows()
        self.assertEqual([row["status"] for row in rows],
                         ["upstream_denied", "upstream_denied"])
        self.assertEqual(len(upstream.requests), 2)

    def test_upstream_server_error_is_not_retried(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        with self.assertRaises(gs.GatewayClientError) as failure:
            client.chat({
                "model": "auto",
                "messages": [{"role": "user", "content": "upstream-error"}],
            })
        self.assertEqual(failure.exception.status, 500)
        self.assertEqual(failure.exception.code, "upstream_error")
        self.assertEqual(len(upstream.requests), 1)
        rows = adapter.ledger.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "upstream_error")


class CancellationAndAccountingTests(GatewayStreamTestCase):
    def test_inflight_cancellation_records_one_terminal_row_and_closes_upstream(self):
        upstream, adapter = self.make_stack()
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        stream = client.stream_chat({
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "slow-cancel"}],
        })
        iterator = iter(stream)
        first = next(iterator)
        self.assertEqual(first["choices"][0]["delta"]["content"], "first")
        stream.cancel()
        iterator.close()
        self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) == 1))
        rows = adapter.ledger.rows()
        row = rows[0]
        self.assertEqual(row["status"], "cancelled")
        self.assertTrue(row["terminal"])
        self.assertTrue(row["upstream_cancelled"])
        self.assertTrue(row["upstream_dispatched"])
        self.assertEqual(row["dispatch_attempts"], 1)
        self.assertEqual(row["error"], "client_disconnected")
        self.assertTrue(upstream.aborted.wait(3.0))
        self.assertEqual(len(upstream.requests), 1)
        time.sleep(0.1)
        self.assertEqual(len(adapter.ledger.rows()), 1)

    def test_cancellation_while_upstream_is_idle_is_prompt_and_terminal(self):
        def stalled_stream(handler, _record):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            handler.wfile.flush()
            while True:
                readable, _, _ = select.select([handler.connection], [], [], 0.05)
                if not readable:
                    continue
                try:
                    peek = handler.connection.recv(1, socket.MSG_PEEK)
                except OSError:
                    peek = b""
                if peek == b"":
                    raise ConnectionResetError("upstream client cancelled")

        upstream, adapter = self.make_stack(script=stalled_stream)
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        stream = client.stream_chat({
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "stalled"}],
        })
        stream.cancel()
        stream.close()
        self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) == 1, timeout=2.0))
        row = adapter.ledger.rows()[0]
        self.assertEqual(row["status"], "cancelled")
        self.assertTrue(row["terminal"])
        self.assertTrue(row["upstream_cancelled"])
        self.assertTrue(row["upstream_dispatched"])
        self.assertEqual(row["dispatch_attempts"], 1)
        self.assertEqual(row["error"], "client_disconnected")
        self.assertTrue(upstream.aborted.wait(2.0))
        self.assertEqual(len(upstream.requests), 1)
        time.sleep(0.1)
        self.assertEqual(len(adapter.ledger.rows()), 1)

    def test_cancellation_wins_over_transport_close_race_exception(self):
        transport = _CancelRaceTransport()
        adapter = gs.GatewayAdapter(
            transport, identity=IDENTITY, upstream_timeout=1.0
        ).start()
        self.addCleanup(adapter.stop)
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        stream = client.stream_chat({
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "fixture"}],
        })
        self.assertIsNotNone(transport.response)
        self.assertTrue(transport.response.started.wait(2.0))
        stream.cancel()
        stream.close()
        self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) == 1, timeout=2.0))
        rows = adapter.ledger.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "cancelled")
        self.assertTrue(row["terminal"])
        self.assertTrue(row["upstream_cancelled"])
        self.assertEqual(row["error"], "client_disconnected")
        self.assertEqual(row["dispatch_attempts"], 1)
        self.assertTrue(wait_until(lambda: transport.response.closed, timeout=2.0))
        self.assertEqual(transport.dispatches, 1)
        time.sleep(0.1)
        self.assertEqual(len(adapter.ledger.rows()), 1)

    def test_ambiguous_stream_interruption_records_once_without_redispatch(self):
        transport = _FakeTransport("stream-interrupt")
        adapter = gs.GatewayAdapter(
            transport, identity=IDENTITY, upstream_timeout=1.0
        ).start()
        self.addCleanup(adapter.stop)
        credential = adapter.issue("lead", "terminal")
        client = self.client(adapter, credential)
        result = client.stream_chat({
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "fixture"}],
        }).collect()
        self.assertEqual(result["text"], "partial")
        self.assertIsNotNone(result["error"])
        self.assertEqual(result["error"]["code"], "upstream_stream_interrupted")
        self.assertEqual(transport.dispatches, 1)
        self.assertTrue(transport.response.closed)
        rows = adapter.ledger.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "ambiguous")
        self.assertTrue(rows[0]["terminal"])
        self.assertEqual(rows[0]["error"], "upstream_stream_interrupted")
        self.assertEqual(rows[0]["dispatch_attempts"], 1)

    def test_ambiguous_dispatch_and_nonstream_read_do_not_retry(self):
        for mode, code in (
            ("dispatch", "upstream_unavailable"),
            ("read-interrupt", "upstream_response_interrupted"),
        ):
            with self.subTest(mode=mode):
                transport = _FakeTransport(mode)
                adapter = gs.GatewayAdapter(
                    transport, identity=IDENTITY, upstream_timeout=1.0
                ).start()
                self.addCleanup(adapter.stop)
                credential = adapter.issue("lead", "terminal")
                client = self.client(adapter, credential)
                with self.assertRaises(gs.GatewayClientError) as failure:
                    client.chat({
                        "model": "auto",
                        "messages": [{"role": "user", "content": "fixture"}],
                    })
                self.assertEqual(failure.exception.status, 502)
                self.assertEqual(failure.exception.code, code)
                self.assertEqual(transport.dispatches, 1)
                if transport.response is not None:
                    self.assertTrue(transport.response.closed)
                rows = adapter.ledger.rows()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "ambiguous")
                self.assertTrue(rows[0]["terminal"])
                self.assertEqual(rows[0]["dispatch_attempts"], 1)
                self.assertEqual(rows[0]["error"], code)

    def test_accounting_ledger_appends_private_single_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "usage.jsonl"
            ledger = gs.AccountingLedger(path)
            row = {
                "dispatch": "a" * 32,
                "attempt_id": "b" * 64,
                "status": "completed",
                "dispatch_attempts": 1,
                "tool_call_count": 0,
                "prompt_tokens": 1,
                "completion_tokens": 2,
                "total_tokens": 3,
            }
            recorded = ledger.record(row)
            self.assertEqual(recorded, row)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0]), row)
            with self.assertRaises(ValueError):
                ledger.record(dict(row))
            with self.assertRaises(ValueError):
                ledger.record(dict(row, dispatch="c" * 32, prompt_tokens=True))
            with self.assertRaises(ValueError):
                ledger.record(dict(row, dispatch="c" * 32, status="running"))
            self.assertEqual(len(ledger.rows()), 1)


class TlsTransportTests(GatewayStreamTestCase):
    def test_tls_listener_verifies_trusted_certificate_and_rejects_bad_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            material = generate_tls_material(root)
            trusted = ssl.create_default_context(cafile=str(material["ca_cert"]))
            untrusted = ssl.create_default_context()
            good_server = server_tls_context(
                material["good_cert"], material["good_key"]
            )
            wrong_server = server_tls_context(
                material["wrong_cert"], material["wrong_key"]
            )

            upstream, adapter = self.make_stack(ssl_context=good_server)
            self.assertTrue(
                adapter.endpoint.startswith("https://127.0.0.1:"), adapter.endpoint
            )
            credential = adapter.issue("lead", "terminal")
            untrusted_client = gs.GatewayClient(
                adapter.endpoint,
                credential.token,
                expected_identity=IDENTITY,
                ssl_context=untrusted,
            )
            with self.assertRaises(gs.IdentityError) as untrusted_error:
                untrusted_client.models()
            self.assertEqual(untrusted_error.exception.code, "tls_identity_mismatch")
            self.assertEqual(upstream.requests, [])
            self.assertEqual(adapter.ledger.rows(), [])

            client = gs.GatewayClient(
                adapter.endpoint,
                credential.token,
                expected_identity=IDENTITY,
                ssl_context=trusted,
            )
            self.assertEqual(
                [item["id"] for item in client.models()["data"]],
                ["auto", "work"],
            )
            response = client.chat({
                "model": "auto",
                "messages": [{"role": "user", "content": "nonstream-simple"}],
            })
            self.assertEqual(response["choices"][0]["message"]["content"], "ok")
            result = client.stream_chat({
                "model": "auto",
                "stream": True,
                "messages": [{"role": "user", "content": "incremental-text"}],
            }).collect()
            self.assertEqual(result["text"], "firstsecond")
            self.assertIsNone(result["error"])
            self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) == 2))
            self.assertEqual(
                [row["status"] for row in adapter.ledger.rows()],
                ["completed", "completed"],
            )
            self.assertEqual(len(upstream.requests), 2)

            wrong_upstream, wrong_adapter = self.make_stack(ssl_context=wrong_server)
            wrong_credential = wrong_adapter.issue("lead", "terminal")
            wrong_client = gs.GatewayClient(
                wrong_adapter.endpoint,
                wrong_credential.token,
                expected_identity=IDENTITY,
                ssl_context=trusted,
            )
            with self.assertRaises(gs.IdentityError) as host_error:
                wrong_client.models()
            self.assertEqual(host_error.exception.code, "tls_identity_mismatch")
            self.assertEqual(wrong_upstream.requests, [])
            self.assertEqual(wrong_adapter.ledger.rows(), [])

    def test_tls_stream_cancellation_records_one_terminal_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            material = generate_tls_material(root)
            trusted = ssl.create_default_context(cafile=str(material["ca_cert"]))
            server_context = server_tls_context(
                material["good_cert"], material["good_key"]
            )
            upstream, adapter = self.make_stack(ssl_context=server_context)
            credential = adapter.issue("lead", "terminal")
            client = gs.GatewayClient(
                adapter.endpoint,
                credential.token,
                expected_identity=IDENTITY,
                ssl_context=trusted,
            )
            stream = client.stream_chat({
                "model": "auto",
                "stream": True,
                "messages": [{"role": "user", "content": "slow-cancel"}],
            })
            iterator = iter(stream)
            first = next(iterator)
            self.assertEqual(first["choices"][0]["delta"]["content"], "first")
            stream.cancel()
            iterator.close()
            self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) == 1))
            row = adapter.ledger.rows()[0]
            self.assertEqual(row["status"], "cancelled")
            self.assertTrue(row["terminal"])
            self.assertTrue(row["upstream_cancelled"])
            self.assertEqual(row["dispatch_attempts"], 1)
            self.assertTrue(upstream.aborted.wait(3.0))
            time.sleep(0.1)
            self.assertEqual(len(adapter.ledger.rows()), 1)

    def test_tls_contexts_validate_and_adapter_rejects_public_binds(self):
        insecure = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        insecure.check_hostname = False
        insecure.verify_mode = ssl.CERT_NONE
        for context in (object(), insecure):
            with self.subTest(context=type(context).__name__):
                with self.assertRaises(gs.ConfigError):
                    gs.GatewayClient(
                        "https://gateway.internal/v1",
                        "token",
                        expected_identity=IDENTITY,
                        ssl_context=context,
                    )
                with self.assertRaises(gs.ConfigError):
                    gs.HttpUpstream(
                        "https://upstream.internal/v1", ssl_context=context
                    )
        with self.assertRaises(gs.ConfigError):
            gs.GatewayAdapter(
                _FakeTransport("dispatch"),
                identity=IDENTITY,
                host="0.0.0.0",
                ssl_context=object(),
            )
        with self.assertRaises(gs.ConfigError):
            gs.GatewayAdapter(
                _FakeTransport("dispatch"),
                identity=IDENTITY,
                ssl_context=object(),
            )


class ClientToolPermissionTests(GatewayStreamTestCase):
    def test_terminal_and_desktop_tools_and_denials_leave_local_permissions_unchanged(self):
        upstream, adapter = self.make_stack()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = fresh_home(root, permissions=True)
            before = tree_snapshot(home)
            plan = local_plan(endpoint=adapter.endpoint)
            plan["services"]["client"]["adopt"] = True
            report = install_plan.preview(plan, home)
            self.assertFalse(report["blocked"])
            config = gs.prepare_clients(report, server_identity=IDENTITY)
            credentials = {
                (surface, grant): adapter.issue(grant, surface)
                for surface in ("terminal", "desktop")
                for grant in ("lead", "worker")
            }
            tool_body = lambda model: {
                "model": model,
                "stream": True,
                "messages": [{"role": "user", "content": "stream-tools"}],
                "tools": [{
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "parameters": {
                            "type": "object",
                            "properties": {"path": {"type": "string"}},
                        },
                    },
                }],
            }
            for surface in ("terminal", "desktop"):
                lead = gs.client_from_config(
                    config, surface, credentials[(surface, "lead")]
                )
                worker = gs.client_from_config(
                    config, surface, credentials[(surface, "worker")]
                )
                with self.subTest(surface=surface, role="lead-permitted"):
                    result = lead.stream_chat(tool_body("auto")).collect()
                    self.assertIsNone(result["error"])
                    self.assertEqual(result["tool_calls"][0]["name"], "read_file")
                    self.assertEqual(
                        result["tool_calls"][0]["arguments"],
                        '{"path":"notes.txt"}',
                    )
                with self.subTest(surface=surface, role="worker-denied-lead-model"):
                    with self.assertRaises(gs.GatewayClientError) as denied:
                        worker.chat({
                            "model": "auto",
                            "messages": [{"role": "user", "content": "nonstream-simple"}],
                        })
                    self.assertEqual(denied.exception.code, "model_not_granted")
                with self.subTest(surface=surface, role="worker-permitted"):
                    result = worker.stream_chat(tool_body("work")).collect()
                    self.assertIsNone(result["error"])
                    self.assertEqual(result["tool_calls"][0]["name"], "read_file")
                with self.subTest(surface=surface, role="provider-denied-tool"):
                    with self.assertRaises(gs.GatewayClientError) as upstream_denied:
                        worker.chat({
                            "model": "work",
                            "messages": [{"role": "user", "content": "deny"}],
                        })
                    self.assertEqual(upstream_denied.exception.code, "upstream_denied")
            self.assertEqual(tree_snapshot(home), before)
            self.assertEqual(len(upstream.requests), 6)
            self.assertTrue(wait_until(lambda: len(adapter.ledger.rows()) == 6))
            rows = adapter.ledger.rows()
            self.assertEqual(len(rows), 6)
            self.assertEqual(
                [row["status"] for row in rows],
                ["completed", "completed", "upstream_denied"] * 2,
            )
            self.assertEqual(
                sorted({(row["client"], row["grant"]) for row in rows}),
                [("desktop", "lead"), ("desktop", "worker"),
                 ("terminal", "lead"), ("terminal", "worker")],
            )
            permissions = json.loads(
                (home / ".config/opencode/opencode.json").read_text(encoding="utf-8")
            )["permission"]
            self.assertEqual(permissions, {
                "edit": "ask",
                "bash": "deny",
                "webfetch": "deny",
            })


class DesktopClientVerificationTests(unittest.TestCase):
    def valid_evidence(self):
        return {
            "schema_version": gs.DESKTOP_EVIDENCE_SCHEMA,
            "surface": "desktop",
            "client": {
                "kind": "desktop",
                "name": "OpenCode Desktop",
                "version": "fixture-version",
            },
            "identity": {"expected": IDENTITY, "verified": True},
            "streaming": {
                "model": "work",
                "incremental": True,
                "final_text": "DESK-OK",
                "tool_calls": ["read"],
                "usage": {
                    "prompt_tokens": 21,
                    "completion_tokens": 5,
                    "total_tokens": 26,
                },
            },
            "denied": {
                "model": "auto",
                "rejected": True,
                "reason": "model_not_granted",
            },
            "cancellation": {
                "in_flight": True,
                "cancelled": True,
                "terminal": True,
            },
            "malformed_stream": {
                "model": "work",
                "terminal": True,
                "error_code": "malformed_stream",
            },
            "boundaries": {
                "unreachable": True,
                "statuses": {
                    route: 404 for route in gs.DESKTOP_DENIED_ROUTES
                },
            },
        }

    def validate(self, evidence):
        return gs.validate_desktop_verification(
            evidence,
            expected_identity=IDENTITY,
            allowed_model="work",
            denied_model="auto",
            final_text="DESK-OK",
            tool_name="read",
        )

    def test_desktop_client_resolution_never_falls_back_to_cli(self):
        for absent in (None, "", "   "):
            with self.subTest(absent=absent):
                with self.assertRaises(gs.DesktopClientError) as error:
                    gs.resolve_desktop_client(absent)
                self.assertEqual(error.exception.code, "desktop_client_absent")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cli = root / "opencode"
            cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            cli.chmod(0o700)
            desktop = root / "OpenCodeDesktop"
            desktop.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            desktop.chmod(0o700)
            non_executable = root / "not-executable"
            non_executable.write_text("fixture\n", encoding="utf-8")
            non_executable.chmod(0o600)
            directory = root / "bundle"
            directory.mkdir()
            link = root / "desktop-cli-link"
            os.symlink(cli, link)

            cases = (
                ("desktop-client", "desktop_client_invalid"),
                (str(root / "missing"), "desktop_client_missing"),
                (str(directory), "desktop_client_invalid"),
                (str(non_executable), "desktop_client_not_executable"),
                (str(cli), "cli_surrogate_rejected"),
                (str(link), "cli_surrogate_rejected"),
                (str(desktop), None),
            )
            for value, expected_code in cases:
                with self.subTest(value=value):
                    if expected_code is None:
                        self.assertEqual(
                            gs.resolve_desktop_client(value, cli_binary=cli),
                            str(desktop),
                        )
                    else:
                        with self.assertRaises(gs.DesktopClientError) as error:
                            gs.resolve_desktop_client(value, cli_binary=cli)
                        self.assertEqual(error.exception.code, expected_code)
            self.assertEqual(
                gs.resolve_desktop_client(str(desktop), cli_binary=None),
                str(desktop),
            )
            with self.assertRaises(gs.DesktopClientError) as error:
                gs.resolve_desktop_client(str(desktop), cli_binary=desktop)
            self.assertEqual(error.exception.code, "cli_surrogate_rejected")

    def test_desktop_verification_evidence_fails_closed_on_missing_claims(self):
        self.assertEqual(self.validate(self.valid_evidence()), self.valid_evidence())
        with self.assertRaises(gs.DesktopClientError) as error:
            self.validate([])
        self.assertEqual(error.exception.code, "desktop_verification_failed")
        mutations = {
            "schema": lambda item: item.update(schema_version=2),
            "surface": lambda item: item.update(surface="terminal"),
            "cli kind": lambda item: item["client"].update(kind="cli"),
            "missing client name": lambda item: item["client"].update(name=""),
            "missing client version": lambda item: item["client"].pop("version"),
            "identity expected": lambda item: item["identity"].update(
                expected="other-gateway"
            ),
            "identity unverified": lambda item: item["identity"].update(verified=False),
            "streaming not incremental": lambda item: item["streaming"].update(
                incremental=False
            ),
            "wrong model": lambda item: item["streaming"].update(model="auto"),
            "wrong final text": lambda item: item["streaming"].update(
                final_text="other"
            ),
            "missing tool": lambda item: item["streaming"].update(tool_calls=[]),
            "missing usage": lambda item: item["streaming"].pop("usage"),
            "zero usage": lambda item: item["streaming"]["usage"].update(
                prompt_tokens=0
            ),
            "boolean usage": lambda item: item["streaming"]["usage"].update(
                total_tokens=True
            ),
            "wrong denied model": lambda item: item["denied"].update(model="work"),
            "denial not rejected": lambda item: item["denied"].update(rejected=False),
            "empty denial reason": lambda item: item["denied"].update(reason=""),
            "cancel not in flight": lambda item: item["cancellation"].update(
                in_flight=False
            ),
            "cancel not observed": lambda item: item["cancellation"].update(
                cancelled=False
            ),
            "cancel not terminal": lambda item: item["cancellation"].update(
                terminal=False
            ),
            "malformed wrong model": lambda item: item["malformed_stream"].update(
                model="auto"
            ),
            "malformed not terminal": lambda item: item["malformed_stream"].update(
                terminal=False
            ),
            "malformed wrong error": lambda item: item["malformed_stream"].update(
                error_code="completed"
            ),
            "boundaries reachable": lambda item: item["boundaries"].update(
                unreachable=False
            ),
            "boundaries missing route": lambda item: item["boundaries"][
                "statuses"
            ].pop("/admin"),
            "boundaries non-404": lambda item: item["boundaries"]["statuses"].update(
                {"/v1/admin": 200}
            ),
            "boundaries statuses not object": lambda item: item["boundaries"].update(
                statuses=[]
            ),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                evidence = self.valid_evidence()
                mutate(evidence)
                with self.assertRaises(gs.DesktopClientError) as error:
                    self.validate(evidence)
                self.assertEqual(error.exception.code, "desktop_verification_failed")


if __name__ == "__main__":
    unittest.main()
