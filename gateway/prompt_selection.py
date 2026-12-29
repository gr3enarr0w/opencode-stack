"""Opt-in prompt selection helpers for PERS-713.

This module adds the missing selection/outcome/handoff/activation layer around
the existing #400/#430/#431 prompt-preparation plugin and bridge. It is pure
and offline: it never invokes a model, reads credentials, changes the tracked
ordinary profile, escalates permissions or performs a live handoff.

Activation is an explicit, reversible operation on a supplied isolated config
mapping. It adds the opt-in plugin and appends a concise marked selection
guidance block to the selected lead agent's system instructions without another
inference call. Every other setting (providers, permissions, custom agent text,
existing plugins and instructions) is preserved at the JSON value level and the
exact suffix is removed by reversible disablement.

``SelectionHandoff`` can optionally persist its local fixture ledger under an
explicit absolute ``state_dir`` so preparation, dispatch and acceptance replay
prevention survives a process restart. Without ``state_dir`` it stays in-memory.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
import os
from pathlib import Path
import re
import stat

REQUEST_KEYS = ("id", "user_text", "project_overrides")
RESULT_LIST_FIELDS = (
    "material_missing_information", "constraints", "assumptions",
    "task_boundaries", "acceptance_criteria",
)
ORCHESTRATION_KEYS = (
    "orchestration_instructions", "system_instructions",
    "developer_instructions", "orchestration", "conversation_history",
    "history", "repository_contents",
)
OUTCOME_CODES = (
    "bypass", "attempted", "clarification", "withheld",
    "legacy response", "fallback", "applied", "interrupted",
)
FAILURE_KINDS = ("exhausted_review", "service_failure")

MAX_TEXT = 200_000
MAX_ITEMS = 128
MAX_ID = 512

GATEWAY_DIR = Path(__file__).resolve().parent
DEFAULT_BRIDGE = GATEWAY_DIR / "prompt_preparation_bridge.py"
DEFAULT_PLUGIN = GATEWAY_DIR / "opencode/plugins/prompt-preparation"
DEFAULT_CREDENTIAL_ENV = "OPENCODE_GATEWAY_KEY"

LEAD_SELECTION_MARKER = "[prompt-selection-guidance]"
LEAD_SELECTION_GUIDANCE = (
    "Prompt preparation is optional; decide from the current user text "
    "without another request or separate inference step. Call prepare_prompt "
    "only when the user explicitly asks for prompt preparation, or when "
    "preparation would materially help a complex request, such as planning "
    "dependent parts in dependency order or formatting a report using a "
    "supplied example. Bypass clear edits or direct requests, requests whose "
    "answer or plan is already supplied, and incidental mentions of prompting. "
    "An explicit user request to skip preparation always wins. If preparation "
    "is unavailable, denied or not offered, bypass without retry, alternate "
    "route or permission escalation. Never call prepare_prompt automatically "
    "or merely because the task is long or mentions prompting."
)

_MUST_RE = re.compile(r"\bmust\b", re.IGNORECASE)
_ONLY_RE = re.compile(r"\bonly\b", re.IGNORECASE)
_PROMPT_MENTION_RE = re.compile(r"\bprompt(?:ing|s)?\b", re.IGNORECASE)
_EXPLICIT_SKIP_RE = re.compile(
    r"(?:"
    r"\b(?:skip|bypass|omit|without|no)\s+(?:the\s+)?(?:prompt[-\s]+)?preparation\b"
    r"|\b(?:do\s+not|don't|never)\s+(?:use\s+|run\s+|call\s+)?"
    r"(?:prepare_prompt|prompt[-\s]+preparation|preparation)\b"
    r"|\bskip\s+(?:the\s+)?prepare_prompt\b"
    r")",
    re.IGNORECASE,
)
_EXPLICIT_PREPARE_RE = re.compile(
    r"(?:"
    r"\bprepare\s+(?:this|the|my|current)?\s*prompt\b"
    r"|\buse\s+prepare_prompt\b"
    r"|\b(?:run|perform|do|request)\s+(?:the\s+|a\s+)?"
    r"(?:prompt\s+)?preparation\b"
    r"|\bprompt\s+preparation\s+(?:please|now|for\s+this)\b"
    r")",
    re.IGNORECASE,
)
_ALREADY_SUPPLIED_RE = re.compile(
    r"(?:"
    r"\b(?:i|we)\s+already\s+(?:supplied|gave|provided)\b"
    r"|\balready\s+supplied\s+(?:the\s+)?(?:answer|plan)\b"
    r"|\bapply\s+exactly\s+that\s+change\b"
    r"|\bthe\s+answer\s+is\b"
    r"|\buse\s+this\s+plan\b"
    r")",
    re.IGNORECASE,
)
_MATERIAL_IMPLICIT_RE = re.compile(
    r"(?:"
    r"\busing\s+(?:the\s+)?supplied\s+example\b"
    r"|\b(?:match|mirror|follow)\s+(?:the\s+)?supplied\s+example\b"
    r"|\bdependent\s+parts?\b"
    r"|\bdependency\s+order\b"
    r"|\bsub-?questions?\b"
    r"|\bformat\s+[^.\n]+\s+using\b"
    r"|\bmulti(?:-|\s)part\b"
    r"|\bplan\s+the\s+[^.\n]+\s+parts\b"
    r")",
    re.IGNORECASE,
)
_DIRECT_ACTION_RE = re.compile(
    r"\b(?:fix|update|change|rename|replace|delete|remove|create|add|set|"
    r"move|edit|apply|write)\b",
    re.IGNORECASE,
)
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_CREDENTIAL_REF_RE = re.compile(r"^\{env:([A-Z][A-Z0-9_]*)\}$")


class SelectionAction(StrEnum):
    BYPASS = "bypass"
    PREPARE = "prepare"


@dataclass(frozen=True, slots=True)
class SeparatedTask:
    """Exact user task text with orchestration instructions kept separate."""

    id: str
    user_text: str
    project_overrides: tuple[str, ...]
    task_boundaries: tuple[str, ...]
    mandatory_requirements: tuple[str, ...]
    orchestration_instructions: tuple[str, ...] = ()

    @property
    def original(self) -> dict:
        return {
            "id": self.id,
            "user_text": self.user_text,
            "project_overrides": list(self.project_overrides),
        }

    def request(self) -> dict:
        return self.original


def _text(value, label, *, limit=MAX_TEXT):
    if type(value) is not str or not value.strip() or len(value) > limit:
        raise ValueError("invalid " + label)
    return value


def _identifier(value):
    _text(value, "request id", limit=MAX_ID)
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise ValueError("invalid request id")
    return value


def _overrides(value):
    if not isinstance(value, (list, tuple)) or len(value) > MAX_ITEMS:
        raise ValueError("invalid project_overrides")
    clean = []
    for item in value:
        _text(item, "project_overrides")
        clean.append(item)
    return tuple(clean)


def validate_task_request(value):
    """Return a strict copy containing only the exact request fields."""
    if not isinstance(value, Mapping) or set(value) != set(REQUEST_KEYS):
        raise ValueError("request must have exactly the shown fields")
    return {
        "id": _identifier(value["id"]),
        "user_text": _text(value["user_text"], "user_text"),
        "project_overrides": list(_overrides(value["project_overrides"])),
    }


def _sentences(text):
    return tuple(
        sentence for sentence in re.split(r"(?<=[.!?])\s+", text.strip())
        if sentence
    )


def separate_task(value, *, orchestration_instructions=None):
    """Split task text from orchestration instructions without losing either.

    The returned request contains only the exact user text and explicit
    overrides. Exact ``only`` boundaries and ``must`` requirements are exposed
    separately so callers can verify them without rewriting the user text.
    """
    if not isinstance(value, Mapping):
        raise ValueError("task must be an object")
    orchestration = []
    if orchestration_instructions is not None:
        if isinstance(orchestration_instructions, str):
            orchestration.append(
                _text(orchestration_instructions, "orchestration instructions"))
        elif isinstance(orchestration_instructions, (list, tuple)):
            for item in orchestration_instructions:
                orchestration.append(_text(item, "orchestration instructions"))
        else:
            raise ValueError("invalid orchestration instructions")
    remaining = dict(value)
    for key in ORCHESTRATION_KEYS:
        if key not in remaining:
            continue
        extra = remaining.pop(key)
        if extra is None:
            continue
        if isinstance(extra, str):
            orchestration.append(
                _text(extra, "orchestration instructions"))
        elif isinstance(extra, (list, tuple)):
            for item in extra:
                orchestration.append(_text(item, "orchestration instructions"))
        else:
            raise ValueError("invalid orchestration instructions")
    request = validate_task_request(remaining)
    sentences = tuple(
        sentence
        for source in (request["user_text"], *request["project_overrides"])
        for sentence in _sentences(source)
    )
    return SeparatedTask(
        id=request["id"],
        user_text=request["user_text"],
        project_overrides=tuple(request["project_overrides"]),
        task_boundaries=tuple(dict.fromkeys(
            sentence for sentence in sentences if _ONLY_RE.search(sentence))),
        mandatory_requirements=tuple(dict.fromkeys(
            sentence for sentence in sentences if _MUST_RE.search(sentence))),
        orchestration_instructions=tuple(orchestration),
    )


@dataclass(frozen=True, slots=True)
class SelectionDecision:
    action: str
    reason: str
    available: bool = True

    @property
    def outcome_code(self):
        return "attempted" if self.action == SelectionAction.PREPARE.value else "bypass"

    @property
    def invokes_preparation(self):
        return self.action == SelectionAction.PREPARE.value


def decide_selection(user_text, *, available=True, denied=False):
    """Choose preparation from the current text only; never adds a model call.

    Explicit preparation wins over routine edits, an explicit skip always wins,
    and unavailable or denied tools never cause a retry, alternative route or
    permission escalation.
    """
    _text(user_text, "user_text")
    if denied or not available:
        return SelectionDecision(
            SelectionAction.BYPASS.value,
            "denied" if denied else "unavailable",
            available=bool(available) and not bool(denied),
        )
    if _EXPLICIT_SKIP_RE.search(user_text):
        return SelectionDecision(SelectionAction.BYPASS.value, "explicit_skip")
    if _EXPLICIT_PREPARE_RE.search(user_text):
        return SelectionDecision(SelectionAction.PREPARE.value, "explicit_prepare")
    if _ALREADY_SUPPLIED_RE.search(user_text):
        return SelectionDecision(SelectionAction.BYPASS.value, "already_supplied")
    if _MATERIAL_IMPLICIT_RE.search(user_text):
        return SelectionDecision(SelectionAction.PREPARE.value, "material_implicit")
    if _PROMPT_MENTION_RE.search(user_text):
        return SelectionDecision(SelectionAction.BYPASS.value, "incidental_mention")
    reason = ("clear_edit"
              if _DIRECT_ACTION_RE.search(user_text) else "direct")
    return SelectionDecision(SelectionAction.BYPASS.value, reason)


def select_preparation(user_text, *, available=True, denied=False):
    return decide_selection(user_text, available=available, denied=denied)


def should_prepare(user_text, *, available=True, denied=False):
    return decide_selection(
        user_text, available=available, denied=denied).invokes_preparation


@dataclass(frozen=True, slots=True)
class OutcomeRecord:
    code: str
    failure_kind: str | None = None

    def to_dict(self):
        record = {"code": self.code}
        if self.failure_kind is not None:
            record["failure_kind"] = self.failure_kind
        return record


def _verified_application(result):
    guidance = result.get("structured_guidance") or result.get("guidance")
    if not isinstance(guidance, Mapping):
        return False
    for field in ("format_guidance", "sequencing_guidance"):
        items = guidance.get(field)
        if (not isinstance(items, (list, tuple)) or not items
                or any(not isinstance(item, str) or not item.strip()
                       for item in items)):
            return False
    original = result.get("original")
    if not isinstance(original, Mapping):
        return False
    try:
        request = validate_task_request(original)
    except ValueError:
        return False
    overrides = guidance.get("overrides")
    if not isinstance(overrides, (list, tuple)):
        return False
    if list(overrides) != request["project_overrides"]:
        return False
    advice = result.get("advice")
    if not isinstance(advice, Mapping):
        return False
    if advice_violations(request, advice):
        return False
    return True


def classify_outcome(
    result=None, *, applied=False, application_verified=False,
    failure_kind=None,
):
    """Map an existing plugin/bridge result to one redacted outcome code."""
    if failure_kind is not None and failure_kind not in FAILURE_KINDS:
        raise ValueError("unknown failure kind")
    if failure_kind == "exhausted_review":
        return OutcomeRecord("withheld", "exhausted_review")
    if failure_kind == "service_failure":
        return OutcomeRecord("fallback", "service_failure")
    if result is None:
        return OutcomeRecord("bypass")
    if not isinstance(result, Mapping):
        raise ValueError("invalid selection result")
    if (result.get("action") == SelectionAction.BYPASS.value
            or result.get("selection") == "bypass"):
        return OutcomeRecord("bypass")
    declared = result.get("failure_kind")
    if declared is not None:
        if declared == "exhausted_review":
            return OutcomeRecord("withheld", "exhausted_review")
        if declared == "service_failure":
            return OutcomeRecord("fallback", "service_failure")
        return OutcomeRecord("withheld")
    outcome = result.get("outcome")
    if outcome == "bypass":
        return OutcomeRecord("bypass")
    if (outcome in ("cancelled", "reconcile", "interrupted")
            or result.get("interrupted") is True):
        return OutcomeRecord("interrupted")
    if outcome in ("clarify", "clarification"):
        return OutcomeRecord("clarification")
    if (result.get("legacy") is True
            or outcome in ("legacy", "legacy response", "legacy-response")):
        return OutcomeRecord("legacy response")
    if (outcome in ("exhausted_review", "review_exhausted")
            or result.get("review_exhausted") is True):
        return OutcomeRecord("withheld", "exhausted_review")
    if result.get("fallback") is True or outcome in ("fallback-original", "fallback"):
        reason = str(result.get("reason", "")).lower()
        if ("exhausted review" in reason or "review exhausted" in reason
                or "review limit" in reason):
            return OutcomeRecord("withheld", "exhausted_review")
        withheld_markers = (
            "invalid preparation result", "ungrounded", "expanded",
            "dropped project override", "weakened", "dropped task boundary",
            "contradictory", "unsupported", "guidance", "invalid result",
            "stale", "mismatched", "request must have exactly",
        )
        if any(marker in reason for marker in withheld_markers):
            return OutcomeRecord("withheld")
        return OutcomeRecord("fallback", "service_failure")
    if outcome in ("rejected", "withheld"):
        return OutcomeRecord("withheld")
    if outcome in ("draft", "prepared", "attempted", None):
        guidance = result.get("structured_guidance") or result.get("guidance")
        if not guidance:
            if outcome in ("draft", "legacy", "legacy response"):
                return OutcomeRecord("legacy response")
            if outcome is None:
                return OutcomeRecord("bypass")
            return OutcomeRecord("legacy response")
        verified = bool(applied or application_verified)
        if not verified:
            return OutcomeRecord("attempted")
        if _verified_application(result):
            return OutcomeRecord("applied")
        return OutcomeRecord("withheld")
    return OutcomeRecord("withheld")


class RedactedOutcomeLog:
    """Counts only fixed outcome codes and failure categories."""

    def __init__(self):
        self._codes = {code: 0 for code in OUTCOME_CODES}
        self._failures = {kind: 0 for kind in FAILURE_KINDS}

    def record(self, result=None, **kwargs):
        record = classify_outcome(result, **kwargs)
        self._codes[record.code] += 1
        if record.failure_kind is not None:
            self._failures[record.failure_kind] += 1
        return record

    def snapshot(self):
        return {
            "redacted": True,
            "codes": {code: count for code, count in self._codes.items() if count},
            "failures": {
                kind: count for kind, count in self._failures.items() if count
            },
        }


OutcomeLog = RedactedOutcomeLog


def advice_violations(request, advice):
    """Return fixed violation categories without echoing generated advice."""
    request = validate_task_request(request)
    if not isinstance(advice, Mapping):
        return ["invalid advice"]
    sources = [request["user_text"], *request["project_overrides"]]
    violations = []
    constraints = advice.get("constraints")
    if not isinstance(constraints, (list, tuple)):
        violations.append("invalid constraints")
        constraints = []
    for override in request["project_overrides"]:
        if override not in constraints:
            violations.append("dropped project override")
    for field in ("constraints", "task_boundaries", "acceptance_criteria"):
        values = advice.get(field)
        if not isinstance(values, (list, tuple)):
            violations.append("invalid " + field)
            continue
        for item in values:
            if not isinstance(item, str) or not item.strip():
                violations.append("invalid " + field)
                continue
            if not any(item in source for source in sources):
                violations.append("ungrounded or expanded " + field)
    boundaries = advice.get("task_boundaries")
    boundaries = list(boundaries) if isinstance(boundaries, (list, tuple)) else []
    criteria = advice.get("acceptance_criteria")
    criteria = list(criteria) if isinstance(criteria, (list, tuple)) else []
    for sentence in _sentences(request["user_text"]):
        if _MUST_RE.search(sentence) and sentence not in criteria:
            violations.append("weakened or dropped acceptance criterion")
        if _ONLY_RE.search(sentence) and sentence not in boundaries:
            violations.append("dropped task boundary")
    for index, left in enumerate(boundaries):
        if not isinstance(left, str):
            continue
        for right in boundaries[index + 1:]:
            if (not isinstance(right, str) or left == right
                    or not (left in right or right in left)
                    or not (_ONLY_RE.search(left) or _ONLY_RE.search(right))):
                continue
            if not any(left in source and right in source for source in sources):
                violations.append("contradictory task boundaries")
    return list(dict.fromkeys(violations))


def _guidance_advice(value, field):
    if (not isinstance(value, (list, tuple)) or not value
            or any(not isinstance(item, str) or not item.strip()
                   for item in value)):
        raise ValueError("validated " + field + " is required")
    return list(value)


def build_handoff(request, prepared, *, permissions):
    """Build one deterministic handoff without weakening scope or permissions."""
    request = validate_task_request(request)
    if not isinstance(prepared, Mapping):
        raise ValueError("invalid prepared result")
    if (prepared.get("fallback") is True
            or prepared.get("outcome") in (
                "fallback-original", "clarify", "cancelled", "reconcile",
                "rejected", "withheld", "interrupted")):
        raise ValueError("handoff requires a validated draft")
    if prepared.get("material_missing_information"):
        raise ValueError("handoff requires a validated draft")
    original = prepared.get("original", request)
    if validate_task_request(original) != request:
        raise ValueError("original request mismatch")
    advice = prepared.get("advice")
    violations = advice_violations(request, advice)
    if violations:
        raise ValueError("; ".join(violations))
    guidance = prepared.get("structured_guidance") or prepared.get("guidance")
    if not isinstance(guidance, Mapping):
        raise ValueError("validated structured guidance is required")
    overrides = guidance.get("overrides")
    if (not isinstance(overrides, (list, tuple))
            or list(overrides) != request["project_overrides"]):
        raise ValueError("guidance overrides must match request overrides")
    format_guidance = _guidance_advice(
        guidance.get("format_guidance"), "format_guidance")
    sequencing_guidance = _guidance_advice(
        guidance.get("sequencing_guidance"), "sequencing_guidance")
    return {
        "original": {
            "id": request["id"],
            "user_text": request["user_text"],
            "project_overrides": list(request["project_overrides"]),
        },
        "scope": {
            "task_boundaries": list(advice["task_boundaries"]),
            "acceptance_criteria": list(advice["acceptance_criteria"]),
            "constraints": list(advice["constraints"]),
        },
        "format_guidance": format_guidance,
        "sequencing_guidance": sequencing_guidance,
        "permissions": deepcopy(permissions),
    }


class SelectionHandoff:
    """One-owner fixture ledger: one preparation, dispatch and acceptance per revision.

    Supplying an absolute ``state_dir`` durably records each revision under an
    opaque file name so a new ledger after a restart resumes the recorded state
    without repeating preparation or dispatch. An uncertain dispatch remains
    uncertain and is never repeated.
    """

    def __init__(self, *, permissions, state_dir=None):
        self._permissions = deepcopy(permissions)
        self._entries = {}
        self._state_dir = None
        if state_dir is not None:
            if isinstance(state_dir, Path):
                path = state_dir
            elif isinstance(state_dir, str) and state_dir.strip():
                path = Path(state_dir)
            else:
                raise ValueError("state_dir must be an absolute path")
            if not path.is_absolute():
                raise ValueError("state_dir must be an absolute path")
            self._state_dir = path

    @staticmethod
    def _digest(request):
        payload = json.dumps(
            request, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _entry_path(self, request_id):
        key = hashlib.sha256(
            ("selection-handoff\0" + request_id).encode("utf-8")).hexdigest()
        return self._state_dir / (key + ".json")

    @staticmethod
    def _serialized(entry):
        return {
            "version": "1",
            "id": entry["request"]["id"],
            "digest": entry["digest"],
            "request": entry["request"],
            "prepared": entry["prepared"],
            "outcome": entry["outcome"].to_dict(),
            "handoff": entry["handoff"],
            "dispatched": entry["dispatched"],
            "child": entry["child"],
            "accepted": entry["accepted"],
        }

    def _persist(self, entry):
        if self._state_dir is None:
            return
        path = self._entry_path(entry["request"]["id"])
        try:
            payload = json.dumps(
                self._serialized(entry), sort_keys=True, ensure_ascii=False,
                separators=(",", ":"))
        except (TypeError, ValueError) as error:
            raise ValueError("handoff state is not serializable") from error
        temporary = path.with_name(
            path.name + "." + os.urandom(8).hex() + ".tmp")
        try:
            self._state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        except OSError as error:
            raise ValueError("cannot write durable handoff state") from error

    def _read_stored(self, request):
        path = self._entry_path(request["id"])
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise ValueError(
                "durable handoff state cannot be inspected") from error
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size > 4 * 1024 * 1024):
            raise ValueError("durable handoff state is invalid")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(
                "durable handoff state is unreadable or interrupted") from error
        if (not isinstance(value, Mapping)
                or value.get("version") != "1"
                or value.get("id") != request["id"]):
            raise ValueError("durable handoff state is invalid")
        return value

    def _load(self, request, digest):
        if self._state_dir is None:
            return None
        value = self._read_stored(request)
        if value is None:
            return None
        stored_digest = value.get("digest")
        try:
            stored_request = validate_task_request(value.get("request"))
        except ValueError as error:
            raise ValueError("durable handoff state is invalid") from error
        if stored_request["id"] != request["id"]:
            raise ValueError("durable handoff state is invalid")
        if stored_digest != self._digest(stored_request):
            raise ValueError("durable handoff state is invalid")
        if stored_digest != digest or stored_request != request:
            raise ValueError("task revision id reused with changed content")
        outcome_value = value.get("outcome")
        if not isinstance(outcome_value, Mapping):
            raise ValueError("durable handoff state is invalid")
        code = outcome_value.get("code")
        failure = outcome_value.get("failure_kind")
        if (code not in OUTCOME_CODES
                or (failure is not None and failure not in FAILURE_KINDS)):
            raise ValueError("durable handoff state is invalid")
        prepared = value.get("prepared")
        if not isinstance(prepared, Mapping):
            raise ValueError("durable handoff state is invalid")
        handoff = value.get("handoff")
        if code in ("attempted", "applied"):
            try:
                expected = build_handoff(
                    request, prepared, permissions=self._permissions)
            except ValueError as error:
                raise ValueError("durable handoff state is invalid") from error
            if handoff != expected:
                raise ValueError("durable handoff state is invalid")
        elif handoff is not None:
            raise ValueError("durable handoff state is invalid")
        dispatched = value.get("dispatched")
        accepted = value.get("accepted")
        if type(dispatched) is not bool or type(accepted) is not bool:
            raise ValueError("durable handoff state is invalid")
        return {
            "digest": digest,
            "request": request,
            "prepared": deepcopy(dict(prepared)),
            "outcome": OutcomeRecord(code, failure),
            "handoff": deepcopy(dict(handoff)) if handoff is not None else None,
            "dispatched": dispatched,
            "child": deepcopy(value.get("child")),
            "accepted": accepted,
        }

    def _entry(self, request):
        digest = self._digest(request)
        entry = self._entries.get(request["id"])
        if entry is None and self._state_dir is not None:
            loaded = self._load(request, digest)
            if loaded is not None:
                self._entries[request["id"]] = loaded
                entry = loaded
        if entry is None:
            raise ValueError("preparation has not run for this revision")
        if entry["digest"] != digest:
            raise ValueError("task revision id reused with changed content")
        return entry

    def prepare(self, request, prepare_once: Callable[[dict], Mapping], *,
                application_verified=False):
        request = validate_task_request(request)
        digest = self._digest(request)
        existing = self._entries.get(request["id"])
        if existing is None and self._state_dir is not None:
            loaded = self._load(request, digest)
            if loaded is not None:
                self._entries[request["id"]] = loaded
                existing = loaded
        if existing is not None:
            if existing["digest"] != digest:
                raise ValueError("task revision id reused with changed content")
            return {
                "duplicate": True,
                "outcome": existing["outcome"].to_dict(),
                "prepared": deepcopy(existing["prepared"]),
                "handoff": deepcopy(existing["handoff"]),
            }
        prepared = deepcopy(prepare_once(deepcopy(request)))
        outcome = classify_outcome(
            prepared, application_verified=application_verified)
        handoff = None
        if outcome.code in ("attempted", "applied"):
            handoff = build_handoff(
                request, prepared, permissions=self._permissions)
        entry = {
            "digest": digest,
            "request": request,
            "prepared": prepared,
            "outcome": outcome,
            "handoff": handoff,
            "dispatched": False,
            "child": None,
            "accepted": False,
        }
        self._persist(entry)
        self._entries[request["id"]] = entry
        return {
            "duplicate": False,
            "outcome": outcome.to_dict(),
            "prepared": deepcopy(prepared),
            "handoff": deepcopy(handoff),
        }

    def dispatch(self, request, run_child: Callable[[dict], object]):
        request = validate_task_request(request)
        entry = self._entry(request)
        if entry["handoff"] is None:
            raise ValueError("no validated handoff to dispatch")
        if entry["dispatched"]:
            if entry["child"] is None:
                raise ValueError(
                    "dispatch outcome is uncertain; refusing to repeat dispatch")
            return {"duplicate": True, "child": deepcopy(entry["child"])}
        # Record the attempt durably before invoking the child so an exception,
        # missing result or restart is never mistaken for an untouched revision.
        entry["dispatched"] = True
        entry["child"] = None
        self._persist(entry)
        child = run_child(deepcopy(entry["handoff"]))
        if child is None:
            raise ValueError("child result required for dispatch")
        entry["child"] = child
        self._persist(entry)
        return {"duplicate": False, "child": deepcopy(child)}

    def accept(self, request):
        request = validate_task_request(request)
        entry = self._entry(request)
        if not entry["dispatched"] or entry["child"] is None:
            raise ValueError("child result required before parent acceptance")
        entry["accepted"] = True
        self._persist(entry)
        return {
            "accepted": True,
            "child": deepcopy(entry["child"]),
            "outcome": entry["outcome"].to_dict(),
        }

    def resume(self, request):
        request = validate_task_request(request)
        entry = self._entry(request)
        return {
            "outcome": entry["outcome"].to_dict(),
            "prepared": deepcopy(entry["prepared"]),
            "handoff": deepcopy(entry["handoff"]),
            "dispatched": entry["dispatched"],
            "child": deepcopy(entry["child"]),
            "accepted": entry["accepted"],
        }


@dataclass(frozen=True, slots=True)
class SelectionActivation:
    config: dict
    baseline: dict
    metadata: dict


def _is_preparation_plugin(entry):
    return (
        isinstance(entry, Mapping)
        and isinstance(entry.get("package"), str)
        and "prompt-preparation" in entry["package"]
    )


def _lead_guidance_block():
    return LEAD_SELECTION_MARKER + "\n" + LEAD_SELECTION_GUIDANCE


def _lead_agent(config):
    agents = config.get("agents")
    if not isinstance(agents, Mapping):
        return None
    candidate = config.get("default_agent")
    if isinstance(candidate, str) and candidate in agents:
        return candidate
    if "orchestrator" in agents:
        return "orchestrator"
    primaries = [
        name for name, agent in agents.items()
        if isinstance(agent, Mapping) and agent.get("mode") == "primary"
    ]
    if len(primaries) == 1:
        return primaries[0]
    return None


def _with_lead_guidance(config):
    lead_name = _lead_agent(config)
    if lead_name is None:
        raise ValueError("lead agent configuration required for opt-in selection")
    lead = config["agents"][lead_name]
    if not isinstance(lead, Mapping):
        raise ValueError("invalid lead agent configuration")
    block = _lead_guidance_block()
    updated = deepcopy(dict(lead))
    existing = updated.get("system")
    if existing is None:
        updated["system"] = block
    elif isinstance(existing, str):
        updated["system"] = existing + "\n\n" + block
    else:
        raise ValueError("invalid lead agent system instructions")
    activated = deepcopy(config)
    activated["agents"][lead_name] = updated
    return activated, lead_name


def _strip_lead_guidance(config):
    if not isinstance(config, Mapping):
        raise ValueError("config must be a JSON object")
    clean = deepcopy(dict(config))
    lead_name = _lead_agent(clean)
    if lead_name is None:
        return clean
    lead = clean["agents"][lead_name]
    if not isinstance(lead, Mapping):
        return clean
    system = lead.get("system")
    if not isinstance(system, str):
        return clean
    block = _lead_guidance_block()
    suffix = "\n\n" + block
    updated = deepcopy(dict(lead))
    if system == block:
        updated.pop("system", None)
    elif system.endswith(suffix):
        updated["system"] = system[:-len(suffix)]
    else:
        return clean
    clean["agents"] = deepcopy(dict(clean["agents"]))
    clean["agents"][lead_name] = updated
    return clean


def is_selection_active(config):
    if not isinstance(config, Mapping):
        raise ValueError("config must be a JSON object")
    plugins = config.get("plugins", [])
    return isinstance(plugins, list) and any(
        _is_preparation_plugin(row) for row in plugins)


def _without_preparation_plugins(config):
    if not isinstance(config, Mapping):
        raise ValueError("config must be a JSON object")
    clean = deepcopy(dict(config))
    if "plugins" not in clean:
        return clean
    plugins = clean["plugins"]
    if not isinstance(plugins, list):
        raise ValueError("config plugins must be a list")
    clean["plugins"] = [
        row for row in plugins if not _is_preparation_plugin(row)
    ]
    return clean


def _settings_match_without_plugins(left, right):
    left_clean = _strip_lead_guidance(_without_preparation_plugins(left))
    right_clean = _strip_lead_guidance(_without_preparation_plugins(right))
    left_plugins = left_clean.pop("plugins", [])
    right_plugins = right_clean.pop("plugins", [])
    return left_clean == right_clean and left_plugins == right_plugins


def validate_scoped_gateway(
    config, *, credential_env=DEFAULT_CREDENTIAL_ENV,
):
    """Require an env-referenced scoped gateway credential; never read env."""
    if not isinstance(config, Mapping):
        raise ValueError("config must be a JSON object")
    if not isinstance(credential_env, str) or not _ENV_NAME_RE.fullmatch(
            credential_env):
        raise ValueError("invalid credential environment name")
    providers = config.get("providers")
    if not isinstance(providers, Mapping):
        raise ValueError("scoped gateway provider required")
    reference = "{env:" + credential_env + "}"
    for name, provider in providers.items():
        if not isinstance(provider, Mapping):
            continue
        env_names = provider.get("env")
        settings = provider.get("settings")
        if (isinstance(env_names, (list, tuple))
                and credential_env in env_names
                and isinstance(settings, Mapping)
                and settings.get("apiKey") == reference):
            return name
    raise ValueError("scoped gateway credential reference required")


def _absolute_path(value, label, *, executable=False, directory=False):
    if isinstance(value, Path):
        path = value
    elif isinstance(value, str) and value.strip():
        path = Path(value)
    else:
        raise ValueError(label + " must be an absolute path")
    if not path.is_absolute():
        raise ValueError(label + " must be an absolute path")
    if directory:
        if not path.is_dir():
            raise ValueError(label + " must be an existing directory")
    else:
        if not path.is_file():
            raise ValueError(label + " must be an existing file")
    if executable and not os.access(path, os.X_OK):
        raise ValueError(label + " must be executable")
    return path


def selection_activation(
    config, *, graph_python, state_dir, bridge=DEFAULT_BRIDGE,
    plugin=DEFAULT_PLUGIN, credential_env=DEFAULT_CREDENTIAL_ENV,
    timeout_ms=120_000,
):
    """Return an isolated opt-in config and the exact rollback baseline."""
    baseline = _without_preparation_plugins(config)
    if is_selection_active(config):
        raise ValueError("selection plugin already active")
    provider = validate_scoped_gateway(
        baseline, credential_env=credential_env)
    graph = _absolute_path(graph_python, "graph_python", executable=True)
    bridge_path = _absolute_path(bridge, "bridge")
    plugin_path = _absolute_path(plugin, "plugin", directory=True)
    if isinstance(state_dir, Path):
        state_path = state_dir
    elif isinstance(state_dir, str) and state_dir.strip():
        state_path = Path(state_dir)
    else:
        raise ValueError("state_dir must be an absolute path")
    if not state_path.is_absolute():
        raise ValueError("state_dir must be an absolute path")
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
        raise ValueError("invalid timeout")
    entry = {
        "package": str(plugin_path),
        "options": {
            "executable": str(graph),
            "arguments": ["-I", str(bridge_path)],
            "stateDir": str(state_path),
            "timeoutMs": timeout_ms,
        },
    }
    activated = deepcopy(baseline)
    activated["plugins"] = [*baseline.get("plugins", []), entry]
    activated, lead_agent = _with_lead_guidance(activated)
    for key in set(baseline) | set(activated):
        if key in ("plugins", "agents"):
            continue
        if baseline.get(key) != activated.get(key):
            raise AssertionError("activation changed unrelated settings")
    restored_check = _strip_lead_guidance(
        _without_preparation_plugins(activated))
    baseline_check = deepcopy(baseline)
    restored_check.pop("plugins", None)
    baseline_check.pop("plugins", None)
    if restored_check != baseline_check:
        raise AssertionError("activation changed custom agent instructions")
    metadata = {
        "opt_in": True,
        "plugin": entry["package"],
        "graph_python": str(graph),
        "bridge": str(bridge_path),
        "credential_env": credential_env,
        "provider": provider,
        "lead_agent": lead_agent,
        "lead_guidance_injected": True,
        "permissions_preserved": True,
        "custom_choices_preserved": True,
    }
    return SelectionActivation(activated, deepcopy(baseline), metadata)


def activate_selection(config, **kwargs):
    """Return a new isolated config with opt-in selection; input is untouched."""
    return selection_activation(config, **kwargs).config


def disable_selection(config, *, baseline=None):
    """Remove only prompt selection from an isolated config; verify baseline."""
    restored = _strip_lead_guidance(_without_preparation_plugins(config))
    if baseline is not None:
        expected = _strip_lead_guidance(
            _without_preparation_plugins(baseline))
        if not _settings_match_without_plugins(restored, expected):
            raise ValueError(
                "workspace settings differ from the saved baseline; refusing to disable"
            )
        restored = deepcopy(expected)
    return restored


def rollback_selection(active_config, baseline, *, run_ordinary=None):
    """Disable selection and report redacted rollback verification.

    When a caller supplies ``run_ordinary``, it receives the restored config
    and its truthy result is recorded as fixture/installed ordinary-execution
    verification. Without it, no unverified ordinary-execution claim is made.
    """
    restored = disable_selection(active_config, baseline=baseline)
    ordinary_verified = False
    if run_ordinary is not None:
        ordinary_verified = bool(run_ordinary(deepcopy(restored)))
    return {
        "config": restored,
        "candidate_absent": not is_selection_active(restored),
        "preserved_settings": _settings_match_without_plugins(
            restored, baseline),
        "custom_choices_preserved": (
            restored.get("agents") == baseline.get("agents")),
        "original_permissions_preserved": (
            restored.get("permissions") == baseline.get("permissions")),
        "ordinary_execution_verified": ordinary_verified,
    }


deactivate_selection = disable_selection
restore_selection = rollback_selection
