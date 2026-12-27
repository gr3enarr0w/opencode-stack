#!/usr/bin/env python3
"""Isolated fresh-home macOS acceptance with a real ephemeral Keychain.

The rehearsal creates a disposable home and a private Keychain named
`opencode-acceptance.keychain-db` inside that home. It never opens, unlocks,
edits or deletes the caller's real login Keychain, never changes the keychain
search list, and never uses real provider credentials. Setup runs with copied
repository templates and a stub service launcher; no LaunchAgent is loaded and
no service is started. The generated production wrapper remains unchanged and
is checked by its references to `login.keychain-db`, not executed against the
isolated Keychain.
"""

import argparse
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

if __name__ == '__main__':
    sys.dont_write_bytecode = True

import keychain_provision
from keychain_provision import KeychainError


SCRIPT = Path(__file__).resolve().with_name('setup_mac.py')
SOURCE_GATEWAY = Path(__file__).resolve().parent
FIXTURE_ENV = 'OPENCODE_STACK_ACCEPTANCE_PROVIDER_KEY'
DATABASE_URL = 'postgresql://acceptance:fixture-db-not-a-credential@127.0.0.1:4414/opencode_stack'
MASTER_KEY = 'sk-acceptance-fixture-master-not-a-credential'
SALT_KEY = 'acceptance-fixture-salt-not-a-credential'
FIXTURE_SECRET = 'acceptance-fixture-provider-not-a-credential'
KEYCHAIN_PASSWORD = 'acceptance-ephemeral-keychain-only'
SECRET_VALUES = (DATABASE_URL, MASTER_KEY, SALT_KEY, FIXTURE_SECRET, KEYCHAIN_PASSWORD)
CLEARED_ENV = (
    'OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT',
    'XDG_CONFIG_HOME', 'OPENCODE_GATEWAY_KEY', 'OPENCODE_TRIAL_GATEWAY_URL',
    'OPENCODE_TRIAL_GATEWAY_KEY', 'OPENCODE_STACK_PROFILE',
    'OPENCODE_STACK_LEGACY', 'OPENCODE_PAID_FALLBACK',
    'OPENCODE_ALLOWANCE_POLICY', FIXTURE_ENV,
)


class AcceptanceFailure(ValueError):
    """A safe diagnostic containing no fixture secrets or absolute paths."""


def safe_tail(transcript, limit=400):
    cleaned = ' '.join(transcript.split())
    return cleaned[-limit:]


