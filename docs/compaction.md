# Native compaction continuity

OpenCode native auto-compaction is the primary continuity path for a long
session. Durable sprint notes and DCP remain complementary controls: native
compaction summarizes the model-visible conversation, DCP may propose trimming
before that point, and the sprint handoff keeps an independently readable note
under `${XDG_STATE_HOME:-~/.local/state}/opencode/sprint-handoffs/`. None of
these controls proves that a real model will preserve every constraint; keep
important task state in the prompt, a visible handoff, or the sprint note.

## Existing controls and defaults

- **Tracked client template (`gateway/opencode/opencode.json`)** keeps
  `compaction.auto: true`, `compaction.keep.tokens: 12000`, and
  `compaction.buffer: "20%"`. Do not change these defaults without measured
  evidence. Its tracked models use the 65,536-token window with an 8,192-token
  reply reserve.
- **Generated profiles (`gateway/provider_profiles.py` +
  `gateway/context_budget.py`)** use the lowest declared limit across each
  alias's reachable tiers and fallbacks, capped at 256,000 context and 32,000
  output. They set `compaction.auto: true` and a computed buffer: normally 30%,
  raised to at least 40% when an input limit is below 180,000 or the relative
  reply reserve is larger. `context_budget.apply` preserves existing keys such
  as `compaction.keep` and `compaction.prune`.
- **Effective model calculation.** The audit uses
  `effective_input = min(input, context)` (defaulting missing `input` to
  `context`), a percentage trigger of
  `(effective_input * (100 - buffer_percent)) // 100`, and a hard fit ceiling
  of `min(effective_input, context - output)`. The effective trigger is the
  smaller of the buffer trigger and fit ceiling. For 256,000 input/output
  32,000 at 30%, the trigger is 179,200 and the fit ceiling is 224,000. A
  missing context limit has no predicted trigger; it is reported as a gap, not
  guessed.
- **Migration (`gateway/migrate_profile.py`)** reports retained conflicts for
  `compaction.auto`, `compaction.buffer`, and model limits, while preserving
  existing compaction keys such as `keep`, `tail_turns`, and `prune`. A
  retained key is visible data in the merged config; it is not evidence that
  the installed binary enforces it.

## Inspect a config or summary accounting offline

`gateway/compaction.py` never starts OpenCode, LiteLLM, or a provider. Its JSON
output is redacted to fixed fields and configuration values; unknown nested
values are represented by shape only.

```sh
python3 -B gateway/compaction.py audit \
  gateway/opencode/opencode.json

python3 -B gateway/compaction.py migrate \
  --defaults /path/to/generated/opencode.json \
  --existing ~/.config/opencode/opencode.json

python3 -B gateway/compaction.py accounting calls.jsonl

python3 -B gateway/compaction.py continuity evidence.json
```

- `audit` exits `0` when required compaction/model fields are valid, `1` when
  problems are reported (for example a missing context limit, invalid buffer,
  or invalid model limits), and `2` on input errors. `runtime_effect` for
  legacy keys is `not_probed` offline.
- `migrate` performs the same merge preview as migration without writing
  files. An invalid merge or a retained budget conflict sets `ok` to `false`
  and exits `1`. Read `retained_budget`, `legacy_keys`, and
  `migration.conflicts` to distinguish retained values from generated defaults.
- `accounting` accepts a JSON call array, JSONL, or an object with `calls` or
  `upstream`. It reports all summary/compaction calls and their known
  input/output/total tokens, separating used, abandoned (`unused: true` or
  `used: false`), background, background-abandoned, and unknown-reuse calls.
  Missing usage withholds totals rather than inserting zero; conflicting
  `used`/`unused` evidence is incomplete; exit `0` requires complete accounting,
  `1` means incomplete, and `2` is an input error. Scripted fixture token
  counts are not tokenizer measurements and do not establish provider spend.
- `continuity` evaluates task-state continuity evidence. The input JSON is
  `{"checkpoint": {"goal": "...", "constraints": "...", "active_jobs": "...",
  "next_action": "..."}, "observed": {"goal": true, ...}}`, where `observed`
  must come from fields proven visible in the next request, not from a reply
  claim. Exit `0` means every field is present (`action: "continue"`). Exit `1`
  means `action: "recover"` with a ready-to-send recovery prompt built from a
  complete checkpoint, or `action: "stop"` when the checkpoint is missing or
  incomplete. A missing field can never produce `continue`, and recovery
  never invents fields absent from the durable checkpoint. Exit `2` is an input
  error. The recovery prompt intentionally contains the supplied task values.

## Run the isolated continuity probe

