"""Verify scoped proxy admission and shared holds across fixed profile aliases."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from test_mcp_integration import HOST, Fixture, database, generate, proxy, request
from account_allowance import AllowanceLedger
from allowance_admission import profile_config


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
    path.write_text(json.dumps(dict(ledger=str(root/"ledger"), deployments=policies)))
    env = dict(PYTHONPATH=str(Path(__file__).resolve().parents[1]), OPENCODE_ALLOWANCE_POLICY=str(path))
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


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="cap-") as tmp, ThreadingHTTPServer((HOST, 0), Fixture) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with database(Path(tmp)) as url:
                run(Path(tmp), server, url)
        finally:
            server.shutdown()