class Rehearsal:
    def __init__(self, root, security_command):
        self.root = root
        self.home = root / 'home'
        self.home.mkdir(mode=0o700)
        self.gateway = root / 'gateway'
        self.gateway.mkdir(mode=0o700)
        self.stage = root / 'stage'
        self.security_command = tuple(security_command)
        self.checks = []
        self.template_names = sorted(
            path.name for path in SOURCE_GATEWAY.glob('local.opencodestack.*.plist')
        )
        self.bin = root / 'bin'
        self.bin.mkdir(mode=0o700)
        self.markers = []
        for tool in ('launchctl', 'security'):
            marker = root / f'{tool}-invoked-by-setup'
            self.markers.append(marker)
            script = self.bin / tool
            script.write_text(
                '#!/bin/sh\nprintf invoked > ' + shlex.quote(str(marker)) + '\nexit 97\n',
                encoding='ascii',
            )
            script.chmod(0o700)
        self.credentials = {
            'DATABASE_URL': DATABASE_URL,
            'LITELLM_MASTER_KEY': MASTER_KEY,
            'LITELLM_SALT_KEY': SALT_KEY,
            FIXTURE_ENV: FIXTURE_SECRET,
        }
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
        self.account = keychain_provision.default_account()

    def check(self, name, condition, message):
        if not condition:
            raise AcceptanceFailure(f'{name}: {message}')
        self.checks.append({'name': name, 'status': 'passed'})

    def safe(self, text):
        for secret in SECRET_VALUES:
            text = text.replace(secret, '<fixture-secret>')
        return (text.replace(str(self.home), '<isolated-home>')
                .replace(str(self.root), '<isolated-root>'))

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
                result[relative] = ('file', mode, info.st_ino, path.read_bytes())
        return result

    def copy_gateway(self):
        if len(self.template_names) != 7:
            raise AcceptanceFailure(
                'gateway-templates: expected seven local.opencodestack templates '
                'in the gateway directory'
            )
        for name in self.template_names:
            source = SOURCE_GATEWAY / name
            data = source.read_bytes()
            plistlib.loads(data)
            (self.gateway / name).write_bytes(data)
            (self.gateway / name).chmod(0o600)
        launcher = self.gateway / 'run-service.sh'
        launcher.write_text(
            '#!/bin/sh\n'
            'set -eu\n'
            '[ "${1:-}" = litellm ] || exit 64\n'
            'printf \'%s\\n\' "$DATABASE_URL" "$LITELLM_MASTER_KEY" '
            f'"${FIXTURE_ENV}" "${{LITELLM_SALT_KEY-}}"\n',
            encoding='ascii',
        )
        launcher.chmod(0o700)

    def seed_unrelated_state(self):
        self.copy_gateway()
        files = {
            '.zshrc': (b'export KEEP=1\n', 0o600),
            'Documents/keepsake.txt': (b'preserve this existing file\n', 0o600),
            'Library/LaunchAgents/unrelated.plist': (b'unrelated launch agent\n', 0o600),
            'Library/Keychains/unrelated-sentinel': (
                b'preserve unrelated Keychains directory entry\n', 0o600
            ),
            '.local/state/unrelated/note.txt': (b'keep local state\n', 0o600),
        }
        baseline = {}
        for relative, (data, mode) in files.items():
            path = self.home / relative
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            for parent in path.parents:
                if parent == self.home or self.home not in parent.parents:
                    continue
                parent.chmod(0o700)
            path.write_bytes(data)
            path.chmod(mode)
            info = path.lstat()
            baseline[relative] = (mode, info.st_ino, data)
        return baseline

    def assert_preserved(self, baseline):
        for relative, (mode, inode, data) in baseline.items():
            path = self.home / relative
            info = path.lstat()
            self.check(
                'preserve:' + relative,
                not path.is_symlink()
                and stat.S_IMODE(info.st_mode) == mode
                and info.st_ino == inode
                and path.read_bytes() == data,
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
            'safe-diagnostics:' + (str(args[0]) if args else 'preview'),
            not any(secret in transcript for secret in SECRET_VALUES)
            and str(self.root) not in transcript,
            'setup diagnostics contained fixture data or an absolute path',
        )
        if result.returncode != status:
            raise AcceptanceFailure(
                f'setup command exited {result.returncode}, expected {status}: '
                + safe_tail(transcript)
            )
        return result

    def keychain_files(self):
        keychain = keychain_provision.keychain_path(self.home)
        record = keychain.parent / keychain_provision.RECORD_NAME
        return keychain, record

    def keychain_call(self, label, function, **kwargs):
        try:
            return function(**kwargs)
        except KeychainError as exc:
            raise KeychainError(f'{label}: {exc}') from None

    def run(self):
        baseline = self.seed_unrelated_state()
        home_before = self.snapshot_tree(self.home)

        preview = json.loads(self.run_setup().stdout)
        self.check(
            'setup-preview-fresh',
            preview.get('mode') == 'preview' and preview.get('installation') == 'fresh'
            and 'options' not in preview,
            'fresh setup preview did not report a fresh installation',
        )
        self.check(
            'setup-preview-read-only',
            self.snapshot_tree(self.home) == home_before,
            'fresh setup preview changed the isolated home',
        )

        prepared = json.loads(self.run_setup(
            '--profile', self.profile, '--prepare', self.stage,
        ).stdout)
        self.check(
            'setup-prepare',
            prepared.get('mode') == 'prepared'
            and prepared.get('launchagents') == len(self.template_names)
            and prepared.get('routing') == 'fixed',
            'setup did not stage all fixed-routing LaunchAgents',
        )
        self.check(
            'setup-prepare-home-untouched',
            self.snapshot_tree(self.home) == home_before,
            'setup prepare changed the isolated home',
        )
        staged_plists = [self.stage / 'LaunchAgents' / name
                         for name in self.template_names]
        self.check(
            'setup-stage-files',
            all(path.is_file() and not path.is_symlink()
                and stat.S_IMODE(path.stat().st_mode) == 0o600
                for path in [*staged_plists, self.stage / 'opencode.json',
                             self.stage / 'litellm.json'])
            and all(not any(secret.encode('ascii') in path.read_bytes()
                            for secret in SECRET_VALUES)
                    for path in [*staged_plists, self.stage / 'opencode.json',
                                 self.stage / 'litellm.json']),
            'staged files are not private or contain fixture secret data',
        )

        applied = json.loads(self.run_setup(
            '--apply', '--stage', self.stage, '--profile', self.profile,
        ).stdout)
        live = [self.home / 'Library/LaunchAgents' / name
                for name in self.template_names]
        self.check(
            'setup-apply-jobs',
            applied.get('mode') == 'apply'
            and all(path.is_file() and path.stat().st_nlink == 2
                    and stat.S_IMODE(path.stat().st_mode) == 0o600
                    for path in live),
            'setup did not publish private managed LaunchAgent files',
        )
        self.assert_preserved(baseline)

        service = json.loads(self.run_setup(
            '--provision-service', '--profile', self.profile, '--apply',
        ).stdout)
        wrapper = Path(self.home / '.config/rex/gateway-private/start-litellm.sh')
        provider = Path(self.home / '.config/rex/gateway-private/providers.json')
        wrapper_text = wrapper.read_text(encoding='utf-8')
        expected_services = sorted(
            keychain_provision.items_for_profile(self.profile, self.credentials)
        )
        self.check(
            'setup-provision-service',
            service.get('mode') == 'provision-service'
            and service.get('service_inputs', {}).get('status') == 'applied'
            and wrapper.is_file() and stat.S_IMODE(wrapper.stat().st_mode) == 0o700
            and provider.is_file() and stat.S_IMODE(provider.stat().st_mode) == 0o600,
            'private service wrapper and provider input were not provisioned',
        )
        self.check(
            'wrapper-keychain-references',
            all(service_name in wrapper_text for service_name in expected_services)
            and '/usr/bin/security find-generic-password' in wrapper_text
            and '$HOME/Library/Keychains/login.keychain-db' in wrapper_text
            and keychain_provision.KEYCHAIN_NAME not in wrapper_text
            and not any(secret in wrapper_text for secret in SECRET_VALUES),
            'generated production wrapper does not reference the login Keychain path '
            'and expected private Keychain services',
        )
        syntax = subprocess.run(
            ['/bin/sh', '-n', str(wrapper)],
            capture_output=True, timeout=10, check=False,
        )
        self.check('wrapper-shell-syntax', syntax.returncode == 0,
                   'generated wrapper failed shell syntax validation')

        keychain, record = self.keychain_files()
        production_keychain = self.home / 'Library/Keychains/login.keychain-db'
        self.check(
            'isolated-keychain-name',
            keychain.name == 'opencode-acceptance.keychain-db'
            and keychain != production_keychain
            and not production_keychain.exists()
            and not production_keychain.is_symlink(),
            'ephemeral Keychain does not use its unique isolated name',
        )
        before_keychain = self.snapshot_tree(self.home)
        keychain_preview = self.keychain_call(
            'keychain-preview', keychain_provision.provision,
            home=self.home, profile=self.profile, credentials=self.credentials,
            apply=False, command=self.security_command, account=self.account,
        )
        self.check(
            'keychain-preview',
            keychain_preview.get('status') == 'absent'
            and keychain_preview.get('action') == 'preview'
            and keychain_preview.get('services') == expected_services,
            'isolated Keychain preview did not report absent managed items',
        )
        self.check(
            'keychain-preview-read-only',
            self.snapshot_tree(self.home) == before_keychain,
            'isolated Keychain preview changed the isolated home',
        )
        self.assert_preserved(baseline)

        keychain_applied = self.keychain_call(
            'keychain-provision', keychain_provision.provision,
            home=self.home, profile=self.profile, credentials=self.credentials,
            apply=True, password=KEYCHAIN_PASSWORD,
            command=self.security_command, account=self.account,
        )
        keychain_info = keychain.lstat()
        record_info = record.lstat()
        record_bytes = record.read_bytes()
        self.check(
            'keychain-provision',
            keychain_applied.get('status') == 'applied'
            and keychain_applied.get('services') == expected_services
            and keychain.is_file() and not keychain.is_symlink()
            and keychain.name == 'opencode-acceptance.keychain-db'
            and not production_keychain.exists()
            and not production_keychain.is_symlink()
            and stat.S_IMODE(keychain_info.st_mode) == 0o600
            and keychain_info.st_uid == os.geteuid()
            and record.is_file() and not record.is_symlink()
            and stat.S_IMODE(record_info.st_mode) == 0o600
            and record_info.st_uid == os.geteuid()
            and json.loads(record_bytes).get('keychain')
            == [keychain_info.st_dev, keychain_info.st_ino],
            'isolated Keychain or its ownership record is not private',
        )
        self.check(
            'keychain-record-redacted',
            not any(secret.encode('ascii') in record_bytes for secret in SECRET_VALUES),
            'isolated Keychain ownership record contains fixture secret data',
        )
        self.assert_preserved(baseline)

        verified = self.keychain_call(
            'keychain-verify', keychain_provision.provision,
            home=self.home, profile=self.profile, credentials=self.credentials,
            apply=False, command=self.security_command, account=self.account,
        )
        self.check(
            'keychain-item-verification',
            verified.get('status') == 'applied'
            and 'already provisioned' in verified.get('message', ''),
            'isolated Keychain items could not be verified from the record',
        )

        repeated = self.keychain_call(
            'keychain-repeat', keychain_provision.provision,
            home=self.home, profile=self.profile, credentials=self.credentials,
            apply=True, password=KEYCHAIN_PASSWORD,
            command=self.security_command, account=self.account,
        )
        repeated_keychain_info = keychain.lstat()
        repeated_record_info = record.lstat()
        repeated_record = record.read_bytes()
        previous_record = json.loads(record_bytes)
        expected_record = dict(previous_record)
        expected_record['keychain'] = [
            repeated_keychain_info.st_dev, repeated_keychain_info.st_ino,
        ]
        self.check(
            'keychain-repeat-idempotent',
            repeated.get('status') == 'applied'
            and repeated.get('message') == 'Isolated Keychain already provisioned.'
            and keychain.is_file() and not keychain.is_symlink()
            and stat.S_IMODE(repeated_keychain_info.st_mode) == 0o600
            and repeated_keychain_info.st_uid == os.geteuid()
            and record.is_file() and not record.is_symlink()
            and stat.S_IMODE(repeated_record_info.st_mode) == 0o600
            and repeated_record_info.st_uid == os.geteuid()
            and json.loads(repeated_record) == expected_record
            and not any(secret.encode('ascii') in repeated_record
                        for secret in SECRET_VALUES),
            'repeat isolated Keychain provisioning changed managed files or ownership',
        )
        record_bytes = repeated_record
        self.assert_preserved(baseline)

        before_cleanup_preview = self.snapshot_tree(self.home)
        cleanup_preview = self.keychain_call(
            'keychain-cleanup-preview', keychain_provision.cleanup,
            home=self.home, apply=False, command=self.security_command,
        )
        self.check(
            'keychain-cleanup-preview',
            cleanup_preview.get('status') == 'applied'
            and cleanup_preview.get('action') == 'preview'
            and keychain.is_file() and record.read_bytes() == record_bytes,
            'isolated Keychain cleanup preview did not describe the managed Keychain',
        )
        self.check(
            'keychain-cleanup-preview-read-only',
            self.snapshot_tree(self.home) == before_cleanup_preview,
            'isolated Keychain cleanup preview changed managed files',
        )
        self.assert_preserved(baseline)

        cleaned = self.keychain_call(
            'keychain-cleanup', keychain_provision.cleanup,
            home=self.home, apply=True, command=self.security_command,
        )
        self.check(
            'keychain-cleanup',
            cleaned.get('status') == 'rolled-back'
            and cleaned.get('services') == expected_services
            and not keychain.exists() and not keychain.is_symlink()
            and not record.exists() and not record.is_symlink(),
            'isolated Keychain cleanup did not remove only the managed Keychain',
        )
        self.assert_preserved(baseline)

        repeated_cleanup = self.keychain_call(
            'keychain-repeat-cleanup', keychain_provision.cleanup,
            home=self.home, apply=True, command=self.security_command,
        )
        self.check(
            'keychain-repeat-cleanup-idempotent',
            repeated_cleanup.get('status') == 'absent'
            and not keychain.exists() and not record.exists(),
            'repeat isolated Keychain cleanup changed an already clean home',
        )
        self.assert_preserved(baseline)

        rolled_back = json.loads(self.run_setup('--rollback').stdout)
        service_rollback = json.loads(self.run_setup(
            '--rollback-service', '--apply',
        ).stdout)
        self.check(
            'setup-rollback',
            rolled_back.get('mode') == 'rollback'
            and service_rollback.get('service_inputs', {}).get('status') == 'rolled-back'
            and all(not path.exists() for path in live)
            and not wrapper.exists() and not provider.exists(),
            'setup rollback did not remove only its managed files',
        )
        self.assert_preserved(baseline)
        self.check(
            'no-setup-external-tools-invoked',
            all(not marker.exists() for marker in self.markers),
            'setup invoked a launchctl or security shim on PATH',
        )
        real_security = self.security_command == keychain_provision.DEFAULT_SECURITY
        return {
            'status': 'passed',
            'home_isolated': True,
            'ephemeral_keychain': True,
            'isolated_keychain': keychain_provision.KEYCHAIN_NAME,
            'security_command': 'system' if real_security else 'injected',
            'wrapper_execution': 'not-performed',
            'wrapper_verification': 'references-and-syntax-only',
            'launchagents': len(self.template_names),
            'services': expected_services,
            'checks': self.checks,
            'note': ('Isolated fresh-home acceptance only. The ephemeral Keychain '
                     '(opencode-acceptance.keychain-db), fixture credential values and '
                     'copied templates live only inside a disposable temporary directory; '
                     'no real login Keychain, user state, launchd registration, live service '
                     'or inference was touched. The unchanged production wrapper targets '
                     'login.keychain-db and was checked by references and shell syntax, not '
                     'executed against the isolated Keychain.'),
        }


