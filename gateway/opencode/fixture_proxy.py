"""Run a disposable LiteLLM proxy for the generated loopback provider profile."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from provider_profiles import generate


def generate_inputs(upstream_url: str, upstream_key: str, *, recovery_key=None,
                    assignment_routing=False, effort_routing=False):
    url = urlparse(upstream_url)
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port or url.path != "/v1"
            or url.username or url.password or url.query or url.fragment):
        raise ValueError("Expected only the isolated loopback fixture upstream")
    classifier_url = upstream_url.removesuffix("/v1")
    profile = {
        "profiles": [
            {"id": "fixture", "operator": "fixture", "account": "fixture", "connected": True,
             "endpoint": upstream_url, "api_key_env": "FIXTURE_UPSTREAM_KEY"},
            {"id": "backup", "operator": "fixture", "account": "backup", "connected": True,
             "endpoint": upstream_url, "api_key_env": "FIXTURE_BACKUP_KEY"},
            {"id": "local", "operator": "local", "account": "local", "connected": True,
             "endpoint": classifier_url},
        ],
        "routes": [
            {"profile": "fixture", "alias": "light", "model": "openai/fixture-light", "capabilities": {"limit": {"context": 1000000, "output": 65536}, "efforts": ["low", "high"]},
             "fallbacks": ["deep"] if recovery_key else []},
            {"profile": "backup" if recovery_key else "fixture", "alias": "deep", "model": "openai/fixture-deep", "capabilities": {"limit": {"context": 1000000, "output": 65536}, "efforts": ["low", "medium", "high"]}},
            {"profile": "local", "alias": "decider", "model": "strands_decider/strands-decider:2b-nvfp4"},
        ],
        "routing": {
            "assignment_routing": assignment_routing, "effort_routing": effort_routing,
            "classifier": "decider", "default": "light",
            "tiers": {"SIMPLE": ["light"], "MEDIUM": ["light"], "COMPLEX": ["deep"], "REASONING": ["deep"]},
        },
    }
    environ = {"FIXTURE_UPSTREAM_KEY": upstream_key, "FIXTURE_BACKUP_KEY": recovery_key}
    return profile, environ


@contextmanager
def proxy(root: Path, upstream_url: str, upstream_key: str, *, recovery_key=None, assignment_routing=False, effort_routing=False):
    profile, environ = generate_inputs(
        upstream_url, upstream_key, recovery_key=recovery_key,
        assignment_routing=assignment_routing, effort_routing=effort_routing,
    )
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "home").mkdir(exist_ok=True)
    classifier_url = upstream_url.removesuffix("/v1")
    config, client_config = generate(
        profile["profiles"], profile["routes"], environ=environ,
        allow_paid=False, recovery=bool(recovery_key), routing=profile["routing"],
    )
    if config["router_settings"].get("model_group_alias", {}).get("work") != "auto":
        raise ValueError("Legacy work must resolve to the canonical auto route")
    if sum(row["model_name"] == "auto" for row in config["model_list"]) != 1 or any(
            row["model_name"] == "work" for row in config["model_list"]):
        raise ValueError("Expected exactly one auto deployment and no work deployment")
    config["general_settings"].pop("database_url", None)
    for route in config["model_list"]:
        params = route["litellm_params"]
        if route["model_name"] in ("auto", "work"):
            if params["model"] != "auto_router/complexity_router":
                raise ValueError("Static alias cannot verify complexity routing")
        elif params["api_base"] not in (classifier_url, upstream_url):
            raise ValueError("Generated profile contains a non-fixture upstream")
    if recovery_key:
        # Keep native cooldowns enabled but shorten the wait between CLI sessions.
        config["router_settings"]["cooldown_time"] = 1
    (root / "opencode.json").write_text(json.dumps(client_config))
    path = root / ("profile-litellm.json" if recovery_key else "proxy.json")
    path.write_text(json.dumps(config))
    with serve_proxy(root, path, upstream_key, recovery_key, assignment_routing=assignment_routing,
                     effort_routing=effort_routing) as gateway:
        yield gateway


@contextmanager
def serve_proxy(root, path, upstream_key, recovery_key=None, *, assignment_routing=False, effort_routing=False):
    """Serve a generated loopback fixture, isolated from ambient credentials."""
    token = "sk-" + secrets.token_hex(24)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}/v1"
    executable = Path(sys.executable).with_name("litellm")
    if not executable.is_file():
        executable = Path.home() / ".config/rex/gateway/runtime/litellm-venv/bin/litellm"
    settings = {"PATH": os.environ["PATH"], "HOME": str(root / "home"),
                "LITELLM_LOCAL_MODEL_COST_MAP": "True", "LITELLM_MASTER_KEY": token,
                "FIXTURE_UPSTREAM_KEY": upstream_key, "LITELLM_TELEMETRY": "False"}
    if recovery_key or assignment_routing or effort_routing:
        settings["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    if recovery_key:
        settings["STACK_RECOVERY_DIR"] = str(root)
        settings["FIXTURE_BACKUP_KEY"] = recovery_key
    with (root / "proxy.log").open("w") as log:
        process = subprocess.Popen([executable, "--config", path, "--host", "127.0.0.1", "--port", str(port)],
                                   env=settings, cwd=root, stdout=log, stderr=subprocess.STDOUT)
        try:
            client = build_opener(ProxyHandler({}))
            deadline = time.monotonic() + 50
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with client.open(Request(endpoint + "/models", headers={"Authorization": "Bearer " + token}),
                                     timeout=2) as response:
                        if {"auto", "work"} <= {row["id"] for row in json.load(response)["data"]}:
                            break
                except (URLError, TimeoutError):
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError(f"Temporary LiteLLM failed to expose work (exit={process.poll()})")
            try:
                client.open(Request(endpoint + "/models", headers={"Authorization": "Bearer invalid"}), timeout=3)
            except HTTPError as error:
                if error.code not in (401, 403):
                    raise
            else:
                raise AssertionError("LiteLLM accepted an invalid fixture key")
            print("LiteLLM proxy ready: canonical auto and legacy work alias, invalid key rejected", flush=True)
            yield endpoint, token
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
