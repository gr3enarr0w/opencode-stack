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
  explicit `#variant` (falling back to an agent-level `variant`), configured
  agent model override, model limits and latest compaction config. Missing
  limits, missing models, missing usage and missing variant bodies are
  serialized as `null` and listed in `missing`; they are never guessed as
  zero. Unknown capacity is therefore explicit. `effective_sampling` reports
  only configured agent-body and supported variant sampling fields (so an
  omitted configured temperature is visible as expected), never invented
  provider defaults.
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
  fields with configured agent bodies and model variants; a request-level
  variant or explicit `model_ref#variant` takes precedence over an agent-level
  variant. Config-only fields
  such as `allowed_openai_params` are excluded from expected wire fields and
  flagged if they appear on the wire. Unexpected sampling fields, missing
  fields, unsupported variants and model-config gaps make the result a
  mismatch without retaining prompts or tool payloads. Each request also
  reports `effective_sampling` (the expected configured wire fields) and
  `omitted_fields` (configured fields absent from the body, such as an omitted
  temperature), so explicit omissions stay visible.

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
agent/model, used and remaining capacity (or reports unknown limits) both
through the library and the `status` CLI, CLI and API token usage normalize
from native shapes, redacted compaction receipts expose the latest summary
request and matching response, parent/child aggregation can produce an
advisory stop, a disposable PTY command-palette probe inspects only output drawn after
`Ctrl+P`/`Ctrl+K`, requires a visible palette search prompt and reports only visible
budget/cost controls (otherwise `not_observed`, not `unsupported`, for blank,
slow, empty-search or unrelated output). The palette evidence also records
whether the palette was observed, whether a query was seen, whether the search
had no match and the actual drawn result rows, without inventing native
spending controls; and recap makes no provider
request and leaves compaction receipts unchanged. For an agent-level request body, OpenCode 2.6.7 forwards
the variant `reasoning_effort` and implicit output cap but omits a configured
agent-body `temperature`; the audit reports that missing configured field as a
mismatch, while a synthetic request body containing it verifies the exact-match
path. Live provider/TUI checks are separate and are not claimed by this fixture.

## Manual interactive and effective-profile check

The automated fixture does not drive the interactive TUI or the installed
effective profile. Before relying on a TUI release, run this disposable check
against the installed binary (for example OpenCode 2.6.7) and record the exact
binary version and observations. Never point these variables at the live home
or config directory, and never use real provider credentials.

1. Create a disposable profile and environment:

   ```sh
   BIN="${OPENCODE_TEST_BINARY:-$HOME/.local/bin/opencode}"
   ROOT="$(mktemp -d "${TMPDIR:-/tmp}/opencode-context-manual.XXXXXX")"
   mkdir -p "$ROOT/home" "$ROOT/config/opencode" "$ROOT/data" \
     "$ROOT/cache" "$ROOT/state" "$ROOT/project"
   export HOME="$ROOT/home" \
     XDG_CONFIG_HOME="$ROOT/config" XDG_DATA_HOME="$ROOT/data" \
     XDG_CACHE_HOME="$ROOT/cache" XDG_STATE_HOME="$ROOT/state"
   export OPENCODE_CONFIG="$ROOT/config/opencode/opencode.json"
   export OPENCODE_DISABLE_FREE_MODELS=1 \
     OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1
   "$BIN" --version
   ```

2. Put an effective profile into `$OPENCODE_CONFIG` (a generated/migrated
   profile or the fixture shape from
   `gateway/opencode/test_context_usage_integration.py`). Replace only the
   provider `settings.baseURL` with a disposable loopback stub that records
   `/v1/chat/completions` bodies and returns SSE with synthetic usage; keep the
   configured compaction settings, model limits, variants and agents. Use a
   fixture-only key.

3. Start the loopback stub, then run `"$BIN" --standalone` from
   `$ROOT/project`. Inspect and record: the native usage/context display, the
   provider model metadata, the active agent and model labels, and the command
   palette/slash-command entries. Open the palette with the installed binding
   (probe `Ctrl+P`, leader+`P`, then `Ctrl+K`; record which opens it rather
   than assuming a label). Note whether compact/summarize and any recap action
   exist, are disabled, or are absent. Do not trigger native compaction unless
   the session is disposable and the stub is active.

4. Exercise a fixture model/agent switch in the TUI (for example to the
   fixture `general` agent or a model with no limits metadata) and send one
   short prompt. Record the active agent, routed model, and updated context
   used/remaining. Then cross-check the same numbers with:

   ```sh
   python3 -B gateway/context_usage.py status \
     --config "$OPENCODE_CONFIG" --agent general --used-tokens <N> \
     --session <session-id> --limit-usd <USD>
   ```

   Add `--receipts "$XDG_STATE_HOME/opencode/routing/compaction.jsonl"` once
   that disposable session has written receipts, and `--usage <jsonl>` only
   when a local usage ledger exists. Confirm `capacity.active_agent`,
   `model_ref`, `used_tokens`, `remaining_tokens`, and
   `compaction.latest`/`task_budget`. For a model with
   absent metadata, confirm limits/remaining stay `null` and `missing` names
   the absent field; a displayed zero or guessed capacity is a gap.

5. If the disposable TUI offers a native compaction control, invoke it once
   and inspect the redacted receipt; otherwise record the control as absent.
   Re-run `status` with `--receipts` and `--session`: `compaction.observed`,
   `summary_request_count`, and the latest request/response stage, status and
   latency should reflect the latest summary receipt without exposing raw
   session or prompt data.

6. Run a requested recap locally and compare provider/stub request counts and
   compaction receipts before and after:

   ```sh
   python3 -B gateway/context_usage.py recap \
     --sprint "$ROOT/handoff.md" --summary "$ROOT/summary.md" \
     --messages "$ROOT/messages.jsonl" --session <session-id>
   ```

   Confirm `pending_decisions` and `active_work` are named,
   `provider_calls` is `0`, `compaction_performed` is `false`, no new stub
   request occurs and the receipts file is unchanged. If the installed TUI
   exposes a native recap action, record what it does; a native action that
   sends a provider request is not the same as this local recap.

7. Capture one stub request body for a selected variant and audit it:

   ```sh
   python3 -B gateway/context_usage.py audit-sampling \
     --config "$OPENCODE_CONFIG" --requests "$ROOT/requests.jsonl"
   ```

   `requests.jsonl` can contain only the agent, model reference and sampling
   fields from the stub capture; do not copy prompts or tool payloads. Exit
   `0` means every sample matched configured agent bodies/variants.
   Record which settings reached the provider (`reasoning_effort`, `thinking`,
   output cap), whether config-only `allowed_openai_params` stayed off the
   wire, and any configured agent-body field omitted by the installed binary
   (OpenCode 2.6.7 omits agent-body `temperature` in the fixture above).

Record the binary/version, profile source, observed TUI controls, model-switch
capacity, latest compaction, recap behavior, sampling fields and remaining
gaps. Absent native controls are recorded as gaps, not replaced by assumed
labels or new behavior.
