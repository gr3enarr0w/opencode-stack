# Two-host acceptance runbook (#427)

This runbook reconciles the shipped commands for a reproducible two-host acceptance run before migrating an existing client. It records no results: every scenario is unchecked until an acceptance owner records the actual pin, command, exit status, report, and gaps. Use disposable homes, synthetic stages, fixture credentials and supplied manager/transport doubles. Do not use a personal home, Keychain, running service, hosted provider or user memory for the automated lane. No personal cutover is part of this story.

## Lanes and evidence rules

Keep three kinds of evidence separate:

- **Automated fixture:** local disposable directories plus in-memory `launchctl`/systemd doubles or a simulated SSH transport that runs the helper locally. It proves the tested command contract, not a real service or GUI.
- **Local-only control:** one host with no remote endpoint or SSH destination. Local journal/store operations and local-only plans must succeed without contacting a remote host.
- **Manual live acceptance:** an explicitly authorized disposable macOS/Desktop account or disposable Linux host, with real clients and services. Record it separately; Windows and broader Linux client coverage remain best effort.

For every run record: repository commit and clean/dirty state, Python version, `versions.json` pins and installed component versions, host roles and domains, disposable home/stage/deployment paths (redacted as aliases if published), stage digests, injected doubles/failures, commands, exit statuses, statuses read back from reports/journals, preservation checks, and redacted evidence references. Never copy credentials, profile contents, session text, personal paths or raw evidence into this document.

For the client parity fields, collect independent terminal and Desktop records against one `pinned_release` and one non-secret effective-config digest as defined in [desktop parity](desktop_parity.md). Desktop records require Finder or Dock launch with `shell_bootstrap: false`, `gui_observed: true` and app-window observation. Validate a supplied live document with:

```sh
python3 -B gateway/desktop_parity.py --evidence parity-evidence.json
```

`--fixture` is structural only and is never live evidence.

## Scenario 1: fresh provisioning, repeat install and local-only control

Use two separate disposable homes `H1` and `H2`, separate stages, one shared deployment directory `D`, and a private generated profile `P` per host. Run from a clean checkout at the pin.

1. **Fresh macOS provisioning.** Preview, then apply, then read back the report and ownership state:

   ```sh
   python3 -B gateway/provision_mac.py --home "$H1" --gateway "$GATEWAY_SRC" --profile "$P1"
   python3 -B gateway/provision_mac.py --home "$H1" --gateway "$GATEWAY_SRC" --profile "$P1" --apply
   python3 -B gateway/provision_mac.py --home "$H1" --gateway "$GATEWAY_SRC" --profile "$P1"
   python3 -B gateway/install_inventory.py --home "$H1"
   python3 -B gateway/preview_install.py --home "$H1"
   ```

   `provision_mac.py` is a fresh installer plus resume/rollback for paths it owns. It must refuse an untracked client config, gateway directory, LaunchAgent batch or lifecycle journal; record that refusal without bypassing it. Activation and health in a live run require the unprivileged GUI user and approved Keychain setup described in the [provisioning guide](how-to/provision-mac.md). Automated runs use isolated homes and injected activation/health seams.

2. **Repeat installation.** Snapshot owned and unowned paths by mode, inode and bytes (or use the inventory/preview reports), rerun the same `--apply` command, and compare. The documented expectation is that runtime and migration steps skip already-applied work and the profile digest still matches ownership. Also run a second preview and record whether it is a no-op; do not call a repeated installer run a mutation-free no-op unless the observed report and snapshot show that.

3. **Customized adoption and exact recovery.** A pre-existing customized home is not adopted by `provision_mac.py`. Use the shipped reversible profile paths on a disposable copy: `python3 -B gateway/migrate_profile.py preview --home "$H2" --profile "$P2"` then `apply`, or `python3 -B gateway/trial.py --home "$H2" --adopt` after a verified trial. Both preserve unrelated settings as documented, and each has an explicit rollback (`migrate_profile.py rollback --home "$H2"`; `trial.py --home "$H2" --rollback-adoption`, interactive confirmation). Confirm custom agents, credential references, sessions, memory-like user notes and unmanaged files survive adoption and return byte-for-byte after rollback. Record that `provision_mac.py --rollback` cannot undo an adoption it did not own.

4. **Local-only control.** Run a one-host local `install_plan.py` preview (mode `local`) and a single-host `update_journal` flow with an explicit local runtime and no `ssh` or remote endpoint. Confirm the local-only plan avoids SSH and that local journal, delivery and outage operations succeed with socket creation denied in the fixture. Reuse `gateway/test_ssh_stage.py`, `gateway/test_outage_recovery.py` and the local-only cases in `gateway/test_update_journal.py`; record the exact test names and observed assertions.

## Scenario 2: independent TUI and Desktop clients

Launch terminal and Desktop independently against the same disposable project and pinned profile; neither launch depends on the other. Desktop must start from Finder or the Dock without shell bootstrap and show its real window.

