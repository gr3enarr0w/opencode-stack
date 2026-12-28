import base64
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest

from install_inventory import SERVICE_JOURNAL
import managed_jobs
import service_lifecycle
import stage_launchagents

SCRIPT = Path(__file__).with_name('preview_install.py')


class FakeLaunchctl:
    def __init__(self):
        self.domain = f'gui/{os.getuid()}'
        self.loaded_paths = set()

    def loaded(self, path):
        return str(path) in self.loaded_paths

    def change(self, path, active):
        if active:
            self.loaded_paths.add(str(path))
        else:
            self.loaded_paths.discard(str(path))


class PreviewTest(unittest.TestCase):
    def managed_fixture(self, root):
        gateway = root / 'gateway'
        gateway.mkdir()
        names = ['local.opencodestack.broker.plist', 'local.opencodestack.catalog.plist']
        for name in names:
            (gateway / name).write_bytes(plistlib.dumps({
                'Label': name[:-6],
                'ProgramArguments': ['/bin/sh', '__OPENCODE_STACK_GATEWAY__/run.sh'],
            }))
        stage = root / 'stage'
        stage_launchagents.stage(gateway, stage, record_ownership=True)
        home = root / 'home'
        home.mkdir(mode=0o700)
        return names, stage, home

    def test_verified_managed_launchagents_are_separate_from_retained_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            names, stage, home = self.managed_fixture(root)
            agents = home / 'Library/LaunchAgents'
            agents.mkdir(parents=True, mode=0o700)
            # Use an inventory-managed name to show that matching the inventory
            # does not establish ownership of an unowned sibling job.
            unowned = agents / 'local.opencodestack.model-discovery.plist'
            unowned.write_bytes(b'unowned job')
            private = home / '.config/rex/gateway-private/gateway.env'
            private.parent.mkdir(parents=True)
            private.write_bytes(b'fixture-secret')
            def run():
                return subprocess.run([sys.executable, str(SCRIPT), '--home', str(home)],
                                      capture_output=True, text=True)
            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report['managed_launchagents'],
                             {'status': 'absent', 'jobs': [], 'live_jobs': []})
            self.assertEqual(report['managed_candidates'], [])
            retained = {entry['path'] for entry in report['retained_unverified']}
            self.assertIn('Library/LaunchAgents/local.opencodestack.model-discovery.plist', retained)
            self.assertIn('.config/rex/gateway-private', retained)
            self.assertNotIn('.config/rex/gateway-private/gateway.env', retained)
            self.assertNotIn('fixture-secret', result.stdout)

            managed_jobs.manage(home, stage, 'apply')
            before = {str(path.relative_to(home)): (path.lstat().st_ino, path.read_bytes())
                      for path in home.rglob('*') if path.is_file()}
            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report['managed_launchagents'],
                             {'status': 'applied', 'jobs': sorted(names), 'live_jobs': sorted(names)})
            managed = {'Library/LaunchAgents/' + name for name in names}
            self.assertEqual(set(report['managed_candidates']), managed)
            retained = {entry['path'] for entry in report['retained_unverified']}
            self.assertTrue(managed.isdisjoint(retained))
            self.assertIn('Library/LaunchAgents/local.opencodestack.model-discovery.plist', retained)
            self.assertIn('.config/rex/gateway-private', retained)
            self.assertNotIn('.config/rex/gateway-private/gateway.env', retained)
            self.assertNotIn('fixture-secret', result.stdout)
            self.assertEqual(unowned.read_bytes(), b'unowned job')
            self.assertEqual(private.read_bytes(), b'fixture-secret')
            after = {str(path.relative_to(home)): (path.lstat().st_ino, path.read_bytes())
                     for path in home.rglob('*') if path.is_file()}
            self.assertEqual(after, before)

    def test_drifted_linked_or_unverified_managed_batch_blocks_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            names, stage, home = self.managed_fixture(root)
            managed_jobs.manage(home, stage, 'apply')
            live = home / 'Library/LaunchAgents' / names[0]
            original = live.read_bytes()
            live.write_bytes(b'drift')
            def preview():
                result = subprocess.run([sys.executable, str(SCRIPT), '--home', str(home)],
                                        capture_output=True, text=True)
                return result.returncode, json.loads(result.stdout)
            code, report = preview()
            self.assertEqual(code, 1)
            self.assertTrue(report['blocked'])
            self.assertEqual(report['managed_launchagents']['status'], 'drift')
            self.assertNotIn('Library/LaunchAgents/' + names[0], report['managed_candidates'])
            self.assertEqual(live.read_bytes(), b'drift')
            live.write_bytes(original)

            sentinel = root / 'sentinel'
            sentinel.write_bytes(b'keep sentinel')
            live.unlink()
            live.symlink_to(sentinel)
            code, report = preview()
            self.assertEqual(code, 1)
            self.assertTrue(report['blocked'])
            self.assertTrue(live.is_symlink())
            self.assertEqual(sentinel.read_bytes(), b'keep sentinel')
            live.unlink()
            live.write_bytes(original)

            record = home / 'Library/LaunchAgents' / managed_jobs.BACKUP / 'backup.json'
            record.chmod(0o644)
            code, report = preview()
            self.assertEqual(code, 1)
            self.assertTrue(report['blocked'])
            self.assertEqual(report['managed_launchagents']['status'], 'unverified')
            self.assertEqual(report['managed_candidates'], [])
            self.assertEqual(record.stat().st_mode & 0o777, 0o644)
            self.assertEqual(live.read_bytes(), original)

    def test_rolled_back_batch_does_not_become_a_managed_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            names, stage, home = self.managed_fixture(root)
            managed_jobs.manage(home, stage, 'apply')
            managed_jobs.manage(home, None, 'rollback')
            result = subprocess.run([sys.executable, str(SCRIPT), '--home', str(home)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertFalse(report['blocked'])
            self.assertEqual(report['managed_launchagents'],
                             {'status': 'rolled-back', 'jobs': sorted(names), 'live_jobs': []})
            self.assertEqual(report['managed_candidates'], [])
            for name in names:
                self.assertFalse((home / 'Library/LaunchAgents' / name).exists())

    def test_lifecycle_journal_is_reported_and_drift_blocks_without_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            names, stage, home = self.managed_fixture(root)
            managed_jobs.manage(home, stage, 'apply')
            service_lifecycle.manage(home, FakeLaunchctl(), apply=True)
            journal = home / SERVICE_JOURNAL

            def run():
                return subprocess.run([sys.executable, str(SCRIPT), '--home', str(home)],
                                      capture_output=True, text=True)

            def snapshot():
                return {str(path.relative_to(home)): (
                    path.lstat().st_ino, path.lstat().st_mode,
                    path.read_bytes() if path.is_file() and not path.is_symlink() else None)
                    for path in sorted(home.rglob('*'))}

            before = snapshot()
            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertFalse(report['blocked'])
            self.assertEqual(report['managed_lifecycle'],
                             {'status': 'valid', 'active': True, 'pending': []})
            self.assertEqual(report['managed_launchagents'],
                             {'status': 'applied', 'jobs': sorted(names), 'live_jobs': sorted(names)})
            retained = {entry['path'] for entry in report['retained_unverified']}
            self.assertNotIn(SERVICE_JOURNAL, retained)
            self.assertNotIn('Library/LaunchAgents/' + managed_jobs.BACKUP, retained)
            self.assertEqual(snapshot(), before)

            valid = json.loads(journal.read_text())
            pending = json.loads(journal.read_text())
            pending['pending'] = sorted(names)[:1]
            journal.write_text(json.dumps(pending))
            before = snapshot()
            result = run()
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            self.assertTrue(report['blocked'])
            self.assertEqual(report['managed_lifecycle'],
                             {'status': 'interrupted', 'active': True, 'pending': sorted(names)[:1]})
            self.assertEqual(snapshot(), before)

            drift = json.loads(journal.read_text())
            drift['binding'][1] = 'gui/other'
            journal.write_text(json.dumps(drift))
            before = snapshot()
            result = run()
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            self.assertEqual(report['managed_lifecycle'],
                             {'status': 'drift', 'active': False, 'pending': []})
            self.assertTrue(report['blocked'])
            self.assertEqual(snapshot(), before)

            journal.write_text('not json')
            before = snapshot()
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)['managed_lifecycle']['status'], 'drift')
            self.assertEqual(snapshot(), before)

            journal.write_text(json.dumps(valid))
            journal.chmod(0o644)
            before = snapshot()
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)['managed_lifecycle']['status'], 'unverified')
            self.assertEqual(snapshot(), before)
            self.assertEqual(journal.stat().st_mode & 0o777, 0o644)

            sentinel = root / 'sentinel'
            sentinel.write_bytes(b'private sentinel')
            journal.unlink()
            journal.symlink_to(sentinel)
            before = snapshot()
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertTrue(json.loads(result.stdout)['blocked'])
            self.assertEqual(json.loads(result.stdout)['managed_lifecycle']['status'], 'unverified')
            self.assertNotIn('private sentinel', result.stdout)
            self.assertEqual(sentinel.read_bytes(), b'private sentinel')
            self.assertTrue(journal.is_symlink())
            self.assertEqual(snapshot(), before)

    def test_orphaned_lifecycle_journal_is_unverified_and_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            agents = home / 'Library/LaunchAgents'
            agents.mkdir(parents=True)
            journal = home / SERVICE_JOURNAL
            journal.write_text('{"binding":[],"active":false,"pending":[]}')
            journal.chmod(0o600)
            before = journal.read_bytes()
            result = subprocess.run([sys.executable, str(SCRIPT), '--home', tmp],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            self.assertTrue(report['blocked'])
            self.assertEqual(report['managed_lifecycle'],
                             {'status': 'unverified', 'active': False, 'pending': []})
            self.assertEqual(report['managed_launchagents'],
                             {'status': 'absent', 'jobs': [], 'live_jobs': []})
            self.assertEqual(journal.read_bytes(), before)
            self.assertFalse((agents / managed_jobs.BACKUP).exists())

    def test_uninstalled_batch_reports_inactive_journal_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            names, stage, home = self.managed_fixture(root)
            managed_jobs.manage(home, stage, 'apply')
            launchctl = FakeLaunchctl()
            service_lifecycle.manage(home, launchctl, apply=True)
            service_lifecycle.manage(home, launchctl, 'uninstall', True)
            result = subprocess.run([sys.executable, str(SCRIPT), '--home', str(home)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertFalse(report['blocked'])
            self.assertEqual(report['managed_lifecycle'],
                             {'status': 'valid', 'active': False, 'pending': []})
            self.assertEqual(report['managed_launchagents'],
                             {'status': 'rolled-back', 'jobs': sorted(names), 'live_jobs': []})
            self.assertEqual(report['managed_candidates'], [])

    def test_managed_and_drift_are_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config = home / '.config/opencode'
            config.mkdir(parents=True)
            target = config / 'opencode.json'
            target.write_bytes(b'{"phase":"after"}')
            backup = config / '.opencode-stack-migration.json'
            backup.write_text(json.dumps({'existed': True, 'profile': 'a' * 64,
                'before': base64.b64encode(b'{"phase":"before"}').decode(), 'after': base64.b64encode(b'{"phase":"after"}').decode()}))
            lock = config / '.opencode-stack-migration.lock'
            lock.write_bytes(b'')
            def run():
                return subprocess.run([sys.executable, SCRIPT, '--home', tmp], capture_output=True, text=True)
            result = run()
            self.assertEqual(result.returncode, 0)
            report = json.loads(result.stdout)
            self.assertEqual(report['managed_candidates'], ['.config/opencode/opencode.json'])
            retained = {entry['path'] for entry in report['retained_unverified']}
            self.assertNotIn('.config/opencode/.opencode-stack-migration.json', retained)
            self.assertNotIn('.config/opencode/.opencode-stack-migration.lock', retained)
            self.assertEqual(target.read_bytes(), b'{"phase":"after"}')
            target.write_bytes(b'changed')
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertTrue(json.loads(result.stdout)['blocked'])
            self.assertEqual(target.read_bytes(), b'changed')
