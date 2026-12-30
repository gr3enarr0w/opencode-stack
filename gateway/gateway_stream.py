#!/usr/bin/env python3
"""Narrow authenticated streaming gateway adapter over an install-plan preview.

The adapter is intentionally local and fixture-oriented. It proves authentication,
grant scoping, streaming, cancellation and single-record accounting against
synthetic upstreams, with an optional caller-supplied TLS listener for private
endpoint verification. It does not deploy, activate, read real credentials or
write client configuration.
"""

import argparse
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import ssl
import threading
import uuid
from urllib.parse import urlsplit

from broker import ALLOWED as ALLOWED_CHAT_FIELDS, ALIAS as WORK_ALIAS
from delivery_accounting import tokens as valid_token_count, valid_id
import install_plan

SCHEMA_VERSION = 1
DESKTOP_EVIDENCE_SCHEMA = 1
DESKTOP_CLIENT_ENV = "OPENCODE_DESKTOP_TEST_CLIENT"
DESKTOP_DENIED_ROUTES = (
    "/v1/admin", "/v1/data", "/v1/usage", "/v1/accounts", "/admin",
)
IDENTITY_HEADER = "X-OpenCode-Gateway-Identity"
CLIENT_SURFACES = ("terminal", "desktop")
GRANT_NAMES = ("lead", "worker")
MAX_BODY = 512 * 1024
MAX_EVENT = 512 * 1024
MAX_STREAM = 8 * MAX_BODY
MAX_RESPONSE = 8 * MAX_BODY
MAX_EVENT_COUNT = 100_000
MODEL_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
GRANT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
HOST = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
TOKEN = re.compile(r"^[\x21-\x7e]{1,512}$")
ENV_TEMPLATE = re.compile(r"^\{env:([A-Za-z_][A-Za-z0-9_]*)\}$")
ENV_REF = re.compile(r"^env:([A-Za-z_][A-Za-z0-9_]*)$")
USAGE_FIELDS = (
    "prompt_tokens", "completion_tokens", "total_tokens", "output_tokens",
    "reasoning_tokens", "cache_read_input_tokens", "cache_write_input_tokens",
)
ACCOUNTING_STATUSES = frozenset({
    "completed", "cancelled", "malformed_stream", "malformed_response",
    "upstream_denied", "upstream_error", "ambiguous",
})


class GatewayError(Exception):
    """Base error with an optional stable status and code."""

    def __init__(self, message, *, status=None, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


class ConfigError(GatewayError):
    """Invalid configuration or install-plan report."""


class AuthError(GatewayError):
    """Authentication or authorization rejection."""


class IdentityError(GatewayError):
    """The endpoint did not prove the expected gateway identity."""


class GatewayClientError(GatewayError):
    """A client request failed with a protocol or HTTP status error."""


class GatewayTransportError(GatewayError):
    """A client could not reach the configured endpoint."""


class DesktopClientError(GatewayError):
    """The real Desktop client could not be resolved or verified."""


class SSEProtocolError(ValueError):
    """Malformed SSE or JSON payload."""


def _valid_host(host):
    if not isinstance(host, str) or not host or len(host) > 253:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return host == "localhost" or bool(HOST.fullmatch(host))


def is_loopback(host):
    if not isinstance(host, str):
        return False
    value = host.lower().rstrip(".")
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def parse_endpoint(endpoint):
    """Validate one client/upstream endpoint and return its canonical form."""
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 2048:
        raise ConfigError("endpoint must be a bounded URL string")
    if any(ord(ch) < 32 or ch.isspace() for ch in endpoint) or "\\" in endpoint:
        raise ConfigError("endpoint contains unsafe characters")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        raise ConfigError("endpoint is not a valid URL") from None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "@" in parsed.netloc
    ):
        raise ConfigError("endpoint must be a plain http(s) URL without userinfo or query")
    host = parsed.hostname.rstrip(".").lower()
    if not _valid_host(host):
        raise ConfigError("endpoint host is invalid")
    if port is not None and not 1 <= port <= 65535:
        raise ConfigError("endpoint port is invalid")
    path = parsed.path or "/"
    if path != "/v1" and path != "/v1/":
        raise ConfigError("gateway endpoint path must be /v1")
    loopback = is_loopback(host)
    if not loopback and parsed.scheme != "https":
        raise ConfigError("a non-loopback endpoint requires https")
    netloc = "[" + host + "]" if ":" in host else host
    if port is not None:
        netloc += ":" + str(port)
    return {
        "scheme": parsed.scheme,
        "host": host,
        "port": port or (443 if parsed.scheme == "https" else 80),
        "explicit_port": port,
        "path": "/v1",
        "loopback": loopback,
        "canonical": parsed.scheme + "://" + netloc + "/v1",
    }


def validate_identity(value):
    if not isinstance(value, str) or not IDENTITY.fullmatch(value):
        raise ConfigError("server identity must be a short public identifier")
    return value


def _client_ssl_context(context):
    if context is None:
        return ssl.create_default_context()
    if not isinstance(context, ssl.SSLContext):
        raise ConfigError("client SSL context must be an ssl.SSLContext")
    if context.verify_mode == ssl.CERT_NONE or not context.check_hostname:
        raise ConfigError("client SSL context must verify certificates and hostnames")
    return context


def _server_ssl_context(context):
    if context is None:
        return None
    if not isinstance(context, ssl.SSLContext):
        raise ConfigError("server SSL context must be an ssl.SSLContext")
    return context


@dataclass(frozen=True)
class Grant:
    name: str
    models: tuple


@dataclass(frozen=True)
class Credential:
    id: str
    grant: str
    client: str


@dataclass(frozen=True)
class IssuedCredential:
    id: str
    grant: str
    client: str
    token: str = field(repr=False)


def default_grants(model_alias="auto"):
    """Return distinct lead and worker model grants without wildcards."""
    alias = model_alias if isinstance(model_alias, str) and MODEL_ALIAS.fullmatch(model_alias) else "auto"
    lead = tuple(dict.fromkeys((alias, WORK_ALIAS)))
    worker = (WORK_ALIAS,)
    return {"lead": lead, "worker": worker}


def normalize_grants(grants):
    if grants is None:
        grants = default_grants()
    if not isinstance(grants, dict) or not grants:
        raise ConfigError("grants must be a nonempty mapping")
    missing = set(GRANT_NAMES) - set(grants)
    if missing:
        raise ConfigError("lead and worker grants are required")
    if set(grants) - set(GRANT_NAMES):
        raise ConfigError("only lead and worker grants are supported")
    normalized = {}
    for name, raw in grants.items():
        if not isinstance(name, str) or not GRANT_NAME.fullmatch(name):
            raise ConfigError("grant name is invalid")
        if isinstance(raw, Grant):
            models = raw.models
        elif isinstance(raw, (list, tuple)):
            models = tuple(raw)
        else:
            raise ConfigError(f"grant {name} must list model aliases")
        if not models:
            raise ConfigError(f"grant {name} requires at least one model")
        seen = []
        for model in models:
            if not isinstance(model, str) or not MODEL_ALIAS.fullmatch(model):
                raise ConfigError(f"grant {name} contains an invalid model alias")
            if model not in seen:
                seen.append(model)
        normalized[name] = Grant(name, tuple(seen))
    if set(normalized["lead"].models) == set(normalized["worker"].models):
        raise ConfigError("lead and worker grants must have distinct model scopes")
    return normalized


def _rebuild_grants(normalized):
    return {name: list(grant.models) for name, grant in normalized.items()}


