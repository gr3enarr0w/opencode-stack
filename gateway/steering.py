"""Offline helpers for steering story #440.

Native OpenCode TUI controls cover correction/steering, queued follow-ups,
queued-prompt management, and side questions.  ``SteerFallback`` keeps native
mid-run failure observable and verifies the explicit interrupt/resubmit
fallback with no duplicate runs or session changes.

The module also contains a deterministic scheduling pilot for the remaining
question: running a prompt once at a chosen time or on a bounded recurrence.
It never touches OpenCode, a profile, a provider, or the wall clock by itself.
A caller supplies ``FakeClock`` (or another clock) and decides what to do with
returned ``Dispatch`` values.  No production watcher is installed here.
"""
from dataclasses import dataclass, replace
import math
import re


def _finite(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


# Native cancellation is not always visible as a provider socket close.  The
# terminal harness records Escape as persisted OpenCode state (for example an
# aborted tool/part or message error).  These helpers extract only structured
# status fields so prompt text cannot masquerade as cancellation evidence.
ACTIVE_STATUS_VALUES = frozenset({
    "active", "busy", "pending", "partial", "running", "starting",
    "streaming", "working",
})
CANCELLED_STATUS_VALUES = frozenset({
    "abort", "aborted", "aborting", "cancel", "canceled", "cancelled",
    "interrupt", "interrupted",
})
IDLE_STATUS_VALUES = frozenset({"idle"})
_STATE_FIELDS = frozenset({
    "code", "error", "kind", "name", "phase", "state", "status", "type",
})
_ABORT_ERROR_SUFFIXES = (
    "abortederror", "aborterror", "cancelederror", "cancellederror",
    "cancelerror", "interruptederror",
)


def _normalize_status(value):
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace("_", "-").replace(".", "-")
    return normalized or None


def _compact_status(value):
    return value.replace("-", "").replace(" ", "")


def _is_cancel_status(field, normalized):
    if normalized in CANCELLED_STATUS_VALUES:
        return True
    if field in ("name", "type", "code", "error") and len(normalized) <= 80:
        return _compact_status(normalized).endswith(_ABORT_ERROR_SUFFIXES)
    return False


def _is_relevant_status(field, normalized):
    return (normalized in ACTIVE_STATUS_VALUES
            or normalized in IDLE_STATUS_VALUES
            or _is_cancel_status(field, normalized))


def cancellation_snapshot(rows):
    """Extract structured status fields from ``(row_key, payload)`` rows.

    ``rows`` may be OpenCode database rows or synthetic test rows.  Only
    structured state fields are retained; message text and prompt content are
    ignored so a visible word such as "aborted" is never cancellation proof.
    """
    states = {}

    def walk(value, path):
        if isinstance(value, dict):
            for field, child in value.items():
                name = str(field).lower()
                next_path = path + (name,)
                if isinstance(child, str) and name in _STATE_FIELDS:
                    normalized = _normalize_status(child)
                    if normalized and _is_relevant_status(name, normalized):
                        states[next_path] = normalized
                walk(child, next_path)
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                walk(child, path + (str(index),))

    for row_key, payload in rows:
        base = tuple(row_key) if isinstance(row_key, tuple) else (row_key,)
        walk(payload, base)
    return states


def cancellation_transition(before, after):
    """Return evidence for a new explicit cancellation/status transition.

    A pre-existing aborted row or an unrelated idle row is not evidence.  A new
    explicit aborted/cancelled/interrupted marker, or an active state changing
    to idle after the captured baseline, is required.
    """
    if before is None or after is None:
        return None
    explicit_abort = False
    status_transition = False
    transitions = []
    for path, new in after.items():
        old = before.get(path)
        field = path[-1] if path else ""
        if _is_cancel_status(field, new) and old != new:
            explicit_abort = True
            transitions.append({
                "field": field, "path": [str(part) for part in path],
                "from": old, "to": new,
            })
        elif old in ACTIVE_STATUS_VALUES and new in IDLE_STATUS_VALUES:
            status_transition = True
            transitions.append({
                "field": field, "path": [str(part) for part in path],
                "from": old, "to": new,
            })
    if not transitions:
        return None
    return {
        "explicit_abort": explicit_abort,
        "status_transition": status_transition,
        "transitions": transitions[:8],
    }


_PICKER_SELECTION_PREFIXES = (
    ">", "❯", "›", "»", "▶", "▸", "►", "→", "●", "•", "*",
)
_PICKER_SELECTION_BARS = ("┃",)
_PICKER_PAGER_SUFFIX = re.compile(r"(?:^|\s)(\d+)\s+of\s+(\d+)\s*$")
_PICKER_FOOTER_ACTIONS = (
    re.compile(r"\bdelete\s+ctrl\+d\b", re.IGNORECASE),
    re.compile(r"\bundo\s+ctrl\+u\b", re.IGNORECASE),
    re.compile(r"\bsteer\s+enter\b", re.IGNORECASE),
)


def _picker_has_action_footer(lines):
    return any(
        all(pattern.search(line) for pattern in _PICKER_FOOTER_ACTIONS)
        for line in lines
    )


def picker_selected_token(screen, tokens):
    """Return the unique queued token on a visibly selected picker row.

    A missing or ambiguous selection marker returns ``None`` so callers never
    infer the selected prompt from row order or a transient filtered view.
    The installed TUI does not draw an arrow: queued rows can each end with an
    exact ``X of Y`` pager, and the selected row is marked by a leading ``┃``
    bar while the picker shows its action footer.  Recognize that unique
    bar-prefixed token among the exact paged rows; a separate queue summary
    line that also starts with ``┃`` is not a selection.  When there is only
    one paged row without a bar, accept it as the older UI did.  Multiple
    paged rows without a unique bar selection are ambiguous and return
    ``None``.  Legacy arrow-prefixed rows are still accepted for compatibility.
    """
    tokens = tuple(tokens)
    lines = str(screen).splitlines()
    footer = _picker_has_action_footer(lines)
    selected = []
    pager_rows = []
    for line in lines:
        stripped = line.lstrip()
        if stripped and any(
                stripped.startswith(prefix) for prefix in _PICKER_SELECTION_PREFIXES):
            found = [token for token in tokens if token in stripped]
            if len(found) > 1:
                return None
            if len(found) == 1 and found[0] not in selected:
                selected.append(found[0])
        if not footer:
            continue
        match = _PICKER_PAGER_SUFFIX.search(line)
        if not match:
            continue
        position, total = int(match.group(1)), int(match.group(2))
        if not 1 <= position <= total:
            return None
        body = line[:match.start()]
        found = [token for token in tokens if token in body]
        if len(found) != 1:
            return None
        bar_prefixed = any(
            body.lstrip().startswith(bar) for bar in _PICKER_SELECTION_BARS)
        pager_rows.append((found[0], bar_prefixed))
    bar_selected = [token for token, bar_prefixed in pager_rows if bar_prefixed]
    if len(bar_selected) > 1:
        return None
    if bar_selected:
        pager_token = bar_selected[0]
    elif len(pager_rows) == 1:
        pager_token = pager_rows[0][0]
    else:
        pager_token = None
    if pager_token is not None:
        if len(selected) > 1 or (selected and selected[0] != pager_token):
            return None
        return pager_token
    if pager_rows:
        # Multiple paged rows with no unique bar-prefixed selection would
        # require guessing which row is selected.
        return None
    return selected[0] if len(selected) == 1 else None


def verify_queue_removal(tokens, selected_before, reopened):
    """Confirm one queued prompt was removed, using the reopened picker.

    A prompt disappearing only from a filtered view is not removal.  The
    reopened view must show exactly the retained prompt, and that removed
    prompt must be the row that was visibly selected before the removal key.
    Returns ``(removed, retained)`` or raises ``ValueError``.
    """
    tokens = tuple(tokens)
    reopened = tuple(reopened)
    if len(tokens) != 2:
        raise ValueError("expected exactly two queued prompts")
    if selected_before not in tokens:
        raise ValueError("picker selection was not verified before removal")
    if len(set(reopened)) != len(reopened):
        raise ValueError("reopened picker listed a queued prompt twice")
    if any(token not in tokens for token in reopened):
        raise ValueError("reopened picker listed an unknown queued prompt")
    remaining = tuple(token for token in tokens if token in set(reopened))
    if len(remaining) != len(tokens) - 1:
        raise ValueError(
            "reopened picker did not confirm exactly one queued prompt was removed")
    removed = next(token for token in tokens if token not in remaining)
    if removed != selected_before:
        raise ValueError(
            "removed queued prompt was not the selected picker row")
    return removed, remaining[0]


def _state_field_values(rows):
    if rows is None:
        return None
    values = {}

    def walk(value, path):
        if isinstance(value, dict):
            for field, child in value.items():
                name = str(field).lower()
                next_path = path + (name,)
                if isinstance(child, str) and name in _STATE_FIELDS:
                    normalized = _normalize_status(child)
                    if normalized and len(normalized) <= 80:
                        values[next_path] = normalized
                walk(child, next_path)
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                walk(child, path + (str(index),))

    for row_key, payload in rows:
        base = tuple(row_key) if isinstance(row_key, tuple) else (row_key,)
        walk(payload, base)
    return values


def status_diagnostics(before_rows, after_rows, limit=24):
    """Return redacted structured status-field diagnostics.

    Only short normalized values under structured state-field names are kept.
    Prompt/message text and arbitrary columns are never included so failed
    cancellation observations can be diagnosed without leaking task content.
    """
    before = _state_field_values(before_rows)
    after = _state_field_values(after_rows)

    def sample(values):
        return [
            {"path": [str(part) for part in path], "value": value}
            for path, value in sorted(values.items())[:limit]
        ]

    if before is None or after is None:
        available = before if before is not None else after
        return {
            "available": False,
            "before_readable": before is not None,
            "after_readable": after is not None,
            "fields": None if available is None else sample(available),
        }
    changed = []
    for path in sorted(set(before) | set(after)):
        old = before.get(path)
        new = after.get(path)
        if old != new:
            changed.append({
                "field": path[-1] if path else "",
                "path": [str(part) for part in path],
                "from": old,
                "to": new,
            })
    return {
        "available": True,
        "before_fields": len(before),
        "after_fields": len(after),
        "changed": changed[:limit],
        "before_sample": sample(before),
        "after_sample": sample(after),
    }


# Native abort controls tried in order with explicit key timing.  The rapid
# double Escape is distinct from individual Escape attempts spaced out by the
# observation window.  Sending a control is never treated as proof: each
# attempt still requires independently observed termination evidence before
# any resubmit.
INTERRUPT_KEY_SEQUENCES = (
    ("double-escape", (b"\x1b", b"\x1b"), 0.08),
    ("escape", (b"\x1b",), 0.0),
    ("escape-again", (b"\x1b",), 0.0),
)


class InterruptSequences:
    """Try bounded native abort controls and verify termination after each."""

    def __init__(self, sequences=INTERRUPT_KEY_SEQUENCES):
        normalized = []
        for sequence in sequences:
            if not isinstance(sequence, (tuple, list)):
                raise ValueError("interrupt sequences must be non-empty")
            if len(sequence) == 2:
                name, chunks = sequence
                gap = 0.0
            elif len(sequence) == 3:
                name, chunks, gap = sequence
            else:
                raise ValueError("interrupt sequences must be non-empty")
            chunks = tuple(chunks)
            if (not isinstance(name, str) or not name or not chunks
                    or not all(isinstance(chunk, bytes) and chunk
                               for chunk in chunks)):
                raise ValueError("interrupt sequences must be non-empty")
            gap = _finite(gap, "key gap")
            if gap < 0:
                raise ValueError("key gap must not be negative")
            normalized.append((name, chunks, gap))
        if not normalized:
            raise ValueError("interrupt sequences must be non-empty")
        self.sequences = tuple(normalized)
        self.attempts = []
        self.verified_control = None
        self.evidence = None

    def recover(self, send, observe, seconds):
        """Return the verified control name, or ``None`` if none terminated it.

        ``send(chunks, key_gap)`` delivers one control's key chunks with the
        configured inter-key gap. ``observe(seconds)`` waits for termination
        evidence and returns it (truthy) or ``None``. Failure is preserved as
        a list of unverified attempts for the caller.
        """
        for name, chunks, gap in self.sequences:
            send(chunks, gap)
            evidence = observe(seconds)
            verified = evidence is not None
            attempt = {
                "control": name,
                "key_chunks": len(chunks),
                "key_gap_seconds": gap,
                "observation_seconds": seconds,
                "verified": verified,
            }
            if isinstance(evidence, dict):
                attempt["stream_closed"] = bool(evidence.get("stream_closed"))
                attempt["status_transition"] = bool(
                    evidence.get("status_evidence"))
            self.attempts.append(attempt)
            if verified:
                self.verified_control = name
                self.evidence = evidence
                return name
        return None

    def summary(self):
        return {
            "attempts": [dict(attempt) for attempt in self.attempts],
            "verified_control": self.verified_control,
            "verified": self.verified_control is not None,
        }


class SteerFallback:
    """Verify correction delivery and drive the safe native-failure fallback.

    Native mid-run steering is accepted only when the caller observes the
    provider receiving a correction request; visible screen text is not proof.
    When native delivery is not observed, the only permitted fallback is to
    interrupt the active request first (verified by the caller), then resubmit
    the correction in the same conversation.  Delivery validation rejects
    duplicate task or correction requests and any session-count change.
    """

    def __init__(self):
        self.native_attempted = False
        self.native_delivered = None
        self.fallback_used = False
        self.interrupt_verified = False
        self.delivery_verified = False

    def observe_native(self, delivered):
        if self.native_attempted:
            raise RuntimeError("native correction observation already recorded")
        if not isinstance(delivered, bool):
            raise TypeError("delivered must be a bool")
        self.native_attempted = True
        self.native_delivered = delivered
        return delivered

    def begin_fallback(self):
        if not self.native_attempted:
            raise RuntimeError("attempt native correction before fallback")
        if self.native_delivered is not False:
            raise RuntimeError("native correction was delivered; fallback is not needed")
        if self.fallback_used:
            raise RuntimeError("fallback already started")
        self.fallback_used = True
        return "interrupt"

    def confirm_interrupt(self, aborted):
        if not self.fallback_used:
            raise RuntimeError("start fallback before confirming interruption")
        if aborted is not True:
            raise RuntimeError("active request was not interrupted; refusing to resubmit correction")
        self.interrupt_verified = True
        return True

    def verify_delivery(self, *, task_requests, correction_requests,
                        task_in_correction, sessions_before=None,
                        sessions_after=None):
        if not self.native_attempted:
            raise RuntimeError("native correction must be attempted first")
        if self.native_delivered is False:
            if not self.fallback_used:
                raise RuntimeError("native correction failed without fallback")
            if not self.interrupt_verified:
                raise RuntimeError("fallback correction requires verified interruption")
        if task_requests != 1:
            raise RuntimeError(f"expected one original task request, got {task_requests}")
        if correction_requests != 1:
            raise RuntimeError(f"expected one correction request, got {correction_requests}")
        if task_in_correction is not True:
            raise RuntimeError("correction request did not preserve the original task")
        if (sessions_before is not None and sessions_after is not None
                and sessions_before != sessions_after):
            raise RuntimeError(
                f"correction changed session count: {sessions_before} -> {sessions_after}")
        self.delivery_verified = True
        return True

    def summary(self):
        return {
            "native_steering_attempted": self.native_attempted,
            "native_steering_delivered": self.native_delivered,
            "native_failure_observed": self.native_delivered is False,
            "fallback_used": self.fallback_used,
            "fallback_interrupt_verified": self.interrupt_verified,
            "verifiable_delivery": self.delivery_verified,
        }


@dataclass
class FakeClock:
    """A caller-controlled clock for deterministic expiry and cancellation tests."""

    now: float = 0.0

    def __post_init__(self):
        self.now = _finite(self.now, "now")

    def advance(self, seconds):
        seconds = _finite(seconds, "seconds")
        if seconds < 0:
            raise ValueError("seconds must not be negative")
        self.now += seconds
        return self.now


@dataclass(frozen=True)
class Dispatch:
    """One due prompt selected by ``PromptScheduler.tick``."""

    job_id: int
    prompt: str
    scheduled_for: float
    fired_at: float
    run_number: int


@dataclass
class Job:
    id: int
    prompt: str
    due_at: float
    interval: float | None
    max_runs: int
    expires_at: float | None
    runs: int = 0
    state: str = "scheduled"


class PromptScheduler:
    """In-memory one-shot and bounded-recurrence pilot with expiry/cancellation."""

    def __init__(self, clock=None):
        self.clock = clock if clock is not None else FakeClock()
        if not hasattr(self.clock, "now"):
            raise TypeError("clock must expose a numeric 'now' attribute")
        self._jobs = {}
        self._next_id = 1

    def _prompt(self, prompt):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        return prompt

    def _expires(self, expires_at):
        if expires_at is None:
            return None
        expires_at = _finite(expires_at, "expires_at")
        if expires_at <= self.clock.now:
            raise ValueError("expires_at must be in the future")
        return expires_at

    def _add(self, prompt, due_at, interval, max_runs, expires_at):
        job = Job(
            id=self._next_id,
            prompt=prompt,
            due_at=due_at,
            interval=interval,
            max_runs=max_runs,
            expires_at=expires_at,
        )
        self._next_id += 1
        self._jobs[job.id] = job
        return replace(job)

    def schedule_once(self, prompt, at, *, expires_at=None):
        """Schedule one prompt at a chosen clock time, never earlier."""
        prompt = self._prompt(prompt)
        at = _finite(at, "at")
        if at < self.clock.now:
            raise ValueError("at must not be in the past")
        expires_at = self._expires(expires_at)
        return self._add(prompt, at, None, 1, expires_at)

    def schedule_recurrence(self, prompt, first_at, interval, max_runs, *,
                            expires_at=None):
        """Schedule a bounded recurrence, counting the first fire as a run."""
        prompt = self._prompt(prompt)
        first_at = _finite(first_at, "first_at")
        interval = _finite(interval, "interval")
        if first_at < self.clock.now:
            raise ValueError("first_at must not be in the past")
        if interval <= 0:
            raise ValueError("interval must be positive")
        if isinstance(max_runs, bool) or not isinstance(max_runs, int) or max_runs < 1:
            raise ValueError("max_runs must be a positive integer")
        expires_at = self._expires(expires_at)
        return self._add(prompt, first_at, interval, max_runs, expires_at)

    def cancel(self, job_id):
        """Cancel a scheduled job before it fires again; terminal and idempotent."""
        job = self._jobs.get(job_id)
        if job is None or job.state != "scheduled":
            return False
        job.state = "cancelled"
        return True

    def tick(self):
        """Return due dispatches in order and advance job state without side effects."""
        now = _finite(self.clock.now, "clock.now")
        due = []
        for job in self._jobs.values():
            if job.state != "scheduled":
                continue
            while job.state == "scheduled" and job.due_at <= now:
                if job.expires_at is not None and job.due_at >= job.expires_at:
                    job.state = "expired"
                    break
                job.runs += 1
                due.append(Dispatch(
                    job_id=job.id,
                    prompt=job.prompt,
                    scheduled_for=job.due_at,
                    fired_at=now,
                    run_number=job.runs,
                ))
                if job.interval is None or job.runs >= job.max_runs:
                    job.state = "completed"
                else:
                    job.due_at += job.interval
            if (job.state == "scheduled" and job.expires_at is not None
                    and now >= job.expires_at):
                job.state = "expired"
        due.sort(key=lambda item: (item.scheduled_for, item.job_id, item.run_number))
        return due

    def status(self, job_id):
        """Return a copy of one job, or ``None`` for an unknown id."""
        job = self._jobs.get(job_id)
        return None if job is None else replace(job)

    def snapshot(self):
        """Return job metadata without prompt text or execution side effects."""
        return [
            {
                "id": job.id,
                "state": job.state,
                "runs": job.runs,
                "remaining": max(0, job.max_runs - job.runs),
                "due_at": job.due_at,
                "interval": job.interval,
                "expires_at": job.expires_at,
            }
            for job in sorted(self._jobs.values(), key=lambda item: item.id)
        ]
