# Team dispatch capability check and opt-in helper

This page defines the independent evidence probe and the small opt-in helper
for native OpenCode team and delegation controls under parent
[#435](https://github.com/gr3enarr0w/opencode-stack/issues/435). The installed probe compares ordinary native delegation with the explicit
bounded Orchestrator path. Ordinary edits use native delegation and do not
start a team. The operator can configure bounded dispatch independently. Blockers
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
`missing_team_controls` when the installed profile does not expose them. The integrated opt-in uses separate supervised workers for bounds and
leaves the ordinary native controls and their evidence in place.

## Bounded teams in the installed Orchestrator

Configure a reviewed `boundedTeamPlan` in the operator's local
`local-routing` plugin options. It accepts `parallel_investigation` with
Explore workers or `parallel_writers` with General workers. Declare each
worker's owner, objective, exact read and write files, timeout in seconds,
and token budget. All owner budgets must fit the run budget. The run limit
caps every child deadline. The plugin checks both the Orchestrator's and the
worker role's existing permissions for each path. A restricted profile must
already allow `start_bounded_team`, `cancel_bounded_team_child` and
`collect_bounded_team` for Orchestrator when those operations are wanted.

```json
{
  "boundedTeamPlan": {
    "kind": "parallel_writers",
    "objective": "Update the two approved independent fixtures",
    "max_seconds": 120,
    "max_tokens": 140000,
    "input_token_limit": 57344,
    "max_output_tokens": 2048,
    "assignments": [
      {
        "owner": "alpha",
        "objective": "Make the approved edit to alpha.txt",
        "writes": ["alpha.txt"],
        "timeout_seconds": 60,
        "token_budget": 70000
      },
      {
        "owner": "beta",
        "objective": "Make the approved edit to beta.txt",
        "writes": ["beta.txt"],
        "timeout_seconds": 90,
        "token_budget": 70000
      }
    ]
  }
}
```

In an ordinary Orchestrator session, enter `Run the approved bounded team
plan` to execute the configuration once for that session. Prompt text and
worker reports cannot supply or replace the configured plan. The owner can
append `and cancel alpha` to authorize that child stop, or enter
`Cancel bounded team child alpha` while the run is active. The direct command
reports the stop without a provider request. The operator can
enter `Collect the bounded team result` in the same session if work is still
running. If a child has already exited, inspect its actual outcome in the
reconciled report. Close the parent process or delete the session to end its
remaining workers.

- Each worker is the installed OpenCode executable under its own process
  group and private state, with only the assigned native file tools. The
  parent reports a cancellation once the child's process group is gone.
  Unrelated children keep their deadlines and budgets and continue to
  completion or their own limit.
- Parallel writers get detached Git worktrees at the same source revision.
  The host sandbox permits writes only to that writer's worktree and its
  isolated OpenCode state. Before the worker runs, it must receive an OS
  permission error opening a file in each sibling worktree for write. The report lists
  the worker's actual changed paths. Worktrees remain for review and integration
  through [worktree isolation](worktree_isolation.md).
- A loopback relay is each worker's only provider route. The relay reserves the
  configured input token ceiling and an explicit, clamped completion limit
  before each upstream call. A conservative serialized text and tool input
  bound includes framing allowance. Image and binary input is excluded. The
  relay releases a completion stream after the
  provider reports valid usage and credits unused reservation. The LiteLLM
  request disables router retries and fallbacks. A request with
  insufficient capacity never reaches the gateway. An in-flight request
  interrupted by a deadline or cancellation can have unconfirmed usage.
- Use an authenticated loopback LiteLLM `local-gateway/auto` route whose provider
  contracts enforce the configured input limit and honor the OpenAI-compatible
  completion limit and final streaming usage. The route must supply those
  semantics for all models used by Auto. The relay rejects missing or
  out-of-limit usage before passing model output to a worker.
- The installed adapter requires the repository's macOS OS containment
  launcher. It refuses dispatch if the required containment or local route
  is unavailable. Hosted usage, remote compute cancellation and navigation
  into the isolated worker processes are unverified. Native asynchronous
  children retain the existing navigation and follow-up behavior.

The result lists named owners, child outcomes, elapsed time, confirmed units
and any unconfirmed reservation from an interrupted request. Rework is left
unspecified for real workers. The fixture comparison against the existing solo
scenario uses scripted usage and no hosted services.

## Cooperative helper

[team_dispatch.py](../gateway/team_dispatch.py) also provides a transport
interface for callers that supply their own execution transport.
`small_fix` uses one transport call, while parallel calls require explicit
opt-in. The helper checks returned usage and records live transport threads.
It depends on the caller's transport to observe cancellation and enforce
any work or token limits. Its simulated fixtures and solo comparison remain
available independently of the installed supervisor.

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
The prior [#483](https://github.com/gr3enarr0w/opencode-stack/pull/483)
evidence covers separate writer worktrees and cooperative cancellation; the
[#559](https://github.com/gr3enarr0w/opencode-stack/pull/559) evidence covers
installed child navigation. A production adapter still needs
actual worker termination and enforceable accounting before these controls can
be claimed on the ordinary path. Hosted behavior was not exercised in this
baseline.

The installed bounded path uses dedicated worker process groups. Instructions
for job IDs and permissions in [native job controls](background_jobs.md) still
apply to the built-in native background job path.

Run the focused regressions with:

```sh
python3 -B -m unittest discover -s gateway -p 'test_team_dispatch.py'
```

## Prerequisites

- An installed, executable OpenCode binary to test. Version 2.7.0 was
  exercised; the probe accepts versions in the shared verified registry by
  default. Pass the actual path with `--binary` (or set
  `OPENCODE_TEST_BINARY`). An unsupported version or explicit version
  mismatch fails before fixture startup.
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
  --binary /path/to/opencode --expected-version 2.7.0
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

## Verify the Sol-led split-provider profile

The Orchestrator can lead with Sol through `local-orchestrator` while bounded workers use `local-gateway/auto`. The adapter resolves the worker route from the configured Auto provider and checks the worker role, provider activation and model policy before launch. The fixture uses separate synthetic credentials for the two providers.

```sh
python3 -B gateway/opencode/test_team_dispatch_integration.py \
  --binary "$OPENCODE_TEST_BINARY" --expected-version 2.7.0 --split-provider-only
```

Check `bounded_split_provider` in `TEAM_DISPATCH_EVIDENCE` for a Sol lead, both Auto workers, one reconciled result and separate writer worktrees. Check `bounded_split_provider_denied` for a failed start and zero accepted Auto requests when access is denied. This scenario also runs in the regular CLI suite.

## Manual installed-TUI verification

The automated probe does not press navigation keys or drive child/team views.
For the remaining manual-only observations, use the installed binary with a
disposable home, profile and project; do not point it at a personal profile,
real service, hosted credential or user checkout:

1. Record the binary and version with `opencode --version` (2.7.0 was
   exercised) and the probe summary from the command above.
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

## Verification scope

The existing native evidence covers the routine fix, overlapping
investigation, ID follow-up, TUI parent/child sessions, and the solo comparison.
The installed bounded scenario covers admission before model routing, worker
deadlines, per-owner cancellation, continued sibling work, and native file
writes under the OS sandbox. It uses disposable Git and loopback dependencies.
Hosted cost, provider contracts, remote cancellation and real rework remain
outside fixture evidence. Consider peer messaging or a shared board if
repeated coordination problems are observed.
