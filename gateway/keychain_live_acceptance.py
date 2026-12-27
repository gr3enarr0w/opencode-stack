#!/usr/bin/env python3
"""Isolated fresh-home macOS acceptance with a real ephemeral Keychain.

By default the rehearsal creates a disposable home and a private Keychain named
`opencode-acceptance.keychain-db` inside that home. It never opens, unlocks,
edits or deletes the caller's real login Keychain, never changes the keychain
search list, and never uses real provider credentials. Setup runs with copied
repository templates and a stub service launcher; no LaunchAgent is loaded and
no service is started. The generated production wrapper remains unchanged and
is checked by its references to `login.keychain-db`, not executed against the
isolated Keychain.

With the explicit `--vm-login-keychain` opt-in, intended only for a clean
disposable macOS VM GUI account, it additionally verifies the generated wrapper
against that account's real login Keychain using fixture-only services. It
refuses missing or unsafe Keychains and any existing fixture service, runs no
network service or inference, removes only the items it created, and never
prints secrets.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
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


def default_login_home():
    try:
        home = pwd.getpwuid(os.geteuid()).pw_dir
    except KeyError:
        raise AcceptanceFailure(
            'Cannot resolve the disposable account home for login Keychain acceptance.'
        ) from None
    if not isinstance(home, str) or not home:
        raise AcceptanceFailure(
            'Cannot resolve the disposable account home for login Keychain acceptance.'
        )
    return Path(home)


def safe_tail(transcript, limit=400):
    cleaned = ' '.join(transcript.split())
    return cleaned[-limit:]


class Rehearsal:
    def __init__(self, root, security_command, *, vm_login_keychain=False,
                 login_home=None, login_security_command=None, wrapper_runner=None):
        self.root = root
        self.home = root / 'home'
        self.home.mkdir(mode=0o700)
        self.gateway = root / 'gateway'
        self.gateway.mkdir(mode=0o700)
        self.stage = root / 'stage'
        self.security_command = tuple(security_command)
        self.vm_login_keychain = bool(vm_login_keychain)
        self.login_home = (
            default_login_home() if self.vm_login_keychain and login_home is None
            else Path(login_home) if login_home is not None else None
        )
        self.login_security_command = (
            self.security_command if login_security_command is None
            else tuple(login_security_command)
        )
        self.wrapper_runner = wrapper_runner
        self.receipt = root / 'run-service-receipt.json'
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
        text = (text.replace(str(self.home), '<isolated-home>')
                .replace(str(self.root), '<isolated-root>'))
        if self.login_home is not None:
            text = text.replace(str(self.login_home), '<account-home>')
        return text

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
        helper = self.gateway / 'acceptance_receipt.py'
        helper.write_text(
            'import hashlib, json, os, sys\n'
            'receipt = sys.argv[1]\n'
            'values = {}\n'
            'for name in sys.argv[2:]:\n'
            '    value = os.environ.get(name)\n'
            '    values[name] = (None if value is None else\n'
            '                    hashlib.sha256(value.encode("utf-8")).hexdigest())\n'
            'with open(receipt, "w", encoding="ascii") as stream:\n'
            '    json.dump(values, stream, sort_keys=True)\n',
            encoding='ascii',
        )
        helper.chmod(0o600)
        credential_names = ' '.join(
            shlex.quote(name) for name in sorted(self.credentials)
        )
        launcher = self.gateway / 'run-service.sh'
        launcher.write_text(
            '#!/bin/sh\n'
            'set -eu\n'
            '[ "${1:-}" = litellm ] || exit 64\n'
            f'exec {shlex.quote(sys.executable)} -B {shlex.quote(str(helper))} '
            f'{shlex.quote(str(self.receipt))} {credential_names}\n',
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

    def login_keychain_file(self):
        if self.login_home is None:
            raise AcceptanceFailure(
                'Login Keychain acceptance requires a disposable account home.'
            )
        try:
            home_info = self.login_home.lstat()
        except OSError:
            raise AcceptanceFailure(
                'Login Keychain acceptance requires an existing disposable account home.'
            ) from None
        if stat.S_ISLNK(home_info.st_mode) or not stat.S_ISDIR(home_info.st_mode):
            raise AcceptanceFailure(
                'Login Keychain acceptance requires an existing disposable account home.'
            )
        parent = self.login_home
        for name in ('Library', 'Keychains'):
            parent = parent / name
            try:
                info = parent.lstat()
            except OSError:
                raise AcceptanceFailure(
                    'The account login Keychain directory is missing or unsafe.'
                ) from None
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise AcceptanceFailure(
                    'The account login Keychain directory is missing or unsafe.'
                )
        keychain = parent / 'login.keychain-db'
        try:
            info = keychain.lstat()
        except OSError:
            raise AcceptanceFailure(
                'The account login Keychain is missing or not a regular file.'
            ) from None
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise AcceptanceFailure(
                'The account login Keychain is missing or not a private regular file.'
            )
        return keychain

    def run_login_security(self, *args):
        env = {
            'HOME': str(self.login_home),
            'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
            'LC_ALL': 'C',
        }
        try:
            return subprocess.run(
                [*self.login_security_command, *map(str, args)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=env,
                timeout=keychain_provision.TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise AcceptanceFailure(
                f'Login Keychain command timed out: {args[0]}.'
            ) from None
        except (OSError, TypeError, ValueError, subprocess.SubprocessError):
            raise AcceptanceFailure(
                f'Login Keychain command could not run: {args[0]}.'
            ) from None

    def login_security_failure(self, operation, result):
        detail = f'{operation} (status {result.returncode}'
        stderr = result.stderr
        if isinstance(stderr, (bytes, bytearray)):
            stderr = stderr.decode('utf-8', 'replace').lower()
        else:
            stderr = ''
        for needle, label in keychain_provision.SAFE_REASONS:
            if needle in stderr:
                detail += f', reason {label}'
                break
        return detail + ')'

    def login_item_missing(self, result):
        if result.returncode == 44:
            return True
        stderr = result.stderr
        if isinstance(stderr, (bytes, bytearray)):
            stderr = stderr.decode('utf-8', 'replace').lower()
        else:
            stderr = ''
        return keychain_provision.MISSING_ITEM in stderr

    def login_service_present(self, service, keychain):
        args = ('find-generic-password', '-s', service, keychain)
        result = self.run_login_security(*args)
        if result.returncode == 0:
            return True
        if self.login_item_missing(result):
            return False
        raise AcceptanceFailure(
            'Cannot check existing login Keychain credentials: '
            + self.login_security_failure(args[0], result) + '.'
        )

    def login_preflight(self, expected_services):
        keychain = self.login_keychain_file()
        for service in expected_services:
            if self.login_service_present(service, keychain):
                raise AcceptanceFailure(
                    'Refusing login Keychain acceptance because a fixture service '
                    f'already exists ({service}); use a clean disposable VM account.'
                )
        self.checks.append({'name': 'login-keychain-preflight-absent', 'status': 'passed'})
        return keychain

    def add_login_item(self, service, value, keychain):
        args = ('add-generic-password', '-a', self.account, '-s', service,
                '-w', value, '-A', keychain)
        result = self.run_login_security(*args)
        if result.returncode != 0:
            raise AcceptanceFailure(
                'Cannot add fixture login Keychain item: '
                + self.login_security_failure(args[0], result) + '.'
            )

    def delete_login_item(self, service, keychain):
        args = ('delete-generic-password', '-a', self.account, '-s', service,
                keychain)
        result = self.run_login_security(*args)
        if result.returncode != 0 and not self.login_item_missing(result):
            raise AcceptanceFailure(
                'Cannot remove fixture login Keychain item: '
                + self.login_security_failure(args[0], result) + '.'
            )
        if self.login_service_present(service, keychain):
            raise AcceptanceFailure(
                'Fixture login Keychain item remains after cleanup.'
            )

    def execute_wrapper(self, wrapper, login_home, receipt):
        env = {
            'HOME': str(login_home),
            'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
            'LC_ALL': 'C',
        }
        try:
            return subprocess.run(
                ['/bin/sh', str(wrapper)],
                cwd=str(self.root),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=keychain_provision.TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise AcceptanceFailure(
                'Generated wrapper timed out during fixture login Keychain lookup.'
            ) from None
        except (OSError, subprocess.SubprocessError):
            raise AcceptanceFailure(
                'Generated wrapper could not run during fixture login Keychain lookup.'
            ) from None

    def verify_wrapper_receipt(self):
        try:
            info = self.receipt.lstat()
        except OSError:
            raise AcceptanceFailure(
                'Generated wrapper did not run the fixture service launcher.'
            ) from None
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise AcceptanceFailure(
                'Fixture wrapper receipt is not a private regular file.'
            )
        try:
            raw = self.receipt.read_bytes()
            data = json.loads(raw.decode('ascii'))
        except (OSError, UnicodeDecodeError, ValueError):
            raise AcceptanceFailure('Fixture wrapper receipt was invalid.') from None
        expected = {
            name: hashlib.sha256(value.encode('utf-8')).hexdigest()
            for name, value in self.credentials.items()
        }
        if (not isinstance(data, dict) or set(data) != set(expected)
                or any(data.get(name) != digest for name, digest in expected.items())):
            raise AcceptanceFailure(
                'Generated wrapper did not resolve the fixture login Keychain items.'
            )
        if any(secret.encode('utf-8') in raw for secret in SECRET_VALUES):
            raise AcceptanceFailure(
                'Fixture wrapper receipt contained fixture secret data.'
            )

    def run_login_keychain_wrapper(self, wrapper, expected_items):
        keychain = self.login_keychain_file()
        for service in sorted(expected_items):
            if self.login_service_present(service, keychain):
                raise AcceptanceFailure(
                    'Refusing login Keychain acceptance: a fixture service appeared '
                    f'before provisioning ({service}).'
                )
        created = []
        failure = None
        cleanup_errors = []
        try:
            for service, value in sorted(expected_items.items()):
                if self.login_service_present(service, keychain):
                    raise AcceptanceFailure(
                        'Refusing login Keychain acceptance: a fixture service appeared '
                        f'before provisioning ({service}).'
                    )
                self.add_login_item(service, value, keychain)
                created.append(service)
            if not all(self.login_service_present(service, keychain)
                       for service in sorted(expected_items)):
                raise AcceptanceFailure(
                    'Fixture login Keychain items could not be verified after creation.'
                )
            self.checks.append({
                'name': 'login-keychain-fixture-items', 'status': 'passed',
            })
            try:
                self.receipt.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                raise AcceptanceFailure(
                    'Cannot prepare the fixture wrapper receipt.'
                ) from None
            runner = self.wrapper_runner or self.execute_wrapper
            result = runner(wrapper, self.login_home, self.receipt)
            output = (result.stdout or b'') + (result.stderr or b'')
            if isinstance(output, str):
                output = output.encode('utf-8', 'replace')
            if any(secret.encode('utf-8') in output for secret in SECRET_VALUES):
                raise AcceptanceFailure(
                    'Generated wrapper printed fixture secret data during login '
                    'Keychain lookup.'
                )
            if result.returncode != 0:
                text = self.safe(output.decode('utf-8', 'replace'))
                raise AcceptanceFailure(
                    f'Generated wrapper exited {result.returncode} during fixture '
                    'login Keychain lookup: ' + safe_tail(text)
                )
            self.checks.append({
                'name': 'login-keychain-wrapper-no-secret-output', 'status': 'passed',
            })
            self.verify_wrapper_receipt()
            self.checks.append({
                'name': 'login-keychain-wrapper-lookup', 'status': 'passed',
            })
        except BaseException as exc:
            failure = exc
        finally:
            for service in reversed(created):
                try:
                    self.delete_login_item(service, keychain)
                except AcceptanceFailure as exc:
                    cleanup_errors.append(str(exc))
                except BaseException:
                    cleanup_errors.append(
                        'login Keychain cleanup command could not complete safely'
                    )
        if cleanup_errors:
            reason = (
                str(failure) if isinstance(failure, AcceptanceFailure)
                else 'login Keychain acceptance failed'
            )
            raise AcceptanceFailure(
                f'{reason}; login Keychain cleanup failed: '
                + '; '.join(cleanup_errors)
            ) from None
        if failure is not None:
            raise failure
        for service in sorted(expected_items):
            if self.login_service_present(service, keychain):
                raise AcceptanceFailure(
                    'Fixture login Keychain item remains after cleanup.'
                )
        self.checks.append({'name': 'login-keychain-cleanup', 'status': 'passed'})

    def run(self):
        baseline = self.seed_unrelated_state()
        if self.vm_login_keychain:
            self.login_preflight(sorted(keychain_provision.items_for_profile(
                self.profile, self.credentials
            )))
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
        expected_items = keychain_provision.items_for_profile(
            self.profile, self.credentials
        )
        expected_services = sorted(expected_items)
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

        if self.vm_login_keychain:
            self.run_login_keychain_wrapper(wrapper, expected_items)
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
        real_login_security = (
            self.login_security_command == keychain_provision.DEFAULT_SECURITY
        )
        if self.vm_login_keychain:
            wrapper_execution = 'login-keychain-fixture-only'
            wrapper_verification = 'real-login-keychain-lookup'
            note = ('Isolated fresh-home acceptance plus explicit VM-only fixture login '
                    'Keychain wrapper lookup. Fixture-only services were added to the '
                    'disposable account login Keychain only after confirming they were '
                    'absent, the unchanged generated wrapper was executed with a '
                    'fixture-only hashing service launcher (no network service or '
                    'inference), and only created items were removed. The login Keychain '
                    'file itself was not opened, unlocked, replaced or deleted.')
        else:
            wrapper_execution = 'not-performed'
            wrapper_verification = 'references-and-syntax-only'
            note = ('Isolated fresh-home acceptance only. The ephemeral Keychain '
                    '(opencode-acceptance.keychain-db), fixture credential values and '
                    'copied templates live only inside a disposable temporary directory; '
                    'no real login Keychain, user state, launchd registration, live service '
                    'or inference was touched. The unchanged production wrapper targets '
                    'login.keychain-db and was checked by references and shell syntax, not '
                    'executed against the isolated Keychain.')
        return {
            'status': 'passed',
            'home_isolated': True,
            'ephemeral_keychain': True,
            'isolated_keychain': keychain_provision.KEYCHAIN_NAME,
            'security_command': 'system' if real_security else 'injected',
            'vm_login_keychain': self.vm_login_keychain,
            'login_security_command': (
                ('system' if real_login_security else 'injected')
                if self.vm_login_keychain else 'not-requested'
            ),
            'wrapper_execution': wrapper_execution,
            'wrapper_verification': wrapper_verification,
            'launchagents': len(self.template_names),
            'services': expected_services,
            'checks': self.checks,
            'note': note,
        }


def run_acceptance(security_command=None, *, work_parent=None,
                   vm_login_keychain=False, login_home=None,
                   login_security_command=None, wrapper_runner=None):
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
        report = Rehearsal(
            root, command,
            vm_login_keychain=vm_login_keychain,
            login_home=login_home,
            login_security_command=login_security_command,
            wrapper_runner=wrapper_runner,
        ).run()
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
         security_command=None, work_parent=None, login_home=None,
         login_security_command=None, wrapper_runner=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--vm-login-keychain',
        action='store_true',
        help=('VM-only opt-in: also verify the generated wrapper against this clean '
              'disposable GUI account\'s real login Keychain using fixture-only '
              'services; refuses existing fixture services and removes only created '
              'items'),
    )
    args = parser.parse_args(argv)
    if platform != 'darwin' or uid != euid or uid == 0:
        parser.error('requires macOS and the unprivileged account that owns the GUI session')
    try:
        report = run_acceptance(
            security_command=security_command,
            work_parent=work_parent,
            vm_login_keychain=args.vm_login_keychain,
            login_home=login_home,
            login_security_command=login_security_command,
            wrapper_runner=wrapper_runner,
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
