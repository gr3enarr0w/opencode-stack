"""Test reviewed Strands labels without reading a production log or review store."""

import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


module_path = Path(__file__).resolve().parent / "plugins/engram-memory/decision_feedback.py"
spec = importlib.util.spec_from_file_location("decision_feedback", module_path)
feedback = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feedback)


class DecisionFeedbackTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.usage = self.root / "usage.jsonl"
        self.task = "aa071d39-3892-4286-9d8a-5afe46765247"
        self.input = {"root": str(self.root), "task": self.task, "task_class": "debug"}

    def prepare(self, kind, **fields):
        return feedback.run({**self.input, "kind": kind, "operation": "prepare", **fields}, self.state, self.usage)

    def commit(self, plan, kind, review, **fields):
        return feedback.run({**self.input, "kind": kind, "operation": "commit", "review": review,
                             "receipt": plan["receipt"], **fields}, self.state, self.usage)

    def test_route_uses_actual_deployment_and_only_exports_an_explicit_label(self):
        rows = [
            {"task": self.task, "kind": "primary", "status": "succeeded", "deployment": "gemini-4-neon",
             "classified_tier": "REASONING", "reasoning_effort": "xhigh", "prompt": "not exported"},
            {"task": self.task, "kind": "primary", "status": "succeeded", "deployment": "auto"},
            {"task": self.task, "kind": "helper", "status": "succeeded", "deployment": "enmaas-muse-spark-open-xhigh"},
            {"task": self.task, "kind": "primary", "status": "error", "deployment": "claude-haiku-5-5"},
        ]
        self.usage.write_text("".join(json.dumps(row) + "\n" for row in rows))
        plan = self.prepare("route")
        self.assertEqual(plan["observation"]["choice"], "gemini-4-neon")
        self.assertEqual(list(feedback.iter_reviewed(self.state)), [])
        self.assertFalse(self.state.exists())
        self.assertEqual(self.commit(plan, "route", "approve")["status"], "recorded")
        self.assertEqual(self.commit(plan, "route", "reject")["status"], "already_reviewed")
        row, = feedback.iter_reviewed(self.state)
        self.assertEqual(row["review"], "approve")
        self.assertEqual(row["effort"], "xhigh")
        self.assertNotIn(self.task, json.dumps(row))
        self.assertNotIn("prompt", row)

    def test_reviewed_tool_and_skill_share_no_arguments(self):
        for kind, fields, review in (
            ("tool", {"choice": "litellm_tools_mcp_tool_call", "outcome": "succeeded"}, "reject"),
            ("skill", {"choice": "docker-expert", "outcome": "succeeded"}, "defer"),
        ):
            plan = self.prepare(kind, **fields)
            with self.assertRaises(ValueError):
                self.commit(plan, kind, "dismissed", **fields)
            self.commit(plan, kind, review, **fields, raw_input="never exported")
        rows = list(feedback.iter_reviewed(self.state))
        self.assertEqual([row["review"] for row in rows], ["reject", "defer"])
        self.assertNotIn("raw_input", json.dumps(rows))

    def test_rejects_unrecognized_choices_and_pending_route(self):
        self.assertEqual(self.prepare("route"), {"status": "unavailable"})
        with self.assertRaises(ValueError):
            self.prepare("tool", choice="malicious extra text", outcome="succeeded")


if __name__ == "__main__":
    unittest.main()
