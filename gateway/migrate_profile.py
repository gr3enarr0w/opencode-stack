#!/usr/bin/env python3
"""Preview and reversibly add missing OpenCode profile settings."""

import argparse
import base64
import copy
import json
import os
from pathlib import Path
import re
import tempfile
import fcntl
import hashlib
import stat

from install_inventory import validate_backup
from provider_profiles import EFFORTS, ORCHESTRATOR_AGENT, VARIANT_ORDER

PRIOR_ORCHESTRATOR_SYSTEM_SHA256 = (
    "c7bbfbc7548035ea066615963aaf126758430f2febd60519ef628122d6159e36",
    "f89790c2b248d898c18a0803d0064bccafe878587b4fbbf2a8e1a74fd2230aa5",
    "5abaf2ac6fb4fb96fb2b5468a3c437079b01cfc73c244268bd7b2be9d5c21337",
)

_LOCAL_ROUTING = re.compile(r"(?:^|[/@])local-routing(?:$|[/@])")
_MANAGED_AGENT_MODELS = ("orchestrator", "general", "explore")
_ORCHESTRATOR_PROVIDER = "local-orchestrator"
_ORCHESTRATOR_KEY_REF = "{env:OPENCODE_ORCHESTRATOR_KEY}"
_ORCHESTRATOR_ENV = ["OPENCODE_ORCHESTRATOR_KEY"]
_PROVIDER_PACKAGE = "@opencode/ai/providers/openai-compatible"
_LOOPBACK_ENDPOINT = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1")


def loopback_endpoint(value):
    if not isinstance(value, str):
        return False
    match = _LOOPBACK_ENDPOINT.fullmatch(value)
    return match is not None and int(match.group(1)) <= 65535


def supported_variant_body(variant_id, body):
    """Accept only reasoning controls that can be carried by a variant body."""
    if variant_id in EFFORTS and body in (
            {'reasoning_effort': variant_id},
            {'reasoning_effort': variant_id,
             'allowed_openai_params': ['reasoning_effort']}):
        return True
    if variant_id in ('none', 'off', 'on'):
        return body == {
            'thinking': {'type': 'enabled' if variant_id == 'on' else 'disabled'},
            'allowed_openai_params': ['thinking'],
        }
    return False


def validate_variants(model, alias, provider="local-gateway"):
    if 'variants' not in model:
        return
    variants = model['variants']
    if not isinstance(variants, list):
        raise ValueError(f'Invalid {provider}/{alias} variants')
    seen = set()
    for variant in variants:
        if (
            not isinstance(variant, dict)
            or set(variant) != {'id', 'body'}
            or not isinstance(variant['id'], str)
            or variant['id'] not in VARIANT_ORDER
            or variant['id'] in seen
            or not isinstance(variant['body'], dict)
            or not supported_variant_body(variant['id'], variant['body'])
        ):
            raise ValueError(f'Invalid {provider}/{alias} variants')
        seen.add(variant['id'])


def merge(existing, defaults):
    if not isinstance(existing, dict) or not isinstance(defaults, dict):
        return existing
    result = dict(existing)
    for key, value in defaults.items():
        result[key] = merge(result[key], value) if key in result else value
    return result


def upgrade_orchestrator_system(defaults, result):
    """Replace only the previous managed Orchestrator prompt with the current default."""
    match defaults, result:
        case (
            {"agents": {"orchestrator": {"system": default}}},
            {"agents": {"orchestrator": orchestrator}},
        ) if (
            default == ORCHESTRATOR_AGENT["system"]
            and isinstance(orchestrator, dict)
            and isinstance(orchestrator.get("system"), str)
            and hashlib.sha256(orchestrator["system"].encode("utf-8")).hexdigest()
            in PRIOR_ORCHESTRATOR_SYSTEM_SHA256
        ):
            orchestrator["system"] = default


