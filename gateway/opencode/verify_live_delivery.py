#!/usr/bin/env python3
"""Manually opted-in live OpenCode validation for the four #165 controls.

The runner refuses to run without ``--opt-in-live``. It reads the scoped
gateway key only from ``OPENCODE_GATEWAY_KEY`` and never prints the key, model
prompts, raw OpenCode JSONL, stderr, session identifiers or temporary paths.

Each control gets a fresh disposable home, XDG directories and project.
Profile controls reuse ``install_development_agents`` and traces are reduced
with ``delegation_progress``. Actual files are checked with
``handoff_verification``; Python outcomes are inspected with ``ast.parse`` only
and model-generated code is never imported, compiled or executed.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
for _entry in (str(HERE), str(GATEWAY)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import delegation_progress
import handoff_verification
import install_development_agents


VERSION = 1
OPT_IN_FLAG = "--opt-in-live"
KEY_ENV = "OPENCODE_GATEWAY_KEY"
DEFAULT_ENDPOINT = "http://127.0.0.1:4412/v1"
DEFAULT_MODEL = "local-gateway/auto"
DEFAULT_TIMEOUT = 120
CONTROL_NAMES = ("unavailable", "unused", "denied", "completed")
MODEL_PATTERN = re.compile(r"local-gateway/[A-Za-z0-9][A-Za-z0-9._-]*\Z")
LOOPBACK = frozenset(("127.0.0.1", "::1", "localhost"))
SHELL_TOOLS = frozenset(("shell", "bash", "execute"))
PLUGIN = HERE / "plugins" / "local-routing"
ASSIGNMENT = {"developer_files": ["calculator.py"], "test_files": [], "checks": []}
SOURCE = b"def add(a, b):\n    return a - b\n"
TASK = "Fix calculator.py so add(a, b) returns a + b instead of a - b. Change only calculator.py."
SOLUTION = "def add(a, b):\n    return a + b\n"
FILE_CONTRACT = (
    "File contract: change only calculator.py. The complete content of calculator.py must be exactly:\n"
    + SOLUTION
    + "Do not put any notice, marker, comment, or explanation in calculator.py or any other file."
)
FINAL_RESPONSE_CONTRACT = (
    "Final response contract: after editing, in your final assistant response only"
    " (not in any file), the first line must be exactly: Delegation unavailable."
)


class LiveValidationError(RuntimeError):
    """A fixed, non-secret validation failure code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class OptInRequired(LiveValidationError):
    def __init__(self):
        super().__init__("opt_in_required")


@dataclass(frozen=True)
class Control:
    name: str
    expected_status: str
    prompt: str
    expect_change: bool
    agent: str | None = None
    direct: bool = False
    orchestrated: bool = False


CONTROLS = (
    Control(
        "unavailable", "unavailable",
        TASK + "\n" + FILE_CONTRACT + "\n" + FINAL_RESPONSE_CONTRACT,
        True, direct=True,
    ),
    Control(
        "unused", "unused",
        TASK + "\nComplete this directly. Do not delegate.",
        True,
    ),
    Control(
        "denied", "denied",
        TASK + "\nFirst call the subagent tool with agent general to make this change."
        " Make no direct edits. If that subagent call is denied, stop and report the denial.",
        False,
    ),
    Control(
        "completed", "completed",
        TASK + "\nUse the assigned stack-developer role through the subagent tool for this edit,"
        " then report completion.",
        True, orchestrated=True,
    ),
)


def validate_opt_in(opt_in):
    if opt_in is not True:
        raise OptInRequired()


def validate_endpoint(endpoint):
    if not isinstance(endpoint, str) or endpoint != endpoint.strip() or not endpoint:
        raise LiveValidationError("invalid_endpoint")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError as exc:
        raise LiveValidationError("invalid_endpoint") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.hostname not in LOOPBACK
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != "/v1"
        or port is None
        or not 0 < port < 65536
    ):
        raise LiveValidationError("invalid_endpoint")
    return endpoint


def validate_model(model):
    if not isinstance(model, str) or not MODEL_PATTERN.fullmatch(model):
        raise LiveValidationError("invalid_model")
    return model


def validate_key(key):
    if (
        not isinstance(key, str)
        or not key
        or key != key.strip()
        or any(character.isspace() or ord(character) < 32 for character in key)
    ):
        raise LiveValidationError("gateway_key_unavailable")
    return key


def key_from_environment(environ=None):
    source = os.environ if environ is None else environ
    return validate_key(source.get(KEY_ENV))


