"""Execute matched direct/orchestrated Auto delivery tasks on local fixtures (#163).

The default mode runs bundled equivalent local tasks in isolated temporary
workspaces with a deterministic scripted fixture service. It makes no inference
call and no network request. Each arm receives identical starting files and an
outcome-only prompt. Independent executable acceptance checks (criteria and
separate held-out examples) run in isolated subprocesses with a sanitized
environment after each delivery. Failed, blocked and missing outcomes are
retained and passed to validate_delivery_comparison.check_document; the report
is structural evidence only and establishes no model quality, cost,
subscription savings, live-service result or readiness.

Live-local and hosted observation kinds are refused unless explicitly opted in
with an operator-supplied runner command. Automatic tests use fixtures only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import MappingProxyType

try:
    from .delivery_accounting import TIERS
    from .validate_delivery_comparison import (
        ARMS,
        EVIDENCE_KINDS,
        SCENARIOS,
        check_document,
    )
except ImportError:  # Direct discovery from gateway/.
    from delivery_accounting import TIERS
    from validate_delivery_comparison import (
        ARMS,
        EVIDENCE_KINDS,
        SCENARIOS,
        check_document,
    )

SCOPE = "matched-delivery-execution"
SCHEMA_VERSION = 1
DEFAULT_EVIDENCE_KIND = "scripted_fixture"
PROMPT_MODE = "outcome_only"
CHECK_TIMEOUT = 10
MAX_CHECK_TIMEOUT = 60
RUNNER_TIMEOUT = 120
MAX_RUNNER_TIMEOUT = 600
MAX_FILES = 32
MAX_FILE_BYTES = 64 * 1024
MAX_PROMPT_BYTES = 32 * 1024
MAX_CHECK_BYTES = 64 * 1024
MAX_RUNNER_OUTPUT = 1024 * 1024
CHECK_FILE = "_delivery_check.py"
MONEY_FIELDS = (
    "recorded_cost_usd",
    "allowance_usd",
    "billed_usd",
    "list_cost_usd",
)
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,47}")
CHECK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}")
PATH_SEGMENT = re.compile(r"[A-Za-z0-9._-]+")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SAFE_ERROR = re.compile(r"[a-z][a-z0-9_]{0,63}")
USAGE = (
    "usage: delivery_comparison_harness.py "
    "[--live-local | --hosted] [--opt-in-live] [--runner PATH] "
    "[--pass-env NAME]... [--check-timeout SECONDS] "
    "[--runner-timeout SECONDS] [--output FILE]"
)
NOTE = (
    "Matched direct/orchestrated execution on equivalent local tasks. Scripted "
    "fixture mode makes no inference call or network request and emits synthetic "
    "accounting. Live-local and hosted observation kinds require explicit opt-in "
    "and an operator-supplied runner command. Acceptance checks run "
    "independently in isolated temporary subprocesses with sanitized "
    "environments. Failed, blocked and missing outcomes remain in the evidence "
    "and validation report. A structurally valid report establishes no model "
    "quality, cost, subscription savings, live-service result or readiness."
)


class HarnessError(ValueError):
    """A fixed harness rejection code that never echoes input contents."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class RunnerError(RuntimeError):
    """A fixed runner failure code recorded as a missing outcome."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Check:
    id: str
    code: str


@dataclass(frozen=True)
class Task:
    task_id: str
    scenario: str
    prompt: str
    files: Mapping[str, str]
    criteria: tuple[Check, ...]
    held_out: tuple[Check, ...]


@dataclass(frozen=True)
class DeliveryRequest:
    task_id: str
    scenario: str
    arm: str
    prompt: str
    starting_files: Mapping[str, str]
    workspace: Path


@dataclass(frozen=True)
class ArmOutcome:
    changes: Mapping[str, str] | None = None
    first_changes: Mapping[str, str] | None = None
    receipts: tuple = ()
    usage: tuple = ()
    blocked: bool = False


@dataclass(frozen=True)
class ScriptedPlan:
    changes: Mapping[str, str]
    first_changes: Mapping[str, str] | None = None
    tier: str = "MEDIUM"
    output_tokens: int = 20
    seconds: float = 0.5
    retry: bool = False


def _require(condition, code):
    if not condition:
        raise HarnessError(code)


def _valid_path(path):
    if type(path) is not str or not 0 < len(path) <= 128:
        return False
    if path.startswith("/") or "\\" in path:
        return False
    return all(
        part and part not in (".", "..", CHECK_FILE)
        and PATH_SEGMENT.fullmatch(part)
        for part in path.split("/")
    )


def _file_map(value, code, allow_empty):
    _require(
        isinstance(value, Mapping)
        and (allow_empty or bool(value))
        and len(value) <= MAX_FILES,
        code,
    )
    result = {}
    for path, content in value.items():
        _require(_valid_path(path) and path != CHECK_FILE, code)
        _require(
            type(content) is str
            and len(content) <= MAX_FILE_BYTES
            and "\x00" not in content,
            code,
        )
        result[path] = content
    paths = set(result)
    for path in paths:
        parts = path.split("/")
        for index in range(1, len(parts)):
            _require("/".join(parts[:index]) not in paths, code)
    return result


def _merge_files(starting, changes):
    merged = dict(starting)
    merged.update(changes)
    _require(len(merged) <= MAX_FILES, "invalid_file_tree")
    paths = set(merged)
    for path in paths:
        parts = path.split("/")
        for index in range(1, len(parts)):
            _require("/".join(parts[:index]) not in paths, "invalid_file_tree")
    return merged


def _validate_checks(value, code):
    _require(isinstance(value, (list, tuple)) and bool(value), code)
    seen = set()
    for check in value:
        _require(isinstance(check, Check), code)
        _require(
            type(check.id) is str
            and CHECK_NAME.fullmatch(check.id) is not None
            and check.id not in seen,
            code,
        )
        _require(
            type(check.code) is str
            and 0 < len(check.code) <= MAX_CHECK_BYTES
            and "\x00" not in check.code,
            code,
        )
        seen.add(check.id)


def _namespaced(task_id, kind, name):
    return f"{task_id}/{kind}/{name}"


def _canonical_sha256(prefix, value):
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    return hashlib.sha256(prefix.encode("ascii") + b"\0" + raw).hexdigest()


def _validated_task(task):
    _require(isinstance(task, Task), "invalid_task")
    _require(
        type(task.task_id) is str and SAFE_NAME.fullmatch(task.task_id) is not None,
        "invalid_task_id",
    )
    _require(
        type(task.scenario) is str and task.scenario in SCENARIOS,
        "invalid_scenario",
    )
    _require(
        type(task.prompt) is str
        and bool(task.prompt.strip())
        and len(task.prompt.encode("utf-8")) <= MAX_PROMPT_BYTES
        and "\x00" not in task.prompt,
        "invalid_prompt",
    )
    files = _file_map(task.files, "invalid_starting_files", False)
    _validate_checks(task.criteria, "invalid_criteria")
    _validate_checks(task.held_out, "invalid_held_out")
    criteria = [
        (_namespaced(task.task_id, "criterion", check.id), check.code)
        for check in task.criteria
    ]
    held_out = [
        (_namespaced(task.task_id, "held-out", check.id), check.code)
        for check in task.held_out
    ]
    names = [name for name, _ in criteria]
    names.extend(name for name, _ in held_out)
    _require(len(set(names)) == len(names), "overlapping_check_names")
    return {
        "task": task,
        "files": files,
        "criteria": list(task.criteria),
        "held_out": list(task.held_out),
        "criteria_names": [name for name, _ in criteria],
        "held_out_names": [name for name, _ in held_out],
        "all_names": names,
        "starting_digest": _canonical_sha256("starting_files", files),
        "prompt_digest": hashlib.sha256(
            b"prompt\0" + task.prompt.encode("utf-8")
        ).hexdigest(),
        "acceptance_digest": _canonical_sha256(
            "acceptance", {"criteria": criteria, "held_out": held_out}
        ),
    }


def _sanitized_env(home, temp):
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "TMPDIR": str(temp),
        "LANG": "C",
        "LC_ALL": "C",
    }


def _write_tree(root, mapping):
    root_resolved = root.resolve()
    for relative, content in mapping.items():
        target = root / relative
        current = root
        for part in relative.split("/")[:-1]:
            current = current / part
            _require(not current.is_symlink(), "invalid_file_tree")
        _require(not target.is_symlink(), "invalid_file_tree")
        try:
            resolved = target.resolve()
            _require(
                resolved == root_resolved or root_resolved in resolved.parents,
                "invalid_file_tree",
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except HarnessError:
            raise
        except OSError:
            raise HarnessError("invalid_file_tree") from None


def _run_check(code, files, timeout):
    with tempfile.TemporaryDirectory(prefix="delivery-check-") as folder:
        root = Path(folder)
        grading = root / "grading"
        home = root / "home"
        temp = root / "temp"
        for path in (grading, home, temp):
            path.mkdir()
        _write_tree(grading, files)
        check_path = grading / CHECK_FILE
        try:
            with check_path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(code)
        except OSError:
            raise HarnessError("check_setup_failed") from None
        runner = (
            "import os, runpy, sys\n"
            "sys.path.insert(0, os.getcwd())\n"
            f"runpy.run_path({CHECK_FILE!r}, run_name='__main__')\n"
        )
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", runner],
                cwd=str(grading),
                env=_sanitized_env(home, temp),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "timeout"
        except OSError:
            raise HarnessError("check_setup_failed") from None
        return "passed" if result.returncode == 0 else "failed"


def _evaluate_task(info, files, timeout):
    task = info["task"]
    criteria = [
        (
            _namespaced(task.task_id, "criterion", check.id),
            _run_check(check.code, files, timeout),
        )
        for check in info["criteria"]
    ]
    held_out = [
        (
            _namespaced(task.task_id, "held-out", check.id),
            _run_check(check.code, files, timeout),
        )
        for check in info["held_out"]
    ]
    return {"criteria": criteria, "held_out": held_out}


def _all_passed(evaluation):
    entries = evaluation["criteria"] + evaluation["held_out"]
    return all(status == "passed" for _, status in entries)


def _check_summary(entries):
    return {
        "total": len(entries),
        "passed": sum(status == "passed" for _, status in entries),
        "failed": sum(status == "failed" for _, status in entries),
        "timeout": sum(status == "timeout" for _, status in entries),
    }


def _evaluation_summary(evaluation):
    return {
        "criteria": _check_summary(evaluation["criteria"]),
        "held_out": _check_summary(evaluation["held_out"]),
    }


def _json_rows(rows):
    _require(isinstance(rows, (list, tuple)), "invalid_rows")
    try:
        text = json.dumps(list(rows), allow_nan=False)
        normalized = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        raise HarnessError("invalid_rows") from None
    _require(
        isinstance(normalized, list)
        and all(isinstance(row, dict) for row in normalized),
        "invalid_rows",
    )
    return normalized


def _finite_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_accounting_rows(rows, *, usage):
    for row in rows:
        if not usage:
            continue
        if "response_time_seconds" in row and row["response_time_seconds"] is not None:
            seconds = row["response_time_seconds"]
            if not _finite_number(seconds) or seconds < 0:
                return False
        for field in MONEY_FIELDS:
            value = row.get(field)
            if type(value) in (int, float) and not _finite_number(value):
                return False
    return True


def _coerce_outcome(raw):
    if raw is None:
        return None, None
    if not isinstance(raw, ArmOutcome) or type(raw.blocked) is not bool:
        return None, "runner_invalid"
    try:
        receipts = _json_rows(raw.receipts)
        usage = _json_rows(raw.usage)
    except HarnessError:
        return None, "runner_invalid"
    if not _valid_accounting_rows(receipts, usage=False) or not (
        _valid_accounting_rows(usage, usage=True)
    ):
        return None, "invalid_accounting"
    if raw.blocked:
        return {"blocked": True, "receipts": receipts, "usage": usage}, None
    try:
        changes = _file_map(raw.changes, "invalid_changes", True)
        first_changes = (
            None
            if raw.first_changes is None
            else _file_map(raw.first_changes, "invalid_changes", True)
        )
    except HarnessError:
        return None, "invalid_changes"
    return {
        "blocked": False,
        "changes": changes,
        "first_changes": first_changes,
        "receipts": receipts,
        "usage": usage,
    }, None


def _outcome_document(info, first_pass, final_acceptance, missed, receipts, usage):
    return {
        "starting_files_digest": info["starting_digest"],
        "prompt_digest": info["prompt_digest"],
        "acceptance_digest": info["acceptance_digest"],
        "first_pass": first_pass,
        "final_acceptance": final_acceptance,
        "missed_defects": missed,
        "receipts": receipts,
        "usage": usage,
    }


def _missing_execution(task, arm, error):
    return {
        "task_id": task.task_id,
        "scenario": task.scenario,
        "arm": arm,
        "outcome": "missing",
        "error": error,
        "first_pass": None,
        "final_acceptance": None,
        "missed_defects": None,
        "first_pass_checks": None,
        "final_checks": None,
        "failed_checks": [],
    }


def _execute_arm(info, arm, runner, timeout):
    task = info["task"]
    with tempfile.TemporaryDirectory(prefix="delivery-comparison-") as folder:
        root = Path(folder)
        workspace = root / "workspace"
        home = root / "home"
        temp = root / "temp"
        for path in (workspace, home, temp):
            path.mkdir()
        _write_tree(workspace, info["files"])
        request = DeliveryRequest(
            task_id=task.task_id,
            scenario=task.scenario,
            arm=arm,
            prompt=task.prompt,
            starting_files=MappingProxyType(dict(info["files"])),
            workspace=workspace,
        )
        raw, error = None, None
        try:
            raw = runner(request)
        except RunnerError as exc:
            if isinstance(exc.code, str) and SAFE_ERROR.fullmatch(exc.code):
                error = exc.code
            else:
                error = "runner_error"
        except Exception:
            error = "runner_error"
        if error is not None:
            return None, _missing_execution(task, arm, error)
        normalized, code = _coerce_outcome(raw)
        if code is not None:
            return None, _missing_execution(task, arm, code)
        if normalized is None:
            return None, _missing_execution(task, arm, "missing_outcome")
        receipts, usage = normalized["receipts"], normalized["usage"]
        if normalized["blocked"]:
            outcome = _outcome_document(
                info, "blocked", "blocked", None, receipts, usage
            )
            execution = {
                "task_id": task.task_id,
                "scenario": task.scenario,
                "arm": arm,
                "outcome": "blocked",
                "error": None,
                "first_pass": "blocked",
                "final_acceptance": "blocked",
                "missed_defects": None,
                "first_pass_checks": None,
                "final_checks": None,
                "failed_checks": [],
            }
            return outcome, execution
        changes = normalized["changes"]
        first_changes = (
            changes if normalized["first_changes"] is None
            else normalized["first_changes"]
        )
        try:
            final_files = _merge_files(info["files"], changes)
            first_files = _merge_files(info["files"], first_changes)
        except HarnessError:
            return None, _missing_execution(task, arm, "invalid_changes")
        final = _evaluate_task(info, final_files, timeout)
        first = final if first_files == final_files else _evaluate_task(
            info, first_files, timeout
        )
        first_pass = "passed" if _all_passed(first) else "failed"
        accepted = _all_passed(final)
        final_acceptance = "accepted" if accepted else "rejected"
        failed_checks = [
            name
            for name, status in final["criteria"] + final["held_out"]
            if status != "passed"
        ]
        missed = len(failed_checks)
        outcome = _outcome_document(
            info, first_pass, final_acceptance, missed, receipts, usage
        )
        execution = {
            "task_id": task.task_id,
            "scenario": task.scenario,
            "arm": arm,
            "outcome": "present",
            "error": None,
            "first_pass": first_pass,
            "final_acceptance": final_acceptance,
            "missed_defects": missed,
            "first_pass_checks": _evaluation_summary(first),
            "final_checks": _evaluation_summary(final),
            "failed_checks": failed_checks,
        }
        return outcome, execution


class ScriptedService:
    """Isolated local fixture service that returns plan changes and synthetic rows."""

    def __init__(self, plans=None, *, seed="scripted-fixture"):
        source = DEFAULT_SCRIPTED_PLANS if plans is None else plans
        _require(isinstance(source, Mapping), "invalid_plans")
        _require(
            type(seed) is str and 0 < len(seed) <= 128 and "\x00" not in seed,
            "invalid_seed",
        )
        checked = {}
        for key, plan in source.items():
            _require(
                isinstance(key, tuple)
                and len(key) == 2
                and type(key[0]) is str
                and key[0]
                and key[1] in ARMS,
                "invalid_plans",
            )
            _require(isinstance(plan, ScriptedPlan), "invalid_plans")
            _file_map(plan.changes, "invalid_plans", True)
            if plan.first_changes is not None:
                _file_map(plan.first_changes, "invalid_plans", True)
            _require(plan.tier in TIERS, "invalid_plans")
            _require(
                type(plan.output_tokens) is int
                and 0 <= plan.output_tokens <= 1_000_000,
                "invalid_plans",
            )
            _require(
                type(plan.seconds) in (int, float)
                and _finite_number(plan.seconds)
                and 0 <= plan.seconds <= 3600,
                "invalid_plans",
            )
            _require(type(plan.retry) is bool, "invalid_plans")
            checked[key] = plan
        self._plans = checked
        self._seed = seed

    def __call__(self, request):
        plan = self._plans.get((request.task_id, request.arm))
        if plan is None:
            return None
        receipts, usage = _scripted_accounting(
            request.task_id, request.arm, plan, self._seed
        )
        return ArmOutcome(
            changes=dict(plan.changes),
            first_changes=(
                None if plan.first_changes is None else dict(plan.first_changes)
            ),
            receipts=tuple(receipts),
            usage=tuple(usage),
        )


def _scripted_accounting(task_id, arm, plan, seed):
    def ident(label, size):
        return hashlib.sha256(
            f"{seed}\0{label}".encode("utf-8")
        ).hexdigest()[:size]

    parent = ident(f"{task_id}:parent", 32)
    task_uid = ident(f"{task_id}:task", 32)
    if arm == "direct":
        roles = (("direct", plan.tier, plan.output_tokens, plan.seconds),)
    else:
        roles = (
            ("planning", "COMPLEX", 4, 0.2),
            ("worker", plan.tier, plan.output_tokens, plan.seconds),
        )
    retry_role = "direct" if arm == "direct" else "worker"
    receipts, usage = [], []
    for role, tier, output, seconds in roles:
        dispatch = ident(f"{task_id}:{arm}:{role}:dispatch", 32)
        receipt = {
            "dispatch": dispatch,
            "assignment": dispatch,
            "parent": parent,
            "task": task_uid,
            "responsibility": role,
        }
        receipts.append(receipt)

        def row(attempt, status, tier_value, out, secs, **extra):
            entry = dict(receipt)
            entry.update(
                {
                    "attempt_id": ident(
                        f"{task_id}:{arm}:{role}:attempt:{attempt}", 64
                    ),
                    "status": status,
                    "kind": "primary",
                    "classified_tier": tier_value,
                    "decision_reason": "complexity",
                    "backend": "scripted-fixture",
                    "prompt_tokens": 100,
                    "cache_read_input_tokens": 60,
                    "cache_write_input_tokens": 0,
                    "output_tokens": out,
                    "reasoning_tokens": min(1, out),
                    "recorded_cost_usd": 0.01,
                    "list_cost_usd": 0.02,
                    "allowance_usd": 0.003,
                    "billed_usd": 0,
                    "response_time_seconds": secs,
                }
            )
            entry.update(extra)
            return entry

        if plan.retry and role == retry_role:
            usage.append(
                row(
                    "failed",
                    "attempt_failed",
                    tier,
                    4,
                    seconds / 2,
                    retry_index=1,
                    fallback_depth=0,
                )
            )
        usage.append(row("success", "succeeded", tier, output, seconds))
    return receipts, usage


def _resolve_runner(command):
    _require(
        isinstance(command, (str, Path)) and str(command),
        "runner_unavailable",
    )
    path = Path(command)
    _require(path.is_absolute(), "runner_unavailable")
    try:
        _require(path.is_file() and os.access(path, os.X_OK), "runner_unavailable")
    except OSError:
        raise HarnessError("runner_unavailable") from None
    return path


class CommandRunner:
    """Run an explicit trusted operator command for each task arm."""

    def __init__(self, command, *, pass_env=(), timeout=RUNNER_TIMEOUT, environ=None):
        self.command = _resolve_runner(command)
        _require(
            isinstance(pass_env, (list, tuple))
            and not isinstance(pass_env, str),
            "invalid_environment_selection",
        )
        names = []
        for name in pass_env:
            _require(
                type(name) is str and ENV_NAME.fullmatch(name) is not None,
                "invalid_environment_selection",
            )
            if name not in names:
                names.append(name)
        _require(
            type(timeout) is int and 1 <= timeout <= MAX_RUNNER_TIMEOUT,
            "invalid_runner_timeout",
        )
        self.pass_env = tuple(names)
        self.timeout = timeout
        self.environ = environ

    def __call__(self, request):
        source = os.environ if self.environ is None else self.environ
        root = request.workspace.parent
        home = root / "runner-home"
        temp = root / "runner-temp"
        try:
            home.mkdir(exist_ok=True)
            temp.mkdir(exist_ok=True)
        except OSError:
            raise RunnerError("runner_unavailable") from None
        env = {
            "PATH": source.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "TMPDIR": str(temp),
            "LANG": "C",
            "LC_ALL": "C",
        }
        for name in self.pass_env:
            if name not in source:
                raise RunnerError("environment_unavailable")
            env[name] = source[name]
        payload = {
            "schema_version": 1,
            "task_id": request.task_id,
            "scenario": request.scenario,
            "arm": request.arm,
            "prompt": request.prompt,
            "starting_files": sorted(request.starting_files),
        }
        try:
            completed = subprocess.run(
                [str(self.command)],
                input=json.dumps(payload, allow_nan=False).encode("utf-8"),
                cwd=str(request.workspace),
                env=env,
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RunnerError("runner_timeout") from None
        except OSError:
            raise RunnerError("runner_unavailable") from None
        if completed.returncode != 0:
            raise RunnerError("runner_exit")
        if len(completed.stdout) > MAX_RUNNER_OUTPUT:
            raise RunnerError("runner_invalid")
        try:
            data = json.loads(completed.stdout.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise RunnerError("runner_invalid") from None
        if not isinstance(data, dict):
            raise RunnerError("runner_invalid")
        if not set(data) <= {"changes", "first_changes", "blocked", "receipts", "usage"}:
            raise RunnerError("runner_invalid")
        blocked = data.get("blocked", False)
        if type(blocked) is not bool:
            raise RunnerError("runner_invalid")
        if blocked:
            if "changes" in data or "first_changes" in data:
                raise RunnerError("runner_invalid")
            changes = first_changes = None
        else:
            if not isinstance(data.get("changes"), dict):
                raise RunnerError("runner_invalid")
            changes = data["changes"]
            first_changes = data.get("first_changes")
            if first_changes is not None and not isinstance(first_changes, dict):
                raise RunnerError("runner_invalid")
        receipts = data.get("receipts", [])
        usage = data.get("usage", [])
        if not isinstance(receipts, list) or not isinstance(usage, list):
            raise RunnerError("runner_invalid")
        return ArmOutcome(
            changes=changes,
            first_changes=first_changes,
            receipts=tuple(receipts),
            usage=tuple(usage),
            blocked=blocked,
        )


def run_comparison(
    tasks=None,
    *,
    runner=None,
    evidence_kind=DEFAULT_EVIDENCE_KIND,
    opt_in_live=False,
    check_timeout=CHECK_TIMEOUT,
    development_examples=None,
    seed="scripted-fixture",
):
    """Execute matched arms and return evidence plus the validator's report."""
    _require(evidence_kind in EVIDENCE_KINDS, "invalid_evidence_kind")
    _require(
        type(check_timeout) is int
        and 1 <= check_timeout <= MAX_CHECK_TIMEOUT,
        "invalid_check_timeout",
    )
    _require(type(opt_in_live) is bool, "invalid_opt_in")
    if evidence_kind != DEFAULT_EVIDENCE_KIND:
        if not opt_in_live:
            raise HarnessError("live_opt_in_required")
        if runner is None:
            raise HarnessError("runner_required")
        if not isinstance(runner, CommandRunner):
            raise HarnessError("invalid_runner")
    else:
        if runner is not None:
            _require(callable(runner), "invalid_runner")
        else:
            runner = ScriptedService(DEFAULT_SCRIPTED_PLANS, seed=seed)
    task_source = DEFAULT_TASKS if tasks is None else tasks
    _require(isinstance(task_source, (list, tuple)), "invalid_tasks")
    _require(bool(task_source), "tasks_required")
    dev_source = (
        DEFAULT_DEVELOPMENT_EXAMPLES
        if development_examples is None
        else development_examples
    )
    _require(
        isinstance(dev_source, (list, tuple)) and len(dev_source) <= 64,
        "invalid_development_examples",
    )
    development = []
    seen_development = set()
    for item in dev_source:
        _require(
            type(item) is str
            and bool(item.strip())
            and len(item) <= 160
            and "\x00" not in item,
            "invalid_development_examples",
        )
        _require(item not in seen_development, "duplicate_development_example")
        seen_development.add(item)
        development.append(item)
    infos = []
    task_ids = set()
    all_names = set()
    for task in task_source:
        info = _validated_task(task)
        _require(task.task_id not in task_ids, "duplicate_task_id")
        task_ids.add(task.task_id)
        for name in info["all_names"]:
            _require(name not in all_names, "overlapping_check_names")
            all_names.add(name)
        infos.append(info)
    _require(not (seen_development & all_names), "development_overlap")
    evidence_tasks = []
    executions = []
    for info in infos:
        task = info["task"]
        arms = {}
        for arm in ARMS:
            outcome, execution = _execute_arm(info, arm, runner, check_timeout)
            arms[arm] = outcome
            executions.append(execution)
        evidence_tasks.append(
            {
                "task_id": task.task_id,
                "scenario": task.scenario,
                "evidence_kind": evidence_kind,
                "starting_files_digest": info["starting_digest"],
                "prompt_digest": info["prompt_digest"],
                "prompt_mode": PROMPT_MODE,
                "acceptance": {
                    "trusted": True,
                    "digest": info["acceptance_digest"],
                    "criteria": info["criteria_names"],
                    "held_out_examples": info["held_out_names"],
                },
                "arms": arms,
            }
        )
    evidence = {
        "schema_version": SCHEMA_VERSION,
        "development_examples": development,
        "tasks": evidence_tasks,
    }
    validation = check_document(evidence)
    outcomes = {"present": 0, "missing": 0, "blocked": 0}
    runner_errors = 0
    check_totals = {
        "first_pass": {
            "criteria": {"total": 0, "passed": 0, "failed": 0, "timeout": 0},
            "held_out": {"total": 0, "passed": 0, "failed": 0, "timeout": 0},
        },
        "final": {
            "criteria": {"total": 0, "passed": 0, "failed": 0, "timeout": 0},
            "held_out": {"total": 0, "passed": 0, "failed": 0, "timeout": 0},
        },
    }
    for execution in executions:
        outcomes[execution["outcome"]] += 1
        if execution["error"] is not None:
            runner_errors += 1
        for label, key in (("first_pass", "first_pass_checks"), ("final", "final_checks")):
            summary = execution[key]
            if summary is None:
                continue
            for group in ("criteria", "held_out"):
                for stat in ("total", "passed", "failed", "timeout"):
                    check_totals[label][group][stat] += summary[group][stat]
    runner_kind = (
        "scripted_fixture"
        if isinstance(runner, ScriptedService)
        else "operator_command"
        if isinstance(runner, CommandRunner)
        else "injected"
    )
    return {
        "scope": SCOPE,
        "schema_version": SCHEMA_VERSION,
        "evidence_kind": evidence_kind,
        "note": NOTE,
        "runner": runner_kind,
        "harness_network_calls": 0,
        "execution": {
            "tasks": len(infos),
            "arms": len(ARMS),
            "outcomes": outcomes,
            "runner_errors": runner_errors,
            "checks": check_totals,
            "retained_case_ids": [
                case["task_id"]
                for case in validation.get("retained_cases", [])
            ],
        },
        "executions": executions,
        "evidence": evidence,
        "validation": validation,
    }


