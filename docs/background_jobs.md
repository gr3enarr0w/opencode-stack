# OpenCode background jobs and reconnect (#442)

Use native controls first. This branch adds a baseline probe and an explicit, owner-scoped supervisor fallback for controls the connected server does not expose; it does not modify the live profile, grant permissions, change key bindings, or add UI controls. The current 2.6.7 baseline observed that `--server` attach and client reconnect rendered the owner and left active workers progressing, while an active child-session abort returned HTTP 404. Other native TUI behavior remains in the manual checklist below. A fixture result does not establish behavior for a personal profile or every client/server combination.

## Run the isolated baseline

Use the absolute path to an installed OpenCode executable from the current verified version list. The probe checks `--version` itself and starts its own loopback `opencode serve` and scripted OpenAI-compatible provider. It attaches the real TUI, not an SDK or a simulated TUI. It uses a temporary workspace, HOME and XDG directories; uses the tracked stack profile's agent and permission definitions; replaces model pins with one fixture model; and omits plugins, instructions and MCP. No real gateway, paid provider, personal configuration, Engram or other memory service is required. This is an isolated **effective fixture profile**, not an audit of the live profile. Use a disposable temp parent outside the checkout and personal profile. Use the installed executable, not an installer or a command that downloads it. The fixture settings are not a network sandbox; use an egress-restricted disposable environment if external traffic must be prevented at the OS level.

```sh
python3 -B gateway/opencode/test_background_jobs_integration.py --binary /absolute/path/to/opencode
python3 -B gateway/opencode/test_background_jobs_integration.py --binary /absolute/path/to/opencode --manual-tui
python3 -B gateway/opencode/test_background_jobs_integration.py --binary /absolute/path/to/opencode --expect-version any --inventory-only
OPENCODE_TEST_BINARY=/absolute/path/to/opencode ./test.sh --cli
OPENCODE_TEST_BINARY=/absolute/path/to/opencode ./test.sh --changed main
```

Pass `--temp-parent /absolute/path/to/disposable-parent` to override `/tmp`. Keep the `JOBS_442` rows with the report, including binary/version, effective-profile observation, route status, process outcome, and gaps. The automated scenario sends deterministic prompts to native sessions while opening, detaching and reattaching the TUI. It checks both owner titles on same-server reattach and worker progress after reattachment. If it can bind the build child to its owner, it also tries a direct TUI attachment to that child and checks for its title. That is not evidence that the parent offers a child selector. The scenario uses fixture-only heartbeats, start counts and worker-held file locks as independent witnesses, not as operator-facing job data. It also exercises the supervised fallback against fixture owners from those sessions: fresh CLI invocations recover status and recent output for both running jobs, then check that the intended worker stops, that its sibling and same-owner timeout fixture continue progressing after cancellation returns, and that replaying that owner-scoped cancellation returns `already_terminal` without signalling, restarting, or disturbing either worker. The timeout run also confirms that cancelling the timed-out job clears its active state while retaining timeout metadata and retry eligibility, without restarting it or affecting the sibling, and that replaying either the completed or timed-out owner's cancellation stays a terminal no-op while the sibling continues advancing. A successful run can still contain `not_observed`, `not_discovered`, and `not_exercised` rows. HTTP success and a rendered command label are not proof that an action worked. The shared CLI suite runs the workflow on verified OpenCode 2.7.0 and uses inventory for other versions. Follow the repository's [verification guidance](reference/verification.md) for separately authorized live checks; none of those services are needed by this probe.

The fallback module has offline unit coverage:

```sh
python3 -B -m unittest discover -s gateway -p 'test_background_jobs.py'
```

On OpenCode 2.7.0, the automated scenario also opens a native pane
with `/terminal`, selects it with Ctrl+X then Down, and matches the pane ID
to the owner before and after same-server reattachment. Look for
`native_terminal_replay` and `native_terminal_input`. A unique marker from
the still-running replay worker is visible on reattachment. A different
owner's selected pane delivers one explicit input line to its worker while
the replay worker stays active. The scenario reports when the server lacks
the owner-scoped terminal API.

## Owner-scoped supervision fallback

### Native API adapter

