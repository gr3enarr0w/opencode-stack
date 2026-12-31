"""Synthetic, isolated tests for the scoped Auto gateway middleware."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from auto_decision import AutoDecision, DecisionError
from scoped_auto import (CACHE_MAX, CACHE_TTL, LEAD_ALIASES, ScopedAuto,
                         WORKER_ALIASES)


class ScopedAutoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.lead = b"lead-key-synthetic"
        self.worker = b"worker-key-synthetic"
        self.relayed = []
        self.classifier_calls = []
        self.inner = []
        self.choices = []

    def history(self, messages):
        users = [m for m in messages if m["role"] == "user"]
        continuation = any(m["role"] == "tool" for m in messages)
        return users, False, continuation

    def make_router(self, choices=(), history=None):
        self.choices = list(choices)
        self.classifier_calls = []

        async def classify(**kwargs):
            self.classifier_calls.append(kwargs)
            choice = self.choices.pop(0) if self.choices else "SIMPLE"
            return SimpleNamespace(
                answers={"tier": SimpleNamespace(choice=choice)})

        return AutoDecision(history or self.history,
                            lambda message: message["content"],
                            lambda resume: {"resume": resume}, classify)

    def make_middleware(self, router, relay=None):
        self.relayed = []

        async def default_relay(scope, receive, send, body, alias):
            self.relayed.append((scope, body, alias))
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream")]})
            await send({"type": "http.response.body", "body": b"ok",
                        "more_body": False})

        async def inner(scope, receive, send):
            self.inner.append(scope)
            await send({"type": "http.response.start", "status": 401,
                        "headers": []})
            await send({"type": "http.response.body", "body": b"inner"})

        return ScopedAuto(inner, self.lead, self.worker, router,
                          default_relay if relay is None else relay)

    def chat(self, model="auto", messages=None, **extra):
        if messages is None:
            messages = [{"role": "user", "content": "hello"}]
        obj = {"model": model, "messages": messages, "max_tokens": 256,
               "stream": True}
        obj.update(extra)
        return obj

    def lead_auth(self):
        return b"Bearer " + self.lead

    def worker_auth(self):
        return b"Bearer " + self.worker

    async def request(self, mw, payload=None, *, auth=None, auths=None,
                      method="POST", path="/v1/chat/completions", query=b"",
                      headers=()):
        all_headers = list(headers)
        if auths is not None:
            all_headers = [(b"authorization", value) for value in auths]
            all_headers += list(headers)
        elif auth is not None:
            all_headers = [(b"authorization", auth)] + all_headers
        scope = {"type": "http", "method": method, "path": path,
                 "query_string": query, "headers": all_headers}
        if payload is None:
            raw = b""
        elif isinstance(payload, (bytes, bytearray)):
            raw = bytes(payload)
        else:
            raw = json.dumps(payload).encode()
        events = [{"type": "http.request", "body": raw, "more_body": False}]

        async def receive():
            if events:
                return events.pop(0)
            await asyncio.Event().wait()

        sent = []

        async def send(event):
            sent.append(event)

        await mw(scope, receive, send)
        self.last_scope = scope
        return sent

    @staticmethod
    def status(sent):
        return sent[0]["status"] if sent else None

    @staticmethod
    def body(sent):
        return b"".join(event.get("body", b"") for event in sent
                        if event.get("type") == "http.response.body")

    def relay_payload(self, index=-1):
        scope, body, alias = self.relayed[index]
        return scope, body, alias, json.loads(body)

    def assert_sanitized(self, sent, *secrets):
        raw = repr(sent).encode()
        for secret in secrets:
            self.assertNotIn(secret, raw)
        for secret in (self.lead, self.worker):
            self.assertNotIn(secret, raw)

    async def test_constructor_requires_distinct_bytes_keys(self):
        app = lambda scope, receive, send: None
        router = self.make_router()
        relay = lambda *args: None
        for lead, worker in [(b"same", b"same"), (b"", b"worker"),
                             (b"lead", b""), ("lead", b"worker"),
                             (b"lead", "worker"), (None, b"worker"),
                             (b"lead", None)]:
            with self.subTest(lead=lead, worker=worker), \
                    self.assertRaises(ValueError):
                ScopedAuto(app, lead, worker, router, relay)
        with self.assertRaises(ValueError):
            ScopedAuto(app, b"lead", b"worker", object(), relay)
        with self.assertRaises(ValueError):
            ScopedAuto(app, b"lead", b"worker", router, None)

    async def test_unmatched_auth_and_non_http_pass_unchanged(self):
        router = self.make_router()
        mw = self.make_middleware(router)
        sent = await self.request(mw, self.chat(), auth=b"Bearer other",
                                  query=b"x=1", path="/not-our-path")
        self.assertEqual(self.status(sent), 401)
        self.assertIs(self.inner[-1], self.last_scope)
        self.assertEqual(self.relayed, [])
        sent = await self.request(mw, self.chat())
        self.assertEqual(self.status(sent), 401)
        self.assertIs(self.inner[-1], self.last_scope)
        self.assertEqual(self.relayed, [])
        calls = []

        async def app(scope, receive, send):
            calls.append(scope)

        async def receive():
            return {}

        async def send(event):
            pass

        scope = {"type": "lifespan"}
        middleware = ScopedAuto(app, self.lead, self.worker, router,
                                lambda *args: None)
        await middleware(scope, receive, send)
        self.assertEqual(calls, [scope])

    async def test_duplicate_auth_and_url_or_path_denials(self):
        router = self.make_router()
        mw = self.make_middleware(router)
        for auths in ([self.lead_auth(), self.lead_auth()],
                      [self.worker_auth(), self.worker_auth()],
                      [self.lead_auth(), self.worker_auth()],
                      [self.lead_auth(), b"Bearer other"]):
            sent = await self.request(
                mw, self.chat(model="gpt-6.2-sol"), auths=auths)
            self.assertEqual(self.status(sent), 401)
            self.assertEqual(self.inner, [])
            self.assertEqual(self.relayed, [])
            self.assert_sanitized(sent)
        cases = [
            ("GET", "/v1/models", b"x=1"),
            ("POST", "/v1/chat/completions", b"x=1"),
            ("POST", "/v1/chat/completions/", b""),
            ("GET", "/v1/models/", b""),
            ("PUT", "/v1/models", b""),
            ("GET", "/v1/chat/completions", b""),
            ("POST", "/v1/models", b""),
        ]
        for method, path, query in cases:
            with self.subTest(method=method, path=path, query=query):
                sent = await self.request(
                    mw, self.chat(), auth=self.lead_auth(), method=method,
                    path=path, query=query)
                self.assertEqual(self.status(sent), 403)
                self.assertEqual(self.inner, [])
                self.assertEqual(self.relayed, [])

    async def test_models_and_scoped_alias_separation(self):
        router = self.make_router()
        mw = self.make_middleware(router)
        sent = await self.request(mw, auth=self.lead_auth(), method="GET",
                                  path="/v1/models")
        self.assertEqual(self.status(sent), 200)
        lead_models = {item["id"] for item in
                       json.loads(self.body(sent))["data"]}
        self.assertEqual(lead_models, set(LEAD_ALIASES))
        sent = await self.request(mw, auth=self.worker_auth(), method="GET",
                                  path="/v1/models")
        self.assertEqual(self.status(sent), 200)
        worker_models = {item["id"] for item in
                         json.loads(self.body(sent))["data"]}
        self.assertEqual(worker_models, set(WORKER_ALIASES))
        self.assertEqual(self.relayed, [])
        for model in ("auto", "gpt-6-luna", "forge-medium"):
            sent = await self.request(
                mw, self.chat(model=model), auth=self.lead_auth())
            self.assertEqual(self.status(sent), 403)
        for model in ("gpt-6.2-sol", "gpt-6.3-astra", "gpt-6-luna",
                      "forge-medium"):
            sent = await self.request(
                mw, self.chat(model=model), auth=self.worker_auth())
            self.assertEqual(self.status(sent), 403)
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.classifier_calls, [])

    async def test_lead_direct_route_clean_relay_scope_and_effort(self):
        router = self.make_router()
        mw = self.make_middleware(router)
        headers = [(b"x-forge-session", b"work_1"),
                   (b"x-api-key", b"secret-api-key"),
                   (b"cookie", b"secret-cookie"),
                   (b"content-type", b"application/json")]
        sent = await self.request(
            mw, self.chat(model="gpt-6.3-astra", reasoning_effort="medium",
                          max_tokens=512),
            auth=self.lead_auth(), headers=headers)
        self.assertEqual(self.status(sent), 200)
        self.assertEqual(len(self.relayed), 1)
        scope, raw, alias, body = self.relay_payload()
        self.assertEqual(alias, "gpt-6.3-astra")
        self.assertEqual(body["model"], "gpt-6.3-astra")
        self.assertEqual(body["reasoning_effort"], "medium")
        self.assertEqual(body["max_tokens"], 512)
        self.assertIs(body["stream"], True)
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertEqual(body["messages"],
                         [{"role": "user", "content": "hello"}])
        self.assertRegex(body["extra_headers"]["x-opencode-session"],
                         r"^forge-[0-9a-f]{32}$")
        self.assertNotIn(b"work_1", raw)
        self.assertEqual(scope["method"], "POST")
        self.assertEqual(scope["path"], "/v1/chat/completions")
        self.assertEqual(scope["headers"],
                         [(b"content-type", b"application/json")])
        self.assert_sanitized(sent, b"work_1", b"secret-api-key",
                              b"secret-cookie")
        self.assertNotIn(self.lead, repr(scope).encode())
        self.assertNotIn(self.lead, raw)
        self.assertEqual(self.classifier_calls, [])
        for effort in ("low", "medium", "high"):
            sent = await self.request(
                mw, self.chat(model="gpt-6.2-sol", reasoning_effort=effort),
                auth=self.lead_auth())
            self.assertEqual(self.status(sent), 200)
            self.assertEqual(self.relay_payload()[-1]["reasoning_effort"],
                             effort)
        for effort in ("max", "xhigh", "none"):
            sent = await self.request(
                mw, self.chat(model="gpt-6.2-sol",
                              reasoning_effort=effort),
                auth=self.lead_auth())
            self.assertEqual(self.status(sent), 403)
        self.assertEqual(len(self.relayed), 4)

    async def test_validation_extra_params_and_size_limit(self):
        router = self.make_router(["MEDIUM"])
        mw = self.make_middleware(router)
        for key, value in [("api_key", "other"), ("api_base", "http://x"),
                           ("num_retries", 1), ("fallbacks", []),
                           ("extra_headers", {}), ("stream", False),
                           ("reasoning_effort", "max"),
                           ("thinking", {"type": "enabled"})]:
            with self.subTest(key=key):
                payload = self.chat(model="auto")
                if key == "stream":
                    payload["stream"] = value
                else:
                    payload[key] = value
                sent = await self.request(mw, payload,
                                          auth=self.worker_auth())
                self.assertEqual(self.status(sent), 403)
        bad_payloads = [
            b"{",
            b'{"model":"auto","model":"auto","messages":[{"role":"user","content":"x"}],"stream":true}',
            b"[]",
            self.chat(messages=[]),
            self.chat(messages=[{"role": "assistant", "content": "x"}]),
            self.chat(messages=[{"role": "user", "content": "x",
                                 "url": "remote"}]),
            self.chat(tools=[{"type": "mcp", "name": "private"}]),
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                sent = await self.request(mw, payload,
                                          auth=self.worker_auth())
                self.assertEqual(self.status(sent), 403)
        sent = await self.request(
            mw, self.chat(), auth=self.worker_auth(),
            headers=[(b"x-forge-session", b"a"),
                     (b"x-forge-session", b"b")])
        self.assertEqual(self.status(sent), 403)
        sent = await self.request(mw, b"x" * (1024 * 1024 + 1),
                                  auth=self.worker_auth())
        self.assertEqual(self.status(sent), 413)
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.classifier_calls, [])

    async def test_worker_auto_routing_and_medium_mapping(self):
        router = self.make_router(["MEDIUM", "SIMPLE", "COMPLEX", "REASONING"])
        mw = self.make_middleware(router)
        cases = [
            ("medium task", "medium", "forge-medium", "low"),
            ("simple task", "medium", "gpt-6-luna", "medium"),
            ("complex task", "high", "gpt-6.2-sol", "high"),
            ("reasoning task", "low", "gpt-6.3-astra", "low"),
        ]
        for text, effort, model, expected_effort in cases:
            with self.subTest(text=text):
                sent = await self.request(
                    mw, self.chat(model="auto", messages=[
                        {"role": "user", "content": text}],
                        reasoning_effort=effort),
                    auth=self.worker_auth())
                self.assertEqual(self.status(sent), 200)
                scope, raw, alias, body = self.relay_payload()
                self.assertEqual(alias, "auto")
                self.assertEqual(body["model"], model)
                self.assertEqual(body["reasoning_effort"], expected_effort)
                self.assertEqual(scope["headers"],
                                 [(b"content-type", b"application/json")])
        self.assertEqual(len(self.classifier_calls), 4)
        self.assertEqual([call["state"] for call in self.classifier_calls],
                         [text for text, *_ in cases])
        self.assertTrue(all(
            call["questions"] == {"tier": {"resume": True}}
            for call in self.classifier_calls))

    async def test_tool_continuation_uses_confirmed_cache_and_rejects_new_input(self):
        router = self.make_router(["COMPLEX"])
        mw = self.make_middleware(router)
        sent = await self.request(
            mw, self.chat(model="auto", messages=[
                {"role": "user", "content": "build it"}]),
            auth=self.worker_auth())
        self.assertEqual(self.status(sent), 200)
        self.assertEqual(self.relay_payload()[2], "auto")
        self.assertEqual(self.relay_payload()[3]["model"], "gpt-6.2-sol")
        tool_turn = [
            {"role": "user", "content": "build it"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "read_file",
                              "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "result"},
        ]
        sent = await self.request(
            mw, self.chat(model="auto", messages=tool_turn),
            auth=self.worker_auth())
        self.assertEqual(self.status(sent), 200)
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual(self.relay_payload()[2], "auto")
        self.assertEqual(self.relay_payload()[3]["model"], "gpt-6.2-sol")
        self.assertEqual(len(self.classifier_calls), 1)
        mixed = tool_turn + [{"role": "user", "content": "new instruction"}]
        sent = await self.request(
            mw, self.chat(model="auto", messages=mixed),
            auth=self.worker_auth())
        self.assertEqual(self.status(sent), 403)
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual(len(self.classifier_calls), 1)
        missing = [
            {"role": "user", "content": "never classified"},
            tool_turn[1],
            tool_turn[2],
        ]
        sent = await self.request(
            mw, self.chat(model="auto", messages=missing),
            auth=self.worker_auth())
        self.assertEqual(self.status(sent), 403)
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual(len(self.classifier_calls), 1)
        self.assert_sanitized(sent, b"never classified")

    async def test_continuation_requires_matching_confirmation(self):
        router = self.make_router(["COMPLEX"])
        mw = self.make_middleware(router)
        sent = await self.request(
            mw, self.chat(model="auto", messages=[
                {"role": "user", "content": "task"}]),
            auth=self.worker_auth())
        self.assertEqual(self.status(sent), 200)
        self.assertEqual(len(self.relayed), 1)

        class Permissive:
            def __init__(self, source):
                self.source = source

            async def decide(self, messages, confirmed_tier=None):
                return SimpleNamespace(model="gpt-6-luna", tier="SIMPLE",
                                       source=self.source)

        tool_turn = [
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "read_file",
                              "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "result"},
        ]
        for source in ("continuation", "classified"):
            with self.subTest(source=source):
                mw.router = Permissive(source)
                sent = await self.request(
                    mw, self.chat(model="auto", messages=tool_turn),
                    auth=self.worker_auth())
                self.assertEqual(self.status(sent), 403)
                self.assertEqual(len(self.relayed), 1)
        fresh = [{"role": "user", "content": "fresh task"}]
        mw.router = Permissive("continuation")
        sent = await self.request(
            mw, self.chat(model="auto", messages=fresh),
            auth=self.worker_auth())
        self.assertEqual(self.status(sent), 403)
        self.assertEqual(len(self.relayed), 1)

    async def test_cache_keys_are_scoped_hashes_with_ttl_and_bound(self):
        one = [{"role": "user", "content": "private one"},
               {"role": "assistant", "content": None, "tool_calls": [
                   {"id": "call_1", "type": "function",
                    "function": {"name": "read_file",
                                 "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "call_1", "content": "x"}]
        first = ScopedAuto._cache_key(self.worker, one[:1])
        self.assertEqual(len(first), 32)
        self.assertEqual(first, ScopedAuto._cache_key(self.worker, one))
        self.assertNotEqual(first, ScopedAuto._cache_key(self.lead, one[:1]))
        changed = one + [{"role": "user", "content": "new"}]
        self.assertNotEqual(first, ScopedAuto._cache_key(self.worker, changed))
        self.assertNotIn(b"private one", first)

        clock = [100.0]
        fake_time = SimpleNamespace(monotonic=lambda: clock[0])
        router = self.make_router(["COMPLEX"])
        mw = self.make_middleware(router)
        with patch("scoped_auto.time", fake_time):
            sent = await self.request(
                mw, self.chat(model="auto", messages=[
                    {"role": "user", "content": "timed task"}]),
                auth=self.worker_auth())
            self.assertEqual(self.status(sent), 200)
            timed = [
                {"role": "user", "content": "timed task"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function",
                     "function": {"name": "read_file",
                                  "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
            ]
            sent = await self.request(
                mw, self.chat(model="auto", messages=timed),
                auth=self.worker_auth())
            self.assertEqual(self.status(sent), 200)
            self.assertEqual(len(self.classifier_calls), 1)
            clock[0] += CACHE_TTL
            sent = await self.request(
                mw, self.chat(model="auto", messages=timed),
                auth=self.worker_auth())
            self.assertEqual(self.status(sent), 403)
            self.assertEqual(len(self.classifier_calls), 1)
        for index in range(CACHE_MAX + 50):
            mw._cache_put(index.to_bytes(4, "big"), "SIMPLE", 1000.0)
        self.assertEqual(len(mw._cache), CACHE_MAX)
        self.assertIsNone(mw._cache_get((0).to_bytes(4, "big"), 1000.0))
        self.assertEqual(
            mw._cache_get((CACHE_MAX + 49).to_bytes(4, "big"), 1000.0),
            "SIMPLE")

    async def test_decision_and_relay_failures_are_sanitized(self):
        async def down(**kwargs):
            raise RuntimeError("private-classifier-error")

        router = AutoDecision(self.history, lambda m: m["content"],
                              lambda resume: {"resume": resume}, down)
        mw = self.make_middleware(router)
        sent = await self.request(
            mw, self.chat(model="auto", messages=[
                {"role": "user", "content": "private prompt"}]),
            auth=self.worker_auth())
        self.assertEqual(self.status(sent), 403)
        self.assertEqual(self.relayed, [])
        self.assert_sanitized(sent, b"private-classifier-error",
                              b"private prompt")

        class Boom:
            async def decide(self, messages, confirmed_tier=None):
                raise RuntimeError("private-router-error")

        mw = self.make_middleware(Boom())
        sent = await self.request(
            mw, self.chat(model="auto", messages=[
                {"role": "user", "content": "private prompt"}]),
            auth=self.worker_auth())
        self.assertEqual(self.status(sent), 502)
        self.assertEqual(self.relayed, [])
        self.assert_sanitized(sent, b"private-router-error",
                              b"private prompt")

        for result in (None,
                       SimpleNamespace(model="evil", tier="SIMPLE"),
                       SimpleNamespace(model="gpt-6-luna", tier="COMPLEX"),
                       SimpleNamespace(model="forge-medium", tier="SIMPLE")):
            with self.subTest(result=result):
                class Bad:
                    async def decide(self, messages, confirmed_tier=None):
                        return result

                mw = self.make_middleware(Bad())
                sent = await self.request(
                    mw, self.chat(model="auto", messages=[
                        {"role": "user", "content": "private prompt"}]),
                    auth=self.worker_auth())
                self.assertEqual(self.status(sent), 502)
                self.assertEqual(self.relayed, [])

        async def bad_relay(scope, receive, send, body, alias):
            raise RuntimeError("private-relay-error")

        mw = self.make_middleware(self.make_router(["SIMPLE"]),
                                  relay=bad_relay)
        sent = await self.request(
            mw, self.chat(model="auto", messages=[
                {"role": "user", "content": "private prompt"}]),
            auth=self.worker_auth())
        self.assertEqual(self.status(sent), 502)
        self.assert_sanitized(sent, b"private-relay-error",
                              b"private prompt")


if __name__ == "__main__":
    unittest.main()
