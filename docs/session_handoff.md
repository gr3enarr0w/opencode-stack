# Session handoff and local lost-state summary

[`gateway/session_handoff.py`](../gateway/session_handoff.py) adds a local
handoff summary only for state the native OpenCode workflow demonstrably loses
after a disconnect. Native controls remain the primary recovery path:

- `/sessions`, `--continue` and `--session <id>` recover the conversation and
  its history.
- Native history carries review findings, recap notes, decisions and
  unfinished tasks through a reconnect.
- The worktree keeps changed files and native session history retains test
  results. Pending approvals can still be lost when the session API restarts:
  a pre-restart exact pending form may not exist after reconnect. Inspect
  pending approvals in OpenCode; transcript text alone does not prove that an
  approval is still actionable.
- A native fork is sufficient only if it leaves the source conversation
  intact and opens the branch. Advertisement alone does not establish either
  outcome; unsupported or unobserved paths remain gaps.

The local summary does **not** copy those native values. It records only
owner-scoped supervised background-job state from
[`gateway/background_jobs.py`](../gateway/background_jobs.py), unavailable
local service or job recovery paths, and minimal pending-approval presence.
For a recorded pending approval it stores only an opaque owner-scoped SHA-256
digest, never the form identifier, question text, fields, or any
authorization. On reconnect the brief compares native pending-form digests and
reports whether the exact approval is still actionable, was lost, or changed.
Lost, changed, unverified or unrecorded missing pending authorization blocks retry
guidance and requires an explicit fresh manual approval and review in OpenCode;
no automatic retry or grant is performed. The reconnect brief's
`lost_approval_recovery` view makes the lost/changed/unverified approval and any
unavailable local jobs explicitly visible (`visible`, `recovered`,
`requires_fresh_approval`, `next_steps`) while reporting `replay_allowed: false`,
`resubmit_allowed: false`, `automatic_retry_allowed: false` and
`automatic_grant_performed: false`, so recovery is shown without replaying the
interrupted turn. The same requirement applies to a
summary read again after a process restart; native `open_approvals` observations
are preserved as-is and are never treated as approval to retry. Reports are private JSON files under
`${XDG_STATE_HOME:-~/.local/state}/opencode/session-handoffs/<session>.json`.
The existing sprint-handoff Markdown under `opencode/sprint-handoffs/` is
unchanged.

## Recover an approval from the managed service

While the approval is pending, capture its fingerprint from the local OpenCode
background service. After reconnecting, inspect the same session again:

```sh
python3 -B gateway/session_handoff.py write --session "$SESSION_ID" --managed
python3 -B gateway/session_handoff.py reconnect --session "$SESSION_ID" --managed
```

The commands read the local service descriptor under
`${XDG_STATE_HOME:-~/.local/state}/opencode/service.json` and list the session's
pending permissions and forms over IPv4 loopback. They store only owner-scoped
digests. A native permission digest includes its request ID, action, resources,
save scope and tool source. If capture finds no pending approval, it leaves the
previous summary in place. If reconnect cannot read both listings from the same
service instance, it reports the approval as unverified. An empty confirmed
listing after restart reports the approval as lost and requires fresh manual
approval in OpenCode.

The managed restart check uses the installed OpenCode 2.7.0 binary and its native
`service start`, `service restart` and `service stop` commands. The effective
profile and model provider are disposable fixtures. The service PID changes
while the same session survives. The old shell permission disappears and a
reconnect reports the action blocked. The marker has zero writes until the TUI
confirms **Allow once** on a distinct fresh approval, after which it has one write.

## Native capability evidence

[`gateway/opencode/test_session_handoff_integration.py`](../gateway/opencode/test_session_handoff_integration.py)
is an independent native OpenCode capability check for session handoff.
It records what the installed binary actually preserves after a disconnect.
Coordinated with #426 and the #442 background-job baseline.

### Prerequisites

- An installed OpenCode **2.7.0 or later** executable, passed with `--binary`
  or named by `OPENCODE_TEST_BINARY`. The default is `~/.local/bin/opencode`.
  The fixture accepts the exact versions listed in
  [`verified_versions.py`](../gateway/opencode/verified_versions.py); update
  that shared list when a newer version has been verified. The optional
  `opencode ` and `v` banner prefixes are normalized.
- Python 3 with the standard library and `git` on `PATH`, for the temporary
  repository and worktree fixture.
