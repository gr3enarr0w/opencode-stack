"""Regressions for isolated fresh-home Keychain live acceptance harness."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import keychain_live_acceptance as acceptance
from keychain_provision import KeychainError
from keychain_test_support import install_fake_security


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
            self.assertEqual(report['security_command'], 'injected')
            self.assertTrue(report['temporary_root_removed'])
            self.assertEqual(list(work_parent.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
