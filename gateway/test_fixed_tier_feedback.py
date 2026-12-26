"""Focused regressions for feedback attribution in inactive fixed-tier selection."""

import math
import unittest

from fixed_tier_selection import (
    Candidate, Feedback, Selection, attribute_feedback, select, trace,
)


class NeverCalled:
    def random(self):
        raise AssertionError("feedback attribution must not sample or dispatch")


class FixedTierFeedbackAttributionTests(unittest.TestCase):
    def test_feedback_attributes_to_actual_dispatch_not_selection_or_claim(self):
        selection = select("MEDIUM", [Candidate("peer-a", "MEDIUM")],
                           state={}, rng=NeverCalled())
        record = trace(selection, classifier_verdict="MEDIUM",
                       effective_tier="MEDIUM", dispatched_model="provider-fallback")
        for reported in (None, "peer-a", "auto", "private prompt text"):
            with self.subTest(reported=reported):
                feedback = attribute_feedback(record, 1.0, reported_model=reported)
                self.assertEqual(feedback, Feedback("provider-fallback", 1.0))
                self.assertEqual(feedback.model, record.dispatched_model)
                self.assertNotEqual(feedback.model, selection.model)

    def test_fallback_feedback_uses_dispatched_fallback_route(self):
        selection = select("COMPLEX", [
            Candidate("cooled", "COMPLEX", eligible=False),
            Candidate("fallback-only", "COMPLEX", primary=False),
        ], state={}, rng=NeverCalled())
        record = trace(selection, classifier_verdict="COMPLEX",
                       effective_tier="COMPLEX", dispatched_model="fallback-route")
        self.assertEqual(attribute_feedback(record, False),
                         Feedback("fallback-route", False))

    def test_no_feedback_without_a_provider_dispatch(self):
        routed = select("REASONING", [
            Candidate("ungranted", "REASONING", authorized=False),
        ], state={}, rng=NeverCalled())
        failure = trace(routed, classifier_verdict="REASONING",
                        effective_tier="REASONING")
        fallback = trace(
            select("COMPLEX", [Candidate("cooled", "COMPLEX", eligible=False)],
                   state={}, rng=NeverCalled()),
            classifier_verdict="COMPLEX", effective_tier="COMPLEX")
        selected = trace(
            select("SIMPLE", [Candidate("peer-a", "SIMPLE")], rng=NeverCalled()),
            classifier_verdict="SIMPLE", effective_tier="SIMPLE")
        for record in (failure, fallback, selected):
            with self.subTest(record=record):
                self.assertIsNone(attribute_feedback(record, 1.0))

    def test_scalar_observations_are_accepted_and_payloads_rejected(self):
        record = trace(
            select("SIMPLE", [Candidate("peer-a", "SIMPLE")], rng=NeverCalled()),
            classifier_verdict="SIMPLE", effective_tier="SIMPLE",
            dispatched_model="peer-a")
        for observation in (True, False, 0, 1, -0.5, 2.75):
            with self.subTest(observation=observation):
                self.assertEqual(attribute_feedback(record, observation),
                                 Feedback("peer-a", observation))
        secret = "private prompt content"
        for observation in (None, "success", secret, {"reward": 1}, [1],
                            math.nan, math.inf, -math.inf):
            with self.subTest(observation=observation):
                with self.assertRaises(ValueError) as raised:
                    attribute_feedback(record, observation)
                self.assertEqual(raised.exception.args,
                                 ("invalid feedback observation",))
                self.assertNotIn(secret, str(raised.exception))

    def test_feedback_shape_and_validation_do_not_echo_private_inputs(self):
        self.assertEqual(set(Feedback.__dataclass_fields__), {"model", "observation"})
        secret = "private payload with spaces"
        with self.assertRaises(ValueError) as raised:
            Feedback(secret, 1.0)
        self.assertEqual(raised.exception.args, ("invalid feedback model",))
        self.assertNotIn(secret, str(raised.exception))
        record = trace(
            select("SIMPLE", [Candidate("peer-a", "SIMPLE")], rng=NeverCalled()),
            classifier_verdict="SIMPLE", effective_tier="SIMPLE",
            dispatched_model="peer-a")
        with self.assertRaises(TypeError):
            attribute_feedback({"dispatched_model": "peer-a"}, 1.0)
        with self.assertRaises(TypeError) as raised:
            attribute_feedback(record, 1.0, reported_model={"prompt": secret})
        self.assertNotIn(secret, str(raised.exception))
        with self.assertRaises(TypeError):
            attribute_feedback(Selection("selected", "peer-a", "singleton", ()), 1.0)


if __name__ == "__main__":
    unittest.main()
