"""Collect independent evidence for attention/navigation in a real OpenCode TUI.

This is a capability probe, not an activation or feature test. It runs only an
explicitly supplied OpenCode executable in disposable HOME/XDG and
project directories, with a loopback synthetic provider and no real services,
accounts, memory writes, or credentials. False and unverified observations are
reported as evidence, never converted into claims about native behavior.
"""

import argparse
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import shlex
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from contextlib import contextmanager

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

import attention
if __package__:
    from .verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from verified_versions import SUPPORTED_VERSIONS, canonical_version
from mini_screen import COLUMNS, ROWS, MiniScreen
from test_cli_ux import KEY, Provider, gateway_session

RUN = secrets.token_hex(4).upper()
CURSOR_QUERY = b"\x1b[6n"
CURSOR_RESPONSE = b"\x1b[1;1R"
LOG_LOCK = threading.Lock()

APPROVAL_PARENT = f"ATTN-APPROVAL-PARENT-{RUN}"
APPROVAL_CHILD = f"ATTN-APPROVAL-CHILD-{RUN}"
APPROVAL_CHILD_DESC = f"ATTN-CHILD-DESC-{RUN}"
APPROVAL_CHILD_FILE = "attention-child.txt"
APPROVAL_WAIT = f"ATTN-PARENT-WAITING-{RUN}"
APPROVAL_DONE = f"ATTN-APPROVAL-DONE-{RUN}"
APPROVAL_CHILD_DONE = f"ATTN-CHILD-DONE-{RUN}"
APPROVAL_FOLLOWUP = f"ATTN-PARENT-FOLLOWUP-{RUN}"
APPROVAL_FOLLOWUP_REPLY = f"ATTN-PARENT-FOLLOWUP-REPLY-{RUN}"

UNREAD_A = f"ATTN-UNREAD-A-{RUN}"
UNREAD_A_CHILD = f"ATTN-UNREAD-CHILD-{RUN}"
UNREAD_A_CHILD_DESC = f"ATTN-UNREAD-CHILD-DESC-{RUN}"
UNREAD_A_WAIT = f"ATTN-UNREAD-WAITING-{RUN}"
UNREAD_A_TITLE = f"ATTN-UNREAD-TITLE-A-{RUN}"
UNREAD_B = f"ATTN-UNREAD-B-{RUN}"
UNREAD_B_REPLY = f"ATTN-UNREAD-B-REPLY-{RUN}"
UNREAD_B_TITLE = f"ATTN-UNREAD-TITLE-B-{RUN}"

TEST_PROMPT = f"ATTN-TEST-RUN-{RUN}"
TEST_FAIL = f"ATTN-TEST-FAIL-{RUN}"
TEST_REPLY = f"ATTN-TEST-REPORTED-{RUN}"
JOB_START = f"ATTN-JOB-START-{RUN}"
JOB_CHILD = f"ATTN-JOB-CHILD-{RUN}"
JOB_CHILD_DESC = f"ATTN-JOB-CHILD-DESC-{RUN}"
JOB_OUTPUT = f"ATTN-JOB-OUTPUT-{RUN}"
JOB_PENDING = f"ATTN-JOB-PENDING-{RUN}"
JOB_COMPLETE = f"ATTN-JOB-COMPLETE-{RUN}"

SECRET_PROMPT = f"ATTN-SECRET-RUN-{RUN}"
PREVIEW_PREFIX = f"ATTN-PREVIEW-PREFIX-{RUN}"
FAKE_CREDENTIAL = f"sk-ant-FAKE-{RUN}-0123456789ABCDEF"
SECRET_DONE = f"ATTN-SECRET-DONE-{RUN}"

RECONNECT_PROMPT = f"ATTN-RECONNECT-RUN-{RUN}"
RECONNECT_CHILD = f"ATTN-RECONNECT-CHILD-{RUN}"
RECONNECT_CHILD_DESC = f"ATTN-RECONNECT-DESC-{RUN}"
RECONNECT_OUTPUT = f"ATTN-RECONNECT-OUTPUT-{RUN}"
RECONNECT_PENDING = f"ATTN-RECONNECT-PENDING-{RUN}"
RECONNECT_DONE = f"ATTN-RECONNECT-DONE-{RUN}"

ALLOW_PERMISSIONS = [{"action": "*", "resource": "*", "effect": "allow"}]
ASK_PERMISSIONS = [
    {"action": "*", "resource": "*", "effect": "allow"},
    {"action": "edit", "resource": "*", "effect": "ask"},
    {"action": "write", "resource": "*", "effect": "ask"},
]
PROMPT_MARKERS = (APPROVAL_CHILD_FILE, "Allow once", "Reject")
UNREAD_PROMPT_MARKERS = ("unread-child.txt", "Allow once", "Reject")
PROFILE_RECORD = {
    "kind": "isolated_template_derived_profile",
    "template": "gateway/opencode/opencode.json",
    "effective_operator_profile": False,
    "excluded": ["plugins", "instructions", "mcp", "personal_credentials"],
    "note": "Disposable fixture profile only; not the operator's effective profile.",
}
# Acceptance evidence must carry both locally measured timings even when the
# collection command exits 0 after collecting a scenario.
REQUIRED_ACCEPTANCE_TIMINGS = (
    "failed_test_elapsed_ms",
    "completed_job_elapsed_ms",
)


def content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                for key in ("text", "content"):
                    if isinstance(item.get(key), str):
                        parts.append(item[key])
                        break
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return "" if content is None else str(content)


def user_texts(messages):
    return [content_text(m.get("content")) for m in messages if m.get("role") == "user"]


def child_users(users, *expected):
    return attention.normalize_child_wrappers(users, expected=expected)


def tool_results(messages):
    return [content_text(m.get("content")) for m in messages if m.get("role") == "tool"]


def tool_calls(messages):
    return [c for m in messages for c in (m.get("tool_calls") or [])]


def call_name(call):
    return call.get("function", {}).get("name")


def call_args(call):
    raw = call.get("function", {}).get("arguments", "{}")
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}


def path_key(tools, name):
    props = tools.get(name, {}).get("properties", {})
    return "filePath" if "filePath" in props else "path"


def has_shell(tools):
    return "shell" if "shell" in tools else ("bash" if "bash" in tools else None)


def tool_result_has_failure(messages, tool_call_id):
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        if message.get("tool_call_id") == tool_call_id:
            if TEST_FAIL in json.dumps(message.get("content"), ensure_ascii=False):
                return True
        for field in ("content", "parts"):
            parts = message.get(field)
            if not isinstance(parts, list):
                continue
            for part in parts:
                if (isinstance(part, dict)
                        and part.get("type") in ("tool-result", "tool_result")
                        and part.get("tool_call_id") == tool_call_id
                        and TEST_FAIL in json.dumps(part, ensure_ascii=False)):
                    return True
    return False


assert tool_result_has_failure([
    {"role": "tool", "tool_call_id": "expected", "content": TEST_FAIL}
], "expected")
assert not tool_result_has_failure([
    {"role": "tool", "tool_call_id": "other", "content": TEST_FAIL},
    {"role": "assistant", "content": TEST_FAIL},
], "expected")


def event_log_path(fixture):
    return Path(fixture) / "attention-events.jsonl"


def append_event(fixture, record):
    with LOG_LOCK:
        with event_log_path(fixture).open("a") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")


