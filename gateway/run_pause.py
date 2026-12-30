"""Pure-Python active-time budget with pause, resume, and recovery semantics."""

import json
import math
import os
import signal
import stat
import subprocess
import tempfile
import time
from numbers import Real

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

    def __init__(self, limit, clock, lease_expires, authorization=0):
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
        if self.state == ACTIVE:
            if self.lease_expires > now:
                return authorization, lease_expires, now
            return None
        if self.state != PAUSED or not self._reconciled:
            return None
        if authorization <= self._authorization or lease_expires <= now:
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
    def restore(cls, checkpoint, clock):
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
        budget = cls(limit, clock, lease_expires, authorization)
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
                 remote_send=None):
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

    def _members(self):
        rows = self._rows()
        if rows is None or self.pgid not in rows:
            return None
        if self.pid not in rows:
            return None
        leader_group, _, leader_uid = rows[self.pid]
        if (leader_group != self.pgid or leader_uid != os.geteuid()
                or self._identity(self.pid) != self.expected_start):
            return None
        members = [
            (pid, state) for pid, (group, state, uid) in rows.items()
            if group == self.pgid and not state.startswith("Z") and "X" not in state
            and uid == leader_uid
        ]
        return members or None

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
        self.stop_issued = False
        self.local_stopped = False
        self.completed_steps = set()


