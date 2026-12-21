"""Check native provider removal and recovery with isolated OpenCode and LiteLLM."""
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
import subprocess
from types import SimpleNamespace
from urllib.parse import urlsplit

from fixture_proxy import proxy, serve_proxy
from hosted_probe import OneShotGateway, deployment_verified, invoke, verified
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from account_recovery import Accounts as State
from recover_account import probe
from test_cli_ux import Provider


class Accounts(Provider):
    def do_POST(self):
        if self.path == "/v1/systemone":
            self.server.classifications = getattr(self.server, "classifications", 0) + 1
            return super().do_POST()
        self.server.posts = getattr(self.server, "posts", 0) + 1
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
            if getattr(self.server, "unavailable", False):
                return self.send_error(503)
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


def profile_turn(root, client, endpoint, key, alias, servers, connected, *, dynamic, complex_turn=False):
    marker = ("beta-" if complex_turn else "profile_") + secrets.token_hex(8)
    attempts = []
    for server in servers:
        server.marker, server.attempts = marker, attempts
        server.posts = server.classifications = 0
    with HTTPServer(("127.0.0.1", 0), OneShotGateway) as gate:
        gate.token = secrets.token_urlsafe(24)
        gate.key, gate.url, gate.model, gate.marker = key, urlsplit(endpoint), alias, marker
        gate.posts, gate.completed = 0, False
        client["providers"]["local-gateway"]["settings"]["baseURL"] = f"http://127.0.0.1:{gate.server_port}/v1"
        home = root / (alias + ("-complex" if complex_turn else ""))
        home.mkdir()
        path = home / "opencode.json"
        path.write_text(json.dumps(client))
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "OPENCODE_CONFIG": str(path),
               "OPENCODE_DISABLE_FREE_MODELS": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
               "OPENCODE_GATEWAY_KEY": gate.token}
        command = [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
                   "--title", "Profile loss"]
        if alias == "work":
            command.extend(["--model", "local-gateway/work"])
        Thread(target=gate.serve_forever, daemon=True).start()
        try:
            result = subprocess.run(command + [marker], cwd=home, env=env, capture_output=True,
                                    text=True, timeout=30)
        finally:
            gate.shutdown()
        success = connected or complex_turn
        assert gate.posts == 1 and gate.completed == success, (alias, result.stdout[-500:], attempts)
        assert [s.classifications for s in servers] == [int(dynamic), 0]
        if complex_turn:
            expected = ["fixture-deep" if connected else "fixture-retained"]
        else:
            expected = ["fixture-light", "fixture-deep"] if connected else ["fixture-light"]
        assert attempts == expected, attempts
        assert [s.posts for s in servers] == [len(expected) - int(connected), int(connected)], attempts
        if success:
            assert result.returncode == 0 and verified(result.stdout, marker), result.stdout[-500:]
        else:
            assert any(json.loads(line)["type"] == "error" for line in result.stdout.splitlines()), result.stdout


