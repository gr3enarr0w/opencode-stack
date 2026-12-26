"""Opt-in per-task reasoning-effort decisions against resolved capabilities.

The module evaluates structured evidence against the effort settings a resolved
deployment actually advertises. It does not map routing tiers to effort levels.
Generated profiles wire the selector only when explicitly opted in; enabling
automatic effort selection still waits on #190 acceptance and the bounded
evaluation described in #191. Explicit selections and provider defaults are
preserved when automatic selection cannot confirm a supported setting.
"""

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
import importlib
import math
import os
import re
import sys
from time import monotonic

from litellm.integrations.custom_logger import CustomLogger

try:
    from .provider_profiles import EFFORTS, VARIANT_ORDER, effort_options
except ImportError:
    from provider_profiles import EFFORTS, VARIANT_ORDER, effort_options


_MODES = ("effort", "toggle", "fixed", "unknown")
_AUTO_EXCLUDED = frozenset({"none", "off"})
_RANK = {name: index for index, name in enumerate(VARIANT_ORDER)}
_OBSERVED_EFFORT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_TASK_ID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})")
_SESSION_ID = re.compile(r"ses_[A-Za-z0-9]{1,128}")
_BODY_KEYS = frozenset({"reasoning_effort", "thinking", "allowed_openai_params"})
_THINKING_TYPES = frozenset({"enabled", "disabled"})
USAGE_FIELDS = (
    "prompt_tokens",
    "cache_read_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "recorded_cost_usd",
    "response_time_seconds",
)


class Event(StrEnum):
    """Boundary or continuation that triggers an effort reassessment."""

    NEW_TURN = "new_turn"
    HANDOFF = "handoff"
    RETRY = "retry"
    CONTINUATION = "continuation"
    FALLBACK = "fallback"


@dataclass(frozen=True)
class Deployment:
    """Settings advertised by the deployment that actually resolved."""

    name: str = ""
    mode: str = "unknown"
    levels: tuple[str, ...] = ()
    controls: tuple[str, ...] = ()
    default: str | None = None

    def __post_init__(self):
        if not isinstance(self.name, str):
            raise TypeError("deployment name must be text")
        if self.mode not in _MODES:
            raise ValueError(f"unknown reasoning mode: {self.mode}")
        if not isinstance(self.levels, tuple) or not isinstance(self.controls, tuple):
            raise TypeError("deployment controls must be tuples")
        for values in (self.levels, self.controls):
            if any(not isinstance(value, str) or not value for value in values):
                raise ValueError("deployment controls must be nonempty text")
            if len(set(values)) != len(values):
                raise ValueError("duplicate deployment control")
        if self.mode == "toggle":
            if self.levels or any(value not in ("off", "on") for value in self.controls):
                raise ValueError("toggle deployment requires off/on controls")
            if self.default is not None:
                raise ValueError("toggle deployment cannot have an effort default")
        else:
            if self.controls or any(value not in EFFORTS for value in self.levels):
                raise ValueError("effort deployment requires supported effort levels")
        if self.mode in ("fixed", "unknown") and (self.levels or self.default is not None):
            raise ValueError("fixed or unknown deployment cannot declare selectable effort")
        if self.default is not None:
            if not isinstance(self.default, str) or not self.default:
                raise ValueError("effort default must be nonempty text")
            if self.mode == "effort" and self.levels and self.default not in self.levels:
                raise ValueError("effort default is not a supported level")

    @classmethod
    def from_route(cls, route, *, name=None):
        """Read and validate capabilities using the existing profile contract."""
        if not isinstance(route, Mapping):
            raise TypeError("route must be a mapping")
        _, variants = effort_options(route)
        caps = route.get("capabilities", {})
        mode = caps.get("reasoning") if isinstance(caps, Mapping) else None
        if mode is None:
            if set(variants) == {"off", "on"}:
                mode = "toggle"
            elif variants or route.get("effort") is not None or (
                    isinstance(caps, Mapping) and "efforts" in caps):
                mode = "effort"
            else:
                mode = "unknown"
        if mode == "toggle":
            levels, controls = (), tuple(variants)
        else:
            levels = tuple(level for level in variants if level in EFFORTS)
            controls = ()
        label = route.get("alias") if name is None else name
        return cls(
            name=label if isinstance(label, str) else "",
            mode=mode,
            levels=levels,
            controls=controls,
            default=route.get("effort"),
        )

    @classmethod
    def from_deployment(cls, row):
        """Read capabilities stamped on an actual resolved deployment row."""
        if not isinstance(row, Mapping):
            raise TypeError("deployment row must be a mapping")
        info = row.get("model_info")
        if not isinstance(info, Mapping):
            info = {}
        label = row.get("model_name")
        name = label if isinstance(label, str) else ""
        metadata = info.get("effort_decision")
        if metadata is None:
            return cls(name=name, mode="unknown")
        if not isinstance(metadata, Mapping):
            raise TypeError("deployment effort metadata must be a mapping")
        mode = metadata.get("mode", "unknown")
        levels = metadata.get("levels", ())
        controls = metadata.get("controls", ())
        if not isinstance(levels, (list, tuple)) or not isinstance(controls, (list, tuple)):
            raise TypeError("deployment effort controls must be sequences")
        if any(not isinstance(value, str) or not value for value in (*levels, *controls)):
            raise ValueError("deployment effort controls must be nonempty text")
        return cls(
            name=name,
            mode=mode,
            levels=tuple(levels),
            controls=tuple(controls),
            default=metadata.get("default"),
        )

    @property
    def supported(self):
        """All accepted settings, including an explicit configured default."""
        base = self.controls if self.mode == "toggle" else self.levels
        values = set(base)
        if self.default is not None:
            values.add(self.default)
        return tuple(sorted(values, key=lambda value: _RANK.get(value, len(_RANK))))

    @property
    def automatic_levels(self):
        """Effort levels auto-selection may request, never disabling thinking."""
        if self.mode != "effort":
            return ()
        levels = (level for level in self.levels if level not in _AUTO_EXCLUDED)
        return tuple(sorted(levels, key=lambda value: _RANK.get(value, len(_RANK))))


