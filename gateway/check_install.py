#!/usr/bin/env python3
"""Check a generated OpenCode client and its local LiteLLM roster without inference."""
import argparse
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import sys

from migrate_profile import validate_access


class CheckError(ValueError):
    """A diagnostic safe to display without echoing client or response data."""


def unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate JSON field")
        result[name] = value
    return result


GATEWAY_PREFIX = "local-gateway/"
ORCHESTRATOR_PROVIDER = "local-orchestrator"
ORCHESTRATOR_PREFIX = ORCHESTRATOR_PROVIDER + "/"
GATEWAY_ADAPTER = "@opencode/ai/providers/openai-compatible"
ORCHESTRATOR_KEY_REF = "{env:OPENCODE_ORCHESTRATOR_KEY}"


def provider_alias(model, prefix):
    if not isinstance(model, str) or not model.startswith(prefix):
        return None
    alias = model[len(prefix):]
    if not alias or any(char.isspace() or char == "*" for char in alias):
        return None
    return alias


def gateway_alias(model):
    return provider_alias(model, GATEWAY_PREFIX)


def orchestrator_alias(model):
    return provider_alias(model, ORCHESTRATOR_PREFIX)


def require_orchestrator_permission(config):
    policies = config.get("policies")
    if not isinstance(policies, list):
        raise CheckError("Grant explicit provider.use permission for local-orchestrator")
    allowed = False
    for entry in policies:
        if not isinstance(entry, dict) or entry.get("action") != "provider.use":
            continue
        if entry.get("resource") != ORCHESTRATOR_PROVIDER:
            continue
        effect = entry.get("effect")
        if effect == "deny":
            raise CheckError("Grant explicit provider.use permission for local-orchestrator")
        if effect == "allow":
            allowed = True
    if not allowed:
        raise CheckError("Grant explicit provider.use permission for local-orchestrator")


def require_worker_models(config):
    agents = config.get("agents")
    if agents is not None and not isinstance(agents, dict):
        raise CheckError("Check selected agent gateway models")
    for name in ("general", "explore"):
        agent = agents.get(name) if isinstance(agents, dict) else None
        model = agent.get("model") if isinstance(agent, dict) else None
        if model != "local-gateway/auto":
            raise CheckError("Check worker models use local-gateway/auto")


def required_model_aliases(config, provider, orchestrator_provider):
    required = {"auto", "work"}
    default_alias = gateway_alias(config.get("model"))
    if default_alias is not None:
        required.add(default_alias)
    orchestrator_enabled = orchestrator_provider is not None
    orchestrator_required = set() if orchestrator_enabled else None
    orchestrator_agent_alias = None

    agents = config.get("agents")
    if agents is not None and not isinstance(agents, dict):
        raise CheckError("Check selected agent gateway models")

    orchestrator_agent = agents.get("orchestrator") if isinstance(agents, dict) else None
    orchestrator_model = (
        orchestrator_agent.get("model") if isinstance(orchestrator_agent, dict) else None
    )
    if orchestrator_enabled:
        alias = orchestrator_alias(orchestrator_model)
        if alias is None:
            raise CheckError("Check orchestrator model uses local-orchestrator")
        orchestrator_agent_alias = alias
        orchestrator_required.add(alias)
    else:
        if isinstance(orchestrator_model, str) and orchestrator_model.startswith(ORCHESTRATOR_PREFIX):
            raise CheckError("Expected a local-orchestrator provider definition")
        if isinstance(orchestrator_model, str) and orchestrator_model.startswith(GATEWAY_PREFIX):
            alias = gateway_alias(orchestrator_model)
            if alias is None:
                raise CheckError("Check selected agent gateway models")
            required.add(alias)
            orchestrator_agent_alias = alias

    for name in ("general", "explore"):
        agent = agents.get(name) if isinstance(agents, dict) else None
        model = agent.get("model") if isinstance(agent, dict) else None
        if orchestrator_enabled:
            if model != "local-gateway/auto":
                raise CheckError("Check worker models use local-gateway/auto")
            continue
        if isinstance(model, str) and model.startswith(ORCHESTRATOR_PREFIX):
            raise CheckError("Expected a local-orchestrator provider definition")
        if not isinstance(model, str) or not model.startswith(GATEWAY_PREFIX):
            continue
        alias = gateway_alias(model)
        if alias is None:
            raise CheckError("Check selected agent gateway models")
        required.add(alias)

    plugins = config.get("plugins")
    if plugins is not None and not isinstance(plugins, list):
        raise CheckError("Check plugin declarations")
    for entry in plugins or ():
        if not isinstance(entry, dict):
            continue
        package = entry.get("package", entry.get("name"))
        if not isinstance(package, str):
            continue
        normalized = package.replace("\\", "/").rstrip("/")
        if not (normalized in ("local-routing", "plugins/local-routing", "./plugins/local-routing")
                or normalized.endswith("/plugins/local-routing")):
            continue
        options = entry.get("options")
        if options is None:
            continue
        if not isinstance(options, dict):
            raise CheckError("Check routing plugin lead and adviser model options")
        lead_model = options.get("leadModel")
        adviser_model = options.get("adviserModel")
        if lead_model is None and adviser_model is None:
            continue
        if orchestrator_enabled:
            lead_alias = orchestrator_alias(lead_model)
            if lead_alias is None or lead_alias != orchestrator_agent_alias:
                raise CheckError("Check routing plugin lead and adviser model options")
            orchestrator_required.add(lead_alias)
            if adviser_model is not None:
                adviser_alias = orchestrator_alias(adviser_model)
                if adviser_alias is None or adviser_alias == lead_alias:
                    raise CheckError("Check routing plugin lead and adviser model options")
                orchestrator_required.add(adviser_alias)
            continue
        lead_alias = gateway_alias(lead_model)
        if lead_alias is None or orchestrator_agent_alias != lead_alias:
            raise CheckError("Check routing plugin lead and adviser model options")
        required.add(lead_alias)
        if adviser_model is not None:
            adviser_alias = gateway_alias(adviser_model)
            if adviser_alias is None or adviser_alias == lead_alias:
                raise CheckError("Check routing plugin lead and adviser model options")
            required.add(adviser_alias)

    models = provider.get("models")
    if not isinstance(models, dict) or any(alias not in models for alias in required):
        raise CheckError("Client must list each selected gateway model alias")
    if orchestrator_enabled:
        orchestrator_models = orchestrator_provider.get("models")
        if (not isinstance(orchestrator_models, dict)
                or set(orchestrator_models) != orchestrator_required):
            raise CheckError(
                "Client must list exactly the selected local-orchestrator model aliases"
            )
    return required, orchestrator_required


