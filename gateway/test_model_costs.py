"""Exercise the offline reconciliation command with local synthetic fixtures."""

from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CLI = Path(__file__).with_name("model_costs.py").resolve()
SCOPE = {"pool": "synthetic", "account": "acct", "period": "2026-01", "currency": "USD"}


def attempt(charge_id, **overrides):
    return {**SCOPE, "charge_id": charge_id, "task": "task", "source": "synthetic-log",
            "model": "a", "date": "2026-01-05", "status": "ok", **overrides}


def rate(model="a", effective_date="2026-01-01", **terms):
    return {"model": model, "currency": "USD", "effective_date": effective_date, **terms}


class ModelCostsCommandTests(unittest.TestCase):
    def command(self, document):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(json.dumps(document), encoding="utf-8")
            return subprocess.run([sys.executable, str(CLI), str(fixture)], cwd=tmp,
                                  capture_output=True, text=True, timeout=10)

    def report(self, **document):
        result = self.command(document)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def assert_total(self, row, kind, expected):
        total = row["debits"][kind]
        self.assertIsInstance(total["total"], str)
        self.assertEqual(Decimal(total["total"]), Decimal(expected))
        self.assertEqual(total["unknown_count"], 0)

    def test_retry_rate_change_fee_once_and_rollups(self):
        counts = {"uncached_input": 10, "cache_read": 20, "cache_write": 3,
                  "visible_output": 5, "reasoning": 2}
        prices = {"uncached_input": "0.01", "cache_read": "0.002", "cache_write": "0.03",
                  "visible_output": "0.04", "reasoning": "0.06"}
        report = self.report(
            rates=[rate(effective_date="2026-01-20", per_token=prices, per_request="0.10"),
                   rate(per_token=prices, per_request="0.05")],
            accounts=[{**SCOPE, "discount": "0.5",
                       "fixed_fee": {"list": "2", "gateway": "2", "confirmed": "2"}}],
            attempts=[attempt("failed", status="failed", counts=counts, confirmed_debit="0.31"),
                      attempt("retry", date="2026-01-20", counts=counts, confirmed_debit="0.34"),
                      attempt("feb", date="2026-02-05", period="2026-02", counts=counts)])
        failed, retry, feb = report["attempts"]
        self.assertEqual(failed["status"], "failed")
        for row, expected, effective in [(failed, "0.60", "2026-01-01"), (retry, "0.65", "2026-01-20")]:
            self.assertEqual(row["rate_effective_date"], effective)
            self.assertEqual(row["source"], "synthetic-log")
            self.assertEqual(Decimal(row["debits"]["list"]), Decimal(expected))
        self.assertIsNone(feb["debits"]["gateway"])
        self.assertIsNone(report["by_account_period"][1]["fixed_fee"])
        account = report["by_account_period"][0]
        self.assert_total(account, "list", "3.25")
        self.assert_total(account, "gateway", "2.625")
        self.assert_total(account, "confirmed", "2.65")
        for dimension in ("model", "task"):
            rows = report[f"by_{dimension}"]
            self.assertEqual([row["period"] for row in rows], ["2026-01", "2026-02"])
            self.assert_total(rows[0], "list", "1.25")
            self.assert_total(rows[0], "gateway", "0.625")
            self.assert_total(rows[0], "confirmed", "0.65")

    def test_missing_debits_remain_unknown_and_confirmed_zero_is_known(self):
        report = self.report(
            rates=[rate(per_token={"uncached_input": "0.01", "cache_read": 0})],
            accounts=[{**SCOPE, "discount": 0, "plan": {"kind": "dollars", "budget": "300"}}],
            attempts=[attempt("missing-count", counts={"cache_write": 0, "visible_output": 0, "reasoning": 0}),
                      attempt("zero", counts={"uncached_input": 0, "cache_write": 0, "visible_output": 0,
                                             "reasoning": 0}, confirmed_debit=0),
                      attempt("missing-rate", model="b", confirmed_debit="1.25")])
        missing, zero, unpriced = report["attempts"]
        self.assertEqual(missing["debits"], {"list": None, "gateway": None, "confirmed": None})
        self.assertEqual(zero["debits"], {"list": "0", "gateway": "0", "confirmed": "0"})
        self.assertIsNone(unpriced["rate_effective_date"])
        self.assertIsNone(unpriced["debits"]["list"])
        account = report["by_account_period"][0]
        self.assertEqual(account["debits"]["confirmed"],
                         {"total": None, "known_subtotal": "1.25", "unknown_count": 1})
        self.assertIsNone(account["plan"]["remaining"])
        self.assertEqual(account["plan"]["spend"]["unknown_count"], 2)

    def test_shared_allowance_sums_normalized_model_usage(self):
        report = self.report(
            accounts=[{**SCOPE, "plan": {"kind": "allowance", "limits": {"a": 60, "b": 400}}}],
            attempts=[attempt("a1", allowance_units="0.6"), attempt("b1", model="b", allowance_units=4)])
        plan = report["by_account_period"][0]["plan"]
        self.assertEqual(Decimal(plan["used_percent"]), Decimal("2"))
        self.assertEqual(plan["unknown_count"], 0)

    def test_shared_dollars_uses_full_half_and_free_model_prices(self):
        report = self.report(
            rates=[rate(model, per_request="1", per_token={key: 0 for key in
                         ("uncached_input", "cache_read", "cache_write", "visible_output", "reasoning")})
                   for model in ("full", "half", "free")],
            accounts=[{**SCOPE, "discount": 0, "model_discounts": {"half": "0.50", "free": 1},
                       "fixed_fee": {"gateway": 10}, "plan": {"kind": "dollars", "budget": "300"}}],
            attempts=[attempt(model, model=model, allowance_units=1) for model in ("full", "half", "free")])
        account = report["by_account_period"][0]
        self.assertEqual(Decimal(account["plan"]["remaining"]), Decimal("298.50"))
        self.assertEqual(Decimal(account["plan"]["spend"]["total"]), Decimal("1.50"))
        self.assert_total(account, "gateway", "11.50")

    def test_decimal_calculation_does_not_round(self):
        fixture = self.report(
            rates=[rate(per_token={"uncached_input": "0.000000000000000000000001"})],
            accounts=[{**SCOPE, "discount": "0.000000000000000000000001"}],
            attempts=[attempt("exact", counts={"uncached_input": 123456789012345678901234,
                                               "cache_read": 0, "cache_write": 0, "visible_output": 0,
                                               "reasoning": 0})])
        self.assertEqual(fixture["attempts"][0]["debits"]["gateway"],
                         "0.123456789012345678901233876543210987654321098766")

    def test_duplicate_charge_ids_fail_even_across_accounts(self):
        result = self.command({"attempts": [attempt("same"), attempt("same", account="other")]})
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("duplicate charge_id: same", result.stderr)

    def test_overlapping_token_counter_is_refused(self):
        result = self.command({"attempts": [attempt("a1", counts={"input": 25, "cache_read": 5})]})
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("unknown counts field: input", result.stderr)


if __name__ == "__main__":
    unittest.main()
