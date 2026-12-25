"""Inactive fixed-tier eligibility selection for LiteLLM Adaptive sampling.

A resolved tier fixes the candidate pool. This module filters that pool to the
authorized, eligible primary deployments before any Adaptive weighting or
sampling, so an out-of-tier or fallback-only favorite can never be chosen.
Nothing in production routing imports it yet; enabling Adaptive waits on #140
and the independently trained classifier.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import math
import random

TIERS = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
OUTCOMES = ("selected", "fallback", "routing_failure")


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


def _checked_candidates(candidates):
    rows = []
    seen = set()
    for candidate in candidates:
        if not isinstance(candidate, Candidate):
            raise TypeError("candidates must be Candidate instances")
        if not isinstance(candidate.model, str) or not candidate.model:
            raise ValueError("candidate model must be nonempty text")
        if candidate.model in seen:
            raise ValueError(f"duplicate candidate model: {candidate.model}")
        if candidate.tier not in TIERS:
            raise ValueError(f"unknown candidate tier: {candidate.tier}")
        if any(type(getattr(candidate, name)) is not bool
               for name in ("primary", "authorized", "eligible")):
            raise ValueError(f"candidate flags must be booleans for {candidate.model}")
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
    if tier not in TIERS:
        raise ValueError(f"unknown routing tier: {tier}")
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
