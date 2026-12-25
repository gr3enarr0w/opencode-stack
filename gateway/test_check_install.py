from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

from provider_profiles import generate


class Roster(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def parse_request(self):
        if not super().parse_request():
            return False
        self.server.calls.append((self.command, self.path, self.headers.get("Authorization")))
        return True

    def do_GET(self):
        self.send_response(self.server.status)
        self.send_header("Location", "/unexpected")
        self.end_headers()
        self.wfile.write(self.server.body)


class CheckInstallTest(unittest.TestCase):
    def test_generated_client_drift_and_roster(self):
        with tempfile.TemporaryDirectory() as folder, HTTPServer(("127.0.0.1", 0), Roster) as server:
            server.calls = []
            server.status = 200
            server.body = b'{"data":[{"id":"auto"},{"id":"work"}]}'
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                _, client = generate([dict(id="local", account="local", operator="test",
                                           connected=True, endpoint="http://127.0.0.1:10000/v1")],
                                     [dict(alias="chat", profile="local", model="openai/local")])
                profile = Path(folder) / "client.json"
                settings = client["providers"]["local-gateway"]["settings"]
                endpoint = f"http://127.0.0.1:{server.server_port}/v1"

                def run(expected, *, key="private-token", raw=None):
                    contents = json.dumps(client) if raw is None else raw
                    profile.write_text(contents)
                    env = {"HOME": folder}
                    if key is not None:
                        env["OPENCODE_GATEWAY_KEY"] = key
                    result = subprocess.run([sys.executable, "-B", Path(__file__).with_name("check_install.py"),
                                             "--client", profile, "--port", str(server.server_port)],
                                            env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    for secret in ("private-token", "private-client-value"):
                        self.assertNotIn(secret, result.stdout + result.stderr)
                    self.assertEqual(profile.read_text(), contents)
                    if expected:
                        self.assertEqual(result.stdout, "")
                        self.assertNotIn("Traceback", result.stderr)
                    return result.stdout + result.stderr

                def reject_before_request(message, **kwargs):
                    self.assertIn(message, run(1, **kwargs))
                    self.assertEqual(server.calls, [])

                settings["baseURL"] = "https://invalid.example/private-client-value"
                reject_before_request("loopback endpoint")
                settings["baseURL"] = endpoint
                client["disabled_providers"] = ["local-gateway", "private-client-value"]
                reject_before_request("Check provider access")
                del client["disabled_providers"]
                client["enabled_providers"] = ["private-client-value"]
                reject_before_request("Check provider access")
                del client["enabled_providers"]
                client["providers"]["local-gateway"]["models"]["auto"]["variants"] = [
                    {"id": "turbo", "body": {}}]
                reject_before_request("Check provider access")
                del client["providers"]["local-gateway"]["models"]["auto"]["variants"]
                reject_before_request("Set OPENCODE_GATEWAY_KEY", key=None)
                reject_before_request("Set OPENCODE_GATEWAY_KEY", key="private-token extra")
                reject_before_request("Cannot read client", raw=(
                    '{"disabled_providers":["local-gateway","private-client-value"],'
                    '"disabled_providers":[],' + json.dumps(client)[1:]
                ))
                self.assertIn("local-gateway/auto", run(0))
                server.body = b'{"data":[{"id":"private-token"},{"id":"work"}]}'
                self.assertIn("roster", run(1))
                server.body = b'{"data":[{"id":"auto"},{"id":"work"},{"id":["private-token"]}]}'
                self.assertIn("Invalid gateway roster format", run(1))
                for status in (302, 401):
                    server.status = status
                    self.assertIn(f"HTTP {status}", run(1))
                self.assertEqual(server.calls, [("GET", "/v1/models", "Bearer private-token")] * 5)
            finally:
                server.shutdown()
