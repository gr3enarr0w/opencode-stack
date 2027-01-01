"""#442: probe native OpenCode jobs and TUI reconnect against local fixtures only."""

import argparse
import base64
from contextlib import contextmanager
import errno
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import termios
from threading import Thread
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

if __package__:
    from .mini_screen import COLUMNS, ROWS, MiniScreen
    from .verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from mini_screen import COLUMNS, ROWS, MiniScreen
    from verified_versions import SUPPORTED_VERSIONS, canonical_version

HERE = Path(__file__).resolve().parent
SUPERVISOR = HERE.parent / "background_jobs.py"
BASELINE = SUPPORTED_VERSIONS[0]
SESSION_ID = re.compile(r"ses_[\w-]+")
PARENT_KEYS = ("parentID", "parentId", "parentSessionID", "parentSessionId")
LABELS = ("build", "sibling", "completed")
SUPERVISED_LABELS = ("sup-build", "sup-sibling", "sup-complete", "sup-timeout")
OWNERS = tuple(f"442 {label} owner" for label in LABELS)
ROOT_PROMPTS = tuple(f"442-delegate-{label}" for label in LABELS)
CHILD_PROMPTS = tuple(f"442-run-{label}" for label in LABELS)
TIMEOUT_CALL_ID = "call_442_timeout"
TIMEOUT_MESSAGE = re.compile(
    r"\btimed\s+out\b|\btimeout\s+(?:exceeded|after)\b|\bexceed(?:ed|ing)\s+(?:the\s+)?timeout\b", re.I,
)
PTY_LABELS = ("pty-replay", "pty-input")
NATIVE_PTY_LABELS = ("native-pty-replay", "native-pty-input")
PTY_PREFIX = {label: "442-PTY-" + label.rsplit("-", 1)[-1].upper() + ":"
              for label in (*PTY_LABELS, *NATIVE_PTY_LABELS)}
# All commands issued by the scripted provider are assembled here, not from input.
WORKER = '''\
from pathlib import Path
import fcntl
import os
import secrets
import select
import sys
import time

label = sys.argv[1]
assert label in ("build", "sibling", "completed", "timeout", "pty-replay", "pty-input",
                 "native-pty-replay", "native-pty-input",
                 "sup-build", "sup-sibling", "sup-complete", "sup-timeout")
root = Path(__file__).resolve().parent
# Keep the lock until process exit, including when the worker is killed.
liveness = (root / f"{label}.alive").open("a")
fcntl.flock(liveness, fcntl.LOCK_SH)
with (root / f"{label}.starts").open("a") as starts:
    starts.write(f"{os.getpid()}\\n")
if label in ("pty-replay", "pty-input", "native-pty-replay", "native-pty-input"):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit("442: run this worker in the native terminal pane")
    token = secrets.token_hex(8)
    (root / f"{label}.token").write_text(token)
    (root / f"{label}.heartbeat").write_text("0")
    if label.endswith("pty-replay"):
        print(f"442-PTY-REPLAY:{token}", flush=True)
        for _ in range(240):
            if (root / f"{label}.finish").exists():
                break
            time.sleep(.5)
        print(f"442-PTY-FINAL:{token}", flush=True)
        raise SystemExit
    print("442-PTY-INPUT-READY", flush=True)
    for _ in range(240):
        if (root / f"{label}.finish").exists():
            break
        if select.select([sys.stdin], [], [], .5)[0]:
            if sys.stdin.readline().rstrip("\\r\\n") != "fixture-input":
                break
            (root / f"{label}.received").write_text(token)
            print(f"442-PTY-INPUT:{token}", flush=True)
            break
    raise SystemExit
print(f"442-RECENT-{label}", flush=True)
for tick in range(240):
    sample = root / f"{label}.{os.getpid()}.tick"
    sample.write_text(str(tick))
    sample.replace(root / f"{label}.heartbeat")
    if (root / f"{label}.finish").exists():
        print(f"442-DONE-{label}", flush=True)
        (root / f"{label}.finished").touch()
        break
    time.sleep(.5)
else:
    (root / f"{label}.expired").touch()
'''


def report(probe, outcome, **details):
    print("JOBS_442 " + json.dumps(dict(probe=probe, outcome=outcome, **details), sort_keys=True), flush=True)


def timeout_tool_result(messages):
    return any(m.get("role") == "tool" and m.get("tool_call_id") == TIMEOUT_CALL_ID
               and TIMEOUT_MESSAGE.search(text_content(m.get("content"))) for m in messages)


def text_content(content):
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def response_data(value):
    # The native V2 API wraps collections (and some objects) in data.
    while isinstance(value, dict) and "data" in value:
        value = value["data"]
    return value


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def wait_for(check, reason, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if result := check():
                return result
        except (URLError, FileNotFoundError):
            pass
        time.sleep(.1)
    raise AssertionError(reason)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class LocalAPI:
    def __init__(self, port, password):
        self.url = f"http://127.0.0.1:{port}"
        self.password = password
        self.auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, *, method="GET", body=None, seconds=4, authenticated=True):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers["Authorization"] = self.auth
        req = Request(self.url + path, method=method, data=None if body is None else json.dumps(body).encode(),
                      headers=headers)
        try:
            with self.opener.open(req, timeout=seconds) as response:
                if response.headers.get_content_type() == "application/json":
                    return response.status, json.loads(response.read())
                return response.status, None
        except HTTPError as error:
            error.close()
            return error.code, None

    def json(self, path, body=None):
        status, value = self.request(path, method="GET" if body is None else "POST", body=body)
        require(200 <= status < 300 and value is not None, f"No JSON from {path} (HTTP {status})")
        return value

    def prompt(self, session, text):
        status, _ = self.request(f"/api/session/{session}/prompt", method="POST", body={"text": text})
        require(200 <= status < 300, f"Fixture prompt rejected (HTTP {status})")


