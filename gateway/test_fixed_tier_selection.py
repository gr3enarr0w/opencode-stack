"""Deterministic unit regressions for inactive fixed-tier eligibility selection."""

from collections import Counter
import math
import random
import unittest

from fixed_tier_selection import (
    REASONS, TIERS, Candidate, Selection, Trace, select, trace,
)

UNSAFE_ALIASES = (
    "private payload",
    "user note with spaces",
    "/Users/alice/private.txt",
    "C:/Users/alice/private.txt",
    "C:\\Users\\alice\\private.txt",
    "../private/token",
    "routes/../private",
    "~/private",
    "route\nleaked-line",
    "route\x00leaked",
    "sk-proj-1234567890abcdef",
    "bearer-abcdef123456",
    "ghp_1234567890abcdef",
    "AKIA1234567890ABCDEF",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl",
    "route" * 40,
)


class NeverCalled:
    def random(self):
        raise AssertionError("singleton or policy fallback must not sample")


def draw_counts(tier, candidates, state, *, seed, draws=2000):
    rng = random.Random(seed)
    counts = Counter()
    for _ in range(draws):
        result = select(tier, candidates, state=state, rng=rng)
        counts[result.model] += 1
    return counts


class FixedTierSelectionTests(unittest.TestCase):
    def test_out_of_tier_favorite_never_wins_for_each_tier(self):
        for tier in TIERS:
            other = "COMPLEX" if tier != "COMPLEX" else "SIMPLE"
            peers = [
                Candidate("peer-a", tier),
                Candidate("peer-b", tier),
                Candidate("favorite", other),
            ]
            state = {"favorite": 1_000_000.0, "peer-a": 0.2, "peer-b": 0.8}
            rng = random.Random(17)
            for _ in range(500):
                result = select(tier, peers, state=state, rng=rng)
                self.assertEqual(result.outcome, "selected")
                self.assertIn(result.model, {"peer-a", "peer-b"})
                self.assertEqual(result.eligible, ("peer-a", "peer-b"))
                self.assertNotIn("favorite", result.eligible)

    def test_singleton_wins_without_sampling_even_with_weighted_favorite(self):
        for tier in TIERS:
            other = "REASONING" if tier != "REASONING" else "SIMPLE"
            candidates = [
                Candidate("only", tier),
                Candidate("fallback-only", tier, primary=False),
                Candidate("out-of-tier", other),
            ]
            for state in (None, {}, {"only": 0.0, "out-of-tier": 99.0}):
                with self.subTest(tier=tier, state=state):
                    result = select(tier, candidates, state=state, rng=NeverCalled())
                    self.assertEqual(result.outcome, "selected")
                    self.assertEqual(result.model, "only")
                    self.assertEqual(result.reason, "singleton")
                    self.assertEqual(result.eligible, ("only",))

    def test_seeded_feedback_changes_peer_selection_probabilities(self):
        tier = "MEDIUM"
        candidates = [Candidate("peer-a", tier), Candidate("peer-b", tier)]
        cold = draw_counts(tier, candidates, {}, seed=2026)
        warm = draw_counts(tier, candidates, {"peer-a": 1.0, "peer-b": 3.0}, seed=2026)
        uniform = draw_counts(tier, candidates, {"peer-a": 1.0, "peer-b": 1.0}, seed=2026)

        self.assertEqual(sum(cold.values()), 2000)
        self.assertEqual(set(cold), {"peer-a", "peer-b"})
        self.assertEqual(cold, uniform)
        self.assertGreater(cold["peer-a"], cold["peer-b"] * 0.8)
        self.assertLess(cold["peer-a"], cold["peer-b"] * 1.25)
        self.assertLess(warm["peer-a"], warm["peer-b"] * 0.45)
        self.assertGreater(warm["peer-b"], warm["peer-a"] * 2.2)

    def test_cold_and_warm_reasons_are_traceable(self):
        candidates = [Candidate("peer-a", "MEDIUM"), Candidate("peer-b", "MEDIUM")]
        cold = select("MEDIUM", candidates, state={}, rng=random.Random(3))
        warm = select("MEDIUM", candidates, state={"peer-a": 5, "peer-b": 1},
                      rng=random.Random(3))
        self.assertEqual(cold.reason, "adaptive_cold_uniform")
        self.assertEqual(warm.reason, "adaptive_weighted")

    def test_trace_separates_verdict_correction_selection_and_dispatch(self):
        selection = select("MEDIUM", [Candidate("peer-a", "MEDIUM")],
                           state={}, rng=NeverCalled())
        record = trace(selection, classifier_verdict="SIMPLE",
                       effective_tier="MEDIUM", dispatched_model="provider-fallback")
        self.assertEqual(record, Trace(
            classifier_verdict="SIMPLE", effective_tier="MEDIUM",
            outcome="selected", selection_reason="singleton",
            selected_model="peer-a", dispatched_model="provider-fallback"))
        self.assertEqual(set(Trace.__dataclass_fields__), {
            "classifier_verdict", "effective_tier", "outcome",
            "selection_reason", "selected_model", "dispatched_model",
        })
        with self.assertRaises(TypeError):
            trace(selection, classifier_verdict="SIMPLE", effective_tier="MEDIUM",
                  prompt="sensitive prompt content")
        with self.assertRaises(TypeError):
            trace(selection, classifier_verdict="SIMPLE", effective_tier="MEDIUM",
                  messages=[{"role": "user", "content": "sensitive prompt content"}])

    def test_trace_records_policy_fallback_and_missing_verdict(self):
        selection = select("COMPLEX", [
            Candidate("cooled", "COMPLEX", eligible=False),
            Candidate("fallback-only", "COMPLEX", primary=False),
        ], state={}, rng=NeverCalled())
        record = trace(selection, classifier_verdict=None, effective_tier="COMPLEX",
                       dispatched_model="fallback-route")
        self.assertEqual(record.outcome, "fallback")
        self.assertIsNone(record.selected_model)
        self.assertEqual(record.dispatched_model, "fallback-route")
        self.assertEqual(record.selection_reason, "no_eligible_primary")
        self.assertIsNone(record.classifier_verdict)

    def test_trace_rejects_dispatch_after_routing_failure(self):
        selection = select("REASONING", [
            Candidate("ungranted", "REASONING", authorized=False),
        ], state={}, rng=NeverCalled())
        self.assertEqual(selection.outcome, "routing_failure")
        record = trace(selection, classifier_verdict="REASONING",
                       effective_tier="REASONING")
        self.assertIsNone(record.dispatched_model)
        with self.assertRaises(ValueError):
            trace(selection, classifier_verdict="REASONING",
                  effective_tier="REASONING", dispatched_model="ungranted")

    def test_trace_rejects_invalid_inputs(self):
        selection = select("SIMPLE", [Candidate("route", "SIMPLE")], rng=NeverCalled())
        with self.assertRaises(TypeError):
            trace({"outcome": "selected"}, classifier_verdict="SIMPLE",
                  effective_tier="SIMPLE")
        with self.assertRaises(ValueError):
            trace(selection, classifier_verdict="SIMPLE", effective_tier="UNKNOWN")
        with self.assertRaises(ValueError):
            trace(selection, classifier_verdict="UNKNOWN", effective_tier="SIMPLE")
        with self.assertRaises(ValueError):
            trace(selection, classifier_verdict="SIMPLE", effective_tier="SIMPLE",
                  dispatched_model="")
        with self.assertRaises(ValueError):
            trace(selection, classifier_verdict="SIMPLE", effective_tier="SIMPLE",
                  dispatched_model=7)

    def test_trace_rejects_free_form_selection_reason_without_reflecting_it(self):
        secret = "private payload from the user's prompt"
        selection = Selection("selected", "peer-a", secret, ("peer-a",))
        with self.assertRaises(ValueError) as raised:
            trace(selection, classifier_verdict="MEDIUM", effective_tier="MEDIUM")
        self.assertEqual(raised.exception.args, ("invalid selection reason",))
        self.assertNotIn(secret, str(raised.exception))

    def test_trace_limits_reasons_to_emitted_constants(self):
        selection = select("SIMPLE", [Candidate("route", "SIMPLE")], rng=NeverCalled())
        for reason in REASONS:
            with self.subTest(reason=reason):
                if reason in {
                    "singleton", "adaptive_state_unavailable",
                    "adaptive_weighted", "adaptive_cold_uniform",
                }:
                    result = Selection("selected", "route", reason, ("route",))
                elif reason == "no_eligible_primary":
                    result = Selection("fallback", None, reason, ())
                else:
                    result = Selection("routing_failure", None, reason, ())
                record = trace(result, classifier_verdict="SIMPLE",
                               effective_tier="SIMPLE")
                self.assertEqual(record.selection_reason, reason)
        with self.assertRaises(ValueError):
            trace(Selection("selected", "route", "no_eligible_primary", ("route",)),
                  classifier_verdict="SIMPLE", effective_tier="SIMPLE")
        with self.assertRaises(ValueError):
            trace(Selection("fallback", None, "singleton", ()),
                  classifier_verdict="SIMPLE", effective_tier="SIMPLE")
        self.assertEqual(selection.reason, "singleton")

    def test_trace_rejects_unsafe_dispatched_aliases_without_reflecting_them(self):
        selection = select("SIMPLE", [Candidate("route", "SIMPLE")], rng=NeverCalled())
        for value in UNSAFE_ALIASES:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as raised:
                    trace(selection, classifier_verdict="SIMPLE",
                          effective_tier="SIMPLE", dispatched_model=value)
                self.assertEqual(raised.exception.args, ("invalid dispatched model",))
                self.assertNotIn(value, str(raised.exception))

    def test_trace_rejects_unsafe_selected_aliases_without_reflecting_them(self):
        for value in UNSAFE_ALIASES:
            with self.subTest(value=value):
                selection = Selection("selected", value, "singleton", ())
                with self.assertRaises(ValueError) as raised:
                    trace(selection, classifier_verdict="SIMPLE",
                          effective_tier="SIMPLE")
                self.assertEqual(raised.exception.args, ("invalid selected model",))
                self.assertNotIn(value, str(raised.exception))

    def test_trace_accepts_model_alias_shapes_and_checks_outcome_consistency(self):
        for alias in (
            "peer-a", "work-simple-muse", "gpt-6.1-terra",
            "rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4",
        ):
            with self.subTest(alias=alias):
                result = select("SIMPLE", [Candidate(alias, "SIMPLE")],
                                rng=NeverCalled())
                record = trace(result, classifier_verdict="SIMPLE",
                               effective_tier="SIMPLE", dispatched_model=alias)
                self.assertEqual(record.selected_model, alias)
                self.assertEqual(record.dispatched_model, alias)
        with self.assertRaises(ValueError):
            trace(Selection("selected", None, "singleton", ()),
                  classifier_verdict="SIMPLE", effective_tier="SIMPLE")
        with self.assertRaises(ValueError):
            trace(Selection("fallback", "route", "no_eligible_primary", ()),
                  classifier_verdict="SIMPLE", effective_tier="SIMPLE")
        with self.assertRaises(ValueError):
            trace(Selection("selected", "route", "singleton", ()),
                  classifier_verdict="SIMPLE", effective_tier="SIMPLE",
                  dispatched_model="sk-proj-1234567890abcdef")

    def test_validation_errors_do_not_echo_private_inputs(self):
        secret = "private payload from the user's prompt"
        selection = select("SIMPLE", [Candidate("route", "SIMPLE")], rng=NeverCalled())
        calls = (
            lambda: trace(Selection(secret, "route", "singleton", ("route",)),
                          classifier_verdict="SIMPLE", effective_tier="SIMPLE"),
            lambda: trace(selection, classifier_verdict=secret,
                          effective_tier="SIMPLE"),
            lambda: trace(selection, classifier_verdict="SIMPLE",
                          effective_tier=secret),
            lambda: Trace(classifier_verdict="SIMPLE", effective_tier="SIMPLE",
                          outcome="selected", selection_reason=secret,
                          selected_model="route", dispatched_model=None),
            lambda: Trace(classifier_verdict="SIMPLE", effective_tier="SIMPLE",
                          outcome="selected", selection_reason="singleton",
                          selected_model="route", dispatched_model=secret),
            lambda: select(secret, [Candidate("route", "SIMPLE")]),
            lambda: select("SIMPLE", [Candidate(secret, "SIMPLE"),
                                      Candidate(secret, "SIMPLE")]),
            lambda: select("SIMPLE", [Candidate("route", secret)]),
        )
        for call in calls:
            with self.subTest(call=call):
                with self.assertRaises(ValueError) as raised:
                    call()
                self.assertNotIn(secret, str(raised.exception))

    def test_fallback_only_route_is_never_sampled(self):
        candidates = [
            Candidate("primary-a", "SIMPLE"),
            Candidate("primary-b", "SIMPLE"),
            Candidate("fallback-only", "SIMPLE", primary=False),
        ]
        counts = draw_counts("SIMPLE", candidates, {"fallback-only": 1e9},
                             seed=9, draws=1000)
        self.assertEqual(set(counts), {"primary-a", "primary-b"})
        self.assertEqual(counts["fallback-only"], 0)

    def test_withdrawn_grant_returns_routing_failure_before_dispatch(self):
        candidates = [
            Candidate("primary-a", "REASONING", authorized=False),
            Candidate("primary-b", "REASONING", authorized=False, eligible=False),
            Candidate("fallback-only", "REASONING", primary=False, authorized=False),
        ]
        result = select("REASONING", candidates, state={}, rng=NeverCalled())
        self.assertEqual(result.outcome, "routing_failure")
        self.assertIsNone(result.model)
        self.assertEqual(result.reason, "no_authorized_route")
        self.assertEqual(result.eligible, ())

    def test_cooldown_or_exhausted_pool_follows_authorized_fallback(self):
        candidates = [
            Candidate("cooled", "COMPLEX", eligible=False),
            Candidate("exhausted", "COMPLEX", authorized=True, eligible=False),
            Candidate("fallback-only", "COMPLEX", primary=False),
        ]
        result = select("COMPLEX", candidates, state={"cooled": 1.0},
                        rng=NeverCalled())
        self.assertEqual(result.outcome, "fallback")
        self.assertIsNone(result.model)
        self.assertEqual(result.reason, "no_eligible_primary")
        self.assertEqual(result.eligible, ())

    def test_eligible_peer_still_wins_when_another_primaries_cooldown(self):
        candidates = [
            Candidate("cooled", "MEDIUM", eligible=False),
            Candidate("eligible", "MEDIUM"),
            Candidate("fallback-only", "MEDIUM", primary=False),
        ]
        result = select("MEDIUM", candidates, state={"cooled": 100.0},
                        rng=NeverCalled())
        self.assertEqual(result.outcome, "selected")
        self.assertEqual(result.model, "eligible")
        self.assertEqual(result.reason, "singleton")

    def test_unavailable_or_corrupt_state_uses_existing_policy_order(self):
        candidates = [
            Candidate("first", "SIMPLE"),
            Candidate("second", "SIMPLE"),
            Candidate("third", "SIMPLE"),
        ]
        for state in (None, {"first": math.nan}, {"first": -1},
                      {"first": math.inf}, {"first": True}, ["first"],
                      {"first": 1e308, "second": 1e308, "third": 1e308}):
            with self.subTest(state=state):
                result = select("SIMPLE", candidates, state=state, rng=NeverCalled())
                self.assertEqual(result.outcome, "selected")
                self.assertEqual(result.model, "first")
                self.assertEqual(result.reason, "adaptive_state_unavailable")
                self.assertEqual(result.eligible, ("first", "second", "third"))

    def test_policy_order_skips_ineligible_and_unauthorized_routes(self):
        candidates = [
            Candidate("cooled", "COMPLEX", eligible=False),
            Candidate("ungranted", "COMPLEX", authorized=False),
            Candidate("policy-choice", "COMPLEX"),
            Candidate("later", "COMPLEX"),
        ]
        result = select("COMPLEX", candidates, state=None, rng=NeverCalled())
        self.assertEqual(result.model, "policy-choice")
        self.assertEqual(result.eligible, ("policy-choice", "later"))

    def test_invalid_inputs_are_rejected(self):
        with self.assertRaises(ValueError):
            select("UNKNOWN", [Candidate("a", "SIMPLE")])
        with self.assertRaises(ValueError):
            select("SIMPLE", [Candidate("a", "SIMPLE"), Candidate("a", "SIMPLE")])
        with self.assertRaises(ValueError):
            select("SIMPLE", [Candidate("a", "SIMPLE", authorized=1)])
        with self.assertRaises(TypeError):
            select("SIMPLE", [{"model": "a", "tier": "SIMPLE"}])


if __name__ == "__main__":
    unittest.main()
