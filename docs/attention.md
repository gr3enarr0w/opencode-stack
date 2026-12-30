# Attention and navigation evidence ([#435](https://github.com/gr3enarr0w/opencode-stack/issues/435))

This page prepares an independent capability check for attention and navigation in
the installed OpenCode 2.6.7 TUI and documents the compact local attention fallback
for [#444](https://github.com/gr3enarr0w/opencode-stack/issues/444). The probe still
records native behavior without claiming that a native control exists; the fallback
only supplies a compact local indicator, navigation target, reconnect dedupe and
redacted preview where installed visibility cannot be confirmed.

The collector is
[`gateway/opencode/test_attention_integration.py`](../gateway/opencode/test_attention_integration.py).
It runs only an explicitly supplied executable in disposable HOME/XDG and project
directories against a loopback scripted provider. It uses no real service, hosted
account, personal credential, memory write, or operator profile. Observed `true`,
`false`, `null`, and `unverified` values are retained as evidence; a missing native
control is not turned into a claim that the feature cannot exist.

## Prerequisites

- An absolute path to the installed OpenCode 2.6.7 executable (`--binary` or
  `OPENCODE_TEST_BINARY`). The probe refuses a relative path, non-file, or
  non-executable, runs `--version` in a disposable home, and requires `2.6.7` in
  its output.
- The fixture dependencies already used by [`test_cli_ux.py`](../gateway/opencode/test_cli_ux.py):
  Python, the repository's pinned LiteLLM environment (or the installed runtime
  `litellm` executable), and permission to bind loopback ports only.
- The tracked `gateway/opencode/opencode.json` template is read only to copy the
  provider model shape, `orchestrator`/`general`/`explore` agents, and routing
  policies. Plugins, instructions and MCP servers are omitted, and permissions are
  reset to either `allow` or `ask` on edit/write for each scenario. This is an
  isolated template-derived profile, **not** the operator's effective profile.
- OpenCode 2.6.7's TUI may ignore `default_agent` (see the development-agents
  guidance). After startup the probe records `agent_selection` and makes a
  best-effort `Shift+Tab` cycle until the screen shows `Orchestrator`; a missing
  selection remains visible as an unverified result.
- Use a synthetic fixture project. Do not launch the probe against personal
  sessions or write to user memory.

Run selected scenarios or all of them:

```sh
python3 -B gateway/opencode/test_attention_integration.py \
  --binary "$HOME/.local/bin/opencode" \
  --scenario approval \
  --scenario unread \
  --scenario failed_job \
  --scenario redaction \
  --scenario reconnect
```

The command prints one JSON document (`opencode-attention-probe-v1`). It never
prints raw terminal contents. The synthetic fixture token is isolated to a temporary
project file and session store; error messages scrub `sk-`-shaped values. The output
contains the executable path and version, so review before attaching it to an issue.
The probe is wired into [`gateway/opencode/cli_regressions.py`](../gateway/opencode/cli_regressions.py)
with the same `--binary` option as the other native probes, and
[`gateway/attention.py`](../gateway/attention.py) and
[`gateway/test_attention.py`](../gateway/test_attention.py) are registered in
[`gateway/tooling_changes.py`](../gateway/tooling_changes.py).

Exit status distinguishes collection from capability:

| Exit | Meaning |
| --- | --- |
| `0` | Every selected scenario produced `status: "collected"`. False, null and unverified observations are still present in the JSON. |
| `1` | At least one selected scenario has non-collected status (for example the TUI did not show the configured `Auto` model name or a resume marker did not appear). |
| `2` | Invalid input, failed `--version` / 2.6.7 check, or fixture gateway setup failure. |

## What the probe exercises and records

Candidate native chords are exercised as inputs and recorded with their observed
effect. The probe does not assume that any candidate chord is bound in the installed
build. In particular, `Ctrl+X` is used as the leader followed by `n`, `l`, Right,
Left and Up; each attempt records whether the screen changed and which fixture
markers became visible. A false result remains unverified until confirmed by the
applicable OpenCode reference or a recorded run.

