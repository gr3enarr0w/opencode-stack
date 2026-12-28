"""Probe native OpenCode TUI steering, queued follow-ups, and /btw.

Runs the real installed CLI in disposable homes with a scripted loopback
provider.  No hosted provider, credential, personal memory, or production
profile is used.  The probe records command-palette captures and fails on
observable regressions: a correction must update the paused run without a
duplicate run, a queued prompt removed in the picker must never run, retained
follow-ups must run after the paused task, and /btw must not enter the next
normal turn's task context.  When native Enter steering is not observed at the
provider, the native failure stays visible in the report and an explicit safe
fallback may interrupt the run and resubmit the correction only after the old
stream is verified aborted.

Controls that are not guaranteed by the issue text (the queued-prompt picker
and the removal key) are discovered from a small ordered candidate list and
the winning control is recorded in the JSON report.  If a control is absent,
the failure includes the visible screen tail so the gap can be updated.
"""

import argparse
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
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from mini_screen import COLUMNS, ROWS, MiniScreen
from steering import (InterruptSequences, SteerFallback,
                      cancellation_snapshot, cancellation_transition,
                      picker_selected_token, status_diagnostics,
                      verify_queue_removal)

ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\].*?(?:\x07|\x1b\\)", re.S)
CURSOR_QUERY = b"\x1b[6n"

TASK_STEER = "STEER-TASK-" + secrets.token_hex(4)
CORRECTION = "STEER-CORRECTION-" + secrets.token_hex(4)
STEER_DONE = "STEER-RESULT-" + secrets.token_hex(4)
QUEUE_TASK = "QUEUE-TASK-" + secrets.token_hex(4)
QUEUE_FIRST = "QUEUE-FIRST-" + secrets.token_hex(4)
QUEUE_SECOND = "QUEUE-SECOND-" + secrets.token_hex(4)
QUEUE_MAIN_DONE = "QUEUE-MAIN-" + secrets.token_hex(4)
QUEUE_RETAINED_DONE = "QUEUE-RETAINED-" + secrets.token_hex(4)
BTW_TASK = "BTW-TASK-" + secrets.token_hex(4)
SIDE_QUESTION = "BTW-SIDE-" + secrets.token_hex(4)
SIDE_ANSWER = "BTW-ANSWER-" + secrets.token_hex(4)
BTW_MAIN_DONE = "BTW-MAIN-" + secrets.token_hex(4)
NEXT_TURN = "BTW-NEXT-" + secrets.token_hex(4)
NEXT_DONE = "BTW-NEXT-ANSWER-" + secrets.token_hex(4)
PALETTE_TASK = "PALETTE-TASK-" + secrets.token_hex(4)
PALETTE_DONE = "PALETTE-DONE-" + secrets.token_hex(4)
# A real assistant content delta must be painted before busy-only controls are
# exercised.  A role-only frame does not prove the TUI entered streaming state.
STREAM_OPEN = "STREAM-OPEN-" + secrets.token_hex(4)

PALETTE_CANDIDATES = (("ctrl+p", b"\x10"), ("leader+p", b"\x18p"),
                      ("ctrl+k", b"\x0b"))
PALETTE_TERMS = (
    "command", "commands", "search", "new session", "session list", "model list",
    "agent list", "theme list", "switch model", "switch agent", "share",
    "unshare", "compact", "export", "timeline", "fork", "undo", "redo",
    "editor", "status", "help", "exit", "interrupt", "queue", "queued", "btw",
    "session", "model", "agent", "prompt",
)
SCHEDULING_TERMS = (
    "sched", "later", "remind", "cron", "timer", "recurr", "once at",
    "at time", "delay", "bound", "expire", "cancel",
)
# One bounded observation window for native Enter steering delivery, followed
# by an explicit verified interrupt/resubmit fallback.  This is not a retry or
# timeout-tuning loop: screen text never counts as delivery.
NATIVE_DELIVERY_WINDOW = 3.0
FALLBACK_INTERRUPT_WINDOW = 10.0
INTERRUPT_ATTEMPT_WINDOW = FALLBACK_INTERRUPT_WINDOW / 2
STEER_DUPLICATE_WINDOW = 1.0


def content_text(value):
    if isinstance(value, list):
        return "".join(part.get("text", "") for part in value
                       if isinstance(part, dict) and part.get("type") == "text")
    return value if isinstance(value, str) else ""


class FixtureState:
    def __init__(self, mode):
        self.mode = mode
        self.lock = threading.Lock()
        self.records = []
        self.paused_started = threading.Event()
        self.paused_done = threading.Event()
        self.stream_done = threading.Event()
        self.cancel_requested = threading.Event()
        self.paused_cancelled = threading.Event()
        self.release = threading.Event()
        self.aborted = threading.Event()
        self.corrected = threading.Event()
        self.duplicate_task = threading.Event()
        self.duplicate_correction = threading.Event()
        self.stale_after_cancel = threading.Event()
        self.side_seen = threading.Event()

    def record(self, entry):
        with self.lock:
            self.records.append(entry)

    def cancel_paused(self, timeout):
        """Reversibly end the verified-cancelled paused fixture request."""
        self.cancel_requested.set()
        return self.paused_done.wait(timeout)

    def wait_paused_done(self, timeout):
        return self.paused_done.wait(timeout)

    def snapshot(self):
        with self.lock:
            return [dict(record) for record in self.records]


SESSION_HEADER_NAMES = (
    "x-opencode-session-id", "x-opencode-session", "x-session-id",
)


def provider_session_ids(headers):
    """Return only provider session identifiers for scoping DB status rows."""
    return sorted({
        value.strip() for name, value in headers.items()
        if name.lower() in SESSION_HEADER_NAMES
        and isinstance(value, str) and value.strip()
    })


def as_text(message):
    return content_text(message.get("content"))


def record_messages(messages):
    return [{"role": message.get("role"), "content": as_text(message)}
            for message in messages]


