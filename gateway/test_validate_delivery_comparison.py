"""Synthetic regressions for the offline matched-delivery evidence validator."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from delivery_accounting import reconcile
from validate_delivery_comparison import (
    EVIDENCE_KINDS,
    MAX_INPUT_BYTES,
    METRICS,
    SCENARIOS,
    check_document,
)

SCRIPT = Path(__file__).with_name("validate_delivery_comparison.py")
MARKER = "SYNTHETIC_INPUT_MARKER_DO_NOT_ECHO"


def accounting_rows(seed=1, role="worker", tier="SIMPLE", output=30, seconds=1.0):
    uid = f"{seed:032x}"
    receipt = {
        "dispatch": uid,
        "assignment": uid,
        "parent": "f" * 32,
        "task": uid,
        "responsibility": role,
    }
    usage = dict(
        receipt,
        attempt_id=f"{seed:064x}",
        status="succeeded",
        kind="primary",
        classified_tier=tier,
        decision_reason="complexity",
        backend="test",
        prompt_tokens=100,
        cache_read_input_tokens=60,
        output_tokens=output,
        reasoning_tokens=2,
        recorded_cost_usd=0.1,
        allowance_usd=0.03,
        billed_usd=0,
    )
    if seconds is not None:
        usage["response_time_seconds"] = seconds
    return [receipt], [usage]


def arm(task, seed=1, **changes):
    receipts, usage = accounting_rows(seed=seed)
    row = {
        "starting_files_digest": task["starting_files_digest"],
        "prompt_digest": task["prompt_digest"],
        "acceptance_digest": task["acceptance"]["digest"],
        "first_pass": "passed",
        "final_acceptance": "accepted",
        "missed_defects": 0,
        "receipts": receipts,
        "usage": usage,
    }
    row.update(changes)
    return row


def make_task(
    task_id,
    *,
    scenario="routine_coding",
    evidence_kind="scripted_fixture",
    seed=1,
    direct=True,
    orchestrated=True,
    **changes,
):
    task = {
        "task_id": task_id,
        "scenario": scenario,
        "evidence_kind": evidence_kind,
        "starting_files_digest": f"start-{task_id}",
        "prompt_digest": f"prompt-{task_id}",
        "prompt_mode": "outcome_only",
        "acceptance": {
            "trusted": True,
            "digest": f"accept-{task_id}",
            "criteria": [f"criterion-{task_id}"],
            "held_out_examples": [f"held-{task_id}"],
        },
        "arms": {"direct": None, "orchestrated": None},
    }
    if direct:
        task["arms"]["direct"] = arm(task, seed=seed, **changes)
    if orchestrated:
        task["arms"]["orchestrated"] = arm(task, seed=seed + 100, **changes)
    return task


def fixture():
    return {
        "schema_version": 1,
        "development_examples": ["dev-example"],
        "tasks": [
            make_task(scenario, scenario=scenario, seed=index)
            for index, scenario in enumerate(SCENARIOS, 1)
        ],
    }


class DeliveryComparisonValidatorTest(unittest.TestCase):
    def cli(self, payload=None, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            input=payload,
            capture_output=True,
            timeout=5,
            check=False,
        )

    def rejected(self, document, code):
        result = check_document(document)
        self.assertFalse(result["valid"])
        self.assertEqual(
            result,
            {
                "scope": "matched-delivery-evidence",
                "valid": False,
                "errors": [
                    {"path": result["errors"][0]["path"], "code": code}
                ],
            },
        )

    def test_valid_fixture_reuses_accounting_and_separates_evidence(self):
        document = fixture()
        result = check_document(document)
        self.assertTrue(result["valid"])
        self.assertEqual((result["task_count"], result["paired_tasks"]), (8, 8))
        self.assertEqual(result["retained_cases"], [])
        self.assertEqual(set(result["summaries"]), set(EVIDENCE_KINDS))
        for kind in EVIDENCE_KINDS:
            self.assertEqual(set(result["summaries"][kind]), set(SCENARIOS))
        group = result["summaries"]["scripted_fixture"]["exact_edits"]
        self.assertEqual((group["tasks"], group["paired_tasks"]), (1, 1))
        self.assertEqual(group["retained_cases"], [])
        self.assertEqual(
            group["arms"]["direct"]["first_pass"],
            {"passed": 1, "failed": 0, "blocked": 0, "missing": 0},
        )
        self.assertEqual(group["arms"]["direct"]["final_acceptance"]["accepted"], 1)
        self.assertEqual(group["arms"]["direct"]["total_output"]["known_sum"], 30)
        self.assertEqual(group["arms"]["direct"]["tier_distribution"]["SIMPLE"], 30)
        self.assertEqual(
            group["arms"]["direct"]["latency_seconds_by_responsibility"]["worker"],
            {"sample_count": 1, "missing_count": 0, "mean_seconds": 1.0},
        )
        task = document["tasks"][0]
        direct = result["tasks"][0]["arms"]["direct"]["accounting"]
        self.assertEqual(
            direct,
            reconcile(
                task["arms"]["direct"]["receipts"],
                task["arms"]["direct"]["usage"],
            ),
        )
        self.assertNotIn("ready", result)
        self.assertNotIn("readiness", result)
        # Empty evidence kinds keep their unsupported scenario coverage visible.
        empty = result["summaries"]["hosted_coding_observation"]["exact_edits"]
        self.assertEqual(empty["tasks"], 0)
        self.assertEqual(empty["unsupported_conclusions"], ["scenario_coverage"])

    def test_same_scenario_never_pools_hosted_local_and_scripted_evidence(self):
        document = {
            "schema_version": 1,
            "development_examples": [],
            "tasks": [
                make_task(
                    "hosted-task",
                    scenario="routine_coding",
                    evidence_kind="hosted_coding_observation",
                    seed=1,
                ),
                make_task(
                    "local-task",
                    scenario="routine_coding",
                    evidence_kind="live_local_service",
                    seed=2,
                ),
                make_task(
                    "scripted-task",
                    scenario="routine_coding",
                    evidence_kind="scripted_fixture",
                    seed=3,
                ),
            ],
        }
        document["tasks"][0]["arms"]["direct"]["first_pass"] = "failed"
        result = check_document(document)
        self.assertTrue(result["valid"])
        for kind in EVIDENCE_KINDS:
            group = result["summaries"][kind]["routine_coding"]
            self.assertEqual((group["tasks"], group["paired_tasks"]), (1, 1))
        self.assertEqual(
            result["summaries"]["hosted_coding_observation"]["routine_coding"][
                "retained_cases"
            ],
            ["hosted-task"],
        )
        for kind in ("live_local_service", "scripted_fixture"):
            self.assertEqual(
                result["summaries"][kind]["routine_coding"]["retained_cases"], []
            )
        hostile = result["tasks"][0]["issues"]
        self.assertIn(
            {"arm": "direct", "code": "first-pass-failed"}, hostile
        )

    def test_missing_and_failed_cases_are_retained_with_unsupported_conclusions(self):
        document = fixture()
        document["tasks"][0]["arms"]["orchestrated"] = None
        document["tasks"][1]["arms"]["direct"]["first_pass"] = "failed"
        document["tasks"][1]["arms"]["direct"]["final_acceptance"] = "rejected"
        document["tasks"][1]["arms"]["direct"]["missed_defects"] = 2
        document["tasks"][2]["arms"]["direct"]["receipts"] = []
        document["tasks"][2]["arms"]["direct"]["usage"] = []
        result = check_document(document)
        self.assertTrue(result["valid"])
        retained = {case["task_id"]: case for case in result["retained_cases"]}
        self.assertEqual(
            set(retained), set(SCENARIOS[:3])
        )
        missing = retained[SCENARIOS[0]]
        self.assertIn(
            {"arm": "orchestrated", "code": "missing-outcome"}, missing["issues"]
        )
        self.assertEqual(missing["unsupported_conclusions"], sorted(METRICS))
        failed = retained[SCENARIOS[1]]
        codes = {(issue["arm"], issue["code"]) for issue in failed["issues"]}
        self.assertIn(("direct", "first-pass-failed"), codes)
        self.assertIn(("direct", "final-acceptance-rejected"), codes)
        self.assertIn(("direct", "missed-defects-observed"), codes)
        self.assertIn("first_pass_acceptance", failed["unsupported_conclusions"])
        self.assertIn("final_acceptance", failed["unsupported_conclusions"])
        self.assertIn("missed_defects", failed["unsupported_conclusions"])
        incomplete = retained[SCENARIOS[2]]
        codes = {issue["code"] for issue in incomplete["issues"]}
        self.assertIn("incomplete-accounting", codes)
        self.assertIn("missing-accounting", codes)
        self.assertIn("total_output", incomplete["unsupported_conclusions"])
        self.assertIn("tier_distribution", incomplete["unsupported_conclusions"])
        self.assertIn("retries", incomplete["unsupported_conclusions"])
        self.assertIn("unknown_coverage", incomplete["unsupported_conclusions"])
        task = result["tasks"][1]
        self.assertEqual(task["arms"]["direct"]["first_pass"], "failed")
        self.assertEqual(task["arms"]["direct"]["final_acceptance"], "rejected")
        self.assertEqual(task["arms"]["direct"]["missed_defects"], 2)
        group = result["summaries"]["scripted_fixture"]["routine_coding"]
        self.assertEqual(group["retained_cases"], [SCENARIOS[1]])
        self.assertEqual(group["arms"]["direct"]["first_pass"]["failed"], 1)
        self.assertEqual(group["arms"]["direct"]["missed_defects"]["known_sum"], 2)
        missing_group = result["summaries"]["scripted_fixture"]["exact_edits"]
        self.assertEqual(missing_group["arms"]["orchestrated"]["missing_outcomes"], 1)
        self.assertEqual(missing_group["paired_tasks"], 0)
        self.assertIn("first_pass_acceptance", missing_group["unsupported_conclusions"])

    def test_multi_role_accounting_retries_and_latency_unknowns(self):
        document = fixture()
        task = document["tasks"][0]
        uid1, uid2 = "1" * 32, "2" * 32
        receipts = [
            {
                "dispatch": uid1,
                "assignment": uid1,
                "parent": "f" * 32,
                "task": uid1,
                "responsibility": "planning",
            },
            {
                "dispatch": uid2,
                "assignment": uid2,
                "parent": "f" * 32,
                "task": uid2,
                "responsibility": "worker",
            },
        ]
        base_usage = {
            "kind": "primary",
            "decision_reason": "complexity",
            "backend": "test",
            "prompt_tokens": 100,
            "cache_read_input_tokens": 60,
            "reasoning_tokens": 2,
            "recorded_cost_usd": 0.1,
            "allowance_usd": 0.03,
            "billed_usd": 0,
        }
        usage = [
            dict(
                receipts[0],
                **base_usage,
                attempt_id="1" * 64,
                status="succeeded",
                classified_tier="COMPLEX",
                output_tokens=10,
                response_time_seconds=2.0,
            ),
            dict(
                receipts[1],
                **base_usage,
                attempt_id="2" * 64,
                status="succeeded",
                classified_tier="SIMPLE",
                output_tokens=30,
                response_time_seconds=0.5,
            ),
            dict(
                receipts[1],
                **base_usage,
                attempt_id="3" * 64,
                status="attempt_failed",
                classified_tier="SIMPLE",
                output_tokens=5,
                retry_index=1,
                fallback_depth=0,
            ),
        ]
        task["arms"]["direct"]["receipts"] = receipts
        task["arms"]["direct"]["usage"] = usage
        result = check_document(document)
        self.assertTrue(result["valid"])
        report = result["tasks"][0]["arms"]["direct"]
        expected = reconcile(receipts, usage)
        self.assertTrue(expected["complete"])
        self.assertEqual(report["accounting"], expected)
        self.assertEqual(
            report["latency_seconds_by_responsibility"],
            {
                "planning": {
                    "sample_count": 1,
                    "missing_count": 0,
                    "mean_seconds": 2.0,
                },
                "worker": {
                    "sample_count": 1,
                    "missing_count": 1,
                    "mean_seconds": 0.5,
                },
            },
        )
        self.assertIn(
            {"arm": "direct", "code": "incomplete-latency", "missing_count": 1},
            result["tasks"][0]["issues"],
        )
        self.assertIn(
            "latency_by_responsibility",
            result["tasks"][0]["unsupported_conclusions"],
        )
        group = result["summaries"]["scripted_fixture"]["exact_edits"]
        self.assertEqual(group["arms"]["direct"]["retries"]["known_sum"], 1)
        self.assertEqual(
            group["arms"]["direct"]["tier_distribution"],
            {"SIMPLE": 35, "MEDIUM": 0, "COMPLEX": 10, "REASONING": 0},
        )
        self.assertEqual(group["arms"]["direct"]["total_output"]["known_sum"], 45)
        self.assertEqual(
            group["arms"]["direct"]["latency_seconds_by_responsibility"],
            report["latency_seconds_by_responsibility"],
        )

    def test_acceptance_criteria_and_digests_remain_separate(self):
        document = fixture()
        document["tasks"][0]["acceptance"]["criteria"] = ["dev-example"]
        self.rejected(document, "criteria-overlap")

        document = fixture()
        document["tasks"][1]["acceptance"]["criteria"] = document["tasks"][0][
            "acceptance"
        ]["criteria"]
        self.rejected(document, "criteria-overlap")

        document = fixture()
        document["tasks"][1]["acceptance"]["criteria"] = document["tasks"][0][
            "acceptance"
        ]["held_out_examples"]
        self.rejected(document, "criteria-overlap")

        document = fixture()
        document["tasks"][0]["acceptance"]["criteria"] = document["tasks"][0][
            "acceptance"
        ]["held_out_examples"]
        self.rejected(document, "held-out-overlap")

        document = fixture()
        document["tasks"][1]["acceptance"]["held_out_examples"] = document["tasks"][0][
            "acceptance"
        ]["criteria"]
        self.rejected(document, "held-out-overlap")

        document = fixture()
        document["tasks"][0]["acceptance"]["digest"] = document["tasks"][0][
            "starting_files_digest"
        ]
        self.rejected(document, "acceptance-not-independent")

    def test_unattributed_and_missing_dispatch_latency_stays_unknown(self):
        document = fixture()
        direct = document["tasks"][0]["arms"]["direct"]
        unmatched = deepcopy(direct["usage"][0])
        unmatched["attempt_id"] = "e" * 64
        unmatched["dispatch"] = "d" * 32
        unmatched["response_time_seconds"] = 9.0
        unidentified = deepcopy(direct["usage"][0])
        unidentified["attempt_id"] = "not-an-attempt-id"
        unidentified["response_time_seconds"] = 7.0
        direct["usage"].extend((unmatched, unidentified))
        result = check_document(document)
        self.assertTrue(result["valid"])
        task = result["tasks"][0]
        self.assertIn(
            {
                "arm": "direct",
                "code": "incomplete-latency",
                "missing_count": 2,
            },
            task["issues"],
        )
        self.assertIn(
            "latency_by_responsibility",
            task["arms"]["direct"]["unsupported_conclusions"],
        )
        self.assertIn(
            "latency_by_responsibility", task["unsupported_conclusions"]
        )
        group = result["summaries"]["scripted_fixture"]["exact_edits"]
        self.assertIn("latency_by_responsibility", group["unsupported_conclusions"])
        self.assertEqual(
            task["arms"]["direct"]["latency_seconds_by_responsibility"]["worker"],
            {"sample_count": 1, "missing_count": 0, "mean_seconds": 1.0},
        )

        document = fixture()
        direct = document["tasks"][0]["arms"]["direct"]
        missing_receipt = deepcopy(direct["receipts"][0])
        missing_dispatch = "c" * 32
        missing_receipt.update(
            dispatch=missing_dispatch,
            assignment=missing_dispatch,
            task=missing_dispatch,
        )
        direct["receipts"].append(missing_receipt)
        result = check_document(document)
        self.assertTrue(result["valid"])
        self.assertIn(
            {
                "arm": "direct",
                "code": "incomplete-latency",
                "missing_count": 1,
            },
            result["tasks"][0]["issues"],
        )
        self.assertIn(
            "latency_by_responsibility",
            result["tasks"][0]["arms"]["direct"]["unsupported_conclusions"],
        )

    def test_cli_preserves_unknown_latency_and_rejects_criteria_overlap(self):
        document = fixture()
        direct = document["tasks"][0]["arms"]["direct"]
        unmatched = deepcopy(direct["usage"][0])
        unmatched["attempt_id"] = "e" * 64
        unmatched["dispatch"] = "d" * 32
        unmatched["response_time_seconds"] = 9.0
        direct["usage"].append(unmatched)
        accepted = self.cli(json.dumps(document).encode())
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(accepted.stderr, b"")
        output = json.loads(accepted.stdout)
        self.assertTrue(output["valid"])
        self.assertIn(
            {
                "arm": "direct",
                "code": "incomplete-latency",
                "missing_count": 1,
            },
            output["tasks"][0]["issues"],
        )
        self.assertIn(
            "latency_by_responsibility",
            output["tasks"][0]["unsupported_conclusions"],
        )

        rejected_document = fixture()
        rejected_document["tasks"][1]["acceptance"]["criteria"] = rejected_document[
            "tasks"
        ][0]["acceptance"]["held_out_examples"]
        rejected = self.cli(json.dumps(rejected_document).encode())
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(rejected.stderr, b"")
        self.assertEqual(
            json.loads(rejected.stdout)["errors"][0]["code"], "criteria-overlap"
        )

    def test_rejects_unmatched_pairs_and_invalid_contract(self):
        document = fixture()
        document["schema_version"] = True
        self.rejected(document, "unsupported-schema-version")

        document = fixture()
        document["unexpected"] = True
        self.rejected(document, "invalid-fields")

        document = fixture()
        document["tasks"] = []
        self.rejected(document, "tasks-required")

        document = fixture()
        document["tasks"].append(deepcopy(document["tasks"][0]))
        self.rejected(document, "duplicate-task")

        document = fixture()
        document["tasks"][0]["scenario"] = "other"
        self.rejected(document, "invalid-scenario")

        document = fixture()
        document["tasks"][0]["evidence_kind"] = "other"
        self.rejected(document, "invalid-evidence-kind")

        document = fixture()
        document["tasks"][0]["prompt_mode"] = "full_context"
        self.rejected(document, "invalid-prompt-mode")

        document = fixture()
        document["tasks"][0]["acceptance"]["trusted"] = False
        self.rejected(document, "acceptance-not-trusted")

        document = fixture()
        document["tasks"][0]["acceptance"]["trusted"] = 1
        self.rejected(document, "invalid-boolean")

        document = fixture()
        document["tasks"][0]["acceptance"]["digest"] = document["tasks"][0]["prompt_digest"]
        self.rejected(document, "acceptance-not-independent")

        document = fixture()
        document["tasks"][0]["acceptance"]["criteria"] = []
        self.rejected(document, "empty-list")

        document = fixture()
        document["tasks"][0]["acceptance"]["criteria"] = ["same", "same"]
        self.rejected(document, "duplicate-item")

        document = fixture()
        document["tasks"][0]["acceptance"]["criteria"] = [" "]
        self.rejected(document, "invalid-string")

        document = fixture()
        document["tasks"][0]["acceptance"]["held_out_examples"] = []
        self.rejected(document, "empty-list")

        document = fixture()
        document["tasks"][0]["acceptance"]["held_out_examples"] = ["dev-example"]
        self.rejected(document, "held-out-overlap")

        document = fixture()
        document["tasks"][1]["acceptance"]["held_out_examples"] = document["tasks"][0][
            "acceptance"
        ]["held_out_examples"]
        self.rejected(document, "held-out-overlap")

        document = fixture()
        document["tasks"][0]["arms"]["direct"]["starting_files_digest"] = "other"
        self.rejected(document, "starting-files-mismatch")

        document = fixture()
        document["tasks"][0]["arms"]["orchestrated"]["prompt_digest"] = "other"
        self.rejected(document, "prompt-mismatch")

        document = fixture()
        document["tasks"][0]["arms"]["direct"]["acceptance_digest"] = "other"
        self.rejected(document, "acceptance-mismatch")

        document = fixture()
        del document["tasks"][0]["arms"]["orchestrated"]
        self.rejected(document, "invalid-fields")

        for field, value, code in (
            ("first_pass", "claimed", "invalid-first-pass"),
            ("final_acceptance", "claimed", "invalid-final-acceptance"),
            ("missed_defects", -1, "invalid-missed-defects"),
            ("missed_defects", True, "invalid-missed-defects"),
            ("missed_defects", "1", "invalid-missed-defects"),
            ("receipts", "not-a-list", "invalid-accounting"),
        ):
            with self.subTest(field=field, value=value):
                document = fixture()
                document["tasks"][0]["arms"]["direct"][field] = value
                self.rejected(document, code)

        document = fixture()
        document["tasks"][0]["arms"]["direct"]["receipts"] = [1]
        self.rejected(document, "invalid-accounting-row")

        for seconds in (-1, True, "1", float("inf")):
            with self.subTest(seconds=seconds):
                document = fixture()
                document["tasks"][0]["arms"]["direct"]["usage"][0][
                    "response_time_seconds"
                ] = seconds
                self.rejected(document, "invalid-latency")

    def test_cli_valid_rejection_usage_and_privacy(self):
        payload = json.dumps(fixture()).encode()
        stdin_result = self.cli(payload)
        self.assertEqual(stdin_result.returncode, 0, stdin_result.stderr)
        self.assertEqual(stdin_result.stderr, b"")
        output = json.loads(stdin_result.stdout)
        self.assertEqual(
            (output["scope"], output["valid"], output["task_count"]),
            ("matched-delivery-evidence", True, 8),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.json"
            path.write_bytes(payload)
            file_result = self.cli(None, str(path))
        self.assertEqual(file_result.returncode, 0, file_result.stderr)
        self.assertEqual(file_result.stderr, b"")
        self.assertEqual(json.loads(file_result.stdout), output)

        help_result = self.cli(None, "--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn(b"validate_delivery_comparison.py", help_result.stdout)

        document = fixture()
        document["tasks"][0]["arms"]["direct"]["starting_files_digest"] = MARKER
        result = self.cli(json.dumps(document).encode())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["errors"][0]["code"],
                         "starting-files-mismatch")
        self.assertEqual(result.stderr, b"")
        self.assertNotIn(MARKER.encode(), result.stdout + result.stderr)

        for bad, code in (
            (b"{", "invalid-json"),
            (b"\xff", "invalid-json"),
            (b'{"schema_version": 1, "schema_version": 1}', "duplicate-json-field"),
            (b'{"schema_version": NaN}', "non-finite-json-number"),
            (b" " * (MAX_INPUT_BYTES + 1), "input-too-large"),
        ):
            with self.subTest(code=code, size=len(bad)):
                bad_result = self.cli(bad)
                self.assertEqual(bad_result.returncode, 1)
                self.assertEqual(
                    json.loads(bad_result.stdout)["errors"][0]["code"], code
                )
        missing = self.cli(None, "/synthetic/definitely/missing/evidence.json")
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(
            json.loads(missing.stdout)["errors"][0]["code"], "input-unreadable"
        )
        usage = self.cli(None, "one.json", "two.json")
        self.assertEqual(usage.returncode, 2)
        self.assertEqual(usage.stdout, b"")
        self.assertIn(b"usage:", usage.stderr)


if __name__ == "__main__":
    unittest.main()
