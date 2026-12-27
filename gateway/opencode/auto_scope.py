#!/usr/bin/env python3
"""Read-only permission scope preflight for ordinary Auto projects.

This command is a companion to the scoped Auto launcher surface. It reads
explicit OpenCode configuration rules and ``local-routing`` plugin options for
the ordinary Auto target (built-in ``build`` agent, ``local-gateway/auto``)
without writing configuration, prompting, opening a form, or changing
permissions. It resolves the applicable lead and worker models from explicit
agent or global values and reports fixed leads or non-Auto workers as not
ordinary Auto. It never resolves native wildcard matching or configuration merge
precedence and reports unsupported or unavailable facts as unknown.

Ordinary interactive TUI sessions launched through the stack CLI entrypoint
(``opencode_stack.py``) show the read-only configured scope in the terminal
before exec and ask for an explicit interactive choice; pending or saved rules
are not the full effective permissions. Headless, subcommand, explicit
agent/model and non-terminal runs do not prompt. The preflight command itself
remains read-only and never opens a form.
"""

import argparse
import json
import os
from pathlib import Path
import re
import stat

CONFIG_LIMIT = 1024 * 1024
_TARGET_AGENT = "build"
_TARGET_MODEL = "local-gateway/auto"
_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")
_MODEL_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*\Z")
_PLUGIN_NAME = re.compile(r"(?:^|[/@])local-routing(?:$|[/@])")
_EFFECTS = ("allow", "deny", "ask")
_EFFECT_MEANING = {
    "allow": "configured allow",
    "deny": "configured deny (not a runtime user denial)",
    "ask": "configured ask; a user decision is required and may be denied at runtime",
}
_UNKNOWN_BASE = (
    "native default permissions and built-in tool defaults are not visible in configuration",
    "native wildcard matching and rule precedence are not evaluated",
    "tool visibility is not treated as a permission grant",
    "runtime user denials are not observable before launch",
    "plugin agent permission data is pending or saved, not full effective permissions",
)
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})
_PROJECT_FILES = (
    (".opencode/opencode.json", "project:.opencode-json"),
    (".opencode/opencode.jsonc", "project:.opencode-jsonc"),
    ("opencode.json", "project:root-json"),
    ("opencode.jsonc", "project:root-jsonc"),
)


def _add_unknown(unknown, seen, message):
    if message not in seen:
        seen.add(message)
        unknown.append(message)


def _env_flag(environ, name):
    value = environ.get(name)
    if value is None or value == "":
        return False
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in _TRUE:
        return True
    if normalized in _FALSE:
        return False
    return None


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _parse_raw(raw):
    if len(raw) > CONFIG_LIMIT:
        raise ValueError("configuration exceeds read-only size limit")
    text = raw.decode("utf-8")
    return json.loads(text, object_pairs_hook=_unique_pairs)


