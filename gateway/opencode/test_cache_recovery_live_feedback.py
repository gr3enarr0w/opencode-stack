"""Focused tests for the manually opt-in cache recovery live probe.

These tests never contact a gateway or provider. They cover the command gate,
bounded arm plan, shared session key per arm, synthetic fallback labelling,
provider-reported counters, exact-output comparison and redaction.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

if __package__:
    from . import cache_recovery_live as live
else:
    import cache_recovery_live as live

import personal_calibration as pc


DEFAULT_USAGE = {
    "prompt_tokens": 100,
    "completion_tokens": 10,
    "prompt_tokens_details": {"cached_tokens": 60},
}


class RecordingGateway:
    def __init__(self, outputs=None, usages="default", errors=None):
        self.calls = []
        self.outputs = list(outputs or ["exact output"])
        self.usages = usages
        self.errors = errors or {}

    def __call__(self, path, key, payload=None, session=False, timeout=12,
                 session_key=None):
        index = len(self.calls)
        self.calls.append({
            "path": path,
            "key": key,
            "payload": payload,
            "session": session,
            "timeout": timeout,
            "session_key": session_key,
        })
        if index in self.errors:
            raise self.errors[index]
        output = self.outputs[min(index, len(self.outputs) - 1)]
        response = {
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": output},
            }]
        }
        if self.usages == "default":
            usage = DEFAULT_USAGE
        else:
            usage = self.usages[min(index, len(self.usages) - 1)]
        if usage is not None:
            response["usage"] = usage
        return response


def run_probe(gateway, **overrides):
    arguments = {
        "request_fn": gateway,
        "key": "fixture-scoped-key",
        "primary_model": "fixture-primary",
        "fallback_model": "fixture-fallback",
        "repetitions": 1,
        "opt_in": True,
    }
    arguments.update(overrides)
    return live.run_live_trial("Return exactly OK.", **arguments)


class CacheRecoveryLiveFeedbackTests(unittest.TestCase):
    def test_cli_requires_explicit_opt_in(self):
        gateway = RecordingGateway()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = live.main(["--task", "reply ok"], request_fn=gateway)

        self.assertEqual(status, 2)
        self.assertEqual(gateway.calls, [])
        self.assertIn("--opt-in-live", out.getvalue() + err.getvalue())

    def test_opt_in_cli_also_requires_both_model_aliases(self):
        gateway = RecordingGateway()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = live.main(["--opt-in-live"], request_fn=gateway)

        self.assertEqual(status, 2)
        self.assertEqual(gateway.calls, [])
        self.assertIn("--primary-model", err.getvalue())

    def test_plan_is_bounded_and_labels_injected_fallback(self):
        arms = live.build_arms()
        self.assertEqual(
            [arm.name for arm in arms],
            ["warm_stable", "deliberate_switch", "client_fallback_after_rejection"],
        )
        self.assertTrue(all(arm.max_requests <= live.MAX_REQUESTS_PER_ARM for arm in arms))
        self.assertEqual([arm.max_requests for arm in arms], [2, 2, 3])
        fallback = arms[2]
        self.assertEqual(fallback.fallback_kind, "client_synthetic_rejection")
        self.assertFalse(fallback.server_failover)
        self.assertTrue(fallback.synthetic_exclusion)

    def test_plan_rejects_unbounded_repetitions_and_invalid_models(self):
        gateway = RecordingGateway()
        with self.assertRaises(ValueError):
            run_probe(gateway, repetitions=live.MAX_REPETITIONS + 1)
        with self.assertRaises(ValueError):
            run_probe(gateway, primary_model="bad model name")
        with self.assertRaises(ValueError):
            run_probe(gateway, opt_in=False)
        self.assertEqual(gateway.calls, [])

    def test_single_session_key_per_arm_and_bounded_requests(self):
        gateway = RecordingGateway(outputs=["same", "same", "same", "same", "same", "rejected", "same"])
        report = run_probe(gateway)

        self.assertEqual(len(gateway.calls), 7)
        self.assertEqual(report["request_budget"], 7)
        self.assertEqual(
            [call["payload"]["model"] for call in gateway.calls],
            [
                "fixture-primary", "fixture-primary",
                "fixture-primary", "fixture-fallback",
                "fixture-primary", "fixture-primary", "fixture-fallback",
            ],
        )
        for call in gateway.calls:
            self.assertEqual(call["path"], "/v1/chat/completions")
            self.assertFalse(call["session"])
            self.assertIs(call["payload"]["disable_fallbacks"], True)
            self.assertEqual(call["payload"]["num_retries"], 0)
            self.assertEqual(call["payload"]["max_tokens"], live.OUTPUT_TOKENS)

        arm_slices = {
            "warm_stable": gateway.calls[0:2],
            "deliberate_switch": gateway.calls[2:4],
            "client_fallback_after_rejection": gateway.calls[4:7],
        }
        per_arm_keys = {
            arm: {call["session_key"] for call in calls}
            for arm, calls in arm_slices.items()
        }
        for keys in per_arm_keys.values():
            self.assertEqual(len(keys), 1)
        self.assertEqual(len({next(iter(keys)) for keys in per_arm_keys.values()}), 3)
        self.assertEqual(
            {arm: report["arms"][arm]["requests"] for arm in arm_slices},
            {arm: len(calls) for arm, calls in arm_slices.items()},
        )
        self.assertTrue(report["executable_success"])
        self.assertTrue(report["exact_output"])
        self.assertFalse(report["config_changed"])
        self.assertFalse(report["outage_induced"])

        dumped = json.dumps(report)
        for forbidden in (
            "fixture-scoped-key",
            "fixture-primary",
            "fixture-fallback",
            "Return exactly OK.",
            *[key for keys in per_arm_keys.values() for key in keys],
        ):
            self.assertNotIn(forbidden, dumped)

    def test_provider_reported_counters_and_synthetic_exclusion(self):
        usages = [
            {"prompt_tokens": 11, "completion_tokens": 2,
             "prompt_tokens_details": {"cached_tokens": 5}},
            {"prompt_tokens": 20, "completion_tokens": 3,
             "prompt_tokens_details": {"cached_tokens": 8}},
            {"prompt_tokens": 31, "completion_tokens": 4,
             "prompt_tokens_details": {"cached_tokens": 9}},
            {"prompt_tokens": 41, "completion_tokens": 5,
             "prompt_tokens_details": {"cached_tokens": 0}},
            {"prompt_tokens": 51, "completion_tokens": 6,
             "prompt_tokens_details": {"cached_tokens": 12}},
            {"prompt_tokens": 999, "completion_tokens": 99,
             "prompt_tokens_details": {"cached_tokens": 999}},
            {"prompt_tokens": 71, "completion_tokens": 7,
             "prompt_tokens_details": {"cached_tokens": 21}},
        ]
        gateway = RecordingGateway(usages=usages)
        report = run_probe(gateway)

        stable = report["arms"]["warm_stable"]
        self.assertEqual(stable["provider_counters"],
                         {"input_tokens": 31, "cached_input_tokens": 13, "output_tokens": 5})
        self.assertEqual(
            [
                {
                    "turn": turn["turn"],
                    "phase": turn["phase"],
                    "deployment": turn["deployment"],
                    "input_tokens": turn["input_tokens"],
                    "cached_input_tokens": turn["cached_input_tokens"],
                    "output_tokens": turn["output_tokens"],
                    "fresh_input_tokens": turn["fresh_input_tokens"],
                }
                for turn in stable["accepted_turns"]
            ],
            [
                {"turn": 1, "phase": "warmup", "deployment": "primary",
                 "input_tokens": 11, "cached_input_tokens": 5, "output_tokens": 2,
                 "fresh_input_tokens": 6},
                {"turn": 2, "phase": "followup", "deployment": "primary",
                 "input_tokens": 20, "cached_input_tokens": 8, "output_tokens": 3,
                 "fresh_input_tokens": 12},
            ],
        )
        self.assertAlmostEqual(stable["accepted_turns"][0]["cached_fraction"], 5 / 11)
        self.assertAlmostEqual(stable["accepted_turns"][1]["cached_fraction"], 8 / 20)
        # The followup fraction excludes the warmup counters (8/20, not 13/31).
        self.assertAlmostEqual(stable["followup_cached_fraction"], 8 / 20)
        self.assertTrue(stable["followup_excludes_warmup"])
        self.assertTrue(stable["followup_counters_complete"])

        switched = report["arms"]["deliberate_switch"]
        self.assertEqual(
            [(turn["deployment"], turn["input_tokens"], turn["cached_input_tokens"])
             for turn in switched["accepted_turns"]],
            [("primary", 31, 9), ("fallback", 41, 0)],
        )
        self.assertEqual(switched["followup_cached_fraction"], 0.0)

        fallback = report["arms"]["client_fallback_after_rejection"]
        self.assertEqual(fallback["fallback_kind"], "client_synthetic_rejection")
        self.assertTrue(fallback["synthetic_excluded"])
        self.assertFalse(fallback["server_failover"])
        self.assertEqual(fallback["synthetic_rejected_requests"], 1)
        self.assertEqual(fallback["accepted_requests"], 2)
        self.assertEqual(fallback["requests"], 3)
        self.assertEqual(fallback["errors"], [])
        self.assertEqual(fallback["provider_counters"],
                         {"input_tokens": 122, "cached_input_tokens": 33, "output_tokens": 13})
        # The rejected response's usage is kept out of accepted turns and totals.
        self.assertEqual(
            [(turn["deployment"], turn["input_tokens"], turn["cached_input_tokens"],
              turn["output_tokens"])
             for turn in fallback["accepted_turns"]],
            [("primary", 51, 12, 6), ("fallback", 71, 21, 7)],
        )
        self.assertAlmostEqual(fallback["followup_cached_fraction"], 21 / 71)
        self.assertNotIn(
            999,
            [
                turn[key]
                for turn in fallback["accepted_turns"]
                for key in (
                    "input_tokens",
                    "cached_input_tokens",
                    "output_tokens",
                    "fresh_input_tokens",
                )
            ],
        )
        self.assertTrue(report["provider_reported_counters"])
        self.assertTrue(report["synthetic_exclusion"])
        self.assertTrue(report["fallback_injection"]["distinct_from_server_failover"])
        self.assertEqual(report["classification"], "inconclusive")
        self.assertEqual(report["routing_experiment"], "skip_inconclusive")
        self.assertEqual(report["cache_attribution"], "none")
        self.assertEqual(
            report["cache_observation_limits"],
            ["total_input_tokens_differ_by_model", "provider_prefixes_may_be_warm_across_arms"],
        )
        dumped = json.dumps(report)
        self.assertNotIn("avoidable", dumped)
        self.assertNotIn("miss_observed", dumped)
        self.assertNotIn("causal", dumped)

    def test_missing_or_masked_usage_stays_inconclusive(self):
        for usage in (
            None,
            {"prompt_tokens": 100, "completion_tokens": 10},
            {"prompt_tokens": 100, "completion_tokens": 10,
             "prompt_tokens_details": {"cached_tokens": None}},
        ):
            with self.subTest(usage=usage):
                gateway = RecordingGateway(usages=[usage])
                report = run_probe(gateway)
                self.assertEqual(report["classification"], "inconclusive")
                stable = report["arms"]["warm_stable"]
                self.assertFalse(stable["counter_complete"])
                self.assertIsNone(stable["provider_counters"]["cached_input_tokens"])
                self.assertFalse(stable["followup_counters_complete"])
                self.assertIsNone(stable["followup_cached_fraction"])
                self.assertIsNone(stable["accepted_turns"][1]["cached_fraction"])
                self.assertIsNone(stable["accepted_turns"][1]["fresh_input_tokens"])
                self.assertEqual(report["routing_experiment"], "skip_inconclusive")

    def test_exact_output_mismatch_is_reported_without_claiming_success(self):
        outputs = ["same", "same", "same", "changed", "same", "synthetic-rejected", "same"]
        gateway = RecordingGateway(outputs=outputs)
        report = run_probe(gateway)

        self.assertTrue(report["arms"]["warm_stable"]["exact_output_match"])
        self.assertFalse(report["arms"]["deliberate_switch"]["exact_output_match"])
        self.assertTrue(report["arms"]["client_fallback_after_rejection"]["exact_output_match"])
        self.assertFalse(report["exact_output"])
        self.assertEqual(report["classification"], "inconclusive")
        digest = sha256(b"same").hexdigest()
        self.assertEqual(
            report["arms"]["client_fallback_after_rejection"]["output_sha256"],
            [digest, digest],
        )

    def test_real_primary_error_is_not_relabelled_as_synthetic_rejection(self):
        error = HTTPError(pc.URL + "/v1/chat/completions", 503, "fixture", {}, None)
        gateway = RecordingGateway(outputs=["same"], errors={5: error})
        report = run_probe(gateway)

        fallback = report["arms"]["client_fallback_after_rejection"]
        self.assertEqual(fallback["synthetic_rejected_requests"], 0)
        self.assertEqual(fallback["requests"], 2)
        self.assertEqual(fallback["accepted_requests"], 1)
        self.assertEqual(len(fallback["accepted_turns"]), 1)
        self.assertIsNone(fallback["followup_cached_fraction"])
        self.assertEqual(fallback["errors"], ["service_outage"])
        self.assertFalse(fallback["server_failover"])
        self.assertFalse(report["executable_success"])
        self.assertEqual(report["classification"], "executable_failure")
        self.assertEqual(report["routing_experiment"], "skip_inconclusive")

    def test_local_request_session_key_header_and_no_config_mutation(self):
        captured = {}

        class Opener:
            def open(self, request, timeout=12):
                captured["headers"] = dict(request.header_items())
                captured["timeout"] = timeout
                return io.StringIO(json.dumps({"ok": True}))

        with patch.object(pc, "build_opener", return_value=Opener()):
            result = pc.local_request(
                "/v1/chat/completions",
                "fixture-key",
                {"model": "fixture"},
                session=True,
                timeout=5,
                session_key="shared-arm-session",
            )

        self.assertEqual(result, {"ok": True})
        headers = {key.lower(): value for key, value in captured["headers"].items()}
        self.assertEqual(headers["x-litellm-session-id"], "shared-arm-session")
        self.assertEqual(captured["timeout"], 5)

    def test_cli_opt_in_emits_redacted_json_report(self):
        gateway = RecordingGateway(outputs=["same"])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = live.main([
                "--opt-in-live",
                "--primary-model", "fixture-primary",
                "--fallback-model", "fixture-fallback",
                "--task", "Return exactly OK.",
            ], request_fn=gateway, key="fixture-scoped-key")

        self.assertEqual(status, 0, err.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report["mode"], "manual_opt_in_live_probe")
        self.assertFalse(report["config_changed"])
        self.assertFalse(report["outage_induced"])
        self.assertTrue(report["manual_opt_in"])
        self.assertEqual(report["classification"], "inconclusive")
        self.assertEqual(report["routing_experiment"], "skip_inconclusive")
        self.assertAlmostEqual(
            report["arms"]["warm_stable"]["followup_cached_fraction"], 60 / 100
        )
        dumped = out.getvalue()
        for forbidden in ("fixture-scoped-key", "fixture-primary", "fixture-fallback"):
            self.assertNotIn(forbidden, dumped)


if __name__ == "__main__":
    unittest.main()
