"""Preview, install, or start the four development roles in one project."""

import argparse
import json
import os
import re
import stat
import subprocess
from pathlib import Path

from development_agents import REVIEW_DIFF, RUN_TEST, _paths, build_agents


_SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
_EXCLUDED_PART = re.compile(
    r"(?:^|[._-])(?:tests?|specs?|configs?|settings|conftest|setup|fixtures|mocks)(?:$|[._-])",
    re.IGNORECASE,
)


def _source_path(name):
    try:
        # Validate directory components as well as the whole path.
        _paths([name])
        for part in name.split("/"):
            _paths([part])
            if _EXCLUDED_PART.search(part):
                return False
    except ValueError:
        return False
    return True


def _source_stat(project, name, children):
    try:
        parts = name.split("/")
        for i, part in enumerate(parts):
            if project not in children:
                names = children[project] = {}
                for child in project.iterdir():
                    names.setdefault(child.name.casefold(), []).append(child.name)
            matches = children[project].get(part.casefold(), [])
            if len(matches) > 1:
                raise ValueError(f"working tree path collision: {name!r}")
            if matches != [part]:
                return None
            project /= part
            info = project.lstat()
            if i < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                return None
        return info
    except (FileNotFoundError, NotADirectoryError):
        return None


def offered_sources(project, directories):
    children = {}
    directory_keys = {directory.lower() for directory in _paths(directories)}
    for directory in directories:
        if any(p.as_posix().lower() in directory_keys for p in Path(directory).parents):
            raise ValueError(f"overlapping source directories: {directory!r}")
        info = _source_stat(project, directory, children) if _source_path(directory) else None
        if info is None or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"expected an eligible, unlinked source directory: {directory!r}")

    # Use only the local index, with no pathspecs or inherited Git overrides.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files", "--stage", "-z", "--"],
        cwd=project, env=env, capture_output=True,
    )
    if result.returncode:
        raise ValueError("could not list tracked source files with git ls-files")

    entries = {}
    spellings = {}
    prefixes = tuple(directory.lower() + "/" for directory in directories)
    for record in result.stdout.split(b"\0")[:-1]:
        metadata, name = record.split(b"\t", 1)
        name = os.fsdecode(name)
        if not (name.lower() + "/").startswith(prefixes):
            continue
        entries.setdefault(name.lower(), []).append((metadata.split(), name))
        for part in Path(name).parents:
            spelling = part.as_posix()
            spellings.setdefault(spelling.lower(), set()).add(spelling)

    offered = []
    for directory in directories:
        count = len(offered)
        for key, matches in entries.items():
            if not key.startswith(directory.lower() + "/"):
                continue
            for (mode, _, stage), name in matches:
                if not name.startswith(directory + "/") or not _source_path(name):
                    continue
                if Path(name).suffix.lower() not in _SOURCE_SUFFIXES:
                    continue
                if len(matches) != 1 or any(
                    len(spellings[p.as_posix().lower()]) != 1 for p in Path(name).parents
                ):
                    raise ValueError(f"tracked source path collision: {name!r}")
                if mode not in (b"100644", b"100755") or stage != b"0":
                    continue
                info = _source_stat(project, name, children)
                if info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    offered.append(name)
        if len(offered) == count:
            raise ValueError(f"no eligible tracked source files in {directory!r}")
    return sorted(_paths(offered))


def _offer_snapshot(project, offered):
    children = {}
    identities = {}
    for name in offered:
        path = Path(name)
        for part in (*reversed(path.parents), path):
            if part == Path(".") or part.as_posix() in identities:
                continue
            info = _source_stat(project, part.as_posix(), children)
            leaf = part == path
            if info is None or (leaf and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)) or (
                not leaf and not stat.S_ISDIR(info.st_mode)
            ):
                raise ValueError(f"offered source path changed: {name!r}")
            identities[part.as_posix()] = (
                [info.st_dev, info.st_ino, info.st_ctime_ns] if leaf else [info.st_dev, info.st_ino]
            )
    return (json.dumps(identities, sort_keys=True) + "\n").encode()


