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

Use `RunBudget.save()` and `RunBudget.restore(checkpoint, clock)` to checkpoint budget state. Resume requires a reconciled paused budget, a newer authorization value, a future lease, matching owner/project/permissions, and the current supervisor revision. `run_step` runs an action only while active and records successful step keys to avoid rerunning them in that supervisor instance.

Safety limitations: this is not durable or synchronized storage; checkpoints and run records are in memory unless the caller persists them. The injected clock must be monotonic. A local stop callback's positive acknowledgment is trusted; callback failure leaves the run pause-requested. Remote pauses become uncertain and require reconciliation. Step deduplication is process-local and does not make external actions transactional or exactly-once. Lease expiry is checked on resume, not used to stop a running process automatically. Authorization and permissions are values supplied by the caller, not independently authenticated.

Missing integrations: no process signaling, remote transport or acknowledgment protocol, persistence backend, authentication/authorization provider, lease scheduler, or automatic recovery/reconciliation worker is included.