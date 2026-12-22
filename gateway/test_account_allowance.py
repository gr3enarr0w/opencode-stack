import concurrent.futures
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from threading import Barrier

from account_allowance import AllowanceDenied, AllowanceLedger


class AccountAllowanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = AllowanceLedger(Path(self.tmp.name) / 'ledger.sqlite')

    def configure(self, account='shared', **kw):
        args = dict(terms='included', limit_units=10, used=0, reset_at=100,
                    source='provider', observed_at=1, remaining_kind='observed')
        args.update(kw)
        self.ledger.configure(account, **args)

    def test_atomic_shared_cap_and_recovery(self):
        self.configure()
        def reserve(_):
            try:
                return self.ledger.reserve('shared', 6, now=2)
            except AllowanceDenied:
                return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            holds = list(pool.map(reserve, range(2)))
        self.assertEqual(sum(h is not None for h in holds), 1)
        self.ledger.cancel(next(h for h in holds if h), incurred=1)
        self.assertEqual(self.ledger.status('shared')['used'], 1)
        self.ledger.reserve('shared', 9, now=2)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve('shared', 1, now=2)

    def test_reset_requires_fresh_configuration_and_no_holds(self):
        self.configure()
        hold = self.ledger.reserve('shared', 5, now=2)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve('shared', 1, now=100)
        with self.assertRaises(ValueError):
            self.configure(reset_at=200)
        self.ledger.settle(hold, 3)
        self.configure(reset_at=200, observed_at=100)
        self.assertEqual(self.ledger.status('shared')['used'], 0)
        with self.assertRaises(ValueError):
            self.ledger.cancel(hold)

    def test_unknown_and_missing_evidence_denied(self):
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve('missing', 1)
        self.configure(terms='unknown', limit_units=None)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve('shared', 1, now=2)
        self.configure(remaining_kind='unknown')
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve('shared', 1, now=2)

    def test_actual_overrun_becomes_debt(self):
        self.configure()
        hold = self.ledger.reserve('shared', 9, now=2)
        self.ledger.settle(hold, 11)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve('shared', 1, now=2)
        self.assertEqual(self.ledger.status('shared')['used'], 11)

    def test_free_unlimited_and_unknown_do_not_open_paid_fallback(self):
        self.ledger.configure('cash', 'metered', limit_units=10, source='fixture',
                              observed_at=1, remaining_kind='observed')
        for terms in ('free', 'unlimited', 'unknown'):
            self.ledger.configure('shared', terms, source='fixture', observed_at=1,
                                  remaining_kind='observed')
            with self.assertRaises(AllowanceDenied):
                self.ledger.reserve_after_included('cash', 1, [('shared', 1)], now=2)
        self.assertEqual(self.ledger.status('cash')['used'], 0)

    def test_paid_fallback_requires_observed_evidence_on_both_pools(self):
        stamp = 0
        for account in ('shared', 'cash'):
            for kind in ('estimated', 'unknown'):
                with self.subTest(account=account, kind=kind):
                    stamp += 1
                    self.configure(used=10, observed_at=stamp,
                                   remaining_kind=kind if account == 'shared' else 'observed')
                    self.configure('cash', terms='metered', observed_at=stamp,
                                   remaining_kind=kind if account == 'cash' else 'observed')
                    with self.assertRaises(AllowanceDenied):
                        self.ledger.reserve_after_included('cash', 1, [('shared', 1)], now=stamp)
                    self.assertEqual(self.ledger.status('cash')['used'], 0)

    def test_paid_fallback_requires_peers_and_positive_bounds(self):
        self.configure(used=10)
        self.configure('cash', terms='metered')
        for amount, peers in ((1, []), (1, iter(())), (1, [('missing', 1)]),
                              (0, [('shared', 1)]), (1, [('shared', 0)])):
            with self.subTest(amount=amount, peers=peers), self.assertRaises(AllowanceDenied):
                self.ledger.reserve_after_included('cash', amount, peers, now=2)
        for amount, peers in ((-1, [('shared', 1)]), (1, [('shared', -1)])):
            with self.subTest(amount=amount, peers=peers), self.assertRaises(ValueError):
                self.ledger.reserve_after_included('cash', amount, peers, now=2)
        self.assertEqual(self.ledger.status('cash')['used'], 0)

    def test_paid_fallback_rejects_stale_future_and_reset_evidence(self):
        cases = {
            'stale included': (1, 5, 100, 100, None),
            'stale included with peer age': (1, 5, 100, 100, 3),
            'stale paid': (5, 1, 100, 100, None),
            'future included': (6, 5, 100, 100, None),
            'future paid': (5, 6, 100, 100, None),
            'included reset due': (4, 5, 5, 100, None),
            'paid reset due': (5, 4, 100, 5, None),
        }
        for case, (included_at, paid_at, included_reset, paid_reset, peer_age) in cases.items():
            with self.subTest(case=case):
                shared, cash = f'shared-{case}', f'cash-{case}'
                self.configure(shared, used=10, observed_at=included_at, reset_at=included_reset)
                self.configure(cash, terms='metered', observed_at=paid_at, reset_at=paid_reset)
                peers = [(shared, 1)] if peer_age is None else [(shared, 1, peer_age)]
                with self.assertRaises(AllowanceDenied):
                    self.ledger.reserve_after_included(cash, 1, peers, now=5,
                                                       max_age=2 if peer_age is None else 5)
                self.assertEqual(self.ledger.status(cash)['used'], 0)

    def test_paid_fallback_requires_every_included_attempt_not_to_fit(self):
        self.configure(used=10)
        self.configure('other', used=7)
        self.configure('cash', terms='metered', used=8)
        peers = [('shared', 1), ('other', 3)]
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_after_included('cash', 2, peers, now=2)
        self.assertEqual(self.ledger.status('cash')['used'], 8)
        hold = self.ledger.reserve('other', 1, now=2)
        paid_hold = self.ledger.reserve_after_included('cash', 2, peers, now=2)
        self.assertEqual(self.ledger.status('cash')['used'], 10)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_after_included('cash', 1, peers, now=2)
        self.ledger.cancel(paid_hold)
        self.ledger.cancel(hold)
        self.assertEqual(self.ledger.status('other')['used'], 7)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_after_included('cash', 2, peers, now=2)
        self.assertEqual(self.ledger.status('cash')['used'], 8)

    def test_observed_account_totals_replace_usage_after_reconciliation(self):
        for terms in ('included', 'metered'):
            with self.subTest(terms=terms):
                account = terms
                self.configure(account, terms=terms, used=4, observed_at=10)
                hold = self.ledger.reserve(account, 6, now=11)
                self.assertEqual(self.ledger.status(account)['used'], 10)
                with self.assertRaisesRegex(ValueError, 'outstanding reservations'):
                    self.configure(account, terms=terms, used=7, observed_at=12)
                self.assertEqual(self.ledger.status(account)['used'], 10)
                self.ledger.cancel(hold, incurred=2)
                self.assertEqual(self.ledger.status(account)['used'], 6)
                for stamp in (9, 10):
                    with self.assertRaisesRegex(ValueError, 'must be newer'):
                        self.configure(account, terms=terms, used=4, observed_at=stamp)
                    self.assertEqual(self.ledger.status(account)['used'], 6)

                # The provider total already includes the local charge plus external use.
                self.configure(account, terms=terms, used=7, observed_at=12)
                self.assertEqual(self.ledger.status(account)['used'], 7)
                with self.assertRaises(AllowanceDenied):
                    self.ledger.reserve(account, 4, now=13)
                # A newer total may be lower after a provider refund or a reset.
                self.configure(account, terms=terms, used=5, observed_at=14)
                self.assertEqual(self.ledger.status(account)['used'], 5)
                with self.assertRaises(AllowanceDenied):
                    self.ledger.reserve(account, 1, now=100)
                self.configure(account, terms=terms, used=1, reset_at=200, observed_at=101)
                self.ledger.reserve(account, 9, now=102)
                self.assertEqual(self.ledger.status(account)['used'], 10)

    def test_stale_or_future_observation_fails_closed(self):
        self.configure(reset_at=None)
        for now in (0, 5):
            with self.assertRaises(AllowanceDenied):
                self.ledger.reserve('shared', 1, now=now, max_age=2)


