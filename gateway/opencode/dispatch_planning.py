"""Resolve a scoped worker's explicit blockers before fresh Auto delivery."""
import json
from copy import deepcopy

from child_brief import REQUIRED_FIELDS, validate_child_brief
from plan_readiness import ready_assignments
from planning_decisions import ActionKind, Decision, Event, EventKind
from planning_dispatch import DispatchState, dispatch

_MAX_ROUNDS = 3
_MAX_QUESTION_ROUNDS = 2
_DELIVERY_ROLE = "stack-delivery"
_REVIEW_ROLE = "stack-reviewer"
_OPEN_KINDS = frozenset((
    EventKind.NEW_INTERACTION,
    EventKind.NEW_COMPETING,
    EventKind.CONTRADICTION,
    EventKind.SCOPE_CHANGE,
    EventKind.DEPENDENCY_RESOLVED,
    EventKind.WORKER_BLOCKER,
))


def _validate_brief(item, approved):
    """Validate a child brief against the role's approved write or read scope."""
    writes = item.get("writes")
    if writes:
        role, paths = _DELIVERY_ROLE, writes
    else:
        role, paths = _REVIEW_ROLE, item.get("reads")
    brief = {
        "objective": item.get("objective"),
        "paths": paths,
        "decisions": item.get("decisions"),
        "evidence": item.get("evidence"),
        "prerequisites": item.get("prerequisites"),
        "expected_result": item.get("expected_result"),
    }
    if not isinstance(approved, (set, frozenset)):
        raise ValueError("approved must be a set of paths")
    contract = {
        "owners": {path: role for path in approved},
        "checks": [],
        "fields": list(REQUIRED_FIELDS),
    }
    return validate_child_brief(brief, contract, role)


def _report(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("missing delivery evidence")
    text = raw.strip().removeprefix("```json").removesuffix("```").strip()
    if not text.startswith("{"):
        return None
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("invalid delivery report")
    if "planning_event" not in data:
        return None
    event = data["planning_event"]
    if set(data) != {"planning_event"} or not isinstance(event, dict) or set(event) != {"kind", "question", "evidence"}:
        raise ValueError("invalid planning event")
    if any(not isinstance(v, str) or not v.strip() for v in event.values()):
        raise ValueError("incomplete planning event")
    return event


def consultation_answer(reply):
    if not isinstance(reply, str):
        raise ValueError("missing planning decision")
    answer = json.loads(reply.strip().removeprefix("```json").removesuffix("```").strip())
    if (not isinstance(answer, dict) or set(answer) != {"decision", "evidence"}
            or any(not isinstance(v, str) or not v.strip() for v in answer.values())):
        raise ValueError("unresolved planning decision")
    return answer


def run_assignment(item, plan, approved, accepted, deliver, consult):
    """Only a structured, evidenced blocker can start a new consultation."""
    _validate_brief(item, approved)
    current = deepcopy(item)
    ident = item["id"]
    resources = {key: item.get(key, []) for key in ("id", "reads", "writes", "depends_on")}
    if resources not in plan or ident not in ready_assignments(plan, approved, accepted):
        raise ValueError("delivery must match a ready assignment")
    state = DispatchState({ident: Decision(ident, ident)})
    seen = {}
    asked = {}
    rounds = 0

    def move(kind, reason, proof):
        nonlocal state
        version = state.decisions[ident].version
        event = Event(kind, ident, reason, proof, version)
        result = dispatch(state, event, plan, approved, accepted)
        if len(result.actions) != 1:
            raise ValueError("assignment not ready for fresh routing")
        state = result.state
        return result.actions[0]

    while True:
        raw = deliver(current)
        event = _report(raw)
        if event is None:
            return raw
        kind = EventKind(event["kind"])
        if kind not in _OPEN_KINDS:
            raise ValueError("invalid blocker kind")
        key = " ".join(event["question"].casefold().split())
        proof = " ".join(event["evidence"].casefold().split())
        prior = asked.get(key, 0)
        if (proof in seen.get(key, set()) or prior >= _MAX_QUESTION_ROUNDS
                or rounds >= _MAX_ROUNDS):
            raise ValueError("repeated or unresolved blocker for " + ident)
        seen.setdefault(key, set()).add(proof)
        asked[key] = prior + 1
        rounds += 1
        action = move(kind, event["question"], event["evidence"])
        reply = consult(current, event, action.tier_hint)
        answer = consultation_answer(reply)
        release = move(EventKind.RESOLUTION, answer["decision"], answer["evidence"])
        if release.kind != ActionKind.FRESH_ROUTING or release.assignment_id != ident:
            raise ValueError("wrong execution assignment")
        current = deepcopy(current)
        current["decisions"].append(answer["decision"])
        current["evidence"].extend((event["evidence"], answer["evidence"]))