@dataclass(frozen=True)
class Evidence:
    """Current assignment signals; the assignment label is never recorded."""

    assignment: str | None = None
    uncertainty: float = 0.0
    risk: float = 0.0
    constraints: float = 0.0
    failures: int = 0

    def __post_init__(self):
        if self.assignment is not None and (
                not isinstance(self.assignment, str) or not self.assignment.strip()):
            raise ValueError("assignment must be nonempty text when given")
        for field in ("uncertainty", "risk", "constraints"):
            value = getattr(self, field)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or not 0.0 <= value <= 1.0):
                raise ValueError(f"{field} must be a finite value between 0 and 1")
            object.__setattr__(self, field, float(value))
        if isinstance(self.failures, bool) or not isinstance(self.failures, int) or self.failures < 0:
            raise ValueError("failures must be a nonnegative integer")


@dataclass(frozen=True)
class Decision:
    """Selected setting with requested/confirmed behavior kept distinct."""

    assignment: str | None
    deployment: str
    requested: str | None
    confirmed: str | None
    supported: tuple[str, ...]
    reason: str
    explicit: bool = False
    fallback: bool = False
    previous: str | None = None
    # Caller-supplied developer override carried across reassessment; route
    # defaults stay on their resolved Deployment so fallback can use the new one.
    override: str | None = None


def _need(evidence):
    failure_signal = min(evidence.failures, 2) / 2.0
    raw = (0.28 * evidence.uncertainty + 0.28 * evidence.risk
           + 0.28 * evidence.constraints + 0.16 * failure_signal)
    return min(1.0, max(0.0, raw))


def _index(need, count):
    if count <= 1:
        return 0
    return min(count - 1, int(need * (count - 1) + 0.5))


def _nearest(level, supported):
    if level not in _RANK:
        return None
    ranked = [value for value in supported if value in _RANK]
    if not ranked:
        return None
    return min(ranked, key=lambda value: (abs(_RANK[value] - _RANK[level]), _RANK[value]))


def _capability_reason(deployment):
    if deployment.mode == "unknown":
        return "capabilities_unknown"
    if deployment.mode == "fixed":
        return "fixed_capability"
    if deployment.mode == "toggle":
        return "toggle_preserved"
    return "no_reasoning_levels"


