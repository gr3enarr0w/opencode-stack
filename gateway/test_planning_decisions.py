import unittest

try:
    from .planning_decisions import ActionKind, Decision, Event, EventKind, transition
except ImportError:
    from planning_decisions import ActionKind, Decision, Event, EventKind, transition


def event(kind, decision_id="a", reason="", evidence=None, seen_version=None):
    return Event(kind, decision_id, reason, evidence, seen_version)


class TransitionTests(unittest.TestCase):
    def setUp(self):
        self.a = Decision("a", "work-a", evidence=("local-check",), version=2)
        self.b = Decision("b", "work-b", evidence=("other-check",), version=7)
        self.state = {"a": self.a, "b": self.b}

    def test_repeat_resolution_and_replay_are_noops(self):
        self.assertFalse(
            transition(
                self.state, event(EventKind.RESOLUTION, reason="done", seen_version=2)
            ).actions
        )
        change = event(EventKind.NEW_COMPETING, reason="conflict", seen_version=2)
        result = transition(self.state, change)
        self.assertEqual(result.actions[0].trigger, EventKind.NEW_COMPETING)
        self.assertFalse(transition(result.decisions, change).actions)
        for invalid in (
            event(EventKind.CONTRADICTION, seen_version=2),
            event(EventKind.CONTRADICTION, reason="missing version"),
        ):
            with self.assertRaises(ValueError):
                transition(self.state, invalid)

    def test_new_constraints_reopen_only_target(self):
        for kind in (
            EventKind.NEW_INTERACTION,
            EventKind.NEW_COMPETING,
            EventKind.SCOPE_CHANGE,
            EventKind.DEPENDENCY_RESOLVED,
            EventKind.WORKER_BLOCKER,
            EventKind.CONTRADICTION,
        ):
            with self.subTest(kind=kind):
                result = transition(
                    self.state,
                    event(kind, reason="changed", evidence="log", seen_version=2),
                )
                updated, action = result.decisions["a"], result.actions[0]
                self.assertFalse(updated.settled)
                self.assertEqual((updated.reasons, updated.version), (("changed",), 3))
                self.assertEqual(updated.evidence, ("local-check", "log"))
                self.assertEqual(action.kind, ActionKind.REASSESS)
                self.assertEqual(
                    (action.decision_id, action.assignment_id), ("a", "work-a")
                )
                self.assertEqual(
                    (action.reason, action.evidence), ("changed", updated.evidence)
                )
                self.assertEqual(len(result.actions), 1)
                self.assertIs(result.decisions["b"], self.b)
                self.assertEqual(self.state, {"a": self.a, "b": self.b})

    def test_resolution_routes_fresh_then_contradiction_reopens(self):
        reopen = transition(
            self.state,
            event(EventKind.NEW_COMPETING, reason="competing", seen_version=2),
        )
        self.assertFalse(reopen.decisions["a"].settled)
        self.assertEqual(reopen.actions[0].kind, ActionKind.REASSESS)
        resolved = transition(
            reopen.decisions,
            event(
                EventKind.RESOLUTION,
                reason="settled",
                evidence="tradeoff",
                seen_version=3,
            ),
        )
        updated, action = resolved.decisions["a"], resolved.actions[0]
        self.assertTrue(updated.settled)
        self.assertEqual(len(resolved.actions), 1)
        self.assertEqual(action.kind, ActionKind.FRESH_ROUTING)
        self.assertEqual(action.reason, "settled")
        self.assertEqual(updated.evidence, ("local-check", "tradeoff"))
        self.assertEqual(updated.reasons, ("competing", "settled"))
        self.assertEqual(updated.version, 4)
        self.assertIs(resolved.decisions["b"], self.b)
        again = transition(
            resolved.decisions,
            event(EventKind.CONTRADICTION, reason="contradiction", seen_version=4),
        )
        updated, action = again.decisions["a"], again.actions[0]
        self.assertFalse(updated.settled)
        self.assertEqual(len(again.actions), 1)
        self.assertEqual(action.kind, ActionKind.REASSESS)
        self.assertEqual(updated.reasons[-1], "contradiction")
        self.assertEqual(updated.evidence, ("local-check", "tradeoff"))
        self.assertEqual(updated.version, 5)
        self.assertIs(again.decisions["b"], self.b)

    def test_stale_unrelated_and_missing_events_are_noops(self):
        events = (
            event(EventKind.STALE, reason="old"),
            event(EventKind.UNRELATED, reason="tool result"),
            event(EventKind.NEW_INTERACTION, reason="old", seen_version=1),
            event(EventKind.RESOLUTION, reason="old", seen_version=1),
            event(EventKind.NEW_COMPETING, "missing", reason="other work"),
        )
        for stale in events:
            with self.subTest(event=stale):
                result = transition(self.state, stale)
                self.assertEqual(result.actions, ())
                self.assertEqual(result.decisions, self.state)
                self.assertIs(result.decisions["a"], self.a)
                self.assertIs(result.decisions["b"], self.b)
                self.assertEqual(self.state, {"a": self.a, "b": self.b})

    def test_direct_delivery_and_tool_calls_leave_settled_plans_unchanged(self):
        tool_result = event(
            EventKind.UNRELATED, reason="read tool returned a file", seen_version=2,
        )
        result = transition(self.state, tool_result)
        self.assertEqual(result.actions, ())
        self.assertIs(result.decisions["a"], self.a)
        self.assertIs(result.decisions["b"], self.b)
        self.assertEqual(result.decisions, self.state)

    def test_design_review_steps_down_and_renews_with_recorded_reasons(self):
        initial = {
            "design": Decision("design", "work-a", settled=True, evidence=("brief",)),
            "local": Decision("local", "work-a", settled=True, evidence=("read",)),
        }
        reviewed = transition(
            initial,
            event(
                EventKind.NEW_COMPETING,
                "design",
                reason="competing constraints",
                evidence="latency versus durability",
                seen_version=0,
            ),
        )
        action = reviewed.actions[0]
        self.assertEqual(
            (action.kind, action.trigger, action.reason),
            (
                ActionKind.REASSESS,
                EventKind.NEW_COMPETING,
                "competing constraints",
            ),
        )
        self.assertFalse(reviewed.decisions["design"].settled)
        self.assertIs(reviewed.decisions["local"], initial["local"])

        decided = transition(
            reviewed.decisions,
            event(
                EventKind.RESOLUTION,
                "design",
                reason="chose durability",
                evidence="measured write loss",
                seen_version=1,
            ),
        )
        action = decided.actions[0]
        self.assertEqual(
            (action.kind, action.trigger, action.reason),
            (ActionKind.FRESH_ROUTING, EventKind.RESOLUTION, "chose durability"),
        )
        decided_design = decided.decisions["design"]
        self.assertTrue(decided_design.settled)
        self.assertEqual(decided_design.version, 2)
        self.assertEqual(
            (decided_design.reasons, decided_design.evidence),
            (
                ("competing constraints", "chose durability"),
                ("brief", "latency versus durability", "measured write loss"),
            ),
        )
        self.assertIs(decided.decisions["local"], initial["local"])

        renewed = transition(
            decided.decisions,
            event(
                EventKind.CONTRADICTION,
                "design",
                reason="durability limit exceeded",
                evidence="check failed at 2x load",
                seen_version=2,
            ),
        )
        action = renewed.actions[0]
        self.assertEqual(
            (action.kind, action.trigger),
            (ActionKind.REASSESS, EventKind.CONTRADICTION),
        )
        self.assertEqual(action.evidence, (
            "brief",
            "latency versus durability",
            "measured write loss",
            "check failed at 2x load",
        ))
        self.assertIs(renewed.decisions["local"], initial["local"])

    def test_repeated_escalation_and_step_down_preserve_prior_rounds(self):
        state = {"design": Decision("design", "work-b")}
        steps = (
            (EventKind.NEW_INTERACTION, "interface changed", "a1", 0,
             ActionKind.REASSESS, False),
            (EventKind.RESOLUTION, "interface agreed", "a2", 1,
             ActionKind.FRESH_ROUTING, True),
            (EventKind.NEW_COMPETING, "new constraint", "a3", 2,
             ActionKind.REASSESS, False),
            (EventKind.RESOLUTION, "tradeoff accepted", "a4", 3,
             ActionKind.FRESH_ROUTING, True),
        )
        reasons, evidence = [], []
        for kind, reason, proof, version, expected, settled in steps:
            result = transition(
                state,
                event(kind, "design", reason, proof, version),
            )
            self.assertEqual(len(result.actions), 1)
            action = result.actions[0]
            self.assertEqual((action.kind, action.trigger), (expected, kind))
            updated = result.decisions["design"]
            reasons.append(reason)
            evidence.append(proof)
            self.assertEqual(updated.settled, settled)
            self.assertEqual(updated.version, version + 1)
            self.assertEqual(updated.reasons, tuple(reasons))
            self.assertEqual(updated.evidence, tuple(evidence))
            state = result.decisions

    def test_transitions_do_not_select_models_or_providers(self):
        result = transition(
            self.state,
            event(EventKind.WORKER_BLOCKER, reason="blocked", seen_version=2),
        )
        records = (result.decisions["a"], result.actions[0])
        for record in records:
            for field in ("model", "provider", "deployment"):
                with self.subTest(record=record, field=field):
                    self.assertFalse(hasattr(record, field))

    def test_malformed_events_and_decisions_are_rejected(self):
        invalid_events = (
            event("unrelated", reason="tool result"),
            event("stale", reason="old"),
            event("new_interaction", reason="changed", seen_version=2),
            event("resolution", reason="done", seen_version=2),
            event(None, reason="changed", seen_version=2),
            event(EventKind.NEW_INTERACTION, "", reason="changed", seen_version=2),
            event(EventKind.NEW_INTERACTION, reason="changed", evidence="", seen_version=2),
            event(EventKind.NEW_INTERACTION, reason="changed", evidence="  ", seen_version=2),
            event(EventKind.NEW_INTERACTION, reason="changed", evidence=7, seen_version=2),
            event(EventKind.NEW_INTERACTION, reason="changed", seen_version=True),
            event(EventKind.NEW_INTERACTION, reason="changed", seen_version="2"),
            event(EventKind.NEW_INTERACTION, reason="changed", seen_version=-1),
            event(EventKind.NEW_INTERACTION, reason="changed", seen_version=2.0),
            event(EventKind.NEW_INTERACTION, reason=None, seen_version=2),
            event("unrelated", "missing", reason="tool result"),
        )
        for invalid in invalid_events:
            with self.subTest(event=invalid), self.assertRaises(ValueError):
                transition(self.state, invalid)
        with self.assertRaises(ValueError):
            transition(self.state, event(EventKind.STALE, reason="old", seen_version=True))

        malformed_decisions = (
            Decision("a", "work-a", settled=1, version=2),
            Decision("a", "work-a", version=True),
            Decision("a", "work-a", version=-1),
            Decision("a", "work-a", version="2"),
            Decision("a", "work-a", evidence=["local-check"], version=2),
            Decision("a", "work-a", reasons=["change"], version=2),
            Decision("a", "work-a", evidence=("",), version=2),
            Decision("a", " ", version=2),
        )
        for decision in malformed_decisions:
            state = {"a": decision}
            with self.subTest(decision=decision), self.assertRaises(ValueError):
                transition(
                    state,
                    event(EventKind.NEW_INTERACTION, reason="changed", seen_version=2),
                )
        with self.assertRaises(ValueError):
            transition(
                {"a": Decision("b", "work-a", version=2)},
                event(EventKind.STALE, reason="old", seen_version=2),
            )
        for malformed in ({"a": None}, {"a": "not a decision"}):
            with self.subTest(state=malformed), self.assertRaises(ValueError):
                transition(
                    malformed,
                    event(EventKind.UNRELATED, reason="tool result"),
                )


if __name__ == "__main__":
    unittest.main()
