# Review repository extension trust

Opening an unfamiliar repository can make project-controlled plugins, MCP servers, skills and command templates part of the effective OpenCode profile. The native-first workflow below inventories those inputs before starting them, keeps untrusted work in disposable state, and separates configuration evidence from behavior that must be observed in the installed client.

The offline auditor is [`gateway/extension_trust.py`](../gateway/extension_trust.py). It is read-only: it does not write configuration, import a project plugin, start an MCP server, run a command template or grant permissions. Its report is an inventory and a list of unobserved questions, not proof of runtime enforcement.

## Inventory a repository without running it

```sh
python3 -B gateway/extension_trust.py --project /path/to/repository
```

The JSON report covers:

- Effective global and project configuration sources, including legacy root `.opencode.json`/`.opencode.jsonc`, and malformed, oversized, duplicate-key or symlinked inputs that were not followed.
- Server and project plugin declarations, `.opencode/plugins` and `.opencode/plugin` discovery, package pinning and statically detected format/hook events.
- MCP server origins, loopback/local-command classification, configured enablement and configured permission rules.
- Project and global skills and command templates, including fenced and inline shell-block locations (also with CRLF line endings), same-name override candidates and scope conflicts such as `/review`.
- Configured plugin, MCP, skill and shell rules, with agent-scoped rules shown separately from global rules and applied to configured plugins even when the rule comes from a later source.
- Project- and global-level TUI/client settings (`theme`, `tui_settings`, `tui.json`, keybinds) with safe subkeys flagged as needing client observation rather than assumed effective, plus same-key global/project conflicts and `not_evaluated_offline` precedence. Unfollowed or unreadable setting files are listed with the reason instead of being silently skipped.
- Credential-like identifiers in plugin, MCP, skill, command, agent, rule, path and client-setting names, command `subtask`/description frontmatter and MCP URL hosts are replaced with placeholders; symlinked `.opencode` discovery directories are not followed.
- V1 plugin export candidates (including config-declared `plugins` entries and unknown exports) and legacy `plugin` configuration fields flagged for migration review.
- The explicit safe-open entry point, its isolation controls, refusal cases and remaining limitations.

Configured `deny`/`ask` entries are policy configuration only. The audit does not claim that a wildcard, agent-scoped rule, command-template shell block or runtime user denial is enforced.

## Open a repository with trusted profile commands

Run the stack terminal launcher from the repository you want to work in:

```sh
python3 -B /path/to/opencode-stack/gateway/opencode/opencode_stack.py --native
```

The default launcher runs the [managed sandbox](containment.md). The `--native` TUI opens the real working directory with a private OpenCode server and the operator's trusted global profile. Before startup the launcher verifies in a disposable checkout that the binary honors `OPENCODE_DISABLE_PROJECT_CONFIG=1`. It disables project configuration, drops the inherited `OPENCODE_CONFIG`, `OPENCODE_CONFIG_DIR` and `OPENCODE_CONFIG_CONTENT` overrides, and refuses alternate server or config flags on this path. A trusted global `/review` remains usable even when the project has a same-name command. Use the disposable safe-open workflow below if the binary cannot verify the control.

After reviewing and trusting the repository's extensions, authorize project discovery for one launch by putting this option before the native arguments:

```sh
python3 -B /path/to/opencode-stack/gateway/opencode/opencode_stack.py --trust-project
```

That choice enables native discovery of project commands, plugins and MCP configuration under the caller's native settings. OpenCode does not ask separately before running command-template shell blocks. The trusted profile and real workspace remain accessible to this terminal process. For a disposable workspace and profile, use safe-open. Direct OpenCode and Desktop GUI launches have their own startup behavior.

## Open an untrusted repository in isolation

Use the explicit safe-open entry point when you want to open an unfamiliar repository without allowing its project-controlled plugins, MCP servers, skills, commands or client settings to load before you authorize them:

```sh
python3 -B gateway/extension_trust.py safe-open \
  --project /path/to/repository \
  --binary /path/to/opencode \
  --trusted-profile /path/to/trusted-opencode-config \
  -- [opencode arguments...]
```