def user_contents(record):
    return "\n".join(message.get("content", "") for message in record["messages"]
                     if message.get("role") == "user")


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def peer_closed(self):
        """Detect a client abort without writing into the paused SSE stream."""
        try:
            readable, _, exceptional = select.select(
                [self.connection], [], [self.connection], 0)
            if exceptional:
                return True
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def send_keepalive(self):
        """Force a write so an aborted loopback client is detected promptly."""
        try:
            self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            return False

    def hold_paused(self, state):
        """Hold a paused stream until release or verified cancellation."""
        deadline = time.monotonic() + 120
        last_keepalive = time.monotonic()
        try:
            while time.monotonic() < deadline:
                if state.release.is_set():
                    return False
                if state.cancel_requested.is_set():
                    # The probe only requests this after independently
                    # verifying native cancellation.  Stop without emitting
                    # stale upstream output or a normal completion frame.
                    state.paused_cancelled.set()
                    return True
                if self.peer_closed():
                    state.aborted.set()
                    return True
                now = time.monotonic()
                if now - last_keepalive >= 0.25:
                    if not self.send_keepalive():
                        state.aborted.set()
                        return True
                    last_keepalive = now
                state.release.wait(0.05)
            return False
        finally:
            state.paused_done.set()

    def send_delta(self, data, delta, reason=None):
        chunk = {
            "id": "chatcmpl-steering", "object": "chat.completion.chunk",
            "created": 1, "model": data.get("model", "fixture"),
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.flush()

    def send_stream(self, data, content, finish="stop", pause=None):
        paused_abort = False
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            self.wfile.flush()
            if pause is not None:
                # Paint an actual assistant content delta before holding the
                # stream.  The probe waits for STREAM_OPEN on screen so native
                # steering/queue controls are exercised only after the TUI has
                # received and rendered the active assistant response.
                self.send_delta(data, {"role": "assistant"})
                self.send_delta(data, {"content": STREAM_OPEN})
                if pause():
                    paused_abort = True
                    self.close_connection = True
                    return
                self.send_delta(data, {"content": content})
                self.send_delta(data, {}, finish)
            else:
                self.send_delta(data, {"role": "assistant", "content": content})
                self.send_delta(data, {}, finish)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Native steering may cancel the paused HTTP request when it updates
            # the run.  That is an observed outcome, not a fixture failure.
            pass
        finally:
            if paused_abort:
                state = self.server.state
                if state is not None:
                    state.stream_done.set()

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        try:
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        except (ValueError, KeyError):
            return self.send_error(400)
        messages = data.get("messages") or []
        tools = {tool.get("function", {}).get("name")
                 for tool in (data.get("tools") or [])
                 if isinstance(tool, dict) and tool.get("function")}
        state = self.server.state
        if state is None:
            return self.send_error(503)
        users = [as_text(message) for message in messages
                 if message.get("role") == "user"]
        latest = users[-1] if users else ""
        joined = "\n".join(users)

        message_text = "\n".join(as_text(message) for message in messages).lower()
        title_like = (not tools and "title" in message_text
                      and any(word in message_text
                              for word in ("generate", "conversation", "short", "summary")))
        # Side-question requests can run while the main run is paused and may
        # carry a reduced tool set.  Recognize them before title handling.
        if (state.mode == "btw" and not title_like
                and (SIDE_QUESTION in joined or "/btw" in latest)):
            state.record({
                "mode": state.mode, "latest_user": latest,
                "messages": record_messages(messages),
                "tools": sorted(name for name in tools if name),
            })
            state.side_seen.set()
            return self.send_stream(data, SIDE_ANSWER)

        if title_like:
            # OpenCode title generation has no tools and is not a task run.
            return self.send_stream(data, "Fixture title")
        task_request = (
            (state.mode == "palette" and PALETTE_TASK in joined)
            or (state.mode == "steer"
                and (TASK_STEER in joined or CORRECTION in joined))
            or (state.mode == "queue"
                and (QUEUE_TASK in joined or QUEUE_FIRST in latest
                     or QUEUE_SECOND in latest))
            or (state.mode == "btw"
                and (BTW_TASK in joined or NEXT_TURN in joined))
        )
        if not tools and not task_request:
            # Other tool-less requests are title/auxiliary calls, not task runs.
            return self.send_stream(data, "Fixture title")

        record = {
            "mode": state.mode,
            "latest_user": latest,
            "messages": record_messages(messages),
            "tools": sorted(name for name in tools if name),
            "session_ids": provider_session_ids(self.headers),
        }
        state.record(record)
        content = "STEERING-FALLBACK"
        pause = None

        if state.mode == "palette":
            if not state.paused_started.is_set():
                def pause():
                    state.paused_started.set()
                    return self.hold_paused(state)
            content = PALETTE_DONE
        elif state.mode == "steer":
            if CORRECTION in joined:
                if state.corrected.is_set():
                    # Exactly one corrected request may reach the provider.
                    state.duplicate_correction.set()
                    content = "STEER-DUPLICATE-CORRECTION-" + secrets.token_hex(3)
                else:
                    state.corrected.set()
                    content = STEER_DONE
            elif TASK_STEER in joined:
                if not state.paused_started.is_set():
                    def pause():
                        state.paused_started.set()
                        stopped = self.hold_paused(state)
                        if not stopped and state.cancel_requested.is_set():
                            state.stale_after_cancel.set()
                        # Stop promptly if steering aborted the old HTTP stream.
                        # On normal release, skip stale content after correction.
                        return stopped or state.corrected.is_set()
                    content = "STEER-STALE-" + secrets.token_hex(3)
                else:
                    # A second independent run carrying the task without the
                    # correction is a duplicate run; make it observable.
                    state.duplicate_task.set()
                    content = "STEER-DUPLICATE-" + secrets.token_hex(3)
        elif state.mode == "queue":
            if QUEUE_FIRST in latest or QUEUE_SECOND in latest:
                content = QUEUE_RETAINED_DONE
            elif QUEUE_TASK in joined:
                if not state.paused_started.is_set():
                    def pause():
                        state.paused_started.set()
                        return self.hold_paused(state)
                    content = QUEUE_MAIN_DONE
                else:
                    content = "QUEUE-DUPLICATE-" + secrets.token_hex(3)
        elif state.mode == "btw":
            if NEXT_TURN in latest:
                content = NEXT_DONE
            elif BTW_TASK in joined:
                if not state.paused_started.is_set():
                    def pause():
                        state.paused_started.set()
                        return self.hold_paused(state)
                content = BTW_MAIN_DONE
        self.send_stream(data, content, pause=pause)


class Tui:
    """Small interactive PTY harness for the real OpenCode TUI."""

    def __init__(self, binary, root, env):
        self.master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ,
                        struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
            self.child = subprocess.Popen(
                [str(binary), "--standalone"], cwd=root / "project", env=env,
                stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        finally:
            os.close(slave)
        self.raw = bytearray()
        self.screen = MiniScreen()
        self.cursor_scan = 0
        self.screen_offset = 0
        self.eof = False

    def _answer_cursor_queries(self):
        while True:
            request = self.raw.find(CURSOR_QUERY, self.cursor_scan)
            if request < 0:
                self.cursor_scan = max(self.cursor_scan,
                                       len(self.raw) - (len(CURSOR_QUERY) - 1))
                break
            end = request + len(CURSOR_QUERY)
            if self.screen_offset < end:
                self.screen.feed(bytes(self.raw[self.screen_offset:end]))
                self.screen_offset = end
            row = min(ROWS, self.screen.row + 1)
            column = min(COLUMNS, self.screen.column + 1)
            try:
                os.write(self.master, f"\x1b[{row};{column}R".encode())
            except OSError:
                pass
            self.cursor_scan = end
        if self.screen_offset < len(self.raw):
            self.screen.feed(bytes(self.raw[self.screen_offset:]))
            self.screen_offset = len(self.raw)

    def pump(self, timeout=0.2):
        if not select.select([self.master], [], [], timeout)[0]:
            return False
        try:
            chunk = os.read(self.master, 65536)
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            chunk = b""
        if not chunk:
            self.eof = True
            return False
        self.raw.extend(chunk)
        self._answer_cursor_queries()
        return True

    def pump_for(self, seconds):
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            self.pump(min(0.1, remaining))

    def observe(self, predicate, seconds):
        """Poll for a provider/stream event for one bounded window."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return True
            self.pump(0.1)
        return bool(predicate())

    def visible_text(self):
        return ANSI.sub(b"", bytes(self.raw)).decode(errors="replace")

    def screen_text(self):
        return "\n".join("".join(line).rstrip() for line in self.screen.lines)

    def display(self):
        return (self.screen_text() + "\n" + self.visible_text()[-3000:])

    def wait_for(self, predicate, timeout, description):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            self.pump(0.2)
            if self.child.poll() is not None and self.eof:
                if predicate():
                    return True
                break
        raise AssertionError(
            f"Timed out waiting for {description}; exit={self.child.poll()}; "
            f"screen/visible tail:\n{self.display()[-3500:]}")

    def wait_visible(self, marker, timeout=25):
        return self.wait_for(
            lambda: marker in self.visible_text() or marker in self.screen_text(),
            timeout, f"visible marker {marker}")

    def send(self, data):
        payload = data.encode() if isinstance(data, str) else data
        while payload:
            written = os.write(self.master, payload)
            if not written:
                raise OSError("PTY did not accept input")
            payload = payload[written:]

    def submit(self, text):
        self.send(text)
        # Wait until the TUI has painted the composer text before pressing
        # Enter, so an early keypress cannot race the input state update.
        self.wait_for(
            lambda: text in self.screen_text() or text in self.visible_text(),
            10, f"composer text {text}")
        time.sleep(0.15)
        self.send(b"\r")
        time.sleep(0.15)

    def submit_fresh(self, text):
        """Submit even when the same text is already visible in the transcript."""
        since = len(self.raw)
        self.send(text)
        self.wait_for(
            lambda: text in ANSI.sub(b"", bytes(self.raw[since:])).decode(errors="replace"),
            10, f"fresh composer text {text}")
        time.sleep(0.15)
        self.send(b"\r")
        time.sleep(0.15)

    def wait_streaming(self, timeout=15):
        """Wait until the active assistant content delta is visibly rendered."""
        self.wait_visible(STREAM_OPEN, timeout)
        self.pump_for(0.15)

    def submit_queued(self, text):
        """Type a follow-up and use the native Ctrl+X then Enter queue chord."""
        self.send(text)
        self.wait_for(
            lambda: text in self.screen_text() or text in self.visible_text(),
            10, f"queued composer text {text}")
        time.sleep(0.15)
        self.send(b"\x18")
        time.sleep(0.12)
        self.send(b"\r")
        time.sleep(0.25)

    def clear_composer(self):
        """Clear typed text without Escape, which can interrupt an active run."""
        self.send(b"\x15")
        self.send(b"\x7f" * 120)
        self.pump_for(0.25)

    def wait_ready(self):
        self.wait_for(lambda: "Auto" in self.display(), 45, "configured Auto model")

    def close(self):
        try:
            os.close(self.master)
        except OSError:
            pass
        if self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()


def make_root(base, name, port):
    root = base / name
    for part in ("home", "config/opencode", "project", "data", "cache", "state"):
        (root / part).mkdir(parents=True, exist_ok=True)
    config = json.loads((HERE / "opencode.json").read_text())
    for key in ("plugins", "instructions", "mcp"):
        config.pop(key, None)
    config["providers"]["local-gateway"]["settings"] = {
        "apiKey": "fixture-only",
        "baseURL": f"http://127.0.0.1:{port}/v1",
    }
    (root / "config/opencode/opencode.json").write_text(json.dumps(config))
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "OPENCODE_CONFIG": str(root / "config/opencode/opencode.json"),
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_STATE_HOME": str(root / "state"),
    }
    return root, env


def session_count(root):
    database = next(root.rglob("opencode.db"), None)
    if database is None:
        return None
    try:
        with sqlite3.connect(database, timeout=2) as connection:
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("session", "sessions"):
                if table in tables:
                    return connection.execute(
                        f"SELECT count(*) FROM {table}").fetchone()[0]
    except sqlite3.Error:
        return None
    return None


def session_status_rows(root, session_ids=None):
    """Read scoped structured JSON/status columns from the disposable DB.

    Native Escape cancellation is persisted as an aborted part/message or a
    session status transition, and does not always close the paused provider
    socket immediately.  When provider session ids are supplied, only rows
    mentioning one of those ids are inspected so unrelated auxiliary rows do
    not become the baseline.  Return ``None`` on an unreadable/absent database
    so a missing baseline can never be mistaken for a verified cancellation.
    """
    database = next(root.rglob("opencode.db"), None)
    if database is None:
        return None
    scope = tuple(value for value in (session_ids or ())
                  if isinstance(value, str) and value)
    rows = []
    try:
        with sqlite3.connect(database, timeout=2) as connection:
            tables = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'")]
            for table in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                try:
                    cursor = connection.execute(f"SELECT rowid, * FROM {quoted}")
                    has_rowid = True
                except sqlite3.Error:
                    cursor = connection.execute(f"SELECT * FROM {quoted}")
                    has_rowid = False
                names = [description[0] for description in cursor.description]
                for index, record in enumerate(cursor):
                    if has_rowid:
                        row_key = (table, record[0])
                        columns = names[1:]
                        record_values = record[1:]
                    else:
                        row_key = (table, index)
                        columns = names
                        record_values = record
                    values = []
                    for value in record_values:
                        if isinstance(value, (bytes, bytearray)):
                            try:
                                value = bytes(value).decode("utf-8")
                            except UnicodeDecodeError:
                                values.append(None)
                                continue
                        values.append(value)
                    if scope:
                        haystack = [value if isinstance(value, str) else str(value)
                                    for value in values if value is not None]
                        if not any(session_id in text
                                   for text in haystack
                                   for session_id in scope):
                            continue
                    for column, value in zip(columns, values):
                        if value is None:
                            continue
                        parsed = value
                        if isinstance(value, str):
                            text = value.strip()
                            if text[:1] in ('{', '[', '"'):
                                try:
                                    parsed = json.loads(text)
                                except ValueError:
                                    parsed = value
                        payload = (parsed if isinstance(parsed, (dict, list))
                                   else {column: parsed})
                        rows.append((row_key, payload))
    except (sqlite3.Error, OSError):
        return None
    return rows


def screen_lines(screen):
    return [line.strip() for line in screen.splitlines() if line.strip()]


def palette_capture(screen, before, key_name):
    lines = screen_lines(screen)
    before_lines = set(screen_lines(before))
    new_lines = [line for line in lines if line not in before_lines]
    relevant = [line for line in lines
                if any(term in line.lower() for term in PALETTE_TERMS)]
    commands = [line for line in new_lines
                if any(term in line.lower() for term in PALETTE_TERMS)]
    scheduling = [line for line in lines
                  if any(term in line.lower() for term in SCHEDULING_TERMS)]
    return {
        "opened": True,
        "key": key_name,
        "line_count": len(lines),
        "entries": lines[:60],
        "new_entries": new_lines[:60],
        "relevant": relevant[:40],
        "commands": commands[:40],
        "scheduling": scheduling[:20],
    }


def looks_like_palette(screen, before):
    if not screen or screen == before:
        return False
    before_lines = set(screen_lines(before))
    new_lines = [line for line in screen_lines(screen) if line not in before_lines]
    if len(new_lines) < 2:
        return False
    hits = sum(1 for line in new_lines
               if any(term in line.lower() for term in PALETTE_TERMS))
    strong = ("new session", "session list", "model list", "agent list",
              "theme list", "switch model", "switch agent", "share session",
              "compact", "export", "timeline", "fork", "undo", "redo",
              "commands", "command palette", "interrupt", "queue", "queued",
              "btw", "help", "exit")
    strong_hits = sum(1 for line in new_lines
                      if any(term in line.lower() for term in strong))
    return strong_hits >= 2 or hits >= 3


def open_palette(tui, label, report, preferred=None):
    before = tui.screen_text()
    candidates = list(PALETTE_CANDIDATES)
    if preferred is not None:
        candidates.sort(key=lambda item: item[0] != preferred)
    for name, key in candidates:
        tui.send(key)
        tui.pump_for(0.9)
        screen = tui.screen_text()
        if looks_like_palette(screen, before):
            captured = palette_capture(screen, before, name)
            report["palettes"][label] = captured
            # Toggle the palette key first; Escape is a fallback only in this
            # isolated palette scenario.
            tui.send(key)
            tui.pump_for(0.35)
            if looks_like_palette(tui.screen_text(), before):
                tui.send(b"\x1b")
                tui.pump_for(0.25)
            return name, key
        if screen != before:
            # Some candidate opened an unrecognized overlay; close it before
            # trying another key.
            tui.send(b"\x1b")
            tui.pump_for(0.25)
            tui.clear_composer()
        else:
            tui.clear_composer()
    report["palettes"][label] = {"opened": False}
    return None, None


def probe_slash_commands(tui, report):
    tui.send("/")
    tui.pump_for(0.7)
    screen = tui.screen_text()
    lines = screen_lines(screen)
    report["slash_command_capture"] = {
        "line_count": len(lines),
        "entries": lines[:50],
        "scheduling": [line for line in lines
                       if any(term in line.lower() for term in SCHEDULING_TERMS)],
    }
    tui.clear_composer()


def probe_palette(base, srv, binary, report):
    root, env = make_root(base, "palette", srv.server_port)
    state = FixtureState("palette")
    srv.state = state
    tui = Tui(binary, root, env)
    try:
        tui.wait_ready()
        probe_slash_commands(tui, report)
        key_name, _ = open_palette(tui, "idle", report)
        report["palette_key"] = key_name
        if key_name is not None:
            tui.submit(PALETTE_TASK)
            tui.wait_for(lambda: state.paused_started.is_set(), 25,
                         "paused palette task")
            tui.wait_streaming()
            open_palette(tui, "running", report, preferred=key_name)
        else:
            # Try the running view once even when idle detection differed.
            tui.submit(PALETTE_TASK)
            tui.wait_for(lambda: state.paused_started.is_set(), 25,
                         "paused palette task")
            tui.wait_streaming()
            key_name, _ = open_palette(tui, "running", report)
            if key_name is not None:
                report["palette_key"] = key_name
    finally:
        state.release.set()
        tui.close()

    idle = report["palettes"].get("idle", {})
    running = report["palettes"].get("running", {})
    idle_commands = set(idle.get("commands", []))
    running_commands = set(running.get("commands", []))
    report["palette_view_specific"] = {
        "idle_commands": sorted(idle_commands),
        "running_commands": sorted(running_commands),
        "only_idle": sorted(idle_commands - running_commands),
        "only_running": sorted(running_commands - idle_commands),
        "differs": idle_commands != running_commands,
    }
    scheduling = []
    for source in (report["slash_command_capture"],
                   idle, running):
        for line in source.get("scheduling", []):
            if line not in scheduling:
                scheduling.append(line)
    report["scheduling_controls_found"] = scheduling
    report["scheduling_gap_reported"] = not bool(scheduling)
    assert idle.get("opened") or running.get("opened"), (
        "Command palette was not captured in idle or running view", report["palettes"])


def run_steer(base, srv, binary, report):
    root, env = make_root(base, "steer", srv.server_port)
    state = FixtureState("steer")
    srv.state = state
    tui = Tui(binary, root, env)
    fallback = SteerFallback()
    try:
        tui.wait_ready()
        tui.submit(TASK_STEER)
        tui.wait_for(lambda: state.paused_started.is_set(), 25,
                     "paused fixture run for Enter steering")
        tui.wait_streaming()
        sessions_before = session_count(root)
        task_records = [record for record in state.snapshot()
                        if TASK_STEER in user_contents(record)]
        scope_ids = sorted({
            session_id for record in task_records
            for session_id in record.get("session_ids", [])
        })
        baseline_rows = session_status_rows(root, scope_ids)
        scope_fallback = bool(scope_ids) and baseline_rows == []
        if scope_fallback:
            baseline_rows = session_status_rows(root, None)

        def read_status_rows():
            return session_status_rows(
                root, None if scope_fallback else scope_ids)

        baseline_snapshot = (cancellation_snapshot(baseline_rows)
                             if baseline_rows is not None else None)
        tui.submit(CORRECTION)
        # Observe native provider delivery once.  Visible correction text is
        # recorded for diagnosis but is never accepted as delivery proof.
        native_delivered = tui.observe(state.corrected.is_set, NATIVE_DELIVERY_WINDOW)
        fallback.observe_native(native_delivered)
        native_requests = None
        correction_visible = None
        interruption_sources = []
        interrupt_evidence = None
        interrupt_summary = None
        interrupt_control = None
        status_trace = None
        if not native_delivered:
            native_requests = [
                {
                    "latest_user": record["latest_user"][:120],
                    "has_task": TASK_STEER in user_contents(record),
                    "has_correction": CORRECTION in user_contents(record),
                }
                for record in state.snapshot()
            ]
            correction_visible = (CORRECTION in tui.visible_text()
                                  or CORRECTION in tui.screen_text())
            fallback.begin_fallback()
            # Clear any draft so Escape reaches the active run rather than
            # only editing composer text.  This is not cancellation proof.
            tui.clear_composer()
            before_rows = read_status_rows()
            before_snapshot = (cancellation_snapshot(before_rows)
                               if before_rows is not None else None)
            pre_interrupt_evidence = cancellation_transition(
                baseline_snapshot, before_snapshot)
            status_trace = {
                "scope_session_ids": len(scope_ids),
                "scope_fallback": scope_fallback,
                "baseline": status_diagnostics(baseline_rows, baseline_rows),
                "before_interrupt": status_diagnostics(
                    baseline_rows, before_rows),
                "pre_interrupt_transition": pre_interrupt_evidence,
            }
            attempt_contexts = []
            first_attempt_at = None
            if not state.aborted.is_set():
                def send_interrupt(chunks, gap):
                    nonlocal first_attempt_at
                    rows_before = read_status_rows()
                    snapshot_at_send = (
                        cancellation_snapshot(rows_before)
                        if rows_before is not None else None)
                    baseline_before = cancellation_transition(
                        baseline_snapshot, snapshot_at_send)
                    started = time.monotonic()
                    if first_attempt_at is None:
                        first_attempt_at = started
                    key_times = []
                    for index, chunk in enumerate(chunks):
                        tui.send(chunk)
                        key_times.append(time.monotonic())
                        if index < len(chunks) - 1 and gap:
                            tui.pump_for(gap)
                    attempt_contexts.append({
                        "before_rows": rows_before,
                        "before_snapshot": snapshot_at_send,
                        "baseline_before": baseline_before,
                        "stream_closed_before": state.aborted.is_set(),
                        "started": started,
                        "key_times": key_times,
                        "configured_gap": gap,
                        "result": None,
                    })

                def observe_interrupt(seconds):
                    nonlocal interrupt_evidence
                    context = attempt_contexts[-1]
                    snapshot_before = context["before_snapshot"]
                    stream_was_closed = context["stream_closed_before"]
                    deadline = time.monotonic() + seconds
                    rows = None
                    while time.monotonic() < deadline:
                        rows = read_status_rows()
                        current = (cancellation_snapshot(rows)
                                   if rows is not None else None)
                        new_transition = (
                            cancellation_transition(snapshot_before, current)
                            if baseline_snapshot is not None else None)
                        baseline_evidence = cancellation_transition(
                            baseline_snapshot, current)
                        if baseline_evidence is not None:
                            context["observed_baseline"] = baseline_evidence
                        socket_new = (state.aborted.is_set()
                                      and not stream_was_closed)
                        if socket_new or new_transition is not None:
                            evidence = {
                                "stream_closed": state.aborted.is_set(),
                                "status_evidence": (
                                    new_transition or baseline_evidence),
                                "observed_after_seconds": round(
                                    time.monotonic() - context["key_times"][-1], 3),
                            }
                            if (new_transition is None
                                    and baseline_evidence is not None):
                                evidence["status_preexisting"] = True
                            context["result"] = evidence
                            context["after_rows"] = rows
                            context["stream_closed_after"] = state.aborted.is_set()
                            interrupt_evidence = (
                                new_transition or baseline_evidence)
                            return evidence
                        tui.pump(0.1)
                    context["after_rows"] = (
                        rows if rows is not None else read_status_rows())
                    context["stream_closed_after"] = state.aborted.is_set()
                    return None

                interrupts = InterruptSequences()
                verified_control = interrupts.recover(
                    send_interrupt, observe_interrupt, INTERRUPT_ATTEMPT_WINDOW)
                interrupt_summary = interrupts.summary()
                for attempt, context in zip(interrupt_summary["attempts"],
                                            attempt_contexts):
                    key_times = context["key_times"]
                    attempt["attempt_start_offset_seconds"] = (
                        0.0 if first_attempt_at is None
                        else round(context["started"] - first_attempt_at, 3))
                    attempt["actual_key_gaps_seconds"] = [
                        round(later - earlier, 3)
                        for earlier, later in zip(key_times, key_times[1:])
                    ]
                    attempt["stream_closed_before_send"] = (
                        context["stream_closed_before"])
                    attempt["stream_closed_after_attempt"] = context.get(
                        "stream_closed_after", state.aborted.is_set())
                    attempt["baseline_transition_before_send"] = (
                        None if not context.get("baseline_before")
                        else context["baseline_before"]["transitions"])
                    result = context.get("result") or {}
                    status_evidence = result.get("status_evidence")
                    attempt["status_transition_fields"] = (
                        [] if not status_evidence
                        else status_evidence["transitions"])
                if verified_control is None:
                    final_rows = read_status_rows()
                    final_snapshot = (
                        cancellation_snapshot(final_rows)
                        if final_rows is not None else None)
                    final_evidence = cancellation_transition(
                        baseline_snapshot, final_snapshot)
                    status_trace["after_attempts"] = status_diagnostics(
                        baseline_rows, final_rows)
                    status_trace["after_attempts_transition"] = final_evidence
                    preexisting = final_evidence
                    if preexisting is None:
                        for context in attempt_contexts:
                            if context.get("baseline_before") is not None:
                                preexisting = context["baseline_before"]
                                break
                    if preexisting is not None:
                        interrupt_control = "pre_interrupt_status"
                        interrupt_evidence = preexisting
                    else:
                        diagnostics = {
                            "scope_session_ids": len(scope_ids),
                            "scope_fallback": scope_fallback,
                            "baseline": status_diagnostics(
                                baseline_rows, baseline_rows),
                            "before_interrupt": status_trace["before_interrupt"],
                            "after_attempts": status_trace["after_attempts"],
                            "socket_closed": state.aborted.is_set(),
                            "pre_interrupt_transition": pre_interrupt_evidence,
                            "attempts": interrupt_summary["attempts"],
                        }
                        report["scenarios"]["steer"] = {
                            "native_steering_attempted": True,
                            "native_steering_delivered": False,
                            "native_failure_observed": True,
                            "fallback_used": True,
                            "fallback_interrupt_verified": False,
                            "verifiable_delivery": False,
                            "native_failure_requests": native_requests,
                            "interrupt_attempts": interrupt_summary["attempts"],
                            "status_trace": status_trace,
                            "redacted_diagnostics": diagnostics,
                            "unverified": True,
                        }
                        raise AssertionError(
                            "Native Enter steering did not deliver the correction "
                            "and no bounded native interrupt sequence aborted the "
                            "active request; refusing to resubmit while the "
                            "original run may still be active; redacted "
                            "diagnostics="
                            f"{json.dumps(diagnostics, sort_keys=True)}; "
                            f"recorded requests={native_requests}; "
                            f"screen/visible tail:\n{tui.display()[-3500:]}")
                else:
                    interrupt_control = verified_control
            else:
                interrupt_control = "already_closed"
            if state.aborted.is_set():
                interruption_sources.append("provider_stream_closed")
            if interrupt_evidence is not None:
                interruption_sources.append("session_status_transition")
            if not interruption_sources:
                raise AssertionError(
                    "Native correction failed without verified cancellation; "
                    "refusing to resubmit")
            fallback.confirm_interrupt(True)
            # Explicitly reverse the paused fixture only after cancellation is
            # verified, and wait for the old upstream stream to stop before
            # submitting the single corrected request.
            if not state.paused_done.is_set():
                if not state.cancel_paused(FALLBACK_INTERRUPT_WINDOW):
                    raise AssertionError(
                        "Verified cancellation did not stop the paused fixture; "
                        "refusing to resubmit while upstream work may still be active")
            if not state.wait_paused_done(FALLBACK_INTERRUPT_WINDOW):
                raise AssertionError(
                    "Paused fixture did not close after cancellation; "
                    "refusing to resubmit while upstream work may still be active")
            if not state.stream_done.wait(FALLBACK_INTERRUPT_WINDOW):
                raise AssertionError(
                    "Paused fixture stream handler did not terminate after "
                    "cancellation; refusing to resubmit while upstream work "
                    "may still be active")
            tui.pump_for(0.25)
            if not state.corrected.is_set():
                tui.clear_composer()
                tui.submit_fresh(CORRECTION)
            try:
                tui.wait_for(lambda: state.corrected.is_set(), 25,
                             "fallback correction request")
            except AssertionError as exc:
                raise AssertionError(
                    "Safe fallback did not deliver a correction request; "
                    f"native failure before fallback={native_requests}; "
                    f"{exc}") from exc
        tui.wait_visible(STEER_DONE)
        # A bounded settle window catches late duplicate or stale upstream work.
        tui.observe(
            lambda: (state.duplicate_task.is_set()
                     or state.duplicate_correction.is_set()
                     or state.stale_after_cancel.is_set()),
            STEER_DUPLICATE_WINDOW)
        if state.duplicate_task.is_set() or state.duplicate_correction.is_set():
            raise AssertionError(
                "Upstream received duplicate task or correction work; "
                f"duplicate_task={state.duplicate_task.is_set()}, "
                f"duplicate_correction={state.duplicate_correction.is_set()}, "
                f"recorded requests={state.snapshot()}")
        if state.stale_after_cancel.is_set():
            raise AssertionError(
                "Cancelled paused fixture emitted stale upstream work")
        if not native_delivered:
            if not state.paused_done.is_set() or not state.stream_done.is_set():
                raise AssertionError(
                    "Paused fixture request was still active after fallback cancellation")
            if not (state.aborted.is_set() or state.paused_cancelled.is_set()):
                raise AssertionError(
                    "Paused fixture cancellation transition was not observed")
        sessions_after = session_count(root)
        records = state.snapshot()
        initial = [record for record in records
                   if TASK_STEER in user_contents(record)
                   and CORRECTION not in user_contents(record)]
        corrected = [record for record in records
                     if CORRECTION in user_contents(record)]
        task_in_correction = (bool(corrected)
                              and TASK_STEER in user_contents(corrected[0]))
        try:
            fallback.verify_delivery(
                task_requests=len(initial),
                correction_requests=len(corrected),
                task_in_correction=task_in_correction,
                sessions_before=sessions_before,
                sessions_after=sessions_after,
            )
        except RuntimeError as exc:
            raise AssertionError(
                f"Correction delivery verification failed: {exc}; "
                f"native requests before fallback={native_requests}; "
                f"recorded requests={records}") from exc
        outcome = fallback.summary()
        outcome.update({
            "task_requests": len(initial),
            "corrected_requests": len(corrected),
            "sessions_before": sessions_before,
            "sessions_after": sessions_after,
            "visible": True,
            "provider_correction_request": True,
            "enter_retried": False,
            "duplicate_upstream_work": False,
        })
        if not native_delivered:
            outcome.update({
                "native_failure_requests": native_requests,
                "native_correction_text_visible": correction_visible,
                "fallback_control": "escape-then-resubmit",
                "interrupt_control": interrupt_control,
                "interrupt_attempts": (
                    None if interrupt_summary is None
                    else interrupt_summary["attempts"]),
                "interruption_sources": interruption_sources,
                "cancellation_status_evidence": (
                    None if interrupt_evidence is None else {
                        "explicit_abort": interrupt_evidence["explicit_abort"],
                        "status_transition": interrupt_evidence["status_transition"],
                        "transition_count": len(interrupt_evidence["transitions"]),
                        "transitions": interrupt_evidence["transitions"],
                    }),
                "status_trace": status_trace,
                "paused_fixture_client_abort": state.aborted.is_set(),
                "paused_fixture_cancelled": state.paused_cancelled.is_set(),
                "paused_fixture_closed_before_resubmit": (
                    state.paused_done.is_set() and state.stream_done.is_set()),
            })
        report["scenarios"]["steer"] = outcome
    finally:
        state.release.set()
        tui.close()


def picker_tokens(tui, tokens, since=None):
    screen = tui.screen_text()
    found = [token for token in tokens if token in screen]
    if len(found) < len(tokens) and since is not None:
        # Also accept tokens rendered during this action even if the minimal
        # screen replay missed an escape style used by the dialog.
        recent = ANSI.sub(b"", bytes(tui.raw[since:])).decode(errors="replace")
        found = [token for token in tokens if token in screen or token in recent]
    return found


def queue_picker_footer_visible(tui):
    text = " ".join(tui.screen_text().lower().split())
    return ("delete ctrl+d" in text and "undo ctrl+u" in text
            and "steer enter" in text)


def open_palette_key(tui, report):
    preferred = report.get("palette_key")
    candidates = list(PALETTE_CANDIDATES)
    if preferred is not None:
        candidates.sort(key=lambda item: item[0] != preferred)
    for name, key in candidates:
        before = tui.screen_text()
        tui.send(key)
        tui.pump_for(0.55)
        screen = tui.screen_text()
        if looks_like_palette(screen, before):
            return name, key, before
        if screen != before:
            tui.send(key)
            tui.pump_for(0.2)
            if tui.screen_text() != before:
                tui.send(b"\x1b")
                tui.pump_for(0.2)
        tui.clear_composer()
    return None, None, None


def palette_result_lines(screen, term):
    lines = []
    for line in screen_lines(screen):
        low = line.lower()
        if term not in low:
            continue
        if line.lstrip().startswith(">") or low.strip() == term:
            continue
        if low.startswith(("esc ", "enter ", "↑", "↓", "type ")) or "no matching" in low:
            continue
        if low in ("commands", "command palette") or "search commands" in low:
            continue
        lines.append(line)
    return lines


def palette_queue_trigger(tui, report, tokens):
    attempts = report.setdefault("queue_palette_attempts", [])
    for term in ("queued", "queue"):
        name, key, baseline = open_palette_key(tui, report)
        if key is None:
            return False
        tui.send(term)
        tui.pump_for(0.45)
        screen = tui.screen_text()
        matches = palette_result_lines(screen, term)
        attempts.append({"term": term, "phase": "search", "matches": matches[:10],
                         "screen": screen_lines(screen)[:30]})
        low = screen.lower()
        no_match = ("no matching" in low or "no commands" in low
                    or "no results" in low)
        # Close this search view before trying each matching row from a fresh
        # palette open.  Invoking a row is the only way to confirm its action.
        if looks_like_palette(tui.screen_text(), baseline):
            tui.send(key)
            tui.pump_for(0.25)
        elif tui.screen_text() != baseline:
            tui.send(b"\x1b")
            tui.pump_for(0.25)
        if tui.screen_text() != baseline:
            tui.clear_composer()
        if matches:
            tries = min(len(matches), 4)
        else:
            tries = 0 if no_match else 1
        for index in range(tries):
            name, key, baseline = open_palette_key(tui, report)
            if key is None:
                return False
            tui.send(term)
            tui.pump_for(0.45)
            for _ in range(index):
                tui.send(b"\x1b[B")
                tui.pump_for(0.12)
            since = len(tui.raw)
            tui.send(b"\r")
            tui.pump_for(0.7)
            found = picker_tokens(tui, tokens, since)
            attempts.append({"term": term, "phase": "invoke", "index": index,
                             "tokens": found,
                             "screen": screen_lines(tui.screen_text())[:30]})
            if found:
                return True
            current = tui.screen_text()
            if looks_like_palette(current, baseline):
                tui.send(key)
                tui.pump_for(0.25)
            elif current != baseline:
                tui.send(b"\x1b")
                tui.pump_for(0.3)
            if tui.screen_text() != baseline:
                tui.clear_composer()
    return False


def slash_picker_trigger(command):
    def trigger(tui, report, tokens):
        before = tui.screen_text()
        before_lines = set(screen_lines(before))
        tui.send(command)
        tui.pump_for(0.4)
        after = tui.screen_text()
        new_lines = [line for line in screen_lines(after)
                     if line not in before_lines]
        # Submit only when a completion/menu is actually present.  Otherwise
        # typing an unknown slash command and pressing Enter would steer the
        # paused run with literal command text.
        if len(new_lines) < 2:
            tui.clear_composer()
            return
        tui.send(b"\r")
        tui.pump_for(0.35)
        if len(picker_tokens(tui, tokens)) == len(tokens):
            return
        # A slash-command completion can consume the first Enter.  Submit the
        # still-visible command once more without touching an opened picker.
        if command in tui.screen_text():
            tui.send(b"\r")
            tui.pump_for(0.4)
    return trigger


QUEUE_PICKER_CANDIDATES = (
    # The command palette is the least invasive discovery path and exposes
    # view/dialog commands.  Try it before keys that may edit the composer or
    # navigate the active session.
    ("palette-queue", palette_queue_trigger),
    # Leader+Enter with an empty composer is the first direct key candidate;
    # some builds use it to open the queue when there is no text to enqueue.
    ("leader+enter", lambda tui, report, tokens: (
        tui.send(b"\x18"), time.sleep(0.12), tui.send(b"\r"), tui.pump_for(0.4))),
    ("leader+up", lambda tui, report, tokens: (
        tui.send(b"\x18"), time.sleep(0.12), tui.send(b"\x1b[A"), tui.pump_for(0.4))),
    ("leader+down", lambda tui, report, tokens: (
        tui.send(b"\x18"), time.sleep(0.12), tui.send(b"\x1b[B"), tui.pump_for(0.4))),
    ("leader+p", lambda tui, report, tokens: (
        tui.send(b"\x18"), time.sleep(0.12), tui.send("p"), tui.pump_for(0.4))),
    ("up", lambda tui, report, tokens: (tui.send(b"\x1b[A"), tui.pump_for(0.4))),
    ("alt+up", lambda tui, report, tokens: (
        tui.send(b"\x1b[1;3A"), tui.pump_for(0.4))),
    ("ctrl+up", lambda tui, report, tokens: (
        tui.send(b"\x1b[1;5A"), tui.pump_for(0.4))),
    ("ctrl+q", lambda tui, report, tokens: (
        tui.send(b"\x11"), tui.pump_for(0.4))),
    ("slash-queue", slash_picker_trigger("/queue")),
    ("slash-queued", slash_picker_trigger("/queued")),
    # Last resort only: on builds where <leader>q still exits, this can only
    # fail the probe; it cannot corrupt an earlier passing control.
    ("leader+q", lambda tui, report, tokens: (
        tui.send(b"\x18"), time.sleep(0.12), tui.send("q"), tui.pump_for(0.4))),
)


def trigger_queue_picker(tui, tokens, report, only=None, expected=None):
    wanted = len(tokens) if expected is None else expected
    if only is None:
        report["queue_inline_visible"] = picker_tokens(tui, tokens)
        report["queue_picker_attempts"] = []
        if (len(report["queue_inline_visible"]) == wanted
                and picker_selected_token(tui.screen_text(), tokens) is not None):
            report["queue_picker_control"] = "inline-visible"
            report["queue_picker_screen"] = screen_lines(tui.screen_text())[:50]
            report["queue_picker_changed_screen"] = True
            return "inline-visible"
    if only == "inline-visible":
        return ("inline-visible"
                if len(picker_tokens(tui, tokens)) == wanted
                and picker_selected_token(tui.screen_text(), tokens) is not None
                else None)
    for name, trigger in QUEUE_PICKER_CANDIDATES:
        if only is not None and name != only:
            continue
        before = tui.screen_text()
        since = len(tui.raw)
        trigger(tui, report, tokens)
        tui.pump_for(0.7)
        found = picker_tokens(tui, tokens, since)
        if only is None:
            report["queue_picker_attempts"].append({
                "control": name,
                "tokens": found,
                "screen_changed": before != tui.screen_text(),
                "tail": screen_lines(tui.screen_text())[-12:],
            })
        if len(found) == wanted:
            report["queue_picker_control"] = name
            if only is None:
                report["queue_picker_screen"] = screen_lines(tui.screen_text())[:50]
                if before != tui.screen_text():
                    report["queue_picker_changed_screen"] = True
            return name
        # Clear the composer or a filter without Escape so a paused run is not
        # interrupted.
        if only is None:
            tui.clear_composer()
    if only is not None:
        return None
    raise AssertionError(("Queued-prompt picker did not show both queued prompts",
                          report.get("queue_picker_control"),
                          report.get("queue_picker_attempts"),
                          tui.display()[-3500:]))


def remove_queued_prompt(tui, tokens, report, trigger_name):
    present = picker_tokens(tui, tokens)
    assert len(present) == len(tokens), (
        "Queued prompts not visible in picker", present, tui.display()[-3500:])
    tokens = tuple(tokens)
    report["queue_picker_entries"] = screen_lines(tui.screen_text())[:50]
    attempts = report.setdefault("queue_removal_attempts", [])

    def reopen_picker(expected_count):
        # A letter key can filter the picker instead of deleting an entry.
        # Close and reopen from a clean view so only an actual deletion can
        # make a prompt absent from the reopened picker.  Only send Escape
        # while the action footer is actually visible so a dismissed picker
        # cannot let Escape interrupt the paused run.
        if trigger_name != "inline-visible" and queue_picker_footer_visible(tui):
            tui.send(b"\x1b")
            tui.pump_for(0.35)
        trigger_queue_picker(tui, tokens, report, only=trigger_name,
                             expected=expected_count)
        return picker_tokens(tui, tokens)

    # The installed picker footer advertises "delete ctrl+d".  Only that
    # confirmed control may be sent: never guess other destructive keys.
    for name, key in (("ctrl+d", b"\x04"),):
        selected = picker_selected_token(tui.screen_text(), tokens)
        assert selected is not None, (
            "Could not verify the selected queued prompt before removal",
            name, tui.display()[-3500:])
        tui.send(key)
        tui.pump_for(0.8)
        visible = picker_tokens(tui, tokens)
        dismissed = not queue_picker_footer_visible(tui)
        reopened = reopen_picker(len(tokens) - 1)
        attempt = {
            "control": name,
            "selected": selected,
            "visible_after_key": visible,
            "picker_dismissed_after_key": dismissed,
            "reopened": reopened,
        }
        attempts.append(attempt)
        try:
            removed, retained = verify_queue_removal(tokens, selected, reopened)
        except ValueError as exc:
            attempt["rejected"] = str(exc)
            if len(reopened) != len(tokens):
                reopen_picker(len(tokens))
            continue
        report["queue_remove_control"] = name
        report["queue_remove_dismissed_picker"] = dismissed
        report["queue_selected_before_removal"] = selected
        report["queue_reopened_tokens"] = list(reopened)
        return removed, retained
    raise AssertionError(("Could not verify removal of one queued prompt in picker",
                          attempts, tui.display()[-3500:]))


def run_queue(base, srv, binary, report):
    root, env = make_root(base, "queue", srv.server_port)
    state = FixtureState("queue")
    srv.state = state
    tui = Tui(binary, root, env)
    try:
        tui.wait_ready()
        tui.submit(QUEUE_TASK)
        tui.wait_for(lambda: state.paused_started.is_set(), 25,
                     "paused fixture run for queueing")
        tui.wait_streaming()
        tui.pump_for(0.2)
        tui.submit_queued(QUEUE_FIRST)
        tui.submit_queued(QUEUE_SECOND)
        tui.pump_for(0.8)
        report["queue_screen_after_queue"] = screen_lines(tui.screen_text())[-30:]
        early = [record for record in state.snapshot()
                 if QUEUE_FIRST in user_contents(record)
                 or QUEUE_SECOND in user_contents(record)]
        assert not early, (
            "Ctrl+X then Enter ran a follow-up before the paused run completed; "
            "it did not queue the prompt", early)
        trigger_name = trigger_queue_picker(
            tui, (QUEUE_FIRST, QUEUE_SECOND), report)
        picker_text = tui.screen_text()
        rows = {token: [index for index, line in enumerate(picker_text.splitlines())
                        if token in line]
                for token in (QUEUE_FIRST, QUEUE_SECOND)}
        report["queue_picker_rows"] = rows
        removed, retained = remove_queued_prompt(
            tui, (QUEUE_FIRST, QUEUE_SECOND), report, trigger_name)
        # The reopened picker may still be open on the retained row.  Close it
        # while the paused run is active and verify dismissal before release.
        if trigger_name != "inline-visible":
            if queue_picker_footer_visible(tui):
                tui.send(b"\x1b")
            tui.wait_for(
                lambda: not queue_picker_footer_visible(tui), 3,
                "queued-prompt picker dismissal")
            report["queue_picker_dismissed"] = True
        # Removal was confirmed against a reopened picker; also verify that no
        # follow-up reached the provider while the paused task was still held.
        before_release = [record for record in state.snapshot()
                          if QUEUE_FIRST in user_contents(record)
                          or QUEUE_SECOND in user_contents(record)]
        assert not before_release, (
            "Queued prompt reached the provider before the paused task was "
            "released", before_release)
        report["queue_removed_before_release"] = removed
        report["queue_retained_before_release"] = retained
        state.release.set()
        tui.wait_visible(QUEUE_MAIN_DONE)
        tui.wait_visible(QUEUE_RETAINED_DONE)
        tui.wait_for(
            lambda: any(retained in user_contents(record)
                        for record in state.snapshot()), 25,
            f"retained queued prompt {retained} received by provider")

        records = state.snapshot()
        main = [record for record in records
                if QUEUE_TASK in user_contents(record)]
        follow = [record for record in records
                  if QUEUE_FIRST in user_contents(record)
                  or QUEUE_SECOND in user_contents(record)]
        assert main, ("Missing initial queued-task request", records)
        assert not any(removed in user_contents(record) for record in records), (
            "Removed queued prompt ran", removed, records)
        retained_records = [record for record in follow
                            if retained in user_contents(record)]
        assert len(retained_records) == 1, (
            "Expected exactly one retained follow-up run", retained_records)
        assert records.index(retained_records[0]) > records.index(main[0]), (
            "Retained follow-up did not run after the paused task", records)
        report["scenarios"]["queue"] = {
            "picker_control": trigger_name,
            "remove_control": report["queue_remove_control"],
            "picker_dismissed_after_key": report[
                "queue_remove_dismissed_picker"],
            "picker_dismissed": report.get("queue_picker_dismissed", False),
            "removed": removed,
            "retained": retained,
            "retained_received": True,
            "selected_before_removal": report["queue_selected_before_removal"],
            "reopened_tokens": report["queue_reopened_tokens"],
            "main_requests": len(main),
            "follow_requests": len(follow),
            "order": [record["latest_user"][:80] for record in records],
        }
    finally:
        state.release.set()
        tui.close()


def run_btw(base, srv, binary, report):
    root, env = make_root(base, "btw", srv.server_port)
    state = FixtureState("btw")
    srv.state = state
    tui = Tui(binary, root, env)
    try:
        tui.wait_ready()
        tui.submit(BTW_TASK)
        tui.wait_for(lambda: state.paused_started.is_set(), 25,
                     "paused fixture run before /btw")
        tui.wait_streaming()
        tui.pump_for(0.15)
        tui.send("/btw " + SIDE_QUESTION)
        time.sleep(0.4)
        tui.send(b"\r")
        # A slash-command completion can consume the first Enter; retry only
        # when the side request has not reached the fixture.
        deadline = time.monotonic() + 3
        while not state.side_seen.is_set() and time.monotonic() < deadline:
            tui.pump(0.15)
        if not state.side_seen.is_set():
            tui.send(b"\r")
        tui.wait_for(lambda: state.side_seen.is_set(), 15,
                     "/btw side-question request")
        tui.wait_for(lambda: SIDE_ANSWER in tui.visible_text()
                     or SIDE_ANSWER in tui.screen_text(), 15,
                     "/btw side answer")
        assert SIDE_ANSWER in tui.visible_text() or SIDE_ANSWER in tui.screen_text()
        state.release.set()
        tui.wait_visible(BTW_MAIN_DONE)
        # The /btw side answer remains in an active overlay with Escape bound;
        # dismiss it before composing the next normal turn.
        tui.send(b"\x1b")
        tui.pump_for(0.3)
        tui.submit(NEXT_TURN)
        tui.wait_visible(NEXT_DONE)

        records = state.snapshot()
        side = [record for record in records
                if SIDE_QUESTION in user_contents(record)
                or "/btw" in user_contents(record)]
        next_turn = [record for record in records
                     if NEXT_TURN in record["latest_user"]]
        assert side, ("Missing /btw side-question request", records)
        assert next_turn, ("Missing next normal turn request", records)
        context = "\n".join(message.get("content", "")
                            for message in next_turn[-1]["messages"])
        assert SIDE_QUESTION not in context and SIDE_ANSWER not in context, (
            "/btw leaked into the next normal turn context", context[-2000:])
        assert BTW_TASK in context and BTW_MAIN_DONE in context, (
            "Next normal turn lost the main task context", context[-2000:])
        report["scenarios"]["btw"] = {
            "side_requests": len(side),
            "next_turn_requests": len(next_turn),
            "side_answer_visible": True,
            "side_leaked_into_next_turn": False,
        }
    finally:
        state.release.set()
        tui.close()


def default_binary():
    if os.environ.get("OPENCODE_TEST_BINARY"):
        return os.environ["OPENCODE_TEST_BINARY"]
    for path in (Path.home() / ".local/bin/opencode",
                 Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode"):
        if path.is_file():
            return str(path)
    return shutil.which("opencode")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=default_binary())
    args = parser.parse_args()
    if not args.binary:
        parser.error("Pass --binary /path/to/opencode")
    binary = Path(args.binary).absolute()
    version = subprocess.run([str(binary), "--version"], capture_output=True,
                             text=True, timeout=15, check=True).stdout.strip()
    report = {
        "binary": str(binary),
        "version": version,
        "palettes": {},
        "scenarios": {},
    }
    with tempfile.TemporaryDirectory(prefix="opencode-steering-") as tmp, \
            ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        server.daemon_threads = True
        server.state = None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = Path(tmp)
            probe_palette(base, server, binary, report)
            run_steer(base, server, binary, report)
            run_queue(base, server, binary, report)
            run_btw(base, server, binary, report)
        finally:
            server.shutdown()
    if "2.6.7" not in version:
        report["version_note"] = "probe targets installed OpenCode v2.6.7"
    steer = report["scenarios"]["steer"]
    report["native_steering_gap_reported"] = not steer["native_steering_delivered"]
    print("STEERING_REPORT " + json.dumps(report, sort_keys=True), flush=True)
    if steer["native_steering_delivered"]:
        steering_result = "native Enter steering delivered the correction"
    else:
        steering_result = (
            "native Enter steering did not deliver the correction (recorded); "
            "verified Escape interrupt/resubmit fallback delivered it")
    print(f"Steering probe passed command palette capture, {steering_result}, "
          "Ctrl+X then Enter queueing, queued-prompt removal, and /btw context isolation.")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
