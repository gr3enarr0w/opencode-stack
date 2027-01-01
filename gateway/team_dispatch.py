#!/usr/bin/env python3
"""Opt-in bounded team dispatch for independent work.

Routine fixes stay in one session. When explicitly opted in, this helper runs
parallel read-only investigations or isolated writer edits with named owners,
wall-clock and token limits, cancellation, separate writer worktrees, disjoint
file ownership and one reconciled result. It also records elapsed time, tokens
and rework so a run can be compared with a solo baseline.

The module does not change OpenCode profiles, agents, permissions, plugins or
routing, and it never activates team dispatch on its own. Callers supply a
transport (a simulated fixture transport in tests, or a separately approved
native adapter later). Parallel writer worktrees are created through
``worktree_isolation``.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
import queue
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

try:
    from . import worktree_isolation
except ImportError:
    import worktree_isolation


OWNER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
SUPPORTED_KINDS = frozenset({"small_fix", "parallel_investigation", "parallel_writers"})
STOP_REASONS = frozenset({
    "cancelled", "timed_out", "budget_exceeded", "ownership_violation",
})


class TeamDispatchError(ValueError):
    """Base error for invalid or refused team dispatch requests."""


class InvalidDispatch(TeamDispatchError):
    """Raised when a request, assignment or transport result is malformed."""


class TeamNotOptedIn(TeamDispatchError):
    """Raised when team dispatch is requested without explicit opt-in."""


class OwnershipConflict(TeamDispatchError):
    """Raised when concurrent owners claim conflicting writable paths."""


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise InvalidDispatch(f"{label} must be non-empty text")
    return value


def _positive_seconds(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidDispatch(f"{label} must be a positive number of seconds")
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise InvalidDispatch(f"{label} must be a positive number of seconds")
    return value


def _nonnegative_seconds(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidDispatch(f"{label} must be a non-negative number of seconds")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise InvalidDispatch(f"{label} must be a non-negative number of seconds")
    return value


def _positive_int(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidDispatch(f"{label} must be a positive integer")
    return value


def _nonnegative_int(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidDispatch(f"{label} must be a non-negative integer")
    return value


def _paths(value, label):
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise InvalidDispatch(f"{label} must be a list of relative paths")
    try:
        return tuple(worktree_isolation.normalize_owned(list(value)))
    except ValueError as exc:
        raise InvalidDispatch(f"invalid {label}: {exc}") from exc


@dataclass(frozen=True)
class Assignment:
    """One named owner's bounded contribution to a dispatch request."""

    owner: str
    agent: str
    objective: str
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    timeout_seconds: float | None = None
    token_budget: int | None = None

    def __post_init__(self):
        owner = _text(self.owner, "owner")
        if not OWNER_PATTERN.fullmatch(owner):
            raise InvalidDispatch(
                "owner must be a short identifier using letters, digits, '.', '_' or '-'"
            )
        agent = _text(self.agent, "agent")
        objective = _text(self.objective, "objective")
        reads = _paths(self.reads, "reads")
        writes = _paths(self.writes, "writes")
        timeout = None
        if self.timeout_seconds is not None:
            timeout = _positive_seconds(self.timeout_seconds, "timeout_seconds")
        budget = None
        if self.token_budget is not None:
            budget = _positive_int(self.token_budget, "token_budget")
        object.__setattr__(self, "owner", owner)
        object.__setattr__(self, "agent", agent)
        object.__setattr__(self, "objective", objective)
        object.__setattr__(self, "reads", reads)
        object.__setattr__(self, "writes", writes)
        object.__setattr__(self, "timeout_seconds", timeout)
        object.__setattr__(self, "token_budget", budget)


