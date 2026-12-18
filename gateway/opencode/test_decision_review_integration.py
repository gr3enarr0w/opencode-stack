"""Verify actual OpenCode decision forms with a synthetic loopback provider."""

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import time
from urllib.error import URLError
from urllib.request import Request, urlopen


SOURCE = Path(__file__).resolve().parent
BINARY = Path(os.environ.get("OPENCODE_TEST_BINARY", Path.home() / ".local/bin/opencode"))


def find(value, prefix):
    if isinstance(value, dict):
        if isinstance(value.get("id"), str) and value["id"].startswith(prefix):
            return value["id"]
        values = value.values()
    elif isinstance(value, list):
        values = value
    else:
        return None
    return next((result for item in values if (result := find(item, prefix))), None)


def poll(read, seconds=25):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if result := read():
                return result
        except (URLError, FileNotFoundError, sqlite3.OperationalError):
            pass
        time.sleep(.2)
    raise AssertionError("Timed out waiting for the OpenCode fixture")


class Model(BaseHTTPRequestHandler):
    sent = set()
    debug = []
    observations = {}

    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        names = {tool.get("function", {}).get("name") for tool in data.get("tools", [])}
        latest = str(next((m.get("content") for m in reversed(data["messages"]) if m["role"] == "user"), ""))
        task = self.headers.get("x-local-task")
        self.debug.append((latest, task, [(m.get("role"), str(m.get("content"))[:300]) for m in data["messages"][-6:]], sorted(names)))
        delta, finish = {"role": "assistant", "content": "Fixture complete."}, "stop"
        if self.headers.get("x-local-kind") == "primary" and task and task not in self.sent:
            if "Record a read" in latest:
                tool, arguments = "read", {"path": "fixture.txt"}
                self.observations["route"] = task
            elif "Record a skill" in latest:
                tool, arguments = "skill", {"name": "docker-expert"}
            else:
                kind = "route" if "route decision" in latest else "skill" if "skill decision" in latest else "tool"
                tool, arguments = "local_decision_review", {"kind": kind, "task_class": "debug"}
            if tool in names:
                self.sent.add(task)
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": "fixture_" + task, "type": "function",
                    "function": {"name": tool, "arguments": json.dumps(arguments)},
                }]}
                finish = "tool_calls"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        meta = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1, "model": data["model"]}
        for payload in (
            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}},
        ):
            self.wfile.write(("data: " + json.dumps({**meta, **payload}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def main():
    with tempfile.TemporaryDirectory(prefix="opencode-decision-review-") as temp, ThreadingHTTPServer(("127.0.0.1", 0), Model) as provider:
        root = Path(temp)
        for name in ("home", "config/opencode", "project", "data", "cache", "state", "gateway/opencode/plugins"):
            (root / name).mkdir(parents=True)
        plugins = root / "gateway/opencode/plugins"
        for name in ("local-routing", "engram-decision-review", "engram-memory"):
            shutil.copytree(SOURCE / "plugins" / name, plugins / name)
        (root / "gateway/opencode/upstream-skills").mkdir()
        shutil.copy2(SOURCE / "upstream-skills/catalog.json", root / "gateway/opencode/upstream-skills/catalog.json")
        shutil.copy2(SOURCE.parent / "litellm.json", root / "gateway/litellm.json")
        entry = plugins / "engram-decision-review/index.ts"
        entry.write_text(entry.read_text().replace(
            '"/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"', json.dumps(sys.executable)))
        signals = plugins / "local-routing/task-signals.ts"
        signals.write_text(signals.read_text().replace("http://127.0.0.1:4412", f"http://127.0.0.1:{provider.server_port}"))
        config = json.loads((SOURCE / "opencode.json").read_text())
        config["plugins"] = [{"package": str(plugins / "local-routing"), "options": {"routingSignals": True}},
                             {"package": str(plugins / "engram-decision-review")}]
        config["instructions"] = []
        config["skills"] = [str(SOURCE / "upstream-skills")]
        config["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"}]
        config["providers"]["local-gateway"]["settings"] = {"baseURL": f"http://127.0.0.1:{provider.server_port}/v1",
                                                            "apiKey": "fixture-only"}
        (root / "config/opencode/opencode.json").write_text(json.dumps(config))
        (root / "project/fixture.txt").write_text("isolated test file")
        password = secrets.token_urlsafe(24)
        env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "OPENCODE_PASSWORD": password}
        env.update({f"XDG_{name.upper()}_HOME": str(root / name) for name in ("config", "data", "cache", "state")})
        auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        def api(path, data=None):
            request = Request(f"http://127.0.0.1:{port}" + path,
                              None if data is None else json.dumps(data).encode(),
                              {"Content-Type": "application/json", "Authorization": auth})
            with urlopen(request, timeout=10) as response:
                raw = response.read()
                return json.loads(raw) if raw else {}

        Thread(target=provider.serve_forever, daemon=True).start()
        with (root / "server.log").open("w+") as log:
            process = subprocess.Popen([str(BINARY), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                                       cwd=root / "project", env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                def start_session(prompt):
                    session = poll(lambda: find(api("/api/session", {"title": "Isolated decision review"}), "ses_"))
                    ref = "/api/session/" + session
                    usage = root / "state/opencode/routing/outcomes.jsonl"
                    position = usage.stat().st_size if usage.exists() else 0
                    api(ref + "/prompt", {"text": prompt})
                    poll(lambda: '"execution":"succeeded"' in usage.read_text()[position:])
                    return ref

                def review(ref, kind, review):
                    api(ref + "/prompt", {"text": f"Review the preceding {kind} decision."})
                    form = poll(lambda: find(api(ref + "/form"), "form_") or find(api(ref + "/form"), "frm_"))
                    api(ref + "/form/" + form + "/reply", {"answer": {"decision": review}})

                def rows():
                    if not db_path.exists():
                        return []
                    with sqlite3.connect(db_path) as db:
                        return db.execute("SELECT context, review FROM decisions ORDER BY rowid").fetchall()

                db_path = root / "home/.engram/opencode-policy/decisions.sqlite3"
                ref = start_session("Record a read of the synthetic file.")
                assert not db_path.exists(), "Passive tool use must not produce a reviewed label"
                review(ref, "tool", "approve")
                result = poll(rows)
                assert len(result) == 1 and result[0][1] == "approve", result
                assert json.loads(result[0][0])["choice"] == "read", result
                assert "fixture.txt" not in result[0][0]

                ref = start_session("Record a read for the routing fixture.")
                meter = root / "gateway/runtime/work-task-usage.jsonl"
                meter.parent.mkdir()
                meter.write_text(json.dumps({"task": Model.observations["route"], "kind": "primary",
                                             "status": "succeeded", "deployment": "gemini-4-neon",
                                             "classified_tier": "REASONING", "reasoning_effort": "xhigh"}) + "\n")
                review(ref, "route", "reject")
                poll(lambda: len(rows()) == 2)
                result = rows()
                assert json.loads(result[-1][0])["choice"] == "gemini-4-neon" and result[-1][1] == "reject", result

                ref = start_session("Record a skill loading action.")
                review(ref, "skill", "defer")
                poll(lambda: len(rows()) == 3)
                result = rows()
                assert json.loads(result[-1][0])["choice"] == "docker-expert" and result[-1][1] == "defer", result
            except Exception:
                log.seek(0)
                print(log.read()[-3500:])
                print(Model.debug[-8:])
                if "ref" in locals():
                    print(api(ref + "/form"))
                raise
            finally:
                process.terminate()
                process.wait(timeout=10)
    print("Installed OpenCode forms approved an observed read, rejected a metered deployment, and deferred a loaded skill.")


if __name__ == "__main__":
    main()
