#!/usr/bin/env python3
"""Small stack CLI entrypoint for attached interactive OpenCode TUI sessions.

The default TUI and headless run use a managed sandbox and a scoped relay.
A leading --native opens the TUI with the trusted global profile and a
private server. A leading --trust-project enables native project discovery
for one TUI launch. Attached sessions can also show the Auto scope offer:

* print the read-only ordinary Auto permission scope and ask for an explicit
  terminal choice when ``auto_scope.py`` verifies ordinary ``build`` or
  ``orchestrator`` + ``local-gateway/auto`` settings with complete configured
  rules, an Auto lead, and Auto general/explore workers;
* export a non-secret runtime marker used by the local-routing plugin to honor
  an explicit ``keep-native`` choice in the standalone serve process; and
* add ``--standalone`` unless the caller already supplied it, keeping the
  session off any shared OpenCode service daemon.

The explicit --protected-inplace-fixture --state-dir PATH -- ARGS mode runs only
in private disposable temporary project and state directories; it is not an
installation approval or production managed-session authorization. It uses
minimal isolated state and no network; the preflight cannot detect arbitrary
secret content or prevent concurrent same-user worktree mutation.

Help and version invocations are forwarded unchanged with the marker removed.
Explicit agent or model flags skip the terminal offer. The marker never grants or
changes permissions; project configuration cannot supply it.
"""

import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile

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
TRUST_PROJECT = "--trust-project"
NATIVE_TUI = "--native"
PROJECT_CONFIG_SWITCH = "OPENCODE_DISABLE_PROJECT_CONFIG"
_CONFIG_OVERRIDES = ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT")
_NATIVE_SUBCOMMANDS = frozenset({
    "upgrade", "update", "uninstall", "acp", "api", "debug", "auth", "mcp",
    "plugin", "models", "stats", "mini", "run", "session", "service", "reload",
    "machine", "pair", "serve", "attach", "web",
})

