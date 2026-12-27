#!/usr/bin/env python3
"""Run a disposable, isolated fresh-macOS setup acceptance rehearsal.

The rehearsal uses the checkout's real LaunchAgent templates and the real
setup CLI in a new private temporary home. It never uses the caller's home,
Keychain, client profiles, loopback listeners, or real launchctl commands.
Lifecycle registration is exercised in-process with a recorded fake launchctl.
"""

import argparse
import json
import os
from pathlib import Path
import plistlib
import shlex
import stat
import subprocess
import sys
import tempfile

if __name__ == '__main__':
    sys.dont_write_bytecode = True

import service_lifecycle
import setup_service


SCRIPT = Path(__file__).resolve().with_name('setup_mac.py')
FIXTURE_ENV = 'OPENCODE_STACK_ACCEPTANCE_PROVIDER_KEY'
FIXTURE_SECRET = 'acceptance-fixture-only-not-a-real-credential'
CLEARED_ENV = (
    'OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT',
    'XDG_CONFIG_HOME', 'OPENCODE_GATEWAY_KEY', 'OPENCODE_TRIAL_GATEWAY_URL',
    'OPENCODE_TRIAL_GATEWAY_KEY', 'OPENCODE_STACK_PROFILE',
    'OPENCODE_STACK_LEGACY', 'OPENCODE_PAID_FALLBACK',
    'OPENCODE_ALLOWANCE_POLICY',
)
STAGE_FILES = {
    'LaunchAgents', 'LaunchAgents.ownership.json', 'configs.ownership.json',
    'litellm.json', 'opencode.json',
}
REMAINING_DEVICE_ONLY = [
    'Create private Keychain items for the database URL, LiteLLM master key, '
    'and enabled provider credentials using approved device-local flows.',
    'Provision or migrate the PostgreSQL cluster, weights, and local model '
    'runtimes, and verify the selected loopback ports and listeners.',
    'Bootstrap the seven managed LaunchAgents in the logged-in GUI domain, '
    'confirm their registered paths, and restart them.',
    'Verify the effective OpenCode alias, loaded plugins, and resolved gateway '
    'roster in a live client session, plus any explicitly authorized inference, '
    'connector, and hosted-provider checks.',
]


class AcceptanceFailure(ValueError):
    """A safe diagnostic containing no fixture secrets or absolute paths."""


class FakeLaunchctl:
    """In-memory launchctl double; records every mutation without invoking launchd."""

    def __init__(self, uid):
        self.domain = f'gui/{uid}'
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


