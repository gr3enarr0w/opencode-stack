"""Opt-in, scoped OpenCode streaming path for the active Forge gateway.

This module is intentionally independent of deployment.  Nothing here enables
the path; the gateway must explicitly supply a separate credential and alias
list.  Upstream bodies are parsed as bounded SSE and rebuilt from known fields
before anything is sent to a client.
"""
import asyncio
import hmac
import json
import re
import time
import uuid

MAX_BODY = 1024 * 1024
MAX_MESSAGES = 256
MAX_TOKENS = 8192
MAX_TOOLS = 128
MAX_TOOL_CALLS = 128
MAX_SSE_EVENT = 64 * 1024
MAX_SSE_TOTAL = 8 * 1024 * 1024
MAX_ERROR_BODY = 64 * 1024
MAX_SCHEMA_DEPTH = 32
MAX_EVENTS = 100000

TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
TOOL_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
SESSION = re.compile(r"[a-zA-Z0-9_-]{1,64}")
FINISH = ("stop", "length", "content_filter", "tool_calls", "function_call")
DONE_FRAME = b"data: [DONE]\n\n"
ERROR_FRAME = b'data: {"error":{"message":"Forge streaming request failed"}}\n\n'


def unique(items):
    obj = dict(items)
    if len(items) != len(obj):
        raise ValueError("duplicate")
    return obj


