# Compatibility checks and safe upgrade rollback

[gateway/upgrade_rollback.py](../gateway/upgrade_rollback.py) adds a fail-closed
compatibility and rollback layer around the distributed update journal in
[gateway/update_journal.py](../gateway/update_journal.py). It composes the
existing journal, managed LaunchAgent lifecycle, private service inputs and
installation inventory instead of changing those primitives.

The offline fixtures are in
[gateway/test_upgrade_rollback.py](../gateway/test_upgrade_rollback.py). They use
disposable temporary homes, synthetic LaunchAgent stages and in-memory
`launchctl` doubles. No network, Keychain, provider credits, real `launchd` or
user state is used.

## API and workflow

```python
import upgrade_rollback

plan = upgrade_rollback.build_plan(
    "deployment-one",
    {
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
    },
    [
        {
            "revision": "release-1",
            "components": {
                "client": "1.0.0", "gateway": "1.0.0", "plugin": "1.0.0",
                "configuration": "schema-1", "data": "v1",
            },
        },
        {
            "revision": "release-2",
            "components": {
                "client": "1.1.0", "gateway": "1.1.0", "plugin": "1.1.0",
                "configuration": "schema-1", "data": "v1",
            },
        },
    ],
    compatibility=[
        {"component": "client", "from": "1.0.0", "to": "1.1.0", "compatible": True},
        {"component": "gateway", "from": "1.0.0", "to": "1.1.0", "compatible": True},
        {"component": "plugin", "from": "1.0.0", "to": "1.1.0", "compatible": True},
    ],
)

upgrade_rollback.write_plan(deployment_directory, plan)

runtimes = {
    "host-one": {
        "home": home_one,
        "launchctl": launchctl_one,
        "stage": stage_v2,
        "reachable": lambda: True,
        "env": {"PROVIDER_API_KEY": "..."},
        "health": {
            "discovery": discovery_check,
            "terminal": terminal_launch_check,
            "desktop": desktop_launch_check,
        },
    },
    "host-two": { ... },
}

upgrade_rollback.preview(deployment_directory, runtimes)
upgrade_rollback.apply(deployment_directory, runtimes)
upgrade_rollback.rollback(deployment_directory, runtimes, apply=True)
upgrade_rollback.resume(deployment_directory, runtimes, apply=True)
upgrade_rollback.status(deployment_directory)
upgrade_rollback.read_evidence(deployment_directory)

# Installer-facing adapter: revalidates compatibility/plan and explicit apply
# before routing to preview, update, resume or rollback.
upgrade_rollback.installer_update(
    deployment_directory, runtimes, action="update", apply=False, health=health)
upgrade_rollback.installer_update(
    deployment_directory, runtimes, action="update", apply=True, health=health)
upgrade_rollback.installer_update(
    deployment_directory, runtimes, action="resume", apply=True, health=health)
```

Planning and preview are read-only. Mutating calls need an explicit
`apply=True`; `preview` always rejects mutation. The upgrade plan is stored
immutably as a private file next to the update journal plan, and binding state
and evidence are stored separately so the existing journal schema is not
extended.

## Controls implemented

- **Compatibility before writes.** Every adjacent release pair in the chain is
  checked for `client`, `gateway`, `plugin`, `configuration` and `data`. A
  changed component needs an explicit compatible rule (or a desired release's
  `compatible_from` declaration). A missing or incompatible rule fails closed
  before the deployment plan or backups are written.
- **Recoverable migrations.** A migration marked `irreversible` or not
  `recoverable` is refused unless the migration or `migration_plans` supplies a
  recoverable plan (for example a backup plus restore plan). Optional injected
  `apply_migration`/`restore_migration` callbacks are invoked in forward and
  reverse order; without them the plan is still validated and owned data files
  are restored from private backups.
- **Private backups.** Explicitly owned settings and service metadata are
  snapshotted under a private `0700` backup tree with `0600` manifests and
  content objects before host mutation. The default owned set includes the
  lifecycle and managed-jobs metadata, private service profile/wrapper/setup
  record, migration record and OpenCode configuration. Backups are retained for
  rollback and never placed in world-readable locations.
- **Healthy revision gates.** `discovery`, `terminal` and `desktop` controls
  must all succeed on every host before an applied revision is marked healthy.
  Injected callbacks still win and refuse the operation before writes when a
  required callback is missing from an explicit map. Otherwise the defaults
  perform an authenticated discovery request only against an explicitly
  configured pinned loopback endpoint (`discovery_url` or
  `OPENCODE_GATEWAY_DISCOVERY_URL`) using the scoped
  `discovery_token`/`OPENCODE_GATEWAY_DISCOVERY_TOKEN` (never provider keys or
  generic gateway tokens), rejecting userinfo, proxies, redirects, non-loopback
  hosts and invalid model-list JSON with redacted errors. Client probes run
  only explicitly configured `client_binaries` paths with a minimal environment
  (no PATH search or inherited credentials), parse OpenCode v2.7.0 output and
  compare it to the release's `client` component. `discovery_probe` and
  `client_probe` runtime callbacks replace those probes for fixtures; a failed,
  timed-out, missing-binary, invalid-configuration or mismatched-version probe
  is recorded in redacted evidence and triggers rollback to the previous
  release. A persistent bad binary also fails rollback health and is reported
  as `rollback-incomplete` until repaired and resumed.
