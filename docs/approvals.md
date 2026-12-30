# Approval capability and evidence check

This story ([#435](https://github.com/gr3enarr0w/opencode-stack/issues/435)) is
blocked by [#436](https://github.com/gr3enarr0w/opencode-stack/issues/436),
[#437](https://github.com/gr3enarr0w/opencode-stack/issues/437) and
[#438](https://github.com/gr3enarr0w/opencode-stack/issues/438). This document
covers the deterministic host-side policy helper in
[`approvals.py`](../gateway/approvals.py), its offline regressions, and the
native OpenCode 2.6.7 fixture in
[`test_approvals_integration.py`](../gateway/opencode/test_approvals_integration.py).
None of these change permissions, routing, defaults, service activation or the
ordinary profile.

## Host-side policy helper (deterministic fixture actions)

[`approvals.py`](../gateway/approvals.py) is an offline, host-owned policy
helper. It executes no tools, writes no profile or memory, contacts no service,
and does not itself enforce a permission: every `Decision` is marked
`enforced_by: "host"`, and the caller must apply it on the execution host.

- **Recommendations first:** `recommend` and `ApprovalBroker.evaluate` start
  from fixture actions, configured rules and workspace containment. An explicit
  denial wins over broader allows and skips the reviewer.
- **Fresh review on change:** the request fingerprint binds action, command,
  arguments, destination and working directory. A changed command, argument,
  destination or directory never reuses an earlier once or session grant.
- **Bounded automatic grant:** only the defined low-risk actions (`read`,
  `glob`, `grep`, `list`) inside workspace containment can be granted
  automatically. Path traversal, outside paths, symlink escapes, missing or
  ambiguous destinations, reviewer failure, reviewer ambiguity and permissive
  reviewer recommendations for non-low-risk actions all route to `manual`.
  Automatic low-risk decisions and reuse of scoped grants also require fresh,
  internally consistent containment evidence for the same resolved workspace,
  with `file_tools` contained and a recent `captured_at` (`evidence_max_age`,
  default 300 seconds). Absent, malformed, future-dated, stale,
  workspace-mismatched or uncovered evidence fails closed to `manual`.
  Intentional configured allow/deny rules and explicit operator approval remain
  unchanged.
- **Reviewer minimization and timeout:** a reviewer callback receives only
  action, workspace-relative destination, relative working directory, command
  basename and an argument digest. Raw arguments, commands, secrets and outside
  paths are not sent. Boundary-crossing requests are not sent to the reviewer.
  The reviewer call is bounded by `review_timeout` (default 5 seconds); a
  reviewer that exceeds it, raises `TimeoutError`, returns an unsupported value
  or fails otherwise routes to `manual` (`reviewer-timeout` or
  `reviewer-failure`).
- **Host records and scoped retry:** decision records retain action, redacted
  destination/command name, containment result and digest, not raw arguments or
  secrets. `grant_retry` requires explicit operator approval and policy enablement,
  applies only to a still-pending manual decision, authorizes one exact
  unchanged request in that session, and leaves changed requests for fresh
  review. It cannot override a configured or reviewer denial or a resolved
  rejection, and it expires with the session.
- **Reviewer failure:** a reviewer that raises, times out or returns an
  invalid recommendation cannot produce an automatic allow, including for a
  verified low-risk action. `execute` and `replay_host` call the host operation
  only after a recorded `allow`, so failed review never reaches the operation.
- **Execution-host enforcement:** `LocalExecutionHost` wires the broker's
  bounded reviewer and explicit scoped retry to real local `read` and `edit`
  operations in the contained workspace. It evaluates first and only touches
  files after a recorded `allow`, then re-checks the bound destination. Ordinary
  `edit` review stays manual because only low-risk read/list actions are
  automatic; `grant_retry(..., operator_approved=True)` grants one exact
  unchanged request, a changed request needs fresh review, and a delegated
  child session cannot consume the parent grant. Denied, failed-review,
  malformed and unsupported actions never touch the filesystem. The broker's
  helper never executes a tool by itself; the isolated simulated-host and
  integration fixture regressions gate real temporary file mutations on the
  recorded decision outcome. Native denial and reject probes separately observe
  file effects and `permission.rejected` on the OpenCode host.
- **Once, session and reject scopes:** `allow_once` resolves only the current
  pending request; an identical repeat needs fresh review. Unlike `allow_once`,
  `grant_retry` authorizes the next exact match. `allow_session` and an `always`
  request become a grant scoped to that session and broker instance, never a
  persisted always rule. It expires at `end_session` and does not carry over
  to a new or delegated child session. `reject` previews affected patterns,
  closes all pending same-session requests, denies exact repeats in that
  session, and leaves other sessions and changed requests for fresh review.
- **Replay measurement:** `ApprovalBroker.replay` counts prompts separately
  from its one `decisions` entry and matching sanitized `records` entry per
  input. `audit_records` retains every event generated during the replay,
  including prompts and their resolutions; `decision_records()` retains the
  broker's full history. Routing claims, preapproval flags and delegation
  metadata never approve an action independently.
- **Host approval replay:** `ApprovalBroker.replay_host` evaluates each request,
  applies an optional operator choice or explicit manual retry, and invokes a
  real host operation only for `allow` decisions, against a defensive bound
  copy. The offline regression and policy probe replay low-risk contained reads,
  configured and timeout/manual-retry edits, and verify that boundary crossings,
  explicit denials, changed arguments and timed-out requests leave files and
  host call records untouched. Results come from observed host operations and
  file contents, not only outcome counters.

The offline regressions in
[`test_approvals.py`](../gateway/test_approvals.py) cover these policy paths
against disposable workspace fixture actions, including rejection of stale,
future-dated, tampered, wrong-workspace and uncovered containment evidence,
stale reuse of scoped grants, and reviewer failure without invoking the host
operation. This is deterministic fixture evidence, not proof that the native
installed binary uses this helper.

## What the fixture exercises

The fixture requires an explicit installed OpenCode 2.6.7 binary. It runs that
binary with a disposable effective profile in a pseudo-terminal or in
`run --standalone --format json`, against a scripted loopback provider behind
the existing disposable LiteLLM proxy. It reports observations rather than
claiming behavior that was not exercised.

| Probe | Observed evidence |
| --- | --- |
| Fixture policy recommendations | The isolated policy probe starts with recommendations against fixture actions, then exercises replay prompt counts, reviewer failure/minimal payload, reviewer timeout to manual with scoped retry, simulated execution-host gating, once/session/reject parent-child comparison and rejection preview closure without touching the installed profile. |
| Explicit denial precedence | A broad edit allow followed by an exact path deny must leave the denied file unchanged and record `permission.rejected`, while the allowed file changes. |
| Fresh review after changed requests | One Mini session asks for six separate approvals: two edits with different destinations, two shell actions with changed commands/destinations, one shell action writing the same destination as the previous one with a changed argument, and one shell action with a `cd` in the command text. Each action needs its own native prompt and preview. |
| Reject closes a request | Rejecting one edit in a two-action Mini session removes no file, shows the native rejection confirmation, prompts again for the next edit and then allows it. |
| Once/Always/Reject controls | The fixture records the native `Allow once`, optional `Always allow` and `Reject` controls and their previews. Reject uses the observed Escape then confirm sequence. An Always selection handles the native second `Confirm`/`Cancel` dialog once, requires positive `Confirm` (never `Cancel`) and records the receipt. It matches only the strict modal title or exact native synthetic edit message within a 12-row gap, identifies the highlighted button by comparing its background against the predominant dialog-row background including whitespace, and fails closed on ambiguous backgrounds, duplicate modal rows, unrelated text or mismatched modal context instead of submitting Enter. |
| Always-allow project scope | When `Always allow` is present, the fixture confirms native project-scoped persistence with the exact secondary dialog text `This will always allow edit for this project.` and receives one positive `Confirm` receipt. Using one isolated user state and two disposable Git projects (`git -c init.defaultBranch=main init` with unique root commits, no hooks or signing, isolated `HOME`), it verifies one prompt for the same-session edits, zero prompts and no inputs for a fresh session editing the same project, both configuration-file checks unchanged, and then a different project that still prompts, is rejected with a rejection receipt, and leaves its target unchanged. It lists isolated data files without printing their contents. |
| Parent and child sessions | A primary synthetic agent delegates an edit to a subagent. Once and Reject are checked across the two sessions; Always is confirmed through the native second confirmation and recorded only after positive `Confirm`. The child edit must still be prompted rather than approved by delegation. |
| `--auto` flag | Help output is inspected for `--auto`. If advertised, a non-interactive edit-while-ask probe records the flag's actual effect. No flag is assumed. |
| Classifier/reviewer capability | Exposed tool names in fixture model requests are inspected for approval, classification or review tools. Absence is reported as open verification, not as proof of a broader safety property. |

## Prerequisites

- An actual installed OpenCode **2.6.7** executable supplied with `--binary`
  (absolute path) or `OPENCODE_TEST_BINARY`. Another version exits 2 rather
  than producing misattributed evidence.
- Python 3.12 and the same pinned LiteLLM/Python fixture environment used by
  the existing OpenCode CLI checks. See [the verification matrix](reference/verification.md)
  and [the development-agent guide](how-to/development-agents.md).
- Only loopback networking. The fixture builds its provider profile in a
  temporary directory and starts the existing disposable proxy on `127.0.0.1`.
- No real account, provider credential, Engram memory, user home, global
  settings, service or launch agent. Each probe creates a fresh temporary
  `HOME`, XDG config/data/cache/state directories, disposable project
  directories and config.

OpenCode's shell tool executes only short synthetic commands inside the
temporary fixture project. The fixture itself launches no user shell command
and imports the existing `gateway_session`, provider and `MiniScreen` helpers.

## Run the capability check

Run the offline policy regressions and the installed-binary fixture from the
repository root:

```sh
python3 -B -m unittest discover -s gateway -p 'test_approvals.py'
python3 -B gateway/opencode/test_approvals_integration.py --binary "$(command -v opencode)"
```

The integration probe is registered as an isolated scenario in
[`cli_regressions.py`](../gateway/opencode/cli_regressions.py), appended after
existing scenarios, and the changed paths are registered in
[`tooling_changes.py`](../gateway/tooling_changes.py). The automatic CLI run
passes its selected `--binary`; the standalone invocation still requires an
explicit binary. The command prints a single `APPROVALS_REPORT` JSON line
followed by one status line per probe. The JSON includes the resolved binary,
observed version, help excerpts, loopback-only observations, preview/control
captures, policy fixture outcomes, request counts, failures and an
`open_verification` list. It contains no real credentials or real user state.

Exit status:

- `0`: the binary was 2.6.7 and the policy fixture and asserted native probes
  matched their expected observations. This does **not** establish the
  installed binary's native classifier/reviewer behavior or clear the blocked
  story.
- `1`: one or more probes observed a mismatch or raised an error. Inspect the
  report and screen excerpt for the failing probe.
- `2`: the version prerequisite failed, or a required `--binary` was not
  supplied.

## Acceptance mapping and open verification

The deterministic fixture policy helper and isolated regressions cover these
behaviors without touching a personal profile:

- **Recommendations and changed actions:** recommendations against fixture
  actions; explicit denial precedence; fresh review on changed command,
  argument, destination or working directory. The native changed-request probe
  separately observes fresh prompts for changed destinations, commands and
  same-destination changed arguments.
- **Bounded automatic grant and timeout:** only defined low-risk actions inside
  containment are automatic; ambiguity, reviewer failure, reviewer timeout,
  boundary crossing and non-low-risk actions route to `manual`.
- **Execution-host enforcement:** decisions are advisory records with
  `enforced_by: "host"`; the local execution adapter wires decisions to real
  temporary file reads and edits, runs only after a recorded `allow`, and
  re-checks containment. Regression coverage gates real temporary files through
  manual, denied, changed and forged routing/delegation-claim actions without
  executing them, then verifies reviewer/retry behavior on parent and child
  session requests.
- **Records, minimization and scoped retry:** host-owned decision records and
  minimized reviewer payloads; scoped retry only for a pending manual decision,
  one exact unchanged request, session-bound and refused for denials.
- **Replay, delegation and scopes:** replay prompt counts and decisions;
  routing/delegation claims cannot grant access; once, session/always and
  reject comparison across separate parent, child and fresh sessions; preview
  of affected patterns and all same-session pending requests closed by a
  rejection; session grants that expire without a persisted always rule.

### Native project scope is separate from broker session scope

The deterministic `ApprovalBroker` keeps its own `allow_session` and `always`
choices in memory for one session on one broker instance. It never persists a
rule across sessions, does not write native OpenCode project state, and expires
the grant at `end_session`. This story does not enable or change native OpenCode
`Always allow`.

The installed OpenCode 2.6.7 control is different: its secondary dialog states
`This will always allow edit for this project.` The isolated fixture measures
that native project behavior with the same isolated user state across two
distinct disposable Git projects. It observes 1 prompt in the first session
for both edits, 0 prompts and no inputs for a fresh session editing the same
project, both configuration-file checks unchanged (and still unchanged after
the rejection), and a prompt in the different project where rejection leaves
the target unchanged with a rejection receipt. That native project persistence is not the broker's
session-only grant and is not enabled by this repository's profile changes.

Measured limits: the native project-persistence observation covers an installed
OpenCode 2.6.7 binary, Mini sessions, one synthetic loopback provider, an
isolated home, Git projects with unique root commits and no hooks or signing,
and edits to one file path. It does not establish behavior for non-Git
directories, other actions, TUI or server API sessions, concurrent sessions,
restart cleanup, or paths outside containment. The native persistence state is
kept in isolated application storage; explicit configuration files tested
before and after are unchanged.

Native installed-binary behavior and remaining live boundaries stay separate
from that deterministic fixture evidence:

- **Installed binary classifier/reviewer:** the fixture reports exposed tool
  names and CLI help findings; no bounded classifier or approval reviewer is
  assumed in 2.6.7. Wiring the host policy helper into a real OpenCode plugin
  or server path is not done here and remains separate confirmation.
- **Native low-risk grant, reviewer failure and boundary crossing:** native
  host enforcement of configured allow/deny/ask and manual rejection is
  observed by the probes; native automatic decisions remain unverified.
- **Host-side recording in a live server:** the fixture helper records
  decisions in memory only; live server persistence, operator UI for scoped
  retry and remote reviewer isolation remain unverified. `LocalExecutionHost`
  is exercised only by the deterministic fixture regressions; it is not loaded
  into the installed OpenCode server or TUI.
- **Native prompt/decision replay:** native prompt counts and the delegated
  child follow-up are observed; concurrent real sessions and replay against a
  live server remain open.
- **Always allow parent/child scope:** recorded as open if the control is not
  present. The fixture measures native project-scoped persistence across fresh
  same-project sessions and rejection in a second project, while parent/child
  Always scope remains separate and is recorded by its own probe.
- **Changed working directory:** the changed-request probe includes a shell
  command containing `cd` within the fixture. A distinct tool
  working-directory argument is not assumed unless the installed tool schema
  exposes and allows it; the policy fixture covers that argument separately.
- **Timeout and scoped retry on a live host:** OpenCode 2.6.7 exposes no
  bounded classifier/reviewer or scoped-retry control, and `LocalExecutionHost`
  is not wired into an installed plugin, server or TUI. Reviewer timeout to
  manual, scoped retry and the real local read/edit adapter are established
  only by the isolated helper regressions and policy probe; live OpenCode host
  wiring remains unverified.

### Remaining manual-only verification

Use disposable fixtures and never change a personal profile or spend provider
credit. These steps verify only what exists; they do not add host wiring:

1. Run the offline regressions:
   `python3 -B -m unittest discover -s gateway -p 'test_approvals.py'`.
   Confirm the cases for reviewer timeout to manual, simulated execution-host
   gating, pending-manual-only scoped retry and parent/child delegation.
2. With the installed OpenCode 2.6.7 binary and fixture environment, run
   `python3 -B gateway/opencode/test_approvals_integration.py --binary "$(command -v opencode)"`.
   Inspect `policy_fixture_recommendations` for `timeout_outcome` equal to
   `["manual", "reviewer-timeout"]`, `timeout_retry_outcome`, `host_gate`, and
   the native `changed_action_args_destination_cwd` and `parent_child_*` probe
   statuses. A zero exit still leaves the live-wiring items above open.
3. After a separate host integration exists, verify in a disposable workspace
   and isolated `HOME`/XDG profile that a stalled reviewer returns `manual`
   (`reviewer-timeout`) without executing the action, an operator
   `grant_retry(..., operator_approved=True)` authorizes only the exact
   unchanged request in that session, a changed request prompts again, and a
   delegated child or another session cannot consume the grant.

Run the standalone check only after the parent/operator has the installed
binary and fixture environment. Report the actual binary version, exercised
loopback services, passed/failed/recovery cases and remaining unverified paths
according to [verification guidance](reference/verification.md). Keep
provider spend and personal memory out of automatic checks; a fixture report
does not by itself clear activation approval for the blocked story.
