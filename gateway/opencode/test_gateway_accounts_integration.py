"""Verify generated account routes through a disposable LiteLLM and native OpenCode.

Every upstream, vault and client is an isolated loopback fixture with synthetic
canaries. The test starts no deployed service, sends no hosted request and does
not read a real Keychain or vault.
"""
import argparse
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
from urllib.parse import parse_qs, unquote, urlsplit

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
sys.path.insert(0, str(GATEWAY))

from gateway_accounts import (  # noqa: E402
    InfisicalReader, InfisicalResolver, SecretScopeDenied, prepare,
)
from test_gateway_accounts import catalog_fixture, plan_fixture  # noqa: E402
from test_mcp_integration import HOST, database, proxy, request  # noqa: E402

NOW = "2026-02-01T12:00:00Z"


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        server.vault_urls.append(self.path)
        parsed = urlsplit(self.path)
        if not parsed.path.startswith("/api/v3/secrets/raw/"):
            return self.send_error(404)
        if self.headers.get("Authorization") != "Bearer " + server.admin_token:
            return self.send_error(401)
        query = parse_qs(parsed.query)
        if (
            query.get("workspaceId") != ["fixture-project"]
            or query.get("environment") != ["staging"]
        ):
            return self.send_error(400)
        field = unquote(parsed.path.rsplit("/", 1)[-1])
        path = query.get("secretPath", [""])[0].lstrip("/")
        server.vault_calls.append((path, field))
        item = server.vault.get((path, field))
        if item is None:
            return self.send_error(404)
        if item.get("state") == "revoked":
            return self.send_error(410)
        if item.get("state") == "outage":
            return self.send_error(503)
        return self.send_json(200, {
            "secret": {
                "secretKey": field,
                "secretValue": item["value"],
                "version": item["version"],
            },
        })

    def send_json(self, status, value):
        body = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        server = self.server
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length)
        parsed = urlsplit(self.path)
        data = json.loads(raw.decode("utf-8"))
        if parsed.path == "/v1/systemone":
            server.classifier_calls += 1
            criteria = data.get("questions", {}).get("tier", {}).get("criteria", {})
            choice = "SIMPLE"
            answer = {
                "type": "choice",
                "choice": choice,
                "confidence": 1.0,
                "probabilities": {
                    name: float(name == choice) for name in criteria
                },
            }
            return self.send_json(200, {"answers": {"tier": answer}})
        if parsed.path == "/api/v1/chat/completions":
            auth = self.headers.get("Authorization", "")
            name = next((
                account for account, secret in server.api_secrets.items()
                if auth == "Bearer " + secret
            ), None)
            if name is None:
                server.rejected_api += 1
                return self.send_error(401)
            return self.provider_chat(name, raw, data)
        if parsed.path in (
            "/local/v1/chat/completions", "/subscription/v1/chat/completions",
        ):
            if self.headers.get("Authorization") != "Bearer local-no-auth":
                return self.send_error(401)
            name = parsed.path.split("/", 2)[1]
            return self.provider_chat(name, raw, data)
        return self.send_error(404)

    def provider_chat(self, name, raw, data):
        server = self.server
        text = raw.decode("utf-8", "replace")
        if any(secret and secret in text for secret in server.forbidden):
            server.provider_leaks.append(name)
        for header, value in self.headers.items():
            if header.lower() == "authorization":
                continue
            if any(secret and secret in str(value) for secret in server.forbidden):
                server.provider_leaks.append(name)
        server.provider_calls.append({
            "name": name, "path": self.path, "model": data.get("model"),
        })
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, finish in (
            ({"role": "assistant", "content": "Done-" + name}, None),
            ({}, "stop"),
        ):
            chunk = {
                "id": "chatcmpl-accounts-" + name,
                "object": "chat.completion.chunk",
                "created": 1,
                "model": data.get("model", "fixture"),
                "choices": [{
                    "index": 0, "delta": delta, "finish_reason": finish,
                }],
            }
            self.wfile.write(
                ("data: " + json.dumps(chunk) + "\n\n").encode("utf-8")
            )
        self.wfile.write(b"data: [DONE]\n\n")


