#!/usr/bin/env python3
"""Deterministic, read-only preview of an installation placement plan."""

import argparse
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from install_inventory import (
    MANAGED_JOBS_BACKUP,
    MIGRATION_BACKUP,
    MIGRATION_LOCK,
    SERVICE_JOURNAL,
    inspect as inspect_path,
    open_home,
)
from preview_install import preview as preview_installation

SCHEMA_VERSION = 1
PROFILES = ("local", "split", "local-employer-models")
COMPONENTS = ("accounting", "classification", "client", "litellm", "secrets", "storage")
SERVICE_ALIASES = {"classifier": "classification", "gateway": "litellm"}
SERVER_COMPONENTS = ("accounting", "classification", "litellm", "secrets", "storage")
REQUIRED_DATA_COMPONENTS = ("accounting", "client", "litellm", "storage")
RECORD_PATHS = frozenset(
    {MANAGED_JOBS_BACKUP, MIGRATION_BACKUP, MIGRATION_LOCK, SERVICE_JOURNAL}
)
CLIENT_SURFACES = (
    "tui",
    "desktop",
    "orchestrator",
    "skills",
    "mcp_servers",
    "plugins",
    "permissions",
    "repository_operations",
)
ALLOWED_TOP_FIELDS = {
    "schema_version", "profile", "name", "local_host", "hosts", "services", "providers"
}
ALLOWED_HOST_FIELDS = {"id", "kind", "address", "platform"}
COMMON_SERVICE_FIELDS = {"host", "ownership", "adopt", "version", "endpoint", "data_paths"}
COMPONENT_SERVICE_FIELDS = {
    "client": {"gateway_key_ref", "model", "provider"},
    "classification": {"model"},
    "secrets": {"backend", "references"},
}
ALLOWED_PROVIDER_FIELDS = {"id", "endpoint", "paid", "credential_ref"}
VERSION_PIN_KEYS = {
    "client": "opencode_npm",
    "litellm": "litellm_requirement",
    "storage": "postgres_local",
}
PLAN_LIMIT = 1_000_000

IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,127}$")
ENV_REF = re.compile(r"^env:([A-Za-z_][A-Za-z0-9_]*)$")
KEYCHAIN_REF = re.compile(r"^keychain:([A-Za-z0-9][A-Za-z0-9._/-]{0,127})$")
VERSION = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9@._+\[\]=:/-]{0,127}$")
MODEL = re.compile(r"^([A-Za-z][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)$")
PLACEHOLDER = re.compile(
    r"placeholder|change[_-]?me|your[_-]?(?:api[_-]?)?key|[<>{}]|\$[A-Za-z_]", re.I
)
SECRET_PATTERNS = (
    re.compile(
        r"(?:^|[^A-Za-z0-9])(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}"
        r"|xox[baprs]-[A-Za-z0-9-]{8,}|AKIA[0-9A-Z]{12,})"
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{4,}", re.I),
    re.compile(
        r"(?:^|[?&])(?:api[_-]?key|access[_-]?key|token|secret|password|passwd"
        r"|sig|signature|authorization)=",
        re.I,
    ),
    re.compile(r"://[^/\s@]+@"),
)
FORBIDDEN_CREDENTIAL_FIELDS = {
    "api_key", "apikey", "password", "passwd", "secret", "token", "private_key",
    "authorization", "master_key", "credentials", "credential", "access_key", "secret_key",
}
FORBIDDEN_CREDENTIAL_SUFFIXES = (
    "_secret", "_password", "_passwd", "_token", "_api_key", "_private_key",
    "_access_key", "_secret_key",
)
KNOWN_LOCAL_COMPONENTS = {
    ".config/rex/gateway-private": "secrets",
    ".local/state/opencode": "storage",
    ".local/bin/engram": "storage",
    ".local/bin/opencode": "client",
    ".opencode/bin/opencode": "client",
    ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode": "client",
    "Library/LaunchAgents/local.opencodestack.litellm.plist": "litellm",
    "Library/LaunchAgents/local.opencodestack.postgres.plist": "storage",
    "Library/LaunchAgents/local.opencodestack.laya.plist": "classification",
    "Library/LaunchAgents/local.opencodestack.cli-update.plist": "accounting",
    "Library/LaunchAgents/local.opencodestack.model-discovery.plist": "accounting",
    "Library/LaunchAgents/local.opencodestack.catalog.plist": "accounting",
    "Library/LaunchAgents/local.opencodestack.broker.plist": "litellm",
}
NOTE = (
    "Read-only preview; no SSH, network calls, service changes or credential reads "
    "are performed. Remote hosts and remote providers are declared-only and unverified."
)


class PlanError(ValueError):
    """Input error that can be reported without echoing plan contents."""


class _Issues:
    def __init__(self):
        self.conflicts = set()
        self.warnings = set()

    def conflict(self, code, message):
        self.conflicts.add((code, message))

    def warning(self, code, message):
        self.warnings.add((code, message))


def _canonical_bytes(value):
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise PlanError("plan must contain finite JSON values") from None


def _digest(value):
    return sha256(_canonical_bytes(value)).hexdigest()


def _tracked_versions():
    try:
        data = json.loads(
            Path(__file__).with_name("versions.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError, TypeError):
        return {}
    if type(data) is not dict:
        return {}
    return {key: value for key, value in data.items() if isinstance(value, str)}


def _is_loopback_host(host):
    # host has already been stripped of brackets and normalized for URLs.
    value = host.lower().rstrip(".")
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _valid_host(host):
    if type(host) is not str or not host or len(host) > 253:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host == "localhost":
        return True
    return bool(
        re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
            r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*",
            host,
        )
    )


def _has_secret_pattern(value):
    return any(pattern.search(value) for pattern in SECRET_PATTERNS)


def _valid_identifier(value):
    return (
        type(value) is str
        and bool(IDENTIFIER.fullmatch(value))
        and not _has_secret_pattern(value)
    )


def _valid_version(value):
    return (
        type(value) is str
        and bool(VERSION.fullmatch(value))
        and not PLACEHOLDER.search(value)
        and not _has_secret_pattern(value)
    )


def _valid_data_path(value):
    if type(value) is not str or not value or len(value) > 512:
        return False
    if any(ord(ch) < 32 for ch in value) or "\\" in value:
        return False
    if value.startswith("~") or "$" in value or _has_secret_pattern(value):
        return False
    parts = value.split("/")
    if value.startswith("/"):
        if len(parts) < 2 or any(part in ("", ".", "..") for part in parts[1:]):
            return False
    else:
        if any(part in ("", ".", "..") for part in parts):
            return False
    return True


def _parse_ref(value):
    if (
        type(value) is not str
        or not value
        or len(value) > 256
        or PLACEHOLDER.search(value)
        or _has_secret_pattern(value)
    ):
        return None
    match = ENV_REF.fullmatch(value)
    if match:
        return "env", match.group(1)
    match = KEYCHAIN_REF.fullmatch(value)
    if match:
        return "keychain", match.group(1)
    return None


def _parse_endpoint(value):
    if (
        type(value) is not str
        or not value
        or len(value) > 2048
        or any(ord(ch) < 32 or ch.isspace() for ch in value)
        or "\\" in value
        or PLACEHOLDER.search(value)
        or _has_secret_pattern(value)
    ):
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "@" in parsed.netloc
    ):
        return None
    host = parsed.hostname.rstrip(".").lower()
    if not _valid_host(host):
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    path = parsed.path or "/"
    if not path.startswith("/") or "//" in path or ".." in path.split("/"):
        return None
    netloc = "[" + host + "]" if ":" in host else host
    if port is not None:
        netloc += ":" + str(port)
    canonical_path = path if path == "/" else path.rstrip("/")
    return {
        "scheme": parsed.scheme,
        "host": host,
        "port": port,
        "path": canonical_path,
        "value": value,
        "canonical": parsed.scheme + "://" + netloc + canonical_path,
    }


def _scan_exposed(value, issues):
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in FORBIDDEN_CREDENTIAL_FIELDS or normalized.endswith(
                FORBIDDEN_CREDENTIAL_SUFFIXES
            ):
                if item not in (None, "", [], {}):
                    issues.conflict(
                        "exposed_credential",
                        "plan exposes an inline credential; use env: or keychain: references",
                    )
                continue
            _scan_exposed(item, issues)
    elif isinstance(value, list):
        for item in value:
            _scan_exposed(item, issues)
    elif isinstance(value, str) and _has_secret_pattern(value):
        issues.conflict(
            "exposed_credential",
            "plan exposes an inline credential; use env: or keychain: references",
        )


def _validate_home(home):
    if not isinstance(home, Path):
        home = Path(home)
    if not home.is_absolute() or ".." in home.parts:
        raise ValueError("home must be absolute without parent traversal")
    fd = open_home(home)
    os.close(fd)


def _normalize_hosts(plan, issues):
    raw_hosts = plan.get("hosts")
    if not isinstance(raw_hosts, list) or not raw_hosts:
        issues.conflict("incomplete", "plan requires a nonempty hosts list")
        raw_hosts = []
    hosts = []
    host_by_id = {}
    remote_addresses = {}
    for index, raw in enumerate(raw_hosts):
        if type(raw) is not dict:
            issues.conflict("invalid", f"host entry {index + 1} must be an object")
            continue
        if set(raw) - ALLOWED_HOST_FIELDS:
            issues.conflict("invalid", f"host entry {index + 1} contains an unsupported field")
        host_id = raw.get("id")
        if not _valid_identifier(host_id):
            issues.conflict("incomplete", f"host entry {index + 1} requires a valid id")
            continue
        if host_id in host_by_id:
            issues.conflict("conflict", f"duplicate host id {host_id}")
            continue
        kind = raw.get("kind")
        if kind not in ("local", "remote"):
            issues.conflict("incomplete", f"host {host_id} requires kind local or remote")
            kind = None
        address = None
        if kind == "remote":
            raw_address = raw.get("address")
            if (
                type(raw_address) is not str
                or not raw_address
                or PLACEHOLDER.search(raw_address)
                or _has_secret_pattern(raw_address)
            ):
                issues.conflict("incomplete", f"remote host {host_id} requires an address")
            else:
                candidate = raw_address.strip().rstrip(".").lower()
                if not _valid_host(candidate) or _is_loopback_host(candidate):
                    issues.conflict("invalid", f"remote host {host_id} has an invalid address")
                elif candidate in remote_addresses:
                    issues.conflict("conflict", "multiple remote hosts declare the same address")
                else:
                    remote_addresses[candidate] = host_id
                    address = candidate
        elif kind == "local":
            raw_address = raw.get("address")
            if raw_address not in (None, ""):
                if not (
                    type(raw_address) is str
                    and raw_address.strip().rstrip(".").lower()
                    in ("localhost", "127.0.0.1", "::1")
                ):
                    issues.conflict(
                        "invalid", f"local host {host_id} must not declare a non-loopback address"
                    )
        platform = raw.get("platform")
        if platform is not None and not (
            type(platform) is str
            and re.fullmatch(r"[A-Za-z0-9._-]{1,32}", platform)
            and not _has_secret_pattern(platform)
        ):
            issues.conflict("invalid", f"host {host_id} has an invalid platform")
            platform = None
        host = {
            "id": host_id,
            "kind": kind,
            "address": address,
            "platform": platform,
        }
        hosts.append(host)
        host_by_id[host_id] = host
    return hosts, host_by_id


def _normalize_services(plan, issues, host_by_id):
    raw_services = plan.get("services")
    if not isinstance(raw_services, dict):
        issues.conflict("incomplete", "plan requires a services object")
        raw_services = {}
    services = {}
    for key, raw in raw_services.items():
        key_text = key if isinstance(key, str) else ""
        component = SERVICE_ALIASES.get(key_text, key_text)
        if component not in COMPONENTS:
            issues.conflict("invalid", "plan contains an unsupported service component")
            continue
        if component in services:
            issues.conflict("conflict", f"duplicate service placement for {component}")
            continue
        if type(raw) is not dict:
            issues.conflict("invalid", f"service {component} placement must be an object")
            continue
        allowed = COMMON_SERVICE_FIELDS | COMPONENT_SERVICE_FIELDS.get(component, set())
        if set(raw) - allowed:
            issues.conflict("invalid", f"service {component} contains an unsupported field")

        host_id = raw.get("host")
        if not _valid_identifier(host_id):
            issues.conflict("incomplete", f"service {component} requires a valid host id")
            host_id = None
        elif host_id not in host_by_id:
            issues.conflict("conflict", f"service {component} references an unknown host")
            host_id = None

        ownership = raw.get("ownership")
        if ownership not in ("managed", "unmanaged"):
            issues.conflict(
                "incomplete", f"service {component} requires ownership managed or unmanaged"
            )
            ownership = None
        adopt = raw.get("adopt", False)
        if type(adopt) is not bool:
            issues.conflict("invalid", f"service {component} adopt must be a boolean")
            adopt = False
        version = raw.get("version")
        if not _valid_version(version):
            issues.conflict("incomplete", f"service {component} requires a valid version")
            version = None

        endpoint = None
        endpoint_info = None
        raw_endpoint = raw.get("endpoint")
        if component in ("client", "litellm", "classification"):
            if raw_endpoint is None:
                issues.conflict("incomplete", f"service {component} requires an endpoint")
            else:
                endpoint_info = _parse_endpoint(raw_endpoint)
                if endpoint_info is None:
                    issues.conflict("invalid", f"service {component} has an invalid endpoint")
                else:
                    endpoint = raw_endpoint
        elif raw_endpoint is not None:
            issues.conflict("invalid", f"service {component} does not accept an endpoint field")

        raw_paths = raw.get("data_paths", [])
        if not isinstance(raw_paths, list):
            issues.conflict("invalid", f"service {component} data_paths must be a list")
            raw_paths = []
        data_paths = []
        for raw_path in raw_paths:
            if type(raw_path) is not str:
                issues.conflict("invalid", f"service {component} has an invalid data path")
                continue
            path_value = raw_path[:-1] if raw_path.endswith("/") and len(raw_path) > 1 else raw_path
            if not _valid_data_path(path_value):
                issues.conflict("invalid", f"service {component} has an invalid data path")
                continue
            if path_value in data_paths:
                issues.conflict("conflict", f"service {component} declares a data path more than once")
                continue
            data_paths.append(path_value)
        if component in REQUIRED_DATA_COMPONENTS and not data_paths:
            issues.conflict("incomplete", f"service {component} requires at least one data path")

        service = {
            "host": host_id,
            "ownership": ownership,
            "adopt": adopt,
            "version": version,
            "endpoint": endpoint,
            "endpoint_info": endpoint_info,
            "data_paths": sorted(data_paths),
        }
        if component == "client":
            provider = raw.get("provider")
            if not _valid_identifier(provider):
                issues.conflict("incomplete", "client service requires a valid provider id")
                provider = None
            model = raw.get("model")
            if (
                type(model) is not str
                or PLACEHOLDER.search(model)
                or _has_secret_pattern(model)
                or not MODEL.fullmatch(model)
            ):
                issues.conflict("incomplete", "client service requires a valid model alias")
                model = None
            key_ref = raw.get("gateway_key_ref")
            parsed_key = _parse_ref(key_ref)
            if parsed_key is None or parsed_key[0] != "env":
                issues.conflict(
                    "incomplete", "client service requires an env gateway key reference"
                )
                key_ref = None
            elif provider is not None and model is not None and not model.startswith(provider + "/"):
                issues.conflict("conflict", "client model must belong to the configured gateway provider")
            service.update(provider=provider, model=model, gateway_key_ref=key_ref)
        elif component == "classification":
            model = raw.get("model")
            if model is not None and not (
                type(model) is str
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model)
                and not PLACEHOLDER.search(model)
                and not _has_secret_pattern(model)
            ):
                issues.conflict("invalid", "classification service has an invalid model")
                model = None
            service["model"] = model
        elif component == "secrets":
            backend = raw.get("backend")
            if backend not in ("keychain", "environment"):
                issues.conflict(
                    "incomplete", "secrets service requires backend keychain or environment"
                )
                backend = None
            raw_refs = raw.get("references")
            references = []
            if not isinstance(raw_refs, list) or not raw_refs:
                issues.conflict("incomplete", "secrets service requires at least one reference")
                raw_refs = []
            for reference in raw_refs:
                if _parse_ref(reference) is None:
                    issues.conflict("invalid", "secrets service contains an invalid reference")
                    continue
                if reference in references:
                    issues.conflict("conflict", "secrets service declares a reference more than once")
                    continue
                references.append(reference)
            service.update(backend=backend, references=sorted(references))
        services[component] = service
    for component in COMPONENTS:
        if component not in services:
            issues.conflict("incomplete", f"plan is missing service placement for {component}")
    return services


