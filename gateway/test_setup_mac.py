"""Exercise the setup CLI with disposable homes, profiles, and LaunchAgent templates."""

from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

from managed_jobs import BACKUP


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

    def run_cli(self, *args, status=0, overrides=None):
        env = dict(os.environ, HOME=str(self.home), SETUP_TEST_PROVIDER_KEY=SECRET)
        for name in ('OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT', 'XDG_CONFIG_HOME'):
            env.pop(name, None)
        env.update(overrides or {})
        result = subprocess.run(
            [sys.executable, str(SCRIPT), '--home', str(self.home), '--gateway', str(self.gateway),
             *map(str, args)], cwd=self.root, env=env, capture_output=True, text=True,
            timeout=40 if '--prerequisites' in args else 10,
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
                         {'LaunchAgents', 'LaunchAgents.ownership.json', 'configs.ownership.json',
                          'litellm.json', 'opencode.json'})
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

    def test_profile_subscription_only_filters_fallbacks_and_keeps_direct_rows(self):
        self.profile.write_text(json.dumps({
            'profiles': [
                {'id': 'local', 'connected': True, 'operator': 'local operator',
                 'account': 'test account', 'endpoint': 'http://127.0.0.1:12345/v1',
                 'api_key_env': 'SETUP_TEST_PROVIDER_KEY'},
                {'id': 'claude', 'connected': True, 'paid': False,
                 'operator': 'anthropic operator', 'account': 'subscription account',
                 'endpoint': 'https://api.anthropic.com/v1'},
            ],
            'routes': [
                {'alias': 'local-chat', 'profile': 'local', 'model': 'openai/local-chat',
                 'fallbacks': ['claude-sonnet']},
                {'alias': 'claude-sonnet', 'profile': 'claude',
                 'model': 'anthropic/claude-sonnet-5-5'},
            ],
            'subscription_only': True,
        }), encoding='utf-8')
        self.run_cli('--profile', self.profile, '--prepare', self.destination)
        litellm = json.loads((self.destination / 'litellm.json').read_bytes())
        rows = {row['model_name']: row for row in litellm['model_list']}
        self.assertEqual(rows['claude-sonnet']['litellm_params']['model'],
                         'anthropic/claude-sonnet-5-5')
        self.assertNotIn('api_key', rows['claude-sonnet']['litellm_params'])
        fallbacks = litellm['router_settings']['fallbacks']
        self.assertTrue(all(not target.startswith('claude-')
                            for entry in fallbacks
                            for targets in entry.values()
                            for target in targets))
        plan = json.loads(self.run_cli('--stage', self.destination,
                                       '--profile', self.profile).stdout)
        self.assertEqual(plan['staged_configs'], 'match generated profile')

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

    def test_managed_preview_apply_repeat_and_rollback(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                self.home = self.root / f'home-{existing}'
                self.home.mkdir()
                self.destination = self.root / f'bundle-{existing}'
                retained = {}
                if existing:
                    retained = {
                        '.config/opencode/opencode.jsonc': b'// user config\n{"theme":"local"}\n',
                        '.local/state/opencode/memory': b'user memory',
                        '.config/rex/gateway-private/gateway.env': SECRET.encode(),
                        'Library/LaunchAgents/unrelated.plist': b'unrelated job',
                    }
                    for name, data in retained.items():
                        path = self.home / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(data)
                prepare = ('--profile', self.profile, '--prepare', self.destination)
                self.run_cli(*prepare, *(['--trial'] if existing else []))
                args = ('--stage', self.destination, '--profile', self.profile)
                jobs = self.home / 'Library/LaunchAgents'
                job = jobs / self.template.name
                before = set(self.home.rglob('*'))
                plan = json.loads(self.run_cli(*args).stdout)
                self.assertIn('Would provision:', plan['managed_jobs'])
                self.assertEqual(plan['staged_configs'], 'match generated profile')
                self.assertEqual(set(self.home.rglob('*')), before)
                self.run_cli('--apply', status=1)
                self.assertEqual(set(self.home.rglob('*')), before)
                self.run_cli('--apply', *args)
                self.assertEqual(job.read_bytes(), (self.destination / 'LaunchAgents' / job.name).read_bytes())
                inode = job.stat().st_ino
                self.assertEqual(json.loads(self.run_cli('--apply').stdout)['managed_jobs'],
                                 'All jobs already provisioned.')
                self.assertEqual(job.stat().st_ino, inode)
                for name, data in retained.items():
                    self.assertEqual((self.home / name).read_bytes(), data)
                self.run_cli('--rollback')
                self.assertFalse(job.exists())
                self.assertEqual(json.loads(self.run_cli('--rollback').stdout)['managed_jobs'],
                                 'Batch already rolled back.')
                self.run_cli('--apply', *args, status=1)
                self.assertEqual({str(p.relative_to(self.home)): p.read_bytes()
                                  for p in self.home.rglob('*') if p.is_file() and BACKUP not in p.parts}, retained)

    def test_refuses_unmanaged_stage_and_live_drift(self):
        self.run_cli('--profile', self.profile, '--prepare', self.destination)
        args = ('--stage', self.destination, '--profile', self.profile)
        job = self.home / 'Library/LaunchAgents' / self.template.name
        job.parent.mkdir(parents=True)
        job.write_bytes(b'unmanaged job')
        self.run_cli('--apply', *args, status=1)
        self.assertEqual(job.read_bytes(), b'unmanaged job')
        self.assertFalse((job.parent / BACKUP).exists())
        job.unlink()
        client = self.destination / 'opencode.json'
        original = client.read_bytes()
        client.write_bytes(b'{}')
        self.run_cli('--apply', *args, status=1)
        self.assertFalse(job.exists())
        client.write_bytes(original)
        staged_job = self.destination / 'LaunchAgents' / self.template.name
        original = staged_job.read_bytes()
        staged_job.write_bytes(original + b'\n')
        self.run_cli('--apply', *args, status=1)
        self.assertFalse(job.exists())
        staged_job.write_bytes(original)
        self.run_cli('--apply', *args)
        job.unlink()
        job.write_bytes(b'user replacement')
        self.run_cli(status=1)
        self.run_cli('--rollback', status=1)
        self.assertEqual(job.read_bytes(), b'user replacement')

    def test_stage_config_manifest_refuses_edits_links_and_unsafe_files(self):
        self.run_cli('--profile', self.profile, '--prepare', self.destination)
        manifest = self.destination / 'configs.ownership.json'
        self.assertEqual(stat.S_IMODE(manifest.stat().st_mode), 0o600)
        record = json.loads(manifest.read_bytes())
        self.assertEqual(set(record), {'version', 'files'})
        self.assertEqual(record['version'], 1)
        self.assertEqual(set(record['files']), {'litellm.json', 'opencode.json'})
        for name, digest in record['files'].items():
            self.assertEqual(
                sha256((self.destination / name).read_bytes()).hexdigest(), digest
            )
        self.assertNotIn(SECRET, manifest.read_text(encoding='utf-8'))

        home_before = list(self.home.iterdir())
        preview = json.loads(self.run_cli('--stage', self.destination).stdout)
        self.assertEqual(preview['staged_configs'], 'match stage manifest')
        self.assertTrue(preview['managed_jobs'].startswith('Would provision:'))
        self.assertEqual(list(self.home.iterdir()), home_before)

        client = self.destination / 'opencode.json'
        original = client.read_bytes()
        client.write_bytes(original + b'\n')
        for args in (('--stage', self.destination),
                     ('--apply', '--stage', self.destination)):
            result = self.run_cli(*args, status=1)
            self.assertIn('Cannot verify staged configs', result.stderr)
        self.assertEqual(client.read_bytes(), original + b'\n')
        self.assertEqual(list(self.home.iterdir()), home_before)
        client.write_bytes(original)

        extra = self.root / 'extra-link'
        os.link(client, extra)
        self.run_cli('--stage', self.destination, status=1)
        self.assertEqual(client.read_bytes(), original)
        extra.unlink()

        manifest.chmod(0o644)
        result = self.run_cli('--stage', self.destination, status=1)
        self.assertIn('Cannot verify staged configs', result.stderr)
        self.assertEqual(stat.S_IMODE(manifest.stat().st_mode), 0o644)
        manifest.chmod(0o600)

        sentinel = self.root / 'sentinel'
        sentinel.write_bytes(b'keep sentinel')
        client.unlink()
        client.symlink_to(sentinel)
        self.run_cli('--stage', self.destination, status=1)
        self.assertTrue(client.is_symlink())
        self.assertEqual(sentinel.read_bytes(), b'keep sentinel')
        client.unlink()
        client.write_bytes(original)
        client.chmod(0o600)
        self.run_cli('--stage', self.destination)

        manifest.write_text(json.dumps({'version': 1, 'files': {}}), encoding='utf-8')
        self.run_cli('--stage', self.destination, status=1)
        self.run_cli('--stage', self.destination, '--profile', self.profile, status=1)
        manifest.unlink()
        self.run_cli('--stage', self.destination, status=1)
        self.assertEqual(list(self.home.iterdir()), home_before)

    def test_resumes_from_durable_transaction_markers(self):
        self.run_cli('--profile', self.profile, '--prepare', self.destination)
        self.run_cli('--apply', '--stage', self.destination)
        job = self.home / 'Library/LaunchAgents' / self.template.name
        backup = job.parent / BACKUP
        # Recreate the on-disk state just before the managed job was published.
        (backup / 'applied').rmdir()
        job.unlink()
        self.assertIn('Would finish provisioning', self.run_cli().stdout)
        self.run_cli('--apply')
        self.assertTrue(os.path.samefile(job, backup / job.name))
        (backup / 'rollback').mkdir(mode=0o700)
        self.assertIn('Rollback interrupted', self.run_cli().stdout)
        self.run_cli('--apply', status=1)
        self.assertTrue(job.exists())
        self.run_cli('--rollback')
        self.assertFalse(job.exists())

    def test_prerequisites_reports_missing_tools_and_active_override_without_writes(self):
        result = self.run_cli('--prerequisites', status=1,
                              overrides={'PATH': '', 'OPENCODE_CONFIG': str(self.root / 'custom.json')})
        report = json.loads(result.stdout)
        self.assertEqual(report['mode'], 'prerequisites')
        self.assertEqual(report['client_overrides'], ['OPENCODE_CONFIG'])
        self.assertTrue(any('Missing brew' in message for message in report['findings']))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_prepare_refuses_the_active_config_override_path(self):
        overrides = {'OPENCODE_CONFIG_DIR': str(self.destination)}
        self.run_cli('--profile', self.profile, '--prepare', self.destination, '--trial',
                     overrides=overrides, status=1)
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_health_reads_only_loopback_model_roster(self):
        self.run_cli('--profile', self.profile, '--prepare', self.destination)
        client_path = self.destination / 'opencode.json'
        client = json.loads(client_path.read_bytes())
        requests = []
        roster = ['auto', 'work']

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.command, self.path, self.headers.get('Authorization')))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'data': [{'id': name} for name in roster]}).encode())

            def log_message(self, *_args):
                pass

        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            port = server.server_port
            client['providers']['local-gateway']['settings']['baseURL'] = f'http://127.0.0.1:{port}/v1'
            client_path.write_text(json.dumps(client), encoding='utf-8')
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                args = ('--health', '--stage', self.destination, '--port', port)
                env = {'OPENCODE_GATEWAY_KEY': SECRET}
                self.assertEqual(json.loads(self.run_cli(*args, overrides=env).stdout)['mode'], 'health')
                roster.remove('work')
                self.run_cli(*args, status=1, overrides=env)
                client['model'] = 'different/model'
                client_path.write_text(json.dumps(client), encoding='utf-8')
                self.run_cli(*args, status=1, overrides=env)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(requests, [('GET', '/v1/models', 'Bearer ' + SECRET)] * 2)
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