| Scenario | Fixture behavior | Recorded evidence and limits |
| --- | --- | --- |
| `approval` | An orchestrator parent delegates to a `general` child. The child requests an edit in the disposable project. The parent remains a live process with a waiting marker. If the prompt is visible, the probe tries child/parent chords, records the project basename and any `worktree` text, allows once, checks the file changed and the child completed, returns to the parent and sends a follow-up. | `approval_prompt_visible_before_nav`, prompt markers (`attention-child.txt`, `Allow once`, `Reject`), `child_started`, `parent_process_alive_while_approval_pending`, `navigation_attempts`, `child_session_navigated`, `project_basename_visible_in_child_view`, `native_worktree_label_observed`, `child_edit_applied`, `return_parent_attempts`, `returned_to_parent`, `parent_followup_replied`, `parent_stays_active_after_child`. Approval timing is prompt-to-decision only. A blocked or absent prompt is left unverified rather than reported as a native denial. |
| `unread` | Session A leaves a child edit approval pending. The probe tries the candidate new-session chord, then submits session B only if a second session was actually created (preferring SQLite session count growth). It checks the active view for inactive titles or textual unread indicators, then tries the candidate session-list chord. | `session_a_activity_pending`, `second_session_created_via_key`, `session_b_reply_visible`, `active_view_contains_inactive_title`, `active_view_contains_unread_word`, `active_view_contains_pending_or_approval_word`, `inactive_activity_pending_while_b_active`, `session_list_opened`, `session_list_shows_inactive_title`, `session_list_shows_both_titles`, `session_list_shows_child_description`, `native_unread_indicator_observed`. If the pending approval intercepts the new-session chord, session B is not submitted. Icon-only tabs or badges are outside text-cell replay and stay unverified. |
| `failed_job` | A shell command in the disposable project prints a unique marker and exits 1, then the model's reply reports the failure with a separate unique marker. Separately, a parent delegates a background job; the child returns a unique output marker and the parent reports a completion marker. | `failed_test_output_visible`, `failed_test_output_elapsed_ms`, `failure_status_visible`, `failed_test_report_visible`, `failed_test_elapsed_ms`, `failed_test_detection_source`; `completed_job_visible`, `job_output_marker_visible_at_completion`, `completed_job_elapsed_ms`. Failed-test detection is timed to the visible model failure report (`failed_test_detection_source: "report"`); raw shell output visibility is recorded separately because the installed TUI may collapse or omit it. The fixture monitors complete frames and reports elapsed time only from the relevant provider dispatch/completion event to visibility of the report/completion marker; an unobserved marker yields `null`, never a timeout-derived or raw-output value. Elapsed values measure screen visibility, not a human's search or click time. |
| `redaction` | The disposable project contains a synthetic `sk-ant-FAKE-...` token. A shell command prints a unique prefix followed by that token. The probe inspects every complete screen frame until completion or timeout and then inspects persisted `opencode.db` data for the token. | `preview_prefix_visible`, `fake_credential_visible_on_screen`, `preview_omits_fake_credential` (only true/false when the prefix was seen; otherwise null), `fake_credential_visible_after_completion`, `secret_turn_completed`, `session_store_stats`, and `fixture_output_contains_fake_credential_in_session_store`. The token is synthetic; no real credential is used. |
| `reconnect` | A completed background job's marker is captured, the TUI is terminated, then the probe relaunches with `--continue`, falling back to `--session <id>` discovered from `opencode.db`. It watches complete resumed frames for the completion marker and alert wording, and compares pre/post screen marker counts, SQLite row/occurrence counts, and provider request counts. | `initial_completion_visible`, `resume_attempts`, `resumed_completion_history_visible`, `screen_marker_occurrences_before/after`, `provider_requests_during_resume`, `completion_marker_stats_before/after`, `duplicate_completion_rows_created`, `duplicate_completion_occurrences_added`, `completion_replay_duplicate_observed`, `resume_alert_word_visible`, `duplicate_alert_observed`. Duplicate replay is true only when resumed history is observable and requests, SQLite counts, or visible marker occurrences grow; missing evidence stays `null`. Duplicate-alert detection additionally requires visible alert wording in a monitored resumed frame. No native alert/notification control is verified (`native_alert_surface_verified` is null). |

The probe also records a per-scenario `unverified` list whenever an observation
condition was not met. Those entries are the handoff list for the next check.
Each scenario also exercises the local fallback and reports `fallback_*` fields;
those fields prove the executable fallback behavior only, not native TUI behavior.

OpenCode delivers a subagent prompt as the exact native wrapper
`You are a subagent spawned by another session.\n` followed by the prompt. For
the approval, unread, failed-job and reconnect fixtures, the probe keeps the
original user texts and additionally recognizes a child only when the exact
expected child marker is the wrapper's final stripped line. Unrelated messages
and unexpected markers are never matched, so fixture routing does not widen
substring matching or hide completion evidence.

