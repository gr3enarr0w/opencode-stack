# Isolated GSD Core installation

`gateway/gsd_install.py` provisions the pinned `@opengsd/gsd-core` release into an
owner-only directory without running npm or its lifecycle scripts. It downloads or
reads the exact npm tarball, verifies the sha512 SRI pin, extracts only the
`package/` payload, and records file digests beside the target. It never edits the
OpenCode client, gateway configuration, providers, credentials, or skills.

The macOS stack installer exposes this integration only when explicitly requested.
Normal preview, apply, and rollback runs without `--gsd-core` remain unchanged and
do not inspect, install, or remove GSD Core payloads.

## Installer opt-in

The managed target is `~/.config/rex/gsd-core`, with ownership state in
`~/.config/rex/.gsd-core.gsd-core.json` and the previous verified generation in
`~/.config/rex/.gsd-core.gsd-core.previous`.

Preview is read-only and reports the current GSD Core status, whether repair is
needed, and the planned step:

```sh
python3 -B gateway/provision_mac.py --profile "$HOME/.config/rex/providers.json" --gsd-core
```

Apply installs the pinned, verified payload after runtime preparation:

```sh
python3 -B gateway/provision_mac.py --profile "$HOME/.config/rex/providers.json" --apply --gsd-core
```

Repeat apply verifies the existing payload and skips downloading when it is already
current. If the source gateway does not contain `gsd_install.py`, opt-in preview or
apply reports a conflict; normal OpenCode provisioning and use are unaffected.

Roll back the managed payload with the same opt-in flag:

```sh
python3 -B gateway/provision_mac.py --rollback --gsd-core
python3 -B gateway/provision_mac.py --rollback --gsd-core --apply
```

Rollback preview reports `uninstall` only for a verified managed payload. Drifted,
unsafe, unmanaged, or malformed state blocks rollback for manual inspection. Leaving
out `--gsd-core` preserves any existing GSD Core payload.

## Standalone usage

The helper also works directly against an explicit isolated target, which is useful
for a disposable project or checkout:

```sh
python3 -B gateway/gsd_install.py check --target "$PWD/.opencode/gsd-core"
python3 -B gateway/gsd_install.py install --target "$PWD/.opencode/gsd-core"
python3 -B gateway/gsd_install.py rollback --target "$PWD/.opencode/gsd-core"
python3 -B gateway/gsd_install.py uninstall --target "$PWD/.opencode/gsd-core"
```

`install` accepts `--tarball` for an already downloaded archive, but still verifies
it against the pinned SRI digest. The target must be absolute and its parent must
already exist as a private directory. Installed files are mode `0600`, directories
are `0700`, and no archive links, traversal, duplicate paths, or unsigned payloads
are accepted.

## Repair and failure states

`check` is read-only and reports one of:

- `current`: the exact pinned version, integrity pin, and recorded files match.
- `absent`: no managed payload exists; explicit install is available.
- `missing`: ownership state exists but the payload is gone; install repairs it.
- `drift`: a recorded file was edited, added, or removed; install replaces the
  payload with the pinned verified copy and retains the pre-repair tree as the
  previous generation. Because that snapshot is not tied to a verified tarball,
  restoring it with `rollback` reports `incompatible` rather than `current`.
- `incompatible`: another installed GSD Core version or integrity differs from the
  pin; install adopts and repairs it, retaining the prior generation for `rollback`.
- `unmanaged`: a recognizable unmanaged GSD Core package at the matching version can
  be adopted by install; any other directory, or `unsafe` or `invalid_state`, is
  refused to preserve unowned or unsafe data. Inspect and fix ownership manually.

`install` on a repairable state prints the resulting status and report. Exit 0 means
`ok`; exit 1 means the action could not be completed safely. `rollback` restores the
retained previous verified generation, while `uninstall` removes only verified
managed payload, backup, and state. Both refuse drifted or unowned content instead
of deleting user data. Existing project files, third-party skills, OpenCode client
configuration, provider choices, credentials, and unrelated home files are
preserved.

## Verification

The offline fixture suite checks the pinned constants and integrity pin, safe
extraction, repeat install, repair, rollback, uninstall, refusal paths, and
preservation of representative project artifacts (`.git`, `.planning`, source and
documentation files, third-party skills, sibling `.opencode` files, and OpenCode
client configuration) across upgrade, rollback, and removal:

```sh
python3 -B -m unittest discover -s gateway -p 'test_gsd_install.py' -v
python3 -B -m unittest discover -s gateway -p 'test_provision_mac.py' -v
```

The isolated native integration check
[`test_gsd_install_integration.py`](../gateway/opencode/test_gsd_install_integration.py)
uses only an explicitly supplied OpenCode executable, disposable HOME/XDG and
project directories, a loopback company-only LiteLLM profile, and a loopback
company upstream. It verifies that the generated client has `default_agent`
`orchestrator` and `model` `local-gateway/auto`, only the `local-gateway`
provider, `provider.use` deny-all/allow-gateway policies, and no Forge provider,
connector, or MCP server. It overlays only the disposable loopback endpoint and
`enabled_providers` on that client, launches the normal interactive TUI with the
generated Auto model, observes Orchestrator (using Shift+Tab only if the installed
TUI ignores `default_agent`), completes one synthetic prompt, and keeps the GSD
Core payload current during the session. It then upgrades, rolls back, and
uninstalls the fixture payload while preserving the isolated project artifacts
and client configuration. It does not start the Desktop app, contact a hosted
provider, or write real user state:

```sh
python3 -B gateway/opencode/test_gsd_install_integration.py \
  --binary "$HOME/.local/bin/opencode"
```

