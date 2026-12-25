"""Freeze and check a public SWE-bench Verified Harbor subset manifest offline."""
from __future__ import annotations

import hashlib
import json
import re
import sys

SCHEMA_VERSION = 1
MAX_INPUT_BYTES = 64 * 1024
MAX_TASKS = 25
MAX_TEXT = 256
MAX_REPLAY_ARGS = 64
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")
IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
MANIFEST_DIGEST = re.compile(r"[0-9a-f]{64}")
VERDICTS = frozenset({"pass", "fail"})
SELECTION_FIELDS = ("release", "task_ids", "selection_rule", "image_digests", "replay_command")
FROZEN_FIELDS = ("schema_version", *SELECTION_FIELDS)
RUN_FIELDS = ("manifest_sha256", "verdicts")
VERDICT_FIELDS = ("reference", "baseline")
USAGE = "usage: harbor_manifest.py {freeze|verify|start|replay} < input.json"


class ManifestError(ValueError):
    """A fixed rejection message; invalid field values are not echoed."""


def require(condition, message):
    if not condition:
        raise ManifestError(message)


def require_fields(obj, fields, message):
    require(type(obj) is dict and obj.keys() == set(fields), message)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate JSON field")
        obj[key] = value
    return obj


def reject_constant(_value):
    raise ManifestError("non-finite JSON number")


def parse_payload(raw):
    require(len(raw) <= MAX_INPUT_BYTES, "input exceeds size limit")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_constant=reject_constant)
    except ManifestError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ManifestError("unreadable or invalid JSON") from None


def _text(value, label):
    require(type(value) is str and 0 < len(value) <= MAX_TEXT
            and value.strip() == value
            and all(32 <= ord(char) < 127 for char in value),
            f"invalid {label}")
    return value


def _task_ids(value):
    require(type(value) is list and 1 <= len(value) <= MAX_TASKS, "invalid task IDs")
    task_ids = []
    for item in value:
        require(type(item) is str and TASK_ID.fullmatch(item) is not None, "invalid task ID")
        task_ids.append(item)
    require(len(set(task_ids)) == len(task_ids), "duplicate task ID")
    return task_ids


def _image_digests(value, task_ids):
    require(type(value) is dict and set(value) == set(task_ids),
            "image digests must cover each task ID")
    digests = {}
    for task_id in task_ids:
        digest = value[task_id]
        require(type(digest) is str and IMAGE_DIGEST.fullmatch(digest) is not None,
                "invalid image digest")
        digests[task_id] = digest
    return digests


def _replay_command(value):
    require(type(value) is list and 1 <= len(value) <= MAX_REPLAY_ARGS,
            "invalid replay command")
    for item in value:
        require(type(item) is str and 0 < len(item) <= MAX_TEXT
                and all(32 <= ord(char) < 127 for char in item),
                "invalid replay command")
    return list(value)


def _validate_selection(value):
    require_fields(value, SELECTION_FIELDS, "invalid selection fields")
    task_ids = _task_ids(value["task_ids"])
    return {
        "release": _text(value["release"], "release"),
        "task_ids": task_ids,
        "selection_rule": _text(value["selection_rule"], "selection rule"),
        "image_digests": _image_digests(value["image_digests"], task_ids),
        "replay_command": _replay_command(value["replay_command"]),
    }


def _canonical_manifest(selection):
    body = {"schema_version": SCHEMA_VERSION,
            **{key: selection[key] for key in SELECTION_FIELDS}}
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def _manifest_digest(selection):
    return hashlib.sha256(_canonical_manifest(selection)).hexdigest()


def freeze_manifest(selection):
    """Seal the pinned release, task IDs, rule, image digests and replay command."""
    normalized = _validate_selection(selection)
    return {
        "schema_version": SCHEMA_VERSION,
        **normalized,
        "manifest_sha256": _manifest_digest(normalized),
    }


def validate_manifest(manifest):
    """Verify a frozen manifest has exact fields and an intact manifest digest."""
    require_fields(manifest, (*FROZEN_FIELDS, "manifest_sha256"), "invalid manifest fields")
    version = manifest["schema_version"]
    require(type(version) is int and version == SCHEMA_VERSION, "unsupported schema version")
    normalized = _validate_selection({key: manifest[key] for key in SELECTION_FIELDS})
    digest = manifest["manifest_sha256"]
    require(type(digest) is str and MANIFEST_DIGEST.fullmatch(digest) is not None,
            "invalid manifest digest")
    require(digest == _manifest_digest(normalized), "manifest digest mismatch")
    return {"schema_version": SCHEMA_VERSION, **normalized, "manifest_sha256": digest}