def prepare_clients(report, *, server_identity, grants=None):
    """Validate an install_plan preview and render both client surfaces.

    The returned object contains environment references and the public endpoint
    only. It never writes files or contains an actual credential value.
    """
    identity = validate_identity(server_identity)
    if not isinstance(report, dict):
        raise ConfigError("preview report must be an object")
    if report.get("schema_version") != SCHEMA_VERSION or report.get("mode") != "preview":
        raise ConfigError("expected an install_plan schema version 1 preview report")
    if report.get("status") != "ready" or report.get("blocked") is not False:
        raise ConfigError("preview report is blocked and cannot prepare clients")
    topology = report.get("topology")
    if not isinstance(topology, dict):
        raise ConfigError("preview report is missing topology")
    if topology.get("direct_client_provider_access") is not False:
        raise ConfigError("preview report allows direct client provider access")
    if topology.get("client_local") is not True:
        raise ConfigError("client components must remain local")
    endpoints = report.get("client_endpoints")
    if not isinstance(endpoints, dict) or endpoints.get("provider_access") != "gateway-only":
        raise ConfigError("preview report must keep provider access gateway-only")
    gateway = endpoints.get("gateway")
    if not isinstance(gateway, dict) or not isinstance(gateway.get("url"), str):
        raise ConfigError("preview report is missing the client gateway endpoint")
    settings = report.get("client_settings")
    if not isinstance(settings, dict) or settings.get("equivalent") is not True:
        raise ConfigError("terminal and desktop client settings must be equivalent")
    terminal = settings.get("terminal")
    desktop = settings.get("desktop")
    if not isinstance(terminal, dict) or not isinstance(desktop, dict) or terminal != desktop:
        raise ConfigError("terminal and desktop client settings differ")
    expected_settings = {
        "provider", "model", "endpoint", "credential_ref", "api_key", "env",
        "provider_access", "direct_provider_access", "policies",
    }
    if set(terminal) != expected_settings:
        raise ConfigError("client settings contain unexpected fields")
    if terminal.get("provider_access") != "gateway-only":
        raise ConfigError("client settings must keep provider access gateway-only")
    if terminal.get("direct_provider_access") is not False:
        raise ConfigError("client settings must prohibit direct provider access")

    endpoint_info = parse_endpoint(terminal.get("endpoint"))
    gateway_info = parse_endpoint(gateway.get("url"))
    if gateway_info["canonical"] != endpoint_info["canonical"]:
        raise ConfigError("client settings and client endpoint disagree")
    remote_gateway = topology.get("remote_gateway")
    if type(remote_gateway) is not bool:
        raise ConfigError("preview topology is missing the remote gateway flag")
    if (
        topology.get("client_endpoint_local") is not endpoint_info["loopback"]
        or gateway.get("local") is not endpoint_info["loopback"]
        or gateway.get("remote_gateway") is not remote_gateway
    ):
        raise ConfigError("preview endpoint topology is inconsistent")
    if remote_gateway:
        if endpoint_info["loopback"] or endpoint_info["scheme"] != "https" or gateway.get("transport") != "https":
            raise ConfigError("a remote gateway requires a remote https endpoint")

    provider = terminal.get("provider")
    model = terminal.get("model")
    if not isinstance(provider, str) or not provider:
        raise ConfigError("client settings are missing the gateway provider")
    if not isinstance(model, str) or not model.startswith(provider + "/"):
        raise ConfigError("client model must belong to the configured gateway provider")
    model_alias = model[len(provider) + 1:]
    if not MODEL_ALIAS.fullmatch(model_alias):
        raise ConfigError("client model alias is invalid")
    expected_policies = [
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        {"action": "provider.use", "resource": provider, "effect": "allow"},
    ]
    if terminal.get("policies") != expected_policies:
        raise ConfigError("client settings must deny provider use outside the gateway provider")

    credential_ref = terminal.get("credential_ref")
    ref_match = ENV_REF.fullmatch(credential_ref) if isinstance(credential_ref, str) else None
    if ref_match is None:
        raise ConfigError("client credential must use an env reference")
    env_name = ref_match.group(1)
    env = terminal.get("env")
    api_key = terminal.get("api_key")
    template = ENV_TEMPLATE.fullmatch(api_key) if isinstance(api_key, str) else None
    if env != [env_name] or template is None or template.group(1) != env_name:
        raise ConfigError("client credential env reference is inconsistent")

    normalized_grants = normalize_grants(grants if grants is not None else default_grants(model_alias))
    shared = copy.deepcopy(terminal)
    shared["server_identity"] = identity
    shared["identity_header"] = IDENTITY_HEADER
    transport = gateway.get("transport") or ("loopback" if endpoint_info["loopback"] else "https")
    terminal_out = copy.deepcopy(shared)
    desktop_out = copy.deepcopy(shared)
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "client-config",
        "status": "ready",
        "network_contacted": False,
        "endpoint": endpoint_info["canonical"],
        "endpoint_local": endpoint_info["loopback"],
        "transport": transport,
        "remote_gateway": bool(topology.get("remote_gateway")),
        "server_identity": identity,
        "identity_header": IDENTITY_HEADER,
        "provider": provider,
        "model": model,
        "model_alias": model_alias,
        "credential_ref": credential_ref,
        "env": [env_name],
        "api_key": api_key,
        "provider_access": "gateway-only",
        "direct_provider_access": False,
        "grants": _rebuild_grants(normalized_grants),
        "terminal": terminal_out,
        "desktop": desktop_out,
        "equivalent": terminal_out == desktop_out,
    }


class CredentialStore:
    """In-memory scoped credential issuance, revocation and authentication."""

    def __init__(self, grants=None):
        self.grants = normalize_grants(grants)
        self._records = {}
        self._digests = {}
        self._lock = threading.Lock()

    def issue(self, grant, client, *, token=None):
        if grant not in self.grants:
            raise ConfigError("unknown credential grant")
        if client not in CLIENT_SURFACES:
            raise ConfigError("credential client must be terminal or desktop")
        if token is None:
            token = "gws_" + secrets.token_urlsafe(32)
        elif not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise ConfigError("credential token is malformed")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        credential_id = uuid.uuid4().hex
        with self._lock:
            if digest in self._digests:
                raise ConfigError("duplicate credential token")
            self._records[credential_id] = {
                "id": credential_id,
                "grant": grant,
                "client": client,
                "digest": digest,
                "revoked": False,
            }
            self._digests[digest] = credential_id
        return IssuedCredential(credential_id, grant, client, token)

    def revoke(self, credential_id):
        with self._lock:
            record = self._records.get(credential_id)
            if record is None:
                raise KeyError("unknown credential")
            record["revoked"] = True

    def authenticate(self, authorization):
        if not isinstance(authorization, str) or not authorization.strip():
            raise AuthError("Authentication required", status=401, code="missing_credentials")
        if "\r" in authorization or "\n" in authorization:
            raise AuthError("Invalid credentials", status=401, code="invalid_credentials")
        scheme, separator, value = authorization.partition(" ")
        token = value.strip()
        if scheme.lower() != "bearer" or not separator or not token or any(ch.isspace() for ch in token):
            raise AuthError("Invalid credentials", status=401, code="invalid_credentials")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock:
            credential_id = self._digests.get(digest)
            record = self._records.get(credential_id) if credential_id else None
            if record is None:
                raise AuthError("Invalid credentials", status=401, code="invalid_credentials")
            if record["revoked"]:
                raise AuthError("Credential has been revoked", status=401, code="revoked_credentials")
            return Credential(record["id"], record["grant"], record["client"])

    def models(self, grant):
        if grant not in self.grants:
            raise ConfigError("unknown credential grant")
        return list(self.grants[grant].models)

    def authorize_model(self, credential, model):
        if model not in self.grants[credential.grant].models:
            raise AuthError("Credential is not scoped for this model", status=403, code="model_not_granted")
        return model


class AccountingLedger:
    """Append-only sanitized dispatch ledger with one row per dispatch ID."""

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else None
        self._rows = []
        self._ids = set()
        self._lock = threading.Lock()

    def record(self, row):
        if not isinstance(row, dict):
            raise ValueError("accounting row must be an object")
        dispatch = row.get("dispatch")
        if not valid_id(dispatch):
            raise ValueError("accounting row has an invalid dispatch ID")
        attempt = row.get("attempt_id")
        if not isinstance(attempt, str) or not re.fullmatch(r"[a-f0-9]{64}", attempt):
            raise ValueError("accounting row has an invalid attempt ID")
        if row.get("status") not in ACCOUNTING_STATUSES:
            raise ValueError("accounting row has an unknown status")
        if type(row.get("dispatch_attempts")) is not int or row.get("dispatch_attempts") != 1:
            raise ValueError("accounting row must describe exactly one dispatch attempt")
        for field_name in USAGE_FIELDS:
            value = row.get(field_name)
            if value is not None and not valid_token_count(value):
                raise ValueError("accounting row has an invalid token count")
        tool_count = row.get("tool_call_count")
        if type(tool_count) is not int or tool_count < 0:
            raise ValueError("accounting row has an invalid tool call count")
        encoded = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        with self._lock:
            if dispatch in self._ids:
                raise ValueError("dispatch already has an accounting record")
            if self.path is not None:
                descriptor = os.open(
                    self.path,
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                    0o600,
                )
                try:
                    os.fchmod(descriptor, 0o600)
                    data = encoded.encode("utf-8") + b"\n"
                    while data:
                        written = os.write(descriptor, data)
                        if written <= 0:
                            raise OSError("short accounting write")
                        data = data[written:]
                finally:
                    os.close(descriptor)
            self._ids.add(dispatch)
            self._rows.append(copy.deepcopy(row))
        return copy.deepcopy(row)

    def rows(self):
        with self._lock:
            return copy.deepcopy(self._rows)