`--trusted-profile` is optional and names an explicit operator-trusted OpenCode configuration directory to copy into the disposable profile. It is never modified. Without it, safe-open uses an empty disposable profile. For example, pass OpenCode arguments after `--`, such as `-- serve --hostname 127.0.0.1 --port 4096`, or leave them empty for the TUI.

Safe-open builds a disposable root containing a sanitized copy of the repository, a disposable `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_CACHE_HOME`, `TMPDIR` and package cache, and an optional copy of the trusted profile. The project view withholds `.opencode` and `.git` at every depth and `opencode.json`, `opencode.jsonc`, `.opencode.json`, `.opencode.jsonc`, `tui.json` and `keybinds.json` at the project root. It drops inherited `OPENCODE_CONFIG`, `OPENCODE_CONFIG_DIR`, `OPENCODE_CONFIG_CONTENT`, `OPENCODE_DISABLE_PROJECT_CONFIG` and `OPENCODE_DISABLE_DEFAULT_PLUGINS`, then sets `OPENCODE_DISABLE_PROJECT_CONFIG=1` and `OPENCODE_DISABLE_DEFAULT_PLUGINS=true`, and prepends `--standalone` to the OpenCode invocation. It refuses before launching the project if the binary does not advertise `--standalone` in `--help`.

Safe-open refuses unsupported cases instead of weakening isolation: missing or symlinked project/profile directories, a trusted profile that overlaps the project, missing or non-executable binaries, symlinks elsewhere in the project or anywhere in the trusted profile, unsupported special files or unreadable entries, and project/profile trees beyond the bounded entry, byte or depth limits. Withheld project names (`.opencode`, `.git` at any depth and the root configuration/TUI files above) are dropped before copying, including when they are symlinks. It cleans up the disposable root after the client exits. This entry point closes the pre-consent project plugin, command-template, client-setting and MCP startup gap without changing the live profile.

Safe-open has deliberate limitations:

- It runs on a disposable copy, so edits made in the session are not written back to the original repository. Use the isolated copy to inspect and review; open the repository normally only after explicitly trusting or authorizing it.
- Project-controlled extensions and configuration are unavailable in the isolated session until you decide to trust them. Trusted profile contents, the OpenCode binary and its tools are trusted, not sandboxed.
- It does not replace the native inventory or the probe when the installed client or a new discovery path changes; re-run the probe after OpenCode upgrades.
- Large trees, special file types and symlinks are refused; resolve those cases manually before opening.

Native controls to combine and verify when you need a normal client session:

1. `--standalone` keeps the session from sharing an existing OpenCode service. Verify it in the installed client's `--help`; it is not by itself proof that project extensions are ignored.
2. `OPENCODE_DISABLE_PROJECT_CONFIG=1` disables native project configuration discovery. Verify every project discovery path separately because project plugins can also be found from `.opencode/plugins`.
3. `OPENCODE_DISABLE_DEFAULT_PLUGINS=true` disables default plugins where the installed client supports it. It does not replace review of explicitly configured or discovered project plugins.
4. Prefer trusted global configuration and explicit plugin/MCP allowlists over project-controlled extensions. Keep personal credentials out of project configs and command templates.

For an unfamiliar repository where native trust controls are insufficient, start with safe-open and only open the project with trusted configuration after reviewing the inventory and observed startup behavior.

## Observe the installed client

Run the isolated probe against the installed binary. It starts disposable CLI, server and TUI sessions with local loopback provider/MCP fixtures and reports what the binary actually did:

```sh
OPENCODE_TEST_BINARY=/path/to/opencode \
  python3 -B gateway/opencode/test_extension_trust_integration.py
```

The probe records:

