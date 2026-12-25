"""Unit and capability regressions for inactive per-task effort decisions."""

import json
import math
import unittest

from effort_decision import (
    Decision,
    Deployment,
    Event,
    Evidence,
    decide,
    record,
)
from provider_profiles import effort_options, generate


def route(alias="primary", levels=("low", "medium", "high"), *, reasoning="effort", default=None):
    value = {
        "alias": alias,
        "profile": "local",
        "model": "openai/" + alias,
        "capabilities": {"tools": True, "reasoning": reasoning, "efforts": list(levels)},
    }
    if default is not None:
        value["effort"] = default
    return value


ROUTINE = Evidence("a1", uncertainty=0.1, risk=0.1, constraints=0.0)
AMBIGUOUS = Evidence("a2", uncertainty=0.9, risk=0.2, constraints=0.2)
ARCHITECTURE = Evidence("a3", uncertainty=0.9, risk=0.9, constraints=0.9)
MID = Evidence("m1", uncertainty=0.7, risk=0.7, constraints=0.7)
FAILED_ONCE = Evidence("a1", uncertainty=0.3, risk=0.4, constraints=0.1, failures=1)
FAILED_TWICE = Evidence("a1", uncertainty=0.3, risk=0.4, constraints=0.1, failures=2)


class EffortDecisionTests(unittest.TestCase):
    def test_levels_are_evaluated_against_declared_capabilities(self):
        three = Deployment.from_route(route("three", ("low", "medium", "high")))
        two = Deployment.from_route(route("two", ("low", "high")))
        many = Deployment.from_route(
            route("many", ("none", "minimal", "low", "medium", "high", "xhigh")))
        self.assertEqual(decide(ROUTINE, three).confirmed, "low")
        self.assertEqual(decide(AMBIGUOUS, three).confirmed, "medium")
        self.assertEqual(decide(ARCHITECTURE, three).confirmed, "high")
        self.assertEqual(decide(ROUTINE, two).confirmed, "low")
        self.assertEqual(decide(MID, three).confirmed, "medium")
        self.assertEqual(decide(MID, two).confirmed, "high")
        self.assertEqual(decide(ROUTINE, many).confirmed, "minimal")
        self.assertEqual(decide(MID, many).confirmed, "medium")

    def test_routine_edit_never_automatically_disables_thinking(self):
        deployment = Deployment.from_route(route("mixed", ("none", "low", "high")))
        decision = decide(ROUTINE, deployment)
        self.assertEqual(decision.confirmed, "low")
        self.assertEqual(decision.reason, "evidence_selection")
        self.assertEqual(decision.supported, ("none", "low", "high"))
        self.assertTrue(decide(ROUTINE, deployment, override="none").confirmed == "none")
        only_disabled = Deployment.from_route(route("off-only", ("none", "high")))
        self.assertEqual(decide(ROUTINE, only_disabled).confirmed, "high")
        only_none = Deployment.from_route(route("none-only", ("none",)))
        result = decide(ROUTINE, only_none)
        self.assertIsNone(result.confirmed)
        self.assertEqual(result.reason, "no_reasoning_levels")

    def test_evidence_dimensions_change_selection_monotonically(self):
        deployment = Deployment.from_route(route())
        routine = decide(ROUTINE, deployment).confirmed
        uncertain = decide(Evidence("u", uncertainty=0.9), deployment).confirmed
        risky = decide(Evidence("r", risk=0.9), deployment).confirmed
        constrained = decide(Evidence("c", constraints=0.9), deployment).confirmed
        base = Evidence("f", uncertainty=0.4, risk=0.2, constraints=0.1)
        before = decide(base, deployment).confirmed
        after = decide(Evidence("f", uncertainty=0.4, risk=0.2, constraints=0.1,
                                failures=1), deployment).confirmed
        self.assertEqual(routine, "low")
        self.assertEqual(uncertain, "medium")
        self.assertEqual(risky, "medium")
        self.assertEqual(constrained, "medium")
        self.assertEqual(before, "low")
        self.assertEqual(after, "medium")

    def test_handoff_steps_down_and_retry_escalates_again_while_continuation_holds(self):
        deployment = Deployment.from_route(route())
        planning = decide(ARCHITECTURE, deployment, event=Event.NEW_TURN)
        self.assertEqual((planning.confirmed, planning.reason), ("high", "evidence_selection"))

        handoff = decide(ROUTINE, deployment, previous=planning, event=Event.HANDOFF)
        self.assertEqual(handoff.confirmed, "low")
        self.assertEqual(handoff.reason, "handoff_reassessment")
        self.assertEqual(handoff.previous, "high")

        retry = decide(FAILED_ONCE, deployment, previous=handoff, event=Event.RETRY)
        self.assertEqual(retry.confirmed, "medium")
        self.assertEqual(retry.reason, "retry_escalated")
        self.assertEqual(retry.previous, "low")

        again = decide(FAILED_TWICE, deployment, previous=retry, event=Event.RETRY)
        self.assertEqual(again.confirmed, "high")
        self.assertEqual(again.reason, "retry_escalated")
        self.assertEqual(again.previous, "medium")

        continuation = decide(ROUTINE, deployment, previous=again, event=Event.CONTINUATION)
        self.assertEqual(continuation.confirmed, "high")
        self.assertEqual(continuation.reason, "continuation_preserved")
        self.assertEqual(continuation.previous, "high")

    def test_continuation_preserves_only_the_same_operation_and_deployment(self):
        deployment = Deployment.from_route(route())
        selected = decide(ARCHITECTURE, deployment, event=Event.NEW_TURN)
        same_operation = Evidence("a3", uncertainty=0.1, risk=0.1, constraints=0.0)
        same = decide(same_operation, deployment, previous=selected, event=Event.CONTINUATION)
        self.assertEqual((same.confirmed, same.reason), ("high", "continuation_preserved"))
        other_assignment = decide(
            Evidence("other", uncertainty=0.1),
            deployment,
            previous=selected,
            event=Event.CONTINUATION,
        )
        self.assertEqual(other_assignment.confirmed, "low")
        self.assertEqual(other_assignment.reason, "continuation_recomputed")
        unknown_assignment = decide(
            Evidence(None, uncertainty=0.1),
            deployment,
            previous=selected,
            event=Event.CONTINUATION,
        )
        self.assertEqual(unknown_assignment.confirmed, "low")
        self.assertEqual(unknown_assignment.reason, "continuation_recomputed")
        other_deployment = Deployment.from_route(route("backup", ("low", "high")))
        changed = decide(
            same_operation,
            other_deployment,
            previous=selected,
            event=Event.CONTINUATION,
        )
        self.assertEqual(changed.reason, "continuation_recomputed")

    def test_cross_assignment_and_cross_deployment_retries_do_not_escalate(self):
        deployment = Deployment.from_route(route())
        selected = decide(ARCHITECTURE, deployment, event=Event.NEW_TURN)
        other_operation = decide(
            Evidence("other", uncertainty=0.1, failures=1),
            deployment,
            previous=selected,
            event=Event.RETRY,
        )
        self.assertEqual((other_operation.confirmed, other_operation.reason),
                         ("low", "retry_reassessment"))
        backup = Deployment.from_route(route("backup", ("low", "high")))
        other_deployment = decide(
            Evidence("a3", uncertainty=0.1, failures=1),
            backup,
            previous=selected,
            event=Event.RETRY,
        )
        self.assertEqual((other_deployment.confirmed, other_deployment.reason),
                         ("low", "retry_reassessment"))
        unknown_assignment = decide(
            Evidence(None, uncertainty=0.1, failures=1),
            deployment,
            previous=selected,
            event=Event.RETRY,
        )
        self.assertEqual((unknown_assignment.confirmed, unknown_assignment.reason),
                         ("low", "retry_reassessment"))
        without_failure = decide(
            Evidence("a3", uncertainty=0.1, failures=0),
            deployment,
            previous=selected,
            event=Event.RETRY,
        )
        self.assertEqual((without_failure.confirmed, without_failure.reason),
                         ("low", "retry_reassessment"))

    def test_explicit_override_and_configured_default_selection_are_preserved(self):
        deployment = Deployment.from_route(route())
        explicit = decide(ROUTINE, deployment, override="high")
        self.assertEqual((explicit.requested, explicit.confirmed), ("high", "high"))
        self.assertEqual(explicit.reason, "explicit_override")
        self.assertTrue(explicit.explicit)
        continued = decide(ROUTINE, deployment, previous=explicit, event=Event.CONTINUATION)
        self.assertEqual((continued.confirmed, continued.reason),
                         ("high", "continuation_preserved"))

        defaulted = Deployment.from_route(route(default="high"))
        configured = decide(ROUTINE, defaulted)
        self.assertEqual((configured.requested, configured.confirmed), ("high", "high"))
        self.assertEqual(configured.reason, "explicit_override")
        self.assertTrue(configured.explicit)

        default_only = {
            "alias": "default-only",
            "profile": "local",
            "model": "openai/default-only",
            "effort": "high",
            "capabilities": {"tools": True},
        }
        only = Deployment.from_route(default_only)
        self.assertEqual(only.supported, ("high",))
        preserved = decide(ROUTINE, only)
        self.assertEqual((preserved.confirmed, preserved.reason), ("high", "explicit_override"))

    def test_unsupported_override_reports_requested_and_confirmed_separately(self):
        deployment = Deployment.from_route(route())
        adjusted = decide(ROUTINE, deployment, override="xhigh")
        self.assertEqual(adjusted.requested, "xhigh")
        self.assertEqual(adjusted.confirmed, "high")
        self.assertEqual(adjusted.reason, "explicit_unsupported")
        self.assertTrue(adjusted.explicit)
        self.assertNotIn("xhigh", adjusted.supported)

        unknown = decide(ROUTINE, Deployment("unknown", "unknown"), override="high")
        self.assertEqual((unknown.requested, unknown.confirmed), ("high", None))
        self.assertEqual(unknown.reason, "capabilities_unknown")

        arbitrary = decide(ROUTINE, deployment, override="turbo")
        self.assertEqual((arbitrary.requested, arbitrary.confirmed), ("turbo", None))
        self.assertEqual(arbitrary.reason, "explicit_unsupported")

    def test_unknown_fixed_and_toggle_capabilities_keep_defaults(self):
        unknown = Deployment.from_route({
            "alias": "unknown", "profile": "local", "model": "openai/unknown",
            "capabilities": {"tools": True, "reasoning": "unknown"},
        })
        result = decide(ARCHITECTURE, unknown)
        self.assertEqual((result.confirmed, result.reason), (None, "capabilities_unknown"))
        continued = decide(
            ARCHITECTURE,
            unknown,
            previous=result,
            event=Event.CONTINUATION,
        )
        self.assertEqual((continued.confirmed, continued.reason),
                         (None, "capabilities_unknown"))

        fixed = Deployment.from_route({
            "alias": "fixed", "profile": "local", "model": "openai/fixed",
            "capabilities": {"tools": True, "reasoning": "fixed"},
        })
        result = decide(ARCHITECTURE, fixed)
        self.assertEqual((result.confirmed, result.reason), (None, "fixed_capability"))
        fixed_continued = decide(
            ARCHITECTURE,
            fixed,
            previous=result,
            event=Event.CONTINUATION,
        )
        self.assertEqual((fixed_continued.confirmed, fixed_continued.reason),
                         (None, "fixed_capability"))

        toggle = Deployment.from_route({
            "alias": "deepseek", "profile": "local",
            "model": "opencode_go/deepseek-v4.1-flash",
            "capabilities": {"tools": True, "reasoning": "toggle"},
        })
        self.assertEqual(toggle.supported, ("off", "on"))
        automatic = decide(ARCHITECTURE, toggle)
        self.assertEqual((automatic.confirmed, automatic.reason), (None, "toggle_preserved"))
        selected = decide(ROUTINE, toggle, override="on")
        self.assertEqual((selected.confirmed, selected.reason), ("on", "explicit_override"))
        unsupported = decide(ROUTINE, toggle, override="high")
        self.assertEqual((unsupported.requested, unsupported.confirmed), ("high", None))
        self.assertEqual(unsupported.reason, "explicit_unsupported")

    def test_fallback_recomputes_supported_levels_and_recovers(self):
        primary = Deployment.from_route(route("primary", ("low", "medium", "high")))
        backup = Deployment.from_route(route("backup", ("low", "high")))
        unknown = Deployment("unknown", "unknown")
        selected = decide(MID, primary)
        self.assertEqual(selected.confirmed, "medium")

        fallback = decide(MID, backup, previous=selected, event=Event.FALLBACK)
        self.assertEqual(fallback.confirmed, "high")
        self.assertEqual(fallback.reason, "fallback_recomputed")
        self.assertTrue(fallback.fallback)
        self.assertEqual(fallback.previous, "medium")

        recovered = decide(MID, primary, previous=fallback, event=Event.FALLBACK)
        self.assertEqual(recovered.confirmed, "medium")
        self.assertTrue(recovered.fallback)
        self.assertEqual(recovered.previous, "high")

        degraded = decide(MID, unknown, previous=fallback, event=Event.FALLBACK)
        self.assertIsNone(degraded.confirmed)
        self.assertEqual(degraded.reason, "capabilities_unknown")
        self.assertTrue(degraded.fallback)

        explicit = decide(ROUTINE, backup, override="xhigh", event=Event.FALLBACK)
        self.assertEqual((explicit.requested, explicit.confirmed), ("xhigh", "high"))
        self.assertEqual(explicit.reason, "explicit_unsupported")
        self.assertTrue(explicit.fallback)

    def test_new_turn_reassesses_without_borrowing_previous_effort(self):
        deployment = Deployment.from_route(route())
        prior = decide(ARCHITECTURE, deployment)
        fresh = decide(ROUTINE, deployment, previous=prior, event=Event.NEW_TURN)
        self.assertEqual(fresh.confirmed, "low")
        self.assertEqual(fresh.reason, "evidence_selection")
        self.assertEqual(fresh.previous, "high")

    def test_existing_capability_contract_and_generated_variants_match(self):
        primary = route("primary", ("low", "medium", "high"), default="high")
        primary["fallbacks"] = ["backup"]
        backup = route("backup", ("low", "medium", "high"))
        decider = {"alias": "decider", "profile": "local", "model": "strands_decider/local"}
        local = {"id": "local", "connected": True, "operator": "local", "account": "local",
                 "endpoint": "http://127.0.0.1:11434/v1"}
        config, client = generate(
            [local],
            [primary, backup, decider],
            environ={},
            allow_paid=False,
            routing={
                "classifier": "decider",
                "default": "primary",
                "tiers": {
                    "SIMPLE": ["primary"],
                    "MEDIUM": ["primary"],
                    "COMPLEX": ["backup"],
                    "REASONING": ["backup"],
                },
            },
        )
        models = client["providers"]["local-gateway"]["models"]
        deployed = {row["model_name"]: row for row in config["model_list"]}
        for alias in ("primary", "backup"):
            deployment = Deployment.from_route(
                primary if alias == "primary" else backup)
            expected_variants = tuple(variant["id"] for variant in models[alias]["variants"])
            self.assertEqual(deployment.supported, expected_variants)
            self.assertEqual(
                deployed[alias]["litellm_params"].get("reasoning_effort"),
                deployment.default,
            )
        self.assertEqual(Deployment.from_route(primary).default, "high")
        self.assertEqual(decide(ROUTINE, Deployment.from_route(primary)).confirmed, "high")

        toggle = {
            "alias": "deepseek", "profile": "local",
            "model": "opencode_go/deepseek-v4.1-flash",
            "capabilities": {"tools": True, "reasoning": "toggle"},
        }
        _, variants = effort_options(toggle)
        self.assertEqual(Deployment.from_route(toggle).supported, tuple(variants))

        for invalid in (
            route("bad-level", ("unknown",)),
            route("fixed-with-levels", ("low",), reasoning="fixed"),
            {"alias": "bad-toggle", "profile": "local", "model": "openai/x",
             "capabilities": {"tools": True, "reasoning": "toggle"}},
        ):
            with self.subTest(alias=invalid["alias"]), self.assertRaises(ValueError):
                Deployment.from_route(invalid)

    def test_record_keeps_requested_confirmed_fallback_and_safe_usage(self):
        deployment = Deployment.from_route(route("backup", ("low", "high")))
        decision = decide(
            Evidence("SECRET PROMPT DETAILS", uncertainty=0.1),
            deployment,
            override="max",
            event=Event.FALLBACK,
        )
        self.assertEqual((decision.requested, decision.confirmed), ("max", "high"))
        report = record(
            decision,
            observed_effort="high",
            usage={
                "prompt_tokens": 100,
                "reasoning_tokens": 250,
                "output_tokens": 40,
                "recorded_cost_usd": 0.0,
                "response_time_seconds": 1.5,
                "prompt": "SECRET PROMPT DETAILS",
                "messages": [{"content": "private"}],
                "unrelated": 9,
            },
        )
        self.assertEqual(report["deployment"], "backup")
        self.assertEqual(report["requested_effort"], "max")
        self.assertEqual(report["confirmed_effort"], "high")
        self.assertEqual(report["observed_effort"], "high")
        self.assertEqual(report["reason"], "explicit_unsupported")
        self.assertTrue(report["explicit"])
        self.assertTrue(report["fallback"])
        self.assertIsNone(report["previous_effort"])
        self.assertEqual(report["usage"], {
            "prompt_tokens": 100,
            "reasoning_tokens": 250,
            "output_tokens": 40,
            "recorded_cost_usd": 0.0,
            "response_time_seconds": 1.5,
        })
        self.assertNotIn("SECRET", json.dumps(report))

        unobserved = record(decide(ROUTINE, deployment))
        self.assertEqual(unobserved["confirmed_effort"], "low")
        self.assertIsNone(unobserved["observed_effort"])

        filtered = record(decision, usage={
            "prompt_tokens": -1,
            "output_tokens": True,
            "reasoning_tokens": math.nan,
            "recorded_cost_usd": "free",
            "response_time_seconds": math.inf,
        })
        self.assertEqual(filtered["usage"], {})
        self.assertIsNone(filtered["observed_effort"])
        with self.assertRaises(ValueError):
            record(decision, observed_effort="SECRET PROMPT DETAILS")

    def test_invalid_inputs_are_rejected(self):
        deployment = Deployment.from_route(route())
        for field in ("uncertainty", "risk", "constraints"):
            for value in (-0.1, 1.1, math.nan, math.inf, True, "high"):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    Evidence(**{field: value})
        for failures in (-1, True, 1.5, "1"):
            with self.subTest(failures=failures), self.assertRaises(ValueError):
                Evidence(failures=failures)
        with self.assertRaises(ValueError):
            Evidence(assignment=" ")
        with self.assertRaises(TypeError):
            decide({}, deployment)
        with self.assertRaises(TypeError):
            decide(ROUTINE, {})
        with self.assertRaises(TypeError):
            decide(ROUTINE, deployment, previous={})
        with self.assertRaises(TypeError):
            decide(ROUTINE, deployment, event="retry")
        with self.assertRaises(ValueError):
            decide(ROUTINE, deployment, override="")
        with self.assertRaises(ValueError):
            Deployment("bad", "effort", ("low",), default="high")
        with self.assertRaises(ValueError):
            Deployment("bad", "toggle", controls=("off", "on"), default="on")
        with self.assertRaises(TypeError):
            record({})
        with self.assertRaises(TypeError):
            record(decide(ROUTINE, deployment), usage=[])


if __name__ == "__main__":
    unittest.main()
