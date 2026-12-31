"""Small scoped Auto routing middleware for the existing Forge gateway.

No listener, service or provider call is added here. Credentials that do not
belong to this middleware pass through unchanged to the existing Admission
middleware. Scoped requests reuse the existing streaming validator and an
bounded routing store for confirmed tool-continuation tiers.
"""

from collections import OrderedDict
import hashlib
import hmac
import json
import time
from route_state import State, header, digest

from auto_decision import DecisionError, TIER_MODELS, VALID_TIERS
from opencode_stream import stream_request, unique

MAX_BODY = 1024 * 1024
CACHE_MAX = 256
CACHE_TTL = 120
CACHE_DOMAIN = b"forge-scoped-auto-tier-v1\0"

LEAD_ALIASES = ("gpt-6.2-sol", "gpt-6.3-astra")
WORKER_ALIASES = ("auto",)
RESOLVED_ALIASES = tuple(TIER_MODELS.values())
_MODEL_TIER = {model: tier for tier, model in TIER_MODELS.items()}
_EFFORT = ("low", "medium", "high")
# Match the pre-migration OpenCode context_budget.OUT for verified deployments.
# Unknown routes retain the original ceiling, including when reached via Auto.
_REPLY_LIMIT = {
    name: 32000
    for name in ("gpt-6-luna", "forge-medium", "gpt-6.2-sol", "gpt-6.3-astra")
}
_REPLY_LIMIT["auto"] = min(_REPLY_LIMIT.get(name, 8192) for name in RESOLVED_ALIASES)
CATALOG = {
    alias: {
        "target": alias,
        "effort": _EFFORT,
        "thinking": (),
        "max_output_tokens": _REPLY_LIMIT.get(alias, 8192),
    }
    for alias in ("auto",) + RESOLVED_ALIASES
}


# OpenCode appends this exact assistant reminder on its last agent step.
# It is a presentation instruction, never a new assignment or grant.
_FINAL_STEP = "This is your last step: tools won't run. Reply with what you did, what's left, and what to do next."


def _prepare_final_step(obj):
    messages = obj.get("messages")
    if (
        not isinstance(messages, list)
        or len(messages) < 2
        or messages[-1] != {"role": "assistant", "content": _FINAL_STEP}
    ):
        return False
    if (
        not isinstance(messages[-2], dict)
        or messages[-2].get("role") not in ("user", "tool")
        or obj.get("tool_choice", "auto") not in ("auto", "none")
    ):
        raise ValueError("invalid final step")
    # Use a supported terminal role for strict wire validation. The entire
    # request (including tool schemas and message count) is still checked.
    messages[-1] = {"role": "user", "content": _FINAL_STEP}
    return True


def _summary_only(body):
    request = json.loads(body)
    for field in ("tools", "tool_choice", "parallel_tool_calls"):
        request.pop(field, None)
    return json.dumps(request, separators=(",", ":")).encode()


