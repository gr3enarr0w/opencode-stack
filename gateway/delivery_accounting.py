"""Join Auto dispatch receipts and private TaskMeter JSONL for the same time window."""
import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import json
import math
from pathlib import Path
import re

from go_allowance import load as load_go_allowance, reconcile as reconcile_go_allowance

ID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})")
ROLES = ("lead", "adviser", "planning", "worker", "review", "direct", "helper", "title", "generate", "compaction")
TIERS = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
MONEY = ("recorded_cost_usd", "allowance_usd", "billed_usd", "list_cost_usd")
TOKEN_FIELDS = ("prompt_tokens", "output_tokens", "cache_read_input_tokens",
                "cache_write_input_tokens", "reasoning_tokens")


def task_entry():
    return {
        "dispatches": 0, "attempts": 0, "failed_attempts": 0, "additional_attempts": 0,
        "missing_dispatches": [], "failed_dispatches": [],
        "fields": {name: {"known_count": 0, "missing_count": 0,
                          "total": Decimal(0) if name in MONEY else 0}
                   for name in TOKEN_FIELDS + MONEY},
    }


def valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def tokens(value):
    return type(value) is int and value >= 0


def reconcile(receipts, usage, go_allowance=None):
    expected, attempts = {}, {}
    problems = Counter()
    duplicates = 0
    for row in receipts:
        key = row.get("dispatch")
        if not valid_id(key) or not all(valid_id(row.get(k)) for k in ("parent", "task", "assignment")):
            problems["invalid_receipt"] += 1
        elif row.get("responsibility") not in ROLES:
            problems["invalid_receipt"] += 1
        elif key in expected and expected[key] != row:
            problems["conflicting_receipt"] += 1
        else:
            expected[key] = row

    for row in usage:
        attempt = row.get("attempt_id")
        if not isinstance(attempt, str) or not re.fullmatch("[a-f0-9]{64}", attempt):
            problems["unidentified_attempt"] += 1
            continue
        row = {k: v for k, v in row.items() if k != "at"}
        if attempt in attempts:
            if attempts[attempt] != row:
                problems["conflicting_attempt"] += 1
            else:
                duplicates += 1
            continue
        attempts[attempt] = row

    tasks = {}
    for receipt in expected.values():
        entry = tasks.setdefault(receipt["task"], task_entry())
        entry["dispatches"] += 1
    roles, tiers, parents = Counter(), Counter(), Counter()
    role_tiers = defaultdict(Counter)
    failures, successes, retries = Counter(), set(), Counter()
    assignments, per_dispatch = Counter(), Counter()
    successful = Counter()
    sums, unknown = Counter(), Counter()
    amounts = defaultdict(Decimal)
    for row in attempts.values():
        key = row.get("dispatch")
        receipt = expected.get(key) if valid_id(key) else None
        role = row.get("responsibility")
        classifier = row.get("kind") == "classifier"
        requested = row.get("model")
        fixed_primary = (role in ("lead", "adviser") and row.get("kind") == "primary"
                         and isinstance(requested, str) and bool(requested.strip())
                         and requested.rsplit("/", 1)[-1] not in ("auto", "work"))
        matches = receipt and all(receipt.get(k) == row.get(k) for k in ("parent", "assignment", "task"))
        reason = row.get("decision_reason")
        if not matches or role != ("classifier" if classifier else receipt["responsibility"]):
            problems["unmatched_attempt"] += 1
            continue
        if (role not in ROLES + ("classifier",) or not isinstance(row.get("backend"), str)
                or not row.get("backend")
                or (reason not in ("complexity", "continuation", "tier_selection", "helper")
                    and not (fixed_primary and reason is None))):
            problems["missing_attribution"] += 1
        entry = tasks[receipt["task"]]
        entry["attempts"] += 1
        if row.get("status") == "attempt_failed":
            entry["failed_attempts"] += 1
            if not classifier:
                failures[key] += 1
                per_dispatch[key] += 1
        elif row.get("status") != "succeeded":
            problems["unknown_status"] += 1
            if not classifier:
                per_dispatch[key] += 1
        elif not classifier:
            successes.add(key)
            per_dispatch[key] += 1
            successful[key] += 1
            if successful[key] > 1:
                problems["multiple_successes"] += 1
        if not classifier:
            for field in ("retry_index", "fallback_depth"):
                if tokens(row.get(field)):
                    retries[key] = max(retries[key], row[field])
        for name in TOKEN_FIELDS:
            observed = entry["fields"][name]
            if tokens(row.get(name)):
                sums[name] += row[name]
                observed["known_count"] += 1
                observed["total"] += row[name]
            else:
                unknown[name] += 1
                observed["missing_count"] += 1
        for name in MONEY:
            value = row.get(name)
            observed = entry["fields"][name]
            if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                amounts[name] += Decimal(str(value))
                observed["known_count"] += 1
                observed["total"] += Decimal(str(value))
            else:
                unknown[name] += 1
                observed["missing_count"] += 1
        output = row.get("output_tokens")
        tier = row.get("classified_tier")
        if tier not in TIERS and not classifier and not (fixed_primary and tier is None):
            problems["unknown_tier"] += 1
        if tokens(output):
            if role in ROLES + ("classifier",):
                roles[role] += output
            parents[receipt["parent"]] += output
            assignments[receipt["assignment"]] += output
            if tier in TIERS and not classifier:
                tiers[tier] += output
                role_tiers[role][tier] += output
            if tokens(row.get("reasoning_tokens")) and row["reasoning_tokens"] > output:
                problems["invalid_reasoning"] += 1
        prompt = row.get("prompt_tokens")
        reads = row.get("cache_read_input_tokens")
        writes = row.get("cache_write_input_tokens")
        if tokens(prompt) and (reads is None or tokens(reads)) and (writes is None or tokens(writes)):
            if (reads or 0) + (writes or 0) > prompt:
                problems["invalid_cache"] += 1

    dispatch_tasks = {key: receipt["task"] for key, receipt in expected.items()}
    missing = sorted(expected.keys() - per_dispatch.keys())
    failed_only = sorted(per_dispatch.keys() - successes)
    incomplete_tasks = set()
    for key in missing:
        task = dispatch_tasks[key]
        tasks[task]["missing_dispatches"].append(key)
        incomplete_tasks.add(task)
    for key in failed_only:
        tasks[dispatch_tasks[key]]["failed_dispatches"].append(key)
    for key, count in per_dispatch.items():
        tasks[dispatch_tasks[key]]["additional_attempts"] += count - 1
    for key, depth in retries.items():
        if failures[key] < depth:
            problems["missing_failed_attempt"] += depth - failures[key]
            incomplete_tasks.add(dispatch_tasks[key])
    for task, entry in tasks.items():
        for name, observed in entry["fields"].items():
            final = (task not in incomplete_tasks and observed["known_count"] > 0
                     and observed["missing_count"] == 0)
            if final and name in MONEY:
                observed["total"] = float(observed["total"])
            elif final:
                observed["total"] = int(observed["total"])
            else:
                observed["total"] = None
    complete = bool(expected) and not missing and not failed_only and not problems and not unknown["output_tokens"] and not unknown["prompt_tokens"]
    lower = tiers["SIMPLE"] + tiers["MEDIUM"]
    tiered = sum(tiers.values())
    breakdown = {}
    for role, counts in role_tiers.items():
        denominator = sum(counts.values())
        subtotal = counts["SIMPLE"] + counts["MEDIUM"]
        breakdown[role] = {
            "by_tier": dict(counts), "tiered_output": denominator, "lower_output": subtotal,
            "lower_share": subtotal / denominator if complete and denominator else None,
        }
    result = {
        "complete": complete, "dispatches": len(expected), "attempts": len(attempts),
        "duplicates": duplicates, "missing_dispatches": missing, "problems": dict(problems),
        "failed_dispatches": failed_only, "by_assignment": dict(assignments),
        "additional_attempts": sum(n - 1 for n in per_dispatch.values()),
        "uncategorized_output": sums["output_tokens"] - tiered if "output_tokens" in sums else None,
        "failed_attempts": sum(r.get("status") == "attempt_failed" for r in attempts.values()),
        "unknown_fields": dict(unknown), "by_role": dict(roles), "by_tier": dict(tiers),
        "by_parent": dict(parents), "tiered_output": tiered, "lower_output": lower,
        "lower_share": lower / tiered if complete and tiered else None,
        "output_tokens": sums.get("output_tokens"), "prompt_tokens": sums.get("prompt_tokens"),
        "reasoning_in_output": sums.get("reasoning_tokens"),
        "cache_read_input_tokens": sums.get("cache_read_input_tokens"),
        "cache_write_input_tokens": sums.get("cache_write_input_tokens"),
        **{k: float(amounts[k]) if complete and not unknown[k] else None for k in MONEY},
        "role_tiers": breakdown,
        "by_task": {task: tasks[task] for task in sorted(tasks)},
    }
    if go_allowance is not None:
        document = go_allowance
        if isinstance(document, (str, Path)):
            document = load_go_allowance(document)
        result["go_allowance"] = reconcile_go_allowance(document)
    return result


def rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("Expected JSON objects")
            yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", type=Path)
    parser.add_argument("usage", type=Path)
    parser.add_argument("--go-allowance", type=Path,
                        help="Optional explicit OpenCode Go plans and requests JSON")
    args = parser.parse_args()
    try:
        go_document = None
        if args.go_allowance is not None:
            go_document = load_go_allowance(args.go_allowance)
        report = reconcile(rows(args.receipts), rows(args.usage), go_allowance=go_document)
    except (OSError, ValueError, TypeError, OverflowError):
        parser.error("Cannot read delivery evidence as JSONL objects")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
