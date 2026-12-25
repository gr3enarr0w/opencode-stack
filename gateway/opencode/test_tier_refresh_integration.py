"""Run with OPENCODE_TEST_BINARY set to native OpenCode and local LiteLLM installed."""
import json
import os
from http.server import ThreadingHTTPServer
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from fixture_proxy import serve_proxy
from hosted_probe import verified
from test_recovery_integration import Accounts, cli_turn
from refresh_routing import generate
from refresh_tiers import decode, refresh, replay
from test_refresh_routing import CAPTURED, fixture
from test_replay_tiers import RENEWAL, route


def regression(root, upstream):
    evidence, profiles = fixture()
    evidence["roster"].append(route("paid", "model-c-3", "paid", 0.25))
    evidence["aa"]["scores"]["model-c-3"] = 90
    evidence["paid_budget"] = {"remaining_usd": 0.25, "valid_until": RENEWAL,
                               "source": "fixture budget"}
    evidence["roster"][1]["price"]["usd_per_task"] = 0.10
    # Exercise distinct winners for the two labels emitted by the fixture classifier.
    for score in range(53, 91):
        evidence["aa"]["scores"]["model-b-2"] = score
        tiers = replay(decode(json.dumps(evidence)), CAPTURED)["tiers"]
        if tiers["SIMPLE"] == ["unlimited"] and tiers["COMPLEX"] == ["included"]:
            break
    else:
        raise AssertionError("fixture policy did not split SIMPLE and COMPLEX")
    base = f"http://127.0.0.1:{upstream.server_port}"
    profiles["profiles"][0]["endpoint"] = base + "/v1"
    profiles["profiles"][1]["endpoint"] = base
    models = {row["id"]: row["model"] for row in evidence["roster"]}
    upstream.keys = dict.fromkeys(models.values(), "local-no-auth")
    upstream.healthy = True
    source, assignments = root / "snapshot.json", root / "assignments.json"
    source.write_text(json.dumps(evidence))

    report = replay(decode(json.dumps(evidence)), CAPTURED)
    assert report["pool"] == "nonpaid" and report["paid_held_in_reserve"] == ["paid"], report
    for stage in ("dynamic", "after-outage"):
        result = refresh(source, assignments, CAPTURED)
        assert result["status"] == "updated", result
        assert result["pool"] == "nonpaid" and "paid" not in result["excluded"], result
        tiers = result["tiers"]
        config, client = generate(profiles, source, assignments, at=CAPTURED, environ={})
        assert "paid" not in {row["model_name"] for row in config["model_list"]}
        assert "paid" not in client["providers"]["local-gateway"]["models"]
        assert not any(row["litellm_params"].get("model") == "openai/model-c-3"
                       for row in config["model_list"])
        config["general_settings"].pop("database_url")
        config["router_settings"].update(num_retries=0, disable_cooldowns=True)
        assert config["router_settings"]["fallbacks"] == []
        dynamic = stage == "dynamic"
        if dynamic:
            assert tiers["SIMPLE"] == ["unlimited"] and tiers["COMPLEX"] == ["included"], tiers
        else:
            assert all(targets == ["included"] for targets in tiers.values()), tiers
            assert {row["model_name"] for row in config["model_list"]} == {"included", "auto", "work"}
            assert set(client["providers"]["local-gateway"]["models"]) == {"included", "auto", "work"}
        for row in config["model_list"]:
            params = row["litellm_params"]
            if dynamic and row["model_name"] in {"auto", "work"}:
                assert params["model"] == "auto_router/complexity_router"
            elif row["model_name"] == "decider":
                assert dynamic and params["api_base"] == base
            else:
                assert params["api_base"] == base + "/v1"
                if not dynamic:
                    assert params["model"] == "openai/model-b-2"

        stage_root = root / stage
        (stage_root / "home").mkdir(parents=True)
        path = stage_root / "litellm.json"
        path.write_text(json.dumps(config))
        with serve_proxy(stage_root, path, secrets.token_hex(16)) as gateway:
            for alias in ("auto", "work"):
                for tier in (("SIMPLE", "COMPLEX") if dynamic else ("SIMPLE",)):
                    prefix = "beta-" if tier == "COMPLEX" else "profile_"
                    upstream.marker = prefix + secrets.token_hex(8)
                    upstream.posts = upstream.classifications = 0
                    upstream.attempts = []
                    cli, gate = cli_turn(stage_root, client, *gateway, alias, upstream.marker, suffix="-" + tier)
                    assert cli.returncode == 0 and verified(cli.stdout, upstream.marker), (cli.stdout, cli.stderr)
                    assert gate.posts == 1 and gate.completed
                    assert upstream.classifications == int(dynamic)
                    assert upstream.posts == 1 and upstream.attempts == [models[tiers[tier][0]]], upstream.attempts

        if dynamic:
            evidence["roster"][0]["status"] = "outage"
            upstream.transient = {"model-a-1"}
            source.write_text(json.dumps(evidence))
            with unittest.TestCase().assertRaisesRegex(ValueError, "current accepted"):
                generate(profiles, source, assignments, at=CAPTURED, environ={})


def main():
    binary = Path(os.environ.get("OPENCODE_TEST_BINARY", "")).expanduser().resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise SystemExit("Set OPENCODE_TEST_BINARY to an executable native OpenCode binary")
    os.environ["OPENCODE_TEST_BINARY"] = str(binary)
    with TemporaryDirectory(prefix="tier-refresh-") as folder, ThreadingHTTPServer(("127.0.0.1", 0), Accounts) as upstream:
        Thread(target=upstream.serve_forever, daemon=True).start()
        try:
            regression(Path(folder), upstream)
        finally:
            upstream.shutdown()
    print("Verified native auto and work through LiteLLM before and after a non-paid refresh outage; "
          "budgeted paid reserve excluded from routing.")


if __name__ == "__main__":
    main()
