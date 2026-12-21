from dataclasses import replace
import unittest

from recovery_evidence import Outcome, TrustedEvidence, recovery_confirmed


class RecoveryEvidenceTest(unittest.TestCase):
    def test_only_fresh_exact_success_after_login(self):
        good = TrustedEvidence('account', 'deployment', 'attempt', 100, Outcome.SUCCESS)
        def check(value, **kwargs):
            return recovery_confirmed(value, account_id='account', deployment_id='deployment',
                                      attempt_id='attempt', login_at=95, now=105, max_age=10, **kwargs)
        self.assertTrue(check(good))
        for item in (None, 'success', replace(good, account_id='other'),
                     replace(good, deployment_id='other'), replace(good, attempt_id='other'),
                     replace(good, outcome=Outcome.FALLBACK), replace(good, outcome=Outcome.FAILED),
                     replace(good, observed_at=94), replace(good, observed_at=106),
                     replace(good, observed_at=True)):
            with self.subTest(item=item):
                self.assertFalse(check(item))
        self.assertFalse(recovery_confirmed(good, account_id='account', deployment_id='deployment',
                                            attempt_id='attempt', login_at=90, now=111, max_age=10))
