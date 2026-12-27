# Build the skill dataset

See [source pins and license notes](../../gateway/skill_dataset/SOURCES.md) before importing external data.

Export the reviewed public synthetic examples with Python 3.11 or later.

```sh
python3 gateway/skill_dataset.py \
  --input gateway/skill_dataset/reviewed.jsonl \
  --output /tmp/skill-dataset
```

To include the Apache-2.0 SkillRet training records, download the pinned queries, catalog metadata, and relevance judgments, then pass the download directory to the exporter. The importer verifies the SHA-256 checksums and records the upstream revision in each row. SkillRet's labels represent retrieval relevance. The importer maps multiple relevant skills to `complementary` as a training convention. Those labels carry no human-reviewed judgment about joint execution. Keep the published SkillRet evaluation records separate. [SkillRet dataset and license](https://huggingface.co/datasets/ThakiCloud/SKILLRET)

```sh
python3 gateway/skill_sources.py /tmp/skillret-source
python3 gateway/skill_dataset.py \
  --input gateway/skill_dataset/reviewed.jsonl \
  --skillret /tmp/skillret-source \
  --output /tmp/skill-dataset
```

The exporter writes JSONL files for `train`, `validation`, and `held-out`, sorted by record ID, plus class counts per split in `coverage.json`. It rejects cross-split family overlaps and normalized task text similarity of at least 0.9. Normalization folds case and strips punctuation. The exporter and scorer use the higher of the two Python `SequenceMatcher` ratios because reversing the task order can change the score. Moving a task between splits cannot change the result for the same cross-split pair. Review related families and paraphrases manually to catch semantic overlap. The five reviewed records in each evaluation split illustrate the supported classes and are too few for performance estimates.

Each record includes a source, split, task, stage, class, expected skills, rejection reasons, and skill families. With `expected_mode: all`, every listed skill is required. With `expected_mode: any`, any one listed skill is acceptable.

| Class | Label criteria |
| --- | --- |
| `single` | Exactly one required skill |
| `complementary` | Two or more required skills |
| `alternative` | Two or more acceptable skills, any one of which suffices |
| `incompatible` | A valid route and a reason to reject an incompatible skill |
| `no-skill` | No expected skills |

Use public information when authoring synthetic tasks. Assign families and splits before writing examples, and use the same `scenario_id` and split for every stage of a multi-stage task. Ask a reviewer to check expected skills, plausible rejected candidates, alternative routes, and changes between stages. Preserve provenance and license information for imported sources.

Run `python3 -m unittest discover -s gateway -p test_skill_dataset.py` and inspect the coverage report after exporting.

Score predictions offline with one JSON object per line containing `id` and `predicted_skills` (a list of skill IDs). Supply both other exported splits for contamination checks:

```sh
python3 gateway/score_skill_dataset.py --evaluation /tmp/skill-dataset/validation.jsonl \
  --train /tmp/skill-dataset/train.jsonl --other-evaluation /tmp/skill-dataset/held-out.jsonl \
  --predictions /tmp/predictions.jsonl
```

The report includes class coverage, micro precision and recall, exact-set accuracy, abstentions, explicit rejected skill predictions, and changes between ordered stages. For alternatives, one accepted skill satisfies recall; additional acceptable alternatives do not count as false positives. Precision and recall are null when their denominator is zero. Add `rejected_skills` as explicit skill IDs to reviewed records when identifying hard negatives; free-text rejection reasons are not skill IDs. Stage ordering is lexical. Both other split files are required for contamination checks.

## Compare selection on synthetic held-out cases

From the repository root, run the selector against the literal-trigger baseline:

```sh
node gateway/opencode/plugins/local-skill-router/evaluate.mjs --held-out --fixture
```

