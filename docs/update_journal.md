# Distributed update journal

This document describes the opt-in release plan and update journal in
[gateway/update_journal.py](../gateway/update_journal.py) and the fixtures in
[gateway/test_update_journal.py](../gateway/test_update_journal.py) for the
distributed-installation work originally blocked by #420 and #421.

The module composes the existing single-host primitives in `managed_jobs.py`,
`service_lifecycle.py`, `setup_service.py` and `install_inventory.py` for
managed macOS hosts, and `linux_services.py` for Linux hosts. A Linux host may
also declare optional explicit `ssh_stage.py` staging for its verified Linux
stage; that path still requires a caller-supplied transport. The module does
not add auto-activation or a default caller: an operator supplies a shared
deployment directory, explicit host runtimes and stages, and must opt in with
`apply=True` for any mutation. Preview is always read-only.

No production host, network, Keychain, live home, hosted provider, real
`launchctl`, real `systemctl` or real SSH connection is used by the module or
fixtures. All checks use disposable temporary homes, synthetic manifests,
in-memory `launchctl`/systemd manager doubles and, for the SSH fixtures, the
real remote helper executed locally through a supplied transport double.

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

A Linux runtime uses `kind: "linux_services"`, a stage built with
`linux_services.stage`, its placement plan and a supplied manager double. An
optional `ssh` entry names a split placement plan, explicit SSH
destination/remote root and a supplied runner; its approved files are limited to
the verified Linux stage units and ownership manifest:

```python
runtime = {
    "kind": "linux_services",
    "home": fixture_home,
    "stage": verified_linux_stage,
    "manager": systemd_manager_double,
    "placement": linux_placement,
    "credential_check": lambda reference: True,
    "check_local": True,
    "ssh": {
        "plan": split_placement,
        "destination": "deploy@forge.internal",
        "remote_root": str(disposable_remote_root),
        "runner": local_transport_double,
    },
}
```

`build_plan` resolves one immutable release revision from the shared desired
component revisions and integrity digests. The plan records the deployment
identity, each host and domain, every host/component previous and desired
revision, and integrity information. It is stored once as a private JSON file;
trying to replace it with a different plan is refused.

`stage_integrity` verifies a staged manifest and all staged LaunchAgent,
artifact or Linux unit payloads before producing its content digest.

## Controls implemented

- **Shared preflight and stage barrier.** `preview` and `apply` validate the
  release plan, host domains, all host stages and plan integrity, existing
  managed jobs or Linux lifecycle state, and private-service inputs before
  switching any host. Each stage is verified for both hosts before the first
  host changes. For Linux stages, `linux_services` placement and staged unit
  digests are checked; when `ssh` is configured, the approved stage payload is
  previewed and verified before upload, and staged remote content is verified
  against the Linux stage before and after activation.
- **Deployment lock and per-home locks.** Mutating operations hold an exclusive
  nonblocking `flock` on the deployment directory for the whole update; previews
  take a shared lock. Existing per-home locking remains in `managed_jobs` and
  `service_lifecycle`, so concurrent writers are refused before changes.
- **Journaled transitions.** The journal records `prepared`, `staged`,
  `switching`, `completed`, `failed` and `rolled-back` phases plus each host's
  status and pre-update observation. Writes are atomic private files. SSH
  staging failures are recorded under component `ssh_stage`; a post-switch
  remote verification failure is recorded as a host `verify` failure so it can
  be inspected and rolled back.
- **Interruption comparison and resume.** On resume, actual managed files,
  lifecycle state, private inputs and stage payloads are compared on both hosts
  against the journal and desired stage before any host is changed. Switched
  hosts must match the desired release; unswitched hosts must match their
  recorded prior observation; interrupted Linux hosts with pending lifecycle
  state are recovered and then switched; SSH staged releases are compared
  against the verified stage. Drift is refused without mutation.
- **Failure result and rollback.** A switch failure records a structured
  failure result naming host, component, operation and message while retaining
  the previous managed generation or Linux ownership record. `rollback`
  previews/restores switched macOS hosts with the existing downgrade path,
  recovers interrupted hosts, and uninstalls Linux units owned by the failed
  batch, retaining the failure result in the journal.
- **Incompatible plan/drift refusal and idempotent repeats.** A journal bound to
  another plan is refused, completed releases verify as a no-op without file or
  launchctl mutations, and local-only single-host commands remain unchanged.
