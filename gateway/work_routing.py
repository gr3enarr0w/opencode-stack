"""Policy for the local LiteLLM work alias and its private task metering."""
import asyncio
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
import stat
from time import monotonic
from typing import NamedTuple
from urllib.parse import urlsplit
from uuid import uuid4

from litellm import APIConnectionError, ServiceUnavailableError, Timeout
from litellm.constants import INTERNAL_CALL_ORIGIN_METADATA_KEY
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.core_helpers import get_metadata_variable_name_from_kwargs
from litellm.types.utils import AUTOROUTER_CLASSIFIER_CALL_ORIGIN

MUSE = "enmaas-muse-spark-open-xhigh"
SIMPLE_MUSE = "work-simple-muse"
INKLING = "rits/thinkingmachines/Inkling-2-Small"
GLM_HIGH = "enmaas-glm-5-3-high"
COMPLEX_GLM = "work-complex-glm-max"
GLM_MAX = "enmaas-glm-5-3-max"
HAIKU = "claude-haiku-5-5"
SOL = "gpt-6.2-sol"
NEON = "gemini-4-neon"
OPUS = "claude-opus-5-5"
RUNTIME = Path(__file__).resolve().parent / "runtime"
TASK_ID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})")
OUTCOME_ID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")
SESSION_ID = re.compile(r"ses_[A-Za-z0-9]{1,128}")
SAFE_MODEL = re.compile(r"[A-Za-z0-9_.:/-]{1,160}")
INFERENCE_PATHS = {
    "/chat/completions", "/responses", "/messages",
    "/v1/chat/completions", "/v1/responses", "/v1/messages",
}
ESCALATION_OUTCOMES = {"repeated_tool_failure", "check_failed_after_repair"}
OUTCOMES = ESCALATION_OUTCOMES | {"verified_success"}
KINDS = {"primary", "compaction", "title", "generate", "helper"}


class Tier(NamedTuple):
    free: str
    upgraded: str | None = None
    paid_first: str | None = None

    @property
    def models(self):
        return {model for model in self if model}


# Disjoint pools let the supported LiteLLM plugin identify the classified tier
# even when LiteLLM passes only the healthy or context-eligible subset.
TIERS = (Tier(MUSE), Tier(SIMPLE_MUSE), Tier(INKLING, HAIKU),
         Tier(COMPLEX_GLM, SOL), Tier(GLM_MAX, OPUS, NEON))


class Task(NamedTuple):
    id: str
    uuid: str
    key_alias: str
    kind: str
    outcome: str | None
    endpoint: str


def request_task(metadata):
    if not isinstance(metadata, Mapping):
        return None
    owner = metadata.get("user_api_key_hash")
    alias = metadata.get("user_api_key_alias")
    endpoint = metadata.get("endpoint")
    headers = metadata.get("headers")
    if not (isinstance(owner, str) and 0 < len(owner) <= 128 and isinstance(alias, str)
            and isinstance(endpoint, str) and isinstance(headers, Mapping)):
        return None
    try:
        path = urlsplit(endpoint).path
        if path not in INFERENCE_PATHS:
            return None
    except ValueError:
        return None
    session = headers.get("x-local-session")
    task = headers.get("x-local-task")
    kind = headers.get("x-local-kind")
    outcome = headers.get("x-local-outcome")
    if not (isinstance(session, str) and SESSION_ID.fullmatch(session)
            and isinstance(task, str) and TASK_ID.fullmatch(task)
            and isinstance(kind, str) and kind in KINDS):
        return None
    # Child sessions carry the parent's durable task UUID. Keep their token
    # usage joinable while scoping the key by authenticated owner.
    identity = sha256(json.dumps((owner, task.replace("-", ""))).encode()).hexdigest()
    return Task(identity, task, alias, kind,
                outcome if isinstance(outcome, str) and outcome in OUTCOMES else None, path)


_outcome_acks = OrderedDict()


def outcome_ack_key(headers, task):
    outcome_id = headers.get("x-local-outcome-id") if isinstance(headers, Mapping) else None
    if (task.kind != "primary" or task.outcome not in ESCALATION_OUTCOMES
            or not isinstance(outcome_id, str) or not OUTCOME_ID.fullmatch(outcome_id)):
        return None
    return (task.id, task.outcome, outcome_id)


