# Local Python LSP diagnostics and navigation

This guide covers the opt-in Python pilot for local language-server diagnostics, definitions, and references in the installed OpenCode 2.6.7 TUI/effective profile. Production profiles and generated defaults are unchanged. The implementation is [the scoped loopback bridge](../gateway/lsp.py); [focused fixtures](../gateway/test_lsp.py) and [the native-first CLI/TUI probe](../gateway/opencode/test_lsp_integration.py) exercise it with local state only, and [the isolated live probe](../gateway/opencode/test_lsp_live.py) exercises an explicitly installed language server.

## Check native controls first

The probe starts from the installed binary rather than assuming a V1 configuration migrated intact. Run:

```sh
python3 -B gateway/opencode/test_lsp_integration.py --binary "${OPENCODE_TEST_BINARY:-$HOME/.local/bin/opencode}"
```

The probe checks that the executable reports 2.6.7, records the effective tool catalog in an isolated profile, and reports any unqualified native `lsp` tool or tool schema mentioning a language server. It also runs real `opencode run` and TUI sessions against a deterministic local Python language-server fixture.

- If the probe reports a native LSP tool with diagnostics, definition, and reference operations, prefer that installed native capability and verify those operations in the target project before adding another server. This repository does not enable or change native LSP configuration, and the probe only records the native tool's presence and schema unless its operations are separately exercised.
- If the native tool is absent, disabled, or lacks the required operations, use the scoped bridge below.
- A passing fixture run does not establish that a real `basedpyright`, `pyright`, or `pylsp` installation, a hosted model, or the user's production profile behaves the same way.

