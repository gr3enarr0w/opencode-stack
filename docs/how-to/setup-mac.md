# Stage macOS setup and provision managed job files

Run from the checkout with Python 3. Setup separates inventory, staging, and explicit provisioning. It does not install runtime dependencies, migrate user configuration, or load, unload, or start any jobs. Provisioned files in `~/Library/LaunchAgents` may be picked up at a later login; use an isolated stage if you do not want files placed there.

## Preview and check prerequisites

```sh
python3 gateway/setup_mac.py
python3 gateway/setup_mac.py --prerequisites
```

Preview inventories known paths in the current home. `--home /absolute/path/to/home` selects a disposable home. The report shows known installation files, possible duplicate configs, and names of active client environment overrides without printing their values. Inspect those overrides locally before deciding which config OpenCode uses; inventory does not resolve all effective settings (for example, project config).

Every setup report also includes a read-only `handoff` section that keeps setup as the single preview command while preserving the separate lifecycle and trial boundaries. It reports the managed LaunchAgent and service-lifecycle state and lists the exact `gateway/service_lifecycle.py` preview and confirmation commands for that state. It never calls `launchctl`, activates a service, or rolls back lifecycle-managed files. When `OPENCODE_TRIAL_GATEWAY_URL` is configured, the handoff runs `gateway/trial.py --preflight` read-only and reports fresh, existing or staging state, key presence only, and the explicit trial commands. It does not print the URL, key value, or ordinary client settings. Without that environment variable it reports `not-configured` and the private variables to supply; review `trial.md` before launching or adopting a trial. The handoff reports manual inspection, not commands, for drifted or unverified lifecycle records.

`--prerequisites` adds the existing host preflight: tool and runtime availability and IPv4 loopback port checks. A missing prerequisite returns nonzero; an occupied port is a warning, not proof of which process owns it. This is a check for runtime use, not a gate on preparing or provisioning inactive files. It does not start or stop services.

On an existing installation, use `gateway/migrate_profile.py preview` separately to review how to retain your settings before any migration, and use `gateway/install_inventory.py` to review cleanup candidates. File presence is not proof of ownership. Setup never imports another user's configuration, credentials, grants, or memories.

## Prepare and provision

```sh
python3 gateway/setup_mac.py --profile /absolute/path/to/providers.json --prepare "$HOME/opencode-stack-stage"
python3 gateway/setup_mac.py --stage "$HOME/opencode-stack-stage" --profile /absolute/path/to/providers.json
python3 gateway/setup_mac.py --apply --stage "$HOME/opencode-stack-stage" --profile /absolute/path/to/providers.json
```

Add `--trial` to the prepare command on an existing installation. Choose a new absolute path outside known installation paths and client config overrides, with an existing parent owned by you and not writable by other users. Symlink traversal is refused. Templates come from the checkout's `gateway` directory by default; `--gateway` selects a different absolute template directory. Stage only from trusted templates and review their commands before applying.

The provider input is the same as for `gateway/provider_profiles.py`: `profiles` and `routes`, with optional `helpers`, `routing`, and `connectors`. Supply required credentials by environment variable. `--no-paid` rejects paid routes; `--recovery` requires `--no-paid`. The report identifies fixed or dynamic `auto` and `work` routing.

Preparing writes owner-only `opencode.json`, `litellm.json`, `configs.ownership.json`, `LaunchAgents/`, and `LaunchAgents.ownership.json`. It never reuses or overwrites a stage. `configs.ownership.json` records the SHA-256 hashes of the generated JSON files, and `LaunchAgents.ownership.json` records the staged job hashes. These private manifests check file integrity and refuse edited, linked, missing, unsafe, or replaced staged files; they do not authorize execution or establish provenance. Preview or apply with `--stage` verifies the generated files against `configs.ownership.json` even without a provider profile. The plists use the gateway directory embedded in the templates, not the staged JSON automatically. The second command validates and previews the exact job batch without changing the home. Only `--apply` provisions the job files; it refuses existing unmanaged destinations, even when their bytes match. OpenCode settings, provider grants, and user state remain untouched.