`gateway/native_job_controls.py` can use the native experimental job and PTY
routes when the connected server advertises them in its OpenAPI document. Set
`OPENCODE_PASSWORD` in the environment if the server requires it. Use the
server's exact session, job and PTY IDs; the PTY ID must be established using
the native terminal selector, since a job ID does not identify a terminal.
Replay requires the optional `websocket-client` Python package.

```sh
python3 -B gateway/native_job_controls.py --server http://127.0.0.1:4096 list --owner ses_example
python3 -B gateway/native_job_controls.py --server http://127.0.0.1:4096 status --owner ses_example --job job_example
python3 -B gateway/native_job_controls.py --server http://127.0.0.1:4096 cancel --owner ses_example --job job_example
python3 -B gateway/native_job_controls.py --server http://127.0.0.1:4096 replay --pty pty_example --cursor 0 --seconds 2
```

Cancellation first checks the exact owner and running status and sends only
the advertised per-job request. `requested` is an acknowledgement, not proof
that a worker stopped. If the request times out, check status again before any
retry; a missing job is unknown, not proof of exit, because consumed jobs may
disappear from the native list. Completed jobs visible in that list are not
cancelled again. Replay opens a fresh connection at the supplied server output
offset and writes the raw stream to stdout; it sends no input and does not
automatically track offsets, select panes or restore a terminal screen. Cursor
interpretation, retention and PTY lifetime belong to the server. The caller
must retain the correct cursor for the same PTY and server and separately
verify the resulting stream. A connection closing before the requested replay
window expires returns an error because the output may be incomplete; output
already written to stdout can be partial. Missing advertised routes fail closed. This
adapter has simulated transport coverage; compatibility with installed 2.6.7
and native terminal selection remains unverified where loopback is unavailable.

When the native server lacks a needed owner, status, recent-output, or cancellation control, use the explicit local CLI for commands you launch through it. It records one private job directory per command under `--state-dir` (default `$XDG_STATE_HOME/opencode/background-jobs`, or `~/.local/state/opencode/background-jobs`). Use a disposable state directory for fixtures. The owner is an exact identifier such as the OpenCode session ID; jobs are never listed or mutated across owners.

```sh
python3 -B gateway/background_jobs.py --state-dir /disposable/state \
  start --owner ses_owner --label build --timeout 300 --cwd /disposable/project -- \
  python3 fixture_build.py build
python3 -B gateway/background_jobs.py --state-dir /disposable/state list --owner ses_owner
python3 -B gateway/background_jobs.py --state-dir /disposable/state \
  status --owner ses_owner --job job_0123456789abcdef
python3 -B gateway/background_jobs.py --state-dir /disposable/state \
  output --owner ses_owner --job job_0123456789abcdef --tail 4096
python3 -B gateway/background_jobs.py --state-dir /disposable/state \
  cancel --owner ses_owner --job job_0123456789abcdef --grace 2
python3 -B gateway/background_jobs.py --state-dir /disposable/state \
  start --owner ses_owner --label terminal --pty --cwd /disposable/project -- \
  python3 fixture_terminal.py
python3 -B gateway/background_jobs.py --state-dir /disposable/state \
  pty attach --owner ses_owner --job job_0123456789abcdef --pane pane-1
python3 -B gateway/background_jobs.py --state-dir /disposable/state \
  pty input --owner ses_owner --job job_0123456789abcdef --pane pane-1 --text "fixture-input"
python3 -B gateway/background_jobs.py --state-dir /disposable/state \
  pty replay --owner ses_owner --job job_0123456789abcdef --pane pane-1 --tail 4096
```

Every command prints one JSON object. `start` returns the job ID and initial status; `list` returns only that owner's jobs; `status` includes `state`, `active`, `timed_out`, `retry_allowed`, `exit_code`, owner, label, pid/pgid and timeout metadata. `output` reads a bounded tail of persisted output, so a detached client or a fresh invocation can recover recent output without resending the command. It still checks ownership if process inspection is unavailable; readable output does not establish liveness or retry eligibility. Exit status 3 means owner denial, 4 means missing job, and 2 means invalid input.

