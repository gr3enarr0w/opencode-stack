"""Exercise reusable request-prefix structure across a resumed OpenCode session."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.request import Request, build_opener, ProxyHandler

source = Path(__file__).resolve().parent
opencode = Path(os.environ.get("OPENCODE_TEST_BINARY", Path.home() / ".local/bin/opencode"))
FIRST_PROMPT = "Fixture first turn for a stable prompt prefix."
SECOND_PROMPT = "Fixture second turn for a stable prompt prefix."
OTHER_PROMPT = "Fixture separate session for shared system blocks."
PLUGIN_FIRST_PROMPT = "Fixture first turn for shipped plugin system blocks."
PLUGIN_SECOND_PROMPT = (
    "Fixture second turn for shipped plugin system blocks. "
    "Add a regression test for the coordinator."
)
PLUGIN_OTHER_PROMPT = "Fixture separate session for shipped plugin shared system blocks."
SCOPED_PLUGIN_PROMPT = "Fixture scoped stack role for shipped plugin system blocks."
REPLY = "Fixture complete."


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and part.get("type") == "text")
    return ""


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(data)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        meta = {"id": "chatcmpl-prefix-" + secrets.token_hex(4), "object": "chat.completion.chunk",
                "created": 1, "model": data.get("model", "auto")}
        for payload in (
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": REPLY}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}},
        ):
            self.wfile.write(("data: " + json.dumps({**meta, **payload}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def sid(data):
    if isinstance(data, dict):
        if isinstance(data.get("id"), str) and data["id"].startswith("ses_"):
            return data["id"]
        for value in data.values():
            found = sid(value)
            if found:
                return found
    return None


def captured(requests, prompt):
    return [row for row in requests if any(
        message.get("role") == "user" and message_text(message.get("content")).strip() == prompt
        for message in row.get("messages", []))]


def instructions(body):
    return [message for message in body.get("messages", [])
            if message.get("role") in ("system", "developer")]


def through_prompt(body, prompt):
    messages = body.get("messages", [])
    index = next((i for i, message in enumerate(messages)
                  if message.get("role") == "user"
                  and message_text(message.get("content")).strip() == prompt), None)
    if index is None:
        raise AssertionError("Fixture prompt missing from captured request")
    return messages[:index + 1]


def run_scenario():
    with tempfile.TemporaryDirectory(prefix="opencode-prefix-") as tmp, ThreadingHTTPServer(
            ("127.0.0.1", 0), Model) as provider:
        provider.requests = []
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        try:
            root = Path(tmp)
            for name in ("home", "config/opencode", "project", "data", "cache", "state", "plugin"):
                (root / name).mkdir(parents=True, exist_ok=True)
            shutil.copytree(source / "plugins/local-routing", root / "plugin", dirs_exist_ok=True)
            task_signals = root / "plugin/task-signals.ts"
            task_signals.write_text(task_signals.read_text().replace(
                "http://127.0.0.1:4412", f"http://127.0.0.1:{provider.server_port}"))
            config = json.loads((source / "opencode.json").read_text())
            config["plugins"] = [{"package": str(root / "plugin"), "options": {}}]
            config["instructions"] = []
            config["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"}]
            config["providers"]["local-gateway"]["settings"] = {
                "baseURL": f"http://127.0.0.1:{provider.server_port}/v1", "apiKey": "fixture-only"}
            (root / "config/opencode/opencode.json").write_text(json.dumps(config))
            (root / "project/notes.txt").write_text("fixture\n")
            password = secrets.token_urlsafe(24)
            env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "OPENCODE_PASSWORD": password}
            env.update({f"XDG_{name.upper()}_HOME": str(root / name)
                        for name in ("config", "data", "cache", "state")})
            auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            opener = build_opener(ProxyHandler({}))

            def api(path, data=None):
                request = Request(f"http://127.0.0.1:{port}" + path,
                                  None if data is None else json.dumps(data).encode(),
                                  {"Content-Type": "application/json", "Authorization": auth})
                with opener.open(request, timeout=10) as response:
                    raw = response.read()
                    return json.loads(raw) if raw else {}

            def poll(match, secs):
                deadline = time.monotonic() + secs
                while time.monotonic() < deadline:
                    try:
                        result = match()
                        if result:
                            return result
                    except URLError:
                        pass
                    time.sleep(0.2)
                return None

            with (root / "server.log").open("w+") as log:
                process = subprocess.Popen(
                    [str(opencode), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                    cwd=root / "project", env=env, stdout=log, stderr=subprocess.STDOUT)
                try:
                    session = poll(lambda: sid(api("/api/session", {"title": "Synthetic prefix fixture"})), 12)
                    assert session, "The isolated V2 fixture server did not start"
                    ref = "/api/session/" + session
                    api(ref + "/prompt", {"text": FIRST_PROMPT})
                    assert poll(lambda: bool(captured(provider.requests, FIRST_PROMPT)), 20), (
                        "No first provider request", len(provider.requests))
                    assert poll(lambda: REPLY in json.dumps(api(ref + "/message")), 15), (
                        "No first assistant reply")
                    handoff = root / "state/opencode/sprint-handoffs" / f"{session}.md"
                    handoff.parent.mkdir(parents=True, exist_ok=True)
                    handoff.write_text("# Sprint handoff\n")
                    api(ref + "/prompt", {"text": SECOND_PROMPT})
                    assert poll(lambda: bool(captured(provider.requests, SECOND_PROMPT)), 20), (
                        "No resumed provider request", len(provider.requests))
                    other_session = poll(lambda: sid(api("/api/session", {"title": "Second prefix fixture"})), 12)
                    assert other_session, "The isolated second fixture session was not created"
                    api("/api/session/" + other_session + "/prompt", {"text": OTHER_PROMPT})
                    assert poll(lambda: bool(captured(provider.requests, OTHER_PROMPT)), 20), (
                        "No second-session provider request", len(provider.requests))
                    first = captured(provider.requests, FIRST_PROMPT)[0]
                    second = captured(provider.requests, SECOND_PROMPT)[0]
                    other = captured(provider.requests, OTHER_PROMPT)[0]

                    first_system = instructions(first)
                    second_system = instructions(second)
                    other_system = instructions(other)
                    marker = "The local sprint handoff for this session is at "

                    def combined(body):
                        return "\n".join(message_text(message.get("content"))
                                         for message in instructions(body))

                    first_text = combined(first)
                    second_text = combined(second)
                    other_text = combined(other)
                    assert str(handoff) in json.dumps(first) and str(handoff) in json.dumps(second), (
                        "The sprint handoff hook did not provide the session path")
                    assert first_system == second_system, (
                        "Full system instructions changed between turns")
                    first_prefix, first_found, first_tail = first_text.partition(marker)
                    assert first_found, "The sprint handoff marker was missing"
                    assert first_text.count(marker) == 1, "The sprint handoff marker must appear once"
                    assert first_prefix.strip(), "Shared instruction text before the handoff marker is empty"
                    assert str(handoff) not in first_prefix, (
                        "Session-specific handoff data changed the shared instruction prefix")
                    assert str(handoff) in first_tail, (
                        "The session path must follow the final handoff marker")
                    second_prefix, second_found, second_tail = second_text.partition(marker)
                    assert second_found and second_text.count(marker) == 1, (
                        "The resumed request must contain the handoff marker once")
                    assert second_prefix.strip() and str(handoff) not in second_prefix, (
                        "The resumed request changed the shared instruction prefix")
                    assert second_text == first_text, (
                        "Full combined system instructions changed between turns")
                    first_fields = {key: value for key, value in first.items() if key != "messages"}
                    second_fields = {key: value for key, value in second.items() if key != "messages"}
                    assert first_fields == second_fields, (
                        "Model, tools, or permissions changed between resumed turns")
                    stable = through_prompt(first, FIRST_PROMPT)
                    messages = second.get("messages", [])
                    assert messages[:len(stable)] == stable, (
                        "The resumed request did not preserve the reusable message prefix")
                    assert messages[-1].get("role") == "user" and (
                        message_text(messages[-1].get("content")).strip() == SECOND_PROMPT), (
                        "The real second user turn must remain last and unchanged")
                    assert [message_text(message.get("content")).strip()
                            for message in messages if message.get("role") == "user"] == [
                        FIRST_PROMPT, SECOND_PROMPT], (
                        "The resumed request must not contain synthetic user turns")
                    tail = messages[len(stable):]
                    assert any(message.get("role") == "assistant"
                               and REPLY in message_text(message.get("content")) for message in tail), (
                        "The resumed request dropped the first assistant reply")

                    other_handoff = root / "state/opencode/sprint-handoffs" / f"{other_session}.md"
                    other_prefix, other_found, other_tail = other_text.partition(marker)
                    assert other_found and other_text.count(marker) == 1, (
                        "Each session must contain the handoff marker once")
                    assert other_prefix.strip() and str(other_handoff) not in other_prefix, (
                        "Cross-session shared instructions before the handoff marker differ")
                    assert str(other_handoff) in other_tail, (
                        "Each session must receive its own handoff path")
                    assert first_prefix == other_prefix, (
                        "Shared instruction text changed between sessions")
                    placeholder = "<sprint-handoff-path>"
                    assert first_text.replace(str(handoff), placeholder) == other_text.replace(
                        str(other_handoff), placeholder), (
                        "Cross-session system instructions may differ only by the exact handoff path")

                    receipt_file = root / "state/opencode/routing/compaction.jsonl"

                    def read_receipts():
                        if not receipt_file.exists():
                            return None
                        rows = [json.loads(line) for line in receipt_file.read_text().splitlines()
                                if line.strip()]
                        primary_rows = [row for row in rows if row.get("event") == "request"
                                        and row.get("kind") == "primary"]
                        return rows if len(primary_rows) >= 3 else None

                    receipts = poll(read_receipts, 10)
                    assert receipts, "No redacted primary compaction receipts were written"
                    primary_receipts = [row for row in receipts if row.get("event") == "request"
                                        and row.get("kind") == "primary"]
                    assert len({row["session"] for row in primary_receipts}) >= 2, (
                        "Each fixture session must keep a session-local opaque token")
                    assert all(
                        isinstance(row.get("session"), str)
                        and len(row["session"]) == 64
                        and isinstance(row.get("id"), str)
                        and len(row["id"]) == 64
                        for row in receipts
                    ), "Receipt identifiers must be opaque digests"
                    assert all("stage" not in row and "background" not in row
                               for row in primary_receipts), (
                        "Ordinary requests without compaction evidence must not guess a stage")
                    receipt_text = receipt_file.read_text()
                    for secret in (session, other_session, FIRST_PROMPT, SECOND_PROMPT, OTHER_PROMPT,
                                   str(handoff), str(other_handoff), password, "fixture-only"):
                        assert secret not in receipt_text, "Receipt leaked raw fixture data"
                    print("OpenCode preserved shared instructions, exact turn prefix, and final handoff blocks.")
                    print("Native lifecycle receipts stayed redacted and did not guess stages without compaction.")
                except BaseException:
                    log.seek(0)
                    print("\n".join(log.read().splitlines()[-16:]), flush=True)
                    raise
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
        finally:
            provider.shutdown()


def run_shipped_plugins_scenario():
    """Regression for turn-dependent system blocks with the shipped local plugins."""
    with tempfile.TemporaryDirectory(prefix="opencode-plugin-prefix-") as tmp, ThreadingHTTPServer(
            ("127.0.0.1", 0), Model) as provider:
        provider.requests = []
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        try:
            root = Path(tmp)
            for name in ("home", "config/opencode", "project", "data", "cache", "state",
                         "gateway/opencode/plugins", "gateway/opencode/upstream-skills"):
                (root / name).mkdir(parents=True, exist_ok=True)
            plugins = root / "gateway/opencode/plugins"
            for name in ("local-routing", "engram-memory", "engram-decision-review", "local-skill-router",
                         "tracker-reconciliation"):
                shutil.copytree(source / "plugins" / name, plugins / name, dirs_exist_ok=True)
            # No skill workflows are copied, so local-skill-router stays loaded without recommendations.
            shutil.copy2(source / "upstream-skills/catalog.json",
                         root / "gateway/opencode/upstream-skills/catalog.json")
            shutil.copy2(source.parent / "litellm.json", root / "gateway/litellm.json")
            task_signals = plugins / "local-routing/task-signals.ts"
            task_signals.write_text(task_signals.read_text().replace(
                "http://127.0.0.1:4412", f"http://127.0.0.1:{provider.server_port}"))

            config = json.loads((source / "opencode.json").read_text())
            shipped_plugins = []
            # Keep the shipped local plugin order and options; the pinned external DCP package
            # is not installed in this offline fixture.
            for entry in config["plugins"]:
                package = entry.get("package")
                if not isinstance(package, str) or not package.startswith("./plugins/"):
                    continue
                mapped = {"package": str(plugins / package.removeprefix("./plugins/"))}
                if "options" in entry:
                    mapped["options"] = entry["options"]
                shipped_plugins.append(mapped)
            assert [Path(plugin["package"]).name for plugin in shipped_plugins] == [
                "local-routing", "engram-memory", "engram-decision-review", "local-skill-router",
                "tracker-reconciliation",
            ], "The fixture must load the shipped local plugin set and order"
            assert shipped_plugins[0].get("options", {}).get("routingSignals") is True, (
                "The fixture must keep the shipped routingSignals option enabled")
            config["plugins"] = shipped_plugins
            config["instructions"] = []
            config.setdefault("agents", {})["stack-orchestrator"] = {
                "mode": "primary",
                "description": "Scoped fixture orchestrator.",
                "system": "Role: stack-orchestrator. Scoped fixture role.",
            }
            config["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"}]
            config["providers"]["local-gateway"]["settings"] = {
                "baseURL": f"http://127.0.0.1:{provider.server_port}/v1", "apiKey": "fixture-only"}
            (root / "config/opencode/opencode.json").write_text(json.dumps(config))
            (root / "project/notes.txt").write_text("fixture\n")

            password = secrets.token_urlsafe(24)
            env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"),
                   "OPENCODE_PASSWORD": password,
                   "OPENCODE_SKILL_CLASSIFIER_URL": (
                       f"http://127.0.0.1:{provider.server_port}/v1/systemone")}
            env.update({f"XDG_{name.upper()}_HOME": str(root / name)
                        for name in ("config", "data", "cache", "state")})
            auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            opener = build_opener(ProxyHandler({}))

            def api(path, data=None):
                request = Request(f"http://127.0.0.1:{port}" + path,
                                  None if data is None else json.dumps(data).encode(),
                                  {"Content-Type": "application/json", "Authorization": auth})
                with opener.open(request, timeout=10) as response:
                    raw = response.read()
                    return json.loads(raw) if raw else {}

            def poll(match, secs):
                deadline = time.monotonic() + secs
                while time.monotonic() < deadline:
                    try:
                        result = match()
                        if result:
                            return result
                    except URLError:
                        pass
                    time.sleep(0.2)
                return None

            with (root / "server.log").open("w+") as log:
                process = subprocess.Popen(
                    [str(opencode), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                    cwd=root / "project", env=env, stdout=log, stderr=subprocess.STDOUT)
                try:
                    session = poll(
                        lambda: sid(api("/api/session", {"title": "Synthetic shipped plugin prefix fixture"})), 12)
                    assert session, "The isolated shipped-plugin fixture server did not start"
                    ref = "/api/session/" + session
                    api(ref + "/prompt", {"text": PLUGIN_FIRST_PROMPT})
                    assert poll(lambda: bool(captured(provider.requests, PLUGIN_FIRST_PROMPT)), 20), (
                        "No first shipped-plugin provider request", len(provider.requests))
                    assert poll(lambda: REPLY in json.dumps(api(ref + "/message")), 15), (
                        "No first shipped-plugin assistant reply")
                    handoff = root / "state/opencode/sprint-handoffs" / f"{session}.md"
                    handoff.parent.mkdir(parents=True, exist_ok=True)
                    handoff.write_text("# Sprint handoff\n")
                    api(ref + "/prompt", {"text": PLUGIN_SECOND_PROMPT})
                    assert poll(lambda: bool(captured(provider.requests, PLUGIN_SECOND_PROMPT)), 20), (
                        "No resumed shipped-plugin provider request", len(provider.requests))
                    other_session = poll(
                        lambda: sid(api("/api/session", {"title": "Second shipped plugin prefix fixture"})), 12)
                    assert other_session, "The isolated second shipped-plugin session was not created"
                    api("/api/session/" + other_session + "/prompt", {"text": PLUGIN_OTHER_PROMPT})
                    assert poll(lambda: bool(captured(provider.requests, PLUGIN_OTHER_PROMPT)), 20), (
                        "No second-session shipped-plugin provider request", len(provider.requests))
                    first = captured(provider.requests, PLUGIN_FIRST_PROMPT)[0]
                    second = captured(provider.requests, PLUGIN_SECOND_PROMPT)[0]
                    other = captured(provider.requests, PLUGIN_OTHER_PROMPT)[0]

                    first_system = instructions(first)
                    second_system = instructions(second)
                    other_system = instructions(other)
                    marker = "The local sprint handoff for this session is at "

                    def combined(body):
                        return "\n".join(message_text(message.get("content"))
                                         for message in instructions(body))

                    first_text = combined(first)
                    second_text = combined(second)
                    other_text = combined(other)
                    assert str(handoff) in json.dumps(first) and str(handoff) in json.dumps(second), (
                        "The sprint handoff hook did not provide the session path")
                    assert "Auto delivery" in first_text, (
                        "The shipped local-routing adaptive block was not active in the fixture")
                    assert first_system == second_system, (
                        "The shipped plugin set changed system instructions between a normal turn and "
                        "a turn requesting tests; the coordinator rule must stay in the shared prefix")
                    first_prefix, first_found, first_tail = first_text.partition(marker)
                    assert first_found, "The sprint handoff marker was missing"
                    assert first_text.count(marker) == 1, "The sprint handoff marker must appear once"
                    assert first_prefix.strip(), "Shared instruction text before the handoff marker is empty"
                    assert str(handoff) not in first_prefix, (
                        "Session-specific handoff data changed the shared instruction prefix")
                    assert str(handoff) in first_tail, (
                        "The session path must follow the final handoff marker")
                    second_prefix, second_found, second_tail = second_text.partition(marker)
                    assert second_found and second_text.count(marker) == 1, (
                        "The resumed request must contain the handoff marker once")
                    assert second_prefix.strip() and str(handoff) not in second_prefix, (
                        "The resumed request changed the shared instruction prefix")
                    assert second_text == first_text, (
                        "Full combined system instructions changed between turns with the shipped plugins")
                    assert first.get("model") == second.get("model"), (
                        "Model changed between resumed turns with the shipped plugins")
                    stable = through_prompt(first, PLUGIN_FIRST_PROMPT)
                    messages = second.get("messages", [])
                    assert messages[:len(stable)] == stable, (
                        "The resumed request did not preserve the reusable message prefix with the shipped plugins")
                    assert messages[-1].get("role") == "user" and (
                        message_text(messages[-1].get("content")).strip() == PLUGIN_SECOND_PROMPT), (
                        "The real second user turn must remain last and unchanged")
                    assert [message_text(message.get("content")).strip()
                            for message in messages if message.get("role") == "user"] == [
                        PLUGIN_FIRST_PROMPT, PLUGIN_SECOND_PROMPT], (
                        "The resumed request must not contain synthetic user turns")
                    tail = messages[len(stable):]
                    assert any(message.get("role") == "assistant"
                               and REPLY in message_text(message.get("content")) for message in tail), (
                        "The resumed request dropped the first assistant reply")

                    other_handoff = root / "state/opencode/sprint-handoffs" / f"{other_session}.md"
                    other_prefix, other_found, other_tail = other_text.partition(marker)
                    assert other_found and other_text.count(marker) == 1, (
                        "Each session must contain the handoff marker once")
                    assert other_prefix.strip() and str(other_handoff) not in other_prefix, (
                        "Cross-session shared instructions before the handoff marker differ")
                    assert str(other_handoff) in other_tail, (
                        "Each session must receive its own handoff path")
                    assert first_prefix == other_prefix, (
                        "Shared instruction text changed between sessions")
                    placeholder = "<sprint-handoff-path>"
                    assert first_text.replace(str(handoff), placeholder) == other_text.replace(
                        str(other_handoff), placeholder), (
                        "Cross-session system instructions may differ only by the exact handoff path")
                    process.terminate()
                    process.wait(timeout=5)
                    scoped = subprocess.run(
                        [str(opencode), "run", "--standalone", "--format", "json",
                         "--agent", "stack-orchestrator", "--title", "Scoped shipped plugin fixture",
                         SCOPED_PLUGIN_PROMPT],
                        cwd=root / "project", env=env, capture_output=True, text=True,
                        timeout=60, stdin=subprocess.DEVNULL)
                    assert scoped.returncode == 0, (scoped.stderr[-2000:], scoped.stdout[-2000:])
                    assert poll(lambda: bool(captured(provider.requests, SCOPED_PLUGIN_PROMPT)), 20), (
                        "No scoped stack-role provider request", len(provider.requests))
                    scoped_request = captured(provider.requests, SCOPED_PLUGIN_PROMPT)[0]
                    scoped_text = combined(scoped_request)
                    assert "Role: stack-orchestrator." in scoped_text, (
                        "The scoped stack role did not receive its configured system guidance")
                    assert marker not in scoped_text and "sprint-handoffs" not in json.dumps(scoped_request), (
                        "Scoped stack roles must not receive the session sprint handoff path")
                    print("Shipped local plugins kept system blocks and the resumed message prefix stable.")
                except BaseException:
                    log.seek(0)
                    print("\n".join(log.read().splitlines()[-16:]), flush=True)
                    raise
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
        finally:
            provider.shutdown()


if __name__ == "__main__":
    run_scenario()
    run_shipped_plugins_scenario()
