"""Unit, callback and capability regressions for opt-in per-task effort decisions."""

import copy
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from effort_decision import (
    Decision,
    Deployment,
    EffortSelector,
    Event,
    Evidence,
    decide,
    record,
)
from provider_profiles import effort_options, generate, stamp_effort_decision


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

TASK_A = "a" * 32
TASK_B = "b" * 32


def deployment_row(alias="primary", levels=("low", "medium", "high"), *,
                   reasoning="effort", default=None, model=None, ident=None):
    if model is None:
        model = ("opencode_go/deepseek-v4.1-flash" if reasoning == "toggle"
                 else "openai/" + alias)
    caps = {"tools": True}
    route = {"alias": alias, "profile": "local", "model": model, "capabilities": caps}
    if reasoning == "toggle":
        caps["reasoning"] = "toggle"
    elif reasoning in ("fixed", "unknown"):
        caps["reasoning"] = reasoning
    else:
        caps["reasoning"] = reasoning
        if levels:
            caps["efforts"] = list(levels)
    if default is not None:
        route["effort"] = default
    defaults, options = effort_options(route)
    entry = {
        "model_name": alias,
        "litellm_params": {"model": model, "api_base": "http://127.0.0.1:1/v1", **defaults},
        "model_info": {"id": ident or ("dep-" + alias)},
    }
    stamp_effort_decision(entry, route, defaults, options)
    return entry


def callback_kwargs(ident="dep-primary", *, session="ses_effortfixture", task=TASK_A,
                    body=None, evidence=None, headers=None):
    request_headers = {"x-local-session": session}
    if task is not None:
        request_headers["x-local-task"] = task
    if headers:
        request_headers.update(headers)
    metadata = {"headers": request_headers, "user_api_key_hash": "fixture-owner"}
    if evidence is not None:
        metadata["effort_evidence"] = evidence
    data = {"model_info": {"id": ident}, "metadata": metadata, "litellm_call_id": "call-fixture"}
    if body is not None:
        data["proxy_server_request"] = {"body": body, "headers": dict(request_headers)}
    return data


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

    def test_explicit_override_survives_handoff_retry_new_turn_and_fallback(self):
        primary = Deployment.from_route(route("primary", ("low", "medium", "high")))
        backup = Deployment.from_route(route("backup", ("low", "high")))
        unknown = Deployment("unknown", "unknown")
        explicit = decide(ROUTINE, primary, override="high")
        self.assertEqual((explicit.requested, explicit.confirmed), ("high", "high"))

        handoff = decide(ROUTINE, primary, previous=explicit, event=Event.HANDOFF)
        self.assertEqual(
            (handoff.requested, handoff.confirmed, handoff.reason, handoff.explicit),
            ("high", "high", "explicit_override", True),
        )
        self.assertEqual(handoff.previous, "high")

        retry = decide(FAILED_TWICE, primary, previous=handoff, event=Event.RETRY)
        self.assertEqual((retry.confirmed, retry.reason), ("high", "explicit_override"))

        fresh = decide(ARCHITECTURE, primary, previous=retry, event=Event.NEW_TURN)
        self.assertEqual((fresh.confirmed, fresh.reason), ("high", "explicit_override"))

        fallback = decide(MID, backup, previous=fresh, event=Event.FALLBACK)
        self.assertEqual(
            (fallback.requested, fallback.confirmed, fallback.reason),
            ("high", "high", "explicit_override"),
        )
        self.assertTrue(fallback.fallback)

        degraded = decide(MID, unknown, previous=fallback, event=Event.FALLBACK)
        self.assertEqual(
            (degraded.requested, degraded.confirmed, degraded.reason),
            ("high", None, "capabilities_unknown"),
        )
        self.assertTrue(degraded.explicit)
        self.assertTrue(degraded.fallback)

    def test_carried_override_reports_unsupported_request_and_route_default_does_not_leak(self):
        primary = Deployment.from_route(route("primary", ("low", "medium", "high")))
        backup = Deployment.from_route(route("backup", ("low", "high")))
        unsupported = decide(ROUTINE, primary, override="max")
        self.assertEqual((unsupported.requested, unsupported.confirmed), ("max", "high"))
        adjusted = decide(ROUTINE, backup, previous=unsupported, event=Event.HANDOFF)
        self.assertEqual(
            (adjusted.requested, adjusted.confirmed, adjusted.reason),
            ("max", "high", "explicit_unsupported"),
        )
        self.assertTrue(adjusted.explicit)

        configured = decide(ROUTINE, Deployment.from_route(
            route("primary", ("low", "medium", "high"), default="high")))
        self.assertTrue(configured.explicit)
        backup_default = Deployment.from_route(
            route("backup", ("low", "medium", "high"), default="low"))
        fallback = decide(
            ARCHITECTURE, backup_default, previous=configured, event=Event.FALLBACK)
        self.assertEqual(
            (fallback.requested, fallback.confirmed, fallback.reason),
            ("low", "low", "explicit_override"),
        )
        self.assertTrue(fallback.fallback)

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

    def test_litellm_config_loader_loads_selector_without_preloaded_module(self):
        from litellm.proxy.types_utils.utils import get_instance_fn

        config_path = str(Path(__file__).with_name("config.yaml"))
        original = sys.modules.pop("effort_decision", None)
        try:
            loaded = get_instance_fn(
                "effort_decision.selector", config_file_path=config_path)
        finally:
            if original is not None:
                sys.modules["effort_decision"] = original
        self.assertEqual(type(loaded).__name__, "EffortSelector")
        self.assertTrue(callable(loaded.async_pre_call_deployment_hook))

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
        bad_previous = Decision(
            assignment="a1", deployment="primary", requested="high", confirmed="high",
            supported=("high",), reason="explicit_override", override=" ",
        )
        with self.assertRaises(ValueError):
            decide(ROUTINE, deployment, previous=bad_previous)
        with self.assertRaises(ValueError):
            Deployment("bad", "effort", ("low",), default="high")
        with self.assertRaises(ValueError):
            Deployment("bad", "toggle", controls=("off", "on"), default="on")
        with self.assertRaises(TypeError):
            record({})
        with self.assertRaises(TypeError):
            record(decide(ROUTINE, deployment), usage=[])