The native check also runs the shared read-only company configuration checker and
persisted-session checker against its isolated client profile, gateway profile,
and the OpenCode SQLite stores discovered in the disposable tree (including
channel-specific names). It reads committed WAL data without checkpointing.
A failed store check reports fixture-relative paths, sidecar metadata, schema,
row counts, allowlisted JSON field shapes, separate SQL and JSON role counts,
and check results. It does not report prompt text or other raw row values. It is part of [`./test.sh --cli`](../test.sh)
through [`cli_regressions.py`](../gateway/opencode/cli_regressions.py). Record the
executable version and whether Orchestrator was visible on launch or selected by
Shift+Tab; a passing fixture does not establish a live provider or Desktop client
result.

## Manual TUI and Desktop checks

Desktop launch and an operator's installed profile are not exercised by the
automatic fixtures. Use the following non-destructive checks with an existing
company-only configuration; do not edit configuration, credentials, or project
files, and do not submit a prompt without separate billing authorization.

1. **Read-only company profile check.** Run the reusable checker against the
   effective client and generated or legacy gateway profile:

   ```sh
   python3 -B gateway/gsd_install.py check-company
   ```

   By default it reads `$OPENCODE_CONFIG` when set, otherwise
   `$XDG_CONFIG_HOME/opencode/opencode.json` or
   `~/.config/opencode/opencode.json`, plus
   `~/.config/rex/gateway/runtime/profile-litellm.json` (falling back to
   `~/.config/rex/gateway/litellm.json`). Pass explicit `--config` or `--gateway`
   paths for another location. The checker is read-only and reports JSON with
   `mode`, `read_only`, `ok`, per-check `checks`, safe `observed` names and
   aliases, and `failures`; it never prints or copies credential values, route
   keys, MCP headers, or prompt text. Exit 0 means all checks passed; exit 1
   reports missing, malformed, unsafe, or non-company configuration.

   It requires `default_agent` `orchestrator`, client `model`
   `local-gateway/auto`, a primary Orchestrator without a second coordinator
   provider, worker `general`/`explore` on `local-gateway/auto`, only the
   `local-gateway` provider and enabled provider, its `OPENCODE_GATEWAY_KEY`
   environment reference with a loopback or HTTPS endpoint, `provider.use`
   deny-all/allow-gateway policies, empty client MCP servers, and gateway
   `mcp_servers` empty with a company endpoint on every deployment and at least
   the `auto` and `work` aliases. Any serialized Forge reference fails the
   `no_forge` check. Use repeatable `--model-alias` options to require an exact
   client model roster (for example `--model-alias auto --model-alias work
   --model-alias company`); without it only `auto` and `work` are mandatory.
   GSD Core installation does not add providers, connectors, or MCP entries, and
   the GSD intake adapter's Forge source is optional (`requires_forge: false`).
2. **Read-only persisted session check.** When a test prompt is separately
   authorized and has completed in Desktop or the TUI, verify the persisted
   record with:

   ```sh
   python3 -B gateway/gsd_install.py check-desktop
   ```

   This runs the same company profile checks first, then opens `opencode.db`
   read-only (SQLite `mode=ro` and `query_only`) from
   `$XDG_DATA_HOME/opencode/opencode.db` or
   `~/.local/share/opencode/opencode.db` by default. Pass `--database`, or
   `--session ses_...` to select a specific persisted session; otherwise it
   checks the latest root session. It reports only safe labels, message counts,
   checks, and failure codes, never prompt text, titles, secrets, or raw database
   rows. The latest user turn must select `orchestrator` and
   `local-gateway/auto`, followed by at least one assistant message, with all
   following assistant messages using `local-gateway/auto`. In the native
   `session_message` schema, `type` identifies the turn and `seq` orders it.
   If the user payload omits a selection, the checker reads that selection from
   the matching `session_v2` row. It never uses that row to replace an explicit
   user selection or supply an assistant model. Missing files, malformed databases,
   or a session without a completed authorized turn exit 1 with failures such as
   `missing_session_store`, `unreadable_session_store`, `missing_session`,
   `missing_session_messages`, `session_agent`, `session_model`, or
   `session_assistant_model`. Do not send a prompt merely to satisfy this check
   without separate billing authorization. This verifies persisted evidence, not
   GUI rendering or a live provider response.
3. **Normal TUI launch.** In a disposable empty directory, launch the installed
   client in its normal interactive TUI, using `--standalone` to avoid attaching
   to a shared session, for example with
   `OPENCODE_DISABLE_AUTOUPDATE=1 opencode --standalone`. Confirm the footer
   shows the configured model name `Auto` and the active agent is `Orchestrator`.
   OpenCode 2.6.7's TUI may ignore `default_agent`, in which case press
   `Shift+Tab` until `Orchestrator` appears and record that startup required
   selection. Inspect the model selector to confirm only the company gateway
   aliases are present and no Forge provider is listed. Exit without submitting a
   prompt or editing project files, then remove the disposable directory.
4. **Desktop launch.** Open the installed OpenCode Desktop app normally configured
   with the same company-only OpenCode profile and a disposable empty project
   folder. Start a fresh session and confirm the agent picker shows `Orchestrator`
   (select it if the app ignores `default_agent`) and the model picker shows
   `Auto` plus only the company-configured gateway aliases. Confirm no Forge
   provider, connector, or MCP tool is available. Do not send a prompt unless
   separately authorized, do not save changes, and close the session and remove
   the disposable folder. Desktop GUI launch, picker presentation, and live
   provider behavior remain manual; automated coverage is limited to the shared
   company profile, terminal TUI observation, and persisted-session checker above
   (which can inspect a Desktop-produced record without writing to it when given
   the live paths). Record the app version, observed agent/model, model roster,
   and any unverified or missing Desktop surface separately from the fixture
   results.
