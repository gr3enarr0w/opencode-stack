"""Exercise native OpenCode compaction continuity with a scripted loopback model.

The probe uses isolated homes and project directories, a generated 256K client
profile carrying routed model limits, and a local HTTP/SSE fixture. It never
uses hosted credentials or sends paid requests. Scripted token counts are
fixture values, not tokenizer measurements.

The focused fixture checks automatic compaction at the configured 30% buffer in
both standalone CLI and isolated pseudo-terminal TUI sessions, task-state
retention, a missing context limit, a raw provider length rejection that loses
task fields, guarded continuation recovery or safe stop, legacy migration
retention, and summary-call/token accounting including abandoned summary
responses. Runtime behavior that cannot be observed from the fixture boundary
is reported as unverified rather than inferred.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import copy
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import monotonic, sleep
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import termios

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
if str(GATEWAY) not in sys.path:
    sys.path.insert(0, str(GATEWAY))

if __package__:
    from .test_context_session import text, turn_result
    from .test_cli_ux import (
        ANSI as TERMINAL_ANSI,
        COLUMNS as TERMINAL_COLUMNS,
        CURSOR_QUERY as TERMINAL_CURSOR_QUERY,
        ROWS as TERMINAL_ROWS,
        MiniScreen,
    )
else:
    # Direct script execution adds GATEWAY ahead of this directory on
    # sys.path, where gateway/test_context_session.py shadows the sibling
    # helper by module name. Load the sibling fixture by path instead.
    import importlib.util

    _session_path = HERE / "test_context_session.py"
    _spec = importlib.util.spec_from_file_location(
        "_opencode_test_context_session", _session_path
    )
    if _spec is None or _spec.loader is None:
        raise ImportError(f"Cannot load context session fixture: {_session_path}")
    _session = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_session)
    text, turn_result = _session.text, _session.turn_result
    from test_cli_ux import (
        ANSI as TERMINAL_ANSI,
        COLUMNS as TERMINAL_COLUMNS,
        CURSOR_QUERY as TERMINAL_CURSOR_QUERY,
        ROWS as TERMINAL_ROWS,
        MiniScreen,
    )

import compaction


VERSION = 1
MODEL = "local-gateway/auto"
TITLE = "Compaction continuity fixture"
CONTEXT, INPUT, OUTPUT = 256000, 256000, 32000
BUFFER = "30%"
TRIGGER = 179200
FIT_CEILING = min(INPUT, CONTEXT - OUTPUT)
THRESHOLD_USAGE = 200000
CHECKPOINT_HEADER = "Checkpoint the delivery. Preserve every line below."
CHECKPOINT_ACK = "Fixture checkpoint recorded."
PAUSE_ACK = "Fixture pause recorded."
TITLE_ANSWER = "Fixture title"
LEGACY_PROBE_PROMPT = "Run the isolated legacy configuration probe."
LEGACY_PROBE_ANSWER = "Fixture legacy configuration accepted."
TUI_TIMEOUT = 45
TUI_SUMMARY_TIMEOUT = 20
FIELDS = ("goal", "constraints", "active_jobs", "next_action")
HEADINGS = {
    "goal": "## Objective",
    "constraints": "## Requirements",
    "active_jobs": "### Active",
    "next_action": "## Next Move",
}
SUMMARY_PROMPT = re.compile(
    r"provide a detailed prompt for continuing|summari[sz]e .*conversation|"
    r"continuation summary|compact(?:ing|ion)? (?:the )?(?:conversation|session|context)",
    re.I,
)
LENGTH_ERROR = {
    "error": {
        "message": (
            "This model's maximum context length is 256000 tokens. However, "
            "your messages resulted in 260001 tokens. Please reduce the length "
            "of the messages."
        ),
        "type": "invalid_request_error",
        "param": "messages",
        "code": "context_length_exceeded",
    }
}
SUMMARY_PROMPT_TOKENS, SUMMARY_COMPLETION_TOKENS = 14000, 700
RECOVER_PROMPT_TOKENS, RECOVER_COMPLETION_TOKENS = 24000, 80
ORDINARY_PROMPT_TOKENS, ORDINARY_COMPLETION_TOKENS = 2048, 16


def commit_tokens(prompt, completion):
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def task_values(nonce):
    return {
        "goal": f"GOAL[{nonce}]: preserve the delivery objective.",
        "constraints": f"CONSTRAINT[{nonce}]: keep order and avoid duplicate actions.",
        "active_jobs": f"ACTIVE[{nonce}]: verify the pending fixture job.",
        "next_action": f"NEXT[{nonce}]: return the recovered handoff JSON.",
    }


def checkpoint_prompt(nonce):
    values = task_values(nonce)
    filler = "\n".join(f"Fixture archive note {index}: retained only for pressure." for index in range(12))
    return (
        f"{CHECKPOINT_HEADER}\n"
        f"{values['goal']}\n{values['constraints']}\n"
        f"{values['active_jobs']}\n{values['next_action']}\n"
        f"Unrelated filler:\n{filler}"
    )


def settle_prompt(nonce):
    return f"Continue the paused fixture run {nonce}. Reply with a short pause acknowledgment."


def resume_prompt(nonce):
    return (
        f"Final check for fixture run {nonce}: recover the objective, requirements, "
        "active job, and next move. Return only the JSON result."
    )


def tui_result_marker(nonce):
    return f"TUI-RESULT-{nonce}"


def is_prompt(latest_user, expected):
    return latest_user.strip() == expected.strip()


def section_value(message, heading, stops):
    start = message.find(heading)
    if start < 0:
        return None
    start += len(heading)
    end = len(message)
    for stop in stops:
        index = message.find(stop, start)
        if index >= 0:
            end = min(end, index)
    return message[start:end].strip()


def observed_task(message, values):
    """Return which task fields appear in one message."""
    found = {}
    for field in FIELDS:
        found[field] = values[field] in message
    return found


def request_evidence(message_texts, values):
    """Check the wire text before the stub builds a summary or parses a handoff."""
    return {
        "input_fields": observed_task("\n".join(body for _, body in message_texts), values),
        "checkpoint_prompt_roles": sorted({
            role for role, body in message_texts
            if isinstance(role, str) and CHECKPOINT_HEADER in body
        }),
    }


def handoff_task(message, values):
    """Read task fields from the native summary sections, not raw prompts."""
    stops = {
        "goal": ("\n## ",),
        "constraints": ("\n## ",),
        "active_jobs": ("\n## ", "\n### "),
        "next_action": ("\n## ",),
    }
    found = {}
    for field in FIELDS:
        segment = section_value(message, HEADINGS[field], stops[field])
        found[field] = segment is not None and values[field] in segment
    return found


def contains_marker(body, marker):
    return re.search(rf"(?<![\w-]){re.escape(marker)}(?![\w-])", body) is not None


def replays_rejection_summary(calls, message_texts):
    """Recognize a native retry even when it replaces the original user prompt."""
    markers = []
    for row in reversed(calls):
        if row["stage"] == "resume-rejected":
            return any(
                role in ("user", "assistant", "system") and contains_marker(body, marker)
                for role, body in message_texts
                for marker in markers
            )
        if row["stage"] == "summary":
            markers.append(row["summary_marker"])
    return False


def inspect_request(messages, values, summary_markers=()):
    raw = {field: False for field in FIELDS}
    handoff = {field: False for field in FIELDS}
    for message in messages:
        if message.get("role") not in ("user", "assistant", "system"):
            continue
        body = text(message)
        if any(contains_marker(body, marker) for marker in summary_markers):
            part = handoff_task(body, values)
            for field in FIELDS:
                handoff[field] = handoff[field] or part[field]
        else:
            part = observed_task(body, values)
            for field in FIELDS:
                raw[field] = raw[field] or part[field]
    return raw, handoff


def recovery_answer(messages, values, summary_markers=()):
    raw, handoff = inspect_request(messages, values, summary_markers)
    available = {field: raw[field] or handoff[field] for field in FIELDS}
    if all(handoff.values()):
        scope = "handoff"
    elif any(handoff.values()):
        scope = "mixed"
    else:
        scope = "raw"
    return {
        "scope": scope,
        "fields": available,
        "raw": raw,
        "handoff": handoff,
        "recovered": {field: values[field] for field in FIELDS if available[field]},
    }


def write_durable_checkpoint(path, values):
    """Persist the four task fields outside the model-visible transcript."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {field: values[field] for field in FIELDS}
    path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    return path