def effective_lead_model(existing, defaults):
    """Return the lead model that would be effective after merging defaults."""
    merged = merge(existing, defaults)
    if not isinstance(merged, dict):
        return None
    agents = merged.get("agents")
    orchestrator = agents.get("orchestrator") if isinstance(agents, dict) else None
    if isinstance(orchestrator, dict) and isinstance(orchestrator.get("model"), str):
        return orchestrator["model"]
    model = merged.get("model")
    return model if isinstance(model, str) else None


def migration_defaults(existing, defaults):
    """Adapt generated defaults without overriding existing effective choices."""
    if not isinstance(defaults, dict):
        return defaults
    adjusted = copy.deepcopy(defaults)
    if not isinstance(existing, dict):
        return adjusted
    existing_model = existing.get("model")
    default_model = defaults.get("model")
    preserve_global = (
        isinstance(existing_model, str) and existing_model != default_model
    )
    agents = adjusted.get("agents")
    existing_agents = existing.get("agents") if isinstance(existing.get("agents"), dict) else {}
    adjusted_providers = adjusted.get("providers")
    separate_lead = (
        isinstance(adjusted_providers, dict)
        and _ORCHESTRATOR_PROVIDER in adjusted_providers
    )
    if isinstance(agents, dict):
        for name in _MANAGED_AGENT_MODELS:
            entry = agents.get(name)
            if not isinstance(entry, dict) or "model" not in entry:
                continue
            override = existing_agents.get(name)
            if preserve_global and not (
                isinstance(override, dict) and "model" in override
            ):
                if (
                    separate_lead
                    and name in ("general", "explore")
                    and isinstance(existing_model, str)
                    and existing_model
                ):
                    entry["model"] = existing_model
                else:
                    entry.pop("model", None)
    if "plugins" not in existing:
        plugins = adjusted.get("plugins")
        lead = effective_lead_model(existing, adjusted)
        if isinstance(plugins, list) and isinstance(lead, str) and lead:
            for entry in plugins:
                if not isinstance(entry, dict):
                    continue
                package = entry.get("package", entry.get("name"))
                if not isinstance(package, str) or not _LOCAL_ROUTING.search(package):
                    continue
                options = entry.get("options")
                if isinstance(options, dict) and isinstance(options.get("leadModel"), str):
                    if options["leadModel"] != lead:
                        options.pop("leadModel", None)
                        options.pop("adviserModel", None)
    return adjusted


def migrate_provider_aliases(existing, defaults):
    """Move lead/adviser aliases from the gateway provider to the orchestrator provider.

    Existing model definitions and explicit choices win when the same alias already
    exists in the orchestrator provider; references to moved aliases are retargeted
    so the migrated profile never points at a removed gateway model.
    """
    if not isinstance(existing, dict):
        return existing
    default_providers = defaults.get("providers") if isinstance(defaults, dict) else None
    if not isinstance(default_providers, dict):
        return existing
    default_orchestrator = default_providers.get(_ORCHESTRATOR_PROVIDER)
    if not isinstance(default_orchestrator, dict):
        return existing
    default_orchestrator_models = default_orchestrator.get("models")
    if not isinstance(default_orchestrator_models, dict) or not default_orchestrator_models:
        return existing
    adjusted = copy.deepcopy(existing)
    providers = adjusted.get("providers")
    if not isinstance(providers, dict):
        return adjusted
    gateway = providers.get("local-gateway")
    if not isinstance(gateway, dict):
        return adjusted
    gateway_models = gateway.get("models")
    if not isinstance(gateway_models, dict):
        return adjusted
    if _ORCHESTRATOR_PROVIDER not in providers:
        orchestrator = {"models": {}}
        providers[_ORCHESTRATOR_PROVIDER] = orchestrator
    else:
        orchestrator = providers[_ORCHESTRATOR_PROVIDER]
        if not isinstance(orchestrator, dict):
            return adjusted
        if "models" not in orchestrator:
            orchestrator["models"] = {}
        elif not isinstance(orchestrator["models"], dict):
            return adjusted
    orchestrator_models = orchestrator["models"]
    moved = []
    for alias in default_orchestrator_models:
        if alias not in gateway_models:
            continue
        model = gateway_models.pop(alias)
        moved.append(alias)
        if alias not in orchestrator_models:
            orchestrator_models[alias] = model
    if not moved:
        return adjusted
    old_refs = {
        f"local-gateway/{alias}": f"{_ORCHESTRATOR_PROVIDER}/{alias}"
        for alias in moved
    }
    if isinstance(adjusted.get("model"), str) and adjusted["model"] in old_refs:
        adjusted["model"] = old_refs[adjusted["model"]]
    agents = adjusted.get("agents")
    if isinstance(agents, dict):
        for entry in agents.values():
            if (isinstance(entry, dict) and isinstance(entry.get("model"), str)
                    and entry["model"] in old_refs):
                entry["model"] = old_refs[entry["model"]]
    plugins = adjusted.get("plugins")
    if isinstance(plugins, list):
        for entry in plugins:
            if not isinstance(entry, dict):
                continue
            package = entry.get("package", entry.get("name"))
            if not isinstance(package, str) or not _LOCAL_ROUTING.search(package):
                continue
            options = entry.get("options")
            if not isinstance(options, dict):
                continue
            for key in ("leadModel", "adviserModel"):
                value = options.get(key)
                if isinstance(value, str) and value in old_refs:
                    options[key] = old_refs[value]
    return adjusted


