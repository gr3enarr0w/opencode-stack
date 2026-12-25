"""Deterministic unit regressions for inactive fixed-tier eligibility selection."""

from collections import Counter
import math
import random
import unittest

from fixed_tier_selection import TIERS, Candidate, select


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
