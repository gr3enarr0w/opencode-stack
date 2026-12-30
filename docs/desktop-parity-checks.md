# Desktop and TUI parity observation checklist

This checklist is derived from the versioned capability inventory in `gateway/desktop_parity.py` (`inventory_version: 1`). It gives actionable steps for the still-missing live observations and uses the existing evidence schema in [the parity evidence guide](desktop_parity.md). It records no results, invents no observations, marks no acceptance, and changes no issue state.

## Inventory status

The inventory contains 39 capabilities: 38 shipped rows and the opt-in `plugin.prompt-preparation` row. Each capability requires one independent `terminal` observation and one independent real-GUI `desktop` observation. Prior GUI evidence covers only selected operations; it does not complete the matrix, and it may be attached to a row only when it is a schema-valid, independent `real_desktop_gui` record for that capability on the same pinned release and profile as the terminal record. Never infer an unobserved control from related evidence. No submitted live parity evidence document was found in this repository, so the repository-verifiable status of every row below is:

- **TUI (`terminal`) observation: missing.**
- **Desktop (`desktop`) observation: missing.**

External evidence, if any, remains unverified until checked. Do not mark a row complete from this checklist. Validate supplied evidence with `python3 -B gateway/desktop_parity.py --evidence FILE`; only a passing live report establishes a row.

## Shared procedure for every missing observation

Use a disposable project and disposable state for both clients. Use fixture data and synthetic secrets only; never use personal configuration, credentials, live trackers, real memory, or hosted requests without separate authorization. Do not substitute CLI workarounds, simulated Desktop requests, or shared backend output for GUI observations. Desktop must start from Finder or the Dock without shell bootstrap and show the real application window.

Collect both clients against one `pinned_release`: exact fields `stack`, `profile`, `cli`, `app`, `embedded_runtime`, and `effective_config_digest` (64 lowercase hex characters). Record the actual executable paths and reported versions in a redacted launch receipt, and distinguish the separately installed terminal CLI from the CLI bundled with Desktop:

| Client | Versions required by the evidence schema | Surface to observe |
| --- | --- | --- |
| Terminal (`terminal`) | `stack`, `profile`, `cli` (the separately installed CLI that starts the normal TUI or documented CLI command) | Normal terminal profile started independently of Desktop |
| Desktop (`desktop`) | `stack`, `profile`, `cli` (the CLI bundled with that Desktop app), `app`, `embedded_runtime` | Real Desktop application window launched from Finder or the Dock with no shell bootstrap |

Both observations must match the pin and the same digest. If the Desktop-bundled CLI and the separately installed terminal CLI report different versions, record both actual observations in the receipt and treat the mismatch as drift; do not pick one version to make the comparison pass. Running the Desktop-bundled CLI in a terminal, using CLI export flags, or reading backend output is CLI evidence, not a GUI observation. A `real_desktop_gui` record requires the visible Desktop application window and GUI controls; CLI output may support, but cannot replace, that observation. Conversely, a Desktop session or its bundled CLI is not terminal evidence: terminal records require the normal terminal client and the separately installed CLI. Drift recovery is: stop, restore the pinned release and profile from the approved staged update or rollback archive, verify all components and the configuration, then rerun the checker with new live evidence.

The evidence document has exactly `schema_version: 1`, `inventory_version: 1`, `source: "live"`, `pinned_release`, and `observations`. Each observation contains the required fields for its client; `related_issues` is the only optional observation field:

