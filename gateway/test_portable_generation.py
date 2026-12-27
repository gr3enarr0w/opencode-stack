"""Generate portable profiles for distinct provider sets, removal and local-only use."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

GENERATOR = Path(__file__).with_name('provider_profiles.py')
PORTABLE_FILES = ('provider_profiles.py', 'mcp_profile.py', 'subscription_routes.py', 'context_budget.py')
TRACKED_MARKERS = ('ENMAAS_KEY', 'enmaas-', 'paid_admission', 'work_routing', 'attachment_routing',
                   'work-simple-muse', 'work-complex-glm-max', 'work-simple-luna',
                   'max_budget', 'monthly_limit', '285000000')


class PortableGenerationTest(unittest.TestCase):
    def generate_cli(self, data, environ, *flags):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in PORTABLE_FILES:
                shutil.copy2(GENERATOR.with_name(name), root / name)
            source = root / 'private-profile.json'
            source.write_text(json.dumps(data))
            output = root / 'generated'
            result = subprocess.run(
                [sys.executable, '-B', str(root / 'provider_profiles.py'), str(source), str(output), *flags],
                cwd=root, env=environ, capture_output=True, text=True, timeout=20)
            written = sorted(path.name for path in output.iterdir()) if output.exists() else []
            if result.returncode != 0:
                return result, written, None
            gateway_text = (output / 'litellm.json').read_text()
            client_text = (output / 'opencode.json').read_text()
            return result, written, {
                'gateway_text': gateway_text, 'client_text': client_text,
                'gateway': json.loads(gateway_text), 'client': json.loads(client_text)}

    def assert_portable(self, output, secrets=(), identities=(), lead_policy=False):
        combined = output['gateway_text'] + output['client_text']
        if lead_policy:
            combined = combined.replace('work_routing.task_meter', '')
        for text in (*secrets, *TRACKED_MARKERS):
            self.assertNotIn(text, combined)
        self.assertNotRegex(combined, r'(?<![\w.])285(?:\.0+)?(?![\w.])')
        for identity in identities:
            self.assertNotIn(identity, combined)
        self.assertEqual(output['client']['model'], 'local-gateway/auto')
        self.assertEqual(output['client']['default_agent'], 'orchestrator')
        orchestrator = output['client']['agents']['orchestrator']
        self.assertEqual(orchestrator['mode'], 'primary')
        callbacks = output['gateway'].get('litellm_settings', {}).get('callbacks', [])
        if not lead_policy:
            self.assertNotIn('model', orchestrator)
            self.assertNotIn('work_routing.task_meter', callbacks)
        self.assertNotIn('permissions', orchestrator)
        self.assertEqual(set(output['client']['providers']), {'local-gateway'})
        settings = output['client']['providers']['local-gateway']['settings']
        self.assertEqual(settings, {'baseURL': 'http://127.0.0.1:4412/v1',
                                    'apiKey': '{env:OPENCODE_GATEWAY_KEY}'})

    def assert_client_boundary(self, output, data):
        client_text = output['client_text']
        for profile in data['profiles']:
            self.assertNotIn(profile['endpoint'], client_text)
            if profile.get('api_key_env'):
                self.assertNotIn(profile['api_key_env'], client_text)
        for route in data['routes']:
            self.assertNotIn(route['model'], client_text)

    def test_two_unrelated_provider_combinations(self):
        shared = 'openai/shared-model'
        combinations = [
            (
                'same model on two accounts',
                {'profiles': [
                    {'id': 'first-account', 'connected': True, 'paid': False,
                     'operator': 'operator-north', 'account': 'account-alpha',
                     'endpoint': 'https://api.vendor-north.com/v1',
                     'api_key_env': 'PORTABLE_NORTH_KEY'},
                    {'id': 'second-account', 'connected': True, 'paid': False,
                     'operator': 'operator-south', 'account': 'account-beta',
                     'endpoint': 'https://api.vendor-south.com/v1',
                     'api_key_env': 'PORTABLE_SOUTH_KEY'}],
                 'routes': [
                    {'alias': 'primary', 'profile': 'first-account', 'model': shared,
                     'effort': 'high', 'name': 'Primary route',
                     'capabilities': {'image': False, 'tools': True},
                     'fallbacks': ['secondary']},
                    {'alias': 'secondary', 'profile': 'second-account', 'model': shared,
                     'effort': 'low', 'name': 'Secondary route',
                     'capabilities': {'image': False, 'tools': True}}],
                 'helpers': {'text': ['primary', 'secondary']}},
                {'PORTABLE_NORTH_KEY': 'fixture-north-secret',
                 'PORTABLE_SOUTH_KEY': 'fixture-south-secret',
                 'OPENAI_API_KEY': 'fixture-ambient-secret'}),
            (
                'different provider adapters and capabilities',
                {'profiles': [
                    {'id': 'chat-account', 'connected': True, 'paid': False,
                     'operator': 'operator-east', 'account': 'account-gamma',
                     'endpoint': 'https://api.vendor-east.com/v1',
                     'api_key_env': 'PORTABLE_EAST_KEY'},
                    {'id': 'vision-account', 'connected': True, 'paid': False,
                     'operator': 'operator-west', 'account': 'account-delta',
                     'endpoint': 'https://api.vendor-west.com/v1',
                     'api_key_env': 'PORTABLE_WEST_KEY'}],
                 'routes': [
                    {'alias': 'chat', 'profile': 'chat-account', 'model': 'anthropic/claude-fixture',
                     'capabilities': {'image': True, 'tools': False},
                     'fallbacks': ['vision']},
                    {'alias': 'vision', 'profile': 'vision-account', 'model': 'gemini/gemini-fixture',
                     'capabilities': {'image': True, 'tools': True}}],
                 'helpers': {'image': ['chat', 'vision']}},
                {'PORTABLE_EAST_KEY': 'fixture-east-secret',
                 'PORTABLE_WEST_KEY': 'fixture-west-secret',
                 'OPENAI_API_KEY': 'fixture-ambient-secret'}),
        ]
        for label, data, environ in combinations:
            with self.subTest(combination=label):
                result, written, output = self.generate_cli(data, environ, '--no-paid', '--recovery')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(written, ['litellm.json', 'opencode.json'])
                identities = [value for profile in data['profiles']
                              for value in (profile['operator'], profile['account'])]
                self.assert_portable(output, tuple(environ.values()), identities)
                self.assert_client_boundary(output, data)
                gateway, client = output['gateway'], output['client']
                deployments = {row['model_name']: row for row in gateway['model_list']}
                models = client['providers']['local-gateway']['models']
                if label == 'same model on two accounts':
                    primary, secondary = deployments['primary'], deployments['secondary']
                    self.assertEqual(primary['litellm_params'], {
                        'model': shared, 'api_base': 'https://api.vendor-north.com/v1',
                        'api_key': 'os.environ/PORTABLE_NORTH_KEY', 'reasoning_effort': 'high'})
                    self.assertEqual(secondary['litellm_params'], {
                        'model': shared, 'api_base': 'https://api.vendor-south.com/v1',
                        'api_key': 'os.environ/PORTABLE_SOUTH_KEY', 'reasoning_effort': 'low'})
                    self.assertNotEqual(primary['model_info']['id'], secondary['model_info']['id'])
                    self.assertIn({'primary': ['secondary']}, gateway['router_settings']['fallbacks'])
                    self.assertIn({'text-helper': ['secondary']}, gateway['router_settings']['fallbacks'])
                    for alias in ('primary', 'secondary', 'auto', 'work'):
                        self.assertEqual(models[alias]['capabilities'],
                                         {'tools': True, 'input': ['text'], 'output': ['text']})
                    self.assertEqual(models['primary']['name'], 'Primary route')
                    self.assertEqual({
                        row['model_name']: row['litellm_params']['reasoning_effort']
                        for row in gateway['model_list'] if row['model_name'] in ('primary', 'secondary')
                    }, {'primary': 'high', 'secondary': 'low'})
                else:
                    chat, vision = deployments['chat'], deployments['vision']
                    self.assertEqual(chat['litellm_params']['model'], 'anthropic/claude-fixture')
                    self.assertEqual(vision['litellm_params']['model'], 'gemini/gemini-fixture')
                    self.assertEqual(chat['litellm_params']['api_base'], 'https://api.vendor-east.com/v1')
                    self.assertEqual(vision['litellm_params']['api_base'], 'https://api.vendor-west.com/v1')
                    self.assertNotEqual(chat['model_info']['id'], vision['model_info']['id'])
                    self.assertIn({'chat': ['vision']}, gateway['router_settings']['fallbacks'])
                    self.assertIn({'image-helper': ['vision']}, gateway['router_settings']['fallbacks'])
                    self.assertEqual(models['chat']['capabilities'],
                                     {'tools': False, 'input': ['text', 'image'], 'output': ['text']})
                    self.assertEqual(models['vision']['capabilities'],
                                     {'tools': True, 'input': ['text', 'image'], 'output': ['text']})
                    self.assertEqual(client['agents']['image-helper']['model'], 'local-gateway/image-helper')
                    self.assertTrue(chat['model_info']['supports_vision'])
                    self.assertTrue(vision['model_info']['supports_vision'])

    def test_cli_lead_policy_uses_real_aliases_and_managed_agents(self):
        limit = {'context': 256000, 'input': 256000, 'output': 32000}
        data = {
            'profiles': [{'id': 'local', 'connected': True, 'operator': 'operator-local',
                          'account': 'account-local',
                          'endpoint': 'http://127.0.0.1:11434/v1'}],
            'routes': [
                {'alias': 'sol', 'profile': 'local', 'model': 'openai/gpt-6.2-sol',
                 'effort': 'medium',
                 'capabilities': {'tools': True, 'reasoning': 'effort',
                                  'efforts': ['low', 'medium', 'high'], 'limit': dict(limit)}},
                {'alias': 'astra', 'profile': 'local', 'model': 'openai/gpt-6.3-astra',
                 'capabilities': {'tools': True,
                                  'limit': dict(limit)}},
            ],
            'lead_policy': {'scoped_models': ['auto', 'work', 'sol', 'astra']},
        }
        env = {'OPENAI_API_KEY': 'fixture-ambient-secret'}
        result, written, output = self.generate_cli(data, env, '--no-paid')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(written, ['litellm.json', 'opencode.json'])
        self.assert_portable(output, tuple(env.values()), ('operator-local', 'account-local'),
                             lead_policy=True)
        self.assert_client_boundary(output, data)
        gateway, client = output['gateway'], output['client']
        self.assertEqual(client['agents']['orchestrator']['model'], 'local-gateway/sol')
        self.assertIn('work_routing.task_meter',
                      gateway['litellm_settings']['callbacks'])
        self.assertEqual(client['plugins'], [{
            'package': './plugins/local-routing',
            'options': {'routingSignals': True, 'leadModel': 'local-gateway/sol',
                        'adviserModel': 'local-gateway/astra'},
        }])
        self.assertEqual(client['agents']['general'], {'model': 'local-gateway/auto'})
        self.assertEqual(client['agents']['explore'], {'model': 'local-gateway/auto'})
        self.assertEqual([row['model_name'] for row in gateway['model_list']],
                         ['sol', 'astra', 'work', 'auto'])
        self.assertEqual(set(client['providers']['local-gateway']['models']),
                         {'sol', 'astra', 'work', 'auto'})

        bad = copy.deepcopy(data)
        bad['lead_policy'] = {'scoped_models': ['auto', '*']}
        result, written, output = self.generate_cli(bad, env, '--no-paid')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('wildcard', result.stderr)
        self.assertEqual(written, [])
        self.assertIsNone(output)

    def test_cli_account_removal_rejects_stale_references(self):
        base_profiles = [
            {'id': 'local', 'connected': True, 'operator': 'operator-local',
             'account': 'account-local', 'endpoint': 'http://127.0.0.1:11434/v1'},
            {'id': 'keep', 'connected': True, 'paid': False, 'operator': 'operator-keep',
             'account': 'account-keep', 'endpoint': 'https://api.vendor-keep.com/v1',
             'api_key_env': 'PORTABLE_KEEP_KEY'},
            {'id': 'drop', 'connected': True, 'paid': False, 'operator': 'operator-drop',
             'account': 'account-drop', 'endpoint': 'https://api.vendor-drop.com/v1',
             'api_key_env': 'PORTABLE_DROP_KEY'},
        ]
        base_routes = [
            {'alias': 'primary', 'profile': 'keep', 'model': 'openai/keep-model',
             'fallbacks': ['backup'], 'capabilities': {'tools': True}},
            {'alias': 'backup', 'profile': 'drop', 'model': 'openai/drop-model',
             'capabilities': {'tools': True}},
            {'alias': 'local', 'profile': 'local', 'model': 'openai/local-model',
             'capabilities': {'tools': True}},
        ]
        env = {'PORTABLE_KEEP_KEY': 'fixture-keep-secret',
               'PORTABLE_DROP_KEY': 'fixture-drop-secret',
               'OPENAI_API_KEY': 'fixture-ambient-secret'}
        identities = tuple(value for profile in base_profiles
                           for value in (profile['operator'], profile['account']))
        initial = {'profiles': base_profiles, 'routes': base_routes,
                   'helpers': {'text': ['primary', 'backup']}}
        result, written, output = self.generate_cli(initial, env, '--no-paid', '--recovery')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(written, ['litellm.json', 'opencode.json'])
        self.assert_portable(output, tuple(env.values()), identities)
        self.assert_client_boundary(output, initial)
        gateway = output['gateway']
        self.assertEqual([row['model_name'] for row in gateway['model_list']],
                         ['primary', 'backup', 'local', 'text-helper', 'work', 'auto'])
        self.assertIn({'primary': ['backup']}, gateway['router_settings']['fallbacks'])
        self.assertEqual(gateway['litellm_settings']['callbacks'], ['account_recovery.guard'])
        before_ids = {row['model_name']: row['model_info'].get('id') for row in gateway['model_list']}
        self.assertTrue(before_ids['primary'] and before_ids['backup'])
        self.assertNotEqual(before_ids['primary'], before_ids['backup'])
        self.assertIsNone(before_ids['local'])

        removed = copy.deepcopy(initial)
        removed['profiles'][2]['connected'] = False
        removed['routes'][1]['enabled'] = False
        removed['routes'][0]['fallbacks'] = []
        removed['helpers']['text'] = ['primary']
        reduced_env = {'PORTABLE_KEEP_KEY': 'fixture-keep-secret',
                       'OPENAI_API_KEY': 'fixture-ambient-secret'}
        result, written, output = self.generate_cli(removed, reduced_env, '--no-paid', '--recovery')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(written, ['litellm.json', 'opencode.json'])
        self.assert_portable(output, tuple(reduced_env.values()), identities)
        self.assert_client_boundary(output, removed)
        gateway, client = output['gateway'], output['client']
        self.assertEqual([row['model_name'] for row in gateway['model_list']],
                         ['primary', 'local', 'text-helper', 'work', 'auto'])
        self.assertEqual(set(client['providers']['local-gateway']['models']),
                         {'primary', 'local', 'text-helper', 'work', 'auto'})
        deployments = {row['model_name']: row for row in gateway['model_list']}
        self.assertEqual(deployments['primary']['litellm_params'], {
            'model': 'openai/keep-model', 'api_base': 'https://api.vendor-keep.com/v1',
            'api_key': 'os.environ/PORTABLE_KEEP_KEY'})
        self.assertEqual(deployments['local']['litellm_params'], {
            'model': 'openai/local-model', 'api_base': 'http://127.0.0.1:11434/v1',
            'api_key': 'local-no-auth'})
        self.assertEqual(gateway['router_settings']['fallbacks'], [])
        self.assertEqual(gateway['litellm_settings']['callbacks'], ['account_recovery.guard'])
        self.assertIsNone(deployments['local']['model_info'].get('id'))
        removed_text = output['gateway_text'] + output['client_text']
        for stale in ('backup', 'drop', 'vendor-drop.com', 'PORTABLE_DROP_KEY',
                      env['PORTABLE_DROP_KEY']):
            self.assertNotIn(stale, removed_text)

        stale_cases = []
        disconnected = copy.deepcopy(removed)
        disconnected['routes'][1]['enabled'] = True
        stale_cases.append(('disconnected route', disconnected, 'unconnected profile'))
        stale_fallback = copy.deepcopy(removed)
        stale_fallback['routes'][0]['fallbacks'] = ['backup']
        stale_cases.append(('stale fallback', stale_fallback, 'unavailable fallback backup'))
        stale_helper = copy.deepcopy(removed)
        stale_helper['helpers']['text'] = ['primary', 'backup']
        stale_cases.append(('stale helper', stale_helper, 'unavailable text helper route: backup'))
        for label, data, message in stale_cases:
            with self.subTest(stale=label):
                result, written, output = self.generate_cli(data, reduced_env, '--no-paid', '--recovery')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(written, [])
                self.assertIsNone(output)

    def test_cli_local_only_generation_without_provider_credentials(self):
        data = {
            'profiles': [{'id': 'loopback', 'connected': True, 'operator': 'operator-local-account',
                          'account': 'account-local-only', 'endpoint': 'http://127.0.0.1:11434/v1'}],
            'routes': [{'alias': 'local', 'profile': 'loopback', 'model': 'openai/local-model',
                        'capabilities': {'image': True, 'tools': True}}],
            'helpers': {'text': ['local'], 'image': ['local']},
        }
        env = {
            'OPENAI_API_KEY': 'fixture-ambient-secret',
            'ENMAAS_KEY': 'fixture-legacy-secret',
            'LITELLM_MASTER_KEY': 'fixture-master-secret',
            'DATABASE_URL': 'fixture-database-secret',
            'OPENCODE_GATEWAY_KEY': 'fixture-client-secret',
        }
        result, written, output = self.generate_cli(data, env, '--no-paid', '--recovery')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(written, ['litellm.json', 'opencode.json'])
        identities = ['operator-local-account', 'account-local-only']
        self.assert_portable(output, tuple(env.values()), identities)
        self.assert_client_boundary(output, data)
        gateway, client = output['gateway'], output['client']
        self.assertEqual([row['model_name'] for row in gateway['model_list']],
                         ['local', 'text-helper', 'image-helper', 'work', 'auto'])
        self.assertEqual(set(client['providers']['local-gateway']['models']),
                         {'local', 'text-helper', 'image-helper', 'work', 'auto'})
        expected = {'model': 'openai/local-model', 'api_base': 'http://127.0.0.1:11434/v1',
                    'api_key': 'local-no-auth'}
        for row in gateway['model_list']:
            self.assertEqual(row['litellm_params'], expected)
            self.assertNotIn('id', row['model_info'])
            self.assertTrue(row['model_info']['supports_vision'])
        self.assertEqual(gateway['router_settings']['fallbacks'], [])
        self.assertEqual(gateway.get('litellm_settings', {}).get('callbacks', []), [])
        self.assertEqual(gateway['mcp_servers'], {})
        self.assertEqual(gateway['general_settings']['master_key'], 'os.environ/LITELLM_MASTER_KEY')
        self.assertEqual(gateway['general_settings']['database_url'], 'os.environ/DATABASE_URL')
        for alias in ('local', 'text-helper', 'image-helper', 'work', 'auto'):
            self.assertEqual(client['providers']['local-gateway']['models'][alias]['capabilities'],
                             {'tools': True, 'input': ['text', 'image'], 'output': ['text']})
        for helper in ('text-helper', 'image-helper'):
            self.assertEqual(client['agents'][helper], {'mode': 'subagent',
                                                         'model': 'local-gateway/' + helper})
        self.assertNotIn('account_recovery', output['gateway_text'])


if __name__ == '__main__':
    unittest.main()