For each client record discovery, one streamed response, one allowed delegated edit landing in the disposable project, one denied out-of-scope access with the target unchanged, correct token/usage accounting without double count, and session continuity after a client/server restart. Use the [terminal acceptance checklist](terminal-acceptance.md), [Desktop parity checks](desktop-parity-checks.md), [gateway streaming](gateway_stream.md) and [orchestrator acceptance](reference/orchestrator-acceptance.md) to select the probes. In particular:

- Fixture layer: run `gateway/test_gateway_stream.py` for authenticated streaming, denial, cancellation, reconnect and accounting contracts; `gateway/opencode/test_routing_integration.py` for synthetic-provider discovery/routing evidence; `gateway/opencode/test_context_usage_integration.py --binary B` for context/accounting observations; and `gateway/opencode/test_update_journal_integration.py` for the isolated two-host journal path.
- Manual layer: record native TUI checks and real Desktop GUI observations separately with the binary/application/embedded-runtime versions and config digest. A fixture pass or a shared backend response does not establish Desktop GUI behavior, permitted delegated editing, denial UI, or restart continuity in the actual client.

## Scenario 3: revoke credentials, lose network, reconnect and preserve work

Use synthetic credentials and a disposable loopback gateway. For both surfaces:

1. Disconnect before dispatch, during a stream and before final acknowledgement. Run the outage fixture:

   ```sh
   python3 -B -m unittest discover -s gateway -p 'test_outage_recovery.py' -v
   ```

   Record `unsent`, `uncertain` and completed-with-pending-acknowledgement behavior, no duplicate upstream dispatch, and preserved local files/session history.

2. Revoke the scoped credential and retry. The documented behavior is refusal without switching account, endpoint, provider or paid fallback. Confirm the journal contains no credential and local work remains. For a live check, follow [provider profiles](how-to/provider-profiles.md): revoke the old scoped key before removing a grant, then restart the client; do not spend provider credits to prove denial.

3. Stop the loopback listener, attempt reconnect and confirm `unreachable` without losing work, then restart the same authenticated endpoint and reconnect. Do not substitute a changed server identity or route. Ensure any live check is a separate authorized local-service run; automated fixtures use simulated in-process transports.

## Scenario 4: coordinated upgrade and forced rollback

The supported coordinated path is explicit, not automatic activation. Prepare an immutable plan, preview both hosts, apply explicitly, inspect status, then inject failures in fixtures.

```sh
python3 -B gateway/update_journal.py plan --deployment "$D" --plan "$PLAN"
python3 -B gateway/update_journal.py preview --deployment "$D" --runtimes "$RUNTIMES"
python3 -B gateway/update_journal.py apply --deployment "$D" --runtimes "$RUNTIMES"
python3 -B gateway/update_journal.py status --deployment "$D"
python3 -B gateway/update_journal.py resume --deployment "$D" --runtimes "$RUNTIMES"
python3 -B gateway/update_journal.py resume --deployment "$D" --runtimes "$RUNTIMES" --apply
python3 -B gateway/update_journal.py rollback --deployment "$D" --runtimes "$RUNTIMES"
python3 -B gateway/update_journal.py rollback --deployment "$D" --runtimes "$RUNTIMES" --apply
```

The installer entry point exposes the same validated local preview/resume actions:

```sh
python3 -B gateway/provision_mac.py --update-deployment "$D" --update-runtimes "$RUNTIMES"
python3 -B gateway/provision_mac.py --update-resume --update-deployment "$D" --update-runtimes "$RUNTIMES"
python3 -B gateway/provision_mac.py --update-resume --apply --update-deployment "$D" --update-runtimes "$RUNTIMES"
```

`resume` and `rollback` without `--apply` are previews. The CLI accepts only the documented local runtime JSON fields; simulated managers, SSH transports, callbacks and remote hosts are Python-API-only. The isolated two-host Linux/SSH fixture is `gateway/opencode/test_update_journal_integration.py`; `gateway/test_update_journal.py` covers the macOS managed-jobs doubles, interruption, drift refusal, rollback and repeat no-op. Record that the mixed macOS/Linux two-host run is assembled from these fixtures plus separate per-host runs, not from one shipped mixed-host launcher.

For compatibility gates, health-driven restoration, unreachable hosts, stale state and preserved newer edits, use the [upgrade rollback](upgrade_rollback.md) Python API (there is no CLI wrapper) and its fixture tests:

```sh
python3 -B -m unittest discover -s gateway -p 'test_upgrade_rollback.py' -v
python3 -B -m unittest discover -s gateway -p 'test_linux_services.py' -v
```

Force an upgrade failure by injecting a stage failure, activation failure, failed discovery/terminal/desktop health check, or unreachable host through fixture inputs. Verify the journaled failure names host/component/operation/message, redacted evidence is readable back, prior managed state/ownership generation is restored or reported as `rollback-incomplete`, and user-owned files, unrelated units, notes and private inputs survive. For a live macOS service failure drill, use only a disposable account and `gateway/lifecycle_live_acceptance.py`; never inject failures into a live installation. A real SSH staging failure is not simulated by creating a remote `current` pointer: `ssh_stage.py` never creates one.

## Scenario 5: repeat uninstall and preservation

Exercise uninstall twice in each fixture and record whether the second call is an explicit no-op or refusal; do not assume idempotence.

