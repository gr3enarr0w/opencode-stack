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

Missing integrations: no process signaling, remote transport or acknowledgment protocol, persistence backend beyond private JSON checkpoint files, authentication/authorization provider, lease scheduler, or automatic recovery/reconciliation worker, UI, or process integration is included.

## Explicit checkpoint control CLI

`python -m gateway.run_pause --directory DIR --owner OWNER --project PROJECT status` loads a private owned checkpoint and prints its allowlisted summary. `pause [--run-id RUN]`, `reconcile --run-id RUN`, and `resume --run-id RUN --revision REV --permissions PERM... --authorization N --lease-expires T [--reconcile]` operate only on runs in the verified owner/project checkpoint and save it atomically. Rejections return nonzero and leave state unpaused/resumed as appropriate.

The CLI never accepts a PID or raw signal. Pausing uses only the supervisor's injected local stop callback for owned local runs, requiring an exact `True` acknowledgment; callers of the CLI default to no acknowledgment, so pause remains `pause_requested`. Resume requires the current revision, exact permissions, newer authorization, and a future lease. Ownership mismatches and unknown runs are rejected. Mounted checkpoint path, file type, permissions, and scope checks remain enforced by `RunSupervisor.load_checkpoint`.
## Process-backed runs

Supply both `local_stop` and `local_resume` when the supervisor controls a real local worker. The caller must check ownership and process identity before signalling and acknowledge only after observing the state change. A managed pause persists the need for this resume handler. Restoring such a checkpoint without the handler refuses resume. Failed acknowledgement requires reconciliation. Legacy budget-only callbacks retain their previous behavior. The standalone CLI has no access to arbitrary processes.
