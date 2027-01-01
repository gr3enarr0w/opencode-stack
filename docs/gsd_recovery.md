# GSD recovery and handoff

Project-scoped recovery state for resuming interrupted GSD work, revalidating changed files and evidence, and preparing a reviewed PR handoff without duplicate side effects. It is the recovery layer for [#456](https://github.com/gr3enarr0w/opencode-stack/issues/456), requires GSD waves from [#455](https://github.com/gr3enarr0w/opencode-stack/issues/455), and relates to roadmap [#19](https://github.com/gr3enarr0w/opencode-stack/issues/19) and tracker reconciliation in [#91](https://github.com/gr3enarr0w/opencode-stack/issues/91).

This module is a persistence and coordination contract, not a model loop, shell runner, Forge client, permission grant or credential store. Callers supply approved paths, worker outcomes, verification evidence, independent reviews, an approval broker and an explicit publication callback.

## Status

- Implemented in [`gateway/gsd_recovery.py`](../gateway/gsd_recovery.py) with isolated fixture regressions in [`gateway/test_gsd_recovery.py`](../gateway/test_gsd_recovery.py).
- CLI scenario in [`gateway/opencode/test_gsd_recovery_integration.py`](../gateway/opencode/test_gsd_recovery_integration.py), registered in [`gateway/opencode/cli_regressions.py`](../gateway/opencode/cli_regressions.py).
- The module, unit tests and documentation are registered in [`gateway/tooling_changes.py`](../gateway/tooling_changes.py); the integration path is selected by the existing `gateway/opencode/` prefix.
- The scenario uses the installed OpenCode binary with isolated fixture projects, state directories and a loopback fixture provider. It does not contact a real Forge or hosted provider and makes no live-service claim.
- This branch provides the persistence/coordination module and isolated probes, not a TUI or desktop plugin/command that invokes it. Real TUI/desktop host wiring and live host observation remain manual verification items below.

## State and profiles

`open_project_store(state_dir, root, profile=...)` opens one private SQLite database per project directory identity and profile. `store_path` returns the same deterministic path and `project_id` exposes a stable identifier without project contents. Reopening from a TUI or desktop process resumes the saved task status, attempts, revision bindings, dependencies, evidence, reviews, handoff and publication state. The automated unit regression also opens the store from a separate Python process, and the CLI scenario reopens fresh store instances between interrupted phases.

State directories must be owned private directories (`0700`) and database files are owned private single-link files (`0600`). A store refuses a mismatched schema, profile or project identity, and rejects a changed file identity or permissions. Only structured metadata, statuses, digests, evidence, effect markers and approved handoff text are stored. Credential-like keys and control characters are rejected; approved file contents are hashed through `delivery_revision`, never copied into the store.

Profiles are explicit:

| Profile | Forge publication |
| --- | --- |
| `work` | Disconnected. `publish_handoff` returns `blocked` with `forge-disabled-in-work-profile` and never calls the publisher callback. |
| `personal` | May call the supplied publisher callback after an accepted handoff and an approval-broker decision. |

## Recovery and verification contracts

- `create_delivery` validates a plan through `gsd_waves.translate_plan`, binds approved paths and records branch/head identity.
- `ready_tasks` and `claim_task` follow the same `gsd_waves` readiness contract: accepted dependencies are required, conflicting reads/writes serialize in plan order (matching `gsd_waves.waves`), and active tasks held by another TUI/desktop process block conflicting claims.
- `claim_task` rejects duplicate active claims unless explicit recovery is requested, counts duplicate attempts, and requires accepted dependencies. `complete_task`, `accept_task` and `repair_task` preserve failed checks, permit at most one targeted repair, and never retry denied work. A `completed` task is not delivery-accepted until `accept_task` succeeds; an unaccepted task surfaces a `task:completed` gap and blocks handoff.
- Evidence is tied to task scope and revision digests. `delivery_acceptance` surfaces gaps (missing or stale evidence, missing or stale independent review, stale branch, dependencies) before handoff.
- `revalidate` compares only approved paths. Unrelated files are ignored and preserved. Overlapping changed files invalidate only affected tasks and transitively invalidate tasks that depend on them; a changed branch/head invalidates all valid work. Stale evidence is counted, not silently reused.
- `record_review` requires a non-owner independent reviewer for deliveries that require review. Handoff preparation fails closed while acceptance gaps remain.
- `run_effect`, `claim_effect`, `complete_effect` and `reconcile_effect` provide durable at-most-once side-effect markers. A claimed effect blocks blind retry until completed or reconciled; conflicting payloads or results are rejected and duplicates are counted.
- `handoff_status` (also exposed as `resumable_handoff_status(store, delivery_id, ...)`) is the read-only status command for reopened client workflows. It opens a non-writing transaction, reports the delivery status, task attempts/outcomes, acceptance gaps, handoff digest, publication state, counters and a `next_action`, and never claims tasks or updates delivery state. An interrupted active task is listed under `recovering_tasks` and excluded from `dispatch_tasks`, so a reopened client resumes it explicitly with `claim_task(..., recovering=True)` rather than redispatching duplicate work. Pending tasks ready by wave/dependency rules are listed under `dispatch_tasks`; completed, failed, denied or published work is not offered for redispatch.

## Handoff, reconciliation and publication

`prepare_handoff` produces a concise PR title/body with changes, checks with revision digests, unresolved risks, links and related issues. The issue and roadmap entries (`#455` and roadmap `#19`) are always included first in `related_issues`, additional issues follow in caller order, and tracker reconciliation for `#91` is recorded as `required-after-merge` unless explicitly recorded. An identical handoff digest is idempotent; changing it after publication is rejected.

`publish_handoff` requires a prepared handoff, an accepted delivery, a callable publisher and an `approvals.ApprovalBroker`. The approval request is bound to the handoff digest, remote, head/base branch and payload. Manual approval is scoped through the broker; denial is final, persisted for that handoff/remote/payload, and replayed after a restart or fresh broker without calling the publisher. The publication claim and in-flight state are durable before the callback runs. If the callback fails or the process crashes after the Forge may have accepted the PR, the claim remains and replay returns `blocked` with `publication-in-flight-reconcile`; `reconcile_effect` records the verified PR, after which replay returns `already_published`. A recorded publication is never duplicated for the same handoff and remote. Publisher results must be credential-free GitHub PR URLs matching the approved remote and number. `resume_reviewed_handoff` accepts an optional externally verified `published_result`; it reconciles through the existing `handoff:publish` effect boundary idempotently keyed to that result, so replaying the same result never calls the publisher again, conflicting results fail closed, and stale branch/head state is rejected before reconciliation.

`tracker_updates.resume_gsd_handoff` is the tracker-facing Python entry point. Its trusted caller supplies the tracker, matching approved remote, project, state directory, profile, delivery, current branch and head, owner authorization, broker and publisher. It reopens the project store and delegates to `resume_reviewed_handoff`; it does not obtain authorization or verify a PR from tracker data. Supply `published_result` only after independently verifying the interrupted publication. This entry point does not itself install a TUI or desktop command.

## Verification

Isolated unit regressions cover quick fixes across restart, fresh-process resume, read-only resumable handoff status without redispatch or state mutation, interrupted multi-phase delivery with a failed test and one repair, GSD wave conflict serialization, explicit task acceptance, stale evidence with transitive dependency invalidation and branch revalidation, unrelated-edit preservation, duplicate effects, manual denial across restart/fresh broker, approval-driven publication, crash recovery and replay, credentials, project isolation and tooling registration. The CLI scenario exercises a quick fix and a failed-test/repair/restart flow in a disconnected `work` profile, read-only status checks reporting recovering versus dispatchable tasks, a once-approved replay-safe `personal` publication, and an interrupted `personal` handoff reconciled after a store restart in the same real-OpenCode scenario with synthetic local publication callbacks and an isolated loopback provider.

Run `./test.sh --changed main` and `./test.sh --cli` for automatic checks. They preserve isolated state and make no hosted-provider or Forge claim.

### Manual TUI/desktop and live verification

The automatic CLI scenario invokes the installed OpenCode binary in `run --standalone` mode and reopens fresh `RecoveryStore` instances/processes; it does not prove that an installed TUI or desktop client has a hook that calls this module. Use a disposable checkout with isolated `HOME`/`XDG_*` directories, a private `0700` state directory and fixture-only provider settings; never point it at the real profile, credentials, user memory or a live Forge.

1. Record `opencode --version` and keep the disposable checkout/state paths with the results. Run `python3 -B gateway/opencode/test_gsd_recovery_integration.py --binary "$(command -v opencode)"` to record the automatic standalone CLI/loopback result first.
2. Open the disposable checkout in the installed TUI (and separately the desktop client if available) with isolated state. Using a local Python driver for `gateway/gsd_recovery.py` (not a new product UI), create a quick delivery for that disposable checkout and claim its task; perform the approved edit through the client, then exit without completing the task.
3. From a fresh process, reopen `open_project_store(state_dir, checkout, profile="work")` (and the separate `personal` profile on its own disposable project) and verify the saved task status, attempt, revision binding and dependencies remain. Resume the active task only with `claim_task(..., recovering=True)`, record the real regression outcome, call `accept_task`, and verify unrelated files in the checkout are unchanged. If the installed client has no recovery hook or command that calls this module, record that as an unimplemented UI integration rather than a pass.
4. For an interrupted handoff, use a disposable `personal` project and a synthetic publisher callback (no network): prepare and accept a reviewed handoff, approve once, then raise after the callback records a synthetic PR to simulate interruption. Reopen the store and verify replay returns `blocked`/`publication-in-flight-reconcile` with no additional callback, call `reconcile_effect` with the synthetic PR, reopen again and verify `already_published` with one total callback. Deny a manual approval, reopen with a fresh broker, and verify replay returns `denied` with zero callbacks. Automated unit and integration regressions cover these paths with local fixtures; actual TUI/desktop UI invocation remains a manual blocker until wired and observed.