class ScriptedModel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer fixture-442":
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if data.get("model") != "work":
            return self.send_error(400)
        messages = data.get("messages", [])
        tools = {row["function"]["name"]: row["function"].get("parameters", {}).get("properties", {})
                 for row in data.get("tools", [])}

        users = [text_content(m.get("content")) for m in messages if m.get("role") == "user"]
        last_prompt = max((i for i, m in enumerate(messages) if m.get("role") == "user"
                           and not text_content(m.get("content")).lstrip().startswith("<background-result")), default=-1)
        tools_used = any(m.get("tool_calls") or m.get("role") == "tool" for m in messages[last_prompt + 1:])
        tool, args = None, None
        answer = "442 fixture reply" if tools else "442 fixture"
        if tools:
            self.server.tool_names.update(tools)
        if "shell" in tools:
            self.server.shell_fields.update(tools["shell"])
        user_lines = {line.strip() for value in users for line in value.splitlines()}
        for label, parent, child in zip(LABELS, ROOT_PROMPTS, CHILD_PROMPTS):
            if child in user_lines and "shell" in tools:
                if not tools_used:
                    tool, args = "shell", {"command": self.server.commands[label]}
                    if "description" in tools["shell"]:
                        args["description"] = "Run 442 local fixture " + label
                else:
                    answer = "442-CHILD-RESULT-" + label
                    # Report only markers the native shell actually returned to
                    # the model. This is separate from raw tool output recovery.
                    markers = (f"442-RECENT-{label}", f"442-DONE-{label}")
                    outputs = [text_content(m.get("content")) for m in messages[last_prompt + 1:]
                               if m.get("role") == "tool"]
                    received = [marker for marker in markers if any(marker in output for output in outputs)]
                    if received:
                        self.server.shell_results[label] = received
                break
            if parent in users and "subagent" in tools:
                if not tools_used and not any(value.startswith("<background-result") for value in users):
                    tool, args = "subagent", {"agent": "general", "prompt": child,
                                               "description": "442 child " + label}
                else:
                    answer = "442-PARENT-RESULT-" + label
                break
        call_id = "call_442"
        if "442-timeout" in users:
            if "shell" in tools and not tools_used:
                properties = tools["shell"]
                self.server.timeout_fields = sorted(k for k in properties if "timeout" in k.lower())
                for field in ("timeoutMs", "timeout"):
                    schema = properties.get(field, {})
                    if schema.get("type") not in ("number", "integer"):
                        continue
                    if field == "timeout" and "millisecond" not in schema.get("description", "").lower():
                        continue
                    # Only exercise a field with a known milliseconds contract.
                    tool, args = "shell", {"command": self.server.commands["timeout"], field: 2000}
                    if "description" in properties:
                        args["description"] = "Run 442 timeout fixture"
                    call_id = TIMEOUT_CALL_ID
                    self.server.timeout_field = field
                    break
            elif timeout_tool_result(messages[last_prompt + 1:]):
                self.server.timeout_returned = True
            if not tools_used and tool is None:
                answer = "442-TIMEOUT-FIELD-UNAVAILABLE"
        if tool:
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "type": "function", "id": call_id,
                     "function": {"name": tool, "arguments": json.dumps(args)}}]}
        else:
            delta = {"role": "assistant", "content": answer}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        meta = dict(id="chatcmpl-442", object="chat.completion.chunk", created=1, model=data["model"])
        for chunk in ({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                      {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if tool else "stop"}]},
                      {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}):
            self.wfile.write(("data: " + json.dumps({**meta, **chunk}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def fixture_profile(root, port, password):
    for name in ("home", "config/opencode", "data", "cache", "state", "project", "tmp"):
        (root / name).mkdir(parents=True)
    config = json.loads((HERE / "opencode.json").read_text())
    # Keep the tracked agent/permission defaults; redirect the only provider and
    # never load repository or personal plugins, instructions, or memory.
    for key in ("$schema", "plugins", "instructions", "mcp"):
        config.pop(key, None)
    config["model"] = config["small_model"] = "local-gateway/work"
    config["enabled_providers"] = ["local-gateway"]
    for agent in config["agents"].values():
        if "model" in agent:
            agent["model"] = config["model"]
    provider = config["providers"]["local-gateway"]
    provider["models"] = {"work": dict(provider["models"]["work"], name="442 Fixture Model")}
    provider["settings"] = {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "fixture-442"}
    config_path = root / "config/opencode/opencode.json"
    config_path.write_text(json.dumps(config))
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(root / "home"), "TMPDIR": str(root / "tmp"),
           "TERM": "xterm-256color", "LANG": "en_US.UTF-8", "SHELL": "/bin/sh",
           "OPENCODE_CONFIG": str(config_path), "OPENCODE_PASSWORD": password,
           "OPENCODE_DISABLE_FREE_MODELS": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
           "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
           "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_SHARE": "1",
           "OTEL_SDK_DISABLED": "true", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    env.update({f"XDG_{name.upper()}_HOME": str(root / name) for name in ("config", "data", "cache", "state")})
    return config, env


@contextmanager
def process(command, *, cwd, env, stdin=None, stdout=None, own_session=True):
    child = subprocess.Popen(command, cwd=cwd, env=env, stdin=stdin, stdout=stdout,
                             stderr=subprocess.STDOUT, start_new_session=own_session)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=4)


class Terminal:
    def __init__(self, master, child):
        self.master, self.child = master, child
        self.screen = MiniScreen()
        self.raw = b""
        self.cursor_tail = b""
        self.eof = False

    def send(self, keys):
        os.write(self.master, keys)

    def pump(self, stop_after, marker=None):
        deadline = time.monotonic() + stop_after
        painted = False
        # A failed client can exit before the first read; drain its diagnostic.
        while not self.eof and time.monotonic() < deadline:
            if not select.select([self.master], [], [], min(.1, max(0, deadline - time.monotonic())))[0]:
                continue
            try:
                chunk = os.read(self.master, 65536)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                chunk = b""
            if not chunk:
                self.eof = True
                break
            self.raw = (self.raw + chunk)[-262144:]
            painted |= self.screen.feed(chunk, marker)
            query = b"\x1b[6n"
            joined = self.cursor_tail + chunk
            for _ in range(joined.count(query)):
                if self.child.poll() is None:
                    try:
                        self.send(f"\x1b[{min(self.screen.row + 1, ROWS)};{min(self.screen.column + 1, COLUMNS)}R".encode())
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
            self.cursor_tail = joined[-(len(query) - 1):]
        return painted

    def see(self, marker, seconds=10):
        deadline = time.monotonic() + seconds
        while not self.eof and time.monotonic() < deadline:
            if self.pump(.2, marker) and not self.eof and self.child.poll() is None:
                return True
        return False

    def diagnostic(self, api):
        text = diagnostic_text(self.raw.decode(errors="replace"), api)
        return text[-1200:]

    def observed_controls(self):
        # Labels indicate rendered text, not a working or supported action.
        screen = "\n".join("".join(line) for line in self.screen.lines)
        return sorted({match.group(0).strip() for match in re.finditer(
            r"(?im)^[^\n]*\b(?:job|terminal|child|subagent|background|cancel)\w*\b[^\n]*$", screen)
                       if match.group(0).strip()})[:16]


def diagnostic_text(text, api):
    text = text.replace(api.auth, "Basic [redacted]").replace(api.password, "[redacted]")
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)


def attach_command(binary, api, session):
    # OpenCode connects from the root TUI command; auth stays in the fixture env.
    return [binary, "--server", api.url, "--session", session]


@contextmanager
def tui(binary, api, session, project, env):
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        # setsid alone does not make an inherited slave the controlling tty.
        # Set it in the exec helper, not in a preexec_fn in the threaded parent.
        launcher = ("import fcntl, os, sys, termios; "
                    "fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.argv[1], sys.argv[1:])")
        with process([sys.executable, "-c", launcher, *attach_command(binary, api, session)],
                     cwd=project, env=env, stdin=slave, stdout=slave) as child:
            os.close(slave)
            slave = None
            yield Terminal(master, child)
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)


def inventory(api):
    paths = {}
    for target in ("/doc", "/api/doc", "/openapi.json", "/api/openapi.json", "/api/openapi"):
        code, value = api.request(target)
        value = response_data(value)
        if code == 200 and isinstance(value, dict) and isinstance(value.get("paths"), dict):
            paths = value["paths"]
            report("api_spec", "observed", path=target)
            break
    else:
        report("api_spec", "not_found_at_probed_paths")
    native_controls = {
        "job_list": ("/api/experimental/job", "get"),
        "job_cancel": ("/api/experimental/job/{id}/cancel", "post"),
        "pty_replay": ("/api/pty/{ptyID}/connect", "get"),
    }
    report("native_control_capabilities", "advertised", controls={
        name: isinstance(paths.get(path, {}).get(method), dict)
        for name, (path, method) in native_controls.items()})
    for name, pattern in (("jobs", r"\bjobs?\b"), ("terminal_pty", r"\b(?:terminal|pty)\b"),
                          ("child_controls", r"\b(?:children|child|subagent|abort|interrupt)\b")):
        operations = []
        for path, methods in paths.items():
            for method, operation in methods.items():
                if method not in ("get", "post", "delete", "patch", "put") or not isinstance(operation, dict):
                    continue
                operation_id = operation.get("operationId", "")
                if re.search(pattern, f"{path} {operation_id}", re.I):
                    operations.append([method.upper(), path, operation_id])
        report(name + "_api", "advertised" if operations else "not_discovered", operations=operations)
    for target in ("/api/experimental/job", "/api/job", "/api/jobs", "/job", "/jobs", "/api/pty", "/pty", "/api/terminal",
                   "/api/session/status"):
        code, value = api.request(target)
        report("read_only_route", "response", path=target, http=code,
               shape=type(value).__name__ if value is not None else None)
    code, effective = api.request("/api/config")
    effective = response_data(effective)
    if isinstance(effective, dict):
        bindings = effective.get("keybinds")
        report("effective_profile", "observed", http=code, model=effective.get("model"),
               default_agent=effective.get("default_agent"),
               relevant_bindings={name: value for name, value in bindings.items()
                                  if re.search(r"terminal|leader|job|child|background", name, re.I)}
               if isinstance(bindings, dict) else None)
    else:
        report("effective_profile", "not_read_from_api", http=code)
    # Prefer the native spec's session-scoped operation, never a guessed
    # mutation on an unrelated resource. Keep the original abort probe when
    # no matching operation is advertised.
    for operation in ("abort", "interrupt"):
        for path, methods in paths.items():
            if (re.fullmatch(rf"/api/session/\{{(?:sessionID|sessionId|id)\}}/{operation}", path)
                    and isinstance(methods.get("post"), dict)):
                return path
    return "/api/session/{sessionID}/abort"


