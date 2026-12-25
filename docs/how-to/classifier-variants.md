# Compare classifier variants offline

Use `gateway/eval_classifier_variants.py` to compare **recorded** stock,
retrieval-only, and trained-classifier decisions on the same held-out tasks.
The command reads local recordings, JSON metadata, and artifact bytes. It does
not retrieve skills, train, convert, or run a model, change runtime routing, or
read or write user memory. Disposable fixtures exercise the promotion gate but
do not establish actual gains or deployment readiness.

## Freeze the protocol before collecting results

1. Export reviewed skill records with `gateway/skill_dataset.py` and retain all
   three nonempty split files. Use only the held-out split for this comparison.
   Include no-skill and incompatible cases, and aim to cover all five skill
   classes. Declare skill families consistently, including rejected alternatives
   where applicable. Keep held-out prompts and labels out of training,
   validation, tuning, and examples. Give the result collector the held-out
   prompts without labels. The scorer applies the
   dataset validator's cross-split checks for IDs, scenarios, families, expected
   and rejected skill names, and normalized near-duplicate tasks. These checks
   do not establish that an upstream model, index, or corpus was uncontaminated;
   review and retain the provenance of those inputs separately.
2. Freeze one ordered candidate list per held-out ID using retrieval without
   access to the labels. Do not append missing gold skills or remove bad
   candidates after the fact. Include conflict cases where the frozen list
   contains the full expected set and at least one explicitly rejected skill.
   If the planned corpus does not exercise that condition, report the protocol
   as incomplete rather than editing candidates to make it pass. Retrieval
   misses on other cases remain in the denominator.
3. Freeze separate synthetic routing and memory controls, with at least one case
   per domain. Use reviewed choices for routing and for memory decisions (for
   example, temporary vs. persistent, or duplicate vs. contradiction vs.
   exception). Record decisions without applying memory mutations. Keep the
   control prompts and answer keys separate and do not tune on the controls.
4. Record the stock decision policy, the retrieval-only selection policy (for
   example, a fixed rule over retrieval rank), and the trained classifier's
   artifact and configuration. All three must decide over the same candidates
   in the same order and receive the same control inputs; this is not a
   comparison against stock with a different retriever or full catalog. Use an
   existing artifact only if one is available and approved for the protocol;
   otherwise use synthetic exports for a wiring check, not a model comparison.
5. Predeclare the per-domain p95 latency ratio budget (default `1.0`). Use the
   same hardware, timing boundary, warm-up and repetition policy across
   variants; for repeated measurements apply the same per-case reduction to all
   three. For example, time the decision after candidates are frozen, including
   local serialization/transport when used, and exclude shared retrieval from
   every timing. Record those choices with the exports. Do not treat missing
   timings, timeouts, or incompatible responses as intentional abstentions.

## Small export/load pilot ([issue #12](https://github.com/gr3enarr0w/opencode-stack/issues/12))

Use a pre-existing approved checkpoint; do not download a model or train as
part of preflight. Start with a few unseen skill families, including a
complementary set, a no-skill case and an explicit conflict, plus at least one
synthetic complexity-routing and one synthetic memory-review control. This is
a wiring and regression pilot, not a sample large enough to claim a gain.

1. Have a reviewer independently pin a `runtime.json` profile from the installed
   runtime's version, supported checkpoint/export and training formats, device
   and minimum usable RAM (CPU) or VRAM (GPU). Review the actual license terms
   for the checkpoint, derivative export and intended use. Preserve those terms
   as one local file and pin its SHA-256. An unknown requirement, unreviewed
   license, or unsupported export path blocks promotion; do not guess defaults.