@dataclass(frozen=True)
class DispatchRequest:
    """A small-fix solo request or an explicitly parallel team request."""

    kind: str
    objective: str
    assignments: tuple[Assignment, ...] = ()

    def __post_init__(self):
        if self.kind not in SUPPORTED_KINDS:
            raise InvalidDispatch(
                "kind must be one of: " + ", ".join(sorted(SUPPORTED_KINDS))
            )
        objective = _text(self.objective, "objective")
        if not isinstance(self.assignments, (list, tuple)):
            raise InvalidDispatch("assignments must be a list of Assignment entries")
        assignments = tuple(self.assignments)
        if any(not isinstance(item, Assignment) for item in assignments):
            raise InvalidDispatch("assignments must contain Assignment entries")
        owners = [item.owner for item in assignments]
        if len(set(owners)) != len(owners):
            raise InvalidDispatch("assignment owners must be unique")
        if self.kind == "small_fix":
            if len(assignments) != 1:
                raise InvalidDispatch("a small fix has exactly one solo assignment")
        else:
            if len(assignments) < 2:
                raise InvalidDispatch("parallel dispatch needs at least two named owners")
            if self.kind == "parallel_investigation":
                if any(item.writes for item in assignments):
                    raise InvalidDispatch(
                        "parallel investigation assignments must be read-only"
                    )
            if self.kind == "parallel_writers":
                if any(not item.writes for item in assignments):
                    raise InvalidDispatch(
                        "parallel writer assignments must declare owned write paths"
                    )
        object.__setattr__(self, "objective", objective)
        object.__setattr__(self, "assignments", assignments)


@dataclass(frozen=True)
class ChildRequest:
    """The bounded task passed to a transport for one named owner."""

    owner: str
    agent: str
    objective: str
    reads: tuple[str, ...]
    writes: tuple[str, ...]
    timeout_seconds: float
    token_budget: int
    workdir: Path | None
    worktree: dict | None
    cancel: threading.Event


@dataclass(frozen=True)
class ChildOutcome:
    """Validated result returned by a transport for one owner."""

    output: str = ""
    tokens: int = 0
    rework: int = 0
    changed_paths: tuple[str, ...] = ()
    session_id: str | None = None


@dataclass(frozen=True)
class ChildRecord:
    """Recorded outcome and transport-thread liveness at return for one owner."""

    owner: str
    agent: str
    status: str
    output: str
    elapsed_ms: int
    tokens: int
    rework: int
    changed_paths: tuple[str, ...]
    workdir: str | None
    worktree: dict | None
    session_id: str | None
    error: str | None
    transport_thread_alive_at_return: bool = False

    def as_dict(self):
        return {
            "owner": self.owner,
            "agent": self.agent,
            "status": self.status,
            "output": self.output,
            "elapsed_ms": self.elapsed_ms,
            "tokens": self.tokens,
            "rework": self.rework,
            "changed_paths": list(self.changed_paths),
            "workdir": self.workdir,
            "worktree": self.worktree,
            "session_id": self.session_id,
            "error": self.error,
            "transport_thread_alive_at_return": self.transport_thread_alive_at_return,
        }


@dataclass(frozen=True)
class DispatchResult:
    """One reconciled parent result plus bounded execution metrics."""

    mode: str
    team_launched: bool
    status: str
    stop_reason: str | None
    children: tuple[ChildRecord, ...]
    reconciled: dict
    metrics: dict

    def as_dict(self):
        return {
            "mode": self.mode,
            "team_launched": self.team_launched,
            "status": self.status,
            "stop_reason": self.stop_reason,
            "children": [child.as_dict() for child in self.children],
            "reconciled": self.reconciled,
            "metrics": self.metrics,
        }


def _coerce_outcome(raw):
    if isinstance(raw, ChildOutcome):
        output = raw.output
        tokens = raw.tokens
        rework = raw.rework
        changed = raw.changed_paths
        session_id = raw.session_id
    elif isinstance(raw, str):
        output, tokens, rework, changed, session_id = raw, 0, 0, (), None
    elif isinstance(raw, dict):
        output = raw.get("output", "")
        tokens = raw.get("tokens", 0)
        rework = raw.get("rework", 0)
        changed = raw.get("changed_paths", ())
        session_id = raw.get("session_id")
    else:
        raise InvalidDispatch("transport must return a string, mapping or ChildOutcome")
    if not isinstance(output, str):
        raise InvalidDispatch("transport output must be text")
    tokens = _nonnegative_int(tokens, "transport tokens")
    rework = _nonnegative_int(rework, "transport rework")
    changed = _paths(changed, "transport changed_paths")
    if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
        raise InvalidDispatch("transport session_id must be non-empty text or null")
    return ChildOutcome(
        output=output, tokens=tokens, rework=rework,
        changed_paths=changed, session_id=session_id,
    )


