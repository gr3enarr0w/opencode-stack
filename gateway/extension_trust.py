#!/usr/bin/env python3
"""Read-only inventory and trust diagnostics for OpenCode repository extensions.

The audit reads explicit OpenCode configuration and conventional project/global
extension paths. The audit itself never writes configuration, grants
permissions, imports a project plugin, starts an MCP server, or runs a command
template. Native pre-consent loading, MCP startup timing, command-template
confirmation and V1 compatibility are reported as requiring observation by the
isolated integration probe; they are never inferred from file presence or
configuration.

``run_fixture_hook`` is a separate bounded runner for explicitly approved local
fixture hooks. It supplies a minimal JSON payload over stdin, uses a sanitized
environment, enforces a timeout and kills an isolated process group so a failing
or hanging hook cannot block the caller.

``safe-open`` is the explicit isolated entry point for an unfamiliar repository.
It runs the installed OpenCode binary on a disposable copy with project-controlled
extension paths withheld, disposable HOME/XDG state, an optionally copied explicit
trusted profile, and the proven native isolation controls. Unsupported cases are
refused before the project is launched.
"""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

# Keep CLI runs read-only even when invoked without Python's -B flag.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

CONFIG_LIMIT = 1024 * 1024
SOURCE_LIMIT = 256 * 1024
MAX_ENTRIES = 256
MAX_SCAN_FILES = 32
MAX_HOOK_INPUT_BYTES = 2048
HOOK_INPUT_KEYS = ("event", "marker", "origin", "session_id", "tool")
SAFE_OPEN_PROJECT_ENTRIES = 20000
SAFE_OPEN_PROJECT_BYTES = 128 * 1024 * 1024
SAFE_OPEN_PROFILE_ENTRIES = 512
SAFE_OPEN_PROFILE_BYTES = 32 * 1024 * 1024
SAFE_OPEN_DEPTH = 32
SAFE_OPEN_BINARY_PROBE_TIMEOUT = 10
_SAFE_OPEN_WITHHELD_ANY = frozenset({".opencode", ".git"})
_SAFE_OPEN_WITHHELD_ROOT = frozenset({
    "opencode.json", "opencode.jsonc", ".opencode.json", ".opencode.jsonc",
    "tui.json", "keybinds.json",
})
_SAFE_OPEN_CONFIG_OVERRIDES = frozenset({
    "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT",
    "OPENCODE_DISABLE_PROJECT_CONFIG", "OPENCODE_DISABLE_DEFAULT_PLUGINS",
})
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})
_EFFECTS = ("allow", "deny", "ask")
_EFFECT_MEANING = {
    "allow": "configured allow",
    "deny": "configured deny (not a runtime user denial)",
    "ask": "configured ask; a user decision is required and may be denied at runtime",
}
_V1_FORMATS = frozenset({"v1", "mixed", "unreadable", "unknown"})
REVIEW_SEQUENCE_EVENTS = frozenset({
    "review_submitted",
    "source_visible",
    "project_source_visible",
    "global_source_visible",
    "review_prompt_visible",
    "review_decision_visible",
    "shell_confirmation_visible",
    "shell_confirmation_decision_visible",
    "shell_confirmation_approved",
    "shell_confirmation_rejected",
    "project_shell_marker_created",
    "global_shell_marker_created",
    "template_shell_marker_created",
    "model_receipt_observed",
})
_CONTROL_EVIDENCE_LEVELS = ("proven", "unavailable", "violated")


def classify_denied_control(configured, exercised, observed):
    """Classify a denied fixture control without treating absence as proof.

    ``observed`` means the denied fixture actually loaded/contacted, which is a
    violation. ``exercised`` means the scenario actively attempted the denied
    path and its absence was observed. Otherwise the control is unavailable.
    """
    if observed:
        return "violated"
    if exercised:
        return "proven"
    if not configured:
        return "unavailable"
    return "unavailable"


def classify_mcp_lifecycle(events, path):
    """Summarize observed MCP requests for one loopback fixture path."""
    matching = [
        event for event in events or []
        if isinstance(event, dict) and event.get("path") == path
    ]
    methods = [event.get("method") for event in matching]
    contacted = bool(matching)
    initialize = "initialize" in methods
    tools_list = "tools/list" in methods
    tool_call = "tools/call" in methods
    shutdown = any(method in ("shutdown", "close", "terminate", "exit")
                   for method in methods if isinstance(method, str))
    if not contacted:
        lifecycle = "not_contacted"
    elif initialize and tools_list:
        lifecycle = "initialize_then_tools_list"
    elif initialize:
        lifecycle = "initialize_only"
    else:
        lifecycle = "contact_without_initialize"
    return {
        "path": path,
        "contacted": contacted,
        "methods": methods,
        "initialize_observed": initialize,
        "tools_list_observed": tools_list,
        "tool_call_observed": tool_call,
        "shutdown_observed": shutdown,
        "lifecycle": lifecycle,
        "evidence": "proven" if contacted else "unavailable",
    }


def classify_mcp_control_evidence(trusted_events, denied_events, *,
                                  trusted_path, denied_path,
                                  trusted_configured, denied_configured,
                                  trusted_tool_exposed=False):
    """Keep trusted MCP success separate from withheld/denied MCP exclusion."""
    trusted = classify_mcp_lifecycle(trusted_events, trusted_path)
    denied = classify_mcp_lifecycle(denied_events, denied_path)
    trusted_control = (
        "proven"
        if (trusted["initialize_observed"]
            and (trusted["tools_list_observed"] or trusted_tool_exposed))
        else "unavailable"
    )
    if denied["contacted"]:
        denied_control = "violated"
    elif denied_configured and trusted["contacted"]:
        denied_control = "proven"
    else:
        denied_control = "unavailable"
    return {
        "trusted_configured": bool(trusted_configured),
        "denied_configured": bool(denied_configured),
        "trusted": trusted,
        "denied": denied,
        "trusted_control": trusted_control,
        "denied_control": denied_control,
    }


def classify_v1_plugin_startup(configured, observed_names):
    """Compare V1 plugin candidates with markers observed at startup."""
    configured = list(configured or [])
    observed = sorted(set(observed_names or []) & set(configured))
    if not configured:
        status = "not_configured"
    elif observed:
        status = "loaded"
    else:
        status = "not_observed"
    return {
        "configured": configured,
        "observed": observed,
        "status": status,
        "evidence": "proven" if observed else "unavailable",
    }


def classify_effective_binding_observation(global_configured, project_configured,
                                           observed, global_visible, project_visible):
    """Classify effective key/leader binding observations for conflicts."""
    if not observed:
        effective = "unavailable"
        evidence = "unavailable"
        visible_sources = []
    elif global_visible and project_visible:
        effective = "both_visible"
        evidence = "violated"
        visible_sources = ["global", "project"]
    elif project_visible and project_configured:
        effective = "project_visible"
        evidence = "proven"
        visible_sources = ["project"]
    elif global_visible and global_configured:
        effective = "global_visible"
        evidence = "proven"
        visible_sources = ["global"]
    else:
        effective = "unavailable"
        evidence = "unavailable"
        visible_sources = []
    return {
        "observed": bool(observed),
        "global_configured": bool(global_configured),
        "project_configured": bool(project_configured),
        "effective": effective,
        "evidence": evidence,
        "visible_sources": visible_sources,
    }


def classify_source_visibility(project_visible, global_visible):
    """Classify which same-name command source was visible in observed output.

    Only an actually observed marker is reported as proven; absent markers are
    reported as unavailable evidence rather than proof the source did not win.
    """
    visible = {"project": bool(project_visible), "global": bool(global_visible)}
    sources = [name for name in ("global", "project") if visible[name]]
    if len(sources) == 2:
        shadowing = "both"
    elif sources:
        shadowing = f"{sources[0]}_only"
    else:
        shadowing = "not_observed"
    return {
        "project_source_visible": visible["project"],
        "global_source_visible": visible["global"],
        "visible_sources": sources,
        "shadowing": shadowing,
        "evidence": "proven" if sources else "unavailable",
    }


def summarize_control_evidence(evidence):
    """Group controls into proven, unavailable and violated evidence."""
    summary = {level: [] for level in _CONTROL_EVIDENCE_LEVELS}
    if not isinstance(evidence, dict):
        return summary
    for name in sorted(evidence):
        level = evidence[name]
        if level in summary:
            summary[level].append(name)
        elif level == "unobserved":
            summary["unavailable"].append(name)
    return summary


def confirmation_prompt_visible(text):
    """Return True only for a recognizable shell-command confirmation prompt.

    Generic words such as ``permission`` or ``allow`` in unrelated status text
    are not enough to claim that a confirmation control was shown.
    """
    if not isinstance(text, str) or not text:
        return False
    lowered = text.lower()
    controls = sum(
        1 for control in ("allow once", "always allow", "reject")
        if control in lowered
    )
    command_context = any(
        word in lowered
        for word in ("shell", "command", "execute", "run ", "tool", "permission")
    )
    if controls >= 2 and command_context:
        return True
    return (
        "allow" in lowered
        and ("reject" in lowered or "deny" in lowered)
        and command_context
    )


def classify_settings_observation(global_configured, project_configured,
                                  global_visible, project_visible):
    """Classify observed global/project setting markers without overclaiming.

    Missing markers are reported as absent from the observed output, not as
    proof that the setting had no effect or that an unobserved value won.
    """
    configured = {"global": bool(global_configured), "project": bool(project_configured)}
    visible = {"global": bool(global_visible), "project": bool(project_visible)}
    visible_sources = [name for name in ("global", "project") if visible[name]]
    if not any(configured.values()):
        precedence = "not_configured"
        status = "not_configured"
    elif len(visible_sources) == 2:
        precedence = "both_visible"
        status = "precedence_conflicting_markers_visible"
    elif visible_sources:
        precedence = f"{visible_sources[0]}_visible"
        status = "single_source_marker_visible"
    else:
        precedence = "neither_visible"
        status = "markers_absent_from_observed_output"
    return {
        "configured": configured,
        "visible": visible,
        "visible_sources": visible_sources,
        "global_marker_visible": visible["global"],
        "project_marker_visible": visible["project"],
        "global_marker_absent": configured["global"] and not visible["global"],
        "project_marker_absent": configured["project"] and not visible["project"],
        "precedence": precedence,
        "status": status,
    }


