"""Exercise the installed LiteLLM owner guard with disposable PostgreSQL and local chat."""

from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
from threading import Lock, Thread
import time
from uuid import uuid4

from test_mcp_integration import HOST, database, proxy, request


ALIAS = "owned-fixture"
MODEL = "gpt-4.1-mini"
PROMPT_ROUTE = "/v1/chat/completions"
OPERATION_HEADER = "x-opencode-owned-operation"
REQUEST_HEADER = "x-opencode-owned-request"
UPSTREAM_KEY = "sk-owned-fixture-upstream"
OUTPUT = "Fixture response terminal marker."


class LocalChat(BaseHTTPRequestHandler):
    """Count independently observed upstream requests and script terminal or cut streams."""

    def log_message(self, *_args):
        pass

    def do_POST(self):
        if self.path != PROMPT_ROUTE or self.headers.get("Authorization") != "Bearer " + UPSTREAM_KEY:
            self.send_error(403)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = body["messages"][-1]["content"]
        with self.server.calls_lock:
            self.server.calls.append(prompt)
        if prompt == "retryable gateway error":
            self.send_error(503)
            return
        usage = {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9}
        base = {"id": "chatcmpl-" + uuid4().hex, "model": MODEL, "created": 1}
        if not body.get("stream"):
            result = {**base, "object": "chat.completion", "usage": usage,
                      "choices": [{"index": 0, "message": {"role": "assistant", "content": OUTPUT},
                                   "finish_reason": "stop"}]}
            encoded = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        if prompt == "cut stream":
            self.send_header("Content-Length", "65536")
        self.end_headers()
        base["object"] = "chat.completion.chunk"

        def chunk(choices, **fields):
            self.wfile.write(("data: " + json.dumps({**base, "choices": choices, **fields}) + "\n\n").encode())
            self.wfile.flush()

        chunk([{"index": 0, "delta": {"role": "assistant", "content": OUTPUT},
                "finish_reason": None}])
        if prompt == "cut stream":
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        chunk([{"index": 0, "delta": {}, "finish_reason": "stop"}])
        chunk([], usage=usage)
        self.wfile.write(b"data: [DONE]\n\n")


@contextmanager
def local_chat():
    with ThreadingHTTPServer((HOST, 0), LocalChat) as server:
        server.calls = []
        server.calls_lock = Lock()
        service = Thread(target=server.serve_forever, daemon=True)
        service.start()
        try:
            yield server
        finally:
            server.shutdown()
            service.join(timeout=5)


def config_for(server):
    deployment = {"litellm_params": {"model": "openai/" + MODEL,
                                     "api_base": f"http://{HOST}:{server.server_port}/v1", "api_key": UPSTREAM_KEY},
                  "model_info": {"input_cost_per_token": 0.0001, "output_cost_per_token": 0.0001}}
    return {
        "model_list": [{"model_name": alias, **deployment} for alias in (ALIAS, "owned-fallback")],
        "general_settings": {
            "master_key": "os.environ/LITELLM_MASTER_KEY",
            "database_url": "os.environ/DATABASE_URL",
            "fail_closed_budget_enforcement": True,
        },
        "litellm_settings": {"callbacks": ["owned_provider.guard"], "telemetry": False},
        "router_settings": {"num_retries": 2, "disable_cooldowns": True,
                            "fallbacks": [{ALIAS: ["owned-fallback"]}]},
    }


def query(endpoint, action, operation, **fields):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(3)
        client.connect(str(endpoint))
        packet = {"action": action, "operation": operation, **fields}
        client.sendall((json.dumps(packet) + "\n").encode())
        with client.makefile("rb") as stream:
            data = json.loads(stream.readline(4096))
    if data.get("operation") != operation:
        raise AssertionError("Provider authority response did not bind the operation")
    return data


def poll(read, *, seconds=15, label):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if result := read():
                return result
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        time.sleep(.1)
    raise AssertionError(label)


def payload(prompt, stream):
    payload = {"model": ALIAS, "stream": stream, "max_tokens": 32,
               "messages": [{"role": "user", "content": prompt}]}
    if stream:
        payload["stream_options"] = {"include_usage": True}
    return json.dumps(payload).encode()


def chat(port, key, operation, digest, prompt, *, stream=False):
    conn = HTTPConnection(HOST, port, timeout=15)
    try:
        conn.request("POST", PROMPT_ROUTE, payload(prompt, stream), {
            "Authorization": "Bearer " + key, "Content-Type": "application/json",
            OPERATION_HEADER: operation, REQUEST_HEADER: digest,
        })
        response = conn.getresponse()
        try:
            body = response.read()
        except IncompleteRead as exc:
            body = exc.partial
        return response.status, body
    finally:
        conn.close()


