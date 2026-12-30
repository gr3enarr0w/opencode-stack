#!/usr/bin/env python3
"""Compact attention/navigation fallback for OpenCode sessions (#444).

This module is a local, read-only index for operator-facing attention items:
pending child approvals, failed tests, completed jobs and the fallback unread-tab
indicator used only when native unread tabs are not observed. It does not start
OpenCode, change profiles, or claim that a native TUI control exists. It turns
observed session/job/event records into compact indicators with session, parent
and worktree navigation targets, suppresses duplicate alerts across reconnect
replay, and redacts output previews before they are displayed or serialized.
"""
from __future__ import annotations

import argparse
from collections import OrderedDict
from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
import re
import sys

VERSION = 1
SCHEMA = "opencode-attention-v1"
REDACTED = "[redacted]"

KIND_PRIORITY = {
    "approval": 0,
    "failed_test": 1,
    "completed_job": 2,
    "unread_tab": 3,
}
KIND_STATUS = {
    "approval": "pending",
    "failed_test": "failed",
    "completed_job": "completed",
    "unread_tab": "unread",
}
KIND_LABELS = {
    "approval": "pending approval",
    "failed_test": "failed test",
    "completed_job": "completed job",
    "unread_tab": "unread tab",
}
# The three original item kinds are always present in report counts; unread_tab
# is counted only when observed so older opencode-attention-v1 consumers keep
# their existing count shape unless an unread fallback item is present.
_BASE_COUNTS = ("approval", "failed_test", "completed_job")
_KIND_ALIASES = {
    "approval": "approval",
    "approval_request": "approval",
    "pending_approval": "approval",
    "permission": "approval",
    "permission_request": "approval",
    "blocked_child": "approval",
    "blocked": "approval",
    "failed_test": "failed_test",
    "test_failed": "failed_test",
    "test_failure": "failed_test",
    "failed": "failed_test",
    "completed_job": "completed_job",
    "job_completed": "completed_job",
    "background_job_completed": "completed_job",
    "completed": "completed_job",
    "unread_tab": "unread_tab",
    "unread_tabs": "unread_tab",
    "unread": "unread_tab",
    "inactive_session": "unread_tab",
    "unread_session": "unread_tab",
    "session_unread": "unread_tab",
}
_CANCEL_ALIASES = {
    "cancel",
    "cancelled",
    "canceled",
    "cancellation",
    "dismiss",
    "dismissed",
    "ack",
    "acknowledged",
    "resolve",
    "resolved",
    "resolution",
}
_CANCEL_SUFFIXES = (
    "_cancelled",
    "_canceled",
    "_cancel",
    "_dismissed",
    "_dismiss",
    "_acknowledged",
    "_resolved",
    "_resolve",
    "_resolution",
)
_CANCEL_KIND_PREFIXES = (
    ("approval", "approval"),
    ("permission", "approval"),
    ("blocked_child", "approval"),
    ("failed_test", "failed_test"),
    ("test", "failed_test"),
    ("failed", "failed_test"),
    ("completed_job", "completed_job"),
    ("job", "completed_job"),
    ("unread_tab", "unread_tab"),
    ("unread", "unread_tab"),
    ("inactive_session", "unread_tab"),
)
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret|token|password|passwd)\b"
        r"\s*[:=]\s*['\"]?[^\s'\",;]+"
    ),
    re.compile(
        r"(?i)(?:--?|/)(?:api[_-]?key|secret|token|password|passwd)\s+\S+"
    ),
)


def _secret_values(secrets):
    if isinstance(secrets, bytes):
        secrets = secrets.decode("utf-8", "replace")
    if isinstance(secrets, str):
        secrets = (secrets,)
    return sorted(
        (value for value in (secrets or ()) if isinstance(value, str) and value),
        key=len, reverse=True)


def redact_preview(text, *, secrets=(), limit=240):
    """Return one bounded, single-line preview with credential-shaped values removed."""
    if text is None:
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    elif not isinstance(text, str):
        text = str(text)
    for secret in _secret_values(secrets):
        text = text.replace(secret, REDACTED)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = " ".join(text.split()).strip()
    if not text:
        return None
    if isinstance(limit, int) and limit > 0 and len(text) > limit:
        text = text[:max(1, limit - 3)].rstrip() + "..."
    return text


CHILD_WRAPPER_PREFIX = "You are a subagent spawned by another session.\n"


def child_wrapper_marker(text, expected=()):
    """Return an expected child marker from the exact native subagent wrapper."""
    if not isinstance(text, str) or not text.startswith(CHILD_WRAPPER_PREFIX):
        return None
    markers = {
        marker for marker in (expected or ())
        if isinstance(marker, str) and marker
    }
    if not markers:
        return None
    body = text[len(CHILD_WRAPPER_PREFIX):].strip()
    if not body:
        return None
    final_line = body.splitlines()[-1].strip()
    return final_line if final_line in markers else None


