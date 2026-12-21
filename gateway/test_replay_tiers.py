"""Regression tests for the offline tier policy and its JSON entry point."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from .replay_tiers import TIERS, main, replay
else:
    from replay_tiers import TIERS, main, replay


CAPTURED = "2026-12-21T12:00:00Z"
RENEWAL = "2026-12-21T17:00:00Z"


def route(alias, model, kind, price):
    row = {"id": alias, "model": model, "kind": kind, "status": "available",
           "price": {"usd_per_task": price, "source": "fixture workload"}}
    if kind == "included":
        row.update(allowance="shared", units_per_task=1)
    return row


def snapshot():
    return {
        "schema": 1, "account": "local-test-account", "captured_at": CAPTURED,
        "aa": {"version": "v1", "as_of": "2026-12-20T00:00:00Z", "source": "fixture AA export",
               "scores": {"model-a-1": 50, "model-b-2": 53, "model-c-3": 90}},
        "roster": [route("unlimited", "model-a-1", "unlimited", 0),
                   route("included", "model-b-2", "included", 0),
                   route("paid", "model-c-3", "paid", 0.25)],
        "allowances": {"shared": {"remaining_units": 100, "valid_until": RENEWAL, "source": "fixture meter"}},
        "paid_budget": {"remaining_usd": 0.25, "valid_until": RENEWAL, "source": "fixture budget"},
    }


class ReplayTests(unittest.TestCase):
    def assert_all(self, report, route_id):
        self.assertEqual(report["tiers"], {tier: [route_id] if route_id else [] for tier in TIERS})

    def test_comparable_quality_prefers_unlimited_but_ten_points_can_win(self):
        data = snapshot()
        report = replay(data, CAPTURED)
        self.assert_all(report, "unlimited")
        self.assertEqual(report["paid_held_in_reserve"], ["paid"])
        data["aa"]["scores"]["model-b-2"] = 60
        report = replay(data, CAPTURED)
        self.assert_all(report, "included")
        self.assertEqual(report["decisions"]["SIMPLE"]["ranking"][0]["aa_model"], "model-b-2")

    def test_price_change_flips_simple_but_not_reasoning(self):
        data = snapshot()
        data["aa"]["scores"]["model-b-2"] = 60
        data["roster"][0]["price"]["usd_per_task"] = 0.01
        data["roster"][1]["price"]["usd_per_task"] = 0.01
        self.assert_all(replay(data, CAPTURED), "included")
        data["roster"][1]["price"]["usd_per_task"] = 0.10
        report = replay(data, CAPTURED)
        self.assertEqual(report["tiers"]["SIMPLE"], ["unlimited"])
        self.assertEqual(report["tiers"]["REASONING"], ["included"])
        self.assertEqual(report["decisions"]["SIMPLE"]["ranking"][1]["price_penalty"], 4)

    def test_aa_version_reversal_for_same_roster(self):
        data = snapshot()
        data["aa"]["scores"]["model-b-2"] = 60
        self.assert_all(replay(data, CAPTURED), "included")
        revised = deepcopy(data)
        revised["aa"].update(version="v2", scores={"model-a-1": 42, "model-b-2": 32, "model-c-3": 82})
        report = replay(revised, CAPTURED)
        self.assert_all(report, "unlimited")
        self.assertEqual(report["aa_version"], "v2")
        self.assertEqual(report["decisions"]["REASONING"]["ranking"][0]["aa"], 42)

    def test_outage_is_not_a_quality_downgrade(self):
        data = snapshot()
        data["aa"]["scores"].update({"model-a-1": 1, "model-b-2": 95})
        self.assert_all(replay(data, CAPTURED), "included")
        data["roster"][1]["status"] = "outage"
        report = replay(data, CAPTURED)
        self.assert_all(report, "unlimited")
        self.assertEqual(report["excluded"], {"included": ["outage"]})
        self.assertEqual(report["decisions"]["COMPLEX"]["ranking"][0]["aa"], 1)

    def test_allowance_pressure_exhaustion_and_renewal(self):
        data = snapshot()
        data["aa"]["scores"]["model-b-2"] = 60
        pool = data["allowances"]["shared"]
        pool["remaining_units"] = 1
        report = replay(data, CAPTURED)
        self.assertEqual(report["tiers"]["SIMPLE"], ["unlimited"])
        self.assertEqual(report["tiers"]["REASONING"], ["included"])
        self.assertEqual(report["decisions"]["SIMPLE"]["ranking"][1]["task_capacity"], 1)
        data["roster"][1]["units_per_task"] = 2
        report = replay(data, CAPTURED)
        self.assert_all(report, "unlimited")
        self.assertEqual(report["excluded"]["included"], ["allowance_exhausted_for_task"])
        report = replay(data, RENEWAL)
        self.assertEqual(report["excluded"]["included"], ["allowance_window_closed_needs_new_snapshot"])
        renewed = deepcopy(data)
        renewed["captured_at"] = RENEWAL
        renewed["allowances"]["shared"].update(remaining_units=100, valid_until="2026-12-21T22:00:00Z")
        del renewed["paid_budget"]
        self.assert_all(replay(renewed, RENEWAL), "included")

    def test_paid_is_only_a_budget_checked_fallback(self):
        data = snapshot()
        for row in data["roster"][:2]:
            row["status"] = "outage"
        report = replay(data, CAPTURED)
        self.assert_all(report, "paid")
        self.assertEqual(report["pool"], "paid_fallback")
        data["paid_budget"]["remaining_usd"] = 0.24
        report = replay(data, CAPTURED)
        self.assert_all(report, None)
        self.assertEqual(report["excluded"]["paid"], ["over_paid_budget"])
        self.assertEqual(report["decisions"]["SIMPLE"]["reason"], "no_eligible_route")
        self.assertEqual(replay(data, RENEWAL)["excluded"]["paid"],
                         ["paid_budget_window_closed_needs_new_snapshot"])
        del data["paid_budget"]
        self.assertEqual(replay(data, CAPTURED)["excluded"]["paid"], ["missing_paid_budget"])

    def test_missing_evidence_is_not_assumed_free_or_available(self):
        data = snapshot()
        del data["roster"][0]["model"]
        del data["roster"][0]["price"]
        del data["roster"][1]["units_per_task"]
        data["roster"][2]["status"] = "unknown"
        report = replay(data, CAPTURED)
        self.assert_all(report, None)
        self.assertEqual(report["excluded"], {
            "unlimited": ["missing_model_evidence", "missing_task_price"],
            "included": ["missing_allowance_evidence"], "paid": ["availability_unknown"],
        })

    def test_unmatched_rolling_and_ambiguous_model_evidence_do_not_select(self):
        data = snapshot()
        data["roster"][0]["model"] = "Model_A_1"
        data["aa"]["scores"]["model.a.1"] = 90
        data["roster"][1]["model"] = "model-b-latest"
        data["roster"][2]["model"] = "model-c-2"
        report = replay(data, CAPTURED)
        self.assert_all(report, None)
        self.assertEqual(report["excluded"], {"unlimited": ["ambiguous"],
                                             "included": ["rolling_alias_unverified"],
                                             "paid": ["unmatched"]})

    def test_one_eligible_route_can_fill_every_tier(self):
        data = snapshot()
        data["roster"] = [data["roster"][0]]
        data["aa"]["scores"]["model-a-1"] = 0
        report = replay(data, CAPTURED)
        self.assert_all(report, "unlimited")
        for decision in report["decisions"].values():
            self.assertEqual(decision["reason"], "only_eligible_route_in_pool")

    def test_ties_and_report_order_do_not_depend_on_roster_order(self):
        data = snapshot()
        data["roster"].append(route("alpha", "model-a-1", "unlimited", 0))
        report = replay(data, CAPTURED)
        self.assert_all(report, "alpha")
        self.assertEqual(report["decisions"]["SIMPLE"]["reason"], "tied_score_lexical_route_id")
        data["roster"].reverse()
        self.assertEqual(json.dumps(report), json.dumps(replay(data, CAPTURED)))

    def test_invalid_snapshot_or_evidence_is_rejected(self):
        data = snapshot()
        for at in ("2026-12-22T12:00:01Z", "2026-12-21T11:59:59Z", "2026-12-21T12:00:00"):
            with self.subTest(at=at), self.assertRaises(ValueError):
                replay(data, at)
        for as_of in ("2026-08-20T00:00:00Z", "2026-12-21T13:00:00Z"):
            invalid = deepcopy(data)
            invalid["aa"]["as_of"] = as_of
            with self.subTest(as_of=as_of), self.assertRaises(ValueError):
                replay(invalid, CAPTURED)
        data["roster"].append(data["roster"][0])
        with self.assertRaisesRegex(ValueError, "duplicate roster ID"):
            replay(data, CAPTURED)

    def test_cli_report_and_duplicate_json_key_rejection(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            out, err = StringIO(), StringIO()
            argv = ["replay_tiers.py", "--snapshot", str(path), "--at", CAPTURED]
            with patch("sys.argv", argv), redirect_stdout(out), redirect_stderr(err):
                path.write_text(json.dumps(snapshot()), encoding="utf-8")
                main()
                self.assert_all(json.loads(out.getvalue()), "unlimited")
                self.assertEqual(err.getvalue(), "")
                out.seek(0)
                out.truncate()
                path.write_text('{"account":"one","account":"two"}', encoding="utf-8")
                with self.assertRaises(SystemExit) as raised:
                    main()
                self.assertEqual(raised.exception.code, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertIn("Duplicate JSON object key", err.getvalue())


if __name__ == "__main__":
    unittest.main()
