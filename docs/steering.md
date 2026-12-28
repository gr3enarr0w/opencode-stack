# Correct a running task, queue follow-ups, and ask side questions

This is the operator guide and verification note for issue #440. The approach is native-first: use the running OpenCode TUI for corrections, queued follow-ups, side questions, and command discovery. No production defaults, provider routes, plugin configuration, permissions, or background watcher were changed. When native mid-run correction is not observed at the provider, the probe records that failure and uses an explicit, verified interrupt/resubmit fallback.

## Native controls

| Task | Operator action | Expected observable result | Probe check |
| --- | --- | --- | --- |
| Correct a running task | Type the correction in the composer and press Enter while the run is active. | On builds that support native mid-run correction, the provider receives the correction in the same conversation with no duplicate run or new session. If only the original task request is recorded, treat native correction as unsupported and use the explicit fallback below; visible correction text alone is not delivery proof. | `run_steer` in [test_steering_integration.py](../gateway/opencode/test_steering_integration.py) |
| Queue a follow-up | Type the follow-up and press Ctrl+X, then Enter. | The prompt is held until the active run completes; it does not run immediately. | `run_queue` |
| Inspect/remove queued prompts | Open the queued-prompt picker and remove one queued entry. | Both queued prompts appear in the picker; the selected row is visibly identified and removal is confirmed by reopening the picker before the paused request is released; the removed prompt never reaches the provider; the retained prompt runs after the paused task. | `trigger_queue_picker` and `remove_queued_prompt` |
| Ask a side question | Enter `/btw <question>` while a task is active. | The side question gets its own visible answer. The next normal turn retains the main task context and excludes the side question and answer. | `run_btw` |
| Assess palette views and scheduling | Open the command palette while idle and while running; also inspect the slash-command list. | The probe captures both palette views, reports view-specific entries, and records any native scheduling terms it finds. | `probe_palette` |

The probe records the winning picker and removal controls in its `STEERING_REPORT` JSON. Paused runs stream a real assistant content delta and hold the SSE response open; the probe waits until that delta is rendered before exercising Enter steering, Ctrl+X then Enter queueing, or `/btw`. A role-only chunk or an echoed correction on screen is not accepted as delivery: steering succeeds only when the scripted provider receives a correction request, and the probe also waits for the composer to paint typed text before pressing Enter. Paused handlers notice a client abort so a cancelled stream does not hold the old request open. Picker discovery tries a command-palette queue/queued command first (recording the palette search and invocation rows), then direct keys (leader+Enter/Up/Down/P, Up, Alt+Up, Ctrl+Up, Ctrl+Q) and finally slash commands only when a completion menu is actually visible. Removal keys are Delete, Backspace, `x`, `d`, Ctrl+D, `r`, and Ctrl+X; the probe does not assume an unverified binding. Because a letter key can filter the picker rather than remove an entry, every removal candidate must have a visibly selected row and must be confirmed by closing and reopening the picker to see exactly the retained prompt; a temporarily hidden prompt is never treated as removed and the paused request is not released until that check succeeds. The palette probe tries Ctrl+P, leader+P, and Ctrl+K. If a control is absent or behaves differently, the probe fails with the visible screen tail and recorded attempts so the gap can be updated from observed evidence.

## Native failure fallback

The probe gives native Enter steering one bounded observation window for the scripted provider to receive a correction request. It does not retry or tune timeouts based on screen text. If only the original task request is observed, the probe records that native failure and applies the explicit safe fallback:

1. Record the provider requests observed before fallback and whether correction text was visible on screen.
2. Clear any leftover composer draft, interrupt the active run with Escape (unless the run already aborted), and verify cancellation through either the provider stream closing or a new explicit cancellation/status transition persisted by OpenCode (an aborted/cancelled/interrupted part or message error, or an active-to-idle session status transition). Native cancellation can be recorded in OpenCode's session state without immediately closing the paused loopback socket; a pre-existing aborted row, unrelated idle row, or visible text is never proof. If neither the stream close nor a new status transition is observed, refuse to resubmit and fail visibly rather than risk two active runs.
3. Only after cancellation is verified, explicitly end the reversible paused fixture request without emitting stale upstream content, and wait until that old upstream stream has stopped before resubmitting.
4. Clear any leftover composer draft, submit the correction again exactly once in the same conversation, and require the provider to receive exactly one correction request.
5. Verify the correction request preserves the original task context, exactly one original task request exists (no duplicate run), the session count is unchanged, no duplicate correction request appears, and a bounded settle window shows no late duplicate or stale upstream work.

`STEERING_REPORT` preserves the native failure: `scenarios.steer` contains `native_steering_attempted`, `native_steering_delivered`, `native_failure_observed`, `fallback_used`, `fallback_interrupt_verified`, `verifiable_delivery`, request counts, and session counts; on native failure it also records `native_failure_requests`, `native_correction_text_visible`, `fallback_control` (`escape-then-resubmit`), `interruption_sources` (`provider_stream_closed` and/or `session_status_transition`), a redacted `cancellation_status_evidence` summary, `paused_fixture_client_abort`, `paused_fixture_cancelled`, `paused_fixture_closed_before_resubmit`, and `duplicate_upstream_work: false`. The top-level `native_steering_gap_reported` flag is true whenever native delivery was not observed. A build with working native steering reports `native_steering_delivered: true` and does not use the fallback.