- **Preservation boundaries.** Only managed jobs/artifacts and registrations on
  macOS, or owned Linux systemd user units and their ownership record, are
  changed. Seeded OpenCode configuration, memory, local extensions, unrelated
  gateway settings, LaunchAgent files, unrelated Linux units, notes and
  host-specific private service inputs are checked to remain unchanged. SSH
  staging only writes a verified staged release and never creates or changes a
  remote `current` pointer or running release.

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

It also covers Linux lifecycle preview/apply/no-op/rollback, interrupted Linux
activation recovery and resume, single-host Linux/SSH staging preview/apply,
failure and resume, and post-switch SSH verification drift recorded as a
journaled failure before rollback. The CLI regression exercises plan, status,
preview, failure, resume, live-drift refusal, rollback and rejection of
unsupported runtime fields through `update_journal.main()`.

The isolated two-host Linux/SSH run path is
[gateway/opencode/test_update_journal_integration.py](../gateway/opencode/test_update_journal_integration.py).
It uses only disposable temporary homes, a shared Linux stage, in-memory
systemd manager doubles and simulated SSH transports that run the real remote
helper locally. Host-bound lifecycle doubles operate on distinct disposable
homes and read activated units from the staged release under each host's
temporary remote root. The installer scenario exercises pinned identity,
wrong-host refusal, interruption, reobservation, resume and repeat no-op.
These are simulations, not evidence of SSH activation. It also asserts two-host preview, apply, repeat no-op, interruption
between activations, resume, rollback preserving the failure result, preserved
user state and remote staging without a `current` pointer. It can be run
directly:

```sh
python3 -B gateway/opencode/test_update_journal_integration.py
```

The journal and installer SSH binding module paths are
registered in `gateway/tooling_changes.py`; the integration path lives under
`gateway/opencode/`, so it triggers CLI path selection. Selection does not by
itself add this standalone scenario to `cli_regressions.py`; run it directly
as shown above. Run
`./test.sh --changed origin/main` and `./test.sh --cli` for affected client
checks as described in [verification](reference/verification.md).

## LiteLLM loopback port

For a managed LiteLLM unit, the placement endpoint port is passed as a
constrained numeric launcher argument; without a nondefault port the existing
4412 unit and launcher behavior remain unchanged. The journal pins the unit
bytes, their derived actual listen ports and the approved Git-commit bytes of
the lifecycle bundle including `run-service.sh`. Before checking ports or
activating, the remote helper refuses missing or changed launcher bytes at the
exact unit path, unsupported unit directives and observed systemd drop-ins.
Storage and classification still use 4414 and 4413 respectively; their
placement endpoints do not configure those listeners. An occupied port,
including one belonging to an existing managed generation, is conservatively
refused. This check cannot reserve the port until service startup.

Bundle preparation and installation of the approved launcher at the exact
remote path are separate operator actions. Preview does not install or replace
the launcher. No live activation is established by the fixture tests.

## Remaining gaps and verification limits

- **Installer transport and lifecycle plans have different scopes.** An SSH
  binding can specify `transport_placement` (the split plan with a declared
  remote host) and `transport_home` (an existing, owned absolute directory on
  the machine invoking the installer). The selected Linux runtime's
  `placement` remains a separate local plan. The lifecycle uses that local
  plan and the actual remote account home. This lets the Linux renderer
  manage a loopback unit while the SSH staging command checks the remote
  address against the split plan. The two transport fields must be supplied
  together.
- **No live multi-host transport.** Hosts are represented by local disposable
  homes and supplied `launchctl`/systemd manager doubles. The SSH tests use a
  simulated transport that executes the remote helper locally against
  temporary roots; real SSH, macOS host execution, launchd registration,
  Keychain credential resolution, systemd activation and installed services
  remain unverified. Any live check must run separately and under explicit
  authorization.
- **Stage path is caller-supplied.** The journal verifies stage content
  integrity and plan compatibility, but artifact resolution/copying across
  physical hosts and remote stage transport are not implemented here. A Linux
  host must be given a stage built with `linux_services.stage`; SSH staging
  only uploads that stage's verified units and ownership manifest, not the
  broader runtime payload.
- **Linux lifecycle scope.** The Linux journal path installs and activates an
  absent managed batch, resumes interrupted activation, and rolls back by
  uninstalling the owned batch. Upgrading an already installed Linux managed
  batch is not supported by the current `linux_services` lifecycle and is
  refused during preflight.