Cancellation checks the owner and verifies the live supervisor before signalling only that job's process group. It requires the recorded supervisor identity, live lock, and matching process group before each signal. It sends `SIGTERM`, then `SIGKILL` after `--grace` if live workers remain. A job with a recorded terminal state returns `outcome: "already_terminal"` without signalling or restarting; a later replay of the same owner-scoped cancellation is also a no-op, while a different owner is still denied. If the workers exit just before the signal, cancellation can return `"not_active"` before the supervisor records the exit; check `status` before retrying. An unavailable supervisor cannot authorize signalling surviving workers.

Terminal fallback is opt-in with `--pty`. Each owned job exposes a `pty` status object: `supported`, bound `pane`, `input_available`, and `replay_available`. `pty attach` binds a printable pane identity (at most 64 characters) to one owned job; a different pane or owner is denied with exit 3. `pty input` requires the exact owner, job, bound pane and a running job, accepts one printable line of at most 4096 bytes, appends it only to that job's private input channel (never to a sibling or raw PID), and reports `delivered` and `input_replayed: false`. `pty replay` recovers the bounded persisted output tail by exact owner, job and pane without sending input, works after reconnect or completion, and reports `active`, `state`, `input_replayed: false` and current `input_available`. Input is never replayed by replay or reconnect. Jobs not started with `--pty` report `supported: false` and reject PTY controls, so older/unsupported servers expose no terminal input or replay action. Local PTY prototype limits: input/replay channels live only in the job's disposable state directory while the supervisor process is alive; after supervisor exit, replay reads the output log but input and live pane attachment are unavailable, and nothing survives a host crash or server restart. Output includes PTY line discipline (echo, CR/LF) as written by the worker; restore is a recent tail, not a full-screen terminal emulator, and does not claim native OpenCode pane behavior.

`--timeout` records a deadline; it does not auto-kill or retry. If any worker remains in the job's process group after the deadline, including descendants whose original command has exited, `state` is `timed_out`, `active` is true, and `retry_allowed` is false. A verified exit or cancellation can make retry eligible; an unknown exit (`lost`) does not. Retry is always an explicit operator decision. The regression tests include reading output from a timed-out descendant and cancelling it without restarting the command.

## Manual TUI checks

On Rex, run the isolated native harness from this checkout in an interactive
terminal, using the installed binary explicitly:

```sh
python3 -B gateway/opencode/test_background_jobs_integration.py --binary /Applications/OpenCode.app/Contents/Resources/opencode-cli --manual-tui
```

It creates a temporary project, profile, local scripted provider and OpenCode
server; it requires local loopback access. Follow the cancellation and separate
PTY steps below and retain the emitted receipts. An unavailable native control
or an uncorroborated receipt is an open verification gap, not a passing check.
To also run the bounded noninteractive reconnect probe, replace `--manual-tui`
with `--terminal-replay`. Neither mode uses the user's Rex profile or a hosted
provider.

Exit the client normally between steps. If the launcher reports `manual_tui_exit` with `outcome: "failed"`, record the exit code and reattach; the failed client cannot supply a launcher receipt. Do not resubmit a running job.

