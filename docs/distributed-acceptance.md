# Two-host update acceptance checklist

This checklist is for an operator exercising the `update_journal.py` command-line workflow and the `upgrade_rollback.py` Python API across two hosts. Use disposable homes, synthetic stages, and supplied `launchctl`/systemd/SSH doubles for acceptance work unless a separate live-service run has been explicitly authorized and provisioned.

## Boundary: no automatic cross-host activation yet

- A plan covers two hosts, and preview/apply share preflight and stage checks, but there is no automatic cross-host activation or default caller. An operator supplies the shared deployment directory, both explicit host runtimes, the stages, and each mutating call.
- `apply` is the explicit activation action. `resume` and `rollback` preview unless invoked with `--apply` or `apply=True`.
- Do not assume that applying host one schedules or activates host two. On Linux SSH staging, the supported path uploads and verifies the staged units and ownership manifest only; it does not create or change a remote `current` pointer or running release.
- `update_journal.py` has a CLI with `plan`, `status`, `preview`, `apply`, `resume`, and `rollback` subcommands. `upgrade_rollback.py` has no CLI wrapper; use its Python API.

## Operator checklist

### 1. Prepare both hosts and the evidence location

- [ ] Choose one shared deployment directory and a private location for plan, journal, backups, and evidence. Keep both hosts' homes and stages separate.
- [ ] Prepare each host's explicit runtime: domain, home, stage, and supplied `launchctl`/systemd controls. For Linux, include the placement plan; for SSH staging, include the split placement plan, destination, remote root, and supplied runner. Do not put executable code in runtime JSON.
- [ ] Confirm the intended release, previous revisions, desired revisions, stage integrity, ownership boundaries, and private-service inputs for both hosts.
- [ ] Record the operator, deployment, revision, and host names in the change record. Do not start with production hosts for a failure drill.

### 2. Plan and preview before any mutation

- [ ] Store the immutable update plan with the documented form `python3 -B gateway/update_journal.py plan --deployment <deployment-dir> --plan <plan.json>`. A different plan cannot replace an existing one; treat refusal as a stop condition.
- [ ] Preview both hosts with `python3 -B gateway/update_journal.py preview --deployment <deployment-dir> --runtimes <runtimes.json>`. Preview is read-only. Verify both domains, stages, plan integrity, existing managed state, Linux placement, and SSH preconditions are accepted before continuing.
- [ ] Stop on any preflight refusal: tampered or mismatched stage, wrong domain, incompatible journal/plan, unsupported runtime field, unsupported installed Linux batch, or unavailable host. Do not edit the deployment by hand to bypass a refusal.

### 3. Apply, then inspect status

- [ ] Apply with the same deployment and runtime inputs using `python3 -B gateway/update_journal.py apply --deployment <deployment-dir> --runtimes <runtimes.json>`. Apply is mutating by definition; expect the deployment lock and per-home locks to refuse concurrent writers.
- [ ] Check `python3 -B gateway/update_journal.py status --deployment <deployment-dir>` after apply, and inspect the written journal/evidence rather than relying only on process exit.
- [ ] Confirm every host reached the expected state, each owned change is present, and user configuration, memory, local extensions, unrelated units/LaunchAgents, notes, and host-specific private inputs remain unchanged.
- [ ] For a completed release, repeat preview/apply only in the documented no-op check. A completed release should verify without file or `launchctl` mutations.

### 4. Exercise failure handling with injected failures

Use fixture callbacks, supplied manager doubles, simulated transports, or documented interruption points in disposable homes. Do not inject failures into live installations.

