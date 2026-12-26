"""Offline bounded planning-depth comparison on labelled scripted fixtures.
Compares real adaptive planning dispatch transitions with a fixed-depth planner
baseline. No inference runs and no live measurements are invented: planning
counters are fixture-derived, and output tokens, rework and verified completion
stay unknown unless measured evidence is supplied.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

try:
    from .delivery_accounting import reconcile
    from .planning_decisions import ActionKind, Decision, Event, EventKind
    from .planning_dispatch import DispatchState, dispatch
except ImportError:  # Direct discovery from gateway/.
    from delivery_accounting import reconcile
    from planning_decisions import ActionKind, Decision, Event, EventKind
    from planning_dispatch import DispatchState, dispatch

SCHEMA_VERSION = 1
SCOPE = "planning-depth-comparison"
ARMS = ("adaptive", "fixed")
EVIDENCE_KIND = "scripted_fixture"
TIER_ORDER = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
DEFAULT_FIXED_TIER = "MEDIUM"
NOTE = (
    "Bounded offline comparison over labelled scripted_fixture tasks. Adaptive "
    "uses real planning_dispatch transitions; fixed replaces each reassessment "
    "tier with one fixed depth. Planning counters are fixture-derived. Output "
    "tokens, measured rework and verified completion are unknown unless measured "
    "evidence is supplied; no inference or live measurement is run or inferred."
)


@dataclass(frozen=True)
class Step:
    kind: str
    reason: str
    evidence: str
    required_tier: str | None = None


@dataclass(frozen=True)
class Task:
    id: str
    scenario: str
    steps: tuple[Step, ...]


TASKS = (
    Task("direct_edit", "direct_delivery", (
        Step("direct", "straightforward exact edit needs no planning", "single line edit"),
    )),
    Task("routine_planning", "routine", (
        Step("dependency_resolved", "check exact prerequisite", "lockfile present", "SIMPLE"),
        Step("resolution", "prerequisite verified", "prerequisite proof"),
        Step("scope_change", "plan local steps for settled design", "local design note", "MEDIUM"),
        Step("resolution", "local plan settled", "local plan proof"),
    )),
    Task("changed_constraints", "changed_constraints", (
        Step("scope_change", "changed requirement needs local plan", "scope narrowed", "MEDIUM"),
        Step("resolution", "scope decision accepted", "scope ruling"),
        Step("new_competing", "changed constraint creates tradeoff", "new constraint", "REASONING"),
        Step("resolution", "tradeoff settled", "tradeoff ruling"),
    )),
    Task("renewed_escalation", "renewed_escalation", (
        Step("new_interaction", "difficult interaction needs design review", "interface evidence", "COMPLEX"),
        Step("resolution", "interface decision accepted", "interface ruling"),
        Step("worker_blocker", "worker blocker needs local step", "blocker evidence", "MEDIUM"),
        Step("resolution", "local step accepted", "local ruling"),
        Step("new_competing", "changed constraint renews escalation", "revised constraint", "REASONING"),
        Step("resolution", "renewed tradeoff settled", "renewed ruling"),
    )),
)


def _run_arm(task, arm, fixed_tier):
    plan = [{"id": task.id, "reads": [], "writes": ["src/out.py"], "depends_on": []}]
    approved = {"src/out.py"}
    ident = task.id
    state = DispatchState({ident: Decision(ident, ident)})
    rounds = []
    for number, step in enumerate(task.steps, 1):
        if step.kind == "direct":
            action_kind, trigger, reason, evidence, adaptive_tier = "direct", None, step.reason, (), None
        else:
            event = Event(EventKind(step.kind), ident, step.reason, step.evidence,
                          state.decisions[ident].version)
            result = dispatch(state, event, plan, approved)
            if len(result.actions) != 1:
                raise ValueError("fixture event did not produce one dispatch action")
            action = result.actions[0]
            state = result.state
            action_kind, trigger = action.kind.value, action.trigger.value
            reason, evidence = action.reason, action.evidence
            adaptive_tier = action.tier_hint.value if action.tier_hint else None
        selected = adaptive_tier
        tier_reason = "adaptive_dispatch_transition"
        if arm == "fixed":
            tier_reason = "fixed_planner_baseline"
            if action_kind == ActionKind.REASSESS.value:
                selected = fixed_tier
        required = step.required_tier
        missed = bool(required and selected and
                      TIER_ORDER.index(selected) < TIER_ORDER.index(required))
        unnecessary = bool(
            (required and selected and TIER_ORDER.index(selected) > TIER_ORDER.index(required))
            or (required is None and selected is not None
                and action_kind == ActionKind.REASSESS.value))
        rounds.append({
            "task": task.id, "scenario": task.scenario, "round": number, "arm": arm,
            "evidence_kind": EVIDENCE_KIND, "step": step.kind, "action": action_kind,
            "trigger": trigger, "reason": reason, "tier_reason": tier_reason,
            "selected_tier": selected, "required_tier": required,
            "missed_escalation": missed, "unnecessary_planning": unnecessary,
            "rework": missed, "evidence": list(evidence),
        })
    return rounds


def _accounting(entry):
    if not isinstance(entry, dict):
        return None
    receipts, usage = entry.get("receipts"), entry.get("usage")
    if not isinstance(receipts, list) or not isinstance(usage, list):
        return None
    try:
        result = reconcile(receipts, usage)
    except (TypeError, ValueError, KeyError):
        return None
    return result if result.get("complete") else None


def _measurement(entry):
    accounting = _accounting(entry)
    output = accounting.get("output_tokens") if accounting else None
    rework = accounting.get("additional_attempts") if accounting else None
    acceptance = entry.get("final_acceptance") if isinstance(entry, dict) else None
    verified = (True if acceptance == "accepted"
                else False if acceptance in ("rejected", "blocked") else None)
    return output, rework, verified


def _counter(values, status, source):
    known = [value for value in values if type(value) is int and value >= 0]
    missing = len(values) - len(known)
    if not known:
        return {
            "status": "unknown", "value": None, "known": 0,
            "missing": missing, "source": source,
        }
    return {
        "status": status if missing == 0 else "partial", "value": sum(known),
        "known": len(known), "missing": missing, "source": source,
    }


def _verified(values):
    known = [value for value in values if isinstance(value, bool)]
    missing = len(values) - len(known)
    if not known:
        return {
            "status": "unknown", "verified": 0, "known": 0,
            "missing": missing, "total": len(values),
        }
    return {
        "status": "measured" if missing == 0 else "partial",
        "verified": sum(known), "known": len(known),
        "missing": missing, "total": len(values),
    }


def _summary(rounds, measured_by_task):
    fixture_rework, outputs, reworks, verified = [], [], [], []
    for task in TASKS:
        output, rework, done = _measurement(measured_by_task.get(task.id))
        fixture_rework.extend(int(row["rework"]) for row in rounds if row["task"] == task.id)
        outputs.append(output)
        reworks.append(rework)
        verified.append(done)
    return {
        "rounds": len(rounds),
        "missed_escalations": sum(row["missed_escalation"] for row in rounds),
        "unnecessary_planning": sum(row["unnecessary_planning"] for row in rounds),
        "rework": _counter(fixture_rework, "fixture_derived",
                           "scripted_fixture_missed_escalation_rounds"),
        "measured_rework": _counter(reworks, "measured",
                                    "delivery_accounting.additional_attempts"),
        "output_tokens": _counter(outputs, "measured",
                                  "delivery_accounting.output_tokens"),
        "verified_completion": _verified(verified),
    }


def compare(fixed_tier=DEFAULT_FIXED_TIER, measured=None):
    if fixed_tier not in TIER_ORDER:
        raise ValueError("fixed tier must be a planning tier")
    if measured is not None and not isinstance(measured, dict):
        raise ValueError("measured evidence must be a JSON object")
    measured_tasks = (measured or {}).get("tasks", measured or {})
    if not isinstance(measured_tasks, dict):
        raise ValueError("measured evidence tasks must be an object")
    arms, all_rounds = {}, {}
    for arm in ARMS:
        rounds = [row for task in TASKS for row in _run_arm(task, arm, fixed_tier)]
        per_task = {}
        for task in TASKS:
            entry = measured_tasks.get(task.id)
            per_task[task.id] = entry.get(arm) if isinstance(entry, dict) else None
        arms[arm] = _summary(rounds, per_task)
        all_rounds[arm] = rounds
    return {
        "scope": SCOPE,
        "schema_version": SCHEMA_VERSION,
        "fixture_evidence_kind": EVIDENCE_KIND,
        "fixed_tier": fixed_tier,
        "note": NOTE,
        "tasks": [{"id": task.id, "scenario": task.scenario,
                   "evidence_kind": EVIDENCE_KIND, "rounds": len(task.steps)}
                  for task in TASKS],
        "arms": arms,
        "rounds": all_rounds,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixed-tier", default=DEFAULT_FIXED_TIER,
                        type=str.upper, choices=TIER_ORDER)
    parser.add_argument("--evidence", type=Path, help="Optional measured evidence JSON")
    args = parser.parse_args(argv)
    try:
        measured = None
        if args.evidence is not None:
            measured = json.loads(args.evidence.read_text(encoding="utf-8"))
        report = compare(args.fixed_tier, measured)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