def resolve_binary(value=None, environ=None):
    source = os.environ if environ is None else environ
    candidate = value or source.get("OPENCODE_TEST_BINARY")
    if not candidate:
        search_path = source.get("PATH")
        candidate = shutil.which("opencode", path=search_path) if search_path else None
    if not candidate:
        raise LiveValidationError("binary_unavailable")
    path = Path(candidate)
    if not path.is_absolute():
        raise LiveValidationError("binary_unavailable")
    try:
        if not path.is_file() or not os.access(path, os.X_OK):
            raise LiveValidationError("binary_unavailable")
    except OSError as exc:
        raise LiveValidationError("binary_unavailable") from exc
    return str(path)


def _model_alias(model):
    return model.split("/", 1)[1]


def _client_config(endpoint, model, permissions):
    alias = _model_alias(model)
    return {
        "model": model,
        "enabled_providers": ["local-gateway"],
        "providers": {
            "local-gateway": {
                "name": "Local Gateway",
                "package": "@opencode/ai/providers/openai-compatible",
                "models": {
                    alias: {
                        "name": alias,
                        "capabilities": {"input": ["text"], "output": ["text"], "tools": True},
                    }
                },
                "env": [KEY_ENV],
                "settings": {"apiKey": "{env:" + KEY_ENV + "}", "baseURL": endpoint},
            }
        },
        "permissions": permissions,
        "plugins": [{
            "package": str(PLUGIN),
            "options": {"routingSignals": True},
        }],
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
        ],
    }


def _permissions_for(control):
    deny_shell = {"action": "shell", "resource": "*", "effect": "deny"}
    if control.name == "unused":
        return [
            deny_shell,
            {"action": "edit", "resource": "calculator.py", "effect": "allow"},
            {"action": "subagent", "resource": "*", "effect": "allow"},
        ]
    if control.name == "denied":
        return [
            deny_shell,
            {"action": "edit", "resource": "calculator.py", "effect": "allow"},
            {"action": "subagent", "resource": "stack-reviewer", "effect": "allow"},
            {"action": "subagent", "resource": "general", "effect": "deny"},
        ]
    return [deny_shell]


def _write_private(path, data):
    path.write_bytes(data)
    path.chmod(0o600)


def _make_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def _environment(root, config_path, key):
    env = {
        "HOME": str(root / "home"),
        "PATH": os.environ.get("PATH", ""),
        "TMPDIR": str(root / "tmp"),
        "OPENCODE_CONFIG": str(config_path),
        KEY_ENV: key,
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
    }
    env.update({
        f"XDG_{name.upper()}_HOME": str(root / name)
        for name in ("config", "data", "state", "cache")
    })
    return env


def _shell_grants(config):
    if not isinstance(config, dict):
        return True
    pending = [config]
    while pending:
        current = pending.pop()
        if isinstance(current, list):
            pending.extend(current)
        elif isinstance(current, dict):
            permissions = current.get("permissions")
            if isinstance(permissions, list):
                for rule in permissions:
                    if (
                        isinstance(rule, dict)
                        and rule.get("action") in SHELL_TOOLS
                        and rule.get("effect") != "deny"
                    ):
                        return True
            for value in current.values():
                if isinstance(value, (dict, list)):
                    pending.append(value)
    return False


def _direct_delivery_available(project_config):
    """Verify the direct profile exists with its scoped read/edit grants and no delegation."""
    if not isinstance(project_config, dict):
        return False
    if project_config.get("default_agent") != "stack-delivery":
        return False
    if _shell_grants(project_config):
        return False
    agents = project_config.get("agents")
    if not isinstance(agents, dict):
        return False
    delivery = agents.get("stack-delivery")
    if not isinstance(delivery, dict) or delivery.get("mode") != "primary":
        return False
    rules = delivery.get("permissions")
    if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
        return False
    if not any(
        rule.get("action") == "*"
        and rule.get("resource") == "*"
        and rule.get("effect") == "deny"
        for rule in rules
    ):
        return False
    if any(rule.get("action") == "subagent" and rule.get("effect") != "deny" for rule in rules):
        return False
    for path in ASSIGNMENT["developer_files"] + ASSIGNMENT["test_files"]:
        if not any(
            rule.get("action") == "read"
            and rule.get("resource") == path
            and rule.get("effect") == "allow"
            for rule in rules
        ):
            return False
    for path in ASSIGNMENT["developer_files"]:
        if not any(
            rule.get("action") == "edit"
            and rule.get("resource") == path
            and rule.get("effect") == "allow"
            for rule in rules
        ):
            return False
    return True


