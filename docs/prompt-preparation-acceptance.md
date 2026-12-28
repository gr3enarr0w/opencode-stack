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
```

The parent-run gates remain:

```sh
./test.sh --changed main
./test.sh --cli
```

`gateway/prompt_preparation_cli.py` uses disposable HOME/config/state and a synthetic loopback provider. It runs the configured local executable fixture, or `gateway/prompt_preparation_bridge.py` against a temporary fixture `agent_prompt` package. It never calls a real model, hosted service or production graph. `gateway/opencode/test_question_integration.py` runs an installed OpenCode binary with a synthetic provider. Record the actual binary and service versions used when reporting results; fixture results do not populate the manual acceptance record below.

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
| Normal profile unchanged; disable and verify | `test_prompt_preparation.py` ordinary-profile check; CLI `ordinary-bypass` and `disable-verify`; CLI `pending-reconcile` preserved pending receipt | Disabling removes only the candidate plugin and preserves earlier settings. Ordinary execution completes with no preparation tool, invocation or state change, and recovery never replays work. |

## Disable and verify ordinary execution

Keep the normal profile unchanged. The candidate plugin is opt-in only through an isolated profile that explicitly lists the `gateway/opencode/plugins/prompt-preparation` package and an absolute local executable. Do not edit the tracked ordinary profile or activate a candidate path without approval.

1. Record the current config and earlier settings (permissions, agents, providers, instructions and plugins). Use a disposable or backed-up config when intervening.
2. In the candidate config, remove only the plugin entry whose `package` points to `gateway/opencode/plugins/prompt-preparation` from `plugins`. Leave every other setting unchanged. If activation used `OPENCODE_PROMPT_PREPARATION_EXECUTABLE` or `OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE`, unset those variables. Keep the candidate `stateDir` and receipts for audit; do not delete a pending receipt to force a retry.
3. Verify the restored config still matches the saved non-plugin settings. Start a fresh OpenCode session and confirm `prepare_prompt` is not offered. Run an ordinary direct edit with a real check and confirm it completes normally, the preparation executable is not invoked, and no new preparation state is created. The `disable-verify` CLI fixture exercises these same steps with a saved config.
4. If an interrupted receipt remains, re-enabling the candidate (only with approval) must return `reconcile`; reconcile it explicitly rather than deleting it or replaying the task revision.

## Manual acceptance record (separate from fixtures)

Status: awaiting the separate parent/operator run with the actual graph and OpenCode. Nothing in this fixture change establishes live acceptance.

Use an isolated HOME/config/state and an explicitly selected isolated graph Python environment with the #399 `agent_prompt` package plus `gateway/prompt_preparation_bridge.py`. Do not modify the installed normal profile. Any hosted model or provider use needs separate explicit authorization; do not spend provider credits as part of automatic checks.

Record only redacted versions and outcomes: OpenCode and Python versions, graph package version or commit digest, candidate config/bridge digest, and the counters below. Do not retain raw prompts, conversation content, file contents, private reasoning, secrets or absolute paths in the record.

| Area | Manual check with actual graph and OpenCode | Redacted versions | Redacted outcome/counters |
| --- | --- | --- | --- |
| Preparation | Direct handling, context reuse, one material question and actionable guidance | OpenCode version; Python version; graph version/commit digest; bridge/config digest | `preparation.invocations`, outcome (`draft`/`clarify`/`fallback-original`), `guidance_present`, bypass count; no raw content |
| Interruptions | Cancellation, denied access, interrupted resume/recovery and no replay | Same isolated versions/digests | `interruptions.cancelled`, `interruptions.denied`, `interruptions.reconcile`, `interruptions.replayed` (must be 0); no private reasoning |
| Completion | Real failing check, one scoped correction, one verification, then disable and ordinary execution | Same isolated versions/digests | `completion.failed_checks`, `completion.corrections`, `completion.verifications`, `completion.completed`, `completion.ordinary_after_disable`; no raw content |

Fixture evidence from the automated suite cannot stand in for this table. Record the manual outcomes and the exact binary/service versions only after the parent/operator completes those checks.

## Manual run results — 2026-12-27 (isolated candidate)

Versions/setup: OpenCode 2.6.7; installed main gateway profile Sol; isolated candidate profile; actual #399 graph at `7ab47aa` (`4b398f4` adds test only); candidate config/bridge digest not recorded. No application credit was used. No default activation; follow-up at [opencode-stack #434](https://github.com/gr3enarr0w/opencode-stack/issues/434).

| Area | Manual check | Redacted outcome/counters |
| --- | --- | --- |
| Preparation | Clear text and authorized `choice.txt` context | Correct answers; zero preparation invocations and zero questions; direct bypass behaved as expected. |
| Preparation | Scripted tool trigger through real OpenCode | Structured example and dependency guidance delivered, twice total, after the original missing-boundary rejection was fixed. |
| Preparation | Autonomous Sol explicit-request behavior | Initially skipped the explicit request; after the precedence fix, exactly one `prepare_prompt` call on each of two tasks, correct answers, `draft` without structured guidance both times. |
| Interruptions | Cancellation, interrupted resume and permission denial | CLI fixture-only results: cancellation, interrupted resume and permission denial passed in fixtures (44 plugin and 20 Python checks, including correction). Live manual interruption checks remain unproven. |
| Completion | Correction and ordinary-after-disable execution | CLI fixture-only correction and disable/verify fixtures passed; real manual completion after disable remains unproven. |

Pending/unproven manual checks: live interruption paths, live correction and ordinary execution after disable, and structured guidance for autonomous Sol drafts. Fixture-only CLI results are not manual completion evidence. The original manual checklist, disable/rollback instructions and normal-profile preservation above remain in force; the acceptance criteria remain open until the pending live checks are recorded.