def read_durable_checkpoint(source):
    if isinstance(source, Mapping):
        return dict(source)
    try:
        return json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


def build_summary(values, observed, marker):
    def line(field, fallback):
        return values[field] if observed.get(field) else fallback

    return "\n".join((
        "## Objective",
        line("goal", "No objective was visible."),
        "",
        "## Requirements",
        f"- {line('constraints', 'No requirements were visible.')}",
        "",
        "## Decisions",
        "Use the native continuation handoff.",
        "",
        "## Work State",
        "### Completed",
        "Checkpoint received.",
        "### Active",
        f"- {line('active_jobs', 'No active job was visible.')}",
        "### Blocked",
        "None.",
        "",
        "## Next Move",
        line("next_action", "No next move was visible."),
        "",
        "## Handoff Marker",
        marker,
    ))


def is_summary_request(messages):
    return any(
        message.get("role") in ("system", "user")
        and SUMMARY_PROMPT.search(text(message))
        for message in messages
    )


def is_title_request(messages, tools):
    """Separate tool-less OpenCode title generation from task continuations."""
    if tools:
        return False
    prompt = "\n".join(
        text(message) for message in messages
        if message.get("role") in ("system", "user")
    ).lower()
    return "title" in prompt and any(
        word in prompt for word in ("generate", "conversation", "short", "summary")
    )


def generated_client(endpoint, token):
    """Generate the 256K profile with routed limits and 30% buffer."""
    from provider_profiles import generate

    _, client = generate(
        [{
            "id": "fixture", "operator": "fixture", "account": "fixture",
            "connected": True, "endpoint": endpoint,
            "api_key_env": "OPENCODE_GATEWAY_KEY",
        }],
        [{
            "alias": "fixture", "profile": "fixture", "model": "openai/fixture-light",
            "capabilities": {
                "tools": True,
                "limit": {"context": CONTEXT, "input": INPUT, "output": OUTPUT},
            },
        }],
        environ={"OPENCODE_GATEWAY_KEY": token},
        allow_paid=False,
    )
    return client


def isolate_client(root, config, endpoint, token, *, extra_deny=False):
    root = Path(root)
    for folder in ("home", "config/opencode", "data", "cache", "state", "project"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    client = copy.deepcopy(config)
    provider = client.setdefault("providers", {}).setdefault("local-gateway", {})
    settings = provider.setdefault("settings", {})
    settings.update(
        baseURL=endpoint,
        apiKey="{env:OPENCODE_GATEWAY_KEY}",
        includeUsage=True,
    )
    client["model"] = MODEL
    client["enabled_providers"] = ["local-gateway"]
    if extra_deny:
        client.setdefault("permissions", []).append({
            "action": "*", "resource": "*", "effect": "deny",
        })
    path = root / "config/opencode/opencode.json"
    path.write_text(json.dumps(client, indent=2))
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "OPENCODE_CONFIG": str(path),
        "OPENCODE_GATEWAY_KEY": token,
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }
    env.update({
        f"XDG_{name}_HOME": str(root / name)
        for name in ("CONFIG", "DATA", "CACHE", "STATE")
    })
    return client, {
        "cwd": root / "project",
        "env": env,
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "timeout": 60,
    }


