"""Isolated adapter from GSD phased plans to bounded scoped work waves.

The adapter is pure: it translates and validates plans, derives role contracts
and readiness-gated schedules, and summarizes fixture outcomes. It never runs a
model or command, writes files, grants permissions, or adds another orchestration
loop. Execution, review, planning escalation and wave dispatch stay with the
existing Orchestrator and ``gateway/opencode/dispatch.py`` helpers.

Wiring entry points: ``translate_plan`` produces standard assignment
dictionaries; ``bounded_brief`` and ``permission_roles`` validate scoped child
contracts; ``planning_state``/``planning_event`` drive existing tiered decision
transitions; ``waves``/``dispatch_waves`` reuse readiness-gated dispatch; and
``targeted_repair``/``summarize_outcomes`` preserve accepted work while reporting
partial success and bounded repair candidates.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys

if __package__:
    from .acceptance_checklist import validate_wave_checklist
    from .child_brief import REQUIRED_FIELDS, validate_child_brief
    from .development_agents import (
        DIFF_CHECK_COMMANDS,
        REVIEW_DIFF_COMMAND,
        RUN_TEST_COMMAND,
        _paths,
        build_agents,
    )
    from .install_development_agents import adaptive_brief
    from .plan_readiness import ready_assignments
    from .planning_decisions import Decision, Event, EventKind
    from .planning_dispatch import DispatchState, dispatch as apply_planning_dispatch
else:  # Direct discovery from gateway/.
    from acceptance_checklist import validate_wave_checklist
    from child_brief import REQUIRED_FIELDS, validate_child_brief
    from development_agents import (
        DIFF_CHECK_COMMANDS,
        REVIEW_DIFF_COMMAND,
        RUN_TEST_COMMAND,
        _paths,
        build_agents,
    )
    from install_development_agents import adaptive_brief
    from plan_readiness import ready_assignments
    from planning_decisions import Decision, Event, EventKind
    from planning_dispatch import DispatchState, dispatch as apply_planning_dispatch


ROLE_ORCHESTRATOR = "stack-orchestrator"
ROLE_DEVELOPER = "stack-developer"
ROLE_TESTER = "stack-tester"
ROLE_REVIEWER = "stack-reviewer"
ROLE_DELIVERY = "stack-delivery"
ROLE_AUTO = "stack-auto"
WORKER_ROLES = frozenset((ROLE_DEVELOPER, ROLE_TESTER, ROLE_REVIEWER))
REQUIRED_ROLES = frozenset((ROLE_ORCHESTRATOR, *WORKER_ROLES))
RESOURCE_FIELDS = ("id", "reads", "writes", "depends_on")
OUTCOME_STATUSES = frozenset(
    ("accepted", "failed", "denied", "blocked", "cancelled", "pending")
)
MAX_REPAIR_ATTEMPTS = 1
_TASK_INPUT_KEYS = frozenset((
    "id", "objective", "requirements", "source_requirements", "reads", "writes",
    "depends_on", "checks", "criteria", "commands", "expected_result",
    "decisions", "evidence", "prerequisites", "worker",
))
_PHASE_KEYS = frozenset(("id", "name", "tasks"))
_PLAN_KEYS = frozenset(("requirements", "phases", "tracked_acceptance"))


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid " + label)
    return value


def _strings(value, label, *, allow_empty=True, unique=True):
    if not isinstance(value, list):
        raise ValueError(label + " must be a list")
    result = []
    for item in value:
        result.append(_text(item, label + " item"))
    if not allow_empty and not result:
        raise ValueError("missing " + label)
    if unique and len(set(result)) != len(result):
        raise ValueError("duplicate " + label)
    return result


def _approved_paths(approved):
    if not isinstance(approved, (set, frozenset)):
        raise ValueError("approved must be a set of paths")
    for path in approved:
        _text(path, "approved path")
    return set(approved)


def _requirements(raw):
    if raw is None:
        return {}
    result = {}
    if isinstance(raw, dict):
        rows = [{"id": key, "text": value} for key, value in raw.items()]
    elif isinstance(raw, list):
        rows = raw
    else:
        raise ValueError("requirements must be a mapping or list")
    for row in rows:
        if not isinstance(row, dict) or not {"id", "text"} <= set(row) <= {"id", "text", "source"}:
            raise ValueError("malformed source requirement")
        ident = _text(row["id"], "requirement id")
        text = _text(row["text"], "requirement text")
        if ident in result:
            raise ValueError("duplicate requirement id")
        source = row.get("source")
        if source is not None:
            _text(source, "requirement source")
        result[ident] = text
    return result


def _task_requirements(task, requirements):
    """Return (requirement_ids, literal source requirement texts)."""
    ids = []
    literal = []
    if "source_requirements" in task:
        literal.extend(_strings(task["source_requirements"], "source requirements", allow_empty=True))
    if "requirements" in task:
        values = _strings(task["requirements"], "requirements", allow_empty=True)
        if requirements:
            for value in values:
                if value not in requirements:
                    raise ValueError("unknown source requirement")
                ids.append(value)
        else:
            literal.extend(values)
    texts = []
    for ident in ids:
        text = requirements[ident]
        if text not in texts:
            texts.append(text)
    for text in literal:
        if text not in texts:
            texts.append(text)
    if not texts:
        raise ValueError("missing source requirement")
    return ids, texts


def _task_worker(task, reads, writes, commands):
    explicit = task.get("worker")
    if explicit is not None:
        if not isinstance(explicit, str) or explicit not in WORKER_ROLES:
            raise ValueError("worker role must be a scoped worker")
        worker = explicit
    elif commands:
        worker = ROLE_TESTER
    elif writes:
        worker = ROLE_DEVELOPER
    else:
        worker = ROLE_REVIEWER
    if worker == ROLE_REVIEWER and (writes or commands):
        raise ValueError("stack-reviewer is read-only")
    if worker == ROLE_DEVELOPER and commands:
        raise ValueError("stack-developer cannot run commands")
    return worker


def translate_plan(phased_plan, approved):
    """Translate a phased GSD plan into validated bounded task dictionaries.

    ``phased_plan`` has optional top-level ``requirements`` (mapping ID to text
    or list of ``{id, text}`` objects) and ``phases`` (list of ``{id, tasks}``).
    Each task names source requirements, file reads/writes, dependencies and at
    least one observable check. Returned tasks retain the standard planning
    fields used by the existing readiness, dispatch and brief validators.
    """
    if not isinstance(phased_plan, dict):
        raise ValueError("phased plan must be an object")
    if not {"phases"} <= set(phased_plan) <= _PLAN_KEYS:
        raise ValueError("phased plan has invalid fields")
    requirements = _requirements(phased_plan.get("requirements"))
    phases = phased_plan.get("phases")
    if not isinstance(phases, list) or not phases:
        raise ValueError("phased plan needs at least one phase")
    approved_set = _approved_paths(approved)

    tasks = []
    seen_tasks = set()
    seen_phases = set()
    for phase in phases:
        if not isinstance(phase, dict) or not {"id", "tasks"} <= set(phase) <= _PHASE_KEYS:
            raise ValueError("malformed phase")
        phase_id = _text(phase["id"], "phase id")
        if phase_id in seen_phases:
            raise ValueError("duplicate phase id")
        seen_phases.add(phase_id)
        if "name" in phase:
            _text(phase["name"], "phase name")
        entries = phase["tasks"]
        if not isinstance(entries, list) or not entries:
            raise ValueError("phase must contain tasks")
        for task in entries:
            if not isinstance(task, dict) or not set(task) <= _TASK_INPUT_KEYS:
                raise ValueError("malformed task")
            for required in ("id", "objective"):
                if required not in task:
                    raise ValueError("missing task " + required)
            ident = _text(task["id"], "task id")
            if ident in seen_tasks:
                raise ValueError("duplicate task id")
            seen_tasks.add(ident)
            objective = _text(task["objective"], "task objective")
            requirement_ids, source_requirements = _task_requirements(task, requirements)

            reads = _paths(task.get("reads", []))
            writes = _paths(task.get("writes", []))
            if not reads and not writes:
                raise ValueError("task must read or write an approved path")
            for path in reads + writes:
                if path not in approved_set:
                    raise ValueError("task path is outside approved scope")
            depends_on = _strings(task.get("depends_on", []), "dependencies", allow_empty=True)
            raw_checks = task.get("checks", task.get("criteria"))
            checks = _strings(raw_checks, "observable checks", allow_empty=False)
            if "checks" in task and "criteria" in task:
                checks = list(dict.fromkeys(checks + _strings(
                    task["criteria"], "observable checks", allow_empty=False
                )))
            commands = _strings(task.get("commands", []), "approved commands", allow_empty=True)
            expected = _text(task.get("expected_result", checks[0]), "expected result")
            decisions = _strings(task.get("decisions", []), "decisions", allow_empty=True)
            evidence = _strings(task.get("evidence", []), "evidence", allow_empty=True)
            prerequisites = _strings(task.get("prerequisites", []), "prerequisites", allow_empty=True)
            worker = _task_worker(task, reads, writes, commands)
            if commands:
                # Validate executable checks through the same role permissions
                # used before any worker can receive a brief.
                permission_roles(
                    [], list(dict.fromkeys(reads + writes)), commands,
                )
            tasks.append({
                "id": ident,
                "phase": phase_id,
                "objective": objective,
                "source_requirements": source_requirements,
                "requirement_ids": requirement_ids,
                "reads": list(reads),
                "writes": list(writes),
                "depends_on": list(depends_on),
                "checks": list(checks),
                "criteria": list(checks),
                "commands": list(commands),
                "decisions": list(decisions),
                "evidence": list(evidence),
                "prerequisites": list(prerequisites),
                "expected_result": expected,
                "worker": worker,
            })

    # Reuse the existing readiness validator for scope, canonical paths,
    # dependency existence/cycles and conflict serialization.
    ready_assignments(resource_plan(tasks), approved_set)
    if "tracked_acceptance" in phased_plan:
        validate_wave_checklist(phased_plan["tracked_acceptance"], tasks, approved_set)
    return tasks


def resource_plan(tasks):
    """Return only fields accepted by existing readiness and planning helpers."""
    if not isinstance(tasks, (list, tuple)):
        raise ValueError("tasks must be a list")
    plan = []
    for task in tasks:
        if not isinstance(task, dict) or not {"id", "reads", "writes"} <= set(task):
            raise ValueError("malformed task")
        ident = _text(task["id"], "task id")
        values = {}
        for field in ("reads", "writes"):
            items = task[field]
            if not isinstance(items, list) or any(
                not isinstance(item, str) or not item for item in items
            ):
                raise ValueError("malformed task")
            values[field] = list(items)
        depends = task.get("depends_on", [])
        if not isinstance(depends, list) or any(
            not isinstance(item, str) or not item for item in depends
        ):
            raise ValueError("malformed task")
        plan.append({
            "id": ident,
            "reads": values["reads"],
            "writes": values["writes"],
            "depends_on": list(depends),
        })
    return plan


def worker_for(task):
    """Return the scoped worker for a task; the orchestrator never executes."""
    if not isinstance(task, dict):
        raise ValueError("malformed task")
    worker = _task_worker(
        task,
        _paths(task.get("reads", [])),
        _paths(task.get("writes", [])),
        _strings(task.get("commands", []), "approved commands", allow_empty=True),
    )
    if worker not in WORKER_ROLES:
        raise ValueError("coordination belongs to the orchestrator")
    return worker


def bounded_brief(task, approved):
    """Validate one task's compact brief through existing role permissions."""
    if not isinstance(task, dict):
        raise ValueError("malformed task")
    approved_set = _approved_paths(approved)
    reads = _paths(task.get("reads", []))
    writes = _paths(task.get("writes", []))
    for path in reads + writes:
        if path not in approved_set:
            raise ValueError("task path is outside approved scope")
    commands = _strings(task.get("commands", []), "approved commands", allow_empty=True)
    worker = worker_for(task)
    if worker == ROLE_DEVELOPER:
        if commands:
            raise ValueError("stack-developer cannot run commands")
        paths = list(writes)
        contract = adaptive_brief(paths, [], [])
    elif worker == ROLE_TESTER:
        paths = list(writes or reads)
        # build_agents validates exact approved checks and their path ownership;
        # the brief itself still exposes only the tester's writable paths.
        permission_roles(
            [], list(dict.fromkeys(reads + writes)), commands,
        )
        contract = adaptive_brief([], paths, commands)
    else:
        if writes or commands:
            raise ValueError("stack-reviewer is read-only")
        paths = list(reads)
        contract = {
            "owners": {path: ROLE_REVIEWER for path in paths},
            "checks": [],
            "fields": list(REQUIRED_FIELDS),
        }
    brief = {
        "objective": task.get("objective"),
        "paths": paths,
        "decisions": task.get("decisions", []),
        "evidence": task.get("evidence", []),
        "prerequisites": task.get("prerequisites", []),
        "expected_result": task.get("expected_result"),
    }
    return validate_child_brief(brief, contract, worker)