class EffortSelectorTests(unittest.IsolatedAsyncioTestCase):
    async def hook(self, selector, kwargs, call_type="acompletion"):
        return await selector.async_pre_call_deployment_hook(kwargs, call_type)

    async def test_callback_uses_resolved_deployment_and_skips_other_calls(self):
        primary = deployment_row("primary", ("low", "medium", "high"), ident="dep-primary")
        backup = deployment_row("backup", ("low", "high"), ident="dep-backup")
        rows = {"dep-primary": primary, "dep-backup": backup}
        seen = []

        def lookup(ident):
            seen.append(ident)
            return rows.get(ident)

        selector = EffortSelector(lookup)
        mid = {"uncertainty": 0.7, "risk": 0.7, "constraints": 0.7}
        backup_kwargs = callback_kwargs("dep-backup", session="ses_backup", evidence=mid)
        result = await self.hook(selector, backup_kwargs)
        self.assertIs(result, backup_kwargs)
        self.assertEqual(backup_kwargs["reasoning_effort"], "high")

        primary_kwargs = callback_kwargs("dep-primary", session="ses_primary", evidence=mid)
        await self.hook(selector, primary_kwargs)
        self.assertEqual(primary_kwargs["reasoning_effort"], "medium")
        self.assertEqual(seen, ["dep-backup", "dep-primary"])

        untouched = callback_kwargs("dep-primary", session="ses_ignored")
        snapshot = copy.deepcopy(untouched)
        self.assertIsNone(await self.hook(selector, untouched, "text_completion"))
        self.assertEqual(untouched, snapshot)
        self.assertEqual(seen, ["dep-backup", "dep-primary"])

        missing = {"metadata": {}, "model_info": {}}
        self.assertIsNone(await self.hook(selector, missing))
        self.assertEqual(missing, {"metadata": {}, "model_info": {}})
        self.assertEqual(seen, ["dep-backup", "dep-primary"])

    async def test_callback_malformed_lookup_or_metadata_leaves_request_untouched(self):
        def raising(_ident):
            raise RuntimeError("registry unavailable")

        def rows(*mutators):
            row = deployment_row("primary", ("low",), ident="dep-bad")

            def metadata():
                return row["model_info"]["effort_decision"]

            for mutate in mutators:
                mutate(row, metadata())
            return lambda _ident: row

        def set_metadata(value):
            def mutate(_row, metadata):
                value(metadata)
                return metadata
            return mutate

        cases = [
            raising,
            lambda _ident: None,
            lambda _ident: [],
            rows(lambda row, _metadata: row["model_info"].update(effort_decision="broken")),
            rows(lambda row, _metadata: row.update(model_info="broken")),
            rows(set_metadata(lambda metadata: metadata.update(mode="adaptive"))),
            rows(set_metadata(lambda metadata: metadata.update(levels="low"))),
            rows(set_metadata(lambda metadata: metadata.update(levels=["turbo"]))),
            rows(set_metadata(lambda metadata: metadata.update(default="max"))),
            rows(set_metadata(lambda metadata: metadata.update(default_body={
                "reasoning_effort": "low", "messages": []}))),
            rows(set_metadata(lambda metadata: metadata.update(bodies="bad"))),
            rows(set_metadata(lambda metadata: metadata.update(bodies={
                "low": {"reasoning_effort": "low", "prompt": "private"}}))),
            rows(set_metadata(lambda metadata: metadata.update(bodies={
                "low": {"thinking": {"type": "maybe"}}}))),
        ]
        toggle = deployment_row("deepseek", (), reasoning="toggle", ident="dep-bad")
        toggle["model_info"]["effort_decision"]["controls"] = ["off", "standby"]
        cases.append(lambda _ident, row=toggle: row)
        fixed = deployment_row("fixed", (), reasoning="fixed", ident="dep-bad")
        fixed["model_info"]["effort_decision"]["levels"] = ["low"]
        cases.append(lambda _ident, row=fixed: row)

        for index, lookup in enumerate(cases):
            with self.subTest(case=index):
                selector = EffortSelector(lookup)
                kwargs = callback_kwargs("dep-bad", session=f"ses_bad{index}")
                kwargs["messages"] = [{"role": "user", "content": "fixture"}]
                kwargs["temperature"] = 0.2
                snapshot = copy.deepcopy(kwargs)
                self.assertIsNone(await self.hook(selector, kwargs))
                self.assertEqual(kwargs, snapshot)

    async def test_callback_explicit_override_carries_across_retry_handoff_new_turn_and_fallback(self):
        primary = deployment_row("primary", ("low", "medium", "high", "max"), ident="dep-primary")
        backup = deployment_row("backup", ("low", "high"), ident="dep-backup")
        rows = {"dep-primary": primary, "dep-backup": backup}
        selector = EffortSelector(rows.get)
        routine = {"uncertainty": 0.1, "risk": 0.1}

        kwargs = callback_kwargs(
            "dep-primary", session="ses_override", task=TASK_A,
            body={"reasoning_effort": "high"}, evidence=routine)
        await self.hook(selector, kwargs)
        self.assertEqual(kwargs["reasoning_effort"], "high")

        retry = copy.deepcopy(kwargs)
        retry.pop("proxy_server_request")
        retry["metadata"]["effort_evidence"] = {**routine, "failures": 2}
        await self.hook(selector, retry)
        self.assertEqual(retry["reasoning_effort"], "high")

        handoff = callback_kwargs(
            "dep-primary", session="ses_override", task=TASK_B, evidence=routine)
        await self.hook(selector, handoff)
        self.assertEqual(handoff["reasoning_effort"], "high")

        new_turn = callback_kwargs(
            "dep-primary", session="ses_override", task=None, evidence=routine)
        await self.hook(selector, new_turn)
        self.assertEqual(new_turn["reasoning_effort"], "high")

        fallback = callback_kwargs(
            "dep-backup", session="ses_override", task=None, evidence=routine)
        await self.hook(selector, fallback)
        self.assertEqual(fallback["reasoning_effort"], "high")

    async def test_callback_route_default_switches_on_fallback_and_cleans_unknown(self):
        primary = deployment_row(
            "primary", ("low", "medium", "high"), default="high", ident="dep-primary")
        backup = deployment_row(
            "backup", ("low", "medium", "high"), default="low", ident="dep-backup")
        unknown = deployment_row("mystery", (), reasoning="unknown", ident="dep-unknown")
        rows = {"dep-primary": primary, "dep-backup": backup, "dep-unknown": unknown}
        selector = EffortSelector(rows.get)
        kwargs = callback_kwargs(
            "dep-primary", session="ses_default", evidence={"uncertainty": 0.1})
        await self.hook(selector, kwargs)
        self.assertEqual(kwargs["reasoning_effort"], "high")

        # The hook-injected route default is not a developer override on fallback.
        kwargs["model_info"]["id"] = "dep-backup"
        await self.hook(selector, kwargs)
        self.assertEqual(kwargs["reasoning_effort"], "low")

        # A deployment with unknown capabilities no longer injects the old field.
        kwargs["model_info"]["id"] = "dep-unknown"
        result = await self.hook(selector, kwargs)
        self.assertIs(result, kwargs)
        self.assertNotIn("reasoning_effort", kwargs)

    async def test_callback_reassesses_retry_handoff_fallback_and_holds_continuation(self):
        primary = deployment_row("primary", ("low", "medium", "high"), ident="dep-primary")
        backup = deployment_row("backup", ("low", "high"), ident="dep-backup")
        rows = {"dep-primary": primary, "dep-backup": backup}
        selector = EffortSelector(rows.get)
        routine = {"uncertainty": 0.1}
        mid = {"uncertainty": 0.7, "risk": 0.7, "constraints": 0.7}

        kwargs = callback_kwargs(
            "dep-primary", session="ses_reassess", task=TASK_A, evidence=routine)
        await self.hook(selector, kwargs)
        self.assertEqual(kwargs["reasoning_effort"], "low")

        retry = callback_kwargs(
            "dep-primary", session="ses_reassess", task=TASK_A,
            evidence={**routine, "failures": 1})
        await self.hook(selector, retry)
        self.assertEqual(retry["reasoning_effort"], "medium")

        continuation = callback_kwargs(
            "dep-primary", session="ses_reassess", task=TASK_A, evidence=routine)
        await self.hook(selector, continuation)
        self.assertEqual(continuation["reasoning_effort"], "medium")

        handoff = callback_kwargs(
            "dep-primary", session="ses_reassess", task=TASK_B, evidence=routine)
        await self.hook(selector, handoff)
        self.assertEqual(handoff["reasoning_effort"], "low")

        fallback = callback_kwargs(
            "dep-backup", session="ses_reassess", task=TASK_B, evidence=mid)
        await self.hook(selector, fallback)
        self.assertEqual(fallback["reasoning_effort"], "high")

        recovered = callback_kwargs(
            "dep-primary", session="ses_reassess", task=TASK_B, evidence=mid)
        await self.hook(selector, recovered)
        self.assertEqual(recovered["reasoning_effort"], "medium")

    async def test_callback_never_auto_disables_thinking_and_handles_capability_modes(self):
        rows = {
            row["model_info"]["id"]: row
            for row in (
                deployment_row("mixed", ("none", "low", "high"), ident="dep-mixed"),
                deployment_row("only-none", ("none",), ident="dep-none"),
                deployment_row("off-high", ("none", "high"), ident="dep-none-high"),
                deployment_row("unknown", (), reasoning="unknown", ident="dep-unknown"),
                deployment_row("fixed", (), reasoning="fixed", ident="dep-fixed"),
                deployment_row("deepseek", (), reasoning="toggle", ident="dep-toggle"),
            )
        }
        selector = EffortSelector(rows.get)
        routine = {"uncertainty": 0.1}

        mixed = callback_kwargs(
            "dep-mixed", session="ses_mixed", evidence=routine)
        await self.hook(selector, mixed)
        self.assertEqual(mixed["reasoning_effort"], "low")
        self.assertNotIn(mixed["reasoning_effort"], ("none", "off"))
        self.assertNotIn("thinking", mixed)

        only_none = callback_kwargs(
            "dep-none", session="ses_none", evidence=routine)
        snapshot = copy.deepcopy(only_none)
        self.assertIsNone(await self.hook(selector, only_none))
        self.assertEqual(only_none, snapshot)
        self.assertNotIn("reasoning_effort", only_none)

        off_or_high = callback_kwargs(
            "dep-none-high", session="ses_high", evidence=routine)
        await self.hook(selector, off_or_high)
        self.assertEqual(off_or_high["reasoning_effort"], "high")

        for ident, session in (("dep-unknown", "ses_unknown"), ("dep-fixed", "ses_fixed")):
            automatic = callback_kwargs(ident, session=session, evidence=routine)
            snapshot = copy.deepcopy(automatic)
            self.assertIsNone(await self.hook(selector, automatic))
            self.assertEqual(automatic, snapshot)
            explicit = callback_kwargs(
                ident, session=session + "x", body={"reasoning_effort": "high"})
            snapshot = copy.deepcopy(explicit)
            self.assertIsNone(await self.hook(selector, explicit))
            self.assertEqual(explicit, snapshot)
            self.assertNotIn("reasoning_effort", explicit)

        toggle_auto = callback_kwargs(
            "dep-toggle", session="ses_toggleauto", evidence=routine)
        snapshot = copy.deepcopy(toggle_auto)
        self.assertIsNone(await self.hook(selector, toggle_auto))
        self.assertEqual(toggle_auto, snapshot)
        self.assertNotIn("thinking", toggle_auto)

        toggle_on = callback_kwargs(
            "dep-toggle", session="ses_toggleon", body={"thinking": {"type": "enabled"}})
        await self.hook(selector, toggle_on)
        self.assertEqual(toggle_on["thinking"], {"type": "enabled"})
        self.assertEqual(toggle_on["allowed_openai_params"], ["thinking"])
        self.assertNotIn("reasoning_effort", toggle_on)

        toggle_off = callback_kwargs(
            "dep-toggle", session="ses_toggleoff", body={"thinking": {"type": "disabled"}})
        await self.hook(selector, toggle_off)
        self.assertEqual(toggle_off["thinking"], {"type": "disabled"})
        self.assertEqual(toggle_off["allowed_openai_params"], ["thinking"])

    async def test_callback_explicit_override_replaces_and_cleans_applied_fields(self):
        primary = deployment_row("primary", ("low", "high"), ident="dep-primary")
        toggle = deployment_row("deepseek", (), reasoning="toggle", ident="dep-toggle")
        rows = {"dep-primary": primary, "dep-toggle": toggle}
        selector = EffortSelector(rows.get)
        kwargs = callback_kwargs(
            "dep-primary", session="ses_cleanup", evidence={"uncertainty": 0.1})
        await self.hook(selector, kwargs)
        self.assertEqual(kwargs["reasoning_effort"], "low")

        kwargs["model_info"]["id"] = "dep-toggle"
        kwargs["proxy_server_request"] = {"body": {"thinking": {"type": "enabled"}}}
        await self.hook(selector, kwargs)
        self.assertNotIn("reasoning_effort", kwargs)
        self.assertEqual(kwargs["thinking"], {"type": "enabled"})
        self.assertEqual(kwargs["allowed_openai_params"], ["thinking"])

        kwargs["model_info"]["id"] = "dep-primary"
        kwargs["proxy_server_request"] = {"body": {"reasoning_effort": "high"}}
        await self.hook(selector, kwargs)
        self.assertEqual(kwargs["reasoning_effort"], "high")
        self.assertNotIn("thinking", kwargs)
        self.assertNotIn("allowed_openai_params", kwargs)

    async def test_callback_exposes_latest_redacted_decision_for_metering(self):
        primary = deployment_row("primary", ("low", "medium", "high"),
                                 ident="dep-primary")
        fixed = deployment_row("fixed", (), reasoning="fixed", ident="dep-fixed")
        broken = deployment_row("broken", ("low", "high"), ident="dep-broken")
        broken["model_info"]["effort_decision"] = "invalid"
        selector = EffortSelector({"dep-primary": primary, "dep-fixed": fixed,
                                   "dep-broken": broken}.get)
        kwargs = callback_kwargs(
            "dep-primary", session="ses_selection", task=TASK_A,
            evidence={"uncertainty": 0.7, "risk": 0.7, "constraints": 0.7},
            headers={"x-local-assignment": TASK_A})
        await self.hook(selector, kwargs)
        decision = selector.selection(kwargs)
        self.assertIsNotNone(decision)
        self.assertEqual((decision.confirmed, decision.reason), ("medium", "evidence_selection"))
        report = record(decision)
        self.assertEqual(report["confirmed_effort"], "medium")
        self.assertNotIn(TASK_A, json.dumps(report))
        per_call = copy.deepcopy(kwargs)
        per_call["litellm_call_id"] = "call-another"
        self.assertIsNone(selector.selection(per_call))
        self.assertIs(selector.selection(kwargs), decision)

        fixed_kwargs = callback_kwargs(
            "dep-fixed", session="ses_fixed_selection",
            evidence={"uncertainty": 0.1})
        snapshot = copy.deepcopy(fixed_kwargs)
        self.assertIsNone(await self.hook(selector, fixed_kwargs))
        self.assertEqual(fixed_kwargs, snapshot)
        fixed_decision = selector.selection(fixed_kwargs)
        self.assertIsNotNone(fixed_decision)
        self.assertEqual((fixed_decision.confirmed, fixed_decision.reason),
                         (None, "fixed_capability"))
        self.assertNotIn(TASK_A, json.dumps(record(fixed_decision)))

        kwargs["model_info"]["id"] = "dep-broken"
        self.assertIsNone(await self.hook(selector, kwargs))
        self.assertIsNone(selector.selection(kwargs))

    async def test_callback_telemetry_correlates_interleaved_same_session_calls(self):
        primary = deployment_row("primary", ("low", "medium", "high"),
                                 ident="dep-primary")
        selector = EffortSelector({"dep-primary": primary}.get)
        high = {"uncertainty": 0.9, "risk": 0.9, "constraints": 0.9}
        routine = {"uncertainty": 0.1}
        first = callback_kwargs(
            "dep-primary", session="ses_interleaved", task=TASK_A, evidence=high)
        first.pop("litellm_call_id")
        first["litellm_params"] = {
            "litellm_call_id": "call-one",
            "metadata": first.pop("metadata"),
            "model_info": first.pop("model_info"),
        }
        second = callback_kwargs(
            "dep-primary", session="ses_interleaved", task=TASK_B, evidence=routine)
        second.pop("litellm_call_id")
        second["litellm_params"] = {"litellm_call_id": "call-two"}

        await self.hook(selector, first)
        await self.hook(selector, second)
        self.assertEqual(first["reasoning_effort"], "high")
        self.assertEqual(second["reasoning_effort"], "low")

        def post(kwargs, call_id):
            return {
                "litellm_params": {
                    "litellm_call_id": call_id,
                    "metadata": copy.deepcopy(kwargs["metadata"])
                    if "metadata" in kwargs else copy.deepcopy(
                        kwargs["litellm_params"]["metadata"]),
                },
                "standard_logging_object": {
                    "id": "response-" + call_id,
                    "litellm_call_id": call_id,
                    "model_id": "dep-primary",
                },
            }

        first_decision = selector.selection(post(first, "call-one"))
        second_decision = selector.selection(post(second, "call-two"))
        self.assertIsNotNone(first_decision)
        self.assertIsNotNone(second_decision)
        self.assertEqual(first_decision.confirmed, "high")
        self.assertEqual(second_decision.confirmed, "low")

    async def test_callback_telemetry_rejects_unrelated_owner_and_missing_ids(self):
        primary = deployment_row("primary", ("low", "medium", "high"),
                                 ident="dep-primary")
        selector = EffortSelector({"dep-primary": primary}.get)
        pre = callback_kwargs(
            "dep-primary", session="ses_identity",
            evidence={"uncertainty": 0.7, "risk": 0.7, "constraints": 0.7})
        pre["litellm_call_id"] = "call-shared"
        await self.hook(selector, pre)
        self.assertIsNotNone(selector.selection(pre))

        unrelated = copy.deepcopy(pre)
        unrelated["metadata"] = dict(
            unrelated["metadata"], user_api_key_hash="other-owner")
        self.assertIsNone(selector.selection(unrelated))

        missing_call = copy.deepcopy(pre)
        missing_call.pop("litellm_call_id")
        self.assertIsNone(selector.selection(missing_call))

        missing_owner = copy.deepcopy(pre)
        missing_owner["metadata"] = {
            key: value for key, value in missing_owner["metadata"].items()
            if key != "user_api_key_hash"
        }
        self.assertIsNone(selector.selection(missing_owner))

        response_id = copy.deepcopy(pre)
        response_id["standard_logging_object"] = {
            "id": "response-other", "litellm_call_id": "call-shared",
            "model_id": "dep-primary"}
        self.assertIsNotNone(selector.selection(response_id))

        ambiguous_call = copy.deepcopy(pre)
        ambiguous_call["standard_logging_object"] = {
            "id": "response-other", "litellm_call_id": "call-other",
            "model_id": "dep-primary"}
        self.assertIsNone(selector.selection(ambiguous_call))

        ambiguous_deployment = copy.deepcopy(pre)
        ambiguous_deployment["metadata"] = dict(
            ambiguous_deployment["metadata"], model_info={"id": "dep-other"})
        self.assertIsNone(selector.selection(ambiguous_deployment))

    async def test_callback_telemetry_tracks_fallback_attempts_and_ttl(self):
        primary = deployment_row("primary", ("low", "medium", "high"),
                                 ident="dep-primary")
        backup = deployment_row("backup", ("low", "medium", "high"),
                                ident="dep-backup")
        now = [0.0]
        selector = EffortSelector(
            {"dep-primary": primary, "dep-backup": backup}.get,
            clock=lambda: now[0], ttl=10)
        high = {"uncertainty": 0.9, "risk": 0.9, "constraints": 0.9}
        routine = {"uncertainty": 0.1}
        first = callback_kwargs(
            "dep-primary", session="ses_fallback", task=TASK_A, evidence=high)
        fallback = callback_kwargs(
            "dep-backup", session="ses_fallback", task=TASK_B, evidence=routine)
        first["litellm_call_id"] = "call-retry"
        fallback["litellm_call_id"] = "call-retry"
        await self.hook(selector, first)
        await self.hook(selector, fallback)
        self.assertEqual(first["reasoning_effort"], "high")
        self.assertEqual(fallback["reasoning_effort"], "low")

        primary_post = copy.deepcopy(first)
        backup_post = copy.deepcopy(fallback)
        self.assertEqual(selector.selection(primary_post).confirmed, "high")
        self.assertEqual(selector.selection(backup_post).confirmed, "low")

        without_deployment = {
            "metadata": copy.deepcopy(first["metadata"]),
            "litellm_call_id": "call-retry",
        }
        self.assertIsNone(selector.selection(without_deployment))

        single = callback_kwargs(
            "dep-primary", session="ses_single", evidence=high)
        single["litellm_call_id"] = "call-single"
        await self.hook(selector, single)
        single_post = {
            "metadata": copy.deepcopy(single["metadata"]),
            "litellm_call_id": "call-single",
        }
        self.assertIsNotNone(selector.selection(single_post))

        now[0] = 11.0
        self.assertIsNone(selector.selection(primary_post))
        self.assertIsNone(selector.selection(backup_post))
        self.assertIsNone(selector.selection(single_post))

    async def test_callback_applies_opencode_go_allowlist_from_generated_body_only(self):
        go = deployment_row("go", ("low", "medium", "high"),
                            model="opencode_go/minimax-m4", ident="dep-go")
        plain = deployment_row("plain", ("low", "medium", "high"), ident="dep-plain")
        selector = EffortSelector({"dep-go": go, "dep-plain": plain}.get)
        routine = {"uncertainty": 0.1}

        go_kwargs = callback_kwargs("dep-go", session="ses_go", evidence=routine)
        await self.hook(selector, go_kwargs)
        self.assertEqual(go_kwargs["reasoning_effort"], "low")
        self.assertEqual(go_kwargs["allowed_openai_params"], ["reasoning_effort"])

        plain_kwargs = callback_kwargs("dep-plain", session="ses_plain", evidence=routine)
        await self.hook(selector, plain_kwargs)
        self.assertEqual(plain_kwargs["reasoning_effort"], "low")
        self.assertNotIn("allowed_openai_params", plain_kwargs)

        # A fallback from a Go route removes the previous route's allowlist.
        go_kwargs["model_info"]["id"] = "dep-plain"
        go_kwargs["metadata"]["headers"] = {"x-local-session": "ses_go"}
        await self.hook(selector, go_kwargs)
        self.assertEqual(go_kwargs["reasoning_effort"], "low")
        self.assertNotIn("allowed_openai_params", go_kwargs)

    async def test_config_loader_selector_and_task_meter_share_decision_and_record(self):
        from litellm.proxy.types_utils.utils import get_instance_fn

        config_path = str(Path(__file__).with_name("config.yaml"))
        row = deployment_row("fixture-model", ("low", "medium", "high"), ident="dep-effort")
        kwargs = callback_kwargs(
            "dep-effort", session="ses_effortloader", task=TASK_A,
            evidence={"uncertainty": 0.7, "risk": 0.7, "constraints": 0.7})
        kwargs["metadata"].update({
            "endpoint": "http://127.0.0.1:4412/v1/chat/completions",
            "user_api_key_alias": "opencode-native-auto",
        })
        kwargs["metadata"]["headers"]["x-local-kind"] = "primary"
        kwargs["standard_logging_object"] = {
            "model_group": "auto", "model_id": "dep-effort",
            "model": "openai/fixture-model",
            "model_parameters": {"reasoning_effort": "medium"},
        }
        response = {"reasoning_effort": "medium", "usage": {
            "prompt_tokens": 100, "completion_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": 7}}}
        original = sys.modules.pop("effort_decision", None)
        try:
            loaded = get_instance_fn(
                "effort_decision.selector", config_file_path=config_path)
            loaded_meter = get_instance_fn(
                "work_routing.task_meter", config_file_path=config_path)
            original_lookup = loaded.deployment_lookup
            loaded.deployment_lookup = lambda ident: row if ident == "dep-effort" else None
            try:
                result = await loaded.async_pre_call_deployment_hook(kwargs, "acompletion")
            finally:
                loaded.deployment_lookup = original_lookup
            self.assertIs(result, kwargs)
            self.assertEqual(kwargs["reasoning_effort"], "medium")
            decision = loaded.selection(kwargs)
            self.assertIsNotNone(decision)
            self.assertEqual((decision.confirmed, decision.reason),
                             ("medium", "evidence_selection"))
            self.assertIs(loaded_meter.selection_lookup(kwargs), decision)
            with TemporaryDirectory() as directory:
                meter = copy.copy(loaded_meter)
                meter.path = Path(directory) / "effort-usage.jsonl"
                meter.capture_dir = None
                meter.deployment_lookup = lambda ident: row if ident == "dep-effort" else None
                await meter.async_log_success_event(kwargs, response, None, None)
                recorded = json.loads(meter.path.read_text())
            self.assertEqual(recorded["effort_selection"], {
                "deployment": "fixture-model", "requested_effort": "medium",
                "confirmed_effort": "medium", "observed_effort": "medium",
                "reason": "evidence_selection", "explicit": False,
                "fallback": False, "previous_effort": None,
                "usage": {"prompt_tokens": 100, "output_tokens": 20,
                          "reasoning_tokens": 7},
            })
        finally:
            if original is not None:
                sys.modules["effort_decision"] = original
            else:
                sys.modules.pop("effort_decision", None)


if __name__ == "__main__":
    unittest.main()
