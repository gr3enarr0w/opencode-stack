"""Replay matched synthetic context policies offline; no model or gateway calls."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import Path


VERSION = 1
POLICIES = ("baseline-dcp", "fixed", "adaptive")
DEFAULT_FIXED_HISTORY = 64
ROUTE_LIMITS = {"primary": 220, "fallback": 150}


@dataclass(frozen=True)
class Block:
    name: str
    tokens: int
    facts: tuple[tuple[str, str | int], ...] = ()
    tool_key: str | None = None


@dataclass(frozen=True)
class Turn:
    kind: str
    block: Block
    output: int = 24
    schema: int = 32
    dispatch: str = "primary"
    compact: bool = False


@dataclass(frozen=True)
class Fixture:
    name: str
    turns: tuple[Turn, ...]
    summary: Block
    summary_keys: tuple[str, ...]
    checks: tuple


FIXTURES = (
    Fixture("dispatch-preview", (
        Turn("user", Block("preserve insertion order", 36, (("order", "insertion"),)), schema=12),
        Turn("tool", Block("read preview profile", 44, (("limit", 2),), "profile")),
        Turn("tool", Block("repeat profile read with diagnostics", 60, (("limit", 2),), "profile"), schema=26),
        Turn("compaction", Block("inspect archived dispatch logs", 58), schema=24, compact=True),
        Turn("handoff", Block("resume preview with limit two", 40, (("limit", 2),)), dispatch="fallback"),
        Turn("user", Block("produce dispatch preview", 23), schema=20, dispatch="fallback"),
    ), Block("dispatch summary", 28), ("order", "limit"), (
        (("z", "b", "a"), ["z", "b"]),
        (("only",), ["only"]),
        ((), []),
    )),
    Fixture("invoice-preview", (
        Turn("user", Block("use account credit", 34, (("credit", 3),)), schema=12),
        Turn("tool", Block("read account fee", 42, (("fee", 2),), "fee-table")),
        Turn("tool", Block("repeat fee lookup with notes", 52, (("fee", 2),), "fee-table")),
        Turn("compaction", Block("inspect archived invoice notes", 38), schema=24, compact=True),
        Turn("handoff", Block("resume with fee and zero floor", 30, (("fee", 2), ("floor", 0))),
             dispatch="fallback"),
        Turn("user", Block("produce invoice preview", 25), output=20, schema=8, dispatch="fallback"),
    ), Block("invoice summary omitting fee", 24), ("credit",), (
        ((8, 4), 11),
        ((0,), 0),
        ((), 0),
    )),
)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return sha256(canonical(value).encode()).hexdigest()


def manifest(fixed_history):
    if type(fixed_history) is not int or fixed_history < 0:
        raise ValueError("fixed history budget must be a nonnegative integer")
    return {
        "version": VERSION,
        "data": "synthetic offline fixture replay",
        "token_units": "fixture-assigned synthetic tokens",
        "fixtures_sha256": fingerprint([asdict(fixture) for fixture in FIXTURES]),
        "route_limits": ROUTE_LIMITS,
        "fixed_history_tokens": fixed_history,
    }


def facts(blocks):
    return {name: value for block in blocks for name, value in block.facts}


def tokens(blocks):
    return sum(block.tokens for block in blocks)


def grade(fixture, visible):
    # Run local fixture consumers against literal expected outputs, not retention flags.
    if fixture.name == "dispatch-preview":
        def execute(items):
            ordered = items if visible.get("order") == "insertion" else sorted(items)
            return list(ordered[:visible.get("limit", 1)])
    else:
        def execute(items):
            if not items:
                return 0
            total = sum(items) + visible.get("fee", 0) - visible.get("credit", 0)
            return max(visible.get("floor", -100), total)

    passed = sum(execute(items) == expected for items, expected in fixture.checks)
    return {"passed": passed, "total": len(fixture.checks), "success": passed == len(fixture.checks)}


def replay(policy, matched):
    rows = []
    for fixture in FIXTURES:
        history = []
        required = {}
        for index, turn in enumerate(fixture.turns, 1):
            current = turn.block
            required.update(current.facts)
            if turn.compact:
                available = facts(history)
                summary = replace(fixture.summary, facts=tuple(
                    (name, available[name]) for name in fixture.summary_keys if name in available
                ))
                history = [summary]
            if current.tool_key is not None:
                history = [block for block in history if block.tool_key != current.tool_key]

            budget = None
            if policy == "fixed":
                budget = matched["fixed_history_tokens"]
            elif policy == "adaptive":
                budget = max(0, min(ROUTE_LIMITS.values()) - turn.output - turn.schema - current.tokens)
            history_tokens = tokens(history)
            while budget is not None and history_tokens > budget:
                history_tokens -= history.pop(0).tokens

            history.append(current)
            visible = facts(history)
            retained = sorted(name for name in required if visible.get(name) == required[name])
            context_tokens = history_tokens + current.tokens
            reserved_tokens = context_tokens + turn.schema + turn.output
            overflow = {route: max(0, reserved_tokens - limit) for route, limit in ROUTE_LIMITS.items()}
            blocked = overflow[turn.dispatch] > 0
            rows.append({
                "fixture": fixture.name,
                "turn": index,
                "event": turn.kind,
                "dispatch": turn.dispatch,
                "request_sha256": fingerprint([matched, policy, fixture.name, index,
                                               [asdict(block) for block in history]]),
                "retained_blocks": [block.name for block in history],
                "history_budget_tokens": budget,
                "required_constraints": sorted(required),
                "retained_constraints": retained,
                "history_tokens": history_tokens,
                "current_tokens": current.tokens,
                "context_tokens": context_tokens,
                "tool_schema_reserve_tokens": turn.schema,
                "output_reserve_tokens": turn.output,
                "reserved_total_tokens": reserved_tokens,
                "overflow_tokens_by_route": overflow,
                "dispatch_overflow": blocked,
                "executable_check": grade(fixture, visible) if index == len(fixture.turns) and not blocked else None,
                "measured_cost_usd_micros": None,
            })
    return {"manifest": matched, "policy": policy, "turns": rows}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle, object_pairs_hook=unique_object)


def valid_cost(value):
    return type(value) is int and value >= 0


def attach_costs(runs, costs):
    if not isinstance(costs, dict):
        raise ValueError("costs must be an object keyed by request_sha256")
    requests = {row["request_sha256"]: row for run in runs for row in run["turns"]}
    for key, amount in costs.items():
        if key not in requests or requests[key]["dispatch_overflow"]:
            raise ValueError(f"unmatched or blocked cost observation: {key}")
        if not valid_cost(amount):
            raise ValueError(f"expected nonnegative integer USD micros for {key}")
        requests[key]["measured_cost_usd_micros"] = amount


def summarize(rows, paired):
    observed = [row["executable_check"] for row in rows if row["executable_check"] is not None]
    costs = [row["measured_cost_usd_micros"] for row in rows if row["measured_cost_usd_micros"] is not None]
    eligible = sum(not row["dispatch_overflow"] for row in rows)
    return {
        "turns": len(rows),
        "constraints_retained": sum(len(row["retained_constraints"]) for row in rows),
        "constraints_required": sum(len(row["required_constraints"]) for row in rows),
        "fixture_tasks": len(FIXTURES),
        "executable_tasks_observed": len(observed),
        "executable_tasks_succeeded": sum(check["success"] for check in observed),
        "dispatch_overflow_turns": len(rows) - eligible,
        "overflow_turns_by_route": {
            route: sum(row["overflow_tokens_by_route"][route] > 0 for row in rows) for route in ROUTE_LIMITS
        },
        "context_tokens": sum(row["context_tokens"] for row in rows),
        "tool_schema_reserve_tokens": sum(row["tool_schema_reserve_tokens"] for row in rows),
        "output_reserve_tokens": sum(row["output_reserve_tokens"] for row in rows),
        "reserved_total_tokens": sum(row["reserved_total_tokens"] for row in rows),
        "cost_observations": len(costs),
        "cost_eligible_turns": eligible,
        "known_measured_cost_usd_micros": sum(costs) if costs else None,
        "complete_measured_cost_usd_micros": sum(costs) if costs and len(costs) == eligible else None,
        "paired_measured_cost_usd_micros": sum(
            row["measured_cost_usd_micros"] for row in rows if (row["fixture"], row["turn"]) in paired
        ) if paired else None,
    }


def compare(runs):
    by_policy = {}
    matched = None
    for run in runs:
        if not isinstance(run, dict) or set(run) != {"policy", "manifest", "turns"}:
            raise ValueError("expected a single-policy replay report")
        policy, candidate = run["policy"], run["manifest"]
        if policy not in POLICIES or policy in by_policy:
            raise ValueError("comparison requires one report per policy")
        if not isinstance(candidate, dict):
            raise ValueError("invalid replay manifest")
        expected = manifest(candidate.get("fixed_history_tokens"))
        if canonical(candidate) != canonical(expected) or (matched is not None and expected != matched):
            raise ValueError("unmatched replay manifests")
        matched = expected
        regenerated = replay(policy, matched)
        rows = run["turns"]
        if not isinstance(rows, list) or len(rows) != len(regenerated["turns"]):
            raise ValueError(f"unmatched turns for {policy}")
        for row, reference in zip(rows, regenerated["turns"]):
            if not isinstance(row, dict):
                raise ValueError(f"unmatched turns for {policy}")
            amount = row.get("measured_cost_usd_micros")
            if canonical(row) != canonical(dict(reference, measured_cost_usd_micros=amount)):
                raise ValueError(f"unmatched turns for {policy}")
            if amount is not None and (not valid_cost(amount) or reference["dispatch_overflow"]):
                raise ValueError(f"invalid cost observation for {policy}")
        by_policy[policy] = rows
    if set(by_policy) != set(POLICIES):
        raise ValueError("comparison requires one report per policy")
    paired = set.intersection(*(
        {(row["fixture"], row["turn"]) for row in rows if row["measured_cost_usd_micros"] is not None}
        for rows in by_policy.values()
    ))
    return {
        "manifest": matched,
        "paired_cost_turns": [{"fixture": fixture, "turn": turn} for fixture, turn in sorted(paired)],
        "policies": {policy: {"summary": summarize(by_policy[policy], paired), "turns": by_policy[policy]}
                     for policy in POLICIES},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="replay all policies or emit one policy report")
    run.add_argument("--policy", choices=POLICIES)
    run.add_argument("--fixed-history-tokens", type=int, default=DEFAULT_FIXED_HISTORY)
    run.add_argument("--costs", type=Path, help="optional measured costs keyed by request_sha256")
    comparison = commands.add_parser("compare", help="compare three matched single-policy reports")
    comparison.add_argument("reports", nargs=3, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "compare":
            result = compare([read_json(path) for path in args.reports])
        else:
            matched = manifest(args.fixed_history_tokens)
            runs = [replay(policy, matched) for policy in ((args.policy,) if args.policy else POLICIES)]
            if args.costs is not None:
                attach_costs(runs, read_json(args.costs))
            result = runs[0] if args.policy else compare(runs)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