def failure_receipt(raw):
    """Return only the same allowlisted error fields as the active gateway."""
    result = {"category": "unclassified"}
    try:
        err = json.loads(raw, object_pairs_hook=unique)["error"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return result
    if not isinstance(err, dict):
        return result
    known = {"MissingSessionID", "invalid_request_error", "invalid_api_key", "unsupported_parameter",
             "invalid_model", "model_not_found", "permission_denied", "rate_limit_error",
             "insufficient_quota", "context_length_exceeded", "authentication_error",
             "invalid_value", "unsupported_value", "server_error", "bad_request_error"}
    for key in ("code", "type"):
        value = err.get(key)
        if type(value) is str and value in known:
            result["category"] = value
            break
    if err.get("param") in ("model", "messages", "max_tokens", "max_completion_tokens", "reasoning_effort", "stream"):
        result["parameter"] = err["param"]
    return result


def parse_aliases(value, catalog):
    """Parse the explicit, non-wildcard alias allowlist for one scoped grant."""
    if not isinstance(value, str) or not value:
        raise ValueError("aliases")
    aliases = value.split(",")
    if len(set(aliases)) != len(aliases):
        raise ValueError("aliases")
    for alias in aliases:
        if not alias or alias.strip() != alias or alias == "*" or alias not in catalog:
            raise ValueError("aliases")
    return tuple(aliases)


def _schema_value(value, depth=0):
    if depth > MAX_SCHEMA_DEPTH:
        raise ValueError("schema")
    if value is None or type(value) in (str, int, float, bool):
        return value
    if isinstance(value, list):
        return [_schema_value(item, depth + 1) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("schema")
            result[key] = _schema_value(item, depth + 1)
        return result
    raise ValueError("schema")


def _tool(tool):
    if not isinstance(tool, dict) or set(tool) != {"type", "function"} or tool["type"] != "function":
        raise ValueError("tool")
    function = tool["function"]
    if (not isinstance(function, dict)
            or function.keys() - {"name", "description", "parameters", "strict"}
            or "name" not in function):
        raise ValueError("tool")
    if type(function["name"]) is not str or not TOOL_NAME.fullmatch(function["name"]):
        raise ValueError("tool")
    clean = {"name": function["name"]}
    if "description" in function:
        if type(function["description"]) is not str:
            raise ValueError("tool")
        clean["description"] = function["description"]
    if "parameters" in function:
        if not isinstance(function["parameters"], dict):
            raise ValueError("tool")
        clean["parameters"] = _schema_value(function["parameters"])
    if "strict" in function:
        if type(function["strict"]) is not bool:
            raise ValueError("tool")
        clean["strict"] = function["strict"]
    return {"type": "function", "function": clean}


def _tool_call(call):
    if (not isinstance(call, dict) or set(call) != {"id", "type", "function"}
            or call["type"] != "function"):
        raise ValueError("tool_call")
    if type(call["id"]) is not str or not TOOL_ID.fullmatch(call["id"]):
        raise ValueError("tool_call")
    function = call["function"]
    if (not isinstance(function, dict) or set(function) != {"name", "arguments"}
            or type(function["name"]) is not str or not TOOL_NAME.fullmatch(function["name"])
            or type(function["arguments"]) is not str):
        raise ValueError("tool_call")
    return {"id": call["id"], "type": "function",
            "function": {"name": function["name"], "arguments": function["arguments"]}}


def _message(message):
    if not isinstance(message, dict) or type(message.get("role")) is not str:
        raise ValueError("message")
    role = message["role"]
    if role in ("system", "user"):
        if (set(message) != {"role", "content"} or type(message["content"]) is not str
                or not message["content"].strip()):
            raise ValueError("message")
        return {"role": role, "content": message["content"]}
    if role == "assistant":
        allowed = {"role", "content", "tool_calls"}
        if message.keys() - allowed:
            raise ValueError("message")
        clean = {"role": "assistant"}
        calls = message.get("tool_calls")
        if "content" in message:
            content = message["content"]
            if content is not None and type(content) is not str:
                raise ValueError("message")
            if calls is None and (type(content) is not str or not content.strip()):
                raise ValueError("message")
            clean["content"] = content
        elif calls is None:
            raise ValueError("message")
        if calls is not None:
            if not isinstance(calls, list) or not 1 <= len(calls) <= MAX_TOOL_CALLS:
                raise ValueError("message")
            clean["tool_calls"] = [_tool_call(call) for call in calls]
        return clean
    if role == "tool":
        allowed = {"role", "tool_call_id", "content", "name"}
        if (message.keys() - allowed
                or not {"role", "tool_call_id", "content"} <= message.keys()):
            raise ValueError("message")
        if type(message["tool_call_id"]) is not str or not TOOL_ID.fullmatch(message["tool_call_id"]):
            raise ValueError("message")
        if type(message["content"]) is not str:
            raise ValueError("message")
        clean = {"role": "tool", "tool_call_id": message["tool_call_id"],
                 "content": message["content"]}
        if "name" in message:
            if type(message["name"]) is not str or not TOOL_NAME.fullmatch(message["name"]):
                raise ValueError("message")
            clean["name"] = message["name"]
        return clean
    raise ValueError("message")


def stream_request(obj, headers, catalog, client, aliases):
    """Validate a scoped streaming request and build its upstream payload."""
    allowed_aliases = tuple(aliases)
    if not allowed_aliases or len(set(allowed_aliases)) != len(allowed_aliases):
        raise ValueError("aliases")
    for alias in allowed_aliases:
        if type(alias) is not str or alias not in catalog:
            raise ValueError("aliases")
    if not isinstance(obj, dict) or obj.keys() - {
            "model", "messages", "max_tokens", "max_completion_tokens", "reasoning_effort", "thinking", "stream",
            "stream_options", "tools", "tool_choice", "parallel_tool_calls"}:
        raise ValueError
    alias = obj.get("model")
    if type(alias) is not str or alias not in allowed_aliases or obj.get("stream") is not True:
        raise ValueError
    options = catalog[alias]
    if "max_tokens" in obj and "max_completion_tokens" in obj:
        raise ValueError("ambiguous output limit")
    tokens = obj.get("max_tokens", obj.get("max_completion_tokens", 2048))
    # Only the server-side route catalog can opt into a larger reply budget.
    # Keep the lower ceiling for legacy stream clients and commissioning probes.
    output_limit = options.get("max_output_tokens", MAX_TOKENS)
    if type(output_limit) is not int or not 1 <= output_limit <= 32000:
        raise ValueError("invalid configured output limit")
    if type(tokens) is not int or not 1 <= tokens <= output_limit:
        raise ValueError
    messages = obj.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= MAX_MESSAGES:
        raise ValueError
    clean_messages = [_message(message) for message in messages]
    if clean_messages[-1]["role"] not in ("user", "tool"):
        raise ValueError
    result = {"model": alias, "messages": clean_messages, "max_tokens": tokens, "stream": True,
              "stream_options": {"include_usage": True}}
    if "reasoning_effort" in obj:
        effort = obj["reasoning_effort"]
        if effort not in options.get("effort", ()) or not isinstance(options.get("target"), str):
            raise ValueError
        if options["target"].startswith("opencode_go/qwen"):
            result["output_config"] = {"effort": effort}
        else:
            result["reasoning_effort"] = effort
    if "thinking" in obj:
        thinking = obj["thinking"]
        if (not isinstance(thinking, dict) or set(thinking) != {"type"}
                or thinking["type"] not in options.get("thinking", ())
                or thinking["type"] == "disabled" and "reasoning_effort" in obj):
            raise ValueError
        result["thinking"] = {"type": thinking["type"]}
    tool_names = set()
    if "tools" in obj:
        tools = obj["tools"]
        if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
            raise ValueError
        result["tools"] = [_tool(tool) for tool in tools]
        tool_names = {tool["function"]["name"] for tool in result["tools"]}
    if "tool_choice" in obj:
        choice = obj["tool_choice"]
        if type(choice) is str:
            if choice not in ("auto", "none", "required"):
                raise ValueError
            result["tool_choice"] = choice
        elif (isinstance(choice, dict) and set(choice) == {"type", "function"}
              and choice["type"] == "function" and isinstance(choice["function"], dict)
              and set(choice["function"]) == {"name"}
              and type(choice["function"]["name"]) is str
              and TOOL_NAME.fullmatch(choice["function"]["name"])
              and choice["function"]["name"] in tool_names):
            result["tool_choice"] = {"type": "function",
                                     "function": {"name": choice["function"]["name"]}}
        else:
            raise ValueError
    if "parallel_tool_calls" in obj:
        if type(obj["parallel_tool_calls"]) is not bool:
            raise ValueError
        result["parallel_tool_calls"] = obj["parallel_tool_calls"]
    if "stream_options" in obj:
        stream_options = obj["stream_options"]
        if (not isinstance(stream_options, dict) or stream_options.keys() - {"include_usage"}
                or any(type(value) is not bool for value in stream_options.values())):
            raise ValueError
    sessions = [v for k, v in headers if k.lower() == b"x-forge-session"]
    if sessions:
        if (len(sessions) != 1 or type(sessions[0]) is not bytes
                or not sessions[0].isascii()
                or not SESSION.fullmatch(sessions[0].decode("ascii"))):
            raise ValueError
        sid = hmac.digest(client, b"forge-session:" + sessions[0], "sha256")[:16].hex()
    else:
        sid = uuid.uuid4().hex
    result["extra_headers"] = {"x-opencode-session": "forge-" + sid}
    return alias, json.dumps(result).encode()


class StreamFilter:
    """Incrementally validate and rebuild an OpenAI-compatible SSE stream."""

    def __init__(self, alias):
        self.alias = alias
        self.id = "chatcmpl-" + uuid.uuid4().hex
        self.created = int(time.time())
        self.buffer = bytearray()
        self.total = 0
        self.events = 0
        self.done = False
        self.chunks = 0
        self.usage = None
        self.billing = {}
        self.finish_reason = None

    def _frame(self, obj):
        return b"data: " + json.dumps(obj, separators=(",", ":")).encode() + b"\n\n"

    def _usage(self, value):
        if not isinstance(value, dict):
            raise ValueError("usage")
        counts = {}
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            item = value.get(key)
            if type(item) is not int or item < 0:
                raise ValueError("usage")
            counts[key] = item
        if counts["total_tokens"] != counts["prompt_tokens"] + counts["completion_tokens"]:
            raise ValueError("usage")
        details = value.get("completion_tokens_details")
        if isinstance(details, dict):
            reasoning = details.get("reasoning_tokens")
            if type(reasoning) is int and 0 <= reasoning <= counts["completion_tokens"]:
                counts["completion_tokens_details"] = {"reasoning_tokens": reasoning}
        from route_state import cache_fields,billing
        cache_fields(value,counts)
        self.billing=billing(value)
        self.usage = counts
        return counts

    def _delta(self, delta):
        clean = {}
        if "role" in delta:
            if delta["role"] != "assistant":
                raise ValueError("delta")
            clean["role"] = "assistant"
        if "content" in delta:
            if delta["content"] is not None and type(delta["content"]) is not str:
                raise ValueError("delta")
            clean["content"] = delta["content"]
        if "tool_calls" in delta:
            calls = delta["tool_calls"]
            if not isinstance(calls, list) or len(calls) > MAX_TOOL_CALLS:
                raise ValueError("delta")
            clean_calls = []
            for call in calls:
                if not isinstance(call, dict):
                    raise ValueError("delta")
                index = call.get("index")
                if type(index) is not int or not 0 <= index < MAX_TOOL_CALLS:
                    raise ValueError("delta")
                item = {"index": index}
                if "id" in call:
                    if type(call["id"]) is not str or not TOOL_ID.fullmatch(call["id"]):
                        raise ValueError("delta")
                    item["id"] = call["id"]
                if "type" in call:
                    if call["type"] != "function":
                        raise ValueError("delta")
                    item["type"] = "function"
                if "function" in call:
                    function = call["function"]
                    if not isinstance(function, dict):
                        raise ValueError("delta")
                    clean_function = {}
                    if "name" in function:
                        if type(function["name"]) is not str or len(function["name"]) > 256:
                            raise ValueError("delta")
                        clean_function["name"] = function["name"]
                    if "arguments" in function:
                        if type(function["arguments"]) is not str:
                            raise ValueError("delta")
                        clean_function["arguments"] = function["arguments"]
                    item["function"] = clean_function
                clean_calls.append(item)
            clean["tool_calls"] = clean_calls
        return clean

    def _chunk(self, obj):
        if not isinstance(obj, dict) or "error" in obj:
            raise ValueError("chunk")
        choices = obj.get("choices")
        if not isinstance(choices, list):
            raise ValueError("chunk")
        usage = None
        if obj.get("usage") is not None:
            usage = self._usage(obj["usage"])
        out = {"id": self.id, "object": "chat.completion.chunk", "created": self.created,
               "model": self.alias}
        if not choices:
            if usage is None:
                raise ValueError("chunk")
            out["choices"] = []
            out["usage"] = usage
        else:
            if len(choices) != 1 or not isinstance(choices[0], dict):
                raise ValueError("chunk")
            choice = choices[0]
            if type(choice.get("index")) is not int or choice["index"] != 0:
                raise ValueError("chunk")
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                raise ValueError("chunk")
            finish = choice.get("finish_reason")
            if finish is not None:
                if finish not in FINISH:
                    raise ValueError("chunk")
                self.finish_reason = finish
            out["choices"] = [{"index": 0, "delta": self._delta(delta), "finish_reason": finish}]
            if usage is not None:
                out["usage"] = usage
        self.chunks += 1
        return self._frame(out)

    def _event(self, raw):
        self.events += 1
        if self.events > MAX_EVENTS:
            raise ValueError("stream")
        data = []
        for line in raw.splitlines():
            if not line or line.startswith(b":"):
                continue
            if not line.startswith(b"data:"):
                raise ValueError("sse")
            value = line[5:]
            if value.startswith(b" "):
                value = value[1:]
            data.append(value)
        if not data:
            return []
        payload = b"\n".join(data)
        if payload == b"[DONE]":
            if self.done:
                raise ValueError("sse")
            self.done = True
            return [DONE_FRAME]
        try:
            obj = json.loads(payload.decode("utf-8"), object_pairs_hook=unique)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise ValueError("json") from None
        return [self._chunk(obj)]

    def feed(self, data):
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("body")
        if self.done:
            if data:
                raise ValueError("sse")
            return []
        self.total += len(data)
        if self.total > MAX_SSE_TOTAL:
            raise ValueError("stream")
        self.buffer.extend(data)
        frames = []
        while self.buffer:
            if self.done:
                raise ValueError("sse")
            match = re.search(rb"\r?\n\r?\n", self.buffer)
            if match is None:
                if len(self.buffer) > MAX_SSE_EVENT:
                    raise ValueError("sse")
                break
            if match.start() > MAX_SSE_EVENT:
                raise ValueError("sse")
            raw = bytes(self.buffer[:match.start()])
            del self.buffer[:match.end()]
            frames.extend(self._event(raw))
        return frames

    def finish(self):
        if self.buffer or not self.done:
            raise ValueError("sse")
        return {"usage": self.usage, "finish_reason": self.finish_reason}


async def relay_stream(app, scope, receive, send, body, alias, evidence=None):
    """Relay one validated streaming request with filtering and cancellation.

    The return value (also passed to ``evidence`` when supplied) contains only
    bounded completion metadata, never prompts or generated text.
    """
    replay_sent = False
    disconnected = asyncio.Event()
    client_gone = False
    started = False
    finished = False
    upstream_status = None
    error_body = bytearray()
    parser = StreamFilter(alias)

    async def upstream_receive():
        nonlocal replay_sent
        if not replay_sent:
            replay_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def reply(status, headers, payload):
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    async def deny(status, payload):
        nonlocal started, finished
        if started or finished or client_gone:
            return
        started = finished = True
        await reply(status, [(b"content-type", b"application/json")], payload)

    async def emit(event):
        nonlocal started, finished, upstream_status
        if client_gone or finished:
            return
        kind = event.get("type")
        if kind == "http.response.start":
            upstream_status = event.get("status")
            return
        if kind != "http.response.body":
            return
        data = event.get("body", b"")
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("body")
        if upstream_status != 200:
            if len(error_body) + len(data) <= MAX_ERROR_BODY:
                error_body.extend(data)
            else:
                error_body.extend(b"x" * (MAX_ERROR_BODY + 1 - len(error_body)))
            if not event.get("more_body", False):
                status = upstream_status if isinstance(upstream_status, int) and 400 <= upstream_status < 600 else 502
                payload = json.dumps(failure_receipt(bytes(error_body))).encode()
                await deny(status, payload)
            return
        if parser.done:
            if data:
                raise ValueError("sse")
        else:
            frames = parser.feed(data)
            if frames and not started:
                started = True
                await send({"type": "http.response.start", "status": 200,
                            "headers": [(b"content-type", b"text/event-stream")]})
            for index, frame in enumerate(frames):
                final = frame == DONE_FRAME
                await send({"type": "http.response.body", "body": frame,
                            "more_body": not final})
                if final:
                    finished = True
        if not event.get("more_body", False):
            if upstream_status != 200:
                return
            if not parser.done:
                parser.finish()
                raise ValueError("sse")
            if not started:
                started = True
                await send({"type": "http.response.start", "status": 200,
                            "headers": [(b"content-type", b"text/event-stream")]})
            if not finished:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                finished = True

    async def watch():
        nonlocal client_gone
        while True:
            try:
                event = await receive()
            except Exception:
                # A broken test/receive implementation is not a cancellation.
                await asyncio.Event().wait()
            if event.get("type") == "http.disconnect":
                client_gone = True
                disconnected.set()
                return True
            await asyncio.sleep(0)

    async def run_app():
        await app(scope, upstream_receive, emit)

    watch_task = asyncio.create_task(watch())
    await asyncio.sleep(0)
    cancelled = client_gone
    app_task = None
    if not cancelled:
        app_task = asyncio.create_task(run_app())
    try:
        if not cancelled:
            done, _ = await asyncio.wait({app_task, watch_task},
                                         return_when=asyncio.FIRST_COMPLETED)
            if watch_task in done and watch_task.result():
                # ASGI servers also report disconnect after the final response.
                # Only an acknowledged DONE for a successful stream counts.
                cancelled = not (finished and parser.done and upstream_status == 200)
                app_task.cancel()
                try:
                    await app_task
                except (asyncio.CancelledError, Exception):
                    pass
            else:
                if watch_task in done:
                    watch_task.result()
                app_task.result()
                if not finished and not client_gone:
                    if not started:
                        if upstream_status is not None and upstream_status != 200:
                            status = (upstream_status if isinstance(upstream_status, int)
                                      and 400 <= upstream_status < 600 else 502)
                            await deny(status, json.dumps(
                                failure_receipt(bytes(error_body))).encode())
                        else:
                            await deny(502, b"denied")
                    else:
                        try:
                            if not parser.done:
                                raise ValueError("sse")
                            await send({"type": "http.response.body", "body": b"",
                                        "more_body": False})
                            finished = True
                        except Exception:
                            await send({"type": "http.response.body", "body": ERROR_FRAME,
                                        "more_body": False})
                            finished = True
    except asyncio.CancelledError:
        cancelled = True
        if app_task is not None:
            app_task.cancel()
        watch_task.cancel()
        raise
    except Exception:
        if not client_gone:
            try:
                await deny(502, b"denied")
            except Exception:
                pass
            if started and not finished:
                try:
                    await send({"type": "http.response.body", "body": ERROR_FRAME,
                                "more_body": False})
                    finished = True
                except Exception:
                    pass
    finally:
        tasks = [watch_task] + ([app_task] if app_task is not None else [])
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    result = {"usage": parser.usage, "finish_reason": parser.finish_reason,
              "completed": bool(finished and not cancelled and parser.done),
              "cancelled": cancelled, "status": upstream_status}
    if parser.billing:
        result["billing"]=parser.billing
    if evidence is not None:
        evidence(result)
    return result
