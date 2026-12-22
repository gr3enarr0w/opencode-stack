import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from provider_profiles import generate, configure_auto


class ProviderProfilesTest(unittest.TestCase):
    def setUp(self):
        self.profiles = [
            {'id': 'alpha', 'connected': True, 'operator': 'operator', 'account': 'account', 'endpoint': 'https://api.alpha.com/v1', 'api_key_env': 'ALPHA', 'paid': True},
            {'id': 'beta', 'connected': True, 'operator': 'operator', 'account': 'account', 'endpoint': 'https://api.beta.com/v1', 'api_key_env': 'BETA', 'paid': True},
        ]
        self.routes = [
            {'alias': 'work', 'profile': 'alpha', 'model': 'openai/shared', 'effort': 'high', 'capabilities': {'image': True, 'tools': True}, 'fallbacks': ['backup']},
            {'alias': 'backup', 'profile': 'beta', 'model': 'openai/shared', 'effort': 'low', 'capabilities': {'image': True, 'tools': True}},
        ]
        self.env = {'ALPHA': 'secret-a', 'BETA': 'secret-b'}

    def test_keyless_openai_loopback_does_not_inherit_ambient_credentials(self):
        for host in ('localhost', '127.0.0.1', '[::1]'):
            profile = dict(self.profiles[0], endpoint=f'http://{host}:11434/v1', paid=False)
            del profile['api_key_env']
            route = dict(self.routes[0], alias='local', fallbacks=[])
            config, _ = generate([profile], [route], {'text': ['local']},
                                 {'OPENAI_API_KEY': 'ambient'}, allow_paid=False)
            for model in config['model_list']:
                self.assertEqual(model['litellm_params'].get('api_key'), 'local-no-auth')
            native, _ = generate([profile], [dict(route, model='ollama/local')], environ={})
            self.assertNotIn('api_key', native['model_list'][0]['litellm_params'])

    def test_accounts_helpers_and_fallbacks(self):
        gateway, client = generate(self.profiles, self.routes, {'text': ['work', 'backup'], 'image': ['backup', 'work']}, self.env)
        self.assertEqual([m['model_name'] for m in gateway['model_list']], ['work', 'backup', 'text-helper', 'image-helper', 'auto'])
        self.assertEqual(gateway['model_list'][0]['litellm_params']['reasoning_effort'], 'high')
        self.assertEqual(gateway['model_list'][1]['litellm_params']['api_key'], 'os.environ/BETA')
        self.assertEqual(gateway['model_list'][1]['litellm_params']['api_base'], 'https://api.beta.com/v1')
        self.assertIn({'image-helper': ['work']}, gateway['router_settings']['fallbacks'])
        self.assertEqual(client['agents']['image-helper']['model'], 'local-gateway/image-helper')
        self.assertNotIn('secret-a', str(gateway))

    def test_alternate_combination_and_removal(self):
        profiles = [dict(self.profiles[0], id='gamma', endpoint='https://gamma.io/api'), dict(self.profiles[1], id='delta', endpoint='https://delta.io/v1')]
        routes = [dict(self.routes[0], profile='gamma', model='anthropic/primary'),
                  dict(self.routes[1], profile='delta', model='gemini/secondary')]
        alternate, alternate_client = generate(profiles, routes, environ=self.env)
        self.assertEqual(alternate_client['model'], 'local-gateway/auto')
        self.assertEqual([row['litellm_params']['model'] for row in alternate['model_list'][:2]],
                         ['anthropic/primary', 'gemini/secondary'])
        profiles[1]['connected'] = False
        routes[1]['enabled'] = False
        routes[0]['fallbacks'] = []
        gateway, client = generate(profiles, routes, {'text': ['work']}, self.env)
        self.assertEqual([x['model_name'] for x in gateway['model_list']], ['work', 'text-helper', 'auto'])
        self.assertNotIn('backup', client['providers']['local-gateway']['models'])
        with self.assertRaises(ValueError):
            generate(profiles, routes, {'text': ['backup']}, self.env)

    def test_cli_two_combinations_and_disconnected_account(self):
        for models in (('openai/first', 'openai/second'),
                       ('anthropic/first', 'gemini/second')):
            with self.subTest(models=models), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                profiles = [dict(profile, endpoint=f'http://127.0.0.1:{11434 + i}/v1', paid=False)
                            for i, profile in enumerate(self.profiles)]
                for profile in profiles:
                    del profile['api_key_env']
                routes = [dict(route, model=model, fallbacks=[])
                          for route, model in zip(self.routes, models)]
                for disconnected in (False, True):
                    profiles[1]['connected'] = not disconnected
                    routes[1]['enabled'] = not disconnected
                    source = root / 'profile.json'
                    source.write_text(json.dumps({'profiles': profiles, 'routes': routes}))
                    output = root / str(disconnected)
                    result = subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('provider_profiles.py')),
                                             str(source), str(output), '--no-paid'], capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    gateway = json.loads((output / 'litellm.json').read_text())
                    client = json.loads((output / 'opencode.json').read_text())
                    self.assertEqual(client['model'], 'local-gateway/auto')
                    self.assertEqual(client['providers']['local-gateway']['models']['auto']['name'], 'Auto')
                    deployments = {row['model_name']: row['litellm_params']['model']
                                   for row in gateway['model_list']}
                    self.assertEqual(deployments['work'], models[0])
                    self.assertEqual(deployments['auto'], models[0])
                    self.assertEqual('backup' in deployments, not disconnected)
                    self.assertEqual('backup' in client['providers']['local-gateway']['models'], not disconnected)
                    if not disconnected:
                        self.assertEqual(deployments['backup'], models[1])

    def test_stable_work_entry_point(self):
        for routes in (list(reversed(self.routes)), [dict(self.routes[0], alias='fast'), self.routes[1]]):
            gateway, client = generate(self.profiles, routes, environ=self.env)
            self.assertEqual(client['model'], 'local-gateway/auto')
            work, = [m for m in gateway['model_list'] if m['model_name'] == 'work']
            self.assertEqual(work['litellm_params']['api_key'], 'os.environ/ALPHA')
            self.assertIn({'work': ['backup']}, gateway['router_settings']['fallbacks'])

    def test_local_only(self):
        profiles = [{'id': 'local', 'connected': True, 'operator': 'operator', 'account': 'account', 'endpoint': 'http://127.0.0.1:11434/v1'}]
        routes = [{'alias': 'local', 'profile': 'local', 'model': 'openai/local'}]
        gateway, _ = generate(profiles, routes, {'text': ['local']}, {}, allow_paid=False)
        self.assertEqual(gateway['model_list'][0]['litellm_params']['api_key'], 'local-no-auth')
        self.assertEqual(gateway['general_settings']['master_key'], 'os.environ/LITELLM_MASTER_KEY')
        with self.assertRaises(ValueError):
            generate(profiles, routes, {'image': ['local']}, {})

    def test_no_paid_requires_explicit_remote_status(self):
        routes = [dict(self.routes[0], fallbacks=[])]
        with self.assertRaises(ValueError):
            generate(self.profiles, routes, environ=self.env, allow_paid=False)
        profile = dict(self.profiles[0])
        del profile['paid']
        with self.assertRaises(ValueError):
            generate([profile], routes, environ=self.env, allow_paid=False)
        generate([dict(profile, paid=False)], routes, environ=self.env, allow_paid=False)

    def test_cli_preserves_existing_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            output_directory = Path(directory)
            profile = output_directory / 'profile.json'
            profile.write_text(json.dumps({
                'profiles': [{'id': 'local', 'connected': True, 'operator': 'local',
                              'account': 'personal', 'endpoint': 'http://127.0.0.1:11434/v1'}],
                'routes': [{'alias': 'work', 'profile': 'local', 'model': 'openai/local'}],
            }))
            client = output_directory / 'opencode.json'
            client.write_text('existing client config')
            command = [sys.executable, '-B', str(Path(__file__).with_name('provider_profiles.py')),
                       str(profile), str(output_directory), '--no-paid']
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('FileExistsError', result.stderr)
            self.assertEqual(client.read_text(), 'existing client config')
            self.assertFalse((output_directory / 'litellm.json').exists())

    def test_dynamic_auto_and_validation(self):
        local = {'id': 'local', 'connected': True, 'operator': 'local', 'account': 'local',
                 'endpoint': 'http://127.0.0.1:11434/v1'}
        routes = [{'alias': 'backend', 'profile': 'local', 'model': 'openai/backend'},
                  {'alias': 'classifier', 'profile': 'local', 'model': 'strands_decider/local'},
                  {'alias': 'second', 'profile': 'local', 'model': 'openai/second'}]
        tiers = {tier: ['backend', 'second'] for tier in ('SIMPLE', 'MEDIUM', 'COMPLEX', 'REASONING')}
        routing = {'tiers': tiers, 'classifier': 'classifier', 'default': 'backend'}
        gateway, client = generate([local], routes, environ={}, routing=routing)
        self.assertEqual(client['model'], 'local-gateway/auto')
        model = next(m for m in gateway['model_list'] if m['model_name'] == 'auto')
        self.assertEqual(model['litellm_params']['model'], 'auto_router/complexity_router')
        self.assertFalse(any(m['model_name'] == 'work' for m in gateway['model_list']))
        self.assertEqual(gateway['router_settings']['model_group_alias']['work'], 'auto')
        for invalid in (dict(routing, classifier='missing'), dict(routing, default='missing'),
                        dict(routing, tiers={'SIMPLE': ['backend']})):
            with self.assertRaises(ValueError):
                generate([local], routes, environ={}, routing=invalid)
        with self.assertRaises(ValueError):
            configure_auto({'model_list': [{'model_name': 'work'}]}, tiers, 'classifier', 'backend')

    def test_cli_dynamic_routing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / 'input.json'
            profile.write_text(json.dumps({'profiles': [{'id': 'local', 'connected': True,
                'operator': 'local', 'account': 'local', 'endpoint': 'http://127.0.0.1:11434/v1'}],
                'routes': [{'alias': 'backend', 'profile': 'local', 'model': 'openai/backend'},
                           {'alias': 'classifier', 'profile': 'local', 'model': 'strands_decider/local'},
                  {'alias': 'second', 'profile': 'local', 'model': 'openai/second'}],
                'routing': {'tiers': {tier: ['backend', 'second'] for tier in ('SIMPLE', 'MEDIUM', 'COMPLEX', 'REASONING')},
                            'classifier': 'classifier', 'default': 'backend'}}))
            result = subprocess.run([sys.executable, str(Path(__file__).with_name('provider_profiles.py')),
                                     str(profile), str(root / 'out'), '--no-paid'], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            config = json.loads((root / 'out' / 'litellm.json').read_text())
            self.assertTrue(any(m['model_name'] == 'auto' and m['litellm_params']['model'] ==
                                'auto_router/complexity_router' for m in config['model_list']))

    def test_preflight_rejects_invalid_configuration(self):
        cases = []
        p = copy.deepcopy(self.profiles); p[0]['endpoint'] = 'https://work.example.invalid/v1'; cases.append((p, self.routes, self.env))
        p = copy.deepcopy(self.profiles); p[0]['connected'] = False; cases.append((p, self.routes, self.env))
        p = copy.deepcopy(self.profiles); del p[0]['api_key_env']; cases.append((p, self.routes, self.env))
        cases.append((self.profiles, self.routes, {'ALPHA': 'YOUR_API_KEY', 'BETA': 'ok'}))
        r = copy.deepcopy(self.routes); r[1]['capabilities']['image'] = False; cases.append((self.profiles, r, self.env))
        r = copy.deepcopy(self.routes); r[1]['enabled'] = False; cases.append((self.profiles, r, self.env))
        r = copy.deepcopy(self.routes); r[1]['fallbacks'] = ['work']; cases.append((self.profiles, r, self.env))
        p = copy.deepcopy(self.profiles); p[0]['endpoint'] += '?api_key=secret'; cases.append((p, self.routes, self.env))
        r = copy.deepcopy(self.routes); r[1]['capabilities']['tools'] = False; cases.append((self.profiles, r, self.env))
        for profiles, routes, env in cases:
            with self.subTest(profiles=profiles, routes=routes), self.assertRaises(ValueError):
                generate(profiles, routes, environ=env)


if __name__ == '__main__':
    unittest.main()
