#!/usr/bin/env python3
"""Compare local SystemOne-compatible classifiers on a small development set."""

import argparse
from pathlib import Path
from http.client import HTTPException
import math
import ipaddress
import json
import statistics
import sys
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

# Use the prompts only. Labels here are development judgments, never answer keys.
calibration = {
    row["id"]: row["prompt"]
    for row in json.loads(Path(__file__).with_name("routing-calibration-fixtures.json").read_text())
}
CASES = [
    (
        "routing",
        calibration["reversal-dedup"],
        "reasoning",
        ("simple", "medium", "complex", "reasoning"),
    ),
    (
        "routing",
        calibration["visible-adjustments"],
        "medium",
        ("simple", "medium", "complex", "reasoning"),
    ),
    ("routing", "Say hello.", "simple", ("simple", "medium", "complex", "reasoning")),
    (
        "routing",
        "Summarize this short document.",
        "medium",
        ("simple", "medium", "complex", "reasoning"),
    ),
    (
        "routing",
        "Implement and test this settled multi-file feature using the existing CSV writer and test helpers.",
        "medium",
        ("simple", "medium", "complex", "reasoning"),
    ),
    (
        "routing",
        "Determine why concurrent cleanup and upload publish a manifest pointing to missing shards even "
        "though each worker checks its lease. Reconstruct the interleaving.",
        "complex",
        ("simple", "medium", "complex", "reasoning"),
    ),
    (
        "routing",
        "Prove whether this algorithm is correct for all inputs.",
        "reasoning",
        ("simple", "medium", "complex", "reasoning"),
    ),
    (
        "routing",
        "Choose between dual writes and change data capture for migrating billing records with no "
        "downtime. Weigh ordering, recovery and storage cost.",
        "reasoning",
        ("simple", "medium", "complex", "reasoning"),
    ),
    ("skill", "Create a spreadsheet with formulas.", "spreadsheet", ("spreadsheet", "none")),
    ("skill", "Answer a simple greeting.", "none", ("spreadsheet", "none")),
    (
        "preference",
        "Always use concise responses in future conversations.",
        "persistent",
        ("persistent", "temporary"),
    ),
    ("preference", "For this response only, be concise.", "temporary", ("persistent", "temporary")),
    (
        "preference",
        "Existing: Always be brief. Proposed: Always be concise.",
        "duplicate",
        ("duplicate", "contradiction", "exception"),
    ),
    (
        "preference",
        "Existing: Always be brief. Proposed: Always be verbose.",
        "contradiction",
        ("duplicate", "contradiction", "exception"),
    ),
    (
        "preference",
        "Existing: Always be brief. Proposed: Be detailed for technical explanations.",
        "exception",
        ("duplicate", "contradiction", "exception"),
    ),
]


def endpoint(value):
    url = urlsplit(value)
    try:
        local = ipaddress.ip_address(url.hostname or "").is_loopback
    except ValueError:
        local = url.hostname == "localhost"
    if url.scheme != "http" or not local or "@" in url.netloc or url.query or url.fragment:
        raise argparse.ArgumentTypeError(
            "endpoint must be an HTTP loopback URL without credentials, query, or fragment"
        )
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def compare(url, model, timeout):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    outcomes, latencies, errors = [], [], 0
    probe = ("probe", "Choose ready.", "ready", ("ready", "unavailable"))
    for domain, state, expected, choices in [probe, *CASES]:
        question = {
            "type": "choice",
            "instructions": "Choose the appropriate " + domain + " classification.",
            "criteria": {choice: choice for choice in choices},
        }
        body = {"model": model, "state": state, "questions": {"decision": question}}
        request = Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
        start = time.monotonic()
        try:
            with opener.open(request, timeout=timeout) as response:
                answer = json.loads(response.read(65536))["answers"]["decision"]
            choice = answer.get("choice")
            if not all(type(answer.get(k, False)) is bool for k in ("abstain", "low_confidence")):
                raise ValueError("invalid confidence flags")
            if answer.get("abstain") or answer.get("low_confidence"):
                choice = None
            elif choice not in choices:
                raise ValueError("invalid choice")
        except (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError):
            choice = None
            errors += 1
        if domain == "probe":
            if choice != "ready":
                return {
                    "model": model,
                    "compatible": False,
                    "errors": 1,
                    "cases": 0,
                    "coverage": 0,
                    "accuracy_all": None,
                    "accuracy_answered": None,
                    "mean_latency_ms": None,
                    "memory_bytes": None,
                    "domains": {},
                    "abstention_rate": None,
                }
            continue
        latencies.append((time.monotonic() - start) * 1000)
        outcomes.append((domain, expected, choice))
    answered = sum(choice is not None for _, _, choice in outcomes)
    correct = sum(choice == expected for _, expected, choice in outcomes)
    return {
        "model": model,
        "compatible": True,
        "cases": len(CASES),
        "correct": correct,
        "accuracy_all": correct / len(CASES),
        "accuracy_answered": correct / answered if answered else None,
        "coverage": answered / len(CASES),
        "abstention_rate": (len(CASES) - answered - errors) / len(CASES),
        "errors": errors,
        "mean_latency_ms": statistics.mean(latencies),
        "domains": {
            domain: {
                "cases": sum(d == domain for d, _, _ in outcomes),
                "correct": sum(d == domain and e == c for d, e, c in outcomes),
            }
            for domain in sorted({d for d, _, _ in outcomes})
        },
        "memory_bytes": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", type=endpoint, default="http://127.0.0.1:11434/v1/systemone")
    parser.add_argument(
        "--model", action="append", required=True, help="local model name; repeat to compare"
    )
    parser.add_argument("--timeout", type=float, default=18)
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 300:
        parser.error("timeout must be finite and between 0 (exclusive) and 300 seconds")
    results = [compare(args.endpoint, model, args.timeout) for model in args.model]
    print(json.dumps({"development_set_only": True, "results": results}, indent=2))
    return int(any(result["errors"] for result in results))


if __name__ == "__main__":
    sys.exit(main())