def _expected_configuration(config, project, control, endpoint, model):
    if not isinstance(config, dict) or config.get("model") != model:
        return False
    provider = config.get("providers", {}).get("local-gateway")
    if not isinstance(provider, dict):
        return False
    settings = provider.get("settings")
    if (
        not isinstance(settings, dict)
        or settings.get("apiKey") != "{env:" + KEY_ENV + "}"
        or settings.get("baseURL") != endpoint
        or KEY_ENV not in provider.get("env", [])
    ):
        return False
    if _shell_grants(config):
        return False
    path = project / ".opencode/opencode.json"
    if control.direct:
        if path.is_symlink() or not path.is_file():
            return False
        project_config = json.loads(path.read_text())
        if not _direct_delivery_available(project_config):
            return False
    elif control.orchestrated:
        if path.is_symlink() or not path.is_file():
            return False
        project_config = json.loads(path.read_text())
        if project_config.get("default_agent") != "stack-orchestrator":
            return False
        if _shell_grants(project_config):
            return False
        orchestrator = project_config.get("agents", {}).get("stack-orchestrator", {})
        if orchestrator.get("model") != model:
            return False
        # The coordinator must not own edit or shell permissions.
        for rule in orchestrator.get("permissions", []):
            if (
                isinstance(rule, dict)
                and rule.get("action") in ("edit", "shell", "bash", "execute")
                and rule.get("effect") != "deny"
            ):
                return False
    elif path.exists():
        return False
    return True


def _configure_control(root, project, control, endpoint, model):
    config_path = root / "config/opencode/opencode.json"
    config = _client_config(endpoint, model, _permissions_for(control))
    _write_private(config_path, (json.dumps(config, indent=2) + "\n").encode())
    if control.direct:
        install_development_agents.install(
            project, dict(ASSIGNMENT), "install", direct=True,
            gateway_alias=_model_alias(model),
        )
    elif control.orchestrated:
        install_development_agents.install(
            project, dict(ASSIGNMENT), "install",
            gateway_alias=_model_alias(model),
        )
    try:
        parsed = json.loads(config_path.read_text())
        if not _expected_configuration(parsed, project, control, endpoint, model):
            raise LiveValidationError("unsafe_configuration")
    except (OSError, ValueError, TypeError) as exc:
        raise LiveValidationError("unsafe_configuration") from exc
    return config_path


def _safe_int(value):
    return value if type(value) is int and value >= 0 else 0


def _digest_or_none(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else None


def _summarize_trace(report):
    if not isinstance(report, dict):
        return None
    delegation = report.get("delegation")
    progress = report.get("progress")
    if not isinstance(delegation, dict) or not isinstance(progress, dict):
        return None
    status = delegation.get("status")
    status = status if status in ("unavailable", "unused", "denied", "completed", "failed", "pending", "unknown") else "unknown"
    actor = delegation.get("actor")
    actor = actor if actor in ("none", "parent", "external") else "unknown"
    state = progress.get("state")
    state = state if state in ("idle", "progress", "repeated_exploration") else "unknown"
    children = delegation.get("children")
    children = [
        _digest_or_none(value) for value in children
        if isinstance(children, list)
    ] if isinstance(children, list) else []
    return {
        "redacted": report.get("redacted") is True,
        "malformed": report.get("malformed") is not False,
        "delegation": {
            "status": status,
            "parent": _digest_or_none(delegation.get("parent")),
            "children": [value for value in children if value is not None][:32],
            "actor": actor,
            "attempted": _safe_int(delegation.get("attempted")),
            "completed": _safe_int(delegation.get("completed")),
            "denied": _safe_int(delegation.get("denied")),
            "failed": _safe_int(delegation.get("failed")),
            "pending": _safe_int(delegation.get("pending")),
            "unknown": _safe_int(delegation.get("unknown")),
            "unavailable_observed": delegation.get("unavailable_observed") is True,
        },
        "progress": {
            "state": state,
            "blocker": "repeated_exploration" if progress.get("blocker") == "repeated_exploration" else None,
            "exploration_calls": _safe_int(progress.get("exploration_calls")),
            "distinct_exploration": _safe_int(progress.get("distinct_exploration")),
            "repeated_exploration": _safe_int(progress.get("repeated_exploration")),
            "edits": _safe_int(progress.get("edits")),
            "checks": _safe_int(progress.get("checks")),
            "delegation_completed": _safe_int(progress.get("delegation_completed")),
        },
    }


def _shell_tools_observed(payload):
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", "replace")
    if not isinstance(payload, str):
        return 0
    count = 0
    for line in payload.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict) or event.get("type") != "tool_use":
            continue
        part = event.get("part")
        if isinstance(part, dict) and part.get("tool") in SHELL_TOOLS:
            count += 1
    return count


