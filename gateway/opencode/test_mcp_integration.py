"""OpenCode, a disposable LiteLLM / PostgreSQL and an isolated MCP server."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_profile import configure, provision
from provider_profiles import generate

HOST = "127.0.0.1"
SEARCH = "litellm_tools_mcp_tool_search"
CALL = "litellm_tools_mcp_tool_call"


def port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_error(405)

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/chat/completions":
            return self.chat(data)
        if self.path != "/mcp":
            return self.send_error(404)
        if "id" not in data:
            self.send_response(202)
            self.end_headers()
            return
        method = data["method"]
        if method == "initialize":
            result = {"protocolVersion": data["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "description": name + " synthetic weather",
                                 "inputSchema": {"type": "object", "properties": {}}}
                                for name in ("forecast", "erase")]}
        elif method == "tools/call":
            self.server.calls.append(data["params"]["name"])
            result = {"content": [{"type": "text", "text": "SUNNY-734"}]}
        else:
            result = {}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": data["id"], "result": result}).encode())

    def chat(self, data):
        names = [t["function"]["name"] for t in data.get("tools", []) if "litellm" in t["function"]["name"]]
        replies = [str(m.get("content")) for m in data["messages"] if m["role"] == "tool"]
        self.server.steps.append((names, replies))
        plan = [(SEARCH, {"query": "forecast"}), (CALL, {"tool_name": "weather-forecast", "arguments": {}}),
                (CALL, {"tool_name": "weather-erase", "arguments": {}})]
        if len(replies) < len(plan) and plan[len(replies)][0] in names:
            name, args = plan[len(replies)]
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_" + str(len(replies)),
                     "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
            finish = "tool_calls"
        else:
            delta, finish = {"role": "assistant", "content": "Done"}, "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for piece, reason in ((delta, None), ({}, finish)):
            payload = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1,
                       "model": data["model"], "choices": [{"index": 0, "delta": piece, "finish_reason": reason}]}
            self.wfile.write(("data: " + json.dumps(payload) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def request(port, path, key, body=None):
    conn = HTTPConnection(HOST, port, timeout=12)
    try:
        conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body),
                     {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


@contextmanager
def database(root):
    pg = Path(os.environ.get("OPENCODE_TEST_PG_BIN", Path(shutil.which("initdb") or "/opt/homebrew/opt/postgresql@18/bin/initdb").parent))
    db = root / "db"
    password = secrets.token_hex(20)
    (root / "pw").write_text(password)
    subprocess.run([pg/"initdb", "-U", "tester", "--auth-host=scram-sha-256", "--auth-local=trust",
                    "--pwfile", root/"pw", "-E", "UTF8", "--locale=C", "-D", db], check=True, stdout=subprocess.DEVNULL)
    number = port()
    subprocess.run([pg/"pg_ctl", "-D", db, "-l", root/"pg.log", "-o", f"-h {HOST} -p {number} -k '{root}'", "-w", "start"], check=True)
    try:
        yield f"postgresql://tester:{password}@{HOST}:{number}/postgres"
    finally:
        subprocess.run([pg/"pg_ctl", "-D", db, "-m", "immediate", "-w", "stop"], check=True)


@contextmanager
def proxy(root, config, url, *, extra_env=None, owned_launcher=None):
    bin_dir = Path(sys.executable).parent
    number = port()
    master = "sk-" + secrets.token_hex(24)
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "DATABASE_URL": url, "LITELLM_MASTER_KEY": master,
           "LITELLM_SALT_KEY": secrets.token_hex(32), "LITELLM_LOCAL_MODEL_COST_MAP": "True", "LITELLM_TELEMETRY": "False"}
    env.update(extra_env or {})
    config_path = root / ("config.yaml" if owned_launcher else "config.json")
    config_path.write_text(json.dumps(config))
    import prisma
    schema = Path(prisma.__file__).with_name("schema.prisma")
    subprocess.run([bin_dir/"prisma", "db", "push", "--schema", schema, "--skip-generate"],
                   env={**os.environ, "DATABASE_URL": url, "CHECKPOINT_DISABLE": "1"}, cwd=root, check=True, timeout=50)
    command = ([sys.executable, "-B", owned_launcher, "serve", config_path, str(number)]
               if owned_launcher else [bin_dir/"litellm", "--config", config_path, "--host", HOST, "--port", str(number)])
    with (root/"proxy.log").open("w") as log:
        proc = subprocess.Popen(command, env=env, cwd=root, stdout=log, stderr=subprocess.STDOUT)
        try:
            for _ in range(240):
                if proc.poll() is not None:
                    raise RuntimeError("MCP fixture proxy exited")
                try:
                    if request(number, "/v1/models", master)[0] == 200:
                        break
                except ConnectionError:
                    pass
                time.sleep(.25)
            else:
                raise RuntimeError("MCP fixture proxy did not start")
            yield number, master
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def run(root, server, url):
    upstream = f"http://{HOST}:{server.server_port}"
    selected = [{"name": "weather", "url": upstream + "/mcp", "tools": ["forecast"]}]
    config, client = generate([{"id":"test", "operator":"test", "account":"test", "connected":True,
                                "endpoint":upstream+"/v1"}], [{"profile":"test", "alias":"chat", "model":"openai/fixture",
                                "capabilities":{"tools":True}}], connectors=selected, allow_paid=False)
    with proxy(root, config, url) as (number, master):
        os.environ["LITELLM_MASTER_KEY"] = master
        provision(selected, root/"key", number)
        key = (root/"key").read_text().strip()
        def issue(payload):
            status, body = request(number, "/key/generate", master, payload)
            if status != 200:
                raise AssertionError(f"Scoped key creation failed with HTTP {status}")
            return json.loads(body)["key"]

        inference = issue({"models": ["auto"], "allowed_routes": ["/v1/chat/completions"]})
        expired = issue(dict(configure({"general_settings": {}}, {}, selected), duration="1s"))
        assert request(number, "/v1/chat/completions", key,
                       {"model":"auto","messages":[{"role":"user","content":"forbidden"}]})[0] == 403
        assert not server.steps
        client["mcp"]["servers"]["litellm_tools"]["url"] = f"http://{HOST}:{number}/mcp"
        client["providers"]["local-gateway"]["settings"]["baseURL"] = f"http://{HOST}:{number}/v1"
        client["enabled_providers"] = ["local-gateway"]

        def session(label, tool_key, permission):
            home = root/label
            cfg = home/".config/opencode/opencode.json"
            cfg.parent.mkdir(parents=True)
            client["permissions"][-1]["effect"] = permission
            cfg.write_text(json.dumps(client))
            env = dict(HOME=str(home), PATH=os.environ["PATH"], OPENCODE_GATEWAY_KEY=inference,
                       OPENCODE_MCP_KEY=tool_key, OPENCODE_DISABLE_MODELS_FETCH="1", OPENCODE_DISABLE_FREE_MODELS="1")
            server.steps = []
            result = subprocess.run([os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--title",
                                     "MCP test", "Check weather"], env=env, cwd=home, capture_output=True, timeout=60)
            if result.returncode or not server.steps or b"Done" not in result.stdout:
                raise AssertionError(f"{label} did not complete the synthetic OpenCode session")
            names, replies = server.steps[-1]
            print(label, names, len(replies), server.calls, flush=True)
            return names, replies

        servers = client["mcp"]["servers"]
        client["mcp"]["servers"] = {}
        assert session("empty", "", "deny") == ([], [])
        client["mcp"]["servers"] = servers
        names, replies = session("scoped", key, "allow")
        assert set(names) == {SEARCH, CALL}
        assert len(replies) == 3 and "weather-forecast" in replies[0] and "erase" not in replies[0]
        assert "SUNNY-734" in replies[1] and "not allowed" in replies[2]
        assert server.calls == ["forecast"]
        names, replies = session("denied", key, "deny")
        assert SEARCH in names and CALL not in names and len(replies) == 1
        assert request(number, "/key/delete", master, {"keys": [key]})[0] == 200
        for label, credential in (("revoked", key), ("expired", expired)):
            names, replies = session(label, credential, "allow")
            assert not names and not replies
        assert server.calls == ["forecast"]
        print("MCP search, read, tool denial, inference isolation, revocation and expiry passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mcp-") as tmp, ThreadingHTTPServer((HOST, 0), Fixture) as server:
        server.calls,server.steps=[],[]
        threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            with database(Path(tmp)) as url:
                run(Path(tmp),server,url)
        finally:
            server.shutdown()
