import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from install_inventory import SERVICE_JOURNAL
import managed_jobs
from service_lifecycle import Launchctl, inspect_lifecycle, manage


FAKE = '''\
    import json
    from pathlib import Path
    import sys

    root = Path(sys.argv[1])
    command, *args = sys.argv[2:]
    with (root / 'calls').open('a') as log:
        print(json.dumps([command, *args]), file=log)
    state = root / 'loaded.json'
    jobs = json.loads(state.read_text())
    label = Path(args[1]).stem if command == 'bootstrap' else args[0].split('/')[-1]
    failures = json.loads((root / 'failures.json').read_text())
    failure = failures.get(command + ':' + label)
    if failure == 'before':
        sys.exit(5)
    if failure == 'missing-domain':
        print('Could not find domain for user gui: 123', file=sys.stderr)
        sys.exit(113)
    if command == 'print':
        if label not in jobs:
            print('Bad request.', file=sys.stderr)
            print(f'Could not find service "{label}" in domain for user gui: 123', file=sys.stderr)
            sys.exit(113)
        print(f'{args[0]} = {{')
        print(f'\\tpath = {jobs[label]}')
        print('}')
    elif command == 'bootstrap':
        assert args[0] == 'gui/123' and label not in jobs
        assert Path(args[1]).is_file()
        jobs[label] = args[1]
    elif command == 'bootout':
        assert args == [f'gui/123/{label}']
        del jobs[label]
    else:
        sys.exit(99)
    if command != 'print':
        state.write_text(json.dumps(jobs))
    sys.exit(5 if failure == 'after' else 0)
'''


class ServiceLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.home = root / 'isolated home'
        self.home.mkdir()
        self.target = self.home / 'Library' / 'LaunchAgents'
        self.fake = root / 'fake'
        self.fake.mkdir()
        script = self.fake / 'launchctl.py'
        script.write_text(textwrap.dedent(FAKE))
        self.launchctl = Launchctl((sys.executable, str(script), str(self.fake)), 123)
        self.set_loaded({})
        self.failures()
        self.names = sorted(managed_jobs.JOBS)[:2]
        self.labels = [Path(name).stem for name in self.names]
        self.stage = root / 'stage'
        self.stage.mkdir()
        manifest = {}
        for name, label in zip(self.names, self.labels):
            data = plistlib.dumps({'Label': label, 'ProgramArguments': ['/not/executed']})
            (self.stage / name).write_bytes(data)
            manifest[name] = managed_jobs.sha256(data).hexdigest()
        (root / 'stage.ownership.json').write_text(json.dumps({'jobs': manifest}))
        (root / 'stage.ownership.json').chmod(0o600)

    def set_loaded(self, jobs):
        (self.fake / 'loaded.json').write_text(json.dumps(jobs))

    def loaded(self):
        return json.loads((self.fake / 'loaded.json').read_text())

    def failures(self, rules=None):
        (self.fake / 'failures.json').write_text(json.dumps(rules or {}))

    def calls(self):
        path = self.fake / 'calls'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def mutations(self):
        return [call for call in self.calls() if call[0] != 'print']

    def test_requires_managed_batch_and_refuses_matching_preexisting_file(self):
        self.target.mkdir(parents=True)
        path = self.target / self.names[0]
        data = (self.stage / path.name).read_bytes()
        path.write_bytes(data)
        self.assertIn('No managed backup', manage(self.home, self.launchctl, 'uninstall', True))
        with self.assertRaisesRegex(ValueError, 'unmanaged destination'):
            managed_jobs.manage(self.home, self.stage, 'apply')
        self.assertEqual(self.calls(), [])
        self.assertEqual(path.read_bytes(), data)

    def test_preview_activate_rollback_uninstall_and_reruns(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        other = self.target / 'unrelated.plist'
        other.write_text('leave alone')
        original = set(self.target.iterdir())
        self.assertIn('Would bootstrap gui/123', manage(self.home, self.launchctl))
        self.assertEqual(set(self.target.iterdir()), original)
        self.assertEqual(self.mutations(), [])
        manage(self.home, self.launchctl, apply=True)
        self.assertEqual(self.loaded(), dict(zip(self.labels, [str(self.target / n) for n in self.names])))
        manage(self.home, self.launchctl, apply=True)
        self.assertEqual([call[0] for call in self.mutations()], ['bootstrap'] * 2)
        manage(self.home, self.launchctl, 'rollback', True)
        self.assertEqual(self.loaded(), {})
        self.assertTrue(all((self.target / n).exists() for n in self.names))
        manage(self.home, self.launchctl, apply=True)
        before = self.mutations()
        self.assertIn('would remove verified', manage(self.home, self.launchctl, 'uninstall'))
        self.assertEqual(before, self.mutations())
        manage(self.home, self.launchctl, 'uninstall', True)
        self.assertEqual(self.loaded(), {})
        self.assertTrue(all(not (self.target / n).exists() for n in self.names))
        self.assertEqual(other.read_text(), 'leave alone')
        self.assertTrue((self.target / managed_jobs.BACKUP / 'backup.json').is_file())
        before = self.mutations()
        self.assertIn('already uninstalled', manage(self.home, self.launchctl, 'uninstall', True))
        self.assertEqual(before, self.mutations())

    def test_inspect_lifecycle_reports_journal_state_without_writing(self):
        domain = self.launchctl.domain
        self.assertEqual(inspect_lifecycle(self.home, domain),
                         {'status': 'absent', 'active': False, 'pending': []})
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        before = {str(path.relative_to(self.home)): (
            path.lstat().st_ino, path.lstat().st_mode, path.read_bytes()
            if path.is_file() and not path.is_symlink() else None)
            for path in sorted(self.home.rglob('*'))}
        self.assertEqual(inspect_lifecycle(self.home, domain),
                         {'status': 'valid', 'active': True, 'pending': []})
        self.assertEqual({str(path.relative_to(self.home)): (
            path.lstat().st_ino, path.lstat().st_mode, path.read_bytes()
            if path.is_file() and not path.is_symlink() else None)
            for path in sorted(self.home.rglob('*'))}, before)
        journal = self.home / SERVICE_JOURNAL
        state = json.loads(journal.read_text())
        state['pending'] = self.names[:1]
        journal.write_text(json.dumps(state))
        self.assertEqual(inspect_lifecycle(self.home, domain),
                         {'status': 'interrupted', 'active': True, 'pending': self.names[:1]})
        state['pending'] = []
        state['binding'][1] = 'gui/other'
        journal.write_text(json.dumps(state))
        self.assertEqual(inspect_lifecycle(self.home, domain),
                         {'status': 'drift', 'active': False, 'pending': []})
        journal.write_text('not json')
        self.assertEqual(inspect_lifecycle(self.home, domain)['status'], 'drift')
        journal.chmod(0o644)
        self.assertEqual(inspect_lifecycle(self.home, domain)['status'], 'unverified')
        self.assertEqual(journal.stat().st_mode & 0o777, 0o644)

    def test_unconfirmed_bootout_keeps_recovery_journal(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        with patch.object(self.launchctl, 'loaded', return_value=True), \
                patch('service_lifecycle.time', **{'monotonic.side_effect': [0, 16]}):
            with self.assertRaisesRegex(ValueError, 'bootout.*timed out'):
                manage(self.home, self.launchctl, 'uninstall', True)
        self.assertEqual(json.loads((self.home / SERVICE_JOURNAL).read_text())['pending'], self.names[:1])
        self.assertTrue(all((self.target / n).exists() for n in self.names))
        manage(self.home, self.launchctl, 'recover', True)
        self.assertEqual(len(self.loaded()), 2)

    def test_delayed_bootout_does_not_repeat_mutation(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        original = self.launchctl.loaded
        delayed = set()

        def observe(path):
            if not original(path) and path not in delayed:
                delayed.add(path)
                return True
            return original(path)

        with patch.object(self.launchctl, 'loaded', side_effect=observe):
            manage(self.home, self.launchctl, 'rollback', True)
        self.assertEqual(len(delayed), 2)
        self.assertEqual([c[0] for c in self.mutations()], ['bootstrap'] * 2 + ['bootout'] * 2)
        self.assertEqual(self.loaded(), {})

    def test_failure_after_bootstrap_restores_prior_state(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        self.failures({'bootstrap:' + self.labels[1]: 'after'})
        with self.assertRaisesRegex(ValueError, 'restored prior registrations'):
            manage(self.home, self.launchctl, apply=True)
        self.assertEqual(self.loaded(), {})
        self.assertEqual([call[0] for call in self.mutations()], ['bootstrap'] * 2 + ['bootout'] * 2)
        self.assertEqual(json.loads((self.home / SERVICE_JOURNAL).read_text())['pending'], [])

    def test_failed_rollback_recovery_and_retry_uninstall(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        self.failures({'bootout:' + self.labels[1]: 'after', 'bootstrap:' + self.labels[1]: 'before'})
        with self.assertRaisesRegex(ValueError, 'rollback incomplete'):
            manage(self.home, self.launchctl, 'uninstall', True)
        self.assertTrue(all((self.target / n).exists() for n in self.names))
        self.assertEqual(self.loaded(), {})
        before = self.mutations()
        self.assertIn('Would restore', manage(self.home, self.launchctl, 'recover'))
        with self.assertRaisesRegex(ValueError, 'operation interrupted'):
            manage(self.home, self.launchctl, 'uninstall', True)
        self.assertEqual(before, self.mutations())
        self.failures()
        manage(self.home, self.launchctl, 'recover', True)
        self.assertEqual(set(self.loaded()), set(self.labels))
        manage(self.home, self.launchctl, 'uninstall', True)
        self.assertEqual(self.loaded(), {})

    def test_runtime_and_filesystem_drift_refused(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        path = self.target / self.names[0]
        for registered in ('/unrelated.plist', str(path)):
            self.set_loaded({self.labels[0]: registered})
            with self.assertRaisesRegex(ValueError, 'verify registered plist path|registration drift'):
                manage(self.home, self.launchctl, 'uninstall', True)
            self.assertEqual(self.mutations(), [])
        self.set_loaded({})
        for failure in ('before', 'missing-domain'):
            self.failures({'print:' + self.labels[0]: failure})
            with self.assertRaisesRegex(ValueError, 'cannot inspect'):
                manage(self.home, self.launchctl, apply=True)
        self.assertEqual(self.mutations(), [])
        path.unlink()
        path.symlink_to(self.stage / path.name)
        before = self.calls()
        with self.assertRaisesRegex(ValueError, 'not a regular file'):
            manage(self.home, self.launchctl, apply=True)
        self.assertEqual(before, self.calls())
        path.unlink()
        os.link(self.target / managed_jobs.BACKUP / path.name, path)
        path.write_text('edited in place')
        with self.assertRaisesRegex(ValueError, 'drifted file'):
            manage(self.home, self.launchctl, 'uninstall', True)
        self.assertEqual(before, self.calls())

    def test_interruption_after_bootstrap_leaves_recoverable_intent(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        bootstrap = self.launchctl.change

        def interrupt(path, active):
            bootstrap(path, active)
            raise KeyboardInterrupt

        with patch.object(self.launchctl, 'change', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                manage(self.home, self.launchctl, apply=True)
        self.assertEqual(set(self.loaded()), {self.labels[0]})
        self.assertIn('Would restore', manage(self.home, self.launchctl, 'recover'))
        manage(self.home, self.launchctl, 'recover', True)
        self.assertEqual(self.loaded(), {})

    def test_resume_interrupted_file_removal(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        (self.target / managed_jobs.BACKUP / 'rollback').mkdir(mode=0o700)
        (self.target / self.names[0]).unlink()
        self.assertIn('File removal interrupted', manage(self.home, self.launchctl))
        manage(self.home, self.launchctl, 'uninstall', True)
        self.assertTrue((self.target / managed_jobs.BACKUP / 'rolled-back').is_dir())
        self.assertEqual(self.mutations(), [])

    def test_file_rollback_refuses_after_lifecycle_activation(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        loaded = self.loaded()
        calls = self.mutations()
        before = {str(path.relative_to(self.home)): (
            path.lstat().st_ino, path.lstat().st_mode, path.read_bytes()
            if path.is_file() and not path.is_symlink() else None)
            for path in sorted(self.home.rglob('*'))}
        script = Path(managed_jobs.__file__).with_name('managed_jobs.py')
        result = subprocess.run([sys.executable, str(script), '--home', str(self.home), '--rollback'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('service_lifecycle', result.stderr)
        with self.assertRaisesRegex(ValueError, 'service_lifecycle'):
            managed_jobs.manage(self.home, None, 'rollback')
        self.assertEqual(self.loaded(), loaded)
        self.assertEqual(self.mutations(), calls)
        after = {str(path.relative_to(self.home)): (
            path.lstat().st_ino, path.lstat().st_mode, path.read_bytes()
            if path.is_file() and not path.is_symlink() else None)
            for path in sorted(self.home.rglob('*'))}
        self.assertEqual(after, before)
        self.assertTrue(json.loads((self.home / SERVICE_JOURNAL).read_text())['active'])

    def test_cli_help_does_not_require_launchctl(self):
        result = subprocess.run([sys.executable, str(Path(__file__).with_name('service_lifecycle.py')),
                                 '--help'], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('uninstall', result.stdout)


if __name__ == '__main__':
    unittest.main()