## Compact attention fallback (#444)

[`gateway/attention.py`](../gateway/attention.py) is a read-only local index for
observed attention items: pending child approvals, failed tests and completed jobs.
It does not start OpenCode, change profiles, install a watcher or claim a native TUI
control. It produces one redacted JSON document (`opencode-attention-v1`) with:

- compact indicators ordered as approval, failed test, then completed job;
- each item's `session`, `parent_session`, `worktree`, `worktree_name` and
  navigable `target` so a pending child can be resolved to its owner session and
  worktree while the parent remains active;
- stable event deduplication, including replaying the same events with a previous
  report after reconnect, which suppresses duplicate alerts. An explicit
  `id`/`event_id`/`dedupe_key` is the stable identity even when reconnect replay
  refreshes presentation fields or omits fields carried by the first event;
  events without an explicit id fall back to a composite identity;
- cancellation/resolution: an event whose kind is `cancel`/`cancelled`/`dismissed`/
  `resolved` (or carries a matching suffix such as `approval_cancelled`,
  `failed_test_resolved`, `job_resolved`) clears the matching item. With a
  `target_id`/`resolved_id`/`cancels` field it removes the matching item by its
  explicit event id (or hashed id); without one it removes all items of the implied
  kind (`approval`, `failed_test` or `completed_job`; bare `cancel`/`resolve`
  aliases use `target_kind`/`item_kind`, else `approval`). Cancelling an unknown id
  is a no-op; replaying a cancel after reconnect does not recreate an item;
- bounded single-line `preview`/`label` redaction for `sk-` tokens, bearer values,
  password/key fields and explicitly supplied secrets passed as either one string
  or a sequence of strings. Explicit redaction also applies to `session`,
  `parent_session`, `worktree`, `worktree_name`, their `target` values and
  restored previous reports so secret-shaped fixture values do not leak through
  navigation fields.

The index accepts a JSON event array (or `{"events": [...]}`) from a file or stdin:

```sh
python3 -B gateway/attention.py events.json
python3 -B gateway/attention.py --previous prior-report.json events.json
python3 -B -m unittest discover -s gateway -p 'test_attention.py'
```

Exit `0` prints the report; exit `2` reports malformed input without echoing raw
input or preview secrets. In the integration probe, an unexpected scenario failure
is emitted as `status: "error"` with `failure_visible: true`, a scrubbed
`failure_reason`, and `raw_screen_persisted: false` (never raw terminal frames or
`sk-` tokens), and it keeps the non-zero exit status. The integration probe appends `fallback_attention_indicator`,
`fallback_pending_located`, `fallback_pending_located_by_parent_and_worktree`,
`fallback_pending_navigation_target`, `fallback_failed_test_indicator`,
`fallback_completed_job_indicator`, `fallback_preview_omits_fake_credential`,
`fallback_reconnect_duplicate_alerts_avoided`,
`fallback_reconnect_refreshed_alerts` and
`fallback_reconnect_refreshed_duplicate_avoided`. These are local fixture
observations, not live-profile or native-UI success claims.

## Observed native controls and gaps

No recorded probe run is checked into this change, so this page does not claim any
native TUI navigation, unread, alert, worktree or redaction control as satisfied.
The following is the known evidence boundary before a run:

| Story need | Evidence available before the probe run | Status / open verification |
| --- | --- | --- |
| Child approval prompt in the installed TUI | The existing `test_scope_prompt.py` fixture observes `Allow once`/`Reject` markers and one-time approval in native **Mini**, not the full TUI; prior mini approval checks pass. The probe records the same prompt shape in the installed TUI fixture. | Unverified for installed full TUI and for the effective profile. The fallback index locates the pending item and fixture session/worktree target. |
| Locate/navigate to the right child session and worktree while parent stays active | Candidate native child/parent cycle chords and project basename/`worktree` text are recorded by `approval`. Existing development fixtures exercise `opencode_worktree_remove`, which does not establish TUI worktree visibility. | Native navigation/worktree labels unverified. The fallback target carries the fixture child, parent and disposable worktree. |
| Unread tabs / inactive session activity | The `unread` scenario records candidate new-session and session-list controls plus any textual unread or inactive-title indicators after removing fixture markers from the text check. | Unverified; absence of text does not rule out icon-only UI. No separate unread indicator was added. |
| Find failed test and completed job quickly | `failed_job` records time until each marker first appears in a complete screen frame and records the compact fallback indicator for each. | Native timing remains unverified until a run is recorded; the fallback indicator is executable and unit-tested. |
| Reconnecting without duplicate alerts | `reconnect` records history/marker replay and provider/SQLite duplicate counts across `--continue`/`--session`, and verifies fallback replay suppression using the previous report. | Native duplicate alerts remain unverified; fallback replay suppression is unit-tested. |
| Output previews omit fake credentials | `redaction` records frame-by-frame visibility and session-store occurrences for a synthetic token, and verifies the fallback preview omits it. | Native redaction remains unverified until a run is recorded; fallback preview redaction is executable and unit-tested. |
| Effective-profile exercise | The probe deliberately uses an isolated template-derived config with external plugins, instructions, MCP and personal credentials removed. | Open manual verification after #442 and #438 clear; do not treat isolated fixture evidence as effective-profile evidence. |

