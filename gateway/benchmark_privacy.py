"""Check a synthetic counterpart manifest locally, reading JSON only from stdin."""
from __future__ import annotations

import json
import sys

MAX_MANIFEST_BYTES = 8192
MAX_CHECKS = 32
PROFILE_BANDS = {
    "task_kind": ("debug", "feature", "refactor"),
    "files_touched": ("one", "two_to_five", "six_or_more"),
    "lines_changed": ("up_to_20", "21_to_100", "over_100"),
}
VARIANTS = ("baseline", "reference", "alternative", "defective")
USAGE = "usage: benchmark_privacy.py < manifest.json"


class ManifestError(ValueError):
    """A rejection with a gate-authored message, never input text."""


def require(condition, reason):
    if not condition:
        raise ManifestError(reason)


def require_fields(obj, fields, reason):
    require(type(obj) is dict and obj.keys() == set(fields), reason)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate JSON field")
        obj[key] = value
    return obj


def reject_constant(_value):
    raise ManifestError("non-finite JSON number")


def validate_run(run):
    require_fields(run, ("independent_of_author", "synthetic_only", "automated",
                         "test_origin", "completed_without_errors", "regression_checks",
                         "acceptance_checks", "results"),
                   "invalid verification record fields")
    require(run["independent_of_author"] is True and run["synthetic_only"] is True,
            "independent synthetic verification required")
    require(run["automated"] is True and run["test_origin"] == "generated_only",
            "automated, generated-only checks required")
    require(run["completed_without_errors"] is True, "error-free check execution required")
    regression = run["regression_checks"]
    acceptance = run["acceptance_checks"]
    require(all(type(total) is int and 1 <= total <= MAX_CHECKS
                for total in (regression, acceptance)), "invalid check totals")
    results = run["results"]
    require_fields(results, VARIANTS, "all four variant results required")
    for variant in VARIANTS:
        row = results[variant]
        require_fields(row, ("outcome", "regression_pass", "acceptance_pass"),
                       f"invalid {variant} result fields")
        r_pass, a_pass = row["regression_pass"], row["acceptance_pass"]
        require(type(r_pass) is int and 0 <= r_pass <= regression
                and type(a_pass) is int and 0 <= a_pass <= acceptance,
                f"invalid {variant} pass counts")
        if variant in ("reference", "alternative"):
            valid = row["outcome"] == "pass" and r_pass == regression and a_pass == acceptance
        elif variant == "baseline":
            valid = (row["outcome"] == "behavior_failure"
                     and r_pass == regression and a_pass < acceptance)
        else:
            valid = (row["outcome"] == "behavior_failure"
                     and (r_pass < regression or a_pass < acceptance))
        require(valid, f"unexpected {variant} result")


def validate_manifest(manifest):
    require_fields(manifest, ("schema_version", "profiles", "verification"),
                   "invalid manifest fields")
    version = manifest["schema_version"]
    require(type(version) is int and version == 1, "unsupported schema version")
    profiles = manifest["profiles"]
    require_fields(profiles, ("workload", "counterpart"), "two profiles required")
    for profile in profiles.values():
        require_fields(profile, PROFILE_BANDS, "invalid profile fields")
        for field, allowed in PROFILE_BANDS.items():
            require(type(profile[field]) is str and profile[field] in allowed,
                    f"invalid profile band: {field}")
    require(profiles["workload"] == profiles["counterpart"], "profile bands do not match")

    verification = manifest["verification"]
    require_fields(verification, ("distinct_reviewers", "same_suite_and_variants",
                                  "same_case_outcomes", "runs"), "invalid verification fields")
    require(verification["distinct_reviewers"] is True, "distinct reviewers required")
    require(verification["same_suite_and_variants"] is True
            and verification["same_case_outcomes"] is True, "repeat agreement required")
    runs = verification["runs"]
    require(type(runs) is list and len(runs) == 2, "two verification records required")
    for run in runs:
        validate_run(run)
    require(runs[0] == runs[1], "verification records disagree")


def main():
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(__doc__)
        print(USAGE)
        return 0
    if args:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        raw = sys.stdin.buffer.read(MAX_MANIFEST_BYTES + 1)
        require(len(raw) <= MAX_MANIFEST_BYTES, "manifest exceeds size limit")
        manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                              parse_constant=reject_constant)
        validate_manifest(manifest)
    except ManifestError as error:
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError):
        print("rejected: unreadable or invalid JSON", file=sys.stderr)
        return 1
    print("accepted: manifest checks only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
