"""Privacy-safe delegation and exploration progress diagnosis.

This helper reduces observed ``opencode run --format json`` JSONL events to a
small advisory report. It never echoes free text, prompts, tool input, tool
output, errors, raw paths, raw tool arguments or raw session identifiers. It
only returns counts, allow-listed status values and opaque SHA-256 session
references. It never authorizes execution or changes permissions.

Delegation states are observation-based:

* ``unavailable`` -- no subagent call was observed and the parent explicitly
  reported delegation unavailable (observed notice or valid DECISION marker).
* ``unused`` -- no subagent call was observed and no unavailable signal exists.
* ``denied`` -- a subagent call was attempted and denied/rejected.
* ``completed`` -- all observed parent dispatches completed.
* ``failed``/``pending``/``unknown`` preserve other observed subagent outcomes
  instead of guessing a successful delegation.

Repeated exploration is a completed read/search operation repeated in the same
parent session without an intervening completed edit, shell check or completed
delegation. Distinct exploration, edits, checks and completed delegation count
as progress. Child sessions are reported separately; children observed without
a parent subagent call are attributed to an external actor, not autonomous
parent delegation.

Resumed subagent calls are summarized separately using only an opaque child
reference and a prompt comparison (``same_request``, ``changed_request`` or
``unknown``). Prompt text is hashed internally and never emitted, and the
summary neither suppresses follow-ups nor changes permissions.
"""

import hashlib
import json
import re

VERSION = 1

EXPLORATION_TOOLS = frozenset(("read", "grep", "glob"))
EDIT_TOOLS = frozenset(("edit", "write", "patch", "apply_patch"))
DELEGATION_TOOL = "subagent"
CHECK_TOOL = "shell"

APPROACHES = frozenset(("direct", "delegate", "split"))
REASONS = frozenset(("single", "independent", "dependency", "conflict", "unavailable", "other"))
MARKER = re.compile(r"DECISION ([a-z]+) ([a-z]+) (0|[1-9][0-9]*)")
PARENT_KEYS = ("parentID", "parentId", "parent_id", "parentSessionID", "parentSessionId")
SESSION_INPUT_KEYS = ("sessionID", "sessionId", "session_id")
DENIAL = re.compile(
    r"permission.{0,24}(?:rejected|denied)|(?:rejected|denied).{0,24}permission|accessdenied"
)


def _digest(namespace, value):
    return hashlib.sha256(f"{namespace}:{value}".encode("utf-8")).hexdigest()


def _session_ids(event):
    ids = []
    part = event.get("part")
    for container in (event, part if isinstance(part, dict) else None):
        if container is not None:
            value = container.get("sessionID")
            if isinstance(value, str) and value and value not in ids:
                ids.append(value)
    return ids


def _has_parent(event):
    part = event.get("part")
    for container in (event, part if isinstance(part, dict) else None):
        if container is not None and any(container.get(key) not in (None, "") for key in PARENT_KEYS):
            return True
    return False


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


def _has_error(error):
    return error not in (None, "", {}, [])


def _is_denial(error):
    if isinstance(error, dict):
        return any(
            _is_denial(error[key])
            for key in ("name", "code", "type", "kind", "reason", "error", "data")
            if key in error
        )
    if isinstance(error, list):
        return any(_is_denial(item) for item in error)
    if not isinstance(error, str):
        return False
    compact = re.sub(r"[^a-z0-9]+", "", error.lower())
    return compact in ("eacces", "eperm") or DENIAL.search(compact) is not None


def _outcome(state):
    if not isinstance(state, dict):
        return "unknown"
    status = state.get("status")
    error = state.get("error")
    has_error = _has_error(error)
    if not isinstance(status, str):
        return "unknown"
    if status in ("pending", "running"):
        return "unknown" if has_error else "pending"
    if status == "completed":
        return "unknown" if has_error else "completed"
    if status in ("error", "failed"):
        return "denied" if _is_denial(error) else "failed"
    if status in ("denied", "rejected"):
        return "denied"
    return "unknown"


def _fingerprint(tool, tool_input):
    """Hash an exploration operation without retaining its raw input or path."""
    encoded = json.dumps(
        [tool, tool_input], sort_keys=True, separators=(",", ":"),
        ensure_ascii=True, default=str,
    )
    return hashlib.sha256(("exploration:" + encoded).encode("utf-8")).hexdigest()


def _new_state():
    return {
        "exploration_calls": 0,
        "distinct": set(),
        "seen": {},
        "repeated_exploration": 0,
        "edits": 0,
        "checks": 0,
        "delegation": {
            "attempted": 0, "completed": 0, "denied": 0,
            "failed": 0, "pending": 0, "unknown": 0,
        },
        "requests": {},
        "resume_requests": [],
        "version": 0,
        "state": "idle",
    }