Native controls that later evidence may show sufficient must be recorded with the
exact binary version, chord or gesture, terminal size, scenario and observed field
values. If recorded native visibility falls short, describe the gap first; the local
fallback indicator is the smallest executable indicator added here.

## Manual verification (non-destructive)

The installed TUI and effective-profile checks stay manual because automatic checks
must not open personal sessions, personal memory or hosted credentials. Use a
disposable project directory, synthetic fixture files and disposable `HOME`/`XDG_*`
directories; never point these steps at personal session data.

1. Copy only the parts of the effective profile needed for the check into the
   disposable `XDG_CONFIG_HOME`/`XDG_DATA_HOME` directories. Replace providers with
   the loopback fixture and remove external MCP servers, plugins and instructions
   that could write memory or reach the network. Keep edit/write permission `ask`
   for the approval scenario.
2. Run the automated probe against the installed binary with the isolated profile:
   `python3 -B gateway/opencode/test_attention_integration.py --binary /absolute/path/to/opencode --scenario approval --scenario unread --scenario failed_job --scenario redaction --scenario reconnect`.
   Record the output JSON and exit status; `unverified` or false observations remain
   evidence rather than failures to hide.
3. In the `approval` fixture, confirm `parent_process_alive_while_approval_pending`
   and `parent_waiting_visible_at_prompt` while the prompt is visible, then record
   which candidate chords (if any) reach `child_session_navigated`,
   `project_basename_visible_in_child_view` and `native_worktree_label_observed`.
   Verify the fallback target resolves the child, parent and disposable worktree via
   `fallback_pending_located_by_parent_and_worktree`.
4. In `failed_job`, record `failed_test_elapsed_ms` (report-based detection),
   `failed_test_output_elapsed_ms` (raw output, may be `null` when collapsed) and
   `completed_job_elapsed_ms`; separately time from prompt submission to locating each
   marker using native TUI controls. Keep the compact fallback indicator only where
   native visibility or navigation is confirmed insufficient.
5. In `reconnect`, compare `completion_marker_stats_before`/`after`,
   `provider_requests_during_resume`, screen marker counts and any alert surface after
   `--continue`/`--session`; verify the refreshed fallback replay reports
   `fallback_reconnect_refreshed_duplicate_avoided: true`.
6. In `redaction`, confirm the synthetic `sk-ant-FAKE-...` token is absent from every
   observed preview frame and persisted session store, and inspect the fallback JSON
   for `fallback_preview_omits_fake_credential: true`. Delete the disposable
   directories when finished.

## Evidence links

These references frame the comparison and candidate controls. They are not evidence
of the installed 2.6.7 build until confirmed by a recorded run:

- OpenCode keybindings: [keybind documentation](https://opencode.ai/docs/keybinds/)
- OpenCode subagent permissions history: [OpenCode releases](https://github.com/sst/opencode/releases)
- Claude agent view / subagents: [Claude Code subagents](https://docs.anthropic.com/en/docs/claude-code/sub-agents)
- Codex CLI commands: [Codex CLI reference](https://developers.openai.com/codex/cli/reference)

Related repository references: [verification matrix](reference/verification.md),
[orchestrator acceptance](reference/orchestrator-acceptance.md), and the reusable
fixtures in [`test_cli_ux.py`](../gateway/opencode/test_cli_ux.py) and
[`test_scope_prompt.py`](../gateway/opencode/test_scope_prompt.py).
