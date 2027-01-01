"""Live OpenCode CLI smoke test with a disposable terminal and loopback provider."""

import argparse
from collections import deque
from contextlib import contextmanager
import errno
import fcntl
import hashlib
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
from urllib.request import ProxyHandler, Request, build_opener

if __package__:
    from .mini_screen import COLUMNS, ROWS, MiniScreen
else:
    from mini_screen import COLUMNS, ROWS, MiniScreen

HERE = Path(__file__).resolve().parent
MANAGED = Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode"
ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\].*?(?:\x07|\x1b\\)", re.S)
MINI_READ_TAIL = 8
PTY_READ_SIZE = 65536
CURSOR_QUERY = b"\x1b[6n"
DIAGNOSTIC_EDIT = "In test_export.py replace only the expected header 'date' with 'utc_date'."
DIAGNOSTIC_PROMPT = (
    DIAGNOSTIC_EDIT + "\nTraceback (most recent call last):\n"
    + '  File "exports.py", line 71, in emit\n    return self.child.emit(row)\n' * 64
    + "AssertionError: utc_date != date"
)


# Tokens are per process so a different concurrent session cannot satisfy this one.
ALPHA, BETA = ("alpha-" + secrets.token_hex(4), "beta-" + secrets.token_hex(4))
FIRST, SECOND = ("ORCHID" + secrets.token_hex(4), "COBALT" + secrets.token_hex(4))
KEY = "ux-fixture-" + secrets.token_hex(8)