def _same_assignment(previous, evidence):
    # Missing assignment identity cannot establish that two operations match.
    return (previous.assignment is not None
            and evidence.assignment is not None
            and previous.assignment == evidence.assignment)


def _explicit(level, deployment):
    if level in deployment.supported:
        return level, "explicit_override"
    if deployment.mode == "effort":
        nearest = _nearest(level, deployment.supported)
        if nearest is not None:
            return nearest, "explicit_unsupported"
    if deployment.supported:
        return None, "explicit_unsupported"
    return None, _capability_reason(deployment)


def decide(
    evidence: Evidence,
    deployment: Deployment,
    *,
    override: str | None = None,
    previous: Decision | None = None,
    event: Event = Event.NEW_TURN,
) -> Decision:
    """Choose a supported setting, or preserve the confirmed default."""
    if not isinstance(evidence, Evidence):
        raise TypeError("evidence must be Evidence")
    if not isinstance(deployment, Deployment):
        raise TypeError("deployment must be Deployment")
    if previous is not None and not isinstance(previous, Decision):
        raise TypeError("previous must be Decision")
    if not isinstance(event, Event):
        raise TypeError("event must be Event")
    if override is not None and (not isinstance(override, str) or not override.strip()):
        raise ValueError("override must be nonempty text when given")
    if previous is not None and previous.override is not None and (
            not isinstance(previous.override, str) or not previous.override.strip()):
        raise ValueError("previous override must be nonempty text")

    fallback = event == Event.FALLBACK
    previous_effort = previous.confirmed if previous is not None else None

    def explicit_decision(level, source_override):
        confirmed, reason = _explicit(level, deployment)
        return Decision(
            assignment=evidence.assignment,
            deployment=deployment.name,
            requested=level,
            confirmed=confirmed,
            supported=deployment.supported,
            reason=reason,
            explicit=True,
            fallback=fallback,
            previous=previous_effort,
            override=source_override,
        )

    if override is not None:
        return explicit_decision(override, override)

    if (event == Event.CONTINUATION and previous is not None
            and _same_assignment(previous, evidence)
            and previous.deployment == deployment.name):
        if previous.confirmed in deployment.supported:
            return Decision(
                assignment=evidence.assignment,
                deployment=deployment.name,
                requested=previous.requested,
                confirmed=previous.confirmed,
                supported=deployment.supported,
                reason="continuation_preserved",
                explicit=previous.explicit,
                fallback=False,
                previous=previous_effort,
                override=previous.override,
            )

    if previous is not None and previous.override is not None:
        return explicit_decision(previous.override, previous.override)

    if deployment.default is not None:
        return explicit_decision(deployment.default, None)

    levels = deployment.automatic_levels
    if not levels:
        reason = (_capability_reason(deployment) if not deployment.supported
                  or deployment.mode != "effort" else "no_reasoning_levels")
        return Decision(
            assignment=evidence.assignment,
            deployment=deployment.name,
            requested=None,
            confirmed=None,
            supported=deployment.supported,
            reason=reason,
            explicit=False,
            fallback=fallback,
            previous=previous_effort,
        )

    need = _need(evidence)
    index = _index(need, len(levels))
    reasons = {
        Event.NEW_TURN: "evidence_selection",
        Event.HANDOFF: "handoff_reassessment",
        Event.RETRY: "retry_reassessment",
        Event.FALLBACK: "fallback_recomputed",
        Event.CONTINUATION: "continuation_recomputed",
    }
    reason = reasons[event]
    if (event == Event.RETRY and evidence.failures > 0 and previous is not None
            and _same_assignment(previous, evidence)
            and previous.deployment == deployment.name
            and previous.confirmed in levels):
        prior_index = levels.index(previous.confirmed)
        raised = min(len(levels) - 1, prior_index + 1)
        if raised > index:
            index = raised
        if index > prior_index:
            reason = "retry_escalated"
    confirmed = levels[index]
    return Decision(
        assignment=evidence.assignment,
        deployment=deployment.name,
        requested=confirmed,
        confirmed=confirmed,
        supported=deployment.supported,
        reason=reason,
        explicit=False,
        fallback=fallback,
        previous=previous_effort,
    )


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _containers(kwargs):
    yield kwargs
    params = _mapping(kwargs.get("litellm_params"))
    if params:
        yield params


