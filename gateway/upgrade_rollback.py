#!/usr/bin/env python3
"""Compatibility checks and safe rollback around the managed update journal.

This module composes ``update_journal`` and ``service_lifecycle`` rather than
changing either one.  It adds:

* fail-closed client, gateway, plugin, configuration and data compatibility
  checks for every adjacent release pair in a chain, including a recoverable
  plan requirement for irreversible migrations;
* private backups of explicitly owned settings and service metadata;
* injected health controls that must verify authenticated discovery and both
  client launch paths before a host is marked healthy;
* automatic restoration in a safe order after failed activation, stale live
  state or failed health checks;
* resumable, observed-state rollback when another host is unreachable; and
* retained evidence with paths and credential-like values redacted.

No caller-supplied callback in this module performs a network operation by
default and all fixtures use disposable homes.  Mutating operations require an
explicit ``apply=True``.
"""

from __future__ import annotations

from contextlib import ExitStack
from hashlib import sha256
import inspect
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request

import install_inventory
import linux_services
import managed_jobs
import service_lifecycle
import setup_service
import update_journal

PLAN_VERSION = 1
STATE_VERSION = 1
COMPONENTS = ("client", "gateway", "plugin", "configuration", "data")
COMPONENT_ALIASES = {"config": "configuration", "plugins": "plugin"}
CLIENT_LAUNCH_PATHS = ("terminal", "desktop")
HEALTH_CHECKS = ("discovery", "terminal", "desktop")
PLAN_NAME = ".opencode-stack-upgrade-rollback-plan.json"
STATE_NAME = ".opencode-stack-upgrade-rollback.json"
BACKUP_NAME = ".opencode-stack-upgrade-rollback-backups"
RECORD_LIMIT = 4 * 1024 * 1024
FILE_LIMIT = 10_000_000
EVIDENCE_LIMIT = 500
DIGEST = re.compile(r"^[0-9a-f]{64}$")
VERSION_TEXT = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9@._+\[\]=:/-]{0,127}$")

DEFAULT_OWNED_PATHS = (
    "Library/LaunchAgents/.opencode-stack-service-lifecycle.json",
    "Library/LaunchAgents/.opencode-stack-managed-jobs/backup.json",
    ".config/rex/gateway-private/providers.json",
    ".config/rex/gateway-private/start-litellm.sh",
    ".config/rex/gateway-private/.opencode-stack-setup-service.json",
    ".config/opencode/.opencode-stack-migration.json",
    ".config/opencode/opencode.json",
    ".config/systemd/user/.opencode-stack-managed-units/manifest.json",
    ".config/systemd/user/.opencode-stack-managed-units/state.json",
)

# Safe restoration order: stop/restore services and their metadata first, then
# private service inputs, then client/plugin configuration and finally data.
RESTORE_ORDER = (
    "managed_jobs",
    "service_metadata",
    "service_inputs",
    "plugin",
    "configuration",
    "client",
    "data",
)

_SECRET_PATTERNS = (
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{4,}", re.I),
    re.compile(r"\b(?:sk|pk)-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{8,}|xox[baprs]-[A-Za-z0-9-]{8,})"),
    re.compile(r"\bAKIA[0-9A-Z]{12,}"),
    re.compile(
        r"(?:api[_-]?key|access[_-]?key|token|secret|password|authorization)="
        r"[^&\s]+",
        re.I,
    ),
    re.compile(r"(?:/[A-Za-z0-9._+@-]+){2,}"),
)


class UpgradeRollbackError(ValueError):
    """A safe diagnostic that never includes credential values."""


class CompatibilityError(UpgradeRollbackError):
    """A release transition is incompatible or lacks a recoverable plan."""


class HealthCheckError(UpgradeRollbackError):
    """Injected health controls rejected a release or launch path."""


class HostUnreachable(UpgradeRollbackError):
    """A host is unavailable; no unsafe mutation is attempted on it."""


def _require(condition, message, error=UpgradeRollbackError):
    if not condition:
        raise error(message)


def _canonical(value):
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("ascii")
    except (TypeError, ValueError):
        raise UpgradeRollbackError("value must contain finite JSON data") from None


def _digest(value):
    return sha256(_canonical(value)).hexdigest()


def _sha256(data):
    return sha256(data).hexdigest()


def _safe_component(value):
    if not isinstance(value, str):
        return None
    return COMPONENT_ALIASES.get(value, value)


def _valid_relative(value):
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or "\x00" in value
        or value.startswith(("/", "~"))
        or value.endswith("/")
        or any(ord(ch) < 32 for ch in value)
    ):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def _normalize_release(release, index):
    _require(isinstance(release, dict), f"release {index} must be an object", CompatibilityError)
    revision = release.get("revision")
    _require(
        isinstance(revision, str) and bool(VERSION_TEXT.fullmatch(revision)),
        f"release {index} has an invalid revision",
        CompatibilityError,
    )
    raw_components = release.get("components")
    _require(
        isinstance(raw_components, dict),
        f"release {revision} must contain components",
        CompatibilityError,
    )
    components = {}
    for raw_name, raw_value in raw_components.items():
        name = _safe_component(raw_name)
        _require(
            name in COMPONENTS,
            f"unsupported component in release {revision}",
            CompatibilityError,
        )
        _require(name not in components, f"duplicate component in release {revision}", CompatibilityError)
        value = str(raw_value) if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool) else raw_value
        _require(
            isinstance(value, str) and bool(VERSION_TEXT.fullmatch(value)),
            f"invalid {name} version in release {revision}",
            CompatibilityError,
        )
        components[name] = value
    missing = [name for name in COMPONENTS if name not in components]
    _require(
        not missing,
        f"release {revision} is missing components: {', '.join(missing)}",
        CompatibilityError,
    )
    migrations = release.get("migrations", [])
    _require(isinstance(migrations, list), f"invalid migrations in release {revision}", CompatibilityError)
    normalized_migrations = []
    for migration in migrations:
        _require(
            isinstance(migration, dict),
            f"invalid migration in release {revision}",
            CompatibilityError,
        )
        component = _safe_component(migration.get("component"))
        _require(component in COMPONENTS, f"invalid migration component in {revision}", CompatibilityError)
        source = migration.get("from")
        target = migration.get("to")
        _require(
            isinstance(source, str) and bool(source)
            and isinstance(target, str) and bool(target),
            f"invalid migration bounds in {revision}",
            CompatibilityError,
        )
        irreversible = migration.get("irreversible", False)
        recoverable = migration.get("recoverable", True)
        _require(type(irreversible) is bool and type(recoverable) is bool,
                 f"invalid migration flags in {revision}", CompatibilityError)
        entry = {
            "component": component,
            "from": source,
            "to": target,
            "irreversible": irreversible,
            "recoverable": recoverable,
        }
        for key in ("plan", "recoverable_plan"):
            if key in migration:
                entry[key] = migration[key]
        normalized_migrations.append(entry)
    normalized = {
        "revision": revision,
        "components": components,
        "migrations": normalized_migrations,
    }
    if "compatible_from" in release:
        declared = release["compatible_from"]
        _require(
            isinstance(declared, dict) and declared,
            f"invalid compatible_from in release {revision}",
            CompatibilityError,
        )
        normalized_declared = {}
        for raw_name, allowed in declared.items():
            name = _safe_component(raw_name)
            _require(
                name in COMPONENTS and name not in normalized_declared,
                f"invalid compatible_from component in release {revision}",
                CompatibilityError,
            )
            if allowed == "*":
                normalized_declared[name] = "*"
            else:
                _require(
                    isinstance(allowed, list)
                    and all(isinstance(item, str) and item for item in allowed),
                    f"invalid compatible_from entry in release {revision}",
                    CompatibilityError,
                )
                normalized_declared[name] = list(allowed)
        normalized["compatible_from"] = normalized_declared
    return normalized


def _rule_entries_from_mapping(mapping):
    entries = []
    for raw_target, value in mapping.items():
        target = raw_target
        if isinstance(value, bool):
            compatible = value
        elif isinstance(value, dict):
            compatible = value.get("compatible", True)
            _require(type(compatible) is bool, "invalid compatibility flag", CompatibilityError)
        elif isinstance(value, str) or value == "*":
            compatible = True
        else:
            raise CompatibilityError("invalid compatibility rule")
        entries.append({"to": target, "compatible": compatible})
    return entries


def _normalize_rule_list(raw, component=None):
    rules = []
    if raw is None:
        return rules
    if isinstance(raw, dict):
        if "from" in raw or "to" in raw:
            entries = [raw]
        else:
            entries = []
            for source, allowed in raw.items():
                if isinstance(allowed, dict):
                    if "to" in allowed or "compatible" in allowed:
                        if "to" in allowed:
                            targets = allowed["to"]
                            compatible_default = allowed.get("compatible", True)
                            _require(type(compatible_default) is bool,
                                     "invalid compatibility flag", CompatibilityError)
                            if targets is None or targets == "*":
                                targets_list = [targets]
                            elif isinstance(targets, list):
                                targets_list = targets
                            else:
                                targets_list = [targets]
                            for target in targets_list:
                                entries.append({
                                    "from": source,
                                    "to": target,
                                    "compatible": compatible_default,
                                })
                        else:
                            compatible = allowed["compatible"]
                            if isinstance(compatible, list):
                                for target in compatible:
                                    entries.append({
                                        "from": source, "to": target, "compatible": True,
                                    })
                            elif compatible == "*":
                                entries.append({
                                    "from": source, "to": None, "compatible": True,
                                })
                            elif type(compatible) is bool:
                                entries.append({
                                    "from": source, "to": None, "compatible": compatible,
                                })
                            else:
                                raise CompatibilityError("invalid compatibility flag")
                    else:
                        for item in _rule_entries_from_mapping(allowed):
                            item["from"] = source
                            entries.append(item)
                elif isinstance(allowed, list):
                    for target in allowed:
                        entries.append({"from": source, "to": target, "compatible": True})
                else:
                    entries.append({
                        "from": source,
                        "to": None,
                        "compatible": bool(allowed),
                    })
    elif isinstance(raw, list):
        entries = raw
    else:
        raise CompatibilityError("invalid compatibility rules")
    for entry in entries:
        _require(isinstance(entry, dict), "invalid compatibility rule", CompatibilityError)
        source = entry.get("from")
        target = entry.get("to")
        _require(isinstance(source, str) or source == "*", "invalid compatibility source", CompatibilityError)
        _require(
            target is None or isinstance(target, str) or target == "*",
            "invalid compatibility target",
            CompatibilityError,
        )
        compatible = entry.get("compatible", True)
        _require(type(compatible) is bool, "invalid compatibility flag", CompatibilityError)
        rule_component = (
            _safe_component(entry.get("component"))
            if entry.get("component") is not None else component
        )
        if rule_component != "*":
            _require(
                rule_component in COMPONENTS,
                "compatibility rule must name a supported component",
                CompatibilityError,
            )
        rules.append({
            "component": rule_component,
            "from": source,
            "to": None if target is None else target,
            "compatible": compatible,
        })
    return rules