def _session_report(raw_id, role, state):
    return {
        "identity": _digest("session", raw_id) if raw_id is not None else None,
        "role": role,
        "state": state["state"],
        "blocker": "repeated_exploration" if state["state"] == "repeated_exploration" else None,
        "exploration_calls": state["exploration_calls"],
        "distinct_exploration": len(state["distinct"]),
        "repeated_exploration": state["repeated_exploration"],
        "edits": state["edits"],
        "checks": state["checks"],
        "delegation": dict(state["delegation"]),
    }


def analyze(events, malformed_input=False):
    """Analyze observed trace events and return a redacted diagnosis."""
    malformed = bool(malformed_input)
    try:
        events = list(events)
    except TypeError:
        events = []
        malformed = True

    all_sessions = []
    child_sessions = set()
    for event in events:
        if not isinstance(event, dict):
            malformed = True
            continue
        ids = _session_ids(event)
        for sid in ids:
            if sid not in all_sessions:
                all_sessions.append(sid)
        if _has_parent(event):
            child_sessions.update(ids)

    root = next((sid for sid in all_sessions if sid not in child_sessions), None)
    states = {sid: _new_state() for sid in all_sessions}
    child_ids = {sid for sid in all_sessions if sid != root}
    child_ids.update(child_sessions - {root})
    markers = set()
    marker_malformed = False
    notice_unavailable = False

    def is_parent_key(key):
        return (root is not None and key == root) or (root is None and key is None)

    for event in events:
        if not isinstance(event, dict):
            continue
        ids = _session_ids(event)
        if len(ids) > 1:
            malformed = True
        key = ids[0] if ids else None
        if key is None and root is not None:
            if event.get("type") in ("text", "tool_use"):
                malformed = True
            continue
        if key is None and root is None:
            states.setdefault(None, _new_state())
        if key is not None:
            states.setdefault(key, _new_state())

        state = states[key]
        parent = is_parent_key(key)
        kind = event.get("type")
        if kind == "text":
            part = event.get("part")
            if not isinstance(part, dict):
                malformed = True
                continue
            if part.get("type") not in (None, "text"):
                malformed = True
                continue
            if _prose(event, part):
                continue
            text = part.get("text")
            if not isinstance(text, str):
                malformed = True
                continue
            if parent:
                for line in text.splitlines():
                    if line.startswith("DECISION"):
                        marker = _marker_line(line)
                        if marker is None:
                            marker_malformed = True
                            malformed = True
                        else:
                            markers.add(marker)
                    compact = re.sub(r"[^a-z0-9]+", "", line.casefold())
                    if compact == "delegationunavailable":
                        notice_unavailable = True
        elif kind == "tool_use":
            part = event.get("part")
            if not isinstance(part, dict):
                malformed = True
                continue
            tool = part.get("tool")
            if not isinstance(tool, str) or not tool:
                malformed = True
                continue
            tool_state = part.get("state")
            status = tool_state.get("status") if isinstance(tool_state, dict) else None
            tool_input = tool_state.get("input") if isinstance(tool_state, dict) else None

            if tool == DELEGATION_TOOL:
                outcome = _outcome(tool_state)
                counts = state["delegation"]
                counts["attempted"] += 1
                counts[outcome] += 1
                if parent and isinstance(tool_state, dict):
                    sources = [tool_input] if isinstance(tool_input, dict) else []
                    metadata = tool_state.get("metadata")
                    if isinstance(metadata, dict):
                        nested = metadata.get("metadata")
                        if isinstance(nested, dict):
                            sources.append(nested)
                    for source in sources:
                        for name in SESSION_INPUT_KEYS:
                            value = source.get(name)
                            if isinstance(value, str) and value and value != root:
                                child_ids.add(value)
                    resumed_child = None
                    if isinstance(tool_input, dict):
                        for name in SESSION_INPUT_KEYS:
                            value = tool_input.get(name)
                            if isinstance(value, str) and value.strip():
                                resumed_child = value
                                break
                    call_child = resumed_child
                    if call_child is None:
                        for source in sources:
                            for name in SESSION_INPUT_KEYS:
                                value = source.get(name)
                                if isinstance(value, str) and value and value != root:
                                    call_child = value
                                    break
                            if call_child is not None:
                                break
                    prompt = tool_input.get("prompt") if isinstance(tool_input, dict) else None
                    request = _digest("request", prompt) if isinstance(prompt, str) else None
                    if resumed_child is not None:
                        prior = state["requests"].get(resumed_child)
                        if request is None or prior is None:
                            comparison = "unknown"
                        elif request == prior:
                            comparison = "same_request"
                        else:
                            comparison = "changed_request"
                        state["resume_requests"].append({
                            "child": _digest("session", resumed_child),
                            "comparison": comparison,
                            "outcome": outcome,
                        })
                        if request is not None:
                            state["requests"][resumed_child] = request
                    elif call_child is not None and request is not None:
                        state["requests"][call_child] = request
                if outcome == "completed":
                    state["version"] += 1
                    state["state"] = "progress"
            elif tool in EXPLORATION_TOOLS and status == "completed":
                fingerprint = _fingerprint(tool, tool_input)
                state["exploration_calls"] += 1
                prior = state["seen"].get(fingerprint)
                if prior == state["version"]:
                    state["repeated_exploration"] += 1
                    state["state"] = "repeated_exploration"
                else:
                    state["seen"][fingerprint] = state["version"]
                    state["distinct"].add(fingerprint)
                    state["state"] = "progress"
            elif tool in EDIT_TOOLS and status == "completed":
                state["edits"] += 1
                state["version"] += 1
                state["state"] = "progress"
            elif (tool == CHECK_TOOL and status == "completed"
                    and isinstance(tool_input, dict)
                    and isinstance(tool_input.get("command"), str)
                    and tool_input["command"].strip()):
                state["checks"] += 1
                state["version"] += 1
                state["state"] = "progress"
            elif tool == CHECK_TOOL and status == "completed":
                malformed = True

    marker_unavailable = (
        not marker_malformed
        and len(markers) == 1
        and next(iter(markers))[1] == "unavailable"
    )
    unavailable_observed = notice_unavailable or marker_unavailable

    parent_key = root
    parent_state = states.get(parent_key) if parent_key is not None else states.get(None)
    if parent_state is None:
        parent_state = _new_state()
    parent_report = _session_report(parent_key, "parent", parent_state)
    parent_counts = parent_state["delegation"]

    # Keep individual completion counts for diagnostics. A later success
    # cannot turn a partially rejected run into a clean acceptance result.
    if parent_counts["completed"] and parent_counts["completed"] == parent_counts["attempted"]:
        status = "completed"
    elif parent_counts["completed"] and parent_counts["denied"]:
        status = "failed"
    elif parent_counts["denied"]:
        status = "denied"
    elif parent_counts["failed"]:
        status = "failed"
    elif parent_counts["pending"]:
        status = "pending"
    elif parent_counts["unknown"]:
        status = "unknown"
    elif parent_counts["attempted"] == 0:
        status = "unavailable" if unavailable_observed else "unused"
    else:
        status = "unknown"

    children = sorted(_digest("session", sid) for sid in child_ids)
    if parent_counts["attempted"] > 0:
        actor = "parent"
    elif children:
        actor = "external"
    else:
        actor = "none"

    session_reports = []
    for raw_id, state in states.items():
        if raw_id == root or (root is None and raw_id is None):
            role = "parent"
        elif raw_id in child_ids:
            role = "child"
        else:
            role = "other"
        session_reports.append(_session_report(raw_id, role, state))
    session_reports.sort(key=lambda row: (
        0 if row["role"] == "parent" else 1 if row["role"] == "child" else 2,
        row["identity"] or "",
    ))

    progress = {
        "state": parent_report["state"],
        "blocker": parent_report["blocker"],
        "exploration_calls": parent_report["exploration_calls"],
        "distinct_exploration": parent_report["distinct_exploration"],
        "repeated_exploration": parent_report["repeated_exploration"],
        "edits": parent_report["edits"],
        "checks": parent_report["checks"],
        "delegation_completed": parent_counts["completed"],
    }
    return {
        "version": VERSION,
        "redacted": True,
        "malformed": malformed,
        "delegation": {
            "status": status,
            "parent": parent_report["identity"],
            "children": children,
            "actor": actor,
            "attempted": parent_counts["attempted"],
            "completed": parent_counts["completed"],
            "denied": parent_counts["denied"],
            "failed": parent_counts["failed"],
            "pending": parent_counts["pending"],
            "unknown": parent_counts["unknown"],
            "unavailable_observed": unavailable_observed,
            "resume_requests": list(parent_state["resume_requests"]),
        },
        "progress": progress,
        "sessions": session_reports,
    }


def diagnose(events, malformed_input=False):
    """Alias for :func:`analyze`."""
    return analyze(events, malformed_input=malformed_input)


def analyze_jsonl(payload):
    """Parse JSONL text safely and return a redacted diagnosis."""
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", "replace")
    if not isinstance(payload, str):
        raise TypeError("expected JSONL text")
    events = []
    malformed = False
    for line in payload.split("\n"):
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
    return analyze(events, malformed_input=malformed)


def diagnose_jsonl(payload):
    """Alias for :func:`analyze_jsonl`."""
    return analyze_jsonl(payload)


__all__ = ["analyze", "analyze_jsonl", "diagnose", "diagnose_jsonl", "VERSION"]