def adaptive_brief(developer_files, editable_tests, checks):
    owners = {}
    for path in _paths(developer_files):
        owners[path] = "stack-developer"
    for path in _paths(editable_tests):
        if path in owners:
            raise ValueError(f"overlapping developer and editable test path: {path!r}")
        owners[path] = "stack-tester"
    approved_checks = list(checks)
    if not all(isinstance(check, str) and check.strip() for check in approved_checks):
        raise ValueError("expected approved check commands")
    return {
        "owners": owners,
        "checks": approved_checks,
        "fields": ["objective", "paths", "decisions", "evidence", "prerequisites", "expected_result"],
    }


def _render_outputs(project, assignment, *, interactive=False, removing=False, gateway_alias="auto", offered=(), direct=False, adaptive=False):
    if direct and adaptive:
        raise ValueError("adaptive delivery cannot be combined with direct delivery")
    if offered and not interactive:
        raise ValueError("source offers require interactive mode")
    if direct and offered:
        raise ValueError("direct delivery does not support source directory offers")
    if not isinstance(assignment, dict) or set(assignment) != {
        "developer_files",
        "test_files",
        "checks",
    }:
        raise ValueError("expected developer_files, test_files and checks")
    assigned = _paths(assignment["developer_files"])
    assigned_set = set(assigned)
    pending = [path for path in offered if path not in assigned_set]
    # Keep initial assignments distinct from paths that need a new decision.
    agents = build_agents(**{**assignment, "developer_files": assigned + pending})
    if any(REVIEW_DIFF + path in assignment["checks"] for path in offered):
        raise ValueError("shell checks cannot target offered source files")
    if pending:
        base_agents = build_agents(**{**assignment, "developer_files": assigned})
        agents["stack-orchestrator"]["system"] = base_agents["stack-orchestrator"]["system"]
        agents["stack-orchestrator"]["description"] = base_agents["stack-orchestrator"]["description"]
    pending_set = set(pending)
    if not isinstance(gateway_alias, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", gateway_alias):
        raise ValueError("expected a single local gateway alias")
    for agent in agents.values():
        agent["model"] = "local-gateway/" + gateway_alias
    if direct:
        if not assigned:
            raise ValueError("direct delivery requires an assigned developer path")
        developer = agents["stack-developer"]
        system = developer["system"].replace("Role: stack-developer.", "Role: stack-delivery.", 1)
        system += (
            " Start from the user's request. Stop after a denial and ask the user how to proceed."
            " Respect corrections and cancellation. Never publish changes."
            " Do not delegate work or launch subagents."
            " Assigned developer files: " + ", ".join(assigned)
            + ". Assigned test files are read-only: never edit them."
            " Checks and shell commands are not permitted for stack-delivery: do not run commands or checks."
            " Request only the exact paths in the current task."
        )
        if interactive:
            system += (
                " Interactive approval mode: reads of assigned developer and test files are"
                " preapproved; each edit of an assigned developer file requires the user's approval"
                " before you edit it. Ask the user to choose Allow once, not Always allow. After a"
                " rejection, stop and report it; do not retry or use another tool or role to access"
                " the file."
            )
        else:
            system += (
                " Non-interactive assignment mode: reads of assigned developer and test files are"
                " preapproved; edits are preapproved only for assigned developer files, and assigned"
                " test files remain read-only. Do not request interactive approval for them. After a"
                " rejection, stop and report it; do not retry or use another tool or role to access"
                " the file."
            )
        agents["stack-delivery"] = {
            "mode": "primary",
            "system": system,
            "description": system,
            "steps": developer["steps"],
            "permissions": [dict(rule) for rule in developer["permissions"]],
        }
    if interactive:
        for name, agent in agents.items():
            if name in ("stack-orchestrator", "stack-tester"):
                agent["permissions"] = [
                    rule for rule in agent["permissions"]
                    if not (rule["action"] == "read" and rule["resource"] in pending_set)
                ]
            for rule in agent["permissions"]:
                if rule["effect"] == "allow" and (
                    rule["action"] in ("edit", "shell")
                    or (rule["action"] == "read" and rule["resource"] in pending_set)
                ):
                    rule["effect"] = "ask"
            if name == "stack-orchestrator":
                agent["system"] += (
                    " Start from the user's request. Coordinate implementation, testing and independent review."
                    " Stop after a denial and ask the user how to proceed. Respect corrections and cancellation."
                    " Never publish changes. Assigned developer files: " + ", ".join(assigned)
                    + ". Test files: " + ", ".join(assignment["test_files"])
                    + ". Checks: " + ", ".join(assignment["checks"])
                )
            if pending and name == "stack-orchestrator":
                agent["system"] += (
                    " Offered source files (not assigned): " + ", ".join(pending)
                    + ". If an offered file is needed, tell the user the exact path and why, then wait"
                    " for a follow-up in this session explicitly adding that path. Do not read it or delegate"
                    " work on it before then. Include the newly assigned exact path in the delegated task."
                )
            if pending:
                agent["system"] += (
                    " An updated assignment is not permission approval. Request only the exact paths in"
                    " the current task. Wait for the user's decision on each requested read or edit of an"
                    " offered file. After a rejection, stop and report it; do not retry or use another"
                    " tool or role to access the file. Ask the user to choose Allow once, not Always allow."
                )
    if adaptive:
        orchestrator = agents["stack-orchestrator"]
        developer = agents["stack-developer"]
        cells = [("orchestrator", orchestrator["permissions"]), ("developer", developer["permissions"])]
        permissions = [
            dict(rule) for source, rules in cells for rule in rules
            if source == "orchestrator" or rule["action"] == "edit"
            or (rule["action"] == "read" and rule["resource"] in pending_set)
        ]
        developer_paths = ", ".join(assigned) or "(none)"
        test_paths = ", ".join(assignment["test_files"]) or "(none)"
        executable_tests = [path for path in assignment["test_files"] if RUN_TEST + path in assignment["checks"]]
        editable_tests = [path for path in assignment["test_files"] if path not in executable_tests]
        editable_paths = ", ".join(editable_tests) or "(none)"
        executable_paths = ", ".join(executable_tests) or "(none)"
        checks = ", ".join(assignment["checks"]) or "(none)"
        pending_paths = ", ".join(pending) or "(none)"
        approval = (
            "assigned reads preapproved, prompt before edits, offered reads and approved checks prompt;"
            " stack-auto has no shell permission, interactive shell grants are prompt-gated,"
            " and checks are unavailable to stack-auto"
            if interactive else
            "preapproved: assigned reads and developer edits are preapproved; test files are"
            " read-only for stack-auto; no shell permissions are granted to stack-auto"
        )
        system = (
            "Role: stack-auto. Routine single source edits stay direct: read, edit, and read-back,"
            " then finish without a planner or subagent; never delegate routine single-file fixes."
            " For implicit scope, discover via only necessary assigned reads; if scope is unclear,"
            " ask before writing. For test changes or independent deliverables, coordinate: stay"
            " read-only and make no parent edits."
            " As the read-only parent, launch a fresh native subagent for each assignment with"
            " actual role IDs: stack-developer owns only the assigned developer WRITE paths,"
            " stack-tester owns only the editable test WRITE paths (reviewer reads of assigned"
            " test paths and approved checks are permitted, but executable approved check scripts"
            " are read-only for stack-tester), and stack-reviewer handles independently requested"
            " review with no write paths."
            " Use JSON only for the delegated prompt, not the user response."
            " Send each fresh subagent a compact JSON prompt using all contract fields; include"
            " only paths owned by it, and use [] for missing evidence or other missing values."
            " Launch independent source and test children concurrently in one response; do not wait"
            " for source implementation before assigning test edits. Never overlap conflicting"
            " paths, wait for successful evidence before dependent checks, and report blockers or"
            " unavailable checks. Never dispatch unapproved checks, grant permissions, or retry"
            " after denial. Do not re-dispatch or resume a role for an already-successful edit of"
            " the same paths and objective merely because a prerequisite or dependency completed;"
            " only continue that work with a fresh user turn, changed objective, expected result, or new evidence."
            " Once both the developer and tester paths have completed successfully, inspect the"
            " readback and evidence, report the result, and stop; do not make duplicate subagent"
            " calls for verification. Changed outcomes and legitimate additional approved checks"
            " remain permitted."
            " Preserve approvals, report blockers, and ask about unresolved decisions."
            " Interactive mode: ask the user to choose Allow once, not Always allow."
            " Assigned developer paths (editable): " + developer_paths + "."
            " Assigned test paths (read-only): " + test_paths + "."
            " Editable test paths for stack-tester (excluding executable scripts): " + editable_paths + "."
            " Executable test scripts (read-only for stack-tester): " + executable_paths + "."
            " Available approved checks: " + checks + " (unavailable to stack-auto without a"
            " shell grant; delegate approved checks to stack-tester only)."
            " Pending offered paths (not approved): " + pending_paths + "."
            " Approval state: " + approval + "."
        )
        if pending:
            system += (
                " Pending offered paths need explicit user approval before reading or delegating;"
                " tell the user the exact path and why, then wait for a follow-up in this session"
                " explicitly adding that path. Do not read or delegate work on pending paths before"
                " then. An updated assignment is not permission approval; request only exact paths"
                " in the current task, wait for each user decision, and after a rejection stop and"
                " report it without retrying or using another tool or role to access the file."
            )
        system += " Assignment contract: " + json.dumps(
            adaptive_brief(assigned, editable_tests, assignment["checks"]), separators=(",", ":")
        )
        agents["stack-auto"] = {
            "mode": "primary",
            "system": system,
            "description": system,
            "steps": 12,
            "permissions": permissions,
        }
    configuration = {"agents": agents}
    if direct:
        configuration["default_agent"] = "stack-delivery"
    elif adaptive:
        configuration["default_agent"] = "stack-auto"
    else:
        configuration["default_agent"] = "stack-orchestrator"
    content = json.dumps(configuration, indent=2) + "\n"
    legacy = None
    if not direct and not adaptive:
        legacy = json.dumps({"agents": agents}, indent=2) + "\n"
    # Removal checks the exact generated config below. It never uses assigned
    # paths, which may have been deleted or replaced since installation.
    if removing:
        return content, legacy
    for name in assigned + pending + assignment["test_files"]:
        path = project
        for part in name.split("/"):
            path /= part
            if path.is_symlink():
                raise ValueError(f"linked assignment: {name}")
        if RUN_TEST + name in assignment["checks"] and not path.is_file():
            raise ValueError(f"expected an existing approved script: {name}")
        if path.exists() and (not path.is_file() or path.stat().st_nlink > 1):
            raise ValueError(f"expected a single regular file: {name}")
    return content, legacy


def render(project, assignment, *, interactive=False, removing=False, gateway_alias="auto", offered=(), direct=False, adaptive=False):
    return _render_outputs(
        project, assignment, interactive=interactive, removing=removing,
        gateway_alias=gateway_alias, offered=offered, direct=direct, adaptive=adaptive,
    )[0]


def _direct_scope_report(assignment, interactive):
    developer_mode = "prompt before each edit" if interactive else "preapproved"
    return "\n".join([
        "Effective scope:",
        "  Default agent: stack-delivery",
        "  Model: inherited from the client session (stack-delivery has no fixed model)",
        "  Read access: preapproved for assigned developer and test files",
        "  Editable developer files (" + developer_mode + "): "
        + (", ".join(assignment["developer_files"]) or "(none)"),
        "  Test files (read-only): " + (", ".join(assignment["test_files"]) or "(none)"),
        "  Commands and checks: not permitted for stack-delivery",
        "  No delegation: stack-delivery has no subagent permissions",
    ])


def _adaptive_scope_report(assignment, interactive, pending=()):
    developer_mode = "prompt before each edit" if interactive else "preapproved"
    executable_tests = [path for path in assignment["test_files"] if RUN_TEST + path in assignment["checks"]]
    editable_tests = [path for path in assignment["test_files"] if path not in executable_tests]
    return "\n".join([
        "Effective scope:",
        "  Default agent: stack-auto",
        "  Model: inherited from the client session (stack-auto has no fixed model)",
        "  Assigned developer files (" + developer_mode + "): "
        + (", ".join(assignment["developer_files"]) or "(none)"),
        "  Assigned test files: " + (", ".join(assignment["test_files"]) or "(none)"),
        "  Editable test paths for stack-tester (excluding executable scripts): "
        + (", ".join(editable_tests) or "(none)"),
        "  Executable test scripts (read-only for stack-tester): "
        + (", ".join(executable_tests) or "(none)"),
        "  Available approved checks: " + (", ".join(assignment["checks"]) or "(none)"),
        "  Pending offered paths (not approved): " + (", ".join(pending) or "(none)"),
        "  Approval state: " + (
            "assigned reads preapproved, prompt before edits, offered reads and approved checks prompt"
            if interactive else "preapproved edits and checks; read-only test files"
        ),
        "  Commands and checks for stack-auto: not permitted",
        "  Delegation: fresh native stack-developer, stack-tester and stack-reviewer subagents",
    ])


def install(project, assignment, action, *, interactive=False, gateway_alias="auto", offer_source_dirs=(), direct=False, adaptive=False):
    if direct and adaptive:
        raise ValueError("--adaptive cannot be combined with --direct")
    if direct and action == "start":
        raise ValueError("--direct is only supported for preview, install and remove")
    if adaptive and action == "start":
        raise ValueError("--adaptive is only supported for preview, install and remove")
    if direct and offer_source_dirs:
        raise ValueError("direct delivery does not support source directory offers")
    if project.is_symlink() or not project.is_dir():
        raise ValueError("expected an existing project directory")
    folder = project / ".opencode"
    if folder.is_symlink():
        raise ValueError("refusing linked .opencode directory")
    target = folder / "opencode.json"
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("refusing linked or non-file settings")
    if offer_source_dirs and not interactive:
        raise ValueError("source directory offers require interactive mode")
    snapshot = folder / "development-source-offers.json"
    if snapshot.is_symlink() or (snapshot.exists() and not snapshot.is_file()):
        raise ValueError("refusing linked or non-file source offer snapshot")
    try:
        offered = offered_sources(project, list(offer_source_dirs)) if offer_source_dirs else ()
    except ValueError as exc:
        if action == "start":
            raise ValueError(f"installed source offers changed; refusing to start: {exc}") from exc
        raise
    content, legacy = _render_outputs(
        project, assignment, interactive=interactive, removing=action == "remove",
        gateway_alias=gateway_alias, offered=offered, direct=direct, adaptive=adaptive,
    )
    generated = content.encode()
    legacy_generated = legacy.encode() if legacy is not None else None
    assigned = set(assignment["developer_files"])
    pending = [path for path in offered if path not in assigned]
    if action == "remove":
        existing = target.read_bytes()
        if existing != generated and existing != legacy_generated:
            raise ValueError("settings differ from the generated roles, leaving them untouched")
        if snapshot.exists() and (not pending or snapshot.read_bytes() != _offer_snapshot(project, pending)):
            raise ValueError("source offer snapshot differs; leaving settings untouched")
        target.unlink()
        if pending:
            snapshot.unlink(missing_ok=True)
        return f"Removed {target}"
    if action == "preview":
        return content
    for path in (
        folder / "opencode.jsonc",
        folder / "agents",
        project / "opencode.json",
        project / "opencode.jsonc",
    ):
        if path.exists() or path.is_symlink():
            raise ValueError(f"review existing project configuration before installing: {path}")
    identities = _offer_snapshot(project, pending) if pending else None
    if target.exists():
        existing = target.read_bytes()
        if existing != generated and existing != legacy_generated:
            raise ValueError("installed settings differ from the requested scope; leaving them untouched")
        if (snapshot.read_bytes() if snapshot.exists() else None) != identities:
            raise ValueError("installed source offers changed or lack a snapshot; refusing to use them")
        if action == "start":
            return None
        if direct:
            return "Already installed\n" + _direct_scope_report(assignment, interactive)
        if adaptive:
            return "Already installed\n" + _adaptive_scope_report(assignment, interactive, pending)
        return "Already installed"
    if action == "start":
        raise ValueError("install the project roles before starting")
    if snapshot.exists():
        raise ValueError("existing source offer snapshot preserved")
    folder.mkdir(mode=0o700, exist_ok=True)
    # Write the snapshot first so an interrupted install cannot leave usable
    # settings without the identities needed by the checked launch.
    if identities is not None:
        with snapshot.open("xb") as stream:
            stream.write(identities)
    with target.open("x", encoding="utf-8") as stream:
        stream.write(content)
    result = f"Installed {target}"
    if direct:
        result += "\n" + _direct_scope_report(assignment, interactive)
    elif adaptive:
        result += "\n" + _adaptive_scope_report(assignment, interactive, pending)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "install", "remove", "start"))
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--assignment", type=Path, help="Preapproved JSON assignment")
    parser.add_argument("--prompt", help="Initial user message for start")
    parser.add_argument("--gateway-alias", default="auto", help="Existing LiteLLM alias for all project roles")
    parser.add_argument("--edit", action="append", default=[], help="Prompt before editing this developer file")
    parser.add_argument("--test", action="append", default=[], help="Assign a test path in interactive mode")
    parser.add_argument("--check", action="append", default=[],
                        help="Check to prompt for, e.g. 'python3 -I -B tests/check.py'")
    parser.add_argument("--offer-source-dir", action="append", default=[],
                        help="Prompt before reading or editing eligible tracked files in this directory (repeatable)")
    parser.add_argument("--direct", action="store_true",
                        help="Install a primary stack-delivery role as the project default agent")
    parser.add_argument("--adaptive", action="store_true",
                        help="Install a stack-auto project entry (inherits the client model) for preview, install and remove")
    args = parser.parse_args()
    interactive = bool(args.edit or args.test or args.check or args.offer_source_dir)
    if args.prompt is not None and args.action != "start":
        parser.error("--prompt requires start")
    if args.direct and args.action == "start":
        parser.error("--direct is only supported for preview, install and remove")
    if args.adaptive and args.direct:
        parser.error("--adaptive cannot be combined with --direct")
    if args.adaptive and args.action == "start":
        parser.error("--adaptive is only supported for preview, install and remove")
    if args.direct and args.offer_source_dir:
        parser.error("--direct cannot be combined with --offer-source-dir")
    if interactive == bool(args.assignment):
        parser.error("choose interactive file flags or --assignment")
    try:
        assignment = (dict(developer_files=args.edit, test_files=args.test, checks=args.check)
                      if interactive else json.loads(args.assignment.read_text()))
        result = install(args.project, assignment, args.action, interactive=interactive,
                         gateway_alias=args.gateway_alias, offer_source_dirs=args.offer_source_dir,
                         direct=args.direct, adaptive=args.adaptive)
        if args.action == "start":
            command = ["opencode", "mini", "--standalone", "--agent", "stack-orchestrator"]
            if args.prompt is not None:
                command.extend(["--prompt", args.prompt])
            os.chdir(args.project)
            os.execvp(command[0], command)
        print(result)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
