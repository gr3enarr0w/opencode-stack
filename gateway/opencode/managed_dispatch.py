"""Owner-scoped supervision for opted-in native Orchestrator dispatch."""

import hashlib
from io import StringIO
import json
import math
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from threading import Event, current_thread, main_thread
import time
from uuid import uuid4

from delivery_revision import approved_text_snapshot, derive_revision_digest
from managed_native import NativeKeeper, OPERATION_ENV, ProviderStatus, STATUS_ENV
from run_pause import (
    ACTIVE, CANCELLED, COMPLETED, FINAL, PAUSED, PAUSE_REQUESTED, TIMED_OUT,
    UNCERTAIN, OwnedProcess, RunBudget, RunSupervisor, ScopePaused, serve_control,
)

_UNBOUNDED_LEASE = 253402300799.0
_POLL = 0.05
_PROCESS_POLL = 0.2
_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@[^\n]*\n")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _reverse_native_patch(text, patch):
    """Reconstruct the prior bytes using only the receipt's exact hunk offsets."""
    _, separator, hunks = patch.partition("\n@@ ")
    if not separator:
        raise ValueError("native patch lacks hunks")
    source = StringIO("@@ " + hunks)
    current = StringIO(text).readlines()
    prior = []
    cursor = 0
    header = source.readline()
    while header:
        match = _HUNK.fullmatch(header)
        if not match:
            raise ValueError("invalid native hunk")
        old_count, new_count = int(match[2] or 1), int(match[4] or 1)
        old_start = int(match[1]) - bool(old_count)
        new_start = int(match[3]) - bool(new_count)
        before, after = [], []
        sides = ()
        for line in source:
            if line.startswith("@@ "):
                header = line
                break
            if line == "\\ No newline at end of file\n" and sides:
                for side in sides:
                    side[-1] = side[-1].removesuffix("\n")
                sides = ()
                continue
            sides = {" ": (before, after), "-": (before,), "+": (after,)}.get(line[0])
            if sides is None or not line.endswith("\n"):
                raise ValueError("invalid native hunk line")
            for side in sides:
                side.append(line[1:])
        else:
            header = ""
        if not cursor <= new_start <= len(current):
            raise ValueError("native hunk position changed")
        prior.extend(current[cursor:new_start])
        cursor = new_start + new_count
        if (len(prior) != old_start or len(before) != old_count or len(after) != new_count
                or current[new_start:cursor] != after):
            raise ValueError("native hunk no longer matches the file")
        prior.extend(before)
    return "".join(prior + current[cursor:])


