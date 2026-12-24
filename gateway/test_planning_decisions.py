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


if __name__ == "__main__":
    unittest.main()
