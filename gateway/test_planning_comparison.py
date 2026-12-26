"""Regressions for the offline labelled planning-depth comparison."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from planning_comparison import DEFAULT_FIXED_TIER, EVIDENCE_KIND, TASKS, compare

SCRIPT = Path(__file__).with_name("planning_comparison.py")


def measured_evidence(
    output=40, acceptance="accepted", task="renewed_escalation", arm="adaptive",
):
    uid = "1" * 32
    receipt = {
        "dispatch": uid, "assignment": uid, "parent": "f" * 32,
        "task": uid, "responsibility": "worker",
    }
    usage = dict(
        receipt, attempt_id="1" * 64, status="succeeded", kind="primary",
        classified_tier="COMPLEX", decision_reason="complexity", backend="test",
        prompt_tokens=100, cache_read_input_tokens=10, output_tokens=output,
        reasoning_tokens=1, recorded_cost_usd=0.1, allowance_usd=0.03,
        billed_usd=0, response_time_seconds=1.0,
    )
    return {
        "tasks": {
            task: {
                arm: {
                    "receipts": [receipt],
                    "usage": [usage],
                    "final_acceptance": acceptance,
                }
            }
        }
    }


class PlanningComparisonTest(unittest.TestCase):
    def test_fixtures_cover_required_scenarios_and_stay_labelled(self):
        report = compare()
        self.assertEqual(report["scope"], "planning-depth-comparison")
        self.assertEqual(report["fixture_evidence_kind"], EVIDENCE_KIND)
        self.assertEqual(report["fixed_tier"], DEFAULT_FIXED_TIER)
        scenarios = {task["scenario"] for task in report["tasks"]}
        self.assertTrue({
            "direct_delivery", "routine", "changed_constraints",
            "renewed_escalation",
        } <= scenarios)
        for task in report["tasks"]:
            self.assertEqual(task["evidence_kind"], EVIDENCE_KIND)
        for rows in report["rounds"].values():
            for row in rows:
                self.assertEqual(row["evidence_kind"], EVIDENCE_KIND)
                self.assertTrue(row["reason"])
                self.assertTrue(row["tier_reason"])
        self.assertIn("scripted_fixture", report["note"])
        self.assertIn("no inference", report["note"].lower())

    def test_adaptive_real_transitions_beat_fixed_medium(self):
        report = compare("MEDIUM")
        adaptive, fixed = report["arms"]["adaptive"], report["arms"]["fixed"]
        self.assertEqual(
            (adaptive["missed_escalations"], adaptive["unnecessary_planning"]),
            (0, 0),
        )
        self.assertEqual(
            (fixed["missed_escalations"], fixed["unnecessary_planning"]),
            (3, 1),
        )
        self.assertEqual(adaptive["rework"]["status"], "fixture_derived")
        self.assertEqual(adaptive["rework"]["value"], 0)
        self.assertEqual(fixed["rework"]["value"], 3)
        for arm in ("adaptive", "fixed"):
            self.assertEqual(report["arms"][arm]["output_tokens"]["status"], "unknown")
            self.assertIsNone(report["arms"][arm]["output_tokens"]["value"])
            self.assertEqual(
                report["arms"][arm]["verified_completion"]["status"], "unknown"
            )
            self.assertEqual(
                report["arms"][arm]["verified_completion"]["missing"], len(TASKS)
            )
        adaptive_rows = report["rounds"]["adaptive"]
        direct = [row for row in adaptive_rows if row["task"] == "direct_edit"]
        self.assertEqual(
            (direct[0]["action"], direct[0]["selected_tier"]), ("direct", None)
        )
        renewed_task = next(task for task in TASKS if task.id == "renewed_escalation")
        renewed = [row for row in adaptive_rows if row["task"] == "renewed_escalation"]
        self.assertEqual(
            [row["selected_tier"] for row in renewed],
            ["COMPLEX", None, "MEDIUM", None, "REASONING", None],
        )
        self.assertEqual(
            [row["action"] for row in renewed],
            [
                "reassess", "fresh_routing", "reassess",
                "fresh_routing", "reassess", "fresh_routing",
            ],
        )
        self.assertEqual(
            [row["reason"] for row in renewed],
            [step.reason for step in renewed_task.steps],
        )
        self.assertEqual(
            [row["tier_reason"] for row in renewed],
            ["adaptive_dispatch_transition"] * len(renewed),
        )
        fixed_renewed = [
            row for row in report["rounds"]["fixed"]
            if row["task"] == "renewed_escalation"
        ]
        self.assertEqual(
            [row["selected_tier"] for row in fixed_renewed],
            ["MEDIUM", None, "MEDIUM", None, "MEDIUM", None],
        )
        self.assertEqual(
            [row["missed_escalation"] for row in fixed_renewed],
            [True, False, False, False, True, False],
        )
        changed = [
            row for row in report["rounds"]["adaptive"]
            if row["task"] == "changed_constraints"
        ]
        self.assertEqual(
            [row["selected_tier"] for row in changed],
            ["MEDIUM", None, "REASONING", None],
        )

    def test_fixed_depth_choice_changes_counterfactual(self):
        fixed = compare("REASONING")["arms"]["fixed"]
        self.assertEqual(
            (fixed["missed_escalations"], fixed["unnecessary_planning"]), (0, 5)
        )
        self.assertEqual(fixed["rework"]["value"], 0)
        complex_arm = compare("COMPLEX")["arms"]["fixed"]
        self.assertEqual(
            (complex_arm["missed_escalations"], complex_arm["unnecessary_planning"]),
            (2, 4),
        )
        with self.assertRaises(ValueError):
            compare("unknown")

    def test_measured_evidence_is_used_and_missing_counters_stay_unknown(self):
        report = compare("MEDIUM", measured_evidence(output=40))
        adaptive, fixed = report["arms"]["adaptive"], report["arms"]["fixed"]
        self.assertEqual(
            adaptive["output_tokens"],
            {
                "status": "partial", "value": 40, "known": 1, "missing": 3,
                "source": "delivery_accounting.output_tokens",
            },
        )
        self.assertEqual(
            adaptive["measured_rework"],
            {
                "status": "partial", "value": 0, "known": 1, "missing": 3,
                "source": "delivery_accounting.additional_attempts",
            },
        )
        self.assertEqual(
            adaptive["verified_completion"],
            {"status": "partial", "verified": 1, "known": 1, "missing": 3, "total": 4},
        )
        self.assertEqual(fixed["output_tokens"]["status"], "unknown")
        self.assertEqual(fixed["verified_completion"]["verified"], 0)
        rejected = compare(
            "MEDIUM", measured_evidence(output=12, acceptance="rejected")
        )["arms"]["adaptive"]
        self.assertEqual(rejected["verified_completion"]["status"], "partial")
        self.assertEqual(rejected["verified_completion"]["verified"], 0)
        self.assertEqual(rejected["verified_completion"]["known"], 1)
        self.assertEqual(rejected["output_tokens"]["value"], 12)

    def test_cli_reports_fixture_comparison_and_measured_evidence(self):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT)],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(report["fixture_evidence_kind"], EVIDENCE_KIND)
        self.assertEqual(report["arms"]["adaptive"]["missed_escalations"], 0)
        self.assertEqual(report["arms"]["adaptive"]["output_tokens"]["status"], "unknown")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.json"
            path.write_text(
                json.dumps(measured_evidence(output=25)), encoding="utf-8"
            )
            measured = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT),
                    "--fixed-tier", "reasoning", "--evidence", str(path),
                ],
                capture_output=True, text=True, timeout=10, check=False,
            )
        self.assertEqual(measured.returncode, 0, measured.stderr)
        report = json.loads(measured.stdout)
        self.assertEqual(report["fixed_tier"], "REASONING")
        self.assertEqual(report["arms"]["adaptive"]["output_tokens"]["value"], 25)
        self.assertEqual(report["arms"]["adaptive"]["output_tokens"]["status"], "partial")

        help_result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--help"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("planning_comparison.py", help_result.stdout)
        bad = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--fixed-tier", "extreme"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
