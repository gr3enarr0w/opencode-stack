"""Exercise the setup CLI with disposable homes, profiles, and LaunchAgent templates."""

import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().with_name('setup_mac.py')
SECRET = 'fixture-provider-secret-9'
LABEL = 'local.opencodestack.litellm'


class SetupMacTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.gateway = self.root / 'gateway with spaces'
        self.gateway.mkdir()
        self.template = self.gateway / (LABEL + '.plist')
        self.template.write_bytes(plistlib.dumps({
            'Label': LABEL,
            'ProgramArguments': ['/bin/sh', '__OPENCODE_STACK_GATEWAY__/run.sh'],
        }))
        self.profile = self.root / 'providers.json'
        self.profile.write_text(json.dumps({
            'profiles': [{
                'id': 'fixture', 'connected': True, 'operator': 'local operator',
                'account': 'test account', 'endpoint': 'http://127.0.0.1:12345/v1',
                'api_key_env': 'SETUP_TEST_PROVIDER_KEY',
            }],
            'routes': [{'alias': 'local-chat', 'profile': 'fixture', 'model': 'openai/local-chat'}],
        }), encoding='utf-8')
        self.destination = self.root / 'prepared'

    def run_cli(self, *args, status=0):
        env = dict(os.environ, HOME=str(self.home), SETUP_TEST_PROVIDER_KEY=SECRET)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), '--home', str(self.home), '--gateway', str(self.gateway),
             *map(str, args)], cwd=self.root, env=env, capture_output=True, text=True, timeout=10,
        )
        transcript = result.stdout + result.stderr
        self.assertNotIn(SECRET, transcript)
        self.assertNotIn(str(self.root), transcript)
        self.assertEqual(result.returncode, status, transcript)
        return result

    def test_fresh_preview_and_prepare(self):
        initial = set(self.root.iterdir())
        report = json.loads(self.run_cli().stdout)
        self.assertEqual(report['mode'], 'preview')
        self.assertEqual(report['installation'], 'fresh')
        report = json.loads(self.run_cli('--profile', self.profile).stdout)
        self.assertEqual(report['routing'], 'fixed')
        self.assertEqual(set(self.root.iterdir()), initial)
        self.assertEqual(list(self.home.iterdir()), [])

        report = json.loads(self.run_cli('--profile', self.profile, '--prepare', self.destination).stdout)
        self.assertEqual(report['mode'], 'prepared')
        self.assertEqual(report['launchagents'], 1)
        self.assertEqual(set(self.root.iterdir()), initial | {self.destination})
        self.assertEqual(list(self.home.iterdir()), [])
        agents = self.destination / 'LaunchAgents'
        self.assertEqual({p.name for p in self.destination.iterdir()},
                         {'LaunchAgents', 'litellm.json', 'opencode.json'})
        self.assertEqual({p.name for p in agents.iterdir()}, {self.template.name})
        for directory in (self.destination, agents):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for path in (self.destination / 'litellm.json', self.destination / 'opencode.json',
                     agents / self.template.name):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn(SECRET.encode(), path.read_bytes())
        litellm = json.loads((self.destination / 'litellm.json').read_bytes())
        models = {row['model_name']: row['litellm_params'] for row in litellm['model_list']}
        self.assertEqual(models['work'], models['auto'])
        self.assertEqual(models['auto']['api_key'], 'os.environ/SETUP_TEST_PROVIDER_KEY')
        client = json.loads((self.destination / 'opencode.json').read_bytes())
        self.assertEqual(client['model'], 'local-gateway/auto')
        self.assertEqual(client['providers']['local-gateway']['settings']['apiKey'],
                         '{env:OPENCODE_GATEWAY_KEY}')
        rendered = plistlib.loads((agents / self.template.name).read_bytes())
        self.assertEqual(rendered['ProgramArguments'][1], str(self.gateway / 'run.sh'))

    def test_existing_install_requires_explicit_trial_and_is_preserved(self):
        # Existing installation detection must not rely on finding an OpenCode profile.
        private = self.home / '.config/rex/gateway-private'
        private.mkdir(parents=True)
        env_file = private / 'gateway.env'
        env_file.write_text(SECRET, encoding='utf-8')
        installed = self.home / 'Library/LaunchAgents' / self.template.name
        installed.parent.mkdir(parents=True)
        installed.write_bytes(b'untracked LaunchAgent')
        before = set(self.home.rglob('*'))
        report = json.loads(self.run_cli().stdout)
        self.assertEqual(report['installation'], 'existing')
        self.assertEqual(report['preflight']['profile_status'], 'fresh')
        self.assertEqual(set(report['options']), {'upgrade', 'cleanup', 'trial'})
        args = ('--profile', self.profile)
        self.run_cli(*args, '--prepare', self.destination, status=1)
        self.assertFalse(self.destination.exists())
        self.run_cli(*args, '--trial', '--prepare', private / 'stage', status=1)
        self.run_cli(*args, '--trial', '--prepare', installed.parent / 'stage', status=1)
        self.assertEqual(set(self.home.rglob('*')), before)

        config = self.home / '.config/opencode/opencode.jsonc'
        config.parent.mkdir()
        config.write_bytes(b'// user config\n{"model": "existing/model"}\n')
        before = set(self.home.rglob('*'))
        report = json.loads(self.run_cli(*args, '--trial', '--prepare', self.destination).stdout)
        self.assertEqual(report['mode'], 'prepared')
        self.assertEqual(report['preflight']['profile_status'], 'untracked')
        self.assertEqual(set(self.home.rglob('*')), before)
        self.assertEqual(config.read_bytes(), b'// user config\n{"model": "existing/model"}\n')
        self.assertEqual(env_file.read_text(encoding='utf-8'), SECRET)
        self.assertEqual(installed.read_bytes(), b'untracked LaunchAgent')

    def test_failed_generation_or_render_leaves_no_stage_and_can_retry(self):
        args = ('--profile', self.profile, '--prepare', self.destination)
        original_profile = self.profile.read_bytes()
        data = json.loads(original_profile)
        data['routes'][0]['alias'] = SECRET + ' with spaces'
        self.profile.write_text(json.dumps(data), encoding='utf-8')
        result = self.run_cli(*args, status=1)
        self.assertIn('Cannot generate provider configs', result.stderr)
        self.assertFalse(self.destination.exists())
        self.profile.write_bytes(original_profile)

        original_template = self.template.read_bytes()
        self.template.write_bytes(b'invalid plist: ' + SECRET.encode())
        result = self.run_cli(*args, status=1)
        self.assertIn('Cannot stage LaunchAgents', result.stderr)
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.home.iterdir()), [])
        self.template.write_bytes(original_template)
        self.run_cli(*args)

    def test_rerun_refuses_to_reuse_existing_stage(self):
        args = ('--profile', self.profile, '--prepare', self.destination)
        self.run_cli(*args)
        client = self.destination / 'opencode.json'
        client.write_bytes(b'retained local changes')
        result = self.run_cli(*args, status=1)
        self.assertIn('Staging path already exists', result.stderr)
        self.assertEqual(client.read_bytes(), b'retained local changes')
        self.assertEqual(list(self.home.iterdir()), [])

    def test_rejects_linked_destination_and_unsafe_parent(self):
        target = self.root / 'other'
        target.mkdir()
        self.destination.symlink_to(target, target_is_directory=True)
        self.run_cli('--profile', self.profile, '--prepare', self.destination, status=1)
        self.assertTrue(self.destination.is_symlink())
        linked_parent = self.root / 'linked'
        linked_parent.symlink_to(target, target_is_directory=True)
        self.run_cli('--profile', self.profile, '--prepare', linked_parent / 'stage', status=1)
        target.chmod(0o777)
        self.run_cli('--profile', self.profile, '--prepare', target / 'stage', status=1)
        self.assertEqual(list(target.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
