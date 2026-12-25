import base64
import json
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest

import managed_jobs
import stage_launchagents

SCRIPT = Path(__file__).with_name('preview_install.py')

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
            def run():
                return subprocess.run([sys.executable, SCRIPT, '--home', tmp], capture_output=True, text=True)
            result = run()
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)['managed_candidates'], ['.config/opencode/opencode.json'])
            self.assertEqual(target.read_bytes(), b'{"phase":"after"}')
            target.write_bytes(b'changed')
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertTrue(json.loads(result.stdout)['blocked'])
            self.assertEqual(target.read_bytes(), b'changed')