class ScopedAuto:
    def __init__(self, app, lead_key, worker_key, router, relay):
        if not callable(app):
            raise ValueError("app")
        if (
            type(lead_key) is not bytes
            or type(worker_key) is not bytes
            or not lead_key
            or not worker_key
        ):
            raise ValueError("keys")
        if hmac.compare_digest(lead_key, worker_key):
            raise ValueError("separate keys required")
        if not callable(getattr(router, "decide", None)):
            raise ValueError("router")
        if not callable(relay):
            raise ValueError("relay")
        self.app = app
        self.lead_key = lead_key
        self.worker_key = worker_key
        self.router = router
        self.relay = relay
        self._cache = OrderedDict()
        self.state = State()
        self._probing = set()

    def _cache_get(self, key, now):
        entry = self._cache.get(key)
        if entry is None:
            return None
        tier, stored = entry
        if now - stored >= CACHE_TTL:
            del self._cache[key]
            return None
        return tier

    def _cache_put(self, key, tier, now):
        self._cache.pop(key, None)
        expired = [
            k for k, (_, stored) in self._cache.items() if now - stored >= CACHE_TTL
        ]
        for k in expired:
            del self._cache[k]
        while len(self._cache) >= CACHE_MAX:
            self._cache.popitem(last=False)
        self._cache[key] = (tier, now)

    @staticmethod
    def _cache_key(client, messages):
        last = None
        for index, message in enumerate(messages):
            if message.get("role") == "user":
                last = index
        if last is None:
            return None
        prefix = messages[: last + 1]
        canonical = json.dumps(prefix, sort_keys=True, separators=(",", ":"))
        return hmac.new(
            client, CACHE_DOMAIN + canonical.encode("utf-8"), hashlib.sha256
        ).digest()

    @staticmethod
    def _decision(result):
        model = getattr(result, "model", None)
        if type(model) is not str and type(result) is str:
            model = str(result)
        if type(model) is not str or model not in RESOLVED_ALIASES:
            return None
        tier = getattr(result, "tier", None)
        if type(tier) is str:
            tier = tier.upper()
        if type(tier) is not str or tier not in VALID_TIERS:
            tier = _MODEL_TIER.get(model)
        if type(tier) is not str or tier not in VALID_TIERS:
            return None
        if TIER_MODELS.get(tier) != model:
            return None
        return model, tier

    @staticmethod
    async def _send(send, status, headers, body):
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        await send({"type": "http.response.body", "body": body})

    async def _reject(self, send, status):
        await self._send(send, status, [], b"denied")

    async def _models(self, send, lead):
        aliases = LEAD_ALIASES if lead else WORKER_ALIASES
        data = [
            {"id": alias, "object": "model", "owned_by": "forge", "created": 0}
            for alias in aliases
        ]
        await self._send(
            send,
            200,
            [(b"content-type", b"application/json")],
            json.dumps(
                {"object": "list", "data": data}, separators=(",", ":")
            ).encode(),
        )

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        headers = scope.get("headers", [])
        auth = [
            value
            for name, value in headers
            if isinstance(name, bytes) and name.lower() == b"authorization"
        ]
        if len(auth) > 1:
            return await self._reject(send, 401)
        if len(auth) != 1:
            return await self.app(scope, receive, send)
        value = auth[0]
        if not isinstance(value, bytes):
            return await self.app(scope, receive, send)
        lead = hmac.compare_digest(value, b"Bearer " + self.lead_key)
        worker = hmac.compare_digest(value, b"Bearer " + self.worker_key)
        if not (lead or worker):
            return await self.app(scope, receive, send)
        if scope.get("query_string"):
            return await self._reject(send, 403)
        method, path = scope.get("method"), scope.get("path")
        if (method, path) == ("GET", "/v1/models"):
            return await self._models(send, lead)
        if (method, path) != ("POST", "/v1/chat/completions"):
            return await self._reject(send, 403)
        return await self._chat(scope, receive, send, lead)

    async def _chat(self, scope, receive, send, lead):
        data = bytearray()
        while True:
            part = await receive()
            if not isinstance(part, dict) or part.get("type") != "http.request":
                return
            chunk = part.get("body", b"")
            if not isinstance(chunk, bytes):
                return await self._reject(send, 403)
            data.extend(chunk)
            if len(data) > MAX_BODY:
                return await self._reject(send, 413)
            if not part.get("more_body", False):
                break
        headers = scope.get("headers", [])
        try:
            obj = json.loads(bytes(data).decode("utf-8"), object_pairs_hook=unique)
            if not isinstance(obj, dict):
                raise ValueError("body")
            owner = self.lead_key if lead else self.worker_key
            session = digest(
                owner, b"session", header(headers, b"x-opencode-session-id")
            )
            # Keep Go affinity across OpenCode tool turns. Use the validated,
            # key-scoped digest, never the raw client ID. Preserve legacy callers.
            if session and not any(k.lower() == b"x-forge-session" for k, _ in headers):
                headers = [*headers, (b"x-forge-session", session.hex().encode("ascii"))]
            task = digest(owner, b"task", header(headers, b"x-local-task"))
            probe = header(headers, b"x-forge-recovery")
            if probe and (
                probe != b"check"
                or obj
                != {
                    "model": "gpt-6.2-sol" if lead else "auto",
                    "messages": [{"role": "user", "content": "Reply OK"}],
                    "stream": True,
                    "max_tokens": 32,
                }
            ):
                raise ValueError("invalid recovery probe")
            final_step = _prepare_final_step(obj)
            if lead:
                if obj.get("model") not in LEAD_ALIASES:
                    raise ValueError("model")
                alias, body = stream_request(
                    obj, headers, CATALOG, self.lead_key, LEAD_ALIASES
                )
            else:
                if obj.get("model") != "auto":
                    raise ValueError("model")
                _, preliminary = stream_request(
                    obj, headers, CATALOG, self.worker_key, WORKER_ALIASES
                )
        except (
            ValueError,
            TypeError,
            RecursionError,
            UnicodeDecodeError,
            AttributeError,
            KeyError,
        ):
            return await self._reject(send, 403)
        key = None
        if not lead:
            try:
                validated = json.loads(preliminary.decode("utf-8"))
                messages = validated["messages"]
                if final_step:
                    # Keep the original tool continuation and its trusted tier.
                    messages = messages[:-1]
                key = self._cache_key(self.worker_key, messages)
                now = time.monotonic()
                if key is None:
                    return await self._reject(send, 403)
                if self.state.db is not None and not session:
                    # Without a session there is no safe owner for a later tool result.
                    key = None
                if session and key:
                    key = digest(self.worker_key, b"assignment", session + key)
                if session and self.state.db is not None:
                    confirmed = self.state.get(key, CACHE_TTL)
                else:
                    confirmed = self._cache_get(key, now)
                if (
                    (session or self.state.db is not None)
                    and messages[-1]["role"] == "tool"
                    and confirmed is None
                ):
                    return await self._send(
                        send,
                        409,
                        [(b"content-type", b"application/json")],
                        b'{"error":{"code":"routing_state_missing","message":"Reopen the assignment and review tool outcomes before resuming."}}',
                    )
                try:
                    if probe:
                        # The only allowed payload above is a fixed 32-token health check.
                        # Never send an arbitrary worker assignment to a chosen route.
                        from auto_decision import Decision

                        decision = Decision("MEDIUM", "account-check")
                    else:
                        decision = await self.router.decide(
                            messages, confirmed_tier=confirmed
                        )
                except DecisionError:
                    return await self._reject(send, 403)
                except Exception:
                    return await self._reject(send, 502)
                try:
                    parsed = self._decision(decision)
                    source = getattr(decision, "source", None)
                except Exception:
                    parsed = None
                if parsed is None:
                    return await self._reject(send, 502)
                model, tier = parsed
                continuation = messages[-1].get("role") == "tool"
                if continuation or source == "continuation":
                    if confirmed is None or tier != confirmed:
                        return await self._reject(send, 403)
                validated.pop("extra_headers", None)
                validated["model"] = model
                if (
                    model == "forge-medium"
                    and validated.get("reasoning_effort") == "medium"
                ):
                    validated["reasoning_effort"] = "low"
                _, body = stream_request(
                    validated, headers, CATALOG, self.worker_key, (model,)
                )

            except (
                ValueError,
                TypeError,
                RecursionError,
                UnicodeDecodeError,
                AttributeError,
                KeyError,
            ):
                return await self._reject(send, 403)
        if final_step:
            body = _summary_only(body)
        relay_scope = {
            "recovery_probe": probe,
            "requested_effort": obj.get("reasoning_effort"),
            "type": "http",
            "method": "POST",
            "path": "/v1/chat/completions",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
        started = False

        async def downstream(event):
            nonlocal started
            if isinstance(event, dict) and event.get("type") == "http.response.start":
                started = True
            await send(event)

        public_alias = alias if lead else "auto"
        if lead:
            model = alias
            tier = _MODEL_TIER[model]
        account = "go" if model == "forge-medium" else "chatgpt"
        blocked = self.state.blocked(account)
        if blocked is not None and not probe:
            return await self._send(
                send,
                401,
                [(b"content-type", b"application/json")],
                json.dumps(
                    {
                        "error": {
                            "code": "account_reauthentication_required",
                            "account": account,
                            "message": "Sign in again and verify the affected account.",
                        }
                    }
                ).encode(),
            )
        if probe and (blocked is None or account in self._probing):
            return await self._reject(send, 409)
        if lead and alias == "gpt-6.2-sol":
            direct = json.loads(body)
            direct.setdefault("reasoning_effort", "medium")
            body = json.dumps(direct).encode()
        if probe:
            self._probing.add(account)
        try:
            result = await self.relay(
                relay_scope, receive, downstream, body, public_alias
            )
            if isinstance(result, dict):
                if "primary_attempt" in result:
                    self.state.record(
                        account,
                        session,
                        task,
                        model,
                        tier,
                        json.loads(body).get("reasoning_effort"),
                        result["primary_attempt"],
                    )
                self.state.record(
                    result.get("account", account),
                    session,
                    task,
                    result.get("resolved", model),
                    tier,
                    result.get("effort", json.loads(body).get("reasoning_effort")),
                    result,
                    probe=blocked,
                    depth=int("primary_attempt" in result),
                )
            if (
                key is not None
                and not probe
                and (
                    result is None
                    or (result.get("status") == 200 and result.get("completed"))
                )
            ):
                if session and self.state.db is not None:
                    self.state.put(key, tier, CACHE_TTL, CACHE_MAX)
                else:
                    self._cache_put(key, tier, time.monotonic())
        except Exception:
            if not started:
                await self._reject(send, 502)
        finally:
            if probe:
                self._probing.discard(account)