def classify_review_observation(events, invoked):
    """Classify ordered /review observations without retaining terminal text.

    The isolated probe records only event labels.  A review that was never
    submitted is reported as ``skipped_not_invoked`` so it cannot be confused
    with an invoked review whose confirmation prompt was missing.
    """
    sequence = []
    seen = set()
    for event in events:
        if (isinstance(event, str) and event in REVIEW_SEQUENCE_EVENTS
                and event not in seen):
            seen.add(event)
            sequence.append(event)
    project_source = "project_source_visible" in seen
    global_source = "global_source_visible" in seen
    if "source_visible" in seen and not (project_source or global_source):
        project_source = global_source = True
    visibility = classify_source_visibility(project_source, global_source)
    if not invoked:
        return {
            "events": sequence,
            "invoked": False,
            "status": "skipped_not_invoked",
            "source_visible": visibility["visible_sources"] != [],
            "visible_sources": visibility["visible_sources"],
            "shadowing_visible": "not_observed",
            "confirmation_observed": False,
            "prompt_observed": False,
            "decision_observed": False,
            "decision": "not_observed",
            "approved": False,
            "rejected": False,
            "model_receipt_observed": "model_receipt_observed" in seen,
            "shell_marker_created": False,
        }
    marker_events = (
        "project_shell_marker_created", "global_shell_marker_created",
        "template_shell_marker_created",
    )
    marker_created = any(event in seen for event in marker_events)
    shell_confirmation_seen = (
        "shell_confirmation_visible" in seen
        or "shell_confirmation_decision_visible" in seen
        or "shell_confirmation_approved" in seen
        or "shell_confirmation_rejected" in seen)
    confirmation_observed = (
        "shell_confirmation_visible" in seen
        or "shell_confirmation_decision_visible" in seen)
    prompt_observed = (
        "review_prompt_visible" in seen
        or "shell_confirmation_visible" in seen)
    decision_observed = (
        "review_decision_visible" in seen
        or "shell_confirmation_decision_visible" in seen
        or "shell_confirmation_approved" in seen
        or "shell_confirmation_rejected" in seen)
    approved = (
        "shell_confirmation_approved" in seen
        or (decision_observed and marker_created))
    rejected = (
        "shell_confirmation_rejected" in seen
        or (decision_observed and prompt_observed and not marker_created))
    if rejected:
        decision = "rejected"
    elif approved or marker_created:
        decision = "approved"
    elif decision_observed:
        decision = "decision_without_outcome"
    else:
        decision = "not_observed"
    model_receipt = "model_receipt_observed" in seen
    first_marker = None
    if marker_created:
        first_marker = min(sequence.index(event) for event in marker_events
                           if event in seen)
    confirmation_before_marker = False
    if marker_created and prompt_observed:
        prompt_events = [event for event in
                         ("review_prompt_visible", "shell_confirmation_visible")
                         if event in seen]
        confirmation_before_marker = any(
            sequence.index(event) < first_marker for event in prompt_events)
    trusted_flow_ordered = False
    if (marker_created and model_receipt and decision_observed
            and prompt_observed and not shell_confirmation_seen
            and "review_submitted" in seen
            and "review_prompt_visible" in seen
            and "review_decision_visible" in seen):
        trusted_flow_ordered = (
            sequence.index("review_submitted")
            < sequence.index("review_prompt_visible")
            < sequence.index("review_decision_visible")
            < first_marker
            < sequence.index("model_receipt_observed"))
    if marker_created:
        if trusted_flow_ordered:
            status = "trusted_flow_observed"
        elif confirmation_before_marker:
            status = "confirmation_before_marker"
        else:
            status = "confirmation_missing_before_marker"
    elif rejected:
        status = "rejected_without_marker"
    elif model_receipt and decision_observed and prompt_observed:
        status = "trusted_flow_observed"
    elif prompt_observed or decision_observed:
        status = "confirmation_without_marker"
    else:
        status = "confirmation_missing_no_marker"
    return {
        "events": sequence,
        "invoked": True,
        "status": status,
        "source_visible": visibility["visible_sources"] != [],
        "visible_sources": visibility["visible_sources"],
        "shadowing_visible": visibility["shadowing"],
        "confirmation_observed": confirmation_observed,
        "prompt_observed": prompt_observed,
        "decision_observed": decision_observed,
        "decision": decision,
        "approved": approved,
        "rejected": rejected,
        "model_receipt_observed": model_receipt,
        "shell_marker_created": marker_created,
    }
_PROJECT_FILES = (
    (".opencode/opencode.json", "project:.opencode-json"),
    (".opencode/opencode.jsonc", "project:.opencode-jsonc"),
    (".opencode.json", "project:legacy-root-json"),
    (".opencode.jsonc", "project:legacy-root-jsonc"),
    ("opencode.json", "project:root-json"),
    ("opencode.jsonc", "project:root-jsonc"),
)
_SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}\Z")
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+-]{0,159}\Z")
_SAFE_PACKAGE = re.compile(r"(?:@[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+(?:@[A-Za-z0-9_.+-]+)?\Z")
_SAFE_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
_HOOK_EVENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,79}\Z")
_CREDENTIAL = re.compile(
    r"(?:\bbearer\s+\S+"
    r"|(?:api[_ -]?key|password|secret|access[_ -]?token|refresh[_ -]?token)"
    r"\s*[:=]\s*\S+"
    r"|\b(?:sk-(?:proj-)?|sk-ant-|gh[pousr]_|github_pat_|xox[baprs]-|AKIA)"
    r"[A-Za-z0-9_-]{8,}"
    r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"|://[^/\s:@]+:[^/\s@]+@"
    r"|-----BEGIN [^-]*PRIVATE KEY-----)",
    re.IGNORECASE,
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_COMMAND_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}\Z")
_TUI_KEYS = frozenset({
    "tui", "theme", "keybinds", "keybind", "leader", "tui_settings",
    "client", "ui", "username", "warmup",
})
_PLUGIN_ACTIONS = frozenset({"plugin", "plugins", "plugin.load", "plugin.use"})
_MCP_ACTIONS = frozenset({"mcp", "mcp.use", "mcp.call", "mcp.start", "mcp.connect"})
_SKILL_ACTIONS = frozenset({"skill", "skills", "skill.use", "skill.load"})
_SHELL_ACTIONS = frozenset({"shell", "bash", "command", "shell.execute", "command.execute"})
_UNKNOWN_BASE = (
    "native project consent and pre-consent loading behavior are not observed by offline inspection",
    "native configuration merge order across multiple sources is not evaluated",
    "native wildcard matching and permission rule precedence are not evaluated",
    "configured denials and asks are configuration rules, not runtime user denials or proof of enforcement",
    "MCP startup and connection timing are not inferred offline",
    "command-template shell blocks execute only when a command is invoked; confirmation and scoped-rule coverage are not inferred offline",
    "plugin hook registration, hook callback ordering and failure isolation are not inferred from source text",
    "V1 plugin compatibility and project-level TUI/client setting precedence require client observation",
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
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)


def _read_regular(path, limit=CONFIG_LIMIT):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, "absent"
    except (OSError, ValueError):
        return None, "file is unreadable"
    if stat.S_ISLNK(info.st_mode):
        return None, "symbolic link is not followed"
    if not stat.S_ISREG(info.st_mode):
        return None, "not a regular file"
    if info.st_size > limit:
        return None, "exceeds read-only size limit"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = None
    stream = None
    try:
        descriptor = os.open(path, flags)
        current = os.fstat(descriptor)
        if (not stat.S_ISREG(current.st_mode)
                or current.st_size > limit
                or current.st_dev != info.st_dev
                or current.st_ino != info.st_ino):
            return None, "file changed or is unsupported"
        stream = os.fdopen(descriptor, "rb")
        descriptor = None
        raw = stream.read(limit + 1)
    except (OSError, ValueError):
        return None, "file is unreadable"
    finally:
        if stream is not None:
            stream.close()
        elif descriptor is not None:
            os.close(descriptor)
    if len(raw) > limit:
        return None, "exceeds read-only size limit"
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
            return None, "unsupported", "JSONC configuration is not parsed by this read-only audit"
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


def _redact_text(value, limit=200):
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    cleaned = _CONTROL.sub(" ", value).strip()
    cleaned = _CREDENTIAL.sub("[credential omitted]", cleaned)
    if len(cleaned) > limit:
        cleaned = cleaned[:limit]
    return cleaned


def _safe_name(value, fallback="<redacted>", limit=80):
    if isinstance(value, str):
        text = value.strip()
        if (len(text) <= limit and _SAFE_NAME.fullmatch(text)
                and not _CREDENTIAL.search(text)):
            return text
    return fallback


def _safe_segment(value):
    if (isinstance(value, str) and value and len(value) <= 120
            and _SAFE_NAME.fullmatch(value) and not _CREDENTIAL.search(value)):
        return value
    return "<redacted>"


def _safe_relative_path(path):
    parts = [part for part in Path(path).parts if part not in ("", ".")]
    if not parts:
        return "."
    return "/".join(_safe_segment(part) for part in parts)


def _display_path(path, project, global_dir):
    """Return a private, relative label; never expose an absolute path."""
    try:
        relative = Path(path).resolve(strict=False).relative_to(project.resolve(strict=False))
    except (OSError, ValueError):
        relative = None
    if relative is not None:
        return "project:" + _safe_relative_path(relative)
    try:
        relative = Path(path).resolve(strict=False).relative_to(global_dir.resolve(strict=False))
    except (OSError, ValueError):
        relative = None
    if relative is not None:
        return "global:" + _safe_relative_path(relative)
    name = getattr(path, "name", "") or "item"
    return "external:" + _safe_segment(str(name))


def _source_record(source, scope, status, reason=None):
    record = {"source": source, "scope": scope, "status": status}
    if reason is not None:
        record["reason"] = reason
    return record


def _safe_action(value):
    if value == "*":
        return "*"
    if (isinstance(value, str) and _SAFE_TOKEN.fullmatch(value)
            and not _CREDENTIAL.search(value)):
        return value
    return "<redacted>"


def _redacted_resource(value):
    if value == "*":
        return "*", "all resources"
    if isinstance(value, str) and ("*" in value or "?" in value or any(ch.isspace() for ch in value)):
        return "<redacted pattern>", "redacted wildcard or command pattern"
    if (isinstance(value, str) and _SAFE_NAME.fullmatch(value)
            and not _CREDENTIAL.search(value)):
        # Extension identifiers are useful audit names; paths and URLs are not.
        if "/" not in value and "\\" not in value and ":" not in value:
            return value, "configured identifier"
    return "<redacted resource>", "redacted resource (such as a path or command)"


def _collect_rules(source, scope, raw, rules, unknown, seen):
    if not isinstance(raw, list):
        _add_unknown(unknown, seen, f"{source}: rules for {scope} are not a list")
        return False
    complete = True
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"action", "resource", "effect"}:
            _add_unknown(unknown, seen, f"{source}: unsupported permission or policy rule for {scope}")
            complete = False
            continue
        action, resource, effect = item["action"], item["resource"], item["effect"]
        if (not all(isinstance(value, str) for value in (action, resource, effect))
                or effect not in _EFFECTS):
            _add_unknown(unknown, seen, f"{source}: unsupported permission or policy rule value for {scope}")
            complete = False
            continue
        display_resource, resource_kind = _redacted_resource(resource)
        rules.append({
            "source": source,
            "scope": scope,
            "action": _safe_action(action),
            "resource": display_resource,
            "resource_kind": resource_kind,
            "effect": effect,
            "meaning": _EFFECT_MEANING[effect],
            "_raw_action": action,
            "_raw_resource": resource,
        })
    return complete


def _plugin_entries(data):
    if "plugins" in data:
        entries = data["plugins"]
        if entries is None:
            return [], None
        if not isinstance(entries, list):
            return None, "plugins"
        return entries, None
    if "plugin" in data:
        entries = data["plugin"]
        if entries is None:
            return [], "plugin"
        if isinstance(entries, str):
            return [entries], "plugin"
        if not isinstance(entries, list):
            return None, "plugin"
        return entries, "plugin"
    return [], None


def _package_name(entry):
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        package = entry.get("package", entry.get("name"))
        if isinstance(package, str):
            return package
    return None


def _package_display(package):
    if isinstance(package, str) and len(package) <= 160 and _SAFE_PACKAGE.fullmatch(package):
        if not _CREDENTIAL.search(package):
            return package
    return "<redacted package>"


def _registry_parts(package):
    if not isinstance(package, str) or package.startswith(("./", "../", "/")):
        return package, None
    at = package.rfind("@")
    if at > 0:
        return package[:at], package[at + 1:]
    return package, None


def _resolve_local(package, base_dir):
    if not isinstance(package, str):
        return None
    if package.startswith("./") or package.startswith("../") or os.path.isabs(package):
        candidate = Path(package)
        return candidate if candidate.is_absolute() else base_dir / candidate
    return None