def optional_snapshot(api, owner_ids, phase):
    for session in owner_ids:
        for suffix in ("children", "job", "jobs"):
            path = f"/api/session/{session}/{suffix}"
            status, payload = api.request(path)
            payload = response_data(payload)
            details = {}
            if isinstance(payload, list):
                details["rows"] = [{key: row[key] for key in
                                    ("id", "sessionID", "parentID", "ownerID", "status", "state", "consumed")
                                    if key in row and isinstance(row[key], (str, bool, int))}
                                   for row in payload if isinstance(row, dict)][:12]
            report("session_snapshot", "response", phase=phase, session=session, scope=suffix, http=status, **details)
    status, payload = api.request("/api/session/status")
    payload = response_data(payload)
    if isinstance(payload, dict):
        rows = {session: payload[session] for session in owner_ids if session in payload}
        report("session_status", "response", phase=phase, http=status, rows=rows)
    else:
        report("session_status", "response", phase=phase, http=status)


def heartbeat(project, label):
    try:
        return int((project / f"{label}.heartbeat").read_text())
    except (ValueError, FileNotFoundError):
        return -1


def starts(project, label):
    file = project / f"{label}.starts"
    return len(file.read_text().splitlines()) if file.exists() else 0


def worker_status(project, label):
    # The worker locks before publishing its first heartbeat. Absence of a
    # heartbeat is not evidence of exit, and a flat heartbeat is not liveness.
    if heartbeat(project, label) < 0:
        return "unknown"
    try:
        with (project / f"{label}.alive").open("rb") as witness:
            fcntl.flock(witness, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return "active"
    except OSError:
        return "unknown"
    return "stopped"


def history(api, session):
    code, value = api.request(f"/api/session/{session}/message")
    rows = response_data(value)
    return rows if code == 200 and isinstance(rows, list) else None


def result_text(api, session):
    return json.dumps(history(api, session), ensure_ascii=False)


def completed_turn(rows, label):
    # Native V2 returns the newest event first. The worker's exit marker alone
    # does not show that OpenCode has finished handling the child turn.
    if not rows or not isinstance(rows[0], dict):
        return False
    if rows[0].get("type") != "idle" or rows[0].get("outcome") != "succeeded":
        return False
    return any(isinstance(row, dict) and row.get("type") == "assistant"
               and row.get("finish") == "stop" and (row.get("time") or {}).get("completed")
               and any(isinstance(part, dict) and part.get("text") == f"442-CHILD-RESULT-{label}"
                       for part in row.get("content", [])) for row in rows)


def session_id(row):
    if isinstance(row, dict):
        identifier = row.get("id")
        if isinstance(identifier, str) and SESSION_ID.fullmatch(identifier):
            return identifier
    return None


def has_parent(row, owner):
    return isinstance(row, dict) and {row[k] for k in PARENT_KEYS if isinstance(row.get(k), str)} == {owner}


def child_id(api, owner):
    # The scoped listing supplies candidates; the global listing can expose
    # children even when there is no scoped children route.
    candidates = set()
    for path, scoped in ((f"/api/session/{owner}/children", True), ("/api/session", False)):
        code, listing = api.request(path)
        listing = response_data(listing)
        if code == 200 and isinstance(listing, list):
            for row in listing:
                if (identifier := session_id(row)) and (scoped or has_parent(row, owner)):
                    candidates.add(identifier)
    text = result_text(api, owner)
    candidates.update(SESSION_ID.findall(text))
    children = []
    for candidate in sorted(candidates - {owner}):
        status, row = api.request(f"/api/session/{candidate}")
        row = response_data(row)
        if status == 200 and session_id(row) == candidate and has_parent(row, owner):
            children.append(candidate)
    return children[0] if len(children) == 1 else None


def create_session(api, title):
    owner = session_id(response_data(api.json("/api/session", {"title": title})))
    require(owner, "Fixture session creation did not return a session ID")
    return owner


def timeout_probe(api, project, model):
    owner = create_session(api, "442 timeout owner")
    api.prompt(owner, "442-timeout")
    wait_for(lambda: model.timeout_field or "442-TIMEOUT-FIELD-UNAVAILABLE" in result_text(api, owner),
             "Timeout fixture did not reach the native session")
    if not model.timeout_field:
        report("shell_timeout", "not_exercised", schema_fields=model.timeout_fields, retry_issued=False)
        return False
    wait_for(lambda: heartbeat(project, "timeout") >= 0, "Timeout fixture never started")
    try:
        wait_for(lambda: model.timeout_returned, "No timeout in the correlated native tool result", seconds=8)
        confirmed = True
    except AssertionError:
        confirmed = False
    # Sample only after timeout evidence or after the observation window. The
    # latter does not establish that native OpenCode reported a timeout.
    first = heartbeat(project, "timeout")
    time.sleep(.9)
    process_status = worker_status(project, "timeout")
    require(starts(project, "timeout") == 1, "Native timeout fixture started more than once")
    outcome = "timeout_not_observed" if not confirmed else "sampled" if process_status != "unknown" else "liveness_unknown"
    report("shell_timeout", outcome, owner=owner, heartbeat_advancing=heartbeat(project, "timeout") > first,
           process_status=process_status, timeout_field=model.timeout_field,
           timeout_in_correlated_tool_result=confirmed,
           timeout_word_in_transcript=bool(TIMEOUT_MESSAGE.search(result_text(api, owner))), retry_issued=False)
    return confirmed and process_status != "unknown"


def supervised_scenario(owner_ids, project):
    """Exercise the explicit owner-scoped fallback when native controls are absent."""
    state = project / "background-jobs-state"
    worker = project / "fixture_build.py"
    prefix = [sys.executable, "-B", str(SUPERVISOR), "--state-dir", str(state)]

    def cli(*args, ok=True):
        result = subprocess.run([*prefix, *map(str, args)], cwd=project, capture_output=True,
                                text=True, timeout=15)
        if ok:
            require(result.returncode == 0,
                    f"background_jobs {' '.join(map(str, args))} failed: {result.stderr.strip()}")
        return result

    def start(owner, label, *extra, descendant=False):
        command = [sys.executable, str(worker), label]
        if descendant:
            command = [sys.executable, "-c", "import subprocess, sys; subprocess.Popen(sys.argv[1:])",
                       *command]
        result = cli("start", "--owner", owner, "--label", label, *extra, "--", *command)
        row = json.loads(result.stdout)
        jobs.append((owner, row["job"]))
        return row

    def status(owner, job):
        return json.loads(cli("status", "--owner", owner, "--job", job).stdout)

    def recover_output(owner, job, label):
        recovered = json.loads(cli("output", "--owner", owner, "--job", job, "--tail", "4096").stdout)
        require(recovered["owner"] == owner and recovered["job"] == job
                and f"442-RECENT-{label}" in recovered["output"],
                f"Supervised {label} recent output was not recovered for the intended job")
        return recovered

    def wait_status(owner, job, check, reason, seconds=8):
        deadline = time.monotonic() + seconds
        last = None
        while time.monotonic() < deadline:
            last = status(owner, job)
            if check(last):
                return last
            time.sleep(.1)
        raise AssertionError(f"{reason}; last={last}")

    def exercise_pty():
        replay_owner, input_owner = owner_ids[:2]
        replay_job = start(replay_owner, "pty-replay", "--pty")["job"]
        input_job = start(input_owner, "pty-input", "--pty")["job"]

        def pty_action(action, owner, job, pane, *extra, ok=True):
            return cli("pty", action, "--owner", owner, "--job", job, "--pane", pane, *extra, ok=ok)

        pty_action("attach", replay_owner, replay_job, "pane-replay")
        pty_action("attach", input_owner, input_job, "pane-input")
        wait_for(lambda: "442-PTY-REPLAY:" in json.loads(pty_action(
            "replay", replay_owner, replay_job, "pane-replay").stdout)["output"],
            "Supervised terminal replay worker did not publish its active marker")
        selected = json.loads(pty_action(
            "replay", replay_owner, replay_job, "pane-replay").stdout)
        wrong_replay_pane = pty_action(
            "replay", replay_owner, replay_job, "pane-input", ok=False)
        require("442-PTY-REPLAY:" in selected["output"] and selected["active"]
                and not selected["input_replayed"]
                and wrong_replay_pane.returncode == 3 and not wrong_replay_pane.stdout
                and starts(project, "pty-replay") == 1
                and (state / "jobs" / replay_job / "pty.input").stat().st_size == 0,
                "PTY replay did not stay bound to the selected pane or sent input")
        report("supervisor_pty_pane_selected", "observed",
               exit=wrong_replay_pane.returncode, active=True, input_replayed=False)
        wait_for(lambda: "442-PTY-INPUT-READY" in json.loads(pty_action(
            "replay", input_owner, input_job, "pane-input").stdout)["output"],
            "Supervised terminal input worker did not become ready")
        receipt = project / "pty-input.received"
        denied = pty_action("input", input_owner, input_job, "pane-replay",
                            "--text", "fixture-input", ok=False)
        input_spool = state / "jobs" / input_job / "pty.input"
        require(denied.returncode == 3 and not denied.stdout and not receipt.exists()
                and input_spool.stat().st_size == 0, "Sibling pane queued input or produced a receipt")
        report("supervisor_pty_sibling_denied", "observed", exit=denied.returncode, worker_receipts=0)

        sent = json.loads(pty_action("input", input_owner, input_job, "pane-input",
                                     "--text", "fixture-input").stdout)
        require(sent["delivered"] == (sent["input_written_bytes"] >= sent["input_end_offset"])
                and not sent["input_replayed"], "PTY input response did not match relay progress")
        wait_for(receipt.exists, "Supervised terminal input worker did not write a receipt")
        wait_status(input_owner, input_job, lambda row: row["state"] == "completed",
                    "Supervised terminal input worker did not finish")
        marker = PTY_PREFIX["pty-input"] + (project / "pty-input.token").read_text()
        received = json.loads(pty_action("replay", input_owner, input_job, "pane-input").stdout)
        require(received["input_written_bytes"] == sent["input_end_offset"]
                and received["replay_complete"] and not received["input_replayed"]
                and marker in received["output"] and pty_receipt(project, "pty-input", marker)
                and input_spool.read_bytes() == b"fixture-input\n",
                "Relay and worker did not independently confirm the one explicit line")
        report("supervisor_pty_input", "observed", initial_outcome=sent["outcome"],
               input_written_bytes=received["input_written_bytes"], worker_receipts=1)

        (project / "pty-replay.finish").touch()
        wait_status(replay_owner, replay_job, lambda row: row["state"] == "completed",
                    "Supervised terminal replay worker did not finish")
        final = "442-PTY-FINAL:" + (project / "pty-replay.token").read_text()
        replay = json.loads(pty_action("replay", replay_owner, replay_job, "pane-replay").stdout)
        require(final in replay["output"] and replay["replay_complete"] and not replay["input_replayed"]
                and not replay["input_available"] and replay["input_written_bytes"] == 0
                and starts(project, "pty-replay") == 1
                and (state / "jobs" / replay_job / "pty.input").stat().st_size == 0
                and not (project / "pty-replay.received").exists(),
                "Final PTY replay lost output, sent input, or restarted the fixture")
        report("supervisor_pty_replay", "observed", replay_complete=True, input_replayed=False,
               final_marker=True)

    jobs = []
    try:
        build = start(owner_ids[0], "sup-build")
        sibling = start(owner_ids[1], "sup-sibling")
        complete = start(owner_ids[2], "sup-complete")
        timed = start(owner_ids[0], "sup-timeout", "--timeout", "0.4", descendant=True)
        require(not build["pty"]["supported"] and not build["pty"]["input_available"]
                and not build["pty"]["replay_available"], "Plain job offered PTY controls")
        offered = json.loads(cli("status", "--owner", owner_ids[0], "--job", build["job"],
                                 "--native-missing", "recent_output").stdout)
        require(offered == {"fallback_controls": ["recent_output"]},
                "A confirmed tail-only gap exposed other controls")
        report("supervisor_tail_only", "observed", **offered)
        for label in ("sup-build", "sup-sibling", "sup-timeout"):
            wait_for(lambda label=label: heartbeat(project, label) >= 0,
                     f"Supervised {label} did not start")
        owner_zero = json.loads(cli("list", "--owner", owner_ids[0]).stdout)["jobs"]
        owner_one = json.loads(cli("list", "--owner", owner_ids[1]).stdout)["jobs"]
        zero_ids = {row["job"] for row in owner_zero}
        require({build["job"], timed["job"]} <= zero_ids and sibling["job"] not in zero_ids,
                "Supervised owner listing missed or leaked jobs")
        require({row["job"] for row in owner_one} == {sibling["job"]},
                "Supervised sibling owner listing was not scoped")
        report("supervisor_owner_scope", "observed", owner_zero_count=len(owner_zero),
               owner_one_count=len(owner_one))

        denied = cli("cancel", "--owner", owner_ids[1], "--job", build["job"], ok=False)
        output_denied = cli("output", "--owner", owner_ids[1], "--job", build["job"], ok=False)
        require(denied.returncode == 3 and output_denied.returncode == 3 and not output_denied.stdout
                and status(owner_ids[0], build["job"])["active"],
                "Supervised cross-owner cancellation or output was not denied")
        report("supervisor_cross_owner_denied", "observed", exit=denied.returncode,
               output_exit=output_denied.returncode, target_active=True)

        # Fresh CLI processes recover both jobs using their persisted owner and job IDs.
        for owner, row, label in ((owner_ids[0], build, "sup-build"),
                                  (owner_ids[1], sibling, "sup-sibling")):
            job = row["job"]
            current = status(owner, job)
            require(current["owner"] == owner and current["job"] == job
                    and current["state"] == "running" and current["active"],
                    f"Supervised {label} was not rediscovered as running")
            recovered = recover_output(owner, job, label)
            after_read = heartbeat(project, label)
            wait_for(lambda: heartbeat(project, label) > after_read,
                     f"Supervised {label} stopped progressing after output recovery")
            report("supervisor_output_recovery", "observed", owner=owner, job=job, label=label,
                   state=current["state"], heartbeat_progressed_after_read=True,
                   tail_chars=len(recovered["output"]), truncated=recovered["truncated"])

        timed_before_build_cancel = heartbeat(project, "sup-timeout")
        cancelled = json.loads(cli("cancel", "--owner", owner_ids[0], "--job",
                                   build["job"], "--grace", "1").stdout)
        require(cancelled["outcome"] == "cancelled" and cancelled["signalled"]
                and not cancelled["restarted"], "Supervised build cancellation failed")
        require(worker_status(project, "sup-build") == "stopped",
                "Supervised build worker remained live after cancellation")
        after_cancel = heartbeat(project, "sup-sibling")
        wait_for(lambda: heartbeat(project, "sup-sibling") > after_cancel,
                 "Supervised build cancellation interrupted sibling")
        require(starts(project, "sup-build") == starts(project, "sup-sibling") == 1,
                "Supervised build cancellation caused a duplicate start")
        require(worker_status(project, "sup-timeout") == "active",
                "Supervised build cancellation stopped the same-owner job")
        wait_for(lambda: heartbeat(project, "sup-timeout") > timed_before_build_cancel,
                 "Supervised build cancellation stopped same-owner timeout worker progress")
        recover_output(owner_ids[0], build["job"], "sup-build")
        report("supervisor_cancel_scope", "observed", job=build["job"], sibling=sibling["job"],
               cancel_outcome=cancelled["outcome"], escalated=cancelled["escalated"],
               restarted=cancelled["restarted"],
               sibling_progressed=True, same_owner_timeout_progressed=True)

        # Replaying the owner-scoped cancellation is idempotent: no signal, no
        # restart, and neither sibling nor the same-owner timed job is affected.
        sibling_before_replay = heartbeat(project, "sup-sibling")
        timed_before_replay = heartbeat(project, "sup-timeout")
        replayed = json.loads(cli("cancel", "--owner", owner_ids[0], "--job",
                                  build["job"], "--grace", "1").stdout)
        require(replayed["outcome"] == "already_terminal" and not replayed["signalled"]
                and not replayed["escalated"] and not replayed["restarted"],
                "Replayed supervised cancellation was not a terminal no-op")
        replayed_status = status(owner_ids[0], build["job"])
        require(replayed_status["state"] == "cancelled" and not replayed_status["active"]
                and replayed_status["retry_allowed"]
                and starts(project, "sup-build") == 1
                and worker_status(project, "sup-build") == "stopped",
                "Replayed supervised cancellation changed the target")
        wait_for(lambda: heartbeat(project, "sup-sibling") > sibling_before_replay,
                 "Replayed supervised cancellation interrupted sibling")
        wait_for(lambda: heartbeat(project, "sup-timeout") > timed_before_replay,
                 "Replayed supervised cancellation interrupted same-owner timeout worker")
        denied_replay = cli("cancel", "--owner", owner_ids[1], "--job", build["job"], ok=False)
        require(denied_replay.returncode == 3 and not denied_replay.stdout
                and status(owner_ids[0], build["job"])["state"] == "cancelled",
                "Cross-owner replay of a terminal cancellation was not denied")
        report("supervisor_cancel_replay", "observed", job=build["job"],
               cancel_outcome=replayed["outcome"], signalled=replayed["signalled"],
               restarted=False, sibling_progressed=True, same_owner_timeout_progressed=True,
               cross_owner_denied_exit=denied_replay.returncode)

        (project / "sup-complete.finish").touch()
        wait_for(lambda: (project / "sup-complete.finished").exists(),
                 "Supervised completed fixture did not exit")
        completed = wait_status(owner_ids[2], complete["job"],
                                lambda row: row["state"] == "completed" and not row["active"],
                                "Supervised completed job did not report completion")
        completed_cancel = json.loads(cli("cancel", "--owner", owner_ids[2], "--job",
                                          complete["job"]).stdout)
        require(completed_cancel["outcome"] == "already_terminal"
                and not completed_cancel["signalled"] and not completed_cancel["restarted"],
                "Supervised completed cancellation was not a no-op")
        after_cancel = heartbeat(project, "sup-sibling")
        wait_for(lambda: heartbeat(project, "sup-sibling") > after_cancel,
                 "Supervised completed cancellation interrupted sibling")
        require(starts(project, "sup-complete") == 1,
                "Supervised completed job restarted on cancellation")
        report("supervisor_completed_cancel", "observed", job=complete["job"],
               cancel_outcome=completed_cancel["outcome"], exit_code=completed["exit_code"],
               restarted=False, sibling_progressed=True)

        timed_status = wait_status(
            owner_ids[0], timed["job"],
            lambda row: row["state"] == "timed_out" and row["active"],
            "Supervised timeout did not report an active process")
        require(timed_status["timed_out"] and not timed_status["retry_allowed"]
                and worker_status(project, "sup-timeout") == "active",
                "Supervised timeout did not block retry for a live worker")
        recover_output(owner_ids[0], timed["job"], "sup-timeout")
        before_timeout = heartbeat(project, "sup-timeout")
        wait_for(lambda: heartbeat(project, "sup-timeout") > before_timeout,
                 "Supervised timeout fixture did not remain active")
        report("supervisor_timeout_status", "observed", job=timed["job"],
               state=timed_status["state"], active=timed_status["active"],
               timed_out=timed_status["timed_out"], retry_allowed=timed_status["retry_allowed"],
               heartbeat_advancing=True)
        timed_cancel = json.loads(cli("cancel", "--owner", owner_ids[0], "--job",
                                      timed["job"], "--grace", "1").stdout)
        require(timed_cancel["outcome"] == "cancelled" and timed_cancel["signalled"]
                and not timed_cancel["restarted"], "Supervised timeout cancellation failed")
        require(not timed_cancel["job"]["active"] and timed_cancel["job"]["timed_out"]
                and timed_cancel["job"]["retry_allowed"],
                "Supervised timeout cancellation did not reconcile the active timeout")
        after_timeout = status(owner_ids[0], timed["job"])
        require(after_timeout["state"] == "cancelled" and after_timeout["timed_out"]
                and not after_timeout["active"] and after_timeout["retry_allowed"]
                and worker_status(project, "sup-timeout") == "stopped"
                and starts(project, "sup-timeout") == 1,
                "Supervised timeout did not stop cleanly without a blind retry")
        stopped_heartbeat = heartbeat(project, "sup-timeout")
        time.sleep(.7)
        require(heartbeat(project, "sup-timeout") == stopped_heartbeat,
                "Supervised timeout worker advanced after cancellation stopped it")
        after_cancel = heartbeat(project, "sup-sibling")
        wait_for(lambda: heartbeat(project, "sup-sibling") > after_cancel,
                 "Supervised timeout cancellation interrupted sibling")
        require(starts(project, "sup-sibling") == 1, "Supervised sibling restarted during timeout recovery")
        sibling_before_timeout_replay = heartbeat(project, "sup-sibling")
        completed_replay = json.loads(cli("cancel", "--owner", owner_ids[2], "--job",
                                          complete["job"]).stdout)
        require(completed_replay["outcome"] == "already_terminal"
                and not completed_replay["signalled"] and not completed_replay["escalated"]
                and not completed_replay["restarted"]
                and starts(project, "sup-complete") == 1,
                "Replayed completed cancellation was not a terminal no-op")
        timed_replayed = json.loads(cli("cancel", "--owner", owner_ids[0], "--job",
                                        timed["job"], "--grace", "1").stdout)
        require(timed_replayed["outcome"] == "already_terminal"
                and not timed_replayed["signalled"] and not timed_replayed["escalated"]
                and not timed_replayed["restarted"],
                "Replayed supervised timeout cancellation was not a terminal no-op")
        require(starts(project, "sup-timeout") == 1
                and worker_status(project, "sup-timeout") == "stopped"
                and starts(project, "sup-sibling") == 1,
                "Replayed supervised timeout cancellation restarted a worker")
        wait_for(lambda: heartbeat(project, "sup-sibling") > sibling_before_timeout_replay,
                 "Replayed supervised timeout cancellation interrupted sibling")
        report("supervisor_timeout_cancel", "observed", job=timed["job"],
               cancel_outcome=timed_cancel["outcome"], active=after_timeout["active"],
               timed_out=after_timeout["timed_out"], retry_allowed=after_timeout["retry_allowed"],
               restarted=False, sibling_progressed=True, replay_outcome=timed_replayed["outcome"],
               replay_restarted=False, replay_sibling_progressed=True,
               completed_replay_outcome=completed_replay["outcome"])
        exercise_pty()
    finally:
        for owner, job in jobs:
            cli("cancel", "--owner", owner, "--job", job, "--grace", "0.5", ok=False)
        for label in (*SUPERVISED_LABELS, *PTY_LABELS):
            (project / f"{label}.finish").touch()


def exercise(binary, api, project, env, model, abort_path):
    owner_ids = [create_session(api, title) for title in OWNERS]
    require(len(set(owner_ids)) == len(owner_ids), "Fixture owners collapsed into one session")
    gaps = []

    def abort_child(child):
        path = re.sub(r"\{[^}]+\}", child, abort_path)
        code, _ = api.request(path, method="POST")
        return code, path

    def observe_owner(term, probe, index):
        visible = term.see(OWNERS[index])
        code = term.child.poll()
        report(probe, "rendered" if visible else "client_exited" if code is not None else "owner_not_seen",
               owner=owner_ids[index], exit=code, terminal_tail=None if visible else term.diagnostic(api))
        if not visible:
            gaps.append(probe)
        return visible

    def start(index):
        label = LABELS[index]
        api.prompt(owner_ids[index], ROOT_PROMPTS[index])
        wait_for(lambda: heartbeat(project, label) >= 0, f"Native {label} descendant did not start")

    with tui(binary, api, owner_ids[0], project, env) as term:
        attached = observe_owner(term, "tui_attach", 0)
        if attached:
            for keys, name in ((b"\x02", "ctrl_b"), (b"\x1b", "escape"), (b"\x10", "ctrl_p")):
                try:
                    term.send(keys)
                    term.pump(1.2)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    report(name, "tui_closed")
                    break
                report(name, "screen_sample", labels=term.observed_controls())
        start(0)
    with tui(binary, api, owner_ids[1], project, env) as term:
        observe_owner(term, "tui_sibling_attach", 1)
        start(1)
        start(2)
    optional_snapshot(api, owner_ids, "started")
    (project / "completed.finish").touch()
    wait_for(lambda: (project / "completed.finished").exists(), "Completed fixture did not reach its exit marker")
    with tui(binary, api, owner_ids[1], project, env) as term:
        sibling_visible = observe_owner(term, "tui_sibling_reconnect", 1)
    with tui(binary, api, owner_ids[0], project, env) as term:
        visible = observe_owner(term, "tui_reconnect", 0)
        after_attach = {label: heartbeat(project, label) for label in LABELS[:2]}
        wait_for(lambda: all(heartbeat(project, label) > after_attach[label] for label in LABELS[:2]),
                 "An active fixture descendant did not continue after client reconnect")
        report("client_disconnect", "both_processes_still_progressing", owners=owner_ids[:2],
               tui_owner_rendered=visible, tui_sibling_owner_rendered=sibling_visible)
        children = [child_id(api, owner) for owner in owner_ids]
        bound = all(children) and len(set(children)) == len(children) and not set(children) & set(owner_ids)
        report("descendant_binding", "observed" if bound else "incomplete", owners=owner_ids, children=children)
        if not bound:
            gaps.append("descendant_binding")
        optional_snapshot(api, [*owner_ids, *(child for child in children if child)], "reattached")
        build, sibling, completed = children
        if bound:
            # Exercise direct attachment to the bound child, independently of
            # whether the parent TUI offers a child/job selector.
            code, row = api.request(f"/api/session/{build}")
            row = response_data(row)
            title = (row.get("title") if code == 200 and session_id(row) == build
                     and has_parent(row, owner_ids[0]) else None)
            rendered = False
            if isinstance(title, str) and title.strip() and title not in OWNERS:
                with tui(binary, api, build, project, env) as child_term:
                    rendered = child_term.see(title, seconds=4)
            report("tui_child_attach", "rendered" if rendered else "not_verified",
                   owner=owner_ids[0], child=build, title=title,
                   worker_status=worker_status(project, "build"))
            if not rendered:
                gaps.append("direct_child_attach")
        for label, owner, child in zip(LABELS[:2], owner_ids, children):
            transcript = history(api, child) if child else None
            after_snapshot = heartbeat(project, label)
            wait_for(lambda: heartbeat(project, label) > after_snapshot,
                     f"Native {label} did not progress after the active output snapshot", seconds=4)
            recent_seen = transcript is not None and f"442-RECENT-{label}" in json.dumps(transcript)
            report("recent_output_snapshot", "observed" if recent_seen else "not_observed", label=label,
                   owner=owner, child=child, history_readable=transcript is not None,
                   heartbeat_progressed_after_snapshot=True)
            if not recent_seen:
                gaps.append(f"active_output_{label}")
        turn_done = False
        if bound:
            try:
                wait_for(lambda: completed_turn(history(api, completed), "completed"),
                         "No successful idle child turn", seconds=8)
                turn_done = True
            except AssertionError:
                pass
        transcript = history(api, completed) if completed else None
        text = json.dumps(transcript)
        recent_seen = "442-RECENT-completed" in text
        done_seen = "442-DONE-completed" in text
        report("result_recovery", "observed" if recent_seen and done_seen else "not_observed",
               owner=owner_ids[2], child=completed, history_readable=transcript is not None,
               recent_output_in_child=recent_seen, done_output_in_child=done_seen, child_turn_completed=turn_done,
               markers_returned_to_model=model.shell_results.get("completed", []))
        if not (recent_seen and done_seen):
            gaps.append("result_recovery")
        optional_snapshot(api, owner_ids, "completed_fixture")
        # Never abort a parent or guess a child. Missing output is not evidence
        # that a bound child is still running (or that it finished).
        if bound and turn_done:
            code, path = abort_child(completed)
            before = {label: heartbeat(project, label) for label in LABELS[:2]}
            wait_for(lambda: all(heartbeat(project, label) > before[label] for label in before),
                     "Completed abort interrupted an active fixture")
            require(all(starts(project, label) == 1 for label in LABELS),
                    "Completed abort caused duplicate fixture starts")
            report("completed_child_abort", "sampled" if 200 <= code < 300 else "rejected_or_unavailable",
                   http=code, path=path, child=completed, active_fixtures_progressed=True, no_restart_sample=True)
            if not 200 <= code < 300:
                gaps.append("completed_child_abort_http")
        else:
            report("completed_child_abort", "not_exercised", reason="no verified completed child",
                   child=completed, binding_verified=bound)
            gaps.append("completed_child_abort")
        if bound:
            before = {label: heartbeat(project, label) for label in LABELS[:2]}
            wait_for(lambda: all(heartbeat(project, label) > before[label] for label in before),
                     "Active fixtures did not both progress before abort")
            require(worker_status(project, "build") == "active", "Native build was not live before abort")
            code, path = abort_child(build)
            time.sleep(1)
            last = {label: heartbeat(project, label) for label in LABELS[:2]}
            wait_for(lambda: heartbeat(project, "sibling") > last["sibling"], "Active build abort interrupted sibling")
            time.sleep(1.2)
            advancing = heartbeat(project, "build") > last["build"]
            target_status = worker_status(project, "build")
            report("active_child_abort", "rejected_or_unavailable" if not 200 <= code < 300 else
                   f"target_worker_{target_status}", http=code, path=path, child=build,
                   sibling=sibling, sibling_progressed=True, target_worker_status=target_status,
                   target_heartbeat_advancing=advancing)
            if advancing or target_status != "stopped" or not 200 <= code < 300:
                gaps.append("active_child_abort")
        else:
            report("active_child_abort", "not_exercised", reason="no unique verified owner binding")
            gaps.append("active_child_abort")
    supervised_scenario(owner_ids, project)
    if not timeout_probe(api, project, model):
        gaps.append("shell_timeout")
    native_pty = native_terminal_workflow(binary, api, project, env, model)
    if not native_pty:
        gaps.append("native_terminal_selector_input_replay")
    require(all(starts(project, label) == 1 for label in LABELS), "Fixture descendant started more than once")
    report("workflow", "gaps_observed" if gaps else "automated_checks_observed", gaps=gaps,
           not_exercised=["per_job_cancel", "unconsumed_job_state", "approval_control", "server_restart",
                          "older_server_presentation"])
    require(not any(probe.startswith("tui_") for probe in gaps), "Native TUI attach/reconnect was not verified")
    return gaps


def pty_receipt(project, label, rendered):
    """Corroborate a marker reported by the operator, not by terminal echo."""
    prefix = PTY_PREFIX[label]
    if not re.fullmatch(re.escape(prefix) + r"[0-9a-f]{16}", rendered):
        return False
    try:
        token = (project / f"{label}.token").read_text()
        if rendered != prefix + token or starts(project, label) != 1:
            return False
        if label.endswith("pty-input"):
            # Input is independent of whether the pane survives a client exit.
            return (project / f"{label}.received").read_text() == token
        return worker_status(project, label) == "active"
    except FileNotFoundError:
        return False


def native_terminal_list(api, owner):
    code, payload = api.request(f"/api/experimental/session/{owner}/terminal")
    if code == 404:
        return None
    rows = response_data(payload)
    require(code == 200 and isinstance(rows, list), f"Unexpected terminal list response: HTTP {code}")
    require(all(isinstance(row, dict) and row.get("sessionID") == owner for row in rows),
            "Terminal list returned a pane from a different owner")
    return rows


def native_terminal_workflow(binary, api, project, env, model):
    replay_title, input_title = "442 native replay owner", "442 native input owner"
    replay_owner, input_owner = (create_session(api, title) for title in (replay_title, input_title))
    replay_label, input_label = NATIVE_PTY_LABELS
    if native_terminal_list(api, replay_owner) is None:
        report("native_terminal_selector_input_replay", "owner_scoped_terminal_api_unavailable")
        return False

    def select(term, pane):
        term.send(b"\x18\x1b[B")  # Ctrl+X, Down: Select terminal.
        require(term.see("+ New terminal"), "Native terminal selector did not open")
        labels = ["".join(row).strip().lstrip("┃").strip() for row in term.screen.lines]
        require(pane["title"] in labels, "Native selector did not list the owner's terminal")
        term.send(b"\r")  # Select the sole running pane in this owner.

        def selector_closed():
            term.pump(.2)
            return term.screen.ready and not term.screen.contains("+ New terminal")

        wait_for(selector_closed, "Native terminal selector did not close", seconds=4)

    def prepare(term, title, owner):
        require(term.see(title), "Native terminal owner did not render")
        require(native_terminal_list(api, owner) == [], "Expected an owner with no preexisting panes")
        term.send(b"/terminal")
        require(term.see("New terminal"), "Native New terminal command was unavailable")
        term.send(b"\r")
        panes = wait_for(lambda: native_terminal_list(api, owner), "Native pane did not start")
        require(len(panes) == 1 and isinstance(panes[0].get("id"), str)
                and panes[0].get("status") == "running", "Native pane identity was ambiguous")
        select(term, panes[0])
        return panes[0]

    def marker(label):
        path = project / f"{label}.token"
        return PTY_PREFIX[label] + wait_for(path.read_text, "Native terminal worker did not start")

    with tui(binary, api, replay_owner, project, env) as term:
        replay_pane = prepare(term, replay_title, replay_owner)
        term.send(model.commands[replay_label].encode() + b"\r")
        replay_marker = marker(replay_label)
        require(term.see(replay_marker) and pty_receipt(project, replay_label, replay_marker),
                "Live native pane did not render the replay worker marker")

    with tui(binary, api, replay_owner, project, env) as term:
        require(term.see(replay_title), "Native replay owner did not render after reattachment")
        panes = native_terminal_list(api, replay_owner)
        require(panes and [pane["id"] for pane in panes] == [replay_pane["id"]],
                "Native terminal changed identity after client reattachment")
        select(term, replay_pane)
        require((term.screen.contains(replay_marker) or term.see(replay_marker, seconds=4))
                and pty_receipt(project, replay_label, replay_marker),
                "Selected native pane did not replay the live worker marker")
        report("native_terminal_replay", "observed", owner=replay_owner, pane=replay_pane["id"],
               selector_observed=True, client_reattached=True, worker_starts=1, input_replayed=False)

    with tui(binary, api, input_owner, project, env) as term:
        input_pane = prepare(term, input_title, input_owner)
        require(input_pane["id"] != replay_pane["id"], "Input and replay panes used the same ID")
        term.send(model.commands[input_label].encode() + b"\r")
        require(term.see("442-PTY-INPUT-READY"), "Native input worker did not render readiness")
        term.send(b"fixture-input\r")
        input_marker = marker(input_label)
        require(term.see(input_marker) and pty_receipt(project, input_label, input_marker),
                "Selected native pane did not deliver the input to its worker")
        require(pty_receipt(project, replay_label, replay_marker), "Input disturbed the separate replay worker")
        report("native_terminal_input", "observed", owner=input_owner, pane=input_pane["id"],
               selector_observed=True, worker_receipts=1, separate_replay_worker_active=True)
    return True


def replay_matches(previous, owner, pane, marker, attachment):
    return bool(previous and previous[:3] == (owner, pane, marker) and previous[3] < attachment)


def pty_read_until(master, marker, seconds=4):
    output = b""
    deadline = time.monotonic() + seconds
    while marker not in output and time.monotonic() < deadline:
        if not select.select([master], [], [], min(.1, max(0, deadline - time.monotonic())))[0]:
            continue
        try:
            chunk = os.read(master, 4096)
        except OSError as error:
            if error.errno == errno.EIO:
                break
            raise
        if not chunk:
            break
        output += chunk
    return output


@contextmanager
def disposable_pty_worker(project, label, env=None):
    require(label in PTY_LABELS, "Unknown PTY fixture label")
    master, slave = pty.openpty()
    try:
        with process([sys.executable, "-B", str(project / "fixture_build.py"), label],
                     cwd=project, env=env or os.environ, stdin=slave, stdout=slave) as child:
            os.close(slave)
            slave = None
            yield master, child
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)