def _normalize_providers(plan, issues):
    raw_providers = plan.get("providers")
    if not isinstance(raw_providers, list) or not raw_providers:
        issues.conflict("incomplete", "plan requires at least one provider")
        raw_providers = []
    providers = []
    provider_ids = set()
    provider_endpoints = set()
    for index, raw in enumerate(raw_providers):
        if type(raw) is not dict:
            issues.conflict("invalid", f"provider entry {index + 1} must be an object")
            continue
        if set(raw) - ALLOWED_PROVIDER_FIELDS:
            issues.conflict("invalid", f"provider entry {index + 1} contains an unsupported field")
        provider_id = raw.get("id")
        if not _valid_identifier(provider_id):
            issues.conflict("incomplete", f"provider entry {index + 1} requires a valid id")
            continue
        if provider_id in provider_ids:
            issues.conflict("conflict", f"duplicate provider id {provider_id}")
            continue
        provider_ids.add(provider_id)
        endpoint_info = _parse_endpoint(raw.get("endpoint"))
        if endpoint_info is None:
            issues.conflict("invalid", f"provider {provider_id} has an invalid endpoint")
            continue
        endpoint = raw.get("endpoint")
        paid = raw.get("paid")
        if type(paid) is not bool:
            issues.conflict("incomplete", f"provider {provider_id} requires boolean paid")
            paid = None
        credential_ref = raw.get("credential_ref")
        parsed_credential = None
        if credential_ref is not None:
            parsed_credential = _parse_ref(credential_ref)
            if parsed_credential is None:
                issues.conflict("invalid", f"provider {provider_id} has an invalid credential reference")
                credential_ref = None
        if not _is_loopback_host(endpoint_info["host"]) and credential_ref is None:
            issues.conflict("incomplete", f"remote provider {provider_id} requires a credential reference")
        canonical = endpoint_info["canonical"]
        if canonical in provider_endpoints:
            issues.conflict("conflict", "multiple providers declare the same endpoint")
        else:
            provider_endpoints.add(canonical)
        providers.append(
            {
                "id": provider_id,
                "endpoint": endpoint,
                "endpoint_info": endpoint_info,
                "paid": paid,
                "credential_ref": credential_ref,
            }
        )
    return providers


