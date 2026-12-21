"""Preview or install the four development roles in one project."""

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


def render(project, assignment, *, interactive=False, removing=False, gateway_alias="auto", offered=()):
    if not isinstance(assignment, dict) or set(assignment) != {
        "developer_files",
        "test_files",
        "checks",
    }:
        raise ValueError("expected developer_files, test_files and checks")
    if offered:
        if any(REVIEW_DIFF + path in assignment["checks"] for path in offered):
            raise ValueError("shell checks cannot target offered source files")
        assignment = {**assignment, "developer_files": assignment["developer_files"] + list(offered)}
    agents = build_agents(**assignment)
    offered = set(offered)
    if not isinstance(gateway_alias, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", gateway_alias):
        raise ValueError("expected a single local gateway alias")
    for agent in agents.values():
        agent["model"] = "local-gateway/" + gateway_alias
    if interactive:
        for name, agent in agents.items():
            for rule in agent["permissions"]:
                if rule["effect"] == "allow" and (
                    rule["action"] in ("edit", "shell")
                    or (rule["action"] == "read" and rule["resource"] in offered)
                ):
                    rule["effect"] = "ask"
            if name == "stack-orchestrator":
                agent["system"] += (
                    " Start from the user's request. Coordinate implementation, testing and independent review."
                    " Stop after a denial and ask the user how to proceed. Respect corrections and cancellation."
                    " Never publish changes. Assigned developer files: " + ", ".join(assignment["developer_files"])
                    + ". Test files: " + ", ".join(assignment["test_files"])
                    + ". Checks: " + ", ".join(assignment["checks"])
                )
    content = json.dumps({"agents": agents}, indent=2) + "\n"
    # Removal checks the exact generated config below. It never uses assigned
    # paths, which may have been deleted or replaced since installation.
    if removing:
        return content
    for name in assignment["developer_files"] + assignment["test_files"]:
        path = project
        for part in name.split("/"):
            path /= part
            if path.is_symlink():
                raise ValueError(f"linked assignment: {name}")
        if RUN_TEST + name in assignment["checks"] and not path.is_file():
            raise ValueError(f"expected an existing approved script: {name}")
        if path.exists() and (not path.is_file() or path.stat().st_nlink > 1):
            raise ValueError(f"expected a single regular file: {name}")
    return content


def install(project, assignment, action, *, interactive=False, gateway_alias="auto", offer_source_dirs=()):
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
    offered = offered_sources(project, list(offer_source_dirs)) if offer_source_dirs else ()
    content = render(project, assignment, interactive=interactive, removing=action == "remove",
                     gateway_alias=gateway_alias, offered=offered)
    if action == "remove":
        if target.read_bytes() != content.encode():
            raise ValueError("settings differ from the generated roles, leaving them untouched")
        target.unlink()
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
    if target.exists():
        if target.read_bytes() == content.encode():
            return "Already installed"
        raise ValueError("existing .opencode/opencode.json preserved")
    folder.mkdir(mode=0o700, exist_ok=True)
    with target.open("x", encoding="utf-8") as stream:
        stream.write(content)
    return f"Installed {target}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "install", "remove"))
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--assignment", type=Path, help="Preapproved JSON assignment")
    parser.add_argument("--gateway-alias", default="auto", help="Existing LiteLLM alias for all project roles")
    parser.add_argument("--edit", action="append", default=[], help="Prompt before editing this developer file")
    parser.add_argument("--test", action="append", default=[], help="Assign a test path in interactive mode")
    parser.add_argument("--check", action="append", default=[],
                        help="Check to prompt for, e.g. 'python3 -I -B tests/check.py'")
    parser.add_argument("--offer-source-dir", action="append", default=[],
                        help="Prompt before reading or editing eligible tracked files in this directory (repeatable)")
    args = parser.parse_args()
    interactive = bool(args.edit or args.test or args.check or args.offer_source_dir)
    if interactive == bool(args.assignment):
        parser.error("choose interactive file flags or --assignment")
    try:
        assignment = (dict(developer_files=args.edit, test_files=args.test, checks=args.check)
                      if interactive else json.loads(args.assignment.read_text()))
        print(install(args.project, assignment, args.action, interactive=interactive,
                      gateway_alias=args.gateway_alias, offer_source_dirs=args.offer_source_dir))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