def assert_worker_boundaries(roles):
    """Check deny-first Auto roles and forbid nested coordinator grants."""
    if not isinstance(roles, dict) or set(roles) != REQUIRED_ROLES:
        raise ValueError("missing or unexpected development roles")
    for name, agent in roles.items():
        if not isinstance(agent, dict):
            raise ValueError("malformed role")
        if agent.get("model") != "local-gateway/auto":
            raise ValueError("roles must use Auto tier selection")
        permissions = agent.get("permissions")
        if not isinstance(permissions, list) or not permissions:
            raise ValueError("missing role permissions")
        if permissions[0] != {"action": "*", "resource": "*", "effect": "deny"}:
            raise ValueError("roles must start with a wildcard deny")
        for rule in permissions[1:]:
            if (
                not isinstance(rule, dict)
                or set(rule) != {"action", "resource", "effect"}
                or any(
                    not isinstance(rule[key], str) or not rule[key]
                    for key in ("action", "resource", "effect")
                )
            ):
                raise ValueError("invalid role permission")
            if rule["effect"] not in ("allow", "ask", "deny"):
                raise ValueError("invalid role permission effect")
        grants = [rule for rule in permissions[1:] if rule["effect"] != "deny"]
        for rule in grants:
            if rule["action"] == "*" or rule["resource"] == "*":
                raise ValueError("wildcard permission grant is forbidden")
            if rule["action"] not in ("read", "edit", "shell", "subagent"):
                raise ValueError("invalid role permission action")
        subagents = {rule["resource"] for rule in grants if rule["action"] == "subagent"}
        if name == ROLE_ORCHESTRATOR:
            if subagents != set(WORKER_ROLES):
                raise ValueError("orchestrator may delegate only to scoped workers")
            if any(rule["action"] in ("edit", "shell") for rule in grants):
                raise ValueError("orchestrator cannot edit or run commands")
            if any(rule["action"] not in ("read", "subagent") for rule in grants):
                raise ValueError("orchestrator may only read and delegate")
        else:
            if subagents:
                raise ValueError("workers cannot coordinate nested workers")
            if name == ROLE_DEVELOPER:
                if any(rule["action"] == "shell" for rule in grants):
                    raise ValueError("stack-developer cannot run commands")
                if any(rule["action"] not in ("read", "edit") for rule in grants):
                    raise ValueError("stack-developer may only read and edit")
            if name == ROLE_REVIEWER:
                if any(rule["action"] not in ("read", "shell") for rule in grants):
                    raise ValueError("reviewer is read-only")
                read_paths = {
                    rule["resource"] for rule in grants if rule["action"] == "read"
                }
                for rule in grants:
                    if rule["action"] != "shell":
                        continue
                    command = rule["resource"]
                    if (
                        not isinstance(command, str)
                        or not command.startswith(REVIEW_DIFF_COMMAND)
                        or command[len(REVIEW_DIFF_COMMAND):] not in read_paths
                    ):
                        raise ValueError("reviewer shell is limited to reviewed diff paths")
            if name == ROLE_TESTER:
                read_paths = {
                    rule["resource"] for rule in grants if rule["action"] == "read"
                }
                edit_paths = {
                    rule["resource"] for rule in grants if rule["action"] == "edit"
                }
                for rule in grants:
                    if rule["action"] != "shell":
                        continue
                    command = rule["resource"]
                    if command in DIFF_CHECK_COMMANDS.values():
                        continue
                    if isinstance(command, str) and command.startswith(RUN_TEST_COMMAND):
                        path = command[len(RUN_TEST_COMMAND):]
                        try:
                            _paths([path])
                        except ValueError:
                            pass
                        else:
                            if (
                                path.endswith(".py")
                                and path in read_paths
                                and path not in edit_paths
                            ):
                                continue
                    raise ValueError("tester shell is limited to approved checks")
                if any(rule["action"] not in ("read", "edit", "shell") for rule in grants):
                    raise ValueError("stack-tester permissions are limited")
    return roles