def _check_ownership(request):
    items = request.assignments
    for index, first in enumerate(items):
        for second in items[index + 1:]:
            first_writes = {path.casefold() for path in first.writes}
            second_writes = {path.casefold() for path in second.writes}
            first_reads = {path.casefold() for path in first.reads}
            second_reads = {path.casefold() for path in second.reads}
            if first_writes & (second_reads | second_writes) or first_reads & second_writes:
                overlap = sorted(
                    (first_writes & (second_reads | second_writes))
                    | (first_reads & second_writes)
                )
                raise OwnershipConflict(
                    f"owners {first.owner} and {second.owner} conflict on: "
                    + ", ".join(overlap)
                )


def select_mode(request, *, opt_in=False):
    """Return 'solo' or 'team'; team mode always requires explicit opt-in."""
    if not isinstance(request, DispatchRequest):
        raise InvalidDispatch("request must be a DispatchRequest")
    if not isinstance(opt_in, bool):
        raise InvalidDispatch("opt_in must be a boolean")
    _check_ownership(request)
    if request.kind == "small_fix":
        return "solo"
    if not opt_in:
        raise TeamNotOptedIn("parallel team dispatch requires explicit opt-in")
    return "team"


def _allocate_budgets(assignments, max_tokens):
    explicit = [item.token_budget for item in assignments]
    if all(value is None for value in explicit):
        share, remainder = divmod(max_tokens, len(assignments))
        if share <= 0:
            raise InvalidDispatch("max_tokens is too small to budget every owner")
        return [share + (1 if index < remainder else 0)
                for index in range(len(assignments))]
    if any(value is None for value in explicit):
        raise InvalidDispatch("set token_budget on every owner or on none")
    if sum(explicit) > max_tokens:
        raise InvalidDispatch("owner token budgets exceed max_tokens")
    return list(explicit)


@dataclass(frozen=True)
class _ChildPlan:
    assignment: Assignment
    timeout_seconds: float
    token_budget: int
    workdir: Path | None
    worktree: dict | None


def _default_worktree_factory(repo, destination, *, writer, owned, base, env):
    return worktree_isolation.create_writer_worktree(
        repo, destination, writer=writer, owned=owned, base=base, env=env,
    )


def _prepare_worktrees(request, *, repo, worktree_root, base, env, factory):
    root = Path(worktree_root).expanduser().absolute()
    prepared = {}
    for assignment in request.assignments:
        destination = root / assignment.owner
        try:
            record = factory(
                repo, destination, writer=assignment.owner,
                owned=list(assignment.writes), base=base, env=env,
            )
        except Exception as exc:
            raise TeamDispatchError(
                f"failed to create isolated worktree for {assignment.owner}: {exc}"
            ) from exc
        if not isinstance(record, dict) or not record.get("path"):
            raise TeamDispatchError(
                f"worktree factory returned no path for {assignment.owner}"
            )
        prepared[assignment.owner] = record
    return prepared


def _changed_path_violation(assignment, changed_paths):
    allowed = {path.casefold() for path in assignment.writes}
    for path in changed_paths:
        if path.casefold() not in allowed:
            if assignment.writes:
                return f"changed path outside ownership: {path}"
            return f"read-only owner changed path: {path}"
    return None


def _cancelled_records(plans, error="cancelled before launch"):
    return tuple(
        ChildRecord(
            owner=plan.assignment.owner,
            agent=plan.assignment.agent,
            status="cancelled",
            output="",
            elapsed_ms=0,
            tokens=0,
            rework=0,
            changed_paths=(),
            workdir=str(plan.workdir) if plan.workdir is not None else None,
            worktree=plan.worktree,
            session_id=None,
            error=error,
        )
        for plan in plans
    )