## Repeat, recover, and check drift

- Repeat `--apply --stage BUNDLE` with the same bundle, or use `--apply` without a stage to use the retained managed batch. A completed, unchanged batch is not rewritten. The initial apply requires a stage.
- Preview with `--stage BUNDLE` to verify the staged config and job manifests and check installed job drift. A missing, malformed, or unsafe manifest, a changed staged file, a symlink redirect, or an extra hard link is refused without changing the home or the stage. Add `--profile` with the original generation flags to compare both staged JSON files against freshly generated output as well. Plain preview also inspects the retained batch if present. These checks do not verify that OpenCode loaded the config or plugins.
- For an interrupted apply with a ready backup, preview the retained batch and rerun `--apply` to finish, or choose `--rollback`. For interrupted rollback, rerun `--rollback`, not apply. An incomplete backup with no `ready` marker or a drifted batch needs manual inspection; do not delete or overwrite unexpected files to force recovery.
- Use `python3 gateway/setup_mac.py --rollback` to remove matching managed files before lifecycle activation. Once the lifecycle journal exists, use the reported `gateway/service_lifecycle.py uninstall` or `recover` instructions so launchd registrations are checked first. If the batch was already uninstalled, `--rollback` refuses without changing the home and directs you to archive the retained backup and lifecycle journal. The private `Library/LaunchAgents/.opencode-stack-managed-jobs` record retains expected files and rollback state. Review and archive it before provisioning a new batch. Setup preserves unrelated files, parent directories and staging data.

## Nonbillable health

Against an already running, trusted loopback gateway:

```sh
python3 gateway/setup_mac.py --health --stage "$HOME/opencode-stack-stage"
```

Set `OPENCODE_GATEWAY_KEY` to the scoped key for that service. The check validates the staged `local-gateway/auto` alias and exact loopback endpoint, then uses only `GET /v1/models` to confirm `auto` and `work` are exposed; it sends no inference, follows no redirects, and fails if the service or roster is unavailable. Use `--port` only if the staged endpoint matches that port. Add `--profile` to also check generated-config drift. Health reads the staged client directly and does not replace the stage manifest check used by preview or apply.

This is not runtime installation or activation. Setup previews files and hands off explicit `service_lifecycle.py` activation and `trial.py` commands without running them. Wiring the generated JSON into the effective OpenCode and LiteLLM configuration, setting up or verifying Strands, Engram, DCP and skill plugins, and confirming loaded plugins and effective routing in a live OpenCode session remain separate work.

## Isolated fresh acceptance rehearsal

Run the disposable acceptance rehearsal on a Mac from the checkout:

```sh
python3 -B gateway/acceptance_mac.py
```

It creates a private temporary home, uses the checkout's seven real LaunchAgent templates, and drives the setup CLI through fresh preview, generation, staging, managed job provisioning, repeat provisioning, private input preview and provisioning, wrapper syntax validation, wrong-order refusal, simulated lifecycle activation, rollback, uninstall, and repeat rollback refusal. It seeds unrelated user files and verifies they are preserved. Platform checks include macOS `plutil -lint` for staged plists when available. `launchctl` and `security` shims make any accidental invocation fail loudly, and lifecycle registration uses an in-memory launchctl double rather than the logged-in domain. It never reads or writes user Keychain items, personal profiles, home state, or network listeners, and it prints a JSON report containing only isolated checks and fixture labels.

The rehearsal does not replace device-only activation: create private Keychain items for actual credentials through approved local flows, provision or migrate the database and local model runtimes, check the chosen loopback ports and listeners, bootstrap the managed LaunchAgents in the logged-in GUI domain, and verify the effective client alias, loaded plugins, gateway roster, and any authorized inference in a live session. Its regression test is `python3 -B -m unittest discover -s gateway -p test_acceptance_mac.py` or the default unit discovery.