def _normalize_compatibility(raw):
    if raw is None:
        return []
    if isinstance(raw, list):
        return _normalize_rule_list(raw)
    if not isinstance(raw, dict):
        raise CompatibilityError("compatibility must be an object or list")
    rules = []
    for key, value in raw.items():
        component = _safe_component(key)
        if component in COMPONENTS:
            rules.extend(_normalize_rule_list(value, component))
        elif key in ("rules", "transitions", "edges"):
            rules.extend(_normalize_rule_list(value))
        else:
            raise CompatibilityError("compatibility contains an unsupported component")
    return rules


def _normalize_migration_plans(raw):
    if raw is None:
        return {}
    _require(isinstance(raw, dict), "migration plans must be an object", CompatibilityError)
    result = {}

    def add(component, source, target, value):
        component = _safe_component(component)
        _require(component in COMPONENTS, "invalid migration plan component", CompatibilityError)
        _require(
            isinstance(source, str) and source and isinstance(target, str) and target,
            "invalid migration plan bounds",
            CompatibilityError,
        )
        result[f"{component}:{source}:{target}"] = value

    for key, value in raw.items():
        if isinstance(key, str) and ":" in key:
            parts = key.split(":")
            _require(len(parts) == 3, "invalid migration plan key", CompatibilityError)
            add(*parts, value)
        elif isinstance(key, str) and "/" in key:
            parts = key.split("/")
            _require(len(parts) == 3, "invalid migration plan key", CompatibilityError)
            add(*parts, value)
        elif _safe_component(key) in COMPONENTS:
            component = _safe_component(key)
            if isinstance(value, list):
                for item in value:
                    _require(
                        isinstance(item, dict)
                        and "from" in item and "to" in item
                        and ("plan" in item or "recoverable_plan" in item),
                        "invalid migration plan entry",
                        CompatibilityError,
                    )
                    plan = item.get("plan", item.get("recoverable_plan"))
                    add(component, item["from"], item["to"], plan)
            elif isinstance(value, dict):
                for source, targets in value.items():
                    if isinstance(targets, dict) and any(
                            target in targets for target in ("plan", "recoverable_plan")):
                        # A nested single-entry mapping uses explicit from/to keys.
                        add(component, targets.get("from", source), targets.get("to"), targets)
                        continue
                    if isinstance(targets, dict):
                        for target, plan in targets.items():
                            if isinstance(plan, dict) and any(
                                    key in plan for key in ("plan", "recoverable_plan")):
                                plan = plan.get("plan", plan.get("recoverable_plan"))
                            add(component, source, target, plan)
                    elif isinstance(targets, list):
                        for item in targets:
                            _require(
                                isinstance(item, dict) and "to" in item,
                                "invalid migration plan entry",
                                CompatibilityError,
                            )
                            add(component, source, item["to"],
                                item.get("plan", item.get("recoverable_plan")))
                    else:
                        raise CompatibilityError("invalid migration plan entry")
            else:
                raise CompatibilityError("invalid migration plan entry")
        else:
            raise CompatibilityError("migration plan keys must name component:from:to")
    return result


def _plan_is_recoverable(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        if value.get("recoverable") is False:
            return False
        if "backup" in value or "restore" in value:
            return bool(value.get("backup")) and bool(value.get("restore"))
        if "plan" in value:
            return bool(value.get("plan"))
        return bool(value)
    return False


def _find_rule(rules, component, source, target, desired_release):
    matched = []
    for rule in rules:
        if rule["component"] not in (component, "*"):
            continue
        if rule["from"] not in (source, "*"):
            continue
        if rule["to"] not in (target, "*", None):
            continue
        matched.append(rule["compatible"])
    if matched:
        return all(matched)
    declared = desired_release.get("compatible_from")
    if isinstance(declared, dict):
        allowed = declared.get(component, declared.get(
            "configuration" if component == "configuration" else component))
        if isinstance(allowed, list):
            return source in [str(item) for item in allowed]
        if allowed == "*":
            return True
    return None


def validate_compatibility_chain(releases, *, compatibility=None, migration_plans=None):
    """Validate every adjacent pair in a release chain before any write.

    Each release contains all five components.  A component whose version
    changes must be authorized by an explicit compatibility rule (or by the
    desired release's ``compatible_from`` map).  Irreversible migrations also
    require a recoverable plan in ``migration_plans`` or on the migration.
    Returns normalized releases, rules, plans and the checked pairs.
    """
    _require(
        isinstance(releases, (list, tuple)) and len(releases) >= 2,
        "release chain must contain at least two releases",
        CompatibilityError,
    )
    normalized = [_normalize_release(release, index) for index, release in enumerate(releases)]
    revisions = [release["revision"] for release in normalized]
    _require(len(set(revisions)) == len(revisions), "release revisions must be unique", CompatibilityError)
    rules = _normalize_compatibility(compatibility)
    plans = _normalize_migration_plans(migration_plans)
    checked = []
    for previous, desired in zip(normalized, normalized[1:]):
        pair = {
            "from": previous["revision"],
            "to": desired["revision"],
            "components": {},
            "migrations": [],
        }
        for component in COMPONENTS:
            source = previous["components"][component]
            target = desired["components"][component]
            if source == target:
                pair["components"][component] = {"from": source, "to": target, "compatible": True}
                continue
            decision = _find_rule(rules, component, source, target, desired)
            _require(
                decision is not None,
                f"no compatibility rule for {component} {source} -> {target} "
                f"({previous['revision']} -> {desired['revision']})",
                CompatibilityError,
            )
            _require(
                decision,
                f"incompatible {component} transition {source} -> {target} "
                f"({previous['revision']} -> {desired['revision']})",
                CompatibilityError,
            )
            pair["components"][component] = {"from": source, "to": target, "compatible": True}
        for migration in desired["migrations"]:
            component = migration["component"]
            source = previous["components"][component]
            target = desired["components"][component]
            if migration["from"] != source or migration["to"] != target:
                continue
            key = f"{component}:{source}:{target}"
            plan = plans.get(key, migration.get("plan", migration.get("recoverable_plan")))
            plan = _normalize_migration_plan_value(plan)
            if migration["irreversible"] or not migration["recoverable"]:
                _require(
                    _plan_is_recoverable(plan),
                    f"irreversible {component} migration {source} -> {target} requires a "
                    f"recoverable plan ({previous['revision']} -> {desired['revision']})",
                    CompatibilityError,
                )
            pair["migrations"].append({
                "component": component,
                "from": source,
                "to": target,
                "irreversible": migration["irreversible"],
                "recoverable": migration["recoverable"],
                "plan": plan,
            })
        checked.append(pair)
    return normalized, rules, plans, checked


def _normalize_migration_plan_value(value):
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return value


def _is_private_json(value):
    return isinstance(value, dict)


def build_plan(
    deployment,
    hosts,
    releases,
    *,
    compatibility=None,
    migration_plans=None,
    owned_paths=None,
):
    """Build a plan bound to the existing update journal plan."""
    normalized, rules, plans, checked = validate_compatibility_chain(
        releases, compatibility=compatibility, migration_plans=migration_plans,
    )
    owned = list(DEFAULT_OWNED_PATHS if owned_paths is None else owned_paths)
    _require(
        isinstance(owned, list) and owned
        and all(_valid_relative(path) for path in owned),
        "owned paths must be canonical relative paths",
    )
    _require(len(set(owned)) == len(owned), "duplicate owned path")
    journal_plan = update_journal.build_plan(deployment, hosts)
    plan = {
        "version": PLAN_VERSION,
        "deployment": journal_plan["deployment"],
        "journal_plan": journal_plan,
        "releases": normalized,
        "compatibility": rules,
        "migration_plans": plans,
        "owned_paths": owned,
    }
    return validate_plan(plan, checked=checked)


def validate_plan(plan, *, checked=None):
    """Recompute compatibility and the journal plan before any caller trusts it."""
    _require(
        isinstance(plan, dict)
        and set(plan) == {
            "version", "deployment", "journal_plan", "releases",
            "compatibility", "migration_plans", "owned_paths",
        },
        "invalid upgrade rollback plan",
    )
    _require(type(plan["version"]) is int and plan["version"] == PLAN_VERSION,
             "unsupported upgrade rollback plan version")
    update_journal.validate_plan(plan["journal_plan"])
    _require(plan["deployment"] == plan["journal_plan"]["deployment"],
             "upgrade rollback plan deployment differs from journal plan")
    normalized, rules, plans, checked_now = validate_compatibility_chain(
        plan["releases"],
        compatibility=plan["compatibility"],
        migration_plans=plan["migration_plans"],
    )
    _require(_canonical(normalized) == _canonical(plan["releases"]),
             "upgrade rollback plan releases are not normalized")
    _require(_canonical(rules) == _canonical(plan["compatibility"])
             and _canonical(plans) == _canonical(plan["migration_plans"]),
             "upgrade rollback plan compatibility is not normalized")
    _require(
        isinstance(plan["owned_paths"], list) and plan["owned_paths"]
        and all(_valid_relative(path) for path in plan["owned_paths"])
        and len(set(plan["owned_paths"])) == len(plan["owned_paths"]),
        "invalid owned paths in upgrade rollback plan",
    )
    if checked is not None and _canonical(checked) != _canonical(checked_now):
        raise CompatibilityError("compatibility check differs from plan")
    return plan


def plan_id(plan):
    validate_plan(plan)
    return _digest(plan)


def _deployment_fd(stack, directory):
    path = Path(directory)
    return managed_jobs.absolute_directory(stack, path)


def _read_json_file(directory, name, limit=RECORD_LIMIT):
    with ExitStack() as stack:
        fd = _deployment_fd(stack, directory)
        if managed_jobs.file_at(fd, name, limit, optional=True) is None:
            return None
        return managed_jobs.read_json(managed_jobs.private_file(fd, name, limit))


def _write_json_file(directory, name, value):
    data = _canonical(value) + b"\n"
    with ExitStack() as stack:
        fd = _deployment_fd(stack, directory)
        scratch = name + "." + os.urandom(8).hex() + ".tmp"
        managed_jobs.write_new(fd, scratch, data)
        try:
            os.replace(scratch, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            try:
                os.unlink(scratch, dir_fd=fd)
            except OSError:
                pass
            raise
        os.fsync(fd)


def write_plan(directory, plan):
    """Store the immutable upgrade plan and its matching update journal plan."""
    validate_plan(plan)
    existing = _read_json_file(directory, PLAN_NAME)
    if existing is not None:
        _require(_canonical(existing) == _canonical(plan),
                 "upgrade rollback plan is immutable; existing plan differs")
        update_journal.write_plan(directory, plan["journal_plan"])
        return plan_id(plan)
    update_journal.write_plan(directory, plan["journal_plan"])
    _write_json_file(directory, PLAN_NAME, plan)
    return plan_id(plan)


def read_plan(directory):
    plan = _read_json_file(directory, PLAN_NAME)
    _require(plan is not None, "upgrade rollback plan is missing")
    return validate_plan(plan)


def _new_state(plan):
    return {
        "version": STATE_VERSION,
        "plan": plan_id(plan),
        "deployment": plan["deployment"],
        "phase": "idle",
        "journal_rollback_started": False,
        "direct_rollback": False,
        "hosts": {
            name: {
                "backup": None,
                "baseline": None,
                "post_apply": None,
                "desired_artifacts": None,
                "rollback": "none",
                "rolled_back": False,
                "preserved_edits": [],
                "health": {},
                "pending_reason": None,
                "activated": None,
                "skipped": False,
            }
            for name in sorted(plan["journal_plan"]["hosts"])
        },
        "failure": None,
        "evidence": [],
    }


def _validate_state(state, plan):
    _require(
        isinstance(state, dict)
        and set(state) == {
            "version", "plan", "deployment", "phase", "journal_rollback_started",
            "direct_rollback", "hosts", "failure", "evidence",
        },
        "invalid upgrade rollback state",
    )
    _require(type(state["version"]) is int and state["version"] == STATE_VERSION,
             "unsupported upgrade rollback state version")
    _require(state["plan"] == plan_id(plan) and state["deployment"] == plan["deployment"],
             "upgrade rollback state belongs to another plan")
    _require(state["phase"] in (
        "idle", "applying", "activating", "applied", "rolling-back",
        "rollback-incomplete", "rolled-back", "failed",
    ), "invalid upgrade rollback phase")
    _require(type(state["journal_rollback_started"]) is bool
             and type(state["direct_rollback"]) is bool,
             "invalid rollback flags in state")
    _require(isinstance(state["hosts"], dict)
             and set(state["hosts"]) == set(plan["journal_plan"]["hosts"]),
             "upgrade rollback hosts differ from plan")
    for name, entry in state["hosts"].items():
        _require(
            isinstance(entry, dict)
            and set(entry) == {
                "backup", "baseline", "post_apply", "desired_artifacts",
                "rollback", "rolled_back", "preserved_edits", "health", "pending_reason",
                "activated", "skipped",
            },
            f"invalid host state: {name}",
        )
        _require(entry["rollback"] in ("none", "pending", "complete"),
                 f"invalid host rollback state: {name}")
        _require(type(entry["rolled_back"]) is bool, f"invalid host rolled-back flag: {name}")
        _require(entry["activated"] in (None, True, False),
                 f"invalid host activated flag: {name}")
        _require(type(entry["skipped"]) is bool, f"invalid host skipped flag: {name}")
        _require(isinstance(entry["preserved_edits"], list), f"invalid preserved edits: {name}")
        _require(isinstance(entry["health"], dict), f"invalid health evidence: {name}")
    _require(isinstance(state["evidence"], list) and len(state["evidence"]) <= EVIDENCE_LIMIT,
             "invalid evidence list in state")
    return state


def _load_state(directory, plan):
    state = _read_json_file(directory, STATE_NAME)
    if state is None:
        return _new_state(plan)
    return _validate_state(state, plan)


def _save_state(directory, plan, state):
    _validate_state(state, plan)
    _write_json_file(directory, STATE_NAME, state)


def read_evidence(directory):
    """Return retained redacted evidence without changing any host."""
    plan = read_plan(directory)
    state = _load_state(directory, plan)
    return json.loads(json.dumps(state["evidence"]))


def _redact(message, homes=(), secrets=()):
    text = str(message or "")
    for secret in sorted((str(item) for item in secrets if item), key=len, reverse=True):
        if len(secret) >= 4:
            text = text.replace(secret, "<redacted>")
    for home in sorted((str(item) for item in homes if item), key=len, reverse=True):
        if home:
            text = text.replace(home, "<path>")
            try:
                text = text.replace(os.path.realpath(home), "<path>")
            except OSError:
                pass
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("<redacted>", text)
    return text[:400]


def _runtime_secrets(runtime):
    env = runtime.get("env") if isinstance(runtime, dict) else None
    if not isinstance(env, dict):
        return []
    values = []
    for key, value in env.items():
        if (isinstance(key, str) and isinstance(value, str)
                and len(value) >= 6
                and any(token in key.upper() for token in (
                    "KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL"))):
            values.append(value)
    return values


def _all_runtime_secrets(hosts):
    values = []
    for runtime in (hosts or {}).values():
        values.extend(_runtime_secrets(runtime))
    return values


def _add_evidence(directory, plan, state, homes, host, operation, check, ok, detail=None,
                  secrets=(), stage=None):
    entry = {
        "host": host,
        "operation": operation,
        "check": check,
        "ok": bool(ok),
        "error": None if ok else _redact(detail or "failed", homes=homes, secrets=secrets),
    }
    if stage is not None:
        entry["stage"] = stage
    state["evidence"].append(entry)
    if len(state["evidence"]) > EVIDENCE_LIMIT:
        del state["evidence"][:-EVIDENCE_LIMIT]
    if host in state["hosts"]:
        state["hosts"][host]["health"][check] = "ok" if ok else "failed"
    _save_state(directory, plan, state)
    return entry


def _invoke_callback(function, *, home, env, check, revision, host, phase,
                     expected_version=None):
    available = {
        "home": home,
        "env": env,
        "check": check,
        "surface": check,
        "revision": revision,
        "host": host,
        "phase": phase,
        "expected_version": expected_version,
    }
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return function(home, env)
    parameters = list(signature.parameters.values())
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters):
        return function(**available)
    required = [
        param for param in parameters
        if param.default is inspect.Parameter.empty
        and param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    ]
    if all(
        param.kind is not inspect.Parameter.POSITIONAL_ONLY and param.name in available
        for param in required
    ) and not any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in parameters):
        kwargs = {}
        for param in parameters:
            if param.kind is inspect.Parameter.POSITIONAL_ONLY:
                continue
            if param.name in available:
                kwargs[param.name] = available[param.name]
            elif param.default is inspect.Parameter.empty:
                break
        else:
            return function(**kwargs)
    positional = [home, env, check, revision, host, phase]
    if any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in parameters):
        return function(*positional)
    count = len([param for param in parameters if param.kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )])
    return function(*positional[:count])


