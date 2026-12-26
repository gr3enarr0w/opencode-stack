"""Redacted two-turn forced-compaction probe helper.

The helper is intentionally independent of any specific gateway or HTTP
client.  Callers provide two small callbacks:

* ``send(text)`` starts one new user turn.
* ``messages()`` returns the session message history newest-first as a list
  of dictionaries.

Before each send the helper snapshots message identifiers and waits until the
session is idle.  After sending it waits for a new, complete assistant text
response followed by a new idle boundary.  Old messages, partial
assistant messages and tool output are excluded.  A wrong response still gets
captured so the next turn can run instead of aborting the probe.

The returned report contains only fixed labels, booleans, lengths and turn
counts.  Prompts, expected markers, raw responses, message identifiers and
exception text are never retained in the report.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
import time

VERSION = 1

_IDLE_VALUES = frozenset({"idle"})
_BUSY_VALUES = frozenset({"busy", "running", "streaming", "pending", "partial"})
_FAILED_VALUES = frozenset({"error", "failed", "aborted", "cancelled", "canceled"})
_TOOL_FINISHES = frozenset({"tool-calls"})
_COMPLETE_FINISHES = frozenset({
    "stop", "completed", "complete", "done", "length", "content-filter",
})


class _InvalidMessages(Exception):
    pass


def _norm(value):
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace("_", "-").replace(".", "-")
    return normalized or None


def _sources(row):
    """Yield the row and its wrapped OpenCode metadata mapping."""
    yield row
    nested = row.get("info")
    if isinstance(nested, Mapping):
        yield nested


def _row_id(row):
    for source in _sources(row):
        value = source.get("id")
        if isinstance(value, str) and value:
            return value
    return None


def _row_role(row):
    for source in _sources(row):
        for key in ("role", "type"):
            value = _norm(source.get(key))
            if value in ("assistant", "tool", "user", "system"):
                return value
    return None


def _row_is_idle(row):
    if _row_role(row) is not None:
        return False
    for source in _sources(row):
        for key in ("type", "kind", "status", "state"):
            if _norm(source.get(key)) in _IDLE_VALUES:
                return True
    return False


def _row_is_busy(row):
    for source in _sources(row):
        for key in ("type", "kind", "status", "state", "phase"):
            if _norm(source.get(key)) in _BUSY_VALUES:
                return True
    return False


def _content_items(row):
    for source in _sources(row):
        for key in ("content", "parts"):
            value = source.get(key)
            if isinstance(value, (list, tuple)):
                return list(value)
    return []


def _part_type(part):
    if isinstance(part, Mapping):
        return _norm(part.get("type"))
    return None


def _is_tool_part(part):
    if not isinstance(part, Mapping):
        return False
    part_type = _part_type(part)
    return bool(part_type and ("tool" in part_type or "function" in part_type))


def _row_has_tool(row):
    for source in _sources(row):
        if _norm(source.get("finish")) in _TOOL_FINISHES:
            return True
    return any(_is_tool_part(part) for part in _content_items(row))


def _assistant_text(row):
    pieces = []
    for part in _content_items(row):
        if isinstance(part, str):
            pieces.append(part)
            continue
        if not isinstance(part, Mapping):
            continue
        if _part_type(part) in (None, "text"):
            value = part.get("text")
            if isinstance(value, str):
                pieces.append(value)
    return "".join(pieces).strip()


def _row_complete(row):
    if _row_role(row) != "assistant":
        return False
    has_finish = False
    for source in _sources(row):
        for flag in ("partial", "streaming", "incomplete"):
            if source.get(flag) is True:
                return False
        for key in ("status", "state", "phase"):
            value = _norm(source.get(key))
            if value in _BUSY_VALUES or value in _FAILED_VALUES:
                return False
        if "finish" in source:
            has_finish = True
            raw_finish = source.get("finish")
            if not isinstance(raw_finish, str) or not raw_finish.strip():
                return False
            finish = _norm(raw_finish)
            if finish in _TOOL_FINISHES or finish in _FAILED_VALUES:
                return False
            if finish not in _COMPLETE_FINISHES:
                return False
        if "time" in source:
            timing = source.get("time")
            if not isinstance(timing, Mapping) or not timing.get("completed"):
                return False
    return has_finish


def _snapshot(rows):
    ids = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        ident = _row_id(row)
        if ident is not None:
            ids.add(ident)
    return ids


def _session_busy(rows, is_idle=None):
    messages = [row for row in rows if isinstance(row, Mapping)]
    if is_idle is not None:
        return not bool(is_idle(messages))
    if not messages:
        return False
    newest_idle = next(
        (index for index, row in enumerate(messages) if _row_is_idle(row)),
        None,
    )
    if newest_idle is not None:
        for row in messages[:newest_idle]:
            if _row_is_busy(row):
                return True
            if _row_role(row) in ("user", "assistant", "tool"):
                return True
        return False
    newest = messages[0]
    if _row_is_busy(newest):
        return True
    role = _row_role(newest)
    if role in ("user", "tool"):
        return True
    if role == "assistant":
        if _row_has_tool(newest):
            return True
        return not _row_complete(newest)
    return False


def _find_response(rows, snapshot):
    new_idle_seen = False
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        ident = _row_id(row)
        if ident is None or ident in snapshot:
            continue
        if _row_is_idle(row):
            new_idle_seen = True
            continue
        if not new_idle_seen or _row_role(row) != "assistant":
            continue
        if _row_has_tool(row) or not _row_complete(row):
            continue
        text = _assistant_text(row)
        if text:
            return text
    return None


def _read_messages(messages):
    value = messages()
    if isinstance(value, tuple):
        value = list(value)
    if not isinstance(value, list):
        raise _InvalidMessages()
    return value


def _wait_for(messages, check, *, timeout, poll_interval, clock, sleep):
    deadline = clock() + timeout
    last_error = None
    while True:
        try:
            rows = _read_messages(messages)
            result = check(rows)
            if result is not None:
                return result, None, False
            last_error = None
        except _InvalidMessages:
            return None, "messages_error", False
        except Exception as error:  # Keep transient transport failures out of reports.
            last_error = "timeout" if isinstance(error, TimeoutError) else "messages_error"
        now = clock()
        if now >= deadline:
            if last_error is not None:
                return None, last_error, True
            return None, "timeout", True
        delay = min(poll_interval, max(0.0, deadline - now))
        sleep(delay)


def _turn(turn, *, sent, captured, exact, contains, length, timed_out, error):
    return {
        "turn": turn,
        "sent": sent,
        "captured": captured,
        "exact": exact,
        "contains": contains,
        "length": length,
        "timed_out": timed_out,
        "error": error,
    }


def run_probe(send, messages, prompts, marker, *, timeout=60.0,
              poll_interval=0.2, clock=time.monotonic, sleep=time.sleep,
              is_idle=None):
    """Run the expected-marker turns and return a redacted report.

    ``send`` starts a turn, ``messages`` returns newest-first message dicts
    and ``marker`` is the exact expected assistant text.  Both turns are
    attempted even if the first response has wrong text.  A timeout while
    busy or waiting for the new idle response stops further sends so the
    probe never submits a prompt while a turn is still running.
    """
    if not callable(send):
        raise ValueError("send must be callable")
    if not callable(messages):
        raise ValueError("messages must be callable")
    if not isinstance(marker, str) or not marker:
        raise ValueError("marker must be a non-empty string")
    if isinstance(prompts, (str, bytes)):
        raise ValueError("prompts must be a sequence of prompt strings")
    try:
        prompts = tuple(prompts)
    except TypeError:
        raise ValueError("prompts must be a sequence of prompt strings") from None
    if not prompts or any(not isinstance(prompt, str) or not prompt for prompt in prompts):
        raise ValueError("prompts must contain at least one non-empty string")
    if (type(timeout) not in (int, float) or not math.isfinite(timeout)
            or timeout < 0):
        raise ValueError("timeout must be a non-negative finite number")
    if (type(poll_interval) not in (int, float) or not math.isfinite(poll_interval)
            or poll_interval <= 0):
        raise ValueError("poll_interval must be a positive finite number")
    if not callable(clock) or not callable(sleep):
        raise ValueError("clock and sleep must be callable")
    if is_idle is not None and not callable(is_idle):
        raise ValueError("is_idle must be callable or None")

    turns = []
    sent_count = 0

    for number, prompt in enumerate(prompts, 1):
        idle_rows, error, timed_out = _wait_for(
            messages,
            lambda rows: rows if not _session_busy(rows, is_idle) else None,
            timeout=timeout,
            poll_interval=poll_interval,
            clock=clock,
            sleep=sleep,
        )
        if idle_rows is None:
            if error == "timeout":
                error = "busy_timeout"
            turns.append(_turn(
                number, sent=False, captured=False, exact=False, contains=False,
                length=0, timed_out=timed_out, error=error,
            ))
            break

        snapshot = _snapshot(idle_rows)
        sent_count += 1
        try:
            send(prompt)
        except TimeoutError:
            turns.append(_turn(
                number, sent=True, captured=False, exact=False, contains=False,
                length=0, timed_out=True, error="send_timeout",
            ))
            break
        except Exception:
            turns.append(_turn(
                number, sent=True, captured=False, exact=False, contains=False,
                length=0, timed_out=False, error="send_error",
            ))
            break

        text, error, timed_out = _wait_for(
            messages,
            lambda rows: _find_response(rows, snapshot),
            timeout=timeout,
            poll_interval=poll_interval,
            clock=clock,
            sleep=sleep,
        )
        if text is None:
            turns.append(_turn(
                number, sent=True, captured=False, exact=False, contains=False,
                length=0, timed_out=timed_out, error=error or "timeout",
            ))
            break

        turns.append(_turn(
            number,
            sent=True,
            captured=True,
            exact=text == marker,
            contains=marker in text,
            length=len(text),
            timed_out=False,
            error=None,
        ))

    requested = len(prompts)
    completed = (
        len(turns) == requested and sent_count == requested
        and all(turn["sent"] and turn["captured"] and not turn["timed_out"]
                and turn["error"] is None for turn in turns)
    )
    return {
        "version": VERSION,
        "redacted": True,
        "turns": turns,
        "requested_turns": requested,
        "sent_turns": sent_count,
        "completed": completed,
        "exact": completed and all(turn["exact"] for turn in turns),
        "contains": completed and all(turn["contains"] for turn in turns),
        "timed_out": any(turn["timed_out"] for turn in turns),
    }
