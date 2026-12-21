"""Generate LiteLLM connector scopes and provision a separate local MCP key."""
import argparse
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid5, NAMESPACE_URL


def configure(gateway, client, connectors):
    if not isinstance(connectors, list):
        raise ValueError("connectors must be an array")
    gateway["general_settings"]["require_key_mcp_access_defined"] = True
    gateway["general_settings"]["agent_access_default_deny"] = True
    servers, grants = {}, {}
    for item in connectors:
        if set(item) != {"name", "url", "tools"}:
            raise ValueError("provide only connector name, URL and approved tools")
        name, url, tools = item["name"], item["url"], item["tools"]
        if not re.fullmatch("[a-z][a-z0-9_]{0,47}", name) or name in servers:
            raise ValueError("invalid or duplicate connector")
        parsed = urlsplit(url)
        local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
        if (not parsed.hostname or parsed.scheme not in (("http", "https") if local else ("https",))
                or "@" in parsed.netloc or parsed.query or parsed.fragment or "\\" in url
                or any(c.isspace() for c in url)):
            raise ValueError("use a credential-free HTTPS or local MCP endpoint")
        if (not isinstance(tools, list) or not tools or len(tools) != len(set(tools))
                or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", t) for t in tools)):
            raise ValueError("an explicit list of distinct tools is required")
        server_id = str(uuid5(NAMESPACE_URL, name + ":" + url))
        servers[name] = {"url": url, "transport": "http", "allow_all_keys": False, "server_id": server_id}
        grants[server_id] = tools
    gateway["mcp_servers"] = servers
    client["mcp"] = {"servers": {}}
    if not servers:
        return None
    client["mcp"]["servers"]["litellm_tools"] = {
        "type": "remote", "url": "http://127.0.0.1:4412/mcp", "oauth": False, "codemode": False,
        "headers": {"Authorization": "Bearer {env:OPENCODE_MCP_KEY}"}}
    client.setdefault("permissions", []).extend([
        {"action": "litellm_tools_*", "resource": "*", "effect": "deny"},
        {"action": "litellm_tools_mcp_tool_search", "resource": "*", "effect": "allow"},
        {"action": "litellm_tools_mcp_tool_call", "resource": "*", "effect": "ask"}])
    return {"allowed_routes": ["/mcp", "/mcp/"], "models": ["no-default-models"],
            "object_permission": {"mcp_servers": list(grants), "mcp_tool_permissions": grants,
                                  "mcp_tool_search_enabled": True}}


def provision(connectors, destination, port=4412):
    payload = configure({"general_settings": {}}, {}, connectors)
    if not payload:
        raise ValueError("no selected connectors")
    master = os.environ["LITELLM_MASTER_KEY"]
    if not master:
        raise ValueError("missing management credential")
    conn = HTTPConnection("127.0.0.1", port, timeout=15)
    with os.fdopen(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        try:
            conn.request("POST", "/key/generate", json.dumps(payload),
                         {"Authorization": "Bearer " + master, "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"LiteLLM rejected MCP scope (HTTP {response.status})")
            key = json.load(response)["key"]
            if not key or key in (master, os.getenv("OPENCODE_GATEWAY_KEY")):
                raise RuntimeError("expected a distinct virtual key")
            stream.write(key + "\n")
        except Exception:
            Path(destination).unlink()
            raise
        finally:
            conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    provision(json.loads(args.profile.read_text())["connectors"], args.destination)