def _read_regular(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, "absent"
    except (OSError, ValueError):
        return None, "configuration is unreadable"
    if stat.S_ISLNK(info.st_mode):
        return None, "symbolic link configuration is not followed"
    if not stat.S_ISREG(info.st_mode):
        return None, "configuration is not a regular file"
    if info.st_size > CONFIG_LIMIT:
        return None, "configuration exceeds read-only size limit"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = None
    stream = None
    try:
        descriptor = os.open(path, flags)
        current = os.fstat(descriptor)
        if (not stat.S_ISREG(current.st_mode)
                or current.st_size > CONFIG_LIMIT
                or current.st_dev != info.st_dev
                or current.st_ino != info.st_ino):
            return None, "configuration changed or is unsupported"
        stream = os.fdopen(descriptor, "rb")
        descriptor = None
        raw = stream.read(CONFIG_LIMIT + 1)
    except (OSError, ValueError):
        return None, "configuration is unreadable"
    finally:
        if stream is not None:
            stream.close()
        elif descriptor is not None:
            os.close(descriptor)
    if len(raw) > CONFIG_LIMIT:
        return None, "configuration exceeds read-only size limit"
    return raw, None


def _read_config_file(path):
    raw, problem = _read_regular(path)
    if problem == "absent":
        return None, "absent", None
    if problem:
        return None, "unsupported", problem
    try:
        data = _parse_raw(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        if str(path).lower().endswith(".jsonc"):
            return None, "unsupported", "JSONC configuration is not parsed by this read-only preflight"
        return None, "unsupported", "configuration could not be parsed as JSON"
    if not isinstance(data, dict):
        return None, "unsupported", "configuration root is not an object"
    return data, "loaded", None


def _read_inline(raw):
    if not isinstance(raw, str):
        return None, "unsupported", "inline configuration is not text"
    try:
        data = _parse_raw(raw.encode("utf-8"))
    except (UnicodeEncodeError, ValueError, RecursionError):
        return None, "unsupported", "inline configuration could not be parsed as JSON"
    if not isinstance(data, dict):
        return None, "unsupported", "inline configuration root is not an object"
    return data, "loaded", None


def _project_config(project, relative):
    current = project
    parts = relative.split("/")
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return None, "absent", None
        except (OSError, ValueError):
            return None, "unsupported", "project configuration is unreadable"
        if stat.S_ISLNK(info.st_mode):
            return None, "unsupported", "symbolic link configuration is not followed"
        last = index == len(parts) - 1
        if last:
            if not stat.S_ISREG(info.st_mode):
                return None, "unsupported", "project configuration is not a regular file"
            if info.st_size > CONFIG_LIMIT:
                return None, "unsupported", "configuration exceeds read-only size limit"
        elif not stat.S_ISDIR(info.st_mode):
            return None, "unsupported", "project configuration path is not a directory"
    return _read_config_file(current)


def _source_record(source, scope, status, reason=None):
    record = {"source": source, "scope": scope, "status": status}
    if reason is not None:
        record["reason"] = reason
    return record


def _safe_action(value):
    if value == "*":
        return "*"
    if isinstance(value, str) and _TOKEN.match(value):
        return value
    return "<redacted>"


def _redacted_resource(value):
    if value == "*":
        return "*", "all resources"
    if isinstance(value, str) and ("*" in value or "?" in value):
        return "<redacted pattern>", "redacted wildcard pattern"
    return "<redacted resource>", "redacted resource (such as a path or command)"


def _collect_rules(source, scope, raw, rules, unknown, seen):
    if not isinstance(raw, list):
        _add_unknown(unknown, seen, f"{source}: permissions for {scope} are not a list")
        return False
    complete = True
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"action", "resource", "effect"}:
            _add_unknown(unknown, seen, f"{source}: unsupported permission rule for {scope}")
            complete = False
            continue
        action, resource, effect = item["action"], item["resource"], item["effect"]
        if (not all(isinstance(value, str) for value in (action, resource, effect))
                or effect not in _EFFECTS):
            _add_unknown(unknown, seen, f"{source}: unsupported permission rule value for {scope}")
            complete = False
            continue
        resource_value, resource_kind = _redacted_resource(resource)
        rules.append({
            "source": source,
            "scope": scope,
            "action": _safe_action(action),
            "resource": resource_value,
            "resource_kind": resource_kind,
            "effect": effect,
            "meaning": _EFFECT_MEANING[effect],
        })
    return complete


def _valid_model(value):
    return isinstance(value, str) and bool(_MODEL_ID.match(value))


def _collect_model(source, value, values, unknown, seen):
    if _valid_model(value):
        values.append((value, source))
        return True
    _add_unknown(unknown, seen, f"{source}: configured model is not verifiable")
    return False


def _plugin_entries(data):
    entries = data.get("plugins")
    if entries is None:
        return []
    if not isinstance(entries, list):
        return None
    return entries


def _package_name(entry):
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        package = entry.get("package", entry.get("name"))
        if isinstance(package, str):
            return package
    return None


def _collect_plugin_model(source, options, name, unknown, seen):
    if name not in options or options[name] is None:
        return None, True
    value = options[name]
    if _valid_model(value):
        return value, True
    _add_unknown(unknown, seen, f"{source}: local-routing {name} value is not verifiable")
    return "unknown", False


def _collect_plugins(source, data, states, unknown, seen):
    """Collect local-routing options, returning False if they are unverifiable."""
    entries = _plugin_entries(data)
    if entries is None:
        _add_unknown(unknown, seen, f"{source}: plugin configuration is not a list")
        return False
    verified = True
    for entry in entries:
        package = _package_name(entry)
        if package is None:
            _add_unknown(unknown, seen, f"{source}: unsupported plugin entry")
            verified = False
            continue
        if not _PLUGIN_NAME.search(package):
            continue
        options = entry.get("options", {}) if isinstance(entry, dict) else {}
        if not isinstance(options, dict):
            _add_unknown(unknown, seen, f"{source}: local-routing options are not an object")
            states.append((source, "unknown", "unknown", "unknown", "unknown"))
            verified = False
            continue
        routing = options.get("routingSignals", False)
        if not isinstance(routing, bool):
            _add_unknown(unknown, seen, f"{source}: local-routing routingSignals value is not verifiable")
            routing = "unknown"
            verified = False
        adaptive = options.get("adaptiveDelivery", True)
        if not isinstance(adaptive, bool):
            _add_unknown(unknown, seen, f"{source}: local-routing adaptiveDelivery value is not verifiable")
            adaptive = "unknown"
            verified = False
        lead, lead_ok = _collect_plugin_model(source, options, "leadModel", unknown, seen)
        adviser, adviser_ok = _collect_plugin_model(
            source, options, "adviserModel", unknown, seen,
        )
        if not lead_ok or not adviser_ok:
            verified = False
        states.append((source, routing, adaptive, lead, adviser))
    return verified


def _resolve_plugin_flag(states, index, name, unknown, seen, forced_unknown=False):
    if forced_unknown:
        _add_unknown(unknown, seen, f"local-routing {name} value cannot be verified from inspected configuration")
        return "unknown"
    if not states:
        _add_unknown(unknown, seen, "local-routing plugin options are not present in inspected configuration")
        return "unknown"
    values = {state[index] for state in states}
    if len(values) == 1:
        value = next(iter(values))
        if value == "unknown":
            return "unknown"
        return "enabled" if value else "disabled"
    if "unknown" in values:
        _add_unknown(unknown, seen, f"local-routing {name} value is not verifiable")
    else:
        _add_unknown(
            unknown, seen,
            f"multiple local-routing plugin entries disagree on {name}; native options precedence is not evaluated",
        )
    return "unknown"


def _resolve_plugin_model(states, index, name, unknown, seen, forced_unknown=False):
    if forced_unknown:
        _add_unknown(unknown, seen, f"local-routing {name} value cannot be verified from inspected configuration")
        return "unknown"
    if not states:
        return None
    values = {state[index] for state in states}
    if len(values) == 1:
        value = next(iter(values))
        if value == "unknown":
            return "unknown"
        return value
    if "unknown" in values:
        _add_unknown(unknown, seen, f"local-routing {name} value is not verifiable")
    else:
        _add_unknown(
            unknown, seen,
            f"multiple local-routing plugin entries disagree on {name}; native options precedence is not evaluated",
        )
    return "unknown"


def _ordinary_auto_status(conditions):
    if any(value in ("different", "disabled") for value in conditions.values()):
        return "not_configured"
    if any(value == "unknown" for value in conditions.values()):
        return "unknown"
    return "verified"


def inspect(project, environ=None):
    """Return a JSON-serializable, read-only scope report for a project."""
    env = dict(os.environ if environ is None else environ)
    project = Path(project)
    unknown = []
    seen = set()
    for message in _UNKNOWN_BASE:
        _add_unknown(unknown, seen, message)

    disable = _env_flag(env, "OPENCODE_DISABLE_PROJECT_CONFIG")
    if disable is True:
        project_configuration = "disabled"
    elif disable is False:
        project_configuration = "enabled"
    else:
        project_configuration = "unknown"
        _add_unknown(
            unknown, seen,
            "OPENCODE_DISABLE_PROJECT_CONFIG has an unrecognized value; project configuration state is unknown",
        )

    sources = []
    loaded = []
    override_unknown = False

    def record(source, scope, result):
        data, status, reason = result
        sources.append(_source_record(source, scope, status, reason))
        if status == "loaded":
            loaded.append((source, data))
        elif status == "unsupported" and reason:
            _add_unknown(unknown, seen, f"{source}: {reason}")

    content = env.get("OPENCODE_CONFIG_CONTENT")
    if content:
        record("global:content", "global", _read_inline(content))

    explicit = env.get("OPENCODE_CONFIG")
    if explicit:
        if env.get("OPENCODE_CONFIG_DIR"):
            override_unknown = True
            _add_unknown(
                unknown, seen,
                "both OPENCODE_CONFIG and OPENCODE_CONFIG_DIR are set; native precedence is not evaluated",
            )
        result = _read_config_file(Path(explicit))
        if result[1] == "absent":
            override_unknown = True
            _add_unknown(unknown, seen, "OPENCODE_CONFIG is set but no configuration file is present")
        record("global:OPENCODE_CONFIG", "global", result)
    else:
        config_dir = env.get("OPENCODE_CONFIG_DIR")
        if config_dir:
            base = Path(config_dir)
        else:
            xdg = env.get("XDG_CONFIG_HOME")
            if xdg:
                base = Path(xdg) / "opencode"
            else:
                home = env.get("HOME") or str(Path.home())
                base = Path(home) / ".config" / "opencode"
        for name, label in (("opencode.json", "global:dir-json"),
                            ("opencode.jsonc", "global:dir-jsonc")):
            result = _read_config_file(base / name)
            if result[1] != "absent":
                record(label, "global", result)

    if project_configuration == "enabled":
        for relative, label in _PROJECT_FILES:
            result = _project_config(project, relative)
            if result[1] != "absent":
                record(label, "project", result)
    elif project_configuration == "unknown":
        _add_unknown(unknown, seen, "project configuration was not inspected because its state is unknown")

    merge_unknown = len(loaded) > 1
    if merge_unknown:
        _add_unknown(
            unknown, seen,
            "native merge order across multiple configuration sources is not evaluated",
        )
    present = [item for item in sources if item["status"] in ("loaded", "unsupported")]
    source_unknown = len(present) > len(loaded)
    if source_unknown:
        _add_unknown(
            unknown, seen,
            "unsupported configuration sources prevent a complete permission summary",
        )
    aggregate_unknown = (
        merge_unknown or source_unknown or override_unknown
        or project_configuration == "unknown"
    )

    rules = []
    rules_complete = not aggregate_unknown
    global_model_values = []
    global_model_unverifiable = False
    agent_model_values = {}
    agent_model_unverifiable = {}
    default_agents = []
    default_unverifiable = False
    agent_tables = []
    plugin_states = []
    plugins_unverifiable = False

    for source, data in loaded:
        if "permissions" in data:
            if not _collect_rules(
                source, "all-agents", data["permissions"], rules, unknown, seen,
            ):
                rules_complete = False
        if "default_agent" in data:
            value = data["default_agent"]
            if isinstance(value, str) and value and _TOKEN.match(value):
                default_agents.append((value, source))
            else:
                default_unverifiable = True
                _add_unknown(unknown, seen, f"{source}: configured default agent is not verifiable")
        if "model" in data:
            if not _collect_model(source, data["model"], global_model_values, unknown, seen):
                global_model_unverifiable = True
        if not _collect_plugins(source, data, plugin_states, unknown, seen):
            plugins_unverifiable = True
        if "agents" in data:
            agents = data["agents"]
            if not isinstance(agents, dict):
                rules_complete = False
                _add_unknown(unknown, seen, f"{source}: agents configuration is not an object")
            else:
                agent_tables.append((source, agents))

    configured_default_agent = None
    default_condition = "unknown"
    if default_unverifiable or aggregate_unknown:
        configured_default_agent = "unknown"
        default_condition = "unknown"
    else:
        defaults = sorted({value for value, _ in default_agents})
        if not defaults:
            configured_default_agent = None
            default_condition = "matches"
        elif len(defaults) == 1:
            configured_default_agent = defaults[0]
            default_condition = (
                "matches"
                if configured_default_agent in (_TARGET_AGENT, "orchestrator")
                else "different"
            )
        else:
            configured_default_agent = "unknown"
            default_condition = "unknown"
            _add_unknown(
                unknown, seen,
                "multiple configured default agents; native precedence is not evaluated",
            )

    target_agent = "orchestrator" if configured_default_agent == "orchestrator" else _TARGET_AGENT
    managed_agents = []
    for name in (target_agent, "general", "explore"):
        if name not in managed_agents:
            managed_agents.append(name)
    for source, agents in agent_tables:
        for name in managed_agents:
            entry = agents.get(name)
            if entry is None:
                continue
            if name == target_agent:
                if not isinstance(entry, dict):
                    rules_complete = False
                    _add_unknown(unknown, seen, f"{source}: agent {name} configuration is not an object")
                    continue
                if "permissions" in entry:
                    if not _collect_rules(
                        source, f"agent:{name}", entry["permissions"], rules, unknown, seen,
                    ):
                        rules_complete = False
            elif not isinstance(entry, dict):
                _add_unknown(unknown, seen, f"{source}: agent {name} configuration is not an object")
                agent_model_unverifiable[name] = True
                continue
            if isinstance(entry, dict) and "model" in entry:
                bucket = agent_model_values.setdefault(name, [])
                label = source if name == target_agent else f"{source}: agent {name}"
                if not _collect_model(label, entry["model"], bucket, unknown, seen):
                    agent_model_unverifiable[name] = True

    def resolve_model(name, lead=False):
        if aggregate_unknown:
            return "unknown"
        if global_model_unverifiable or agent_model_unverifiable.get(name, False):
            if lead:
                _add_unknown(unknown, seen, "configured model is unknown because a model value is not verifiable")
            else:
                _add_unknown(unknown, seen, f"configured model for {name} is unknown because a model value is not verifiable")
            return "unknown"
        entries = agent_model_values.get(name, [])
        selected = entries if entries else global_model_values
        models = sorted({value for value, _ in selected})
        if len(models) == 1:
            return models[0]
        if not models:
            if lead:
                _add_unknown(unknown, seen, "configured model is not present in inspected configuration")
            else:
                _add_unknown(unknown, seen, f"configured model for {name} is not present in inspected configuration")
            return "unknown"
        _add_unknown(
            unknown, seen,
            "multiple configured models; native selection precedence is not evaluated",
        )
        return "unknown"

    model = resolve_model(target_agent, lead=True)
    worker_models = {name: resolve_model(name) for name in ("general", "explore")}
    workers_report = {}
    for name in ("general", "explore"):
        worker_model = worker_models[name]
        workers_report[name] = {
            "model": worker_model,
            "status": (
                "unknown" if worker_model == "unknown" else
                "matches" if worker_model == _TARGET_MODEL else "different"
            ),
        }

    routing_signals = (
        "unknown" if aggregate_unknown else
        _resolve_plugin_flag(
            plugin_states, 1, "routingSignals", unknown, seen, plugins_unverifiable,
        )
    )
    adaptive_delivery = (
        "unknown" if aggregate_unknown else
        _resolve_plugin_flag(
            plugin_states, 2, "adaptiveDelivery", unknown, seen, plugins_unverifiable,
        )
    )
    lead_model = (
        "unknown" if aggregate_unknown else
        _resolve_plugin_model(
            plugin_states, 3, "leadModel", unknown, seen, plugins_unverifiable,
        )
    )
    adviser_model = (
        "unknown" if aggregate_unknown else
        _resolve_plugin_model(
            plugin_states, 4, "adviserModel", unknown, seen, plugins_unverifiable,
        )
    )

    worker_statuses = [workers_report[name]["status"] for name in ("general", "explore")]
    if "different" in worker_statuses:
        workers_condition = "different"
    elif "unknown" in worker_statuses:
        workers_condition = "unknown"
    else:
        workers_condition = "matches"
    model_condition = (
        "unknown" if model == "unknown" else
        "matches" if model == _TARGET_MODEL else "different"
    )
    lead_model_condition = (
        "unknown" if lead_model == "unknown" else
        "matches" if lead_model in (None, _TARGET_MODEL) else "different"
    )
    conditions = {
        "default_agent": default_condition,
        "model": model_condition,
        "lead_model": lead_model_condition,
        "workers": workers_condition,
        "routing_signals": routing_signals,
        "adaptive_delivery": adaptive_delivery,
    }

    return {
        "mode": "auto-scope-preflight",
        "read_only": True,
        "agent": target_agent,
        "target_model": _TARGET_MODEL,
        "configured_default_agent": configured_default_agent,
        "model": model,
        "lead_model": lead_model,
        "adviser_model": adviser_model,
        "workers": workers_report,
        "routing_signals": routing_signals,
        "adaptive_delivery": adaptive_delivery,
        "ordinary_auto": {
            "agent": target_agent,
            "model": _TARGET_MODEL,
            "status": _ordinary_auto_status(conditions),
            "conditions": conditions,
        },
        "project_configuration": project_configuration,
        "sources": sources,
        "configured_permissions": rules,
        "configured_permissions_complete": rules_complete,
        "user_denials": "unknown",
        "user_denial_explanation": (
            "Runtime user denials cannot be known before launch. Configured deny rules are "
            "configuration denials, not user denials. Configured ask rules require a runtime "
            "user decision and may be allowed or denied by the user."
        ),
        "unknown": unknown,
        "prompts": False,
        "permissions_changed": False,
        "surface": "read-only command preflight (stack CLI interactive TUI launches may offer a terminal choice before exec with reported rules and unknowns)",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project",
        type=Path,
        default=Path("."),
        help="existing project directory to inspect without writing",
    )
    args = parser.parse_args(argv)
    try:
        info = os.lstat(args.project)
    except (OSError, ValueError):
        parser.error("project must be an existing directory")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        parser.error("project must be an existing directory")
    report = inspect(args.project, os.environ)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