- **Installer health results.** An optional per-host `installer_health` runtime
  value (or `health` map entry / callable) supplies the installer's validated
  `steps`, `status`, `activated` flag and health result without editing the
  installer. A successful report requires `status: applied`, a verified health
  step, no error/conflicts, or an explicit `ok: true`. A failed health result
  restores every host changed by the journal, even if the health report says
  activation never completed. A rejected preflight leaves both hosts unchanged.
  Missing or malformed results fail closed.
- **Failure-driven restoration.** Failed journal application, failed activation,
  stale live state and failed health checks trigger restoration in a safe order:
  recover/downgrade managed services, restore owned metadata and service inputs,
  invoke migration reversal, restore plugin/configuration/client/data files,
  verify the previous managed/lifecycle/input pair and re-run the health checks
  for the previous release.
- **Preservation boundaries.** Files outside the explicit owned list are never
  changed. An owned file whose current content no longer matches the post-apply
  or desired snapshot is treated as a newer user edit and retained; rollback
  records it in `preserved_edits` rather than overwriting it.
- **Unreachable-host handling.** If any host is unreachable before apply, the
  operation is refused with `HostUnreachable` before host writes or backups.
  If a host becomes unreachable during rollback, rollback is reported as
  incomplete (`complete: false`, pending host names) and no half-rolled-back
  deployment is created; new apply/preview work is blocked. After reconnection,
  `resume` re-observes every host and completes rollback from the observed state,
  preferring the update journal's recovery/downgrade path and falling back to
  observed managed-lifecycle restoration.
- **Redacted retained evidence.** Plan, state and health evidence retain
  operation, host, check and success/failure entries. Error details redact
  injected secret values, host/deployment paths and common credential-like
  patterns before persistence; raw credential values are never stored.

## Tests

Run the offline acceptance tests with:

```sh
python3 -B -m unittest discover -s gateway -p 'test_upgrade_rollback.py' -v
```

The fixtures cover successful two-host upgrade and rollback with preserved user
state and unmanaged files, private backup permissions, compatibility refusal for
all five components across each intermediate pair (including missing,
incompatible and non-recoverable/irreversible migrations and accepted
recoverable plans), each of authenticated discovery and the terminal/desktop
client launch paths individually gating activation on either host with redacted
evidence, failed health checks on either host, failed activation on either host,
stale live state on either host with incomplete rollback and observed-state
resume; unreachable hosts during rollback (blocking preview/apply and preserving
newer user edits plus unmanaged files across resume), and pre-apply refusal when
a host is unreachable.
`gateway/upgrade_rollback.py` and `gateway/test_upgrade_rollback.py` are
registered in `gateway/tooling_changes.py` so `./test.sh --cli` selects the
affected integration checks. The focused integration scenario in
`gateway/opencode/test_upgrade_rollback_integration.py` reuses a real
`update_journal` journal fixture and verifies partial rollback with retained
installer stage evidence. Run `./test.sh --changed origin/main` and
`./test.sh --cli` from a feature branch as described in
[verification](reference/verification.md).

## Installer verification settings

A runtime entry for `--update-release` can supply the existing discovery and
client compatibility checks through a `verification` object. For example:

```json
{
  "discovery_url": "http://127.0.0.1:16412/v1/models",
  "discovery_token_file": "/absolute/path/to/private-discovery-key",
  "client_binaries": {
    "terminal": "/absolute/path/to/installed-terminal-client",
    "desktop": "/absolute/path/to/installed-desktop-client"
  }
}
```

Use a controller-owned runtime JSON with no link aliases or group or public
write access. The credential file also stays on the controller. Use an
owner-only, unlinked file and a scoped discovery credential. For Forge, connect
the loopback endpoint through the authenticated gateway transport before
applying. The client checks resolve trusted installed binary paths, including
owned OpenCode symlinks, and verify their versions. Interactive terminal and
Desktop acceptance is a separate live check.

## Isolated real service-manager acceptance

`gateway/upgrade_rollback.py` also exposes an opt-in acceptance runner for the
existing Linux rollback path. Automatic tests call `run_acceptance` only with an
in-memory fake service manager; they never touch a real manager or host.

```sh
python3 -B gateway/upgrade_rollback.py --opt-in-live
```

The command refuses to run without `--opt-in-live`, on non-Linux platforms,
from root, or for an account without an unprivileged real systemd user manager.
It works only inside a freshly generated private temporary root (or an explicit
`--target` that is an empty `0700` directory named for the run's hex `--token`
and containing only the `.opencode-stack-rollback-acceptance-disposable`
marker). Existing homes, unmarked directories, nested home paths and populated
targets are refused before any service manager call.

