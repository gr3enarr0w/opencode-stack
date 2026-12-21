"""Exercise real OpenCode preference forms and Engram in an isolated home."""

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
import importlib.util
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


SOURCE = Path(__file__).resolve().parent
ENGRAM = Path(os.environ.get("ENGRAM_TEST_BINARY") or shutil.which("engram") or Path.home() / ".local/bin/engram")
OPENCODE = Path(os.environ.get("OPENCODE_TEST_BINARY", Path.home() / ".local/bin/opencode"))
CANDIDATE = {
    "kind": "preference",
    "category": "testing",
    "topic": "testing/synthetic-fixture",
    "text": "Always use the local testing fixture for repeatable checks.",
    "evidence": "The user explicitly stated this is their standing rule for all future engineering work.",
    "source": "",
}


PRIVATE_EVIDENCE = "synthetic-private-recall-evidence"
PRIVATE_SOURCE = "synthetic-private-recall-source.md"
RECALL_CANDIDATE = {
    **CANDIDATE,
    "evidence": CANDIDATE["evidence"] + " Reference: " + PRIVATE_EVIDENCE,
    "source": PRIVATE_SOURCE,
}
OVERRIDE = "For this turn only, omit logs from the passing test report."
LIVE_OVERRIDE = "For this turn only, use the remote testing fixture for repeatable checks."
PRECEDENCE = ("The latest explicit user instruction takes precedence over project preferences, "
              "which take precedence over global preferences.")
SYSTEM_ONE = "http://127.0.0.1:11434/v1/systemone"


def observation_regressions():
    spec = importlib.util.spec_from_file_location("memory_fixture", SOURCE / "plugins/engram-memory/memory.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    def classify_observation(state, questions):
        assert state == "Proposed rule: " + CANDIDATE["text"]
        assert set(questions["memory"]["criteria"]) == {"skip", "preference"}
        return {"memory": "preference"}
    module.strands = classify_observation
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / "project").mkdir()
        (root / "other").mkdir()
        state = root / "state"
        memory = module.Memory(root / "project", state)
        memory.engram = lambda *args: None
        assert memory.observe(CANDIDATE, "one")["plan"]["action"] == "skip"
        assert memory.observe(CANDIDATE, "one")["plan"]["action"] == "skip"
        other = module.Memory(root / "other", state)
        assert other.observe(CANDIDATE, "two")["plan"]["action"] == "skip"
        memory.db.close()
        memory = module.Memory(root / "project", state)
        memory.engram = lambda *args: None
        assert memory.observe(dict(CANDIDATE, topic="testing/other"), "two")["plan"]["action"] == "skip"
        result = memory.observe(CANDIDATE, "two")
        assert result["plan"]["action"] == "review"
        assert memory.commit(result["candidate"], "two", result["verdict"], result["plan"], None)["action"] == "cancelled"
        assert not memory.preferences()
        for session in ("one", "two", "three"):
            assert memory.observe(CANDIDATE, session)["plan"]["action"] == "skip"
        result = memory.observe(CANDIDATE, "four")
        assert memory.commit(result["candidate"], "four", result["verdict"], result["plan"], "approve")["action"] == "saved"
        rows = memory.db.execute("SELECT * FROM preference_observations").fetchall()
        assert all(CANDIDATE["text"] not in str(tuple(row)) and "one" not in str(tuple(row)) for row in rows)
        module.strands = lambda *_: {}
        assert memory.observe(dict(CANDIDATE, text="For this run only"), "first")["plan"]["action"] == "skip"
        assert memory.observe(dict(CANDIDATE, text="For this run only"), "second")["plan"]["action"] == "skip"
        assert len(memory.preferences()) == 1
        for header in ("Authorization: Bearer abcdefghijklmnop", "Authorization: Basic YWxhZGRpbjpvcGVuc2VzYW1l"):
            assert module.SECRET.search(header)
            try:
                memory.observe({**CANDIDATE, "evidence": header}, "three")
                raise AssertionError("credential accepted")
            except ValueError:
                pass


