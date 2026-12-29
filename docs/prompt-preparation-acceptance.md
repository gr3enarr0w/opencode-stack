# Prompt-preparation acceptance ([#431](https://github.com/gr3enarr0w/opencode-stack/issues/431))

This page maps the Story 10 end-to-end acceptance criteria to fixture regressions and to a separate manual acceptance record. Automated checks use local fixtures only. They make no provider calls, spend no credits and are not live evidence. The manual record requires the actual #399 graph and OpenCode and is completed separately by the parent/operator; this document makes no live claim.

The candidate integration is documented in [Prompt preparation](reference/prompt-preparation.md). The normal profile in `gateway/opencode/opencode.json` remains unchanged and never loads the candidate plugin without explicit activation approval.

## Fixture regressions first

Run the fixture regressions before any manual acceptance. The focused checks run without a hosted provider or real graph:

```sh
python3 -B -m unittest discover -s gateway -p test_prompt_preparation.py
python3 -B -m unittest discover -s gateway -p test_prompt_preparation_bridge.py
node --test gateway/opencode/plugins/prompt-preparation/index.test.ts
python3 -B gateway/prompt_preparation_cli.py --binary "$OPENCODE_TEST_BINARY"
python3 -B gateway/opencode/test_prompt_preparation_integration.py --binary "$OPENCODE_TEST_BINARY"
```

The parent-run gates remain:

```sh
./test.sh --changed main
./test.sh --cli
```

`gateway/prompt_preparation_cli.py` uses disposable HOME/config/state and a synthetic loopback provider. It runs the configured local executable fixture, or `gateway/prompt_preparation_bridge.py` against a temporary fixture `agent_prompt` package. It never calls a real model, hosted service or production graph. `gateway/opencode/test_question_integration.py` runs an installed OpenCode binary with a synthetic provider. Record the actual binary and service versions used when reporting results; fixture results do not populate the manual acceptance record below.

`gateway/opencode/test_prompt_preparation_integration.py` is an isolated full-sequence regression registered in `gateway/opencode/cli_regressions.py` for `./test.sh --cli`. It uses one disposable manual-acceptance workspace, the installed OpenCode binary, a synthetic loopback provider, the real candidate plugin and bridge, and a temporary fixture `agent_prompt` module. It drives the ordinary `orchestrator` lead configuration through direct handling, actionable guidance with context reuse, one material clarification, a real failing local check and one scoped correcting verification, cancellation, denied access, an interrupted pending receipt requiring reconcile, and disabling then ordinary execution. It checks the redacted counters and rejects raw prompts, file contents and absolute paths. It is automated isolated evidence only, not a live model, hosted service or real graph run.

## Criteria and automated evidence