def _headers(kwargs):
    for container in _containers(kwargs):
        for field in ("metadata", "litellm_metadata"):
            metadata = _mapping(container.get(field))
            headers = _mapping(metadata.get("headers"))
            if headers:
                return headers
            proxy = _mapping(metadata.get("proxy_server_request"))
            headers = _mapping(proxy.get("headers"))
            if headers:
                return headers
        proxy = _mapping(container.get("proxy_server_request"))
        headers = _mapping(proxy.get("headers"))
        if headers:
            return headers
    return {}


def _metadata_values(kwargs):
    for container in _containers(kwargs):
        for field in ("metadata", "litellm_metadata"):
            metadata = container.get(field)
            if isinstance(metadata, Mapping):
                yield metadata


def _header(headers, name):
    if name in headers:
        return headers[name]
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == name:
            return value
    return None


def _original_body(kwargs):
    for container in _containers(kwargs):
        proxy = _mapping(container.get("proxy_server_request"))
        body = proxy.get("body")
        if isinstance(body, Mapping):
            return body
        for field in ("metadata", "litellm_metadata"):
            metadata = _mapping(container.get(field))
            proxy = _mapping(metadata.get("proxy_server_request"))
            body = proxy.get("body")
            if isinstance(body, Mapping):
                return body
    return {}


def _safe_body(value):
    if not isinstance(value, Mapping) or set(value) - _BODY_KEYS:
        raise ValueError("unsupported effort request body")
    body = {}
    if "reasoning_effort" in value:
        level = value["reasoning_effort"]
        if not isinstance(level, str) or not level.strip():
            raise ValueError("reasoning effort body must be nonempty text")
        body["reasoning_effort"] = level
    if "thinking" in value:
        thinking = value["thinking"]
        if (not isinstance(thinking, Mapping) or set(thinking) != {"type"}
                or thinking.get("type") not in _THINKING_TYPES):
            raise ValueError("invalid thinking request body")
        body["thinking"] = {"type": thinking["type"]}
    if "allowed_openai_params" in value:
        allowed = value["allowed_openai_params"]
        if (not isinstance(allowed, list)
                or any(not isinstance(item, str) or not item for item in allowed)):
            raise ValueError("invalid allowed OpenAI parameters")
        body["allowed_openai_params"] = list(allowed)
    return body


def _request_bodies(row):
    info = _mapping(row.get("model_info"))
    metadata = _mapping(info.get("effort_decision"))
    default_body = _safe_body(metadata.get("default_body", {}))
    raw = metadata.get("bodies", {})
    if not isinstance(raw, Mapping):
        raise ValueError("deployment effort bodies must be a mapping")
    bodies = {}
    for level, body in raw.items():
        if not isinstance(level, str) or not level.strip():
            raise ValueError("deployment effort body requires a nonempty level")
        bodies[level] = _safe_body(body)
    return default_body, bodies


def _body_for(deployment, level, default_body, bodies):
    if level in bodies:
        return bodies[level]
    if level == deployment.default and default_body:
        return default_body
    if deployment.mode == "toggle" and level in ("off", "on"):
        return {"thinking": {"type": "enabled" if level == "on" else "disabled"},
                "allowed_openai_params": ["thinking"]}
    if deployment.mode == "effort" and level in EFFORTS:
        if level == deployment.default and default_body:
            return default_body
        return {"reasoning_effort": level}
    return None


