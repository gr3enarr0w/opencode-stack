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
