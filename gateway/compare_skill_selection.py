"""Compare pinned SkillRouter and Strands captures on the same held-out cases."""

import argparse
import hashlib
import json
import math
import re
import shutil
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
CHECK_STATUSES = {"passed", "failed", "timeout", "error"}
EVIDENCE_VERSION = 1


def text(value):
    return isinstance(value, str) and bool(value.strip())


def fields(value, required, optional=()):
    return isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional)


def skill_list(value):
    return isinstance(value, list) and all(text(item) for item in value)


def contained(root, raw, label):
    if (not text(raw) or Path(raw).is_absolute()
            or any(part == ".." for part in Path(raw).parts)):
        raise ValueError(f"{label}: expected a relative path inside the manifest directory")
    base = Path(root).resolve()
    candidate = (base / raw).resolve()
    if not candidate.is_relative_to(base):
        raise ValueError(f"{label}: path escapes the manifest directory")
    return candidate


def verified_file(root, ref, label, *, load=False):
    if (not fields(ref, {"path", "sha256"}) or not text(ref["path"])
            or not isinstance(ref["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])):
        raise ValueError(f"{label}: expected a path and lowercase SHA-256 pin")
    with contained(root, ref["path"], label).open("rb") as stream:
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


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def verified_json(data, label):
    try:
        return json.loads(data.decode("utf-8"), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{label}: invalid verification JSON") from exc


def check_success(value, label):
    """Derive pass/fail from raw check records instead of trusting the declared result."""
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label}: expected at least one acceptance check")
    seen = set()
    success = True
    for index, check in enumerate(value):
        where = f"{label}/checks/{index}"
        if not fields(check, {"id", "status", "exit_code", "timed_out", "error"}):
            raise ValueError(f"{where}: invalid fields")
        check_id, status = check["id"], check["status"]
        exit_code, timed_out, error = check["exit_code"], check["timed_out"], check["error"]
        if not text(check_id) or check_id in seen:
            raise ValueError(f"{where}: expected a unique criterion id")
        seen.add(check_id)
        if not isinstance(status, str) or status not in CHECK_STATUSES:
            raise ValueError(f"{where}: invalid status")
        if type(exit_code) is not int or not -255 <= exit_code <= 255:
            raise ValueError(f"{where}: expected an integer exit code")
        if type(timed_out) is not bool:
            raise ValueError(f"{where}: timed_out must be a boolean")
        if error is not None and not text(error):
            raise ValueError(f"{where}: error must be null or non-empty text")
        if status == "passed":
            valid = exit_code == 0 and not timed_out and error is None
        elif status == "failed":
            valid = exit_code != 0 and not timed_out and error is None
        elif status == "timeout":
            valid = timed_out and error is None
        else:
            valid = not timed_out and error is not None
        if not valid:
            raise ValueError(f"{where}: status does not match the check result")
        success = success and status == "passed"
    return success


def task_evidence(data, expected_id, expected_selected, protocol_sha256, label):
    record = verified_json(data, label)
    if not fields(record, {"version", "case_id", "selected", "protocol_sha256", "checks"},
                  {"evidence_kind"}):
        raise ValueError(f"{label}: invalid verification record")
    if type(record["version"]) is not int or record["version"] != EVIDENCE_VERSION:
        raise ValueError(f"{label}: unsupported verification version")
    if record["case_id"] != expected_id or record["selected"] != expected_selected:
        raise ValueError(f"{label}: verification record does not match the task selection")
    if record["protocol_sha256"] != protocol_sha256:
        raise ValueError(f"{label}: verification record does not match the pinned task protocol")
    if "evidence_kind" in record and not text(record["evidence_kind"]):
        raise ValueError(f"{label}: evidence_kind must be non-empty text")
    return check_success(record["checks"], label)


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


def task_results(records, selections, root, protocol_sha256):
    results = {}
    if not isinstance(records, list):
        raise ValueError("Expected a JSON array of task results")
    for row in records:
        if (not fields(row, {"id", "selected", "success", "evidence"}) or not text(row["id"])
                or not skill_list(row["selected"]) or type(row["success"]) is not bool):
            raise ValueError("Invalid task result")
        key = (row["id"], tuple(row["selected"]))
        if key in results:
            raise ValueError(f"Duplicate task result: {key}")
        if key not in selections:
            raise ValueError(f"Task result does not match a captured selection: {key}")
        evidence = row["evidence"]
        if text(evidence):
            stored = {"success": row["success"], "evidence": evidence}
        elif (isinstance(evidence, dict) and set(evidence) == {"path", "sha256"}
              and text(evidence["path"]) and isinstance(evidence["sha256"], str)
              and re.fullmatch(r"[0-9a-f]{64}", evidence["sha256"])):
            label = f"Task result {key} evidence"
            data = verified_file(root, evidence, label, load=True)
            verified = task_evidence(data, row["id"], row["selected"],
                                     protocol_sha256, label)
            if verified is not row["success"]:
                raise ValueError(f"{label}: declared success does not match the evidence")
            stored = {"success": row["success"], "evidence": evidence["path"],
                      "evidence_sha256": evidence["sha256"], "verified": True}
        else:
            raise ValueError("Invalid task result evidence")
        results[key] = stored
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
    verified_outcomes = sum(result.get("verified") is True for result in outcomes.values())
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
        "outcome_verification": {
            "observed": len(outcomes),
            "independently_verified": verified_outcomes,
            "reference_only": len(outcomes) - verified_outcomes,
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
        outcomes = task_results(
            json.loads(pinned(inputs["task_results"], "task_results", load=True)),
            selections, path.parent, inputs["task_protocol"]["sha256"])
    return {"provenance": manifest, **compare(cases, captures, eligible, conflicts, outcomes)}


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _export_input(root, bundle, entry, name, source_ref, target):
    data = verified_file(root, source_ref, name, load=True)
    (bundle / target).write_bytes(data)
    entry.append({"name": name, "path": target, "sha256": source_ref["sha256"]})


def export_evidence(report, manifest_path, destination):
    """Write a new, deterministic evidence bundle for a comparison report."""
    manifest_path = Path(manifest_path)
    bundle = Path(destination)
    if bundle.exists():
        raise ValueError("Evidence export destination already exists")
    manifest = report["provenance"]
    root = manifest_path.parent
    inputs = manifest.get("inputs", {})
    created = False
    try:
        bundle.mkdir(parents=True)
        created = True
        (bundle / "inputs").mkdir()
        (bundle / "evidence").mkdir()
        report_bytes = json_bytes(report)
        (bundle / "report.json").write_bytes(report_bytes)
        input_entries = []
        manifest_bytes = manifest_path.read_bytes()
        if not json.loads(manifest_bytes.decode("utf-8")) == manifest:
            raise ValueError("Manifest file changed during evaluation")
        (bundle / "inputs/manifest.json").write_bytes(manifest_bytes)
        input_entries.append({"name": "manifest", "path": "inputs/manifest.json",
                              "sha256": _sha256(manifest_bytes)})
        for name, target in (("task_results", "inputs/task-results.json"),
                             ("task_protocol", "inputs/task-protocol")):
            if name in inputs:
                _export_input(root, bundle, input_entries, name, inputs[name], target)
        artifacts = {}
        for row in report["detail"]:
            for strategy in STRATEGIES:
                outcome = row[strategy].get("task_result")
                if not outcome or "evidence_sha256" not in outcome:
                    continue
                digest = outcome["evidence_sha256"]
                if not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError("Invalid verified evidence digest in report")
                source = contained(root, outcome["evidence"], "evidence export")
                try:
                    data = source.read_bytes()
                except OSError as exc:
                    raise ValueError(f"Evidence file is unreadable: {outcome['evidence']}") from exc
                if _sha256(data) != digest:
                    raise ValueError(f"Evidence file changed after verification: {outcome['evidence']}")
                artifacts.setdefault(digest, (data, set()))[1].add(row["id"])
        evidence_entries = []
        for digest, (data, case_ids) in sorted(artifacts.items()):
            path = f"evidence/{digest}.json"
            (bundle / path).write_bytes(data)
            evidence_entries.append({"path": path, "sha256": digest, "case_ids": sorted(case_ids)})
        index = {
            "version": 1,
            "evaluator": "compare_skill_selection",
            "report": {"path": "report.json", "sha256": _sha256(report_bytes)},
            "inputs": sorted(input_entries, key=lambda item: item["name"]),
            "evidence": evidence_entries,
        }
        (bundle / "index.json").write_bytes(json_bytes(index))
        return index
    except BaseException:
        if created:
            shutil.rmtree(bundle, ignore_errors=True)
        raise


def _bundle_ref(bundle, ref, label, *, allow_extra=()):
    if not fields(ref, {"path", "sha256"}, allow_extra) or not text(ref["path"]):
        raise ValueError(f"{label}: invalid bundle reference")
    if not isinstance(ref["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"]):
        raise ValueError(f"{label}: invalid SHA-256")
    path = contained(bundle, ref["path"], label)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"{label}: unreadable bundle file") from exc
    if _sha256(data) != ref["sha256"]:
        raise ValueError(f"{label}: SHA-256 mismatch")
    return data


def verify_export(destination):
    """Check bundle digests and JSON structure without executing any task or service."""
    bundle = Path(destination)
    try:
        index = json.loads((bundle / "index.json").read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Evidence bundle index is unreadable or invalid") from exc
    if (not fields(index, {"version", "evaluator", "report", "inputs", "evidence"})
            or type(index["version"]) is not int or index["version"] != 1
            or not text(index["evaluator"]) or not isinstance(index["inputs"], list)
            or not isinstance(index["evidence"], list)):
        raise ValueError("Evidence bundle index has invalid fields")
    report_data = _bundle_ref(bundle, index["report"], "report", allow_extra=())
    try:
        report = json.loads(report_data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Evidence bundle report is invalid JSON") from exc
    if not isinstance(report, dict):
        raise ValueError("Evidence bundle report must be a JSON object")
    names = set()
    for index_number, entry in enumerate(index["inputs"]):
        label = f"inputs/{index_number}"
        _bundle_ref(bundle, entry, label, allow_extra=("name",))
        if "name" not in entry or not text(entry["name"]) or entry["name"] in names:
            raise ValueError(f"{label}: expected a unique input name")
        names.add(entry["name"])
    paths = set()
    for index_number, entry in enumerate(index["evidence"]):
        label = f"evidence/{index_number}"
        data = _bundle_ref(bundle, entry, label, allow_extra=("case_ids", "queries"))
        if entry["path"] in paths:
            raise ValueError(f"{label}: duplicate evidence path")
        paths.add(entry["path"])
        if "case_ids" in entry and not skill_list(entry["case_ids"]):
            raise ValueError(f"{label}: invalid case_ids")
        if "queries" in entry and not skill_list(entry["queries"]):
            raise ValueError(f"{label}: invalid queries")
        try:
            json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"{label}: evidence file is invalid JSON") from exc
    return {
        "valid": True,
        "evaluator": index["evaluator"],
        "report_sha256": index["report"]["sha256"],
        "inputs": len(index["inputs"]),
        "evidence_files": len(index["evidence"]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--manifest", help="Trusted comparison manifest with local SHA-256 pins")
    target.add_argument("--verify-export", help="Check an exported evidence bundle directory")
    parser.add_argument("--export", help="Write a new evidence bundle directory for the comparison")
    args = parser.parse_args()
    if args.verify_export and args.export:
        parser.error("--export requires --manifest")
    try:
        if args.verify_export:
            print(json.dumps(verify_export(args.verify_export), indent=2, sort_keys=True))
        else:
            report = run(args.manifest)
            if args.export:
                export_evidence(report, args.manifest, args.export)
            print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    except (ValueError, OSError, OverflowError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
