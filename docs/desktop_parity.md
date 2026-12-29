# Terminal and Desktop parity evidence

`gateway/desktop_parity.py` is a read-only parity inventory and evidence checker for macOS terminal and real OpenCode Desktop. It keeps the inventory of shipped user-facing commands, plugins, skills, MCP integrations and workflows in one versioned matrix. Each capability requires independent evidence from both clients against one pinned release and the same selected profile.

The checker is executable and offline:

```sh
python3 -B gateway/desktop_parity.py --inventory
python3 -B gateway/desktop_parity.py --fixture
python3 -B gateway/desktop_parity.py --evidence parity-evidence.json
```

`--inventory` prints the versioned capability matrix. `--check-inventory` reads the repository's shipped plugin and skill inventory (refusing symlinked upstream skill assets or catalog files before reading catalog contents) and exits `0` only when every shipped item has a mapped capability. `--fixture` validates a built-in synthetic fixture and exits `0` only if every capability has complete structural fixture evidence. `--evidence FILE` checks one supplied JSON record; `-` reads one record from standard input. The command writes only the sorted JSON report to standard output. It never writes files, invokes a shell or subprocess, opens a network connection, starts a client, reads user state, uses credentials or updates a tracker issue.

A passing report exits `0`; gaps exit `1`; unreadable or malformed input exits `2` without printing the input. The checker never echoes supplied evidence text or secrets.

## Issue coordination

Coordination with [#185](https://github.com/gr3enarr0w/opencode-stack/issues/185) and [#422](https://github.com/gr3enarr0w/opencode-stack/issues/422) is evidence-only. Inventory rows link a source issue, and evidence records must reference the row's source issue. The report derives a per-issue status from those records and states `mode: evidence_only`. It does not post comments, edit tracker state or treat an issue link as acceptance.

## Pinned release

The evidence record supplies exactly one `pinned_release`:

```json
{
  "stack": "opencode-stack@2026.12.28",
  "profile": "personal",
  "cli": "1.0.0",
  "app": "1.0.0",
  "embedded_runtime": "1.0.0",
  "effective_config_digest": "<64 lowercase hex characters>"
}
```

Terminal records must match the pinned stack, profile and CLI version. Desktop records must match the pinned stack, profile, CLI, application and embedded runtime versions. Both clients must also match the pinned non-secret effective configuration digest. Any mismatch is reported as version, profile or configuration drift and fails the check. Recovery guidance says to stop switching clients, restore the pinned release and profile from the approved staged update or rollback archive, verify every component and configuration, and rerun the checker with live evidence.

## Evidence requirements

A record has `schema_version: 1`, `inventory_version: 1`, `source` (`live` or `fixture`), `pinned_release` and `observations`. Each observation contains:

- `capability`, `client` (`terminal` or `desktop`), `issue`, `result` (`passed`), `expected_met` (`true`);
- terminal evidence: `evidence_kind: real_terminal` and `launch_path: normal_terminal_profile`;
- Desktop evidence: `evidence_kind: real_desktop_gui`, `launch_path` (`finder` or `dock`), `gui_observed: true`, `shell_bootstrap: false` and `app_window_observed: true`;
- client `versions` matching the pinned release, `effective_config_digest`, a short redacted `observed` result and a nonempty list of redacted `evidence` references.

A capability passes only when both client records pass. Each client must record an observed ordinary `succeeded` outcome and at least one observed failure, denial, recovery or preservation outcome; the built-in synthetic fixture demonstrates both for every capability and client, including ordinary and recovery outcomes for cross-client handoff. Missing success or recovery coverage is still rejected in fixture and live records. A fixture pass is structural only: its report keeps `parity_established: false` and lists live terminal, real Desktop GUI, pinned installation and release sign-off as not established. A fixture-sourced document submitted as live evidence fails closed. The checker also rejects missing client or GUI evidence, CLI-only workarounds, simulated desktop requests, shared backend responses used as GUI evidence, shell bootstraps, failed results, duplicate or conflicting records, unknown capabilities and mismatched source issues. These checks do not establish evidence provenance or replace a manual pass on the actual installed Mac.

The matrix initially covers installation and launch (#422, #427), client commands and handoff (#185, #435), Orchestrator, prompt preparation, planning and GSD, scoped and parallel delivery, interruption and review (#185, #186, #434, #455, #456), containment, extension trust, approval and revocation, scoped retry (#436–#439), steering, queued input, worktrees, background jobs, terminals, teams, notifications and attention (#440–#444), context and usage, compaction, diagnostics, Code Mode and retrieval (#445–#449), diff review, undo, resume, fork, remote recovery and local export (#450–#453), the shipped plugins, curated skills and gateway MCP connectors.

## Verification

Focused fixture regressions:

```sh
python3 -B -m unittest discover -s gateway -p 'test_desktop_parity.py' -v
```

They cover the versioned inventory and issue links, a passing built-in fixture, fixture refusal as live evidence, missing Desktop GUI evidence and workarounds, shell bootstrap and launch-path failures, version/profile/configuration drift with recovery, failed results, duplicates, conflicts, unknown capabilities, strict JSON input and read-only CLI behavior. Tests use only temporary fixtures and synthetic values; no shell, external access, real credentials, user state or additional providers are used. Windows and Linux remain out of scope for this macOS parity check. See also the [verification matrix](reference/verification.md).
