#!/usr/bin/env python3
"""Small stack CLI entrypoint for attached interactive OpenCode TUI sessions.

The entrypoint forwards the caller's arguments and explicit agent or model
choices to the real OpenCode executable. Only when both standard input and
standard output are attached terminals and no subcommand is requested does it:

* print the read-only ordinary Auto permission scope and ask for an explicit
  terminal choice when ``auto_scope.py`` verifies ordinary ``build`` or
  ``orchestrator`` + ``local-gateway/auto`` settings with complete configured
  rules, an Auto lead, and Auto general/explore workers;
* export a non-secret runtime marker used by the local-routing plugin to honor
  an explicit ``keep-native`` choice in the standalone serve process; and
* add ``--standalone`` unless the caller already supplied it, keeping the
  session off any shared OpenCode service daemon.

Headless commands, explicit subcommands, non-terminal invocations, help and
version invocations are forwarded unchanged with the marker removed. Explicit
agent or model flags skip the terminal offer. The marker never grants or
changes permissions; project configuration cannot supply it.
"""

import os
from pathlib import Path
import re
import stat
import sys

try:
    import auto_scope
except ImportError:
    auto_scope = None

INTERACTIVE_SCOPE_MARKER = "OPENCODE_STACK_INTERACTIVE_SCOPE"
INTERACTIVE_SCOPE_MARKER_VALUE = "standalone"
INTERACTIVE_SCOPE_NATIVE_VALUE = "standalone-native"
BINARY_ENV = "OPENCODE_STACK_OPENCODE_BINARY"
TEST_BINARY_ENV = "OPENCODE_TEST_BINARY"
SCOPE_DECISION_USE = "use"
SCOPE_DECISION_KEEP_NATIVE = "keep-native"

