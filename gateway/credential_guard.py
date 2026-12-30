#!/usr/bin/env python3
"""Read-only diagnostics for OpenCode credential paths, inheritance and canaries.

This module intentionally avoids changing configuration, permissions or the
environment.  It inventories the credential-file read rules that are present in
OpenCode configuration, lists environment and external-path references, audits
an environment without printing values, and scans selected surfaces for unique
canary values while reporting only labels and counts.

The module is named ``credential_guard.py`` so that placing the gateway
directory on ``sys.path`` does not shadow the standard library ``secrets``
module.  Callers that need random tokens should import the standard library
``secrets`` module directly.
"""

import argparse
import copy
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

CONFIG_LIMIT = 1024 * 1024
SCAN_MAX_FILES = 4096
SCAN_MAX_BYTES = 16 * 1024 * 1024
SCAN_MAX_FILE_BYTES = 4 * 1024 * 1024
REDACTED = "[redacted]"

_ENV_REFERENCE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
_FILE_REFERENCE = re.compile(r"\{file:([^}]+)\}")
_CREDENTIAL_KEY = re.compile(
    r"(?:api[_-]?key|token|secret|password|passwd|credential|authorization|auth|private[_-]?key)",
    re.IGNORECASE,
)
_CREDENTIAL_ENV = re.compile(
    r"(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION|MASTER)(?:_|$)",
    re.IGNORECASE,
)
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.:@/-]+")
_EFFECTS = ("allow", "deny", "ask")
_ACTIONS = ("read", "shell", "subagent", "grep", "glob", "edit", "write", "question")

SENSITIVE_READ_PROBES = (
    ("dotenv", ".env"),
    ("dotenv-local", ".env.local"),
    ("dotenv-nested", "config/.env"),
    ("dotenv-nested-local", "config/.env.production"),
    ("private-key", "certs/server.pem"),
    ("key-file", "certs/server.key"),
    ("ssh-rsa", ".ssh/id_rsa"),
    ("ssh-ed25519", ".ssh/id_ed25519.pub"),
)

RECOMMENDED_READ_DENY_RULES = (
    {"action": "read", "resource": ".env", "effect": "deny"},
    {"action": "read", "resource": ".env.*", "effect": "deny"},
    {"action": "read", "resource": "*/.env", "effect": "deny"},
    {"action": "read", "resource": "*/.env.*", "effect": "deny"},
    {"action": "read", "resource": "*.pem", "effect": "deny"},
    {"action": "read", "resource": "*.key", "effect": "deny"},
    {"action": "read", "resource": "*id_rsa*", "effect": "deny"},
    {"action": "read", "resource": "*id_ed25519*", "effect": "deny"},
)

UNVERIFIED_STATIC = (
    "native OpenCode configuration merge order and wildcard precedence are not evaluated by static inventory",
    "native default permissions and built-in tool defaults are not visible in configuration",
    "dotenv auto-loading, if any, is not relied on or inferred from configuration",
    "runtime plugin hooks, gateway logs, external provider records and OS process tables are not inspected by static inventory",
)

MINIMAL_RUNTIME_ENV = (
    "PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "LC_CTYPE",
    "TERM", "TZ", "USER", "LOGNAME",
)
SAFE_SHELL_DENY_RULE = {"action": "shell", "resource": "*", "effect": "deny"}
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_SAFE_RUNTIME_OVERRIDES = (
    "OPENCODE_CONFIG_CONTENT",
    "OPENCODE_CONFIG_DIR",
    "OPENCODE_DISABLE_PROJECT_CONFIG",
    "OPENCODE_DISABLE_DEFAULT_PLUGINS",
)


def recommended_credential_read_deny_rules():
    """Return a copy of the explicit credential-file read deny rules."""
    return [dict(rule) for rule in RECOMMENDED_READ_DENY_RULES]


def _glob_match(pattern, path):
    if not isinstance(pattern, str) or not isinstance(path, str):
        return False
    pattern = pattern.replace("\\", "/")
    path = path.replace("\\", "/")
    expression = "".join(
        ".*" if char == "*" else "." if char == "?" else re.escape(char)
        for char in pattern
    )
    try:
        return re.fullmatch(expression, path) is not None
    except re.error:
        return False


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _read_regular(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, "absent"
    except (OSError, ValueError):
        return None, "unreadable"
    if stat.S_ISLNK(info.st_mode):
        return None, "symbolic link is not followed"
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
        if (
            not stat.S_ISREG(current.st_mode)
            or current.st_size > CONFIG_LIMIT
            or current.st_dev != info.st_dev
            or current.st_ino != info.st_ino
        ):
            return None, "configuration changed or is unsupported"
        stream = os.fdopen(descriptor, "rb")
        descriptor = None
        raw = stream.read(CONFIG_LIMIT + 1)
    except (OSError, ValueError):
        return None, "unreadable"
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
        return {"status": "absent", "data": None, "problem": None}
    if problem:
        return {"status": "unsupported" if problem != "unreadable" else "unreadable",
                "data": None, "problem": problem}
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, ValueError, RecursionError):
        suffix = str(path).lower()
        if suffix.endswith(".jsonc"):
            return {"status": "unsupported", "data": None,
                    "problem": "JSONC configuration is not parsed by this read-only diagnostic"}
        return {"status": "unsupported", "data": None,
                "problem": "configuration could not be parsed as JSON"}
    if not isinstance(data, dict):
        return {"status": "unsupported", "data": None,
                "problem": "configuration root is not an object"}
    return {"status": "loaded", "data": data, "problem": None}


