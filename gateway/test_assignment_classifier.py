"""Local assignment boundary and attribution checks."""
from copy import deepcopy
from types import MappingProxyType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from assignment_classifier import _tier_key, classifier, stamp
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
        self.answer = SimpleNamespace(
            choice="MEDIUM", probabilities={"MEDIUM": 1.0}, confidence=1.0)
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
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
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

    async def test_correlated_background_return_reuses_cached_prior_tier(self):
        owner, session = "owner-tier-reuse", "ses_reuse"
        self.context.metadata = {"trace_id": "trace-reuse", "auto_call_id": "call-reuse",
                                 "user_api_key_hash": owner,
                                 "headers": {"x-opencode-session-id": session}}
        ask = {"role": "user", "content": "parent design"}
        call, tool = subagent_history(session=session)
        wrapper = {"role": "user", "content": [{"type": "text", "text": background_result(session)}]}
        self.context.raw_messages = [ask]
        original = deepcopy(self.context.raw_messages)
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.assertEqual(self.evaluate.await_args.args[0].state, "parent design")
        self.assertEqual(self.context.raw_messages, original)
        self.evaluate.reset_mock()
        self.answer.choice = "REASONING"
        self.context.raw_messages = [ask, call, tool, wrapper]
        transcript = deepcopy(self.context.raw_messages)
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.evaluate.assert_not_awaited()
        self.assertEqual(self.context.raw_messages, transcript)
        self.assertEqual(self.context.metadata["headers"], {"x-opencode-session-id": session})

    async def test_prior_tier_cache_is_bounded_and_expires(self):
        owner, session = "owner-tier-bounded", "ses_bounded"
        self.context.metadata = {"trace_id": "trace-bounded", "auto_call_id": "call-bounded",
                                 "user_api_key_hash": owner,
                                 "headers": {"x-opencode-session-id": session}}
        self.answer.choice = "MEDIUM"
        call, tool = subagent_history(session=session)
        wrapper = {"role": "user", "content": [{"type": "text", "text": background_result(session)}]}
        clock = {"now": 5000.0}
        with patch("assignment_classifier.monotonic", side_effect=lambda: clock["now"]):
            for index in range(300):
                self.context.raw_messages = [{"role": "user", "content": f"task {index}"}]
                self.assertEqual(await classifier.classify(self.context), "MEDIUM")
            self.assertEqual(self.evaluate.await_count, 300)
            self.evaluate.reset_mock()
            self.context.raw_messages = [{"role": "user", "content": "task 0"}, call, tool, wrapper]
            self.assertEqual(await classifier.classify(self.context), "MEDIUM")
            self.assertEqual(self.evaluate.await_count, 1)
            self.assertEqual(self.evaluate.await_args.args[0].state, "task 0")
            self.evaluate.reset_mock()
            self.context.raw_messages = [{"role": "user", "content": "task 299"}, call, tool, wrapper]
            self.assertEqual(await classifier.classify(self.context), "MEDIUM")
            self.evaluate.assert_not_awaited()
            clock["now"] = 5119.0
            self.assertEqual(await classifier.classify(self.context), "MEDIUM")
            self.evaluate.assert_not_awaited()
            clock["now"] = 5121.0
            self.assertEqual(await classifier.classify(self.context), "MEDIUM")
            self.assertEqual(self.evaluate.await_count, 1)
            self.assertEqual(self.evaluate.await_args.args[0].state, "task 299")

    async def test_prior_tier_cache_is_scoped_to_owner_session_and_exact_history(self):
        first_owner, second_owner = "owner-tier-scope-a", "owner-tier-scope-b"
        first_session, second_session = "ses_scope_a", "ses_scope_b"

        def metadata(owner, session):
            return {"trace_id": "trace-scope", "auto_call_id": "call-scope",
                    "user_api_key_hash": owner, "headers": {"x-opencode-session-id": session}}

        ask = {"role": "user", "content": "scope parent design"}
        other = {"role": "user", "content": "another parent task"}
        call, tool = subagent_history(session=first_session)
        wrapper = {"role": "user", "content": [{"type": "text", "text": background_result(first_session)}]}
        other_call, other_tool = subagent_history(session=second_session, call_id="call_scope_other")
        other_wrapper = {"role": "user", "content": [{"type": "text", "text": background_result(second_session)}]}
        self.answer.choice = "MEDIUM"
        self.context.metadata = metadata(first_owner, first_session)
        self.context.raw_messages = [ask]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.evaluate.reset_mock()
        self.context.metadata = metadata(second_owner, first_session)
        self.context.raw_messages = [ask, call, tool, wrapper]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.assertEqual(self.evaluate.await_args.args[0].state, "scope parent design")
        self.evaluate.reset_mock()
        self.context.metadata = metadata(first_owner, second_session)
        self.context.raw_messages = [ask, other_call, other_tool, other_wrapper]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.assertEqual(self.evaluate.await_args.args[0].state, "scope parent design")
        self.evaluate.reset_mock()
        self.context.metadata = metadata(first_owner, first_session)
        self.context.raw_messages = [ask, other, call, tool, wrapper]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.assertEqual(self.evaluate.await_args.args[0].state, "another parent task")
        self.evaluate.reset_mock()
        self.context.metadata = {"trace_id": "trace-scope", "auto_call_id": "call-scope",
                                 "headers": {"x-opencode-session-id": first_session}}
        self.context.raw_messages = [ask, call, tool, wrapper]
        transcript = deepcopy(self.context.raw_messages)
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.assertEqual(self.evaluate.await_args.args[0].state, "scope parent design")
        self.assertEqual(self.context.raw_messages, transcript)
        self.evaluate.reset_mock()
        self.context.metadata = {"trace_id": "trace-scope", "auto_call_id": "call-scope",
                                 "user_api_key_hash": "",
                                 "headers": {"x-opencode-session-id": first_session}}
        self.context.raw_messages = [ask]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.evaluate.reset_mock()
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)

    async def test_only_successful_non_resume_selections_are_cached(self):
        def response(choice):
            return SimpleNamespace(answers={"tier": SimpleNamespace(choice=choice)})

        owner, session = "owner-tier-invalid", "ses_invalid"
        self.context.metadata = {"trace_id": "trace-invalid", "auto_call_id": "call-invalid",
                                 "user_api_key_hash": owner,
                                 "headers": {"x-opencode-session-id": session}}
        ask = {"role": "user", "content": "parent design"}
        call, tool = subagent_history(session=session)
        wrapper = {"role": "user", "content": [{"type": "text", "text": background_result(session)}]}
        self.answer.choice = "unexpected"
        self.context.raw_messages = [ask]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.evaluate.reset_mock()
        self.answer.choice = "MEDIUM"
        self.context.raw_messages = [ask, call, tool, wrapper]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.assertEqual(self.evaluate.await_args.args[0].state, "parent design")

        owner, session = "owner-tier-resume", "ses_resume"
        self.context.metadata = {"trace_id": "trace-resume", "auto_call_id": "call-resume",
                                 "user_api_key_hash": owner,
                                 "headers": {"x-opencode-session-id": session}}
        questions = {"role": "user", "content": "Choose replication semantics"}
        confirm = {"role": "user", "content": "Yes please"}
        call, tool = subagent_history(session=session)
        wrapper = {"role": "user", "content": [{"type": "text", "text": background_result(session)}]}
        self.evaluate.reset_mock()
        self.evaluate.side_effect = [response("RESUME"), response("REASONING")]
        self.context.raw_messages = [questions, {"role": "assistant", "content": "Would you like me to proceed?"}, confirm]
        self.assertEqual(await classifier.classify(self.context), "REASONING")
        self.assertEqual(self.evaluate.await_count, 2)
        requests = [entry.args[0].model_dump(mode="json") for entry in self.evaluate.await_args_list]
        self.assertEqual(requests[0]["state"], "Yes please")
        self.assertEqual(requests[1]["state"], "Choose replication semantics")
        self.evaluate.reset_mock()
        self.evaluate.side_effect = [response("RESUME"), response("REASONING")]
        self.context.raw_messages = [questions, confirm, call, tool, wrapper]
        self.assertEqual(await classifier.classify(self.context), "REASONING")
        self.assertEqual(self.evaluate.await_count, 2)
        requests = [entry.args[0].model_dump(mode="json") for entry in self.evaluate.await_args_list]
        self.assertEqual(requests[0]["state"], "Yes please")
        self.assertEqual(requests[1]["state"], "Choose replication semantics")

    def test_tier_key_matches_header_names_case_insensitively_and_safely(self):
        history = [{"role": "user", "content": "parent task"}]
        owner, session = "owner-tier-case", "ses_CaseSensitive"
        expected = _tier_key(
            {"user_api_key_hash": owner, "headers": {"x-opencode-session-id": session}},
            history)
        self.assertIsNotNone(expected)
        for headers in (
            {"X-OpenCode-Session-ID": session},
            {"x-OPENCODE-SESSION-ID": session},
            MappingProxyType({"X-OpenCode-Session-ID": session}),
        ):
            with self.subTest(headers=headers):
                self.assertEqual(
                    _tier_key({"user_api_key_hash": owner, "headers": headers}, history), expected)
        self.assertNotEqual(_tier_key(
            {"user_api_key_hash": owner, "headers": {"x-opencode-session-id": "ses_casesensitive"}},
            history), expected)
        self.assertNotEqual(_tier_key(
            {"user_api_key_hash": "other-owner", "headers": {"x-opencode-session-id": session}},
            history), expected)
        for headers in (
            {"x-opencode-session-id": session, "X-OpenCode-Session-ID": session},
            {"x-opencode-session-id": session, "X-OpenCode-Session-ID": "ses_other"},
        ):
            with self.subTest(duplicate=headers):
                self.assertIsNone(_tier_key(
                    {"user_api_key_hash": owner, "headers": headers}, history))
        self.assertIsNone(_tier_key(
            {"user_api_key_hash": owner, "headers": [("x-opencode-session-id", session)]},
            history))

    async def test_tool_continuation_reuses_tier_across_header_case_but_new_task_classifies(self):
        owner, session = "owner-tier-case-continuation", "ses_CaseContinuation"
        ask = {"role": "user", "content": "parent task"}
        fresh = {"role": "user", "content": "independent new task"}
        call = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_read", "type": "function",
             "function": {"name": "read", "arguments": "{}"}}]}
        tool = {"role": "tool", "tool_call_id": "call_read", "content": "fixture"}

        def metadata(header):
            return {"trace_id": "trace-case", "auto_call_id": "call-case",
                    "user_api_key_hash": owner, "headers": {header: session}}

        self.answer.choice = "SIMPLE"
        self.context.metadata = metadata("x-opencode-session-id")
        self.context.raw_messages = [ask]
        self.assertEqual(await classifier.classify(self.context), "SIMPLE")
        self.evaluate.assert_awaited_once()
        self.evaluate.reset_mock()
        self.answer.choice = "REASONING"
        self.context.metadata = metadata("X-OpenCode-Session-ID")
        self.context.raw_messages = [ask, call, tool]
        self.assertEqual(await classifier.classify(self.context), "SIMPLE")
        self.evaluate.assert_not_awaited()
        self.context.raw_messages = [ask, call, tool, fresh]
        self.assertEqual(await classifier.classify(self.context), "REASONING")
        self.evaluate.assert_awaited_once()
        self.assertEqual(self.evaluate.await_args.args[0].state, "independent new task")

    async def test_fresh_prompts_and_uncorrelated_text_classify_normally(self):
        owner, session = "owner-tier-fresh", "ses_fresh"
        self.context.metadata = {"trace_id": "trace-fresh", "auto_call_id": "call-fresh",
                                 "user_api_key_hash": owner,
                                 "headers": {"x-opencode-session-id": session}}
        self.answer.choice = "MEDIUM"
        ask = {"role": "user", "content": "parent design"}
        fresh = {"role": "user", "content": "Fresh worker brief"}
        call, tool = subagent_history(session=session)
        wrapper = {"role": "user", "content": [{"type": "text", "text": background_result(session)}]}
        uncorrelated = {"role": "user", "content": background_result(session)}
        self.context.raw_messages = [ask]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.evaluate.reset_mock()
        self.context.raw_messages = [ask]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.assertEqual(self.evaluate.await_args.args[0].state, "parent design")
        self.evaluate.reset_mock()
        self.context.raw_messages = [ask, call, tool, wrapper]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.evaluate.assert_not_awaited()
        self.evaluate.reset_mock()
        self.context.raw_messages = [ask, call, tool, wrapper, fresh]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.assertEqual(self.evaluate.await_args.args[0].state, "Fresh worker brief")
        self.evaluate.reset_mock()
        self.context.raw_messages = [ask, uncorrelated]
        transcript = deepcopy(self.context.raw_messages)
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.assertEqual(self.evaluate.await_count, 1)
        self.assertEqual(self.evaluate.await_args.args[0].state, background_result(session))
        self.assertEqual(self.context.raw_messages, transcript)

    async def test_matched_routine_traceback_and_hard_case_assignment_states(self):
        from assignment_cases import MATCHED
        routine, trace, multi_file, hard = MATCHED
        for case in (routine, multi_file, hard):
            self.evaluate.reset_mock()
            self.context.raw_messages = [{"role": "user", "content": case.prompt}]
            self.assertEqual(await classifier.classify(self.context), "MEDIUM")
            self.assertEqual(self.evaluate.await_args.args[0].state, case.prompt)
        self.evaluate.reset_mock()
        self.context.raw_messages = [{"role": "user", "content": trace.prompt}]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        state = self.evaluate.await_args.args[0].state
        self.assertLessEqual(len(state), 2400)
        self.assertTrue(state.startswith(routine.prompt))
        self.assertIn("\n…\n", state)
        self.assertTrue(state.endswith("AssertionError: utc_date != date"))
        self.assertNotEqual(state, trace.prompt)

    async def test_trace_correction_stays_current_after_tool_continuation(self):
        from assignment_cases import MATCHED
        routine, trace, _, _ = MATCHED
        self.context.raw_messages = [
            {"role": "user", "content": routine.prompt},
            {"role": "assistant", "content": "Applying the correction."},
            {"role": "user", "content": trace.prompt},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_read", "type": "function",
                 "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_read", "content": "fixture"},
        ]
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.evaluate.assert_awaited_once()
        state = self.evaluate.await_args.args[0].state
        self.assertLessEqual(len(state), 2400)
        self.assertTrue(state.startswith(routine.prompt))
        self.assertTrue(state.endswith("AssertionError: utc_date != date"))

    async def test_ordinary_assignment_after_higher_planning_chooses_current_tier(self):
        owner, session = "owner-after-plan", "ses_after_plan"
        self.context.metadata = {"trace_id": "trace-after-plan", "auto_call_id": "call-after-plan",
                                 "user_api_key_hash": owner,
                                 "headers": {"x-opencode-session-id": session}}
        plan = {"role": "user",
                "content": "Decide the export retention strategy under competing requirements."}
        ordinary = {"role": "user",
                    "content": "In test_export.py replace only the expected header 'date' with 'utc_date'."}
        self.answer.choice = "REASONING"
        self.context.raw_messages = [plan]
        self.assertEqual(await classifier.classify(self.context), "REASONING")
        self.evaluate.reset_mock()
        self.answer.choice = "SIMPLE"
        self.context.raw_messages = [
            plan,
            {"role": "assistant", "content": "Use the approved plan."},
            ordinary,
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_read", "type": "function",
                 "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_read", "content": "fixture"},
        ]
        self.assertEqual(await classifier.classify(self.context), "SIMPLE")
        self.evaluate.assert_awaited_once()
        self.assertEqual(self.evaluate.await_args.args[0].state, ordinary["content"])
        self.evaluate.reset_mock()
        call, tool = subagent_history(session=session)
        wrapper = {"role": "user", "content": [{"type": "text", "text": background_result(session)}]}
        self.context.raw_messages = [
            plan,
            {"role": "assistant", "content": "Use the approved plan."},
            ordinary,
            call,
            tool,
            wrapper,
        ]
        self.assertEqual(await classifier.classify(self.context), "SIMPLE")
        self.evaluate.assert_not_awaited()

    async def test_ordinary_edit_with_long_history_and_uncertain_choice_defaults_to_medium(self):
        from assignment_cases import MATCHED
        routine = MATCHED[0]
        owner = "owner-uncertain-edit"

        def metadata(session):
            return {
                "trace_id": "trace-uncertain-edit",
                "auto_call_id": "call-uncertain-edit",
                "user_api_key_hash": owner,
                "headers": {"x-opencode-session-id": session},
            }

        history = [{"role": "user", "content": routine.prompt}]
        for index in range(64):
            call_id = f"call_exec_{index}"
            history.extend([
                {"role": "assistant", "content": None, "tool_calls": [{
                    "id": call_id, "type": "function",
                    "function": {"name": "read", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": call_id,
                 "content": "traceback\n" + "frame\n" * 120},
            ])
        self.context.raw_messages = history
        self.context.metadata = metadata("ses_uncertain_edit_unknown")
        # Installed JevChoiceAnswer carries choice/probabilities/optional
        # confidence; a choice outside the offered tiers is uncertain.
        self.answer.choice = "UNKNOWN"
        self.answer.probabilities = {}
        self.answer.confidence = None
        self.assertEqual(await classifier.classify(self.context), "MEDIUM")
        self.evaluate.assert_awaited_once()
        request = self.evaluate.await_args.args[0].model_dump(mode="json")
        self.assertEqual(request["state"], routine.prompt)
        self.assertEqual(request["questions"]["tier"], question(True))

        for tier in ("COMPLEX", "REASONING"):
            with self.subTest(tier=tier):
                self.context.metadata = metadata(f"ses_uncertain_edit_{tier.lower()}")
                self.evaluate.reset_mock()
                self.answer.choice = tier
                self.answer.probabilities = {tier: 1.0}
                self.answer.confidence = 1.0
                self.assertEqual(await classifier.classify(self.context), tier)
                self.evaluate.assert_awaited_once()
                self.assertEqual(
                    self.evaluate.await_args.args[0].model_dump(mode="json")["state"],
                    routine.prompt,
                )
                self.evaluate.reset_mock()
                self.answer.choice = "UNKNOWN"
                self.answer.probabilities = {}
                self.answer.confidence = None
                self.assertEqual(await classifier.classify(self.context), tier)
                self.evaluate.assert_not_awaited()
