"""Account-specific OpenCode Go shared percentage allowance accounting.

Plan terms, model limits and provider observations come only from the supplied
operator document. This module does not discover plans, prices or resets.
"""

import argparse
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from fractions import Fraction
import json
import re
from pathlib import Path


WINDOWS = (
    ("5h", Fraction(1, 5)),
    ("weekly", Fraction(1, 2)),
    ("monthly", Fraction(1, 1)),
)
TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:[0-5]\d)",
    re.ASCII,
)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ZERO = Fraction(0)
ONE = Fraction(1)
CAPS = dict(WINDOWS)
BOUND_FIELDS = ("reset_bounds", "provider_windows", "provider_reset_bounds")
BOUND_START = ("start", "window_start", "from")
BOUND_END = ("end", "window_end", "to", "until")
BOUND_FIELDS_ALLOWED = {
    "window", "kind", "start", "end", "window_start", "window_end",
    "from", "to", "until", "account", "plan", "source", "timezone",
}


def obj(value, required, optional, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    allowed = set(required) | set(optional)
    if extra := value.keys() - allowed:
        raise ValueError(f"unknown {label} field: {min(extra)}")
    if missing := set(required) - value.keys():
        raise ValueError(f"missing {label} field: {min(missing)}")
    return value


def text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def day(value, label):
    value = text(value, label)
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label} must use YYYY-MM-DD") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{label} must use YYYY-MM-DD")
    return parsed


def instant(value, label):
    if isinstance(value, str) and TIMESTAMP.fullmatch(value):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    raise ValueError(f"{label} must be a timestamp with a UTC offset")


def stamp(value):
    return value.isoformat().replace("+00:00", "Z")


def number(value, label, *, positive=False):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError(f"{label} must be a nonnegative decimal or null")
    try:
        result = Decimal(str(value))
    except DecimalException as exc:
        raise ValueError(f"{label} must be a nonnegative decimal or null") from exc
    if not result.is_finite() or result < 0:
        raise ValueError(f"{label} must be a nonnegative decimal or null")
    if positive and result == 0:
        raise ValueError(f"{label} must be positive")
    if result.adjusted() >= 24 or result.as_tuple().exponent < -24:
        raise ValueError(f"{label} must have at most 24 digits on either side of the decimal point")
    return result if result else Decimal(0)


def exact(value):
    return Fraction(value)


def text_fraction(value, places=18):
    """Round one exact fraction once, half-even, for JSON display."""
    sign = "-" if value < 0 else ""
    value = abs(value)
    scale = 10**places
    quotient, remainder = divmod(value.numerator * scale, value.denominator)
    twice = 2 * remainder
    if twice > value.denominator or (twice == value.denominator and quotient % 2):
        quotient += 1
    whole, fraction = divmod(quotient, scale)
    if places == 0:
        return sign + str(whole)
    digits = str(fraction).rjust(places, "0").rstrip("0")
    return sign + (f"{whole}.{digits}" if digits else str(whole))


def text_percent(value, places=18):
    return text_fraction(value * 100, places)


def whole_percent(value):
    """Whole-percent dashboard value, rounded half-even from the exact sum."""
    scaled = value * 100
    quotient, remainder = divmod(scaled.numerator, scaled.denominator)
    twice = 2 * remainder
    if twice > scaled.denominator or (twice == scaled.denominator and quotient % 2):
        quotient += 1
    return quotient


def pick_field(row, keys, label):
    present = [key for key in keys if key in row]
    if len(present) > 1:
        raise ValueError(f"supply only one {label} field")
    return row[present[0]] if present else None


