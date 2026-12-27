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
        response = getattr(self.server, "responses", {}).get(
            self.headers.get("Authorization"))
        status, body = response if response is not None else (self.server.status, self.server.body)
        self.send_response(status)
        self.send_header("Location", "/unexpected")
        self.end_headers()
        self.wfile.write(body)


class CheckInstallTest(unittest.TestCase):
    def test_routing_aliases_and_restricted_roster(self):
        with tempfile.TemporaryDirectory() as folder, HTTPServer(("127.0.0.1", 0), Roster) as server:
            server.calls = []
            server.status = 200
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                _, base = generate([dict(id="local", account="local", operator="test",
                                         connected=True, endpoint="http://127.0.0.1:10000/v1")],
                                   [dict(alias="chat", profile="local", model="openai/local")])
                client = json.loads(json.dumps(base))
                client["providers"]["local-gateway"]["settings"]["baseURL"] = (
                    f"http://127.0.0.1:{server.server_port}/v1"
                )
                models = client["providers"]["local-gateway"]["models"]
                for alias in ("lead-alias", "adviser-alias"):
                    models[alias] = json.loads(json.dumps(models["auto"]))
                client["agents"] = {
                    "orchestrator": {"model": "local-gateway/lead-alias"},
                    "general": {"model": "local-gateway/auto"},
                    "explore": {"model": "local-gateway/auto"},
                }
                routing_plugin = {
                    "package": "./plugins/local-routing",
                    "options": {
                        "routingSignals": True,
                        "leadModel": "local-gateway/lead-alias",
                        "adviserModel": "local-gateway/adviser-alias",
                    },
                }
                client["plugins"] = [routing_plugin]
                profile = Path(folder) / "client.json"
                good_roster = (b'{"data":[{"id":"auto"},{"id":"work"},'
                               b'{"id":"lead-alias"},{"id":"adviser-alias"},'
                               b'{"id":"private-client-value"}]}')
                server.body = good_roster

                def run(expected):
                    contents = json.dumps(client)
                    profile.write_text(contents)
                    result = subprocess.run(
                        [sys.executable, "-B", Path(__file__).with_name("check_install.py"),
                         "--client", profile, "--port", str(server.server_port)],
                        env={"HOME": folder, "OPENCODE_GATEWAY_KEY": "private-token"},
                        capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    output = result.stdout + result.stderr
                    for secret in ("private-token", "private-client-value",
                                   "lead-alias", "adviser-alias"):
                        self.assertNotIn(secret, output)
                    self.assertEqual(profile.read_text(), contents)
                    if expected:
                        self.assertEqual(result.stdout, "")
                        self.assertNotIn("Traceback", output)
                    return output

                def reject_before_request(fragment):
                    before = len(server.calls)
                    self.assertIn(fragment, run(1))
                    self.assertEqual(len(server.calls), before)

                self.assertIn("local-gateway/auto", run(0))
                server.body = (b'{"data":[{"id":"auto"},{"id":"work"},'
                               b'{"id":"lead-alias"},{"id":"*"}]}')
                self.assertIn("roster", run(1))
                server.body = (b'{"data":[{"id":"auto"},{"id":"work"},'
                               b'{"id":"*"},{"id":"adviser-alias"}]}')
                self.assertIn("roster", run(1))
                server.body = good_roster
                del routing_plugin["options"]["adviserModel"]
                self.assertIn("local-gateway/auto", run(0))
                routing_plugin["options"]["adviserModel"] = "local-gateway/adviser-alias"
                del routing_plugin["options"]["leadModel"]
                reject_before_request("lead")
                routing_plugin["options"]["leadModel"] = "local-gateway/lead-alias"
                del models["adviser-alias"]
                reject_before_request("selected gateway model")
                models["adviser-alias"] = json.loads(json.dumps(models["auto"]))
                client["plugins"] = [
                    {"package": "./plugins/unrelated", "options": {}},
                    {"package": "./plugins/other", "options": {
                        "leadModel": "private-client-value",
                        "adviserModel": "private-client-value"}},
                    routing_plugin,
                ]
                self.assertIn("local-gateway/auto", run(0))
                del client["agents"]["orchestrator"]
                client["plugins"] = [{
                    "package": "./plugins/local-routing",
                    "options": {"routingSignals": True},
                }]
                self.assertIn("local-gateway/auto", run(0))
                client["agents"]["orchestrator"] = {"model": "local-gateway/lead-alias"}
                client["plugins"] = [{
                    "package": "./plugins/local-routing",
                    "options": {"leadModel": "local-gateway/adviser-alias"},
                }]
                reject_before_request("lead")
                client["plugins"] = [{
                    "package": "./plugins/local-routing",
                    "options": {
                        "leadModel": "local-gateway/lead-alias",
                        "adviserModel": "local-gateway/lead-alias",
                    },
                }]
                reject_before_request("adviser")
                client["plugins"] = [{
                    "package": "./plugins/local-routing",
                    "options": {"leadModel": "local-gateway/*"},
                }]
                reject_before_request("lead")
                self.assertEqual(server.calls,
                                 [("GET", "/v1/models", "Bearer private-token")] * 6)
            finally:
                server.shutdown()

    def test_orchestrator_provider_roster_and_permissions(self):
        with tempfile.TemporaryDirectory() as folder, HTTPServer(("127.0.0.1", 0), Roster) as server:
            server.calls = []
            server.status = 200
            server.responses = {}
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                _, base = generate([dict(id="local", account="local", operator="test",
                                         connected=True, endpoint="http://127.0.0.1:10000/v1")],
                                   [dict(alias="chat", profile="local", model="openai/local")])
                endpoint = f"http://127.0.0.1:{server.server_port}/v1"
                client = json.loads(json.dumps(base))
                gateway_provider = client["providers"]["local-gateway"]
                gateway_provider["settings"]["baseURL"] = endpoint
                worker_models = gateway_provider["models"]
                orchestrator_models = {}
                for alias in ("lead-alias", "adviser-alias"):
                    orchestrator_models[alias] = json.loads(json.dumps(worker_models["auto"]))
                orchestrator_provider = {
                    "name": "Local Orchestrator",
                    "env": ["OPENCODE_ORCHESTRATOR_KEY"],
                    "package": "@opencode/ai/providers/openai-compatible",
                    "settings": {
                        "baseURL": endpoint,
                        "apiKey": "{env:OPENCODE_ORCHESTRATOR_KEY}",
                    },
                    "models": orchestrator_models,
                }
                client["providers"]["local-orchestrator"] = orchestrator_provider
                policies = [
                    {"action": "provider.use", "resource": "*", "effect": "deny"},
                    {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
                    {"action": "provider.use", "resource": "local-orchestrator", "effect": "allow"},
                ]
                client["policies"] = policies
                client["agents"] = {
                    "orchestrator": {"model": "local-orchestrator/lead-alias"},
                    "general": {"model": "local-gateway/auto"},
                    "explore": {"model": "local-gateway/auto"},
                }
                routing_plugin = {
                    "package": "./plugins/local-routing",
                    "options": {
                        "routingSignals": True,
                        "leadModel": "local-orchestrator/lead-alias",
                        "adviserModel": "local-orchestrator/adviser-alias",
                    },
                }
                client["plugins"] = [routing_plugin]
                gateway_token = "worker-token"
                lead_token = "lead-token"
                worker_roster = b'{"data":[{"id":"auto"},{"id":"work"}]}'
                lead_roster = b'{"data":[{"id":"lead-alias"},{"id":"adviser-alias"}]}'
                server.body = worker_roster
                server.responses = {
                    "Bearer " + gateway_token: (200, worker_roster),
                    "Bearer " + lead_token: (200, lead_roster),
                }
                profile = Path(folder) / "client.json"

                def run(expected, *, env_overrides=None):
                    contents = json.dumps(client)
                    profile.write_text(contents)
                    env = {
                        "HOME": folder,
                        "OPENCODE_GATEWAY_KEY": gateway_token,
                        "OPENCODE_ORCHESTRATOR_KEY": lead_token,
                    }
                    for name, value in (env_overrides or {}).items():
                        if value is None:
                            env.pop(name, None)
                        else:
                            env[name] = value
                    result = subprocess.run(
                        [sys.executable, "-B", Path(__file__).with_name("check_install.py"),
                         "--client", profile, "--port", str(server.server_port)],
                        env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    output = result.stdout + result.stderr
                    for secret in (gateway_token, lead_token, "private-client-value",
                                   "lead-alias", "adviser-alias"):
                        self.assertNotIn(secret, output)
                    self.assertEqual(profile.read_text(), contents)
                    if expected:
                        self.assertEqual(result.stdout, "")
                        self.assertNotIn("Traceback", result.stderr)
                    return output

                def reject_before_request(fragment, **kwargs):
                    before = len(server.calls)
                    self.assertIn(fragment, run(1, **kwargs))
                    self.assertEqual(len(server.calls), before)

                self.assertIn("local-gateway/auto", run(0))
                self.assertEqual(server.calls, [
                    ("GET", "/v1/models", "Bearer " + gateway_token),
                    ("GET", "/v1/models", "Bearer " + lead_token),
                ])
                reject_before_request(
                    "Set OPENCODE_ORCHESTRATOR_KEY",
                    env_overrides={"OPENCODE_ORCHESTRATOR_KEY": None})
                reject_before_request(
                    "Set OPENCODE_ORCHESTRATOR_KEY",
                    env_overrides={"OPENCODE_ORCHESTRATOR_KEY": "lead-token extra"})
                client["policies"] = [
                    entry for entry in policies if entry.get("resource") != "local-orchestrator"]
                reject_before_request("provider.use")
                client["policies"] = policies + [
                    {"action": "provider.use", "resource": "local-orchestrator", "effect": "deny"}]
                reject_before_request("provider.use")
                client["policies"] = policies
                settings = orchestrator_provider["settings"]
                orchestrator_provider["settings"] = {
                    "baseURL": endpoint, "apiKey": "{env:OPENCODE_GATEWAY_KEY}"}
                reject_before_request("orchestrator")
                orchestrator_provider["settings"] = {
                    "baseURL": "https://invalid.example/private-client-value",
                    "apiKey": "{env:OPENCODE_ORCHESTRATOR_KEY}"}
                reject_before_request("loopback endpoint")
                orchestrator_provider["settings"] = settings
                orchestrator_provider["package"] = "@opencode/ai/providers/other"
                reject_before_request("orchestrator gateway adapter")
                orchestrator_provider["package"] = "@opencode/ai/providers/openai-compatible"
                client["agents"]["orchestrator"] = {"model": "local-gateway/auto"}
                reject_before_request("orchestrator")
                client["agents"]["orchestrator"] = {"model": "local-orchestrator/lead-alias"}
                client["agents"]["general"] = {"model": "local-orchestrator/lead-alias"}
                reject_before_request("worker models use local-gateway/auto")
                client["agents"]["general"] = {"model": "local-gateway/auto"}
                client["agents"]["explore"] = {"model": "local-gateway/work"}
                reject_before_request("worker models use local-gateway/auto")
                client["agents"]["explore"] = {"model": "local-gateway/auto"}
                del client["agents"]["general"]
                reject_before_request("worker models use local-gateway/auto")
                client["agents"]["general"] = {"model": "local-gateway/auto"}
                del client["agents"]["explore"]["model"]
                reject_before_request("worker models use local-gateway/auto")
                client["agents"]["explore"] = {"model": "local-gateway/auto"}
                routing_plugin["options"]["leadModel"] = "local-gateway/auto"
                reject_before_request("lead")
                routing_plugin["options"]["leadModel"] = "local-orchestrator/lead-alias"
                routing_plugin["options"]["adviserModel"] = "local-gateway/work"
                reject_before_request("lead")
                routing_plugin["options"]["adviserModel"] = "local-orchestrator/lead-alias"
                reject_before_request("lead")
                routing_plugin["options"]["adviserModel"] = "local-orchestrator/adviser-alias"
                del orchestrator_provider["models"]["adviser-alias"]
                reject_before_request("local-orchestrator model aliases")
                orchestrator_provider["models"]["adviser-alias"] = json.loads(
                    json.dumps(worker_models["auto"]))
                orchestrator_provider["models"]["extra-alias"] = json.loads(
                    json.dumps(worker_models["auto"]))
                reject_before_request("local-orchestrator model aliases")
                del orchestrator_provider["models"]["extra-alias"]
                server.responses["Bearer " + lead_token] = (
                    200, b'{"data":[{"id":"lead-alias"},{"id":"adviser-alias"},{"id":"auto"}]}')
                self.assertIn("Orchestrator roster", run(1))
                server.responses["Bearer " + lead_token] = (
                    200, b'{"data":[{"id":"lead-alias"}]}')
                self.assertIn("Orchestrator roster", run(1))
                server.responses["Bearer " + lead_token] = (401, b'{}')
                output = run(1)
                self.assertIn("HTTP 401", output)
                self.assertIn("roster", output)
                server.responses["Bearer " + lead_token] = (200, lead_roster)
                server.responses["Bearer wrong-token"] = (401, b'{}')
                self.assertIn("HTTP 401", run(1, env_overrides={
                    "OPENCODE_ORCHESTRATOR_KEY": "wrong-token"}))
                server.responses["Bearer " + gateway_token] = (
                    200, b'{"data":[{"id":"work"}]}')
                self.assertIn("auto and work", run(1))
                server.responses["Bearer " + gateway_token] = (200, worker_roster)
                self.assertIn("local-gateway/auto", run(0))
            finally:
                server.shutdown()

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
