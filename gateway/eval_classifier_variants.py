"""Evaluate recorded classifier variants on one held-out split, offline."""

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import sys

from skill_dataset import CLASSES, read_jsonl, validate

VARIANTS = ("stock", "retrieval_only", "trained")
DOMAINS = ("skill", "routing", "memory")
INPUTS = ("evaluation", "train", "validation", "candidates", "controls")
RUNTIME_FIELDS = ("runtime", "runtime_version", "device")
FORMAT_FIELDS = ("checkpoint_format", "export_format", "training_format")
ARTIFACTS = ("checkpoint", "export", "license")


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


def fields(value, expected, name):
    if not isinstance(value, dict) or value.keys() != set(expected):
        raise ValueError(f"{name}: expected exactly {', '.join(sorted(expected))}")
    return value


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate preflight JSON field")
    return result


def reviewed_text(value):
    return (isinstance(value, str) and bool(value.strip())
            and value.strip().lower() not in {"unknown", "n/a", "none", "tbd", "unverified"})


def sha256_file(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"{path}: expected a regular preflight file")
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
        if not file.tell():
            raise ValueError(f"{path}: empty preflight file")
    return digest.hexdigest()


def preflight(paths, cases, variants, max_p95_ratio):
    # The profile must come from the reviewer, independently of the run receipt.
    profile_path = Path(paths["runtime_profile"])
    receipt_path = Path(paths["preflight"])
    profile = fields(
        json.loads(profile_path.read_text(encoding="utf-8"), object_pairs_hook=unique_object),
        (*RUNTIME_FIELDS, *FORMAT_FIELDS, "min_memory_bytes", "license_sha256"),
        "runtime profile",
    )
    for key in (*RUNTIME_FIELDS, *FORMAT_FIELDS):
        if not reviewed_text(profile[key]):
            raise ValueError(f"runtime profile: unknown {key}")
    minimum = profile["min_memory_bytes"]
    if type(minimum) is not int or minimum <= 0:
        raise ValueError("runtime profile: min_memory_bytes must be a positive integer")
    receipt = fields(
        json.loads(receipt_path.read_text(encoding="utf-8"), object_pairs_hook=unique_object),
        ("schema", "mode", "profile_sha256", "provenance", "files", "conversion", "load"),
        "preflight receipt",
    )
    if type(receipt["schema"]) is not int or receipt["schema"] != 1 or receipt["mode"] != "live":
        raise ValueError("preflight requires a version 1 live receipt")
    profile_digest = sha256_file(profile_path)
    if receipt["profile_sha256"] != profile_digest:
        raise ValueError("runtime profile: SHA-256 mismatch")
    for case in cases.values():
        if case["domain"] != "skill" and (
            not isinstance(case.get("prompt"), str) or not case["prompt"].strip()
        ):
            raise ValueError(f"{case['id']}: preflight requires the frozen control prompt")
    provenance = fields(
        receipt["provenance"],
        (*FORMAT_FIELDS, "data_policy", "source_ref", "training_inputs", "checkpoint_sha256"),
        "provenance",
    )
    if provenance["data_policy"] != "public-or-purpose-built-non-personal-only":
        raise ValueError("provenance must exclude private feedback and memory")
    if not reviewed_text(provenance["source_ref"]):
        raise ValueError("provenance: missing reviewed source reference")
    for key in FORMAT_FIELDS:
        if provenance[key] != profile[key]:
            raise ValueError(f"provenance: unsupported {key}")

    local_files = (*ARTIFACTS, "loaded")
    files = fields(receipt["files"], (*INPUTS, *VARIANTS, *local_files), "preflight files")
    digests = {}
    for name, entry in files.items():
        if name in local_files:
            entry = fields(entry, ("path", "sha256"), name)
            if not isinstance(entry["path"], str) or not entry["path"].strip():
                raise ValueError(f"{name}: expected a local file path")
            path, expected = receipt_path.parent / entry["path"], entry["sha256"]
            if name == "loaded":
                loaded_path = path
        else:
            path, expected = paths[name], entry
        digests[name] = sha256_file(path)
        if expected != digests[name]:
            raise ValueError(f"{name}: SHA-256 mismatch")
    if provenance["checkpoint_sha256"] != digests["checkpoint"]:
        raise ValueError("training provenance: checkpoint SHA-256 mismatch")
    training_inputs = fields(provenance["training_inputs"], ("train", "validation"), "training inputs")
    for name, digest in training_inputs.items():
        if digest != digests[name]:
            raise ValueError(f"training provenance: {name} SHA-256 mismatch")
    if digests["license"] != profile["license_sha256"]:
        raise ValueError("license differs from the reviewed terms")
    conversion = fields(
        receipt["conversion"], ("checkpoint_sha256", "export_sha256", "run_ref"), "conversion"
    )
    if not reviewed_text(conversion["run_ref"]):
        raise ValueError("conversion: missing export run reference")
    for name in ("checkpoint", "export"):
        if conversion[f"{name}_sha256"] != digests[name]:
            raise ValueError(f"conversion: {name} SHA-256 mismatch")
    load = fields(
        receipt["load"],
        (*RUNTIME_FIELDS, "memory_bytes", "export_sha256", "loaded_sha256", "run_ref"), "load",
    )
    if not reviewed_text(load["run_ref"]):
        raise ValueError("load: missing live run reference")
    for key in RUNTIME_FIELDS:
        if load[key] != profile[key]:
            raise ValueError(f"load: incompatible {key}")
    available = load["memory_bytes"]
    if type(available) is not int or available < minimum:
        raise ValueError("load: insufficient or unknown device memory")
    for name in ("export", "loaded"):
        if load[f"{name}_sha256"] != digests[name]:
            raise ValueError(f"load: {name} SHA-256 mismatch")
    if any(digests["loaded"] == digests[name] for name in VARIANTS):
        raise ValueError("load: post-load recording duplicates a variant recording byte for byte")

    results = outcomes(cases, read_jsonl(loaded_path), "loaded")
    loaded = {"outcomes": results, "metrics": metrics(cases, results)}
    comparisons = {name: compare(loaded, variants[name], max_p95_ratio) for name in VARIANTS}
    # Compare decisions, not just correctness: alternative selections can both score as correct.
    changed = [
        i for i in results if results[i]["decision"] != variants["trained"]["outcomes"][i]["decision"]
    ]
    wrong_controls = [
        i for i in results if cases[i]["domain"] != "skill" and not results[i]["correct"]
    ]
    reasons = [
        f"Post-load regression against {name}" for name, comparison in comparisons.items()
        if any(comparison["regressions"].values())
    ]
    if changed:
        reasons.append("Post-load decisions differ from the trained recording")
    if wrong_controls:
        reasons.append("Post-load routing or memory control answered incorrectly")
    return {
        "passed": not reasons,
        "reasons": reasons,
        "profile_sha256": profile_digest,
        "runtime": load,
        "formats": {key: profile[key] for key in FORMAT_FIELDS},
        "sha256": digests,
        "metrics": loaded["metrics"],
        "comparisons": comparisons,
        "changed_decision_ids": changed,
        "incorrect_control_ids": wrong_controls,
    }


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
            decision = selected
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
            decision = choice
            correct = choice == case["expected_choice"]
            abstained = unexpected_abstention = choice is None
            rejected = set()
        results[case_id] = {
            "decision": decision,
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
    trained = variants["trained"]
    try:
        if not paths.get("preflight") or not paths.get("runtime_profile"):
            raise ValueError("Promotion requires --preflight and --runtime-profile")
        if not all(result["complete"] for result in variants.values()):
            raise ValueError("Preflight requires complete variant recordings")
        check = preflight(paths, cases, variants, max_p95_ratio)
    except (OSError, ValueError) as exc:
        check = {"passed": False, "reasons": [str(exc)]}
    trained["reasons"].extend(check["reasons"])
    trained["eligible"] = not trained["reasons"]
    for result in variants.values():
        result.pop("outcomes", None)
    return {
        "preflight": check,
        "evaluation_split": "held-out",
        "max_p95_ratio": max_p95_ratio,
        **coverage,
        "variants": variants,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (*INPUTS, *VARIANTS):
        parser.add_argument("--" + name.replace("_", "-"), required=True, help=f"{name} JSONL file")
    parser.add_argument("--runtime-profile", help="Independently reviewed installed-runtime JSON profile")
    parser.add_argument("--preflight", help="Live export/load evidence JSON (required for promotion)")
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