def add_bound(entries, item, label, kind, default_account, default_plan):
    if isinstance(item, (list, tuple)):
        if len(item) != 2 or kind is None:
            raise ValueError(f"{label} bound must be an object with start and end")
        item = {"start": item[0], "end": item[1]}
    if not isinstance(item, dict):
        raise ValueError(f"{label} bound must be an object")
    if extra := item.keys() - BOUND_FIELDS_ALLOWED:
        raise ValueError(f"unknown {label} bound field: {min(extra)}")
    declared = item.get("window", item.get("kind"))
    if "window" in item and "kind" in item and item["window"] != item["kind"]:
        raise ValueError(f"{label} bound has conflicting window kinds")
    entry_kind = declared if declared is not None else kind
    if entry_kind not in CAPS:
        raise ValueError(f"{label} bound window must be 5h, weekly or monthly")
    if kind is not None and entry_kind != kind:
        raise ValueError(f"{label} bound window does not match its key")
    start_raw = pick_field(item, BOUND_START, f"{label} start")
    end_raw = pick_field(item, BOUND_END, f"{label} end")
    if start_raw is None or end_raw is None:
        raise ValueError(f"{label} bound requires start and end timestamps")
    start = instant(start_raw, f"{label} start")
    end = instant(end_raw, f"{label} end")
    if end <= start:
        raise ValueError(f"{label} bound end must be later than start")
    account = item.get("account", default_account)
    plan = item.get("plan", default_plan)
    if account is not None:
        account = text(account, f"{label} account")
        if default_account is not None and account != default_account:
            raise ValueError(f"{label} bound account does not match its scope")
    if plan is not None:
        plan = text(plan, f"{label} plan")
        if default_plan is not None and plan != default_plan:
            raise ValueError(f"{label} bound plan does not match its scope")
    if "source" in item:
        text(item["source"], f"{label} source")
    if "timezone" in item:
        text(item["timezone"], f"{label} timezone")
    entries.append({"window": entry_kind, "start": start, "end": end,
                    "account": account, "plan": plan})


def add_bound_spec(entries, spec, label, kind, default_account, default_plan):
    if isinstance(spec, list):
        if len(spec) == 2 and all(isinstance(value, str) for value in spec):
            add_bound(entries, spec, label, kind, default_account, default_plan)
        else:
            for item in spec:
                add_bound(entries, item, label, kind, default_account, default_plan)
        return
    if isinstance(spec, dict):
        if not (spec.keys() & (set(BOUND_START) | set(BOUND_END) | {"window", "kind"})):
            wrapper = next((key for key in ("bounds", "windows") if key in spec), None)
            if wrapper is not None and len(spec) == 1:
                add_bound_spec(entries, spec[wrapper], label, kind,
                               default_account, default_plan)
                return
        add_bound(entries, spec, label, kind, default_account, default_plan)
        return
    raise ValueError(f"{label} bound must be an object or array")


def parse_bound_value(value, label, *, default_kind=None,
                      default_account=None, default_plan=None):
    entries = []
    if isinstance(value, dict):
        if value.keys() & (set(BOUND_START) | set(BOUND_END) | {"window", "kind"}):
            add_bound(entries, value, label, default_kind, default_account, default_plan)
        else:
            for key, spec in value.items():
                if key not in CAPS:
                    raise ValueError(f"unknown {label} window: {key}")
                if default_kind is not None and key != default_kind:
                    raise ValueError(f"{label} bound window does not match its key")
                add_bound_spec(entries, spec, label, key, default_account, default_plan)
    elif isinstance(value, list):
        if (len(value) == 2 and all(isinstance(item, str) for item in value)
                and default_kind is not None):
            add_bound(entries, value, label, default_kind, default_account, default_plan)
        else:
            for item in value:
                kind = item.get("window", item.get("kind")) if isinstance(item, dict) else None
                add_bound(entries, item, label,
                          kind if kind is not None else default_kind,
                          default_account, default_plan)
    else:
        raise ValueError(f"{label} must be an object or array")
    grouped = {}
    for entry in entries:
        key = (entry["account"], entry["plan"], entry["window"])
        grouped.setdefault(key, []).append(entry)
    for key, windows in grouped.items():
        windows.sort(key=lambda entry: entry["start"])
        for earlier, later in zip(windows, windows[1:]):
            if later["start"] < earlier["end"]:
                raise ValueError(f"{label} reset bounds overlap for {key[2]}")
    return entries


def parse_bounds(row, label, *, default_account=None, default_plan=None):
    presented = [key for key in BOUND_FIELDS if key in row]
    if len(presented) > 1:
        raise ValueError(f"supply only one {label} reset bounds field")
    if not presented:
        return []
    key = presented[0]
    return parse_bound_value(row[key], f"{label} {key}",
                             default_account=default_account, default_plan=default_plan)


