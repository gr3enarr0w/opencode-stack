"""Live OpenCode CLI smoke test with a disposable terminal and loopback provider."""

import argparse
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import re
import secrets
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


# Tokens are per process so a different concurrent session cannot satisfy this one.
ALPHA, BETA = ("alpha-" + secrets.token_hex(4), "beta-" + secrets.token_hex(4))
FIRST, SECOND = ("ORCHID" + secrets.token_hex(4), "COBALT" + secrets.token_hex(4))
KEY = "ux-fixture-" + secrets.token_hex(8)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if getattr(self.server, "probe", False):
            self.server.posts.append(self.path)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        users = [json.dumps(m["content"]) for m in data["messages"] if m["role"] == "user"]
        prompt = users[-1] if users else ""
        answer = "Fixture title"
        for marker, reply in ((ALPHA, FIRST), (BETA, SECOND)):
            if marker in prompt:
                answer = reply
                self.server.calls.append((data["model"], reply, ALPHA in " ".join(users),
                                          self.headers.get("Authorization") == "Bearer " + KEY))
        if getattr(self.server, "probe", False):
            match = re.search(r"probe_[a-f0-9]{12}", prompt)
            if match:
                self.server.calls.append((self.path, data["model"], self.headers.get("Authorization") == "Bearer " + KEY))
                answer = match.group()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        # Keep the immediate startup scenario and exercise separate role,
        # content and completion frames in the streaming scenario.
        completion_id = "chatcmpl-" + secrets.token_hex(10)
        visible = answer in (FIRST, SECOND)
        streamed = visible and getattr(self.server, "streamed", False)
        deltas = (({"role": "assistant", "content": answer}, None), ({}, "stop"))
        if streamed:
            deltas = (({"role": "assistant"}, None), ({"content": answer[:3]}, None),
                      ({"content": answer[3:]}, None), ({}, "stop"))
        for delta, finish in deltas:
            chunk = {"id": completion_id, "object": "chat.completion.chunk", "model": data["model"],
                     "created": 1, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            # Separate the visible text from the stop event so mini can paint
            # a frame even when the entire response fits in a single token.
            if visible and finish is None:
                self.wfile.flush()
                time.sleep(0.25)
        self.wfile.write(b"data: [DONE]\n\n")


def terminal(command, root, env, calls):
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 36, 120, 0, 0))
        child = subprocess.Popen(command, cwd=root / "project", env=env,
                                 stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    finally:
        os.close(slave)

    raw = bytearray()
    cursor_scan = 0

    def expect(marker):
        nonlocal cursor_scan
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.2)[0]:
                if child.poll() is not None:
                    break
                continue
            chunk = os.read(master, 65536)
            if not chunk:
                break
            raw.extend(chunk)
            while True:
                request = raw.find(b"\x1b[6n", cursor_scan)
                if request < 0:
                    cursor_scan = max(cursor_scan, len(raw) - 3)
                    break
                os.write(master, b"\x1b[1;1R")
                cursor_scan = request + 4
            if marker in ANSI.sub(b"", raw):
                return
        decoded = ANSI.sub(b"", raw).decode(errors="replace")
        raise AssertionError(f"Missing {marker!r}; exit={child.poll()}; calls={calls}; "
                             f"terminal start: {decoded[:4000]!r}; terminal end: {decoded[-8000:]!r}")

    def submit(text):
        os.write(master, text.encode())
        time.sleep(0.15)
        os.write(master, b"\r")

    try:
        if "--prompt" not in command:
            # The TUI discovers ambient providers before the configured model
            # is ready. Exercise interactive submission only after it selects Work.
            expect(b"Work")
            submit(ALPHA)
        expect(FIRST.encode())
        submit(BETA)
        expect(SECOND.encode())
    finally:
        os.close(master)
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def probe_loopback(binary):
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        server.probe = True
        server.posts = []
        server.calls = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            subprocess.run([sys.executable, "-B", HERE / "hosted_probe.py", "--binary", binary,
                            "--endpoint", f"http://127.0.0.1:{server.server_port}/v1",
                            "--model", "fixture", "--key-env", "FIXTURE_KEY"],
                           env={"PATH": os.environ["PATH"], "FIXTURE_KEY": KEY}, check=True, timeout=60)
            if server.posts != ["/v1/chat/completions"]:
                raise AssertionError(f"Expected exactly one probe POST, received {len(server.posts)}")
            if server.calls != [("/v1/chat/completions", "fixture", True)]:
                raise AssertionError(f"Unexpected probe requests: {server.calls}")
            print("Probe transport verified with one loopback request")
        finally:
            server.shutdown()


def run(binary, mode, generated=False):
    if mode == "probe":
        return probe_loopback(binary)
    with tempfile.TemporaryDirectory(prefix="opencode-ux-") as tmp, ThreadingHTTPServer(
            ("127.0.0.1", 0), Provider) as server:
        root = Path(tmp)
        env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "TERM": "xterm-256color",
               "LANG": "en_US.UTF-8", "OPENCODE_GATEWAY_KEY": KEY}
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
        config = {"model": config["model"], "enabled_providers": ["local-gateway"],
                  "providers": {"local-gateway": provider},
                  "policies": config.get("policies", [])}
        (root / "config/opencode/opencode.json").write_text(json.dumps(config))
        # Keep built-in free models and external catalog refreshes out of the
        # synthetic provider roster, including during concurrent cold starts.
        env["OPENCODE_DISABLE_FREE_MODELS"] = "1"
        env["OPENCODE_DISABLE_MODELS_FETCH"] = "1"
        env["OPENCODE_CONFIG"] = str(root / "config/opencode/opencode.json")
        server.calls = []
        server.streamed = mode == "mini-stream"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            cmd = [str(binary)]
            opts = dict(cwd=root / "project", env=env, capture_output=True, timeout=25)
            print(subprocess.run(cmd + ["--version"], **opts).stdout.decode().strip(), mode, flush=True)
            if mode == "run":
                for args, marker in [([ALPHA], FIRST.encode()), (["--continue", BETA], SECOND.encode())]:
                    result = subprocess.run(cmd + ["run", "--standalone"] + args, **opts)
                    if result.returncode or marker not in result.stdout + result.stderr:
                        raise AssertionError((result.returncode, result.stdout[-500:], result.stderr[-500:]))
            else:
                flags = ["--standalone"]
                if mode in ("mini", "mini-stream"):
                    flags.insert(0, "mini")
                if mode != "interactive":
                    flags.extend(["--prompt", ALPHA])
                terminal(cmd + flags, root, env, server.calls)
            for token in (FIRST, SECOND):
                if ("work", token, True, True) not in server.calls:
                    raise AssertionError(f"Wrong route, history or fixture key: {server.calls}")
            print("PASS: work alias, fixture key, two visible replies and retained user context")
        finally:
            server.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=str(MANAGED) if MANAGED.exists() else shutil.which("opencode"))
    parser.add_argument("--mode", choices=("mini", "mini-stream", "run", "tui", "interactive", "probe"), default="mini")
    parser.add_argument("--generated", action="store_true", help="Also test the provider profile generator from PR #21")
    args = parser.parse_args()
    if not args.binary:
        parser.error("Pass --binary /path/to/opencode")
    run(Path(args.binary).absolute(), args.mode, args.generated)
