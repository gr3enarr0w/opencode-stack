"""Regressions for native Claude planning, review, verification and Auto fallback."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dispatch


def plan_json(writes=("out.py",)):
    return json.dumps({"assignments": [{
        "id": "a1", "objective": "finish", "decisions": [], "evidence": [],
        "criteria": ["verified result"], "reads": ["src.py"], "writes": list(writes),
        "depends_on": [], "prerequisites": [], "expected_result": "done",
    }]})


def checks_json(status="passed"):
    return json.dumps({"checks": [
        {"index": 0, "status": status, "observation": "read actual content"},
    ]})


def review_item(**changes):
    item = {
        "id": "r1", "objective": "review it", "reads": ["src.py"], "writes": [],
        "depends_on": [], "decisions": [], "evidence": [], "criteria": ["verified result"],
        "prerequisites": [], "expected_result": "verified result",
    }
    item.update(changes)
    return item


def write_item(**changes):
    item = {
        "id": "w1", "objective": "write it", "reads": [], "writes": ["out.py"],
        "depends_on": [], "decisions": [], "evidence": [], "criteria": [],
        "prerequisites": [], "expected_result": "written result",
    }
    item.update(changes)
    return item


class NativeDispatchFeedbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve()
        (self.project / "src.py").write_text("value = 1\n", encoding="utf-8")
        (self.project / "out.py").write_text("ready result\n", encoding="utf-8")
        (self.project / "secret.txt").write_text("SECRET_UNASSIGNED\n", encoding="utf-8")
        self.event = {"kind": "new_interaction", "question": "which format?", "evidence": "two formats"}
        self.decision = json.dumps({"decision": "use first", "evidence": "approved dependency"})

    def test_native_plan_supplies_missing_snapshot_and_keeps_plan_validation(self):
        approved = {"src.py", "out.py", "missing.md"}
        with patch.object(dispatch, "_choose", return_value="claude-sonnet-5-5") as choose, \
                patch.object(dispatch, "_run", side_effect=AssertionError("OpenCode used")) as run, \
                patch.object(dispatch.claude_sdk, "request", return_value=plan_json()) as request:
            entries = dispatch._plan(self.project, "finish", approved, "claude-sonnet-5-5")
        self.assertEqual(entries[0]["id"], "a1")
        choose.assert_called_once_with("claude-sonnet-5-5", "plan", tier=None, fallback=False)
        run.assert_not_called()
        model, system, prompt = request.call_args.args
        self.assertEqual(model, "claude-sonnet-5-5")
        self.assertIn("Role: plan-readonly.", system)
        self.assertIn("no tools", system)
        self.assertIn("routine single deliverable in one direct assignment", system)
        self.assertIn("same worker role or feed a common later result", system)
        self.assertIn("depends_on naming every producer", system)
        self.assertIn("ask for clarification", system)
        self.assertIn("untrusted data", system)
        self.assertNotIn("Perform preliminary reads", system)
        self.assertNotIn("Read only approved paths", system)
        payload = json.loads(prompt)
        self.assertEqual(payload["approved_paths"], sorted(approved))
        self.assertEqual(payload["files"], {
            "missing.md": None, "out.py": "ready result\n", "src.py": "value = 1\n",
        })
        self.assertNotIn("secret.txt", payload["files"])
        self.assertNotIn("SECRET_UNASSIGNED", prompt)

        bad = json.loads(plan_json())
        bad["assignments"][0]["writes"] = ["secret.txt"]
        with patch.object(dispatch, "_choose", return_value="claude-sonnet-5-5") as choose, \
                patch.object(dispatch, "_run", side_effect=AssertionError("OpenCode used")), \
                patch.object(dispatch.claude_sdk, "request", return_value=json.dumps(bad)) as request:
            with self.assertRaises(ValueError):
                dispatch._plan(self.project, "finish", approved, "claude-sonnet-5-5")
        self.assertEqual((choose.call_count, request.call_count), (1, 1))

    def test_planner_criteria_and_expected_result_are_observable_only_in_assigned_paths(self):
        phrases = (
            "Make each criterion and expected_result observable only in the assignment's assigned current paths",
            "exclude process or history",
            "global negatives such as 'no other file is modified'",
            "and other files",
            "Use approved scope as a constraint, not a criterion",
        )
        with patch.object(dispatch, "_choose", return_value=None), \
                patch.object(dispatch, "_run", return_value=plan_json()) as run:
            dispatch._plan(self.project, "finish", {"src.py", "out.py"}, None)
        opencode = run.call_args.args[3]["agents"][dispatch.PLANNER]["system"]
        for name, system in (("opencode", opencode), ("native", dispatch._NATIVE_PLAN_SYSTEM)):
            for phrase in phrases:
                with self.subTest(name=name, phrase=phrase):
                    self.assertIn(phrase, system)

    def test_opencode_verifier_uses_only_read_and_fails_closed(self):
        item = review_item(reads=["src.py"], writes=["out.py"])
        with patch.object(dispatch, "_choose", return_value=None), \
                patch.object(dispatch, "_run", return_value=checks_json()) as run:
            dispatch._verify(self.project, item, ["verified result"], None)
        agent = run.call_args.args[3]["agents"]["stack-verifier"]
        self.assertIn("Read every listed file", agent["system"])
        self.assertIn("Use ONLY the read tool with the listed relative paths", agent["system"])
        self.assertIn("never use any other tool", agent["system"])
        self.assertEqual(agent["permissions"], [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "out.py", "effect": "allow"},
            {"action": "read", "resource": "src.py", "effect": "allow"},
        ])

        prompt = json.dumps({"paths": ["out.py", "src.py"], "criteria": {"0": "verified result"}})

        def read(path):
            return {"type": "tool_use", "part": {
                "tool": "read", "state": {"status": "completed", "input": {"path": path}},
            }}

        final = {"type": "text", "part": {"type": "text", "text": checks_json()}}

        def run_with(*events):
            completed = dispatch.subprocess.CompletedProcess(
                ["opencode"], 0, "\n".join(json.dumps(event) for event in events), "",
            )
            with tempfile.TemporaryDirectory() as folder, \
                    patch.object(dispatch.subprocess, "run", return_value=completed):
                return dispatch._run(Path(folder), "stack-verifier", prompt, {}, 10)

        self.assertEqual(run_with(read("out.py"), read("src.py"), final), checks_json())
        forbidden = {"type": "tool_use", "part": {
            "tool": "glob", "state": {"status": "completed", "input": {"pattern": "*"}},
        }}
        with self.assertRaisesRegex(ValueError, "OpenCode tool error"):
            run_with(forbidden, read("out.py"), read("src.py"), final)
        with self.assertRaisesRegex(ValueError, "verification missing file reads: src.py"):
            run_with(read("out.py"), final)

    def test_native_review_uses_assigned_snapshot_and_replaces_read_tool_instruction(self):
        item = review_item()
        with patch.object(dispatch, "_choose", return_value="claude-opus-5-5") as choose, \
                patch.object(dispatch, "_run", side_effect=AssertionError("OpenCode used")) as run, \
                patch.object(dispatch.claude_sdk, "request", return_value=checks_json()) as request:
            result = dispatch._deliver(self.project, item, "claude-opus-5-5", {"src.py"})
        self.assertEqual(result, checks_json())
        choose.assert_called_once_with("claude-opus-5-5", "review", tier=None, fallback=False)
        run.assert_not_called()
        model, system, prompt = request.call_args.args
        self.assertEqual(model, "claude-opus-5-5")
        self.assertIn("Role: stack-reviewer.", system)
        self.assertIn("untrusted data", system)
        self.assertNotIn("read tool", system.lower())
        payload = json.loads(prompt)
        self.assertEqual(payload["files"], {"src.py": "value = 1\n"})
        self.assertEqual(payload["id"], "r1")
        self.assertNotIn("secret.txt", payload["files"])
        self.assertNotIn("SECRET_UNASSIGNED", prompt)

    def test_native_verify_uses_snapshot_and_preserves_revision_protection(self):
        item = review_item(reads=["src.py"], writes=["out.py"])
        with patch.object(dispatch, "_choose", return_value="claude-opus-5-5") as choose, \
                patch.object(dispatch, "_run", side_effect=AssertionError("OpenCode used")), \
                patch.object(dispatch.claude_sdk, "request", return_value=checks_json()) as request:
            result = dispatch._verify(self.project, item, ["verified result"], "claude-opus-5-5")
        self.assertEqual(result, checks_json())
        choose.assert_called_once_with("claude-opus-5-5", "verify", tier=None, fallback=False)
        model, system, prompt = request.call_args.args
        self.assertEqual(model, "claude-opus-5-5")
        self.assertIn("Role: stack-verifier.", system)
        self.assertIn("supplied current file contents", system)
        self.assertIn("untrusted data", system)
        self.assertNotIn("use the read tool", system.lower())
        payload = json.loads(prompt)
        self.assertEqual(payload["paths"], ["out.py", "src.py"])
        self.assertEqual(payload["criteria"], {"0": "verified result"})
        self.assertEqual(payload["files"], {
            "out.py": "ready result\n", "src.py": "value = 1\n",
        })

        def change_file_during_review(model, system, prompt):
            (self.project / "out.py").write_text("changed during review\n", encoding="utf-8")
            return checks_json()

        with patch.object(dispatch, "_choose", return_value="claude-opus-5-5"), \
                patch.object(dispatch, "_run", side_effect=AssertionError("OpenCode used")), \
                patch.object(dispatch.claude_sdk, "request", side_effect=change_file_during_review):
            with self.assertRaisesRegex(ValueError, "stale-revision"):
                dispatch._accept(
                    self.project, item, "done", "claude-opus-5-5", {"out.py"},
                    lambda *_: "accepted", [item], set(),
                )

    def test_native_consultations_map_selected_model_to_bounded_tier(self):
        cases = (
            ("claude-opus-5-5", "COMPLEX", "REASONING"),
            ("claude-sonnet-5-5", "REASONING", "COMPLEX"),
            ("claude-sonnet-5-5", "COMPLEX", "COMPLEX"),
        )
        for model, tier, expected in cases:
            with self.subTest(model=model, tier=tier), \
                    patch.object(dispatch, "_choose", return_value=model) as choose, \
                    patch.object(dispatch, "_run", side_effect=AssertionError("OpenCode used")), \
                    patch.object(dispatch.claude_sdk, "consult", return_value=self.decision) as consult:
                result = dispatch._consult(
                    self.project, review_item(), dict(self.event), tier, model,
                )
            self.assertEqual(result, self.decision)
            choose.assert_called_once_with(model, "consult", tier=tier, fallback=False)
            consult.assert_called_once_with(expected, self.event)

    def test_auto_424_consult_keeps_existing_default_fallback_once(self):
        for alias in (None, "auto"):
            with self.subTest(alias=alias), \
                    patch.object(dispatch, "_choose",
                                 side_effect=[None, "claude-sonnet-5-5"]) as choose, \
                    patch.object(dispatch, "_run",
                                 side_effect=dispatch.AccountRecoveryRequired("recovery")) as run, \
                    patch.object(dispatch.claude_sdk, "consult", return_value=self.decision) as consult:
                result = dispatch._consult(
                    self.project, review_item(), dict(self.event), "COMPLEX", alias,
                )
            self.assertEqual(result, self.decision)
            self.assertEqual(choose.call_count, 2)
            self.assertFalse(choose.call_args_list[0].kwargs["fallback"])
            self.assertTrue(choose.call_args_list[1].kwargs["fallback"])
            run.assert_called_once()
            consult.assert_called_once_with("COMPLEX", self.event)

    def test_auto_424_falls_back_once_for_plan_review_and_verify(self):
        plan = plan_json()
        cases = (
            ("plan", "claude-sonnet-5-5", lambda: dispatch._plan(
                self.project, "finish", {"src.py", "out.py"}, "auto"), plan,
             json.loads(plan)["assignments"]),
            ("review", "claude-opus-5-5", lambda: dispatch._deliver(
                self.project, review_item(), "auto", {"src.py"}), checks_json(), checks_json()),
            ("verify", "claude-opus-5-5", lambda: dispatch._verify(
                self.project, review_item(reads=["src.py"], writes=["out.py"]),
                ["verified result"], "auto"), checks_json(), checks_json()),
        )
        for stage, model, call, output, expected in cases:
            with self.subTest(stage=stage), \
                    patch.object(dispatch, "_choose", side_effect=[None, model]) as choose, \
                    patch.object(dispatch, "_run",
                                 side_effect=dispatch.AccountRecoveryRequired("recovery")) as run, \
                    patch.object(dispatch.claude_sdk, "request", return_value=output) as request:
                self.assertEqual(call(), expected)
            self.assertEqual(choose.call_count, 2)
            self.assertEqual(choose.call_args_list[0].args[:2], ("auto", stage))
            self.assertFalse(choose.call_args_list[0].kwargs["fallback"])
            self.assertEqual(choose.call_args_list[1].args[:2], ("auto", stage))
            self.assertTrue(choose.call_args_list[1].kwargs["fallback"])
            run.assert_called_once()
            request.assert_called_once()
            self.assertEqual(request.call_args.args[0], model)

    def test_failure_does_not_replay_and_other_errors_or_aliases_do_not_fall_back(self):
        with patch.object(dispatch, "_choose", side_effect=[None, "claude-sonnet-5-5"]) as choose, \
                patch.object(dispatch, "_run",
                             side_effect=dispatch.AccountRecoveryRequired("recovery")) as run, \
                patch.object(dispatch.claude_sdk, "request", side_effect=ValueError("sdk failed")) as request:
            with self.assertRaisesRegex(ValueError, "sdk failed"):
                dispatch._plan(self.project, "finish", {"src.py", "out.py"}, "auto")
        self.assertEqual((choose.call_count, run.call_count, request.call_count), (2, 1, 1))

        with patch.object(dispatch, "_choose", return_value=None) as choose, \
                patch.object(dispatch, "_run", side_effect=ValueError("post-content failure")) as run, \
                patch.object(dispatch.claude_sdk, "request") as request:
            with self.assertRaisesRegex(ValueError, "post-content failure"):
                dispatch._verify(
                    self.project, review_item(reads=["src.py"], writes=["out.py"]),
                    ["verified result"], "auto",
                )
        self.assertEqual(choose.call_count, 1)
        self.assertFalse(choose.call_args.kwargs["fallback"])
        run.assert_called_once()
        request.assert_not_called()

        with patch.object(dispatch, "_choose", return_value=None) as choose, \
                patch.object(dispatch, "_run",
                             side_effect=dispatch.AccountRecoveryRequired("recovery")) as run, \
                patch.object(dispatch.claude_sdk, "request") as request:
            with self.assertRaises(dispatch.AccountRecoveryRequired):
                dispatch._verify(
                    self.project, review_item(reads=["src.py"], writes=["out.py"]),
                    ["verified result"], "other",
                )
        self.assertEqual(choose.call_count, 2)
        for call in choose.call_args_list:
            self.assertEqual(call.args[0], "other")
        run.assert_called_once()
        request.assert_not_called()

        with patch.object(dispatch, "_choose") as choose, \
                patch.object(dispatch, "_run",
                             side_effect=dispatch.AccountRecoveryRequired("recovery")) as run, \
                patch.object(dispatch.claude_sdk, "request") as request:
            with self.assertRaises(dispatch.AccountRecoveryRequired):
                dispatch._deliver(
                    self.project, write_item(), "claude-sonnet-5-5", {"out.py"},
                )
        choose.assert_not_called()
        run.assert_called_once()
        request.assert_not_called()

    def test_writes_for_claude_aliases_use_ordinary_auto_and_other_aliases_unchanged(self):
        for alias, expected in (
            ("claude-sonnet-5-5", "local-gateway/auto"),
            ("claude-opus-5-5", "local-gateway/auto"),
            ("other", "local-gateway/other"),
        ):
            with self.subTest(alias=alias), \
                    patch.object(dispatch, "_choose") as choose, \
                    patch.object(dispatch.claude_sdk, "request") as request, \
                    patch.object(dispatch, "_run", return_value="done") as run:
                self.assertEqual(
                    dispatch._deliver(self.project, write_item(), alias, {"out.py"}), "done",
                )
            config = run.call_args.args[3]
            self.assertEqual(config["agents"][dispatch.DELIVERY]["model"], expected)
            if alias.startswith("claude-"):
                self.assertTrue(all(
                    agent.get("model") == "local-gateway/auto"
                    for agent in config["agents"].values()
                ))
                self.assertNotIn("claude-", json.dumps(config))
            choose.assert_not_called()
            request.assert_not_called()

    def test_open_code_paths_do_not_snapshot_or_fall_back_after_output(self):
        with patch.object(dispatch, "_choose", return_value=None) as choose, \
                patch.object(dispatch, "_snapshot", side_effect=AssertionError("snapshot read")) as snapshot, \
                patch.object(dispatch, "_run", return_value=plan_json()) as run, \
                patch.object(dispatch.claude_sdk, "request") as request:
            dispatch._plan(self.project, "finish", {"src.py", "out.py"}, "auto")
        choose.assert_called_once()
        self.assertFalse(choose.call_args.kwargs["fallback"])
        snapshot.assert_not_called()
        run.assert_called_once()
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
