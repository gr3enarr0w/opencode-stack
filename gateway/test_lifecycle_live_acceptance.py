import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

import lifecycle_live_acceptance as acceptance
import managed_jobs
import service_lifecycle
from service_lifecycle import Launchctl

SCRIPT = Path(__file__).with_name('lifecycle_live_acceptance.py')
FAKE_LAUNCHCTL = '''\
    import json
    from pathlib import Path
    import sys

    root = Path(sys.argv[1])
    command, *args = sys.argv[2:]
    with (root / 'calls').open('a') as log:
        print(json.dumps([command, *args]), file=log)
    state = root / 'loaded.json'
    jobs = json.loads(state.read_text())
    if command == 'print':
        label = args[0].split('/')[-1]
        if label not in jobs:
            print('Bad request.', file=sys.stderr)
            print(f'Could not find service "{label}" in domain for user gui: {args[0].split("/")[1]}',
                  file=sys.stderr)
            sys.exit(113)
        print(f'{args[0]} = {{')
        print(f'\\tpath = {jobs[label]}')
        print('}')
    elif command == 'bootstrap':
        domain, path = args
        assert domain.startswith('gui/')
        target = Path(path)
        assert target.is_file() and target.stem not in jobs
        jobs[target.stem] = str(target)
    elif command == 'bootout':
        service = args[0]
        assert service.startswith('gui/')
        label = service.split('/')[-1]
        assert label in jobs
        del jobs[label]
    else:
        sys.exit(99)
    if command != 'print':
        state.write_text(json.dumps(jobs))
    sys.exit(0)
'''


class FakeLaunchctl:
    def __init__(self, domain):
        self.domain = domain
        self.loaded_paths = {}
        self.mutations = []

    def loaded(self, path):
        path = Path(path)
        registered = self.loaded_paths.get(path.stem)
        if registered is None:
            return False
        if registered != str(path):
            raise ValueError(f'cannot verify registered plist path for {path.stem}')
        return True

    def change(self, path, active):
        path = Path(path)
        self.mutations.append((str(path), active))
        if active:
            if path.stem in self.loaded_paths or not path.is_file():
                raise ValueError(f'cannot bootstrap {path.stem}')
            self.loaded_paths[path.stem] = str(path)
        else:
            if self.loaded_paths.get(path.stem) != str(path):
                raise ValueError(f'cannot bootout {path.stem}')
            del self.loaded_paths[path.stem]


class FailSecondBootstrap(FakeLaunchctl):
    def __init__(self, domain):
        super().__init__(domain)
        self.bootstraps = 0

    def change(self, path, active):
        if active:
            self.bootstraps += 1
            if self.bootstraps == 2:
                raise RuntimeError('fixture bootstrap failure')
        super().change(path, active)


