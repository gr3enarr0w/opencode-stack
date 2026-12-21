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
    endpoint = f"http://127.0.0.1:{port}/v1"
    if provider.get("settings") != {"baseURL": endpoint, "apiKey": "{env:OPENCODE_GATEWAY_KEY}"}:
        raise CheckError("Check the loopback endpoint and scoped gateway key reference")
    if provider.get("package") != "@opencode/ai/providers/openai-compatible":
        raise CheckError("Unexpected gateway adapter")
    try:
        validate_access(config)
    except ValueError:
        raise CheckError("Check provider access and Auto and work model definitions") from None
    key = os.environ.get("OPENCODE_GATEWAY_KEY", "")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise CheckError("Set OPENCODE_GATEWAY_KEY to the scoped gateway key")
    # Never follow redirects, read proxy settings or derive a destination from client data.
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", "/v1/models", headers={"Authorization": "Bearer " + key})
        response = connection.getresponse()
        if response.status != 200:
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
    if not {"auto", "work"} <= {entry["id"] for entry in roster}:
        raise CheckError("Gateway roster must expose auto and work")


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
