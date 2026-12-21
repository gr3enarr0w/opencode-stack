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

`--fixture` answers classifier questions from the expected labels for shortlisted skills. It checks shortlisting and selection without measuring Strands classifier quality. Omit `--fixture` to call a running Strands classifier at `http://127.0.0.1:11434/v1/systemone`, or set `OPENCODE_SKILL_CLASSIFIER_URL` to use a different endpoint. Add `--skill-router` to either run for a top-one comparison with a running SkillRouter at `http://127.0.0.1:4417/rank`; that call is live even in fixture mode.

These six synthetic, catalog-aligned cases are defined in the evaluator and are separate from the exported dataset's training and evaluation splits. The report measures skill selection against labels, not held-out task success: no tasks are executed.