def permission_roles(developer_files, editable_tests, checks):
    """Return existing Auto permission roles after boundary validation."""
    roles = build_agents(developer_files, editable_tests, checks)
    return assert_worker_boundaries(roles)


def planning_state(tasks):
    """Create the existing DispatchState with one settled decision per task."""
    plan = resource_plan(tasks)
    decisions = {}
    for entry in plan:
        ident = entry["id"]
        if ident in decisions:
            raise ValueError("duplicate task id")
        decisions[ident] = Decision(ident, ident)
    return DispatchState(decisions)


def _event_kind(kind):
    if isinstance(kind, EventKind):
        return kind
    if isinstance(kind, str):
        try:
            return EventKind(kind)
        except ValueError as exc:
            raise ValueError("unknown planning event kind") from None
    raise ValueError("unknown planning event kind")


def planning_event(state, task_id, kind, reason, evidence, tasks, approved,
                   accepted=(), running=()):
    """Apply one existing planning decision transition for a task."""
    if not isinstance(state, DispatchState):
        raise ValueError("invalid planning state")
    if task_id not in state.decisions:
        raise ValueError("unknown affected assignment")
    version = state.decisions[task_id].version
    event = Event(_event_kind(kind), task_id, reason, evidence, version)
    return apply_planning_dispatch(
        state, event, resource_plan(tasks), _approved_paths(approved), accepted, running
    )