def run_acceptance(security_command=None, *, work_parent=None):
    """Run fresh-home setup and real ephemeral Keychain checks, then clean up."""
    command = keychain_provision.DEFAULT_SECURITY if security_command is None else security_command
    command = tuple(command)
    root = Path(tempfile.mkdtemp(prefix='opencode-stack-keychain-', dir=work_parent))
    root = root.resolve(strict=True)
    os.chmod(root, 0o700)
    report = None
    failure = None
    cleanup_errors = []
    try:
        report = Rehearsal(root, command).run()
    except BaseException as exc:
        failure = exc
    finally:
        home = root / 'home'
        if home.is_dir():
            try:
                keychain_provision.cleanup(
                    home, apply=True, command=command,
                )
            except KeychainError as exc:
                cleanup_errors.append(str(exc))
            except (OSError, ValueError, TypeError, KeyError):
                cleanup_errors.append('isolated Keychain cleanup could not complete safely')
        if not cleanup_errors:
            shutil.rmtree(root)
    if failure is not None:
        if cleanup_errors:
            if isinstance(failure, AcceptanceFailure):
                raise AcceptanceFailure(
                    f'{failure}; cleanup failed: ' + '; '.join(cleanup_errors)
                ) from None
            raise AcceptanceFailure(
                'acceptance failed and cleanup did not complete safely: '
                + '; '.join(cleanup_errors)
            ) from None
        raise failure
    if cleanup_errors:
        raise AcceptanceFailure('cleanup failed: ' + '; '.join(cleanup_errors))
    report['temporary_root_removed'] = True
    return report


def main(argv=None, *, platform=sys.platform, uid=os.getuid(), euid=os.geteuid(),
         security_command=None, work_parent=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    if platform != 'darwin' or uid != euid or uid == 0:
        parser.error('requires macOS and the unprivileged account that owns the GUI session')
    try:
        report = run_acceptance(
            security_command=security_command,
            work_parent=work_parent,
        )
    except AcceptanceFailure as exc:
        print(f'Keychain acceptance failed: {exc}', file=sys.stderr)
        return 1
    except KeychainError as exc:
        print(f'Keychain acceptance failed: {exc}', file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyboardInterrupt):
        print('Keychain acceptance failed safely; nothing outside the disposable '
              'temporary directory was changed.', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
