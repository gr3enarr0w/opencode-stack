import asyncio
import json
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import litellm
from litellm.proxy._types import UserAPIKeyAuth

from account_allowance import AllowanceLedger
from allowance_admission import AllowanceAdmission, load_policy, profile_config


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


class AllowanceRouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_cap_reset_and_scope(self):
        calls = []
        failures = set()

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append(body['model'])
                if body['model'] in failures:
                    payload = b'{"error":{"message":"fixture unavailable"}}'
                    self.send_response(503)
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
        models = [{'model_name': alias, 'model_info': {'id': alias},
                   'litellm_params': {'model': 'openai/' + alias, 'api_key': 'fixture',
                                      'api_base': f'http://127.0.0.1:{server.server_port}/v1'}}
                  for alias in ('included', 'paid')]
        router = litellm.Router(model_list=models, num_retries=0, disable_cooldowns=True)
        policies = {'included': dict(alias='included', account='shared', terms='included', units=6,
                                     max_bytes=1024, max_tokens=20, max_age_seconds=60, evidence='fixture verified'),
                    'paid': dict(alias='paid', account='cash', terms='metered', units=4,
                                 max_bytes=1024, max_tokens=20, max_age_seconds=60, evidence='fixture verified', included=['included'])}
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
        failures.add('included')
        with self.assertRaises(Exception):
            await request('included')
        self.assertEqual(calls.count('included'), 5, 'provider retries must not bypass a new hold')
