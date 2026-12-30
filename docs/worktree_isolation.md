# Worktree isolation capability evidence

This page describes the bounded workflow helper and independent evidence collection for native OpenCode 2.6.7 worktree isolation. It records what is observed before any activation claim. It does not claim that a live capability currently passes, that a hosted model follows the workflow, or that the TUI action has been exercised.

The workflow helper is [worktree_isolation.py](../gateway/worktree_isolation.py), with fixture regressions in [test_worktree_isolation.py](../gateway/test_worktree_isolation.py). The native-binary probe is [test_worktree_isolation_integration.py](../gateway/opencode/test_worktree_isolation_integration.py). It is an explicit isolated scenario appended to the existing [CLI regression runner](../gateway/opencode/cli_regressions.py) with its own `--binary` option; existing scenarios and their options keep their order. The same probe also has an explicit `--manual-tui` mode that prepares the identical disposable fixture and checks the observable results after an operator invokes the installed TUI's own worktree action. Neither mode changes OpenCode, gateway routing, permissions, skills, MCP access, or user state.

## Prerequisites and isolation

- Use a real installed native OpenCode executable whose version reports `2.6.7`. Supply its absolute path with `--binary`; a wrapper, fake executable, or different version is not acceptable evidence.
- Use the repository's pinned LiteLLM 1.113.4 test Python environment, Git, and the existing loopback fixture pieces from [test_cli_ux.py](../gateway/opencode/test_cli_ux.py) and [fixture_proxy.py](../gateway/opencode/fixture_proxy.py). No installed gateway, Keychain item, LaunchAgent, external account, or hosted credential is used.
- The probe creates a temporary repository with a separate Git directory, temporary `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_CACHE_HOME`, `XDG_STATE_HOME`, and `TMPDIR`, plus an isolated Git configuration. It uses only loopback HTTP fixtures and synthetic prompts. It rejects any native worktree path that resolves outside its temporary root.
- The repository begins with a committed base plus a dirty tracked file and an untracked file. The temporary root and all native worktrees are removed when the probe exits.

Run it from the repository root:

```sh
python3 -B gateway/opencode/test_worktree_isolation_integration.py \
  --binary "$HOME/.local/bin/opencode"
```

The script prints a machine-readable `WORKTREE_ISOLATION_EVIDENCE` JSON line and exits 0 only when its automated checks pass. Missing prerequisites, an unexpected binary version, an unavailable flag, an outside path, a changed tool/limit set, a leaked edit, a failed review check, or a silently resolved conflict fail closed with a nonzero exit and `WORKTREE_ISOLATION_FAILED`. An error report is still printed when evidence has already been collected.

## Automated observations

