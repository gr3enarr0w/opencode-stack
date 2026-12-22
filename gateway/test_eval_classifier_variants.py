"""Synthetic CLI regression tests for the offline paired evaluation."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import eval_classifier_variants as evaluator


def skill(case_id, task, label, expected, families, split="held-out", rejected=()):
    return {
        "id": case_id,
        "task": task,
        "class": label,
        "expected_skills": expected,
        "expected_mode": "any" if label == "alternative" else "all",
        "rejected_skills": list(rejected),
        "rejection_reasons": ["Synthetic conflict"] if rejected else [],
        "skill_families": families,
        "source": "synthetic",
        "stage": "initial",
        "split": split,
    }


class EvalClassifierVariantsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.files = {
            "train": [skill("T", "Polish a brass bell.", "single", ["t"], ["metals"], "train")],
            "validation": [
                skill("V", "Collect fresh snow.", "single", ["v"], ["weather"], "validation")
            ],
            "evaluation": [
                skill("A", "Draw a square.", "alternative", ["a", "b"], ["shapes"]),
                skill("C", "Mix shades by hand.", "incompatible", ["c"], ["paint"], rejected=["x"]),
                skill("N", "Hello!", "no-skill", [], []),
                skill("S", "Sort and count stones.", "complementary", ["s", "z"], ["rocks"]),
            ],
            "controls": [
                {"id": "R", "domain": "routing", "prompt": "Say hello.",
                 "choices": ["simple", "complex"], "expected_choice": "simple"},
                {"id": "M", "domain": "memory", "prompt": "For this reply only, use bullets.",
                 "choices": ["temporary", "persistent"], "expected_choice": "temporary"},
            ],
        }
        selected = {"A": ["b"], "C": ["c"], "N": [], "S": ["z", "s"]}
        candidates = {"A": ["a", "b", "x"], "C": ["x", "c"], "N": ["x"], "S": ["s", "z"]}
        self.files["candidates"] = [
            {"id": i, "candidates": c} for i, c in candidates.items()
        ]
        results = [
            {"id": i, "candidates": c, "predicted_skills": selected[i], "latency_ms": 2}
            for i, c in candidates.items()
        ] + [
            {"id": r["id"], "choice": r["expected_choice"], "latency_ms": 1}
            for r in self.files["controls"]
        ]
        self.files.update({name: deepcopy(results) for name in evaluator.VARIANTS})

    def evidence(self, mutate, change_loaded):
        def digest(name):
            return hashlib.sha256((self.directory / name).read_bytes()).hexdigest()

        paths = {name: f"{name}.bin" for name in evaluator.ARTIFACTS}
        for name, path in paths.items():
            (self.directory / path).write_text(f"disposable {name}", encoding="utf-8")
        # Distinct timing from a simulated second run; no model is loaded by these tests.
        loaded = deepcopy(self.files["trained"])
        for row in loaded:
            row["latency_ms"] *= 0.9
        if change_loaded:
            change_loaded(loaded)
        paths["loaded"] = "loaded.jsonl"
        (self.directory / paths["loaded"]).write_text(
            "".join(json.dumps(row) + "\n" for row in loaded), encoding="utf-8"
        )
        formats = dict(checkpoint_format="fixture-checkpoint", export_format="fixture-export",
                       training_format="reviewed-skill-jsonl-v1")
        runtime = dict(runtime="fixture-runtime", runtime_version="1.2.3", device="cpu")
        profile = {**formats, **runtime, "min_memory_bytes": 1024,
                   "license_sha256": digest(paths["license"])}
        files = {name: digest(f"{name}.jsonl") for name in self.files}
        files.update({name: {"path": path, "sha256": digest(path)} for name, path in paths.items()})
        receipt = {
            "schema": 1, "mode": "live", "files": files,
            "provenance": {**formats, "data_policy": "public-or-purpose-built-non-personal-only",
                           "source_ref": "fixture provenance", "checkpoint_sha256": files["checkpoint"]["sha256"],
                           "training_inputs": {name: files[name] for name in ("train", "validation")}},
            "conversion": {"checkpoint_sha256": files["checkpoint"]["sha256"],
                           "export_sha256": files["export"]["sha256"], "run_ref": "fixture export log"},
            "load": {**runtime, "memory_bytes": 2048, "export_sha256": files["export"]["sha256"],
                     "loaded_sha256": files["loaded"]["sha256"], "run_ref": "fixture load and capture log"},
        }
        if mutate:
            mutate(profile, receipt)
        profile_path = self.directory / "runtime.json"
        receipt_path = self.directory / "preflight.json"
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
        receipt.setdefault("profile_sha256", digest(profile_path.name))
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        return ["--runtime-profile", str(profile_path), "--preflight", str(receipt_path)]

    def invoke(self, *options, with_evidence=True, mutate=None, change_loaded=None):
        args = ["eval_classifier_variants.py"]
        for name, rows in self.files.items():
            path = self.directory / f"{name}.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            args.extend(["--" + name.replace("_", "-"), str(path)])
        if with_evidence:
            args.extend(self.evidence(mutate, change_loaded))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", args + list(options)), redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = evaluator.main()
            except SystemExit as exc:
                code = exc.code
        return code, json.loads(stdout.getvalue()) if stdout.getvalue() else None, stderr.getvalue()

    def result(self, name, case_id):
        return next(row for row in self.files[name] if row["id"] == case_id)

    def test_complete_results_pair_by_id_and_score_alternatives_and_unordered_sets(self):
        self.files["trained"].reverse()
        code, report, error = self.invoke()
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(report["candidate_oracle_exact"], 4)
        self.assertTrue(report["preflight"]["passed"])
        self.assertEqual(report["preflight"]["metrics"]["memory"]["p95_latency_ms"], 0.9)
        for variant in report["variants"].values():
            self.assertTrue(variant["eligible"])
            metrics = variant["metrics"]
            self.assertEqual(metrics["skill"]["exact_set_accuracy"], 1)
            self.assertEqual(metrics["skill"]["conflicts_correct"], 1)
            self.assertEqual(metrics["skill"]["correct_no_skill"], 1)
            self.assertEqual(metrics["skill"]["abstentions"], 1)
            self.assertEqual(metrics["skill"]["unexpected_abstentions"], 0)
            self.assertEqual(metrics["routing"]["accuracy"], 1)
            self.assertEqual(metrics["memory"]["accuracy"], 1)

    def test_scoring_without_preflight_cannot_promote(self):
        code, report, error = self.invoke(with_evidence=False)
        self.assertEqual((code, error), (1, ""))
        self.assertTrue(report["variants"]["trained"]["complete"])
        self.assertFalse(report["variants"]["trained"]["eligible"])
        self.assertIn("--runtime-profile", report["preflight"]["reasons"][0])

    def test_preflight_rejects_missing_unknown_or_mismatched_evidence(self):
        for change, message in (
            (lambda p, r: r.update(mode="simulated"), "live receipt"),
            (lambda p, r: r.update(schema=True), "live receipt"),
            (lambda p, r: r.update(profile_sha256="stale"), "runtime profile: SHA-256 mismatch"),
            (lambda p, r: p.update(export_format="unknown"), "unknown export_format"),
            (lambda p, r: p.update(license_sha256="unreviewed"), "reviewed terms"),
            (lambda p, r: r["files"].pop("validation"), "preflight files"),
            (lambda p, r: r["files"].update(evaluation="stale"), "evaluation: SHA-256 mismatch"),
            (lambda p, r: r["provenance"]["training_inputs"].update(train="stale"), "training provenance"),
            (lambda p, r: r["provenance"].update(training_format="other"), "unsupported training_format"),
            (lambda p, r: r["provenance"].update(data_policy="private"), "exclude private feedback"),
            (lambda p, r: r["files"]["checkpoint"].update(path="absent.bin"), "regular preflight file"),
            (lambda p, r: r["files"]["export"].update(sha256="stale"), "export: SHA-256 mismatch"),
            (lambda p, r: r["conversion"].update(checkpoint_sha256="stale"), "conversion: checkpoint"),
            (lambda p, r: r["load"].update(runtime_version="1.2.4"), "incompatible runtime_version"),
            (lambda p, r: r["load"].update(memory_bytes=512), "insufficient or unknown device memory"),
            (lambda p, r: r["load"].update(export_sha256="stale"), "load: export SHA-256 mismatch"),
            (lambda p, r: r["load"].update(loaded_sha256="stale"), "load: loaded SHA-256 mismatch"),
        ):
            with self.subTest(message=message):
                code, report, error = self.invoke(mutate=change)
                self.assertEqual((code, error), (1, ""))
                self.assertFalse(report["variants"]["trained"]["eligible"])
                self.assertFalse(report["preflight"]["passed"])
                self.assertIn(message, report["preflight"]["reasons"][0])

    def test_post_load_scores_the_measured_decisions_and_timings(self):
        def change(rows):
            loaded = {row["id"]: row for row in rows}
            loaded["A"]["predicted_skills"] = ["a"]  # Also correct, but not export parity.
            loaded["M"].update(choice="persistent", latency_ms=10)

        code, report, error = self.invoke(change_loaded=change)
        self.assertEqual((code, error), (1, ""))
        check = report["preflight"]
        self.assertFalse(check["passed"])
        self.assertEqual(check["changed_decision_ids"], ["A", "M"])
        self.assertEqual(check["incorrect_control_ids"], ["M"])
        self.assertEqual(check["metrics"]["memory"]["p95_latency_ms"], 10)
        self.assertEqual(check["comparisons"]["stock"]["regressions"]["p95_regression_domains"], ["memory"])

    def test_agreement_on_wrong_controls_cannot_promote(self):
        for name in evaluator.VARIANTS:
            self.result(name, "R")["choice"] = "complex"
        code, report, _ = self.invoke()
        self.assertEqual(code, 1)
        check = report["preflight"]
        self.assertFalse(check["passed"])
        self.assertEqual(check["changed_decision_ids"], [])
        self.assertEqual(check["incorrect_control_ids"], ["R"])
        self.assertFalse(any(check["comparisons"]["stock"]["regressions"].values()))

    def test_preflight_requires_frozen_control_prompts(self):
        self.result("controls", "R").pop("prompt")
        code, report, _ = self.invoke()
        self.assertEqual(code, 1)
        self.assertIn("R: preflight requires the frozen control prompt", report["preflight"]["reasons"])

    def test_post_load_rejects_missing_controls_and_copied_recordings(self):
        for change, message in (
            (lambda rows: rows.pop(), "missing IDs ['M']"),
            (lambda rows: rows[-1].update(latency_ms=None), "latency_ms must be positive and finite"),
            (lambda rows: rows.__setitem__(slice(None), deepcopy(self.files["trained"])),
             "duplicates a variant recording"),
        ):
            with self.subTest(message=message):
                code, report, _ = self.invoke(change_loaded=change)
                self.assertEqual(code, 1)
                self.assertIn(message, report["preflight"]["reasons"][0])

    def test_improvement_does_not_offset_paired_regressions(self):
        self.result("stock", "A")["predicted_skills"] = ["x"]
        self.result("retrieval_only", "A")["predicted_skills"] = ["x"]
        self.result("trained", "C")["predicted_skills"] = ["c", "x"]
        self.result("trained", "S")["predicted_skills"] = []
        self.result("trained", "R").update(choice="complex", latency_ms=2)
        self.result("trained", "M")["choice"] = None
        code, report, _ = self.invoke()
        self.assertEqual(code, 1)
        trained = report["variants"]["trained"]
        self.assertFalse(trained["eligible"])
        self.assertTrue(trained["complete"])
        self.assertEqual(trained["metrics"]["skill"]["conflicts_correct"], 0)
        for comparison in trained["comparisons"].values():
            self.assertEqual(comparison["gained_correct_ids"], ["A"])
            self.assertEqual(comparison["regressions"], {
                "lost_correct_ids": ["C", "M", "R", "S"],
                "new_unexpected_abstention_ids": ["M", "S"],
                "new_rejected_prediction_ids": ["C"],
                "p95_regression_domains": ["routing"],
            })

    def test_retrieval_miss_stays_in_exact_set_denominator(self):
        self.result("candidates", "S")["candidates"] = ["s"]
        for name in evaluator.VARIANTS:
            self.result(name, "S").update(candidates=["s"], predicted_skills=["s"])
        code, report, _ = self.invoke()
        self.assertEqual(code, 0)
        self.assertEqual(report["candidate_oracle_exact"], 3)
        for variant in report["variants"].values():
            self.assertEqual(variant["metrics"]["skill"]["exact_set_accuracy"], 0.75)

    def test_trained_is_gated_against_retrieval_only_even_if_stock_passes(self):
        self.result("stock", "A")["predicted_skills"] = ["x"]
        self.result("trained", "A")["predicted_skills"] = ["x"]
        code, report, _ = self.invoke()
        self.assertEqual(code, 1)
        trained = report["variants"]["trained"]
        self.assertIn("Regression against retrieval_only", trained["reasons"])

    def test_latency_budget_is_per_domain(self):
        self.result("retrieval_only", "M")["latency_ms"] = 1.25
        self.assertEqual(self.invoke()[0], 1)
        self.assertEqual(self.invoke("--max-p95-ratio", "1.25")[0], 0)
        self.assertEqual(self.invoke("--max-p95-ratio", "nan")[0], 2)

    def test_incomplete_results_cannot_be_used_as_baseline(self):
        self.files["retrieval_only"].pop()
        code, report, _ = self.invoke()
        self.assertEqual(code, 1)
        variants = report["variants"]
        self.assertFalse(variants["retrieval_only"]["complete"])
        self.assertFalse(variants["retrieval_only"]["eligible"])
        self.assertIn("missing IDs", variants["retrieval_only"]["reasons"][0])
        self.assertFalse(variants["trained"]["eligible"])
        self.assertIn("Incomplete baseline: retrieval_only", variants["trained"]["reasons"])

    def test_unpaired_or_malformed_result_exports_are_incomplete(self):
        original = deepcopy(self.files["trained"])
        for fields, message in (
            ({"candidates": ["c", "x"]}, "frozen ordered candidates"),
            ({"predicted_skills": ["outside"]}, "outside frozen candidates"),
            ({"predicted_skills": ["c", "c"]}, "unique"),
            ({"latency_ms": True}, "positive and finite"),
            ({"latency_ms": float("inf")}, "positive and finite"),
            ({"latency_ms": 0}, "positive and finite"),
            ({"id": "outside"}, "extra IDs"),
            ({"id": "A"}, "duplicate id"),
            ({"error": "timeout"}, "invalid skill result fields"),
        ):
            with self.subTest(fields=fields):
                self.files["trained"] = deepcopy(original)
                self.result("trained", "C").update(fields)
                code, report, _ = self.invoke()
                self.assertEqual(code, 1)
                variant = report["variants"]["trained"]
                self.assertFalse(variant["complete"])
                self.assertIn(message, variant["reasons"][0])

    def test_leakage_invalidates_shared_inputs(self):
        train, held_out = self.files["train"][0], self.files["evaluation"][0]
        saved = deepcopy(train)
        for fields in (
            {"skill_families": held_out["skill_families"]},
            {"expected_skills": held_out["expected_skills"][:1]},
            {"task": held_out["task"].upper()},
            {"scenario_id": "shared"},
        ):
            with self.subTest(fields=fields):
                train.clear()
                train.update(saved, **fields)
                if "scenario_id" in fields:
                    held_out.update(scenario_id="shared")
                code, report, error = self.invoke()
                self.assertEqual((code, report), (2, None))
                self.assertIn("Cross-split leakage", error)

    def test_invalid_shared_controls_or_conflict_candidates_stop_scoring(self):
        control = self.files["controls"].pop()
        code, report, error = self.invoke()
        self.assertEqual((code, report), (2, None))
        self.assertIn("Both routing and memory controls", error)
        self.files["controls"].append(control)
        self.files["candidates"][1]["candidates"] = ["c"]
        code, report, error = self.invoke()
        self.assertEqual((code, report), (2, None))
        self.assertIn("conflict candidates", error)


if __name__ == "__main__":
    unittest.main()