The real-binary probe uses a disposable home/config/XDG/project tree and a
scripted loopback SSE provider. It generates the 256K/30% profile through the
production profile generator, runs the installed binary for the standalone
automatic, degraded, raw length-rejection, guarded recovery, and safe-stop
cases, drives isolated pseudo-terminal TUI automatic-threshold and
abandoned-summary cases in disposable profiles, and invokes the real migration
command. It uses no credentials, personal state, network, LiteLLM, or paid
requests, and it does not modify the live profile or tracked defaults.

```sh
python3 -B -m unittest discover -s gateway -p 'test_compaction.py'
python3 -B gateway/opencode/test_compaction_integration.py \
  --binary "$HOME/.local/bin/opencode"

python3 -B -m unittest gateway/test_tooling_changes.py
./test.sh --changed main
./test.sh --cli
```

Useful existing baselines:

```sh
python3 -B -m unittest gateway/test_context_session.py
python3 -B gateway/opencode/test_context_session.py --binary "$HOME/.local/bin/opencode"
```

The probe's report separates:

- **Generated limits and trigger:** the generated profile has 256K/256K/32K
  limits and 30% buffer; its predicted trigger is 179,200 and fit ceiling is
  224,000. The checkpoint reports a scripted 200,000-token usage, between the
  30% trigger and fit ceiling, so observing native compaction distinguishes a
  lower buffered trigger from the unbuffered ceiling.
- **State continuity:** goal, constraint, active-job, and next-action lines
  must survive native compaction in the replayed summary handoff and be
  returned by the final stub response. A missing summary field is reported as
  a failed field, not assumed to survive.
- **TUI automatic threshold crossing:** `tui_automatic_30_percent` runs the
  effective TUI in a pseudo-terminal with `--standalone --prompt` and no
  `--model` override, using the generated `local-gateway/auto` 256K/30%
  profile and disposable state. One TUI process handles the checkpoint, settle,
  and resume inputs; after the scripted 200,000-token checkpoint crosses the
  179,200 trigger, the first step waits for the automatic summary completion
  before the settle input. The case passes only when the checkpoint and final
  result markers are observed in the ANSI-stripped TUI output, a native summary
  is replayed, all four task fields appear in the handoff and final JSON
  recovery, no length rejection occurs, and summary/used call counts and tokens
  agree with complete accounting. `tui_abandoned_summary` closes the TUI after
  the checkpoint turn's automatic summary call completes and before any next
  prompt. It requires all four task fields on the summary request, no resumed
  request, zero used summaries, every summary classified abandoned, positive
  abandoned token totals equal to the summary totals, and complete accounting.
  A passing `tui_abandoned_summary` case therefore records an unreused summary
  call from the effective TUI path, not only an offline fixture.
- **Degraded cases:** a config with the `context` field removed from each
  model's otherwise intact `limit` is audited as `missing_context_limit` with no
  guessed trigger, and must continue without losing the task fields; the case
  check also requires complete accounting. A first resume request rejected with
  a standard `context_length_exceeded` 400 has three explicit probes:
  - **`length_rejection` (raw native):** retains the observed installed
    behavior with no guard. On OpenCode 2.6.7 the 400 occurs with all four
    fields still visible, then all four are absent from the native summary
    request and the HTTP 200 resumed retry. The raw case passes only when that
    loss is faithfully captured and not misreported as recovered.
  - **`guarded_length_recovery` (strict recovered):** persists the four raw
    task fields in an isolated durable checkpoint file before the session,
    inspects the post-rejection resumed request's wire fields, and requires
    recovery when any are missing. It then sends the guard-generated recovery
    prompt, verifies the recovery request actually contains all four lines,
    and verifies the returned answer matches the exact saved task state. Only
    that verified outcome reports `safe_to_continue: true` and
    `action: "recovered"`. The raw lost answer remains recorded as not
    accepted.
  - **`guarded_safe_stop`:** repeats the raw length rejection with no durable
    checkpoint. The guard must choose `stop`, send no recovery or further
    resume turn, and report `safe_stop: true` rather than silently continuing
    with missing goal, constraints, active jobs, or next step.

  The report shows per-call field presence, the roles carrying the original
  checkpoint header, and replayed summary markers by role, without exposing
  request text. A replayed marker proves reuse, not continuity. The report
  does not invent a trigger when the context limit is absent.

  **OpenCode 2.6.7, standalone length-rejection fixture:** The checkpoint is
  the only prompt that supplies the four exact task lines. The settle and
  resume prompts do not reseed them, and ordinary usage is scripted below
  the automatic trigger so the injected 400 exercises overflow recovery.
  All four lines were present on the checkpoint, settle, and rejected resume
  requests. All four were absent on both the subsequent native summary
  request and the HTTP 200 resume retry. The stub builds the summary only
  from fields visible in its request, so this loss occurred before the stub
  generated the handoff, not in summary formatting or reply parsing. OpenCode
  replayed the marker, but the final reply recovered zero fields. The stub
  never supplies hidden task values: guarded recovery works only because the
  retained checkpoint is placed into a real user request, and the strict check
  reads `input_fields` back from the wire evidence. This establishes loss from
  the model-visible recovery path in the reported run, not deletion from
  session storage or the internal reason OpenCode omitted those lines.
