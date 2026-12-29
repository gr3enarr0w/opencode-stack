"""Pure-Python active-time budget with pause, resume, and recovery semantics."""

import math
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

    def resume(self, authorization, lease_expires):
        try:
            authorization = _finite_number(authorization, "authorization")
            lease_expires = _finite_number(lease_expires, "lease_expires")
        except ValueError:
            return False
        now = self._sync()
        if now is None:
            now = _finite_number(self._clock(), "clock")
        if self.state == ACTIVE:
            return self.lease_expires > now
        if self.state != PAUSED or not self._reconciled:
            return False
        if authorization <= self._authorization or lease_expires <= now:
            return False
        self._authorization = authorization
        self.lease_expires = lease_expires
        self._last = now
        self.state = ACTIVE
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
        self.completed_steps = set()


class RunSupervisor:
    """Supervises owned run budgets without signalling processes directly."""

    SUMMARY_FIELDS = ("run_id", "state", "remaining", "revision", "completed_steps")

    def __init__(self, clock, local_stop):
        if not callable(local_stop):
            raise ValueError("local_stop must be callable")
        self._clock = clock
        self._local_stop = local_stop
        self._runs = {}
        self._next_id = 0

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
                    run.budget.mark_in_flight()
                else:
                    run.stop_issued = True
                    try:
                        ack = self._local_stop(run.run_id) is True
                    except Exception:
                        ack = False
                    if ack:
                        run.budget.stop_ack()
            if run.budget.state != before:
                run.revision += 1
            result[run.run_id] = run.budget.state
        return result

    def reconcile(self, owner, project, run_id):
        run = self._get(owner, project, run_id)
        if run is None or run.budget.state != UNCERTAIN:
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
        if run.budget.state != PAUSED:
            return False
        if not run.budget.resume(authorization, lease_expires):
            return False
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
