"""Exercise guarded paid fallback with real OpenCode and LiteLLM, using synthetic charges only."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

GATEWAY = Path(__file__).resolve().parents[1]
UPSTREAMS = {
    "included": ("fixture-included-key", "Included fixture reply"),
    "metered": ("fixture-metered-key", "Metered fixture reply"),
    "other": ("fixture-other-key", "Other metered fixture reply"),
}
DENIED = b"Account allowance admission denied"
DISCOVERY_GETS = {("GET", f"/{name}/v1/models") for name in UPSTREAMS}


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def parse_request(self):
        if not super().parse_request():
            return False
        # Match the raw target: BaseHTTPRequestHandler normalizes leading slashes.
        call = (self.command, self.requestline.split()[1])
        # Classify discovery by request, not by when a startup probe arrives.
        with self.server.calls_lock:
            if call in DISCOVERY_GETS:
                self.server.discovery_calls.append(call)
            else:
                self.server.calls.append(call)
        return True

    def reject(self):
        self.send_error(403)

    do_CONNECT = do_GET = reject

    def do_POST(self):
        for name, (key, text) in UPSTREAMS.items():
            if self.path == f"/{name}/v1/chat/completions":
                break
        else:
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("Authorization") != f"Bearer {key}":
            return self.send_error(401)
        if data.get("model") != f"fixture-{name}" or data.get("stream") is not True:
            return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, finish in (({"role": "assistant", "content": text}, None), ({}, "stop")):
            chunk = dict(id=f"chatcmpl-{name}", object="chat.completion.chunk", created=1,
                         model=data["model"], choices=[dict(index=0, delta=delta, finish_reason=finish)])
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


def run(root, server, url, offline):
    from account_allowance import AllowanceLedger
    from test_mcp_integration import HOST, proxy, request

    upstream = f"http://{HOST}:{server.server_port}"
    profiles, credentials = [], {}
    for name, (key, _) in UPSTREAMS.items():
        var = f"TEST_{name.upper()}_KEY"
        profiles.append(dict(id=name, operator="fixture", account=name, connected=True,
                             paid=name != "included", endpoint=f"{upstream}/{name}/v1", api_key_env=var))
        credentials[var] = key
    profile = root / "profile.json"
    profile.write_text(json.dumps(dict(profiles=profiles, routes=[
        dict(profile="included", alias="chat", model="openai/fixture-included", fallbacks=["paid"]),
        dict(profile="included", alias="second-chat", model="openai/fixture-included", fallbacks=["other-paid"]),
        dict(profile="metered", alias="paid", model="openai/fixture-metered"),
        dict(profile="other", alias="other-paid", model="openai/fixture-other"),
    ])))
    included_aliases = ["chat", "auto", "work", "second-chat"]
    bounds = dict(max_bytes=100000, max_tokens=65536, max_age_seconds=240)
    policies = {
        alias: dict(alias=alias, account="included", terms="included", units=1,
                    evidence="synthetic included allowance", **bounds)
        for alias in included_aliases
    }
    for alias, account in (("paid", "metered"), ("other-paid", "other")):
        policies[alias] = dict(alias=alias, account=account, terms="metered", units=3,
                               included=included_aliases, evidence="synthetic whole-request pricing ceiling", **bounds)
    ledger_path = root / "ledger.sqlite3"
    ledger = AllowanceLedger(ledger_path)

    def observe(account, *, expired=False):
        now = time.time()
        included = account == "included"
        ledger.configure(account, "included" if included else "metered", limit_units=1 if included else 4,
                         source="fixture", observed_at=now, remaining_kind="observed",
                         reset_at=now - 1 if expired else now + 3600)

    for name in UPSTREAMS:
        observe(name)
    policy = root / "policy.json"
    policy.write_text(json.dumps(dict(ledger=str(ledger_path), deployments=policies)))
    guarded_env = dict(credentials, LITELLM_LOCAL_MODEL_COST_MAP="True", OPENCODE_PAID_FALLBACK="1",
                       OPENCODE_STACK_PROFILE=str(profile), OPENCODE_ALLOWANCE_POLICY=str(policy))
    env = dict(guarded_env, PATH=os.environ["PATH"], HOME=str(root))
    stage = root / "stage"
    stage.mkdir()
    subprocess.run([sys.executable, "-B", GATEWAY / "paid_fallback.py", profile, stage],
                   cwd=root, env=env, check=True, timeout=30)
    config = json.loads((stage / "litellm.json").read_text())
    client = json.loads((stage / "opencode.json").read_text())
    endpoints = {row["model_name"]: (row["model_info"]["id"], row["litellm_params"]["api_base"])
                 for row in config["model_list"]}
    assert len(config["model_list"]) == len(policies)
    assert endpoints == {alias: (alias, f"{upstream}/{p['account']}/v1") for alias, p in policies.items()}
    assert {alias: targets for entry in config["router_settings"]["fallbacks"]
            for alias, targets in entry.items()} == {
                "chat": ["paid"], "auto": ["paid"], "work": ["paid"], "second-chat": ["other-paid"],
            }
    assert client["model"] == "local-gateway/auto"
    agent = client["agents"]["paid-text-only"]
    assert agent["mode"] == "primary"
    assert agent["permissions"] == [{"action": "*", "resource": "*", "effect": "deny"}]
    provider = client["providers"]["local-gateway"]
    assert set(provider["models"]) == set(included_aliases)

    def check(expected_calls, included_used, metered_used, *expected_reservations):
        with server.calls_lock:
            calls = server.calls.copy()
        assert calls == [("POST", f"/{name}/v1/chat/completions") for name in expected_calls], (
            f"Unexpected upstream traffic: expected {len(expected_calls)} calls, saw {len(calls)}")
        for name, terms, limit, used in (("included", "included", 1, included_used),
                                         ("metered", "metered", 4, metered_used),
                                         ("other", "metered", 4, 0)):
            status = ledger.status(name)
            assert (status["terms"], status["limit_units"], status["used"], status["remaining_kind"]) == (
                terms, limit, used, "observed"), status
        with sqlite3.connect(ledger_path) as db:
            rows = db.execute("SELECT account, amount, state FROM reservations ORDER BY account").fetchall()
        assert rows == list(expected_reservations), rows

    def confirm_charge(account, units):
        # Only reconcile after the matching fixture response and hold have been verified.
        with sqlite3.connect(ledger_path) as db:
            [(reservation,)] = db.execute("SELECT id FROM reservations WHERE account=? AND state='held'",
                                          (account,)).fetchall()
        ledger.settle(reservation, units)

    # Drive routing by allowance evidence, not by a preceding denial's cooldown.
    config["router_settings"]["disable_cooldowns"] = True
    callbacks = config["litellm_settings"]["callbacks"]
    assert callbacks[0] == "paid_fallback.fallback_only"
    assert callbacks.count("allowance_admission.admission") == 1
    proxy_env = dict(guarded_env, PYTHONPATH=str(GATEWAY))
    with proxy(root, config, url, extra_env=proxy_env) as (port, master):
        def issue(models):
            status, body = request(port, "/key/generate", master,
                                   {"models": models, "allowed_routes": ["/v1/chat/completions"]})
            assert status == 200, f"Scoped key creation returned HTTP {status}"
            return json.loads(body)["key"]

        key = issue(list(policies))
        no_paid = issue(included_aliases)
        provider["settings"]["baseURL"] = f"http://{HOST}:{port}/v1"
        client["enabled_providers"] = ["local-gateway"]

        def session(label, credential, expected=None):
            home = root / label
            cfg = home / ".config/opencode/opencode.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps(client))
            result = subprocess.run([os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--agent",
                                     "paid-text-only", "--title", "Paid fallback", "Reply with plain text"],
                                    cwd=home, capture_output=True, timeout=60,
                                    env=dict(offline, HOME=str(home), PATH=os.environ["PATH"],
                                             OPENCODE_GATEWAY_KEY=credential,
                                             OPENCODE_DISABLE_MODELS_FETCH="1",
                                             OPENCODE_DISABLE_FREE_MODELS="1",
                                             OPENCODE_DISABLE_AUTOUPDATE="1"))
            replies = [text.encode() for _, text in UPSTREAMS.values() if text.encode() in result.stdout]
            diagnostic = (f"{label}: exit={result.returncode}, allowance_denied={DENIED in result.stderr}, "
                          f"fixture_replies={len(replies)}")
            if expected is None:
                assert result.returncode and DENIED in result.stderr and not replies, diagnostic
            else:
                assert result.returncode == 0 and replies == [UPSTREAMS[expected][1].encode()], diagnostic

        def reject_tools():
            status, body = request(port, "/v1/chat/completions", key, {
                "model": "auto",
                "messages": [{"role": "user", "content": "Reply with plain text"}],
                "max_tokens": 32,
                "tools": [{"type": "function", "function": {
                    "name": "fixture_tool", "description": "Synthetic tool that must not be called",
                    "parameters": {"type": "object", "properties": {}},
                }}],
            })
            assert 400 <= status < 500 and DENIED in body, f"Tool request returned HTTP {status}"

        check([], 0, 0)
        reject_tools()
        check([], 0, 0)
        session("included-available", key, "included")
        check(["included"], 1, 0, ("included", 1, "held"))
        confirm_charge("included", 1)
        exhausted = ("included", 1, "settled")
        check(["included"], 1, 0, exhausted)

        session("paid-out-of-scope", no_paid)
        check(["included"], 1, 0, exhausted)
        reject_tools()
        check(["included"], 1, 0, exhausted)
        # Both paid accounts were fresh at startup. Only the selected paid
        # account and its nonpaid peers should matter when its window renews.
        observe("metered", expired=True)
        observe("other", expired=True)
        session("selected-cash-window-expired", key)
        check(["included"], 1, 0, exhausted)
        observe("metered")
        session("selected-cash-renewed", key, "metered")
        check(["included", "metered"], 1, 3, exhausted, ("metered", 3, "held"))
        confirm_charge("metered", 3)
        check(["included", "metered"], 1, 3, exhausted, ("metered", 3, "settled"))

        # One synthetic cash unit remains, less than the three-unit request ceiling.
        session("insufficient-cash", key)
        check(["included", "metered"], 1, 3, exhausted, ("metered", 3, "settled"))
    print("Native OpenCode paid-text-only used included and metered allowance; "
          "unscoped fallback, insufficient cash, and tool-bearing requests were denied without charge")


if __name__ == "__main__":
    from test_mcp_integration import HOST, database

    with tempfile.TemporaryDirectory(prefix="paid-fallback-") as tmp, ThreadingHTTPServer((HOST, 0), Fixture) as server:
        server.calls = []
        server.discovery_calls = []
        server.calls_lock = threading.Lock()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        # Intercept only OpenCode traffic; Prisma needs npm access during fixture setup.
        reject = f"http://{HOST}:{server.server_port}"
        offline = dict(HTTP_PROXY=reject, HTTPS_PROXY=reject, ALL_PROXY=reject, NO_PROXY=HOST,
                       http_proxy=reject, https_proxy=reject, all_proxy=reject, no_proxy=HOST)
        try:
            with database(Path(tmp)) as url:
                run(Path(tmp), server, url, offline)
        finally:
            server.shutdown()
