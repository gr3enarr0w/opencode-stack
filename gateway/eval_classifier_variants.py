"""Evaluate recorded classifier variants on one held-out split, offline."""

import argparse
from collections import Counter
import json
import math
import sys

from skill_dataset import CLASSES, read_jsonl, validate

VARIANTS = ("stock", "retrieval_only", "trained")
DOMAINS = ("skill", "routing", "memory")
INPUTS = ("evaluation", "train", "validation", "candidates", "controls")


def index(rows, name):
    by_id = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ValueError(f"{name}: expected a nonempty string id")
        if row["id"] in by_id:
            raise ValueError(f"{name}: duplicate id {row['id']}")
        by_id[row["id"]] = row
    return by_id


def require_ids(rows, expected, name):
    missing, extra = expected - rows.keys(), rows.keys() - expected
    if missing or extra:
        raise ValueError(f"{name}: missing IDs {sorted(missing)}; extra IDs {sorted(extra)}")


def strings(value, name):
    if (
        not isinstance(value, list)
        or any(not isinstance(item, str) or not item.strip() for item in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError(f"{name}: expected a list of unique nonempty strings")
    return value


def exact_match(row, selected):
    expected = set(row["expected_skills"])
    if row["expected_mode"] == "any":
        return bool(selected) and selected <= expected
    return selected == expected


def prepare(evaluation, train, validation, candidates, controls):
    for split, rows in (("held-out", evaluation), ("train", train), ("validation", validation)):
        if not rows or any(not isinstance(r, dict) or r.get("split") != split for r in rows):
            raise ValueError(f"Expected a nonempty {split} split")
    leaks = validate(train + validation + evaluation)
    if leaks:
        raise ValueError("Cross-split leakage: " + json.dumps(leaks, sort_keys=True))
    cases = index(evaluation, "evaluation")
    frozen = index(candidates, "candidates")
    require_ids(frozen, cases.keys(), "candidates")
    classes = Counter(r["class"] for r in evaluation)
    if not classes["no-skill"] or not classes["incompatible"]:
        raise ValueError("Held-out data must exercise both no-skill and incompatible cases")
    oracle = 0
    for case_id, row in cases.items():
        ordered = strings(frozen[case_id].get("candidates"), f"{case_id}: candidates")
        available = set(ordered)
        expected = set(row["expected_skills"])
        oracle += exact_match(row, expected & available)
        if row["class"] == "incompatible" and (
            not expected <= available or not available.intersection(row.get("rejected_skills", []))
        ):
            raise ValueError(f"{case_id}: conflict candidates must include the expected set and a rejected skill")
        cases[case_id] = {**row, "domain": "skill", "candidates": ordered}

    control_rows = index(controls, "controls")
    if control_rows.keys() & {row["id"] for row in train + validation + evaluation}:
        raise ValueError("Control IDs must be disjoint from dataset IDs")
    domains = set()
    for case_id, row in control_rows.items():
        domain = row.get("domain")
        if domain not in DOMAINS[1:]:
            raise ValueError(f"{case_id}: expected a routing or memory control")
        choices = strings(row.get("choices"), f"{case_id}: choices")
        if len(choices) < 2 or row.get("expected_choice") not in choices:
            raise ValueError(f"{case_id}: control needs at least two choices and a valid expected_choice")
        domains.add(domain)
    if domains != set(DOMAINS[1:]):
        raise ValueError("Both routing and memory controls are required")
    cases.update(control_rows)
    return cases, {
        "class_coverage": {c: classes[c] for c in sorted(CLASSES)},
        "candidate_oracle_exact": oracle,
    }


def result_latency(value, case_id):
    try:
        if type(value) in (int, float) and 0 < float(value) < math.inf:
            return float(value)
    except OverflowError:
        pass
    raise ValueError(f"{case_id}: latency_ms must be positive and finite")


def outcomes(cases, predictions, name):
    predictions = index(predictions, name)
    require_ids(predictions, cases.keys(), name)
    results = {}
    for case_id, case in sorted(cases.items()):
        row = predictions[case_id]
        latency = result_latency(row.get("latency_ms"), case_id)
        domain = case["domain"]
        if domain == "skill":
            if row.keys() != {"id", "candidates", "predicted_skills", "latency_ms"}:
                raise ValueError(f"{case_id}: invalid skill result fields")
            if row["candidates"] != case["candidates"]:
                raise ValueError(f"{case_id}: candidates differ from frozen ordered candidates")
            selected = set(strings(row["predicted_skills"], f"{case_id}: predicted_skills"))
            if not selected <= set(case["candidates"]):
                raise ValueError(f"{case_id}: predicted skills outside frozen candidates")
            correct = exact_match(case, selected)
            abstained = not selected
            unexpected_abstention = abstained and bool(case["expected_skills"])
            rejected = selected.intersection(case.get("rejected_skills", []))
        else:
            if row.keys() != {"id", "choice", "latency_ms"}:
                raise ValueError(f"{case_id}: invalid control result fields")
            choice = row["choice"]
            if choice is not None and choice not in case["choices"]:
                raise ValueError(f"{case_id}: invalid control choice")
            correct = choice == case["expected_choice"]
            abstained = unexpected_abstention = choice is None
            rejected = set()
        results[case_id] = {
            "correct": correct,
            "abstained": abstained,
            "unexpected_abstention": unexpected_abstention,
            "rejected": rejected,
            "latency_ms": latency,
        }
    return results


def metrics(cases, results):
    report = {}
    for domain in DOMAINS:
        ids = [case_id for case_id, case in cases.items() if case["domain"] == domain]
        group = [results[case_id] for case_id in ids]
        latencies = sorted(row["latency_ms"] for row in group)
        correct = sum(row["correct"] for row in group)
        report[domain] = {
            "cases": len(group),
            "correct": correct,
            "accuracy": correct / len(group),
            "abstentions": sum(row["abstained"] for row in group),
            "unexpected_abstentions": sum(row["unexpected_abstention"] for row in group),
            "p95_latency_ms": latencies[math.ceil(0.95 * len(latencies)) - 1],
        }
        if domain == "skill":
            conflicts = [results[i] for i in ids if cases[i]["class"] == "incompatible"]
            report[domain].update(
                exact_set_accuracy=report[domain].pop("accuracy"),
                conflicts=len(conflicts),
                conflicts_correct=sum(row["correct"] for row in conflicts),
                correct_no_skill=sum(
                    results[i]["correct"] for i in ids if cases[i]["class"] == "no-skill"
                ),
                explicit_rejected_predictions=sum(len(row["rejected"]) for row in group),
            )
    return report


def compare(result, baseline, max_p95_ratio):
    current, previous = result["outcomes"], baseline["outcomes"]
    regressions = {
        "lost_correct_ids": [
            i for i in current if previous[i]["correct"] and not current[i]["correct"]
        ],
        "new_unexpected_abstention_ids": [
            i for i in current
            if current[i]["unexpected_abstention"] and not previous[i]["unexpected_abstention"]
        ],
        "new_rejected_prediction_ids": [
            i for i in current if current[i]["rejected"] - previous[i]["rejected"]
        ],
        "p95_regression_domains": [
            domain for domain in DOMAINS
            if result["metrics"][domain]["p95_latency_ms"]
            / baseline["metrics"][domain]["p95_latency_ms"] > max_p95_ratio
        ],
    }
    return {
        "gained_correct_ids": [
            i for i in current if current[i]["correct"] and not previous[i]["correct"]
        ],
        "regressions": regressions,
    }


def evaluate(cases, coverage, paths, max_p95_ratio):
    variants = {}
    for position, name in enumerate(VARIANTS):
        try:
            results = outcomes(cases, read_jsonl(paths[name]), name)
        except (OSError, ValueError) as exc:
            variants[name] = {"complete": False, "eligible": False, "reasons": [str(exc)]}
            continue
        result = variants[name] = {
            "complete": True,
            "outcomes": results,
            "metrics": metrics(cases, results),
            "comparisons": {},
            "reasons": [],
        }
        for baseline in VARIANTS[:position]:
            if not variants[baseline]["complete"]:
                result["reasons"].append(f"Incomplete baseline: {baseline}")
                continue
            comparison = compare(result, variants[baseline], max_p95_ratio)
            result["comparisons"][baseline] = comparison
            if any(comparison["regressions"].values()):
                result["reasons"].append(f"Regression against {baseline}")
        result["eligible"] = not result["reasons"]
    for result in variants.values():
        result.pop("outcomes", None)
    return {
        "evaluation_split": "held-out",
        "max_p95_ratio": max_p95_ratio,
        **coverage,
        "variants": variants,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (*INPUTS, *VARIANTS):
        parser.add_argument("--" + name.replace("_", "-"), required=True, help=f"{name} JSONL file")
    parser.add_argument("--max-p95-ratio", type=float, default=1.0, help="Per-domain latency ratio limit")
    args = parser.parse_args()
    if not math.isfinite(args.max_p95_ratio) or args.max_p95_ratio < 1:
        parser.error("--max-p95-ratio must be finite and at least 1")
    try:
        cases, coverage = prepare(*(read_jsonl(getattr(args, name)) for name in INPUTS))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    report = evaluate(cases, coverage, vars(args), args.max_p95_ratio)
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(not all(result["eligible"] for result in report["variants"].values()))


if __name__ == "__main__":
    sys.exit(main())
