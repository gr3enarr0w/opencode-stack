import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from compare_skill_selection import ARTIFACTS, export_evidence, main, run, verify_export


def case(case_id, task, expected, split="held-out", **extra):
    return dict(id=case_id, task=task, split=split, stage="initial", source="synthetic test",
                expected_skills=expected, expected_mode="all", rejection_reasons=[],
                skill_families=expected, **{"class": {0: "no-skill", 1: "single", 2: "complementary"}[len(expected)]},
                **extra)


class CompareSkillSelectionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "comparison.json"
        self.cases = [
            case("compound", "Draft export requirements and sequence the rollout.", ["spec", "plan"]),
            case("no-match", "Convert ninety minutes to hours.", []),
            case("unavailable", "Review the change for correctness.", ["review"]),
        ]
        self.ranker = [
            dict(id="compound", predicted_skills=["spec"], latency_ms=6, prompt_bytes=12),
            dict(id="no-match", predicted_skills=[], latency_ms=2, prompt_bytes=0),
            dict(id="unavailable", predicted_skills=["review"]),
        ]
        self.strands = [
            dict(id="compound", predicted_skills=["spec", "plan", "legacy", "hidden", "plan"],
                 latency_ms=9, prompt_bytes=42),
            dict(id="no-match", predicted_skills=[]),
            dict(id="unavailable", predicted_skills=None, latency_ms=20),
        ]
        self.results = [
            dict(id="compound", selected=["spec"], success=False, evidence="check-ranker.txt"),
            dict(id="compound", selected=["spec", "plan", "legacy", "hidden", "plan"], success=True,
                 evidence="check-strands.txt"),
            dict(id="no-match", selected=[], success=True, evidence="check-empty.txt"),
        ]
        inputs = {
            "train": self.pin_jsonl("train", [case("train", "Paint a sunflower.", ["art"], "train")]),
            "validation": self.pin_jsonl("validation", [case("val", "Pick a tea blend.", [], "validation")]),
            "held_out": self.pin_jsonl("held_out", self.cases),
            "policy": self.pin_json("policy", {"eligible_skills": ["spec", "plan", "review"],
                                               "conflicts": [["spec", "plan"]]}),
            "catalog": self.pin("catalog", "test catalog bytes"),
            "task_protocol": self.pin("task_protocol", "test fixture and acceptance check"),
            "task_results": self.pin_json("task_results", self.results),
        }
        self.manifest = {"version": 1, "inputs": inputs, "runs": {
            strategy: {"mode": "live", "artifacts": {
                name: self.pin(f"{strategy}-{name}", f"synthetic test bytes ({strategy}/{name})")
                for name in names
            }, "predictions": self.pin_jsonl(strategy, rows)}
            for (strategy, names), rows in zip(ARTIFACTS.items(), (self.ranker, self.strands))
        }}

    def pin(self, name, content):
        data = content.encode("utf-8")
        (self.root / name).write_bytes(data)
        return {"path": name, "sha256": hashlib.sha256(data).hexdigest()}

    def pin_json(self, name, obj):
        return self.pin(name, json.dumps(obj))

    def pin_jsonl(self, name, rows):
        return self.pin(name, "\n".join(map(json.dumps, rows)))

    def report(self):
        self.write_manifest()
        return run(self.path)

    def write_manifest(self):
        for strategy, entry in self.manifest["runs"].items():
            entry.setdefault("receipt", None)
            if entry["receipt"] is None:
                entry["receipt"] = self.pin_json(f"{strategy}-receipt", {
                    "strategy": strategy, "mode": "live",
                    "inputs": {key: self.manifest["inputs"][key]["sha256"]
                               for key in ("held_out", "catalog", "policy")},
                    "artifacts": {key: ref["sha256"] for key, ref in entry["artifacts"].items()},
                    "predictions": entry["predictions"]["sha256"],
                })
        self.path.write_text(json.dumps(self.manifest), encoding="utf-8")

    def set_capture(self, strategy, rows):
        entry = self.manifest["runs"][strategy]
        entry["predictions"] = self.pin_jsonl(strategy, rows)
        entry["receipt"] = None

    def test_paired_metrics_and_exact_outcomes(self):
        report = self.report()
        self.assertEqual(report["provenance"], self.manifest)
        self.assertEqual(report["paired_selections"], 2)
        ranker, strands = (report["strategies"][key] for key in ARTIFACTS)
        self.assertEqual(ranker["paired_relevance"]["precision"], 1)
        self.assertEqual(ranker["paired_relevance"]["recall"], 0.5)
        self.assertEqual(strands["paired_relevance"]["precision"], 0.5)
        self.assertEqual(strands["paired_relevance"]["recall"], 1)
        self.assertEqual(strands["paired_relevance"]["abstentions"], 1)
        self.assertEqual(strands["paired_relevance"]["exact_set_accuracy"], 0.5)
        self.assertEqual(strands["missing_selections"], 1)
        self.assertEqual(strands["paired_conflicting_sets"], 1)
        self.assertEqual(strands["paired_duplicate_sets"], 1)
        self.assertEqual(strands["paired_unapproved_sets"], 1)
        self.assertEqual(strands["paired_compatible_set_rate"], 0.5)
        route = report["detail"][0]["strands"]["route"]
        self.assertEqual(route["conflicts"], [("plan", "spec")])
        self.assertEqual(route["unapproved"], ["hidden", "legacy"])
        self.assertEqual(route["duplicates"], 1)
        self.assertEqual(ranker["prompt_bytes"], {"observed": 2, "mean": 6})
        self.assertEqual(report["paired_strands_minus_skill_router"], {
            "latency_ms": {"observed": 1, "mean": 3}, "prompt_bytes": {"observed": 1, "mean": 30},
        })
        self.assertEqual(report["paired_task_success"], {
            "observed": 2, "unknown": 1, "both_passed": 1, "both_failed": 0,
            "only_strands_passed": 1, "only_skill_router_passed": 0,
        })
        self.assertEqual(ranker["task_success"]["failed"], 1)
        self.assertEqual(ranker["task_success"]["coverage"], 2 / 3)
        self.assertIsNone(report["detail"][2]["strands"]["task_result"])

    def test_missing_observations_are_not_zeros(self):
        for key in ("task_results", "task_protocol"):
            del self.manifest["inputs"][key]
        rows = [dict(id=r["id"], predicted_skills=None) for r in self.strands]
        self.set_capture("strands", rows)
        report = self.report()
        self.assertEqual(report["paired_selections"], 0)
        self.assertIsNone(report["strategies"]["skill_router"]["paired_relevance"])
        self.assertEqual(report["strategies"]["strands"]["latency_ms"], {"observed": 0, "mean": None})
        self.assertIsNone(report["strategies"]["strands"]["task_success"]["success_rate"])
        self.assertEqual(report["paired_task_success"]["unknown"], 3)

    def test_rejects_stale_or_duplicate_task_results(self):
        for rows, error in (([dict(self.results[1], selected=["plan", "spec", "legacy", "hidden", "plan"])],
                             "does not match"), ([self.results[0]] * 2, "Duplicate task result"),
                            ([dict(self.results[0], id="not-held-out")], "does not match")):
            with self.subTest(error=error):
                self.manifest["inputs"]["task_results"] = self.pin_json("task_results", rows)
                with self.assertRaisesRegex(ValueError, error):
                    self.report()

    def test_rejects_incomplete_or_invalid_captures(self):
        for rows, error in ((self.strands[:-1], "missing IDs"),
                            (self.strands + [self.strands[0]], "duplicate prediction ID"),
                            (self.strands + [dict(id="other", predicted_skills=[])], "extra IDs"),
                            ([dict(self.strands[0], latency_ms=float("nan"))], "invalid latency_ms")):
            with self.subTest(error=error):
                self.set_capture("strands", rows)
                with self.assertRaisesRegex(ValueError, error):
                    self.report()

    def test_rejects_tampering_and_fixture_provenance(self):
        for filename in ("held_out", "strands", "skill_router-reranker", "task_results"):
            with self.subTest(filename=filename):
                file = self.root / filename
                original = file.read_bytes()
                file.write_bytes(original + b"\n")
                with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                    self.report()
                file.write_bytes(original)
        self.manifest["runs"]["strands"]["mode"] = "oracle fixture"
        with self.assertRaisesRegex(ValueError, "expected a live capture"):
            self.report()

    def test_cli_reports_success_and_rejects_receipt_for_different_capture(self):
        self.write_manifest()
        argv = ["compare_skill_selection.py", "--manifest", str(self.path)]
        with patch("sys.argv", argv), redirect_stdout(io.StringIO()) as stdout:
            main()
        self.assertEqual(json.loads(stdout.getvalue())["paired_selections"], 2)

        self.manifest["runs"]["strands"]["predictions"] = self.pin_jsonl("strands", self.strands[::-1])
        self.write_manifest()
        with patch("sys.argv", argv), redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 1)
        self.assertIn("capture receipt does not match", stderr.getvalue())

    def evidence_ref(self, case_id, selected, *, passed=True, checks=None,
                     filename="verification.json", **overrides):
        record = {
            "version": 1,
            "case_id": case_id,
            "selected": selected,
            "protocol_sha256": self.manifest["inputs"]["task_protocol"]["sha256"],
            "checks": checks if checks is not None else [{
                "id": "acceptance", "status": "passed" if passed else "failed",
                "exit_code": 0 if passed else 1, "timed_out": False, "error": None,
            }],
        }
        record.update(overrides)
        return self.pin(filename, json.dumps(record))

    def test_independently_verified_outcomes_and_evidence_export(self):
        rows = []
        for result, passed, filename in (
                (self.results[0], False, "ev-ranker.json"),
                (self.results[1], True, "ev-strands.json"),
                (self.results[2], True, "ev-empty.json")):
            rows.append(dict(result, evidence=self.evidence_ref(
                result["id"], result["selected"], passed=passed, filename=filename)))
        self.manifest["inputs"]["task_results"] = self.pin_json("task_results", rows)
        report = self.report()
        self.assertEqual(report["outcome_verification"], {
            "observed": 3, "independently_verified": 3, "reference_only": 0,
        })
        for row in report["detail"]:
            for strategy in ARTIFACTS:
                outcome = row[strategy]["task_result"]
                if outcome is not None:
                    self.assertIs(outcome["verified"], True)
                    digest = hashlib.sha256((self.root / outcome["evidence"]).read_bytes()).hexdigest()
                    self.assertEqual(outcome["evidence_sha256"], digest)
        bundle = self.root / "bundle"
        index = export_evidence(report, self.path, bundle)
        self.assertEqual(index["evaluator"], "compare_skill_selection")
        self.assertEqual(len(index["evidence"]), 3)
        self.assertEqual(sorted(path.name for path in (bundle / "inputs").iterdir()),
                         ["manifest.json", "task-protocol", "task-results.json"])
        self.assertEqual(verify_export(bundle), {
            "valid": True, "evaluator": "compare_skill_selection",
            "report_sha256": index["report"]["sha256"], "inputs": 3, "evidence_files": 3,
        })
        self.assertEqual(json.loads((bundle / "report.json").read_text()), json.loads(json.dumps(report)))
        repeat = self.root / "bundle-repeat"
        export_evidence(report, self.path, repeat)
        for relative in ("index.json", "report.json", "inputs/manifest.json",
                         "inputs/task-results.json", "inputs/task-protocol"):
            self.assertEqual((bundle / relative).read_bytes(), (repeat / relative).read_bytes())
        self.assertTrue(verify_export(repeat)["valid"])

        cli_bundle = self.root / "cli-bundle"
        with patch("sys.argv", ["compare_skill_selection.py", "--manifest", str(self.path),
                                "--export", str(cli_bundle)]), redirect_stdout(io.StringIO()) as stdout:
            main()
        self.assertEqual(json.loads(stdout.getvalue())["outcome_verification"]["independently_verified"], 3)
        with patch("sys.argv", ["compare_skill_selection.py", "--verify-export", str(cli_bundle)]), \
                redirect_stdout(io.StringIO()) as verified:
            main()
        self.assertEqual(json.loads(verified.getvalue())["valid"], True)

        copied = next((cli_bundle / "evidence").iterdir())
        copied.write_bytes(copied.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            verify_export(cli_bundle)
        with patch("sys.argv", ["compare_skill_selection.py", "--verify-export", str(cli_bundle)]), \
                redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 1)
        self.assertIn("SHA-256 mismatch", stderr.getvalue())
        with self.assertRaisesRegex(ValueError, "already exists"):
            export_evidence(report, self.path, bundle)
        with patch("sys.argv", ["compare_skill_selection.py", "--manifest", str(self.path),
                                "--export", str(bundle)]), redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 1)
        self.assertIn("already exists", stderr.getvalue())

        changed = self.root / "ev-ranker.json"
        original = changed.read_bytes()
        changed.write_bytes(original + b"\n")
        partial = self.root / "partial-bundle"
        with self.assertRaisesRegex(ValueError, "Evidence file changed after verification"):
            export_evidence(report, self.path, partial)
        self.assertFalse(partial.exists())
        changed.write_bytes(original)

    def test_rejects_unverified_or_inconsistent_task_evidence(self):
        base = self.results[2]
        checks_passed = [{"id": "acceptance", "status": "passed", "exit_code": 0,
                          "timed_out": False, "error": None}]

        def reject(evidence, error, *, tamper=False):
            rows = [dict(base, success=True, evidence=evidence)]
            self.manifest["inputs"]["task_results"] = self.pin_json("task_results", rows)
            if tamper:
                file = self.root / evidence["path"]
                file.write_bytes(file.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, error):
                self.report()

        failed = [{"id": "acceptance", "status": "failed", "exit_code": 1,
                   "timed_out": False, "error": None}]
        reject(self.evidence_ref("no-match", [], filename="mismatch.json", checks=failed),
               "declared success does not match the evidence")
        reject(self.evidence_ref("no-match", ["spec"], filename="selected.json", checks=checks_passed),
               "does not match the task selection")
        reject(self.evidence_ref("other", [], filename="case.json", checks=checks_passed),
               "does not match the task selection")
        reject(self.evidence_ref("no-match", [], filename="protocol.json", checks=checks_passed,
                                 protocol_sha256="0" * 64),
               "does not match the pinned task protocol")
        reject(self.evidence_ref("no-match", [], filename="badcheck.json", checks=[
            {"id": "acceptance", "status": "passed", "exit_code": 1,
             "timed_out": False, "error": None}]), "status does not match the check result")
        reject(self.evidence_ref("no-match", [], filename="duplicate.json", checks=checks_passed * 2),
               "expected a unique criterion id")
        reject(self.evidence_ref("no-match", [], filename="empty.json", checks=[]),
               "expected at least one acceptance check")
        reject(self.pin("invalid.json", "{"), "invalid verification JSON")
        reject(self.evidence_ref("no-match", [], filename="version.json", version=2,
                                 checks=checks_passed), "unsupported verification version")
        reject(self.evidence_ref("no-match", [], filename="extra.json", checks=checks_passed,
                                 extra=True), "invalid verification record")
        reject({"path": "../outside.json", "sha256": "0" * 64}, "relative path inside")
        reject(self.evidence_ref("no-match", [], filename="tampered.json", checks=checks_passed),
               "SHA-256 mismatch", tamper=True)
        reject("   ", "Invalid task result evidence")

    def test_rejects_cross_split_leakage_even_with_valid_pins(self):
        leaked = dict(self.cases[0], id="leaked", split="train")
        self.manifest["inputs"]["train"] = self.pin_jsonl("train", [leaked])
        with self.assertRaisesRegex(ValueError, "Cross-split contamination"):
            self.report()


if __name__ == "__main__":
    unittest.main()