- No hosted credentials. The managed approval scenario starts its own native
  background service on a disposable loopback port. It requires permission to
  run child processes and bind a loopback socket. LiteLLM, Engram, launchd,
  Keychain and a user OpenCode configuration are unnecessary.

The fixture creates a temporary `HOME`, `TMPDIR`, and `XDG_CONFIG_HOME`,
`XDG_DATA_HOME`, `XDG_CACHE_HOME`, and `XDG_STATE_HOME`. It writes a stripped
copy of `gateway/opencode/opencode.json` that removes plugins, instructions and
MCP entries, points `local-gateway` only at a random loopback
`127.0.0.1` OpenAI-compatible SSE fixture, and removes inherited gateway and
proxy environment variables. No personal memory or repository file is written,
and the fixture is removed at exit.

### Run

From the repository root, with an absolute binary path:

```sh
python3 -B gateway/opencode/test_session_handoff_integration.py \
  --binary "$HOME/.local/bin/opencode"

python3 -B gateway/opencode/test_session_handoff_integration.py \
  --suite --binary "$HOME/.local/bin/opencode"

python3 -B gateway/opencode/test_session_handoff_integration.py \
  --managed-approval --binary "$HOME/.local/bin/opencode"

python3 -B gateway/opencode/test_session_handoff_integration.py \
  --require-interactive-fork --binary "$HOME/.local/bin/opencode"

OPENCODE_TEST_BINARY="$HOME/.local/bin/opencode" ./test.sh --cli
OPENCODE_TEST_BINARY="$HOME/.local/bin/opencode" ./test.sh --changed main
```

The first command collects native capability evidence. The standard CLI
suite runs both the lost-state summary and the interactive fork requirement.

Optional arguments:

- `--strict` exits 1 when the baseline observations defined in the script are
  missing. Without it, a completed evidence run exits 0 even when a native
  control or product behavior is missing, and records the gap in the report.
- `--output NEW_FILE` writes the JSON report to a new private `0600` file and
  refuses to overwrite an existing file.
- `--suite` runs the summary and managed approval scenarios and exits 1 if any
  fixture check fails.
- `--managed-approval` runs the managed restart and fresh TUI approval check
  alone and prints `SESSION_HANDOFF_MANAGED_APPROVAL`.
- `--require-interactive-fork` exits 1 unless both isolated TUI modes select
  the older session, open one full-session fork, and preserve the source.

Exit 1 means a required observation or summary check is missing. Exit 2 means
the binary version, arguments or isolated fixture failed a prerequisite. The evidence script prints one
`SESSION_HANDOFF_EVIDENCE {...}` JSON line followed by a short summary. The
suite prints one `SESSION_HANDOFF_SUMMARY {...}` line. Reports contain only
fixture titles, capability booleans, sanitized statuses, changed fixture file
names and provider request metadata; they exclude raw prompts, replies,
terminal bytes and credentials.

### What the checks exercise

- **Reconnect persistence:** creates titled source, review, and selected
  sessions through an isolated loopback `opencode serve`, disconnects that
  server, restarts it on the same temporary state, and checks session listing,
  history, and payload preservation. In the `--suite` scenario a separate
  isolated shared client then reconnects to the restarted fixture server by
  explicit session ID, recalls the source history without showing another
  session, and confirms no provider request or side effect repeated and the
  session payload is unchanged. The alternate-session marker is distinct from
  the same-session recap reply, so missing selection cannot pass on recap text.
- **Continuation and explicit selection:** runs `opencode run --standalone
  --format json` with `--continue` and with `--session <id>`, checking the
  selected session ID and that the scripted provider received the expected
  earlier history. The recap follow-up explicitly targets the retained review
  session. The TUI comparison opens the latest and older fixture transcripts
  in both `--standalone` and `--server` modes. It opens `/sessions`, filters
  for the older title, waits for the filtered row, and selects it. The check
  requires the selected conversation's distinct history on screen. The attached client
  has separate empty local state; it cannot recover the server's transcripts
  by accidentally opening a local database.
