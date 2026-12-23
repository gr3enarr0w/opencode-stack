"""Generate narrowly scoped development agents for OpenCode."""

import re

# Assignment input stays separate from the exact command granted to the shell.
REVIEW_DIFF = "git diff --no-ext-diff --no-textconv HEAD -- "
RUN_TEST = "python3 -I -B "
_CLEAN_ENV = "/usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C"
_GIT_COMMAND = f"{_CLEAN_ENV} GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null /usr/bin/"
REVIEW_DIFF_COMMAND = _GIT_COMMAND + REVIEW_DIFF
RUN_TEST_COMMAND = f"{_CLEAN_ENV} /usr/bin/{RUN_TEST}"
DIFF_CHECK_COMMANDS = {
    check: _GIT_COMMAND + check for check in ("git diff --check", "git diff --cached --check")
}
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
    all_files = developer_files + test_files
    review = {REVIEW_DIFF + path: REVIEW_DIFF_COMMAND + path for path in all_files}
    tests = {RUN_TEST + path: RUN_TEST_COMMAND + path for path in test_files if path.endswith(".py")}
    tester_checks = {**DIFF_CHECK_COMMANDS, **tests}
    permitted = tester_checks.keys() | review.keys()
    if (
        not isinstance(checks, list)
        or any(not isinstance(c, str) or c not in permitted for c in checks)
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
        if commands:
            system += " Use only these approved commands verbatim: " + ", ".join(commands)
        if any(c.startswith(REVIEW_DIFF_COMMAND) for c in commands):
            system += " Read assigned new files directly. An empty diff omits untracked files. Report missing HEAD or unavailable comparisons."
        return {
            "mode": mode,
            "model": "local-gateway/auto",
            "system": system,
            "description": system,
            "steps": 12,
            "permissions": permissions,
        }

    reviewer_commands = [review[c] for c in checks if c in review]
    tester_commands = [tester_checks[c] for c in checks if c in tester_checks]
    # A script granted execution must not also be editable by the tester.
    editable_tests = [path for path in test_files if RUN_TEST + path not in checks]
    return {
        "stack-orchestrator": agent(
            "primary",
            (
                "Role: stack-orchestrator. Delegate only to assigned roles. Scope each"
                " independently verifiable native child assignment with a compact brief:"
                " objective, parent/assignment IDs, settled constraints, file and tool scope,"
                " dependencies, relevant evidence, and acceptance criteria. Keep prompts concise."
                " Use direct delivery for routine work. Omit sessionID on fresh assignments."
                + (f" stack-developer may write only assigned edit paths subject to approval: {', '.join(developer_files)}."
                   if developer_files else " stack-developer has no writable paths.")
                + (f" stack-tester may write only assigned edit paths subject to approval: {', '.join(editable_tests)}."
                   if editable_tests else " stack-tester has no writable paths.")
                + " stack-reviewer has no writable paths. Delegate writes only within the"
                " matching role's writable paths; do not request changes outside those paths,"
                " and stop on permission denial rather than retrying or widening grants."
                " Replan only for changed evidence or unresolved decisions: delegate the question"
                " to read-only review, use the original worker sessionID for a scoped follow-up"
                " after consultation, preserve settled decisions, and reconsider only the open"
                " question on changed constraints. Return decisions to the delivery owner and"
                " require verified acceptance. Wait for results; distinguish pending work, stale"
                " or duplicate results, and blocked from failed outcomes. Make no automatic"
                " repeats; never claim completion from dispatch alone. Report evidence."
            ),
            reads=all_files,
            delegates=("stack-developer", "stack-reviewer", "stack-tester"),
        ),
        "stack-developer": agent(
            "subagent",
            (
                "Role: stack-developer. Implement only the assigned changes as the delivery"
                " owner. Read existing files before editing. Stay within the brief's file and"
                " tool scope; report exact paths, settled constraints, blockers, unavailable"
                " tools and unverified work, and require verified acceptance."
            ),
            reads=all_files,
            edits=developer_files,
        ),
        "stack-reviewer": agent(
            "subagent",
            (
                "Role: stack-reviewer. Independently inspect the supplied diff and assigned"
                " files in read-only review. Answer the delegated question with defects,"
                " reproductions, evidence and gaps without editing, and return decisions to the"
                " delivery owner."
            ),
            reads=all_files,
            commands=reviewer_commands,
        ),
        "stack-tester": agent(
            "subagent",
            (
                "Role: stack-tester. Maintain assigned tests and run only approved checks."
                " Report actual outcomes, skipped checks and acceptance evidence, distinguishing"
                " blocked from failed results; make no automatic repeats."
            ),
            reads=all_files,
            edits=editable_tests,
            commands=tester_commands,
        ),
    }