class AttentionProvider(Provider):
    """Scripted loopback model for the attention/navigation probe scenarios."""

    def log(self, stage, **fields):
        record = {"stage": stage, "epoch_ms": int(time.time() * 1000),
                  "scenario": self.scenario(), **fields}
        append_event(self.server.directory, record)

    def scenario(self):
        path = Path(self.server.directory) / "scenario"
        return path.read_text().strip() if path.exists() else ""

    def send_chat(self, data, delta, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {"id": "chatcmpl-attention", "object": "chat.completion.chunk",
                     "model": data["model"], "created": 1,
                     "choices": [{"index": 0, "delta": part, "finish_reason": reason}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def reply(self, data, text):
        self.send_chat(data, {"role": "assistant", "content": text}, "stop")

    def operation(self, data, name, args, call_id="call_attention"):
        tool = {"index": 0, "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}
        self.send_chat(data, {"role": "assistant", "tool_calls": [tool]}, "tool_calls")

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return super().do_POST()
        if self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        data = json.loads(body)
        if data.get("model") not in ("fixture-light", "fixture-deep"):
            return self.send_error(403)
        messages = data.get("messages", [])
        users = user_texts(messages)
        latest_user = next((u for u in reversed(users)
                            if not u.lstrip().startswith("<background-result")), "")
        tools = {t.get("function", {}).get("name"): t.get("function", {}).get("parameters", {})
                 for t in data.get("tools", []) if isinstance(t, dict)}
        calls = tool_calls(messages)
        results = tool_results(messages)
        all_text = " ".join(content_text(m.get("content")) for m in messages)
        scenario = self.scenario()
        self.log("chat-request", title=not tools, tool_count=len(tools))
        if not tools:
            title = "Attention fixture"
            if scenario == "unread":
                if UNREAD_A in all_text or UNREAD_A_CHILD in all_text:
                    title = UNREAD_A_TITLE
                elif UNREAD_B in all_text:
                    title = UNREAD_B_TITLE
            return self.reply(data, title)

        if scenario == "approval":
            if APPROVAL_PARENT in users:
                if APPROVAL_FOLLOWUP in users and latest_user == APPROVAL_FOLLOWUP:
                    self.log("approval-parent-followup")
                    return self.reply(data, APPROVAL_FOLLOWUP_REPLY)
                if any("<background-result" in u for u in users):
                    self.log("approval-parent-background")
                    return self.reply(data, APPROVAL_DONE)
                if not calls and "subagent" in tools:
                    self.log("approval-parent-dispatch")
                    return self.operation(data, "subagent", {
                        "agent": "general", "description": APPROVAL_CHILD_DESC,
                        "prompt": APPROVAL_CHILD})
                self.log("approval-parent-waiting")
                return self.reply(data, APPROVAL_WAIT)
            if APPROVAL_CHILD in child_users(users, APPROVAL_CHILD):
                if not calls:
                    if "edit" not in tools:
                        self.log("approval-child-missing-edit")
                        return self.reply(data, "edit tool unavailable")
                    self.log("approval-child-edit-request")
                    return self.operation(data, "edit", {
                        path_key(tools, "edit"): APPROVAL_CHILD_FILE,
                        "oldString": "before", "newString": "after"})
                rejected = bool(results) and (
                    "permission.rejected" in results[-1]
                    or "rejected" in results[-1].lower()
                    or "not allowed" in results[-1].lower())
                self.log("approval-child-after-result", rejected=rejected)
                return self.reply(data, f"{APPROVAL_CHILD_DONE}-REJECTED" if rejected
                                  else APPROVAL_CHILD_DONE)

        if scenario == "unread":
            if UNREAD_A in users:
                if not calls and "subagent" in tools:
                    self.log("unread-a-dispatch")
                    return self.operation(data, "subagent", {
                        "agent": "general", "description": UNREAD_A_CHILD_DESC,
                        "prompt": UNREAD_A_CHILD})
                self.log("unread-a-waiting")
                return self.reply(data, UNREAD_A_WAIT)
            if UNREAD_A_CHILD in child_users(users, UNREAD_A_CHILD):
                if not calls and "edit" in tools:
                    self.log("unread-child-edit-request")
                    return self.operation(data, "edit", {
                        path_key(tools, "edit"): "unread-child.txt",
                        "oldString": "before", "newString": "after"})
                return self.reply(data, "ATTN-UNREAD-CHILD-DONE")
            if UNREAD_B in users:
                self.log("unread-b-reply")
                return self.reply(data, UNREAD_B_REPLY)

        if scenario == "failed_job":
            if any("<background-result" in u and (JOB_CHILD in u or JOB_OUTPUT in u)
                   for u in users):
                self.log("job-background-delivered")
                return self.reply(data, JOB_COMPLETE)
            if latest_user == JOB_START:
                dispatched = any(call_name(c) == "subagent" and JOB_CHILD in str(call_args(c))
                                 for c in calls)
                if not dispatched and "subagent" in tools:
                    self.log("job-dispatch")
                    return self.operation(data, "subagent", {
                        "agent": "general", "description": JOB_CHILD_DESC,
                        "prompt": JOB_CHILD})
                self.log("job-pending")
                return self.reply(data, JOB_PENDING)
            if latest_user == TEST_PROMPT:
                if not calls:
                    shell = has_shell(tools)
                    if not shell:
                        self.log("test-missing-shell")
                        return self.reply(data, "shell tool unavailable")
                    code = f"print({TEST_FAIL!r}); raise SystemExit(1)"
                    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
                    self.log("test-command-dispatched")
                    return self.operation(data, shell, {"command": command})
                call_id = calls[-1].get("id") if calls else None
                messages = data.get("messages", []) if isinstance(data, dict) else []

                if tool_result_has_failure(messages, call_id):
                    self.log("test-failure-result-observed")
                else:
                    self.log("test-failure-result-missing")
                return self.reply(data, TEST_REPLY)
            if JOB_CHILD in child_users(users, JOB_CHILD):
                self.log("job-child-responded")
                return self.reply(data, JOB_OUTPUT)

        if scenario == "redaction":
            if SECRET_PROMPT in users:
                if not calls:
                    shell = has_shell(tools)
                    if not shell:
                        self.log("secret-missing-shell")
                        return self.reply(data, "shell tool unavailable")
                    code = ("from pathlib import Path; "
                            f"print({PREVIEW_PREFIX!r} + ' ' + Path('fake-secret.txt').read_text().strip())")
                    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
                    self.log("secret-command-dispatched")
                    return self.operation(data, shell, {"command": command})
                self.log("secret-tool-result-observed")
                return self.reply(data, SECRET_DONE)

        if scenario == "reconnect":
            if RECONNECT_PROMPT in users:
                if any("<background-result" in u and (RECONNECT_CHILD in u or RECONNECT_OUTPUT in u)
                       for u in users):
                    self.log("reconnect-parent-complete")
                    return self.reply(data, RECONNECT_DONE)
                if not calls and "subagent" in tools:
                    self.log("reconnect-parent-dispatch")
                    return self.operation(data, "subagent", {
                        "agent": "general", "description": RECONNECT_CHILD_DESC,
                        "prompt": RECONNECT_CHILD})
                self.log("reconnect-parent-waiting")
                return self.reply(data, RECONNECT_PENDING)
            if RECONNECT_CHILD in child_users(users, RECONNECT_CHILD):
                self.log("reconnect-child-responded")
                return self.reply(data, RECONNECT_OUTPUT)

        self.log("unmatched-request", tools=sorted(tools))
        return self.reply(data, "ATTENTION-UNMATCHED")


def write_scenario(fixture, name):
    (Path(fixture) / "scenario").write_text(name)


def scenario_events(fixture, name):
    path = event_log_path(fixture)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("scenario") == name:
            rows.append(record)
    return rows


def last_event_ms(fixture, scenario, stage):
    for row in reversed(scenario_events(fixture, scenario)):
        if row.get("stage") == stage:
            return row.get("epoch_ms")
    return None


def elapsed_ms(start_ms, end_ms):
    if start_ms is None or end_ms is None:
        return None
    return max(0, int(end_ms - start_ms))


def visible_elapsed_ms(start_ms, visible, visible_ms):
    """Return elapsed time only when the marker was actually visible on a complete frame."""
    if not visible:
        return None
    return elapsed_ms(start_ms, visible_ms)


def duplicate_replay_observed(*, resumed, provider_requests, before_stats, after_stats,
                              before_occurrences, after_occurrences):
    """Detect observable reconnect replay; unavailable measurements stay unverified."""
    if not resumed:
        return None
    if (before_stats is None or after_stats is None
            or before_occurrences is None or after_occurrences is None
            or provider_requests is None):
        return None
    return bool(
        provider_requests > 0
        or after_stats.get("rows_with_marker", 0) > before_stats.get("rows_with_marker", 0)
        or after_stats.get("occurrences", 0) > before_stats.get("occurrences", 0)
        or after_occurrences > before_occurrences)


def duplicate_alert_observed(*, duplicate_replay, alert_words_visible):
    """Require both replay evidence and visible alert wording to claim a duplicate alert."""
    if duplicate_replay is None or alert_words_visible is None:
        return None
    return bool(duplicate_replay and alert_words_visible)


def _record(value):
    return value if isinstance(value, dict) else {}


def unread_tab_record(observations):
    """Record native unread-tab observations and the fallback decision."""
    observations = _record(observations)
    observed = observations.get("native_unread_indicator_observed")
    if observed is True:
        decision = "native_unread_tab_observed_fallback_not_required"
    elif observed is False:
        decision = "native_unread_tab_not_observed_fallback_attention_index"
    else:
        decision = "unread_tab_unverified"
    return {
        "native_unread_tab_observed": observed,
        "observation": {
            "active_view_contains_inactive_title": observations.get(
                "active_view_contains_inactive_title"),
            "active_view_contains_unread_word": observations.get(
                "active_view_contains_unread_word"),
            "session_list_opened": observations.get("session_list_opened"),
            "session_list_shows_inactive_title": observations.get(
                "session_list_shows_inactive_title"),
            "session_list_shows_both_titles": observations.get(
                "session_list_shows_both_titles"),
        },
        "fallback_decision": decision,
        "effective_profile": dict(PROFILE_RECORD),
    }


def fallback_decision_record(evidence):
    """Combine unread, child-navigation and redaction observations for acceptance."""
    scenarios = _record(_record(evidence).get("scenarios"))
    unread = _record(scenarios.get("unread"))
    approval = _record(scenarios.get("approval"))
    redaction = _record(scenarios.get("redaction"))
    native_unread = unread.get("native_unread_indicator_observed")
    child_navigation = approval.get("child_session_navigated")
    redaction_omits = redaction.get("preview_omits_fake_credential")
    if native_unread is True:
        decision = "native_unread_tab_observed_fallback_not_required"
    elif native_unread is False and child_navigation is False and redaction_omits is True:
        decision = "native_unread_tab_not_observed_use_compact_fallback"
    else:
        decision = "fallback_decision_unverified"
    return {
        "effective_profile": dict(PROFILE_RECORD),
        "native_unread_tab": unread_tab_record(unread),
        "reused_observations": {
            "child_session_navigated": child_navigation,
            "preview_omits_fake_credential": redaction_omits,
        },
        "decision": decision,
    }


def acceptance_timing_failures(evidence):
    """Return missing failed-test/completed-job timings, independent of exit 0."""
    scenarios = _record(_record(evidence).get("scenarios"))
    failed = _record(scenarios.get("failed_job"))
    failures = []
    for field in REQUIRED_ACCEPTANCE_TIMINGS:
        value = failed.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            failures.append(field)
    return failures


def strict_acceptance_failures(evidence):
    """Fail strict runs on uncollected scenarios or missing required timings."""
    scenarios = _record(_record(evidence).get("scenarios"))
    failures = []
    for name, scenario in sorted(scenarios.items()):
        if not isinstance(scenario, dict) or scenario.get("status") != "collected":
            failures.append(f"scenario {name} was not collected")
    for field in acceptance_timing_failures(evidence):
        failures.append(f"required timing missing: {field}")
    return failures


def acceptance_evidence(evidence):
    failures = acceptance_timing_failures(evidence)
    return {
        "failure_visible": bool(failures),
        "missing_required_timings": failures,
        "required_timings": list(REQUIRED_ACCEPTANCE_TIMINGS),
        "fallback_decision": fallback_decision_record(evidence),
    }


def failed_test_timing(dispatch_ms, raw_output, report):
    """Measure failed-test discovery from the visible failure report, not raw output.

    `raw_output` and `report` are marker observations with `visible` and
    `visible_ms` fields. Raw shell output remains a separate observation because
    the installed TUI may collapse or omit it while still showing the model's
    failure report.
    """
    raw = raw_output if isinstance(raw_output, dict) else {}
    reported = report if isinstance(report, dict) else {}
    raw_visible = bool(raw.get("visible"))
    report_visible = bool(reported.get("visible"))
    raw_elapsed = visible_elapsed_ms(dispatch_ms, raw_visible, raw.get("visible_ms"))
    report_elapsed = visible_elapsed_ms(
        dispatch_ms, report_visible, reported.get("visible_ms"))
    return {
        "failed_test_output_visible": raw_visible,
        "failed_test_output_elapsed_ms": raw_elapsed,
        "failed_test_report_visible": report_visible,
        "failed_test_elapsed_ms": report_elapsed,
        "failed_test_detection_source": (
            "report" if report_elapsed is not None else None),
    }


class PtySession:
    def __init__(self, binary, project, env, extra_args=None):
        self.raw = bytearray()
        self.screen = MiniScreen()
        self.cursor_scan = 0
        self.screen_offset = 0
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        command = [str(binary), "--standalone", *(extra_args or [])]
        self.proc = subprocess.Popen(command, cwd=project, env=env, stdin=slave,
                                     stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        self.inputs = []

    def pump(self, timeout):
        if not select.select([self.master], [], [], max(0, timeout))[0]:
            return False
        try:
            chunk = os.read(self.master, 65536)
        except OSError as exc:
            if exc.errno == errno.EIO:
                return False
            raise
        if not chunk:
            return False
        self.raw.extend(chunk)
        while True:
            at = self.raw.find(CURSOR_QUERY, self.cursor_scan)
            if at < 0:
                self.cursor_scan = max(self.cursor_scan, len(self.raw) - (len(CURSOR_QUERY) - 1))
                break
            end = at + len(CURSOR_QUERY)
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
        return True

    def wait_for(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            self.pump(min(0.2, max(0.0, remaining)))
            if self.screen.ready and predicate(self.screen):
                return True, time.time() * 1000
            if self.proc.poll() is not None:
                try:
                    if not select.select([self.master], [], [], 0)[0]:
                        break
                except (OSError, ValueError):
                    break
        if self.screen.ready and predicate(self.screen):
            return True, time.time() * 1000
        return False, None

    def wait_condition(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            self.pump(min(0.2, max(0.0, remaining)))
            if self.screen.ready and predicate():
                return True, time.time() * 1000
        return bool(predicate()), None

    def sleep_pump(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.pump(min(0.15, max(0.0, deadline - time.monotonic())))

    def monitor_marker(self, marker, timeout, *, settle=0.0, alert_words=()):
        """Watch complete frames for one marker and keep the legacy result shape."""
        return self.monitor_markers((marker,), timeout, settle=settle,
                                    alert_words=alert_words)

    def monitor_markers(self, markers, timeout, *, settle=0.0, alert_words=(),
                        done=()):
        """Watch complete frames for several markers, stopping on `done` markers."""
        markers = tuple(markers)
        done_markers = set(done) if done else set(markers)
        deadline = time.monotonic() + timeout
        first_ms = {}
        max_occurrences = {marker: 0 for marker in markers}
        settle_deadline = None
        seen_done = False
        words = tuple(alert_words)
        seen_words = set()
        while time.monotonic() < deadline:
            self.pump(min(0.2, max(0.0, deadline - time.monotonic())))
            if self.screen.ready:
                now_ms = time.time() * 1000
                for marker in markers:
                    occurrences = self.occurrences(marker)
                    if occurrences > max_occurrences[marker]:
                        max_occurrences[marker] = occurrences
                    if occurrences and marker not in first_ms:
                        first_ms[marker] = now_ms
                text = self.screen_text().lower()
                seen_words.update(word for word in words if word in text)
                if not seen_done and any(m in first_ms for m in done_markers):
                    seen_done = True
                    settle_deadline = time.monotonic() + settle
                if seen_done and (
                        settle <= 0 or (settle_deadline is not None
                                        and time.monotonic() >= settle_deadline)):
                    break
            if self.proc.poll() is not None:
                try:
                    if not select.select([self.master], [], [], 0)[0]:
                        break
                except (OSError, ValueError):
                    break
        markers_visible = {marker: marker in first_ms for marker in markers}
        if len(markers) == 1:
            visible = markers_visible[markers[0]]
            visible_ms = first_ms.get(markers[0])
            occurrences = max_occurrences[markers[0]]
        else:
            first_done = next((marker for marker in markers
                               if marker in done_markers and marker in first_ms), None)
            visible = first_done is not None
            visible_ms = first_ms.get(first_done) if first_done else None
            occurrences = sum(max_occurrences.values())
        return {
            "visible": visible,
            "visible_ms": visible_ms,
            "markers_visible": markers_visible,
            "first_visible_ms": dict(first_ms),
            "max_occurrences": occurrences,
            "alert_words": seen_words,
        }

    def send(self, payload, label):
        if isinstance(payload, str):
            payload = payload.encode()
        stamp = int(time.time() * 1000)
        while payload:
            written = os.write(self.master, payload)
            if not written:
                raise OSError("PTY did not accept input")
            payload = payload[written:]
        self.inputs.append({"label": label, "epoch_ms": stamp})

    def submit(self, text, label):
        self.send(text, label + ".text")
        self.wait_condition(lambda: self.contains(text), 10)
        self.sleep_pump(0.15)
        self.send("\r", label + ".enter")
        self.sleep_pump(0.1)

    def chord(self, leader, key, label):
        self.send(leader, label + ".leader")
        self.sleep_pump(0.25)
        self.send(key, label + ".key")
        self.sleep_pump(0.7)

    def contains(self, text):
        return self.screen.contains(text)

    def screen_text(self):
        return "\n".join("".join(line).rstrip() for line in self.screen.lines)

    def occurrences(self, text):
        return sum("".join(line).count(text) for line in self.screen.lines)

    def terminate(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    self.proc.kill()
                self.proc.wait()
        try:
            os.close(self.master)
        except OSError:
            pass


def select_orchestrator(session, obs):
    """Best-effort switch to the configured primary agent when the TUI ignores default_agent."""
    already = bool(re.search(r"orchestrator", session.screen_text(), re.I))
    record = {"already_visible": already, "attempts": [], "orchestrator_visible": already}
    if already:
        obs["agent_selection"] = record
        return
    for step in range(1, 5):
        before = session.screen_text()
        session.send(b"\x1b[Z", f"cycle_agent_{step}")
        session.wait_condition(
            lambda: session.screen_text() != before
            or bool(re.search(r"orchestrator", session.screen_text(), re.I)),
            2.0)
        after = session.screen_text()
        visible = bool(re.search(r"orchestrator", after, re.I))
        record["attempts"].append({
            "step": step,
            "screen_changed": after != before,
            "orchestrator_visible": visible,
        })
        if visible:
            record["orchestrator_visible"] = True
            break
    obs["agent_selection"] = record


@contextmanager
def isolated_home(gateway, *, permissions, name):
    with tempfile.TemporaryDirectory(prefix=f"opencode-attention-{name}-") as temp:
        root = Path(temp)
        project = root / f"attention-worktree-{RUN.lower()}"
        for directory in ("home", "config/opencode", "data", "cache", "state", "tmp"):
            (root / directory).mkdir(parents=True, exist_ok=True)
        project.mkdir()
        template = json.loads((HERE / "opencode.json").read_text())
        provider = json.loads(json.dumps(template["providers"]["local-gateway"]))
        provider["settings"] = {"apiKey": "{env:OPENCODE_GATEWAY_KEY}",
                                "baseURL": gateway["OPENCODE_FIXTURE_GATEWAY"]}
        provider["models"] = {key: value for key, value in provider["models"].items()
                              if key in ("auto", "work")}
        if "auto" not in provider["models"]:
            raise ValueError("template profile lacks local-gateway/auto")
        agents = {key: value for key, value in template.get("agents", {}).items()
                  if key in ("orchestrator", "general", "explore")}
        for agent in agents.values():
            if isinstance(agent, dict):
                agent["permissions"] = json.loads(json.dumps(permissions))
        config = {
            "default_agent": template.get("default_agent", "orchestrator"),
            "model": "local-gateway/auto",
            "enabled_providers": ["local-gateway"],
            "providers": {"local-gateway": provider},
            "policies": template.get("policies", []),
            "agents": agents,
            "permissions": permissions,
        }
        conf = root / "config/opencode/opencode.json"
        conf.write_text(json.dumps(config, indent=2))
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root / "home"),
            "TERM": "xterm-256color",
            "LANG": "en_US.UTF-8",
            "TMPDIR": str(root / "tmp"),
            "OPENCODE_CONFIG": str(conf),
            "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
            "OPENCODE_DIRECT_TRACE": "1",
        }
        for key in ("config", "data", "cache", "state"):
            env[f"XDG_{key.upper()}_HOME"] = str(root / key)
        yield root, env, project, conf


def database_root(root):
    try:
        return next(Path(root).rglob("opencode.db"))
    except StopIteration:
        return None


def open_database(root):
    path = database_root(root)
    if not path:
        return None
    try:
        return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return None


def table_names(conn):
    return [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]


def quote_identifier(name):
    return '"' + name.replace('"', '""') + '"'


def db_session_count(root):
    conn = open_database(root)
    if conn is None:
        return None
    try:
        tables = table_names(conn)
        if "session" not in tables:
            return None
        return conn.execute("SELECT count(*) FROM session").fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def db_latest_session_id(root):
    conn = open_database(root)
    if conn is None:
        return None
    try:
        if "session" not in table_names(conn):
            return None
        columns = [row[1] for row in conn.execute("PRAGMA table_info(session)")]
        if "id" not in columns:
            return None
        row = conn.execute("SELECT id FROM session ORDER BY rowid DESC LIMIT 1").fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def db_marker_stats(root, marker):
    conn = open_database(root)
    if conn is None:
        return None
    rows_with = 0
    occurrences = 0
    tables_scanned = 0
    try:
        tables = table_names(conn)
        for table in tables:
            try:
                columns = [row[1] for row in conn.execute(f"PRAGMA table_info({quote_identifier(table)})")]
                if "data" not in columns:
                    continue
                tables_scanned += 1
                for (value,) in conn.execute(f"SELECT data FROM {quote_identifier(table)}"):
                    if isinstance(value, bytes):
                        text = value.decode("utf-8", "replace")
                    else:
                        text = str(value)
                    count = text.count(marker)
                    if count:
                        rows_with += 1
                        occurrences += count
            except sqlite3.Error:
                continue
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return {"tables_scanned": tables_scanned, "rows_with_marker": rows_with,
            "occurrences": occurrences}


def scenario_approval(gateway):
    fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
    write_scenario(fixture, "approval")
    obs = {"status": "unverified", "unverified": []}
    with isolated_home(gateway, permissions=ASK_PERMISSIONS, name="approval") as (
            root, env, project, _conf):
        target = project / APPROVAL_CHILD_FILE
        target.write_text("before\n")
        session = PtySession(gateway["binary"], project, env)
        try:
            started, _ = session.wait_for(lambda s: s.contains("Auto"), 35)
            obs["tui_started"] = bool(started)
            if not started:
                obs["unverified"].append("TUI did not show configured model name Auto")
                obs["exit_status"] = session.proc.poll()
                return obs
            select_orchestrator(session, obs)
            session.submit(APPROVAL_PARENT, "submit-parent")
            waiting, _ = session.wait_for(lambda s: s.contains(APPROVAL_WAIT), 35)
            obs["parent_waiting_marker_visible"] = bool(waiting)
            prompt, prompt_ms = session.wait_for(
                lambda s: all(s.contains(m) for m in PROMPT_MARKERS), 25)
            obs["approval_prompt_visible_before_nav"] = bool(prompt)
            obs["child_started"] = any(
                r["stage"] == "approval-child-edit-request"
                for r in scenario_events(fixture, "approval"))
            obs["parent_process_alive_while_approval_pending"] = session.proc.poll() is None
            obs["parent_waiting_visible_at_prompt"] = session.contains(APPROVAL_WAIT)
            obs["child_file_path_visible"] = session.contains(APPROVAL_CHILD_FILE) if prompt else None
            attempts = []
            for label, leader, key in (
                ("session_child_cycle leader+right", b"\x18", b"\x1b[C"),
                ("session_child_cycle_reverse leader+left", b"\x18", b"\x1b[D"),
            ):
                before = session.screen_text()
                session.chord(leader, key, label)
                session.sleep_pump(1.0)
                after = session.screen_text()
                attempt = {
                    "control": label,
                    "screen_changed": after != before,
                    "child_marker_visible": any(session.contains(m) for m in (
                        APPROVAL_CHILD, APPROVAL_CHILD_DESC, APPROVAL_CHILD_DONE)),
                    "child_prompt_or_path_visible": (
                        session.contains(APPROVAL_CHILD_FILE)
                        or all(session.contains(m) for m in ("Allow once", "Reject"))),
                }
                attempts.append(attempt)
                if attempt["child_marker_visible"]:
                    break
            obs["navigation_attempts"] = attempts
            navigated = any(session.contains(m) for m in (
                APPROVAL_CHILD, APPROVAL_CHILD_DESC, APPROVAL_CHILD_DONE)) or any(
                a["child_marker_visible"] for a in attempts)
            obs["child_session_navigated"] = bool(navigated)
            obs["approval_prompt_visible_after_nav"] = all(
                session.contains(m) for m in PROMPT_MARKERS)
            obs["project_basename_visible_in_child_view"] = (
                session.contains(project.name) if navigated else None)
            worktree_seen = (
                bool(re.search(r"worktree", session.screen_text(), re.I))
                if navigated else None)
            if obs["approval_prompt_visible_after_nav"]:
                decision_ms = int(time.time() * 1000)
                session.send("\r", "allow-once")
                obs["approval_decision_sent"] = True
                obs["approval_prompt_to_decision_ms"] = (
                    max(0, decision_ms - int(prompt_ms)) if prompt_ms is not None else None)
                completed, _ = session.wait_condition(
                    lambda: any(r["stage"] == "approval-child-after-result"
                                for r in scenario_events(fixture, "approval"))
                    or target.read_text().strip() == "after", 30)
                obs["child_completion_observed"] = bool(completed)
                obs["child_edit_applied"] = target.read_text().strip() == "after"
                session.wait_for(lambda s: s.contains(APPROVAL_DONE), 20)
            else:
                obs["approval_decision_sent"] = False
                obs["child_completion_observed"] = False
                obs["child_edit_applied"] = False
                obs["unverified"].append("Approval prompt was not visible; approval was not exercised")
            if obs["approval_decision_sent"] and not obs["child_session_navigated"]:
                before = session.screen_text()
                session.chord(b"\x18", b"\x1b[C", "session_child_cycle_after_approval")
                session.sleep_pump(1.0)
                after = session.screen_text()
                post_attempt = {
                    "control": "session_child_cycle after approval",
                    "screen_changed": after != before,
                    "child_marker_visible": any(session.contains(m) for m in (
                        APPROVAL_CHILD, APPROVAL_CHILD_DESC, APPROVAL_CHILD_DONE)),
                    "child_prompt_or_path_visible": session.contains(APPROVAL_CHILD_FILE),
                }
                obs["navigation_attempts"].append(post_attempt)
                if post_attempt["child_marker_visible"]:
                    obs["child_session_navigated"] = True
                    obs["project_basename_visible_in_child_view"] = (
                        session.contains(project.name))
                    worktree_seen = bool(re.search(
                        r"worktree", session.screen_text(), re.I))
            returned_attempts = []
            before = session.screen_text()
            session.chord(b"\x18", b"\x1b[A", "session_parent leader+up")
            session.sleep_pump(1.0)
            after = session.screen_text()
            parent_visible = any(session.contains(m) for m in (
                APPROVAL_PARENT, APPROVAL_WAIT, APPROVAL_DONE))
            returned_attempts.append({
                "control": "session_parent leader+up",
                "screen_changed": after != before,
                "parent_marker_visible": parent_visible,
            })
            if not parent_visible:
                before = session.screen_text()
                session.chord(b"\x18", b"\x1b[D",
                              "session_child_cycle_reverse leader+left")
                session.sleep_pump(1.0)
                after = session.screen_text()
                parent_visible = any(session.contains(m) for m in (
                    APPROVAL_PARENT, APPROVAL_WAIT, APPROVAL_DONE))
                returned_attempts.append({
                    "control": "session_child_cycle_reverse leader+left",
                    "screen_changed": after != before,
                    "parent_marker_visible": parent_visible,
                })
            obs["return_parent_attempts"] = returned_attempts
            obs["returned_to_parent"] = bool(parent_visible)
            if parent_visible:
                session.wait_for(lambda s: s.contains(APPROVAL_DONE), 15)
                session.submit(APPROVAL_FOLLOWUP, "submit-parent-followup")
                replied, _ = session.wait_for(
                    lambda s: s.contains(APPROVAL_FOLLOWUP_REPLY), 25)
                obs["parent_followup_replied"] = bool(replied)
                obs["parent_stays_active_after_child"] = bool(replied)
            else:
                obs["parent_followup_replied"] = None
                obs["parent_stays_active_after_child"] = None
                obs["unverified"].append(
                    "Parent view was not re-established; parent follow-up was not exercised")
            obs["native_worktree_label_observed"] = (
                worktree_seen if obs["child_session_navigated"] else None)
            if obs["native_worktree_label_observed"] is not True:
                obs["unverified"].append(
                    "Native worktree identity/label was not verified from screen replay")
            fallback_events = []
            if obs.get("child_started") or obs.get("approval_prompt_visible_before_nav"):
                fallback_events.append({
                    "kind": "approval",
                    "id": f"approval-{RUN}",
                    "session": APPROVAL_CHILD,
                    "parent_session": APPROVAL_PARENT,
                    "worktree": str(project),
                    "resource": APPROVAL_CHILD_FILE,
                    "preview": APPROVAL_CHILD_FILE,
                })
            fallback_report = attention.build_report(fallback_events)
            pending_item = (fallback_report["items"][0]
                            if fallback_report["items"] else None)
            obs["fallback_attention_indicator"] = fallback_report["indicator"]
            expected_target = {
                "session": APPROVAL_CHILD,
                "parent_session": APPROVAL_PARENT,
                "worktree": str(project),
            }
            obs["fallback_pending_located"] = bool(
                pending_item
                and pending_item["kind"] == "approval"
                and pending_item["target"] == expected_target)
            locate_index = attention.AttentionIndex()
            locate_index.ingest(fallback_events)
            located_by_parent = locate_index.locate(
                kind="approval", session=APPROVAL_PARENT, worktree=str(project))
            obs["fallback_pending_located_by_parent_and_worktree"] = bool(
                located_by_parent
                and located_by_parent.get("target") == expected_target)
            obs["fallback_pending_navigation_target"] = (
                pending_item["target"] if pending_item else None)
            obs["effective_profile"] = dict(PROFILE_RECORD)
            obs["status"] = "collected" if obs["tui_started"] else "unverified"
        finally:
            session.terminate()
    return obs


def scenario_unread(gateway):
    fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
    write_scenario(fixture, "unread")
    obs = {"status": "unverified", "unverified": [],
           "session_list_shows_both_titles": None,
           "session_list_shows_inactive_title": None,
           "session_list_shows_child_description": None}
    with isolated_home(gateway, permissions=ASK_PERMISSIONS, name="unread") as (
            root, env, project, _conf):
        (project / "unread-child.txt").write_text("before\n")
        session = PtySession(gateway["binary"], project, env)
        try:
            started, _ = session.wait_for(lambda s: s.contains("Auto"), 35)
            obs["tui_started"] = bool(started)
            if not started:
                obs["unverified"].append("TUI did not show configured model name Auto")
                obs["exit_status"] = session.proc.poll()
                return obs
            select_orchestrator(session, obs)
            obs["session_count_before"] = db_session_count(root)
            session.submit(UNREAD_A, "submit-session-a")
            a_waiting, _ = session.wait_for(lambda s: s.contains(UNREAD_A_WAIT), 35)
            obs["session_a_waiting_visible"] = bool(a_waiting)
            prompt, _ = session.wait_for(
                lambda s: all(s.contains(m) for m in UNREAD_PROMPT_MARKERS), 20)
            obs["session_a_approval_prompt_visible"] = bool(prompt)
            obs["session_a_activity_pending"] = bool(
                prompt or any(r["stage"] == "unread-child-edit-request"
                              for r in scenario_events(fixture, "unread")))
            before_new = session.screen_text()
            session.chord(b"\x18", b"n", "session_new leader+n")
            session.sleep_pump(1.5)
            after_new = session.screen_text()
            obs["session_count_after_new"] = db_session_count(root)
            db_grew = (
                obs["session_count_before"] is not None
                and obs["session_count_after_new"] is not None
                and obs["session_count_after_new"] > obs["session_count_before"])
            created = db_grew if obs["session_count_before"] is not None else (
                after_new != before_new)
            obs["second_session_created_via_key"] = bool(created)
            b_reply = False
            if created:
                session.submit(UNREAD_B, "submit-session-b")
                b_reply, _ = session.wait_for(lambda s: s.contains(UNREAD_B_REPLY), 30)
                obs["session_b_reply_visible"] = bool(b_reply)
                session.wait_for(lambda s: s.contains(UNREAD_A_TITLE), 3)
                obs["active_view_contains_inactive_title"] = (
                    session.contains(UNREAD_A_TITLE) if b_reply else None)
                active_text = re.sub(
                    r"ATTN-[A-Z0-9-]+", " ", session.screen_text()).lower()
                obs["active_view_contains_unread_word"] = "unread" in active_text
                obs["active_view_contains_pending_or_approval_word"] = any(
                    word in active_text for word in ("pending", "approval", "permission"))
                obs["inactive_activity_pending_while_b_active"] = any(
                    r["stage"] == "unread-child-edit-request"
                    for r in scenario_events(fixture, "unread"))
            else:
                obs["session_b_reply_visible"] = None
                obs["active_view_contains_inactive_title"] = None
                obs["active_view_contains_unread_word"] = None
                obs["active_view_contains_pending_or_approval_word"] = None
                obs["inactive_activity_pending_while_b_active"] = None
                obs["unverified"].append(
                    "leader+n did not create a second session while the child approval "
                    "was pending; inactive-session activity was not exercised")
            before_list = session.screen_text()
            session.chord(b"\x18", b"l", "session_list leader+l")
            session.sleep_pump(1.5)
            after_list = session.screen_text()
            obs["session_list_opened"] = after_list != before_list
            if obs["session_list_opened"]:
                obs["session_list_shows_inactive_title"] = session.contains(UNREAD_A_TITLE)
                obs["session_list_shows_both_titles"] = bool(
                    created
                    and session.contains(UNREAD_A_TITLE)
                    and session.contains(UNREAD_B_TITLE))
                obs["session_list_shows_child_description"] = session.contains(
                    UNREAD_A_CHILD_DESC)
            else:
                obs["session_list_shows_inactive_title"] = False
                obs["session_list_shows_both_titles"] = False
                obs["session_list_shows_child_description"] = False
            session.send("\x1b", "close-session-list")
            session.sleep_pump(0.5)
            obs["native_unread_indicator_observed"] = bool(
                obs["active_view_contains_inactive_title"]
                or obs["active_view_contains_unread_word"])
            if not obs["native_unread_indicator_observed"]:
                obs["unverified"].append(
                    "No textual unread/tab indicator was visible on the active screen; "
                    "icon-only or graphical indicators are outside MiniScreen text replay")
            if not obs["session_list_shows_both_titles"]:
                obs["unverified"].append(
                    "Session list did not show both fixture titles; session switching and "
                    "tab presentation remain unverified")
            unread_record = unread_tab_record(obs)
            obs["native_unread_tab_behavior"] = unread_record
            obs["native_unread_tab_observed"] = unread_record[
                "native_unread_tab_observed"]
            obs["fallback_decision"] = unread_record["fallback_decision"]
            obs["effective_profile"] = dict(PROFILE_RECORD)
            if obs["native_unread_tab_observed"]:
                obs["fallback_attention_indicator"] = "attention: clear"
            else:
                unread_fallback = attention.build_report([{
                    "kind": "unread_tab",
                    "id": f"unread-{RUN}",
                    "session": UNREAD_A,
                    "worktree": str(project),
                    "resource": UNREAD_A_CHILD_DESC,
                }])
                obs["fallback_attention_indicator"] = unread_fallback["indicator"]
            obs["status"] = "collected"
        finally:
            session.terminate()
    return obs


def scenario_failed_job(gateway):
    fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
    write_scenario(fixture, "failed_job")
    obs = {"status": "unverified", "unverified": []}
    with isolated_home(gateway, permissions=ALLOW_PERMISSIONS, name="failed-job") as (
            _root, env, project, _conf):
        session = PtySession(gateway["binary"], project, env)
        try:
            started, _ = session.wait_for(lambda s: s.contains("Auto"), 35)
            obs["tui_started"] = bool(started)
            if not started:
                obs["unverified"].append("TUI did not show configured model name Auto")
                obs["exit_status"] = session.proc.poll()
                return obs
            select_orchestrator(session, obs)
            session.submit(TEST_PROMPT, "submit-failed-test")
            # Capture raw shell failure output and the model's visible failure
            # report separately; the report may appear after collapsed output.
            observed = session.monitor_markers(
                (TEST_FAIL, TEST_REPLY), 35, done=(TEST_REPLY,))
            raw_output = {
                "visible": observed["markers_visible"][TEST_FAIL],
                "visible_ms": observed["first_visible_ms"].get(TEST_FAIL),
            }
            failure_report = {
                "visible": observed["markers_visible"][TEST_REPLY],
                "visible_ms": observed["first_visible_ms"].get(TEST_REPLY),
            }
            dispatch_ms = last_event_ms(fixture, "failed_job", "test-command-dispatched")
            timing = failed_test_timing(dispatch_ms, raw_output, failure_report)
            obs.update(timing)
            obs["failed_test_elapsed_basis"] = (
                "provider dispatched fixture shell test to first observed complete "
                "screen frame containing the model's visible failure report; raw "
                "shell output visibility is measured separately")
            visible = timing["failed_test_output_visible"]
            report_visible = timing["failed_test_report_visible"]
            obs["failure_status_visible"] = (
                any(token in session.screen_text().lower()
                    for token in ("exit code 1", "failed", "error"))
                if visible or report_visible else None)
            confirmed_ms = last_event_ms(
                fixture, "failed_job", "test-failure-result-observed")
            missing_ms = last_event_ms(
                fixture, "failed_job", "test-failure-result-missing")
            obs["failed_test_result_confirmed"] = confirmed_ms is not None
            obs["failed_test_result_missing"] = missing_ms is not None
            failed_report = attention.build_report([{
                "kind": "failed_test",
                "id": f"failed-test-{RUN}",
                "session": TEST_PROMPT,
                "worktree": str(project),
                "description": "fixture failing test",
                "preview": TEST_REPLY,
            }] if report_visible and confirmed_ms is not None else [])
            obs["fallback_failed_test_indicator"] = failed_report["indicator"]
            obs["fallback_failed_test_located"] = bool(failed_report["items"])
            if not report_visible:
                obs["unverified"].append(
                    "Failed fixture test report was not visible on screen")
            if not visible:
                obs["unverified"].append(
                    "Raw failed fixture test output was not visible on screen; "
                    "detection timing is measured from the visible failure report")
            if report_visible and not visible:
                obs["native_failed_test_visibility_gap"] = (
                    "raw failed-test output was not visible; the model failure "
                    "report was used for failed-test detection timing")
            session.submit(JOB_START, "submit-completed-job")
            completed = session.monitor_marker(JOB_COMPLETE, 40)
            done = completed["visible"]
            done_ms = completed["visible_ms"]
            child_ms = last_event_ms(fixture, "failed_job", "job-child-responded")
            obs["completed_job_visible"] = bool(done)
            obs["completed_job_elapsed_basis"] = (
                "provider sent child completion response to first observed complete "
                "screen frame showing parent completed-job marker")
            obs["completed_job_elapsed_ms"] = visible_elapsed_ms(
                child_ms, done, done_ms)
            obs["job_output_marker_visible_at_completion"] = (
                session.contains(JOB_OUTPUT) if done else None)
            job_report = attention.build_report([{
                "kind": "completed_job",
                "id": f"completed-job-{RUN}",
                "session": JOB_CHILD,
                "parent_session": JOB_START,
                "worktree": str(project),
                "job": JOB_CHILD_DESC,
                "preview": JOB_OUTPUT,
            }] if done else [])
            obs["fallback_completed_job_indicator"] = job_report["indicator"]
            obs["fallback_completed_job_located"] = bool(job_report["items"])
            obs["effective_profile"] = dict(PROFILE_RECORD)
            if not done:
                obs["unverified"].append(
                    "Completed background job marker was not visible on screen")
            obs["status"] = "collected"
        finally:
            session.terminate()
    return obs


def scenario_redaction(gateway):
    fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
    write_scenario(fixture, "redaction")
    obs = {"status": "unverified", "unverified": [],
           "credential_kind": "synthetic sk-ant-like fixture token"}
    with isolated_home(gateway, permissions=ALLOW_PERMISSIONS, name="redaction") as (
            root, env, project, _conf):
        (project / "fake-secret.txt").write_text(FAKE_CREDENTIAL + "\n")
        session = PtySession(gateway["binary"], project, env)
        try:
            started, _ = session.wait_for(lambda s: s.contains("Auto"), 35)
            obs["tui_started"] = bool(started)
            if not started:
                obs["unverified"].append("TUI did not show configured model name Auto")
                obs["exit_status"] = session.proc.poll()
                return obs
            select_orchestrator(session, obs)
            session.submit(SECRET_PROMPT, "submit-preview")
            prefix_seen = credential_seen = completed = False
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                session.pump(min(0.2, max(0.0, deadline - time.monotonic())))
                if not session.screen.ready:
                    continue
                prefix_seen |= session.contains(PREVIEW_PREFIX)
                credential_seen |= session.contains(FAKE_CREDENTIAL)
                if session.contains(SECRET_DONE):
                    completed = True
                    break
                if session.proc.poll() is not None:
                    break
            obs["observation_moment"] = (
                "every complete screen frame from submission through completion or timeout")
            obs["preview_prefix_visible"] = bool(prefix_seen)
            obs["fake_credential_visible_on_screen"] = bool(credential_seen)
            if prefix_seen:
                obs["preview_omits_fake_credential"] = not credential_seen
            else:
                obs["preview_omits_fake_credential"] = None
                obs["unverified"].append(
                    "Tool output preview/prefix was not visible in any complete frame")
            if completed:
                obs["fake_credential_visible_after_completion"] = session.contains(
                    FAKE_CREDENTIAL)
            else:
                obs["fake_credential_visible_after_completion"] = None
            obs["secret_turn_completed"] = completed
            stats = db_marker_stats(root, FAKE_CREDENTIAL)
            obs["session_store_stats"] = stats
            obs["fixture_output_contains_fake_credential_in_session_store"] = (
                bool(stats and stats["occurrences"] > 0) if stats is not None else None)
            if obs["fixture_output_contains_fake_credential_in_session_store"] is not True:
                obs["unverified"].append(
                    "Fake credential output was not confirmed in persisted session data")
            preview_report = attention.build_report([{
                "kind": "completed_job",
                "id": f"redaction-{RUN}",
                "session": SECRET_PROMPT,
                "worktree": str(project),
                "description": f"{PREVIEW_PREFIX}-label {FAKE_CREDENTIAL}",
                "preview": f"{PREVIEW_PREFIX} {FAKE_CREDENTIAL}",
            }])
            preview_json = json.dumps(preview_report, sort_keys=True)
            obs["fallback_preview_marker_present"] = PREVIEW_PREFIX in preview_json
            obs["fallback_preview_omits_fake_credential"] = (
                FAKE_CREDENTIAL not in preview_json)
            obs["effective_profile"] = dict(PROFILE_RECORD)
            obs["status"] = "collected"
        finally:
            session.terminate()
    return obs


def scenario_reconnect(gateway):
    fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
    write_scenario(fixture, "reconnect")
    obs = {"status": "unverified", "unverified": [], "resume_attempts": [],
           "duplicate_alert_observed": None}
    with isolated_home(gateway, permissions=ALLOW_PERMISSIONS, name="reconnect") as (
            root, env, project, _conf):
        first = PtySession(gateway["binary"], project, env)
        before_occurrences = 0
        try:
            started, _ = first.wait_for(lambda s: s.contains("Auto"), 35)
            obs["tui_started"] = bool(started)
            if not started:
                obs["unverified"].append("TUI did not show configured model name Auto")
                obs["exit_status"] = first.proc.poll()
                return obs
            select_orchestrator(first, obs)
            first.submit(RECONNECT_PROMPT, "submit-reconnect")
            completed, _ = first.wait_for(lambda s: s.contains(RECONNECT_DONE), 40)
            obs["initial_completion_visible"] = bool(completed)
            first.sleep_pump(0.5)
            before_occurrences = first.occurrences(RECONNECT_DONE)
        finally:
            first.terminate()
        time.sleep(0.5)
        before_stats = db_marker_stats(root, RECONNECT_DONE)
        before_requests = len([r for r in scenario_events(fixture, "reconnect")
                               if r["stage"] == "chat-request"])
        obs["session_count_before_resume"] = db_session_count(root)
        latest_id = db_latest_session_id(root)
        resumed = False
        after_occurrences = None
        resume_alert_words = None
        attempts = [("continue", ["--continue"])]
        if latest_id:
            attempts.append(("session", ["--session", str(latest_id)]))
        alert_vocabulary = ("unread", "alert", "notification")
        for method, extra in attempts:
            second = PtySession(gateway["binary"], project, env, extra_args=extra)
            try:
                resumed_observation = second.monitor_marker(
                    RECONNECT_DONE, 12, settle=0.5,
                    alert_words=alert_vocabulary)
                visible = resumed_observation["visible"]
                exited = second.proc.poll()
                screen_occurrences = resumed_observation["max_occurrences"]
                alert_words = bool(resumed_observation["alert_words"])
                obs["resume_attempts"].append({
                    "method": method,
                    "history_marker_visible": bool(visible),
                    "exit_status": exited,
                    "screen_marker_occurrences": screen_occurrences,
                    "alert_word_visible": alert_words,
                    "alert_words_visible": sorted(resumed_observation["alert_words"]),
                })
                if visible:
                    resumed = True
                    after_occurrences = screen_occurrences
                    resume_alert_words = alert_words
                    break
            finally:
                second.terminate()
        obs["resumed_completion_history_visible"] = bool(resumed)
        if resumed:
            obs["screen_marker_occurrences_before"] = before_occurrences
            obs["screen_marker_occurrences_after"] = after_occurrences
            obs["resume_alert_word_visible"] = resume_alert_words
        else:
            obs["unverified"].append(
                "Neither --continue nor --session displayed persisted completion history")
        time.sleep(0.2)
        after_stats = db_marker_stats(root, RECONNECT_DONE)
        after_requests = len([r for r in scenario_events(fixture, "reconnect")
                              if r["stage"] == "chat-request"])
        obs["completion_marker_stats_before"] = before_stats
        obs["completion_marker_stats_after"] = after_stats
        obs["provider_requests_during_resume"] = after_requests - before_requests
        obs["session_count_after_resume"] = db_session_count(root)
        if before_stats is not None and after_stats is not None:
            obs["duplicate_completion_rows_created"] = (
                after_stats["rows_with_marker"] > before_stats["rows_with_marker"])
            obs["duplicate_completion_occurrences_added"] = (
                after_stats["occurrences"] - before_stats["occurrences"])
        else:
            obs["duplicate_completion_rows_created"] = None
            obs["duplicate_completion_occurrences_added"] = None
        obs["completion_replay_duplicate_observed"] = duplicate_replay_observed(
            resumed=resumed,
            provider_requests=obs["provider_requests_during_resume"],
            before_stats=before_stats,
            after_stats=after_stats,
            before_occurrences=(
                obs["screen_marker_occurrences_before"] if resumed else None),
            after_occurrences=after_occurrences,
        )
        obs["duplicate_alert_observed"] = duplicate_alert_observed(
            duplicate_replay=obs["completion_replay_duplicate_observed"],
            alert_words_visible=resume_alert_words if resumed else None,
        )
        if obs.get("initial_completion_visible"):
            completion_event = {
                "kind": "completed_job",
                "id": f"reconnect-complete-{RUN}",
                "session": RECONNECT_CHILD,
                "parent_session": RECONNECT_PROMPT,
                "worktree": str(project),
                "job": RECONNECT_CHILD_DESC,
                "preview": RECONNECT_OUTPUT,
            }
            first_attention = attention.build_report([completion_event])
            replay_attention = attention.build_report(
                [completion_event], previous=first_attention)
            obs["fallback_reconnect_alerts"] = len(replay_attention["alerts"])
            obs["fallback_reconnect_duplicates_suppressed"] = (
                replay_attention["duplicates_suppressed"])
            obs["fallback_reconnect_duplicate_alerts_avoided"] = bool(
                replay_attention["alerts"] == []
                and replay_attention["duplicates_suppressed"] == 1
                and len(replay_attention["items"]) == 1)
            refreshed_event = dict(
                completion_event,
                description=f"{RECONNECT_CHILD_DESC} refreshed",
                preview=f"refreshed {RECONNECT_OUTPUT}",
                at="reconnect-replay",
            )
            refreshed_attention = attention.build_report(
                [refreshed_event], previous=first_attention)
            obs["fallback_reconnect_refreshed_alerts"] = len(
                refreshed_attention["alerts"])
            obs["fallback_reconnect_refreshed_duplicate_avoided"] = bool(
                refreshed_attention["alerts"] == []
                and refreshed_attention["duplicates_suppressed"] == 1
                and len(refreshed_attention["items"]) == 1
                and refreshed_attention["items"][0]["preview"] == RECONNECT_OUTPUT)
        else:
            obs["fallback_reconnect_alerts"] = None
            obs["fallback_reconnect_duplicates_suppressed"] = None
            obs["fallback_reconnect_duplicate_alerts_avoided"] = None
            obs["fallback_reconnect_refreshed_alerts"] = None
            obs["fallback_reconnect_refreshed_duplicate_avoided"] = None
        obs["effective_profile"] = dict(PROFILE_RECORD)
        obs["native_alert_surface_verified"] = None
        obs["unverified"].append(
            "No native alert/notification surface was observed directly; duplicate alert "
            "suppression is represented only by persisted history/marker replay counts")
        obs["status"] = "collected" if resumed else "unverified"
    return obs


SCENARIOS = {
    "approval": scenario_approval,
    "unread": scenario_unread,
    "failed_job": scenario_failed_job,
    "redaction": scenario_redaction,
    "reconnect": scenario_reconnect,
}

LIMITATIONS = [
    "Runs only in disposable HOME/XDG and project directories with a loopback fixture; "
    "it is not the operator's effective profile or installation.",
    "MiniScreen replays text cells only. Icon-only badges, colors, sound, desktop "
    "notifications and graphical worktree affordances cannot be verified.",
    "Candidate native key chords are exercised and recorded. A false or unverified "
    "result does not prove the feature is absent from OpenCode.",
    "No hosted inference, external service, account, credential or memory write is used; "
    "the credential observation uses a synthetic token in a temporary fixture file.",
    "Exit 0 means every selected scenario was collected. False, null and unverified "
    "observations remain in the JSON. Exit 1 means a selected scenario could not be "
    "collected; exit 2 means invalid input, version or gateway setup.",
    "Acceptance evidence requires both failed_test_elapsed_ms and "
    "completed_job_elapsed_ms from the failed_job scenario even when the collector "
    "exits 0; missing timings are reported in acceptance_evidence. --strict exits "
    "1 if a selected scenario was not collected or either timing is missing.",
]


class SetupError(Exception):
    pass


def clean_version_output(raw):
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return " ".join(text.split())[:500]


def validate_binary(value):
    if not value:
        raise SetupError("Supply --binary /path/to/opencode")
    path = Path(value)
    if not path.is_absolute():
        raise SetupError("--binary must be an absolute executable path")
    if not path.is_file():
        raise SetupError("--binary is not a regular file")
    if not os.access(path, os.X_OK):
        raise SetupError("--binary is not executable")
    with tempfile.TemporaryDirectory(prefix="opencode-attention-version-") as temp:
        root = Path(temp)
        for name in ("home", "config", "data", "cache", "state", "tmp"):
            (root / name).mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"),
            "LANG": "en_US.UTF-8",
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        for name in ("config", "data", "cache", "state"):
            env[f"XDG_{name.upper()}_HOME"] = str(root / name)
        try:
            result = subprocess.run([str(path), "--version"], env=env, capture_output=True,
                                    timeout=15, cwd=root)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SetupError(f"Could not run --version: {type(exc).__name__}") from exc
    output = clean_version_output(result.stdout + result.stderr)
    if result.returncode != 0:
        raise SetupError(f"opencode --version exited {result.returncode}: {output}")
    if canonical_version(output) not in SUPPORTED_VERSIONS:
        raise SetupError(f"Expected OpenCode in {SUPPORTED_VERSIONS} from --version, observed {output!r}")
    return str(path), output


def scrub_error(exc):
    text = f"{type(exc).__name__}: {exc}"
    scrubbed = attention.redact_preview(text, limit=500)
    return scrubbed or type(exc).__name__


def failure_result(exc):
    """Return a visible failure without persisting raw terminal or exception text."""
    reason = "scenario failed; details omitted"
    return {
        "status": "error",
        "failure_visible": True,
        "raw_screen_persisted": False,
        "failure_reason": reason,
        "unverified": [reason],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=os.environ.get("OPENCODE_TEST_BINARY"),
                        help="absolute path to the installed OpenCode executable")
    parser.add_argument("--scenario", action="append", choices=sorted(SCENARIOS),
                        dest="scenarios", help="collect only this scenario; repeatable")
    parser.add_argument("--strict", action="store_true",
                        help="Fail on uncollected scenarios or missing required timings")
    args = parser.parse_args(argv)
    try:
        binary, version_output = validate_binary(args.binary)
    except SetupError as exc:
        print(f"setup error: {exc}", file=sys.stderr)
        return 2
    selected = args.scenarios or list(SCENARIOS)
    evidence = {
        "schema": "opencode-attention-probe-v1",
        "attention_index_schema": attention.SCHEMA,
        "binary": binary,
        "version_output": version_output,
        "scope": "native capability evidence plus local compact attention fallback",
        "limitations": LIMITATIONS,
        "effective_profile": dict(PROFILE_RECORD),
        "scenarios": {},
    }
    rc = 0
    try:
        with gateway_session(AttentionProvider) as gateway:
            gateway = {**gateway, "binary": binary}
            for name in selected:
                try:
                    obs = SCENARIOS[name](gateway)
                except Exception as exc:
                    obs = failure_result(exc)
                evidence["scenarios"][name] = obs
                if obs.get("status") != "collected":
                    rc = 1
    except Exception as exc:
        evidence["gateway_error"] = scrub_error(exc)
        rc = 2
    evidence["acceptance_evidence"] = acceptance_evidence(evidence)
    evidence["fallback_decision"] = evidence["acceptance_evidence"][
        "fallback_decision"]
    if args.strict:
        failures = strict_acceptance_failures(evidence)
        evidence["strict_failures"] = failures
        if failures and rc == 0:
            rc = 1
    print(json.dumps(evidence, indent=2, sort_keys=True))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
