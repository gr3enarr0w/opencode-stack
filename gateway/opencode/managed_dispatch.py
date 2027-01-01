"""Owner-scoped supervision for opted-in native Orchestrator dispatch."""

import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import signal
import subprocess
import tempfile
from contextlib import contextmanager
from threading import Event, current_thread, main_thread
import time

from delivery_revision import derive_revision_digest
from run_pause import (
    ACTIVE, CANCELLED, COMPLETED, FINAL, PAUSED, PAUSE_REQUESTED, TIMED_OUT,
    UNCERTAIN, RunBudget, RunSupervisor, ScopePaused, serve_control,
)

_UNBOUNDED_LEASE = 253402300799.0
_POLL = 0.05
_PROCESS_POLL = 0.2


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class DispatchUncertain(ValueError):
    """A provider may still be active, so the dispatcher must retain its claim."""


class DispatchCancelled(ValueError):
    """Explicit cancellation is final."""


class ManagedDispatch:
    def __init__(self, project, socket_path, *, clock=time.monotonic, wall_clock=time.time,
                 provider_idle=None):
        self.project = project.resolve(strict=True)
        self.owner = pwd.getpwuid(os.getuid()).pw_name
        self.scope = self.owner, str(self.project)
        self.socket_path = Path(socket_path)
        self.directory = self.socket_path.parent
        if (not self.socket_path.is_absolute() or self.socket_path.name != "run-pause.sock"
                or self.directory.resolve() != self.directory
                or self.project == self.directory or self.project in self.directory.parents):
            raise ValueError("owned run socket must be in a canonical private directory outside the project")
        self.supervisor = RunSupervisor(
            clock, lambda _: True, local_resume=lambda _: True,
            expiry_clock=wall_clock, inspect_scope=self._inspect_scope,
            authorize=self._authorize, checkpoint_directory=self.directory,
            hold_scope_on_pause=True,
        )
        self.clock = clock
        self.wall_clock = wall_clock
        self.provider_idle = provider_idle
        self.cancelled = Event()
        self.scopes = {}
        self.authority = {}

    @contextmanager
    def listen(self, *, restore_approvals=False):
        self.supervisor._ensure_private_directory(self.directory)
        checkpoint = self.supervisor._checkpoint_path(self.directory, *self.scope)
        authorized_scope = self._authorization_digest()

        def scope_grant():
            return (not self.cancelled.is_set() and self._lease() > self.wall_clock()
                    and authorized_scope == self._authorization_digest())

        def prepare():
            if os.path.lexists(checkpoint):
                self.supervisor.load_checkpoint(self.directory, *self.scope)
            if not restore_approvals:
                self.require_reconciled()

        with serve_control(
            self.supervisor, self.directory, *self.scope, self._grant,
            scope_grant=scope_grant, prepare=prepare,
        ):
            old_handler = None
            if current_thread() is main_thread():
                old_handler = signal.signal(signal.SIGTERM, lambda *_: self.cancelled.set())
            try:
                yield self
            finally:
                if old_handler is not None:
                    signal.signal(signal.SIGTERM, old_handler)

    def require_reconciled(self):
        if any(row["state"] not in FINAL or row["recovery"] == "reconcile_provider"
               for row in self.supervisor.control_summary(*self.scope)["runs"]):
            raise DispatchUncertain("an interrupted owned run requires reconciliation before dispatch")

    def _authorization_paths(self):
        options = os.environ
        default_config = Path(options.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"
        default_data = Path(options.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "opencode"
        return [
            options.get("OPENCODE_CONFIG"), options.get("OPENCODE_CONFIG_DIR"),
            default_config / "opencode.json", default_config / "opencode.jsonc",
            default_data / "auth.json", self.project / "AGENTS.md",
            self.project / "opencode.json", self.project / "opencode.jsonc",
        ]
    def _authorization_digest(self):
        value = []
        for raw in self._authorization_paths():
            if raw is None:
                continue
            path = Path(raw)
            if path.is_file():
                value.append((str(path), hashlib.sha256(path.read_bytes()).hexdigest()))
            elif path.is_dir():
                value.append((str(path), path.stat().st_ino))
            else:
                value.append((str(path), None))
        return _digest(value)

    def _authorization_revision(self):
        # Persist metadata only. The same-process authorization digest can
        # inspect credentials, but checkpoint identifiers never include them.
        revisions = []
        for raw in self._authorization_paths():
            if raw is None:
                continue
            path = Path(raw)
            try:
                info = path.stat()
            except FileNotFoundError:
                revisions.append((str(path), None))
            else:
                revisions.append((str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        return _digest(revisions)

    def _lease(self):
        raw = os.environ.get("OPENCODE_RUN_PAUSE_LEASE_EXPIRES")
        if raw is None:
            return _UNBOUNDED_LEASE
        try:
            expiry = float(raw)
        except ValueError:
            expiry = 0
        if not math.isfinite(expiry) or expiry <= self.wall_clock():
            raise ValueError("owned run authorization expired")
        return expiry

    def _authorize(self, _owner, _project, run_id, _action):
        return (not self.cancelled.is_set() and self._lease() > self.wall_clock()
                and self.authority.get(run_id) == self._authorization_digest())

    def _grant(self, run_id):
        if not self._authorize(*self.scope, run_id, "resume"):
            return None
        _state, _remaining, expiry = self.supervisor.observe(*self.scope, run_id)
        if expiry <= self.wall_clock():
            return None
        return (
            self.supervisor.run_permissions(*self.scope, run_id),
            self.supervisor.revision(*self.scope, run_id) + 1,
            min(expiry, self._lease()),
        )

    def _worktree(self):
        st = self.project.stat()
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "rev-parse", "--show-toplevel", "HEAD", "--symbolic-full-name", "HEAD"],
            cwd=self.project, env=env, text=True, capture_output=True, timeout=5,
        )
        if result.returncode:
            raise ValueError("cannot verify the owned run worktree")
        return _digest([str(self.project), st.st_dev, st.st_ino, result.stdout])

    def _evidence(self, item, phase, payload):
        paths = sorted(set(item["reads"] + item["writes"]))
        revision = derive_revision_digest(self.project, paths)
        if phase == "approval" and isinstance(payload, dict) and revision != payload["verified"]["revision"]:
            raise DispatchUncertain("verified approval files changed")
        return {
            "task": _digest([item["id"], phase, payload]),
            "worktree": self._worktree(),
            "files": revision,
            "dependencies": _digest(item.get("depends_on", [])),
            "verification": _digest([
                item["criteria"], self._authorization_revision() if phase == "approval" else None,
            ]),
        }

    def _inspect_scope(self, _owner, _project, run_id):
        return self._evidence(*self.scopes[run_id])

    def wait_dispatch(self):
        while self.supervisor.scope_held(*self.scope):
            if self.cancelled.wait(_POLL):
                raise DispatchCancelled("owned dispatch cancelled")
        if self.cancelled.is_set():
            raise DispatchCancelled("owned dispatch cancelled")

    def _open(self, item, phase, payload, timeout, *, start=None, paused=False):
        while not self.cancelled.is_set():
            # Scope admission and claim registration must be atomic with pause.
            with self.supervisor._lock:
                try:
                    if self.supervisor.scope_held(*self.scope):
                        raise ScopePaused("owned dispatch is paused")
                    evidence = self._evidence(item, phase, payload)
                    authority = self._authorization_digest()
                    budget = RunBudget(timeout, self.clock, self._lease(),
                                       expiry_clock=self.wall_clock)
                    if paused:
                        budget.request_pause()
                        budget.stop_ack()
                    run_id = self.supervisor.add(
                        *self.scope, budget, (phase,), start is not None,
                        evidence=evidence, phase=phase,
                    )
                    self.scopes[run_id] = item, phase, payload
                    self.authority[run_id] = authority
                    if start is None:
                        return run_id, None
                    try:
                        return run_id, start(run_id)
                    except (ValueError, OSError) as exc:
                        self.supervisor.finish(*self.scope, run_id, cancelled=True)
                        raise DispatchCancelled("owned subprocess could not start") from exc
                except ScopePaused:
                    pass
            self.cancelled.wait(_POLL)
        raise DispatchCancelled("owned dispatch cancelled")

    def _wait_until_active(self, run_id, *, approval=False):
        while True:
            if self.cancelled.is_set():
                raise DispatchCancelled("owned dispatch cancelled")
            state, _remaining, expiry = self.supervisor.observe(*self.scope, run_id)
            if state == TIMED_OUT:
                raise subprocess.TimeoutExpired("owned OpenCode run", 0)
            if expiry <= self.wall_clock():
                if approval:
                    raise DispatchUncertain("approval authority expired; the verified checkpoint is held")
                raise DispatchCancelled("owned run authorization expired")
            if state == ACTIVE:
                return
            if state not in (PAUSED, PAUSE_REQUESTED, UNCERTAIN):
                raise DispatchCancelled("owned dispatch is final")
            self.cancelled.wait(_POLL)

    def run(self, item, phase, command, cwd, env, timeout, decode, *, known_errors=()):
        # The parent OpenCode server exposes the controls; subprocess profiles
        # must not compete for the same listening socket.
        env = {key: value for key, value in env.items()
               if key != "OPENCODE_RUN_PAUSE_SOCKET"}
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stdout, \
                tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stderr:
            def start(run_id):
                return self.supervisor.start_process(
                    *self.scope, run_id, command, cwd=cwd, env=env,
                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                    provider_idle=self.provider_idle,
                )

            run_id, handle = self._open(item, phase, command[-1], timeout, start=start)
            try:
                while not self.supervisor.process_drained(*self.scope, run_id):
                    self._wait_until_active(run_id)
                    self.cancelled.wait(_PROCESS_POLL)
                self._wait_until_active(run_id)
            except (DispatchCancelled, subprocess.TimeoutExpired) as exc:
                state, _, _ = self.supervisor.observe(*self.scope, run_id)
                # Cancellation cannot make a remote effect safe to replay.
                self.supervisor.finish(
                    *self.scope, run_id, cancelled=True, recovery="reconcile_provider",
                )
                self._close_process(run_id, force=True)
                if state == TIMED_OUT:
                    raise DispatchUncertain("owned active-time budget expired; reconcile the provider") from exc
                raise
            self._close_process(run_id)
            stdout.seek(0)
            stderr.seek(0)
            result = subprocess.CompletedProcess(command, handle.returncode,
                                                 stdout.read(), stderr.read())
            try:
                decoded = decode(result)
            except known_errors:
                self.supervisor.finish(*self.scope, run_id, step="native-exit")
                raise
            except ValueError as exc:
                self.supervisor.interrupt(*self.scope, run_id, recovery="reconcile_provider")
                raise DispatchUncertain("native result unconfirmed; reconcile before retrying") from exc
            self.supervisor.finish(*self.scope, run_id, step="native-exit")
            return decoded

    def _close_process(self, run_id, *, force=False):
        try:
            self.supervisor.close_process(*self.scope, run_id, force=force)
        except (ValueError, subprocess.TimeoutExpired) as exc:
            self.supervisor.interrupt(*self.scope, run_id, recovery="reconcile_provider")
            raise DispatchUncertain("owned process group was not reconciled") from exc

    def approval(self, item, observations, action, *, binding=None, restoring=False):
        payload = observations if binding is None else binding
        if restoring:
            evidence = self._evidence(item, "approval", payload)
            with self.supervisor._lock:
                checkpoint = self.supervisor.approval_checkpoint(*self.scope, evidence)
                if checkpoint is not None:
                    run_id, state = checkpoint
                    if state == COMPLETED:
                        return "accepted"
                    if state == CANCELLED:
                        return "rejected"
                    if state == TIMED_OUT:
                        raise DispatchUncertain("owned approval active-time budget expired; the verified checkpoint is held")
                    if state != PAUSED:
                        raise DispatchUncertain("approval pause was not confirmed before the dispatcher stopped")
                    self.scopes[run_id] = item, "approval", payload
                    self.authority[run_id] = self._authorization_digest()
                    if not self.supervisor.reconcile(*self.scope, run_id):
                        raise DispatchUncertain("the approval checkpoint could not be reconciled")
            if checkpoint is None:
                # The exact GSD verification was saved before a local approval
                # could open. No previous run or native approval can be reused.
                self.require_reconciled()
                run_id, _ = self._open(item, "approval", payload, 180, paused=True)
        else:
            run_id, _ = self._open(item, "approval", payload, 180)
        try:
            while True:
                self._wait_until_active(run_id, approval=True)
                with self.supervisor._lock:
                    if self.supervisor.observe(*self.scope, run_id)[0] != ACTIVE:
                        continue
                    expires = self.wall_clock() + 180
                    try:
                        self.supervisor.approval_form(*self.scope, run_id, expires=expires)
                    except ValueError as exc:
                        raise DispatchUncertain("verified approval scope or authorization changed") from exc
                result = action()
                verdict = result.strip().lower() if isinstance(result, str) else "unavailable"
                if verdict in ("rejected", "cancelled"):
                    self.supervisor.finish(*self.scope, run_id, cancelled=True)
                    return verdict
                if verdict not in ("accepted", "expired"):
                    raise DispatchUncertain("approval result unavailable; the verified checkpoint is held")
                while verdict == "accepted" and self.wall_clock() < expires:
                    self._wait_until_active(run_id, approval=True)
                    with self.supervisor._lock:
                        if self.supervisor.observe(*self.scope, run_id)[0] != ACTIVE:
                            continue
                        if self.wall_clock() >= expires:
                            break
                        if not self._authorize(*self.scope, run_id, "approve"):
                            raise DispatchUncertain("approval authorization changed; the verified checkpoint is held")
                        self.supervisor.finish(*self.scope, run_id, step="verified")
                        return verdict
                self.supervisor.approval_form(*self.scope, run_id)
        except DispatchCancelled:
            self.supervisor.finish(*self.scope, run_id, cancelled=True)
            return "cancelled"
        except subprocess.TimeoutExpired as exc:
            raise DispatchUncertain("owned approval active-time budget expired; the verified checkpoint is held") from exc
