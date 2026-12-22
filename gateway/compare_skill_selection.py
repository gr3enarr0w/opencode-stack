"""Compare pinned SkillRouter and Strands captures on the same held-out cases."""

import argparse
import hashlib
import json
import math
import re
from itertools import combinations
from pathlib import Path
from statistics import mean

from score_skill_dataset import score
from skill_dataset import validate

ARTIFACTS = {
    "skill_router": {"implementation", "config", "embedding", "reranker"},
    "strands": {"implementation", "config", "classifier"},
}
STRATEGIES = tuple(ARTIFACTS)
OBSERVATIONS = ("latency_ms", "prompt_bytes")


def text(value):
    return isinstance(value, str) and bool(value.strip())


def fields(value, required, optional=()):
    return isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional)


def skill_list(value):
    return isinstance(value, list) and all(text(item) for item in value)


def verified_file(root, ref, label, *, load=False):
    if (not fields(ref, {"path", "sha256"}) or not text(ref["path"])
            or not isinstance(ref["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])):
        raise ValueError(f"{label}: expected a path and lowercase SHA-256 pin")
    with (root / ref["path"]).open("rb") as stream:
        if load:
            data = stream.read()
            digest = hashlib.sha256(data)
        else:
            digest = hashlib.file_digest(stream, "sha256")
    if digest.hexdigest() != ref["sha256"]:
        raise ValueError(f"{label}: SHA-256 mismatch")
    return data if load else None


def jsonl(data):
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]


def predictions(records, ids, strategy):
    indexed = {}
    for row in records:
        if not fields(row, {"id", "predicted_skills"}, OBSERVATIONS) or not text(row["id"]):
            raise ValueError(f"{strategy}: invalid prediction record")
        case_id, selected = row["id"], row["predicted_skills"]
        if case_id in indexed:
            raise ValueError(f"{strategy}: duplicate prediction ID {case_id}")
        if selected is not None and (not skill_list(selected) or
                                     (strategy == "skill_router" and len(selected) > 1)):
            raise ValueError(f"{strategy}/{case_id}: invalid predicted_skills")
        for key in OBSERVATIONS:
            value = row.get(key)
            if value is None:
                continue
            if (type(value) not in (int, float) or not math.isfinite(value) or value < 0
                    or (key == "prompt_bytes" and type(value) is not int)):
                raise ValueError(f"{strategy}/{case_id}: invalid {key}")
        indexed[case_id] = row
    if ids != indexed.keys():
        raise ValueError(f"{strategy}: missing IDs {sorted(ids - indexed.keys())}; "
                         f"extra IDs {sorted(indexed.keys() - ids)}")
    return indexed


def policy_from(data):
    if not fields(data, {"eligible_skills", "conflicts"}) or not skill_list(data["eligible_skills"]):
        raise ValueError("Invalid selection policy")
    eligible = set(data["eligible_skills"])
    if len(eligible) != len(data["eligible_skills"]) or not isinstance(data["conflicts"], list):
        raise ValueError("Invalid selection policy")
    conflicts = set()
    for pair in data["conflicts"]:
        if not skill_list(pair) or len(pair) != 2 or len(set(pair)) != 2 or not set(pair) <= eligible:
            raise ValueError("Invalid conflict pair")
        key = tuple(sorted(pair))
        if key in conflicts:
            raise ValueError("Duplicate conflict pair")
        conflicts.add(key)
    return eligible, conflicts


def task_results(records, selections):
    results = {}
    if not isinstance(records, list):
        raise ValueError("Expected a JSON array of task results")
    for row in records:
        if (not fields(row, {"id", "selected", "success", "evidence"}) or not text(row["id"])
                or not skill_list(row["selected"]) or type(row["success"]) is not bool
                or not text(row["evidence"])):
            raise ValueError("Invalid task result")
        key = (row["id"], tuple(row["selected"]))
        if key in results:
            raise ValueError(f"Duplicate task result: {key}")
        if key not in selections:
            raise ValueError(f"Task result does not match a captured selection: {key}")
        results[key] = {"success": row["success"], "evidence": row["evidence"]}
    return results


def summarize(values):
    return {"observed": len(values), "mean": mean(values) if values else None}


def compare(cases, captures, eligible, conflicts, outcomes):
    detail = []
    for case in sorted(cases, key=lambda row: row["id"]):
        case_id = case["id"]
        row = {key: case[key] for key in ("id", "task", "stage", "class", "expected_skills", "expected_mode")}
        if "scenario_id" in case:
            row["scenario_id"] = case["scenario_id"]
        for strategy in STRATEGIES:
            record = captures[strategy][case_id]
            selected = record["predicted_skills"]
            route = None
            if selected is not None:
                unique = sorted(set(selected))
                pairs = sorted(conflicts.intersection(combinations(unique, 2)))
                unapproved = sorted(set(unique) - eligible)
                duplicates = len(selected) - len(unique)
                route = {"abstained": not selected, "conflicts": pairs, "unapproved": unapproved,
                         "duplicates": duplicates, "compatible": not (pairs or unapproved or duplicates)}
            row[strategy] = {
                "selected": selected, "route": route,
                **{key: record.get(key) for key in OBSERVATIONS},
                "task_result": outcomes.get((case_id, tuple(selected))) if selected is not None else None,
            }
        detail.append(row)

    paired = [row for row in detail if all(row[s]["route"] is not None for s in STRATEGIES)]
    # Run the existing relevance scorer on the common observed subset only.
    by_id = {case["id"]: case for case in cases}
    summaries = {}
    for strategy in STRATEGIES:
        relevance = score([by_id[row["id"]] for row in paired], [
            {"id": row["id"], "predicted_skills": sorted(set(row[strategy]["selected"]))}
            for row in paired
        ], []) if paired else None
        if relevance is not None:
            # Missing intermediate stages must not be treated as adjacent.
            del relevance["stage_changes"]
        routes = [row[strategy]["route"] for row in paired]
        checked = [row[strategy]["task_result"]["success"] for row in detail
                   if row[strategy]["task_result"] is not None]
        succeeded = sum(checked)
        summaries[strategy] = {
            "missing_selections": sum(row[strategy]["route"] is None for row in detail),
            "paired_relevance": relevance,
            "paired_conflicting_sets": sum(bool(route["conflicts"]) for route in routes),
            "paired_duplicate_sets": sum(bool(route["duplicates"]) for route in routes),
            "paired_unapproved_sets": sum(bool(route["unapproved"]) for route in routes),
            "paired_compatible_set_rate": sum(route["compatible"] for route in routes) / len(routes)
            if routes else None,
            **{key: summarize([row[strategy][key] for row in detail if row[strategy][key] is not None])
               for key in OBSERVATIONS},
            "task_success": {"succeeded": succeeded, "failed": len(checked) - succeeded,
                             "unknown": len(detail) - len(checked), "coverage": len(checked) / len(detail),
                             "success_rate": succeeded / len(checked) if checked else None},
        }
    ranker, strands = STRATEGIES
    checked_pairs = [(row[ranker]["task_result"]["success"], row[strands]["task_result"]["success"])
                     for row in detail if all(row[s]["task_result"] is not None for s in STRATEGIES)]
    return {
        "cases": len(detail), "paired_selections": len(paired), "strategies": summaries,
        "paired_strands_minus_skill_router": {
            key: summarize([row[strands][key] - row[ranker][key] for row in detail
                            if all(row[s][key] is not None for s in STRATEGIES)])
            for key in OBSERVATIONS
        },
        "paired_task_success": {
            "observed": len(checked_pairs), "unknown": len(detail) - len(checked_pairs),
            "both_passed": checked_pairs.count((True, True)), "both_failed": checked_pairs.count((False, False)),
            "only_strands_passed": checked_pairs.count((False, True)),
            "only_skill_router_passed": checked_pairs.count((True, False)),
        },
        "detail": detail,
    }


def run(manifest_path):
    path = Path(manifest_path)
    manifest = json.loads(path.read_bytes())
    if (not fields(manifest, {"version", "inputs", "runs"}) or type(manifest["version"]) is not int
            or manifest["version"] != 1):
        raise ValueError("Expected a version 1 comparison manifest")
    inputs, runs = manifest["inputs"], manifest["runs"]
    if (not fields(inputs, {"train", "validation", "held_out", "policy", "catalog"},
                   {"task_results", "task_protocol"}) or not fields(runs, STRATEGIES)
            or ("task_results" in inputs) != ("task_protocol" in inputs)):
        raise ValueError("Invalid comparison manifest inputs or runs")

    def pinned(ref, label, *, load=False):
        return verified_file(path.parent, ref, label, load=load)

    splits = {}
    for key in ("train", "validation", "held_out"):
        rows = jsonl(pinned(inputs[key], key, load=True))
        if not rows or any(not isinstance(row, dict) or row.get("split") != key.replace("_", "-") for row in rows):
            raise ValueError(f"Expected a nonempty {key} split")
        splits[key] = rows
    leaks = validate(splits["train"] + splits["validation"] + splits["held_out"])
    if leaks:
        raise ValueError("Cross-split contamination: " + json.dumps(leaks, sort_keys=True))
    cases = splits["held_out"]
    pinned(inputs["catalog"], "catalog")
    eligible, conflicts = policy_from(json.loads(pinned(inputs["policy"], "policy", load=True)))
    if any(not set(row["expected_skills"]) <= eligible for row in cases):
        raise ValueError("Held-out expected skills must be eligible")
    ids = {row["id"] for row in cases}
    captures = {}
    for strategy, required in ARTIFACTS.items():
        entry = runs[strategy]
        if (not fields(entry, {"mode", "artifacts", "predictions", "receipt"}) or entry["mode"] != "live"
                or not fields(entry["artifacts"], required)):
            raise ValueError(f"{strategy}: expected a live capture and all artifact pins")
        for name, ref in sorted(entry["artifacts"].items()):
            pinned(ref, f"{strategy}/{name}")
        data = pinned(entry["predictions"], strategy, load=True)
        receipt = json.loads(pinned(entry["receipt"], f"{strategy}/receipt", load=True))
        expected = {
            "strategy": strategy, "mode": "live",
            "inputs": {key: inputs[key]["sha256"] for key in ("held_out", "catalog", "policy")},
            "artifacts": {name: ref["sha256"] for name, ref in entry["artifacts"].items()},
            "predictions": entry["predictions"]["sha256"],
        }
        if receipt != expected:
            raise ValueError(f"{strategy}: capture receipt does not match manifest pins")
        captures[strategy] = predictions(jsonl(data), ids, strategy)

    outcomes = {}
    if "task_results" in inputs:
        pinned(inputs["task_protocol"], "task_protocol")
        selections = {(case_id, tuple(row["predicted_skills"])) for capture in captures.values()
                      for case_id, row in capture.items() if row["predicted_skills"] is not None}
        outcomes = task_results(json.loads(pinned(inputs["task_results"], "task_results", load=True)), selections)
    return {"provenance": manifest, **compare(cases, captures, eligible, conflicts, outcomes)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, help="Trusted comparison manifest with local SHA-256 pins")
    args = parser.parse_args()
    try:
        print(json.dumps(run(args.manifest), indent=2, sort_keys=True, allow_nan=False))
    except (ValueError, OSError, OverflowError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
