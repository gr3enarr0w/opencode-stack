"""Generate narrowly scoped development agents for OpenCode."""

import re

_CHECKS = frozenset({"git diff --check", "git diff --cached --check"})
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*\Z")
_PROTECTED = frozenset({"agents.md", "opencode.json", "opencode.jsonc", "package.json", "tsconfig.json"})


def _paths(value):
    if not isinstance(value, list):
        raise ValueError("file assignments must be lists")
    for path in value:
        if (
            not isinstance(path, str)
            or not path
            or any(not _COMPONENT.fullmatch(part) or part.startswith(".") for part in path.split("/"))
        ):
            raise ValueError(f"invalid workspace path: {path!r}")
        if (
            any(part.lower() in {"config", "configs", "node_modules"} for part in path.split("/"))
            or path.split("/")[-1].lower() in _PROTECTED
            or path.lower().endswith((".toml", ".yaml", ".yml", ".ini", ".env"))
        ):
            raise ValueError(f"configuration path forbidden: {path!r}")
    if len({p.lower() for p in value}) != len(value):
        raise ValueError("duplicate file assignment")
    return value


def build_agents(developer_files, test_files, checks):
    developer_files = _paths(developer_files)
    test_files = _paths(test_files)
    if {p.lower() for p in developer_files} & {p.lower() for p in test_files}:
        raise ValueError("file assignments overlap")
    if (
        not isinstance(checks, list)
        or any(not isinstance(c, str) or c not in _CHECKS for c in checks)
        or len(set(checks)) != len(checks)
    ):
        raise ValueError("checks must be distinct approved commands")

    def agent(mode, system, reads=(), edits=(), commands=(), delegates=()):
        permissions = [{"action": "*", "resource": "*", "effect": "deny"}]
        for action, resources in (
            ("read", reads),
            ("edit", edits),
            ("shell", commands),
            ("subagent", delegates),
        ):
            permissions.extend(
                {"action": action, "resource": resource, "effect": "allow"} for resource in resources
            )
        return {
            "mode": mode,
            "model": "local-gateway/auto",
            "system": system,
            "description": system,
            "steps": 12,
            "permissions": permissions,
        }

    all_files = developer_files + test_files
    return {
        "stack-orchestrator": agent(
            "primary",
            "Delegate only to assigned roles. Provide scoped tasks. Wait for results, distinguish pending, failed and verified work, and report evidence. Never claim completion from dispatch alone.",
            reads=all_files,
            delegates=("stack-developer", "stack-reviewer", "stack-tester"),
        ),
        "stack-developer": agent(
            "subagent",
            "Implement only the assigned changes. Read existing files before editing. Report exact paths, unavailable tools and any unverified work.",
            reads=all_files,
            edits=developer_files,
        ),
        "stack-reviewer": agent(
            "subagent",
            "Independently inspect the supplied diff and assigned files. Report defects, reproductions and gaps without editing.",
            reads=all_files,
        ),
        "stack-tester": agent(
            "subagent",
            "Maintain assigned tests and run only approved checks. Report actual outcomes, failures and skipped checks.",
            reads=all_files,
            edits=test_files,
            commands=checks,
        ),
    }
