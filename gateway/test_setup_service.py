"""Regressions for private launchd inputs, wrapper wiring, and activation."""

import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest

import managed_jobs
import service_lifecycle
import setup_service
import stage_launchagents


SCRIPT = Path(__file__).resolve().with_name('setup_mac.py')
SECRET = 'setup-service-fixture-secret-13'
LABELS = ('local.opencodestack.litellm', 'local.opencodestack.postgres')


class FakeLaunchctl:
    def __init__(self):
        self.domain = f'gui/{os.getuid()}'
        self.loaded_paths = set()
        self.calls = []

    def loaded(self, path):
        self.calls.append(('print', str(path)))
        return str(path) in self.loaded_paths

    def change(self, path, active):
        self.calls.append(('bootstrap' if active else 'bootout', str(path)))
        if active:
            self.loaded_paths.add(str(path))
        else:
            self.loaded_paths.discard(str(path))

    def mutations(self):
        return [call for call in self.calls if call[0] != 'print']


class SetupServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.gateway = self.root / 'gateway'
        self.gateway.mkdir()
        for label in LABELS:
            role = 'litellm' if label.endswith('litellm') else 'postgres'
            (self.gateway / (label + '.plist')).write_bytes(plistlib.dumps({
                'Label': label,
                'ProgramArguments': [
                    '/bin/sh', '__OPENCODE_STACK_GATEWAY__/run-service.sh', role,
                ],
            }))
        self.profile = self.root / 'providers.json'
        self.profile.write_text(json.dumps({
            'profiles': [{
                'id': 'fixture',
                'connected': True,
                'operator': 'local operator',
                'account': 'service account',
                'endpoint': 'http://127.0.0.1:12345/v1',
                'api_key_env': 'SETUP_SERVICE_PROVIDER_KEY',
            }],
            'routes': [{
                'alias': 'local-chat',
                'profile': 'fixture',
                'model': 'openai/local-chat',
            }],
        }), encoding='utf-8')
        self.stage = self.root / 'stage'
        self.service_dir = setup_service.service_directory(self.home)
        self.record = self.service_dir / setup_service.RECORD_NAME

    def run_cli(self, *args, status=0, overrides=None):
        env = dict(os.environ, HOME=str(self.home), SETUP_SERVICE_PROVIDER_KEY=SECRET)
        for name in (
            'OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT',
            'XDG_CONFIG_HOME', 'OPENCODE_TRIAL_GATEWAY_URL', 'OPENCODE_TRIAL_GATEWAY_KEY',
            'OPENCODE_GATEWAY_KEY', 'OPENCODE_STACK_PROFILE', 'OPENCODE_STACK_LEGACY',
        ):
            env.pop(name, None)
        env.update(overrides or {})
        result = subprocess.run(
            [
                sys.executable, '-B', str(SCRIPT), '--home', str(self.home),
                '--gateway', str(self.gateway), *map(str, args),
            ],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=20,
        )
        transcript = result.stdout + result.stderr
        self.assertNotIn(SECRET, transcript)
        self.assertNotIn(str(self.root), transcript)
        self.assertEqual(result.returncode, status, transcript)
        return result

    def snapshot(self, root):
        result = {}
        for path in sorted(root.rglob('*')):
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                value = ('symlink', os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                value = ('directory', stat.S_IMODE(info.st_mode), info.st_ino)
            else:
                value = (
                    'file', stat.S_IMODE(info.st_mode), info.st_ino, path.read_bytes(),
                )
            result[relative] = value
        return result

    def prepare_and_apply_jobs(self):
        self.run_cli('--profile', self.profile, '--prepare', self.stage)
        self.run_cli('--apply', '--stage', self.stage, '--profile', self.profile)

    def provision(self):
        return json.loads(
            self.run_cli(
                '--provision-service', '--profile', self.profile, '--apply'
            ).stdout
        )

    def prepare_folder(self):
        self.service_dir.mkdir(parents=True, mode=0o700)
        self.service_dir.chmod(0o700)
        return self.service_dir

    def test_prepare_wires_only_the_standard_litellm_job(self):
        report = json.loads(
            self.run_cli('--profile', self.profile, '--prepare', self.stage).stdout
        )
        self.assertEqual(report['mode'], 'prepared')
        self.assertEqual(report['launchagents'], len(LABELS))
        agents = self.stage / 'LaunchAgents'
        wrapper = setup_service.wrapper_path(self.home)
        litellm = plistlib.loads((agents / (LABELS[0] + '.plist')).read_bytes())
        postgres = plistlib.loads((agents / (LABELS[1] + '.plist')).read_bytes())
        self.assertEqual(litellm['ProgramArguments'], [str(wrapper)])
        self.assertEqual(
            postgres['ProgramArguments'],
            ['/bin/sh', str(self.gateway / 'run-service.sh'), 'postgres'],
        )
        litellm_bytes = (agents / (LABELS[0] + '.plist')).read_bytes()
        self.assertNotIn(SECRET.encode('ascii'), litellm_bytes)
        self.assertNotIn(b'OPENCODE_STACK_PROFILE', litellm_bytes)
        self.assertNotIn(b'DATABASE_URL', litellm_bytes)
        manifest = json.loads((self.stage / 'LaunchAgents.ownership.json').read_bytes())
        self.assertEqual(
            manifest['jobs'][LABELS[0] + '.plist'],
            managed_jobs.sha256((agents / (LABELS[0] + '.plist')).read_bytes()).hexdigest(),
        )
        plan = json.loads(
            self.run_cli('--stage', self.stage, '--profile', self.profile).stdout
        )
        self.assertEqual(plan['staged_configs'], 'match generated profile')
        self.assertTrue(plan['managed_jobs'].startswith('Would provision: '))

    def test_managed_profile_legacy_jobs_stay_idle_and_legacy_renderer_preserves_them(self):
        legacy = ('local.opencodestack.broker', 'local.opencodestack.laya')
        labels = (*LABELS, *legacy)
        for label in labels:
            role = label.rsplit('.', 1)[1]
            (self.gateway / (label + '.plist')).write_bytes(plistlib.dumps({
                'Label': label,
                'ProgramArguments': [
                    '/bin/sh', '__OPENCODE_STACK_GATEWAY__/run-service.sh', role,
                ],
                'KeepAlive': True,
                'RunAtLoad': True,
            }))

        report = json.loads(
            self.run_cli('--profile', self.profile, '--prepare', self.stage).stdout
        )
        self.assertEqual(report['launchagents'], len(labels))
        agents = self.stage / 'LaunchAgents'
        self.assertEqual({path.name for path in agents.iterdir()},
                         {label + '.plist' for label in labels})
        manifest = json.loads((self.stage / 'LaunchAgents.ownership.json').read_bytes())
        self.assertEqual(set(manifest['jobs']), {label + '.plist' for label in labels})
        for label in labels:
            name = label + '.plist'
            data = (agents / name).read_bytes()
            rendered = plistlib.loads(data)
            self.assertEqual(rendered['Label'], label)
            if label != LABELS[0]:
                self.assertEqual(rendered['ProgramArguments'][2], label.rsplit('.', 1)[1])
            self.assertEqual(manifest['jobs'][name], managed_jobs.sha256(data).hexdigest())
            if label in legacy:
                self.assertIs(rendered['KeepAlive'], False)
                self.assertIs(rendered['RunAtLoad'], False)
            else:
                self.assertIs(rendered['KeepAlive'], True)
                self.assertIs(rendered['RunAtLoad'], True)
        self.assertEqual(
            plistlib.loads((agents / (LABELS[0] + '.plist')).read_bytes())['ProgramArguments'],
            [str(setup_service.wrapper_path(self.home))],
        )

        legacy_stage = self.root / 'legacy-stage'
        legacy_stage.mkdir(mode=0o700)
        stage_launchagents.stage(self.gateway, legacy_stage / 'agents')
        for label in labels:
            legacy_rendered = plistlib.loads(
                (legacy_stage / 'agents' / (label + '.plist')).read_bytes()
            )
            self.assertIs(legacy_rendered['KeepAlive'], True)
            self.assertIs(legacy_rendered['RunAtLoad'], True)

        self.run_cli('--apply', '--stage', self.stage, '--profile', self.profile)
        live = self.home / 'Library/LaunchAgents'
        self.assertEqual({path.name for path in live.iterdir() if path.name.endswith('.plist')},
                         {label + '.plist' for label in labels})
        self.run_cli('--rollback')
        self.assertFalse(any((live / (label + '.plist')).exists() for label in labels))

    def test_service_inputs_preview_apply_repeat_drift_and_rollback(self):
        folder = self.prepare_folder()
        retained = folder / 'gateway.env'
        retained.write_bytes(SECRET.encode('ascii'))
        retained.chmod(0o600)
        unrelated = self.home / '.zshrc'
        unrelated.write_text('export KEEP=1\n', encoding='utf-8')
        before = self.snapshot(self.home)

        preview = json.loads(
            self.run_cli('--provision-service', '--profile', self.profile).stdout
        )
        self.assertEqual(preview['mode'], 'provision-service')
        self.assertEqual(preview['action'], 'preview')
        self.assertEqual(preview['service_inputs']['status'], 'absent')
        self.assertEqual(preview['handoff']['service_inputs']['status'], 'absent')
        self.assertEqual(self.snapshot(self.home), before)

        applied = self.provision()
        self.assertEqual(applied['action'], 'apply')
        self.assertEqual(applied['service_inputs']['status'], 'applied')
        self.assertEqual(applied['handoff']['service_inputs']['status'], 'applied')
        provider = setup_service.profile_path(self.home)
        wrapper = setup_service.wrapper_path(self.home)
        self.assertEqual(provider.read_bytes(), self.profile.read_bytes())
        self.assertEqual(stat.S_IMODE(provider.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(wrapper.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.record.stat().st_mode), 0o600)
        wrapper_text = wrapper.read_text(encoding='utf-8')
        self.assertNotIn(SECRET, wrapper_text)
        self.assertNotIn(str(self.profile), wrapper_text)
        self.assertIn('/usr/bin/security find-generic-password', wrapper_text)
        self.assertIn('opencode-stack/database-url', wrapper_text)
        self.assertIn('opencode-stack/litellm-master-key', wrapper_text)
        self.assertIn('opencode-stack/provider/SETUP_SERVICE_PROVIDER_KEY', wrapper_text)
        self.assertIn('OPENCODE_STACK_PROFILE=', wrapper_text)
        self.assertIn('unset LITELLM_SALT_KEY', wrapper_text)
        self.assertIn('unset OPENCODE_STACK_LEGACY OPENCODE_PAID_FALLBACK '
                      'OPENCODE_ALLOWANCE_POLICY', wrapper_text)
        self.assertIn('exec /bin/sh "$gateway_dir/run-service.sh" litellm', wrapper_text)
        self.assertEqual(retained.read_bytes(), SECRET.encode('ascii'))
        self.assertEqual(unrelated.read_text(encoding='utf-8'), 'export KEEP=1\n')
        self.assertEqual(
            subprocess.run(['/bin/sh', '-n', str(wrapper)], capture_output=True).returncode, 0
        )
        self.assertEqual(setup_service.inspect_inputs(self.home)['status'], 'applied')

        inodes = (provider.stat().st_ino, wrapper.stat().st_ino, self.record.stat().st_ino)
        repeated = self.provision()
        self.assertEqual(repeated['service_inputs']['message'],
                         'Private service inputs already provisioned.')
        self.assertEqual(
            (provider.stat().st_ino, wrapper.stat().st_ino, self.record.stat().st_ino), inodes
        )

        original = wrapper.read_bytes()
        wrapper.write_bytes(original + b'\n# drift\n')
        refused = self.run_cli('--provision-service', '--profile', self.profile, status=1)
        self.assertIn('drift', refused.stderr.lower())
        self.assertEqual(provider.read_bytes(), self.profile.read_bytes())
        wrapper.write_bytes(original)

        provider.write_bytes(provider.read_bytes() + b' ')
        refused = self.run_cli('--provision-service', '--profile', self.profile, status=1)
        self.assertIn('drift', refused.stderr.lower())
        provider.write_bytes(self.profile.read_bytes())

        rollback_preview = json.loads(
            self.run_cli('--rollback-service').stdout
        )
        self.assertEqual(rollback_preview['action'], 'preview')
        self.assertEqual(rollback_preview['service_inputs']['status'], 'applied')
        self.assertTrue(provider.exists())
        self.assertTrue(wrapper.exists())

        rolled = json.loads(
            self.run_cli('--rollback-service', '--apply').stdout
        )
        self.assertEqual(rolled['action'], 'apply')
        self.assertEqual(rolled['service_inputs']['status'], 'rolled-back')
        self.assertFalse(provider.exists())
        self.assertFalse(wrapper.exists())
        self.assertTrue(self.record.exists())
        self.assertEqual(retained.read_bytes(), SECRET.encode('ascii'))
        self.assertEqual(unrelated.read_text(encoding='utf-8'), 'export KEEP=1\n')
        self.assertEqual(setup_service.inspect_inputs(self.home)['status'], 'rolled-back')

        again = json.loads(self.run_cli('--rollback-service', '--apply').stdout)
        self.assertEqual(again['service_inputs']['message'],
                         'Private service inputs already rolled back.')
        refused = self.run_cli(
            '--provision-service', '--profile', self.profile, '--apply', status=1
        )
        self.assertIn('archive', refused.stderr)
        self.assertFalse(provider.exists())
        self.assertFalse(wrapper.exists())


    def test_unmanaged_inputs_and_untrusted_paths_are_refused(self):
        folder = self.prepare_folder()
        provider = folder / setup_service.PROFILE_NAME
        provider.write_bytes(b'user profile\n')
        wrapper = folder / setup_service.WRAPPER_NAME
        wrapper.write_bytes(b'user wrapper\n')
        wrapper.chmod(0o700)
        before = self.snapshot(self.home)
        refused = self.run_cli(
            '--provision-service', '--profile', self.profile, '--apply', status=1
        )
        self.assertIn('Refusing to overwrite unmanaged', refused.stderr)
        self.assertEqual(self.snapshot(self.home), before)
        self.assertFalse(self.record.exists())
        unchanged_rollback = json.loads(
            self.run_cli('--rollback-service', '--apply').stdout
        )
        self.assertEqual(unchanged_rollback['service_inputs']['status'], 'absent')
        self.assertEqual(self.snapshot(self.home), before)

        wrapper.unlink()
        provider.unlink()
        self.service_dir.rmdir()
        linked = self.root / 'linked-profile.json'
        linked.symlink_to(self.profile)
        empty_before = self.snapshot(self.home)
        refused = self.run_cli(
            '--provision-service', '--profile', linked, '--apply', status=1
        )
        self.assertIn('Cannot read the provider profile safely', refused.stderr)
        self.assertEqual(self.snapshot(self.home), empty_before)

        folder = self.prepare_folder()
        folder.chmod(0o755)
        unsafe_before = self.snapshot(self.home)
        refused = self.run_cli(
            '--provision-service', '--profile', self.profile, '--apply', status=1
        )
        self.assertIn('Cannot provision private launchd inputs', refused.stderr)
        self.assertEqual(self.snapshot(self.home), unsafe_before)

    def test_recovers_interrupted_apply_and_rollback_markers(self):
        self.prepare_folder()
        self.provision()
        provider = setup_service.profile_path(self.home)
        wrapper = setup_service.wrapper_path(self.home)
        record = json.loads(self.record.read_text(encoding='utf-8'))
        record['phase'] = 'prepared'
        self.record.write_text(json.dumps(record), encoding='utf-8')
        self.record.chmod(0o600)
        provider.unlink()
        wrapper_inode = wrapper.stat().st_ino

        preview = json.loads(
            self.run_cli('--provision-service', '--profile', self.profile).stdout
        )
        self.assertEqual(preview['service_inputs']['status'], 'interrupted')
        self.assertIn('would finish', preview['service_inputs']['message'].lower())
        self.assertFalse(provider.exists())
        applied = self.provision()
        self.assertEqual(applied['service_inputs']['status'], 'applied')
        self.assertEqual(wrapper.stat().st_ino, wrapper_inode)
        self.assertEqual(provider.read_bytes(), self.profile.read_bytes())

        record = json.loads(self.record.read_text(encoding='utf-8'))
        record['phase'] = 'rollback'
        self.record.write_text(json.dumps(record), encoding='utf-8')
        self.record.chmod(0o600)
        wrapper.unlink()
        preview = json.loads(self.run_cli('--rollback-service').stdout)
        self.assertEqual(preview['service_inputs']['status'], 'interrupted')
        self.assertIn('would remove: ' + setup_service.PROFILE_NAME,
                      preview['service_inputs']['message'])
        refused = self.run_cli(
            '--provision-service', '--profile', self.profile, '--apply', status=1
        )
        self.assertIn('resume rollback', refused.stderr)
        rolled = json.loads(self.run_cli('--rollback-service', '--apply').stdout)
        self.assertEqual(rolled['service_inputs']['status'], 'rolled-back')
        self.assertFalse(provider.exists())
        self.assertFalse(wrapper.exists())

    def test_profile_credential_names_cannot_shadow_wrapper_state(self):
        original = self.profile.read_bytes()
        for name in ('DATABASE_URL', 'LITELLM_MASTER_KEY', 'LITELLM_SALT_KEY',
                     'OPENCODE_STACK_PROFILE', 'OPENCODE_STACK_LEGACY', 'OPENCODE_GATEWAY_KEY',
                     'PATH', 'IFS', 'gateway_dir', 'keychain', 'account', 'salt',
                     'read_keychain_item'):
            with self.subTest(name=name):
                profile = json.loads(original)
                profile['profiles'][0]['api_key_env'] = name
                self.profile.write_text(json.dumps(profile), encoding='utf-8')
                refused = self.run_cli(
                    '--provision-service', '--profile', self.profile, '--apply', status=1
                )
                self.assertIn('Cannot validate the private provider profile', refused.stderr)
                self.assertFalse(self.service_dir.exists())

    def test_invalid_profile_id_and_malformed_route_are_refused(self):
        original = self.profile.read_bytes()
        for change in (
            lambda data: data['profiles'][0].update({'id': '-bad id'}),
            lambda data: data['profiles'][0].update({'connected': 'yes'}),
            lambda data: data.update({'routes': [{'alias': 'local-chat',
                                                   'profile': 'fixture',
                                                   'model': 'openai/local-chat',
                                                   'enabled': 'yes'}]}),
            lambda data: data.update({'routes': [{'alias': 'local-chat',
                                                   'profile': 'missing',
                                                   'model': 'openai/local-chat'}]}),
            lambda data: data['profiles'][0].update({'endpoint': 'ftp://127.0.0.1/v1'}),
            lambda data: data['routes'][0].update({'alias': 'bad alias'}),
        ):
            with self.subTest():
                data = json.loads(original)
                change(data)
                self.profile.write_text(json.dumps(data), encoding='utf-8')
                refused = self.run_cli(
                    '--provision-service', '--profile', self.profile, '--apply', status=1
                )
                self.assertIn('Cannot validate the private provider profile', refused.stderr)
                self.assertFalse(self.service_dir.exists())

    def test_activation_requires_managed_jobs_after_inputs_verify(self):
        launchctl = FakeLaunchctl()
        self.provision()
        with self.assertRaisesRegex(setup_service.ServiceError, 'Managed LaunchAgent files'):
            setup_service.activate(self.home, launchctl, apply=True)
        self.assertEqual(launchctl.calls, [])

    def test_activation_requires_verified_inputs_and_uses_lifecycle(self):
        launchctl = FakeLaunchctl()
        with self.assertRaisesRegex(setup_service.ServiceError, '[Pp]rivate launchd inputs'):
            setup_service.activate(self.home, launchctl, apply=True)
        self.assertEqual(launchctl.calls, [])

        self.prepare_and_apply_jobs()
        with self.assertRaisesRegex(setup_service.ServiceError, '[Pp]rivate launchd inputs'):
            setup_service.activate(self.home, launchctl, apply=False)
        self.assertEqual(launchctl.calls, [])

        self.provision()
        preview = setup_service.activate(self.home, launchctl, apply=False)
        self.assertIn('Would bootstrap', preview)
        self.assertEqual(launchctl.mutations(), [])

        applied = setup_service.activate(self.home, launchctl, apply=True)
        self.assertIn('registrations loaded', applied)
        expected = {
            str(self.home / 'Library/LaunchAgents' / (label + '.plist'))
            for label in LABELS
        }
        self.assertEqual(launchctl.loaded_paths, expected)
        journal = self.home / 'Library/LaunchAgents' / service_lifecycle.STATE
        self.assertTrue(journal.exists())
        service_lifecycle.manage(self.home, launchctl, 'rollback', True)
        self.assertEqual(launchctl.loaded_paths, set())

        wrapper = setup_service.wrapper_path(self.home)
        wrapper.write_bytes(wrapper.read_bytes() + b'# drift\n')
        before = list(launchctl.calls)
        with self.assertRaisesRegex(setup_service.ServiceError, '[Pp]rivate launchd inputs'):
            setup_service.activate(self.home, launchctl, apply=True)
        self.assertEqual(launchctl.calls, before)
        self.assertEqual(launchctl.loaded_paths, set())

    def test_service_input_rollback_is_blocked_while_jobs_remain_managed(self):
        self.prepare_and_apply_jobs()
        self.provision()
        provider = setup_service.profile_path(self.home)
        wrapper = setup_service.wrapper_path(self.home)
        before = self.snapshot(self.home)
        refused = self.run_cli('--rollback-service', '--apply', status=1)
        self.assertIn('Managed LaunchAgent files are still provisioned', refused.stderr)
        self.assertEqual(self.snapshot(self.home), before)
        self.assertTrue(provider.exists())
        self.assertTrue(wrapper.exists())

        self.run_cli('--rollback')
        rolled = json.loads(self.run_cli('--rollback-service', '--apply').stdout)
        self.assertEqual(rolled['service_inputs']['status'], 'rolled-back')
        self.assertFalse(provider.exists())
        self.assertFalse(wrapper.exists())


if __name__ == '__main__':
    unittest.main()
