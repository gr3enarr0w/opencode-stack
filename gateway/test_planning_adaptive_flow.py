"""Regressions for adaptive planning tiers across execution, escalation and return.

The pure dispatch adapter owns the tier hints that drive higher-tier planning.
These tests cover the gap where a resolution returns to ordinary routing and a
later changed constraint must reassess with a fresh tier hint. They also run
the actual delivery/consult loop to verify renewed escalation preserves the
evidence and decisions accumulated in earlier rounds.
"""
import json
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

_GATEWAY = Path(__file__).resolve().parent
_OPENCODE = _GATEWAY / "opencode"
for _path in (_OPENCODE, _GATEWAY):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import dispatch_planning
from planning_decisions import ActionKind, Decision, Event, EventKind
from planning_dispatch import DispatchState, TierHint, dispatch

PLAN = [
    {"id": "A", "reads": [], "writes": ["src/a.py"], "depends_on": []},
    {"id": "B", "reads": [], "writes": ["src/b.py"], "depends_on": []},
]
APPROVED = {"src/a.py", "src/b.py"}


def decision(decision_id, assignment_id, *, settled=True, evidence=(), version=0):
    return Decision(
        decision_id,
        assignment_id,
        settled=settled,
        evidence=evidence,
        version=version,
    )


def planning_event(kind, decision_id="dA", reason="change", evidence=None, version=0):
    return Event(
        kind,
        decision_id,
        reason=reason,
        evidence=evidence,
        seen_version=version,
    )


def dispatch_event(state, event, *, accepted=(), running=()):
    return dispatch(state, event, PLAN, APPROVED, accepted, running)


