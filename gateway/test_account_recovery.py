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

    def test_recovery_does_not_relax_fallback_preflight(self):
        primary = dict(id='one', operator='fixture', account='one', connected=True,
                       endpoint='http://127.0.0.1/v1', api_key_env='FIXTURE_ONE')
        backup = dict(primary, id='two', account='two', api_key_env='FIXTURE_TWO')
        route = dict(alias='one', profile='one', model='openai/model',
                     capabilities={'tools': True, 'image': True}, fallbacks=['two'])
        other = dict(alias='two', profile='two', model='openai/model')
        for change, capabilities, message in (
            ({'paid': True}, route['capabilities'], 'explicitly unpaid'),
            ({'connected': False}, route['capabilities'], 'unconnected'),
            ({}, {'tools': True}, 'lacks image'),
            ({}, {'image': True}, 'lacks tools'),
        ):
            with self.subTest(change=change, capabilities=capabilities):
                with self.assertRaisesRegex(ValueError, message):
                    generate([primary, {**backup, **change}], [route, {**other, 'capabilities': capabilities}],
                             environ={'FIXTURE_ONE': 'disposable1', 'FIXTURE_TWO': 'disposable2'},
                             allow_paid=False, recovery=True)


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

    def test_shared_and_rotated_credentials_keep_account_scope(self):
        import json
        from unittest.mock import patch
        from account_recovery import Accounts

        config = self.root / 'profile-litellm.json'
        rows = json.loads(config.read_text())['model_list']
        for row, key in zip(rows, ('FIXTURE_OLD', 'FIXTURE_ROTATED', 'FIXTURE_OTHER')):
            row['litellm_params'] = {'api_key': 'os.environ/' + key}
        config.write_text(json.dumps({'model_list': rows}))
        with patch.dict('os.environ', FIXTURE_OLD='disposable-shared', FIXTURE_ROTATED='disposable-shared',
                        FIXTURE_OTHER='disposable-other'):
            shared = Accounts(self.root)
            self.assertFalse(shared.allowed(self.sibling, []))
            self.assertTrue(shared.allowed(self.b, []))
        with patch.dict('os.environ', FIXTURE_OLD='disposable-shared', FIXTURE_ROTATED='disposable-new',
                        FIXTURE_OTHER='disposable-shared'):
            with self.assertRaisesRegex(ValueError, '^Ambiguous credential ownership across accounts$'):
                Accounts(self.root)
        with patch.dict('os.environ', FIXTURE_OLD='disposable-new', FIXTURE_ROTATED='disposable-new',
                        FIXTURE_OTHER='disposable-other'):
            rotated = Accounts(self.root)
            self.assertFalse(rotated.allowed(self.a, []))
            self.assertTrue(rotated.begin(self.a, 'challenge'))
            self.assertTrue(rotated.allowed(self.a, self.prompt))
            self.assertTrue(rotated.finish(self.a, 'challenge', self.a))
            self.assertTrue(rotated.allowed(self.sibling, []))

    def test_claimed_probe_cannot_restore_after_expiry_without_replacement(self):
        from unittest.mock import patch
        from account_recovery import TTL

        with patch('account_recovery.time_ns', return_value=TTL + 1) as clock:
            self.assertTrue(self.state.begin(self.a, 'challenge'))
            self.assertTrue(self.state.allowed(self.a, self.prompt))
            clock.return_value += TTL + 1
            self.assertFalse(self.state.finish(self.a, 'challenge', self.a))
            self.assertFalse(self.state.allowed(self.sibling, []))
            self.assertTrue(self.state.begin(self.a, 'fresh'))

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

    def test_sibling_deployment_cannot_confirm_a_probe_for_the_same_account(self):
        self.assertEqual(self.state.accounts[self.a], self.state.accounts[self.sibling])
        self.assertTrue(self.state.begin(self.a, 'challenge'))
        self.assertTrue(self.state.allowed(self.a, self.prompt))
        self.assertFalse(self.state.finish(self.a, 'challenge', self.sibling))
        self.assertFalse(self.state.allowed(self.a, []))
        self.assertFalse(self.state.allowed(self.sibling, []))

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

    def test_concurrent_failures_share_one_outage_without_blocking_other_accounts(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from account_recovery import Accounts

        self.assertTrue(self.state.begin(self.a, 'challenge'))
        self.assertTrue(self.state.allowed(self.a, self.prompt))
        ready = Barrier(2, timeout=5)

        def fail(target):
            state = Accounts(self.root)
            ready.wait()
            state.fail(target)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(fail, (self.a, self.sibling)))
        self.assertEqual(self.state.query('SELECT COUNT(*) FROM unavailable'), (1,))
        self.assertFalse(self.state.finish(self.a, 'challenge', self.a))
        self.assertFalse(self.state.allowed(self.sibling, []))
        self.assertTrue(self.state.allowed(self.b, []))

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

    def test_terminal_explanation_is_safe_and_request_local(self):
        import asyncio
        from litellm import (AuthenticationError, BadRequestError, CallerCredentialAuthenticationError,
                             ServiceUnavailableError)
        from litellm.proxy._types import ProxyException
        from account_recovery import Guard, NO_ROUTE, NO_ROUTE_STATUS

        guard = Guard(self.state)
        kwargs = dict(message='synthetic private diagnostics', llm_provider='openai', model='private-model')

        async def terminal(deployment, attempt_type, final_type=None, *, explain=False, request_context=True):
            data = {'model_info': {'id': deployment}}
            attempt_error = attempt_type(**kwargs)
            final_error = final_type(**kwargs) if final_type else attempt_error
            if request_context:
                await guard.async_pre_call_hook(None, None, data, 'completion')
            attempt_status = attempt_error.status_code
            original = str(final_error)
            await asyncio.create_task(guard.async_post_call_failure_deployment_hook(data, attempt_error, 'acompletion'))
            self.assertEqual(attempt_error.status_code, attempt_status)
            if explain:
                with self.assertRaises(ProxyException) as raised:
                    await guard.async_post_call_failure_hook(data, final_error, None)
                self.assertEqual((int(raised.exception.code), raised.exception.message), (NO_ROUTE_STATUS, NO_ROUTE))
                # LiteLLM may serialize the original routing exception instead of the hook error.
                self.assertEqual((final_error.status_code, final_error.message, str(final_error)),
                                 (NO_ROUTE_STATUS, NO_ROUTE, NO_ROUTE))
                self.assertIsNone(await guard.async_post_call_failure_hook(data, final_error, None))
            else:
                self.assertIsNone(await guard.async_post_call_failure_hook(data, final_error, None))
                self.assertEqual(str(final_error), original)

        async def check():
            await asyncio.gather(
                terminal(self.a, AuthenticationError, explain=True),
                terminal(self.a, AuthenticationError, explain=True, request_context=False),
                terminal(self.a, AuthenticationError, ServiceUnavailableError, explain=True),
                terminal(self.b, ServiceUnavailableError),
                terminal('unmapped', AuthenticationError),
                terminal(self.a, AuthenticationError, BadRequestError),
                terminal(self.a, AuthenticationError, CallerCredentialAuthenticationError),
            )

        asyncio.run(check())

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
        from litellm import AuthenticationError, BadRequestError, RateLimitError, ServiceUnavailableError
        from account_recovery import login_failed, GetAccessTokenError, RefreshAccessTokenError

        kwargs = dict(message='synthetic', llm_provider='chatgpt', model='one')
        for kind in (GetAccessTokenError, RefreshAccessTokenError):
            for status in (401, 403, 429, 503):
                with self.subTest(kind=kind.__name__, status=status):
                    error = kind(message='synthetic', status_code=status)
                    wrapper = BadRequestError(**kwargs)
                    wrapper.__cause__ = error
                    self.assertEqual(login_failed(wrapper), status == 401)
                    wrapper.__cause__ = None
                    wrapper.__suppress_context__ = False
                    wrapper.__context__ = error
                    self.assertEqual(login_failed(wrapper), status == 401)
        provider = AuthenticationError(**kwargs)
        for error in (BadRequestError(**kwargs), RateLimitError(**kwargs), ServiceUnavailableError(**kwargs),
                      ValueError('401 refresh_token_revoked'), TimeoutError(), ConnectionError()):
            self.assertFalse(login_failed(error))
            if not isinstance(error, ValueError):
                error.__cause__ = provider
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
