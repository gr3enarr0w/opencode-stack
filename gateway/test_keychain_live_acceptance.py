"""Regressions for isolated fresh-home Keychain live acceptance harness."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import keychain_live_acceptance as acceptance
from keychain_provision import KeychainError, default_account
from keychain_test_support import install_fake_security


LOGIN_SECURITY = r'''
import json
import sys
from pathlib import Path

state_dir = Path(sys.argv[1])
args = sys.argv[2:]
state_path = state_dir / 'state.json'


def load():
    if state_path.exists():
        return json.loads(state_path.read_text())
    return {'items': {}, 'fail': {}}


def save(state):
    tmp = state_path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, sort_keys=True))
    tmp.replace(state_path)


if not args:
    sys.exit(2)
with (state_dir / 'calls.jsonl').open('a') as stream:
    stream.write(json.dumps(args) + '\n')
state = load()
command = args[0]
keychain = Path(args[-1])
if not keychain.is_file() or keychain.is_symlink():
    sys.stderr.write('security: The specified keychain could not be found.\n')
    sys.exit(51)
if command == 'find-generic-password':
    service = account = None
    want_value = False
    index = 1
    while index < len(args) - 1:
        token = args[index]
        if token == '-s':
            service = args[index + 1]
            index += 2
        elif token == '-a':
            account = args[index + 1]
            index += 2
        elif token == '-w':
            want_value = True
            index += 1
        else:
            sys.exit(2)
    if service is None:
        sys.exit(2)
    accounts = state['items'].get(service)
    if not accounts or (account is not None and account not in accounts):
        sys.stderr.write(
            'security: SecKeychainSearchCopyNext: The specified item could not be '
            'found in the keychain.\n'
        )
        sys.exit(44)
    if want_value:
        value = accounts[account] if account is not None else next(iter(accounts.values()))
        sys.stdout.write(value + '\n')
    sys.exit(0)
if command in ('add-generic-password', 'delete-generic-password'):
    account = service = value = None
    index = 1
    while index < len(args) - 1:
        token = args[index]
        if token == '-a':
            account = args[index + 1]
            index += 2
        elif token == '-s':
            service = args[index + 1]
            index += 2
        elif token == '-w' and command == 'add-generic-password':
            value = args[index + 1]
            index += 2
        elif token == '-A' and command == 'add-generic-password':
            index += 1
        else:
            sys.exit(2)
    if account is None or service is None:
        sys.exit(2)
    failure = state.get('fail', {}).get(command)
    if failure in ('*', service):
        sys.stderr.write('security: authorization denied\n')
        sys.exit(90)
    if command == 'add-generic-password':
        if value is None or service in state['items']:
            sys.stderr.write('security: The specified item already exists.\n')
            sys.exit(45)
        state['items'][service] = {account: value}
        save(state)
        sys.exit(0)
    accounts = state['items'].get(service, {})
    if account not in accounts:
        sys.stderr.write(
            'security: SecKeychainSearchCopyNext: The specified item could not be '
            'found in the keychain.\n'
        )
        sys.exit(44)
    del accounts[account]
    if not accounts:
        state['items'].pop(service, None)
    save(state)
    sys.exit(0)
sys.exit(99)
'''

EXPECTED_SERVICES = sorted([
    'opencode-stack/database-url',
    'opencode-stack/litellm-master-key',
    'opencode-stack/litellm-salt-key',
    'opencode-stack/provider/' + acceptance.FIXTURE_ENV,
])


def install_fake_login_security(root):
    state_dir = Path(root) / 'fake-login-security'
    state_dir.mkdir(parents=True, mode=0o700)
    script = state_dir / 'security.py'
    script.write_text(LOGIN_SECURITY, encoding='utf-8')
    script.chmod(0o600)
    return (sys.executable, str(script), str(state_dir)), state_dir


def seed_login_home(root):
    login_home = Path(root) / 'login-home'
    login_home.mkdir(parents=True, mode=0o700)
    library = login_home / 'Library'
    library.mkdir(mode=0o700)
    keychains = library / 'Keychains'
    keychains.mkdir(mode=0o700)
    keychain = keychains / 'login.keychain-db'
    keychain.write_bytes(b'fake login keychain sentinel\n')
    keychain.chmod(0o600)
    return login_home, keychain


def login_state(state_dir):
    path = Path(state_dir) / 'state.json'
    return json.loads(path.read_text()) if path.exists() else {'items': {}, 'fail': {}}


def write_login_state(state_dir, state):
    (Path(state_dir) / 'state.json').write_text(json.dumps(state, sort_keys=True))


def login_calls(state_dir):
    path = Path(state_dir) / 'calls.jsonl'
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def make_wrapper_runner(command, keychain):
    seen = []

    def runner(wrapper, login_home, receipt):
        seen.append({
            'wrapper': Path(wrapper),
            'wrapper_text': Path(wrapper).read_text(encoding='utf-8'),
            'login_home': Path(login_home),
            'receipt': Path(receipt),
        })
        services = {
            'DATABASE_URL': 'opencode-stack/database-url',
            'LITELLM_MASTER_KEY': 'opencode-stack/litellm-master-key',
            'LITELLM_SALT_KEY': 'opencode-stack/litellm-salt-key',
            acceptance.FIXTURE_ENV:
                'opencode-stack/provider/' + acceptance.FIXTURE_ENV,
        }
        account = default_account()
        values = {}
        for name, service in services.items():
            result = subprocess.run(
                [*command, 'find-generic-password', '-w', '-s', service,
                 '-a', account, str(keychain)],
                capture_output=True, text=True, check=False,
            )
            if result.returncode != 0:
                return subprocess.CompletedProcess([str(wrapper)], 1, b'', b'')
            value = result.stdout[:-1] if result.stdout.endswith('\n') else result.stdout
            values[name] = hashlib.sha256(value.encode('utf-8')).hexdigest()
        Path(receipt).write_text(json.dumps(values, sort_keys=True), encoding='ascii')
        Path(receipt).chmod(0o600)
        return subprocess.CompletedProcess([str(wrapper)], 0, b'', b'')

    return runner, seen


class KeychainLiveAcceptanceTest(unittest.TestCase):
    def test_fresh_home_ephemeral_keychain_repeat_cleanup_and_preservation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            command, state_dir = install_fake_security(root)
            work_parent = root / 'work'
            work_parent.mkdir(mode=0o700)
            report = acceptance.run_acceptance(command, work_parent=work_parent)

            self.assertEqual(report['status'], 'passed')
            self.assertTrue(report['home_isolated'])
            self.assertTrue(report['ephemeral_keychain'])
            self.assertEqual(report['isolated_keychain'],
                             'opencode-acceptance.keychain-db')
            self.assertEqual(report['security_command'], 'injected')
            self.assertTrue(report['temporary_root_removed'])
            self.assertEqual(report['wrapper_execution'], 'not-performed')
            self.assertEqual(report['wrapper_verification'],
                             'references-and-syntax-only')
            self.assertEqual(list(work_parent.iterdir()), [])
            checks = {check['name'] for check in report['checks']}
            for expected in (
                'setup-preview-fresh', 'setup-preview-read-only',
                'setup-prepare', 'setup-apply-jobs', 'setup-provision-service',
                'wrapper-keychain-references', 'wrapper-shell-syntax',
                'isolated-keychain-name',
                'keychain-preview', 'keychain-preview-read-only',
                'keychain-provision', 'keychain-record-redacted',
                'keychain-item-verification', 'keychain-repeat-idempotent',
                'keychain-cleanup-preview', 'keychain-cleanup-preview-read-only',
                'keychain-cleanup', 'keychain-repeat-cleanup-idempotent',
                'setup-rollback', 'no-setup-external-tools-invoked',
                'preserve:.zshrc', 'preserve:Library/Keychains/unrelated-sentinel',
            ):
                self.assertIn(expected, checks)
            self.assertNotIn('wrapper-reads-isolated-keychain', checks)
            self.assertNotIn('wrapper-refuses-after-keychain-cleanup', checks)
            self.assertEqual(
                [check for check in report['checks'] if check['status'] != 'passed'],
                [],
            )
            transcript = json.dumps(report, sort_keys=True)
            for secret in acceptance.SECRET_VALUES:
                self.assertNotIn(secret, transcript)
            state_path = state_dir / 'state.json'
            if state_path.exists():
                self.assertEqual(json.loads(state_path.read_text())['keychains'], {})

    def test_failure_rolls_back_keychain_and_removes_temporary_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            command, state_dir = install_fake_security(root)
            (state_dir / 'fail-add-generic-password').write_text('fail')
            work_parent = root / 'work'
            work_parent.mkdir(mode=0o700)
            with self.assertRaises(KeychainError) as caught:
                acceptance.run_acceptance(command, work_parent=work_parent)
            message = str(caught.exception)
            self.assertIn('keychain-provision:', message)
            self.assertIn('add-generic-password', message)
            self.assertIn('status 90', message)
            self.assertNotIn(str(root), message)
            for secret in acceptance.SECRET_VALUES:
                self.assertNotIn(secret, message)
            self.assertEqual(list(work_parent.iterdir()), [])
            state_path = state_dir / 'state.json'
            if state_path.exists():
                self.assertEqual(json.loads(state_path.read_text())['keychains'], {})

    def test_main_requires_macos_and_unprivileged_account(self):
        for kwargs in (
            {'platform': 'linux', 'uid': 501, 'euid': 501},
            {'platform': 'darwin', 'uid': 0, 'euid': 0},
            {'platform': 'darwin', 'uid': 501, 'euid': 502},
        ):
            with self.subTest(**kwargs):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as caught:
                        acceptance.main([], **kwargs)
                self.assertEqual(caught.exception.code, 2)
                self.assertIn('requires macOS', stderr.getvalue())

    def test_vm_login_keychain_opt_in_verifies_wrapper_and_cleans_only_created(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            isolated_command, _ = install_fake_security(root)
            login_home, keychain = seed_login_home(root)
            login_command, login_state_dir = install_fake_login_security(root)
            account = default_account()
            write_login_state(login_state_dir, {
                'items': {'unrelated-existing-fixture': {account: 'keep-unrelated'}},
                'fail': {},
            })
            keychain_before = keychain.read_bytes()
            keychain_inode = keychain.lstat().st_ino
            runner, seen = make_wrapper_runner(login_command, keychain)
            work_parent = root / 'work'
            work_parent.mkdir(mode=0o700)

            report = acceptance.run_acceptance(
                isolated_command, work_parent=work_parent,
                vm_login_keychain=True, login_home=login_home,
                login_security_command=login_command,
                wrapper_runner=runner,
            )

            self.assertEqual(report['status'], 'passed')
            self.assertTrue(report['vm_login_keychain'])
            self.assertEqual(report['login_security_command'], 'injected')
            self.assertEqual(report['wrapper_execution'],
                             'login-keychain-fixture-only')
            self.assertEqual(report['wrapper_verification'],
                             'real-login-keychain-lookup')
            self.assertTrue(report['temporary_root_removed'])
            checks = {check['name'] for check in report['checks']}
            for expected in (
                'login-keychain-preflight-absent',
                'login-keychain-fixture-items',
                'login-keychain-wrapper-lookup',
                'login-keychain-wrapper-no-secret-output',
                'login-keychain-cleanup',
            ):
                self.assertIn(expected, checks)
            self.assertEqual(
                [check for check in report['checks'] if check['status'] != 'passed'],
                [],
            )
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0]['wrapper'].name, 'start-litellm.sh')
            self.assertEqual(seen[0]['login_home'], login_home)
            self.assertIn('$HOME/Library/Keychains/login.keychain-db',
                          seen[0]['wrapper_text'])
            self.assertEqual(login_state(login_state_dir)['items'], {
                'unrelated-existing-fixture': {account: 'keep-unrelated'},
            })
            calls = login_calls(login_state_dir)
            added = sorted(
                call[call.index('-s') + 1] for call in calls
                if call[0] == 'add-generic-password'
            )
            deleted = sorted(
                call[call.index('-s') + 1] for call in calls
                if call[0] == 'delete-generic-password'
            )
            self.assertEqual(added, EXPECTED_SERVICES)
            self.assertEqual(deleted, EXPECTED_SERVICES)
            self.assertEqual(keychain.read_bytes(), keychain_before)
            self.assertEqual(keychain.lstat().st_ino, keychain_inode)
            self.assertEqual(list(work_parent.iterdir()), [])
            transcript = json.dumps(report, sort_keys=True)
            for secret in acceptance.SECRET_VALUES:
                self.assertNotIn(secret, transcript)
            self.assertNotIn(str(root), transcript)

    def test_vm_login_keychain_refuses_existing_fixture_service_without_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            isolated_command, _ = install_fake_security(root)
            login_home, keychain = seed_login_home(root)
            login_command, login_state_dir = install_fake_login_security(root)
            account = default_account()
            original = {
                'opencode-stack/database-url': {account: 'existing-fixture-value'},
                'unrelated-existing-fixture': {account: 'keep-unrelated'},
            }
            write_login_state(login_state_dir, {'items': original, 'fail': {}})
            runner, seen = make_wrapper_runner(login_command, keychain)
            work_parent = root / 'work'
            work_parent.mkdir(mode=0o700)

            with self.assertRaises(acceptance.AcceptanceFailure) as caught:
                acceptance.run_acceptance(
                    isolated_command, work_parent=work_parent,
                    vm_login_keychain=True, login_home=login_home,
                    login_security_command=login_command,
                    wrapper_runner=runner,
                )

            message = str(caught.exception)
            self.assertIn('already exists', message)
            self.assertIn('opencode-stack/database-url', message)
            for secret in acceptance.SECRET_VALUES:
                self.assertNotIn(secret, message)
            self.assertNotIn(str(root), message)
            self.assertEqual(login_state(login_state_dir)['items'], original)
            mutating = [
                call for call in login_calls(login_state_dir)
                if call[0] in ('add-generic-password', 'delete-generic-password')
            ]
            self.assertEqual(mutating, [])
            self.assertEqual(seen, [])
            self.assertEqual(list(work_parent.iterdir()), [])

    def test_vm_login_keychain_refuses_missing_or_unsafe_login_keychain(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            isolated_command, _ = install_fake_security(root)
            login_command, login_state_dir = install_fake_login_security(root)
            work_parent = root / 'work'
            work_parent.mkdir(mode=0o700)

            missing_home = root / 'missing-home'
            (missing_home / 'Library' / 'Keychains').mkdir(parents=True, mode=0o700)
            missing_home.chmod(0o700)
            with self.assertRaisesRegex(acceptance.AcceptanceFailure,
                                        'login Keychain'):
                acceptance.run_acceptance(
                    isolated_command, work_parent=work_parent,
                    vm_login_keychain=True, login_home=missing_home,
                    login_security_command=login_command,
                )

            symlink_home, _ = seed_login_home(root)
            keychain = symlink_home / 'Library/Keychains/login.keychain-db'
            outside = root / 'outside-keychain'
            outside.write_bytes(b'outside sentinel\n')
            outside.chmod(0o600)
            keychain.unlink()
            keychain.symlink_to(outside)
            with self.assertRaisesRegex(acceptance.AcceptanceFailure,
                                        'login Keychain'):
                acceptance.run_acceptance(
                    isolated_command, work_parent=work_parent,
                    vm_login_keychain=True, login_home=symlink_home,
                    login_security_command=login_command,
                )
            self.assertEqual(login_calls(login_state_dir), [])
            self.assertEqual(list(work_parent.iterdir()), [])

    def test_vm_login_keychain_failure_cleans_created_items_and_hides_secrets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            isolated_command, _ = install_fake_security(root)
            account = default_account()
            work_parent = root / 'work'
            work_parent.mkdir(mode=0o700)

            login_home, keychain = seed_login_home(root / 'add-failure')
            login_command, login_state_dir = install_fake_login_security(root / 'add-failure')
            write_login_state(login_state_dir, {
                'items': {'unrelated-existing-fixture': {account: 'keep-unrelated'}},
                'fail': {
                    'add-generic-password':
                        'opencode-stack/provider/' + acceptance.FIXTURE_ENV,
                },
            })
            runner, seen = make_wrapper_runner(login_command, keychain)
            with self.assertRaises(acceptance.AcceptanceFailure) as caught:
                acceptance.run_acceptance(
                    isolated_command, work_parent=work_parent,
                    vm_login_keychain=True, login_home=login_home,
                    login_security_command=login_command,
                    wrapper_runner=runner,
                )
            message = str(caught.exception)
            self.assertIn('add-generic-password', message)
            self.assertIn('status 90', message)
            for secret in acceptance.SECRET_VALUES:
                self.assertNotIn(secret, message)
            self.assertNotIn(str(root), message)
            self.assertEqual(seen, [])
            self.assertEqual(login_state(login_state_dir)['items'], {
                'unrelated-existing-fixture': {account: 'keep-unrelated'},
            })
            deleted = sorted(
                call[call.index('-s') + 1]
                for call in login_calls(login_state_dir)
                if call[0] == 'delete-generic-password'
            )
            self.assertEqual(deleted, EXPECTED_SERVICES[:-1])

            login_home, keychain = seed_login_home(root / 'wrapper-failure')
            login_command, login_state_dir = install_fake_login_security(root / 'wrapper-failure')
            write_login_state(login_state_dir, {
                'items': {'unrelated-existing-fixture': {account: 'keep-unrelated'}},
                'fail': {},
            })

            def leaking_runner(wrapper, login_home, receipt):
                return subprocess.CompletedProcess(
                    [str(wrapper)], 0,
                    acceptance.FIXTURE_SECRET.encode('utf-8'), b'',
                )

            with self.assertRaises(acceptance.AcceptanceFailure) as caught:
                acceptance.run_acceptance(
                    isolated_command, work_parent=work_parent,
                    vm_login_keychain=True, login_home=login_home,
                    login_security_command=login_command,
                    wrapper_runner=leaking_runner,
                )
            message = str(caught.exception)
            self.assertIn('printed fixture secret data', message)
            for secret in acceptance.SECRET_VALUES:
                self.assertNotIn(secret, message)
            self.assertNotIn(str(root), message)
            self.assertEqual(login_state(login_state_dir)['items'], {
                'unrelated-existing-fixture': {account: 'keep-unrelated'},
            })
            self.assertEqual(list(work_parent.iterdir()), [])

    def test_main_vm_login_keychain_opt_in(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            isolated_command, _ = install_fake_security(root)
            login_home, keychain = seed_login_home(root)
            login_command, login_state_dir = install_fake_login_security(root)
            write_login_state(login_state_dir, {'items': {}, 'fail': {}})
            runner, _ = make_wrapper_runner(login_command, keychain)
            work_parent = root / 'work'
            work_parent.mkdir(mode=0o700)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                status = acceptance.main(
                    ['--vm-login-keychain'], platform='darwin', uid=501, euid=501,
                    security_command=isolated_command, work_parent=work_parent,
                    login_home=login_home, login_security_command=login_command,
                    wrapper_runner=runner,
                )
            self.assertEqual(status, 0)
            report = json.loads(stdout.getvalue())
            self.assertEqual(report['status'], 'passed')
            self.assertTrue(report['vm_login_keychain'])
            self.assertEqual(report['wrapper_execution'],
                             'login-keychain-fixture-only')
            self.assertEqual(report['login_security_command'], 'injected')
            self.assertTrue(report['temporary_root_removed'])
            self.assertEqual(login_state(login_state_dir)['items'], {})
            self.assertEqual(list(work_parent.iterdir()), [])

    def test_main_runs_with_injected_security_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            command, _ = install_fake_security(root)
            work_parent = root / 'work'
            work_parent.mkdir(mode=0o700)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                status = acceptance.main(
                    [], platform='darwin', uid=501, euid=501,
                    security_command=command, work_parent=work_parent,
                )
            self.assertEqual(status, 0)
            report = json.loads(stdout.getvalue())
            self.assertEqual(report['status'], 'passed')
            self.assertFalse(report['vm_login_keychain'])
            self.assertEqual(report['security_command'], 'injected')
            self.assertEqual(report['login_security_command'], 'not-requested')
            self.assertTrue(report['temporary_root_removed'])
            self.assertEqual(list(work_parent.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
