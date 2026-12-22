"""Opt-in decision trace filter for ``opencode run --format json`` JSONL.

Usage:
    opencode run --format json ... | python3 gateway/opencode/decision_trace.py

Experiment-only planner instruction:
Before acting, report one line DECISION <direct|delegate|split> <single|independent|dependency|conflict|unavailable|other> <candidate-count>.

Reads JSONL events from stdin and writes one compact JSON object to stdout.
Only allowlisted values are emitted; free text, identifiers, prompts, inputs,
outputs and errors are never echoed. Malformed input or a malformed parent text
event makes all parent fields unknown; malformed evidence takes precedence over
conflicting valid markers. Identical valid markers are duplicates, not a
conflict. Native activity comes only from parent subagent tool calls; missing
state, timestamps or resume evidence degrades to unknown/null.
"""

import datetime
import json
import math
import re
import sys

APPROACHES = frozenset(("direct", "delegate", "split"))
REASONS = frozenset(("single", "independent", "dependency", "conflict", "unavailable", "other"))
MARKER = re.compile(r"DECISION ([a-z]+) ([a-z]+) (0|[1-9][0-9]*)")
PARENT_KEYS = ("parentID", "parentId", "parent_id", "parentSessionID", "parentSessionId")
RESUME_KEYS = (
    "task_id", "taskId", "taskID", "resume_task_id", "resumeTaskId",
    "resume", "session_id", "sessionId", "sessionID",
)
DENIAL = re.compile(
    r"permission.{0,24}(?:rejected|denied)|(?:rejected|denied).{0,24}permission|accessdenied"
)
FALLBACK = {
    "parent_decision": {
        "evidence": "malformed", "approach": "unknown", "reason": "unknown", "candidate_count": None,
    },
    "native_subagent_activity": {"calls": [], "first_dispatch_latency_ms": None},
}


def _session_ids(event):
    ids = []
    part = event.get("part")
    for container in (event, part if isinstance(part, dict) else None):
        if container is not None:
            value = container.get("sessionID")
            if isinstance(value, str) and value:
                ids.append(value)
    return ids


def _has_parent(event):
    part = event.get("part")
    for container in (event, part if isinstance(part, dict) else None):
        if container is not None and any(container.get(key) not in (None, "") for key in PARENT_KEYS):
            return True
    return False


def _timestamp(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
        return number if math.isfinite(number) and number >= 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.timestamp() * 1000.0


def _is_denial(error):
    if isinstance(error, dict):
        return any(_is_denial(error[key]) for key in
                   ("name", "code", "type", "kind", "reason", "error", "data") if key in error)
    if isinstance(error, list):
        return any(_is_denial(item) for item in error)
    if not isinstance(error, str):
        return False
    compact = re.sub(r"[^a-z0-9]+", "", error.lower())
    return compact in ("eacces", "eperm") or DENIAL.search(compact) is not None


def _continuation(state):
    data = state.get("input")
    if not isinstance(data, dict):
        return "unknown"
    present = [key for key in RESUME_KEYS if key in data]
    if not present:
        return "fresh"
    if len(present) > 1:
        return "unknown"
    value = data[present[0]]
    return "resumed" if isinstance(value, str) and value.strip() else "unknown"


def _outcome(state):
    status = state.get("status")
    error = state.get("error")
    has_error = error not in (None, "", {}, [])
    if not isinstance(status, str):
        return "unknown"
    if status in ("pending", "running"):
        return "unknown" if has_error else "pending"
    if status == "completed":
        return "unknown" if has_error else "completed_dispatch"
    if status in ("error", "failed"):
        return "denied" if _is_denial(error) else "failed"
    if status in ("denied", "rejected"):
        return "denied"
    return "unknown"


def _describe_call(state):
    if not isinstance(state, dict):
        return {"continuation": "unknown", "outcome": "unknown"}
    return {"continuation": _continuation(state), "outcome": _outcome(state)}


def _prose(event, part):
    for obj in (part, event):
        if obj.get("synthetic") is True or obj.get("ignored") is True:
            return True
        role = obj.get("role")
        if role is not None and role != "assistant":
            return True
    return False


def _marker_line(line):
    match = MARKER.fullmatch(line)
    if match and match.group(1) in APPROACHES and match.group(2) in REASONS:
        return match.group(1), match.group(2), int(match.group(3))
    return None


def analyze(events, malformed_input=False):
    child_sessions = set()
    for event in events:
        if _has_parent(event):
            child_sessions.update(_session_ids(event))
    root = next((sid for event in events for sid in _session_ids(event)
                 if sid not in child_sessions), None)

    parent_malformed = bool(malformed_input)
    markers = set()
    calls = []
    timestamps_ok = not malformed_input
    earliest = None
    first_call_seen = False
    first_call_ts = None
    for event in events:
        stamp = _timestamp(event.get("timestamp"))
        if stamp is None:
            timestamps_ok = False
        elif earliest is None or stamp < earliest:
            earliest = stamp
        ids = _session_ids(event)
        kind = event.get("type")
        if root is None or not ids or any(sid != root for sid in ids):
            if kind in ("text", "tool_use") and not ids:
                parent_malformed = True
            continue
        part = event.get("part")
        if kind == "text":
            if not isinstance(part, dict):
                parent_malformed = True
                continue
            if part.get("type") not in (None, "text"):
                parent_malformed = True
                continue
            if _prose(event, part):
                continue
            text = part.get("text")
            if not isinstance(text, str):
                parent_malformed = True
                continue
            for line in text.splitlines():
                if line.startswith("DECISION"):
                    marker = _marker_line(line)
                    if marker is None:
                        parent_malformed = True
                    else:
                        markers.add(marker)
        elif kind == "tool_use":
            if not isinstance(part, dict) or part.get("tool") != "subagent":
                continue
            if not first_call_seen:
                first_call_seen = True
                first_call_ts = stamp
            calls.append(_describe_call(part.get("state")))

    if parent_malformed:
        evidence = "malformed"
    elif len(markers) > 1:
        evidence = "conflicting"
    elif markers:
        evidence = "valid"
    else:
        evidence = "missing"
    approach, reason, count = next(iter(markers)) if evidence == "valid" else ("unknown", "unknown", None)
    latency = None
    if (timestamps_ok and first_call_seen and earliest is not None and first_call_ts is not None
            and first_call_ts >= earliest):
        latency = int(round(first_call_ts - earliest))
    return {
        "parent_decision": {
            "evidence": evidence,
            "approach": approach,
            "reason": reason,
            "candidate_count": count,
        },
        "native_subagent_activity": {
            "calls": calls,
            "first_dispatch_latency_ms": latency,
        },
    }


def _load():
    data = sys.stdin.buffer.read().decode("utf-8", "replace")
    events = []
    malformed = False
    for line in data.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            malformed = True
            continue
        if not isinstance(event, dict):
            malformed = True
            continue
        events.append(event)
    return events, malformed


def main():
    try:
        result = analyze(*_load())
    except Exception:
        result = FALLBACK
    try:
        sys.stdout.write(json.dumps(result, separators=(",", ":"), ensure_ascii=True) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


if __name__ == "__main__":
    main()