- **Migration retention:** a migrated existing config with
  `compaction.tail_turns: 4`, `compaction.prune: false`,
  `compaction.keep.tokens: 12000`, and `compaction.buffer: "20%"` must retain
  those values, still report the 20% versus 30% buffer conflict, and preserve
  the legacy keys in `retained_budget`.
- **Legacy runtime evidence:** the probe runs the combined valid legacy
  settings in the same continuity fixture, then checks whether an invalid
  `tail_turns`/`prune` type is accepted on a runtime request path. Acceptance
  is reported as `not_validated_on_runtime_path`, not as proof that the keys
  have no effect in every possible runtime. Rejection is reported separately.
  OpenCode's replay of a native summary is verified; claiming enforcement of
  legacy `tail_turns`, pruning, or `keep.tokens` beyond observed evidence is
  not.
- **Summary accounting:** every scripted summary call and its fixture usage is
  included, with each generated handoff marker later checked for reuse. Calls
  whose marker never appears in a later request remain in the abandoned total;
  the abandoned TUI case supplies at least one such call from a real native
  summary request, and its token count must be included in the abandoned total.
  Background metadata is reported when present; absence is kept as unknown
  because the loopback request does not expose it. Use these counts to compare
  changes before altering production defaults.

## Guarded continuity boundary and remaining limitations

The guard is a real offline decision and fixture-level recovery mechanism, not
an installed OpenCode plugin or a change to the live profile. It evaluates
wire-visible task fields after a turn and either recovers from a complete
durable checkpoint or stops safely. It does not claim that the provider
invented missing fields.

- OpenCode 2.6.7 can perform its summary and retry inside one `opencode run`
  process, so the harness cannot intercept that internal retry. The raw native
  resumed turn may therefore complete with missing fields; the guard detects
  that loss at the turn boundary, refuses to accept it, and recovers or stops
  before any later continuation. In the safe-stop case no recovery or further
  resume request is sent.
- A complete durable checkpoint is mandatory for recovery. Missing, blank,
  non-string, or partial checkpoint fields force `action: "stop"` with no
  recovery prompt. The checkpoint must be stored accurately by the operator or
  surrounding workflow; this tooling does not repair an incomplete checkpoint.
- The guard does not run automatically in the TUI or in ordinary interactive
  sessions. Use the durable checkpoint/recovery prompt path from your own
  workflow, or use the `continuity` command to check captured evidence before
  resuming. The isolated PTY fixture drives automatic threshold crossing and
  multiple turns in the effective TUI, but guarding inside the TUI, visual
  layout/styling, installed-profile integration, and interactive human input
  remain unverified.
- Offline unit fixtures prove the decision logic and wire-evidence handling;
  the loopback probe proves the installed binary's request sequencing with a
  scripted stub. Neither proves real model comprehension, tokenizer counts,
  billed token usage, fallback routing, provider capacity, or DCP behavior.

## Evidence boundary

When the probe passes, the fixture establishes request sequencing, native
summary replay, state-field retention, retry handling, guarded recovery and
safe stop, migration retention, and summary-call accounting for the exact
binary version printed in the report. Its isolated PTY cases additionally
exercise automatic threshold crossing and an unreused automatic summary in the
effective TUI using disposable state and a loopback provider; they check output
markers rather than visual layout, and the automatic guard still runs only at
the fixture boundary.
It does not establish real model comprehension, tokenizer counts, upstream
billing, live provider capacity, fallback routing, installed-profile behavior,
or DCP policy behavior. The tracked and generated production defaults are left
unchanged by this probe. The existing CLI suite continues to cover its
standalone Mini and TUI sessions; for manual verification of an installed
profile, run the probe command above unchanged (it never touches the live
profile) and record the binary version, `tui_automatic_30_percent`,
`tui_abandoned_summary`, and the `unverified` list in the report. A real live
TUI check, if separately required, should use a disposable `OPENCODE_CONFIG`,
`HOME`, and XDG tree with a loopback provider and must not spend provider
credits or write user state.
