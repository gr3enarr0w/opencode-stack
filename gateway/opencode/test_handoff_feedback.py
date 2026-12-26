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

    def test_routine_blockers_route_recorded_medium_and_simple_tiers(self):
        event_one = {
            "kind": "scope_change",
            "question": "what scope changed?",
            "evidence": "scope narrowed",
        }
        event_two = {
            "kind": "dependency_resolved",
            "question": "is dependency ready?",
            "evidence": "dependency present",
        }
        ruling_one = {"decision": "local plan", "evidence": "scope note"}
        ruling_two = {"decision": "use dependency", "evidence": "dependency checked"}
        responses = iter([
            json.dumps({"planning_event": event_one}),
            json.dumps(ruling_one),
            json.dumps({"planning_event": event_two}),
            json.dumps(ruling_two),
            "delivered one.txt",
        ])
        calls = []

        def run(project, agent, prompt, config, timeout):
            calls.append((agent, prompt, config, timeout))
            return next(responses)

        with patch.object(dispatch, "_run", side_effect=run), \
                patch.object(dispatch, "_choose", return_value=None) as choose:
            resolved, raw = dispatch._execute(
                self.project, self.item, self.plan, self.approved, set(), "auto",
            )

        self.assertEqual(
            [call[0] for call in calls],
            [
                dispatch.DELIVERY, dispatch.PLANNER, dispatch.DELIVERY,
                dispatch.PLANNER, dispatch.DELIVERY,
            ],
        )
        self.assertEqual(
            [call.kwargs for call in choose.call_args_list],
            [
                {"tier": TierHint.MEDIUM, "fallback": False},
                {"tier": TierHint.SIMPLE, "fallback": False},
            ],
        )
        for call in choose.call_args_list:
            self.assertEqual(call.args, ("auto", "consult"))
        for index in (0, 2, 4):
            worker = calls[index][2]["agents"][dispatch.DELIVERY]
            self.assertIn("planning_event", worker["system"])
            for kind in (
                "new_interaction", "new_competing", "contradiction",
                "scope_change", "dependency_resolved", "worker_blocker",
            ):
                self.assertIn(kind, worker["system"])
        for index, event, role, prior in (
            (1, event_one, "Plan the local steps for the settled design.", ["seed decision"]),
            (3, event_two, "Check the exact prerequisite and report the result.",
             ["seed decision", "local plan"]),
        ):
            self.assertEqual(calls[index][0], dispatch.PLANNER)
            planner_prompt = json.loads(calls[index][1])
            self.assertEqual(planner_prompt["request"], role)
            self.assertEqual(planner_prompt["blocker"], event)
            self.assertEqual(planner_prompt["prior"], prior)
        self.assertEqual(raw, "delivered one.txt")
        self.assertEqual(
            resolved["decisions"], ["seed decision", "local plan", "use dependency"],
        )
        self.assertEqual(
            resolved["evidence"],
            [
                "seed evidence", "scope narrowed", "scope note",
                "dependency present", "dependency checked",
            ],
        )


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

    async def test_fresh_execution_and_escalation_return_keep_tier_boundaries(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        project = Path(tmp.name).resolve()
        (project / "source.txt").write_text("source body\n", encoding="utf-8")
        (project / "one.txt").write_text("seed body\n", encoding="utf-8")
        (project / "sibling.txt").write_text("sibling body\n", encoding="utf-8")
        approved = {"source.txt", "one.txt", "sibling.txt"}
        plan = [
            {"id": "a1", "reads": ["source.txt"], "writes": ["one.txt"], "depends_on": []},
            {"id": "a2", "reads": [], "writes": ["sibling.txt"], "depends_on": []},
        ]
        item = {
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

        def run(project_arg, agent, prompt, config, timeout):
            self.assertIs(project_arg, project)
            calls.append((agent, prompt, config, timeout))
            return next(responses)

        original_item = deepcopy(item)
        original_plan = deepcopy(plan)
        accepted = set()
        with patch.object(dispatch, "_run", side_effect=run), \
                patch.object(dispatch, "_choose", return_value=None) as choose:
            resolved, raw = dispatch._execute(
                project, item, plan, approved, accepted, "auto",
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

        expected_worker_prompts = [deepcopy(item)]
        after_one = deepcopy(item)
        after_one["decisions"].append(ruling_one["decision"])
        after_one["evidence"].extend((event_one["evidence"], ruling_one["evidence"]))
        expected_worker_prompts.append(after_one)
        after_two = deepcopy(after_one)
        after_two["decisions"].append(ruling_two["decision"])
        after_two["evidence"].extend((event_two["evidence"], ruling_two["evidence"]))
        expected_worker_prompts.append(after_two)

        for index, expected in zip((0, 2, 4), expected_worker_prompts):
            agent, prompt, config, timeout = calls[index]
            self.assertEqual(agent, dispatch.DELIVERY)
            self.assertEqual(timeout, 900)
            self.assertEqual(json.loads(prompt), expected)
            self.assertEqual(config["default_agent"], dispatch.DELIVERY)
            worker = config["agents"][dispatch.DELIVERY]
            self.assertEqual(worker["mode"], "primary")
            self.assertEqual(worker["model"], "local-gateway/auto")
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

        for index, prompt, expected in (
            (2, calls[2][1], after_one),
            (4, calls[4][1], after_two),
        ):
            returned = json.loads(prompt)
            self.assertEqual(returned, expected)
            for key in (
                "id", "objective", "reads", "writes", "depends_on",
                "prerequisites", "criteria", "expected_result",
            ):
                self.assertEqual(returned[key], item[key])
        self.assertNotIn("which interaction?", calls[2][1])
        self.assertNotIn("which interaction?", calls[4][1])
        self.assertNotIn("which format?", calls[4][1])

        for index, event, prior, role in (
            (1, event_one, ["seed decision"],
             "Investigate the unresolved interaction across components."),
            (3, event_two, ["seed decision", "use first"],
             "Resolve the design tradeoff between competing requirements."),
        ):
            agent, prompt, config, timeout = calls[index]
            self.assertEqual(agent, dispatch.PLANNER)
            self.assertEqual(timeout, 600)
            self.assertEqual(config["default_agent"], dispatch.PLANNER)
            planner = config["agents"][dispatch.PLANNER]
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

        planning = {
            "role": "user",
            "content": "Decide the export retention strategy under competing requirements.",
        }
        subagent_call = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call_handoff",
                "type": "function",
                "function": {"name": "subagent", "arguments": "{}"},
            }],
        }
        background = {
            "role": "tool",
            "tool_call_id": "call_handoff",
            "content": [{
                "type": "text",
                "text": f"The subagent is working in the background (sessionID: {self.session}).",
            }],
        }
        wrapper = {
            "role": "user",
            "content": [{
                "type": "text",
                "text": (
                    f'<background-result kind="subagent" sessionID="{self.session}" '
                    'state="completed" description="Scoped handoff">\n'
                    "child data\n</background-result>"
                ),
            }],
        }
        handoff_transcript = [planning, subagent_call, background, wrapper]

        def read_round(call_id):
            return [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }],
                },
                {"role": "tool", "tool_call_id": call_id, "content": "fixture"},
            ]

        worker_message = {"role": "user", "content": calls[0][1]}
        worker_transcript = [*handoff_transcript, worker_message]
        worker_continuation = [*worker_transcript, *read_round("call_read_worker")]

        planner_message_one = {"role": "user", "content": calls[1][1]}
        escalation_one = [
            *worker_continuation,
            {"role": "assistant", "content": json.dumps({"planning_event": event_one})},
            planner_message_one,
        ]
        return_message_one = {"role": "user", "content": calls[2][1]}
        return_transcript_one = [
            *escalation_one,
            {"role": "assistant", "content": json.dumps(ruling_one)},
            return_message_one,
        ]
        return_continuation_one = [
            *return_transcript_one, *read_round("call_read_return_one"),
        ]

        planner_message_two = {"role": "user", "content": calls[3][1]}
        escalation_two = [
            *return_continuation_one,
            {"role": "assistant", "content": json.dumps({"planning_event": event_two})},
            planner_message_two,
        ]
        return_message_two = {"role": "user", "content": calls[4][1]}
        return_transcript_two = [
            *escalation_two,
            {"role": "assistant", "content": json.dumps(ruling_two)},
            return_message_two,
        ]
        return_continuation_two = [
            *return_transcript_two, *read_round("call_read_return_two"),
        ]

        def response(choice):
            return SimpleNamespace(answers={"tier": SimpleNamespace(choice=choice)})

        async def classify_fresh(messages, choice, expected_state):
            self.evaluate.reset_mock()
            self.evaluate.side_effect = [response(choice)]
            self.context.raw_messages = messages
            tier = await self.classifier.classify(self.context)
            self.assertEqual(tier, choice)
            self.assertEqual(self.evaluate.await_count, 1)
            payload = self.evaluate.await_args.args[0].model_dump(mode="json")
            self.assertEqual(payload["state"], expected_state)
            return tier

        async def classify_continuation(messages, choice):
            self.evaluate.reset_mock()
            self.evaluate.side_effect = AssertionError(
                "an ordinary tool result must not repeat classification"
            )
            self.context.raw_messages = messages
            tier = await self.classifier.classify(self.context)
            self.assertEqual(tier, choice)
            self.evaluate.assert_not_awaited()
            return tier

        planning_tier = await classify_fresh(
            [planning], "REASONING", planning["content"],
        )
        worker_tier = await classify_fresh(
            worker_transcript, "MEDIUM", calls[0][1],
        )
        self.assertNotEqual(planning_tier, worker_tier)
        self.assertEqual(
            await classify_continuation(worker_continuation, worker_tier),
            worker_tier,
        )
        self.assertEqual(
            await classify_fresh(escalation_one, "REASONING", calls[1][1]),
            "REASONING",
        )
        return_tier_one = await classify_fresh(
            return_transcript_one, "MEDIUM", calls[2][1],
        )
        self.assertEqual(
            await classify_continuation(return_continuation_one, return_tier_one),
            return_tier_one,
        )
        self.assertEqual(
            await classify_fresh(escalation_two, "REASONING", calls[3][1]),
            "REASONING",
        )
        return_tier_two = await classify_fresh(
            return_transcript_two, "MEDIUM", calls[4][1],
        )
        self.assertEqual(
            await classify_continuation(return_continuation_two, return_tier_two),
            return_tier_two,
        )

        async def pin(messages, session=self.session):
            data = {
                "model": "auto",
                "proxy_server_request": {"headers": {"x-opencode-session-id": session}},
                "messages": deepcopy(messages),
            }
            await assignment_classifier.stamp.async_pre_call_hook(
                None, None, data, "completion",
            )
            return data["proxy_server_request"]["headers"].get("x-stack-assignment")

        planning_pin = await pin([planning])
        worker_pin = await pin(worker_transcript)
        worker_continuation_pin = await pin(worker_continuation)
        escalation_pin_one = await pin(escalation_one)
        return_pin_one = await pin(return_transcript_one)
        return_continuation_pin_one = await pin(return_continuation_one)
        escalation_pin_two = await pin(escalation_two)
        return_pin_two = await pin(return_transcript_two)
        return_continuation_pin_two = await pin(return_continuation_two)
        sibling_pin = await pin(worker_transcript, session="ses_handoff_sibling")

        self.assertIsNotNone(planning_pin)
        self.assertNotEqual(planning_pin, worker_pin)
        self.assertEqual(worker_continuation_pin, worker_pin)
        self.assertNotEqual(escalation_pin_one, worker_pin)
        self.assertNotEqual(return_pin_one, escalation_pin_one)
        self.assertNotEqual(return_pin_one, worker_pin)
        self.assertEqual(return_continuation_pin_one, return_pin_one)
        self.assertNotEqual(escalation_pin_two, return_pin_one)
        self.assertNotEqual(return_pin_two, escalation_pin_two)
        self.assertNotEqual(return_pin_two, return_pin_one)
        self.assertEqual(return_continuation_pin_two, return_pin_two)
        self.assertNotEqual(sibling_pin, worker_pin)

        self.assertEqual(raw, "delivered one.txt")
        self.assertEqual(resolved["decisions"], ["seed decision", "use first", "use second"])
        self.assertEqual(resolved["evidence"], [
            "seed evidence", "interaction failed", "approved dependency",
            "two formats", "tradeoff resolved",
        ])
        self.assertEqual(item, original_item)
        self.assertEqual(plan, original_plan)
        self.assertEqual(approved, {"source.txt", "one.txt", "sibling.txt"})

        expected_criteria = tuple(dict.fromkeys(
            [resolved["expected_result"], *resolved["criteria"]]
        ))
        reviewed = []

        def review(project_arg, reviewed_item, criteria, gateway_alias):
            reviewed.append((project_arg, reviewed_item, tuple(criteria), gateway_alias))
            return json.dumps({"checks": [
                {"index": index, "status": "passed",
                 "observation": "verified " + criterion}
                for index, criterion in enumerate(criteria)
            ]})

        gate = Mock(return_value="accepted")
        with patch.object(dispatch, "_verify", side_effect=review) as verify:
            self.assertIsNone(dispatch._accept(
                project, resolved, raw, "auto", approved, gate, plan, accepted,
            ))
        verify.assert_called_once()
        self.assertEqual(len(reviewed), 1)
        project_arg, reviewed_item, criteria, gateway_alias = reviewed[0]
        self.assertIs(project_arg, project)
        self.assertIs(reviewed_item, resolved)
        self.assertEqual(criteria, expected_criteria)
        self.assertEqual(gateway_alias, "auto")
        gate.assert_called_once()
        self.assertIs(gate.call_args.args[0], resolved)
        self.assertTrue(gate.call_args.args[1].startswith(raw + "\n"))

    async def test_interleaved_children_keep_tier_boundaries_and_scoped_returns(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        project = Path(tmp.name).resolve()
        (project / "source.txt").write_text("source body\n", encoding="utf-8")
        (project / "one.txt").write_text("seed body\n", encoding="utf-8")
        (project / "sibling.txt").write_text("sibling body\n", encoding="utf-8")
        approved = {"source.txt", "one.txt", "sibling.txt"}
        plan = [
            {"id": "a1", "reads": ["source.txt"], "writes": ["one.txt"], "depends_on": []},
            {"id": "a2", "reads": [], "writes": ["sibling.txt"], "depends_on": []},
        ]
        item_a1 = {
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
        item_a2 = {
            "id": "a2",
            "objective": "deliver sibling.txt",
            "reads": [],
            "writes": ["sibling.txt"],
            "depends_on": [],
            "decisions": ["sibling decision"],
            "evidence": ["sibling evidence"],
            "criteria": ["sibling.txt exists", "sibling.txt contains delivered"],
            "prerequisites": [],
            "expected_result": "sibling.txt contains delivered value",
        }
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
        calls_a1 = []

        def run_a1(project_arg, agent, prompt, config, timeout):
            self.assertIs(project_arg, project)
            calls_a1.append((agent, prompt, config, timeout))
            return next(responses)

        with patch.object(dispatch, "_run", side_effect=run_a1), \
                patch.object(dispatch, "_choose", return_value=None) as choose_a1:
            resolved_a1, raw_a1 = dispatch._execute(
                project, item_a1, plan, approved, set(), "auto",
            )
        self.assertEqual(
            [call[0] for call in calls_a1],
            [
                dispatch.DELIVERY,
                dispatch.PLANNER,
                dispatch.DELIVERY,
                dispatch.PLANNER,
                dispatch.DELIVERY,
            ],
        )
        self.assertEqual(
            [call.kwargs["tier"] for call in choose_a1.call_args_list],
            [TierHint.COMPLEX, TierHint.REASONING],
        )
        self.assertEqual(raw_a1, "delivered one.txt")
        self.assertEqual(resolved_a1["id"], "a1")

        calls_a2 = []

        def run_a2(project_arg, agent, prompt, config, timeout):
            self.assertIs(project_arg, project)
            calls_a2.append((agent, prompt, config, timeout))
            return "delivered sibling.txt"

        with patch.object(dispatch, "_run", side_effect=run_a2), \
                patch.object(dispatch, "_choose", return_value=None):
            resolved_a2, raw_a2 = dispatch._execute(
                project, item_a2, plan, approved, set(), "auto",
            )
        self.assertEqual([call[0] for call in calls_a2], [dispatch.DELIVERY])
        self.assertEqual(raw_a2, "delivered sibling.txt")
        self.assertEqual(resolved_a2["id"], "a2")
        self.assertEqual(json.loads(calls_a2[0][1])["id"], "a2")
        worker_a2 = calls_a2[0][2]["agents"][dispatch.DELIVERY]
        self.assertEqual(worker_a2["permissions"], [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "sibling.txt", "effect": "allow"},
            {"action": "edit", "resource": "sibling.txt", "effect": "allow"},
        ])
        self.assertEqual(
            json.loads(calls_a1[2][1])["decisions"], ["seed decision", "use first"],
        )
        self.assertEqual(
            json.loads(calls_a1[4][1])["decisions"],
            ["seed decision", "use first", "use second"],
        )

        planning = {
            "role": "user",
            "content": "Decide the export retention strategy under competing requirements.",
        }
        worker_a1 = {"role": "user", "content": calls_a1[0][1]}
        worker_a2 = {"role": "user", "content": calls_a2[0][1]}

        def read_round(call_id):
            return [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }],
                },
                {"role": "tool", "tool_call_id": call_id, "content": "fixture"},
            ]

        session_a1 = "ses_handoff_a1"
        session_a2 = "ses_handoff_a2"
        a1_worker = [worker_a1]
        a1_continuation = [*a1_worker, *read_round("call_a1_read")]
        planner_a1_one = {"role": "user", "content": calls_a1[1][1]}
        a1_escalation_one = [
            *a1_continuation,
            {"role": "assistant", "content": json.dumps({"planning_event": event_one})},
            planner_a1_one,
        ]
        a1_return_one_message = {"role": "user", "content": calls_a1[2][1]}
        a1_return_one = [
            *a1_escalation_one,
            {"role": "assistant", "content": json.dumps(ruling_one)},
            a1_return_one_message,
        ]
        a1_return_one_continuation = [
            *a1_return_one, *read_round("call_a1_return_one_read"),
        ]
        planner_a1_two = {"role": "user", "content": calls_a1[3][1]}
        a1_escalation_two = [
            *a1_return_one_continuation,
            {"role": "assistant", "content": json.dumps({"planning_event": event_two})},
            planner_a1_two,
        ]
        a1_return_two_message = {"role": "user", "content": calls_a1[4][1]}
        a1_return_two = [
            *a1_escalation_two,
            {"role": "assistant", "content": json.dumps(ruling_two)},
            a1_return_two_message,
        ]
        a1_return_two_continuation = [
            *a1_return_two, *read_round("call_a1_return_two_read"),
        ]
        a2_worker = [worker_a2]
        a2_continuation = [*a2_worker, *read_round("call_a2_read")]
        a2_changed_scope = [
            *a2_continuation,
            {"role": "assistant", "content": "Applying the approved edit."},
            {"role": "user", "content": "Also update the unrelated helper."},
        ]
        a2_changed_continuation = [
            *a2_changed_scope, *read_round("call_a2_changed_read"),
        ]

        def response(choice):
            return SimpleNamespace(answers={"tier": SimpleNamespace(choice=choice)})

        def select(session):
            self.context.metadata["headers"]["x-opencode-session-id"] = session

        async def classify_fresh(session, messages, choice, expected_state):
            select(session)
            self.evaluate.reset_mock()
            self.evaluate.side_effect = [response(choice)]
            self.context.raw_messages = messages
            tier = await self.classifier.classify(self.context)
            self.assertEqual(tier, choice)
            self.assertEqual(self.evaluate.await_count, 1)
            payload = self.evaluate.await_args.args[0].model_dump(mode="json")
            self.assertEqual(payload["state"], expected_state)
            return tier

        async def classify_continuation(session, messages, expected_tier):
            select(session)
            self.evaluate.reset_mock()
            self.evaluate.side_effect = AssertionError(
                "an ordinary tool result must not repeat classification"
            )
            self.context.raw_messages = messages
            tier = await self.classifier.classify(self.context)
            self.assertEqual(tier, expected_tier)
            self.evaluate.assert_not_awaited()
            return tier

        self.assertEqual(
            await classify_fresh(self.session, [planning], "REASONING", planning["content"]),
            "REASONING",
        )
        self.assertEqual(
            await classify_fresh(session_a1, a1_worker, "SIMPLE", worker_a1["content"]),
            "SIMPLE",
        )
        self.assertEqual(
            await classify_fresh(session_a2, a2_worker, "MEDIUM", worker_a2["content"]),
            "MEDIUM",
        )
        self.assertEqual(
            await classify_continuation(session_a1, a1_continuation, "SIMPLE"),
            "SIMPLE",
        )
        self.assertEqual(
            await classify_continuation(session_a2, a2_continuation, "MEDIUM"),
            "MEDIUM",
        )
        self.assertEqual(
            await classify_fresh(
                session_a1, a1_escalation_one, "REASONING", planner_a1_one["content"],
            ),
            "REASONING",
        )
        self.assertEqual(
            await classify_continuation(session_a2, a2_continuation, "MEDIUM"),
            "MEDIUM",
        )
        self.assertEqual(
            await classify_fresh(
                session_a1, a1_return_one, "SIMPLE", a1_return_one_message["content"],
            ),
            "SIMPLE",
        )
        self.assertEqual(
            await classify_continuation(
                session_a1, a1_return_one_continuation, "SIMPLE",
            ),
            "SIMPLE",
        )
        self.assertEqual(
            await classify_fresh(
                session_a1, a1_escalation_two, "REASONING", planner_a1_two["content"],
            ),
            "REASONING",
        )
        self.assertEqual(
            await classify_fresh(
                session_a2, a2_changed_scope, "COMPLEX",
                "Also update the unrelated helper.",
            ),
            "COMPLEX",
        )
        self.assertEqual(
            await classify_fresh(
                session_a1, a1_return_two, "SIMPLE", a1_return_two_message["content"],
            ),
            "SIMPLE",
        )
        self.assertEqual(
            await classify_continuation(
                session_a1, a1_return_two_continuation, "SIMPLE",
            ),
            "SIMPLE",
        )
        self.assertEqual(
            await classify_continuation(
                session_a2, a2_changed_continuation, "COMPLEX",
            ),
            "COMPLEX",
        )

        async def pin(session, messages):
            data = {
                "model": "auto",
                "proxy_server_request": {"headers": {"x-opencode-session-id": session}},
                "messages": deepcopy(messages),
            }
            await assignment_classifier.stamp.async_pre_call_hook(
                None, None, data, "completion",
            )
            return data["proxy_server_request"]["headers"].get("x-stack-assignment")

        parent_pin = await pin(self.session, [planning])
        a1_pin = await pin(session_a1, a1_worker)
        a1_continuation_pin = await pin(session_a1, a1_continuation)
        a1_escalation_one_pin = await pin(session_a1, a1_escalation_one)
        a1_return_one_pin = await pin(session_a1, a1_return_one)
        a1_return_one_continuation_pin = await pin(session_a1, a1_return_one_continuation)
        a1_escalation_two_pin = await pin(session_a1, a1_escalation_two)
        a1_return_two_pin = await pin(session_a1, a1_return_two)
        a1_return_two_continuation_pin = await pin(session_a1, a1_return_two_continuation)
        a2_pin = await pin(session_a2, a2_worker)
        a2_continuation_pin = await pin(session_a2, a2_continuation)
        a2_changed_pin = await pin(session_a2, a2_changed_scope)
        a2_changed_continuation_pin = await pin(session_a2, a2_changed_continuation)

        self.assertIsNotNone(parent_pin)
        self.assertNotEqual(parent_pin, a1_pin)
        self.assertNotEqual(parent_pin, a2_pin)
        self.assertNotEqual(a1_pin, a2_pin)
        self.assertEqual(a1_continuation_pin, a1_pin)
        self.assertEqual(a2_continuation_pin, a2_pin)
        self.assertNotEqual(a1_escalation_one_pin, a1_pin)
        self.assertNotEqual(a1_return_one_pin, a1_escalation_one_pin)
        self.assertNotEqual(a1_return_one_pin, a1_pin)
        self.assertEqual(a1_return_one_continuation_pin, a1_return_one_pin)
        self.assertNotEqual(a1_escalation_two_pin, a1_return_one_pin)
        self.assertNotEqual(a1_return_two_pin, a1_escalation_two_pin)
        self.assertNotEqual(a1_return_two_pin, a1_return_one_pin)
        self.assertEqual(a1_return_two_continuation_pin, a1_return_two_pin)
        self.assertNotEqual(a2_changed_pin, a2_pin)
        self.assertNotEqual(a2_changed_pin, a1_return_two_pin)
        self.assertEqual(a2_changed_continuation_pin, a2_changed_pin)
        self.assertNotEqual(a1_return_two_pin, a2_changed_pin)


if __name__ == "__main__":
    unittest.main()
