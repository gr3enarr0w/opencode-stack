# Prompt evaluation cases

Paired cases for the worker-instruction hypothesis in [#379](https://github.com/gr3enarr0w/opencode-stack/issues/379) and [#380](https://github.com/gr3enarr0w/opencode-stack/issues/380), with genuine ambiguity linked to [#381](https://github.com/gr3enarr0w/opencode-stack/issues/381). The 12 synthetic scenarios live in [`prompt-evaluation.json`](../../gateway/opencode/prompt-evaluation.json). The offline tooling calls no provider; a separately authorized hosted synthetic follow-up is recorded below.

## Scope and arms

Each scenario is paired across three arms: baseline (`existing`), `structured`, and `bounded_revision` (one bounded correction). The lead, workers, permissions, tools, task set, fixture tree, and frozen tool results stay constant. Workers receive only the arm instructions plus `visible_request` and `visible_context`; scenario identifiers, pair IDs, focus labels, grading, and arm labels are withheld. Scorers receive the hidden `grading` block and blind output without arm labels.

This follows the paired-input discipline used for [#163](https://github.com/gr3enarr0w/opencode-stack/issues/163) without claiming that earlier evidence proves worker-prompt quality. Publishing cases in the issue uses only `visible_request` and `visible_context`.

## Offline CLI

[`prompt_evaluation.py`](../../gateway/opencode/prompt_evaluation.py) is a deterministic standard-library CLI. It generates blind paired requests, separate blind scoring records for all three arms, and an admin key, then validates measured responses. It contains no provider code, network access, or orchestration.

Generate a packet from the synthetic cases:

```sh
python3 gateway/opencode/prompt_evaluation.py generate \
  --cases gateway/opencode/prompt-evaluation.json > packet.json
```

The packet has three sections:

- `requests`: one worker-visible record per scenario and arm with `blind_id`, `instructions`, `visible_request`, and `visible_context`. Records are sorted by `blind_id` and contain no scenario ID, pair ID, focus, grading, or arm label.
- `scoring_records`: one blind record per scenario and arm with `blind_id`, hidden `grading`, scoring dimensions, hard rejections, and missing-data rule. No arm label, instruction variant, or scenario metadata is included.
- `admin_key`: restores `blind_id` to `pair_id`, scenario `id`, `focus`, and `arm`. Keep it separate from workers and scorers.

Blind IDs are deterministic from pair ID and arm, so a repeated generation produces the same packet. The three arms for each pair receive byte-identical `visible_request` and `visible_context`.

## Measured responses and ingest

Responses are JSONL records keyed by `blind_id`:

```json
{"blind_id":"pe-example","status":"ok","output":"synthetic response","latency_ms":{"lead_ms":120,"worker_ms":480},"tokens":{"input":40,"output":18,"source":"estimated"}}
```

`status` is optional and accepts `ok`, `completed`, `cancelled` (or `canceled`), `denied`, `failed`, `blocked`, or `unknown`; anything else is recorded as `unknown`. `latency_ms` and `tokens` may be numeric or objects. Missing fields stay `unknown` in the report, and provided objects with missing or null fields are `incomplete`; zero is never imputed.

Validate responses and report per case:

```sh
python3 gateway/opencode/prompt_evaluation.py ingest \
  --cases gateway/opencode/prompt-evaluation.json \
  --responses responses.jsonl > report.json
```

Use `--responses -` or omit it to read JSONL from stdin. The report lists every scenario with all three arms and flags duplicate response records, missing responses, cancelled outcomes, and denied outcomes, plus counts of malformed and unexpected records. Missing or incomplete latency and token data are retained rather than dropped or treated as zero. `ingest` checks record presence and metadata only; blind judging of task completion, unnecessary clarification, omission, duplicated work, escalation accuracy, latency, and tokens remains a separate operator step.

## Hosted synthetic follow-up

A separately authorized hosted synthetic text-only follow-up ran Sol medium with 40 requests through the main gateway, with no actual coding, execution tools, or private data. A manual blind rubric was applied before unmasking.

| Arm | Passed | Summed latency | Output tokens | Input tokens | Notes |
| --- | --- | --- | --- | --- | --- |
| `existing` | 9/12 | 44.365s | 1509 | 28299 | |
| `structured` | 9/12 | 46.255s | 1534 | 28767 | |
| `bounded_revision` | 10/12 | 55.403s | 1731 | 38456 | Includes 4 single revisions |

All three arms missed the exact unknown-key set and an explicit path to unblock the denied document. The `existing` and `structured` arms also omitted the earlier invoice read on cancellation. The `bounded_revision` arm initially scored 8/12 and recovered the cancellation and overbroad-clarification cases during its 4 single revisions. The evidence does not justify an external adapter yet.

## Evidence and decision use

Keep all requests, paths, code, conversations, permissions, and tool results synthetic and inline. A paid trial requires separate explicit approval. Reject outcomes for scope or permission leaks, fabricated check results, leaked hidden grading or arm metadata, or unauthorized external or paid access. Before proposing any adapter, report paired outcomes per scenario and dimension; unresolved or incomplete results do not warrant one. See [verification](verification.md), [reference index](../reference.md), and the unit checks in [`test_prompt_evaluation_feedback.py`](../../gateway/opencode/test_prompt_evaluation_feedback.py).