- macOS managed lifecycle (fake subprocess fixture, or `gateway/lifecycle_live_acceptance.py` in an unprivileged disposable GUI session): preview and apply `service_lifecycle.py uninstall --apply`, then repeat preview and apply. The documented first uninstall boots out and removes only verified owned live plists while retaining the backup and lifecycle journal; the repeated completed operation must change nothing and report already uninstalled. `service_lifecycle.py` uses the real home on live runs and has no `--home`; never point a live check at a personal account.
- Linux fixture/CLI with `--home "$H" --plan "$PLAN"`: `linux_services.py uninstall --plan "$PLAN" --home "$H"` preview, then `--apply`, then repeat both. A second uninstall is a read-only `rolled-back` no-op retaining the managed backup and existing data/settings.
- Installer rollback: preview and apply `provision_mac.py --rollback`; record a repeated rollback/install only after archiving retained backup/journal as documented. It refuses drift, unverified or unowned artifacts and retains runtime, Keychain items and unrelated files. Do not describe repeat installer rollback as idempotent unless the observed report proves it.

After every uninstall/rollback, compare seeded OpenCode configuration, sessions, custom agents, credential references, grants, memory-like notes, unrelated LaunchAgents/systemd units, data directories and host-specific private inputs by mode, inode and bytes. Retain the failure record and backup/journal for inspection; clean up only disposable roots after evidence capture.

## Results matrix (operator fills in)

| Scenario | Automated fixture observed | Manual live observed (separate) | Exit/status evidence | Preservation verified | Gaps |
| --- | --- | --- | --- | --- | --- |
| Fresh provisioning + repeat install | [ ] | [ ] | Pending | [ ] | Pending |
| Customized adoption + exact rollback | [ ] | [ ] | Pending | [ ] | `provision_mac.py` does not own adoption |
| Local-only control | [ ] | [ ] | Pending | [ ] | Pending |
| Independent TUI | [ ] | [ ] | Pending | [ ] | Pending |
| Desktop from Finder/Dock, outside shell | Fixture structural only | [ ] | Pending | [ ] | Real GUI evidence required |
| Discovery/stream/delegated edit/denial/accounting/restart | [ ] | [ ] | Pending | [ ] | Client restart continuity must be live-observed |
| Credential revocation + reconnect | [ ] | [ ] (authorized local service only) | Pending | [ ] | Pending |
| Coordinated upgrade + forced rollback | [ ] | [ ] (disposable only) | Pending | [ ] | Pending |
| Repeat uninstall (macOS and Linux) | [ ] | [ ] (disposable only) | Pending | [ ] | Pending |

## Precise pending paths

- **Mixed-host end-to-end runner:** no shipped command drives a macOS managed-jobs host and a Linux/SSH host plus independent TUI and Desktop clients in one run. The current pieces are `gateway/opencode/test_update_journal_integration.py` (two synthetic Linux hosts with simulated SSH), `gateway/test_update_journal.py` (macOS doubles), `gateway/test_upgrade_rollback.py` (local-home/double Python API), and the separate client probes listed above.
- **Real macOS activation and client GUI:** live `launchctl` registration, login-Keychain resolution, effective-profile routing, real TUI/Desktop requests and Desktop outside the shell remain manual, explicitly authorized checks. `gateway/desktop_parity.py` currently has no submitted live evidence.
- **Real SSH/remote transport and Linux systemd:** remote copying, host-key/agent authentication, real systemd activation/restart and firewall/port ownership remain unverified by fixture evidence. `gateway/ssh_stage.py` stages approved files only and never creates `current` or activates a service.
- **Adoption ownership:** `gateway/provision_mac.py` does not adopt a customized untracked home; reversible adoption is via `gateway/migrate_profile.py` or `gateway/trial.py`, with separate backups and rollbacks. A single installer-owned adopt-and-uninstall path remains unimplemented.
- **Linux upgrade scope:** `gateway/linux_services.py` and the update journal install an absent managed batch, recover interrupted activation and roll back by uninstalling owned units; upgrading an already installed Linux managed batch is refused during preflight.
- **Broader package and Windows coverage:** coordinated updates cover managed jobs/artifacts, owned Linux units and private-service inputs, not Python, LiteLLM, PostgreSQL or OpenCode binary upgrades. Windows clients and broader Linux desktop clients remain best effort and unverified.

## Required checks

Run from a feature branch and record actual output; this document does not claim any check ran:

```sh
./test.sh --changed origin/main
./test.sh --cli
python3 -B -m unittest discover -s gateway -p 'test_update_journal.py' -v
python3 -B gateway/opencode/test_update_journal_integration.py
python3 -B -m unittest discover -s gateway -p 'test_upgrade_rollback.py' -v
python3 -B -m unittest discover -s gateway -p 'test_outage_recovery.py' -v
python3 -B -m unittest discover -s gateway -p 'test_linux_services.py' -v
python3 -B gateway/lifecycle_live_acceptance.py   # separate authorized disposable-GUI live check
```

See [verification](reference/verification.md) for evidence and authorization boundaries. Do not run `./test.sh --comprehensive`, hosted inference or the live-service suite without explicit authorization.
