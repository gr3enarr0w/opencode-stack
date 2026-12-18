"""Explicit hosted OpenCode mini smoke test through the configured gateway."""

import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
from urllib.parse import urlsplit

from http.client import HTTPConnection, HTTPException
from http.server import HTTPServer
from threading import Thread

if __package__:
    from .test_cli_ux import terminal
    from .hosted_probe import OneShotGateway
else:
    from test_cli_ux import terminal
    from hosted_probe import OneShotGateway


def main():
    names = ("OPENCODE_TEST_GATEWAY", "OPENCODE_TEST_MODEL", "OPENCODE_TEST_KEY", "OPENCODE_TEST_BINARY")
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise SystemExit("Missing required environment variables: " + ", ".join(missing))
    endpoint, model, key, binary = (os.environ[name] for name in names)
    url = urlsplit(endpoint)
    if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1")
            or url.username or url.password or url.query or url.fragment):
        raise SystemExit("OPENCODE_TEST_GATEWAY must be a local HTTP gateway URL without credentials")
    if not Path(binary).is_absolute():
        raise SystemExit("OPENCODE_TEST_BINARY must be an absolute path")
    try:
        connection = HTTPConnection(url.hostname, url.port, timeout=5)
        try:
            connection.request("GET", url.path.rstrip("/") + "/models", headers={"Authorization": "Bearer " + key})
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("model list rejected")
            aliases = {entry["id"] for entry in json.load(response)["data"]}
        finally:
            connection.close()
    except (HTTPException, OSError, KeyError, TypeError, ValueError):
        raise SystemExit("Could not read the scoped LiteLLM model list") from None
    if model not in aliases:
        raise SystemExit("Selected model is unavailable to this gateway key")
    with tempfile.TemporaryDirectory(prefix="opencode-live-mini-") as tmp, HTTPServer(("127.0.0.1", 0), OneShotGateway) as gate:
        root = Path(tmp)
        for name in ("home", "config/opencode", "project", "data", "cache", "state"):
            (root / name).mkdir(parents=True)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root / "home"),
               "TERM": "xterm-256color", "LANG": "en_US.UTF-8", "OPENCODE_GATEWAY_KEY": secrets.token_urlsafe(24),
               "OPENCODE_DISABLE_FREE_MODELS": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1"}
        for name in ("config", "data", "cache", "state"):
            env[f"XDG_{name.upper()}_HOME"] = str(root / name)
        config = {"model": f"local-gateway/{model}", "enabled_providers": ["local-gateway"],
                  "providers": {"local-gateway": {"name": "Local Gateway", "env": ["OPENCODE_GATEWAY_KEY"],
                    "package": "@opencode/ai/providers/openai-compatible",
                    "settings": {"baseURL": f"http://127.0.0.1:{gate.server_port}/v1", "apiKey": "{env:OPENCODE_GATEWAY_KEY}"},
                    "models": {model: {"name": model, "limit": {"context": 65536, "input": 57344, "output": 256},
                                       "capabilities": {"tools": False, "input": ["text"], "output": ["text"]}}}}},
                  "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
                  "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                               {"action": "provider.use", "resource": "local-gateway", "effect": "allow"}]}
        path = root / "config/opencode/opencode.json"
        path.write_text(json.dumps(config))
        env["OPENCODE_CONFIG"] = str(path)
        left, right = secrets.token_hex(4), secrets.token_hex(4)
        prompt = f"Join these two strings with no separator and reply with only the result: {left} {right}"
        gate.token, gate.key, gate.url, gate.model = env["OPENCODE_GATEWAY_KEY"], key, url, model
        gate.marker = gate.mini_prompt = prompt
        gate.posts, gate.completed = 0, False
        Thread(target=gate.serve_forever, daemon=True).start()
        try:
            terminal([binary, "mini", "--standalone", "--model", config["model"]],
                     root, env, [], turns=[(prompt, left + right)], display_model=model)
        except (OSError, AssertionError):
            # Terminal diagnostics can include provider output; never expose credentials.
            print("Hosted mini turn failed; inspect gateway and model configuration.", file=sys.stderr)
            raise SystemExit(1) from None
        finally:
            gate.shutdown()
        if gate.posts != 1 or not gate.completed:
            raise SystemExit("Hosted mini did not complete exactly one gateway request")
        print("PASS: hosted mini returned the expected visible response through the configured gateway", model)


if __name__ == "__main__":
    main()