def _execute(plans, transport, *, max_tokens, run_seconds, external_cancel,
             cancel_grace_seconds):
    cancel = threading.Event()
    if external_cancel is not None and external_cancel.is_set():
        cancel.set()
        return _cancelled_records(plans), "cancelled"

    requests = [
        ChildRequest(
            owner=plan.assignment.owner,
            agent=plan.assignment.agent,
            objective=plan.assignment.objective,
            reads=plan.assignment.reads,
            writes=plan.assignment.writes,
            timeout_seconds=plan.timeout_seconds,
            token_budget=plan.token_budget,
            workdir=plan.workdir,
            worktree=plan.worktree,
            cancel=cancel,
        )
        for plan in plans
    ]
    results_queue = queue.Queue()

    def worker(index, request):
        started = time.monotonic()
        try:
            raw = transport(request)
            results_queue.put(
                (index, started, time.monotonic(), raw, None)
            )
        except Exception as exc:  # transport errors fail only their owner
            results_queue.put(
                (index, started, time.monotonic(), None,
                 f"{type(exc).__name__}: {exc}")
            )

    threads = []
    for index, request in enumerate(requests):
        thread = threading.Thread(
            target=worker, args=(index, request),
            name=f"team-dispatch-{request.owner}", daemon=True,
        )
        threads.append(thread)
    started_all = time.monotonic()
    run_deadline = started_all + run_seconds
    child_deadlines = [
        started_all + plan.timeout_seconds for plan in plans
    ]
    for thread in threads:
        thread.start()

    pending = set(range(len(plans)))
    raw_results = {}
    errors = {}
    status_overrides = {}
    finished_times = {}
    timed_out_indices = set()
    tokens_total = 0
    stop_reason = None
    stop_time = None
    grace_deadline = None

    def begin_stop(reason):
        nonlocal stop_reason, stop_time, grace_deadline
        if stop_reason is None:
            stop_reason = reason
            stop_time = time.monotonic()
        cancel.set()
        if grace_deadline is None:
            grace_deadline = stop_time + cancel_grace_seconds

    def process(item):
        nonlocal tokens_total
        index, child_started, child_finished, raw, error = item
        if index not in pending:
            return
        pending.remove(index)
        finished_times[index] = child_finished - child_started
        externally_cancelled = (
            stop_reason == "cancelled"
            or (external_cancel is not None and external_cancel.is_set())
        )
        if externally_cancelled and stop_reason is None:
            begin_stop("cancelled")
        deadline = min(run_deadline, child_deadlines[index])
        if child_finished > deadline and stop_reason in (None, "timed_out"):
            timed_out_indices.add(index)
            begin_stop("timed_out")
        if externally_cancelled or child_finished > deadline:
            if index in timed_out_indices:
                status_overrides[index] = "timed_out"
                errors[index] = "time limit exceeded"
            else:
                status_overrides[index] = "cancelled"
                errors[index] = "cancelled"
            return
        if stop_time is not None and child_finished > stop_time:
            if index in timed_out_indices:
                status_overrides[index] = "timed_out"
                errors[index] = "time limit exceeded"
            else:
                status_overrides[index] = "cancelled"
                errors[index] = "cancelled"
            return
        if error is not None:
            errors[index] = error
            return
        try:
            outcome = _coerce_outcome(raw)
        except InvalidDispatch as exc:
            errors[index] = str(exc)
            return
        plan = plans[index]
        violation = _changed_path_violation(
            plan.assignment, outcome.changed_paths,
        )
        if violation is not None:
            raw_results[index] = outcome
            errors[index] = violation
            status_overrides[index] = "failed"
            begin_stop("ownership_violation")
            return
        if outcome.tokens > plan.token_budget:
            raw_results[index] = outcome
            errors[index] = (
                f"token budget exceeded: {outcome.tokens} > {plan.token_budget}"
            )
            status_overrides[index] = "budget_exceeded"
            begin_stop("budget_exceeded")
            return
        if tokens_total + outcome.tokens > max_tokens:
            raw_results[index] = outcome
            errors[index] = (
                f"run token budget exceeded: "
                f"{tokens_total + outcome.tokens} > {max_tokens}"
            )
            status_overrides[index] = "budget_exceeded"
            begin_stop("budget_exceeded")
            return
        tokens_total += outcome.tokens
        raw_results[index] = outcome

    def drain_available():
        while True:
            try:
                item = results_queue.get_nowait()
            except queue.Empty:
                return
            process(item)

    try:
        while pending:
            drain_available()
            if not pending:
                break
            if (external_cancel is not None and external_cancel.is_set()
                    and stop_reason is None):
                begin_stop("cancelled")
            now = time.monotonic()
            if now >= run_deadline:
                timed_out_indices.update(pending)
                begin_stop("timed_out")
            for index in list(pending):
                if now >= child_deadlines[index]:
                    timed_out_indices.add(index)
                    begin_stop("timed_out")
            if stop_reason is not None and time.monotonic() >= grace_deadline:
                break
            if stop_reason is not None:
                wait = max(0.0, grace_deadline - time.monotonic())
            else:
                next_deadline = min(
                    [run_deadline] + [child_deadlines[i] for i in pending]
                )
                wait = max(0.0, next_deadline - time.monotonic())
            try:
                item = results_queue.get(timeout=min(wait, 0.05))
            except queue.Empty:
                continue
            process(item)
    finally:
        if pending:
            cancel.set()
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=0.01)

    finished_fallback = time.monotonic()
    records = []
    for index, plan in enumerate(plans):
        outcome = raw_results.get(index)
        if index in pending:
            if index in timed_out_indices:
                status = "timed_out"
                error = "time limit exceeded"
            elif stop_reason == "cancelled":
                status = "cancelled"
                error = "cancelled"
            else:
                status = "cancelled"
                error = stop_reason or "cancelled"
            elapsed_ms = int(round((finished_fallback - started_all) * 1000))
            output = ""
            tokens = rework = 0
            changed = ()
            session_id = None
        elif index in errors:
            status = status_overrides.get(index, "failed")
            error = errors[index]
            elapsed_ms = int(round(finished_times.get(index, 0.0) * 1000))
            output = ""
            tokens = outcome.tokens if outcome is not None else 0
            rework = outcome.rework if outcome is not None else 0
            changed = outcome.changed_paths if outcome is not None else ()
            session_id = outcome.session_id if outcome is not None else None
        else:
            status = "completed"
            error = None
            elapsed_ms = int(round(finished_times.get(index, 0.0) * 1000))
            output = outcome.output if outcome is not None else ""
            tokens = outcome.tokens if outcome is not None else 0
            rework = outcome.rework if outcome is not None else 0
            changed = outcome.changed_paths if outcome is not None else ()
            session_id = outcome.session_id if outcome is not None else None
        records.append(ChildRecord(
            owner=plan.assignment.owner,
            agent=plan.assignment.agent,
            status=status,
            output=output,
            elapsed_ms=elapsed_ms,
            tokens=tokens,
            rework=rework,
            changed_paths=changed,
            workdir=str(plan.workdir) if plan.workdir is not None else None,
            worktree=plan.worktree,
            session_id=session_id,
            error=error,
            transport_thread_alive_at_return=threads[index].is_alive(),
        ))
    return tuple(records), stop_reason


