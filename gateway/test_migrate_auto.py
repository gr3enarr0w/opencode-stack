import copy
import json
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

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
        self.assertEqual({r['model_name'] for r in result['model_list']}, {'safe', 'second', 'classifier', 'auto'})
        self.assertEqual(result['router_settings']['model_group_alias'], {'work': 'auto'})

    def test_redirect_collision(self):
        for name in ('auto', 'work'):
            self.config['router_settings'] = {'model_group_alias': {name: 'second'}}
            with self.assertRaisesRegex(ValueError, 'collision'):
                plan(self.config, self.clients, **self.args)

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


class AuditedMigrationCLI(unittest.TestCase):
    secret = 'fixture-secret-do-not-record'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.config, self.client, self.spec, self.plist, self.launcher, self.evidence = (
            root / name for name in ('gateway.yaml', 'active.json', 'spec.json', 'job.plist', 'launcher', 'preview.json')
        )
        self.before_roster, self.roster = root / 'before.json', root / 'after.json'
        row = {'model_name': 'safe', 'litellm_params': {
            'model': 'openai/safe', 'api_base': 'http://127.0.0.1:1/v1', 'api_key': self.secret,
        }}
        self.config.write_text(yaml.safe_dump({
            'model_list': [row, {**row, 'model_name': 'work'},
                           {'model_name': 'second', 'litellm_params': {
                               **row['litellm_params'], 'model': 'openai/second',
                           }}],
            'general_settings': {'master_key': self.secret},
            'litellm_settings': {'success_callback': ['fixture-accounting']},
        }))
        self.write_json(self.client, {
            'model': 'local-gateway/work', 'permissions': {'edit': 'ask'}, 'session': {'fixture': True},
            'providers': {'local-gateway': {
                'package': '@opencode/ai/providers/openai-compatible',
                'settings': {'baseURL': 'http://127.0.0.1:4412/v1', 'apiKey': '{env:OPENCODE_GATEWAY_KEY}'},
                'models': {'safe': {'name': 'Safe'}, 'work': {'name': 'Work'}},
            }},
        })
        self.write_json(self.spec, {
            'allowed': ['safe', 'second'], 'tiers': {'SIMPLE': ['safe'], 'MEDIUM': ['safe'],
                                                    'COMPLEX': ['second'], 'REASONING': ['second']},
            'classifier_row': {'model_name': 'classifier', 'litellm_params': {
                'model': 'strands_decider/classifier', 'api_base': 'http://127.0.0.1:2/v1',
            }}, 'default': 'safe', 'replace_static': 'safe',
        })
        self.job = {'ProgramArguments': ['/fixture/litellm', '-c', self.config.name, '-p', '4412'],
                    'WorkingDirectory': str(root),
                    'EnvironmentVariables': {'OPENCODE_CONFIG': self.client.name, 'TOKEN': self.secret}}
        self.plist.write_bytes(plistlib.dumps(self.job))
        self.launcher.write_text(self.secret)
        self.launcher.chmod(0o600)
        self.write_json(self.before_roster, self.models('work', 'safe'))
        self.write_json(self.roster, self.models('auto', 'work', 'safe'))
        self.files = (self.config, self.client)
        self.original = self.snapshot()
        self.session = root / 'existing-session.json'
        self.session_bytes = b'{"session":"fixture-session","messages":["prior turn"]}\n'
        self.session.write_bytes(self.session_bytes)
        self.argv = [self.config, self.spec, self.client, '--plist', self.plist,
                     '--before-roster', self.before_roster, '--evidence', self.evidence]

    @staticmethod
    def write_json(path, value):
        path.write_text(json.dumps(value))

    @staticmethod
    def models(*names):
        return {'data': [{'id': name} for name in names]}

    def snapshot(self):
        return [path.read_bytes() for path in self.files]

    def cli(self, *options, status=0, message, launcher=True):
        argv = [*self.argv, *options]
        if launcher:
            argv += ['--launcher', self.launcher]
        result = subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('migrate_auto.py')),
                                 *map(str, argv)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertIn(message, result.stderr if status else result.stdout)
        self.assertNotIn(self.secret, result.stdout + result.stderr)
        self.assertNotIn(str(self.config.parent), result.stdout + result.stderr)

    def test_preview_apply_verify_rollback(self):
        self.cli(message='Preview passed')
        self.assertEqual(self.original, self.snapshot())
        self.assertEqual(self.evidence.stat().st_mode & 0o777, 0o600)
        evidence = self.evidence.read_text()
        self.assertNotIn(self.secret, evidence)
        self.assertNotIn(str(self.config.parent), evidence)
        self.cli('--apply', message='Applied reviewed migration')
        old = json.loads(self.original[1])
        current = json.loads(self.client.read_bytes())
        self.assertEqual(current['providers']['local-gateway']['models'].pop('auto'), {'name': 'Auto'})
        self.assertEqual(current, old)
        original_config = yaml.safe_load(self.original[0])
        applied_config = yaml.safe_load(self.config.read_bytes())
        self.assertEqual(applied_config['general_settings'], original_config['general_settings'])
        self.assertEqual(applied_config['litellm_settings']['success_callback'],
                         original_config['litellm_settings']['success_callback'])
        for path in self.files:
            self.assertEqual(path.with_suffix(path.suffix + '.bak').stat().st_mode & 0o777, 0o600)
        applied = self.snapshot()
        self.cli('--verify', '--roster', self.roster, message='Audit passed')
        self.assertEqual(applied, self.snapshot())
        self.assertEqual(self.session.read_bytes(), self.session_bytes)
        self.cli('--rollback', message='Rollback verified')
        self.assertEqual(self.original, self.snapshot())
        self.assertEqual(self.session.read_bytes(), self.session_bytes)

    def test_consolidate_existing_dynamic_pair(self):
        spec = json.loads(self.spec.read_bytes())
        config, clients = plan(yaml.safe_load(self.config.read_bytes()),
                               [json.loads(self.client.read_bytes())], **spec)
        auto = next(r for r in config['model_list'] if r['model_name'] == 'auto')
        config['router_settings'].pop('model_group_alias')
        work = copy.deepcopy(auto)
        work['model_name'] = 'work'
        config['model_list'].append(work)
        spec.pop('replace_static')
        spec['consolidate_dynamic'] = True
        self.write_json(self.spec, spec)
        self.write_json(self.client, clients[0])
        self.before_roster.write_bytes(self.roster.read_bytes())
        work['litellm_params']['complexity_router_default_model'] = 'second'
        self.config.write_text(yaml.safe_dump(config))
        self.cli(status=1, message='Migration failed')
        self.assertFalse(self.evidence.exists())
        work['litellm_params'] = copy.deepcopy(auto['litellm_params'])
        self.config.write_text(yaml.safe_dump(config))
        original = self.snapshot()
        self.cli(message='Preview passed')
        self.assertEqual(original, self.snapshot())
        self.cli('--apply', message='Applied reviewed migration')
        actual = yaml.safe_load(self.config.read_bytes())
        self.assertEqual(actual['model_list'], config['model_list'][:-1])
        self.assertEqual(actual['router_settings']['model_group_alias'], {'work': 'auto'})
        self.cli('--verify', '--roster', self.roster, message='Audit passed')
        self.cli('--rollback', message='Rollback verified')
        self.assertEqual(original, self.snapshot())

    def test_refuses_preview_endpoint_mismatch_and_launcher_permissions(self):
        self.launcher.chmod(0o644)
        self.cli(status=1, message='non-private')
        self.job['ProgramArguments'][-1] = '4413'
        self.plist.write_bytes(plistlib.dumps(self.job))
        self.cli(status=1, message='loopback gateway', launcher=False)
        self.assertFalse(self.evidence.exists())
        self.assertEqual(self.original, self.snapshot())

    def test_apply_requires_reviewed_preview(self):
        self.cli('--apply', status=1, message='Migration failed')
        self.assertEqual(self.original, self.snapshot())
        self.assertFalse(list(self.config.parent.glob('*.bak')))

    def test_refuses_apply_after_inputs_drift(self):
        self.cli(message='Preview passed')
        for path in (self.config, self.client, self.plist, self.launcher, self.before_roster, self.spec):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b'\n')
                current = self.snapshot()
                self.cli('--apply', status=1, message='since preview')
                self.assertEqual(current, self.snapshot())
                path.write_bytes(original)
        self.assertFalse(list(self.config.parent.glob('*.bak')))

    def test_verify_and_rollback_refuse_drift(self):
        self.cli(message='Preview passed', launcher=False)
        self.cli('--apply', message='Applied', launcher=False)
        self.write_json(self.roster, self.models('work', 'safe'))
        self.cli('--verify', '--roster', self.roster, status=1, message='missing auto/work', launcher=False)
        self.write_json(self.roster, self.models('auto', 'work', 'safe', 'classifier'))
        self.cli('--verify', '--roster', self.roster, status=1, message='concrete grants changed', launcher=False)
        self.write_json(self.roster, self.models('auto', 'work', 'safe'))
        applied = self.config.read_bytes()
        config = yaml.safe_load(applied)
        config['router_settings']['model_group_alias']['work'] = 'second'
        self.config.write_text(yaml.safe_dump(config))
        self.cli('--verify', '--roster', self.roster, status=1, message='files changed', launcher=False)
        self.config.write_bytes(applied)
        self.client.write_bytes(self.client.read_bytes() + b'\n')
        drifted = self.snapshot()
        self.cli('--verify', '--roster', self.roster, status=1, message='files changed', launcher=False)
        self.cli('--rollback', status=1, message='files changed', launcher=False)
        self.assertEqual(drifted, self.snapshot())

    def test_preview_refuses_to_drop_existing_alias_access_groups(self):
        config = yaml.safe_load(self.config.read_bytes())
        work = next(row for row in config['model_list'] if row['model_name'] == 'work')
        work['model_info'] = {'access_groups': ['existing-scope']}
        self.config.write_text(yaml.safe_dump(config))
        self.cli(status=1, message='existing alias access restrictions', launcher=False)
        self.assertFalse(self.evidence.exists())

    def test_rollback_refuses_changed_backup(self):
        self.cli(message='Preview passed', launcher=False)
        self.cli('--apply', message='Applied', launcher=False)
        backup = self.config.with_suffix('.yaml.bak')
        backup.write_bytes(backup.read_bytes() + b'\n')
        applied = self.snapshot()
        self.cli('--rollback', status=1, message='backups changed', launcher=False)
        self.assertEqual(applied, self.snapshot())


if __name__ == '__main__':
    unittest.main()
