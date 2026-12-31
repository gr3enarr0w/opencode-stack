"""Route already-scoped OpenCode requests through the existing LiteLLM app."""

import json
import hmac
import asyncio, socket, struct
from opencode_stream import relay_stream

GPT = ("gpt-6-luna", "gpt-6.2-sol", "gpt-6.3-astra")


TERRA = "gpt-6.1-terra"
FALLBACK = {
    GPT[0]: "forge-medium",
    "forge-medium": TERRA,
    GPT[1]: "claude-sonnet-5-5",
    GPT[2]: "claude-opus-5-5",
}
OUTAGE = (429, 502, 503, 504)
ADDRESS = b"\0forge-claude-consult-v1"


async def consult(model, messages):
    async with asyncio.timeout(115):
        reader, writer = await asyncio.open_unix_connection(ADDRESS, limit=2**20)
        try:
            sock = writer.get_extra_info("socket")
            _, uid, _ = struct.unpack(
                "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if uid != 1000:
                raise PermissionError("unexpected consultation owner")
            writer.write(
                json.dumps(dict(model=model, messages=messages)).encode() + b"\n"
            )
            await writer.drain()
            result = json.loads(await reader.readline())
            if not isinstance(result, str) or not result.strip():
                raise ValueError("invalid consultation")
            return result
        finally:
            writer.close()
            await writer.wait_closed()


def configure(config):
    """Only add internal deployments. Admission still owns public visibility."""
    if any(row["model_name"] in (*GPT, TERRA) for row in config["model_list"]):
        raise ValueError("overlapping deployment")
    for model in (*GPT, TERRA):
        config["model_list"].append(
            dict(
                model_name=model,
                litellm_params=dict(
                    model="chatgpt/" + model,
                    num_retries=0,
                    max_retries=0,
                    drop_params=True,
                ),
            )
        )


def distinct(*keys):
    for i, key in enumerate(keys):
        if (
            not isinstance(key, bytes)
            or len(key) < 20
            or any(hmac.compare_digest(key, other) for other in keys[:i])
        ):
            raise ValueError("distinct credentials required")


class SubscriptionRoutes:
    """Outermost middleware. Non-subscription clients keep the original checks."""

    def __init__(self, app, lead_key, worker_key, master, router, admission):
        from scoped_auto import ScopedAuto

        distinct(lead_key, worker_key, master)
        self.app = app
        self.master = master
        self.routes = ScopedAuto(
            admission(app), lead_key, worker_key, router, self.relay
        )

    async def __call__(self, scope, receive, send):
        return await self.routes(scope, receive, send)

    def _attempt_scope(self, body):
        # Starlette mutates the scope and LiteLLM caches parsed_body on it.
        # Build each internal POST from scratch, including its own headers.
        path = "/v1/chat/completions"
        return {
            "type": "http",
            "method": "POST",
            "http_version": "1.1",
            "scheme": "http",
            "server": ("127.0.0.1", 4412),
            "client": ("127.0.0.1", 0),
            "root_path": "",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [
                (b"authorization", b"Bearer " + self.master),
                (b"host", b"127.0.0.1:4412"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }

    async def relay(self, scope, receive, send, body, alias):
        obj = json.loads(body)
        model = obj["model"]
        if not (
            (alias == "auto" and model in (*GPT, "forge-medium"))
            or (alias in GPT[1:] and alias == model)
        ):
            raise ValueError("invalid route")
        original = obj.copy()
        if model in GPT:
            obj.pop("extra_headers", None)
            body = json.dumps(obj).encode()
        held = []
        forwarded = False

        async def primary(event):
            nonlocal forwarded
            if held or (not forwarded and event.get("status") in OUTAGE):
                held.append(event)
            else:
                forwarded = True
                await send(event)

        first = await relay_stream(
            self.app, self._attempt_scope(body), receive, primary, body, alias
        )
        if not held or first.get("cancelled"):
            return first
        target = FALLBACK[model]
        account = (
            "go"
            if target == "forge-medium"
            else "chatgpt"
            if target == TERRA
            else "claude"
        )
        # Only a confirmed upstream outage before any visible response qualifies.
        native = account == "claude"
        if (
            forwarded
            or first.get("status") not in OUTAGE
            or scope.get("recovery_probe")
            or self.routes.state.blocked(account) is not None
            or native
            and (
                original.get("tool_choice") not in (None, "auto", "none")
                or any(
                    m.get("role") == "tool" or m.get("tool_calls")
                    for m in original["messages"]
                )
                or len(json.dumps(original["messages"]).encode()) > 60000
            )
        ):
            for event in held:
                await send(event)
            return first
        original["model"] = target
        effort = scope.get("requested_effort")
        if target == TERRA:
            original.pop("extra_headers", None)
            if effort:
                original["reasoning_effort"] = effort
        if target == "forge-medium" and effort == "medium":
            original["reasoning_effort"] = "low"

        async def native_app(scope, receive, send):
            text = await consult(target, original["messages"])
            chunk = {
                "choices": [
                    {"index": 0, "delta": {"content": text}, "finish_reason": "stop"}
                ]
            }
            await send(dict(type="http.response.start", status=200, headers=[]))
            await send(
                dict(
                    type="http.response.body",
                    body=b"data: "
                    + json.dumps(chunk).encode()
                    + b"\n\ndata: [DONE]\n\n",
                    more_body=False,
                )
            )

        data = json.dumps(original).encode()
        second = await relay_stream(
            native_app if native else self.app,
            self._attempt_scope(data),
            receive,
            send,
            data,
            alias,
        )
        return dict(
            second,
            primary_attempt=first,
            resolved=target,
            account=account,
            effort=None if native else original.get("reasoning_effort"),
        )
