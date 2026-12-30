#!/usr/bin/env python3
"""Owner-scoped fallback supervision for background commands.

This is an explicit local CLI for controls that a connected server version may
not expose. It never guesses an OpenCode route, changes the live profile, or
signals a process outside the selected job's own process group. Jobs are bound
to an exact owner identifier (for example an OpenCode session ID), and their
state and recent output are kept in a private state directory.
"""

import argparse
from contextlib import contextmanager
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import pty
import re
import secrets
import select
import signal
import subprocess
import sys
import threading
import time

JOB_ID_PATTERN = re.compile(r"job_[0-9a-f]{16}")
TERMINAL_STATES = ("completed", "failed", "cancelled", "lost")
DEFAULT_TAIL = 8192
MAX_TAIL = 65536
DEFAULT_GRACE = 2.0
PTY_DRAIN_TIMEOUT = 1.0


class BackgroundJobError(Exception):
    pass


class JobDenied(BackgroundJobError):
    pass


class JobNotFound(BackgroundJobError):
    pass


def default_state_dir():
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local/state"
    return root / "opencode/background-jobs"


def _now():
    return time.time()


def _require_owner(owner):
    if (not isinstance(owner, str) or not owner or len(owner) > 256
            or owner != owner.strip() or any(not ch.isprintable() for ch in owner)):
        raise ValueError("owner must be a nonempty printable identifier without surrounding space")
    return owner


def _require_label(label):
    if label is None:
        return None
    if (not isinstance(label, str) or len(label) > 80 or label != label.strip()
            or any(not ch.isprintable() for ch in label)):
        raise ValueError("label must be a printable string of at most 80 characters")
    return label


def _require_job_id(job_id):
    if not isinstance(job_id, str) or not JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError("invalid job identifier")
    return job_id


