"""Acceptance fixtures for distributed updates and the opt-in update journal.

These fixtures exercise the existing single-host staging, integrity, lifecycle,
recovery, locking and private-input boundaries plus the shared release plan and
cross-host update journal that compose them. They use only isolated temporary
homes, synthetic manifests and in-memory launchctl doubles. No real launchd,
Keychain, network or user state is touched.
"""

import contextlib
import fcntl
import io
import json
import os
import socket
import shutil
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import linux_services
import managed_jobs
import provision_runtime
import service_lifecycle
import setup_service
import ssh_stage
import update_journal


NAMES = (
    'local.opencodestack.broker.plist',
    'local.opencodestack.catalog.plist',
)
LABELS = tuple(name[:-6] for name in NAMES)
ARTIFACT_CONFIG = '.config/rex/gateway/runtime/config.json'
ARTIFACT_EXTRA = '.local/state/opencode/extension-state.json'


class InstallerManagerBindingTests(unittest.TestCase):
    """The installer may inject only an explicitly host-bound manager factory."""

    def test_ssh_observation_uses_only_remote_lifecycle(self):
        expected = {'linux': {'status': 'absent', 'blocked': False, 'conflict_codes': [],
                              'active': False, 'healthy': False, 'managed': None,
                              'units': {}}, 'files': {}}
        lifecycle = mock.Mock(return_value=expected)
        runtime = {'kind': 'linux_services', 'ssh': {}, 'remote_lifecycle': lifecycle}
        with mock.patch.object(update_journal.linux_services, 'status',
                               side_effect=AssertionError('local access')):
            self.assertEqual(update_journal._observe_runtime(runtime), expected)
        lifecycle.assert_called_once_with('observe', snapshot=None, file_paths=())

    def test_installer_requires_explicit_bound_ssh_adapter(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plan = {'hosts': {'linux': {'domain': 'linux-host'}}}
            runner = LocalHelperRunner()
            ssh = {'plan': {}, 'destination': runner.destination, 'remote_root': '/tmp/release',
                   'expected_hostname': socket.gethostname()}
            spec = {'kind': 'linux_services', 'home': str(root / 'home'),
                    'stage': str(root / 'stage'), 'placement': {}, 'ssh': ssh}
            path = root / 'runtime.json'
            path.write_text(json.dumps({'linux': spec}))
            lifecycle = mock.Mock()
            lifecycle.ssh_destination = runner.destination
            lifecycle.effective_port = runner.port
            lifecycle.ssh_runner = runner
            lifecycle.expected_hostname = ssh['expected_hostname']
            binding = update_journal.bind_manager_factory(
                plan, 'linux', lambda host: {'runner': runner, 'remote_lifecycle': lifecycle})
            runtime = update_journal.load_installer_runtimes(path, plan, binding)['linux']
            self.assertIs(runtime['remote_lifecycle'], lifecycle)
            self.assertIs(runtime['ssh']['runner'], runner)
            with self.assertRaises(update_journal.UpdateJournalError):
                update_journal.load_installer_runtimes(path, plan, None)
            with self.assertRaises(update_journal.UpdateJournalError):
                update_journal.load_cli_runtimes(path, plan)

    def _runtime_file(self, root):
        path = root / 'runtimes.json'
        path.write_text(json.dumps({
            'mac': {'home': str(root / 'mac-home'), 'stage': str(root / 'mac-stage')},
            'linux': {
                'kind': 'linux_services',
                'home': str(root / 'linux-home'),
                'stage': str(root / 'linux-stage'),
                'placement': {},
            },
        }), encoding='utf-8')
        return path

    def test_mixed_runtime_refuses_absent_or_wrong_factory_binding(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plan = {'hosts': {
                'mac': {'domain': 'gui/501'},
                'linux': {'domain': 'linux-host'},
            }}
            path = self._runtime_file(root)

            with self.assertRaisesRegex(
                    update_journal.UpdateJournalError,
                    'installer requires an explicitly bound manager factory'):
                update_journal.load_installer_runtimes(path, plan, None)

            wrong = update_journal.bind_manager_factory(plan, 'mac', lambda host: object())
            with self.assertRaisesRegex(
                    update_journal.UpdateJournalError,
                    'manager factory is bound to another host'):
                update_journal.load_installer_runtimes(path, plan, wrong)

    def test_mixed_runtime_uses_bound_factory_only_for_linux_manager(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plan = {'hosts': {
                'mac': {'domain': 'gui/501'},
                'linux': {'domain': 'linux-host'},
            }}
            path = self._runtime_file(root)
            linux = LinuxFakeManager()
            seen = []

            def make_manager(host_name):
                seen.append(host_name)
                return linux

            factory = update_journal.bind_manager_factory(plan, 'linux', make_manager)
            runtimes = update_journal.load_installer_runtimes(path, plan, factory)
            self.assertEqual(seen, ['linux'])
            self.assertIs(runtimes['linux']['manager'], linux)
            self.assertEqual(runtimes['linux']['kind'], 'linux_services')
            self.assertNotIn('manager', json.loads(path.read_text(encoding='utf-8'))['linux'])
            mac = runtimes['mac']
            self.assertNotIn('manager', mac)
            self.assertEqual(mac['launchctl'].domain, 'gui/501')


class FakeLaunchctl:
    """In-memory launchctl double isolated to one synthetic host."""

    def __init__(self, domain):
        self.domain = domain
        self.loaded_paths = set()
        self.calls = []
        self.failures = set()

    def loaded(self, path):
        self.calls.append(('print', str(path)))
        return str(path) in self.loaded_paths

    def change(self, path, active):
        operation = 'bootstrap' if active else 'bootout'
        self.calls.append((operation, str(path)))
        label = Path(path).stem
        if (operation, label) in self.failures:
            raise ValueError(f'launchctl {operation} failed for {label} (exit 5)')
        if active:
            self.loaded_paths.add(str(path))
        else:
            self.loaded_paths.discard(str(path))

    def mutations(self):
        return [call for call in self.calls if call[0] != 'print']


class SyntheticHost:
    def __init__(self, root, name, domain):
        self.name = name
        self.root = root / name
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o700)
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.home.chmod(0o700)
        self.launchctl = FakeLaunchctl(domain)


class LinuxFakeManager:
    """In-memory systemd user-manager double for isolated journal tests."""

    def __init__(self):
        self.states = {}
        self.calls = []
        self.fail_start = set()
        self.fail_stop = set()
        self.on_start = None

    def state(self, unit):
        self.calls.append(('state', unit))
        return self.states.get(unit, 'inactive')

    def enable(self, unit):
        self.calls.append(('enable', unit))

    def disable(self, unit):
        self.calls.append(('disable', unit))

    def reset_failed(self, unit):
        self.calls.append(('reset-failed', unit))
        if self.states.get(unit) == 'failed':
            self.states[unit] = 'inactive'

    def start(self, unit):
        self.calls.append(('start', unit))
        if unit in self.fail_start:
            self.states[unit] = 'failed'
            raise linux_services.ServiceManagerError(f'failed to start {unit}')
        self.states[unit] = 'active'
        if self.on_start is not None:
            self.on_start(unit)

    def stop(self, unit):
        self.calls.append(('stop', unit))
        if unit in self.fail_stop:
            raise linux_services.ServiceManagerError(f'failed to stop {unit}')
        self.states[unit] = 'inactive'

    def mutations(self):
        return [call for call in self.calls if call[0] != 'state']


class FakeRemoteLifecycle:
    """Simulate a remote host in a disposable home with an in-memory manager."""

    def __init__(self, runtime, settings):
        self.local = dict(runtime)
        manager = runtime['manager']
        self.ssh_destination = getattr(manager, 'ssh_destination', None)
        self.effective_port = getattr(manager, 'effective_port', None)
        self.ssh_runner = getattr(manager, 'ssh_runner', None)
        self.expected_hostname = settings['expected_hostname']
        self.calls = []

    def __call__(self, operation, *, snapshot=None, file_paths=(), upgrade=False,
                 release_revision=None, allow_plan_change=False):
        self.calls.append(operation)
        runtime = self.local
        if operation == 'observe':
            return update_journal._observe_linux_host(runtime, snapshot, file_paths)
        if operation == 'preview':
            return update_journal._linux_preview(runtime, 'fake', upgrade, release_revision)
        if operation == 'activate':
            return update_journal._linux_activate(runtime, 'fake', upgrade, release_revision)
        if operation == 'recover':
            return update_journal._linux_recover(runtime, 'fake', allow_plan_change)
        if operation == 'restore':
            if snapshot['linux']['managed'] is None:
                return update_journal._linux_uninstall(runtime, 'fake')
            return update_journal._linux_restore(runtime, 'fake')
        raise ValueError('unsupported remote operation')


class LocalHelperRunner:
    """Execute the real SSH remote helper locally against temporary roots."""

    def __init__(self):
        self.calls = []
        self.destination = 'deploy@forge.internal'
        self.port = 22
        self.fail_after_puts = None
        self.put_count = 0
        self.service_states = {name: 'active' for name in (
            'opencode-stack-storage.service', 'opencode-stack-litellm.service',
            'opencode-stack-classification.service')}

    def call(self, operation, arguments, input_bytes=b''):
        self.calls.append((operation, json.loads(json.dumps(arguments)), len(input_bytes)))
        if operation == 'observe_services':
            if any(name not in self.service_states for name in arguments['services']):
                raise ssh_stage.StageError('service_unavailable', 'Fixture service missing.')
            return {'hostname': arguments['expected_hostname'], 'revision': arguments['revision'],
                    'manifest_sha256': ssh_stage.sha256(ssh_stage._manifest_bytes(
                        arguments['revision'], arguments['files'])).hexdigest(),
                    'services': {name: self.service_states[name] for name in arguments['services']}}
        if operation == 'put':
            self.put_count += 1
            if self.fail_after_puts is not None and self.put_count > self.fail_after_puts:
                raise ssh_stage.StageError('ssh_failed', 'Simulated SSH interruption.')
        command = [
            sys.executable, '-I', '-B', '-c', ssh_stage.REMOTE_HELPER,
            operation, json.dumps(arguments, sort_keys=True, separators=(',', ':')),
        ]
        result = subprocess.run(
            command, input=input_bytes, capture_output=True, timeout=30, check=False)
        try:
            response = json.loads(result.stdout.decode('ascii'))
        except (UnicodeDecodeError, ValueError):
            raise AssertionError(
                result.stderr.decode('utf-8', 'replace')) from None
        if response.get('ok') is True and result.returncode == 0:
            return response['result']
        raise ssh_stage.StageError(
            response.get('code', 'remote_error'),
            response.get('message', 'Remote staging operation failed.'))

    def operations(self):
        return [call[0] for call in self.calls]


LINUX_UNITS = (
    'opencode-stack-storage.service',
    'opencode-stack-litellm.service',
    'opencode-stack-classification.service',
)


def linux_placement():
    return {
        'schema_version': 1,
        'profile': 'local',
        'name': 'fixture-linux-single-machine',
        'hosts': [{'id': 'linux', 'kind': 'local'}],
        'services': {
            'client': {
                'host': 'linux',
                'ownership': 'managed',
                # The Linux fixtures pre-seed a client config that must stay intact.
                'adopt': True,
                'version': '@opencode/cli@latest',
                'endpoint': 'http://127.0.0.1:4412/v1',
                'provider': 'local-gateway',
                'model': 'local-gateway/auto',
                'gateway_key_ref': 'env:OPENCODE_GATEWAY_KEY',
                'data_paths': ['.config/opencode', '.local/state/opencode'],
            },
            'litellm': {
                'host': 'linux',
                'ownership': 'managed',
                'version': 'litellm[proxy]==1.113.4',
                'endpoint': 'http://127.0.0.1:4412/v1',
                'data_paths': ['.config/rex/gateway/runtime'],
            },
            'classification': {
                'host': 'linux',
                'ownership': 'managed',
                'version': 'strands-decider:2b-nvfp4',
                'endpoint': 'http://127.0.0.1:11434/v1/systemone',
                'model': 'strands-decider:2b-nvfp4',
                'data_paths': ['.config/rex/gateway/runtime/classifier'],
            },
            'storage': {
                'host': 'linux',
                'ownership': 'managed',
                'version': '18.3',
                'data_paths': ['.config/rex/gateway/runtime/postgres'],
            },
            'secrets': {
                'host': 'linux',
                'ownership': 'managed',
                'version': 'service-references-v1',
                'backend': 'keychain',
                'references': [
                    'env:OPENCODE_GATEWAY_KEY',
                    'keychain:opencode-stack/database-url',
                    'keychain:opencode-stack/litellm-master-key',
                ],
            },
            'accounting': {
                'host': 'linux',
                'ownership': 'managed',
                'version': 'ledger-v1',
                'data_paths': ['.config/rex/gateway/runtime/work-task-usage.jsonl'],
            },
        },
        'providers': [{
            'id': 'local-ollama',
            'endpoint': 'http://127.0.0.1:11434/v1',
            'paid': False,
            'credential_ref': None,
        }],
    }


def split_placement():
    plan = linux_placement()
    plan['profile'] = 'split'
    plan['name'] = 'fixture-linux-split'
    plan['hosts'] = [
        {'id': 'linux', 'kind': 'local'},
        {'id': 'forge', 'kind': 'remote', 'address': 'forge.internal'},
    ]
    plan['services']['client']['endpoint'] = 'https://forge.internal:4412/v1'
    for component, suffix in (
        ('litellm', 'gateway/runtime'),
        ('classification', 'gateway/runtime/classifier'),
        ('storage', 'postgres'),
        ('secrets', None),
        ('accounting', 'gateway/runtime/work-task-usage.jsonl'),
    ):
        service = plan['services'][component]
        service['host'] = 'forge'
        if suffix is not None:
            service['data_paths'] = ['/srv/opencode/' + suffix]
    plan['services']['litellm']['endpoint'] = 'https://forge.internal:4412/v1'
    plan['services']['secrets']['references'] = [
        'env:EMPLOYER_KEY',
        'env:OPENCODE_GATEWAY_KEY',
        'keychain:opencode-stack/database-url',
        'keychain:opencode-stack/litellm-master-key',
    ]
    plan['providers'] = [{
        'id': 'employer-models',
        'endpoint': 'https://models.employer.internal/v1',
        'paid': True,
        'credential_ref': 'env:EMPLOYER_KEY',
    }]
    return plan


def make_git_bundle_source(root):
    repository = Path(root) / "bundle-repository"
    source = repository / "gateway"
    source.mkdir(parents=True, mode=0o700)
    for name in update_journal.LINUX_LIFECYCLE_FILES:
        shutil.copyfile(Path(update_journal.__file__).resolve().parent / name, source / name)
    def git(*args):
        return subprocess.run(["git", "-C", str(repository), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    git("init")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "user.name", "Fixture")
    git("add", "gateway")
    git("commit", "-m", "approved fixture")
    return source, git("rev-parse", "HEAD")


class UpdateJournalAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.root.chmod(0o700)
        self.gateway = self.root / 'gateway'
        self.gateway.mkdir(mode=0o700)
        self.gateway.chmod(0o700)
        self.profiles = self.root / 'profiles'
        self.profiles.mkdir(mode=0o700)
        self.profiles.chmod(0o700)
        self.host1 = SyntheticHost(self.root, 'host-one', 'gui/1001')
        self.host2 = SyntheticHost(self.root, 'host-two', 'gui/1002')

    def write_fixture_file(self, path, content, mode=0o600):
        if isinstance(content, str):
            content = content.encode('utf-8')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)

    def tree_snapshot(self, root):
        snapshot = {}
        for path in sorted(root.rglob('*')):
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                snapshot[relative] = ('symlink', mode, os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                snapshot[relative] = ('directory', mode, info.st_ino)
            else:
                snapshot[relative] = (
                    'file', mode, info.st_ino, path.read_bytes(),
                )
        return snapshot

    def file_identity(self, path):
        info = path.lstat()
        return stat.S_IMODE(info.st_mode), info.st_ino, path.read_bytes()

    def seed_user_state(self, host):
        files = {
            '.config/opencode/opencode.json':
                f'{{"model":"{host.name}/auto"}}\n'.encode('utf-8'),
            '.local/state/opencode/memory.json':
                f'{{"owner":"{host.name}"}}\n'.encode('utf-8'),
            '.config/opencode/plugins/local-extension/index.ts':
                f'export const host = {host.name!r}\n'.encode('utf-8'),
            '.config/rex/gateway/runtime/unrelated-settings.json':
                f'{{"preserved":"{host.name}"}}\n'.encode('utf-8'),
            'Library/LaunchAgents/unrelated-fixture.plist':
                f'{host.name} unrelated launch agent fixture\n'.encode('utf-8'),
        }
        baseline = {}
        for relative, data in files.items():
            path = host.home / relative
            self.write_fixture_file(path, data)
            baseline[relative] = self.file_identity(path)
        return baseline

    def assert_preserved(self, host, baseline):
        for relative, expected in baseline.items():
            path = host.home / relative
            self.assertTrue(path.is_file(), f'missing preserved fixture: {relative}')
            self.assertEqual(
                self.file_identity(path), expected,
                f'preserved fixture changed on {host.name}: {relative}',
            )

    def make_stage(self, name, tag, artifacts=None, names=NAMES):
        parent = self.root / 'stage-store'
        parent.mkdir(mode=0o700, exist_ok=True)
        parent.chmod(0o700)
        stage = parent / name
        stage.mkdir(mode=0o700)
        stage.chmod(0o700)
        jobs = {}
        for job_name in names:
            data = plistlib.dumps({
                'Label': job_name[:-6],
                'ProgramArguments': ['/bin/sh', f'/synthetic/{tag}/run-service.sh'],
                'EnvironmentVariables': {'FIXTURE_GENERATION': tag},
            })
            path = stage / job_name
            path.write_bytes(data)
            path.chmod(0o600)
            jobs[job_name] = managed_jobs.sha256(data).hexdigest()
        record = {'jobs': jobs}
        if artifacts is not None:
            artifacts_dir = stage / managed_jobs.ARTIFACTS
            artifacts_dir.mkdir(mode=0o700)
            artifacts_dir.chmod(0o700)
            specs = {}
            for index, (relative, (data, mode)) in enumerate(sorted(artifacts.items())):
                source = f'fixture-artifact-{index}'
                source_path = artifacts_dir / source
                source_path.write_bytes(data)
                source_path.chmod(0o600)
                specs[relative] = {
                    'source': source,
                    'sha256': managed_jobs.sha256(data).hexdigest(),
                    'mode': mode,
                }
            record = {'version': 2, 'jobs': jobs, 'artifacts': specs}
        manifest = parent / (name + '.ownership.json')
        manifest.write_text(json.dumps(record, sort_keys=True), encoding='ascii')
        manifest.chmod(0o600)
        return stage

    def assert_stage_applied(self, host, stage, artifacts=None):
        target = host.home / 'Library/LaunchAgents'
        for name in NAMES:
            live = target / name
            self.assertEqual(live.read_bytes(), (stage / name).read_bytes())
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
            self.assertEqual(live.stat().st_nlink, 2)
        for relative, (data, mode) in (artifacts or {}).items():
            live = host.home / relative
            self.assertEqual(live.read_bytes(), data)
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), mode)
            self.assertEqual(live.stat().st_nlink, 2)

    def assert_registered(self, host):
        target = host.home / 'Library/LaunchAgents'
        self.assertEqual(
            host.launchctl.loaded_paths,
            {str(target / name) for name in NAMES},
        )

    def apply_and_activate(self, host, stage):
        managed_jobs.manage(host.home, stage, 'apply')
        message = service_lifecycle.manage(host.home, host.launchctl, apply=True)
        self.assertIn('registrations loaded', message)
        self.assert_registered(host)

    def make_journal_plan(self, deployment, stage, previous='v1', desired='v2'):
        integrity = update_journal.stage_integrity(stage, desired)
        hosts = {}
        for host in (self.host1, self.host2):
            hosts[host.name] = {
                'domain': host.launchctl.domain,
                'components': {
                    'managed_jobs': {
                        'previous': previous,
                        'desired': desired,
                        'integrity': integrity,
                    },
                },
            }
        return update_journal.build_plan(deployment, hosts)

    def journal_runtimes(self, stage):
        return {
            host.name: {
                'home': host.home,
                'launchctl': host.launchctl,
                'stage': stage,
            }
            for host in (self.host1, self.host2)
        }

    def seed_linux_user_state(self, host):
        user_dir = host.home / '.config' / 'systemd' / 'user'
        user_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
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
            self.write_fixture_file(path, data)
            baseline[relative] = self.file_identity(path)
        return baseline

    def assert_linux_home_restored(self, host, before):
        after = self.tree_snapshot(host.home)
        # Uninstall retains its ownership backup; everything else must match.
        backup = '.config/systemd/user/' + linux_services.MANAGED_DIRECTORY
        for relative in (backup, backup + '/manifest.json', backup + '/state.json'):
            self.assertNotIn(relative, before)
            self.assertIn(relative, after)
            del after[relative]
        self.assertEqual(after, before)

    def make_linux_stage(self, host, name='linux-release-v1'):
        parent = self.root / 'linux-stages'
        parent.mkdir(mode=0o700, exist_ok=True)
        parent.chmod(0o700)
        stage = parent / name
        result = linux_services.stage(
            linux_placement(), host.home, stage,
            credential_check=lambda reference: True,
            gateway=Path(__file__).resolve().parent,
        )
        self.assertFalse(result['blocked'], result.get('conflicts'))
        self.assertEqual(result['status'], 'staged')
        return stage

    def make_linux_plan(self, deployment, host, stage):
        return update_journal.build_plan(deployment, {
            host.name: {
                'domain': 'linux/1',
                'components': {
                    'linux_services': {
                        'previous': 'absent',
                        'desired': 'v1',
                        'integrity': update_journal.stage_integrity(stage, 'v1'),
                    },
                },
            },
        })

    def linux_runtime(self, host, stage, manager, ssh=None):
        runtime = {
            'kind': 'linux_services',
            'home': host.home,
            'stage': stage,
            'manager': manager,
            'placement': linux_placement(),
            'credential_check': lambda reference: True,
            'check_local': True,
        }
        if ssh is not None:
            runtime['remote_lifecycle'] = FakeRemoteLifecycle(runtime, ssh)
            runtime['ssh'] = ssh
        return runtime

    def ssh_settings(self, runner, remote_root):
        return {
            'plan': split_placement(),
            'destination': 'deploy@forge.internal',
            'remote_root': str(remote_root),
            'expected_hostname': socket.gethostname(),
            'runner': runner,
        }

    def assert_linux_release(self, remote_root, stage):
        releases = remote_root / 'releases'
        revisions = [path for path in releases.iterdir() if path.is_dir()]
        self.assertEqual(len(revisions), 1)
        release = revisions[0]
        for name in LINUX_UNITS:
            source = (stage / name).read_bytes()
            live = release / stage.name / name
            self.assertEqual(live.read_bytes(), source)
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
        manifest = release / (stage.name + '.ownership.json')
        self.assertEqual(
            manifest.read_bytes(),
            (stage.parent / (stage.name + '.ownership.json')).read_bytes())
        self.assertEqual(stat.S_IMODE(manifest.stat().st_mode), 0o600)
        self.assertTrue((release / ssh_stage.MANIFEST_NAME).is_file())
        self.assertFalse((remote_root / 'current').exists())
        return release

    def make_deployment(self, name='deployment'):
        directory = self.root / name
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
        return directory

    def write_plan(self, directory, plan):
        plan_id = update_journal.write_plan(directory, plan)
        self.assertEqual(
            stat.S_IMODE((directory / update_journal.PLAN_NAME).stat().st_mode), 0o600)
        return plan_id

    def make_provision_runtime_gateway(self, tag):
        # Use a unique directory name without changing the content-derived fixture.
        suffix = 0
        while True:
            suffix += 1
            gateway = self.root / f'provision-source-{tag}-{suffix}'
            if not gateway.exists():
                break
        gateway.mkdir(mode=0o700)
        gateway.chmod(0o700)
        pins = {
            'opencode_npm': '@opencode/cli@latest',
            'dcp_npm': '@tarquinen/opencode-dcp@3.2.2',
            'litellm_requirement': 'litellm[proxy]==1.113.4',
            'prisma_requirement': 'prisma==0.15.0',
            'postgres_local': '18.3',
        }
        self.write_fixture_file(gateway / 'versions.json', json.dumps(pins))
        for name in (
            'resolve-python.sh',
            'resolve-postgres.sh',
            'install_inventory.py',
            'update_opencode.py',
            'stage_launchagents.py',
        ):
            self.write_fixture_file(gateway / name, f'# fixture {tag} {name}\n')
        packages = [pins['dcp_npm'], *provision_runtime.LOCAL_PLUGINS]
        self.write_fixture_file(
            gateway / 'opencode' / 'opencode.json',
            json.dumps({
                'plugins': [{'package': package} for package in packages],
                'instructions': [
                    './sprint-instructions.md',
                    './plugins/engram-memory/instructions.md',
                ],
                'fixture': tag,
            }),
        )
        self.write_fixture_file(
            gateway / 'opencode' / 'sprint-instructions.md',
            f'# Fixture instructions {tag}\n',
        )
        self.write_fixture_file(
            gateway / 'opencode' / 'dcp.jsonc',
            json.dumps({'enabled': True}),
        )
        for plugin, files in provision_runtime.PLUGIN_FILES.items():
            for filename in files:
                self.write_fixture_file(
                    gateway / 'opencode' / 'plugins' / plugin / filename,
                    f'# fixture {tag} {plugin}/{filename}\n',
                )
        self.write_fixture_file(
            gateway / 'opencode' / 'upstream-skills' / 'catalog.json',
            json.dumps([{'id': 'sample-skill'}]),
        )
        self.write_fixture_file(
            gateway / 'opencode' / 'upstream-skills' / 'sample-skill' / 'SKILL.md',
            f'# Sample skill {tag}\n',
        )
        template = plistlib.dumps({
            'Label': 'local.opencodestack.litellm',
            'ProgramArguments': [
                '/bin/sh',
                provision_runtime.GATEWAY_MARKER + '/run-service.sh',
                'litellm',
            ],
        })
        self.write_fixture_file(
            gateway / 'local.opencodestack.litellm.plist', template,
        )
        return gateway

    def test_source_identity_is_deterministic_and_rejects_unpinned_inputs(self):
        gateway1 = self.make_provision_runtime_gateway('same')
        gateway2 = self.make_provision_runtime_gateway('same')
        specs1 = provision_runtime._load_sources(gateway1)
        specs2 = provision_runtime._load_sources(gateway2)
        self.assertEqual(specs1, specs2)
        for key in (
            'plugins_digest',
            'launchagents_digest',
            'opencode_digest',
            'dcp_digest',
            'litellm_digest',
            'postgres_digest',
        ):
            self.assertRegex(specs1[key], r'^[0-9a-f]{64}$')

        template = gateway1 / 'local.opencodestack.litellm.plist'
        original_template = template.read_bytes()
        template.write_bytes(plistlib.dumps({
            'Label': 'local.opencodestack.litellm',
            'ProgramArguments': [
                '/bin/sh',
                provision_runtime.GATEWAY_MARKER + '/run-service.sh',
                'litellm',
                '--fixture-change',
            ],
        }))
        template.chmod(0o600)
        changed = provision_runtime._load_sources(gateway1)
        self.assertNotEqual(
            changed['launchagents_digest'], specs1['launchagents_digest'])
        self.assertEqual(changed['plugins_digest'], specs1['plugins_digest'])
        template.write_bytes(original_template)
        template.chmod(0o600)

        versions_path = gateway1 / 'versions.json'
        versions = json.loads(versions_path.read_text(encoding='utf-8'))
        invalid = [
            (
                lambda data: data.pop('postgres_local'),
                'missing a required pin',
            ),
            (
                lambda data: data.update(
                    {'litellm_requirement': 'litellm[proxy]>=1'}),
                'Required Python dependency pin is invalid',
            ),
            (
                lambda data: data.update(
                    {'opencode_npm': '@opencode/cli@1.0.0'}),
                'Expected the stable OpenCode channel pin',
            ),
        ]
        for mutate, pattern in invalid:
            with self.subTest(pattern=pattern):
                data = dict(versions)
                mutate(data)
                versions_path.write_text(json.dumps(data), encoding='utf-8')
                versions_path.chmod(0o600)
                with self.assertRaisesRegex(provision_runtime.ProvisionError, pattern):
                    provision_runtime._load_sources(gateway1)
        versions_path.write_text(json.dumps(versions), encoding='utf-8')
        versions_path.chmod(0o600)

    def test_shared_stage_verifies_artifacts_before_either_host_changes(self):
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        stage_v1 = self.make_stage('release-v1', 'v1', artifacts=artifacts_v1)
        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        for host in (self.host1, self.host2):
            preview = managed_jobs.manage(host.home, stage_v1, 'preview')
            self.assertTrue(preview.startswith('Would provision: '))
            self.assertIn(ARTIFACT_CONFIG, preview)
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])

        for host in (self.host1, self.host2):
            message = managed_jobs.manage(host.home, stage_v1, 'apply')
            self.assertIn('Provisioned batch:', message)
            self.assert_stage_applied(host, stage_v1, artifacts_v1)
        for name in NAMES:
            self.assertEqual(
                (self.host1.home / 'Library/LaunchAgents' / name).read_bytes(),
                (self.host2.home / 'Library/LaunchAgents' / name).read_bytes(),
            )

        artifacts_v2 = {
            ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o700),
            ARTIFACT_EXTRA: (b'{"extra":true}\n', 0o600),
        }
        stage_v2 = self.make_stage('release-v2', 'v2', artifacts=artifacts_v2)
        job_path = stage_v2 / NAMES[0]
        original_job = job_path.read_bytes()
        job_path.write_bytes(original_job + b'\n')
        job_path.chmod(0o600)
        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        for host in (self.host1, self.host2):
            with self.assertRaisesRegex(ValueError, 'staged file differs'):
                managed_jobs.manage(host.home, stage_v2, 'apply')
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])
        job_path.write_bytes(original_job)
        job_path.chmod(0o600)

        manifest_path = stage_v2.parent / (stage_v2.name + '.ownership.json')
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        source_name = manifest['artifacts'][ARTIFACT_CONFIG]['source']
        artifact_source = stage_v2 / managed_jobs.ARTIFACTS / source_name
        original_source = artifact_source.read_bytes()
        artifact_source.write_bytes(original_source + b' ')
        artifact_source.chmod(0o600)
        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        for host in (self.host1, self.host2):
            with self.assertRaisesRegex(ValueError, 'staged artifact differs'):
                managed_jobs.manage(host.home, stage_v2, 'apply')
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])

    def test_two_host_update_preview_repeat_noop_and_downgrade(self):
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        artifacts_v2 = {ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o700)}
        stage_v1 = self.make_stage('release-v1', 'v1', artifacts=artifacts_v1)
        stage_v2 = self.make_stage('release-v2', 'v2', artifacts=artifacts_v2)
        for host in (self.host1, self.host2):
            self.apply_and_activate(host, stage_v1)
            self.assert_stage_applied(host, stage_v1, artifacts=artifacts_v1)
        old_inodes = {
            host.name: {
                name: (host.home / 'Library/LaunchAgents' / name).stat().st_ino
                for name in NAMES
            }
            for host in (self.host1, self.host2)
        }
        old_artifact_inodes = {
            host.name: (host.home / ARTIFACT_CONFIG).stat().st_ino
            for host in (self.host1, self.host2)
        }

        for host in (self.host1, self.host2):
            before = self.tree_snapshot(host.home)
            mutations = list(host.launchctl.mutations())
            preview = service_lifecycle.manage(
                host.home, host.launchctl, 'upgrade', stage=stage_v2)
            self.assertIn('Would upgrade', preview)
            self.assertIn('previous generation retained for downgrade', preview)
            self.assertEqual(self.tree_snapshot(host.home), before)
            self.assertEqual(host.launchctl.mutations(), mutations)

        for host in (self.host1, self.host2):
            message = service_lifecycle.manage(
                host.home, host.launchctl, 'upgrade',
                apply=True, stage=stage_v2,
            )
            self.assertIn(
                'upgraded; registrations loaded; previous generation retained.', message)
            self.assert_registered(host)
            self.assert_stage_applied(host, stage_v2, artifacts=artifacts_v2)
            target = host.home / 'Library/LaunchAgents'
            self.assertTrue(
                (target / managed_jobs.BACKUP / managed_jobs.PREVIOUS / 'jobs').is_dir())
            self.assertFalse(
                (target / managed_jobs.BACKUP / managed_jobs.UPGRADING).exists())
            self.assertEqual(
                service_lifecycle.inspect_lifecycle(host.home, host.launchctl.domain),
                {'status': 'valid', 'active': True, 'pending': []},
            )

        for host in (self.host1, self.host2):
            before = self.tree_snapshot(host.home)
            mutations = list(host.launchctl.mutations())
            repeated = service_lifecycle.manage(
                host.home, host.launchctl, 'activate', apply=True)
            self.assertIn('registrations loaded', repeated)
            self.assertEqual(self.tree_snapshot(host.home), before)
            self.assertEqual(host.launchctl.mutations(), mutations)

        for host in (self.host1, self.host2):
            before = self.tree_snapshot(host.home)
            mutations = list(host.launchctl.mutations())
            preview = service_lifecycle.manage(host.home, host.launchctl, 'downgrade')
            self.assertIn('Would downgrade', preview)
            self.assertEqual(self.tree_snapshot(host.home), before)
            self.assertEqual(host.launchctl.mutations(), mutations)

        for host in (self.host1, self.host2):
            message = service_lifecycle.manage(
                host.home, host.launchctl, 'downgrade', apply=True)
            self.assertIn(
                'downgraded; registrations loaded; previous generation restored.', message)
            self.assert_registered(host)
            self.assert_stage_applied(host, stage_v1, artifacts=artifacts_v1)
            for name in NAMES:
                live = host.home / 'Library/LaunchAgents' / name
                self.assertEqual(live.stat().st_ino, old_inodes[host.name][name])
            artifact = host.home / ARTIFACT_CONFIG
            self.assertEqual(artifact.stat().st_ino, old_artifact_inodes[host.name])
            self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
            target = host.home / 'Library/LaunchAgents'
            self.assertFalse(
                (target / managed_jobs.BACKUP / managed_jobs.PREVIOUS).exists())

    def test_interruption_between_activations_recovers_previous_generation(self):
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        artifacts_v2 = {
            ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o600),
            ARTIFACT_EXTRA: (b'{"extra":true}\n', 0o600),
        }
        stage_v1 = self.make_stage('release-v1', 'v1', artifacts=artifacts_v1)
        stage_v2 = self.make_stage('release-v2', 'v2', artifacts=artifacts_v2)
        for host in (self.host1, self.host2):
            self.apply_and_activate(host, stage_v1)

        message = service_lifecycle.manage(
            self.host1.home, self.host1.launchctl, 'upgrade',
            apply=True, stage=stage_v2,
        )
        self.assertIn(
            'upgraded; registrations loaded; previous generation retained.', message)
        host1_before_recovery = self.tree_snapshot(self.host1.home)

        self.host2.launchctl.failures.add(('bootstrap', LABELS[0]))
        with self.assertRaisesRegex(ValueError, 'launchctl bootstrap failed'):
            service_lifecycle.manage(
                self.host2.home, self.host2.launchctl, 'upgrade',
                apply=True, stage=stage_v2,
            )

        self.assertEqual(
            service_lifecycle.inspect_lifecycle(
                self.host2.home, self.host2.launchctl.domain),
            {'status': 'interrupted', 'active': True, 'pending': list(NAMES)},
        )
        self.assertEqual(
            managed_jobs.inspect_batch(self.host2.home)['status'], 'interrupted')
        self.assert_registered(self.host1)
        self.assertEqual(self.host2.launchctl.loaded_paths, set())
        backup = self.host2.home / 'Library/LaunchAgents' / managed_jobs.BACKUP
        self.assertTrue((backup / managed_jobs.PREVIOUS / 'jobs').is_dir())
        self.assertTrue((backup / managed_jobs.UPGRADING).is_dir())

        with self.assertRaisesRegex(ValueError, 'managed batch upgrade interrupted'):
            service_lifecycle.manage(
                self.host2.home, self.host2.launchctl, 'upgrade',
                apply=True, stage=stage_v2,
            )
        before_recover = self.tree_snapshot(self.host2.home)
        preview = service_lifecycle.manage(
            self.host2.home, self.host2.launchctl, 'recover')
        self.assertEqual(
            preview,
            'Would restore the previous managed generation and '
            f'{self.host2.launchctl.domain} registrations to loaded.',
        )
        self.assertEqual(self.tree_snapshot(self.host2.home), before_recover)

        self.host2.launchctl.failures.clear()
        message = service_lifecycle.manage(
            self.host2.home, self.host2.launchctl, 'recover', apply=True)
        self.assertEqual(message, 'Restored previous managed generation and registrations.')
        self.assert_registered(self.host2)
        self.assert_stage_applied(self.host2, stage_v1, artifacts=artifacts_v1)
        self.assertFalse((self.host2.home / ARTIFACT_EXTRA).exists())
        self.assertFalse((backup / managed_jobs.PREVIOUS).exists())
        self.assertFalse((backup / managed_jobs.UPGRADING).exists())
        self.assertEqual(
            service_lifecycle.inspect_lifecycle(
                self.host2.home, self.host2.launchctl.domain),
            {'status': 'valid', 'active': True, 'pending': []},
        )

        self.assertEqual(self.tree_snapshot(self.host1.home), host1_before_recovery)
        self.assert_stage_applied(self.host1, stage_v2, artifacts=artifacts_v2)
        for name in NAMES:
            self.assertEqual(
                (self.host1.home / 'Library/LaunchAgents' / name).read_bytes(),
                (stage_v2 / name).read_bytes(),
            )
            self.assertEqual(
                (self.host2.home / 'Library/LaunchAgents' / name).read_bytes(),
                (stage_v1 / name).read_bytes(),
            )
            self.assertNotEqual(
                (self.host1.home / 'Library/LaunchAgents' / name).read_bytes(),
                (self.host2.home / 'Library/LaunchAgents' / name).read_bytes(),
            )

        message = service_lifecycle.manage(
            self.host1.home, self.host1.launchctl, 'downgrade', apply=True)
        self.assertIn(
            'downgraded; registrations loaded; previous generation restored.', message)
        self.assert_stage_applied(self.host1, stage_v1, artifacts=artifacts_v1)
        self.assertFalse((self.host1.home / ARTIFACT_EXTRA).exists())
        self.assert_registered(self.host1)

    def test_concurrent_writers_are_refused_without_changes(self):
        stage = self.make_stage('release-v1', 'v1')
        before = self.tree_snapshot(self.host1.home)
        lock_fd = os.open(self.host1.home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(OSError):
                managed_jobs.manage(self.host1.home, stage, 'apply')
            with self.assertRaises(OSError):
                service_lifecycle.manage(self.host1.home, self.host1.launchctl, apply=True)
            self.assertEqual(self.tree_snapshot(self.host1.home), before)
        finally:
            os.close(lock_fd)

        self.apply_and_activate(self.host1, stage)
        before = self.tree_snapshot(self.host1.home)
        mutations = list(self.host1.launchctl.mutations())
        lock_fd = os.open(self.host1.home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for apply in (False, True):
                with self.assertRaises(OSError):
                    service_lifecycle.manage(
                        self.host1.home, self.host1.launchctl, 'rollback', apply)
            self.assertEqual(self.tree_snapshot(self.host1.home), before)
            self.assertEqual(self.host1.launchctl.mutations(), mutations)
        finally:
            os.close(lock_fd)

    def test_incompatible_plan_journal_and_live_drift_are_refused(self):
        stage_v1 = self.make_stage('release-v1', 'v1')
        stage_v2 = self.make_stage('release-v2', 'v2')
        self.apply_and_activate(self.host1, stage_v1)
        incompatible = self.make_stage('release-incompatible', 'v2', names=NAMES[:1])

        before = self.tree_snapshot(self.host1.home)
        mutations = list(self.host1.launchctl.mutations())
        with self.assertRaisesRegex(ValueError, 'same LaunchAgent names'):
            service_lifecycle.manage(
                self.host1.home, self.host1.launchctl, 'upgrade',
                apply=True, stage=incompatible,
            )
        self.assertEqual(self.tree_snapshot(self.host1.home), before)
        self.assertEqual(self.host1.launchctl.mutations(), mutations)

        journal = self.host1.home / 'Library/LaunchAgents' / service_lifecycle.STATE
        original_journal = journal.read_bytes()
        state = json.loads(original_journal)
        state['binding'][1] = 'gui/incompatible'
        journal.write_bytes((json.dumps(state, sort_keys=True) + '\n').encode('ascii'))
        self.assertEqual(
            service_lifecycle.inspect_lifecycle(
                self.host1.home, self.host1.launchctl.domain)['status'],
            'drift',
        )
        before = self.tree_snapshot(self.host1.home)
        mutations = list(self.host1.launchctl.mutations())
        with self.assertRaisesRegex(ValueError, 'belongs to another batch/domain'):
            service_lifecycle.manage(
                self.host1.home, self.host1.launchctl, apply=True)
        self.assertEqual(self.tree_snapshot(self.host1.home), before)
        self.assertEqual(self.host1.launchctl.mutations(), mutations)
        journal.write_bytes(original_journal)

        live = self.host1.home / 'Library/LaunchAgents' / NAMES[0]
        live.write_bytes(live.read_bytes() + b'\n')
        before = self.tree_snapshot(self.host1.home)
        mutations = list(self.host1.launchctl.mutations())
        with self.assertRaisesRegex(ValueError, 'drifted file'):
            service_lifecycle.manage(
                self.host1.home, self.host1.launchctl, 'upgrade',
                apply=True, stage=stage_v2,
            )
        self.assertEqual(self.tree_snapshot(self.host1.home), before)
        self.assertEqual(self.host1.launchctl.mutations(), mutations)

    def test_machine_specific_inputs_and_user_state_survive_updates(self):
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        artifacts_v2 = {ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o600)}
        stage_v1 = self.make_stage('release-v1', 'v1', artifacts=artifacts_v1)
        stage_v2 = self.make_stage('release-v2', 'v2', artifacts=artifacts_v2)
        baselines = {}
        profiles = {}
        env_names = {}
        for index, host in enumerate((self.host1, self.host2)):
            baselines[host.name] = self.seed_user_state(host)
            env_name = f'HOST_{index + 1}_PROVIDER_KEY'
            env_names[host.name] = env_name
            profile = self.profiles / f'{host.name}.json'
            profile.write_text(json.dumps({
                'profiles': [{
                    'id': 'fixture',
                    'connected': True,
                    'operator': f'{host.name} operator',
                    'account': f'{host.name} account',
                    'endpoint': f'http://127.0.0.1:{45101 + index}/v1',
                    'api_key_env': env_name,
                }],
                'routes': [{
                    'alias': 'local-chat',
                    'profile': 'fixture',
                    'model': 'openai/local-chat',
                }],
            }), encoding='utf-8')
            profile.chmod(0o600)
            profiles[host.name] = profile

        provider_ids = {}
        wrapper_ids = {}
        for host in (self.host1, self.host2):
            result = setup_service.provision_inputs(
                host.home, self.gateway, profiles[host.name], apply=True)
            self.assertEqual(result['status'], 'applied')
            provider = setup_service.profile_path(host.home)
            wrapper = setup_service.wrapper_path(host.home)
            self.assertEqual(provider.read_bytes(), profiles[host.name].read_bytes())
            wrapper_text = wrapper.read_text(encoding='utf-8')
            self.assertIn(env_names[host.name], wrapper_text)
            for other in (self.host1, self.host2):
                if other is not host:
                    self.assertNotIn(env_names[other.name], wrapper_text)
            self.assertEqual(stat.S_IMODE(provider.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(wrapper.stat().st_mode), 0o700)
            provider_ids[host.name] = self.file_identity(provider)
            wrapper_ids[host.name] = self.file_identity(wrapper)
            repeated = setup_service.provision_inputs(
                host.home, self.gateway, profiles[host.name], apply=True)
            self.assertEqual(repeated['status'], 'applied')
            self.assertEqual(
                repeated['message'], 'Private service inputs already provisioned.')
            self.assertEqual(
                self.file_identity(provider), provider_ids[host.name])
            self.assertEqual(
                self.file_identity(wrapper), wrapper_ids[host.name])

        for host in (self.host1, self.host2):
            managed_jobs.manage(host.home, stage_v1, 'apply')
            message = setup_service.activate(host.home, host.launchctl, apply=True)
            self.assertIn('registrations loaded', message)
            self.assert_registered(host)
        for host in (self.host1, self.host2):
            message = service_lifecycle.manage(
                host.home, host.launchctl, 'upgrade',
                apply=True, stage=stage_v2,
            )
            self.assertIn(
                'upgraded; registrations loaded; previous generation retained.', message)
            self.assert_stage_applied(host, stage_v2, artifacts=artifacts_v2)
            self.assertEqual(
                self.file_identity(setup_service.profile_path(host.home)),
                provider_ids[host.name],
            )
            self.assertEqual(
                self.file_identity(setup_service.wrapper_path(host.home)),
                wrapper_ids[host.name],
            )
            self.assert_preserved(host, baselines[host.name])

        with self.assertRaisesRegex(
                setup_service.ServiceError,
                'Managed LaunchAgent files are still provisioned'):
            setup_service.rollback_inputs(self.host1.home, apply=True)
        self.assertTrue(setup_service.profile_path(self.host1.home).is_file())
        self.assert_preserved(self.host1, baselines[self.host1.name])

        wrapper = setup_service.wrapper_path(self.host2.home)
        wrapper.write_bytes(wrapper.read_bytes() + b'\n# synthetic drift\n')
        self.assertEqual(
            setup_service.inspect_inputs(self.host2.home)['status'], 'drift')
        calls = list(self.host2.launchctl.calls)
        with self.assertRaisesRegex(setup_service.ServiceError, '[Pp]rivate launchd inputs'):
            setup_service.activate(
                self.host2.home, self.host2.launchctl, apply=True)
        self.assertEqual(self.host2.launchctl.calls, calls)
        self.assertTrue(setup_service.profile_path(self.host2.home).is_file())
        self.assert_preserved(self.host2, baselines[self.host2.name])

    def test_local_only_update_remains_available(self):
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        artifacts_v2 = {
            ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o600),
            ARTIFACT_EXTRA: (b'{"extra":true}\n', 0o600),
        }
        stage_v1 = self.make_stage('release-v1', 'v1', artifacts=artifacts_v1)
        stage_v2 = self.make_stage('release-v2', 'v2', artifacts=artifacts_v2)
        host = self.host1

        before = self.tree_snapshot(host.home)
        self.assertIn('Would provision:', managed_jobs.manage(host.home, stage_v1, 'preview'))
        self.assertEqual(self.tree_snapshot(host.home), before)
        managed_jobs.manage(host.home, stage_v1, 'apply')
        target = host.home / 'Library/LaunchAgents'
        inodes = {name: (target / name).stat().st_ino for name in NAMES}
        repeated = managed_jobs.manage(host.home, stage_v1, 'apply')
        self.assertEqual(repeated, 'All jobs already provisioned.')
        self.assertEqual(
            {name: (target / name).stat().st_ino for name in NAMES}, inodes)

        message = service_lifecycle.manage(host.home, host.launchctl, apply=True)
        self.assertIn('registrations loaded', message)
        self.assert_registered(host)
        preview = service_lifecycle.manage(
            host.home, host.launchctl, 'upgrade', stage=stage_v2)
        self.assertIn('Would upgrade', preview)
        message = service_lifecycle.manage(
            host.home, host.launchctl, 'upgrade', apply=True, stage=stage_v2)
        self.assertIn(
            'upgraded; registrations loaded; previous generation retained.', message)
        self.assert_stage_applied(host, stage_v2, artifacts=artifacts_v2)
        message = service_lifecycle.manage(
            host.home, host.launchctl, 'downgrade', apply=True)
        self.assertIn(
            'downgraded; registrations loaded; previous generation restored.', message)
        self.assert_stage_applied(host, stage_v1, artifacts=artifacts_v1)
        self.assertFalse((host.home / ARTIFACT_EXTRA).exists())
        self.assert_registered(host)

        message = service_lifecycle.manage(
            host.home, host.launchctl, 'uninstall', apply=True)
        self.assertIn('Uninstalled managed LaunchAgents', message)
        self.assertEqual(host.launchctl.loaded_paths, set())
        for name in NAMES:
            self.assertFalse((target / name).exists())
        self.assertFalse((host.home / ARTIFACT_CONFIG).exists())
        self.assertTrue((target / managed_jobs.BACKUP / 'backup.json').is_file())
        mutations = list(host.launchctl.mutations())
        repeated = service_lifecycle.manage(
            host.home, host.launchctl, 'uninstall', apply=True)
        self.assertIn('already uninstalled', repeated)
        self.assertEqual(host.launchctl.mutations(), mutations)


    def run_cli(self, arguments):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = update_journal.main(arguments)
        result = json.loads(stdout.getvalue()) if stdout.getvalue().strip() else None
        return code, result, stderr.getvalue()

    def test_cli_plan_status_preview_apply_resume_rollback_failure_and_drift(self):
        host = self.host1
        self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host)
        plan = self.make_linux_plan('cli-deployment', host, stage)
        directory = self.make_deployment('cli-deployment')
        plan_file = self.root / 'cli-plan.json'
        plan_file.write_text(json.dumps(plan), encoding='utf-8')
        runtimes_file = self.root / 'cli-runtimes.json'
        runtimes_file.write_text(json.dumps({
            host.name: {
                'kind': 'linux_services',
                'home': str(host.home),
                'stage': str(stage),
                'placement': linux_placement(),
                'check_local': True,
            },
        }), encoding='utf-8')

        code, result, stderr = self.run_cli([
            'plan', '--deployment', str(directory), '--plan', str(plan_file)])
        self.assertEqual((code, stderr), (0, ''))
        self.assertEqual(result['plan'], update_journal.plan_id(plan))
        code, result, _ = self.run_cli(['status', '--deployment', str(directory)])
        self.assertEqual(code, 0)
        self.assertIsNone(result['journal'])

        manager = LinuxFakeManager()
        with mock.patch.object(
                update_journal, '_systemd_manager',
                side_effect=lambda host_name: manager), \
                mock.patch.object(
                    linux_services, '_default_credential_check',
                    side_effect=lambda reference: True):
            code, result, _ = self.run_cli([
                'preview', '--deployment', str(directory),
                '--runtimes', str(runtimes_file)])
            self.assertEqual((code, result['status']), (0, 'preview'))
            self.assertEqual(manager.mutations(), [])
            self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

            manager.fail_start.add(LINUX_UNITS[1])
            code, result, stderr = self.run_cli([
                'apply', '--deployment', str(directory),
                '--runtimes', str(runtimes_file)])
            self.assertEqual(code, 1)
            error = json.loads(stderr)
            self.assertEqual(error['failure']['operation'], 'activate')
            self.assertIn('failed to start', error['message'])

            code, result, _ = self.run_cli(['status', '--deployment', str(directory)])
            self.assertEqual((code, result['journal']['phase']), (0, 'failed'))
            journal = (directory / update_journal.JOURNAL_NAME).read_bytes()
            code, result, _ = self.run_cli([
                'resume', '--deployment', str(directory),
                '--runtimes', str(runtimes_file)])
            self.assertEqual((code, result['status']), (0, 'preview'))
            self.assertEqual(
                (directory / update_journal.JOURNAL_NAME).read_bytes(), journal)

            manager.fail_start.clear()
            code, result, _ = self.run_cli([
                'resume', '--apply', '--deployment', str(directory),
                '--runtimes', str(runtimes_file)])
            self.assertEqual((code, result['status']), (0, 'resumed'))
            code, result, _ = self.run_cli(['status', '--deployment', str(directory)])
            self.assertEqual(result['journal']['phase'], 'completed')

            live = host.home / '.config/systemd/user' / LINUX_UNITS[0]
            original = live.read_bytes()
            live.write_bytes(original + b'# drift\n')
            live.chmod(0o600)
            code, result, stderr = self.run_cli([
                'apply', '--deployment', str(directory),
                '--runtimes', str(runtimes_file)])
            self.assertEqual(code, 1)
            self.assertIn('drift', stderr)
            live.write_bytes(original)
            live.chmod(0o600)

            mutations = list(manager.mutations())
            code, result, _ = self.run_cli([
                'rollback', '--deployment', str(directory),
                '--runtimes', str(runtimes_file)])
            self.assertEqual((code, result['status']), (0, 'preview'))
            self.assertEqual(manager.mutations(), mutations)
            code, result, _ = self.run_cli([
                'rollback', '--apply', '--deployment', str(directory),
                '--runtimes', str(runtimes_file)])
            self.assertEqual((code, result['status']), (0, 'rolled-back'))

        bad = {'kind': 'linux_services', 'home': str(host.home), 'stage': str(stage),
               'placement': linux_placement(), 'manager': '/tmp/evil'}
        runtimes_file.write_text(json.dumps({host.name: bad}), encoding='utf-8')
        code, _, stderr = self.run_cli([
            'preview', '--deployment', str(directory),
            '--runtimes', str(runtimes_file)])
        self.assertEqual(code, 1)
        self.assertIn('unsupported runtime field', stderr)
        original_bad = json.dumps({host.name: bad})
        runtimes_file.write_text(
            original_bad.replace(
                '"manager": "/tmp/evil"', '"manager": "/tmp/evil", "manager": "x"'),
            encoding='utf-8')
        code, _, stderr = self.run_cli([
            'preview', '--deployment', str(directory),
            '--runtimes', str(runtimes_file)])
        self.assertEqual(code, 1)
        self.assertIn('duplicate keys', stderr)

    def test_cli_runtime_rejects_foreign_local_host_identity(self):
        host = self.host1
        runtimes_file = self.root / 'identity-runtimes.json'
        runtimes_file.write_text(json.dumps({
            'host-one': {'home': str(host.home), 'stage': str(self.root / 'stage')},
        }), encoding='utf-8')
        foreign = update_journal.build_plan('identity-deployment', {
            'host-one': {
                'domain': f'gui/{os.getuid() + 1}',
                'components': {'managed_jobs': {
                    'previous': 'v1', 'desired': 'v2', 'integrity': 'b' * 64,
                }},
            },
        })
        with self.assertRaisesRegex(update_journal.UpdateJournalError, 'host identity'):
            update_journal.load_cli_runtimes(runtimes_file, foreign)
        local = update_journal.build_plan('identity-deployment', {
            'host-one': {
                'domain': f'gui/{os.getuid()}',
                'components': {'managed_jobs': {
                    'previous': 'v1', 'desired': 'v2', 'integrity': 'b' * 64,
                }},
            },
        })
        runtimes = update_journal.load_cli_runtimes(runtimes_file, local)
        self.assertEqual(runtimes['host-one']['launchctl'].domain, f'gui/{os.getuid()}')

    def test_release_plan_revision_validation_and_immutable_storage(self):
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        artifacts_v2 = {ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o700)}
        stage_v1 = self.make_stage('release-v1', 'v1', artifacts=artifacts_v1)
        stage_v2 = self.make_stage('release-v2', 'v2', artifacts=artifacts_v2)
        stage_v2_copy = self.make_stage('release-v2-copy', 'v2', artifacts=artifacts_v2)

        integrity = update_journal.stage_integrity(stage_v2, "v2")
        self.assertRegex(integrity, r'^[0-9a-f]{64}$')
        self.assertEqual(integrity, update_journal.stage_integrity(stage_v2_copy, "v2"))
        self.assertNotEqual(integrity, update_journal.stage_integrity(stage_v1, "v1"))

        plan = self.make_journal_plan('deployment-one', stage_v2)
        self.assertEqual(plan, self.make_journal_plan('deployment-one', stage_v2))
        self.assertEqual(
            plan['revision'],
            update_journal.resolve_revision({
                'managed_jobs': {'desired': 'v2', 'integrity': integrity},
            }),
        )
        other_previous = self.make_journal_plan(
            'deployment-one', stage_v2, previous='v0')
        self.assertEqual(plan['revision'], other_previous['revision'])
        self.assertNotEqual(
            update_journal.plan_id(plan), update_journal.plan_id(other_previous))

        inconsistent = self.make_journal_plan('deployment-one', stage_v2)
        inconsistent['hosts']['host-two']['components']['managed_jobs']['desired'] = 'v3'
        with self.assertRaisesRegex(ValueError, 'hosts disagree'):
            update_journal.validate_plan(inconsistent)
        tampered = self.make_journal_plan('deployment-one', stage_v2)
        tampered['revision'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'revision does not match'):
            update_journal.validate_plan(tampered)

        directory = self.make_deployment()
        plan_id = self.write_plan(directory, plan)
        self.assertEqual(update_journal.read_plan(directory), plan)
        self.assertEqual(update_journal.write_plan(directory, plan), plan_id)
        different = self.make_journal_plan(
            'deployment-one', stage_v2, desired='v3')
        with self.assertRaisesRegex(ValueError, 'immutable'):
            update_journal.write_plan(directory, different)
        self.assertEqual(update_journal.status(directory)['phase'], 'absent')

    def test_update_journal_preview_apply_repeat_noop_and_preserve_state(self):
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        artifacts_v2 = {
            ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o700),
            ARTIFACT_EXTRA: (b'{"extra":true}\n', 0o600),
        }
        stage_v1 = self.make_stage('release-v1', 'v1', artifacts=artifacts_v1)
        stage_v2 = self.make_stage('release-v2', 'v2', artifacts=artifacts_v2)
        gateway = self.make_provision_runtime_gateway('journal')
        baselines = {}
        provider_ids = {}
        wrapper_ids = {}
        for index, host in enumerate((self.host1, self.host2)):
            baselines[host.name] = self.seed_user_state(host)
            profile = self.profiles / f'{host.name}.json'
            profile.write_text(json.dumps({
                'profiles': [{
                    'id': 'fixture',
                    'connected': True,
                    'operator': f'{host.name} operator',
                    'account': f'{host.name} account',
                    'endpoint': f'http://127.0.0.1:{45201 + index}/v1',
                    'api_key_env': f'JOURNAL_PROVIDER_KEY_{index + 1}',
                }],
                'routes': [{
                    'alias': 'local-chat',
                    'profile': 'fixture',
                    'model': 'openai/local-chat',
                }],
            }), encoding='utf-8')
            profile.chmod(0o600)
            result = setup_service.provision_inputs(
                host.home, gateway, profile, apply=True)
            self.assertEqual(result['status'], 'applied')
            provider_ids[host.name] = self.file_identity(
                setup_service.profile_path(host.home))
            wrapper_ids[host.name] = self.file_identity(
                setup_service.wrapper_path(host.home))
            self.apply_and_activate(host, stage_v1)

        directory = self.make_deployment()
        self.write_plan(directory, self.make_journal_plan('deployment-one', stage_v2))
        runtimes = self.journal_runtimes(stage_v2)

        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        mutations = {
            host.name: list(host.launchctl.mutations())
            for host in (self.host1, self.host2)
        }
        preview = update_journal.preview(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(set(preview['hosts']), {'host-one', 'host-two'})
        self.assertIn('Would update hosts', preview['message'])
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])
            self.assertEqual(host.launchctl.mutations(), mutations[host.name])
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

        result = update_journal.apply(directory, runtimes)
        self.assertEqual(result['status'], 'applied')
        for host in (self.host1, self.host2):
            self.assert_stage_applied(host, stage_v2, artifacts=artifacts_v2)
            self.assert_registered(host)
            self.assertEqual(
                service_lifecycle.inspect_lifecycle(
                    host.home, host.launchctl.domain),
                {'status': 'valid', 'active': True, 'pending': []},
            )
            target = host.home / 'Library/LaunchAgents'
            self.assertTrue(
                (target / managed_jobs.BACKUP / managed_jobs.PREVIOUS / 'jobs').is_dir())
            self.assertEqual(
                self.file_identity(setup_service.profile_path(host.home)),
                provider_ids[host.name])
            self.assertEqual(
                self.file_identity(setup_service.wrapper_path(host.home)),
                wrapper_ids[host.name])
            self.assert_preserved(host, baselines[host.name])

        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'completed')
        self.assertIsNone(summary['failure'])
        self.assertEqual(
            {name: entry['status'] for name, entry in summary['hosts'].items()},
            {'host-one': 'switched', 'host-two': 'switched'},
        )

        journal_path = directory / update_journal.JOURNAL_NAME
        journal_bytes = journal_path.read_bytes()
        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        mutations = {
            host.name: list(host.launchctl.mutations())
            for host in (self.host1, self.host2)
        }
        repeated = update_journal.apply(directory, runtimes)
        self.assertEqual(repeated['status'], 'noop')
        self.assertIn('no changes', repeated['message'])
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])
            self.assertEqual(host.launchctl.mutations(), mutations[host.name])

    def test_update_journal_interruption_failure_result_and_rollback(self):
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        artifacts_v2 = {
            ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o600),
            ARTIFACT_EXTRA: (b'{"extra":true}\n', 0o600),
        }
        stage_v1 = self.make_stage('release-v1', 'v1', artifacts=artifacts_v1)
        stage_v2 = self.make_stage('release-v2', 'v2', artifacts=artifacts_v2)
        baselines = {}
        for host in (self.host1, self.host2):
            baselines[host.name] = self.seed_user_state(host)
            self.apply_and_activate(host, stage_v1)
        directory = self.make_deployment()
        self.write_plan(directory, self.make_journal_plan('deployment-one', stage_v2))
        runtimes = self.journal_runtimes(stage_v2)

        self.host2.launchctl.failures.add(('bootstrap', LABELS[0]))
        with self.assertRaisesRegex(
                update_journal.UpdateJournalError,
                'host-two.*launchctl bootstrap failed') as caught:
            update_journal.apply(directory, runtimes)
        failure = caught.exception.failure
        self.assertEqual(failure, {
            'host': 'host-two',
            'component': 'managed_jobs',
            'operation': 'upgrade',
            'message': failure['message'],
        })
        self.assertIn('launchctl bootstrap failed', failure['message'])
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'failed')
        self.assertEqual(summary['failure'], failure)

        self.assert_stage_applied(self.host1, stage_v2, artifacts=artifacts_v2)
        self.assert_registered(self.host1)
        self.assertEqual(self.host2.launchctl.loaded_paths, set())
        self.assertEqual(
            service_lifecycle.inspect_lifecycle(
                self.host2.home, self.host2.launchctl.domain),
            {'status': 'interrupted', 'active': True, 'pending': list(NAMES)},
        )
        self.assertEqual(
            managed_jobs.inspect_batch(self.host2.home)['status'], 'interrupted')

        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        mutations = {
            host.name: list(host.launchctl.mutations())
            for host in (self.host1, self.host2)
        }
        with self.assertRaisesRegex(
                update_journal.UpdateJournalError, 'unfinished state'):
            update_journal.apply(directory, runtimes)
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])
            self.assertEqual(host.launchctl.mutations(), mutations[host.name])

        journal_path = directory / update_journal.JOURNAL_NAME
        journal_bytes = journal_path.read_bytes()
        preview = update_journal.rollback(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['hosts'], {
            'host-one': 'downgrade', 'host-two': 'recover',
        })
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])
            self.assertEqual(host.launchctl.mutations(), mutations[host.name])
        self.assertEqual(journal_path.read_bytes(), journal_bytes)

        self.host2.launchctl.failures.clear()
        result = update_journal.rollback(directory, runtimes, apply=True)
        self.assertEqual(result['status'], 'rolled-back')
        self.assertEqual(result['failure'], failure)
        for host in (self.host1, self.host2):
            self.assert_stage_applied(host, stage_v1, artifacts=artifacts_v1)
            self.assert_registered(host)
            self.assertFalse((host.home / ARTIFACT_EXTRA).exists())
            self.assertEqual(
                service_lifecycle.inspect_lifecycle(
                    host.home, host.launchctl.domain),
                {'status': 'valid', 'active': True, 'pending': []},
            )
            self.assert_preserved(host, baselines[host.name])
            target = host.home / 'Library/LaunchAgents'
            self.assertFalse(
                (target / managed_jobs.BACKUP / managed_jobs.PREVIOUS).exists())
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'rolled-back')
        self.assertEqual(summary['failure'], failure)

    def test_update_journal_resume_compares_state_and_completes(self):
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        artifacts_v2 = {
            ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o600),
            ARTIFACT_EXTRA: (b'{"extra":true}\n', 0o600),
        }
        stage_v1 = self.make_stage('release-v1', 'v1', artifacts=artifacts_v1)
        stage_v2 = self.make_stage('release-v2', 'v2', artifacts=artifacts_v2)
        for host in (self.host1, self.host2):
            self.apply_and_activate(host, stage_v1)
        directory = self.make_deployment()
        self.write_plan(directory, self.make_journal_plan('deployment-one', stage_v2))
        runtimes = self.journal_runtimes(stage_v2)

        self.host2.launchctl.failures.add(('bootstrap', LABELS[0]))
        with self.assertRaises(update_journal.UpdateJournalError):
            update_journal.apply(directory, runtimes)
        self.host2.launchctl.failures.clear()
        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        mutations = {
            host.name: list(host.launchctl.mutations())
            for host in (self.host1, self.host2)
        }
        preview = update_journal.resume(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['hosts'], {
            'host-one': 'complete', 'host-two': 'recover-upgrade',
        })
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])
            self.assertEqual(host.launchctl.mutations(), mutations[host.name])

        result = update_journal.resume(directory, runtimes, apply=True)
        self.assertEqual(result['status'], 'resumed')
        for host in (self.host1, self.host2):
            self.assert_stage_applied(host, stage_v2, artifacts=artifacts_v2)
            self.assert_registered(host)
            self.assertEqual(
                service_lifecycle.inspect_lifecycle(
                    host.home, host.launchctl.domain),
                {'status': 'valid', 'active': True, 'pending': []},
            )
            target = host.home / 'Library/LaunchAgents'
            self.assertTrue(
                (target / managed_jobs.BACKUP / managed_jobs.PREVIOUS / 'jobs').is_dir())
        self.assertEqual(self.tree_snapshot(self.host1.home), before['host-one'])
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'completed')
        self.assertIsNone(summary['failure'])

    def test_update_journal_refuses_writers_incompatible_plan_and_drift(self):
        stage_v1 = self.make_stage('release-v1', 'v1')
        stage_v2 = self.make_stage('release-v2', 'v2')
        for host in (self.host1, self.host2):
            self.apply_and_activate(host, stage_v1)
        directory = self.make_deployment()
        plan = self.make_journal_plan('deployment-one', stage_v2)
        self.write_plan(directory, plan)
        runtimes = self.journal_runtimes(stage_v2)

        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        lock_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(OSError):
                update_journal.preview(directory, runtimes)
            with self.assertRaises(OSError):
                update_journal.apply(directory, runtimes)
        finally:
            os.close(lock_fd)
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

        bad_runtimes = self.journal_runtimes(stage_v2)
        bad_runtimes['host-two'] = {
            'home': self.host2.home,
            'launchctl': FakeLaunchctl('gui/incompatible'),
            'stage': stage_v2,
        }
        with self.assertRaisesRegex(
                update_journal.UpdateJournalError, 'domain differs'):
            update_journal.preview(directory, bad_runtimes)

        job_path = stage_v2 / NAMES[0]
        original_job = job_path.read_bytes()
        job_path.write_bytes(original_job + b'\n')
        job_path.chmod(0o600)
        try:
            with self.assertRaisesRegex(ValueError, 'staged file differs'):
                update_journal.preview(directory, runtimes)
        finally:
            job_path.write_bytes(original_job)
            job_path.chmod(0o600)
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

        live = self.host1.home / 'Library/LaunchAgents' / NAMES[0]
        original_live = live.read_bytes()
        live.write_bytes(original_live + b'\n')
        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        try:
            with self.assertRaisesRegex(ValueError, 'not applied and verified'):
                update_journal.preview(directory, runtimes)
            for host in (self.host1, self.host2):
                self.assertEqual(self.tree_snapshot(host.home), before[host.name])
            self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())
        finally:
            live.write_bytes(original_live)

        result = update_journal.apply(directory, runtimes)
        self.assertEqual(result['status'], 'applied')
        alternate = self.make_journal_plan(
            'deployment-one', stage_v2, previous='v0')
        plan_path = directory / update_journal.PLAN_NAME
        plan_path.write_text(
            json.dumps(alternate, sort_keys=True) + '\n', encoding='ascii')
        plan_path.chmod(0o600)
        before = {
            host.name: self.tree_snapshot(host.home)
            for host in (self.host1, self.host2)
        }
        mutations = {
            host.name: list(host.launchctl.mutations())
            for host in (self.host1, self.host2)
        }
        with self.assertRaisesRegex(
                update_journal.UpdateJournalError, 'another release plan'):
            update_journal.apply(directory, runtimes)
        for host in (self.host1, self.host2):
            self.assertEqual(self.tree_snapshot(host.home), before[host.name])
            self.assertEqual(host.launchctl.mutations(), mutations[host.name])

    def test_linux_journal_refuses_unadopted_client_config(self):
        host = self.host1
        self.seed_linux_user_state(host)
        before = self.tree_snapshot(host.home)
        placement = linux_placement()
        del placement['services']['client']['adopt']
        refused_stage = self.root / 'unadopted-stage'
        report = linux_services.stage(
            placement, host.home, refused_stage,
            credential_check=lambda reference: True)
        self.assertTrue(report['blocked'])
        self.assertIn('unmanaged_adoption', report['conflict_codes'])
        self.assertFalse(refused_stage.exists())
        self.assertFalse(refused_stage.with_suffix('.ownership.json').exists())

        stage = self.make_linux_stage(host)
        manager = LinuxFakeManager()
        directory = self.make_deployment('linux-unadopted')
        self.write_plan(
            directory, self.make_linux_plan('linux-unadopted', host, stage))
        runtime = self.linux_runtime(host, stage, manager)
        runtime['placement'] = placement
        with self.assertRaisesRegex(
                update_journal.UpdateJournalError, 'Linux placement plan is blocked'):
            update_journal.apply(directory, {host.name: runtime})
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())
        self.assertEqual(manager.mutations(), [])
        self.assertEqual(self.tree_snapshot(host.home), before)

    def test_linux_journal_preview_apply_noop_and_uninstall_rollback(self):
        host = self.host1
        baseline = self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host)
        manager = LinuxFakeManager()
        directory = self.make_deployment('linux-deployment')
        self.write_plan(
            directory, self.make_linux_plan('linux-one', host, stage))
        runtimes = {host.name: self.linux_runtime(host, stage, manager)}

        before = self.tree_snapshot(host.home)
        preview = update_journal.preview(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertIn('Would update hosts', preview['message'])
        self.assertEqual(preview['hosts'][host.name]['status'], 'ready')
        self.assertFalse(preview['hosts'][host.name]['blocked'])
        self.assertEqual(self.tree_snapshot(host.home), before)
        self.assertEqual(manager.mutations(), [])
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

        applied = update_journal.apply(directory, runtimes)
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual(applied['hosts'], {host.name: 'upgraded'})
        user_dir = host.home / '.config' / 'systemd' / 'user'
        for name in LINUX_UNITS:
            live = user_dir / name
            self.assertEqual(
                live.read_bytes(), (stage / name).read_bytes())
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
            self.assertEqual(manager.state(name), 'active')
        managed = user_dir / linux_services.MANAGED_DIRECTORY
        self.assertTrue((managed / 'manifest.json').is_file())
        self.assert_preserved(host, baseline)
        journal_path = directory / update_journal.JOURNAL_NAME
        journal = json.loads(journal_path.read_text(encoding='ascii'))
        self.assertEqual(
            set(journal['hosts'][host.name]['before']), {'linux', 'files'})
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'completed')
        self.assertEqual(summary['hosts'][host.name]['status'], 'switched')
        self.assertIsNone(summary['failure'])

        journal_bytes = journal_path.read_bytes()
        home_after = self.tree_snapshot(host.home)
        mutations = list(manager.mutations())
        repeated = update_journal.apply(directory, runtimes)
        self.assertEqual(repeated['status'], 'noop')
        self.assertIn('no changes', repeated['message'])
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        self.assertEqual(self.tree_snapshot(host.home), home_after)
        self.assertEqual(manager.mutations(), mutations)

        live = user_dir / LINUX_UNITS[0]
        original = live.read_bytes()
        live.write_bytes(original + b'\n')
        live.chmod(0o600)
        try:
            with self.assertRaisesRegex(
                    update_journal.UpdateJournalError,
                    'live drift after completed release'):
                update_journal.apply(directory, runtimes)
        finally:
            live.write_bytes(original)
            live.chmod(0o600)
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        self.assertEqual(self.tree_snapshot(host.home), home_after)

        mutations = list(manager.mutations())
        rollback_preview = update_journal.rollback(directory, runtimes)
        self.assertEqual(rollback_preview['status'], 'preview')
        self.assertEqual(rollback_preview['hosts'], {host.name: 'uninstall'})
        self.assertEqual(self.tree_snapshot(host.home), home_after)
        self.assertEqual(manager.mutations(), mutations)
        self.assertEqual(journal_path.read_bytes(), journal_bytes)

        rolled = update_journal.rollback(directory, runtimes, apply=True)
        self.assertEqual(rolled['status'], 'rolled-back')
        self.assertEqual(rolled['hosts'], {host.name: 'uninstall'})
        self.assertIsNone(rolled['failure'])
        for name in LINUX_UNITS:
            self.assertFalse((user_dir / name).exists())
            self.assertEqual(manager.state(name), 'inactive')
        self.assertTrue((managed / 'manifest.json').is_file())
        state = json.loads(
            (managed / 'state.json').read_text(encoding='ascii'))
        self.assertEqual(state['phase'], 'rolled-back')
        self.assert_preserved(host, baseline)
        self.assert_linux_home_restored(host, before)
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'rolled-back')
        self.assertIsNone(summary['failure'])

        rollback_bytes = journal_path.read_bytes()
        rollback_tree = self.tree_snapshot(host.home)
        mutations = list(manager.mutations())
        repeated = update_journal.rollback(directory, runtimes)
        self.assertEqual(repeated['status'], 'noop')
        self.assertIn('no changes', repeated['message'])
        self.assertEqual(journal_path.read_bytes(), rollback_bytes)
        self.assertEqual(self.tree_snapshot(host.home), rollback_tree)
        self.assertEqual(manager.mutations(), mutations)
        with self.assertRaisesRegex(
                update_journal.UpdateJournalError, 'rolled back'):
            update_journal.apply(directory, runtimes)

    def test_linux_journal_activation_failure_resume_retries_activation(self):
        host = self.host1
        baseline = self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host)
        manager = LinuxFakeManager()
        directory = self.make_deployment('linux-retry')
        self.write_plan(
            directory, self.make_linux_plan('linux-retry-one', host, stage))
        runtimes = {host.name: self.linux_runtime(host, stage, manager)}

        failed_unit = LINUX_UNITS[1]
        manager.fail_start.add(failed_unit)
        with self.assertRaisesRegex(
                update_journal.UpdateJournalError,
                'failed to start opencode-stack-litellm.service') as caught:
            update_journal.apply(directory, runtimes)
        failure = caught.exception.failure
        self.assertEqual(failure['host'], host.name)
        self.assertEqual(failure['component'], 'linux_services')
        self.assertEqual(failure['operation'], 'activate')
        self.assertIn('restored prior registrations', failure['message'])
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'failed')
        self.assertEqual(summary['failure'], failure)
        self.assertEqual(summary['hosts'][host.name]['status'], 'failed')
        user_dir = host.home / '.config' / 'systemd' / 'user'
        for name in LINUX_UNITS:
            self.assertTrue((user_dir / name).is_file())
            self.assertEqual(manager.state(name), 'inactive')
        self.assert_preserved(host, baseline)

        tree = self.tree_snapshot(host.home)
        mutations = list(manager.mutations())
        preview = update_journal.resume(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['hosts'], {host.name: 'upgrade'})
        self.assertEqual(self.tree_snapshot(host.home), tree)
        self.assertEqual(manager.mutations(), mutations)

        manager.fail_start.clear()
        resumed = update_journal.resume(directory, runtimes, apply=True)
        self.assertEqual(resumed['status'], 'resumed')
        self.assertEqual(resumed['hosts'], {host.name: 'upgrade'})
        for name in LINUX_UNITS:
            self.assertEqual(manager.state(name), 'active')
            self.assertEqual(
                (user_dir / name).read_bytes(),
                (stage / name).read_bytes())
        self.assert_preserved(host, baseline)
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'completed')
        self.assertIsNone(summary['failure'])

    def test_linux_journal_interrupted_recovery_resume_completes(self):
        host = self.host1
        baseline = self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host)
        manager = LinuxFakeManager()
        directory = self.make_deployment('linux-recover')
        self.write_plan(
            directory, self.make_linux_plan('linux-recover-one', host, stage))
        runtimes = {host.name: self.linux_runtime(host, stage, manager)}

        manager.fail_start.add(LINUX_UNITS[1])
        manager.fail_stop.add(LINUX_UNITS[0])
        with self.assertRaisesRegex(
                update_journal.UpdateJournalError, 'run recover') as caught:
            update_journal.apply(directory, runtimes)
        self.assertEqual(
            caught.exception.failure['component'], 'linux_services')
        interrupted = linux_services.status(
            linux_placement(), host.home, manager=manager,
            credential_check=lambda reference: True)
        self.assertEqual(interrupted['status'], 'interrupted')
        self.assertTrue(interrupted['managed']['pending'])
        self.assertTrue(interrupted['managed']['pending'])

        tree = self.tree_snapshot(host.home)
        mutations = list(manager.mutations())
        preview = update_journal.resume(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['hosts'], {host.name: 'recover-upgrade'})
        self.assertEqual(self.tree_snapshot(host.home), tree)
        self.assertEqual(manager.mutations(), mutations)

        manager.fail_start.clear()
        manager.fail_stop.clear()
        resumed = update_journal.resume(directory, runtimes, apply=True)
        self.assertEqual(resumed['status'], 'resumed')
        self.assertEqual(resumed['hosts'], {host.name: 'recover-upgrade'})
        for name in LINUX_UNITS:
            self.assertEqual(manager.state(name), 'active')
            self.assertEqual(
                (host.home / '.config' / 'systemd' / 'user' / name).read_bytes(),
                (stage / name).read_bytes())
        self.assert_preserved(host, baseline)
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'completed')
        self.assertIsNone(summary['failure'])

    def make_fixture_ssh_lifecycle(self, stage):
        bundle = stage.parent / 'lifecycle'
        bundle.mkdir(mode=0o700)
        for name in sorted(update_journal.LINUX_LIFECYCLE_FILES):
            path = bundle / name
            path.write_text('# fixture ' + name + '\n', encoding='utf-8')
            path.chmod(0o600)
        return bundle

    def test_prepare_ssh_lifecycle_pins_fixed_module_bytes_and_refuses_overwrite(self):
        stage = self.make_linux_stage(self.host1)
        source, revision = make_git_bundle_source(self.root)
        result = update_journal.prepare_ssh_lifecycle(stage, source, revision)
        self.assertEqual(result['integrity'],
                         update_journal.stage_integrity(stage, revision, ssh_lifecycle=True))
        bundle = stage.parent / 'lifecycle'
        self.assertEqual(stat.S_IMODE(bundle.stat().st_mode), 0o700)
        for name in update_journal.LINUX_LIFECYCLE_FILES:
            self.assertEqual((bundle / name).read_bytes(), (source / name).read_bytes())
            self.assertEqual(stat.S_IMODE((bundle / name).stat().st_mode), 0o600)
        with self.assertRaises(FileExistsError):
            update_journal.prepare_ssh_lifecycle(stage, source, revision)
        self.assertEqual(result['integrity'],
                         update_journal.stage_integrity(stage, revision, ssh_lifecycle=True))

    def test_prepare_ssh_lifecycle_rejects_dirty_or_unknown_commit_without_output(self):
        stage = self.make_linux_stage(self.host1)
        source, revision = make_git_bundle_source(self.root)
        for name in ("linux_services.py", "run-service.sh"):
            unit = source / name
            unit.write_bytes(unit.read_bytes() + b"\n# uncommitted tamper\n")
            with self.subTest(name=name), self.assertRaisesRegex(
                    update_journal.UpdateJournalError, "differs from requested commit"):
                update_journal.prepare_ssh_lifecycle(stage, source, revision)
            self.assertFalse((stage.parent / "lifecycle").exists())
            subprocess.run(["git", "-C", str(source), "checkout", "--", unit.name],
                           check=True, capture_output=True)
        with self.assertRaisesRegex(update_journal.UpdateJournalError, "cannot verify"):
            update_journal.prepare_ssh_lifecycle(stage, source, "a" * 40)
        self.assertFalse((stage.parent / "lifecycle").exists())

    def test_pinned_unit_port_and_launcher_are_derived_from_stage_bytes(self):
        stage = self.make_linux_stage(self.host1)
        self.make_fixture_ssh_lifecycle(stage)
        snapshot, _ = update_journal._stage_snapshot(stage)
        pinned = update_journal._with_ssh_lifecycle(stage, snapshot)
        unit = "opencode-stack-litellm.service"
        self.assertEqual(pinned["unit_ports"][unit], 4412)
        self.assertEqual(Path(pinned["unit_launchers"][unit]).name, "run-service.sh")
        before = update_journal.stage_integrity(stage, "v1", ssh_lifecycle=True)
        changed = dict(pinned, unit_ports={**pinned["unit_ports"], unit: 54412})
        self.assertNotEqual(before, update_journal._stage_bound_integrity(changed, "v1"))

    def test_ssh_lifecycle_module_set_and_payload_digests_are_exact(self):
        stage = self.make_linux_stage(self.host1)
        bundle = self.make_fixture_ssh_lifecycle(stage)
        snapshot, _ = update_journal._stage_snapshot(stage)
        snapshot = update_journal._with_ssh_lifecycle(stage, snapshot)
        snapshot['release_revision'] = 'v1'
        files = snapshot['ssh_stage_files']
        payload = {
            'count': len(files),
            'files': [{'path': name, **data} for name, data in files.items()],
            'revision': ssh_stage.payload_revision(files, 'v1'),
        }
        update_journal._verify_ssh_payload({'payload': payload}, {'stage': stage}, snapshot, 'forge')
        entry = next(item for item in payload['files'] if item['path'] == 'lifecycle/linux_services.py')
        entry['sha256'] = '0' * 64
        with self.assertRaisesRegex(update_journal.UpdateJournalError, 'differs from verified Linux stage'):
            update_journal._verify_ssh_payload({'payload': payload}, {'stage': stage}, snapshot, 'forge')
        extra = bundle / 'unexpected.py'
        extra.write_text('# unapproved\n', encoding='utf-8')
        extra.chmod(0o600)
        with self.assertRaisesRegex(update_journal.UpdateJournalError, 'approved module set'):
            update_journal.stage_integrity(stage, 'v1', ssh_lifecycle=True)

    def test_linux_ssh_plan_refuses_lifecycle_changed_after_release_approval(self):
        host = self.host1
        stage = self.make_linux_stage(host)
        bundle = self.make_fixture_ssh_lifecycle(stage)
        plan = self.make_linux_plan('linux-pinned-bundle', host, stage)
        component = plan['hosts'][host.name]['components']['linux_services']
        component['integrity'] = update_journal.stage_integrity(stage, 'v1', ssh_lifecycle=True)

        def remote_lifecycle(*args, **kwargs):
            self.fail('unexpected remote operation during stage verification')

        remote_lifecycle.requires_bundle = True
        runtime = self.linux_runtime(host, stage, LinuxFakeManager())
        runtime['ssh'] = {}
        runtime['remote_lifecycle'] = remote_lifecycle
        verified = update_journal._verify_stages(plan, {host.name: runtime})
        self.assertEqual(len(verified[host.name]['lifecycle_files']), 7)
        (bundle / 'linux_services.py').write_text('# changed after approval\n', encoding='utf-8')
        with self.assertRaisesRegex(update_journal.UpdateJournalError, 'do not bind to pinned revision'):
            update_journal._verify_stages(plan, {host.name: runtime})

    def test_linux_journal_failed_activation_can_roll_back_owned_files(self):
        host = self.host1
        baseline = self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host)
        manager = LinuxFakeManager()
        directory = self.make_deployment('linux-failed-rollback')
        self.write_plan(
            directory, self.make_linux_plan('linux-failed-one', host, stage))
        runtimes = {host.name: self.linux_runtime(host, stage, manager)}
        before = self.tree_snapshot(host.home)

        manager.fail_start.add(LINUX_UNITS[1])
        with self.assertRaises(update_journal.UpdateJournalError) as caught:
            update_journal.apply(directory, runtimes)
        failure = caught.exception.failure
        manager.fail_start.clear()
        user_dir = host.home / '.config' / 'systemd' / 'user'
        for name in LINUX_UNITS:
            self.assertTrue((user_dir / name).is_file())

        tree = self.tree_snapshot(host.home)
        mutations = list(manager.mutations())
        preview = update_journal.rollback(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['hosts'], {host.name: 'uninstall'})
        self.assertEqual(self.tree_snapshot(host.home), tree)
        self.assertEqual(manager.mutations(), mutations)

        rolled = update_journal.rollback(directory, runtimes, apply=True)
        self.assertEqual(rolled['status'], 'rolled-back')
        self.assertEqual(rolled['failure'], failure)
        for name in LINUX_UNITS:
            self.assertFalse((user_dir / name).exists())
            self.assertEqual(manager.state(name), 'inactive')
        self.assert_preserved(host, baseline)
        self.assert_linux_home_restored(host, before)
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'rolled-back')
        self.assertEqual(summary['failure'], failure)

    def test_linux_ssh_staging_refuses_unbound_local_manager_without_activation(self):
        host = self.host1
        baseline = self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host, 'linux-release-unbound-manager')
        manager = LinuxFakeManager()
        remote_root = self.root / 'remote-unbound-manager-root'
        runner = LocalHelperRunner()
        directory = self.make_deployment('linux-ssh-unbound-manager')
        self.write_plan(
            directory, self.make_linux_plan('linux-ssh-unbound-one', host, stage))
        runtime = self.linux_runtime(
            host, stage, manager, self.ssh_settings(runner, remote_root))
        before = self.tree_snapshot(host.home)

        with mock.patch.object(update_journal, '_stage_snapshot',
                               side_effect=AssertionError('stage accessed')), \
             mock.patch.object(update_journal.linux_services, 'status',
                               side_effect=AssertionError('local service accessed')):
            with self.assertRaisesRegex(
                    update_journal.UpdateJournalError, 'remote manager|host identity'):
                update_journal.apply(directory, {host.name: runtime})

        self.assertEqual(runner.operations(), [])
        self.assertEqual(manager.mutations(), [])
        self.assertEqual(self.tree_snapshot(host.home), before)
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())
        self.assertFalse(remote_root.exists())
        self.assert_preserved(host, baseline)

    def test_linux_ssh_staging_refuses_mismatched_manager_identity_without_activation(self):
        host = self.host1
        baseline = self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host, 'linux-release-mismatched-manager')
        manager = LinuxFakeManager()
        remote_root = self.root / 'remote-mismatched-manager-root'
        runner = LocalHelperRunner()
        manager.ssh_destination = 'other@forge.internal'
        manager.effective_port = 22
        manager.ssh_runner = runner
        directory = self.make_deployment('linux-ssh-mismatched-manager')
        self.write_plan(
            directory, self.make_linux_plan('linux-ssh-mismatched-one', host, stage))
        runtime = self.linux_runtime(
            host, stage, manager, self.ssh_settings(runner, remote_root))
        before = self.tree_snapshot(host.home)

        for destination, port, transport in (
            ('other@forge.internal', 22, runner),
            ('deploy@forge.internal', 2222, runner),
            ('deploy@forge.internal', 22, LocalHelperRunner()),
        ):
            manager.ssh_destination = destination
            manager.effective_port = port
            manager.ssh_runner = transport
            runtime = self.linux_runtime(
                host, stage, manager, self.ssh_settings(runner, remote_root))
            with self.subTest(destination=destination, port=port), self.assertRaisesRegex(
                    update_journal.UpdateJournalError, 'remote manager|host identity'):
                update_journal.apply(directory, {host.name: runtime})

        self.assertEqual(runner.operations(), [])
        self.assertEqual(manager.mutations(), [])
        self.assertEqual(self.tree_snapshot(host.home), before)
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())
        self.assertFalse(remote_root.exists())
        self.assert_preserved(host, baseline)

    def test_ssh_observation_failure_stops_before_service_switch(self):
        host = self.host1
        self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host, 'linux-release-observation-failure')
        manager = LinuxFakeManager()
        runner = LocalHelperRunner()
        manager.ssh_destination, manager.effective_port, manager.ssh_runner = (
            runner.destination, runner.port, runner)
        remote_root = self.root / 'remote-observation-failure'
        directory = self.make_deployment('failed-observation')
        self.write_plan(directory, self.make_linux_plan('failed-observation-one', host, stage))
        runtime = self.linux_runtime(host, stage, manager, self.ssh_settings(runner, remote_root))
        original = runner.call
        def bad_observation(operation, arguments, input_bytes=b''):
            result = original(operation, arguments, input_bytes)
            if operation == 'observe_release':
                return dict(result, root='/wrong-root')
            return result
        with mock.patch.object(runner, 'call', side_effect=bad_observation):
            with self.assertRaisesRegex(update_journal.UpdateJournalError, 'observation'):
                update_journal.apply(directory, {host.name: runtime})
        self.assertEqual(manager.mutations(), [])
        self.assertTrue(remote_root.exists())
        status = update_journal.status(directory)
        self.assertEqual(status['failure']['component'], update_journal.SSH_COMPONENT)

    def test_ssh_preflight_rejects_wrong_runner_before_transport(self):
        host = self.host1
        stage = self.make_linux_stage(host, 'linux-release-wrong-runner')
        manager = LinuxFakeManager()
        runner = LocalHelperRunner()
        runner.destination = 'other@forge.internal'
        manager.ssh_destination = 'deploy@forge.internal'
        manager.effective_port = 22
        manager.ssh_runner = runner
        remote_root = self.root / 'remote-wrong-runner'
        directory = self.make_deployment('wrong-runner-preflight')
        self.write_plan(directory, self.make_linux_plan('wrong-runner-one', host, stage))
        runtime = self.linux_runtime(host, stage, manager, self.ssh_settings(runner, remote_root))
        with self.assertRaisesRegex(update_journal.UpdateJournalError, 'runner'):
            update_journal.apply(directory, {host.name: runtime})
        self.assertEqual(runner.operations(), [])
        self.assertEqual(manager.mutations(), [])
        self.assertFalse(remote_root.exists())
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

    def test_ssh_observation_rejects_wrong_host_before_writes(self):
        host = self.host1
        self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host, 'linux-release-wrong-host')
        manager = LinuxFakeManager()
        runner = LocalHelperRunner()
        manager.ssh_destination = runner.destination
        manager.effective_port = runner.port
        manager.ssh_runner = runner
        remote_root = self.root / 'remote-wrong-host'
        settings = self.ssh_settings(runner, remote_root)
        settings['expected_hostname'] = 'wrong-host'
        directory = self.make_deployment('wrong-host-observation')
        self.write_plan(directory, self.make_linux_plan('wrong-host-one', host, stage))
        runtime = self.linux_runtime(host, stage, manager, settings)
        with self.assertRaisesRegex(update_journal.UpdateJournalError, 'hostname'):
            update_journal.apply(directory, {host.name: runtime})
        self.assertFalse(remote_root.exists())
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())
        self.assertEqual(manager.mutations(), [])

    def test_linux_journal_ssh_staging_and_completed_verification(self):
        host = self.host1
        baseline = self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host, 'linux-release-ssh')
        manager = LinuxFakeManager()
        remote_root = self.root / 'remote-stage-root'
        runner = LocalHelperRunner()
        directory = self.make_deployment('linux-ssh')
        self.write_plan(
            directory, self.make_linux_plan('linux-ssh-one', host, stage))
        manager.ssh_destination = 'deploy@forge.internal'
        manager.effective_port = 22
        manager.ssh_runner = runner
        runtime = self.linux_runtime(
            host, stage, manager, self.ssh_settings(runner, remote_root))
        runtimes = {host.name: runtime}

        before = self.tree_snapshot(host.home)
        preview = update_journal.preview(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        ssh_report = preview['ssh_staging'][host.name]
        self.assertEqual(ssh_report['status'], 'ready')
        self.assertEqual(
            ssh_report['planned_changes']['action'], 'stage')
        self.assertEqual(ssh_report['payload']['count'], 4)
        revision = ssh_report['payload']['revision']
        self.assertEqual(runner.operations(), ['inspect'])
        self.assertEqual(self.tree_snapshot(host.home), before)
        self.assertEqual(manager.mutations(), [])
        self.assertFalse(remote_root.exists())
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

        runner.calls.clear()
        applied = update_journal.apply(directory, runtimes)
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual(applied['hosts'], {host.name: 'upgraded'})
        operations = runner.operations()
        self.assertEqual(operations.count('inspect'), 3)
        self.assertEqual(operations.count('put'), 4)
        self.assertIn('prepare', operations)
        self.assertIn('commit', operations)
        self.assertEqual(operations.count('observe_release'), 2)
        self.assertEqual(operations[-1], 'observe_release')
        release = self.assert_linux_release(remote_root, stage)
        self.assertEqual(release.name, revision)
        for name in LINUX_UNITS:
            self.assertEqual(manager.state(name), 'active')
            self.assertEqual(
                (host.home / '.config' / 'systemd' / 'user' / name).read_bytes(),
                (stage / name).read_bytes())
        self.assert_preserved(host, baseline)
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'completed')
        self.assertIsNone(summary['failure'])

        journal_path = directory / update_journal.JOURNAL_NAME
        journal_bytes = journal_path.read_bytes()
        home_tree = self.tree_snapshot(host.home)
        remote_tree = self.tree_snapshot(remote_root)
        mutations = list(manager.mutations())
        runner.calls.clear()
        repeated = update_journal.apply(directory, runtimes)
        self.assertEqual(repeated['status'], 'noop')
        self.assertIn('no changes', repeated['message'])
        self.assertEqual(runner.operations(), ['inspect', 'observe_release'])
        manager.states[LINUX_UNITS[0]] = 'inactive'
        with self.assertRaisesRegex(update_journal.UpdateJournalError, 'drift'):
            update_journal.apply(directory, runtimes)
        del manager.states[LINUX_UNITS[0]]
        with self.assertRaisesRegex(update_journal.UpdateJournalError, 'drift'):
            update_journal.resume(directory, runtimes)
        manager.states[LINUX_UNITS[0]] = 'active'
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        self.assertEqual(self.tree_snapshot(host.home), home_tree)
        self.assertEqual(self.tree_snapshot(remote_root), remote_tree)
        self.assertEqual(manager.mutations(), mutations)

    def test_ssh_uncertain_activation_is_reobserved_before_resume(self):
        host = self.host1
        self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host, 'linux-uncertain')
        manager = LinuxFakeManager()
        runner = LocalHelperRunner()
        manager.ssh_destination, manager.effective_port, manager.ssh_runner = (
            runner.destination, runner.port, runner)
        directory = self.make_deployment('linux-uncertain')
        self.write_plan(directory, self.make_linux_plan('uncertain', host, stage))
        runtime = self.linux_runtime(host, stage, manager,
                                     self.ssh_settings(runner, self.root / 'remote-uncertain'))
        lifecycle = runtime['remote_lifecycle']
        original = FakeRemoteLifecycle.__call__
        def interrupted(instance, operation, **kwargs):
            result = original(instance, operation, **kwargs)
            if operation == 'activate':
                raise OSError('connection lost after activation')
            return result
        with mock.patch.object(FakeRemoteLifecycle, '__call__', interrupted):
            with self.assertRaisesRegex(update_journal.UpdateJournalError, 'connection lost'):
                update_journal.apply(directory, {host.name: runtime})
        self.assertEqual(update_journal.status(directory)['failure']['operation'], 'activate')
        self.assertEqual(lifecycle.calls.count('activate'), 1)
        unit = host.home / '.config' / 'systemd' / 'user' / LINUX_UNITS[0]
        original_unit = unit.read_bytes()
        unit.write_bytes(original_unit + b'# drift\n')
        with self.assertRaisesRegex(update_journal.UpdateJournalError, 'drift'):
            update_journal.resume(directory, {host.name: runtime}, apply=True)
        self.assertEqual(lifecycle.calls.count('activate'), 1)
        unit.write_bytes(original_unit)
        result = update_journal.resume(directory, {host.name: runtime}, apply=True)
        self.assertEqual(result['hosts'][host.name], 'complete')
        self.assertEqual(lifecycle.calls.count('activate'), 1)
        self.assertEqual(lifecycle.calls[-1], 'observe')

    def test_linux_journal_ssh_failure_is_journaled_and_resumed(self):
        host = self.host1
        baseline = self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host, 'linux-release-ssh-failure')
        manager = LinuxFakeManager()
        remote_root = self.root / 'remote-failure-root'
        runner = LocalHelperRunner()
        runner.fail_after_puts = 1
        directory = self.make_deployment('linux-ssh-failure')
        self.write_plan(
            directory, self.make_linux_plan('linux-ssh-failure-one', host, stage))
        manager.ssh_destination = 'deploy@forge.internal'
        manager.effective_port = 22
        manager.ssh_runner = runner
        runtime = self.linux_runtime(
            host, stage, manager, self.ssh_settings(runner, remote_root))
        runtimes = {host.name: runtime}
        before = self.tree_snapshot(host.home)

        with self.assertRaisesRegex(
                update_journal.UpdateJournalError,
                'Simulated SSH interruption') as caught:
            update_journal.apply(directory, runtimes)
        failure = caught.exception.failure
        self.assertEqual(failure['host'], host.name)
        self.assertEqual(failure['component'], 'ssh_stage')
        self.assertEqual(failure['operation'], 'stage')
        self.assertIn('Simulated SSH interruption', failure['message'])
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'failed')
        self.assertEqual(summary['failure'], failure)
        self.assertEqual(summary['hosts'][host.name]['status'], 'failed')
        operations = runner.operations()
        self.assertIn('prepare', operations)
        self.assertIn('put', operations)
        self.assertNotIn('commit', operations)
        self.assertEqual(self.tree_snapshot(host.home), before)
        self.assertEqual(manager.mutations(), [])
        self.assertFalse((remote_root / 'current').exists())
        self.assert_preserved(host, baseline)

        home_tree = self.tree_snapshot(host.home)
        remote_tree = self.tree_snapshot(remote_root)
        mutations = list(manager.mutations())
        preview = update_journal.resume(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['hosts'], {host.name: 'upgrade'})
        self.assertEqual(self.tree_snapshot(host.home), home_tree)
        self.assertEqual(self.tree_snapshot(remote_root), remote_tree)
        self.assertEqual(manager.mutations(), mutations)

        runner.fail_after_puts = None
        runner.calls.clear()
        resumed = update_journal.resume(directory, runtimes, apply=True)
        self.assertEqual(resumed['status'], 'resumed')
        self.assertEqual(resumed['hosts'], {host.name: 'upgrade'})
        operations = runner.operations()
        self.assertIn('commit', operations)
        self.assertEqual(operations.count('put'), 3)
        self.assert_linux_release(remote_root, stage)
        for name in LINUX_UNITS:
            self.assertEqual(manager.state(name), 'active')
            self.assertEqual(
                (host.home / '.config' / 'systemd' / 'user' / name).read_bytes(),
                (stage / name).read_bytes())
        self.assert_preserved(host, baseline)
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'completed')
        self.assertIsNone(summary['failure'])

    def test_linux_journal_ssh_post_switch_drift_is_journaled_and_rolled_back(self):
        host = self.host1
        baseline = self.seed_linux_user_state(host)
        stage = self.make_linux_stage(host, 'linux-release-ssh-verify-drift')
        manager = LinuxFakeManager()
        remote_root = self.root / 'remote-verify-root'
        runner = LocalHelperRunner()
        directory = self.make_deployment('linux-ssh-verify-drift')
        self.write_plan(
            directory,
            self.make_linux_plan('linux-ssh-verify-drift-one', host, stage))
        manager.ssh_destination = 'deploy@forge.internal'
        manager.effective_port = 22
        manager.ssh_runner = runner
        runtime = self.linux_runtime(
            host, stage, manager, self.ssh_settings(runner, remote_root))
        runtimes = {host.name: runtime}
        before = self.tree_snapshot(host.home)
        tampered = []

        def tamper(unit):
            if tampered:
                return
            releases = remote_root / 'releases'
            revision = next(path for path in releases.iterdir() if path.is_dir())
            live = revision / stage.name / LINUX_UNITS[0]
            original = live.read_bytes()
            live.write_bytes(original + b'# drift\n')
            live.chmod(0o600)
            tampered.append(unit)

        manager.on_start = tamper
        with self.assertRaisesRegex(
                update_journal.UpdateJournalError,
                'SSH staging blocked') as caught:
            update_journal.apply(directory, runtimes)
        failure = caught.exception.failure
        self.assertTrue(tampered)
        self.assertEqual(failure['host'], host.name)
        self.assertEqual(failure['component'], 'ssh_stage')
        self.assertEqual(failure['operation'], 'verify')
        self.assertIn('differs from the payload', failure['message'])
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'failed')
        self.assertEqual(summary['failure'], failure)
        self.assertEqual(summary['hosts'][host.name]['status'], 'failed')
        user_dir = host.home / '.config' / 'systemd' / 'user'
        for name in LINUX_UNITS:
            self.assertEqual(manager.state(name), 'active')
            self.assertEqual(
                (user_dir / name).read_bytes(), (stage / name).read_bytes())
        self.assert_preserved(host, baseline)

        manager.on_start = None
        mutations = list(manager.mutations())
        journal_path = directory / update_journal.JOURNAL_NAME
        journal_bytes = journal_path.read_bytes()
        preview = update_journal.rollback(directory, runtimes)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['hosts'], {host.name: 'uninstall'})
        self.assertEqual(manager.mutations(), mutations)
        self.assertEqual(journal_path.read_bytes(), journal_bytes)

        rolled = update_journal.rollback(directory, runtimes, apply=True)
        self.assertEqual(rolled['status'], 'rolled-back')
        self.assertEqual(rolled['failure'], failure)
        for name in LINUX_UNITS:
            self.assertFalse((user_dir / name).exists())
            self.assertEqual(manager.state(name), 'inactive')
        self.assert_preserved(host, baseline)
        self.assert_linux_home_restored(host, before)
        summary = update_journal.status(directory)
        self.assertEqual(summary['phase'], 'rolled-back')
        self.assertEqual(summary['failure'], failure)


if __name__ == '__main__':
    unittest.main()
