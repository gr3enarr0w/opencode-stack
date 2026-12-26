"""Verify scoped single- and multi-meter admission through the LiteLLM proxy."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from test_mcp_integration import HOST, Fixture, database, generate, proxy, request
from account_allowance import AllowanceLedger
from allowance_admission import profile_config


class AllowanceFixture(Fixture):
    def chat(self, data):
        if not getattr(self.server, "quota_denied", False):
            return super().chat(data)
        self.server.steps.append("provider 429")
        payload = b'{"error":{"message":"fixture quota denied","type":"insufficient_quota"}}'
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def run(root, server, url):
    server.steps = []
    config, client = generate([dict(id="test", operator="test", account="shared", connected=True,
                                    endpoint=f"http://{HOST}:{server.server_port}/v1")],
                              [dict(profile="test", alias="chat", model="openai/fixture")], allow_paid=False)
    policies = {alias: dict(alias=alias, account="shared", terms="included", units=1,
                             max_bytes=100000, max_tokens=65536, max_age_seconds=240, evidence="fixture")
                for alias in ("auto", "work", "chat")}
    ledger = AllowanceLedger(root/"ledger")
    ledger.configure("shared", "included", limit_units=1, source="fixture",
                     observed_at=time.time(), remaining_kind="observed")
    path = root/"policy.json"
    gateway = Path(__file__).resolve().parents[1]
    env = dict(PYTHONPATH=str(gateway), OPENCODE_ALLOWANCE_POLICY=str(path))

    # Contradictory terms for fixed copies of one generated route must block staging.
    generated = root/"generated-litellm.json"
    generated.write_text(json.dumps(config))
    guarded = root/"allowance-litellm.json"
    conflicting = {**policies, "work": dict(policies["work"], terms="unlimited")}
    path.write_text(json.dumps(dict(ledger=str(root/"ledger"), deployments=conflicting)))
    result = subprocess.run([sys.executable, "-B", gateway/"allowance_profile.py", generated, guarded],
                            cwd=root, env=dict(env, HOME=str(root), LITELLM_LOCAL_MODEL_COST_MAP="True"),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0, "Staged a generated profile with conflicting terms for one account"
    assert "ValueError:" in result.stderr and "terms" in result.stderr, result.stderr
    assert not guarded.exists() and not server.steps
    assert ledger.status("shared")["used"] == 0

    path.write_text(json.dumps(dict(ledger=str(root/"ledger"), deployments=policies)))
    with proxy(root, profile_config(config, policies), url, extra_env=env) as (port, master):
        status, body = request(port, "/key/generate", master, {"models": list(policies)})
        assert status == 200
        key = json.loads(body)["key"]
        payload = dict(model="auto", messages=[dict(role="user", content="hello")], max_tokens=10, stream=True)
        def attempt(alias):
            return request(port, "/v1/chat/completions", key, dict(payload, model=alias))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = sorted(pool.map(attempt, ["auto", "work"]))
        assert results[0][0] == 200 and b"Done" in results[0][1]
        assert results[1][0] == 422 and b"Account allowance admission denied" in results[1][1]
        assert len(server.steps) == 1 and ledger.status("shared")["used"] == 1
        home = root/"home"
        cfg = home/".config/opencode/opencode.json"
        cfg.parent.mkdir(parents=True)
        client["providers"]["local-gateway"]["settings"]["baseURL"] = f"http://{HOST}:{port}/v1"
        client["enabled_providers"] = ["local-gateway"]
        cfg.write_text(json.dumps(client))
        result = subprocess.run([os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--title",
                                 "Allowance", "hello"], cwd=home, capture_output=True, timeout=60,
                                env=dict(HOME=str(home), PATH=os.environ["PATH"], OPENCODE_GATEWAY_KEY=key,
                                         OPENCODE_DISABLE_MODELS_FETCH="1", OPENCODE_DISABLE_FREE_MODELS="1"))
        assert result.returncode and b"Account allowance admission denied" in result.stderr
        assert len(server.steps) == 1 and b"Done" not in result.stdout

        # The fixture confirms the charge and reports a new allowance window.
        with sqlite3.connect(root/"ledger") as db:
            [(reservation,)] = db.execute("SELECT id FROM reservations WHERE state='held'")
        ledger.settle(reservation, 1)
        ledger.configure("shared", "included", limit_units=1, source="fixture",
                         observed_at=time.time(), remaining_kind="observed")
        code, reply = attempt("auto")
        assert code == 200 and b"Done" in reply and len(server.steps) == 2
        print("Shared allowance race, OpenCode denial and proxy recovery passed")


def run_overlapping(root, server, url):
    server.steps = []
    config, _ = generate([dict(id="test", operator="test", account="primary", connected=True,
                               endpoint=f"http://{HOST}:{server.server_port}/v1")],
                         [dict(profile="test", alias="chat", model="openai/fixture")], allow_paid=False)
    policies = {alias: dict(alias=alias, account="primary", terms="included", units=2,
                            max_bytes=100000, max_tokens=65536, max_age_seconds=240, evidence="fixture",
                            additional_meters=[dict(account="shared", terms="included", units=3,
                                                    max_age_seconds=240)])
                for alias in ("auto", "work", "chat")}
    ledger_path = root / "ledger.sqlite3"
    ledger = AllowanceLedger(ledger_path)
    start = time.time() - 1200
    end = start + 3600
    for account, limit in (("primary", 20), ("shared", 10)):
        ledger.configure(account, "included", limit_units=limit, reset_at=end,
                         source="fixture", observed_at=start, remaining_kind="observed")

    def snapshot(account, limit, used, *, cutoff=None, covered=None):
        observed = time.time()
        assert ledger.reconcile(account, period_start=start, reset_at=end,
                                cutoff=observed if cutoff is None else cutoff, observed_at=observed,
                                source="fixture", limit_units=limit, used=used, held=0,
                                remaining_kind="observed", covered=covered)

    path = root / "policy.json"
    path.write_text(json.dumps(dict(ledger=str(ledger_path), deployments=policies)))
    env = dict(PYTHONPATH=str(Path(__file__).resolve().parents[1]), OPENCODE_ALLOWANCE_POLICY=str(path))
    config["router_settings"].update(num_retries=0, disable_cooldowns=True)
    with proxy(root, profile_config(config, policies), url, extra_env=env) as (port, master):
        status, body = request(port, "/key/generate", master, {"models": list(policies)})
        assert status == 200
        key = json.loads(body)["key"]

        def attempt(alias):
            return request(port, "/v1/chat/completions", key, dict(
                model=alias, messages=[dict(role="user", content="hello")], max_tokens=10, stream=True))

        def denied(alias):
            code, reply = attempt(alias)
            assert code == 422 and b"Account allowance admission denied" in reply

        def check(calls, primary, shared):
            assert len(server.steps) == calls
            assert ledger.status("primary")["used"] == primary
            assert ledger.status("shared")["used"] == shared
            with sqlite3.connect(ledger_path) as db:
                rows = db.execute("SELECT attempt, account, amount FROM reservations ORDER BY account").fetchall()
            assert len(rows) == 2 * calls
            attempts = {attempt_id for attempt_id, _, _ in rows}
            assert len(attempts) == calls and None not in attempts
            for attempt_id in attempts:
                assert [(account, units) for ident, account, units in rows if ident == attempt_id] == [
                    ("primary", 2), ("shared", 3)]
            return attempts

        snapshot("primary", 20, 0)
        snapshot("shared", 10, 0, cutoff=start + 1)
        denied("auto")  # Fresh receipt does not make the provider cutoff fresh.
        check(0, 0, 0)
        snapshot("shared", 10, 5)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = sorted(pool.map(attempt, ["auto", "work"]))
        assert results[0][0] == 200 and b"Done" in results[0][1]
        assert results[1][0] == 422 and b"Account allowance admission denied" in results[1][1]
        (first,) = check(1, 2, 8)

        # Provider usage includes our confirmed charge plus spend outside the gateway.
        snapshot("shared", 10, 9, covered={first: 3})
        denied("work")
        check(1, 2, 9)
        # The fixture confirms an external refund and publishes a newer total.
        snapshot("shared", 10, 3)
        code, reply = attempt("work")
        assert code == 200 and b"Done" in reply
        check(2, 4, 6)

        # The provider rejects an admitted attempt. Neither its hold nor the
        # older provider cutoffs can authorize a retry or a different alias.
        before_denial = time.time()
        server.quota_denied = True
        code, reply = attempt("auto")
        assert code == 429 and b"fixture quota denied" in reply
        server.quota_denied = False
        check(3, 6, 9)
        with sqlite3.connect(ledger_path) as db:
            affected = db.execute("SELECT account FROM invalidations WHERE cutoff > ? ORDER BY account",
                                  (before_denial,)).fetchall()
        assert affected == [("primary",), ("shared",)]
        snapshot("primary", 20, 0, cutoff=before_denial)
        snapshot("shared", 10, 0, cutoff=before_denial)
        denied("work")
        check(3, 6, 6)
        snapshot("primary", 20, 0)
        denied("work")
        check(3, 6, 6)
        snapshot("shared", 10, 0)
        code, reply = attempt("work")
        assert code == 200 and b"Done" in reply
        check(4, 8, 9)
    print("Overlapping-meter race, external spend, quota denial, delayed evidence and proxy recovery passed")


if __name__ == "__main__":
    for scenario in (run, run_overlapping):
        with tempfile.TemporaryDirectory(prefix="cap-") as tmp, ThreadingHTTPServer((HOST, 0), AllowanceFixture) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with database(Path(tmp)) as url:
                    scenario(Path(tmp), server, url)
            finally:
                server.shutdown()