def ensure_provider_allow(existing, defaults):
    """Keep existing policies while explicitly allowing a newly added provider."""
    if not isinstance(existing, dict):
        return existing
    default_providers = defaults.get("providers") if isinstance(defaults, dict) else None
    if (not isinstance(default_providers, dict)
            or _ORCHESTRATOR_PROVIDER not in default_providers
            or "policies" not in existing):
        return existing
    adjusted = copy.deepcopy(existing)
    policies = adjusted["policies"]
    if not isinstance(policies, list):
        return adjusted
    entries = provider_use_entries(adjusted)
    if not any(entry.get("resource") == _ORCHESTRATOR_PROVIDER
               and entry.get("effect") == "allow" for entry in entries):
        policies.append({
            "action": "provider.use",
            "resource": _ORCHESTRATOR_PROVIDER,
            "effect": "allow",
        })
    return adjusted


def validate_provider_lists(config, required):
    for field in ("enabled_providers", "disabled_providers"):
        if field not in config:
            continue
        names = config[field]
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError(f"Expected a list of provider names in {field}")
        for provider in required:
            if (provider in names) != (field == "enabled_providers"):
                raise ValueError(f"Resolve {field} before migration: {provider} is excluded")


def provider_use_entries(config):
    policies = config.get("policies")
    if policies is None:
        return []
    if not isinstance(policies, list):
        raise ValueError("Expected a list of policies")
    entries = []
    for entry in policies:
        if not isinstance(entry, dict):
            raise ValueError("Invalid policy entry")
        if entry.get("action") == "provider.use":
            entries.append(entry)
    return entries


def _legacy_provider_policy(entries):
    return entries == [
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
    ]


def provider_use_blocked(config, provider, *, allow_legacy=False):
    entries = provider_use_entries(config)
    if any(entry.get("resource") == provider and entry.get("effect") == "deny"
           for entry in entries):
        return True
    if not any(entry.get("resource") == "*" and entry.get("effect") == "deny"
               for entry in entries):
        return False
    if any(entry.get("resource") in (provider, "*") and entry.get("effect") == "allow"
           for entry in entries):
        return False
    return not (allow_legacy and _legacy_provider_policy(entries))


