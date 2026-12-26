"""Pure dispatch adapter: transitions decisions and gates fresh routing on readiness."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

if __package__:
    from .plan_readiness import ready_assignments
    from .planning_decisions import Action, ActionKind, Decision, Event, EventKind, transition
else:
    from plan_readiness import ready_assignments
    from planning_decisions import Action, ActionKind, Decision, Event, EventKind, transition


class TierHint(StrEnum):
    SIMPLE = "SIMPLE"
    MEDIUM = "MEDIUM"
    COMPLEX = "COMPLEX"
    REASONING = "REASONING"


# The reassess action keeps the triggering event, reason and evidence so the
# planner tier change is auditable. The hint names the required depth for that
# event and never selects a provider, model or deployment.
_TIER_HINTS = {
    EventKind.NEW_INTERACTION: TierHint.COMPLEX,
    EventKind.NEW_COMPETING: TierHint.REASONING,
    EventKind.SCOPE_CHANGE: TierHint.MEDIUM,
    EventKind.DEPENDENCY_RESOLVED: TierHint.SIMPLE,
    EventKind.WORKER_BLOCKER: TierHint.MEDIUM,
}


@dataclass(frozen=True, slots=True)
class DispatchAction(Action):
    tier_hint: TierHint | None = None


@dataclass(frozen=True, slots=True)
class DispatchState:
    decisions: Mapping[str, Decision]
    pending: Mapping[str, Action] = field(default_factory=dict)

    def __post_init__(self):
        decisions, pending = dict(self.decisions), dict(self.pending)
        if any(key != d.decision_id for key, d in decisions.items()):
            raise ValueError("decision key mismatch")
        for key, action in pending.items():
            current = decisions.get(action.decision_id)
            if (action.kind is not ActionKind.FRESH_ROUTING or action.assignment_id != key
                    or not current or current.assignment_id != key or not current.settled
                    or action.evidence != current.evidence):
                raise ValueError("invalid pending settlement")
        object.__setattr__(self, "decisions", MappingProxyType(decisions))
        object.__setattr__(self, "pending", MappingProxyType(pending))


@dataclass(frozen=True, slots=True)
class DispatchResult:
    state: DispatchState
    actions: tuple[DispatchAction, ...] = ()


def _out(action: Action, tier_hint: TierHint | None = None) -> DispatchAction:
    return DispatchAction(
        action.kind, action.trigger, action.decision_id, action.assignment_id,
        action.reason, action.evidence, tier_hint,
    )


def _all_settled(decisions: Mapping[str, Decision], assignment_id: str) -> bool:
    own = [d for d in decisions.values() if d.assignment_id == assignment_id]
    return bool(own) and all(d.settled for d in own)


def dispatch(
    state: DispatchState,
    event: Event,
    plan: list[dict],
    approved: set[str],
    accepted=(),
    running=(),
) -> DispatchResult:
    moved = transition(dict(state.decisions), event)
    if not moved.actions:
        return DispatchResult(state, ())
    action = moved.actions[0]
    assignment_id = action.assignment_id
    ready = ready_assignments(plan, approved, accepted, running)
    if assignment_id not in {entry["id"] for entry in plan}:
        raise ValueError("unknown affected assignment")
    pending = dict(state.pending)
    if action.kind is ActionKind.REASSESS:
        tier_hint = _TIER_HINTS.get(event.kind)
        pending.pop(assignment_id, None)
        return DispatchResult(DispatchState(moved.decisions, pending),
                              (_out(action, tier_hint),))
    if not _all_settled(moved.decisions, assignment_id):
        pending.pop(assignment_id, None)
        return DispatchResult(DispatchState(moved.decisions, pending), ())
    if assignment_id in accepted:
        pending.pop(assignment_id, None)
        return DispatchResult(DispatchState(moved.decisions, pending), ())
    if assignment_id in ready:
        pending.pop(assignment_id, None)
        return DispatchResult(DispatchState(moved.decisions, pending), (_out(action),))
    pending.setdefault(assignment_id, action)
    return DispatchResult(DispatchState(moved.decisions, pending), ())


def check_readiness(
    state: DispatchState,
    plan: list[dict],
    approved: set[str],
    accepted=(),
    running=(),
) -> DispatchResult:
    ready = set(ready_assignments(plan, approved, accepted, running))
    pending = dict(state.pending)
    actions: list[DispatchAction] = []
    for assignment_id, action in state.pending.items():
        if assignment_id in accepted:
            pending.pop(assignment_id, None)
        elif assignment_id in ready and _all_settled(state.decisions, assignment_id):
            pending.pop(assignment_id, None)
            actions.append(_out(action))
    if not actions and len(pending) == len(state.pending):
        return DispatchResult(state, ())
    return DispatchResult(DispatchState(state.decisions, pending), tuple(actions))
