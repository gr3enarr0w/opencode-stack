# Check a synthetic counterpart manifest locally

The #63 gate checks a bounded JSON manifest, not a repository or benchmark artifact. Prepare the manifest from approved coarse workload bands and already-collected synthetic evidence. Do not put source, prompts, test code, paths, project or reviewer names, hashes, secrets, logs, or free text in it. The gate rejects extra fields; it does not redact or sanitize a manifest for reuse.

```sh
python3 gateway/benchmark_privacy.py < manifest.json
python3 -m unittest discover -s gateway -p test_benchmark_privacy.py
```

The CLI reads at most 8 KiB of UTF-8 JSON plus one byte to detect oversize input. It accepts no file argument. It returns 0 for a passing manifest, 1 for a rejection, and 2 for invalid arguments. Diagnostics use fixed messages that never echo input. The gate does not access source repos, run generated code, write artifacts, export data, train, or contact endpoints. It does not import or call `gateway/eval_repo_tasks.py`; it only borrows the two check groups and outcome vocabulary.

## Version 1 manifest

The root has exactly `schema_version` (integer `1`), `profiles`, and `verification`. Objects at every level have exactly the documented keys; duplicate JSON keys are rejected.

`profiles` contains exactly `workload` and `counterpart`. Both must have the same bands, with exactly these fields:

| Field | Allowed values |
| --- | --- |
| `task_kind` | `debug`, `feature`, `refactor` |
| `files_touched` | `one`, `two_to_five`, `six_or_more` |
| `lines_changed` | `up_to_20`, `21_to_100`, `over_100` |

`verification` contains `distinct_reviewers`, `same_suite_and_variants`, and `same_case_outcomes` (all JSON `true`), plus `runs` (exactly two records). Each record attests to verification independent of the task author (`independent_of_author: true`), performed only on synthetic material (`synthetic_only: true`), using automated checks (`automated: true`) generated without hand-written task tests (`test_origin: "generated_only"`). Do not reuse the existing evaluator's hand-written fixture checks as evidence for this gate. The two independent reviewers must attest that they checked the same suite and variants and observed the same per-case outcomes; case-level data stays out of the manifest.

Each run also attests `completed_without_errors: true` (observed failures must be assertion mismatches, not execution errors). It has `regression_checks` and `acceptance_checks` (integers from 1 to 32), plus a `results` object with exactly the four variants below. Each result contains `outcome`, `regression_pass`, and `acceptance_pass`; pass counts are integers from zero up to the respective totals.

| Result key | Required evidence in each record |
| --- | --- |
| `baseline` | `behavior_failure`: all regression checks pass, and at least one acceptance check fails |
| `reference` | `pass`: all regression and acceptance checks pass |
| `alternative` | `pass`: all regression and acceptance checks pass |
| `defective` | `behavior_failure`: at least one regression or acceptance check fails |

The two admitted records must agree exactly. Missing variants, invalid patches, timeouts, process errors, disagreements, and declarations of instability are not passing evidence. The gate's own CLI regression tests are separate from the automated task evidence and use only synthetic fixtures and seeded markers.

## Limits and remaining research

Acceptance means only that the manifest meets this local schema and evidence policy. The gate cannot authenticate reviewers or attestations, establish generation provenance, confirm the variants differ, or independently catch hidden flakiness, including changes in per-case results that preserve counts. Matching bands do not establish behavioral equivalence or representativeness. Even allowlisted fields and JSON encoding choices can convey information; the gate makes no privacy guarantee and does not approve release or training use.

Remaining work: study leakage and linkage risk from permitted aggregates, measure whether matching bands yield useful counterparts, and design evidence production and independent provenance checks that do not add identifying metadata to manifests. Evaluate stability beyond two runs and measure how well generated suites distinguish correct variants from defective ones before widening scope.
