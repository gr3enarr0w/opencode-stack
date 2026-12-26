"""Inactive fixed-tier eligibility selection for LiteLLM Adaptive sampling.

A resolved tier fixes the candidate pool. This module filters that pool to the
authorized, eligible primary deployments before any Adaptive weighting or
sampling, so an out-of-tier or fallback-only favorite can never be chosen.
Feedback observations are attributed to the deployment that actually served
the request. Nothing in production routing imports it yet; enabling Adaptive
waits on #140 and the independently trained classifier.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import math
import random
import re

TIERS = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
OUTCOMES = ("selected", "fallback", "routing_failure")
REASONS = (
    "singleton",
    "adaptive_state_unavailable",
    "adaptive_weighted",
    "adaptive_cold_uniform",
    "no_eligible_primary",
    "no_authorized_route",
)
_REASONS_BY_OUTCOME = {
    "selected": {
        "singleton",
        "adaptive_state_unavailable",
        "adaptive_weighted",
        "adaptive_cold_uniform",
    },
    "fallback": {"no_eligible_primary"},
    "routing_failure": {"no_authorized_route"},
}
_MAX_ALIAS_LENGTH = 128
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}\Z")
_CREDENTIAL_LIKE = re.compile(
    r"(?i)(?:"
    r"(?:^|[._/-])(?:sk|pk|rk)[_-][a-z0-9_-]{8,}"
    r"|(?:^|[._/-])gh[pousr]_[a-z0-9]{8,}"
    r"|(?:^|[._/-])github_pat_[a-z0-9_]{8,}"
    r"|(?:^|[._/-])glpat-[a-z0-9_-]{8,}"
    r"|(?:^|[._/-])xox[baprs]-[a-z0-9-]{8,}"
    r"|(?:^|[._/-])hf_[a-z0-9]{8,}"
    r"|(?:^|[._/-])npm_[a-z0-9]{8,}"
    r"|(?:^|[._/-])pypi-[a-z0-9_-]{8,}"
    r"|(?:^|[._/-])bearer[_-][a-z0-9._-]{8,}"
    r"|(?:^|[._/-])(?:akia|asia)[a-z0-9]{12,}"
    r"|(?:^|[._/-])aiza[a-z0-9_-]{20,}"
    r"|eyj[a-z0-9_-]{8,}\.[a-z0-9_-]{4,}\.[a-z0-9_-]{4,}"
    r")"
)


@dataclass(frozen=True)
class Candidate:
    """One configured route and the eligibility already established upstream."""

    model: str
    tier: str
    primary: bool = True
    authorized: bool = True
    eligible: bool = True


@dataclass(frozen=True)
class Selection:
    """Result for tracing, dispatch or the existing fallback policy."""

    outcome: str
    model: str | None
    reason: str
    eligible: tuple[str, ...]


@dataclass(frozen=True)
class Trace:
    """Privacy-safe selection trace with no prompt or message fields."""

    classifier_verdict: str | None
    effective_tier: str
    outcome: str
    selection_reason: str
    selected_model: str | None
    dispatched_model: str | None

    def __post_init__(self):
        if not isinstance(self.outcome, str) or self.outcome not in OUTCOMES:
            raise ValueError("unknown selection outcome")
        if (not isinstance(self.selection_reason, str)
                or self.selection_reason not in REASONS):
            raise ValueError("invalid selection reason")
        if self.selection_reason not in _REASONS_BY_OUTCOME[self.outcome]:
            raise ValueError("selection reason does not match outcome")
        if (not isinstance(self.effective_tier, str)
                or self.effective_tier not in TIERS):
            raise ValueError("unknown effective tier")
        if self.classifier_verdict is not None and (
                not isinstance(self.classifier_verdict, str)
                or self.classifier_verdict not in TIERS):
            raise ValueError("unknown classifier verdict")
        if self.outcome == "selected":
            if self.selected_model is None:
                raise ValueError("selected outcome requires a model")
            _checked_alias(self.selected_model, "selected model")
        else:
            if self.selected_model is not None:
                raise ValueError("non-selected outcome cannot include a model")
        if self.dispatched_model is not None:
            _checked_alias(self.dispatched_model, "dispatched model")
        if self.outcome == "routing_failure" and self.dispatched_model is not None:
            raise ValueError("routing failure cannot dispatch to a provider")


@dataclass(frozen=True)
class Feedback:
    """One observation attributed to the deployment that actually served it."""

    model: str
    observation: bool | int | float

    def __post_init__(self):
        _checked_alias(self.model, "feedback model")
        _checked_observation(self.observation)


def _checked_observation(value):
    """Accept a scalar learning signal, never free-form prompt text or payloads."""
    if type(value) is bool:
        return value
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("invalid feedback observation")
    return value


def _checked_alias(value, label):
    """Accept a bounded, model-alias-shaped token, never private free text."""
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_ALIAS_LENGTH:
        raise ValueError(f"invalid {label}")
    if _ALIAS.fullmatch(value) is None:
        raise ValueError(f"invalid {label}")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError(f"invalid {label}")
    if _CREDENTIAL_LIKE.search(value):
        raise ValueError(f"invalid {label}")
    return value


def _checked_candidates(candidates):
    rows = []
    seen = set()
    for candidate in candidates:
        if not isinstance(candidate, Candidate):
            raise TypeError("candidates must be Candidate instances")
        if not isinstance(candidate.model, str) or not candidate.model:
            raise ValueError("candidate model must be nonempty text")
        if candidate.model in seen:
            raise ValueError("duplicate candidate model")
        if candidate.tier not in TIERS:
            raise ValueError("unknown candidate tier")
        if any(type(getattr(candidate, name)) is not bool
               for name in ("primary", "authorized", "eligible")):
            raise ValueError("candidate flags must be booleans")
        seen.add(candidate.model)
        rows.append(candidate)
    return rows


def _weights(state):
    """Return validated nonnegative weights, or None when state is unavailable."""
    if not isinstance(state, Mapping):
        return None
    weights = {}
    try:
        items = list(state.items())
    except (AttributeError, TypeError):
        return None
    for model, value in items:
        if (not isinstance(model, str) or not model or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            return None
        weights[model] = float(value)
    total = sum(weights.values())
    if not math.isfinite(total):
        return None
    return weights


def select(tier, candidates, *, state=None, rng=None):
    """Choose within ``tier`` after eligibility filtering.

    ``state`` is the Adaptive feedback weighting: an empty mapping is the cold
    start (uniform), a populated mapping is warm, and ``None`` or malformed
    state uses the existing configured policy order instead of sampling.
    ``rng`` only needs a ``random()`` method and is never called for a
    singleton.
    """
    if not isinstance(tier, str) or tier not in TIERS:
        raise ValueError("unknown routing tier")
    rows = _checked_candidates(candidates)
    in_tier = [candidate for candidate in rows if candidate.tier == tier]
    eligible = [candidate for candidate in in_tier
                if candidate.primary and candidate.authorized and candidate.eligible]
    models = tuple(candidate.model for candidate in eligible)

    if not eligible:
        if any(candidate.authorized for candidate in in_tier):
            return Selection("fallback", None, "no_eligible_primary", models)
        return Selection("routing_failure", None, "no_authorized_route", models)

    if len(eligible) == 1:
        return Selection("selected", eligible[0].model, "singleton", models)

    weights = _weights(state) if state is not None else None
    if weights is None:
        return Selection("selected", eligible[0].model,
                         "adaptive_state_unavailable", models)

    values = [weights.get(candidate.model, 1.0) for candidate in eligible]
    total = sum(values)
    if total <= 0:
        values = [1.0] * len(eligible)
        total = float(len(eligible))
    draw = (rng.random() if rng is not None else random.random()) * total
    cumulative = 0.0
    for candidate, weight in zip(eligible, values):
        cumulative += weight
        if draw < cumulative:
            reason = "adaptive_weighted" if weights else "adaptive_cold_uniform"
            return Selection("selected", candidate.model, reason, models)
    reason = "adaptive_weighted" if weights else "adaptive_cold_uniform"
    return Selection("selected", eligible[-1].model, reason, models)


def trace(selection, *, classifier_verdict, effective_tier, dispatched_model=None):
    """Record verdict, effective tier, selection reason and actual dispatch.

    Only fixed fields are accepted, so prompt or message content cannot enter a
    trace. Selection reasons are limited to the constants emitted by ``select``
    and aliases must be bounded model identifiers. ``classifier_verdict`` is
    ``None`` when the configured policy ran without a verdict;
    ``dispatched_model`` records the provider attempt independently of the
    selected model.
    """
    if not isinstance(selection, Selection):
        raise TypeError("selection must be a Selection instance")
    return Trace(
        classifier_verdict=classifier_verdict,
        effective_tier=effective_tier,
        outcome=selection.outcome,
        selection_reason=selection.reason,
        selected_model=selection.model,
        dispatched_model=dispatched_model,
    )


def attribute_feedback(record, observation, *, reported_model=None):
    """Bind a LiteLLM feedback observation to the model that actually served it.

    ``record`` must be the completion's privacy-safe ``Trace``. Attribution
    always uses ``dispatched_model`` rather than the selected model, the
    requested alias or ``reported_model``, so a provider fallback receives its
    own observations. Requests that never reached a provider return ``None``
    instead of creating unattributed or misattributed learning state.
    """
    if not isinstance(record, Trace):
        raise TypeError("record must be a Trace instance")
    if reported_model is not None and not isinstance(reported_model, str):
        raise TypeError("reported model must be text or None")
    value = _checked_observation(observation)
    if record.dispatched_model is None:
        return None
    return Feedback(record.dispatched_model, value)