def _build_result(*, mode, team_launched, records, stop_reason,
                  started, max_seconds, max_tokens):
    if stop_reason in {"cancelled", "timed_out", "budget_exceeded"}:
        status = stop_reason
    elif stop_reason is not None:
        status = "failed"
    else:
        statuses = {record.status for record in records}
        if statuses <= {"completed"}:
            status = "completed"
        elif "completed" in statuses:
            status = "partial"
        else:
            status = "failed"
    completed = [record for record in records if record.status == "completed"]
    reconciled = {
        "status": status,
        "output": "\n".join(
            f"[{record.owner}] {record.output}"
            for record in completed if record.output
        ),
        "completed_owners": [record.owner for record in completed],
        "failed_owners": [
            record.owner for record in records if record.status == "failed"
        ],
        "cancelled_owners": [
            record.owner for record in records if record.status == "cancelled"
        ],
        "timed_out_owners": [
            record.owner for record in records if record.status == "timed_out"
        ],
        "budget_exceeded_owners": [
            record.owner for record in records
            if record.status == "budget_exceeded"
        ],
        "live_transport_owners": [
            record.owner for record in records
            if record.transport_thread_alive_at_return
        ],
        "changed_paths": {
            record.owner: list(record.changed_paths)
            for record in completed if record.changed_paths
        },
        "writer_changes": {
            record.owner: {
                "workdir": record.workdir,
                "changed_paths": list(record.changed_paths),
                "worktree": record.worktree,
            }
            for record in completed if record.worktree is not None
        },
    }
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    metrics = {
        "elapsed_ms": elapsed_ms,
        "tokens": sum(record.tokens for record in records),
        "rework": sum(record.rework for record in records),
        "child_count": len(records),
        "completed_count": len(completed),
        "limits": {
            "max_seconds": max_seconds,
            "max_tokens": max_tokens,
        },
        "children": {
            record.owner: {
                "status": record.status,
                "elapsed_ms": record.elapsed_ms,
                "tokens": record.tokens,
                "rework": record.rework,
            }
            for record in records
        },
    }
    return DispatchResult(
        mode=mode,
        team_launched=team_launched,
        status=status,
        stop_reason=stop_reason,
        children=records,
        reconciled=reconciled,
        metrics=metrics,
    )


