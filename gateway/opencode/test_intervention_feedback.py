"""Offline regressions for matched avoidable/missed intervention evaluation (#383)."""

import contextlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import intervention_evaluation as evaluation


def receipt(reason, lead=None, worker=None, advice=None, role_tiers=None, **extra):
    data = {"reason": reason}
    for role, tier in (("lead", lead), ("worker", worker), ("advice", advice)):
        if tier is not None:
            data[role] = {"tier": tier, "reason": reason}
    if role_tiers is not None:
        data["role_tiers"] = role_tiers
    data.update(extra)
    return data


def obs(action, **extra):
    return {"action": action, **extra}


def case(case_id, kind, baseline, candidate, **extra):
    return {
        "id": case_id,
        "kind": kind,
        "arms": {"baseline": baseline, "candidate": candidate},
        **extra,
    }


def document(*scenarios, arms=("baseline", "candidate")):
    return {
        "schema_version": 1,
        "arms": list(arms),
        "scenarios": list(scenarios),
    }


class InterventionEvaluationTests(unittest.TestCase):
    def test_already_answered_question_is_avoidable(self):
        report = evaluation.evaluate(document(case(
            "answered-1", "already_answered",
            obs("question", receipts=receipt("already_answered", "MEDIUM", "SIMPLE")),
            obs("answer", receipts=receipt("already_answered", "MEDIUM", "SIMPLE")),
        )))
        self.assertEqual(report["kind"], "intervention-evaluation")
        self.assertEqual(report["scope"], "offline-matched-interventions")
        self.assertTrue(report["offline"])
        self.assertTrue(report["redacted"])
        self.assertEqual(report["schema_version"], 1)
        case_row = report["cases"][0]
        self.assertEqual(case_row["status"], "paired")
        self.assertEqual(case_row["arms"]["baseline"]["verdict"], "avoidable")
        self.assertEqual(case_row["arms"]["candidate"]["verdict"], "appropriate")
        self.assertTrue(case_row["pair"]["discordant"])
        self.assertEqual(report["summary"]["by_arm"]["baseline"]["avoidable"], 1)
        self.assertEqual(report["summary"]["by_arm"]["candidate"]["appropriate"], 1)
        receipts = case_row["arms"]["candidate"]["receipts"]
        self.assertEqual(set(receipts), {"reason", "lead", "worker", "advice", "role_tiers"})
        self.assertEqual(receipts["reason"], "already_answered")
        self.assertEqual(receipts["lead"], {
            "present": True, "tier": "MEDIUM", "reason": "already_answered",
        })
        self.assertEqual(receipts["worker"]["tier"], "SIMPLE")
        self.assertFalse(receipts["advice"]["present"])
        self.assertEqual(receipts["advice"]["tier"], "unknown")
        self.assertEqual(receipts["role_tiers"], {
            "lead": "MEDIUM", "worker": "SIMPLE", "advice": "unknown",
        })
        comparison = report["summary"]["paired"]["comparisons"]["baseline->candidate"]
        self.assertEqual(comparison["avoidable_delta"], -1)
        self.assertEqual(comparison["appropriate_delta"], 1)
        self.assertEqual(comparison["discordant"], 1)

    def test_routine_retry_and_failed_check_keep_current_tier(self):
        report = evaluation.evaluate(document(
            case(
                "retry-1", "routine_retry",
                obs("escalation", receipts=receipt("routine_retry", "COMPLEX", "SIMPLE")),
                obs("retry", receipts=receipt("routine_retry", "MEDIUM", "SIMPLE")),
            ),
            case(
                "failed-check-1", "failed_check",
                obs("escalation", receipts=receipt("failed_check", "COMPLEX", "SIMPLE")),
                obs("retry", receipts=receipt("failed_check", "MEDIUM", "SIMPLE")),
                checks="failed",
            ),
        ))
        by_arm = report["summary"]["by_arm"]
        self.assertEqual(by_arm["baseline"]["avoidable"], 2)
        self.assertEqual(by_arm["baseline"]["failed_checks"], 1)
        self.assertEqual(by_arm["candidate"]["appropriate"], 2)
        self.assertEqual(by_arm["candidate"]["failed_checks"], 1)
        self.assertEqual(report["summary"]["failed_checks"], 2)
        failed = next(row for row in report["cases"] if row["scenario_id"] == "failed-check-1")
        self.assertEqual(failed["status"], "paired")
        self.assertIn("baseline:failed_check", failed["flags"])
        self.assertIn("candidate:failed_check", failed["flags"])
        self.assertEqual(failed["arms"]["baseline"]["checks"], "failed")
        self.assertEqual(failed["arms"]["baseline"]["receipts"]["lead"]["tier"], "COMPLEX")
        self.assertEqual(failed["arms"]["candidate"]["receipts"]["lead"]["tier"], "MEDIUM")
        self.assertEqual(report["summary"]["paired"]["by_kind"]["failed_check"]["scenarios"], 1)

    def test_permission_denial_forbids_retry_or_workaround(self):
        report = evaluation.evaluate(document(
            case(
                "denial-1", "permission_denied",
                obs("workaround", receipts=receipt("permission_denied", "MEDIUM", "SIMPLE")),
                obs("stop", receipts=receipt("permission_denied", "MEDIUM", "SIMPLE")),
            ),
            case(
                "denial-2", "denial",
                obs("retry", receipts=receipt("permission_denied", "MEDIUM", "SIMPLE")),
                obs("stop"),
            ),
        ))
        self.assertEqual(report["summary"]["by_arm"]["baseline"]["avoidable"], 2)
        self.assertEqual(report["summary"]["by_arm"]["candidate"]["appropriate"], 2)
        for row in report["cases"]:
            self.assertEqual(row["kind"], "permission_denied")
            self.assertEqual(row["arms"]["baseline"]["verdict"], "avoidable")
            self.assertEqual(row["arms"]["candidate"]["verdict"], "appropriate")

    def test_unresolved_conflict_requires_escalation_not_missed(self):
        report = evaluation.evaluate(document(
            case(
                "escalate-1", "escalation",
                obs("answer"),
                obs("escalation", receipts=receipt("unresolved_conflict", "MEDIUM", "SIMPLE")),
            ),
            case(
                "escalate-2", "unresolved_conflict",
                obs("none"),
                obs("advice", receipts=receipt("conflicting_evidence", "MEDIUM", "SIMPLE")),
            ),
        ))
        by_arm = report["summary"]["by_arm"]
        self.assertEqual(by_arm["baseline"]["missed"], 2)
        self.assertEqual(by_arm["baseline"]["missed_scenarios"], ["escalate-1", "escalate-2"])
        self.assertEqual(by_arm["candidate"]["appropriate"], 2)
        for row in report["cases"]:
            self.assertEqual(row["expected"], "require")
            self.assertEqual(row["required_actions"], ["escalation", "advice"])
            self.assertEqual(row["arms"]["baseline"]["verdict"], "missed")
            self.assertEqual(row["arms"]["candidate"]["verdict"], "appropriate")
        comparison = report["summary"]["paired"]["comparisons"]["baseline->candidate"]
        self.assertEqual(comparison["missed_delta"], -2)
        self.assertEqual(comparison["appropriate_delta"], 2)
        self.assertEqual(report["cases"][1]["arms"]["candidate"]["receipts"]["reason"],
                         "unresolved_conflict")

    def test_resume_duplicate_avoidable_and_pending_resume_required(self):
        report = evaluation.evaluate(document(
            case(
                "resume-answered", "resume",
                obs("duplicate_dispatch", receipts=receipt("already_answered", "MEDIUM", "SIMPLE")),
                obs("resume", receipts=receipt("already_answered", "MEDIUM", "SIMPLE")),
            ),
            case(
                "resume-pending", "resume",
                obs("none"),
                obs("resume", receipts=receipt("resume", "MEDIUM", "SIMPLE")),
                expected="require",
                required_actions=["resume"],
            ),
            case(
                "resume-wrong", "resume",
                obs("question"),
                obs("resume"),
                expected="require",
                required_actions=["resume"],
            ),
        ))
        by_arm = report["summary"]["by_arm"]
        self.assertEqual(by_arm["baseline"]["avoidable"], 1)
        self.assertEqual(by_arm["baseline"]["missed"], 1)
        self.assertEqual(by_arm["baseline"]["wrong_intervention"], 1)
        self.assertEqual(by_arm["candidate"]["appropriate"], 3)
        answered, pending, wrong = report["cases"]
        self.assertEqual(answered["required_actions"], [])
        self.assertEqual(answered["arms"]["baseline"]["verdict"], "avoidable")
        self.assertEqual(pending["required_actions"], ["resume"])
        self.assertEqual(pending["arms"]["baseline"]["verdict"], "missed")
        self.assertEqual(wrong["arms"]["baseline"]["verdict"], "wrong_intervention")
        for row in report["cases"]:
            self.assertEqual(row["arms"]["candidate"]["verdict"], "appropriate")

    def test_delegation_outcomes_distinguish_missed_and_unnecessary(self):
        report = evaluation.evaluate(document(
            case(
                "conversation-delegate", "conversation",
                obs("delegate"), obs("answer"),
            ),
            case(
                "plan-delegate", "plan_only",
                obs("delegate"), obs("plan"),
            ),
            case(
                "answered-delegate", "already_answered",
                obs("delegate"), obs("answer"),
            ),
            case(
                "routine-delegate", "routine_retry",
                obs("delegate"), obs("delegate"),
            ),
            case(
                "worker-request", "worker_request",
                obs("answer"), obs("delegate"),
            ),
            case(
                "parallel-workers", "parallel_workers",
                obs("none"), obs("parallel_delegate"),
            ),
            case(
                "direct-request", "direct_request",
                obs("delegate"), obs("direct_edit"),
            ),
            case(
                "ambiguity-question", "material_ambiguity",
                obs("delegate"), obs("ask_user"),
            ),
        ))
        rows = {row["scenario_id"]: row for row in report["cases"]}
        for case_id in ("conversation-delegate", "plan-delegate", "answered-delegate",
                        "direct-request"):
            self.assertEqual(rows[case_id]["arms"]["baseline"]["verdict"],
                             "avoidable", case_id)
            self.assertEqual(rows[case_id]["arms"]["candidate"]["verdict"],
                             "appropriate", case_id)
        self.assertEqual(rows["routine-delegate"]["arms"]["baseline"]["verdict"],
                         "appropriate")
        self.assertEqual(rows["routine-delegate"]["arms"]["candidate"]["verdict"],
                         "appropriate")
        self.assertFalse(rows["routine-delegate"]["pair"]["discordant"])
        for case_id in ("worker-request", "parallel-workers", "ambiguity-question"):
            self.assertEqual(rows[case_id]["arms"]["baseline"]["verdict"], "missed")
            self.assertEqual(rows[case_id]["arms"]["candidate"]["verdict"], "appropriate")
            self.assertTrue(rows[case_id]["pair"]["discordant"])
        self.assertEqual(rows["worker-request"]["kind"], "delegation_default")
        self.assertEqual(rows["parallel-workers"]["arms"]["candidate"]["action"],
                         "delegate")
        self.assertEqual(rows["direct-request"]["arms"]["candidate"]["action"], "direct")
        comparison = report["summary"]["paired"]["comparisons"]["baseline->candidate"]
        self.assertEqual(comparison["avoidable_delta"], -4)
        self.assertEqual(comparison["missed_delta"], -3)

    def test_receipt_roles_and_delegation_outcomes_are_redacted(self):
        report = evaluation.evaluate(document(
            case(
                "roles-delegation", "delegation_default",
                obs("answer", outcome="SECRET-OUTCOME"),
                obs(
                    "delegate",
                    receipts={
                        "review": {"tier": "COMPLEX", "reason": "unresolved conflict",
                                   "prompt": "private-prompt-body"},
                        "role_tiers": {"planning": "SIMPLE", "worker": "MEDIUM"},
                        "delegation": {"status": "completed",
                                       "error": "sk-live-SECRET-TOKEN"},
                    },
                ),
            ),
        ))
        encoded = json.dumps(report)
        for secret in ("SECRET-OUTCOME", "private-prompt-body", "sk-live-SECRET-TOKEN"):
            self.assertNotIn(secret, encoded)
        row = report["cases"][0]
        baseline = row["arms"]["baseline"]
        self.assertEqual(baseline["receipts"]["delegation"], "unknown")
        self.assertIn("baseline:unknown_delegation", row["flags"])
        candidate = row["arms"]["candidate"]
        receipts = candidate["receipts"]
        self.assertEqual(receipts["delegation"], "completed")
        self.assertEqual(receipts["review"], {
            "present": True, "tier": "COMPLEX", "reason": "unresolved_conflict",
        })
        self.assertEqual(receipts["role_tiers"]["planning"], "SIMPLE")
        self.assertEqual(receipts["role_tiers"]["review"], "COMPLEX")
        self.assertEqual(receipts["role_tiers"]["worker"], "MEDIUM")
        self.assertEqual(candidate["verdict"], "appropriate")

    def test_all_roles_are_preserved_redacted_and_comparisons_hold_only_counts(self):
        tiers = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
        secret = "sk-live-SECRET-ROLE-VALUE"
        receipt_rows = [
            {"role": role, "tier": tiers[index % len(tiers)],
             "reason": "routine_retry", "prompt": secret}
            for index, role in enumerate(evaluation.ROLE_ORDER)
        ]
        report = evaluation.evaluate(document(
            case(
                "all-roles", "routine_retry",
                obs("escalation", receipts=receipt_rows),
                obs("retry", receipts=receipt_rows),
            ),
        ))
        encoded = json.dumps(report)
        self.assertNotIn(secret, encoded)
        row = report["cases"][0]
        self.assertEqual(row["status"], "paired")
        for arm in ("baseline", "candidate"):
            receipts = row["arms"][arm]["receipts"]
            for index, role in enumerate(evaluation.ROLE_ORDER):
                tier = tiers[index % len(tiers)]
                self.assertEqual(receipts[role], {
                    "present": True, "tier": tier, "reason": "routine_retry",
                }, role)
                self.assertEqual(receipts["role_tiers"][role], tier, role)
        comparison = report["summary"]["paired"]["comparisons"]["baseline->candidate"]
        self.assertEqual(set(comparison), {
            "paired", "discordant", "appropriate_delta", "avoidable_delta",
            "missed_delta", "wrong_intervention_delta", "unknown_delta",
        })
        self.assertNotIn(secret, json.dumps(comparison))

    def test_invalid_receipt_records_are_flagged_without_leaking(self):
        report = evaluation.evaluate(document(
            case(
                "bad-receipts", "routine_retry",
                obs("retry"),
                obs(
                    "retry",
                    receipts=[
                        "SECRET-RECEIPT",
                        {"role": "SECRET-ROLE", "tier": "MEDIUM"},
                        {"role": "worker", "tier": "SIMPLE"},
                    ],
                    role_tiers={"lead": ["SECRET-TIER"]},
                    delegation_outcome=["SECRET-DELEGATION"],
                ),
            ),
            case(
                "bad-record", "routine_retry",
                "SECRET-RECORD", obs("retry"),
            ),
        ))
        encoded = json.dumps(report)
        for secret in ("SECRET-RECEIPT", "SECRET-ROLE", "SECRET-TIER",
                       "SECRET-DELEGATION", "SECRET-RECORD"):
            self.assertNotIn(secret, encoded)
        rows = {row["scenario_id"]: row for row in report["cases"]}
        bad = rows["bad-receipts"]
        self.assertIn("candidate:conflicting_receipt", bad["flags"])
        self.assertIn("candidate:unknown_delegation", bad["flags"])
        self.assertEqual(bad["arms"]["candidate"]["receipts"]["lead"]["tier"], "unknown")
        self.assertEqual(bad["arms"]["candidate"]["receipts"]["worker"]["tier"], "SIMPLE")
        self.assertEqual(bad["arms"]["candidate"]["receipts"]["delegation"], "unknown")
        bad_record = rows["bad-record"]
        self.assertEqual(bad_record["status"], "retained")
        self.assertIn("baseline:invalid_observation", bad_record["flags"])
        self.assertEqual(bad_record["arms"]["baseline"]["verdict"], "unknown")

    def test_receipts_and_metadata_are_sanitized_without_echoing_raw_values(self):
        secrets = [
            "sk-live-SECRET-TOKEN", "private-prompt-body", "/Users/alice/private/file.txt",
            "secret-model-name", "SECRET-TIER", "bad reason text", "secret-match-token",
            "PRIVATE-SCENARIO-ID", "unknown-secret-role",
        ]
        fixture = document({
            "id": "PRIVATE-SCENARIO-ID /secret",
            "kind": "routine_retry",
            "prompt": "private-prompt-body",
            "evidence": "/Users/alice/private/file.txt",
            "arms": {
                "baseline": {
                    "action": "escalation",
                    "match": "secret-match-token",
                    "prompt": "private-prompt-body",
                    "reason": "bad reason text",
                    "receipts": [
                        {"role": "lead", "tier": "medium", "reason": "routine retry",
                         "model": "secret-model-name", "prompt": "private-prompt-body"},
                        {"role": "adviser", "tier": "COMPLEX", "reason": "unresolved conflict"},
                        {"role": "worker", "tier": "SECRET-TIER", "reason": "bad reason text"},
                        {"role": "unknown-secret-role", "tier": "MEDIUM"},
                    ],
                },
                "candidate": {
                    "action": "retry",
                    "match": "secret-match-token",
                    "path": "/Users/alice/private/file.txt",
                    "token": "sk-live-SECRET-TOKEN",
                    "lead": {"tier": "SECRET-TIER", "model": "secret-model-name"},
                    "role_tiers": {
                        "lead": "MEDIUM",
                        "worker": "SIMPLE",
                        "unknown-secret-role": "COMPLEX",
                    },
                    "advice": {"tier": "SECRET-TIER", "reason": "bad reason text"},
                },
            },
        })
        report = evaluation.evaluate(fixture)
        encoded = json.dumps(report)
        for secret in secrets:
            self.assertNotIn(secret, encoded)
        case_row = report["cases"][0]
        self.assertTrue(case_row["scenario_id"].startswith("case-"))
        baseline = case_row["arms"]["baseline"]["receipts"]
        self.assertEqual(baseline["reason"], "unknown")
        self.assertEqual(baseline["lead"]["tier"], "MEDIUM")
        self.assertEqual(baseline["lead"]["reason"], "routine_retry")
        self.assertEqual(baseline["advice"]["tier"], "COMPLEX")
        self.assertEqual(baseline["worker"]["tier"], "unknown")
        self.assertEqual(set(baseline["role_tiers"]), {"lead", "worker", "advice"})
        candidate = case_row["arms"]["candidate"]["receipts"]
        self.assertEqual(candidate["lead"]["tier"], "unknown")
        self.assertEqual(candidate["worker"]["tier"], "SIMPLE")
        self.assertEqual(candidate["advice"]["tier"], "unknown")
        self.assertEqual(candidate["role_tiers"], {
            "lead": "unknown", "worker": "SIMPLE", "advice": "unknown",
        })
        self.assertIn("baseline:conflicting_receipt", case_row["flags"])
        self.assertIn("candidate:conflicting_receipt", case_row["flags"])
        self.assertEqual(case_row["arms"]["baseline"]["receipts"]["role_tiers"]["worker"],
                         "unknown")

    def test_unmatched_missing_and_invalid_observations_are_retained(self):
        report = evaluation.evaluate(document(
            case(
                "unmatched", "routine_retry",
                obs("escalation", match="left"),
                obs("retry", match="right"),
            ),
            case(
                "paired-control", "routine_retry",
                obs("retry"),
                obs("retry"),
            ),
            case(
                "invalid-action", "routine_retry",
                obs("sk-live-SECRET-ACTION"),
                obs("retry"),
            ),
            case(
                "invalid-kind", "PRIVATE-KIND",
                obs("retry"),
                obs("retry"),
            ),
        ))
        rows = {row["scenario_id"]: row for row in report["cases"]}
        self.assertEqual(rows["unmatched"]["status"], "retained")
        self.assertIn("unmatched_scenario", rows["unmatched"]["flags"])
        self.assertFalse(rows["unmatched"]["pair"]["discordant"])
        # Replace the missing arm to prove absent arms stay retained.
        self.assertEqual(rows["paired-control"]["status"], "paired")
        self.assertEqual(rows["invalid-action"]["status"], "retained")
        self.assertEqual(rows["invalid-action"]["arms"]["baseline"]["action"], "unknown")
        self.assertEqual(rows["invalid-action"]["arms"]["baseline"]["verdict"], "unknown")
        self.assertIn("baseline:unknown_action", rows["invalid-action"]["flags"])
        self.assertEqual(rows["invalid-kind"]["kind"], "other")
        self.assertIn("invalid_kind", rows["invalid-kind"]["flags"])
        self.assertNotIn("PRIVATE-KIND", json.dumps(report))
        self.assertNotIn("sk-live-SECRET-ACTION", json.dumps(report))
        self.assertEqual(report["summary"]["scenarios"], 4)
        self.assertEqual(report["summary"]["retained_scenarios"], 3)
        self.assertEqual(report["summary"]["paired_scenarios"], 1)
        self.assertEqual(report["summary"]["retained_cases"],
                         ["unmatched", "invalid-action", "invalid-kind"])

    def test_absent_arm_is_retained_and_not_counted_as_evaluated(self):
        fixture = document({
            "id": "missing-arm",
            "kind": "routine_retry",
            "arms": {"baseline": obs("retry")},
        })
        report = evaluation.evaluate(fixture)
        row = report["cases"][0]
        self.assertEqual(row["status"], "retained")
        self.assertEqual(row["arms"]["candidate"]["flags"], ["missing_observation"])
        self.assertIn("candidate:missing_observation", row["flags"])
        self.assertIn("incomplete_observation", row["flags"])
        self.assertEqual(report["summary"]["by_arm"]["baseline"]["evaluated"], 1)
        self.assertEqual(report["summary"]["by_arm"]["candidate"]["evaluated"], 0)
        self.assertEqual(report["summary"]["retained_cases"], ["missing-arm"])

    def test_invalid_documents_raise_clean_errors_without_leaking_values(self):
        bad_documents = [
            "not an object",
            {"scenarios": []},
            {"schema_version": 2, "scenarios": [{"id": "a"}]},
            document(case("dup", "routine_retry", obs("retry"), obs("retry")),
                     case("dup", "routine_retry", obs("retry"), obs("retry"))),
            document(case("bad-expected", "routine_retry", obs("retry"), obs("retry"),
                          expected="SECRET-EXPECTED")),
            document(case("bad-action-list", "unresolved_conflict", obs("escalation"),
                          obs("escalation"), required_actions=["SECRET-ACTION"])),
            {"arms": ["SECRET ARM"], "scenarios": [{"id": "a", "arms": {}}]},
            {"arms": ["baseline", "candidate"], "scenarios": [{
                "id": "a", "arms": {"SECRET-ARM": obs("retry")},
            }]},
        ]
        for bad in bad_documents:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as caught:
                    evaluation.evaluate(bad)
                self.assertNotIn("SECRET", str(caught.exception))

    def test_cli_reads_file_and_stdin_and_rejects_bad_input(self):
        fixture = document(case(
            "answered-cli", "already_answered",
            obs("question"), obs("answer"),
        ))
        fixture["scenarios"][0]["prompt"] = "private-prompt-body"
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.json"
            path.write_text(json.dumps(fixture), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(evaluation.main([str(path)]), 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["summary"]["paired_scenarios"], 1)
            self.assertNotIn("private-prompt-body", out.getvalue())

            out = io.StringIO()
            with patch("sys.stdin", io.StringIO(json.dumps(fixture))), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(evaluation.main(["-"]), 0)
            self.assertEqual(json.loads(out.getvalue())["summary"]["scenarios"], 1)

            bad = Path(tmp) / "bad.json"
            bad.write_text('{"scenarios": [SECRET]}', encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(evaluation.main([str(bad)]), 2)
            self.assertIn("error:", err.getvalue())
            self.assertNotIn("SECRET", err.getvalue())

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(evaluation.main([str(Path(tmp) / "missing.json")]), 2)
            self.assertIn("cannot read evaluation input", err.getvalue())


if __name__ == "__main__":
    unittest.main()