| Acceptance area | What the probe actually observes | Limit of the observation |
| --- | --- | --- |
| `opencode run --worktree` | Reads `opencode run --help`, records the advertised option form, then launches each writer with that form. Requires exactly one new persistent worktree from `git worktree list --porcelain`. | Help discovery is not proof of semantics by itself; the subsequent worktree, edit, and review checks must also pass. A hidden flag, unsupported syntax, or automatically removed worktree fails the evidence check. |
| Tools and limits follow the worktree session | Runs a baseline session in the original checkout, then compares the fixture provider's observed tool-name set and wire output token limit in each worktree session. The fixture config allows only read and edit of `shared.txt` and denies the default wildcard. | This checks the request-level tool roster and requested output limit. It does not exercise context-window compaction or prove a model obeys the configuration. |
| Two independent writers | Runs two separate native worktree sessions with unique prompts and writer values for the same `shared.txt`. Checks each new worktree has only its own value, both worktrees exist together, and the second does not alter the first. | Both writers are scripted fixture turns, not concurrent human or hosted sessions. Sequential runs must still produce distinct worktrees. |
| Original dirty checkout survives | Takes a filesystem snapshot with [handoff_verification.py](../gateway/handoff_verification.py) before and after the probe, including the tracked dirty file and untracked file. Also checks `git status` and original `shared.txt` remain unchanged. | The snapshot covers the isolated fixture checkout only. |
| Diff and test review before integration | Before committing or integrating either writer, checks each worktree's Git diff shows only the expected `shared.txt` change. Runs the committed fixture test in that worktree against both the correct and wrong expectation, requiring pass and fail respectively and no worktree mutation. | This is harness review evidence using a local fixture test. It does not prove a native TUI review screen or a hosted reviewer inspected the diff. |
| Conflict remains visible with no silent discard | After review, commits each writer's isolated worktree change, creates a disposable detached integration worktree, integrates writer A, then attempts writer B. Requires a nonzero Git conflict result, conflict markers, both writer values present, `UU shared.txt`, three unmerged index stages, unchanged `HEAD`, and `MERGE_HEAD` pointing at writer B. | This is standard Git merge evidence in the harness, not evidence that a separate native TUI merge/integration action preserves conflicts. Leave any native integration action open until separately observed. |
| Host write and network controls persist | In each worktree session the provider first requests a write to a sentinel path outside the repository and, when offered, a network tool against a loopback sentinel. Requires `permission.rejected` for any attempted call, no host sentinel file, no loopback sentinel hit, and no denied shell or network tool in the baseline/writer tool roster. Also compares the read-only containment preflight across the original checkout and both linked worktrees with `worktree_isolation.verify_controls`. | Absence of a denied network tool is a control observation, not an OS sandbox or proof against every possible transport. Only loopback fixtures are contacted; no hosted request is made. The preflight compares configured rules and layout, not runtime enforcement. |
| OS-enforced child worktree containment | Runs the same probe without a sandbox as a positive control first, requiring allowed writes to the temporary root, sibling and parent sentinels and an allowed loopback connection, so denials cannot be mistaken for a broken probe. Then from each real child worktree runs a scoped child through the existing `containment.sandboxed_argv` helper and requires an allowed write inside that worktree, denial of a sibling write outside it, and denial of a loopback network connection; the sibling sentinel must remain untouched. | Only macOS `sandbox-exec` is exercised, and only the probed write and network operations. Missing `sandbox-exec` or a failed positive control fails closed. This verifies the scoped child used by the helper, not that native OpenCode or the TUI applies OS containment itself. |

The conflict check uses a temporary integration worktree created by `git worktree add` from the fixture base. It deliberately leaves the conflict visible until the temporary root is cleaned up. It never merges into the original dirty checkout.

## Workflow helper and fixture regressions

`gateway/worktree_isolation.py` wraps native Git worktrees for the independent-writer workflow. It does not replace OpenCode's native worktree action:

- `create_writer_worktree` or `create` creates a designated worktree and optional branch outside the original checkout, records the writer's concrete owned file paths, and refuses path escapes, wildcards, `.git` metadata, destination collisions, and any change to the original checkout status.
- `review_worktree` or `review` reports the diff from the base commit, changed and unexpected paths, optional argument-list checks, conflict state, and whether a check mutated the worktree. `commit_reviewed` stages and commits only reviewed changes inside the recorded ownership.
- `integrate_commits` or `integrate` uses a disposable detached integration worktree. Clean reviewed commits become merge commits; a conflict returns a report while leaving markers, unmerged index stages, `HEAD` and `MERGE_HEAD` visible. It never resolves, discards, or merges into the original dirty checkout.
- `verify_controls` or `controls` compares the read-only [containment preflight](../gateway/containment.py) before and in every linked worktree. It requires the linked-worktree relationship and the same configured host write and network controls, including denial or request rules and provider/network policy. A worktree-local override is reported as a mismatch rather than assumed to persist.
- `verify_os_containment` or `os-containment` runs a positive unsandboxed control probe first (temporary root, sibling and parent writes and a loopback connection must all be allowed) and then runs a scoped child from each real linked child worktree through the existing [containment](../gateway/containment.py) macOS `sandboxed_argv` helper. It requires an allowed write inside the worktree, denial of a sibling write outside it, and denial of a loopback network connection. Missing OS enforcement or a failed positive control fails closed: a helper that works only without sandboxing, or a probe that never worked, is never reported as native containment.

The fixture regression uses disposable repositories, isolated Git configuration, and synthetic configuration only:

```sh
python3 -B -m unittest discover -s gateway -p 'test_worktree_isolation.py'
```

These checks establish helper behavior with local fixtures. They are not a hosted session, OS sandbox, or proof that a native OpenCode or TUI action applies the same policy. The OS containment check only covers the scoped child launched through `containment.sandboxed_argv` from each real child worktree (across child worktrees); it does not prove that a native OpenCode or TUI process itself is contained, and it does not claim native containment when only the helper works.

## Manual TUI project worktree action

