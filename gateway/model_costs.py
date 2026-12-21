"""Reconcile synthetic billing data from a local JSON file."""

import argparse
from datetime import date
from decimal import Decimal, DecimalException, Inexact, localcontext
from fractions import Fraction
import json


TOKENS = ("uncached_input", "cache_read", "cache_write", "visible_output", "reasoning")
DEBITS = ("list", "gateway", "confirmed")
SCOPE = ("pool", "account", "period", "currency")
ZERO = Decimal(0)


def obj(value, fields, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    if extra := value.keys() - set(fields):
        raise ValueError(f"unknown {label} field: {min(extra)}")
    return value


def array(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    return value


def text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def day(value, label):
    value = text(value, label)
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"{label} must use YYYY-MM-DD")
    return parsed


def number(value, label, *, integer=False):
    if value is None:
        return None
    if not isinstance(value, (str, Decimal)):
        raise ValueError(f"{label} must be a decimal or null")
    try:
        result = Decimal(value)
    except DecimalException as exc:
        raise ValueError(f"{label} must be a decimal or null") from exc
    if (not result.is_finite() or result < 0 or result.adjusted() >= 24
            or result.as_tuple().exponent < -24):
        raise ValueError(f"{label} must be nonnegative with at most 24 digits on either side of the decimal point")
    if integer and result != result.to_integral_value():
        raise ValueError(f"{label} must be a whole token count")
    return result if result else ZERO


def scope(row):
    return tuple(text(row.get(field), field) for field in SCOPE)


def unique(mapping, key, value, label):
    if key in mapping:
        raise ValueError(f"duplicate {label}: {key}")
    mapping[key] = value


def read_rates(rows):
    rates = {}
    for row in array(rows, "rates"):
        obj(row, ("model", "currency", "effective_date", "per_token", "per_request"), "rate")
        model = text(row.get("model"), "model")
        currency = text(row.get("currency"), "currency")
        effective = day(row.get("effective_date"), "effective_date")
        tokens = obj(row.get("per_token", {}), TOKENS, "per_token")
        per_token = {name: number(tokens.get(name), name) for name in TOKENS}
        per_request = number(row.get("per_request", ZERO), "per_request")
        unique(rates.setdefault((model, currency), {}), effective, (per_token, per_request), "rate date")
    return {key: sorted(versions.items(), reverse=True) for key, versions in rates.items()}


def read_discount(value):
    discount = number(value, "discount")
    if discount is not None and discount > 1:
        raise ValueError("discount must be a fraction from 0 to 1")
    return discount


def read_accounts(rows):
    accounts = {}
    for row in array(rows, "accounts"):
        obj(row, (*SCOPE, "discount", "model_discounts", "fixed_fee", "plan"), "account")
        discount = read_discount(row.get("discount"))
        model_discounts = row.get("model_discounts", {})
        if not isinstance(model_discounts, dict):
            raise ValueError("model_discounts must be an object")
        model_discounts = {text(model, "discount model"): read_discount(value)
                           for model, value in model_discounts.items()}
        fee = row.get("fixed_fee")
        if fee is not None:
            obj(fee, DEBITS, "fixed_fee")
            fee = {name: number(fee.get(name), name) for name in DEBITS}
        plan = row.get("plan")
        if plan is not None:
            obj(plan, ("kind", "budget", "limits"), "plan")
            if plan.get("kind") == "dollars" and "limits" not in plan:
                budget = number(plan.get("budget"), "budget")
                if budget is None:
                    raise ValueError("dollars plan requires a budget")
                plan = ("dollars", budget)
            elif plan.get("kind") == "allowance" and "budget" not in plan:
                limits = plan.get("limits")
                if not isinstance(limits, dict) or not limits:
                    raise ValueError("allowance plan requires per-model limits")
                limits = {text(model, "limit model"): number(limit, "limit") for model, limit in limits.items()}
                if not all(limits.values()):
                    raise ValueError("allowance limits must be positive")
                plan = ("allowance", limits)
            else:
                raise ValueError("plan must specify a dollars budget or allowance limits")
        unique(accounts, scope(row), (discount, model_discounts, fee, plan), "account scope")
    return accounts


def list_cost(counts, price):
    if price is None:
        return None
    per_token, total = price
    if total is None:
        return None
    for name in TOKENS:
        count, rate = counts[name], per_token[name]
        if count == 0 or rate == 0:
            continue
        if count is None or rate is None:
            return None
        total += count * rate
    return total


def total_debits(rows):
    totals = {}
    for name in DEBITS:
        known = [row[name] for row in rows if row[name] is not None]
        unknown = len(rows) - len(known)
        subtotal = sum(known, ZERO)
        totals[name] = {"total": None if unknown else subtotal,
                        "known_subtotal": subtotal, "unknown_count": unknown}
    return totals


def percentage(fraction):
    # Round once, half-even, to 18 decimal places without rounding the ratios first.
    scale = 10**18
    quotient, remainder = divmod(fraction.numerator * 100 * scale, fraction.denominator)
    twice = 2 * remainder
    if twice > fraction.denominator or (twice == fraction.denominator and quotient % 2):
        quotient += 1
    return Decimal(quotient).scaleb(-18)


def plan_balance(plan, rows):
    if plan is None:
        return None
    kind, terms = plan
    if kind == "dollars":
        spend = total_debits([row["debits"] for row in rows])["gateway"]
        return {"kind": kind, "budget": terms, "spend": spend,
                "remaining": None if spend["total"] is None else terms - spend["total"]}
    used = Fraction(0)
    unknown = 0
    for row in rows:
        units, limit = row["allowance_units"], terms.get(row["model"])
        if units == 0:
            continue
        if units is None or limit is None:
            unknown += 1
        else:
            used += Fraction(units) / Fraction(limit)
    return {"kind": kind, "used_percent": None if unknown else percentage(used),
            "known_used_percent": percentage(used), "unknown_count": unknown}


def reconcile(document):
    obj(document, ("rates", "accounts", "attempts"), "document")
    rates = read_rates(document.get("rates", []))
    accounts = read_accounts(document.get("accounts", []))
    attempts = array(document.get("attempts"), "attempts")
    with localcontext() as ctx:
        # Each operand has at most 24 integral and 24 fractional digits.
        ctx.prec = 160 + len(str(len(attempts)))
        ctx.traps[Inexact] = True
        return report(attempts, rates, accounts)


def report(attempts, rates, accounts):
    charges = {}
    account_rows = {key: [] for key in accounts}
    model_rows, task_rows = {}, {}
    for row in attempts:
        obj(row, (*SCOPE, "charge_id", "task", "model", "date", "source", "status", "counts",
                  "confirmed_debit", "allowance_units"), "attempt")
        charge_id = text(row.get("charge_id"), "charge_id")
        if charge_id in charges:
            raise ValueError(f"duplicate charge_id: {charge_id}")
        key = scope(row)
        task, model = text(row.get("task"), "task"), text(row.get("model"), "model")
        when = day(row.get("date"), "date")
        effective, price = next(((effective, price) for effective, price in rates.get((model, key[3]), ())
                                 if effective <= when), (None, None))
        observed = obj(row.get("counts", {}), TOKENS, "counts")
        counts = {name: number(observed.get(name), name, integer=True) for name in TOKENS}
        discount, model_discounts, _, _ = accounts.get(key, (None, {}, None, None))
        discount = model_discounts.get(model, discount)
        listed = list_cost(counts, price)
        gateway = None
        if discount == 1 or listed == 0:
            gateway = ZERO
        elif listed is not None and discount is not None:
            gateway = listed * (1 - discount)
        debits = {"list": listed, "gateway": gateway,
                  "confirmed": number(row.get("confirmed_debit"), "confirmed_debit")}
        charge = dict(zip(SCOPE, key), charge_id=charge_id, task=task, model=model, date=when.isoformat(),
                      source=text(row.get("source"), "source"), status=text(row.get("status"), "status"),
                      counts=counts, rate_effective_date=effective.isoformat() if effective else None,
                      allowance_units=number(row.get("allowance_units"), "allowance_units"), debits=debits)
        charges[charge_id] = charge
        account_rows.setdefault(key, []).append(charge)
        model_rows.setdefault((*key, model), []).append(debits)
        task_rows.setdefault((*key, task), []).append(debits)

    by_account = []
    for key, rows in sorted(account_rows.items()):
        _, _, fee, plan = accounts.get(key, (None, {}, None, None))
        debits = [row["debits"] for row in rows]
        if fee is not None:
            debits.append(fee)
        by_account.append(dict(zip(SCOPE, key), fixed_fee=fee, debits=total_debits(debits),
                               plan=plan_balance(plan, rows)))
    return {"attempts": list(charges.values()), "by_account_period": by_account,
            "by_model": rollup(model_rows, "model"), "by_task": rollup(task_rows, "task")}


def rollup(groups, dimension):
    return [dict(zip((*SCOPE, dimension), key), debits=total_debits(rows))
            for key, rows in sorted(groups.items())]


def json_object(pairs):
    result = {}
    for key, value in pairs:
        unique(result, key, value, "JSON field")
    return result


def invalid_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def encode(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"cannot encode {type(value).__name__}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="path to the synthetic JSON billing fixture")
    args = parser.parse_args()
    try:
        with open(args.input, encoding="utf-8") as source:
            document = json.load(source, parse_float=Decimal, parse_int=Decimal,
                                 parse_constant=invalid_constant, object_pairs_hook=json_object)
        output = json.dumps(reconcile(document), default=encode, indent=2)
    except (OSError, ValueError, DecimalException) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")
    print(output)


if __name__ == "__main__":
    main()