`--fixture` answers classifier questions from the expected labels for shortlisted skills. It checks shortlisting and selection without measuring Strands classifier quality. Omit `--fixture` to call a running Strands classifier at `http://127.0.0.1:11434/v1/systemone`, or set `OPENCODE_SKILL_CLASSIFIER_URL` to use a different endpoint. Add `--skill-router` to either run for a top-one comparison with a running SkillRouter at `http://127.0.0.1:4417/rank`; that call is live even in fixture mode. Use `--catalog <dir>` with a local fixture catalog and `--held-out --cases <file>` with a JSON array of `{query, required}` labels to exercise compound, hidden, unapproved and no-match cases offline. Hidden and unapproved catalog entries are excluded from the index and rejected as required labels.

Held-out case labels may also include a non-empty `stage` and `scenario_id` (a scenario requires an explicit stage, and a scenario cannot repeat a stage). The report then includes `stage_changes` for adjacent stages of each scenario in lexical stage order, with `expected_changed` plus `selector_changed`, `trigger_baseline_changed`, and, when requested with `--skill-router`, `skill_router_top_one_changed`. Cases without a scenario are unaffected.

These six synthetic, catalog-aligned cases are defined in the evaluator and are separate from the exported dataset's training and evaluation splits. Shortlist recall, selection precision and recall, and exact-set rate all compare against relevance labels. The selection metrics do not measure whether a task succeeded; the separate independent text checks on the same six tasks are recorded in the [skill-selection acceptance record](../skill-selection-acceptance.md).

### Observed live localhost run: 2026-12-21

The Node evaluator ran with `--held-out --skill-router` (no `--fixture`) against local services in an isolated MPS run. It reported the following results on its six inline synthetic cases, with zero Strands classifier failures:

| Strategy | Exact-set matches | Precision | Recall |
| --- | ---: | ---: | ---: |
| Strands selector | 3/6 | 0.75 | 0.50 |
| SkillRouter top-one | 1/6 | 0.50 | 0.50 |
| Literal-trigger baseline | 1/6 | Not recorded | Not recorded |

SkillRouter checkpoints recorded for this run:

| Component | Hugging Face model | Revision | Weights SHA-256 |
| --- | --- | --- | --- |
| Embedding | `pipizhao/SkillRouter-Embedding-0.6B` | `c03c9bcee9fce92ab0262bb6dcf54d174a8ba558` | `cbab45b8a3c786b8c23aedb24fb22aff74d0e9b62a52369a3090c37f26b00360` |
| Reranker | `pipizhao/SkillRouter-Reranker-0.6B` | `78986e1142d12857cfd85b8005e62902cd42d858` | `34064850b1b512168309481a9cebe4ecaf55d0821bf22608f657b40033ed36d7` |

The checkpoint details are run provenance. Both weight pins above were verified for the isolated-listener run; the Node evaluator itself does not verify model loading. These results measure skill selection against relevance labels, not task completion. They describe this run only and do not establish expected performance on other cases or catalogs. This live comparison used the Node evaluator, not the capture tool for offline replay. It did not produce exported-split predictions or capture receipts. The separate hosted text checks and receipt verification are summarized in the [skill-selection acceptance record](../skill-selection-acceptance.md).

### Score independently checked task results

1. Run the comparison and use `detail` to identify the exact `query` and the selected IDs (`chosen`, `previous`, or `ranker`).
2. Outside the evaluator, run each task with exactly those skills, in that order, against a fixed task fixture and executable acceptance check. Use the same starting state and check for each strategy. Record the observed pass or failure and retain the check output. Do not fill in results from relevance labels, classifier answers, or a recommendation alone. Omit cases you have not checked.
3. Write a JSON array with one object per checked query and selection. Each object has `query` (the exact text from `detail`), `selected` (the ordered array of skill IDs, or `[]` for no skills), `success` (a JSON boolean from the check), and `evidence` (a nonempty reference to the saved check output). If two strategies selected the same IDs in the same order for a query, supply one record, not two.
   For independently verified outcomes, `evidence` may instead be a file reference object `{"path": "evidence.json", "sha256": "<64 lowercase hex characters>"}` relative to the task-results file, and pass `--task-protocol <file>`. The referenced JSON binds `query`, the exact ordered `selected` array, the protocol digest as `protocol_sha256`, and a nonempty `checks` list. Each check has a unique `id`, `status` (`passed`, `failed`, `timeout`, or `error`), an integer `exit_code`, boolean `timed_out`, and `error` (`null` or non-empty text). The evaluator derives success from those check records and rejects a declared `success` that disagrees. Missing, malformed, tampered, or differently bound evidence is rejected. This verifies internal consistency and file digests; it does not authenticate the evidence producer.
