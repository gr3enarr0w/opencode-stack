# OpenCode background jobs and reconnect (#442)

Use native controls first. This branch adds a baseline probe and an explicit, owner-scoped supervisor fallback for controls the connected server does not expose; it does not modify the live profile, grant permissions, change key bindings, or add UI controls. The current 2.6.7 baseline observed that `--server` attach and client reconnect rendered the owner and left active workers progressing, while an active child-session abort returned HTTP 404. Other native TUI behavior remains in the manual checklist below. A fixture result does not establish behavior for a personal profile or every client/server combination.

## Run the isolated baseline

Use the absolute path to the installed 2.6.7 executable. The probe checks `--version` itself and starts its own loopback `opencode serve` and scripted OpenAI-compatible provider. It attaches the real TUI, not an SDK or a simulated TUI. It uses a temporary workspace, HOME and XDG directories; uses the tracked stack profile's agent and permission definitions; replaces model pins with one fixture model; and omits plugins, instructions and MCP. No real gateway, paid provider, personal configuration, Engram or other memory service is required. This is an isolated **effective fixture profile**, not an audit of the live profile. Use a disposable temp parent outside the checkout and personal profile. Use the installed executable, not an installer or a command that downloads it. The fixture settings are not a network sandbox; use an egress-restricted disposable environment if external traffic must be prevented at the OS level.

```sh
python3 -B gateway/opencode/test_background_jobs_integration.py --binary /absolute/path/to/opencode
python3 -B gateway/opencode/test_background_jobs_integration.py --binary /absolute/path/to/opencode --manual-tui
python3 -B gateway/opencode/test_background_jobs_integration.py --binary /absolute/path/to/opencode --expect-version any --inventory-only
OPENCODE_TEST_BINARY=/absolute/path/to/opencode ./test.sh --cli
OPENCODE_TEST_BINARY=/absolute/path/to/opencode ./test.sh --changed main
```

Pass `--temp-parent /absolute/path/to/disposable-parent` to override `/tmp`. Keep the `JOBS_442` rows with the report, including binary/version, effective-profile observation, route status, process outcome, and gaps. The automated scenario sends deterministic prompts to native sessions while opening, detaching and reattaching the TUI. It verifies both owner titles on same-server reattach and samples progress after reattachment. It uses fixture-only heartbeats, start counts and worker-held file locks as independent witnesses, not as operator-facing job data. It also exercises the supervised fallback against fixture owners from those sessions: fresh CLI invocations recover status and recent output for both running jobs, then check that the intended worker stops and that the sibling advances after cancellation returns. A successful run can still contain `not_observed`, `not_discovered`, and `not_exercised` rows. HTTP success and a rendered command label are not proof that an action worked. The shared CLI suite uses inventory only on versions other than 2.6.7. Follow the repository's [verification guidance](reference/verification.md) for separately authorized live checks; none of those services are needed by this probe.

The fallback module has offline unit coverage:

```sh
python3 -B -m unittest discover -s gateway -p 'test_background_jobs.py'
```