def required_gateway_aliases(config, provider):
    required, _ = required_model_aliases(config, provider, None)
    return required


def scoped_key(name, message):
    key = os.environ.get(name, "")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise CheckError(message)
    return key


def fetch_roster(port, key, orchestrator=False):
    # Never follow redirects, read proxy settings or derive a destination from client data.
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", "/v1/models", headers={"Authorization": "Bearer " + key})
        response = connection.getresponse()
        if response.status != 200:
            if orchestrator:
                raise CheckError(
                    f"Orchestrator gateway roster request failed (HTTP {response.status})"
                )
            raise CheckError(f"Gateway roster request failed (HTTP {response.status})")
        data = response.read(1_000_001)
    finally:
        connection.close()
    if len(data) > 1_000_000:
        raise CheckError("Gateway roster exceeds the size limit")
    payload = json.loads(data, object_pairs_hook=unique_object)
    roster = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(roster, list) or any(
        not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"].strip()
        for entry in roster
    ):
        raise CheckError("Invalid gateway roster format")
    return {entry["id"] for entry in roster}


def check(client, port):
    config = json.loads(client.read_bytes(), object_pairs_hook=unique_object)
    if not isinstance(config, dict):
        raise CheckError("Expected a JSON object for the OpenCode client")
    if config.get("model") != "local-gateway/auto":
        raise CheckError("Expected local-gateway/auto as the default model")
    providers = config.get("providers")
    provider = providers.get("local-gateway") if isinstance(providers, dict) else None
    if not isinstance(provider, dict):
        raise CheckError("Expected a local-gateway provider definition")
    orchestrator_provider = None
    if isinstance(providers, dict) and ORCHESTRATOR_PROVIDER in providers:
        orchestrator_provider = providers[ORCHESTRATOR_PROVIDER]
        if not isinstance(orchestrator_provider, dict):
            raise CheckError("Expected a local-orchestrator provider definition")
    endpoint = f"http://127.0.0.1:{port}/v1"
    if provider.get("settings") != {"baseURL": endpoint, "apiKey": "{env:OPENCODE_GATEWAY_KEY}"}:
        raise CheckError("Check the loopback endpoint and scoped gateway key reference")
    if provider.get("package") != GATEWAY_ADAPTER:
        raise CheckError("Unexpected gateway adapter")
    if orchestrator_provider is not None:
        if orchestrator_provider.get("settings") != {
                "baseURL": endpoint, "apiKey": ORCHESTRATOR_KEY_REF}:
            raise CheckError(
                "Check the loopback endpoint and scoped orchestrator key reference"
            )
        if orchestrator_provider.get("package") != GATEWAY_ADAPTER:
            raise CheckError("Unexpected orchestrator gateway adapter")
        require_orchestrator_permission(config)
        require_worker_models(config)
    try:
        validate_access(config)
    except ValueError:
        raise CheckError("Check provider access and Auto and work model definitions") from None
    required_aliases, orchestrator_aliases = required_model_aliases(
        config, provider, orchestrator_provider
    )
    key = scoped_key(
        "OPENCODE_GATEWAY_KEY", "Set OPENCODE_GATEWAY_KEY to the scoped gateway key"
    )
    orchestrator_key = None
    if orchestrator_provider is not None:
        orchestrator_key = scoped_key(
            "OPENCODE_ORCHESTRATOR_KEY",
            "Set OPENCODE_ORCHESTRATOR_KEY to the scoped orchestrator key",
        )
    roster_ids = fetch_roster(port, key)
    if not {"auto", "work"} <= roster_ids:
        raise CheckError("Gateway roster must expose auto and work")
    if not required_aliases <= roster_ids:
        raise CheckError("Gateway roster must expose each selected client alias")
    if orchestrator_provider is not None:
        lead_roster = fetch_roster(port, orchestrator_key, orchestrator=True)
        if lead_roster != orchestrator_aliases:
            raise CheckError(
                "Orchestrator roster must expose exactly the selected lead model aliases"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--port", type=int, default=4412)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Invalid port")
    try:
        check(args.client, args.port)
    except CheckError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, HTTPException, RecursionError, ValueError):
        print("Cannot read client or local gateway roster. Check configuration and service status.", file=sys.stderr)
        return 1
    print("Configured default local-gateway/auto. Local roster includes auto and work.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