_VALUE_FLAGS = frozenset({
    "--prompt", "-p", "--model", "-m", "--agent", "--title", "--session", "-s",
    "--config", "--log-level", "--port", "--hostname", "--variant", "--cwd",
    "--directory", "--format", "--file", "-f", "--server", "--completions",
})
_NO_OP_FLAGS = frozenset({"--help", "-h", "--version", "-v", "--completions"})
_EXPLICIT_CHOICE_FLAGS = frozenset({"--agent", "-a", "--model", "-m"})
_CREDENTIALS = re.compile(
    r"\b(?:bearer\s+\S+"
    r"|(?:api[_ -]?key|password|secret|access[_ -]?token|refresh[_ -]?token)\s*[:=]\s*\S+"
    r"|\b(?:sk-(?:proj-)?|sk-ant-|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{8,})",
    re.IGNORECASE,
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def _arguments(args):
    """Yield option names and their values, or positional arguments."""
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            yield from ((None, item) for item in tokens)
            return
        if not token.startswith("-"):
            yield None, token
            continue
        name, separator, value = token.partition("=")
        if not separator:
            value = next(tokens, None) if name in _VALUE_FLAGS else None
        yield name, value


def _is_tui_invocation(args):
    """Return whether args request the root TUI rather than a subcommand."""
    for option, value in _arguments(args):
        if option in _NO_OP_FLAGS:
            return False
        if option is None:
            return value not in _NATIVE_SUBCOMMANDS
    return True


def _has_explicit_agent_or_model(args):
    """Return whether args explicitly request an agent or model."""
    return any(option in _EXPLICIT_CHOICE_FLAGS for option, _ in _arguments(args))


def _project_directory(args, base=None):
    """Return the project directory requested by the invocation, or cwd."""
    root = Path.cwd() if base is None else Path(base)
    inputs = [value for option, value in _arguments(args)
              if value is not None and option in (None, "--cwd", "--directory")]
    if not inputs:
        return root
    candidate = Path(inputs[-1])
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


def build_invocation(args, *, attached, env, scope_decision=None, trust_project=False):
    """Return forwarded args and child environment for the given invocation."""
    forwarded = list(args)
    child_env = dict(env)
    tui = _is_tui_invocation(forwarded)
    if tui:
        if not any(option == "--standalone" for option, _ in _arguments(forwarded)):
            forwarded.insert(0, "--standalone")
        if not trust_project:
            for name in _CONFIG_OVERRIDES:
                child_env.pop(name, None)
            child_env[PROJECT_CONFIG_SWITCH] = "1"
    if attached and tui:
        if scope_decision == SCOPE_DECISION_KEEP_NATIVE:
            child_env[INTERACTIVE_SCOPE_MARKER] = INTERACTIVE_SCOPE_NATIVE_VALUE
        else:
            child_env[INTERACTIVE_SCOPE_MARKER] = INTERACTIVE_SCOPE_MARKER_VALUE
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


def _global_profile_outside_worktree(args, environment):
    """Reject a project-owned path presented as a trusted global profile."""
    try:
        project = _project_directory(args).resolve()
        worktree = next((directory for directory in (project, *project.parents)
                         if (directory / ".git").exists()), None)
        if worktree is None:
            return True
        home = Path(environment["HOME"]) if environment.get("HOME") else Path.home()
        config_home = Path(environment.get("XDG_CONFIG_HOME") or home / ".config")
        profile = config_home / "opencode"
        candidates = (profile, profile / "opencode.json", profile / "opencode.jsonc",
                      profile / "config.json")
        return not any(path.resolve().is_relative_to(worktree) for path in candidates)
    except (OSError, RuntimeError, ValueError):
        return False


def _project_config_control_available(binary, env):
    """Check that this binary keeps the global source and drops a project source."""
    try:
        binary = str(Path(binary).absolute())
        with tempfile.TemporaryDirectory(prefix="opencode-project-trust-", dir="/tmp") as temporary:
            root = Path(temporary).resolve()
            project = root / "project"
            project.mkdir()
            global_config = root / "config/opencode/opencode.json"
            global_config.parent.mkdir(parents=True)
            project_config = project / "opencode.json"
            for source in (global_config, project_config):
                source.write_text("{}", encoding="utf-8")
            probe_env = {
                "PATH": env.get("PATH") or os.defpath,
                "HOME": str(root / "home"),
                "XDG_CONFIG_HOME": str(root / "config"),
                "XDG_DATA_HOME": str(root / "data"),
                "XDG_STATE_HOME": str(root / "state"),
                "XDG_CACHE_HOME": str(root / "cache"),
                "TMPDIR": str(root),
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                "OPENCODE_DISABLE_MODELS_FETCH": "true",
                "OPENCODE_DISABLE_AUTOUPDATE": "1",
            }

            subprocess.run(
                ["git", "init", "-q"], cwd=project,
                env={"HOME": probe_env["HOME"], "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1"},
                capture_output=True, check=True, timeout=5,
            )

            def sources(disable):
                result = subprocess.run(
                    [binary, "--standalone", "debug", "config"], cwd=project,
                    env={**probe_env, PROJECT_CONFIG_SWITCH: disable},
                    capture_output=True, check=True, timeout=5,
                )
                sources = json.loads(result.stdout)
                if not isinstance(sources, list):
                    return set()
                return {entry["path"] for entry in sources
                        if isinstance(entry, dict) and isinstance(entry.get("path"), str)}

            enabled = sources("0")
            disabled = sources("1")
            return (str(global_config) in enabled and str(global_config) in disabled
                    and str(project_config) in enabled and str(project_config) not in disabled)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


_SCOPED_CREDENTIAL_ENV = re.compile(
    r"(?:^|_)(?:KEY|KEYS|TOKEN|TOKENS|SECRET|PASSWORD|PASSWD|PASS|"
    r"CREDENTIAL|CREDENTIALS|AUTH|COOKIE|SESSION|MASTER|APIKEY)(?:_|$)",
    re.IGNORECASE,
)


def _configured_required_env(args, environment):
    """Return credential environment names referenced by discovered config."""
    guard_path = Path(__file__).resolve().parent.parent / "credential_guard.py"
    if not guard_path.is_file():
        return None
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "opencode_stack_credential_guard", guard_path,
        )
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        lookup_env = dict(environment)
        project = (None if lookup_env.get(PROJECT_CONFIG_SWITCH) in ("1", "true")
                   else _project_directory(args))
        if project is not None and not lookup_env.get("HOME") and not lookup_env.get("XDG_CONFIG_HOME"):
            lookup_env["HOME"] = str(project)
        sources = guard.discover_config_sources(project=project, env=lookup_env)
        loaded = [source for source in sources if source.get("status") == "loaded"]
        if not loaded:
            return None
        report = guard.inventory(loaded)
    except Exception:
        return None
    return report.get("environment_inheritance", {}).get("required_env_names", [])