- Common: `capability`, `client`, `issue` (the row's source issue), `result: "passed"`, `expected_met: true`, `versions`, `effective_config_digest`, a short redacted `observed` result, a nonempty list of short redacted `evidence` references, and `cases`. Optional `related_issues` is allowed.
- Terminal: `evidence_kind: "real_terminal"`, `launch_path: "normal_terminal_profile"`.
- Desktop: `evidence_kind: "real_desktop_gui"`, `launch_path: "finder"` or `"dock"`, `gui_observed: true`, `shell_bootstrap: false`, `app_window_observed: true`.

Each `cases` list has 1–12 objects, each with exactly `id`, `expected_outcome`, `observed_outcome`, `result`, and `evidence`; Desktop cases also require `gui_observed: true`, `app_window_observed: true`, and `shell_bootstrap: false`. Outcomes are `succeeded`, `denied`, `failed_safely`, `recovered`, `preserved`, or `reported`. Every observation needs at least one observed `succeeded` case and at least one non-success case, with `result: "passed"` and matching expected/observed outcomes. `installation.lifecycle` additionally requires the case IDs `fresh-install`, `adopt-customized`, `update`, `failed-upgrade`, `rollback`, and `uninstall` in each client. For a recovery-oriented observation, use a `recovered` or `preserved` case that reflects the observed denial, safe failure, or recovery; do not invent an outcome that was not observed.

For each row below, run both client steps from the inventory, record the ordinary success and an observed denial, safe failure, recovery, or preservation outcome, and add redacted evidence references. Case IDs and references below are suggestions; they must be unique within a row and client. Do not reuse one client's result as the other client's evidence.

## Cross-client pause recovery in both directions

`handoff.cross-client` covers pause and recovery as well as disconnect and process restart. Collect both directions independently on one pinned release, profile, and effective-configuration digest. Do not substitute a bundled-CLI invocation, direct backend request, simulated pause, raw PID signal, or hand-edited configuration for either the Desktop GUI or the terminal client.

Use a disposable project and isolated state. Create a paused or pending state through a documented control in the starting client (for example a disposable material question, pending approval, or the installed client's documented pause/stop control). If the installed client exposes no pause control for the scenario, record that as a gap; do not invent a control. Before switching, note the project, worktree, diff, test results, pending decisions, queued or running jobs, and any active turn. Use synthetic data and do not trigger provider charges to settle recovery.

- **Terminal to Desktop:** Start in the normal TUI, reach the paused or pending state through its documented control, and stop without completing it. Disconnect or quit/restart the terminal client as documented; confirm state persists and any uncertain run refuses automatic dispatch pending reconciliation. Launch Desktop from Finder or the Dock with no shell bootstrap, open the same project and profile, and verify the same project, worktree, diffs, tests, pending decisions, and jobs are visible. Reconcile or resume through Desktop GUI controls. A missing or changed approval requires a fresh GUI decision; no edit, submission, charge, or grant may be repeated. Record the actual outcome under `pause-terminal-to-desktop` (suggested `recovered`) and `after-restart` (`preserved`) with redacted receipts from both clients.
- **Desktop to terminal:** Start in the Desktop GUI launched from Finder or the Dock, create the paused or pending state through GUI controls, and quit or disconnect without completing it. Confirm state persists and any uncertain run requires reconciliation. Independently start the normal TUI with the same pin and profile, verify the same project, worktree, diffs, tests, pending decisions, and jobs, and reconcile or resume through normal terminal controls. The same fresh-decision and no-duplicate checks apply. Record the actual outcome under `pause-desktop-to-terminal` (suggested `recovered`) and `after-restart` (`preserved`) with redacted receipts from both clients.
- **Gap handling:** If the pause is absent, a control is missing, or recovery requires manual state edits, record the observed `denied`, `failed_safely`, `preserved`, or `reported` outcome and leave the capability open. Never relabel an invented or unsupported control as `recovered`. Include launch receipts (Finder/Dock and no shell bootstrap for Desktop; normal terminal profile for TUI), actual versions and digest, paused/pending state before switching, fresh-decision/reconciliation receipts, and evidence that no edit, submission, charge, or grant was duplicated.

## Missing observations by capability

Each entry lists the source issue, current missing client records, the required client steps, the outcome coverage to observe, and a redacted evidence reference to record. `TUI` means `client: "terminal"`; `Desktop` means `client: "desktop"`.

### `command.tui` — #435 (TUI missing; Desktop missing)
- TUI: Open the disposable project in the normal profile and send one concise request; observe the visible reply and turn summary.
- Desktop: Open the same project from the Desktop project view and send the request in the GUI; observe the reply and summary.
- Cases: an ordinary `succeeded` turn in each client; for failure or preservation coverage, attempt an unavailable model or cancel/interrupt a disposable turn and record the visible, safe result without broadening access. Use the same case IDs in both clients where applicable.
- Evidence references: redacted turn IDs or disposable transcript references for each client; no prompts or personal paths.

### `command.diagnostics` — #447 (TUI missing; Desktop missing)
- TUI: Run the documented read-only installation and diagnostics checks in the terminal client; inspect versions, endpoints, profile, and actionable failures.
- Desktop: Open Desktop diagnostics or status controls without an external shell; inspect the same non-secret fields.
- Cases: ordinary diagnostics `succeeded`; invalid or unavailable disposable configuration is `reported` with an actionable failure and no secret disclosure.
- Evidence references: redacted diagnostics report identifiers for each client.

### `command.export` — #453 (TUI missing; Desktop missing)
- TUI: Export a disposable session locally using the documented command; verify visible turns and absence of synthetic secrets.
- Desktop: Use the Desktop export control for a disposable session; verify the same content and redaction.
- Cases: ordinary export `succeeded`; an invalid destination or unsupported session is denied or `failed_safely` without writing outside the disposable location.
- Evidence references: redacted export hash or fixture path alias for each client.

### `installation.lifecycle` — #427 (TUI missing; Desktop missing)
- TUI: Rehearse fresh install, adoption of a customized disposable home, update, failed upgrade, rollback, and uninstall; verify existing sessions, custom agents, credential references, and unmanaged files are preserved.
- Desktop: Exercise the same lifecycle while launching Desktop from Finder or the Dock; verify reconnection after update/rollback and preservation of unmanaged data.
- Cases: all six required IDs in both clients: `fresh-install` (`succeeded`), `adopt-customized` (`preserved`), `update` (`recovered`), `failed-upgrade` (`failed_safely`), `rollback` (`recovered`), `uninstall` (`preserved`).
- Evidence references: redacted rehearsal run and phase receipts for each client, covering local-only, split, and employer-only endpoint fixtures where applicable.

### `installation.desktop-launch` — #422 (TUI missing; Desktop missing)
- TUI: Start the normal TUI independently with the separately installed CLI; record stack, CLI, profile, and non-secret configuration digest.
- Desktop: Launch the real app from Finder or Dock with no shell bootstrap; observe the application window and record app, embedded runtime, the Desktop-bundled CLI, stack, profile, and digest. Do not use a bundled-CLI invocation in a terminal as GUI evidence.
- Cases: `dock-launch` `succeeded` in Desktop and normal launch `succeeded` in TUI; `version-drift-detected` `reported` using a disposable drifted fixture, then recover to the pin.
- Evidence references: redacted launch receipt, actual executable paths/versions, and version/digest record for each client.

### `workflow.orchestrator` — #185 (TUI missing; Desktop missing)
- TUI: Open a fresh disposable session; verify Orchestrator is default and inspect lead, Auto execution, escalation/return, reasoning choices, allowances, and fallback policy.
- Desktop: Open the same disposable project in Desktop; verify the same default agent and policy.
- Cases: ordinary `succeeded` startup; an unavailable route or disallowed choice is `denied` or `reported` with safe fallback, without changing policy.
- Evidence references: redacted policy summary and session identifier for each client.

### `workflow.interaction-prompt` — #434 (TUI missing; Desktop missing)
- TUI: Trigger and answer one material interactive question; exercise prompt-preparation bypass and invocation, including dismissal or denial.
- Desktop: Use GUI controls for the same question and prompt-preparation bypass/invocation, including dismissal or denial.
- Cases: ordinary `succeeded` question and answer; prompt-preparation dismissal or denial `denied` or `preserved`, with no hidden default.
- Evidence references: redacted fixture form IDs and outcome receipts for each client.

### `workflow.planning-gsd` — #186 (TUI missing; Desktop missing)
- TUI: Run a planning-only request and select GSD through normal terminal controls; verify the plan stops before implementation.
- Desktop: Run the same request and select GSD through Desktop GUI controls; verify the same stop.
- Cases: planning selection `succeeded`; an attempt to continue into implementation before approval is `denied` or `preserved` as planning-only.
- Evidence references: redacted plan revision and selection receipt for each client.

### `workflow.scoped-parallel` — #455 (TUI missing; Desktop missing)
- TUI: Request scoped edits with two independent tasks; observe parallel worker delivery and verify scope, criteria, edits, and final verification.
- Desktop: Request the same edits from Desktop; observe parallel delivery and verify the same in the GUI.
- Cases: scoped delivery `succeeded`; out-of-scope edit is `denied` or `failed_safely` and does not duplicate work.
- Evidence references: redacted scope, task, and verification receipts for each client.

### `workflow.review-interrupt` — #456 (TUI missing; Desktop missing)
- TUI: Interrupt an in-flight task and request a scoped review of completed work; verify pending work and decisions are reconciled before continuing.
- Desktop: Interrupt from Desktop and request a scoped review in the GUI; verify the same reconciliation.
- Cases: reviewed continuation `succeeded`; interruption `recovered` with pending work preserved and no duplicate action.
- Evidence references: redacted interruption and review receipts for each client.

### `security.containment` — #436 (TUI missing; Desktop missing)
- TUI: Attempt a denied out-of-scope action and a synthetic secret display; verify containment and redaction.
- Desktop: Attempt the same denied action and synthetic secret display from Desktop GUI controls; verify containment and redaction.
- Cases: allowed in-scope control action `succeeded`; out-of-scope action `denied`; synthetic secret `preserved` or redacted in every visible result.
- Evidence references: redacted containment and redaction receipts for each client; never record the synthetic secret in evidence.

### `security.extension-trust` — #437 (TUI missing; Desktop missing)
- TUI: Load approved local plugins with fixture data and attempt one untrusted extension path; verify trust decisions and denial feedback.
- Desktop: Load the same approved plugins and attempt the untrusted path; verify the same in the GUI.
- Cases: approved extension `succeeded`; untrusted extension `denied` with visible feedback.
- Evidence references: redacted trust decision and denial receipts for each client.

### `security.approval-revocation` — #438 (TUI missing; Desktop missing)
- TUI: Approve a disposable action, deny another, revoke a scoped grant, and retry after a changed approval; verify a fresh decision is required.
- Desktop: Use Desktop GUI controls for approve, deny, revoke, and changed-approval retry; verify switching clients does not broaden access.
- Cases: `approve` `succeeded`, `deny` `denied`, `revoke` `recovered`, and `changed-approval` `denied`.
- Evidence references: redacted approval and revocation receipts for each client.

### `security.scoped-retry` — #439 (TUI missing; Desktop missing)
- TUI: Trigger a denied or interrupted scoped action and exercise scoped retry; verify only approved scope is retried and no new grant is created.
- Desktop: Trigger the same action in Desktop and exercise scoped retry; verify the same boundary in the GUI.
- Cases: `scoped-retry` `succeeded`; `out-of-scope-denied` `denied` with no broader grant.
- Evidence references: redacted retry and scope receipts for each client.

### `control.steering-queue` — #440 (TUI missing; Desktop missing)
- TUI: Send steering input and a queued follow-up during a running turn; verify ordering, interruption, and visible acknowledgement.
- Desktop: Send steering and queued input through Desktop GUI controls; verify the same.
- Cases: steering or queued input `succeeded`; invalid or duplicated input is `failed_safely` or `denied` and applied at most once.
- Evidence references: redacted turn and ordering receipts for each client.

### `control.worktree-jobs` — #441 (TUI missing; Desktop missing)
- TUI: Start a disposable worktree task and background job; inspect isolation and status, then cancel or collect and verify the main project is unchanged.
- Desktop: Start the same from Desktop controls; inspect, cancel or collect, and verify the main project is unchanged.
- Cases: worktree job `succeeded`; cancellation `recovered` or a failed job `failed_safely`, with the main project preserved.
- Evidence references: redacted worktree and job receipts for each client.

### `control.terminals-teams` — #442 (TUI missing; Desktop missing)
- TUI: Open an interactive terminal and exercise a disposable team coordination flow; verify input, output, and team status.
- Desktop: Use the Desktop integrated terminal panel and team controls without an external terminal; verify the same.
- Cases: terminal and team flow `succeeded`; invalid or unauthorized input `denied` or `failed_safely` with visible status.
- Evidence references: redacted terminal and team status receipts for each client.

### `control.cancel-attention` — #443 (TUI missing; Desktop missing)
- TUI: Cancel a running disposable task and exercise attention or notification controls; verify the task stops and attention remains accurate.
- Desktop: Cancel from Desktop and exercise GUI notifications/attention controls; verify the same.
- Cases: cancellation `recovered`; ordinary attention state `succeeded`; a missing or delayed notification is `reported` without losing state.
- Evidence references: redacted cancellation and attention receipts for each client.

### `control.notifications-attention` — #444 (TUI missing; Desktop missing)
- TUI: Move a disposable task to waiting or completed and inspect terminal attention indicators; acknowledge and verify they clear.
- Desktop: Move a task to waiting or completed and inspect Desktop notification/attention controls; acknowledge and verify they clear.
- Cases: attention state `succeeded`; unacknowledged delivery `preserved`, and acknowledgement clears it without duplicates.
- Evidence references: redacted state transition and acknowledgement receipts for each client.

### `context.usage-routing` — #445 (TUI missing; Desktop missing)
- TUI: Inspect context and usage for a routed disposable turn; verify routing, cost/subscription usage, and cache counters are not double counted.
- Desktop: Inspect context and usage in Desktop for the same turn; verify the same accounting.
- Cases: usage view `succeeded`; unavailable accounting is `reported` as unknown rather than inferred or double counted.
- Evidence references: redacted usage-view receipts and known-versus-unknown accounting references for each client.

### `context.compaction` — #446 (TUI missing; Desktop missing)
- TUI: Exercise automatic or manual compaction on a disposable long session; verify retained context, visible summary, and recovery from interruption.
- Desktop: Exercise compaction on the same session in Desktop; verify the same.
- Cases: compaction `succeeded`; interruption during compaction `recovered` with retained context preserved.
- Evidence references: redacted compaction summary and recovery receipts for each client.

### `context.diagnostics-navigation` — #447 (TUI missing; Desktop missing)
- TUI: Navigate between sessions and inspect diagnostics; verify selected session, project, and status are identified.
- Desktop: Navigate and inspect diagnostics using Desktop GUI controls; verify the same identification.
- Cases: navigation `succeeded`; a stale or missing session is `reported` or safely returns without changing the selected project.
- Evidence references: redacted navigation and diagnostics receipts for each client.

### `context.code-mode` — #448 (TUI missing; Desktop missing)
- TUI: Run a disposable Code Mode task and inspect results/failures; verify no permission or host boundary is broadened.
- Desktop: Run the same task from Desktop GUI controls; verify equivalent results, failures, and safeguards.
- Cases: Code Mode task `succeeded`; a disallowed call is `denied` with no boundary change.
- Evidence references: redacted result and boundary receipts for each client.

### `context.retrieval` — #449 (TUI missing; Desktop missing)
- TUI: Select a documented retrieval workflow and invoke the configured skill router on a disposable project; inspect selected skill and returned evidence.
- Desktop: Select the same workflow and invoke skill routing in Desktop; inspect the same in the GUI.
- Cases: retrieval/skill routing `succeeded`; an unavailable or out-of-scope skill is `failed_safely` or `denied` without widened access.
- Evidence references: redacted skill selection and result receipts for each client.

### `history.diff-undo` — #450 (TUI missing; Desktop missing)
- TUI: Review a disposable edit diff, perform safe undo, then resume; verify project state and prior conversation are preserved.
- Desktop: Review the diff, use safe undo, and resume from Desktop GUI controls; verify the same.
- Cases: diff review and undo `succeeded`; interruption `recovered` with state preserved.
- Evidence references: redacted diff, undo, and resume receipts for each client.

### `history.fork` — #451 (TUI missing; Desktop missing)
- TUI: Fork a disposable session and continue the branch; verify original and branch remain independent.
- Desktop: Fork via Desktop GUI controls and continue; verify the same independence.
- Cases: fork `succeeded`; a conflicting or failed branch operation `failed_safely` and leaves the original preserved.
- Evidence references: redacted session and branch ancestry receipts for each client.

### `history.remote-control` — #452 (TUI missing; Desktop missing)
- TUI: Use a supported remote task control when configured, disconnect, and recover; verify state is reconciled without duplicate submissions.
- Desktop: Use the supported remote control in Desktop, disconnect, and recover; verify the same.
- Cases: remote control `succeeded`; disconnect `reported` or `recovered` without duplicate actions or charges.
- Evidence references: redacted remote task and reconciliation receipts for each client.

### `handoff.cross-client` — #435 (TUI missing; Desktop missing)
- TUI: Start work in terminal, disconnect/restart, resume in Desktop; also resume Desktop-started work in terminal and verify state. Include pausing/pending work and recovery in both directions using the [cross-client pause recovery procedure](#cross-client-pause-recovery-in-both-directions); if no pause control exists, record the gap.
- Desktop: Launch from Finder or Dock without shell bootstrap, resume terminal work in Desktop and Desktop work in terminal; verify project, worktree, diffs, tests, pending decisions, and jobs without repeated edits, submissions, charges, or grants. Exercise the Desktop GUI side of both pause-recovery directions; bundled-CLI use is not GUI evidence.
- Cases: `ordinary-handoff` `succeeded`; `terminal-to-desktop` `recovered`; `desktop-to-terminal` `recovered`; `after-restart` `preserved`; `pause-terminal-to-desktop` `recovered`; `pause-desktop-to-terminal` `recovered` (record the actual outcome and leave the gap open when pause or recovery is unsupported).
- Evidence references: redacted handoff receipts in both recovery directions for each client, including launch, version/digest, pending-state, fresh-decision, and no-duplicate verification references.

### `plugin.local-routing` — #185 (TUI missing; Desktop missing)
- TUI: Load the local-routing plugin on a disposable profile and exercise lead, adviser, and task signals; verify routing and denials without direct provider access.
- Desktop: Load the same plugin in Desktop and exercise the same signals; verify equivalent behavior and denials.
- Cases: expected route signal `succeeded`; disallowed direct-provider path `denied`.
- Evidence references: redacted routing-signal and denial receipts for each client.

### `plugin.engram-memory` — #435 (TUI missing; Desktop missing)
- TUI: Exercise the Engram plugin against isolated fixture state; verify approved memory retained and conflicting or denied changes not stored.
- Desktop: Exercise the same plugin and fixture state from Desktop; verify the same behavior and denial feedback.
- Cases: approved memory change `succeeded` and retained; conflicting or denied change `denied` with prior state preserved.
- Evidence references: redacted fixture memory-state receipts for each client.

### `plugin.engram-decision-review` — #438 (TUI missing; Desktop missing)
- TUI: Present a synthetic decision review form and exercise approve, deny, defer, and dismiss; verify missing or changed decisions require a fresh answer.
- Desktop: Present the same synthetic review in Desktop GUI controls and exercise each outcome; verify no bypass.
- Cases: approve `succeeded`, deny/defer/dismiss `denied` or `preserved`, and a changed decision `denied` requiring a fresh answer.
- Evidence references: redacted review-form receipts for each client.

### `plugin.prompt-preparation` — #434 (opt-in; TUI missing; Desktop missing)
- TUI: Exercise prompt-preparation invocation and bypass on a disposable request; verify suggestions do not replace input or skip required questions.
- Desktop: Exercise invocation and bypass through Desktop GUI controls; verify the same suggestions, dismissal, and bypass.
- Cases: invocation `succeeded`; dismissal/bypass `preserved` without blocking or silently changing input.
- Evidence references: redacted invocation and bypass receipts for each client. This row is documented opt-in and not enabled in the normal profile; do not enable it to collect evidence.

### `plugin.local-skill-router` — #449 (TUI missing; Desktop missing)
- TUI: Run the local skill router on a disposable request and inspect selected skill evidence; verify unavailable skills fail safely without widened access.
- Desktop: Run the same flow in Desktop and inspect selected skill evidence; verify the same safe failure.
- Cases: skill selection `succeeded`; unavailable skill `failed_safely` with visible failure and no wider permissions.
- Evidence references: redacted skill selection and failure receipts for each client.

### `plugin.tracker-reconciliation` — #185 (TUI missing; Desktop missing)
- TUI: Use disposable fixture tracker data to preflight and reconcile one task; verify no live tracker is modified without authorization.
- Desktop: Use the same fixture data in Desktop to inspect and reconcile one task; verify the same and no live modification.
- Cases: fixture reconciliation `succeeded`; unauthorized or live-tracker write `denied` with fixture state preserved.
- Evidence references: redacted fixture tracker receipts for each client.

### `plugin.dcp-compaction` — #446 (TUI missing; Desktop missing)
- TUI: Load the pinned DCP compaction plugin on a disposable session and inspect a compaction receipt; verify retained context and visible summary.
- Desktop: Load the pinned plugin in Desktop and inspect the receipt; verify the same retained context and summary.
- Cases: compaction `succeeded`; interrupted compaction `recovered` with retained context preserved.
- Evidence references: redacted DCP receipt identifiers for each client.

### `skill.catalog-selection` — #449 (TUI missing; Desktop missing)
- TUI: List curated skills in the normal profile and select a documented skill for a disposable task; verify the selected skill and output.
- Desktop: Open the curated skills list in Desktop and select the same skill from GUI controls; verify it runs without config edits and returns equivalent output.
- Cases: selected skill `succeeded`; an unavailable or disallowed skill is `failed_safely` or `denied` with the catalog preserved.
- Evidence references: redacted catalog and skill-selection receipts for each client.

### `skill.gsd` — #186 (TUI missing; Desktop missing)
- TUI: Select a GSD skill on a disposable planning task and inspect steps/output; verify planning-only boundaries.
- Desktop: Select the same GSD skill through Desktop GUI controls; verify the same boundaries and behavior.
- Cases: GSD selection `succeeded`; an implementation action outside planning is `denied` or `preserved`.
- Evidence references: redacted GSD selection and output receipts for each client.

### `mcp.gateway-connectors` — #437 (TUI missing; Desktop missing)
- TUI: Use a controlled loopback MCP fixture with a scoped key to discover an approved tool and read one fixture record; verify inference keys cannot access MCP and denied tools stay denied.
- Desktop: Use the same fixture from Desktop GUI controls to discover and read one record; verify the same denials and key scope.
- Cases: approved discovery/read `succeeded`; denied tool and inference-key MCP access `denied`.
- Evidence references: redacted loopback MCP receipts for each client.

### `mcp.optional-connectors` — #438 (TUI missing; Desktop missing)
- TUI: Verify disabled optional connectors remain unavailable; exercise one approved fixture connector and revoke it; verify revocation and changed scope require fresh authorization.
- Desktop: Verify the same unavailable connectors in Desktop; exercise and revoke the same fixture connector; verify fresh authorization is required.
- Cases: approved connector action `succeeded`; disabled/revoked or changed-scope access `denied`.
- Evidence references: redacted connector authorization and revocation receipts for each client.

## Checker and reporting

For each completed observation, add one record to a live evidence document and run:

```sh
python3 -B gateway/desktop_parity.py --evidence parity-evidence.json
```

The checker is read-only and offline. Exit `0` with `parity_established: true` requires complete passing live evidence for both clients and every capability; a gap exits `1`; malformed input exits `2`. Fixture documents never establish live parity. Do not treat a synthetic fixture pass, this checklist, or a single-client observation as acceptance. Report missing observations and unverified provenance separately.
