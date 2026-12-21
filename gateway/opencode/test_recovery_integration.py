"""Native Auto probe with two disposable provider credentials and a reversible 401."""
import json
import os
from http.server import HTTPServer, ThreadingHTTPServer
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
from time import time_ns
from types import SimpleNamespace
from urllib.parse import urlsplit

from fixture_proxy import proxy
from hosted_probe import OneShotGateway, deployment_verified, invoke
from recovery_evidence import Outcome, TrustedEvidence, recovery_confirmed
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


def check(provider, endpoint, key, healthy):
    provider.healthy = healthy
    provider.attempts = []
    login_at = time_ns()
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
    assert provider.attempts == (["fixture-light"] if healthy else ["fixture-light", "fixture-deep"])
    identities = {"fixture-A": "account-A", "fixture-B": "account-B"}
    deployment = gate.deployment_id
    assert deployment_verified(gate, "fixture-A") is healthy
    assert deployment == ("fixture-A" if healthy else "fixture-B")
    evidence = TrustedEvidence(identities[deployment], deployment, gate.marker, time_ns(), Outcome.SUCCESS)
    assert recovery_confirmed(evidence, account_id="account-A", deployment_id="fixture-A",
                              attempt_id=provider.marker, login_at=login_at, now=time_ns(),
                              max_age=120_000_000_000) is healthy


if __name__ == "__main__":
    with TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), Accounts) as server:
        server.directory = Path(folder)
        server.keys = {name: secrets.token_hex(16) for name in ("fixture-light", "fixture-deep")}
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1"
            with proxy(server.directory, url, server.keys["fixture-light"],
                       recovery_key=server.keys["fixture-deep"]) as (endpoint, key):
                check(server, endpoint, key, False)
                check(server, endpoint, key, True)
        finally:
            server.shutdown()
    print("Native Auto fallback did not confirm recovery. The restored primary did.")
