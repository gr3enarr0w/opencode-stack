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
        self.assertTrue(other.begin(self.sibling, 'alternate'))

    def test_concurrent_aliases_reserve_only_one_probe(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from account_recovery import Accounts

        contenders = [(Accounts(self.root), self.a, 'challenge'),
                      (Accounts(self.root), self.sibling, 'alternate')]
        ready = Barrier(len(contenders), timeout=5)

        def begin(contender):
            state, target, marker = contender
            ready.wait()
            return bool(state.begin(target, marker))

        with ThreadPoolExecutor(max_workers=len(contenders)) as pool:
            accepted = list(pool.map(begin, contenders))
        self.assertEqual(sum(accepted), 1, accepted)
        winner = accepted.index(True)
        _, target, marker = contenders[winner]
        _, other_target, other_marker = contenders[1 - winner]
        observer = Accounts(self.root)
        self.assertEqual(observer.query('SELECT target, marker FROM unavailable'), (target, marker))
        other_prompt = [{'role': 'user', 'content':
                         f'Reply with exactly this token and nothing else: {other_marker}'}]
        self.assertFalse(observer.allowed(other_target, other_prompt))
        prompt = [{'role': 'user', 'content':
                   f'Reply with exactly this token and nothing else: {marker}'}]
        self.assertTrue(observer.allowed(target, prompt))
        self.assertTrue(self.state.finish(target, marker, target))
        self.assertTrue(observer.allowed(other_target, []))

    def test_concurrent_requests_can_claim_same_probe_only_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from account_recovery import Accounts

        self.assertTrue(self.state.begin(self.a, 'challenge'))
        contenders = [Accounts(self.root) for _ in range(4)]
        ready = Barrier(len(contenders), timeout=5)

        def claim(state):
            ready.wait()
            return state.allowed(self.a, self.prompt), state.allowed(self.b, [])

        with ThreadPoolExecutor(max_workers=len(contenders)) as pool:
            results = list(pool.map(claim, contenders))
        self.assertEqual(sum(claimed for claimed, _ in results), 1, results)
        self.assertTrue(all(allowed for _, allowed in results), results)
        self.assertFalse(self.state.allowed(self.sibling, self.prompt))
        self.assertTrue(self.state.finish(self.a, 'challenge', self.a))
        self.assertTrue(self.state.allowed(self.sibling, []))

    def test_expired_probe_can_be_replaced_without_old_finish_invalidating_it(self):
        from unittest.mock import patch
        from account_recovery import Accounts, TTL

        other = Accounts(self.root)
        started = TTL + 1
        with patch('account_recovery.time_ns', return_value=started) as clock:
            self.assertTrue(self.state.begin(self.a, 'challenge'))
            self.assertTrue(other.allowed(self.a, self.prompt))
            clock.return_value = started + TTL - 1
            self.assertFalse(other.begin(self.sibling, 'alternate'))
            clock.return_value = started + TTL
            self.assertFalse(other.begin(self.sibling, 'alternate'))
            self.assertEqual(other.query('SELECT target, marker FROM unavailable'), (self.a, 'challenge'))
            clock.return_value = started + TTL + 1
            self.assertTrue(other.begin(self.sibling, 'alternate'))
            self.assertFalse(self.state.finish(self.a, 'challenge', self.a))
            self.assertEqual(other.query('SELECT target, marker FROM unavailable'), (self.sibling, 'alternate'))
            self.assertFalse(other.allowed(self.a, []))
            prompt = [{'role': 'user', 'content': 'Reply with exactly this token and nothing else: alternate'}]
            self.assertTrue(self.state.allowed(self.sibling, prompt))
            self.assertTrue(other.finish(self.sibling, 'alternate', self.sibling))
            self.assertTrue(self.state.allowed(self.a, []))

    def test_new_failure_invalidates_inflight_probe(self):
        from account_recovery import Accounts

        other = Accounts(self.root)
        self.state.begin(self.a, 'challenge')
        self.assertTrue(other.allowed(self.a, self.prompt))
        other.fail(self.sibling)
        self.assertFalse(self.state.finish(self.a, 'challenge', self.a))
        self.assertFalse(other.allowed(self.a, []))
        self.assertTrue(other.begin(self.sibling, 'alternate'))

    def test_only_classified_failures_quarantine_mapped_deployments(self):
        import asyncio
        from litellm import AuthenticationError, RateLimitError
        from account_recovery import Guard

        guard = Guard(self.state)
        error = AuthenticationError(message='synthetic', llm_provider='openai', model='backup')
        limited = RateLimitError(message='synthetic', llm_provider='openai', model='backup')

        async def report(deployment, exception):
            await guard.async_post_call_failure_deployment_hook(
                {'model_info': {'id': deployment}}, exception, 'acompletion')

        asyncio.run(report('unmapped', error))
        asyncio.run(report(self.b, limited))
        self.assertTrue(self.state.allowed(self.b, []))
        self.assertFalse(self.state.allowed(self.sibling, []))
        asyncio.run(report(self.b, error))
        self.assertFalse(self.state.allowed(self.b, []))

    def test_tool_history_disables_fallbacks_only_for_that_request(self):
        import asyncio
        from account_recovery import Guard

        guard = Guard(self.state)
        clean = {'model': 'backup', 'stream': True,
                 'messages': [{'role': 'user', 'content': 'hello'}],
                 'tools': [{'type': 'function', 'function': {'name': 'fixture'}}]}
        assistant_call = {'role': 'assistant', 'tool_calls': [
            {'id': 'call_fixture', 'type': 'function',
             'function': {'name': 'fixture', 'arguments': '{}'}}]}
        tool_result = {'role': 'tool', 'tool_call_id': 'call_fixture', 'content': 'result'}
        history = {**clean, 'messages': [*clean['messages'], assistant_call, tool_result],
                   'disable_fallbacks': False}

        async def pre_call(data):
            updated = await guard.async_pre_call_hook(None, None, data, 'completion')
            return data if updated is None else updated

        async def check():
            protected, concurrent_clean = await asyncio.gather(pre_call(history), pre_call(clean))
            # Only the fallback policy changes: the initial deployment still gets the full history.
            self.assertEqual(protected, {**history, 'disable_fallbacks': True})
            self.assertIs(history['disable_fallbacks'], False)
            self.assertNotIn('disable_fallbacks', concurrent_clean)
            self.assertNotIn('disable_fallbacks', await pre_call(clean))
            for message in (assistant_call, tool_result,
                            {'role': 'assistant', 'function_call': {'name': 'fixture'}},
                            {'role': 'function', 'name': 'fixture', 'content': 'result'}):
                with self.subTest(message=message):
                    self.assertIs((await pre_call({**clean, 'messages': [message]}))['disable_fallbacks'], True)

        asyncio.run(check())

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
            for status in (401, 403, 429, 503):
                with self.subTest(kind=kind.__name__, status=status):
                    error = kind(message='synthetic', status_code=status)
                    wrapper = ValueError('bad request')
                    wrapper.__cause__ = error
                    self.assertEqual(login_failed(wrapper), status == 401)
                    wrapper.__cause__ = None
                    wrapper.__context__ = error
                    self.assertEqual(login_failed(wrapper), status == 401)
        for error in (ValueError('401 refresh_token_revoked'), TimeoutError(), ConnectionError()):
            self.assertFalse(login_failed(error))

    def test_caller_credential_failure_does_not_quarantine_provider(self):
        from account_recovery import AuthenticationError, CallerCredentialAuthenticationError, login_failed

        kwargs = dict(message='synthetic', llm_provider='openai', model='one')
        provider = AuthenticationError(**kwargs)
        caller = CallerCredentialAuthenticationError(**kwargs)
        caller.__cause__ = provider
        wrapper = RuntimeError('wrapped')
        wrapper.__cause__ = caller
        self.assertTrue(login_failed(provider))
        self.assertFalse(login_failed(wrapper))

    def test_failure_classification_terminates_on_cyclic_exception_chain(self):
        from account_recovery import login_failed

        error = RuntimeError('outer')
        error.__cause__ = ValueError('inner')
        error.__cause__.__context__ = error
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