def dispatch(request, *, transport, opt_in=False, max_seconds=30.0,
             max_tokens=10000, repo=None, worktree_root=None, base="HEAD",
             env=None, worktree_factory=None, cancel_event=None,
             cancel_grace_seconds=0.25):
    """Run one solo fix or explicitly opted-in bounded parallel dispatch."""
    if not isinstance(request, DispatchRequest):
        raise InvalidDispatch("request must be a DispatchRequest")
    if not callable(transport):
        raise InvalidDispatch("transport must be callable")
    max_seconds = _positive_seconds(max_seconds, "max_seconds")
    max_tokens = _positive_int(max_tokens, "max_tokens")
    cancel_grace_seconds = _nonnegative_seconds(
        cancel_grace_seconds, "cancel_grace_seconds",
    )
    mode = select_mode(request, opt_in=opt_in)
    budgets = _allocate_budgets(request.assignments, max_tokens)
    started = time.monotonic()
    if cancel_event is not None and cancel_event.is_set():
        plans = [
            _ChildPlan(
                assignment=assignment,
                timeout_seconds=min(
                    assignment.timeout_seconds
                    if assignment.timeout_seconds is not None
                    else max_seconds,
                    max_seconds,
                ),
                token_budget=budgets[index],
                workdir=Path(repo) if repo is not None else None,
                worktree=None,
            )
            for index, assignment in enumerate(request.assignments)
        ]
        return _build_result(
            mode=mode, team_launched=False,
            records=_cancelled_records(plans),
            stop_reason="cancelled", started=started,
            max_seconds=max_seconds, max_tokens=max_tokens,
        )
    worktree_map = {}
    if mode == "team" and request.kind == "parallel_writers":
        if repo is None or worktree_root is None:
            raise InvalidDispatch(
                "parallel writers require repo and worktree_root"
            )
        factory = worktree_factory or _default_worktree_factory
        worktree_map = _prepare_worktrees(
            request, repo=repo, worktree_root=worktree_root, base=base,
            env=env, factory=factory,
        )
    plans = []
    for index, assignment in enumerate(request.assignments):
        timeout_seconds = min(
            assignment.timeout_seconds
            if assignment.timeout_seconds is not None
            else max_seconds,
            max_seconds,
        )
        worktree = None
        if mode == "team" and request.kind == "parallel_writers":
            worktree = worktree_map[assignment.owner]
            workdir = Path(worktree["path"])
        elif repo is not None:
            workdir = Path(repo)
        else:
            workdir = None
        plans.append(_ChildPlan(
            assignment=assignment,
            timeout_seconds=timeout_seconds,
            token_budget=budgets[index],
            workdir=workdir,
            worktree=worktree,
        ))
    records, stop_reason = _execute(
        plans, transport,
        max_tokens=max_tokens,
        run_seconds=max_seconds,
        external_cancel=cancel_event,
        cancel_grace_seconds=cancel_grace_seconds,
    )
    return _build_result(
        mode=mode,
        team_launched=mode == "team",
        records=records,
        stop_reason=stop_reason,
        started=started,
        max_seconds=max_seconds,
        max_tokens=max_tokens,
    )


_ANSI_PATTERN = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_TUI_TERMS = (
    "child session", "parent session", "parent", "session", "child",
    "team", "peer", "board", "owner", "worktree",
)
_TUI_NEGATIONS = ("no", "not", "none", "absent", "missing", "without")
_TUI_NAVIGATION_TERMS = (
    "navigate", "next child", "previous child", "session list",
    "switch session",
)


