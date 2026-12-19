import concurrent.futures
import tempfile
import unittest
from pathlib import Path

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

    def test_stale_or_future_observation_fails_closed(self):
        self.configure(reset_at=None)
        for now in (0, 5):
            with self.assertRaises(AllowanceDenied):
                self.ledger.reserve('shared', 1, now=now, max_age=2)