class DispatchTierTransitionTest(unittest.TestCase):
    def test_baseline_and_tool_noise_do_not_emit_actions_or_tiers(self):
        state = DispatchState({
            "dA": decision("dA", "A", evidence=("seed-a",)),
            "dB": decision("dB", "B", evidence=("seed-b",), version=3),
        })
        events = (
            planning_event(
                EventKind.UNRELATED, reason="reader tool call", version=0
            ),
            planning_event(EventKind.STALE, reason="old evidence", version=0),
            planning_event(
                EventKind.RESOLUTION,
                reason="already settled",
                evidence="late",
                version=0,
            ),
        )
        for event in events:
            with self.subTest(kind=event.kind):
                result = dispatch_event(state, event)
                self.assertIs(result.state, state)
                self.assertEqual(result.actions, ())
                self.assertIs(result.state.decisions["dA"], state.decisions["dA"])

    def test_resolution_steps_down_and_changed_constraints_renew_tiers(self):
        state = DispatchState({
            "dA": decision("dA", "A", evidence=("seed-a",)),
            "dB": decision("dB", "B", evidence=("seed-b",)),
        })

        escalated = dispatch_event(
            state,
            planning_event(
                EventKind.NEW_INTERACTION,
                reason="interface changed",
                evidence="i1",
                version=0,
            ),
        )
        action = escalated.actions[0]
        self.assertEqual(
            (action.kind, action.trigger, action.tier_hint, action.assignment_id),
            (
                ActionKind.REASSESS,
                EventKind.NEW_INTERACTION,
                TierHint.COMPLEX,
                "A",
            ),
        )
        self.assertFalse(escalated.state.decisions["dA"].settled)
        self.assertIs(escalated.state.decisions["dB"], state.decisions["dB"])

        returned = dispatch_event(
            escalated.state,
            planning_event(
                EventKind.RESOLUTION,
                reason="interface settled",
                evidence="r1",
                version=1,
            ),
        )
        action = returned.actions[0]
        self.assertEqual(
            (action.kind, action.tier_hint, action.assignment_id),
            (ActionKind.FRESH_ROUTING, None, "A"),
        )
        self.assertEqual(action.evidence, ("seed-a", "i1", "r1"))
        self.assertTrue(returned.state.decisions["dA"].settled)
        self.assertIs(returned.state.decisions["dB"], state.decisions["dB"])

        changed = dispatch_event(
            returned.state,
            planning_event(
                EventKind.NEW_INTERACTION,
                reason="new dependency",
                evidence="i2",
                version=2,
            ),
        )
        action = changed.actions[0]
        self.assertEqual(
            (action.kind, action.tier_hint),
            (ActionKind.REASSESS, TierHint.COMPLEX),
        )
        self.assertEqual(action.evidence, ("seed-a", "i1", "r1", "i2"))
        self.assertIs(changed.state.decisions["dB"], state.decisions["dB"])

        returned_again = dispatch_event(
            changed.state,
            planning_event(
                EventKind.RESOLUTION,
                reason="dependency accepted",
                evidence="r2",
                version=3,
            ),
        )
        action = returned_again.actions[0]
        self.assertEqual(
            (action.kind, action.tier_hint),
            (ActionKind.FRESH_ROUTING, None),
        )
        self.assertEqual(action.evidence, ("seed-a", "i1", "r1", "i2", "r2"))

        competing = dispatch_event(
            returned_again.state,
            planning_event(
                EventKind.NEW_COMPETING,
                reason="competing requirements",
                evidence="c1",
                version=4,
            ),
        )
        action = competing.actions[0]
        self.assertEqual(
            (action.kind, action.tier_hint),
            (ActionKind.REASSESS, TierHint.REASONING),
        )
        self.assertEqual(
            action.evidence, ("seed-a", "i1", "r1", "i2", "r2", "c1")
        )
        self.assertIs(competing.state.decisions["dB"], state.decisions["dB"])

        final = dispatch_event(
            competing.state,
            planning_event(
                EventKind.RESOLUTION,
                reason="tradeoff settled",
                evidence="r3",
                version=5,
            ),
        )
        action = final.actions[0]
        self.assertEqual(
            (action.kind, action.tier_hint),
            (ActionKind.FRESH_ROUTING, None),
        )
        self.assertTrue(final.state.decisions["dA"].settled)
        self.assertIs(final.state.decisions["dB"], state.decisions["dB"])

    def test_unrelated_assignment_does_not_inherit_planner_tier(self):
        state = DispatchState({
            "dA": decision("dA", "A"),
            "dB": decision("dB", "B", settled=False),
        })
        escalated = dispatch_event(
            state,
            planning_event(
                EventKind.NEW_INTERACTION,
                reason="architecture changed",
                evidence="i",
                version=0,
            ),
        )
        self.assertEqual(escalated.actions[0].tier_hint, TierHint.COMPLEX)

        resolved_b = dispatch_event(
            escalated.state,
            planning_event(
                EventKind.RESOLUTION,
                decision_id="dB",
                reason="local prerequisite checked",
                evidence="b",
                version=0,
            ),
        )
        action = resolved_b.actions[0]
        self.assertEqual(
            (action.assignment_id, action.kind, action.tier_hint),
            ("B", ActionKind.FRESH_ROUTING, None),
        )
        self.assertIs(
            resolved_b.state.decisions["dA"], escalated.state.decisions["dA"]
        )

    def test_routine_tiers_step_down_and_renew_escalation_with_recorded_reasons(self):
        state = DispatchState({
            "dA": decision("dA", "A", evidence=("seed-a",)),
            "dB": decision("dB", "B", evidence=("seed-b",)),
        })
        unchanged = state.decisions["dB"]
        steps = (
            (EventKind.SCOPE_CHANGE, "scope narrowed", "s1", 0,
             ActionKind.REASSESS, TierHint.MEDIUM),
            (EventKind.RESOLUTION, "local plan set", "r1", 1,
             ActionKind.FRESH_ROUTING, None),
            (EventKind.DEPENDENCY_RESOLVED, "dependency ready", "d2", 2,
             ActionKind.REASSESS, TierHint.SIMPLE),
            (EventKind.RESOLUTION, "prerequisite checked", "r2", 3,
             ActionKind.FRESH_ROUTING, None),
            (EventKind.WORKER_BLOCKER, "local step blocked", "w3", 4,
             ActionKind.REASSESS, TierHint.MEDIUM),
            (EventKind.RESOLUTION, "local step chosen", "r3", 5,
             ActionKind.FRESH_ROUTING, None),
            (EventKind.NEW_COMPETING, "constraint changed", "c4", 6,
             ActionKind.REASSESS, TierHint.REASONING),
        )
        expected_evidence = ["seed-a"]
        expected_reasons = []
        for kind, reason, proof, version, action_kind, tier in steps:
            event = planning_event(
                kind, reason=reason, evidence=proof, version=version,
            )
            result = dispatch_event(state, event)
            action = result.actions[0]
            self.assertEqual(
                (action.kind, action.tier_hint, action.trigger, action.reason),
                (action_kind, tier, kind, reason),
            )
            expected_evidence.append(proof)
            expected_reasons.append(reason)
            self.assertEqual(action.evidence, tuple(expected_evidence))
            self.assertEqual(
                result.state.decisions["dA"].reasons, tuple(expected_reasons),
            )
            self.assertIs(result.state.decisions["dB"], unchanged)
            state = result.state


def make_item(**changes):
    item = {
        "id": "task",
        "reads": ["src.py"],
        "writes": ["out.py"],
        "depends_on": [],
        "objective": "finish task",
        "decisions": ["seed decision"],
        "evidence": ["seed evidence"],
        "prerequisites": [],
        "expected_result": "report",
    }
    item.update(changes)
    return item


def worker_event(kind, question, evidence="something"):
    return json.dumps({
        "planning_event": {
            "kind": kind,
            "question": question,
            "evidence": evidence,
        }
    })


def ruling(decision_text="choice", evidence="proof"):
    return json.dumps({"decision": decision_text, "evidence": evidence})


def argument(call, index, name):
    return call.kwargs[name] if name in call.kwargs else call.args[index]


