"""Reconcile concurrent assignments, retries, duplicate callbacks and missing evidence."""
import json
import unittest

from delivery_accounting import reconcile


def evidence(seed, task):
    uid = f"{seed:032x}"
    receipt = dict(dispatch=uid, assignment=uid, parent="f"*32, task=task, responsibility="worker")
    usage = dict(receipt, attempt_id=f"{seed:064x}", status="succeeded", kind="primary",
                 classified_tier="SIMPLE", decision_reason="complexity", backend="test",
                 prompt_tokens=10, cache_read_input_tokens=0, cache_write_input_tokens=0,
                 output_tokens=5, reasoning_tokens=0, recorded_cost_usd=0.0,
                 allowance_usd=0.0, billed_usd=0, list_cost_usd=0)
    return receipt, usage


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
                                   reasoning_tokens=2, recorded_cost_usd=0.1, allowance_usd=0.03,
                                   billed_usd=0, list_cost_usd=0.2))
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
        self.assertEqual((r["recorded_cost_usd"], r["allowance_usd"], r["billed_usd"],
                          r["list_cost_usd"]), (0.5, 0.15, 0, 1.0))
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

    def test_by_task_partial_coverage_and_genuine_zero(self):
        zero, partial, absent = "a"*32, "b"*32, "c"*32
        r1, u1 = evidence(1, zero)
        for name in ("prompt_tokens", "cache_read_input_tokens", "cache_write_input_tokens",
                     "output_tokens", "reasoning_tokens"):
            u1[name] = 0
        r2, u2 = evidence(2, partial)
        u2.update(prompt_tokens=100, output_tokens=0)
        r3, u3 = evidence(3, partial)
        u3["prompt_tokens"] = 40
        u3.pop("output_tokens")
        u3.pop("recorded_cost_usd")
        r4, _ = evidence(4, absent)
        report = reconcile([r1, r2, r3, r4], [u1, u2, u3])
        self.assertEqual(list(report["by_task"]), sorted([zero, partial, absent]))
        self.assertEqual(report["by_task"][zero]["fields"]["prompt_tokens"],
                         {"known_count": 1, "missing_count": 0, "total": 0})
        self.assertEqual(report["by_task"][zero]["fields"]["recorded_cost_usd"],
                         {"known_count": 1, "missing_count": 0, "total": 0})
        self.assertEqual(report["by_task"][partial]["attempts"], 2)
        self.assertEqual(report["by_task"][partial]["dispatches"], 2)
        self.assertEqual(report["by_task"][partial]["fields"]["prompt_tokens"],
                         {"known_count": 2, "missing_count": 0, "total": 140})
        self.assertEqual(report["by_task"][partial]["fields"]["output_tokens"],
                         {"known_count": 1, "missing_count": 1, "total": None})
        self.assertEqual(report["by_task"][partial]["fields"]["recorded_cost_usd"],
                         {"known_count": 1, "missing_count": 1, "total": None})
        self.assertEqual(report["by_task"][partial]["fields"]["billed_usd"],
                         {"known_count": 2, "missing_count": 0, "total": 0})
        self.assertEqual(report["by_task"][absent]["attempts"], 0)
        self.assertEqual(report["by_task"][absent]["missing_dispatches"], [r4["dispatch"]])
        self.assertEqual(report["by_task"][absent]["fields"]["output_tokens"],
                         {"known_count": 0, "missing_count": 0, "total": None})
        json.dumps(report)

    def test_lead_adviser_fixed_primaries_and_worker_auto_fallback_reconcile(self):
        base = dict(status="succeeded", kind="primary", prompt_tokens=20,
                    cache_read_input_tokens=0, cache_write_input_tokens=0,
                    output_tokens=10, reasoning_tokens=1, recorded_cost_usd=0.1,
                    allowance_usd=0.02, billed_usd=0, list_cost_usd=0.2)
        receipts, usage = [], []

        def add(seed, role, task, **fields):
            uid = f"{seed:032x}"
            receipt = dict(dispatch=uid, assignment=uid, parent="f" * 32, task=task,
                           responsibility=role)
            row = {**receipt, "attempt_id": f"{seed:064x}", **base, **fields}
            receipts.append(receipt)
            usage.append(row)
            return row

        add(1, "lead", "a" * 32, model="sol", deployment="sol",
            deployment_id="lead-deploy", backend="openai/gpt-6.2-sol",
            reasoning_effort="medium", classified_tier=None, decision_reason=None,
            fallback_depth=0)
        add(2, "adviser", "a" * 32, model="astra", deployment="astra",
            deployment_id="adviser-deploy", backend="openai/gpt-6.3-astra",
            reasoning_effort=None, classified_tier=None, decision_reason=None,
            fallback_depth=0)
        failed = add(3, "worker", "b" * 32, model="auto", deployment="light",
                     deployment_id="light-deploy", backend="openai/fixture-light",
                     reasoning_effort="high", classified_tier="MEDIUM",
                     decision_reason="complexity", fallback_depth=0,
                     status="attempt_failed", output_tokens=4)
        usage.append(dict(failed, attempt_id=f"{4:064x}", status="succeeded",
                          deployment="deep", deployment_id="deep-deploy",
                          backend="openai/fixture-deep", output_tokens=16,
                          fallback_depth=1))
        report = reconcile(receipts, usage)
        self.assertTrue(report["complete"])
        self.assertEqual(report["problems"], {})
        self.assertEqual(report["dispatches"], 3)
        self.assertEqual((report["attempts"], report["failed_attempts"],
                          report["additional_attempts"]), (4, 1, 1))
        self.assertEqual(report["by_role"], {"lead": 10, "adviser": 10, "worker": 20})
        self.assertEqual(report["by_tier"], {"MEDIUM": 20})
        self.assertEqual(set(report["role_tiers"]), {"worker"})
        self.assertEqual((report["tiered_output"], report["uncategorized_output"]), (20, 20))
        worker = report["by_task"]["b" * 32]
        self.assertEqual((worker["dispatches"], worker["attempts"],
                          worker["failed_attempts"], worker["additional_attempts"]),
                         (1, 2, 1, 1))
        self.assertEqual(worker["fields"]["output_tokens"],
                         {"known_count": 2, "missing_count": 0, "total": 20})

    def test_fixed_primary_exemption_does_not_cover_auto_or_invalid_rows(self):
        cases = (
            ("auto", {}, {"unknown_tier": 1, "missing_attribution": 1}),
            ("work", {}, {"unknown_tier": 1, "missing_attribution": 1}),
            ("sol", {"decision_reason": "unknown"}, {"missing_attribution": 1}),
            ("sol", {"classified_tier": "BOGUS"}, {"unknown_tier": 1}),
            ("astra", {"backend": ""}, {"missing_attribution": 1}),
        )
        for index, (model, changes, expected) in enumerate(cases, 60):
            with self.subTest(model=model, changes=changes):
                receipt, usage = evidence(index, "9" * 32)
                receipt["responsibility"] = usage["responsibility"] = "lead"
                usage.update(model=model, classified_tier=None, decision_reason=None)
                usage.update(changes)
                report = reconcile([receipt], [usage])
                self.assertFalse(report["complete"])
                for name, count in expected.items():
                    self.assertEqual(report["problems"].get(name), count)

    def test_provider_list_cost_zero_and_unknown_are_distinct(self):
        zero, partial = "7"*32, "8"*32
        r1, u1 = evidence(30, zero)
        u1.update(list_cost_usd=0, billed_usd=0)
        r2, u2 = evidence(31, partial)
        u2.update(list_cost_usd=0.4, billed_usd=0.1)
        r3, u3 = evidence(32, partial)
        u3.pop("list_cost_usd")
        report = reconcile([r1, r2, r3], [u1, u2, u3])
        self.assertEqual(report["by_task"][zero]["fields"]["list_cost_usd"],
                         {"known_count": 1, "missing_count": 0, "total": 0})
        self.assertEqual(report["by_task"][partial]["fields"]["list_cost_usd"],
                         {"known_count": 1, "missing_count": 1, "total": None})
        self.assertEqual(report["by_task"][partial]["fields"]["billed_usd"],
                         {"known_count": 2, "missing_count": 0, "total": 0.1})
        self.assertIsNone(report["list_cost_usd"])

    def test_by_task_failed_attempts_retries_and_isolation(self):
        first, second, absent, exhausted = "d"*32, "e"*32, "f"*32, "1"*32
        r1, failed = evidence(5, first)
        failed.update(status="attempt_failed", output_tokens=5)
        retried = dict(failed, attempt_id=f"{6:064x}", status="succeeded",
                       output_tokens=30, retry_index=1)
        r2, only_failed = evidence(7, second)
        only_failed.update(status="attempt_failed", output_tokens=0)
        r3, _ = evidence(8, absent)
        r4, retry_gap = evidence(9, exhausted)
        retry_gap.update(status="attempt_failed", retry_index=2)
        leak = dict(retried, task="PRIVATE_TASK_MARKER", attempt_id="a"*64)
        report = reconcile([r1, r2, r3, r4], [failed, retried, only_failed, retry_gap, leak])
        self.assertEqual(report["by_task"][first]["attempts"], 2)
        self.assertEqual(report["by_task"][first]["failed_attempts"], 1)
        self.assertEqual(report["by_task"][first]["additional_attempts"], 1)
        self.assertEqual(report["by_task"][first]["failed_dispatches"], [])
        self.assertEqual(report["by_task"][first]["fields"]["output_tokens"],
                         {"known_count": 2, "missing_count": 0, "total": 35})
        self.assertEqual(report["by_task"][second]["attempts"], 1)
        self.assertEqual(report["by_task"][second]["failed_attempts"], 1)
        self.assertEqual(report["by_task"][second]["additional_attempts"], 0)
        self.assertEqual(report["by_task"][second]["failed_dispatches"], [r2["dispatch"]])
        self.assertEqual(report["by_task"][absent]["missing_dispatches"], [r3["dispatch"]])
        self.assertEqual(report["by_task"][exhausted]["failed_attempts"], 1)
        self.assertEqual(report["by_task"][exhausted]["failed_dispatches"], [r4["dispatch"]])
        self.assertEqual(report["problems"]["missing_failed_attempt"], 1)
        self.assertNotIn("PRIVATE_TASK_MARKER", report["by_task"])
        self.assertNotIn("PRIVATE_TASK_MARKER", json.dumps(report))

    def test_by_task_duplicates_count_once(self):
        report = self.report()
        duplicated = self.receipts[2]["task"]
        entry = report["by_task"][duplicated]
        self.assertEqual((entry["attempts"], entry["additional_attempts"]), (2, 1))
        self.assertEqual(entry["fields"]["output_tokens"],
                         {"known_count": 2, "missing_count": 0, "total": 45})
        self.assertEqual(report["by_task"][self.receipts[0]["task"]]["attempts"], 1)

    def test_by_task_incomplete_attempt_set_suppresses_only_that_task(self):
        partial, intact, absent = "2"*32, "3"*32, "4"*32
        r1, u1 = evidence(10, partial)
        u1.update(billed_usd=0.01, recorded_cost_usd=0.01)
        r2, _ = evidence(11, partial)
        r3, u3 = evidence(12, intact)
        u3.update(billed_usd=0.02, output_tokens=7)
        r4, _ = evidence(13, absent)
        report = reconcile([r1, r2, r3, r4], [u1, u3])
        self.assertFalse(report["complete"])
        entry = report["by_task"][partial]
        self.assertEqual(len(entry["missing_dispatches"]), 1)
        self.assertEqual((entry["dispatches"], entry["attempts"]), (2, 1))
        self.assertEqual(entry["fields"]["billed_usd"],
                         {"known_count": 1, "missing_count": 0, "total": None})
        self.assertEqual(entry["fields"]["output_tokens"],
                         {"known_count": 1, "missing_count": 0, "total": None})
        self.assertEqual(report["by_task"][intact]["fields"]["billed_usd"],
                         {"known_count": 1, "missing_count": 0, "total": 0.02})
        self.assertEqual(report["by_task"][intact]["fields"]["output_tokens"],
                         {"known_count": 1, "missing_count": 0, "total": 7})
        self.assertEqual(report["by_task"][absent]["attempts"], 0)
        self.assertEqual(report["by_task"][absent]["fields"]["billed_usd"],
                         {"known_count": 0, "missing_count": 0, "total": None})

    def test_by_task_missing_retry_attempt_suppresses_only_that_task(self):
        gap_task, intact = "5"*32, "6"*32
        r1, u1 = evidence(20, gap_task)
        u1.update(status="attempt_failed", retry_index=2, billed_usd=0.05)
        r2, u2 = evidence(21, intact)
        u2.update(billed_usd=0.07)
        report = reconcile([r1, r2], [u1, u2])
        self.assertEqual(report["problems"]["missing_failed_attempt"], 1)
        self.assertFalse(report["complete"])
        entry = report["by_task"][gap_task]
        self.assertEqual((entry["dispatches"], entry["attempts"], entry["failed_attempts"],
                          entry["failed_dispatches"]), (1, 1, 1, [r1["dispatch"]]))
        self.assertEqual(entry["fields"]["billed_usd"],
                         {"known_count": 1, "missing_count": 0, "total": None})
        self.assertEqual(entry["fields"]["output_tokens"],
                         {"known_count": 1, "missing_count": 0, "total": None})
        self.assertEqual(report["by_task"][intact]["fields"]["billed_usd"],
                         {"known_count": 1, "missing_count": 0, "total": 0.07})
        self.assertEqual(report["by_task"][intact]["fields"]["output_tokens"],
                         {"known_count": 1, "missing_count": 0, "total": 5})
