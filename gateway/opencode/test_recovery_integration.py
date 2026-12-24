"""Check native provider removal and recovery with isolated OpenCode and LiteLLM."""
import json
import os
import re
from http.client import IncompleteRead
from http.server import HTTPServer, ThreadingHTTPServer
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import sleep
import sys
import subprocess
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from fixture_proxy import proxy, serve_proxy
from hosted_probe import OneShotGateway, deployment_verified, invoke, verified
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from account_recovery import Accounts as State, DIRECT_CREDENTIAL, NO_ROUTE
from provider_profiles import generate
from recover_account import probe
from test_cli_ux import Provider


class Accounts(Provider):
    counts_lock = Lock()

    def do_POST(self):
        with self.counts_lock:
            if self.path == "/v1/systemone":
                self.server.classifications = getattr(self.server, "classifications", 0) + 1
            else:
                self.server.posts = getattr(self.server, "posts", 0) + 1
        if self.path == "/v1/systemone":
            return super().do_POST()
        if self.path != "/v1/chat/completions":
            if self.path.endswith("/messages"):
                length = int(self.headers.get("Content-Length", 0))
                if length:
                    self.rfile.read(length)
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"type":"error","error":{"type":"authentication_error",'
                                 b'"message":"synthetic missing direct credential"}}')
                return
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
        if hasattr(self.server, "messages"):
            self.server.messages.append((model, data["messages"]))
        if model in getattr(self.server, "bad_request", ()):
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"code":"invalid_request_error","message":"synthetic invalid input"}}')
            return
        if model in getattr(self.server, "transient", ()):
            return self.send_error(503)
        if (model == "fixture-light" and not self.server.healthy) or model in getattr(self.server, "auth_failed", ()):
            if getattr(self.server, "unavailable", False):
                return self.send_error(503)
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"code":"invalid_api_key","message":"synthetic authentication failure"}}')
            return
        def frame(delta, reason):
            chunk = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1,
                     "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
            return ("data: " + json.dumps(chunk) + "\n\n").encode()

        # Identical assistant output cannot distinguish fallback from recovery.
        first = frame({"role": "assistant", "content": marker}, None)
        truncate = model == getattr(self.server, "truncate", None)
        if truncate:
            self.protocol_version = "HTTP/1.1"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        if truncate:
            self.send_header("Connection", "close")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(f"{len(first):x}\r\n".encode() + first + b"\r\n")
            self.wfile.flush()
            # Close mid-stream only after the proxy's downstream reader has seen the text.
            if self.server.output_seen.wait(10):
                self.server.truncated.set()
            self.close_connection = True  # no terminal HTTP chunk, finish reason or [DONE]
            return
        self.end_headers()
        self.wfile.write(first)
        self.wfile.write(frame({}, "stop"))
        self.wfile.write(b"data: [DONE]\n\n")


def check(provider, endpoint, key, healthy, state, expected, *, direct=False):
    provider.healthy = healthy
    provider.attempts = []
    posts = getattr(provider, "posts", 0)

    provider.marker = "recovery_" + secrets.token_hex(6)
    model = expected[-1].removeprefix("fixture-") if direct else "auto"
    if direct:
        assert len(expected) == 1
    with HTTPServer(("127.0.0.1", 0), OneShotGateway) as gate:
        gate.token = secrets.token_urlsafe(24)
        gate.key, gate.url, gate.model, gate.marker = key, urlsplit(endpoint), model, provider.marker
        gate.posts, gate.completed = 0, False
        Thread(target=gate.serve_forever, daemon=True).start()
        try:
            status = invoke(SimpleNamespace(binary=os.environ["OPENCODE_TEST_BINARY"], model=model), gate)
        finally:
            gate.shutdown()
    print("Attempts", provider.attempts, "deployment", getattr(gate, "deployment_id", None))
    assert status == 0 and gate.posts == 1 and gate.completed
    assert gate.model == model
    assert provider.attempts == expected
    assert provider.posts - posts == len(expected), provider.attempts
    assert deployment_verified(gate, state.aliases[expected[-1].removeprefix("fixture-")])


