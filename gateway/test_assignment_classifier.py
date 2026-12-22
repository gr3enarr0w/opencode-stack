"""Local assignment boundary and attribution checks."""
from copy import deepcopy
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from assignment_classifier import classifier, stamp
from assignment_rubric import question


def subagent_history(session="ses_ABC", call_id="call_subagent", name="subagent"):
    call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": name, "arguments": "{}"}}],
    }
    tool = {
        "role": "tool",
        "tool_call_id": call_id,
        "content": [{"type": "text",
                     "text": f"The subagent is working in the background (sessionID: {session})."}],
    }
    return call, tool


def background_result(session="ses_ABC", state="completed", kind="subagent"):
    return (f'<background-result kind="{kind}" sessionID="{session}" state="{state}" '
            'description="Check synthetic handoff">\nchild data\n</background-result>')


class AssignmentTests(IsolatedAsyncioTestCase):
    def setUp(self):
        router = Mock()
        self.target = {"model_info": {"mode": "decisions"}, "litellm_params": {
            "model": "strands_decider/local", "api_base": "http://127.0.0.1:11434"}}
        self.routes = {"auto": [{"model_info": {"assignment_classifier": "chosen"}}],
                       "chosen": [self.target]}
        router.registry().deployments.side_effect = lambda model_name: self.routes.get(model_name)
        self.router = self.enterContext(patch("litellm.proxy.proxy_server.llm_router", router))
        self.client = self.enterContext(patch("assignment_classifier.RouterJevClassifierClient"))
        self.answer = SimpleNamespace(choice="MEDIUM")
        self.evaluate = AsyncMock(return_value=SimpleNamespace(answers={"tier": self.answer}))
        self.client.return_value.evaluate = self.evaluate
        self.context = SimpleNamespace(raw_messages=[], metadata={"trace_id": "trace", "auto_call_id": "call"})

    async def test_current_assignment_and_attribution(self):
        self.context.raw_messages = [
            {"role": "system", "content": "private system"},
            {"role": "user", "content": "parent design"},
            {"role": "user", "content": [{"type": "text", "text": "Implement this"},
                                         {"type": "image_url", "image_url": "private image"},
                                         {"type": "input_text", "text": "and test it"}]},
            {"role": "assistant", "content": "private action"},
            {"role": "tool", "content": "private tool result"}]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.client.assert_called_once_with(self.router, "chosen")
        call = self.evaluate.await_args
        self.assertEqual(call.args[0].model_dump(mode="json"), {
            "state": "Implement this\nand test it", "model": "chosen", "questions": {"tier": question(True)}})
        kwargs = call.kwargs["request_kwargs"]
        self.assertEqual(kwargs["litellm_trace_id"], "trace")
        self.assertEqual(kwargs["proxy_server_request"]["body"]["litellm_call_id"], "call")

    async def test_unusable_assignment_never_replays_old_work(self):
        for empty in (" ", None, [{"type": "image_url", "image_url": "private"}]):
            self.context.raw_messages = [{"role": "user", "content": "earlier"},
                                         {"role": "user", "content": empty}]
            self.assertIsNone(await classifier.classify(self.context))
        self.client.assert_not_called()

    async def test_private_or_ambiguous_destination_declined(self):
        self.context.raw_messages = [{"role": "user", "content": "current"}]
        self.routes["chosen"].append(self.target)
        self.assertIsNone(await classifier.classify(self.context))
        self.routes["chosen"].pop()
        self.target["litellm_params"]["api_base"] = "https://example.invalid"
        self.assertIsNone(await classifier.classify(self.context))
        self.client.assert_not_called()

    async def test_bounded_state_and_unknown_choice(self):
        self.context.raw_messages = [{"role": "user", "content": "start" + "x" * 9000 + "end"}]
        self.answer.choice = "unexpected"
        self.assertIsNone(await classifier.classify(self.context))
        state = self.evaluate.await_args.args[0].state
        self.assertLessEqual(len(state), 2400)
        self.assertTrue(state.startswith("start") and state.endswith("end"))

    async def test_confirmation_resolves_once_using_only_the_supplied_assignment(self):
        def response(choice):
            return SimpleNamespace(answers={"tier": SimpleNamespace(choice=choice)})

        self.context.raw_messages = [
            {"role": "user", "content": "Choose replication semantics"},
            {"role": "assistant", "content": "Would you like me to proceed?"},
            {"role": "user", "content": "Yes please"}]
        self.evaluate.side_effect = [response("RESUME"), response("REASONING")]
        self.assertEqual(await classifier.classify(self.context), "REASONING")
        first, second = (call.args[0].model_dump(mode="json") for call in self.evaluate.await_args_list)
        self.assertEqual(first["state"], "Yes please")
        self.assertEqual(first["questions"]["tier"], question(True))
        self.assertEqual(second["state"], "Choose replication semantics")
        self.assertEqual(second["questions"]["tier"], question(False))

    async def test_ambiguous_confirmation_does_not_borrow_a_tier(self):
        self.answer.choice = "RESUME"
        for prompts in (["OK"], ["", "OK"], ["First task", "Second task", "OK"]):
            self.context.raw_messages = [{"role": "user", "content": p} for p in prompts]
            self.evaluate.reset_mock()
            self.assertEqual(await classifier.classify(self.context), "MEDIUM")
            self.evaluate.assert_awaited_once()

    async def test_pin_is_scoped_to_session_and_user_history(self):
        async def key(session, *messages):
            headers = {"X-Stack-Assignment": "caller"}
            if session:
                headers["X-OpenCode-Session-ID"] = session
            data = {"model": "auto", "proxy_server_request": {"headers": headers}, "messages": list(messages)}
            await stamp.async_pre_call_hook(None, None, data, "completion")
            headers = data["proxy_server_request"]["headers"]
            self.assertNotIn("X-Stack-Assignment", headers)
            return headers.get("x-stack-assignment")

        ask = {"role": "user", "content": "private edit"}
        tool = {"role": "tool", "content": "output"}
        initial = await key("ses_1", ask)
        self.assertRegex(initial, r"^[a-f0-9]{64}$")
        self.assertEqual(initial, await key("ses_1", ask, tool))
        self.assertNotEqual(initial, await key("ses_1", ask, tool, ask))
        self.assertNotEqual(initial, await key("ses_2", ask))
        self.assertIsNone(await key(None, ask))
        self.assertIsNone(await key("ses_1", tool))

    async def test_correlated_background_result_is_not_an_assignment(self):
        ask = {"role": "user", "content": "parent design"}
        call, tool = subagent_history()
        wrapper = {"role": "user", "content": [{"type": "text", "text": background_result()}]}
        self.context.raw_messages = [ask, call, tool, wrapper]
        original = deepcopy(self.context.raw_messages)
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.evaluate.assert_awaited_once()
        self.assertEqual(self.evaluate.await_args.args[0].state, "parent design")
        self.assertEqual(self.context.raw_messages, original)

    async def test_background_result_is_skipped_for_resume_turn_selection(self):
        def response(choice):
            return SimpleNamespace(answers={"tier": SimpleNamespace(choice=choice)})

        call, tool = subagent_history()
        self.context.raw_messages = [
            {"role": "user", "content": "Choose replication semantics"},
            call,
            tool,
            {"role": "user", "content": background_result()},
            {"role": "user", "content": "Yes please"}]
        self.evaluate.side_effect = [response("RESUME"), response("REASONING")]
        self.assertEqual(await classifier.classify(self.context), "REASONING")
        first, second = (call.args[0].model_dump(mode="json") for call in self.evaluate.await_args_list)
        self.assertEqual(first["state"], "Yes please")
        self.assertEqual(second["state"], "Choose replication semantics")

    async def test_pin_ignores_correlated_results_but_keeps_fresh_worker_briefs(self):
        async def key(*messages):
            headers = {"X-OpenCode-Session-ID": "ses_parent"}
            data = {"model": "auto", "proxy_server_request": {"headers": headers}, "messages": list(messages)}
            await stamp.async_pre_call_hook(None, None, data, "completion")
            return data["proxy_server_request"]["headers"].get("x-stack-assignment")

        ask = {"role": "user", "content": "private edit"}
        call, tool = subagent_history()
        wrapper = {"role": "user", "content": background_result()}
        fresh = {"role": "user", "content": "Fresh worker brief"}
        baseline = await key(ask, call, tool)
        self.assertEqual(baseline, await key(ask, call, tool, wrapper))
        self.assertNotEqual(baseline, await key(ask, call, tool, wrapper, fresh))
        self.context.raw_messages = [ask, call, tool, wrapper, fresh]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_args.args[0].state, "Fresh worker brief")

    async def test_result_is_consumed_once_and_followup_call_allows_another(self):
        ask = {"role": "user", "content": "parent design"}
        first = subagent_history()
        followup = subagent_history(call_id="call_followup")
        wrapper = {"role": "user", "content": background_result()}
        self.context.raw_messages = [ask, *first, wrapper]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_args.args[0].state, "parent design")
        self.context.raw_messages.append({"role": "user", "content": background_result()})
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_args.args[0].state, background_result())
        self.context.raw_messages = [ask, *first, wrapper, *followup, wrapper]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_args.args[0].state, "parent design")
        self.context.raw_messages.append({"role": "user", "content": background_result()})
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_args.args[0].state, background_result())

    async def test_uncorrelated_or_mixed_background_messages_are_kept(self):
        ask = {"role": "user", "content": "parent design"}
        call, tool = subagent_history()
        wrapper = background_result()
        mixed = wrapper + "\nPlease also update the docs."
        surrounded = wrapper + "\nActual instruction\n" + wrapper
        ambiguous = wrapper.replace('kind="subagent"', 'kind="subagent" kind="other"')
        unquoted = wrapper.replace('sessionID="ses_ABC"', "sessionID=ses_ABC")
        cases = [
            ("mixed instructions", [ask, call, tool, {"role": "user", "content": mixed}], mixed),
            ("list mixed instructions", [ask, call, tool, {"role": "user", "content": [
                {"type": "text", "text": wrapper}, {"type": "text", "text": "Keep parent scope"}]}],
             wrapper + "\nKeep parent scope"),
            ("two wrappers around instructions", [ask, call, tool,
                                                  {"role": "user", "content": surrounded}], surrounded),
            ("wrapper alongside image", [ask, call, tool, {"role": "user", "content": [
                {"type": "text", "text": wrapper}, {"type": "image_url", "image_url": "private"}]}],
             wrapper),
            ("duplicate attribute", [ask, call, tool, {"role": "user", "content": ambiguous}], ambiguous),
            ("unquoted attribute", [ask, call, tool, {"role": "user", "content": unquoted}], unquoted),
            ("non-native session", [ask, call, tool,
                                    {"role": "user", "content": background_result("other_ABC")}],
             background_result("other_ABC")),
            ("uncorrelated wrapper", [ask, {"role": "user", "content": wrapper}], wrapper),
            ("other session", [ask, call, tool,
                               {"role": "user", "content": background_result("ses_OTHER")}],
             background_result("ses_OTHER")),
            ("incomplete wrapper", [ask, call, tool,
                                    {"role": "user", "content": wrapper.removesuffix("</background-result>")}],
             wrapper.removesuffix("</background-result>")),
            ("not completed", [ask, call, tool,
                               {"role": "user", "content": background_result(state="running")}],
             background_result(state="running")),
            ("other kind", [ask, call, tool,
                            {"role": "user", "content": background_result(kind="command")}],
             background_result(kind="command")),
            ("non-subagent call", [ask, *subagent_history(name="bash"), {"role": "user", "content": wrapper}],
             wrapper),
            ("mismatched tool id", [ask, call, {**tool, "tool_call_id": "call_other"},
                                    {"role": "user", "content": wrapper}], wrapper),
        ]
        for label, messages, expected in cases:
            with self.subTest(label):
                self.evaluate.reset_mock()
                self.context.raw_messages = messages
                self.assertEqual(await classifier.classify(self.context), "MEDIUM")
                self.assertEqual(self.evaluate.await_args.args[0].state, expected)

    async def test_malformed_tool_ids_and_parts_are_ignored_safely(self):
        ask = {"role": "user", "content": "parent design"}
        call, tool = subagent_history(call_id="call_good")
        wrapper = {"role": "user", "content": background_result()}
        self.context.raw_messages = [
            ask,
            {"role": "assistant", "tool_calls": "bad"},
            {"role": "assistant", "tool_calls": [None, {"id": ["bad"], "function": {"name": "subagent"}}]},
            call, tool,
            {"role": "tool", "tool_call_id": ["bad"], "content": [None, {"type": "text", "text": 3}]},
            wrapper]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_args.args[0].state, "parent design")
        bad_call, _ = subagent_history(call_id="call_bad_content")
        bad_tool = {"role": "tool", "tool_call_id": "call_bad_content",
                    "content": [None, {"type": "text", "text": 3}]}
        self.evaluate.reset_mock()
        self.context.raw_messages = [ask, bad_call, bad_tool, wrapper]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_args.args[0].state, background_result())

    async def test_stamp_overrides_supplied_id(self):
        data = {"model": "auto", "litellm_call_id": "actual", "metadata": {"auto_call_id": "spoof"}}
        result = await stamp.async_pre_call_hook(None, None, data, "completion")
        self.assertEqual(result["metadata"]["auto_call_id"], "actual")
