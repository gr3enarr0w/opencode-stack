"""Paid fallback generator and staging tests; no provider requests are made."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from account_allowance import AllowanceLedger
from paid_fallback import _fallback_guard, generate_guarded


PEERS = {"chat": "included-chat-id", "reserve": "included-reserve-id",
         "auto": "fixed-auto-id", "work": "fixed-work-id"}
PAID_ID = "metered-cash-id"


def fixture():
    env = dict(OPENCODE_PAID_FALLBACK="1", OPENCODE_STACK_PROFILE="/fixture/profile.json",
               OPENCODE_ALLOWANCE_POLICY="/fixture/allowances.json",
               FIXTURE_INCLUDED_KEY="synthetic-included-key", FIXTURE_METERED_KEY="synthetic-metered-key")
    profiles = [dict(id=name, operator="fixture", account=name, connected=True, paid=name == "metered",
                     endpoint=f"http://127.0.0.1:1/{name}/v1", api_key_env=f"FIXTURE_{name.upper()}_KEY")
                for name in ("included", "metered")]
    profile = dict(profiles=profiles, routes=[
        dict(profile="included", alias="chat", model="openai/fixture-chat", fallbacks=["reserve", "cash"]),
        dict(profile="included", alias="reserve", model="openai/fixture-reserve"),
        dict(profile="metered", alias="cash", model="openai/fixture-cash"),
    ])
    bounds = dict(max_bytes=4096, max_tokens=128, max_age_seconds=300)
    policies = {ident: dict(alias=alias, account="shared-included", terms="included", units=1,
                            evidence="synthetic included allowance", **bounds)
                for alias, ident in PEERS.items()}
    policies[PAID_ID] = dict(alias="cash", account="shared-cash", terms="metered", units=3,
                            evidence="synthetic whole-request price ceiling", included=list(PEERS.values()), **bounds)
    return profile, policies, env


class PaidFallbackGeneratorTests(unittest.TestCase):
    def setUp(self):
        self.profile, self.policies, self.env = fixture()
        environment = patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("OPENCODE_ALLOWANCE_POLICY", None)

    def generate(self):
        return generate_guarded(self.profile, self.policies, environ=self.env)

    def test_retains_guarded_terminal_fallback_without_advertising_it(self):
        gateway, client = self.generate()
        rows = {row["model_name"]: row for row in gateway["model_list"]}
        self.assertEqual({alias: row["model_info"]["id"] for alias, row in rows.items()},
                         {**PEERS, "cash": PAID_ID})
        fallbacks = {alias: targets for entry in gateway["router_settings"]["fallbacks"]
                     for alias, targets in entry.items()}
        self.assertEqual(fallbacks, {alias: ["reserve", "cash"] for alias in ("chat", "auto", "work")})
        self.assertEqual(client["model"], "local-gateway/auto")
        self.assertEqual(set(client["providers"]["local-gateway"]["models"]), set(PEERS))
        callbacks = gateway["litellm_settings"]["callbacks"]
        self.assertIn("allowance_admission.admission", callbacks)
        self.assertIn("paid_fallback.fallback_only", callbacks)
        self.assertEqual(gateway["router_settings"]["num_retries"], 0)
        self.assertTrue(all(row["litellm_params"]["max_retries"] == 0 for row in rows.values()))

    def test_adds_an_explicit_text_only_primary_agent_without_global_overrides(self):
        _, client = self.generate()
        agent = client["agents"]["paid-text-only"]
        self.assertEqual(agent["mode"], "primary")
        self.assertEqual(agent["model"], "local-gateway/auto")
        self.assertEqual(agent["permissions"], [{"action": "*", "resource": "*", "effect": "deny"}])
        for key in ("default_agent", "permission", "permissions", "tools"):
            self.assertNotIn(key, client)

    def test_binds_every_meter_and_rejects_inconsistent_copies(self):
        enterprise = dict(account='enterprise', terms='included', units=2,
                          max_age_seconds=60, evidence='verified synthetic quota ceiling')
        for policy in self.policies.values():
            policy['snapshot_managed'] = True
        self.policies[PAID_ID]['additional_meters'] = [enterprise]
        gateway, _ = self.generate()
        bindings = {row['model_info']['id']: row['model_info']['stack_allowance']
                    for row in gateway['model_list']}
        self.assertEqual(bindings[PAID_ID]['additional_meters'], [enterprise])
        self.assertTrue(bindings[PEERS['chat']]['snapshot_managed'])
        self.policies[PEERS['work']]['additional_meters'] = [enterprise]
        with self.assertRaisesRegex(ValueError, 'copies must share'):
            self.generate()

    def test_requires_exact_opt_in_and_both_paths(self):
        for key, value in (("OPENCODE_PAID_FALLBACK", None), ("OPENCODE_PAID_FALLBACK", "true"),
                           ("OPENCODE_STACK_PROFILE", ""), ("OPENCODE_ALLOWANCE_POLICY", None)):
            with self.subTest(key=key, value=value):
                profile, policies, env = fixture()
                if value is None:
                    del env[key]
                else:
                    env[key] = value
                with self.assertRaisesRegex(ValueError, "requires OPENCODE_PAID_FALLBACK=1"):
                    generate_guarded(profile, policies, environ=env)

    def test_requires_explicit_paid_status(self):
        del self.profile["profiles"][0]["paid"]
        with self.assertRaises(ValueError):
            self.generate()

    def test_paid_status_must_match_metered_terms(self):
        self.policies[PAID_ID]["terms"] = "included"
        with self.assertRaisesRegex(ValueError, "terms do not match"):
            self.generate()

    def test_rejects_unsupported_nonpaid_terms(self):
        for terms in ("unknown", "trial"):
            with self.subTest(terms=terms), patch.dict(self.policies[PEERS["chat"]], terms=terms):
                with self.assertRaisesRegex(ValueError, "terms do not match"):
                    self.generate()

    def test_rejects_conflicting_nonpaid_terms_for_one_account(self):
        self.policies[PEERS["reserve"]]["terms"] = "unlimited"
        with self.assertRaisesRegex(ValueError, "ambiguous allowance account"):
            self.generate()

    def test_rejects_paid_primary(self):
        self.profile["routes"].insert(0, self.profile["routes"].pop())
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_paid_helper_target(self):
        self.profile["helpers"] = {"title": ["cash"]}
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_paid_before_nonpaid(self):
        self.profile["routes"][0]["fallbacks"] = ["cash", "reserve"]
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_paid_route_without_incoming_fallback(self):
        self.profile["routes"][0]["fallbacks"] = ["reserve"]
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_fallback_chain_continuing_after_paid_route(self):
        self.profile["routes"][-1]["fallbacks"] = ["reserve"]
        with self.assertRaises(ValueError):
            self.generate()

    def test_requires_all_peers_by_deployment_id(self):
        for missing in PEERS.values():
            with self.subTest(missing=missing):
                self.policies[PAID_ID]["included"] = [ident for ident in PEERS.values() if ident != missing]
                with self.assertRaises(ValueError):
                    self.generate()
        self.policies[PAID_ID]["included"] = list(PEERS)  # Alias names are not deployment IDs.
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_missing_fixed_copy_policy(self):
        del self.policies[PEERS["auto"]]
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_fixed_copy_with_separate_account(self):
        self.policies[PEERS["work"]]["account"] = "unshared-included"
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_fixed_copy_with_different_bounds(self):
        for key in ("units", "max_bytes", "max_tokens", "max_age_seconds"):
            with self.subTest(key=key), patch.dict(self.policies[PEERS["auto"]],
                                                  {key: self.policies[PEERS["auto"]][key] + 1}):
                with self.assertRaises(ValueError):
                    self.generate()

    def test_rejects_invalid_price_ceiling(self):
        for value in (None, 0, -1, True, 1.5):
            with self.subTest(value=value), patch.dict(self.policies[PAID_ID], units=value):
                with self.assertRaises(ValueError):
                    self.generate()
        self.policies[PAID_ID]["evidence"] = " "
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_paid_deployment_without_explicit_credentials(self):
        del self.profile["profiles"][1]["api_key_env"]
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_credential_reuse_across_accounts(self):
        self.env["FIXTURE_METERED_KEY"] = self.env["FIXTURE_INCLUDED_KEY"]
        with self.assertRaises(ValueError):
            self.generate()

    def test_rejects_tool_enabled_paid_text_deployment(self):
        self.profile["routes"][-1]["capabilities"] = {"tools": True}
        with self.assertRaises(ValueError):
            self.generate()


class PaidFallbackRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_unrelated_paid_balance_does_not_block_eligible_fallback(self):
        import allowance_admission as admission

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = AllowanceLedger(root / 'ledger.sqlite')
            policies = {
                'chat-id': dict(alias='chat', account='shared-plan', terms='included', units=1),
                'cash-id': dict(alias='cash', account='cash', terms='metered', units=3, included=['chat-id']),
                'other-id': dict(alias='other', account='other-cash', terms='metered', units=3, included=['chat-id']),
            }
            for policy in policies.values():
                policy.update(max_age_seconds=300, max_tokens=128, max_bytes=4096, evidence='fixture')
            config = root / 'policy.json'
            config.write_text(json.dumps(dict(ledger=ledger.path, deployments=policies)))

            def observe(account, *, expired=False):
                nonpaid = account == 'shared-plan'
                now = time.time()
                ledger.configure(account, 'included' if nonpaid else 'metered', limit_units=5,
                                 used=5 if nonpaid else 0, observed_at=now,
                                 reset_at=now - 1 if expired else now + 3600,
                                 source='fixture', remaining_kind='observed')

            for account in ('shared-plan', 'cash', 'other-cash'):
                observe(account)
            base = 'http://127.0.0.1:1/v1'
            rows = {ident: dict(model_name=p['alias'],
                               litellm_params=dict(model='openai/' + p['alias'], api_base=base),
                               model_info=dict(id=ident, stack_allowance=admission.policy_binding(p)))
                    for ident, p in policies.items()}
            self.enterContext(patch.dict(os.environ, dict(OPENCODE_PAID_FALLBACK='1',
                                                         OPENCODE_STACK_PROFILE=str(root / 'profile.json'),
                                                         OPENCODE_ALLOWANCE_POLICY=str(config))))
            self.enterContext(patch.object(admission, '_lookup', rows.get))
            balance_guard = admission.AllowanceAdmission(ledger, policies, rows.get)
            self.enterContext(patch.object(admission, 'admission', balance_guard))
            _fallback_guard.cache_clear()
            self.addCleanup(_fallback_guard.cache_clear)
            fallback = _fallback_guard()
            auth = admission.UserAPIKeyAuth(token='fixture', models=['chat', 'cash', 'other'])
            await fallback.async_pre_call_hook(auth, None, {'model': 'chat'}, 'completion')

            async def attempt():
                call = SimpleNamespace(value='acompletion')
                data = dict(model='cash', model_info={'id': 'cash-id'}, api_base=base, max_tokens=8,
                            messages=[{'role': 'user', 'content': 'fixture'}],
                            metadata={'user_api_key_auth': auth})
                await fallback.async_pre_call_deployment_hook(data, call)
                await balance_guard.async_pre_call_deployment_hook(data, call)

            observe('cash', expired=True)
            with self.assertRaises(admission.BudgetExceededError):
                await attempt()
            observe('cash')
            observe('shared-plan', expired=True)
            with self.assertRaises(admission.BudgetExceededError):
                await attempt()
            self.assertEqual(ledger.status('cash')['used'], 0)
            observe('shared-plan')
            observe('other-cash', expired=True)
            await attempt()
            self.assertEqual(ledger.status('cash')['used'], 3)
            self.assertEqual(ledger.status('other-cash')['used'], 0)


class PaidFallbackStagingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.stage = self.root / "stage"
        self.stage.mkdir()
        self.input = self.root / "profile.json"
        self.policy_file = self.root / "policy.json"
        self.ledger_path = self.root / "allowances.sqlite"
        profile, policies, env = fixture()
        self.input.write_text(json.dumps(profile), encoding="utf-8")
        self.policy_file.write_text(json.dumps(dict(ledger=str(self.ledger_path), deployments=policies)),
                                    encoding="utf-8")
        self.env = dict(os.environ, **env)
        self.env.update(OPENCODE_STACK_PROFILE=str(self.input), OPENCODE_ALLOWANCE_POLICY=str(self.policy_file),
                        LITELLM_LOCAL_MODEL_COST_MAP="True")
        self.ledger = AllowanceLedger(self.ledger_path)
        self.observe("included")

    def observe(self, name, *, age=0):
        self.ledger.configure(f"shared-{name}", "metered" if name == "cash" else "included", limit_units=5,
                              source="synthetic provider observation", observed_at=time.time() - age,
                              remaining_kind="observed")

    def stage_configs(self):
        script = Path(__file__).with_name("paid_fallback.py").resolve()
        return subprocess.run([sys.executable, "-B", script, self.input, self.stage], cwd=self.root,
                              env=self.env, capture_output=True, text=True, timeout=30)

    def test_stages_both_configs_with_fresh_observations(self):
        self.observe("cash")
        result = self.stage_configs()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p.name for p in self.stage.iterdir()}, {"litellm.json", "opencode.json"})
        gateway = json.loads((self.stage / "litellm.json").read_text(encoding="utf-8"))
        client = json.loads((self.stage / "opencode.json").read_text(encoding="utf-8"))
        self.assertIn(PAID_ID, {row["model_info"]["id"] for row in gateway["model_list"]})
        self.assertNotIn("cash", client["providers"]["local-gateway"]["models"])
        self.assertEqual(client["agents"]["paid-text-only"]["mode"], "primary")
        self.assertEqual(self.ledger.status("shared-cash")["used"], 0)

    def test_missing_or_stale_cash_balance_leaves_stage_empty(self):
        for age, message in ((None, "no observed balance"), (3600, "fresh observed balance")):
            with self.subTest(age=age):
                if age is not None:
                    self.observe("cash", age=age)
                result = self.stage_configs()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(list(self.stage.iterdir()), [])

    def test_nonempty_stage_is_not_overwritten(self):
        self.observe("cash")
        existing = self.stage / "opencode.json"
        existing.write_text("existing configuration", encoding="utf-8")
        result = self.stage_configs()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("existing empty directory", result.stderr)
        self.assertEqual(list(self.stage.iterdir()), [existing])
        self.assertEqual(existing.read_text(encoding="utf-8"), "existing configuration")


if __name__ == "__main__":
    unittest.main()
