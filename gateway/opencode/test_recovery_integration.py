"""Native Auto probe with two disposable provider credentials and a reversible 401."""
import json
import os
import re
from http.server import HTTPServer, ThreadingHTTPServer
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

from fixture_proxy import proxy
from hosted_probe import OneShotGateway, deployment_verified, invoke
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from account_recovery import Accounts as State
from recover_account import probe
from test_cli_ux import Provider


class Accounts(Provider):
    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = data["model"]
        if model not in self.server.keys:
            return self.send_error(403)
        if self.headers.get("Authorization") != "Bearer " + self.server.keys[model]:
            return self.send_error(403)
        marker = self.server.marker
        if marker not in json.dumps(data["messages"]):
            return self.send_error(400)
        if marker in ("recovery_", "rehearsal_"):
            marker = re.search(marker + r"[0-9a-f]{32}", json.dumps(data["messages"]))[0]
        self.server.attempts.append(model)
        if model == "fixture-light" and not self.server.healthy:
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"code":"invalid_api_key","message":"synthetic authentication failure"}}')
            return
        # Identical assistant output cannot distinguish fallback from recovery.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, reason in [({"role": "assistant", "content": marker}, None), ({}, "stop")]:
            frame = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1,
                     "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
            self.wfile.write(("data: " + json.dumps(frame) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def check(provider, endpoint, key, healthy, state, expected):
    provider.healthy = healthy
    provider.attempts = []

    provider.marker = "recovery_" + secrets.token_hex(6)
    with HTTPServer(("127.0.0.1", 0), OneShotGateway) as gate:
        gate.token = secrets.token_urlsafe(24)
        gate.key, gate.url, gate.model, gate.marker = key, urlsplit(endpoint), "auto", provider.marker
        gate.posts, gate.completed = 0, False
        Thread(target=gate.serve_forever, daemon=True).start()
        try:
            status = invoke(SimpleNamespace(binary=os.environ["OPENCODE_TEST_BINARY"], model="auto"), gate)
        finally:
            gate.shutdown()
    print("Attempts", provider.attempts, "deployment", getattr(gate, "deployment_id", None))
    assert status == 0 and gate.posts == 1 and gate.completed
    assert provider.attempts == expected
    assert deployment_verified(gate, state.aliases[expected[-1].removeprefix("fixture-")])


if __name__ == "__main__":
    with TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), Accounts) as server:
        server.directory = Path(folder)
        server.keys = {name: secrets.token_hex(16) for name in ("fixture-light", "fixture-deep")}
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1"
            with proxy(server.directory, url, server.keys["fixture-light"],
                       recovery_key=server.keys["fixture-deep"]) as (endpoint, key):
                state = State(server.directory)
                check(server, endpoint, key, True, state, ["fixture-light"])
                server.marker = "rehearsal_"
                assert probe(state, "light", key, os.environ["OPENCODE_TEST_BINARY"], endpoint, rehearse=True)
                assert state.allowed(state.aliases["light"], [])
                check(server, endpoint, key, False, state, ["fixture-light", "fixture-deep"])
                sleep(1.1)  # allow the native fixture cooldown to expire
                server.marker = "recovery_"
                server.attempts = []
                assert not probe(state, "light", key, os.environ["OPENCODE_TEST_BINARY"], endpoint)
                assert server.attempts == ["fixture-light", "fixture-deep"], server.attempts
                check(server, endpoint, key, True, state, ["fixture-deep"])
                sleep(1.1)  # allow the native fixture cooldown to expire
                server.marker = "recovery_"
                server.attempts = []
                assert probe(state, "light", key, os.environ["OPENCODE_TEST_BINARY"], endpoint)
                assert server.attempts == ["fixture-light"]
                check(server, endpoint, key, True, state, ["fixture-light"])
        finally:
            server.shutdown()
    print("Native Auto fallback did not confirm recovery. The restored primary did.")