def _declared_component_for_path(path, services, host_by_id):
    matches = []
    for component, service in sorted(services.items()):
        host = host_by_id.get(service.get("host"))
        if not host or host.get("kind") != "local":
            continue
        for declared in service.get("data_paths", []):
            if declared.startswith("/"):
                continue
            if path == declared or path.startswith(declared + "/"):
                matches.append((-len(declared), component))
    if matches:
        return sorted(matches)[0][1]
    return None


def _fallback_component_for_path(path, services, host_by_id):
    component = KNOWN_LOCAL_COMPONENTS.get(path)
    if component is None:
        if path == ".config/opencode" or path.startswith(".config/opencode/"):
            component = "client"
        elif path.startswith(".config/rex/gateway/runtime"):
            component = "litellm"
        elif path == ".config/rex/gateway" or path.startswith(".config/rex/gateway/"):
            component = "litellm"
    if component is None:
        return None
    service = services.get(component)
    host = host_by_id.get(service.get("host")) if service else None
    if not host or host.get("kind") != "local":
        return None
    return component


def _component_for_retained(path, services, host_by_id):
    component = _declared_component_for_path(path, services, host_by_id)
    if component is not None:
        return component
    return _fallback_component_for_path(path, services, host_by_id)


def _list_home_directory(home, rel):
    fd = open_home(home)
    try:
        for part in rel.split("/"):
            if part in ("", ".", ".."):
                return None
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
        return sorted(os.listdir(fd))
    except OSError:
        return None
    finally:
        os.close(fd)


def _scan_directory_unmanaged(home, rel, managed, records):
    entries = _list_home_directory(home, rel)
    if entries is None:
        return [rel]
    if not entries:
        return [rel]
    unmanaged = []
    for name in entries:
        child = rel + "/" + name
        if child in managed or child in records:
            continue
        if any(item.startswith(child + "/") for item in managed) or any(
            item.startswith(child + "/") for item in records
        ):
            unmanaged.extend(_scan_directory_unmanaged(home, child, managed, records))
        else:
            unmanaged.append(child)
    return unmanaged


def _detect_unmanaged(state, home, services, host_by_id):
    managed = {
        item for item in state.get("managed_candidates", []) if isinstance(item, str)
    }
    retained = set()
    for entry in state.get("retained_unverified", []):
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            retained.add(entry["path"])
    candidates = set(retained - managed) - RECORD_PATHS
    for component, service in sorted(services.items()):
        host = host_by_id.get(service.get("host"))
        if not host or host.get("kind") != "local":
            continue
        for declared in service.get("data_paths", []):
            if declared.startswith("/") or declared in managed or declared in RECORD_PATHS:
                continue
            kind, _ = inspect_path(home, declared)
            if kind == "absent":
                continue
            if kind == "directory":
                candidates.update(
                    _scan_directory_unmanaged(home, declared, managed, RECORD_PATHS)
                )
            else:
                candidates.add(declared)
    detected = {}
    for path in sorted(candidates - managed - RECORD_PATHS):
        component = _component_for_retained(path, services, host_by_id)
        if component in services:
            detected.setdefault(component, set()).add(path)
    return {key: sorted(value) for key, value in detected.items()}