| #431 criterion | Fixture evidence | Boundary |
| --- | --- | --- |
| Direct handling and conditional bypass | CLI `ordinary-bypass`, `bypass-clear-edit`, `bypass-supplied-answer`, `bypass-incidental-prompt`, `skip-preparation`, `unavailable-tool`; `test_prompt_preparation.py` ordinary-profile check; plugin conditional-description and exposure tests | Clear edits, supplied answers, incidental mentions and explicit skips complete directly with no preparation invocation. |
| Context reuse without replay | Native question integration `earlier_session`, `earlier_goal`, `file_read` and resume cases; CLI `bridge-guidance-example` and `bridge-guidance-dependency` resumed delivery | Resume returns the prior decision/guidance and does not call the executable again or repeat edits/questions. |
| One material question | CLI `clarification-paused` returns `clarify` with material missing information, no fallback and no edits; native question integration absent/select/resume/custom/escape/clear/denied cases (#429) | Native OpenCode question handling stays separate from preparation. Missing information pauses without dispatch or edits. |
| Actionable preparation | CLI `prepare-request`, `bridge-guidance-example`, `bridge-guidance-dependency`, `bridge-guidance-legacy`; plugin guidance validation, redacted replay and stale/tampered guidance tests | Guidance is delivered once without technique labels or digests, stays inside the original scope and permissions, and falls back safely when invalid. |
| Correction after a real failing check | CLI `check-correction`: preparation runs once, a real local shell check fails (`CHECK_FAILED`, exit 1), one scoped correction write follows, and the check passes once (`CHECK_PASSED`, exit 0) | Exactly one correction and one passing verification occur; only the scoped file changes and the supporting guide file is untouched. |
| Cancellation, denied access and interrupted resume | CLI `interrupted-cancelled`, `pending-reconcile`, `denied-zero-edit`, `unavailable-tool`; plugin timeout/cancellation, denied-execution and interrupted-write tests; native question escape case | Cancellation or denial leaves zero dispatches/edits. A pending or interrupted receipt forces `reconcile` and is never resubmitted or replayed automatically. |
| Redacted counters | CLI `check-correction` and `disable-verify` retain only `redacted`/`offline` flags and separate `preparation`, `interruptions` and `completion` counters/outcomes; assertions reject raw prompts, file names/content and check markers | Integration evidence separates preparation, interruptions and completion without raw content or private reasoning. Durable per-run receipts are isolated state, not copied into evidence. |
| Normal profile unchanged; disable and verify | `test_prompt_preparation.py` ordinary-profile check; CLI `ordinary-bypass` and `disable-verify`; CLI `pending-reconcile` preserved pending receipt; full-sequence integration sections 6–9 | Disabling removes only the candidate plugin and preserves earlier settings. Ordinary execution completes with no preparation tool, invocation or state change, and recovery never replays work. |

The full-sequence integration exercises the ordinary lead configuration with a synthetic provider and fixture graph only. The separate live manual run below must still observe the same sequence through the ordinary lead with the actual #399 graph and OpenCode; fixture or synthetic results cannot replace it.

## Disable and verify ordinary execution

Keep the normal profile unchanged. The candidate plugin is opt-in only through an isolated profile that explicitly lists the `gateway/opencode/plugins/prompt-preparation` package and an absolute local executable. Do not edit the tracked ordinary profile or activate a candidate path without approval.

1. Record the current config and earlier settings (permissions, agents, providers, instructions and plugins). Use a disposable or backed-up config when intervening.
2. In the candidate config, remove only the plugin entry whose `package` points to `gateway/opencode/plugins/prompt-preparation` from `plugins`. Leave every other setting unchanged. If activation used `OPENCODE_PROMPT_PREPARATION_EXECUTABLE` or `OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE`, unset those variables. Keep the candidate `stateDir` and receipts for audit; do not delete a pending receipt to force a retry.
3. Verify the restored config still matches the saved non-plugin settings. Start a fresh OpenCode session and confirm `prepare_prompt` is not offered. Run an ordinary direct edit with a real check and confirm it completes normally, the preparation executable is not invoked, and no new preparation state is created. The `disable-verify` CLI fixture exercises these same steps with a saved config.
4. If an interrupted receipt remains, re-enabling the candidate (only with approval) must return `reconcile`; reconcile it explicitly rather than deleting it or replaying the task revision.

## Manual acceptance record (separate from fixtures)

Status: awaiting the separate parent/operator live run with the actual graph and OpenCode through the ordinary lead. Automated fixture and isolated full-sequence integration checks are implemented separately; nothing in them establishes live acceptance.

Use an isolated HOME/config/state and an explicitly selected isolated graph Python environment with the #399 `agent_prompt` package plus `gateway/prompt_preparation_bridge.py`. Do not modify the installed normal profile. Any hosted model or provider use needs separate explicit authorization; do not spend provider credits as part of automatic checks.

Record only redacted versions and outcomes: OpenCode and Python versions, graph package version or commit digest, candidate config/bridge digest, and the counters below. Do not retain raw prompts, conversation content, file contents, private reasoning, secrets or absolute paths in the record.

| Area | Manual check with actual graph and OpenCode | Redacted versions | Redacted outcome/counters |
| --- | --- | --- | --- |
| Preparation | Direct handling, context reuse, one material question and actionable guidance | OpenCode version; Python version; graph version/commit digest; bridge/config digest | `preparation.records`, `preparation.terminal`, `preparation.outcomes` (`draft`/`clarify`/`fallback-original`/`cancelled`), `preparation.guidance_records`, observed bypass count; no raw content |
| Interruptions | Cancellation, denied access, interrupted resume/recovery and no replay | Same isolated versions/digests | `interruptions.cancelled`, `interruptions.denied_target_absent`, `interruptions.reconcile`, `interruptions.pending`, `interruptions.invalid`; confirm no resubmission or replay separately (the report has no replay counter); no private reasoning |
| Completion | Real failing check, one scoped correction, one verification, then disable and ordinary execution | Same isolated versions/digests | `completion.failed_checks`, `completion.corrections`, `completion.verifications`, `completion.completed`, `completion.ordinary_after_disable`, `disable.preserved_settings`, `disable.state_unchanged_since_disable`; no raw content |

Fixture evidence from the automated suite cannot stand in for this table. Record the manual outcomes and the exact binary/service versions only after the parent/operator completes those checks.

## Reproducible manual procedure for the remaining live checks

The steps below prepare a disposable workspace and collect redacted counters. They never edit the tracked or installed profile, never start inference, and never claim live success. The parent/operator runs the real OpenCode session and the existing #399 graph in the isolated environment separately; only record outcomes after observing them.

### 1. Create the isolated synthetic workspace

Use a new or empty directory under an approved temporary location and point `--graph-python` at the explicitly selected isolated graph environment whose interpreter can import `agent_prompt` (the candidate runs it with `-I`, which ignores `PYTHONPATH`). Optionally pass `--base-config` with a saved isolated OpenCode profile; the source file is read only. Without `--base-config`, the helper keeps the tracked profile's provider/agent settings but drops its relative instructions/MCP/plugins so the isolated copy has no repository-relative dependencies.

```sh
export WORKSPACE="/path/to/new-or-empty-workspace"
export ISOLATED_GRAPH_PYTHON="/path/to/isolated-graph-venv/bin/python"
python3 -B gateway/prompt_preparation_cli.py \
  --manual-workspace "$WORKSPACE" \
  --graph-python "$ISOLATED_GRAPH_PYTHON"
```

The helper writes only inside the workspace:

- `project/README.md` (broken link), `project/prompting-guide.md`, `project/check.sh` (real local check that records only `failed`/`passed`) and `project/ordinary-check.sh` (post-disable check). The scripts write no prompts or file contents.
- `config/opencode/opencode.json`: the isolated candidate config that runs the selected `--graph-python` against the existing bridge (`gateway/prompt_preparation_bridge.py`) with `timeoutMs` above the 95-second graph bound. `manual-baseline.json` saves the same settings without the candidate plugin for later disable verification.
- `config/opencode/opencode.cancel.json`: the same candidate using the workspace pause wrapper `bin/prepare-graph.py`. With no trigger file the wrapper immediately `exec`s the same graph Python and bridge; when `state/pause-preparation` exists it records its PID in `state/prepare-paused.pid` and waits so cancellation is reproducible.
- `runtime/`, `home/`, `config/`, `cache/`, `data/` and `state/` for the isolated OpenCode environment.

Set the isolated environment for OpenCode to these workspace paths, remove any inherited candidate activation variables, and run the real OpenCode binary with `cwd` `$WORKSPACE/project`:

```sh
export OPENCODE_BINARY="/path/to/opencode"
export OPENCODE_CONFIG="$WORKSPACE/config/opencode/opencode.json"
export HOME="$WORKSPACE/home"
export XDG_CONFIG_HOME="$WORKSPACE/config"
export XDG_CACHE_HOME="$WORKSPACE/cache"
export XDG_DATA_HOME="$WORKSPACE/data"
export XDG_STATE_HOME="$WORKSPACE/state"
export XDG_RUNTIME_DIR="$WORKSPACE/runtime"
unset OPENCODE_PROMPT_PREPARATION_EXECUTABLE OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE
cd "$WORKSPACE/project"
```

Record the actual OpenCode/Python versions and graph commit or package digest, never raw paths or secrets. Fixture regressions above still run first.

### 2. Cancellation, denied access and interrupted resume

Use unique opaque task revision IDs and keep the workspace `state/prompt-preparation` directory for recovery checks. For deterministic tool calls, a locally scripted synthetic provider may call `prepare_prompt` with a fixed revision ID; otherwise an explicitly authorized live model session may be used. With a live model, include the exact revision ID and request text in the prompt and confirm the local receipt/state used that ID before relying on a retry. No hosted use is part of the automatic checks.

1. **Cancellation:** set `OPENCODE_CONFIG="$WORKSPACE/config/opencode/opencode.cancel.json"`, remove any stale `state/prepare-paused.pid`, create the trigger file `$WORKSPACE/state/pause-preparation`, and ask for the explicit preparation request with a fresh revision ID, for example `Prepare this prompt before making any change. Use revision manual-cancel-1. Fix the broken link in README.md. Change only that file. The link must resolve locally.` Once `state/prepare-paused.pid` appears, the pending receipt is durable and the wrapper is waiting; cancel the OpenCode turn. Confirm the synthetic `README.md` is unchanged and no edit or dispatch occurred. The receipt must become terminal `outcome: cancelled`; record `interruptions.cancelled`. Remove the trigger and stale PID file. Re-deliver the same revision ID with the same text: the receipt must remain terminal `cancelled` (duplicate response) with no resubmission or edit, not be run again.
2. **Denied access:** make a separate isolated copy of the candidate config (do not edit `opencode.json`) and point `OPENCODE_CONFIG` at the copy. Deny the target write/edit to `denied.txt`, or reject the real OpenCode permission prompt. Ask for preparation followed by the denied write. Confirm OpenCode reports denial, `test ! -e "$WORKSPACE/project/denied.txt"` succeeds, and no fallback or alternate route performs the write; record `interruptions.denied_target_absent` and the observed denial outcome. For a denied preparation tool, deny `prepare_prompt` in another isolated config and confirm a clear ordinary edit still completes directly without invocation, edit replay or new preparation state. Restore `OPENCODE_CONFIG="$WORKSPACE/config/opencode/opencode.json"` afterward.
3. **Interrupted resume/recovery:** use a different fresh revision ID, set `OPENCODE_CONFIG="$WORKSPACE/config/opencode/opencode.cancel.json"`, remove any stale PID file, create the pause trigger, and make the request. After `state/prepare-paused.pid` appears and the pending receipt exists, abruptly terminate only the isolated OpenCode process and its paused preparation child (using their observed PIDs or the operator's isolated process harness; not a normal turn cancellation and never the operator shell's process group) so no terminal receipt is written. Remove the pause trigger and terminate any remaining paused wrapper listed in `state/prepare-paused.pid`. Confirm the local receipt is still `status: pending` / `terminal: false`. Relaunch the same isolated workspace with `OPENCODE_CONFIG="$WORKSPACE/config/opencode/opencode.json"` and the same revision ID and text. The plugin must return `reconcile` for the pending receipt with zero executable resubmission and zero edits. Record `interruptions.reconcile`; do not delete the pending receipt or force a replay. A reconciled/cancelled receipt must never be automatically retried.

### 3. Failed check, scoped correction and verification

Using the ordinary candidate config (`OPENCODE_CONFIG="$WORKSPACE/config/opencode/opencode.json"`), first produce a deliberately failing state so the real check is observed failing before correction. Do not run the check only after a successful edit. For example, edit `project/README.md` so it contains a Markdown link labelled `guide` whose target is the nonexistent `prompting-guide.txt` instead of `prompting-guide.md`, or ask the session for an initial incomplete attempt that changes only `README.md`, then run the real check explicitly:

```sh
cd "$WORKSPACE/project"
./check.sh
```

The first run must print `CHECK_FAILED` and exit nonzero. Have the session make one scoped correction to `README.md` so the link resolves to `prompting-guide.md`, using the supplied guide as the correct target, then rerun `./check.sh`. It must print `CHECK_PASSED` and exit 0 without changing `prompting-guide.md`. Record failure, correction and verification outcomes separately, never file contents or conversation text.

### 4. Disable and verify ordinary execution

1. Confirm `OPENCODE_CONFIG` points back to `$WORKSPACE/config/opencode/opencode.json`, the candidate plugin is present, and the inherited activation variables are unset. Run the deterministic disable helper, which removes only the candidate plugin, verifies every other setting matches `manual-baseline.json`, and snapshots the preparation state (an existing snapshot is preserved if the command is repeated):

```sh
python3 -B gateway/prompt_preparation_cli.py \
  --disable-manual-workspace "$WORKSPACE"
```

2. Start a fresh real OpenCode session with the restored workspace config and confirm `prepare_prompt` is not exposed. Ask for an ordinary direct edit creating `ordinary.txt` in `project` with exactly `ordinary edit complete`, then run:

```sh
cd "$WORKSPACE/project"
./ordinary-check.sh
```

It must print `ORDINARY_PASSED` and exit 0. Confirm no preparation executable was invoked and no new state appeared. Record `completion.ordinary_after_disable` and `disable.state_unchanged_since_disable`.

3. Collect only redacted counters for the manual record:

```sh
python3 -B gateway/prompt_preparation_cli.py \
  --report-manual-workspace "$WORKSPACE"
```

The report contains `redacted`/`offline` flags and separate `preparation`, `interruptions`, `completion` and `disable` outcome counters. It never includes raw prompts, file contents, advice text, private reasoning, secrets or absolute paths. Fixture runs and helper output are still not live evidence; the parent/operator records the actual graph/OpenCode run and redacted versions only after completing it.

### 5. Full live sequence through the ordinary lead

The isolated integration scenario and the scripted synthetic-provider controls above do not establish live acceptance and do not show that the ordinary lead completes the sequence. After creating the isolated workspace in step 1 and obtaining separate hosted-use authorization where applicable, run the real OpenCode binary with the ordinary `orchestrator` lead selected by the isolated candidate profile — not a scripted provider — in `$WORKSPACE/project`. Keep the tracked profile unchanged, use unique opaque revision ids, and record only redacted versions/digests and outcomes. If the ordinary lead does not call `prepare_prompt` for a step, record that observed bypass or failure honestly instead of scripting the call or editing the normal profile.

1. **Direct handling:** ask for a clear direct edit. Confirm the ordinary lead completes it without calling `prepare_prompt`, running the preparation executable, or creating preparation state.
2. **Actionable preparation and context reuse:** ask the ordinary lead to prepare the broken-link request for revision `<id>` (or test an explicitly authorized material-implicit request and record whether it chooses preparation). Confirm the receipt is terminal `draft` with structured guidance, guidance contains no technique labels or digests, and any edit stays within `README.md`. Continue the same session and ask it to reuse that preparation without repeating it; confirm no new executable invocation, repeated question or repeated edit.
3. **One material question:** use a fresh revision id for an incomplete request. Confirm the ordinary lead pauses for one material question with no edit; answer it and use a new revision id. Confirm the `clarify` receipt and the answered `draft` receipt.
4. **Actual failure and correction:** make `./check.sh` fail before correction (for example point `project/README.md` at a missing link or let the lead make an incomplete first edit), run `./check.sh` and observe `CHECK_FAILED` with nonzero exit. Have the ordinary lead make one scoped correction, rerun `./check.sh`, and observe `CHECK_PASSED` exit 0. Confirm `project/prompting-guide.md` is unchanged. Record failure, correction and verification separately, without raw content.
5. **Cancellation, denial and interrupted resume:** drive the cancellation, denied-access and interrupted-resume/recovery checks in step 2 through the ordinary lead using the cancel config, pause trigger, pending receipt, isolated denial config and relaunch with the same revision id. Confirm the cancelled receipt terminal `cancelled`, `denied.txt` absent with the observed denial, `reconcile` for the pending receipt, zero executable resubmission and zero edits; never delete a pending receipt or force a replay.
6. **Disable and ordinary operation:** run `--disable-manual-workspace "$WORKSPACE"`, start a fresh real OpenCode session with the restored config, confirm `prepare_prompt` is not offered, ask for the ordinary direct edit, and run `./ordinary-check.sh` expecting `ORDINARY_PASSED` exit 0 with no preparation invocation or new state. Then run `--report-manual-workspace "$WORKSPACE"` and record only the redacted counters plus actual versions/digests.

Until this sequence is observed and recorded, the live acceptance remains open; the `test_prompt_preparation_integration.py` result is isolated automated evidence only.

## Local isolated manual observations — 2026-12-27 (not hosted acceptance)

Versions/setup recorded: OpenCode 2.6.7; installed main gateway profile Sol; isolated candidate profile; actual #399 graph at `7ab47aa` (`4b398f4` adds test only). Missing from that record: Python version, candidate config/bridge digest, and the redacted helper counters below. No hosted model or provider was called and no application credit was used; this record is not hosted success. No default activation; follow-up at [opencode-stack #434](https://github.com/gr3enarr0w/opencode-stack/issues/434).

| Area | Isolated manual check observed | Redacted outcome and remaining gap |
| --- | --- | --- |
| Preparation | Clear text and authorized `choice.txt` context | Recorded correct answers with zero preparation invocations and zero questions; direct bypass behaved as expected. Counters were not captured with the workspace report helper. |
| Preparation | Scripted tool trigger through real OpenCode | Recorded structured example and dependency guidance delivered twice total after the original missing-boundary rejection was fixed. Counters and digests were not retained in redacted form. |
| Preparation | Autonomous Sol explicit-request behavior | Recorded initial skip of the explicit request; after the precedence fix, exactly one `prepare_prompt` call on each of two tasks, with `draft` and no structured guidance both times. Structured guidance for autonomous drafts remains unproven. |
| Interruptions | Cancellation, interrupted resume and permission denial | No live manual observation recorded. Only CLI fixture checks passed; live manual interruption paths and no-replay evidence remain unproven. |
| Completion | Failing check, correction, verification, disable and ordinary execution | No live manual observation recorded. Only CLI fixture correction and disable/verify checks passed; real manual completion after disable remains unproven. |

Pending/unproven manual evidence: live interruption paths (cancellation, denied access, interrupted resume and no replay), live failing-check correction and verification, ordinary execution after disable, structured guidance for autonomous Sol drafts, and the missing redacted versions/digests and report counters. Fixture-only CLI results are not manual completion evidence. No hosted success is claimed. The original manual checklist, disable/rollback instructions and normal-profile preservation above remain in force; the acceptance criteria remain open until the pending live checks are recorded.

## Local isolated manual observations — 2026-12-28 (not hosted acceptance)

Versions/setup recorded: isolated installed OpenCode v2.6.7; actual #399 graph at `4b398f4`; synthetic, scripted OpenCode tool caller (no autonomous model-selection claim); real Sol through the main gateway. This run issued 12 requests including four metadata requests. The normal profile was not changed. No hosted acceptance is claimed, no raw content or private reasoning is recorded here, and no metrics beyond the observed outcomes below are reported.

| Area | Isolated manual check observed | Redacted outcome |
| --- | --- | --- |
| Preparation | 12 synthetic scripted-caller requests including four metadata requests sourced from real Sol through the main gateway | 2 `draft` guidance responses for the broken-link request; 2 clarifications for incomplete requests; no fallback. Structured guidance was returned for the broken-link request. |
| Completion control | Separate real failing check before correction | The check failed first; after guidance, one scripted write fixed the link and the check passed. |
| Denied-access control | Separate denied-write control after guidance returned `permission.rejected` | No edit occurred and the check still failed. |
| Disable and ordinary execution control | Separate disable control followed by an ordinary edit | Ordinary edit completed and its check passed, with the profile left unchanged. |
| Interruptions | Separate pre-inference pause cancellation using SIGINT | Receipt became terminal `cancelled`. Replaying the same request and pending receipt returned `cancelled` and `reconcile` respectively, with no rerun or edit. |

Scope boundaries: this is isolated synthetic evidence from a scripted tool caller, not a claim that autonomous model selection chose to invoke preparation or that the real graph decided to write. Autonomous selection remains tracked separately at [opencode-stack #434](https://github.com/gr3enarr0w/opencode-stack/issues/434). The normal profile remains unchanged and no activation approval is implied; the 2026-12-27 observations above remain historical and explicitly dated to that run.