4. Rerun with the same selection flags and add `--task-results`. For example, to score the fixture selector and trigger baseline without calling either routing service:

```sh
node gateway/opencode/plugins/local-skill-router/evaluate.mjs --held-out --fixture --task-results /tmp/task-results.json
```

Include `--skill-router` on both runs if scoring the live local top-one comparison. This flag does not verify model pins. A duplicate query/selection record, unknown query, or selection that matches no active strategy for that query rejects the file. If selections change between runs, results for the old selections cannot be applied to the new ones.

With a results file, `verified_task_success` reports succeeded, failed, and unknown counts per active strategy. `coverage` is the fraction of cases with a checked result; `success_rate` is the fraction of checked cases that passed, or `null` if none were checked. `paired_verified_task_success` reports observed pairs, both-passed, both-failed, and each strategy's unique passes against the trigger baseline (and SkillRouter top-one when requested), with the observed net pass-rate difference. Missing results are unknown, not failures. A held-out row whose classifier was unavailable includes `selector_available: false`; its empty candidate list is not an observed selection, so results for it are not joined to the selector strategy. Compare rates only alongside coverage and check which cases were measured. Without a file, `verified_task_success` remains `null`. Pinned evidence file references require `--task-protocol <file>` and are rejected without it. `--export <new-directory>` writes `report.json`, the normalized cases, catalog, task results and protocol inputs, verified evidence copies under `evidence/<sha256>.json`, and an `index.json` with SHA-256 pins; an existing directory is rejected. The evaluator checks joins and digests, does not authenticate evidence producers, and does not execute tasks or call any task provider.

### Export and replay a pinned SkillRouter vs Strands evaluation

The offline comparison scores the **exported** held-out split, not the six inline evaluator cases. Capture both strategies using the same task text, stage, catalog, and approval/conflict policy. Use SkillRouter's `/rank` top result (or the empty result), and Strands' ordered final selection through the existing selector and classifier interface. Do not send expected labels to either strategy. Record outputs as they were returned, without dropping rejected IDs, sorting the selection, or deduplicating it. The existing Node evaluator does not produce these captures or pin the services; an oracle or aggregate report is not a live capture.

```sh
python3 gateway/compare_skill_selection.py --manifest /path/to/comparison.json
python3 -m unittest discover -s gateway -p test_compare_skill_selection.py
```

Use a trusted JSON manifest with these version 1 fields. A file reference is `{"path": "relative/to/manifest", "sha256": "<64 lowercase hex characters>"}`; use the SHA-256 of the actual local file. For a multi-file checkpoint, implementation, or catalog, pin the exact archive used to provision it. Pin run configuration too (including selection settings, model loading configuration, and execution environment). A model name, mutable tag, or endpoint URL alone is not a checkpoint pin.

| Manifest field | Contents |
| --- | --- |
| `version` | `1` |
| `inputs.train`, `inputs.validation`, `inputs.held_out` | File references to the three exported JSONL splits. All three are checked for cross-split overlap. |
| `inputs.catalog`, `inputs.policy` | File references to the actual shared catalog and a JSON snapshot of the effective rule set: `eligible_skills` is an array of allowed IDs; `conflicts` lists unordered pairs of IDs that must not be selected together. Exclude hidden and unapproved IDs from the allowlist. |
| `runs.skill_router`, `runs.strands` | Each has `mode: "live"`, `predictions` and `receipt` file references, and an `artifacts` object of file references. SkillRouter requires `implementation`, `config`, `embedding`, and `reranker`; Strands requires `implementation`, `config`, and `classifier`. |
| `inputs.task_results`, `inputs.task_protocol` | Optional file references, supplied together, to observed outcomes and the common task fixture/acceptance protocol. |