def _explicit_override(kwargs, row, body, *, applied=None):
    params = _mapping(row.get("litellm_params"))
    default_reasoning = params.get("reasoning_effort")
    default_thinking = params.get("thinking")
    applied = applied or {}
    if "reasoning_effort" in body and body["reasoning_effort"] is not None:
        value = body["reasoning_effort"]
        return value if isinstance(value, str) and value.strip() else "invalid"
    if "thinking" in body and body["thinking"] is not None:
        kind = _mapping(body["thinking"]).get("type")
        if kind == "enabled":
            return "on"
        if kind == "disabled":
            return "off"
        return "invalid"
    extra = _mapping(kwargs.get("extra_body"))
    if "reasoning_effort" in extra and extra["reasoning_effort"] is not None:
        value = extra["reasoning_effort"]
        return value if isinstance(value, str) and value.strip() else "invalid"
    value = kwargs.get("reasoning_effort")
    if "reasoning_effort" in applied and value == applied["reasoning_effort"]:
        value = None
    if isinstance(value, str) and value.strip():
        if value != default_reasoning:
            return value
    elif value is not None and value != default_reasoning:
        return "invalid"
    thinking = kwargs.get("thinking")
    if "thinking" in applied and thinking == applied["thinking"]:
        thinking = None
    if isinstance(thinking, Mapping):
        if thinking != default_thinking:
            kind = thinking.get("type")
            if kind == "enabled":
                return "on"
            if kind == "disabled":
                return "off"
            return "invalid"
    elif thinking is not None and thinking != default_thinking:
        return "invalid"
    return None


def _evidence(kwargs, headers, metadata_values):
    assignment = None
    for name in ("x-local-assignment", "x-local-task"):
        candidate = _header(headers, name)
        if isinstance(candidate, str) and _TASK_ID.fullmatch(candidate):
            assignment = candidate
            break
    failures = 0
    raw_failures = _header(headers, "x-local-tool-failures")
    if isinstance(raw_failures, str) and raw_failures.isdecimal():
        failures = min(int(raw_failures), 1000)
    outcome = _header(headers, "x-local-outcome")
    if outcome in ("repeated_tool_failure", "check_failed_after_repair"):
        failures = max(failures, 2)
    values = {"uncertainty": 0.0, "risk": 0.0, "constraints": 0.0, "failures": failures}
    for metadata in metadata_values:
        raw = metadata.get("effort_evidence")
        if not isinstance(raw, Mapping):
            continue
        for field in ("uncertainty", "risk", "constraints"):
            value = raw.get(field)
            if (type(value) in (int, float) and math.isfinite(value)
                    and 0.0 <= value <= 1.0):
                values[field] = float(value)
        if type(raw.get("failures")) is int and raw["failures"] >= 0:
            values["failures"] = raw["failures"]
        break
    return Evidence(assignment=assignment, **values)


def _owner(metadata_values):
    for metadata in metadata_values:
        candidate = metadata.get("user_api_key_hash")
        if isinstance(candidate, str) and candidate:
            return candidate[:128]
    return ""


def _state_key(kwargs, headers, metadata_values):
    owner = _owner(metadata_values)
    anchor = None
    session = _header(headers, "x-local-session")
    if isinstance(session, str) and _SESSION_ID.fullmatch(session):
        anchor = "session:" + session
    if anchor is None:
        for name in ("x-local-assignment", "x-local-task"):
            candidate = _header(headers, name)
            if isinstance(candidate, str) and _TASK_ID.fullmatch(candidate):
                anchor = "task:" + candidate
                break
    if anchor is None:
        call_id = kwargs.get("litellm_call_id")
        if isinstance(call_id, str) and call_id and len(call_id) <= 128:
            anchor = "call:" + call_id
    return (owner, anchor) if anchor is not None else None


def _call_identifier(kwargs):
    values = []
    for container in _containers(kwargs):
        if "litellm_call_id" in container:
            values.append(container.get("litellm_call_id"))
        for field in ("metadata", "litellm_metadata"):
            metadata = _mapping(container.get(field))
            if "litellm_call_id" in metadata:
                values.append(metadata.get("litellm_call_id"))
        standard = _mapping(container.get("standard_logging_object"))
        if "litellm_call_id" in standard:
            values.append(standard.get("litellm_call_id"))
    found = []
    for value in values:
        if value is None:
            continue
        if not isinstance(value, str) or not value or len(value) > 128:
            return None
        if value not in found:
            found.append(value)
    return found[0] if len(found) == 1 else None


_AMBIGUOUS = object()


