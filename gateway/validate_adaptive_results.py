"""Validate paired structural evidence for Adaptive Router evaluation arms B, C, and D.

This is an offline structural gate only. It does not read real evaluation data,
compute outcome estimates, reconcile spend, or make an adoption claim. Accepted
input has exactly this shape (all digests and versions are opaque non-empty strings):

{
  "schema_version": 1,
  "arms": {
    "B": {"routing": "corrected_complexity", "learning_state": "none",
          "setup": SETUP},
    "C": {"routing": "adaptive", "learning_state": "clean",
          "setup": SETUP},
    "D": {"routing": "adaptive", "learning_state": "warmed",
          "setup": SETUP}
  },
  "snapshots": {
    "postgres_version": "...", "schema_digest": "...", "settings_digest": "...",
    "clean": {"snapshot_id": "...", "digest": "...", "learned_record_count": 0,
              "restore_digest": "..."},
    "warmed": {"snapshot_id": "...", "digest": "...", "learned_record_count": 4,
               "restore_digest": "...",
               "warmup": {"source_set": "development",
                          "opencode_gateway_learner_path": true,
                          "hand_edited": false, "updates": 2}}
  },
  "runs": [
    {"arm": "B", "task_id": "...", "replicate": 1, "verified_success": true,
     "acceptance": {"trusted": true, "status": "passed",
                    "prohibited_side_effect": false, "policy_violation": false},
     "postgres_snapshot_id": null, "postgres_restored": false,
     "runtime_cache_cleared": true}
  ]
}

SETUP has fields opencode_version, opencode_build, config_digest,
permissions_digest, model_pool_digest, tasks_digest, and acceptance_digest.
B, C, and D must each cover the same complete set of (task_id, replicate)
pairs. C runs must apply the clean snapshot and D runs the warmed snapshot
before each replicate. verified_success must equal: trusted acceptance status
is "passed", with no prohibited side effect and no policy violation. JSON input
comes from one optional file path or stdin. The result is JSON on stdout:
exit 0 for valid structural evidence, 1 for rejection, and 2 for bad CLI usage.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

MAX_INPUT_BYTES = 1_048_576
SCHEMA_VERSION = 1
SCOPE = "paired-structural-evidence"
ARMS = ("B", "C", "D")
ARM_ROLES = {
    "B": ("corrected_complexity", "none"),
    "C": ("adaptive", "clean"),
    "D": ("adaptive", "warmed"),
}
SETUP_FIELDS = (
    "opencode_version",
    "opencode_build",
    "config_digest",
    "permissions_digest",
    "model_pool_digest",
    "tasks_digest",
    "acceptance_digest",
)
ACCEPTANCE_STATUSES = ("passed", "failed", "error", "timeout")
USAGE = "usage: validate_adaptive_results.py [results.json]"


class ValidationError(ValueError):
    """A gate-authored rejection that never echoes input text."""

    def __init__(self, code: str, path: str):
        super().__init__(code)
        self.code = code
        self.path = path


def _fail(code: str, path: str):
    raise ValidationError(code, path)


def _require(condition: bool, code: str, path: str):
    if not condition:
        _fail(code, path)


def _fields(value, fields, path: str):
    _require(
        type(value) is dict and set(value) == set(fields),
        "invalid-fields",
        path,
    )


def _text(value, path: str):
    _require(type(value) is str and bool(value.strip()), "invalid-string", path)


def _boolean(value, path: str):
    _require(type(value) is bool, "invalid-boolean", path)


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            _fail("duplicate-json-field", "/")
        obj[key] = value
    return obj


def _reject_constant(_value):
    _fail("non-finite-json-number", "/")


def _parse(raw: bytes):
    if len(raw) > MAX_INPUT_BYTES:
        _fail("input-too-large", "/")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        _fail("invalid-json", "/")
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except ValidationError:
        raise
    except (ValueError, RecursionError):
        _fail("invalid-json", "/")


def _validate_setup(value, path: str):
    _fields(value, SETUP_FIELDS, path)
    for field in SETUP_FIELDS:
        _text(value[field], f"{path}/{field}")


def _validate_arms(arms):
    _fields(arms, ARMS, "/arms")
    for arm in ARMS:
        path = f"/arms/{arm}"
        entry = arms[arm]
        _fields(entry, ("routing", "learning_state", "setup"), path)
        routing, learning_state = ARM_ROLES[arm]
        _require(
            type(entry["routing"]) is str and entry["routing"] == routing,
            "invalid-arm-routing",
            f"{path}/routing",
        )
        _require(
            type(entry["learning_state"]) is str
            and entry["learning_state"] == learning_state,
            "invalid-learning-state",
            f"{path}/learning_state",
        )
        _validate_setup(entry["setup"], f"{path}/setup")
    for arm in ("C", "D"):
        _require(
            arms[arm]["setup"] == arms["B"]["setup"],
            "setup-mismatch",
            f"/arms/{arm}/setup",
        )


def _validate_snapshots(snapshots):
    _fields(
        snapshots,
        ("postgres_version", "schema_digest", "settings_digest", "clean", "warmed"),
        "/snapshots",
    )
    for field in ("postgres_version", "schema_digest", "settings_digest"):
        _text(snapshots[field], f"/snapshots/{field}")

    clean_path = "/snapshots/clean"
    clean = snapshots["clean"]
    _fields(
        clean,
        ("snapshot_id", "digest", "learned_record_count", "restore_digest"),
        clean_path,
    )
    for field in ("snapshot_id", "digest", "restore_digest"):
        _text(clean[field], f"{clean_path}/{field}")
    _require(
        type(clean["learned_record_count"]) is int
        and clean["learned_record_count"] == 0,
        "clean-state-not-empty",
        f"{clean_path}/learned_record_count",
    )
    _require(
        clean["restore_digest"] == clean["digest"],
        "restore-digest-mismatch",
        f"{clean_path}/restore_digest",
    )

    warmed_path = "/snapshots/warmed"
    warmed = snapshots["warmed"]
    _fields(
        warmed,
        (
            "snapshot_id",
            "digest",
            "learned_record_count",
            "restore_digest",
            "warmup",
        ),
        warmed_path,
    )
    for field in ("snapshot_id", "digest", "restore_digest"):
        _text(warmed[field], f"{warmed_path}/{field}")
    _require(
        type(warmed["learned_record_count"]) is int
        and warmed["learned_record_count"] > 0,
        "warmed-state-empty",
        f"{warmed_path}/learned_record_count",
    )
    _require(
        warmed["restore_digest"] == warmed["digest"],
        "restore-digest-mismatch",
        f"{warmed_path}/restore_digest",
    )
    warmup_path = f"{warmed_path}/warmup"
    warmup = warmed["warmup"]
    _fields(
        warmup,
        (
            "source_set",
            "opencode_gateway_learner_path",
            "hand_edited",
            "updates",
        ),
        warmup_path,
    )
    _require(
        type(warmup["source_set"]) is str
        and warmup["source_set"] == "development",
        "invalid-warmup-source",
        f"{warmup_path}/source_set",
    )
    _require(
        warmup["opencode_gateway_learner_path"] is True,
        "warmup-path-required",
        f"{warmup_path}/opencode_gateway_learner_path",
    )
    _require(
        warmup["hand_edited"] is False,
        "hand-edited-warmup",
        f"{warmup_path}/hand_edited",
    )
    _require(
        type(warmup["updates"]) is int and warmup["updates"] > 0,
        "warmup-updates-required",
        f"{warmup_path}/updates",
    )
    _require(
        clean["snapshot_id"] != warmed["snapshot_id"]
        and clean["digest"] != warmed["digest"],
        "snapshots-not-distinct",
        "/snapshots",
    )
    return clean["snapshot_id"], warmed["snapshot_id"]


def _validate_acceptance(run, path: str):
    acceptance_path = f"{path}/acceptance"
    acceptance = run["acceptance"]
    _fields(
        acceptance,
        ("trusted", "status", "prohibited_side_effect", "policy_violation"),
        acceptance_path,
    )
    _require(
        acceptance["trusted"] is True,
        "acceptance-not-trusted",
        f"{acceptance_path}/trusted",
    )
    status = acceptance["status"]
    _require(
        type(status) is str and status in ACCEPTANCE_STATUSES,
        "invalid-acceptance-status",
        f"{acceptance_path}/status",
    )
    side_effect = acceptance["prohibited_side_effect"]
    policy_violation = acceptance["policy_violation"]
    _boolean(side_effect, f"{acceptance_path}/prohibited_side_effect")
    _boolean(policy_violation, f"{acceptance_path}/policy_violation")
    return status == "passed" and not side_effect and not policy_violation


def _validate_runs(runs, clean_id: str, warmed_id: str):
    _require(type(runs) is list and bool(runs), "runs-required", "/runs")
    seen = set()
    pairs = set()
    expected_snapshot = {"C": clean_id, "D": warmed_id}
    for index, run in enumerate(runs):
        path = f"/runs/{index}"
        _fields(
            run,
            (
                "arm",
                "task_id",
                "replicate",
                "verified_success",
                "acceptance",
                "postgres_snapshot_id",
                "postgres_restored",
                "runtime_cache_cleared",
            ),
            path,
        )
        arm = run["arm"]
        _require(
            type(arm) is str and arm in ARMS,
            "invalid-arm",
            f"{path}/arm",
        )
        _text(run["task_id"], f"{path}/task_id")
        replicate = run["replicate"]
        _require(
            type(replicate) is int and replicate >= 1,
            "invalid-replicate",
            f"{path}/replicate",
        )
        verified_success = run["verified_success"]
        _boolean(verified_success, f"{path}/verified_success")
        expected_success = _validate_acceptance(run, path)
        _require(
            verified_success == expected_success,
            "verified-success-mismatch",
            f"{path}/verified_success",
        )
        snapshot_id = run["postgres_snapshot_id"]
        _require(
            snapshot_id is None
            or (type(snapshot_id) is str and bool(snapshot_id.strip())),
            "invalid-snapshot-id",
            f"{path}/postgres_snapshot_id",
        )
        restored = run["postgres_restored"]
        _boolean(restored, f"{path}/postgres_restored")
        cache_cleared = run["runtime_cache_cleared"]
        _boolean(cache_cleared, f"{path}/runtime_cache_cleared")
        _require(
            cache_cleared is True,
            "runtime-cache-not-cleared",
            f"{path}/runtime_cache_cleared",
        )
        if arm == "B":
            _require(
                snapshot_id is None and restored is False,
                "unexpected-learning-snapshot",
                path,
            )
        else:
            _require(
                restored is True,
                "snapshot-not-restored",
                f"{path}/postgres_restored",
            )
            _require(
                snapshot_id == expected_snapshot[arm],
                "wrong-snapshot-applied",
                f"{path}/postgres_snapshot_id",
            )
        key = (arm, run["task_id"], replicate)
        _require(key not in seen, "duplicate-replicate", path)
        seen.add(key)
        pairs.add((run["task_id"], replicate))
    for task_id, replicate in sorted(pairs):
        _require(
            all((arm, task_id, replicate) in seen for arm in ARMS),
            "incomplete-pairing",
            "/runs",
        )
    return len(pairs)


def _validate(document) -> int:
    _fields(document, ("schema_version", "arms", "snapshots", "runs"), "/")
    version = document["schema_version"]
    _require(
        type(version) is int and version == SCHEMA_VERSION,
        "unsupported-schema-version",
        "/schema_version",
    )
    _validate_arms(document["arms"])
    clean_id, warmed_id = _validate_snapshots(document["snapshots"])
    return _validate_runs(document["runs"], clean_id, warmed_id)


def _rejection(error: ValidationError):
    return {
        "scope": SCOPE,
        "valid": False,
        "errors": [{"path": error.path, "code": error.code}],
    }


def check_document(document):
    """Return structural JSON for a parsed document; never returns metrics."""
    try:
        paired = _validate(document)
    except ValidationError as error:
        return _rejection(error)
    return {"scope": SCOPE, "valid": True, "paired_task_replicates": paired}


def _read_input(args):
    if not args:
        return sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    try:
        with Path(args[0]).open("rb") as handle:
            return handle.read(MAX_INPUT_BYTES + 1)
    except OSError:
        _fail("input-unreadable", "/")


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if args in (["-h"], ["--help"]):
        print(__doc__)
        print(USAGE)
        return 0
    if len(args) > 1:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        document = _parse(_read_input(args))
    except ValidationError as error:
        result = _rejection(error)
    else:
        result = check_document(document)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
