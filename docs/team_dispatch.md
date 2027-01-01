# Team dispatch capability check and opt-in helper

This page defines the independent evidence probe and the small opt-in helper
for native OpenCode team and delegation controls under parent
[#435](https://github.com/gr3enarr0w/opencode-stack/issues/435). The probe
still collects observations only. The helper adds bounded local coordination
only when a caller explicitly opts in; it does not change profiles, plugins,
permissions, routing, or agent visibility, and it never activates a team
workflow on its own. Blockers
[#441](https://github.com/gr3enarr0w/opencode-stack/issues/441) and
[#442](https://github.com/gr3enarr0w/opencode-stack/issues/442) remain open
until reviewed evidence clears them.

Do not treat the presence of this page or the probe as evidence that a native
control exists. Run the probe against the installed binary and inspect its
recorded output. The helper's fixture checks establish only the helper's own
behavior with simulated transports and local disposable fixtures.

## What native controls already satisfy

The existing probe treats the following as native session/delegation behavior
that already works without a team workflow:

- A routine fixture fix stays in one session; the Orchestrator delegates one
  General child and no team, peer, board or worktree tool is called.
- Read-only parallel investigation uses native async `subagent` children with
  named owner descriptions, distinct child session IDs, overlapping execution,
  and one reconciled parent reply.
- Follow-up work reuses the returned child `sessionID` and retains child
  history.
- Native `--worktree` is the preferred isolation surface for an isolated
  OpenCode writer session; the helper below does not replace it.

Native timeout/deadline, token-budget, cancellation, team-visibility,
child-navigation and automatic writer-worktree controls are still reported in
`missing_team_controls` when the installed profile does not expose them. The
helper is an explicit local fallback for those gaps, not evidence that the
native controls exist.

## Opt-in bounded dispatch helper

[team_dispatch.py](../gateway/team_dispatch.py) is the smallest local opt-in
solution, with fixture regressions in
[test_team_dispatch.py](../gateway/test_team_dispatch.py). It composes the
prerequisite [worktree_isolation.py](../gateway/worktree_isolation.py) helper
and leaves every shipped profile, agent and permission unchanged.

- `select_mode(request, opt_in=False)` returns `solo` for a `small_fix` and
  refuses `parallel_investigation` or `parallel_writers` unless `opt_in=True`.
- A `small_fix` runs one solo transport call with no team launch and no
  worktree.
- A `parallel_investigation` has named, unique owners, read-only assignments,
  a wall-clock limit, a run token budget (split evenly or set per owner), a
  cancellation event, and one reconciled result in owner order.
- A `parallel_writers` request rejects conflicting write ownership before
  creating worktrees or launching transport, creates a separate writer
  worktree per named owner through `worktree_isolation`, and checks reported
  changed paths against each owner's writable paths. The resulting workdirs
  can be reviewed, committed and integrated with `worktree_isolation`.
- Timeouts, budget overruns, ownership violations and explicit cancellation
  set the shared cancellation event and keep terminal status visible per
  owner. The transport must observe the event and stop its own work: the
  helper cannot terminate a non-cooperative transport. Token usage is checked
  when a transport returns, so a budget overrun can already have occurred.
  Transport failures fail only that owner unless a bound is exceeded.
- Each returned child record includes `transport_thread_alive_at_return`; the
  reconciled result lists `live_transport_owners`. A live thread means work
  may continue after the helper returns, even when its result is marked timed
  out or cancelled. A finished thread does not prove an external worker has
  stopped; the transport must confirm that separately.
- `compare_to_solo_baseline(team_result, solo_result)` records elapsed time,
  tokens, rework and child count deltas against a supplied solo baseline.

Example using a simulated transport (no network, host, or shell dependency):

```python
from team_dispatch import Assignment, DispatchRequest, dispatch

request = DispatchRequest(
    "parallel_investigation",
    "inspect two independent areas",
    (
        Assignment("alpha", "explore", "inspect alpha", reads=("a.txt",)),
        Assignment("beta", "explore", "inspect beta", reads=("b.txt",)),
    ),
)
result = dispatch(
    request, transport=simulated_transport, opt_in=True,
    max_seconds=30, max_tokens=2000,
)
assert result.reconciled["completed_owners"] == ["alpha", "beta"]
```

The transport contract is the only execution boundary. Regression tests use a
simulated transport and local disposable fixtures; the integration probe also
records this simulated helper fixture. Nothing wires the helper into automatic
OpenCode dispatch or TUI controls. Its timeout, cancellation and token checks
are not hard limits on native OpenCode workers.

## Installed-path baseline

On 2027-01-01, the strict probe ran `$HOME/.local/bin/opencode`
version 2.7.0 with a disposable generated profile, loopback scripted provider
and temporary LiteLLM proxy. It exited with the expected missing-controls
failure: timeout/deadline, budget, cancellation and worktree isolation were
not exposed through the ordinary Orchestrator delegation path. The small fix
used one General child and no team tool. Two named investigation children
overlapped and produced a reconciled parent result. The scripted team used 660
tokens in 1,564 ms versus 440 tokens in 536 ms for the scripted solo baseline;
both recorded zero fixture rework. These are fixture measurements, not hosted
usage or a performance claim. Two native writers both wrote the same fixture
path in the shared workspace, with no separate worktrees observed.

The same run drove parent and child views and matched their session IDs to the
local receipt. It did not demonstrate a bounded integrated team transport.
The official pinned 2.6.7 binary reported the same four missing controls in
the disposable fixture.
The prior [#483](https://github.com/gr3enarr0w/opencode-stack/pull/483)
evidence covers separate writer worktrees and cooperative cancellation; the
[#559](https://github.com/gr3enarr0w/opencode-stack/pull/559) evidence covers
installed child navigation, including 2.6.7. A production adapter still needs
actual worker termination and enforceable accounting before these controls can
be claimed on the ordinary path. Hosted behavior was not exercised in this
baseline.

The [native job controls](background_jobs.md) require a job ID that the server
lists under the exact owner session before they request cancellation. The
ordinary delegation receipt identifies a child session; this probe does not
establish a mapping from that receipt to an active job ID or show that a job
cancel stops the child model run. Session abort is a separate operation. A
native adapter would need to bind each child to its own cancellable execution,
confirm termination, reserve or enforce usage before further requests, and
carry permissions into each writer worktree. A missing or uncertain control
must remain an explicit failure rather than a reported successful cancellation.

Run the focused regressions with:

```sh
python3 -B -m unittest discover -s gateway -p 'test_team_dispatch.py'
```

## Prerequisites

- An installed, executable OpenCode binary to test. The default expected
  version is `2.6.7`; pass the actual path with `--binary` (or set
  `OPENCODE_TEST_BINARY`). A version mismatch fails before fixture startup.
- Python able to run the repository's existing loopback fixtures. The probe
  reuses `gateway/opencode/test_cli_ux.py`, `fixture_proxy.py`,
  `provider_profiles.py`, and helpers from
  `gateway/opencode/test_delegation_integration.py`.
- The disposable LiteLLM fixture environment already required by the OpenCode
  integration tests. The probe starts only loopback providers and a temporary
  LiteLLM proxy; it uses no hosted account, real service, credential, memory,
  or user checkout.
- Temporary isolated `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`,
  `XDG_STATE_HOME`, and `XDG_CACHE_HOME` directories created by the probe.
- A runner that is allowed to execute the real binary and Python fixture
  processes. The probe itself performs no shell tool calls outside its
  temporary project.

## Run the probe

Run from the repository checkout after confirming the installed binary:

```sh
python3 -B gateway/opencode/test_team_dispatch_integration.py \
  --binary "$(command -v opencode)"
```

The expected version can be supplied explicitly when checking a staged
binary:

```sh
python3 -B gateway/opencode/test_team_dispatch_integration.py \
  --binary /path/to/opencode --expected-version 2.6.7
```

The probe prints per-topic confirmation and one machine-readable line:

```text
TEAM_DISPATCH_EVIDENCE { ...sorted JSON summary... }
```

The JSON summary contains the binary path and observed version, profile
defaults, TUI observation, per-scenario timings and fixture accounting, tool
names and `subagent` parameter names, `investigation_comparison` for the native
parallel investigation against the solo baseline, `opt_in_helper`
simulated-transport checks (including its solo baseline metrics, comparison
deltas, unchanged existing profile/permissions and unchanged original writer
checkout), and `missing_team_controls`. It contains no provider key, credential,
or hosted prompt. The scripted provider emits fixed `usage` values; those token
totals are labelled `scripted_fixture_usage` and are not hosted token
accounting. The `opt_in_helper` block also uses scripted values and does not
change the native `activation_ready` decision.

`--require-team-controls` is available for a later gating run. It fails if the
probe still does not observe timeout/deadline, budget, cancellation, team
visibility, child-navigation, or worktree-isolation controls, or if the TUI
does not expose the configured Orchestrator prompt. The default mode is
evidence-only and exits after reporting the observed baseline and missing
controls, so a passing exit status alone does not establish team readiness.

## Manual installed-TUI verification

The automated probe does not press navigation keys or drive child/team views.
For the remaining manual-only observations, use the installed binary with a
disposable home, profile and project; do not point it at a personal profile,
real service, hosted credential or user checkout:

1. Record the binary and version with `opencode --version` (expected `2.6.7`)
   and the probe summary from the command above.
2. Start the installed TUI in a temporary project with a disposable generated
   profile and the same loopback-only fixture arrangement the probe uses, with
   `HOME` and `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME` and
   `XDG_CACHE_HOME` set to fresh directories. Do not copy personal
   configuration, credentials or a user checkout into them.
3. Ask for a small fixture edit. Confirm the parent delegates one General
   child, the file changes only inside that disposable project, and no
   team/peer/board tool appears in the session or tool list.
4. Ask for a parallel read-only inspection of two independent files. Confirm
   two async children with distinct `sessionID` values run before one
   reconciled parent reply appears. Send a follow-up naming the returned
   `sessionID` and confirm the same child history is retained.
5. Using only navigation the installed TUI itself advertises in its help,
   status bar or command list (do not assume a keybinding), attempt to open
   one child session and look for team/owner visibility. Record what is shown
   or absent. This remains manual evidence; the probe reports it as
   `child_navigation_driven: false` and `team_visibility_driven: false`.
6. For a writer check, use a disposable Git repository and the native
   `--worktree` option only if `opencode --help` or `run --help` advertises it.
   Confirm the original checkout stays unchanged and the writer edit is in a
   separate worktree. Otherwise record the native gap and use the opt-in
   helper's disposable fixture and `worktree_isolation` review flow described
   in [worktree isolation](worktree_isolation.md).
7. Compare the probe's `solo_investigation_baseline` with
   `parallel_investigation` via `investigation_comparison`, and the
   `opt_in_helper` solo baseline with its parallel investigation via
   `baseline_comparison`. Keep scripted fixture accounting separate from any
   later authorized hosted measurement of elapsed time, tokens and rework.

## What the probe checks

| Topic | Observed by the fixture | What is not established by the fixture |
| --- | --- | --- |
| Installed TUI and effective profile | Runs `--version`; starts the installed binary in the TUI with the generated effective profile; records whether the configured Orchestrator prompt is present and whether the model display/reply path works | The probe does not press navigation keys or perform a complete interactive TUI team workflow. A reported `false` for the Orchestrator prompt is an observed TUI selection caveat, not an inferred behavior change. |
| Current Orchestrator and configured General/Explore | Checks shipped and generated profile defaults (`default_agent=orchestrator`, primary Orchestrator, Auto-backed `general` and `explore`); records model, credential, tools, and permissions seen on real scripted provider requests | It does not change agent visibility or verify hosted model behavior. |
| Native async children | Runs an Explore baseline and a two-owner parallel investigation; waits for native `<background-result kind="subagent" sessionID=... state="completed">` wrappers and records child session IDs and timing overlap | It does not prove a hosted provider will return the same tokens or timing. |
| ID follow-ups | Dispatches a General worker, then sends a second `subagent` request using the returned `sessionID`; asserts the same child session, prior history, and updated file contents | It does not establish follow-up behavior across every agent/role or provider. |
| Small fixture fix launches no team | Runs one small fixture fix through Orchestrator; confirms one General child updates the file and no team/peer/board/worktree tool is called | A single fixture fix does not cover all small-fix shapes. |
| Parallel investigation controls | Records distinct named owner descriptions, child session IDs, elapsed wall time, request count, scripted token accounting, overlap, and reconciled parent result; probes `subagent` parameters and available tools for time, budget, cancellation, team visibility, and navigation controls | Missing controls are reported explicitly in `missing_team_controls`; they are not claimed to exist. Hosted cost, latency, and cancellation behavior remain unverified. |
| Parallel writers and ownership | Launches two General writers against the same temporary `shared.txt`; records both writes, distinct owners, final file content, and whether any worktree control was exposed | No separate-worktree isolation is credited unless observed. A same-path final content is recorded as shared-workspace conflict evidence, not as a merge implementation. |
| Solo baseline comparison | Runs the same investigation class with one Explore child and records elapsed time, provider requests, child count, scripted tokens, and fixture rework count; records `investigation_comparison` deltas against the parallel investigation | The scripted fixture does not measure hosted token savings or real model rework. |
| Child navigation and current team visibility | Inspects top-level `--help` mentions and all tools/parameters exposed to Orchestrator, Explore, and General; records team, session, child, owner, peer, board, worktree, budget, and cancellation candidates | The probe does not invent unsupported keybindings or assert that a help word is a working UI control. Direct TUI child navigation and shared-board behavior stay unverified until observed manually. |
| Opt-in helper fixture | Runs `team_dispatch.dispatch` with a simulated transport and local disposable directories for solo small-fix, parallel investigation vs a supplied solo baseline with recorded elapsed/token/rework deltas, timeout cancellation, separate writer worktrees with disjoint ownership, ownership conflict rejection, and missing opt-in denial; checks the existing profile/permissions bytes and original writer checkout stay unchanged | Does not prove a native adapter, hosted model behavior, real cost, TUI presentation, or activation readiness. It changes no profile or agent. |

## Open verification and activation rule

The summary must be reviewed with the blockers before any behavior change.
Open items include:

- Whether installed OpenCode 2.6.7 exposes named ownership, elapsed/time,
  budget, cancellation, child navigation, and current team visibility in the
  TUI/effective profile rather than only native background subagent wrappers.
  The opt-in helper signals cancellation and checks returned usage for callers
  that invoke it explicitly; it does not add hard controls to the native tool
  schema or TUI.
- Automatic native parallel-writer worktrees remain a native gap; the opt-in
  helper creates separate worktrees through `worktree_isolation` and rejects
  contradictory file ownership, and its reported transport change paths must
  still be reviewed before integration. The native TUI worktree action stays
  unverified.
- No native transport adapter is wired to the helper in this change. A future
  adapter must be separately designed and authorized before any real session
  dispatch; automatic tests use simulated transports only.
- Peer messaging and a shared board are considered only after an observed
  coordination problem. The probe records their absence or presence and the
  helper does not add either.
- Hosted elapsed time, token use, rework, and live-service behavior require
  separate authorized evidence. Fixed fixture `usage` values and simulated
  helper counters are synthetic, not hosted accounting.
- Existing guidance notes that OpenCode 2.6.7 TUI may ignore `default_agent`;
  the probe records what the TUI actually exposes instead of assuming manual
  Shift+Tab selection.
- Direct TUI child navigation, team visibility, `--require-team-controls`
  live clearance, and a complete installed-binary run remain unverified in
  this isolated change.

Until the blockers clear, keep native team controls inactive. Use this probe,
the opt-in helper only when explicitly invoked, and the existing
delegation/development-agent checks for independent evidence, then record the
actual binary, fixture dependencies, observed gaps, and unverified cases in
the parent issue.