def _invoke_context(function, available, positional_order):
    """Call an injected callback with named or positional values as supported."""
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return function(*(available[name] for name in positional_order))
    parameters = list(signature.parameters.values())
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters):
        return function(**available)
    required = [
        param for param in parameters
        if param.default is inspect.Parameter.empty
        and param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    ]
    if (
        not any(param.kind is inspect.Parameter.POSITIONAL_ONLY for param in parameters)
        and not any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in parameters)
        and all(param.name in available for param in required)
    ):
        kwargs = {}
        for param in parameters:
            if param.name in available:
                kwargs[param.name] = available[param.name]
            elif param.default is inspect.Parameter.empty:
                break
        else:
            return function(**kwargs)
    if any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in parameters):
        return function(*(available[name] for name in positional_order))
    count = len([param for param in parameters if param.kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )])
    return function(*(available[name] for name in positional_order[:count]))


def _explicit_client_binary(runtime, check):
    """Only an explicitly configured client path is accepted; never search PATH."""
    binaries = runtime.get("client_binaries")
    if not isinstance(binaries, dict):
        return None
    configured = binaries.get(check) or binaries.get("cli" if check == "terminal" else check)
    if not isinstance(configured, str) or not configured.strip():
        return None
    path = Path(configured)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        return None
    return str(path)


def _client_probe_env(env):
    """Minimal environment: no inherited provider or generic credentials."""
    safe = {}
    if isinstance(env, dict):
        for key in ("HOME", "LANG", "LC_ALL", "TMPDIR"):
            value = env.get(key)
            if isinstance(value, str) and value:
                safe[key] = value
    return safe


def _parse_client_version(output):
    """Parse opencode v2.7.0 and plain/semver style --version output."""
    text = (output or "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"^(?:opencode\s+)?v?(\d+(?:\.\d+)+(?:[-+][A-Za-z0-9.-]+)?)$", line, re.I)
        if match:
            return match.group(1)
    match = re.search(r"\bv?(\d+(?:\.\d+)+(?:[-+][A-Za-z0-9.-]+)?)\b", text)
    return match.group(1) if match else ""


def _default_client_probe(runtime, *, check, home, env, expected_version):
    """Probe the explicitly configured client binary for the expected version."""
    binary = _explicit_client_binary(runtime, check)
    if not binary:
        return {
            "ok": False,
            "error": f"installed {check} client binary path is not explicitly configured",
        }
    try:
        completed = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            env=_client_probe_env(env),
            check=False,
        )
    except Exception:
        return {"ok": False, "error": f"{check} client version probe could not run"}
    if completed.returncode != 0:
        return {
            "ok": False,
            "error": f"{check} client version probe exited {completed.returncode}",
        }
    version = _parse_client_version(completed.stdout or completed.stderr)
    if not version:
        return {"ok": False, "error": f"{check} client version probe returned no version"}
    if expected_version is not None and version != expected_version:
        return {
            "ok": False,
            "version": version,
            "error": f"{check} client version {version} does not match {expected_version}",
        }
    return {"ok": True, "version": version}


