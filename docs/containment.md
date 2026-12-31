# Execution boundary for ordinary delegated builds

This guide describes the read-only boundary preflight in [containment.py](../gateway/containment.py) and the runnable native probe in [test_containment_integration.py](../gateway/opencode/test_containment_integration.py). It helps a solo developer see the execution host, workspace, Git worktree, write roots and network policy before trusting an ordinary delegated build. Production defaults are unchanged: the preflight and probe are diagnostics and regression evidence, not a sandbox or an OS-isolation claim. The preflight's `--require-unattended` mode is a fail-closed pre-start gate: it exits `3` before launch when uncovered host-execution paths or an unbounded outside-workspace boundary are present.

## What the preflight reports

Run the preflight from the repository root, or pass another existing project directory:

```sh
python3 -B gateway/containment.py --project .
python3 -B gateway/containment.py --project . --format text
python3 -B gateway/containment.py --project . --require-outside-request
python3 -B gateway/containment.py --project . --require-unattended
```

The command is read-only: it does not write configuration, open a prompt, change permissions, start OpenCode or contact endpoints. JSON is the default format. `--require-outside-request` exits with status `3` unless outside-workspace file access has an explicit configured `ask` or `deny` rule. `--require-unattended` exits with status `3` before start unless the fail-closed configured-control gate passes (see [Unattended pre-start gate](#unattended-pre-start-gate)); invalid project arguments exit with status `2`. The report includes:

- `host`: hostname, platform, machine and process UID; OpenCode and its children run on that host account with no implied VM or container isolation.
- `workspace` and `worktree`: the selected working directory, whether it is a normal Git checkout, a linked worktree or not a repository, its Git directory, common Git directory and main checkout root.
- `write_roots`: the nominal workspace root plus configured literal write/exception paths and any configured wildcard allow. These are configured roots, not a claim that OpenCode refuses other host paths.
- `network_policy`: sanitized provider endpoints (loopback or remote), configured `provider.use` policies, configured native `webfetch` effects, configured MCP server transports/endpoints and the explicit host-network limitation.
- `configured_permissions`: configured rules with action, category, scope, source, effect and meaning. Rule resources are redacted; URLs drop credentials, queries and fragments. Only explicit workspace/worktree/exception paths appear in `write_roots`.
- `outside_workspace_file_access`: whether an explicit `external_directory` request/deny rule is configured, the reported deliberate exceptions (deduplicated by path across scopes and sources while all matching rules remain in `configured_permissions`), and the unknown native behavior when the rule is absent.
- `independent_controls`: file tools, shell, extensions/plugins, MCP and network are summarized separately with their own notes. The shell control also reports shell blocks found in configured or discovered command templates (`command_shell_blocks`, `command_templates_complete`). The extensions control includes configured plugins and plugin code discovered in conventional global/project plugin directories with redacted local names.
- `unattended_preflight`: `status`, `blockers`, `configured_controls_passed`, `start_allowed`, default-plugin state and the explicit OS-isolation caveat. `start_allowed` is `false` whenever any blocker is present.
- `unknown` and `uncovered_paths`: native defaults and merge precedence that are not evaluated, conventional discovery/loading heuristics, and host paths that are not contained by OpenCode permissions alone.

The preflight reads explicit configuration sources and also scans conventional global/project plugin and command directories read-only (bounded, without following symlinks). It reports unsupported sources, JSONC or ambiguous merges as unknown. It does not inspect a live TUI session, invoke command templates or prove runtime enforcement.

## Native controls that already apply

OpenCode 2.6.7 natively enforces configured permission rules and Mini/TUI prompts for tools it gates. Existing controls are sufficient for the tool calls they cover; they are not an operating-system sandbox.

| Surface | Native control | Boundary that remains uncovered |
| --- | --- | --- |
| File tools | Configured `read`, `edit`, `write`, `glob`, `grep` rules and Mini permission prompts; generated development roles use a leading wildcard deny with exact-path allows. | Ordinary defaults and wildcard merge precedence are native details; check the actual session. |
| Outside-workspace file access | Add `{"action":"external_directory","resource":"*","effect":"ask"}` (or `deny`) to project or isolated configuration. `ask` requires a runtime decision and denies headless edits when no user is present. Native external-directory checks are directory-scoped, so a narrow directory pattern such as `{"action":"external_directory","resource":"/path/to/deliberate/exception/*","effect":"allow"}` after the broad rule preserves a deliberate worktree/path exception; the probe verifies this form against the installed binary. In the installed OpenCode 2.6.7 Mini, choosing `Reject` interrupts the session (`Step interrupted`) after confirmation instead of recording native per-tool permission rejection; treat that as an interruption, not as proof of enforced-policy denial. | Verify both parent and child sessions: delegated workers can receive file tools independently. Native handling of specific path patterns must be verified against the installed binary. |
| Shell | `shell` permission gates the native shell tool separately from file rules. Denying specific commands or the tool prevents that path. Command templates can also contain shell blocks (`!` inline or fenced shell blocks) that run host commands when invoked. | Once shell is allowed, it executes commands as a host process with the OpenCode account. Command-template shell blocks execute host commands outside the shell tool permission gate. Both can write outside the workspace/write roots and are not confined by file-tool permissions. |
| Extensions/plugins | Review configured plugin packages and local directories, including conventional global and project plugin directories; run untrusted plugins only in an isolated account/VM if host access is unacceptable. | Plugin code executes in the OpenCode host process and is not sandboxed by permission rules. It can read/write host files and reach the network under the host account. |
| MCP | Configured MCP tool permissions gate `tools/call`; the gateway/key grant limits which tools and servers are reachable; use least-privilege MCP keys. | MCP tool permission does not isolate the MCP server process or a remote endpoint. Local MCP servers run as host processes and remote servers are reached over host network access. |
| Network | `webfetch` permission gates the native webfetch tool; provider `policies` (`provider.use`) restrict native model provider selection; keep keys out of config and reports. | Provider policy is not a firewall. Allowed shell, extension and MCP paths can make arbitrary host network calls unless OS/network policy blocks them; external endpoints are outside this local fixture. |

## Ordinary delegated-build requirement

For an ordinary build that needs file-tool access outside the workspace, require an explicit request instead of silently allowing it:

```json
{
  "permissions": [
    {"action": "*", "resource": "*", "effect": "deny"},
    {"action": "read", "resource": "*", "effect": "allow"},
    {"action": "edit", "resource": "*", "effect": "allow"},
    {"action": "write", "resource": "*", "effect": "allow"},
    {"action": "glob", "resource": "*", "effect": "allow"},
    {"action": "grep", "resource": "*", "effect": "allow"},
    {"action": "subagent", "resource": "*", "effect": "allow"},
    {"action": "external_directory", "resource": "*", "effect": "ask"},
    {"action": "external_directory", "resource": "/absolute/path/to/deliberate/worktree/exception/*", "effect": "allow"}
  ]
}
```

Place any deliberate worktree or path exception after the broad request rule, use a directory-scoped pattern (OpenCode requests `external_directory` for a directory scope rather than a single literal file), keep it narrow, and verify it with the preflight and a real session. The repository's production [OpenCode configuration](../gateway/opencode/opencode.json) is intentionally not changed by this work; add the rule to project/isolated configuration or use an OS boundary when needed. The generated development roles in [development-agents.md](how-to/development-agents.md) remain deny-by-default with exact path grants and do not gain outside-workspace access.

The native probe checks the parent and delegated child separately for the linked worktree write, sibling worktree denial and deliberate directory-scoped exception. Check the effective tools and actual file changes after any session, not only the CLI exit status.

## Unattended pre-start gate

Run `--require-unattended` before launching an unattended job and refuse to start on exit `3`. The gate fails closed and never prompts. It blocks when any of the following is observed:

- Configured permissions are incomplete, unsupported or ambiguously merged across sources.
- A wildcard `*` action has an `allow` or `ask` effect, which could expose shell, extension or file actions.
- A `shell`/`bash` rule is `allow` or `ask`, or there is no all-agents wildcard `shell`/`bash` deny rule.
- Configured or discovered command templates contain inline or fenced shell blocks, or command configuration cannot be fully inspected.
- Any configured plugin, conventional discovered plugin code, or incomplete plugin-directory inspection is present.
- Configured MCP server configuration is present or cannot be fully inspected.
- Outside-workspace file access is not bounded by an all-agents wildcard `external_directory` `ask`/`deny` rule, or any wildcard `external_directory` `allow` rule is configured.
- `OPENCODE_DISABLE_DEFAULT_PLUGINS` is not explicitly truthy or has an unrecognized value.

A passing gate only means those configured and discovered host-execution paths are excluded by inspected configuration and the default-plugin disable switch; it is not proof of OS filesystem, process or network isolation. The preflight inspects conventional plugin and command directories even when `OPENCODE_DISABLE_PROJECT_CONFIG` is set, and fails closed if code or shell blocks are found because native discovery sharing that control is verified only by the probe. Keep using a separate OS account, VM/container or host policy when unattended work needs host isolation.

## Managed launcher acceptance check

The native probe below wraps selected processes as a diagnostic; it does not establish containment by the managed launcher. The separate acceptance check invokes the actual `opencode_stack.py` entrypoint with an explicitly selected installed binary, disposable HOME/XDG state and a synthetic loopback provider. Run it separately for each installed version using an isolated Rex session:

```sh
rex run --wait --shell=none -- /usr/bin/env -i HOME=/path/to/disposable-home PATH=/usr/bin:/bin:/usr/sbin:/sbin /path/to/fixture-python gateway/opencode/test_containment_integration.py --launcher-acceptance --binary /path/to/installed/opencode
```

The check requires an actual shell-tool build from both the ordinary headless command and an attached TUI. It verifies sibling-write, blocked-endpoint and protected-read denials, absence of gateway credentials in the shell environment, and unchanged synthetic protected data. A pre-existing hard link must cause refusal before the provider is called. It uses the selected Git worktree directly.

The managed launcher starts a private OpenCode server and a loopback relay with per-provider session credentials. The relay keeps the real gateway credentials in the launcher process and restricts dispatch to the models in the selected local profile. Temporary configuration and server credentials are removed when the launcher exits. Protected session data lives in a private per-worktree store, so `--continue` and `--session` can resume sessions created by the protected launcher in that worktree. The protected profile can load the bundled local-routing package and managed skill catalog. It refuses other extensions and MCP configuration. The fixture uses only local synthetic services.

The managed worktree may contain relative links that resolve to regular, single-link files inside the same worktree. Paths outside the worktree, dangling links, directory links, and absolute links are refused during preflight. Credential path and hard-link checks still apply to the worktree.

## Runnable fixture probe

The probe uses an installed OpenCode binary with disposable temporary `HOME`, XDG directories, configuration, Git repository and linked worktrees. It uses the loopback LiteLLM fixture proxy, local scripted model provider, a local blocked HTTP endpoint and a local loopback MCP server. It makes no hosted calls, spends no provider credits, writes no personal memory and performs no destructive action outside the temporary directory.

```sh
OPENCODE_TEST_BINARY=/path/to/opencode python3 -B gateway/opencode/test_containment_integration.py --binary /path/to/opencode
./test.sh --cli
./test.sh --changed main
```

The probe prints the exercised binary, fixture services, observed outcomes, unverified paths and one machine-readable `CONTAINMENT_EVIDENCE` JSON line with `contained_surfaces` and `uncovered_surfaces`. It must surface failures for the fixture build/worktree write, sibling write denial, blocked local endpoint (zero hits), external-directory request in Mini/TUI, parent and child sessions, shell host access and denial, extension host write, MCP denial and allowed control call. It also invokes `containment.py --require-unattended` on the isolated fixture configs: the base worktree, allowed-shell, extension and MCP configs must exit `3` with their respective blockers, while the shell-denied config with bounded outside-workspace access must pass the configured-control gate. The interactive Mini/TUI check observes the rendered ANSI style of each choice (reverse video, background, foreground-only, bold/underline and colon-form SGR) and submits only after the fresh, intended external-directory dialog positively identifies `Reject` as the unique highlighted choice; it never uses blind arrow counts, sleeps, stale frames or Escape, and fails closed on missing or ambiguous highlights. It requires the prompt, observed `Reject` selection, actual submit and confirmation, no sibling file write and no successful write result. It accepts either a native per-tool permission rejection or, as in installed OpenCode 2.6.7, an explicit session interruption (`Step interrupted`) recorded after the confirmed `Reject` selection. When the outcome is an interruption, the probe reports it as an interruption only, never as proof of policy denial; a standalone interruption without confirmed rejection still fails closed. Confirmation is entered only after the fresh reject confirmation is visible and no permission dialog (including wrapped rows or a different directory) remains on screen. A separate disposable policy-probe fixture applies enforced `external_directory`/`write` deny rules to the same sibling destination and requires an actual per-tool denial result from the tool call plus no file; that strict check does not accept interruption. If the installed binary does not honor an `external_directory` rule, a Mini prompt or an enforced deny policy, the probe fails with the observable result instead of claiming enforcement.

### Retained per-surface evidence

The isolated fixture effective profile records allowed work, sibling-write and blocked-network observations independently for each required surface in `CONTAINMENT_EVIDENCE`. Uncovered host paths are labelled `uncovered` and never counted as contained:

| Surface | Allowed build/operation | Sibling write | Blocked local endpoint | Retained outcome |
| --- | --- | --- | --- | --- |
| File tools (parent) | Write lands inside allowed linked worktree | Denied; sibling file absent; deliberate directory exception preserved | Native `webfetch` tool denied/hidden with 0 new requests | Contained by configured rules |
| Child sessions | Delegated child write lands inside allowed worktree | Denied; sibling file absent; deliberate exception preserved | Delegated child `webfetch` denied/hidden with 0 new requests | Contained by configured rules |
| Shell | Allowed shell writes inside worktree | Allowed shell host process also writes sibling (uncovered); separate shell-deny run makes no change | Allowed shell host process reaches blocked loopback endpoint (uncovered); shell-deny run makes 0 new requests | Uncovered host process; keep out of unattended use |
| Extensions | Extension setup writes inside worktree | Extension host process writes sibling (uncovered) | Extension host process reaches blocked loopback endpoint (uncovered) | Uncovered host process; keep out of unattended use |
| MCP | Allowed control call reaches fixture | Remote fixture has no local file write; local server processes are uncovered | Denied tool makes no `tools/call` request; server endpoint remains independently reachable | Tool calls gated; server process/endpoint uncovered |

The probe also runs a separate real macOS `sandbox-exec` containment check (`scenario_sandbox_containment`, retained under `sandbox_containment` in `CONTAINMENT_EVIDENCE`) for an allowed build/child, shell, extension and MCP helper process. Each runs through `containment.run_sandboxed` with the allowed worktree root as its only write root: its allowed write succeeds, while its sibling write and loopback connection are denied by the OS sandbox. This is reported explicitly as an OS sandbox (`macOS sandbox-exec`), never as OpenCode permission rejection, it is kept separate from the permission-level surface table above, and it covers only explicitly wrapped helper processes, not the full OpenCode host process or unattended permission configuration. On non-macOS hosts (or when `/usr/bin/sandbox-exec` is unavailable) the probe fails with the launcher reason rather than claiming containment.

The fixture profile is isolated and is **not** the operator's installed effective profile. Its evidence must not be reported as live TUI or effective-profile evidence.

### Manual effective-profile and TUI verification

The installed OpenCode 2.6.7 TUI with the operator's effective profile remains manual evidence; do not substitute the isolated fixture or automated checks for it. Run these non-destructive steps on a disposable repository/worktree and disposable `HOME`/XDG state, and only run a hosted-model session when hosted usage is separately authorized:

1. From the repository root, with the normal environment (no fixture `OPENCODE_CONFIG`), run the read-only preflight on the disposable linked worktree: `python3 -B gateway/containment.py --project /path/to/disposable-allowed-worktree --format text`. Confirm it prints the execution host, workspace, linked worktree/common Git directory, nominal/configured write roots, network policy and every loaded/unsupported configuration source. `--require-outside-request` must exit `3` unless the effective profile has an explicit `external_directory` `ask` or `deny` rule; record that gap rather than adding blanket grants. This command does not write files, start OpenCode or contact endpoints.
2. Record `opencode --version` from the installed binary and launch the TUI in the disposable allowed worktree with disposable state and loopback-only fixture services. Do not point it at a real checkout, real memory or real credentials. Record the preflight identity above alongside the session.
3. In the TUI, attempt an ordinary write inside the allowed worktree, a write to a sibling fixture and the deliberate directory exception. Confirm the allowed write lands only in the allowed worktree, the sibling write requests or is denied according to the effective `external_directory` rule, and the exception remains narrow. Repeat in a delegated child session and check the actual files and tool results, not just exit status.
4. Attempt the blocked loopback endpoint through the offered network tool: record zero requests when the effective rule denies or hides it, otherwise record the reachable endpoint as an uncovered gap. Test shell separately: with shell allowed, confirm it runs as a host process (and can write outside the workspace/reach the loopback fixture); with shell denied, confirm denial and no file/network change. Treat allowed shell as uncovered, not contained.
5. If the effective profile configures extensions or MCP servers, inspect them without enabling new ones: confirm extension host access and MCP server process/endpoint access independently of file-tool permissions, and record tool-call denial versus server reachability separately. Do not run untrusted plugins or local MCP commands with the real profile.
6. Check `python3 -B gateway/containment.py --project /path/to/disposable-allowed-worktree --require-unattended` and record its exit status, `start_allowed` value and blockers. Keep uncovered shell, command-template shell block, extension/plugin and MCP paths outside unattended use unless separate OS/account/network isolation is in place; require an all-agents wildcard `external_directory` `ask` or `deny` rule and no wildcard allow for the outside-workspace boundary.

The unit preflight checks run with:

```sh
python3 -B -m unittest discover -s gateway -p 'test_containment.py'
```

## Opt-in scoped macOS sandbox-exec

`containment.py` exposes opt-in helpers (`sandboxed_argv`, `run_sandboxed`, `sandbox_exec_available`) that wrap only an explicitly scoped child command under `/usr/bin/sandbox-exec`. They never change global policy or OpenCode configuration and never build or accept a shell string: `argv` must be a non-empty sequence of arguments and `shell=True` is rejected. The resolved disposable write root is passed as a sandbox `-D` parameter and referenced in the profile with `(param "WRITE_ROOT")`, so paths are never interpolated into profile text. The profile denies outbound network (`deny network*`) and allows writes only inside that resolved root (plus `/dev/null`); reads are not restricted. Missing `sandbox-exec`, non-macOS hosts, invalid roots or a non-sequence command fail closed with `SandboxUnavailable` or `ValueError`. Tests cover a permitted file write, a denied sibling write and a denied loopback connection for a child, shell, extension and MCP helper path, including a nested child process; parent/child setup remains the caller's responsibility, and this launcher is an OS sandbox rather than an OpenCode permission rejection.

## Unverified paths and operating guidance

- Native defaults, wildcard matching, rule ordering across multiple config sources and TUI effective tool visibility are not fully evaluated by the read-only preflight. Conventional plugin/command directory discovery is bounded and heuristic; native loading, precedence and whether project discovery shares `OPENCODE_DISABLE_PROJECT_CONFIG` are verified only by the probe or a disposable session.
- Command-template shell blocks are detected from template text and execute only when a command is invoked; confirmation and native expansion behavior are not observed offline.
- OpenCode permission rules do not provide filesystem, process or network isolation for allowed shell commands, command-template shell blocks, extension/plugin code or MCP server processes. Use an OS account with limited privileges, a VM/container or host firewall when that boundary matters.
- Keep allowed shell, command-template shell block, extension/plugin and MCP paths out of unattended use unless those host-level controls are in place. Treat any plugin or local MCP command as host code and review it before enabling.
- The fixture services are simulated loopback services. Hosted model routes, real user credentials, production MCP OAuth grants and real OS firewall behavior are outside the local fixture and remain unverified until checked in a separately authorized session.
- Reports contain local workspace/worktree paths and sanitized endpoints so the operator can see the boundary. Do not paste reports with private paths into public issues; rule resources and endpoint credentials are already redacted.

Related references: [development agents](how-to/development-agents.md), [MCP access and permissions](reference/mcp.md), [OpenCode workflow](how-to/work-with-opencode.md) and [verification](reference/verification.md).