def fixtures(port):
    base = f"http://{HOST}:{port}"
    plan = plan_fixture()
    plan["services"]["classification"]["endpoint"] = base + "/v1/systemone"
    for provider in plan["providers"]:
        if provider["id"] == "local-ollama":
            provider["endpoint"] = base + "/local/v1"
        elif provider["id"] == "local-api":
            provider["endpoint"] = base + "/api/v1"
    catalog = catalog_fixture()
    catalog["secrets"] = {
        "backend": "infisical",
        "admin_token_ref": "env:INFISICAL_ADMIN_TOKEN",
    }
    catalog["accounts"][0]["credentials"] = [
        {"provider": "local-api", "ref": "infisical:providers/personal#key"}
    ]
    catalog["accounts"][0]["native_sign_in"]["refresh_token_ref"] = (
        "env:CLAUDE_REFRESH_TOKEN"
    )
    catalog["accounts"][1]["credentials"] = [
        {"provider": "local-api", "ref": "infisical:providers/restricted#key"}
    ]
    for route in catalog["routes"]:
        if route["alias"] == "subscription-claude":
            route["endpoint"] = base + "/subscription/v1"
            route["model"] = "openai/local-subscription"
    catalog["clients"][0]["models"] = [
        "auto", "lead-chat", "adviser-chat", "api-chat", "restricted-api",
    ]
    catalog["clients"][1]["models"] = ["auto", "local-free", "api-chat"]
    return plan, catalog


def provider_environment(config, result, vault):
    routes = {route["alias"]: route for route in result["routes"]}
    environment = {}
    for row in config["model_list"]:
        alias = row["model_name"]
        api_key = row["litellm_params"].get("api_key")
        if not isinstance(api_key, str) or not api_key.startswith("os.environ/"):
            continue
        route = routes.get(alias)
        if route is None:
            continue
        ref = route["credential"].get("ref")
        if not isinstance(ref, str) or not ref.startswith("infisical:"):
            continue
        path, field = ref[len("infisical:"):].split("#", 1)
        item = vault[(path, field)]
        if not isinstance(item, dict) or "value" not in item:
            raise AssertionError("expected a resolved provider credential")
        name = api_key.split("/", 1)[1]
        if name in environment and environment[name] != item["value"]:
            raise AssertionError("conflicting gateway credential binding")
        environment[name] = item["value"]
    return environment


def tree_text(root):
    chunks = []
    for path in root.rglob("*"):
        if path.is_file():
            try:
                chunks.append(path.read_bytes().decode("utf-8", "replace"))
            except OSError:
                pass
    return "\n".join(chunks)


def redact(text, secret_values):
    for value in secret_values:
        if value:
            text = text.replace(value, "***")
    return text


