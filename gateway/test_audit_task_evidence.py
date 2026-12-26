import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from audit_task_evidence import report


class AuditTest(unittest.TestCase):
    def test_cli_reconciles_ledger_and_preserves_unknowns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roster = [{'id': 'm'}, {'id': 'absent'}, {'id': 'x_y'}]
            evidence = {'as_of': '2026-01-01', 'intelligence_index_version': '5',
                        'intelligence': {'m': {'index': 25, 'variant': 'High', 'sample_count': 12},
                                         'x-y': {'index': 20}, 'x.y': {'index': 21}}}
            rows = [
                {'task': 'a', 'task_hash': 'owner', 'kind': 'primary', 'status': 'attempt_failed',
                 'prompt_tokens': 10, 'output_tokens': 2, 'cache_read_input_tokens': 3, 'recorded_cost_usd': 0.1},
                {'task': 'a', 'task_hash': 'owner', 'kind': 'helper', 'status': 'succeeded',
                 'prompt_tokens': 20, 'output_tokens': 4, 'cache_write_input_tokens': 5, 'recorded_cost_usd': 0.2},
                {'task': 'a', 'task_hash': 'owner', 'kind': 'primary', 'status': 'succeeded',
                 'outcome_signal': 'verified_success', 'prompt_tokens': 30, 'output_tokens': 6,
                 'recorded_cost_usd': 0.3, 'backend': 'm', 'response_time_seconds': 1.5, 'at': '2026-01-01T00:00:00Z'},
                {'task': 'b', 'task_hash': 'owner', 'kind': 'primary', 'status': 'succeeded',
                 'prompt_tokens': 40, 'recorded_cost_usd': 0.4},
                {'task': 'c', 'task_hash': 'owner', 'kind': 'primary', 'status': 'attempt_failed',
                 'outcome_signal': 'repeated_tool_failure'}]
            (root / 'roster').write_text(json.dumps(roster))
            (root / 'evidence').write_text(json.dumps(evidence))
            (root / 'attempts').write_text(''.join(json.dumps(x) + '\n' for x in rows))
            command = [sys.executable, '-B', str(Path(__file__).with_name('audit_task_evidence.py')),
                       '--roster', str(root / 'roster'), '--evidence', str(root / 'evidence'),
                       '--attempts', str(root / 'attempts'), '--output', str(root / 'out')]
            done = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            data = json.loads((root / 'out').read_text())
            totals = data['overall_totals']
            self.assertEqual(totals['prompt_tokens'], {'known_sum': 100, 'missing_count': 1})
            self.assertEqual(totals['output_tokens']['known_sum'], 12)
            self.assertEqual(totals['cache_read_input_tokens']['known_sum'], 3)
            self.assertEqual(totals['cache_write_input_tokens']['known_sum'], 5)
            self.assertEqual(totals['recorded_cost_usd']['known_sum'], 1.0)
            self.assertEqual([t['outcome'] for t in data['tasks']], ['verified_success_signal', 'unknown', 'failure_signal'])
            self.assertEqual(data['response_times'], [])
            self.assertEqual(data['ungrouped_timing_count'], 1)
            self.assertIsNone(data['recorded_usd_per_verified_task'])
            models = {m['alias']: m for m in data['benchmark']['models']}
            self.assertEqual(models['m']['benchmark_evidence']['index_version'], '5')
            self.assertEqual(models['m']['benchmark_evidence']['sample_count'], 12)
            self.assertEqual(models['x_y']['identity_match']['status'], 'ambiguous')
            self.assertEqual(models['absent']['identity_match']['status'], 'unmatched')
            self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)

    def test_cli_unmatched_outcomes_suppress_verified_task_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'roster').write_text(json.dumps([{'id': 'm'}]))
            (root / 'evidence').write_text(json.dumps({'intelligence': {'m': {'index': 25}}}))
            (root / 'attempts').write_text(json.dumps(dict(
                task='a', task_hash='owner', recorded_cost_usd=0.25, prompt_tokens=10)) + '\n')
            command = [sys.executable, '-B', str(Path(__file__).with_name('audit_task_evidence.py')),
                       '--roster', str(root / 'roster'), '--evidence', str(root / 'evidence'),
                       '--attempts', str(root / 'attempts'), '--outcomes', str(root / 'outcomes')]
            matched = dict(task='a', execution='succeeded', observed_check='passed')
            passed = dict(matched, task='b')
            failed = dict(matched, task='c', observed_check='failed')
            for i, extra in enumerate(((), (passed,), (failed,), (passed, failed))):
                with self.subTest(extra=extra):
                    (root / 'outcomes').write_text(''.join(json.dumps(row) + '\n' for row in (matched, *extra)))
                    output = root / f'out-{i}'
                    done = subprocess.run(command + ['--output', str(output)], capture_output=True, text=True)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    data = json.loads(output.read_text())
                    self.assertEqual(data['unmatched_outcomes'], len(extra))
                    self.assertEqual(data['verified_tasks'], 1)
                    totals = data['overall_totals']
                    self.assertEqual(totals['recorded_cost_usd'], {'known_sum': 0.25, 'missing_count': 0})
                    self.assertEqual(totals['prompt_tokens'], {'known_sum': 10, 'missing_count': 0})
                    self.assertEqual(data['recorded_usd_per_verified_task'], None if extra else 0.25)

    def test_actual_outcomes_and_variant_mismatch(self):
        evidence = {'intelligence': {'m': {'index': 25, 'variant': 'high'}}}
        roster = [{'id': 'm', 'variant': 'low'}]
        rows = [dict(task=t, task_hash='owner', recorded_cost_usd=0.25, response_time_seconds=2,
                     endpoint=endpoint, backend='m', status='succeeded')
                for t, endpoint in (('a', '/v1/chat/completions'), ('b', '/v1/responses'))]
        outcomes = [dict(task='a', execution='succeeded', observed_check='passed'),
                    dict(task='b', execution='succeeded', observed_check='failed')]
        data = report(roster, evidence, rows, outcomes=outcomes)
        self.assertEqual(data['recorded_usd_per_verified_task'], 0.5)
        self.assertEqual(data['verified_tasks'], 1)
        self.assertEqual(data['benchmark']['variant_coverage'][0]['status'], 'mismatch')
        self.assertEqual(len(data['response_times']), 2)
        self.assertIsNone(report(roster, evidence, rows, outcomes=outcomes[:1])['recorded_usd_per_verified_task'])
        with self.assertRaises(ValueError):
            report(roster, evidence, rows + [dict(rows[0], task_hash='another')], outcomes=outcomes)

    def test_response_times_group_by_captured_endpoint_path(self):
        roster = [{'id': 'm'}]
        evidence = {'intelligence': {'m': {'index': 25}}}
        base = dict(task_hash='owner', kind='primary', status='succeeded', backend='m',
                    reasoning_effort='high', prompt_tokens=100)
        rows = [
            dict(base, task='a', endpoint='/v1/chat/completions', response_time_seconds=1.0,
                 at='2026-01-01T00:00:00Z'),
            dict(base, task='b', endpoint='/v1/chat/completions', response_time_seconds=3.0,
                 at='2026-01-01T00:01:00Z'),
            dict(base, task='c', endpoint='/v1/responses', response_time_seconds=2.0,
                 at='2026-01-01T00:02:00Z'),
        ]
        data = report(roster, evidence, rows)
        groups = {(g['endpoint'], g['model']): g for g in data['response_times']}
        self.assertEqual(set(groups), {('/v1/chat/completions', 'm'), ('/v1/responses', 'm')})
        chat = groups[('/v1/chat/completions', 'm')]
        self.assertEqual((chat['sample_count'], chat['mean_seconds']), (2, 2.0))
        self.assertEqual((chat['window_start'], chat['window_end']),
                         ('2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z'))
        self.assertEqual(groups[('/v1/responses', 'm')]['sample_count'], 1)
        self.assertEqual(data['ungrouped_timing_count'], 0)

    def test_response_times_break_down_by_deployment_and_unknowns(self):
        roster = [{'id': 'm'}]
        evidence = {'intelligence': {'m': {'index': 25}}}
        base = dict(task_hash='owner', kind='primary', status='succeeded', backend='m')
        rows = [
            dict(base, task='a', endpoint='/v1/chat/completions', deployment='dep-a',
                 reasoning_effort='high', prompt_tokens=100, response_time_seconds=1.0,
                 at='2026-01-01T00:00:00Z'),
            dict(base, task='b', endpoint='/v1/chat/completions', deployment='dep-a',
                 reasoning_effort='high', prompt_tokens=100, response_time_seconds=3.0,
                 at='2026-01-01T00:01:00Z'),
            dict(base, task='c', endpoint='/v1/chat/completions', deployment='dep-b',
                 reasoning_effort='low', prompt_tokens=200, response_time_seconds=2.0,
                 at='2026-01-02T00:00:00Z'),
            dict(base, task='d', endpoint='/v1/responses', response_time_seconds=0.5),
            dict(base, task='e', endpoint='/v1/responses', deployment='dep-a',
                 response_time_seconds=1.5, at='2026-01-03T00:00:00Z'),
            dict(base, task='f', endpoint='/v1/responses', deployment='dep-a',
                 response_time_seconds=None),
            dict(base, task='g', backend=None, endpoint='/v1/responses',
                 deployment='dep-a', response_time_seconds=4.0),
            dict(base, task='h', endpoint='https://gateway.invalid/private',
                 deployment='dep-a', response_time_seconds=5.0),
        ]
        data = report(roster, evidence, rows)
        groups = {(g['endpoint'], g['model'], g['deployment'], g['effort'], g['input_tokens']): g
                  for g in data['response_times']}
        self.assertEqual(set(groups), {
            ('/v1/chat/completions', 'm', 'dep-a', 'high', 100),
            ('/v1/chat/completions', 'm', 'dep-b', 'low', 200),
            ('/v1/responses', 'm', None, None, None),
            ('/v1/responses', 'm', 'dep-a', None, None),
        })
        dep_a = groups[('/v1/chat/completions', 'm', 'dep-a', 'high', 100)]
        self.assertEqual((dep_a['sample_count'], dep_a['mean_seconds']), (2, 2.0))
        self.assertEqual((dep_a['window_start'], dep_a['window_end'], dep_a['missing_timestamps']),
                         ('2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z', 0))
        unknown = groups[('/v1/responses', 'm', None, None, None)]
        self.assertEqual((unknown['sample_count'], unknown['mean_seconds']), (1, 0.5))
        self.assertIsNone(unknown['window_start'])
        self.assertIsNone(unknown['window_end'])
        self.assertEqual(unknown['missing_timestamps'], 1)
        self.assertEqual((data['ungrouped_timing_count'], data['missing_response_time_count']), (2, 1))

    def test_response_time_privacy_keeps_hosts_and_extra_fields_out(self):
        roster = [{'id': 'm'}]
        evidence = {'intelligence': {'m': {'index': 25}}}
        base = dict(task_hash='owner', kind='primary', status='succeeded', backend='m',
                    deployment='work-complex-glm-max', reasoning_effort='high', prompt_tokens=10,
                    response_time_seconds=1.5, at='2026-01-01T00:00:00Z')
        rows = [
            dict(base, task='a',
                 endpoint='https://gateway.invalid:4412/v1/chat/completions?credential=private#private',
                 messages='private prompt', authorization='Bearer private', deployment_id='secret-deployment-id'),
            dict(base, task='b', endpoint='https://gateway.invalid/auto_router/private?credential=private',
                 backend='https://gateway.invalid/private', deployment='https://gateway.invalid/private'),
            dict(base, task='c', endpoint='/v1/responses', deployment='https://gateway.invalid/private'),
        ]
        data = report(roster, evidence, rows)
        text = json.dumps(data)
        for private in ('gateway.invalid', 'credential=private', 'private prompt',
                        'Bearer private', 'secret-deployment-id', 'auto_router'):
            self.assertNotIn(private, text)
        groups = {(g['endpoint'], g['deployment']): g for g in data['response_times']}
        self.assertEqual(set(groups), {('/v1/chat/completions', 'work-complex-glm-max'),
                                       ('/v1/responses', None)})
        self.assertEqual(groups[('/v1/responses', None)]['sample_count'], 1)
        self.assertEqual(data['ungrouped_timing_count'], 1)
        observation = data['tasks'][0]['observations'][0]
        self.assertEqual(observation['endpoint'], '/v1/chat/completions')
        self.assertEqual(observation['deployment'], 'work-complex-glm-max')
        self.assertNotIn('deployment_id', observation)

    def test_provider_costs_zero_and_missing_are_separate(self):
        roster = [{'id': 'm'}]
        evidence = {'intelligence': {'m': {'index': 25}}}
        rows = [
            dict(task='a', task_hash='owner', recorded_cost_usd=0.1, billed_usd=0,
                 list_cost_usd=0.4, allowance_usd=0.3),
            dict(task='b', task_hash='owner', recorded_cost_usd=0.2, billed_usd=0.15),
        ]
        totals = report(roster, evidence, rows)['overall_totals']
        self.assertEqual(totals['recorded_cost_usd'], {'known_sum': 0.3, 'missing_count': 0})
        self.assertEqual(totals['billed_usd'], {'known_sum': 0.15, 'missing_count': 0})
        self.assertEqual(totals['list_cost_usd'], {'known_sum': 0.4, 'missing_count': 1})
        self.assertEqual(totals['allowance_usd'], {'known_sum': 0.3, 'missing_count': 1})
        for field in ('billed_usd', 'list_cost_usd', 'allowance_usd'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                report(roster, evidence, [dict(rows[0], **{field: -1})])

    def test_missing_identity_rejected(self):
        with self.assertRaises(ValueError):
            report(['m'], {'intelligence': {}}, [{'task': 'a'}])
