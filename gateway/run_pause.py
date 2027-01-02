"""Pure-Python active-time budget with pause, resume, and recovery semantics."""

import json
import math
import os
import re
import signal
import stat
import subprocess
import tempfile
import time
from functools import wraps
from numbers import Real
from threading import RLock
from uuid import uuid4


def _serialized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return call

ACTIVE = "active"
PAUSE_REQUESTED = "pause_requested"
PAUSED = "paused"
UNCERTAIN = "uncertain"
CANCELLED = "cancelled"
COMPLETED = "completed"
TIMED_OUT = "timed_out"
STATES = frozenset(
    (ACTIVE, PAUSE_REQUESTED, PAUSED, UNCERTAIN, CANCELLED, COMPLETED, TIMED_OUT)
)
FINAL = frozenset((CANCELLED, COMPLETED, TIMED_OUT))
RUNNING = frozenset((ACTIVE, PAUSE_REQUESTED, UNCERTAIN))


def _finite_number(value, name):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError("%s must be a finite number" % name)
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("%s must be finite" % name)
    return value


class RunBudget:
    """Tracks active time against an immutable limit using an injected clock."""

    def __init__(self, limit, clock, lease_expires, authorization=0, *, expiry_clock=None):
        self._expiry_clock = expiry_clock if expiry_clock is not None else clock
        limit = _finite_number(limit, "limit")
        if limit <= 0:
            raise ValueError("limit must be positive")
        lease_expires = _finite_number(lease_expires, "lease_expires")
        authorization = _finite_number(authorization, "authorization")
        if authorization < 0:
            raise ValueError("authorization must not be negative")
        self._limit = limit
        self._clock = clock
        self._used = 0.0
        self._last = _finite_number(clock(), "clock")
        self.lease_expires = lease_expires
        self._authorization = authorization
        self.state = ACTIVE
        self._reconciled = True

    @property
    def limit(self):
        return self._limit

    def _sync(self):
        if self.state not in RUNNING:
            return None
        now = _finite_number(self._clock(), "clock")
        if now < self._last:
            raise ValueError("clock moved backwards")
        self._used += now - self._last
        self._last = now
        if self._used >= self._limit:
            self._used = self._limit
            self.state = TIMED_OUT
        return now

    def elapsed(self):
        self._sync()
        return self._used

    def remaining(self):
        return max(0.0, self._limit - self.elapsed())

    def request_pause(self):
        self._sync()
        if self.state == ACTIVE:
            self.state = PAUSE_REQUESTED
        return self.state

    def stop_ack(self):
        self._sync()
        if self.state != PAUSE_REQUESTED:
            return False
        self.state = PAUSED
        self._reconciled = True
        return True

    def mark_in_flight(self):
        self._sync()
        if self.state != PAUSE_REQUESTED:
            return False
        self.state = UNCERTAIN
        return True

    def reconcile(self):
        self._sync()
        if self.state == UNCERTAIN or (
            self.state == PAUSED and not self._reconciled
        ):
            self.state = PAUSED
            self._reconciled = True
            return True
        return False

    def _resume_validation(self, authorization, lease_expires):
        try:
            authorization = _finite_number(authorization, "authorization")
            lease_expires = _finite_number(lease_expires, "lease_expires")
        except ValueError:
            return None
        now = self._sync()
        if now is None:
            now = _finite_number(self._clock(), "clock")
        expiry_now = _finite_number(self._expiry_clock(), "expiry clock")
        if self.state == ACTIVE:
            if self.lease_expires > expiry_now:
                return authorization, lease_expires, now
            return None
        if self.state != PAUSED or not self._reconciled:
            return None
        if authorization <= self._authorization or lease_expires <= expiry_now:
            return None
        return authorization, lease_expires, now

    def _activate_resume(self, authorization, lease_expires, now):
        if self.state != PAUSED or not self._reconciled:
            return False
        self._authorization = authorization
        self.lease_expires = lease_expires
        self._last = now
        self.state = ACTIVE
        return True

    def resume(self, authorization, lease_expires):
        validation = self._resume_validation(authorization, lease_expires)
        if validation is None:
            return False
        if self.state == ACTIVE:
            return True
        return self._activate_resume(*validation)

    def mark_resume_uncertain(self):
        if self.state not in (PAUSED, ACTIVE):
            return False
        self.state = UNCERTAIN
        self._reconciled = False
        return True

    def cancel(self):
        self._sync()
        if self.state not in FINAL:
            self.state = CANCELLED
        return self.state

    def complete(self):
        self._sync()
        if self.state not in FINAL:
            self.state = COMPLETED
        return self.state

    def save(self):
        self._sync()
        return {
            "limit": self._limit,
            "used": self._used,
            "lease_expires": self.lease_expires,
            "state": self.state,
            "authorization": self._authorization,
        }

    @classmethod
    def restore(cls, checkpoint, clock, *, expiry_clock=None):
        if not isinstance(checkpoint, dict):
            raise ValueError("checkpoint must be a mapping")
        try:
            limit = checkpoint["limit"]
            used = checkpoint["used"]
            lease_expires = checkpoint["lease_expires"]
            state = checkpoint["state"]
            authorization = checkpoint["authorization"]
        except KeyError as error:
            raise ValueError("missing checkpoint field: %s" % error.args[0]) from None
        used = _finite_number(used, "used")
        if used < 0 or used > _finite_number(limit, "limit"):
            raise ValueError("used must be within the budget")
        if state not in STATES:
            raise ValueError("invalid state")
        budget = cls(limit, clock, lease_expires, authorization, expiry_clock=expiry_clock)
        budget._used = used
        budget._last = _finite_number(clock(), "clock")
        budget.state = state
        budget._reconciled = state in FINAL or state == ACTIVE
        return budget


