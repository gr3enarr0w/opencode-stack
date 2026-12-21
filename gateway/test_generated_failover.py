"""Exercise generated routes through LiteLLM with local synthetic providers."""
import os
os.environ['LITELLM_LOCAL_MODEL_COST_MAP'] = 'True'
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import unittest

import litellm
from provider_profiles import generate


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        self.server.calls += 1
        if self.server.fail:
            self.send_response(503)
            self.end_headers()
            return
        body = json.dumps({'id': 'fixture', 'object': 'chat.completion', 'created': 1,
                           'model': 'fixture', 'choices': [{'index': 0, 'finish_reason': 'stop',
                           'message': {'role': 'assistant', 'content': 'backup response'}}]}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class GeneratedFailoverTest(unittest.TestCase):
    def test_generated_failover_and_removed_account(self):
        servers = [ThreadingHTTPServer(('127.0.0.1', 0), Provider) for _ in range(2)]
        for index, server in enumerate(servers):
            server.calls, server.fail = 0, index == 0
            Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        profiles = [{'id': str(i), 'connected': True, 'operator': 'fixture', 'account': str(i),
                     'endpoint': f'http://127.0.0.1:{server.server_port}/v1'}
                    for i, server in enumerate(servers)]
        routes = [{'alias': 'work', 'profile': '0', 'model': 'openai/first', 'fallbacks': ['backup']},
                  {'alias': 'backup', 'profile': '1', 'model': 'openai/second'}]
        config, _ = generate(profiles, routes, environ={})
        router = litellm.Router(model_list=config['model_list'], num_retries=0, disable_cooldowns=True,
                                fallbacks=config['router_settings']['fallbacks'], timeout=3)
        for alias in ('auto', 'work'):
            with self.subTest(alias=alias):
                before = [server.calls for server in servers]
                response = router.completion(model=alias, messages=[{'role': 'user', 'content': 'fixture'}])
                self.assertEqual(response.choices[0].message.content, 'backup response')
                self.assertEqual([server.calls for server in servers], [x + 1 for x in before])
        profiles[1]['connected'] = False
        routes[1]['enabled'] = False
        routes[0]['fallbacks'] = []
        regenerated, client = generate(profiles, routes, environ={})
        self.assertNotIn('backup', [item['model_name'] for item in regenerated['model_list']])
        self.assertNotIn('backup', client['providers']['local-gateway']['models'])
        router = litellm.Router(model_list=regenerated['model_list'], num_retries=0, disable_cooldowns=True,
                                fallbacks=regenerated['router_settings']['fallbacks'], timeout=3)
        for alias in ('auto', 'work'):
            with self.subTest(alias=alias):
                before = [server.calls for server in servers]
                with self.assertRaises(litellm.ServiceUnavailableError):
                    router.completion(model=alias, messages=[{'role': 'user', 'content': 'fixture'}])
                self.assertEqual([server.calls for server in servers], [before[0] + 1, before[1]])
