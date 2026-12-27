"""Regressions for isolated ephemeral Keychain provisioning and cleanup."""

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

from keychain_provision import KeychainError
import keychain_provision as provision
from keychain_test_support import install_fake_security

PROVIDER_ENV = 'KEYCHAIN_TEST_PROVIDER_KEY'
PASSWORD = 'ephemeral-test-password-not-a-credential'
CREDENTIALS = {
    'DATABASE_URL': 'postgresql://test:fixture-db@127.0.0.1:4414/test',
    'LITELLM_MASTER_KEY': 'sk-fixture-master-not-a-credential',
    'LITELLM_SALT_KEY': 'fixture-salt-not-a-credential',
    PROVIDER_ENV: 'fixture-provider-not-a-credential',
}
SERVICES = [
    'opencode-stack/database-url',
    'opencode-stack/litellm-master-key',
    'opencode-stack/litellm-salt-key',
    'opencode-stack/provider/' + PROVIDER_ENV,
]
MUTATIONS = {'create-keychain', 'add-generic-password', 'delete-keychain'}


class KeychainProvisionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.profile = self.root / 'providers.json'
        self.profile.write_text(json.dumps({
            'profiles': [{
                'id': 'fixture',
                'connected': True,
                'operator': 'isolated test',
                'account': 'disposable fixture',
                'endpoint': 'http://127.0.0.1:12345/v1',
                'api_key_env': PROVIDER_ENV,
            }],
            'routes': [{
                'alias': 'local-chat',
                'profile': 'fixture',
                'model': 'openai/local-chat',
            }],
        }), encoding='utf-8')
        self.profile.chmod(0o600)
        self.command, self.state_dir = install_fake_security(self.root)
        self.seeded = {}
        for relative, data in {
            '.zshrc': b'export KEEP=1\n',
            'Documents/keepsake.txt': b'keep this file\n',
            'Library/LaunchAgents/unrelated.plist': b'unrelated job\n',
            'Library/Keychains/unrelated-sentinel': b'keep sibling keychain entry\n',
            'Library/Keychains/login.keychain-db': b'keep production login path sentinel\n',
        }.items():
            path = self.home / relative
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            for parent in path.parents:
                if parent == self.home or self.home not in parent.parents:
                    continue
                parent.chmod(0o700)
            path.write_bytes(data)
            path.chmod(0o600)
            info = path.lstat()
            self.seeded[relative] = (stat.S_IMODE(info.st_mode), info.st_ino, data)

    def snapshot(self, root):
        result = {}
        for path in sorted(root.rglob('*')):
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                result[relative] = ('directory', mode)
            elif stat.S_ISLNK(info.st_mode):
                result[relative] = ('symlink', os.readlink(path))
            else:
                result[relative] = ('file', mode, info.st_ino, path.read_bytes())
        return result

    def assert_seeded_preserved(self):
        for relative, (mode, inode, data) in self.seeded.items():
            path = self.home / relative
            info = path.lstat()
            self.assertFalse(path.is_symlink())
            self.assertEqual(stat.S_IMODE(info.st_mode), mode)
            self.assertEqual(info.st_ino, inode)
            self.assertEqual(path.read_bytes(), data)

    def calls(self):
        log = self.state_dir / 'calls.jsonl'
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def state(self):
        path = self.state_dir / 'state.json'
        return json.loads(path.read_text()) if path.exists() else {'keychains': {}}

    def provision(self, **kwargs):
        return provision.provision(
            self.home, self.profile, CREDENTIALS,
            command=self.command, account='test-account', **kwargs
        )

    def rewrite_keychain_on_security_changes(self):
        wrapper = self.root / 'rewriting-security.py'
        wrapper.write_text(
            'import os\n'
            'import subprocess\n'
            'import sys\n'
            'from pathlib import Path\n'
            f'command = {list(self.command)!r}\n'
            'result = subprocess.run([*command, *sys.argv[1:]])\n'
            'if result.returncode == 0 and sys.argv[1] in (\n'
            "        'unlock-keychain', 'add-generic-password'):\n"
            '    target = Path(sys.argv[-1])\n'
            '    if target.exists():\n'
            '        scratch = target.with_name(target.name + ".rewrite")\n'
            '        scratch.write_bytes(target.read_bytes())\n'
            '        scratch.chmod(0o600)\n'
            '        os.replace(scratch, target)\n'
            'sys.exit(result.returncode)\n',
            encoding='utf-8',
        )
        wrapper.chmod(0o600)
        self.command = (sys.executable, str(wrapper))

    def test_tracks_security_inode_rewrites_across_crud_and_cleanup(self):
        keychain = provision.keychain_path(self.home)
        record = keychain.parent / provision.RECORD_NAME
        self.rewrite_keychain_on_security_changes()

        applied = self.provision(apply=True, password=PASSWORD)
        self.assertEqual(applied['status'], 'applied')
        info = keychain.lstat()
        self.assertEqual(
            json.loads(record.read_text())['keychain'],
            [info.st_dev, info.st_ino],
        )
        verified = self.provision()
        self.assertEqual(verified['status'], 'applied')
        self.assertIn('already provisioned', verified['message'])

        repeated = self.provision(apply=True, password=PASSWORD)
        self.assertEqual(repeated['status'], 'applied')
        self.assertEqual(repeated['message'], 'Isolated Keychain already provisioned.')
        rewritten = keychain.lstat()
        self.assertNotEqual(rewritten.st_ino, info.st_ino)
        self.assertEqual(
            json.loads(record.read_text())['keychain'],
            [rewritten.st_dev, rewritten.st_ino],
        )
        self.assert_seeded_preserved()

        preview = provision.cleanup(self.home, command=self.command)
        self.assertEqual(preview['status'], 'applied')
        cleaned = provision.cleanup(self.home, apply=True, command=self.command)
        self.assertEqual(cleaned['status'], 'rolled-back')
        self.assertFalse(keychain.exists())
        self.assertFalse(record.exists())
        self.assertEqual(self.state()['keychains'], {})
        self.assert_seeded_preserved()

    def test_replacement_is_still_denied_after_tracked_rewrites(self):
        keychain = provision.keychain_path(self.home)
        record = keychain.parent / provision.RECORD_NAME
        self.rewrite_keychain_on_security_changes()
        self.assertEqual(
            self.provision(apply=True, password=PASSWORD)['status'], 'applied'
        )
        original = keychain.read_bytes()
        replacement = keychain.parent / 'replacement-after-rewrite'
        replacement.write_bytes(b'replacement-after-security-rewrites\n')
        replacement.chmod(0o600)
        os.replace(replacement, keychain)
        with self.assertRaisesRegex(KeychainError, 'was replaced'):
            self.provision()
        with self.assertRaisesRegex(KeychainError, 'was replaced'):
            self.provision(apply=True, password=PASSWORD)
        with self.assertRaisesRegex(KeychainError, 'was replaced'):
            provision.cleanup(self.home, apply=False, command=self.command)
        with self.assertRaisesRegex(KeychainError, 'was replaced'):
            provision.cleanup(self.home, apply=True, command=self.command)
        self.assertNotEqual(keychain.read_bytes(), original)
        self.assertEqual(keychain.read_bytes(), b'replacement-after-security-rewrites\n')
        self.assertTrue(record.exists())
        self.assert_seeded_preserved()

    def test_preview_apply_verify_repeat_cleanup_and_preserve_state(self):
        keychain = provision.keychain_path(self.home)
        record = keychain.parent / provision.RECORD_NAME
        self.assertEqual(provision.KEYCHAIN_NAME, 'opencode-acceptance.keychain-db')
        self.assertEqual(keychain.name, 'opencode-acceptance.keychain-db')
        self.assertNotEqual(
            keychain, self.home / 'Library/Keychains/login.keychain-db'
        )
        before = self.snapshot(self.home)

        preview = self.provision()
        self.assertEqual(preview['status'], 'absent')
        self.assertEqual(preview['action'], 'preview')
        self.assertEqual(preview['services'], SERVICES)
        self.assertEqual(self.snapshot(self.home), before)
        self.assertEqual(self.calls(), [])

        applied = self.provision(apply=True, password=PASSWORD)
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual(applied['action'], 'apply')
        self.assertEqual(applied['services'], SERVICES)
        self.assertTrue(keychain.is_file() and not keychain.is_symlink())
        self.assertEqual(stat.S_IMODE(keychain.stat().st_mode), 0o600)
        self.assertTrue(record.is_file() and not record.is_symlink())
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        record_bytes = record.read_bytes()
        for value in (*CREDENTIALS.values(), PASSWORD):
            self.assertNotIn(value.encode('utf-8'), record_bytes)
        self.assert_seeded_preserved()
        stored = next(iter(self.state()['keychains'].values()))
        self.assertEqual(list(self.state()['keychains']), [str(keychain)])
        self.assertTrue(stored['unlocked'])
        for service, value in (
            ('opencode-stack/database-url', CREDENTIALS['DATABASE_URL']),
            ('opencode-stack/litellm-master-key', CREDENTIALS['LITELLM_MASTER_KEY']),
            ('opencode-stack/litellm-salt-key', CREDENTIALS['LITELLM_SALT_KEY']),
            ('opencode-stack/provider/' + PROVIDER_ENV, CREDENTIALS[PROVIDER_ENV]),
        ):
            self.assertEqual(stored['items'][service], {
                'account': 'test-account', 'value': value,
            })

        verified = self.provision()
        self.assertEqual(verified['status'], 'applied')
        self.assertIn('already provisioned', verified['message'])
        self.assert_seeded_preserved()

        keychain_info = keychain.stat()
        record_info = record.stat()
        mutations_before = len([c for c in self.calls() if c and c[0] in MUTATIONS])
        repeated = self.provision(apply=True, password=PASSWORD)
        self.assertEqual(repeated['status'], 'applied')
        self.assertEqual(repeated['message'], 'Isolated Keychain already provisioned.')
        self.assertEqual(keychain.stat().st_ino, keychain_info.st_ino)
        self.assertEqual(record.stat().st_ino, record_info.st_ino)
        self.assertEqual(record.read_bytes(), record_bytes)
        mutations_after = [c for c in self.calls() if c and c[0] in MUTATIONS]
        self.assertEqual(len(mutations_after), mutations_before)
        self.assert_seeded_preserved()

        cleanup_preview = provision.cleanup(
            self.home, command=self.command
        )
        self.assertEqual(cleanup_preview['status'], 'applied')
        self.assertEqual(cleanup_preview['action'], 'preview')
        self.assertEqual(cleanup_preview['services'], SERVICES)
        self.assertTrue(keychain.exists() and record.exists())
        self.assert_seeded_preserved()

        cleaned = provision.cleanup(self.home, apply=True, command=self.command)
        self.assertEqual(cleaned['status'], 'rolled-back')
        self.assertEqual(cleaned['services'], SERVICES)
        self.assertFalse(keychain.exists())
        self.assertFalse(record.exists())
        self.assertEqual(self.state()['keychains'], {})
        self.assert_seeded_preserved()

        again = provision.cleanup(self.home, apply=True, command=self.command)
        self.assertEqual(again['status'], 'absent')
        self.assertFalse(keychain.exists())
        self.assertFalse(record.exists())
        self.assert_seeded_preserved()
        delete_calls = [c for c in self.calls() if c and c[0] == 'delete-keychain']
        self.assertEqual(len(delete_calls), 1)

    def test_refuses_existing_unmanaged_keychain_and_current_home(self):
        keychain = provision.keychain_path(self.home)
        keychain.write_bytes(b'existing user keychain sentinel\n')
        keychain.chmod(0o600)
        before = self.snapshot(self.home)

        preview = self.provision()
        self.assertEqual(preview['status'], 'unmanaged')
        self.assertEqual(self.snapshot(self.home), before)
        with self.assertRaisesRegex(KeychainError, 'Refusing to overwrite'):
            self.provision(apply=True, password=PASSWORD)
        self.assertEqual(keychain.read_bytes(), b'existing user keychain sentinel\n')
        with self.assertRaisesRegex(KeychainError, 'Refusing to remove an unmanaged'):
            provision.cleanup(self.home, apply=True, command=self.command)
        self.assertEqual(self.snapshot(self.home), before)
        self.assertEqual(self.calls(), [])

        with self.assertRaisesRegex(KeychainError, 'current user home'):
            provision.provision(
                Path.home(), self.profile, CREDENTIALS,
                apply=True, password=PASSWORD, command=self.command,
            )
        with self.assertRaisesRegex(KeychainError, 'current user home'):
            provision.cleanup(Path.home(), apply=True, command=self.command)
        self.assertEqual(self.calls(), [])

    def test_failed_apply_rolls_back_and_rejects_bad_profile_or_links(self):
        keychain = provision.keychain_path(self.home)
        (self.state_dir / 'fail-add-generic-password').write_text('fail')
        with self.assertRaises(KeychainError) as caught:
            self.provision(apply=True, password=PASSWORD)
        message = str(caught.exception)
        self.assertIn('Cannot provision the isolated Keychain', message)
        self.assertIn('add-generic-password', message)
        self.assertIn('status 90', message)
        self.assertNotIn(str(self.home), message)
        for value in (*CREDENTIALS.values(), PASSWORD):
            self.assertNotIn(value, message)
        self.assertFalse(keychain.exists())
        self.assertFalse((keychain.parent / provision.RECORD_NAME).exists())
        self.assertEqual(self.state()['keychains'], {})
        self.assert_seeded_preserved()
        self.assertIn(
            'delete-keychain', [c[0] for c in self.calls() if c and c[0]],
        )
        (self.state_dir / 'fail-add-generic-password').unlink()

        (self.state_dir / 'fail-create-keychain').write_text(
            'SecKeychainCreate: The specified keychain could not be found in /secret/path.\n'
        )
        with self.assertRaises(KeychainError) as caught:
            self.provision(apply=True, password=PASSWORD)
        message = str(caught.exception)
        self.assertIn('create-keychain', message)
        self.assertIn('status 90', message)
        self.assertIn('reason keychain-not-found', message)
        self.assertNotIn('/secret/path', message)
        self.assertNotIn(str(self.home), message)
        self.assertFalse(keychain.exists())
        self.assertEqual(self.state()['keychains'], {})
        (self.state_dir / 'fail-create-keychain').unlink()

        (self.state_dir / 'fail-unlock-keychain').write_text(
            'SecKeychainUnlock: User interaction is not allowed.\n'
        )
        with self.assertRaises(KeychainError) as caught:
            self.provision(apply=True, password=PASSWORD)
        message = str(caught.exception)
        self.assertIn('unlock-keychain', message)
        self.assertIn('reason interaction-not-allowed', message)
        self.assertFalse(keychain.exists())
        self.assertFalse((keychain.parent / provision.RECORD_NAME).exists())
        self.assertEqual(self.state()['keychains'], {})
        (self.state_dir / 'fail-unlock-keychain').unlink()

        missing = dict(CREDENTIALS)
        missing.pop(PROVIDER_ENV)
        with self.assertRaisesRegex(KeychainError, 'Missing or unsafe Keychain value'):
            provision.provision(
                self.home, self.profile, missing,
                apply=True, password=PASSWORD, command=self.command,
            )
        calls_before = len(self.calls())
        bad_profile = self.root / 'bad-profile.json'
        bad_profile.write_text('{"profiles": [], "routes": []}', encoding='utf-8')
        with self.assertRaisesRegex(KeychainError, 'Cannot validate the provider profile'):
            provision.provision(
                self.home, bad_profile, CREDENTIALS,
                apply=True, password=PASSWORD, command=self.command,
            )
        self.assertEqual(len(self.calls()), calls_before)
        self.assertFalse(keychain.exists())

        unsafe_home = self.root / 'unsafe-home'
        (unsafe_home / 'Library').mkdir(parents=True, mode=0o700)
        outside = self.root / 'outside-keychains'
        outside.mkdir(mode=0o700)
        (unsafe_home / 'Library' / 'Keychains').symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(KeychainError, 'Keychain directory'):
            provision.provision(
                unsafe_home, self.profile, CREDENTIALS,
                command=self.command, account='test-account',
            )
        self.assertEqual(list(outside.iterdir()), [])

    def test_resumes_prepared_provisioning_and_respects_cleanup_phase(self):
        keychain = provision.keychain_path(self.home)
        record_path = keychain.parent / provision.RECORD_NAME
        applied = self.provision(apply=True, password=PASSWORD)
        self.assertEqual(applied['status'], 'applied')
        record = json.loads(record_path.read_text(encoding='utf-8'))
        record['phase'] = 'prepared'
        record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
        record_path.chmod(0o600)
        state = self.state()
        stored = state['keychains'][str(keychain)]
        del stored['items']['opencode-stack/provider/' + PROVIDER_ENV]
        (self.state_dir / 'state.json').write_text(json.dumps(state, sort_keys=True))

        preview = self.provision()
        self.assertEqual(preview['status'], 'interrupted')
        self.assertIn('apply would finish', preview['message'])
        finished = self.provision(apply=True, password=PASSWORD)
        self.assertEqual(finished['status'], 'applied')
        self.assertIn('Finished provisioning', finished['message'])
        self.assertIn(
            'opencode-stack/provider/' + PROVIDER_ENV,
            self.state()['keychains'][str(keychain)]['items'],
        )
        self.assertEqual(json.loads(record_path.read_text())['phase'], 'applied')

        record = json.loads(record_path.read_text(encoding='utf-8'))
        record['phase'] = 'cleanup'
        record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
        record_path.chmod(0o600)
        preview_cleanup = provision.cleanup(
            self.home, apply=False, command=self.command,
        )
        self.assertEqual(preview_cleanup['status'], 'interrupted')
        cleaned = provision.cleanup(self.home, apply=True, command=self.command)
        self.assertEqual(cleaned['status'], 'rolled-back')
        self.assertFalse(keychain.exists())
        self.assertFalse(record_path.exists())
        self.assert_seeded_preserved()

    def test_missing_item_phrase_is_accepted_when_status_differs(self):
        (self.state_dir / 'missing-item-status').write_text('1')
        applied = self.provision(apply=True, password=PASSWORD)
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual(applied['services'], SERVICES)
        self.assert_seeded_preserved()
        cleaned = provision.cleanup(self.home, apply=True, command=self.command)
        self.assertEqual(cleaned['status'], 'rolled-back')
        self.assertFalse(provision.keychain_path(self.home).exists())

    def test_refuses_item_drift_and_replaced_keychain(self):
        keychain = provision.keychain_path(self.home)
        record = keychain.parent / provision.RECORD_NAME
        self.assertEqual(
            self.provision(apply=True, password=PASSWORD)['status'], 'applied'
        )
        state = self.state()
        state['keychains'][str(keychain)]['items'][
            'opencode-stack/database-url'
        ]['value'] = 'drifted-fixture-value'
        (self.state_dir / 'state.json').write_text(json.dumps(state, sort_keys=True))

        with self.assertRaisesRegex(KeychainError, 'differ from the requested profile'):
            self.provision()
        with self.assertRaisesRegex(KeychainError, 'differ from the requested profile'):
            self.provision(apply=True, password=PASSWORD)
        self.assertTrue(keychain.exists() and record.exists())

        replacement = keychain.parent / 'replacement-fixture-keychain'
        replacement.write_bytes(b'replacement-fixture-keychain\n')
        replacement.chmod(0o600)
        os.replace(replacement, keychain)
        with self.assertRaisesRegex(KeychainError, 'was replaced'):
            self.provision()
        with self.assertRaisesRegex(KeychainError, 'was replaced'):
            self.provision(apply=True, password=PASSWORD)
        with self.assertRaisesRegex(KeychainError, 'was replaced'):
            provision.cleanup(self.home, apply=False, command=self.command)
        with self.assertRaisesRegex(KeychainError, 'was replaced'):
            provision.cleanup(self.home, apply=True, command=self.command)
        self.assertEqual(keychain.read_bytes(), b'replacement-fixture-keychain\n')
        self.assertTrue(record.exists())
        self.assert_seeded_preserved()


if __name__ == '__main__':
    unittest.main()