Retain a JSON receipt from each capture: `strategy` is `skill_router` or `strands`, `mode` is `live`, `inputs` maps `held_out`, `catalog`, and `policy` to the digests used during capture, `artifacts` maps the strategy's artifact names to their digests, and `predictions` is the digest of the captured JSONL. The CLI checks the receipt against the manifest and the pins against bytes on disk. This establishes consistency with the trusted capture records, not remote model identity, absence of overlap with model pretraining, or proof that a service actually loaded the pinned artifacts.

Prediction lines use the offline scorer's `id` and `predicted_skills` fields, with exactly one line per held-out ID. Use `[]` for an observed abstention and `null` when selection is unavailable (for example, on a classifier error with no selection); do not silently convert errors into abstentions. Optionally record `latency_ms` as observed elapsed time for the whole selection attempt and `prompt_bytes` as total UTF-8 model prompt size over the attempt, before any selected skill is injected into the task agent. Use the same timing boundary and prompt accounting for both strategies; do not substitute request payload size, selected skill body size, or token counts. Omit a value or use `null` when it cannot be observed on that basis. Use zero only when observed.

Task results use a JSON array of `id`, `selected`, `success` (boolean), and `evidence`. Execute the actual held-out task with the exact ordered selection, using the same pinned starting fixture and acceptance check as for the other strategy. A case and ordered selection can have one result shared by both strategies; duplicates or results for uncaptured selections are errors. Do not reuse results from other cases, protocols, or selection orders. The CLI checks joins and pinned evidence as described below; it does not authenticate evidence producers and does not execute tasks.

`evidence` may be a non-empty reference string or a pinned file reference `{"path": "relative/file.json", "sha256": "..."}`. A pinned reference is verified offline: its file bytes must match the digest, and its JSON must have `version: 1`, the matching `case_id` and exact ordered `selected` array, `protocol_sha256` equal to the pinned `task_protocol` digest, and a nonempty `checks` list. Each check has a unique `id`, `status` (`passed`, `failed`, `timeout`, or `error`), an integer `exit_code`, boolean `timed_out`, and `error` (`null` or non-empty text). The evaluator derives success from those check records and rejects a declared `success` that disagrees. `outcome_verification` counts independently verified and reference-only outcomes; this confirms file integrity and internal consistency, not that a trusted process produced the file.

Add `--export <new-directory>` to write a deterministic evidence bundle for the report. It refuses an existing destination and contains `report.json`, a copy of `manifest.json`, pinned copies of `task_results` and `task_protocol` under `inputs/`, verified evidence files under `evidence/<sha256>.json`, and `index.json` with all SHA-256 pins. `--verify-export <directory>` checks the bundle's index, report, input and evidence digests offline. Replaying from the bundle still requires the pinned artifacts named by the manifest; no live service is called.

Read relevance and compatibility on the common subset with two observed selections. Duplicates are scored once for relevance and separately count against compatibility, as do unapproved IDs and declared conflicts. The empty set is compatible. Observations and task outcomes each have their own coverage; paired latency and prompt deltas are Strands minus SkillRouter on cases with both observations, and paired task outcomes count only cases checked for both. Missing data stays unknown, not zero or failure.

The live localhost results above are not inputs to this offline replay. Replaying the exported split requires local pinned artifacts, capture receipts, and predictions from both services. Measuring task completion also requires independently checked task outcomes. The small reviewed split is a regression set, not a performance estimate.