def gateway_environment(environment, required_env=None):
    """Retain known runtime settings and credentials referenced by config.

    Direct OpenCode and configured plugins remain outside this environment
    boundary. Project configuration can name additional required variables.
    """
    if not isinstance(environment, dict):
        raise ValueError("environment must be a mapping")
    key = "OPENCODE_GATEWAY_KEY"
    if key in environment:
        value = environment[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError("empty local gateway key")
    if required_env is None:
        allowed_names = {key}
    else:
        allowed_names = {key} | {
            name for name in required_env
            if isinstance(name, str) and name
        }
    retained = {
        name for name in allowed_names
        if isinstance(environment.get(name), str) and environment[name].strip()
    }
    runtime_names = {
        "PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "LC_CTYPE",
        "TERM", "TZ", "USER", "LOGNAME", "SHELL", "COLORTERM", "NO_COLOR",
        "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
        "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_DISABLE_PROJECT_CONFIG", "OPENCODE_DISABLE_DEFAULT_PLUGINS",
        "OPENCODE_DISABLE_MODELS_FETCH", "OPENCODE_DISABLE_AUTOUPDATE",
    }
    return {name: value for name, value in environment.items()
            if isinstance(value, str) and (name in retained or name in runtime_names)}



def _run_inplace_fixture(args, environment, output_stream):
    """Explicit disposable-fixture mode; this is not normal managed launch."""
    if len(args) < 3 or args[0] != "--state-dir" or (args[2] != "--" and not (len(args) >= 5 and args[2] == "--provider-port" and args[4] == "--")):
        print("opencode-stack: protected fixture requires --state-dir PATH -- ARGS", file=sys.stderr)
        return 2
    state = args[1]
    provider_port = None
    if len(args) >= 5 and args[2] == "--provider-port" and args[4] == "--":
        try:
            provider_port = int(args[3])
        except ValueError:
            print("opencode-stack: invalid fixture provider port", file=sys.stderr)
            return 2
        forwarded = args[5:]
    else:
        forwarded = args[3:]
    if any(environment.get(name) for name in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT")):
        print("opencode-stack: protected fixture refuses inherited profile configuration", file=sys.stderr)
        return 2
    if any(arg in ("--cwd", "--directory") or arg.startswith(("--cwd=", "--directory="))
           for arg in forwarded):
        print("opencode-stack: protected fixture fixes the selected working directory", file=sys.stderr)
        return 2
    try:
        binary = os.path.realpath(resolve_binary(environment))
        module = _containment_module()
        project = str(Path.cwd().resolve())
        print("Protected disposable fixture: in-place project and private state only; "
              "only the specified fixture provider may be reachable; no ambient configuration. Concurrent same-user mutation "
              "and secrets under ordinary names are not covered.", file=output_stream, flush=True)
        with module.inplace_fixture_workspace(project, state, binary, fixture_provider_port=provider_port) as runner:
            result = (runner.run_opencode(forwarded, timeout=60) if provider_port is not None
                      else runner.run(forwarded, timeout=60))
        if result.stdout:
            print(result.stdout, end="", file=output_stream)
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr)
        return result.returncode
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"opencode-stack: protected fixture refused: {exc}", file=sys.stderr)
        return 1


