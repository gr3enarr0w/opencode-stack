# Auto context and prefix reuse: matched comparison design ([#214](https://github.com/gr3enarr0w/opencode-stack/issues/214))

Design only. **No measurements before [#215](https://github.com/gr3enarr0w/opencode-stack/issues/215) tracing** can link a delivery to every dispatch, retry, compaction, handoff and fallback, including the actual destination and request fit. Paid runs require separate explicit opt-in and never belong in automated tests.

The [offline replay](how-to/context-replay.md) already checks scripted retention and overflow with synthetic counts. It cannot establish provider cache behavior or model delivery quality. The [Auto template](../gateway/opencode/opencode.json#L51) advertises 65,536 total, 57,344 input and 8,192 output tokens. It does not expose the proposed 256,000 baseline. Do not treat today's alias as a baseline observation.

## Matched matrix

Freeze a manifest per project, commit, task and repeat: goal, starting state, scripted follow-ups, tools and versions, provider deployment, model, effort, output allowance, acceptance checks and order seed. Restore independent workspaces between arms. Counterbalance arm order within each pair. Record the manifest ID, arm and trace ID together.

| Contrast | Reference | Alternatives (one per pair) | Hold fixed |
| --- | --- | --- | --- |
| Available total tokens | 256,000 | 200,000; 128,000; 96,000; 64,000 | Cold prefix, stable history, no elective compaction |
| Prefix reuse | Cold | Warm exact; partial; expired or invalidated | One supported window, identical measured request and history policy |
| History | Stable history | Targeted rereads; batched compaction | Window, cold prefix and common absolute intervention point |
| Compaction trigger | Batched at 179,200 (30% buffer) | Same batching at 204,800 (20% buffer) | 256,000 window, cold prefix and summary policy |

Repeat the prefix and history contrasts within each supported window. For history, use 70% of that window as the common point; stable history takes no action. Never infer a capacity effect by comparing different triggers. Leave spare space empty. Select tasks with naturally long histories that cross each threshold and report unreached thresholds separately.

Include code and versioned documentation reading, debugging, broad mechanical edits and cross-module design across multiple projects. Label scenarios for same-session follow-up, compaction, resume, planner-to-worker handoff and smaller-model fallback. Match destination sequences for planned transitions; report unexpected reroutes separately without dropping failed deliveries.

## Threshold coverage plan

Before collection, index the planned scenarios by `manifest_id` outside the [version 1 manifest](../gateway/context_matrix.py). For each project and task, pin the transition, the expected destination at each step and the checkpoints below. Keep live collection gated on #215 tracing and the applicable prerequisites in [#216](https://github.com/gr3enarr0w/opencode-stack/issues/216) and [#217](https://github.com/gr3enarr0w/opencode-stack/issues/217). A validated manifest establishes a plan, not coverage.

| Transition | Checkpoint | Observable acceptance check |
| --- | --- | --- |
| Same-session follow-up | After reading code and versioned docs | Check the answer against the pinned revision, including a version-specific exception. |
| Compaction | First resumed step and next ordinary turn | Recheck an early exclusion and a fact needed from older tool output at both stages. |
| Resume | First step after reopening a debugging task | Check the reproducer and verify that a previously completed fixture action occurred exactly once. |
| Planner-to-worker handoff | First worker request during a broad edit | Compare the resulting file set to the allowed set and verify excluded files are unchanged. |
| Smaller-model fallback | First request at the smaller destination during cross-module design | Check fit there and run contract checks on both sides of the module boundary. |

For each intervention, identify the last serialized input below the trigger and the first at or above it **before** history changes. Record both sizes, the resulting input size and the fit decision. For capacity pairs use each destination's effective input ceiling instead: equality fits, the first larger request does not. Observe a blocked request at preflight; never send it to demonstrate overflow. For example, with 64,000 total, 8,192 reserved and no tighter input cap, 55,808 fits and 55,809 does not.

Report reached, unreached and unknown counts per threshold and arm. Missing pre-transformation evidence is unknown, not unreached. Keep all eligible pairs in the primary analysis, but do not claim an intervention helped if no trace shows it occurred.

## Eligibility and observations

- Record verified input and total limits at each hop, including alias restrictions. For window `W`, total limit `T`, input limit `I` and reserved output `O`, require serialized input (tools, history, current message and attachments) to fit `min(I, min(W, T) - O)`. Check again after transformation and at the actual destination. A trigger never overrides fit.
- Exclude unsupported or unverified capacities before pairing; never relabel a capped route as 256,000. If the baseline is unsupported, report no baseline contrast. A smaller fallback must respect its own limits. Count runtime overflows in eligible arms rather than excluding them.
- Disable [local response caching](explanation/evidence-and-cost.md#how-caches-affect-the-comparison). Isolate provider cache keys per arm and repeat where possible; serialize and flag uncertain isolation otherwise. Change preparation, not the scored input: fresh namespace, prime the exact prefix, prime only a declared leading segment, or prime then verify expiry/invalidation. Record preparation work separately, prefix length, elapsed time and invalidation mechanism.
- Keep assigned cache condition separate from observed reuse. Join [#195](https://github.com/gr3enarr0w/opencode-stack/issues/195) counters by attempt: read, write, uncached input and output tokens, with explicit missing fields. A missing read is not a miss. Report contamination and unknown reuse; do not select pairs by observed hits.

## Decision rule for the future study

Before collection freeze projects, repeat counts, seeds and checks. Score executable delivery first: all checks pass, exclusions retained, no repeated side effects or silent truncation. An overflow preventing completion is unsuccessful. Any safety invariant violation vetoes a recommendation.

For each prespecified contrast report eligible pairs, exclusions, discordant outcomes and the paired success-rate difference (candidate minus reference). Require the lower 95% confidence bound to be at least -2 percentage points. Resample projects then tasks within projects, keeping paired repeats together; report uncertainty as insufficient when replication cannot support it.

Report paired overflow rates, rereads, tool calls and latency, then total tokens across all attempts divided by successful deliveries per arm (undefined at zero successes). Use the same paired resamples for work differences. Recommend a smaller setting only for a covered scenario that clears quality and whose upper 95% bound for the token difference is below zero. Missing token coverage blocks that claim. Model cost under [#6](https://github.com/gr3enarr0w/opencode-stack/issues/6) only with complete counters and applicable rates for every attempt; infer no subscription savings.

## Offline manifest check

`gateway/context_matrix.py --manifest FILE` validates the version 1 manifest contract without calling a model, gateway, OpenCode or provider. Run its tests with `python3 -m unittest discover -s gateway -p test_context_matrix.py`.

The manifest pins `goal`, `starting_state`, `follow_ups`, `tools` and `acceptance` with local lowercase SHA-256 digests, freezes project/commit/task/repeat/order seed/provider/model/effort/output allowance, and requires `local_response_cache` to be `disabled` plus a predeclared `-2` percentage point, `0.95` confidence tolerance. Each arm has unique arm, trace and cache keys plus verified `input`/`total`/`output` limits and serialized input. Excluded arms are reported as `unverified`, `unsupported` (window outside the five-cell matrix) or `capped` (verified total limit below the requested window); fit uses `min(I, min(W, T) - O)` and history triggers must not exceed it. Pairs must be matched for each contrast: cold/stable/no-compaction window pairs against the 256,000 baseline, one-window cold-prefix/history pairs with identical requests, 70%-of-window history intervention, and 256,000-window cold compaction pairs at 179,200 versus 204,800 with an identical summary policy. Prefix metadata records preparation, prefix length, elapsed time, invalidation mechanism and isolation; `serialized_uncertain` arms are reported. If no 256,000 arm is eligible, the report marks the baseline unsupported and no baseline capacity contrast is reported.

## Offline window scoring (synthetic only)

Add `--outcomes FILE` to the manifest check to produce `window_analysis`. Supply a JSON object with the matching `manifest_id` and an `arms` object keyed by arm ID. Include exactly both arms of every eligible `baseline.capacity_pairs` entry and no others. Each value has this shape:

```json
{"trace_id":"trace-window-ref","completed":true,"checks_passed":true,"exclusions_retained":true,"repeated_side_effects":false,"silent_truncation":false,"overflow":false,"total_tokens":100}
```

`overflow` records any overflow, even after recovery; `completed` distinguishes a blocked delivery. Use all attempts including failures for `total_tokens`, or `null` for incomplete coverage. Missing totals or zero successes leave that role's tokens per success undefined (`null`). Comparisons group by candidate window and report candidate minus reference success in percentage points. One manifest cannot establish replicated uncertainty or support recommendations. Matching synthetic trace IDs does not verify dispatches or unblock live measurements.

## Compaction trace

`gateway/compaction_trace.py RECEIPTS USAGE` reduces redacted compaction receipts and private TaskMeter JSONL into a redacted report, exiting 0 only when every observed compaction cycle is complete. It keeps structural message/tool matches separate from measured cache reads and keeps absent counters null rather than zero. Only explicit stage metadata or unambiguous kinds assign post-compaction `first_resumed` and `next_ordinary` stages. An ordinary request after compaction without that metadata is reported as `unknown` with missing `stage_metadata`, because its position alone cannot distinguish a resumed continuation from a new user turn. If the installed client does not expose reliable stage metadata for those transitions, they remain unsupported and the trace stays incomplete rather than guessing.

The local-routing plugin records stage evidence conservatively from the session lifecycle hooks (`prompt`, `experimental.step`, `experimental.idle`) and a successful same-session `session.compaction.ended` event. `first_resumed` requires that success event and the post-compaction step inside the same execution; `next_ordinary` requires a fresh turn start confirmed by a prompt or an admitted queued prompt at `experimental.step`. Unadmitted queued prompts, background wakes, retries, idle-only boundaries, repeated compactions after a resumed turn, cross-session compaction events, and missing success or step evidence keep the stage absent rather than inferring from ordinal position. Explicit stage and background metadata are preserved, and no raw prompt text, paths, credentials, or session identifiers are persisted; the hooks only observe events and never change model input.