def _deployment_identifier(kwargs):
    model_info = []
    standard_values = []
    for container in _containers(kwargs):
        info = _mapping(container.get("model_info"))
        if "id" in info:
            model_info.append(info.get("id"))
        for field in ("metadata", "litellm_metadata"):
            metadata = _mapping(container.get(field))
            info = _mapping(metadata.get("model_info"))
            if "id" in info:
                model_info.append(info.get("id"))
        standard = _mapping(container.get("standard_logging_object"))
        hidden = _mapping(standard.get("hidden_params"))
        for candidate in (standard.get("model_id"), hidden.get("model_id")):
            if candidate is not None:
                standard_values.append(candidate)
    for values in (model_info, standard_values):
        found = []
        for value in values:
            if value is None:
                continue
            if not isinstance(value, str) or not value:
                return _AMBIGUOUS
            if value not in found:
                found.append(value)
        if found:
            return found[0] if len(found) == 1 else _AMBIGUOUS
    return None


def _event(previous, evidence, deployment):
    if previous is None:
        return Event.NEW_TURN
    if previous.deployment != deployment.name:
        return Event.FALLBACK
    if evidence.failures > 0:
        return Event.RETRY
    if previous.assignment is not None and evidence.assignment is not None:
        if previous.assignment != evidence.assignment:
            return Event.HANDOFF
        return Event.CONTINUATION
    return Event.NEW_TURN


def live_deployment(deployment_id):
    from litellm.proxy.proxy_server import llm_router

    return llm_router.registry().deployment_dict(deployment_id) if llm_router is not None else None


class EffortSelector(CustomLogger):
    """Apply opt-in effort decisions to the deployment LiteLLM actually resolved."""

    def __init__(self, deployment_lookup=live_deployment, *, clock=monotonic,
                 ttl=900.0, limit=1024):
        super().__init__()
        if not callable(deployment_lookup):
            raise TypeError("deployment lookup must be callable")
        self.deployment_lookup = deployment_lookup
        self.clock = clock
        self.ttl = ttl
        self.limit = limit
        self._decisions = OrderedDict()
        self._latest_calls = OrderedDict()

    def _entry(self, key):
        if key is None:
            return None
        now = self.clock()
        for oldest, (_, expires, _) in list(self._decisions.items()):
            if expires <= now:
                self._decisions.pop(oldest, None)
        entry = self._decisions.get(key)
        return entry if entry is not None and entry[1] > now else None

    def _previous(self, key):
        entry = self._entry(key)
        return entry[0] if entry is not None else None

    def _remember(self, key, decision, applied=None):
        if key is None:
            return
        now = self.clock()
        while self._decisions and (
                len(self._decisions) >= self.limit
                or next(iter(self._decisions.values()))[1] <= now):
            self._decisions.popitem(last=False)
        self._decisions[key] = (decision, now + self.ttl, tuple((applied or {}).items()))
        self._decisions.move_to_end(key)

    def _remember_latest_call(self, kwargs, decision, deployment_id):
        owner = _owner(tuple(_metadata_values(kwargs)))
        call_id = _call_identifier(kwargs)
        if (not owner or call_id is None
                or not isinstance(deployment_id, str) or not deployment_id):
            return
        key = (owner, call_id, deployment_id)
        now = self.clock()
        while self._latest_calls and (
                len(self._latest_calls) >= self.limit
                or next(iter(self._latest_calls.values()))[1] <= now):
            self._latest_calls.popitem(last=False)
        self._latest_calls[key] = (decision, now + self.ttl)
        self._latest_calls.move_to_end(key)

    def _forget_latest(self, kwargs):
        try:
            owner = _owner(tuple(_metadata_values(kwargs)))
            call_id = _call_identifier(kwargs)
            if not owner or call_id is None:
                return
            deployment_id = _deployment_identifier(kwargs)
            for key in list(self._latest_calls):
                if (key[0] == owner and key[1] == call_id
                        and (not isinstance(deployment_id, str)
                             or key[2] == deployment_id)):
                    self._latest_calls.pop(key, None)
        except Exception:
            pass

    def _prune_latest_calls(self, now):
        while self._latest_calls and next(iter(self._latest_calls.values()))[1] <= now:
            self._latest_calls.popitem(last=False)

    def selection(self, kwargs):
        """Return the latest decision for a request to redacted telemetry only."""
        try:
            if not isinstance(kwargs, Mapping):
                return None
            owner = _owner(tuple(_metadata_values(kwargs)))
            call_id = _call_identifier(kwargs)
            if not owner or call_id is None:
                return None
            deployment_id = _deployment_identifier(kwargs)
            if deployment_id is _AMBIGUOUS:
                return None
            now = self.clock()
            self._prune_latest_calls(now)
            if deployment_id is not None:
                key = (owner, call_id, deployment_id)
                entry = self._latest_calls.get(key)
                return entry[0] if entry is not None else None
            matches = [
                entry for key, entry in self._latest_calls.items()
                if key[0] == owner and key[1] == call_id
            ]
            return matches[0][0] if len(matches) == 1 else None
        except Exception:
            return None

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        if not isinstance(kwargs, dict) or getattr(call_type, "value", call_type) != "acompletion":
            return None
        key = None
        try:
            headers = _headers(kwargs)
            metadata_values = tuple(_metadata_values(kwargs))
            key = _state_key(kwargs, headers, metadata_values)
            deployment_id = _deployment_identifier(kwargs)
            if not isinstance(deployment_id, str):
                self._forget_latest(kwargs)
                return None
            try:
                row = self.deployment_lookup(deployment_id)
            except Exception:
                self._forget_latest(kwargs)
                return None
            if not isinstance(row, Mapping):
                self._forget_latest(kwargs)
                return None
            deployment = Deployment.from_deployment(row)
            evidence = _evidence(kwargs, headers, metadata_values)
            entry = self._entry(key)
            previous = entry[0] if entry is not None else None
            applied = dict(entry[2]) if entry is not None else {}
            override = _explicit_override(
                kwargs, row, _original_body(kwargs), applied=applied)
            decision = decide(
                evidence,
                deployment,
                override=override,
                previous=previous,
                event=_event(previous, evidence, deployment),
            )
            update = None
            default_body = {}
            if decision.confirmed is not None:
                default_body, bodies = _request_bodies(row)
                update = _body_for(
                    deployment, decision.confirmed, default_body, bodies)
            changed = False
            if update:
                for name in set(applied) | {"reasoning_effort", "thinking"} | set(default_body):
                    if name not in update:
                        kwargs.pop(name, None)
                        changed = True
                for name, value in update.items():
                    if kwargs.get(name) != value:
                        changed = True
                    kwargs[name] = value
            elif applied and override is None:
                for name, value in applied.items():
                    if kwargs.get(name) == value:
                        kwargs.pop(name, None)
                        changed = True
            self._remember(key, decision, update)
            self._remember_latest_call(kwargs, decision, deployment_id)
            return kwargs if (update or changed) else None
        except Exception:
            self._forget_latest(kwargs)
            # Selecting an effort is an optimization, not authorization or spend
            # admission. Invalid deployment metadata must leave the request default.
            return None