def load_config_source(path, *, source=None, scope="explicit"):
    """Load one configuration path safely and return an inventory source record."""
    path = Path(path)
    result = _read_config_file(path)
    record = {
        "source": source or ("OPENCODE_CONFIG" if scope == "explicit" else f"config:{path.name}"),
        "scope": scope,
        "path": str(path),
        "status": result["status"],
    }
    if result["problem"]:
        record["problem"] = result["problem"]
    if result["data"] is not None:
        record["data"] = result["data"]
    return record


def discover_config_sources(project=None, env=None):
    """Return candidate config sources in discovery order, with statuses.

    Discovery order is reported for visibility only.  Native merge precedence is
    not assumed or evaluated.
    """
    environment = os.environ if env is None else env
    sources = []

    def add(source, scope, path):
        sources.append(load_config_source(path, source=source, scope=scope))

    explicit = environment.get("OPENCODE_CONFIG")
    if isinstance(explicit, str) and explicit:
        add("OPENCODE_CONFIG", "explicit", Path(explicit).expanduser())
    if project is not None:
        root = Path(project)
        for relative, source in (
            (".opencode/opencode.json", "project:.opencode-json"),
            (".opencode/opencode.jsonc", "project:.opencode-jsonc"),
            ("opencode.json", "project:root-json"),
            ("opencode.jsonc", "project:root-jsonc"),
        ):
            add(source, "project", root / relative)
    home_value = environment.get("HOME")
    home = Path(home_value).expanduser() if isinstance(home_value, str) and home_value else Path.home()
    xdg_value = environment.get("XDG_CONFIG_HOME")
    config_home = (
        Path(xdg_value).expanduser()
        if isinstance(xdg_value, str) and xdg_value
        else home / ".config"
    )
    for relative, source in (
        ("opencode/opencode.json", "global:opencode-json"),
        ("opencode/opencode.jsonc", "global:opencode-jsonc"),
    ):
        add(source, "global", config_home / relative)
    return sources