def disposable_replay_for_owner(binary, api, owner, project, env, title, seconds=4):
    """Bounded real-TUI reconnect check; reports only what both PTYs observe."""
    label = "pty-replay"
    marker = None
    owner_before = owner_after = False

    with disposable_pty_worker(project, label, env) as (master, worker):
        try:
            ready = pty_read_until(master, PTY_PREFIX[label].encode())
            if ready:
                token = (project / f"{label}.token").read_text()
                marker = PTY_PREFIX[label] + token
                rendered = ready + pty_read_until(master, marker.encode(), seconds=1)
            marker_before = bool(marker and pty_receipt(project, label, marker)
                                 and marker.encode() in rendered)
            if marker_before:
                with tui(binary, api, owner, project, env) as term:
                    owner_before = term.see(title, seconds=seconds)
                with tui(binary, api, owner, project, env) as term:
                    owner_after = term.see(title, seconds=seconds)
            marker_after = bool(worker.poll() is None and marker
                                and pty_receipt(project, label, marker)
                                and starts(project, label) == 1)
            observed = owner_before and owner_after and marker_before and marker_after
            report("disposable_replay", "fixture_observed_native_unverified" if observed else "not_verified",
                   owner=owner, clients=["tui", "fixture_pty"], marker=marker,
                   native_pty_replay_verified=False,
                   owner_visible_before=owner_before, owner_visible_after=owner_after,
                   marker_before=marker_before, marker_after=marker_after,
                   starts=starts(project, label))
            return observed
        finally:
            (project / f"{label}.finish").touch()


