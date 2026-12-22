"""Verify actual OpenCode decision forms with a synthetic loopback provider."""

import base64
from collections import deque
from contextlib import contextmanager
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
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


SOURCE = Path(__file__).resolve().parent
BINARY = Path(os.environ.get("OPENCODE_TEST_BINARY", Path.home() / ".local/bin/opencode"))
POLL_SECONDS = 25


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


def error_kind(error):
    return f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__


class PollTimeout(AssertionError):
    def __init__(self, last_sample):
        super().__init__("Timed out waiting for the OpenCode fixture")
        self.last_sample = last_sample


def poll(read, seconds=POLL_SECONDS, *, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + seconds
    last_sample = "not sampled"
    while time.monotonic() < deadline:
        try:
            if result := read():
                return result
            last_sample = "not ready"
        except (URLError, FileNotFoundError, sqlite3.OperationalError) as error:
            last_sample = error_kind(error)
        time.sleep(.2)
    raise PollTimeout(last_sample)


def completed_recording(usage, observations, session):
    # A previous session can finish its review after the next prompt starts.
    task = observations.get(session)
    if task:
        # Ignore a final line until the writer appends its newline.
        for line in usage.read_bytes().split(b"\n")[:-1]:
            row = json.loads(line)
            if row.get("task") == task and row.get("execution") == "succeeded":
                return task


def pending_form(api, ref):
    snapshot = api(ref + "/form")
    return find(snapshot, "form_") or find(snapshot, "frm_")


@contextmanager
def stage(process, provider, case, step):
    start = time.monotonic()
    try:
        yield
    except Exception as error:
        details = {"error": error_kind(error), "server_exit": process.poll(),
                   "elapsed_ms": int((time.monotonic() - start) * 1000),
                   "provider": list(provider.events.copy())}
        if isinstance(error, PollTimeout):
            details["last_sample"] = error.last_sample
        print("REVIEW_STAGE " + json.dumps(dict(details, case=case, stage=step, result="failed")), flush=True)
        raise AssertionError(f"Decision review failed at {case}/{step}") from None
    else:
        print("REVIEW_STAGE " + json.dumps(dict(case=case, stage=step, result="ok",
                                               elapsed_ms=int((time.monotonic() - start) * 1000))), flush=True)


def submit_review(api, process, provider, ref, kind, decision, *, record_deadline):
    # The usage outcome may be written before the scripted reply appears in history.
    with stage(process, provider, kind, "record-ready"):
        poll(lambda: 'Fixture complete.' in json.dumps(api(ref + '/message')), deadline=record_deadline)
    with stage(process, provider, kind, "review-prompt"):
        api(ref + "/prompt", {"text": f"Review the preceding {kind} decision."})
    with stage(process, provider, kind, "form"):
        form = poll(lambda: pending_form(api, ref))
    with stage(process, provider, kind, "form-reply"):
        api(ref + "/form/" + form + "/reply", {"answer": {"decision": decision}})


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        names = {tool.get("function", {}).get("name") for tool in data.get("tools", [])}
        latest = str(next((m.get("content") for m in reversed(data["messages"]) if m["role"] == "user"), ""))
        task = self.headers.get("x-local-task")
        primary = self.headers.get("x-local-kind") == "primary" and bool(task)
        review_request = "Review the preceding " in latest
        delta, finish = {"role": "assistant", "content": "Fixture complete."}, "stop"
        new_task = primary and task not in self.server.sent
        if new_task:
            if "Record a read" in latest:
                tool, arguments = "read", {"path": "fixture.txt"}
            elif "Record a skill" in latest:
                tool, arguments = "skill", {"name": "docker-expert"}
            else:
                kind = "route" if "route decision" in latest else "skill" if "skill decision" in latest else "tool"
                tool, arguments = "local_decision_review", {"kind": kind, "task_class": "debug"}
            if tool in ("read", "skill"):
                self.server.observations[self.headers["x-local-session"]] = task
            if tool in names:
                self.server.sent.add(task)
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": "fixture_" + task, "type": "function",
                    "function": {"name": tool, "arguments": json.dumps(arguments)},
                }]}
                finish = "tool_calls"
        if primary or review_request:
            self.server.events.append({"request": "review" if review_request else "record",
                                       "primary": primary, "new_task": new_task,
                                       "review_tool_offered": "local_decision_review" in names,
                                       "review_tool_selected": review_request and finish == "tool_calls",
                                       "finish": finish})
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
                return json.loads(raw) if raw else None

        provider.sent = set()
        provider.observations = {}
        provider.events = deque(maxlen=8)
        Thread(target=provider.serve_forever, daemon=True).start()
        with (root / "server.log").open("w") as log:
            process = subprocess.Popen([str(BINARY), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                                       cwd=root / "project", env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                def start_session(kind, prompt):
                    with stage(process, provider, kind, "create-session"):
                        session = poll(lambda: find(api("/api/session", {"title": "Isolated decision review"}), "ses_"))
                    ref = "/api/session/" + session
                    usage = root / "state/opencode/routing/outcomes.jsonl"
                    with stage(process, provider, kind, "record-prompt"):
                        api(ref + "/prompt", {"text": prompt})
                    # Usage and native readiness share the existing recording poll budget.
                    deadline = time.monotonic() + POLL_SECONDS
                    with stage(process, provider, kind, "usage-outcome"):
                        task = poll(lambda: completed_recording(usage, provider.observations, session),
                                    deadline=deadline)
                    return ref, deadline, task

                def rows():
                    if not db_path.exists():
                        return []
                    with sqlite3.connect(db_path) as db:
                        return db.execute("SELECT context, review FROM decisions ORDER BY rowid").fetchall()

                db_path = root / "home/.engram/opencode-policy/decisions.sqlite3"
                ref, deadline, _ = start_session("tool", "Record a read of the synthetic file.")
                with stage(process, provider, "tool", "no-passive-label"):
                    assert not db_path.exists(), "Passive tool use must not produce a reviewed label"
                submit_review(api, process, provider, ref, "tool", "approve", record_deadline=deadline)
                with stage(process, provider, "tool", "review-row"):
                    result = poll(rows)
                    assert len(result) == 1 and result[0][1] == "approve"
                    assert json.loads(result[0][0])["choice"] == "read"
                    assert "fixture.txt" not in result[0][0]

                ref, deadline, task = start_session("route", "Record a read for the routing fixture.")
                with stage(process, provider, "route", "write-meter"):
                    meter = root / "gateway/runtime/work-task-usage.jsonl"
                    meter.parent.mkdir()
                    meter.write_text(json.dumps({"task": task, "kind": "primary",
                                                 "status": "succeeded", "deployment": "gemini-4-neon",
                                                 "classified_tier": "REASONING", "reasoning_effort": "xhigh"}) + "\n")
                submit_review(api, process, provider, ref, "route", "reject", record_deadline=deadline)
                with stage(process, provider, "route", "review-row"):
                    poll(lambda: len(rows()) == 2)
                    result = rows()
                    assert json.loads(result[-1][0])["choice"] == "gemini-4-neon" and result[-1][1] == "reject"

                ref, deadline, _ = start_session("skill", "Record a skill loading action.")
                submit_review(api, process, provider, ref, "skill", "defer", record_deadline=deadline)
                with stage(process, provider, "skill", "review-row"):
                    poll(lambda: len(rows()) == 3)
                    result = rows()
                    assert json.loads(result[-1][0])["choice"] == "docker-expert" and result[-1][1] == "defer"
            finally:
                process.terminate()
                process.wait(timeout=10)
    print("Installed OpenCode forms approved an observed read, rejected a metered deployment, and deferred a loaded skill.")


if __name__ == "__main__":
    main()
