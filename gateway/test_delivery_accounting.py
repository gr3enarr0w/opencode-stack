"""Reconcile concurrent assignments, retries, duplicate callbacks and missing evidence."""
import unittest

from delivery_accounting import reconcile


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.receipts, self.usage = [], []
        for i, (role, tier, output) in enumerate([
            ("planning", "COMPLEX", 10), ("worker", "SIMPLE", 30),
            ("worker", "MEDIUM", 40), ("review", "REASONING", 15),
        ], 1):
            uid = f"{i:032x}"
            receipt = dict(dispatch=uid, assignment=uid, parent="f"*32, task=uid, responsibility=role)
            self.receipts.append(receipt)
            self.usage.append(dict(receipt, attempt_id=f"{i:064x}", status="succeeded", kind="primary",
                                   classified_tier=tier, decision_reason="complexity", backend="test",
                                   prompt_tokens=100, cache_read_input_tokens=60, output_tokens=output,
                                   reasoning_tokens=2, recorded_cost_usd=0.1, allowance_usd=0.03, billed_usd=0))
        self.usage.insert(2, dict(self.usage[2], attempt_id="e"*64, output_tokens=5, status="attempt_failed",
                                  backend="fallback-source", fallback_depth=0))
        self.usage[3]["retry_index"] = 1
        self.usage.append(dict(self.usage[3]))

    def report(self):
        return reconcile(self.receipts, self.usage)

    def test_exact(self):
        r = self.report()
        self.assertTrue(r["complete"])
        self.assertEqual((r["attempts"], r["duplicates"], r["failed_attempts"]), (5, 1, 1))
        self.assertEqual((r["output_tokens"], r["reasoning_in_output"], r["cache_read_input_tokens"]), (100, 10, 300))
        self.assertEqual((r["lower_output"], r["tiered_output"], r["lower_share"]), (75, 100, 0.75))
        self.assertEqual(r["by_role"], {"planning": 10, "worker": 75, "review": 15})
        self.assertEqual((r["recorded_cost_usd"], r["allowance_usd"], r["billed_usd"]), (0.5, 0.15, 0))
        self.assertEqual(len(r["by_parent"]), 1)
        workers = r["role_tiers"]["worker"]
        self.assertEqual(workers["by_tier"], {"SIMPLE": 30, "MEDIUM": 45})
        self.assertEqual((workers["lower_output"], workers["tiered_output"], workers["lower_share"]), (75, 75, 1))
        self.assertEqual(r["role_tiers"]["planning"]["lower_share"], 0)

    def test_missing_worker(self):
        self.usage.pop(1)
        r = self.report()
        self.assertEqual(r["missing_dispatches"], [self.receipts[1]["dispatch"]])
        self.assertFalse(r["complete"])
        self.assertIsNone(r["lower_share"])
        self.assertIsNone(r["role_tiers"]["worker"]["lower_share"])
        self.assertIsNone(r["recorded_cost_usd"])

    def test_missing_failure(self):
        self.usage.pop(2)
        self.assertFalse(self.report()["complete"])

    def test_no_invented_coverage(self):
        for key in ("attempt_id", "classified_tier", "output_tokens", "decision_reason", "assignment", "backend"):
            with self.subTest(key=key):
                original = self.usage[0].pop(key)
                r = self.report()
                self.assertFalse(r["complete"])
                self.assertIsNone(r["recorded_cost_usd"])
                self.usage[0][key] = original

    def test_conflicting_duplicate(self):
        self.usage[-1]["output_tokens"] = 9000
        self.assertFalse(self.report()["complete"])

    def test_unreported_cost_is_unknown(self):
        self.usage[0].pop("billed_usd")
        self.assertIsNone(self.report()["billed_usd"])
        self.assertIsNone(reconcile([], [])["lower_share"])

    def test_failure_then_missing_success_and_duplicate_clock(self):
        self.usage[-1]["at"] = "different"
        self.assertTrue(self.report()["complete"])
        self.assertEqual(self.report()["additional_attempts"], 1)
        self.usage = self.usage[:3] + self.usage[4:5]
        r = self.report()
        self.assertEqual(r["failed_dispatches"], [self.receipts[2]["dispatch"]])
        self.assertFalse(r["complete"])
        self.assertIsNone(r["recorded_cost_usd"])

    def test_classifier_output_in_total_only(self):
        self.usage.append(dict(self.usage[0], attempt_id="a"*64, responsibility="classifier",
                               decision_reason="tier_selection", kind="classifier", classified_tier=None))
        r = self.report()
        self.assertEqual((r["output_tokens"], r["tiered_output"], r["uncategorized_output"]), (110, 100, 10))
        self.assertEqual(r["by_assignment"][self.receipts[0]["assignment"]], 20)
        self.assertEqual(r["lower_share"], 0.75)

    def test_foreign_assignment_and_impossible_counts(self):
        for field, value in [("parent", "e"*32), ("assignment", "e"*32), ("cache_read_input_tokens", 999),
                             ("reasoning_tokens", 11), ("responsibility", "worker"), ("output_tokens", False)]:
            with self.subTest(field=field):
                original = self.usage[0][field]
                self.usage[0][field] = value
                self.assertIsNone(self.report()["lower_share"])
                self.usage[0][field] = original