def disposable_replay(binary, api, project, env, title):
    owner = create_session(api, title)
    return disposable_replay_for_owner(binary, api, owner, project, env, title)


def manual_worker_progress(project, label):
    before = heartbeat(project, label)
    if before < 0 or worker_status(project, label) != "active":
        return False
    time.sleep(1.2)
    return (not (project / f"{label}.finished").exists()
            and worker_status(project, label) == "active"
            and heartbeat(project, label) > before and starts(project, label) == 1)


def manual_active_output(api, project, owner, label):
    """Read only the bound child transcript; corroborate it with live progress."""
    child = child_id(api, owner)
    transcript = history(api, child) if child else None
    text = json.dumps(transcript, ensure_ascii=False)
    observed = (transcript is not None and f"442-RECENT-{label}" in text
                and manual_worker_progress(project, label))
    return observed, child, transcript is not None


def manual_replay_baseline(project, owner, owner_label, pane, marker, attachment):
    """Corroborate pane replay independently of the child transcript API."""
    if not pane or not pty_receipt(project, "pty-replay", marker):
        return None
    if not manual_worker_progress(project, owner_label):
        return None
    if pty_receipt(project, "pty-replay", marker):
        return owner, pane, marker, attachment
    return None


def manual_timeout(project, model):
    """Sample the exact fixture after an operator saw the timeout and before any retry."""
    before = heartbeat(project, "timeout")
    time.sleep(1.2)
    latest = heartbeat(project, "timeout")
    active = (model.timeout_returned and before >= 0 and latest > before
              and worker_status(project, "timeout") == "active"
              and starts(project, "timeout") == 1)
    return active, latest