def _utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _reject_constant(_value):
    raise ValueError("non-finite number")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _decode_json_object(raw):
    try:
        text = raw.decode("utf-8")
        value = json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        raise SSEProtocolError("invalid JSON") from None
    if not isinstance(value, dict):
        raise SSEProtocolError("expected a JSON object")
    return value


def _encode_json(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")


def iter_sse_blocks(response, *, max_event=MAX_EVENT, max_total=MAX_STREAM):
    """Yield complete SSE blocks as (raw_bytes, fields, data_lines)."""
    lines = []
    total = 0
    while True:
        raw = response.readline(max_event + 1)
        if raw == b"":
            if lines:
                raise SSEProtocolError("truncated_event")
            return
        total += len(raw)
        if len(raw) > max_event or total > max_total:
            raise SSEProtocolError("event_too_large")
        if raw in (b"\n", b"\r\n"):
            if not lines:
                continue
            block = b"".join(lines) + raw
            fields = {}
            data = []
            for line in lines:
                text = line.rstrip(b"\r\n")
                if text.startswith(b"data:"):
                    value = text[5:]
                    if value.startswith(b" "):
                        value = value[1:]
                    data.append(value)
                elif text.startswith(b"event:"):
                    fields["event"] = text[6:].strip().decode("utf-8", "replace")
                elif text.startswith(b":") or text.startswith(b"id:") or text.startswith(b"retry:"):
                    continue
                else:
                    raise SSEProtocolError("invalid_sse_line")
            lines = []
            if not data and not fields:
                continue
            yield block, fields, data
        else:
            lines.append(raw)


def _token_or_none(value, label):
    if value is None:
        return None
    if not valid_token_count(value):
        raise SSEProtocolError(f"invalid {label}")
    return value


def _inspect_usage(value, usage):
    if value is None:
        return
    if not isinstance(value, dict):
        raise SSEProtocolError("invalid usage")
    for label in ("prompt_tokens", "completion_tokens", "total_tokens",
                  "input_tokens", "output_tokens"):
        if label in value:
            _token_or_none(value[label], label)
    details = value.get("completion_tokens_details")
    if details is not None and not isinstance(details, dict):
        raise SSEProtocolError("invalid completion token details")
    prompt_details = value.get("prompt_tokens_details")
    if prompt_details is not None and not isinstance(prompt_details, dict):
        raise SSEProtocolError("invalid prompt token details")
    prompt = value.get("prompt_tokens", value.get("input_tokens"))
    completion = value.get("completion_tokens", value.get("output_tokens"))
    if prompt is not None:
        usage["prompt_tokens"] = prompt
    if completion is not None:
        usage["completion_tokens"] = completion
        usage["output_tokens"] = completion
    if value.get("total_tokens") is not None:
        usage["total_tokens"] = value["total_tokens"]
    reasoning = None
    if isinstance(details, dict):
        reasoning = _token_or_none(details.get("reasoning_tokens"), "reasoning_tokens")
    if reasoning is None:
        reasoning = _token_or_none(value.get("reasoning_tokens"), "reasoning_tokens")
    if reasoning is not None:
        usage["reasoning_tokens"] = reasoning
    cached = None
    if isinstance(prompt_details, dict):
        cached = _token_or_none(prompt_details.get("cached_tokens"), "cached_tokens")
    if cached is None:
        cached = _token_or_none(value.get("cache_read_input_tokens"), "cache_read_input_tokens")
    if cached is not None:
        usage["cache_read_input_tokens"] = cached
    writes = _token_or_none(value.get("cache_creation_input_tokens"), "cache_creation_input_tokens")
    if writes is not None:
        usage["cache_write_input_tokens"] = writes


def _inspect_tool_call(call, tool_state, stream, *, default_index=0):
    if not isinstance(call, dict):
        raise SSEProtocolError("invalid tool call")
    index = call.get("index", default_index)
    if type(index) is not int or not 0 <= index <= 1000:
        raise SSEProtocolError("invalid tool index")
    call_id = call.get("id")
    if call_id is not None and not isinstance(call_id, str):
        raise SSEProtocolError("invalid tool id")
    slot = tool_state.setdefault(
        index, {"id": None, "name": "", "arguments": ""}
    )
    if call_id:
        slot["id"] = call_id
    function = call.get("function")
    if function is None:
        if not stream:
            raise SSEProtocolError("invalid tool function")
        return
    if not isinstance(function, dict):
        raise SSEProtocolError("invalid tool function")
    name = function.get("name")
    arguments = function.get("arguments")
    if name is not None and not isinstance(name, str):
        raise SSEProtocolError("invalid tool name")
    if arguments is not None and not isinstance(arguments, str):
        raise SSEProtocolError("invalid tool arguments")
    if not stream and (not isinstance(name, str) or not name):
        raise SSEProtocolError("invalid tool name")
    if not stream and not isinstance(arguments, str):
        raise SSEProtocolError("invalid tool arguments")
    if name:
        slot["name"] += name
    if arguments is not None:
        if stream:
            slot["arguments"] += arguments
        else:
            slot["arguments"] = arguments


def _inspect_stream_event(event, usage, tool_state):
    if not isinstance(event, dict):
        raise SSEProtocolError("stream event must be an object")
    if isinstance(event.get("error"), dict):
        raise SSEProtocolError("upstream error event")
    if "usage" in event:
        _inspect_usage(event.get("usage"), usage)
    choices = event.get("choices")
    if choices is None:
        if "usage" not in event:
            raise SSEProtocolError("missing choices")
        return
    if not isinstance(choices, list):
        raise SSEProtocolError("invalid choices")
    for choice in choices:
        if not isinstance(choice, dict):
            raise SSEProtocolError("invalid choice")
        delta = choice.get("delta")
        if delta is not None:
            if not isinstance(delta, dict):
                raise SSEProtocolError("invalid delta")
            content = delta.get("content")
            if content is not None and not isinstance(content, str):
                raise SSEProtocolError("invalid delta content")
            tool_calls = delta.get("tool_calls")
            if tool_calls is not None:
                if not isinstance(tool_calls, list):
                    raise SSEProtocolError("invalid tool_calls")
                for call in tool_calls:
                    _inspect_tool_call(call, tool_state, True)
        finish_reason = choice.get("finish_reason")
        if finish_reason is not None and not isinstance(finish_reason, str):
            raise SSEProtocolError("invalid finish reason")


def _inspect_nonstream_response(payload, usage, tool_state):
    if not isinstance(payload, dict):
        raise SSEProtocolError("response must be an object")
    if isinstance(payload.get("error"), dict):
        raise SSEProtocolError("upstream error response")
    _inspect_usage(payload.get("usage"), usage)
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise SSEProtocolError("invalid choices")
    for choice in choices:
        if not isinstance(choice, dict):
            raise SSEProtocolError("invalid choice")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise SSEProtocolError("invalid message")
        content = message.get("content")
        if content is not None and not isinstance(content, str) and not isinstance(content, list):
            raise SSEProtocolError("invalid message content")
        tool_calls = message.get("tool_calls")
        if tool_calls is not None:
            if not isinstance(tool_calls, list):
                raise SSEProtocolError("invalid tool_calls")
            for position, call in enumerate(tool_calls):
                _inspect_tool_call(call, tool_state, False, default_index=position)
        finish_reason = choice.get("finish_reason")
        if finish_reason is not None and not isinstance(finish_reason, str):
            raise SSEProtocolError("invalid finish reason")
    return payload


def assemble_events(events):
    """Fold validated stream events into text, tool calls, usage and finish reason."""
    text = []
    tool_state = {}
    usage = {field: None for field in USAGE_FIELDS}
    finish_reason = None
    for event in events:
        if not isinstance(event, dict):
            raise SSEProtocolError("stream event must be an object")
        if isinstance(event.get("error"), dict):
            continue
        _inspect_stream_event(event, usage, tool_state)
        choices = event.get("choices")
        if not isinstance(choices, list):
            continue
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                text.append(delta["content"])
            reason = choice.get("finish_reason")
            if isinstance(reason, str):
                finish_reason = reason
    calls = [
        {
            "index": index,
            "id": tool_state[index].get("id"),
            "name": tool_state[index]["name"],
            "arguments": tool_state[index]["arguments"],
        }
        for index in sorted(tool_state)
    ]
    return {
        "text": "".join(text),
        "tool_calls": calls,
        "usage": usage,
        "finish_reason": finish_reason,
    }


def _validate_chat_request(body):
    allowed_fields = ALLOWED_CHAT_FIELDS | {"reasoning_effort"}
    if not isinstance(body, dict) or body.keys() - allowed_fields:
        raise ValueError("unsupported chat request")
    if "reasoning_effort" in body:
        effort = body["reasoning_effort"]
        if not isinstance(effort, str) or effort not in {
            "none", "minimal", "low", "medium", "high", "xhigh",
        }:
            raise ValueError("invalid reasoning_effort")
    model = body.get("model")
    if not isinstance(model, str) or not MODEL_ALIAS.fullmatch(model):
        raise ValueError("missing or invalid model")
    if type(body.get("stream", False)) is not bool:
        raise ValueError("invalid streaming selection")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("missing chat messages")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {
            "user", "assistant", "developer", "system", "tool",
        }:
            raise ValueError("unsupported message role")
        content = message.get("content")
        if isinstance(content, list):
            if any(
                not isinstance(part, dict)
                or part.get("type") != "text"
                or not isinstance(part.get("text"), str)
                for part in content
            ):
                raise ValueError("unsupported message content")
        elif content is not None and not isinstance(content, str):
            raise ValueError("unsupported message content")
    if "tools" in body and not isinstance(body["tools"], list):
        raise ValueError("invalid tools")
    return body


class _RequestStop:
    """Latch Stop and interrupt socket I/O without closing a reader's file object."""

    def __init__(self):
        self._lock = threading.Lock()
        self._socket = None
        self.stopped = threading.Event()

    def check(self):
        if self.stopped.is_set():
            raise ConnectionAbortedError("request stopped")

    def connect(self, connection):
        self.check()
        connection.connect()
        # Never let http.client reconnect during a cancelled send.
        connection.auto_open = False
        with self._lock:
            self.check()
            self._socket = connection.sock

    def cancel(self):
        with self._lock:
            self.stopped.set()
            if self._socket is not None:
                try:
                    self._socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


class UpstreamResponse:
    """Bounded upstream HTTP response with explicit cancellation by close."""

    def __init__(self, connection, response, *, sock=None):
        self.connection = connection
        self.response = response
        self.status = response.status
        self.headers = response.headers
        self.closed = False
        self.cancelled = False
        self._sock = sock
        self._lock = threading.Lock()

    def read_all(self, limit=MAX_RESPONSE):
        raw = self.response.read(limit + 1)
        if len(raw) > limit:
            raise SSEProtocolError("upstream response too large")
        return raw

    def _shutdown_socket(self):
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def cancel(self):
        """Unblock an in-flight read without racing close on the response object."""
        with self._lock:
            if self.cancelled or self.closed:
                self.cancelled = True
                return
            self.cancelled = True
        self._shutdown_socket()

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
        self._shutdown_socket()
        for closer in (self.response.close, self.connection.close):
            try:
                closer()
            except (OSError, ValueError, RuntimeError):
                pass


class HttpUpstream:
    """Minimal streaming HTTP(S) transport for one synthetic or configured upstream."""

    def __init__(self, endpoint, *, api_key=None, timeout=30.0, ssl_context=None):
        self.info = parse_endpoint(endpoint)
        self.endpoint = self.info["canonical"]
        if api_key is not None and (
            not isinstance(api_key, str) or not api_key or any(ch.isspace() for ch in api_key)
        ):
            raise ConfigError("upstream API key is malformed")
        self._api_key = api_key
        self.timeout = timeout
        self._ssl_context = (
            _client_ssl_context(ssl_context) if ssl_context is not None else None
        )

    def dispatch(self, body, *, stream=False, timeout=None, stop=None):
        target = self.info["path"] + "/chat/completions"
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            "Connection": "close",
        }
        if self._api_key is not None:
            headers["Authorization"] = "Bearer " + self._api_key
        effective_timeout = self.timeout if timeout is None else timeout
        if self.info["scheme"] == "https":
            context = self._ssl_context
            if context is None:
                context = ssl.create_default_context()
            connection = http.client.HTTPSConnection(
                self.info["host"], self.info["port"], timeout=effective_timeout, context=context
            )
        else:
            connection = http.client.HTTPConnection(
                self.info["host"], self.info["port"], timeout=effective_timeout
            )
        try:
            if stop is not None:
                stop.connect(connection)
            connection.request("POST", target, payload, headers)
            sock = connection.sock
            response = connection.getresponse()
            if stop is not None and stop.stopped.is_set():
                response.close()
                stop.check()
        except ssl.SSLCertVerificationError:
            connection.close()
            raise IdentityError(
                "Upstream TLS identity did not match", code="tls_identity_mismatch"
            ) from None
        except ssl.SSLError as error:
            connection.close()
            if getattr(error, "verify_code", None) is not None:
                raise IdentityError(
                    "Upstream TLS identity did not match", code="tls_identity_mismatch"
                ) from None
            raise
        except BaseException:
            connection.close()
            raise
        return UpstreamResponse(connection, response, sock=sock)


