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
import socket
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
import provision_mac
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


class SimulatedRemoteLifecycle:
    """Explicit host-bound lifecycle operating on a disposable remote home."""

    def __init__(self, runtime):
        self.runtime = {**runtime, 'ssh': None}
        ssh = runtime['ssh']
        self.ssh_destination = ssh['destination']
        self.effective_port = ssh.get('port') or 22
        self.ssh_runner = ssh['runner']
        self.expected_hostname = ssh['expected_hostname']
        self.remote_root = Path(ssh['remote_root'])
        self.calls = []
        self.before_activate = None

    def __call__(self, operation, *, snapshot=None, file_paths=(), upgrade=False,
                 release_revision=None, allow_plan_change=False):
        self.calls.append((operation, self.expected_hostname, release_revision))
        runtime = self.runtime
        if operation == 'observe':
            return update_journal._observe_linux_host(runtime, snapshot, file_paths)
        common = dict(manager=runtime['manager'], credential_check=runtime['credential_check'],
                      check_local=runtime['check_local'])
        if operation in ('preview', 'activate'):
            stage = runtime['stage']
            if operation == 'activate':
                if self.before_activate is not None:
                    self.before_activate()
                releases = list((self.remote_root / 'releases').iterdir())
                if len(releases) != 1:
                    raise ValueError('expected exactly one verified remote release')
                stage = releases[0] / stage.name
            return linux_services.activate(
                runtime['placement'], runtime['home'], stage, **common,
                apply=operation == 'activate', upgrade=upgrade,
                release_revision=release_revision)
        if operation == 'recover':
            return linux_services.recover(runtime['placement'], runtime['home'], **common,
                                          apply=True, allow_upgrade=allow_plan_change)
        if operation == 'restore':
            return linux_services.uninstall(runtime['placement'], runtime['home'], **common,
                                            apply=True)
        raise ValueError('unsupported simulated lifecycle operation')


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
        integrity = update_journal.stage_integrity(self.stage, 'v1')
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
                    'expected_hostname': socket.gethostname(),
                    'runner': runners[host.name],
                },
            }
            runtimes[host.name]['remote_lifecycle'] = SimulatedRemoteLifecycle(
                runtimes[host.name])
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

    def assert_transport_identity(self, runner, remote_root):
        for operation, arguments, _ in runner.calls:
            self.assertEqual(arguments['root'], str(remote_root), operation)
            if operation in ('observe_release', 'observe_services'):
                self.assertEqual(arguments['expected_hostname'], socket.gethostname())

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
            self.assertEqual(operations.count('prepare'), 1)
            self.assertEqual(operations.count('commit'), 1)
            prepare, commit = operations.index('prepare'), operations.index('commit')
            self.assertLess(operations.index('inspect'), prepare)
            self.assertTrue(all(prepare < i < commit for i, op in enumerate(operations) if op == 'put'))
            self.assertIn('observe_release', operations[commit + 1:])
            lifecycle = [call[0] for call in runtimes[host.name]['remote_lifecycle'].calls]
            activation = lifecycle.index('activate')
            self.assertIn('observe', lifecycle[activation + 1:])
            self.assert_transport_identity(runners[host.name], remote_roots[host.name])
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
            operations = runners[host.name].operations()
            self.assertEqual(set(operations), {'inspect', 'observe_release'})
            self.assertLess(operations.index('inspect'), operations.index('observe_release'))
            self.assertEqual(runtimes[host.name]['remote_lifecycle'].calls[-1][0], 'observe')
            self.assert_transport_identity(runners[host.name], remote_roots[host.name])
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
        class FreshRemoteLifecycle(SimulatedRemoteLifecycle):
            def __call__(self, operation, **kwargs):
                if not self.calls and (operation != 'observe'
                                       or kwargs.get('snapshot', {}).get('release_revision') != 'v1'):
                    raise AssertionError('fresh lifecycle was not bound before remote observation')
                return super().__call__(operation, **kwargs)

        for runtime in runtimes.values():
            runtime['remote_lifecycle'] = FreshRemoteLifecycle(runtime)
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
            self.assertEqual(set(operations), {'inspect', 'observe_release'})
            self.assertLess(operations.index('inspect'), operations.index('observe_release'))
            self.assertEqual(runtimes[host.name]['remote_lifecycle'].calls[-1][0], 'observe')
            self.assert_transport_identity(runners[host.name], remote_roots[host.name])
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

    def test_shipped_installer_interrupted_activation_resume_and_noop(self):
        """Drive the shipped provision_mac.py update route on one pinned revision."""
        revision = 'c' * 40
        integrity = update_journal.stage_integrity(self.stage, revision)
        directory = self.root / 'deployment-installer'
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
        pinned = update_journal.build_plan('deployment-installer', {
            host.name: {
                'domain': f'linux/{index + 1}',
                'components': {
                    'linux_services': {
                        'previous': 'absent',
                        'desired': revision,
                        'integrity': integrity,
                    },
                },
            }
            for index, host in enumerate(self.hosts)
        })
        update_journal.write_plan(directory, pinned)
        managers = {host.name: LinuxFakeManager() for host in self.hosts}
        runners = {host.name: LocalHelperRunner() for host in self.hosts}
        remote_roots = {
            host.name: self.root / f'installer-remote-{host.name}'
            for host in self.hosts
        }
        config_file = self.root / 'installer-runtimes.json'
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
        factories = {
            host.name: update_journal.bind_manager_factory(
                pinned, host.name, lambda name, host=host: managers[host.name])
            for host in self.hosts
        }

        before = {host.name: self.tree(host.home) for host in self.hosts}

        def installer(action, *, apply=False):
            with mock.patch.object(
                    provision_mac, '_git_revision', return_value=revision), \
                    mock.patch.object(
                        linux_services, '_default_credential_check',
                        side_effect=lambda reference: True):
                return provision_mac.update_journal_command(
                    GATEWAY, directory, config_file, action,
                    apply=apply, revision=revision if action == 'update' else None,
                    manager_factories=factories)

        preview = installer('update')
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(
            {host.name: self.tree(host.home) for host in self.hosts}, before)
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())
        for host in self.hosts:
            self.assertEqual(managers[host.name].mutations(), [])
            self.assertFalse(remote_roots[host.name].exists())

        managers['host-two'].fail_start.add(LINUX_UNITS[1])
        with self.assertRaises(provision_mac.ProvisionError) as caught:
            installer('update', apply=True)
        self.assertIn('activate failed on host-two', str(caught.exception))
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'failed')
        self.assertEqual(summary['hosts']['host-one']['status'], 'switched')
        self.assertEqual(summary['hosts']['host-two']['status'], 'failed')
        self.assert_local_release(self.host_one, managers['host-one'])
        self.assertEqual(
            managers['host-two'].state(LINUX_UNITS[0]), 'inactive')

        journal_bytes = (directory / update_journal.JOURNAL_NAME).read_bytes()
        resumed_preview = installer('resume')
        self.assertEqual(resumed_preview['status'], 'preview')
        self.assertEqual(
            (directory / update_journal.JOURNAL_NAME).read_bytes(), journal_bytes)

        managers['host-two'].fail_start.clear()
        resumed = installer('resume', apply=True)
        self.assertEqual(resumed['status'], 'resumed')
        for host in self.hosts:
            self.assert_local_release(host, managers[host.name])
            self.assertEqual(runners[host.name].calls, [])
            self.assertFalse(remote_roots[host.name].exists())
            self.assert_preserved(host)
        self.assertEqual(update_journal.status(directory)['phase'], 'completed')
        snapshot, _ = self.take_snapshot(self.hosts, remote_roots, managers, runners)
        journal_bytes = (directory / update_journal.JOURNAL_NAME).read_bytes()
        repeated = installer('update', apply=True)
        self.assertEqual(repeated['status'], 'noop')
        self.assertEqual(self.take_snapshot(self.hosts, remote_roots, managers, runners)[0], snapshot)
        self.assertEqual((directory / update_journal.JOURNAL_NAME).read_bytes(), journal_bytes)

    def test_installer_simulated_remote_lifecycles_interrupt_resume_and_noop(self):
        """Installer binds each simulated SSH host to its own lifecycle and stage."""
        revision = 'e' * 40
        directory, runtimes, managers, runners, roots = self.make_deployment(
            'remote-installer')
        # The installer requires a full immutable checkout revision.
        plan = update_journal.build_plan('remote-installer-pinned', {
            host.name: {'domain': f'linux/{index + 1}', 'components': {
                'linux_services': {'previous': 'absent', 'desired': revision,
                    'integrity': update_journal.stage_integrity(self.stage, revision)}}}
            for index, host in enumerate(self.hosts)})
        directory = self.root / 'remote-installer-pinned'
        directory.mkdir(mode=0o700)
        update_journal.write_plan(directory, plan)
        config = self.root / 'remote-installer.json'
        specs = {}
        for host in self.hosts:
            runtime = runtimes[host.name]
            ssh = {key: value for key, value in runtime['ssh'].items() if key != 'runner'}
            specs[host.name] = {'kind': 'linux_services', 'home': str(host.home),
                                'stage': str(self.stage), 'placement': linux_placement(),
                                'check_local': True, 'ssh': ssh}
        config.write_text(json.dumps(specs), encoding='utf-8')
        factories = {host.name: (lambda name, host=host: {
            'runner': runners[host.name],
            'remote_lifecycle': runtimes[host.name]['remote_lifecycle']})
            for host in self.hosts}
        local_home = self.root / 'local-home'
        local_home.mkdir(mode=0o700)
        self.write_private(local_home / 'sentinel', b'untouched')
        local_before = self.tree(local_home)

        def installer(action, apply=False):
            with mock.patch.object(provision_mac, '_git_revision', return_value=revision), \
                    mock.patch.object(update_journal, '_systemd_manager',
                                      side_effect=AssertionError('local manager used')):
                return provision_mac.update_journal_command(
                    GATEWAY, directory, config, action, apply=apply,
                    revision=revision if action == 'update' else None,
                    manager_factories=factories)

        self.assertEqual(installer('update')['status'], 'preview')
        self.assertTrue(all(not root.exists() for root in roots.values()))
        second = runtimes['host-two']['remote_lifecycle']
        second.expected_hostname = 'wrong.example'
        with self.assertRaises(provision_mac.ProvisionError):
            installer('update', apply=True)
        self.assertTrue(all(not root.exists() for root in roots.values()))
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())
        self.assertTrue(all(not manager.mutations() for manager in managers.values()))
        second.expected_hostname = socket.gethostname()
        def assert_all_staged():
            for root in roots.values():
                releases = list((root / 'releases').iterdir())
                self.assertEqual(len(releases), 1)
                self.assertTrue((releases[0] / self.stage.name).is_dir())
        for runtime in runtimes.values():
            runtime['remote_lifecycle'].before_activate = assert_all_staged
        managers['host-two'].fail_start.add(LINUX_UNITS[1])
        with self.assertRaises(provision_mac.ProvisionError) as caught:
            installer('update', apply=True)
        self.assertIn('activate failed on host-two', str(caught.exception))
        self.assertEqual(update_journal.status(directory)['hosts']['host-one']['status'], 'switched')
        for host in self.hosts:
            self.assertTrue((roots[host.name] / 'releases').is_dir())
            self.assert_transport_identity(runners[host.name], roots[host.name])
        self.assert_local_release(self.host_one, managers['host-one'])
        self.assertIn(('activate', socket.gethostname(), revision),
                      runtimes['host-one']['remote_lifecycle'].calls)
        for runtime in runtimes.values():
            runtime['remote_lifecycle'].calls.clear()
        self.assertEqual(installer('resume')['status'], 'preview')
        for runtime in runtimes.values():
            self.assertIn('observe', [call[0] for call in runtime['remote_lifecycle'].calls])
        managers['host-two'].fail_start.clear()
        self.assertEqual(installer('resume', apply=True)['status'], 'resumed')
        for host in self.hosts:
            self.assert_local_release(host, managers[host.name])
        self.assertIn(('activate', socket.gethostname(), revision), second.calls)
        snapshot, _ = self.take_snapshot(self.hosts, roots, managers, runners)
        journal = (directory / update_journal.JOURNAL_NAME).read_bytes()
        self.assertEqual(installer('update', apply=True)['status'], 'noop')
        self.assertEqual(self.take_snapshot(self.hosts, roots, managers, runners)[0], snapshot)
        self.assertEqual((directory / update_journal.JOURNAL_NAME).read_bytes(), journal)
        self.assertEqual(self.tree(local_home), local_before)

    def test_shipped_installer_main_resume_and_repeat_on_pinned_revision(self):
        """Use provision_mac.main() for interrupted activation, resume and no-op."""
        revision = 'd' * 40
        integrity = update_journal.stage_integrity(self.stage, revision)
        directory = self.root / 'deployment-installer-main'
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
        pinned = update_journal.build_plan('deployment-installer-main', {
            host.name: {
                'domain': f'linux/{index + 1}',
                'components': {
                    'linux_services': {
                        'previous': 'absent',
                        'desired': revision,
                        'integrity': integrity,
                    },
                },
            }
            for index, host in enumerate(self.hosts)
        })
        update_journal.write_plan(directory, pinned)
        managers = {host.name: LinuxFakeManager() for host in self.hosts}
        runners = {host.name: LocalHelperRunner() for host in self.hosts}
        remote_roots = {
            host.name: self.root / f'installer-main-remote-{host.name}'
            for host in self.hosts
        }
        config_file = self.root / 'installer-main-runtimes.json'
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
        original_load = update_journal.load_installer_runtimes

        def load_from_fixture(path, plan, factory_binding):
            return original_load(path, plan, {
                host.name: update_journal.bind_manager_factory(
                    plan, host.name, lambda name, host=host: managers[host.name])
                for host in self.hosts
            })

        def invoke(*arguments):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.object(
                    provision_mac, '_git_revision', return_value=revision), \
                    mock.patch.object(
                        update_journal, 'load_installer_runtimes',
                        side_effect=load_from_fixture), \
                    mock.patch.object(
                        linux_services, '_default_credential_check',
                        side_effect=lambda reference: True), \
                    contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = provision_mac.main(arguments)
            return code, stdout.getvalue(), stderr.getvalue()

        code, out, err = invoke(
            '--update-deployment', str(directory),
            '--update-runtimes', str(config_file),
            '--update-revision', revision)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['status'], 'preview')
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

        managers['host-two'].fail_start.add(LINUX_UNITS[1])
        code, out, err = invoke(
            '--update-deployment', str(directory),
            '--update-runtimes', str(config_file),
            '--update-revision', revision, '--apply')
        self.assertEqual(code, 1)
        self.assertIn('activate failed on host-two', err)
        self.assertEqual(update_journal.status(directory)['phase'], 'failed')
        self.assert_local_release(self.host_one, managers['host-one'])

        managers['host-two'].fail_start.clear()
        code, out, err = invoke(
            '--update-deployment', str(directory),
            '--update-runtimes', str(config_file), '--update-resume')
        self.assertEqual((code, err), (0, ''))
        report = json.loads(out)
        self.assertEqual(report['status'], 'preview')
        self.assertEqual(report['hosts'], {
            'host-one': 'complete', 'host-two': 'upgrade'})
        self.assertEqual(update_journal.status(directory)['phase'], 'failed')

        code, out, err = invoke(
            '--update-deployment', str(directory),
            '--update-runtimes', str(config_file), '--update-resume', '--apply')
        self.assertEqual((code, err), (0, ''))
        report = json.loads(out)
        self.assertEqual(report['status'], 'resumed')
        self.assertEqual(report['hosts'], {
            'host-one': 'complete', 'host-two': 'upgrade'})
        for host in self.hosts:
            self.assert_local_release(host, managers[host.name])
            self.assert_preserved(host)
            self.assertEqual(
                json.loads(config_file.read_text(encoding='utf-8'))[host.name]
                ['kind'], 'linux_services')

        snapshot, _ = self.take_snapshot(
            self.hosts, remote_roots, managers, runners)
        journal_bytes = (directory / update_journal.JOURNAL_NAME).read_bytes()
        code, out, err = invoke(
            '--update-deployment', str(directory),
            '--update-runtimes', str(config_file),
            '--update-revision', revision, '--apply')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['status'], 'noop')
        self.assertEqual(
            self.take_snapshot(self.hosts, remote_roots, managers, runners)[0],
            snapshot)
        self.assertEqual(
            (directory / update_journal.JOURNAL_NAME).read_bytes(), journal_bytes)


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