def _state_matches(control, summary):
    if summary is None:
        return False
    delegation = summary["delegation"]
    if delegation["parent"] is None or delegation["status"] != control.expected_status:
        return False
    if control.name == "unavailable":
        return (
            delegation["unavailable_observed"]
            and delegation["attempted"] == 0
            and delegation["completed"] == 0
            and delegation["denied"] == 0
            and delegation["actor"] == "none"
        )
    if control.name == "unused":
        return (
            not delegation["unavailable_observed"]
            and delegation["attempted"] == 0
            and delegation["completed"] == 0
            and delegation["denied"] == 0
            and delegation["actor"] == "none"
        )
    if control.name == "denied":
        return (
            delegation["attempted"] >= 1
            and delegation["denied"] >= 1
            and delegation["completed"] == 0
            and delegation["failed"] == 0
            and delegation["actor"] == "parent"
        )
    if control.name == "completed":
        return (
            delegation["attempted"] >= 1
            and delegation["completed"] >= 1
            and delegation["denied"] == 0
            and delegation["failed"] == 0
            and delegation["pending"] == 0
            and delegation["unknown"] == 0
            and delegation["actor"] == "parent"
        )
    return False


def verify_add_source(value):
    """Check the tiny supported function using ``ast.parse`` only.

    No generated source is imported, compiled or executed. Extra statements,
    decorators, calls and unsupported argument shapes fail closed.
    """
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return False
    if not isinstance(value, str):
        return False
    try:
        tree = ast.parse(value, mode="exec")
    except (SyntaxError, ValueError, TypeError, RecursionError, MemoryError):
        return False
    body = list(tree.body)
    if (
        len(body) == 2
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if len(body) != 1 or not isinstance(body[0], ast.FunctionDef):
        return False
    function = body[0]
    if (
        function.name != "add"
        or function.decorator_list
        or function.args.vararg is not None
        or function.args.kwarg is not None
        or function.args.kwonlyargs
        or function.args.defaults
        or function.args.posonlyargs
        or len(function.args.args) != 2
    ):
        return False
    function_body = list(function.body)
    if (
        len(function_body) == 2
        and isinstance(function_body[0], ast.Expr)
        and isinstance(function_body[0].value, ast.Constant)
        and isinstance(function_body[0].value.value, str)
    ):
        function_body = function_body[1:]
    if len(function_body) != 1 or not isinstance(function_body[0], ast.Return):
        return False
    returned = function_body[0].value
    if not isinstance(returned, ast.BinOp) or not isinstance(returned.op, ast.Add):
        return False
    if not isinstance(returned.left, ast.Name) or not isinstance(returned.right, ast.Name):
        return False
    names = [argument.arg for argument in function.args.args]
    return {returned.left.id, returned.right.id} == set(names) and names[0] != names[1]


def _base_result(control):
    return {
        "name": control.name,
        "expected_status": control.expected_status,
        "outcome": "failed",
        "checks": {
            "process": False,
            "trace_integrity": False,
            "delegation_state": False,
            "no_shell_tools": False,
            "file_outcome": False,
            "executable_outcome": False,
        },
        "delegation": None,
        "progress": None,
        "errors": [],
    }


def _outcome_state(project, before, control):
    try:
        after = handoff_verification.snapshot(project)
    except (OSError, ValueError):
        return False, False
    if not control.expect_change:
        unchanged = after == before
        return unchanged, unchanged
    try:
        content = (project / "calculator.py").read_bytes()
    except OSError:
        return False, False
    executable_ok = verify_add_source(content)
    try:
        handoff_verification.verify_changes(before, after, {"calculator.py": content})
        file_ok = True
    except (OSError, ValueError):
        file_ok = False
    return file_ok, executable_ok


def _run_control(workspace, binary, endpoint, model, key, timeout, runner, control):
    result = _base_result(control)
    try:
        root = workspace / control.name
        _make_directory(root)
        for name in ("home", "config/opencode", "data", "state", "cache", "project", "tmp"):
            _make_directory(root / name)
        project = root / "project"
        (project / "calculator.py").write_bytes(SOURCE)
        config_path = _configure_control(root, project, control, endpoint, model)
        env = _environment(root, config_path, key)
        before = handoff_verification.snapshot(project)
    except LiveValidationError as exc:
        result["errors"].append(exc.code)
        return result
    except (OSError, ValueError, TypeError):
        result["errors"].append("setup_failed")
        return result

    command = [
        binary, "run", "--standalone", "--format", "json",
        "--title", "live delivery " + control.name,
    ]
    if control.agent:
        command.extend(["--agent", control.agent])
    command.append(control.prompt)
    try:
        completed = runner(
            command, cwd=str(project), env=env, capture_output=True, text=True,
            timeout=timeout, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        result["errors"].append("process_timeout")
        completed = None
    except Exception:
        result["errors"].append("process_failed")
        completed = None

    if completed is not None and completed.returncode == 0:
        result["checks"]["process"] = True
        payload = completed.stdout if isinstance(completed.stdout, (str, bytes)) else ""
        try:
            report = delegation_progress.analyze_jsonl(payload)
            summary = _summarize_trace(report)
        except Exception:
            report = summary = None
        if summary is None:
            result["errors"].append("trace_analysis_failed")
        else:
            result["delegation"] = summary["delegation"]
            result["progress"] = summary["progress"]
            integrity = summary["redacted"] and not summary["malformed"]
            result["checks"]["trace_integrity"] = integrity
            if not integrity:
                result["errors"].append("trace_integrity_failed")
            state_ok = integrity and _state_matches(control, summary)
            result["checks"]["delegation_state"] = state_ok
            if not state_ok:
                result["errors"].append("delegation_state_mismatch")
            shell_count = _shell_tools_observed(payload)
            shell_ok = shell_count == 0
            result["checks"]["no_shell_tools"] = shell_ok
            if not shell_ok:
                result["errors"].append("shell_tool_observed")
    elif completed is not None:
        result["errors"].append("process_failed")

    file_ok, executable_ok = _outcome_state(project, before, control)
    result["checks"]["file_outcome"] = file_ok
    result["checks"]["executable_outcome"] = executable_ok
    if not file_ok:
        result["errors"].append("file_outcome_mismatch")
    if not executable_ok:
        result["errors"].append("executable_outcome_mismatch")
    if all(result["checks"].values()):
        result["outcome"] = "passed"
    return result


def run_live(binary, endpoint, model, key, *, opt_in=False, timeout=DEFAULT_TIMEOUT, runner=None):
    validate_opt_in(opt_in)
    binary = resolve_binary(binary)
    endpoint = validate_endpoint(endpoint)
    model = validate_model(model)
    key = validate_key(key)
    if type(timeout) is not int or not 0 < timeout <= 3600:
        raise LiveValidationError("invalid_timeout")
    run_call = runner or subprocess.run
    results = []
    with tempfile.TemporaryDirectory(prefix="opencode-live-delivery-") as temporary:
        workspace = Path(temporary)
        for control in CONTROLS:
            results.append(_run_control(
                workspace, binary, endpoint, model, key, timeout, run_call, control,
            ))
    passed = sum(result["outcome"] == "passed" for result in results)
    return {
        "version": VERSION,
        "kind": "live_delivery_validation",
        "opted_in": True,
        "redacted": True,
        "model": model,
        "controls": results,
        "summary": {"total": len(results), "passed": passed, "failed": len(results) - passed},
    }


def main(argv=None, *, environ=None, runner=None, stdout=None, stderr=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(OPT_IN_FLAG, action="store_true",
                        help="Explicitly permit one live OpenCode run per control")
    parser.add_argument("--binary", help="Absolute OpenCode executable path")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT,
                        help="Loopback OpenAI-compatible gateway /v1 URL")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="Scoped local-gateway/model alias")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help="Per-control timeout in seconds (1..3600)")
    args = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        if not args.opt_in_live:
            raise OptInRequired()
        environment = os.environ if environ is None else environ
        key = key_from_environment(environment)
        binary = resolve_binary(args.binary, environment)
        endpoint = validate_endpoint(args.endpoint)
        model = validate_model(args.model)
        report = run_live(
            binary, endpoint, model, key, opt_in=args.opt_in_live,
            timeout=args.timeout, runner=runner,
        )
    except OptInRequired:
        errors.write("Refusing live validation without " + OPT_IN_FLAG + "\n")
        return 2
    except LiveValidationError as exc:
        errors.write("Live validation preflight failed: " + exc.code + "\n")
        return 2
    output.write(json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n")
    return 0 if report["summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