2. Preserve the existing training run's checkpoint and input digests, source
   inventory and format/configuration. The recorded train and validation
   digests must be those of the supplied splits, not those of newly assembled
   substitutes. If the trainer used a transformation, document the pinned
   conversion and input mapping in the provenance record. Exclude private
   feedback and memory from the corpus; individual training is tracked in [#18](https://github.com/gr3enarr0w/opencode-stack/issues/18).
3. Use the installed runtime's documented converter and loader. Save the
   converter and loader commands/configuration, versions, artifact digests,
   observed device/memory, and logs. Configure the runtime to load the exact
   export, verify the selected artifact in its logs, and rule out model fallback.
   With the same timing protocol, collect a separate `loaded.jsonl` from actual
   post-load calls, including routing and memory decisions with mutations
   disabled. The scorer rejects byte-for-byte copies of any variant recording.
   Keep labels out of requests, including control answer keys. If the deployed
   path shares weights, use that same path for the controls rather than a stock
   fallback.

Before collecting real recordings, check the classifier against the local
SystemOne contract, including recognized choices and abstention/low-confidence
handling. Where applicable, use `gateway/compare_local_classifiers.py` on a
loopback endpoint as a separate development smoke check. Its probe and
single-choice fixtures do not validate multi-skill submissions or held-out
quality. Check those separately: round-trip a synthetic multi-skill result, an
empty result, and routing and memory responses through the same adapter and
exporter used for the comparison. Confirm that the adapter preserves IDs,
candidate order, selected sets, recognized control choices, and the timing
boundary. Normalize intentional skill abstention to `[]` and intentional
control abstention to `null`; retain failures outside the scoring export or
omit their result rows so the affected variant is ineligible. Do not coerce
failed requests into valid predictions.

Use UTF-8 JSONL, one object per line. The scorer expects:

| File | Rows |
| --- | --- |
| `train.jsonl`, `validation.jsonl`, `held-out.jsonl` | Reviewed dataset exports, not prediction files |
| `candidates.jsonl` | `{"id":"skill-case","candidates":["skill-a","skill-b"]}` for every held-out ID |
| `controls.jsonl` | `{"id":"route-case","domain":"routing","prompt":"Say hello.","choices":["simple","complex"],"expected_choice":"simple"}`; use `memory` for memory controls. The frozen prompt is required for promotion. |
| Each variant export | Skill rows: `{"id":"skill-case","candidates":["skill-a","skill-b"],"predicted_skills":["skill-a"],"latency_ms":2.5}`. Control rows: `{"id":"route-case","choice":"simple","latency_ms":1.0}` |

Variant rows must contain exactly the shown fields. Each variant must have one
row for every held-out and control ID, without duplicates or extras; file order
is immaterial. Control IDs must be disjoint from dataset IDs. Candidate and
prediction names must be unique, predictions must be drawn from the candidate
list, and timings must be positive and finite. Candidate order is checked
against the frozen export, not just against another variant. This checks the
recordings, not what a runner actually sent to a classifier; capture the
candidate lists from the actual decision input rather than copying them into
results afterward. `score_skill_dataset.py` remains the standalone skill
scorer; its two-field prediction export is not enough for this paired command.

### Evidence files

Both files are JSON objects with exact keys. SHA-256 values are lowercase hex
of the exact file bytes (including line endings). Keep the files unchanged
while scoring. Use the names below as keys, not as paths.

| Object | Required keys and values |
| --- | --- |
| `runtime.json` | `runtime`, `runtime_version`, `device`, `checkpoint_format`, `export_format`, `training_format` (reviewed strings); `min_memory_bytes` (positive integer); `license_sha256` |
| `preflight.json` | `schema` (`1`), `mode` (`"live"`), `profile_sha256` (of `runtime.json`), `provenance`, `files`, `conversion`, `load` |
| `provenance` | `checkpoint_format`, `export_format`, `training_format` (must match the profile); `checkpoint_sha256`; `data_policy` (`"public-or-purpose-built-non-personal-only"`); `source_ref` (reference to the reviewed run/source record); `training_inputs` (object with `train` and `validation` digests from that run) |
| `files` | `evaluation`, `train`, `validation`, `candidates`, `controls`, `stock`, `retrieval_only`, `trained` (digests of CLI inputs); `checkpoint`, `export`, `license`, `loaded` (each an object with `path` and `sha256`). Relative paths are resolved from `preflight.json`. `loaded` uses the same row format as all three variant exports. |
| `conversion` | `checkpoint_sha256`, `export_sha256`, `run_ref` (reference to the converter log/config) |
| `load` | `runtime`, `runtime_version`, `device` (must match the profile); `memory_bytes` (measured usable device memory); `export_sha256`, `loaded_sha256`, `run_ref` (reference to the load and decision capture log/config) |

```sh
python3 gateway/eval_classifier_variants.py \
  --train exports/train.jsonl --validation exports/validation.jsonl \
  --evaluation exports/held-out.jsonl --candidates exports/candidates.jsonl \
  --controls exports/controls.jsonl --stock exports/stock.jsonl \
  --retrieval-only exports/retrieval-only.jsonl --trained exports/trained.jsonl \
  --runtime-profile exports/runtime.json --preflight exports/preflight.json
```

The evidence check is offline: it checks exact bytes, metadata consistency and
recorded decisions, not whether a receipt is truthful. The reviewer must verify
that the referenced logs are from the live run and substantiate the installed
runtime, training inputs, hardware, licensing, and observed load with no
fallback. Do not relabel simulated evidence as live. Attach the reviewed
profile, receipt, logs/configuration, artifact digests and JSON evaluation
report to the PR and link that evidence from [issue #12](https://github.com/gr3enarr0w/opencode-stack/issues/12). Do not attach private
records or redistribute checkpoint bytes against their terms.

The regression suite uses disposable files to simulate these dependencies;
there is no live model, converter, loader or memory service in the fixtures.
A live run still needs an approved checkpoint with provenance, reviewed license
terms, a confirmed local export/load path and hardware, and fresh measurements
from stock Strands, retrieval-only, trained, and post-load runs. Without those
inputs, report the pilot as blocked rather than claiming promotion readiness.

## Interpret the report

- **Skill sets:** For `all`, the selected set must exactly equal the expected
  set. For `any`, following the standalone scorer, any nonempty subset of the
  accepted alternatives is correct, with no extras. An empty set is correct
  for no-skill and an unexpected abstention otherwise. Conflict correctness
  requires an exact set; explicit rejected predictions are also counted
  separately. `candidate_oracle_exact` is the count with a correct set possible
  from the frozen candidates, including no-skill cases.
- **Controls and timing:** A routing or memory control is correct only on an
  exact choice match; abstention counts as incorrect. Latency is reported per
  domain as nearest-rank p95 across cases, including intentional abstentions.
  This is latency, not process memory usage.
- **Eligibility:** Stock is the reference and must be complete. Retrieval-only
  is gated against stock; trained is gated against both complete baselines.
  A newly wrong paired case, a new unexpected abstention, a newly selected
  rejected skill, or a per-domain p95 ratio above the budget makes a variant
  ineligible. Gains on other cases do not cancel a regression. An incomplete
  baseline blocks eligibility downstream. Trained also needs a passing
  preflight: post-load results must preserve the trained selections and control
  choices, answer both domains' controls correctly, and pass the paired checks
  (including latency) against stock, retrieval-only and trained. Running without
  either evidence flag still scores the recordings but blocks promotion.
  Eligibility does not establish a skill quality floor, statistical significance,
  or a gain.
- **Exit status:** `0` means all variants are eligible; `1` prints a report with
  one or more ineligible variants; `2` indicates invalid shared inputs or CLI
  arguments, with no scoring report.

Run the synthetic CLI regression tests with:

```sh
python3 -m unittest discover -s gateway -p 'test_eval_classifier_variants.py'
```