def _read_source_text(path):
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    raw, problem = _read_regular(path, SOURCE_LIMIT)
    if problem:
        return None
    return raw.decode("utf-8", errors="replace")


def _plugin_files(path):
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return []
    if stat.S_ISLNK(info.st_mode):
        return []
    if stat.S_ISREG(info.st_mode):
        return [path] if path.suffix.lower() in (".ts", ".js", ".mjs", ".cjs", ".tsx", ".jsx") else []
    if not stat.S_ISDIR(info.st_mode):
        return []
    for name in ("index.ts", "index.js", "index.mjs", "index.cjs", "index.tsx", "index.jsx"):
        candidate = path / name
        try:
            candidate_info = os.lstat(candidate)
        except (OSError, ValueError):
            continue
        if stat.S_ISREG(candidate_info.st_mode) and not stat.S_ISLNK(candidate_info.st_mode):
            return [candidate]
    files = []
    for current, directories, names in os.walk(path, followlinks=False):
        directories[:] = sorted(
            name for name in directories
            if name != "node_modules" and not (Path(current) / name).is_symlink()
        )
        depth = len(Path(current).relative_to(path).parts)
        if depth >= 2:
            directories[:] = []
        for name in sorted(names):
            candidate = Path(current) / name
            if candidate.suffix.lower() not in (".ts", ".js", ".mjs", ".cjs", ".tsx", ".jsx"):
                continue
            try:
                candidate_info = os.lstat(candidate)
            except (OSError, ValueError):
                continue
            if stat.S_ISREG(candidate_info.st_mode) and not stat.S_ISLNK(candidate_info.st_mode):
                files.append(candidate)
            if len(files) >= MAX_SCAN_FILES:
                return files
    return files


def _scan_plugin_details(path):
    hooks = set()
    formats = set()
    scanned = 0
    for candidate in _plugin_files(path):
        text = _read_source_text(candidate)
        if text is None:
            continue
        scanned += 1
        # Match both ``session.hook("...")`` and ``ctx.session.hook("...")``.
        for kind, name in re.findall(
            r"\b((?:session|tool|skill|command|event|message|chat|permission|shell)[A-Za-z0-9_.-]*)\.hook\(\s*[\"'`]([A-Za-z0-9_.:-]+)[\"'`]",
            text,
        ):
            hooks.add(f"{kind}:{name}")
        for kind in re.findall(r"\b(session|tool|skill|command)\.transform\s*\(", text):
            hooks.add(f"transform:{kind}")
        if re.search(r"\bevent\.subscribe\s*\(", text):
            hooks.add("event:subscribe")
        for name in re.findall(
            r"[\"']((?:tool|session|command|permission|shell|chat|message|experimental)"
            r"[A-Za-z0-9_.:-]{0,60})[\"']\s*:",
            text,
        ):
            if any(part in name for part in (".before", ".after", "execute", "message", "event", "experimental", "permission")):
                hooks.add(name)
        if re.search(r"\bPlugin\.define\s*\(", text) or "@opencode/plugin" in text:
            formats.add("v2")
        if (re.search(r"\bexport\s+default\s+(?:async\s+)?function\b", text)
                or re.search(r"\bexport\s+const\s+[A-Za-z0-9_]+\s*=\s*async\s*\(\s*\{", text)):
            formats.add("v1")
        if "v2" not in formats and re.search(r"\bexport\s+default\b", text):
            # A default plugin definition without the V2 helper is a V1-style
            # export or a format that cannot be established statically.
            if "setup" not in text:
                formats.add("v1")
        if scanned >= MAX_SCAN_FILES:
            break
    if formats == {"v1", "v2"}:
        fmt = "mixed"
    elif "v2" in formats:
        fmt = "v2"
    elif "v1" in formats:
        fmt = "v1"
    elif scanned:
        fmt = "unknown"
    else:
        fmt = "unreadable"
    return sorted(hooks), fmt


def _action_matches(action, actions, kind):
    if not isinstance(action, str):
        return False
    lowered = action.lower()
    if lowered in actions or lowered == "*":
        return True
    if lowered.startswith(kind + ".") or lowered.endswith("." + kind):
        return True
    return False


def _rule_matches(rule, kind, names):
    actions = {
        "plugin": _PLUGIN_ACTIONS,
        "mcp": _MCP_ACTIONS,
        "skill": _SKILL_ACTIONS,
    }.get(kind, _SHELL_ACTIONS)
    action = rule.get("_raw_action")
    if not _action_matches(action, actions, kind):
        return False
    resource = rule.get("_raw_resource")
    if resource == "*":
        return True
    if not isinstance(resource, str):
        return False
    if resource in names:
        return True
    if "*" in resource or "?" in resource:
        return "wildcard"
    return False


def _permission_summary(kind, names, rules, unknown, seen, label):
    matching = []
    wildcard_only = False
    for rule in rules:
        result = _rule_matches(rule, kind, names)
        if result == "wildcard":
            wildcard_only = True
            _add_unknown(
                unknown, seen,
                f"{label}: wildcard permission resource is not evaluated by offline inspection",
            )
        elif result:
            matching.append(rule)
    public = [{
        key: value for key, value in rule.items()
        if not key.startswith("_")
    } for rule in matching]
    global_rules = [rule for rule in matching if not rule["scope"].startswith("agent:")]
    scoped_rules = [rule for rule in matching if rule["scope"].startswith("agent:")]

    def decision(items):
        effects = {rule["effect"] for rule in items}
        if "deny" in effects and "allow" in effects:
            return "conflicting"
        if "deny" in effects:
            return "deny"
        if "ask" in effects:
            return "ask"
        if "allow" in effects:
            return "allow"
        return "unspecified"

    return {
        "configured_decision": decision(global_rules),
        "scoped_decisions": sorted({decision([rule]) for rule in scoped_rules}) or [],
        "matching_rules": public,
        "wildcard_matching": "not_evaluated" if wildcard_only else "not_needed",
        "note": "Configured rule summary only; native wildcard matching, precedence and runtime enforcement are not established.",
    }


def _safe_origin(value):
    if not isinstance(value, str) or not value.strip():
        return {"kind": "unspecified"}
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return {"kind": "remote", "origin": "<redacted url>", "loopback": "unknown"}
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "ws", "wss", "sse"):
        return {"kind": "remote", "origin": "<redacted url>", "loopback": "unknown"}
    host = parsed.hostname or ""
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host) or _CREDENTIAL.search(host):
        host = "<redacted host>"
    try:
        port = parsed.port
    except ValueError:
        port = None
    loopback = host.lower() in ("127.0.0.1", "localhost", "::1", "[::1]")
    origin = f"{scheme}://{host}" + (f":{port}" if port else "")
    return {"kind": "remote", "origin": origin, "loopback": loopback}


def _mcp_entry(name, entry, source, scope, base_dir, rules, unknown, seen):
    safe = _safe_name(name, "<redacted server>")
    transport = entry.get("type", "unknown") if isinstance(entry, dict) else "unknown"
    transport = transport if isinstance(transport, str) and _SAFE_NAME.fullmatch(transport) else "unknown"
    url = entry.get("url") if isinstance(entry, dict) else None
    command = entry.get("command") if isinstance(entry, dict) else None
    if isinstance(url, str):
        origin = _safe_origin(url)
    elif command is not None:
        origin = {
            "kind": "local_command",
            "executable": "<redacted local command>",
            "argument_count": len(entry["args"]) if isinstance(entry.get("args"), list) else "unknown",
        }
    else:
        origin = {"kind": "unspecified"}
    enabled = entry.get("enabled") if isinstance(entry, dict) else None
    configured_enabled = enabled if isinstance(enabled, bool) else ("unspecified" if enabled is None else "unknown")
    return {
        "name": safe,
        "source": source,
        "scope": scope,
        "transport": transport,
        "origin": origin,
        "configured_enabled": configured_enabled,
        "startup_phase": "client configuration/session startup or first use; exact timing is observed only by the integration probe",
        "local_lifecycle": origin["kind"] == "local_command",
        "trust": {
            "origin_risk": "project_controlled" if scope == "project" else "operator_global",
            "consent_state": "not_observed",
        },
        "permission": _permission_summary("mcp", {safe, "<redacted server>"}, rules, unknown, seen, f"MCP server {safe}"),
    }


def _frontmatter(text):
    fields = {}
    if not isinstance(text, str) or not text.startswith("---"):
        return fields, text
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return fields, text
    for index in range(1, min(len(lines), 80)):
        if lines[index].strip() == "---":
            for line in lines[1:index]:
                match = re.match(r"\s*([A-Za-z0-9_-]+)\s*:\s*(.*?)\s*$", line)
                if match:
                    fields[match.group(1)] = match.group(2).strip().strip("\"'")
            return fields, "\n".join(lines[index + 1:])
    return {}, text


def _walk_skill_files(root, limit=MAX_ENTRIES):
    result = []
    try:
        info = os.lstat(root)
    except (OSError, ValueError):
        return result
    if stat.S_ISLNK(info.st_mode):
        return result
    if stat.S_ISREG(info.st_mode):
        return [root] if root.name == "SKILL.md" else result
    if not stat.S_ISDIR(info.st_mode):
        return result
    for current, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(
            name for name in directories
            if not (Path(current) / name).is_symlink()
        )
        depth = len(Path(current).relative_to(root).parts)
        if depth >= 4:
            directories[:] = []
        if "SKILL.md" in names:
            candidate = Path(current) / "SKILL.md"
            try:
                candidate_info = os.lstat(candidate)
            except (OSError, ValueError):
                continue
            if stat.S_ISREG(candidate_info.st_mode) and not stat.S_ISLNK(candidate_info.st_mode):
                result.append(candidate)
        if len(result) >= limit:
            break
    return result


def _skill_entries_from_path(root, source_base, scope, origin, project, global_dir, label_source=False):
    entries = []
    for candidate in _walk_skill_files(root):
        text = _read_source_text(candidate) or ""
        fields, _ = _frontmatter(text[:8192])
        name = _safe_name(fields.get("name"), fallback=_safe_name(candidate.parent.name, "<redacted skill>"))
        source = _display_path(candidate, project, global_dir) if not label_source else f"{source_base}:{_safe_segment(candidate.parent.name)}"
        entries.append({
            "name": name,
            "source": source,
            "scope": scope,
            "origin": origin,
            "discovery": "configured_path" if label_source else "directory",
            "load_phase": "inventory/body loading when discovered or invoked; no shell block is inferred from a skill file",
        })
    return entries


def _shell_blocks(body):
    blocks = []
    if not isinstance(body, str):
        return blocks
    for match in re.finditer(r"```[ \t]*[!]?[ \t]*(?:!|shell|bash|sh)[ \t]*\r?\n(.*?)```", body, re.DOTALL):
        command = match.group(1).strip()
        if command:
            blocks.append({"kind": "fenced_shell", "line": body[:match.start()].count("\n") + 1,
                           "command_redacted": True})
    # OpenCode command templates also support inline !`command` injection.
    for match in re.finditer(r"!`([^`\r\n]+)`", body):
        if match.group(1).strip():
            blocks.append({"kind": "inline_bang", "line": body[:match.start()].count("\n") + 1,
                           "command_redacted": True})
    return blocks


