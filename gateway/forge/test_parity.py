import json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import test_scoped_auto as fixture
from opencode_stream import StreamFilter

A = [(b"x-opencode-session-id", b"ses_A")]
B = [(b"x-opencode-session-id", b"ses_B")]
USER = [{"role": "user", "content": "synthetic private phrase"}]
TOOL = USER + [
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "read", "arguments": "{}"},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "c1", "content": "private result"},
]


class Parity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = Path(d.name)
        env = patch.dict(os.environ, {"STATE_DIRECTORY": d.name})
        env.start()
        self.addCleanup(env.stop)
        self.f = fixture.ScopedAutoTests()
        self.f.setUp()
        make = self.f.make_middleware

        def tracked(*args, **kwargs):
            middleware = make(*args, **kwargs)
            self.addCleanup(middleware.state.db.close)
            return middleware

        self.f.make_middleware = tracked
        self.calls = []
        self.status = 200
        self.start()

    def start(self):
        self.m = self.f.make_middleware(
            self.f.make_router(["SIMPLE", "MEDIUM"]), self.relay
        )

    async def relay(self, scope, receive, send, body, alias):
        self.calls.append(json.loads(body)["model"])
        await send(
            {"type": "http.response.start", "status": self.status, "headers": []}
        )
        await send({"type": "http.response.body", "body": b"ok"})
        return dict(
            status=self.status,
            completed=self.status == 200,
            cancelled=False,
            usage=None,
            finish_reason="stop",
        )

    async def turn(self, headers=A, msg=USER, lead=False):
        f = self.f
        result = await f.request(
            self.m,
            f.chat(model="gpt-6.2-sol" if lead else "auto", messages=msg),
            headers=headers,
            auth=f.lead_auth() if lead else f.worker_auth(),
        )
        return f.status(result)

    async def test_isolated(self):
        self.assertEqual(await self.turn(), 200)
        self.assertNotEqual(await self.turn(B, TOOL), 200)
        self.assertEqual(len(self.calls), 1)

    async def test_restart(self):
        await self.turn()
        self.start()
        self.assertEqual(await self.turn(A, TOOL), 200)
        self.assertEqual(self.calls, ["gpt-6-luna"] * 2)
        self.assertFalse(self.f.classifier_calls)

    async def test_bad_session(self):
        self.assertEqual(await self.turn(A + B), 403)
        self.assertFalse(self.calls)

    async def test_account_block(self):
        self.status = 401
        self.assertEqual(await self.turn(lead=True), 401)
        self.start()
        self.status = 200
        self.assertNotEqual(await self.turn(lead=True), 200)
        self.assertEqual(len(self.calls), 1)

    async def test_private_meter(self):
        await self.turn()
        db = self.home / "routing-v1.sqlite"
        self.assertTrue(db.exists())
        self.assertEqual(db.stat().st_mode & 0o777, 0o600)
        for term in [b"synthetic private phrase", b"ses_A", self.f.worker]:
            self.assertNotIn(term, db.read_bytes())

    def test_cache(self):
        data = dict(
            prompt_tokens=100,
            total_tokens=110,
            completion_tokens=10,
            prompt_tokens_details={"cached_tokens": 87, "hidden": "bad"},
        )
        self.assertEqual(
            StreamFilter("auto")._usage(data).get("prompt_tokens_details"),
            {"cached_tokens": 87},
        )

    async def probe(self, lead=True, text="Reply OK"):
        f = self.f
        return f.status(
            await f.request(
                self.m,
                dict(
                    model="gpt-6.2-sol" if lead else "auto",
                    messages=[dict(role="user", content=text)],
                    max_tokens=32,
                    stream=True,
                ),
                auth=f.lead_auth() if lead else f.worker_auth(),
                headers=[(b"x-forge-recovery", b"check")],
            )
        )

    async def test_recovery(self):
        self.status = 401
        await self.turn(lead=True)
        self.start()
        self.assertEqual(await self.probe(text="arbitrary"), 403)
        self.assertEqual(await self.probe(False), 409)
        self.assertEqual(len(self.calls), 1)
        self.status = 503
        self.assertEqual(await self.probe(), 503)
        self.assertEqual(await self.turn(lead=True), 401)
        self.status = 200
        self.assertEqual(await self.probe(), 200)
        self.assertEqual(await self.probe(), 409)
        self.assertEqual(await self.turn(lead=True), 200)
        self.assertEqual(len(self.calls), 4)

    async def test_provider_isolation(self):
        self.m = self.f.make_middleware(self.f.make_router(["MEDIUM"]), self.relay)
        self.status = 401
        await self.turn()
        self.status = 200
        self.assertEqual(await self.turn(lead=True), 200)
        self.assertEqual(await self.probe(False), 200)
        self.assertEqual(self.calls, ["forge-medium", "gpt-6.2-sol", "forge-medium"])

    async def test_expired(self):
        await self.turn()
        with patch("route_state.time.time", return_value=9999999999):
            self.assertEqual(await self.turn(A, TOOL), 409)
        self.assertEqual(len(self.calls), 1)

    async def test_no_fallback(self):
        self.status = 503
        self.assertEqual(await self.turn(), 503)
        self.assertEqual(self.calls, ["gpt-6-luna"])
        self.assertEqual(await self.turn(A, TOOL), 409)

    async def test_task_meter(self):
        async def relay(*args):
            result = await self.relay(*args)
            result.update(
                usage=dict(
                    prompt_tokens=100,
                    completion_tokens=4,
                    prompt_tokens_details={"cached_tokens": 80},
                ),
                billing=dict(source="go", allowance=0.02, billed=0.0),
            )
            return result

        self.m = self.f.make_middleware(self.f.make_router(["MEDIUM"]), relay)
        for h in (A, B):
            await self.turn(h + [(b"x-local-task", b"task-1")])
        rows = self.m.state.db.execute(
            "SELECT session,task,model,tier,prompt,output,cache_read,cache_write,allowance,billed FROM attempts ORDER BY id"
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], rows[1][1])
        self.assertNotEqual(rows[0][0], rows[1][0])
        self.assertEqual(
            rows[0][2:], ("forge-medium", "MEDIUM", 100, 4, 80, None, 0.02, 0.0)
        )

    async def test_effort(self):
        await self.turn(lead=True)
        self.assertEqual(self.calls, ["gpt-6.2-sol"])
        self.assertEqual(
            self.m.state.db.execute("SELECT effort FROM attempts").fetchone()[0],
            "medium",
        )
        await self.f.request(
            self.m,
            self.f.chat(model="gpt-6.2-sol", reasoning_effort="high"),
            auth=self.f.lead_auth(),
        )
        self.assertEqual(
            self.m.state.db.execute(
                "SELECT effort FROM attempts ORDER BY id DESC"
            ).fetchone()[0],
            "high",
        )

    def test_unknown_billing(self):
        from route_state import billing

        for x in (
            {},
            {"billing_source": "paid"},
            {"billing_source": "go", "estimated": True},
        ):
            self.assertEqual(billing({"cost": 4, "opencode": x}), {})
        self.assertIsNone(billing({"opencode": {"billing_source": "go"}})["billed"])
        self.assertEqual(
            billing(
                {"opencode": {"billing_source": "go", "allowance": 0.12}, "cost": 0}
            )["billed"],
            0,
        )

    def test_malformed_counts(self):
        raw = dict(
            prompt_tokens=12,
            completion_tokens=1,
            total_tokens=13,
            prompt_tokens_details={"cached_tokens": 13, "cache_creation_tokens": True},
        )
        self.assertNotIn("prompt_tokens_details", StreamFilter("auto")._usage(raw))

    async def test_no_cross_session_on_missing_header(self):
        self.assertEqual(await self.turn([]), 200)
        self.assertEqual(await self.turn([], TOOL), 409)
        self.assertEqual(len(self.calls), 1)

    async def test_relay_stream(self):
        from subscription_routes import SubscriptionRoutes
        from test_opencode_stream import sse, chunk

        calls = []

        async def app(scope, receive, send):
            request = json.loads((await receive())["body"])
            calls.append(request["model"])
            self.assertNotIn("x-local-task", str(scope))
            await send(
                {"type": "http.response.start", "status": self.status, "headers": []}
            )
            if self.status == 401:
                raw = b'{"error":{"code":"invalid_api_key","message":"private"}}'
            else:
                raw = (
                    chunk("ok")
                    + sse(
                        {
                            "choices": [
                                {"index": 0, "delta": {}, "finish_reason": "stop"}
                            ]
                        }
                    )
                    + sse(
                        {
                            "choices": [],
                            "usage": {
                                "prompt_tokens": 81,
                                "completion_tokens": 4,
                                "total_tokens": 85,
                                "prompt_tokens_details": {"cached_tokens": 53},
                                "opencode": {"billing_source": "go", "allowance": 0.02},
                                "cost": 0.01,
                            },
                        }
                    )
                    + b"data: [DONE]\n\n"
                )
            await send({"type": "http.response.body", "body": raw, "more_body": False})

        m = SubscriptionRoutes(
            app,
            b"a" * 32,
            b"b" * 32,
            b"c" * 32,
            self.f.make_router(["MEDIUM"]),
            lambda app: app,
        )
        self.addCleanup(m.routes.state.db.close)

        async def call():
            return await self.f.request(
                m,
                self.f.chat(),
                auth=b"Bearer " + b"b" * 32,
                headers=A + [(b"x-local-task", b"task-a")],
            )

        received = await call()
        self.assertEqual(self.f.status(received), 200)
        self.assertIn(b"cached_tokens", self.f.body(received))
        self.assertNotIn(b"allowance", self.f.body(received))
        self.assertEqual(
            m.routes.state.db.execute(
                "select cache_read,allowance,billed,completed from attempts"
            ).fetchone(),
            (53, 0.02, 0.01, 1),
        )
        self.status = 401
        for _ in range(2):
            denied = await self.f.request(
                m,
                self.f.chat(model="gpt-6.2-sol"),
                auth=b"Bearer " + b"a" * 32,
                headers=A,
            )
            self.assertEqual(self.f.status(denied), 401)
            self.assertNotIn(b"private", self.f.body(denied))
        self.assertEqual(calls, ["forge-medium", "gpt-6.2-sol"])

    def test_storage_restrictions(self):
        from route_state import State

        with (
            tempfile.TemporaryDirectory() as t,
            patch.dict(os.environ, {"STATE_DIRECTORY": t}),
        ):
            p = Path(t)
            (p / "routing-v1.sqlite").symlink_to(self.home / "routing-v1.sqlite")
            with self.assertRaises(OSError):
                State()
            p.chmod(0o755)
            with self.assertRaises(ValueError):
                State()

    async def test_bad_recovery_cannot_change_scope(self):
        self.status = 401
        await self.turn(lead=True)
        recovery = self.f.chat(
            model="gpt-6.2-sol",
            messages=[dict(role="user", content="Reply OK")],
            max_tokens=32,
            tools=[],
        )
        sent = await self.f.request(
            self.m,
            recovery,
            auth=self.f.lead_auth(),
            headers=[(b"x-forge-recovery", b"check")],
        )
        self.assertEqual(self.f.status(sent), 403)
        self.assertEqual(len(self.calls), 1)

    async def test_stream_abort_does_not_pin(self):
        async def incomplete(*args):
            return dict(status=200, completed=False, cancelled=True, usage=None)

        self.m = self.f.make_middleware(self.f.make_router(["MEDIUM"]), incomplete)
        await self.turn()
        self.assertEqual(await self.turn(A, TOOL), 409)
