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


class ActiveUntrackedRoutes(unittest.TestCase):
    def setUp(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from account_recovery import Accounts

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        rows = [
            {'model_name': 'chat', 'litellm_params': {'model': 'chatgpt/fixture', 'api_key': 'os.environ/FIXTURE_CHAT'},
             'model_info': {'id': 'stack.accountchat.chat'}},
            {'model_name': 'go', 'litellm_params': {'model': 'opencode_go/fixture',
                                                    'api_key': 'os.environ/FIXTURE_GO'},
             'model_info': {'id': 'stack.accountgo.go'}},
            {'model_name': 'backup', 'litellm_params': {'model': 'openai/fixture-backup',
                                                        'api_key': 'os.environ/FIXTURE_BACKUP'},
             'model_info': {'id': 'stack.accountbackup.backup'}},
            {'model_name': 'claude-sonnet-5-5', 'litellm_params': {'model': 'anthropic/claude-sonnet-5-5'}},
            {'model_name': 'claude-opus-5-5', 'litellm_params': {'model': 'anthropic/claude-opus-5-5'}},
        ]
        (self.root / 'profile-litellm.json').write_text(json.dumps({'model_list': rows}))
        self.state = Accounts(self.root)

    def test_real_active_list_identifies_unmapped_direct_anthropic_without_mapping_it(self):
        self.assertEqual(set(self.state.aliases), {'chat', 'go', 'backup'})
        status = {row['alias']: row for row in self.state.status()}
        for alias in ('claude-sonnet-5-5', 'claude-opus-5-5'):
            with self.subTest(alias=alias):
                route = self.state.routes[alias]
                self.assertEqual((route['provider'], route['mapped'], route['missing_credential']),
                                 ('anthropic', False, True))
                self.assertEqual(status[alias]['provider'], 'anthropic')
                self.assertEqual(status[alias]['status'], 'missing_direct_credential')
                guidance = status[alias]['guidance']
                for expected in ('claude auth status', 'claude auth login', 'claude separately',
                                 'Claude Code', 'fallback'):
                    self.assertIn(expected, guidance)
                self.assertNotIn('API credential', guidance)
                self.assertNotIn('paid', guidance.lower())
                self.assertNotIn('stack.', guidance)
        self.assertEqual(status['go']['status'], 'not_blocked')
        self.assertIn('outage', status['go']['guidance'])
        self.assertIn('caller', status['go']['guidance'])
        rendered = str(status)
        for private in ('FIXTURE_', 'os.environ', 'accountchat', 'accountgo', 'accountbackup'):
            self.assertNotIn(private, rendered)

    def test_mapping_proxy_request_routes_and_quarantines_only_exact_account(self):
        import asyncio
        from types import MappingProxyType
        from litellm import AuthenticationError
        from account_recovery import Guard

        target = self.state.aliases['go']
        other = self.state.aliases['backup']
        request = MappingProxyType({
            'model_info': MappingProxyType({'id': target}),
            'litellm_params': MappingProxyType({'model': 'backup'}),
        })
        self.assertIs(self.state.route_for(request), self.state.routes['go'])
        diagnostic = MappingProxyType({
            'model_info': MappingProxyType({}),
            'litellm_params': MappingProxyType({'model': 'anthropic/claude-opus-5-5'}),
        })
        self.assertIs(self.state.route_for(diagnostic), self.state.routes['claude-opus-5-5'])
        self.assertTrue(self.state.allowed(target, []))
        self.assertTrue(self.state.allowed(other, []))

        guard = Guard(self.state)
        error = AuthenticationError(message='synthetic', llm_provider='opencode_go', model='go')
        asyncio.run(guard.async_post_call_failure_deployment_hook(request, error, 'acompletion'))

        self.assertFalse(self.state.allowed(target, []))
        self.assertTrue(self.state.allowed(other, []))
        self.assertTrue(self.state.allowed(self.state.aliases['chat'], []))

    def test_only_exact_mapped_deployment_id_resolves_or_quarantines_accounts(self):
        import asyncio
        from litellm import AuthenticationError
        from account_recovery import Guard

        guard = Guard(self.state)
        error = AuthenticationError(message='synthetic', llm_provider='openai', model='fixture')
        unknown_with_alias = {
            'model_info': {'id': 'stack.unknown.deployment'},
            'model_name': 'chat',
            'model': 'chatgpt/fixture',
            'litellm_params': {'model': 'go'},
        }
        alias_only = {'model_name': 'chat', 'model': 'chatgpt/fixture',
                      'litellm_params': {'model': 'go'}}
        self.assertIsNone(self.state.route_for(unknown_with_alias))
        self.assertIsNone(self.state.route_for(alias_only))

        async def report(data):
            await guard.async_post_call_failure_deployment_hook(data, error, 'acompletion')

        asyncio.run(report(unknown_with_alias))
        asyncio.run(report(alias_only))
        self.assertEqual(self.state.query('SELECT COUNT(*) FROM unavailable'), (0,))
        for alias in ('chat', 'go', 'backup'):
            self.assertTrue(self.state.allowed(self.state.aliases[alias], []))

        diagnostic = self.state.route_for({
            'model_info': {'id': 'stack.unknown.deployment'},
            'model_name': 'claude-sonnet-5-5',
        })
        self.assertIsNotNone(diagnostic)
        self.assertEqual((diagnostic['alias'], diagnostic['provider'], diagnostic['mapped']),
                         ('claude-sonnet-5-5', 'anthropic', False))
        by_model = self.state.route_for({
            'model_info': {'id': 'stack.unknown.deployment'},
            'model': 'anthropic/claude-opus-5-5',
        })
        self.assertIsNotNone(by_model)
        self.assertEqual(by_model['alias'], 'claude-opus-5-5')

        exact = {'model_info': {'id': 'stack.accountgo.go'}}
        self.assertIs(self.state.route_for(exact), self.state.routes['go'])
        asyncio.run(report(exact))
        self.assertEqual(self.state.query('SELECT COUNT(*) FROM unavailable'), (1,))
        self.assertFalse(self.state.allowed(self.state.aliases['go'], []))
        self.assertTrue(self.state.allowed(self.state.aliases['chat'], []))
        self.assertTrue(self.state.allowed(self.state.aliases['backup'], []))

    def test_blocked_mapped_guidance_is_provider_specific_and_safe(self):
        self.state.fail(self.state.aliases['chat'])
        self.state.fail(self.state.aliases['go'])
        status = {row['alias']: row for row in self.state.status()}
        self.assertEqual(status['chat']['status'], 'credential_rejected_or_expired')
        self.assertEqual(status['go']['status'], 'credential_rejected_or_expired')
        chat_guidance = status['chat']['guidance']
        go_guidance = status['go']['guidance']
        self.assertIn(
            'runtime/litellm-venv/bin/python -c "from litellm.llms.chatgpt.authenticator import '
            'Authenticator; Authenticator().get_access_token()"',
            chat_guidance,
        )
        self.assertIn('without printing', chat_guidance)
        self.assertIn('macOS Keychain', go_guidance)
        self.assertIn('reload the gateway', go_guidance)
        self.assertIn('recover_account.py --status', chat_guidance)
        self.assertIn('recover_account.py chat', chat_guidance)
        self.assertIn('recover_account.py --status', go_guidance)
        self.assertIn('recover_account.py --direct go', go_guidance)
        self.assertIn('scoped Go alias', go_guidance)

        rendered = str(self.state.status())
        for private in ('accountchat', 'accountgo', 'accountbackup',
                        'stack.accountchat.chat', 'stack.accountgo.go', 'stack.accountbackup.backup',
                        'FIXTURE_CHAT', 'FIXTURE_GO', 'FIXTURE_BACKUP', 'FIXTURE_', 'os.environ'):
            self.assertNotIn(private, rendered)

    def test_untracked_direct_anthropic_auth_failure_is_safe_and_does_not_block_accounts(self):
        import asyncio
        from litellm import AuthenticationError, CallerCredentialAuthenticationError
        from litellm.proxy._types import ProxyException
        from account_recovery import DIRECT_CREDENTIAL, Guard, NO_ROUTE_STATUS

        guard = Guard(self.state)
        secret = 'synthetic missing direct credential private text'
        attempt = AuthenticationError(message=secret, llm_provider='anthropic',
                                      model='claude-sonnet-5-5')
        request = {'model_name': 'claude-sonnet-5-5', 'model_info': {}}

        async def fail():
            await guard.async_pre_call_hook(None, None, request, 'completion')
            await guard.async_post_call_failure_deployment_hook(request, attempt, 'acompletion')
            with self.assertRaises(ProxyException) as raised:
                await guard.async_post_call_failure_hook(request, attempt, None)
            self.assertEqual((int(raised.exception.code), raised.exception.message),
                             (NO_ROUTE_STATUS, DIRECT_CREDENTIAL))
            self.assertEqual((attempt.status_code, attempt.message, str(attempt)),
                             (NO_ROUTE_STATUS, DIRECT_CREDENTIAL, DIRECT_CREDENTIAL))
            self.assertNotIn(secret, str(attempt))

        asyncio.run(fail())
        self.assertEqual(self.state.query('SELECT COUNT(*) FROM unavailable'), (0,))
        for alias in ('chat', 'go', 'backup'):
            self.assertTrue(self.state.allowed(self.state.aliases[alias], []))
        for expected in ('claude auth status', 'claude auth login', 'claude separately',
                         'Claude Code', 'fallback'):
            self.assertIn(expected, DIRECT_CREDENTIAL)
        self.assertNotIn('API credential', DIRECT_CREDENTIAL)
        self.assertNotIn('paid', DIRECT_CREDENTIAL.lower())

        caller = CallerCredentialAuthenticationError(message='synthetic caller secret',
                                                     llm_provider='anthropic', model='claude-sonnet-5-5')
        asyncio.run(guard.async_pre_call_hook(None, None, request, 'completion'))
        asyncio.run(guard.async_post_call_failure_deployment_hook(request, caller, 'acompletion'))
        self.assertIsNone(asyncio.run(guard.async_post_call_failure_hook(request, caller, None)))
        self.assertIn('synthetic caller secret', str(caller))

    def test_status_separates_rejected_account_outage_and_untracked_probe_refusal(self):
        import asyncio
        import io
        from contextlib import redirect_stdout
        from litellm import AuthenticationError, ServiceUnavailableError
        from account_recovery import Guard
        from recover_account import probe

        guard = Guard(self.state)
        go = {'model_info': {'id': 'stack.accountgo.go'}}
        limited = {'model_info': {'id': 'stack.accountbackup.backup'}}

        async def fail():
            await guard.async_pre_call_hook(None, None, go, 'completion')
            await guard.async_post_call_failure_deployment_hook(
                go, AuthenticationError(message='synthetic private', llm_provider='openai', model='go'),
                'acompletion')
            await guard.async_pre_call_hook(None, None, limited, 'completion')
            await guard.async_post_call_failure_deployment_hook(
                limited, ServiceUnavailableError(message='synthetic upstream outage',
                                                 llm_provider='openai', model='backup'),
                'acompletion')

        asyncio.run(fail())
        status = {row['alias']: row for row in self.state.status()}
        self.assertEqual(status['go']['status'], 'credential_rejected_or_expired')
        self.assertIn('macOS Keychain', status['go']['guidance'])
        self.assertIn('reload the gateway', status['go']['guidance'])
        self.assertIn('recover_account.py --status', status['go']['guidance'])
        self.assertIn('recover_account.py --direct go', status['go']['guidance'])
        self.assertIn('scoped Go alias', status['go']['guidance'])
        self.assertEqual(status['backup']['status'], 'not_blocked')
        self.assertEqual(status['chat']['status'], 'not_blocked')
        self.assertEqual(status['claude-opus-5-5']['status'], 'missing_direct_credential')
        self.assertFalse(self.state.allowed(self.state.aliases['go'], []))
        self.assertTrue(self.state.allowed(self.state.aliases['backup'], []))
        self.assertTrue(self.state.allowed(self.state.aliases['chat'], []))
        rendered = str(self.state.status())
        for private in ('accountgo', 'accountbackup', 'synthetic private', 'synthetic upstream outage'):
            self.assertNotIn(private, rendered)

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertFalse(probe(self.state, 'claude-opus-5-5', 'unused', '/nonexistent'))
        refusal = output.getvalue()
        for expected in ('claude auth status', 'claude auth login', 'claude separately',
                         'Claude Code', 'fallback'):
            self.assertIn(expected, refusal)
        self.assertNotIn('API credential', refusal)
        self.assertNotIn('paid', refusal.lower())
        self.assertEqual(self.state.query('SELECT COUNT(*) FROM unavailable'), (1,))
        self.assertFalse(self.state.allowed(self.state.aliases['go'], []))


class DirectProbe(unittest.TestCase):
    def setUp(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from account_recovery import Accounts

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.alias = 'opencode-go-deepseek-v4.1-flash'
        self.target = 'stack.accountgo.' + self.alias
        rows = [
            {'model_name': self.alias,
             'litellm_params': {'model': 'opencode_go/deepseek-v4.1-flash',
                                'api_key': 'os.environ/FIXTURE_GO'},
             'model_info': {'id': self.target}},
            {'model_name': 'backup', 'litellm_params': {'model': 'openai/fixture-backup',
                                                        'api_key': 'os.environ/FIXTURE_BACKUP'},
             'model_info': {'id': 'stack.accountbackup.backup'}},
            {'model_name': 'raw', 'litellm_params': {'model': 'openai/fixture-raw'}},
            {'model_name': 'claude-opus-5-5',
             'litellm_params': {'model': 'anthropic/claude-opus-5-5'}},
        ]
        (self.root / 'profile-litellm.json').write_text(json.dumps({'model_list': rows}))
        self.state = Accounts(self.root)

    def run_probe(self, alias, *, direct=False, wrong_target=None):
        import recover_account
        from unittest.mock import patch

        target = self.state.aliases[alias]
        self.state.fail(target)
        key = 'scoped-fixture-key'
        calls = []
        details = []

        class FakeGate:
            def __init__(self, address, handler):
                self.posts = 0
                self.completed = False
                self.server_port = 1
                self.shutdown_called = False

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def serve_forever(self):
                pass

            def shutdown(self):
                self.shutdown_called = True

        def fake_invoke(args, gate):
            calls.append((args.model, gate.model, gate.key))
            details.append((getattr(args, 'output_limit', 256),
                            getattr(gate, 'recovery_challenge', None), gate.marker))
            prompt = [{'role': 'user', 'content':
                       'Reply with exactly this token and nothing else: ' + gate.marker}]
            if not self.state.allowed(target, prompt):
                return 1
            gate.posts = 1
            gate.completed = True
            gate.deployment_id = wrong_target or target
            return 0

        with patch.object(recover_account, 'HTTPServer', FakeGate), \
                patch.object(recover_account, 'invoke', fake_invoke), \
                patch.dict('os.environ', FIXTURE_GO='provider-secret'):
            restored = recover_account.probe(self.state, alias, key, '/nonexistent', direct=direct)
        return restored, calls, key, target, details

    def test_direct_uses_exact_mapped_alias_and_same_scoped_key(self):
        restored, calls, key, target, details = self.run_probe(self.alias, direct=True)
        self.assertTrue(restored)
        self.assertEqual(calls, [(self.alias, self.alias, key)])
        self.assertNotEqual(key, 'provider-secret')
        output_limit, challenge, marker = details[0]
        self.assertEqual(output_limit, 1024)
        self.assertEqual(challenge, 'Reply with exactly this token and nothing else: ' + marker)
        self.assertTrue(self.state.allowed(target, []))

    def test_default_probe_still_uses_auto(self):
        restored, calls, key, target, details = self.run_probe('backup')
        self.assertTrue(restored)
        self.assertEqual(calls, [('auto', 'auto', key)])
        output_limit, challenge, marker = details[0]
        self.assertEqual(output_limit, 256)
        self.assertEqual(challenge, 'Reply with exactly this token and nothing else: ' + marker)

    def test_direct_wrong_deployment_cannot_restore_account(self):
        backup = self.state.aliases['backup']
        restored, calls, key, target, details = self.run_probe(
            self.alias, direct=True, wrong_target=backup)
        self.assertFalse(restored)
        self.assertEqual(calls, [(self.alias, self.alias, key)])
        self.assertFalse(self.state.allowed(target, []))
        self.assertTrue(self.state.allowed(backup, []))

    def test_direct_rejects_unmapped_routes_without_request(self):
        import io
        import recover_account
        from contextlib import redirect_stdout
        from unittest.mock import patch

        for alias in ('raw', 'claude-opus-5-5'):
            with self.subTest(alias=alias):
                output = io.StringIO()
                called = []

                def refuse(*args, **kwargs):
                    called.append(True)
                    raise AssertionError('unmapped route must not reach the gateway')

                with patch.object(recover_account, 'HTTPServer', refuse), \
                        patch.object(recover_account, 'invoke', refuse), \
                        redirect_stdout(output):
                    self.assertFalse(recover_account.probe(
                        self.state, alias, 'scoped-fixture-key', '/nonexistent', direct=True))
                self.assertFalse(called)
                self.assertEqual(self.state.query('SELECT COUNT(*) FROM unavailable'), (0,))
                self.assertTrue(output.getvalue().strip())


class RecoveryRelay(unittest.TestCase):
    PREFIX = 'Reply with exactly this token and nothing else: '

    def gate(self):
        from types import SimpleNamespace
        from urllib.parse import urlsplit

        marker = 'recovery_' + 'a' * 32
        return SimpleNamespace(
            posts=0, token='local-token', key='scoped-key',
            model='opencode-go-deepseek-v4.1-flash', marker=marker,
            recovery_challenge=self.PREFIX + marker,
            url=urlsplit('http://127.0.0.1:4412/v1'))

    def request(self, gate, messages, **options):
        import io
        import json
        from types import SimpleNamespace
        from unittest.mock import Mock

        body = json.dumps({'model': gate.model, 'messages': messages, **options}).encode()
        return SimpleNamespace(
            server=gate, path='/v1/chat/completions',
            headers={'Content-Length': str(len(body)), 'Authorization': 'Bearer ' + gate.token},
            rfile=io.BytesIO(body), wfile=io.BytesIO(),
            send_response=Mock(), send_header=Mock(), end_headers=Mock(), send_error=Mock())

    def relay(self, gate, request):
        from unittest.mock import patch
        from opencode import hosted_probe

        with patch.object(hosted_probe, 'HTTPConnection') as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.getheader.side_effect = lambda name, default=None: {
                'Content-Type': 'text/event-stream', 'x-litellm-model-id': None,
            }.get(name, default)
            response.read1.side_effect = [b'data: {}\n\n', b'']
            hosted_probe.OneShotGateway.do_POST(request)
            if not connect.return_value.request.called:
                return None, None
            args = connect.return_value.request.call_args.args
            return args[2], args[3]

    def test_recovery_relay_forwards_exact_or_appended_challenge_only(self):
        import json

        challenge = self.PREFIX + 'recovery_' + 'a' * 32
        cases = (
            ('exact', [{'role': 'user', 'content': challenge}]),
            ('system_and_appended', [
                {'role': 'system', 'content': 'opencode instructions'},
                {'role': 'user', 'content':
                 challenge + '\n\n<context>appended OpenCode context</context>'},
            ]),
            ('space_boundary', [{'role': 'user', 'content': challenge + ' extra'}]),
        )
        for name, messages in cases:
            with self.subTest(name=name):
                gate = self.gate()
                request = self.request(gate, messages, temperature=0.7, max_tokens=4096,
                                       stream=False, tools=[])
                body, headers = self.relay(gate, request)
                self.assertIsNotNone(body)
                self.assertEqual(json.loads(body), {
                    'model': gate.model,
                    'messages': [{'role': 'user', 'content': challenge}],
                    'stream': True,
                })
                self.assertEqual(headers['Authorization'], 'Bearer scoped-key')
                request.send_error.assert_not_called()

    def test_recovery_relay_rejects_wrong_marker_second_user_and_history(self):
        marker = 'recovery_' + 'a' * 32
        challenge = self.PREFIX + marker
        cases = (
            ('wrong_marker', [
                {'role': 'system', 'content': marker},
                {'role': 'user', 'content': self.PREFIX + 'recovery_' + 'b' * 32},
            ]),
            ('missing_suffix_boundary', [{'role': 'user', 'content': challenge + 'suffix'}]),
            ('second_user', [
                {'role': 'user', 'content': challenge},
                {'role': 'user', 'content': 'another user turn'},
            ]),
            ('prior_assistant', [
                {'role': 'user', 'content': challenge},
                {'role': 'assistant', 'content': 'prior reply'},
            ]),
            ('tool_history', [
                {'role': 'system', 'content': 'instructions'},
                {'role': 'user', 'content': challenge},
                {'role': 'tool', 'content': 'tool result'},
            ]),
        )
        for name, messages in cases:
            with self.subTest(name=name):
                gate = self.gate()
                request = self.request(gate, messages)
                body, headers = self.relay(gate, request)
                self.assertIsNone(body)
                self.assertIsNone(headers)
                request.send_error.assert_called_once_with(403)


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