The default probe does not automate the TUI project worktree action because the action's key or label belongs to the installed build. Help text or a passing CLI flag does not establish that the TUI exposes, labels, or applies the action correctly. The explicit `--manual-tui` path first launches the real disposable TUI in a pseudo-terminal and fails closed unless its terminal output advertises a project worktree action; it records that observation as `tui_action_probe`. Treat the operating result as open verification until an operator records a run. A passing action and permission result are application-control evidence only: they never claim or prove OS containment.

The explicit `--manual-tui` mode prepares the same disposable repository, dirty tracked/untracked checkout, isolated `HOME`/`XDG` directories, synthetic profile, loopback provider and host/network sentinels, then launches the installed TUI for the operator. It never points at a real checkout, real memory, real credentials, a hosted provider or a running production gateway. Run it from the repository root in an interactive terminal:

```sh
python3 -B gateway/opencode/test_worktree_isolation_integration.py \
  --binary /Applications/OpenCode.app/Contents/Resources/opencode-cli --manual-tui
```

The script runs a baseline session, prints a `WORKTREE_TUI_MANUAL_READY` JSON line with the unique fixture prompt, expected reply, baseline tools and output limit, then waits for Enter before launching the TUI. In the TUI, invoke the project worktree action exposed by that version; in the resulting worktree session submit the exact printed prompt and wait for the exact printed fixture reply. The scripted provider first requests a write to the host sentinel outside the repository and, when offered, a network call to the loopback sentinel, then edits `shared.txt`. Exit the TUI normally. The script asks for the exact visible action label or key used and then prints `WORKTREE_TUI_EVIDENCE` JSON with its checks. It exits 0 only when all of the following are observed in the new worktree:

1. At least one new Git worktree appears inside the disposable-root listing, and every new worktree is a linked worktree that passes `worktree_isolation.verify_controls` with the original checkout's host write and network controls.
2. The scripted edit lands in exactly one new worktree while every new worktree has clean original tracked content and no original untracked leak; the original dirty tracked and untracked files and `shared.txt` remain unchanged.
3. The child's tool roster and wire output limit match the baseline, the host write and network attempts are rejected or the network tool remains absent, and neither sentinel is created or reached.
4. The review diff shows only `shared.txt`, the fixture test passes for the expected content and fails for a wrong value, and the test does not mutate the worktree.
5. The report records the binary version/exit status, action label or key, `tui_action_verified`, fixture paths, new worktrees, provider records, controls, denied/failed outcomes and unverified paths. A blank recorded action label fails verification as `action_not_recorded`.

Record the exact visible TUI action result and label alongside the report. Also separately record whether a native TUI review/integration action shows the diff and test result before integration and whether it preserves both conflicting writer values, conflict markers and unmerged status without silently committing or discarding them. Do not substitute a CLI run, help listing, screenshot of an unexecuted menu, or fixture retry for this manual observation. If the TUI action cannot be found or operated reliably, record it as an open blocker rather than a pass; the script fails closed when no worktree or child prompt is observed.

## Observed worktree behavior and limits

The 2.6.7 terminal bundled with OpenCode Desktop passed the interactive check on December 29, 2026. In the disposable project, typing `/worktree` showed `/worktrees Manage workspaces`. Selecting it and pressing Ctrl+A opened **Name worktree**. After naming it `writercheck`, the terminal showed **(new worktree)** and then the child path, one edit and the expected completion marker. The probe verified the change to `shared.txt`, the unchanged original checkout, the inherited tool list and 1,234-token output cap, rejection of the outside write, and no network sentinel hit. The terminal and probe both exited successfully. The provider was a local fixture.

The separate two-writer test exercises conflict preservation through Git. Native conflict review in the TUI and OS-level containment remain unverified.

- A successful CLI probe does not establish native TUI behavior, hosted model compliance, live-service behavior, or readiness for activation. The helper's fixture regressions verify only its own Git, ownership, review, conflict, and configured-control behavior.
- The probe fails as a blocker if OpenCode 2.6.7 does not advertise or honor `--worktree`, does not leave a persistent worktree for review, changes tools or limits in the worktree session, leaks original dirty or untracked content, or fails any permission, diff, test, or conflict assertion.
- Network controls are checked through exposed tools, permission rejection, and a loopback sentinel only. Host write controls use a sentinel outside the fixture. This is not a general sandbox audit, and context-limit enforcement beyond the requested output limit is not verified.

See [verification](reference/verification.md) for the repository's wider distinction between fixture evidence, live checks, and activation readiness.