def _containment_module():
    path = Path(__file__).resolve().parent.parent / "containment.py"
    spec = importlib.util.spec_from_file_location("opencode_stack_containment", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("containment module unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _terminal_device(stream):
    try:
        descriptor = stream.fileno()
    except (AttributeError, OSError):
        return None
    return os.ttyname(descriptor)


def _protected_arguments(args):
    fixed = {"--cwd", "--directory", "--config", "--server", "--hostname", "--port",
             "--mcp", "--mdns", "--cors", "--command", "--auto"}
    forwarded = []
    resume = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            forwarded.extend(args[index:])
            break
        name, separator, _ = arg.partition("=")
        if name in fixed:
            raise ValueError("protected launch fixes the project, config and service")
        if name in ("--session", "-s", "--continue", "-c"):
            if resume is not None:
                raise ValueError("select only one protected session")
            if name in ("--continue", "-c"):
                if separator:
                    raise ValueError("protected continuation takes no value")
                resume = "latest"
            else:
                resume = arg.split("=", 1)[1] if separator else (
                    args[index + 1] if index + 1 < len(args) else ""
                )
                if not re.fullmatch(r"ses_[A-Za-z0-9_-]{1,128}", resume):
                    raise ValueError("invalid protected session ID")
        if arg != "--standalone":
            forwarded.append(arg)
        if not separator and name in _VALUE_FLAGS and index + 1 < len(args):
            index += 1
            forwarded.append(args[index])
        index += 1
    return forwarded, resume


def _run_protected_session(args, environment, input_stream, output_stream, attached):
    from managed_session import protected_gateway, protected_session_data

    interactive = attached and _is_tui_invocation(args)
    if not interactive and (not args or args[0] != "run"):
        print("opencode-stack: protected launch requires an attached terminal or run", file=sys.stderr)
        return 2

    # The parent owns project selection, private config and server authentication.
    try:
        forwarded, resume = _protected_arguments(args)
    except ValueError as exc:
        print(f"opencode-stack: {exc}", file=sys.stderr)
        return 2
    try:
        module = _containment_module()
        project = Path.cwd().resolve()
        if not (project / ".git").exists():
            raise ValueError("run the protected launcher from the selected Git worktree root")
        policy_files = ("opencode.json", "opencode.jsonc", ".opencode/opencode.json",
                        ".opencode/opencode.jsonc")
        if any(os.path.lexists(project / name) for name in policy_files):
            raise ValueError("protected launch could not apply the project's OpenCode configuration")
        binary = os.path.realpath(resolve_binary(environment))
        decision = None
        with tempfile.TemporaryDirectory(prefix="opencode-managed-") as state:
            with protected_gateway(environment, project=project) as (profile, relay_port, assets):
                if interactive:
                    report = scope_report_for_offer(args, environment, attached=True)
                    if report is not None:
                        decision = present_scope_choice(report, input_stream, output_stream)
                _, child = build_invocation(
                    args, attached=attached, env={}, scope_decision=decision,
                )
                with protected_session_data(environment, project) as data, module.managed_workspace(
                    project, Path(state).resolve(), binary, profile, relay_port, assets=assets,
                    session_data=data, terminal_marker=child.get(INTERACTIVE_SCOPE_MARKER),
                    terminal_device=_terminal_device(input_stream) if interactive else None,
                ) as runner:
                    return runner.run_managed(forwarded, interactive=interactive, resume=resume).returncode
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"opencode-stack: protected launch refused: {exc}", file=sys.stderr)
        return 1


def main(argv=None, env=None, stdin=None, stdout=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "acceptance":
        import acceptance_checklist_cli
        return acceptance_checklist_cli.main(args[1:], stdin=stdin, stdout=stdout)
    if args and args[0] == "gsd-handoff":
        import gsd_handoff
        return gsd_handoff.main(args[1:], stdin=stdin, stdout=stdout)
    if args and args[0] == "protected-export":
        # The managed gateway installation keeps the exporter next to this
        # directory. It operates locally and does not require OpenCode to run.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import transcript_export
        return transcript_export.main(args[1:])
    native_tui = bool(args and args[0] in (NATIVE_TUI, TRUST_PROJECT))
    if args and args[0] == NATIVE_TUI:
        args.pop(0)
    trust_project = bool(args and args[0] == TRUST_PROJECT)
    if trust_project:
        args.pop(0)
    if native_tui and not _is_tui_invocation(args):
        print("opencode-stack: --native and --trust-project apply to the root terminal client", file=sys.stderr)
        return 2
    if native_tui and not trust_project and any(
        option in ("--config", "--server")
        or (option == "--standalone" and value is not None)
        for option, value in _arguments(args)
    ):
        print("opencode-stack: --native requires the trusted local profile "
              "and a private server", file=sys.stderr)
        return 2
    environment = dict(os.environ if env is None else env)
    if native_tui and not trust_project:
        for name in _CONFIG_OVERRIDES:
            environment.pop(name, None)
        environment[PROJECT_CONFIG_SWITCH] = "1"
        if not _global_profile_outside_worktree(args, environment):
            print("opencode-stack: the global profile overlaps the selected worktree; "
                  "use a trusted external profile or explicitly trust the project.",
                  file=sys.stderr)
            return 2
    if args and args[0] == "--protected-inplace-fixture":
        return _run_inplace_fixture(args[1:], environment, sys.stdout if stdout is None else stdout)
    input_stream = sys.stdin if stdin is None else stdin
    output_stream = sys.stdout if stdout is None else stdout
    attached = bool(
        getattr(input_stream, "isatty", lambda: False)()
        and getattr(output_stream, "isatty", lambda: False)()
    )
    if not native_tui and args not in (["--help"], ["-h"], ["--version"], ["-v"]):
        return _run_protected_session(
            args, environment, input_stream, output_stream, attached,
        )
    try:
        binary = resolve_binary(environment)
    except (OSError, ValueError) as exc:
        print(f"opencode-stack: {exc}", file=sys.stderr)
        return 127
    try:
        environment = gateway_environment(
            environment, required_env=_configured_required_env(args, environment),
        )
    except ValueError:
        print("opencode-stack: empty local gateway key", file=sys.stderr)
        return 1
    if native_tui and not trust_project and not _project_config_control_available(binary, environment):
        print("opencode-stack: this binary did not verify project config isolation. "
              "Open the project with safe-open, "
              "or use --trust-project only after reviewing its extensions.", file=sys.stderr)
        return 2
    decision = None
    forwarded, child_env = build_invocation(args, attached=attached, env=environment,
                                            trust_project=trust_project)
    if attached:
        report = scope_report_for_offer(args, child_env, attached=attached)
        if report is not None:
            decision = present_scope_choice(report, input_stream, output_stream)
    if decision is not None:
        forwarded, child_env = build_invocation(
            args, attached=attached, env=environment, scope_decision=decision,
            trust_project=trust_project,
        )
    try:
        os.execvpe(binary, [binary, *forwarded], child_env)
    except OSError as exc:
        print(f"opencode-stack: could not start OpenCode: {exc.strerror}", file=sys.stderr)
        return 127
    return 0


def _terminate(signum, _frame):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, _terminate)
    signal.signal(signal.SIGTERM, _terminate)
    raise SystemExit(main())
