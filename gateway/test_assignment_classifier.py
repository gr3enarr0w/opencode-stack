"""Local assignment boundary and attribution checks."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from assignment_classifier import classifier, stamp
from assignment_rubric import question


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
            "state": "Implement this\nand test it", "model": "chosen", "questions": {"tier": question()}})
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
        self.answer.choice = "RESUME"
        self.assertIsNone(await classifier.classify(self.context))
        state = self.evaluate.await_args.args[0].state
        self.assertLessEqual(len(state), 2400)
        self.assertTrue(state.startswith("start") and state.endswith("end"))

    async def test_stamp_overrides_supplied_id(self):
        data = {"model": "auto", "litellm_call_id": "actual", "metadata": {"auto_call_id": "spoof"}}
        result = await stamp.async_pre_call_hook(None, None, data, "completion")
        self.assertEqual(result["metadata"]["auto_call_id"], "actual")
