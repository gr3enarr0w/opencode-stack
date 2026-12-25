"""Inactive per-task reasoning-effort decisions against resolved capabilities.

The module evaluates structured evidence against the effort settings a resolved
deployment actually advertises. It does not map routing tiers to effort levels.
Nothing in gateway routing, callbacks, or OpenCode imports it yet; enabling
automatic effort selection waits on #190 acceptance and the bounded evaluation
described in #191. Explicit selections and provider defaults are preserved when
automatic selection cannot confirm a supported setting.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
import math
import re

try:
    from .provider_profiles import EFFORTS, VARIANT_ORDER, effort_options
except ImportError:
    from provider_profiles import EFFORTS, VARIANT_ORDER, effort_options


_MODES = ("effort", "toggle", "fixed", "unknown")
_AUTO_EXCLUDED = frozenset({"none", "off"})
_RANK = {name: index for index, name in enumerate(VARIANT_ORDER)}
_OBSERVED_EFFORT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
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

    fallback = event == Event.FALLBACK
    previous_effort = previous.confirmed if previous is not None else None

    if override is not None:
        confirmed, reason = _explicit(override, deployment)
        return Decision(
            assignment=evidence.assignment,
            deployment=deployment.name,
            requested=override,
            confirmed=confirmed,
            supported=deployment.supported,
            reason=reason,
            explicit=True,
            fallback=fallback,
            previous=previous_effort,
        )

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
            )

    if deployment.default is not None:
        confirmed, reason = _explicit(deployment.default, deployment)
        return Decision(
            assignment=evidence.assignment,
            deployment=deployment.name,
            requested=deployment.default,
            confirmed=confirmed,
            supported=deployment.supported,
            reason=reason,
            explicit=True,
            fallback=fallback,
            previous=previous_effort,
        )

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
