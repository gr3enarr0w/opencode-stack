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

The native check is also part of [`./test.sh --cli`](../test.sh) through
[`cli_regressions.py`](../gateway/opencode/cli_regressions.py). Record the
executable version and whether Orchestrator was visible on launch or selected by
Shift+Tab; a passing fixture does not establish a live provider or Desktop client
result.

## Manual TUI and Desktop checks

Desktop launch and an operator's installed profile are not exercised by the
automatic fixtures. Use the following non-destructive checks with an existing
company-only configuration; do not edit configuration, credentials, or project
files, and do not submit a prompt without separate billing authorization.

1. **Read-only profile check.** Inspect the effective OpenCode client
   configuration with a read-only parser (for example the file named by
   `$OPENCODE_CONFIG`, or `~/.config/opencode/opencode.json` by default). The
   following prints only non-secret names and aliases:

   ```sh
   OPENCODE_CONFIG="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.json}" \
   python3 -B - <<'PY'
   import json, os
   from pathlib import Path
   config = json.loads(Path(os.environ["OPENCODE_CONFIG"]).read_text(encoding="utf-8"))
   provider = config.get("providers", {}).get("local-gateway", {})
   print("default_agent:", config.get("default_agent"))
   print("model:", config.get("model"))
   print("providers:", sorted(config.get("providers", {})))
   print("models:", sorted(provider.get("models", {})))
   print("enabled_providers:", config.get("enabled_providers"))
   print("policies:", config.get("policies"))
   print("mcp_servers:", sorted(config.get("mcp", {}).get("servers", {})))
   PY
   ```

   Confirm `default_agent` is `orchestrator`, `model` is `local-gateway/auto`,
   `providers` contains only `local-gateway`, `policies` denies `provider.use` on
   `*` and allows it only on `local-gateway`, and `mcp_servers` contains no Forge
   server. Check the active company gateway profile too (for example the generated
   `~/.config/rex/gateway/runtime/profile-litellm.json` or the legacy
   `~/.config/rex/gateway/litellm.json`): `mcp_servers` is empty, every
   `model_list` alias is a company-approved alias, and no route or connector
   requires Forge. Never print or copy credential values (`master_key`, `api_key`,
   or environment values); compare names and aliases only. GSD Core installation
   does not add providers, connectors, or MCP entries, and the GSD intake adapter's
   Forge source is optional (`requires_forge: false`).
2. **Normal TUI launch.** In a disposable empty directory, launch the installed
   client in its normal interactive TUI, using `--standalone` to avoid attaching
   to a shared session, for example with
   `OPENCODE_DISABLE_AUTOUPDATE=1 opencode --standalone`. Confirm the footer
   shows the configured model name `Auto` and the active agent is `Orchestrator`.
   OpenCode 2.6.7's TUI may ignore `default_agent`, in which case press
   `Shift+Tab` until `Orchestrator` appears and record that startup required
   selection. Inspect the model selector to confirm only the company gateway
   aliases are present and no Forge provider is listed. Exit without submitting a
   prompt or editing project files, then remove the disposable directory.
3. **Desktop launch.** Open the installed OpenCode Desktop app normally configured
   with the same company-only OpenCode profile and a disposable empty project
   folder. Start a fresh session and confirm the agent picker shows `Orchestrator`
   (select it if the app ignores `default_agent`) and the model picker shows
   `Auto` plus only the company-configured gateway aliases. Confirm no Forge
   provider, connector, or MCP tool is available. Do not send a prompt unless
   separately authorized, do not save changes, and close the session and remove
   the disposable folder. Desktop is a manual GUI check; automated coverage is
   limited to the shared client profile and terminal TUI observation above.
   Record the app version, observed agent/model, model roster, and any unverified
   or missing Desktop surface separately from the fixture results.
