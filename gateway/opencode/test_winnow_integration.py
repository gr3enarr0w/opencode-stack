"""Exercise distinct classifier and completion endpoints in native OpenCode."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from fixture_proxy import proxy
from test_cli_ux import KEY, Provider, run_client


class CompletionOnly(Provider):
    def do_POST(self):
        if self.path == "/v1/systemone":
            self.server.misdirected += 1
            return self.send_error(404)
        return super().do_POST()


class WinnowFixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/v1/systemone" or data.get("model") != "Winnow-12B":
            return self.send_error(404)
        state = json.dumps(data["state"])
        if "probe_" in state:
            self.server.fallbacks += 1
            (self.server.directory / "classifier-outage").touch()
            return self.send_error(503)
        tier = "COMPLEX" if "beta-" in state else "SIMPLE"
        self.server.tiers.add(tier)
        probabilities = {label: float(label == tier)
                         for label in ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")}
        payload = {"model": "Winnow-12B", "answers": {"tier": {
            "type": "choice", "choice": tier, "confidence": 1.0,
            "probabilities": probabilities}}}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())


def main():
    binary = Path(os.environ["OPENCODE_TEST_BINARY"])
    with (TemporaryDirectory(prefix="winnow-cli-") as folder,
          ThreadingHTTPServer(("127.0.0.1", 0), CompletionOnly) as completion,
          ThreadingHTTPServer(("127.0.0.1", 0), WinnowFixture) as classifier):
        root = Path(folder)
        (root / "requests").touch()
        completion.directory, completion.calls, completion.misdirected = root, [], 0
        classifier.directory, classifier.tiers, classifier.fallbacks = root, set(), 0
        for server in (completion, classifier):
            Thread(target=server.serve_forever, daemon=True).start()
        try:
            with proxy(
                root, f"http://127.0.0.1:{completion.server_port}/v1", KEY,
                classifier_endpoint=f"http://127.0.0.1:{classifier.server_port}",
                classifier_model="strands_decider/Winnow-12B",
            ) as (endpoint, token):
                (root / "identity").write_bytes(hashlib.sha256((endpoint + token).encode()).digest())
                gateway = {"OPENCODE_FIXTURE_GATEWAY": endpoint, "OPENCODE_FIXTURE_KEY": token,
                           "OPENCODE_FIXTURE_DIR": str(root)}
                run_client(binary, "run", False, gateway)
                run_client(binary, "probe", False, gateway)
                assert classifier.tiers == {"SIMPLE", "COMPLEX"}, classifier.tiers
                assert classifier.fallbacks >= 1 and completion.misdirected == 0
        finally:
            classifier.shutdown()
            completion.shutdown()


if __name__ == "__main__":
    main()