- **Managed-jobs scope.** The managed LaunchAgent/artifact update path and
  private-service input checks are coordinated, but no broader runtime package
  upgrade (for example Python, LiteLLM, PostgreSQL or OpenCode binary
  installation) occurs in the same journal.
- **Local-only CLI wrapper.** `python3 gateway/update_journal.py` exposes
  `plan`, `status`, `preview`, `apply`, `resume` and `rollback` (see below). It
  is local-only: it never loads code or executable paths from JSON, and it uses
  existing local managed runtimes (`launchctl` for `gui/<uid>` macOS domains,
  `systemctl --user` for `linux_services`). Remote hosts, SSH staging,
  caller-supplied manager/runner doubles, `credential_check` callbacks and
  arbitrary runtime fields are not accepted from CLI JSON and remain
  Python-API-only.

## Command-line interface

The module has an argparse `main()` that prints one JSON object on stdout and a
JSON error on stderr with exit status 1 on failure:

```sh
python3 gateway/update_journal.py plan --deployment DIR --plan plan.json
python3 gateway/update_journal.py status --deployment DIR
python3 gateway/update_journal.py preview --deployment DIR --runtimes runtimes.json
python3 gateway/update_journal.py apply --deployment DIR --runtimes runtimes.json
python3 gateway/update_journal.py resume --deployment DIR --runtimes runtimes.json
python3 gateway/update_journal.py rollback --deployment DIR --runtimes runtimes.json
```

`resume` and `rollback` are previews unless `--apply` is passed; `preview` is
always read-only. `plan.json` and `runtimes.json` are explicit regular JSON
files: duplicate keys and non-finite numbers are refused, and unknown runtime
fields are rejected. Supported per-host runtime fields are `home` and `stage`
(absolute paths without `..`), optional `kind` (`managed_jobs` by default, or
`linux_services`), and for Linux `placement` plus optional boolean
`check_local`. No eval, arbitrary imports, callable names, executable paths,
`manager`, `runner` or `ssh` settings are accepted from JSON. Without a JSON
`credential_check`, CLI Linux runtimes use the existing default environment-only
presence check (`env:` references; no `credential_check` callback can be named
from JSON, and no keychain or secret values are read by this module); existing
local managed runtimes are used.
Failure and live drift are reported without mutating host state and exit 1.
- **Installer entry point.** `gateway/provision_mac.py` exposes journal
  actions for validated runtimes:
  ```sh
  python3 -B gateway/provision_mac.py --update-deployment DIR \
    --update-runtimes runtimes.json
  python3 -B gateway/provision_mac.py --update-resume --update-deployment DIR \
    --update-runtimes runtimes.json
  python3 -B gateway/provision_mac.py --update-resume --apply \
    --update-deployment DIR --update-runtimes runtimes.json
  ```
  The default update action is a read-only preview. `--update-resume` alone is
  also a preview. An update may be applied with `--update-revision` and
  `--apply` after the supplied revision is checked against the checkout.
  `--update-deployment` and `--update-runtimes` are required together and
  cannot be mixed with `--rollback`, `--profile`, `--gsd-core`, or explicit
  `--home`/`--gateway` paths. Before invoking the journal, the installer reads
  and validates the stored plan and the explicit runtime JSON; a macOS
  `managed_jobs` runtime must use a `gui/<uid>` domain matching the local user,
  and Linux runtimes must use the supported explicit fields. The installer
  calls the fixed journal implementation for validated runtimes and reports its
  structured result or failure. For a validated mixed host runtime that
  includes `linux_services`, the Python installer route requires an explicit
  per-host `manager_factories` mapping of callables bound to that plan host
  through `update_journal.bind_manager_factory`; it refuses a missing or wrongly
  bound factory. The CLI builds the bound factory from
  `--update-ssh-binding /absolute/path/to/ssh.json`. The binding names the
  selected release `host`, its remote `placement_host` if different,
  `destination` in `user@host` form, `expected_hostname`, an explicit
  `known_hosts` file and an absolute `remote_root`. Use the separate
  transport fields above when the Linux runtime has a host-local plan.
- **Hosted/paid behavior.** No provider credits, hosted calls or user-memory
  writes are exercised by these tests.

## Related existing documentation

- [Managed jobs](how-to/managed-jobs.md)
- [Installation lifecycle](how-to/installation-lifecycle.md)
- [Verify managed upgrade](how-to/verify-managed-upgrade.md)
- [Verification limits](reference/verification.md)
