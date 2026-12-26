import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dispatch_planning

PLAN = [{"id": "task", "reads": ["src.py"], "writes": ["out.py"], "depends_on": []}]
APPROVED = {"src.py", "out.py"}

def make_item(**changes):
    item = {
        "id": "task", "reads": ["src.py"], "writes": ["out.py"],
        "depends_on": [], "objective": "finish task",
        "decisions": ["seed decision"], "evidence": ["seed evidence"],
        "prerequisites": [], "expected_result": "report",
    }
    item.update(changes)
    return item

def event(kind, question, evidence="something"):
    return json.dumps({"planning_event": {"kind": kind, "question": question, "evidence": evidence}})

def ruling(decision="choice", evidence="proof"):
    return json.dumps({"decision": decision, "evidence": evidence})

def arg(call, index, name):
    return call.kwargs[name] if name in call.kwargs else call.args[index]


class DispatchPlanningFeedbackTest(unittest.TestCase):
    def run_assignment(self, item, deliver, consult, plan=PLAN, approved=APPROVED, accepted=None):
        return dispatch_planning.run_assignment(
            item, plan, approved, set() if accepted is None else accepted, deliver, consult
        )

    def test_ordinary_delivery_does_not_consult(self):
        item, deliver, consult = make_item(), Mock(return_value="report"), Mock()
        result = self.run_assignment(item, deliver, consult)
        self.assertEqual((result, deliver.call_count), ("report", 1))
        self.assertEqual(arg(deliver.call_args, 0, "item"), item)
        consult.assert_not_called()

    def test_progression_resolves_two_distinct_blockers(self):
        deliver = Mock(side_effect=[
            event("new_interaction", "first?"),
            event("new_competing", "second?"),
            "final report",
        ])
        consult = Mock(side_effect=[
            ruling("ruling one", "proof one"),
            ruling("ruling two", "proof two"),
        ])
        result = self.run_assignment(make_item(), deliver, consult)
        self.assertEqual(result, "final report")
        self.assertEqual((deliver.call_count, consult.call_count), (3, 2))
        self.assertEqual(arg(consult.call_args_list[0], 2, "tier"), "COMPLEX")
        self.assertEqual(arg(consult.call_args_list[1], 2, "tier"), "REASONING")
        first = arg(deliver.call_args_list[1], 0, "item")
        second = arg(deliver.call_args_list[2], 0, "item")
        self.assertEqual(first["decisions"], ["seed decision", "ruling one"])
        self.assertEqual(first["evidence"], ["seed evidence", "something", "proof one"])
        self.assertEqual(second["decisions"], ["seed decision", "ruling one", "ruling two"])
        self.assertEqual(second["evidence"], ["seed evidence", "something", "proof one", "something", "proof two"])

    def test_progression_resolves_third_distinct_blocker_after_two_resolutions(self):
        question = "which storage?"
        deliver = Mock(side_effect=[
            event("new_interaction", "first?", "interaction evidence"),
            event("new_competing", "second?", "competition evidence"),
            event("contradiction", question, "reader rejects first"),
            "final report",
        ])
        consult = Mock(side_effect=[
            ruling("ruling one", "proof one"),
            ruling("ruling two", "proof two"),
            ruling("use second", "reader compatibility"),
        ])
        result = self.run_assignment(make_item(), deliver, consult)
        self.assertEqual(result, "final report")
        self.assertEqual((deliver.call_count, consult.call_count), (4, 3))
        self.assertEqual(arg(consult.call_args_list[0], 2, "tier"), "COMPLEX")
        self.assertEqual(arg(consult.call_args_list[1], 2, "tier"), "REASONING")
        self.assertIsNone(arg(consult.call_args_list[2], 2, "tier"))
        prior = arg(consult.call_args_list[2], 0, "item")
        self.assertEqual(prior["decisions"], ["seed decision", "ruling one", "ruling two"])
        resumed = arg(deliver.call_args_list[3], 0, "item")
        self.assertEqual(resumed["decisions"], [
            "seed decision", "ruling one", "ruling two", "use second",
        ])
        self.assertEqual(resumed["evidence"], [
            "seed evidence", "interaction evidence", "proof one",
            "competition evidence", "proof two",
            "reader rejects first", "reader compatibility",
        ])

    def test_unresolved_reopening_loop_stops_dispatch(self):
        question = "which format?"
        deliver = Mock(side_effect=[
            event("new_competing", question, "first evidence"),
            event("contradiction", question, "second evidence"),
            event("contradiction", question, "third evidence"),
            "unexpected delivery",
        ])
        consult = Mock(return_value=ruling())
        with self.assertRaisesRegex(ValueError, "repeated or unresolved blocker"):
            self.run_assignment(make_item(), deliver, consult)
        self.assertEqual(consult.call_count, 2)

    def test_repeated_evidence_is_rejected_after_other_progress(self):
        deliver = Mock(side_effect=[
            event("new_interaction", "first?", "evidence one"),
            event("new_competing", "second?", "evidence two"),
            event("contradiction", "first?", "evidence one"),
            "unexpected delivery",
        ])
        consult = Mock(side_effect=[
            ruling("ruling one", "proof one"),
            ruling("ruling two", "proof two"),
        ])
        with self.assertRaisesRegex(ValueError, "repeated or unresolved blocker"):
            self.run_assignment(make_item(), deliver, consult)
        self.assertEqual(consult.call_count, 2)

    def test_distinct_blocker_loop_is_bounded(self):
        deliver = Mock(side_effect=[
            event("new_interaction", "question one?", "evidence one"),
            event("new_competing", "question two?", "evidence two"),
            event("contradiction", "question three?", "evidence three"),
            event("new_interaction", "question four?", "evidence four"),
            "unexpected delivery",
        ])
        consult = Mock(side_effect=[ruling(f"decision {i}", f"proof {i}") for i in range(4)])
        with self.assertRaisesRegex(ValueError, "repeated or unresolved blocker"):
            self.run_assignment(make_item(), deliver, consult)
        self.assertEqual(consult.call_count, 3)

    def test_new_evidence_reopens_the_same_settled_question(self):
        question = "which format?"
        deliver = Mock(side_effect=[
            event("new_competing", question, "two formats"),
            event("contradiction", question, "reader rejects first"),
            "delivered",
        ])
        consult = Mock(side_effect=[
            ruling("use first", "approved dependency"),
            ruling("use second", "reader compatibility"),
        ])
        self.assertEqual(self.run_assignment(make_item(), deliver, consult), "delivered")
        self.assertEqual((deliver.call_count, consult.call_count), (3, 2))
        prior, blocker, tier = consult.call_args.args
        self.assertEqual(prior["decisions"], ["seed decision", "use first"])
        self.assertEqual(blocker["evidence"], "reader rejects first")
        self.assertIsNone(tier)
        resumed = deliver.call_args.args[0]
        self.assertEqual(resumed["decisions"], ["seed decision", "use first", "use second"])
        self.assertEqual(resumed["evidence"], [
            "seed evidence", "two formats", "approved dependency",
            "reader rejects first", "reader compatibility",
        ])

    def test_relabeling_the_same_evidence_does_not_reopen_a_question(self):
        deliver = Mock(side_effect=[
            event("new_competing", "which format?", "two formats"),
            event("contradiction", " Which   Format? ", "two formats"),
            "unexpected delivery",
        ])
        consult = Mock(return_value=ruling())
        with self.assertRaisesRegex(ValueError, "repeated or unresolved blocker"):
            self.run_assignment(make_item(), deliver, consult)
        consult.assert_called_once()

    def test_contradiction_consults_without_tier(self):
        deliver = Mock(side_effect=[event("contradiction", "conflict?"), "resolved"])
        consult = Mock(return_value=ruling())
        self.assertEqual(self.run_assignment(make_item(), deliver, consult), "resolved")
        self.assertIsNone(arg(consult.call_args, 2, "tier"))

    def test_non_blocker_event_kinds_are_rejected(self):
        for kind in ("resolution", "stale", "unrelated"):
            with self.subTest(kind=kind):
                payload = event(kind, "not a worker blocker?")
                consult = Mock()
                with self.assertRaisesRegex(ValueError, "invalid blocker kind"):
                    self.run_assignment(make_item(), Mock(return_value=payload), consult)
                consult.assert_not_called()

    def test_routine_blockers_keep_recorded_tiers_and_evidence(self):
        deliver = Mock(side_effect=[
            event("scope_change", "what scope changed?", "scope narrowed"),
            event("worker_blocker", "which local step?", "helper missing"),
            event("dependency_resolved", "is dependency ready?", "dependency present"),
            "final report",
        ])
        consult = Mock(side_effect=[
            ruling("narrow scope", "scope note"),
            ruling("use helper", "helper available"),
            ruling("verify dependency", "dependency checked"),
        ])
        result = self.run_assignment(make_item(), deliver, consult)
        self.assertEqual(result, "final report")
        self.assertEqual((deliver.call_count, consult.call_count), (4, 3))
        self.assertEqual(
            [arg(call, 2, "tier") for call in consult.call_args_list],
            ["MEDIUM", "MEDIUM", "SIMPLE"],
        )
        resumed = arg(deliver.call_args_list[3], 0, "item")
        self.assertEqual(
            resumed["decisions"],
            ["seed decision", "narrow scope", "use helper", "verify dependency"],
        )
        self.assertEqual(
            resumed["evidence"],
            [
                "seed evidence", "scope narrowed", "scope note",
                "helper missing", "helper available",
                "dependency present", "dependency checked",
            ],
        )

    def test_resolution_preserves_original_inputs(self):
        original = make_item()
        before, plan_before, approved_before = deepcopy(original), deepcopy(PLAN), set(APPROVED)
        deliver = Mock(side_effect=[event("new_interaction", "why?"), "done"])
        consult = Mock(return_value=ruling())
        self.run_assignment(original, deliver, consult)
        self.assertEqual((original, PLAN, APPROVED), (before, plan_before, approved_before))
        self.assertIsNot(arg(deliver.call_args_list[1], 0, "item"), original)

    def test_failures_raise_value_error(self):
        question = event("new_interaction", "same?")
        deliver = Mock(side_effect=[question, question, "done"])
        consult = Mock(return_value=ruling())
        with self.assertRaises(ValueError):
            self.run_assignment(make_item(), deliver, consult)
        consult.assert_called_once()
        payload = json.dumps({"planning_event": {"kind": "unknown", "question": "why?", "evidence": "x"}})
        consult = Mock()
        with self.assertRaises(ValueError):
            self.run_assignment(make_item(), Mock(return_value=payload), consult)
        consult.assert_not_called()
        deliver = Mock(return_value=event("new_interaction", "why?"))
        consult = Mock(return_value=ruling(decision=""))
        with self.assertRaises(ValueError):
            self.run_assignment(make_item(), deliver, consult)
        deliver, consult = Mock(return_value="done"), Mock()
        with self.assertRaises(ValueError):
            self.run_assignment(make_item(depends_on=["missing"]), deliver, consult)
        consult.assert_not_called()

    def test_scoped_brief_accepts_review_and_denies_out_of_scope_or_malformed(self):
        review_plan = [{"id": "task", "reads": ["src.py"], "writes": [], "depends_on": []}]
        deliver, consult = Mock(return_value="reviewed"), Mock()
        result = self.run_assignment(
            make_item(reads=["src.py"], writes=[]), deliver, consult,
            plan=review_plan, approved={"src.py"},
        )
        self.assertEqual(result, "reviewed")

        deliver, consult = Mock(), Mock()
        for bad in (
            make_item(writes=["outside.py"]),
            make_item(reads=["outside.py"], writes=[]),
            make_item(objective=""),
            make_item(decisions=None),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_assignment(bad, deliver, consult)
        deliver.assert_not_called()
        consult.assert_not_called()

    def test_dependent_work_stays_serialized_with_scoped_permissions(self):
        import dispatch

        base = make_item(id="base", reads=[], writes=["one.txt"])
        child = make_item(id="child", reads=[], writes=["two.txt"], depends_on=["base"])
        plan = [base, child]
        approved = {"one.txt", "two.txt"}
        delivered = []

        def deliver(project, item, gateway_alias, approved_paths):
            delivered.append(item["id"])
            return "done"

        with patch.object(dispatch, "_deliver", side_effect=deliver), \
                patch.object(dispatch, "_accept", return_value=None):
            accepted = dispatch._dispatch(Path("."), plan, approved, None, None)
        self.assertEqual(accepted, {"base", "child"})
        self.assertEqual(delivered, ["base", "child"])

        delivered.clear()
        with patch.object(dispatch, "_deliver", side_effect=deliver):
            with self.assertRaisesRegex(ValueError, "delivery must match a ready assignment"):
                dispatch._execute(Path("."), child, plan, approved, set(), None)
            self.assertEqual(delivered, [])

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            (project / "two.txt").write_text("in scope\n")
            with patch.object(dispatch, "_run", return_value="done") as run, \
                    patch.object(dispatch, "_choose", return_value=None):
                self.assertEqual(
                    dispatch._deliver(project, child, "auto", approved), "done",
                )
        config = run.call_args.args[3]
        permissions = config["agents"][dispatch.DELIVERY]["permissions"]
        self.assertIn(dict(action="edit", resource="two.txt", effect="allow"), permissions)
        self.assertNotIn(dict(action="edit", resource="one.txt", effect="allow"), permissions)
        self.assertFalse(any(rule["action"] == "shell" for rule in permissions))