1. Attach to fixture session **1**. Record what `Ctrl+B` does in that session (including if it is only a leader). Inspect the native command palette and terminal selector for pane actions; record the displayed key bindings, not assumed defaults. Repeat with active work. Note which actions are absent, disabled, or present but ineffective. Do not change production bindings.
2. Submit the exact printed chat prompt for session **1**. Exit **only the attached client**, not the fixture server or the job. Select session **2** from the probe launcher and submit its printed prompt. Exit the client and press Enter to reattach to **2**; then exit and select **1**. With both workers still progressing, use the native session/child and job controls, if offered, to find each job under its owning session and record its status. Check whether child work is visible from the parent and whether the view distinguishes active jobs from completed results the parent has not consumed. Look for `442-RECENT-build` and `442-RECENT-sibling` and record where each appears (live view, child transcript, or PTY buffer). Enter `active-output` at the launcher for the selected owner while its worker is live. It records only whether the bound child transcript contains the recent marker while the worker is still active, advancing, and started once; it does not infer native status UI or act as a native job control. For the timeout criterion, select **4**, exit its attached client, and enter `timeout-prompt` at the launcher. Do not submit the prompt in chat; the launcher sends it once and refuses a second submission. Observe the native timeout result in **4**, then exit the client and enter `timeout-before`. It requires the correlated native timeout result and independent active, advancing, single-start worker evidence. Once `observed`, reattach to **4**, exit only the client, and enter `timeout-after`. This requires a later attachment to the same owner and a still-active single worker whose heartbeat advanced beyond the baseline sample. `not_verified` leaves the criterion open and must not be followed by a retry. This launcher never retries a job or invokes native cancellation.
3. Only if the server offers a control scoped to the exact build job and the UI shows its owner and job ID: exit the client, select `cancel-before`, and enter that ID. Continue only if the launcher reports `workers_active`. After reattachment, use the native job control on that same ID; never abort a parent or close a pane instead. Exit the client and select `cancel-after` with the same ID. The launcher checks that the build worker stopped without natural completion or expiry, both start counts are still one, and the sibling advances. Work within the workers' two-minute lifetime. Keep the actual control label and returned status with the receipt: the launcher corroborates process outcomes, not the identity or invocation of a UI control. If the control is missing, record `not offered`. The automated completed-child abort diagnostic is separate and does not test per-job cancellation.
4. Use **separate** native panes for replay and input. For replay, use an owner with a live fixture job (for example, session **2** if its sibling worker is still running after the build cancellation). If those workers have expired, use a fresh disposable fixture for these pane checks. Run the printed `pty-replay` command once, note the distinct selector label or pane ID and copy the entire `442-PTY-REPLAY:<token>` line. Exit only the client and enter `replay-before` once at the launcher with that pane and marker. The launcher checks the original PTY worker's token, lock and single start, and independently checks the owner's fixture job for a live lock, advancing heartbeat and single start. Missing child-transcript output does not block pane replay evidence. Only proceed after `operator_report_corroborated`; an accepted baseline cannot be overwritten before `replay-after`. Reattach to the same owner, select the same pane using native controls and look for the same marker before entering any pane input. Exit only the client and select `replay-after` with the same pane and marker within two minutes of launch. The automated `supervisor_pty_pane_selected` row checks the fallback's pane binding, not native selection. For input, run `pty-input` in a separate fresh pane. Wait for `442-PTY-INPUT-READY`, send `fixture-input` followed by Enter exactly once, and look for `442-PTY-INPUT:<token>`, not input echo. Exit the client and select `input`. Enter the pane identity and marker at the **launcher**, never in a shell. The markers are unique per launch. Replay requires that the original PTY worker is still live; input requires a matching receipt written by the worker and does not require that the worker or pane survive disconnect. Both checks reject multiple starts. The pane identity and rendered output remain operator observations. If capability or pane identity is unclear, stop rather than sending input or closing a pane as a substitute for cancellation.
5. Exit only the client and choose `q` in the launcher to stop the fixture server. For older-server presentation, use a compatible installed client/server pair in the same disposable setup: run inventory first, then pass `--manual-tui --expect-version any` with that binary. If the fixture session or attach API is incompatible, record it as blocked. Compare available actions with confirmed server capabilities; a label or a route missing from the finite inventory is not conclusive. Coordinate the running-job reconnect receipt with #426 and explicitly distinguish same-server reattach from server restart.

From the checkout, substitute the workspace path printed by the manual launcher. This command only reads the fixture's liveness witness; it does not signal a process:

```sh
python3 -B -c 'from pathlib import Path; import sys; sys.path.insert(0, "gateway/opencode"); from test_background_jobs_integration import worker_status; print(worker_status(Path(sys.argv[1]), sys.argv[2]))' /printed/fixture/workspace build
```

Check for `active` before cancellation and `stopped` after. `unknown` is not proof of exit. If the native timeout is not confirmed by the automated probe, keep the native criterion open; don't try a guessed shell option or issue a retry.

## Use the narrowest available control

