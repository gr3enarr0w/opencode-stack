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
        self.root = root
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

    def snapshot(self):
        return {str(path.relative_to(self.home)): (
            path.lstat().st_ino, path.lstat().st_mode, path.read_bytes()
            if path.is_file() and not path.is_symlink() else None)
            for path in sorted(self.home.rglob('*'))}

    def make_stage(self, name, marker=None, artifacts=None):
        stage = self.root / name
        stage.mkdir()
        manifest = {}
        for filename, label in zip(self.names, self.labels):
            args = ['/not/executed'] + ([marker] if marker is not None else [])
            data = plistlib.dumps({'Label': label, 'ProgramArguments': args})
            (stage / filename).write_bytes(data)
            manifest[filename] = managed_jobs.sha256(data).hexdigest()
        record = {'jobs': manifest}
        if artifacts is not None:
            artifacts_dir = stage / 'artifacts'
            artifacts_dir.mkdir()
            artifacts_dir.chmod(0o700)
            specs = {}
            for index, (path, (data, mode)) in enumerate(sorted(artifacts.items())):
                source = f'source-{index}'
                source_path = artifacts_dir / source
                source_path.write_bytes(data)
                source_path.chmod(0o600)
                specs[path] = {
                    'source': source,
                    'sha256': managed_jobs.sha256(data).hexdigest(),
                    'mode': mode,
                }
            record = {'version': 2, 'jobs': manifest, 'artifacts': specs}
        manifest_path = self.root / (name + '.ownership.json')
        manifest_path.write_text(json.dumps(record))
        manifest_path.chmod(0o600)
        return stage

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

    def test_upgrade_and_downgrade_real_files_and_registrations(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        old = {name: (self.target / name).read_bytes() for name in self.names}
        old_inodes = {name: (self.target / name).stat().st_ino for name in self.names}
        stage_v2 = self.make_stage('stage-v2', 'v2')
        before = self.snapshot()
        mutations = self.mutations()
        message = manage(self.home, self.launchctl, 'upgrade', stage=stage_v2)
        self.assertEqual(
            message,
            f'Would upgrade {self.launchctl.domain} managed batch (boot out and bootstrap): '
            + ', '.join(self.names) + '; previous generation retained for downgrade.')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.mutations(), mutations)
        message = manage(self.home, self.launchctl, 'upgrade', apply=True, stage=stage_v2)
        self.assertIn('upgraded; registrations loaded; previous generation retained.', message)
        for name in self.names:
            live = self.target / name
            self.assertEqual(live.read_bytes(), (stage_v2 / name).read_bytes())
            self.assertNotEqual(live.read_bytes(), old[name])
            self.assertEqual(live.stat().st_nlink, 2)
            self.assertEqual(live.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.loaded(), dict(
            zip(self.labels, [str(self.target / name) for name in self.names])))
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'valid', 'active': True, 'pending': []})
        self.assertTrue(
            (self.target / managed_jobs.BACKUP / managed_jobs.PREVIOUS / 'jobs').is_dir())
        self.assertFalse((self.target / managed_jobs.BACKUP / managed_jobs.UPGRADING).exists())
        stage_v3 = self.make_stage('stage-v3', 'v3')
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, 'previous managed generation'):
            manage(self.home, self.launchctl, 'upgrade', apply=True, stage=stage_v3)
        self.assertEqual(self.snapshot(), before)
        before = self.snapshot()
        mutations = self.mutations()
        message = manage(self.home, self.launchctl, 'downgrade')
        self.assertEqual(
            message,
            f'Would downgrade {self.launchctl.domain} managed batch (boot out and bootstrap): '
            + ', '.join(self.names) + '; previous generation restored.')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.mutations(), mutations)
        message = manage(self.home, self.launchctl, 'downgrade', apply=True)
        self.assertIn('downgraded; registrations loaded; previous generation restored.', message)
        for name in self.names:
            live = self.target / name
            self.assertEqual(live.read_bytes(), old[name])
            self.assertEqual(live.stat().st_ino, old_inodes[name])
            self.assertEqual(live.stat().st_nlink, 2)
        self.assertEqual(self.loaded(), dict(
            zip(self.labels, [str(self.target / name) for name in self.names])))
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'valid', 'active': True, 'pending': []})
        self.assertFalse((self.target / managed_jobs.BACKUP / managed_jobs.PREVIOUS).exists())
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, 'no previous managed generation'):
            manage(self.home, self.launchctl, 'downgrade', apply=True)
        self.assertEqual(self.snapshot(), before)

    def test_upgrade_with_artifacts_restores_exact_previous_files(self):
        config = '.config/rex/gateway/runtime/config.json'
        helper = '.local/bin/helper'
        extra = '.local/state/opencode/extra.json'
        stage_v1 = self.make_stage('stage-art-v1', 'art1', artifacts={
            config: (b'{"version":1}\n', 0o600),
            helper: (b'#!/bin/sh\necho v1\n', 0o700),
        })
        stage_v2 = self.make_stage('stage-art-v2', 'art2', artifacts={
            config: (b'{"version":2}\n', 0o700),
            extra: (b'{"extra":true}\n', 0o600),
        })
        managed_jobs.manage(self.home, stage_v1, 'apply')
        manage(self.home, self.launchctl, apply=True)
        old_config = self.home / config
        old_helper = self.home / helper
        self.assertEqual(old_config.read_bytes(), b'{"version":1}\n')
        self.assertEqual(old_config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(old_helper.read_bytes(), b'#!/bin/sh\necho v1\n')
        self.assertEqual(old_helper.stat().st_mode & 0o777, 0o700)
        self.assertEqual(old_config.stat().st_nlink, 2)
        old_config_inode = old_config.stat().st_ino
        old_helper_inode = old_helper.stat().st_ino
        mutations = self.mutations()
        message = manage(self.home, self.launchctl, 'upgrade', stage=stage_v2)
        self.assertIn('Would upgrade', message)
        self.assertIn(config, message)
        self.assertIn(extra, message)
        self.assertEqual(self.mutations(), mutations)
        self.assertEqual(old_config.read_bytes(), b'{"version":1}\n')
        self.assertFalse((self.home / extra).exists())
        message = manage(self.home, self.launchctl, 'upgrade', apply=True, stage=stage_v2)
        self.assertIn('upgraded; registrations loaded; previous generation retained.', message)
        new_config = self.home / config
        new_extra = self.home / extra
        self.assertEqual(new_config.read_bytes(), b'{"version":2}\n')
        self.assertEqual(new_config.stat().st_mode & 0o777, 0o700)
        self.assertEqual(new_config.stat().st_nlink, 2)
        self.assertFalse(old_helper.exists())
        self.assertEqual(new_extra.read_bytes(), b'{"extra":true}\n')
        self.assertEqual(new_extra.stat().st_mode & 0o777, 0o600)
        self.assertEqual(new_extra.stat().st_nlink, 2)
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'valid', 'active': True, 'pending': []})
        message = manage(self.home, self.launchctl, 'downgrade', apply=True)
        self.assertIn('downgraded; registrations loaded; previous generation restored.', message)
        restored_config = self.home / config
        restored_helper = self.home / helper
        self.assertEqual(restored_config.read_bytes(), b'{"version":1}\n')
        self.assertEqual(restored_config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(restored_config.stat().st_nlink, 2)
        self.assertEqual(restored_config.stat().st_ino, old_config_inode)
        self.assertEqual(restored_helper.read_bytes(), b'#!/bin/sh\necho v1\n')
        self.assertEqual(restored_helper.stat().st_mode & 0o777, 0o700)
        self.assertEqual(restored_helper.stat().st_nlink, 2)
        self.assertEqual(restored_helper.stat().st_ino, old_helper_inode)
        self.assertFalse(new_extra.exists())
        self.assertEqual(self.loaded(), dict(
            zip(self.labels, [str(self.target / name) for name in self.names])))

    def test_interrupted_inactive_upgrade_recovers_previous_files(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        stage_v2 = self.make_stage('stage-v2', 'v2')
        old = {name: (self.target / name).read_bytes() for name in self.names}
        old_inodes = {name: (self.target / name).stat().st_ino for name in self.names}
        link = os.link

        def fail_publication(src, dst, **kwargs):
            if dst in self.names:
                raise OSError('fixture upgrade publication interrupted')
            return link(src, dst, **kwargs)

        with patch.object(managed_jobs.os, 'link', side_effect=fail_publication):
            with self.assertRaisesRegex(ValueError, 'preview recover, then run recover --apply'):
                manage(self.home, self.launchctl, 'upgrade', apply=True, stage=stage_v2)
        for name in self.names:
            self.assertFalse((self.target / name).exists())
        self.assertTrue((self.target / managed_jobs.BACKUP / managed_jobs.UPGRADING).is_dir())
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'interrupted', 'active': False, 'pending': []})
        self.assertEqual(managed_jobs.inspect_batch(self.home)['status'], 'interrupted')
        before = self.snapshot()
        mutations = self.mutations()
        message = manage(self.home, self.launchctl, 'recover')
        self.assertEqual(
            message,
            f'Would restore the previous managed generation and '
            f'{self.launchctl.domain} registrations to absent.')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.mutations(), mutations)
        message = manage(self.home, self.launchctl, 'recover', apply=True)
        self.assertEqual(message, 'Restored previous managed generation and registrations.')
        for name in self.names:
            live = self.target / name
            self.assertEqual(live.read_bytes(), old[name])
            self.assertEqual(live.stat().st_ino, old_inodes[name])
            self.assertEqual(live.stat().st_nlink, 2)
        self.assertEqual(self.loaded(), {})
        self.assertEqual(self.mutations(), mutations)
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'valid', 'active': False, 'pending': []})
        self.assertEqual(managed_jobs.inspect_batch(self.home)['status'], 'applied')
        self.assertFalse((self.target / managed_jobs.BACKUP / managed_jobs.PREVIOUS).exists())
        self.assertFalse((self.target / managed_jobs.BACKUP / managed_jobs.UPGRADING).exists())

    def test_upgrade_bootstrap_failure_recovers_previous_generation(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        stage_v2 = self.make_stage('stage-v2', 'v2')
        old = {name: (self.target / name).read_bytes() for name in self.names}
        old_inodes = {name: (self.target / name).stat().st_ino for name in self.names}
        self.failures({'bootstrap:' + self.labels[0]: 'before'})
        with self.assertRaisesRegex(ValueError, 'launchctl bootstrap failed'):
            manage(self.home, self.launchctl, 'upgrade', apply=True, stage=stage_v2)
        for name in self.names:
            self.assertEqual((self.target / name).read_bytes(),
                             (stage_v2 / name).read_bytes())
        self.assertEqual(self.loaded(), {})
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'interrupted', 'active': True, 'pending': self.names})
        self.assertTrue((self.target / managed_jobs.BACKUP / managed_jobs.UPGRADING).is_dir())
        self.failures()
        before = self.snapshot()
        message = manage(self.home, self.launchctl, 'recover')
        self.assertEqual(
            message,
            f'Would restore the previous managed generation and '
            f'{self.launchctl.domain} registrations to loaded.')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.loaded(), {})
        message = manage(self.home, self.launchctl, 'recover', apply=True)
        self.assertEqual(message, 'Restored previous managed generation and registrations.')
        for name in self.names:
            live = self.target / name
            self.assertEqual(live.read_bytes(), old[name])
            self.assertEqual(live.stat().st_ino, old_inodes[name])
        self.assertEqual(self.loaded(), dict(
            zip(self.labels, [str(self.target / name) for name in self.names])))
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'valid', 'active': True, 'pending': []})
        self.assertFalse((self.target / managed_jobs.BACKUP / managed_jobs.PREVIOUS).exists())
        self.assertFalse((self.target / managed_jobs.BACKUP / managed_jobs.UPGRADING).exists())

    def test_interrupted_upgrade_recovery_is_retryable(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        stage_v2 = self.make_stage('stage-v2', 'v2')
        old = {name: (self.target / name).read_bytes() for name in self.names}
        old_inodes = {name: (self.target / name).stat().st_ino for name in self.names}
        self.failures({'bootstrap:' + self.labels[0]: 'before'})
        with self.assertRaisesRegex(ValueError, 'launchctl bootstrap failed'):
            manage(self.home, self.launchctl, 'upgrade', apply=True, stage=stage_v2)
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'interrupted', 'active': True, 'pending': self.names})
        self.failures()
        with patch('service_lifecycle.recover_upgrade_batch',
                   side_effect=OSError('fixture recover interruption')):
            with self.assertRaisesRegex(OSError, 'fixture recover interruption'):
                manage(self.home, self.launchctl, 'recover', apply=True)
        for name in self.names:
            self.assertEqual((self.target / name).read_bytes(),
                             (stage_v2 / name).read_bytes())
        self.assertTrue((self.target / managed_jobs.BACKUP / managed_jobs.UPGRADING).is_dir())
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'interrupted', 'active': True, 'pending': self.names})
        message = manage(self.home, self.launchctl, 'recover')
        self.assertEqual(
            message,
            f'Would restore the previous managed generation and '
            f'{self.launchctl.domain} registrations to loaded.')
        message = manage(self.home, self.launchctl, 'recover', apply=True)
        self.assertEqual(message, 'Restored previous managed generation and registrations.')
        for name in self.names:
            live = self.target / name
            self.assertEqual(live.read_bytes(), old[name])
            self.assertEqual(live.stat().st_ino, old_inodes[name])
        self.assertEqual(self.loaded(), dict(
            zip(self.labels, [str(self.target / name) for name in self.names])))
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'valid', 'active': True, 'pending': []})
        self.assertFalse((self.target / managed_jobs.BACKUP / managed_jobs.PREVIOUS).exists())
        self.assertFalse((self.target / managed_jobs.BACKUP / managed_jobs.UPGRADING).exists())

    def test_upgrade_start_failure_restores_prior_registrations(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        stage_v2 = self.make_stage('stage-v2', 'v2')
        old = {name: (self.target / name).read_bytes() for name in self.names}
        with patch.object(managed_jobs, 'mark', side_effect=OSError('fixture upgrade start failure')):
            with self.assertRaisesRegex(ValueError, 'restored prior registrations'):
                manage(self.home, self.launchctl, 'upgrade', apply=True, stage=stage_v2)
        for name in self.names:
            self.assertEqual((self.target / name).read_bytes(), old[name])
        self.assertEqual(self.loaded(), dict(
            zip(self.labels, [str(self.target / name) for name in self.names])))
        self.assertEqual(inspect_lifecycle(self.home, self.launchctl.domain),
                         {'status': 'valid', 'active': True, 'pending': []})
        self.assertFalse((self.target / managed_jobs.BACKUP / managed_jobs.UPGRADING).exists())

    def test_upgrade_refuses_drift_and_unmanaged_artifact(self):
        managed_jobs.manage(self.home, self.stage, 'apply')
        manage(self.home, self.launchctl, apply=True)
        config = '.config/rex/gateway/runtime/config.json'
        stage_v2 = self.make_stage('stage-v2', 'v2', artifacts={
            config: (b'new\n', 0o600),
        })
        existing = self.home / config
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b'unmanaged\n')
        existing.chmod(0o600)
        before = self.snapshot()
        mutations = self.mutations()
        with self.assertRaisesRegex(ValueError, 'unmanaged artifact already exists'):
            manage(self.home, self.launchctl, 'upgrade', apply=True, stage=stage_v2)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.mutations(), mutations)
        self.assertEqual(existing.read_bytes(), b'unmanaged\n')
        existing.unlink()
        target = self.target / self.names[0]
        target.write_bytes(b'drift')
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, 'drifted file'):
            manage(self.home, self.launchctl, 'upgrade', apply=True, stage=stage_v2)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.mutations(), mutations)

    def test_cli_help_does_not_require_launchctl(self):
        result = subprocess.run([sys.executable, str(Path(__file__).with_name('service_lifecycle.py')),
                                 '--help'], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('uninstall', result.stdout)


if __name__ == '__main__':
    unittest.main()
