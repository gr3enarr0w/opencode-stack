# Compare classifier variants offline

Use `gateway/eval_classifier_variants.py` to compare **recorded** stock,
retrieval-only, and trained-classifier decisions on the same held-out tasks.
The command reads local JSONL only. It does not retrieve skills, train or run a
model, change runtime routing, or read or write user memory. The included tests
use synthetic data; they do not establish actual gains or deployment readiness.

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

## Compatibility and export checks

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
| `controls.jsonl` | `{"id":"route-case","domain":"routing","choices":["simple","complex"],"expected_choice":"simple"}`; use `memory` for memory controls |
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

```sh
python3 gateway/eval_classifier_variants.py \
  --train exports/train.jsonl --validation exports/validation.jsonl \
  --evaluation exports/held-out.jsonl --candidates exports/candidates.jsonl \
  --controls exports/controls.jsonl --stock exports/stock.jsonl \
  --retrieval-only exports/retrieval-only.jsonl --trained exports/trained.jsonl
```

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
  baseline blocks eligibility downstream. Eligibility is a regression gate,
  not proof of a quality floor, statistical significance, or a gain.
- **Exit status:** `0` means all variants are eligible; `1` prints a report with
  one or more ineligible variants; `2` indicates invalid shared inputs or CLI
  arguments, with no scoring report.

Run the synthetic CLI regression tests with:

```sh
python3 -m unittest discover -s gateway -p 'test_eval_classifier_variants.py'
```
