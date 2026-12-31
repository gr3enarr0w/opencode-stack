"""Synthetic in-memory tests for the opt-in OpenCode streaming slice."""
import asyncio
import json
import unittest

from opencode_stream import (StreamFilter, parse_aliases, relay_stream, stream_request)

ALIAS = "opencode-go-deepseek-v4.1-flash"
OTHER = "opencode-go-glm-5.3"
CATALOG = {
    ALIAS: {"target": "opencode_go/deepseek-v4.1-flash",
            "effort": ["low", "high"], "thinking": []},
    OTHER: {"target": "opencode_go/glm-5.3", "effort": ["high"], "thinking": []},
}
TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a local file",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"]},
    },
}
REQUEST = {
    "model": ALIAS,
    "messages": [
        {"role": "system", "content": "Use tools."},
        {"role": "user", "content": "Read it."},
    ],
    "max_tokens": 512,
    "stream": True,
    "tools": [TOOL],
    "tool_choice": "auto",
}


def chunk(content=None, **extra):
    delta = {}
    if content is not None:
        delta["content"] = content
    data = {"id": "upstream-private-id", "object": "chat.completion.chunk",
            "created": 1, "model": "opencode_go/deepseek-v4.1-flash",
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
    data.update(extra)
    return b"data: " + json.dumps(data).encode() + b"\n\n"


def sse(payload):
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


class RequestTests(unittest.TestCase):
    def test_opencode_completion_token_limit(self):
        def build(**options):
            data = dict(REQUEST)
            del data["max_tokens"]
            data.update(options)
            _, raw = stream_request(data, [], CATALOG, b"fixture", [ALIAS])
            return json.loads(raw)
        payload = build(max_completion_tokens=8192)
        self.assertEqual(payload["max_tokens"], 8192)
        self.assertNotIn("max_completion_tokens", payload)
        for bad in (0, True, None, "100", 8193, 32000):
            with self.assertRaises(ValueError):
                build(max_completion_tokens=bad)
        with self.assertRaises(ValueError):
            build(max_completion_tokens=20, max_tokens=20)

    def test_parse_aliases(self):
        self.assertEqual(parse_aliases(ALIAS, CATALOG), (ALIAS,))
        self.assertEqual(parse_aliases(ALIAS + "," + OTHER, CATALOG), (ALIAS, OTHER))
        for value in ("", "*", ALIAS + "," + ALIAS, ALIAS + ",", "other", " " + ALIAS):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_aliases(value, CATALOG)

    def test_positive_payload_and_tool_conversation(self):
        obj = dict(REQUEST, messages=[
            {"role": "system", "content": "Use tools."},
            {"role": "user", "content": "Read it."},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "read_file", "arguments": "{\"path\":\"a\"}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "contents"},
        ])
        alias, raw = stream_request(obj, [(b"x-forge-session", b"work_1")],
                                    CATALOG, b"stream-key", (ALIAS,))
        self.assertEqual(alias, ALIAS)
        payload = json.loads(raw)
        self.assertEqual(payload["model"], ALIAS)
        self.assertIs(payload["stream"], True)
        self.assertEqual(payload["stream_options"], {"include_usage": True})
        self.assertEqual(payload["tools"], [TOOL])
        self.assertEqual(payload["messages"][2]["tool_calls"][0]["type"], "function")
        self.assertEqual(payload["messages"][3], {"role": "tool", "tool_call_id": "call_1",
                                                 "content": "contents"})
        session = payload["extra_headers"]["x-opencode-session"]
        self.assertRegex(session, r"^forge-[0-9a-f]{32}$")
        self.assertNotIn("work_1", raw.decode())
        _, raw2 = stream_request(obj, [(b"x-forge-session", b"work_1")],
                                 CATALOG, b"stream-key", (ALIAS,))
        self.assertEqual(json.loads(raw2)["extra_headers"], payload["extra_headers"])

    def test_denials(self):
        bad_objects = [
            dict(REQUEST, stream=False), dict(REQUEST, stream=1),
            {k: v for k, v in REQUEST.items() if k != "stream"},
            dict(REQUEST, model=OTHER), dict(REQUEST, model="forge-medium"),
            dict(REQUEST, api_key="other"), dict(REQUEST, extra_headers={}),
            dict(REQUEST, api_base="http://127.0.0.1"), dict(REQUEST, num_retries=1),
            dict(REQUEST, fallbacks=[]), dict(REQUEST, max_tokens=0),
            dict(REQUEST, max_tokens=True), dict(REQUEST, max_tokens=8193),
            dict(REQUEST, messages=[]), dict(REQUEST, messages=[{"role": "user", "content": " "}]),
            dict(REQUEST, messages=[{"role": "assistant", "content": "x"}]),
            dict(REQUEST, messages=[{"role": "user", "content": "x", "url": "remote"}]),
            dict(REQUEST, tools=[{"type": "mcp", "name": "private"}]),
            dict(REQUEST, tools=[{"type": "function", "function": {"name": "bad name"}}]),
            dict(REQUEST, tools=[{"type": "function", "function": {
                "name": "f", "parameters": {"a": object()}}}]),
            dict(REQUEST, tool_choice={"type": "function", "function": {"name": "missing"}}),
            dict(REQUEST, tool_choice={"type": "computer"}),
            dict(REQUEST, stream_options={"include_usage": True, "other": 1}),
            dict(REQUEST, stream_options={"include_usage": 1}),
            dict(REQUEST, parallel_tool_calls="yes"),
        ]
        for obj in bad_objects:
            with self.subTest(obj=obj), self.assertRaises((ValueError, TypeError)):
                stream_request(obj, [], CATALOG, b"stream-key", (ALIAS,))
        for headers in ([(b"x-forge-session", b"")], [(b"x-forge-session", b"a b")],
                        [(b"x-forge-session", b"a")] * 2):
            with self.subTest(headers=headers), self.assertRaises(ValueError):
                stream_request(REQUEST, headers, CATALOG, b"stream-key", (ALIAS,))
        for aliases in ((), (ALIAS, ALIAS), ("missing",)):
            with self.subTest(aliases=aliases), self.assertRaises(ValueError):
                stream_request(REQUEST, [], CATALOG, b"stream-key", aliases)


class FilterTests(unittest.TestCase):
    def test_fragmented_bounded_sse_and_tools(self):
        filt = StreamFilter(ALIAS)
        tool_chunk = {"id": "private", "object": "chat.completion.chunk", "model": "private",
                      "choices": [{"index": 0, "finish_reason": None, "delta": {
                          "role": "assistant",
                          "tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                          "function": {"name": "read_file", "arguments": "{\"p"}}]}}],
                      "private": "must-not-leak"}
        stream = (sse(tool_chunk)
                  + chunk("", extra="private").replace(b"\n\n", b"\r\n\r\n")
                  + sse({"id": "private", "choices": [{"index": 0, "delta": {},
                         "finish_reason": "tool_calls"}]})
                  + sse({"id": "private", "choices": [],
                         "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5,
                                   "completion_tokens_details": {"reasoning_tokens": 1},
                                   "private": "must-not-leak"}})
                  + b"data: [DONE]\n\n")
        frames = []
        for index in range(0, len(stream), 3):
            frames.extend(filt.feed(stream[index:index + 3]))
        result = filt.finish()
        self.assertTrue(filt.done)
        self.assertEqual(result["usage"], {"prompt_tokens": 3, "completion_tokens": 2,
                                           "total_tokens": 5,
                                           "completion_tokens_details": {"reasoning_tokens": 1}})
        self.assertEqual(result["finish_reason"], "tool_calls")
        self.assertEqual(frames[-1], b"data: [DONE]\n\n")
        decoded = [json.loads(frame[6:]) for frame in frames[:-1]]
        self.assertTrue(all(item["model"] == ALIAS for item in decoded))
        self.assertTrue(all(item["object"] == "chat.completion.chunk" for item in decoded))
        self.assertTrue(all(item["id"] == decoded[0]["id"] for item in decoded))
        self.assertNotIn("private", b"".join(frames).decode())
        delta = decoded[0]["choices"][0]["delta"]
        self.assertEqual(delta["tool_calls"][0]["function"], {"name": "read_file",
                                                              "arguments": "{\"p"})
        self.assertEqual(decoded[-1]["choices"], [])
        self.assertEqual(decoded[-1]["usage"]["total_tokens"], 5)

    def test_bad_streams(self):
        cases = [
            sse({"error": {"message": "raw-private"}}) + b"data: [DONE]\n\n",
            sse({"choices": [{"index": 0, "delta": {"role": "tool"}}]}) + b"data: [DONE]\n\n",
            sse({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "type": "computer"}]}}]}) + b"data: [DONE]\n\n",
            sse({"choices": [{"index": 0, "delta": {}, "finish_reason": "private"}]}) + b"data: [DONE]\n\n",
            sse({"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                          "total_tokens": 3}}) + b"data: [DONE]\n\n",
            b"data: [DONE]\n\n" + b"data: [DONE]\n\n",
            b"event: private\n\n",
            b'data: {"error":"x","error":"y"}\n\n',
            b'data: {"choices":[],"choices":[]}\n\n',
            b"data: " + b"x" * 70000 + b"\n\n",
        ]
        for raw in cases:
            with self.subTest(raw=raw[:80]):
                filt = StreamFilter(ALIAS)
                with self.assertRaises(ValueError):
                    filt.feed(raw)
        filt = StreamFilter(ALIAS)
        filt.feed(chunk("partial"))
        with self.assertRaises(ValueError):
            filt.finish()
        filt = StreamFilter(ALIAS)
        with self.assertRaises(ValueError):
            filt.feed(b"x" * 70000)


class RelayTests(unittest.TestCase):
    def run_relay(self, target, receive=None, alias=ALIAS):
        sent, evidence = [], []
        scope = {"type": "http", "method": "POST", "path": "/v1/chat/completions",
                 "headers": [(b"authorization", b"Bearer master")], "query_string": b""}
        if receive is None:
            async def receive():
                await asyncio.Event().wait()
        async def send(event):
            sent.append(event)
        result = asyncio.run(relay_stream(target, scope, receive, send, b"{}", alias,
                                          evidence.append))
        return result, sent, evidence

    def test_positive_filtered_stream_and_single_dispatch(self):
        seen = []
        upstream_frames = [
            sse({"id": "raw-id", "model": "raw-model", "private": "raw-private",
                 "choices": [{"index": 0, "finish_reason": None,
                              "delta": {"role": "assistant", "content": "hel"}}]}),
            sse({"choices": [{"index": 0, "finish_reason": None,
                              "delta": {"content": "lo", "private": "raw-private"}}],
                 "private": "raw-private"}),
            sse({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
            sse({"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 1,
                                          "total_tokens": 3}, "private": "raw-private"}),
            b"data: [DONE]\n\n",
        ]
        raw = b"".join(upstream_frames)

        async def target(scope, receive, send):
            seen.append((scope, await receive()))
            await send({"type": "http.response.start", "status": 200, "headers": [
                (b"set-cookie", b"raw-private"), (b"x-upstream", b"raw-private")]})
            for index in range(0, len(raw), 11):
                await send({"type": "http.response.body", "body": raw[index:index + 11],
                            "more_body": index + 11 < len(raw)})
        result, sent, evidence = self.run_relay(target)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], {"type": "http.request", "body": b"{}", "more_body": False})
        self.assertEqual(sent[0]["status"], 200)
        self.assertEqual(sent[0]["headers"], [(b"content-type", b"text/event-stream")])
        body = b"".join(event["body"] for event in sent[1:])
        self.assertNotIn(b"raw-private", body)
        self.assertNotIn(b"raw-id", body)
        self.assertNotIn(b"raw-model", body)
        frames = [block for block in body.split(b"\n\n") if block]
        self.assertTrue(all(frame.startswith(b"data: ") for frame in frames))
        self.assertEqual(frames[-1], b"data: [DONE]")
        decoded = [json.loads(frame[len(b"data: "):]) for frame in frames[:-1]]
        fragments = [item["choices"][0]["delta"]["content"] for item in decoded
                     if item.get("choices") and "content" in item["choices"][0]["delta"]]
        self.assertEqual(fragments, ["hel", "lo"])
        self.assertEqual("".join(fragments), "hello")
        self.assertTrue(all(item["model"] == ALIAS for item in decoded))
        self.assertTrue(all(item["object"] == "chat.completion.chunk" for item in decoded))
        self.assertNotIn("raw-private", body.decode())
        self.assertTrue(sent[-1]["body"] == b"data: [DONE]\n\n")
        self.assertIs(sent[-1]["more_body"], False)
        self.assertEqual(result["usage"], {"prompt_tokens": 2, "completion_tokens": 1,
                                           "total_tokens": 3})
        self.assertEqual(result["finish_reason"], "stop")
        self.assertTrue(result["completed"])
        self.assertEqual(evidence, [result])

    def test_upstream_failure_is_sanitized_without_retry(self):
        seen = []
        async def target(scope, receive, send):
            seen.append((scope, await receive()))
            await send({"type": "http.response.start", "status": 429, "headers": [
                (b"set-cookie", b"private-cookie"), (b"x-upstream", b"private-error")]})
            await send({"type": "http.response.body", "body": json.dumps({
                "error": {"type": "rate_limit_error", "message": "private-error",
                          "request_id": "private-id"}}).encode(), "more_body": False})
        result, sent, evidence = self.run_relay(target)
        self.assertEqual(len(seen), 1)
        self.assertEqual(sent[0]["status"], 429)
        self.assertEqual(sent[0]["headers"], [(b"content-type", b"application/json")])
        self.assertEqual(json.loads(sent[1]["body"]), {"category": "rate_limit_error"})
        self.assertNotIn(b"private", repr(sent).encode())
        self.assertEqual(result["status"], 429)
        self.assertFalse(result["completed"])

    def test_upstream_exception_and_malformed_are_sanitized(self):
        async def raises(scope, receive, send):
            raise RuntimeError("private-exception")
        result, sent, evidence = self.run_relay(raises)
        self.assertEqual(sent[0]["status"], 502)
        self.assertNotIn(b"private", repr(sent).encode())
        self.assertFalse(result["completed"])

        async def malformed(scope, receive, send):
            await send({"type": "http.response.start", "status": 200})
            await send({"type": "http.response.body", "body": b"data: {bad}\n\n",
                        "more_body": False})
        result, sent, evidence = self.run_relay(malformed)
        self.assertEqual(sent[0]["status"], 502)
        self.assertNotIn(b"bad", repr(sent).encode())
        self.assertFalse(result["completed"])

    def test_midstream_error_is_sanitized(self):
        async def target(scope, receive, send):
            await send({"type": "http.response.start", "status": 200})
            await send({"type": "http.response.body", "body": chunk("ok"), "more_body": True})
            await send({"type": "http.response.body", "body": sse({
                "error": {"message": "private-error"}}), "more_body": False})
        result, sent, evidence = self.run_relay(target)
        self.assertEqual(sent[0]["status"], 200)
        body = b"".join(event["body"] for event in sent[1:])
        self.assertNotIn(b"private", body)
        self.assertIn(b"ok", body)
        self.assertEqual(sent[-1]["body"], b'data: {"error":{"message":"Forge streaming request failed"}}\n\n')
        self.assertFalse(sent[-1]["more_body"])
        self.assertFalse(result["completed"])

    def test_client_disconnect_cancels_upstream(self):
        cancelled = asyncio.Event()
        sends = []

        async def receive():
            await asyncio.sleep(0.02)
            return {"type": "http.disconnect"}

        async def target(scope, receive, send):
            try:
                await send({"type": "http.response.start", "status": 200})
                for index in range(100):
                    sends.append(index)
                    await send({"type": "http.response.body", "body": chunk(str(index)),
                                "more_body": True})
                    await asyncio.sleep(0.01)
            finally:
                cancelled.set()
        result, sent, evidence = self.run_relay(target, receive=receive)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["completed"])
        self.assertLess(len(sends), 100)
        self.assertTrue(sent[0]["type"] == "http.response.start")
        # No body is emitted after the relay has observed the disconnect.
        after = len(sent)
        asyncio.run(asyncio.sleep(0.03))
        self.assertEqual(len(sent), after)
        self.assertNotIn(b"private", repr(sent).encode())

    def test_queued_disconnect_prevents_dispatch(self):
        seen = []
        async def receive():
            return {"type": "http.disconnect"}
        async def target(scope, receive, send):
            seen.append(scope)
        result, sent, evidence = self.run_relay(target, receive=receive)
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["completed"])
        self.assertEqual(seen, [])
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
