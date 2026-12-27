import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

import litellm
from litellm.proxy._types import UserAPIKeyAuth

from account_allowance import AllowanceLedger
from allowance_admission import AllowanceAdmission, load_policy, policy_binding, profile_config


class AllowanceProfileTests(unittest.TestCase):
    def test_profile_guard_is_explicit_and_validated(self):
        policy = {'id': {'alias': 'test', 'account': 'a', 'terms': 'included', 'units': 1,
                         'max_bytes': 100, 'max_tokens': 5, 'max_age_seconds': 60, 'evidence': 'fixture'}}
        config = {'model_list': [{'model_name': 'test', 'litellm_params': {
            'model': 'openai/test', 'api_base': 'http://127.0.0.1:1/v1'}, 'model_info': {}}]}
        result = profile_config(config, policy)
        self.assertEqual(result['model_list'][0]['model_info']['id'], 'id')
        self.assertEqual(result['model_list'][0]['litellm_params']['max_retries'], 0)
        self.assertIn('allowance_admission.admission', result['litellm_settings']['callbacks'])
        with self.assertRaises(ValueError):
            profile_config({'model_list': []}, policy)
        rows = result['model_list']
        with self.assertRaisesRegex(ValueError, 'every concrete'):
            profile_config({'model_list': rows + [dict(rows[0], model_name='auto', model_info={})]}, policy)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'policy.json'
            path.write_text(json.dumps({'ledger': str(Path(directory) / 'ledger'), 'deployments': {}}))
            with self.assertRaises(ValueError):
                load_policy(path)

    def test_profile_rejects_conflicting_terms_for_one_account(self):
        for terms in ('free', 'unlimited', 'metered'):
            with self.subTest(terms=terms):
                policies = {'chat-id': route('chat', 'shared'),
                            'work-id': route('work', 'shared', terms=terms)}
                config = {'model_list': [
                    {'model_name': alias, 'litellm_params': {
                        'model': 'openai/test', 'api_base': 'http://127.0.0.1:1/v1'}}
                    for alias in ('chat', 'work')]}
                with self.assertRaisesRegex(ValueError, 'terms'):
                    profile_config(config, policies)

    def test_profile_accepts_shared_terms_and_distinct_account_terms(self):
        policies = {'chat-id': route('chat', 'shared'),
                    'work-id': route('work', 'shared'),
                    'free-id': route('free', 'free-pool', terms='free'),
                    'paid-id': route('paid', 'cash', terms='metered')}
        config = {'model_list': [
            {'model_name': alias, 'litellm_params': {
                'model': 'openai/test', 'api_base': 'http://127.0.0.1:1/v1'}}
            for alias in ('chat', 'work', 'free', 'paid')]}
        result = profile_config(config, policies)
        self.assertEqual({row['model_name']: row['model_info']['id']
                          for row in result['model_list']},
                         {'chat': 'chat-id', 'work': 'work-id',
                          'free': 'free-id', 'paid': 'paid-id'})


def route(alias, account, **overrides):
    return dict(alias=alias, account=account, terms='included', units=2,
                max_bytes=1024, max_tokens=20, max_age_seconds=60, evidence='fixture') | overrides


def meter(account, **overrides):
    return dict(account=account, terms='included', units=3, max_age_seconds=60) | overrides


class MultiMeterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = AllowanceLedger(Path(tmp.name) / 'ledger.sqlite')
        self.start = time.time() - 100
        self.end = self.start + 3600
        self.base = 'http://127.0.0.1:1/v1'
        self.enterContext(patch.dict(os.environ, {'OPENCODE_PAID_FALLBACK': '0'}))

    def configure(self, account, terms='included', *, used=0):
        self.ledger.configure(account, terms, limit_units=10, used=used, source='fixture',
                              observed_at=time.time(), reset_at=self.end, remaining_kind='observed')

    def snapshot(self, account, used=0, kind='observed'):
        observed = time.time()
        self.ledger.reconcile(account, period_start=self.start, reset_at=self.end, cutoff=observed,
                              observed_at=observed, source='fixture', limit_units=10, used=used,
                              held=0, remaining_kind=kind)

    def deployment(self, ident):
        return dict(model_name=ident, litellm_params=dict(model='openai/' + ident, api_base=self.base))

    def guard(self, policies, *, bindings=None):
        def lookup(ident):
            row = self.deployment(ident)
            if bindings is not None and ident in bindings:
                row['model_info'] = {'id': ident, 'stack_allowance': bindings[ident]}
            return row
        return AllowanceAdmission(self.ledger, policies, lookup)

    def scoped_guard(self, policies, *, bindings=None):
        def lookup(ident):
            if ident not in policies:
                return None
            alias = policies[ident]['alias']
            row = dict(model_name=alias,
                       litellm_params=dict(model='openai/' + alias, api_base=self.base))
            if bindings is not None and ident in bindings:
                row['model_info'] = {'id': ident, 'stack_allowance': bindings[ident]}
            return row
        return AllowanceAdmission(self.ledger, policies, lookup)

    async def attempt(self, guard, ident, models, *, tokens=10, api_base=None, model=None, headers=None):
        metadata = {'user_api_key_auth': UserAPIKeyAuth(token='fixture', models=models)}
        if headers is not None:
            metadata['headers'] = headers
        kwargs = dict(model_info={'id': ident}, model=model or ident, api_base=api_base or self.base,
                      messages=[{'role': 'user', 'content': 'hello'}], max_tokens=tokens,
                      metadata=metadata)
        return await guard.async_pre_call_deployment_hook(kwargs, SimpleNamespace(value='acompletion'))

    def rows(self):
        with closing(sqlite3.connect(self.ledger.path)) as db:
            return db.execute('SELECT attempt, account, amount FROM reservations ORDER BY account').fetchall()

    def test_rejects_malformed_and_duplicate_meters(self):
        for extra in (None, {}, [None], [meter('')], [meter('a')], [meter('b'), meter('b')],
                      [meter('b', units=True)], [meter('b', units=2**63)], [meter('b', max_age_seconds=0)],
                      [meter('b', terms='unknown')], [meter('b', max_tokens=20)]):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.guard({'chat': route('chat', 'a', additional_meters=extra)})

    def test_rejects_conflicting_terms_for_one_account_across_policies(self):
        conflicts = (
            {'chat': route('chat', 'a'), 'work': route('work', 'a', terms='free')},
            {'chat': route('chat', 'a', additional_meters=[meter('b')]),
             'work': route('work', 'b', terms='unlimited')},
            {'chat': route('chat', 'a', additional_meters=[meter('b')]),
             'work': route('work', 'a', terms='metered')},
        )
        for policies in conflicts:
            with self.subTest(policies=policies), self.assertRaisesRegex(ValueError, 'terms'):
                self.guard(policies)

    async def test_allows_shared_account_meters_and_distinct_account_terms(self):
        for account in ('a', 'b'):
            self.configure(account)
            self.snapshot(account)
        policies = {
            'chat': route('chat', 'a', additional_meters=[meter('b')]),
            'work': route('work', 'a', additional_meters=[meter('b')]),
            'free': route('free', 'c', terms='free'),
            'unlimited': route('unlimited', 'd', terms='unlimited'),
            'paid': route('paid', 'cash', terms='metered'),
        }
        guard = self.guard(policies)
        await self.attempt(guard, 'chat', ['chat'])
        await self.attempt(guard, 'work', ['work'])
        rows = self.rows()
        self.assertEqual(len(rows), 4)
        attempts = {row[0] for row in rows}
        self.assertEqual(len(attempts), 2)
        for attempt_id in attempts:
            self.assertEqual(sorted((account, amount) for ident, account, amount in rows
                                    if ident == attempt_id),
                             [('a', 2), ('b', 3)])

    def test_rejects_mixed_paid_routes_and_paid_peers(self):
        first = route('included', 'a')
        paid = route('paid', 'cash', terms='metered', included=['included'])
        for peer, fallback in ((first | {'additional_meters': [meter('quota')]}, paid),
                               (first, paid | {'additional_meters': [meter('quota')]}),
                               (first, route('paid', 'c', included=['included'],
                                             additional_meters=[meter('cash', terms='metered')]))):
            with self.subTest(peer=peer, fallback=fallback), self.assertRaisesRegex(ValueError, 'cannot mix'):
                self.guard({'included': peer, 'paid': fallback})
        with self.assertRaisesRegex(ValueError, 'invalid included route'):
            self.guard({'included': first | {'additional_meters': [meter('quota', terms='metered')]},
                        'paid': paid | {'additional_meters': [meter('other')]}})

    def test_rejects_multi_meter_with_unsupported_paid_guard(self):
        policies = {'chat': route('chat', 'a', additional_meters=[meter('b')])}
        config = {'model_list': [self.deployment('chat')], 'litellm_settings': {
            'callbacks': ['paid_fallback.fallback_only']}}
        with self.assertRaisesRegex(ValueError, 'does not support'):
            profile_config(config, policies)
        with patch.dict(os.environ, {'OPENCODE_PAID_FALLBACK': '1'}):
            with self.assertRaisesRegex(ValueError, 'does not support'):
                self.guard(policies)

    async def test_empty_list_retains_legacy_manual_observation(self):
        self.configure('a')
        guard = self.guard({'chat': route('chat', 'a', additional_meters=[])})
        await self.attempt(guard, 'chat', ['chat'])
        self.assertEqual(self.rows(), [(None, 'a', 2)])

    async def test_runtime_rejects_primary_only_paid_binding(self):
        for account in ('a', 'b'):
            self.configure(account)
            self.snapshot(account)
        policies = {'chat': route('chat', 'a', additional_meters=[meter('b')])}
        guard = AllowanceAdmission(self.ledger, policies, lambda ident: dict(
            self.deployment(ident), model_info={'stack_allowance': {'account': 'a'}}))
        with self.assertRaises(litellm.BudgetExceededError):
            await self.attempt(guard, 'chat', ['chat'])
        self.assertEqual(self.rows(), [])

    async def test_requires_bounded_snapshots_and_preserves_scope(self):
        accounts = ('a', 'b', 'c')
        for account in accounts:
            self.configure(account)
        guard = self.guard({'chat': route('chat', 'a', additional_meters=[meter('b'), meter('c', units=4)])})
        for account in accounts:
            with self.assertRaises(litellm.BudgetExceededError):
                await self.attempt(guard, 'chat', ['chat'])
            self.assertEqual(self.rows(), [])
            self.snapshot(account)
        for models, base in ((['other'], self.base), (['chat'], 'http://127.0.0.1:2/v1')):
            with self.assertRaises(litellm.BudgetExceededError):
                await self.attempt(guard, 'chat', models, api_base=base)
        self.assertEqual(self.rows(), [])
        result = await self.attempt(guard, 'chat', ['chat'])
        self.assertEqual(result['max_retries'], 0)
        rows = self.rows()
        self.assertTrue(rows[0][0])
        self.assertEqual(rows, [(rows[0][0], 'a', 2), (rows[0][0], 'b', 3), (rows[0][0], 'c', 4)])

    async def test_scoped_key_requires_only_authorized_nonpaid_deployment(self):
        self.configure('sol')
        policies = {'Sol': route('Sol', 'sol', included=['Astra']),
                    'Astra': route('Astra', 'astra')}
        guard = self.guard(policies)
        for ident, models in (('Astra', ['Sol']), ('Sol', ['auto'])):
            with self.subTest(ident=ident, models=models), self.assertRaises(litellm.BudgetExceededError):
                await self.attempt(guard, ident, models)
            self.assertEqual(self.rows(), [])
        await self.attempt(guard, 'Sol', ['Sol'])
        rows = self.rows()
        self.assertEqual([(account, amount) for _, account, amount in rows], [('sol', 2)])
        self.assertIsNone(rows[0][0])

    async def test_actual_alias_scope_covers_lead_adviser_and_auto_only_key(self):
        for account in ('lead', 'adviser', 'auto', 'work'):
            self.configure(account)
        policies = {
            'lead-id': route('sol', 'lead'),
            'adviser-id': route('astra', 'adviser'),
            'auto-id': route('auto', 'auto'),
            'work-id': route('work', 'work'),
        }
        guard = self.scoped_guard(policies)
        # An auto-only key cannot reach a distinct lead or adviser actual alias,
        # even when the request claims a lead or adviser responsibility label.
        for ident, alias, models, label in (
            ('lead-id', 'sol', ['auto'], 'lead'),
            ('lead-id', 'sol', ['auto', 'work'], 'adviser'),
            ('lead-id', 'sol', ['astra'], 'lead'),
            ('adviser-id', 'astra', ['auto', 'work', 'sol'], 'adviser'),
            ('adviser-id', 'astra', ['sol'], 'adviser'),
            ('auto-id', 'auto', ['sol'], 'lead'),
            ('work-id', 'work', ['auto'], 'worker'),
        ):
            with self.subTest(ident=ident, models=models):
                with self.assertRaises(litellm.BudgetExceededError):
                    await self.attempt(guard, ident, models, model=alias,
                                       headers={'x-local-responsibility': label})
                self.assertEqual(self.rows(), [])
        reserved = []
        for ident, alias, account in (('auto-id', 'auto', 'auto'),
                                      ('lead-id', 'sol', 'lead'),
                                      ('adviser-id', 'astra', 'adviser')):
            with self.subTest(allowed=ident):
                result = await self.attempt(guard, ident, [alias], model=alias)
                self.assertEqual(result['max_retries'], 0)
                reserved.append(account)
                self.assertEqual(sorted(row[1:] for row in self.rows()),
                                 sorted((name, 2) for name in reserved))

    async def test_unauthorized_peer_or_fallback_and_actual_binding_denied_without_reservation(self):
        self.enterContext(patch.dict(os.environ, {'OPENCODE_PAID_FALLBACK': '1'}))
        for account, terms, used in (('lead', 'included', 10), ('adviser', 'included', 10),
                                     ('auto', 'included', 10), ('work', 'included', 10),
                                     ('cash', 'metered', 0)):
            self.configure(account, terms, used=used)
        peers = ['lead-id', 'adviser-id', 'auto-id', 'work-id']
        policies = {
            'lead-id': route('sol', 'lead'),
            'adviser-id': route('astra', 'adviser'),
            'auto-id': route('auto', 'auto'),
            'work-id': route('work', 'work'),
            'paid-id': route('cash', 'cash', terms='metered', units=2,
                             included=peers, evidence='synthetic whole-request ceiling'),
        }
        bindings = {'paid-id': policy_binding(policies['paid-id'])}
        guard = self.scoped_guard(policies, bindings=bindings)
        all_models = ['auto', 'work', 'sol', 'astra', 'cash']
        # Missing scoped actual paid alias, including an auto-only key.
        for models in (['auto', 'work', 'sol', 'astra'], ['auto', 'work']):
            with self.subTest(models=models):
                with self.assertRaises(litellm.BudgetExceededError):
                    await self.attempt(guard, 'paid-id', models, model='cash',
                                       headers={'x-local-responsibility': 'lead'})
                self.assertEqual(self.rows(), [])
        # Missing scoped included peer (adviser) must deny the paid fallback.
        with self.assertRaises(litellm.BudgetExceededError):
            await self.attempt(guard, 'paid-id', ['auto', 'work', 'sol', 'cash'], model='cash',
                               headers={'x-local-responsibility': 'adviser'})
        self.assertEqual(self.rows(), [])
        # A peer whose actual deployment alias is not the authorized policy alias denies.
        mismatched = {}
        for ident, policy in policies.items():
            alias = 'wrong' if ident == 'adviser-id' else policy['alias']
            mismatched[ident] = dict(model_name=alias,
                                     litellm_params=dict(model='openai/' + policy['alias'],
                                                         api_base=self.base))
        mismatched['paid-id']['model_info'] = {'id': 'paid-id',
                                               'stack_allowance': bindings['paid-id']}
        with self.assertRaises(litellm.BudgetExceededError):
            await self.attempt(AllowanceAdmission(self.ledger, policies, mismatched.get),
                               'paid-id', all_models, model='cash')
        self.assertEqual(self.rows(), [])
        # Every authorized peer is exhausted, so the metered fallback reserves once.
        result = await self.attempt(guard, 'paid-id', all_models, model='cash')
        self.assertEqual(result['max_retries'], 0)
        self.assertEqual(self.rows(), [(None, 'cash', 2)])

    async def test_policy_alone_does_not_authorize_metered_attempt(self):
        self.configure('included')
        self.configure('cash', terms='metered')
        self.ledger.configure('included', 'included', limit_units=10, used=10,
                              source='fixture', observed_at=time.time(), remaining_kind='observed')
        policies = {'included': route('included', 'included'),
                    'paid': route('paid', 'cash', terms='metered', included=['included'])}
        models = ['included', 'paid']
        bindings = {'paid': policy_binding(policies['paid'])}
        for binding in (None, bindings):
            with self.subTest(bound=binding is not None), self.assertRaisesRegex(
                    litellm.BudgetExceededError, 'opted-in fallback profile'):
                await self.attempt(self.guard(policies, bindings=binding), 'paid', models)
        with patch.dict(os.environ, {'OPENCODE_PAID_FALLBACK': '1'}):
            for binding in (None, {'paid': dict(bindings['paid'], units=1)}):
                with self.subTest(binding=binding), self.assertRaisesRegex(
                        litellm.BudgetExceededError, 'deployment binding'):
                    await self.attempt(self.guard(policies, bindings=binding), 'paid', models)
            self.assertEqual(self.rows(), [])
            await self.attempt(self.guard(policies, bindings=bindings), 'paid', models)
        self.assertEqual(self.rows(), [(None, 'cash', 2)])

    async def test_paid_additional_meter_checks_entire_included_route(self):
        for account in ('a', 'b', 'c', 'cash'):
            self.configure(account, terms='metered' if account == 'cash' else 'included')
            self.snapshot(account)
        policies = {
            'included': route('included', 'a', snapshot_managed=True, additional_meters=[meter('b')]),
            'paid': route('paid', 'c', snapshot_managed=True, included=['included'],
                          additional_meters=[meter('cash', terms='metered')],
                          evidence='synthetic whole-request ceiling'),
        }
        bindings = {ident: policy_binding(p) for ident, p in policies.items()}
        self.snapshot('b', used=9)
        with self.assertRaisesRegex(litellm.BudgetExceededError, 'opted-in fallback profile'):
            await self.attempt(self.guard(policies, bindings=bindings), 'paid', ['included', 'paid'])
        self.assertEqual(self.rows(), [])
        self.snapshot('b')
        self.enterContext(patch.dict(os.environ, {'OPENCODE_PAID_FALLBACK': '1'}))
        guard = self.guard(policies, bindings=bindings)
        with self.assertRaisesRegex(litellm.BudgetExceededError, 'eligible included allowance remains'):
            await self.attempt(guard, 'paid', ['included', 'paid'])  # All included meters fit.
        self.snapshot('b', used=9, kind='estimated')
        with self.assertRaises(litellm.BudgetExceededError):
            await self.attempt(guard, 'paid', ['included', 'paid'])  # Estimates are not exhaustion.
        self.snapshot('b', used=9)
        with self.assertRaises(litellm.BudgetExceededError):
            await self.attempt(guard, 'paid', ['paid'])
        self.assertEqual(self.rows(), [])
        await self.attempt(guard, 'paid', ['included', 'paid'])
        rows = self.rows()
        self.assertTrue(rows[0][0])
        self.assertEqual(rows, [(rows[0][0], 'c', 2), (rows[0][0], 'cash', 3)])


class AllowanceRouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_cap_reset_and_scope(self):
        calls = []
        failures = {}

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append(body['model'])
                if body['model'] in failures:
                    payload = b'{"error":{"message":"fixture unavailable"}}'
                    self.send_response(failures[body['model']])
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if body.get('stream'):
                    chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'model': body['model'],
                             'choices': [{'index': 0, 'delta': {'content': 'OK'}, 'finish_reason': None}]}
                    end = {'id': 'fixture', 'object': 'chat.completion.chunk', 'model': body['model'],
                           'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}
                    payload = ('data: ' + json.dumps(chunk) + '\n\ndata: ' + json.dumps(end) + '\n\ndata: [DONE]\n\n').encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                result = {'id': 'fixture', 'object': 'chat.completion', 'model': body['model'],
                          'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'OK'}, 'finish_reason': 'stop'}]}
                payload = json.dumps(result).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(('127.0.0.1', 0), Provider)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ledger = AllowanceLedger(Path(tmp.name) / 'allowance.sqlite')
        def configure(used=0, reset_at=None, remaining_kind='observed'):
            ledger.configure('shared', 'included', limit_units=10, used=used, reset_at=reset_at,
                             source='fixture', observed_at=time.time(), remaining_kind=remaining_kind)
        configure()
        self.enterContext(patch.dict(os.environ, {'OPENCODE_PAID_FALLBACK': '1'}))
        policies = {'included': route('included', 'shared', units=6),
                    'paid': route('paid', 'cash', terms='metered', units=4, included=['included'],
                                  evidence='synthetic whole-request ceiling')}
        models = [{'model_name': alias, 'model_info': {'id': alias, 'stack_allowance': policy_binding(policy)},
                   'litellm_params': {'model': 'openai/' + alias, 'api_key': 'fixture',
                                      'api_base': f'http://127.0.0.1:{server.server_port}/v1'}}
                  for alias, policy in policies.items()]
        router = litellm.Router(model_list=models, num_retries=0, disable_cooldowns=True)
        def configure_cash(remaining_kind='observed'):
            ledger.configure('cash', 'metered', limit_units=10, source='fixture',
                             observed_at=time.time(), remaining_kind=remaining_kind)
        configure_cash()
        guard = AllowanceAdmission(ledger, policies, router.registry().deployment_dict)
        self.addCleanup(setattr, litellm, 'callbacks', litellm.callbacks)
        litellm.callbacks = [guard]
        auth = UserAPIKeyAuth(token='fixture-token', models=['included', 'paid'])
        async def request(model, auth=auth):
            return await router.acompletion(model=model, messages=[{'role': 'user', 'content': 'hello'}],
                                            max_tokens=10, metadata={'user_api_key_auth': auth})
        with self.assertRaises(Exception):
            await request('paid')
        self.assertEqual(calls, [])
        for kind in ('estimated', 'unknown'):
            with self.subTest(pool='included', kind=kind):
                configure(used=10, remaining_kind=kind)
                with self.assertRaisesRegex(Exception, 'Account allowance admission denied'):
                    await request('paid')
        configure(used=10)
        for kind in ('estimated', 'unknown'):
            with self.subTest(pool='paid', kind=kind):
                configure_cash(remaining_kind=kind)
                with self.assertRaisesRegex(Exception, 'Account allowance admission denied'):
                    await request('paid')
        configure_cash()
        with self.assertRaisesRegex(Exception, 'Account allowance admission denied'):
            await request('paid', UserAPIKeyAuth(token='fixture-token', models=['paid']))
        self.assertEqual(calls, [])
        self.assertEqual(ledger.status('cash')['used'], 0)
        configure()
        results = await asyncio.gather(request('included'), request('included'), return_exceptions=True)
        self.assertEqual(sum(not isinstance(r, Exception) for r in results), 1)
        self.assertEqual(calls, ['included'])
        await request('paid')
        self.assertEqual(calls, ['included', 'paid'])
        with self.assertRaises(Exception):
            await request('paid', UserAPIKeyAuth(token='fixture-token', models=['included']))
        self.assertEqual(len(calls), 2)
        # A provider reset is never inferred. Reconciliation precedes a fresh observation.
        with ledger._connect() as db:
            hold = db.execute("SELECT id FROM reservations WHERE account='shared'").fetchone()[0]
        ledger.settle(hold, 6)
        configure(reset_at=time.time() - 1)
        with self.assertRaises(Exception):
            await request('included')
        configure(reset_at=time.time() + 60)
        await request('included')
        self.assertEqual(calls, ['included', 'paid', 'included'])
        with ledger._connect() as db:
            hold = db.execute("SELECT id FROM reservations WHERE account='shared' AND state='held'").fetchone()[0]
        ledger.settle(hold, 0)
        stream = await router.acompletion(model='included', messages=[{'role': 'user', 'content': 'hello'}],
                                          max_tokens=10, stream=True, metadata={'user_api_key_auth': auth})
        chunks = [chunk async for chunk in stream]
        self.assertTrue(any(chunk.choices[0].delta.content == 'OK' for chunk in chunks if chunk.choices))
        self.assertEqual(calls.count('included'), 3)
        with ledger._connect() as db:
            hold = db.execute("SELECT id FROM reservations WHERE account='shared' AND state='held'").fetchone()[0]
        ledger.settle(hold, 0)
        interrupted = await router.acompletion(model='included', messages=[{'role': 'user', 'content': 'hello'}],
                                               max_tokens=10, stream=True, metadata={'user_api_key_auth': auth})
        await interrupted.__anext__()
        await interrupted.aclose()
        self.assertEqual(ledger.status('shared')['used'], 6)
        with ledger._connect() as db:
            hold = db.execute("SELECT id FROM reservations WHERE account='shared' AND state='held'").fetchone()[0]
        ledger.settle(hold, 0)
        failures['included'] = 503
        with self.assertRaises(litellm.ServiceUnavailableError):
            await request('included')
        self.assertEqual(calls.count('included'), 5, 'provider retries must not bypass a new hold')
        with ledger._connect() as db:
            hold = db.execute("SELECT id FROM reservations WHERE account='shared' AND state='held'").fetchone()[0]
        ledger.settle(hold, 0)
        failures['included'] = 429
        with self.assertRaises(litellm.RateLimitError):
            await request('included')
        self.assertEqual(calls.count('included'), 6, 'the non-429 failure must not invalidate the balance')
        # The hold alone would make the peer look exhausted; the 429 instead
        # requires new evidence before admitting either route.
        for alias in ('included', 'paid'):
            with self.assertRaisesRegex(Exception, 'newer balance after quota denial'):
                await request(alias)
        self.assertEqual(calls.count('included'), 6)
        self.assertEqual(calls.count('paid'), 1)