def user_text(content):
    if isinstance(content, list):
        return "".join(part["text"] for part in content if part.get("type") == "text").strip()
    return content.strip() if isinstance(content, str) else ""


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if getattr(self, "path", "") == "/v1/systemone":
            state = json.dumps(data["state"])
            diagnostic = (isinstance(data["state"], str)
                          and data["state"].startswith(DIAGNOSTIC_EDIT))
            if getattr(self.server, "assignment_routing", False):
                from assignment_rubric import question
                if data["questions"] != {"tier": question(data["state"] != "beta-prior")}:
                    return self.send_error(400)
                if data["state"] in ("alpha-isolation", "beta-isolation", "beta-plan", "beta-prior", "resume-now"):
                    self.server.isolation_votes.append(data["state"])
                if diagnostic:
                    if (len(data["state"]) > 2400
                            or not data["state"].endswith("AssertionError: utc_date != date")):
                        return self.send_error(400)
                    self.server.isolation_votes.append("diagnostic")
                if re.fullmatch(r"(alpha|beta)-[a-f0-9]{8}", data["state"]):
                    self.server.votes.append(data["state"].split("-")[0])
            if "probe_" in state:
                # Require native fallback to the configured default during classifier outage.
                (self.server.directory / "classifier-outage").touch()
                return self.send_error(503)
            tier = "REASONING" if data["state"] == "beta-plan" else (
                "COMPLEX" if "beta-" in state or (
                    diagnostic and data["state"].count('File "exports.py"') > 1)
                else "SIMPLE")
            if data["state"] == "resume-now":
                tier = "RESUME"
            answer = {"type": "choice", "choice": tier, "confidence": 1.0,
                      "probabilities": {t: float(t == tier) for t in data["questions"]["tier"]["criteria"]}}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"answers": {"tier": answer}}).encode())
            return
        users = [user_text(m["content"]) for m in data["messages"] if m["role"] == "user"]
        # Background-result wrappers carry child output, not a fresh parent assignment.
        prompt = next((text for text in reversed(users)
                       if not re.match(r'\s*<background-result\b', text)), "")
        authorized = self.headers.get("Authorization") == "Bearer " + KEY
        answer = "Fixture title"
        first, second, alpha, beta = FIRST, SECOND, ALPHA, BETA
        streamed = False
        directory = getattr(self.server, "directory", None)
        read_profile = False
        if directory:
            # Only the fixture knows the upstream credential. A direct connection
            # or a wrong model must never produce a passing response.
            if not authorized or data.get("model") not in ("fixture-light", "fixture-deep") or self.path != "/v1/chat/completions":
                return self.send_error(403)
            if (prompt in ("alpha-isolation", "beta-isolation", "beta-plan", "resume-now")
                    or prompt.startswith(DIAGNOSTIC_EDIT)):
                self.server.isolation_models.append(data["model"])
            match = re.fullmatch(r"(?:alpha|beta|direct)-[a-f0-9]{8}", prompt)
            if match:
                expected = "fixture-light" if prompt.startswith("alpha-") else "fixture-deep"
                if data["model"] != expected:
                    return self.send_error(400, "Unexpected complexity tier")
                (directory / (prompt + ".effort")).write_text(str(data.get("reasoning_effort", "absent")))
                descriptor = directory / prompt
                if not descriptor.is_file():
                    return self.send_error(400)
                first, second, alpha, beta, streamed = json.loads(descriptor.read_text())
                if self.server.assignment_routing and prompt == alpha:
                    read_profile = data["messages"][-1]["role"] != "tool"
                    if not read_profile and alpha not in user_text(data["messages"][-1]["content"]):
                        return self.send_error(400, "Expected the native read result")
            else:
                alpha = beta = None
            with (directory / "requests").open("a") as record:
                if not read_profile:
                    record.write((prompt if match else "background") + "\n")
        for marker, reply in ((alpha, first), (beta, second)):
            # Title generation embeds the first prompt in a longer instruction.
            # Never let the title display (or count as) the assistant reply.
            if marker == prompt and not read_profile:
                history = [(m["role"], user_text(m.get("content"))) for m in data["messages"]
                           if m["role"] in ("user", "assistant") and not m.get("tool_calls")]
                valid = marker == alpha or history[-3:] == [("user", alpha), ("assistant", first), ("user", beta)]
                self.server.calls.append((data["model"], reply, valid, authorized))
                if not valid and directory:
                    return self.send_error(400)
                if valid:
                    answer = reply
        if getattr(self.server, "probe", False):
            self.server.posts.append(self.path)
        match = re.search(r"probe_[a-f0-9]{12}", prompt)
        if match:
            if directory and data["model"] != "fixture-light":
                return self.send_error(400, "Expected classifier fallback")
            self.server.calls.append((self.path, data["model"], authorized))
            answer = match.group()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        # Keep the immediate startup scenario and exercise separate role,
        # content and completion frames in the streaming scenario.
        completion_id = "chatcmpl-" + secrets.token_hex(10)
        visible = answer in (first, second)
        streamed = visible and streamed
        deltas = (({"role": "assistant", "content": answer}, None), ({}, "stop"))
        if read_profile:
            read = next(t["function"] for t in data["tools"] if t["function"]["name"] == "read")
            key = "filePath" if "filePath" in read["parameters"]["properties"] else "path"
            call = {"index": 0, "type": "function", "id": "call_profile",
                    "function": {"name": "read", "arguments": json.dumps({key: "profile.txt"})}}
            deltas = (({"role": "assistant", "tool_calls": [call]}, None), ({}, "tool_calls"))
        elif streamed:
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


def mini_diagnostics(root, marker):
    """Summarize the synthetic session without exposing raw traces or accepting a hidden reply."""
    received = False
    commits = {}
    for path in (root / "data/opencode/log/direct").glob("*.jsonl"):
        for line in path.read_bytes().splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue  # A write can still be in progress.
            data = event.get("data")
            if not isinstance(data, dict):
                continue
            if event.get("type") == "recv.event" and data.get("type") == "session.text.ended":
                received |= data.get("data", {}).get("text") == marker
            if event.get("type") == "ui.commit" and data.get("kind") == "assistant":
                key = (data.get("messageID"), data.get("partID"))
                commits[key] = commits.get(key, "") + data.get("text", "")
    return f"mini text received={received}, assistant UI commit={marker in commits.values()}"


def mini_summary(model):
    return rb"(?<!\w)" + re.escape(model) + rb"\s+\xc2\xb7\s+[0-9]+"


def mini_turn_complete(visible: bytes, marker: bytes, model: bytes = b"Work") -> bool:
    """Check ANSI-stripped bytes using a marker unique to the current turn."""
    if not marker or not model:
        return False
    _, found, tail = visible.rpartition(marker)
    if not found:
        return False
    return re.search(mini_summary(model), tail) is not None


