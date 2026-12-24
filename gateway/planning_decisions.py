"""Pure per-decision planning transitions; no routing, persistence, or I/O."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum


class EventKind(StrEnum):
    NEW_INTERACTION = "new_interaction"
    NEW_COMPETING = "new_competing"
    RESOLUTION = "resolution"
    CONTRADICTION = "contradiction"
    STALE = "stale"
    UNRELATED = "unrelated"


class ActionKind(StrEnum):
    REASSESS = "reassess"
    FRESH_ROUTING = "fresh_routing"


@dataclass(frozen=True, slots=True)
class Decision:
    decision_id: str
    assignment_id: str
    settled: bool = True
    evidence: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    version: int = 0


@dataclass(frozen=True, slots=True)
class Event:
    kind: EventKind
    decision_id: str
    reason: str = ""
    evidence: str | None = None
    seen_version: int | None = None


@dataclass(frozen=True, slots=True)
class Action:
    kind: ActionKind
    trigger: EventKind
    decision_id: str
    assignment_id: str
    reason: str
    evidence: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Transition:
    decisions: dict[str, Decision]
    actions: tuple[Action, ...]


def transition(decisions: dict[str, Decision], event: Event) -> Transition:
    """Apply one event to the targeted decision; stale/unrelated events do nothing."""
    current = decisions.get(event.decision_id)
    if (
        event.kind in (EventKind.STALE, EventKind.UNRELATED)
        or current is None
        or (event.seen_version is not None and event.seen_version != current.version)
    ):
        return Transition(dict(decisions), ())

    if current.decision_id != event.decision_id:
        raise ValueError("decision key mismatch")
    if not isinstance(event.kind, EventKind):
        raise ValueError("unknown planning event")
    if current.settled and event.kind == EventKind.RESOLUTION:
        return Transition(dict(decisions), ())
    if not event.reason.strip():
        raise ValueError("decision change requires a reason")
    if event.seen_version is None:
        raise ValueError("decision change requires the observed version")
    evidence = current.evidence
    if event.evidence is not None:
        evidence += (event.evidence,)
    settled = event.kind == EventKind.RESOLUTION
    updated = replace(
        current,
        settled=settled,
        evidence=evidence,
        reasons=current.reasons + (event.reason,),
        version=current.version + 1,
    )
    action = Action(
        ActionKind.FRESH_ROUTING if settled else ActionKind.REASSESS,
        event.kind,
        updated.decision_id,
        updated.assignment_id,
        event.reason,
        updated.evidence,
    )
    result = dict(decisions)
    result[updated.decision_id] = updated
    return Transition(result, (action,))
