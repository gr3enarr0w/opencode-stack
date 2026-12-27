"""Regressions for the isolated fresh macOS acceptance rehearsal.

These tests run the rehearsal against disposable directories only. The harness
uses real repository LaunchAgent templates but never user state, launchctl,
Keychain, network listeners, or provider credentials.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().with_name('acceptance_mac.py')
FIXTURE_SECRET = 'acceptance-fixture-only-not-a-real-credential'


class AcceptanceMacTest(unittest.TestCase):
    def run_harness(self, root, *args):
        env = dict(os.environ, TMPDIR=str(root))
        for name in (
            'OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT',
            'XDG_CONFIG_HOME', 'OPENCODE_GATEWAY_KEY',
            'OPENCODE_TRIAL_GATEWAY_URL', 'OPENCODE_TRIAL_GATEWAY_KEY',
        ):
            env.pop(name, None)
        return subprocess.run(
            [sys.executable, '-B', str(SCRIPT), *map(str, args)],
            cwd=SCRIPT.parent.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def test_isolated_fresh_acceptance_passes_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            result = self.run_harness(root)
            transcript = result.stdout + result.stderr
            self.assertNotIn(FIXTURE_SECRET, transcript)
            self.assertNotIn(str(root), transcript)
            self.assertEqual(result.returncode, 0, transcript)
            report = json.loads(result.stdout)
            self.assertEqual(report['status'], 'passed')
            self.assertTrue(report['home_isolated'])
            self.assertEqual(report['launchagents'], 7)
            self.assertEqual(len(report['template_names']), 7)
            names = {check['name'] for check in report['checks']}
            for expected in (
                'preview-fresh', 'prepare-stage', 'apply-jobs',
                'repeat-apply-idempotent',
                'activate-refused-without-inputs', 'provision-apply',
                'wrapper-shell-syntax', 'repeat-provision-idempotent',
                'rollback-service-refused-while-jobs-applied',
                'activate-fake-launchctl', 'activate-journal-valid',
                'repeat-activate-idempotent',
                'cli-rollback-refused-while-active', 'lifecycle-rollback',
                'lifecycle-uninstall', 'rollback-service',
                'repeat-service-rollback-idempotent',
                'no-external-tools-invoked',
            ):
                self.assertIn(expected, names)
            self.assertEqual(
                [check for check in report['checks']
                 if check['status'] != 'passed'], [],
            )
            self.assertTrue(any('Keychain' in item
                                for item in report['not_covered']))
            self.assertEqual(list(root.iterdir()), [])

    def test_incomplete_gateway_fails_safely_without_leaving_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            gateway = root / 'empty-gateway'
            gateway.mkdir()
            scratch = root / 'scratch'
            scratch.mkdir()
            result = self.run_harness(scratch, '--gateway', gateway)
            transcript = result.stdout + result.stderr
            self.assertNotIn(FIXTURE_SECRET, transcript)
            self.assertNotIn(str(root), transcript)
            self.assertEqual(result.returncode, 1, transcript)
            report = json.loads(result.stdout)
            self.assertEqual(report['status'], 'failed')
            self.assertIn('seven', report['error'])
            self.assertEqual(report['checks'], [])
            self.assertEqual(list(scratch.iterdir()), [])
            self.assertEqual(list(gateway.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
