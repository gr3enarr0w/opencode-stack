"""Release checks must retain the serial command set and surface failures."""
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
import subprocess
from threading import Barrier, Lock
import unittest
from unittest.mock import patch

from opencode import cli_regressions as suite


class SignoffTests(unittest.TestCase):
    def commands(self, reverse_jobs=False, **kwargs):
        calls = []
        def record(argv, **options):
            self.assertTrue(options['check'])
            calls.append((tuple(map(str, argv)), options['timeout']))
        def reverse(jobs, env, workers):
            for argv, timeout in reversed(jobs):
                suite.subprocess.run(argv, check=True, env=env, timeout=timeout)
        parallel = patch.object(suite, 'run_parallel', side_effect=reverse) if reverse_jobs else nullcontext()
        with patch.object(suite, 'gateway_session', side_effect=lambda **kw: nullcontext({})), \
             patch.object(suite.subprocess, 'run', side_effect=record), parallel:
            suite.run(Path('/fixture/opencode'), **kwargs)
        return calls

    def test_signoff_preserves_each_scenario_and_both_service_modes(self):
        offline = self.commands()
        live = self.commands(live=True)
        self.assertEqual(Counter(self.commands(workers=2)), Counter(offline))
        self.assertEqual(Counter(self.commands(workers=2, live=True)), Counter(live))
        together = self.commands(workers=3, signoff=True, reverse_jobs=True)
        self.assertEqual(Counter(together), Counter(offline) | Counter(live))
        self.assertEqual(len(together), len(offline) + 1)
        handoff_runs = [args for args, _ in offline if args[2].endswith('test_session_handoff_integration.py')]
        self.assertEqual(len(handoff_runs), 2)
        for flag in ('--suite', '--require-interactive-fork'):
            self.assertEqual(sum(flag in args for args in handoff_runs), 1)
        # The Go affinity probe is the first independent job. Only the
        # shared-gateway bootstrap preceding it must keep serial order.
        first_job = next(i for i, (args, _) in enumerate(offline)
                         if args[2].endswith('forge/probe_go_affinity.py'))
        self.assertEqual(together[:first_job], offline[:first_job])

    def test_bounded_workers_join_and_report_failure(self):
        barrier = Barrier(2, timeout=5)
        lock = Lock()
        completed = []
        def execute(args, **kwargs):
            if args[0] in ('a', 'b'):
                barrier.wait()
            with lock:
                completed.append(args[0])
            if args[0] == 'b':
                raise subprocess.CalledProcessError(7, args)
        with patch.object(suite.subprocess, 'run', side_effect=execute):
            with self.assertRaisesRegex(RuntimeError, 'b'):
                suite.run_parallel([([name], 10) for name in 'abcd'], {}, 2)
        self.assertCountEqual(completed, 'abcd')

    def test_invalid_limit_refused_before_start(self):
        for limit in (0, 9):
            with self.assertRaises(ValueError):
                suite.run_parallel([], {}, limit)