def parse_plans(rows):
    if not isinstance(rows, list):
        raise ValueError("plans must be an array")
    plans = []
    seen = set()
    for row in rows:
        obj(row, ("account", "plan", "effective_from", "models"),
            ("effective_to", "normalized_monthly_limit", "currency", "source")
            + BOUND_FIELDS, "plan")
        account = text(row["account"], "account")
        name = text(row["plan"], "plan")
        start = day(row["effective_from"], "effective_from")
        end = None if row.get("effective_to") is None else day(row["effective_to"], "effective_to")
        if end is not None and end <= start:
            raise ValueError("effective_to must be later than effective_from")
        currency = row.get("currency", "USD")
        if currency != "USD":
            raise ValueError("only USD Go allowance examples are supported")
        if "source" in row:
            text(row["source"], "source")
        reset_bounds = parse_bounds(row, f"plan {account}/{name}",
                                    default_account=account, default_plan=name)
        models = row["models"]
        if not isinstance(models, dict) or not models:
            raise ValueError("models must be a nonempty object")
        limits = {}
        for model, limit in models.items():
            model = text(model, "model")
            limits[model] = exact(number(limit, f"models.{model}", positive=True))
        denominator = number(row.get("normalized_monthly_limit"),
                             "normalized_monthly_limit", positive=True)
        key = (account, name, start)
        if key in seen:
            raise ValueError(f"duplicate plan version: {account}/{name}/{start.isoformat()}")
        seen.add(key)
        plans.append(dict(account=account, plan=name, effective_from=start,
                          effective_to=end, models=limits,
                          normalized_monthly_limit=exact(denominator) if denominator is not None else None,
                          currency=currency, source=row.get("source"),
                          reset_bounds=reset_bounds))
    by_plan = {}
    for plan in plans:
        by_plan.setdefault((plan["account"], plan["plan"]), []).append(plan)
    for rows_for_plan in by_plan.values():
        rows_for_plan.sort(key=lambda p: p["effective_from"])
        for earlier, later in zip(rows_for_plan, rows_for_plan[1:]):
            if earlier["effective_to"] is None or earlier["effective_to"] > later["effective_from"]:
                raise ValueError("plan effective windows overlap")
    return plans


def active_plan(plans, account, name, when):
    for plan in plans:
        if plan["account"] != account or plan["plan"] != name:
            continue
        if plan["effective_from"] <= when and (plan["effective_to"] is None or when < plan["effective_to"]):
            return plan
    return None