def _dispatch_module():
    """Load the existing native dispatcher without requiring a cwd change."""
    gateway = str(Path(__file__).resolve().parent)
    opencode = str(Path(__file__).resolve().parent / "opencode")
    added = []
    for path in (gateway, opencode):
        if path not in sys.path:
            sys.path.insert(0, path)
            added.append(path)
    try:
        import dispatch as native_dispatch
        return native_dispatch
    except ImportError as exc:
        raise ValueError("existing native dispatcher is unavailable") from exc
    finally:
        for path in added:
            if path in sys.path:
                sys.path.remove(path)


def waves(tasks, approved):
    """Return readiness-gated waves using existing dispatch decomposition."""
    approved_set = _approved_paths(approved)
    resource_plan(tasks)
    decomposition = _dispatch_module()._decomposition(tasks, approved_set)
    return decomposition["waves"]


def _native_dispatch_worker(task):
    """The existing dispatcher owns developer, tester and reviewer delivery."""
    worker = worker_for(task)
    expected = (
        ROLE_DEVELOPER if task.get("writes")
        else ROLE_TESTER if task.get("commands")
        else ROLE_REVIEWER
    )
    if worker != expected:
        raise ValueError(
            "native wave dispatch supports developer, tester or read-only reviewer tasks"
        )
    return worker