def _local_summary(state):
    launchagents = state.get("managed_launchagents")
    lifecycle = state.get("managed_lifecycle")
    return {
        "profile_status": state.get("profile_status"),
        "blocked": bool(state.get("blocked")),
        "managed_candidates": sorted(
            item for item in state.get("managed_candidates", []) if isinstance(item, str)
        ),
        "retained_unverified": sorted(
            entry["path"]
            for entry in state.get("retained_unverified", [])
            if isinstance(entry, dict) and isinstance(entry.get("path"), str)
        ),
        "managed_launchagents_status": (
            launchagents.get("status") if isinstance(launchagents, dict) else None
        ),
        "managed_lifecycle_status": (
            lifecycle.get("status") if isinstance(lifecycle, dict) else None
        ),
        "managed_lifecycle_active": bool(
            lifecycle.get("active") if isinstance(lifecycle, dict) else False
        ),
    }


def _check_cross_plan(plan, issues, profile, hosts, host_by_id, local_host_id, services, providers):
    client = services.get("client")
    litellm = services.get("litellm")
    classification = services.get("classification")
    secrets = services.get("secrets")

    gateway_info = litellm.get("endpoint_info") if litellm else None
    client_info = client.get("endpoint_info") if client else None
    if client_info and gateway_info:
        if client_info["canonical"] != gateway_info["canonical"]:
            issues.conflict("conflict", "client endpoint must match the LiteLLM gateway endpoint")
    for component, service in (("client", client), ("litellm", litellm)):
        if service and service.get("endpoint_info"):
            if service["endpoint_info"]["path"].rstrip("/") != "/v1":
                issues.conflict("invalid", f"{component} gateway endpoint path must be /v1")

    gateway_canonical = (
        gateway_info["canonical"] if gateway_info else (client_info["canonical"] if client_info else None)
    )
    if classification and classification.get("endpoint_info") and gateway_canonical:
        if classification["endpoint_info"]["canonical"] == gateway_canonical:
            issues.conflict("conflict", "classification endpoint must differ from the gateway endpoint")
    for provider in providers:
        if gateway_canonical and provider["endpoint_info"]["canonical"] == gateway_canonical:
            issues.conflict("conflict", f"provider {provider['id']} endpoint must differ from the gateway endpoint")

    for component, service in services.items():
        info = service.get("endpoint_info")
        if info and not _is_loopback_host(info["host"]) and info["scheme"] != "https":
            issues.conflict("exposed_credential", f"remote endpoint for {component} requires https")
    for provider in providers:
        info = provider["endpoint_info"]
        if not _is_loopback_host(info["host"]) and info["scheme"] != "https":
            issues.conflict(
                "exposed_credential", f"remote provider {provider['id']} endpoint requires https"
            )
        if _is_loopback_host(info["host"]):
            issues.warning(
                "local_provider", f"provider {provider['id']} uses a loopback endpoint"
            )
        else:
            issues.warning(
                "network_unverified",
                "remote provider endpoints are declared-only; preview performs no network calls",
            )

    if secrets and secrets.get("references"):
        references = set(secrets["references"])
        if client and client.get("gateway_key_ref") and client["gateway_key_ref"] not in references:
            issues.conflict(
                "incomplete",
                "client gateway key reference is not listed in secrets placement",
            )
        for provider in providers:
            if provider.get("credential_ref") and provider["credential_ref"] not in references:
                issues.conflict(
                    "incomplete",
                    f"provider {provider['id']} credential reference is not listed in secrets placement",
                )

    client_host = host_by_id.get(client.get("host")) if client else None
    if client and client_host and client_host.get("kind") != "local":
        issues.conflict("conflict", "client-owned component must remain local")
    if client and client.get("host") and local_host_id and client.get("host") != local_host_id:
        issues.conflict("conflict", "client-owned component must remain on the local host")

    remote_hosts = [host for host in hosts if host.get("kind") == "remote"]
    local_hosts = [host for host in hosts if host.get("kind") == "local"]
    gateway_host = host_by_id.get(litellm.get("host")) if litellm else None
    gateway_host_id = litellm.get("host") if gateway_host else None

    if profile in ("local", "local-employer-models"):
        if len(hosts) != 1 or len(remote_hosts) != 0 or local_host_id is None:
            issues.conflict(
                "conflict", "local profiles require exactly one local host and no remote hosts"
            )
        if local_host_id is not None:
            for component, service in sorted(services.items()):
                if service.get("host") is not None and service.get("host") != local_host_id:
                    issues.conflict(
                        "conflict",
                        f"{component} must be placed on the local host in the {profile} profile",
                    )
            if gateway_info and not _is_loopback_host(gateway_info["host"]):
                issues.conflict("conflict", "local profile gateway endpoint must be loopback")
            if client_info and not _is_loopback_host(client_info["host"]):
                issues.conflict(
                    "conflict",
                    "client endpoint must address the local gateway, not a remote gateway or provider",
                )
            if classification and classification.get("endpoint_info"):
                if not _is_loopback_host(classification["endpoint_info"]["host"]):
                    issues.conflict("conflict", "local classification endpoint must be loopback")
        if profile == "local":
            for provider in providers:
                if not _is_loopback_host(provider["endpoint_info"]["host"]):
                    issues.conflict("conflict", "local offline profile cannot use remote providers")
        else:
            for provider in providers:
                if _is_loopback_host(provider["endpoint_info"]["host"]):
                    issues.conflict(
                        "conflict",
                        "local-employer-models profile requires remote employer providers only",
                    )
    elif profile == "split":
        if len(hosts) != 2 or len(local_hosts) != 1 or len(remote_hosts) != 1:
            issues.conflict(
                "conflict", "split profile requires one local host and one remote gateway host"
            )
        remote_host = remote_hosts[0] if len(remote_hosts) == 1 else None
        expected_gateway_host = (
            remote_host["id"]
            if remote_host is not None
            else gateway_host_id if gateway_host and gateway_host.get("kind") == "remote" else None
        )
        if gateway_host is not None and gateway_host.get("kind") != "remote":
            issues.conflict("conflict", "split profile requires LiteLLM on the remote host")
        if expected_gateway_host is not None:
            for component in SERVER_COMPONENTS:
                service = services.get(component)
                if service and service.get("host") and service["host"] != expected_gateway_host:
                    issues.conflict(
                        "conflict",
                        f"{component} must be placed with the remote gateway host in the split profile",
                    )
        if gateway_info:
            if _is_loopback_host(gateway_info["host"]):
                issues.conflict("conflict", "split gateway endpoint must be remote, not loopback")
            if remote_host and remote_host.get("address"):
                if gateway_info["host"] != remote_host["address"]:
                    issues.conflict("conflict", "split gateway endpoint must match the remote host address")
            if gateway_info["scheme"] != "https":
                issues.conflict("conflict", "split gateway endpoint must use https")

    claimed_paths = {}
    for component, service in sorted(services.items()):
        host = host_by_id.get(service.get("host"))
        for path in service.get("data_paths", []):
            if host:
                if host.get("kind") == "local" and path.startswith("/"):
                    issues.conflict(
                        "conflict", f"local service {component} data path must be relative to the local home"
                    )
                elif host.get("kind") == "remote" and not path.startswith("/"):
                    issues.conflict(
                        "conflict", f"remote service {component} data path must be absolute"
                    )
                key = (host["id"], path)
                if key in claimed_paths and claimed_paths[key] != component:
                    issues.conflict(
                        "conflict", f"data path on {host['id']} is claimed by multiple services"
                    )
                else:
                    claimed_paths[key] = component