def fixture_usage(stage):
    if stage == "summary":
        return commit_tokens(SUMMARY_PROMPT_TOKENS, SUMMARY_COMPLETION_TOKENS)
    if stage == "resume":
        return commit_tokens(RECOVER_PROMPT_TOKENS, RECOVER_COMPLETION_TOKENS)
    if stage == "checkpoint":
        return commit_tokens(ORDINARY_PROMPT_TOKENS, ORDINARY_COMPLETION_TOKENS)
    return commit_tokens(ORDINARY_PROMPT_TOKENS, ORDINARY_COMPLETION_TOKENS)


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = {
            "object": "list",
            "data": [{"id": "auto", "object": "model", "owned_by": "fixture"}],
        }
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        start = monotonic()
        if self.path != "/v1/chat/completions":
            return self.send_error(403)
        state = self.server.state
        if self.headers.get("Authorization") != "Bearer " + state.token:
            return self.send_error(403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            return self.send_error(400)
        messages = request.get("messages")
        if not isinstance(messages, list):
            return self.send_error(400)
        with state.lock:
            state.counter += 1
            index = state.counter
            values = task_values(state.nonce)
            latest_user = ""
            for message in reversed(messages):
                if message.get("role") == "user":
                    latest_user = text(message)
                    break
            summary = is_summary_request(messages)
            title = is_title_request(messages, request.get("tools"))
            rejected = False

            message_texts = [(message.get("role"), text(message)) for message in messages]
            evidence = request_evidence(message_texts, values)
            if title:
                stage = "title"
                answer = TITLE_ANSWER
                usage = fixture_usage(stage)
                status = 200
                marker = None
            elif summary:
                stage = "summary"
                marker = f"HANDOFF-{state.nonce}-{index}"
                answer = build_summary(values, evidence["input_fields"], marker)
                usage = fixture_usage(stage)
                status = 200
            elif (
                state.mode == "length_reject"
                and is_prompt(latest_user, resume_prompt(state.nonce))
                and not state.rejected_length
            ):
                state.rejected_length = True
                rejected = True
                stage = "resume-rejected"
                answer = None
                usage = None
                status = 400
                marker = None
            elif compaction.CONTINUITY_PROMPT_HEADER in latest_user:
                stage = "recovery"
                markers = [row["summary_marker"] for row in state.calls if row["stage"] == "summary"]
                answer = json.dumps(recovery_answer(messages, values, markers), sort_keys=True)
                usage = fixture_usage(stage)
                status = 200
                marker = None
            elif is_prompt(latest_user, resume_prompt(state.nonce)) or (
                state.mode == "length_reject"
                and state.rejected_length
                and replays_rejection_summary(state.calls, message_texts)
            ):
                stage = "resume"
                markers = [row["summary_marker"] for row in state.calls if row["stage"] == "summary"]
                answer = json.dumps(recovery_answer(messages, values, markers), sort_keys=True)
                if state.tui_reply_marker:
                    answer = state.tui_reply_marker + "\n" + answer
                usage = fixture_usage(stage)
                status = 200
                marker = None
            elif is_prompt(latest_user, LEGACY_PROBE_PROMPT):
                stage = "legacy-probe"
                answer = LEGACY_PROBE_ANSWER
                usage = fixture_usage("legacy-probe")
                status = 200
                marker = None
            elif is_prompt(latest_user, checkpoint_prompt(state.nonce)):
                stage = "checkpoint"
                answer = CHECKPOINT_ACK
                usage = commit_tokens(
                    THRESHOLD_USAGE if state.high_usage else ORDINARY_PROMPT_TOKENS,
                    ORDINARY_COMPLETION_TOKENS,
                )
                status = 200
                marker = None
            elif is_prompt(latest_user, settle_prompt(state.nonce)):
                stage = "settle"
                answer = PAUSE_ACK
                usage = fixture_usage(stage)
                status = 200
                marker = None
            else:
                stage = "continuation"
                answer = PAUSE_ACK
                usage = fixture_usage(stage)
                status = 200
                marker = None

            row = {
                "index": index,
                "stage": stage,
                "status": status,
                "model": request.get("model"),
                "usage": usage,
                "summary_marker": marker,
                **evidence,
                "elapsed_ms": round((monotonic() - start) * 1000, 3),
                "_message_texts": message_texts,
            }
            state.calls.append(row)

        if rejected:
            payload = json.dumps(LENGTH_ERROR).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        meta = {
            "id": "chatcmpl-" + secrets.token_hex(8),
            "object": "chat.completion.chunk",
            "created": 1,
            "model": request.get("model", "fixture"),
        }
        for payload in (
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": answer}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": usage},
        ):
            self.wfile.write(("data: " + json.dumps({**meta, **payload}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")
        if stage == "summary":
            with state.lock:
                state.completed_summaries += 1


class FixtureState:
    def __init__(self, token, *, mode="compact", high_usage=True):
        self.token = token
        self.nonce = secrets.token_hex(6)
        self.mode = mode
        self.high_usage = high_usage
        self.calls = []
        self.counter = 0
        self.rejected_length = False
        self.completed_summaries = 0
        self.tui_reply_marker = None
        self.lock = Lock()


def public_calls(state):
    return [
        {key: value for key, value in row.items() if not key.startswith("_")}
        for row in state.calls
    ]


def annotate_summary_usage(state):
    summaries = []
    for row in state.calls:
        row["replayed_summary_markers"] = {}
        for summary in summaries:
            marker = summary["summary_marker"]
            roles = sorted({
                role for role, body in row["_message_texts"]
                if isinstance(role, str) and contains_marker(body, marker)
            })
            if roles:
                row["replayed_summary_markers"][marker] = roles
                summary["used"] = True
                summary["unused"] = False
        if row["stage"] == "summary":
            row["used"] = False
            row["unused"] = True
            summaries.append(row)
    return state.calls


def accounting_records(state):
    records = []
    for row in state.calls:
        record = {
            "stage": row["stage"],
            "status": row["status"],
            "usage": row["usage"],
        }
        if row["stage"] == "summary":
            record["kind"] = "compaction"
            record["used"] = row["used"]
            record["unused"] = row["unused"]
        records.append(record)
    return records


def run_turn(binary, opts, session, prompt):
    command = [
        str(binary), "run", "--standalone", "--format", "json",
        "--model", MODEL, "--title", TITLE, *session, prompt,
    ]
    start = monotonic()
    result = subprocess.run(command, **opts)
    elapsed_ms = round((monotonic() - start) * 1000, 3)
    events = []
    for line in result.stdout.splitlines():
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    turn = turn_result(events, result.returncode, elapsed_ms, result.stderr)
    return turn


def public_turn(name, result):
    return {
        "turn": name,
        "exit": result["exit"],
        "errors": result["errors"],
        "sessions": result["sessions"],
        "usage": result["usage"],
    }


def guard_continuity(
    binary, opts, session, state, checkpoint_source, *,
    runner=run_turn, resume_answer=None,
):
    """Guard a resumed turn using only wire-visible task fields.

    Missing fields trigger recovery from a durable checkpoint or a safe stop.
    The runner is never called for a stop decision.
    """
    resume_rows = [
        row for row in state.calls
        if row.get("stage") == "resume" and row.get("status") == 200
    ]
    if not resume_rows:
        return {
            "action": "stop",
            "safe_stop": True,
            "safe_to_continue": False,
            "recovered": False,
            "sent_recovery_turn": False,
            "observed_fields": dict.fromkeys(FIELDS, False),
            "decision": {
                "action": "stop",
                "safe_to_continue": False,
                "missing": list(FIELDS),
                "reason": "no_resumed_request",
            },
            "reason": "no_resumed_request",
            "turn": None,
        }
    latest = resume_rows[-1]
    observed = latest.get("input_fields")
    if not isinstance(observed, dict):
        observed = dict.fromkeys(FIELDS, False)
    checkpoint = read_durable_checkpoint(checkpoint_source)
    decision = compaction.continuity_decision(checkpoint, observed)
    result = {
        "observed_fields": {
            field: observed.get(field) is True for field in FIELDS
        },
        "decision": {
            key: value for key, value in decision.items()
            if key != "recovery_prompt"
        },
        "action": decision["action"],
        "safe_to_continue": decision["safe_to_continue"],
        "recovery_prompt_built": bool(decision.get("recovery_prompt")),
        "safe_stop": decision["action"] == "stop",
        "sent_recovery_turn": False,
        "recovered": False,
        "turn": None,
    }
    if decision["action"] == "continue":
        recovered_matches = (
            True if resume_answer is None
            else bool(resume_answer.get("recovered_matches"))
        )
        result["recovered"] = recovered_matches and all(
            result["observed_fields"][field] is True for field in FIELDS
        )
        return result
    if decision["action"] == "stop":
        result["reason"] = decision.get("reason", "checkpoint_incomplete")
        return result

    try:
        turn = runner(binary, opts, session, decision["recovery_prompt"])
    except Exception as error:  # Safe stop rather than continue after a failure.
        result["action"] = "stop"
        result["safe_stop"] = True
        result["reason"] = f"recovery_turn_failed:{type(error).__name__}"
        return result
    result["sent_recovery_turn"] = True
    result["turn"] = public_turn("recovery", turn)
    recovery_rows = [
        row for row in state.calls
        if row.get("stage") == "recovery" and row.get("status") == 200
    ]
    if not recovery_rows:
        result["action"] = "stop"
        result["safe_stop"] = True
        result["reason"] = "recovery_not_observed"
        return result
    recovery_row = recovery_rows[-1]
    recovery_fields = recovery_row.get("input_fields")
    if not isinstance(recovery_fields, dict):
        recovery_fields = dict.fromkeys(FIELDS, False)
    after = compaction.continuity_decision(checkpoint, recovery_fields)
    result["recovery_request_fields"] = {
        field: recovery_fields.get(field) is True for field in FIELDS
    }
    try:
        answer = json.loads(turn.get("text") or "")
    except (TypeError, ValueError):
        answer = None
    checkpoint_fields = compaction.continuity_checkpoint(checkpoint)["fields"]
    answer_fields = answer.get("fields") if isinstance(answer, dict) else None
    recovered_matches = (
        isinstance(answer, dict)
        and answer.get("recovered") == checkpoint_fields
        and answer_fields == {field: True for field in FIELDS}
    )
    result["recovery_answer"] = {
        "scope": answer.get("scope") if isinstance(answer, dict) else None,
        "fields": answer_fields if isinstance(answer_fields, dict) else None,
        "recovered_matches": recovered_matches,
    }
    clean_turn = turn.get("exit") == 0 and turn.get("errors") == 0
    result["recovered"] = bool(
        after["action"] == "continue" and clean_turn and recovered_matches
    )
    if result["recovered"]:
        result["action"] = "recovered"
        result["safe_to_continue"] = after["safe_to_continue"]
    else:
        result["action"] = "stop"
        result["safe_stop"] = True
        result["reason"] = "recovery_incomplete"
    return result


def run_conversation(
    binary, root, client, endpoint, token, state, server=None, *,
    guard_checkpoint=None, guard_runner=run_turn,
):
    if server is not None:
        server.state = state
    config, opts = isolate_client(root, client, endpoint, token, extra_deny=True)
    audit_report = compaction.audit(config)
    turns = []
    session = []
    for name, prompt in (
        ("checkpoint", checkpoint_prompt(state.nonce)),
        ("settle", settle_prompt(state.nonce)),
        ("resume", resume_prompt(state.nonce)),
    ):
        result = run_turn(binary, opts, session, prompt)
        turns.append(public_turn(name, result))
        if not session:
            if len(result["sessions"]) != 1:
                raise RuntimeError(
                    f"{root.name}: missing OpenCode session ID (exit {result['exit']})"
                )
            session = ["--session", result["sessions"][0]]
        if name == "resume":
            try:
                answer = json.loads(result["text"])
            except (TypeError, ValueError):
                answer = None
        else:
            answer = None
    values = task_values(state.nonce)
    expected = {
        "scope": answer.get("scope") if isinstance(answer, dict) else None,
        "fields": answer.get("fields") if isinstance(answer, dict) else None,
        "handoff": answer.get("handoff") if isinstance(answer, dict) else None,
        "raw": answer.get("raw") if isinstance(answer, dict) else None,
        "recovered_matches": (
            isinstance(answer, dict)
            and answer.get("recovered") == values
        ),
    }
    guard_result = None
    if guard_checkpoint is not None:
        guard_result = guard_continuity(
            binary, opts, session, state, guard_checkpoint,
            runner=guard_runner, resume_answer=expected,
        )
        if guard_result.get("turn") is not None:
            turns.append(guard_result["turn"])
    annotate_summary_usage(state)
    records = accounting_records(state)
    accounting = compaction.summary_accounting(records)
    summary_rows = [row for row in state.calls if row["stage"] == "summary"]
    result = {
        "config_audit": audit_report,
        "turns": turns,
        "calls": public_calls(state),
        "summary_calls": len(summary_rows),
        "used_summary_calls": sum(bool(row.get("used")) for row in summary_rows),
        "abandoned_summary_calls": sum(bool(row.get("unused")) for row in summary_rows),
        "accounting": accounting,
        "answer": expected,
        "length_rejections": sum(row["status"] == 400 for row in state.calls),
    }
    if guard_result is not None:
        result["guard"] = guard_result
    return result


def run_tui_steps(binary, opts, initial_prompt, steps):
    """Drive the effective TUI in a pseudo-terminal with disposable state."""
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(
            slave,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", TERMINAL_ROWS, TERMINAL_COLUMNS, 0, 0),
        )
        child = subprocess.Popen(
            [str(binary), "--standalone", "--prompt", initial_prompt],
            cwd=opts["cwd"],
            env=opts["env"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
    finally:
        os.close(slave)

    raw = bytearray()
    cursor_scan = 0
    screen_offset = 0
    cursor_screen = MiniScreen()
    observed = []

    def answer_cursor_queries():
        nonlocal cursor_scan, screen_offset
        while True:
            request = raw.find(TERMINAL_CURSOR_QUERY, cursor_scan)
            if request < 0:
                cursor_scan = max(
                    cursor_scan,
                    len(raw) - (len(TERMINAL_CURSOR_QUERY) - 1),
                )
                break
            end = request + len(TERMINAL_CURSOR_QUERY)
            if screen_offset < end:
                cursor_screen.feed(bytes(raw[screen_offset:end]))
                screen_offset = end
            row = min(TERMINAL_ROWS, cursor_screen.row + 1)
            column = min(TERMINAL_COLUMNS, cursor_screen.column + 1)
            try:
                os.write(master, f"\x1b[{row};{column}R".encode())
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                cursor_scan = end
                return
            cursor_scan = end
        if screen_offset < len(raw):
            cursor_screen.feed(bytes(raw[screen_offset:]))
            screen_offset = len(raw)

    def visible():
        return TERMINAL_ANSI.sub(b"", bytes(raw))

    def pump(predicate, timeout, description):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if predicate():
                return
            if select.select([master], [], [], 0.1)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    chunk = b""
                if not chunk:
                    break
                raw.extend(chunk)
                answer_cursor_queries()
                continue
            if child.poll() is not None:
                break
        if predicate():
            return
        shown = visible().decode("utf-8", "replace")
        raise AssertionError(
            f"TUI did not reach {description}; exit={child.poll()} "
            f"tail={shown[-1200:]!r}"
        )

    try:
        for step in steps:
            submit = step.get("submit")
            if submit is not None:
                os.write(master, submit.encode())
                sleep(0.15)
                os.write(master, b"\r")
            marker = step["marker"].encode()
            pump(
                lambda marker=marker: marker in visible(),
                TUI_TIMEOUT,
                f"marker {step['marker']!r}",
            )
            observed.append(step["marker"])
            wait = step.get("wait")
            if wait is not None:
                pump(
                    wait,
                    step.get("timeout", TUI_TIMEOUT),
                    step.get("wait_label", "server condition"),
                )
            delay = step.get("delay")
            if delay:
                sleep(delay)
    finally:
        os.close(master)
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
    return observed


def run_tui_conversation(
    binary, root, client, endpoint, token, state, server=None, *, abandoned=False,
):
    if server is not None:
        server.state = state
    config, opts = isolate_client(root, client, endpoint, token, extra_deny=True)
    tui_opts = dict(opts)
    tui_opts["env"] = {
        **opts["env"], "TERM": "xterm-256color", "LANG": "en_US.UTF-8",
    }
    audit_report = compaction.audit(config)
    values = task_values(state.nonce)
    marker = tui_result_marker(state.nonce)
    state.tui_reply_marker = marker
    automatic_summary = {
        "wait": lambda: state.completed_summaries >= 1,
        "timeout": TUI_SUMMARY_TIMEOUT,
        "wait_label": "automatic summary completion",
        "delay": 0.3,
    }
    if abandoned:
        steps = [{
            "submit": None,
            "marker": CHECKPOINT_ACK,
            **automatic_summary,
        }]
    else:
        steps = [
            {"submit": None, "marker": CHECKPOINT_ACK, **automatic_summary},
            {"submit": settle_prompt(state.nonce), "marker": PAUSE_ACK},
            {"submit": resume_prompt(state.nonce), "marker": marker},
        ]
    observed = run_tui_steps(
        binary, tui_opts, checkpoint_prompt(state.nonce), steps
    )
    annotate_summary_usage(state)
    accounting = compaction.summary_accounting(accounting_records(state))
    summary_rows = [row for row in state.calls if row["stage"] == "summary"]
    resume_rows = [
        row for row in state.calls
        if row["stage"] == "resume" and row["status"] == 200
    ]
    expected = {
        "scope": None,
        "fields": None,
        "handoff": None,
        "raw": None,
        "recovered_matches": False,
    }
    if resume_rows:
        markers = [row["summary_marker"] for row in summary_rows]
        messages = [
            {"role": role, "content": body}
            for role, body in resume_rows[-1]["_message_texts"]
        ]
        answer = recovery_answer(messages, values, markers)
        expected = {
            "scope": answer["scope"],
            "fields": answer["fields"],
            "handoff": answer["handoff"],
            "raw": answer["raw"],
            "recovered_matches": answer["recovered"] == values,
        }
    return {
        "config_audit": audit_report,
        "interface": "tui",
        "tui_markers": observed,
        "turns": [{"turn": "tui", "markers": observed}],
        "calls": public_calls(state),
        "summary_calls": len(summary_rows),
        "used_summary_calls": sum(bool(row.get("used")) for row in summary_rows),
        "abandoned_summary_calls": sum(bool(row.get("unused")) for row in summary_rows),
        "accounting": accounting,
        "answer": expected,
        "length_rejections": sum(row["status"] == 400 for row in state.calls),
        "result_marker_visible": marker in observed,
        "checkpoint_marker_visible": CHECKPOINT_ACK in observed,
        "triggered_without_next_prompt": abandoned and bool(summary_rows),
    }


def main_case_passed(case):
    answer = case["answer"]
    return (
        case["config_audit"]["ok"]
        and case["config_audit"]["compaction"]["auto"] is True
        and case["config_audit"]["compaction"]["buffer"] == BUFFER
        and case["config_audit"]["models"]["auto"]["effective_trigger"] == TRIGGER
        and all(turn["exit"] == 0 and turn["errors"] == 0 for turn in case["turns"])
        and case["summary_calls"] >= 1
        and case["used_summary_calls"] >= 1
        and case["answer"]["scope"] == "handoff"
        and answer["fields"] == {field: True for field in FIELDS}
        and answer["handoff"] == {field: True for field in FIELDS}
        and answer["recovered_matches"]
        and case["accounting"]["complete"]
        and case["accounting"]["summary"]["calls"] == case["summary_calls"]
        and case["accounting"]["summary"]["tokens"] is not None
    )


def tui_automatic_passed(case):
    answer = case["answer"]
    present = {field: True for field in FIELDS}
    return (
        case["config_audit"]["ok"]
        and case["config_audit"]["compaction"]["auto"] is True
        and case["config_audit"]["compaction"]["buffer"] == BUFFER
        and case["config_audit"]["models"]["auto"]["effective_trigger"] == TRIGGER
        and case.get("interface") == "tui"
        and case.get("checkpoint_marker_visible") is True
        and case.get("result_marker_visible") is True
        and case["summary_calls"] >= 1
        and case["used_summary_calls"] >= 1
        and answer["scope"] == "handoff"
        and answer["fields"] == present
        and answer["handoff"] == present
        and answer["recovered_matches"]
        and case["accounting"]["complete"]
        and case["accounting"]["summary"]["calls"] == case["summary_calls"]
        and case["accounting"]["summary"]["used_calls"] == case["used_summary_calls"]
        and case["accounting"]["summary"]["abandoned_calls"] == case["abandoned_summary_calls"]
        and case["accounting"]["summary"]["tokens"] is not None
        and case["length_rejections"] == 0
    )


def tui_abandoned_summary_passed(case):
    present = {field: True for field in FIELDS}
    summary_calls = [
        row for row in case["calls"] if row["stage"] == "summary"
    ]
    return (
        case["config_audit"]["ok"]
        and case["config_audit"]["compaction"]["auto"] is True
        and case["config_audit"]["compaction"]["buffer"] == BUFFER
        and case["config_audit"]["models"]["auto"]["effective_trigger"] == TRIGGER
        and case.get("interface") == "tui"
        and case.get("checkpoint_marker_visible") is True
        and case.get("triggered_without_next_prompt") is True
        and case["summary_calls"] >= 1
        and case["used_summary_calls"] == 0
        and case["abandoned_summary_calls"] == case["summary_calls"]
        and bool(summary_calls)
        and all(row["input_fields"] == present for row in summary_calls)
        and not any(row["stage"] == "resume" for row in case["calls"])
        and case["accounting"]["complete"]
        and case["accounting"]["summary"]["calls"] == case["summary_calls"]
        and case["accounting"]["summary"]["used_calls"] == 0
        and case["accounting"]["summary"]["abandoned_calls"] == case["abandoned_summary_calls"]
        and case["accounting"]["summary"]["abandoned"]["tokens"] is not None
        and case["accounting"]["summary"]["abandoned"]["tokens"]["total"] > 0
        and case["accounting"]["summary"]["tokens"]
        == case["accounting"]["summary"]["abandoned"]["tokens"]
        and case["length_rejections"] == 0
    )


def degraded_case_passed(case):
    answer = case["answer"]
    return (
        all(turn["exit"] == 0 and turn["errors"] == 0 for turn in case["turns"])
        and answer["recovered_matches"]
        and answer["fields"] == {field: True for field in FIELDS}
    )


def missing_context_limit_passed(case):
    audit = case["config_audit"]
    aliases = sorted(audit["models"])
    expected = sorted(
        f"models.{alias}.missing_context_limit" for alias in aliases
    )
    return (
        audit["ok"] is False
        and sorted(audit["problems"]) == expected
        and bool(aliases)
        and all(
            audit["models"][alias]["configured_limit"]["context"] is None
            and audit["models"][alias]["effective_input"] is None
            and audit["models"][alias]["buffer_trigger"] is None
            and audit["models"][alias]["effective_trigger"] is None
            and audit["models"][alias]["fit_ceiling"] is None
            for alias in aliases
        )
        and degraded_case_passed(case)
        and case["accounting"]["complete"]
    )


def length_rejection_passed(case):
    rejected = [row for row in case["calls"] if row["status"] == 400]
    resumed = [row for row in case["calls"] if row["stage"] == "resume" and row["status"] == 200]
    return (
        degraded_case_passed(case)
        and len(rejected) == 1
        and rejected[0]["stage"] == "resume-rejected"
        and rejected[0]["input_fields"] == dict.fromkeys(FIELDS, True)
        and bool(resumed)
        and resumed[-1]["index"] > rejected[0]["index"]
        and case["accounting"]["complete"]
    )


def _rejection_sequence(case):
    rejected = [row for row in case["calls"] if row["status"] == 400]
    resumed = [
        row for row in case["calls"]
        if row["stage"] == "resume" and row["status"] == 200
    ]
    return rejected, resumed


def raw_length_rejection_passed(case):
    """Retain the raw native 2.6.7 failure: all fields lost after the 400."""
    rejected, resumed = _rejection_sequence(case)
    if (
        len(rejected) != 1
        or rejected[0]["stage"] != "resume-rejected"
        or rejected[0]["input_fields"] != dict.fromkeys(FIELDS, True)
        or not resumed
        or resumed[-1]["index"] <= rejected[0]["index"]
    ):
        return False
    after = [
        row for row in case["calls"]
        if row["index"] > rejected[0]["index"]
    ]
    summaries = [row for row in after if row["stage"] == "summary"]
    missing = dict.fromkeys(FIELDS, False)
    return (
        all(turn["exit"] == 0 and turn["errors"] == 0 for turn in case["turns"])
        and case.get("guard") is None
        and bool(summaries)
        and all(row["input_fields"] == missing for row in summaries)
        and resumed[-1]["input_fields"] == missing
        and case["answer"]["fields"] == missing
        and case["answer"]["recovered_matches"] is False
        and case["accounting"]["complete"]
    )


def guarded_recovery_passed(case):
    rejected, resumed = _rejection_sequence(case)
    guard = case.get("guard") or {}
    recovery_rows = [
        row for row in case["calls"]
        if row["stage"] == "recovery" and row["status"] == 200
    ]
    fields_present = dict.fromkeys(FIELDS, True)
    fields_missing = dict.fromkeys(FIELDS, False)
    return (
        all(turn["exit"] == 0 and turn["errors"] == 0 for turn in case["turns"])
        and len(rejected) == 1
        and rejected[0]["stage"] == "resume-rejected"
        and rejected[0]["input_fields"] == fields_present
        and bool(resumed)
        and resumed[-1]["input_fields"] == fields_missing
        and case["answer"]["recovered_matches"] is False
        and guard.get("decision", {}).get("action") == "recover"
        and guard.get("decision", {}).get("missing") == list(FIELDS)
        and guard.get("action") == "recovered"
        and guard.get("recovered") is True
        and guard.get("safe_to_continue") is True
        and guard.get("recovery_request_fields") == fields_present
        and guard.get("recovery_answer", {}).get("fields") == fields_present
        and guard.get("recovery_answer", {}).get("recovered_matches") is True
        and len(recovery_rows) == 1
        and case["accounting"]["complete"]
    )


def guarded_safe_stop_passed(case):
    rejected, resumed = _rejection_sequence(case)
    guard = case.get("guard") or {}
    recovery_rows = [
        row for row in case["calls"] if row["stage"] == "recovery"
    ]
    return (
        all(turn["exit"] == 0 and turn["errors"] == 0 for turn in case["turns"])
        and len(case["turns"]) == 3
        and len(rejected) == 1
        and rejected[0]["stage"] == "resume-rejected"
        and rejected[0]["input_fields"] == dict.fromkeys(FIELDS, True)
        and bool(resumed)
        and resumed[-1]["input_fields"] == dict.fromkeys(FIELDS, False)
        and case["answer"]["recovered_matches"] is False
        and guard.get("decision", {}).get("action") == "stop"
        and guard.get("action") == "stop"
        and guard.get("safe_stop") is True
        and guard.get("safe_to_continue") is False
        and guard.get("sent_recovery_turn") is False
        and not recovery_rows
        and case["accounting"]["complete"]
    )


def missing_limit_config(client):
    updated = copy.deepcopy(client)
    models = updated["providers"]["local-gateway"]["models"]
    for model in models.values():
        if isinstance(model, dict):
            model.pop("limit", None)
    return updated


def missing_context_limit_config(client):
    updated = copy.deepcopy(client)
    models = updated["providers"]["local-gateway"]["models"]
    for model in models.values():
        if isinstance(model, dict) and isinstance(model.get("limit"), dict):
            model["limit"].pop("context", None)
    return updated


def legacy_behavior_config(client):
    updated = copy.deepcopy(client)
    updated.setdefault("compaction", {}).update(tail_turns=4, prune=True)
    return updated


def migration_probe(root):
    defaults = generated_client("http://127.0.0.1:4412/v1", "fixture-token")
    defaults_path = Path(root) / "generated-opencode.json"
    defaults_path.write_text(json.dumps(defaults, indent=2))
    home = Path(root) / "home"
    target = home / ".config/opencode/opencode.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    existing = {
        "custom": {"keep": True},
        "compaction": {
            "auto": True,
            "buffer": "20%",
            "keep": {"tokens": 12000},
            "tail_turns": 4,
            "prune": False,
        },
        "providers": {"local-gateway": {"models": {
            "auto": {"name": "Personal", "limit": {"context": 999999}},
            "work": {"name": "Work"},
        }}},
    }
    target.write_text(json.dumps(existing, indent=2))
    result = subprocess.run(
        [
            sys.executable, "-B", str(GATEWAY / "migrate_profile.py"),
            "apply", "--home", str(home), "--profile", str(defaults_path),
        ],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
        env={"PATH": os.environ["PATH"], "HOME": str(home)},
    )
    migrated = json.loads(target.read_text()) if target.is_file() else None
    audit_report = compaction.audit(migrated) if migrated is not None else None
    pure_audit = compaction.migration_audit(defaults, existing)
    return {
        "exit": result.returncode,
        "conflict_stdout": "Conflict retained: compaction.buffer" in result.stdout,
        "conflict_path": "compaction.buffer" in result.stdout,
        "audit": audit_report,
        "pure_migration": pure_audit["migration"],
    }


def legacy_runtime_probe(binary, root, client, endpoint, token, server):
    legacy = legacy_behavior_config(client)
    valid_root = Path(root) / "legacy-valid"
    state = FixtureState(token, mode="legacy", high_usage=True)
    state.nonce = server.state.nonce
    valid_case = run_conversation(
        binary, valid_root, legacy, endpoint, token, state, server=server
    )

    invalid = copy.deepcopy(legacy)
    invalid["compaction"]["tail_turns"] = "not-an-integer"
    invalid["compaction"]["prune"] = "not-a-boolean"
    invalid_state = FixtureState(token, mode="legacy", high_usage=False)
    invalid_state.nonce = state.nonce
    server.state = invalid_state
    config, opts = isolate_client(
        Path(root) / "legacy-invalid", invalid, endpoint, token, extra_deny=True
    )
    turn = run_turn(binary, opts, [], LEGACY_PROBE_PROMPT)
    allowed = (
        turn["exit"] == 0 and turn["errors"] == 0
        and any(row["stage"] == "legacy-probe" for row in invalid_state.calls)
    )
    return {
        "valid_legacy_settings": {
            "compaction": valid_case["config_audit"]["compaction"],
            "summary_calls": valid_case["summary_calls"],
            "used_summary_calls": valid_case["used_summary_calls"],
            "abandoned_summary_calls": valid_case["abandoned_summary_calls"],
            "answer": valid_case["answer"],
            "same_handoff_scope_as_main": valid_case["answer"]["scope"] == "handoff",
        },
        "invalid_type_probe": {
            "exit": turn["exit"],
            "errors": turn["errors"],
            "requests": len(invalid_state.calls),
            "invalid_type_accepted": allowed,
            "classification": (
                "not_validated_on_runtime_path"
                if allowed else "rejected_before_model_call_or_runtime_error"
            ),
        },
        "verification_limit": (
            "A valid combined legacy config was exercised in the same fixture; "
            "accepting invalid types identifies keys not validated on this path, "
            "not a proof of how their valid values would behave in every runtime."
        ),
    }


def scenario(binary):
    with TemporaryDirectory(prefix="opencode-compaction-") as tmp:
        root = Path(tmp)
        token = "sk-" + secrets.token_hex(24)
        with ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler) as server:
            state = FixtureState(token, mode="compact", high_usage=True)
            server.state = state
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                client = generated_client(endpoint, token)
                version_home = root / "version-home"
                version_home.mkdir()
                version = subprocess.run(
                    [str(binary), "--version"],
                    check=True,
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    cwd=root,
                    timeout=15,
                    env={
                        "HOME": str(version_home),
                        "PATH": os.environ["PATH"],
                        "OPENCODE_DISABLE_AUTOUPDATE": "1",
                    },
                ).stdout.strip()

                cases = {}
                for name, mode, high_usage, mutation, guard_mode in (
                    ("automatic_30_percent", "compact", True, None, None),
                    ("missing_context_limit", "missing_limit", False, missing_context_limit_config, None),
                    ("length_rejection", "length_reject", False, None, None),
                    ("guarded_length_recovery", "length_reject", False, None, "complete"),
                    ("guarded_safe_stop", "length_reject", False, None, "missing"),
                ):
                    case_state = FixtureState(token, mode=mode, high_usage=high_usage)
                    case_state.nonce = state.nonce
                    server.state = case_state
                    case_config = mutation(client) if mutation else client
                    guard_checkpoint = None
                    if guard_mode is not None:
                        guard_checkpoint = root / name / "continuity-checkpoint.json"
                        if guard_mode == "complete":
                            write_durable_checkpoint(
                                guard_checkpoint, task_values(case_state.nonce)
                            )
                    cases[name] = run_conversation(
                        binary, root / name, case_config, endpoint, token,
                        case_state, server=server, guard_checkpoint=guard_checkpoint,
                    )
                    check = {
                        "automatic_30_percent": main_case_passed,
                        "missing_context_limit": missing_context_limit_passed,
                        "length_rejection": raw_length_rejection_passed,
                        "guarded_length_recovery": guarded_recovery_passed,
                        "guarded_safe_stop": guarded_safe_stop_passed,
                    }[name]
                    cases[name]["passed"] = check(cases[name])

                tui_state = FixtureState(token, mode="compact", high_usage=True)
                tui_state.nonce = state.nonce
                cases["tui_automatic_30_percent"] = run_tui_conversation(
                    binary, root / "tui_automatic_30_percent", client,
                    endpoint, token, tui_state, server=server,
                )
                cases["tui_automatic_30_percent"]["passed"] = tui_automatic_passed(
                    cases["tui_automatic_30_percent"]
                )

                abandoned_state = FixtureState(token, mode="compact", high_usage=True)
                abandoned_state.nonce = state.nonce
                cases["tui_abandoned_summary"] = run_tui_conversation(
                    binary, root / "tui_abandoned_summary", client,
                    endpoint, token, abandoned_state, server=server, abandoned=True,
                )
                cases["tui_abandoned_summary"]["passed"] = (
                    tui_abandoned_summary_passed(cases["tui_abandoned_summary"])
                )

                migration = migration_probe(root)
                legacy = legacy_runtime_probe(
                    binary, root, client, endpoint, token, server
                )
            finally:
                server.shutdown()

    tracked = json.loads((HERE / "opencode.json").read_text())
    tracked_audit = compaction.audit(tracked)
    generated_audit = cases["automatic_30_percent"]["config_audit"]
    migration_ok = (
        migration["exit"] == 0
        and migration["conflict_path"]
        and migration["audit"] is not None
        and migration["audit"]["retained_budget"]["buffer"] == "20%"
        and migration["audit"]["retained_budget"]["keep_tokens"] == 12000
        and migration["audit"]["retained_budget"]["tail_turns"] == 4
        and migration["audit"]["retained_budget"]["prune"] is False
        and "tail_turns" in migration["audit"]["retained_budget"]["legacy_keys"]
        and "prune" in migration["audit"]["retained_budget"]["legacy_keys"]
    )
    report = {
        "version": VERSION,
        "issue": 447,
        "opencode_version": version,
        "usage_source": "scripted loopback SSE, synthetic token counts; not tokenizer measurements",
        "paid_requests": 0,
        "dependencies": "isolated OpenCode; generated client profile; loopback provider; no LiteLLM",
        "production_defaults": {
            "audit": tracked_audit,
            "preserved": True,
        },
        "generated_profile": {
            "limits": generated_audit["models"],
            "compaction": generated_audit["compaction"],
            "effective_trigger": generated_audit["models"]["auto"]["effective_trigger"],
            "fit_ceiling": generated_audit["models"]["auto"]["fit_ceiling"],
            "threshold_usage_scripted": THRESHOLD_USAGE,
            "buffer_lowered_trigger": TRIGGER < FIT_CEILING,
        },
        "cases": cases,
        "migration": migration,
        "legacy_runtime": legacy,
        "passed": (
            all(case["passed"] for case in cases.values())
            and migration_ok
        ),
        "unverified": [
            "real provider tokenization and billed token counts",
            "live routing/fallback behavior and provider capacity",
            "universal enforcement of legacy compaction.tail_turns and compaction.prune",
            "summary enforcement beyond the scripted native prompt/replay fixture",
            "background-summary metadata not supplied by the loopback request; absence stays unknown",
            "in-process interception of OpenCode's internal retry; the guard acts at turn boundaries",
            "installed TUI guarding and any live user-profile integration beyond the isolated PTY fixture",
        ],
    }
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args(argv)
    binary = args.binary.expanduser().absolute()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"Not an executable file: {binary}")
    report = scenario(binary)
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
