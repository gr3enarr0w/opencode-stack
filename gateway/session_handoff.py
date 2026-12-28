#!/usr/bin/env python3
"""Local handoff summary for state native OpenCode reconnect demonstrably loses.

Native OpenCode keeps session history (including fixture review and recap),
worktree files, test evidence and pending approvals across a disconnect. This
module intentionally does not copy those values into local handoff state. It
persists only owner-scoped supervised background job state and unavailable
local service/job recovery paths. Summary files are private JSON under
``$XDG_STATE_HOME/opencode/session-handoffs/<session>.json``.

The module never calls a model provider, changes OpenCode configuration, or
signals a process. Job inspection uses ``background_jobs.py`` owner-scoped
metadata; cancellation remains an explicit operator command.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import errno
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
BEFORE_RETRY_FIELDS = ("worktree", "changed_files", "test_results", "open_approvals")
REVIEW_FIELDS = ("review", "recap", "findings", "decisions", "unfinished_tasks")
ALLOWED_TOP_LEVEL = {
    "version", "session_id", "native_controls", "lost_state", "recovery_paths",
}
ALLOWED_LOST_STATE = {"background_jobs", "services"}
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
REQUIRED_LOST_STATE = ALLOWED_LOST_STATE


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
    paths = summary["recovery_paths"]
    if not isinstance(paths, list):
        raise ValueError("recovery_paths must be a list")
    for entry in paths:
        path = _require_mapping(entry, "recovery path", ALLOWED_RECOVERY_ENTRY)
        if path.get("kind") not in (
                "background_job", "unavailable_job", "unavailable_service"):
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
            "Local job status is unavailable. Inspect the state directory before retrying; "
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


def _collect_jobs(owner, job_state_dir, expected_jobs):
    path = Path(job_state_dir)
    expected = _expected_jobs(expected_jobs)
    rows = []
    available = True
    error = None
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
    present = {row["job"] for row in rows}
    unavailable = []
    for job_id in expected:
        if job_id not in present:
            reason = error if not available else "job not found for this owner"
            unavailable.append(_unavailable_job_row(job_id, path, owner, reason))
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


def build_summary(session, *, job_state_dir=None, services=None, expected_jobs=()):
    """Build a summary containing only lost local job/service state."""
    session = _validate_session(session)
    job_state = Path(job_state_dir) if job_state_dir is not None else Path(
        background_jobs.default_state_dir())
    lost = {
        "background_jobs": _collect_jobs(session, job_state, expected_jobs),
        "services": _normalize_services(services),
    }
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
                  services=None, expected_jobs=()):
    """Write the small lost-state summary to a private atomic JSON file."""
    session = _validate_session(session)
    target = Path(path) if path is not None else summary_path(session, state_dir)
    summary = build_summary(
        session, job_state_dir=job_state_dir, services=services,
        expected_jobs=expected_jobs,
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
    )


def _missing_summary_recovery(session, state_dir, action):
    target = summary_path(session, state_dir)
    return {
        "instruction": (
            "No local handoff summary exists for this session. Native session "
            "history and the worktree remain the source for review, recap, "
            "tests and approvals; write a summary only for lost local job or service state."
        ),
        "command": [
            "python3", "-B", str(Path(__file__).resolve()),
            "--state-dir", str(Path(state_dir) if state_dir is not None else default_summary_dir()),
            "write", "--session", session,
        ],
        "path": str(target),
        "action": action,
    }


def reconnect_brief(session, native, *, summary=None, state_dir=None, path=None):
    """Identify native state and lost local state together before any retry."""
    session = _validate_session(session)
    if summary is None:
        summary = read_summary(session, state_dir=state_dir, path=path)
    summary = _validate_summary(summary, session)
    if not isinstance(native, Mapping):
        raise ValueError("native observations must be a JSON object")
    observed = {}
    missing = []
    for field in BEFORE_RETRY_FIELDS + REVIEW_FIELDS:
        if field in native and native[field] is not None:
            observed[field] = native[field]
        else:
            missing.append(field)
    lost = summary["lost_state"]
    jobs = lost["background_jobs"]["jobs"]
    recovery = list(summary["recovery_paths"])
    for field in missing:
        recovery.append({
            "kind": "native_recheck",
            "field": field,
            "instruction": f"Re-read {field} from the native session or worktree before retrying.",
        })
    active = any(row.get("active") is True for row in jobs)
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
        "recovery_paths": recovery,
        "retry_guidance": (
            "Do not retry an active job; inspect its status and recent output."
            if active else
            "Inspect native worktree, tests and approvals plus local recovery paths before retrying."
        ),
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

    show = commands.add_parser("show", help="Read the persisted lost-state summary")
    show.add_argument("--session", required=True)

    refresh = commands.add_parser("refresh", help="Refresh live owner-scoped job state")
    refresh.add_argument("--session", required=True)

    reconnect = commands.add_parser("reconnect", help="Combine native observations with lost state")
    reconnect.add_argument("--session", required=True)
    reconnect.add_argument("--native", type=Path,
                           help="JSON file containing native observations")

    args = parser.parse_args(argv)
    session = getattr(args, "session", None)
    try:
        if session:
            _validate_session(session)
        if args.action == "write":
            services = _parse_services(args, parser)
            summary = write_summary(
                session, state_dir=args.state_dir, job_state_dir=args.job_state_dir,
                services=services, expected_jobs=args.expect_job,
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