class ActualPlanningPathTest(unittest.TestCase):
    PLAN = [{"id": "task", "reads": ["src.py"], "writes": ["out.py"], "depends_on": []}]
    APPROVED = {"src.py", "out.py"}

    def run_assignment(self, item, deliver, consult):
        return dispatch_planning.run_assignment(
            item,
            self.PLAN,
            self.APPROVED,
            set(),
            deliver,
            consult,
        )

    def test_execution_and_tool_output_do_not_trigger_replanning(self):
        for report in ("delivered report", '{"tool": "read", "status": "ok"}'):
            with self.subTest(report=report):
                item = make_item()
                deliver = Mock(return_value=report)
                consult = Mock()
                result = self.run_assignment(item, deliver, consult)
                self.assertEqual(result, report)
                self.assertEqual(deliver.call_count, 1)
                self.assertEqual(argument(deliver.call_args, 0, "item"), item)
                consult.assert_not_called()

    def test_resolution_then_changed_constraint_renews_tier_and_evidence(self):
        deliver = Mock(side_effect=[
            worker_event("new_interaction", "which interface?", "interaction evidence"),
            worker_event("new_competing", "which tradeoff?", "competing evidence"),
            "final report",
        ])
        consult = Mock(side_effect=[
            ruling("use existing interface", "proof one"),
            ruling("choose conservative tradeoff", "proof two"),
        ])
        item = make_item()
        original = deepcopy(item)

        result = self.run_assignment(item, deliver, consult)

        self.assertEqual(result, "final report")
        self.assertEqual((deliver.call_count, consult.call_count), (3, 2))
        tiers = [argument(call, 2, "tier") for call in consult.call_args_list]
        self.assertEqual(tiers, [TierHint.COMPLEX, TierHint.REASONING])

        first_prior = argument(consult.call_args_list[0], 0, "item")
        self.assertEqual(first_prior["decisions"], ["seed decision"])
        self.assertEqual(first_prior["evidence"], ["seed evidence"])
        second_prior = argument(consult.call_args_list[1], 0, "item")
        self.assertEqual(
            second_prior["decisions"],
            ["seed decision", "use existing interface"],
        )
        self.assertEqual(
            second_prior["evidence"],
            ["seed evidence", "interaction evidence", "proof one"],
        )
        resumed = argument(deliver.call_args_list[2], 0, "item")
        self.assertEqual(
            resumed["decisions"],
            [
                "seed decision",
                "use existing interface",
                "choose conservative tradeoff",
            ],
        )
        self.assertEqual(
            resumed["evidence"],
            [
                "seed evidence",
                "interaction evidence",
                "proof one",
                "competing evidence",
                "proof two",
            ],
        )
        self.assertEqual(item, original)

    def test_routine_scope_change_then_renewed_design_escalation(self):
        deliver = Mock(side_effect=[
            worker_event("scope_change", "what scope changed?", "scope narrowed"),
            worker_event("new_competing", "which design now?", "new constraint"),
            "final report",
        ])
        consult = Mock(side_effect=[
            ruling("narrow scope", "scope note"),
            ruling("keep design", "design proof"),
        ])

        result = self.run_assignment(make_item(), deliver, consult)

        self.assertEqual(result, "final report")
        self.assertEqual((deliver.call_count, consult.call_count), (3, 2))
        tiers = [argument(call, 2, "tier") for call in consult.call_args_list]
        self.assertEqual(tiers, [TierHint.MEDIUM, TierHint.REASONING])
        resumed = argument(deliver.call_args_list[2], 0, "item")
        self.assertEqual(
            resumed["decisions"], ["seed decision", "narrow scope", "keep design"],
        )
        self.assertEqual(
            resumed["evidence"],
            [
                "seed evidence", "scope narrowed", "scope note",
                "new constraint", "design proof",
            ],
        )

    def test_worker_blocker_and_resolved_dependency_use_routine_tiers(self):
        deliver = Mock(side_effect=[
            worker_event("worker_blocker", "which local step?", "helper missing"),
            worker_event("dependency_resolved", "is dependency ready?", "dependency present"),
            "final report",
        ])
        consult = Mock(side_effect=[
            ruling("use helper", "helper available"),
            ruling("verify dependency", "dependency checked"),
        ])

        result = self.run_assignment(make_item(), deliver, consult)

        self.assertEqual(result, "final report")
        self.assertEqual((deliver.call_count, consult.call_count), (3, 2))
        tiers = [argument(call, 2, "tier") for call in consult.call_args_list]
        self.assertEqual(tiers, [TierHint.MEDIUM, TierHint.SIMPLE])
        resumed = argument(deliver.call_args_list[2], 0, "item")
        self.assertEqual(
            resumed["decisions"], ["seed decision", "use helper", "verify dependency"],
        )
        self.assertEqual(
            resumed["evidence"],
            [
                "seed evidence", "helper missing", "helper available",
                "dependency present", "dependency checked",
            ],
        )


if __name__ == "__main__":
    unittest.main()