def _require_timeout(timeout):
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be a positive number of seconds")
    timeout = float(timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive number of seconds")
    return timeout


def _require_command(command):
    if (not isinstance(command, (list, tuple)) or not command
            or any(not isinstance(part, str) or not part for part in command)):
        raise ValueError("command must be a nonempty list of arguments")
    return list(command)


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
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        # A concurrent start may have initialized this shared directory.
        if path.is_symlink() or not path.is_dir():
            raise
    return path


def _job_dir(state, job_id):
    _require_job_id(job_id)
    return Path(state) / "jobs" / job_id


def _jobs_dir(state):
    root = _ensure_private_dir(Path(state))
    jobs = _ensure_private_dir(root / "jobs")
    return jobs


def _write_json_atomic(path, value):
    path = Path(path)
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


def _read_json(path, limit=1024 * 1024):
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    with os.fdopen(fd, "rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise BackgroundJobError(f"metadata is too large: {path}")
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackgroundJobError(f"invalid job metadata: {path}") from exc
    if not isinstance(value, dict):
        raise BackgroundJobError(f"invalid job metadata: {path}")
    return value


@contextmanager
def _meta_lock(job_dir):
    fd = os.open(Path(job_dir) / "meta.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _meta_path(job_dir):
    return Path(job_dir) / "meta.json"


def _load_meta_unlocked(job_dir):
    try:
        meta = _read_json(_meta_path(job_dir))
    except FileNotFoundError as exc:
        raise JobNotFound("job does not exist") from exc
    if meta.get("version") != 1 or meta.get("job") != Path(job_dir).name:
        raise BackgroundJobError("job metadata does not match its directory")
    return meta


def _snapshot_meta(job_dir):
    with _meta_lock(job_dir):
        return _load_meta_unlocked(job_dir)


def _update_meta(job_dir, mutate):
    with _meta_lock(job_dir):
        meta = _load_meta_unlocked(job_dir)
        result = mutate(meta)
        _write_json_atomic(_meta_path(job_dir), meta)
        return meta if result is None else result


def _lock_held(path):
    path = Path(path)
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _process_identity(pid):
    """Return a kernel-reported start identity so stale PIDs are not signalled."""
    if not isinstance(pid, int) or pid <= 1:
        return None
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True, text=True, timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _group_has_workers(pgid):
    """Check for live members other than the supervisor (the group leader)."""
    if not isinstance(pgid, int) or pgid <= 1:
        return False
    try:
        result = subprocess.run(
            ["ps", "-ax", "-o", "pid=", "-o", "pgid=", "-o", "stat="],
            # A scan launched by the supervisor must not count itself as a worker.
            start_new_session=True, capture_output=True, text=True, timeout=2, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BackgroundJobError("could not inspect job process group") from exc
    for line in result.stdout.splitlines():
        pid, group, status = line.split()
        if group == str(pgid) and pid != group and not status.startswith("Z"):
            return True
    return False


def _reconcile_meta(job_dir, meta):
    """Refresh a nonterminal job whose supervisor vanished without an exit record."""
    if meta.get("state") in TERMINAL_STATES:
        return meta
    supervisor_alive = _lock_held(Path(job_dir) / "alive.lock")
    if supervisor_alive:
        return meta
    pgid = meta.get("pgid")
    if not _group_has_workers(pgid):
        meta["state"] = "lost"
        meta["ended_at"] = _now()
        meta["error"] = meta.get("error") or "supervisor exited without reporting job status"
    return meta


def _summary(meta, job_dir=None):
    state = meta.get("state")
    deadline = meta.get("deadline")
    ended = meta.get("ended_at")
    reference = ended if ended is not None else _now()
    timed_out = deadline is not None and reference >= deadline
    active = state == "running"
    if state == "running" and timed_out:
        display_state = "timed_out"
    else:
        display_state = state
    retry_allowed = display_state in ("completed", "failed", "cancelled") and not active
    return {
        "job": meta.get("job"),
        "owner": meta.get("owner"),
        "label": meta.get("label"),
        "state": display_state,
        "active": active,
        "timed_out": timed_out,
        "timeout_seconds": meta.get("timeout_seconds"),
        "deadline": deadline,
        "retry_allowed": retry_allowed,
        "exit_code": meta.get("exit_code"),
        "started_at": meta.get("started_at"),
        "ended_at": ended,
        "pid": meta.get("pid"),
        "pgid": meta.get("pgid"),
        "command": meta.get("command"),
        "cwd": meta.get("cwd"),
        "error": meta.get("error"),
        "output_available": (Path(job_dir) / "output.log").is_file()
        if job_dir is not None else False,
        "pty": _pty_summary(meta, job_dir) if job_dir is not None else {
            "pane": meta.get("pane"), "supported": meta.get("pty") is True,
            "input_available": False, "replay_available": False},
    }


def _load_owned_meta_unlocked(job_dir, owner):
    meta = _load_meta_unlocked(job_dir)
    if meta.get("owner") != owner:
        raise JobDenied("job is not owned by the supplied owner")
    return meta


def _refresh_job(state, owner, job_id):
    _require_owner(owner)
    job_dir = _job_dir(state, job_id)
    if not job_dir.is_dir():
        raise JobNotFound("job does not exist")
    with _meta_lock(job_dir):
        meta = _load_owned_meta_unlocked(job_dir, owner)
        before = meta.get("state")
        _reconcile_meta(job_dir, meta)
        if meta.get("state") != before:
            _write_json_atomic(_meta_path(job_dir), meta)
        return _summary(meta, job_dir)


def start_job(state, owner, command, *, label=None, timeout=None, cwd=None, pty_mode=False):
    owner = _require_owner(owner)
    command = _require_command(command)
    label = _require_label(label)
    timeout = _require_timeout(timeout)
    jobs = _jobs_dir(state)
    job_id = "job_" + secrets.token_hex(8)
    job_dir = jobs / job_id
    os.mkdir(job_dir, 0o700)
    os.chmod(job_dir, 0o700)
    created = _now()
    cwd_value = str(Path(cwd).resolve()) if cwd is not None else os.getcwd()
    if not Path(cwd_value).is_dir():
        raise ValueError(f"working directory does not exist: {cwd_value}")
    meta = {
        "version": 1,
        "job": job_id,
        "owner": owner,
        "label": label,
        "command": command,
        "cwd": cwd_value,
        "created_at": created,
        "started_at": None,
        "ended_at": None,
        "timeout_seconds": timeout,
        "deadline": None,
        "state": "starting",
        "pid": None,
        "pgid": None,
        "identity": None,
        "pty": bool(pty_mode),
        "pane": None,
        "replay_pane": None,
        "exit_code": None,
        "error": None,
    }
    _write_json_atomic(_meta_path(job_dir), meta)
    # A short launcher spawns the detached supervisor so the supervisor is
    # reparented to init even when the caller keeps this Python process alive.
    launcher = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), "_spawn",
         str(Path(state).resolve()), job_id],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True, timeout=10, check=False,
    )
    if launcher.returncode != 0:
        raise BackgroundJobError("job launcher failed")
    ready = job_dir / "ready"
    deadline = time.monotonic() + 10
    try:
        while time.monotonic() < deadline:
            if ready.exists():
                break
            time.sleep(.02)
        else:
            raise BackgroundJobError("job supervisor did not become ready")
        summary = _refresh_job(state, owner, job_id)
        if summary["state"] == "failed" and summary.get("error") and summary.get("exit_code") == 127:
            raise BackgroundJobError(f"could not start job: {summary['error']}")
        return summary
    except BaseException:
        try:
            with _meta_lock(job_dir):
                current = _load_owned_meta_unlocked(job_dir, owner)
                if current.get("state") == "running":
                    _signal_job_group(job_dir, current, signal.SIGKILL)
        except (BackgroundJobError, OSError):
            pass
        raise


def list_jobs(state, owner):
    owner = _require_owner(owner)
    jobs = _jobs_dir(state)
    rows = []
    for entry in sorted(jobs.iterdir(), key=lambda item: item.name):
        if not entry.is_dir() or not JOB_ID_PATTERN.fullmatch(entry.name):
            continue
        try:
            meta = _snapshot_meta(entry)
        except (JobNotFound, BackgroundJobError, OSError):
            continue
        if meta.get("owner") != owner:
            continue
        rows.append(_refresh_job(state, owner, entry.name))
    return sorted(rows, key=lambda row: (row.get("started_at") or 0, row["job"]))


def read_output(state, owner, job_id, *, tail=DEFAULT_TAIL):
    if isinstance(tail, bool) or not isinstance(tail, int) or tail <= 0 or tail > MAX_TAIL:
        raise ValueError(f"tail must be between 1 and {MAX_TAIL} bytes")
    _require_owner(owner)
    job_dir = _job_dir(state, job_id)
    if not job_dir.is_dir():
        raise JobNotFound("job does not exist")
    # Log recovery does not depend on being able to inspect the process group.
    with _meta_lock(job_dir):
        _load_owned_meta_unlocked(job_dir, owner)
        try:
            fd = os.open(job_dir / "output.log", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return {"owner": owner, "job": job_id, "output": "", "truncated": False,
                    "total_bytes": 0, "tail_bytes": tail}
    with os.fdopen(fd, "rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        offset = max(0, size - tail)
        stream.seek(offset)
        data = stream.read(size - offset)
    return {
        "owner": owner,
        "job": job_id,
        "output": data.decode("utf-8", errors="replace"),
        "truncated": offset > 0,
        "total_bytes": size,
        "tail_bytes": tail,
    }


def _wait_workers_stopped(pgid, seconds):
    deadline = time.monotonic() + seconds
    while _group_has_workers(pgid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(.05)
    return True


def _signal_job_group(job_dir, meta, sig):
    pid, pgid, identity = (meta.get(key) for key in ("pid", "pgid", "identity"))
    if type(pid) is not int or type(pgid) is not int or pgid <= 1 or pid != pgid or not identity:
        raise BackgroundJobError("job has no verified process group")
    if _process_identity(pid) != identity:
        raise BackgroundJobError("process identity changed; refusing to signal")
    if not _lock_held(job_dir / "alive.lock"):
        raise BackgroundJobError("supervisor unavailable; refusing to signal")
    try:
        if os.getpgid(pid) != pgid:
            raise BackgroundJobError("process group changed; refusing to signal")
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return False
    return True


def cancel_job(state, owner, job_id, *, grace=DEFAULT_GRACE):
    owner = _require_owner(owner)
    _require_job_id(job_id)
    if isinstance(grace, bool) or not isinstance(grace, (int, float)):
        raise ValueError("grace must be a nonnegative number of seconds")
    grace = float(grace)
    if not math.isfinite(grace) or grace < 0:
        raise ValueError("grace must be a nonnegative number of seconds")
    job_dir = _job_dir(state, job_id)
    if not job_dir.is_dir():
        raise JobNotFound("job does not exist")
    with _meta_lock(job_dir):
        meta = _load_owned_meta_unlocked(job_dir, owner)
        before = meta.get("state")
        _reconcile_meta(job_dir, meta)
        if meta.get("state") in TERMINAL_STATES:
            if meta["state"] != before:
                _write_json_atomic(_meta_path(job_dir), meta)
            return {"outcome": "already_terminal", "signalled": False, "escalated": False,
                    "restarted": False, "job": _summary(meta, job_dir)}
        pgid = meta.get("pgid")
        if type(pgid) is not int or pgid <= 1:
            raise BackgroundJobError("job has no verified process group")

        # Let the supervisor publish the command's actual exit if it won the
        # race. Never report a cancellation when no signal was sent.
        if not _group_has_workers(pgid) or not _signal_job_group(job_dir, meta, signal.SIGTERM):
            return {"outcome": "not_active", "signalled": False, "escalated": False,
                    "restarted": False, "job": _summary(meta, job_dir)}
        escalated = False
        if not _wait_workers_stopped(pgid, grace):
            escalated = _signal_job_group(job_dir, meta, signal.SIGKILL)
            if not _wait_workers_stopped(pgid, 2.0):
                meta["error"] = "job process group did not stop after cancellation"
                _write_json_atomic(_meta_path(job_dir), meta)
                raise BackgroundJobError(meta["error"])
        ended = _now()
        if meta.get("pty_input_tracking") and not escalated:
            # The relay publishes its drain receipt without the metadata lock.
            # Keep final output recoverable before reporting normal cancellation.
            deadline = time.monotonic() + PTY_DRAIN_TIMEOUT + .25
            while (_pty_drain_result(job_dir) is None and _lock_held(job_dir / "alive.lock")
                   and time.monotonic() < deadline):
                time.sleep(.025)
        meta["state"] = "cancelled"
        meta["ended_at"] = ended
        meta["exit_code"] = None
        _write_json_atomic(_meta_path(job_dir), meta)
        return {"outcome": "cancelled", "signalled": True, "escalated": escalated,
                "restarted": False, "job": _summary(meta, job_dir)}


def _require_pane(pane):
    if (not isinstance(pane, str) or not pane or len(pane) > 64
            or pane != pane.strip() or any(not ch.isprintable() for ch in pane)):
        raise ValueError("pane must be a printable identifier without surrounding space")
    return pane


def _require_input_text(text):
    if (not isinstance(text, str) or not text or len(text.encode("utf-8")) > 4096
            or any(ch in text for ch in ("\x00", "\n", "\r"))
            or any(not ch.isprintable() and ch != "\t" for ch in text)):
        raise ValueError("input must be one printable line of at most 4096 bytes")
    return text


def _pty_summary(meta, job_dir):
    supported = meta.get("pty") is True
    pane = meta.get("pane")
    controls = {
        "pane": pane,
        "supported": supported,
        "input_available": bool(supported and pane and meta.get("pty_input_tracking")
                                and meta.get("state") == "running"
                                and _lock_held(job_dir / "alive.lock")),
        "replay_available": bool(supported and (job_dir / "output.log").is_file()),
    }
    if supported:
        progress = _pty_input_progress(job_dir)
        controls.update(progress)
        drain = _pty_drain_result(job_dir)
        if progress["input_error"] or drain is not None:
            controls["input_available"] = False
        controls.update(drain or {
            "replay_complete": False,
            "replay_error": ("supervisor did not confirm PTY drain"
                             if meta.get("state") in TERMINAL_STATES else None),
        })
    return controls


def _pty_drain_result(job_dir):
    try:
        return _read_json(job_dir / "pty.drain")
    except FileNotFoundError:
        return None


def _pty_input_progress(job_dir):
    try:
        return _read_json(job_dir / "pty.input.progress")
    except FileNotFoundError:
        return {"input_written_bytes": 0, "input_error": None}


def _load_pty_meta_unlocked(job_dir, owner, pane):
    meta = _load_owned_meta_unlocked(job_dir, owner)
    if meta.get("pty") is not True:
        raise BackgroundJobError("job has no terminal pane; PTY control unsupported")
    pane = _require_pane(pane)
    bound = meta.get("pane")
    if bound is None or bound != pane:
        raise JobDenied("pane does not match this job's terminal pane")
    return meta


def _load_replay_meta_unlocked(job_dir, owner, pane):
    meta = _load_owned_meta_unlocked(job_dir, owner)
    if meta.get("pty") is not True:
        raise BackgroundJobError("job has no terminal pane; PTY control unsupported")
    pane = _require_pane(pane)
    input_pane = meta.get("pane")
    replay_pane = meta.get("replay_pane")
    if input_pane is not None and input_pane != pane:
        raise JobDenied("pane does not match this job's terminal pane")
    if replay_pane is not None and replay_pane != pane:
        raise JobDenied("pane does not match this job's terminal pane")
    if input_pane is None and replay_pane is None:
        # Replay is read-only, so an owner may recover output before attaching
        # a live input pane. Remember the requested pane to keep later
        # replay/attach requests scoped to the same local terminal identity.
        meta["replay_pane"] = pane
        _write_json_atomic(_meta_path(job_dir), meta)
    return meta


def pty_attach(state, owner, job_id, *, pane):
    """Bind one local terminal pane identity to an owned job started with --pty."""
    owner = _require_owner(owner)
    _require_job_id(job_id)
    pane = _require_pane(pane)
    job_dir = _job_dir(state, job_id)
    if not job_dir.is_dir():
        raise JobNotFound("job does not exist")
    with _meta_lock(job_dir):
        meta = _load_owned_meta_unlocked(job_dir, owner)
        if meta.get("pty") is not True:
            raise BackgroundJobError("job has no terminal pane; PTY control unsupported")
        if meta.get("pane") is not None and meta.get("pane") != pane:
            raise JobDenied("job already has a different terminal pane")
        if meta.get("replay_pane") is not None and meta.get("replay_pane") != pane:
            raise JobDenied("job already has a different terminal pane")
        if meta.get("pane") is None:
            meta["pane"] = pane
        _write_json_atomic(_meta_path(job_dir), meta)
        return {"owner": owner, "job": job_id, "pane": pane,
                "pty": _pty_summary(meta, job_dir)}


def pty_input(state, owner, job_id, *, pane, text):
    """Queue one explicit line and report only relay-confirmed PTY writes."""
    owner = _require_owner(owner)
    _require_job_id(job_id)
    text = _require_input_text(text)
    job_dir = _job_dir(state, job_id)
    if not job_dir.is_dir():
        raise JobNotFound("job does not exist")
    with _meta_lock(job_dir):
        meta = _load_pty_meta_unlocked(job_dir, owner, pane)
        if not _pty_summary(meta, job_dir)["input_available"]:
            raise BackgroundJobError("terminal input unavailable")
        fd = os.open(job_dir / "pty.input", os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        try:
            # The relay must not read a partial append before it is rolled back.
            fcntl.flock(fd, fcntl.LOCK_EX)
            payload = (text + "\n").encode("utf-8")
            start = os.fstat(fd).st_size
            if os.write(fd, payload) != len(payload):
                os.ftruncate(fd, start)
                raise BackgroundJobError("terminal input could not be fully queued")
        finally:
            os.close(fd)
    end = start + len(payload)
    progress = _pty_input_progress(job_dir)
    delivered = progress["input_written_bytes"] >= end
    return {"owner": owner, "job": job_id, "pane": pane, "input": text,
            "input_end_offset": end, **progress,
            "outcome": "delivered" if delivered else "queued", "delivered": delivered,
            "input_replayed": False}


def pty_replay(state, owner, job_id, *, pane, tail=DEFAULT_TAIL):
    """Recover recent terminal output for an owned job; never sends input."""
    if isinstance(tail, bool) or not isinstance(tail, int) or tail <= 0 or tail > MAX_TAIL:
        raise ValueError(f"tail must be between 1 and {MAX_TAIL} bytes")
    owner = _require_owner(owner)
    _require_job_id(job_id)
    job_dir = _job_dir(state, job_id)
    if not job_dir.is_dir():
        raise JobNotFound("job does not exist")
    # Validate the binding before refreshing status or opening the output log.
    with _meta_lock(job_dir):
        _load_replay_meta_unlocked(job_dir, owner, pane)
    summary = _refresh_job(state, owner, job_id)
    controls = summary["pty"]
    log = read_output(state, owner, job_id, tail=tail)
    return {
        "owner": owner, "job": job_id, "pane": pane,
        "output": log["output"], "truncated": log["truncated"],
        "total_bytes": log["total_bytes"], "tail_bytes": tail,
        "active": summary["active"], "state": summary["state"],
        "input_replayed": False,
        "input_available": controls["input_available"],
        "input_written_bytes": controls["input_written_bytes"],
        "input_error": controls["input_error"],
        "replay_complete": controls["replay_complete"],
        "replay_error": controls["replay_error"],
    }


def _relay_pty_output(master_fd, out_fd, job_dir, draining):
    """Copy output through EOF and acknowledge only bytes accepted by the PTY."""
    offset = 0
    input_error = None
    os.set_blocking(master_fd, False)
    while True:
        # Check for hangup before writing: a queued line is not a PTY write.
        if select.select([master_fd], [], [], 0.05)[0]:
            try:
                chunk = os.read(master_fd, 65536)
            except BlockingIOError:
                chunk = None
            except OSError as exc:
                if exc.errno == errno.EIO:  # Linux PTY EOF
                    return
                raise
            if chunk == b"":
                return
            if chunk:
                view = memoryview(chunk)
                while view:
                    written = os.write(out_fd, view)
                    if written <= 0:
                        raise OSError("PTY log write made no progress")
                    view = view[written:]
        if draining.is_set() or input_error is not None:
            continue
        try:
            fd = os.open(job_dir / "pty.input", os.O_RDONLY | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                os.lseek(fd, offset, os.SEEK_SET)
                pending = os.read(fd, 4096)
            finally:
                os.close(fd)
            if not pending or draining.is_set():
                continue
            # Some PTYs accept master writes after the last worker exits.
            # Leave those bytes queued rather than acknowledging an orphaned line.
            if not _group_has_workers(os.getpid()) or draining.is_set():
                continue
            written = os.write(master_fd, pending)
            if written <= 0:
                raise OSError("PTY input write made no progress")
            offset += written
        except BlockingIOError:
            continue
        except OSError as exc:
            input_error = str(exc)
        _write_json_atomic(job_dir / "pty.input.progress", {
            "input_written_bytes": offset, "input_error": input_error,
        })


def _supervise(state_str, job_id):
    state = Path(state_str)
    job_dir = _job_dir(state, job_id)
    alive_fd = os.open(job_dir / "alive.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(alive_fd, 0o600)
        try:
            fcntl.flock(alive_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        meta = _snapshot_meta(job_dir)
        command = list(meta["command"])
        cwd = meta["cwd"]
        timeout = meta.get("timeout_seconds")
        started = _now()
        pid = os.getpid()
        out_fd = None
        master_fd = None
        target = None
        try:
            out_fd = os.open(job_dir / "output.log",
                             os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            os.fchmod(out_fd, 0o600)
            # Keep the group leader alive during TERM so it can reap the child
            # and anchor a verified escalation. Exec resets this caught signal
            # to the default disposition in the command.
            signal.signal(signal.SIGTERM, lambda *_: None)
            if meta.get("pty") is True:
                # A PTY fallback is local-only: the supervisor owns the master and
                # input/replay is routed through it by owner, job and pane ID.
                (job_dir / "pty.input").touch(mode=0o600, exist_ok=True)
                master_fd, slave_fd = pty.openpty()
                try:
                    target = subprocess.Popen(
                        command, cwd=cwd, stdin=slave_fd, stdout=slave_fd,
                        stderr=slave_fd, close_fds=True,
                    )
                finally:
                    os.close(slave_fd)
            else:
                target = subprocess.Popen(
                    command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out_fd,
                    stderr=subprocess.STDOUT, close_fds=True,
                )

            def mark_running(current):
                current.update(
                    started_at=started,
                    deadline=started + timeout if timeout is not None else None,
                    state="running", pid=pid, pgid=pid,
                    identity=_process_identity(pid), target_pid=target.pid,
                    pty_input_tracking=master_fd is not None,
                )

            _update_meta(job_dir, mark_running)
            ready_fd = os.open(job_dir / "ready", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            os.close(ready_fd)
            relay = None
            if master_fd is not None:
                draining = threading.Event()
                relay_errors = []

                def run_relay(master, log):
                    try:
                        _relay_pty_output(master, log, job_dir, draining)
                    except Exception as exc:
                        relay_errors.append(str(exc) or type(exc).__name__)
                    finally:
                        try:
                            os.close(master)
                        finally:
                            os.close(log)

                relay = threading.Thread(target=run_relay, args=(master_fd, out_fd), daemon=True)
                relay.start()
                # The relay owns both descriptors, even if a stuck I/O call
                # outlives the bounded join. Never close them under that thread.
                master_fd = out_fd = None
            returncode = target.wait()
            # The command can exit while its children still run and write to
            # the log. Do not publish completion or allow retry until they stop.
            while _group_has_workers(pid):
                time.sleep(.05)
            if relay is not None:
                draining.set()
                relay.join(PTY_DRAIN_TIMEOUT)
                error = ("PTY relay drain timed out" if relay.is_alive()
                         else next(iter(relay_errors), None))
                _write_json_atomic(job_dir / "pty.drain", {
                    "replay_complete": error is None, "replay_error": error,
                })
            ended = _now()

            def mark_finished(current):
                if current.get("state") not in TERMINAL_STATES:
                    current.update(
                        state="completed" if returncode == 0 else "failed",
                        exit_code=returncode, ended_at=ended,
                    )

            _update_meta(job_dir, mark_finished)
        except OSError as exc:
            # Once the command has started, a supervisor I/O failure does not
            # establish that the command or its descendants have stopped.
            if target is not None:
                raise
            ended = _now()

            def mark_failed(current):
                current.update(state="failed", exit_code=127, ended_at=ended,
                               error=str(exc), pid=pid, pgid=pid,
                               identity=_process_identity(pid),
                               started_at=current.get("started_at") or started)

            try:
                _update_meta(job_dir, mark_failed)
            except OSError:
                pass
            try:
                ready_fd = os.open(job_dir / "ready", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                os.close(ready_fd)
            except OSError:
                pass
        finally:
            if master_fd is not None:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
            if out_fd is not None:
                try:
                    os.close(out_fd)
                except OSError:
                    pass
        return 0
    finally:
        try:
            fcntl.flock(alive_fd, fcntl.LOCK_UN)
        finally:
            os.close(alive_fd)


def missing_controls(job, native):
    """Select fallback actions for an owner-checked local job, not native jobs.

    False must mean a confirmed gap, not an unknown or unadvertised capability.
    No local approval control exists and this function grants no permissions.
    """
    if job is None:
        return ()
    available = {"owner": True, "state": True, "recent_output": job["output_available"],
                 "cancel": job["active"]}
    return tuple(control for control, supported in available.items()
                 if supported and native.get(control) is False)


def _print(value):
    print(json.dumps(value, sort_keys=True, ensure_ascii=False), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=default_state_dir(),
                        help="Private directory for job metadata and output")
    commands = parser.add_subparsers(dest="action", required=True)

    start = commands.add_parser("start", help="Start one supervised background command")
    start.add_argument("--owner", required=True, help="Owning session/owner identifier")
    start.add_argument("--label", help="Optional operator label")
    start.add_argument("--timeout", type=float, help="Record a timeout deadline; does not auto-kill or retry")
    start.add_argument("--cwd", type=Path, help="Working directory for the command")
    start.add_argument("--pty", action="store_true",
                       help="Opt in to local terminal fallback input/replay for this job")
    start.add_argument("command", nargs=argparse.REMAINDER)

    listing = commands.add_parser("list", help="List jobs owned by exactly one owner")
    listing.add_argument("--owner", required=True)

    status = commands.add_parser("status", help="Show one owner-scoped job status")
    status.add_argument("--owner", required=True)
    status.add_argument("--job", required=True)
    status.add_argument("--native-missing", action="append",
                        choices=("owner", "state", "recent_output", "approval", "cancel"),
                        help="Offer fallback only for this confirmed native gap (repeatable)")

    output = commands.add_parser("output", help="Read bounded recent output for one owned job")
    output.add_argument("--owner", required=True)
    output.add_argument("--job", required=True)
    output.add_argument("--tail", type=int, default=DEFAULT_TAIL)

    cancel = commands.add_parser("cancel", help="Cancel one owned active job without broad kills")
    cancel.add_argument("--owner", required=True)
    cancel.add_argument("--job", required=True)
    cancel.add_argument("--grace", type=float, default=DEFAULT_GRACE)

    pty_parser = commands.add_parser(
        "pty", help="Owner-scoped terminal fallback: attach, input or replay")
    pty_commands = pty_parser.add_subparsers(dest="pty_action", required=True)
    attach = pty_commands.add_parser("attach", help="Bind a pane identity to the owned PTY job")
    attach.add_argument("--owner", required=True)
    attach.add_argument("--job", required=True)
    attach.add_argument("--pane", required=True)
    send = pty_commands.add_parser("input", help="Send one explicit line to the bound live pane")
    send.add_argument("--owner", required=True)
    send.add_argument("--job", required=True)
    send.add_argument("--pane", required=True)
    send.add_argument("--text", required=True)
    replay = pty_commands.add_parser("replay", help="Recover recent PTY output after reconnect")
    replay.add_argument("--owner", required=True)
    replay.add_argument("--job", required=True)
    replay.add_argument("--pane", required=True)
    replay.add_argument("--tail", type=int, default=DEFAULT_TAIL)

    args = parser.parse_args(argv)
    try:
        if args.action == "start":
            command = list(args.command)
            if command[:1] == ["--"]:
                command = command[1:]
            if not command:
                parser.error("start requires a command after --")
            _print(start_job(args.state_dir, args.owner, command, label=args.label,
                             timeout=args.timeout, cwd=args.cwd, pty_mode=args.pty))
        elif args.action == "list":
            _print({"owner": _require_owner(args.owner), "jobs": list_jobs(args.state_dir, args.owner)})
        elif args.action == "status":
            row = _refresh_job(args.state_dir, args.owner, args.job)
            if args.native_missing is not None:
                row = {"fallback_controls": missing_controls(row, dict.fromkeys(args.native_missing, False))}
            _print(row)
        elif args.action == "output":
            _print(read_output(args.state_dir, args.owner, args.job, tail=args.tail))
        elif args.action == "cancel":
            _print(cancel_job(args.state_dir, args.owner, args.job, grace=args.grace))
        elif args.action == "pty":
            if args.pty_action == "attach":
                _print(pty_attach(args.state_dir, args.owner, args.job, pane=args.pane))
            elif args.pty_action == "input":
                _print(pty_input(args.state_dir, args.owner, args.job, pane=args.pane,
                                 text=args.text))
            else:
                _print(pty_replay(args.state_dir, args.owner, args.job, pane=args.pane,
                                  tail=args.tail))
    except JobDenied as exc:
        print(f"denied: {exc}", file=sys.stderr)
        return 3
    except JobNotFound as exc:
        print(f"not found: {exc}", file=sys.stderr)
        return 4
    except ValueError as exc:
        print(f"invalid: {exc}", file=sys.stderr)
        return 2
    except (BackgroundJobError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _main_supervise(argv):
    if len(argv) != 4:
        return 2
    return _supervise(argv[2], argv[3])


def _spawn_supervisor(state_str, job_id):
    subprocess.Popen(
        [sys.executable, "-B", str(Path(__file__).resolve()), "_supervise", state_str, job_id],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "_supervise":
        sys.exit(_main_supervise(sys.argv))
    if len(sys.argv) > 1 and sys.argv[1] == "_spawn" and len(sys.argv) == 4:
        sys.exit(_spawn_supervisor(sys.argv[2], sys.argv[3]))
    sys.exit(main())
