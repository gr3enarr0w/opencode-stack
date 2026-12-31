import json, unittest
from unittest.mock import patch
from subscription_routes import SubscriptionRoutes
import test_scoped_auto as fixture


class Failover(unittest.IsolatedAsyncioTestCase):
    async def run_case(self, tier, status=503, lead=False, **extra):
        f = fixture.ScopedAutoTests()
        f.setUp()
        f.lead = b"l" * 32
        f.worker = b"w" * 32
        calls = []

        async def app(scope, receive, send):
            obj = json.loads((await receive())["body"])
            calls.append(obj)
            code = status if len(calls) == 1 else 200
            await send(dict(type="http.response.start", status=code, headers=[]))
            data = (
                b'{"error":"secret"}'
                if code != 200
                else b'data: {"choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            )
            await send(dict(type="http.response.body", body=data, more_body=False))

        async def consult(model, messages):
            calls.append(dict(model=model))
            return "OK"

        route = SubscriptionRoutes(
            app, f.lead, f.worker, b"m" * 32, f.make_router([tier]), lambda x: x
        )
        model = (
            {"COMPLEX": "gpt-6.2-sol", "REASONING": "gpt-6.3-astra"}[tier]
            if lead
            else "auto"
        )
        with patch("subscription_routes.consult", consult, create=True):
            sent = await f.request(
                route,
                f.chat(model=model, **extra),
                auth=f.lead_auth() if lead else f.worker_auth(),
            )
        self.assertEqual(sum(x["type"] == "http.response.start" for x in sent), 1)
        self.assertNotIn(b"secret", f.body(sent))
        return calls, f.status(sent), f.body(sent)

    async def test_routes(self):
        for tier, first, second in [
            ("SIMPLE", "gpt-6-luna", "forge-medium"),
            ("MEDIUM", "forge-medium", "gpt-6.1-terra"),
            ("COMPLEX", "gpt-6.2-sol", "claude-sonnet-5-5"),
            ("REASONING", "gpt-6.3-astra", "claude-opus-5-5"),
        ]:
            for lead in [False, True] if "claude" in second else [False]:
                with self.subTest(tier=tier, lead=lead):
                    calls, status, body = await self.run_case(
                        tier, lead=lead, reasoning_effort="medium"
                    )
                    self.assertEqual([x["model"] for x in calls], [first, second])
                    self.assertEqual(status, 200)
                    self.assertEqual(body.count(b"[DONE]"), 1)
                    self.assertIn(b"OK", body)
                    self.assertNotIn(second.encode(), body)
                    if tier == "SIMPLE":
                        self.assertEqual(calls[1]["reasoning_effort"], "low")
                    if tier == "MEDIUM":
                        self.assertEqual(calls[1]["reasoning_effort"], "medium")

    async def test_no_retry(self):
        for code in (200, 400, 401, 403, 409, 413, 422):
            calls, status, _ = await self.run_case("SIMPLE", code)
            self.assertEqual((len(calls), status), (1, code))

    async def test_no_claude_tool_replay(self):
        from test_opencode_stream import TOOL

        calls, status, _ = await self.run_case(
            "COMPLEX", tools=[TOOL], tool_choice="required"
        )
        self.assertEqual((len(calls), status), (1, 503))

    async def test_peer(self):
        import consult_peer
        from types import SimpleNamespace

        with (
            patch(
                "consult_peer.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=60323)
            ),
            patch("consult_peer.subprocess.run") as proc,
        ):
            with self.assertRaises(PermissionError):
                consult_peer.handle(42, b"check\n")
            self.assertEqual(consult_peer.handle(60323, b"check\n"), "ready")
            for model in ["claude-sonnet-5-5", "claude-opus-5-5"]:
                with self.assertRaises(ValueError):
                    consult_peer.handle(
                        60323,
                        json.dumps(
                            dict(
                                model=model, messages=[{"role": "tool", "content": "x"}]
                            )
                        ),
                    )
                proc.return_value.stdout = b'{"text":"OK"}'
                self.assertEqual(
                    consult_peer.handle(
                        60323,
                        json.dumps(
                            dict(
                                model=model,
                                messages=[{"role": "user", "content": "ok"}],
                            )
                        ),
                    ),
                    "OK",
                )
                self.assertEqual(
                    json.loads(proc.call_args.kwargs["input"])["model"], model
                )
            self.assertEqual(proc.call_count, 2)

    async def test_outages(self):
        for tier, expected in [
            ("SIMPLE", "forge-medium"),
            ("MEDIUM", "gpt-6.1-terra"),
            ("COMPLEX", "claude-sonnet-5-5"),
            ("REASONING", "claude-opus-5-5"),
        ]:
            for code in (429, 502, 503, 504):
                with self.subTest(tier=tier, code=code):
                    calls, status, _ = await self.run_case(tier, code)
                    self.assertEqual((len(calls), status), (2, 200))
                    self.assertEqual(calls[-1]["model"], expected)

    async def test_no_claude_replay_of_tool_history(self):
        from test_parity import TOOL

        for tier in ("COMPLEX", "REASONING"):
            with self.subTest(tier=tier):
                calls, status, _ = await self.run_case(tier, lead=True, messages=TOOL)
                self.assertEqual((len(calls), status), (1, 503))

    async def test_block_and_cancel(self):
        for cancel, blocked in ((True, False), (False, True), (False, False)):
            route = SubscriptionRoutes.__new__(SubscriptionRoutes)
            route.master = b"m" * 32
            route.app = object()
            from unittest.mock import Mock, AsyncMock

            route.routes = Mock()
            route.routes.state.blocked.return_value = 123 if blocked else None

            async def failed(app, scope, receive, send, body, alias):
                await send(dict(type="http.response.start", status=503))
                await send(dict(type="http.response.body", body=b"err"))
                return dict(status=503, cancelled=cancel)

            with patch("subscription_routes.relay_stream", side_effect=failed) as relay:
                await route.relay(
                    dict(recovery_probe=not (cancel or blocked)),
                    None,
                    AsyncMock(),
                    b'{"model":"gpt-6-luna"}',
                    "auto",
                )
                self.assertEqual(relay.await_count, 1)

    async def test_no_replay_after_stream_begins(self):
        from unittest.mock import AsyncMock

        route = SubscriptionRoutes.__new__(SubscriptionRoutes)
        route.master = b"m" * 32
        route.app = object()

        async def partial(app, scope, receive, send, body, alias):
            await send(dict(type="http.response.start", status=200))
            await send(dict(type="http.response.body", body=b"first", more_body=True))
            return dict(status=503, cancelled=False)

        with patch("subscription_routes.relay_stream", side_effect=partial) as relay:
            await route.relay({}, None, AsyncMock(), b'{"model":"gpt-6-luna"}', "auto")
            self.assertEqual(relay.await_count, 1)