The runner creates synthetic OpenCode and systemd user files, stages harmless
generated units with the existing `linux_services.stage`, and drives
`upgrade_rollback.apply`, `rollback`, preview and `resume` with the supplied
manager for four scenarios: initially unmanaged Linux state; an existing
operator service that must stay active and unchanged; injected failed health
that must restore the previous state while keeping newer operator edits and
unmanaged files; and loss of contact during rollback that reports
`rollback-incomplete`, blocks unsafe work, and resumes after reconnection.
After each scenario it verifies the managed unit files are gone, the units are
inactive, retained private managed metadata is present, and operator files
match their expected identities. Cleanup removes only verified generated units
and the marked temporary root; hosted calls and provider spending are not used.

## Verification limits

- SSH-bound updates, rollback and resume use the verified remote lifecycle.
  Forge keeps private snapshots of standard installer inputs under its own
  home. The controller keeps a receipt and file digests and verifies the
  snapshot before restoring either host. Newer operator edits are preserved,
  and unit metadata is restored by the Linux service journal. Custom owned
  paths and remote migration callbacks fail validation before activation.
- The SSH wire test executes the verified helper over a simulated transport.
  It covers backup before staging, host-local restore, stale receipts and
  preserving later edits. The two-host controller fixture injects a failed
  health check, disconnects Forge, and resumes rollback after reconnecting.
  The real two-host deployment and service-manager exercise remain separate.
- Hosts are local disposable homes with supplied `launchctl` doubles. Real SSH
  transport, remote stage copying, macOS `launchd` registration, Keychain
  resolution and installed services remain unverified here.
- The opt-in Linux runner is structured around the existing rollback code and
  is covered offline with the in-memory manager fake. No real systemd
  service-manager run, Linux accounting, or live service health is recorded by
  these automatic tests; record such a run separately on a disposable Linux
  account only when available and explicitly authorized.
- Health controls default to an authenticated discovery request and installed
  client `--version` probes, but tests replace them with injectable
  `discovery_probe`/`client_probe` callbacks or synthetic fixture binaries.
  Live-service checks must still run separately under explicit authorization
  and without spending provider credits.
- The underlying journal coordinates the managed LaunchAgent/artifact upgrade
  path. Broader package upgrades and real cross-host transport are separate
  work.
- The installer accepts `--update-release` with `--update-deployment` and
  `--update-runtimes` for release-plan preview. Add `--update-revision SHA
  --apply` to activate, `--update-resume` to resume, or
  `--update-release-rollback` for rollback. Existing journal mode remains
  available without `--update-release`. Runtime bindings are validated and
  Linux managers require an explicit bound factory; unsupported bindings fail
  closed. A failed update that rolls back returns a nonzero exit status.
  Fixture tests inject launchctl and health probes; they do not demonstrate
  real service-manager or cross-host behavior.
- The fixtures perform no hosted calls, no user-memory writes and no changes to
  real user installations.

### Existing Forge system gateway

The release installer can bind an SSH host to the existing
`forge-litellm.service` by adding `"system_service": "forge-litellm.service"`
to its SSH binding. Use `linux/system` for that host's journal domain and
`linux_services` for its component. Continue using the SSH host key, explicit
login account, port and expected hostname. Point the Forge runtime's `stage` at
a mode-0600 copy of the approval JSON. Compute its plan integrity with
`update_journal.stage_integrity(stage, system_service=True)`.

The approval JSON contains `version` (1), `unit` (`forge-litellm.service`),
`hostname`, `account` (the authenticated SSH login), `previous_revision` and
`release_revision` (full Git SHAs), `policy`, and `previous` and `desired`
maps containing SHA-256 digests for exactly `gateway.py` and `active.json`.
Verify the provenance of both generations before approving the descriptor.
Those files belong to the running service under
`/opt/forge-litellm/subscription-v1/`.

A Forge administrator provisions the reviewed standalone helper
`gateway/forge_system_service.py` as the root-owned executable
`/usr/local/libexec/opencode-forge-release`. The administrator runs the
installed helper with `--inspect-policy` from a root session to obtain the
`policy` digest without exposing private drop-in contents. The helper verifies
the systemd fragment, effective drop-in order and contents, interpreter,
launcher, and adjacent stream relay. It keeps the installed unit and those
settings in place.

The administrator creates root-owned mode-0700 directories
`/var/lib/opencode-forge-release/{approvals,backups}` under a root-owned
mode-0700 base. Place the approval JSON and its two reviewed desired files
under `approvals/<approval-id>/`, with a mode-0700 directory and mode-0600
files. Name the JSON `approval.json`. The approval ID is
`forge_system_service.digest(approval)`, the SHA-256 of the descriptor's
canonical JSON. Limit the selected login's sudo rule to the installed helper,
with no arguments and no environment setting privileges (the sudoers
command specification ends in `/usr/local/libexec/opencode-forge-release ""`).
Only the administrator publishes approved objects.

Use the same installer preview, apply and resume commands as for other
coordinated releases. The controller verifies authenticated loopback discovery
and both local client binaries. It receives the Forge hashes, receipt and
service status. The helper retains the prior Forge bytes in its private backup
store and can finish a partial switch after interruption. Unexpected bytes,
service policy changes, or a missing receipt block rollback until the observed
state can be reconciled. A disconnected Forge blocks the coordinated rollback
until it can be observed again.