_VALUE_FLAGS = frozenset({
    "--prompt", "-p", "--model", "-m", "--agent", "--title", "--session", "-s",
    "--config", "--log-level", "--port", "--hostname", "--variant", "--cwd",
    "--directory", "--format",
})
_NO_OP_FLAGS = frozenset({"--help", "-h", "--version", "-v"})
_EXPLICIT_CHOICE_FLAGS = frozenset({"--agent", "-a", "--model", "-m"})
_CREDENTIALS = re.compile(
    r"\b(?:bearer\s+\S+"
    r"|(?:api[_ -]?key|password|secret|access[_ -]?token|refresh[_ -]?token)\s*[:=]\s*\S+"
    r"|\b(?:sk-(?:proj-)?|sk-ant-|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{8,})",
    re.IGNORECASE,
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def _is_tui_invocation(args):
    """Return whether args request the root TUI rather than a subcommand."""
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return False
        if token.startswith("-"):
            name = token.split("=", 1)[0]
            if name in _NO_OP_FLAGS:
                return False
            if name in _VALUE_FLAGS:
                index += 1 if "=" in token else 2
                continue
            index += 1
            continue
        return False
    return True


def _has_explicit_agent_or_model(args):
    """Return whether args explicitly request an agent or model."""
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return False
        if token.startswith("-"):
            name, separator, _ = token.partition("=")
            if name in _EXPLICIT_CHOICE_FLAGS:
                return True
            if name in _VALUE_FLAGS and not separator:
                index += 2
                continue
        index += 1
    return False


def _project_directory(args, base=None):
    """Return the project directory requested by the invocation, or cwd."""
    root = Path.cwd() if base is None else Path(base)
    selected = None
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            break
        if token.startswith("-"):
            name, separator, value = token.partition("=")
            if name in ("--directory", "--cwd"):
                if separator:
                    selected = value
                elif index + 1 < len(args):
                    index += 1
                    selected = args[index]
            elif name in _VALUE_FLAGS and not separator:
                index += 1
        index += 1
    if selected is None:
        return root
    candidate = Path(selected)
    return candidate if candidate.is_absolute() else root / candidate


def _existing_directory(path):
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _safe_display(value, limit=200):
    if not isinstance(value, str):
        return "(unavailable)"
    cleaned = _CONTROL.sub(" ", value).strip()
    if not cleaned:
        return "(empty)"
    if len(cleaned) > limit:
        cleaned = cleaned[:limit]
    if _CREDENTIALS.search(cleaned):
        return "[credential omitted]"
    return cleaned


def _valid_scope_report(report):
    if not isinstance(report, dict):
        return False
    if report.get("mode") != "auto-scope-preflight":
        return False
    if report.get("read_only") is not True:
        return False
    if report.get("prompts") is not False or report.get("permissions_changed") is not False:
        return False
    if report.get("project_configuration") != "enabled":
        return False
    if report.get("configured_permissions_complete") is not True:
        return False
    ordinary = report.get("ordinary_auto")
    if not isinstance(ordinary, dict):
        return False
    if (ordinary.get("agent") not in ("build", "orchestrator")
            or ordinary.get("model") != "local-gateway/auto"):
        return False
    if ordinary.get("status") != "verified":
        return False
    if "model" in report and report.get("model") != "local-gateway/auto":
        return False
    if report.get("lead_model") not in (None, "local-gateway/auto"):
        return False
    if report.get("adviser_model") == "unknown":
        return False
    workers = report.get("workers")
    if workers is not None:
        if not isinstance(workers, dict):
            return False
        for name in ("general", "explore"):
            worker = workers.get(name)
            if (not isinstance(worker, dict)
                    or worker.get("model") != "local-gateway/auto"
                    or worker.get("status") != "matches"):
                return False
    rules = report.get("configured_permissions")
    unknown = report.get("unknown")
    if not isinstance(rules, list) or not isinstance(unknown, list):
        return False
    if not all(isinstance(item, str) for item in unknown):
        return False
    for rule in rules:
        if not isinstance(rule, dict):
            return False
        for field in ("source", "scope", "action", "resource", "effect", "meaning"):
            if not isinstance(rule.get(field), str):
                return False
    return True


def scope_report_for_offer(args, env, *, attached, base=None):
    """Return a verified read-only scope report when a terminal offer is safe."""
    if not attached or not _is_tui_invocation(args):
        return None
    if _has_explicit_agent_or_model(args) or auto_scope is None:
        return None
    project = _project_directory(args, base)
    if not _existing_directory(project):
        return None
    try:
        report = auto_scope.inspect(project, env)
    except Exception:
        return None
    if not _valid_scope_report(report):
        return None
    return report


def format_scope_offer(report):
    """Render only sanitized, redacted fields from a verified scope report."""
    rules = report["configured_permissions"]
    unknown = report["unknown"]
    agent = _safe_display(report["ordinary_auto"]["agent"], 80)
    lines = [
        "Auto scoped workflow and configured permissions",
        f"Agent: {agent}; model: local-gateway/auto",
        "This read-only offer does not grant, change, or widen permissions.",
        "Configured permission rules reported by OpenCode "
        "(pending or saved rules; not a complete effective list):",
    ]
    if rules:
        for rule in rules:
            action = _safe_display(rule["action"], 80)
            resource = _safe_display(rule["resource"], 120)
            effect = _safe_display(rule["effect"], 32)
            meaning = _safe_display(rule["meaning"], 120)
            scope = _safe_display(rule["scope"], 80)
            source = _safe_display(rule["source"], 80)
            lines.append(
                f"- {effect} {action} {resource} ({meaning}) [{scope}; {source}]"
            )
    else:
        lines.append("- No configured permission rules were reported.")
    lines.append("Unknown or not evaluated (explicitly reported by the read-only preflight):")
    if unknown:
        for item in unknown:
            lines.append(f"- {_safe_display(item, 240)}")
    else:
        lines.append("- No additional unknowns were reported.")
    lines.append(
        "Configured deny rules are configuration denials, not runtime user denials; "
        "configured ask rules require your decision at runtime and may be denied."
    )
    lines.append(
        "Routine tasks can stay direct within existing permissions; coordinated tasks "
        "may use native general workers only when tools and permissions allow. Missing "
        "scope must be requested explicitly; a denial stops access to that resource."
    )
    lines.append(
        'Type "use" to keep the scoped Auto workflow, or "keep-native" to leave '
        "native behavior active for this session. Neither choice changes settings "
        "or permissions."
    )
    return "\n".join(lines)


def present_scope_choice(report, input_stream, output_stream):
    """Show the terminal offer and return an explicit use/keep-native choice."""
    try:
        output_stream.write(format_scope_offer(report) + "\n")
        output_stream.write('Choice ("use" or "keep-native"): ')
        output_stream.flush()
    except (OSError, ValueError):
        return None
    while True:
        try:
            line = input_stream.readline()
        except (OSError, ValueError, KeyboardInterrupt):
            return None
        if not line:
            return None
        choice = line.strip().lower()
        if choice == SCOPE_DECISION_USE:
            return SCOPE_DECISION_USE
        if choice == SCOPE_DECISION_KEEP_NATIVE:
            return SCOPE_DECISION_KEEP_NATIVE
        try:
            output_stream.write('\nPlease type "use" or "keep-native": ')
            output_stream.flush()
        except (OSError, ValueError):
            return None


def build_invocation(args, *, attached, env, scope_decision=None):
    """Return forwarded args and child environment for the given invocation."""
    forwarded = list(args)
    child_env = dict(env)
    if attached and _is_tui_invocation(forwarded):
        if scope_decision == SCOPE_DECISION_KEEP_NATIVE:
            child_env[INTERACTIVE_SCOPE_MARKER] = INTERACTIVE_SCOPE_NATIVE_VALUE
        else:
            child_env[INTERACTIVE_SCOPE_MARKER] = INTERACTIVE_SCOPE_MARKER_VALUE
        if "--standalone" not in forwarded:
            forwarded.insert(0, "--standalone")
    else:
        child_env.pop(INTERACTIVE_SCOPE_MARKER, None)
    return forwarded, child_env


def _same_file(first, second):
    try:
        return os.path.samefile(first, second)
    except OSError:
        try:
            return Path(first).resolve() == Path(second).resolve()
        except OSError:
            return False


def _executable(candidate, script_path):
    try:
        return (Path(candidate).is_file()
                and os.access(candidate, os.X_OK)
                and not _same_file(candidate, script_path))
    except OSError:
        return False


def resolve_binary(env, script_path=Path(__file__)):
    """Find the real OpenCode executable without recursing into this file."""
    override = env.get(BINARY_ENV)
    if override:
        if not _executable(override, script_path):
            raise ValueError(
                f"{BINARY_ENV} must name an executable OpenCode binary other than this entrypoint"
            )
        return override
    test_override = env.get(TEST_BINARY_ENV)
    if test_override and _executable(test_override, script_path):
        return test_override
    home = env.get("HOME")
    if home:
        managed = (Path(home) / ".config/rex/gateway/runtime/opencode/"
                   "node_modules/.bin/opencode")
        if _executable(managed, script_path):
            return str(managed)
    for directory in env.get("PATH", "").split(os.pathsep):
        candidate = Path(directory or ".") / "opencode"
        if _executable(candidate, script_path):
            return str(candidate)
    raise ValueError(
        "could not find the real OpenCode binary; add it to PATH or set "
        + BINARY_ENV
    )


_SCOPED_CREDENTIAL_ENV = re.compile(
    r"(?:^|_)(?:KEY|KEYS|TOKEN|TOKENS|SECRET|PASSWORD|PASSWD|PASS|"
    r"CREDENTIAL|CREDENTIALS|AUTH|COOKIE|SESSION|MASTER|APIKEY)(?:_|$)",
    re.IGNORECASE,
)


_RETAINED_CREDENTIAL_ENV = (
    "OPENCODE_GATEWAY_KEY",
    "OPENCODE_ORCHESTRATOR_KEY",
)


def gateway_environment(environment):
    """Strip unrelated credential names while retaining non-secret values.

    Filtering applies even when no gateway key is configured.  A present but
    blank gateway key is rejected, and blank optional credentials are dropped.
    """
    key = "OPENCODE_GATEWAY_KEY"
    if key in environment:
        value = environment[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError("empty local gateway key")
    retained = {
        name for name in _RETAINED_CREDENTIAL_ENV
        if isinstance(environment.get(name), str) and environment[name].strip()
    }
    return {name: value for name, value in environment.items()
            if name in retained or not _SCOPED_CREDENTIAL_ENV.search(name)}


def main(argv=None, env=None, stdin=None, stdout=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "protected-export":
        # The managed gateway installation keeps the exporter next to this
        # directory. It operates locally and does not require OpenCode to run.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import transcript_export
        return transcript_export.main(args[1:])
    environment = dict(os.environ if env is None else env)
    input_stream = sys.stdin if stdin is None else stdin
    output_stream = sys.stdout if stdout is None else stdout
    attached = bool(
        getattr(input_stream, "isatty", lambda: False)()
        and getattr(output_stream, "isatty", lambda: False)()
    )
    try:
        binary = resolve_binary(environment)
    except (OSError, ValueError) as exc:
        print(f"opencode-stack: {exc}", file=sys.stderr)
        return 127
    try:
        environment = gateway_environment(environment)
    except ValueError:
        print("opencode-stack: empty local gateway key", file=sys.stderr)
        return 1
    decision = None
    if attached:
        report = scope_report_for_offer(args, environment, attached=attached)
        if report is not None:
            decision = present_scope_choice(report, input_stream, output_stream)
    forwarded, environment = build_invocation(
        args, attached=attached, env=environment, scope_decision=decision,
    )
    try:
        os.execvpe(binary, [binary, *forwarded], environment)
    except OSError as exc:
        print(f"opencode-stack: could not start OpenCode: {exc.strerror}", file=sys.stderr)
        return 127
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