def normalize_child_wrappers(user_texts, expected=()):
    """Keep originals and append markers matched from exact native child wrappers."""
    originals = list(user_texts or ())
    normalized = list(originals)
    for text in originals:
        marker = child_wrapper_marker(text, expected)
        if marker is not None and marker not in normalized:
            normalized.append(marker)
    return normalized


def _first_text(record, *keys, limit=160, secrets=()):
    for key in keys:
        value = record.get(key)
        if isinstance(value, Mapping):
            value = value.get("path") or value.get("root") or value.get("name")
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        if isinstance(value, str) and value.strip():
            return redact_preview(value, secrets=secrets, limit=limit)
    return None


def _raw_text(record, *keys):
    for key in keys:
        value = record.get(key)
        if isinstance(value, Mapping):
            value = value.get("path") or value.get("root") or value.get("name")
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _normalize_kind(record):
    raw = record.get("kind") or record.get("type") or record.get("event")
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if key in ("job", "background_job", "background"):
        state = str(record.get("state") or record.get("status") or "").strip().lower()
        if state in ("completed", "complete", "done", "success", "succeeded"):
            return "completed_job"
        return None
    return _KIND_ALIASES.get(key)


def _cancel_target(record):
    """Return (kind, target id) when an event resolves or cancels an item."""
    raw = record.get("kind") or record.get("type") or record.get("event")
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if key not in _CANCEL_ALIASES and not key.endswith(_CANCEL_SUFFIXES):
        return None
    kind = None
    for prefix, mapped in _CANCEL_KIND_PREFIXES:
        if key.startswith(prefix):
            kind = mapped
            break
    if kind is None:
        explicit_kind = record.get("target_kind") or record.get("item_kind")
        if isinstance(explicit_kind, str):
            candidate = explicit_kind.strip().lower().replace("-", "_").replace(" ", "_")
            kind = _KIND_ALIASES.get(candidate)
    if kind is None:
        kind = "approval"
    target_id = _raw_text(
        record, "target_id", "resolved_id", "resolve_id", "resolves",
        "cancels", "item_id", "id", "event_id")
    return kind, target_id


def _worktree_name(worktree):
    if not worktree:
        return None
    cleaned = worktree.rstrip("/\\")
    return Path(cleaned).name if cleaned else worktree