def _tui_lines(rendered):
    if not isinstance(rendered, str):
        raise InvalidDispatch("rendered TUI observation must be text")
    text = _ANSI_PATTERN.sub("", rendered).replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        lowered = line.lower()
        positive = not any(
            re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", lowered)
            for word in _TUI_NEGATIONS
        )
        lines.append((line, lowered, positive))
    return text, lines


def _session_binding(table, session_id):
    if not isinstance(table, Mapping):
        return None
    binding = table.get(session_id)
    return binding if isinstance(binding, Mapping) else None


def _binding_owner(binding):
    if not isinstance(binding, Mapping):
        return None
    owner = binding.get("owner")
    if isinstance(owner, str) and owner.strip():
        return owner.strip()
    return None


def _binding_worktree(binding):
    if not isinstance(binding, Mapping):
        return None
    for key in ("worktree", "workdir", "path"):
        value = binding.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, Mapping):
            nested = value.get("path")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return None


def _state_text(state):
    if not isinstance(state, Mapping):
        return None
    for key in ("text", "rendered", "screen", "visible_state"):
        value = state.get(key)
        if isinstance(value, str):
            return value
    parts = []
    for key in ("session_id", "sessionID", "owner", "worktree", "workdir", "label", "title"):
        value = state.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value)
    return "\n".join(parts) or None


def _binding_matches_text(visible_text, session_id, binding):
    if not isinstance(visible_text, str) or not visible_text:
        return False
    owner = _binding_owner(binding)
    worktree = _binding_worktree(binding)
    lowered = visible_text.lower()
    if owner and not re.search(r"\b" + re.escape(owner.lower()) + r"\b", lowered):
        return False
    if worktree:
        if worktree not in visible_text and Path(worktree).name.lower() not in lowered:
            return False
    if not owner and not worktree and session_id not in visible_text:
        return False
    return True


def _matches_for_session(session_id, binding, rendered, lines, visible_states,
                         visible_state, receipts):
    def match_view(item, *, receipt_bound=False):
        if not isinstance(item, Mapping):
            return False
        sid = item.get("session_id") or item.get("sessionID")
        if sid not in (None, "", session_id):
            return False
        if not receipt_bound and sid in (None, "") and _binding_owner(item) in (None, ""):
            if session_id not in (_state_text(item) or ""):
                return False
        return _binding_matches_text(_state_text(item), session_id, binding)

    if receipts:
        return any(
            (receipt.get("session_id") or receipt.get("sessionID")) == session_id
            and match_view(receipt.get("visible_state"), receipt_bound=True)
            for receipt in receipts if isinstance(receipt, Mapping)
        )
    if visible_state is not None:
        items = [visible_state] if isinstance(visible_state, Mapping) else (
            list(visible_state) if isinstance(visible_state, (list, tuple)) else []
        )
        return any(match_view(item) for item in items)
    if visible_states:
        return any(match_view(item) for item in visible_states)
    if binding:
        positive = "\n".join(line for line, _low, ok in lines if ok)
        return _binding_matches_text(positive, session_id, binding)
    return False


