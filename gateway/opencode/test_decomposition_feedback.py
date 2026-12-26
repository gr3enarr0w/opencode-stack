"""Regressions for direct/split decomposition, compact briefs and ready waves."""

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dispatch


def item(ident, reads=(), writes=(), depends_on=(), **changes):
    entry = {
        "id": ident,
        "objective": f"finish {ident}",
        "decisions": ["keep contract"],
        "evidence": ["prior state"],
        "criteria": ["verified outcome"],
        "reads": list(reads),
        "writes": list(writes),
        "depends_on": list(depends_on),
        "prerequisites": ["approved scope"],
        "expected_result": f"{ident} verified",
    }
    entry.update(changes)
    return entry


class DecompositionFeedbackTests(unittest.TestCase):
    def test_one_exact_edit_is_direct_with_a_compact_brief(self):
        plan = [item("edit", reads=["src.py"], writes=["out.py"])]
        decision = dispatch._decomposition(plan, {"src.py", "out.py"})
        self.assertEqual(decision["mode"], "direct")
        self.assertEqual(decision["waves"], (("edit",),))
        self.assertEqual(len(decision["briefs"]), 1)
        brief = decision["briefs"][0]
        self.assertEqual(set(brief), {
            "objective", "paths", "decisions", "evidence", "prerequisites", "expected_result",
        })
        self.assertEqual(brief["paths"], ["src.py", "out.py"])
        self.assertEqual(brief["decisions"], ["keep contract"])
        self.assertEqual(brief["evidence"], ["prior state"])
        self.assertEqual(brief["prerequisites"], ["approved scope"])
        self.assertEqual(brief["expected_result"], "edit verified")

    def test_independent_children_share_the_first_wave(self):
        plan = [
            item("left", writes=["left.py"]),
            item("right", writes=["right.py"]),
        ]
        decision = dispatch._decomposition(plan, {"left.py", "right.py"})
        self.assertEqual(decision["mode"], "split")
        self.assertEqual(decision["waves"], (("left", "right"),))

    def test_dependent_check_waits_and_conflicting_edits_serialize(self):
        dependent = dispatch._decomposition([
            item("edit", writes=["src.py"]),
            item("check", reads=["src.py"], depends_on=["edit"]),
        ], {"src.py"})
        self.assertEqual(dependent["waves"], (("edit",), ("check",)))
        conflicting = dispatch._decomposition([
            item("first", writes=["shared.py"]),
            item("second", writes=["shared.py"]),
        ], {"shared.py"})
        self.assertEqual(conflicting["waves"], (("first",), ("second",)))

    def test_plan_rejects_out_of_scope_dependency_cycle_and_malformed_brief(self):
        approved = {"src.py", "out.py"}
        invalid = [
            [item("x", writes=["secret.py"])],
            [item("x", writes=["out.py"], depends_on=["missing"])],
            [item("a", writes=["src.py"], depends_on=["b"]),
             item("b", writes=["out.py"], depends_on=["a"])],
            [item("x", writes=["out.py"], objective="")],
            [item("x", writes=["out.py"], decisions=[""])],
        ]
        for plan in invalid:
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                dispatch._decomposition(plan, approved)

    def test_plan_integrates_brief_validation_and_clarification(self):
        approved = {"src.py", "out.py"}
        raw = json.dumps({"assignments": [item("edit", reads=["src.py"], writes=["out.py"])]})
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(dispatch, "_run", return_value=raw):
            entries = dispatch._plan(Path(tmp), "change out.py", approved)
        self.assertEqual(entries[0]["id"], "edit")
        self.assertEqual(dispatch._decomposition(entries, approved)["mode"], "direct")

        clarification = item("edit", writes=["out.py"], needs_clarification=True)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(dispatch, "_run", return_value=json.dumps({"assignments": [clarification]})):
            with self.assertRaisesRegex(ValueError, "clarification"):
                dispatch._plan(Path(tmp), "change it", approved)

    def test_dispatch_runs_independent_wave_together_and_serializes_dependents(self):
        independent = [
            item("left", writes=["left.py"]),
            item("right", writes=["right.py"]),
        ]
        approved = {"left.py", "right.py"}
        barrier = threading.Barrier(2)

        def execute(project, entry, plan, approved_paths, accepted, alias):
            barrier.wait(timeout=2)
            return entry, "raw"

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(dispatch, "_execute", side_effect=execute), \
                patch.object(dispatch, "_accept"), \
                patch.object(dispatch, "_startup_preflight") as preflight:
            accepted = dispatch._dispatch(Path(tmp), independent, approved, None, lambda *a: "ok")
        self.assertEqual(accepted, {"left", "right"})
        preflight.assert_called_once()

        calls = []
        dependent = [
            item("edit", writes=["left.py"]),
            item("check", reads=["left.py"], depends_on=["edit"]),
        ]

        def ordered(project, entry, plan, approved_paths, accepted, alias):
            calls.append(entry["id"])
            return entry, "raw"

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(dispatch, "_execute", side_effect=ordered), \
                patch.object(dispatch, "_accept"), \
                patch.object(dispatch, "_startup_preflight") as preflight:
            accepted = dispatch._dispatch(Path(tmp), dependent, {"left.py"}, None, lambda *a: "ok")
        self.assertEqual(accepted, {"edit", "check"})
        self.assertEqual(calls, ["edit", "check"])
        preflight.assert_not_called()


if __name__ == "__main__":
    unittest.main()
