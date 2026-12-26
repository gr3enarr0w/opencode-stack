"""Focused tests for explicit OpenCode Go shared percentage allowance accounting."""
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from delivery_accounting import reconcile as delivery_reconcile
from go_allowance import reconcile, whole_percent, window_bounds


def plan(**overrides):
    row = {
        "account": "personal", "plan": "go-plus", "effective_from": "2026-01-01",
        "source": "operator fixture", "models": {"a": "60", "b": "400"},
    }
    row.update(overrides)
    return row


def request(ident="r1", **overrides):
    row = {"id": ident, "account": "personal", "plan": "go-plus", "model": "a",
           "at": "2026-01-10T12:00:00Z"}
    row.update(overrides)
    return row


def by_window(report, kind):
    return [row for row in report["meters"] if row["window"] == kind]


def by_provider_window(report, kind):
    return [row for row in report["provider_windows"] if row["window"] == kind]


class GoAllowanceTests(unittest.TestCase):
    def test_mandatory_example_across_models_sums_unrounded(self):
        report = reconcile({
            "plans": [plan()],
            "requests": [
                request("r1", model="a", list_cost_usd="0.60"),
                request("r2", model="b", list_cost_usd="4"),
            ],
        })
        first, second = report["requests"]
        self.assertEqual(Decimal(first["allowance_fraction"]), Decimal("0.01"))
        self.assertEqual(Decimal(second["allowance_fraction"]), Decimal("0.01"))
        self.assertEqual(Decimal(first["allowance_percent"]), Decimal("1"))
        self.assertEqual(first["dashboard_percent"], 1)
        self.assertEqual(first["basis"], "list_cost_ratio")
        self.assertEqual(Decimal(first["cash_usd"]), 0)
        self.assertEqual(report["windows"], {"5h": "20%", "weekly": "50%", "monthly": "100%"})
        monthly, = by_window(report, "monthly")
        self.assertEqual(monthly["request_count"], 2)
        self.assertEqual(monthly["unknown_count"], 0)
        self.assertEqual(Decimal(monthly["used_fraction"]), Decimal("0.02"))
        self.assertEqual(Decimal(monthly["used_percent"]), Decimal("2"))
        self.assertEqual(monthly["dashboard_percent"], 2)
        self.assertEqual(Decimal(monthly["cap_fraction"]), Decimal("1"))
        self.assertEqual(Decimal(monthly["remaining_fraction"]), Decimal("0.98"))
        self.assertEqual(Decimal(monthly["list_cost_usd"]["total"]), Decimal("4.6"))
        self.assertEqual(Decimal(monthly["cash_usd"]["total"]), 0)
        self.assertEqual(Decimal(monthly["overage_usd"]["total"]), 0)
        self.assertEqual(monthly["overage_usd"]["unknown_count"], 0)
        self.assertEqual(monthly["by_model"], [
            {"model": "a", "request_count": 1, "unknown_count": 0,
             "used_fraction": "0.01", "used_percent": "1", "known_used_fraction": "0.01"},
            {"model": "b", "request_count": 1, "unknown_count": 0,
             "used_fraction": "0.01", "used_percent": "1", "known_used_fraction": "0.01"},
        ])
        five_hour, weekly = by_window(report, "5h")[0], by_window(report, "weekly")[0]
        self.assertEqual(Decimal(five_hour["cap_fraction"]), Decimal("0.2"))
        self.assertEqual(Decimal(five_hour["cap_percent"]), Decimal("20"))
        self.assertEqual(Decimal(five_hour["remaining_fraction"]), Decimal("0.18"))
        self.assertEqual(Decimal(weekly["cap_fraction"]), Decimal("0.5"))
        self.assertEqual(Decimal(weekly["cap_percent"]), Decimal("50"))
        self.assertEqual(Decimal(weekly["remaining_fraction"]), Decimal("0.48"))

    def test_small_nonzero_fraction_rounds_to_zero_dashboard_without_becoming_zero(self):
        report = reconcile({
            "plans": [plan()],
            "requests": [request(list_cost_usd="0.0006")],
        })
        row = report["requests"][0]
        fraction = Decimal(row["allowance_fraction"])
        self.assertGreater(fraction, 0)
        self.assertEqual(row["allowance_percent"], "0.001")
        self.assertEqual(row["dashboard_percent"], 0)
        self.assertTrue(report["meters"][0]["estimate_only"])
        self.assertEqual(report["meters"][0]["provider_reset_bounds"], "unknown")
        monthly, = by_window(report, "monthly")
        self.assertGreater(Decimal(monthly["used_fraction"]), 0)
        self.assertEqual(monthly["dashboard_percent"], 0)
        self.assertEqual(Decimal(monthly["remaining_fraction"]),
                         Decimal("1") - Decimal(monthly["used_fraction"]))
        self.assertLess(Decimal(monthly["remaining_fraction"]), Decimal("1"))
        self.assertFalse(monthly["exceeded"])
        self.assertEqual(whole_percent(0), 0)

    def test_tiny_usage_preserves_exact_percent_and_sum(self):
        report = reconcile({
            "plans": [plan(models={"a": "60", "b": "200"})],
            "requests": [
                request("r1", model="a", list_cost_usd="0.0000432"),
                request("r2", model="b", list_cost_usd="0.00002865"),
            ],
        })
        first, second = report["requests"]
        self.assertEqual(Decimal(first["allowance_fraction"]),
                         Decimal("0.0000432") / Decimal("60"))
        self.assertEqual(Decimal(second["allowance_fraction"]),
                         Decimal("0.00002865") / Decimal("200"))
        self.assertEqual(first["dashboard_percent"], 0)
        self.assertEqual(second["dashboard_percent"], 0)
        monthly, = by_window(report, "monthly")
        self.assertEqual(monthly["used_percent"], "0.000086325")
        self.assertEqual(Decimal(monthly["used_fraction"]),
                         Decimal("0.000086325") / Decimal("100"))
        self.assertEqual(monthly["dashboard_percent"], 0)
        self.assertFalse(monthly["exceeded"])

    def test_midnight_epoch_anchored_5h_buckets_do_not_overlap(self):
        report = reconcile({
            "plans": [plan()],
            "requests": [
                request("late", at="2026-01-20T23:59:00Z", list_cost_usd="0.60"),
                request("after-midnight", at="2026-01-21T00:01:00Z",
                        list_cost_usd="0.60"),
                request("next-slot", at="2026-01-21T04:01:00Z", list_cost_usd="0.60"),
            ],
        })
        five_hour = sorted(by_window(report, "5h"),
                           key=lambda row: row["window_start"])
        self.assertEqual(len(five_hour), 2)
        self.assertEqual(five_hour[0]["window_start"], "2026-01-20T23:00:00Z")
        self.assertEqual(five_hour[0]["window_end"], "2026-01-21T04:00:00Z")
        self.assertEqual(five_hour[0]["request_count"], 2)
        self.assertEqual(five_hour[1]["window_start"], "2026-01-21T04:00:00Z")
        self.assertEqual(five_hour[1]["window_end"], "2026-01-21T09:00:00Z")
        self.assertEqual(five_hour[1]["request_count"], 1)
        for earlier, later in zip(five_hour, five_hour[1:]):
            self.assertLessEqual(earlier["window_end"], later["window_start"])
        start, end = window_bounds("5h", datetime.fromisoformat(
            "2026-01-20T23:59:00+00:00"))
        self.assertEqual((start.isoformat(), end.isoformat()),
                         ("2026-01-20T23:00:00+00:00", "2026-01-21T04:00:00+00:00"))
        for row in five_hour:
            self.assertTrue(row["estimate_only"])
            self.assertEqual(row["bounds_status"], "local_estimate")
            self.assertEqual(row["provider_reset_bounds"], "unknown")
        for row in by_provider_window(report, "5h"):
            self.assertIsNone(row["window_start"])
            self.assertIsNone(row["window_end"])
            self.assertEqual(row["bounds_status"], "unknown")
            self.assertIsNone(row["used_fraction"])
            self.assertIsNone(row["remaining_fraction"])

    def test_provider_windows_use_explicit_timezone_aware_operator_bounds(self):
        report = reconcile({
            "plans": [plan(
                models={"a": "60"},
                reset_bounds={
                    "5h": [
                        {"start": "2026-01-20T18:00:00-05:00",
                         "end": "2026-01-20T23:00:00-05:00"},
                        {"start": "2026-01-21T04:00:00Z",
                         "end": "2026-01-21T09:00:00Z"},
                    ],
                    "monthly": {"start": "2026-01-01T00:00:00-05:00",
                                "end": "2026-02-01T00:00:00-05:00"},
                },
            )],
            "requests": [
                request("r1", at="2026-01-20T23:59:00Z", list_cost_usd="0.60"),
                request("r2", at="2026-01-21T00:01:00Z", list_cost_usd="1.20"),
                request("r3", at="2026-01-21T04:01:00Z", list_cost_usd="0.60"),
            ],
        })
        five_hour = by_provider_window(report, "5h")
        self.assertEqual(len(five_hour), 2)
        first, second = five_hour
        self.assertFalse(first["estimate_only"])
        self.assertEqual(first["bounds_status"], "explicit")
        self.assertEqual(first["bounds_source"], "operator_plan")
        self.assertEqual(first["window_start"], "2026-01-20T23:00:00Z")
        self.assertEqual(first["window_end"], "2026-01-21T04:00:00Z")
        self.assertEqual(first["request_count"], 2)
        self.assertEqual(Decimal(first["used_percent"]), Decimal("3"))
        self.assertEqual(second["window_start"], "2026-01-21T04:00:00Z")
        self.assertEqual(second["window_end"], "2026-01-21T09:00:00Z")
        self.assertEqual(second["request_count"], 1)
        monthly, = by_provider_window(report, "monthly")
        self.assertEqual(monthly["window_start"], "2026-01-01T05:00:00Z")
        self.assertEqual(monthly["window_end"], "2026-02-01T05:00:00Z")
        weekly, = by_provider_window(report, "weekly")
        self.assertIsNone(weekly["window_start"])
        self.assertEqual(weekly["bounds_status"], "unknown")
        self.assertIsNone(weekly["used_fraction"])
        self.assertEqual(report["requests"][0]["provider_windows"]["5h"][
            "window_start"], "2026-01-20T23:00:00Z")
        self.assertEqual(report["requests"][0]["provider_windows"]["weekly"][
            "bounds_status"], "unknown")

    def test_provider_bounds_reject_naive_or_overlapping_resets(self):
        for bounds in (
            {"5h": {"start": "2026-01-20T23:00:00",
                    "end": "2026-01-21T04:00:00Z"}},
            {"5h": [
                {"start": "2026-01-20T23:00:00Z",
                 "end": "2026-01-21T04:00:00Z"},
                {"start": "2026-01-21T03:00:00Z",
                 "end": "2026-01-21T08:00:00Z"},
            ]},
        ):
            with self.subTest(bounds=bounds), self.assertRaises(ValueError):
                reconcile({
                    "plans": [plan(reset_bounds=bounds)],
                    "requests": [request(list_cost_usd="0.60")],
                })

    def test_whole_percent_meter_sums_before_display(self):
        report = reconcile({
            "plans": [plan()],
            "requests": [
                request("r1", at="2026-01-10T12:00:00Z", list_cost_usd="0.24"),
                request("r2", at="2026-01-10T12:01:00Z", list_cost_usd="0.24"),
            ],
        })
        self.assertEqual([row["dashboard_percent"] for row in report["requests"]], [0, 0])
        monthly, = by_window(report, "monthly")
        self.assertEqual(Decimal(monthly["used_percent"]), Decimal("0.8"))
        self.assertEqual(monthly["dashboard_percent"], 1)

    def test_plan_change_keeps_versions_separate_and_requires_active_plan(self):
        report = reconcile({
            "plans": [
                plan(effective_from="2026-01-01", effective_to="2026-02-01",
                     models={"a": "60"}),
                plan(effective_from="2026-02-01", models={"a": "120"}),
            ],
            "requests": [
                request("old", at="2026-01-20T12:00:00Z", list_cost_usd="0.60"),
                request("new", at="2026-02-05T12:00:00Z", list_cost_usd="0.60"),
                request("before", at="2025-12-31T12:00:00Z", list_cost_usd="0.60"),
            ],
        })
        old, new, before = report["requests"]
        self.assertEqual(old["plan_effective_from"], "2026-01-01")
        self.assertEqual(Decimal(old["allowance_fraction"]), Decimal("0.01"))
        self.assertEqual(new["plan_effective_from"], "2026-02-01")
        self.assertEqual(Decimal(new["allowance_fraction"]), Decimal("0.005"))
        self.assertIsNone(before["allowance_fraction"])
        self.assertEqual(before["issues"], ["no_active_plan"])
        monthly = by_window(report, "monthly")
        self.assertEqual(len(monthly), 2)
        self.assertEqual([row["plan_effective_from"] for row in monthly],
                         ["2026-01-01", "2026-02-01"])
        self.assertEqual([Decimal(row["used_fraction"]) for row in monthly],
                         [Decimal("0.01"), Decimal("0.005")])
        with self.assertRaises(ValueError):
            reconcile({
                "plans": [plan(effective_from="2026-01-01"),
                          plan(effective_from="2026-02-01", models={"a": "120"})],
                "requests": [],
            })

    def test_separate_5h_weekly_monthly_resets_and_caps(self):
        report = reconcile({
            "plans": [plan(models={"a": "60"})],
            "requests": [
                request("r1", at="2026-01-05T01:00:00Z", list_cost_usd="0.60"),
                request("r2", at="2026-01-05T06:00:00Z", list_cost_usd="1.20"),
                request("r3", at="2026-01-12T01:00:00Z", list_cost_usd="0.60"),
                request("r4", at="2026-02-02T01:00:00Z", list_cost_usd="0.60"),
            ],
        })
        five_hour = by_window(report, "5h")
        weekly = by_window(report, "weekly")
        monthly = by_window(report, "monthly")
        self.assertEqual((len(five_hour), len(weekly), len(monthly)), (4, 3, 2))
        self.assertEqual(five_hour[0]["window_start"], "2026-01-04T22:00:00Z")
        self.assertEqual(five_hour[0]["window_end"], "2026-01-05T03:00:00Z")
        self.assertEqual(five_hour[1]["window_start"], "2026-01-05T03:00:00Z")
        self.assertEqual(five_hour[1]["window_end"], "2026-01-05T08:00:00Z")
        self.assertEqual(Decimal(five_hour[0]["used_percent"]), Decimal("1"))
        self.assertEqual(Decimal(five_hour[1]["used_percent"]), Decimal("2"))
        self.assertEqual(weekly[0]["window_start"], "2026-01-05T00:00:00Z")
        self.assertEqual(weekly[0]["window_end"], "2026-01-12T00:00:00Z")
        self.assertEqual(Decimal(weekly[0]["used_percent"]), Decimal("3"))
        self.assertEqual(Decimal(weekly[1]["used_percent"]), Decimal("1"))
        self.assertEqual(monthly[0]["window_start"], "2026-01-01T00:00:00Z")
        self.assertEqual(monthly[0]["window_end"], "2026-02-01T00:00:00Z")
        self.assertEqual(Decimal(monthly[0]["used_percent"]), Decimal("4"))
        self.assertEqual(Decimal(monthly[1]["used_percent"]), Decimal("1"))
        for row in five_hour:
            self.assertEqual(Decimal(row["cap_fraction"]), Decimal("0.2"))
        for row in weekly:
            self.assertEqual(Decimal(row["cap_fraction"]), Decimal("0.5"))
        for row in monthly:
            self.assertEqual(Decimal(row["cap_fraction"]), Decimal("1"))

    def test_provider_normalized_allowance_uses_explicit_matching_denominator(self):
        report = reconcile({
            "plans": [plan(models={"a": "60"}, normalized_monthly_limit="1000")],
            "requests": [
                request("r1", list_cost_usd="0.60", **{"opencode.allowance": "10"}),
                request("r2", list_cost_usd="0.60",
                        **{"opencode.allowance": "10", "opencode.allowance_denominator": "500"}),
                request("r3", list_cost_usd="0.60", opencode_allowance="20"),
            ],
        })
        first, mismatch, second = report["requests"]
        self.assertEqual(first["basis"], "provider_normalized")
        self.assertEqual(Decimal(first["allowance_fraction"]), Decimal("0.01"))
        self.assertEqual(Decimal(first["reconciliation_delta_fraction"]), 0)
        self.assertEqual(Decimal(first["list_cost_fraction"]), Decimal("0.01"))
        self.assertEqual(mismatch["basis"], "unknown")
        self.assertIsNone(mismatch["allowance_fraction"])
        self.assertIn("denominator_mismatch", mismatch["issues"])
        self.assertEqual(Decimal(second["allowance_fraction"]), Decimal("0.02"))

    def test_provider_normalized_missing_denominator_never_divides_by_model_retail_limit(self):
        report = reconcile({
            "plans": [plan(models={"a": "60"})],
            "requests": [request(list_cost_usd="0.60", **{"opencode.allowance": "4"})],
        })
        row = report["requests"][0]
        self.assertIsNone(row["allowance_fraction"])
        self.assertEqual(row["basis"], "unknown")
        self.assertIn("missing_allowance_denominator", row["issues"])
        self.assertEqual(Decimal(row["list_cost_fraction"]), Decimal("0.01"))
        monthly, = by_window(report, "monthly")
        self.assertIsNone(monthly["used_fraction"])
        self.assertEqual(monthly["unknown_count"], 1)
        self.assertEqual(Decimal(monthly["known_used_fraction"]), 0)

        mixed = reconcile({
            "plans": [plan(models={"a": "60"})],
            "requests": [
                request("r1", opencode_allowance="10", allowance_denominator="1000"),
                request("r2", opencode_allowance="10", allowance_denominator="500"),
            ],
        })
        self.assertEqual(Decimal(mixed["requests"][0]["allowance_fraction"]), Decimal("0.01"))
        self.assertIn("denominator_mismatch", mixed["requests"][1]["issues"])
        self.assertIsNone(mixed["requests"][1]["allowance_fraction"])

    def test_missing_normalized_denominator_reports_local_list_estimate_separately(self):
        report = reconcile({
            "plans": [plan(models={"a": "60", "b": "200"})],
            "requests": [
                request("r1", model="a", list_cost_usd="0.0000432",
                        **{"opencode.allowance": "0.0001728"}),
                request("r2", model="b", list_cost_usd="0.00002865",
                        **{"opencode.allowance": "0.00003438"}),
            ],
        })
        first, second = report["requests"]
        for row in (first, second):
            self.assertIsNone(row["allowance_fraction"])
            self.assertIsNone(row["allowance_percent"])
            self.assertIsNone(row["dashboard_percent"])
            self.assertEqual(row["basis"], "unknown")
            self.assertIn("missing_allowance_denominator", row["issues"])
            self.assertEqual(row["local_estimate_dashboard_percent"], 0)
        self.assertEqual(Decimal(first["list_cost_fraction"]),
                         Decimal("0.0000432") / Decimal("60"))
        self.assertEqual(Decimal(second["list_cost_fraction"]),
                         Decimal("0.00002865") / Decimal("200"))
        self.assertEqual(first["local_estimate_percent"], "0.000072")
        self.assertEqual(second["local_estimate_percent"], "0.000014325")

        monthly, = by_window(report, "monthly")
        self.assertIsNone(monthly["used_fraction"])
        self.assertIsNone(monthly["used_percent"])
        self.assertIsNone(monthly["dashboard_percent"])
        self.assertEqual(monthly["unknown_count"], 2)
        self.assertEqual(Decimal(monthly["known_used_fraction"]), 0)
        self.assertEqual(monthly["local_estimate_percent"], "0.000086325")
        self.assertEqual(Decimal(monthly["local_estimate_fraction"]),
                         Decimal("0.000086325") / Decimal("100"))
        self.assertEqual(monthly["local_estimate_dashboard_percent"], 0)
        self.assertEqual(monthly["local_estimate_unknown_count"], 0)
        provider_monthly, = by_provider_window(report, "monthly")
        self.assertEqual(provider_monthly["local_estimate_percent"], "0.000086325")
        self.assertEqual(provider_monthly["local_estimate_dashboard_percent"], 0)
        self.assertIsNone(provider_monthly["used_percent"])

    def test_provider_and_model_meter_reconciliation_delta(self):
        report = reconcile({
            "plans": [plan(models={"a": "60"})],
            "requests": [request(
                list_cost_usd="0.60",
                opencode_allowance="0.30", allowance_denominator="60",
            )],
        })
        row = report["requests"][0]
        self.assertEqual(Decimal(row["allowance_fraction"]), Decimal("0.005"))
        self.assertEqual(Decimal(row["list_cost_fraction"]), Decimal("0.01"))
        self.assertEqual(Decimal(row["reconciliation_delta_fraction"]), Decimal("-0.005"))
        monthly, = by_window(report, "monthly")
        self.assertEqual(Decimal(monthly["used_fraction"]), Decimal("0.005"))
        self.assertEqual(Decimal(monthly["known_used_percent"]), Decimal("0.5"))
        self.assertEqual(monthly["local_estimate_percent"], "1")
        self.assertEqual(Decimal(monthly["local_estimate_fraction"]), Decimal("0.01"))

    def test_accounts_and_plans_never_merge(self):
        report = reconcile({
            "plans": [
                plan(account="personal", plan="go-plus"),
                plan(account="work", plan="go-plus"),
                plan(account="personal", plan="go-lite", models={"a": "30"}),
            ],
            "requests": [
                request("r1", account="personal", plan="go-plus", list_cost_usd="0.60"),
                request("r2", account="work", plan="go-plus", list_cost_usd="0.60"),
                request("r3", account="personal", plan="go-lite", list_cost_usd="0.60"),
            ],
        })
        monthly = by_window(report, "monthly")
        self.assertEqual(len(monthly), 3)
        scopes = [(row["account"], row["plan"], Decimal(row["used_fraction"]))
                  for row in monthly]
        self.assertEqual(scopes, [
            ("personal", "go-lite", Decimal("0.02")),
            ("personal", "go-plus", Decimal("0.01")),
            ("work", "go-plus", Decimal("0.01")),
        ])

    def test_shared_windows_attribute_tasks_and_keep_missing_unknown(self):
        report = reconcile({
            "plans": [plan(
                models={"a": "60", "b": "400"},
                reset_bounds={"monthly": {
                    "start": "2026-01-01T00:00:00Z",
                    "end": "2026-02-01T00:00:00Z",
                }},
            )],
            "requests": [
                request("r1", task="task-a", list_cost_usd="0.60"),
                request("r2", task="task-a", at="2026-01-10T12:05:00Z",
                        list_cost_usd="1.20"),
                request("r3", task="task-b", model="b", list_cost_usd="4"),
                request("r4", list_cost_usd="0.60"),
                request("r5", task="task-unknown", list_cost_usd="0.60",
                        **{"opencode.allowance": "4"}),
            ],
        })
        self.assertEqual(report["requests"][0]["task"], "task-a")
        self.assertIsNone(report["requests"][3]["task"])
        monthly, = by_window(report, "monthly")
        tasks = {row["task"]: row for row in monthly["by_task"]}
        self.assertEqual(list(tasks), ["task-a", "task-b", "task-unknown", None])
        self.assertEqual((tasks["task-a"]["request_count"],
                          Decimal(tasks["task-a"]["used_fraction"]),
                          Decimal(tasks["task-a"]["known_used_fraction"])),
                         (2, Decimal("0.03"), Decimal("0.03")))
        self.assertEqual(Decimal(tasks["task-a"]["list_cost_usd"]["total"]), Decimal("1.8"))
        self.assertEqual(Decimal(tasks["task-a"]["cash_usd"]["total"]), 0)
        self.assertEqual(Decimal(tasks["task-a"]["overage_usd"]["total"]), 0)
        self.assertEqual(Decimal(tasks["task-b"]["used_fraction"]), Decimal("0.01"))
        self.assertEqual(Decimal(tasks[None]["used_fraction"]), Decimal("0.01"))
        unknown = tasks["task-unknown"]
        self.assertEqual((unknown["request_count"], unknown["unknown_count"]), (1, 1))
        self.assertIsNone(unknown["used_fraction"])
        self.assertIsNone(unknown["used_percent"])
        self.assertEqual(Decimal(unknown["known_used_fraction"]), 0)
        self.assertEqual(Decimal(unknown["local_estimate_fraction"]), Decimal("0.01"))
        self.assertEqual(Decimal(unknown["list_cost_usd"]["total"]), Decimal("0.60"))
        self.assertIsNone(monthly["used_fraction"])
        self.assertEqual(Decimal(monthly["known_used_fraction"]), Decimal("0.05"))

        provider, = by_provider_window(report, "monthly")
        provider_tasks = {row["task"]: row for row in provider["by_task"]}
        self.assertEqual(provider["bounds_status"], "explicit")
        self.assertEqual(Decimal(provider_tasks["task-a"]["used_fraction"]), Decimal("0.03"))
        self.assertIsNone(provider_tasks["task-unknown"]["used_fraction"])

        local_small, = by_window(report, "5h")
        provider_small, = by_provider_window(report, "5h")
        self.assertEqual(Decimal(local_small["by_task"][0]["used_fraction"]), Decimal("0.03"))
        self.assertIsNone(provider_small["by_task"][0]["used_fraction"])
        self.assertEqual(Decimal(provider_small["by_task"][0]["known_used_fraction"]),
                         Decimal("0.03"))

    def test_explicit_overage_is_cash_and_not_counted_again_as_allowance(self):
        report = reconcile({
            "plans": [plan(models={"a": "60"})],
            "requests": [
                request("allowance", list_cost_usd="0.60"),
                request("overage", billing="overage", list_cost_usd="6",
                        cash_usd="0.70", overage_usd="0.50"),
            ],
        })
        allowance, overage = report["requests"]
        self.assertEqual(Decimal(allowance["allowance_fraction"]), Decimal("0.01"))
        self.assertEqual(overage["allowance_fraction"], "0")
        self.assertEqual(overage["basis"], "overage")
        self.assertEqual(Decimal(overage["list_cost_usd"]), Decimal("6"))
        self.assertEqual(Decimal(overage["cash_usd"]), Decimal("0.70"))
        self.assertEqual(Decimal(overage["overage_usd"]), Decimal("0.50"))
        monthly, = by_window(report, "monthly")
        self.assertEqual(Decimal(monthly["used_fraction"]), Decimal("0.01"))
        self.assertEqual(Decimal(monthly["local_estimate_percent"]), Decimal("1"))
        self.assertEqual(Decimal(monthly["cash_usd"]["total"]), Decimal("0.70"))
        self.assertEqual(Decimal(monthly["overage_usd"]["total"]), Decimal("0.50"))
        self.assertEqual(Decimal(monthly["list_cost_usd"]["total"]), Decimal("6.6"))

        only_overage = reconcile({
            "plans": [plan(models={"a": "60"})],
            "requests": [request("o", billing="overage", list_cost_usd="6",
                                 overage_usd="0.50")],
        })["requests"][0]
        self.assertEqual(only_overage["allowance_fraction"], "0")
        self.assertEqual(Decimal(only_overage["cash_usd"]), Decimal("0.50"))

        missing = reconcile({
            "plans": [plan(models={"a": "60"})],
            "requests": [request("o", billing="overage", list_cost_usd="6")],
        })
        self.assertIsNone(missing["requests"][0]["cash_usd"])
        self.assertIn("missing_cash", missing["requests"][0]["issues"])
        self.assertIsNone(by_window(missing, "monthly")[0]["cash_usd"]["total"])

    def test_missing_data_is_unknown_and_zero_usage_is_known(self):
        unknown = reconcile({
            "plans": [plan(models={"a": "60"})],
            "requests": [
                request("missing-cost"),
                request("missing-model", model="not-in-plan", list_cost_usd="1"),
            ],
        })
        by_id = {row["id"]: row for row in unknown["requests"]}
        self.assertIsNone(by_id["missing-cost"]["allowance_fraction"])
        self.assertIn("missing_list_cost", by_id["missing-cost"]["issues"])
        self.assertIsNone(by_id["missing-model"]["allowance_fraction"])
        self.assertIn("missing_model_limit", by_id["missing-model"]["issues"])
        monthly, = by_window(unknown, "monthly")
        self.assertIsNone(monthly["used_fraction"])
        self.assertIsNone(monthly["dashboard_percent"])
        self.assertIsNone(monthly["remaining_fraction"])
        self.assertIsNone(monthly["exceeded"])
        self.assertEqual(monthly["unknown_count"], 2)
        self.assertEqual(Decimal(monthly["known_used_fraction"]), 0)

        zero = reconcile({
            "plans": [plan(models={"a": "60"})],
            "requests": [request("zero", list_cost_usd="0")],
        })
        row = zero["requests"][0]
        self.assertEqual(row["allowance_fraction"], "0")
        self.assertEqual(Decimal(row["cash_usd"]), 0)
        monthly, = by_window(zero, "monthly")
        self.assertEqual(monthly["used_fraction"], "0")
        self.assertEqual(monthly["unknown_count"], 0)
        self.assertEqual(Decimal(monthly["remaining_fraction"]), Decimal("1"))

    def test_invalid_inputs_fail_explicitly(self):
        for document in [
            {"plans": [plan(models={"a": "-1"})], "requests": []},
            {"plans": [plan(models={"a": "60", "b": "400"}, currency="EUR")], "requests": []},
            {"plans": [plan()], "requests": [request(list_cost_usd="-1")]},
            {"plans": [plan()], "requests": [request(billing="unknown")]},
            {"plans": [plan()], "requests": [request(), request()]},
        ]:
            with self.subTest(document=document):
                with self.assertRaises(ValueError):
                    reconcile(document)

    def test_delivery_accounting_optional_go_allowance_input(self):
        uid = "1" * 32
        receipt = dict(dispatch=uid, assignment=uid, parent="f" * 32, task=uid,
                       responsibility="worker")
        usage = dict(receipt, attempt_id="2" * 64, status="succeeded", kind="primary",
                     classified_tier="SIMPLE", decision_reason="complexity", backend="test",
                     prompt_tokens=10, cache_read_input_tokens=0, cache_write_input_tokens=0,
                     output_tokens=5, reasoning_tokens=0, recorded_cost_usd=0.0,
                     allowance_usd=0.0, billed_usd=0, list_cost_usd=0)
        document = {
            "plans": [plan()],
            "requests": [
                request("r1", model="a", list_cost_usd="0.60"),
                request("r2", model="b", list_cost_usd="4"),
            ],
        }
        without = delivery_reconcile([receipt], [usage])
        self.assertNotIn("go_allowance", without)
        with_input = delivery_reconcile([receipt], [usage], go_allowance=document)
        self.assertTrue(with_input["complete"])
        monthly = [row for row in with_input["go_allowance"]["meters"]
                   if row["window"] == "monthly"][0]
        self.assertEqual(Decimal(monthly["used_percent"]), Decimal("2"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            from_path = delivery_reconcile([receipt], [usage], go_allowance=path)
            self.assertEqual(from_path["go_allowance"], with_input["go_allowance"])

    def test_delivery_accounting_joins_go_task_without_replacing_debits(self):
        uid = "9" * 32
        receipt = dict(dispatch=uid, assignment=uid, parent="f" * 32, task=uid,
                       responsibility="worker")
        usage = dict(receipt, attempt_id="8" * 64, status="succeeded", kind="primary",
                     classified_tier="SIMPLE", decision_reason="complexity", backend="test",
                     prompt_tokens=10, cache_read_input_tokens=0, cache_write_input_tokens=0,
                     output_tokens=5, reasoning_tokens=0, recorded_cost_usd=0.0,
                     allowance_usd=0.0, billed_usd=0, list_cost_usd=0)
        document = {
            "plans": [plan(models={"a": "60"}, normalized_monthly_limit="1000")],
            "requests": [request("r1", task=uid, model="a", list_cost_usd="0.60",
                                 opencode_allowance="10", allowance_denominator="1000")],
        }
        report = delivery_reconcile([receipt], [usage], go_allowance=document)
        monthly = [row for row in report["go_allowance"]["meters"]
                   if row["window"] == "monthly"][0]
        joined = {row["task"]: row for row in monthly["by_task"]}[uid]
        self.assertEqual(Decimal(joined["used_fraction"]), Decimal("0.01"))
        self.assertEqual(Decimal(joined["list_cost_usd"]["total"]), Decimal("0.6"))
        self.assertEqual(Decimal(joined["cash_usd"]["total"]), 0)
        fields = report["by_task"][uid]["fields"]
        self.assertEqual(fields["allowance_usd"],
                         {"known_count": 1, "missing_count": 0, "total": 0})
        self.assertEqual(fields["list_cost_usd"],
                         {"known_count": 1, "missing_count": 0, "total": 0})
        self.assertEqual(fields["billed_usd"],
                         {"known_count": 1, "missing_count": 0, "total": 0})

    def test_cli_reconciles_mandatory_example(self):
        document = {
            "plans": [plan()],
            "requests": [
                request("r1", model="a", list_cost_usd="0.60"),
                request("r2", model="b", list_cost_usd="4"),
            ],
        }
        cli = Path(__file__).with_name("go_allowance.py").resolve()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            result = subprocess.run([sys.executable, str(cli), str(path)], cwd=tmp,
                                    capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        output = json.loads(result.stdout)
        monthly = [row for row in output["meters"] if row["window"] == "monthly"][0]
        self.assertEqual(Decimal(monthly["used_percent"]), Decimal("2"))


if __name__ == "__main__":
    unittest.main()