def manual_timeout_reconnected(project, receipt, owner, attachment):
    if receipt is None:
        return False
    previous_owner, previous_attachment, previous_tick = receipt
    return (owner == previous_owner and attachment > previous_attachment
            and worker_status(project, "timeout") == "active"
            and starts(project, "timeout") == 1
            and heartbeat(project, "timeout") > previous_tick)


def manual_tui(binary, api, project, env, model):
    owner_ids = [create_session(api, title) for title in OWNERS]
    timeout_owner = create_session(api, "442 timeout owner")
    print("Use the #442 manual steps in docs/background_jobs.md. Fixture workspace:", project, flush=True)
    for index, (owner, title, prompt) in enumerate(zip(owner_ids, OWNERS, ROOT_PROMPTS), 1):
        print(f"{index}: {title} ({owner}); chat prompt: {prompt}", flush=True)
    print(f"4: 442 timeout owner ({timeout_owner}); use timeout-prompt at the launcher", flush=True)
    for label in PTY_LABELS:
        print(f"{label}: run once in a separate fixture pane: {model.commands[label]}", flush=True)
    current = 0
    owners = [*owner_ids, timeout_owner]
    replay = None
    cancel = None
    timeout_receipt = None
    timeout_prompted = False
    attachment = 0
    while True:
        owner = owners[current]
        with process(attach_command(binary, api, owner), cwd=project, env=env, own_session=False) as child:
            code = child.wait()
        attachment += 1
        report("manual_tui_exit", "observed" if code == 0 else "failed",
               owner=owner, exit=code, attachment=attachment)
        # Receipts are entered from the launcher, never sent to an unverified pane.
        choice = input("Enter: reattach; 1/2/3/4: switch; active-output: active transcript check; "
                       "timeout-prompt/timeout-before/timeout-after: timeout check; "
                       "replay-before/replay-after/input: PTY receipt; "
                       "cancel-before/cancel-after: worker check; q: finish: ").strip().lower()
        if choice == "q":
            return
        if choice in ("1", "2", "3", "4"):
            current = int(choice) - 1
        elif code != 0 and choice:
            report("manual_launcher_action", "not_verified", owner=owner, attachment=attachment,
                   action=choice, reason="tui_exit_nonzero", exit=code)
        elif choice == "active-output":
            label = LABELS[current] if current < len(LABELS) else None
            observed, child, readable = (manual_active_output(api, project, owner, label)
                                          if label else (False, None, False))
            report("manual_active_output", "observed" if observed else "not_verified",
                   owner=owner, child=child, attachment=attachment,
                   history_readable=readable, heartbeat_advancing=observed,
                   retry_issued=False)
        elif choice == "timeout-prompt":
            if owner != timeout_owner or timeout_prompted or starts(project, "timeout"):
                report("manual_timeout_prompt", "not_verified", owner=owner,
                       reason="wrong_owner_or_already_started", retry_issued=False)
                continue
            api.prompt(owner, "442-timeout")
            timeout_prompted = True
            report("manual_timeout_prompt", "observed", owner=owner, retry_issued=False)
        elif choice in ("timeout-before", "timeout-after"):
            if owner != timeout_owner or not timeout_prompted:
                report("manual_" + choice.replace("-", "_"), "not_verified",
                       owner=owner, attachment=attachment, reason="wrong_owner_or_no_prompt",
                       retry_issued=False)
                continue
            if choice == "timeout-before":
                if timeout_receipt is not None:
                    report("manual_timeout_active", "not_verified", owner=owner,
                           attachment=attachment, reason="baseline_already_recorded",
                           retry_issued=False)
                    continue
                wait_for(lambda: heartbeat(project, "timeout") >= 0,
                         "Timeout fixture never started")
                try:
                    wait_for(lambda: model.timeout_returned,
                             "No timeout in the correlated native tool result", seconds=8)
                except AssertionError:
                    pass
                active, first = manual_timeout(project, model)
                if active:
                    timeout_receipt = (owner, attachment, first)
                report("manual_timeout_active", "observed" if active else "not_verified",
                       owner=owner, attachment=attachment,
                       timeout_in_correlated_tool_result=model.timeout_returned,
                       process_status=worker_status(project, "timeout"),
                       heartbeat_advancing=active, retry_issued=False)
            else:
                valid = manual_timeout_reconnected(project, timeout_receipt, owner, attachment)
                report("manual_timeout_after", "observed" if valid else "not_verified",
                       owner=owner, attachment=attachment,
                       process_status=worker_status(project, "timeout"),
                       starts=starts(project, "timeout"), retry_issued=False)
        elif choice in ("replay-before", "replay-after", "input"):
            if choice == "replay-before" and replay is not None:
                report("manual_replay_before", "not_verified", owner=owner, attachment=attachment,
                       reason="baseline_already_recorded")
                continue
            pane = input("Native pane identifier or distinct selector label (blank if unavailable): ").strip()
            marker = input("Exact worker marker seen in pane output (blank if not seen): ").strip()
            if choice == "replay-before":
                owner_label = (*LABELS, "timeout")[current]
                replay = manual_replay_baseline(project, owner, owner_label, pane, marker, attachment)
                valid = replay is not None
            elif choice == "replay-after":
                valid = (replay_matches(replay, owner, pane, marker, attachment)
                         and pty_receipt(project, "pty-replay", marker))
                replay = None
            else:
                valid = bool(pane and pty_receipt(project, "pty-input", marker))
            report("manual_" + choice.replace("-", "_"),
                   "operator_report_corroborated" if valid else "not_verified",
                   owner=owner, attachment=attachment, pane=pane or None)
        elif choice == "cancel-before":
            # The operator must verify a scoped native control; the launcher never invokes it.
            job = input("Exact native build job ID shown under this owner (blank if unavailable): ").strip()
            child = child_id(api, owner) if current == 0 and job else None
            sibling = child_id(api, owner_ids[1]) if child else None
            valid = bool(child and sibling and child != sibling
                         and all(starts(project, label) == 1 and worker_status(project, label) == "active"
                                 for label in LABELS[:2]))
            cancel = (child, sibling, job, attachment) if valid else None
            report("manual_cancel_before", "workers_active" if valid else "not_verified", owner=owner,
                   child=child, sibling=sibling, operator_job=job or None, attachment=attachment)
        elif choice == "cancel-after":
            job = input("Exact native build job ID targeted (blank if no action was taken): ").strip()
            receipt_matches = (current == 0 and cancel and cancel[2] == job and attachment > cancel[3]
                               and (child_id(api, owner), child_id(api, owner_ids[1])) == cancel[:2])
            target = worker_status(project, "build")
            before = heartbeat(project, "sibling")
            time.sleep(1.1)
            progressed = heartbeat(project, "sibling") > before and worker_status(project, "sibling") == "active"
            no_restart = all(starts(project, label) == 1 for label in LABELS[:2])
            natural_exit = any((project / f"build.{suffix}").exists() for suffix in ("finished", "expired"))
            corroborated = receipt_matches and target == "stopped" and progressed and no_restart and not natural_exit
            report("manual_cancel_after", "operator_action_corroborated" if corroborated else "not_verified",
                   owner=owner, operator_job=job or None, attachment=attachment,
                   target_worker_status=target, sibling_progressed=progressed, no_restart_sample=no_restart,
                   fixture_completed_or_expired=natural_exit)
            cancel = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=os.environ.get("OPENCODE_TEST_BINARY") or shutil.which("opencode"))
    parser.add_argument("--expect-version", default=BASELINE, help="Exact baseline version; use 'any' for comparisons")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--inventory-only", action="store_true", help="Read capabilities without starting workers")
    mode.add_argument("--manual-tui", action="store_true", help="Attach the real TUI to your terminal; see the operator guide")
    mode.add_argument("--terminal-replay", action="store_true",
                      help="Run a bounded disposable PTY replay and TUI reconnect check without operator input")
    mode.add_argument("--suite", action="store_true", help="Run supported versions; inventory other versions only")
    parser.add_argument("--temp-parent", type=Path,
                        default=Path(os.environ.get("OPENCODE_442_TEMP_PARENT", "/tmp")),
                        help="Existing disposable parent outside the repository and personal profile")
    args = parser.parse_args()
    if not args.binary:
        parser.error("Supply --binary /path/to/opencode")
    binary = str(Path(args.binary).absolute())
    # Do not honor an inherited TMPDIR inside a repository or user profile.
    with tempfile.TemporaryDirectory(prefix="opencode-442-", dir=args.temp_parent) as tmp, \
            ThreadingHTTPServer(("127.0.0.1", 0), ScriptedModel) as model:
        root = Path(tmp).resolve()
        project = root / "project"
        password = secrets.token_urlsafe(24)
        config, env = fixture_profile(root, model.server_port, password)
        result = subprocess.run([binary, "--version"], cwd=project, env=env, capture_output=True,
                                text=True, check=True, timeout=15)
        banner = result.stdout.strip()
        version = canonical_version(banner)
        report("binary", "observed", binary=binary, version=version, version_banner=banner, model=config["model"],
               services=["isolated loopback OpenCode serve", "scripted loopback OpenAI-compatible provider"])
        require(args.suite or args.expect_version == "any" or canonical_version(args.expect_version) == version,
                f"Expected OpenCode {args.expect_version}; found {banner}")
        inventory_only = args.inventory_only or (args.suite and version not in SUPPORTED_VERSIONS)
        if args.suite and inventory_only:
            report("workflow", "not_exercised_outside_baseline_version", version=version)
        worker = project / "fixture_build.py"
        worker.write_text(WORKER)
        model.commands = {label: shlex.join([sys.executable, str(worker), label])
                          for label in (*LABELS, "timeout", *PTY_LABELS, *NATIVE_PTY_LABELS)}
        model.tool_names, model.shell_fields = set(), set()
        model.shell_results = {}
        model.timeout_fields = []
        model.timeout_field = None
        model.timeout_returned = False
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        api = LocalAPI(port, password)
        model_thread = Thread(target=model.serve_forever, daemon=True)
        model_thread.start()
        try:
            with (root / "server.log").open("wb") as log, process(
                [binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                cwd=project, env=env, stdin=subprocess.DEVNULL, stdout=log,
            ) as server:
                try:
                    wait_for(lambda: api.request("/api/session")[0] == 200, "OpenCode session API did not become ready")
                    abort_path = inventory(api)
                    unauthorized_code, _ = api.request("/api/session", authenticated=False)
                    report("unauthenticated_read", "response", http=unauthorized_code)
                    require(unauthorized_code in (401, 403), "Fixture session API did not deny unauthenticated access")
                    if args.manual_tui:
                        manual_tui(binary, api, project, env, model)
                    elif args.terminal_replay:
                        observed = disposable_replay(binary, api, project, env, OWNERS[0])
                        require(observed, "Disposable terminal replay could not verify owner and marker")
                    elif not inventory_only:
                        gaps = exercise(binary, api, project, env, model, abort_path)
                        report("scenario", "finished_with_native_gaps" if gaps else "finished_with_observations",
                               provider_tools=sorted(model.tool_names), shell_fields=sorted(model.shell_fields))
                except (AssertionError, URLError, TimeoutError) as error:
                    report("scenario", "failed", reason=str(error), server_exit=server.poll(),
                           provider_tools=sorted(model.tool_names),
                           fixture_starts={label: starts(project, label)
                                           for label in (*LABELS, "timeout", *SUPERVISED_LABELS, *NATIVE_PTY_LABELS)})
                    raise
                finally:
                    # Release only this fixture's own bounded workers, including on failed checks.
                    for label in (*LABELS, "timeout", *PTY_LABELS, *NATIVE_PTY_LABELS, *SUPERVISED_LABELS):
                        (project / f"{label}.finish").touch()
                    time.sleep(.6)
        finally:
            model.shutdown()
            model_thread.join(timeout=5)


if __name__ == "__main__":
    main()
