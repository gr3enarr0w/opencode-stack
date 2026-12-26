"""Dedicated regressions for scoped planner-to-worker handoff boundaries."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import assignment_classifier
import dispatch
from planning_dispatch import TierHint


class DispatchHandoffFeedbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve()
        (self.project / "source.txt").write_text("source body\n", encoding="utf-8")
        (self.project / "one.txt").write_text("seed body\n", encoding="utf-8")
        (self.project / "sibling.txt").write_text("sibling body\n", encoding="utf-8")
        self.approved = {"source.txt", "one.txt", "sibling.txt"}
        self.plan = [
            {"id": "a1", "reads": ["source.txt"], "writes": ["one.txt"], "depends_on": []},
            {"id": "a2", "reads": [], "writes": ["sibling.txt"], "depends_on": []},
        ]
        self.item = {
            "id": "a1",
            "objective": "deliver one.txt",
            "reads": ["source.txt"],
            "writes": ["one.txt"],
            "depends_on": [],
            "decisions": ["seed decision"],
            "evidence": ["seed evidence"],
            "criteria": ["one.txt exists", "one.txt contains delivered"],
            "prerequisites": ["source.txt is readable"],
            "expected_result": "one.txt contains delivered value",
        }

    def test_escalations_return_to_fresh_scoped_workers_and_feed_resolved_acceptance(self):
        event_one = {
            "kind": "new_interaction",
            "question": "which interaction?",
            "evidence": "interaction failed",
        }
        event_two = {
            "kind": "new_competing",
            "question": "which format?",
            "evidence": "two formats",
        }
        ruling_one = {"decision": "use first", "evidence": "approved dependency"}
        ruling_two = {"decision": "use second", "evidence": "tradeoff resolved"}
        responses = iter([
            json.dumps({"planning_event": event_one}),
            json.dumps(ruling_one),
            json.dumps({"planning_event": event_two}),
            json.dumps(ruling_two),
            "delivered one.txt",
        ])
        calls = []

        def run(project, agent, prompt, config, timeout):
            self.assertIs(project, self.project)
            calls.append((agent, prompt, config, timeout))
            return next(responses)

        original_item = deepcopy(self.item)
        original_plan = deepcopy(self.plan)
        accepted = set()
        with patch.object(dispatch, "_run", side_effect=run), \
                patch.object(dispatch, "_choose", return_value=None) as choose:
            resolved, raw = dispatch._execute(
                self.project, self.item, self.plan, self.approved, accepted, "auto",
            )

        self.assertEqual(
            [call[0] for call in calls],
            [
                dispatch.DELIVERY,
                dispatch.PLANNER,
                dispatch.DELIVERY,
                dispatch.PLANNER,
                dispatch.DELIVERY,
            ],
        )
        self.assertEqual([call[3] for call in calls], [900, 600, 900, 600, 900])
        self.assertEqual(choose.call_count, 2)
        for call, tier in zip(choose.call_args_list, (TierHint.COMPLEX, TierHint.REASONING)):
            self.assertEqual(call.args, ("auto", "consult"))
            self.assertEqual(call.kwargs, {"tier": tier, "fallback": False})

        first_worker = deepcopy(self.item)
        after_one = deepcopy(self.item)
        after_one["decisions"].append(ruling_one["decision"])
        after_one["evidence"].extend((event_one["evidence"], ruling_one["evidence"]))
        after_two = deepcopy(after_one)
        after_two["decisions"].append(ruling_two["decision"])
        after_two["evidence"].extend((event_two["evidence"], ruling_two["evidence"]))

        for index, expected in zip((0, 2, 4), (first_worker, after_one, after_two)):
            agent, prompt, config, _ = calls[index]
            self.assertEqual(agent, dispatch.DELIVERY)
            self.assertEqual(json.loads(prompt), expected)
            self.assertEqual(
                list(json.loads(prompt)),
                [
                    "reads", "writes", "criteria", "decisions", "depends_on",
                    "evidence", "expected_result", "id", "objective", "prerequisites",
                ],
            )
            self.assertNotIn("which interaction?", prompt)
            self.assertNotIn("which format?", prompt)
            self.assertEqual(config["default_agent"], dispatch.DELIVERY)
            worker = config["agents"][dispatch.DELIVERY]
            self.assertEqual(worker["mode"], "primary")
            self.assertEqual(worker["model"], "local-gateway/auto")
            self.assertIn("planning_event", worker["system"])
            self.assertIn("unresolved interaction", worker["system"])
            self.assertEqual(worker["permissions"], [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "one.txt", "effect": "allow"},
                {"action": "read", "resource": "source.txt", "effect": "allow"},
                {"action": "edit", "resource": "one.txt", "effect": "allow"},
            ])
            self.assertNotIn(
                {"action": "read", "resource": "sibling.txt", "effect": "allow"},
                worker["permissions"],
            )
            self.assertNotIn(
                {"action": "edit", "resource": "sibling.txt", "effect": "allow"},
                worker["permissions"],
            )
            self.assertFalse(any(
                rule["effect"] == "allow" and rule["action"] in ("shell", "subagent")
                for rule in worker["permissions"]
            ))

        for index, event, prior, role in (
            (1, event_one, ["seed decision"],
             "Investigate the unresolved interaction across components."),
            (3, event_two, ["seed decision", "use first"],
             "Resolve the design tradeoff between competing requirements."),
        ):
            agent, prompt, config, _ = calls[index]
            self.assertEqual(agent, dispatch.PLANNER)
            self.assertEqual(config["default_agent"], dispatch.PLANNER)
            planner = config["agents"][dispatch.PLANNER]
            self.assertEqual(planner["mode"], "primary")
            self.assertEqual(planner["model"], "local-gateway/auto")
            self.assertEqual(planner["permissions"], [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "one.txt", "effect": "allow"},
                {"action": "read", "resource": "source.txt", "effect": "allow"},
            ])
            self.assertEqual(json.loads(prompt), {
                "request": role,
                "blocker": event,
                "assignment": "a1",
                "objective": "deliver one.txt",
                "prior": prior,
                "paths": ["one.txt", "source.txt"],
            })

        self.assertEqual(raw, "delivered one.txt")
        self.assertEqual(resolved["id"], "a1")
        self.assertEqual(resolved["objective"], "deliver one.txt")
        self.assertEqual(resolved["reads"], ["source.txt"])
        self.assertEqual(resolved["writes"], ["one.txt"])
        self.assertEqual(resolved["depends_on"], [])
        self.assertEqual(resolved["prerequisites"], ["source.txt is readable"])
        self.assertEqual(
            resolved["criteria"], ["one.txt exists", "one.txt contains delivered"],
        )
        self.assertEqual(resolved["expected_result"], "one.txt contains delivered value")
        self.assertEqual(
            resolved["decisions"], ["seed decision", "use first", "use second"],
        )
        self.assertEqual(resolved["evidence"], [
            "seed evidence", "interaction failed", "approved dependency",
            "two formats", "tradeoff resolved",
        ])
        self.assertIsNot(resolved, self.item)
        self.assertEqual(self.item, original_item)
        self.assertEqual(self.plan, original_plan)
        self.assertEqual(self.approved, {"source.txt", "one.txt", "sibling.txt"})
        self.assertEqual(accepted, set())
        self.assertEqual(
            (self.project / "sibling.txt").read_text(encoding="utf-8"),
            "sibling body\n",
        )
        self.assertEqual(
            self.project.joinpath("one.txt").read_text(encoding="utf-8"),
            "seed body\n",
        )
        self.assertEqual(
            dispatch._ready(self.plan, self.approved, accepted),
            ("a1", "a2"),
        )

        expected_criteria = tuple(dict.fromkeys(
            [resolved["expected_result"], *resolved["criteria"]]
        ))
        reviewed = []

        def review(project, item, criteria, gateway_alias):
            reviewed.append((project, item, tuple(criteria), gateway_alias))
            return json.dumps({"checks": [
                {"index": index, "status": "passed",
                 "observation": "verified " + criterion}
                for index, criterion in enumerate(criteria)
            ]})

        gate = Mock(return_value="accepted")
        with patch.object(dispatch, "_verify", side_effect=review) as verify:
            self.assertIsNone(dispatch._accept(
                self.project, resolved, raw, "auto", self.approved, gate, self.plan, accepted,
            ))
        verify.assert_called_once()
        self.assertEqual(len(reviewed), 1)
        project, reviewed_item, criteria, gateway_alias = reviewed[0]
        self.assertIs(project, self.project)
        self.assertIs(reviewed_item, resolved)
        self.assertEqual(criteria, expected_criteria)
        self.assertEqual(gateway_alias, "auto")
        gate.assert_called_once()
        self.assertIs(gate.call_args.args[0], resolved)
        self.assertTrue(gate.call_args.args[1].startswith(raw + "\n"))
        self.assertEqual(accepted, set())

    def test_duplicate_worker_blocker_after_fresh_delivery_stops_before_reconsult(self):
        event = {
            "kind": "new_interaction",
            "question": "which interaction?",
            "evidence": "interaction failed",
        }
        ruling = {"decision": "use first", "evidence": "approved dependency"}
        responses = iter([
            json.dumps({"planning_event": event}),
            json.dumps(ruling),
            json.dumps({"planning_event": event}),
        ])
        calls = []

        def run(project, agent, prompt, config, timeout):
            calls.append((agent, prompt, config, timeout))
            return next(responses)

        original_item = deepcopy(self.item)
        original_plan = deepcopy(self.plan)
        accepted = set()
        with patch.object(dispatch, "_run", side_effect=run), \
                patch.object(dispatch, "_choose", return_value=None) as choose:
            with self.assertRaisesRegex(ValueError, "repeated or unresolved blocker for a1"):
                dispatch._execute(
                    self.project, self.item, self.plan, self.approved, accepted, "auto",
                )

        self.assertEqual(
            [call[0] for call in calls],
            [dispatch.DELIVERY, dispatch.PLANNER, dispatch.DELIVERY],
        )
        self.assertEqual([call[3] for call in calls], [900, 600, 900])
        choose.assert_called_once_with(
            "auto", "consult", tier=TierHint.COMPLEX, fallback=False,
        )
        self.assertEqual(self.item, original_item)
        self.assertEqual(self.plan, original_plan)
        self.assertEqual(accepted, set())

    def test_claude_alias_consult_returns_fresh_worker_to_scoped_auto(self):
        event = {
            "kind": "new_interaction",
            "question": "which interaction?",
            "evidence": "interaction failed",
        }
        ruling = {"decision": "use first", "evidence": "approved dependency"}
        responses = iter([
            json.dumps({"planning_event": event}),
            "delivered one.txt",
        ])
        calls = []

        def run(project, agent, prompt, config, timeout):
            calls.append((agent, prompt, config, timeout))
            return next(responses)

        with patch.object(dispatch, "_run", side_effect=run), \
                patch.object(dispatch, "_choose", wraps=dispatch._choose) as choose, \
                patch.object(dispatch.claude_sdk, "consult",
                             return_value=json.dumps(ruling)) as consult:
            resolved, raw = dispatch._execute(
                self.project, self.item, self.plan, self.approved, set(),
                "claude-sonnet-5-5",
            )

        self.assertEqual([call[0] for call in calls], [dispatch.DELIVERY, dispatch.DELIVERY])
        choose.assert_called_once_with(
            "claude-sonnet-5-5", "consult",
            tier=TierHint.COMPLEX, fallback=False,
        )
        consult.assert_called_once_with(TierHint.COMPLEX, event)
        for _, prompt, config, timeout in calls:
            self.assertEqual(timeout, 900)
            worker = config["agents"][dispatch.DELIVERY]
            self.assertEqual(worker["model"], "local-gateway/auto")
            self.assertNotIn("claude-", json.dumps(config))
            self.assertEqual(worker["permissions"], [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "one.txt", "effect": "allow"},
                {"action": "read", "resource": "source.txt", "effect": "allow"},
                {"action": "edit", "resource": "one.txt", "effect": "allow"},
            ])
        self.assertEqual(json.loads(calls[1][1])["decisions"], ["seed decision", "use first"])
        self.assertEqual(
            json.loads(calls[1][1])["evidence"],
            ["seed evidence", "interaction failed", "approved dependency"],
        )
        self.assertEqual(raw, "delivered one.txt")
        self.assertEqual(resolved["id"], "a1")
        self.assertEqual(resolved["objective"], "deliver one.txt")
        self.assertEqual(resolved["decisions"], ["seed decision", "use first"])


class AssignmentHandoffFeedbackTests(IsolatedAsyncioTestCase):
    def setUp(self):
        router = Mock()
        self.target = {
            "model_info": {"mode": "decisions"},
            "litellm_params": {
                "model": "strands_decider/local",
                "api_base": "http://127.0.0.1:11434",
            },
        }
        self.routes = {
            "auto": [{"model_info": {"assignment_classifier": "chosen"}}],
            "chosen": [self.target],
        }
        router.registry().deployments.side_effect = lambda model_name: self.routes.get(model_name)
        self.enterContext(patch("litellm.proxy.proxy_server.llm_router", router))
        self.client = self.enterContext(
            patch("assignment_classifier.RouterJevClassifierClient")
        )
        self.evaluate = AsyncMock()
        self.client.return_value.evaluate = self.evaluate
        self.classifier = assignment_classifier.AssignmentClassifier()
        self.session = "ses_handoff"
        self.context = SimpleNamespace(raw_messages=[], metadata={
            "trace_id": "trace-handoff",
            "auto_call_id": "call-handoff",
            "user_api_key_hash": "owner-handoff",
            "headers": {"x-opencode-session-id": self.session},
        })

    async def test_fresh_worker_brief_reassesses_while_tool_result_reuses_tier(self):
        def response(choice):
            return SimpleNamespace(answers={"tier": SimpleNamespace(choice=choice)})

        planning = {
            "role": "user",
            "content": "Decide the export retention strategy under competing requirements.",
        }
        worker = {
            "role": "user",
            "content": "In test_export.py replace only the expected header 'date' with 'utc_date'.",
        }
        self.context.raw_messages = [planning]
        self.evaluate.side_effect = [response("REASONING")]
        self.assertEqual(await self.classifier.classify(self.context), "REASONING")
        self.assertEqual(self.evaluate.await_count, 1)
        first = self.evaluate.await_args.args[0].model_dump(mode="json")
        self.assertEqual(first["state"], planning["content"])

        session = self.session
        call_id = "call_handoff_subagent"
        subagent_call = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": "subagent", "arguments": "{}"},
            }],
        }
        background = {
            "role": "tool",
            "tool_call_id": call_id,
            "content": [{
                "type": "text",
                "text": f"The subagent is working in the background (sessionID: {session}).",
            }],
        }
        wrapper = {
            "role": "user",
            "content": [{
                "type": "text",
                "text": (
                    f'<background-result kind="subagent" sessionID="{session}" '
                    'state="completed" description="Check synthetic handoff">\n'
                    "child data\n</background-result>"
                ),
            }],
        }
        background_transcript = [planning, subagent_call, background, wrapper]
        self.evaluate.reset_mock()
        self.evaluate.side_effect = AssertionError(
            "a correlated tool result must not repeat classification"
        )
        self.context.raw_messages = background_transcript
        original = deepcopy(self.context.raw_messages)
        self.assertEqual(await self.classifier.classify(self.context), "REASONING")
        self.evaluate.assert_not_awaited()
        self.assertEqual(self.context.raw_messages, original)

        self.evaluate.reset_mock()
        self.evaluate.side_effect = [response("MEDIUM")]
        worker_transcript = [*background_transcript, worker]
        self.context.raw_messages = worker_transcript
        self.assertEqual(await self.classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        second = self.evaluate.await_args.args[0].model_dump(mode="json")
        self.assertEqual(second["state"], worker["content"])

        async def pin(messages, session=session):
            data = {
                "model": "auto",
                "proxy_server_request": {"headers": {"x-opencode-session-id": session}},
                "messages": deepcopy(messages),
            }
            await assignment_classifier.stamp.async_pre_call_hook(
                None, None, data, "completion",
            )
            return data["proxy_server_request"]["headers"].get("x-stack-assignment")

        tool_continuation = [
            *worker_transcript,
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_read", "type": "function",
                "function": {"name": "read", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "call_read", "content": "fixture"},
        ]
        changed_scope = [
            *tool_continuation,
            {"role": "assistant", "content": "Applying the approved edit."},
            {"role": "user", "content": "Also update the unrelated helper."},
        ]
        planning_pin = await pin([planning])
        background_pin = await pin(background_transcript)
        worker_pin = await pin(worker_transcript)
        tool_pin = await pin(tool_continuation)
        changed_pin = await pin(changed_scope)
        sibling_pin = await pin(worker_transcript, session="ses_handoff_sibling")
        self.assertIsNotNone(planning_pin)
        self.assertEqual(planning_pin, background_pin)
        self.assertNotEqual(planning_pin, worker_pin)
        self.assertEqual(worker_pin, tool_pin)
        self.assertNotEqual(tool_pin, changed_pin)
        self.assertNotEqual(worker_pin, sibling_pin)
        self.assertEqual(
            assignment_classifier.assignment_messages(worker_transcript),
            [planning, worker],
        )
        self.assertEqual(
            assignment_classifier.assignment_messages(tool_continuation),
            [planning, worker],
        )


if __name__ == "__main__":
    unittest.main()
