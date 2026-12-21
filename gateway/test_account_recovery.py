import unittest
from provider_profiles import generate


class ProfileMapping(unittest.TestCase):
    def test_unique_deployments_group_by_account_without_disclosing_credentials(self):
        profiles = [dict(id=name, operator="example", account="private-" + name,
                         endpoint="https://api.vendor.com/v1", connected=True,
                         paid=False, api_key_env=name) for name in ("PRIMARY", "SECOND")]
        routes = [dict(alias=alias, profile=pid, model="openai/model")
                  for alias, pid in (("one", "PRIMARY"), ("two", "PRIMARY"), ("backup", "SECOND"))]
        config, client = generate(profiles, routes, environ={"PRIMARY":"secret1", "SECOND":"secret2"},
                                  allow_paid=False, recovery=True)
        ids = [row["model_info"]["id"] for row in config["model_list"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids[0].split(".")[1], ids[1].split(".")[1])
        self.assertNotEqual(ids[0].split(".")[1], ids[2].split(".")[1])
        self.assertNotIn("private-", str(config))
        self.assertNotIn(ids[0], str(client))

    def test_paid_profiles_cannot_enable_recovery(self):
        with self.assertRaisesRegex(ValueError, "no-paid"):
            generate([], [], recovery=True)


class RecoveryState(unittest.TestCase):
    def setUp(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from account_recovery import Accounts

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a, self.sibling, self.b = 'stack.a.one', 'stack.a.two', 'stack.b.backup'
        rows = [{'model_name': name.split('.')[2], 'model_info': {'id': name}}
                for name in (self.a, self.sibling, self.b)]
        (self.root / 'profile-litellm.json').write_text(json.dumps({'model_list': rows}))
        self.state = Accounts(self.root)
        self.state.fail(self.a)
        self.prompt = [{'role': 'user', 'content': 'Reply with exactly this token and nothing else: challenge'}]

    def test_fallback_cannot_restore_either_alias(self):
        from account_recovery import Accounts
        self.state.begin(self.a, 'challenge')
        other = Accounts(self.root)
        self.assertTrue(other.allowed(self.b, []))
        self.assertFalse(other.allowed(self.sibling, self.prompt))
        self.assertFalse(other.allowed(self.a, []))
        self.assertTrue(other.allowed(self.a, self.prompt))
        self.assertFalse(other.allowed(self.a, self.prompt))
        self.assertFalse(self.state.finish(self.a, 'challenge', self.b))
        self.assertFalse(other.allowed(self.sibling, []))
        self.assertFalse(self.state.finish(self.a, 'challenge', self.a))

    def test_new_failure_invalidates_inflight_probe(self):
        self.state.begin(self.a, 'challenge')
        self.assertTrue(self.state.allowed(self.a, self.prompt))
        self.state.fail(self.sibling)
        self.assertFalse(self.state.finish(self.a, 'challenge', self.a))
        self.assertFalse(self.state.allowed(self.a, []))

    def test_requires_gateway_claim_and_fresh_attempt(self):
        from unittest.mock import patch
        self.state.begin(self.a, 'challenge')
        self.assertFalse(self.state.finish(self.a, 'challenge', self.a))
        with patch('account_recovery.time_ns', return_value=1):
            self.state.begin(self.a, 'challenge')
        self.assertFalse(self.state.allowed(self.a, self.prompt))
        self.state.begin(self.a, 'challenge')
        self.assertTrue(self.state.allowed(self.a, self.prompt))
        self.assertTrue(self.state.finish(self.a, 'challenge', self.a))
        self.assertTrue(self.state.allowed(self.sibling, []))


class ProviderFailures(unittest.TestCase):
    def test_only_typed_provider_authentication_errors(self):
        from account_recovery import login_failed, GetAccessTokenError, RefreshAccessTokenError
        for kind in (GetAccessTokenError, RefreshAccessTokenError):
            wrapper = ValueError('bad request')
            wrapper.__cause__ = kind(message='synthetic', status_code=401)
            self.assertTrue(login_failed(wrapper))
            wrapper.__cause__ = kind(message='synthetic', status_code=429)
            self.assertFalse(login_failed(wrapper))
        for error in (ValueError('401 refresh_token_revoked'), TimeoutError(), ConnectionError()):
            self.assertFalse(login_failed(error))

    def test_one_oauth_store_cannot_represent_different_accounts(self):
        profiles = [dict(id=name, operator='oauth', account=name, connected=True,
                         endpoint='https://api.vendor.com/v1', paid=False) for name in ('one', 'two')]
        routes = [dict(alias=name, profile=name, model='chatgpt/model') for name in ('one', 'two')]
        with self.assertRaisesRegex(ValueError, 'multiple accounts'):
            generate(profiles, routes, allow_paid=False, recovery=True)

    def test_rehearsal_cannot_override_real_failure(self):
        from account_recovery import Accounts, Guard
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from litellm import ServiceUnavailableError
        import asyncio
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'profile-litellm.json').write_text(
                '{"model_list":[{"model_name":"one","model_info":{"id":"stack.a.one"}}]}')
            state = Accounts(root)
            target = 'stack.a.one'
            trial = state.rehearsal()
            trial.fail(target)
            trial.begin(target, 'rehearsal_123')
            self.assertTrue(state.allowed(target, []))
            state.fail(target)
            data = {'model_info': {'id': target}, 'model': 'one',
                    'messages': [{'role': 'user', 'content': 'Reply with exactly this token and nothing else: rehearsal_123'}]}
            with self.assertRaises(ServiceUnavailableError):
                asyncio.run(Guard(state).async_pre_call_deployment_hook(data, 'acompletion'))
            self.assertFalse(trial.finish(target, 'rehearsal_123', target))
