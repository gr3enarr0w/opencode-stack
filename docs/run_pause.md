# Run pause module

`gateway/run_pause.py` provides in-memory active-time budgets and a supervisor; it does not start or stop processes itself.

```python
from gateway.run_pause import RunBudget, RunSupervisor

clock = ...  # Callable returning monotonically increasing seconds
budget = RunBudget(limit=300, clock=clock, lease_expires=..., authorization=0)
supervisor = RunSupervisor(clock, local_stop=lambda run_id: True)
run_id = supervisor.add(owner, project, budget, permissions=())
print(supervisor.summary(owner, project))
supervisor.pause(owner, project, run_id)
```

Use `RunBudget.save()` and `RunBudget.restore(checkpoint, clock)` to checkpoint budget state. Standalone `RunBudget.restore()` preserves restored states. `RunSupervisor.load_checkpoint()` instead converts restored active or pause-requested runs to uncertain, so they refuse step dispatch and resume until explicit reconciliation and fresh authorization. Resume requires a reconciled paused budget, a newer authorization value, a future lease, matching owner/project/permissions, and the current supervisor revision. `run_step` runs an action only while active and records successful step keys to avoid rerunning them in that supervisor instance.

Safety limitations: this is not durable or synchronized storage; checkpoint files are private atomic snapshots, not a transactional persistence backend, and no automatic reconciliation or recovery runs on load. The injected clock must be monotonic; paused time is not charged, but uncertain time is charged while the supervisor continues running. A local stop callback's positive acknowledgment is trusted; callback failure leaves the run pause-requested. Remote pauses become uncertain and require reconciliation. Checkpoints restore completed step keys, but step deduplication does not make external actions transactional or exactly-once. Lease expiry is checked on resume, not used to stop a running process automatically. Authorization and permissions are values supplied by the caller, not independently authenticated.

Missing integrations: no remote transport, remote acknowledgment protocol handler, persistence backend beyond private JSON checkpoint files, authentication/authorization provider, lease scheduler, or automatic recovery/reconciliation worker or UI is included. Process supervision covers only explicitly bound `OwnedProcess` groups and never adopts a process from a PID alone.

## Explicit checkpoint control CLI

`python -m gateway.run_pause --directory DIR --owner OWNER --project PROJECT status` loads a private owned checkpoint and prints its allowlisted summary. `pause [--run-id RUN]`, `reconcile --run-id RUN`, and `resume --run-id RUN --revision REV --permissions PERM... --authorization N --lease-expires T [--reconcile]` operate only on runs in the verified owner/project checkpoint and save it atomically. Rejections return nonzero and leave state unpaused/resumed as appropriate.

The CLI never accepts a PID or raw signal. Pausing uses only the supervisor's injected local stop callback for owned local runs, requiring an exact `True` acknowledgment; callers of the CLI default to no acknowledgment, so pause remains `pause_requested`. Resume requires the current revision, exact permissions, newer authorization, and a future lease. Ownership mismatches and unknown runs are rejected. Mounted checkpoint path, file type, permissions, and scope checks remain enforced by `RunSupervisor.load_checkpoint`.
## Process-backed runs

Supply both `local_stop` and `local_resume` when the supervisor controls a real local worker. `OwnedProcess(pid, pgid)` accepts only a recorded integer group leader (`pid == pgid`, above 1), records its kernel start identity, and verifies both before every group signal. `RunSupervisor.bind_process(owner, project, run_id, process)` scopes that ownership-verified process to one run. `stop()` sends `SIGSTOP` and acknowledges only after every live member, including descendants, is observed stopped. `resume()` sends `SIGCONT` and acknowledges only after every live member is observed running again. Identity, ownership, member inspection or signal failure returns no acknowledgment; no other PID, group or signal is targeted. A managed pause persists the need for this resume handler. Restoring such a checkpoint, or creating a new `OwnedProcess` with the recorded start identity, still requires a caller-supplied handler: bind it again and provide `local_resume`, otherwise resume is refused. Failed stop leaves `pause_requested`; failed resume leaves `uncertain` and requires reconciliation. Legacy budget-only callbacks retain their previous behavior. Remote `send_remote(action, owner)` sends at most one ownership-bound request for the bound owner and returns True only on exact acknowledgment; a missing acknowledgment is not replayed. When a run has a bound remote process, `RunSupervisor.pause()` sends one ownership-bound `pause` request: only an exact `True` acknowledgment confirms `paused`, and a missing, false, malformed or raising transport leaves the run `uncertain` for explicit reconciliation before any resume or retry. Without a bound transport the pause is never sent and remains `uncertain`, never reported as confirmed. An acknowledged remote pause is persisted as `paused`; after a restart the checkpoint still requires reconciliation and a rebound transport before resume. The standalone CLI has no access to arbitrary processes or a remote transport, so CLI remote pause remains `uncertain` and resumable only after reconciliation and by a client owning the transport.