def dispatch_waves(project, tasks, approved, gateway_alias=None, gate=None, *,
                   journal=None, owner=None):
    """Delegate translated tasks to the existing native wave dispatcher."""
    approved_set = _approved_paths(approved)
    resource_plan(tasks)
    for task in tasks:
        _native_dispatch_worker(task)
    return _dispatch_module()._dispatch(
        project, tasks, approved_set, gateway_alias, gate,
        journal=journal, owner=owner,
    )


def _task_check_texts(task):
    values = []
    for field in ("expected_result",):
        value = task.get(field)
        if isinstance(value, str) and value.strip():
            values.append(value)
    for field in ("criteria", "checks"):
        raw = task.get(field, [])
        if isinstance(raw, list):
            for value in raw:
                if isinstance(value, str) and value.strip() and value not in values:
                    values.append(value)
    return values


def targeted_repair(task, failed_checks, *, attempt=1):
    """Return one bounded repair of failed checks using the same scope."""
    if not isinstance(task, dict) or not isinstance(task.get("id"), str) or not task["id"].strip():
        raise ValueError("malformed task")
    if type(attempt) is not int or attempt != 1:
        raise ValueError("only one targeted repair is allowed")
    failed = _strings(failed_checks, "failed checks", allow_empty=False)
    known = _task_check_texts(task)
    if any(check not in known for check in failed):
        raise ValueError("repair check is outside the task checks")
    repaired = deepcopy(task)
    repaired["repair_gaps"] = [
        {"name": "criterion:" + check, "reason": "failed"} for check in failed
    ]
    repaired["repair_attempt"] = attempt
    return repaired