| Surface | How to interpret the baseline |
| --- | --- |
| Session/child navigation and transcript | The repository already exercises native subagent dispatch and background-result delivery in `gateway/opencode/test_delegation_integration.py`. That is not process supervision. For #442, verify the child ID and parent binding, and use the child's transcript for historical output only if the marker appears there. Neither a parent transcript nor a busy session alone proves a specific process is running. |
| Job inventory and cancel | Compare the advertised API and actual read/list responses with the TUI. A result in a transcript is not proof that the job is listed as unconsumed; look for explicit state. A child-session abort is not the same API as per-job cancellation. Avoid parent-wide abort when siblings could be affected. If the installed server returns 404 or exposes no owner-scoped control, this branch keeps that native gap and offers only the explicit supervisor CLI above, not a guessed route or UI control. |
| Terminal pane, selector, input and replay | Keep selection and input on the intended pane. Do not send input to an unverified pane, or close a pane as a substitute for cancelling a named job. If the connected server does not expose a capability, leave the corresponding action unavailable in any future fallback; do not gate on client version alone or guess a route. The opt-in local `--pty` supervisor fallback above is the only added terminal input/replay surface; it is hidden (`supported: false`, controls rejected) unless explicitly enabled and bound to the exact owner, job and pane, and adds no UI controls that need hiding. |
| Timeout and retry | A client or tool timeout is not confirmation of process exit. Check the exact owner and job plus independent progress or termination evidence. If still active or unknown, do not retry. If definitively stopped, retry only when still authorized and safe to repeat. When the native shell offers a known millisecond timeout field, the scripted provider requests 2000 ms and looks for a timeout in the tool result for that exact call ID. A timeout-like word elsewhere in history is diagnostic only. The probe reports whether the single fixture worker still holds its lock (`active`), has released it (`stopped`), or could not be checked (`unknown`); that witness does not cover other native processes. `timeout_not_observed` is still a native gap even if worker liveness is known. The probe never retries. The fallback independently checks `timed_out` with `active: true` and `retry_allowed: false`, then verifies worker exit and `retry_allowed: true` after explicit cancellation without issuing a retry. |

## Open verification gaps

- Native 2.6.7 per-job cancellation and unconsumed job state remain unverified/unsupported; the active child abort probe returned HTTP 404 in the baseline. Native active child output and a correlated shell timeout still need evidence. The automated native pane scenario verifies selection, input and replay only for the disposable server and profile it exercises. Record the actual 2.6.7 TUI behavior for Ctrl+B, the pane and selector, child controls, and which results stay unconsumed. The automated route inventory has finite probe paths and is not proof that an undiscovered operation does not exist. Native per-job cancellation is not exercised automatically; the automated abort diagnostic targets a bound child session only.
- Use the manual fixture to check native selector actions, PTY input, and PTY replay on another effective profile or client/server pair. The offline PTY regression validates worker receipts, not OpenCode's terminal implementation. For #426, share the `client_disconnect`, `descendant_binding`, `tui_child_attach`, `recent_output_snapshot`, and `manual_replay_after` rows when available. Same-server client reattachment is the only reconnect scenario here. The probe persists nothing beyond its disposable server and workspace; it proves nothing about server restart, crash, host reboot, replay retention, or orphan repair. The supervisor CLI persists only local job metadata/output and cannot repair processes that detached into another session or survived a host crash.
- Verify old-server presentation only after confirming the server's capabilities and compatible client controls. Inventory-only mode does not verify TUI presentation or capability enforcement. The fallback adds no UI surface, does not infer approvals or permissions from process observations, and requires an explicit operator invocation; it is not a permission grant or sandbox. Local `--pty` input/replay is verified only by the offline supervisor regression, not inside a native OpenCode terminal pane; prototype persistence is limited to the supervisor lifetime and private state directory, replay is a text tail rather than terminal emulation, and native selector/pane identity remains a manual check. It supervises only commands started through its CLI and does not adopt or signal an already-running native server-owned child whose abort route returned 404. Its state directory is private but not encrypted, output is read as a bounded tail, and cancellation covers the job's verified process group only.

Upstream references: [job and PTY API](https://opencode.ai/docs/build/api), [keybindings](https://opencode.ai/docs/cli/keybinds/), [timeout changelog](https://opencode.ai/changelog/v2.3.1).

The optional `--terminal-replay` probe reconnects two real TUI clients to the same session while a separate disposable PTY retains a marker. It verifies owner visibility and one fixture start. Its successful receipt says `fixture_observed_native_unverified` and `native_pty_replay_verified: false`: it does not verify replay inside a native OpenCode terminal pane. Use the manual pane procedure above for that check.
