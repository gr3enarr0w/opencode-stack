import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from account_allowance import AllowanceDenied, AllowanceLedger
from account_usage import report, stamp
from codex_quota import QuotaError, account_usage_input, allowance_input, normalize


REQUESTED = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
RECEIVED = REQUESTED + timedelta(seconds=2)
PRIVATE_ID = 'private-limit-id'


def window(used=35, minutes=79, reset=None):
    if reset is None:
        reset = int(REQUESTED.timestamp()) + 30
    return dict(usedPercent=used, windowDurationMins=minutes, resetsAt=reset)


class CodexQuotaTests(unittest.TestCase):
    def test_map_wins_and_keeps_distinct_meters_without_exposing_ids(self):
        result = dict(rateLimitsByLimitId={
            PRIVATE_ID: dict(primary=window(Decimal('35.125')), secondary=window(100, 163)),
            'another-private-id': dict(primary=window(0)),
        }, rateLimits=dict(primary=window(99)))
        meters = normalize(result, 'shared', REQUESTED, RECEIVED)
        data = account_usage_input(meters, RECEIVED, 300)
        rows = report(data)['meters']
        self.assertEqual(sorted(row['account_used'] for row in rows), [0, 3513, 10000])
        self.assertEqual(len({row['scope'] for row in rows}), 3)
        self.assertEqual({row['pool'] for row in rows}, {'codex-subscription:shared'})
        self.assertEqual({row['unit'] for row in rows}, {'basis_point'})
        self.assertNotIn('private-id', json.dumps(data))
        self.assertNotIn(PRIVATE_ID, json.dumps(data))
        row = next(row for row in rows if row['account_used'] == 3513)
        end = REQUESTED + timedelta(seconds=30)
        self.assertEqual(row['period_end'], stamp(end))
        self.assertEqual(row['period_start'], stamp(end - timedelta(minutes=79)))
        self.assertEqual(row['cutoff'], stamp(REQUESTED))
        self.assertIn('account_incomplete', row['issues'])
        self.assertIsNone(row['account_held'])
        self.assertIsNone(row['account_remaining'])
        self.assertIsNone(row['available_after_local_holds'])
        self.assertIsNone(row['confirmed_external_used'])

    def test_legacy_and_map_resolve_to_same_meter_and_do_not_authorize_admission(self):
        limits = dict(limitId=PRIVATE_ID, primary=window(), secondary=None)
        legacy = normalize(dict(rateLimits=limits), 'shared', REQUESTED, RECEIVED)
        modern = normalize(dict(rateLimitsByLimitId={PRIVATE_ID: limits}), 'shared', REQUESTED, RECEIVED)
        self.assertEqual(legacy, modern)
        old_default = normalize(dict(rateLimits=dict(primary=window())), 'shared', REQUESTED, RECEIVED)
        new_default = normalize(dict(rateLimitsByLimitId={'codex': dict(primary=window())}),
                                'shared', REQUESTED, RECEIVED)
        self.assertEqual(old_default, new_default)

        meter, = allowance_input(legacy)['meters']
        evidence = meter['reconcile']
        self.assertEqual(evidence['remaining_kind'], 'unknown')
        self.assertEqual(evidence['used'], 3500)
        self.assertIsNone(evidence['held'])
        self.assertIn('account/rateLimits/read', evidence['source'])
        with tempfile.TemporaryDirectory() as root:
            ledger = AllowanceLedger(Path(root) / 'allowances.sqlite')
            ledger.configure('synthetic', 'included', limit_units=10000, source='synthetic',
                             observed_at=REQUESTED.timestamp() - 1, remaining_kind='unknown')
            self.assertTrue(ledger.reconcile('synthetic', **evidence, now=RECEIVED.timestamp()))
            with self.assertRaisesRegex(AllowanceDenied, 'complete observed'):
                ledger.reserve_many({'synthetic': (1, 'included', 300)}, attempt_id='attempt',
                                    now=RECEIVED.timestamp())

    def test_reset_preserves_identity_without_carrying_usage(self):
        def observe(used, read, reset):
            return normalize(dict(rateLimits=dict(primary=window(used, 79, int(reset.timestamp())))),
                             'shared', read, read)

        first_end = REQUESTED + timedelta(seconds=30)
        second_end = first_end + timedelta(minutes=79)
        old = observe(100, REQUESTED, first_end)
        new = observe(1, first_end, second_end)
        rows = report(account_usage_input(old + new, first_end, 300))['meters']
        self.assertEqual(rows[0]['scope'], rows[1]['scope'])
        self.assertEqual(rows[0]['issues'], ['inactive_period'])
        self.assertIsNone(rows[0]['account_used'])
        self.assertEqual(rows[1]['account_used'], 100)

    def test_missing_malformed_or_ended_windows_are_not_unlimited_or_filled_from_legacy(self):
        for bad in (window(True), window(-1), window(101), window(Decimal('NaN')), window(minutes=0),
                    dict(window(), resetsAt=None), dict(window(), windowDurationMins=None),
                    window(reset=int(RECEIVED.timestamp())), window(reset=10**20),
                    window(reset=int(REQUESTED.timestamp()) + 100000)):
            with self.subTest(bad=bad), self.assertRaises(QuotaError):
                normalize({'rateLimitsByLimitId': {PRIVATE_ID: dict(primary=bad)},
                           'rateLimits': dict(primary=window())}, 'shared', REQUESTED, RECEIVED)
        with self.assertRaisesRegex(QuotaError, 'no quota windows'):
            normalize(dict(rateLimits=dict(primary=None, credits=dict(unlimited=True))),
                      'shared', REQUESTED, RECEIVED)

    def test_standalone_cli_reads_only_quota_and_redacts_app_server_errors(self):
        # The executable is a local stdio fixture: it has no auth, sockets, or live Codex dependency.
        with tempfile.TemporaryDirectory() as root:
            fixture = Path(root) / 'codex'
            fixture.write_text('''#!/usr/bin/env python3
import json
import os
import sys
import time

assert sys.argv[1:] == ['app-server']
def recv():
    return json.loads(sys.stdin.readline())
def send(message):
    print(json.dumps(message), flush=True)

init = recv()
assert init['method'] == 'initialize' and init['params']['clientInfo']['name'] == 'codex_quota'
if os.environ.get('FIXTURE_STALL'):
    sys.stdout.write('{')  # Partial lines must not bypass the client timeout.
    sys.stdout.flush()
    time.sleep(30)
send({'id': init['id'], 'result': {'userAgent': 'private-agent'}})
assert recv() == {'method': 'initialized'}
read = recv()
assert read['method'] == 'account/rateLimits/read' and read.get('params') is None
send({'method': 'account/updated', 'params': {'accountId': 'private-account'}})
if os.environ.get('FIXTURE_ERROR'):
    print('private-stderr', file=sys.stderr)
    send({'id': read['id'], 'error': {'code': -32000, 'message': 'private-error'}})
else:
    send({'id': read['id'], 'result': {'rateLimitsByLimitId': {'private-limit': {
        'primary': {'usedPercent': 42, 'windowDurationMins': 17, 'resetsAt': int(time.time()) + 200}
    }}}})
# No more client messages are allowed.
assert not sys.stdin.readline()
''', encoding='utf-8')
            fixture.chmod(0o700)
            env = dict(PATH=str(Path(sys.executable).parent) + os.pathsep + os.defpath,
                       HOME=root, CODEX_HOME=root)
            command = [sys.executable, '-B', str(Path(__file__).with_name('codex_quota.py')),
                       '--codex', str(fixture), '--pool', 'synthetic']
            done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertNotIn('private-', done.stdout + done.stderr)
            row, = report(json.loads(done.stdout))['meters']
            self.assertEqual(row['account_used'], 4200)
            self.assertIsNone(row['account_remaining'])

            done = subprocess.run(command + ['--format', 'allowance'], env=env,
                                  capture_output=True, text=True, timeout=20)
            self.assertEqual(done.returncode, 0, done.stderr)
            meter, = json.loads(done.stdout)['meters']
            self.assertEqual(meter['reconcile']['remaining_kind'], 'unknown')

            denied = subprocess.run(command, env=dict(env, FIXTURE_ERROR='1'),
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(denied.returncode, 2)
            self.assertEqual(denied.stdout, '')
            self.assertIn('rejected account/rateLimits/read', denied.stderr)
            self.assertNotIn('private-', denied.stderr)

            stalled = subprocess.run(command + ['--timeout', '1'], env=dict(env, FIXTURE_STALL='1'),
                                     capture_output=True, text=True, timeout=20)
            self.assertEqual(stalled.returncode, 2)
            self.assertEqual(stalled.stdout, '')
            self.assertIn('app-server timed out', stalled.stderr)


if __name__ == '__main__':
    unittest.main()
