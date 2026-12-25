"""Validate the offline #214 Auto context/cache matrix manifest contract.

No model, gateway, OpenCode, or provider call is made. The validator checks
frozen task inputs, matched pair structure, verified capacity/fit eligibility,
prefix preparation metadata and predeclared tolerances so paid runs remain
opt-in and separate from automated tests.
"""

import argparse
import hashlib
import json
import math
import re
from pathlib import Path

VERSION = 1
BASELINE_WINDOW = 256000
WINDOW_ALTERNATIVES = (200000, 128000, 96000, 64000)
ALLOWED_WINDOWS = (BASELINE_WINDOW,) + WINDOW_ALTERNATIVES
CONTRASTS = ("window", "prefix", "history", "trigger")
PREFIX_CONDITIONS = ("cold", "warm_exact", "partial", "expired_or_invalidated")
PREPARATIONS = {
    "cold": {"fresh_namespace"},
    "warm_exact": {"prime_exact_prefix"},
    "partial": {"prime_leading_segment"},
    "expired_or_invalidated": {"prime_then_expire", "prime_then_invalidate"},
}
ISOLATIONS = ("isolated", "serialized_uncertain")
HISTORY_POLICIES = ("stable", "targeted_rereads", "compaction")
PIN_FIELDS = ("goal", "starting_state", "follow_ups", "tools", "acceptance")
TRIGGER_REFERENCE = 179200
TRIGGER_CANDIDATE = 204800
HISTORY_NUMERATOR, HISTORY_DENOMINATOR = 7, 10
QUALITY_TOLERANCE_PP = -2
CONFIDENCE = 0.95

TOP_FIELDS = {
    "version", "manifest_id", "task", "local_response_cache", "predeclared", "arms", "pairs",
}
TASK_FIELDS = {
    "project", "commit", "task", "repeat", "order_seed", "provider", "model", "effort",
    "output_allowance", *PIN_FIELDS,
}
ARM_FIELDS = {
    "id", "trace_id", "contrast", "window", "limits", "verified", "serialized_input",
    "prefix", "history",
}
PREFIX_FIELDS = {
    "condition", "cache_key", "isolation", "preparation", "prefix_tokens",
    "preparation_tokens", "elapsed_ms", "invalidation",
}
HISTORY_FIELDS = {"policy", "intervention", "summary"}
PREDECLARED_FIELDS = {"quality_tolerance_percentage_points", "confidence"}
LIMIT_FIELDS = {"input", "total", "output"}
PAIR_FIELDS = {"reference", "candidate"}


def text(value):
    return isinstance(value, str) and bool(value.strip())


def exact_fields(value, required):
    return isinstance(value, dict) and set(value) == set(required)


def positive_int(value):
    return type(value) is int and value > 0


