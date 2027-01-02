"""Independent admission and settlement receipts in the LiteLLM gateway."""

import asyncio
import atexit
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.parse import urlsplit
from uuid import uuid4

from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import ProxyException

if __package__:
    from .owned_provider_binding import OPERATION_HEADER, REQUEST_HEADER, OwnedBodyBinding, bound_request
else:
    from owned_provider_binding import OPERATION_HEADER, REQUEST_HEADER, OwnedBodyBinding, bound_request

STATUS_ENV = "OPENCODE_RUN_PROVIDER_STATUS_SOCKET"
_ATTEMPT = "stack_owned_provider_attempt"
_OPERATION = re.compile(r"[0-9a-f]{32}")
_REQUEST = re.compile(r"[0-9a-f]{64}")
_CHAT = {"/chat/completions", "/v1/chat/completions"}
_FINISH = {"stop", "length", "tool_calls", "function_call", "content_filter"}
_LOG = logging.getLogger(__name__)


def _ident(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _private_dir(endpoint):
    parent = endpoint.parent
    st = parent.stat()
    if (not endpoint.is_absolute() or parent.resolve() != parent or not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.geteuid() or st.st_mode & 0o077):
        raise ValueError("owned provider socket requires a canonical private directory")


class Receipts:
    """Durable state scoped to one authoritative gateway, with no prompt or raw key."""

    def __init__(self, filename):
        self.filename = filename
        fd = os.open(filename, os.O_NOFOLLOW | os.O_CREAT | os.O_RDONLY, 0o600)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077 or st.st_nlink != 1:
                raise ValueError("owned provider receipts must be private")
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS owned_request (
                    operation TEXT NOT NULL, request TEXT NOT NULL,
                    attempt TEXT UNIQUE, key_hash TEXT, model TEXT, expires REAL,
                    state TEXT NOT NULL CHECK(state IN ('reserved', 'claimed', 'running', 'settled')),
                    PRIMARY KEY(operation, request)
                )
            """)

    def _connect(self):
        return sqlite3.connect(self.filename, timeout=0.35, isolation_level=None)

    def reserve(self, operation, request):
        with closing(self._connect()) as db:
            return db.execute("""
                INSERT OR IGNORE INTO owned_request(operation, request, state)
                SELECT ?, ?, 'reserved' WHERE NOT EXISTS (
                    SELECT 1 FROM owned_request WHERE operation = ? AND state != 'settled'
                )
            """, (operation, request, operation)).rowcount == 1

    def claim(self, operation, request, attempt, key_hash, model, expires):
        with closing(self._connect()) as db:
            return db.execute("""
                UPDATE owned_request SET attempt=?, key_hash=?, model=?, expires=?, state='claimed'
                WHERE operation=? AND request=? AND state='reserved' AND NOT EXISTS (
                    SELECT 1 FROM owned_request WHERE operation=? AND key_hash IS NOT NULL
                    AND (key_hash != ? OR model != ?)
                )
            """, (attempt, key_hash, model, expires, operation, request, operation, key_hash, model)).rowcount == 1

    def advance(self, attempt, before, after):
        with closing(self._connect()) as db:
            return db.execute("UPDATE owned_request SET state=? WHERE attempt=? AND state=?",
                              (after, attempt, before)).rowcount == 1

    def settled(self, operation):
        with closing(self._connect()) as db:
            count, pending = db.execute("SELECT count(*), sum(state != 'settled') FROM owned_request "
                                        "WHERE operation=?", (operation,)).fetchone()
            return count > 0 and pending == 0

    def grant(self, operation):
        with closing(self._connect()) as db:
            return db.execute("SELECT key_hash, model, min(expires) FROM owned_request "
                              "WHERE operation=? AND key_hash IS NOT NULL GROUP BY key_hash, model",
                              (operation,)).fetchone()


def _expiry(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        return 0
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


async def _current_grant(key_hash, model, original_expiry):
    """Read the real virtual-key grant and authoritative key spend without sending a model call."""
    from litellm.proxy.proxy_server import get_current_spend, prisma_client
    from litellm.redis.stores.spend_counters.types import key_counter

    if not prisma_client or datetime.now(timezone.utc).timestamp() >= original_expiry:
        return False
    key = await prisma_client.db.litellm_verificationtoken.find_unique(where={"token": key_hash})
    if (key is None or key.blocked or model not in (key.models or [])
            or (key.allowed_routes and not _CHAT.intersection(key.allowed_routes))
            or any(getattr(key, field, None) for field in (
                "user_id", "team_id", "organization_id", "project_id", "agent_id", "budget_id",
                "object_permission_id", "policies", "access_group_ids", "model_max_budget", "budget_limits",
            ))
            or _expiry(key.expires) <= datetime.now(timezone.utc).timestamp()
            or key.max_budget is None or not math.isfinite(key.max_budget) or key.max_budget <= 0):
        return False
    spend = await get_current_spend(counter_key=key_counter(key_hash), fallback_spend=key.spend or 0.0,
                                    max_budget=key.max_budget, recheck_recorded_spend=True)
    return math.isfinite(spend) and spend < key.max_budget


def _deny():
    return ProxyException(message="Owned provider request requires a valid admission and grant",
                          type="owned_provider_admission", param=None, code=409)


def _read_tags(data):
    proxy = data.get("proxy_server_request")
    headers = proxy.get("headers") if isinstance(proxy, Mapping) else None
    if not isinstance(headers, Mapping):
        return None
    lower = {str(key).lower(): value for key, value in headers.items()}
    if OPERATION_HEADER not in lower and REQUEST_HEADER not in lower:
        return None
    return lower.get(OPERATION_HEADER), lower.get(REQUEST_HEADER)


def _metadata(data):
    for name in ("metadata", "litellm_metadata"):
        raw = data.get(name)
        if isinstance(raw, dict):
            yield raw


def _attempt(kwargs):
    return next((value.get(_ATTEMPT) for value in _metadata(kwargs) if _ATTEMPT in value), None)


def _has_terminal_choice(response):
    return any(getattr(choice, "finish_reason", None) in _FINISH
               for choice in (getattr(response, "choices", None) or ()))


def _chat_deployment(model, provider):
    if not isinstance(model, str):
        return False
    if model.startswith("openai/") or provider == "openai":
        return True
    if model.startswith("opencode_go/") or provider == "opencode_go":
        from litellm.llms.opencode.common_utils import go_endpoint

        return go_endpoint(model) == "/v1/chat/completions"
    return False


class OwnedProvider(CustomLogger):
    def __init__(self, endpoint=None, *, current_grant=_current_grant):
        super().__init__()
        self.endpoint = Path(endpoint) if endpoint else None
        self.receipts = self.listener = self.lock = None
        self.startup = None
        self.current_grant = current_grant
        if self.endpoint is not None:
            _private_dir(self.endpoint)
            self.receipts = Receipts(self.endpoint.with_suffix(".sqlite3"))
            self.startup = asyncio.get_running_loop().create_task(self._listen())

    async def _listen(self):
        try:
            lock = self.endpoint.with_suffix(".lock")
            self.lock = os.open(lock, os.O_NOFOLLOW | os.O_CREAT | os.O_WRONLY, 0o600)
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.lexists(self.endpoint):
                info = self.endpoint.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise ValueError("cannot replace an untrusted owned provider endpoint")
                self.endpoint.unlink()
            self.listener = await asyncio.start_unix_server(self._control, path=self.endpoint, limit=4096)
            self.endpoint.chmod(0o600)

            def cleanup():
                self.endpoint.unlink(missing_ok=True)
                os.close(self.lock)

            atexit.register(cleanup)
        except (ValueError, OSError):
            if self.lock is not None:
                os.close(self.lock)
                self.lock = None
            _LOG.error("Owned provider authority socket unavailable")

    async def _control(self, reader, writer):
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=0.4)
            packet = json.loads(raw)
            operation, action = packet.get("operation"), packet.get("action")
            if not _ident(operation, _OPERATION):
                return
            if action == "admit" and _ident(packet.get("request"), _REQUEST):
                request = packet["request"]
                allowed = await asyncio.to_thread(self.receipts.reserve, operation, request)
                response = dict(operation=operation, request=request, admitted=allowed)
            elif action == "status":
                settled = await asyncio.to_thread(self.receipts.settled, operation)
                response = dict(operation=operation, state="settled" if settled else "unknown", continuable=settled)
            elif action == "authorize":
                grant = await asyncio.to_thread(self.receipts.grant, operation)
                allowed = grant is not None and await self.current_grant(*grant)
                response = dict(operation=operation, authorized=allowed)
            else:
                return
            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
        except (ValueError, OSError, AttributeError, TimeoutError, sqlite3.Error):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        for metadata in _metadata(data):
            metadata.pop(_ATTEMPT, None)
        tags = _read_tags(data)
        if tags is None:
            return None
        operation, request = tags
        model, key_hash = data.get("model"), user_api_key_dict.token
        expiry = _expiry(user_api_key_dict.expires)
        endpoint = (data.get("proxy_server_request") or {}).get("url", "")
        if (not self.listener or not _ident(operation, _OPERATION) or not _ident(request, _REQUEST)
                or bound_request.get() != tags
                or urlsplit(endpoint).path not in _CHAT or call_type != "acompletion"
                or not _ident(key_hash, _REQUEST) or not isinstance(model, str)
                or data.get("n", 1) != 1 or data.get("mock_response") is not None
                or not await self.current_grant(key_hash, model, expiry)):
            raise _deny()
        attempt = uuid4().hex
        if not await asyncio.to_thread(self.receipts.claim, operation, request, attempt, key_hash, model, expiry):
            raise _deny()
        data.setdefault("metadata", {})[_ATTEMPT] = attempt
        data.update(disable_fallbacks=True, num_retries=0, max_retries=0, caching=False,
                    litellm_session_id=operation)
        return data

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        attempt = _attempt(kwargs)
        if attempt is None:
            if _read_tags(kwargs) is not None:
                raise _deny()
            return None
        model = kwargs.get("model")
        provider = kwargs.get("custom_llm_provider")
        if (getattr(call_type, "value", None) != "acompletion" or not _chat_deployment(model, provider)
                or not await asyncio.to_thread(self.receipts.advance, attempt, "claimed", "running")):
            raise _deny()
        kwargs.update(max_retries=0, num_retries=0, disable_fallbacks=True, caching=False)
        return kwargs

    async def async_post_call_success_deployment_hook(self, request_data, response, call_type):
        attempt = _attempt(request_data)
        if attempt is not None and request_data.get("stream") is not True and _has_terminal_choice(response):
            await asyncio.to_thread(self.receipts.advance, attempt, "running", "settled")
        return response

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
        attempt = _attempt(request_data)
        terminal = False
        async for chunk in response:
            terminal = terminal or (attempt is not None and _has_terminal_choice(chunk))
            yield chunk
        if attempt is not None and terminal:
            await asyncio.to_thread(self.receipts.advance, attempt, "running", "settled")


def configure(source, destination):
    import yaml

    from provider_profiles import register_callbacks

    _private_dir(Path(os.environ[STATUS_ENV]))
    config = yaml.safe_load(Path(source).read_text())
    if not isinstance(config, dict):
        raise ValueError("owned gateway configuration must be a mapping")
    register_callbacks(config, ["owned_provider.guard"])
    config.setdefault("general_settings", {})["fail_closed_budget_enforcement"] = True
    Path(destination).write_text(json.dumps(config) + "\n")


def serve(config, port):
    import uvicorn

    path = Path(config).resolve(strict=True)
    if path.suffix not in (".yaml", ".yml"):
        raise ValueError("LiteLLM owned gateway configuration needs a .yaml or .yml path")
    os.environ["CONFIG_FILE_PATH"] = str(path)
    from litellm.proxy.proxy_server import app

    uvicorn.run(OwnedBodyBinding(app), host="127.0.0.1", port=int(port))


if __name__ == "__main__":
    import sys

    action, *args = sys.argv[1:]
    {"configure": configure, "serve": serve}[action](*args)
else:
    guard = OwnedProvider(os.environ.get(STATUS_ENV))