def _client_surface_settings(client):
    key_ref = client.get("gateway_key_ref")
    match = ENV_REF.fullmatch(key_ref) if isinstance(key_ref, str) else None
    env_name = match.group(1) if match else None
    provider = client.get("provider")
    policies = [
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        {"action": "provider.use", "resource": provider, "effect": "allow"},
    ]
    return {
        "provider": provider,
        "model": client.get("model"),
        "endpoint": client.get("endpoint"),
        "credential_ref": key_ref,
        "api_key": "{env:" + env_name + "}" if env_name else None,
        "env": [env_name] if env_name else [],
        "provider_access": "gateway-only",
        "direct_provider_access": False,
        "policies": policies,
    }


def preview(plan, home, *, check_local=True):
    """Return a deterministic, read-only placement preview report."""
    if type(plan) is not dict:
        raise PlanError("plan must be a JSON object")
    plan_digest = _digest(plan)
    issues = _Issues()
    _scan_exposed(plan, issues)

    if set(plan) - ALLOWED_TOP_FIELDS:
        issues.conflict("invalid", "plan contains an unsupported top-level field")
    schema_version = plan.get("schema_version")
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        issues.conflict("incomplete", "plan requires schema_version 1")
    profile = plan.get("profile")
    if profile not in PROFILES:
        issues.conflict(
            "incomplete", "plan requires profile local, split or local-employer-models"
        )
        profile = None
    name = None
    if "name" in plan:
        raw_name = plan.get("name")
        if (
            type(raw_name) is str
            and 0 < len(raw_name) <= 120
            and "\n" not in raw_name
            and "\r" not in raw_name
            and not _has_secret_pattern(raw_name)
        ):
            name = raw_name
        else:
            issues.conflict("invalid", "plan name must be a short plain string")

    hosts, host_by_id = _normalize_hosts(plan, issues)
    local_hosts = [host for host in hosts if host.get("kind") == "local"]
    if len(local_hosts) != 1:
        issues.conflict("incomplete", "plan requires exactly one local host")
    local_host_id = local_hosts[0]["id"] if len(local_hosts) == 1 else None
    declared_local = plan.get("local_host")
    if declared_local is not None:
        if not _valid_identifier(declared_local):
            issues.conflict("invalid", "plan local_host must be a valid host id")
        elif local_host_id is not None and declared_local != local_host_id:
            issues.conflict("conflict", "plan local_host does not match the local host entry")
        elif local_host_id is None and declared_local not in host_by_id:
            issues.conflict("conflict", "plan local_host does not match a host entry")

    services = _normalize_services(plan, issues, host_by_id)
    providers = _normalize_providers(plan, issues)

    tracked_versions = _tracked_versions()
    versions = {}
    for component in COMPONENTS:
        service = services.get(component)
        pin_key = VERSION_PIN_KEYS.get(component)
        expected = tracked_versions.get(pin_key) if pin_key else None
        planned = service.get("version") if service else None
        if service is None:
            versions[component] = {"planned": None, "tracked_pin": expected, "matches": None}
            continue
        matches = None if expected is None else planned == expected
        if expected is not None and planned is not None and planned != expected:
            issues.conflict("version_conflict", f"{component} version does not match the tracked pin")
        versions[component] = {"planned": planned, "tracked_pin": expected, "matches": matches}

    local_state = None
    detected = {}
    if check_local:
        home_path = Path(home)
        _validate_home(home_path)
        try:
            local_state = preview_installation(home_path)
        except (OSError, ValueError):
            raise ValueError(
                "home must be an absolute, accessible directory without symlink traversal"
            ) from None
        if local_state.get("blocked") is True:
            issues.conflict(
                "local_blocked",
                "local installation preview is blocked; review ownership, lifecycle or launchagent state",
            )
        detected = _detect_unmanaged(local_state, home_path, services, host_by_id)

    for component, service in sorted(services.items()):
        paths = detected.get(component, [])
        service["adopted_paths"] = paths if service.get("adopt") else []
        if service.get("ownership") == "unmanaged" and not service.get("adopt"):
            issues.conflict(
                "unmanaged_adoption",
                f"unmanaged component {component} requires explicit adoption (set adopt to true)",
            )
        if paths and not service.get("adopt"):
            for path in paths:
                issues.conflict(
                    "unmanaged_adoption",
                    f"unmanaged local resource {path} for {component} requires explicit adoption (set adopt to true)",
                )

    _check_cross_plan(
        plan, issues, profile, hosts, host_by_id, local_host_id, services, providers
    )

    hosts_out = []
    for host in sorted(hosts, key=lambda item: item["id"]):
        hosts_out.append(
            {
                "id": host["id"],
                "kind": host["kind"],
                "local": host.get("kind") == "local",
                "address": host.get("address"),
                "platform": host.get("platform"),
                "inspection": (
                    "local-read-only" if host.get("kind") == "local" else "declared-only"
                ),
            }
        )

    services_out = {}
    data_locations = []
    for component in COMPONENTS:
        service = services.get(component)
        if service is None:
            continue
        host = host_by_id.get(service.get("host"))
        host_kind = host.get("kind") if host else None
        info = service.get("endpoint_info")
        reported_paths = [
            path
            for path in sorted(service.get("data_paths", []))
            if not (host_kind == "local" and path.startswith("/"))
        ]
        entry = {
            "host": service.get("host"),
            "host_kind": host_kind,
            "local": host_kind == "local",
            "ownership": service.get("ownership"),
            "adopt": bool(service.get("adopt", False)),
            "adopted_paths": sorted(service.get("adopted_paths", [])),
            "version": service.get("version"),
            "endpoint": service.get("endpoint"),
            "endpoint_local": _is_loopback_host(info["host"]) if info else None,
            "data_paths": reported_paths,
        }
        if component == "client":
            entry.update(
                provider=service.get("provider"),
                model=service.get("model"),
                gateway_key_ref=service.get("gateway_key_ref"),
            )
        elif component == "classification":
            entry["model"] = service.get("model")
        elif component == "secrets":
            entry.update(
                backend=service.get("backend"),
                references=sorted(service.get("references", [])),
            )
        services_out[component] = entry
        adopted_paths = set(service.get("adopted_paths", []))
        location_paths = set(reported_paths) | adopted_paths
        for path in sorted(location_paths):
            data_locations.append(
                {
                    "component": component,
                    "host": service.get("host"),
                    "host_kind": host_kind,
                    "local": host_kind == "local",
                    "path": path,
                    "ownership": service.get("ownership"),
                    "adopted": path in adopted_paths,
                }
            )
    data_locations.sort(
        key=lambda item: (item["component"], item["host"] or "", item["path"])
    )

    litellm = services.get("litellm")
    gateway_host_id = litellm.get("host") if litellm else None
    gateway_host = host_by_id.get(gateway_host_id) if gateway_host_id else None
    gateway_remote = bool(gateway_host and gateway_host.get("kind") == "remote")
    providers_out = []
    for provider in sorted(providers, key=lambda item: item["id"]):
        info = provider["endpoint_info"]
        loopback = _is_loopback_host(info["host"])
        providers_out.append(
            {
                "id": provider["id"],
                "endpoint": provider["endpoint"],
                "paid": provider.get("paid"),
                "credential_ref": provider.get("credential_ref"),
                "endpoint_local": loopback,
                "remote": not loopback,
                "remote_from_gateway": not loopback,
                "remote_from_client": gateway_remote or not loopback,
            }
        )

    client = services.get("client")
    client_host = host_by_id.get(client.get("host")) if client else None
    client_info = client.get("endpoint_info") if client else None
    client_endpoint_local = (
        _is_loopback_host(client_info["host"]) if client_info else None
    )
    all_services_local = bool(services) and all(
        host_by_id.get(service.get("host"), {}).get("kind") == "local"
        for service in services.values()
        if service.get("host") in host_by_id
    )
    single_machine = (
        len(hosts) == 1
        and hosts[0].get("kind") == "local"
        and all_services_local
    )
    offline = bool(
        profile == "local"
        and single_machine
        and not gateway_remote
        and all(not provider["remote"] for provider in providers_out)
    )
    topology = {
        "profile": profile,
        "local_host": local_host_id,
        "gateway_host": gateway_host_id,
        "gateway_host_kind": gateway_host.get("kind") if gateway_host else None,
        "remote_gateway": gateway_remote,
        "client_host": client.get("host") if client else None,
        "client_local": bool(client_host and client_host.get("kind") == "local"),
        "client_endpoint_local": client_endpoint_local,
        "remote_provider_ids": sorted(
            provider["id"] for provider in providers_out if provider["remote"]
        ),
        "local_provider_ids": sorted(
            provider["id"] for provider in providers_out if not provider["remote"]
        ),
        "single_machine": single_machine,
        "offline": offline,
        "direct_client_provider_access": False,
    }

    client_endpoints = {
        "gateway": {
            "url": client.get("endpoint") if client else None,
            "local": client_endpoint_local,
            "host": gateway_host_id,
            "host_kind": gateway_host.get("kind") if gateway_host else None,
            "transport": (
                "loopback"
                if client_endpoint_local
                else "https" if client_info and client_info["scheme"] == "https" else None
            ),
            "remote_gateway": gateway_remote,
        },
        "provider_access": "gateway-only",
        "providers": [
            {"id": provider["id"], "via_gateway": True} for provider in providers_out
        ],
    }

    client_placement = {
        "host": client.get("host") if client else None,
        "host_kind": client_host.get("kind") if client_host else None,
        "local": bool(client_host and client_host.get("kind") == "local"),
        "components": {surface: "client" for surface in CLIENT_SURFACES},
    }

    if client is not None:
        terminal_settings = _client_surface_settings(client)
        desktop_settings = _client_surface_settings(client)
        terminal_digest = _digest(terminal_settings)
        desktop_digest = _digest(desktop_settings)
        equivalent = terminal_digest == desktop_digest
        settings_digest = _digest(
            {"terminal": terminal_digest, "desktop": desktop_digest}
        )
    else:
        terminal_settings = {}
        desktop_settings = {}
        terminal_digest = None
        desktop_digest = None
        settings_digest = None
        equivalent = False
    client_settings = {
        "terminal": terminal_settings,
        "desktop": desktop_settings,
        "equivalent": equivalent,
        "terminal_digest": terminal_digest,
        "desktop_digest": desktop_digest,
        "settings_digest": settings_digest,
    }

    if local_state is not None:
        local_inventory = _local_summary(local_state)
    else:
        local_inventory = None

    if any(host.get("kind") == "remote" for host in hosts):
        issues.warning(
            "remote_host_unverified",
            "remote hosts are declared-only; preview performs no SSH or remote verification",
        )

    ordered_conflicts = sorted(issues.conflicts)
    conflict_messages = sorted({message for _, message in ordered_conflicts})
    conflict_codes = sorted({code for code, _ in ordered_conflicts})
    ordered_warnings = sorted(issues.warnings)
    warning_messages = sorted({message for _, message in ordered_warnings})
    warning_codes = sorted({code for code, _ in ordered_warnings})
    blocked = bool(conflict_messages)

    report = {
        "schema_version": SCHEMA_VERSION,
        "mode": "preview",
        "status": "blocked" if blocked else "ready",
        "blocked": blocked,
        "plan_digest": plan_digest,
        "name": name,
        "profile": profile,
        "hosts": hosts_out,
        "services": services_out,
        "providers": providers_out,
        "versions": versions,
        "tracked_versions": tracked_versions,
        "data_locations": data_locations,
        "topology": topology,
        "client_endpoints": client_endpoints,
        "client_placement": client_placement,
        "client_settings": client_settings,
        "local_inventory": local_inventory,
        "conflicts": conflict_messages,
        "conflict_codes": conflict_codes,
        "warnings": warning_messages,
        "warning_codes": warning_codes,
        "note": NOTE,
    }
    report["preview_digest"] = _digest(report)
    return report