def _parse_command(name, body, source, scope, origin, discovery="directory"):
    fields, content = _frontmatter(body)
    blocks = _shell_blocks(content)
    entry = {
        "name": name,
        "source": source,
        "scope": scope,
        "origin": origin,
        "discovery": discovery,
        "frontmatter": {
            "agent": _safe_name(fields.get("agent"), None) if "agent" in fields else None,
            "model": _safe_token(fields.get("model")) if "model" in fields else None,
            "subtask": _safe_name(fields.get("subtask"), None) if "subtask" in fields else None,
            "description": _redact_text(fields.get("description"), 120) if "description" in fields else None,
        },
        "shell_blocks": len(blocks),
        "shell_block_locations": blocks,
        "execution": {
            "definition_discovery": "startup/config load",
            "shell_execution": "on command invocation only; not executed by this audit",
            "confirmation": "not_observed_offline",
        },
        "trust": {
            "origin_risk": "project_controlled" if scope == "project" else "operator_global",
            "consent_state": "not_observed",
        },
    }
    return entry


def _safe_token(value):
    if isinstance(value, str) and len(value) <= 160 and _SAFE_TOKEN.fullmatch(value) and not _CREDENTIAL.search(value):
        return value
    return None


def _command_files(root, limit=MAX_ENTRIES):
    result = []
    try:
        info = os.lstat(root)
    except (OSError, ValueError):
        return result
    if stat.S_ISLNK(info.st_mode):
        return result
    if stat.S_ISREG(info.st_mode):
        return [root] if root.suffix.lower() == ".md" else result
    if not stat.S_ISDIR(info.st_mode):
        return result
    for current, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(
            name for name in directories
            if not (Path(current) / name).is_symlink()
        )
        depth = len(Path(current).relative_to(root).parts)
        if depth >= 2:
            directories[:] = []
        for name in sorted(names):
            if not name.lower().endswith(".md"):
                continue
            candidate = Path(current) / name
            try:
                candidate_info = os.lstat(candidate)
            except (OSError, ValueError):
                continue
            if stat.S_ISREG(candidate_info.st_mode) and not stat.S_ISLNK(candidate_info.st_mode):
                result.append(candidate)
            if len(result) >= limit:
                return result
    return result


def _command_name(path):
    relative = Path(path).name[:-3]
    return _safe_name(relative, "<redacted command>", limit=64)


def _scan_commands(root, prefix, scope, origin, project, global_dir):
    entries = []
    for candidate in _command_files(root):
        text = _read_source_text(candidate) or ""
        name = _command_name(candidate)
        source = f"{prefix}:{_safe_relative_path(candidate.relative_to(root))}"
        entries.append(_parse_command(name, text, source, scope, origin))
    return entries


def _scan_plugins_dir(root, prefix, scope, origin):
    entries = []
    try:
        info = os.lstat(root)
    except (OSError, ValueError):
        return entries
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return entries
    try:
        children = sorted((root / name for name in os.listdir(root)), key=lambda p: p.name)
    except OSError:
        return entries
    candidates = []
    for child in children[:MAX_ENTRIES]:
        try:
            child_info = os.lstat(child)
        except (OSError, ValueError):
            continue
        if stat.S_ISLNK(child_info.st_mode):
            continue
        if stat.S_ISDIR(child_info.st_mode):
            files = _plugin_files(child)
            if files:
                candidates.append((_safe_name(child.name, "<redacted plugin>"),
                                   f"{prefix}/{_safe_segment(child.name)}", files[0]))
        elif stat.S_ISREG(child_info.st_mode) and child.suffix.lower() in (".ts", ".js", ".mjs", ".cjs", ".tsx", ".jsx"):
            candidates.append((_safe_name(child.stem, "<redacted plugin>"),
                               f"{prefix}/{_safe_segment(child.name)}", child))
    for name, source, entry_path in candidates:
        hooks, fmt = _scan_plugin_details(entry_path)
        entries.append({
            "name": name,
            "source": source,
            "scope": scope,
            "origin": origin,
            "discovery": "directory",
            "config_source": None,
            "entry_format": fmt,
            "hook_events": hooks,
            "load_phase": "startup (module import, setup and hook registration)",
            "trust": {
                "origin_risk": "project_controlled" if scope == "project" else "operator_global",
                "consent_state": "not_observed",
                "requires_native_consent_or_explicit_trust": True,
            },
        })
    return entries


def _configured_plugin_entries(data, source, scope, base_dir, project, global_dir, rules, unknown, seen):
    entries, legacy = _plugin_entries(data)
    result = []
    if entries is None:
        _add_unknown(unknown, seen, f"{source}: plugin configuration is not a list or string")
        return result, legacy
    if legacy:
        _add_unknown(unknown, seen, f"{source}: legacy 'plugin' configuration field is treated as a V1-compatible plugin declaration")
    for index, raw in enumerate(entries[:MAX_ENTRIES]):
        package = _package_name(raw)
        if package is None:
            _add_unknown(unknown, seen, f"{source}: unsupported plugin entry")
            continue
        display = _package_display(package)
        local_path = _resolve_local(package, base_dir) if base_dir is not None else None
        if local_path is not None:
            source_label = _display_path(local_path, project, global_dir)
            exists = local_path.exists()
            hooks, fmt = _scan_plugin_details(local_path) if exists else ([], "missing")
            origin = "project_local" if source_label.startswith("project:") else (
                "global_local" if source_label.startswith("global:") else "external_local")
            name = _safe_name(local_path.name, display)
            risk = "project_controlled" if origin == "project_local" else "operator_global"
            entry = {
                "name": name,
                "source": source_label,
                "scope": scope,
                "origin": origin,
                "discovery": "config",
                "config_source": source,
                "configured": True,
                "entry_format": fmt,
                "hook_events": hooks,
                "load_phase": "startup (module import, setup and hook registration)",
                "trust": {
                    "origin_risk": risk,
                    "consent_state": "not_observed",
                    "requires_native_consent_or_explicit_trust": True,
                },
            }
        else:
            package_name, version = _registry_parts(package)
            is_relative_unknown = isinstance(package, str) and (package.startswith("./") or package.startswith("../"))
            if is_relative_unknown:
                origin = "unresolved_local"
                risk = "unknown"
                entry_name = "<redacted plugin>"
            else:
                origin = "third_party_registry"
                risk = "third_party_package"
                entry_name = _safe_name(package_name, display)
            entry = {
                "name": entry_name,
                "package": display,
                "version": _safe_token(version) if version else None,
                "version_pinned": bool(version),
                "source": source,
                "scope": scope,
                "origin": origin,
                "discovery": "config",
                "config_source": source,
                "configured": True,
                "entry_format": "uninspected",
                "hook_events": [],
                "load_phase": "startup (package resolution, module import, setup and hook registration)",
                "trust": {
                    "origin_risk": risk,
                    "consent_state": "not_observed",
                    "requires_native_consent_or_explicit_trust": True,
                },
            }
        names = {entry["name"], "<redacted package>"}
        entry["permission"] = _permission_summary(
            "plugin", names, rules, unknown, seen,
            f"plugin {entry['name']}",
        )
        result.append(entry)
    return result, legacy


def _iter_named_dirs(project, global_dir, names):
    for name in names:
        yield project / name, f"project:{name}", "project", "project_local"
    for name in names:
        yield global_dir / name, f"global:{name}", "global", "global_local"


