#!/usr/bin/env python3
"""Preview and reversibly add missing OpenCode profile settings."""

import argparse
import base64
import json
import os
from pathlib import Path
import tempfile
import fcntl
import hashlib
import stat

from install_inventory import validate_backup
from provider_profiles import EFFORTS, ORCHESTRATOR_AGENT, VARIANT_ORDER

PRIOR_ORCHESTRATOR_SYSTEM_SHA256 = (
    "c7bbfbc7548035ea066615963aaf126758430f2febd60519ef628122d6159e36"
)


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


def validate_variants(model, alias):
    if 'variants' not in model:
        return
    variants = model['variants']
    if not isinstance(variants, list):
        raise ValueError(f'Invalid local-gateway/{alias} variants')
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
            raise ValueError(f'Invalid local-gateway/{alias} variants')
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
            == PRIOR_ORCHESTRATOR_SYSTEM_SHA256
        ):
            orchestrator["system"] = default


def validate_access(config):
    """Respect existing provider restrictions without widening them silently."""
    for field in ("enabled_providers", "disabled_providers"):
        if field not in config:
            continue
        names = config[field]
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError(f"Expected a list of provider names in {field}")
        if ("local-gateway" in names) != (field == "enabled_providers"):
            raise ValueError(f"Resolve {field} before migration: local-gateway is excluded")
    models = config["providers"]["local-gateway"].get("models")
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


def validate_supported_variants(defaults, result):
    """Preserved variants must still be advertised by the generated profile."""
    default_models = defaults.get("providers", {}).get("local-gateway", {}).get("models", {})
    result_models = result.get("providers", {}).get("local-gateway", {}).get("models", {})
    if not isinstance(default_models, dict) or not isinstance(result_models, dict):
        return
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
            raise ValueError(f"Unsupported local-gateway/{alias} variants")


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
    default_models = defaults.get("providers", {}).get("local-gateway", {}).get("models")
    result_models = result.get("providers", {}).get("local-gateway", {}).get("models")
    if isinstance(default_models, dict):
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
                        (f"providers.local-gateway.models.{alias}.limit.{field}", current, expected)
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
    if "model" in existing and existing["model"] != defaults["model"]:
        print("Conflict retained: model")
    result = merge(existing, defaults)
    upgrade_orchestrator_system(defaults, result)
    # Only add connector access when the generated approval policy survives.
    if defaults.get("mcp", {}).get("servers"):
        if not defaults.get("permissions") or result.get("permissions") != defaults["permissions"]:
            raise ValueError("Resolve MCP permission conflicts before migration")
        if (
            result.get("mcp", {}).get("servers", {}).get("litellm_tools")
            != defaults["mcp"]["servers"]["litellm_tools"]
        ):
            raise ValueError("Resolve existing LiteLLM MCP server settings before migration")
    provider = result.get("providers", {}).get("local-gateway", {})
    if not isinstance(provider, dict) or provider.get("settings") != settings:
        raise ValueError("Resolve gateway settings before migration")
    validate_access(result)
    validate_supported_variants(defaults, result)
    if provider.get("package") != defaults["providers"]["local-gateway"].get("package"):
        raise ValueError("Resolve gateway adapter before migration")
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

        paths(existing, defaults)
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
