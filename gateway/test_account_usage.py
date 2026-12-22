import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from account_usage import report

START = '2026-01-01T00:00:00Z'
END = '2026-02-01T00:00:00Z'
FIRST = '2026-01-10T12:00:00Z'
LATER = '2026-01-10T12:05:00Z'


def snapshot(cutoff=FIRST, **fields):
    row = dict(pool='shared', scope='account', unit='percentage_point',
               period_start=START, period_end=END, cutoff=cutoff, observed_at=cutoff,
               account=dict(limit=100, used=70, held=0),
               local=dict(attributed_used=20, unreflected_held=0))
    row.update(fields)
    return row


def payload(*snapshots, as_of=FIRST, max_age=300):
    return dict(as_of=as_of, max_age_seconds=max_age, snapshots=list(snapshots))


def ref(pool='shared', scope='account', unit='percentage_point'):
    return dict(pool=pool, scope=scope, unit=unit)


class AccountUsageTest(unittest.TestCase):
    def test_shared_usage_across_harnesses_with_independent_model_caps(self):
        local = dict(by_harness={
            'cli': dict(attributed_used=12, unreflected_held=1),
            'agent': dict(attributed_used=8, unreflected_held=2),
        })
        before = snapshot(local=local, account=dict(limit=100, used=70, held=0,
                                                     confirmed_external_used=45))
        after = snapshot(LATER, local=local, account=dict(limit=100, used=75, held=0,
                                                           confirmed_external_used=50))
        cap = ref('model-cap', 'v1', 'requests')
        data = payload(before, after, snapshot(**cap, account=dict(limit=5, used=5, held=0),
                                               local=dict(attributed_used=2, unreflected_held=0)))
        data['targets'] = [dict(harness='cli', model='v1', meters=[ref(), cap]),
                           dict(harness='agent', model='v2', meters=[ref()])]
        for at, external, remaining in ((FIRST, 45, 30), (LATER, 50, 25)):
            with self.subTest(at=at):
                result = report(dict(data, as_of=at))
                model, shared = result['meters']
                self.assertEqual((shared['attributed_used'], shared['confirmed_external_used'],
                                  shared['unattributed_used'], shared['account_remaining']),
                                 (20, external, 5, remaining))
                self.assertIsNone(model['confirmed_external_used'])
                self.assertEqual(model['unattributed_used'], 3)
                cli, agent = result['targets']
                self.assertEqual([r['available_after_local_holds'] for r in cli['meters']],
                                 [remaining - 3, 0])
                self.assertEqual(agent['meters'], cli['meters'][:1])

    def test_discounted_300_dollar_plan_uses_observed_cash_and_keeps_other_meters(self):
        # Synthetic local list cost was $50; the provider charged $20 after discount.
        cash = ref('discounted-plan', unit='usd_cent')
        included = ref('subscription')
        missing = ref('model-cap', 'v2', 'requests')
        before = snapshot(**cash, account=dict(limit=30000, used=9000, held=1000,
                                                confirmed_external_used=6000),
                          local=dict(attributed_used=2000, unreflected_held=500))
        data = payload(before, snapshot(LATER, **included), as_of=LATER, max_age=120)
        data['targets'] = [dict(harness='cli', model='v2', meters=[cash, included, missing])]
        result = report(dict(data, max_age_seconds=300))
        row = result['meters'][0]
        self.assertEqual((row['attributed_used'], row['confirmed_external_used'],
                          row['unattributed_used'], row['account_remaining'],
                          row['available_after_local_holds']), (2000, 6000, 1000, 20000, 19500))
        cash_row, sub_row, cap_row = result['targets'][0]['meters']
        self.assertEqual((cash_row['cutoff'], sub_row['cutoff']), (FIRST, LATER))
        self.assertEqual(sub_row['available_after_local_holds'], 30)
        self.assertEqual(cap_row['issues'], ['no_active_period'])
        self.assertIsNone(cap_row['available_after_local_holds'])
        result = report(data)
        self.assertIsNone(result['meters'][0]['confirmed_external_used'])
        stale_cash = result['targets'][0]['meters'][0]
        self.assertEqual(stale_cash['issues'], ['stale_snapshot'])
        self.assertIsNone(stale_cash['available_after_local_holds'])

        # A fresh provider total does not carry external evidence forward.
        after = snapshot(LATER, **cash, account=dict(limit=30000, used=9500, held=0),
                         local=dict(attributed_used=2000, unreflected_held=0))
        row = report(dict(data, snapshots=[*data['snapshots'], after]))['meters'][0]
        self.assertIsNone(row['confirmed_external_used'])
        self.assertEqual(row['unattributed_used'], 7500)
        self.assertEqual(row['account_remaining'], 20500)

    def test_missing_harness_values_and_inconsistent_external_evidence(self):
        account = dict(limit=100, used=70, held=0, confirmed_external_used=55)
        local = dict(by_harness={'cli': dict(attributed_used=20, unreflected_held=0),
                                 'agent': dict(unreflected_held=0)})
        row, = report(payload(snapshot(account=account, local=local)))['meters']
        self.assertEqual(row['issues'], ['attribution_incomplete'])
        self.assertIsNone(row['unattributed_used'])
        self.assertEqual(row['confirmed_external_used'], 55)
        self.assertEqual(row['available_after_local_holds'], 30)
        row, = report(payload(snapshot(account=account)))['meters']
        self.assertEqual(row['issues'], ['external_attribution_exceeds_account_usage'])
        self.assertIsNone(row['confirmed_external_used'])
        self.assertIsNone(row['unattributed_used'])
        self.assertEqual(row['account_remaining'], 30)

    def test_shared_percent_then_external_increase(self):
        before = snapshot()
        after = snapshot(LATER, account=dict(limit=100, used=75, held=0))
        future = snapshot('2026-01-10T12:06:00Z', account=dict(limit=100, used=80, held=0))
        for at, expected in ((FIRST, (70, 20, 50, 30)), (LATER, (75, 20, 55, 25))):
            with self.subTest(at=at):
                row, = report(payload(future, after, before, as_of=at))['meters']
                self.assertEqual(tuple(row[k] for k in ('account_used', 'attributed_used',
                                                        'external_used', 'account_remaining')), expected)
                self.assertEqual(row['issues'], [])

    def test_cli_shared_dollars_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, output = root / 'snapshots.json', root / 'report.json'
            source.write_text(json.dumps(payload(snapshot(unit='usd_cent',
                account=dict(limit=30000, used=9000, held=0),
                local=dict(attributed_used=2000, unreflected_held=0)))))
            command = [sys.executable, '-B', str(Path(__file__).with_name('account_usage.py')),
                       '--input', str(source), '--output', str(output)]
            done = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            text = output.read_text()
            result = json.loads(text)
            self.assertNotIn('targets', result)
            row, = result['meters']
            self.assertEqual((row['attributed_used'], row['external_used'], row['account_remaining']),
                             (2000, 7000, 21000))
            self.assertIsNone(row['confirmed_external_used'])
            self.assertEqual(row['unattributed_used'], 7000)
            self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
            self.assertEqual(output.read_text(), text)

    def test_duplicates_and_conflicting_latest_cutoff(self):
        offset = '2026-01-10T07:00:00-05:00'
        rows = [snapshot(), snapshot(offset, observed_at=LATER)]
        row, = report(payload(*rows, as_of=LATER))['meters']
        self.assertEqual(row['account_remaining'], 30)
        self.assertEqual(row['cutoff'], FIRST)
        rows.append(snapshot(account=dict(limit=100, used=71, held=0)))
        row, = report(payload(*rows, as_of=LATER))['meters']
        self.assertEqual(row['issues'], ['conflicting_snapshots'])
        self.assertIsNone(row['account_remaining'])

    def test_freshness_uses_cutoff_and_never_fills_from_older_snapshot(self):
        delayed = snapshot(observed_at=LATER)
        row, = report(payload(delayed))['meters']
        self.assertEqual(row['issues'], ['no_snapshot'])
        row, = report(payload(delayed, as_of=LATER))['meters']
        self.assertEqual(row['account_remaining'], 30)
        as_of = '2026-01-10T12:05:00.000001Z'
        row, = report(payload(delayed, as_of=as_of))['meters']
        self.assertEqual(row['issues'], ['stale_snapshot'])
        self.assertIsNone(row['account_remaining'])
        self.assertIsNone(row['external_used'])
        row, = report(payload(delayed, snapshot(LATER, account=dict(limit=100, used=75)),
                              as_of=LATER))['meters']
        self.assertEqual(row['issues'], ['account_incomplete'])
        self.assertIsNone(row['account_remaining'])
        self.assertEqual(row['external_used'], 55)

    def test_meters_are_independent_and_local_only_is_not_account_evidence(self):
        rows = report(payload(snapshot(), snapshot(scope='workspace', account=None),
                              snapshot(pool='independent', account=dict(limit=100, used=40, held=0)),
                              snapshot(unit='requests', account=dict(limit=200, used=70, held=0))))['meters']
        rows = {(r['pool'], r['scope'], r['unit']): r for r in rows}
        self.assertEqual(len(rows), 4)
        local = rows['shared', 'workspace', 'percentage_point']
        self.assertEqual(local['attributed_used'], 20)
        self.assertIsNone(local['external_used'])
        self.assertIsNone(local['account_remaining'])
        self.assertEqual(rows['shared', 'account', 'percentage_point']['account_remaining'], 30)
        self.assertEqual(rows['independent', 'account', 'percentage_point']['account_remaining'], 60)
        self.assertEqual(rows['shared', 'account', 'requests']['account_remaining'], 130)

    def test_reset_and_refund_use_net_totals_without_carrying_old_period(self):
        refund = snapshot(LATER, account=dict(limit=100, used=62, held=0),
                          local=dict(attributed_used=12, unreflected_held=0))
        row, = report(payload(snapshot(), refund, as_of=LATER))['meters']
        self.assertEqual((row['account_used'], row['attributed_used'], row['external_used'],
                          row['account_remaining']), (62, 12, 50, 38))
        reset = snapshot(END, period_start=END, period_end='2026-03-01T00:00:00Z',
                         account=dict(limit=100, used=2, held=0),
                         local=dict(attributed_used=0, unreflected_held=0))
        old, new = report(payload(refund, reset, as_of=END))['meters']
        self.assertEqual(old['issues'], ['inactive_period'])
        self.assertIsNone(old['account_remaining'])
        self.assertEqual((new['external_used'], new['account_remaining']), (2, 98))

    def test_only_unreflected_local_holds_reduce_account_remaining_again(self):
        held = snapshot(account=dict(limit=100, used=70, held=8),
                        local=dict(attributed_used=20, unreflected_held=5))
        row, = report(payload(held))['meters']
        self.assertEqual(row['external_used'], 50)
        self.assertEqual(row['account_remaining'], 22)
        self.assertEqual(row['available_after_local_holds'], 17)
        settled = snapshot(LATER, account=dict(limit=100, used=75, held=0),
                           local=dict(attributed_used=25, unreflected_held=0))
        row, = report(payload(held, settled, as_of=LATER))['meters']
        self.assertEqual((row['external_used'], row['available_after_local_holds']), (50, 25))
        row, = report(payload(snapshot(local=dict(attributed_used=20))))['meters']
        self.assertEqual(row['account_remaining'], 30)
        self.assertIsNone(row['available_after_local_holds'])

    def test_inconsistent_attribution_does_not_override_account_totals(self):
        row, = report(payload(snapshot(local=dict(attributed_used=80, unreflected_held=0))))['meters']
        self.assertEqual(row['issues'], ['attribution_exceeds_account_usage'])
        self.assertIsNone(row['attributed_used'])
        self.assertIsNone(row['external_used'])
        self.assertEqual(row['account_remaining'], 30)

    def test_invalid_snapshot_is_rejected(self):
        for data in (
            payload(snapshot(account=dict(limit=100, used=70.0))),
            payload(snapshot(account=dict(limit=100, used=True))),
            payload(snapshot(local=dict(unreflected_held=-1))),
            payload(snapshot(observed_at=START)),
            payload(snapshot(END)),
            payload(snapshot(), snapshot(period_start='2026-01-02T00:00:00Z')),
            payload(snapshot(), as_of='2026-01-10T12:00:00'),
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                report(data)
