import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from migrate_auto import apply_files, plan


class MigrationTests(unittest.TestCase):
    def setUp(self):
        row = {'model_name': 'safe', 'litellm_params': {'model': 'openai/safe', 'api_base': 'http://127.0.0.1:1/v1'}}
        self.config = {'model_list': [row, {**row, 'model_name': 'work'}, {**row, 'model_name': 'second'}], 'general_settings': {'master_key': 'secret'}}
        self.clients = [{'model': 'local-gateway/work', 'providers': {'local-gateway': {'models': {'safe': {'name': 'Safe'}}, 'settings': {'baseURL': 'local'}}}}]
        self.args = dict(allowed=['safe', 'second'], tiers={'SIMPLE': ['safe'], 'MEDIUM': ['safe'], 'COMPLEX': ['second'], 'REASONING': ['second']}, classifier_row={'model_name': 'classifier', 'litellm_params': {'model': 'strands_decider/classifier', 'api_base': 'http://127.0.0.1:2/v1'}}, default='safe', replace_static='safe')

    def test_plan_preserves_inputs_and_settings(self):
        original = copy.deepcopy(self.config)
        result, clients = plan(self.config, self.clients, **self.args)
        self.assertEqual(self.config, original)
        self.assertEqual(result['general_settings'], original['general_settings'])
        self.assertEqual(clients[0]['model'], 'local-gateway/auto')
        self.assertEqual({r['model_name'] for r in result['model_list']}, {'safe', 'second', 'classifier', 'auto', 'work'})

    def test_rejects_unauthorized_and_collision(self):
        with self.assertRaisesRegex(ValueError, 'authorized'):
            plan(self.config, self.clients, **{**self.args, 'allowed': []})
        self.config['model_list'][1]['litellm_params'] = {'model': 'other'}
        with self.assertRaisesRegex(ValueError, 'collision'):
            plan(self.config, self.clients, **self.args)

    def test_transitive_fallbacks_and_client_selection(self):
        row = {'model_name': 'other', 'litellm_params': {'model': 'openai/other'}}
        self.config['model_list'].append(row)
        self.config['router_settings'] = {'fallbacks': [{'safe': ['other']}], 'context_window_fallbacks': [{'other': ['work']}]}
        with self.assertRaisesRegex(ValueError, 'authorized'):
            plan(self.config, self.clients, **{**self.args, 'allowed': ['safe', 'second', 'other']})
        self.config['router_settings'] = {'fallbacks': [{'*': ['safe']}]}
        with self.assertRaisesRegex(ValueError, 'wildcard'):
            plan(self.config, self.clients, **self.args)
        self.config['router_settings'] = {}
        self.clients[0]['model'] = 'other/provider'
        self.clients[0]['providers']['local-gateway']['models'] = {'work': {'capabilities': {'tools': True}}}
        _, clients = plan(self.config, self.clients, **self.args)
        self.assertEqual(clients[0]['model'], 'other/provider')
        self.assertTrue(clients[0]['providers']['local-gateway']['models']['auto']['capabilities']['tools'])

    def test_rejects_blocked_backend_and_client_only_alias(self):
        self.config['model_list'][0]['model_info'] = {'blocked': True}
        with self.assertRaisesRegex(ValueError, 'blocked'):
            plan(self.config, self.clients, **self.args)
        self.config['model_list'][0].pop('model_info')
        self.clients[0]['providers']['local-gateway']['models']['auto'] = {'name': 'Existing'}
        with self.assertRaisesRegex(ValueError, 'collision'):
            plan(self.config, self.clients, **self.args)

    def test_rollback_on_failed_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / 'a', Path(tmp) / 'b'
            a.write_text('a'); b.write_text('b')
            import migrate_auto
            replace = migrate_auto.os.replace
            def fail_second(src, dst):
                if dst == b:
                    raise OSError('injected')
                replace(src, dst)
            with patch('migrate_auto.os.replace', side_effect=fail_second), self.assertRaises(OSError):
                apply_files([(a, 'new a'), (b, 'new b')])
            self.assertEqual((a.read_text(), b.read_text()), ('a', 'b'))


if __name__ == '__main__':
    unittest.main()