def record(decision: Decision, *, usage=None, observed_effort: str | None = None) -> dict:
    """Project a decision and optional observed usage without prompt contents."""
    if not isinstance(decision, Decision):
        raise TypeError("decision must be Decision")
    observed = None
    if observed_effort is not None:
        if not isinstance(observed_effort, str) or not _OBSERVED_EFFORT.fullmatch(observed_effort):
            raise ValueError("invalid observed effort label")
        observed = observed_effort
    safe_usage = {}
    if usage is not None:
        if not isinstance(usage, Mapping):
            raise TypeError("usage must be a mapping")
        for field in USAGE_FIELDS:
            if field not in usage:
                continue
            value = usage[field]
            if (value is None or isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                continue
            safe_usage[field] = value
    return {
        "deployment": decision.deployment,
        "requested_effort": decision.requested,
        "confirmed_effort": decision.confirmed,
        "observed_effort": observed,
        "reason": decision.reason,
        "explicit": decision.explicit,
        "fallback": decision.fallback,
        "previous_effort": decision.previous,
        "usage": safe_usage,
    }


if (__name__ == "effort_decision"
        and getattr(sys.modules.get(__name__), "__dict__", None) is not globals()):
    _shared = None
    try:
        _canonical = importlib.import_module(__name__)
        if (isinstance(__file__, str)
                and isinstance(getattr(_canonical, "__file__", None), str)
                and os.path.realpath(_canonical.__file__) == os.path.realpath(__file__)):
            _shared = getattr(_canonical, "selector", None)
    except Exception:
        pass
    selector = _shared if _shared is not None else EffortSelector()
else:
    selector = EffortSelector()