def load_plan(source, *, stdin=None):
    """Read a bounded JSON plan from a safe regular file or '-' for stdin."""
    if source == "-":
        stream = sys.stdin if stdin is None else stdin
        text = stream.read(PLAN_LIMIT + 1)
        if len(text) > PLAN_LIMIT:
            raise PlanError("plan input is too large")
    else:
        source = str(source)
        if ".." in Path(source).parts:
            raise PlanError("plan path must not contain parent traversal")
        path = Path(source).absolute()
        try:
            kind, raw = inspect_path(path.parent, path.name, read=True)
        except (OSError, ValueError):
            raise PlanError("plan must be a safe readable JSON file") from None
        if kind != "file" or raw is None or len(raw) > PLAN_LIMIT:
            raise PlanError("plan must be a safe readable JSON file")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise PlanError("plan must be UTF-8 JSON") from None

    def reject_constant(_value):
        raise ValueError("non-finite number")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        return json.loads(
            text, parse_constant=reject_constant, object_pairs_hook=unique_object
        )
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise PlanError("plan is not valid JSON") from None


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan",
        "--input",
        dest="plan",
        required=True,
        help="Placement plan JSON path, or - for stdin",
    )
    parser.add_argument("--home", type=Path, default=Path.home())
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        plan = load_plan(args.plan)
    except (PlanError, OSError, ValueError):
        parser.error("--plan must be a safe readable JSON plan object")
    try:
        report = preview(plan, args.home)
    except PlanError:
        parser.error("--plan must be a safe readable JSON plan object")
    except (OSError, ValueError):
        parser.error("--home must be an absolute, accessible directory without symlink traversal")
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    return 1 if report["blocked"] else 0


if __name__ == "__main__":
    sys.exit(main())
