import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from provider_profiles import (
    EFFORT_CALLBACK, ORCHESTRATOR_AGENT, configure_auto, generate,
)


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

    def test_context_budget_follows_all_fallbacks(self):
        self.routes[0]['capabilities']['limit'] = dict(context=1000000, output=65536)
        with self.assertRaises(ValueError):
            generate(self.profiles, self.routes, environ=self.env)
        self.routes[1]['capabilities']['limit'] = dict(context=128000, input=120000, output=8000)
        _, client = generate(self.profiles, self.routes, {'text': ['work', 'backup']}, self.env)
        for model in client['providers']['local-gateway']['models'].values():
            self.assertEqual(model['limit'], dict(context=128000, input=120000, output=8000))
        self.assertEqual(client['compaction']['buffer'], '40%')

    def test_helper_budget_ignores_primary_fallback_chain(self):
        self.routes[0]['capabilities']['limit'] = dict(context=256000, input=256000, output=32000)
        self.routes[1]['capabilities']['limit'] = dict(context=128000, input=128000, output=32000)
        _, client = generate(self.profiles, self.routes, {'text': ['work']}, self.env)
        models = client['providers']['local-gateway']['models']
        self.assertEqual(models['work']['limit'], dict(context=128000, input=128000, output=32000))
        self.assertEqual(models['auto']['limit'], models['work']['limit'])
        self.assertEqual(models['text-helper']['limit'], dict(context=256000, input=256000, output=32000))

    def test_helper_budget_and_variants_follow_only_own_reachable_fallbacks(self):
        routes = [
            {'alias': 'work', 'profile': 'alpha', 'model': 'openai/shared', 'fallbacks': ['unused', 'mid'],
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort', 'efforts': ['low', 'high'],
                              'limit': dict(context=256000, input=256000, output=32000)}},
            {'alias': 'unused', 'profile': 'beta', 'model': 'openai/shared',
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort', 'efforts': ['low'],
                              'limit': dict(context=64000, input=64000, output=8000)}},
            {'alias': 'mid', 'profile': 'beta', 'model': 'openai/shared', 'fallbacks': ['tail'],
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort', 'efforts': ['low', 'high'],
                              'limit': dict(context=128000, input=128000, output=16000)}},
            {'alias': 'tail', 'profile': 'beta', 'model': 'openai/shared',
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort', 'efforts': ['low', 'high'],
                              'limit': dict(context=96000, input=96000, output=12000)}},
        ]
        _, client = generate(self.profiles, routes, {'text': ['work', 'mid']}, self.env)
        models = client['providers']['local-gateway']['models']
        self.assertEqual(models['work']['limit'], dict(context=64000, input=64000, output=8000))
        self.assertEqual(models['auto']['limit'], models['work']['limit'])
        self.assertEqual(models['text-helper']['limit'], dict(context=96000, input=96000, output=12000))
        self.assertEqual(models['text-helper']['variants'], [
            {'id': 'low', 'body': {'reasoning_effort': 'low'}},
            {'id': 'high', 'body': {'reasoning_effort': 'high'}}])
        self.assertEqual(models['work']['variants'], [{'id': 'low', 'body': {'reasoning_effort': 'low'}}])

    def test_efforts_follow_fallback_and_helper(self):
        self.routes[0]['capabilities']['efforts'] = ['none', 'low', 'high']
        self.routes[1]['capabilities']['efforts'] = ['low', 'medium']
        config, client = generate(self.profiles, self.routes, {'text': ['work', 'backup']}, self.env)
        models = client['providers']['local-gateway']['models']
        for name in ('auto', 'work', 'text-helper'):
            self.assertEqual(models[name]['variants'], [{'id': 'low', 'body': {'reasoning_effort': 'low'}}])
        self.assertEqual([v['id'] for v in models['backup']['variants']], ['low', 'medium'])
        self.assertEqual(config['model_list'][0]['litellm_params']['reasoning_effort'], 'high')
        del self.routes[1]['capabilities']['efforts']
        _, client = generate(self.profiles, self.routes, environ=self.env)
        self.assertNotIn('variants', client['providers']['local-gateway']['models']['auto'])

    def test_shared_variants_require_matching_provider_bodies(self):
        routes = [
            {'alias': 'primary', 'profile': 'alpha', 'model': 'openai/shared',
             'capabilities': {'reasoning': 'effort', 'efforts': ['none', 'high']}},
            {'alias': 'backup', 'profile': 'beta', 'model': 'deepseek/deepseek-v4.1-flash',
             'capabilities': {'reasoning': 'effort', 'efforts': ['none', 'high']}},
        ]
        high = {'id': 'high', 'body': {'reasoning_effort': 'high'}}
        for with_fallback in (False, True):
            with self.subTest(with_fallback=with_fallback):
                if with_fallback:
                    routes[0]['fallbacks'] = ['backup']
                gateway, client = generate(self.profiles, routes, {'text': ['primary', 'backup']}, self.env)
                models = client['providers']['local-gateway']['models']
                self.assertEqual(models['text-helper']['variants'], [high])
                for alias in ('primary', 'work', 'auto'):
                    self.assertEqual(models[alias]['variants'], [high] if with_fallback else [
                        {'id': 'none', 'body': {'reasoning_effort': 'none'}}, high])
                self.assertEqual(models['backup']['variants'], [
                    {'id': 'none', 'body': {'thinking': {'type': 'disabled'},
                                            'allowed_openai_params': ['thinking']}}, high])
                for row in gateway['model_list']:
                    self.assertTrue({'reasoning_effort', 'thinking', 'allowed_openai_params'}.isdisjoint(
                        row['litellm_params']))

    def test_effort_restrictions_and_deepseek_toggle(self):
        route = dict(self.routes[0], model='opencode_go/deepseek-v4.1-flash', fallbacks=[])
        del route['effort']
        for bad in ('low', ['unknown'], ['low', 'low'], ['medium'], [None]):
            route['capabilities']['efforts'] = bad
            with self.assertRaises(ValueError):
                generate(self.profiles, [route], environ=self.env)
        route['capabilities']['efforts'] = ['none', 'low', 'high', 'max']
        config, client = generate(self.profiles, [route], environ=self.env)
        self.assertNotIn('reasoning_effort', config['model_list'][0]['litellm_params'])
        variants = client['providers']['local-gateway']['models']['auto']['variants']
        self.assertEqual(variants[0]['body']['thinking'], {'type': 'disabled'})
        self.assertEqual(variants[1]['body'], {
            'reasoning_effort': 'low', 'allowed_openai_params': ['reasoning_effort']})
        with self.assertRaises(ValueError):
            generate(self.profiles, [dict(route, effort='ultra')], environ=self.env)
        levels_only = copy.deepcopy(route)
        levels_only['capabilities']['efforts'] = ['low', 'high']
        levels_only['effort'] = 'high'
        config, client = generate(self.profiles, [levels_only], environ=self.env)
        self.assertEqual(config['model_list'][0]['litellm_params']['reasoning_effort'], 'high')
        self.assertEqual([v['id'] for v in client['providers']['local-gateway']['models']['auto']['variants']],
                         ['low', 'high'])
        mixed_default = copy.deepcopy(route)
        mixed_default['effort'] = 'high'
        with self.assertRaisesRegex(ValueError, 'mixed DeepSeek'):
            generate(self.profiles, [mixed_default], environ=self.env)

    def test_opencode_go_effort_bodies_allow_reasoning_effort_per_route(self):
        routes = [
            {'alias': 'go', 'profile': 'alpha', 'model': 'opencode_go/minimax-m4',
             'effort': 'high',
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort',
                              'efforts': ['low', 'high']}},
            {'alias': 'plain', 'profile': 'beta', 'model': 'openai/shared',
             'effort': 'high',
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort',
                              'efforts': ['low', 'high']}},
        ]
        config, client = generate(self.profiles, routes, environ=self.env,
                                  effort_routing=True)
        rows = {row['model_name']: row for row in config['model_list']}
        go_low = {'reasoning_effort': 'low',
                  'allowed_openai_params': ['reasoning_effort']}
        go_high = {'reasoning_effort': 'high',
                   'allowed_openai_params': ['reasoning_effort']}
        self.assertEqual(rows['go']['litellm_params']['reasoning_effort'], 'high')
        self.assertEqual(rows['go']['litellm_params']['allowed_openai_params'],
                         ['reasoning_effort'])
        go_metadata = rows['go']['model_info']['effort_decision']
        self.assertEqual(go_metadata['default_body'], go_high)
        self.assertEqual(go_metadata['bodies'], {'low': go_low, 'high': go_high})
        self.assertEqual(rows['plain']['litellm_params']['reasoning_effort'], 'high')
        self.assertNotIn('allowed_openai_params', rows['plain']['litellm_params'])
        plain_metadata = rows['plain']['model_info']['effort_decision']
        self.assertEqual(plain_metadata['default_body'], {'reasoning_effort': 'high'})
        self.assertEqual(plain_metadata['bodies'], {
            'low': {'reasoning_effort': 'low'},
            'high': {'reasoning_effort': 'high'},
        })
        models = client['providers']['local-gateway']['models']
        self.assertEqual(models['go']['variants'], [
            {'id': 'low', 'body': go_low},
            {'id': 'high', 'body': go_high},
        ])
        self.assertEqual(models['plain']['variants'], [
            {'id': 'low', 'body': {'reasoning_effort': 'low'}},
            {'id': 'high', 'body': {'reasoning_effort': 'high'}},
        ])

    def test_effort_routing_is_opt_in_and_stamps_deployment_metadata(self):
        routes = [
            {'alias': 'work', 'profile': 'alpha', 'model': 'openai/shared', 'effort': 'high',
             'fallbacks': ['backup'],
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort',
                              'efforts': ['low', 'medium', 'high']}},
            {'alias': 'backup', 'profile': 'beta', 'model': 'openai/shared',
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort',
                              'efforts': ['low', 'high']}},
        ]
        default, _ = generate(self.profiles, routes, environ=self.env)
        for row in default['model_list']:
            self.assertNotIn('effort_decision', row.get('model_info', {}))
        self.assertNotIn(EFFORT_CALLBACK, default.get('litellm_settings', {}).get('callbacks', []))

        opted, _ = generate(self.profiles, routes, environ=self.env, effort_routing=True)
        rows = {row['model_name']: row for row in opted['model_list']}
        expected_work = {
            'mode': 'effort',
            'levels': ['low', 'medium', 'high'],
            'controls': [],
            'default': 'high',
            'default_body': {'reasoning_effort': 'high'},
            'bodies': {level: {'reasoning_effort': level}
                       for level in ('low', 'medium', 'high')},
        }
        expected_backup = {
            'mode': 'effort',
            'levels': ['low', 'high'],
            'controls': [],
            'default': None,
            'default_body': {},
            'bodies': {level: {'reasoning_effort': level} for level in ('low', 'high')},
        }
        self.assertEqual(rows['work']['model_info']['effort_decision'], expected_work)
        self.assertEqual(rows['backup']['model_info']['effort_decision'], expected_backup)
        self.assertEqual(rows['auto']['model_info']['effort_decision'], expected_work)
        callbacks = opted['litellm_settings']['callbacks']
        self.assertEqual(callbacks.count(EFFORT_CALLBACK), 1)
        self.assertEqual(callbacks.count('work_routing.task_meter'), 1)

        toggle_routes = [
            {'alias': 'deepseek', 'profile': 'alpha',
             'model': 'opencode_go/deepseek-v4.1-flash',
             'capabilities': {'tools': True, 'reasoning': 'toggle'}},
        ]
        toggle, _ = generate(self.profiles, toggle_routes, environ=self.env, effort_routing=True)
        toggle_row = next(row for row in toggle['model_list'] if row['model_name'] == 'deepseek')
        self.assertEqual(toggle_row['model_info']['effort_decision'], {
            'mode': 'toggle',
            'levels': [],
            'controls': ['off', 'on'],
            'default': None,
            'default_body': {},
            'bodies': {
                'off': {'thinking': {'type': 'disabled'}, 'allowed_openai_params': ['thinking']},
                'on': {'thinking': {'type': 'enabled'}, 'allowed_openai_params': ['thinking']},
            },
        })
        for mode in ('fixed', 'unknown'):
            fixed_routes = [
                {'alias': mode, 'profile': 'alpha', 'model': 'openai/shared',
                 'capabilities': {'tools': True, 'reasoning': mode}},
            ]
            config, _ = generate(self.profiles, fixed_routes, environ=self.env,
                                 effort_routing=True)
            row = next(row for row in config['model_list'] if row['model_name'] == mode)
            self.assertEqual(row['model_info']['effort_decision'], {
                'mode': mode, 'levels': [], 'controls': [], 'default': None,
                'default_body': {}, 'bodies': {},
            })

    def test_effort_routing_nested_routing_or_and_configure_auto_callbacks(self):
        local = {'id': 'local', 'connected': True, 'operator': 'local', 'account': 'local',
                 'endpoint': 'http://127.0.0.1:11434/v1'}
        routes = [
            {'alias': 'backend', 'profile': 'local', 'model': 'openai/backend',
             'capabilities': {'tools': True, 'reasoning': 'effort', 'efforts': ['low', 'high']}},
            {'alias': 'tail', 'profile': 'local', 'model': 'openai/tail',
             'capabilities': {'tools': True, 'reasoning': 'effort', 'efforts': ['low']}},
            {'alias': 'classifier', 'profile': 'local', 'model': 'strands_decider/local'},
        ]
        tiers = {'SIMPLE': ['backend'], 'MEDIUM': ['backend'],
                 'COMPLEX': ['tail'], 'REASONING': ['tail']}
        routing = {'classifier': 'classifier', 'default': 'backend', 'tiers': tiers}

        plain, _ = generate([local], routes, environ={}, routing=dict(routing))
        for row in plain['model_list']:
            if row['model_name'] in ('backend', 'tail'):
                self.assertNotIn('effort_decision', row['model_info'])
        self.assertNotIn(EFFORT_CALLBACK,
                         plain.get('litellm_settings', {}).get('callbacks', []))

        cases = (
            (dict(routing, effort_routing=True), False),
            (dict(routing, effort_routing=False), True),
            (dict(routing, effort_routing=True), True),
        )
        for nested, top_level in cases:
            with self.subTest(nested=nested['effort_routing'], top_level=top_level):
                config, _ = generate([local], routes, environ={}, routing=dict(nested),
                                     effort_routing=top_level)
                rows = {row['model_name']: row for row in config['model_list']}
                for alias in ('backend', 'tail'):
                    self.assertIn('effort_decision', rows[alias]['model_info'])
                callbacks = config['litellm_settings']['callbacks']
                self.assertEqual(callbacks.count(EFFORT_CALLBACK), 1)
                self.assertEqual(callbacks.count('work_routing.task_meter'), 1)

        template, _ = generate([local], routes, environ={}, routing=dict(routing))
        base_rows = [copy.deepcopy(row) for row in template['model_list']
                     if row['model_name'] in ('backend', 'tail', 'classifier')]
        configured = {'model_list': copy.deepcopy(base_rows),
                      'litellm_settings': {'callbacks': ['existing.callback', EFFORT_CALLBACK]}}
        configure_auto(configured, tiers, 'classifier', 'backend', effort_routing=True)
        self.assertEqual(configured['litellm_settings']['callbacks'],
                         ['existing.callback', EFFORT_CALLBACK, 'work_routing.task_meter'])
        unconfigured = {'model_list': copy.deepcopy(base_rows)}
        configure_auto(unconfigured, tiers, 'classifier', 'backend')
        self.assertNotIn(EFFORT_CALLBACK,
                         unconfigured.get('litellm_settings', {}).get('callbacks', []))

        for invalid in ('true', None, 1):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    generate([local], routes, environ={}, routing=dict(routing),
                             effort_routing=invalid)
                with self.assertRaises(ValueError):
                    generate([local], routes, environ={},
                             routing=dict(routing, effort_routing=invalid))
                with self.assertRaises(ValueError):
                    configure_auto({'model_list': copy.deepcopy(base_rows)}, tiers,
                                   'classifier', 'backend', effort_routing=invalid)

    def test_cli_effort_routing_flag_and_input_precedence(self):
        local = {'id': 'local', 'connected': True, 'operator': 'local', 'account': 'local',
                 'endpoint': 'http://127.0.0.1:11434/v1'}
        routes = [
            {'alias': 'backend', 'profile': 'local', 'model': 'openai/backend',
             'capabilities': {'tools': True, 'reasoning': 'effort', 'efforts': ['low', 'high']}},
            {'alias': 'tail', 'profile': 'local', 'model': 'openai/tail',
             'capabilities': {'tools': True, 'reasoning': 'effort', 'efforts': ['low']}},
            {'alias': 'classifier', 'profile': 'local', 'model': 'strands_decider/local'},
        ]
        routing = {'classifier': 'classifier', 'default': 'backend',
                   'tiers': {'SIMPLE': ['backend'], 'MEDIUM': ['backend'],
                             'COMPLEX': ['tail'], 'REASONING': ['tail']}}
        cases = [
            ({}, {}, [], False),
            ({'effort_routing': True}, {}, [], True),
            ({'effort_routing': False}, {}, ['--effort-routing'], True),
            ({}, {'effort_routing': True}, [], True),
            ({'effort_routing': True}, {}, ['--effort-routing'], True),
            ({'effort_routing': False}, {'effort_routing': False}, [], False),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index, (top, nested, flags, expected) in enumerate(cases):
                with self.subTest(index=index):
                    profile = root / f'input-{index}.json'
                    profile.write_text(json.dumps({
                        'profiles': [local], 'routes': routes,
                        'routing': dict(routing, **nested), **top,
                    }))
                    output = root / f'out-{index}'
                    result = subprocess.run(
                        [sys.executable, '-B', str(Path(__file__).with_name('provider_profiles.py')),
                         str(profile), str(output), '--no-paid', *flags],
                        capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    config = json.loads((output / 'litellm.json').read_text())
                    callbacks = config.get('litellm_settings', {}).get('callbacks', [])
                    self.assertEqual(callbacks.count(EFFORT_CALLBACK), 1 if expected else 0)
                    rows = {row['model_name']: row for row in config['model_list']}
                    for alias in ('backend', 'tail'):
                        self.assertEqual('effort_decision' in rows[alias]['model_info'], expected)

            for index, (top, nested, flags) in enumerate((
                ({'effort_routing': 'true'}, {}, []),
                ({'effort_routing': 'true'}, {}, ['--effort-routing']),
                ({}, {'effort_routing': 'yes'}, []),
            )):
                with self.subTest(invalid=index):
                    profile = root / f'bad-{index}.json'
                    profile.write_text(json.dumps({
                        'profiles': [local], 'routes': routes,
                        'routing': dict(routing, **nested), **top,
                    }))
                    result = subprocess.run(
                        [sys.executable, '-B', str(Path(__file__).with_name('provider_profiles.py')),
                         str(profile), str(root / f'bad-out-{index}'), '--no-paid', *flags],
                        capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('effort_routing must be a boolean', result.stderr)

    def test_reasoning_variants_cover_indirect_fallbacks_and_unknown(self):
        routes = [
            {'alias': 'work', 'profile': 'alpha', 'model': 'openai/shared', 'fallbacks': ['mid'],
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort', 'efforts': ['low', 'medium', 'high']}},
            {'alias': 'mid', 'profile': 'beta', 'model': 'openai/shared', 'fallbacks': ['tail'],
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort', 'efforts': ['low', 'medium']}},
            {'alias': 'tail', 'profile': 'beta', 'model': 'openai/shared',
             'capabilities': {'image': True, 'tools': True, 'reasoning': 'effort', 'efforts': ['low']}},
        ]
        _, client = generate(self.profiles, routes, {'text': ['work', 'tail']}, self.env)
        models = client['providers']['local-gateway']['models']
        for name in ('auto', 'work', 'text-helper', 'mid', 'tail'):
            self.assertEqual(models[name]['variants'], [{'id': 'low', 'body': {'reasoning_effort': 'low'}}])
        routes[2]['capabilities'] = {'image': True, 'tools': True, 'reasoning': 'unknown'}
        _, client = generate(self.profiles, routes, {'text': ['work', 'tail']}, self.env)
        models = client['providers']['local-gateway']['models']
        for name in ('auto', 'work', 'text-helper', 'mid', 'tail'):
            self.assertNotIn('variants', models[name])

    def test_dynamic_auto_variants_intersect_tiers_and_fallbacks(self):
        local = {'id': 'local', 'connected': True, 'operator': 'local', 'account': 'local',
                 'endpoint': 'http://127.0.0.1:11434/v1'}
        def chat(alias, levels, fallbacks=()):
            return {'alias': alias, 'profile': 'local', 'model': 'openai/' + alias,
                    'fallbacks': list(fallbacks),
                    'capabilities': {'tools': True, 'reasoning': 'effort', 'efforts': levels}}
        routes = [
            chat('backend', ['low', 'high'], ['tail']),
            chat('tail', ['low']),
            chat('second', ['low', 'high']),
            {'alias': 'classifier', 'profile': 'local', 'model': 'strands_decider/local'},
        ]
        tiers = {tier: ['backend', 'second'] for tier in ('SIMPLE', 'MEDIUM', 'COMPLEX', 'REASONING')}
        _, client = generate([local], routes, environ={}, routing={
            'tiers': tiers, 'classifier': 'classifier', 'default': 'backend'})
        models = client['providers']['local-gateway']['models']
        for name in ('auto', 'work', 'backend', 'tail'):
            self.assertEqual(models[name]['variants'], [{'id': 'low', 'body': {'reasoning_effort': 'low'}}])
        self.assertEqual([v['id'] for v in models['second']['variants']], ['low', 'high'])

    def test_dynamic_routing_rejects_helper_alias_targets(self):
        local = {'id': 'local', 'connected': True, 'operator': 'local', 'account': 'local',
                 'endpoint': 'http://127.0.0.1:11434/v1'}
        routes = [
            {'alias': 'backend', 'profile': 'local', 'model': 'openai/backend',
             'capabilities': {'image': True}},
            {'alias': 'second', 'profile': 'local', 'model': 'openai/second'},
            {'alias': 'classifier', 'profile': 'local', 'model': 'strands_decider/local'},
        ]
        tiers = {tier: ['backend', 'second'] for tier in ('SIMPLE', 'MEDIUM', 'COMPLEX', 'REASONING')}
        routing = {'tiers': tiers, 'classifier': 'classifier', 'default': 'backend'}
        helpers = {'text': ['backend'], 'image': ['backend']}
        for helper in ('text-helper', 'image-helper'):
            bad_tiers = copy.deepcopy(tiers)
            bad_tiers['SIMPLE'][0] = helper
            with self.subTest(target=helper, field='tier'), self.assertRaises(ValueError):
                generate([local], routes, helpers, environ={}, routing=dict(routing, tiers=bad_tiers))
            with self.subTest(target=helper, field='default'), self.assertRaises(ValueError):
                generate([local], routes, helpers, environ={}, routing=dict(routing, default=helper))

    def test_reasoning_capability_modes_and_defaults(self):
        route = copy.deepcopy(self.routes[0])
        route.pop('fallbacks')
        route['capabilities'].update(reasoning='effort', efforts=['low', 'high'])
        del route['effort']
        config, client = generate(self.profiles, [route], environ=self.env)
        params = config['model_list'][0]['litellm_params']
        self.assertNotIn('reasoning_effort', params)
        self.assertNotIn('thinking', params)
        variants = client['providers']['local-gateway']['models']['auto']['variants']
        self.assertEqual([v['id'] for v in variants], ['low', 'high'])
        route['effort'] = 'high'
        config, _ = generate(self.profiles, [route], environ=self.env)
        self.assertEqual(config['model_list'][0]['litellm_params']['reasoning_effort'], 'high')
        route['effort'] = 'medium'
        with self.assertRaises(ValueError):
            generate(self.profiles, [route], environ=self.env)
        route['effort'] = 'high'
        for mode in ('fixed', 'unknown'):
            fixed = copy.deepcopy(route)
            fixed.pop('effort')
            fixed['capabilities'] = {'image': True, 'tools': True, 'reasoning': mode}
            _, client = generate(self.profiles, [fixed], environ=self.env)
            self.assertNotIn('variants', client['providers']['local-gateway']['models']['work'])
            self.assertNotIn('variants', client['providers']['local-gateway']['models']['auto'])
        for reasoning, route_effort, efforts in (
                ('fixed', None, ['low']), ('fixed', 'low', None), ('unknown', None, ['low']),
                ('unknown', 'low', None), ('toggle', None, ['low']), ('toggle', 'none', None)):
            bad = copy.deepcopy(route)
            bad.pop('effort')
            bad['capabilities'] = {'image': True, 'tools': True, 'reasoning': reasoning}
            if route_effort is not None:
                bad['effort'] = route_effort
            if efforts is not None:
                bad['capabilities']['efforts'] = efforts
            with self.subTest(reasoning=reasoning, effort=route_effort, efforts=efforts), self.assertRaises(ValueError):
                generate(self.profiles, [bad], environ=self.env)
        bad = copy.deepcopy(route)
        bad.pop('effort')
        bad['capabilities'] = {'image': True, 'tools': True, 'reasoning': 'toggle'}
        with self.assertRaisesRegex(ValueError, 'unsupported reasoning toggle'):
            generate(self.profiles, [bad], environ=self.env)
        for malformed in ('auto', None, True, ['toggle']):
            bad = copy.deepcopy(route)
            bad.pop('effort')
            bad['capabilities'] = {'image': True, 'tools': True, 'reasoning': malformed}
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                generate(self.profiles, [bad], environ=self.env)
        for model in ('opencode_go/deepseek-v4.1-flash', 'deepseek/deepseek-v4.1-reasoner'):
            toggle = copy.deepcopy(route)
            toggle.pop('effort')
            toggle['model'] = model
            toggle['capabilities'] = {'image': True, 'tools': True, 'reasoning': 'toggle'}
            config, client = generate(self.profiles, [toggle], environ=self.env)
            params = config['model_list'][0]['litellm_params']
            self.assertNotIn('thinking', params)
            self.assertNotIn('reasoning_effort', params)
            variants = client['providers']['local-gateway']['models']['auto']['variants']
            self.assertEqual([v['id'] for v in variants], ['off', 'on'])
            self.assertEqual(variants[0]['body'], {'thinking': {'type': 'disabled'}, 'allowed_openai_params': ['thinking']})
            self.assertEqual(variants[1]['body'], {'thinking': {'type': 'enabled'}, 'allowed_openai_params': ['thinking']})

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

    def test_cli_two_operator_sets_remove_backup_then_generate_local_only(self):
        local = {'id': 'local', 'connected': True, 'operator': 'local', 'account': 'personal',
                 'endpoint': 'http://127.0.0.1:11434/v1'}
        operator_sets = [('openai', 'mistral'), ('anthropic', 'gemini')]
        remotes = {provider: {'id': provider, 'connected': True, 'paid': False,
                              'operator': 'operator-' + provider, 'account': 'account-' + provider,
                              'endpoint': f'https://api.{provider}.com/v1',
                              'api_key_env': 'PORTABLE_' + provider.upper()}
                   for pair in operator_sets for provider in pair}
        env = {profile['api_key_env']: 'fixture-secret-' + provider
               for provider, profile in remotes.items()}
        env.update(ENMAAS_KEY='fixture-legacy-secret', OPENAI_API_KEY='fixture-ambient-secret',
                   DATABASE_URL='fixture-db-secret', LITELLM_MASTER_KEY='fixture-master-secret',
                   OPENCODE_GATEWAY_KEY='fixture-client-secret')
        for pair in operator_sets:
            with self.subTest(operators=pair), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / 'profile.json'
                profiles = [dict(remotes[p]) for p in pair] + [dict(local)]
                for stage, enabled in enumerate(([*pair, 'local'], [pair[0], 'local'], ['local'])):
                    with self.subTest(enabled=enabled):
                        stage_env = env.copy()
                        for provider in remotes.keys() - set(enabled):
                            del stage_env[remotes[provider]['api_key_env']]
                        routes = []
                        for profile in profiles:
                            alias = profile['id']
                            is_enabled = alias in enabled
                            profile['connected'] = is_enabled
                            routes.append({'alias': alias, 'profile': alias, 'enabled': is_enabled,
                                           'model': 'openai/local' if alias == 'local' else f'{alias}/fixture',
                                           'fallbacks': enabled[enabled.index(alias) + 1:] if is_enabled else []})
                        source.write_text(json.dumps({'profiles': profiles, 'routes': routes,
                                                      'helpers': {'text': enabled}}))
                        output = root / str(stage)
                        command = [sys.executable, '-B', str(Path(__file__).with_name('provider_profiles.py')),
                                   str(source), str(output), '--no-paid', '--recovery']
                        result = subprocess.run(command, env=stage_env, capture_output=True, text=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        gateway_text = (output / 'litellm.json').read_text()
                        client_text = (output / 'opencode.json').read_text()
                        gateway, client = json.loads(gateway_text), json.loads(client_text)
                        combined = gateway_text + client_text
                        for forbidden in (*env.values(), 'ENMAAS_KEY', 'OPENAI_API_KEY', 'work_routing',
                                          'paid_admission', 'enmaas-', 'opencode-native-auto',
                                          'work-simple-muse', 'work-complex-glm-max', 'work-simple-luna',
                                          'max_budget', 'monthly_limit', '285000000'):
                            self.assertNotIn(forbidden, combined)
                        self.assertNotRegex(combined, r'(?<![\w.])285(?:\.0+)?(?![\w.])')
                        for p, profile in remotes.items():
                            for field in ('operator', 'account'):
                                self.assertNotIn(profile[field], combined)
                            for value in (profile['endpoint'], profile['api_key_env'], f'{p}/fixture'):
                                self.assertNotIn(value, client_text)
                                if p not in enabled:
                                    self.assertNotIn(value, gateway_text)
                        self.assertEqual(gateway['general_settings']['master_key'], 'os.environ/LITELLM_MASTER_KEY')
                        self.assertEqual(gateway['general_settings']['database_url'], 'os.environ/DATABASE_URL')
                        self.assertEqual(client['model'], 'local-gateway/auto')
                        self.assertEqual(set(client['providers']), {'local-gateway'})
                        self.assertEqual(client['providers']['local-gateway']['settings'], {
                            'baseURL': 'http://127.0.0.1:4412/v1', 'apiKey': '{env:OPENCODE_GATEWAY_KEY}'})
                        expected = {alias: alias for alias in enabled}
                        expected.update({alias: enabled[0] for alias in ('auto', 'work', 'text-helper')})
                        deployments = {row['model_name']: row for row in gateway['model_list']}
                        self.assertEqual(set(deployments), set(expected))
                        self.assertEqual(set(client['providers']['local-gateway']['models']), set(expected))
                        for alias, target in expected.items():
                            params = ({'model': 'openai/local', 'api_base': local['endpoint'],
                                       'api_key': 'local-no-auth'} if target == 'local' else
                                      {'model': f'{target}/fixture', 'api_base': remotes[target]['endpoint'],
                                       'api_key': 'os.environ/' + remotes[target]['api_key_env']})
                            self.assertEqual(deployments[alias]['litellm_params'], params)
                        self.assertCountEqual(gateway['router_settings']['fallbacks'],
                                              [{alias: enabled[enabled.index(target) + 1:]}
                                               for alias, target in expected.items()
                                               if target != enabled[-1]])
                        self.assertEqual(gateway.get('litellm_settings', {}).get('callbacks', []),
                                         ['account_recovery.guard'] if stage < 2 else [])
                        if stage == 2:
                            self.assertTrue(all('id' not in row['model_info'] for row in deployments.values()))

    def test_orchestrator_agent_matches_template(self):
        template = json.loads(Path(__file__).with_name('opencode').joinpath('opencode.json').read_text())
        self.assertEqual(ORCHESTRATOR_AGENT, template['agents']['orchestrator'])

    def test_orchestrator_guidance(self):
        template = json.loads(Path(__file__).with_name('opencode').joinpath('opencode.json').read_text())
        guidance = ORCHESTRATOR_AGENT['system'].split('Before asking, check the request, prior answers and session,', 1)[1]
        static = template['agents']['orchestrator']['system'].split(
            'Before asking, check the request, prior answers and session,', 1)[1]
        self.assertEqual(guidance, static)
        _, generated = generate(self.profiles, self.routes, {'text': ['work']}, self.env)
        system = generated['agents']['orchestrator']['system']
        for phrase in ('check the request, prior answers and session, and authorized relevant files',
                       'Distinguish vague wording from a genuinely missing fact',
                       'Ask one focused question only for an unresolved material choice',
                       'A preparation suggestion is not by itself a reason to ask',
                       'Wait for the answer before dependent actions',
                       'reuse it across resume without duplicate questions or edits',
                       'leave dependent actions pending after dismissal or denial',
                       'Do not convert arbitrary text into choice cards'):
            self.assertIn(phrase, system)

    def test_orchestrator_waiting_progress_guidance(self):
        expected = ('one brief visible progress update rather than an empty reply',
                    'never poll, repeat assignments, or report completion until the worker returns')
        template = json.loads(Path(__file__).with_name('opencode').joinpath('opencode.json').read_text())
        generated = ORCHESTRATOR_AGENT['system']
        static = template['agents']['orchestrator']['system']
        for phrase in expected:
            self.assertIn(phrase, generated)
            self.assertIn(phrase, static)
        self.assertNotIn('wait silently', generated)
        self.assertNotIn('wait silently', static)

    def test_default_orchestrator_keeps_model_choice_open(self):
        gateway, client = generate(self.profiles, self.routes, {'text': ['work']}, self.env)
        self.assertEqual(client['model'], 'local-gateway/auto')
        self.assertEqual(client['default_agent'], 'orchestrator')
        orchestrator = client['agents']['orchestrator']
        self.assertEqual(orchestrator['mode'], 'primary')
        self.assertEqual(client['agents']['text-helper'],
                         {'mode': 'subagent', 'model': 'local-gateway/text-helper'})
        self.assertNotIn('model', orchestrator)
        self.assertNotIn('permissions', orchestrator)
        self.assertNotIn('default_agent', gateway)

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
        from audit_auto import check_routes, AuditError
        opted, _ = generate([local], routes, environ={}, routing=dict(routing, assignment_routing=True))
        check_routes(opted)
        original = model['litellm_params']['complexity_router_config']
        self.assertEqual(original['classification_mode'], 'every_request')
        self.assertNotIn('conversation_header', original)
        policy = next(m for m in opted['model_list'] if m['model_name'] == 'auto')['litellm_params']['complexity_router_config']
        self.assertEqual(policy['classification_mode'], 'user_turn')
        self.assertEqual(policy['conversation_header'], 'x-stack-assignment')
        self.assertFalse(policy['session_affinity'])
        self.assertEqual(opted['litellm_settings']['callbacks'],
                         ['assignment_classifier.stamp', 'work_routing.task_meter'])
        opted['litellm_settings']['callbacks'].clear()
        with self.assertRaises(AuditError):
            check_routes(opted)
        for callbacks in (['assignment_classifier.stamp'],
                          ['assignment_classifier.stamp', 'work_routing.task_meter',
                           'work_routing.task_meter']):
            opted['litellm_settings']['callbacks'][:] = callbacks
            with self.assertRaises(AuditError):
                check_routes(opted)
        opted['litellm_settings']['callbacks'][:] = [
            'existing.callback', 'assignment_classifier.stamp', 'work_routing.task_meter']
        check_routes(opted)
        preserved = {
            'model_list': copy.deepcopy([row for row in opted['model_list']
                                         if row['model_name'] in ('backend', 'classifier', 'second')]),
            'litellm_settings': {'callbacks': [
                'existing.callback', 'work_routing.task_meter', 'work_routing.task_meter']},
        }
        configure_auto(preserved, tiers, 'classifier', 'backend', assignment_routing=True)
        self.assertEqual(preserved['litellm_settings']['callbacks'],
                         ['existing.callback', 'work_routing.task_meter', 'assignment_classifier.stamp'])
        self.assertEqual(preserved['litellm_settings']['callbacks'].count('work_routing.task_meter'), 1)
        invalid_callbacks = {
            'model_list': copy.deepcopy([row for row in opted['model_list']
                                         if row['model_name'] in ('backend', 'classifier', 'second')]),
            'litellm_settings': {'callbacks': 'bad'},
        }
        with self.assertRaises(ValueError):
            configure_auto(invalid_callbacks, tiers, 'classifier', 'backend', assignment_routing=True)
        for invalid in (dict(routing, assignment_routing='true'), dict(routing, classifier='missing'), dict(routing, default='missing'),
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

    def test_display_name_is_literal_text(self):
        routes = [dict(self.routes[0], fallbacks=[], name='Primary (included)')]
        _, client = generate(self.profiles, routes, environ=self.env)
        model = client['providers']['local-gateway']['models']['work']
        self.assertEqual(model['name'], 'Primary (included)')
        for name in ({'max_budget': 285, 'api_key': 'fixture-secret'},
                     '{env:ALPHA}', 'Primary {file:private.txt}'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'invalid display name'):
                generate(self.profiles, [dict(routes[0], name=name)], environ=self.env)

    def lead_profiles(self):
        return [dict(profile, paid=False) for profile in self.profiles]

    def lead_routes(self):
        limit = {'context': 256000, 'input': 256000, 'output': 32000}
        return [
            {'alias': 'sol', 'profile': 'alpha', 'model': 'openai/gpt-6.2-sol',
             'effort': 'medium',
             'capabilities': {'image': False, 'tools': True, 'reasoning': 'effort',
                              'efforts': ['low', 'medium', 'high'], 'limit': dict(limit)}},
            {'alias': 'astra', 'profile': 'beta', 'model': 'openai/gpt-6.3-astra',
             'effort': 'high',
             'capabilities': {'image': False, 'tools': True, 'reasoning': 'effort',
                              'efforts': ['low', 'high'], 'limit': dict(limit)}},
        ]

    def test_lead_policy_activates_only_scoped_real_routes(self):
        profiles = self.lead_profiles()
        routes = self.lead_routes()
        policy = {'scoped_models': ['auto', 'work', 'sol', 'astra'],
                  'lead': 'sol', 'adviser': 'astra'}
        gateway, client = generate(profiles, routes, environ=self.env,
                                   lead_policy=policy)
        self.assertEqual(client['plugins'], [{
            'package': './plugins/local-routing',
            'options': {'routingSignals': True, 'leadModel': 'local-gateway/sol',
                        'adviserModel': 'local-gateway/astra'},
        }])
        self.assertEqual([row['model_name'] for row in gateway['model_list']],
                         ['sol', 'astra', 'work', 'auto'])
        self.assertEqual(client['agents']['general'], {'model': 'local-gateway/auto'})
        self.assertEqual(client['agents']['explore'], {'model': 'local-gateway/auto'})
        self.assertEqual(client['agents']['orchestrator'],
                         dict(ORCHESTRATOR_AGENT, model='local-gateway/sol'))
        self.assertEqual(gateway['litellm_settings']['callbacks'],
                         ['work_routing.task_meter'])
        plain, plain_client = generate(profiles, routes, environ=self.env)
        self.assertNotIn('plugins', plain_client)
        self.assertEqual([row['model_name'] for row in plain['model_list']],
                         ['sol', 'astra', 'work', 'auto'])
        self.assertEqual(plain_client['agents']['general'], {'model': 'local-gateway/auto'})
        self.assertEqual(plain_client['agents']['explore'], {'model': 'local-gateway/auto'})
        self.assertEqual(plain_client['agents']['orchestrator'], ORCHESTRATOR_AGENT)

        # Auto-resolution can use custom aliases and omits an absent/ineligible adviser.
        renamed = copy.deepcopy(routes)
        renamed[0]['alias'] = 'lead-sol'
        renamed[1]['alias'] = 'adviser-astra'
        renamed[1]['model'] = 'openai/gpt-6.2-astra'
        gateway, client = generate(profiles, renamed, environ=self.env,
                                   lead_policy={'scoped_models': [
                                       'auto', 'work', 'lead-sol', 'adviser-astra']})
        self.assertEqual(client['plugins'], [{
            'package': './plugins/local-routing',
            'options': {'routingSignals': True, 'leadModel': 'local-gateway/lead-sol'},
        }])
        self.assertEqual([row['model_name'] for row in gateway['model_list']],
                         ['lead-sol', 'adviser-astra', 'work', 'auto'])
        self.assertEqual(client['agents']['orchestrator']['model'],
                         'local-gateway/lead-sol')

        # Explicit alias choices work while unauthorized/absent lead candidates keep old behavior.
        explicit_routes = copy.deepcopy(routes)
        explicit_routes[0]['alias'] = 'primary-sol'
        explicit_routes[1]['alias'] = 'secondary-astra'
        _, client = generate(profiles, explicit_routes, environ=self.env,
                             lead_policy={'scoped_models': ['auto', 'work', 'primary-sol',
                                                            'secondary-astra'],
                                          'lead': 'primary-sol',
                                          'adviser': 'secondary-astra'})
        self.assertEqual(client['plugins'][0]['options']['leadModel'],
                         'local-gateway/primary-sol')
        self.assertEqual(client['plugins'][0]['options']['adviserModel'],
                         'local-gateway/secondary-astra')
        self.assertEqual(client['agents']['orchestrator']['model'],
                         'local-gateway/primary-sol')
        _, client = generate(profiles, routes, environ=self.env,
                             lead_policy={'scoped_models': ['auto', 'work']})
        self.assertNotIn('plugins', client)

    def test_lead_policy_separate_provider_isolates_lead_and_adviser(self):
        profiles = self.lead_profiles()
        routes = self.lead_routes()
        policy = {'scoped_models': ['auto', 'work', 'sol', 'astra'],
                  'lead': 'sol', 'adviser': 'astra', 'separate_provider': True}
        gateway, client = generate(profiles, routes, environ=self.env,
                                   lead_policy=policy)
        providers = client['providers']
        self.assertEqual(set(providers), {'local-gateway', 'local-orchestrator'})
        self.assertEqual(set(providers['local-gateway']['models']), {'work', 'auto'})
        self.assertEqual(set(providers['local-orchestrator']['models']), {'sol', 'astra'})
        orchestrator = providers['local-orchestrator']
        self.assertEqual(orchestrator['settings'], {
            'baseURL': 'http://127.0.0.1:4412/v1',
            'apiKey': '{env:OPENCODE_ORCHESTRATOR_KEY}',
        })
        self.assertEqual(orchestrator['env'], ['OPENCODE_ORCHESTRATOR_KEY'])
        self.assertEqual(orchestrator['package'], providers['local-gateway']['package'])
        self.assertEqual(client['model'], 'local-gateway/auto')
        self.assertEqual(client['default_agent'], 'orchestrator')
        self.assertEqual(client['agents']['general'], {'model': 'local-gateway/auto'})
        self.assertEqual(client['agents']['explore'], {'model': 'local-gateway/auto'})
        self.assertEqual(client['agents']['orchestrator']['model'],
                         'local-orchestrator/sol')
        self.assertEqual(client['plugins'], [{
            'package': './plugins/local-routing',
            'options': {'routingSignals': True,
                        'leadModel': 'local-orchestrator/sol',
                        'adviserModel': 'local-orchestrator/astra'},
        }])
        self.assertEqual(client['policies'], [
            {'action': 'provider.use', 'resource': '*', 'effect': 'deny'},
            {'action': 'provider.use', 'resource': 'local-gateway', 'effect': 'allow'},
            {'action': 'provider.use', 'resource': 'local-orchestrator', 'effect': 'allow'},
        ])
        for alias in ('sol', 'astra'):
            self.assertIn('limit', orchestrator['models'][alias])
        self.assertEqual([row['model_name'] for row in gateway['model_list']],
                         ['sol', 'astra', 'work', 'auto'])

        # Without an eligible adviser only the lead is exposed by the new provider.
        _, only_lead = generate(
            profiles, routes[:1], environ=self.env,
            lead_policy={'scoped_models': ['auto', 'work', 'sol'],
                         'lead': 'sol', 'separate_provider': True})
        self.assertEqual(set(only_lead['providers']['local-orchestrator']['models']),
                         {'sol'})
        self.assertEqual(only_lead['plugins'][0]['options']['leadModel'],
                         'local-orchestrator/sol')
        self.assertNotIn('adviserModel', only_lead['plugins'][0]['options'])

        # Absent or false keeps the previous single-provider behavior.
        for absent in (None, False):
            extra = {} if absent is None else {'separate_provider': absent}
            _, plain = generate(profiles, routes, environ=self.env,
                                lead_policy={'scoped_models': ['auto', 'work', 'sol',
                                                               'astra'],
                                             'lead': 'sol', 'adviser': 'astra',
                                             **extra})
            self.assertEqual(set(plain['providers']), {'local-gateway'})
            self.assertEqual(set(plain['providers']['local-gateway']['models']),
                             {'auto', 'work', 'sol', 'astra'})
            self.assertEqual(plain['agents']['orchestrator']['model'],
                             'local-gateway/sol')
            self.assertEqual(plain['plugins'][0]['options']['leadModel'],
                             'local-gateway/sol')

    def test_lead_policy_compares_reachable_destinations_and_separate_fallbacks(self):
        profiles = self.lead_profiles()
        limit = {'context': 128000, 'output': 16000}

        def destination(alias, model, *, effort=None, fallbacks=()):
            route = {'alias': alias, 'profile': 'beta', 'model': model,
                     'fallbacks': list(fallbacks),
                     'capabilities': {'tools': True, 'limit': dict(limit)}}
            if effort is not None:
                route['effort'] = effort
            return route

        # A lead fallback chain whose actual model overlaps the adviser is rejected.
        routes = self.lead_routes()
        routes[0]['fallbacks'] = ['mid']
        routes.extend([
            destination('mid', 'openai/mid-model', effort='medium', fallbacks=['tail']),
            destination('tail', 'openai/gpt-6.3-astra', effort='medium'),
        ])
        scoped = ['auto', 'work', 'sol', 'astra', 'mid', 'tail']
        with self.assertRaisesRegex(ValueError, 'distinct actual model identities'):
            generate(profiles, routes, environ=self.env,
                     lead_policy={'scoped_models': scoped, 'lead': 'sol', 'adviser': 'astra'})
        # Distinct fallback chains keep working outside separate_provider.
        routes[-1]['model'] = 'openai/tail-model'
        gateway, client = generate(profiles, routes, environ=self.env,
                                   lead_policy={'scoped_models': scoped, 'lead': 'sol',
                                                'adviser': 'astra'})
        self.assertEqual(client['agents']['orchestrator']['model'], 'local-gateway/sol')
        self.assertEqual(client['plugins'][0]['options']['adviserModel'], 'local-gateway/astra')
        self.assertIn({'sol': ['mid']}, gateway['router_settings']['fallbacks'])
        self.assertIn({'mid': ['tail']}, gateway['router_settings']['fallbacks'])

        # An adviser fallback whose actual model overlaps the lead is rejected.
        routes = self.lead_routes()
        routes[1]['fallbacks'] = ['tail']
        routes.append(destination('tail', 'openai/gpt-6.2-sol', effort='medium'))
        with self.assertRaisesRegex(ValueError, 'distinct actual model identities'):
            generate(profiles, routes, environ=self.env,
                     lead_policy={'scoped_models': ['auto', 'work', 'sol', 'astra', 'tail'],
                                  'lead': 'sol', 'adviser': 'astra'})

        # Direct basename overlap remains rejected, including different providers.
        direct = self.lead_routes()
        direct[0]['model'] = 'alpha/shared'
        direct[1]['model'] = 'beta/shared'
        with self.assertRaisesRegex(ValueError, 'distinct actual model identities'):
            generate(profiles, direct, environ=self.env,
                     lead_policy={'scoped_models': ['auto', 'work', 'sol', 'astra'],
                                  'lead': 'sol', 'adviser': 'astra'})

        # separate_provider authorizes only the exact lead/adviser aliases, never fallbacks.
        for index in (0, 1):
            with self.subTest(role=('lead', 'adviser')[index]):
                routes = self.lead_routes()
                routes[index]['fallbacks'] = ['tail']
                routes.append(destination('tail', 'openai/tail-model',
                                          effort='medium' if index == 0 else None))
                policy = {'scoped_models': ['auto', 'work', 'sol', 'astra', 'tail'],
                          'lead': 'sol', 'adviser': 'astra'}
                with self.assertRaisesRegex(ValueError, 'cannot use fallback aliases'):
                    generate(profiles, routes, environ=self.env,
                             lead_policy=dict(policy, separate_provider=True))
                _, client = generate(profiles, routes, environ=self.env,
                                     lead_policy=dict(policy, separate_provider=False))
                self.assertEqual(set(client['providers']['local-gateway']['models']),
                                 {'auto', 'work', 'sol', 'astra', 'tail'})

    def test_lead_policy_validation_fails_closed(self):
        profiles = self.lead_profiles()
        base_routes = self.lead_routes()
        good = {'scoped_models': ['auto', 'work', 'sol', 'astra']}
        invalid_cases = []

        def add(policy, routes=None, **kwargs):
            if isinstance(policy, dict) and kwargs:
                policy = {**policy, **kwargs}
                kwargs = {}
            invalid_cases.append((policy, base_routes if routes is None else routes, kwargs))

        add([])
        add({})
        add({'scoped_models': 'auto'})
        add({'scoped_models': []})
        add({'scoped_models': ['*']})
        add({'scoped_models': ['auto', 's*']})
        add({'scoped_models': ['auto', 'auto']})
        add({'scoped_models': ['auto', 'work'], 'lead': 'missing'})
        add({'scoped_models': ['auto', 'work', 'sol', 'astra'], 'lead': 'missing'})
        add({'scoped_models': ['auto', 'work', 'astra'], 'lead': 'sol'})
        add({'scoped_models': ['auto', 'work', 'sol'], 'adviser': 'astra'})
        add(dict(good, adviser='missing'))
        add({'scoped_models': ['auto', 'work'], 'separate_provider': True})
        add(dict(good, separate_provider='true'))
        add({'scoped_models': ['work', 'sol', 'astra'], 'lead': 'sol',
             'separate_provider': True})

        routes = copy.deepcopy(base_routes)
        routes[0]['effort'] = 'high'
        add(good, routes)
        routes = copy.deepcopy(base_routes)
        del routes[0]['effort']
        add(good, routes)
        routes = copy.deepcopy(base_routes)
        routes[0]['capabilities']['tools'] = False
        add(good, routes)
        routes = copy.deepcopy(base_routes)
        del routes[0]['capabilities']['limit']
        add(good, routes)
        add(dict(good, lead='sol', adviser='sol'))
        add({'scoped_models': ['sol', 'astra'], 'lead': 'sol'})
        chat_routes = copy.deepcopy(base_routes)
        chat_routes[0]['model'] = 'chatgpt/gpt-6.2-sol'
        chat_routes[1]['model'] = 'chatgpt/gpt-6.3-astra'
        gateway, client = generate(profiles, chat_routes, environ=self.env,
                                   lead_policy={'scoped_models': ['auto', 'sol', 'astra'], 'lead': 'sol'},
                                   allow_paid=False, recovery=True)
        self.assertTrue(gateway['model_list'][0]['model_info']['id'].endswith('.sol'))
        self.assertEqual(gateway['model_list'][0]['litellm_params']['model'], 'chatgpt/gpt-6.2-sol')
        self.assertEqual(gateway['model_list'][0]['litellm_params']['reasoning_effort'], 'medium')
        self.assertEqual(client['agents']['orchestrator']['model'],
                         'local-gateway/sol')
        self.assertEqual(client['plugins'][0]['options']['adviserModel'],
                         'local-gateway/astra')

        routes = copy.deepcopy(base_routes)
        routes[0]['alias'] = 'work'
        add({'scoped_models': ['auto', 'work', 'astra'], 'lead': 'work'}, routes)

        routes = copy.deepcopy(base_routes)
        routes[0]['fallbacks'] = ['backup']
        backup = {'alias': 'backup', 'profile': 'beta', 'model': 'openai/backup',
                  'capabilities': {'tools': True, 'limit': {'context': 128000,
                                                            'output': 16000}}}
        add(good, [*routes, backup], lead='sol')
        add(dict(good, scoped_models=[*good['scoped_models'], 'backup']),
            [*routes, {**backup, 'capabilities': {'tools': True}}], lead='sol')

        routes = copy.deepcopy(base_routes)
        routes[0]['fallbacks'] = ['backup']
        add(dict(good, scoped_models=[*good['scoped_models'], 'backup']),
            [*routes, {**backup, 'effort': 'low',
                       'capabilities': {'tools': True, 'limit': {'context': 128000,
                                                                 'output': 16000}}}],
            lead='sol')

        routes = copy.deepcopy(base_routes)
        routes[1]['capabilities']['tools'] = False
        _, client = generate(profiles, routes, environ=self.env,
                             lead_policy=dict(good, lead='sol'))
        self.assertEqual(client['plugins'][0]['options']['adviserModel'],
                         'local-gateway/astra')
        _, client = generate(profiles, routes, environ=self.env,
                             lead_policy=dict(good, lead='sol', adviser='astra'))
        self.assertEqual(client['plugins'][0]['options']['adviserModel'],
                         'local-gateway/astra')

        with self.assertRaises(ValueError):
            generate(self.profiles, base_routes, environ=self.env,
                     lead_policy={'scoped_models': ['auto', 'work', 'sol'], 'lead': 'sol'})
        undeclared = [dict(profile) for profile in self.profiles]
        for profile in undeclared:
            profile['paid'] = False
        del undeclared[0]['paid']
        with self.assertRaises(ValueError):
            generate(undeclared, base_routes, environ=self.env,
                     lead_policy={'scoped_models': ['auto', 'work', 'sol'], 'lead': 'sol'})

        claude = {'alias': 'claude', 'profile': 'beta',
                  'model': 'anthropic/claude-sonnet-5-5',
                  'capabilities': {'tools': True, 'limit': {'context': 200000,
                                                            'output': 16000}}}
        with self.assertRaisesRegex(ValueError, 'subscription-only'):
            generate(profiles, [base_routes[0], claude], environ=self.env,
                     subscription_only=True,
                     lead_policy={'scoped_models': ['auto', 'work', 'sol', 'claude'],
                                  'lead': 'claude'})
        fallback_routes = copy.deepcopy(base_routes)
        fallback_routes[0]['fallbacks'] = ['claude']
        filtered_claude = {**claude, 'capabilities': {**claude['capabilities'], 'tools': False}}
        _, client = generate(profiles, [*fallback_routes, filtered_claude], environ=self.env,
                             subscription_only=True,
                             lead_policy={'scoped_models': ['auto', 'work', 'sol', 'astra'],
                                          'lead': 'sol'})
        self.assertEqual(client['plugins'][0]['options']['leadModel'],
                         'local-gateway/sol')

        for policy, routes, kwargs in invalid_cases:
            with self.subTest(policy=policy, routes=routes, kwargs=kwargs):
                with self.assertRaises(ValueError):
                    generate(profiles, routes, environ=self.env,
                             lead_policy=policy, **kwargs)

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
