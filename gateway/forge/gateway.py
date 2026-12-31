"""Forge E03 commissioning policy for the LiteLLM FastAPI application."""
import hmac
import json
import os
from pathlib import Path
import socket
import re
import time
import uuid
import tempfile

# systemd launches Python with -I. Load only the reviewed adjacent module.
import importlib.util

_spec = importlib.util.spec_from_file_location(
    "opencode_stream", Path(__file__).resolve().with_name("opencode_stream.py"))
_stream = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_stream)
parse_aliases = _stream.parse_aliases
relay_stream = _stream.relay_stream
stream_request = _stream.stream_request

PROBE = {"model": "forge-medium", "messages": [{"role": "user", "content": "Reply OK"}],
         "max_tokens": 256}
LIVE = "opencode_go/deepseek-v4.1-flash"
FIXTURE = "http://127.0.0.1:4413/v1"


def unique(items):
    obj = dict(items)
    if len(items) != len(obj):
        raise ValueError("duplicate")
    return obj


def failure_receipt(raw):
    """Only return known categories. Never relay upstream text or identifiers."""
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
    if err.get("param") in ("model", "messages", "max_tokens", "reasoning_effort", "stream"):
        result["parameter"] = err["param"]
    return result


def success_receipt(obj):
    """Report transport usage and task completion without retaining generated text."""
    usage = obj["usage"]
    counts = {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")}
    if not all(type(v) is int and v >= 0 for v in counts.values()):
        raise ValueError("invalid usage")
    if counts["total_tokens"] != counts["prompt_tokens"] + counts["completion_tokens"]:
        raise ValueError("inconsistent usage")
    choice = obj["choices"][0]
    reason = choice.get("finish_reason")
    if reason not in ("stop", "length", "content_filter", "tool_calls", "function_call"):
        reason = "unknown"
    content = choice["message"].get("content")
    ok = reason == "stop" and isinstance(content, str) and content.strip() == "OK"
    result = dict(usage=counts, task_pass=ok, finish_reason=reason)
    details = usage.get("completion_tokens_details")
    if isinstance(details, dict):
        n = details.get("reasoning_tokens")
        if type(n) is int and 0 <= n <= counts["completion_tokens"]:
            result["reasoning_tokens"] = n
    return result


def active_catalog():
    data = json.loads(Path(__file__).with_name("active.json").read_text(), object_pairs_hook=unique)
    if data["forge-medium"]["target"] != LIVE:
        raise ValueError("invalid medium route")
    for alias, entry in data.items():
        if (not re.fullmatch(r"forge-medium|opencode-go-[a-z0-9.-]+", alias)
                or not re.fullmatch(r"opencode_go/[a-z0-9.-]+", entry["target"])):
            raise ValueError("invalid active route")
    return data


def chat_request(obj, headers, catalog, client):
    if not isinstance(obj, dict) or obj.keys() - {
            "model", "messages", "max_tokens", "reasoning_effort", "thinking", "stream"}:
        raise ValueError
    alias = obj.get("model")
    if type(alias) is not str or alias not in catalog or obj.get("stream", False) is not False:
        raise ValueError
    options = catalog[alias]
    tokens = obj.get("max_tokens", 2048)
    messages = obj.get("messages")
    if type(tokens) is not int or not 1 <= tokens <= 8192:
        raise ValueError
    if not isinstance(messages, list) or not 1 <= len(messages) <= 256:
        raise ValueError
    for msg in messages:
        if (not isinstance(msg, dict) or set(msg) != {"role", "content"}
                or msg["role"] not in ("system", "user", "assistant")
                or not isinstance(msg["content"], str) or not msg["content"].strip()):
            raise ValueError
    if messages[-1]["role"] != "user":
        raise ValueError
    result = dict(model=alias, messages=messages, max_tokens=tokens)
    if "reasoning_effort" in obj:
        effort = obj["reasoning_effort"]
        if effort not in options["effort"]:
            raise ValueError
        if options["target"].startswith("opencode_go/qwen"):
            result["output_config"] = {"effort": effort}
        else:
            result["reasoning_effort"] = effort
    if "thinking" in obj:
        thinking = obj["thinking"]
        if (not isinstance(thinking, dict) or set(thinking) != {"type"}
                or thinking["type"] not in options["thinking"]
                or thinking["type"] == "disabled" and "reasoning_effort" in obj):
            raise ValueError
        result["thinking"] = thinking
    sessions = [v for k, v in headers if k.lower() == b"x-forge-session"]
    if sessions:
        if len(sessions) != 1 or not re.fullmatch(rb"[a-zA-Z0-9_-]{1,64}", sessions[0]):
            raise ValueError
        sid = hmac.digest(client, b"forge-session:" + sessions[0], "sha256")[:16].hex()
    else:
        sid = uuid.uuid4().hex
    result["extra_headers"] = {"x-opencode-session": "forge-" + sid}
    return json.dumps(result).encode()


def chat_response(obj):
    # Never relay arbitrary proxy metadata, exceptions or response headers.
    choices = obj["choices"]
    if not isinstance(choices, list) or len(choices) != 1:
        raise ValueError
    choice = choices[0]
    text = choice["message"]["content"]
    if type(text) is not str or choice.get("finish_reason") not in ("stop", "length", "content_filter"):
        raise ValueError
    usage = success_receipt(obj)["usage"]
    return dict(id="chatcmpl-" + uuid.uuid4().hex, object="chat.completion",
                created=int(time.time()), usage=usage,
                choices=[dict(index=0, finish_reason=choice["finish_reason"],
                              message=dict(role="assistant", content=text))])


def policy(mode, catalog=None):
    if mode not in ("locked", "fixture", "probe"):
        raise ValueError("mode")
    params = {"model": LIVE, "api_key": "os.environ/FORGE_PROVIDER",
              "num_retries": 0, "max_retries": 0}
    if mode == "fixture":
        params.update(api_base=FIXTURE)
    models = [{"model_name": "forge-medium", "litellm_params": params}]
    if catalog is not None:
        if mode not in ("fixture", "probe"):
            raise ValueError("locked mode")
        models = [{"model_name": alias, "litellm_params": dict(params, model=row["target"])}
                  for alias, row in catalog.items()]
    return {"model_list": models,
            "router_settings": {"num_retries": 0, "fallbacks": [], "default_fallbacks": [],
                                "context_window_fallbacks": [], "content_policy_fallbacks": []},
            "litellm_settings": {"telemetry": False, "num_retries": 0, "turn_off_message_logging": True},
            "general_settings": {"master_key": "os.environ/FORGE_MASTER", "store_model_in_db": False,
                                 "background_health_checks": False, "disable_spend_logs": True,
                                 "store_prompts_in_spend_logs": False}}


class Admission:
    def __init__(self, app, client, master, mode, receipt=None, catalog=None,
                 stream_client=None, stream_aliases=()):
        self.catalog = catalog
        self.app, self.client, self.master = app, client, master
        self.mode, self.receipt = mode, receipt
        self.stream_aliases = tuple(stream_aliases)
        self.stream_client = None
        active = catalog is not None and mode in ("fixture", "probe")
        if stream_client is not None:
            if (not stream_client or hmac.compare_digest(stream_client, client)
                    or hmac.compare_digest(stream_client, master)):
                raise ValueError("separate stream credential required")
            if not self.stream_aliases or len(set(self.stream_aliases)) != len(self.stream_aliases):
                raise ValueError("explicit stream aliases required")
            if any(type(alias) is not str for alias in self.stream_aliases):
                raise ValueError("explicit stream aliases required")
            if catalog is not None and any(alias not in catalog for alias in self.stream_aliases):
                raise ValueError("stream alias outside catalog")
            if active:
                self.stream_client = stream_client
        elif self.stream_aliases:
            raise ValueError("stream credential required")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1008})

        async def reject(status):
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": b"denied"})

        headers = scope["headers"]
        auth = [v for k, v in headers if k.lower() == b"authorization"]
        regular = len(auth) == 1 and hmac.compare_digest(auth[0], b"Bearer " + self.client)
        stream_grant = (self.stream_client is not None and len(auth) == 1
                        and hmac.compare_digest(auth[0], b"Bearer " + self.stream_client))
        if not (regular or stream_grant):
            return await reject(401)
        path = scope["path"]
        post = (scope["method"], path) == ("POST", "/v1/chat/completions")
        if scope["query_string"] or not (post or (scope["method"], path) == ("GET", "/v1/models")):
            return await reject(403)
        if post and self.mode not in ("fixture", "probe"):
            return await reject(403)
        active = self.catalog is not None and self.mode in ("fixture", "probe")
        if active and not post:
            keys = self.stream_aliases if stream_grant else self.catalog
            models = [{"id": k, "object": "model", "owned_by": "opencode_go", "created": 0}
                      for k in self.catalog if k in keys]
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json")]})
            return await send({"type": "http.response.body",
                               "body": json.dumps(dict(object="list", data=models)).encode()})
        if stream_grant and not active:
            return await reject(403)
        data = bytearray()
        while True:
            part = await receive()
            if part.get("type") != "http.request":
                return
            data.extend(part.get("body", b""))
            if len(data) > (1024 * 1024 if active else 1024):
                return await reject(413)
            if not part.get("more_body"):
                break
        body = b""
        alias = None
        if post and active:
            try:
                obj = json.loads(data.decode(), object_pairs_hook=unique)
                if stream_grant:
                    alias, body = stream_request(obj, headers, self.catalog,
                                                 self.stream_client, self.stream_aliases)
                else:
                    body = chat_request(obj, headers, self.catalog, self.client)
            except (ValueError, RecursionError, TypeError):
                return await reject(403)
        elif post:
            try:
                obj = json.loads(data.decode(), object_pairs_hook=unique)
                if obj != PROBE or type(obj["max_tokens"]) is not int:
                    return await reject(403)
            except (ValueError, RecursionError):
                return await reject(400)
            # Each accepted commissioning probe is one independent conversation.
            # Use an explicit upstream header. The proxy can discard a bare session_id.
            body = json.dumps(dict(PROBE, extra_headers={"x-opencode-session": "forge-" + uuid.uuid4().hex})).encode()
            if self.mode == "probe":
                try:
                    # Consume before dispatch, across failures and service restarts.
                    with self.receipt.open("xb") as out:
                        out.write(b"one attempt reserved\n")
                        out.flush()
                        os.fsync(out.fileno())
                except OSError:
                    return await reject(403)
        clean = [(b"authorization", b"Bearer " + self.master), (b"host", b"127.0.0.1:4412"),
                 (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        if stream_grant:
            return await relay_stream(self.app, dict(scope, headers=clean, raw_path=path.encode()),
                                      receive, send, body, alias)
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        # Never return upstream exception text, headers or model prose to a probe client.
        if (active or self.mode == "probe") and post:
            status, chunks = 502, bytearray()

            limit = 2 ** 20 if active else 65536

            async def collect(event):
                nonlocal status
                if event["type"] == "http.response.start":
                    status = event["status"]
                elif len(chunks) <= limit:
                    chunks.extend(event.get("body", b"")[:limit + 1 - len(chunks)])

            try:
                await self.app(dict(scope, headers=clean, raw_path=path.encode()), replay, collect)
            except Exception:
                if not active:
                    raise
                return await reject(502)
            if len(chunks) > limit:
                return await reject(502)
            if status != 200:
                code = status if 400 <= status < 600 else 502
                await send({"type": "http.response.start", "status": code,
                            "headers": [(b"content-type", b"application/json")]})
                return await send({"type": "http.response.body",
                                   "body": json.dumps(failure_receipt(chunks)).encode()})
            try:
                reply = json.loads(chunks, object_pairs_hook=unique)
                if active:
                    result = chat_response(reply)
                    result["model"] = obj["model"]
                else:
                    result = success_receipt(reply)
            except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
                return await reject(502)
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json")]})
            return await send({"type": "http.response.body",
                               "body": json.dumps(result).encode()})
        await self.app(dict(scope, headers=clean, raw_path=path.encode()), replay, send)


def main():
    directory = Path(os.environ["CREDENTIALS_DIRECTORY"])
    def key(name):
        value = (directory / name).read_bytes().strip()
        if len(value) < 20 or not value.isascii() or any(c <= 32 for c in value):
            raise ValueError("invalid credential")
        return value
    client, master = key("client"), key("master")
    if hmac.compare_digest(client, master):
        raise ValueError("separate credentials required")
    mode = "locked"
    catalog = None
    if "FORGE_ACTIVE" in os.environ:
        if os.environ["FORGE_ACTIVE"] != "go-v1" or "FORGE_ONCE" in os.environ:
            raise ValueError("conflicting gateway policy")
        catalog = active_catalog()
        mode = "probe"
    if "FORGE_FIXTURE_URL" in os.environ:
        if os.environ["FORGE_FIXTURE_URL"] != FIXTURE or socket.if_nameindex() != [(1, "lo")]:
            raise ValueError("fixture needs isolated loopback")
        mode = "fixture"
    elif os.environ.get("FORGE_ONCE") == "response-check-v1":
        mode = "probe"
    stream_client, stream_aliases = None, ()
    if "FORGE_OPENCODE_STREAM" in os.environ:
        if os.environ["FORGE_OPENCODE_STREAM"] != "go-v1":
            raise ValueError("conflicting gateway policy")
        if catalog is None or mode not in ("fixture", "probe"):
            raise ValueError("streaming requires active gateway")
        stream_aliases = parse_aliases(os.environ.get("FORGE_OPENCODE_STREAM_ALIASES", ""), catalog)
        stream_client = key("stream_client")
        if (hmac.compare_digest(stream_client, client)
                or hmac.compare_digest(stream_client, master)):
            raise ValueError("separate credentials required")
    elif "FORGE_OPENCODE_STREAM_ALIASES" in os.environ:
        raise ValueError("conflicting gateway policy")
    os.environ["FORGE_MASTER"] = master.decode()
    provider = key("provider") if mode == "probe" else None
    if stream_client is not None and provider is not None and hmac.compare_digest(stream_client, provider):
        raise ValueError("separate credentials required")
    os.environ["FORGE_PROVIDER"] = provider.decode() if provider is not None else "disabled"
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    with tempfile.TemporaryDirectory() as tmp:
        conf = Path(tmp) / "config.yaml"
        config = policy(mode, catalog)
        subscriptions = os.environ.get("FORGE_SUBSCRIPTIONS")
        if subscriptions is not None:
            if subscriptions != "auto-v1" or mode != "probe" or stream_client is None:
                raise ValueError("subscriptions require scoped streaming")
            import sys
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from subscription_routes import SubscriptionRoutes, configure, distinct
            lead, worker = key("lead"), key("worker")
            distinct(client, master, stream_client, provider, lead, worker)
            configure(config)
        conf.write_text(json.dumps(config))
        os.environ["CONFIG_FILE_PATH"] = str(conf)
        import uvicorn
        from litellm.proxy.proxy_server import app
        options = dict(client=client, master=master, mode=mode, catalog=catalog,
                       receipt=Path("/var/lib/forge-litellm/response-check-v1.attempt"),
                       stream_client=stream_client, stream_aliases=stream_aliases)
        if subscriptions is None:
            app.add_middleware(Admission, **options)
        else:
            from auto_decision import AutoDecision
            app.add_middleware(SubscriptionRoutes, lead_key=lead, worker_key=worker,
                               master=master, router=AutoDecision.installed(),
                               admission=lambda inner: Admission(inner, **options))
        uvicorn.run(app, host="127.0.0.1", port=4412, access_log=False, proxy_headers=False,
                    ws="none", log_level="warning", lifespan="on")


if __name__ == "__main__":
    main()
