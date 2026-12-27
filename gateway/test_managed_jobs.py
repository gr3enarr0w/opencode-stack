import json
import os
from contextlib import ExitStack
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import managed_jobs
import stage_launchagents

SCRIPT = Path(__file__).with_name('managed_jobs.py').resolve()


class ManagedJobsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.target = self.home / 'Library/LaunchAgents'
        self.backup = self.target / managed_jobs.BACKUP
        self.stage = self.root / 'stage'
        self.manifest = self.root / 'stage.ownership.json'
        gateway = self.root / 'gateway'
        gateway.mkdir()
        self.names = ['local.opencodestack.broker.plist', 'local.opencodestack.catalog.plist']
        for name in self.names:
            (gateway / name).write_bytes(plistlib.dumps({
                'Label': name[:-6],
                'ProgramArguments': ['/bin/sh', '__OPENCODE_STACK_GATEWAY__/run.sh'],
            }))
        stage_launchagents.stage(gateway, self.stage, record_ownership=True)
        self.payloads = {name: (self.stage / name).read_bytes() for name in self.names}

    def cli(self, *args, ok=True):
        result = subprocess.run([sys.executable, SCRIPT, '--home', self.home, *args],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return result.stdout if ok else result.stderr

    def test_preview_apply_and_rollback_are_repeatable(self):
        self.assertIn('Would provision', self.cli('--stage', self.stage))
        self.assertEqual(list(self.home.iterdir()), [])
        self.cli('--rollback')
        self.assertEqual(list(self.home.iterdir()), [])
        self.target.mkdir(parents=True)
        unrelated = self.target / 'other.plist'
        unrelated.write_text('keep')
        self.cli('--apply', '--stage', self.stage)
        record = (self.backup / 'backup.json').read_bytes()
        inodes = {name: (self.target / name).stat().st_ino for name in self.names}
        for name in self.names:
            self.assertEqual((self.target / name).read_bytes(), self.payloads[name])
        self.assertIn('already provisioned', self.cli('--apply', '--stage', self.stage))
        self.assertEqual(inodes, {name: (self.target / name).stat().st_ino for name in self.names})
        self.manifest.unlink()
        self.assertIn('already provisioned', self.cli())
        self.cli('--rollback')
        self.assertIn('already rolled back', self.cli('--rollback'))
        self.assertEqual(set(self.target.iterdir()), {self.backup, unrelated})
        self.assertEqual(unrelated.read_text(), 'keep')
        self.assertEqual((self.backup / 'backup.json').read_bytes(), record)
        self.cli('--apply', ok=False)

    def test_refuses_untracked_even_if_bytes_match(self):
        self.target.mkdir(parents=True)
        conflict = self.target / self.names[-1]
        conflict.write_bytes(self.payloads[conflict.name])
        for mode in ((), ('--apply',)):
            self.assertIn('unmanaged', self.cli(*mode, '--stage', self.stage, ok=False))
        self.assertFalse(self.backup.exists())
        self.assertEqual(list(self.target.iterdir()), [conflict])
        self.cli('--rollback')
        self.assertEqual(conflict.read_bytes(), self.payloads[conflict.name])

    def test_stage_manifest_and_payload_validation(self):
        original = self.manifest.read_bytes()
        invalid = [b'{"jobs": {}, "jobs": {}}', b'{"jobs": {"../other.plist": "bad"}}']
        jobs = json.loads(original)['jobs']
        jobs[self.names[0]] = '0' * 64
        invalid.append(json.dumps({'jobs': jobs}).encode())
        for data in invalid:
            with self.subTest(data=data):
                self.manifest.write_bytes(data)
                self.cli('--apply', '--stage', self.stage, ok=False)
                self.assertEqual(list(self.home.iterdir()), [])
        self.manifest.write_bytes(original)
        self.manifest.chmod(0o644)
        self.cli('--stage', self.stage, ok=False)
        self.manifest.chmod(0o600)
        os.link(self.stage / self.names[0], self.root / 'extra-link')
        self.cli('--stage', self.stage, ok=False)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_refuses_links_and_unsafe_directories(self):
        library = self.target.parent
        outside = self.root / 'outside'
        outside.mkdir()
        library.symlink_to(outside, target_is_directory=True)
        self.cli('--apply', '--stage', self.stage, ok=False)
        self.assertEqual(list(outside.iterdir()), [])
        library.unlink()
        self.target.mkdir(parents=True)
        library.chmod(0o777)
        self.cli('--apply', '--stage', self.stage, ok=False)
        library.chmod(0o700)
        dest = self.target / self.names[0]
        sentinel = outside / 'keep'
        sentinel.write_text('untouched')
        dest.symlink_to(sentinel)
        self.cli('--apply', '--stage', self.stage, ok=False)
        self.assertTrue(dest.is_symlink())
        self.assertEqual(sentinel.read_text(), 'untouched')
        self.assertFalse(self.backup.exists())
        self.backup.symlink_to(outside, target_is_directory=True)
        self.cli('--rollback', ok=False)
        self.assertTrue(self.backup.is_symlink())
        self.assertEqual(list(outside.iterdir()), [sentinel])

    def test_refuses_drift_before_removing_any_job(self):
        self.cli('--apply', '--stage', self.stage)
        first, second = (self.target / name for name in self.names)
        second.write_bytes(b'drift')
        self.cli('--rollback', ok=False)
        self.assertEqual(first.read_bytes(), self.payloads[first.name])
        self.assertEqual(second.read_bytes(), b'drift')
        second.write_bytes(self.payloads[second.name])
        second.unlink()
        second.write_bytes(self.payloads[second.name])
        self.cli('--rollback', ok=False)  # Identical bytes, different inode.
        self.assertTrue(first.exists())
        self.assertFalse((self.backup / 'rollback').exists())

    def test_refuses_file_changes_when_lifecycle_journal_exists(self):
        from install_inventory import SERVICE_JOURNAL

        self.cli('--apply', '--stage', self.stage)
        journal = self.home / SERVICE_JOURNAL
        journal.write_text('{"managed":"elsewhere"}')
        journal.chmod(0o600)
        before = self.snapshot()
        for args in (('--rollback',), ('--apply', '--stage', self.stage)):
            result = subprocess.run([sys.executable, SCRIPT, '--home', self.home, *args],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('service_lifecycle', result.stderr)
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(journal.read_text(), '{"managed":"elsewhere"}')
        self.assertIn('already provisioned', self.cli())
        self.assertEqual(self.snapshot(), before)
        sentinel = self.root / 'sentinel'
        sentinel.write_text('keep sentinel')
        journal.unlink()
        journal.symlink_to(sentinel)
        before = self.snapshot()
        result = subprocess.run([sys.executable, SCRIPT, '--home', self.home, '--rollback'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('service_lifecycle', result.stderr)
        self.assertTrue(journal.is_symlink())
        self.assertEqual(sentinel.read_text(), 'keep sentinel')
        self.assertEqual(self.snapshot(), before)

    def test_refuses_untrusted_backup_and_additional_hard_link(self):
        self.cli('--apply', '--stage', self.stage)
        record = self.backup / 'backup.json'
        record.chmod(0o644)
        self.cli('--rollback', ok=False)
        record.chmod(0o600)
        link = self.root / 'extra-link'
        os.link(self.target / self.names[-1], link)
        self.cli('--rollback', ok=False)
        self.assertTrue(all((self.target / name).exists() for name in self.names))
        self.assertTrue(link.exists())

    def test_interrupted_apply_and_rollback_resume(self):
        link = os.link

        def fail_second_link(src, dst, **kwargs):
            if dst == self.names[-1]:
                raise OSError('fixture interrupted publication')
            return link(src, dst, **kwargs)

        with patch.object(managed_jobs.os, 'link', side_effect=fail_second_link):
            with self.assertRaisesRegex(OSError, 'interrupted publication'):
                managed_jobs.manage(self.home, self.stage, 'apply')
        first, second = (self.target / name for name in self.names)
        inode = first.stat().st_ino
        self.assertFalse(second.exists())
        self.assertIn(second.name, self.cli())
        self.cli('--apply')
        self.assertEqual(first.stat().st_ino, inode)
        unlink = os.unlink

        def fail_second_unlink(name, **kwargs):
            if name == second.name:
                raise OSError('fixture interrupted rollback')
            return unlink(name, **kwargs)

        with patch.object(managed_jobs.os, 'unlink', side_effect=fail_second_unlink):
            with self.assertRaisesRegex(OSError, 'interrupted rollback'):
                managed_jobs.manage(self.home, None, 'rollback')
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertIn('Rollback interrupted', self.cli())
        self.cli('--apply', ok=False)
        self.cli('--rollback')
        self.assertFalse(second.exists())

    def test_rollback_can_abandon_partially_published_batch(self):
        link = os.link

        def fail_second_link(src, dst, **kwargs):
            if dst == self.names[-1]:
                raise OSError('fixture interrupted publication')
            return link(src, dst, **kwargs)

        with patch.object(managed_jobs.os, 'link', side_effect=fail_second_link):
            with self.assertRaises(OSError):
                managed_jobs.manage(self.home, self.stage, 'apply')
        self.assertTrue((self.target / self.names[0]).exists())
        self.cli('--rollback')
        self.assertEqual(list(self.target.iterdir()), [self.backup])
        self.assertIn('already rolled back', self.cli('--rollback'))

    def snapshot(self):
        return {str(path.relative_to(self.home)): (
            path.lstat().st_ino, path.lstat().st_mode, path.lstat().st_mtime_ns,
            path.read_bytes() if path.is_file() and not path.is_symlink() else None)
            for path in sorted(self.home.rglob('*'))}

    def test_inspect_batch_is_read_only_and_reports_verified_state(self):
        self.assertEqual(managed_jobs.inspect_batch(self.home),
                         {'status': 'absent', 'jobs': [], 'live_jobs': []})
        self.cli('--apply', '--stage', self.stage)
        names = sorted(self.names)
        before = self.snapshot()
        self.assertEqual(managed_jobs.inspect_batch(self.home),
                         {'status': 'applied', 'jobs': names, 'live_jobs': names})
        self.assertEqual(self.snapshot(), before)
        (self.backup / 'rollback').mkdir(mode=0o700)
        before = self.snapshot()
        self.assertEqual(managed_jobs.inspect_batch(self.home),
                         {'status': 'interrupted', 'jobs': names, 'live_jobs': names})
        self.assertEqual(self.snapshot(), before)
        (self.backup / 'rollback').rmdir()
        first = self.target / self.names[0]
        first.write_bytes(b'drift')
        self.assertEqual(managed_jobs.inspect_batch(self.home),
                         {'status': 'drift', 'jobs': names, 'live_jobs': []})
        first.write_bytes(self.payloads[first.name])
        record = self.backup / 'backup.json'
        record.chmod(0o644)
        self.assertEqual(managed_jobs.inspect_batch(self.home),
                         {'status': 'unverified', 'jobs': [], 'live_jobs': []})
        record.chmod(0o600)
        self.cli('--rollback')
        self.assertEqual(managed_jobs.inspect_batch(self.home),
                         {'status': 'rolled-back', 'jobs': names, 'live_jobs': []})

    def test_interrupted_backup_never_publishes_and_requires_review(self):
        write_new = managed_jobs.write_new

        def fail_record(fd, name, data):
            if name == 'backup.json':
                raise OSError('fixture interrupted backup')
            return write_new(fd, name, data)

        with patch.object(managed_jobs, 'write_new', side_effect=fail_record):
            with self.assertRaisesRegex(OSError, 'interrupted backup'):
                managed_jobs.manage(self.home, self.stage, 'apply')
        self.assertEqual(list(self.target.iterdir()), [self.backup])
        for mode in ((), ('--apply',), ('--rollback',)):
            self.assertIn('incomplete backup', self.cli(*mode, ok=False))
        self.assertEqual(list(self.target.iterdir()), [self.backup])

    def make_artifact_stage(self, name, marker, artifacts):
        stage = self.root / name
        stage.mkdir()
        jobs = {}
        for job_name in self.names:
            data = plistlib.dumps({
                'Label': job_name[:-6],
                'ProgramArguments': ['/bin/sh', '__OPENCODE_STACK_GATEWAY__/run.sh', marker],
            })
            (stage / job_name).write_bytes(data)
            jobs[job_name] = managed_jobs.sha256(data).hexdigest()
        artifacts_dir = stage / managed_jobs.ARTIFACTS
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
        record = {'version': 2, 'jobs': jobs, 'artifacts': specs}
        manifest = self.root / (name + '.ownership.json')
        manifest.write_text(json.dumps(record))
        manifest.chmod(0o600)
        return stage

    def _open_batch(self, stack):
        home_fd = managed_jobs.absolute_directory(stack, self.home)
        library = managed_jobs.directory(stack, home_fd, 'Library')
        target = managed_jobs.directory(stack, library, 'LaunchAgents')
        backup = managed_jobs.directory(stack, target, managed_jobs.BACKUP, private=True)
        return home_fd, target, backup

    def upgrade_stage(self, stage, *, finish=True):
        with ExitStack() as stack:
            home_fd, target, backup = self._open_batch(stack)
            batch = managed_jobs.read_batch(stack, backup, target)
            payloads, artifacts = managed_jobs.read_stage_batch(stack, stage)
            result = managed_jobs.upgrade_batch(
                stack, home_fd, target, backup, batch, payloads, artifacts)
            if finish:
                managed_jobs.finish_upgrade(stack, backup)
            return result

    def recover_upgrade(self):
        with ExitStack() as stack:
            home_fd, target, backup = self._open_batch(stack)
            result = managed_jobs.recover_upgrade_batch(stack, home_fd, target, backup)
            managed_jobs.finish_upgrade(stack, backup)
            return result

    def downgrade_stage(self, *, finish=True):
        with ExitStack() as stack:
            home_fd, target, backup = self._open_batch(stack)
            batch = managed_jobs.read_batch(stack, backup, target)
            result = managed_jobs.downgrade_batch(
                stack, home_fd, target, backup, batch)
            if finish:
                managed_jobs.finish_upgrade(stack, backup)
            return result

    def test_upgrade_and_downgrade_batches_restore_artifacts_and_inodes(self):
        config = '.config/rex/gateway/runtime/config.json'
        extra = '.local/state/opencode/cache.json'
        stage_v1 = self.make_artifact_stage(
            'stage-v1-art', 'v1', {config: (b'one\n', 0o600)})
        stage_v2 = self.make_artifact_stage(
            'stage-v2-art', 'v2',
            {config: (b'two\n', 0o700), extra: (b'{"cache":1}\n', 0o600)})
        self.assertIn('Provisioned batch:', managed_jobs.manage(self.home, stage_v1, 'apply'))
        live = self.home / config
        old_artifact_inode = live.stat().st_ino
        old_artifact = live.read_bytes()
        old_jobs = {name: (self.target / name).read_bytes() for name in self.names}
        old_job_inodes = {name: (self.target / name).stat().st_ino for name in self.names}
        self.assertEqual(live.read_bytes(), b'one\n')
        self.assertEqual(live.stat().st_mode & 0o777, 0o600)
        self.assertEqual(live.stat().st_nlink, 2)
        result = self.upgrade_stage(stage_v2, finish=False)
        self.assertEqual(sorted(result['jobs']), sorted(self.names))
        self.assertEqual(managed_jobs.inspect_batch(self.home), {
            'status': 'interrupted', 'jobs': sorted(self.names), 'live_jobs': []})
        self.assertEqual((self.home / extra).read_bytes(), b'{"cache":1}\n')
        self.assertEqual(live.read_bytes(), b'two\n')
        self.assertEqual(live.stat().st_mode & 0o777, 0o700)
        self.assertNotEqual(live.stat().st_ino, old_artifact_inode)
        recovered = self.recover_upgrade()
        self.assertIsNone(recovered['previous'])
        self.assertFalse(recovered['upgrading'])
        for name in self.names:
            self.assertEqual((self.target / name).read_bytes(), old_jobs[name])
            self.assertEqual((self.target / name).stat().st_ino, old_job_inodes[name])
            self.assertEqual((self.target / name).stat().st_nlink, 2)
        self.assertEqual(live.read_bytes(), old_artifact)
        self.assertEqual(live.stat().st_ino, old_artifact_inode)
        self.assertEqual(live.stat().st_mode & 0o777, 0o600)
        self.assertEqual(live.stat().st_nlink, 2)
        self.assertFalse((self.home / extra).exists())
        self.assertEqual(managed_jobs.inspect_batch(self.home), {
            'status': 'applied', 'jobs': sorted(self.names), 'live_jobs': sorted(self.names)})
        self.upgrade_stage(stage_v2)
        self.assertEqual(live.read_bytes(), b'two\n')
        self.assertEqual(managed_jobs.inspect_batch(self.home)['status'], 'applied')
        with self.assertRaisesRegex(ValueError, 'previous managed generation'):
            self.upgrade_stage(stage_v1)
        changed = self.downgrade_stage()
        self.assertIsNone(changed['previous'])
        self.assertEqual(sorted(changed['jobs']), sorted(self.names))
        for name in self.names:
            self.assertEqual((self.target / name).read_bytes(), old_jobs[name])
            self.assertEqual((self.target / name).stat().st_ino, old_job_inodes[name])
        self.assertEqual(live.read_bytes(), old_artifact)
        self.assertEqual(live.stat().st_ino, old_artifact_inode)
        self.assertEqual(live.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.home / extra).exists())

    def test_upgrade_interruptions_before_and_during_generation_swap_recover(self):
        config = '.config/rex/gateway/runtime/config.json'
        stage_v1 = self.make_artifact_stage(
            'stage-v1-art', 'v1', {config: (b'one\n', 0o600)})
        stage_v2 = self.make_artifact_stage(
            'stage-v2-art', 'v2', {config: (b'two\n', 0o700)})
        managed_jobs.manage(self.home, stage_v1, 'apply')
        live = self.home / config
        old_artifact = live.read_bytes()
        old_artifact_inode = live.stat().st_ino
        old_jobs = {name: (self.target / name).read_bytes() for name in self.names}
        old_job_inodes = {name: (self.target / name).stat().st_ino for name in self.names}
        # Stop after staging but before the backup record advances.
        with patch.object(managed_jobs, 'save_backup_record',
                          side_effect=OSError('fixture interrupted record update')):
            with self.assertRaisesRegex(OSError, 'fixture interrupted record update'):
                self.upgrade_stage(stage_v2)
        self.assertTrue((self.backup / managed_jobs.STAGING).is_dir())
        self.assertEqual(managed_jobs.inspect_batch(self.home)['status'], 'interrupted')
        self.recover_upgrade()
        for name in self.names:
            self.assertEqual((self.target / name).read_bytes(), old_jobs[name])
            self.assertEqual((self.target / name).stat().st_ino, old_job_inodes[name])
        self.assertEqual(live.read_bytes(), old_artifact)
        self.assertEqual(live.stat().st_ino, old_artifact_inode)
        self.assertFalse((self.backup / managed_jobs.STAGING).exists())
        # Stop after moving the first old anchor and removing its live link.
        rename = os.rename
        renames = []

        def fail_second_rename(src, dst, **kwargs):
            renames.append((src, dst))
            if len(renames) == 2:
                raise OSError('fixture interrupted generation move')
            return rename(src, dst, **kwargs)

        with patch.object(managed_jobs.os, 'rename', side_effect=fail_second_rename):
            with self.assertRaisesRegex(OSError, 'fixture interrupted generation move'):
                self.upgrade_stage(stage_v2)
        self.assertFalse((self.target / self.names[0]).exists())
        self.assertTrue((self.target / self.names[1]).exists())
        self.assertEqual(managed_jobs.inspect_batch(self.home)['status'], 'interrupted')
        self.recover_upgrade()
        for name in self.names:
            self.assertEqual((self.target / name).read_bytes(), old_jobs[name])
            self.assertEqual((self.target / name).stat().st_ino, old_job_inodes[name])
            self.assertEqual((self.target / name).stat().st_nlink, 2)
        self.assertEqual(live.read_bytes(), old_artifact)
        self.assertEqual(live.stat().st_ino, old_artifact_inode)
        self.assertEqual(live.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.home / '.local/state/opencode/cache.json').exists())
        self.assertEqual(managed_jobs.inspect_batch(self.home), {
            'status': 'applied', 'jobs': sorted(self.names), 'live_jobs': sorted(self.names)})
        self.upgrade_stage(stage_v2)
        self.assertEqual(live.read_bytes(), b'two\n')
        self.assertEqual(live.stat().st_mode & 0o777, 0o700)


if __name__ == '__main__':
    unittest.main()