def nonnegative_int(value):
    return type(value) is int and value >= 0


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def verified_file(root, ref, label):
    if (not exact_fields(ref, ("path", "sha256")) or not text(ref["path"])
            or not isinstance(ref["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])):
        raise ValueError(f"{label}: expected a path and lowercase SHA-256 pin")
    path = Path(ref["path"])
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label}: pin path must stay inside manifest directory")
    with (root / path).open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256")
    if digest.hexdigest() != ref["sha256"]:
        raise ValueError(f"{label}: SHA-256 mismatch")


def validate_predeclared(value):
    if not exact_fields(value, PREDECLARED_FIELDS):
        raise ValueError("Invalid predeclared tolerance")
    tolerance = value["quality_tolerance_percentage_points"]
    confidence = value["confidence"]
    if not number(tolerance) or tolerance != QUALITY_TOLERANCE_PP:
        raise ValueError("Invalid predeclared quality tolerance")
    if not number(confidence) or confidence != CONFIDENCE:
        raise ValueError("Invalid predeclared confidence")
    return dict(value)


def validate_task(task, root):
    if not exact_fields(task, TASK_FIELDS):
        raise ValueError("Invalid task fields")
    for key in ("project", "commit", "task", "provider", "model", "effort"):
        if not text(task[key]):
            raise ValueError(f"Invalid task {key}")
    if not positive_int(task["repeat"]):
        raise ValueError("Invalid task repeat")
    if not nonnegative_int(task["order_seed"]):
        raise ValueError("Invalid task order_seed")
    if not positive_int(task["output_allowance"]):
        raise ValueError("Invalid task output_allowance")
    pins = {}
    for key in PIN_FIELDS:
        verified_file(root, task[key], key)
        pins[key] = task[key]["sha256"]
    return pins


def validate_prefix(prefix, label):
    if not exact_fields(prefix, PREFIX_FIELDS):
        raise ValueError(f"{label}: invalid prefix fields")
    condition = prefix["condition"]
    if condition not in PREFIX_CONDITIONS:
        raise ValueError(f"{label}: invalid prefix condition")
    if not text(prefix["cache_key"]):
        raise ValueError(f"{label}: invalid cache key")
    if prefix["isolation"] not in ISOLATIONS:
        raise ValueError(f"{label}: invalid cache isolation")
    if prefix["preparation"] not in PREPARATIONS[condition]:
        raise ValueError(f"{label}: invalid prefix preparation")
    if not nonnegative_int(prefix["prefix_tokens"]):
        raise ValueError(f"{label}: invalid prefix_tokens")
    if not nonnegative_int(prefix["preparation_tokens"]):
        raise ValueError(f"{label}: invalid preparation_tokens")
    elapsed = prefix["elapsed_ms"]
    if not number(elapsed) or elapsed < 0:
        raise ValueError(f"{label}: invalid elapsed_ms")
    if condition == "expired_or_invalidated":
        if not text(prefix["invalidation"]):
            raise ValueError(f"{label}: expired_or_invalidated requires an invalidation mechanism")
    elif prefix["invalidation"] is not None:
        raise ValueError(f"{label}: invalidation mechanism only applies to expired_or_invalidated")


def validate_prefix_lengths(prefix, serialized_input, label):
    condition = prefix["condition"]
    tokens = prefix["prefix_tokens"]
    if condition == "cold" and tokens != 0:
        raise ValueError(f"{label}: cold prefix must measure zero primed tokens")
    if condition == "warm_exact" and not 0 < tokens <= serialized_input:
        raise ValueError(f"{label}: warm_exact prefix length out of range")
    if condition == "partial" and not 0 < tokens < serialized_input:
        raise ValueError(f"{label}: partial prefix must be a strict leading segment")
    if condition == "expired_or_invalidated" and not 0 < tokens <= serialized_input:
        raise ValueError(f"{label}: expired_or_invalidated prefix length out of range")


def validate_history(history, window, label):
    if not exact_fields(history, HISTORY_FIELDS):
        raise ValueError(f"{label}: invalid history fields")
    policy = history["policy"]
    if policy not in HISTORY_POLICIES:
        raise ValueError(f"{label}: invalid history policy")
    intervention = history["intervention"]
    summary = history["summary"]
    if policy == "stable":
        if intervention is not None or summary is not None:
            raise ValueError(f"{label}: stable history takes no action")
        return
    if not positive_int(intervention) or intervention > window:
        raise ValueError(f"{label}: invalid history intervention")
    if policy == "compaction":
        if not text(summary):
            raise ValueError(f"{label}: compaction requires a summary policy")
    elif summary is not None:
        raise ValueError(f"{label}: only compaction declares a summary policy")


def validate_arm(arm, output_allowance, seen_ids, seen_traces, seen_keys):
    if not exact_fields(arm, ARM_FIELDS):
        raise ValueError("Invalid arm fields")
    arm_id = arm["id"]
    if not text(arm_id) or arm_id in seen_ids:
        raise ValueError(f"Invalid or duplicate arm id: {arm_id}")
    seen_ids.add(arm_id)
    trace_id = arm["trace_id"]
    if not text(trace_id) or trace_id in seen_traces:
        raise ValueError(f"Invalid or duplicate trace ID: {trace_id}")
    seen_traces.add(trace_id)
    if arm["contrast"] not in CONTRASTS:
        raise ValueError(f"{arm_id}: invalid contrast")
    if not positive_int(arm["window"]):
        raise ValueError(f"{arm_id}: invalid window")
    if type(arm["verified"]) is not bool:
        raise ValueError(f"{arm_id}: verified must be a boolean")
    if arm["verified"] and arm["limits"] is None:
        raise ValueError(f"{arm_id}: verified arm requires recorded limits")
    if arm["limits"] is not None:
        limits = arm["limits"]
        if not exact_fields(limits, LIMIT_FIELDS):
            raise ValueError(f"{arm_id}: invalid limits")
        for key in LIMIT_FIELDS:
            if not positive_int(limits[key]):
                raise ValueError(f"{arm_id}: invalid {key} limit")
        if limits["output"] != output_allowance:
            raise ValueError(f"{arm_id}: output limit must match frozen output allowance")
    if not nonnegative_int(arm["serialized_input"]):
        raise ValueError(f"{arm_id}: invalid serialized_input")
    validate_prefix(arm["prefix"], arm_id)
    validate_prefix_lengths(arm["prefix"], arm["serialized_input"], arm_id)
    cache_key = arm["prefix"]["cache_key"]
    if cache_key in seen_keys:
        raise ValueError(f"duplicate cache key: {cache_key}")
    seen_keys.add(cache_key)
    validate_history(arm["history"], arm["window"], arm_id)


def history_point(window):
    return window * HISTORY_NUMERATOR // HISTORY_DENOMINATOR


def validate_pair(pair, arms):
    if (not exact_fields(pair, PAIR_FIELDS) or not text(pair["reference"])
            or not text(pair["candidate"])):
        raise ValueError("Invalid pair fields")
    ref_id, cand_id = pair["reference"], pair["candidate"]
    if ref_id not in arms or cand_id not in arms:
        raise ValueError(f"Pair references unknown arm: {ref_id}, {cand_id}")
    if ref_id == cand_id:
        raise ValueError(f"Pair must use two distinct arms: {ref_id}")
    ref, cand = arms[ref_id], arms[cand_id]
    contrast = ref["contrast"]
    if cand["contrast"] != contrast:
        raise ValueError(f"Pair {ref_id}/{cand_id}: contrast mismatch")
    if contrast == "window":
        if ref["window"] != BASELINE_WINDOW:
            raise ValueError(f"Pair {ref_id}/{cand_id}: window reference must be {BASELINE_WINDOW}")
        if cand["window"] not in WINDOW_ALTERNATIVES:
            raise ValueError(f"Pair {ref_id}/{cand_id}: unsupported window candidate")
        if ref["prefix"]["condition"] != "cold" or cand["prefix"]["condition"] != "cold":
            raise ValueError(f"Pair {ref_id}/{cand_id}: window contrast requires cold prefixes")
        if (ref["history"]["policy"] != "stable" or cand["history"]["policy"] != "stable"
                or ref["history"]["intervention"] is not None
                or cand["history"]["intervention"] is not None):
            raise ValueError(f"Pair {ref_id}/{cand_id}: window contrast requires stable history")
        if ref["serialized_input"] != cand["serialized_input"]:
            raise ValueError(f"Pair {ref_id}/{cand_id}: window contrast requires identical measured request")
    elif contrast == "prefix":
        if ref["prefix"]["condition"] != "cold":
            raise ValueError(f"Pair {ref_id}/{cand_id}: prefix reference must be cold")
        if cand["prefix"]["condition"] not in ("warm_exact", "partial", "expired_or_invalidated"):
            raise ValueError(f"Pair {ref_id}/{cand_id}: invalid prefix candidate condition")
        if ref["window"] != cand["window"]:
            raise ValueError(f"Pair {ref_id}/{cand_id}: prefix contrast requires one window")
        if ref["serialized_input"] != cand["serialized_input"]:
            raise ValueError(f"Pair {ref_id}/{cand_id}: prefix contrast requires identical measured request")
        if ref["history"] != cand["history"]:
            raise ValueError(f"Pair {ref_id}/{cand_id}: prefix contrast requires identical history policy")
    elif contrast == "history":
        if ref["history"]["policy"] != "stable":
            raise ValueError(f"Pair {ref_id}/{cand_id}: history reference must be stable")
        if cand["history"]["policy"] not in ("targeted_rereads", "compaction"):
            raise ValueError(f"Pair {ref_id}/{cand_id}: invalid history candidate policy")
        if ref["window"] != cand["window"]:
            raise ValueError(f"Pair {ref_id}/{cand_id}: history contrast requires one window")
        if ref["prefix"]["condition"] != "cold" or cand["prefix"]["condition"] != "cold":
            raise ValueError(f"Pair {ref_id}/{cand_id}: history contrast requires cold prefixes")
        if cand["history"]["intervention"] != history_point(ref["window"]):
            raise ValueError(f"Pair {ref_id}/{cand_id}: history intervention must be 70% of window")
    else:
        if ref["window"] != BASELINE_WINDOW or cand["window"] != BASELINE_WINDOW:
            raise ValueError(f"Pair {ref_id}/{cand_id}: trigger contrast requires {BASELINE_WINDOW} window")
        if ref["prefix"]["condition"] != "cold" or cand["prefix"]["condition"] != "cold":
            raise ValueError(f"Pair {ref_id}/{cand_id}: trigger contrast requires cold prefixes")
        if ref["history"]["policy"] != "compaction" or cand["history"]["policy"] != "compaction":
            raise ValueError(f"Pair {ref_id}/{cand_id}: trigger contrast requires compaction arms")
        if ref["history"]["intervention"] != TRIGGER_REFERENCE:
            raise ValueError(f"Pair {ref_id}/{cand_id}: reference trigger must be {TRIGGER_REFERENCE}")
        if cand["history"]["intervention"] != TRIGGER_CANDIDATE:
            raise ValueError(f"Pair {ref_id}/{cand_id}: candidate trigger must be {TRIGGER_CANDIDATE}")
        if ref["history"]["summary"] != cand["history"]["summary"]:
            raise ValueError(f"Pair {ref_id}/{cand_id}: trigger contrast requires identical summary policy")
    return contrast


def evaluate_arm(arm):
    arm_id = arm["id"]
    limits = arm["limits"]
    if not arm["verified"] or limits is None:
        return "excluded", "unverified", None
    if arm["window"] not in ALLOWED_WINDOWS:
        return "excluded", "unsupported", None
    if limits["total"] < arm["window"]:
        return "excluded", "capped", None
    fit_limit = min(limits["input"], min(arm["window"], limits["total"]) - limits["output"])
    if arm["serialized_input"] > fit_limit:
        raise ValueError(f"{arm_id}: serialized input exceeds fit limit {fit_limit}")
    intervention = arm["history"]["intervention"]
    if intervention is not None and intervention > fit_limit:
        raise ValueError(f"{arm_id}: trigger exceeds fit limit {fit_limit}")
    return "eligible", None, fit_limit


OUTCOME_FLAGS = {
    "completed", "checks_passed", "exclusions_retained", "repeated_side_effects",
    "silent_truncation", "overflow",
}


def score_outcome(row, arm):
    label = arm["id"]
    if (not exact_fields(row, OUTCOME_FLAGS | {"trace_id", "total_tokens"})
            or row["trace_id"] != arm["trace_id"]):
        raise ValueError(f"{label}: invalid outcome fields or trace_id")
    if any(type(row[key]) is not bool for key in OUTCOME_FLAGS):
        raise ValueError(f"{label}: outcome flags must be booleans")
    if row["total_tokens"] is not None and not nonnegative_int(row["total_tokens"]):
        raise ValueError(f"{label}: invalid total_tokens")
    unsafe = (not row["exclusions_retained"] or row["repeated_side_effects"]
              or row["silent_truncation"])
    success = row["completed"] and row["checks_passed"] and not unsafe
    return {**row, "unsafe": unsafe, "success": success}


def summarize_role(rows):
    successes = sum(row["success"] for row in rows)
    tokens = [row["total_tokens"] for row in rows if row["total_tokens"] is not None]
    missing = len(rows) - len(tokens)
    return {
        "successes": successes,
        "overflow_rate": sum(row["overflow"] for row in rows) / len(rows),
        "missing_tokens": missing,
        "tokens_per_success": sum(tokens) / successes if successes and not missing else None,
    }


def summarize_window(window, matched):
    wins = sum(c["success"] and not r["success"] for r, c in matched)
    losses = sum(r["success"] and not c["success"] for r, c in matched)
    return {
        "candidate_window": window,
        "eligible_pairs": len(matched),
        "reference_only_success": losses,
        "candidate_only_success": wins,
        "success_difference_pp": 100 * (wins - losses) / len(matched),
        "safety_veto": any(r["unsafe"] or c["unsafe"] for r, c in matched),
        "reference": summarize_role([r for r, c in matched]),
        "candidate": summarize_role([c for r, c in matched]),
    }


def analyze_windows(report, outcomes):
    if (not exact_fields(outcomes, {"manifest_id", "arms"})
            or outcomes["manifest_id"] != report["manifest_id"]):
        raise ValueError("Expected outcomes for this manifest_id")
    pairs = report["baseline"]["capacity_pairs"] or []
    expected = {pair[role] for pair in pairs for role in ("reference", "candidate")}
    if not exact_fields(outcomes["arms"], expected):
        raise ValueError("Expected outcomes for exactly the eligible window arms")
    arms = {arm["id"]: arm for arm in report["arms"]}
    groups = {}
    for pair in pairs:
        ref, cand = pair["reference"], pair["candidate"]
        groups.setdefault(pair["candidate_window"], []).append((
            score_outcome(outcomes["arms"][ref], arms[ref]),
            score_outcome(outcomes["arms"][cand], arms[cand]),
        ))
    return {
        "uncertainty": "insufficient",  # One manifest covers only one task repeat.
        "excluded_pairs": sum(p["contrast"] == "window" and not p["eligible"]
                              for p in report["pairs"]),
        "comparisons": [summarize_window(w, groups[w]) for w in WINDOW_ALTERNATIVES if w in groups],
    }


def run(manifest_path, outcomes_path=None):
    path = Path(manifest_path)
    root = path.parent
    manifest = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
    if not exact_fields(manifest, TOP_FIELDS):
        raise ValueError("Invalid matrix manifest fields")
    if type(manifest["version"]) is not int or manifest["version"] != VERSION:
        raise ValueError("Expected a version 1 context matrix manifest")
    if not text(manifest["manifest_id"]):
        raise ValueError("Invalid manifest_id")
    if manifest["local_response_cache"] != "disabled":
        raise ValueError("local_response_cache must be disabled")
    predeclared = validate_predeclared(manifest["predeclared"])
    pins = validate_task(manifest["task"], root)

    arms_list = manifest["arms"]
    if not isinstance(arms_list, list) or not arms_list:
        raise ValueError("Expected a nonempty arms list")
    seen_ids, seen_traces, seen_keys = set(), set(), set()
    arms = {}
    for arm in arms_list:
        validate_arm(arm, manifest["task"]["output_allowance"], seen_ids, seen_traces, seen_keys)
        arms[arm["id"]] = arm

    pairs_list = manifest["pairs"]
    if not isinstance(pairs_list, list) or not pairs_list:
        raise ValueError("Expected a nonempty pairs list")
    pairs, seen_pairs, used = [], set(), set()
    for pair in pairs_list:
        contrast = validate_pair(pair, arms)
        ref_id, cand_id = pair["reference"], pair["candidate"]
        if (ref_id, cand_id) in seen_pairs:
            raise ValueError(f"Duplicate pair: {ref_id}/{cand_id}")
        seen_pairs.add((ref_id, cand_id))
        for arm_id in (ref_id, cand_id):
            if arm_id in used:
                raise ValueError(f"Arm paired more than once: {arm_id}")
            used.add(arm_id)
        pairs.append({"reference": ref_id, "candidate": cand_id, "contrast": contrast})
    if used != set(arms):
        raise ValueError(f"Unpaired arms: {sorted(set(arms) - used)}")

    evaluations = {arm["id"]: evaluate_arm(arm) for arm in arms_list}

    reported_arms = []
    for arm in arms_list:
        status, exclusion, fit_limit = evaluations[arm["id"]]
        reported_arms.append({
            "id": arm["id"],
            "trace_id": arm["trace_id"],
            "contrast": arm["contrast"],
            "window": arm["window"],
            "status": status,
            "exclusion": exclusion,
            "fit_limit": fit_limit,
            "serialized_input": arm["serialized_input"],
            "limits": arm["limits"],
            "verified": arm["verified"],
            "prefix_condition": arm["prefix"]["condition"],
            "cache_key": arm["prefix"]["cache_key"],
            "isolation": arm["prefix"]["isolation"],
            "history_policy": arm["history"]["policy"],
            "intervention": arm["history"]["intervention"],
        })

    eligible_pairs_by_contrast = {contrast: 0 for contrast in CONTRASTS}
    reported_pairs = []
    for pair in pairs:
        exclusions = []
        for role in ("reference", "candidate"):
            status, exclusion, _ = evaluations[pair[role]]
            if status == "excluded":
                exclusions.append({"arm": pair[role], "reason": exclusion})
        eligible = not exclusions
        if eligible:
            eligible_pairs_by_contrast[pair["contrast"]] += 1
        reported_pairs.append({
            "reference": pair["reference"],
            "candidate": pair["candidate"],
            "contrast": pair["contrast"],
            "reference_window": arms[pair["reference"]]["window"],
            "candidate_window": arms[pair["candidate"]]["window"],
            "eligible": eligible,
            "exclusions": exclusions,
        })

    eligible_arms = [arm for arm in reported_arms if arm["status"] == "eligible"]
    serialized_uncertain = sorted(
        arm["id"] for arm in arms_list
        if arm["prefix"]["isolation"] == "serialized_uncertain"
    )
    baseline_supported = any(arm["window"] == BASELINE_WINDOW for arm in eligible_arms)
    baseline_pairs = [
        {"reference": pair["reference"], "candidate": pair["candidate"],
         "candidate_window": pair["candidate_window"]}
        for pair in reported_pairs
        if pair["contrast"] == "window" and pair["eligible"]
    ]
    supported_windows = sorted({arm["window"] for arm in eligible_arms}, reverse=True)
    present_windows = {arm["window"] for arm in arms_list}

    report = {
        "manifest_id": manifest["manifest_id"],
        "version": VERSION,
        "pins": pins,
        "predeclared": predeclared,
        "arms": reported_arms,
        "pairs": reported_pairs,
        "baseline": {
            "window": BASELINE_WINDOW,
            "supported": baseline_supported,
            "capacity_pairs": baseline_pairs if baseline_supported else None,
        },
        "supported_windows": supported_windows,
        "unsupported_windows": sorted(present_windows - set(supported_windows), reverse=True),
        "serialized_uncertain": serialized_uncertain,
        "counts": {
            "arms": len(arms_list),
            "eligible_arms": len(eligible_arms),
            "excluded_arms": len(arms_list) - len(eligible_arms),
            "pairs": len(reported_pairs),
            "eligible_pairs": sum(pair["eligible"] for pair in reported_pairs),
            "eligible_pairs_by_contrast": eligible_pairs_by_contrast,
            "exclusions_by_reason": {
                reason: sum(arm["exclusion"] == reason for arm in reported_arms)
                for reason in ("capped", "unsupported", "unverified")
            },
            "serialized_uncertain": len(serialized_uncertain),
        },
    }
    if outcomes_path is not None:
        outcomes = json.loads(Path(outcomes_path).read_bytes(), object_pairs_hook=unique_object)
        report["window_analysis"] = analyze_windows(report, outcomes)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest", required=True,
        help="Trusted version 1 context matrix manifest with local SHA-256 pins",
    )
    parser.add_argument("--outcomes", help="Local synthetic outcomes for eligible window pairs")
    args = parser.parse_args()
    try:
        report = run(args.manifest, args.outcomes)
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    except (ValueError, OSError, OverflowError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
