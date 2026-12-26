"""Offline regressions for snapshot delivery and assignment publication."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from . import refresh_tiers
    from .test_replay_tiers import CAPTURED, RENEWAL, TIERS, route, snapshot
else:
    import refresh_tiers
    from test_replay_tiers import CAPTURED, RENEWAL, TIERS, route, snapshot


class RefreshTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.snapshot = Path(directory.name) / "snapshot.json"
        self.output = Path(directory.name) / "assignments.json"
        self.data = snapshot()

    def deliver(self, at=CAPTURED, rejected=False):
        self.snapshot.write_text(json.dumps(self.data), encoding="utf-8")
        return self.cli(at, rejected)

    def cli(self, at, rejected=False):
        argv = ["refresh_tiers.py", "--snapshot", str(self.snapshot), "--output", str(self.output), "--at", at]
        with patch("sys.argv", argv), redirect_stdout(StringIO()) as stdout:
            if rejected:
                with self.assertRaises(SystemExit) as raised:
                    refresh_tiers.main()
                self.assertEqual(raised.exception.code, 2)
            else:
                refresh_tiers.main()
        result = json.loads(stdout.getvalue())
        if self.output.exists():
            self.assertEqual(self.artifact()["tiers"], result["tiers"])
        return result

    def artifact(self):
        return json.loads(self.output.read_text(encoding="utf-8"))

    def assert_targets(self, result, target):
        self.assertEqual(result["tiers"], {tier: [target] if target else [] for tier in TIERS})

    def test_cli_release_price_and_no_change(self):
        self.data["aa"]["scores"]["model-b-2"] = 60
        result = self.deliver()
        self.assertEqual(result["status"], "updated")
        self.assert_targets(result, "included")

        with patch.object(refresh_tiers, "publish") as publish:
            self.assertEqual(self.deliver()["status"], "unchanged")
            publish.assert_not_called()

        self.data["roster"][1]["price"]["usd_per_task"] = 0.10
        result = self.deliver()
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["tiers"]["SIMPLE"], ["unlimited"])
        self.assertEqual(result["tiers"]["REASONING"], ["included"])

        self.data["roster"][1]["price"]["usd_per_task"] = 0
        self.assert_targets(self.deliver(), "included")
        self.data["roster"].append(route("new-unlimited", "model-a-2", "unlimited", 0))
        self.data["aa"]["scores"]["model-a-2"] = 70
        result = self.deliver()
        self.assertEqual(result["status"], "updated")
        self.assert_targets(result, "new-unlimited")
        scores = json.loads(self.artifact()["last_good"]["snapshot_json"])["aa"]["scores"]
        self.assertEqual(scores["model-a-1"], 50)

        self.data["aa"]["version"] = "v2"
        result = self.deliver()
        self.assertEqual(result["status"], "updated")
        self.assert_targets(result, "new-unlimited")
        self.assertEqual(self.deliver()["status"], "unchanged")

    def test_cli_outage_balance_and_verified_renewal(self):
        self.data["aa"]["scores"]["model-b-2"] = 60
        self.assert_targets(self.deliver(), "included")
        self.data["roster"][0]["status"] = "outage"
        pool = self.data["allowances"]["shared"]
        pool["remaining_units"] = 0
        result = self.deliver()
        self.assert_targets(result, "paid")
        self.assertEqual(result["pool"], "paid_fallback")
        self.assertEqual(result["excluded"], {"unlimited": ["outage"],
                                              "included": ["allowance_exhausted_for_task"]})
        budget = self.data["paid_budget"]
        budget["remaining_usd"] = 0.24
        self.assert_targets(self.deliver(), None)
        expired = self.cli(RENEWAL)  # No new delivery is needed for a window to close.
        self.assert_targets(expired, None)
        self.assertEqual(expired["excluded"]["included"], ["allowance_window_closed_needs_new_snapshot"])
        self.data["captured_at"] = RENEWAL
        pool.update(remaining_units=100, valid_until="2026-12-21T22:00:00Z")
        budget["valid_until"] = pool["valid_until"]
        self.assert_targets(self.deliver(RENEWAL), "included")

    def test_cli_roster_change_across_allowance_exhaustion_and_reset(self):
        self.data["aa"]["scores"]["model-b-2"] = 60
        self.assert_targets(self.deliver(), "included")

        pool = self.data["allowances"]["shared"]
        pool["remaining_units"] = 0
        result = self.deliver()
        self.assert_targets(result, "unlimited")
        self.assertEqual(result["excluded"], {"included": ["allowance_exhausted_for_task"]})

        # A new release joins the roster while the allowance is exhausted. The
        # refresh must score the changed roster instead of retaining the old target.
        self.data["roster"].append(route("new-unlimited", "model-a-2", "unlimited", 0))
        self.data["aa"]["scores"]["model-a-2"] = 52
        result = self.deliver()
        self.assertEqual(result["status"], "updated")
        self.assert_targets(result, "new-unlimited")
        self.assertEqual(result["excluded"], {"included": ["allowance_exhausted_for_task"]})

        # Letting the old balance window close does not refill the meter.
        expired = self.cli(RENEWAL)
        self.assert_targets(expired, "new-unlimited")
        self.assertEqual(expired["excluded"], {
            "included": ["allowance_window_closed_needs_new_snapshot"],
            "paid": ["paid_budget_window_closed_needs_new_snapshot"],
        })

        # A verified reset plus another roster change recomputes from scratch and
        # preserves the previous release's score.
        self.data["captured_at"] = RENEWAL
        pool.update(remaining_units=100, valid_until="2026-12-21T22:00:00Z")
        self.data["paid_budget"]["valid_until"] = pool["valid_until"]
        self.data["roster"][1] = route("included-v2", "model-b-3", "included", 0)
        self.data["aa"]["scores"]["model-b-3"] = 65
        result = self.deliver(RENEWAL)
        self.assertEqual(result["status"], "updated")
        self.assert_targets(result, "included-v2")
        self.assertEqual(result["excluded"], {})
        self.assertEqual(result["pool"], "nonpaid")
        self.assertEqual(result["reasons"]["SIMPLE"], "highest_relative_score")
        scores = json.loads(self.artifact()["last_good"]["snapshot_json"])["aa"]["scores"]
        self.assertEqual(scores, {"model-a-1": 50, "model-a-2": 52,
                                  "model-b-2": 60, "model-b-3": 65, "model-c-3": 90})

    def test_rejected_evidence_keeps_last_good_but_checks_current_access(self):
        for row in self.data["roster"][:2]:
            row["status"] = "outage"
        self.assert_targets(self.deliver(), "paid")
        last_good = self.artifact()["last_good"]
        del self.data["aa"]["scores"]["model-c-3"]
        result = self.deliver(rejected=True)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("Incomplete evidence for paid", result["error"])
        self.assert_targets(result, "paid")
        self.assertEqual(result["reasons"]["SIMPLE"], "last_good_route_still_eligible")
        self.data["paid_budget"]["remaining_usd"] = 0.24
        result = self.deliver(rejected=True)
        self.assert_targets(result, None)
        self.assertEqual(result["reasons"]["SIMPLE"], "over_paid_budget")
        self.data["paid_budget"]["remaining_usd"] = 0.25
        self.data["roster"][2]["status"] = "outage"
        result = self.deliver(rejected=True)
        self.assert_targets(result, None)
        self.assertEqual(result["reasons"]["SIMPLE"], "outage")
        self.snapshot.write_text('{"aa":{},"aa":{}}', encoding="utf-8")
        self.assert_targets(self.cli(CAPTURED, rejected=True), None)
        self.assertEqual(self.artifact()["last_good"], last_good)
        self.data = snapshot()
        self.assert_targets(self.deliver(), "unlimited")

    def test_refresh_time_cannot_roll_back_last_accepted_mapping(self):
        self.data["aa"]["scores"]["model-b-2"] = 60
        self.assert_targets(self.deliver(), "included")
        closed = self.cli(RENEWAL)
        self.assertEqual(closed["status"], "updated")
        self.assert_targets(closed, "unlimited")
        before = self.output.read_bytes()
        last_good = self.artifact()["last_good"]
        with self.assertRaisesRegex(ValueError, "predates last accepted"):
            refresh_tiers.refresh(self.snapshot, self.output, CAPTURED)
        self.assertEqual(self.output.read_bytes(), before)
        argv = ["refresh_tiers.py", "--snapshot", str(self.snapshot), "--output", str(self.output), "--at", CAPTURED]
        with patch("sys.argv", argv), redirect_stderr(StringIO()) as stderr:
            with self.assertRaises(SystemExit) as raised:
                refresh_tiers.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("predates last accepted", stderr.getvalue())
        self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(self.artifact()["last_good"], last_good)

    def test_guarded_rejection_preserves_eligible_nonpaid_and_checks_changed_target(self):
        self.assert_targets(self.deliver(), "unlimited")
        last_good = self.artifact()["last_good"]
        del self.data["roster"][1]["units_per_task"]
        result = self.deliver(rejected=True)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("Incomplete evidence for included", result["error"])
        self.assert_targets(result, "unlimited")
        self.assertEqual(result["reasons"]["SIMPLE"], "last_good_route_still_eligible")
        self.assertEqual(self.artifact()["last_good"], last_good)

        self.data = snapshot()
        self.assert_targets(self.deliver(), "unlimited")
        last_good = self.artifact()["last_good"]
        self.data["roster"][0]["model"] = "model-a-2"
        result = self.deliver(rejected=True)
        self.assertEqual(result["status"], "rejected")
        self.assert_targets(result, None)
        self.assertEqual(result["reasons"]["SIMPLE"], "deployment_removed_or_changed")
        self.assertEqual(self.artifact()["last_good"], last_good)

    def test_guarded_rejection_holds_paid_target_for_reserve_or_unverified_nonpaid(self):
        for row in self.data["roster"][:2]:
            row["status"] = "outage"
        self.assert_targets(self.deliver(), "paid")
        last_good = self.artifact()["last_good"]
        self.data["roster"][1]["status"] = "available"
        del self.data["roster"][1]["price"]
        result = self.deliver(rejected=True)
        self.assertEqual(result["status"], "rejected")
        self.assert_targets(result, None)
        self.assertEqual(result["reasons"]["SIMPLE"], "nonpaid_access_unverified")
        self.assertEqual(self.artifact()["last_good"], last_good)

        self.data = snapshot()
        for row in self.data["roster"][:2]:
            row["status"] = "outage"
        self.assert_targets(self.deliver(), "paid")
        last_good = self.artifact()["last_good"]
        self.data["roster"][0]["status"] = "available"
        self.data["roster"][1]["status"] = "outage"
        del self.data["roster"][1]["price"]
        result = self.deliver(rejected=True)
        self.assertEqual(result["status"], "rejected")
        self.assert_targets(result, None)
        self.assertEqual(result["reasons"]["SIMPLE"], "paid_held_in_reserve")
        self.assertEqual(self.artifact()["last_good"], last_good)

    def test_incomplete_first_delivery_does_not_publish(self):
        del self.data["roster"][0]["price"]
        self.assert_targets(self.deliver(rejected=True), None)
        self.assertFalse(self.output.exists())

    def test_tied_scores_use_lexical_id_and_single_route_fills_every_tier(self):
        self.data["roster"] = [self.data["roster"][0]]
        result = self.deliver()
        self.assertEqual(result["status"], "updated")
        self.assert_targets(result, "unlimited")
        self.assertEqual(set(result["reasons"].values()), {"only_eligible_route_in_pool"})

        self.data["roster"].append(route("alpha", "model-a-1", "unlimited", 0))
        result = self.deliver()
        self.assertEqual(result["status"], "updated")
        self.assert_targets(result, "alpha")
        self.assertEqual(set(result["reasons"].values()), {"tied_score_lexical_route_id"})

    def test_missing_score_for_new_release_rejects_without_changing_mapped_release(self):
        self.assert_targets(self.deliver(), "unlimited")
        last_good = self.artifact()["last_good"]
        self.data["roster"].append(route("new-unlimited", "model-a-2", "unlimited", 0))
        result = self.deliver(rejected=True)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("Incomplete evidence for new-unlimited", result["error"])
        self.assert_targets(result, "unlimited")
        self.assertEqual(result["reasons"]["SIMPLE"], "last_good_route_still_eligible")
        self.assertEqual(self.artifact()["last_good"], last_good)

        self.data["aa"]["scores"]["model-a-2"] = 70
        result = self.deliver()
        self.assertEqual(result["status"], "updated")
        self.assert_targets(result, "new-unlimited")
        self.assertEqual(result["reasons"]["SIMPLE"], "highest_relative_score")
        scores = json.loads(self.artifact()["last_good"]["snapshot_json"])["aa"]["scores"]
        self.assertEqual(scores["model-a-1"], 50)
        self.assertEqual(scores["model-a-2"], 70)

    def test_rejected_account_or_predated_capture_clears_effective_tiers(self):
        self.assert_targets(self.deliver(), "unlimited")
        last_good = self.artifact()["last_good"]
        self.data["account"] = "other-account"
        result = self.deliver(rejected=True)
        self.assertEqual(result["status"], "rejected")
        self.assert_targets(result, None)
        self.assertEqual(set(result["reasons"].values()), {"current_access_unverified"})
        self.assertEqual(self.artifact()["last_good"], last_good)

        self.data = snapshot()
        self.data["captured_at"] = "2026-12-21T11:00:00Z"
        result = self.deliver(rejected=True)
        self.assertEqual(result["status"], "rejected")
        self.assert_targets(result, None)
        self.assertEqual(set(result["reasons"].values()), {"current_access_unverified"})
        self.assertEqual(self.artifact()["last_good"], last_good)

    def test_guarded_rejection_keeps_eligible_tiers_and_drops_others(self):
        self.data["aa"]["scores"]["model-b-2"] = 60
        self.data["roster"][0]["price"]["usd_per_task"] = 0.01
        self.data["roster"][1]["price"]["usd_per_task"] = 0.10
        result = self.deliver()
        self.assertEqual(result["tiers"]["SIMPLE"], ["unlimited"])
        self.assertEqual(result["tiers"]["REASONING"], ["included"])
        last_good = self.artifact()["last_good"]

        del self.data["aa"]["scores"]["model-c-3"]
        self.data["allowances"]["shared"]["remaining_units"] = 0
        result = self.deliver(rejected=True)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("Incomplete evidence for paid", result["error"])
        self.assertEqual(result["tiers"]["SIMPLE"], ["unlimited"])
        self.assertEqual(result["reasons"]["SIMPLE"], "last_good_route_still_eligible")
        for tier in ("MEDIUM", "COMPLEX", "REASONING"):
            self.assertEqual(result["tiers"][tier], [])
            self.assertEqual(result["reasons"][tier], "allowance_exhausted_for_task")
        self.assertEqual(self.artifact()["last_good"], last_good)

    def test_watch_recomputes_on_evidence_price_and_balance_changes(self):
        def write_snapshot():
            self.snapshot.write_text(json.dumps(self.data), encoding="utf-8")

        def next_poll(_):
            nonlocal polls
            polls += 1
            if polls == 1:
                self.data["aa"]["scores"]["model-b-2"] = 60
                write_snapshot()
            elif polls == 2:
                self.data["roster"][0]["price"]["usd_per_task"] = 0.01
                self.data["roster"][1]["price"]["usd_per_task"] = 0.10
                write_snapshot()
            elif polls == 3:
                self.data["allowances"]["shared"]["remaining_units"] = 0
                write_snapshot()
            elif polls == 4:
                raise KeyboardInterrupt

        polls = 0
        write_snapshot()
        argv = ["refresh_tiers.py", "--snapshot", str(self.snapshot), "--output", str(self.output), "--watch", "1"]
        with patch("sys.argv", argv), patch.object(refresh_tiers, "sleep", side_effect=next_poll), \
                patch.object(refresh_tiers, "datetime") as clock, redirect_stdout(StringIO()) as stdout:
            clock.now.return_value = datetime.fromisoformat(CAPTURED.replace("Z", "+00:00"))
            refresh_tiers.main()
        initial, evidence, prices, balance = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assert_targets(initial, "unlimited")
        self.assertEqual(initial["reasons"]["SIMPLE"], "highest_relative_score")
        self.assert_targets(evidence, "included")
        self.assertEqual(evidence["reasons"]["REASONING"], "highest_relative_score")
        self.assertEqual(prices["tiers"]["SIMPLE"], ["unlimited"])
        self.assertEqual(prices["tiers"]["REASONING"], ["included"])
        self.assert_targets(balance, "unlimited")
        self.assertEqual(balance["excluded"], {"included": ["allowance_exhausted_for_task"]})
        self.assertEqual(balance["reasons"]["SIMPLE"], "only_eligible_route_in_pool")

    def test_watch_refreshes_local_deliveries_and_skips_unchanged_logs(self):
        def write_snapshot():
            self.snapshot.write_text(json.dumps(self.data), encoding="utf-8")

        def next_poll(_):
            nonlocal polls
            polls += 1
            if polls == 1:
                self.data["roster"][0]["status"] = "outage"
                write_snapshot()
            elif polls == 3:
                raise KeyboardInterrupt

        polls = 0
        write_snapshot()
        argv = ["refresh_tiers.py", "--snapshot", str(self.snapshot), "--output", str(self.output), "--watch", "1"]
        with patch("sys.argv", argv), patch.object(refresh_tiers, "sleep", side_effect=next_poll), \
                patch.object(refresh_tiers, "datetime") as clock, redirect_stdout(StringIO()) as stdout:
            clock.now.return_value = datetime.fromisoformat(CAPTURED.replace("Z", "+00:00"))
            refresh_tiers.main()
        initial, outage = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assert_targets(initial, "unlimited")
        self.assert_targets(outage, "included")
        self.assertEqual(outage["excluded"]["unlimited"], ["outage"])

    def test_atomic_replace_failure_leaves_prior_artifact(self):
        self.deliver()
        before = self.output.read_bytes()
        self.data["roster"][0]["status"] = "outage"
        self.snapshot.write_text(json.dumps(self.data), encoding="utf-8")
        with patch.object(refresh_tiers.os, "replace", side_effect=OSError("fixture failure")):
            with self.assertRaisesRegex(OSError, "fixture failure"):
                refresh_tiers.refresh(self.snapshot, self.output, CAPTURED)
        self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(set(self.output.parent.iterdir()), {self.snapshot, self.output})


if __name__ == "__main__":
    unittest.main()