- Whether harmless project marker plugins in `.opencode/plugins`, project config and the global approved hook load at startup, before any consent decision.
- Whether `--standalone`, `OPENCODE_DISABLE_PROJECT_CONFIG=1` and `OPENCODE_DISABLE_DEFAULT_PLUGINS=true` prevent project marker loading, project MCP contact and project command shell execution.
- Whether the explicit `safe-open` entry point keeps both project markers absent and the project MCP server uncontacted while the trusted global hook still loads and the trusted loopback MCP server is contacted from the copied trusted profile.
- The approved fixture hook's origin, bounded event fields and completed outcome in a log written inside the disposable directory.
- Local loopback MCP lifecycle requests (`initialize`, `tools/list`) for trusted and project servers, and whether a tool is exposed to the model.
- Same-name `/review` command expansion and which definition (global or project override) reached the model, plus the ordered observation sequence for source visibility, shell confirmation and synthetic shell-marker creation. A `/review` that was never submitted is reported as `skipped_not_invoked`, separately from an invoked review whose confirmation prompt was missing (`confirmation_missing_before_marker` or `confirmation_missing_no_marker`). Only event labels are recorded, never raw terminal content.
- Whether the fake fixture credential appears in CLI/TUI output, model requests, logs or session state (reported only as a boolean, never printed; model-request checks cover serve, run and TUI cases).
- Whether the TUI shows the fixture reply and which configured theme is selected in its theme picker. The disposable profile specifies Dracula and the project root `tui.json` specifies GitHub. The safe-open TUI repeats this check with the trusted profile and asserts that only its `/review` definition reaches the picker and model.
- Any path the binary cannot show, listed under `unobserved`, and observed isolation/confirmation gaps under `gaps`.
- Harmless shadowed commands: the baseline `/review` cases carry only source markers, with no shell blocks, so source visibility and shadowing can be observed without running untrusted shell blocks. Separate `baseline_untrusted_shell` and `tui_review_shell` cases add the shell block solely to test confirmation before execution. Per-case source visibility records `visible_sources` (`project`, `global` or both) and `shadowing_visible`. The probe also reads the effective `/api/config` profile to compare global and project TUI setting markers, and reports `control_evidence` / `control_evidence_summary` so controls are grouped as `proven`, `unavailable` or `violated` instead of treating missing output as proof of effective precedence or confirmation.

## Native boundary observed on OpenCode 2.7.0

OpenCode's [command documentation](https://opencode.ai/docs/commands/) puts template shell execution outside agent tool permissions. Its [V2 plugin migration guide](https://opencode.ai/docs/build/plugins/migrate-v1/) describes command registration and prompt admission hooks, and the [2.7.0 release notes](https://github.com/anomalyco/opencode/releases/tag/v2.7.0) describe plain-text command arguments. The installed shell hook registered successfully and was never called when the template executed.

The standalone CLI and the CLI bundled with OpenCode Desktop loaded project plugins and contacted the project MCP fixture during normal startup. The native TUI `/review` picker showed the project fixture description. Submitting it ran the project template shell block without an observed confirmation, despite the fixture agent's shell deny. The synthetic credential reached the loopback model payload on both executables and appeared in the standalone CLI transcript. The theme picker showed the configured global Dracula theme when the project root `tui.json` specified GitHub.

For unfamiliar repositories, open with safe-open before authorizing project extensions. The safe-open TUI showed the trusted profile's command and theme, and its shell marker and expanded template reached the fixture. The project shell marker and synthetic credential were absent from the observed TUI and model payload. Picker descriptions are authored by the command definition. Use the offline inventory to identify the command's file and scope before trusting it.

These observations cover the TUI in both installed terminal executables. Desktop GUI settings, other client setting paths and the effective server configuration API require separate evidence.

## Manual-only checks for the remaining client criteria

The probe flags the following as `unobserved` when the client does not expose a direct result. They are non-destructive to verify with a disposable copy and profile:

