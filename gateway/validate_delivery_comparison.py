"""Validate matched direct/orchestrated Auto delivery evidence (#163), offline.

This is a structural evidence gate only. It does not execute comparisons, send
inference, change routing, or claim readiness. Accepted input has this shape:

{
  "schema_version": 1,
  "development_examples": ["dev-1"],
  "tasks": [
    {
      "task_id": "exact-edit-1",
      "scenario": "exact_edits",
      "evidence_kind": "scripted_fixture",
      "starting_files_digest": "...",
      "prompt_digest": "...",
      "prompt_mode": "outcome_only",
      "acceptance": {
        "trusted": true,
        "digest": "...",
        "criteria": ["criterion-1"],
        "held_out_examples": ["held-out-1"]
      },
      "arms": {
        "direct": OUTCOME or null,
        "orchestrated": OUTCOME or null
      }
    }
  ]
}

OUTCOME contains starting_files_digest, prompt_digest, acceptance_digest,
first_pass, final_acceptance, missed_defects (null allowed), receipts and
usage. Acceptance criteria, held-out examples and development examples stay
separate, and acceptance digests must differ from prompt and starting-file
digests. Receipts and usage reuse delivery_accounting.reconcile. Missing or
failed observations are retained in the report with unsupported conclusions;
unattributed, conflicting or missing latency rows stay unknown and leave
latency by responsibility unsupported. Scripted, live local service and hosted
coding evidence are grouped separately by scenario. JSON input comes from one
optional file path or stdin. The result is JSON on stdout: exit 0 for
structurally valid evidence, 1 for rejection and 2 for bad CLI usage.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import json
import math
from pathlib import Path
import re
import sys

try:
    from .delivery_accounting import ROLES, reconcile, valid_id
except ImportError:  # Direct discovery from gateway/.
    from delivery_accounting import ROLES, reconcile, valid_id

MAX_INPUT_BYTES = 1_048_576
SCHEMA_VERSION = 1
SCOPE = "matched-delivery-evidence"
ARMS = ("direct", "orchestrated")
EVIDENCE_KINDS = ("scripted_fixture", "live_local_service", "hosted_coding_observation")
SCENARIOS = (
    "exact_edits",
    "routine_coding",
    "long_diagnostics",
    "parallel_delivery",
    "escalation",
    "rejection",
    "recovery",
    "changed_scope",
)
PROMPT_MODE = "outcome_only"
FIRST_PASS = ("passed", "failed", "blocked", "missing")
FINAL_ACCEPTANCE = ("accepted", "rejected", "blocked", "missing")
TIERS = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
ACCEPTANCE_FIELDS = ("trusted", "digest", "criteria", "held_out_examples")
TASK_FIELDS = (
    "task_id",
    "scenario",
    "evidence_kind",
    "starting_files_digest",
    "prompt_digest",
    "prompt_mode",
    "acceptance",
    "arms",
)
OUTCOME_FIELDS = (
    "starting_files_digest",
    "prompt_digest",
    "acceptance_digest",
    "first_pass",
    "final_acceptance",
    "missed_defects",
    "receipts",
    "usage",
)
METRICS = (
    "first_pass_acceptance",
    "final_acceptance",
    "missed_defects",
    "retries",
    "tier_distribution",
    "total_output",
    "unknown_coverage",
    "latency_by_responsibility",
)
ATTEMPT_ID = re.compile("[a-f0-9]{64}")
USAGE = "usage: validate_delivery_comparison.py [evidence.json]"
NOTE = (
    "Structural validation of paired direct/orchestrated evidence only. "
    "It does not execute comparisons, send inference or routing changes, or "
    "claim readiness. Evidence kinds and scenarios stay separate; failed and "
    "missing observations remain visible with unsupported conclusions."
)


class ValidationError(ValueError):
    """A gate-authored rejection that never echoes input text."""

    def __init__(self, code: str, path: str):
        super().__init__(code)
        self.code = code
        self.path = path


def _fail(code: str, path: str):
    raise ValidationError(code, path)


def _require(condition: bool, code: str, path: str):
    if not condition:
        _fail(code, path)


def _fields(value, fields, path: str):
    _require(type(value) is dict and set(value) == set(fields), "invalid-fields", path)


def _text(value, path: str):
    _require(type(value) is str and bool(value.strip()), "invalid-string", path)


def _boolean(value, path: str):
    _require(type(value) is bool, "invalid-boolean", path)


def _string_list(value, path: str, *, nonempty: bool):
    _require(type(value) is list, "invalid-list", path)
    if nonempty:
        _require(bool(value), "empty-list", path)
    seen = set()
    for index, item in enumerate(value):
        _text(item, f"{path}/{index}")
        _require(item not in seen, "duplicate-item", f"{path}/{index}")
        seen.add(item)
    return seen


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            _fail("duplicate-json-field", "/")
        obj[key] = value
    return obj


def _reject_constant(_value):
    _fail("non-finite-json-number", "/")


def _parse(raw: bytes):
    if len(raw) > MAX_INPUT_BYTES:
        _fail("input-too-large", "/")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        _fail("invalid-json", "/")
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except ValidationError:
        raise
    except (ValueError, RecursionError):
        _fail("invalid-json", "/")


def _validate_acceptance(acceptance, task, path: str, development: set, held_out: set,
                         criteria_seen: set):
    _fields(acceptance, ACCEPTANCE_FIELDS, path)
    _boolean(acceptance["trusted"], f"{path}/trusted")
    _require(acceptance["trusted"] is True, "acceptance-not-trusted", f"{path}/trusted")
    _text(acceptance["digest"], f"{path}/digest")
    _require(
        acceptance["digest"] not in (task["prompt_digest"], task["starting_files_digest"]),
        "acceptance-not-independent",
        f"{path}/digest",
    )
    criteria = _string_list(acceptance["criteria"], f"{path}/criteria", nonempty=True)
    _require(
        criteria.isdisjoint(development),
        "criteria-overlap",
        f"{path}/criteria",
    )
    _require(
        criteria.isdisjoint(held_out),
        "criteria-overlap",
        f"{path}/criteria",
    )
    _require(
        criteria.isdisjoint(criteria_seen),
        "criteria-overlap",
        f"{path}/criteria",
    )
    examples = _string_list(
        acceptance["held_out_examples"], f"{path}/held_out_examples", nonempty=True
    )
    _require(
        examples.isdisjoint(development),
        "held-out-overlap",
        f"{path}/held_out_examples",
    )
    _require(
        examples.isdisjoint(held_out),
        "held-out-overlap",
        f"{path}/held_out_examples",
    )
    _require(
        examples.isdisjoint(criteria_seen),
        "held-out-overlap",
        f"{path}/held_out_examples",
    )
    _require(
        examples.isdisjoint(criteria),
        "held-out-overlap",
        f"{path}/held_out_examples",
    )
    criteria_seen.update(criteria)
    held_out.update(examples)


def _validate_accounting_rows(value, path: str, *, usage: bool):
    _require(type(value) is list, "invalid-accounting", path)
    for index, row in enumerate(value):
        row_path = f"{path}/{index}"
        _require(type(row) is dict, "invalid-accounting-row", row_path)
        if usage and row.get("response_time_seconds") is not None:
            seconds = row["response_time_seconds"]
            _require(
                type(seconds) in (int, float)
                and math.isfinite(seconds)
                and seconds >= 0,
                "invalid-latency",
                f"{row_path}/response_time_seconds",
            )


def _validate_outcome(outcome, task, path: str):
    _fields(outcome, OUTCOME_FIELDS, path)
    for field, code in (
        ("starting_files_digest", "starting-files-mismatch"),
        ("prompt_digest", "prompt-mismatch"),
        ("acceptance_digest", "acceptance-mismatch"),
    ):
        _text(outcome[field], f"{path}/{field}")
        expected = task["acceptance"]["digest"] if field == "acceptance_digest" else task[field]
        _require(outcome[field] == expected, code, f"{path}/{field}")
    _require(
        type(outcome["first_pass"]) is str and outcome["first_pass"] in FIRST_PASS,
        "invalid-first-pass",
        f"{path}/first_pass",
    )
    _require(
        type(outcome["final_acceptance"]) is str
        and outcome["final_acceptance"] in FINAL_ACCEPTANCE,
        "invalid-final-acceptance",
        f"{path}/final_acceptance",
    )
    missed = outcome["missed_defects"]
    _require(
        missed is None or (type(missed) is int and missed >= 0),
        "invalid-missed-defects",
        f"{path}/missed_defects",
    )
    _validate_accounting_rows(outcome["receipts"], f"{path}/receipts", usage=False)
    _validate_accounting_rows(outcome["usage"], f"{path}/usage", usage=True)


def _validate_task(task, path: str, development: set, held_out: set, criteria_seen: set,
                   task_ids: set):
    _fields(task, TASK_FIELDS, path)
    _text(task["task_id"], f"{path}/task_id")
    _require(
        task["task_id"] not in task_ids,
        "duplicate-task",
        f"{path}/task_id",
    )
    task_ids.add(task["task_id"])
    _require(
        type(task["scenario"]) is str and task["scenario"] in SCENARIOS,
        "invalid-scenario",
        f"{path}/scenario",
    )
    _require(
        type(task["evidence_kind"]) is str and task["evidence_kind"] in EVIDENCE_KINDS,
        "invalid-evidence-kind",
        f"{path}/evidence_kind",
    )
    _text(task["starting_files_digest"], f"{path}/starting_files_digest")
    _text(task["prompt_digest"], f"{path}/prompt_digest")
    _require(
        type(task["prompt_mode"]) is str and task["prompt_mode"] == PROMPT_MODE,
        "invalid-prompt-mode",
        f"{path}/prompt_mode",
    )
    _validate_acceptance(
        task["acceptance"], task, f"{path}/acceptance", development, held_out,
        criteria_seen,
    )
    arms = task["arms"]
    _fields(arms, ARMS, f"{path}/arms")
    for arm in ARMS:
        if arms[arm] is not None:
            _validate_outcome(arms[arm], task, f"{path}/arms/{arm}")


def _validate_document(document):
    _fields(document, ("schema_version", "development_examples", "tasks"), "/")
    version = document["schema_version"]
    _require(
        type(version) is int and version == SCHEMA_VERSION,
        "unsupported-schema-version",
        "/schema_version",
    )
    development = _string_list(
        document["development_examples"],
        "/development_examples",
        nonempty=False,
    )
    tasks = document["tasks"]
    _require(type(tasks) is list and bool(tasks), "tasks-required", "/tasks")
    held_out, criteria_seen, task_ids = set(), set(), set()
    for index, task in enumerate(tasks):
        _validate_task(
            task, f"/tasks/{index}", development, held_out, criteria_seen, task_ids
        )


def _latency(receipts, usage):
    """Match the accounting attribution rules and summarize timing by role.

    Usage rows that cannot be attributed or have conflicting copies are counted
    as unknown latency instead of being silently dropped.
    """
    expected = {}
    for row in receipts:
        key = row.get("dispatch")
        if (
            valid_id(key)
            and all(valid_id(row.get(k)) for k in ("parent", "task", "assignment"))
            and row.get("responsibility") in ROLES
        ):
            expected.setdefault(key, row)
    attempts = {}
    conflicted = set()
    unidentified = 0
    for row in usage:
        attempt = row.get("attempt_id")
        if not isinstance(attempt, str) or not ATTEMPT_ID.fullmatch(attempt):
            unidentified += 1
            continue
        normalized = {k: v for k, v in row.items() if k != "at"}
        if attempt in attempts:
            if attempts[attempt] != normalized:
                conflicted.add(attempt)
            continue
        attempts[attempt] = normalized
    stats = defaultdict(lambda: [0, 0, Decimal("0")])
    unattributed = unidentified
    for attempt, row in attempts.items():
        if attempt in conflicted:
            unattributed += 1
            continue
        key = row.get("dispatch")
        receipt = expected.get(key) if valid_id(key) else None
        classifier = row.get("kind") == "classifier"
        role = row.get("responsibility")
        matches = receipt and all(
            receipt.get(k) == row.get(k) for k in ("parent", "assignment", "task")
        )
        if not matches or role != ("classifier" if classifier else receipt["responsibility"]):
            unattributed += 1
            continue
        seconds = row.get("response_time_seconds")
        if type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0:
            stats[role][0] += 1
            stats[role][2] += Decimal(str(seconds))
        else:
            stats[role][1] += 1
    result = {
        role: {
            "sample_count": samples,
            "missing_count": missing,
            "mean_seconds": float(total / samples) if samples else None,
        }
        for role, (samples, missing, total) in sorted(stats.items())
    }
    return result, unattributed


def _arm_report(outcome):
    if outcome is None:
        return {
            "present": False,
            "first_pass": None,
            "final_acceptance": None,
            "missed_defects": None,
            "accounting": None,
            "latency_seconds_by_responsibility": None,
            "issues": [{"code": "missing-outcome"}],
            "unsupported_conclusions": sorted(METRICS),
        }
    accounting = reconcile(outcome["receipts"], outcome["usage"])
    latency, unattributed = _latency(outcome["receipts"], outcome["usage"])
    unattributed += (
        len(accounting["missing_dispatches"])
        + accounting["problems"].get("missing_failed_attempt", 0)
        + accounting["problems"].get("conflicting_receipt", 0)
    )
    issues, unsupported = [], set()
    if outcome["first_pass"] != "passed":
        issues.append({"code": f"first-pass-{outcome['first_pass']}"})
        unsupported.add("first_pass_acceptance")
    if outcome["final_acceptance"] != "accepted":
        issues.append({"code": f"final-acceptance-{outcome['final_acceptance']}"})
        unsupported.add("final_acceptance")
    missed = outcome["missed_defects"]
    if missed is None:
        issues.append({"code": "missing-missed-defects"})
        unsupported.add("missed_defects")
    elif missed > 0:
        issues.append({"code": "missed-defects-observed", "count": missed})
        unsupported.add("missed_defects")
    if not accounting["complete"]:
        issues.append(
            {
                "code": "incomplete-accounting",
                "missing_dispatches": accounting["missing_dispatches"],
                "failed_dispatches": accounting["failed_dispatches"],
                "problems": accounting["problems"],
            }
        )
        unsupported.update(("retries", "tier_distribution", "total_output"))
        if accounting["dispatches"] == 0:
            issues.append({"code": "missing-accounting"})
            unsupported.update(
                ("retries", "tier_distribution", "total_output", "unknown_coverage")
            )
    samples = sum(item["sample_count"] for item in latency.values())
    missing = sum(item["missing_count"] for item in latency.values())
    if samples == 0:
        issues.append({"code": "missing-latency"})
        unsupported.add("latency_by_responsibility")
    elif missing or unattributed:
        issues.append({
            "code": "incomplete-latency",
            "missing_count": missing + unattributed,
        })
        unsupported.add("latency_by_responsibility")
    return {
        "present": True,
        "first_pass": outcome["first_pass"],
        "final_acceptance": outcome["final_acceptance"],
        "missed_defects": missed,
        "accounting": accounting,
        "latency_seconds_by_responsibility": latency,
        "issues": issues,
        "unsupported_conclusions": sorted(unsupported),
    }


def _task_report(task):
    arms = {arm: _arm_report(task["arms"][arm]) for arm in ARMS}
    issues, unsupported = [], set()
    for arm in ARMS:
        for issue in arms[arm]["issues"]:
            issues.append({"arm": arm, **issue})
        unsupported.update(arms[arm]["unsupported_conclusions"])
    return {
        "task_id": task["task_id"],
        "scenario": task["scenario"],
        "evidence_kind": task["evidence_kind"],
        "paired": all(task["arms"][arm] is not None for arm in ARMS),
        "issues": issues,
        "unsupported_conclusions": sorted(unsupported),
        "arms": arms,
    }


def _blank_arm_summary():
    return {
        "present_outcomes": 0,
        "missing_outcomes": 0,
        "first_pass": {status: 0 for status in FIRST_PASS},
        "final_acceptance": {status: 0 for status in FINAL_ACCEPTANCE},
        "missed_defects": {"known_sum": 0, "known_count": 0, "missing_count": 0},
        "retries": {"known_sum": 0},
        "tier_distribution": {tier: 0 for tier in TIERS},
        "total_output": {"known_sum": 0, "known_count": 0, "missing_count": 0},
        "unknown_coverage": {
            "complete_accounting": 0,
            "incomplete_accounting": 0,
            "missing_fields": {},
            "missing_dispatches": 0,
            "failed_dispatches": 0,
            "problems": {},
        },
        "latency_seconds_by_responsibility": {},
        "_latency": {},
    }


def _blank_group():
    return {
        "tasks": 0,
        "paired_tasks": 0,
        "retained_cases": [],
        "unsupported_conclusions": set(),
        "arms": {arm: _blank_arm_summary() for arm in ARMS},
    }


def _merge_arm(summary, report):
    if not report["present"]:
        summary["missing_outcomes"] += 1
        return
    summary["present_outcomes"] += 1
    summary["first_pass"][report["first_pass"]] += 1
    summary["final_acceptance"][report["final_acceptance"]] += 1
    missed = report["missed_defects"]
    if missed is None:
        summary["missed_defects"]["missing_count"] += 1
    else:
        summary["missed_defects"]["known_sum"] += missed
        summary["missed_defects"]["known_count"] += 1
    accounting = report["accounting"]
    summary["retries"]["known_sum"] += accounting["additional_attempts"]
    for tier, count in accounting["by_tier"].items():
        if tier in summary["tier_distribution"]:
            summary["tier_distribution"][tier] += count
    if accounting["output_tokens"] is None:
        summary["total_output"]["missing_count"] += 1
    else:
        summary["total_output"]["known_sum"] += accounting["output_tokens"]
        summary["total_output"]["known_count"] += 1
    coverage = summary["unknown_coverage"]
    if accounting["complete"]:
        coverage["complete_accounting"] += 1
    else:
        coverage["incomplete_accounting"] += 1
    for field, count in accounting["unknown_fields"].items():
        coverage["missing_fields"][field] = coverage["missing_fields"].get(field, 0) + count
    coverage["missing_dispatches"] += len(accounting["missing_dispatches"])
    coverage["failed_dispatches"] += len(accounting["failed_dispatches"])
    for key, count in accounting["problems"].items():
        coverage["problems"][key] = coverage["problems"].get(key, 0) + count
    for role, stats in report["latency_seconds_by_responsibility"].items():
        entry = summary["_latency"].setdefault(role, {"samples": 0, "missing": 0, "total": 0.0})
        entry["samples"] += stats["sample_count"]
        entry["missing"] += stats["missing_count"]
        if stats["mean_seconds"] is not None:
            entry["total"] += stats["mean_seconds"] * stats["sample_count"]


def _finish_latency(summary):
    summary["latency_seconds_by_responsibility"] = {
        role: {
            "sample_count": entry["samples"],
            "missing_count": entry["missing"],
            "mean_seconds": entry["total"] / entry["samples"] if entry["samples"] else None,
        }
        for role, entry in sorted(summary["_latency"].items())
    }


def _report(document):
    reports = [_task_report(task) for task in document["tasks"]]
    summaries = {
        kind: {scenario: _blank_group() for scenario in SCENARIOS}
        for kind in EVIDENCE_KINDS
    }
    for report in reports:
        group = summaries[report["evidence_kind"]][report["scenario"]]
        group["tasks"] += 1
        group["paired_tasks"] += int(report["paired"])
        group["unsupported_conclusions"].update(report["unsupported_conclusions"])
        if report["issues"]:
            group["retained_cases"].append(report["task_id"])
        for arm in ARMS:
            _merge_arm(group["arms"][arm], report["arms"][arm])
    unsupported = []
    for kind in EVIDENCE_KINDS:
        for scenario in SCENARIOS:
            group = summaries[kind][scenario]
            for arm in ARMS:
                _finish_latency(group["arms"][arm])
                del group["arms"][arm]["_latency"]
            if group["tasks"] == 0:
                group["unsupported_conclusions"].add("scenario_coverage")
            group["unsupported_conclusions"] = sorted(group["unsupported_conclusions"])
            if group["unsupported_conclusions"]:
                unsupported.append(
                    {
                        "evidence_kind": kind,
                        "scenario": scenario,
                        "conclusions": group["unsupported_conclusions"],
                    }
                )
    retained = [
        {
            "task_id": report["task_id"],
            "scenario": report["scenario"],
            "evidence_kind": report["evidence_kind"],
            "issues": report["issues"],
            "unsupported_conclusions": report["unsupported_conclusions"],
        }
        for report in reports
        if report["issues"]
    ]
    return {
        "scope": SCOPE,
        "valid": True,
        "note": NOTE,
        "task_count": len(reports),
        "paired_tasks": sum(report["paired"] for report in reports),
        "retained_cases": retained,
        "unsupported": unsupported,
        "summaries": summaries,
        "tasks": reports,
    }


def check_document(document):
    """Validate a parsed document and retain missing or failed evidence."""
    try:
        _validate_document(document)
    except ValidationError as error:
        return _rejection(error)
    return _report(document)


def _rejection(error: ValidationError):
    return {
        "scope": SCOPE,
        "valid": False,
        "errors": [{"path": error.path, "code": error.code}],
    }


def _read_input(args):
    if not args:
        return sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    try:
        with Path(args[0]).open("rb") as handle:
            return handle.read(MAX_INPUT_BYTES + 1)
    except OSError:
        _fail("input-unreadable", "/")


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if args in (["-h"], ["--help"]):
        print(__doc__)
        print(USAGE)
        return 0
    if len(args) > 1:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        document = _parse(_read_input(args))
    except ValidationError as error:
        result = _rejection(error)
    else:
        result = check_document(document)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
