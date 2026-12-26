"""Replay pinned public SWE-bench Verified tasks twice in disposable local fixture directories offline.

The CLI executes supplied fixture tests with host permissions only when passed
--trusted-local-fixtures before reading or running the payload. Temporary
directories are not security isolation; never supply untrusted fixtures.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import MappingProxyType

if __package__:
    from . import harbor_manifest
else:
    import harbor_manifest

MAX_REQUEST_BYTES = 256 * 1024
MAX_FILES = 32
MAX_FILE_BYTES = 16 * 1024
MAX_TESTS_BYTES = 16 * 1024
MAX_FIXTURE_TEXT = harbor_manifest.MAX_TEXT
MAX_SEED = 2**32 - 1
MAX_PATH = 128
HIDDEN_TEST = "_harbor_hidden_check.py"
RUN_COUNT = 2
VERIFY_TIMEOUT = 10
FIXTURE_FIELDS = (
    "task_id", "tool_revision", "seed", "image_digest",
    "files", "reference_patch", "baseline_patch", "tests",
)
PATH_SEGMENT = re.compile(r"[A-Za-z0-9._-]+")
TRUSTED_FLAG = "--trusted-local-fixtures"
USAGE = f"usage: harbor_replay.py {TRUSTED_FLAG} < replay-request.json"
TRUSTED_WARNING = (
    f"warning: {TRUSTED_FLAG} executes supplied fixture tests with host permissions "
    "in temporary directories that are not security isolation. Use only trusted "
    "local fixtures; never supply untrusted inputs."
)


class ReplayError(ValueError):
    """A fixed rejection message; fixture values, hidden answers and credentials are never echoed."""


def require(condition, message):
    if not condition:
        raise ReplayError(message)


def require_fields(obj, fields, message):
    require(type(obj) is dict and obj.keys() == set(fields), message)


class Sandbox:
    """The clean workspace and sanitized environment shown to one fixture agent."""

    __slots__ = ("task_id", "variant", "run", "seed", "workspace", "env")

    def __init__(self, task_id, variant, run, seed, workspace, env):
        self.task_id = task_id
        self.variant = variant
        self.run = run
        self.seed = seed
        self.workspace = workspace
        self.env = MappingProxyType(env)


def _text(value, label):
    require(type(value) is str and 0 < len(value) <= MAX_FIXTURE_TEXT
            and value.strip() == value
            and all(32 <= ord(char) < 127 for char in value),
            f"invalid {label}")
    return value


def _valid_path(value):
    if type(value) is not str or not 0 < len(value) <= MAX_PATH:
        return False
    if value.startswith("/") or "\\" in value:
        return False
    return all(part and part not in (".", "..") and PATH_SEGMENT.fullmatch(part)
               for part in value.split("/"))


def _file_map(value, label, allow_empty):
    require(type(value) is dict and (allow_empty or value) and len(value) <= MAX_FILES,
            f"invalid {label}")
    result = {}
    for path, content in value.items():
        require(_valid_path(path) and HIDDEN_TEST not in path.split("/"),
                f"invalid {label}")
        require(type(content) is str and len(content) <= MAX_FILE_BYTES
                and "\x00" not in content, f"invalid {label}")
        result[path] = content
    paths = set(result)
    for path in paths:
        parts = path.split("/")
        for index in range(1, len(parts)):
            require("/".join(parts[:index]) not in paths, f"invalid {label}")
    return result


def _tests(value):
    require(type(value) is str and 0 < len(value) <= MAX_TESTS_BYTES and "\x00" not in value,
            "invalid fixture tests")
    return value


def _fixture(item, task_ids):
    require_fields(item, FIXTURE_FIELDS, "invalid fixture fields")
    task_id = item["task_id"]
    require(type(task_id) is str and task_id in task_ids, "unknown fixture task ID")
    digest = item["image_digest"]
    require(type(digest) is str and harbor_manifest.IMAGE_DIGEST.fullmatch(digest) is not None,
            "invalid fixture image digest")
    seed = item["seed"]
    require(type(seed) is int and 0 <= seed <= MAX_SEED, "invalid fixture seed")
    return {
        "task_id": task_id,
        "tool_revision": _text(item["tool_revision"], "fixture tool revision"),
        "seed": seed,
        "image_digest": digest,
        "files": _file_map(item["files"], "fixture files", False),
        "reference_patch": _file_map(item["reference_patch"], "reference patch", False),
        "baseline_patch": _file_map(item["baseline_patch"], "baseline patch", True),
        "tests": _tests(item["tests"]),
    }


def _fixtures(value, task_ids):
    require(type(value) is list and 1 <= len(value) <= harbor_manifest.MAX_TASKS,
            "invalid replay fixtures")
    by_task = {}
    for item in value:
        fixture = _fixture(item, task_ids)
        require(fixture["task_id"] not in by_task, "duplicate fixture task ID")
        by_task[fixture["task_id"]] = fixture
    require(set(by_task) == set(task_ids), "replay fixtures must cover each task ID")
    return [by_task[task_id] for task_id in task_ids]


def _host_env(value):
    if value is None:
        return {}
    require(type(value) is dict, "invalid host environment")
    result = {}
    for key, item in value.items():
        require(type(key) is str and type(item) is str, "invalid host environment")
        result[key] = item
    return result


def _canaries(fixture, host_env):
    visible = "\n".join(fixture["files"].values())
    values = [fixture["tests"]]
    values.extend(value for value in fixture["reference_patch"].values()
                  if value and value not in visible)
    values.extend(value for value in host_env.values() if len(value) >= 8)
    return tuple(dict.fromkeys(values))


def _sanitized_env(home, temp):
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "TMPDIR": str(temp),
        "LANG": "C",
        "LC_ALL": "C",
    }


def _write_tree(root, mapping):
    root_resolved = root.resolve()
    for relative, content in mapping.items():
        target = root / relative
        current = root
        for part in relative.split("/")[:-1]:
            current = current / part
            require(not current.is_symlink(), "invalid fixture file tree")
        require(not target.is_symlink(), "invalid fixture file tree")
        try:
            resolved = target.resolve()
            require(resolved == root_resolved or root_resolved in resolved.parents,
                    "invalid fixture file path")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except OSError:
            raise ReplayError("invalid fixture file tree") from None


def _assert_isolated(workspace, env, canaries):
    for path in sorted(workspace.rglob("*")):
        require(not path.is_symlink(), "invalid agent workspace")
        if not path.is_file():
            continue
        try:
            text = path.read_bytes().decode("utf-8", "ignore")
        except OSError:
            raise ReplayError("invalid agent workspace") from None
        require(not any(canary in text for canary in canaries),
                "hidden material visible to agent")
    require(not any(canary in value for value in env.values() for canary in canaries),
            "hidden material visible to agent")


def _workspace_hashes(workspace):
    hashes = {}
    for path in sorted(workspace.rglob("*")):
        require(not path.is_symlink(), "invalid agent workspace")
        if path.is_file():
            relative = path.relative_to(workspace).as_posix()
            hashes[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _copy_for_grading(workspace, grading):
    grading.mkdir()
    for path in sorted(workspace.rglob("*")):
        require(not path.is_symlink(), "invalid agent workspace")
        if not path.is_file():
            continue
        target = grading / path.relative_to(workspace)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
        except OSError:
            raise ReplayError("invalid agent workspace") from None


def _grade(grading, tests, home, temp):
    try:
        with (grading / HIDDEN_TEST).open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(tests)
    except OSError:
        raise ReplayError("invalid agent workspace") from None
    runner = (
        "import os, runpy, sys\n"
        "sys.path.insert(0, os.getcwd())\n"
        f"runpy.run_path({HIDDEN_TEST!r}, run_name='__main__')\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", runner],
            cwd=grading, env=_sanitized_env(home, temp), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=VERIFY_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        return "fail"
    except OSError:
        raise ReplayError("grading failed to start") from None
    return "pass" if result.returncode == 0 else "fail"


def _canonical_sha256(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=True).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def _input_record(fixture, frozen):
    return {
        "seed": fixture["seed"],
        "tool_revision": fixture["tool_revision"],
        "image_digest": frozen["image_digests"][fixture["task_id"]],
        "files": {path: hashlib.sha256(content.encode("utf-8")).hexdigest()
                  for path, content in sorted(fixture["files"].items())},
        "reference_patch_sha256": _canonical_sha256(fixture["reference_patch"]),
        "baseline_patch_sha256": _canonical_sha256(fixture["baseline_patch"]),
        "tests_sha256": hashlib.sha256(fixture["tests"].encode("utf-8")).hexdigest(),
    }


def _attempt(fixture, run_number, variant, agent, canaries):
    task_id = fixture["task_id"]
    with tempfile.TemporaryDirectory(prefix="harbor-replay-") as folder:
        root = Path(folder)
        workspace = root / "workspace"
        home = root / "home"
        temp = root / "temp"
        for path in (workspace, home, temp):
            path.mkdir()
        _write_tree(workspace, fixture["files"])
        env = _sanitized_env(home, temp)
        _assert_isolated(workspace, env, canaries)
        sandbox = Sandbox(task_id=task_id, variant=variant, run=run_number,
                          seed=fixture["seed"], workspace=workspace, env=env)
        if agent is None:
            patch = (fixture["reference_patch"] if variant == "reference"
                     else fixture["baseline_patch"])
        else:
            patch = agent(sandbox)
        patch = _file_map(patch, "agent patch", True)
        _assert_isolated(workspace, env, canaries)
        _write_tree(workspace, patch)
        workspace_hashes = _workspace_hashes(workspace)
        grading = root / "grading"
        grade_home = root / "grade_home"
        grade_temp = root / "grade_temp"
        _copy_for_grading(workspace, grading)
        grade_home.mkdir()
        grade_temp.mkdir()
        verdict = _grade(grading, fixture["tests"], grade_home, grade_temp)
        artifact = {
            "run": run_number, "task_id": task_id, "variant": variant,
            "seed": fixture["seed"], "tool_revision": fixture["tool_revision"],
            "verdict": verdict, "workspace": workspace_hashes,
        }
        return verdict, artifact


def run_replay(manifest, fixtures, *, agent=None, host_env=None):
    """Run each fixture twice in fresh disposable directories and verify identical verdicts."""
    frozen = harbor_manifest.validate_manifest(manifest)
    validated = _fixtures(fixtures, frozen["task_ids"])
    harbor_manifest.check_start(
        frozen, {fixture["task_id"]: fixture["image_digest"] for fixture in validated})
    if agent is not None:
        require(callable(agent), "invalid agent")
    host = _host_env(host_env)
    canaries = {fixture["task_id"]: _canaries(fixture, host) for fixture in validated}
    inputs = {
        "manifest_sha256": frozen["manifest_sha256"],
        "release": frozen["release"],
        "selection_rule": frozen["selection_rule"],
        "replay_command": frozen["replay_command"],
        "tasks": {fixture["task_id"]: _input_record(fixture, frozen) for fixture in validated},
    }
    runs = []
    artifacts = []
    for run_number in range(1, RUN_COUNT + 1):
        verdicts = {}
        for fixture in validated:
            task_id = fixture["task_id"]

            def launch(_frozen, _task_id, fixture=fixture, run_number=run_number,
                       task_id=task_id):
                task_verdicts = {}
                for variant in ("reference", "baseline"):
                    verdict, artifact = _attempt(
                        fixture, run_number, variant, agent, canaries[task_id])
                    artifacts.append(artifact)
                    task_verdicts[variant] = verdict
                return task_verdicts

            outcome = harbor_manifest.start_task(
                frozen, task_id, {task_id: fixture["image_digest"]}, launch)
            verdicts[task_id] = {"reference": outcome["reference"],
                                 "baseline": outcome["baseline"]}
        runs.append({"manifest_sha256": frozen["manifest_sha256"], "verdicts": verdicts})
    verified = harbor_manifest.verify_replays(frozen, runs)
    return {
        **verified,
        "release": frozen["release"],
        "selection_rule": frozen["selection_rule"],
        "replay_command": frozen["replay_command"],
        "inputs": inputs,
        "artifacts": artifacts,
        "verification": verified,
        "isolation": {"host_env_forwarded": False, "hidden_material_visible": False},
    }


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate JSON field")
        obj[key] = value
    return obj


def _reject_constant(_value):
    raise ReplayError("non-finite JSON number")


def _parse_request(raw):
    require(len(raw) <= MAX_REQUEST_BYTES, "input exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                             parse_constant=_reject_constant)
    except ReplayError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ReplayError("unreadable or invalid JSON") from None
    require_fields(payload, ("manifest", "fixtures"), "invalid replay request fields")
    return payload


def main():
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(__doc__)
        print(USAGE)
        print(TRUSTED_WARNING)
        return 0
    if args != [TRUSTED_FLAG]:
        if TRUSTED_FLAG not in args:
            print(TRUSTED_WARNING, file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 2
    try:
        payload = _parse_request(sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1))
        result = run_replay(payload["manifest"], payload["fixtures"])
    except (ReplayError, harbor_manifest.ManifestError) as error:
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError):
        print("rejected: unreadable or invalid JSON", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