def terminal(command, root, env, calls, *, turns=None, display_model="Work", capture_screen=False, project=None):
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        child = subprocess.Popen(command, cwd=project or root / "project", env=env,
                                 stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    finally:
        os.close(slave)

    raw = bytearray()
    cursor_scan = 0
    cursor_screen = MiniScreen()
    screen_offset = 0

    def expect(marker, *, turn_number=0):
        nonlocal cursor_scan, screen_offset
        ready = turn_number == 0
        start = time.monotonic()
        started_ms = time.time_ns() // 1_000_000
        deadline = start + 45
        offset = len(raw)
        reads = 0
        cursor_queries = cursor_responses = 0
        read_tail = deque(maxlen=MINI_READ_TAIL) if "mini" in command and turns is None else None
        replay_ends = [] if read_tail is not None and not ready else None
        eof = False

        def answer_cursor_queries():
            nonlocal cursor_scan, screen_offset, cursor_queries, cursor_responses
            while True:
                request = raw.find(CURSOR_QUERY, cursor_scan)
                if request < 0:
                    cursor_scan = max(cursor_scan, len(raw) - (len(CURSOR_QUERY) - 1))
                    break
                end = request + len(CURSOR_QUERY)
                if screen_offset < end:
                    cursor_screen.feed(bytes(raw[screen_offset:end]))
                    screen_offset = end
                row = min(ROWS, cursor_screen.row + 1)
                column = min(COLUMNS, cursor_screen.column + 1)
                cursor_queries += 1
                os.write(master, f"\x1b[{row};{column}R".encode())
                cursor_responses += 1
                cursor_scan = end
            if screen_offset < len(raw):
                cursor_screen.feed(bytes(raw[screen_offset:]))
                screen_offset = len(raw)

        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.2)[0]:
                if child.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, PTY_READ_SIZE)
            except OSError as exc:
                if exc.errno != errno.EIO or "mini" not in command:
                    raise
                # Some PTYs signal a closed slave with EIO rather than empty bytes.
                chunk = b""
            if not chunk:
                eof = True
                break
            reads += 1
            if read_tail is not None:
                read_tail.append((int((time.monotonic() - start) * 1000), len(chunk)))
            raw.extend(chunk)
            if replay_ends is not None:
                replay_ends.append(len(raw))
            answer_cursor_queries()
            visible = ANSI.sub(b"", raw)
            if "mini" in command and not ready:
                if mini_turn_complete(visible, marker, display_model.encode()):
                    return
            elif marker in visible:
                return
        if turns is not None and project is None:
            raise AssertionError("Live mini did not display the expected " + ("model" if ready else "reply and summary"))
        elapsed_ms = int((time.monotonic() - start) * 1000)
        trace = mini_diagnostics(root, marker.decode()) if "mini" in command else ""
        observed = calls
        if isinstance(calls, Path):
            observed = [line for line in calls.read_text().splitlines() if line in (ALPHA, BETA)]
        if "mini" in command:
            # Keep only counts and timing, not the bytes read from the PTY.
            # A trace commit alone can never pass.
            turn = raw[offset:]
            stripped = ANSI.sub(b"", turn)
            before, found, after = stripped.rpartition(marker)
            summary = mini_summary(display_model.encode())
            frame = dict(started_ms=started_ms, elapsed_ms=elapsed_ms,
                         reads=reads, eof=int(eof), raw_bytes=len(turn), stripped_bytes=len(stripped),
                         raw_hits=turn.count(marker), stripped_hits=stripped.count(marker),
                         prior_summaries=len(re.findall(summary, before if found else stripped)),
                         later_summaries=len(re.findall(summary, after)) if found else 0,
                         cursor_queries=cursor_queries, cursor_responses=cursor_responses,
                         rows=ROWS, columns=COLUMNS, turn=turn_number, read_tail=list(read_tail))
            if replay_ends is not None:
                # Replay only on failure: a diff can assemble a marker from
                # cells written in separate updates. This does not change the verdict.
                screen = MiniScreen()
                screen.feed(raw[:offset])
                seen, begin = False, offset
                for end in replay_ends:
                    seen |= screen.feed(raw[begin:end], marker.decode())
                    begin = end
                frame["screen_reply_seen"] = seen
            print("MINI_FRAME " + json.dumps(frame), flush=True)
            missing = "turn summary after" if found else "visible reply"
            raise AssertionError(f"Missing {missing} {marker!r}; exit={child.poll()}; calls={observed}; {trace}")
        decoded = ANSI.sub(b"", raw).decode(errors="replace")
        missing = "turn summary after" if marker.decode() in decoded else "visible reply"
        raise AssertionError(f"Missing {missing} {marker!r}; exit={child.poll()}; calls={observed}; {trace} "
                             f"terminal start: {decoded[:4000]!r}; terminal end: {decoded[-8000:]!r}")

    def submit(text):
        os.write(master, text.encode())
        time.sleep(0.15)
        os.write(master, b"\r")

    try:
        if "--prompt" not in command:
            # The TUI discovers ambient providers before the configured model
            # is ready. Wait for the configured display name before typing.
            expect(display_model.encode())
        for index, (prompt, marker) in enumerate(turns or [(ALPHA, FIRST), (BETA, SECOND)]):
            if index or "--prompt" not in command:
                submit(prompt)
            expect(marker.encode() if isinstance(marker, str) else marker, turn_number=index + 1)
        if capture_screen:
            return "\n".join("".join(row).rstrip() for row in cursor_screen.lines).strip()
    finally:
        os.close(master)
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def check_pin_isolation(server, endpoint, token):
    """A foreign or absent OpenCode ID must not replay the first session's deep pin."""
    server.isolation_votes, server.isolation_models = [], []
    client = build_opener(ProxyHandler({}))
    tool = [{"role": "assistant", "tool_calls": [{"id": "t", "type": "function",
             "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t", "content": "fixture"}]
    subagent = [
        {"role": "assistant", "tool_calls": [{"id": "t2", "type": "function",
         "function": {"name": "subagent", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t2",
         "content": "The subagent is working in the background (sessionID: ses_ABC)."},
        {"role": "user", "content": '<background-result kind="subagent" sessionID="ses_ABC" '
         'state="completed" description="Check">\nalpha-isolation\n</background-result>'},
    ]
    plan = [{"role": "user", "content": "beta-plan"},
            {"role": "assistant", "content": "Use the approved plan."}]
    # Interleave two assignments in ses_one. A returning tool must retain
    # its own assignment even when the latest vote differs.
    for session, prompt, suffix, *prefix in (
        ("ses_one", "beta-isolation", []),
        ("ses_two", "alpha-isolation", tool),
        (None, "alpha-isolation", tool),
        ("ses_one", "alpha-isolation", []),
        # A tool continuation reuses its tier even when header casing changes.
        ("ses_one", "beta-isolation", tool, "X-OpenCode-Session-ID"),
        ("ses_three", "resume-now", []),
        # A correlated background result must not replace the parent's assignment.
        ("ses_four", "beta-isolation", subagent), ("ses_four", "alpha-isolation", []),
        # An ordinary assignment after higher planning starts fresh; its normal
        # tool continuation keeps the ordinary tier rather than the plan's.
        ("ses_five", "beta-plan", []),
        ("ses_five", "alpha-isolation", [], *plan),
        ("ses_five", "alpha-isolation", tool, *plan),
        ("ses_six", DIAGNOSTIC_PROMPT, []),
    ):
        header = prefix.pop(0) if prefix and isinstance(prefix[0], str) else "x-opencode-session-id"
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json", "x-session-id": "ses_one",
                   "X-Stack-Assignment": "spoofed"}
        if session:
            headers[header] = session
        messages = [*prefix, {"role": "user", "content": prompt}, *suffix]
        if prompt == "resume-now":
            messages[:0] = [{"role": "user", "content": "beta-prior"}, {"role": "assistant", "content": "Ready?"}]
        body = json.dumps({"model": "auto", "stream": True, "messages": messages}).encode()
        with client.open(Request(endpoint + "/chat/completions", body, headers), timeout=15) as response:
            response.read()
    if (server.isolation_votes != ["beta-isolation", "alpha-isolation", "alpha-isolation",
                                  "alpha-isolation", "resume-now", "beta-prior",
                                  "beta-isolation", "alpha-isolation",
                                  "beta-plan", "alpha-isolation", "diagnostic"]
            or server.isolation_models != ["fixture-deep", "fixture-light", "fixture-light",
                                          "fixture-light", "fixture-deep", "fixture-deep",
                                          "fixture-deep", "fixture-light",
                                          "fixture-deep", "fixture-light", "fixture-light",
                                          "fixture-light"]):
        raise AssertionError((server.isolation_votes, server.isolation_models))


@contextmanager
def gateway_session(provider=Provider, *, assignment_routing=False, effort_routing=False):
    if __package__:
        from .fixture_proxy import proxy
    else:
        from fixture_proxy import proxy
    with tempfile.TemporaryDirectory(prefix="opencode-gateway-") as tmp, ThreadingHTTPServer(
            ("127.0.0.1", 0), provider) as server:
        root = Path(tmp)
        server.directory = root
        server.calls = []
        (root / "requests").touch()
        upstream = f"http://127.0.0.1:{server.server_port}/v1"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            server.assignment_routing = assignment_routing
            server.votes = []
            with proxy(root, upstream, KEY, assignment_routing=assignment_routing,
                       effort_routing=effort_routing) as (endpoint, token):
                (root / "identity").write_bytes(hashlib.sha256((endpoint + token).encode()).digest())
                if assignment_routing:
                    check_pin_isolation(server, endpoint, token)
                yield {"OPENCODE_FIXTURE_GATEWAY": endpoint, "OPENCODE_FIXTURE_KEY": token,
                       "OPENCODE_FIXTURE_READ": "1" if assignment_routing else "",
                       "OPENCODE_FIXTURE_EFFORT": "1" if effort_routing else "",
                       "OPENCODE_FIXTURE_DIR": str(root)}
                if assignment_routing:
                    if server.votes != ["alpha", "beta"]:
                        raise AssertionError(f"Expected one decision per new assignment, got {server.votes}")
        finally:
            server.shutdown()


def run(binary, mode, generated=False, effort_routing=False):
    if "OPENCODE_FIXTURE_GATEWAY" not in os.environ:
        with gateway_session(effort_routing=effort_routing) as gateway:
            return run_client(binary, mode, generated, gateway)
    configured = os.environ.get("OPENCODE_FIXTURE_EFFORT") == "1"
    if effort_routing and not configured:
        raise ValueError("Expected a fixture gateway configured with effort routing")
    return run_client(binary, mode, generated, os.environ)


def terminal_flags(mode):
    flags = ["--standalone"]
    if mode in ("mini", "mini-stream"):
        flags.insert(0, "mini")
    # The 2.6.6 TUI rejects --model; use the configured default.
    if mode != "interactive":
        flags.extend(["--prompt", ALPHA])
    return flags


def run_client(binary, mode, generated, gateway):
    endpoint = gateway["OPENCODE_FIXTURE_GATEWAY"]
    if not re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]+/v1", endpoint):
        raise ValueError("Expected a temporary loopback gateway")
    directory = Path(gateway["OPENCODE_FIXTURE_DIR"])
    identity = hashlib.sha256((endpoint + gateway["OPENCODE_FIXTURE_KEY"]).encode()).digest()
    if (directory / "identity").read_bytes() != identity:
        raise ValueError("Mismatched temporary gateway")
    effort_routing = gateway.get("OPENCODE_FIXTURE_EFFORT") == "1"
    requests = directory / "requests"
    if mode == "probe":
        before = len(requests.read_text().splitlines())
        subprocess.run([sys.executable, "-B", HERE / "hosted_probe.py", "--binary", binary,
                        "--endpoint", endpoint, "--model", "work", "--key-env", "FIXTURE_KEY"],
                       env={"PATH": os.environ["PATH"], "FIXTURE_KEY": gateway["OPENCODE_FIXTURE_KEY"]},
                       check=True, timeout=60)
        if len(requests.read_text().splitlines()) != before + 1:
            raise AssertionError("Expected one upstream request through LiteLLM")
        if not (directory / "classifier-outage").exists():
            raise AssertionError("Probe did not exercise a classifier outage")
        print("Verified one LiteLLM request and recovery from classifier outage")
        return
    with tempfile.TemporaryDirectory(prefix="opencode-ux-") as tmp:
        root = Path(tmp)
        env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "TERM": "xterm-256color",
               "LANG": "en_US.UTF-8", "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"]}
        for name in ("config", "data", "cache", "state"):
            env[f"XDG_{name.upper()}_HOME"] = str(root / name)
        for name in ("home", "config/opencode", "project", "data", "cache", "state"):
            (root / name).mkdir(parents=True)
        if generated:
            home = root / "home"
            target = home / ".config/opencode/opencode.json"
            if mode == "tui":
                original = b'{"enabled_providers":["local-gateway"]}\n'
            elif mode == "run":
                original = b'{"enabled_providers":["local-gateway"],"custom":{"keep":true}}\n'
            else:
                original = None
            if original:
                target.parent.mkdir(parents=True)
                denied = [
                    (b'{"enabled_providers":["other"]}', b"enabled_providers"),
                    (b'{"providers":{"local-gateway":{"models":{"auto":null}}}}', b"local-gateway/auto"),
                ]
                denied.extend((json.dumps(case).encode(), b"variants") for case in (
                    {"providers": {"local-gateway": {"models": {
                        "auto": {"name": "Auto", "variants": [{"id": "turbo", "body": {}}]},
                        "work": {"name": "Work"}}}}},
                    {"providers": {"local-gateway": {"models": {
                        "auto": {"name": "Auto"},
                        "work": {"name": "Work"},
                        "light": {"name": "Light", "variants": [
                            {"id": "low", "body": {"reasoning_effort": "high"}}]}}}}},
                    {"providers": {"local-gateway": {"models": {
                        "auto": {"name": "Auto", "variants": [
                            {"id": "low", "body": {}}, {"id": "low", "body": {}}]},
                        "work": {"name": "Work"}}}}},
                    {"providers": {"local-gateway": {"models": {
                        "auto": {"name": "Auto", "variants": [
                            {"id": "max", "body": {"reasoning_effort": "max"}}]},
                        "work": {"name": "Work"}}}}},
                ))
                for denied_config, reason in denied:
                    target.write_bytes(denied_config)
                    for action in ("preview", "apply"):
                        result = subprocess.run([sys.executable, "-B", HERE.parent / "migrate_profile.py",
                                                 action, "--home", home, "--profile", directory / "opencode.json"],
                                                capture_output=True, timeout=15)
                        assert result.returncode != 0 and reason in result.stderr, (action, result.stderr)
                        assert target.read_bytes() == denied_config
                        assert not (target.parent / ".opencode-stack-migration.json").exists()
                if mode == "run":
                    conflicting = json.dumps({
                        "compaction": {"auto": False, "buffer": "20%"},
                        "providers": {"local-gateway": {"models": {
                            "auto": {"name": "Auto", "limit": {"context": 999999}},
                            "work": {"name": "Work"},
                        }}},
                    }).encode()
                    target.write_bytes(conflicting)
                    result = subprocess.run([sys.executable, "-B", HERE.parent / "migrate_profile.py",
                                             "apply", "--home", home, "--profile", directory / "opencode.json"],
                                            capture_output=True, timeout=15)
                    assert result.returncode == 0, result.stderr
                    for path in (b"compaction.auto", b"compaction.buffer",
                                 b"providers.local-gateway.models.auto.limit.context"):
                        assert b"Conflict retained: " + path in result.stdout, result.stdout
                    retained = json.loads(target.read_text())
                    assert retained["compaction"]["auto"] is False
                    assert retained["compaction"]["buffer"] == "20%"
                    assert retained["providers"]["local-gateway"]["models"]["auto"]["limit"]["context"] == 999999
                    result = subprocess.run([sys.executable, "-B", HERE.parent / "migrate_profile.py",
                                             "rollback", "--home", home], capture_output=True, timeout=15)
                    assert result.returncode == 0, result.stderr
                    assert target.read_bytes() == conflicting
                target.write_bytes(original)

            def migrate(action):
                subprocess.run([sys.executable, "-B", HERE.parent / "migrate_profile.py", action,
                                "--home", home, "--profile", directory / "opencode.json"], check=True)
            migrate("apply")
            migrate("apply")
            config = json.loads(target.read_text())
            models = config["providers"]["local-gateway"]["models"]
            for alias in ("auto", "work", "light"):
                assert [variant["id"] for variant in models[alias]["variants"]] == ["low", "high"]
            assert [variant["id"] for variant in models["deep"]["variants"]] == ["low", "medium", "high"]
            if original:
                assert config["enabled_providers"] == ["local-gateway"]
                # A contradictory backup must never remove an existing client.
                backup = target.parent / ".opencode-stack-migration.json"
                valid, installed = backup.read_bytes(), target.read_bytes()
                damaged = json.dumps(dict(json.loads(valid), existed=False)).encode()
                backup.write_bytes(damaged)
                result = subprocess.run([sys.executable, "-B", HERE.parent / "migrate_profile.py",
                                         "rollback", "--home", home], capture_output=True, timeout=15)
                assert result.returncode != 0 and b"Backup contains prior data" in result.stderr, result.stderr
                assert backup.read_bytes() == damaged and target.read_bytes() == installed
                backup.write_bytes(valid)
                # Drift after migration must not overwrite an edited variant list.
                changed = json.loads(installed)
                changed["providers"]["local-gateway"]["models"]["auto"]["variants"] = [
                    {"id": "turbo", "body": {}}]
                target.write_text(json.dumps(changed))
                drifted = target.read_bytes()
                result = subprocess.run([sys.executable, "-B", HERE.parent / "migrate_profile.py",
                                         "rollback", "--home", home], capture_output=True, timeout=15)
                assert result.returncode != 0 and b"Profile changed since migration" in result.stderr, result.stderr
                assert target.read_bytes() == drifted and backup.read_bytes() == valid
                target.write_bytes(installed)
        else:
            config = json.loads((HERE / "opencode.json").read_text())
        provider = config["providers"]["local-gateway"]
        alias = config["model"].removeprefix("local-gateway/")
        if config["model"] != "local-gateway/auto" or not {"auto", "work"} <= provider["models"].keys():
            raise AssertionError("Expected auto default with legacy work support")
        if generated and mode == "tui":
            alias = "work"
            config["model"] = "local-gateway/work"
        # Isolate the adapter from real connectors, instructions, plugins and credentials.
        provider["settings"] = {"baseURL": endpoint,
                                "apiKey": "{env:OPENCODE_GATEWAY_KEY}"}
        config = {"model": config["model"], "enabled_providers": config.get("enabled_providers", ["local-gateway"]),
                  "providers": {"local-gateway": provider},
                  "policies": config.get("policies", [])}
        if generated:
            # Keep the migrated settings, overriding only the disposable endpoint and test alias.
            config = {**json.loads(target.read_text()), **config}
        (root / "config/opencode/opencode.json").write_text(json.dumps(config))
        # Keep built-in free models and external catalog refreshes out of the
        # synthetic provider roster, including during concurrent cold starts.
        env["OPENCODE_DISABLE_FREE_MODELS"] = "1"
        env["OPENCODE_DISABLE_MODELS_FETCH"] = "1"
        env["OPENCODE_CONFIG"] = str(root / "config/opencode/opencode.json")
        if generated:
            probe = subprocess.run([sys.executable, "-B", HERE.parent / "check_install.py",
                                    "--client", env["OPENCODE_CONFIG"], "--port", endpoint.split(":")[-1].split("/")[0]],
                                   capture_output=True, env=env, timeout=15)
            if mode == "tui":
                assert probe.returncode == 1 and b"Expected local-gateway/auto" in probe.stderr, probe.stderr
            else:
                assert probe.returncode == 0 and b"auto and work" in probe.stdout, probe.stderr
        if mode in ("mini", "mini-stream"):
            env["OPENCODE_DIRECT_TRACE"] = "1"
        if mode == "mini-stream":
            # OpenCode buffers assistant text until step completion with
            # tools hidden. Also exercise live deltas in the streamed case.
            env["OPENCODE_CLI_CONFIG_CONTENT"] = json.dumps({"mini": {"tools": "show"}})
        if gateway.get("OPENCODE_FIXTURE_READ"):
            (root / "project/profile.txt").write_text(ALPHA)
        for prompt in (ALPHA, BETA):
            (directory / prompt).write_text(json.dumps([FIRST, SECOND, ALPHA, BETA, mode == "mini-stream"]))
        cmd = [str(binary)]
        opts = dict(cwd=root / "project", env=env, capture_output=True, timeout=25)
        print(subprocess.run(cmd + ["--version"], **opts).stdout.decode().strip(), mode, flush=True)
        if mode == "run":
            for args, marker in [([ALPHA], FIRST.encode()), (["--continue", BETA], SECOND.encode())]:
                result = subprocess.run(cmd + ["run", "--standalone"] + args, **opts)
                if result.returncode or marker not in result.stdout + result.stderr:
                    raise AssertionError((result.returncode, result.stdout[-500:], result.stderr[-500:]))
        else:
            terminal(cmd + terminal_flags(mode), root, env, requests,
                     display_model=provider["models"][alias]["name"])
        direct = "direct-" + secrets.token_hex(4)
        expected = [ALPHA, BETA]
        if generated and mode == "run":
            models = provider["models"]
            assert config.get("custom") == {"keep": True}
            assert config["compaction"]["buffer"] == "30%"
            assert config["compaction"]["auto"] is True
            assert models["auto"]["limit"] == {"context": 256000, "input": 256000, "output": 32000}
            assert models["work"]["limit"] == models["auto"]["limit"]
            assert [v["id"] for v in models["auto"]["variants"]] == ["low", "high"]
            # Both reachable deployments keep the provider default when no
            # variant is selected, unless opt-in automatic selection runs.
            automatic = "low" if effort_routing else "absent"
            assert (directory / (ALPHA + ".effort")).read_text() == automatic
            assert (directory / (BETA + ".effort")).read_text() == automatic
            for level in ("low", "high"):
                result = subprocess.run(cmd + ["run", "--standalone", "-m", "local-gateway/auto#" + level, ALPHA], **opts)
                assert result.returncode == 0 and FIRST.encode() in result.stdout + result.stderr, result.stderr
                assert (directory / (ALPHA + ".effort")).read_text() == level
            # Medium is supported only by the deep deployment, so the shared
            # Auto alias excludes and rejects it before any upstream request.
            before = len(requests.read_text().splitlines())
            (directory / (ALPHA + ".effort")).unlink()
            rejected = subprocess.run(
                cmd + ["run", "--standalone", "-m", "local-gateway/auto#medium", ALPHA], **opts)
            rejected_output = rejected.stdout + rejected.stderr
            assert rejected.returncode != 0, rejected_output
            assert b"medium" in rejected_output.lower(), rejected_output
            assert not (directory / (ALPHA + ".effort")).exists()
            assert len(requests.read_text().splitlines()) == before
            # The same level works on the direct model, then a fresh request
            # without a variant keeps the provider default unless opt-in
            # automatic selection runs.
            (directory / direct).write_text(json.dumps([FIRST, SECOND, direct, BETA, False]))
            effort = directory / (direct + ".effort")
            for model, level in (("deep#medium", "medium"),
                                 ("deep", "low" if effort_routing else "absent")):
                effort.unlink(missing_ok=True)
                result = subprocess.run(cmd + ["run", "--standalone", "-m", "local-gateway/" + model, direct], **opts)
                assert result.returncode == 0 and FIRST.encode() in result.stdout + result.stderr, result.stderr
                assert effort.read_text() == level
            expected.extend([ALPHA, ALPHA, direct, direct])
        observed = [line for line in requests.read_text().splitlines() if line in (ALPHA, BETA, direct)]
        if observed != expected:
            raise AssertionError(f"Unexpected chat sequence through LiteLLM: {observed}")
        if generated:
            migrate("rollback")
            assert (target.read_bytes() if target.exists() else None) == original
        print("PASS: LiteLLM light and deep tiers, upstream credential, two visible replies and retained context")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=str(MANAGED) if MANAGED.exists() else shutil.which("opencode"))
    parser.add_argument("--mode", choices=("mini", "mini-stream", "run", "tui", "interactive", "probe"), default="mini")
    parser.add_argument("--generated", action="store_true", help="Also test the provider profile generator from PR #21")
    parser.add_argument("--effort-routing", action="store_true",
                        help="Enable opt-in automatic reasoning effort selection for the fixture gateway")
    args = parser.parse_args()
    if not args.binary:
        parser.error("Pass --binary /path/to/opencode")
    run(Path(args.binary).absolute(), args.mode, args.generated, args.effort_routing)