class LifecycleLiveAcceptanceTests(unittest.TestCase):
    def test_isolated_acceptance_uses_only_generated_labels_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_parent = Path(tmp).resolve()
            launchctl = FakeLaunchctl(f'gui/{os.getuid()}')
            report = acceptance.run_acceptance(launchctl, work_parent=work_parent)

            self.assertEqual(report['status'], 'passed')
            self.assertTrue(report['temporary_root_removed'])
            self.assertEqual(list(work_parent.iterdir()), [])
            self.assertEqual(launchctl.loaded_paths, {})
            labels = report['labels']
            self.assertEqual(len(labels), 2)
            for label in labels:
                self.assertRegex(label, r'^local\.opencodestack\.acceptance-[0-9a-f]{16}-[ab]$')
                self.assertNotIn(label, {
                    'local.opencodestack.broker', 'local.opencodestack.catalog',
                    'local.opencodestack.cli-update', 'local.opencodestack.laya',
                    'local.opencodestack.litellm', 'local.opencodestack.model-discovery',
                    'local.opencodestack.postgres',
                })
            self.assertTrue(launchctl.mutations)
            for path, active in launchctl.mutations:
                self.assertIsInstance(active, bool)
                mutated = Path(path)
                self.assertTrue(mutated.is_relative_to(work_parent), path)
                self.assertEqual(mutated.parent.name, 'LaunchAgents')
                self.assertIn(mutated.stem, labels)
            checks = set(report['checks'])
            for expected in (
                'artifact_provision_and_preview',
                'activation_interruption_recovered',
                'upgrade_refuses_unmanaged_artifact',
                'upgrade_refuses_drifted_artifact',
                'upgrade_preview_read_only',
                'upgrade_interruption_journal',
                'upgrade_interruption_recovered',
                'upgrade_actual_launchctl',
                'downgrade_preview_read_only',
                'downgrade_actual_launchctl',
                'downgrade_restores_artifacts',
                'rollback_interruption_recovered',
                'uninstall_bootout_interruption_recovered',
                'uninstall_file_interruption_resumable',
                'active_upgrade_refused',
                'rollback_retains_files',
                'uninstall_retains_backup_and_fixtures',
                'opencode_state_preserved_after_uninstall',
                'archive_then_replacement_batch',
                'opencode_state_preserved_after_replacement',
            ):
                self.assertIn(expected, checks)

    def test_actual_launchctl_adapter_runs_against_fake_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_parent = Path(tmp).resolve()
            fake_root = work_parent / 'fake-launchctl'
            fake_root.mkdir()
            (fake_root / 'loaded.json').write_text('{}')
            script = fake_root / 'launchctl.py'
            script.write_text(textwrap.dedent(FAKE_LAUNCHCTL))
            launchctl = Launchctl((sys.executable, str(script), str(fake_root)), os.getuid())
            report = acceptance.run_acceptance(launchctl, work_parent=work_parent)

            self.assertEqual(report['status'], 'passed')
            self.assertFalse(any(
                path.name.startswith('opencode-stack-lifecycle-')
                for path in work_parent.iterdir()))
            self.assertEqual(json.loads((fake_root / 'loaded.json').read_text()), {})
            calls = [json.loads(line)
                     for line in (fake_root / 'calls').read_text().splitlines()]
            mutated = [call for call in calls if call[0] != 'print']
            self.assertTrue(mutated)
            for command, *args in mutated:
                if command == 'bootstrap':
                    target = Path(args[1])
                    self.assertIn(target.stem, report['labels'])
                    self.assertTrue(target.is_relative_to(work_parent))
                elif command == 'bootout':
                    label = args[0].split('/')[-1]
                    self.assertIn(label, report['labels'])
                else:
                    self.fail(f'unexpected launchctl command: {command}')

    def test_failure_boots_out_generated_jobs_and_restores_module_state(self):
        original_jobs = managed_jobs.JOBS
        original_os = service_lifecycle.os
        with tempfile.TemporaryDirectory() as tmp:
            work_parent = Path(tmp).resolve()
            launchctl = FailSecondBootstrap(f'gui/{os.getuid()}')
            with self.assertRaisesRegex(RuntimeError, 'fixture bootstrap failure'):
                acceptance.run_acceptance(launchctl, work_parent=work_parent)
            self.assertEqual(list(work_parent.iterdir()), [])
            self.assertEqual(launchctl.loaded_paths, {})
            self.assertEqual(managed_jobs.JOBS, original_jobs)
            self.assertIs(service_lifecycle.os, original_os)
            self.assertTrue(any(active for _, active in launchctl.mutations))
            self.assertTrue(any(not active for _, active in launchctl.mutations))

    def test_main_rejects_unsupported_platform_or_account(self):
        for kwargs in (
            {'platform': 'linux', 'uid': 501, 'euid': 501},
            {'platform': 'darwin', 'uid': 0, 'euid': 0},
            {'platform': 'darwin', 'uid': 501, 'euid': 502},
        ):
            with self.subTest(**kwargs):
                factory_called = []
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as raised:
                        acceptance.main([],
                                        launchctl_factory=lambda: factory_called.append(True),
                                        **kwargs)
                self.assertEqual(raised.exception.code, 2)
                self.assertEqual(factory_called, [])
                self.assertIn('requires macOS', stderr.getvalue())

    def test_main_runs_acceptance_with_factory(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_parent = Path(tmp).resolve()
            launchctl = FakeLaunchctl(f'gui/{os.getuid()}')
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                status = acceptance.main(
                    [], platform='darwin', uid=501, euid=501,
                    launchctl_factory=lambda: launchctl)
            self.assertEqual(status, 0)
            report = json.loads(stdout.getvalue())
            self.assertEqual(report['status'], 'passed')
            self.assertTrue(report['temporary_root_removed'])
            # main used its own disposable root; the injected fake still left no jobs.
            self.assertEqual(launchctl.loaded_paths, {})
            temp_root = Path(tempfile.gettempdir()).resolve()
            self.assertTrue(all(
                Path(path).is_relative_to(temp_root)
                for path, _ in launchctl.mutations))

    def test_cli_help_does_not_require_macos_launchctl(self):
        result = subprocess.run(
            [sys.executable, '-B', str(SCRIPT), '--help'],
            capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Isolated live macOS acceptance', result.stdout)


if __name__ == '__main__':
    unittest.main()
