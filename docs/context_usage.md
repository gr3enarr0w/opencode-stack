# Context usage diagnostics

`gateway/context_usage.py` is a local-first, read-only CLI and library for
capacity, compaction receipts, token/cost usage, recaps, dispatch budgets and
sampling audits. It never calls a model provider, triggers compaction, enforces
a budget, or edits OpenCode or gateway configuration.

## Commands

```text
python3 -B gateway/context_usage.py status --config <opencode.json> \
    [--receipts <compaction.jsonl>] [--usage <usage.jsonl>] \
    [--agent <name>] [--model provider/model#variant] [--used-tokens N] \
    [--session <id>] [--task <id>] [--limit-usd X] \
    [--next-dispatch-usd X] [--reserve-usd X] \
    [--stop-on-limit] [--stop-on-unknown]

python3 -B gateway/context_usage.py recap \
    [--sprint <handoff.md>] [--summary <summary.md>] \
    [--messages <messages.jsonl>] [--session <id>]

python3 -B gateway/context_usage.py aggregate --usage <usage.jsonl> \
    [--root <id>] [--group-by auto|task|session] \
    [--limit-usd X] [--next-dispatch-usd X] [--reserve-usd X] \
    [--stop-on-limit] [--stop-on-unknown]

python3 -B gateway/context_usage.py audit-sampling --config <opencode.json> \
    --requests <requests.jsonl>
```

All commands print JSON. `status --stop-on-limit` and `aggregate
--stop-on-limit` return exit status `3` when the advisory decision is `stop`.
`audit-sampling` returns `0` only when every sample is verified as a match.

## Semantics

- **Capacity**: `status` resolves the active/default agent, model reference,
  explicit `#variant`, configured agent model override, model limits and latest
  compaction config. Missing limits, missing models, missing usage and missing
  variant bodies are serialized as `null` and listed in `missing`; they are
  never guessed as zero. Unknown capacity is therefore explicit.
- **Compaction**: `latest_compaction` reads redacted summary/compaction request
  receipts and matching responses. It reports the latest request and count; it
  cannot trigger or undo compaction.
- **Usage and cost**: token totals and cost totals stay separate by field.
  `billed_usd` is provider-confirmed billed cost and is never combined with
  gateway-recorded cost (`recorded_cost_usd`), list price (`list_cost_usd`) or
  explicit estimates (`estimated_cost_usd`). A field with some known rows is
  `partial`, never `complete`; an empty or all-null field is `unknown` with a
  `null` total. Invalid non-mapping rows are reported and keep totals from
  being `complete`, including through `status` and its filters.
- **Parent/child aggregation**: `aggregate` groups rows by task or session,
  includes descendants of the selected root, preserves opaque unit references,
  and reports invalid rows, ambiguous parents and cycles; a row naming its own
  group as parent is treated as a root. When both `--task` and `--session` are
  supplied, both filters apply together.
- **Dispatch stop**: decisions are advisory (`advisory: true`,
  `enforced: false`). A known cost total is required in priority order:
  provider-confirmed billed cost, explicit estimate, recorded gateway cost,
  then list cost. Missing costs remain unknown unless `--stop-on-unknown` is
  requested; `--stop-on-unknown` also conservatively stops on a partial cost
  total because some spend is unknown. `overshoot_risk` marks a projected stop;
  work already in flight can still overshoot because the tool does not enforce
  or interrupt dispatch.
- **Recap**: `recap` extracts pending decisions, active work, blockers, next
  moves and objective from supplied sprint/summary text and local messages,
  ignoring fenced code blocks. It performs zero provider calls and reports
  `compaction_performed: false` and `read_only: true`.
- **Sampling audit**: `audit-sampling` compares observed request sampling
  fields with configured agent bodies and model variants. Config-only fields
  such as `allowed_openai_params` are excluded from expected wire fields and
  flagged if they appear on the wire. Unexpected sampling fields, missing
  fields, unsupported variants and model-config gaps make the result a
  mismatch without retaining prompts or tool payloads.

## Native OpenCode controls and evidence

OpenCode itself owns live context display, compaction and variant selection:
its V2 profile declares provider model limits and `variants`, and its CLI/API
exposes session token usage in `step_finish` events and session message
history. The diagnostics module complements those native controls for local
budget/recap inspection and does not replace them.

Automated checks:

```text
python3 -B -m unittest gateway.test_context_usage
python3 -B gateway/opencode/test_context_usage_integration.py --binary /path/to/opencode
./test.sh --changed main
./test.sh --cli
```

The integration fixture uses a disposable HOME/XDG profile and a synthetic
loopback provider. It verifies that missing limits are `null`, supported and
unsupported variants behave correctly, `reasoning_effort` reaches the provider
for the selected variant, a fixture agent/model switch updates active
agent/model, used and remaining capacity (or reports unknown limits), CLI and
API token usage normalize from native shapes, parent/child aggregation can
produce an advisory stop, and recap makes no provider request. For an
agent-level request body, OpenCode 2.6.7 forwards the variant
`reasoning_effort` and implicit output cap but omits a configured agent-body
`temperature`; the audit reports that missing configured field as a mismatch,
while a synthetic request body containing it verifies the exact-match path.
Live provider/TUI checks are separate and are not claimed by this fixture.
