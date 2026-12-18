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


@contextmanager
def proxy(root: Path, upstream_url: str, upstream_key: str):
    root = Path(root)
    url = urlparse(upstream_url)
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port or url.path != "/v1"
            or url.username or url.password or url.query or url.fragment):
        raise ValueError("Expected only the isolated loopback fixture upstream")
    root.mkdir(parents=True, exist_ok=True)
    (root / "home").mkdir(exist_ok=True)
    config, client_config = generate(
        [{"id": "fixture", "operator": "fixture", "account": "fixture", "connected": True,
          "endpoint": upstream_url, "api_key_env": "FIXTURE_UPSTREAM_KEY"}],
        [{"profile": "fixture", "alias": "work", "model": "openai/fixture"}],
        environ={"FIXTURE_UPSTREAM_KEY": upstream_key}, allow_paid=False,
    )
    config["general_settings"].pop("database_url", None)
    if any(route["litellm_params"]["api_base"] != upstream_url for route in config["model_list"]):
        raise ValueError("Generated profile contains a non-fixture upstream")
    (root / "opencode.json").write_text(json.dumps(client_config))
    path = root / "proxy.json"
    path.write_text(json.dumps(config))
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
                        if "work" in {row["id"] for row in json.load(response)["data"]}:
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
            print("LiteLLM proxy ready: generated work alias, invalid key rejected", flush=True)
            yield endpoint, token
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