def remember_outcome_ack(metadata, task):
    key = outcome_ack_key(metadata.get("headers"), task)
    if key is None:
        return
    now = monotonic()
    while _outcome_acks:
        oldest, expires = next(iter(_outcome_acks.items()))
        if expires > now and len(_outcome_acks) < 1024:
            break
        del _outcome_acks[oldest]
    _outcome_acks[key] = now + 900
    _outcome_acks.move_to_end(key)


def paid_enabled(model, key_alias):
    try:
        from paid_admission import admission
        return admission.route_enabled(model, key_alias)
    except (ImportError, OSError, sqlite3.Error, ValueError):
        return False


class UpgradeLedger:
    """One durable quality selection per authorized key and task."""
    def __init__(self, path):
        self.path = Path(path)

    def get(self, task_id):
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            return self._selected(db, task_id)

    def claim(self, task_id, model):
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS upgrades (task TEXT PRIMARY KEY, model TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO upgrades VALUES (?, ?)", (task_id, model))
            return self._selected(db, task_id)

    @staticmethod
    def _selected(db, task_id):
        row = db.execute("SELECT model FROM upgrades WHERE task = ?", (task_id,)).fetchone()
        return row[0] if row else None


class WorkRouting:
    def __init__(self, ledger, admit=paid_enabled, simple_guard=None):
        self.ledger = ledger
        self.admit = admit
        self.simple_guard = simple_guard

    async def run(self, context):
        candidates = set(context.candidate_models)
        tier = next((tier for tier in TIERS if candidates and candidates <= tier.models), None)
        if tier is None:
            context.candidate_models = []
            return context
        if tier.free == SIMPLE_MUSE and self.simple_guard is not None:
            self.simple_guard.confirm_classification(context.metadata)
        task = request_task(context.metadata)
        if tier.upgraded is None or task is None or task.kind != "primary":
            if task is not None and task.kind == "primary" and task.outcome is not None:
                remember_outcome_ack(context.metadata, task)
            context.candidate_models = [tier.free] if tier.free in candidates else []
            return context

        def admitted(model):
            return model in candidates and self.admit(model, task.key_alias)

        try:
            if task.outcome in ESCALATION_OUTCOMES and admitted(tier.upgraded):
                upgraded = await asyncio.to_thread(self.ledger.claim, task.id, tier.upgraded)
            else:
                upgraded = await asyncio.to_thread(self.ledger.get, task.id)
        except (OSError, sqlite3.Error):
            context.candidate_models = [tier.free] if tier.free in candidates else []
            return context

        if task.outcome is not None:
            remember_outcome_ack(context.metadata, task)
        if upgraded == tier.upgraded and admitted(tier.upgraded):
            context.candidate_models = [upgraded]
        elif tier.paid_first is not None and admitted(tier.paid_first):
            context.candidate_models = [tier.paid_first]
        else:
            context.candidate_models = [tier.free] if tier.free in candidates else []
        return context


def mapping(value):
    if isinstance(value, Mapping):
        return value
    to_dict = getattr(value, "model_dump", None)
    return to_dict() if callable(to_dict) else {}


def count(value):
    return value if type(value) is int and value >= 0 else None


def number(value):
    return value if type(value) in (float, int) and isfinite(value) and value >= 0 else None


def metadata_from(kwargs):
    params = mapping(kwargs.get("litellm_params"))
    for container in (kwargs, params):
        for field in ("metadata", "litellm_metadata"):
            metadata = mapping(container.get(field))
            if request_task(metadata) is not None:
                return metadata
    return {}


def safe_model(value):
    return value if isinstance(value, str) and SAFE_MODEL.fullmatch(value) else None


def live_deployment(deployment_id):
    from litellm.proxy.proxy_server import llm_router

    return llm_router.registry().deployment_dict(deployment_id) if llm_router is not None else None


def live_effort_selection(kwargs):
    try:
        from .effort_decision import selector
    except ImportError:
        from effort_decision import selector
    return selector.selection(kwargs)


def effort_selection(lookup, kwargs, row, response):
    """Project a selector decision without prompt contents or client-forged metadata."""
    if lookup is None:
        return None
    try:
        decision = lookup(kwargs)
        if decision is None:
            return None
        try:
            from .effort_decision import record
        except ImportError:
            from effort_decision import record
        usage = {field: row[field] for field in (
            "prompt_tokens", "output_tokens", "cache_read_input_tokens",
            "cache_write_input_tokens", "reasoning_tokens",
        ) if row.get(field) is not None}
        observed = mapping(response).get("reasoning_effort")
        try:
            return record(decision, usage=usage, observed_effort=observed)
        except ValueError:
            return record(decision, usage=usage)
    except Exception:
        return None


def metering_fields(kwargs, response):
    usage = mapping(mapping(response).get("usage"))
    standard = mapping(kwargs.get("standard_logging_object"))
    prompting = mapping(usage.get("prompt_tokens_details"))
    completion = mapping(usage.get("completion_tokens_details"))
    opencode = mapping(usage.get("opencode"))
    tokens = mapping(opencode.get("tokens"))
    # Only identified provider billing sources are trusted. Estimated values
    # and unrecognized sources stay unknown rather than becoming debits.
    confirmed_source = opencode.get("billing_source") in ("go", "go-plus", "balance", "free")
    known_source = confirmed_source and not opencode.get("estimated")

    def first(*values):
        return next((v for v in values if count(v) is not None), None)

    def total(*values):
        return sum(values) if all(count(v) is not None for v in values) else None

    writes = total(tokens.get("cache_write_5m"), tokens.get("cache_write_1h"))
    hit = usage.get("prompt_cache_hit_tokens")
    read = usage.get("cache_read_input_tokens")
    created = usage.get("cache_creation_input_tokens")
    raw = usage.get("input_tokens")
    # Anthropic excludes cached reads and writes from input_tokens. Responses
    # and normalized prompt totals already include them, and a generic cache
    # miss can include cache writes, so neither proves fresh input. An
    # incomplete write bucket still leaves the total unknown, not the fresh
    # count that the provider reported explicitly.
    anthropic = any(count(usage.get(key)) is not None
                    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"))
    fresh = first(tokens.get("input"), raw if anthropic else None)
    if anthropic:
        raw = total(raw, read, created)
    native = total(tokens.get("input"), tokens.get("cache_read"), writes)
    return {
        "prompt_tokens": first(native, usage.get("prompt_tokens"), raw,
                               total(hit, usage.get("prompt_cache_miss_tokens")), standard.get("prompt_tokens")),
        "cache_read_input_tokens": first(tokens.get("cache_read"), prompting.get("cached_tokens"),
                                         mapping(usage.get("input_tokens_details")).get("cached_tokens"),
                                         read, hit),
        "cache_write_input_tokens": first(writes, prompting.get("cache_creation_tokens"), created),
        "fresh_input_tokens": fresh,
        "output_tokens": first(usage.get("completion_tokens"), usage.get("output_tokens"),
                               tokens.get("output"), standard.get("completion_tokens")),
        "reasoning_tokens": first(completion.get("reasoning_tokens"),
                                  mapping(usage.get("output_tokens_details")).get("reasoning_tokens"),
                                  tokens.get("reasoning")),
        "recorded_cost_usd": number(standard.get("response_cost", kwargs.get("response_cost"))),
        "response_time_seconds": number(standard.get("response_time")),
        "allowance_usd": (number(opencode.get("allowance"))
                          if known_source and opencode.get("billing_source") in ("go", "go-plus") else None),
        "billed_usd": number(usage.get("cost")) if known_source else None,
        "list_cost_usd": number(opencode.get("list_cost")) if known_source else None,
    }


SIMPLE_FREE = (SIMPLE_MUSE, "work-simple-inkling", "work-simple-glm-max")
SIMPLE_LUNA = "work-simple-luna"
_WORK_NONCE = "rex_simple_request_nonce"
_OUTAGE_STATUSES = {408, 429, 500, 502, 503, 504}


def simple_cooldown_request(kwargs):
    """Use cached health only for the shared, bounded text-chat capability."""
    messages = kwargs.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    for message in messages:
        if not isinstance(message, Mapping) or message.get("role") not in {"system", "user", "assistant", "tool"}:
            return False
        content = message.get("content")
        if isinstance(content, str):
            continue
        if isinstance(content, list) and content and all(
            isinstance(part, Mapping) and part.get("type") == "text" and isinstance(part.get("text"), str)
            for part in content
        ):
            continue
        if message.get("role") != "assistant" or content is not None or not message.get("tool_calls"):
            return False
    if kwargs.get("response_format") not in (None, {"type": "text"}):
        return False
    for field in ("max_tokens", "max_completion_tokens"):
        value = kwargs.get(field)
        if value is not None and (type(value) is not int or not 0 < value <= 8192):
            return False
    try:
        return len(json.dumps([messages, kwargs.get("tools")], ensure_ascii=False).encode("utf-8")) <= 48_000
    except (TypeError, ValueError):
        return False


async def simple_provider_cooldowns(router, aliases, kwargs, call_type):
    if router is None or getattr(call_type, "value", None) != "acompletion" or not simple_cooldown_request(kwargs):
        return set()
    registry = router.registry()
    groups = {}
    for alias in aliases:
        entries = registry.deployments(alias, source="routable", request=kwargs, call_type="acompletion")
        ids = {mapping(entry.get("model_info")).get("id") for entry in entries if entry.get("model_name") == alias}
        if ids and all(isinstance(deployment_id, str) for deployment_id in ids):
            groups[alias] = ids
    if not groups:
        return set()
    active = await router.health().cooldowns.async_get_active_cooldowns(
        model_ids=list(set().union(*groups.values())), parent_otel_span=None
    )
    outage_statuses = {str(status) for status in _OUTAGE_STATUSES}
    unavailable = {deployment_id for deployment_id, entry in active if entry["status_code"] in outage_statuses}
    return {alias for alias, ids in groups.items() if ids <= unavailable}


async def live_simple_cooldowns(aliases, kwargs, call_type):
    from litellm.proxy.proxy_server import llm_router

    return await simple_provider_cooldowns(llm_router, aliases, kwargs, call_type)


class SimpleRequest(NamedTuple):
    expires: float
    classified: bool
    outcomes: dict[str, bool]


class SimpleLunaGuard(CustomLogger):
    """Admit scoped Luna only after every Simple free route is unavailable."""
    def __init__(self, deployment_lookup=live_deployment, cooldown_lookup=live_simple_cooldowns):
        super().__init__()
        self.deployment_lookup = deployment_lookup
        self.cooldown_lookup = cooldown_lookup
        self.requests = OrderedDict()

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        field = get_metadata_variable_name_from_kwargs(data)
        metadata = data.get(field)
        if isinstance(metadata, dict):
            metadata.pop(_WORK_NONCE, None)
        if data.get("model") not in {"work", "auto"} or getattr(user_api_key_dict, "key_alias", None) != "opencode-native-auto":
            return None
        if not isinstance(metadata, dict):
            metadata = data[field] = {}
        now = monotonic()
        while self.requests:
            oldest, state = next(iter(self.requests.items()))
            if state.expires > now and len(self.requests) < 1024:
                break
            del self.requests[oldest]
        nonce = uuid4().hex
        self.requests[nonce] = SimpleRequest(now + 900, False, {})
        metadata[_WORK_NONCE] = nonce
        return None

    def _alias(self, data):
        deployment_id = mapping(data.get("model_info")).get("id")
        if isinstance(deployment_id, str):
            return mapping(self.deployment_lookup(deployment_id)).get("model_name")
        return None

    def _request(self, metadata):
        nonce = mapping(metadata).get(_WORK_NONCE)
        state = self.requests.get(nonce) if isinstance(nonce, str) else None
        return (nonce, state) if state is not None and state.expires > monotonic() else (None, None)

    def confirm_classification(self, metadata):
        nonce, state = self._request(metadata)
        if state is not None:
            self.requests[nonce] = state._replace(classified=True)

    async def async_post_call_failure_deployment_hook(self, request_data, exception, call_type):
        alias = self._alias(request_data)
        if alias not in SIMPLE_FREE:
            return
        _, state = self._request(request_data.get(get_metadata_variable_name_from_kwargs(request_data)))
        if state is None or not state.classified:
            return
        outage = isinstance(exception, (APIConnectionError, ServiceUnavailableError, Timeout)) or (
            getattr(exception, "status_code", None) in _OUTAGE_STATUSES
        )
        state.outcomes[alias] = state.outcomes.get(alias, True) and outage

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        if self._alias(kwargs) != SIMPLE_LUNA:
            return None
        nonce, state = self._request(kwargs.get(get_metadata_variable_name_from_kwargs(kwargs)))
        if state is not None and state.classified:
            # Consume the nonce before awaiting native health data.
            del self.requests[nonce]
            if all(state.outcomes.values()):
                missing = set(SIMPLE_FREE) - state.outcomes.keys()
                if not missing or missing <= await self.cooldown_lookup(missing, kwargs, call_type):
                    return None
        raise ServiceUnavailableError(message="Simple paid fallback requires three free provider outages",
                                      llm_provider="openai", model=SIMPLE_LUNA)


def classifier_input(kwargs, row):
    """Project only the bounded Strands choice request exposed by LiteLLM."""
    payload = mapping(kwargs.get("input"))
    state = payload.get("state")
    tier = mapping(mapping(payload.get("questions")).get("tier"))
    criteria = mapping(tier.get("criteria"))
    if (not isinstance(state, str) or tier.get("type") != "choice"
            or not isinstance(tier.get("instructions"), str)
            or set(criteria) - {"RESUME"} != {"SIMPLE", "MEDIUM", "COMPLEX", "REASONING"}
            or not all(isinstance(value, str) for value in criteria.values())):
        return None
    questions = {"tier": {"type": "choice", "instructions": tier["instructions"], "criteria": dict(criteria)}}
    row["state_bytes"] = len(state.encode())
    row["rubric_bytes"] = len(json.dumps(questions, ensure_ascii=False, separators=(",", ":")).encode())
    # Markers come from LiteLLM's serialized prompt. Never use these hints for routing.
    markers = {"system": "\nCaller system prompt, quoted as task context:\n",
               "history": "\nRecent conversation (context only, do not classify these):\n",
               "depth": "\nConversation so far: ~", "ask": "\nClassify this message:\n"}
    sections = {}
    for name, marker in reversed(markers.items()):
        before, found, content = state.rpartition(marker)
        if found:
            sections[name] = len(content.encode())
            state = before
    row["section_bytes"] = sections or {"unstructured": row["state_bytes"]}
    return {"event": "classifier_input", "state": payload["state"], "questions": questions}


def append_capture(directory, event):
    """Refuse shared directories, links, devices and permissive existing files."""
    folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(folder)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open("classifier.jsonl", flags, 0o600, dir_fd=folder)
        with os.fdopen(fd, "ab", buffering=0) as stream:
            info = os.fstat(fd)
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and not info.st_mode & 0o077 and info.st_nlink == 1):
                stream.write((json.dumps(event) + "\n").encode())
    finally:
        os.close(folder)


def delivery_fields(kwargs, metadata, standard, row, decision):
    """Project correlation data only. Client labels never authorize work or change routing."""
    headers = mapping(metadata.get("headers"))

    def identifier(value):
        return value if isinstance(value, str) and TASK_ID.fullmatch(value) else None

    dispatch = identifier(headers.get("x-local-dispatch"))
    if not dispatch:
        return {}
    role = headers.get("x-local-responsibility")
    if role not in ("lead", "adviser", "planning", "worker", "review", "direct", "helper", "title", "generate", "compaction"):
        role = None
    classifier = row["kind"] == "classifier"
    reason = None
    if classifier:
        role, reason = "classifier", "tier_selection"
    elif decision.get("router_type") == "complexity":
        reason = "continuation" if decision.get("conversation_continuing") is True else "complexity"
    elif row["kind"] == "helper":
        reason = "helper"
    call = identifier(kwargs.get("litellm_call_id")) or identifier(standard.get("id"))
    previous = metadata.get("previous_models")
    retry = len(previous) if isinstance(previous, list) else None
    # A trace may cover several provider attempts. Never deduplicate on trace alone.
    attempt = None
    if call:
        parts = [dispatch, call, row["kind"], row["status"], row["deployment_id"],
                 row["backend"], row["fallback_depth"], retry, str(kwargs.get("start_time", ""))]
        attempt = sha256(json.dumps(parts).encode()).hexdigest()
    return {"dispatch": dispatch, "attempt_id": attempt, "retry_index": retry,
            "assignment": identifier(headers.get("x-local-assignment")),
            "parent": identifier(headers.get("x-local-parent")),
            "responsibility": role, "decision_reason": reason}


class _StreamUsage(dict):
    """Distinguish our numeric projection from request-supplied dictionaries."""


class TaskMeter(CustomLogger):
    """A narrow private JSONL projection of LiteLLM event metadata."""
    def __init__(self, path, deployment_lookup=live_deployment, *, capture_dir=None,
                 selection_lookup=live_effort_selection):
        self.capture_dir = capture_dir
        super().__init__()
        self.path = Path(path)
        self.deployment_lookup = deployment_lookup
        self.selection_lookup = selection_lookup

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
        # LiteLLM 1.113.4 rebuilds final usage without provider extensions.
        # Its SDK wrapper retains the original usage chunk on this attempt.
        cursor = 0

        def capture():
            nonlocal cursor
            try:
                chunks = getattr(response, "chunks", None)
                details = getattr(getattr(response, "logging_obj", None), "model_call_details", None)
                if not (isinstance(chunks, list) and isinstance(details, dict)):
                    return
                while cursor < len(chunks):
                    chunk = chunks[cursor]
                    cursor += 1
                    try:
                        usage = mapping(getattr(chunk, "usage", None))
                        if usage.get("opencode") or "prompt_cache_hit_tokens" in usage:
                            fields = metering_fields({}, {"usage": usage})
                            details["_auto_stream_usage"] = _StreamUsage(
                                (key, value) for key, value in fields.items() if value is not None
                            )
                    except Exception:
                        # One malformed chunk must not hide later usage or delivery.
                        pass
            except Exception:
                # An unfamiliar stream implementation must not disrupt delivery.
                pass

        async for item in response:
            capture()
            yield item
        capture()

    async def _record(self, kwargs, response, status, fallback_depth=None):
        metadata = metadata_from(kwargs)
        task = request_task(metadata)
        if task is None:
            return
        standard = mapping(kwargs.get("standard_logging_object"))
        hidden = mapping(standard.get("hidden_params"))
        requested = safe_model(metadata.get("original_model_group") or standard.get("model_group")
                               or metadata.get("model_group"))
        if requested is None:
            return
        deployment_id = safe_model(standard.get("model_id") or hidden.get("model_id")
                                   or mapping(metadata.get("model_info")).get("id"))
        deployment = mapping(self.deployment_lookup(deployment_id)) if deployment_id else {}
        deployment_params = mapping(deployment.get("litellm_params"))
        backend = safe_model(deployment_params.get("model") or hidden.get("litellm_model_name")
                             or standard.get("model") or kwargs.get("model"))
        effort = mapping(standard.get("model_parameters")).get("reasoning_effort")
        effort = effort or kwargs.get("reasoning_effort") or deployment_params.get("reasoning_effort")
        decision = mapping(mapping(standard.get("metadata")).get("routing_decision")
                           or metadata.get("routing_decision"))
        classified_tier = str(decision.get("tier", "")).upper()
        if classified_tier not in {"SIMPLE", "MEDIUM", "COMPLEX", "REASONING"}:
            classified_tier = None
        classifier_call = (metadata.get(INTERNAL_CALL_ORIGIN_METADATA_KEY) == AUTOROUTER_CLASSIFIER_CALL_ORIGIN
                           or standard.get("call_type") in ("adecisions", "decisions"))
        row = {
            "at": datetime.now(timezone.utc).isoformat(), "task": task.uuid, "task_hash": task.id,
            "kind": "classifier" if classifier_call else task.kind,
            "outcome_signal": task.outcome, "status": status, "endpoint": task.endpoint,
            "model": requested,
            "deployment_id": deployment_id, "deployment": safe_model(deployment.get("model_name")),
            "selected_model": safe_model(decision.get("routed_model")), "backend": backend,
            "classified_tier": classified_tier,
            "reasoning_effort": safe_model(effort), "fallback_depth": count(fallback_depth),
            **metering_fields(kwargs, response),
        }
        row.update(delivery_fields(kwargs, metadata, standard, row, decision))
        streamed = kwargs.get("_auto_stream_usage")
        if isinstance(streamed, _StreamUsage):
            row.update(streamed)
        if not classifier_call:
            selection = effort_selection(self.selection_lookup, kwargs, row, response)
            if selection is not None:
                row["effort_selection"] = selection
        trace = standard.get("trace_id") or kwargs.get("litellm_trace_id")
        event = None
        if isinstance(trace, str) and TASK_ID.fullmatch(trace):
            proxy = mapping(mapping(kwargs.get("litellm_params")).get("proxy_server_request"))
            parent = mapping(proxy.get("originating_request_masked" if classifier_call else "body"))
            request_id = parent.get("litellm_call_id")
            if classifier_call and not request_id:
                # Failed plugin decisions can omit the masked parent body.
                request_id = metadata.get("auto_call_id")
            if not isinstance(request_id, str) or not TASK_ID.fullmatch(request_id):
                request_id = trace
            row.update(trace_id=trace, request_id=request_id)
            if standard.get("call_type") in ("adecisions", "decisions"):
                try:
                    event = classifier_input(kwargs, row)
                except UnicodeEncodeError:
                    pass  # A malformed string must not prevent normal task metering.
            elif decision.get("router_type") == "complexity" and status == "succeeded":
                row["conversation_continuing"] = decision.get("conversation_continuing") is True
                row["classifier_input_truncated"] = decision.get("classifier_input_truncated") is True
                event = {"event": "classifier_result", "tier": classified_tier,
                         "deployment": row["deployment"], "deployment_id": deployment_id, "backend": backend}
        try:
            await asyncio.to_thread(self._append, row)
            if event and self.capture_dir and task.key_alias == "opencode-native-auto":
                await asyncio.to_thread(append_capture, self.capture_dir,
                                        dict(event, task=task.uuid, trace_id=trace, request_id=request_id, at=row["at"]))
        except OSError:
            # Diagnostic telemetry is not an admission or accounting control.
            return

    def _append(self, row):
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
        fd = os.open(self.path, flags, 0o600)
        try:
            os.write(fd, (json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode())
        finally:
            os.close(fd)

    async def async_post_call_response_headers_hook(
        self, data, user_api_key_dict, response, request_headers=None, litellm_call_info=None,
    ):
        if response is None or user_api_key_dict.key_alias != "opencode-native-auto":
            return None
        from litellm.proxy.litellm_pre_call_utils import LiteLLMProxyRequestSetup

        # Reconstruct the authenticated identity from the HTTP hook's inputs.
        # Streaming response processing need not preserve the router's metadata.
        task = request_task({
            "user_api_key_hash": LiteLLMProxyRequestSetup.get_logged_api_key(user_api_key_dict),
            "user_api_key_alias": user_api_key_dict.key_alias,
            "endpoint": "/v1/chat/completions",
            "headers": request_headers,
        })
        if task is None:
            return None
        key = outcome_ack_key(request_headers, task)
        if key is not None and _outcome_acks.get(key, 0) > monotonic():
            return {"x-local-outcome-ack": key[-1]}
        return None

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        await self._record(kwargs, response_obj, "succeeded")

    async def async_post_call_failure_deployment_hook(self, request_data, exception, call_type, fallback_depth=None):
        await self._record(request_data, None, "attempt_failed", fallback_depth)


simple_luna_guard = SimpleLunaGuard()
work_routing = WorkRouting(UpgradeLedger(RUNTIME / "work-quality-upgrades.sqlite3"), simple_guard=simple_luna_guard)
task_meter = TaskMeter(RUNTIME / "work-task-usage.jsonl", capture_dir=os.environ.get("STACK_CLASSIFIER_CAPTURE_DIR"))