## Owner-scoped supervision fallback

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
```

Every command prints one JSON object. `start` returns the job ID and initial status; `list` returns only that owner's jobs; `status` includes `state`, `active`, `timed_out`, `retry_allowed`, `exit_code`, owner, label, pid/pgid and timeout metadata. `output` reads a bounded tail of persisted output, so a detached client or a fresh invocation can recover recent output without resending the command. It still checks ownership if process inspection is unavailable; readable output does not establish liveness or retry eligibility. Exit status 3 means owner denial, 4 means missing job, and 2 means invalid input.

Cancellation checks the owner and verifies the live supervisor before signalling only that job's process group. It requires the recorded supervisor identity, live lock, and matching process group before each signal. It sends `SIGTERM`, then `SIGKILL` after `--grace` if live workers remain. A job with a recorded terminal state returns `outcome: "already_terminal"` without signalling or restarting. If the workers exit just before the signal, cancellation can return `"not_active"` before the supervisor records the exit; check `status` before retrying. An unavailable supervisor cannot authorize signalling surviving workers.

`--timeout` records a deadline; it does not auto-kill or retry. If any worker remains in the job's process group after the deadline, including descendants whose original command has exited, `state` is `timed_out`, `active` is true, and `retry_allowed` is false. A verified exit or cancellation can make retry eligible; an unknown exit (`lost`) does not. Retry is always an explicit operator decision. The regression tests include reading output from a timed-out descendant and cancelling it without restarting the command.

## Manual TUI checks

1. Attach to fixture session **1**. Record what `Ctrl+B` does in that session (including if it is only a leader). Inspect the native command palette and terminal selector for pane actions; record the displayed key bindings, not assumed defaults. Repeat with active work. Note which actions are absent, disabled, or present but ineffective. Do not change production bindings.
2. Submit the exact printed chat prompt for session **1**. Exit **only the attached client**, not the fixture server or the job. Select session **2** from the probe launcher and submit its printed prompt. Exit the client and press Enter to reattach to **2**; then exit and select **1**. With both workers still progressing, use the native session/child and job controls, if offered, to find each job under its owning session and record its status. Check whether child work is visible from the parent; record whether the view distinguishes active jobs from completed results the parent has not consumed. If interactive terminal work is a separate surface, run the printed fixture commands there separately, not as a duplicate of an active chat job.
3. Look for `442-RECENT-build` and `442-RECENT-sibling` while the jobs are running. Record the source (live view, completed child transcript, or PTY buffer). From a separate local observer, read `build.heartbeat`, `sibling.heartbeat`, and the two `.starts` files in the printed fixture workspace. Use only a control scoped to the exact build job after verifying its owner; never abort a parent. After the action returns, take two sibling heartbeat readings at least one second apart and verify that the second is larger and both start files still have one line. A flat build heartbeat alone does not prove exit; use the read-only fixture witness command below before and after the action. If no scoped control is offered, record `not offered`; use the automated third-job case for a completed-fixture cancellation attempt and its non-restart/sibling receipts.
4. For PTY replay, run the printed `pty-replay` command once in a fresh fixture pane. After `442-PTY-REPLAY` appears, exit only the client and press Enter at the launcher to reattach to the same owner. Select the same pane within 90 seconds and look for the old marker before typing anything. For input, run the printed `pty-input` command in a separate fresh pane. Wait for `442-PTY-INPUT-READY`, then type `fixture-input` followed by Enter exactly once and look for the worker's `442-PTY-INPUT:fixture-input` line, not just echoed input. Record each pane identity and each outcome independently. If pane identity or server support cannot be established, stop that check without sending input or closing the pane as a substitute for cancellation.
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
| Terminal pane, selector, input and replay | Keep selection and input on the intended pane. Do not send input to an unverified pane, or close a pane as a substitute for cancelling a named job. If the connected server does not expose a capability, leave the corresponding action unavailable in any future fallback; do not gate on client version alone or guess a route. This branch adds no UI controls that need hiding. |
| Timeout and retry | A client or tool timeout is not confirmation of process exit. Check the exact owner and job plus independent progress or termination evidence. If still active or unknown, do not retry. If definitively stopped, retry only when still authorized and safe to repeat. When the native shell offers a known millisecond timeout field, the scripted provider requests 2000 ms and looks for a timeout in the tool result for that exact call ID. A timeout-like word elsewhere in history is diagnostic only. The probe reports whether the single fixture worker still holds its lock (`active`), has released it (`stopped`), or could not be checked (`unknown`); that witness does not cover other native processes. `timeout_not_observed` is still a native gap even if worker liveness is known. The probe never retries. The fallback independently checks `timed_out` with `active: true` and `retry_allowed: false`, then verifies worker exit and `retry_allowed: true` after explicit cancellation without issuing a retry. |

## Open verification gaps

- Native 2.6.7 per-job cancellation and unconsumed job state remain unverified/unsupported; the active child abort probe returned HTTP 404 in the baseline. Record the actual 2.6.7 TUI behavior for Ctrl+B, the pane and selector, child controls, and which results stay unconsumed. The automated route inventory has finite probe paths and is not proof that an undiscovered operation does not exist. Native per-job cancellation is not exercised automatically; the automated abort diagnostic targets a bound child session only.
- Record PTY input and replay in the manual fixture. Same-server client reattachment is the only automatic reconnect scenario. The probe persists nothing beyond its disposable server and workspace; it proves nothing about server restart, crash, host reboot, replay retention, or orphan repair. The supervisor CLI persists only local job metadata/output and cannot repair processes that detached into another session or survived a host crash.
- Verify old-server presentation only after confirming the server's capabilities and compatible client controls. Inventory-only mode does not verify TUI presentation or capability enforcement. The fallback adds no UI surface, does not infer approvals or permissions from process observations, and requires an explicit operator invocation; it is not a permission grant or sandbox. It supervises only commands started through its CLI and does not adopt or signal an already-running native server-owned child whose abort route returned 404. Its state directory is private but not encrypted, output is read as a bounded tail, and cancellation covers the job's verified process group only.

Upstream references: [job and PTY API](https://opencode.ai/docs/build/api), [keybindings](https://opencode.ai/docs/cli/keybinds/), [timeout changelog](https://opencode.ai/changelog/v2.3.1).