The review evidence is the [V1 migration notes](https://opencode.ai/docs/migrate-v1/) and the [Claude Code tools reference](https://code.claude.com/docs/en/tools-reference). Neither is treated as proof of native OpenCode 2.6.7 LSP support: the installed binary and effective tool catalog are authoritative. The tools reference is also a reminder that ordinary text search (`read`, `grep`, `glob`) remains separate from language intelligence.

### Installed profile inventory (manual, read-only)

The probe above intentionally uses a disposable home and profile so automatic checks never read or execute the installed profile's plugins, MCP servers, credentials or memory. To inspect the installed profile itself without modifying it, run these read-only checks and keep credential values out of the record:

```sh
python3 -B gateway/credential_guard.py inventory \
  --config "${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.json}"
python3 -B gateway/code_mode.py profile \
  "${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.json}"
PATH="/opt/anaconda3/bin:$PATH" python3 -B gateway/lsp.py detect --require
```

`credential_guard.py inventory` reports configured plugin/instruction paths, provider environment names, credential references and permission scopes by field without printing values. `code_mode.py profile` reports declared permission actions and MCP `codemode` declarations. The following read-only summary prints configured plugin packages, MCP server names and types, tool keys and agent names without printing URLs, commands, environment values or credentials; pass the effective config path if `OPENCODE_CONFIG` is unset or a project config applies:

```sh
python3 -B -c '
import json, os
from pathlib import Path
path = Path(os.environ.get("OPENCODE_CONFIG", "~/.config/opencode/opencode.json")).expanduser()
config = json.loads(path.read_text(encoding="utf-8"))
servers = config.get("mcp", {}).get("servers", {})
plugins = config.get("plugins", [])
print(json.dumps({
    "config": str(path),
    "plugins": [entry.get("package") if isinstance(entry, dict) else entry for entry in plugins],
    "mcp_servers": sorted(servers) if isinstance(servers, dict) else [],
    "mcp_types": {name: server.get("type", "unspecified") for name, server in sorted(servers.items()) if isinstance(server, dict)} if isinstance(servers, dict) else {},
    "tool_keys": sorted(config.get("tools", {})) if isinstance(config.get("tools"), dict) else [],
    "agents": sorted(config.get("agents", {})) if isinstance(config.get("agents"), dict) else [],
}, indent=2))
'
```

Static declarations do not establish the runtime tool catalog. With explicit authorization, open a fresh installed-profile TUI session in a disposable project and record the tools actually offered to the model for one turn (without invoking tools), confirming whether an unqualified native `lsp` tool or a configured MCP integration supplies diagnostics, definition and references. Do not edit the installed profile for this check or report personal settings and secrets. If a native `lsp` tool is present, exercise those native operations before using the bridge below. Otherwise the installed inventory shows only the baseline tools, and the scoped bridge supplies the pilot language intelligence.

## Run the Python bridge

The bridge is read-only, binds a loopback address (`127.0.0.1` for `serve`), restricts requests to `.py` and `.pyi` files inside one workspace, and rejects traversal and symlink escapes. It does not call a model or modify files.

1. Check for a supported local server:

   ```sh
   python3 -B gateway/lsp.py detect
   python3 -B gateway/lsp.py detect --require
   ```

   The candidates are `basedpyright-langserver --stdio`, `pyright-langserver --stdio`, and `pylsp`. `detect --require` exits 1 when none is available.

2. Start the loopback MCP endpoint for one workspace, choosing an unused local port:

   ```sh
   python3 -B gateway/lsp.py serve --root "$PWD" --port 4488
   ```

   Use `--server-command 'pyright-langserver --stdio'` to select an explicit command and `--timeout` to bound a language-server request. The command prints one JSON line with the loopback URL, workspace root, selected server, detected candidates, and initial state. Leave it running while OpenCode uses the tools.

3. Opt one profile into the endpoint. Merge these entries into the profile used by that session; do not replace unrelated permissions:

   ```json
   {
     "mcp": {
       "servers": {
         "lsp": {
           "type": "remote",
           "url": "http://127.0.0.1:4488/mcp",
           "oauth": false,
           "codemode": false
         }
       }
     },
     "permissions": [
       {"action": "lsp_status", "resource": "*", "effect": "allow"},
       {"action": "lsp_diagnostics", "resource": "*", "effect": "allow"},
       {"action": "lsp_definition", "resource": "*", "effect": "allow"},
       {"action": "lsp_references", "resource": "*", "effect": "allow"}
     ]
   }
   ```

   Prefer a project-scoped config or an explicit isolated `OPENCODE_CONFIG` while evaluating the pilot. The endpoint has no separate authentication and is intended for the local user only; do not proxy or expose it beyond loopback.

## Verify an installed language server

The default probe uses a deterministic Python language-server fixture. Run the separate opt-in probe to exercise an actual installed server, for example the Anaconda `pylsp` on macOS:

```sh
python3 -B gateway/opencode/test_lsp_live.py \
  --server-command /opt/anaconda3/bin/pylsp \
  --binary "${OPENCODE_TEST_BINARY:-$HOME/.local/bin/opencode}"
```

`--server-command` accepts any supported server command; when omitted, the first candidate on `PATH` is used. `--server-only` runs just the direct bridge sequence without an OpenCode binary, and `--no-tui` skips the TUI session. Without `--server-command`, check discovery with `PATH="/opt/anaconda3/bin:$PATH" python3 -B gateway/lsp.py detect --require` and pass an explicit path if needed.

The probe creates a disposable workspace and temporary home, gives the server an isolated `HOME`/`TMPDIR`, and uses only loopback MCP and a scripted loopback provider. It starts the real server over stdio and verifies a diagnostic for the `missing_name` fixture on line 9, a definition in `library.py`, references in both `app.py` and `library.py`, clearing after the edit, and an unchanged follow-up clear. Unless `--server-only` is set, it repeats that sequence through isolated OpenCode CLI and TUI sessions. A missing or failing server surfaces the bridge's reported state rather than being treated as a pass. This probe does not read or change the installed profile or send hosted inference.

## Verify diagnostics, definitions, and references

The bridge exposes four MCP tools, visible to OpenCode as `lsp_status`, `lsp_diagnostics`, `lsp_definition`, and `lsp_references`.

1. Call `lsp_status` and confirm `status` is `ready` for the intended workspace and server command. Capabilities reflect what the server declares: omitted or false `definitionProvider`/`referencesProvider` entries are reported as `false`.
2. Call `lsp_diagnostics` with a workspace-relative Python path, for example `{"path": "app.py"}`. A syntax or language error appears under `diagnostics` with 1-based line and character positions; `clear` is `false`.
3. Call `lsp_definition` or `lsp_references` with `path`, 1-based `line`, and 1-based `character` on a symbol. Definition and reference results report workspace-relative paths and 1-based positions; `include_declaration` defaults to `true` for references.
4. Correct the file on disk and call `lsp_diagnostics` for the same path again. The changed document is sent to the server and the result should report `count: 0` and `clear: true`.

The fixture checks assert the same sequence: a broken Python file yields a diagnostic, a use of a helper resolves to its definition and references, correcting the file clears the diagnostic, and a subsequent unchanged check also returns clear. Versionless diagnostics refresh after navigation-triggered synchronization without accepting pre-change notifications, out-of-order older versioned notifications are ignored, and omitted/false server capabilities are reported as unsupported. The bridge uses the file's current on-disk contents when a tool is called; it does not subscribe the TUI to background editor diagnostics.

## Missing or failing server behavior

When no server is detected or configured, `lsp_status` and the operation tools return:

```json
{
  "status": "unavailable",
  "reason": "language_server_missing",
  "message": "...",
  "fallback": "Ordinary OpenCode text search (grep, glob and read) remains available."
}
```

A server that exits, rejects startup, closes its input, or times out reports `language_server_failed` or `language_server_timeout` with a bounded message. Focused fixtures cover initialize rejection and a hung diagnostics request timing out, while the probe exercises missing and failing server cases in CLI sessions and asserts that text search still finds a known workspace marker; the TUI session covers working diagnostics, navigation, and clearing. The loopback MCP server keeps answering, so OpenCode's ordinary `read`, `grep`, and `glob` tools continue to work in the same session.

Recovery:

- Run `gateway/lsp.py detect --require` and install or select a Python language server; pass `--server-command` if it is not on `PATH`.
- Check `--root` points at the intended workspace and that paths are workspace-relative Python files.
- After a missing or failed server is fixed, restart the `gateway/lsp.py serve` process. A bridge process retains its recorded failure state rather than repeatedly spawning a broken server.

## Focused checks

Run these locally; the parent test runner owns CI execution and the baseline record.

```sh
python3 -B -m unittest discover -s gateway -p 'test_lsp.py'
python3 -B gateway/opencode/test_lsp_integration.py --binary "${OPENCODE_TEST_BINARY:-$HOME/.local/bin/opencode}"
python3 -B gateway/opencode/test_lsp_live.py --server-command /opt/anaconda3/bin/pylsp --binary "${OPENCODE_TEST_BINARY:-$HOME/.local/bin/opencode}"
./test.sh --changed main
```

`gateway/lsp.py` and `gateway/test_lsp.py` are registered in [the tooling-change map](../gateway/tooling_changes.py), and `lsp` is part of [the CLI regression list](../gateway/opencode/cli_regressions.py). `./test.sh --cli` therefore includes the Python bridge and native-first CLI/TUI integration, while the live probe is run separately when an installed server is available. See the [verification matrix](reference/verification.md) and [OpenCode update guide](how-to/update-opencode.md) for the surrounding suites.

## Gaps to keep explicit

- The default automated checks use a deterministic local language-server fixture, not an installed `basedpyright`, `pyright`, or `pylsp` binary. The separate `test_lsp_live.py` probe exercises an installed server when an operator runs it; until its output is recorded, real-server startup flags, project configuration, diagnostics quality, and performance remain unverified.
- Automatic probes use a disposable home and profile. The installed profile's runtime tool catalog and configured external integrations are verified only by the read-only checklist in [Installed profile inventory](#installed-profile-inventory-manual-read-only) and an authorized fresh TUI observation; fixture runs must not be reported as the installed effective profile.
- If the installed binary exposes a native LSP tool, the probe records its schema but does not yet call every native operation. Extend the probe with those observed operations before treating native behavior as covered.
- Only Python (`.py` and `.pyi`) is in scope. Other languages, multi-root workspaces, authentication, and remote access are intentionally not covered.
- The integration checks use a scripted loopback provider and a disposable home. They do not establish hosted-model tool selection, visual TUI layout, TUI fallback rendering for missing/failing servers, or behavior under the user's personal profile.