def window_bounds(kind, when):
    """Local estimate-only reporting bucket bounds, never provider reset evidence.

    The five-hour buckets are fixed, non-overlapping intervals anchored at the
    UTC epoch so a late-evening request cannot produce a bucket that overlaps
    the next day's early bucket.
    """
    if when.tzinfo is None:
        raise ValueError("window timestamp must be timezone-aware")
    when = when.astimezone(timezone.utc)
    if kind == "5h":
        elapsed = when - EPOCH
        micros = (elapsed.days * 86400 + elapsed.seconds) * 1000000 + elapsed.microseconds
        span = 5 * 3600 * 1000000
        start = EPOCH + timedelta(microseconds=(micros // span) * span)
        return start, start + timedelta(hours=5)
    if kind == "weekly":
        start_day = when.replace(hour=0, minute=0, second=0, microsecond=0)
        start = start_day - timedelta(days=start_day.weekday())
        return start, start + timedelta(days=7)
    if kind == "monthly":
        start = when.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
        return start, end
    raise ValueError(f"unknown window: {kind}")


def resolve_provider_window(kind, when, account, plan, request_bounds,
                            plan_bounds, document_bounds):
    """Return explicit operator reset bounds if supplied, otherwise unknown."""
    for entries, scope in ((request_bounds, "request"), (plan_bounds, "plan"),
                           (document_bounds, "document")):
        matching = [
            entry for entry in entries
            if entry["window"] == kind
            and (entry["account"] is None or entry["account"] == account)
            and (entry["plan"] is None or entry["plan"] == plan)
        ]
        if not matching:
            continue
        containing = [entry for entry in matching
                      if entry["start"] <= when < entry["end"]]
        if not containing:
            return None, None, "unknown"
        containing.sort(
            key=lambda entry: ((entry["account"] is not None)
                               + (entry["plan"] is not None)), reverse=True)
        chosen = containing[0]
        return chosen["start"], chosen["end"], scope
    return None, None, "unknown"


def add_meter(buckets, key, row, fraction, local_fraction, list_value, cash_value,
              overage_value, model, task, bounds_source):
    meter = buckets.setdefault(key, {
        "requests": [], "known": ZERO, "unknown": 0,
        "local_estimate_known": ZERO, "local_estimate_unknown": 0,
        "list": [], "cash": [], "overage": [], "by_model": {}, "by_task": {},
        "bounds_source": bounds_source,
    })
    meter["requests"].append(row)
    if fraction is None:
        meter["unknown"] += 1
    else:
        meter["known"] += fraction
    if local_fraction is None:
        meter["local_estimate_unknown"] += 1
    else:
        meter["local_estimate_known"] += local_fraction
    meter["list"].append(list_value)
    meter["cash"].append(cash_value)
    meter["overage"].append(overage_value)
    model_entry = meter["by_model"].setdefault(model, {
        "known": ZERO, "unknown": 0, "count": 0})
    model_entry["count"] += 1
    if fraction is None:
        model_entry["unknown"] += 1
    else:
        model_entry["known"] += fraction
    task_entry = meter["by_task"].setdefault(task, {
        "known": ZERO, "unknown": 0, "count": 0,
        "local_estimate_known": ZERO, "local_estimate_unknown": 0,
        "list": [], "cash": [], "overage": [],
    })
    task_entry["count"] += 1
    if fraction is None:
        task_entry["unknown"] += 1
    else:
        task_entry["known"] += fraction
    if local_fraction is None:
        task_entry["local_estimate_unknown"] += 1
    else:
        task_entry["local_estimate_known"] += local_fraction
    task_entry["list"].append(list_value)
    task_entry["cash"].append(cash_value)
    task_entry["overage"].append(overage_value)


def by_task_rows(meter, bounds_known):
    rows = []
    for task, entry in sorted(meter["by_task"].items(),
                              key=lambda item: (item[0] is None, item[0] or "")):
        used = None if entry["unknown"] or not bounds_known else entry["known"]
        local_used = None if entry["local_estimate_unknown"] else entry["local_estimate_known"]
        rows.append({
            "task": task,
            "request_count": entry["count"],
            "unknown_count": entry["unknown"],
            "used_fraction": text_fraction(used) if used is not None else None,
            "used_percent": text_percent(used) if used is not None else None,
            "known_used_fraction": text_fraction(entry["known"]),
            "local_estimate_fraction": text_fraction(local_used) if local_used is not None else None,
            "local_estimate_percent": text_percent(local_used) if local_used is not None else None,
            "list_cost_usd": stream(entry["list"]),
            "cash_usd": stream(entry["cash"]),
            "overage_usd": stream(entry["overage"]),
        })
    return rows


def output_meter(key, meter, *, estimate_only, bounds_status, bounds_source):
    account, plan_name, effective_from, kind, start, end = key
    cap = CAPS[kind]
    bounds_known = bounds_status in ("explicit", "local_estimate")
    used = None if (meter["unknown"] or not bounds_known) else meter["known"]
    local_used = None if meter["local_estimate_unknown"] else meter["local_estimate_known"]
    remaining = max(ZERO, cap - used) if used is not None else None
    return {
        "account": account, "plan": plan_name,
        "plan_effective_from": effective_from,
        "window": kind, "window_start": stamp(start) if start is not None else None,
        "window_end": stamp(end) if end is not None else None,
        "estimate_only": estimate_only,
        "bounds_status": bounds_status,
        "bounds_source": bounds_source,
        "provider_reset_bounds": "unknown" if estimate_only or not bounds_known else "explicit",
        "request_count": len(meter["requests"]), "unknown_count": meter["unknown"],
        "cap_fraction": text_fraction(cap), "cap_percent": text_percent(cap),
        "used_fraction": text_fraction(used) if used is not None else None,
        "used_percent": text_percent(used) if used is not None else None,
        "known_used_fraction": text_fraction(meter["known"]),
        "known_used_percent": text_percent(meter["known"]),
        "local_estimate_fraction": text_fraction(local_used) if local_used is not None else None,
        "local_estimate_percent": text_percent(local_used) if local_used is not None else None,
        "local_estimate_dashboard_percent": whole_percent(local_used) if local_used is not None else None,
        "known_local_estimate_fraction": text_fraction(meter["local_estimate_known"]),
        "known_local_estimate_percent": text_percent(meter["local_estimate_known"]),
        "local_estimate_unknown_count": meter["local_estimate_unknown"],
        "dashboard_percent": whole_percent(used) if used is not None else None,
        "remaining_fraction": text_fraction(remaining) if remaining is not None else None,
        "remaining_percent": text_percent(remaining) if remaining is not None else None,
        "exceeded": (used > cap) if used is not None else None,
        "list_cost_usd": stream(meter["list"]),
        "cash_usd": stream(meter["cash"]),
        "overage_usd": stream(meter["overage"]),
        "by_model": [
            {
                "model": model,
                "request_count": entry["count"],
                "unknown_count": entry["unknown"],
                "used_fraction": (text_fraction(entry["known"])
                                  if bounds_known and not entry["unknown"] else None),
                "used_percent": (text_percent(entry["known"])
                                 if bounds_known and not entry["unknown"] else None),
                "known_used_fraction": text_fraction(entry["known"]),
            }
            for model, entry in sorted(meter["by_model"].items())
        ],
        "by_task": by_task_rows(meter, bounds_known),
    }


def provider_value(row):
    dotted = "opencode.allowance" in row
    plain = "opencode_allowance" in row
    if dotted and plain:
        raise ValueError("supply only one of opencode.allowance and opencode_allowance")
    key = "opencode.allowance" if dotted else ("opencode_allowance" if plain else None)
    if key is None:
        return key, None, False
    return key, number(row[key], key), True


def request_denominator(row):
    dotted = "opencode.allowance_denominator" in row
    plain = "allowance_denominator" in row
    if dotted and plain:
        raise ValueError("supply only one allowance denominator field")
    key = "opencode.allowance_denominator" if dotted else ("allowance_denominator" if plain else None)
    if key is None:
        return None
    return number(row[key], key, positive=True)


def stream(values):
    known = [value for value in values if value is not None]
    subtotal = sum(known, Decimal(0))
    unknown = len(values) - len(known)
    return {
        "total": None if unknown else text_fraction(exact(subtotal)),
        "known_subtotal": text_fraction(exact(subtotal)),
        "unknown_count": unknown,
    }


REQUEST_REQUIRED = ("account", "plan", "model", "at")
REQUEST_OPTIONAL = (
    "id", "task", "list_cost_usd", "opencode.allowance", "opencode_allowance",
    "allowance_denominator", "opencode.allowance_denominator",
    "cash_usd", "overage_usd", "billing",
) + BOUND_FIELDS


def reconcile(document):
    obj(document, ("plans", "requests"), BOUND_FIELDS, "document")
    document_bounds = parse_bounds(document, "document")
    plans = parse_plans(document["plans"])
    requests = document["requests"]
    if not isinstance(requests, list):
        raise ValueError("requests must be an array")

    rows = []
    local_meters = {}
    provider_meters = {}
    denominators = {}
    seen_ids = set()
    for index, raw in enumerate(requests):
        obj(raw, REQUEST_REQUIRED, REQUEST_OPTIONAL, "request")
        ident = raw.get("id")
        if ident is not None:
            ident = text(ident, "id")
            if ident in seen_ids:
                raise ValueError(f"duplicate request id: {ident}")
            seen_ids.add(ident)
        account = text(raw["account"], "account")
        plan_name = text(raw["plan"], "plan")
        model = text(raw["model"], "model")
        task_value = raw.get("task")
        task = None if task_value is None else text(task_value, "task")
        when = instant(raw["at"], "at")
        issues = []
        plan = active_plan(plans, account, plan_name, when.date())
        request_bounds = parse_bounds(raw, f"request {index}",
                                      default_account=account, default_plan=plan_name)
        list_value = number(raw.get("list_cost_usd"), "list_cost_usd")
        provider_key, provider_amount, provider_present = provider_value(raw)
        if provider_present and provider_amount is None:
            issues.append("missing_opencode_allowance")
        explicit_denominator = request_denominator(raw)
        if explicit_denominator is not None:
            explicit_denominator = exact(explicit_denominator)
        billing = raw.get("billing", "allowance")
        if billing not in ("allowance", "overage", "cash"):
            raise ValueError("billing must be allowance, overage or cash")
        cash = number(raw.get("cash_usd"), "cash_usd")
        overage = number(raw.get("overage_usd"), "overage_usd")
        if cash is not None and overage is not None and overage > cash:
            issues.append("overage_exceeds_cash")

        row = {
            "id": ident, "task": task, "account": account, "plan": plan_name,
            "plan_effective_from": plan["effective_from"].isoformat() if plan else None,
            "model": model, "at": stamp(when), "billing": billing,
            "list_cost_usd": text_fraction(exact(list_value)) if list_value is not None else None,
            "opencode_allowance": text_fraction(exact(provider_amount)) if provider_amount is not None else None,
            "allowance_denominator": text_fraction(exact(explicit_denominator)) if explicit_denominator is not None else None,
            "overage_usd": text_fraction(exact(overage)) if overage is not None else None,
            "cash_usd": None,
            "allowance_fraction": None, "allowance_percent": None,
            "local_estimate_fraction": None, "local_estimate_percent": None,
            "local_estimate_dashboard_percent": None,
            "dashboard_percent": None, "basis": "unknown",
            "list_cost_fraction": None, "reconciliation_delta_fraction": None,
            "provider_windows": {
                kind: {"window_start": None, "window_end": None,
                       "bounds_status": "unknown", "bounds_source": "unknown",
                       "bounds_scope": None}
                for kind, _ in WINDOWS
            },
            "issues": issues,
        }
        if plan is None:
            issues.append("no_active_plan")
            rows.append(row)
            continue

        resolved_windows = {}
        for kind, _ in WINDOWS:
            pstart, pend, pscope = resolve_provider_window(
                kind, when, account, plan_name, request_bounds,
                plan["reset_bounds"], document_bounds)
            resolved_windows[kind] = (pstart, pend, pscope)
            explicit = pstart is not None
            row["provider_windows"][kind] = {
                "window_start": stamp(pstart) if explicit else None,
                "window_end": stamp(pend) if explicit else None,
                "bounds_status": "explicit" if explicit else "unknown",
                "bounds_source": "operator" if explicit else "unknown",
                "bounds_scope": pscope if explicit else None,
            }

        cash_value = None
        overage_value = None
        model_limit = plan["models"].get(model)
        list_fraction = None
        if list_value is not None and model_limit is not None:
            list_fraction = exact(list_value) / model_limit
        row["list_cost_fraction"] = text_fraction(list_fraction) if list_fraction is not None else None

        fraction = None
        local_fraction = None
        if billing in ("overage", "cash"):
            if provider_present and provider_amount is not None and provider_amount != 0:
                issues.append("overage_uses_allowance")
            fraction = ZERO
            local_fraction = ZERO
            row["basis"] = billing
            overage_value = overage
            if cash is None and overage is None:
                issues.append("missing_cash")
            else:
                cash_value = cash if cash is not None else overage
                row["cash_usd"] = text_fraction(exact(cash_value))
        else:
            local_fraction = list_fraction
            if provider_present:
                if provider_amount is None:
                    fraction = None
                    row["basis"] = "unknown"
                else:
                    plan_denominator = plan["normalized_monthly_limit"]
                    denominator = explicit_denominator if explicit_denominator is not None else plan_denominator
                    if explicit_denominator is not None and plan_denominator is not None and explicit_denominator != plan_denominator:
                        issues.append("denominator_mismatch")
                        fraction = None
                        row["basis"] = "unknown"
                    elif denominator is None or denominator == 0:
                        issues.append("missing_allowance_denominator")
                        fraction = None
                        row["basis"] = "unknown"
                    else:
                        scope = (account, plan_name, plan["effective_from"])
                        chosen = exact(denominator)
                        if scope in denominators and denominators[scope] != chosen:
                            issues.append("denominator_mismatch")
                            fraction = None
                            row["basis"] = "unknown"
                        else:
                            denominators[scope] = chosen
                            fraction = exact(provider_amount) / chosen
                            row["basis"] = "provider_normalized"
                            if list_fraction is not None:
                                row["reconciliation_delta_fraction"] = text_fraction(
                                    fraction - list_fraction)
            else:
                if list_value is None:
                    issues.append("missing_list_cost")
                elif model_limit is None:
                    issues.append("missing_model_limit")
                else:
                    fraction = list_fraction
                    row["basis"] = "list_cost_ratio"
            overage_value = overage if overage is not None else Decimal(0)
            row["overage_usd"] = text_fraction(exact(overage_value))
            if cash is None and overage is None:
                cash_value = Decimal(0)
                row["cash_usd"] = "0"
            else:
                cash_value = cash if cash is not None else overage
                row["cash_usd"] = text_fraction(exact(cash_value))

        if local_fraction is not None:
            row["local_estimate_fraction"] = text_fraction(local_fraction)
            row["local_estimate_percent"] = text_percent(local_fraction)
            row["local_estimate_dashboard_percent"] = whole_percent(local_fraction)
        if fraction is not None:
            row["allowance_fraction"] = text_fraction(fraction)
            row["allowance_percent"] = text_percent(fraction)
            row["dashboard_percent"] = whole_percent(fraction)
        rows.append(row)

        effective = plan["effective_from"].isoformat()
        for kind, _ in WINDOWS:
            start, end = window_bounds(kind, when)
            local_key = (account, plan_name, effective, kind, start, end)
            add_meter(local_meters, local_key, row, fraction, local_fraction,
                      list_value, cash_value, overage_value, model, task,
                      "local_reporting_bucket")
            pstart, pend, pscope = resolved_windows[kind]
            provider_source = f"operator_{pscope}" if pstart is not None else "unknown"
            provider_key = (account, plan_name, effective, kind, pstart, pend)
            add_meter(provider_meters, provider_key, row, fraction, local_fraction,
                      list_value, cash_value, overage_value, model, task, provider_source)

    order = {kind: position for position, (kind, _) in enumerate(WINDOWS)}

    def meter_sort_key(item):
        key = item[0]
        return (key[0], key[1], key[2], order[key[3]],
                key[4].isoformat() if key[4] is not None else "",
                key[5].isoformat() if key[5] is not None else "")

    output_meters = [
        output_meter(key, meter, estimate_only=True,
                     bounds_status="local_estimate",
                     bounds_source="local_reporting_bucket")
        for key, meter in sorted(local_meters.items(), key=meter_sort_key)
    ]
    output_provider = []
    for key, meter in sorted(provider_meters.items(), key=meter_sort_key):
        explicit = key[4] is not None
        output_provider.append(output_meter(
            key, meter, estimate_only=False,
            bounds_status="explicit" if explicit else "unknown",
            bounds_source=meter["bounds_source"] if explicit else "unknown"))
    return {
        "plan_kind": "go_shared_percentage",
        "windows": {"5h": "20%", "weekly": "50%", "monthly": "100%"},
        "requests": rows,
        "meters": output_meters,
        "reporting_buckets": output_meters,
        "local_buckets": output_meters,
        "provider_windows": output_provider,
        "provider_meters": output_provider,
    }


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"),
                      parse_float=Decimal, parse_int=Decimal,
                      object_pairs_hook=unique_object)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Explicit plans and requests JSON")
    args = parser.parse_args()
    try:
        result = reconcile(load(args.input))
    except (OSError, ValueError, DecimalException, TypeError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
