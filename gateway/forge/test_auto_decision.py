import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from auto_decision import AutoDecision, DecisionError, TIER_MODELS, API_BASE, MODEL


def result(tier):
    return SimpleNamespace(answers={"tier": SimpleNamespace(choice=tier)})


def turns(*texts):
    return [{"role":"user","content":text} for text in texts]


class Decisions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = AsyncMock()
        self.router = AutoDecision(lambda msgs: (msgs, False, False),
                                   lambda m: m["content"], lambda resume: {"resume":resume},
                                   self.calls)

    async def test_current_only(self):
        for tier, model in TIER_MODELS.items():
            self.calls.reset_mock()
            self.calls.return_value = result(tier)
            self.assertEqual(await self.router.decide(turns("old", "new")), model)
            self.calls.assert_awaited_once_with(model=MODEL, api_base=API_BASE, state="new",
                questions={"tier":{"resume":True}}, timeout=10, num_retries=0)

    async def test_resume(self):
        self.calls.side_effect = [result("RESUME"), result("COMPLEX")]
        self.assertEqual((await self.router.decide(turns("original","yes"))).tier,"COMPLEX")
        self.assertEqual(self.calls.await_args.kwargs["state"],"original")
        self.assertFalse(self.calls.await_args.kwargs["questions"]["tier"]["resume"])

    async def test_ambiguous(self):
        self.calls.return_value = result("RESUME")
        for msgs in [turns("yes"),turns("one","two","yes")]:
            self.assertEqual((await self.router.decide(msgs)).tier,"MEDIUM")
        self.assertEqual(self.calls.await_count,2)

    async def test_uncertain(self):
        for choice in ["unknown",None,""]:
            self.calls.return_value = result(choice)
            self.assertEqual((await self.router.decide(turns("new"))).tier,"MEDIUM")

    async def test_fail_closed(self):
        for response in [None,{},SimpleNamespace(answers={})]:
            self.calls.return_value = response
            with self.assertRaises(DecisionError):
                await self.router.decide(turns("private"))
        self.calls.side_effect = TimeoutError("private")
        with self.assertRaises(DecisionError) as failure:
            await self.router.decide(turns("private"))
        self.assertNotIn("private",str(failure.exception))

    async def test_tool(self):
        for flags in [(True,False),(False,True)]:
            self.router.history = lambda msgs: (msgs,*flags)
            with self.assertRaises(DecisionError):
                await self.router.decide(turns("new"))
            self.assertEqual((await self.router.decide(turns("new"),confirmed_tier="SIMPLE")).tier,"SIMPLE")
        self.calls.assert_not_awaited()

    async def test_invalid_tail(self):
        with self.assertRaises(DecisionError):
            await self.router.decide(turns("new")+[{"role":"tool"}])
        self.calls.assert_not_awaited()
