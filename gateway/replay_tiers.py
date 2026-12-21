"""Replay a relative LiteLLM tier policy from one saved account snapshot."""

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
from pathlib import Path
import re

if __package__:
    from .model_identity import resolve
else:
    from model_identity import resolve


POLICY = "relative-aa-v1"
# Price weight, included-route preference penalty, allowance-pressure weight.
TIERS = {
    "SIMPLE": (4, 7, 6),
    "MEDIUM": (3, 6, 5),
    "COMPLEX": (2, 5, 4),
    "REASONING": (1, 4, 3),
}
ROSTER_AGE = timedelta(hours=24)
AA_AGE = timedelta(days=90)


def fields(row, label, required, optional=()):
    if not isinstance(row, dict) or set(required) - row.keys() or row.keys() - set(required) - set(optional):
        raise ValueError(f"Invalid fields for {label}")
    return row


def text(value, label):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"Expected nonempty text for {label}")
    return value


def timestamp(value, label):
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value):
        raise ValueError(f"Expected a UTC timestamp for {label}")
    try:
        return datetime.fromisoformat(value[:-1]).replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp for {label}") from exc


def number(value, label):
    if type(value) not in (int, float, Decimal):
        raise ValueError(f"Expected a nonnegative number for {label}")
    try:
        n = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid number for {label}") from exc
    if (not n.is_finite() or n < 0 or len(n.as_tuple().digits) > 24
            or (n and not -12 <= n.adjusted() <= 12)):
        raise ValueError(f"Invalid or out-of-range number for {label}")
    return Fraction(n) if n else Fraction(0)


def window(row, label, amount, captured):
    fields(row, label, (amount, "valid_until", "source"))
    text(row["source"], f"{label} source")
    until = timestamp(row["valid_until"], f"{label} valid_until")
    if until <= captured:
        raise ValueError(f"{label} window was already closed at capture")
    return number(row[amount], f"{label} {amount}"), until


def intelligence(aa, captured, at):
    fields(aa, "aa", ("version", "as_of", "source", "scores"))
    text(aa["version"], "AA version")
    text(aa["source"], "AA source")
    measured = timestamp(aa["as_of"], "AA as_of")
    if measured > captured or at - measured > AA_AGE:
        raise ValueError("AA evidence is future-dated relative to capture or stale at replay")
    if not isinstance(aa["scores"], dict):
        raise ValueError("Expected an AA score map keyed by release and configuration")
    scores = {}
    for model, value in aa["scores"].items():
        text(model, "AA model")
        scores[model] = number(value, "AA score")
        if scores[model] > 100:
            raise ValueError("AA score must be at most 100")
    return scores


def candidates(rows, scores, allowances, budget, at):
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty account roster")
    eligible, excluded, seen = [], {}, set()
    for row in rows:
        fields(row, "route", ("id", "kind", "status"),
               ("model", "price", "allowance", "units_per_task"))
        alias = row["id"]
        if (not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", alias)
                or alias in seen or alias in ("auto", "work")):
            raise ValueError("Invalid, reserved or duplicate roster ID")
        seen.add(alias)
        kind, status = row["kind"], row["status"]
        if kind not in ("unlimited", "included", "paid") or status not in ("available", "outage", "unknown"):
            raise ValueError(f"Invalid kind or availability for {alias}")
        match = None
        if "model" in row:
            match = resolve(text(row["model"], f"{alias} observed model"), scores)
        price = None
        if "price" in row:
            fields(row["price"], f"{alias} price", ("usd_per_task", "source"))
            text(row["price"]["source"], f"{alias} price source")
            price = number(row["price"]["usd_per_task"], f"{alias} price")
            if kind == "paid" and price == 0:
                raise ValueError(f"Paid route {alias} requires a positive cost estimate")
        pool = units = capacity = None
        if "allowance" in row or "units_per_task" in row:
            if kind != "included":
                raise ValueError(f"Only included routes can reference an allowance: {alias}")
            if "allowance" in row:
                pool_id = text(row["allowance"], f"{alias} allowance")
                if pool_id not in allowances:
                    raise ValueError(f"Unknown allowance for {alias}")
                pool = allowances[pool_id]
            if "units_per_task" in row:
                units = number(row["units_per_task"], f"{alias} units per task")
                if units == 0:
                    raise ValueError(f"Expected positive units per task for {alias}")
        target = match["target"] if match else None
        reasons = []
        if status != "available":
            reasons.append("outage" if status == "outage" else "availability_unknown")
        if not target:
            reasons.append(match["status"] if match else "missing_model_evidence")
        if price is None:
            reasons.append("missing_task_price")
        if kind == "included":
            if pool is None or units is None:
                reasons.append("missing_allowance_evidence")
            elif at >= pool[1]:
                reasons.append("allowance_window_closed_needs_new_snapshot")
            elif pool[0] < units:
                reasons.append("allowance_exhausted_for_task")
            else:
                capacity = pool[0] / units
        if kind == "paid":
            if budget is None:
                reasons.append("missing_paid_budget")
            elif at >= budget[1]:
                reasons.append("paid_budget_window_closed_needs_new_snapshot")
            elif price is not None and price > budget[0]:
                reasons.append("over_paid_budget")
        if reasons:
            excluded[alias] = reasons
        else:
            eligible.append({"id": alias, "kind": kind, "aa_model": target, "aa": scores[target],
                             "usd_per_task": price, "task_capacity": capacity})
    return eligible, dict(sorted(excluded.items()))


