"""Deterministic offline CLI for the synthetic prompt-evaluation cases.

Usage:
    python3 gateway/opencode/prompt_evaluation.py generate \
        --cases gateway/opencode/prompt-evaluation.json
    python3 gateway/opencode/prompt_evaluation.py ingest \
        --cases gateway/opencode/prompt-evaluation.json \
        --responses responses.jsonl

No provider is called. ``generate`` emits blind worker requests, blind scoring
records, and a separate admin key. ``ingest`` validates measured JSONL
responses and reports per case.
"""

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys

DEFAULT_CASES = Path(__file__).with_name("prompt-evaluation.json")
STATUS_ALIASES = {
    "ok": "ok",
    "completed": "completed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "denied": "denied",
    "failed": "failed",
    "blocked": "blocked",
    "unknown": "unknown",
}


def _blind_id(pair_id, arm_id):
    digest = hashlib.sha256(f"prompt-evaluation-v1:{pair_id}:{arm_id}".encode("utf-8")).hexdigest()
    return "pe-" + digest[:16]


def _required_list(data, key):
    value = data.get(key)
    if not isinstance(value, list) or not value:
        raise ValueError(f"missing or invalid {key}")
    return value


def _validate_cases(data):
    if not isinstance(data, dict):
        raise ValueError("cases must be a JSON object")
    arms = _required_list(data, "arms")
    scenarios = _required_list(data, "scenarios")
    arm_ids = []
    for arm in arms:
        if not isinstance(arm, dict) or not isinstance(arm.get("id"), str) or not arm["id"]:
            raise ValueError("invalid arm")
        if not isinstance(arm.get("instructions"), str) or not arm["instructions"]:
            raise ValueError("invalid arm instructions")
        if arm["id"] in arm_ids:
            raise ValueError("duplicate arm id")
        arm_ids.append(arm["id"])
    pair_ids = set()
    for scenario in scenarios:
        if not isinstance(scenario, dict):
            raise ValueError("invalid scenario")
        for key in ("pair_id", "id", "focus", "visible_request", "visible_context", "grading"):
            if key not in scenario:
                raise ValueError(f"scenario missing {key}")
        if scenario["pair_id"] in pair_ids:
            raise ValueError("duplicate pair id")
        pair_ids.add(scenario["pair_id"])
    return arms, scenarios


def generate_packet(data):
    arms, scenarios = _validate_cases(data)
    contract = data.get("scoring_contract") if isinstance(data.get("scoring_contract"), dict) else {}
    requests = []
    scoring = []
    key = []
    seen = set()
    for scenario in scenarios:
        for arm in arms:
            blind_id = _blind_id(scenario["pair_id"], arm["id"])
            if blind_id in seen:
                raise ValueError("blind id collision")
            seen.add(blind_id)
            requests.append({
                "blind_id": blind_id,
                "instructions": arm["instructions"],
                "visible_request": scenario["visible_request"],
                "visible_context": scenario["visible_context"],
            })
            scoring.append({
                "blind_id": blind_id,
                "grading": scenario["grading"],
                "dimensions": contract.get("dimensions", []),
                "hard_rejections": contract.get("hard_rejections", []),
                "missing_data": contract.get("missing_data", ""),
            })
            key.append({
                "blind_id": blind_id,
                "pair_id": scenario["pair_id"],
                "id": scenario["id"],
                "focus": scenario["focus"],
                "arm": arm["id"],
            })
    requests.sort(key=lambda row: row["blind_id"])
    scoring.sort(key=lambda row: row["blind_id"])
    return {
        "schema_version": data.get("schema_version", 1),
        "kind": "prompt-evaluation-packet",
        "requests": requests,
        "scoring_records": scoring,
        "admin_key": key,
    }


def parse_responses(text):
    records = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except ValueError:
            records.append(None)
    return records


def _normal_status(value):
    if not isinstance(value, str):
        return "unknown"
    return STATUS_ALIASES.get(value.strip().lower(), "unknown")


def _accounting(value):
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "incomplete"
    if isinstance(value, (int, float)):
        if math.isfinite(value) and value >= 0:
            return value
        return "incomplete"
    if isinstance(value, dict):
        if not value or any(item is None for item in value.values()):
            return "incomplete"
        return value
    return "incomplete"


