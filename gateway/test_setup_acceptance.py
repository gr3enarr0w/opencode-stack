"""Acceptance regressions for fresh and existing isolated macOS setup flows.

These tests drive setup_mac.py with disposable homes, staging directories,
LaunchAgent templates and a fake launchctl on PATH. They perform no real host
provisioning, service activation, launchctl calls or provider requests.
"""

import json
import os
from pathlib import Path
import plistlib
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().with_name('setup_mac.py')
SECRET = 'setup-acceptance-fixture-provider-secret-7'
LABELS = ('local.opencodestack.litellm', 'local.opencodestack.catalog')
BACKUP = '.opencode-stack-managed-jobs'


class SetupAcceptanceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.gateway = self.root / 'gateway'
        self.gateway.mkdir()
        self.templates = []
        for label in LABELS:
            template = self.gateway / (label + '.plist')
            template.write_bytes(plistlib.dumps({
                'Label': label,
                'ProgramArguments': ['/bin/sh', '__OPENCODE_STACK_GATEWAY__/run.sh'],
            }))
            self.templates.append(template)
        self.profile = self.root / 'providers.json'
        self.profile.write_text(json.dumps({
            'profiles': [{
                'id': 'fixture',
                'connected': True,
                'operator': 'local operator',
                'account': 'acceptance account',
                'endpoint': 'http://127.0.0.1:12345/v1',
                'api_key_env': 'SETUP_ACCEPTANCE_PROVIDER_KEY',
            }],
            'routes': [{
                'alias': 'local-chat',
                'profile': 'fixture',
                'model': 'openai/local-chat',
            }],
        }), encoding='utf-8')
        self.fake_bin = self.root / 'bin'
        self.fake_bin.mkdir()
        self.launchctl_marker = self.root / 'launchctl-invoked'
        fake_launchctl = self.fake_bin / 'launchctl'
        fake_launchctl.write_text(
            '#!/bin/sh\nprintf invoked > '
            + shlex.quote(str(self.launchctl_marker))
            + '\nexit 97\n',
            encoding='ascii',
        )
        fake_launchctl.chmod(0o700)
        self.stage = self.root / 'stage'

    def run_cli(self, *args, status=0):
        env = dict(
            os.environ,
            HOME=str(self.home),
            PATH=str(self.fake_bin),
            SETUP_ACCEPTANCE_PROVIDER_KEY=SECRET,
        )
        for name in (
            'OPENCODE_CONFIG',
            'OPENCODE_CONFIG_DIR',
            'OPENCODE_CONFIG_CONTENT',
            'XDG_CONFIG_HOME',
            'OPENCODE_GATEWAY_KEY',
        ):
            env.pop(name, None)
        result = subprocess.run(
            [
                sys.executable,
                '-B',
                str(SCRIPT),
                '--home',
                str(self.home),
                '--gateway',
                str(self.gateway),
                *map(str, args),
            ],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        transcript = result.stdout + result.stderr
        self.assertNotIn(SECRET, transcript)
        self.assertNotIn(str(self.root), transcript)
        self.assertFalse(self.launchctl_marker.exists(), 'setup must not invoke launchctl')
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
                value = ('directory', stat.S_IMODE(info.st_mode))
            else:
                value = (
                    'file',
                    stat.S_IMODE(info.st_mode),
                    info.st_ino,
                    path.read_bytes(),
                )
            result[relative] = value
        return result

    def test_fresh_install_prepare_apply_repeat_rollback(self):
        unrelated = self.home / '.zshrc'
        unrelated.write_text('export KEEP=1\n', encoding='utf-8')
        before = self.snapshot(self.home)

        preview = json.loads(self.run_cli().stdout)
        self.assertEqual(preview['mode'], 'preview')
        self.assertEqual(preview['installation'], 'fresh')
        self.assertNotIn('options', preview)
        trial = preview['handoff']['trial']
        self.assertEqual(trial['gateway_mode'], 'managed')
        self.assertEqual(trial['gateway_profile'], 'default')
        self.assertEqual(trial['required_environment'], [])
        self.assertEqual(self.snapshot(self.home), before)

        prepared = json.loads(
            self.run_cli('--profile', self.profile, '--prepare', self.stage).stdout
        )
        self.assertEqual(prepared['mode'], 'prepared')
        self.assertEqual(prepared['launchagents'], len(LABELS))
        self.assertEqual(prepared['routing'], 'fixed')
        self.assertEqual(self.snapshot(self.home), before)
        self.assertEqual(
            {entry.name for entry in self.stage.iterdir()},
            {'LaunchAgents', 'LaunchAgents.ownership.json', 'configs.ownership.json',
             'litellm.json', 'opencode.json'},
        )
        for name in ('opencode.json', 'litellm.json'):
            staged = self.stage / name
            self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
            self.assertNotIn(SECRET.encode('ascii'), staged.read_bytes())
        self.assertEqual(
            json.loads((self.stage / 'opencode.json').read_bytes())['model'],
            'local-gateway/auto',
        )
        staged_before = self.snapshot(self.stage)

        plan = json.loads(
            self.run_cli('--stage', self.stage, '--profile', self.profile).stdout
        )
        self.assertEqual(plan['staged_configs'], 'match generated profile')
        self.assertTrue(plan['managed_jobs'].startswith('Would provision: '))
        for label in LABELS:
            self.assertIn(label + '.plist', plan['managed_jobs'])
        self.assertEqual(self.snapshot(self.home), before)
        self.assertEqual(self.snapshot(self.stage), staged_before)

        applied = json.loads(
            self.run_cli(
                '--apply', '--stage', self.stage, '--profile', self.profile
            ).stdout
        )
        self.assertEqual(applied['mode'], 'apply')
        agents = self.home / 'Library/LaunchAgents'
        live = [agents / (label + '.plist') for label in LABELS]
        for path, template in zip(live, self.templates):
            self.assertEqual(
                path.read_bytes(),
                (self.stage / 'LaunchAgents' / template.name).read_bytes(),
            )
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.stat().st_nlink, 2)
        self.assertEqual(unrelated.read_text(encoding='utf-8'), 'export KEEP=1\n')
        self.assertEqual(self.snapshot(self.stage), staged_before)

        now_existing = json.loads(self.run_cli().stdout)
        self.assertEqual(now_existing['installation'], 'existing')
        self.assertEqual(
            set(now_existing['preflight']['managed_candidates']),
            {'Library/LaunchAgents/' + label + '.plist' for label in LABELS},
        )

        inodes = [path.stat().st_ino for path in live]
        repeat = json.loads(
            self.run_cli(
                '--apply', '--stage', self.stage, '--profile', self.profile
            ).stdout
        )
        self.assertEqual(repeat['managed_jobs'], 'All jobs already provisioned.')
        self.assertEqual([path.stat().st_ino for path in live], inodes)
        self.assertEqual(unrelated.read_text(encoding='utf-8'), 'export KEEP=1\n')
        self.assertEqual(self.snapshot(self.stage), staged_before)

        rolled = json.loads(self.run_cli('--rollback').stdout)
        self.assertEqual(rolled['mode'], 'rollback')
        self.assertIn('Rolled back batch:', rolled['managed_jobs'])
        for path in live:
            self.assertFalse(path.exists())
        self.assertTrue((agents / BACKUP / 'rolled-back').is_dir())
        self.assertEqual(unrelated.read_text(encoding='utf-8'), 'export KEEP=1\n')
        self.assertEqual(self.snapshot(self.stage), staged_before)

        again = json.loads(self.run_cli('--rollback').stdout)
        self.assertEqual(again['managed_jobs'], 'Batch already rolled back.')
        self.run_cli(
            '--apply', '--stage', self.stage, '--profile', self.profile, status=1
        )
        for path in live:
            self.assertFalse(path.exists())
        self.assertEqual(unrelated.read_text(encoding='utf-8'), 'export KEEP=1\n')

    def test_existing_trial_interruption_recovery_and_rollback_preserve_state(self):
        user_files = {
            '.config/opencode/opencode.jsonc': (
                b'// existing config\n{"model":"existing/model","custom":{"keep":true}}\n',
                0o600,
            ),
            '.local/state/opencode/memory.json': (b'{"memory":"keep"}\n', 0o600),
            '.config/rex/gateway-private/gateway.env': (
                SECRET.encode('ascii'),
                0o600,
            ),
            '.config/rex/gateway/runtime/profile-litellm.json': (
                b'{"existing":true}\n',
                0o600,
            ),
            '.local/bin/opencode': (
                b'#!/bin/sh\nexisting opencode\n',
                0o700,
            ),
            'Library/LaunchAgents/unrelated.plist': (
                b'unrelated launch agent\n',
                0o600,
            ),
        }
        paths = {}
        for relative, (data, mode) in user_files.items():
            path = self.home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
            paths[relative] = path

        def user_state():
            return {
                relative: (
                    stat.S_IMODE(path.lstat().st_mode),
                    path.lstat().st_ino,
                    path.read_bytes(),
                )
                for relative, path in paths.items()
            }

        baseline = user_state()
        home_before = self.snapshot(self.home)

        preview = json.loads(self.run_cli().stdout)
        self.assertEqual(preview['mode'], 'preview')
        self.assertEqual(preview['installation'], 'existing')
        self.assertEqual(set(preview['options']), {'upgrade', 'cleanup', 'trial'})
        self.assertEqual(preview['preflight']['profile_status'], 'untracked')
        trial = preview['handoff']['trial']
        self.assertEqual(trial['gateway_profile'], 'default')
        self.assertEqual(trial['required_environment'], [])
        self.assertEqual(self.snapshot(self.home), home_before)
        self.assertEqual(user_state(), baseline)

        refused = self.run_cli(
            '--profile', self.profile, '--prepare', self.stage, status=1
        )
        self.assertIn('explicitly select --trial', refused.stderr)
        self.assertFalse(self.stage.exists())
        self.assertEqual(self.snapshot(self.home), home_before)
        self.assertEqual(user_state(), baseline)

        prepared = json.loads(
            self.run_cli(
                '--profile', self.profile, '--trial', '--prepare', self.stage
            ).stdout
        )
        self.assertEqual(prepared['mode'], 'prepared')
        self.assertEqual(prepared['installation'], 'existing')
        self.assertEqual(prepared['launchagents'], len(LABELS))
        self.assertEqual(prepared['routing'], 'fixed')
        self.assertEqual(self.snapshot(self.home), home_before)
        self.assertEqual(
            {entry.name for entry in self.stage.iterdir()},
            {'LaunchAgents', 'LaunchAgents.ownership.json', 'configs.ownership.json',
             'litellm.json', 'opencode.json'},
        )
        staged_before = self.snapshot(self.stage)

        plan = json.loads(
            self.run_cli('--stage', self.stage, '--profile', self.profile).stdout
        )
        self.assertEqual(plan['staged_configs'], 'match generated profile')
        self.assertTrue(plan['managed_jobs'].startswith('Would provision: '))
        for label in LABELS:
            self.assertIn(label + '.plist', plan['managed_jobs'])
        self.assertEqual(self.snapshot(self.home), home_before)
        self.assertEqual(user_state(), baseline)

        applied = json.loads(
            self.run_cli(
                '--apply', '--stage', self.stage, '--profile', self.profile
            ).stdout
        )
        self.assertEqual(applied['mode'], 'apply')
        agents = self.home / 'Library/LaunchAgents'
        live = [agents / (label + '.plist') for label in LABELS]
        backup = agents / BACKUP
        for path, template in zip(live, self.templates):
            self.assertEqual(
                path.read_bytes(),
                (self.stage / 'LaunchAgents' / template.name).read_bytes(),
            )
            self.assertEqual(path.stat().st_nlink, 2)
        self.assertEqual(user_state(), baseline)
        self.assertEqual(self.snapshot(self.stage), staged_before)

        inodes = [path.stat().st_ino for path in live]
        repeat = json.loads(
            self.run_cli(
                '--apply', '--stage', self.stage, '--profile', self.profile
            ).stdout
        )
        self.assertEqual(repeat['managed_jobs'], 'All jobs already provisioned.')
        self.assertEqual([path.stat().st_ino for path in live], inodes)
        self.assertEqual(user_state(), baseline)

        missing, remaining = live
        # Simulate a crash after backup publication but before the live link.
        (backup / 'applied').rmdir()
        missing.unlink()
        interrupted_apply = self.snapshot(self.home)
        report = json.loads(self.run_cli().stdout)
        self.assertTrue(report['preflight']['blocked'])
        self.assertEqual(
            report['preflight']['managed_launchagents']['status'], 'interrupted'
        )
        self.assertEqual(
            report['managed_jobs'],
            'Would finish provisioning: ' + missing.name,
        )
        self.assertEqual(self.snapshot(self.home), interrupted_apply)
        self.assertEqual(user_state(), baseline)

        resumed = json.loads(self.run_cli('--apply').stdout)
        self.assertIn('Provisioned batch:', resumed['managed_jobs'])
        self.assertTrue(missing.exists())
        self.assertEqual(
            missing.read_bytes(),
            (self.stage / 'LaunchAgents' / missing.name).read_bytes(),
        )
        self.assertEqual([path.stat().st_ino for path in live], inodes)
        self.assertEqual(user_state(), baseline)

        # Simulate a crash midway through rollback, after the first unlink.
        (backup / 'rollback').mkdir(mode=0o700)
        missing.unlink()
        interrupted_rollback = self.snapshot(self.home)
        report = json.loads(self.run_cli().stdout)
        self.assertTrue(report['preflight']['blocked'])
        self.assertEqual(
            report['preflight']['managed_launchagents']['status'], 'interrupted'
        )
        self.assertEqual(
            report['managed_jobs'],
            'Rollback interrupted; rerun --rollback. Remaining: ' + remaining.name,
        )
        self.assertEqual(self.snapshot(self.home), interrupted_rollback)
        self.assertEqual(user_state(), baseline)

        refused = self.run_cli('--apply', status=1)
        self.assertIn('Cannot manage LaunchAgents', refused.stderr)
        self.assertEqual(self.snapshot(self.home), interrupted_rollback)
        self.assertEqual(user_state(), baseline)

        rolled = json.loads(self.run_cli('--rollback').stdout)
        self.assertIn('Rolled back batch:', rolled['managed_jobs'])
        self.assertFalse(missing.exists())
        self.assertFalse(remaining.exists())
        self.assertTrue((backup / 'rolled-back').is_dir())
        self.assertEqual(user_state(), baseline)
        self.assertEqual(
            {entry.name for entry in agents.iterdir()},
            {'unrelated.plist', BACKUP},
        )
        self.assertEqual(self.snapshot(self.stage), staged_before)

        again = json.loads(self.run_cli('--rollback').stdout)
        self.assertEqual(again['managed_jobs'], 'Batch already rolled back.')
        self.assertEqual(user_state(), baseline)


if __name__ == '__main__':
    unittest.main()