class MultiMeterTests(unittest.TestCase):
    shared = {'shared': (4, 'included', 20), 'requests': (1, 'included', 20)}
    paid = {'cash': (3, 'metered', 20), 'requests': (1, 'included', 20)}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'ledger.sqlite'
        self.ledger = AllowanceLedger(self.path)
        for account, terms, limit in (('shared', 'included', 10), ('requests', 'included', 2),
                                      ('cash', 'metered', 10)):
            self.ledger.configure(account, terms, limit_units=limit, reset_at=100,
                                  source='provider', observed_at=1, remaining_kind='observed')
            self.snapshot(account, limit_units=limit)

    def snapshot(self, account, *, ledger=None, **kw):
        args = dict(period_start=0, reset_at=100, cutoff=2, observed_at=2,
                    source='provider', limit_units=10, used=0, held=0, remaining_kind='observed')
        args.update(kw)
        return (ledger or self.ledger).reconcile(account, now=args['observed_at'], **args)

    def used(self, account):
        return self.ledger.status(account)['used']

    def test_sqlite_parallel_holders_and_idempotent_settlement(self):
        start = Barrier(5)

        def admit(index):
            ledger = AllowanceLedger(self.path)
            start.wait(timeout=10)
            try:
                return ledger.reserve_many(self.shared, attempt_id=f'call-{index}', now=3)
            except AllowanceDenied:
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            admitted = [hold for hold in pool.map(admit, range(5)) if hold is not None]
        self.assertEqual(len(admitted), 2)
        self.assertEqual((self.used('shared'), self.used('requests')), (8, 2))

        # A snapshot acknowledges one charge while both local clients still hold.
        first, second = admitted
        self.snapshot('shared', cutoff=4, observed_at=4, used=5, covered={first: 2})
        self.assertEqual(self.used('shared'), 9)  # 2 local + 3 external + 4 held
        charges = {'shared': 2, 'requests': 1}
        start = Barrier(2)

        def settle(_):
            ledger = AllowanceLedger(self.path)
            start.wait(timeout=10)
            ledger.settle_many(first, charges)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(settle, range(2)))
        self.assertEqual((self.used('shared'), self.used('requests')), (9, 2))
        with self.assertRaises(ValueError):
            self.ledger.settle_many(second, {'shared': 0, 'requests': -1})
        self.assertEqual((self.used('shared'), self.used('requests')), (9, 2))
        self.ledger.settle_many(second, {'shared': 0, 'requests': 0})
        self.assertFalse(self.snapshot('shared', cutoff=4, observed_at=5, used=5, covered={first: 2}))
        with self.assertRaises(ValueError):
            self.ledger.settle_many(first, {'shared': 3, 'requests': 1})
        self.assertEqual((self.used('shared'), self.used('requests')), (5, 1))
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.shared, attempt_id=first, now=5)
        self.ledger.reserve_many(self.shared, attempt_id='new-upstream-attempt', now=5)

    def test_sqlite_snapshot_and_settlement_race_counts_charge_once(self):
        self.ledger.reserve_many(self.shared, attempt_id='race', now=3)
        start = Barrier(2)

        def settle():
            ledger = AllowanceLedger(self.path)
            start.wait(timeout=10)
            ledger.settle_many('race', {'shared': 2, 'requests': 1})

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            settlement = pool.submit(settle)
            start.wait(timeout=10)
            self.snapshot('shared', cutoff=4, observed_at=4, used=6, covered={'race': 2})
            settlement.result()
        self.assertEqual((self.used('shared'), self.used('requests')), (6, 1))

    def test_sqlite_parallel_duplicate_attempt_gets_only_one_grant(self):
        start = Barrier(2)

        def admit(_):
            ledger = AllowanceLedger(self.path)
            start.wait(timeout=10)
            try:
                return ledger.reserve_many(self.shared, attempt_id='same-attempt', now=3)
            except AllowanceDenied:
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(admit, range(2)))
        self.assertCountEqual(results, ['same-attempt', None])
        self.assertEqual((self.used('shared'), self.used('requests')), (4, 1))

    def test_paid_checks_every_applicable_meter_and_included_route(self):
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve('shared', 4, now=3, max_age=20)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_after_included('cash', 3, [('shared', 4)], now=3, max_age=20)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.paid, attempt_id='paid', now=3)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.paid, attempt_id='paid', included=[self.shared], now=3)
        self.snapshot('shared', cutoff=4, observed_at=4, used=7)
        self.snapshot('requests', cutoff=4, observed_at=4, limit_units=2, held=2)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.paid, attempt_id='paid', included=[self.shared], now=4)
        self.assertEqual(self.used('cash'), 0)
        self.snapshot('requests', cutoff=5, observed_at=5, limit_units=2, held=None)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.paid, attempt_id='paid', included=[self.shared], now=5)
        self.assertEqual(self.ledger.status('requests')['remaining_kind'], 'unknown')
        self.snapshot('requests', cutoff=6, observed_at=6, limit_units=2)
        incomplete_peer = {**self.shared, 'missing': (1, 'included', 20)}
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.paid, attempt_id='paid', included=[incomplete_peer], now=6)
        self.ledger.reserve_many(self.paid, attempt_id='paid', included=[self.shared], now=6)
        self.assertEqual((self.used('cash'), self.used('requests')), (3, 1))

    def test_delayed_snapshots_quota_denial_and_reset(self):
        self.ledger.reserve_many(self.shared, attempt_id='before-reset', now=3)
        self.ledger.invalidate(['shared'], at=5)
        self.snapshot('shared', cutoff=4, observed_at=6, used=1)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.shared, attempt_id='retry', now=6)
        self.snapshot('shared', cutoff=6, observed_at=7, used=1)
        self.assertFalse(self.snapshot('shared', cutoff=6, observed_at=8, used=1))
        self.assertFalse(self.snapshot('shared', cutoff=5, observed_at=9, used=0))
        self.assertEqual(self.used('shared'), 5)
        self.assertFalse(self.snapshot('shared', cutoff=6, observed_at=9, used=0))
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.shared, attempt_id='retry', now=9)
        self.snapshot('shared', cutoff=7, observed_at=50, used=1)
        self.snapshot('requests', cutoff=49, observed_at=50, limit_units=2)
        with self.assertRaises(AllowanceDenied):  # Fresh receipt, stale cutoff.
            self.ledger.reserve_many(self.shared, attempt_id='retry', now=50)
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.shared, attempt_id='retry', now=100)
        next_window = dict(period_start=100, reset_at=200, cutoff=101, observed_at=101)
        self.snapshot('shared', used=3, **next_window)
        self.snapshot('requests', limit_units=2, **next_window)
        self.assertEqual((self.used('shared'), self.used('requests')), (7, 1))
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.shared, attempt_id='retry', now=101)
        self.ledger.settle_many('before-reset', {'shared': 4, 'requests': 1})
        next_window.update(cutoff=102, observed_at=102)
        self.snapshot('shared', used=3, prior={'before-reset': 4}, **next_window)
        self.snapshot('requests', limit_units=2, prior={'before-reset': 1}, **next_window)
        self.assertFalse(self.snapshot('shared', cutoff=99, observed_at=103, used=9))
        self.ledger.reserve_many(self.shared, attempt_id='retry', now=103)
        self.assertEqual((self.used('shared'), self.used('requests')), (7, 1))

    def test_delayed_snapshot_cannot_cover_an_attempt_not_yet_made(self):
        self.ledger.reserve_many(self.shared, attempt_id='pending', now=5)
        with self.assertRaises(ValueError):
            self.snapshot('shared', cutoff=4, observed_at=6, used=1, covered={'pending': 1})
        self.assertEqual(self.used('shared'), 4)
        self.ledger.settle_many('pending', {'shared': 6, 'requests': 0})
        self.snapshot('shared', cutoff=6, observed_at=7, used=5)
        self.assertEqual(self.used('shared'), 11)  # Unreflected overrun plus external usage.
        with self.assertRaises(AllowanceDenied):
            self.ledger.reserve_many(self.shared, attempt_id='retry', now=7)

    def test_existing_sqlite_rows_survive_schema_upgrade(self):
        old = self.path.with_name('old.sqlite')
        with closing(sqlite3.connect(old)) as db, db:
            db.executescript('''
                CREATE TABLE accounts (account TEXT PRIMARY KEY, terms TEXT NOT NULL,
                    limit_units INTEGER, used INTEGER NOT NULL, reset_at REAL,
                    generation INTEGER NOT NULL, source TEXT NOT NULL, observed_at REAL NOT NULL,
                    remaining_kind TEXT NOT NULL);
                CREATE TABLE reservations (id TEXT PRIMARY KEY, account TEXT NOT NULL,
                    generation INTEGER NOT NULL, amount INTEGER NOT NULL, state TEXT NOT NULL);
                INSERT INTO accounts VALUES ('shared', 'included', 10, 6, 100, 0, 'provider', 1, 'observed');
                INSERT INTO reservations VALUES ('legacy', 'shared', 0, 6, 'held');
            ''')
        ledger = AllowanceLedger(old)
        ledger.settle('legacy', 3)
        ledger.settle('legacy', 3)
        with self.assertRaises(ValueError):
            ledger.cancel('legacy')
        self.snapshot('shared', ledger=ledger, used=4, covered={'legacy': 3})
        self.assertEqual(ledger.status('shared')['used'], 4)