def native_cli(binary, root, port, endpoint, key):
    home = root / "native-home"
    home.mkdir()
    source = Path(__file__).resolve().parent
    config = json.loads((source / "opencode.json").read_text())
    provider = config["providers"]["local-gateway"]
    provider["settings"] = {"baseURL": f"http://{HOST}:{port}/v1", "apiKey": key}
    provider["models"] = {ALIAS: provider["models"]["auto"]}
    config = {"model": f"local-gateway/{ALIAS}", "providers": {"local-gateway": provider},
              "enabled_providers": ["local-gateway"],
              "plugins": [{"package": str(source / "plugins/local-routing")}],
              "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}
    config_path = home / "opencode.json"
    config_path.write_text(json.dumps(config))
    config_path.chmod(0o600)
    operation = uuid4().hex
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "OPENCODE_CONFIG": str(config_path),
           "OPENCODE_DISABLE_PROJECT_CONFIG": "true", "OPENCODE_DISABLE_MODELS_FETCH": "true",
           "OPENCODE_DISABLE_FREE_MODELS": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
           "OPENCODE_RUN_PROVIDER_STATUS_SOCKET": str(endpoint), "OPENCODE_OWNED_OPERATION": operation}
    result = subprocess.run([binary, "run", "--standalone", "--format", "json", "--title",
                             "Owned gateway fixture", "native OpenCode request"],
                            cwd=home, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    assert result.returncode == 0 and OUTPUT.encode() in result.stdout, (
        f"Installed OpenCode exited {result.returncode}, terminal fixture response missing",
        (result.stdout + result.stderr).decode(errors="replace").replace(key, "[fixture key]")
        .replace(sha256(key.encode()).hexdigest(), "[fixture key hash]")[-3000:],
    )
    return operation


def stage(root, server, db_url, binary=None):
    endpoint = root / "owned.sock"
    gateway = Path(__file__).resolve().parents[1]
    env = {"PYTHONPATH": str(gateway), "OPENCODE_RUN_PROVIDER_STATUS_SOCKET": str(endpoint)}
    with proxy(root, config_for(server), db_url, extra_env=env,
               owned_launcher=gateway / "owned_provider.py") as (port, master):
        def issue(**limits):
            code, body = request(port, "/key/generate", master, {
                "models": [ALIAS, "owned-fallback"], "allowed_routes": [PROMPT_ROUTE],
                "max_budget": 0.2, "duration": "120s", **limits,
            })
            assert code == 200, f"Fixture virtual-key creation returned HTTP {code}"
            return json.loads(body)["key"]

        def request_id(label, stream=False):
            return sha256(b"POST\0" + PROMPT_ROUTE.encode() + b"\0" + payload(label, stream)).hexdigest()

        def admit(operation, digest, expected=True):
            result = query(endpoint, "admit", operation, request=digest)
            assert result == {"operation": operation, "request": digest, "admitted": expected}

        def status(operation, expected, *, seconds=15):
            return poll(lambda: query(endpoint, "status", operation) == {
                "operation": operation, "state": expected, "continuable": expected == "settled",
            }, seconds=seconds, label=f"Expected provider witness state {expected}")

        def authorized(operation, expected, *, seconds=15):
            return poll(lambda: query(endpoint, "authorize", operation) == {
                "operation": operation, "authorized": expected,
            }, seconds=seconds, label="Unexpected provider virtual-key authorization")

        def expect_calls(*expected):
            with server.calls_lock:
                assert server.calls == list(expected), "Unexpected upstream attempts"

        key = issue()
        ready_op, ready_id = uuid4().hex, request_id("positive")
        poll(lambda: endpoint.is_socket(), label="Owned provider control socket unavailable")
        admit(ready_op, ready_id)
        code, body = chat(port, key, ready_op, ready_id, "positive")
        assert code == 200 and OUTPUT.encode() in body, f"Positive fixture request returned HTTP {code}"
        status(ready_op, "settled")
        authorized(ready_op, True)
        admit(ready_op, ready_id, False)
        code, _ = chat(port, key, ready_op, ready_id, "positive")
        assert code >= 400, "The second identical HTTP pair was forwarded"
        expect_calls("positive")

        mismatch, mismatch_id = uuid4().hex, request_id("admitted content")
        admit(mismatch, mismatch_id)
        code, _ = chat(port, key, mismatch, mismatch_id, "altered content")
        assert code == 409, "The gateway admitted different bytes using the old receipt"
        status(mismatch, "unknown")
        expect_calls("positive")

        stream_op, stream_id = uuid4().hex, request_id("complete stream", True)
        admit(stream_op, stream_id)
        code, body = chat(port, key, stream_op, stream_id, "complete stream", stream=True)
        assert code == 200 and OUTPUT.encode() in body and b"[DONE]" in body
        status(stream_op, "settled")

        dropped_op, dropped_id = uuid4().hex, request_id("cut stream", True)
        admit(dropped_op, dropped_id)
        chat(port, key, dropped_op, dropped_id, "cut stream", stream=True)
        status(dropped_op, "unknown")
        admit(dropped_op, request_id("unsafe next request"), False)
        code, _ = chat(port, key, dropped_op, dropped_id, "cut stream", stream=True)
        assert code >= 400, "An unknown stream was retried"
        expect_calls("positive", "complete stream", "cut stream")

        retry_op, retry_id = uuid4().hex, request_id("retryable gateway error")
        admit(retry_op, retry_id)
        code, _ = chat(port, key, retry_op, retry_id, "retryable gateway error")
        assert code >= 400, "Unexpected success after the retryable response"
        status(retry_op, "unknown")
        expect_calls("positive", "complete stream", "cut stream", "retryable gateway error")

        expiring = issue(duration="8s")
        expires_op, expires_id = uuid4().hex, request_id("expiring key")
        admit(expires_op, expires_id)
        code, _ = chat(port, expiring, expires_op, expires_id, "expiring key")
        assert code == 200, f"Unexpired fixture key returned HTTP {code}"
        status(expires_op, "settled")
        authorized(expires_op, True)
        authorized(expires_op, False)
        expired_probe = uuid4().hex
        expired_id = request_id("expired request")
        admit(expired_probe, expired_id)
        code, _ = chat(port, expiring, expired_probe, expired_id, "expired request")
        assert code == 401, f"Expired virtual key returned HTTP {code}"
        completed_calls = ("positive", "complete stream", "cut stream", "retryable gateway error", "expiring key")
        expect_calls(*completed_calls)

        # Seed synthetic spend only in this temporary PostgreSQL database.
        key_hash = sha256(key.encode()).hexdigest()
        code, _ = request(port, "/key/update", master, {"key": key_hash, "spend": 0.21})
        assert code == 200, f"Fixture spend update returned HTTP {code}"
        authorized(ready_op, False)
        spent_op, spent_id = uuid4().hex, request_id("budget denial")
        admit(spent_op, spent_id)
        code, body = chat(port, key, spent_op, spent_id, "budget denial")
        assert code in (402, 422, 429) and b"budget" in body.lower(), (
            f"Exhausted virtual key returned HTTP {code}"
        )
        expect_calls(*completed_calls)

        code, _ = request(port, "/user/new", master, {
            "user_id": "owned-unsupported-inherited-user", "auto_create_key": False, "max_budget": 1.0,
        })
        assert code == 200, f"Disposable inherited grant setup returned HTTP {code}"
        inherited = issue(user_id="owned-unsupported-inherited-user")
        inherited_op, inherited_id = uuid4().hex, request_id("inherited grant")
        admit(inherited_op, inherited_id)
        code, _ = chat(port, inherited, inherited_op, inherited_id, "inherited grant")
        assert code == 409, f"An unsupported inherited grant returned HTTP {code}"
        authorized(inherited_op, False)
        expect_calls(*completed_calls)

        if binary:
            native_operation = native_cli(binary, root, port, endpoint, issue(max_budget=2.0))
            status(native_operation, "settled")
            authorized(native_operation, True)
            expect_calls(*completed_calls, "native OpenCode request")
            print("OWNED_PROVIDER_NATIVE installed OpenCode admission and gateway authorization verified", flush=True)

    print("OWNED_PROVIDER_NATIVE real local key authorization, expiry and spend denial; "
          "settled response, dropped stream and duplicate admission verified", flush=True)


def main(binary=None):
    with tempfile.TemporaryDirectory(prefix="oc-owned-", dir="/tmp") as tmp, local_chat() as upstream:
        root = Path(tmp).resolve()
        with database(root) as db_url:
            stage(root, upstream, db_url, binary)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path)
    args = parser.parse_args()
    main(args.binary.resolve(strict=True) if args.binary else None)