def run(root, server, url, binary):
    workdir = root / "work"
    workdir.mkdir()
    admin_token = "fixture-accounts-vault-admin-" + secrets.token_hex(12)
    refresh_token = "fixture-accounts-refresh-" + secrets.token_hex(12)
    original_secret = "fixture-accounts-personal-old-" + secrets.token_hex(16)
    rotated_secret = "fixture-accounts-personal-new-" + secrets.token_hex(16)
    restricted_secret = "fixture-accounts-restricted-" + secrets.token_hex(16)
    server.admin_token = admin_token
    server.api_secrets = {
        "personal": original_secret,
        "restricted": restricted_secret,
    }
    server.vault = {
        ("providers/personal", "key"): {
            "value": original_secret, "version": 1,
        },
        ("providers/restricted", "key"): {
            "value": restricted_secret, "version": 4,
        },
    }
    server.vault_calls = []
    server.vault_urls = []
    server.provider_calls = []
    server.provider_leaks = []
    server.rejected_api = 0
    server.classifier_calls = 0
    server.forbidden = [
        admin_token, refresh_token, original_secret, rotated_secret,
        restricted_secret,
    ]
    environ = {
        "INFISICAL_ADMIN_TOKEN": admin_token,
        "CLAUDE_REFRESH_TOKEN": refresh_token,
    }
    plan, catalog = fixtures(server.server_port)
    reader = InfisicalReader(
        base_url=f"http://{HOST}:{server.server_port}",
        project_id="fixture-project", environment="staging",
        admin_token_ref="env:INFISICAL_ADMIN_TOKEN", environ=environ, timeout=5,
    )
    resolver = InfisicalResolver(reader)

    def build(current_catalog=catalog):
        return prepare(
            plan, current_catalog, workdir, resolver=resolver, now=NOW,
        )

    secret_values = [
        admin_token, refresh_token, original_secret, rotated_secret,
        restricted_secret,
    ]
    result = build()
    routes = {route["alias"]: route for route in result["routes"]}
    if routes["api-chat"]["credential"]["revision"] != 1:
        raise AssertionError("initial scoped resolution did not report revision 1")
    if routes["restricted-api"]["credential"]["revision"] != 4:
        raise AssertionError("second account did not resolve independently")
    config = result["gateway"]
    if sum(row["model_name"] == "auto" for row in config["model_list"]) != 1:
        raise AssertionError("generated gateway must contain one Auto configuration")
    if config["router_settings"].get("model_group_alias", {}).get("work") != "auto":
        raise AssertionError("legacy work must resolve to the single Auto route")
    serialized = json.dumps(result, sort_keys=True)
    for value in secret_values:
        if value in serialized:
            raise AssertionError("secret value appeared in prepared result or profiles")

    # Rotation is resolved fresh by the consuming gateway reader.
    server.vault[("providers/personal", "key")] = {
        "value": rotated_secret, "version": 2,
    }
    server.api_secrets["personal"] = rotated_secret
    rotated = build()
    rotated_routes = {route["alias"]: route for route in rotated["routes"]}
    if rotated_routes["api-chat"]["credential"]["revision"] != 2:
        raise AssertionError("rotation did not update the resolved revision")
    rotated_text = json.dumps(rotated, sort_keys=True)
    for value in secret_values:
        if value in rotated_text:
            raise AssertionError("rotated secret value appeared in prepared result")

    config = rotated["gateway"]
    provider_env = provider_environment(
        config, rotated, server.vault,
    )
    if sorted(provider_env.values()) != sorted([
        rotated_secret, restricted_secret,
    ]):
        raise AssertionError("gateway did not receive both account credentials")
    proxy_root = workdir / "proxy"
    proxy_root.mkdir()
    with proxy(
        proxy_root, config, url,
        extra_env={**provider_env, "PYTHONPATH": str(GATEWAY)},
    ) as (port, master):
        server.forbidden.extend([master])

        def issue(models):
            status, body = request(port, "/key/generate", master, {
                "models": models,
                "allowed_routes": ["/v1/chat/completions", "/v1/models"],
            })
            if status != 200:
                raise AssertionError(f"scoped key creation returned HTTP {status}")
            return json.loads(body)["key"]

        lead_models = rotated["grants"]["lead"]["models"]
        worker_models = rotated["grants"]["worker"]["models"]
        lead_key = issue(lead_models)
        worker_key = issue(worker_models)
        server.forbidden.extend([lead_key, worker_key])

        def roster(key):
            status, body = request(port, "/v1/models", key)
            if status != 200:
                raise AssertionError(f"scoped roster returned HTTP {status}")
            return {
                row.get("id") for row in json.loads(body).get("data", [])
                if isinstance(row, dict)
            }

        lead_ids = roster(lead_key)
        worker_ids = roster(worker_key)
        if not set(lead_models) <= lead_ids or "auto" not in lead_ids:
            raise AssertionError("lead key does not discover its granted routes")
        if not set(worker_models) <= worker_ids or "auto" not in worker_ids:
            raise AssertionError("worker key does not discover its granted routes")
        if {"lead-chat", "adviser-chat", "restricted-api"} & worker_ids:
            raise AssertionError("worker roster exposed ungranted models")
        if {"local-free", "subscription-claude"} & lead_ids:
            raise AssertionError("lead roster exposed ungranted models")

        def chat(key, model):
            status, body = request(port, "/v1/chat/completions", key, {
                "model": model,
                "stream": True,
                "messages": [{"role": "user", "content": "Reply with plain text"}],
            })
            if any(value.encode() in body for value in secret_values):
                raise AssertionError("gateway response exposed a secret value")
            return status, body

        status, body = chat(lead_key, "api-chat")
        if status != 200 or b"Done-personal" not in body:
            raise AssertionError("personal API route did not use its scoped credential")
        status, body = chat(lead_key, "restricted-api")
        if status != 200 or b"Done-restricted" not in body:
            raise AssertionError("restricted API route did not use its scoped credential")
        if [call["model"] for call in server.provider_calls] != [
            "local-api", "restricted-api",
        ]:
            raise AssertionError("upstream accounts received unexpected raw model IDs")
        if [call["name"] for call in server.provider_calls] != [
            "personal", "restricted",
        ]:
            raise AssertionError("requests used the wrong account credentials")

        provider_calls = len(server.provider_calls)
        for model in ("lead-chat", "adviser-chat", "restricted-api"):
            status, _body = chat(worker_key, model)
            if status not in (401, 403):
                raise AssertionError("worker gateway key accessed an ungranted model")
        if len(server.provider_calls) != provider_calls:
            raise AssertionError("denied worker request reached an upstream provider")

        session = root / "client"
        for name in ("home", "config/opencode", "data", "state", "cache", "project"):
            (session / name).mkdir(parents=True)
        profile = copy.deepcopy(rotated["clients"]["worker"])
        profile["providers"]["local-gateway"]["settings"]["baseURL"] = (
            f"http://{HOST}:{port}/v1"
        )
        profile["enabled_providers"] = ["local-gateway"]
        config_path = session / "config/opencode/opencode.json"
        config_path.write_text(json.dumps(profile), encoding="utf-8")
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(session / "home"),
            "TERM": "xterm-256color",
            "LANG": "en_US.UTF-8",
            "OPENCODE_WORKER_GATEWAY_KEY": worker_key,
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "XDG_CONFIG_HOME": str(session / "config"),
            "XDG_DATA_HOME": str(session / "data"),
            "XDG_STATE_HOME": str(session / "state"),
            "XDG_CACHE_HOME": str(session / "cache"),
        }
        before = len(server.provider_calls)
        completed = subprocess.run(
            [
                str(binary), "run", "--standalone", "--title", "Gateway accounts",
                "Reply with plain text",
            ],
            cwd=session / "project", env=env, capture_output=True, text=True,
            timeout=70, stdin=subprocess.DEVNULL,
        )
        calls = server.provider_calls[before:]
        expected = {"local": "local-chat", "personal": "local-api"}
        if len(calls) != 1 or calls[0]["name"] not in expected:
            raise AssertionError("worker did not use exactly one permitted account")
        account = calls[0]["name"]
        if calls[0]["model"] != expected[account]:
            raise AssertionError("worker sent the wrong provider model ID")
        if completed.returncode != 0 or "Done-" + account not in completed.stdout + completed.stderr:
            raise AssertionError(
                "OpenCode worker profile did not complete through its permitted route: "
                f"exit={completed.returncode}, upstream calls={len(server.provider_calls)-before}"
            )
        client_text = tree_text(session)
        for value in secret_values + [master, lead_key]:
            if value in client_text or value in completed.stdout or value in completed.stderr:
                raise AssertionError("client profile, response or logs exposed a secret")
        worker_profile = copy.deepcopy(rotated["clients"]["worker"])
        worker_profile["providers"]["local-gateway"]["settings"]["baseURL"] = f"http://{HOST}:{port}/v1"
        worker_profile["enabled_providers"] = ["local-gateway"]
        if profile != worker_profile:
            raise AssertionError("client profile differs from generated worker profile")
        if not set(worker_models) <= set(profile["providers"]["local-gateway"]["models"]):
            raise AssertionError("generated worker profile omitted a permitted route")
        if server.provider_leaks or server.rejected_api:
            raise AssertionError("provider saw a leaked or unauthorized credential")
        count = len(server.provider_calls)
        for state, reason in (("revoked", "credential_revoked"), ("outage", "vault_outage")):
            server.vault[("providers/personal", "key")] = {"state": state}
            degraded = build()
            rows = {route["alias"]: route for route in degraded["routes"]}
            assert rows["api-chat"]["status"] == "unavailable"
            assert reason in rows["api-chat"]["reasons"]
            assert "api-chat" not in degraded["grants"]["worker"]["models"]
            assert rows["local-free"]["status"] == "available"
            assert rows["restricted-api"]["status"] == "available"
            assert len(server.provider_calls) == count
            assert not any(v in json.dumps(degraded) for v in secret_values)
        if any(value in tree_text(session) for value in secret_values):
            raise AssertionError("client state leaked secrets after account failures")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        default=os.environ.get("OPENCODE_TEST_BINARY", ""),
    )
    args = parser.parse_args()
    if not args.binary:
        parser.error("Supply --binary or set OPENCODE_TEST_BINARY")
    binary = Path(args.binary).expanduser().resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error("OPENCODE_TEST_BINARY must be an executable native OpenCode binary")
    with tempfile.TemporaryDirectory(prefix="gateway-accounts-") as tmp, \
            ThreadingHTTPServer((HOST, 0), Fixture) as server:
        root = Path(tmp)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with database(root) as url:
                run(root, server, url, binary)
        finally:
            server.shutdown()
            server.server_close()
    print(
        "Generated gateway accounts served scoped rosters, resolved account "
        "credentials at the gateway, rejected revoked/out-of-scope access and "
        "kept provider, vault and refresh secrets out of client surfaces",
        flush=True,
    )


if __name__ == "__main__":
    main()