class _GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def __init__(self, address, adapter):
        self.adapter = adapter
        super().__init__(address, _GatewayHandler)


class _GatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @property
    def adapter(self):
        return self.server.adapter

    def _reply(self, status, payload, *, stop_retry=False):
        data = _encode_json(payload)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if stop_retry:
                self.send_header("x-should-retry", "false")
            self.send_header("Cache-Control", "no-store")
            self.send_header(IDENTITY_HEADER, self.adapter.identity)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _error(self, status, code, message, error_type="gateway_error"):
        self._reply(status, {"error": {"type": error_type, "code": code, "message": message}})

    def _auth_error(self, error):
        self._error(error.status or 401, error.code or "invalid_credentials", str(error),
                    "authentication_error")

    def do_GET(self):
        if self.path != "/v1/models":
            self._error(404, "unknown_endpoint", "Unknown endpoint", "not_found")
            return
        try:
            credential = self.adapter.store.authenticate(self.headers.get("Authorization"))
        except AuthError as error:
            self._auth_error(error)
            return
        data = [
            {"id": model, "object": "model", "created": 0, "owned_by": "gateway"}
            for model in self.adapter.store.models(credential.grant)
        ]
        self._reply(200, {"object": "list", "data": data})

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self._error(404, "unknown_endpoint", "Unknown endpoint", "not_found")
            return
        self.connection.settimeout(10)
        try:
            credential = self.adapter.store.authenticate(self.headers.get("Authorization"))
        except AuthError as error:
            self._auth_error(error)
            return
        try:
            if "Transfer-Encoding" in self.headers:
                raise ValueError("chunked request bodies are not supported")
            length_header = self.headers.get("Content-Length")
            if length_header is None:
                raise ValueError("missing content length")
            length = int(length_header)
            if not 0 < length <= MAX_BODY:
                raise ValueError("invalid content length")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("incomplete request body")
            body = _validate_chat_request(_decode_json_object(raw))
        except (ValueError, SSEProtocolError, OSError):
            self._error(400, "invalid_request", "Invalid or unsupported request", "invalid_request_error")
            return
        try:
            self.adapter.store.authorize_model(credential, body["model"])
        except AuthError as error:
            self._auth_error(error)
            return
        # Conservative compatibility guard for the known native auto-title template.
        # Caller-supplied text is a heuristic, not evidence of an authorization grant.
        title_prefix = "You name conversations so the user can find them later in a list of past sessions."
        if credential.grant == "worker" and not body.get("tools"):
            for message in body.get("messages", ()):
                if message.get("role") not in ("system", "developer"):
                    continue
                content = message.get("content")
                if isinstance(content, str):
                    texts = (content,)
                elif isinstance(content, list):
                    texts = tuple(
                        part.get("text", "")
                        for part in content
                        if isinstance(part, dict) and isinstance(part.get("text"), str)
                    )
                else:
                    continue
                if any(text.startswith(title_prefix) for text in texts):
                    self._error(
                        403,
                        "worker_title_not_granted",
                        "Worker credentials are not granted for automatic titles",
                        "permission_error",
                    )
                    return
        self._chat(credential, body)

    def do_PUT(self):
        self._error(404, "unknown_endpoint", "Unknown endpoint", "not_found")

    def do_DELETE(self):
        self._error(404, "unknown_endpoint", "Unknown endpoint", "not_found")

    def do_PATCH(self):
        self._error(404, "unknown_endpoint", "Unknown endpoint", "not_found")

    def do_OPTIONS(self):
        self._error(404, "unknown_endpoint", "Unknown endpoint", "not_found")

    def do_HEAD(self):
        self._error(404, "unknown_endpoint", "Unknown endpoint", "not_found")

    def _chat(self, credential, body):
        stream = bool(body.get("stream", False))
        dispatch = uuid.uuid4().hex
        attempt = hashlib.sha256((dispatch + ":1").encode("utf-8")).hexdigest()
        usage = {field: None for field in USAGE_FIELDS}
        tool_state = {}
        recorded = False

        def finish(status, *, error=None, upstream_cancelled=False):
            nonlocal recorded
            if recorded:
                return
            recorded = True
            row = {
                "schema_version": SCHEMA_VERSION,
                "dispatch": dispatch,
                "attempt_id": attempt,
                "at": _utc_now(),
                "grant": credential.grant,
                "client": credential.client,
                "model": body["model"],
                "stream": stream,
                "status": status,
                "terminal": True,
                "upstream_dispatched": True,
                "upstream_cancelled": bool(upstream_cancelled),
                "dispatch_attempts": 1,
                "tool_call_count": len(tool_state),
                "error": error,
                **{field: usage[field] for field in USAGE_FIELDS},
            }
            self.adapter.ledger.record(row)

        done_event = threading.Event()
        client_gone = threading.Event()
        stop = _RequestStop()
        upstream = None

        def watch_client():
            while not done_event.is_set():
                try:
                    readable, _, _ = select.select([self.connection], [], [], 0.05)
                except (OSError, ValueError):
                    return
                if done_event.is_set():
                    return
                if not readable:
                    continue
                try:
                    if isinstance(self.connection, ssl.SSLSocket):
                        peek = self.connection.recv(1)
                    else:
                        peek = self.connection.recv(1, socket.MSG_PEEK)
                except (BlockingIOError, TimeoutError, socket.timeout):
                    continue
                except (OSError, ValueError):
                    peek = b""
                if peek == b"":
                    client_gone.set()
                    stop.cancel()
                    if upstream is not None:
                        cancel = getattr(upstream, "cancel", upstream.close)
                        cancel()
                    return
                done_event.wait(0.05)

        watcher = None
        if stream:
            watcher = threading.Thread(target=watch_client, daemon=True)
            watcher.start()
        try:
            transport = self.adapter.upstream
            options = {"stream": stream, "timeout": self.adapter.upstream_timeout}
            if stream and isinstance(transport, HttpUpstream):
                options["stop"] = stop
            upstream = transport.dispatch(dict(body), **options)
        except (IdentityError, OSError, http.client.HTTPException, TimeoutError, socket.timeout):
            done_event.set()
            if client_gone.is_set():
                finish("cancelled", error="client_disconnected", upstream_cancelled=True)
            else:
                finish("ambiguous", error="upstream_unavailable")
                self._error(502, "upstream_unavailable", "Upstream response is unavailable")
            return
        except BaseException:
            done_event.set()
            raise

        if client_gone.is_set():
            done_event.set()
            upstream.close()
            finish("cancelled", error="client_disconnected", upstream_cancelled=True)
            return

        if upstream.status != 200:
            done_event.set()
            status_code = upstream.status
            upstream.close()
            if status_code in (401, 403):
                finish("upstream_denied", error="upstream_denied")
                self._error(status_code, "upstream_denied", "Upstream rejected request", "upstream_error")
            else:
                finish("upstream_error", error="upstream_error")
                relay = status_code if 400 <= status_code <= 599 else 502
                self._error(relay, "upstream_error", "Upstream request failed", "upstream_error")
            return

        if not stream:
            failure = None
            payload = None
            try:
                raw = upstream.read_all(MAX_RESPONSE)
            except SSEProtocolError:
                failure = ("malformed_response", "malformed_response", "Upstream response was malformed")
            except (OSError, http.client.HTTPException, TimeoutError, socket.timeout, ValueError):
                failure = (
                    "ambiguous", "upstream_response_interrupted",
                    "Upstream response was interrupted",
                )
            else:
                try:
                    payload = _decode_json_object(raw)
                    _inspect_nonstream_response(payload, usage, tool_state)
                except SSEProtocolError:
                    failure = ("malformed_response", "malformed_response",
                               "Upstream response was malformed")
            finally:
                upstream.close()
            if failure is not None:
                status, code, message = failure
                finish(status, error=code)
                self._error(502, code, message, "upstream_error")
                return
            finish("completed")
            self._reply(200, payload)
            return

        headers_sent = False

        def send_headers():
            nonlocal headers_sent
            if headers_sent:
                return False
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header(IDENTITY_HEADER, self.adapter.identity)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return None
            headers_sent = True
            return True

        # Desktop retries a protocol error delivered under a 200 response.
        # Validate its first event before committing the stream. Terminal
        # consumers use the early headers to cancel an idle upstream.
        if credential.client != "desktop":
            started = send_headers()
            if started is None:
                done_event.set()
                upstream.close()
                finish("cancelled", error="client_disconnected", upstream_cancelled=True)
                return
        status = None
        error_code = None
        cancelled = False

        def mark_cancelled():
            nonlocal status, error_code, cancelled
            status = "cancelled"
            error_code = "client_disconnected"
            cancelled = True

        def stream_error(code, message):
            if not headers_sent:
                self._reply(502, {"error": {
                    "type": "upstream_error", "code": code, "message": message,
                }}, stop_retry=True)
                return
            error_payload = {
                "error": {
                    "type": "gateway_error",
                    "code": code,
                    "message": message,
                }
            }
            try:
                self.wfile.write(b"data: " + _encode_json(error_payload) + b"\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        try:
            saw_done = False
            event_count = 0
            for block, _fields, data in iter_sse_blocks(upstream.response):
                if client_gone.is_set():
                    status = "cancelled"
                    error_code = "client_disconnected"
                    cancelled = True
                    break
                event_count += 1
                if event_count > MAX_EVENT_COUNT:
                    raise SSEProtocolError("too many events")
                done = False
                events = []
                if len(data) == 1 and data[0].strip() == b"[DONE]":
                    done = True
                else:
                    for item in data:
                        if item.strip() == b"[DONE]":
                            raise SSEProtocolError("mixed done marker")
                        events.append(_decode_json_object(item))
                for event in events:
                    _inspect_stream_event(event, usage, tool_state)
                if done:
                    saw_done = True
                    status = "completed"
                    finish("completed")
                if not headers_sent:
                    started = send_headers()
                    if started is None:
                        if status != "completed":
                            status = "cancelled"
                            error_code = "client_disconnected"
                            cancelled = True
                        break
                try:
                    self.wfile.write(block)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    if status != "completed":
                        status = "cancelled"
                        error_code = "client_disconnected"
                        cancelled = True
                    break
                if done:
                    break
            if status is None:
                if saw_done:
                    status = "completed"
                    finish("completed")
                elif client_gone.is_set():
                    status = "cancelled"
                    error_code = "client_disconnected"
                    cancelled = True
                else:
                    raise SSEProtocolError("missing done marker")
        except SSEProtocolError:
            if client_gone.is_set():
                mark_cancelled()
            else:
                status = "malformed_stream"
                error_code = "malformed_stream"
                finish("malformed_stream", error="malformed_stream")
                stream_error("malformed_stream", "Upstream stream malformed")
        except (OSError, http.client.HTTPException, TimeoutError, socket.timeout, ValueError):
            if client_gone.is_set():
                mark_cancelled()
            else:
                status = "ambiguous"
                error_code = "upstream_stream_interrupted"
                finish("ambiguous", error="upstream_stream_interrupted")
                stream_error("upstream_stream_interrupted", "Upstream stream was interrupted")
        except Exception:
            if client_gone.is_set():
                mark_cancelled()
            else:
                raise
        finally:
            done_event.set()
            if status is None and client_gone.is_set():
                mark_cancelled()
            observed_status = status or "ambiguous"
            try:
                finish(
                    observed_status,
                    error=error_code,
                    upstream_cancelled=(
                        cancelled
                        or (observed_status != "completed" and client_gone.is_set())
                    ),
                )
            finally:
                watcher.join(timeout=1)
                upstream.close()


class GatewayAdapter:
    """Loopback HTTP(S) server exposing only authenticated model and chat routes."""

    def __init__(
        self, upstream, *, identity, grants=None, ledger=None, host="127.0.0.1",
        port=0, upstream_timeout=30.0, ssl_context=None,
    ):
        if not is_loopback(host):
            raise ConfigError("the fixture adapter only binds a loopback address")
        self.upstream = upstream
        self.identity = validate_identity(identity)
        self.store = CredentialStore(grants)
        self.ledger = ledger if ledger is not None else AccountingLedger()
        self.upstream_timeout = upstream_timeout
        self._host = host
        self._port = port
        self._ssl_context = _server_ssl_context(ssl_context)
        self._server = None
        self._thread = None
        self.endpoint = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.stop()

    def start(self):
        if self._server is not None:
            return self
        server = _GatewayHTTPServer((self._host, self._port), self)
        if self._ssl_context is not None:
            try:
                server.socket = self._ssl_context.wrap_socket(
                    server.socket, server_side=True
                )
            except (ssl.SSLError, OSError, ValueError):
                server.server_close()
                raise ConfigError("could not start the TLS listener") from None
        self._server = server
        bind_host = self._host
        if bind_host == "localhost":
            bind_host = "127.0.0.1"
        formatted = "[" + bind_host + "]" if ":" in bind_host else bind_host
        scheme = "https" if self._ssl_context is not None else "http"
        self.endpoint = f"{scheme}://{formatted}:{server.server_address[1]}/v1"
        self._port = server.server_address[1]
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    @property
    def port(self):
        if self._server is None:
            raise ConfigError("gateway adapter is not started")
        return self._server.server_address[1]

    def issue(self, grant, client, **kwargs):
        return self.store.issue(grant, client, **kwargs)


class GatewayStream:
    """Incremental SSE stream returned by GatewayClient.stream_chat."""

    def __init__(self, connection, response, expected_identity, *, sock=None):
        self.connection = connection
        self.response = response
        self.expected_identity = expected_identity
        self.closed = False
        self.saw_done = False
        self.error_event = None
        self._sock = sock
        self._usage = {field: None for field in USAGE_FIELDS}
        self._tool_state = {}

    def __iter__(self):
        try:
            for _block, _fields, data in iter_sse_blocks(self.response):
                if len(data) == 1 and data[0].strip() == b"[DONE]":
                    self.saw_done = True
                    return
                done_here = False
                for item in data:
                    if item.strip() == b"[DONE]":
                        self.saw_done = True
                        done_here = True
                        break
                    try:
                        event = _decode_json_object(item)
                    except SSEProtocolError:
                        raise GatewayClientError(
                            "Stream response was malformed", status=200, code="malformed_stream"
                        ) from None
                    if isinstance(event.get("error"), dict):
                        self.error_event = event["error"]
                    else:
                        try:
                            _inspect_stream_event(event, self._usage, self._tool_state)
                        except SSEProtocolError:
                            raise GatewayClientError(
                                "Stream response was malformed",
                                status=200,
                                code="malformed_stream",
                            ) from None
                    yield event
                if done_here:
                    return
            if not self.saw_done and self.error_event is None:
                raise GatewayClientError(
                    "Stream ended before completion", status=200, code="incomplete_stream"
                )
        except SSEProtocolError:
            raise GatewayClientError(
                "Stream response was malformed", status=200, code="malformed_stream"
            ) from None
        except (OSError, http.client.HTTPException, socket.timeout, ValueError):
            if self.closed:
                return
            raise GatewayTransportError("Stream connection failed", code="stream_failed") from None
        finally:
            self.close()

    def collect(self):
        """Consume the stream and return folded text, tool calls, usage and error."""
        events = list(self)
        result = assemble_events(events)
        result["error"] = self.error_event
        return result

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def cancel(self):
        self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        sock = self._sock or getattr(self.connection, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for closer in (self.response.close, self.connection.close):
            try:
                closer()
            except (OSError, ValueError, RuntimeError):
                pass


class _RecoveryDispatch:
    """A single journal dispatch, with no path back into the journal."""

    def __init__(self, client):
        self.endpoint = client.endpoint
        self.expected_identity = client.expected_identity
        self.surface = client.surface
        self.models = client.models
        self._client = client
        self.payload = None
        self.error = None

    def chat(self, body):
        try:
            self.payload = self._client._chat(body)
            return self.payload
        except Exception as exc:
            self.error = exc
            raise

    def stream_chat(self, body):
        return _RecoveryStream(self, body)


class _RecoveryStream:
    """Forwards one journaled stream and exposes real cancellation."""

    def __init__(self, dispatch, body):
        self._dispatch = dispatch
        self._body = body
        self._stop = _RequestStop()
        self._start_lock = threading.Lock()
        self._started = False
        self.error_event = None

    def __iter__(self):
        with self._start_lock:
            if self._started or self._stop.stopped.is_set():
                return
            self._started = True
        stream = None
        try:
            stream = self._dispatch._client._stream_chat(self._body, stop=self._stop)
            if self._stop.stopped.is_set():
                return
            with stream:
                for event in stream:
                    if self._stop.stopped.is_set():
                        return
                    self.error_event = stream.error_event
                    yield event
        except Exception as exc:
            if not self._stop.stopped.is_set():
                self._dispatch.error = exc
                raise
        finally:
            if stream is not None:
                self.error_event = stream.error_event
                stream.close()

    def cancel(self):
        self._stop.cancel()

    close = cancel


class _JournaledStream:
    """Completed journaled events; use on_event for live delivery."""

    def __init__(self, request_id, events):
        self.request_id = request_id
        self._events = iter(events)
        self.closed = False
        self.saw_done = True
        self.error_event = None

    def __iter__(self):
        try:
            yield from self._events
        finally:
            self.close()

    def collect(self):
        result = assemble_events(list(self))
        result["error"] = self.error_event
        return result

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def close(self):
        self.closed = True
        self._events = iter(())

    cancel = close


class GatewayClient:
    """OpenAI-compatible client adapter with identity and streaming checks."""

    def __init__(
        self, endpoint, token, *, expected_identity, timeout=10.0, ssl_context=None,
        surface=None, recovery=None,
    ):
        self.info = parse_endpoint(endpoint)
        self.endpoint = self.info["canonical"]
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise ConfigError("client credential token is missing or malformed")
        self._token = token
        self.expected_identity = validate_identity(expected_identity)
        self.timeout = timeout
        if surface is not None and surface not in CLIENT_SURFACES:
            raise ConfigError("client surface must be terminal or desktop")
        self.surface = surface
        self._recovery = None if recovery is False else recovery
        if self._recovery is not None:
            self._check_recovery(self._recovery)
        self._ssl_context = (
            _client_ssl_context(ssl_context) if ssl_context is not None else None
        )

    def _open(self, method, suffix, body=None, *, stream=False, stop=None):
        headers = {
            "Authorization": "Bearer " + self._token,
            "Accept": "text/event-stream" if stream else "application/json",
            "Connection": "close",
        }
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            try:
                payload = json.dumps(
                    body, separators=(",", ":"), ensure_ascii=False, allow_nan=False
                ).encode("utf-8")
            except (TypeError, ValueError):
                raise ConfigError("request must be finite JSON") from None
        if self.info["scheme"] == "https":
            context = self._ssl_context
            if context is None:
                context = ssl.create_default_context()
            connection = http.client.HTTPSConnection(
                self.info["host"], self.info["port"], timeout=self.timeout, context=context
            )
        else:
            connection = http.client.HTTPConnection(
                self.info["host"], self.info["port"], timeout=self.timeout
            )
        try:
            if stop is not None:
                stop.connect(connection)
            connection.request(method, self.info["path"] + suffix, payload, headers)
            sock = connection.sock
            response = connection.getresponse()
            if stop is not None and stop.stopped.is_set():
                response.close()
                stop.check()
        except ssl.SSLCertVerificationError:
            connection.close()
            raise IdentityError(
                "Gateway TLS identity did not match", code="tls_identity_mismatch"
            ) from None
        except ssl.SSLError as error:
            connection.close()
            if getattr(error, "verify_code", None) is not None:
                raise IdentityError(
                    "Gateway TLS identity did not match", code="tls_identity_mismatch"
                ) from None
            raise GatewayTransportError(
                "Could not reach the gateway endpoint", code="unreachable"
            ) from None
        except (OSError, http.client.HTTPException, socket.timeout):
            connection.close()
            raise GatewayTransportError("Could not reach the gateway endpoint", code="unreachable") from None
        identity = response.getheader(IDENTITY_HEADER)
        if (
            not isinstance(identity, str)
            or not hmac.compare_digest(
                identity.encode("utf-8"), self.expected_identity.encode("ascii")
            )
        ):
            status = response.status
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            try:
                response.close()
            except (OSError, ValueError, RuntimeError):
                pass
            finally:
                connection.close()
            raise IdentityError(
                "Gateway server identity did not match", status=status, code="identity_mismatch"
            )
        return connection, response, sock

    def _error_from_response(self, response, raw):
        code = "http_error"
        message = "Gateway request failed"
        try:
            payload = _decode_json_object(raw)
            error = payload.get("error")
            if isinstance(error, dict):
                if isinstance(error.get("code"), str):
                    code = error["code"]
                if isinstance(error.get("message"), str):
                    message = error["message"]
        except SSEProtocolError:
            pass
        return GatewayClientError(message, status=response.status, code=code)

    def models(self):
        connection, response, _sock = self._open("GET", "/models")
        try:
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise GatewayClientError("Model list response too large", status=response.status,
                                         code="response_too_large")
            if response.status != 200:
                raise self._error_from_response(response, raw)
            try:
                payload = _decode_json_object(raw)
            except SSEProtocolError:
                raise GatewayClientError("Model list was malformed", status=response.status,
                                         code="malformed_response") from None
            if payload.get("object") != "list" or not isinstance(payload.get("data"), list):
                raise GatewayClientError("Model list was malformed", status=response.status,
                                         code="malformed_response")
            for item in payload["data"]:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                    raise GatewayClientError("Model list was malformed", status=response.status,
                                             code="malformed_response")
            return payload
        finally:
            response.close()
            connection.close()

    def chat(self, body, *, request_id=None):
        """Send chat; reuse a stable request ID to reconcile journaled work."""
        if not isinstance(body, dict) or body.get("stream") is True:
            raise ConfigError("chat expects a non-streaming request object")
        if self._recovery is None:
            return self._chat(body)
        dispatch, _report = self._run_journaled(
            uuid.uuid4().hex if request_id is None else request_id, body,
            self._recovery, require_completed=True,
        )
        return dispatch.payload

    def _chat(self, body):
        connection, response, _sock = self._open("POST", "/chat/completions", body)
        try:
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise GatewayClientError("Chat response too large", status=response.status,
                                         code="response_too_large")
            if response.status != 200:
                raise self._error_from_response(response, raw)
            try:
                payload = _decode_json_object(raw)
                _inspect_nonstream_response(
                    payload, {field: None for field in USAGE_FIELDS}, {}
                )
            except SSEProtocolError:
                raise GatewayClientError("Chat response was malformed", status=response.status,
                                         code="malformed_response") from None
            return payload
        finally:
            response.close()
            connection.close()

    def _check_recovery(self, recovery):
        if self.surface not in CLIENT_SURFACES:
            raise ConfigError(
                "journaled requests require a terminal or desktop client"
            )
        if not all(callable(getattr(recovery, name, None)) for name in ("prepare", "resume")):
            raise ConfigError(
                "journaled requests require an injected OutageRecovery"
            )

    def _run_journaled(self, request_id, body, recovery, *, on_event=None,
                       require_completed=False):
        self._check_recovery(recovery)
        recovery.prepare(request_id, client=self, body=body)
        dispatch = _RecoveryDispatch(self)
        report = recovery.resume(request_id, dispatch, on_event=on_event)
        if require_completed and report.state != "completed":
            if report.state == "cancelled":
                raise GatewayClientError(
                    "Journaled request was cancelled", code="request_cancelled"
                )
            if dispatch.error is not None:
                raise dispatch.error
            raise GatewayClientError(
                "Journaled request did not complete; reconcile before retrying",
                code="journaled_request_incomplete",
            )
        return dispatch, report

    def reconcile(self, request_id, *, account=None, provider=None):
        """Reopen the private journal and report the safe action without sending chat."""
        from outage_recovery import reconcile_existing

        self._check_recovery(self._recovery)
        return reconcile_existing(self._recovery.path, request_id, self, account=account,
                                  provider=provider, enabled=True)

    def resume(self, request_id, *, account=None, provider=None, on_event=None):
        """Explicitly dispatch existing unsent work after authenticated reconciliation."""
        from outage_recovery import OutageConflict

        report = self.reconcile(request_id, account=account, provider=provider)
        if report.next_action != "resume" or report.tool_actions:
            raise OutageConflict("only unsent work without unresolved actions can resume")
        dispatch = _RecoveryDispatch(self)
        report = self._recovery.resume(request_id, dispatch, account=account,
                                       provider=provider, on_event=on_event, acknowledge=False)
        return report, dispatch.payload

    def acknowledge(self, request_id):
        self._check_recovery(self._recovery)
        return self._recovery.acknowledge(request_id)

    def begin_tool_action(self, request_id, action_id, *, digest, kind="write"):
        self._check_recovery(self._recovery)
        return self._recovery.begin_tool_action(action_id, request_id, digest=digest, kind=kind)

    def complete_tool_action(self, action_id, *, applied, digest):
        self._check_recovery(self._recovery)
        return self._recovery.complete_tool_action(action_id, applied=applied, digest=digest)

    def cancel(self, request_id, *, stream=None):
        """Cancel one journaled request and its active stream, without replaying it."""
        if self._recovery is None or not callable(
            getattr(self._recovery, "cancel", None)
        ):
            raise ConfigError("request cancellation requires configured recovery")
        return self._recovery.cancel(request_id, stream=stream)

    def journaled_chat(self, request_id, body, recovery=None, *, on_event=None):
        """Return the reconciliation report instead of the chat response."""
        _dispatch, report = self._run_journaled(
            request_id, body, recovery, on_event=on_event,
        )
        return report

    def stream_chat(self, body, *, request_id=None, on_event=None):
        """With recovery configured, deliver live events via on_event and return a buffer."""
        if not isinstance(body, dict) or body.get("stream") is not True:
            raise ConfigError("stream_chat expects a streaming request object")
        if self._recovery is None:
            if on_event is not None:
                raise ConfigError("on_event requires configured recovery; iterate the stream instead")
            return self._stream_chat(body)
        if on_event is not None and not callable(on_event):
            raise ConfigError("on_event must be callable")
        if request_id is None:
            request_id = uuid.uuid4().hex
        events = []

        def receive(event):
            events.append(event)
            if on_event is not None:
                on_event(copy.deepcopy(event))

        self._run_journaled(
            request_id, body, self._recovery, on_event=receive, require_completed=True,
        )
        return _JournaledStream(request_id, events)

    def _stream_chat(self, body, *, stop=None):
        options = {} if stop is None else {"stop": stop}
        connection, response, sock = self._open(
            "POST", "/chat/completions", body, stream=True, **options
        )
        if response.status != 200:
            try:
                raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise GatewayClientError("Error response too large", status=response.status,
                                             code="response_too_large")
                raise self._error_from_response(response, raw)
            finally:
                response.close()
                connection.close()
        return GatewayStream(
            connection, response, self.expected_identity, sock=sock
        )


def client_from_config(
    config, surface, credential, *, timeout=10.0, ssl_context=None, recovery=None,
):
    if not isinstance(config, dict) or config.get("mode") != "client-config":
        raise ConfigError("expected a prepared client configuration")
    if surface not in CLIENT_SURFACES:
        raise ConfigError("client surface must be terminal or desktop")
    if not isinstance(credential, IssuedCredential):
        raise ConfigError("expected an issued credential")
    if credential.client != surface:
        raise ConfigError("credential belongs to a different client surface")
    settings = config.get(surface)
    if not isinstance(settings, dict):
        raise ConfigError("prepared configuration is missing the client surface")
    endpoint = config.get("endpoint")
    identity = config.get("server_identity")
    try:
        configured = parse_endpoint(endpoint)["canonical"]
        surface_endpoint = parse_endpoint(settings.get("endpoint"))["canonical"]
    except ConfigError:
        raise ConfigError("client surface configuration is inconsistent") from None
    if surface_endpoint != configured or settings.get("server_identity") != identity:
        raise ConfigError("client surface configuration is inconsistent")
    return GatewayClient(
        endpoint, credential.token, expected_identity=identity, timeout=timeout,
        ssl_context=ssl_context, surface=surface, recovery=recovery,
    )


def resolve_desktop_client(value, *, cli_binary=None):
    """Resolve an explicitly configured real Desktop client executable.

    There is no PATH lookup and no fallback to the OpenCode CLI. An unset value
    fails closed with ``desktop_client_absent``; a path that resolves to the CLI
    binary is rejected as a surrogate.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        raise DesktopClientError(
            "Real Desktop client path is not configured",
            code="desktop_client_absent",
        )
    if isinstance(value, Path):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        raise DesktopClientError(
            "Desktop client path is invalid", code="desktop_client_invalid"
        )
    if "\x00" in text or any(ord(ch) < 32 for ch in text):
        raise DesktopClientError(
            "Desktop client path is invalid", code="desktop_client_invalid"
        )
    try:
        candidate = Path(text).expanduser()
    except (OSError, RuntimeError, ValueError):
        raise DesktopClientError(
            "Desktop client path is invalid", code="desktop_client_invalid"
        ) from None
    if not candidate.is_absolute():
        raise DesktopClientError(
            "Desktop client path must be absolute", code="desktop_client_invalid"
        )
    try:
        if not candidate.exists():
            raise DesktopClientError(
                "Real Desktop client was not found", code="desktop_client_missing"
            )
        if not candidate.is_file():
            raise DesktopClientError(
                "Desktop client must be an executable file",
                code="desktop_client_invalid",
            )
        if not os.access(candidate, os.X_OK):
            raise DesktopClientError(
                "Desktop client is not executable",
                code="desktop_client_not_executable",
            )
        resolved = candidate.resolve(strict=True)
    except DesktopClientError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise DesktopClientError(
            "Desktop client path is invalid", code="desktop_client_invalid"
        ) from None
    if cli_binary is not None:
        try:
            cli_path = Path(cli_binary).expanduser()
            if cli_path.exists():
                cli_resolved = cli_path.resolve(strict=True)
                same = resolved == cli_resolved
                if not same:
                    try:
                        same = os.path.samefile(resolved, cli_resolved)
                    except OSError:
                        same = False
                if same:
                    raise DesktopClientError(
                        "Desktop verification must not use the OpenCode CLI binary",
                        code="cli_surrogate_rejected",
                    )
        except DesktopClientError:
            raise
        except (OSError, RuntimeError, ValueError):
            pass
    return str(resolved)


def validate_desktop_verification(
    evidence, *, expected_identity, allowed_model, denied_model, final_text,
    tool_name,
):
    """Fail closed unless real Desktop client verification evidence is complete."""

    def fail(message):
        raise DesktopClientError(message, code="desktop_verification_failed")

    if not isinstance(evidence, dict):
        fail("desktop verification evidence must be a JSON object")
    if evidence.get("schema_version") != DESKTOP_EVIDENCE_SCHEMA:
        fail("desktop verification evidence schema version is invalid")
    if evidence.get("surface") != "desktop":
        fail("desktop verification evidence must identify the desktop surface")
    client = evidence.get("client")
    if not isinstance(client, dict) or client.get("kind") != "desktop":
        fail("desktop verification evidence must come from the Desktop client")
    for field_name in ("name", "version"):
        value = client.get(field_name)
        if not isinstance(value, str) or not value.strip():
            fail(f"desktop verification evidence is missing client {field_name}")
    identity = evidence.get("identity")
    if (
        not isinstance(identity, dict)
        or identity.get("expected") != expected_identity
        or identity.get("verified") is not True
    ):
        fail("desktop verification did not verify the gateway identity")
    streaming = evidence.get("streaming")
    if (
        not isinstance(streaming, dict)
        or streaming.get("model") != allowed_model
        or streaming.get("incremental") is not True
        or streaming.get("final_text") != final_text
        or not isinstance(streaming.get("tool_calls"), list)
        or tool_name not in streaming["tool_calls"]
    ):
        fail("desktop verification did not verify streaming and tools")
    usage = streaming.get("usage")
    if not isinstance(usage, dict):
        fail("desktop verification is missing usage")
    for field_name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(field_name)
        if not valid_token_count(value) or value <= 0:
            fail("desktop verification has invalid usage")
    denied = evidence.get("denied")
    if (
        not isinstance(denied, dict)
        or denied.get("model") != denied_model
        or denied.get("rejected") is not True
        or not isinstance(denied.get("reason"), str)
        or not denied["reason"].strip()
    ):
        fail("desktop verification did not verify the model denial")
    cancellation = evidence.get("cancellation")
    if (
        not isinstance(cancellation, dict)
        or cancellation.get("in_flight") is not True
        or cancellation.get("cancelled") is not True
        or cancellation.get("terminal") is not True
    ):
        fail("desktop verification did not verify cancellation")
    malformed = evidence.get("malformed_stream")
    if (
        not isinstance(malformed, dict)
        or malformed.get("model") != allowed_model
        or malformed.get("terminal") is not True
        or malformed.get("error_code") != "malformed_stream"
    ):
        fail("desktop verification did not verify a terminal malformed stream")
    boundaries = evidence.get("boundaries")
    if (
        not isinstance(boundaries, dict)
        or boundaries.get("unreachable") is not True
        or not isinstance(boundaries.get("statuses"), dict)
    ):
        fail("desktop verification did not verify admin and data boundaries")
    statuses = boundaries["statuses"]
    for route in DESKTOP_DENIED_ROUTES:
        if statuses.get(route) != 404:
            fail(f"desktop verification did not verify 404 for {route}")
    return evidence


def prepare_adapter(
    report, upstream, *, server_identity, ledger=None, ssl_context=None,
    server_ssl_context=None, host="127.0.0.1", port=0, upstream_timeout=30.0,
):
    """Build a fixture adapter using grants from an install-plan preview.

    ``ssl_context`` configures client trust for an https upstream URL;
    ``server_ssl_context`` opts the loopback listener into TLS.
    """
    config = prepare_clients(report, server_identity=server_identity)
    if isinstance(upstream, str):
        upstream = HttpUpstream(upstream, ssl_context=ssl_context)
    elif not callable(getattr(upstream, "dispatch", None)):
        raise ConfigError("upstream must be an endpoint URL or dispatch transport")
    return GatewayAdapter(
        upstream,
        identity=server_identity,
        grants=config["grants"],
        ledger=ledger,
        host=host,
        port=port,
        upstream_timeout=upstream_timeout,
        ssl_context=server_ssl_context,
    )


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan", "--input", dest="plan", required=True,
        help="Placement plan JSON path, or - for stdin",
    )
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument(
        "--identity", required=True,
        help="Expected public gateway identity header value",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        plan = install_plan.load_plan(args.plan)
    except (install_plan.PlanError, OSError, ValueError):
        parser.error("--plan must be a safe readable JSON plan object")
    try:
        report = install_plan.preview(plan, args.home)
    except install_plan.PlanError:
        parser.error("--plan must be a safe readable JSON plan object")
    except (OSError, ValueError):
        parser.error("--home must be an absolute, accessible directory without symlink traversal")
    if report.get("blocked"):
        blocked = {
            "schema_version": SCHEMA_VERSION,
            "mode": "client-config",
            "status": "blocked",
            "blocked": True,
            "conflict_codes": report.get("conflict_codes", []),
        }
        print(json.dumps(blocked, indent=2, sort_keys=True, ensure_ascii=True))
        return 1
    try:
        config = prepare_clients(report, server_identity=args.identity)
    except ConfigError as error:
        parser.error(str(error))
    print(json.dumps(config, indent=2, sort_keys=True, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