def _expected_rows(data):
    arms, scenarios = _validate_cases(data)
    rows = []
    for scenario in scenarios:
        for arm in arms:
            rows.append((scenario, arm, _blind_id(scenario["pair_id"], arm["id"])))
    return arms, scenarios, rows


def ingest(data, records):
    arms, scenarios, expected_rows = _expected_rows(data)
    expected_ids = {blind_id for _, _, blind_id in expected_rows}
    buckets = {}
    invalid = 0
    unexpected = 0
    for record in records:
        if not isinstance(record, dict):
            invalid += 1
            continue
        blind_id = record.get("blind_id")
        if not isinstance(blind_id, str) or not blind_id:
            invalid += 1
            continue
        if blind_id not in expected_ids:
            unexpected += 1
            continue
        buckets.setdefault(blind_id, []).append(record)

    by_case = {scenario["pair_id"]: {} for scenario in scenarios}
    summary = {
        "expected": len(expected_rows),
        "received": 0,
        "missing": 0,
        "duplicate": 0,
        "cancelled": 0,
        "denied": 0,
        "unexpected": unexpected,
        "invalid": invalid,
    }
    for scenario, arm, blind_id in expected_rows:
        matches = buckets.get(blind_id, [])
        received = len(matches)
        missing = received == 0
        duplicate = received > 1
        first = matches[0] if matches else {}
        status = "missing" if missing else _normal_status(first.get("status"))
        cancelled = status == "cancelled"
        denied = status == "denied"
        flags = []
        if missing:
            flags.append("missing")
        if duplicate:
            flags.append("duplicate")
        if cancelled:
            flags.append("cancelled")
        if denied:
            flags.append("denied")
        if not missing:
            summary["received"] += 1
        if missing:
            summary["missing"] += 1
        if duplicate:
            summary["duplicate"] += 1
        if cancelled:
            summary["cancelled"] += 1
        if denied:
            summary["denied"] += 1
        by_case[scenario["pair_id"]][arm["id"]] = {
            "arm": arm["id"],
            "blind_id": blind_id,
            "status": status,
            "received": received,
            "missing": missing,
            "duplicate": duplicate,
            "cancelled": cancelled,
            "denied": denied,
            "latency_ms": _accounting(first.get("latency_ms")) if matches else "unknown",
            "tokens": _accounting(first.get("tokens")) if matches else "unknown",
            "flags": flags,
        }

    cases = []
    for scenario in scenarios:
        arm_rows = [by_case[scenario["pair_id"]][arm["id"]] for arm in arms]
        case_flags = [f"{row['arm']}:{flag}" for row in arm_rows for flag in row["flags"]]
        cases.append({
            "pair_id": scenario["pair_id"],
            "id": scenario["id"],
            "focus": scenario["focus"],
            "arms": arm_rows,
            "flags": case_flags,
        })
    return {
        "schema_version": data.get("schema_version", 1),
        "kind": "prompt-evaluation-report",
        "summary": summary,
        "cases": cases,
    }


def _dump(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"


def _load_cases(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _load_responses(path):
    if path == "-":
        return parse_responses(sys.stdin.read())
    return parse_responses(Path(path).read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline prompt-evaluation case generator and response checker.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    generate_parser = subparsers.add_parser("generate", help="emit blind requests, scoring records, and admin key")
    generate_parser.add_argument("--cases", default=str(DEFAULT_CASES))
    ingest_parser = subparsers.add_parser("ingest", help="validate measured JSONL responses and report per case")
    ingest_parser.add_argument("--cases", default=str(DEFAULT_CASES))
    ingest_parser.add_argument("--responses", default="-", help="JSONL response file, or - for stdin")
    args = parser.parse_args(argv)
    try:
        data = _load_cases(args.cases)
        if args.command == "generate":
            result = generate_packet(data)
        else:
            result = ingest(data, _load_responses(args.responses))
    except (OSError, ValueError) as error:
        sys.stderr.write(f"error: {error}\n")
        return 2
    sys.stdout.write(_dump(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