def disconnected_profiles(*, dynamic=False):
    """Exercise two generated profiles via the default client and explicit legacy alias."""
    with TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), Accounts) as primary, \
            ThreadingHTTPServer(("127.0.0.1", 0), Accounts) as backup:
        servers = (primary, backup)
        primary.healthy = False
        primary.unavailable = True
        keys = {name: secrets.token_hex(16) for name in ("FIXTURE_UPSTREAM_KEY", "FIXTURE_BACKUP_KEY")}
        profiles = []
        for server, name, variable in zip(servers, ("light", "deep"), keys):
            server.keys = {"fixture-" + name: keys[variable]}
            profiles.append({"id": name, "operator": "fixture", "account": name, "connected": True,
                             "endpoint": f"http://127.0.0.1:{server.server_port}/v1", "api_key_env": variable})
            Thread(target=server.serve_forever, daemon=True).start()
        if dynamic:
            primary.keys["fixture-retained"] = keys["FIXTURE_UPSTREAM_KEY"]
            profiles.append({"id": "local", "operator": "local", "account": "classifier", "connected": True,
                             "endpoint": profiles[0]["endpoint"].removesuffix("/v1")})
        try:
            for connected in (True, False):
                root = Path(folder) / str(connected)
                profiles[1]["connected"] = connected
                routes = [{"alias": "work", "profile": "light", "model": "openai/fixture-light",
                           "fallbacks": ["backup"] if connected else []},
                          {"alias": "backup", "profile": "deep", "model": "openai/fixture-deep", "enabled": connected}]
                profile = {"profiles": profiles, "routes": routes}
                if dynamic:
                    routes[0]["alias"] = "light"
                    routes.extend([
                        {"alias": "retained", "profile": "light", "model": "openai/fixture-retained"},
                        {"alias": "classifier", "profile": "local", "model": "strands_decider/strands-decider:2b-nvfp4"},
                    ])
                    profile["routing"] = {
                        "classifier": "classifier", "default": "light",
                        "tiers": {"SIMPLE": ["light"], "MEDIUM": ["light"],
                                  "COMPLEX": ["backup"], "REASONING": ["retained"]},
                    }
                source = Path(folder) / "profiles.json"
                if not connected:
                    del keys["FIXTURE_BACKUP_KEY"]
                env = {"PATH": os.environ["PATH"], **keys}
                generate = [sys.executable, "-B", Path(__file__).resolve().parents[1] / "provider_profiles.py",
                            "--no-paid", source]
                if dynamic and not connected:
                    source.write_text(json.dumps(profile))
                    rejected_root = Path(folder) / "stale-tier"
                    result = subprocess.run(generate + [rejected_root], env=env, capture_output=True, text=True)
                    assert result.returncode != 0, result.stdout
                    assert "routing tier references missing routes" in result.stderr, result.stderr
                    for name in ("litellm.json", "opencode.json"):
                        assert not (rejected_root / name).exists(), f"Rejected profile wrote {name}"
                    profile["routing"]["tiers"]["COMPLEX"] = ["retained"]
                source.write_text(json.dumps(profile))
                subprocess.run(generate + [root], env=env, check=True)
                client = json.loads((root / "opencode.json").read_text())
                assert client["model"] == "local-gateway/auto"
                assert ("backup" in client["providers"]["local-gateway"]["models"]) == connected
                path = root / "litellm.json"
                config = json.loads(path.read_text())
                assert ("backup" in {r["model_name"] for r in config["model_list"]}) == connected
                for route in config["model_list"]:
                    params = route["litellm_params"]
                    if dynamic and route["model_name"] in {"auto", "work"}:
                        assert params["model"] == "auto_router/complexity_router"
                        assert params["complexity_router_config"]["tiers"] == profile["routing"]["tiers"]
                    else:
                        assert params["api_base"] in {p["endpoint"] for p in profiles if p["connected"]}
                config["general_settings"].pop("database_url")
                config["router_settings"].update(num_retries=0, disable_cooldowns=True)
                path.write_text(json.dumps(config))
                (root / "home").mkdir()
                with serve_proxy(root, path, keys["FIXTURE_UPSTREAM_KEY"], keys.get("FIXTURE_BACKUP_KEY")) as gateway:
                    for alias in ("auto", "work"):
                        profile_turn(root, client, *gateway, alias, servers, connected, dynamic=dynamic)
                        if dynamic:
                            profile_turn(root, client, *gateway, alias, servers, connected,
                                         dynamic=True, complex_turn=True)
        finally:
            for server in servers:
                server.shutdown()
    if dynamic:
        print("Generation rejected a stale tier; after restart, Auto and work used the retained complex target.")
    else:
        print("Fixed Auto and legacy work fell back, then failed closed after disconnection.")


if __name__ == "__main__":
    disconnected_profiles()
    disconnected_profiles(dynamic=True)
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
                target = state.aliases["light"]
                pending = "recovery_" + secrets.token_hex(16)
                assert state.begin(target, pending)
                posts = server.posts
                assert not probe(state, "light", key, os.environ["OPENCODE_TEST_BINARY"], endpoint)
                assert server.posts == posts and server.attempts == [], server.attempts
                assert state.query("SELECT marker FROM unavailable WHERE account=?",
                                   (state.accounts[target],)) == (pending,)
                assert not state.finish(target, pending, None)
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