class Rehearsal:
    def __init__(self, root, gateway):
        self.root = root
        self.gateway = gateway
        self.home = root / 'home'
        self.home.mkdir(mode=0o700)
        self.stage = root / 'stage'
        self.bin = root / 'bin'
        self.bin.mkdir(mode=0o700)
        self.markers = []
        for tool in ('launchctl', 'security'):
            marker = root / f'{tool}-invoked'
            self.markers.append(marker)
            script = self.bin / tool
            script.write_text(
                '#!/bin/sh\nprintf invoked > '
                + shlex.quote(str(marker)) + '\nexit 97\n',
                encoding='ascii',
            )
            script.chmod(0o700)
        self.profile = root / 'providers.json'
        self.profile.write_text(json.dumps({
            'profiles': [{
                'id': 'acceptance',
                'connected': True,
                'operator': 'isolated acceptance',
                'account': 'disposable fixture account',
                'endpoint': 'http://127.0.0.1:45999/v1',
                'api_key_env': FIXTURE_ENV,
            }],
            'routes': [{
                'alias': 'local-chat',
                'profile': 'acceptance',
                'model': 'openai/local-chat',
            }],
        }), encoding='utf-8')
        self.profile.chmod(0o600)
        self.checks = []
        self.platform = {'plutil_lint': 'unavailable'}
        self.template_names = sorted(
            path.name for path in gateway.glob('local.opencodestack.*.plist')
        )

    def check(self, name, condition, message):
        if not condition:
            raise AcceptanceFailure(f'{name}: {message}')
        self.checks.append({'name': name, 'status': 'passed'})

    def safe(self, text):
        return (text.replace(FIXTURE_SECRET, '<fixture-secret>')
                .replace(str(self.root), '<isolated-root>')
                .replace(str(self.home), '<isolated-home>'))

    def snapshot_tree(self, base):
        result = {}
        for path in sorted(base.rglob('*')):
            info = path.lstat()
            relative = path.relative_to(base).as_posix()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                result[relative] = ('directory', mode)
            elif stat.S_ISLNK(info.st_mode):
                result[relative] = ('symlink', os.readlink(path))
            else:
                result[relative] = (
                    'file', mode, info.st_ino, path.read_bytes(),
                )
        return result

    def seed_unrelated_home_state(self):
        user_files = {
            '.zshrc': (b'export KEEP=1\n', 0o600),
            'Documents/keepsake.txt': (b'preserve this file\n', 0o600),
            'Library/LaunchAgents/unrelated.plist': (b'unrelated job file\n', 0o600),
        }
        paths = {}
        for relative, (data, mode) in user_files.items():
            path = self.home / relative
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
            paths[relative] = path
        return paths

    def assert_preserved(self, paths, baseline):
        for relative, path in paths.items():
            info = path.lstat()
            self.check(
                f'preserve:{relative}',
                stat.S_IMODE(info.st_mode) == baseline[relative][1]
                and info.st_ino == baseline[relative][2]
                and path.read_bytes() == baseline[relative][3],
                'unrelated user state changed',
            )

    def run_setup(self, *args, status=0):
        env = dict(os.environ)
        for name in CLEARED_ENV:
            env.pop(name, None)
        env.update({
            'HOME': str(self.home),
            'PATH': str(self.bin) + os.pathsep + env.get('PATH', '/usr/bin:/bin'),
            FIXTURE_ENV: FIXTURE_SECRET,
        })
        try:
            result = subprocess.run(
                [
                    sys.executable, '-B', str(SCRIPT),
                    '--home', str(self.home),
                    '--gateway', str(self.gateway),
                    *map(str, args),
                ],
                cwd=self.root,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise AcceptanceFailure('setup command could not run') from None
        transcript = result.stdout + result.stderr
        self.check(
            'safe-diagnostics:' + (args[0] if args else 'preview'),
            FIXTURE_SECRET not in transcript and str(self.root) not in transcript,
            'setup diagnostics contained fixture data or an absolute path',
        )
        if result.returncode != status:
            raise AcceptanceFailure(
                f'setup command exited {result.returncode}, expected {status}: '
                + safe_tail(transcript)
            )
        return result

    def plutil_lint(self, paths):
        plutil = Path('/usr/bin/plutil')
        if sys.platform != 'darwin' or not plutil.is_file():
            return
        for path in paths:
            result = subprocess.run(
                [str(plutil), '-lint', str(path)],
                capture_output=True, text=True, timeout=10, check=False,
            )
            self.check(
                'plutil-lint:' + path.name,
                result.returncode == 0,
                'plist failed macOS plutil validation',
            )
        self.platform['plutil_lint'] = 'passed'

    def run(self):
        self.check(
            'gateway-templates',
            len(self.template_names) == 7,
            'expected seven local.opencodestack templates in the gateway directory',
        )
        unrelated = self.seed_unrelated_home_state()
        home_before = self.snapshot_tree(self.home)
        unrelated_baseline = {
            relative: (
                'file', stat.S_IMODE(path.lstat().st_mode),
                path.lstat().st_ino, path.read_bytes(),
            )
            for relative, path in unrelated.items()
        }

        preview = json.loads(self.run_setup().stdout)
        self.check(
            'preview-fresh',
            preview.get('mode') == 'preview'
            and preview.get('installation') == 'fresh'
            and 'options' not in preview,
            'fresh preview did not report a fresh installation',
        )
        self.check(
            'preview-read-only',
            self.snapshot_tree(self.home) == home_before,
            'preview changed the isolated home',
        )

        prepared = json.loads(self.run_setup(
            '--profile', self.profile, '--prepare', self.stage,
        ).stdout)
        self.check(
            'prepare-stage',
            prepared.get('mode') == 'prepared'
            and prepared.get('launchagents') == len(self.template_names)
            and prepared.get('routing') == 'fixed',
            'prepare did not stage all fixed-routing LaunchAgents',
        )
        self.check(
            'prepare-layout',
            {entry.name for entry in self.stage.iterdir()} == STAGE_FILES,
            'stage layout differs from the expected private bundle',
        )
        self.check(
            'prepare-home-untouched',
            self.snapshot_tree(self.home) == home_before,
            'prepare changed the isolated home',
        )
        for directory in (self.stage, self.stage / 'LaunchAgents'):
            self.check(
                'stage-mode:' + directory.name,
                stat.S_IMODE(directory.stat().st_mode) == 0o700,
                'stage directory is not private',
            )
        staged_plists = [self.stage / 'LaunchAgents' / name
                         for name in self.template_names]
        for path in [self.stage / 'opencode.json',
                     self.stage / 'litellm.json', *staged_plists]:
            self.check(
                'stage-file:' + path.name,
                path.is_file()
                and not path.is_symlink()
                and stat.S_IMODE(path.stat().st_mode) == 0o600
                and stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
                and FIXTURE_SECRET.encode('ascii') not in path.read_bytes(),
                'staged file has unsafe ownership, permissions, or fixture secret data',
            )
        for path in staged_plists:
            data = plistlib.loads(path.read_bytes())
            self.check(
                'staged-plist:' + path.name,
                data.get('Label') == path.stem
                and b'__OPENCODE_STACK_GATEWAY__' not in path.read_bytes(),
                'staged plist label or gateway placeholder is invalid',
            )
        self.plutil_lint(staged_plists)
        client = json.loads((self.stage / 'opencode.json').read_bytes())
        provider = client.get('providers', {}).get('local-gateway', {})
        self.check(
            'staged-client-profile',
            client.get('model') == 'local-gateway/auto'
            and provider.get('settings', {}).get('baseURL')
            == 'http://127.0.0.1:4412/v1'
            and provider.get('settings', {}).get('apiKey')
            == '{env:OPENCODE_GATEWAY_KEY}',
            'staged client does not select local-gateway/auto on the managed loopback endpoint',
        )
        litellm = json.loads((self.stage / 'litellm.json').read_bytes())
        rows = {row['model_name']: row['litellm_params']
                for row in litellm.get('model_list', [])}
        self.check(
            'staged-gateway-profile',
            rows.get('auto') == rows.get('work')
            and rows.get('auto', {}).get('api_key')
            == 'os.environ/' + FIXTURE_ENV,
            'staged gateway auto/work aliases do not match the generated profile',
        )

        plan = json.loads(self.run_setup(
            '--stage', self.stage, '--profile', self.profile,
        ).stdout)
        self.check(
            'stage-preview-verified',
            plan.get('staged_configs') == 'match generated profile'
            and all(name in plan.get('managed_jobs', '')
                    for name in self.template_names),
            'stage verification did not match generated configs and jobs',
        )
        self.check(
            'stage-preview-read-only',
            self.snapshot_tree(self.home) == home_before,
            'stage preview changed the isolated home',
        )

        agents = self.home / 'Library/LaunchAgents'
        live = [agents / name for name in self.template_names]
        applied = json.loads(self.run_setup(
            '--apply', '--stage', self.stage, '--profile', self.profile,
        ).stdout)
        self.check(
            'apply-jobs',
            applied.get('mode') == 'apply'
            and all(
                path.is_file()
                and path.read_bytes()
                == (self.stage / 'LaunchAgents' / name).read_bytes()
                and stat.S_IMODE(path.stat().st_mode) == 0o600
                and path.stat().st_nlink == 2
                for path, name in zip(live, self.template_names)
            ),
            'managed job provisioning did not publish verified private hardlinks',
        )
        self.assert_preserved(unrelated, unrelated_baseline)
        inodes = [path.stat().st_ino for path in live]
        repeated = json.loads(self.run_setup(
            '--apply', '--stage', self.stage, '--profile', self.profile,
        ).stdout)
        self.check(
            'repeat-apply-idempotent',
            repeated.get('managed_jobs') == 'All jobs already provisioned.'
            and [path.stat().st_ino for path in live] == inodes,
            'repeat provisioning changed an already provisioned batch',
        )
        self.assert_preserved(unrelated, unrelated_baseline)

        launchctl = FakeLaunchctl(os.getuid())
        try:
            setup_service.activate(self.home, launchctl, apply=True)
            raise AcceptanceFailure(
                'wrong-order: service activation succeeded before private inputs existed'
            )
        except setup_service.ServiceError as exc:
            self.check(
                'activate-refused-without-inputs',
                'Private launchd inputs' in str(exc) and not launchctl.calls,
                'activation was not refused before private inputs were provisioned',
            )

        service_preview = json.loads(self.run_setup(
            '--provision-service', '--profile', self.profile,
        ).stdout)
        self.check(
            'provision-preview',
            service_preview.get('mode') == 'provision-service'
            and service_preview.get('action') == 'preview'
            and service_preview.get('service_inputs', {}).get('status') == 'absent',
            'private input preview did not report absent managed inputs',
        )
        service_applied = json.loads(self.run_setup(
            '--provision-service', '--profile', self.profile, '--apply',
        ).stdout)
        self.check(
            'provision-apply',
            service_applied.get('action') == 'apply'
            and service_applied.get('service_inputs', {}).get('status') == 'applied',
            'private service inputs were not provisioned',
        )
        provider_path = setup_service.profile_path(self.home)
        wrapper = setup_service.wrapper_path(self.home)
        record = setup_service.service_directory(self.home) / setup_service.RECORD_NAME
        self.check(
            'service-input-files',
            provider_path.is_file()
            and provider_path.read_bytes() == self.profile.read_bytes()
            and stat.S_IMODE(provider_path.stat().st_mode) == 0o600
            and wrapper.is_file()
            and stat.S_IMODE(wrapper.stat().st_mode) == 0o700
            and record.is_file()
            and stat.S_IMODE(record.stat().st_mode) == 0o600,
            'private service input files do not match verified private ownership',
        )
        wrapper_bytes = wrapper.read_bytes()
        self.check(
            'wrapper-references-only',
            FIXTURE_SECRET.encode('ascii') not in wrapper_bytes
            and str(self.profile).encode('ascii') not in wrapper_bytes
            and b'/usr/bin/security find-generic-password' in wrapper_bytes
            and b'opencode-stack/database-url' in wrapper_bytes
            and b'opencode-stack/litellm-master-key' in wrapper_bytes
            and b'OPENCODE_STACK_PROFILE=' in wrapper_bytes
            and b'run-service.sh" litellm' in wrapper_bytes,
            'generated wrapper is missing expected indirect keychain references',
        )
        syntax = subprocess.run(
            ['/bin/sh', '-n', str(wrapper)],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.check(
            'wrapper-shell-syntax',
            syntax.returncode == 0,
            'generated wrapper failed shell syntax validation',
        )
        service_inodes = (
            provider_path.stat().st_ino, wrapper.stat().st_ino, record.stat().st_ino,
        )
        service_repeat = json.loads(self.run_setup(
            '--provision-service', '--profile', self.profile, '--apply',
        ).stdout)
        self.check(
            'repeat-provision-idempotent',
            service_repeat.get('service_inputs', {}).get('message')
            == 'Private service inputs already provisioned.'
            and (
                provider_path.stat().st_ino, wrapper.stat().st_ino,
                record.stat().st_ino,
            ) == service_inodes,
            'repeat private input provisioning rewrote managed files',
        )
        self.assert_preserved(unrelated, unrelated_baseline)

        refused_rollback = self.run_setup(
            '--rollback-service', '--apply', status=1,
        )
        self.check(
            'rollback-service-refused-while-jobs-applied',
            'Managed LaunchAgent files are still provisioned'
            in refused_rollback.stderr,
            'private input rollback was not refused while jobs remained applied',
        )

        activation_preview = setup_service.activate(self.home, launchctl, apply=False)
        self.check(
            'activate-preview',
            'Would bootstrap' in activation_preview and not launchctl.mutations(),
            'activation preview did not report the pending managed batch',
        )
        activation = setup_service.activate(self.home, launchctl, apply=True)
        self.check(
            'activate-fake-launchctl',
            'registrations loaded' in activation
            and launchctl.loaded_paths == {str(path) for path in live}
            and len(live) == 7,
            'simulated activation did not register the verified batch',
        )
        self.check(
            'activate-journal-valid',
            service_lifecycle.inspect_lifecycle(self.home, launchctl.domain)
            .get('status') == 'valid'
            and service_lifecycle.inspect_lifecycle(self.home, launchctl.domain)
            .get('active') is True,
            'lifecycle journal did not record valid active registrations',
        )
        mutation_count = len(launchctl.mutations())
        setup_service.activate(self.home, launchctl, apply=True)
        self.check(
            'repeat-activate-idempotent',
            len(launchctl.mutations()) == mutation_count,
            'repeat activation changed already-loaded registrations',
        )

        refused_cli_rollback = self.run_setup('--rollback', status=1)
        self.check(
            'cli-rollback-refused-while-active',
            'service_lifecycle.py' in refused_cli_rollback.stderr
            and all(path.exists() for path in live),
            'setup rollback was not refused while lifecycle registrations were active',
        )

        service_lifecycle.manage(self.home, launchctl, 'rollback', True)
        self.check(
            'lifecycle-rollback',
            launchctl.loaded_paths == set()
            and all(path.exists() for path in live),
            'lifecycle rollback did not boot out registrations while retaining files',
        )
        setup_service.activate(self.home, launchctl, apply=False)
        uninstalled = service_lifecycle.manage(self.home, launchctl, 'uninstall', True)
        self.check(
            'lifecycle-uninstall',
            'Uninstalled managed LaunchAgents' in uninstalled
            and all(not path.exists() for path in live),
            'lifecycle uninstall did not remove only verified live plist files',
        )
        self.assert_preserved(unrelated, unrelated_baseline)
        service_rollback = json.loads(self.run_setup(
            '--rollback-service', '--apply',
        ).stdout)
        self.check(
            'rollback-service',
            service_rollback.get('service_inputs', {}).get('status') == 'rolled-back'
            and not provider_path.exists() and not wrapper.exists(),
            'service input rollback did not remove managed files',
        )
        jobs_again = self.run_setup('--rollback', status=1)
        self.check(
            'repeat-rollback-refused-after-uninstall',
            'already uninstalled' in jobs_again.stderr
            and all(not path.exists() for path in live),
            'rollback after lifecycle uninstall was not refused without changes',
        )
        service_again = json.loads(self.run_setup(
            '--rollback-service', '--apply',
        ).stdout)
        self.check(
            'repeat-service-rollback-idempotent',
            service_again.get('service_inputs', {}).get('status') == 'rolled-back',
            'repeat service rollback changed a rolled-back service record',
        )
        self.check(
            'no-external-tools-invoked',
            all(not marker.exists() for marker in self.markers),
            'a launchctl or security shim was invoked during the isolated rehearsal',
        )
        self.assert_preserved(unrelated, unrelated_baseline)
        return {
            'status': 'passed',
            'home_isolated': True,
            'launchagents': len(self.template_names),
            'template_names': self.template_names,
            'checks': self.checks,
            'platform_checks': self.platform,
            'not_covered': REMAINING_DEVICE_ONLY,
            'note': ('Isolated fresh acceptance only. Simulated launchctl and '
                     'fixture credentials were used; no user state, Keychain, '
                     'ports, or live services were touched.'),
        }


def safe_tail(transcript, limit=400):
    cleaned = ' '.join(transcript.split())
    return cleaned[-limit:]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--gateway', type=Path, default=Path(__file__).resolve().parent,
        help='Absolute gateway template directory (default: checkout gateway)',
    )
    args = parser.parse_args()
    gateway = args.gateway.absolute()
    if not gateway.is_dir():
        parser.error('--gateway must be an existing directory')
    with tempfile.TemporaryDirectory(prefix='opencode-stack-acceptance-') as temporary:
        root = Path(temporary).resolve()
        root.chmod(0o700)
        rehearsal = Rehearsal(root, gateway)
        try:
            report = rehearsal.run()
        except AcceptanceFailure as exc:
            report = {
                'status': 'failed',
                'error': rehearsal.safe(str(exc)),
                'checks': rehearsal.checks,
                'not_covered': REMAINING_DEVICE_ONLY,
                'note': 'Nothing outside the disposable temporary directory was changed.',
            }
            print(json.dumps(report, indent=2, sort_keys=True))
            return 1
        except (OSError, ValueError, TypeError, KeyError, plistlib.InvalidFileException,
                subprocess.SubprocessError):
            report = {
                'status': 'failed',
                'error': 'isolated acceptance could not complete; inspect the local environment',
                'checks': rehearsal.checks,
                'not_covered': REMAINING_DEVICE_ONLY,
                'note': 'Nothing outside the disposable temporary directory was changed.',
            }
            print(json.dumps(report, indent=2, sort_keys=True))
            return 1
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0


if __name__ == '__main__':
    sys.exit(main())
