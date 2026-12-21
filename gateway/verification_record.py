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


def record(root, environ, *, hosted=False):
    env = dict(environ)
    hosted_env = {name: env.pop(name, "") for name in HOSTED_SETTINGS}
    env.update(LITELLM_LOCAL_MODEL_COST_MAP="True", LITELLM_LOG="CRITICAL")
    versions = dict.fromkeys(("python", "litellm", "node", "opencode", "engram"))
    tree = {}
    stages = {}
    first_failure = None
    test_python = None

    def command(args, *, capture=False, extra=None):
        return subprocess.run(
            args, cwd=root, env={**env, **(extra or {})}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10 if capture else None,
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
        if len(ids) != 2 or not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", item) for item in ids):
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

    def offline():
        nonlocal test_python
        home = Path(env.get("HOME") or Path.home())
        test_python = env.get("OPENCODE_STACK_TEST_PYTHON") or next((
            path for path in (".venv/bin/python", home / ".config/rex/gateway/runtime/litellm-venv/bin/python")
            if executable(root, env, path)
        ), "python3")
        test_python = executable(root, env, test_python)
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
        node = executable(root, env, "node")
        if not node:
            return unavailable("node")
        version("node", [node, "--version"])
        env["OPENCODE_STACK_TEST_PYTHON"] = test_python
        return finished(command(["./test.sh"]))

    def cli():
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
        return finished(command([test_python, "-B", "gateway/opencode/cli_regressions.py"]))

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
    for name, check in (("offline", offline), ("cli_concurrent", cli), ("live_engram_strands", live),
                        ("hosted", hosted_probe)):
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hosted", action="store_true", help="authorize the potentially billable hosted probe")
    args = parser.parse_args()
    report = record(ROOT, os.environ, hosted=args.hosted)
    print(json.dumps(report, indent=2))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
