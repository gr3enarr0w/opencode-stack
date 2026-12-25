import copy
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from context_matrix import BASELINE_WINDOW, CONTRASTS, PIN_FIELDS, main, run


class ContextMatrixTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "matrix.json"
        self.output_allowance = 8192
        self.counter = 0
        self.pins = {name: self.pin(name, f"synthetic {name} bytes") for name in PIN_FIELDS}
        self.manifest = self.make_manifest()

    def pin(self, name, content):
        data = content.encode("utf-8")
        (self.root / name).write_bytes(data)
        return {"path": name, "sha256": hashlib.sha256(data).hexdigest()}

    def task(self):
        return {
            "project": "demo", "commit": "abc123", "task": "context-matrix",
            "repeat": 1, "order_seed": 7, "provider": "local", "model": "Auto",
            "effort": "high", "output_allowance": self.output_allowance, **self.pins,
        }

    def prefix(self, condition="cold"):
        self.counter += 1
        base = {
            "cold": {
                "condition": "cold", "preparation": "fresh_namespace", "prefix_tokens": 0,
                "preparation_tokens": 0, "elapsed_ms": 0, "invalidation": None,
            },
            "warm_exact": {
                "condition": "warm_exact", "preparation": "prime_exact_prefix",
                "prefix_tokens": 40000, "preparation_tokens": 40000, "elapsed_ms": 12.5,
                "invalidation": None,
            },
            "partial": {
                "condition": "partial", "preparation": "prime_leading_segment",
                "prefix_tokens": 20000, "preparation_tokens": 20000, "elapsed_ms": 8,
                "invalidation": None,
            },
            "expired_or_invalidated": {
                "condition": "expired_or_invalidated", "preparation": "prime_then_invalidate",
                "prefix_tokens": 40000, "preparation_tokens": 40000, "elapsed_ms": 30,
                "invalidation": "ttl_expired",
            },
        }[condition]
        result = dict(base)
        result["cache_key"] = f"cache-key-{self.counter}"
        result["isolation"] = "isolated"
        return result

    def arm(self, arm_id, contrast, window, *, serialized_input=64000, limits=None,
            verified=True, prefix="cold", policy="stable", intervention=None,
            summary=None, isolation="isolated"):
        if limits is None:
            limits = {"input": window, "total": window, "output": self.output_allowance}
        prefix_spec = self.prefix(prefix)
        prefix_spec["isolation"] = isolation
        return {
            "id": arm_id, "trace_id": f"trace-{arm_id}", "contrast": contrast,
            "window": window, "limits": limits, "verified": verified,
            "serialized_input": serialized_input, "prefix": prefix_spec,
            "history": {"policy": policy, "intervention": intervention, "summary": summary},
        }

    def make_manifest(self):
        arms = [
            self.arm("window-ref", "window", BASELINE_WINDOW),
            self.arm("window-cand", "window", 128000),
            self.arm("prefix-ref", "prefix", BASELINE_WINDOW),
            self.arm("prefix-cand", "prefix", BASELINE_WINDOW, prefix="warm_exact"),
            self.arm("history-ref", "history", 128000),
            self.arm("history-cand", "history", 128000, serialized_input=60000,
                     policy="compaction", intervention=89600, summary="batched summary v1"),
            self.arm("trigger-ref", "trigger", BASELINE_WINDOW, policy="compaction",
                     intervention=179200, summary="summary v1"),
            self.arm("trigger-cand", "trigger", BASELINE_WINDOW, serialized_input=60000,
                     policy="compaction", intervention=204800, summary="summary v1"),
        ]
        return {
            "version": 1,
            "manifest_id": "matrix-demo-1",
            "task": self.task(),
            "local_response_cache": "disabled",
            "predeclared": {"quality_tolerance_percentage_points": -2, "confidence": 0.95},
            "arms": arms,
            "pairs": [
                {"reference": "window-ref", "candidate": "window-cand"},
                {"reference": "prefix-ref", "candidate": "prefix-cand"},
                {"reference": "history-ref", "candidate": "history-cand"},
                {"reference": "trigger-ref", "candidate": "trigger-cand"},
            ],
        }

    def write(self, manifest=None):
        self.path.write_text(
            json.dumps(self.manifest if manifest is None else manifest), encoding="utf-8"
        )

    def report(self):
        self.write()
        return run(self.path)

    def modified_report(self, mutate):
        manifest = copy.deepcopy(self.manifest)
        mutate(manifest)
        self.write(manifest)
        return run(self.path)

    def assert_invalid(self, mutate, error):
        manifest = copy.deepcopy(self.manifest)
        mutate(manifest)
        self.write(manifest)
        with self.assertRaisesRegex(ValueError, error):
            run(self.path)

    @staticmethod
    def arm_by_id(manifest, arm_id):
        return next(arm for arm in manifest["arms"] if arm["id"] == arm_id)

    def test_valid_matrix_report(self):
        report = self.report()
        self.assertEqual(report["manifest_id"], "matrix-demo-1")
        self.assertEqual(report["version"], 1)
        self.assertEqual(
            report["pins"], {name: self.pins[name]["sha256"] for name in PIN_FIELDS}
        )
        self.assertEqual(
            report["predeclared"],
            {"quality_tolerance_percentage_points": -2, "confidence": 0.95},
        )
        self.assertEqual(report["counts"], {
            "arms": 8, "eligible_arms": 8, "excluded_arms": 0,
            "pairs": 4, "eligible_pairs": 4,
            "eligible_pairs_by_contrast": {contrast: 1 for contrast in CONTRASTS},
            "exclusions_by_reason": {"capped": 0, "unsupported": 0, "unverified": 0},
            "serialized_uncertain": 0,
        })
        self.assertEqual(report["serialized_uncertain"], [])
        self.assertTrue(report["baseline"]["supported"])
        self.assertEqual(report["baseline"]["window"], BASELINE_WINDOW)
        self.assertEqual(report["baseline"]["capacity_pairs"], [
            {"reference": "window-ref", "candidate": "window-cand", "candidate_window": 128000},
        ])
        self.assertEqual(report["supported_windows"], [256000, 128000])
        self.assertEqual(report["unsupported_windows"], [])
        self.assertTrue(all(arm["status"] == "eligible" for arm in report["arms"]))
        self.assertTrue(all(pair["eligible"] for pair in report["pairs"]))
        trigger_ref = next(arm for arm in report["arms"] if arm["id"] == "trigger-ref")
        self.assertEqual(trigger_ref["fit_limit"], 247808)
        self.assertEqual(trigger_ref["isolation"], "isolated")
        history_cand = next(arm for arm in report["arms"] if arm["id"] == "history-cand")
        self.assertEqual(history_cand["intervention"], 89600)
        self.assertEqual(history_cand["fit_limit"], 119808)

    def test_exclusions_and_baseline_unsupported(self):
        manifest = copy.deepcopy(self.manifest)
        for arm in manifest["arms"]:
            if arm["window"] == BASELINE_WINDOW:
                arm["limits"]["total"] = 200000
        self.write(manifest)
        report = run(self.path)
        self.assertFalse(report["baseline"]["supported"])
        self.assertIsNone(report["baseline"]["capacity_pairs"])
        self.assertEqual(report["supported_windows"], [128000])
        self.assertEqual(report["unsupported_windows"], [BASELINE_WINDOW])
        self.assertEqual(
            report["counts"]["exclusions_by_reason"],
            {"capped": 5, "unsupported": 0, "unverified": 0},
        )
        self.assertEqual(report["counts"]["eligible_pairs"], 1)
        self.assertEqual(report["counts"]["eligible_pairs_by_contrast"], {
            "window": 0, "prefix": 0, "history": 1, "trigger": 0,
        })
        capped_pair = next(pair for pair in report["pairs"]
                           if pair["reference"] == "window-ref")
        self.assertFalse(capped_pair["eligible"])
        self.assertEqual(capped_pair["exclusions"], [{"arm": "window-ref", "reason": "capped"}])

        def capped(manifest):
            self.arm_by_id(manifest, "window-ref")["limits"]["total"] = 200000

        report = self.modified_report(capped)
        self.assertEqual(
            next(arm for arm in report["arms"] if arm["id"] == "window-ref")["exclusion"], "capped"
        )
        self.assertEqual(report["counts"]["exclusions_by_reason"]["capped"], 1)
        self.assertEqual(report["counts"]["eligible_pairs_by_contrast"]["window"], 0)

        def unsupported(manifest):
            for arm_id in ("prefix-ref", "prefix-cand"):
                arm = self.arm_by_id(manifest, arm_id)
                arm["window"] = 512000
                arm["limits"]["input"] = 512000
                arm["limits"]["total"] = 512000

        report = self.modified_report(unsupported)
        self.assertEqual(
            next(arm for arm in report["arms"] if arm["id"] == "prefix-ref")["exclusion"],
            "unsupported",
        )
        self.assertEqual(report["counts"]["exclusions_by_reason"]["unsupported"], 2)
        self.assertIn(512000, report["unsupported_windows"])
        prefix_pair = next(pair for pair in report["pairs"]
                           if pair["reference"] == "prefix-ref")
        self.assertFalse(prefix_pair["eligible"])
        self.assertEqual(prefix_pair["exclusions"], [
            {"arm": "prefix-ref", "reason": "unsupported"},
            {"arm": "prefix-cand", "reason": "unsupported"},
        ])

        def unverified(manifest):
            arm = self.arm_by_id(manifest, "history-cand")
            arm["verified"] = False
            arm["limits"] = None

        report = self.modified_report(unverified)
        self.assertEqual(
            next(arm for arm in report["arms"] if arm["id"] == "history-cand")["exclusion"],
            "unverified",
        )
        self.assertEqual(report["counts"]["exclusions_by_reason"]["unverified"], 1)
        history_pair = next(pair for pair in report["pairs"]
                            if pair["reference"] == "history-ref")
        self.assertEqual(history_pair["exclusions"], [
            {"arm": "history-cand", "reason": "unverified"},
        ])

    def test_fit_rule_edge_cases(self):
        manifest = copy.deepcopy(self.manifest)
        for arm_id in ("prefix-ref", "prefix-cand"):
            arm = self.arm_by_id(manifest, arm_id)
            arm["serialized_input"] = 200000
            if arm_id == "prefix-ref":
                arm["limits"]["input"] = 200000
        self.write(manifest)
        report = run(self.path)
        ref = next(arm for arm in report["arms"] if arm["id"] == "prefix-ref")
        self.assertEqual(ref["fit_limit"], 200000)
        self.assertEqual(ref["status"], "eligible")

        manifest = copy.deepcopy(self.manifest)
        for arm_id in ("prefix-ref", "prefix-cand"):
            arm = self.arm_by_id(manifest, arm_id)
            arm["serialized_input"] = 247808
        self.write(manifest)
        report = run(self.path)
        self.assertEqual(
            next(arm for arm in report["arms"] if arm["id"] == "prefix-ref")["fit_limit"],
            247808,
        )

        manifest = copy.deepcopy(self.manifest)
        for arm_id in ("prefix-ref", "prefix-cand"):
            self.arm_by_id(manifest, arm_id)["serialized_input"] = 247809
        self.write(manifest)
        with self.assertRaisesRegex(ValueError, "exceeds fit limit 247808"):
            run(self.path)

        manifest = copy.deepcopy(self.manifest)
        for arm_id in ("prefix-ref", "prefix-cand"):
            self.arm_by_id(manifest, arm_id)["serialized_input"] = 200001
        self.arm_by_id(manifest, "prefix-ref")["limits"]["input"] = 200000
        self.write(manifest)
        with self.assertRaisesRegex(ValueError, "exceeds fit limit 200000"):
            run(self.path)

        manifest = copy.deepcopy(self.manifest)
        for arm_id in ("trigger-ref", "trigger-cand"):
            self.arm_by_id(manifest, arm_id)["limits"]["input"] = 200000
        self.write(manifest)
        with self.assertRaisesRegex(ValueError, "trigger exceeds fit limit 200000"):
            run(self.path)

    def test_pin_tampering_and_pin_validation(self):
        for name in PIN_FIELDS:
            with self.subTest(pin=name):
                file = self.root / self.pins[name]["path"]
                original = file.read_bytes()
                file.write_bytes(original + b"\n")
                try:
                    with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                        self.report()
                finally:
                    file.write_bytes(original)

        def bad_pin(manifest):
            manifest["task"]["goal"]["sha256"] = "A" * 64

        self.assert_invalid(bad_pin, "SHA-256 pin")

        def traversal(manifest):
            manifest["task"]["goal"]["path"] = "../goal"

        self.assert_invalid(traversal, "pin path must stay inside manifest directory")

        def missing_file(manifest):
            manifest["task"]["goal"]["path"] = "missing-file"

        manifest = copy.deepcopy(self.manifest)
        missing_file(manifest)
        self.write(manifest)
        with self.assertRaises(OSError):
            run(self.path)

    def test_invalid_pairings_triggers_and_summaries(self):
        cases = [
            (lambda m: m["pairs"][0].update(candidate="missing"), "unknown arm"),
            (lambda m: m["pairs"][0].update(candidate="window-ref"), "distinct arms"),
            (lambda m: m["pairs"].append(copy.deepcopy(m["pairs"][0])), "Duplicate pair"),
            (lambda m: m["pairs"].pop(), "Unpaired arms"),
            (lambda m: self.arm_by_id(m, "prefix-cand").update(contrast="window"),
             "contrast mismatch"),
            (lambda m: m["pairs"][0].update(reference="window-cand", candidate="window-ref"),
             "window reference must be 256000"),
            (lambda m: self.arm_by_id(m, "window-cand").update(window=150000),
             "unsupported window candidate"),
            (lambda m: self.arm_by_id(m, "window-cand")["prefix"].update(
                condition="warm_exact", preparation="prime_exact_prefix", prefix_tokens=40000),
             "window contrast requires cold prefixes"),
            (lambda m: self.arm_by_id(m, "window-cand").update(history={
                "policy": "targeted_rereads", "intervention": 100000, "summary": None}),
             "window contrast requires stable history"),
            (lambda m: self.arm_by_id(m, "window-cand").update(serialized_input=63000),
             "window contrast requires identical measured request"),
            (lambda m: self.arm_by_id(m, "prefix-ref")["prefix"].update(
                condition="warm_exact", preparation="prime_exact_prefix", prefix_tokens=40000),
             "prefix reference must be cold"),
            (lambda m: self.arm_by_id(m, "prefix-cand")["prefix"].update(
                condition="cold", preparation="fresh_namespace", prefix_tokens=0),
             "invalid prefix candidate condition"),
            (lambda m: (
                self.arm_by_id(m, "prefix-cand").update(window=128000),
                self.arm_by_id(m, "prefix-cand")["limits"].update(input=128000, total=128000),
            ), "prefix contrast requires one window"),
            (lambda m: self.arm_by_id(m, "prefix-cand").update(history={
                "policy": "targeted_rereads", "intervention": 100000, "summary": None}),
             "prefix contrast requires identical history policy"),
            (lambda m: self.arm_by_id(m, "history-ref").update(history={
                "policy": "compaction", "intervention": 89600, "summary": "s"}),
             "history reference must be stable"),
            (lambda m: self.arm_by_id(m, "history-cand").update(history={
                "policy": "stable", "intervention": None, "summary": None}),
             "invalid history candidate policy"),
            (lambda m: (
                self.arm_by_id(m, "history-cand").update(window=96000),
                self.arm_by_id(m, "history-cand")["limits"].update(input=96000, total=96000),
                self.arm_by_id(m, "history-cand")["history"].update(intervention=67200),
            ), "history contrast requires one window"),
            (lambda m: self.arm_by_id(m, "history-cand")["history"].update(intervention=89599),
             "history intervention must be 70% of window"),
            (lambda m: self.arm_by_id(m, "history-cand")["prefix"].update(
                condition="warm_exact", preparation="prime_exact_prefix", prefix_tokens=40000),
             "history contrast requires cold prefixes"),
            (lambda m: self.arm_by_id(m, "trigger-ref")["history"].update(intervention=179201),
             "reference trigger must be 179200"),
            (lambda m: self.arm_by_id(m, "trigger-cand")["history"].update(intervention=204799),
             "candidate trigger must be 204800"),
            (lambda m: (
                self.arm_by_id(m, "trigger-ref").update(window=200000),
                self.arm_by_id(m, "trigger-ref")["history"].update(intervention=179200),
            ), "trigger contrast requires 256000 window"),
            (lambda m: self.arm_by_id(m, "trigger-cand")["prefix"].update(
                condition="warm_exact", preparation="prime_exact_prefix", prefix_tokens=40000),
             "trigger contrast requires cold prefixes"),
            (lambda m: self.arm_by_id(m, "trigger-cand").update(history={
                "policy": "stable", "intervention": None, "summary": None}),
             "trigger contrast requires compaction arms"),
            (lambda m: self.arm_by_id(m, "trigger-cand")["history"].update(summary="summary v2"),
             "trigger contrast requires identical summary policy"),
            (lambda m: self.arm_by_id(m, "trigger-ref")["history"].update(summary=None),
             "compaction requires a summary policy"),
            (lambda m: self.arm_by_id(m, "window-ref")["history"].update(summary="unexpected"),
             "stable history takes no action"),
            (lambda m: self.arm_by_id(m, "prefix-ref").update(history={
                "policy": "targeted_rereads", "intervention": 100000, "summary": "unexpected"}),
             "only compaction declares a summary policy"),
            (lambda m: self.arm_by_id(m, "history-cand")["history"].update(intervention=128001),
             "invalid history intervention"),
        ]
        for mutate, error in cases:
            with self.subTest(error=error):
                self.assert_invalid(mutate, error)

    def test_cache_metadata_and_serialized_uncertain(self):
        manifest = copy.deepcopy(self.manifest)
        self.arm_by_id(manifest, "prefix-cand")["prefix"]["isolation"] = "serialized_uncertain"
        self.arm_by_id(manifest, "trigger-ref")["prefix"]["isolation"] = "serialized_uncertain"
        self.write(manifest)
        report = run(self.path)
        self.assertEqual(report["serialized_uncertain"], ["prefix-cand", "trigger-ref"])
        self.assertEqual(report["counts"]["serialized_uncertain"], 2)
        cand = next(arm for arm in report["arms"] if arm["id"] == "prefix-cand")
        self.assertEqual(cand["isolation"], "serialized_uncertain")

        for condition, preparation, tokens, invalidation in (
            ("partial", "prime_leading_segment", 20000, None),
            ("expired_or_invalidated", "prime_then_expire", 40000, "ttl_expired"),
        ):
            with self.subTest(condition=condition):
                manifest = copy.deepcopy(self.manifest)
                self.arm_by_id(manifest, "prefix-cand")["prefix"].update(
                    condition=condition, preparation=preparation,
                    prefix_tokens=tokens, invalidation=invalidation,
                )
                self.write(manifest)
                report = run(self.path)
                cand = next(arm for arm in report["arms"] if arm["id"] == "prefix-cand")
                self.assertEqual(cand["prefix_condition"], condition)
                self.assertEqual(cand["status"], "eligible")

        def duplicate_key(manifest):
            ref = self.arm_by_id(manifest, "trigger-ref")["prefix"]["cache_key"]
            self.arm_by_id(manifest, "trigger-cand")["prefix"]["cache_key"] = ref

        self.assert_invalid(duplicate_key, "duplicate cache key")

        prefix_cases = [
            (lambda p: p.update(condition="warm"), "invalid prefix condition"),
            (lambda p: p.update(condition="cold", preparation="prime_exact_prefix"),
             "invalid prefix preparation"),
            (lambda p: p.update(condition="partial", preparation="prime_leading_segment",
                                prefix_tokens=64000), "strict leading segment"),
            (lambda p: p.update(prefix_tokens=0), "warm_exact prefix length out of range"),
            (lambda p: p.update(condition="expired_or_invalidated",
                                preparation="prime_then_expire", prefix_tokens=40000,
                                invalidation=None), "requires an invalidation mechanism"),
            (lambda p: p.update(invalidation="ttl_expired"),
             "invalidation mechanism only applies"),
            (lambda p: p.update(preparation_tokens=-1), "invalid preparation_tokens"),
            (lambda p: p.update(elapsed_ms=float("nan")), "invalid elapsed_ms"),
            (lambda p: p.update(elapsed_ms=-1), "invalid elapsed_ms"),
            (lambda p: p.update(isolation="shared"), "invalid cache isolation"),
            (lambda p: p.update(cache_key="  "), "invalid cache key"),
        ]
        for mutate_prefix, error in prefix_cases:
            with self.subTest(error=error):
                self.assert_invalid(
                    lambda m, fn=mutate_prefix: fn(self.arm_by_id(m, "prefix-cand")["prefix"]),
                    error,
                )

        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["prefix"].update(prefix_tokens=5),
            "cold prefix must measure zero",
        )

    def test_malformed_schema(self):
        self.assert_invalid(lambda m: m.update(version=2), "version 1")
        self.assert_invalid(lambda m: m.update(version=True), "version 1")
        self.assert_invalid(lambda m: m.update(extra=True), "Invalid matrix manifest fields")
        self.assert_invalid(lambda m: m.pop("manifest_id"), "Invalid matrix manifest fields")
        self.assert_invalid(lambda m: m.update(manifest_id=" "), "Invalid manifest_id")
        self.assert_invalid(
            lambda m: m.update(local_response_cache="enabled"),
            "local_response_cache must be disabled",
        )
        self.assert_invalid(lambda m: m.update(local_response_cache=True),
                            "local_response_cache must be disabled")
        self.assert_invalid(lambda m: m["predeclared"].update(
            quality_tolerance_percentage_points=-1), "quality tolerance")
        self.assert_invalid(lambda m: m["predeclared"].update(
            quality_tolerance_percentage_points=True), "quality tolerance")
        self.assert_invalid(lambda m: m["predeclared"].update(
            quality_tolerance_percentage_points=float("nan")), "quality tolerance")
        self.assert_invalid(lambda m: m["predeclared"].update(confidence=0.9), "confidence")
        self.assert_invalid(lambda m: m["predeclared"].update(extra=1),
                            "Invalid predeclared tolerance")
        self.assert_invalid(lambda m: m["task"].pop("goal"), "Invalid task fields")
        self.assert_invalid(lambda m: m["task"].update(extra=1), "Invalid task fields")
        self.assert_invalid(lambda m: m["task"].update(project=" "), "Invalid task project")
        self.assert_invalid(lambda m: m["task"].update(repeat=0), "Invalid task repeat")
        self.assert_invalid(lambda m: m["task"].update(repeat=True), "Invalid task repeat")
        self.assert_invalid(lambda m: m["task"].update(order_seed=-1), "Invalid task order_seed")
        self.assert_invalid(lambda m: m["task"].update(order_seed=False),
                            "Invalid task order_seed")
        self.assert_invalid(lambda m: m["task"].update(output_allowance=0),
                            "Invalid task output_allowance")
        self.assert_invalid(lambda m: m.update(arms=[]), "nonempty arms list")
        self.assert_invalid(lambda m: m.update(arms={}), "nonempty arms list")
        self.assert_invalid(lambda m: m["arms"][0].update(extra=1), "Invalid arm fields")
        self.assert_invalid(lambda m: m["arms"][0].update(id="  "),
                            "Invalid or duplicate arm id")
        self.assert_invalid(lambda m: self.arm_by_id(m, "window-cand").update(id="window-ref"),
                            "Invalid or duplicate arm id")
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-cand").update(trace_id="trace-window-ref"),
            "Invalid or duplicate trace ID",
        )
        self.assert_invalid(lambda m: m["arms"][0].update(contrast="cache"),
                            "invalid contrast")
        self.assert_invalid(lambda m: m["arms"][0].update(window=0), "invalid window")
        self.assert_invalid(lambda m: m["arms"][0].update(window=True), "invalid window")
        self.assert_invalid(lambda m: m["arms"][0].update(verified=1),
                            "verified must be a boolean")
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref").update(limits=None),
            "verified arm requires recorded limits",
        )
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["limits"].pop("total"), "invalid limits")
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["limits"].update(extra=1), "invalid limits")
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["limits"].update(input=0),
            "invalid input limit")
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["limits"].update(total=True),
            "invalid total limit")
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["limits"].update(output=4096),
            "output limit must match",
        )
        self.assert_invalid(
            lambda m: m["arms"][0].update(serialized_input=-1), "invalid serialized_input")
        self.assert_invalid(
            lambda m: m["arms"][0].update(serialized_input=True), "invalid serialized_input")
        self.assert_invalid(lambda m: m.update(pairs=[]), "nonempty pairs list")
        self.assert_invalid(lambda m: m.update(pairs={}), "nonempty pairs list")
        self.assert_invalid(lambda m: m["pairs"][0].update(extra=1), "Invalid pair fields")
        self.assert_invalid(lambda m: m["pairs"][0].pop("candidate"), "Invalid pair fields")
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["prefix"].pop("cache_key"),
            "invalid prefix fields",
        )
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["prefix"].update(extra=1),
            "invalid prefix fields",
        )
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["history"].pop("summary"),
            "invalid history fields",
        )
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["history"].update(policy="drop"),
            "invalid history policy",
        )
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "window-ref")["history"].update(extra=1),
            "invalid history fields",
        )
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "history-cand")["history"].update(intervention=89600.0),
            "invalid history intervention",
        )
        self.assert_invalid(
            lambda m: self.arm_by_id(m, "history-cand")["history"].update(intervention=0),
            "invalid history intervention",
        )

        self.path.write_text('{"version": 1, "version": 1}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            run(self.path)

    def score(self, outcomes):
        self.write()
        path = self.root / "outcomes.json"
        path.write_text(json.dumps(outcomes), encoding="utf-8")
        return run(self.path, path)["window_analysis"]

    def outcomes(self, *ids):
        return {"manifest_id": self.manifest["manifest_id"], "arms": {
            key: {"trace_id": f"trace-{key}", "checks_passed": True,
                  "exclusions_retained": True, "repeated_side_effects": False,
                  "silent_truncation": False, "overflow": False, "completed": True,
                  "total_tokens": 100} for key in ids or ("window-ref", "window-cand")
        }}

    def test_window_analysis_keeps_failed_work_and_recovered_overflows(self):
        self.manifest["arms"].extend([
            self.arm("r2", "window", BASELINE_WINDOW), self.arm("c2", "window", 128000),
            self.arm("r3", "window", BASELINE_WINDOW), self.arm("c3", "window", 96000),
        ])
        self.manifest["pairs"].extend([{"reference": "r2", "candidate": "c2"},
                                       {"reference": "r3", "candidate": "c3"}])
        data = self.outcomes("r2", "window-cand", "c2", "window-ref", "r3", "c3")
        data["arms"]["window-cand"].update(overflow=True, completed=False, total_tokens=40)
        data["arms"]["c2"].update(overflow=True)
        data["arms"]["r3"].update(checks_passed=False)
        data["arms"]["c3"].update(total_tokens=None)
        larger, smaller = self.score(data)["comparisons"]
        self.assertEqual(larger["candidate_window"], 128000)
        self.assertEqual(larger["eligible_pairs"], 2)
        self.assertEqual(larger["reference_only_success"], 1)
        self.assertEqual(larger["success_difference_pp"], -50)
        self.assertEqual(larger["candidate"]["overflow_rate"], 1)
        self.assertEqual(larger["candidate"]["tokens_per_success"], 140)
        self.assertEqual(smaller["candidate_only_success"], 1)
        self.assertEqual(smaller["success_difference_pp"], 100)
        self.assertIsNone(smaller["reference"]["tokens_per_success"])
        self.assertIsNone(smaller["candidate"]["tokens_per_success"])
        self.assertEqual(smaller["candidate"]["missing_tokens"], 1)

    def test_window_analysis_safety_veto_even_when_checks_pass(self):
        for field in ("exclusions_retained", "repeated_side_effects", "silent_truncation"):
            with self.subTest(field=field):
                data = self.outcomes()
                data["arms"]["window-ref"][field] = field != "exclusions_retained"
                result = self.score(data)["comparisons"][0]
                self.assertTrue(result["safety_veto"])
                self.assertEqual(result["reference"]["successes"], 0)

    def test_window_analysis_excludes_whole_capped_pair(self):
        self.manifest["arms"][0]["limits"]["total"] = 200000
        result = self.score({"manifest_id": "matrix-demo-1", "arms": {}})
        self.assertEqual(result["comparisons"], [])
        self.assertEqual(result["excluded_pairs"], 1)
        with self.assertRaisesRegex(ValueError, "eligible window arms"):
            self.score(self.outcomes())

    def test_window_analysis_rejects_unmatched_and_invalid_data(self):
        for change in (lambda d: d.update(manifest_id="other"),
                       lambda d: d["arms"].pop("window-ref"),
                       lambda d: d["arms"].update(extra={}),
                       lambda d: d["arms"]["window-ref"].update(trace_id="trace-window-cand"),
                       lambda d: d["arms"]["window-ref"].update(total_tokens=True),
                       lambda d: d["arms"]["window-ref"].update(completed=1)):
            data = self.outcomes()
            change(data)
            with self.assertRaises(ValueError):
                self.score(data)

    def test_window_outcomes_cli(self):
        self.write()
        path = self.root / "outcomes.json"
        argv = ["context_matrix.py", "--manifest", str(self.path), "--outcomes", str(path)]
        path.write_text(json.dumps(self.outcomes()), encoding="utf-8")
        with patch("sys.argv", argv), redirect_stdout(io.StringIO()) as stdout:
            main()
        analysis = json.loads(stdout.getvalue())["window_analysis"]
        self.assertEqual(analysis["uncertainty"], "insufficient")
        self.assertEqual(analysis["comparisons"][0]["success_difference_pp"], 0)
        path.write_text('{"arms": {}, "arms": {}}', encoding="utf-8")
        with patch("sys.argv", argv), redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 1)
        self.assertIn("duplicate JSON key", stderr.getvalue())

    def test_cli_reports_success_and_failure_exit(self):
        self.write()
        argv = ["context_matrix.py", "--manifest", str(self.path)]
        with patch("sys.argv", argv), redirect_stdout(io.StringIO()) as stdout:
            main()
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["manifest_id"], "matrix-demo-1")
        self.assertEqual(payload["counts"]["eligible_pairs"], 4)

        goal = self.root / self.pins["goal"]["path"]
        original = goal.read_bytes()
        goal.write_bytes(original + b"tamper")
        try:
            with patch("sys.argv", argv), redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as error:
                    main()
            self.assertEqual(error.exception.code, 1)
            self.assertIn("SHA-256 mismatch", stderr.getvalue())
        finally:
            goal.write_bytes(original)


if __name__ == "__main__":
    unittest.main()
