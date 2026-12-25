"""Routing policy and conservative admission accounting for token-only routes."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
import json
from pathlib import Path
import sqlite3
import sys

MICRODOLLARS_PER_DOLLAR = 1_000_000
SQLITE_INTEGER_MAX = 2**63 - 1
TASKS = ("debug", "feature", "long_context", "review")
# Uncached input, cache reads, separately billed cache writes, output.
TOKEN_MIX = {
    "debug": (30_000, 100_000, 20_000, 5_000),
    "feature": (45_000, 160_000, 35_000, 12_000),
    "long_context": (100_000, 400_000, 80_000, 15_000),
    "review": (60_000, 180_000, 40_000, 12_000),
}


def model_is_allowed(model):
    return isinstance(model, str) and bool(model) and "deepseek" not in model.casefold()


def validate_litellm_models(config):
    for deployment in config["model_list"]:
        model = deployment["litellm_params"]["model"]
        if not model_is_allowed(model):
            raise ValueError("LiteLLM deployment is blocked by model policy")


def price(value):
    if value is None or type(value) not in (Decimal, int, float, str):
        return None
    try:
        rate = Decimal(str(value))
    except ArithmeticError:
        return None
    return rate if rate.is_finite() and rate >= 0 else None


def task_cost(rates, mix):
    if len(rates) != len(mix):
        raise ValueError("token mix and rates must have matching buckets")
    cost = Decimal(0)
    for rate, tokens in zip(rates, mix):
        if tokens:
            if (rate := price(rate)) is None:
                return None
            cost += tokens * rate
    return cost / MICRODOLLARS_PER_DOLLAR


@dataclass(frozen=True)
class Route:
    id: str
    rank: int
    context: int
    max_output: int
    data_classes: frozenset
    tasks: frozenset
    tools: bool
    approved: bool
    cost_class: str
    rates: tuple
    # This must bound every billable input bucket for a single request.
    # Zero-marginal routes can use zero here.
    billing_input_bound: int = 0

    def reservation(self, output):
        if not self.approved or len(self.rates) != 4:
            return None
        rates = tuple(map(price, self.rates))
        if None in rates:
            return None
        if self.cost_class == "company_free":
            return 0 if not any(rates) else None
        if self.cost_class != "paid" or self.billing_input_bound < self.context:
            return None
        # Assume input, cache reads and cache writes can all be billed, and output
        # includes reasoning. Only verified token-only, provider-capped routes qualify.
        upper = self.billing_input_bound * sum(rates[:3]) + output * rates[3]
        return int(upper.to_integral_value(rounding=ROUND_CEILING)) if upper > 0 else None


@dataclass(frozen=True)
class Work:
    task: str
    rank: int
    context: int
    output: int
    data_class: str
    tools: bool = True
    tool_failures: int = 0


def choose(routes, work, *, pinned=None, unavailable=(), ranking=None):
    """Return eligible candidates in order. The caller must reserve before dispatch."""
    if work.task not in TASKS or not work.data_class or work.context <= 0 or work.output <= 0:
        return []
    rank = max(work.rank, pinned.rank + 1 if pinned and work.tool_failures >= 2 else work.rank)

    def order(route):
        return (
            route.cost_class != "company_free",
            not pinned or route.id != pinned.id,
            (ranking or {}).get(route.id, float("inf")),
            route.rank,
            route.id,
        )

    return sorted((
        route for route in routes
        if route.id not in unavailable and route.rank >= rank
        and work.task in route.tasks and work.data_class in route.data_classes
        and work.context + work.output <= route.context and work.output <= route.max_output
        and (route.tools or not work.tools) and route.reservation(work.output) is not None
    ), key=order)


class PaidBudget:
    """Keep worst-case paid admission charges for the UTC calendar month.

    Keeping reservations through disconnects and crashes bounds spending independently
    of delayed LiteLLM accounting. Use a single persistent ledger for every paid route.
    """

    def __init__(self, path, limit):
        if type(limit) is not int or not 0 < limit <= SQLITE_INTEGER_MAX:
            raise ValueError("invalid budget")
        self.path = path
        self.limit = limit
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS reserved (month TEXT PRIMARY KEY, total INTEGER NOT NULL)")

    def reserve(self, upper_bound, *, now=None):
        if upper_bound == 0:
            return True
        if upper_bound is None or not 0 < upper_bound <= self.limit:
            return False
        instant = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
        month = instant.strftime("%Y-%m")
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO reserved VALUES (?, 0)", (month,))
            result = db.execute(
                "UPDATE reserved SET total = total + ? WHERE month = ? AND total <= ?",
                (upper_bound, month, self.limit - upper_bound),
            )
            return result.rowcount == 1


def decision_payload(text):
    return {
        "model": "strands-decider:2b-nvfp4",
        "state": text[-4000:],
        "keep_alive": "5m",
        "questions": {
            "complexity": {
                "type": "choice",
                "instructions": "Classify the engineering complexity of this request.",
                "criteria": {
                    "routine": "Scoped diagnosis or small known change",
                    "complex": "Multi-file debugging, feature implementation, or uncertain root cause",
                    "critical": "High-risk review, production impact, or system-wide reasoning",
                },
            }
        },
    }


def decision_rank(response):
    try:
        result = response["answers"]["complexity"]
        ranks = {"routine": 1, "complex": 2, "critical": 3}
        if result.get("abstain") or result.get("low_confidence"):
            return 3
        return ranks[result["choice"]]
    except (AttributeError, KeyError, TypeError):
        return 3


if __name__ == "__main__":
    try:
        validate_litellm_models(json.loads(Path(sys.argv[1]).read_text()))
    except (IndexError, KeyError, OSError, TypeError, ValueError):
        sys.exit("LiteLLM configuration did not pass model policy validation")