def _loopback_hostname(hostname):
    host = (hostname or "").strip().lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _pinned_loopback_discovery_url(raw_url):
    """Accept only an http(s) URL pinned to a literal loopback endpoint."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    parsed = urllib.parse.urlsplit(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if not parsed.hostname or not _loopback_hostname(parsed.hostname):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname.lower()
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    path = parsed.path or "/"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, path, parsed.query, ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def _default_discovery_probe(runtime, *, home, env):
    """Verify explicit scoped discovery credential against pinned loopback only."""
    url = runtime.get("discovery_url") or runtime.get("gateway_url")
    if url is None and isinstance(env, dict):
        url = env.get("OPENCODE_GATEWAY_DISCOVERY_URL")
    pinned = _pinned_loopback_discovery_url(url)
    if pinned is None:
        return {
            "ok": False,
            "error": "authenticated discovery requires an explicit loopback endpoint",
        }
    token = runtime.get("discovery_token")
    if token is None and isinstance(env, dict):
        token = env.get("OPENCODE_GATEWAY_DISCOVERY_TOKEN")
    if not isinstance(token, str) or not token.strip() or "\r" in token or "\n" in token:
        return {"ok": False, "error": "authenticated discovery scoped token is missing"}
    token = token.strip()
    request = urllib.request.Request(
        pinned,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
    )
    try:
        with opener.open(request, timeout=5) as response:
            if response.status != 200:
                return {"ok": False, "error": f"authenticated discovery returned {response.status}"}
            if getattr(response, "geturl", lambda: pinned)() != pinned:
                return {"ok": False, "error": "authenticated discovery endpoint changed"}
            body = response.read(2 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"authenticated discovery returned HTTP {exc.code}"}
    except Exception:
        return {"ok": False, "error": "authenticated discovery request failed"}
    if len(body) > 2 * 1024 * 1024:
        return {"ok": False, "error": "authenticated discovery response is too large"}
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return {"ok": False, "error": "authenticated discovery response is not JSON"}
    if isinstance(payload, dict):
        if payload.get("ok") is False or payload.get("status") in ("error", "unauthenticated"):
            return {"ok": False, "error": "authenticated discovery reported failure"}
        models = payload.get("data", payload.get("models"))
    else:
        models = None
    if not isinstance(models, list) or not models or any(
        not isinstance(model, dict) or not isinstance(model.get("id"), str)
        or not model["id"].strip() for model in models
    ):
        return {"ok": False, "error": "authenticated discovery model list is invalid"}
    return {"ok": True, "authenticated": True}


def _default_health_controls(runtime, home, env):
    discovery_probe = runtime.get("discovery_probe")
    client_probe = runtime.get("client_probe")

    def discovery(**context):
        probe = discovery_probe if callable(discovery_probe) else _default_discovery_probe
        if callable(discovery_probe):
            return _invoke_context(
                discovery_probe,
                context,
                ("home", "env", "check", "revision", "host", "phase", "expected_version"),
            )
        try:
            return _default_discovery_probe(runtime, home=home, env=env)
        except Exception:
            return {"ok": False, "error": "authenticated discovery failed"}

    def client(check):
        def probe(**context):
            if callable(client_probe):
                return _invoke_context(
                    client_probe,
                    context,
                    ("home", "env", "check", "revision", "host", "phase", "expected_version"),
                )
            try:
                return _default_client_probe(
                    runtime,
                    check=context.get("check", check),
                    home=home,
                    env=env,
                    expected_version=context.get("expected_version"),
                )
            except Exception:
                return {"ok": False, "error": f"{check} client version probe failed"}
        return probe

    return {
        "discovery": discovery,
        "terminal": client("terminal"),
        "desktop": client("desktop"),
    }


def _resolve_health_controls(host_name, runtime, health):
    defaults = None if health is not None or runtime.get("health") is not None else (
        _default_health_controls(
            runtime,
            Path(runtime["home"]),
            runtime.get("env") if isinstance(runtime.get("env"), dict) else os.environ,
        )
    )
    source = health if health is not None else runtime.get("health")
    if source is None:
        source = runtime
    if isinstance(source, dict):
        if (
            host_name in source
            and not any(key in source for key in (
                "discovery", "authenticated_discovery", "discover", "terminal", "desktop",
                "launch", "health", "health_check", "client", "launches",
            ))
        ):
            source = source[host_name]
        if not isinstance(source, dict):
            source = {"health": source}
        discovery = (
            source.get("discovery")
            or source.get("authenticated_discovery")
            or source.get("discover")
            or source.get("authenticated")
            or source.get("discovery_check")
        )
        launch = source.get("launch") or source.get("launches")
        client_source = source.get("client") if isinstance(source.get("client"), dict) else {}
        if isinstance(launch, dict):
            terminal = (
                launch.get("terminal") or launch.get("cli") or launch.get("terminal_launch")
            )
            desktop = (
                launch.get("desktop") or launch.get("tui") or launch.get("desktop_launch")
            )
        else:
            terminal = (
                source.get("terminal") or source.get("launch_terminal")
                or source.get("terminal_launch") or source.get("cli")
                or client_source.get("terminal") or client_source.get("cli")
            )
            desktop = (
                source.get("desktop") or source.get("launch_desktop")
                or source.get("desktop_launch") or source.get("tui")
                or client_source.get("desktop") or client_source.get("tui")
            )
        generic = source.get("health") or source.get("health_check")
        discovery = discovery or generic
        terminal = terminal or generic
        desktop = desktop or generic
    elif callable(source):
        discovery = terminal = desktop = source
    else:
        discovery = terminal = desktop = None
    if defaults is not None:
        env = runtime.get("env") or {}
        url = runtime.get("discovery_url") or runtime.get("gateway_url") or env.get("OPENCODE_GATEWAY_DISCOVERY_URL")
        token = runtime.get("discovery_token") or env.get("OPENCODE_GATEWAY_DISCOVERY_TOKEN")
        if callable(runtime.get("discovery_probe")) or (
            _pinned_loopback_discovery_url(url) and isinstance(token, str) and token.strip()
            and "\r" not in token and "\n" not in token
        ):
            discovery = discovery or defaults["discovery"]
        if callable(runtime.get("client_probe")) or _explicit_client_binary(runtime, "terminal"):
            terminal = terminal or defaults["terminal"]
        if callable(runtime.get("client_probe")) or _explicit_client_binary(runtime, "desktop"):
            desktop = desktop or defaults["desktop"]
    return {"discovery": discovery, "terminal": terminal, "desktop": desktop}


def _resolve_runtime_control(runtime, key):
    value = runtime.get(key)
    if callable(value):
        return value
    return value


def _installer_results_requested(hosts, health):
    if isinstance(health, dict):
        if "installer_health" in health:
            return True
        if any(
            isinstance(value, dict) and "installer_health" in value
            for value in health.values()
        ):
            return True
    return any("installer_health" in runtime for runtime in hosts.values())


def _host_reachable(host_name, runtime):
    raw = runtime.get("reachable", runtime.get("probe", runtime.get("available", True)))
    if callable(raw):
        try:
            value = _invoke_context(
                raw,
                {"host": host_name, "name": host_name,
                 "home": Path(runtime["home"]), "phase": "reachability"},
                ("host", "home"),
            )
        except Exception:
            return False
        return bool(value)
    return bool(raw)


def _require_healthy_controls(plan, hosts, health, operation):
    for host_name in sorted(plan["journal_plan"]["hosts"]):
        runtime = hosts.get(host_name)
        _require(isinstance(runtime, dict), f"missing host runtime: {host_name}")
        controls = _resolve_health_controls(host_name, runtime, health)
        missing = [check for check in HEALTH_CHECKS if not callable(controls[check])]
        _require(
            not missing,
            f"host {host_name} is missing injected health controls for: {', '.join(missing)}",
        )


def _health_failure_detail(result):
    if isinstance(result, dict):
        if result.get("ok") is False or result.get("status") in ("failed", "error", "unhealthy"):
            return result.get("error") or result.get("message") or "health control reported failure"
        if result.get("ok") is True or result.get("status") in ("ok", "healthy", "ready"):
            return None
        return "health control returned an unrecognized result"
    if result is False or result is None:
        return "health control returned false"
    if isinstance(result, str):
        return None if result.strip() else "health control returned an empty result"
    if isinstance(result, (int, float)) and not isinstance(result, bool) and result == 0:
        return "health control returned false"
    return None


def _installer_result(host_name, value):
    """Validate an installer health report without trusting arbitrary fields."""
    _require(isinstance(value, dict), f"installer health result for {host_name} must be an object")
    steps = value.get("steps")
    if steps is None:
        steps = {}
    _require(isinstance(steps, dict), f"installer steps for {host_name} must be an object")
    clean_steps = {}
    for key, item in sorted(steps.items()):
        _require(isinstance(key, str) and len(key) <= 64, "invalid installer step name")
        _require(isinstance(item, str) and len(item) <= 120, "invalid installer step result")
        clean_steps[key] = item
    status = value.get("status")
    health = value.get("health")
    conflicts = value.get("conflicts")
    if "activated" in value:
        _require(type(value.get("activated")) is bool, f"invalid installer activated flag for {host_name}")
    verified = (
        value.get("ok") is True
        or (
            status == "applied"
            and clean_steps.get("health") == "verified"
            and not value.get("error")
            and conflicts in (None, [])
        )
    )
    if status is not None and status != "applied":
        verified = False
    if conflicts not in (None, []) and conflicts:
        verified = False
    activation_known = "activated" in value or "activation" in clean_steps
    activated = clean_steps.get("activation") == "applied" or value.get("activated") is True
    failed_stage = None
    for key in sorted(clean_steps):
        if key in ("activation", "health"):
            continue
        result = clean_steps[key].lower()
        if "failed" in result or "error" in result or "blocked" in result:
            failed_stage = key
            break
    return {
        "verified": bool(verified),
        "activated": bool(activated),
        "activation_known": activation_known,
        "steps": clean_steps,
        "failed_stage": failed_stage,
        "error": value.get("error"),
        "health": health if isinstance(health, str) else None,
    }


def _record_installer_result(directory, plan, state, host_name, report, hosts, operation):
    """Attach validated installer health and stage evidence to host state/evidence."""
    homes = [str(Path(runtime["home"])) for runtime in hosts.values()] + [str(directory)]
    secrets = _all_runtime_secrets(hosts)
    result = _installer_result(host_name, report)
    entry = state["hosts"][host_name]
    if result["activated"] and entry["activated"] is None:
        entry["activated"] = True
    entry["health"]["installer"] = "ok" if result["verified"] else "failed"
    entry["health"]["installer_stage"] = (
        result["failed_stage"] or ("verified" if result["verified"] else "health")
    )
    _save_state(directory, plan, state)
    _add_evidence(
        directory, plan, state, homes, host_name, operation, "installer",
        result["verified"], result["error"] or "installer health did not verify",
        secrets=secrets, stage=result["steps"],
    )
    if not result["verified"]:
        stage = result["failed_stage"] or "health"
        _add_evidence(
            directory, plan, state, homes, host_name, operation, f"stage:{stage}", False,
            "installer stage failed" if result["failed_stage"] else "installer health failed",
            secrets=secrets, stage=result["steps"],
        )
        return result, False
    return result, True


def _apply_installer_health(directory, plan, state, hosts, health, operation):
    """Require verified installer health for hosts already activated by the journal.

    The installer report is supplied per host as a runtime ``installer_health``
    mapping, a callable, or a top-level ``installer_health`` argument.  Missing
    or malformed results fail closed and are retained as stage evidence.
    """
    homes = [str(Path(runtime["home"])) for runtime in hosts.values()] + [str(directory)]
    secrets = _all_runtime_secrets(hosts)
    first_failure = None
    for host_name in sorted(plan["journal_plan"]["hosts"]):
        entry = state["hosts"][host_name]
        runtime = hosts[host_name]
        raw = runtime.get("installer_health")
        if callable(raw):
            try:
                raw = raw(host=runtime["home"], host_name=host_name, phase=operation)
            except Exception as exc:
                raw = {"ok": False, "error": str(exc) or exc.__class__.__name__}
        elif raw is None and isinstance(health, dict):
            raw = health.get(host_name)
        if isinstance(raw, dict) and "installer_health" in raw:
            raw = raw["installer_health"]
        try:
            _require(isinstance(raw, dict), "installer health result is missing")
            result, ok = _record_installer_result(
                directory, plan, state, host_name, raw, hosts, operation
            )
        except Exception as exc:
            entry["health"]["installer"] = "failed"
            state["hosts"][host_name]["pending_reason"] = _redact(
                str(exc) or exc.__class__.__name__, homes=homes, secrets=secrets)
            _add_evidence(
                directory, plan, state, homes, host_name, operation, "installer", False,
                str(exc) or exc.__class__.__name__, secrets=secrets, stage="installer",
            )
            if first_failure is None:
                first_failure = host_name
            continue
        if not ok:
            if first_failure is None:
                first_failure = host_name
            continue
    return first_failure, first_failure is None


def _check_host_health(directory, plan, state, host_name, runtime, release, health, operation):
    controls = _resolve_health_controls(host_name, runtime, health)
    home = Path(runtime["home"])
    env = runtime.get("env") if isinstance(runtime.get("env"), dict) else os.environ
    secrets = _runtime_secrets(runtime)
    homes = (str(home), str(directory))
    for check in HEALTH_CHECKS:
        function = controls.get(check)
        _require(callable(function), f"host {host_name} lacks health control for {check}")
        try:
            result = _invoke_callback(
                function,
                home=home,
                env=env,
                check=check,
                revision=release["revision"],
                host=host_name,
                phase=operation,
                expected_version=release["components"]["client"],
            )
            detail = _health_failure_detail(result)
            if (
                detail is None
                and check in CLIENT_LAUNCH_PATHS
                and isinstance(result, dict)
                and "version" in result
                and str(result["version"]) != release["components"]["client"]
            ):
                detail = (
                    f"{check} client version {result['version']} does not match "
                    f"{release['components']['client']}"
                )
            if detail is not None:
                raise HealthCheckError(detail)
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            _add_evidence(
                directory, plan, state, homes, host_name, operation, check, False,
                message, secrets=secrets,
            )
            raise HealthCheckError(
                f"health check {check} failed on {host_name} for {release['revision']}"
            ) from None
        _add_evidence(
            directory, plan, state, homes, host_name, operation, check, True,
            secrets=secrets,
        )


def _host_kind(runtime):
    return runtime.get("kind", "managed_jobs")


def _linux_status(runtime):
    manager = runtime.get("manager")
    placement = runtime.get("placement")
    _require(manager is not None and isinstance(placement, dict),
             "Linux host runtime requires a service manager and placement")
    credential_check = runtime.get("credential_check")
    _require(credential_check is None or callable(credential_check),
             "invalid Linux credential check")
    check_local = runtime.get("check_local", True)
    _require(type(check_local) is bool, "invalid Linux check_local flag")
    return linux_services.status(
        placement, Path(runtime["home"]), manager=manager,
        credential_check=credential_check, check_local=check_local,
    )


def _observe_baseline(runtime, domain):
    home = Path(runtime["home"])
    if _host_kind(runtime) == "linux_services":
        report = _linux_status(runtime)
        units = {}
        for unit in report.get("units") or []:
            if isinstance(unit, dict) and isinstance(unit.get("name"), str):
                units[unit["name"]] = {
                    "manager_state": unit.get("manager_state"),
                    "owned": bool(unit.get("owned")),
                }
        managed = report.get("managed")
        if isinstance(managed, dict):
            managed = {
                "phase": managed.get("phase"),
                "active": managed.get("active"),
                "pending": managed.get("pending"),
                "plan_digest": managed.get("plan_digest"),
            }
        return {
            "kind": "linux_services",
            "linux": {
                "status": report.get("status"),
                "blocked": bool(report.get("blocked")),
                "active": bool(report.get("active")),
                "healthy": bool(report.get("healthy")),
                "managed": managed,
                "units": units,
            },
            "inputs": setup_service.inspect_inputs(home),
        }
    return {
        "kind": "managed_jobs",
        "managed": managed_jobs.inspect_batch(home),
        "lifecycle": service_lifecycle.inspect_lifecycle(home, domain),
        "inputs": setup_service.inspect_inputs(home),
    }


def _desired_artifact_snapshot(runtime):
    if _host_kind(runtime) == "linux_services":
        return {}
    stage = runtime.get("stage")
    if stage is None:
        return {}
    with ExitStack() as stack:
        _, artifacts = managed_jobs.read_stage_batch(stack, Path(stage))
    return {
        path: {"sha256": _sha256(data), "mode": mode}
        for path, (data, mode) in sorted(artifacts.items())
    }


def _inspect_owned(home, relative):
    kind, data = install_inventory.inspect(Path(home), relative, read=True)
    if kind == "absent":
        return {"state": "missing"}
    if kind != "file" or data is None or len(data) > FILE_LIMIT:
        raise UpgradeRollbackError(f"cannot safely inspect owned path: {relative}")
    info = None
    # Read the mode without following symlinks through the same safe helper.
    try:
        parts = relative.split("/")
        fd = install_inventory.open_home(Path(home))
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
    except OSError:
        raise UpgradeRollbackError(f"cannot safely inspect owned path: {relative}") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UpgradeRollbackError(f"unsafe owned path: {relative}")
    return {
        "state": "regular",
        "mode": stat.S_IMODE(info.st_mode),
        "size": len(data),
        "sha256": _sha256(data),
        "_data": data,
    }


def _public_entry(entry):
    return {key: value for key, value in entry.items() if not key.startswith("_")}


def _write_owned(home, relative, data, mode):
    parts = relative.split("/")
    home = Path(home)
    if not home.is_absolute() or ".." in home.parts:
        raise UpgradeRollbackError("invalid home for owned restore")
    fd = install_inventory.open_home(home)
    created = []
    try:
        for part in parts[:-1]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                os.mkdir(part, 0o700, dir_fd=fd)
                created.append(part)
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        name = parts[-1]
        scratch = ".upgrade-rollback-" + os.urandom(8).hex()
        target_fd = os.open(
            scratch,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=fd,
        )
        try:
            view = memoryview(data)
            while view:
                written = os.write(target_fd, view)
                view = view[written:]
            os.fchmod(target_fd, mode)
            os.fsync(target_fd)
        finally:
            os.close(target_fd)
        try:
            existing = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and (
            stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode)
            or existing.st_nlink != 1
        ):
            os.unlink(scratch, dir_fd=fd)
            raise UpgradeRollbackError(f"unsafe owned restore target: {relative}")
        os.replace(scratch, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove_owned(home, relative):
    parts = relative.split("/")
    fd = install_inventory.open_home(Path(home))
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        name = parts[-1]
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise UpgradeRollbackError(f"unsafe owned removal target: {relative}")
        os.unlink(name, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def _owned_restore_rank(relative):
    if relative.startswith("Library/LaunchAgents/"):
        return 0
    if relative.startswith(".config/systemd/user/"):
        return 0
    if relative.startswith(".config/rex/gateway-private/"):
        return 1
    if "/plugins/" in relative or relative.startswith(".config/opencode/plugin"):
        return 2
    if relative.startswith(".config/opencode/"):
        return 4 if relative in (
            ".config/opencode/opencode.json", ".config/opencode/opencode.jsonc",
        ) else 3
    if relative.startswith(".local/state/"):
        return 5
    return 3


def _ordered_owned_paths(plan):
    return sorted(
        plan["owned_paths"],
        key=lambda relative: (_owned_restore_rank(relative), relative),
    )


def _create_backup(directory, plan, hosts, host_names=None):
    manifests = {}
    selected = sorted(plan["journal_plan"]["hosts"] if host_names is None else host_names)
    for host_name in selected:
        runtime = hosts[host_name]
        home = Path(runtime["home"])
        entries = {}
        objects = {}
        for relative in plan["owned_paths"]:
            entry = _inspect_owned(home, relative)
            if entry["state"] == "regular":
                objects[entry["sha256"]] = entry["_data"]
            entries[relative] = _public_entry(entry)
        with ExitStack() as stack:
            root = _deployment_fd(stack, directory)
            backup_root = managed_jobs.directory(
                stack, root, BACKUP_NAME, private=True, optional=True)
            if backup_root is None:
                backup_root = managed_jobs.make_directory(stack, root, BACKUP_NAME)
            plan_dir = managed_jobs.directory(
                stack, backup_root, plan_id(plan)[:24], private=True, optional=True)
            if plan_dir is None:
                plan_dir = managed_jobs.make_directory(stack, backup_root, plan_id(plan)[:24])
            host_dir = managed_jobs.directory(stack, plan_dir, host_name, private=True, optional=True)
            if host_dir is None:
                host_dir = managed_jobs.make_directory(stack, plan_dir, host_name)
            objects_dir = managed_jobs.directory(
                stack, host_dir, "objects", private=True, optional=True)
            if objects_dir is None:
                objects_dir = managed_jobs.make_directory(stack, host_dir, "objects")
            if managed_jobs.file_at(
                    host_dir, "manifest.json", RECORD_LIMIT, optional=True) is not None:
                manifest = managed_jobs.read_json(
                    managed_jobs.private_file(host_dir, "manifest.json", RECORD_LIMIT))
                _require(
                    isinstance(manifest, dict)
                    and manifest.get("version") == 1
                    and manifest.get("plan") == plan_id(plan)
                    and manifest.get("host") == host_name
                    and isinstance(manifest.get("paths"), dict),
                    "invalid existing owned backup manifest",
                )
                manifests[host_name] = manifest
                continue
            for digest, data in sorted(objects.items()):
                if managed_jobs.file_at(objects_dir, digest, FILE_LIMIT, optional=True) is None:
                    managed_jobs.write_new(objects_dir, digest, data)
            manifest = {
                "version": 1,
                "plan": plan_id(plan),
                "host": host_name,
                "paths": entries,
            }
            _replace_dir_json(stack, host_dir, "manifest.json", manifest)
        manifests[host_name] = manifest
    return manifests


def _replace_dir_json(stack, parent, name, value):
    data = _canonical(value) + b"\n"
    scratch = name + "." + os.urandom(8).hex() + ".tmp"
    managed_jobs.write_new(parent, scratch, data)
    try:
        os.replace(scratch, name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        try:
            os.unlink(scratch, dir_fd=parent)
        except OSError:
            pass
        raise
    os.fsync(parent)


def _load_backup(directory, plan, host_name):
    with ExitStack() as stack:
        root = _deployment_fd(stack, directory)
        backup_root = managed_jobs.directory(stack, root, BACKUP_NAME, private=True)
        plan_dir = managed_jobs.directory(stack, backup_root, plan_id(plan)[:24], private=True)
        host_dir = managed_jobs.directory(stack, plan_dir, host_name, private=True)
        manifest = managed_jobs.read_json(
            managed_jobs.private_file(host_dir, "manifest.json", RECORD_LIMIT))
        _require(
            isinstance(manifest, dict)
            and manifest.get("version") == 1
            and manifest.get("plan") == plan_id(plan)
            and manifest.get("host") == host_name
            and isinstance(manifest.get("paths"), dict)
            and set(manifest["paths"]) == set(plan["owned_paths"]),
            "invalid owned backup manifest",
        )
        objects_dir = managed_jobs.directory(stack, host_dir, "objects", private=True)
        objects = {}
        for relative, entry in manifest["paths"].items():
            _require(
                isinstance(entry, dict) and entry.get("state") in ("missing", "regular"),
                "invalid owned backup entry",
            )
            if entry["state"] == "missing":
                continue
            digest = entry.get("sha256")
            mode = entry.get("mode")
            _require(
                isinstance(digest, str) and bool(DIGEST.fullmatch(digest))
                and type(mode) is int and 0 <= mode <= 0o777,
                "invalid owned backup entry",
            )
            data = managed_jobs.private_file(objects_dir, digest, FILE_LIMIT)
            _require(_sha256(data) == digest, "owned backup object digest differs")
            objects[relative] = data
    return manifest, objects


def _entry_matches(entry, expected):
    if expected is None:
        return False
    if entry["state"] != expected.get("state"):
        return False
    if entry["state"] == "missing":
        return True
    return (
        entry.get("sha256") == expected.get("sha256")
        and entry.get("mode") == expected.get("mode")
    )


def _is_foreign_service_metadata(runtime, relative):
    kind = _host_kind(runtime)
    if kind == "linux_services" and relative.startswith("Library/LaunchAgents/"):
        return True
    if kind == "managed_jobs" and relative.startswith(".config/systemd/user/"):
        return True
    return False


def _is_retained_linux_metadata(runtime, relative):
    return (
        _host_kind(runtime) == "linux_services"
        and relative.startswith(
            ".config/systemd/user/" + linux_services.MANAGED_DIRECTORY + "/")
    )


def _restore_backups(directory, plan, state, hosts, host_name):
    try:
        manifest, objects = _load_backup(directory, plan, host_name)
    except (OSError, ValueError):
        return False, "owned backup unavailable"
    runtime = hosts[host_name]
    home = Path(runtime["home"])
    host_state = state["hosts"][host_name]
    post_apply = host_state.get("post_apply") or {}
    desired = host_state.get("desired_artifacts") or {}
    preserved = []
    for relative in _ordered_owned_paths(plan):
        original = manifest["paths"].get(relative)
        if original is None:
            continue
        # Host-specific ownership: service metadata for another backend is not
        # mutated by the journal and must not be touched here either.
        if _is_foreign_service_metadata(runtime, relative):
            continue
        if _is_retained_linux_metadata(runtime, relative):
            continue
        current = _inspect_owned(home, relative)
        current_public = _public_entry(current)
        if _entry_matches(current_public, original):
            continue
        ours = _entry_matches(current_public, post_apply.get(relative))
        if not ours:
            ours = _entry_matches(current_public, desired.get(relative))
        if not ours:
            preserved.append(relative)
            continue
        try:
            if original["state"] == "missing":
                _remove_owned(home, relative)
            else:
                _write_owned(home, relative, objects[relative], original["mode"])
        except (OSError, ValueError) as exc:
            return False, f"owned restore failed for {relative}: {exc}"
    host_state["preserved_edits"] = sorted(set(preserved))
    return True, None


def _plan_migrations(plan):
    _, _, _, checked = validate_compatibility_chain(
        plan["releases"],
        compatibility=plan["compatibility"],
        migration_plans=plan["migration_plans"],
    )
    forward = []
    for pair in checked:
        forward.extend(pair["migrations"])
    return forward


def _run_migration_callback(callback, host_name, runtime, migration, phase):
    available = {
        "host": host_name,
        "name": host_name,
        "home": Path(runtime["home"]),
        "migration": migration,
        "component": migration["component"],
        "source": migration["from"],
        "target": migration["to"],
        "from": migration["from"],
        "to": migration["to"],
        "plan": migration.get("plan"),
        "phase": phase,
    }
    result = _invoke_context(
        callback, available, ("host", "home", "migration", "phase"),
    )
    if result is False:
        raise UpgradeRollbackError("migration callback rejected the change")
    if isinstance(result, dict) and (
        result.get("ok") is False
        or result.get("status") in ("failed", "error", "rejected")
    ):
        raise UpgradeRollbackError(
            result.get("error") or result.get("message") or "migration callback failed")


def _apply_migrations(plan, runtime, host_name):
    callback = runtime.get("apply_migration") or runtime.get("migrate")
    if not callable(callback):
        return True, None
    for migration in _plan_migrations(plan):
        try:
            _run_migration_callback(callback, host_name, runtime, migration, "apply")
        except Exception as exc:
            return False, (
                f"migration apply failed for {migration['component']}: {exc}"
            )
    return True, None


def _restore_migrations(plan, runtime, host_name, state):
    callback = (
        runtime.get("restore_migration") or runtime.get("revert_migration")
    )
    if not callable(callback):
        return True, None
    migrations = list(reversed(_plan_migrations(plan)))
    for migration in migrations:
        try:
            _run_migration_callback(callback, host_name, runtime, migration, "rollback")
        except Exception as exc:
            return False, f"migration restore failed for {migration['component']}: {exc}"
    return True, None


def _observe_previous_matches(baseline, current):
    if baseline.get("kind") == "linux_services":
        if current.get("kind") != "linux_services":
            return False
        if current.get("inputs") != baseline.get("inputs"):
            return False
        previous = baseline.get("linux") or {}
        summary = current.get("linux") or {}
        if summary.get("blocked"):
            return False
        if previous.get("managed") is None:
            if (summary.get("status") not in ("absent", "rolled-back")
                    or summary.get("active") or summary.get("healthy")):
                return False
            previous_units = previous.get("units") or {}
            units = summary.get("units") or {}
            if set(units) != set(previous_units):
                return False
            return all(
                not unit.get("owned") and unit.get("manager_state") == "inactive"
                for unit in units.values()
            )
        return summary == previous
    return (
        current.get("managed") == baseline.get("managed")
        and current.get("lifecycle") == baseline.get("lifecycle")
        and current.get("inputs") == baseline.get("inputs")
    )


def _linux_rollback_options(runtime):
    return {
        "manager": runtime["manager"],
        "placement": runtime["placement"],
        "credential_check": runtime.get("credential_check"),
        "check_local": runtime.get("check_local", True),
    }


def _linux_call(operation, runtime, apply, host_name):
    options = _linux_rollback_options(runtime)
    home = Path(runtime["home"])
    if operation == "recover":
        return linux_services.recover(
            options["placement"], home, manager=options["manager"],
            credential_check=options["credential_check"],
            check_local=options["check_local"], apply=apply,
        )
    if operation == "rollback":
        return linux_services.rollback(
            options["placement"], home, manager=options["manager"],
            credential_check=options["credential_check"],
            check_local=options["check_local"], apply=apply,
        )
    if operation == "uninstall":
        return linux_services.uninstall(
            options["placement"], home, manager=options["manager"],
            credential_check=options["credential_check"],
            check_local=options["check_local"], apply=apply,
        )
    raise UpgradeRollbackError(f"unknown Linux rollback operation on {host_name}")


def _direct_restore_linux_host(host_name, runtime, domain, baseline):
    report = _linux_status(runtime)
    if report.get("blocked"):
        conflicts = "; ".join(report.get("conflicts") or []) or "blocked"
        raise UpgradeRollbackError(
            f"stale or unverified Linux state on {host_name} during rollback: {conflicts}")
    managed = report.get("managed")
    phase = managed.get("phase") if isinstance(managed, dict) else None
    if phase == "rollback":
        # An earlier uninstall --apply was interrupted after writing the
        # rollback journal. Finish removing only verified owned unit files.
        finished = _linux_call("uninstall", runtime, True, host_name)
        if finished.get("blocked"):
            conflicts = "; ".join(finished.get("conflicts") or []) or "blocked"
            raise UpgradeRollbackError(
                f"Linux rollback blocked on {host_name}: {conflicts}")
        report = _linux_status(runtime)
        managed = report.get("managed")
    if isinstance(managed, dict) and managed.get("pending"):
        recovered = _linux_call("recover", runtime, True, host_name)
        if recovered.get("blocked"):
            conflicts = "; ".join(recovered.get("conflicts") or []) or "blocked"
            raise UpgradeRollbackError(
                f"Linux recovery blocked on {host_name}: {conflicts}")
        report = _linux_status(runtime)
    status = report.get("status")
    if status == "drift":
        raise UpgradeRollbackError(f"stale or unverified Linux state on {host_name} during rollback")
    managed = report.get("managed")
    if isinstance(managed, dict) and managed.get("phase") == "applied" and not managed.get("pending"):
        rolled = _linux_call("rollback", runtime, True, host_name)
        if rolled.get("blocked") and rolled.get("status") != "rolled-back":
            conflicts = "; ".join(rolled.get("conflicts") or []) or "blocked"
            raise UpgradeRollbackError(
                f"Linux rollback blocked on {host_name}: {conflicts}")
    current = _observe_baseline(runtime, domain)
    if not _observe_previous_matches(baseline, current):
        raise UpgradeRollbackError(f"host {host_name} did not return to its previous state")


def _direct_restore_host(host_name, runtime, domain, baseline):
    if baseline.get("kind") == "linux_services" or _host_kind(runtime) == "linux_services":
        return _direct_restore_linux_host(host_name, runtime, domain, baseline)
    home = Path(runtime["home"])
    launchctl = runtime["launchctl"]
    lifecycle = service_lifecycle.inspect_lifecycle(home, domain)
    managed = managed_jobs.inspect_batch(home)
    if lifecycle.get("status") == "interrupted" or managed.get("status") == "interrupted":
        service_lifecycle.manage(home, launchctl, "recover", apply=True)
        lifecycle = service_lifecycle.inspect_lifecycle(home, domain)
        managed = managed_jobs.inspect_batch(home)
    if managed.get("status") == "drift" or lifecycle.get("status") in ("drift", "unverified"):
        raise UpgradeRollbackError(f"stale or unverified state on {host_name} during rollback")
    if managed.get("status") == "applied":
        try:
            preview = service_lifecycle.manage(home, launchctl, "downgrade", apply=False)
        except ValueError as exc:
            if "no previous managed generation" not in str(exc):
                raise
        else:
            if preview.startswith("Would downgrade"):
                service_lifecycle.manage(home, launchctl, "downgrade", apply=True)
    current = _observe_baseline(runtime, domain)
    if not _observe_previous_matches(baseline, current):
        raise UpgradeRollbackError(f"host {host_name} did not return to its previous state")


def _verify_previous_host(directory, plan, state, host_name, runtime):
    home = Path(runtime["home"])
    domain = runtime["launchctl"].domain if _host_kind(runtime) != "linux_services" else "linux/1"
    baseline = state["hosts"][host_name]["baseline"]
    if baseline is None:
        current = _observe_baseline(runtime, domain)
    else:
        current = _observe_baseline(runtime, domain)
        _require(
            _observe_previous_matches(baseline, current),
            f"host {host_name} state differs from the previous release",
        )
    manifest, _ = _load_backup(directory, plan, host_name)
    preserved = set(state["hosts"][host_name].get("preserved_edits") or [])
    for relative, original in manifest["paths"].items():
        if relative in preserved:
            continue
        if _is_foreign_service_metadata(runtime, relative):
            continue
        if _is_retained_linux_metadata(runtime, relative):
            # The Linux uninstall/rollback path deliberately retains its
            # private ownership backup and state record after restoring the
            # previous absent state.
            continue
        current_entry = _public_entry(_inspect_owned(home, relative))
        _require(
            _entry_matches(current_entry, original),
            f"owned path {relative} on {host_name} differs from its backup",
        )
    return current


def _report(directory, plan, state, status, message, hosts=None, extra=None):
    result = {
        "status": status,
        "message": message,
        "deployment": plan["deployment"],
        "plan": plan_id(plan),
        "phase": state["phase"],
        "complete": status not in ("rollback-incomplete", "blocked", "failed"),
        "hosts": hosts or {
            name: {
                "rollback": entry["rollback"],
                "rolled_back": entry["rolled_back"],
                "preserved_edits": list(entry["preserved_edits"]),
                "activated": entry["activated"],
                "skipped": entry["skipped"],
            }
            for name, entry in sorted(state["hosts"].items())
        },
        "failure": state["failure"],
    }
    if status == "rollback-incomplete":
        result["pending_hosts"] = sorted(
            name for name, entry in state["hosts"].items()
            if not entry["rolled_back"] and not entry["skipped"]
        )
    if extra:
        result.update(extra)
    return result


def _finish_rollback(directory, plan, hosts, state, health, failure, *, only_hosts=None):
    state["failure"] = failure
    # Journal errors may occur after mutation but before apply returns.
    # No installer response can prove those targets were left untouched.
    state["phase"] = "rolling-back"
    _save_state(directory, plan, state)
    homes = [str(Path(runtime["home"])) for runtime in hosts.values()] + [str(directory)]
    secrets = _all_runtime_secrets(hosts)
    journal_hosts = plan["journal_plan"]["hosts"]
    selected = set(journal_hosts) if only_hosts is None else set(only_hosts) & set(journal_hosts)
    reachable = {
        name: _host_reachable(name, hosts[name]) for name in sorted(journal_hosts)
    }
    all_reachable = all(reachable[name] for name in selected)
    if selected != set(journal_hosts):
        # A partial rollback must not let the journal restore hosts that were
        # never activated in this attempt.
        state["direct_rollback"] = True
    status = {}
    errors = []
    if (
        all_reachable
        and not state["direct_rollback"]
        and not state["journal_rollback_started"]
    ):
        try:
            status = update_journal.status(directory)
        except Exception:
            status = {"phase": "absent"}
        if status.get("phase") not in ("absent", "rolled-back"):
            state["journal_rollback_started"] = True
            _save_state(directory, plan, state)
            try:
                update_journal.rollback(directory, hosts, apply=True)
                _add_evidence(
                    directory, plan, state, homes, None, "rollback", "journal",
                    True, secrets=secrets,
                )
            except Exception as exc:
                state["direct_rollback"] = True
                _add_evidence(
                    directory, plan, state, homes, None, "rollback", "journal",
                    False, str(exc), secrets=secrets,
                )
        else:
            state["direct_rollback"] = True
    elif (
        not all_reachable
        and not state["direct_rollback"]
        and not state["journal_rollback_started"]
    ):
        # Do not create a half-rolled-back deployment while a peer is
        # unreachable.  Resume re-observes every host before restoring.
        for host_name in sorted(journal_hosts):
            entry = state["hosts"][host_name]
            if entry["rolled_back"]:
                continue
            entry["rollback"] = "pending"
            if not reachable[host_name]:
                entry["pending_reason"] = "unreachable"
                errors.append(f"{host_name}: unreachable")
                _add_evidence(
                    directory, plan, state, homes, host_name, "rollback",
                    "reachability", False, "host unreachable", secrets=secrets,
                )
            else:
                entry["pending_reason"] = "waiting for unreachable host"
                _add_evidence(
                    directory, plan, state, homes, host_name, "rollback",
                    "reachability", False,
                    "rollback deferred until every host is reachable",
                    secrets=secrets,
                )
        state["phase"] = "rollback-incomplete"
        _save_state(directory, plan, state)
        return _report(
            directory, plan, state, "rollback-incomplete",
            "Rollback is incomplete; reconnect hosts and resume before further work.",
            extra={"errors": errors},
        )
    for host_name in sorted(journal_hosts):
        entry = state["hosts"][host_name]
        if entry["rolled_back"]:
            continue
        if host_name not in selected:
            entry["skipped"] = True
            entry["rolled_back"] = False
            entry["rollback"] = "complete"
            entry["pending_reason"] = None
            _add_evidence(
                directory, plan, state, homes, host_name, "rollback", "skip", True,
                secrets=secrets,
            )
            continue
        runtime = hosts[host_name]
        if not reachable[host_name]:
            entry["pending_reason"] = "unreachable"
            entry["rollback"] = "pending"
            errors.append(f"{host_name}: unreachable")
            _add_evidence(
                directory, plan, state, homes, host_name, "rollback", "reachability",
                False, "host unreachable", secrets=secrets,
            )
            continue
        _add_evidence(
            directory, plan, state, homes, host_name, "rollback", "reachability",
            True, secrets=secrets,
        )
        try:
            if state["direct_rollback"] or status.get("phase") == "absent":
                baseline = entry["baseline"]
                _require(baseline is not None, f"host {host_name} has no recorded baseline")
                domain = (
                    runtime["launchctl"].domain
                    if _host_kind(runtime) != "linux_services"
                    else plan["journal_plan"]["hosts"][host_name]["domain"]
                )
                _direct_restore_host(host_name, runtime, domain, baseline)
            ok, reason = _restore_backups(directory, plan, state, hosts, host_name)
            if not ok:
                raise UpgradeRollbackError(reason or "owned restore failed")
            ok, reason = _restore_migrations(plan, runtime, host_name, state)
            if not ok:
                raise UpgradeRollbackError(reason or "migration restore failed")
            _verify_previous_host(directory, plan, state, host_name, runtime)
            _check_host_health(
                directory, plan, state, host_name, runtime, plan["releases"][0],
                health, "rollback-verify",
            )
        except Exception as exc:
            entry["pending_reason"] = _redact(
                str(exc) or exc.__class__.__name__, homes=homes, secrets=secrets)
            entry["rollback"] = "pending"
            errors.append(f"{host_name}: {entry['pending_reason']}")
            _add_evidence(
                directory, plan, state, homes, host_name, "rollback", "restore",
                False, str(exc), secrets=secrets,
            )
            continue
        entry["rolled_back"] = True
        entry["rollback"] = "complete"
        entry["pending_reason"] = None
        _add_evidence(
            directory, plan, state, homes, host_name, "rollback", "restore", True,
            secrets=secrets,
        )
    if errors or any(
        not entry["rolled_back"] and not entry["skipped"]
        for entry in state["hosts"].values()
    ):
        state["phase"] = "rollback-incomplete"
        _save_state(directory, plan, state)
        return _report(
            directory, plan, state, "rollback-incomplete",
            "Rollback is incomplete; reconnect hosts and resume before further work.",
            extra={"errors": errors},
        )
    state["phase"] = "rolled-back"
    _save_state(directory, plan, state)
    return _report(
        directory, plan, state, "rolled-back",
        "Rolled back to the previous release and verified it.",
    )


def _validate_hosts(plan, hosts):
    _require(isinstance(hosts, dict), "hosts runtime must be an object")
    _require(set(hosts) == set(plan["journal_plan"]["hosts"]),
             "host configuration differs from release plan")
    for name, spec in hosts.items():
        _require(isinstance(spec, dict) and "home" in spec,
                 f"invalid host runtime: {name}")
        kind = _host_kind(spec)
        _require(kind in ("managed_jobs", "linux_services"),
                 f"invalid host runtime kind: {name}")
        if kind == "linux_services":
            _require("manager" in spec and spec.get("manager") is not None
                     and isinstance(spec.get("placement"), dict),
                     f"invalid host runtime: {name}")
            continue
        _require("launchctl" in spec, f"invalid host runtime: {name}")
        _require(getattr(spec["launchctl"], "domain", None)
                 == plan["journal_plan"]["hosts"][name]["domain"],
                 f"host {name} launchctl domain differs from release plan")
    return hosts


def preview(directory, hosts, *, health=None):
    """Preview the journal update without writing host state or backups."""
    plan = read_plan(directory)
    _validate_hosts(plan, hosts)
    state = _load_state(directory, plan)
    if state["phase"] == "rollback-incomplete":
        raise UpgradeRollbackError(
            "rollback is incomplete; reconnect hosts and resume rollback first")
    result = update_journal.preview(directory, hosts)
    result = dict(result)
    result["compatibility"] = "verified"
    result["owned_paths"] = list(plan["owned_paths"])
    return result


def apply(directory, hosts, *, health=None):
    """Apply the release after compatibility, backup and health gates."""
    plan = read_plan(directory)
    _validate_hosts(plan, hosts)
    state = _load_state(directory, plan)
    if state["phase"] == "rollback-incomplete":
        raise UpgradeRollbackError(
            "rollback is incomplete; reconnect hosts and resume rollback before applying")
    if state["phase"] == "failed":
        raise UpgradeRollbackError(
            "installer stage failed; preserve the reported stage evidence and plan a new release")
    if state["phase"] == "rolled-back":
        raise UpgradeRollbackError("release was rolled back; plan a new release before applying")
    _require_healthy_controls(plan, hosts, health, "apply")
    for host_name in sorted(plan["journal_plan"]["hosts"]):
        _require(
            _host_reachable(host_name, hosts[host_name]),
            f"host {host_name} is unreachable; no changes were made",
            HostUnreachable,
        )
    # Run the journal preflight before creating backups or touching a host.
    update_journal.preview(directory, hosts)
    # Check already reported staging failures before any host mutation.
    if state["phase"] != "applying" and all(
        entry["baseline"] is None for entry in state["hosts"].values()
    ):
        for name in sorted(plan["journal_plan"]["hosts"]):
            raw = hosts[name].get("installer_health")
            if not isinstance(raw, dict):
                continue
            validation = _installer_result(name, raw)
            if validation["failed_stage"] and not validation["activated"]:
                state["phase"] = "failed"
                state["failure"] = {"operation": "stage", "host": name,
                                    "message": "Installer staging failed"}
                _record_installer_result(directory, plan, state, name, raw, hosts, "stage")
                return _report(directory, plan, state, "failed",
                               "Installer staging failed before activation.")
    missing_backups = [
        host_name for host_name in sorted(plan["journal_plan"]["hosts"])
        if state["hosts"][host_name]["backup"] is None
    ]
    if missing_backups:
        manifests = _create_backup(directory, plan, hosts, host_names=missing_backups)
        for host_name, manifest in manifests.items():
            state["hosts"][host_name]["backup"] = {
                "paths": sorted(manifest["paths"]),
            }
    for host_name in sorted(plan["journal_plan"]["hosts"]):
        runtime = hosts[host_name]
        if state["hosts"][host_name]["baseline"] is None:
            domain = (
                runtime["launchctl"].domain
                if _host_kind(runtime) != "linux_services"
                else plan["journal_plan"]["hosts"][host_name]["domain"]
            )
            state["hosts"][host_name]["baseline"] = _observe_baseline(
                runtime, domain)
        if state["hosts"][host_name]["desired_artifacts"] is None:
            state["hosts"][host_name]["desired_artifacts"] = _desired_artifact_snapshot(runtime)
        state["hosts"][host_name]["rollback"] = "pending"
    state["phase"] = "applying"
    _save_state(directory, plan, state)
    homes = [str(Path(runtime["home"])) for runtime in hosts.values()] + [str(directory)]
    secrets = _all_runtime_secrets(hosts)
    _add_evidence(
        directory, plan, state, homes, None, "apply", "backup", True, secrets=secrets)
    try:
        migrated = []
        for host_name in sorted(plan["journal_plan"]["hosts"]):
            ok, reason = _apply_migrations(plan, hosts[host_name], host_name)
            if not ok:
                raise UpgradeRollbackError(reason or "migration apply failed")
            migrated.append(host_name)
        result = update_journal.apply(directory, hosts)
        # A successful coordinated journal apply covers the whole release.
        for name in plan["journal_plan"]["hosts"]:
            state["hosts"][name]["activated"] = True
    except Exception as exc:
        failure = {
            "operation": "apply",
            "message": _redact(
                str(exc) or exc.__class__.__name__, homes=homes, secrets=secrets),
        }
        detail = getattr(exc, "failure", None)
        stage = detail if isinstance(detail, dict) else None
        _add_evidence(
            directory, plan, state, homes, None, "apply", "journal", False, str(exc),
            secrets=secrets, stage=stage,
        )
        return _finish_rollback(directory, plan, hosts, state, health, failure)
    if _installer_results_requested(hosts, health):
        failed_host, ok = _apply_installer_health(
            directory, plan, state, hosts, health, "activate",
        )
        if not ok:
            failure = {
                "operation": "activate",
                "host": failed_host,
                "message": f"installer health failed on {failed_host}",
            }
            return _finish_rollback(directory, plan, hosts, state, health, failure)
    state["phase"] = "activating"
    _save_state(directory, plan, state)
    try:
        for host_name in sorted(plan["journal_plan"]["hosts"]):
            runtime = hosts[host_name]
            home = Path(runtime["home"])
            post = {}
            for relative in plan["owned_paths"]:
                post[relative] = _public_entry(_inspect_owned(home, relative))
            state["hosts"][host_name]["post_apply"] = post
        _save_state(directory, plan, state)
    except Exception as exc:
        failure = {
            "operation": "activate",
            "message": _redact(
                str(exc) or exc.__class__.__name__, homes=homes, secrets=secrets),
        }
        _add_evidence(
            directory, plan, state, homes, None, "activate", "snapshot", False, str(exc),
            secrets=secrets,
        )
        return _finish_rollback(directory, plan, hosts, state, health, failure)
    try:
        for host_name in sorted(plan["journal_plan"]["hosts"]):
            _check_host_health(
                directory, plan, state, host_name, hosts[host_name],
                plan["releases"][-1], health, "activate",
            )
    except Exception as exc:
        failure = {
            "operation": "activate",
            "message": _redact(
                str(exc) or exc.__class__.__name__, homes=homes, secrets=secrets),
        }
        _add_evidence(
            directory, plan, state, homes, None, "activate", "health", False, str(exc),
            secrets=secrets,
        )
        return _finish_rollback(directory, plan, hosts, state, health, failure)
    state["phase"] = "applied"
    for entry in state["hosts"].values():
        entry["rollback"] = "complete"
    _save_state(directory, plan, state)
    report = _report(
        directory, plan, state, "applied",
        "Updated and verified hosts: " + ", ".join(sorted(plan["journal_plan"]["hosts"])),
    )
    report["update"] = result
    report["compatibility"] = "verified"
    return report


def rollback(directory, hosts, *, health=None, apply=False):
    """Preview or apply rollback of an applied or failed release."""
    plan = read_plan(directory)
    _validate_hosts(plan, hosts)
    state = _load_state(directory, plan)
    if state["phase"] in ("idle", "rolled-back"):
        return _report(directory, plan, state, "noop", "No applied release to roll back; no changes.")
    if not apply:
        return _report(
            directory, plan, state, "preview",
            "Would roll back release for: " + ", ".join(sorted(plan["journal_plan"]["hosts"])),
        )
    _require_healthy_controls(plan, hosts, health, "rollback")
    if state["phase"] == "rollback-incomplete":
        return _finish_rollback(
            directory, plan, hosts, state, health, state.get("failure"))
    state["phase"] = "rolling-back"
    _save_state(directory, plan, state)
    return _finish_rollback(directory, plan, hosts, state, health, state.get("failure"))


def resume(directory, hosts, *, health=None, apply=False):
    """Resume an interrupted upgrade or an incomplete rollback from observed state."""
    plan = read_plan(directory)
    _validate_hosts(plan, hosts)
    state = _load_state(directory, plan)
    if state["phase"] == "rolled-back":
        return _report(directory, plan, state, "noop", "Release already rolled back; no changes.")
    if state["phase"] == "rollback-incomplete":
        if not apply:
            return _report(
                directory, plan, state, "preview",
                "Would resume rollback for: " + ", ".join(
                    name for name, entry in sorted(state["hosts"].items())
                    if not entry["rolled_back"]
                ),
            )
        _require_healthy_controls(plan, hosts, health, "rollback")
        return _finish_rollback(
            directory, plan, hosts, state, health, state.get("failure"))
    if state["phase"] == "applied":
        return _report(directory, plan, state, "noop", "Release already applied.")
    if state["phase"] not in ("applying", "activating", "failed", "rolling-back"):
        raise UpgradeRollbackError("no interrupted upgrade or rollback to resume")
    if not apply:
        return _report(directory, plan, state, "preview", "Would resume upgrade from observed state.")
    _require_healthy_controls(plan, hosts, health, "resume")
    for host_name in sorted(plan["journal_plan"]["hosts"]):
        _require(
            _host_reachable(host_name, hosts[host_name]),
            f"host {host_name} is unreachable; resume not started",
            HostUnreachable,
        )
    try:
        result = update_journal.resume(directory, hosts, apply=True)
    except Exception as exc:
        homes = [str(Path(runtime["home"])) for runtime in hosts.values()] + [str(directory)]
        secrets = _all_runtime_secrets(hosts)
        failure = {
            "operation": "resume",
            "message": _redact(
                str(exc) or exc.__class__.__name__, homes=homes, secrets=secrets),
        }
        _add_evidence(
            directory, plan, state, homes, None, "resume", "journal", False, str(exc),
            secrets=secrets)
        return _finish_rollback(directory, plan, hosts, state, health, failure)
    state["phase"] = "activating"
    _save_state(directory, plan, state)
    for host_name in sorted(plan["journal_plan"]["hosts"]):
        runtime = hosts[host_name]
        home = Path(runtime["home"])
        state["hosts"][host_name]["post_apply"] = {
            relative: _public_entry(_inspect_owned(home, relative))
            for relative in plan["owned_paths"]
        }
        if state["hosts"][host_name]["desired_artifacts"] is None:
            state["hosts"][host_name]["desired_artifacts"] = _desired_artifact_snapshot(runtime)
    _save_state(directory, plan, state)
    try:
        for host_name in sorted(plan["journal_plan"]["hosts"]):
            _check_host_health(
                directory, plan, state, host_name, hosts[host_name],
                plan["releases"][-1], health, "resume",
            )
    except Exception as exc:
        homes = [str(Path(runtime["home"])) for runtime in hosts.values()] + [str(directory)]
        secrets = _all_runtime_secrets(hosts)
        failure = {
            "operation": "resume",
            "message": _redact(
                str(exc) or exc.__class__.__name__, homes=homes, secrets=secrets),
        }
        return _finish_rollback(directory, plan, hosts, state, health, failure)
    state["phase"] = "applied"
    for entry in state["hosts"].values():
        entry["rollback"] = "complete"
    _save_state(directory, plan, state)
    report = _report(directory, plan, state, "resumed", "Resumed and verified update.")
    report["update"] = result
    return report


def status(directory):
    """Return a read-only summary of the upgrade rollback plan and state."""
    plan = read_plan(directory)
    state = _load_state(directory, plan)
    try:
        journal = update_journal.status(directory)
    except Exception:
        journal = None
    return {
        "phase": state["phase"],
        "deployment": plan["deployment"],
        "plan": plan_id(plan),
        "journal": journal,
        "hosts": {
            name: {
                "rollback": entry["rollback"],
                "rolled_back": entry["rolled_back"],
                "preserved_edits": list(entry["preserved_edits"]),
                "activated": entry["activated"],
                "skipped": entry["skipped"],
                "health": dict(entry["health"]),
            }
            for name, entry in sorted(state["hosts"].items())
        },
        "failure": state["failure"],
        "evidence_count": len(state["evidence"]),
    }
