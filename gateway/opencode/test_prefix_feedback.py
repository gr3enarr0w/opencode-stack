import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dispatch


class PrefixFeedbackTests(unittest.TestCase):
    def test_plan_stable_prefix_and_scope(self):
        approved = {"z.txt", "a.txt", "nested/\u00e9.txt"}
        objectives = ("fix alpha", "refine beta")
        prompts = []
        configs = []

        def fake_run(project, agent, prompt, config, timeout):
            prompts.append(prompt)
            configs.append(config)
            return json.dumps({"assignments": [{
                "id": "a1", "objective": "first", "decisions": [], "evidence": [],
                "criteria": [], "reads": [], "writes": ["a.txt"], "depends_on": [],
                "prerequisites": [], "expected_result": "done",
            }]})

        with tempfile.TemporaryDirectory() as tmp, patch.object(dispatch, "_run", side_effect=fake_run):
            for objective in objectives:
                dispatch._plan(Path(tmp), objective, approved)

        first, second = prompts

        def old_order(prompt):
            payload = json.loads(prompt)
            return json.dumps({
                "role": payload["role"],
                "request": payload["request"],
                "approved_paths": payload["approved_paths"],
                "response_format": payload["response_format"],
            })

        def prefix_bytes(left, right):
            left, right = left.encode(), right.encode()
            return next((i for i, (a, b) in enumerate(zip(left, right)) if a != b),
                        min(len(left), len(right)))

        self.assertGreater(prefix_bytes(first, second),
                           prefix_bytes(old_order(first), old_order(second)))
        self.assertNotEqual(first, second)
        self.assertIn(objectives[0], first)
        self.assertNotIn(objectives[1], first)
        self.assertIn(objectives[1], second)
        self.assertNotIn(objectives[0], second)
        for prompt, objective, config in zip(prompts, objectives, configs):
            payload = json.loads(prompt)
            self.assertEqual(list(payload), ["role", "response_format", "approved_paths", "request"])
            self.assertEqual(payload["role"], dispatch.PLANNER)
            self.assertEqual(payload["request"], objective)
            self.assertEqual(payload["approved_paths"], sorted(approved))
            planner = config["agents"][dispatch.PLANNER]
            self.assertEqual(config["default_agent"], dispatch.PLANNER)
            self.assertEqual(planner["permissions"], [
                {"action": "*", "resource": "*", "effect": "deny"},
                *[{"action": "read", "resource": path, "effect": "allow"}
                  for path in sorted(approved)],
            ])

    def test_assignment_prompt_stable_for_reordered_input(self):
        item = {
            "objective": "\u4fee\u6b63\u503c",
            "id": "a1",
            "writes": ["b.txt", "a.txt"],
            "reads": ["\u00e9.txt"],
            "criteria": ["\u4fdd\u7559\u987a\u5e8f", "second"],
            "evidence": [{"note": "\u00e9", "items": [3, 1, 2]}],
            "decisions": ["\u03b1", "\u03b2"],
            "depends_on": ["a0", "a1"],
            "prerequisites": ["\u00e9"],
            "expected_result": "\u5b8c\u6210",
        }
        reordered = dict(reversed(list(item.items())))
        first = dispatch._assignment_prompt(item)
        second = dispatch._assignment_prompt(reordered)
        self.assertEqual(first, second)
        parsed = json.loads(first)
        self.assertEqual(list(parsed), [
            "reads", "writes", "criteria", "decisions", "depends_on", "evidence",
            "expected_result", "id", "objective", "prerequisites",
        ])
        self.assertEqual(parsed, item)
        self.assertEqual(parsed["writes"], ["b.txt", "a.txt"])
        self.assertEqual(parsed["evidence"], [{"note": "\u00e9", "items": [3, 1, 2]}])


if __name__ == "__main__":
    unittest.main()