class RecoveryCliGateway(OneShotGateway):
    """Expose the synthetic LiteLLM error to the CLI without rewriting it."""

    def forward_error(self, response):
        url = self.server.url
        if url.scheme != "http" or url.hostname != "127.0.0.1":
            return super().forward_error(response)
        body = response.read()
        self.send_response(response.status)
        if content_type := response.getheader("Content-Type"):
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def cli_turn(root, client, endpoint, key, alias, marker, *, suffix="", recovery=False):
    # Only exhaustion needs the raw recovery explanation; a raw 503 makes the CLI retry.
    handler = RecoveryCliGateway if recovery else OneShotGateway
    with HTTPServer(("127.0.0.1", 0), handler) as gate:
        gate.token = secrets.token_urlsafe(24)
        gate.key, gate.url, gate.model, gate.marker = key, urlsplit(endpoint), alias, marker
        gate.posts, gate.completed = 0, False
        client["providers"]["local-gateway"]["settings"]["baseURL"] = f"http://127.0.0.1:{gate.server_port}/v1"
        home = root / (alias + suffix)
        home.mkdir()
        path = home / "opencode.json"
        path.write_text(json.dumps(client))
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "OPENCODE_CONFIG": str(path),
               "OPENCODE_DISABLE_FREE_MODELS": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
               "OPENCODE_GATEWAY_KEY": gate.token}
        command = [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
                   "--title", "Profile loss"]
        if alias != "auto":
            command.extend(["--model", "local-gateway/" + alias])
        Thread(target=gate.serve_forever, daemon=True).start()
        try:
            result = subprocess.run(command + [marker], cwd=home, env=env, capture_output=True,
                                    text=True, timeout=30)
        finally:
            gate.shutdown()
    return result, gate


def cli_error(result):
    errors = [event for line in result.stdout.splitlines() if (event := json.loads(line))["type"] == "error"]
    assert errors, result.stdout
    return errors


def profile_turn(root, client, endpoint, key, alias, servers, connected, *, dynamic, complex_turn=False):
    marker = ("beta-" if complex_turn else "profile_") + secrets.token_hex(8)
    attempts = []
    for server in servers:
        server.marker, server.attempts = marker, attempts
        server.posts = server.classifications = 0
    result, gate = cli_turn(root, client, endpoint, key, alias, marker, suffix="-complex" if complex_turn else "")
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
        cli_error(result)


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


def expect_posts(server, *models):
    assert (server.posts, server.attempts) == (len(models), list(models)), (server.posts, server.attempts)


def reset_turn(server):
    server.marker = "profile_" + secrets.token_hex(8)
    server.posts, server.attempts, server.messages = 0, [], []
    return server.marker


def completion(endpoint, key, alias, messages):
    # OneShotGateway is used for native CLI turns; submit precise histories and
    # observe incremental SSE directly at the same LiteLLM boundary.
    request = Request(endpoint + "/chat/completions", headers={"Authorization": "Bearer " + key,
                      "Content-Type": "application/json"},
                      data=json.dumps({"model": alias, "messages": messages, "stream": True}).encode())
    return build_opener(ProxyHandler({})).open(request, timeout=15)


def check_output_not_replayed(server, endpoint, key):
    marker = reset_turn(server)
    messages = [{"role": "user", "content": marker}]
    server.truncate = "fixture-retained"
    server.output_seen, server.truncated = Event(), Event()
    try:
        with completion(endpoint, key, "retained", messages) as response:
            for line in response:
                if not line.startswith(b"data: ") or line[6:].strip() == b"[DONE]":
                    continue
                frame = json.loads(line[6:])
                for choice in frame.get("choices", []):
                    if marker in (choice.get("delta", {}).get("content") or ""):
                        server.output_seen.set()
    except IncompleteRead:
        # The proxy may propagate the upstream disconnect as an incomplete body.
        assert server.truncated.is_set()
    finally:
        server.truncate = None
    expect_posts(server, "fixture-retained")
    assert server.output_seen.is_set() and server.truncated.is_set(), "No downstream text before truncation"