def display(value):
    return round(float(value), 6)


def decide(pool, weights):
    price_weight, included_penalty, allowance_weight = weights
    max_price = max(row["usd_per_task"] for row in pool)
    ranking = []
    for row in pool:
        price_penalty = price_weight * row["usd_per_task"] / max_price if max_price else 0
        plan_penalty = pressure = 0
        if row["kind"] == "included":
            plan_penalty = included_penalty
            pressure = allowance_weight * 10 / (10 + row["task_capacity"])
        score = row["aa"] - price_penalty - plan_penalty - pressure
        detail = {**row, "score": score, "price_penalty": price_penalty,
                  "included_penalty": plan_penalty, "allowance_penalty": pressure}
        ranking.append(detail)
    # Use exact scores, not the rounded numbers shown in the report.
    ranking.sort(key=lambda row: (-row["score"], row["id"]))
    if len(ranking) == 1:
        reason = "only_eligible_route_in_pool"
    elif ranking[0]["score"] == ranking[1]["score"]:
        reason = "tied_score_lexical_route_id"
    else:
        reason = "highest_relative_score"
    return [ranking[0]["id"]], {
        "reason": reason,
        "ranking": [{key: display(value) if isinstance(value, Fraction) else value
                     for key, value in row.items()} for row in ranking],
    }


def replay(snapshot, at):
    """Return a report for an explicit UTC instant; never query or update state."""
    fields(snapshot, "snapshot", ("schema", "account", "captured_at", "aa", "roster"),
           ("allowances", "paid_budget"))
    if type(snapshot["schema"]) is not int or snapshot["schema"] != 1:
        raise ValueError("Expected snapshot schema 1")
    account = text(snapshot["account"], "account")
    captured = timestamp(snapshot["captured_at"], "captured_at")
    instant = timestamp(at, "replay time")
    if instant < captured or instant - captured > ROSTER_AGE:
        raise ValueError("Snapshot is future-dated or stale at replay")
    scores = intelligence(snapshot["aa"], captured, instant)
    allowances = snapshot.get("allowances", {})
    if not isinstance(allowances, dict):
        raise ValueError("Expected an allowance map keyed by account pool")
    pools = {text(key, "allowance ID"): window(row, "allowance", "remaining_units", captured)
             for key, row in allowances.items()}
    budget = (window(snapshot["paid_budget"], "paid budget", "remaining_usd", captured)
              if "paid_budget" in snapshot else None)
    eligible, excluded = candidates(snapshot["roster"], scores, pools, budget, instant)
    nonpaid = [row for row in eligible if row["kind"] != "paid"]
    paid = [row for row in eligible if row["kind"] == "paid"]
    pool = nonpaid or paid
    tiers, decisions = {}, {}
    for tier, weights in TIERS.items():
        if pool:
            tiers[tier], decisions[tier] = decide(pool, weights)
        else:
            tiers[tier], decisions[tier] = [], {"reason": "no_eligible_route", "ranking": []}
    return {
        "policy": POLICY, "account": account, "captured_at": snapshot["captured_at"], "replay_at": at,
        "aa_version": snapshot["aa"]["version"], "aa_as_of": snapshot["aa"]["as_of"],
        "pool": "nonpaid" if nonpaid else "paid_fallback" if paid else "none",
        "paid_held_in_reserve": sorted(row["id"] for row in paid) if nonpaid else [],
        "tiers": tiers, "decisions": decisions, "excluded": excluded,
    }


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def invalid_constant(_):
    raise ValueError("Nonfinite JSON number")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True, help="Saved account roster snapshot (JSON)")
    parser.add_argument("--at", required=True, help="Explicit replay time in UTC (e.g. 2026-12-21T12:00:00Z)")
    args = parser.parse_args()
    try:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"), object_pairs_hook=unique_object,
                              parse_float=Decimal, parse_constant=invalid_constant)
        report = replay(snapshot, args.at)
    except (OSError, ValueError, InvalidOperation) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
