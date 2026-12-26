"""Record the comprehensive verification stages without retaining child output."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

ROOT = Path(__file__).resolve().parent.parent
LITELLM = "1.113.4"
HOSTED_SETTINGS = ("OPENCODE_TEST_GATEWAY", "OPENCODE_TEST_MODEL", "OPENCODE_TEST_KEY")
SELECT_BINARY = "from gateway.opencode.cli_regressions import default_binary; print(default_binary() or '')"
LITELLM_VERSION = """from importlib.metadata import PackageNotFoundError, version
try:
    print(version('litellm'))
except PackageNotFoundError:
    raise SystemExit(3)
"""
SUITE_MODES = ("interactive",) * 4 + ("mini", "mini-stream")
FRAME_FIELDS = ("started_ms", "elapsed_ms", "reads", "eof", "raw_bytes", "stripped_bytes",
                "raw_hits", "stripped_hits", "prior_summaries", "later_summaries", "rows", "columns", "turn")
MINI_READ_TAIL = 8
PTY_READ_SIZE = 65536
GIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
VERSION = re.compile(
    r"(?:(?:Python|opencode|engram)(?: version)?\s+)?v?(\d{1,6}(?:\.\d{1,6}){1,3}"
    r"(?:(?:a|b|rc|\.post|\.dev|-alpha\.?|-beta\.?|-rc\.?)\d{1,6})?)",
    re.IGNORECASE | re.ASCII,
)


def executable(root, env, name):
    if not name:
        return None
    name = os.fspath(name)
    candidates = [name] if "/" in name else [
        Path(folder) / name for folder in env.get("PATH", os.defpath).split(os.pathsep)
    ]
    for candidate in candidates:
        path = root / candidate
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def outcome(status, *, code=None, reason=None, missing=()):
    return {"status": status, "exit_code": code, "reason": reason, "missing": list(missing)}


def unavailable(*names):
    return outcome("missing_dependency", missing=names)


def finished(result, reason="command_failed"):
    if result.returncode:
        return outcome("failed", code=result.returncode, reason=reason)
    return outcome("passed", code=0)


def zero(value):
    return type(value) is int and value == 0


def session_evidence_gap(sessions):
    indexes = set()
    if not isinstance(sessions, list) or len(sessions) != len(SUITE_MODES):
        return "incomplete_session_evidence"
    for session in sessions:
        index = session.get("session") if isinstance(session, dict) else None
        if (type(index) is not int or not 1 <= index <= len(SUITE_MODES)
                or index in indexes or session.get("mode") != SUITE_MODES[index - 1]):
            return "incomplete_session_evidence"
        indexes.add(index)
    if not all(zero(s.get("exit_code")) and s.get("visible_turns_verified") is True
               and s.get("missing_reply") is False and s.get("missing_summary") is False for s in sessions):
        return "session_not_verified"
    return None


def valid_read_tail(tail, frame):
    if not isinstance(tail, list) or len(tail) != min(frame["reads"], MINI_READ_TAIL):
        return False
    previous_ms = 0
    total_bytes = 0
    for entry in tail:
        if not isinstance(entry, list) or len(entry) != 2 or any(type(v) is not int for v in entry):
            return False
        elapsed_ms, size = entry
        if not previous_ms <= elapsed_ms <= frame["elapsed_ms"] or not 0 < size <= PTY_READ_SIZE:
            return False
        previous_ms = elapsed_ms
        total_bytes += size
    if frame["reads"] <= MINI_READ_TAIL:
        return total_bytes == frame["raw_bytes"]
    return total_bytes < frame["raw_bytes"]


def overlap_runs(output):
    """Project diagnose_mini JSON lines onto fixed, public evidence fields."""
    suites = {}
    for line in output.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (isinstance(row, dict) and row.get("group") == "overlap-suites"
                and type(row.get("suite")) is int):
            suites.setdefault(row["suite"], []).append(row)

    runs = []
    for number in (1, 2):
        rows = suites.get(number, [])
        if len(rows) != 1:
            reason = "duplicate_suite_evidence" if rows else "missing_suite_evidence"
            runs.append(dict(outcome("failed", reason=reason), suite=number, sessions=[], elapsed_ms=None))
            continue
        row = rows[0]
        sessions = []
        reported = row.get("sessions")
        if not isinstance(reported, list):
            reported = []
        for session in reported:
            if not isinstance(session, dict):
                continue
            index = session.get("session")
            if type(index) is not int or not 1 <= index <= len(SUITE_MODES):
                continue
            mode = SUITE_MODES[index - 1]
            if session.get("mode") != mode:
                continue
            code = session.get("exit")
            frame = session.get("frame")
            if isinstance(frame, dict) and all(type(frame.get(k)) is int for k in FRAME_FIELDS):
                selected = {k: frame[k] for k in FRAME_FIELDS}
                tail = frame.get("read_tail")
                if valid_read_tail(tail, selected):
                    selected["read_tail"] = [[entry[0], entry[1]] for entry in tail]
                if selected["turn"] in (1, 2) and type(frame.get("screen_reply_seen")) is bool:
                    selected["screen_reply_seen"] = frame["screen_reply_seen"]
                frame = selected
            else:
                frame = None
            sessions.append({
                "session": index, "mode": mode, "exit_code": code if type(code) is int else None,
                **{field: session.get(field) is True for field in (
                    "visible_turns_verified", "missing_reply", "missing_summary", "received", "committed",
                )},
                "frame": frame,
            })
        code = row.get("exit")
        worker_timeout = row.get("worker_timeout") is True
        if code in ("timeout", "launch-error"):
            result = outcome("failed", reason="suite_timeout" if code == "timeout" else "suite_launch_failed")
        elif type(code) is not int:
            result = outcome("failed", reason="missing_suite_exit")
        elif code or worker_timeout:
            result = outcome("failed", code=code, reason="worker_timeout" if worker_timeout else "suite_failed")
        else:
            gap = ("incomplete_session_evidence" if len(sessions) != len(reported)
                   else session_evidence_gap(sessions))
            result = outcome("failed", code=code, reason=gap) if gap else outcome("passed", code=0)
        elapsed = row.get("elapsed_s")
        runs.append(dict(result, suite=number, sessions=sessions, elapsed_ms=(
            round(elapsed * 1000) if type(elapsed) in (int, float) and 0 <= elapsed <= 3600 else None
        )))
    return runs


def record(root, environ, *, hosted=False, overlap_suites=False):
    if hosted and overlap_suites:
        raise ValueError("overlap suites are local only")
    env = dict(environ)
    hosted_env = {name: env.pop(name, "") for name in HOSTED_SETTINGS}
    env.update(LITELLM_LOCAL_MODEL_COST_MAP="True", LITELLM_LOG="CRITICAL")
    versions = dict.fromkeys(("python", "litellm", "node", "opencode", "engram"))
    tree = {}
    stages = {}
    first_failure = None
    test_python = None

    def command(args, *, capture=False, extra=None, timeout=10):
        return subprocess.run(
            args, cwd=root, env={**env, **(extra or {})}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=timeout if capture else None,
        )

    def public(value):
        return not any(secret and secret in value for secret in hosted_env.values())

    def version(name, args):
        try:
            result = command(args, capture=True)
        except (OSError, subprocess.TimeoutExpired):
            return
        match = VERSION.fullmatch(result.stdout.decode("ascii", "replace").strip())
        if result.returncode == 0 and match and public(match[1]):
            versions[name] = match[1]

    def snapshot(label):
        git = executable(root, env, "git")
        if not git:
            return unavailable("git")
        identity = command([git, "rev-parse", "HEAD", "HEAD^{tree}"], capture=True)
        if identity.returncode:
            return finished(identity, "git_identity_failed")
        ids = identity.stdout.decode("ascii", "replace").splitlines()
        if len(ids) != 2 or not all(GIT_ID.fullmatch(item) for item in ids):
            return outcome("failed", reason="invalid_git_identity")
        status = command([git, "status", "--porcelain=v1", "--untracked-files=normal",
                          "--ignore-submodules=none"], capture=True)
        if status.returncode:
            return finished(status, "git_status_failed")
        tree[label] = {
            "head": ids[0] if public(ids[0]) else None,
            "head_tree": ids[1] if public(ids[1]) else None,
            "dirty": bool(status.stdout),
        }
        if label == "after" and tree["before"] != tree["after"]:
            return outcome("failed", reason="tree_state_changed")
        return outcome("passed", code=0)

    def python_prerequisite():
        nonlocal test_python
        home = Path(env.get("HOME") or Path.home())
        selected = env.get("OPENCODE_STACK_TEST_PYTHON") or next((
            path for path in (".venv/bin/python", home / ".config/rex/gateway/runtime/litellm-venv/bin/python")
            if executable(root, env, path)
        ), "python3")
        test_python = executable(root, env, selected)
        if not test_python:
            return unavailable("test_python")
        version("python", [test_python, "--version"])
        result = command([test_python, "-B", "-c", LITELLM_VERSION], capture=True)
        if result.returncode == 3:
            return unavailable("pinned_litellm")
        if result.returncode:
            return finished(result, "litellm_version_probe_failed")
        installed = result.stdout.decode("ascii", "replace").strip()
        if VERSION.fullmatch(installed) and public(installed):
            versions["litellm"] = installed
        if installed != LITELLM:
            return unavailable("pinned_litellm")
        return None

    def offline():
        problem = python_prerequisite()
        if problem:
            return problem
        node = executable(root, env, "node")
        if not node:
            return unavailable("node")
        version("node", [node, "--version"])
        env["OPENCODE_STACK_TEST_PYTHON"] = test_python
        return finished(command(["./test.sh"]))

    def cli(*, overlap=False):
        result = command([test_python, "-B", "-c", SELECT_BINARY], capture=True)
        if result.returncode:
            return finished(result, "opencode_selection_failed")
        selected = os.fsdecode(result.stdout).removesuffix("\n")
        binary = executable(root, env, root / selected) if selected else None
        missing = []
        if not binary:
            missing.append("opencode")
        if not (root / "gateway/provider_profiles.py").is_file():
            missing.append("provider_profile_generator")
        if missing:
            return unavailable(*missing)
        env["OPENCODE_TEST_BINARY"] = binary
        version("opencode", [binary, "--version"])
        if not overlap:
            return finished(command([test_python, "-B", "gateway/opencode/cli_regressions.py"]))

        result = command([
            test_python, "-B", "gateway/opencode/diagnose_mini.py", "--overlap-suites", "--binary", binary,
        ], capture=True, timeout=None)  # The diagnostic owns its suite deadlines and process-group cleanup.
        runs = overlap_runs(result.stdout)
        failed = next((run["suite"] for run in runs if run["status"] != "passed"), None)
        if result.returncode:
            status = finished(result, "overlap_command_failed")
        elif failed is not None:
            status = outcome("failed", code=0, reason="overlap_evidence_failed")
        else:
            status = outcome("passed", code=0)
        return dict(status, runs=runs, first_failed_suite=failed)

    def overlap_check():
        problem = python_prerequisite()
        return problem if problem else cli(overlap=True)

    def live():
        home = Path(env.get("HOME") or Path.home())
        selected = env.get("ENGRAM_TEST_BINARY")
        engram = executable(root, env, selected or "engram")
        if not selected and not engram:
            engram = executable(root, env, home / ".local/bin/engram")
        if not engram:
            return unavailable("engram")
        env["ENGRAM_TEST_BINARY"] = engram
        version("engram", [engram, "--version"])
        return finished(command([test_python, "-B", "gateway/opencode/test_engram_form_integration.py"]))

    def hosted_probe():
        missing = [name for name, value in hosted_env.items() if not value.strip()]
        if missing:
            return unavailable(*missing)
        return finished(command([
            test_python, "-B", "gateway/opencode/hosted_probe.py",
            "--endpoint", hosted_env["OPENCODE_TEST_GATEWAY"],
            "--model", hosted_env["OPENCODE_TEST_MODEL"],
            "--key-env", "OPENCODE_TEST_KEY", "--binary", env["OPENCODE_TEST_BINARY"],
        ], extra={"OPENCODE_TEST_KEY": hosted_env["OPENCODE_TEST_KEY"]}))

    def stage(name, check=None, *, skip=None):
        nonlocal first_failure
        started = time.monotonic()
        try:
            result = outcome("skipped", reason=skip) if skip else check()
        except FileNotFoundError:
            result = unavailable("stage_executable")
        except subprocess.TimeoutExpired:
            result = outcome("failed", reason="metadata_timeout")
        except (OSError, ValueError):
            result = outcome("failed", reason="command_launch_failed")
        except KeyboardInterrupt:
            result = outcome("failed", code=130, reason="interrupted")
        stages[name] = {**result, "elapsed_ms": round((time.monotonic() - started) * 1000)}
        if first_failure is None and result["status"] in ("failed", "missing_dependency"):
            first_failure = name

    stage("tree", lambda: snapshot("before"))
    checks = (("cli_overlap", overlap_check), ("hosted", hosted_probe)) if overlap_suites else (
        ("offline", offline), ("cli_concurrent", cli), ("live_engram_strands", live), ("hosted", hosted_probe),
    )
    for name, check in checks:
        skip = "not_requested" if name == "hosted" and not hosted else None
        stage(name, check, skip=skip or ("blocked_by_earlier_stage" if first_failure else None))
    stage("tree_check", lambda: snapshot("after"), skip=None if "before" in tree else "no_baseline")

    code = 0
    if first_failure:
        failed = stages[first_failure]
        code = failed["exit_code"] or (2 if failed["status"] == "missing_dependency" else 1)
        if code < 0:
            code = 128 - code
    return {
        "schema_version": 1, "hosted_requested": hosted, "tree": tree, "versions": versions,
        "live_requirement": {"strands_model": "strands-decider:2b-nvfp4"},
        "stages": stages, "first_failure": first_failure, "exit_code": code,
    }


def check_overlap_record(report):
    """Check saved diagnostic evidence, not its provenance or release readiness."""
    def mapping(value):
        return value if isinstance(value, dict) else {}

    def passed(stage):
        return mapping(stage).get("status") == "passed" and zero(stage.get("exit_code"))

    schema = mapping(report).get("schema_version")
    if type(schema) is not int or schema != 1:
        raise ValueError("unsupported verification record schema")

    gaps = []
    stages = mapping(report.get("stages"))
    if not (zero(report.get("exit_code")) and "first_failure" in report and report["first_failure"] is None):
        gaps.append("record_not_passed")
    if not all(passed(stages.get(name)) for name in ("tree", "tree_check")):
        gaps.append("tree_check_not_passed")
    tree = mapping(report.get("tree"))
    before, after = (mapping(tree.get(label)) for label in ("before", "after"))
    identities = [tuple(snapshot.get(key) for key in ("head", "head_tree")) for snapshot in (before, after)]
    if not all(isinstance(value, str) and GIT_ID.fullmatch(value) for ids in identities for value in ids):
        gaps.append("tree_identity_unrecorded")
    if any(snapshot.get("dirty") is True for snapshot in (before, after)):
        gaps.append("tree_dirty")
    if any(type(snapshot.get("dirty")) is not bool for snapshot in (before, after)):
        gaps.append("tree_dirty_state_unrecorded")
    if "tree_identity_unrecorded" not in gaps and identities[0] != identities[1]:
        gaps.append("tree_identity_changed")

    version = mapping(report.get("versions")).get("opencode")
    match = VERSION.fullmatch(version) if isinstance(version, str) else None
    if not match or match[1] != version:
        gaps.append("opencode_version_unrecorded")

    overlap = mapping(stages.get("cli_overlap"))
    runs = overlap.get("runs")
    if not (passed(overlap) and "first_failed_suite" in overlap and overlap["first_failed_suite"] is None
            and isinstance(runs, list) and len(runs) == 2
            and all(passed(run) and type(run.get("suite")) is int
                    and session_evidence_gap(run.get("sessions")) is None for run in runs)
            and {run["suite"] for run in runs} == {1, 2}):
        gaps.append("overlap_suites_not_verified")

    return {
        "schema_version": 1,
        "scope": "diagnostic_cli_overlap",
        "gaps": gaps,
        "not_established": [
            "full_suite_live_overlap", "hosted_provider", "intermittent_failure_cause", "release_signoff",
        ],
        "exit_code": int(bool(gaps)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--hosted", action="store_true", help="authorize the potentially billable hosted probe")
    mode.add_argument("--overlap-suites", action="store_true",
                      help="record only two isolated native CLI suites running in parallel")
    mode.add_argument("--check-overlap-record", type=Path, metavar="FILE",
                      help="report gaps in a saved diagnostic overlap record without running any suites")
    args = parser.parse_args()
    if args.check_overlap_record is not None:
        try:
            with args.check_overlap_record.open(encoding="utf-8") as source:
                report = check_overlap_record(json.load(source))
        except (OSError, ValueError, RecursionError):
            parser.error("expected a readable schema-version 1 verification record")
    else:
        report = record(ROOT, os.environ, hosted=args.hosted, overlap_suites=args.overlap_suites)
    print(json.dumps(report, indent=2))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