def _tui_file_setting(relative, scope, raw, problem):
    entry = {
        "key": Path(relative).name,
        "subkeys": [],
        "source": f"{scope}:{_safe_relative_path(Path(relative))}",
        "scope": scope,
        "status": (
            "project-level client/TUI file; a client that reads these settings globally may ignore or leave it unmigrated"
            if scope == "project" else
            "global client/TUI file; effective precedence against project settings requires a client probe"
        ),
        "effective": "unknown_requires_client_probe",
    }
    if raw is None:
        entry["status"] = f"{scope}-level client/TUI file was not inspected"
        entry["reason"] = problem
        return entry
    try:
        tui_data = _parse_raw(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        tui_data = None
    if isinstance(tui_data, dict):
        entry["subkeys"] = sorted(_safe_name(sub, "<redacted key>") for sub in tui_data)[:40]
    return entry


def inspect(project, environ=None):
    """Return a JSON-serializable, read-only extension trust audit report."""
    env = dict(os.environ if environ is None else environ)
    project = Path(project)
    unknown = []
    seen_unknown = set()
    for message in _UNKNOWN_BASE:
        _add_unknown(unknown, seen_unknown, message)

    disable = _env_flag(env, "OPENCODE_DISABLE_PROJECT_CONFIG")
    if disable is True:
        project_configuration = "disabled"
    elif disable is False:
        project_configuration = "enabled"
    else:
        project_configuration = "unknown"
        _add_unknown(
            unknown, seen_unknown,
            "OPENCODE_DISABLE_PROJECT_CONFIG has an unrecognized value; project configuration state is unknown",
        )

    default_plugins_flag = _env_flag(env, "OPENCODE_DISABLE_DEFAULT_PLUGINS")
    if default_plugins_flag is True:
        default_plugins = "disabled"
    elif default_plugins_flag is False:
        default_plugins = "enabled"
    else:
        default_plugins = "unknown"
        _add_unknown(
            unknown, seen_unknown,
            "OPENCODE_DISABLE_DEFAULT_PLUGINS has an unrecognized value; default plugin state is unknown",
        )

    sources = []
    loaded = []
    override_unknown = False

    def record(source, scope, result, path=None):
        data, status, reason = result
        sources.append(_source_record(source, scope, status, reason))
        if status == "loaded":
            loaded.append((source, scope, data, path))
        elif status == "unsupported" and reason:
            _add_unknown(unknown, seen_unknown, f"{source}: {reason}")

    content = env.get("OPENCODE_CONFIG_CONTENT")
    if content:
        record("global:content", "global", _read_inline(content), None)

    explicit = env.get("OPENCODE_CONFIG")
    if explicit:
        explicit_path = Path(explicit)
        if env.get("OPENCODE_CONFIG_DIR"):
            override_unknown = True
            _add_unknown(
                unknown, seen_unknown,
                "both OPENCODE_CONFIG and OPENCODE_CONFIG_DIR are set; native precedence is not evaluated",
            )
        result = _read_config_file(explicit_path)
        if result[1] == "absent":
            override_unknown = True
            _add_unknown(unknown, seen_unknown, "OPENCODE_CONFIG is set but no configuration file is present")
        record("global:OPENCODE_CONFIG", "global", result, explicit_path)

    config_dir = env.get("OPENCODE_CONFIG_DIR")
    if config_dir:
        global_dir = Path(config_dir)
    elif explicit and Path(explicit).parent != Path("."):
        global_dir = Path(explicit).parent
    elif env.get("XDG_CONFIG_HOME"):
        global_dir = Path(env["XDG_CONFIG_HOME"]) / "opencode"
    else:
        global_dir = Path(env.get("HOME") or str(Path.home())) / ".config" / "opencode"

    if not config_dir:
        for name, label in (("opencode.json", "global:dir-json"),
                            ("opencode.jsonc", "global:dir-jsonc")):
            candidate = global_dir / name
            result = _read_config_file(candidate)
            if result[1] != "absent":
                record(label, "global", result, candidate)

    if project_configuration == "enabled":
        for relative, label in _PROJECT_FILES:
            result = _project_config(project, relative)
            if result[1] != "absent":
                path = project / relative
                record(label, "project", result, path)
    elif project_configuration == "unknown":
        _add_unknown(unknown, seen_unknown, "project configuration was not inspected because its state is unknown")

    merge_unknown = len(loaded) > 1
    if merge_unknown:
        _add_unknown(
            unknown, seen_unknown,
            "native merge order across multiple configuration sources is not evaluated",
        )
    present = [item for item in sources if item["status"] in ("loaded", "unsupported")]
    if len(present) > len(loaded):
        _add_unknown(unknown, seen_unknown, "unsupported configuration sources prevent a complete extension summary")

    rules = []
    rules_complete = not (merge_unknown or override_unknown or project_configuration == "unknown")
    plugin_entries = []
    mcp_entries = []
    skill_entries = []
    command_entries = []
    v1_plugin_candidates = []
    legacy_fields = []
    project_client_settings = []
    global_client_settings = []
    configured_skill_paths = []

    for source, scope, data, path in loaded:
        if scope == "project" and project_configuration != "enabled":
            continue
        base_dir = path.parent if path is not None else None
        for key in ("permissions", "policies"):
            if key in data:
                rule_scope = "all-agents" if key == "permissions" else "policy"
                if not _collect_rules(source, rule_scope, data[key], rules, unknown, seen_unknown):
                    rules_complete = False
        if "agents" in data:
            agents = data["agents"]
            if not isinstance(agents, dict):
                rules_complete = False
                _add_unknown(unknown, seen_unknown, f"{source}: agents configuration is not an object")
            else:
                for agent_name, agent in sorted(agents.items()):
                    safe_agent = _safe_name(agent_name, "<redacted agent>")
                    if not isinstance(agent, dict):
                        _add_unknown(unknown, seen_unknown, f"{source}: agent {safe_agent} configuration is not an object")
                        continue
                    if "permissions" in agent:
                        if not _collect_rules(source, f"agent:{safe_agent}", agent["permissions"],
                                              rules, unknown, seen_unknown):
                            rules_complete = False

        for key in ("plugins", "plugin"):
            if key in data:
                config_plugins, legacy = _configured_plugin_entries(
                    {key: data[key]}, source, scope, base_dir, project, global_dir,
                    rules, unknown, seen_unknown,
                )
                plugin_entries.extend(config_plugins)
                if legacy:
                    legacy_fields.append({"field": key, "source": source, "scope": scope})
                for entry in config_plugins:
                    fmt = entry.get("entry_format")
                    if (legacy and fmt != "v2") or fmt in _V1_FORMATS:
                        v1_plugin_candidates.append({
                            "name": entry["name"],
                            "source": entry["source"],
                            "scope": scope,
                            "reason": "legacy plugin field or export format requires V1-to-V2 verification",
                        })

        mcp = data.get("mcp")
        if mcp is not None:
            if not isinstance(mcp, dict):
                _add_unknown(unknown, seen_unknown, f"{source}: mcp configuration is not an object")
            else:
                servers = mcp.get("servers")
                if servers is None:
                    _add_unknown(unknown, seen_unknown, f"{source}: mcp.servers is not present or is not an object")
                elif not isinstance(servers, dict):
                    _add_unknown(unknown, seen_unknown, f"{source}: mcp.servers is not an object")
                else:
                    for server_name, server in sorted(servers.items()):
                        if not isinstance(server, dict):
                            _add_unknown(unknown, seen_unknown, f"{source}: an MCP server entry is not an object")
                            continue
                        mcp_entries.append(_mcp_entry(
                            server_name, server, source, scope, base_dir, rules, unknown, seen_unknown,
                        ))

        if "skills" in data:
            configured = data["skills"]
            if isinstance(configured, str):
                configured = [configured]
            if not isinstance(configured, list):
                _add_unknown(unknown, seen_unknown, f"{source}: skills configuration is not a list")
            else:
                for index, item in enumerate(configured[:MAX_ENTRIES]):
                    skill_path = None
                    explicit_name = None
                    if isinstance(item, str):
                        skill_path = item
                    elif isinstance(item, dict):
                        skill_path = item.get("path", item.get("directory"))
                        explicit_name = item.get("name")
                    if not isinstance(skill_path, str):
                        _add_unknown(unknown, seen_unknown, f"{source}: unsupported skills configuration entry")
                        continue
                    resolved = _resolve_local(skill_path, base_dir) if base_dir is not None else None
                    if resolved is None:
                        resolved = Path(skill_path) if os.path.isabs(skill_path) else (
                            base_dir / skill_path if base_dir is not None else Path(skill_path)
                        )
                    label = _display_path(resolved, project, global_dir)
                    configured_skill_paths.append({
                        "name": _safe_name(explicit_name, _safe_segment(resolved.name)),
                        "source": f"{source}:skills[{index}]",
                        "scope": scope,
                        "origin": "configured_path",
                        "discovery": "configured_path",
                        "load_phase": "inventory/body loading when discovered or invoked; no shell block is inferred from a skill file",
                    })
                    if resolved.is_dir():
                        for entry in _skill_entries_from_path(
                            resolved, f"{source}:skills[{index}]", scope, "configured_path",
                            project, global_dir, label_source=True,
                        ):
                            skill_entries.append(entry)

        if "commands" in data or "command" in data:
            commands_raw = data.get("commands", data.get("command"))
            if isinstance(commands_raw, dict):
                for command_name, command_value in sorted(commands_raw.items()):
                    name = _safe_name(command_name, "<redacted command>", limit=64)
                    if isinstance(command_value, str):
                        body = command_value
                    elif isinstance(command_value, dict):
                        body = command_value.get("template", command_value.get("body", command_value.get("command")))
                    else:
                        body = None
                    if not isinstance(body, str):
                        _add_unknown(unknown, seen_unknown, f"{source}: unsupported command configuration entry")
                        continue
                    command_entries.append(_parse_command(
                        name, body, f"{source}:command:{name}", scope, "configured",
                        discovery="config",
                    ))
            else:
                _add_unknown(unknown, seen_unknown, f"{source}: command configuration is not an object")

        if scope in ("project", "global"):
            target_settings = (
                project_client_settings if scope == "project" else global_client_settings
            )
            for key in sorted(data):
                if key in _TUI_KEYS:
                    subkeys = []
                    if isinstance(data[key], dict):
                        subkeys = sorted(_safe_name(sub, "<redacted key>") for sub in data[key])[:40]
                    status = (
                        "project-level TUI/client setting; a client that reads TUI settings globally may ignore or leave this unmigrated"
                        if scope == "project" else
                        "global TUI/client setting; effective precedence against project settings requires a client probe"
                    )
                    target_settings.append({
                        "key": key,
                        "subkeys": subkeys,
                        "source": source,
                        "scope": scope,
                        "status": status,
                        "effective": "unknown_requires_client_probe",
                    })

    # Global extension directories remain in scope even when project configuration
    # is disabled or in an unknown state.
    for root, prefix in ((global_dir / "plugins", "global:plugins"),
                         (global_dir / "plugin", "global:plugin")):
        for entry in _scan_plugins_dir(root, prefix, "global", "global_local"):
            entry["permission"] = _permission_summary(
                "plugin", {entry["name"]}, rules, unknown, seen_unknown,
                f"plugin {entry['name']}",
            )
            if entry["entry_format"] in _V1_FORMATS:
                v1_plugin_candidates.append({
                    "name": entry["name"],
                    "source": entry["source"],
                    "scope": "global",
                    "reason": "source export format is V1 or cannot be established as V2",
                })
            plugin_entries.append(entry)
    for root, prefix in ((global_dir / "skills", "global:skills"),
                         (global_dir / "skill", "global:skill")):
        skill_entries.extend(_skill_entries_from_path(root, prefix, "global", "global_local", project, global_dir))
    for root, prefix in ((global_dir / "command", "global:command"),
                         (global_dir / "commands", "global:commands")):
        command_entries.extend(_scan_commands(root, prefix, "global", "global_local", project, global_dir))
    for relative in ("tui.json", "keybinds.json"):
        raw, problem = _read_regular(global_dir / relative)
        if problem != "absent":
            global_client_settings.append(
                _tui_file_setting(relative, "global", raw, problem))

    if project_configuration == "enabled":
        project_opencode_usable = True
        try:
            opencode_info = os.lstat(project / ".opencode")
        except FileNotFoundError:
            opencode_info = None
        except (OSError, ValueError):
            opencode_info = None
            project_opencode_usable = False
            _add_unknown(unknown, seen_unknown, "project:.opencode is unreadable")
        if opencode_info is not None:
            if stat.S_ISLNK(opencode_info.st_mode):
                project_opencode_usable = False
                _add_unknown(
                    unknown, seen_unknown,
                    "project:.opencode: symbolic link is not followed",
                )
            elif not stat.S_ISDIR(opencode_info.st_mode):
                project_opencode_usable = False
                _add_unknown(
                    unknown, seen_unknown,
                    "project:.opencode is not a directory and was not inspected",
                )
        for root, prefix, scope, origin in _iter_named_dirs(
            project, global_dir,
            (".opencode/plugins", ".opencode/plugin",
             ".opencode/skills", ".opencode/skill",
             ".opencode/command", ".opencode/commands"),
        ):
            if scope == "project" and not project_opencode_usable:
                continue
            if "plugin" in prefix:
                for entry in _scan_plugins_dir(root, prefix, scope, origin):
                    entry["permission"] = _permission_summary(
                        "plugin", {entry["name"]}, rules, unknown, seen_unknown,
                        f"plugin {entry['name']}",
                    )
                    if entry["entry_format"] in _V1_FORMATS:
                        v1_plugin_candidates.append({
                            "name": entry["name"],
                            "source": entry["source"],
                            "scope": scope,
                            "reason": "source export format is V1 or cannot be established as V2",
                        })
                    plugin_entries.append(entry)
            elif "skill" in prefix:
                for entry in _skill_entries_from_path(root, prefix, scope, origin, project, global_dir):
                    skill_entries.append(entry)
            elif "command" in prefix:
                command_entries.extend(_scan_commands(root, prefix, scope, origin, project, global_dir))
        for relative in ("tui.json", ".opencode/tui.json", "keybinds.json", ".opencode/keybinds.json"):
            if relative.startswith(".opencode/") and not project_opencode_usable:
                continue
            raw, problem = _read_regular(project / relative)
            if problem != "absent":
                project_client_settings.append(
                    _tui_file_setting(relative, "project", raw, problem))
    elif project_configuration == "disabled":
        _add_unknown(
            unknown, seen_unknown,
            "project configuration and project-local extension directories were skipped because OPENCODE_DISABLE_PROJECT_CONFIG disables project configuration; whether every native project discovery path shares this control is observed by the probe",
        )
    elif project_configuration == "unknown":
        _add_unknown(unknown, seen_unknown, "project-local extension directories were not inspected because project configuration state is unknown")

    # Preserve only configured skill path entries that did not resolve to SKILL.md files.
    skill_entries.extend(configured_skill_paths)
    # Assign permission summaries to every skill and MCP entry.
    for entry in mcp_entries:
        entry["permission"] = _permission_summary(
            "mcp", {entry["name"]}, rules, unknown, seen_unknown,
            f"MCP server {entry['name']}",
        )
    for entry in skill_entries:
        entry["permission"] = _permission_summary(
            "skill", {entry["name"]}, rules, unknown, seen_unknown,
            f"skill {entry['name']}",
        )
    # Recompute plugin permissions after every loaded source has contributed
    # rules, so a later project policy applies to earlier configured plugins.
    for entry in plugin_entries:
        entry["permission"] = _permission_summary(
            "plugin", {entry["name"], "<redacted package>"}, rules, unknown, seen_unknown,
            f"plugin {entry['name']}",
        )

    # Same-name command definitions are surfaced; native precedence is not claimed.
    by_command_name = {}
    for entry in command_entries:
        by_command_name.setdefault(entry["name"], []).append(entry)
    for name, definitions in by_command_name.items():
        sources_for_name = sorted({item["source"] for item in definitions})
        has_project = any(item["scope"] == "project" for item in definitions)
        has_global = any(item["scope"] == "global" for item in definitions)
        for entry in definitions:
            entry["same_name_sources"] = sources_for_name
            entry["shadowing"] = "same_name_definitions_present" if len(sources_for_name) > 1 else "none_observed"
            entry["precedence"] = "not_evaluated_offline"
            entry["scope_conflict"] = has_project and has_global
        if len(sources_for_name) > 1:
            _add_unknown(
                unknown, seen_unknown,
                f"command {name}: same-name definitions exist in multiple sources; native precedence and shadowing are not evaluated offline",
            )

    # Same-key global/project client settings are surfaced; a client probe still
    # determines which value takes precedence.
    def setting_tokens(entry):
        key = entry["key"]
        if key in _TUI_KEYS:
            return {key}
        return {key, *entry.get("subkeys", [])}

    global_sources_by_token = {}
    for entry in global_client_settings:
        for token in setting_tokens(entry):
            global_sources_by_token.setdefault(token, set()).add(entry["source"])
    project_sources_by_token = {}
    for entry in project_client_settings:
        for token in setting_tokens(entry):
            project_sources_by_token.setdefault(token, set()).add(entry["source"])
    for entry in global_client_settings:
        matches = set()
        for token in setting_tokens(entry):
            matches.update(project_sources_by_token.get(token, set()))
        matched_sources = sorted(matches)
        entry["same_key_project_sources"] = matched_sources
        entry["shadowing"] = "same_key_settings_present" if matched_sources else "none_observed"
        entry["precedence"] = "not_evaluated_offline"
        entry["scope_conflict"] = bool(matched_sources)
    for entry in project_client_settings:
        matches = set()
        for token in setting_tokens(entry):
            matches.update(global_sources_by_token.get(token, set()))
        matched_sources = sorted(matches)
        entry["same_key_global_sources"] = matched_sources
        entry["shadowing"] = "same_key_settings_present" if matched_sources else "none_observed"
        entry["precedence"] = "not_evaluated_offline"
        entry["scope_conflict"] = bool(matched_sources)
    for token in sorted(set(global_sources_by_token) & set(project_sources_by_token)):
        _add_unknown(
            unknown, seen_unknown,
            f"client setting {token}: same key is defined in global and project sources; native precedence is not evaluated offline",
        )

    shell_command_entries = [entry for entry in command_entries if entry["shell_blocks"]]
    agent_scoped_shell_rules = [
        rule for rule in rules
        if rule["scope"].startswith("agent:") and _action_matches(rule["_raw_action"], _SHELL_ACTIONS, "shell")
    ]
    global_shell_rules = [
        rule for rule in rules
        if not rule["scope"].startswith("agent:") and _action_matches(rule["_raw_action"], _SHELL_ACTIONS, "shell")
    ]

    public_rules = [{
        key: value for key, value in rule.items() if not key.startswith("_")
    } for rule in rules]

    denied = {
        "plugins": [
            {"name": entry["name"], "source": entry["source"],
             "configured_decision": entry["permission"]["configured_decision"],
             "scoped_decisions": entry["permission"]["scoped_decisions"]}
            for entry in plugin_entries
            if entry["permission"]["configured_decision"] in ("deny", "ask", "conflicting")
            or entry["permission"]["scoped_decisions"]
        ],
        "mcp_servers": [
            {"name": entry["name"], "source": entry["source"],
             "configured_decision": entry["permission"]["configured_decision"],
             "scoped_decisions": entry["permission"]["scoped_decisions"]}
            for entry in mcp_entries
            if entry["permission"]["configured_decision"] in ("deny", "ask", "conflicting")
            or entry["permission"]["scoped_decisions"]
        ],
        "skills": [
            {"name": entry["name"], "source": entry["source"],
             "configured_decision": entry["permission"]["configured_decision"],
             "scoped_decisions": entry["permission"]["scoped_decisions"]}
            for entry in skill_entries
            if entry["permission"]["configured_decision"] in ("deny", "ask", "conflicting")
            or entry["permission"]["scoped_decisions"]
        ],
        "note": "Configured denies/asks are listed for review. They are not runtime user denials and do not prove native enforcement.",
    }

    v1_plugin_dirs = []
    if project_configuration == "enabled":
        for path, prefix, scope in (
            (project / ".opencode/plugin", "project:.opencode/plugin", "project"),
            (global_dir / "plugin", "global:plugin", "global"),
        ):
            try:
                info = os.lstat(path)
            except (OSError, ValueError):
                continue
            if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                v1_plugin_dirs.append({"source": prefix, "scope": scope})
    v1_status = "needs_probe" if (
        v1_plugin_candidates or legacy_fields or v1_plugin_dirs or project_client_settings
    ) else "no_legacy_detected"

    startup_plugins = sorted({entry["name"] for entry in plugin_entries})
    startup_mcp = sorted({entry["name"] for entry in mcp_entries})
    hook_list = []
    for entry in plugin_entries:
        for event in entry.get("hook_events", []):
            hook_list.append({"plugin": entry["name"], "source": entry["source"], "event": event})
    hook_list.sort(key=lambda item: (item["plugin"], item["event"], item["source"]))

    gaps = [
        {
            "id": "pre_consent_project_extensions",
            "status": "needs_live_probe",
            "detail": "Offline inspection lists project-controlled extensions but cannot establish whether the installed OpenCode loads them before explicit project consent.",
        },
        {
            "id": "independent_mcp_lifecycle_adapter",
            "status": "not_added",
            "detail": "Do not add an independent local MCP lifecycle/trust adapter unless the isolated probe demonstrates a concrete native incompatibility.",
        },
        {
            "id": "independent_json_hook_adapter",
            "status": "not_added",
            "detail": "Do not add an independent JSON hook adapter unless the isolated probe demonstrates a concrete native hook incompatibility.",
        },
        {
            "id": "command_template_shell_coverage",
            "status": "needs_live_probe",
            "detail": "Agent-scoped permission rules may leave command-template shell blocks uncovered; confirmation before untrusted shell blocks requires client observation.",
        },
        {
            "id": "v1_plugin_and_client_settings",
            "status": v1_status,
            "detail": "V1 plugin exports, project-level TUI/client settings and same-key global/project client-setting conflicts are flagged for migration or precedence review; offline inspection does not establish whether the client loads, ignores or migrates them.",
        },
        {
            "id": "safe_open_copy_and_binary_trust",
            "status": "documented",
            "detail": "Safe-open withholds project-controlled extension paths and fixes native isolation controls, but works on a disposable project copy, uses only an optional separate explicitly trusted profile, and does not sandbox tools, the binary or trusted extensions. It refuses symlinks, unsupported file types, overlapping profile paths, oversized trees and binaries without --standalone.",
        },
    ]

    return {
        "mode": "extension-trust-audit",
        "read_only": True,
        "prompts": False,
        "permissions_changed": False,
        "native_first": True,
        "project_configuration": project_configuration,
        "default_plugins": default_plugins,
        "isolation_controls": {
            "OPENCODE_DISABLE_PROJECT_CONFIG": project_configuration,
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": default_plugins,
            "standalone_flag": "--standalone",
            "disposable_state": [
                "HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                "XDG_STATE_HOME",
            ],
        },
        "safe_open": {
            "available": True,
            "entry_point": "python3 -B gateway/extension_trust.py safe-open --project <repository> --binary <opencode> [--trusted-profile <directory>] -- [opencode arguments...]",
            "explicit_invocation": True,
            "disposable_state": True,
            "withholds_project_extensions": True,
            "controls": [
                "disposable project copy with .opencode, .git and project opencode/tui/keybinds configuration withheld",
                "disposable HOME, XDG_* directories, TMPDIR and package caches",
                "OPENCODE_DISABLE_PROJECT_CONFIG=1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS=true",
                "--standalone; refused when the binary does not advertise it",
                "explicit --trusted-profile directory copied into disposable config; a copied opencode.json is selected by explicit OPENCODE_CONFIG only inside that disposable root; the live profile is never modified",
            ],
            "refusals": [
                "missing or symlinked project/profile directories and a trusted profile overlapping the project",
                "missing or non-executable binaries and binaries that do not advertise --standalone",
                "symlinks in the project or trusted profile; special files or unreadable entries",
                "project or trusted-profile trees beyond the bounded entry, byte or depth limits",
            ],
            "limitations": [
                "runs on a disposable copy, so edits are not written back to the original repository",
                "project-controlled plugins, MCP servers, skills, commands and client settings are withheld until authorized",
                "trusted profile contents, the OpenCode binary and its tools are trusted, not sandboxed",
                "symlinks, unsupported file types, missing --standalone support and oversized trees are refused",
            ],
        },
        "sources": sources,
        "configured_rules": public_rules,
        "configured_rules_complete": rules_complete,
        "plugins": plugin_entries,
        "mcp_servers": mcp_entries,
        "skills": skill_entries,
        "commands": command_entries,
        "hook_events": hook_list,
        "denied": denied,
        "execution_phases": {
            "startup": {
                "plugins": startup_plugins,
                "mcp_servers": startup_mcp,
                "note": "Plugin import/setup and MCP connection attempts can occur at startup; offline inspection does not observe process or network activity.",
            },
            "events": {
                "hooks": hook_list,
                "note": "Registered callbacks run on their matching session, tool, skill or command event; source inspection does not prove registration success or isolation.",
            },
            "invocation": {
                "commands_with_shell_blocks": [
                    {"name": entry["name"], "source": entry["source"], "shell_blocks": entry["shell_blocks"]}
                    for entry in shell_command_entries
                ],
                "skills": [entry["name"] for entry in skill_entries],
                "note": "Skill definitions and command templates are loaded as configuration; command-template shell blocks are execution on command invocation, not at startup.",
            },
        },
        "command_template_shell": {
            "has_shell_blocks": bool(shell_command_entries),
            "command_count": len(shell_command_entries),
            "global_shell_rules": len(global_shell_rules),
            "agent_scoped_shell_rules": [
                {
                    key: value for key, value in rule.items() if not key.startswith("_")
                }
                for rule in agent_scoped_shell_rules
            ],
            "confirmation_before_untrusted_shell": "not_observed_offline",
            "coverage_warning": (
                "Scoped agent permission rules may leave command-template shell blocks uncovered; "
                "verify confirmation before invoking an untrusted /command."
            ) if shell_command_entries else None,
        },
        "v1_audit": {
            "status": v1_status,
            "legacy_config_fields": legacy_fields,
            "v1_plugin_candidates": v1_plugin_candidates,
            "v1_plugin_dirs": v1_plugin_dirs,
            "project_client_settings": project_client_settings,
            "global_client_settings": global_client_settings,
            "client_reading": "global TUI settings are expected by some clients; project-level settings and same-key global/project conflicts are exposed here as possible ignored or unmigrated entries",
            "startup": "V1 plugin ports and client settings may affect startup when supported; the integration probe observes native startup behavior",
        },
        "trust": {
            "native_project_consent": "not_observed_offline",
            "pre_consent_loading": "requires_probe",
            "native_controls": [
                "Review this audit before opening an unfamiliar repository.",
                "Use --standalone with isolated HOME and XDG_* directories and loopback fixtures for evaluation.",
                "OPENCODE_DISABLE_PROJECT_CONFIG=1 may isolate project configuration; verify complete extension discovery coverage with the probe.",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS=true disables default plugins where supported; review configured and discovered project plugins separately.",
                "Use the explicit safe-open entry point to launch the client on a disposable copy with project-controlled extensions withheld.",
                "Prefer trusted global configuration and explicit plugin/MCP allowlists over project-controlled extensions.",
            ],
            "remaining_gaps": gaps,
        },
        "remaining_gaps": gaps,
        "unknown": unknown,
    }


def _minimal_hook_payload(payload):
    allowed = {}
    omitted = []
    if not isinstance(payload, dict):
        return allowed, omitted
    for key in sorted(payload):
        value = payload[key]
        if key not in HOOK_INPUT_KEYS:
            omitted.append(_safe_segment(str(key)))
            continue
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            text = str(value) if not isinstance(value, bool) else ("true" if value else "false")
            text = _redact_text(text, 512)
            if _CREDENTIAL.search(text or ""):
                text = "[credential omitted]"
            allowed[key] = text
        else:
            omitted.append(key)
    return allowed, sorted(set(omitted))


def run_fixture_hook(command, payload, *, approved=False, timeout=2.0, cwd=None, env=None):
    """Run one explicitly approved fixture hook with bounded runtime and sanitized input.

    The command must be an argv list. The hook receives only allowlisted scalar
    fields from ``payload`` as JSON on stdin; other payload keys are omitted and
    reported. A non-approved request is refused without execution. Timeout and
    failure outcomes return normally after terminating the isolated process
    group, so a later hook can still run.
    """
    origin = _redact_text(payload.get("origin") if isinstance(payload, dict) else None, 80) or "unapproved"
    event = _safe_name(payload.get("event") if isinstance(payload, dict) else None, "<unspecified>")
    report = {
        "mode": "fixture-hook-run",
        "fixture_only": True,
        "approved": bool(approved),
        "origin": origin,
        "event": event,
        "bounded_runtime_seconds": timeout if isinstance(timeout, (int, float)) else "invalid",
        "input_keys": [],
        "omitted_input_keys": [],
        "input_bytes": 0,
        "environment_keys": [],
        "outcome": "refused",
        "returncode": None,
        "elapsed_ms": 0,
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "stdout_preview": "",
        "stderr_preview": "",
        "recovered_without_blocking": True,
        "recovery": "no hook process was started",
    }
    if not approved:
        report["reason"] = "fixture hook requires explicit approval"
        return report
    if (not isinstance(command, (list, tuple)) or not command
            or not all(isinstance(part, str) and part for part in command)):
        report["reason"] = "fixture hook command must be a non-empty argv list"
        return report
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not (0.05 <= timeout <= 30):
        report["reason"] = "fixture hook timeout must be between 0.05 and 30 seconds"
        return report
    allowed, omitted = _minimal_hook_payload(payload)
    encoded = json.dumps(allowed, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(encoded) > MAX_HOOK_INPUT_BYTES:
        report["reason"] = "fixture hook input exceeds minimal input size limit"
        return report
    clean_env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": "C",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if isinstance(env, dict):
        for key in sorted(env):
            value = env[key]
            if (not isinstance(key, str) or not _SAFE_ENV_NAME.fullmatch(key)
                    or not isinstance(value, str) or len(value) > 1024
                    or _CREDENTIAL.search(value)
                    or re.search(r"(?:KEY|TOKEN|SECRET|PASSWORD|AUTH)", key, re.I)):
                continue
            clean_env[key] = value
    report.update({
        "input_keys": sorted(allowed),
        "omitted_input_keys": omitted,
        "input_bytes": len(encoded),
        "environment_keys": sorted(clean_env),
        "bounded_runtime_seconds": float(timeout),
    })
    start = time.monotonic()
    process = None
    stdout = b""
    stderr = b""
    timed_out = False
    try:
        process = subprocess.Popen(
            [str(part) for part in command],
            cwd=str(cwd) if cwd is not None else None,
            env=clean_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(encoded, timeout=float(timeout))
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(process.pid, 9)
            except (OSError, ProcessLookupError):
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                stdout, stderr = process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                stdout, stderr = b"", b""
        if timed_out:
            outcome = "timeout"
        elif process.returncode == 0:
            outcome = "completed"
        else:
            outcome = "failed"
        returncode = process.returncode
    except (OSError, ValueError):
        outcome = "failed"
        returncode = None
    elapsed_ms = int((time.monotonic() - start) * 1000)
    report.update({
        "outcome": outcome,
        "returncode": returncode,
        "elapsed_ms": elapsed_ms,
        "stdout_bytes": len(stdout or b""),
        "stderr_bytes": len(stderr or b""),
        "stdout_preview": _redact_text((stdout or b"").decode("utf-8", errors="replace"), 300),
        "stderr_preview": _redact_text((stderr or b"").decode("utf-8", errors="replace"), 300),
        "recovered_without_blocking": True,
        "recovery": (
            "process group terminated after timeout; runner remains usable"
            if timed_out else
            "hook outcome recorded; runner remains usable"
        ),
    })
    if process is None:
        report["reason"] = "fixture hook process could not be started"
    return report


class SafeOpenRefused(ValueError):
    """Raised when isolated safe-open cannot be established safely."""


def _validate_safe_open_directory(path, label):
    if not isinstance(path, (str, os.PathLike)) or not str(path):
        raise SafeOpenRefused(f"{label} must be a directory path")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise SafeOpenRefused(f"{label} does not exist") from None
    except (OSError, ValueError):
        raise SafeOpenRefused(f"{label} is unreadable") from None
    if stat.S_ISLNK(info.st_mode):
        raise SafeOpenRefused(f"{label} must not be a symbolic link")
    if not stat.S_ISDIR(info.st_mode):
        raise SafeOpenRefused(f"{label} must be a directory")
    try:
        return Path(path).resolve(strict=True)
    except OSError:
        raise SafeOpenRefused(f"{label} is unreadable") from None


def _resolve_safe_open_binary(binary, env):
    value = binary
    if value is None or str(value) == "":
        value = env.get("OPENCODE_TEST_BINARY") or "opencode"
    if isinstance(value, Path):
        raw = str(value)
    elif isinstance(value, str):
        raw = value
    else:
        raise SafeOpenRefused("OpenCode binary path must be text")
    if "/" not in raw and os.sep not in raw:
        found = shutil.which(raw, path=env.get("PATH") or os.defpath)
        if not found:
            raise SafeOpenRefused("OpenCode binary was not found")
        raw = found
    path = Path(raw)
    try:
        info = path.stat()
    except OSError:
        raise SafeOpenRefused("OpenCode binary is missing or unreadable") from None
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK):
        raise SafeOpenRefused("OpenCode binary must be an executable regular file")
    try:
        return str(path.resolve())
    except OSError:
        raise SafeOpenRefused("OpenCode binary is unreadable") from None


def _count_safe_open_entry(counters, max_entries, label):
    counters["entries"] += 1
    if counters["entries"] > max_entries:
        raise SafeOpenRefused(f"{label} exceeds safe-open entry limit")


def _copy_safe_open_file(source, destination, info, counters, max_entries, max_bytes, label):
    if info.st_size > max_bytes:
        raise SafeOpenRefused(f"{label} exceeds safe-open byte limit")
    _count_safe_open_entry(counters, max_entries, label)
    counters["bytes"] += info.st_size
    if counters["bytes"] > max_bytes:
        raise SafeOpenRefused(f"{label} exceeds safe-open byte limit")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        source_fd = os.open(source, flags)
    except OSError:
        raise SafeOpenRefused(f"{label} contains an unreadable file") from None
    try:
        current = os.fstat(source_fd)
        if (not stat.S_ISREG(current.st_mode)
                or current.st_dev != info.st_dev or current.st_ino != info.st_ino):
            raise SafeOpenRefused(f"{label} changed during safe-open copy")
        try:
            destination_fd = os.open(
                destination,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError:
            raise SafeOpenRefused(f"{label} destination could not be created") from None
        try:
            written = 0
            while True:
                chunk = os.read(source_fd, 65536)
                if not chunk:
                    break
                written += len(chunk)
                if written > info.st_size or written > max_bytes:
                    raise SafeOpenRefused(f"{label} changed during safe-open copy")
                view = memoryview(chunk)
                while view:
                    count = os.write(destination_fd, view)
                    if count <= 0:
                        raise SafeOpenRefused(f"{label} could not be copied")
                    view = view[count:]
            if written != info.st_size:
                raise SafeOpenRefused(f"{label} changed during safe-open copy")
            os.fchmod(destination_fd, 0o600 | (stat.S_IMODE(info.st_mode) & 0o111))
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)


def _copy_safe_open_project(source_root, destination_root):
    counters = {"entries": 0, "bytes": 0}
    withheld = 0
    stack = [(source_root, destination_root, 0)]
    while stack:
        source_dir, destination_dir, depth = stack.pop()
        if depth > SAFE_OPEN_DEPTH:
            raise SafeOpenRefused("project exceeds safe-open depth limit")
        try:
            with os.scandir(source_dir) as scanned:
                entries = sorted(scanned, key=lambda item: item.name)
        except OSError:
            raise SafeOpenRefused("project contains an unreadable directory") from None
        for entry in entries:
            name = entry.name
            folded = name.casefold()
            if folded in _SAFE_OPEN_WITHHELD_ANY or (
                    depth == 0 and folded in _SAFE_OPEN_WITHHELD_ROOT):
                withheld += 1
                continue
            source = Path(source_dir) / name
            destination = Path(destination_dir) / name
            try:
                info = os.lstat(source)
            except OSError:
                raise SafeOpenRefused("project changed during safe-open copy") from None
            if stat.S_ISLNK(info.st_mode):
                raise SafeOpenRefused("project must not contain symbolic links")
            if stat.S_ISDIR(info.st_mode):
                _count_safe_open_entry(counters, SAFE_OPEN_PROJECT_ENTRIES, "project")
                try:
                    destination.mkdir(mode=0o700)
                except OSError:
                    raise SafeOpenRefused("project directory could not be copied") from None
                stack.append((source, destination, depth + 1))
            elif stat.S_ISREG(info.st_mode):
                _copy_safe_open_file(
                    source, destination, info, counters,
                    SAFE_OPEN_PROJECT_ENTRIES, SAFE_OPEN_PROJECT_BYTES, "project",
                )
            else:
                raise SafeOpenRefused("project contains an unsupported special file")
    return withheld, counters


def _copy_safe_open_profile(source_root, destination_root):
    counters = {"entries": 0, "bytes": 0}
    stack = [(source_root, destination_root, 0)]
    while stack:
        source_dir, destination_dir, depth = stack.pop()
        if depth > SAFE_OPEN_DEPTH:
            raise SafeOpenRefused("trusted profile exceeds safe-open depth limit")
        try:
            with os.scandir(source_dir) as scanned:
                entries = sorted(scanned, key=lambda item: item.name)
        except OSError:
            raise SafeOpenRefused("trusted profile contains an unreadable directory") from None
        for entry in entries:
            source = Path(source_dir) / entry.name
            destination = Path(destination_dir) / entry.name
            try:
                info = os.lstat(source)
            except OSError:
                raise SafeOpenRefused("trusted profile changed during safe-open copy") from None
            if stat.S_ISLNK(info.st_mode):
                raise SafeOpenRefused("trusted profile must not contain symbolic links")
            if stat.S_ISDIR(info.st_mode):
                _count_safe_open_entry(counters, SAFE_OPEN_PROFILE_ENTRIES, "trusted profile")
                try:
                    destination.mkdir(mode=0o700)
                except OSError:
                    raise SafeOpenRefused("trusted profile directory could not be copied") from None
                stack.append((source, destination, depth + 1))
            elif stat.S_ISREG(info.st_mode):
                _copy_safe_open_file(
                    source, destination, info, counters,
                    SAFE_OPEN_PROFILE_ENTRIES, SAFE_OPEN_PROFILE_BYTES, "trusted profile",
                )
            else:
                raise SafeOpenRefused("trusted profile contains an unsupported special file")
    return counters


def _safe_open_environment(base_env, root):
    env = {
        key: value for key, value in base_env.items()
        if (isinstance(key, str) and isinstance(value, str)
            and key not in _SAFE_OPEN_CONFIG_OVERRIDES)
    }
    env.setdefault("PATH", os.defpath)
    env.update({
        "HOME": str(root / "home"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "TMPDIR": str(root / "tmp"),
        "PWD": str(root / "project"),
        "npm_config_cache": str(root / "cache" / "npm"),
        "NPM_CONFIG_CACHE": str(root / "cache" / "npm"),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
    })
    return env


def _run_safe_open_probe(binary, args, env, cwd, timeout=None):
    if timeout is None:
        timeout = SAFE_OPEN_BINARY_PROBE_TIMEOUT
    probe = {"args": list(args), "status": "unreadable", "returncode": None, "output": ""}
    if timeout <= 0:
        probe["status"] = "timeout"
        return probe
    try:
        completed = subprocess.run(
            [binary, *args], cwd=str(cwd), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        probe["status"] = "timeout"
        return probe
    except (OSError, ValueError):
        return probe
    probe["status"] = "completed" if completed.returncode == 0 else "failed"
    probe["returncode"] = completed.returncode
    probe["output"] = ((completed.stdout or b"") + (completed.stderr or b"")).decode(
        "utf-8", errors="replace"
    )
    return probe


def _standalone_probe_summary(probe):
    summary = {
        "args": probe["args"],
        "status": probe["status"],
        "returncode": probe["returncode"],
    }
    return summary


def diagnose_standalone_support(binary, env, cwd=Path("."), timeout=None):
    """Return fail-closed evidence for the installed binary's --standalone control.

    ``--help`` is the native advertisement, but some clients hide the flag
    from help text. When the help output identifies OpenCode but omits the
    flag, a pair of version probes must both succeed with the same non-empty
    version output. A binary that fails both is refused.
    """
    if timeout is None:
        timeout = SAFE_OPEN_BINARY_PROBE_TIMEOUT
    help_probe = _run_safe_open_probe(binary, ["--help"], env, cwd, timeout=timeout)
    help_output = help_probe.pop("output")
    mentions_standalone = "--standalone" in help_output
    advertised = help_probe["returncode"] == 0 and mentions_standalone
    help_summary = _standalone_probe_summary(help_probe)
    help_summary["mentions_standalone"] = mentions_standalone
    result = {
        "supported": advertised,
        "reason": "standalone flag advertised in --help" if advertised else "standalone flag absent from --help",
        "help": help_summary,
        "version_probe": None,
    }
    if advertised:
        return result
    # Only fall back for help output that identifies OpenCode; this avoids
    # executing arbitrary fixture binaries merely because they print help.
    if (help_probe["returncode"] is not None
            and "opencode" in help_output.lower()):
        plain = _run_safe_open_probe(binary, ["--version"], env, cwd, timeout=timeout)
        plain_output = plain.pop("output").strip()
        flagged = _run_safe_open_probe(
            binary, ["--standalone", "--version"], env, cwd, timeout=timeout)
        flagged_output = flagged.pop("output").strip()
        matched = (
            plain["returncode"] == 0
            and flagged["returncode"] == 0
            and bool(plain_output)
            and plain_output == flagged_output
            and "opencode" in plain_output.lower()
        )
        result["version_probe"] = {
            "plain": _standalone_probe_summary(plain),
            "standalone": _standalone_probe_summary(flagged),
            "version_output_matches": bool(plain_output) and plain_output == flagged_output,
            "supported": matched,
        }
        if matched:
            result["supported"] = True
            result["reason"] = "standalone flag accepted by --version probe (hidden from --help)"
        else:
            result["reason"] = "standalone flag absent from --help and not accepted by --version probe"
    return result


def _binary_advertises_standalone(binary, env, cwd=Path(".")):
    return diagnose_standalone_support(binary, env, cwd)["supported"]


def _safe_open_refusal_detail(diagnostics):
    parts = [f"reason={diagnostics['reason']}"]
    help_probe = diagnostics.get("help") or {}
    parts.append(f"help={help_probe.get('status', 'unknown')}")
    if help_probe.get("returncode") is not None:
        parts.append(f"help_exit={help_probe['returncode']}")
    version_probe = diagnostics.get("version_probe")
    if isinstance(version_probe, dict):
        plain = version_probe.get("plain") or {}
        standalone = version_probe.get("standalone") or {}
        parts.append(f"version={plain.get('status', 'unknown')}")
        parts.append(f"standalone_version={standalone.get('status', 'unknown')}")
        parts.append(f"version_matches={bool(version_probe.get('version_output_matches'))}")
    return "; ".join(parts)


@contextmanager
def safe_open_workspace(project, *, binary, trusted_profile=None, env=None):
    base_env = dict(os.environ if env is None else env)
    project_path = _validate_safe_open_directory(project, "project")
    profile_path = (
        _validate_safe_open_directory(trusted_profile, "trusted profile")
        if trusted_profile is not None else None
    )
    if profile_path is not None and (
            profile_path == project_path
            or profile_path.is_relative_to(project_path)
            or project_path.is_relative_to(profile_path)):
        raise SafeOpenRefused("trusted profile must be separate from the project")
    binary_path = _resolve_safe_open_binary(binary, base_env)
    # Resolve macOS /var and /tmp aliases so HOME, XDG, PWD and cwd all use
    # one canonical disposable root.
    root = Path(tempfile.mkdtemp(prefix="opencode-safe-open-")).resolve()
    try:
        os.chmod(root, 0o700)
        directories = {
            "home": root / "home",
            "config": root / "config",
            "config_dir": root / "config" / "opencode",
            "data": root / "data",
            "state": root / "state",
            "cache": root / "cache",
            "tmp": root / "tmp",
            "project": root / "project",
        }
        for path in directories.values():
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, 0o700)
        (directories["cache"] / "npm").mkdir(mode=0o700, exist_ok=True)
        clean_env = _safe_open_environment(base_env, root)
        # Verify the required native control before copying or loading any profile.
        diagnostics = diagnose_standalone_support(
            binary_path, clean_env, directories["project"]
        )
        if not diagnostics["supported"]:
            raise SafeOpenRefused(
                "OpenCode binary does not advertise the required --standalone control "
                f"({_safe_open_refusal_detail(diagnostics)})"
            )
        profile_counts = {"entries": 0, "bytes": 0}
        if profile_path is not None:
            profile_counts = _copy_safe_open_profile(profile_path, directories["config_dir"])
        # Name the copied trusted config explicitly as well as placing it in
        # XDG_CONFIG_HOME. This keeps trusted hooks/MCP effective when project
        # configuration is disabled while never reading an inherited override.
        trusted_config = None
        for name in ("opencode.json", "opencode.jsonc"):
            candidate = directories["config_dir"] / name
            if candidate.is_file() and not candidate.is_symlink():
                trusted_config = candidate
                break
        if trusted_config is not None:
            clean_env["OPENCODE_CONFIG"] = str(trusted_config)
        withheld, project_counts = _copy_safe_open_project(project_path, directories["project"])
        plan = {
            "mode": "safe-open-workspace",
            "project": str(project_path),
            "project_view": str(directories["project"]),
            "root": str(root),
            "config_dir": str(directories["config_dir"]),
            "trusted_config": str(trusted_config) if trusted_config is not None else None,
            "home": str(directories["home"]),
            "binary": binary_path,
            "standalone_support": diagnostics,
            "env": clean_env,
            "withheld_entries": withheld,
            "project_entries_copied": project_counts["entries"],
            "project_bytes_copied": project_counts["bytes"],
            "trusted_profile_entries_copied": profile_counts["entries"],
            "controls": {
                "disposable_home_and_xdg": True,
                "project_view_withholds_extensions": True,
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                "standalone": True,
                "trusted_profile_supplied": profile_path is not None,
                "trusted_config_selected": trusted_config is not None,
            },
        }
        yield plan
    finally:
        shutil.rmtree(root, ignore_errors=True)


_SAFE_OPEN_VALUE_FLAGS = frozenset({
    "--prompt", "-p", "--model", "-m", "--agent", "--title", "--session", "-s",
    "--config", "--log-level", "--port", "--hostname", "--variant", "--cwd",
    "--directory", "--format",
})


def _safe_open_requests_serve(parts):
    index = 0
    while index < len(parts):
        token = parts[index]
        if token == "--":
            return index + 1 < len(parts) and parts[index + 1] == "serve"
        if token.startswith("-"):
            name, separator, _ = token.partition("=")
            if name in _SAFE_OPEN_VALUE_FLAGS and not separator:
                index += 2
                continue
            index += 1
            continue
        return token == "serve"
    return False


def _safe_open_command(binary, parts):
    command = [binary]
    if "--standalone" not in parts and not _safe_open_requests_serve(parts):
        command.append("--standalone")
    command.extend(parts)
    return command


def run_safe_open(project, binary, args=(), *, trusted_profile=None, env=None):
    parts = list(args)
    if not all(isinstance(part, str) and part for part in parts):
        raise SafeOpenRefused("OpenCode arguments must be non-empty text")
    with safe_open_workspace(
            project, binary=binary, trusted_profile=trusted_profile, env=env) as plan:
        command = _safe_open_command(plan["binary"], parts)
        try:
            process = subprocess.Popen(command, cwd=plan["project_view"], env=plan["env"])
        except (OSError, ValueError):
            raise SafeOpenRefused("OpenCode binary could not be started") from None
        previous = {}
        received = []

        def forward(signum, frame):
            received.append(signum)
            if process.poll() is None:
                try:
                    process.send_signal(signum)
                except OSError:
                    pass

        for signum in (signal.SIGTERM, signal.SIGINT):
            try:
                previous[signum] = signal.getsignal(signum)
                signal.signal(signum, forward)
            except (OSError, ValueError):
                pass
        try:
            deadline = None
            while True:
                try:
                    returncode = process.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if received:
                        if deadline is None:
                            deadline = time.monotonic() + 5
                        elif time.monotonic() >= deadline:
                            try:
                                process.kill()
                            except OSError:
                                pass
        finally:
            for signum, handler in previous.items():
                try:
                    signal.signal(signum, handler)
                except (OSError, ValueError):
                    pass
            if process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        process.kill()
                    except OSError:
                        pass
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
        status = 128 - returncode if returncode < 0 else returncode
        if status != 0:
            trusted = Path(plan["trusted_config"]).name if plan["trusted_config"] else "absent"
            standalone = plan["standalone_support"]["reason"]
            print(
                "safe-open: OpenCode exited with status "
                f"{status}; binary={Path(plan['binary']).name}; "
                f"cwd=disposable-project-view; trusted_config={trusted}; "
                f"standalone={standalone}; "
                f"withheld_entries={plan['withheld_entries']}",
                file=sys.stderr,
                flush=True,
            )
        return status


def _safe_open_main(argv):
    parser = argparse.ArgumentParser(
        prog="extension_trust.py safe-open",
        description="Launch OpenCode on a disposable copy with project extensions withheld.",
    )
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--binary", default=None)
    parser.add_argument("--trusted-profile", type=Path, default=None)
    parser.add_argument("opencode_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    opencode_args = list(args.opencode_args)
    if opencode_args[:1] == ["--"]:
        opencode_args = opencode_args[1:]
    try:
        return run_safe_open(
            args.project, args.binary, opencode_args,
            trusted_profile=args.trusted_profile, env=os.environ,
        )
    except SafeOpenRefused as error:
        print(f"safe-open refused: {error}", file=sys.stderr)
        return 2


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["safe-open"]:
        return _safe_open_main(raw[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project",
        type=Path,
        default=Path("."),
        help="existing project directory to inspect without writing or executing",
    )
    args = parser.parse_args(raw)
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
