"""Tests for readiness-gated planning dispatch."""
import unittest

from planning_decisions import ActionKind, Decision, Event, EventKind
from planning_dispatch import DispatchState, TierHint, check_readiness, dispatch

PLAN = [
    {"id": "P", "reads": [], "writes": ["src/p.py"], "depends_on": []},
    {"id": "A", "reads": [], "writes": ["src/a.py"], "depends_on": ["P"]},
    {"id": "B", "reads": [], "writes": ["src/b.py"], "depends_on": []},
]
APPROVED = {"src/p.py", "src/a.py", "src/b.py"}


class PlanningDispatchTest(unittest.TestCase):
    def dec(self, did="d1", aid="A", settled=True, evidence=(), version=0):
        return Decision(did, aid, settled=settled, evidence=evidence, version=version)

    def ev(self, kind, did="d1", reason="change", evidence=None, version=0):
        return Event(kind, did, reason=reason, evidence=evidence, seen_version=version)

    def state(self, *decisions):
        return DispatchState({d.decision_id: d for d in decisions})

    def go(self, state, event, plan=PLAN, approved=APPROVED, accepted=(), running=()):
        return dispatch(state, event, plan, approved, accepted, running)

    def test_escalation_resolution_reopen_and_duplicate(self):
        r = self.go(self.state(self.dec(settled=True, version=0)),
                    self.ev(EventKind.NEW_INTERACTION, evidence="i", version=0))
        a = r.actions[0]
        self.assertEqual((a.kind, a.tier_hint, a.trigger),
                         (ActionKind.REASSESS, TierHint.COMPLEX, EventKind.NEW_INTERACTION))
        self.assertFalse(r.state.decisions["d1"].settled)
        r = self.go(r.state, self.ev(EventKind.NEW_COMPETING, evidence="c", version=1))
        self.assertEqual(r.actions[0].tier_hint, TierHint.REASONING)
        r = self.go(r.state, self.ev(EventKind.CONTRADICTION, evidence="x", version=2))
        self.assertIsNone(r.actions[0].tier_hint)
        self.assertFalse(hasattr(r.actions[0], "model"))
        r = self.go(r.state, self.ev(EventKind.RESOLUTION, evidence="res", version=3),
                    accepted={"P"})
        a = r.actions[0]
        self.assertEqual((a.kind, a.tier_hint, a.assignment_id),
                         (ActionKind.FRESH_ROUTING, None, "A"))
        self.assertEqual(a.evidence, ("i", "c", "x", "res"))
        r = self.go(r.state, self.ev(EventKind.CONTRADICTION, evidence="again", version=4),
                    accepted={"P"})
        self.assertEqual(r.actions[0].kind, ActionKind.REASSESS)
        r = self.go(r.state, self.ev(EventKind.RESOLUTION, evidence="final", version=5),
                    accepted={"P"})
        self.assertEqual(r.actions[0].kind, ActionKind.FRESH_ROUTING)
        self.assertEqual(r.actions[0].evidence, ("i", "c", "x", "res", "again", "final"))
        dup = self.go(r.state, self.ev(EventKind.RESOLUTION, evidence="late", version=6),
                      accepted={"P"})
        self.assertEqual((dup.actions, dup.state.decisions["d1"].version), ((), 6))
        replay = self.go(r.state, self.ev(EventKind.RESOLUTION, evidence="replay", version=5),
                         accepted={"P"})
        self.assertEqual(replay.actions, ())

    def test_routine_planning_tiers_record_trigger_reason_and_evidence(self):
        cases = (
            (EventKind.SCOPE_CHANGE, TierHint.MEDIUM),
            (EventKind.DEPENDENCY_RESOLVED, TierHint.SIMPLE),
            (EventKind.WORKER_BLOCKER, TierHint.MEDIUM),
        )
        for kind, tier in cases:
            with self.subTest(kind=kind):
                r = self.go(
                    self.state(self.dec()),
                    self.ev(kind, reason="routine reason", evidence="proof"),
                )
                self.assertEqual(len(r.actions), 1)
                a = r.actions[0]
                self.assertEqual(
                    (a.kind, a.tier_hint, a.trigger, a.reason),
                    (ActionKind.REASSESS, tier, kind, "routine reason"),
                )
                self.assertEqual(a.evidence, ("proof",))
                self.assertEqual(r.state.decisions["d1"].reasons, ("routine reason",))
                self.assertFalse(r.state.decisions["d1"].settled)
                for field in ("model", "provider", "deployment"):
                    self.assertFalse(hasattr(a, field))

    def test_routine_step_down_and_renewed_escalation_preserve_evidence(self):
        r = self.go(
            self.state(self.dec(evidence=("seed",))),
            self.ev(EventKind.SCOPE_CHANGE, reason="scope changed", evidence="scope note"),
        )
        a = r.actions[0]
        self.assertEqual(
            (a.tier_hint, a.trigger, a.reason),
            (TierHint.MEDIUM, EventKind.SCOPE_CHANGE, "scope changed"),
        )
        r = self.go(
            r.state,
            self.ev(
                EventKind.RESOLUTION,
                reason="local plan accepted",
                evidence="ruling",
                version=1,
            ),
            accepted={"P"},
        )
        a = r.actions[0]
        self.assertEqual(
            (a.kind, a.tier_hint, a.assignment_id),
            (ActionKind.FRESH_ROUTING, None, "A"),
        )
        self.assertEqual(a.evidence, ("seed", "scope note", "ruling"))
        r = self.go(
            r.state,
            self.ev(
                EventKind.NEW_COMPETING,
                reason="constraint changed",
                evidence="new limit",
                version=2,
            ),
            accepted={"P"},
        )
        a = r.actions[0]
        self.assertEqual(
            (a.tier_hint, a.trigger, a.reason),
            (TierHint.REASONING, EventKind.NEW_COMPETING, "constraint changed"),
        )
        self.assertEqual(a.evidence, ("seed", "scope note", "ruling", "new limit"))

    def test_blocked_settlement_isolated_and_released_once(self):
        s = self.state(self.dec("dA", "A", settled=False), self.dec("dB", "B", settled=False))
        r = self.go(s, self.ev(EventKind.RESOLUTION, "dA", evidence="a", version=0))
        self.assertEqual(r.actions, ())
        self.assertEqual(r.state.pending["A"].evidence, ("a",))
        stale = self.go(r.state, self.ev(EventKind.STALE, "dA", version=1), accepted={"P"})
        self.assertEqual((stale.actions, list(stale.state.pending)), ((), ["A"]))
        r = self.go(r.state, self.ev(EventKind.RESOLUTION, "dB", evidence="b", version=0),
                    accepted={"P"})
        self.assertEqual([a.assignment_id for a in r.actions], ["B"])
        self.assertEqual(list(r.state.pending), ["A"])
        self.assertEqual(r.state.pending["A"].evidence, ("a",))
        released = check_readiness(r.state, PLAN, APPROVED, accepted={"P"})
        self.assertEqual([a.assignment_id for a in released.actions], ["A"])
        self.assertEqual(released.actions[0].evidence, ("a",))
        self.assertEqual(released.state.pending, {})
        again = check_readiness(released.state, PLAN, APPROVED, accepted={"P"})
        self.assertEqual((again.actions, again.state.pending), ((), {}))

    def test_sibling_constraint_cancels_only_the_affected_pending_release(self):
        state = self.state(self.dec("design", "A", settled=False),
                           self.dec("interface", "A"),
                           self.dec("local", "B", settled=False))
        design = self.go(state, self.ev(EventKind.RESOLUTION, "design", evidence="choice"))
        local = self.go(design.state, self.ev(EventKind.RESOLUTION, "local", evidence="check"),
                        running={"B"})
        self.assertEqual((design.actions, local.actions), ((), ()))
        self.assertEqual(set(local.state.pending), {"A", "B"})

        # Both assignments now have resources, but only A needs more planning.
        changed = self.go(local.state, self.ev(EventKind.NEW_INTERACTION, "interface",
                                              reason="incompatible contract"), accepted={"P"})
        self.assertEqual([(a.assignment_id, a.decision_id, a.kind) for a in changed.actions],
                         [("A", "interface", ActionKind.REASSESS)])
        self.assertEqual(changed.state.pending, {"B": local.state.pending["B"]})
        for key in ("design", "local"):
            self.assertIs(changed.state.decisions[key], local.state.decisions[key])

        released = check_readiness(changed.state, PLAN, APPROVED, accepted={"P"})
        self.assertEqual([(a.assignment_id, a.kind, a.evidence) for a in released.actions],
                         [("B", ActionKind.FRESH_ROUTING, ("check",))])
        self.assertEqual(released.state.pending, {})
        self.assertEqual(check_readiness(released.state, PLAN, APPROVED, accepted={"P"}).actions, ())

    def test_partial_and_accepted_settlements_wait(self):
        s = self.state(self.dec("d1", "B", settled=False), self.dec("d2", "B", settled=False))
        r = self.go(s, self.ev(EventKind.RESOLUTION, "d1", version=0))
        self.assertEqual((r.actions, r.state.pending), ((), {}))
        r = self.go(r.state, self.ev(EventKind.RESOLUTION, "d2", evidence="done", version=0))
        self.assertEqual(r.actions[0].assignment_id, "B")
        self.assertEqual(r.actions[0].evidence, ("done",))
        accepted = self.state(self.dec("d1", "B", settled=False, version=0))
        r = self.go(accepted, self.ev(EventKind.RESOLUTION, "d1", version=0), accepted={"B"})
        self.assertEqual((r.actions, r.state.pending), ((), {}))

    def test_dispatch_owns_decisions_and_pending(self):
        original = {"d1": self.dec(settled=False)}
        state = DispatchState(original)
        original.clear()
        self.assertIn("d1", state.decisions)
        blocked = self.go(state, self.ev(EventKind.RESOLUTION))
        with self.assertRaises(TypeError):
            blocked.state.pending["B"] = blocked.state.pending["A"]
        with self.assertRaises(ValueError):
            DispatchState(blocked.state.decisions, {"B": blocked.state.pending["A"]})
        reopened = self.go(blocked.state, self.ev(EventKind.CONTRADICTION, version=1))
        self.assertFalse(reopened.state.pending)
        self.assertFalse(check_readiness(reopened.state, PLAN, APPROVED, accepted={"P"}).actions)

    def test_stale_unrelated_duplicate_and_errors(self):
        s = self.state(self.dec("d1", "A", settled=False, version=2))
        for kind in (EventKind.STALE, EventKind.UNRELATED):
            r = self.go(s, self.ev(kind, version=2))
            self.assertEqual((r.actions, r.state.decisions["d1"].version), ((), 2))
        bad_plans = [
            [{"id": "A"}],
            [{"id": "A", "reads": [], "writes": ["src/a.py"], "depends_on": ["MISSING"]}],
        ]
        for plan in bad_plans:
            with self.assertRaises(ValueError):
                self.go(s, self.ev(EventKind.RESOLUTION, version=2), plan=plan)
        missing = self.state(self.dec("d1", "Z", settled=False))
        with self.assertRaises(ValueError):
            self.go(missing, self.ev(EventKind.RESOLUTION, version=0))
        with self.assertRaises(ValueError):
            self.go(s, self.ev(EventKind.NEW_INTERACTION, reason="", version=2))
        with self.assertRaises(ValueError):
            self.go(s, Event(EventKind.NEW_INTERACTION, "d1", reason="x"))


if __name__ == "__main__":
    unittest.main()
