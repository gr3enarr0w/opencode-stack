# Distributed update journal

This document describes the opt-in release plan and update journal in
[gateway/update_journal.py](../gateway/update_journal.py) and the fixtures in
[gateway/test_update_journal.py](../gateway/test_update_journal.py) for the
distributed-installation work originally blocked by #420 and #421.

The module composes the existing single-host primitives in `managed_jobs.py`,
`service_lifecycle.py`, `setup_service.py` and `install_inventory.py`. It does
not add auto-activation or a default caller: an operator supplies a shared
deployment directory, explicit host runtimes and stages, and must opt in with
`apply=True` for any mutation. Preview is always read-only.

No production host, network, Keychain, live home, hosted provider or real
`launchctl` is used by the module or fixtures. All checks use disposable
temporary homes, synthetic manifests and an in-memory `launchctl` double.

## API and workflow

```python
import update_journal

plan = update_journal.build_plan(deployment, {
    "host-one": {
        "domain": "gui/1001",
        "components": {
            "managed_jobs": {
                "previous": "v1",
                "desired": "v2",
                "integrity": update_journal.stage_integrity(stage_v2),
            },
        },
    },
    "host-two": { ... },
})
update_journal.write_plan(deployment_directory, plan)

runtimes = {
    "host-one": {"home": home_one, "launchctl": launchctl_one, "stage": stage_v2},
    "host-two": {"home": home_two, "launchctl": launchctl_two, "stage": stage_v2},
}
update_journal.preview(deployment_directory, runtimes)
update_journal.apply(deployment_directory, runtimes)
update_journal.resume(deployment_directory, runtimes, apply=True)
update_journal.rollback(deployment_directory, runtimes, apply=True)
update_journal.status(deployment_directory)
```

`build_plan` resolves one immutable release revision from the shared desired
component revisions and integrity digests. The plan records the deployment
identity, each host and domain, every host/component previous and desired
revision, and integrity information. It is stored once as a private JSON file;
trying to replace it with a different plan is refused.

`stage_integrity` verifies a staged manifest and all staged LaunchAgent and
artifact payloads before producing its content digest.

## Controls implemented

- **Shared preflight and stage barrier.** `preview` and `apply` validate the
  release plan, host domains, all host stages and plan integrity, existing
  managed jobs, lifecycle state and private-service inputs before switching any
  host. Each stage is verified for both hosts before the first host changes.
- **Deployment lock and per-home locks.** Mutating operations hold an exclusive
  nonblocking `flock` on the deployment directory for the whole update; previews
  take a shared lock. Existing per-home locking remains in `managed_jobs` and
  `service_lifecycle`, so concurrent writers are refused before changes.
- **Journaled transitions.** The journal records `prepared`, `staged`,
  `switching`, `completed`, `failed` and `rolled-back` phases plus each host's
  status and pre-update observation. Writes are atomic private files.
- **Interruption comparison and resume.** On resume, actual managed files,
  lifecycle state, private inputs and stage payloads are compared on both hosts
  against the journal and desired stage before any host is changed. Switched
  hosts must match the desired release; unswitched hosts must match their
  recorded prior observation; interrupted hosts are recovered and then
  switched. Drift is refused without mutation.
- **Failure result and rollback.** A switch failure records a structured
  failure result naming host, component, operation and message while retaining
  the previous managed generation. `rollback` previews/restores switched hosts
  with the existing downgrade path and recovers interrupted hosts, retaining
  the failure result in the journal.
- **Incompatible plan/drift refusal and idempotent repeats.** A journal bound to
  another plan is refused, completed releases verify as a no-op without file or
  launchctl mutations, and local-only single-host commands remain unchanged.
- **Preservation boundaries.** Only managed jobs/artifacts and registrations are
  changed. Seeded OpenCode configuration, memory, local extensions, unrelated
  gateway settings and LaunchAgent files, and host-specific private service
  inputs are checked to remain unchanged.

## Tests

The fixture file runs offline with `unittest`:

```sh
python3 -B -m unittest discover -s gateway -p 'test_update_journal.py' -v
```

It covers deterministic release revision/plan validation and immutable storage;
two-host preview, apply, repeat no-op and preserved machine/user state;
interruption between activations with a retained failure result and rollback;
resume comparing both hosts; concurrent deployment-writer refusal; incompatible
plan/journal and domain refusal; tampered stage refusal; live drift refusal;
and the existing local-only update path.

Both `gateway/update_journal.py` and `gateway/test_update_journal.py` are
registered in `gateway/tooling_changes.py`. Run `./test.sh --changed origin/main`
and `./test.sh --cli` for affected client checks as described in
[verification](reference/verification.md).

## Remaining gaps and verification limits

- **No live multi-host transport.** Hosts are represented by local disposable
  homes and supplied `launchctl` doubles. Real SSH/macOS host execution,
  launchd registration, Keychain credential resolution and installed services
  remain unverified; any live check must run separately and under explicit
  authorization.
- **Stage path is caller-supplied.** The journal verifies stage content
  integrity and plan compatibility, but artifact resolution/copying across
  physical hosts and remote stage transport are not implemented here.
- **Managed-jobs scope.** The implemented update path coordinates the existing
  managed LaunchAgent/artifact lifecycle and private-service input checks. It
  does not perform a broader runtime package upgrade (for example Python,
  LiteLLM, PostgreSQL or OpenCode binary installation) in the same journal.
- **No new CLI wrapper.** The opt-in interface is the Python API above; a CLI
  command or automatic installer invocation remains separate work.
- **Hosted/paid behavior.** No provider credits, hosted calls or user-memory
  writes are exercised by these tests.

## Related existing documentation

- [Managed jobs](how-to/managed-jobs.md)
- [Installation lifecycle](how-to/installation-lifecycle.md)
- [Verify managed upgrade](how-to/verify-managed-upgrade.md)
- [Verification limits](reference/verification.md)