def validate_access(config):
    """Respect existing provider restrictions without widening them silently."""
    providers = config.get("providers")
    required = ["local-gateway"]
    if isinstance(providers, dict) and _ORCHESTRATOR_PROVIDER in providers:
        required.append(_ORCHESTRATOR_PROVIDER)
    validate_provider_lists(config, required)
    if not isinstance(providers, dict) or not isinstance(providers.get("local-gateway"), dict):
        raise ValueError("Invalid local-gateway provider")
    models = providers["local-gateway"].get("models")
    for alias in ("auto", "work"):
        if not isinstance(models, dict) or not isinstance(models.get(alias), dict):
            raise ValueError(f"Resolve missing or invalid local-gateway/{alias} model before migration")
        model = models[alias]
        name = model.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Invalid local-gateway/{alias} model name")
        capabilities = model.get("capabilities", {})
        if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools", False), bool):
            raise ValueError(f"Invalid local-gateway/{alias} capabilities")
        for direction in ("input", "output"):
            if direction in capabilities:
                modes = capabilities[direction]
                if not isinstance(modes, list) or not all(isinstance(m, str) and m for m in modes):
                    raise ValueError(f"Invalid local-gateway/{alias} {direction} capabilities")
    for alias, model in models.items():
        if isinstance(model, dict):
            validate_variants(model, alias)
    if isinstance(providers, dict) and _ORCHESTRATOR_PROVIDER in providers:
        orchestrator = providers[_ORCHESTRATOR_PROVIDER]
        if not isinstance(orchestrator, dict):
            raise ValueError("Invalid local-orchestrator provider")
        gateway_settings = providers["local-gateway"].get("settings")
        gateway_endpoint = (
            gateway_settings.get("baseURL") if isinstance(gateway_settings, dict) else None
        )
        if (
            not loopback_endpoint(gateway_endpoint)
            or orchestrator.get("settings") != {
                "baseURL": gateway_endpoint,
                "apiKey": _ORCHESTRATOR_KEY_REF,
            }
        ):
            raise ValueError("Use the generated loopback gateway and scoped orchestrator key")
        if orchestrator.get("package") != _PROVIDER_PACKAGE:
            raise ValueError("Resolve local-orchestrator adapter before migration")
        if orchestrator.get("env") != _ORCHESTRATOR_ENV:
            raise ValueError("Resolve local-orchestrator environment before migration")
        if provider_use_blocked(config, _ORCHESTRATOR_PROVIDER):
            raise ValueError("Resolve provider.use before migration: local-orchestrator is excluded")
        agents = config.get("agents")
        for name in ("general", "explore"):
            agent = agents.get(name) if isinstance(agents, dict) else None
            model = agent.get("model") if isinstance(agent, dict) else None
            if not isinstance(model, str) or not model.strip():
                raise ValueError(f"Resolve missing {name} worker model before migration")
        orchestrator_models = orchestrator.get("models")
        if not isinstance(orchestrator_models, dict) or not orchestrator_models:
            raise ValueError("Invalid local-orchestrator models")
        for alias, model in orchestrator_models.items():
            if not isinstance(model, dict):
                raise ValueError(f"Invalid local-orchestrator/{alias} model")
            validate_variants(model, alias, _ORCHESTRATOR_PROVIDER)


def validate_supported_variants(defaults, result):
    """Preserved variants must still be advertised by the generated profile."""
    default_providers = defaults.get("providers", {})
    result_providers = result.get("providers", {})
    if not isinstance(default_providers, dict) or not isinstance(result_providers, dict):
        return
    for provider_name, default_provider in default_providers.items():
        if not isinstance(default_provider, dict):
            continue
        default_models = default_provider.get("models", {})
        result_provider = result_providers.get(provider_name)
        result_models = result_provider.get("models", {}) if isinstance(result_provider, dict) else {}
        if not isinstance(default_models, dict) or not isinstance(result_models, dict):
            continue
        for alias, default_model in default_models.items():
            if not isinstance(default_model, dict):
                continue
            model = result_models.get(alias)
            if not isinstance(model, dict) or "variants" not in model:
                continue
            supported = default_model.get("variants", [])
            if not isinstance(supported, list):
                supported = []
            if any(variant not in supported for variant in model["variants"]):
                raise ValueError(f"Unsupported {provider_name}/{alias} variants")