- **Native fork discovery:** probes the loopback fork API separately from
  opening a branch. If help advertises `--fork`, the CLI probe requires a
  structured reply on a new session. In both TUI modes the probe looks for
  inherited history and requires a new reply to appear on screen and in the
  new branch's transcript. A separate interactive check opens the command
  palette, chooses `Fork session` and then `Full session`; it requires exactly
  one new session, inherited source history, a branch-only scripted reply and
  an unchanged source payload in both modes. Source history must remain
  readable and unchanged. An API-created session alone does not prove that a
  client opened it. An
  absent flag or incomplete observation stays a gap.
- **Worktree and pending work:** runs a scripted turn in a temporary Git
  worktree that writes `app.py` and `test_app.py`, runs the test through the
  native shell tool, and opens a native question approval. After reconnecting,
  it checks changed files, the retained test evidence, whether the pending
  approval is still present, and that reconnect did not add provider worktree
  requests or change the written file digests.
- **Background job state:** dispatches a native background subagent whose
  loopback provider response is held open, then disconnects the server. The
  report records whether the child session, parent reply, and subagent tool
  state persist after reconnect. Persisted state is not evidence that the job
  continued executing.
- **TUI and effective profile:** starts an isolated standalone TUI in a PTY,
  waits for the configured `Auto` model display name, submits `/sessions`, and
  records which fixture session titles are visible. It then submits a fixture
  prompt and records whether the provider saw the configured model and the
  reply became visible.
- **Local lost-state summary (`--suite`):** reconnects fixture sessions to
  carry review/recap history and recover worktree changes and test evidence.
  It also restarts an isolated loopback shared service, recalls one existing
  session from a separate shared client, and requires the same session, intact
  history, unchanged payload and no additional provider request, so recall
  cannot trigger a repeated side effect.
  Before requesting shutdown, it requires one native form response to confirm
  the exact fixture question on a pending form and records only its opaque
  owner-scoped digest in the local summary. After the old process exits and
  the new session API is ready, it observes the native form state again,
  preserving that native observation separately even when the approval was
  lost. The suite accepts an exact matching native form as actionable pending
  and, when the native form is genuinely absent, requires blocked manual-review
  recovery rather than labeling the missing form preserved. A missing
  pre-restart form fails fixture setup; a replacement or changed form is
  reported as changed. If no local approval digest was recorded, the missing
  pending authorization still requires fresh review and blocks retry. Neither
  path resubmits the prompt or answers the form.
  The report records the before/after form status and match evidence without
  exposing the ID or approval content, and checks both the reconnect brief and
  the CLI-rendered manual fresh approval recovery instruction. The suite
  budgets 210 seconds for fixture work, leaving cleanup time under the
  240-second CLI limit. It also starts an owner-scoped supervised fixture job,
  writes a local summary containing only lost job/service state and approval
  digests, and checks that the file is private and excludes native review,
  recap, worktree, test and approval content; supplies an expected missing job
  and an unavailable fixture service; builds a reconnect brief combining
  native observations with live local job state; and cancels and refreshes the
  job to a terminal state with an explicit retry guidance path.

## Local lost-state summary CLI

Use the summary only for state the native workflow loses. Native review,
recap, decisions, unfinished tasks, worktree changes and tests stay in OpenCode
and are not duplicated. Pending approval content and authorization are never
recorded; only presence and an opaque owner-scoped digest may be stored so a
reconnect can detect loss or change.

```sh
python3 -B gateway/session_handoff.py \
  --state-dir /disposable/summaries --job-state-dir /disposable/jobs \
  write --session ses_owner --service gateway=unavailable \
  --expect-job job_0123456789abcdef --approval-digest sha256:...

python3 -B gateway/session_handoff.py \
  --state-dir /disposable/summaries show --session ses_owner

python3 -B gateway/session_handoff.py \
  --state-dir /disposable/summaries --job-state-dir /disposable/jobs \
  refresh --session ses_owner

python3 -B gateway/session_handoff.py \
  --state-dir /disposable/summaries --job-state-dir /disposable/jobs \
  reconnect --session ses_owner --native native-observations.json
```

Every successful command and every missing-summary response prints one JSON
object. Exit 2 means invalid input or a tampered summary outside lost-state
scope, 4 means the selected session's summary was not found and includes a
visible recovery path, and 1 means a storage or safety error. `write` and
`refresh` create private `0600` files in a `0700` directory
and refuse symlinked or non-independent targets. `refresh` rechecks
owner-scoped live job status and preserves recorded approval digests; a
missing job or unavailable service includes an explicit recovery instruction
and command rather than silently disappearing. `reconnect` preserves the raw
native `open_approvals` observation separately, including `false`, reports
`approval_recovery.status` as `exact_pending`, `lost`, `changed` or
`unverified`, and includes explicit manual fresh approval instructions in
`approval_recovery`, `recovery_paths` and `recovery_instructions` whenever the
approval is not exact and actionable. It always reports no automatic retry or
grant. The module never cancels jobs, calls a provider or writes outside its
selected handoff and background-job state directories.