def check_start(manifest, observed_images, task_id=None):
    """Refuse to start when any observed image digest differs from the frozen value."""
    frozen = validate_manifest(manifest)
    require(type(observed_images) is dict, "invalid observed image digests")
    if task_id is None:
        tasks = frozen["task_ids"]
        require(set(observed_images) == set(tasks),
                "observed image digests must cover each task ID")
    else:
        require(type(task_id) is str and task_id in frozen["image_digests"], "unknown task ID")
        tasks = [task_id]
        require(task_id in observed_images, f"missing observed image digest for {task_id}")
    for item in tasks:
        observed = observed_images[item]
        require(type(observed) is str and IMAGE_DIGEST.fullmatch(observed) is not None,
                f"invalid observed image digest for {item}")
        require(observed == frozen["image_digests"][item],
                f"image digest mismatch for {item}")
    return frozen


def start_task(manifest, task_id, observed_images, runner):
    """Run the injected task launcher only after the digest gate accepts it."""
    frozen = check_start(manifest, observed_images, task_id)
    return runner(frozen, task_id)


def verify_replays(manifest, runs):
    """Require two identical replays with a passing reference and failing baseline."""
    frozen = validate_manifest(manifest)
    require(type(runs) is list and len(runs) == 2, "two replay runs required")
    task_ids = frozen["task_ids"]
    expected_digest = frozen["manifest_sha256"]
    normalized_runs = []
    for run in runs:
        require_fields(run, RUN_FIELDS, "invalid replay run fields")
        require(run["manifest_sha256"] == expected_digest, "replay manifest digest mismatch")
        verdicts = run["verdicts"]
        require(type(verdicts) is dict and set(verdicts) == set(task_ids),
                "replay verdicts must cover each task ID")
        normalized = {}
        for task_id in task_ids:
            row = verdicts[task_id]
            require_fields(row, VERDICT_FIELDS, "invalid verdict fields")
            reference, baseline = row["reference"], row["baseline"]
            require(type(reference) is str and reference in VERDICTS
                    and type(baseline) is str and baseline in VERDICTS,
                    "invalid replay verdict")
            require(reference == "pass", f"reference did not pass for {task_id}")
            require(baseline == "fail", f"baseline did not fail for {task_id}")
            normalized[task_id] = {"reference": reference, "baseline": baseline}
        normalized_runs.append(normalized)
    require(normalized_runs[0] == normalized_runs[1], "replay verdicts differ")
    return {"status": "verified", "manifest_sha256": expected_digest,
            "task_count": len(task_ids), "runs": 2,
            "reference": "pass", "baseline": "fail"}


def main():
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(__doc__)
        print(USAGE)
        return 0
    if len(args) != 1 or args[0] not in {"freeze", "verify", "start", "replay"}:
        print(USAGE, file=sys.stderr)
        return 2
    command = args[0]
    try:
        payload = parse_payload(sys.stdin.buffer.read(MAX_INPUT_BYTES + 1))
        if command == "freeze":
            result = freeze_manifest(payload)
        elif command == "verify":
            frozen = validate_manifest(payload)
            result = {"status": "valid", "manifest_sha256": frozen["manifest_sha256"],
                      "task_count": len(frozen["task_ids"])}
        elif command == "start":
            require_fields(payload, ("manifest", "observed_images", "task_id"),
                           "invalid start request fields")
            task_id = payload["task_id"]
            require(task_id is None or type(task_id) is str, "invalid task ID")
            frozen = check_start(payload["manifest"], payload["observed_images"], task_id)
            result = {"status": "startable", "manifest_sha256": frozen["manifest_sha256"],
                      "tasks": [task_id] if task_id is not None else frozen["task_ids"]}
        else:
            require_fields(payload, ("manifest", "runs"), "invalid replay request fields")
            result = verify_replays(payload["manifest"], payload["runs"])
    except ManifestError as error:
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError):
        print("rejected: unreadable or invalid JSON", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
