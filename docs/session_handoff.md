# Session handoff and local lost-state summary

[`gateway/session_handoff.py`](../gateway/session_handoff.py) adds a local
handoff summary only for state the native OpenCode workflow demonstrably loses
after a disconnect. Native controls remain the primary recovery path:

- `/sessions`, `--continue` and `--session <id>` recover the conversation and
  its history.
- Native history carries review findings, recap notes, decisions and
  unfinished tasks through a reconnect.
- The worktree keeps changed files; native session history retains test
  results and pending question approvals.
- A native fork, where advertised by the installed binary, leaves the source
  conversation intact and opens the branch. Unsupported or unadvertised fork
  paths remain reported gaps rather than assumed behavior.

The local summary does **not** copy those native values. It records only
owner-scoped supervised background-job state from
[`gateway/background_jobs.py`](../gateway/background_jobs.py) and unavailable
local service or job recovery paths. Reports are private JSON files under
`${XDG_STATE_HOME:-~/.local/state}/opencode/session-handoffs/<session>.json`.
The existing sprint-handoff Markdown under `opencode/sprint-handoffs/` is
unchanged.

**Status:** fixture implementation and regression coverage are present.
Results are isolated loopback and disposable-state evidence only; they do not
establish live shared-service, hosted-provider, personal-profile or TUI
keybinding behavior.

## Native capability evidence

[`gateway/opencode/test_session_handoff_integration.py`](../gateway/opencode/test_session_handoff_integration.py)
is an independent native OpenCode 2.6.7 capability check for session handoff.
It records what the installed binary actually preserves after a disconnect.
Coordinated with #426 and the #442 background-job baseline.

### Prerequisites

- An installed OpenCode **2.6.7** executable, passed with `--binary` or named by
  `OPENCODE_TEST_BINARY`. The default is `~/.local/bin/opencode`. The `--version`
  banner may be `2.6.7`, `v2.6.7`, or `opencode v2.6.7`; only that known optional
  prefix is normalized and the version must otherwise match exactly. Other
  versions are refused so the report describes a known capability surface.
- Python 3 with the standard library and `git` on `PATH`, for the temporary
  repository and worktree fixture.
- No hosted credentials or real services. The check does not need LiteLLM,
  Engram, launchd, Keychain, or a user OpenCode installation directory.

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
```

The first command collects native capability evidence. The `--suite` command
runs the isolated lost-state summary scenario used by `./test.sh --cli`.

Optional arguments:

- `--strict` exits 1 when the baseline observations defined in the script are
  missing. Without it, a completed evidence run exits 0 even when a native
  control or product behavior is missing, and records the gap in the report.
- `--output NEW_FILE` writes the JSON report to a new private `0600` file and
  refuses to overwrite an existing file.
- `--suite` runs the summary scenario and exits 1 if any fixture check fails.

Exit 1 means a strict baseline observation or `--suite` check is missing. Exit
2 means a prerequisite or usage violation, such as a wrong binary version or an
invalid isolated fixture. The evidence script prints one
`SESSION_HANDOFF_EVIDENCE {...}` JSON line followed by a short summary. The
suite prints one `SESSION_HANDOFF_SUMMARY {...}` line. Reports contain only
fixture titles, capability booleans, sanitized statuses, changed fixture file
names and provider request metadata; they exclude raw prompts, replies,
terminal bytes and credentials.

### What the checks exercise

- **Reconnect persistence:** creates titled source, review, and selected
  sessions through an isolated loopback `opencode serve`, disconnects that
  server, restarts it on the same temporary state, and checks session listing,
  history, and payload preservation.
- **Continuation and explicit selection:** runs `opencode run --standalone
  --format json` with `--continue` and with `--session <id>`, checking the
  selected session ID and that the scripted provider received the expected
  earlier history. The script also retains a review session, then sends a
  recap prompt to the source session's review history after reconnect.
- **Native fork discovery:** reads help output for an explicit fork option,
  probes the loopback session fork route, and, only when observed, checks that
  the source session payload and history remain intact. Unsupported or
  unadvertised fork paths are reported as gaps rather than assumed.
- **Worktree and pending work:** runs a scripted turn in a temporary Git
  worktree that writes `app.py` and `test_app.py`, runs the test through the
  native shell tool, and opens a native question approval. After reconnecting,
  it checks changed files, the retained test evidence, and whether the pending
  approval is still present.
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
  carry review/recap history and to recover worktree changes, test evidence and
  a pending approval; starts an owner-scoped supervised fixture job; writes a local
  summary containing only lost job/service state; checks that the file is
  private and excludes native review, recap, worktree, test and approval
  values; supplies an expected missing job and an unavailable fixture service;
  builds a reconnect brief combining native observations with live local job
  state; and cancels and refreshes the job to a terminal state with an explicit
  retry guidance path.

## Local lost-state summary CLI

Use the summary only for state the native workflow loses. Native review,
recap, decisions, unfinished tasks, worktree changes, tests and approvals stay
in OpenCode and are not duplicated.

```sh
python3 -B gateway/session_handoff.py \
  --state-dir /disposable/summaries --job-state-dir /disposable/jobs \
  write --session ses_owner --service gateway=unavailable \
  --expect-job job_0123456789abcdef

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
owner-scoped live job status; a missing job or unavailable service includes an
explicit recovery instruction and command rather than silently disappearing.
The module never cancels jobs, calls a provider or writes outside its selected
handoff and background-job state directories.

Offline regressions cover summaries, owner scoping, refresh, symlink/path
refusal, CLI round trips and the lost-state-only boundary:

```sh
python3 -B -m unittest discover -s gateway -p 'test_session_handoff.py'
```

## Native controls that suffice and open verification

These controls were observed in fixture form and do not need a local summary
duplication: session listing, `--continue`, explicit `--session` selection,
history retrieval for review/recap findings and decisions, worktree changes,
retained test evidence, pending approvals and source-preserving fork where
available.

The following remain unverified or explicitly limited:

- Shared OpenCode service/attach behavior versus `--standalone`: every session
  is isolated with `--standalone` or an explicit loopback `serve`. Attach help
  availability is recorded but no shared daemon is launched.
- Native fork command/API behavior when no fork is observed, and the full
  source-preservation contract if a fork appears later.
- TUI session selection and fork actions beyond displaying `/sessions`, plus
  any product-specific review/recap presentation across a disconnect.
- Background job execution continuing after reconnect or a server restart
  (rather than only persisted session/tool state). The supervised fixture job
  proves local metadata refresh and recovery paths only.
- Real gateway, hosted model, shared service, credential, personal-memory and
  worktree-UI behavior. Fixture results cannot establish any of those. No live
  success is claimed.

See the [verification matrix](reference/verification.md) for how fixture
evidence and live installation checks are reported separately.