def summarize_tui_navigation(rendered, *, parent_session_ids=(), child_session_ids=(),
                             session_bindings=None, visible_states=None,
                             visible_state=None, matched_receipts=None):
    """Record only navigation evidence visible in rendered screens or receipts.

    Without bindings this keeps the observation-only summary. With
    ``session_bindings`` (session ID to expected owner/worktree), a known
    parent or child only counts when its view text shows that session ID and
    the bound owner and worktree. ``visible_states`` and ``matched_receipts``
    can supply separately captured views; a mismatched view is never credited.
    """
    parent_ids = [item for item in parent_session_ids if isinstance(item, str) and item]
    child_ids = [item for item in child_session_ids if isinstance(item, str) and item]
    text, lines = _tui_lines(rendered)
    lowered = text.lower()
    matched_terms = [term for term in _TUI_TERMS if term in lowered]
    positive_lines = [low for _line, low, ok in lines if ok]
    positive_text = "\n".join(positive_lines)
    positive_terms = [
        term for term in _TUI_TERMS
        if re.search(r"\b" + re.escape(term) + r"\b", positive_text)
    ]
    parent_id_seen = any(session_id in text for session_id in parent_ids)
    child_id_seen = any(session_id in text for session_id in child_ids)
    parent_visible = bool(
        parent_id_seen
        or ("parent" in positive_terms and "session" in positive_terms)
    )
    child_visible = bool(
        child_id_seen
        or "child session" in positive_terms
        or ("child" in positive_terms and "session" in positive_terms)
    )
    team_visibility_observed = bool(
        {"team", "peer", "board", "owner", "worktree"} & set(positive_terms)
    )
    navigation_observed = any(term in positive_text for term in _TUI_NAVIGATION_TERMS)

    states = list(visible_states) if isinstance(visible_states, (list, tuple)) else []
    receipts = list(matched_receipts) if isinstance(matched_receipts, (list, tuple)) else []

    bindings = session_bindings if isinstance(session_bindings, Mapping) else {}
    parent_matches = {}
    child_matches = {}
    for session_id in parent_ids:
        binding = _session_binding(bindings, session_id)
        if binding is not None:
            parent_matches[session_id] = _matches_for_session(
                session_id, binding, text, lines, states,
                visible_state, receipts,
            )
    for session_id in child_ids:
        binding = _session_binding(bindings, session_id)
        if binding is not None:
            child_matches[session_id] = _matches_for_session(
                session_id, binding, text, lines, states,
                visible_state, receipts,
            )

    if parent_matches:
        parent_visible = all(parent_matches.values())
    if child_matches:
        child_visible = all(child_matches.values())

    ownership_matches = []
    for session_id in parent_ids + child_ids:
        binding = _session_binding(bindings, session_id)
        if binding is None:
            continue
        owner = _binding_owner(binding)
        worktree = _binding_worktree(binding)
        if not owner and not worktree:
            continue
        matched = (
            parent_matches.get(session_id)
            if session_id in parent_ids else child_matches.get(session_id)
        )
        if matched:
            ownership_matches.append({
                "session_id": session_id,
                "owner": owner,
                "worktree": worktree,
            })

    if bindings:
        team_visibility_observed = bool(
            (parent_matches or child_matches)
            and child_matches
            and all(child_matches.values())
            and (not parent_matches or all(parent_matches.values()))
        )

    parent_bound = bool(parent_matches) and all(parent_matches.values())
    child_bound = bool(child_matches) and all(child_matches.values())
    child_driven = bool(
        child_visible
        and (navigation_observed or child_bound)
        and (not child_matches or child_bound)
    )
    if parent_matches:
        parent_driven_ok = parent_bound
    else:
        parent_driven_ok = parent_visible
    team_driven = bool(
        team_visibility_observed
        and parent_visible
        and parent_driven_ok
        and child_visible
        and child_driven
    )
    excerpt = " | ".join(line.strip() for line in text.splitlines() if line.strip())
    return {
        "rendered_chars": len(rendered),
        "excerpt": excerpt[:500],
        "matched_terms": matched_terms,
        "positive_terms": positive_terms,
        "parent_session_ids": parent_ids,
        "child_session_ids": child_ids,
        "ownership_matches": ownership_matches,
        "parent_visible": parent_visible,
        "child_visible": child_visible,
        "team_visibility_observed": team_visibility_observed,
        "navigation_controls_observed": navigation_observed,
        "child_navigation_driven": child_driven,
        "team_visibility_driven": team_driven,
    }


def compare_to_solo_baseline(team_result, solo_result):
    """Record elapsed time, tokens, rework and child count against a solo run."""
    def metrics_of(value, label):
        if isinstance(value, DispatchResult):
            return value.metrics
        if isinstance(value, dict) and {"elapsed_ms", "tokens", "rework"} <= set(value):
            return value
        raise InvalidDispatch(f"{label} must be a DispatchResult or metrics mapping")

    team = metrics_of(team_result, "team_result")
    solo = metrics_of(solo_result, "solo_result")
    keys = ("elapsed_ms", "tokens", "rework", "child_count")
    team_values = {key: team.get(key) for key in keys}
    solo_values = {key: solo.get(key) for key in keys}
    delta = {}
    for key in keys:
        if team_values[key] is None or solo_values[key] is None:
            delta[key] = None
        else:
            delta[key] = team_values[key] - solo_values[key]
    return {
        "team": team_values,
        "solo": solo_values,
        "delta": delta,
        "solo_source": "supplied baseline",
    }