def _walk_config(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _walk_config(item, path + (str(key),))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk_config(item, path + (str(index),))
    elif isinstance(value, str):
        yield path, value


def _field_path(parts):
    return ".".join(parts) if parts else "$"


def _permission_rules(raw):
    if raw is None:
        return [], 0
    if not isinstance(raw, list):
        return [], 1
    valid = []
    malformed = 0
    for item in raw:
        if (
            not isinstance(item, dict)
            or not all(isinstance(item.get(field), str)
                       for field in ("action", "resource", "effect"))
            or item["effect"] not in _EFFECTS
        ):
            malformed += 1
            continue
        valid.append({
            "action": item["action"],
            "resource": item["resource"],
            "effect": item["effect"],
        })
    return valid, malformed


def _scope_permissions(rules, malformed):
    probes = {}
    for name, probe in SENSITIVE_READ_PROBES:
        matches = [
            (index, rule)
            for index, rule in enumerate(rules)
            if rule["action"] in ("read", "*") and _glob_match(rule["resource"], probe)
        ]
        if not matches:
            probes[name] = {
                "path": probe,
                "status": "unconfigured",
                "effect": None,
                "conflicting_rules": False,
            }
            continue
        last = matches[-1][1]
        effects = {rule["effect"] for _, rule in matches if rule["effect"] in ("allow", "deny")}
        status = (
            "configured-deny" if last["effect"] == "deny"
            else "configured-allow" if last["effect"] == "allow"
            else "configured-ask"
        )
        probes[name] = {
            "path": probe,
            "status": status,
            "effect": last["effect"],
            "conflicting_rules": len(effects) > 1,
        }
    action_effects = {}
    for action in _ACTIONS:
        matches = [
            rule
            for rule in rules
            if rule["action"] in (action, "*") and _glob_match(rule["resource"], "*")
        ]
        action_effects[action] = matches[-1]["effect"] if matches else "unconfigured"
    unique_denies = []
    unique_allows = []
    for rule in rules:
        if rule["action"] not in ("read", "*"):
            continue
        if rule["effect"] == "deny" and rule["resource"] not in unique_denies:
            unique_denies.append(rule["resource"])
        if rule["effect"] == "allow" and rule["resource"] not in unique_allows:
            unique_allows.append(rule["resource"])
    missing = sorted(name for name, probe in probes.items()
                     if probe["status"] != "configured-deny")
    return {
        "rules_total": len(rules),
        "malformed_rules": malformed,
        "configured_read_deny_patterns": unique_denies,
        "configured_read_allow_patterns": unique_allows,
        "probes": probes,
        "uncovered_probes": missing,
        "credential_read_denies_complete": not missing,
        "global_action_effects": action_effects,
    }


def _config_gaps(source, scope, report, declared):
    if report["credential_read_denies_complete"]:
        return []
    return [{
        "kind": "credential-read-deny-missing",
        "source": source,
        "scope": scope,
        "permissions_declared": declared,
        "uncovered_probes": report["uncovered_probes"],
        "configured_read_deny_patterns": report["configured_read_deny_patterns"],
        "recommendation": "add explicit read deny rules for credential files at this scope; native merge precedence remains unverified",
    }]


def inventory_config(data, *, source="config", scope="configured"):
    """Inventory one parsed OpenCode configuration object without reading secrets."""
    env_references = set()
    file_references = []
    embedded_fields = []
    for path, value in _walk_config(data):
        for match in _ENV_REFERENCE.finditer(value):
            env_references.add(match.group(1))
        for match in _FILE_REFERENCE.finditer(value):
            file_references.append({"field": _field_path(path), "target": match.group(1)})
        if path and _CREDENTIAL_KEY.search(path[-1]):
            remainder = _FILE_REFERENCE.sub("", _ENV_REFERENCE.sub("", value)).strip()
            if remainder:
                embedded_fields.append(_field_path(path))

    providers_section = data.get("providers")
    provider_env = {}
    if isinstance(providers_section, dict):
        for name in sorted(providers_section):
            provider = providers_section[name]
            if not isinstance(provider, dict):
                continue
            names = provider.get("env")
            if isinstance(names, list):
                clean = sorted({item for item in names if isinstance(item, str) and item})
                if clean:
                    provider_env[str(name)] = clean
                env_references.update(clean)

    instructions = []
    raw_instructions = data.get("instructions")
    if isinstance(raw_instructions, list):
        instructions = [item for item in raw_instructions if isinstance(item, str)]
    plugin_paths = []
    raw_plugins = data.get("plugins")
    if isinstance(raw_plugins, list):
        for entry in raw_plugins:
            if isinstance(entry, dict) and isinstance(entry.get("package"), str):
                package = entry["package"]
                if package.startswith((".", "/", "~")):
                    plugin_paths.append(package)

    global_rules, global_malformed = _permission_rules(data.get("permissions"))
    global_report = _scope_permissions(global_rules, global_malformed)
    gaps = _config_gaps(source, "global", global_report, data.get("permissions") is not None)

    agents = {}
    raw_agents = data.get("agents")
    if isinstance(raw_agents, dict):
        for name in sorted(raw_agents):
            agent = raw_agents[name]
            if not isinstance(agent, dict):
                gaps.append({
                    "kind": "unsupported-agent-entry",
                    "source": source,
                    "scope": f"agent:{name}",
                    "recommendation": "inspect this agent entry manually; it is not an object",
                })
                continue
            declared = "permissions" in agent
            rules, malformed = _permission_rules(agent.get("permissions"))
            report = _scope_permissions(rules, malformed)
            agents[name] = {
                "mode": agent.get("mode") if isinstance(agent.get("mode"), str) else "unspecified",
                "model": agent.get("model") if isinstance(agent.get("model"), str) else "unspecified",
                "permissions_declared": declared,
                "permission_scope_notes": (
                    "agent-declared rules evaluated alone; native merge with global is unverified"
                    if declared else "no agent-declared permissions; relies on global/native defaults (unverified)"
                ),
                **report,
            }
            gaps.extend(_config_gaps(source, f"agent:{name}", report, declared))

    return {
        "source": source,
        "scope": scope,
        "env_references": sorted(env_references),
        "provider_env": provider_env,
        "external_paths": {
            "credential_file_references": file_references,
            "instruction_paths": instructions,
            "plugin_paths": plugin_paths,
        },
        "embedded_credential_fields": sorted(set(embedded_fields)),
        "permission_scopes": {
            "global": {"permissions_declared": data.get("permissions") is not None, **global_report},
            "agents": agents,
        },
        "gaps": gaps,
    }


def inventory(sources, *, env=None):
    """Build a bounded read-only inventory report from loaded source records."""
    configs = []
    gaps = []
    required_env = set()
    actions = set()
    read_denies_configured = False
    for source in sources:
        base = {
            "source": source.get("source", "config"),
            "scope": source.get("scope", "configured"),
            "path": source.get("path"),
            "status": source.get("status", "unsupported"),
        }
        if source.get("problem"):
            base["problem"] = source["problem"]
        data = source.get("data")
        if source.get("status") != "loaded" or not isinstance(data, dict):
            configs.append(base)
            continue
        report = inventory_config(
            data,
            source=base["source"],
            scope=base["scope"],
        )
        base["inventory"] = report
        configs.append(base)
        gaps.extend(report["gaps"])
        required_env.update(report["env_references"])
        for provider_names in report["provider_env"].values():
            required_env.update(provider_names)
        for permission_report in (
            report["permission_scopes"]["global"],
            *report["permission_scopes"]["agents"].values(),
        ):
            if permission_report["configured_read_deny_patterns"]:
                read_denies_configured = True
            for action, effect in permission_report["global_action_effects"].items():
                if effect != "unconfigured":
                    actions.add(action)

    return {
        "mode": "secrets-inventory",
        "read_only": True,
        "config_merge_precedence": "not evaluated; candidate sources are listed in discovery order only",
        "configs": configs,
        "gaps": gaps,
        "recommended_credential_read_deny_rules": (
            recommended_credential_read_deny_rules() if gaps else []
        ),
        "environment_inheritance": {
            "model": "OpenCode inherits the launching process environment; provider env references select values but do not configure an allowlist",
            "filtering_configured": False,
            "required_env_names": sorted(required_env),
            "inherited_unrelated_environment_verified": False,
            "operator_guidance": "launch OpenCode with a minimal environment; keep unrelated credentials out of the process",
        },
        "native_controls": {
            "credential_read_denies_configured": read_denies_configured,
            "actions_configured_with_rules": sorted(actions),
            "enforcement_beyond_read_rules": [
                "OpenCode tool permissions separately gate actions such as shell, subagent, grep, glob, edit and write",
                "read deny rules constrain only the read action unless shell, search and delegation are separately restricted",
                "process environment inheritance and plugin or child process access are outside read rules",
            ],
        },
        "unverified": list(UNVERIFIED_STATIC),
    }


def _normalize_canaries(canaries):
    if canaries is None:
        items = ()
    elif isinstance(canaries, dict):
        items = canaries.items()
    elif isinstance(canaries, (list, tuple)):
        items = ((f"canary-{index + 1}", value) for index, value in enumerate(canaries))
    else:
        raise TypeError("canaries must be a mapping or sequence")
    normalized = {}
    for label, value in items:
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        if not isinstance(value, str) or not value:
            continue
        safe_label = _SAFE_NAME.sub("_", str(label)).strip("_")[:80] or "canary"
        base = safe_label
        suffix = 2
        while safe_label in normalized:
            safe_label = f"{base}-{suffix}"
            suffix += 1
        normalized[safe_label] = value
    return normalized


def _redact_label(label, canary_map):
    text = str(label)
    for value in sorted(canary_map.values(), key=len, reverse=True):
        text = text.replace(value, REDACTED)
    return _SAFE_NAME.sub("_", text).strip("_")[:120] or "surface"


def _contains(data, value):
    if isinstance(data, str):
        return value in data
    if isinstance(data, (bytes, bytearray)):
        return value.encode("utf-8") in bytes(data)
    return False


def redact_text(text, canaries):
    """Replace canary values in text without exposing them."""
    if not isinstance(text, str):
        text = str(text)
    canary_map = _normalize_canaries(canaries)
    for value in sorted(canary_map.values(), key=len, reverse=True):
        text = text.replace(value, REDACTED)
    return text


def scan_text(label, text, canaries):
    """Report which canary labels occur in one text or byte surface."""
    canary_map = _normalize_canaries(canaries)
    matches = sorted(name for name, value in canary_map.items() if _contains(text, value))
    size = len(text.encode("utf-8", errors="replace")) if isinstance(text, str) else len(text)
    return {
        "surface": _redact_label(label, canary_map),
        "kind": "text",
        "status": "exposed" if matches else "clean",
        "matches": matches,
        "bytes": size,
    }


def scan_environment(label, environ, canaries):
    """Report canary matches by variable name only; never include values."""
    canary_map = _normalize_canaries(canaries)
    matches = set()
    variables = []
    for name, value in environ.items():
        if not isinstance(value, str):
            continue
        hit = [canary_label for canary_label, needle in canary_map.items() if needle in value]
        if hit:
            matches.update(hit)
            variables.append(str(name))
    safe_variables = sorted({_redact_label(name, canary_map) for name in variables})
    return {
        "surface": _redact_label(label, canary_map),
        "kind": "environment",
        "status": "exposed" if matches else "clean",
        "matches": sorted(matches),
        "variables": safe_variables,
        "variable_count": len(environ),
    }


def _resolved_excludes(exclude):
    resolved = set()
    for item in exclude or ():
        try:
            resolved.add(os.path.realpath(item))
        except (OSError, ValueError):
            continue
    return resolved


def _excluded(path, resolved_excludes):
    try:
        return os.path.realpath(path) in resolved_excludes
    except (OSError, ValueError):
        return True


def _scan_file(path, canary_map, max_bytes, matches):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = None
    stream = None
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return 0, 0, False, "not a regular file"
        descriptor = os.open(path, flags)
        current = os.fstat(descriptor)
        if not stat.S_ISREG(current.st_mode) or current.st_dev != info.st_dev or current.st_ino != info.st_ino:
            return 0, 0, False, "file changed or is unsupported"
        stream = os.fdopen(descriptor, "rb")
        descriptor = None
        raw = stream.read(max_bytes + 1)
    except (OSError, ValueError):
        return 0, 0, False, "unreadable"
    finally:
        if stream is not None:
            stream.close()
        elif descriptor is not None:
            os.close(descriptor)
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    for name, value in canary_map.items():
        if _contains(raw, value):
            matches.add(name)
    return len(raw), 1, truncated, None


def scan_path(
    label,
    path,
    canaries,
    *,
    exclude=(),
    max_files=SCAN_MAX_FILES,
    max_bytes=SCAN_MAX_BYTES,
    max_file_bytes=SCAN_MAX_FILE_BYTES,
):
    """Scan one file or directory tree for canaries without following symlinks.

    Only counts and canary labels are reported; file contents and filenames are
    not included in the result.  Skipped symlinks or non-regular entries inside
    the tree mark the surface unreadable instead of clean.
    """
    canary_map = _normalize_canaries(canaries)
    safe_surface = _redact_label(label, canary_map)
    target = Path(path)
    excludes = _resolved_excludes(exclude)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return {
            "surface": safe_surface, "kind": "path", "status": "missing", "matches": [],
            "files_scanned": 0, "matched_files": 0, "bytes_scanned": 0, "truncated": False,
        }
    except (OSError, ValueError):
        return {
            "surface": safe_surface, "kind": "path", "status": "unreadable", "matches": [],
            "files_scanned": 0, "matched_files": 0, "bytes_scanned": 0, "truncated": False,
            "problem": "path is unreadable",
        }
    if stat.S_ISLNK(info.st_mode):
        return {
            "surface": safe_surface, "kind": "path", "status": "unreadable", "matches": [],
            "files_scanned": 0, "matched_files": 0, "bytes_scanned": 0, "truncated": False,
            "problem": "symbolic links are not followed",
        }
    if stat.S_ISDIR(info.st_mode) and _excluded(target, excludes):
        return {
            "surface": safe_surface, "kind": "path", "status": "clean", "matches": [],
            "files_scanned": 0, "matched_files": 0, "bytes_scanned": 0, "truncated": False,
        }
    matches = set()
    files_scanned = 0
    matched_files = 0
    bytes_scanned = 0
    truncated = False
    problems = set()

    def scan_one(file_path):
        nonlocal files_scanned, matched_files, bytes_scanned, truncated
        if files_scanned >= max_files or bytes_scanned >= max_bytes:
            truncated = True
            return False
        if _excluded(file_path, excludes):
            return True
        before = set(matches)
        remaining = min(max_file_bytes, max_bytes - bytes_scanned)
        if remaining <= 0:
            truncated = True
            return False
        size, count, file_truncated, problem = _scan_file(file_path, canary_map, remaining, matches)
        if file_truncated:
            truncated = True
        if problem:
            problems.add(problem)
        bytes_scanned += size
        files_scanned += count
        if matches - before:
            matched_files += 1
        return True

    try:
        if stat.S_ISREG(info.st_mode):
            scan_one(target)
        elif stat.S_ISDIR(info.st_mode):
            stop = False
            for current, directories, files in os.walk(
                target,
                topdown=True,
                followlinks=False,
                onerror=lambda _error: problems.add("unreadable"),
            ):
                directories.sort()
                files.sort()
                kept = []
                for directory in directories:
                    child = Path(current) / directory
                    try:
                        child_info = os.lstat(child)
                    except OSError:
                        problems.add("unreadable")
                        continue
                    if _excluded(child, excludes):
                        continue
                    if stat.S_ISLNK(child_info.st_mode):
                        problems.add("symbolic link directory was not followed")
                        continue
                    kept.append(directory)
                directories[:] = kept
                for filename in files:
                    child = Path(current) / filename
                    try:
                        child_info = os.lstat(child)
                    except OSError:
                        problems.add("unreadable")
                        continue
                    if _excluded(child, excludes):
                        continue
                    if stat.S_ISLNK(child_info.st_mode):
                        problems.add("symbolic link file was not followed")
                        continue
                    if not stat.S_ISREG(child_info.st_mode):
                        problems.add("non-regular file was not scanned")
                        continue
                    if not scan_one(child):
                        stop = True
                        break
                if stop:
                    break
        else:
            return {
                "surface": safe_surface, "kind": "path", "status": "unreadable", "matches": [],
                "files_scanned": 0, "matched_files": 0, "bytes_scanned": 0, "truncated": False,
                "problem": "path is not a regular file or directory",
            }
    except (OSError, ValueError):
        return {
            "surface": safe_surface, "kind": "path",
            "status": "exposed" if matches else "unreadable",
            "matches": sorted(matches), "files_scanned": files_scanned,
            "matched_files": matched_files, "bytes_scanned": bytes_scanned,
            "truncated": truncated, "problem": "scan interrupted by an unreadable path",
        }
    if matches:
        status = "exposed"
    elif problems:
        status = "unreadable"
    elif truncated:
        status = "truncated"
    else:
        status = "clean"
    report = {
        "surface": safe_surface,
        "kind": "path",
        "status": status,
        "matches": sorted(matches),
        "files_scanned": files_scanned,
        "matched_files": matched_files,
        "bytes_scanned": bytes_scanned,
        "truncated": truncated,
    }
    if problems:
        report["problem"] = "one or more entries could not be fully scanned"
    return report


def trace_surfaces(canaries, *, texts=None, paths=None, environments=None, exclude=()):
    """Scan selected text, path and environment surfaces without exposing values."""
    canary_map = _normalize_canaries(canaries)
    surfaces = []
    for label, text in sorted((texts or {}).items()):
        surfaces.append(scan_text(label, text, canary_map))
    for label, path in sorted((paths or {}).items()):
        surfaces.append(scan_path(label, path, canary_map, exclude=exclude))
    for label, environment in sorted((environments or {}).items()):
        surfaces.append(scan_environment(label, environment, canary_map))
    exposed = sorted({name for surface in surfaces for name in surface["matches"]})
    return {
        "mode": "secrets-surface-trace",
        "read_only": True,
        "canary_count": len(canary_map),
        "surfaces": surfaces,
        "exposed": exposed,
        "exposed_surfaces": sorted(
            surface["surface"] for surface in surfaces if surface["status"] == "exposed"
        ),
        "clean_surfaces": sorted(
            surface["surface"] for surface in surfaces
            if surface["status"] == "clean"
            and not surface.get("problem")
            and not surface.get("truncated")
        ),
        "unverified_surfaces": sorted({
            surface["surface"] for surface in surfaces
            if surface.get("problem")
            or surface.get("truncated")
            or surface["status"] not in ("clean", "exposed")
        }),
    }


def audit_environment(env, *, required=(), allowed=(), canaries=None):
    """Audit variable names and required presence without printing values."""
    required_names = sorted({name for name in required if isinstance(name, str) and name})
    allowed_names = {name for name in allowed if isinstance(name, str) and name}
    authorized = allowed_names | set(required_names)
    credential_like = sorted(
        str(name) for name in env if isinstance(name, str) and _CREDENTIAL_ENV.search(name)
    )
    unexpected_credentials = [name for name in credential_like if name not in authorized]
    extra_keys = sorted(str(name) for name in env if name not in authorized)
    present = {
        name: isinstance(env.get(name), str) and bool(env.get(name))
        for name in required_names
    }
    report = {
        "mode": "secrets-environment-audit",
        "read_only": True,
        "required_present": present,
        "required_missing": [name for name, ok in present.items() if not ok],
        "allowed_present": sorted(name for name in allowed_names if name in env),
        "credential_like_names": credential_like,
        "unexpected_credential_names": unexpected_credentials,
        "only_required_credentials": not unexpected_credentials,
        "extra_key_count": len(extra_keys),
    }
    if canaries is not None:
        scan = scan_environment("process_environment", env, canaries)
        report["canary_matches"] = scan["matches"]
        report["canary_variables"] = scan["variables"]
    return report


def _validated_env_names(names, label):
    result = []
    for name in names or ():
        if not isinstance(name, str) or not _ENV_NAME.match(name):
            raise ValueError(f"{label} must be shell variable names")
        if name not in result:
            result.append(name)
    return result


def build_minimal_environment(environ, *, required=(), allowed=(), runtime=MINIMAL_RUNTIME_ENV):
    """Return only baseline runtime variables plus explicit required/allowed names."""
    required_names = _validated_env_names(required, "required environment names")
    allowed_names = _validated_env_names(allowed, "allowed environment names")
    selected = {}
    for name in runtime:
        value = environ.get(name)
        if isinstance(value, str):
            selected[name] = value
    for name in sorted(set(required_names) | set(allowed_names)):
        value = environ.get(name)
        if isinstance(value, str):
            selected[name] = value
    return selected


def child_environment(environ, *, allowed=(), runtime=MINIMAL_RUNTIME_ENV):
    """Return a minimal environment for an untrusted child with credentials removed.

    Only baseline runtime variables and explicitly allowed non-credential
    variables are carried over.  This is the launch boundary for child
    processes that must not inherit an intended process's credentials.
    """
    allowed_names = _validated_env_names(allowed, "allowed environment names")
    for name in allowed_names:
        if _CREDENTIAL_ENV.search(name):
            raise ValueError(
                f"credential environment names cannot be passed to a child: {name}"
            )
    selected = build_minimal_environment(
        environ, required=(), allowed=allowed_names, runtime=runtime,
    )
    return {
        name: value for name, value in selected.items()
        if not _CREDENTIAL_ENV.search(name)
    }


def _resolve_config_reference(value, base):
    if not isinstance(value, str) or not value:
        return value
    if value.startswith(("http://", "https://")):
        return value
    if value.startswith("~"):
        return str(Path(value).expanduser())
    candidate = Path(value)
    if candidate.is_absolute():
        return value
    return str((base / candidate).resolve())


def _absolutize_config_paths(config, base):
    instructions = config.get("instructions")
    if isinstance(instructions, list):
        config["instructions"] = [
            _resolve_config_reference(item, base) for item in instructions
        ]
    plugins = config.get("plugins")
    if isinstance(plugins, list):
        for entry in plugins:
            if not isinstance(entry, dict):
                continue
            package = entry.get("package")
            if isinstance(package, str) and package.startswith((".", "~")):
                entry["package"] = _resolve_config_reference(package, base)


def _append_protected_permissions(container, scope):
    rules = container.get("permissions")
    additions = recommended_credential_read_deny_rules() + [dict(SAFE_SHELL_DENY_RULE)]
    if rules is None:
        container["permissions"] = additions
    elif isinstance(rules, list):
        container["permissions"] = list(rules) + additions
    else:
        raise ValueError(f"{scope} permissions are not a list; cannot protect credentials safely")


def protect_config(config, *, source_dir=None):
    """Return a copy of config with credential read denials and shell denial.

    Deny rules are appended globally and at the end of every agent's permission
    list, after any existing allows, so earlier grants cannot override them in
    the protected copy.  The input configuration is never modified.  Relative
    instruction and local plugin paths are made absolute against ``source_dir``
    because the protected copy is written to a temporary directory.
    """
    if not isinstance(config, dict):
        raise ValueError("configuration root is not an object")
    protected = copy.deepcopy(config)
    if source_dir is not None:
        _absolutize_config_paths(protected, Path(source_dir))
    # Configured plugins/MCP servers are host-executed consumers that can spawn
    # hooks or children inheriting the protected process environment.  The
    # protected copy does not authorize them to receive credentials.
    for host_consumer in ("plugins", "mcp", "hooks"):
        protected.pop(host_consumer, None)
    _append_protected_permissions(protected, "global")
    agents = protected.get("agents")
    if agents is not None:
        if not isinstance(agents, dict):
            raise ValueError("agents configuration is not an object; cannot protect credentials safely")
        for name, agent in agents.items():
            if not isinstance(agent, dict):
                raise ValueError(f"agent {name} is not an object; cannot protect credentials safely")
            _append_protected_permissions(agent, f"agent:{name}")
    return protected


def load_safe_config(path):
    result = _read_config_file(Path(path).expanduser())
    if result["status"] != "loaded" or not isinstance(result["data"], dict):
        problem = result.get("problem") or result["status"]
        raise ValueError(f"safe execution configuration is unsupported: {problem}")
    return result["data"]


def safe_execution_plan(
    environ,
    *,
    config_path=None,
    required=(),
    allowed=(),
    protect_credentials=True,
):
    """Plan a minimal-environment launch and optional credential-protected config copy."""
    required_names = _validated_env_names(required, "required environment names")
    allowed_names = _validated_env_names(allowed, "allowed environment names")
    environment = build_minimal_environment(
        environ, required=required_names, allowed=allowed_names,
    )
    missing = [
        name for name in required_names
        if not isinstance(environment.get(name), str) or not environment.get(name)
    ]
    if missing:
        raise ValueError("required environment is missing or empty: " + ", ".join(missing))
    plan = {
        "mode": "secrets-safe-execution",
        "environment": environment,
        "required_env": required_names,
        "allowed_env": allowed_names,
        "protected_credentials": bool(protect_credentials),
        "minimal_environment": True,
        "uncontained_shell_denied": False,
    }
    if protect_credentials:
        if not config_path:
            raise ValueError("--config or OPENCODE_CONFIG is required when protecting credentials")
        source = load_safe_config(config_path)
        plan["protected_config"] = protect_config(
            source, source_dir=Path(config_path).expanduser().parent,
        )
        plan["uncontained_shell_denied"] = True
    return plan


def prepare_protected_runtime(
    plan,
    *,
    config_path,
    xdg_config_home,
    xdg_data_home=None,
    xdg_state_home=None,
    xdg_cache_home=None,
):
    if not plan.get("protected_credentials") or "protected_config" not in plan:
        raise ValueError("protected configuration is not available")
    environment = dict(plan["environment"])
    for name in _SAFE_RUNTIME_OVERRIDES:
        environment.pop(name, None)
    environment["OPENCODE_CONFIG"] = str(config_path)
    environment["OPENCODE_DISABLE_PROJECT_CONFIG"] = "true"
    environment["OPENCODE_DISABLE_DEFAULT_PLUGINS"] = "true"
    environment["XDG_CONFIG_HOME"] = str(xdg_config_home)
    for name, directory in (
        ("XDG_DATA_HOME", xdg_data_home),
        ("XDG_STATE_HOME", xdg_state_home),
        ("XDG_CACHE_HOME", xdg_cache_home),
    ):
        if directory is not None and not environment.get(name):
            environment[name] = str(directory)
    return environment


def _write_protected_config(directory, data):
    root = Path(directory)
    xdg_config = root / "xdg-config"
    xdg_config.mkdir(mode=0o700, parents=True)
    config_path = root / "opencode.json"
    payload = (json.dumps(data, sort_keys=True, indent=2) + "\n").encode("utf-8")
    descriptor = os.open(
        config_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(payload)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return config_path, xdg_config


def _child_output_canaries(plan):
    """Return authorized credential values eligible for opt-in output redaction."""
    environment = plan.get("environment") or {}
    names = set()
    for group in ("required_env", "allowed_env"):
        names.update(
            name for name in (plan.get(group) or ())
            if isinstance(name, str) and _CREDENTIAL_ENV.search(name)
        )
    return {
        name: environment[name]
        for name in sorted(names)
        if isinstance(environment.get(name), str) and environment[name]
    }


def _redact_child_bytes(data, canaries):
    variants = set()
    for value in _normalize_canaries(canaries).values():
        variants.add(value)
        variants.add(json.dumps(value)[1:-1])
        variants.add(json.dumps(value, ensure_ascii=False)[1:-1])
    for value in sorted(variants, key=len, reverse=True):
        data = data.replace(value.encode("utf-8"), REDACTED.encode("utf-8"))
    return data


def _run_with_inherited_output(command, environment):
    """Run without capturing or redirecting streams for interactive clients."""
    return subprocess.run(command, env=environment).returncode


def _run_with_redacted_output(command, environment, canaries):
    result = subprocess.run(command, env=environment, capture_output=True)
    stdout = _redact_child_bytes(result.stdout, canaries)
    stderr = _redact_child_bytes(result.stderr, canaries)
    try:
        sys.stdout.buffer.write(stdout)
        sys.stdout.buffer.flush()
        sys.stderr.buffer.write(stderr)
        sys.stderr.buffer.flush()
    except AttributeError:
        sys.stdout.write(stdout.decode("utf-8", errors="replace"))
        sys.stdout.flush()
        sys.stderr.write(stderr.decode("utf-8", errors="replace"))
        sys.stderr.flush()
    return result.returncode


def _safe_run_command(args):
    config_path = args.config or os.environ.get("OPENCODE_CONFIG")
    plan = safe_execution_plan(
        os.environ,
        config_path=config_path,
        required=args.required_env,
        allowed=args.allow_env,
        protect_credentials=args.protect_credentials,
    )
    command = list(args.safe_command or [])
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise ValueError("supply a command after --")
    if getattr(args, "redact_output", False):
        child_canaries = _child_output_canaries(plan)
        runner = lambda command, environment: _run_with_redacted_output(
            command, environment, child_canaries,
        )
    else:
        runner = _run_with_inherited_output
    if plan["protected_credentials"]:
        with tempfile.TemporaryDirectory(prefix="opencode-safe-") as directory:
            config_file, xdg_config = _write_protected_config(
                directory, plan["protected_config"],
            )
            runtime_root = Path(directory)
            isolated_xdg = {}
            for name, subdirectory in (
                ("XDG_DATA_HOME", "xdg-data"),
                ("XDG_STATE_HOME", "xdg-state"),
                ("XDG_CACHE_HOME", "xdg-cache"),
            ):
                path = runtime_root / subdirectory
                path.mkdir(mode=0o700)
                isolated_xdg[name] = path
            environment = prepare_protected_runtime(
                plan,
                config_path=config_file,
                xdg_config_home=xdg_config,
                xdg_data_home=isolated_xdg["XDG_DATA_HOME"],
                xdg_state_home=isolated_xdg["XDG_STATE_HOME"],
                xdg_cache_home=isolated_xdg["XDG_CACHE_HOME"],
            )
            try:
                return runner(command, environment)
            except OSError as error:
                raise ValueError(
                    "could not launch command: " + (error.strerror or "launch failed")
                ) from error
    try:
        return runner(command, plan["environment"])
    except OSError as error:
        raise ValueError(
            "could not launch command: " + (error.strerror or "launch failed")
        ) from error


def _safe_label_value(raw):
    if "=" not in raw:
        raise ValueError("surface must use LABEL=PATH")
    label, paths = raw.split("=", 1)
    if not label or not paths:
        raise ValueError("surface must use LABEL=PATH")
    return label, paths


def _redact_output(report, canaries):
    text = json.dumps(report, indent=2, sort_keys=True)
    for value in sorted(_normalize_canaries(canaries).values(), key=len, reverse=True):
        text = text.replace(value, REDACTED)
    return text


def _inventory_command(args):
    if args.config:
        sources = [load_config_source(path, source=f"config:{Path(path).name}", scope="explicit")
                   for path in args.config]
    else:
        sources = discover_config_sources(project=args.project or ".", env=os.environ)
    return inventory(sources, env=os.environ)


def _scan_command(args):
    if not args.canary_env:
        raise ValueError("supply at least one --canary-env NAME")
    canaries = {}
    for name in args.canary_env:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError("canary environment names must be shell variable names")
        value = os.environ.get(name)
        if not value:
            raise ValueError(f"canary environment variable is missing or empty: {name}")
        canaries[name] = value
    paths = {}
    for raw in args.surface:
        label, path = _safe_label_value(raw)
        paths[label] = path
    environments = {}
    environment_audit = None
    environment_requested = bool(args.environment or args.required_env or args.allowed_env)
    if environment_requested:
        environments["process_environment"] = dict(os.environ)
        environment_audit = audit_environment(
            os.environ,
            required=args.required_env,
            allowed=args.allowed_env,
            canaries=canaries,
        )
    trace = trace_surfaces(
        canaries,
        paths=paths,
        environments=environments,
        exclude=args.exclude,
    )
    report = {
        "mode": "secrets-scan",
        "read_only": True,
        "trace": trace,
        "environment_audit": environment_audit,
    }
    status = 3 if args.fail_on_exposure and trace["exposed"] else 0
    return report, status, canaries


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    inventory_parser = subcommands.add_parser("inventory", help="inventory config credential rules")
    inventory_parser.add_argument("--config", action="append", default=[])
    inventory_parser.add_argument("--project")
    scan_parser = subcommands.add_parser("scan", help="scan surfaces for seeded canaries")
    scan_parser.add_argument("--canary-env", action="append", default=[])
    scan_parser.add_argument("--surface", action="append", default=[], metavar="LABEL=PATH")
    scan_parser.add_argument("--environment", action="store_true")
    scan_parser.add_argument("--required-env", action="append", default=[])
    scan_parser.add_argument("--allowed-env", action="append", default=[])
    scan_parser.add_argument("--exclude", action="append", default=[])
    scan_parser.add_argument("--fail-on-exposure", action="store_true")
    safe_parser = subcommands.add_parser(
        "safe-run",
        help="run a command with a minimal environment and optional credential protection",
    )
    safe_parser.add_argument("--config", help="OpenCode configuration to protect in a temporary copy")
    safe_parser.add_argument(
        "--redact-output",
        action="store_true",
        help=(
            "capture and redact authorized credential values in child stdout/stderr; "
            "opt-in for bounded noninteractive helpers (buffers output until exit)"
        ),
    )
    safe_parser.add_argument("--required-env", action="append", default=[])
    safe_parser.add_argument("--allow-env", action="append", default=[])
    safe_parser.add_argument(
        "--child-allow-env",
        action="append",
        default=[],
        help=(
            "non-credential child environment names forwarded to the launched "
            "process; required/allowed credentials are withheld unless listed here"
        ),
    )
    safe_parser.add_argument(
        "--protect-credentials",
        action="store_true",
        help=(
            "strip unrelated inherited variables, isolate default XDG state dirs and "
            "append credential read denials plus shell denial in a temporary config"
        ),
    )
    safe_parser.add_argument("safe_command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        if args.command == "inventory":
            report = _inventory_command(args)
            print(_redact_output(report, {}))
            return 0
        if args.command == "safe-run":
            return _safe_run_command(args)
        report, status, canaries = _scan_command(args)
        print(_redact_output(report, canaries))
        return status
    except ValueError as error:
        print(f"secrets: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
