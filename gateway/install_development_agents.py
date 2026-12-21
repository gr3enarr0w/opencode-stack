"""Preview or install the four development roles in one project."""

import argparse
import json
from pathlib import Path

from development_agents import RUN_TEST, build_agents


def render(project, assignment, *, interactive=False, removing=False):
    if not isinstance(assignment, dict) or set(assignment) != {
        "developer_files",
        "test_files",
        "checks",
    }:
        raise ValueError("expected developer_files, test_files and checks")
    agents = build_agents(**assignment)
    if interactive:
        for name, agent in agents.items():
            for rule in agent["permissions"]:
                if rule["action"] in ("edit", "shell") and rule["effect"] == "allow":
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


def install(project, assignment, action, *, interactive=False):
    if project.is_symlink() or not project.is_dir():
        raise ValueError("expected an existing project directory")
    folder = project / ".opencode"
    if folder.is_symlink():
        raise ValueError("refusing linked .opencode directory")
    target = folder / "opencode.json"
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("refusing linked or non-file settings")
    content = render(project, assignment, interactive=interactive, removing=action == "remove")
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
    parser.add_argument("--edit", action="append", default=[], help="Prompt before editing this developer file")
    parser.add_argument("--test", action="append", default=[], help="Assign a test path in interactive mode")
    parser.add_argument("--check", action="append", default=[], help="Prompt before running this approved check")
    args = parser.parse_args()
    interactive = bool(args.edit or args.test or args.check)
    if interactive == bool(args.assignment):
        parser.error("choose interactive file flags or --assignment")
    try:
        assignment = (dict(developer_files=args.edit, test_files=args.test, checks=args.check)
                      if interactive else json.loads(args.assignment.read_text()))
        print(install(args.project, assignment, args.action, interactive=interactive))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