def repair_from_outcome(task, outcome):
    """Build a targeted repair for failed checks; never retry denials."""
    if not isinstance(outcome, dict):
        raise ValueError("malformed outcome")
    status = outcome.get("status")
    if status == "denied":
        raise ValueError("denied command is not repaired or retried")
    if status != "failed":
        raise ValueError("only a failed check can be repaired")
    failed = outcome.get("failed_checks")
    if failed is None:
        checks = outcome.get("checks")
        if isinstance(checks, dict):
            failed = [name for name, state in checks.items() if state == "failed"]
        elif isinstance(checks, list):
            failed = [
                row.get("name") or row.get("check")
                for row in checks
                if isinstance(row, dict) and row.get("status") == "failed"
            ]
    if not failed:
        raise ValueError("missing failed check evidence")
    prior = outcome.get("repair_attempt", 0)
    if type(prior) is not int or prior < 0:
        raise ValueError("invalid repair attempt")
    return targeted_repair(task, failed, attempt=prior + 1)


def summarize_outcomes(tasks, outcomes):
    """Summarize fixture outcomes without erasing accepted unaffected work."""
    plan = resource_plan(tasks)
    by_id = {entry["id"]: entry for entry in plan}
    if len(by_id) != len(plan):
        raise ValueError("duplicate task id")
    if outcomes is None:
        outcomes = {}
    if not isinstance(outcomes, dict):
        raise ValueError("outcomes must be a mapping")
    if any(ident not in by_id for ident in outcomes):
        raise ValueError("outcome for unknown task")
    details = {}
    for ident in by_id:
        raw = outcomes.get(ident, {"status": "pending"})
        if isinstance(raw, str):
            raw = {"status": raw}
        if not isinstance(raw, dict):
            raise ValueError("malformed task outcome")
        status = raw.get("status")
        if status not in OUTCOME_STATUSES:
            raise ValueError("invalid task outcome status")
        details[ident] = deepcopy(raw)
        details[ident]["status"] = status

    for ident in by_id:
        entry = by_id[ident]
        deps = entry["depends_on"]
        if any(dep not in by_id for dep in deps):
            raise ValueError("unknown dependency")
        status = details[ident]["status"]
        if status == "accepted":
            if any(details[dep]["status"] != "accepted" for dep in deps):
                raise ValueError("accepted task requires accepted prerequisites")
        elif status == "pending":
            unmet = [dep for dep in deps if details[dep]["status"] != "accepted"]
            if unmet:
                details[ident] = {
                    **details[ident],
                    "status": "blocked",
                    "reason": "dependency:" + unmet[0],
                }

    grouped = {status: [] for status in OUTCOME_STATUSES}
    for ident in by_id:
        grouped[details[ident]["status"]].append(ident)
    accepted = grouped["accepted"]
    if not grouped["pending"] and not any(
        grouped[name] for name in ("failed", "denied", "blocked", "cancelled")
    ):
        overall = "accepted"
    elif accepted and any(
        grouped[name] for name in ("failed", "denied", "blocked", "cancelled")
    ):
        overall = "partial"
    elif accepted and grouped["pending"]:
        overall = "pending"
    elif grouped["failed"]:
        overall = "failed"
    elif grouped["denied"] or grouped["blocked"]:
        overall = "blocked"
    elif grouped["pending"]:
        overall = "pending"
    else:
        overall = "cancelled"
    return {
        "status": overall,
        "accepted": accepted,
        "failed": grouped["failed"],
        "denied": grouped["denied"],
        "blocked": grouped["blocked"],
        "cancelled": grouped["cancelled"],
        "pending": grouped["pending"],
        "preserved": list(accepted),
        "repair_candidates": list(grouped["failed"]),
        "counts": {status: len(ids) for status, ids in grouped.items()},
        "tasks": details,
    }
