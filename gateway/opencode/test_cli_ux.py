"""Live OpenCode CLI smoke test with a disposable terminal and loopback provider."""

import argparse
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

HERE = Path(__file__).resolve().parent
MANAGED = Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode"
ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\].*?(?:\x07|\x1b\\)", re.S)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        users = [json.dumps(m["content"]) for m in data["messages"] if m["role"] == "user"]
        prompt = users[-1] if users else ""
        answer = "Fixture title"
        for marker, reply in (("alpha-check", "ORCHID731"), ("beta-check", "COBALT852")):
            if marker in prompt:
                answer = reply
                self.server.calls.append((data["model"], reply, "alpha-check" in " ".join(users),
                                          self.headers.get("Authorization") == "Bearer ux-fixture"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, finish in (({"role": "assistant", "content": answer}, None), ({}, "stop")):
            chunk = {"id": "chatcmpl-ux", "object": "chat.completion.chunk", "model": data["model"],
                     "created": 1, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def terminal(command, root, env):
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 36, 120, 0, 0))
        child = subprocess.Popen(command, cwd=root / "project", env=env,
                                 stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    finally:
        os.close(slave)

    def expect(marker):
        raw = bytearray()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.2)[0]:
                if child.poll() is not None:
                    break
                continue
            chunk = os.read(master, 65536)
            if not chunk:
                break
            if b"\x1b[6n" in chunk:
                os.write(master, b"\x1b[1;1R")
            raw.extend(chunk)
            if marker in ANSI.sub(b"", raw):
                return
        raise AssertionError(f"Missing {marker!r} in terminal: {ANSI.sub(b'', raw)[-650:]!r}")

    try:
        expect(b"ORCHID731")
        os.write(master, b"beta-check")
        time.sleep(0.15)
        os.write(master, b"\r")
        expect(b"COBALT852")
    finally:
        os.close(master)
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def run(binary, mode, generated=False):
    with tempfile.TemporaryDirectory(prefix="opencode-ux-") as tmp, ThreadingHTTPServer(
            ("127.0.0.1", 0), Provider) as server:
        root = Path(tmp)
        env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "TERM": "xterm-256color",
               "LANG": "en_US.UTF-8", "OPENCODE_GATEWAY_KEY": "ux-fixture"}
        for name in ("config", "data", "cache", "state"):
            env[f"XDG_{name.upper()}_HOME"] = str(root / name)
        for name in ("home", "config/opencode", "project", "data", "cache", "state"):
            (root / name).mkdir(parents=True)
        if generated:
            profile = root / "input.json"
            profile.write_text(json.dumps({
                "profiles": [{"id": "loop", "operator": "fixture", "account": "test",
                              "connected": True, "endpoint": "http://127.0.0.1:11434/v1"}],
                "routes": [{"profile": "loop", "alias": "demo", "model": "openai/fixture"}],
            }))
            subprocess.run([sys.executable, "-B", str(HERE.parent / "provider_profiles.py"),
                            str(profile), str(root / "generated"), "--no-paid"], env=env, check=True)
            config = json.loads((root / "generated/opencode.json").read_text())
        else:
            config = json.loads((HERE / "opencode.json").read_text())
        provider = config["providers"]["local-gateway"]
        if config["model"] != "local-gateway/work" or "work" not in provider["models"]:
            raise AssertionError("Expected the work alias")
        # Isolate the adapter from real connectors, instructions, plugins and credentials.
        provider["settings"] = {"baseURL": f"http://127.0.0.1:{server.server_port}/v1",
                                "apiKey": "{env:OPENCODE_GATEWAY_KEY}"}
        config = {"model": config["model"], "providers": {"local-gateway": provider},
                  "policies": config.get("policies", [])}
        (root / "config/opencode/opencode.json").write_text(json.dumps(config))
        server.calls = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            cmd = [str(binary)]
            opts = dict(cwd=root / "project", env=env, capture_output=True, timeout=25)
            print(subprocess.run(cmd + ["--version"], **opts).stdout.decode().strip(), mode, flush=True)
            if mode == "run":
                for args, marker in [(["alpha-check"], b"ORCHID731"), (["--continue", "beta-check"], b"COBALT852")]:
                    result = subprocess.run(cmd + ["run", "--standalone"] + args, **opts)
                    if result.returncode or marker not in result.stdout + result.stderr:
                        raise AssertionError((result.returncode, result.stdout[-500:], result.stderr[-500:]))
            else:
                terminal(cmd + (["mini"] if mode == "mini" else []) +
                         ["--standalone", "--prompt", "alpha-check"], root, env)
            for token in ("ORCHID731", "COBALT852"):
                if ("work", token, True, True) not in server.calls:
                    raise AssertionError(f"Wrong route, history or fixture key: {server.calls}")
            print("PASS: work alias, fixture key, two visible replies and retained user context")
        finally:
            server.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=str(MANAGED) if MANAGED.exists() else shutil.which("opencode"))
    parser.add_argument("--mode", choices=("mini", "run", "tui"), default="mini")
    parser.add_argument("--generated", action="store_true", help="Also test the provider profile generator from PR #21")
    args = parser.parse_args()
    if not args.binary:
        parser.error("Pass --binary /path/to/opencode")
    run(Path(args.binary).absolute(), args.mode, args.generated)