## Isolated ephemeral Keychain acceptance

On an unprivileged macOS GUI session, run the separate Keychain acceptance harness:

```sh
python3 -B gateway/keychain_live_acceptance.py
```

It creates a disposable private home and an ephemeral Keychain at `Library/Keychains/opencode-acceptance.keychain-db` inside that home using the real `/usr/bin/security` CLI and fixture-only credential values. This fixed non-login name keeps isolated unlock working; macOS refused `unlock-keychain` with status 51 when the isolated file used the login filename. It drives the setup CLI through fresh preview, prepare, managed LaunchAgent apply, private service-input provisioning and wrapper syntax validation. It then previews, creates, verifies, repeats and cleans up only the isolated Keychain items with the real `/usr/bin/security` CLI, and verifies that seeded unrelated home files and a sibling Keychains entry remain unchanged while the isolated home's production `login.keychain-db` path stays absent. The generated production wrapper is left unchanged and checked separately for its `$HOME/Library/Keychains/login.keychain-db` and service references and with shell syntax validation; it is not executed against the ephemeral Keychain, and real login-path lookup remains a separate verification. A failed run attempts to remove the managed Keychain and disposable temporary root before reporting a safe diagnostic. Failure diagnostics identify the failing acceptance stage, `security` operation, exit status, and a small set of recognized error categories such as item-not-found or user-interaction-not-allowed; they do not print fixture values, passwords, or absolute paths. This keeps host failures diagnosable without reading or modifying real credentials.

By default it never opens or modifies the caller's real login Keychain, keychain search list, LaunchAgents, services or provider credentials, and it does not load jobs or prove a fresh-device installation. Offline regressions inject a fake `security` command:

```sh
python3 -B -m unittest discover -s gateway -p 'test_keychain*.py'
```

### Explicit VM-only login Keychain lookup

Only in a clean, disposable macOS VM GUI account (never a personal or shared account), opt in to checking the real generated wrapper against that account's real login Keychain:

```sh
python3 -B gateway/keychain_live_acceptance.py --vm-login-keychain
```

This keeps the default isolated behavior unchanged and adds fixture-only checks against `$HOME/Library/Keychains/login.keychain-db`. On a fresh Tahoe 26.6.2 VM, a login Keychain file with mode `0644` was refused. Before changing any login Keychain items, verify the file is owned by the account, is a regular file, and is not a symlink; in a disposable VM only, restrict its mode to `0600` if needed. Never change or use personal Keychains. The harness refuses if any target fixture service already exists; it does not delete or overwrite existing credentials. It then adds only the fixture services for the disposable account, executes the unchanged generated wrapper with a fixture-only dummy service launcher that records SHA-256 hashes rather than values, and confirms the wrapper resolved every fixture credential from the real login Keychain. The launcher starts no gateway, opens no network listener, sends no inference request, and writes no secret to stdout, stderr, the report, or diagnostics. Cleanup removes only the exact fixture service items created by that run and verifies they are gone; it never deletes, unlocks, or replaces the login Keychain file or unrelated items. A failed run also removes created fixture items before reporting a safe diagnostic.

This opt-in still does not test real provider credentials, service launch, launchd registration, or effective OpenCode configuration. If a run is interrupted before cleanup or reports incomplete login Keychain cleanup, remove only the named fixture services from the disposable VM account, for example with `/usr/bin/security delete-generic-password -a "$(id -un)" -s SERVICE "$HOME/Library/Keychains/login.keychain-db"`, then repeat the preflight; do not run it in an account whose credentials you need to keep.

## Regression suite

The setup regression suites are `python3 -m unittest discover -s gateway -p 'test_setup*.py'` and `python3 -m unittest discover -s gateway -p test_acceptance_mac.py`. They run the setup CLI as a subprocess against disposable homes, real managed file transactions, and a test-only loopback HTTP endpoint; the acceptance rehearsal adds the isolated seven-template walk through without using launchd, Keychain, or billable providers.
