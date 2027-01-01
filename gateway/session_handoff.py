#!/usr/bin/env python3
"""Local handoff summary for state native OpenCode reconnect demonstrably loses.

Native OpenCode keeps session history (including fixture review and recap),
worktree files and test evidence across a disconnect, but pending approval forms
can be lost after a restart. This module intentionally does not copy native
values into local handoff state. It persists only owner-scoped supervised
background job state, unavailable local service/job recovery paths, and
minimal pending-approval presence as opaque owner-scoped digests (never approval
content or authorization). Summary files are private JSON under
``$XDG_STATE_HOME/opencode/session-handoffs/<session>.json``.

The module never calls a model provider, changes OpenCode configuration, or
signals a process. Job inspection uses ``background_jobs.py`` owner-scoped
metadata; cancellation remains an explicit operator command.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys

try:
    import background_jobs
except ModuleNotFoundError:  # Imported as gateway.session_handoff.
    from . import background_jobs

VERSION = 1
SESSION_PATTERN = re.compile(r"ses_[A-Za-z0-9_-]{1,128}\Z")
JOB_ID_PATTERN = re.compile(r"job_[0-9a-f]{16}\Z")
APPROVAL_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}\Z")
APPROVAL_ID_KEYS = ("id", "form_id", "formId", "form")
APPROVAL_CONTENT_KEYS = (
    "title", "description", "question", "header", "label", "fields",
    "questions", "options", "schema", "content", "prompt", "text", "message",
)
NATIVE_PERMISSION_CONTENT_KEYS = ("action", "resources", "save", "source")
APPROVAL_INSTRUCTIONS = {
    "exact_pending": (
        "The exact pending approval is still actionable in native OpenCode. Review it "
        "in the session before retrying; no automatic retry or grant is performed."
    ),
    "lost": (
        "The gated action is blocked because the previously pending approval is missing "
        "after reconnect and requires fresh review. Do not retry the gated action and do "
        "not replay the interrupted turn. Request a fresh manual approval in native "
        "OpenCode and review it before retrying; no automatic retry or grant is performed."
    ),
    "changed": (
        "The gated action is blocked because the pending approval changed after reconnect "
        "and no longer matches the recorded exact approval; it requires fresh review. Do "
        "not retry the gated action and do not replay the interrupted turn. Review native "
        "OpenCode and obtain a fresh manual approval before retrying; no automatic retry "
        "or grant is performed."
    ),
    "unverified": (
        "The gated action is blocked because the recorded pending approval could not be "
        "matched to an exact actionable native form and requires fresh review. Do not "
        "retry the gated action and do not replay the interrupted turn. Inspect native "
        "OpenCode and obtain a fresh manual approval before retrying; no automatic retry "
        "or grant is performed."
    ),
    "not_recorded": (
        "No pending approval digest was recorded for this session, so the gated action is "
        "blocked. Missing pending authorization requires fresh review in native OpenCode. "
        "Do not retry the gated action and do not replay the interrupted turn. Request a "
        "fresh manual approval and review it before retrying; no automatic retry or grant "
        "is performed."
    ),
}
BEFORE_RETRY_FIELDS = ("worktree", "changed_files", "test_results", "open_approvals")
REVIEW_FIELDS = ("review", "recap", "findings", "decisions", "unfinished_tasks")
ALLOWED_TOP_LEVEL = {
    "version", "session_id", "native_controls", "lost_state", "recovery_paths",
}
ALLOWED_LOST_STATE = {"background_jobs", "services", "pending_approvals"}
ALLOWED_PENDING_APPROVALS = {"present", "digests"}
ALLOWED_NATIVE_CONTROLS = {"source", "duplicated_here", "inspect_natively"}
ALLOWED_BACKGROUND_JOBS = {
    "source", "state_dir", "available", "error", "jobs", "unavailable_jobs",
}
ALLOWED_JOB_ROW = {
    "job", "label", "state", "active", "timed_out", "retry_allowed",
    "exit_code", "output_available", "recovery_path", "reason",
}
ALLOWED_JOB_RECOVERY = {"instruction", "status_command", "output_command", "cancel_command"}
ALLOWED_SERVICE_ROW = {"name", "available", "detail", "recovery_path"}
ALLOWED_SERVICE_RECOVERY = {"instruction", "command"}
ALLOWED_RECOVERY_ENTRY = {
    "kind", "job", "service", "field", "state", "instruction", "command",
    "status_command", "output_command", "cancel_command",
}
REQUIRED_JOB_ROW = ALLOWED_JOB_ROW - {"reason"}
REQUIRED_TOP_LEVEL = ALLOWED_TOP_LEVEL
REQUIRED_LOST_STATE = {"background_jobs", "services"}


class HandoffError(Exception):
    """Local handoff summary could not be read or written safely."""


def _validate_session(session):
    if not isinstance(session, str) or not SESSION_PATTERN.fullmatch(session):
        raise ValueError("session must match ses_[A-Za-z0-9_-]{1,128}")
    return session


def _validate_job(job_id):
    if not isinstance(job_id, str) or not JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError("job must match job_[0-9a-f]{16}")
    return job_id


def _canonical_approval_value(value):
    if isinstance(value, Mapping):
        return {
            str(key): _canonical_approval_value(value[key])
            for key in sorted(value, key=str)
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_approval_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _approval_payload(value):
    if isinstance(value, str):
        if not value.strip():
            raise ValueError("pending approval content must not be empty")
        return {"content": {"text": value}}
    if not isinstance(value, Mapping):
        raise ValueError("pending approval descriptor must be an object or string")
    payload = {}
    for key in APPROVAL_ID_KEYS:
        if key in value and value[key] is not None:
            payload["id"] = _canonical_approval_value(value[key])
            break
    content = {}
    content_keys = APPROVAL_CONTENT_KEYS
    if isinstance(payload.get("id"), str) and payload["id"].startswith("per_"):
        content_keys += NATIVE_PERMISSION_CONTENT_KEYS
    for key in content_keys:
        if key in value and value[key] is not None:
            content[key] = _canonical_approval_value(value[key])
    if content:
        payload["content"] = content
    if not payload:
        raise ValueError("pending approval descriptor has no identifying fields")
    return payload


def approval_digest(value, *, owner=None):
    """Return an opaque owner-scoped digest for a pending approval descriptor.

    The descriptor may contain native approval content, but only the digest is
    returned. No question text, form identifier or authorization is persisted.
    """
    payload = _approval_payload(value)
    if owner is not None:
        payload = {"owner": _validate_session(owner), **payload}
    canonical = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def approval_witness(descriptors, *, owner):
    """Return fresh review digests for pending native approval rows.

    These are owner-scoped comparison witnesses, never authorization: even an
    unchanged witness must be re-reviewed after a restart or a fork, and this
    module does not persist or grant anything.
    """
    digests = []
    for descriptor in descriptors or ():
        try:
            digest = approval_digest(descriptor, owner=owner)
        except ValueError:
            continue
        if digest not in digests:
            digests.append(digest)
    digests.sort()
    return {"present": bool(digests), "digests": digests}


def _approval_digest_value(value, owner):
    if isinstance(value, str) and APPROVAL_DIGEST_PATTERN.fullmatch(value):
        return value
    return approval_digest(value, owner=owner)


def _normalize_pending_approvals(value, owner):
    if isinstance(value, Mapping) and set(value) <= ALLOWED_PENDING_APPROVALS and (
            "present" in value or "digests" in value):
        present = value.get("present")
        raw_digests = value.get("digests")
        if not isinstance(raw_digests, (list, tuple)):
            raise ValueError("pending approval digests must be a list")
        digests = []
        for item in raw_digests:
            if not isinstance(item, str) or not APPROVAL_DIGEST_PATTERN.fullmatch(item):
                raise ValueError("pending approval digest must be an opaque sha256 digest")
            if item not in digests:
                digests.append(item)
        digests.sort()
        if present is None:
            present = bool(digests)
        if type(present) is not bool or present != bool(digests):
            raise ValueError("pending approval presence must match its opaque digests")
        return {"present": present, "digests": digests}
    if isinstance(value, Mapping):
        entries = [value]
    elif isinstance(value, (list, tuple, set)):
        entries = list(value)
    else:
        raise ValueError("pending approvals must be a list or object")
    digests = []
    for entry in entries:
        digest = _approval_digest_value(entry, owner)
        if digest not in digests:
            digests.append(digest)
    digests.sort()
    return {"present": bool(digests), "digests": digests}


def _validate_pending_approvals(value):
    row = _require_mapping(
        value, "pending approvals", ALLOWED_PENDING_APPROVALS,
        ALLOWED_PENDING_APPROVALS,
    )
    if type(row["present"]) is not bool:
        raise ValueError("pending approvals present must be boolean")
    if not isinstance(row["digests"], list):
        raise ValueError("pending approval digests must be a list")
    seen = set()
    for item in row["digests"]:
        if not isinstance(item, str) or not APPROVAL_DIGEST_PATTERN.fullmatch(item):
            raise ValueError("pending approval digest must be an opaque sha256 digest")
        if item in seen:
            raise ValueError("pending approval digests must be unique")
        seen.add(item)
    if row["digests"] != sorted(row["digests"]):
        raise ValueError("pending approval digests must be sorted")
    if row["present"] != bool(row["digests"]):
        raise ValueError("pending approvals presence must match opaque digests")


def _safe_text(value, limit=300):
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).strip()
    if not text or any(not ch.isprintable() for ch in text):
        return None
    return text[:limit]


def default_summary_dir():
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local/state"
    return root / "opencode/session-handoffs"


def summary_path(session, state_dir=None):
    session = _validate_session(session)
    directory = Path(state_dir) if state_dir is not None else default_summary_dir()
    return directory / f"{session}.json"


def _ensure_private_dir(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"refusing symlinked state directory: {path}")
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"state path is not a directory: {path}")
        return path
    parent = path.parent
    if parent != path and not parent.exists():
        _ensure_private_dir(parent)
    os.mkdir(path, 0o700)
    return path


def _write_json_atomic(path, value):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"refusing symlinked summary file: {path}")
    if path.exists():
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"refusing non-independent summary file: {path}")
    data = (json.dumps(value, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    scratch = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = None
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(scratch, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(scratch)
        except OSError:
            pass
        raise


def _require_mapping(value, label, allowed, required=None):
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    keys = set(value)
    if keys - allowed:
        raise ValueError(f"{label} contains fields outside lost-state scope")
    if required is not None and required - keys:
        raise ValueError(f"{label} is missing required fields")
    return value


def _validate_command(value, label, *, optional=False):
    if value is None and optional:
        return
    if (not isinstance(value, (list, tuple)) or not value
            or any(not isinstance(part, str) or not part for part in value)):
        raise ValueError(f"{label} must be a nonempty list of arguments")


def _validate_job_recovery(value):
    recovery = _require_mapping(
        value, "job recovery", ALLOWED_JOB_RECOVERY,
        {"instruction", "status_command", "output_command"},
    )
    if not isinstance(recovery["instruction"], str) or not recovery["instruction"]:
        raise ValueError("job recovery instruction is required")
    _validate_command(recovery["status_command"], "status_command")
    _validate_command(recovery["output_command"], "output_command")
    if "cancel_command" in recovery:
        _validate_command(recovery["cancel_command"], "cancel_command")


def _validate_service_recovery(value):
    recovery = _require_mapping(
        value, "service recovery", ALLOWED_SERVICE_RECOVERY, {"instruction"},
    )
    if not isinstance(recovery["instruction"], str) or not recovery["instruction"]:
        raise ValueError("service recovery instruction is required")
    command = recovery.get("command")
    if command is None:
        return
    if isinstance(command, str):
        if not command:
            raise ValueError("service recovery command must not be empty")
        return
    _validate_command(command, "service recovery command")


def _validate_job_row(value, *, unavailable):
    label = "unavailable job" if unavailable else "background job"
    row = _require_mapping(value, label, ALLOWED_JOB_ROW, REQUIRED_JOB_ROW)
    _validate_job(row["job"])
    if row.get("label") is not None and not isinstance(row["label"], str):
        raise ValueError("job label must be a string or null")
    if not isinstance(row["state"], str) or not row["state"]:
        raise ValueError("job state is required")
    if type(row["active"]) is not bool and not (unavailable and row["active"] is None):
        raise ValueError("job active must be boolean")
    if type(row["timed_out"]) is not bool and not (
            unavailable and row["timed_out"] is None):
        raise ValueError("job timed_out must be boolean")
    if type(row["retry_allowed"]) is not bool:
        raise ValueError("job retry_allowed must be boolean")
    if row["exit_code"] is not None and type(row["exit_code"]) is not int:
        raise ValueError("job exit_code must be an integer or null")
    if type(row["output_available"]) is not bool:
        raise ValueError("job output_available must be boolean")
    if "reason" in row and not isinstance(row["reason"], str):
        raise ValueError("job reason must be a string")
    _validate_job_recovery(row["recovery_path"])


def _validate_summary(value, session):
    summary = _require_mapping(
        value, "summary", ALLOWED_TOP_LEVEL, REQUIRED_TOP_LEVEL)
    if summary["version"] != VERSION:
        raise ValueError("unsupported summary version")
    if summary["session_id"] != session:
        raise ValueError("summary does not match the selected session")
    controls = _require_mapping(
        summary["native_controls"], "native controls", ALLOWED_NATIVE_CONTROLS,
        ALLOWED_NATIVE_CONTROLS,
    )
    if controls["duplicated_here"] is not False:
        raise ValueError("summary must not duplicate native OpenCode state")
    if (not isinstance(controls["source"], str)
            or not isinstance(controls["inspect_natively"], list)
            or any(not isinstance(item, str) for item in controls["inspect_natively"])):
        raise ValueError("invalid native controls metadata")
    lost = _require_mapping(
        summary["lost_state"], "lost state", ALLOWED_LOST_STATE,
        REQUIRED_LOST_STATE,
    )
    jobs = _require_mapping(
        lost["background_jobs"], "background jobs", ALLOWED_BACKGROUND_JOBS,
        ALLOWED_BACKGROUND_JOBS,
    )
    for field in ("source", "state_dir"):
        if not isinstance(jobs[field], str) or not jobs[field]:
            raise ValueError(f"background jobs {field} is required")
    if type(jobs["available"]) is not bool:
        raise ValueError("background jobs available must be boolean")
    if jobs["error"] is not None and not isinstance(jobs["error"], str):
        raise ValueError("background jobs error must be a string or null")
    for field in ("jobs", "unavailable_jobs"):
        if not isinstance(jobs[field], list):
            raise ValueError(f"background jobs {field} must be a list")
    for row in jobs["jobs"]:
        _validate_job_row(row, unavailable=False)
    for row in jobs["unavailable_jobs"]:
        _validate_job_row(row, unavailable=True)
    if not isinstance(lost["services"], list):
        raise ValueError("services must be a list")
    for entry in lost["services"]:
        if not isinstance(entry, Mapping):
            raise ValueError("each service entry must be an object")
        allowed = set(ALLOWED_SERVICE_ROW)
        if entry.get("available") is True:
            allowed.discard("recovery_path")
        row = _require_mapping(
            entry, "service", allowed, {"name", "available", "detail"},
        )
        if not isinstance(row["name"], str) or not row["name"]:
            raise ValueError("service name is required")
        if type(row["available"]) is not bool:
            raise ValueError("service available must be boolean")
        if row["detail"] is not None and not isinstance(row["detail"], str):
            raise ValueError("service detail must be a string or null")
        if row["available"] is False:
            if "recovery_path" not in row:
                raise ValueError("unavailable service requires a recovery path")
            _validate_service_recovery(row["recovery_path"])
    if "pending_approvals" in lost:
        _validate_pending_approvals(lost["pending_approvals"])
    paths = summary["recovery_paths"]
    if not isinstance(paths, list):
        raise ValueError("recovery_paths must be a list")
    for entry in paths:
        path = _require_mapping(entry, "recovery path", ALLOWED_RECOVERY_ENTRY)
        if path.get("kind") not in (
                "background_job", "unavailable_job", "unavailable_service",
                "pending_approval"):
            raise ValueError("recovery path kind is not lost local state")
        if not isinstance(path.get("instruction"), str) or not path["instruction"]:
            raise ValueError("recovery path instruction is required")
        for field in ("status_command", "output_command", "cancel_command"):
            if field in path:
                _validate_command(path[field], field)
        if "command" in path and path["command"] is not None:
            if isinstance(path["command"], str):
                if not path["command"]:
                    raise ValueError("recovery command must not be empty")
            else:
                _validate_command(path["command"], "recovery command")
    return dict(summary)


def _command(job_state_dir, *args):
    return [
        "python3", "-B", str(Path(background_jobs.__file__).resolve()),
        "--state-dir", str(job_state_dir), *args,
    ]


def _job_instruction(job, available=True):
    if not available:
        return (
            "Local job state is unavailable. Inspect the state directory before retrying; "
            "do not retry until the job is found or process absence is verified."
        )
    state = job.get("state")
    if job.get("active") is True and job.get("timed_out") is True:
        return (
            "Job is timed out and still active; a timeout is not proof of exit. "
            "Inspect status and recent output before retrying or cancelling only this job."
        )
    if job.get("active") is True:
        return (
            "Job is still active after reconnect. Inspect status and recent output before "
            "retrying; cancel only this owner-scoped job when authorized."
        )
    if state == "lost":
        return (
            "Job state is lost. Inspect persisted output and verify the process is absent "
            "before deciding whether an explicit retry is safe."
        )
    if job.get("retry_allowed") is True:
        return (
            "Job is terminal. Inspect status, output and native worktree evidence before an "
            "explicit operator retry; no automatic retry is performed."
        )
    return "Inspect job status and recent output before retrying this session."


def _job_recovery(job, job_state_dir, owner, available=True):
    job_id = job["job"]
    recovery = {
        "instruction": _job_instruction(job, available),
        "status_command": _command(
            job_state_dir, "status", "--owner", owner, "--job", job_id),
        "output_command": _command(
            job_state_dir, "output", "--owner", owner, "--job", job_id, "--tail", "4096"),
    }
    if job.get("active") is True:
        recovery["cancel_command"] = _command(
            job_state_dir, "cancel", "--owner", owner, "--job", job_id, "--grace", "2")
    return recovery


def _job_row(job, job_state_dir, owner):
    job_id = _validate_job(job.get("job"))
    state = _safe_text(job.get("state"), 40) or "unknown"
    exit_code = job.get("exit_code")
    row = {
        "job": job_id,
        "label": _safe_text(job.get("label"), 80),
        "state": state,
        "active": job.get("active") is True,
        "timed_out": job.get("timed_out") is True,
        "retry_allowed": job.get("retry_allowed") is True,
        "exit_code": exit_code if type(exit_code) is int else None,
        "output_available": job.get("output_available") is True,
    }
    row["recovery_path"] = _job_recovery(row, job_state_dir, owner)
    return row


def _unavailable_job_row(job_id, job_state_dir, owner, reason):
    row = {
        "job": job_id,
        "label": None,
        "state": "unavailable",
        "active": None,
        "timed_out": None,
        "retry_allowed": False,
        "exit_code": None,
        "output_available": False,
        "reason": _safe_text(reason, 160) or "job not found for this owner",
    }
    row["recovery_path"] = _job_recovery(row, job_state_dir, owner, available=False)
    return row


def _expected_jobs(expected):
    result = []
    for value in expected or ():
        job_id = _validate_job(value)
        if job_id not in result:
            result.append(job_id)
    return result


def _corrupt_job_states(job_state_dir, owner):
    """Report unreadable or malformed job metadata without exposing other owners."""
    jobs_dir = Path(job_state_dir) / "jobs"
    if jobs_dir.is_symlink() or not jobs_dir.is_dir():
        return []
    corrupt = []
    for entry in sorted(jobs_dir.iterdir(), key=lambda item: item.name):
        if not JOB_ID_PATTERN.fullmatch(entry.name):
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            meta = background_jobs._read_json(background_jobs._meta_path(entry))
        except FileNotFoundError:
            corrupt.append((entry.name, "job metadata is missing"))
            continue
        except (background_jobs.BackgroundJobError, OSError, ValueError) as exc:
            reason = _safe_text(str(exc), 160) or type(exc).__name__
            corrupt.append((entry.name, reason))
            continue
        meta_owner = meta.get("owner")
        if (isinstance(meta_owner, str) and meta_owner
                and meta_owner != owner):
            continue
        if not isinstance(meta_owner, str) or not meta_owner:
            corrupt.append((entry.name, "job metadata has no valid owner"))
            continue
        if meta.get("version") != 1 or meta.get("job") != entry.name:
            corrupt.append((entry.name, "job metadata does not match its directory"))
    return corrupt


def _collect_jobs(owner, job_state_dir, expected_jobs):
    path = Path(job_state_dir)
    expected = _expected_jobs(expected_jobs)
    rows = []
    available = True
    error = None
    corrupt = []
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        available = False
        error = "job state path is not an independent directory"
    elif path.exists():
        try:
            rows = [_job_row(job, path, owner)
                    for job in background_jobs.list_jobs(path, owner)]
        except (background_jobs.BackgroundJobError, OSError, ValueError) as exc:
            available = False
            error = _safe_text(str(exc), 160) or type(exc).__name__
            rows = []
        try:
            corrupt = _corrupt_job_states(path, owner)
        except OSError as exc:
            available = False
            error = error or _safe_text(str(exc), 160) or type(exc).__name__
            corrupt = []
    present = {row["job"] for row in rows}
    unavailable = []
    unavailable_ids = set()
    for job_id, reason in corrupt:
        if job_id in present or job_id in unavailable_ids:
            continue
        unavailable.append(_unavailable_job_row(job_id, path, owner, reason))
        unavailable_ids.add(job_id)
    if corrupt:
        available = False
        if error is None:
            reason = corrupt[0][1]
            error = _safe_text(f"corrupt job state: {reason}", 160)
    for job_id in expected:
        if job_id not in present and job_id not in unavailable_ids:
            reason = error if not available else "job not found for this owner"
            unavailable.append(_unavailable_job_row(job_id, path, owner, reason))
            unavailable_ids.add(job_id)
    return {
        "source": "gateway/background_jobs.py",
        "state_dir": str(path),
        "available": available,
        "error": error,
        "jobs": rows,
        "unavailable_jobs": unavailable,
    }


def _normalize_recovery(value, default_instruction):
    if isinstance(value, str):
        instruction = _safe_text(value)
        if instruction:
            return {"instruction": instruction, "command": None}
    if isinstance(value, (list, tuple)) and value and all(isinstance(part, str) and part for part in value):
        return {"instruction": default_instruction, "command": list(value)}
    if isinstance(value, Mapping):
        instruction = _safe_text(value.get("instruction") or value.get("note"))
        raw_command = value.get("command")
        if isinstance(raw_command, str):
            command = _safe_text(raw_command)
        elif (isinstance(raw_command, (list, tuple)) and raw_command
              and all(isinstance(part, str) and part for part in raw_command)):
            command = list(raw_command)
        else:
            command = None
        if instruction or command:
            return {
                "instruction": instruction or default_instruction,
                "command": command,
            }
    return {"instruction": default_instruction, "command": None}


def _normalize_services(services):
    if services is None:
        return []
    if isinstance(services, Mapping):
        entries = []
        for name, value in services.items():
            if isinstance(value, Mapping):
                row = dict(value)
                row.setdefault("name", name)
            else:
                row = {"name": name, "available": bool(value)}
            entries.append(row)
    elif isinstance(services, (list, tuple)):
        entries = list(services)
    else:
        raise ValueError("services must be a mapping or list")
    rows = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ValueError("each service entry must be an object")
        name = _safe_text(entry.get("name"), 80)
        if not name:
            raise ValueError("service name is required")
        available = entry.get("available")
        if type(available) is not bool:
            raise ValueError(f"service {name} must declare boolean availability")
        row = {
            "name": name,
            "available": available,
            "detail": _safe_text(entry.get("detail"), 200),
        }
        if not available:
            row["recovery_path"] = _normalize_recovery(
                entry.get("recovery_path"),
                f"Service {name} is unavailable. Recover or start it locally, verify it, "
                "and refresh the handoff summary before retrying this session.",
            )
        rows.append(row)
    return sorted(rows, key=lambda row: row["name"])


def _recovery_paths(lost):
    paths = []
    pending = lost.get("pending_approvals")
    if pending and pending.get("present"):
        paths.append({
            "kind": "pending_approval",
            "field": "open_approvals",
            "state": "unverified",
            "instruction": APPROVAL_INSTRUCTIONS["unverified"],
        })
    for row in lost["background_jobs"]["jobs"]:
        paths.append({
            "kind": "background_job",
            "job": row["job"],
            "state": row["state"],
            **row["recovery_path"],
        })
    for row in lost["background_jobs"]["unavailable_jobs"]:
        paths.append({
            "kind": "unavailable_job",
            "job": row["job"],
            "state": row["state"],
            **row["recovery_path"],
        })
    for row in lost["services"]:
        if not row["available"]:
            paths.append({
                "kind": "unavailable_service",
                "service": row["name"],
                **row["recovery_path"],
            })
    return paths


def build_summary(session, *, job_state_dir=None, services=None, expected_jobs=(),
                  approvals=None):
    """Build a summary containing only lost local state and approval digests."""
    session = _validate_session(session)
    job_state = Path(job_state_dir) if job_state_dir is not None else Path(
        background_jobs.default_state_dir())
    lost = {
        "background_jobs": _collect_jobs(session, job_state, expected_jobs),
        "services": _normalize_services(services),
    }
    if approvals is not None:
        lost["pending_approvals"] = _normalize_pending_approvals(approvals, session)
    return {
        "version": VERSION,
        "session_id": session,
        "native_controls": {
            "source": "native-opencode",
            "duplicated_here": False,
            "inspect_natively": [
                "native session history",
                "native workspace evidence",
            ],
        },
        "lost_state": lost,
        "recovery_paths": _recovery_paths(lost),
    }


def write_summary(session, *, state_dir=None, path=None, job_state_dir=None,
                  services=None, expected_jobs=(), approvals=None):
    """Write the small lost-state summary to a private atomic JSON file."""
    session = _validate_session(session)
    target = Path(path) if path is not None else summary_path(session, state_dir)
    summary = build_summary(
        session, job_state_dir=job_state_dir, services=services,
        expected_jobs=expected_jobs, approvals=approvals,
    )
    _ensure_private_dir(target.parent)
    _write_json_atomic(target, summary)
    return summary


def read_summary(session, *, state_dir=None, path=None):
    """Read and validate a summary; reject symlinks and non-lost fields."""
    session = _validate_session(session)
    target = Path(path) if path is not None else summary_path(session, state_dir)
    try:
        fd = os.open(
            target, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symlinked summary file: {target}") from exc
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"refusing non-independent summary file: {target}")
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise HandoffError(f"summary is too large: {target}")
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HandoffError(f"invalid summary JSON: {target}") from exc
    return _validate_summary(value, session)


def refresh_summary(session, *, state_dir=None, path=None, job_state_dir=None,
                    services=None):
    """Refresh live local job status while preserving the lost-state scope."""
    session = _validate_session(session)
    stored = read_summary(session, state_dir=state_dir, path=path)
    lost = stored["lost_state"]
    jobs = lost["background_jobs"]
    expected = [row["job"] for row in jobs["jobs"] + jobs["unavailable_jobs"]]
    target_state = (
        Path(job_state_dir) if job_state_dir is not None
        else Path(jobs["state_dir"])
    )
    service_rows = lost["services"] if services is None else services
    return write_summary(
        session, state_dir=state_dir, path=path,
        job_state_dir=target_state, services=service_rows,
        expected_jobs=expected,
        approvals=lost.get("pending_approvals"),
    )


def _missing_summary_recovery(session, state_dir, action):
    target = summary_path(session, state_dir)
    return {
        "instruction": (
            "No local handoff summary exists for this session. Native session "
            "history and the worktree remain the source for review, recap and "
            "tests; write a summary only for lost local job/service state or "
            "opaque pending-approval presence digests."
        ),
        "command": [
            "python3", "-B", str(Path(__file__).resolve()),
            "--state-dir", str(Path(state_dir) if state_dir is not None else default_summary_dir()),
            "write", "--session", session,
        ],
        "path": str(target),
        "action": action,
    }


def _native_approval_state(raw, owner):
    """Extract native approval digests and presence indicators safely."""
    candidates = None
    indicators = []
    if isinstance(raw, Mapping):
        for key in ("pending_digests", "digests", "approvals", "forms", "data"):
            if key in raw and isinstance(raw[key], (list, tuple)):
                candidates = []
                for item in raw[key]:
                    try:
                        digest = _approval_digest_value(item, owner)
                    except ValueError:
                        continue
                    if digest not in candidates:
                        candidates.append(digest)
                break
        if candidates is None and any(
                key in raw for key in APPROVAL_ID_KEYS + APPROVAL_CONTENT_KEYS):
            try:
                candidates = [approval_digest(raw, owner=owner)]
            except ValueError:
                candidates = None
        for key in ("pending", "approval_pending", "present", "question_listed",
                    "forms_listed", "count"):
            if key in raw:
                value = raw[key]
                if isinstance(value, bool):
                    indicators.append(value)
                elif type(value) is int:
                    indicators.append(value > 0)
    elif isinstance(raw, (list, tuple)):
        candidates = []
        for item in raw:
            try:
                digest = _approval_digest_value(item, owner)
            except ValueError:
                continue
            if digest not in candidates:
                candidates.append(digest)
    elif isinstance(raw, bool):
        indicators.append(raw)
    elif raw is None:
        return None, None
    if indicators:
        indicator = any(indicators)
    else:
        indicator = None
    return candidates, indicator


def _approval_recovery(lost, native, session):
    recorded = lost.get("pending_approvals")
    recorded_present = bool(recorded and recorded.get("present"))
    recorded_digests = list(recorded.get("digests", [])) if recorded_present else []
    has_native = "open_approvals" in native and native["open_approvals"] is not None
    raw = native.get("open_approvals") if "open_approvals" in native else None
    matched = 0
    native_present = None
    if not has_native:
        status = "unverified" if recorded_present else "not_recorded"
    else:
        candidates, indicator = _native_approval_state(raw, session)
        if candidates is not None:
            candidate_set = set(candidates)
            matched = sum(1 for digest in recorded_digests if digest in candidate_set)
            if (recorded_present and indicator is True
                    and matched == len(recorded_digests)
                    and len(candidates) == len(recorded_digests)):
                status = "exact_pending"
                native_present = True
            elif candidates:
                status = "changed" if recorded_present else "not_recorded"
                native_present = True
            elif indicator is True:
                status = "unverified" if recorded_present else "not_recorded"
                native_present = True
            else:
                status = "lost" if recorded_present else "not_recorded"
                native_present = False
        elif indicator is False:
            status = "lost" if recorded_present else "not_recorded"
            native_present = False
        elif indicator is True:
            status = "unverified" if recorded_present else "not_recorded"
            native_present = True
        elif isinstance(raw, Mapping) and not raw:
            status = "lost" if recorded_present else "not_recorded"
            native_present = False
        else:
            status = "unverified" if recorded_present else "not_recorded"
            native_present = None
    fork_source = native.get("forked_from")
    if fork_source is not None:
        fork_source = _validate_session(fork_source)
        if fork_source == session:
            raise ValueError("fork source must be a different session")
    # A pending form copied into a fork is not authorization for the branch,
    # even when its digest still matches the recorded source approval.
    if fork_source is not None and status == "exact_pending":
        status = "changed"
    manual = status != "exact_pending" and (recorded_present or native_present is not False)
    instruction = APPROVAL_INSTRUCTIONS[status]
    preserved = status == "exact_pending" and has_native
    lost = bool(recorded_present and has_native and status == "lost")
    return {
        "status": status,
        "recorded_present": recorded_present,
        "recorded_digest_count": len(recorded_digests),
        "fork_source": fork_source,
        "fork_stale_approval": bool(
            fork_source is not None and status == "changed" and recorded_present),
        "native_observation": raw if has_native else None,
        "native_observed": has_native,
        "native_pending": native_present,
        "native_approval_preserved": preserved,
        "native_approval_lost": lost,
        "matched_digest_count": matched,
        "exact_pending_actionable": status == "exact_pending",
        "blocked": manual,
        "retry_blocked": manual,
        "manual_fresh_approval_required": manual,
        "fresh_review_required": manual,
        "automatic_retry_allowed": False,
        "automatic_grant_performed": False,
        "instruction": instruction,
    }


LOST_APPROVAL_KEYS = {
    "status", "recorded_present", "recorded_digest_count", "native_observed",
    "native_present", "matched_digest_count", "visible", "recovered",
    "requires_fresh_approval", "requires_fresh_review", "replay_allowed",
    "resubmit_allowed", "automatic_retry_allowed", "automatic_grant_performed",
    "lost_job_visible", "lost_job_count", "next_steps", "instruction",
}


def _reconcile_lost_approval(approval, unavailable_jobs=()):
    """Derive a visible, replay-free recovery plan for a non-actionable approval."""
    lost_jobs = [
        row for row in unavailable_jobs
        if row.get("state") == "unavailable"
    ]
    requires_fresh = bool(approval.get("manual_fresh_approval_required"))
    lost_approval = approval.get("status") == "lost"
    steps = []
    if approval.get("status") == "exact_pending":
        steps.append(
            "Approval is still actionable natively; re-open the session and review it "
            "before any further action."
        )
    elif lost_approval:
        steps.append(
            "The pending approval was lost after restart. Record it as needing fresh "
            "approval; do not replay the interrupted turn."
        )
    elif approval.get("status") == "changed":
        steps.append(
            "The pending approval changed after restart; treat the stale approval as "
            "requiring fresh review."
        )
    elif approval.get("status") == "unverified":
        steps.append(
            "The pending approval could not be verified against native state; require "
            "fresh manual review."
        )
    else:
        steps.append(
            "No pending approval was recorded; treat any missing authorization as "
            "requiring fresh manual review."
        )
    if requires_fresh:
        steps.append(
            "In native OpenCode, request and review a fresh manual approval before "
            "retrying the gated action; never resubmit the original prompt automatically."
        )
    if lost_jobs:
        steps.append(
            f"Inspect {len(lost_jobs)} unavailable local job(s) via their recovery "
            "commands before retrying."
        )
    blocked = bool(approval.get("blocked") or approval.get("retry_blocked"))
    return {
        "status": approval.get("status"),
        "recorded_present": approval.get("recorded_present"),
        "recorded_digest_count": approval.get("recorded_digest_count"),
        "native_observed": approval.get("native_observed"),
        "native_present": approval.get("native_pending"),
        "native_approval_preserved": bool(approval.get("native_approval_preserved")),
        "native_approval_lost": bool(approval.get("native_approval_lost")),
        "matched_digest_count": approval.get("matched_digest_count"),
        "visible": True,
        "recovered": bool(lost_approval and requires_fresh),
        "blocked": blocked,
        "retry_blocked": blocked,
        "requires_fresh_approval": requires_fresh,
        "requires_fresh_review": bool(approval.get("fresh_review_required")),
        "replay_allowed": False,
        "resubmit_allowed": False,
        "automatic_retry_allowed": False,
        "automatic_grant_performed": False,
        "lost_job_visible": bool(lost_jobs),
        "lost_job_count": len(lost_jobs),
        "next_steps": steps,
        "instruction": approval.get("instruction"),
    }


def reconcile_lost_approval(session, native, *, summary=None, state_dir=None, path=None):
    """Return only a lost-or-changed approval recovery plan without replay.

    This is a focused view over :func:`reconnect_brief`: it never grants or
    retries an approval, and it surfaces unavailable local jobs alongside the
    approval so recovery stays visible after an isolated server restart.
    """
    brief = reconnect_brief(session, native, summary=summary, state_dir=state_dir, path=path)
    return _reconcile_lost_approval(
        brief["approval_recovery"], brief["unavailable_jobs"])


def reconnect_brief(session, native, *, summary=None, state_dir=None, path=None):
    """Identify native state and lost local state together before any retry."""
    session = _validate_session(session)
    if not isinstance(native, Mapping):
        raise ValueError("native observations must be a JSON object")
    fork_source = native.get("forked_from")
    if fork_source is not None:
        fork_source = _validate_session(fork_source)
        if fork_source == session:
            raise ValueError("fork source must be a different session")
    if summary is None:
        summary = read_summary(session, state_dir=state_dir, path=path)
        summary_session = session
    elif (fork_source is not None and isinstance(summary, Mapping)
          and summary.get("session_id") == fork_source):
        # A fork may compare against its declared source summary without
        # rewriting ownership or copying source credentials into the fork.
        summary_session = fork_source
    else:
        summary_session = session
    summary = _validate_summary(summary, summary_session)
    observed = {}
    missing = []
    for field in BEFORE_RETRY_FIELDS + REVIEW_FIELDS:
        if field in native and native[field] is not None:
            observed[field] = native[field]
        else:
            missing.append(field)
    lost = summary["lost_state"]
    jobs = lost["background_jobs"]["jobs"]
    recovery = [
        entry for entry in summary["recovery_paths"]
        if entry.get("kind") != "pending_approval"
    ]
    for field in missing:
        recovery.append({
            "kind": "native_recheck",
            "field": field,
            "instruction": f"Re-read {field} from the native session or worktree before retrying.",
        })
    approval = _approval_recovery(lost, native, session)
    if approval["manual_fresh_approval_required"]:
        recovery.append({
            "kind": "pending_approval",
            "field": "open_approvals",
            "state": approval["status"],
            "instruction": approval["instruction"],
        })
    lost_approval_recovery = _reconcile_lost_approval(
        approval, lost["background_jobs"]["unavailable_jobs"])
    active = any(row.get("active") is True for row in jobs)
    if approval["manual_fresh_approval_required"]:
        retry_guidance = (
            "Do not retry the gated action: " + approval["instruction"]
        )
    elif active:
        retry_guidance = "Do not retry an active job; inspect its status and recent output."
    else:
        retry_guidance = (
            "Inspect native worktree, tests and approvals plus local recovery paths before retrying."
        )
    if active and approval["manual_fresh_approval_required"]:
        retry_guidance = "Do not retry an active job. " + retry_guidance
    return {
        "version": VERSION,
        "session_id": session,
        "before_retry": {field: observed.get(field) for field in BEFORE_RETRY_FIELDS},
        "review_and_recap": {field: observed.get(field) for field in REVIEW_FIELDS},
        "live_jobs": jobs,
        "unavailable_jobs": lost["background_jobs"]["unavailable_jobs"],
        "services": lost["services"],
        "missing_native": missing,
        "inspection_complete": not missing,
        "active_jobs": active,
        "approval_recovery": approval,
        "lost_approval_recovery": lost_approval_recovery,
        "retry_blocked": approval["retry_blocked"],
        "recovery_paths": recovery,
        "recovery_instructions": [
            entry["instruction"] for entry in recovery if entry.get("instruction")
        ],
        "retry_guidance": retry_guidance,
    }


def _parse_services(args, parser):
    services = []
    for value in args.service or ():
        name, separator, state = value.partition("=")
        if not separator or state not in ("available", "unavailable"):
            parser.error("--service must be NAME=available or NAME=unavailable")
        services.append({"name": name, "available": state == "available"})
    for name in args.unavailable_service or ():
        services.append({"name": name, "available": False})
    return services


def _print(value):
    print(json.dumps(value, sort_keys=True, ensure_ascii=False), flush=True)


def _managed_approval_observation(session):
    if __package__:
        from .opencode.managed_session import managed_pending_approvals
    else:
        from opencode.managed_session import managed_pending_approvals

    rows = managed_pending_approvals(session)
    if rows is None:
        return None
    witness = approval_witness(rows, owner=session)
    return {"pending": witness["present"], "pending_digests": witness["digests"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path,
                        help="Private directory for local session handoff summaries")
    parser.add_argument("--job-state-dir", type=Path,
                        help="Private directory used by gateway/background_jobs.py")
    commands = parser.add_subparsers(dest="action", required=True)

    write = commands.add_parser("write", help="Write the lost-state summary for one session")
    write.add_argument("--session", required=True)
    write.add_argument("--service", action="append", default=[], metavar="NAME=available|unavailable")
    write.add_argument("--unavailable-service", action="append", default=[])
    write.add_argument("--expect-job", action="append", default=[])
    write_source = write.add_mutually_exclusive_group()
    write_source.add_argument(
        "--approval-digest", action="append", default=[],
        help="Opaque sha256 digest of a pending native approval (never content)",
    )
    write_source.add_argument("--managed", action="store_true",
                              help="Capture pending approvals from the running managed OpenCode service")

    show = commands.add_parser("show", help="Read the persisted lost-state summary")
    show.add_argument("--session", required=True)

    refresh = commands.add_parser("refresh", help="Refresh live owner-scoped job state")
    refresh.add_argument("--session", required=True)

    reconnect = commands.add_parser("reconnect", help="Combine native observations with lost state")
    reconnect.add_argument("--session", required=True)
    reconnect.add_argument("--native", type=Path,
                           help="JSON file containing native observations")
    reconnect.add_argument("--managed", action="store_true",
                           help="Read current approvals from the running managed OpenCode service")

    args = parser.parse_args(argv)
    session = getattr(args, "session", None)
    try:
        if session:
            _validate_session(session)
        if args.action == "write":
            services = _parse_services(args, parser)
            for digest in args.approval_digest:
                if not APPROVAL_DIGEST_PATTERN.fullmatch(digest):
                    raise ValueError(
                        "--approval-digest must be an opaque sha256 digest")
            approvals = args.approval_digest or None
            if args.managed:
                observation = _managed_approval_observation(session)
                if not observation or not observation["pending"]:
                    raise HandoffError("no pending approval confirmed in the managed OpenCode service")
                approvals = observation["pending_digests"]
            summary = write_summary(
                session, state_dir=args.state_dir, job_state_dir=args.job_state_dir,
                services=services, expected_jobs=args.expect_job,
                approvals=approvals,
            )
            target = summary_path(session, args.state_dir)
            _print({"action": "write", "available": True, "session_id": session,
                    "path": str(target), "summary": summary})
        elif args.action == "show":
            target = summary_path(session, args.state_dir)
            summary = read_summary(session, state_dir=args.state_dir)
            _print({"action": "show", "available": True, "session_id": session,
                    "path": str(target), "summary": summary})
        elif args.action == "refresh":
            summary = refresh_summary(
                session, state_dir=args.state_dir, job_state_dir=args.job_state_dir)
            target = summary_path(session, args.state_dir)
            _print({"action": "refresh", "available": True, "session_id": session,
                    "path": str(target), "summary": summary})
        else:
            native = {}
            if args.native is not None:
                try:
                    native = json.loads(args.native.read_text())
                except OSError as exc:
                    print(f"invalid: cannot read native observations: {exc}", file=sys.stderr)
                    return 2
            if args.managed:
                if not isinstance(native, dict):
                    raise ValueError("native observations must be a JSON object")
                native["open_approvals"] = _managed_approval_observation(session)
            summary = refresh_summary(
                session, state_dir=args.state_dir, job_state_dir=args.job_state_dir)
            brief = reconnect_brief(
                session, native, summary=summary, state_dir=args.state_dir)
            target = summary_path(session, args.state_dir)
            _print({"action": "reconnect", "available": True, "session_id": session,
                    "path": str(target), "brief": brief})
    except FileNotFoundError:
        recovery = _missing_summary_recovery(session, args.state_dir, args.action)
        _print({"action": args.action, "available": False, "session_id": session,
                "recovery_path": recovery})
        return 4
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"invalid: {exc}", file=sys.stderr)
        return 2
    except (HandoffError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