Operator invocation of the same safe fallback is: try Enter steering; if no new provider request carries the correction, press Escape to interrupt the active run, wait until the run is no longer active, clear the composer, then submit the correction again in the same conversation and confirm the new request contains the original task plus the correction with no second active run or session. The fallback is an interrupt/resubmit recovery, not true in-flight steering, so it does not complete the old response and does not roll back work the interrupted run already performed.

## Focused checks

Run from the repository root with the installed OpenCode binary:

```sh
python3 -B -m unittest discover -s gateway -p 'test_steering.py'
python3 -B gateway/opencode/test_steering_integration.py --binary "$(command -v opencode)"
./test.sh --changed main
./test.sh --cli
```

Set `OPENCODE_TEST_BINARY` to an absolute executable path when the managed binary is not on `PATH`. The integration probe uses disposable `HOME` and `XDG_*` directories, a disposable project, and a scripted loopback provider. It makes no hosted request, uses no credential or personal memory, and leaves existing OpenCode profiles untouched. The probe targets the installed OpenCode v2.6.7 and reports the actual binary path and version, including a `STEERING_REPORT` line with native delivery or the verified fallback. The unit command also exercises the explicit `SteerFallback` state and delivery checks in [test_steering.py](../gateway/test_steering.py): native success, refusal to resubmit before a verified interrupt, rejection of duplicate task/correction requests or a changed session count, and the structured cancellation/status-transition classifier (new aborted part or message error, active-to-idle transition, ignored pre-existing markers and prompt text, and missing baselines).

## Scheduling pilot (offline, fake clock)

Native timed or bounded-recurrence prompt scheduling is assessed by the probe's slash-command and command-palette scan. Where no native control is observed, no production watcher is added. The offline pilot in [steering.py](../gateway/steering.py) exists only to demonstrate the required expiry and cancellation semantics deterministically:

- `FakeClock` advances only when the caller advances it; nothing reads the wall clock.
- `PromptScheduler.schedule_once(prompt, at, expires_at=...)` schedules one prompt at a chosen time.
- `PromptScheduler.schedule_recurrence(prompt, first_at, interval, max_runs, expires_at=...)` bounds recurrence by both `max_runs` and an optional expiry. A run due at or after `expires_at` does not fire.
- `cancel(job_id)` is terminal and idempotent. `tick()` returns due `Dispatch` values in scheduled order and never duplicates a completed or expired job.
- `snapshot()` exposes job state without prompt text. The pilot performs no OpenCode call, no file write, no daemon loop, and changes no production default.

The unit checks in [test_steering.py](../gateway/test_steering.py) demonstrate one-shot execution, bounded recurrence, expiry at the deadline, expiry while waiting for a later due time, cancellation before and after the first run, ordered multi-job dispatch, redacted snapshots, and rejection of invalid schedules. The caller decides what to do with a returned dispatch. Do not wire this pilot into a production watcher without a separate approved design covering persistence, single-run bounds, expiry/cancellation UI, opt-in startup, and actual OpenCode session integration.

## Observed gaps and unverified paths

- On the installed OpenCode 2.6.7 scripted fixture, native Enter steering during a paused run left correction text visible but recorded only the original task provider request. The probe therefore records `native_steering_delivered: false` and verifies the interrupt/resubmit fallback. Escape cancellation is verified from OpenCode's persisted aborted part/message or active-to-idle status transition when the paused provider socket does not close immediately; the report names the verified source. Actual binary path and version are reported per run.
- The fallback is interrupt/resubmit, not true in-flight steering: it aborts the active response, cannot recover output from that interrupted response, does not undo side effects already performed before interruption, and requires a verified provider request after resubmission. If neither stream closure nor a new explicit cancellation status transition is verified, the probe refuses to resubmit and fails. The paused fixture is only ended after that independent verification, and the old upstream handler must close before the single corrected request is sent.
- Native v2.6.7 picker/removal keybindings, palette view differences, and any scheduling commands are only confirmed when the integration probe is run against that binary. The probe reports `palette_view_specific`, `scheduling_controls_found`, and `scheduling_gap_reported` rather than assuming the result.
- A missing native scheduling control is recorded as a gap. No background watcher or scheduler daemon is implemented in this change.
- The fixtures establish provider-request, session-count, and visible-terminal behavior for synthetic text only. They do not establish hosted-model compliance, visual layout quality, or live-service behavior, and a passing fixture does not prove the full [verification matrix](reference/verification.md) readiness.
- Denials or behavior differences outside the scripted fixture are not assumed: if a control is absent or unsafe, the probe fails with the observed screen tail and recorded provider requests. That is a denial/gap to report, not a reason to add a broader permission or workaround in production config. See [work with OpenCode](how-to/work-with-opencode.md) for ordinary operator workflows.
- Recovery after an interrupted probe is to close only the disposable TUI process; existing user sessions, profiles, and memory are outside the fixture.