def _item_id(kind, record):
    explicit = _raw_text(record, "id", "event_id", "dedupe_key")
    if explicit:
        # An explicit event id is the stable reconnect identity; replay may
        # refresh presentation fields or omit fields carried by the first event.
        parts = [kind, explicit]
    else:
        parts = [
            kind,
            "",
            _raw_text(record, "session", "session_id", "owner", "child_session",
                      "owner_session") or "",
            _raw_text(record, "parent_session", "parent_session_id", "parent",
                      "parent_id") or "",
            _raw_text(record, "worktree", "worktree_path", "workspace", "cwd",
                      "project") or "",
            _raw_text(record, "resource", "file", "path", "job", "job_id", "test",
                      "marker", "description", "label", "command") or "",
        ]
    digest = hashlib.sha256(
        json.dumps(parts, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return "att_" + digest


def _preview_value(record):
    for key in ("preview", "output", "output_preview", "snippet", "text",
                "message", "error"):
        value = record.get(key)
        if value is not None:
            return value
    return None


def _item_from_event(record, kind):
    secrets = record.get("redact", ())
    session = _first_text(record, "session", "session_id", "owner",
                          "child_session", "owner_session", limit=120,
                          secrets=secrets)
    parent = _first_text(record, "parent_session", "parent_session_id", "parent",
                         "parent_id", limit=120, secrets=secrets)
    worktree = _raw_text(record, "worktree", "worktree_path", "workspace", "cwd",
                         "project")
    if worktree is not None:
        worktree = redact_preview(worktree, secrets=secrets, limit=500)
    label = _first_text(record, "description", "label", "resource", "file", "path",
                        "job", "job_id", "test", "marker", "command", limit=120,
                        secrets=secrets)
    preview = redact_preview(
        _preview_value(record),
        secrets=secrets,
        limit=240,
    )
    return {
        "id": _item_id(kind, record),
        "kind": kind,
        "status": KIND_STATUS[kind],
        "label": label,
        "session": session,
        "parent_session": parent,
        "worktree": worktree,
        "worktree_name": _worktree_name(worktree),
        "target": {
            "session": session,
            "parent_session": parent,
            "worktree": worktree,
        },
        "preview": preview,
        "priority": KIND_PRIORITY[kind],
    }


def _copy_item(item):
    copied = dict(item)
    copied["target"] = dict(item.get("target") or {})
    return copied


class AttentionIndex:
    """Deduplicating local index of compact attention items."""

    def __init__(self, previous=None):
        self._items = OrderedDict()
        self.duplicates_suppressed = 0
        self.total_observed = 0
        self.invalid_events = 0
        if previous is not None:
            self._restore(previous)

    def _restore(self, previous):
        if isinstance(previous, Mapping):
            items = previous.get("items")
        else:
            items = previous
        if not isinstance(items, (list, tuple)):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            kind = item.get("kind")
            item_id = item.get("id")
            if kind not in KIND_PRIORITY or not isinstance(item_id, str) or not item_id:
                continue
            restored = _copy_item(item)
            restored.setdefault("status", KIND_STATUS[kind])
            restored.setdefault("priority", KIND_PRIORITY[kind])
            restored.setdefault("target", {
                "session": restored.get("session"),
                "parent_session": restored.get("parent_session"),
                "worktree": restored.get("worktree"),
            })
            if not isinstance(restored["target"], dict):
                restored["target"] = {}
            for key in ("label", "session", "parent_session", "worktree",
                        "worktree_name", "preview"):
                value = restored.get(key)
                if isinstance(value, str):
                    restored[key] = redact_preview(value, limit=500)
            for key in ("session", "parent_session", "worktree"):
                value = restored["target"].get(key)
                if isinstance(value, str):
                    restored["target"][key] = redact_preview(value, limit=500)
            self._items[item_id] = restored

    def observe(self, event):
        if not isinstance(event, Mapping):
            self.invalid_events += 1
            return None
        cancel = _cancel_target(event)
        if cancel is not None:
            self._apply_cancel(*cancel)
            return None
        kind = _normalize_kind(event)
        if kind is None:
            self.invalid_events += 1
            return None
        self.total_observed += 1
        item = _item_from_event(event, kind)
        if item["id"] in self._items:
            self.duplicates_suppressed += 1
            return None
        self._items[item["id"]] = item
        return _copy_item(item)

    def _apply_cancel(self, kind, target_id):
        if target_id:
            candidates = {target_id}
            for item_kind in KIND_PRIORITY:
                candidates.add(_item_id(item_kind, {
                    "id": target_id, "event_id": target_id,
                    "dedupe_key": target_id,
                }))
            for item_id in candidates:
                self._items.pop(item_id, None)
            return
        for item_id, item in list(self._items.items()):
            if item.get("kind") == kind:
                del self._items[item_id]

    def ingest(self, events):
        alerts = []
        for event in events or ():
            item = self.observe(event)
            if item is not None:
                alerts.append(item)
        return alerts

    def items(self):
        return [
            _copy_item(item)
            for item in sorted(
                self._items.values(),
                key=lambda row: (KIND_PRIORITY.get(row.get("kind"), 99),
                                 row.get("id") or ""),
            )
        ]

    def locate(self, *, kind=None, session=None, worktree=None):
        for item in self.items():
            if kind is not None and item.get("kind") != kind:
                continue
            if session is not None and session not in (
                    item.get("session"), item.get("parent_session")):
                continue
            if worktree is not None and item.get("worktree") != worktree:
                continue
            return item
        return None

    def snapshot(self, *, alerts=None):
        items = self.items()
        counts = {kind: 0 for kind in _BASE_COUNTS}
        for item in items:
            counts[item["kind"]] = counts.get(item["kind"], 0) + 1
        return {
            "schema": SCHEMA,
            "version": VERSION,
            "read_only": True,
            "items": items,
            "alerts": [_copy_item(item) for item in (alerts or ())],
            "counts": counts,
            "indicator": compact_indicator(items),
            "duplicates_suppressed": self.duplicates_suppressed,
            "total_observed": self.total_observed,
            "invalid_events": self.invalid_events,
        }


def compact_indicator(items):
    """Return one compact, redacted line naming attention counts and first target."""
    grouped = OrderedDict()
    for item in items:
        grouped.setdefault(item.get("kind"), []).append(item)
    parts = []
    for kind in _BASE_COUNTS + ("unread_tab",):
        rows = grouped.get(kind) or []
        if not rows:
            continue
        label = KIND_LABELS[kind]
        if len(rows) > 1:
            parts.append(f"{len(rows)} {label}s")
            continue
        first = rows[0]
        location = " @ ".join(
            value for value in (first.get("worktree_name"), first.get("session"))
            if value
        )
        parts.append(f"1 {label} ({location})" if location else f"1 {label}")
    return "attention: clear" if not parts else "attention: " + "; ".join(parts)


def build_report(events, *, previous=None):
    """Build a redacted attention report and suppress replayed alerts."""
    index = AttentionIndex(previous)
    alerts = index.ingest(events)
    return index.snapshot(alerts=alerts)


def _read_json(path):
    text = sys.stdin.read() if path in (None, "-") else Path(path).read_text()
    return json.loads(text)


def _events_from_payload(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, Mapping):
        if "events" in payload:
            events = payload["events"]
        elif "kind" in payload or "type" in payload or "event" in payload:
            events = [payload]
        else:
            events = []
        return events if isinstance(events, list) else None
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="?", default="-",
                        help="JSON events file, or - to read stdin")
    parser.add_argument("--previous",
                        help="prior attention report JSON to reconcile after reconnect")
    args = parser.parse_args(argv)
    try:
        events = _events_from_payload(_read_json(args.input))
        if events is None:
            raise ValueError("events must be a JSON array or an object with an events array")
        previous = _read_json(args.previous) if args.previous else None
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(f"attention: invalid input: {type(exc).__name__}", file=sys.stderr)
        return 2
    report = build_report(events, previous=previous)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