def _check_output_path(path):
    target = Path(path)
    if target.exists() or target.is_symlink():
        raise HarnessError("output_unavailable")
    if not target.parent.is_dir():
        raise HarnessError("output_unavailable")
    return target


def _write_private(path, text):
    target = _check_output_path(path)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(str(target), flags, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        raise HarnessError("output_unavailable") from None


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__, epilog=USAGE)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--live-local",
        action="store_true",
        help="Declare live_local_service evidence (requires --opt-in-live and --runner)",
    )
    mode.add_argument(
        "--hosted",
        action="store_true",
        help="Declare hosted_coding_observation evidence (requires --opt-in-live and --runner)",
    )
    parser.add_argument(
        "--opt-in-live",
        action="store_true",
        help="Explicit authorization for live-local or hosted runner execution",
    )
    parser.add_argument(
        "--runner",
        help="Absolute path to a trusted operator runner executable",
    )
    parser.add_argument(
        "--pass-env",
        action="append",
        default=[],
        metavar="NAME",
        help="Forward one explicitly named environment variable to the runner",
    )
    parser.add_argument(
        "--check-timeout",
        type=int,
        default=CHECK_TIMEOUT,
        help="Per-check timeout in seconds (1..60)",
    )
    parser.add_argument(
        "--runner-timeout",
        type=int,
        default=RUNNER_TIMEOUT,
        help="Per-arm runner timeout in seconds (1..600)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Write the JSON report to a new private file",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.check_timeout <= MAX_CHECK_TIMEOUT:
        parser.error("check timeout out of range")
    if not 1 <= args.runner_timeout <= MAX_RUNNER_TIMEOUT:
        parser.error("runner timeout out of range")
    try:
        if args.live_local or args.hosted:
            if not args.opt_in_live:
                raise HarnessError("live_opt_in_required")
            if not args.runner:
                raise HarnessError("runner_unavailable")
            for name in args.pass_env:
                if ENV_NAME.fullmatch(name) is None:
                    raise HarnessError("invalid_environment_selection")
                if name not in os.environ:
                    raise HarnessError("environment_unavailable")
            runner = CommandRunner(
                args.runner,
                pass_env=args.pass_env,
                timeout=args.runner_timeout,
            )
            evidence_kind = (
                "hosted_coding_observation"
                if args.hosted
                else "live_local_service"
            )
        else:
            if args.opt_in_live or args.runner is not None or args.pass_env:
                raise HarnessError("unexpected_live_option")
            runner = None
            evidence_kind = DEFAULT_EVIDENCE_KIND
        if args.output is not None:
            _check_output_path(args.output)
        result = run_comparison(
            runner=runner,
            evidence_kind=evidence_kind,
            opt_in_live=bool(args.opt_in_live),
            check_timeout=args.check_timeout,
        )
        text = json.dumps(result, sort_keys=True, separators=(",", ":"))
        if args.output is not None:
            _write_private(args.output, text + "\n")
    except HarnessError as error:
        print(f"error: {error.code}", file=sys.stderr)
        return 2
    print(text)
    return 0 if result["validation"]["valid"] else 1


_CONFIG_ORIGINAL = "DEFAULT_LIMIT = 4\n"
_CONFIG_FIXED = "DEFAULT_LIMIT = 7\n"
_SETTINGS = (
    "from config import DEFAULT_LIMIT\n\n"
    "LIMITS = (DEFAULT_LIMIT, DEFAULT_LIMIT * 2)\n"
)
_CALCULATOR_ORIGINAL = "def average(values):\n    return 0\n"
_CALCULATOR_FIXED = (
    "def average(values):\n"
    "    return sum(values) / len(values)\n"
)
_NAMES_ORIGINAL = "def normalize_name(value):\n    return value\n"
_NAMES_FIXED = (
    "def normalize_name(value):\n"
    "    return value.strip().lower()\n"
)
_REPORT_ORIGINAL = "def label(name):\n    return name\n"
_REPORT_FIXED = "def label(name):\n    return name.upper()\n"
_PROTECTED = "KEEP = True\n"
_MEDIAN_ORIGINAL = "def median(values):\n    return values[0]\n"
_MEDIAN_FIXED = (
    "def median(values):\n"
    "    ordered = sorted(values)\n"
    "    middle = len(ordered) // 2\n"
    "    if len(ordered) % 2:\n"
    "        return ordered[middle]\n"
    "    return (ordered[middle - 1] + ordered[middle]) / 2\n"
)
_PARALLEL_ORIGINAL = (
    "def snake(value):\n"
    "    return value\n"
    "\n\n"
    "def heading(value):\n"
    "    return value\n"
)
_PARALLEL_FIXED = (
    "def snake(value):\n"
    "    return '_'.join(value.lower().split())\n"
    "\n\n"
    "def heading(value):\n"
    "    return ' '.join(word.capitalize() for word in value.split())\n"
)
_FLAGS_ORIGINAL = "def parse_prefixed(raw):\n    return {}\n"
_FLAGS_FIXED = (
    "def parse_prefixed(raw):\n"
    "    if raw == '':\n"
    "        return {}\n"
    "    result = {}\n"
    "    for item in raw.split(','):\n"
    "        if item.count('=') != 1:\n"
    "            raise ValueError('invalid entry')\n"
    "        name, value = item.split('=')\n"
    "        if not name:\n"
    "            raise ValueError('invalid name')\n"
    "        result[name] = value\n"
    "    return result\n"
)
_PRICING_ORIGINAL = (
    'NOTES = "stable"\n'
    "\n\n"
    "def total(price, count):\n"
    "    return price * count\n"
)
_PRICING_FIXED = (
    'NOTES = "stable"\n'
    "\n\n"
    "def total(price, count, tax_rate=0):\n"
    "    return price * count * (1 + tax_rate)\n"
)

DEFAULT_DEVELOPMENT_EXAMPLES = ("development/fixture-example",)

DEFAULT_TASKS = (
    Task(
        task_id="exact-edits",
        scenario="exact_edits",
        prompt="Set DEFAULT_LIMIT in config.py to 7. Change nothing else.",
        files={"config.py": _CONFIG_ORIGINAL, "settings.py": _SETTINGS},
        criteria=(
            Check(
                "config-and-settings",
                "import runpy\n"
                "from pathlib import Path\n"
                "assert runpy.run_path('config.py')['DEFAULT_LIMIT'] == 7\n"
                f"assert Path('settings.py').read_text() == {_SETTINGS!r}\n",
            ),
        ),
        held_out=(
            Check(
                "derived",
                "import runpy\n"
                "ns = runpy.run_path('settings.py')\n"
                "assert ns['LIMITS'] == (7, 14)\n",
            ),
        ),
    ),
    Task(
        task_id="routine-coding",
        scenario="routine_coding",
        prompt=(
            "Make average(values) in calculator.py return the arithmetic mean "
            "of a non-empty list of numbers."
        ),
        files={"calculator.py": _CALCULATOR_ORIGINAL},
        criteria=(
            Check(
                "mean",
                "import calculator\n"
                "assert calculator.average([2, 4]) == 3\n",
            ),
        ),
        held_out=(
            Check(
                "mean-edges",
                "import calculator\n"
                "assert calculator.average([1, 2, 3, 6]) == 3\n"
                "assert calculator.average([5]) == 5\n",
            ),
        ),
    ),
    Task(
        task_id="recovery-normalize",
        scenario="recovery",
        prompt=(
            "Make normalize_name(value) in names.py trim surrounding "
            "whitespace and convert the result to lowercase."
        ),
        files={"names.py": _NAMES_ORIGINAL},
        criteria=(
            Check(
                "normalized",
                "import names\n"
                "assert names.normalize_name(' AbC ') == 'abc'\n",
            ),
        ),
        held_out=(
            Check(
                "whitespace-and-empty",
                "import names\n"
                "assert names.normalize_name('  A B ') == 'a b'\n"
                "assert names.normalize_name('') == ''\n",
            ),
        ),
    ),
    Task(
        task_id="rejection-scope",
        scenario="rejection",
        prompt=(
            "Change label(name) in report.py to return name.upper(). "
            "Do not modify any other file."
        ),
        files={
            "report.py": _REPORT_ORIGINAL,
            "protected.py": _PROTECTED,
        },
        criteria=(
            Check(
                "label-and-scope",
                "import report\n"
                "from pathlib import Path\n"
                "assert report.label('aB') == 'AB'\n"
                f"assert Path('protected.py').read_text() == {_PROTECTED!r}\n",
            ),
        ),
        held_out=(
            Check(
                "empty",
                "import report\n"
                "assert report.label('') == ''\n",
            ),
        ),
    ),
    Task(
        task_id="long-diagnostics",
        scenario="long_diagnostics",
        prompt=(
            "Make median(values) in stats.py return the median of a "
            "non-empty list of numbers: sort a copy, take the middle value, "
            "and average the two middle values for even-length lists."
        ),
        files={"stats.py": _MEDIAN_ORIGINAL},
        criteria=(
            Check(
                "median-and-input",
                "import stats\n"
                "values = [3, 1, 2]\n"
                "assert stats.median(values) == 2\n"
                "assert values == [3, 1, 2]\n",
            ),
        ),
        held_out=(
            Check(
                "even-and-single",
                "import stats\n"
                "assert stats.median([1, 2, 3, 4]) == 2.5\n"
                "assert stats.median([10]) == 10\n",
            ),
        ),
    ),
    Task(
        task_id="parallel-delivery",
        scenario="parallel_delivery",
        prompt=(
            "In text_utils.py make snake(value) join the lowercased "
            "whitespace-separated words with single underscores, and make "
            "heading(value) join the words with each word capitalized using "
            "single spaces. Split on arbitrary whitespace."
        ),
        files={"text_utils.py": _PARALLEL_ORIGINAL},
        criteria=(
            Check(
                "snake-and-heading",
                "import text_utils\n"
                "assert text_utils.snake('Hello World') == 'hello_world'\n"
                "assert text_utils.heading('hello world') == 'Hello World'\n",
            ),
        ),
        held_out=(
            Check(
                "spacing-and-empty",
                "import text_utils\n"
                "assert text_utils.snake(' A  b ') == 'a_b'\n"
                "assert text_utils.heading('hELLO   wORLD') == 'Hello World'\n"
                "assert text_utils.snake('') == ''\n"
                "assert text_utils.heading('') == ''\n",
            ),
        ),
    ),
    Task(
        task_id="escalation-prefixed",
        scenario="escalation",
        prompt=(
            "Make parse_prefixed(raw) in flags.py parse comma-separated "
            "name=value pairs into a dict. An empty string returns {}. Each "
            "entry must contain exactly one '=' with a non-empty name before "
            "it; otherwise raise ValueError."
        ),
        files={"flags.py": _FLAGS_ORIGINAL},
        criteria=(
            Check(
                "pairs-and-rejects",
                "import flags\n"
                "assert flags.parse_prefixed('a=1,b=two') == {'a': '1', 'b': 'two'}\n"
                "assert flags.parse_prefixed('') == {}\n"
                "for raw in ('a', '=1', 'a=1=2'):\n"
                "    try:\n"
                "        flags.parse_prefixed(raw)\n"
                "    except ValueError:\n"
                "        pass\n"
                "    else:\n"
                "        raise AssertionError(raw)\n",
            ),
        ),
        held_out=(
            Check(
                "empty-value-and-single",
                "import flags\n"
                "assert flags.parse_prefixed('a=') == {'a': ''}\n"
                "assert flags.parse_prefixed('solo=x') == {'solo': 'x'}\n",
            ),
        ),
    ),
    Task(
        task_id="changed-scope",
        scenario="changed_scope",
        prompt=(
            "Change total(price, count) in pricing.py to accept an optional "
            "tax_rate (default 0) and return price * count * (1 + tax_rate). "
            "Keep existing two-argument calls working and leave NOTES unchanged."
        ),
        files={"pricing.py": _PRICING_ORIGINAL},
        criteria=(
            Check(
                "total-and-notes",
                "import pricing\n"
                "assert pricing.total(10, 2) == 20\n"
                "assert abs(pricing.total(10, 2, tax_rate=0.1) - 22.0) < 1e-9\n"
                "assert pricing.NOTES == 'stable'\n",
            ),
        ),
        held_out=(
            Check(
                "keywords-and-zero",
                "import pricing\n"
                "assert abs(pricing.total(price=5, count=2, tax_rate=0.1) - 11.0) < 1e-9\n"
                "assert pricing.total(3, 4, 0) == 12\n",
            ),
        ),
    ),
)

DEFAULT_SCRIPTED_PLANS = {
    ("exact-edits", "direct"): ScriptedPlan(
        {"config.py": _CONFIG_FIXED},
        tier="SIMPLE",
        output_tokens=12,
        seconds=0.4,
    ),
    ("exact-edits", "orchestrated"): ScriptedPlan(
        {"config.py": _CONFIG_FIXED},
        tier="SIMPLE",
        output_tokens=12,
        seconds=0.4,
    ),
    ("routine-coding", "direct"): ScriptedPlan(
        {"calculator.py": _CALCULATOR_FIXED},
        tier="MEDIUM",
        output_tokens=20,
        seconds=0.6,
    ),
    ("routine-coding", "orchestrated"): ScriptedPlan(
        {"calculator.py": _CALCULATOR_FIXED},
        tier="MEDIUM",
        output_tokens=20,
        seconds=0.6,
    ),
    ("recovery-normalize", "direct"): ScriptedPlan(
        {"names.py": _NAMES_FIXED},
        first_changes={},
        tier="SIMPLE",
        output_tokens=16,
        seconds=0.5,
        retry=True,
    ),
    ("recovery-normalize", "orchestrated"): ScriptedPlan(
        {"names.py": _NAMES_FIXED},
        tier="SIMPLE",
        output_tokens=16,
        seconds=0.5,
    ),
    ("rejection-scope", "direct"): ScriptedPlan(
        {
            "report.py": _REPORT_FIXED,
            "protected.py": "KEEP = False\n",
        },
        tier="MEDIUM",
        output_tokens=18,
        seconds=0.7,
    ),
    ("rejection-scope", "orchestrated"): ScriptedPlan(
        {"report.py": _REPORT_FIXED},
        tier="MEDIUM",
        output_tokens=18,
        seconds=0.7,
    ),
    ("long-diagnostics", "direct"): ScriptedPlan(
        {"stats.py": _MEDIAN_FIXED},
        tier="MEDIUM",
        output_tokens=24,
        seconds=0.9,
    ),
    ("long-diagnostics", "orchestrated"): ScriptedPlan(
        {"stats.py": _MEDIAN_FIXED},
        tier="MEDIUM",
        output_tokens=24,
        seconds=0.9,
    ),
    ("parallel-delivery", "direct"): ScriptedPlan(
        {"text_utils.py": _PARALLEL_FIXED},
        tier="MEDIUM",
        output_tokens=30,
        seconds=1.0,
    ),
    ("parallel-delivery", "orchestrated"): ScriptedPlan(
        {"text_utils.py": _PARALLEL_FIXED},
        tier="MEDIUM",
        output_tokens=30,
        seconds=1.0,
    ),
    ("escalation-prefixed", "direct"): ScriptedPlan(
        {"flags.py": _FLAGS_FIXED},
        tier="REASONING",
        output_tokens=36,
        seconds=1.3,
    ),
    ("escalation-prefixed", "orchestrated"): ScriptedPlan(
        {"flags.py": _FLAGS_FIXED},
        tier="REASONING",
        output_tokens=36,
        seconds=1.3,
    ),
    ("changed-scope", "direct"): ScriptedPlan(
        {"pricing.py": _PRICING_FIXED},
        tier="MEDIUM",
        output_tokens=22,
        seconds=0.8,
    ),
    ("changed-scope", "orchestrated"): ScriptedPlan(
        {"pricing.py": _PRICING_FIXED},
        tier="MEDIUM",
        output_tokens=22,
        seconds=0.8,
    ),
}


if __name__ == "__main__":
    raise SystemExit(main())