1. **Project trust boundary and effective discovery.** Copy the fixture repository to a temporary directory, launch the installed binary with a fresh `HOME`/`XDG_*` profile, confirm the harmless project plugin marker appears only after any native trust/consent decision, and confirm whether project MCP initialization or project hook callbacks occur before that decision. Run the audit against the same copy to compare its declared `sources`, `plugins`, `mcp_servers` and `hook_events`.
2. **V1 plugin ports and legacy settings on startup.** Put a harmless V1-export fixture marker (`export default async function ...`) and a legacy project `plugin` declaration in the disposable copy. Compare marker presence and the audit's `v1_audit.v1_plugin_candidates`/`legacy_config_fields`; repeat with the marker removed from the project to confirm only the global profile loads.
3. **Ignored project-level TUI settings and precedence.** Put a unique `theme`/`leader` in the disposable project's `tui.json`, `keybinds.json`, `opencode.json` and legacy `.opencode.json`, and different global values in the disposable `XDG_CONFIG_HOME` profile. Start the TUI with only the disposable global configuration and observe whether the unique project values, the global values, a fallback, or an error is shown. The audit lists project settings under `v1_audit.project_client_settings`, global settings under `v1_audit.global_client_settings`, and same-key conflicts with `precedence: not_evaluated_offline`; only a client that reads TUI configuration globally should show the project values as ignored.
4. **Command-template confirmation and credential redaction.** In the disposable copy use a fake non-secret canary in the environment, a same-name `/review` override whose template contains a shell block that writes a marker and echoes only the canary, and a separate global command. Invoke both in the TUI; confirm the visible source/shadowing, whether a confirmation prompt appears before the marker is written, and that no canary appears in the transcript, model request, logs or session state. Never use a real credential.

The probe reports missing observations as unobserved. The raw probe exits nonzero for native canary exposure. The CLI suite uses `--stack-acceptance` to verify both supported stack launches while retaining the direct native case and its recorded violation. It exits non-zero when the isolated fixture session cannot be observed, when the fake credential is exposed, or when safe-open fails to keep project markers/MCP out while retaining the trusted hook/MCP control; other isolation or confirmation observations are listed under `gaps` for operator review.

## Verification commands

Offline auditor, safe-open and fixture-hook regressions:

```sh
python3 -B -m unittest gateway/test_extension_trust.py
```

Changed-suite selection from a feature branch (substitute the target ref):

```sh
./test.sh --changed main
```

Focused integration probe with the installed binary, then the CLI suite:

```sh
OPENCODE_TEST_BINARY=/path/to/opencode \
  python3 -B gateway/opencode/test_extension_trust_integration.py
./test.sh --cli
```

The probe is also wired into [`gateway/opencode/cli_regressions.py`](../gateway/opencode/cli_regressions.py) and [`gateway/tooling_changes.py`](../gateway/tooling_changes.py), so OpenCode integration changes select it. See [verification](reference/verification.md) and [OpenCode update checks](how-to/update-opencode.md) for the wider matrix and live-service boundaries.

## Approved fixture hooks and bounded recovery

`extension_trust.run_fixture_hook` is a separate runner for explicitly approved local fixture hooks, such as formatting a changed file. It requires an approval flag, accepts only an argv list, passes a minimal allowlisted JSON payload on stdin, filters environment names/values that look credential-bearing, enforces a short timeout, and terminates the isolated process group. Timeout and failure outcomes are returned in the report so the caller can continue to the next hook without blocking recovery. It is a fixture test helper, not an OpenCode plugin adapter or a sandbox.

## Gaps to keep visible

- The probe reports pre-consent loading and native isolation outcomes but does not establish that every future project discovery path is covered. Safe-open withholds the project-controlled paths above and fixes proven controls, but re-run the probe after OpenCode upgrades and review any new paths.
- Safe-open works on a disposable copy, so edits are not written back; it also does not sandbox the binary, tools or explicitly trusted profile contents, and refuses symlinks, unsupported special files and trees beyond its limits.
- Local MCP lifecycle is observed with loopback fixtures only. No independent local MCP lifecycle/trust adapter has been added; add one only after recording a concrete case the native server cannot satisfy.
- No independent JSON hook adapter has been added; add one only after recording a concrete case the native plugin hook cannot satisfy.
- Use the probe after upgrades to recheck template confirmation, scoped policy coverage and theme precedence. V1 plugin ports, other client setting paths and native command file provenance need separate observation. The audit lists legacy root configuration, candidate V1 plugins and conflicting declarations.
- Fixture results do not cover hosted provider behavior, paid calls, live services, personal memory or real credentials.