def _matches_native_edits(path, text, effects, baseline):
    for tool, effect in reversed(effects):
        if tool == "write":
            return text == effect
        try:
            text = _reverse_native_patch(text, effect)
        except ValueError:
            return False
    digest, mode = baseline
    if mode is None:
        return False
    with tempfile.TemporaryDirectory(prefix="opencode-witness-") as folder:
        root = Path(folder).resolve()
        original = root / path
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(text.encode())
        original.chmod(mode)
        return derive_revision_digest(root, [path]) == digest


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
        status_endpoint = os.environ.get(STATUS_ENV)
        self.provider_status = ProviderStatus(status_endpoint) if status_endpoint else None
        self.native_slots = {}
        self.claim_checks = {}
        self.keepers = {}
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
                for keeper in self.keepers.values():
                    keeper.close()
                if old_handler is not None:
                    signal.signal(signal.SIGTERM, old_handler)

    def _native_rows(self, claim):
        return sorted(
            (run for run in self.supervisor._runs.values()
             if (run.owner, run.project) == self.scope and run.native is not None
             and run.native["claim"] == claim),
            key=lambda run: run.native["slot"],
        )

    def can_restore(self, claim):
        runs = self._native_rows(claim)
        return (self.provider_status is not None and bool(runs)
                and [r.native["slot"] for r in runs] == list(range(len(runs))))

    def require_reconciled(self, restoring=()):
        held = {r.run_id for claim in restoring for r in self._native_rows(claim)}
        if any(row["run_id"] not in held
               and (row["state"] not in FINAL or row["recovery"] == "reconcile_provider")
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
        if self.provider_status is not None:
            endpoint = self.provider_status.endpoint
            info = endpoint.parent.stat()
            revisions.append((str(endpoint), info.st_dev, info.st_ino))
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
        if (self.cancelled.is_set() or self._lease() <= self.wall_clock()
                or self.authority.get(run_id) != self._authorization_digest()):
            return False
        run = self.supervisor._get(*self.scope, run_id)
        if (run is not None and run.native is not None and (self.provider_status is None
                or not self.provider_status.authorized(run.native["operation"]))):
            run.recovery = "provider_authorization_unavailable"
            self.supervisor._persist(run)
            return False
        return run is not None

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

    def _evidence(self, item, phase, payload, claim=None):
        paths = sorted(set(item["reads"] + item["writes"]))
        revision = derive_revision_digest(self.project, paths)
        if phase == "approval" and isinstance(payload, dict) and revision != payload["verified"]["revision"]:
            raise DispatchUncertain("verified approval files changed")
        return {
            "task": _digest([item["id"], phase, payload]),
            "worktree": self._worktree(),
            "files": revision,
            "dependencies": _digest(
                self.claim_checks[claim]() if claim is not None else item.get("depends_on", [])
            ),
            "verification": _digest([
                item["criteria"], self._authorization_revision() if phase == "approval" else None,
            ]),
        }

    @staticmethod
    def _paths(item):
        return sorted(set(item["reads"] + item["writes"]))

    def _native_paths(self, item):
        result = []
        for path in self._paths(item):
            digest = derive_revision_digest(self.project, [path])
            try:
                mode = stat.S_IMODE((self.project / path).lstat().st_mode)
            except FileNotFoundError:
                mode = None
            result.append([digest, mode])
        return result

    def _witnessed_writes(self, run, item):
        """Accept only verified, completed native writes that match the current bytes."""
        keeper = self.keepers.get(run.run_id)
        if keeper is None or run.phase != "worker":
            return False
        paths = self._paths(item)
        current = self._native_paths(item)
        if len(paths) != len(run.native["paths"]):
            return False
        changed = {}
        for path, before, after in zip(paths, run.native["paths"], current):
            if before == after:
                continue
            if (path not in item["writes"] or after[1] is None
                    or (before[1] is not None and before[1] != after[1])
                    or (before[1] is None and after[1] & 0o7133)):
                return False
            changed[path] = before
        if not changed:
            return False
        try:
            stdout = keeper.request("events")["stdout"]
            witnessed = {}
            for raw in stdout.splitlines(keepends=True):
                if not raw.strip() or not raw.endswith("\n"):
                    continue
                event = json.loads(raw)
                if event.get("type") != "tool_use":
                    continue
                part = event.get("part", {})
                state = part.get("state", {})
                tool = part.get("tool")
                if tool not in ("write", "edit") or state.get("status") != "completed":
                    continue
                data = state.get("input", {})
                path = data.get("path")
                if not isinstance(path, str):
                    continue
                if Path(path).is_absolute():
                    path = os.path.relpath(path, self.project)
                if path not in changed:
                    continue
                if tool == "write":
                    effect = data.get("content")
                else:
                    native = state.get("metadata", {})
                    meta = native.get("metadata", {})
                    files = meta.get("files")
                    if (native.get("providerCall", {}).get("executed") is not False
                            or meta.get("truncated") is not False or not isinstance(files, list)
                            or len(files) != 1 or files[0].get("file") != path
                            or files[0].get("status") != "modified"):
                        return False
                    effect = files[0].get("patch")
                if not isinstance(effect, str):
                    return False
                witnessed.setdefault(path, []).append((tool, effect))
            if witnessed.keys() != changed.keys():
                return False
            actual = approved_text_snapshot(self.project, sorted(changed), max_bytes=4 * 1024 * 1024)
            return (all(_matches_native_edits(path, actual[path], effects, changed[path])
                        for path, effects in witnessed.items())
                    and self._native_paths(item) == current)
        except (ValueError, OSError, KeyError, AttributeError):
            return False

    def _inspect_scope(self, _owner, _project, run_id):
        evidence = self._evidence(*self.scopes[run_id])
        run = self.supervisor._get(*self.scope, run_id)
        if run.native and run.native["result_files"]:
            # The worker's own completed edits are part of the saved result,
            # rather than a reason to redo its already observed requests.
            if evidence["files"] == run.native["result_files"]:
                evidence["files"] = run.evidence["files"]
        elif (run.native and evidence["files"] != run.evidence["files"]
              and self._witnessed_writes(run, self.scopes[run_id][0])):
            evidence["files"] = run.evidence["files"]
        return evidence

    def wait_dispatch(self):
        while self.supervisor.scope_held(*self.scope):
            if self.cancelled.wait(_POLL):
                raise DispatchCancelled("owned dispatch cancelled")
        if self.cancelled.is_set():
            raise DispatchCancelled("owned dispatch cancelled")

    def _open(self, item, phase, payload, timeout, *, start=None, paused=False, native=None):
        while not self.cancelled.is_set():
            # Scope admission and claim registration must be atomic with pause.
            with self.supervisor._lock:
                try:
                    if self.supervisor.scope_held(*self.scope):
                        raise ScopePaused("owned dispatch is paused")
                    claim = native["claim"] if native is not None else None
                    evidence = self._evidence(item, phase, payload, claim)
                    if native is not None:
                        native["paths"] = self._native_paths(item)
                        if self._evidence(item, phase, payload, claim) != evidence:
                            raise DispatchUncertain("native scope changed before launch")
                    authority = self._authorization_digest()
                    budget = RunBudget(timeout, self.clock, self._lease(),
                                       expiry_clock=self.wall_clock)
                    if paused:
                        budget.request_pause()
                        budget.stop_ack()
                    run_id = self.supervisor.add(
                        *self.scope, budget, (phase,), start is not None,
                        evidence=evidence, phase=phase, native=native,
                    )
                    self.scopes[run_id] = item, phase, payload, claim
                    self.authority[run_id] = authority
                    if start is None:
                        return run_id, None
                    try:
                        return run_id, start(run_id)
                    except (ValueError, OSError) as exc:
                        if native is not None:
                            self.supervisor.interrupt(*self.scope, run_id, recovery="native_keeper_unavailable")
                            raise DispatchUncertain("native launch is uncertain; inspect the original keeper") from exc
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

    def _bind_native(self, run, status):
        if status.get("code") is not None:
            return
        operation = run.native["operation"]
        process = OwnedProcess(
            status["pid"], status["pid"], expected_start=status["started"], owner_id=self.owner,
            provider_idle=lambda *_: self.provider_status.settled(operation),
        )
        self.supervisor.bind_process(*self.scope, run.run_id, process)
        self.supervisor._persist(run)

    def _native_result(self, run, keeper, command, decode, known_errors):
        # Once the command exits, an absent or lost provider reply must never
        # authorize another invocation. The native result includes tool effects
        # which cannot be reconstructed from a provider response alone.
        reusable = (run.budget.state == COMPLETED and "native-exit" in run.completed_steps
                    and run.native["result_files"] is not None)
        if not reusable and not self.provider_status.settled(run.native["operation"]):
            self.supervisor.interrupt(*self.scope, run.run_id, recovery="reconcile_provider")
            raise DispatchUncertain("provider outcome unresolved; reopen this checkpoint after observing the provider")
        try:
            reply = keeper.request("result")
        except (ValueError, OSError) as exc:
            self.supervisor.interrupt(*self.scope, run.run_id, recovery="native_output_unavailable")
            raise DispatchUncertain("the original native output is unavailable; reconcile before retrying") from exc
        completed = subprocess.CompletedProcess(command, reply["code"], reply["stdout"], "")
        output_digest = _digest([completed.returncode, completed.stdout])
        if reusable and output_digest != run.native["result_output"]:
            self.supervisor.interrupt(*self.scope, run.run_id, recovery="native_output_unavailable")
            raise DispatchUncertain("original native output no longer matches its checkpoint")
        evidence = self._evidence(*self.scopes[run.run_id])
        files = evidence["files"]
        if reusable and files != run.native["result_files"]:
            raise DispatchUncertain("verified native output no longer matches the scoped files")
        if run.budget.state == UNCERTAIN:
            if not self.supervisor._scope_ok(run) or not self._authorize(*self.scope, run.run_id, "recover"):
                raise DispatchUncertain("finished native checkpoint scope or authorization changed")
        try:
            decoded = decode(completed)
        except known_errors:
            self.supervisor.finish(*self.scope, run.run_id, step="native-exit",
                                   result_files=files, result_output=output_digest)
            raise
        except ValueError as exc:
            self.supervisor.interrupt(*self.scope, run.run_id, recovery="native_output_unavailable")
            raise DispatchUncertain("native result unconfirmed; reconcile before retrying") from exc
        if self.supervisor.finish(
            *self.scope, run.run_id, step="native-exit", result_files=files, result_output=output_digest,
        ) != COMPLETED:
            raise DispatchUncertain("native result arrived after the execution budget expired")
        return decoded

    def _run_recoverable(self, item, phase, command, cwd, env, timeout, decode, claim, known_errors):
        payload = list(command)
        with self.supervisor._lock:
            slot = self.native_slots.get(claim, 0)
            self.native_slots[claim] = slot + 1
            rows = self._native_rows(claim)
            run = rows[slot] if slot < len(rows) else None
        if run is None:
            native = {"operation": uuid4().hex, "claim": claim, "slot": slot,
                      "authority": self._authorization_revision(), "paths": [],
                      "result_files": None, "result_output": None}
            keeper = NativeKeeper(self.directory, native["operation"])

            def start(run_id):
                self.keepers[run_id] = keeper
                row = self.supervisor._get(*self.scope, run_id)
                status = keeper.start(command, cwd, dict(env, **{OPERATION_ENV: native["operation"]}),
                                      row.budget.lease_expires)
                self._bind_native(row, status)
                return status

            run_id, status = self._open(item, phase, payload, timeout, start=start, native=native)
            run = self.supervisor._get(*self.scope, run_id)
        else:
            run_id = run.run_id
            if (run.phase != phase or run.native["authority"] != self._authorization_revision()
                    or run.budget.lease_expires <= self.wall_clock() or self.cancelled.is_set()):
                self.supervisor.interrupt(*self.scope, run_id, recovery="authorization_expired")
                raise DispatchUncertain("native checkpoint authorization expired or changed")
            if run.budget.state in (CANCELLED, TIMED_OUT):
                raise DispatchUncertain("native checkpoint is final; inspect the interrupted claim")
            with self.supervisor._lock:
                self.scopes[run_id] = item, phase, payload, claim
                self.authority[run_id] = self._authorization_digest()
                current = self._evidence(item, phase, payload, claim)
                if any(current[k] != run.evidence[k] for k in current if k != "files"):
                    self.supervisor.interrupt(*self.scope, run_id, recovery="scope_changed")
                    raise DispatchUncertain("native checkpoint worktree, dependencies or task changed")
            keeper = NativeKeeper(self.directory, run.native["operation"])
            self.keepers[run_id] = keeper
            try:
                keeper.connect()
                status = keeper.request("status")
                if not {"pid", "started", "code"} <= status.keys():
                    raise ValueError("native launch not witnessed")
                if run.process_identity not in (None, [status["pid"], status["started"]]):
                    raise ValueError("native process starts do not match")
                with self.supervisor._lock:
                    if status["code"] is None:
                        self._bind_native(run, status)
                        process = self.supervisor._processes[(*self.scope, run_id)]
                        if not process.stop() and keeper.request("status").get("code") is None:
                            raise ValueError("native group did not stop")
                    if not self.supervisor._scope_ok(run):
                        self.supervisor._persist(run)
                        raise DispatchUncertain("scoped files diverged from the original native checkpoint")
                    if status["code"] is None:
                        self.supervisor.reconcile(*self.scope, run_id)
                    self.supervisor._persist(run)
            except DispatchUncertain:
                raise
            except (ValueError, OSError, KeyError) as exc:
                self.supervisor.interrupt(*self.scope, run_id, recovery="native_keeper_unavailable")
                raise DispatchUncertain("original native process or output unavailable; inspect the checkpoint") from exc

        try:
            while True:
                state, _, expiry = self.supervisor.observe(*self.scope, run_id)
                if self.cancelled.is_set() or expiry <= self.wall_clock() or state == CANCELLED:
                    raise DispatchCancelled("owned native authorization expired or dispatch was cancelled")
                if state == TIMED_OUT:
                    raise subprocess.TimeoutExpired("owned OpenCode run", timeout)
                # An unconfirmed pause can race with a real exit. A confirmed
                # pause still requires the operator to release the checkpoint.
                if status.get("code") is not None and state != PAUSED:
                    break
                self.cancelled.wait(_PROCESS_POLL)
                try:
                    status = keeper.request("status")
                except (ValueError, OSError) as exc:
                    self.supervisor.interrupt(*self.scope, run_id, recovery="native_keeper_unavailable")
                    raise DispatchUncertain("lost native keeper response; reconcile before retrying") from exc
            return self._native_result(run, keeper, command, decode, known_errors)
        except (DispatchCancelled, subprocess.TimeoutExpired) as exc:
            self.supervisor.finish(*self.scope, run_id, cancelled=True, recovery="reconcile_provider")
            try:
                keeper.request("terminate")
            except (ValueError, OSError):
                pass
            if isinstance(exc, subprocess.TimeoutExpired):
                raise DispatchUncertain("owned active-time budget expired; reconcile the provider") from exc
            raise

    def retire_claim(self, claim):
        """Release output only after GSD has recorded a final task result."""
        for run in self._native_rows(claim):
            keeper = self.keepers.pop(run.run_id, None)
            if keeper is None:
                keeper = NativeKeeper(self.directory, run.native["operation"])
                if not keeper.path.exists():
                    continue
            try:
                keeper.connect()
                keeper.release()
            except (ValueError, OSError, subprocess.TimeoutExpired):
                keeper.close()
        self.claim_checks.pop(claim, None)

    def run(self, item, phase, command, cwd, env, timeout, decode, *, known_errors=(), claim=None):
        # The parent OpenCode server exposes the controls; subprocess profiles
        # must not compete for the same listening socket.
        env = {key: value for key, value in env.items()
               if key not in ("OPENCODE_RUN_PAUSE_SOCKET", OPERATION_ENV)}
        if claim is not None and self.provider_status is not None:
            return self._run_recoverable(item, phase, command, cwd, env, timeout, decode, claim, known_errors)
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