- [ ] Fail a stage/integrity or preflight check and verify there is no host mutation.
- [ ] Interrupt between host activations (or between Linux activation and lifecycle completion), run status, then run the preview form of resume and inspect the comparison of both hosts. Resume with the explicit mutation flag. A resumed release must compare switched, unswitched, interrupted Linux, and SSH-staged state before changing a host; drift must be refused without mutation.
- [ ] Inject a switch or activation failure. Inspect the structured failure record (host, component, operation, message) and retained previous ownership/generation. Preview rollback, then run rollback with the explicit mutation flag.
- [ ] Inject an SSH staging failure and a post-switch remote verification failure. Verify they are recorded (`ssh_stage` or host `verify`) and can be inspected and rolled back; no remote `current` pointer should be created.
- [ ] For `upgrade_rollback.py`, inject health-control failures, unreachable hosts, migration callbacks, and stale state through the documented API inputs. Check that:
  - [ ] an unreachable host before apply refuses before writes or backups;
  - [ ] failed discovery/terminal/desktop health on either host triggers restoration of the previous revision and a redacted evidence entry;
  - [ ] an unreachable host during rollback produces an incomplete rollback, blocks new preview/apply, and is completed by resume after reconnection;
  - [ ] a failed rollback-health check remains `rollback-incomplete` until repaired and resumed;
  - [ ] a newer user edit to an owned file is retained and reported in `preserved_edits`, not overwritten.
- [ ] Read the result and evidence back with `status`/`read_evidence` (Python API for upgrade rollback), confirm failure details are redacted, and record the observable outcome instead of assuming recovery succeeded.

### 5. Repeat uninstall and repeat rollback checks

- [ ] On Linux, rollback uninstalls only units and ownership metadata owned by the failed or interrupted batch. Check that unrelated units, files, and prior records remain.
- [ ] Repeat the uninstall/rollback in the disposable fixture and record whether the second call is an explicit no-op or an explicit refusal. Do not assume repeat rollback is idempotent merely because a completed release preview is a no-op; acceptance evidence must assert the second call changes nothing, preserves unowned state, and retains the failure record.
- [ ] Repeat completion/no-op checks after a successful resume and after repeated rollback. Do not erase or rewrite the failure evidence while cleaning up fixtures.

### 6. Acceptance sign-off

- [ ] Record the exact binary/module version, deployment fixture, stage digests, supplied doubles/transports, injected failures, observed statuses, exit statuses, and redacted evidence locations.
- [ ] Separate fixture observations from live-installation observations. This checklist does not supply test results; an operator must run the applicable suite and report what was actually observed.
- [ ] Run the affected project checks from a feature branch, including `./test.sh --changed <target-ref>` and the relevant `--cli` path when tooling, CLI, routing, permissions, plugins, skills, or MCP behavior changed. Parent/CI owns the authoritative test run.

## Known acceptance gaps and limits

- **No live multi-host transport:** the documented fixtures use disposable homes, in-memory `launchctl`/systemd doubles, and a simulated SSH transport that runs the remote helper locally. Real SSH, remote copying, macOS launchd registration, Keychain resolution, systemd activation, and installed services remain unverified unless a separately authorized live run is performed.
- **Stages and transport are caller-supplied:** artifact resolution/copying across physical hosts and general remote stage transport are not implemented by the journal. Linux must receive a stage built with the Linux service staging primitive.
- **Linux scope:** current lifecycle coverage installs an absent managed batch, resumes interrupted activation, and rolls back by uninstalling the owned batch. Upgrading an already installed Linux managed batch is refused during preflight.
- **Update scope:** the coordinated path covers managed jobs/artifacts and owned Linux units plus private-service inputs. Broader runtime package upgrades (for example Python, LiteLLM, PostgreSQL, or the OpenCode binary) are separate work.
- **Upgrade rollback interface:** `upgrade_rollback.py` has no CLI wrapper; only the documented Python API is supported. Its fixtures are local-home/double-based, and live health checks need a separately authorized service run without spending provider credits.
- **No automatic activation:** do not describe a successful two-host plan or preview as cross-host activation. Activation requires explicit operator mutating calls, and any live-service or hosted-provider evidence remains a separate acceptance item.
