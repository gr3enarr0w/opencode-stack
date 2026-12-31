"""Per-attempt ASGI isolation. All responses are synthetic, even with LiteLLM installed."""
import json
import unittest
from unittest.mock import patch

import test_scoped_auto as fixture
from subscription_routes import SubscriptionRoutes
from test_opencode_stream import TOOL

try:
    import litellm
except ModuleNotFoundError as exc:
    if exc.name != "litellm":
        raise
    litellm = None

ROUTES = (
    ("SIMPLE", "gpt-6-luna", "forge-medium"),
    ("MEDIUM", "forge-medium", "gpt-6.1-terra"),
    ("COMPLEX", "gpt-6.2-sol", "claude-sonnet-5-5"),
    ("REASONING", "gpt-6.3-astra", "claude-opus-5-5"),
)
OK = b'data: {"choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'


class AttemptScope(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, tier, app, **extra):
        f = fixture.ScopedAutoTests()
        f.setUp()
        route = SubscriptionRoutes(app, b"l" * 32, b"w" * 32, b"m" * 32,
                                   f.make_router([tier]), lambda inner: inner)
        f.worker = b"w" * 32
        response = await f.request(route, f.chat(**extra), auth=f.worker_auth(),
                                   headers=[(b"x-opencode-session-id", b"ses_fixture")])
        return f.status(response), f.body(response)

    async def test_isolated_scopes_and_headers_on_every_edge(self):
        from subscription_routes import relay_stream

        for tier, source, target in ROUTES:
            with self.subTest(tier=tier):
                scopes, calls, lengths, cached = [], [], [], []

                async def intercept(app, scope, receive, send, body, alias):
                    scopes.append(scope)
                    calls.append(json.loads(body))
                    cached.append("parsed_body" in scope or "endpoint" in scope)
                    lengths.append((int(dict(scope["headers"])[b"content-length"]), len(body)))
                    # Model LiteLLM's parsed body cache and Starlette's header rebinding.
                    scope["parsed_body"] = calls[-1]
                    scope["endpoint"] = "already-routed"
                    scope["headers"] = list(scope["headers"])
                    return await relay_stream(app, scope, receive, send, body, alias)

                async def provider(scope, receive, send):
                    code = 429 if len(calls) == 1 else 200
                    await send(dict(type="http.response.start", status=code, headers=[]))
                    await send(dict(type="http.response.body", body=OK if code == 200 else b"{}"))

                with patch("subscription_routes.relay_stream", intercept), patch(
                    "subscription_routes.consult", return_value="OK"
                ) as consult:
                    status, body = await self.exercise(tier, provider, reasoning_effort="medium")
                self.assertEqual(status, 200)
                self.assertEqual(body.count(b"[DONE]"), 1)
                self.assertEqual([c["model"] for c in calls], [source, target])
                self.assertEqual(cached, [False, False])
                self.assertIsNot(scopes[0], scopes[1])
                self.assertTrue(all(actual == expected for actual, expected in lengths))
                if tier in ("COMPLEX", "REASONING"):
                    consult.assert_awaited_once_with(target, calls[0]["messages"])
                else:
                    consult.assert_not_called()

    @unittest.skipIf(litellm is None, "run with the deployed LiteLLM venv")
    async def test_real_litellm_parser_sees_new_body_and_length(self):
        from fastapi import FastAPI, Request, Response
        from litellm.proxy.common_utils.http_parsing_utils import read_request_body

        for tier, source, target in ROUTES[:2]:
            for code in (200, 403, 429):
                with self.subTest(tier=tier, fallback_status=code):
                    app = FastAPI()
                    calls = []

                    @app.post("/v1/chat/completions")
                    async def capture(request: Request):
                        raw = await request.body()
                        parsed = await read_request_body(request)
                        calls.append((parsed, json.loads(raw), len(raw), int(request.headers["content-length"])))
                        status = 429 if len(calls) == 1 else code
                        return Response(OK if status == 200 else b'{"error":{"type":"rate_limit_error"}}',
                                        status_code=status, media_type="text/event-stream")

                    status, body = await self.exercise(tier, app, tools=[TOOL], reasoning_effort="medium")
                    self.assertEqual(status, code)
                    self.assertEqual([c[0]["model"] for c in calls], [source, target])
                    for parsed, raw, length, advertised in calls:
                        self.assertEqual(parsed, raw)
                        self.assertEqual(length, advertised)
                        self.assertEqual(parsed["tools"], [TOOL])
                        if parsed["model"] == "forge-medium":
                            self.assertEqual(parsed["reasoning_effort"], "low")
                            self.assertRegex(parsed["extra_headers"]["x-opencode-session"], "^forge-[0-9a-f]{32}$")
                        else:
                            self.assertEqual(parsed["reasoning_effort"], "medium")
                            self.assertNotIn("extra_headers", parsed)
                    self.assertEqual(body.count(b"[DONE]"), int(code == 200))
