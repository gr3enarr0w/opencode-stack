"""Medium provider affinity across independent requests and tool turns."""
import unittest
import test_scoped_auto as fixture
from test_parity import USER, TOOL, A, B


class Affinity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = fixture.ScopedAutoTests()
        self.f.setUp()
        self.reset_router()

    def reset_router(self):
        self.router = self.f.make_middleware(self.f.make_router(["MEDIUM"] * 10))

    async def affinity(self, headers, messages=USER):
        f = self.f
        response = await f.request(self.router, f.chat(messages=messages),
                                   headers=headers, auth=f.worker_auth())
        self.assertEqual(f.status(response), 200)
        body = f.relay_payload()[3]
        self.assertEqual(body["model"], "forge-medium")
        return body["extra_headers"]["x-opencode-session"]

    async def test_native_tool_turn_and_restart(self):
        first = await self.affinity(A)
        self.assertRegex(first, r"^forge-[a-f0-9]{32}$")
        self.assertEqual(await self.affinity(A, TOOL), first)
        self.reset_router()
        self.assertEqual(await self.affinity(A), first)
        self.assertNotEqual(await self.affinity(B), first)
        self.f.worker = b"other-worker-key" * 3
        self.reset_router()
        self.assertNotEqual(await self.affinity(A), first)

    async def test_legacy_header_precedence_and_anonymous_isolation(self):
        explicit = [(b"x-forge-session", b"legacy")]
        self.assertEqual(await self.affinity(explicit), await self.affinity(explicit + A))
        self.assertNotEqual(await self.affinity([]), await self.affinity([]))

    async def test_invalid_native_header_denied(self):
        for headers in (A + B, [(b"x-opencode-session-id", b"bad id")]):
            f = self.f
            response = await f.request(self.router, f.chat(), headers=headers,
                                       auth=f.worker_auth())
            self.assertEqual(f.status(response), 403)
        self.assertEqual(self.f.relayed, [])