def budget_conflicts(defaults, result):
    """Report generated budget fields that an existing profile retains instead."""
    conflicts = []
    default_compaction = defaults.get("compaction")
    result_compaction = result.get("compaction")
    if isinstance(default_compaction, dict):
        for field in ("auto", "buffer"):
            if field not in default_compaction:
                continue
            current = result_compaction.get(field) if isinstance(result_compaction, dict) else None
            expected = default_compaction[field]
            if current != expected:
                conflicts.append((f"compaction.{field}", current, expected))
    default_providers = defaults.get("providers", {})
    result_providers = result.get("providers", {})
    if not isinstance(default_providers, dict):
        return conflicts
    for provider_name, default_provider in default_providers.items():
        if not isinstance(default_provider, dict):
            continue
        default_models = default_provider.get("models")
        if not isinstance(default_models, dict):
            continue
        result_provider = result_providers.get(provider_name) if isinstance(result_providers, dict) else None
        result_models = result_provider.get("models") if isinstance(result_provider, dict) else None
        for alias, model in default_models.items():
            limit = model.get("limit") if isinstance(model, dict) else None
            if not isinstance(limit, dict):
                continue
            effective_model = result_models.get(alias) if isinstance(result_models, dict) else None
            effective_limit = effective_model.get("limit") if isinstance(effective_model, dict) else None
            for field in ("context", "input", "output"):
                if field not in limit:
                    continue
                current = effective_limit.get(field) if isinstance(effective_limit, dict) else None
                expected = limit[field]
                if current != expected:
                    conflicts.append(
                        (f"providers.{provider_name}.models.{alias}.limit.{field}",
                         current, expected)
                    )
    return conflicts