class OwnedProcess:
    """Pause or continue one owned, verified process group and its descendants.

    Construction accepts only integer process/group identifiers recorded for a
    group leader, never arbitrary PIDs or signal numbers. State is acknowledged
    only after every live member of the group is observed in the requested
    state. Failures return False rather than guessing or signalling another group.
    """

    OBSERVE_SECONDS = 2.0

    def __init__(self, pid, pgid, *, expected_start=None, owner_id=None,
                 remote_send=None, remote_status=None, provider_idle=None):
        self._remote_status = remote_status
        self._provider_idle = provider_idle
        if type(pid) is not int or type(pgid) is not int:
            raise ValueError("pid and pgid must be integers")
        if pid <= 1 or pgid <= 1 or pid != pgid:
            raise ValueError("owned process must be its own group leader")
        if expected_start is not None and (
            not isinstance(expected_start, str) or not expected_start
        ):
            raise ValueError("expected_start must be a recorded identity string")
        if owner_id is not None and (
            not isinstance(owner_id, str) or not owner_id
        ):
            raise ValueError("owner_id must be a non-empty string")
        if remote_send is not None and not callable(remote_send):
            raise ValueError("remote_send must be callable")
        self.pid = pid
        self.pgid = pgid
        self.owner_id = owner_id
        self._remote_send = remote_send
        self._start = self._identity(pid)
        if self._start is None:
            raise ValueError("process is not available")
        if expected_start is not None and self._start != expected_start:
            raise ValueError("process identity changed")
        self.expected_start = self._start

    @staticmethod
    def _rows():
        try:
            result = subprocess.run(
                ["ps", "-ax", "-o", "pid=", "-o", "pgid=", "-o", "stat=", "-o", "uid="],
                capture_output=True, text=True, timeout=2, check=True,
                start_new_session=True,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        rows = {}
        try:
            for line in result.stdout.splitlines():
                pid, pgid, state, uid = line.split()
                rows[int(pid)] = (int(pgid), state, int(uid))
        except (ValueError, TypeError):
            return None
        return rows

    @classmethod
    def _identity(cls, pid):
        try:
            result = subprocess.run(
                ["ps", "-p", str(pid), "-o", "lstart="],
                capture_output=True, text=True, timeout=2, check=False,
                start_new_session=True,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        value = result.stdout.strip()
        return value if result.returncode == 0 and value else None

    @classmethod
    def _state(cls, pid, pgid):
        if type(pid) is not int or type(pgid) is not int:
            return None
        rows = cls._rows()
        if rows is None or pid not in rows:
            return None
        member_group, state, _ = rows[pid]
        if member_group != pgid:
            return None
        if state.startswith("Z") or "X" in state:
            return None
        if "T" in state:
            return "stopped"
        return "running"

    def _snapshot_group(self):
        rows = self._rows()
        if rows is None or self.pgid not in rows:
            return None
        if self.pid not in rows:
            return None
        leader_group, leader_state, leader_uid = rows[self.pid]
        if (leader_group != self.pgid or leader_uid != os.geteuid()
                or self._identity(self.pid) != self.expected_start):
            return None
        if any(group == self.pgid and uid != leader_uid for group, _, uid in rows.values()):
            return None
        members = [
            (pid, state) for pid, (group, state, uid) in rows.items()
            if group == self.pgid and not state.startswith("Z") and "X" not in state
            and uid == leader_uid
        ]
        return leader_state, members

    def _members(self):
        snapshot = self._snapshot_group()
        return (snapshot[1] or None) if snapshot is not None else None

    def drained(self):
        """Confirm an exited, unreaped group leader and no live group members."""
        snapshot = self._snapshot_group()
        return (snapshot is not None and not snapshot[1]
                and (snapshot[0].startswith("Z") or "X" in snapshot[0]))

    def _signal(self, name):
        members = self._members()
        if members is None:
            return False
        try:
            os.killpg(self.pgid, getattr(signal, name))
        except OSError:
            raise ValueError("could not signal owned process group") from None
        return True

    def _observe(self, stopping, sent):
        deadline = time.monotonic() + self.OBSERVE_SECONDS
        while True:
            members = self._members()
            if members is None:
                return False
            states = [state for _, state in members]
            # Recheck the leader identity and group membership on every sample.
            if stopping:
                done = all("T" in state for state in states)
            else:
                done = all("T" not in state and "Z" not in state for state in states)
            if done:
                return True
            # A member may continue or stop on its own; only the one observed
            # signal is ever sent. Report no acknowledgement if it did not take.
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def stop(self):
        members = self._members()
        if members is None:
            return False
        if all("T" in state for _, state in members):
            return True
        try:
            if not self._signal("SIGSTOP"):
                return False
        except ValueError:
            return False
        return self._observe(True, True)

    def resume(self):
        members = self._members()
        if members is None:
            return False
        if all("T" not in state for _, state in members):
            return True
        try:
            if not self._signal("SIGCONT"):
                return False
        except ValueError:
            return False
        return self._observe(False, True)

    @classmethod
    def start_group(cls, command, *, remote_send=None, owner_id=None,
                    cwd=None, env=None, stdin=None, stdout=None, stderr=None):
        """Start an owned command as its own session/group and bind it later."""
        if (
            not isinstance(command, (list, tuple)) or not command
            or any(not isinstance(part, str) or not part for part in command)
        ):
            raise ValueError("command must be a non-empty string sequence")
        if owner_id is not None and (
            not isinstance(owner_id, str) or not owner_id
        ):
            raise ValueError("owner_id must be a non-empty string")
        if remote_send is not None and not callable(remote_send):
            raise ValueError("remote_send must be callable")
        if any(value == subprocess.PIPE for value in (stdin, stdout, stderr)):
            raise ValueError("pipe handles are not supported for owned groups")
        process = subprocess.Popen(
            list(command), start_new_session=True, cwd=cwd, env=env,
            stdin=stdin, stdout=stdout, stderr=stderr,
        )
        try:
            return process, cls(
                process.pid, process.pid, owner_id=owner_id,
                remote_send=remote_send,
            )
        except Exception:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (AttributeError, OSError):
                pass
            process.wait()
            raise

    def observed(self, state):
        members = self._members()
        return members is not None and all(("T" in status) == (state == "stopped")
                                           for _, status in members)

    def observed_remote(self, state, owner_id):
        if owner_id != self.owner_id or not callable(self._remote_status):
            return False
        try:
            return self._remote_status(self.pid, self.expected_start, owner_id) == state
        except Exception:
            return False

    def provider_idle(self, owner_id):
        """Independent positive evidence that no remote operation is outstanding."""
        if owner_id != self.owner_id or not callable(self._provider_idle):
            return False
        try:
            return self._provider_idle(self.pid, self.expected_start, owner_id) is True
        except Exception:
            return False

    def send_remote(self, action, owner_id=None):
        """Send one ownership-bound remote request; missing ack is not retried."""
        if action not in ("pause", "resume"):
            raise ValueError("invalid remote action")
        if self.owner_id is None or owner_id != self.owner_id:
            return False
        if self._remote_send is None:
            return False
        try:
            return self._remote_send(action, self.pid, self.expected_start, owner_id) is True
        except Exception:
            return False


class _Run:
    def __init__(self, owner, project, run_id, budget, permissions, remote, revision):
        self.owner = owner
        self.project = project
        self.run_id = run_id
        self.budget = budget
        self.permissions = permissions
        self.remote = remote
        self.revision = revision
        self.local_stopped = False
        self.completed_steps = set()
        self.operations = {}
        self.evidence = None
        self.process_identity = None
        self.recovery = None
        self.phase = None
        self.approval_expires = None
        self.approval_expired = False
        self.native = None


class ScopePaused(ValueError):
    """All-owned pause temporarily holds new dispatch in this scope."""


class RunSupervisor:
    """Supervises owned run budgets without signalling processes directly."""

    SUMMARY_FIELDS = ("run_id", "state", "remaining", "revision", "completed_steps")

    def __init__(self, clock, local_stop, local_resume=None, *, expiry_clock=None,
                 inspect_scope=None, authorize=None, checkpoint_directory=None,
                 hold_scope_on_pause=False):
        self._lock = RLock()
        self._expiry_clock = expiry_clock
        self._inspect_scope = inspect_scope
        self._authorize = authorize
        self._checkpoint_directory = checkpoint_directory
        self._hold_scope_on_pause = hold_scope_on_pause
        self._held = {}
        if not callable(local_stop):
            raise ValueError("local_stop must be callable")
        if local_resume is not None and not callable(local_resume):
            raise ValueError("local_resume must be callable")
        self._clock = clock
        self._local_stop = local_stop
        self._local_resume = local_resume
        self._runs = {}
        self._processes = {}
        self._next_id = 0
        self._bindings = {}

    @_serialized
    def bind_process(self, owner, project, run_id, process):
        """Bind one run to an already ownership-verified OwnedProcess."""
        if not isinstance(process, OwnedProcess):
            raise ValueError("process must be an OwnedProcess")
        run = self._get(owner, project, run_id)
        key = (owner, project, run_id)
        if (run is None or process.owner_id not in (None, owner)
                or (run.remote and process.owner_id != owner)):
            raise ValueError("run ownership mismatch")
        identity = [process.pid, process.expected_start]
        if (run.process_identity not in (None, identity)
                or any(other != key and bound.pgid == process.pgid
                       for other, bound in self._processes.items())):
            raise ValueError("process binding mismatch")
        self._processes[key] = process
        run.process_identity = identity

    def _persist(self, run):
        if self._checkpoint_directory is not None:
            self.save_checkpoint(self._checkpoint_directory, run.owner, run.project)

    @staticmethod
    def _scope_record(value):
        fields = {"task", "worktree", "files", "dependencies", "verification"}
        if (not isinstance(value, dict) or set(value) != fields
                or any(not isinstance(v, str) or not re.fullmatch(r"[0-9a-f]{64}", v)
                       for v in value.values())):
            raise ValueError("scope evidence must contain only the five SHA-256 fingerprints")
        return dict(value)

    def _scope_ok(self, run):
        if run.evidence is None:
            return True
        if self._inspect_scope is None:
            run.recovery = "scope_inspector_missing"
            return False
        try:
            actual = self._scope_record(self._inspect_scope(run.owner, run.project, run.run_id))
        except Exception:
            actual = None
        if actual != run.evidence:
            run.recovery = "scope_changed"
            return False
        return True

    def _allowed(self, run, action):
        if self._authorize is None:
            return run.evidence is None
        try:
            return self._authorize(run.owner, run.project, run.run_id, action) is True
        except Exception:
            return False

    @_serialized
    def start_process(self, owner, project, run_id, command, remote_send=None,
                      *, remote_status=None, provider_idle=None, cwd=None, env=None, stdin=None, stdout=None,
                      stderr=None):
        """Start and bind a supervised child group without caller-supplied PIDs."""
        run = self._get(owner, project, run_id)
        if run is None:
            raise ValueError("run ownership mismatch")
        key = (owner, project, run_id)
        if key in self._processes or run.process_identity is not None:
            raise ValueError("run already has a supervised process")
        self._check_dispatch(run)
        owner_id = run.owner if run.remote else None
        process_handle, process = OwnedProcess.start_group(
            command, remote_send=remote_send, owner_id=owner_id, cwd=cwd,
            env=env, stdin=stdin, stdout=stdout, stderr=stderr,
        )
        process._remote_status = remote_status
        process._provider_idle = provider_idle
        self._bindings[key] = process_handle
        self.bind_process(owner, project, run_id, process)
        self._persist(run)
        return process_handle

    @_serialized
    def process_drained(self, owner, project, run_id):
        process = self._processes.get((owner, project, run_id))
        return process is not None and process.drained()

    @_serialized
    def close_process(self, owner, project, run_id, timeout=5, *, force=False):
        """Confirm the process group is drained before reaping its leader."""
        key = (owner, project, run_id)
        handle = self._bindings.get(key)
        process = self._processes.get(key)
        if handle is None:
            return False
        if process is None or handle.returncode is not None:
            raise ValueError("cannot verify the owned process group before reaping")

        def wait_drained():
            deadline = time.monotonic() + timeout
            while not process.drained():
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.02)
            return True

        # Keep the leader unreaped as the identity anchor while descendants
        # run, even if the leader has already returned its command status.
        if not process.drained():
            process._signal("SIGKILL" if force else "SIGTERM")
            if not force:
                process._signal("SIGCONT")
            if not wait_drained():
                if not force:
                    process._signal("SIGKILL")
                if not wait_drained():
                    raise ValueError("could not confirm the owned process group drained")
        handle.wait(timeout=timeout)
        del self._bindings[key]
        del self._processes[key]
        return True

    CHECKPOINT_KEYS = frozenset(("version", "owner", "project", "runs"))
    HELD_CHECKPOINT_KEYS = CHECKPOINT_KEYS | {"hold"}
    RUN_KEYS = frozenset((
        "run_id", "owner", "project", "budget", "permissions", "remote",
        "revision", "completed_steps", "local_stopped",
    ))
    LEGACY_RUN_KEYS = RUN_KEYS - frozenset(("local_stopped",))
    SCOPED_RUN_KEYS = RUN_KEYS | {"evidence", "operations", "process_identity"}
    MANAGED_RUN_KEYS = SCOPED_RUN_KEYS | {"phase", "recovery"}
    FORM_RUN_KEYS = MANAGED_RUN_KEYS | {"approval_expires", "approval_expired"}
    NATIVE_RUN_KEYS = MANAGED_RUN_KEYS | {"native", "sampled"}
    BUDGET_KEYS = frozenset((
        "limit", "used", "lease_expires", "state", "authorization",
    ))

    @staticmethod
    def _checkpoint_path(directory, owner, project):
        import hashlib
        if not isinstance(owner, str) or not isinstance(project, str) or not owner or not project:
            raise ValueError("owner and project must be non-empty strings")
        digest = hashlib.sha256(
            (owner + "\0" + project).encode("utf-8")
        ).hexdigest()
        return os.path.join(directory, digest + ".json")

    @staticmethod
    def _ensure_private_directory(directory, create=False):
        if not isinstance(directory, (str, bytes, os.PathLike)):
            raise ValueError("directory must be a path")
        if create:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            raise ValueError("checkpoint directory not found") from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("checkpoint directory must be a real directory")
        if info.st_uid != os.geteuid():
            raise ValueError("checkpoint directory is not owned by caller")
        if info.st_mode & 0o077:
            raise ValueError("checkpoint directory permissions are too broad")

    @_serialized
    def save_checkpoint(self, directory, owner, project):
        self._ensure_private_directory(directory, create=True)
        path = self._checkpoint_path(directory, owner, project)
        if os.path.lexists(path):
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError("checkpoint must be a regular file")
        runs = []
        for run_id in sorted(self._runs):
            run = self._runs[run_id]
            if run.owner != owner or run.project != project:
                continue
            saved = run.budget.save()
            if set(saved) != self.BUDGET_KEYS:
                raise ValueError("unexpected budget checkpoint fields")
            runs.append({
                "run_id": run.run_id,
                "owner": owner,
                "project": project,
                "budget": {key: saved[key] for key in sorted(saved)},
                "permissions": sorted(run.permissions),
                "remote": bool(run.remote),
                "revision": run.revision,
                "completed_steps": sorted(run.completed_steps),
                "local_stopped": bool(run.local_stopped),
                "evidence": run.evidence,
                "operations": run.operations,
                "process_identity": run.process_identity,
            })
            if run.phase is not None:
                runs[-1].update(phase=run.phase, recovery=run.recovery)
            if run.native is not None:
                runs[-1].update(native=run.native, sampled=run.budget._last)
            if run.approval_expires is not None:
                runs[-1].update(approval_expires=run.approval_expires,
                                approval_expired=run.approval_expired)
        payload = {
            "version": 1,
            "owner": owner,
            "project": project,
            "runs": runs,
        }
        hold = self._held.get((owner, project))
        if hold is not None:
            payload["hold"] = hold
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fd, temp_path = tempfile.mkstemp(prefix=".checkpoint-", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
        return path

    @_serialized
    def load_checkpoint(self, directory, owner, project, expected_revisions=None,
                        preserve_running_states=False):
        if not isinstance(preserve_running_states, bool):
            raise ValueError("preserve_running_states must be a boolean")
        self._ensure_private_directory(directory)
        path = self._checkpoint_path(directory, owner, project)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            raise ValueError("checkpoint not found") from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError("checkpoint must be a regular file")
        if info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("checkpoint permissions are too broad")
        with open(path, "rb") as handle:
            payload = json.loads(handle.read().decode("utf-8"))
        if not isinstance(payload, dict) or set(payload) not in (
            self.CHECKPOINT_KEYS, self.HELD_CHECKPOINT_KEYS,
        ):
            raise ValueError("invalid checkpoint fields")
        if payload["version"] != 1:
            raise ValueError("unsupported checkpoint version")
        if payload["owner"] != owner or payload["project"] != project:
            raise ValueError("checkpoint scope mismatch")
        if not isinstance(payload["runs"], list):
            raise ValueError("invalid checkpoint runs")
        if expected_revisions is not None and not isinstance(expected_revisions, dict):
            raise ValueError("expected_revisions must be a mapping")
        staged = []
        seen = set()
        for item in payload["runs"]:
            if not isinstance(item, dict) or set(item) not in (
                self.RUN_KEYS, self.LEGACY_RUN_KEYS, self.SCOPED_RUN_KEYS,
                self.MANAGED_RUN_KEYS, self.FORM_RUN_KEYS, self.NATIVE_RUN_KEYS,
            ):
                raise ValueError("invalid run checkpoint fields")

            run_id = item["run_id"]
            if not isinstance(run_id, str) or not run_id or run_id in seen:
                raise ValueError("invalid or duplicate run id")
            seen.add(run_id)
            if item["owner"] != owner or item["project"] != project:
                raise ValueError("run ownership mismatch")
            revision = item["revision"]
            if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
                raise ValueError("invalid revision")
            if expected_revisions is not None:
                if run_id not in expected_revisions or expected_revisions[run_id] != revision:
                    raise ValueError("stale checkpoint revision")
            existing = self._runs.get(run_id)
            if existing is not None:
                if (existing.owner != owner or existing.project != project
                        or existing.revision != revision):
                    raise ValueError("stale or conflicting run state")
                continue
            budget_data = item["budget"]
            if not isinstance(budget_data, dict) or set(budget_data) != self.BUDGET_KEYS:
                raise ValueError("invalid budget checkpoint fields")
            budget = RunBudget.restore(budget_data, self._clock, expiry_clock=self._expiry_clock)
            if (not preserve_running_states or item.get("evidence") or item.get("process_identity")
                    or item.get("operations")) and budget.state in (ACTIVE, PAUSE_REQUESTED):
                budget.state = UNCERTAIN
            permissions = item["permissions"]
            completed = item["completed_steps"]
            if not isinstance(permissions, list) or any(
                not isinstance(value, str) for value in permissions
            ):
                raise ValueError("invalid checkpoint permissions")
            if not isinstance(completed, list) or any(
                not isinstance(value, str) for value in completed
            ):
                raise ValueError("invalid checkpoint completed steps")
            if len(set(completed)) != len(completed):
                raise ValueError("duplicate completed steps")
            if not isinstance(item["remote"], bool):
                raise ValueError("invalid remote flag")
            if "local_stopped" in item:
                local_stopped = item["local_stopped"]
                if not isinstance(local_stopped, bool):
                    raise ValueError("invalid local stop flag")
            else:
                local_stopped = False
            staged.append(_Run(
                owner, project, run_id, budget, frozenset(permissions),
                item["remote"], revision,
            ))
            staged[-1].completed_steps = set(completed)
            run = staged[-1]
            run.local_stopped = local_stopped
            evidence = item.get("evidence")
            if evidence is not None:
                run.evidence = self._scope_record(evidence)
            identity = item.get("process_identity")
            if identity is not None and (
                not isinstance(identity, list) or len(identity) != 2
                or type(identity[0]) is not int or identity[0] <= 1
                or not isinstance(identity[1], str) or not identity[1]
            ):
                raise ValueError("invalid process identity")
            run.process_identity = identity
            phase = item.get("phase")
            recovery = item.get("recovery")
            if phase is not None:
                if (phase not in ("worker", "verification", "approval")
                        or recovery not in (None, "reconcile_provider", "scope_changed",
                                           "restore_process_binding", "reconcile_operation",
                                           "verify_remote_stop", "verify_local_stop",
                                           "scope_inspector_missing", "authorization_expired",
                                           "native_keeper_unavailable", "native_output_unavailable")):
                    raise ValueError("invalid managed run metadata")
                run.phase = phase
                run.recovery = recovery
            if "native" in item:
                if phase not in ("worker", "verification") or not run.remote:
                    raise ValueError("invalid native phase")
                run.native = self._native_record(item["native"])
                sampled = _finite_number(item["sampled"], "native budget sample")
                if budget_data["state"] in RUNNING:
                    if sampled > budget._last:
                        raise ValueError("native budget clock moved backwards")
                    budget._used = min(budget.limit, budget._used + budget._last - sampled)
                    if budget._used >= budget.limit:
                        budget.state = TIMED_OUT
            if "approval_expires" in item:
                if phase != "approval" or type(item["approval_expired"]) is not bool:
                    raise ValueError("invalid approval checkpoint")
                run.approval_expires = _finite_number(item["approval_expires"], "approval expiry")
                run.approval_expired = item["approval_expired"]
            operations = item.get("operations", {})
            if not isinstance(operations, dict):
                raise ValueError("invalid operations")
            for step, record in operations.items():
                if (not isinstance(record, list) or len(record) != 2
                        or not isinstance(record[0], str) or len(record[0]) != 32
                        or any(c not in "0123456789abcdef" for c in record[0])
                        or record[1] not in ("pending", "completed", "not_applied")
                        or (record[1] == "completed") != (step in run.completed_steps)):
                    raise ValueError("invalid operation record")
            run.operations = operations
        if expected_revisions is not None and set(expected_revisions) != seen:
            raise ValueError("checkpoint revision scope mismatch")
        hold = payload.get("hold")
        if hold is not None:
            if (not isinstance(hold, dict) or set(hold) != {"revision", "held", "pending"}
                    or type(hold["revision"]) is not int or hold["revision"] < 1
                    or type(hold["held"]) is not bool or not isinstance(hold["pending"], list)
                    or any(not isinstance(ident, str) or ident not in seen for ident in hold["pending"])
                    or len(set(hold["pending"])) != len(hold["pending"])
                    or (not hold["held"] and hold["pending"])):
                raise ValueError("invalid scope hold checkpoint")
            self._held[(owner, project)] = hold
        for run in staged:
            existing = self._runs.get(run.run_id)
            if existing is None:
                self._runs[run.run_id] = run
            suffix = run.run_id.rsplit("-", 1)
            if len(suffix) == 2 and suffix[1].isdigit():
                self._next_id = max(self._next_id, int(suffix[1]))
        return [run.run_id for run in staged]

    @_serialized
    def scope_held(self, owner, project):
        hold = self._held.get((owner, project))
        return hold is not None and hold["held"]

    def _write_hold(self, owner, project, *, held, pending):
        key = owner, project
        prior = self._held.get(key, {"revision": 0})
        self._held[key] = {"revision": prior["revision"] + 1, "held": held, "pending": pending}
        if self._checkpoint_directory is not None:
            self.save_checkpoint(self._checkpoint_directory, owner, project)

    @_serialized
    def resume_scope(self, owner, project, revision, *, authorized):
        hold = self._held.get((owner, project))
        if (authorized is not True or not hold or not hold["held"]
                or type(revision) is not int or revision != hold["revision"]):
            return False
        for ident in hold["pending"]:
            run = self._get(owner, project, ident)
            run.budget._sync()
            if run.budget.state not in FINAL:
                return False
        self._write_hold(owner, project, held=False, pending=[])
        return True

    @staticmethod
    def _native_record(value):
        keys = {"operation", "claim", "slot", "authority", "paths", "result_files", "result_output"}
        def is_digest(digest):
            return isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)

        if (not isinstance(value, dict) or set(value) != keys
                or not isinstance(value["operation"], str)
                or not re.fullmatch(r"[0-9a-f]{32}", value["operation"])
                or not is_digest(value["claim"]) or not is_digest(value["authority"])
                or type(value["slot"]) is not int or value["slot"] < 0
                or not isinstance(value["paths"], list)
                or any(not isinstance(row, list) or len(row) != 2 or not is_digest(row[0])
                       or (row[1] is not None and (type(row[1]) is not int or not 0 <= row[1] <= 0o7777))
                       for row in value["paths"])
                or ((value["result_files"] is not None or value["result_output"] is not None)
                    and not all(is_digest(value[key]) for key in ("result_files", "result_output")))):
            raise ValueError("invalid native operation checkpoint")
        return dict(value)

    @_serialized
    def add(self, owner, project, budget, permissions=(), remote=False, *, evidence=None,
            phase=None, native=None):
        if self.scope_held(owner, project):
            raise ScopePaused("owned dispatch is paused")
        if evidence is not None:
            evidence = self._scope_record(evidence)
        if not isinstance(budget, RunBudget):
            raise TypeError("budget must be a RunBudget")
        permissions = frozenset(permissions)
        self._next_id += 1
        run_id = "run-%d" % self._next_id
        self._runs[run_id] = _Run(
            owner, project, run_id, budget, permissions, bool(remote), 1
        )
        run = self._runs[run_id]
        run.evidence = evidence
        run.phase = phase
        if native is not None:
            run.native = self._native_record(native)
        self._persist(run)
        return run_id

    def _get(self, owner, project, run_id):
        run = self._runs.get(run_id)
        if run is None or run.owner != owner or run.project != project:
            return None
        return run

    def revision(self, owner, project, run_id):
        run = self._get(owner, project, run_id)
        return None if run is None else run.revision

    @_serialized
    def pause(self, owner, project, run_id=None):
        runs = [r for r in self._runs.values() if r.owner == owner and r.project == project
                and (run_id is None or r.run_id == run_id)]
        requested = []
        for run in runs:
            if run.budget.state == ACTIVE and run.budget.request_pause() == PAUSE_REQUESTED:
                run.revision += 1
                requested.append(run)
        if self._hold_scope_on_pause and run_id is None and not self.scope_held(owner, project):
            self._write_hold(owner, project, held=True, pending=[
                run.run_id for run in runs if run.budget.state not in FINAL
            ])
        for run in requested:
            process = self._processes.get((owner, project, run.run_id))
            self._persist(run)
            try:
                stopped = (process.stop() is True if process is not None
                           else not run.remote and run.process_identity is None
                           and self._local_stop(run.run_id) is True)
            except Exception:
                stopped = False
            run.local_stopped = stopped and (process is not None or self._local_resume is not None)
            remote_stopped = not run.remote or (process is not None
                and (process.provider_idle(owner) or (
                    process.send_remote("pause", owner)
                    and process.observed_remote("stopped", owner))))
            if stopped and remote_stopped and not self._pending(run):
                run.budget.stop_ack()
            elif run.remote or self._pending(run):
                run.budget.mark_in_flight()
            self._persist(run)
        return {run.run_id: run.budget.state for run in runs}

    @staticmethod
    def _pending(run):
        return any(record[1] == "pending" for record in run.operations.values())

    @_serialized
    def reconcile(self, owner, project, run_id, *, observe_operation=None):
        run = self._get(owner, project, run_id)
        if run is None or run.budget.state not in (PAUSE_REQUESTED, UNCERTAIN, PAUSED):
            return False
        if not self._scope_ok(run):
            return False
        process = self._processes.get((owner, project, run_id))
        if run.process_identity is not None:
            if process is None or not process.observed("stopped"):
                run.recovery = "verify_local_stop" if process else "restore_process_binding"
                return False
            run.local_stopped = True
        if run.remote and (process is None or not (
            process.provider_idle(owner) or process.observed_remote("stopped", owner)
        )):
            run.recovery = "verify_remote_stop"
            return False
        resolved = {}
        for step, (operation_id, status) in run.operations.items():
            if status != "pending":
                continue
            try:
                outcome = observe_operation(operation_id)
            except Exception:
                outcome = None
            if outcome not in ("completed", "not_applied"):
                run.recovery = "reconcile_operation"
                return False
            resolved[step] = [operation_id, outcome]
        run.operations.update(resolved)
        run.completed_steps.update(step for step, row in resolved.items() if row[1] == "completed")
        changed = (run.budget.stop_ack() if run.budget.state == PAUSE_REQUESTED
                   else run.budget.reconcile())
        if changed or resolved:
            run.recovery = None
            run.revision += 1
            self._persist(run)
        return changed

    @_serialized
    def resume(self, owner, project, run_id, revision, permissions, authorization,
               lease_expires):
        run = self._get(owner, project, run_id)
        if run is None or type(revision) is not int or run.revision != revision:
            return False
        try:
            permissions = frozenset(permissions)
        except TypeError:
            return False
        if (permissions != run.permissions or run.budget.state != PAUSED or self._pending(run)
                or not self._scope_ok(run) or not self._allowed(run, "resume")):
            return False
        validation = run.budget._resume_validation(authorization, lease_expires)
        if validation is None:
            return False
        process = self._processes.get((owner, project, run_id))
        if ((run.remote or run.process_identity is not None) and process is None
                or run.local_stopped and process is None and self._local_resume is None):
            return False
        if not run.budget._activate_resume(*validation):
            return False
        run.revision += 1
        self._persist(run)
        try:
            ack = not run.remote or process.provider_idle(owner) or (
                process.send_remote("resume", owner) and process.observed_remote("running", owner)
            )
            if ack and run.local_stopped:
                ack = (process.resume() if process is not None else self._local_resume(run_id)) is True
        except Exception:
            ack = False
        if not ack:
            run.budget.mark_resume_uncertain()
        else:
            run.local_stopped = False
            run.recovery = None
            hold = self._held.get((owner, project))
            if hold and run_id in hold["pending"]:
                pending = [ident for ident in hold["pending"] if ident != run_id]
                self._write_hold(owner, project, held=bool(pending), pending=pending)
        self._persist(run)
        return ack

    def _check_dispatch(self, run):
        run.budget._sync()
        if run.budget.state != ACTIVE or self._pending(run):
            raise ValueError("run is not active or requires operation reconciliation")
        if not run.budget.lease_expires > _finite_number(run.budget._expiry_clock(), "expiry clock"):
            raise ValueError("run lease expired")
        if not self._scope_ok(run) or not self._allowed(run, "dispatch"):
            raise ValueError("run scope or authorization no longer valid")

    def run_step(self, owner, project, run_id, step, action, *, effectful=False):
        with self._lock:
            run = self._get(owner, project, run_id)
            if run is None:
                raise ValueError("run is not active")
            self._check_dispatch(run)
            if step in run.completed_steps:
                return False
            if effectful and self._checkpoint_directory is None:
                raise ValueError("effectful steps require a checkpoint directory")
            prior = run.operations.get(step)
            operation_id = prior[0] if prior else uuid4().hex
            run.operations[step] = [operation_id, "pending"]
            self._persist(run)
        try:
            if effectful:
                action(operation_id)
            else:
                action()
        except BaseException:
            with self._lock:
                if run.budget.mark_resume_uncertain():
                    run.revision += 1
                self._persist(run)
            raise
        with self._lock:
            run.operations[step][1] = "completed"
            run.completed_steps.add(step)
            self._persist(run)
        return True

    @_serialized
    def approval_checkpoint(self, owner, project, evidence):
        """Find a process-free approval, distinguishing absence from changed scope."""
        evidence = self._scope_record(evidence)
        matches = [
            run for run in self._runs.values()
            if run.owner == owner and run.project == project and run.phase == "approval"
            and run.evidence is not None and run.evidence["task"] == evidence["task"]
        ]
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError("no unique verified owned approval checkpoint")
        run = matches[0]
        if (run.evidence != evidence or run.process_identity is not None
                or run.remote or self._pending(run)):
            raise ValueError("verified owned approval scope changed or requires reconciliation")
        if run.budget.state == COMPLETED and "verified" not in run.completed_steps:
            raise ValueError("completed approval has no verified result")
        return run.run_id, run.budget.state

    @_serialized
    def approval_form(self, owner, project, run_id, *, expires=None):
        """Persist a pending form's wall-clock deadline or its observed expiry."""
        run = self._get(owner, project, run_id)
        if run is None or run.phase != "approval":
            raise ValueError("approval ownership mismatch")
        if expires is None:
            if run.approval_expires is None:
                raise ValueError("an approval form has not opened")
            run.approval_expired = True
        else:
            self._check_dispatch(run)
            run.approval_expires = _finite_number(expires, "approval expiry")
            run.approval_expired = False
        self._persist(run)

    @_serialized
    def observe(self, owner, project, run_id):
        """Read the active-time and wall-clock state of a single owned run."""
        run = self._get(owner, project, run_id)
        if run is None:
            raise ValueError("run ownership mismatch")
        run.budget._sync()
        return run.budget.state, run.budget.remaining(), run.budget.lease_expires

    @_serialized
    def interrupt(self, owner, project, run_id, *, recovery):
        run = self._get(owner, project, run_id)
        if run is None:
            raise ValueError("run ownership mismatch")
        if run.budget.mark_resume_uncertain():
            run.revision += 1
        run.recovery = recovery
        self._persist(run)

    @_serialized
    def finish(self, owner, project, run_id, *, step=None, cancelled=False,
               recovery=None, result_files=None, result_output=None):
        """Record one terminal local result without changing a final disposition."""
        run = self._get(owner, project, run_id)
        if run is None:
            raise ValueError("run ownership mismatch")
        state = run.budget.cancel() if cancelled else run.budget.complete()
        if state == COMPLETED and step is not None:
            run.completed_steps.add(step)
        if result_files is not None and state == COMPLETED:
            run.native = self._native_record(dict(
                run.native, result_files=result_files, result_output=result_output,
            ))
            run.recovery = None
        if recovery is not None:
            run.recovery = recovery
        self._persist(run)
        return state

    @_serialized
    def summary(self, owner, project):
        counts = {}
        runs = []
        for run in self._runs.values():
            if run.owner != owner or run.project != project:
                continue
            run.budget._sync()
            state = run.budget.state
            counts[state] = counts.get(state, 0) + 1
            values = {
                "run_id": run.run_id,
                "state": state,
                "remaining": run.budget.remaining(),
                "revision": run.revision,
                "completed_steps": len(run.completed_steps),
            }
            runs.append({key: values[key] for key in self.SUMMARY_FIELDS})
        return {"runs": runs, "counts": dict(sorted(counts.items()))}

    @_serialized
    def control_summary(self, owner, project):
        summary = self.summary(owner, project)
        hold = self._held.get((owner, project))
        if hold is not None:
            summary["hold"] = dict(hold)
        for row in summary["runs"]:
            run = self._get(owner, project, row["run_id"])
            recovery = run.recovery
            if run.budget.state not in FINAL and recovery is None:
                if run.process_identity and (owner, project, run.run_id) not in self._processes:
                    recovery = "restore_process_binding"
                elif run.budget.state in (UNCERTAIN, PAUSE_REQUESTED) or not run.budget._reconciled:
                    recovery = "reconcile"
                elif run.budget.state == PAUSED:
                    recovery = "resume"
            row["recovery"] = recovery
            if run.native is not None:
                row["operation"] = run.native["operation"]
                instructions = {
                    "reconcile_provider": "Check the provider for this operation, then reopen the same approved plan",
                    "verify_remote_stop": "Wait for authoritative provider status, then reconcile this run",
                    "restore_process_binding": "Reopen the same approved plan to attach the original keeper",
                    "native_keeper_unavailable": "Recover the original keeper or retain this blocked claim",
                    "native_output_unavailable": "Inspect the original output and effects before any new dispatch",
                    "scope_changed": "Restore or review the approved scope before resuming",
                    "provider_authorization_unavailable": "Recheck the original provider credential and spending grant",
                    "resume": "Resume this run using its current revision",
                    "authorization_expired": "Recheck the original authorization and retain the held claim",
                }
                if row["state"] in (CANCELLED, TIMED_OUT):
                    row["next_action"] = "Inspect outstanding provider effects; this run is final"
                else:
                    row["next_action"] = instructions.get(recovery)
            if run.phase is not None:
                row["phase"] = run.phase
            if run.approval_expires is not None and run.budget.state not in (COMPLETED, CANCELLED):
                expired = (run.approval_expired
                           or run.approval_expires <= run.budget._expiry_clock())
                row["approval"] = {"state": "expired" if expired else "pending",
                                   "expires_at": run.approval_expires}
        return summary

    def run_permissions(self, owner, project, run_id):
        run = self._get(owner, project, run_id)
        return None if run is None else sorted(run.permissions)


def serve_control(supervisor, directory, owner, project, grant, *, scope_grant=None, prepare=None):
    """Return a context manager serving one fixed owner/project on a private socket.

    grant(run_id) returns live (permissions, generation, expiry), never client input.
    """
    from contextlib import contextmanager
    import errno
    import fcntl
    import socket
    import socketserver
    from threading import Thread

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(5)
            try:
                request = json.loads(self.rfile.readline(4096))
                action, run_id = request.get("action"), request.get("run_id")
                if request.get("project") != project or (run_id is not None and not isinstance(run_id, str)):
                    raise ValueError("run ownership mismatch")
                with supervisor._lock:
                    if action == "pause":
                        result = supervisor.pause(owner, project, run_id)
                        if run_id is not None and not result:
                            raise ValueError("run ownership mismatch")
                    elif action == "resume":
                        if supervisor._get(owner, project, run_id) is None:
                            raise ValueError("run ownership mismatch")
                        authorization = grant(run_id)
                        if not authorization or not supervisor.resume(
                            owner, project, run_id, request.get("revision"), *authorization,
                        ):
                            raise ValueError("resume rejected")
                    elif action == "resume-all":
                        if run_id is not None or not supervisor.resume_scope(
                            owner, project, request.get("revision"),
                            authorized=scope_grant is not None and scope_grant() is True,
                        ):
                            raise ValueError("scope resume rejected")
                    elif action == "reconcile":
                        if supervisor._get(owner, project, run_id) is None:
                            raise ValueError("run ownership mismatch")
                        supervisor.reconcile(owner, project, run_id)
                    elif action != "status":
                        raise ValueError("invalid control action")
                    summary = supervisor.control_summary(owner, project)
                reply = {"summary": summary}
            except ValueError as error:
                reply = {"error": str(error)}
            except Exception:
                reply = {"error": "control unavailable"}
            self.wfile.write((json.dumps(reply) + "\n").encode())

    @contextmanager
    def listen():
        supervisor._ensure_private_directory(directory, create=True)
        path = os.path.join(directory, "run-pause.sock")
        lock_path = os.path.join(directory, "run-pause.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            lock = os.fstat(fd)
            if (not stat.S_ISREG(lock.st_mode) or lock.st_uid != os.geteuid()
                    or lock.st_nlink != 1 or lock.st_mode & 0o077):
                raise ValueError("invalid owned run control lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("owned run control already has a supervisor") from None
            if os.path.lexists(path):
                previous = os.lstat(path)
                if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.geteuid():
                    raise ValueError("invalid owned run control socket")
                with socket.socket(socket.AF_UNIX) as probe:
                    probe.settimeout(0.2)
                    if probe.connect_ex(path) != errno.ECONNREFUSED:
                        raise ValueError("owned run control socket is already in use")
                os.unlink(path)
            if prepare is not None:
                prepare()
            with socketserver.UnixStreamServer(path, Handler) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                try:
                    os.chmod(path, 0o600)
                    thread.start()
                    try:
                        yield path
                    finally:
                        server.shutdown()
                        thread.join()
                finally:
                    os.unlink(path)
        finally:
            os.close(fd)
    return listen()


def _run_pause_cli(argv, clock=None, local_stop=None, stdout=None, stderr=None,
                   local_resume=None):
    """Run explicit owned pause/resume/status operations on a private checkpoint."""
    import argparse
    import sys
    import time

    parser = argparse.ArgumentParser(prog="run_pause")
    parser.add_argument("--directory", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--managed-status", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    pause_parser = sub.add_parser("pause")
    pause_parser.add_argument("--run-id")
    reconcile_parser = sub.add_parser("reconcile")
    reconcile_parser.add_argument("--run-id", required=True)
    resume_parser = sub.add_parser("resume")
    resume_parser.add_argument("--run-id", required=True)
    resume_parser.add_argument("--revision", required=True, type=int)
    resume_parser.add_argument("--permissions", nargs="+", required=True)
    resume_parser.add_argument("--authorization", required=True, type=float)
    resume_parser.add_argument("--lease-expires", required=True, type=float)
    resume_parser.add_argument("--reconcile", action="store_true")
    args = parser.parse_args(argv)
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    clock = clock if clock is not None else time.monotonic
    local_stop = local_stop if local_stop is not None else (lambda run_id: False)
    if not callable(clock) or not callable(local_stop):
        raise ValueError("clock and local_stop must be callable")
    if local_resume is not None and not callable(local_resume):
        raise ValueError("local_resume must be callable")
    if args.managed_status and args.command != "status":
        parser.error("--managed-status is read-only")
    supervisor = RunSupervisor(clock, local_stop, local_resume,
                               expiry_clock=time.time if args.managed_status else None)
    try:
        # Control never dispatches run steps, so it can inspect and pause a
        # checkpointed active run without first treating it as interrupted.
        supervisor.load_checkpoint(
            args.directory, args.owner, args.project,
            preserve_running_states=not args.managed_status,
        )
    except ValueError as error:
        print(str(error), file=err)
        return 1
    if args.command == "status":
        report = ({"summary": supervisor.control_summary(args.owner, args.project)}
                  if args.managed_status else supervisor.summary(args.owner, args.project))
        print(json.dumps(report, sort_keys=True), file=out)
        return 0
    if args.command == "pause":
        result = supervisor.pause(args.owner, args.project, args.run_id)
        if args.run_id is not None and args.run_id not in result:
            print("run ownership mismatch", file=err)
            return 1
        supervisor.save_checkpoint(args.directory, args.owner, args.project)
        print(json.dumps(result, sort_keys=True), file=out)
        return 0
    if supervisor._get(args.owner, args.project, args.run_id) is None:
        print("run ownership mismatch", file=err)
        return 1
    if args.command == "reconcile":
        changed = supervisor.reconcile(args.owner, args.project, args.run_id)
        supervisor.save_checkpoint(args.directory, args.owner, args.project)
        print(json.dumps({"reconciled": changed}, sort_keys=True), file=out)
        return 0 if changed else 1
    if args.command == "resume":
        if args.reconcile and supervisor.revision(
            args.owner, args.project, args.run_id
        ) == args.revision:
            if supervisor.reconcile(args.owner, args.project, args.run_id):
                args.revision = supervisor.revision(
                    args.owner, args.project, args.run_id
                )
        if not supervisor.resume(
            args.owner, args.project, args.run_id, args.revision,
            args.permissions, args.authorization, args.lease_expires,
        ):
            # A failed local resume acknowledgement leaves an uncertain run;
            # persist it so a restart cannot bypass reconciliation.
            if supervisor.revision(args.owner, args.project, args.run_id) != args.revision and any(
                row["run_id"] == args.run_id and row["state"] == UNCERTAIN
                for row in supervisor.summary(args.owner, args.project)["runs"]
            ):
                supervisor.save_checkpoint(args.directory, args.owner, args.project)
            print("resume rejected", file=err)
            return 1
        supervisor.save_checkpoint(args.directory, args.owner, args.project)
        print(json.dumps(supervisor.summary(args.owner, args.project), sort_keys=True), file=out)
        return 0
    return 1


def run_cli(argv, clock=None, local_stop=None, stdout=None, stderr=None,
            local_resume=None):
    """Return nonzero instead of raising for rejected or invalid control operations."""
    import argparse
    import sys
    err = stderr if stderr is not None else sys.stderr
    try:
        from contextlib import redirect_stderr
        with redirect_stderr(err):
            return _run_pause_cli(
                argv, clock, local_stop, stdout, stderr, local_resume
            )
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else 1
    except (ValueError, OSError, argparse.ArgumentError) as error:
        print(str(error), file=err)
        return 1


if __name__ == "__main__":
    raise SystemExit(run_cli(__import__("sys").argv[1:]))