Offline regressions cover summaries, owner scoping, refresh, symlink/path
refusal, CLI round trips and the lost-state-only boundary:

```sh
python3 -B -m unittest discover -s gateway -p 'test_session_handoff.py'
```

## Acceptance checks still needed

Use native listing, selection and history for the conversation, review/recap,
worktree and test evidence. Do not add a local copy because a probe failed to
observe a control. In `SESSION_HANDOFF_EVIDENCE`, inspect
`observations.tui_control_checks_by_mode`, `observations.fork` and
`open_verification`; exit 0 from the default collector means the run completed,
not that every control worked. The legacy `--strict` baseline is unchanged:
it still expects native approval persistence. For a lost approval, use the
separate `--suite` recovery assertions instead of interpreting its absence as
a suite failure or retrying the gated action.

### Isolated interactive TUI evidence

The installed `/Applications/OpenCode.app/Contents/Resources/opencode-cli`
reported **2.7.0**. In standalone and shared loopback fixture modes, the
`/sessions` picker opened the older conversation, and the command palette's
`Fork session` → `Full session` created a distinct branch. The branch retained
source history and received a scripted marker; the source payload stayed
unchanged. The fixture used isolated HOME/XDG state, a loopback provider and no
personal memory or provider credits. Root `--fork` was not advertised, so that
startup path remains separately unverified. The managed shared service and
installed effective profile were not used. Check the collector's
`interactive_fork_checks_by_mode` for current results rather than treating
completion of the collector as a pass.

### Manual TUI verification

1. Use the installed 2.7.0 or later binary, an operator-prepared disposable
   workspace and an effective profile with only a scripted local provider. Use distinct
   temporary HOME/XDG state, no personal memory or credentials, and no hosted
   route. Record the binary version, chosen model/profile and connection mode
   without publishing config contents. For shared mode use a separate
   loopback fixture `serve`, not a production listener. The existing
   [#442 fixture launcher](background_jobs.md#run-the-isolated-baseline) can
   supply an attached TUI and an isolated server for interactive navigation.
2. In each mode, seed two fixture conversations in the same disposable
   workspace: an older source with a distinct review finding, decision and
   unfinished task, and a newer session with a different marker. Record their
   titles and IDs. Close the client normally. Keeping the fixture server up
   for shared mode, first reopen with `opencode --server "$FIXTURE_URL" --continue`
   or `opencode --standalone --continue`, respectively. Confirm the newer
   marker and not the older source. From that client run `/sessions`, choose
   the older title using the displayed picker controls, and confirm the older
   history, including the review/recap facts. A listing without opening the
   selected transcript does not pass the picker check.
3. Exit the client again. Repeat with `opencode --server "$FIXTURE_URL"
   --session "$SOURCE_ID"` or `opencode --standalone --session "$SOURCE_ID"`
   from the same fixture workspace. It must open the named source rather than
   whichever session is latest. Before retrying any work, inspect the fixture
   worktree and changed files, retained test result, native pending approval
   and owner-scoped live job status. Use the `--suite` fixture for lost-form
   and unavailable job/service recovery; do not approve or retry anything in
   the manual navigation check.
4. From the older fixture conversation inspect the native palette for a fork
   action. If offered, invoke it on the fixture only. Also test the startup
   form by appending `--fork` to the corresponding `--session` command above
   if root help advertises it. Confirm a distinct branch with inherited
   history; send one inert marker to the scripted provider, then reopen the
   original by ID. The marker must be on the branch only, and the source
   history must be unchanged. Record absent, denied or ineffective controls
   as gaps. An API-created branch or seeing the source text alone is not a
   pass. Exit clients normally and stop only the disposable fixture server.

The managed approval scenario covers the native service lifecycle with an
isolated profile. The production effective profile and live job execution
after a server restart remain unverified. See the
[verification matrix](reference/verification.md) for separately authorized live
checks.