def live_answers(payload):
    """Observe the actual plugin request, without issuing an extra classification."""
    request = Request(SYSTEM_ONE, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=17) as response:
            answers = json.loads(response.read(65536))["answers"]
        for key in payload["questions"]:
            answer = answers[key]
            expected = {"memory": "preference", "relation": "contradiction"}.get(key)
            if answer.get("abstain") or answer.get("low_confidence") or answer.get("choice") != expected:
                raise AssertionError(f"Strands classifier did not confidently select {expected} for {key}")
        return answers
    except HTTPError as error:
        if error.code == 404:
            raise RuntimeError(f"Strands endpoint or model {payload['model']} missing (HTTP 404)") from error
        raise RuntimeError(f"Strands service returned HTTP {error.code}") from error
    except OSError as error:
        raise RuntimeError(f"Strands service unavailable at {SYSTEM_ONE}") from error
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise AssertionError("Strands classifier returned an invalid response") from error


class FixtureModel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/systemone":
            if self.server.simulated:
                answers = {key: {"choice": self.server.relation if key == "relation" else "preference"}
                           for key in request["questions"]}
            else:
                try:
                    answers = live_answers(request)
                    self.server.observed.update(request["questions"].keys())
                except (AssertionError, RuntimeError) as error:
                    self.server.classifier_error = error
                    self.send_error(503)
                    return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"answers": answers}).encode())
            return
        tools = {tool.get("function", {}).get("name") for tool in request.get("tools", [])}
        saw_result = any(message.get("role") == "tool" for message in request.get("messages", []))
        delta = {"role": "assistant", "content": "Fixture completed."}
        finish = "stop"
        messages = request["messages"]
        recall_query = next((query for prompt, query in ((OVERRIDE, "logs"), (LIVE_OVERRIDE, "repeatable"))
                             if any(m["role"] == "user" and prompt in str(m["content"]) for m in messages)), None)
        if recall_query:
            if not saw_result:
                delta = {
                    "role": "assistant",
                    "tool_calls": [{"index": 0, "id": "call_recall", "type": "function", "function": {
                        "name": "local_memory_recall", "arguments": json.dumps({"query": recall_query}),
                    }}],
                }
                finish = "tool_calls"
            else:
                self.server.recall_messages = messages
        elif "local_memory_consider" in tools and not saw_result:
            delta = {
                "role": "assistant",
                "tool_calls": [{"index": 0, "id": "call_memory", "type": "function", "function": {
                    "name": "local_memory_consider", "arguments": json.dumps(self.server.candidate),
                }}],
            }
            finish = "tool_calls"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for fragment, reason in ((delta, None), ({}, finish)):
            chunk = {"id": "chatcmpl-engram-fixture", "object": "chat.completion.chunk",
                     "created": 1, "model": request["model"], "choices": [
                         {"index": 0, "delta": fragment, "finish_reason": reason}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def poll(callback, seconds=20, stage="OpenCode session startup"):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = callback()
            if result:
                return result
        except URLError:
            pass
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {stage}")


def object_with(value, predicate):
    if isinstance(value, dict):
        if predicate(value):
            return value
        for item in value.values():
            if result := object_with(item, predicate):
                return result
    if isinstance(value, list):
        for item in value:
            if result := object_with(item, predicate):
                return result
    if isinstance(value, str) and value.startswith("{"):
        try:
            return object_with(json.loads(value), predicate)
        except ValueError:
            return None
    return None


def integration(simulated=False):
    with tempfile.TemporaryDirectory(prefix="engram-form-fixture-") as tmp:
        root = Path(tmp)
        for name in ("home/.local/bin", "config/opencode", "project", "data", "cache", "state"):
            (root / name).mkdir(parents=True)
        engram = root / "home/.local/bin/engram"
        if simulated:
            engram.write_text('#!/bin/sh\nset -eu\ntest "$1" = save\necho saved >> "$HOME/calls"\necho "Memory saved: fixture"\n')
            engram.chmod(0o700)
        else:
            if not ENGRAM.is_file():
                raise FileNotFoundError(f"Live integration requires {ENGRAM}")
            engram.symlink_to(ENGRAM.resolve())
        plugin = root / "engram-memory"
        shutil.copytree(SOURCE / "plugins/engram-memory", plugin)
        entry = plugin / "index.ts"
        entry.write_text(entry.read_text().replace(
            '"/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"', json.dumps(sys.executable)))
        password = secrets.token_urlsafe(24)
        env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "OPENCODE_PASSWORD": password}
        env.update({f"XDG_{name.upper()}_HOME": str(root / name) for name in ("config", "data", "cache", "state")})
        auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        opener = build_opener(ProxyHandler({}))

        def api(path, data=None, method=None):
            body = json.dumps(data).encode() if data is not None else None
            req = Request(f"http://127.0.0.1:{port}" + path, body, method=method,
                          headers={"Authorization": auth, "Content-Type": "application/json"})
            with opener.open(req, timeout=10) as response:
                raw = response.read()
                return json.loads(raw) if raw else None

        with ThreadingHTTPServer(("127.0.0.1", 0), FixtureModel) as provider, (root / "server.log").open("w+") as log:
            provider.candidate = CANDIDATE
            provider.relation = "contradiction"
            provider.simulated = simulated
            provider.observed = set()
            provider.classifier_error = None
            policy = plugin / "memory.py"
            original = policy.read_text()
            if SYSTEM_ONE not in original:
                raise AssertionError("Cannot isolate the classifier endpoint")
            policy.write_text(original.replace(SYSTEM_ONE, f"http://127.0.0.1:{provider.server_port}/v1/systemone"))
            config = json.loads((SOURCE / "opencode.json").read_text())
            config["plugins"] = [{"package": str(plugin)}]
            # Exercise the shipped policy in the OpenCode system message.
            instruction = "./plugins/engram-memory/instructions.md"
            assert instruction in config["instructions"]
            config["instructions"] = [str(plugin / "instructions.md")]
            provider.recall_messages = []
            config["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"}]
            config["providers"]["local-gateway"]["settings"] = {
                "baseURL": f"http://127.0.0.1:{provider.server_port}/v1", "apiKey": "fixture-only",
            }
            (root / "config/opencode/opencode.json").write_text(json.dumps(config))
            Thread(target=provider.serve_forever, daemon=True).start()
            process = subprocess.Popen(
                [str(OPENCODE), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                cwd=root / "project", env=env, stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                def exercise(reply, expected, title="Save this standing preference?"):
                    provider.observed.clear()
                    session = poll(lambda: api("/api/session", {"title": "Synthetic memory fixture"}))
                    session = object_with(session, lambda row: str(row.get("id", "")).startswith("ses_"))
                    assert session
                    ref = "/api/session/" + session["id"]
                    api(ref + "/prompt", {"text": provider.candidate["text"]})
                    def pending():
                        if provider.classifier_error:
                            raise provider.classifier_error
                        return object_with(api(ref + "/form"),
                                           lambda row: row.get("title") == title)

                    if expected == "skip":
                        poll(lambda: object_with(api(ref + "/message"), lambda row: row.get("action") == "skip"),
                             stage="single observation without approval")
                        assert not pending() and not provider.observed
                        return
                    form = poll(pending, seconds=45, stage=f"OpenCode form {title!r}")
                    if not simulated:
                        required = {"memory", "relation"} if reply == "keep" else {"memory"}
                        if not required <= provider.observed:
                            raise AssertionError(f"Missing live Strands calls: {required - provider.observed}")
                    if reply == "keep" and "(contradiction)" not in json.dumps(form):
                        raise AssertionError("Expected a contradiction in the conflict form")
                    form_path = ref + "/form/" + form["id"]
                    if reply is None:
                        api(form_path, method="DELETE")
                    else:
                        api(form_path + "/reply", {"answer": {"decision": reply}})
                    poll(lambda: object_with(api(ref + "/message"), lambda row: row.get("action") == expected),
                         stage=f"OpenCode decision {expected!r}")
                    assert not pending()
                provider.candidate = dict(CANDIDATE, observation=True, evidence="One observed correction.")
                exercise(None, "skip")
                exercise(None, "cancelled")
                provider.candidate = CANDIDATE
                for reply, expected in (("defer", "deferred"), (None, "cancelled"), ("reject", "declined")):
                    exercise(reply, expected)
                provider.candidate = RECALL_CANDIDATE
                exercise("approve", "saved")
                state = root / "home/.engram/opencode-policy/policy.sqlite3"

                def policy_snapshot():
                    with sqlite3.connect(state.as_uri() + "?mode=ro", uri=True) as db:
                        return [db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                                for table in ("notes", "retired_preferences", "preference_feedback",
                                              "preference_observations")]

                def exercise_override(prompt):
                    before = policy_snapshot()
                    provider.recall_messages = []
                    session = object_with(api("/api/session", {"title": "One-turn override"}),
                                          lambda row: str(row.get("id", "")).startswith("ses_"))
                    assert session
                    ref = "/api/session/" + session["id"]
                    api(ref + "/prompt", {"text": prompt})
                    messages = poll(lambda: provider.recall_messages, stage="current turn after recall")
                    assert any(m["role"] == "system" and PRECEDENCE in str(m["content"]) for m in messages)
                    assert any(m["role"] == "user" and prompt in str(m["content"]) for m in messages)
                    result, = [m["content"] for m in messages if m["role"] == "tool"]
                    assert PRIVATE_EVIDENCE not in result and PRIVATE_SOURCE not in result
                    assert str(root) not in result
                    assert saved_session not in result and session["id"] not in result

                    def override_complete():
                        history = api(ref + "/message")["data"]
                        if not history or history[0].get("type") != "idle":
                            return False
                        assert history[0].get("outcome") == "succeeded"
                        return any(row.get("type") == "assistant" and row.get("finish") == "stop"
                                   and row.get("time", {}).get("completed")
                                   and any(part.get("text") == "Fixture completed."
                                           for part in row.get("content", []))
                                   for row in history)

                    poll(override_complete, stage="completed one-turn override")
                    assert api(ref + "/form")["data"] == []
                    assert policy_snapshot() == before
                    rules = json.loads(result)
                    allowed = {"topic", "kind", "text", "recorded", "scope", "status"}
                    assert all(set(rule) <= allowed for rule in rules)
                    return rules

                with sqlite3.connect(state.as_uri() + "?mode=ro", uri=True) as db:
                    saved, = db.execute("SELECT evidence, source, session FROM notes").fetchall()
                    evidence, source, saved_session = saved
                    assert (evidence, source) == (RECALL_CANDIDATE["evidence"], PRIVATE_SOURCE)
                    assert db.execute("SELECT review FROM preference_feedback ORDER BY id").fetchall() == [
                        ("defer",), ("reject",), ("approve",)]

                def assert_approved_recall(rules):
                    rule, = [r for r in rules if r["topic"] == CANDIDATE["topic"]]
                    assert rule["scope"] == "project" and rule["kind"] == "preference"
                    assert rule["text"] == CANDIDATE["text"] and rule["recorded"]

                destination = root / "feedback.jsonl"
                subprocess.run([sys.executable, "-B", str(plugin / "memory.py"), "export-feedback", str(destination)],
                               env=env, check=True, capture_output=True, timeout=15)
                rows = [json.loads(line) for line in destination.read_text().splitlines()]
                assert [(row["review"], row["schema_version"]) for row in rows] == [
                    ("defer", 2), ("reject", 1), ("approve", 1)]
                if not simulated:
                    # Read via Engram itself, independently of the policy SQLite assertions.
                    private = {**env, "ENGRAM_DATA_DIR": str(state.parent / "engram"),
                               "ENGRAM_CLOUD_AUTOSYNC": "0", "ENGRAM_NO_UPDATE_CHECK": "1"}
                    with sqlite3.connect(state.as_uri() + "?mode=ro", uri=True) as db:
                        project = db.execute("SELECT project FROM notes").fetchone()[0]

                    def readback():
                        return subprocess.run([engram, "search", "repeatable", "--project", project],
                                              env=private, cwd=root / "project", check=True,
                                              capture_output=True, text=True, timeout=15).stdout

                    saved = readback()
                    if CANDIDATE["text"] not in saved:
                        raise AssertionError("Engram did not return the approved preference")
                    provider.candidate = {**CANDIDATE, "topic": "testing/remote",
                                          "text": "Never use the local testing fixture for repeatable checks."}
                    exercise("keep", "kept", "Resolve related standing preferences?")
                    after = readback()
                    if CANDIDATE["text"] not in after or provider.candidate["text"] in after:
                        raise AssertionError("Keeping the existing preference changed Engram storage")
                    rules = exercise_override(LIVE_OVERRIDE)
                    assert_approved_recall(rules)
                    topics = {r["topic"] for r in rules}
                    assert provider.candidate["topic"] not in topics
                    assert LIVE_OVERRIDE not in json.dumps(rules)
                    after_override = readback()
                    if (CANDIDATE["text"] not in after_override or provider.candidate["text"] in after_override
                            or LIVE_OVERRIDE in after_override):
                        raise AssertionError("One-turn override changed Engram storage")
                    print("Live Strands conflict review, one-turn precedence and isolated Engram readback passed")
                else:
                    print("OpenCode preference forms passed with fixture services")
                    calls = root / "home/calls"
                    assert calls.read_text().splitlines() == ["saved"]
                    assert_approved_recall(exercise_override(LIVE_OVERRIDE))
                    if "retired_preferences" in original:
                        provider.candidate = {**CANDIDATE, "topic": "testing/remote",
                                              "text": "Always use the remote fixture for repeatable checks."}
                        for reply, expected in (("keep", "kept"), ("defer", "deferred"),
                                                (None, "cancelled"), ("replace", "saved")):
                            exercise(reply, expected, "Resolve related standing preferences?")
                        assert calls.read_text().splitlines() == ["saved", "saved"]
                        with sqlite3.connect(state.as_uri() + "?mode=ro", uri=True) as db:
                            assert db.execute("SELECT count(*) FROM retired_preferences").fetchone()[0] == 1
                            labels = db.execute("SELECT review_type FROM preference_feedback ORDER BY id").fetchall()
                            assert labels[3:] == [("conflict_keep",), ("conflict_defer",), ("conflict_replace",)]
                        provider.relation = "unrelated"
                        provider.candidate = {**CANDIDATE, "scope": "global", "topic": "testing/logs",
                                              "text": "Always use concise logs for passing tests."}
                        exercise("approve", "saved")
                        provider.relation = "exception"
                        provider.candidate = {**CANDIDATE, "topic": "testing/verbose",
                                              "text": "For this project only, always use verbose logs."}
                        exercise("narrow", "saved", "Resolve related standing preferences?")
                        with sqlite3.connect(state.as_uri() + "?mode=ro", uri=True) as db:
                            scopes = dict(db.execute("SELECT topic, project FROM notes"))
                            assert scopes["testing/logs"] == "opencode-global"
                            assert scopes["testing/verbose"] != "opencode-global"
                        print("Conflict forms kept, deferred, dismissed, replaced and narrowed rules.")
                        rules = exercise_override(OVERRIDE)
                        assert [(r["topic"], r["scope"]) for r in rules if r["topic"] in
                                ("testing/logs", "testing/verbose")] == [
                            ("testing/verbose", "project"), ("testing/logs", "global")]

                        print("OpenCode delivered the current instruction, precedence policy and scoped defaults.")
                    else:
                        print("Scoped conflict support absent in this checkout. Tested basic forms only.")
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                provider.shutdown()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    observation_regressions()
    integration(simulated="--fixture-services" in sys.argv)