def check_tool_history_not_replayed(server, endpoint, key):
    marker = reset_turn(server)
    messages = [
        {"role": "user", "content": marker},
        {"role": "assistant", "tool_calls": [{"id": "call_fixture", "type": "function",
                                              "function": {"name": "fixture", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_fixture", "content": "synthetic tool result"},
    ]
    server.auth_failed = {"fixture-retained"}
    try:
        with completion(endpoint, key, "retained", messages) as response:
            body = response.read().decode()
    except HTTPError as error:
        error.close()
        status, body = error.code, ""
    else:
        status = response.status
    expect_posts(server, "fixture-retained")
    assert 400 <= status < 600 or any(
        "error" in json.loads(line[6:]) for line in body.splitlines()
        if line.startswith("data: ") and line[6:].strip() != "[DONE]"
    ), (status, body)
    _, observed = server.messages[0]
    assert [message["role"] for message in observed] == ["user", "assistant", "tool"], observed
    assert observed[1]["tool_calls"][0]["id"] == observed[2]["tool_call_id"] == "call_fixture", observed
    assert observed[2]["content"] == "synthetic tool result", observed


def exhausted_recovery():
    """Exercise a generated recovery profile with two alternatives and an unrelated route."""
    with TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), Accounts) as server:
        root = Path(folder)
        (root / "home").mkdir()
        upstream = f"http://127.0.0.1:{server.server_port}/v1"
        primary, backup = secrets.token_hex(16), secrets.token_hex(16)
        keys = {"FIXTURE_UPSTREAM_KEY": primary, "FIXTURE_BACKUP_KEY": backup}
        server.keys = {"fixture-light": primary, "fixture-sibling": primary, "fixture-deep": backup,
                       "fixture-retained": backup, "fixture-last": "local-no-auth"}
        server.healthy = False
        server.transient = {"fixture-deep", "fixture-last"}
        profiles = [dict(id=name, operator="fixture", account=name, connected=True, endpoint=upstream)
                    for name in ("primary", "backup", "local")]
        profiles[0]["api_key_env"] = "FIXTURE_UPSTREAM_KEY"
        profiles[1]["api_key_env"] = "FIXTURE_BACKUP_KEY"
        profiles.append(dict(profiles[0], id="shared"))
        profiles.append(dict(id="claude", operator="anthropic", account="claude", connected=True,
                             endpoint=upstream, paid=False))
        routes = [dict(alias=name, profile=account, model="openai/fixture-" + name,
                       capabilities={"tools": True})
                  for name, account in (("light", "primary"), ("sibling", "shared"), ("deep", "backup"),
                                        ("last", "local"), ("retained", "backup"))]
        routes[0]["fallbacks"] = ["deep", "last"]
        routes[-1]["fallbacks"] = ["last"]
        routes.append(dict(alias="claude", profile="claude", model="anthropic/fixture-claude",
                           capabilities={"tools": True}, fallbacks=["deep"]))
        config, client = generate(profiles, routes, environ=keys, allow_paid=False, recovery=True)
        config["general_settings"].pop("database_url")
        # Observe account quarantine without a native cooldown masking a provider attempt.
        config["router_settings"]["disable_cooldowns"] = True
        path = root / "profile-litellm.json"
        path.write_text(json.dumps(config))
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with serve_proxy(root, path, primary, backup) as gateway:
                state = State(root)
                owner = {alias: state.accounts[deployment] for alias, deployment in state.aliases.items()}
                assert owner["auto"] == owner["light"] == owner["sibling"]
                assert owner["deep"] == owner["retained"] != owner["auto"]
                assert "claude" not in state.aliases
                route = state.routes["claude"]
                assert (route["provider"], route["mapped"], route["missing_credential"]) == (
                    "anthropic", False, True)
                status = {row["alias"]: row for row in state.status()}
                assert status["claude"]["status"] == "missing_direct_credential"
                guidance = status["claude"]["guidance"]
                for phrase in ("claude auth status", "claude auth login", "claude separately",
                               "Claude Code", "fallback", "recover_account.py --status"):
                    assert phrase in guidance, guidance
                assert "API credential" not in guidance
                assert "paid" not in guidance.lower()

                def turn(alias, *expected, success=False, explain=False, suffix="", expected_error=None):
                    marker = reset_turn(server)
                    result, gate = cli_turn(root, client, *gateway, alias, marker, suffix=suffix, recovery=True)
                    expect_posts(server, *expected)
                    assert gate.posts == 1 and gate.completed == success, (alias, result.stdout[-500:])
                    errors = []
                    if success:
                        assert result.returncode == 0 and verified(result.stdout, marker), result.stdout[-500:]
                    else:
                        errors = cli_error(result)
                        assert not verified(result.stdout, marker), result.stdout[-1000:]
                        if expected_error:
                            assert any(expected_error in json.dumps(event) for event in errors), result.stdout[-1000:]
                            for private in (*server.keys.values(), upstream, 'synthetic missing direct credential'):
                                assert private not in result.stdout, 'Recovery explanation exposed route details'
                    if explain:
                        assert any(NO_ROUTE in json.dumps(event) for event in errors), result.stdout[-1000:]
                        for private in (*server.keys.values(), *state.accounts.values(), upstream,
                                        'synthetic authentication failure'):
                            assert private not in result.stdout, 'Recovery explanation exposed route details'
                    else:
                        assert NO_ROUTE not in result.stdout, result.stdout[-1000:]

                marker = reset_turn(server)
                invalid_key = 'sk-' + secrets.token_hex(24)
                try:
                    with completion(gateway[0], invalid_key, 'sibling', [{'role': 'user', 'content': marker}]):
                        raise AssertionError('Gateway accepted an invalid client key')
                except HTTPError as error:
                    with error:
                        assert error.code in (401, 403) and NO_ROUTE not in error.read().decode()
                expect_posts(server)
                assert state.allowed(state.aliases['sibling'], [])

                server.bad_request = {'fixture-sibling'}
                turn('sibling', 'fixture-sibling', suffix='-bad-request')
                assert state.allowed(state.aliases['light'], [])
                server.bad_request.clear()

                turn("auto", "fixture-light", "fixture-deep", "fixture-last", explain=True)
                turn("auto", "fixture-deep", "fixture-last", explain=True, suffix="-quarantined")
                turn("sibling", explain=True)
                marker = reset_turn(server)
                try:
                    with completion(gateway[0], gateway[1], 'sibling', [{'role': 'user', 'content': marker}]):
                        raise AssertionError('Gateway accepted a quarantined sibling route')
                except HTTPError as error:
                    with error:
                        assert error.code == 424
                        assert json.load(error)['error']['message'] == NO_ROUTE
                expect_posts(server)
                assert not state.allowed(state.aliases["light"], [])
                assert state.allowed(state.aliases["deep"], [])
                server.transient.clear()
                turn("deep", "fixture-deep", success=True)
                turn("last", "fixture-last", success=True)
                # An untracked direct Anthropic route cannot borrow native Claude Code login.
                # Its permitted configured fallback stays usable; exhaustion explains the missing credential.
                turn("claude", "fixture-deep", success=True, suffix="-fallback")
                server.transient.add("fixture-deep")
                turn("claude", "fixture-deep", suffix="-missing-credential", expected_error=DIRECT_CREDENTIAL)
                server.transient.clear()
                status = {row["alias"]: row for row in state.status()}
                assert status["light"]["status"] == "credential_rejected_or_expired"
                assert status["deep"]["status"] == "not_blocked"
                assert status["claude"]["status"] == "missing_direct_credential"
                assert state.allowed(state.aliases["deep"], [])
                # Control: the replay-test route can fall back before it emits anything.
                server.transient.add("fixture-retained")
                turn("retained", "fixture-retained", "fixture-last", success=True)
                server.transient.clear()
                check_output_not_replayed(server, *gateway)
                check_tool_history_not_replayed(server, *gateway)

            # Rotate the synthetic credential used by both profiles on a gateway restart.
            # Rotation alone is not evidence that the provider login now works.
            rotated = secrets.token_hex(16)
            server.keys.update({"fixture-light": rotated, "fixture-sibling": rotated})
            server.healthy = True
            with serve_proxy(root, path, rotated, backup) as gateway:
                state = State(root)
                turn("auto", "fixture-last", success=True, suffix="-rotated-unchecked")
                assert not state.allowed(state.aliases["sibling"], [])
                server.marker, server.attempts, server.posts = "recovery_", [], 0
                assert probe(state, "auto", gateway[1], os.environ["OPENCODE_TEST_BINARY"], gateway[0])
                expect_posts(server, "fixture-light")
                turn("sibling", "fixture-sibling", success=True, suffix="-rotated-verified")
                assert not state.allowed(state.aliases["deep"], [])
        finally:
            server.shutdown()
    print("Checked exhaustion, replay boundaries, and recovery after rotation of a shared credential.")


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
                check(server, endpoint, key, True, state, ["fixture-light"], direct=True)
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
                assert server.posts - posts == 2, server.attempts
                check(server, endpoint, key, True, state, ["fixture-deep"])
                sleep(1.1)  # allow the native fixture cooldown to expire
                server.marker = "recovery_"
                server.attempts = []
                assert probe(state, "light", key, os.environ["OPENCODE_TEST_BINARY"], endpoint)
                assert server.attempts == ["fixture-light"]
                check(server, endpoint, key, True, state, ["fixture-light"])
                # Direct probes require the exact alias and reject a fallback target.
                state.fail(state.aliases["light"])
                server.healthy = False
                server.marker = "recovery_"
                server.attempts = []
                assert not probe(state, "light", key, os.environ["OPENCODE_TEST_BINARY"], endpoint,
                                 direct=True)
                assert server.attempts == ["fixture-light", "fixture-deep"], server.attempts
                assert not state.allowed(state.aliases["light"], [])
                assert state.allowed(state.aliases["deep"], [])
                sleep(1.1)  # allow the native fixture cooldown to expire
                server.healthy = True
                server.marker = "recovery_"
                server.attempts = []
                assert probe(state, "light", key, os.environ["OPENCODE_TEST_BINARY"], endpoint,
                             direct=True)
                assert server.attempts == ["fixture-light"], server.attempts
                assert state.allowed(state.aliases["light"], [])
                check(server, endpoint, key, True, state, ["fixture-light"])
        finally:
            server.shutdown()
    print("Native Auto fallback did not confirm recovery. The restored primary did.")
    exhausted_recovery()