def atomic(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".profile-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["preview", "apply", "rollback"])
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument(
        "--profile", type=Path, help="Generated provider profile (required for preview and apply)"
    )
    args = parser.parse_args()
    directory = args.home / ".config" / "opencode"
    if directory.parent.is_symlink() or directory.is_symlink():
        raise ValueError("Refusing symlink configuration directory")
    if args.action == "preview":
        return migrate(args, directory)
    if args.action == "apply":
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(
        directory / ".opencode-stack-migration.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        migrate(args, directory)


def migrate(args, directory):
    target = directory / "opencode.json"
    state = directory / ".opencode-stack-migration.json"
    for path in (directory, target, state):
        if path.is_symlink():
            raise ValueError(f"Refusing symlink: {path}")
    for path in (target, state):
        if path.exists():
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
                raise ValueError(f"Refusing untrusted migration file: {path}")
    if args.action == "rollback":
        before, after = validate_backup(json.loads(state.read_bytes()))
        current = target.read_bytes() if target.exists() else None
        if current != after and current != before:
            raise ValueError("Profile changed since migration; refusing rollback")
        if current == after:
            if before is None:
                target.unlink()
            else:
                atomic(target, before)
        state.unlink()
        print("Migration rolled back")
        return
    if not args.profile:
        raise ValueError("--profile is required")
    if target.with_suffix(".jsonc").exists():
        raise ValueError("Review the existing JSONC config before migration")
    raw = args.profile.read_bytes()
    profile_id = hashlib.sha256(raw).hexdigest()
    if state.exists():
        record = json.loads(state.read_bytes())
        _, after = validate_backup(record)
        current = target.read_bytes() if target.exists() else None
        if (
            args.action == "apply"
            and record.get("profile") == profile_id
            and current == after
        ):
            validate_access(json.loads(current))
            print("Migration already applied")
            return
        raise ValueError("Migration backup exists; roll it back before another apply")
    before = target.read_bytes() if target.exists() else None
    existing = json.loads(before) if before is not None else {}
    if not isinstance(existing, dict):
        raise ValueError("Profile must be a JSON object")
    defaults = json.loads(raw)
    if not isinstance(defaults, dict):
        raise ValueError("Generated profile must be a JSON object")
    if defaults.get("model") != "local-gateway/auto":
        raise ValueError("Expected a generated OpenCode client profile")
    settings = defaults.get("providers", {}).get("local-gateway", {}).get("settings", {})
    if (
        settings.get("baseURL") != "http://127.0.0.1:4412/v1"
        or settings.get("apiKey") != "{env:OPENCODE_GATEWAY_KEY}"
    ):
        raise ValueError("Use the generated loopback gateway and scoped environment key")
    validate_access(defaults)
    default_providers = defaults.get("providers", {})
    required_providers = ["local-gateway"]
    if isinstance(default_providers, dict) and _ORCHESTRATOR_PROVIDER in default_providers:
        required_providers.append(_ORCHESTRATOR_PROVIDER)
    validate_provider_lists(existing, required_providers)
    for provider_name in required_providers:
        if provider_use_blocked(
            existing,
            provider_name,
            allow_legacy=provider_name == _ORCHESTRATOR_PROVIDER,
        ):
            raise ValueError(
                f"Resolve existing provider.use policies before migration: {provider_name} is excluded"
            )
    adapted_existing = migrate_provider_aliases(existing, defaults)
    adapted_existing = ensure_provider_allow(adapted_existing, defaults)
    if "model" in existing and existing["model"] != defaults["model"]:
        print("Conflict retained: model")
    additions = migration_defaults(adapted_existing, defaults)
    result = merge(adapted_existing, additions)
    upgrade_orchestrator_system(additions, result)
    # Only add connector access when the generated approval policy survives.
    if defaults.get("mcp", {}).get("servers"):
        if not defaults.get("permissions") or result.get("permissions") != defaults["permissions"]:
            raise ValueError("Resolve MCP permission conflicts before migration")
        if (
            result.get("mcp", {}).get("servers", {}).get("litellm_tools")
            != defaults["mcp"]["servers"]["litellm_tools"]
        ):
            raise ValueError("Resolve existing LiteLLM MCP server settings before migration")
    for provider_name, default_provider in default_providers.items():
        label = "gateway" if provider_name == "local-gateway" else "orchestrator"
        current_provider = result.get("providers", {}).get(provider_name)
        if not isinstance(current_provider, dict):
            raise ValueError(f"Resolve {label} provider before migration")
        if current_provider.get("settings") != default_provider.get("settings"):
            raise ValueError(f"Resolve {label} settings before migration")
    validate_access(result)
    validate_supported_variants(defaults, result)
    for provider_name, default_provider in default_providers.items():
        label = "gateway" if provider_name == "local-gateway" else "orchestrator"
        current_provider = result.get("providers", {}).get(provider_name)
        if current_provider.get("package") != default_provider.get("package"):
            raise ValueError(f"Resolve {label} adapter before migration")
        if "env" in default_provider and current_provider.get("env") != default_provider.get("env"):
            raise ValueError(f"Resolve {label} environment before migration")
    for path, current, expected in budget_conflicts(defaults, result):
        print(
            f"Conflict retained: {path} (existing {json.dumps(current)}, "
            f"generated {json.dumps(expected)})"
        )
    after = (json.dumps(result, indent=2, ensure_ascii=False) + "\n").encode()
    if args.action == "preview":

        def paths(old, new, prefix=""):
            for key, value in new.items():
                path = f"{prefix}.{key}" if prefix else key
                if key not in old:
                    print("Add " + path)
                elif isinstance(value, dict) and isinstance(old[key], dict):
                    paths(old[key], value, path)

        paths(existing, additions)
        return
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {
        "profile": profile_id,
        "existed": before is not None,
        "before": base64.b64encode(before or b"").decode(),
        "after": base64.b64encode(after).decode(),
    }
    # Publish the complete backup before replacing the profile.
    atomic(state, json.dumps(record).encode())
    if (target.read_bytes() if target.exists() else None) != before:
        raise ValueError("Profile changed during migration; backup retained")
    atomic(target, after)
    print(f"Profile migrated; backup: {state}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError) as exc:
        raise SystemExit(str(exc))