class RunSupervisor:
    """Supervises owned run budgets without signalling processes directly."""

    SUMMARY_FIELDS = ("run_id", "state", "remaining", "revision", "completed_steps")

    def __init__(self, clock, local_stop, local_resume=None):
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

    def bind_process(self, owner, project, run_id, process):
        """Bind one run to an already ownership-verified OwnedProcess."""
        if not isinstance(process, OwnedProcess):
            raise ValueError("process must be an OwnedProcess")
        run = self._get(owner, project, run_id)
        if run is None or (run.remote and run.owner != process.owner_id):
            raise ValueError("run ownership mismatch")
        self._processes[(owner, project, run_id)] = process

    def start_process(self, owner, project, run_id, command, remote_send=None,
                      *, cwd=None, env=None, stdin=None, stdout=None,
                      stderr=None):
        """Start and bind a supervised child group without caller-supplied PIDs."""
        run = self._get(owner, project, run_id)
        if run is None:
            raise ValueError("run ownership mismatch")
        key = (owner, project, run_id)
        if key in self._bindings:
            raise ValueError("run already has a supervised process")
        owner_id = run.owner if run.remote else None
        process_handle, process = OwnedProcess.start_group(
            command, remote_send=remote_send, owner_id=owner_id, cwd=cwd,
            env=env, stdin=stdin, stdout=stdout, stderr=stderr,
        )
        self._bindings[key] = process_handle
        self._processes[key] = process
        return process_handle

    def close_process(self, owner, project, run_id, timeout=5):
        """Stop and reap a child started by this supervisor."""
        key = (owner, project, run_id)
        handle = self._bindings.pop(key, None)
        self._processes.pop(key, None)
        if handle is None:
            return False
        if handle.poll() is None:
            try:
                os.killpg(handle.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                handle.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                handle.kill()
                handle.wait(timeout=timeout)
        return True

    CHECKPOINT_KEYS = frozenset(("version", "owner", "project", "runs"))
    RUN_KEYS = frozenset((
        "run_id", "owner", "project", "budget", "permissions", "remote",
        "revision", "completed_steps", "local_stopped",
    ))
    LEGACY_RUN_KEYS = RUN_KEYS - frozenset(("local_stopped",))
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
            })
        payload = {
            "version": 1,
            "owner": owner,
            "project": project,
            "runs": runs,
        }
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
        if info.st_mode & 0o077:
            raise ValueError("checkpoint permissions are too broad")
        with open(path, "rb") as handle:
            payload = json.loads(handle.read().decode("utf-8"))
        if not isinstance(payload, dict) or set(payload) != self.CHECKPOINT_KEYS:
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
                self.RUN_KEYS, self.LEGACY_RUN_KEYS,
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
            budget = RunBudget.restore(budget_data, self._clock)
            if not preserve_running_states and budget.state in (ACTIVE, PAUSE_REQUESTED):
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
            staged[-1].local_stopped = local_stopped
        if expected_revisions is not None and set(expected_revisions) != seen:
            raise ValueError("checkpoint revision scope mismatch")
        for run in staged:
            existing = self._runs.get(run.run_id)
            if existing is None:
                self._runs[run.run_id] = run
            suffix = run.run_id.rsplit("-", 1)
            if len(suffix) == 2 and suffix[1].isdigit():
                self._next_id = max(self._next_id, int(suffix[1]))
        return [run.run_id for run in staged]

    def add(self, owner, project, budget, permissions=(), remote=False):
        if not isinstance(budget, RunBudget):
            raise TypeError("budget must be a RunBudget")
        permissions = frozenset(permissions)
        self._next_id += 1
        run_id = "run-%d" % self._next_id
        self._runs[run_id] = _Run(
            owner, project, run_id, budget, permissions, bool(remote), 1
        )
        return run_id

    def _get(self, owner, project, run_id):
        run = self._runs.get(run_id)
        if run is None or run.owner != owner or run.project != project:
            return None
        return run

    def revision(self, owner, project, run_id):
        run = self._get(owner, project, run_id)
        return None if run is None else run.revision

    def pause(self, owner, project, run_id=None):
        if run_id is not None:
            run = self._get(owner, project, run_id)
            runs = [] if run is None else [run]
        else:
            runs = [
                run for run in self._runs.values()
                if run.owner == owner and run.project == project
            ]
        result = {}
        for run in runs:
            before = run.budget.state
            if before == ACTIVE:
                run.budget.request_pause()
                if run.remote:
                    # Send at most one ownership-bound pause request. Only an
                    # exact acknowledgment confirms the stop; anything else
                    # leaves an uncertain in-flight operation for reconciliation.
                    process = self._processes.get((owner, project, run.run_id))
                    try:
                        ack = process is not None and process.send_remote(
                            "pause", run.owner
                        ) is True
                    except Exception:
                        ack = False
                    if ack:
                        run.budget.stop_ack()
                    else:
                        run.budget.mark_in_flight()
                else:
                    run.stop_issued = True
                    process = self._processes.get((owner, project, run.run_id))
                    try:
                        if process is not None:
                            ack = process.stop() is True
                        else:
                            ack = self._local_stop(run.run_id) is True
                    except Exception:
                        ack = False
                    if ack:
                        if run.budget.stop_ack():
                            run.local_stopped = process is not None or self._local_resume is not None
            if run.budget.state != before:
                run.revision += 1
            result[run.run_id] = run.budget.state
        return result

    def reconcile(self, owner, project, run_id):
        run = self._get(owner, project, run_id)
        if run is None or run.budget.state not in (UNCERTAIN, PAUSED):
            return False
        if run.budget.reconcile():
            run.revision += 1
            return True
        return False

    def resume(self, owner, project, run_id, revision, permissions, authorization,
               lease_expires):
        run = self._get(owner, project, run_id)
        if run is None or run.revision != revision:
            return False
        try:
            permissions = frozenset(permissions)
        except TypeError:
            return False
        if permissions != run.permissions:
            return False
        if run.budget.state != PAUSED or not run.budget._reconciled:
            return False
        validation = run.budget._resume_validation(authorization, lease_expires)
        if validation is None:
            return False
        process = self._processes.get((owner, project, run_id))
        if run.local_stopped and (run.remote or (process is None and self._local_resume is None)):
            return False
        if run.remote:
            if process is None:
                return False
            authorization, lease_expires, now = validation
            if not run.budget._activate_resume(authorization, lease_expires, now):
                return False
            try:
                ack = process.send_remote("resume", run.owner) is True
            except Exception:
                ack = False
            if not ack:
                run.budget.mark_resume_uncertain()
                run.revision += 1
                return False
            run.revision += 1
            return True
        if not run.local_stopped:
            if not run.budget.resume(authorization, lease_expires):
                return False
            run.revision += 1
            return True
        authorization, lease_expires, now = validation
        if not run.budget._activate_resume(authorization, lease_expires, now):
            return False
        try:
            if process is not None:
                ack = process.resume() is True
            else:
                ack = self._local_resume(run.run_id) is True
        except Exception:
            ack = False
        if not ack:
            run.local_stopped = True
            run.budget.mark_resume_uncertain()
            run.revision += 1
            return False
        run.local_stopped = False
        run.revision += 1
        return True

    def run_step(self, owner, project, run_id, step, action):
        run = self._get(owner, project, run_id)
        if run is None:
            raise ValueError("run is not active")
        now = run.budget._sync()
        if run.budget.state != ACTIVE:
            raise ValueError("run is not active")
        if now is None or not run.budget.lease_expires > now:
            raise ValueError("run lease expired")
        if step in run.completed_steps:
            return False
        action()
        run.completed_steps.add(step)
        return True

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

    def run_permissions(self, owner, project, run_id):
        run = self._get(owner, project, run_id)
        return None if run is None else sorted(run.permissions)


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
    supervisor = RunSupervisor(clock, local_stop, local_resume)
    try:
        # Control never dispatches run steps, so it can inspect and pause a
        # checkpointed active run without first treating it as interrupted.
        supervisor.load_checkpoint(
            args.directory, args.owner, args.project,
            preserve_running_states=True,
        )
    except ValueError as error:
        print(str(error), file=err)
        return 1
    if args.command == "status":
        print(json.dumps(supervisor.summary(args.owner, args.project), sort_keys=True), file=out)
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
