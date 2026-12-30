#!/usr/bin/env python3
"""Isolated two-host update-journal run path with Linux and SSH fixtures.

This integration check drives ``gateway/update_journal.py`` across two synthetic
Linux hosts. Each host has a disposable HOME, an in-memory systemd manager
double, and an ``ssh_stage`` transport that executes the real remote helper
locally against a disposable staging root. No real SSH, network, systemd,
launchd, Keychain, OpenCode binary, user state or running service is touched;
no service is activated outside the temporary fixture homes.
"""

import argparse
import contextlib
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
sys.path.insert(0, str(GATEWAY))

import linux_services
import ssh_stage
import update_journal
from test_update_journal import (
    LINUX_UNITS,
    LinuxFakeManager,
    LocalHelperRunner,
    linux_placement,
    split_placement,
)


class SyntheticLinuxHost:
    def __init__(self, root, name):
        self.name = name
        self.root = root / name
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o700)
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.home.chmod(0o700)


class TwoHostUpdateJournalIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.root.chmod(0o700)
        self.host_one = SyntheticLinuxHost(self.root, 'host-one')
        self.host_two = SyntheticLinuxHost(self.root, 'host-two')
        self.hosts = (self.host_one, self.host_two)
        self.baselines = {
            host.name: self.seed_host(host) for host in self.hosts
        }
        self.stage = self.make_shared_stage()

    @staticmethod
    def write_private(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o600)

    @staticmethod
    def identity(path):
        info = path.lstat()
        return stat.S_IMODE(info.st_mode), info.st_ino, path.read_bytes()

    @staticmethod
    def tree(root):
        if not root.exists():
            return None
        entries = {}
        for path in sorted(root.rglob('*')):
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                entries[relative] = ('directory', stat.S_IMODE(info.st_mode))
            else:
                entries[relative] = (
                    'file', stat.S_IMODE(info.st_mode), path.read_bytes())
        return entries

    def seed_host(self, host):
        user_dir = host.home / '.config' / 'systemd' / 'user'
        user_dir.mkdir(parents=True, mode=0o700)
        for directory in (
                host.home / '.config',
                host.home / '.config' / 'systemd',
                user_dir):
            directory.chmod(0o700)
        opencode_dir = host.home / '.config' / 'opencode'
        opencode_dir.mkdir(mode=0o700, exist_ok=True)
        opencode_dir.chmod(0o700)
        files = {
            '.config/systemd/user/unrelated.service':
                b'[Unit]\nDescription=unrelated\n',
            '.config/opencode/opencode.json': b'{"model":"fixture/auto"}\n',
            'notes.txt': b'leave user notes untouched\n',
        }
        baseline = {}
        for relative, data in files.items():
            path = host.home / relative
            self.write_private(path, data)
            baseline[relative] = self.identity(path)
        return baseline

    def assert_preserved(self, host):
        for relative, expected in self.baselines[host.name].items():
            path = host.home / relative
            self.assertTrue(path.is_file(), f'missing fixture: {relative}')
            self.assertEqual(self.identity(path), expected)

    def make_shared_stage(self):
        parent = self.root / 'linux-stages'
        parent.mkdir(mode=0o700)
        parent.chmod(0o700)
        stage = parent / 'linux-release-v1'
        report = linux_services.stage(
            linux_placement(), self.host_one.home, stage,
            credential_check=lambda reference: True,
            gateway=GATEWAY)
        self.assertFalse(report['blocked'], report.get('conflicts'))
        self.assertEqual(report['status'], 'staged')
        return stage

    def make_deployment(self, name):
        integrity = update_journal.stage_integrity(self.stage)
        plan = update_journal.build_plan(name, {
            host.name: {
                'domain': f'linux/{index + 1}',
                'components': {
                    'linux_services': {
                        'previous': 'absent',
                        'desired': 'v1',
                        'integrity': integrity,
                    },
                },
            }
            for index, host in enumerate(self.hosts)
        })
        directory = self.root / name
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
        update_journal.write_plan(directory, plan)
        managers = {host.name: LinuxFakeManager() for host in self.hosts}
        runners = {host.name: LocalHelperRunner() for host in self.hosts}
        remote_roots = {
            host.name: self.root / f'remote-{host.name}' for host in self.hosts
        }
        runtimes = {}
        for host in self.hosts:
            managers[host.name].ssh_destination = 'deploy@forge.internal'
            managers[host.name].effective_port = 22
            managers[host.name].ssh_runner = runners[host.name]
            runtimes[host.name] = {
                'kind': 'linux_services',
                'home': host.home,
                'stage': self.stage,
                'manager': managers[host.name],
                'placement': linux_placement(),
                'credential_check': lambda reference: True,
                'check_local': True,
                'ssh': {
                    'plan': split_placement(),
                    'destination': 'deploy@forge.internal',
                    'remote_root': str(remote_roots[host.name]),
                    'runner': runners[host.name],
                },
            }
        return directory, runtimes, managers, runners, remote_roots

    def assert_local_release(self, host, manager):
        user_dir = host.home / '.config' / 'systemd' / 'user'
        for name in LINUX_UNITS:
            live = user_dir / name
            self.assertEqual(
                live.read_bytes(), (self.stage / name).read_bytes())
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
            self.assertEqual(manager.state(name), 'active')
        self.assert_preserved(host)

    def assert_local_absent(self, host, manager):
        user_dir = host.home / '.config' / 'systemd' / 'user'
        for name in LINUX_UNITS:
            self.assertFalse((user_dir / name).exists())
            self.assertEqual(manager.state(name), 'inactive')
        self.assert_preserved(host)

    def assert_remote_release(self, remote_root, revision):
        releases = remote_root / 'releases'
        revisions = [path for path in releases.iterdir() if path.is_dir()]
        self.assertEqual(len(revisions), 1)
        release = revisions[0]
        self.assertEqual(release.name, revision)
        for name in LINUX_UNITS:
            live = release / self.stage.name / name
            self.assertEqual(
                live.read_bytes(), (self.stage / name).read_bytes())
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
        manifest = release / (self.stage.name + '.ownership.json')
        self.assertEqual(
            manifest.read_bytes(),
            (self.stage.parent / (self.stage.name + '.ownership.json')).read_bytes())
        self.assertEqual(stat.S_IMODE(manifest.stat().st_mode), 0o600)
        self.assertTrue((release / ssh_stage.MANIFEST_NAME).is_file())
        self.assertFalse((remote_root / 'current').exists())
        return release

    def assert_home_restored(self, host, before):
        after = self.tree(host.home)
        backup = '.config/systemd/user/' + linux_services.MANAGED_DIRECTORY
        for relative in (
                backup, backup + '/manifest.json', backup + '/state.json'):
            self.assertNotIn(relative, before)
            self.assertIn(relative, after)
            del after[relative]
        self.assertEqual(after, before)

    def take_snapshot(self, hosts, remote_roots, managers, runners):
        return (
            {host.name: self.tree(host.home) for host in hosts},
            {name: self.tree(remote_roots[name]) for name in remote_roots},
            {name: list(managers[name].mutations()) for name in managers},
        ), {
            name: [call[0] for call in runners[name].calls] for name in runners
        }

    def test_two_host_preview_apply_repeat_noop_and_rollback(self):
        directory, runtimes, managers, runners, remote_roots = (
            self.make_deployment('deployment-success'))
        journal_path = directory / update_journal.JOURNAL_NAME
        before = {host.name: self.tree(host.home) for host in self.hosts}

        preview = update_journal.preview(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(set(preview['hosts']), {'host-one', 'host-two'})
        for host in self.hosts:
            self.assertEqual(preview['hosts'][host.name]['status'], 'ready')
            self.assertFalse(preview['hosts'][host.name]['blocked'])
        revisions = {}
        for host in self.hosts:
            report = preview['ssh_staging'][host.name]
            self.assertEqual(report['status'], 'ready')
            self.assertEqual(report['planned_changes']['action'], 'stage')
            self.assertEqual(report['payload']['count'], 4)
            revisions[host.name] = report['payload']['revision']
            self.assertEqual(runners[host.name].operations(), ['inspect'])
            self.assertEqual(managers[host.name].mutations(), [])
            self.assertEqual(self.tree(host.home), before[host.name])
            self.assertFalse(remote_roots[host.name].exists())
        self.assertFalse(journal_path.exists())

        for runner in runners.values():
            runner.calls.clear()
        applied = update_journal.apply(directory, runtimes)
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual(applied['hosts'], {
            'host-one': 'upgraded', 'host-two': 'upgraded',
        })
        for host in self.hosts:
            operations = runners[host.name].operations()
            self.assertEqual(operations.count('inspect'), 3)
            self.assertEqual(operations.count('put'), 4)
            self.assertIn('prepare', operations)
            self.assertIn('commit', operations)
            self.assertEqual(operations[-1], 'inspect')
            self.assert_remote_release(remote_roots[host.name], revisions[host.name])
            self.assert_local_release(host, managers[host.name])
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'completed')
        self.assertIsNone(summary['failure'])
        self.assertEqual(
            {name: entry['status'] for name, entry in summary['hosts'].items()},
            {'host-one': 'switched', 'host-two': 'switched'})

        journal_bytes = journal_path.read_bytes()
        (trees, remote_trees, mutations), _ = self.take_snapshot(
            self.hosts, remote_roots, managers, runners)
        for runner in runners.values():
            runner.calls.clear()
        repeated = update_journal.apply(directory, runtimes)
        self.assertEqual(repeated['status'], 'noop')
        self.assertIn('no changes', repeated['message'])
        for host in self.hosts:
            self.assertEqual(runners[host.name].operations(), ['inspect'])
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        self.assertEqual(
            {host.name: self.tree(host.home) for host in self.hosts}, trees)
        self.assertEqual(
            {name: self.tree(path) for name, path in remote_roots.items()},
            remote_trees)
        self.assertEqual(
            {name: list(managers[name].mutations()) for name in managers},
            mutations)

        mutations = {
            name: list(manager.mutations()) for name, manager in managers.items()
        }
        rollback_preview = update_journal.rollback(directory, runtimes)
        self.assertEqual(rollback_preview['status'], 'preview')
        self.assertEqual(rollback_preview['hosts'], {
            'host-one': 'uninstall', 'host-two': 'uninstall',
        })
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        for host in self.hosts:
            self.assertEqual(managers[host.name].mutations(), mutations[host.name])
            self.assertEqual(self.tree(host.home), trees[host.name])

        rolled = update_journal.rollback(directory, runtimes, apply=True)
        self.assertEqual(rolled['status'], 'rolled-back')
        self.assertIsNone(rolled['failure'])
        for host in self.hosts:
            self.assert_local_absent(host, managers[host.name])
            self.assert_home_restored(host, before[host.name])
        self.assertEqual(
            {name: self.tree(path) for name, path in remote_roots.items()},
            remote_trees)
        for remote_root in remote_roots.values():
            self.assertFalse((remote_root / 'current').exists())
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'rolled-back')
        self.assertIsNone(summary['failure'])

    def test_cli_preview_apply_status_and_drift_with_local_runtimes(self):
        directory, runtimes, managers, runners, remote_roots = (
            self.make_deployment('deployment-cli'))
        (directory / update_journal.JOURNAL_NAME).unlink(missing_ok=True)
        config_file = self.root / 'cli-runtimes.json'
        config_file.write_text(json.dumps({
            host.name: {
                'kind': 'linux_services',
                'home': str(host.home),
                'stage': str(self.stage),
                'placement': linux_placement(),
                'check_local': True,
            }
            for host in self.hosts
        }), encoding='utf-8')
        # No ssh transport is offered to the local-only CLI runtime loader.
        runners['host-one'].calls.clear()
        stdout = io.StringIO()

        def invoke(*arguments):
            stdout.seek(0)
            stdout.truncate(0)
            with mock.patch.object(
                    linux_services, '_default_credential_check',
                    side_effect=lambda reference: True), \
                    mock.patch.object(
                        update_journal, '_systemd_manager',
                        side_effect=lambda name: managers[name]), \
                    contextlib.redirect_stdout(stdout):
                code = update_journal.main(arguments)
            return code, json.loads(stdout.getvalue())

        before = {host.name: self.tree(host.home) for host in self.hosts}
        code, result = invoke(
            'preview', '--deployment', str(directory), '--runtimes', str(config_file))
        self.assertEqual((code, result['status']), (0, 'preview'))
        self.assertEqual(self.tree(self.host_one.home), before['host-one'])
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())
        self.assertEqual(runners['host-one'].calls, [])

        code, result = invoke(
            'apply', '--deployment', str(directory), '--runtimes', str(config_file))
        self.assertEqual((code, result['status']), (0, 'applied'))
        code, result = invoke('status', '--deployment', str(directory))
        self.assertEqual((code, result['journal']['phase']), (0, 'completed'))

        live = self.host_one.home / '.config/systemd/user' / LINUX_UNITS[0]
        original = live.read_bytes()
        live.write_bytes(original + b'# drift\n')
        live.chmod(0o600)
        stderr = io.StringIO()
        with mock.patch.object(
                linux_services, '_default_credential_check',
                side_effect=lambda reference: True), \
                mock.patch.object(
                    update_journal, '_systemd_manager',
                    side_effect=lambda name: managers[name]), \
                contextlib.redirect_stderr(stderr), \
                contextlib.redirect_stdout(io.StringIO()):
            code = update_journal.main(
                ('apply', '--deployment', str(directory), '--runtimes', str(config_file)))
        self.assertEqual(code, 1)
        self.assertIn('drift', json.loads(stderr.getvalue())['message'])
        live.write_bytes(original)
        live.chmod(0o600)

    def test_two_host_interruption_between_activations_resumes(self):
        directory, runtimes, managers, runners, remote_roots = (
            self.make_deployment('deployment-interrupted'))
        journal_path = directory / update_journal.JOURNAL_NAME
        managers['host-two'].fail_start.add(LINUX_UNITS[1])

        with self.assertRaises(update_journal.UpdateJournalError) as caught:
            update_journal.apply(directory, runtimes)
        failure = caught.exception.failure
        self.assertEqual(failure['host'], 'host-two')
        self.assertEqual(failure['component'], 'linux_services')
        self.assertEqual(failure['operation'], 'activate')
        self.assertIn('failed to start', failure['message'])
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'failed')
        self.assertEqual(summary['failure'], failure)
        self.assertEqual(summary['hosts']['host-one']['status'], 'switched')
        self.assertEqual(summary['hosts']['host-two']['status'], 'failed')
        self.assert_local_release(self.host_one, managers['host-one'])
        user_dir = self.host_two.home / '.config' / 'systemd' / 'user'
        for name in LINUX_UNITS:
            self.assertTrue((user_dir / name).is_file())
            self.assertEqual(managers['host-two'].state(name), 'inactive')
        self.assert_preserved(self.host_two)
        for host in self.hosts:
            releases = remote_roots[host.name] / 'releases'
            revisions = [path for path in releases.iterdir() if path.is_dir()]
            self.assertEqual(len(revisions), 1)
            self.assert_remote_release(remote_roots[host.name], revisions[0].name)

        journal_bytes = journal_path.read_bytes()
        (trees, remote_trees, mutations), _ = self.take_snapshot(
            self.hosts, remote_roots, managers, runners)
        preview = update_journal.resume(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['hosts'], {
            'host-one': 'complete', 'host-two': 'upgrade',
        })
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        self.assertEqual(
            {host.name: self.tree(host.home) for host in self.hosts}, trees)
        self.assertEqual(
            {name: self.tree(path) for name, path in remote_roots.items()},
            remote_trees)
        self.assertEqual(
            {name: list(managers[name].mutations()) for name in managers},
            mutations)

        managers['host-two'].fail_start.clear()
        for runner in runners.values():
            runner.calls.clear()
        resumed = update_journal.resume(directory, runtimes, apply=True)
        self.assertEqual(resumed['status'], 'resumed')
        self.assertEqual(resumed['hosts'], {
            'host-one': 'complete', 'host-two': 'upgrade',
        })
        for host in self.hosts:
            operations = runners[host.name].operations()
            self.assertNotIn('put', operations)
            self.assertNotIn('commit', operations)
            self.assertTrue(operations)
            self.assertEqual(set(operations), {'inspect'})
            self.assert_local_release(host, managers[host.name])
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'completed')
        self.assertIsNone(summary['failure'])

    def test_two_host_interruption_failure_result_survives_rollback(self):
        directory, runtimes, managers, runners, remote_roots = (
            self.make_deployment('deployment-rollback'))
        before = {host.name: self.tree(host.home) for host in self.hosts}
        managers['host-two'].fail_start.add(LINUX_UNITS[1])

        with self.assertRaises(update_journal.UpdateJournalError) as caught:
            update_journal.apply(directory, runtimes)
        failure = caught.exception.failure
        self.assertEqual(failure['host'], 'host-two')
        self.assertEqual(failure['component'], 'linux_services')
        self.assertEqual(failure['operation'], 'activate')
        self.assert_local_release(self.host_one, managers['host-one'])
        user_dir = self.host_two.home / '.config' / 'systemd' / 'user'
        for name in LINUX_UNITS:
            self.assertTrue((user_dir / name).is_file())
            self.assertEqual(managers['host-two'].state(name), 'inactive')

        mutations = {
            name: list(manager.mutations()) for name, manager in managers.items()
        }
        journal_path = directory / update_journal.JOURNAL_NAME
        journal_bytes = journal_path.read_bytes()
        preview = update_journal.rollback(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['hosts'], {
            'host-one': 'uninstall', 'host-two': 'uninstall',
        })
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        for host in self.hosts:
            self.assertEqual(managers[host.name].mutations(), mutations[host.name])

        managers['host-two'].fail_start.clear()
        rolled = update_journal.rollback(directory, runtimes, apply=True)
        self.assertEqual(rolled['status'], 'rolled-back')
        self.assertEqual(rolled['hosts'], {
            'host-one': 'uninstall', 'host-two': 'uninstall',
        })
        self.assertEqual(rolled['failure'], failure)
        for host in self.hosts:
            self.assert_local_absent(host, managers[host.name])
            self.assert_home_restored(host, before[host.name])
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'rolled-back')
        self.assertEqual(summary['failure'], failure)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--binary',
        help='Accepted for CLI regression compatibility; unused by this fixture.')
    parser.parse_known_args()
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(
        TwoHostUpdateJournalIntegrationTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)


if __name__ == '__main__':
    main()
