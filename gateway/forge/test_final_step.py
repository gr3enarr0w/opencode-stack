import unittest
import test_scoped_auto as base
from scoped_auto import LEAD_ALIASES

MARKER = {
    "role": "assistant",
    "content": "This is your last step: tools won't run. Reply with what you did, what's left, and what to do next.",
}
TOOLS = [
    {"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}
]


class LastStep(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = base.ScopedAutoTests()
        self.f.setUp()
        self.m = self.f.make_middleware(self.f.make_router(["COMPLEX"]))
        self.user = [{"role": "user", "content": "read fixture"}]
        self.turn = self.user + [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "id1",
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "id1", "content": "fixture result"},
        ]

    async def send_turn(self, messages, expected=200, lead=False, **kw):
        f = self.f
        data = f.chat(
            model=LEAD_ALIASES[0] if lead else "auto",
            messages=messages,
            tools=TOOLS,
            **kw,
        )
        before = len(f.relayed)
        sent = await f.request(
            self.m, data, auth=f.lead_auth() if lead else f.worker_auth()
        )
        self.assertEqual(f.status(sent), expected)
        self.assertEqual(len(f.relayed), before + int(expected == 200))
        if expected == 200 and messages[-1] == MARKER:
            body = f.relay_payload()[3]
            self.assertEqual(body["messages"][-1], dict(MARKER, role="user"))
            self.assertNotIn("tools", body)
            self.assertNotIn("tool_choice", body)
            self.assertNotIn("parallel_tool_calls", body)
            self.assertEqual(body["model"], "gpt-6.2-sol")

    async def test_confirmed_auto(self):
        await self.send_turn(self.user)
        await self.send_turn(
            self.turn + [MARKER], tool_choice="auto", parallel_tool_calls=True
        )
        self.assertEqual(len(self.f.classifier_calls), 1)

    async def test_direct_lead(self):
        await self.send_turn(self.turn + [MARKER], lead=True)
        self.assertEqual(self.f.classifier_calls, [])

    async def test_first_and_last(self):
        await self.send_turn(self.user + [MARKER])
        self.assertEqual(len(self.f.classifier_calls), 1)

    async def test_no_bypass(self):
        await self.send_turn(self.turn + [MARKER], 403)
        await self.send_turn(self.user)
        for tail in (dict(MARKER, content="different"), dict(MARKER, extra=True)):
            await self.send_turn(self.turn + [tail], 403)
        await self.send_turn([MARKER], 403)
        await self.send_turn(self.user + [MARKER, MARKER], 403)
        await self.send_turn(self.user + [MARKER], 403, tool_choice="required")
        await self.send_turn(self.user + [MARKER], 403, max_tokens=32001)
        await self.send_turn(self.user + [MARKER], 403, tools_invalid=True)
        await self.send_turn(
            self.turn + [{"role": "user", "content": "other"}, MARKER], 403
        )
