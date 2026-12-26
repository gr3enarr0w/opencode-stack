# Describe workloads and check synthetic counterparts locally

## Extract shared workload bands

`gateway/workload_profile.py` is a separate analyzer for the coordinator's local, offline profiling environment. Give it an 8 KiB or smaller UTF-8 JSON array on stdin containing exactly two distinct, non-overlapping absolute repository root paths with no symlink components. Supply the paths privately; do not put them in command arguments, logs, reports, or benchmark inputs. Use authorized, stable, read-only snapshots on local storage with no nested mounts. Authorization and isolation are operator responsibilities, not checks performed by the analyzer.

```sh
python3 -I -B gateway/workload_profile.py < local-roots.json
python3 -m unittest discover -s gateway -p test_workload_profile.py
```

The analyzer does not invoke project code, Git, build tools, or network clients, and does not write to either root. It skips symlinks, hard-linked files, special files, hidden entries (including `.git`), and common vendor and generated names. It reads at most the first 16 KiB of recognized source and build files to classify signals and check for common generated headers. These exclusions are heuristic for vendor and generated material: approve snapshots without unconventional vendor/generated trees or mounted content before scanning. More than 50,000 visited entries per root, excess traversal depth, or a read error reject the whole run. Exit 0 emits only the description; exit 1 emits a fixed rejection on stderr, and exit 2 indicates invalid arguments.

The description has exactly `schema_version` (integer `1`) and `workload`. `workload` contains the bands below. There are no raw counts, per-root rows, paths, names from input, manifests, or cross-tabulations. A signal needs support from at least three files and 10% of recognized source-file count in **each** root. Missing, rare, and one-sided signals all become `generalized`; multiple shared categories become `mixed` without naming the combination. Size is emitted only when both roots fall in the same band.

| Field | Bands other than `generalized` | Basis |
| --- | --- | --- |
| `size` | `small`, `medium`, `large` | 3-29, 30-299, or 300+ recognized source files |
| `language_mix` | `python`, `javascript`, `typescript`, `go`, `rust`, `java`, `mixed` | File extensions |
| `framework_mix` | `server`, `client`, `mixed` | Common import conventions |
| `module_relationships` | `relative_imports` | Relative import syntax, not a graph |
| `dependency_categories` | `data`, `testing`, `mixed` | Common import conventions, not resolved dependencies |
| `interface_shapes` | `functions`, `types`, `mixed` | Declaration/export patterns, not signatures or schemas |
| `build_pattern` | `build_metadata` | Recognized build filenames, not commands |
| `test_pattern` | `test_sources` | Common test filenames and directories |

The source signals are shallow Python and JavaScript/TypeScript heuristics, not parsers. Even shared bands can identify a project in combination; this is not a population rarity test or release approval. Review the combined description before transferring it to a clean environment with no source mounts, history, or credentials. Task kinds and patch-size bands cannot be inferred from a source snapshot; choose them separately from approved task scope using the existing gate vocabulary below. The extractor output is design input, not a gate manifest or verification evidence.

## Describe each source separately (local only)

Use `--local-only` when designing two synthetic counterparts, one per source, instead of designing from the intersection. The same private stdin input and scanning rules apply. Without the flag, the shared output is unchanged.

```sh
python3 -I -B gateway/workload_profile.py --local-only < local-roots.json
```

This mode returns exactly `schema_version` (integer `1`) and `workloads` (an array of two band objects). The array follows stdin order; position is the only source association. Each object retains the shared table's fields, computed independently for that root, and adds the three local-only fields below. Each object uses only band labels, with no source strings, identifiers, or exact counts. As in shared mode, signal categories need support from at least three files and 10% of recognized source files in that root. Missing or suppressed signals are `generalized`; multiple supported categories are `mixed`.

| Local-only field | Bands other than `generalized` | Basis |
| --- | --- | --- |
| `test_share` | `low`, `medium`, `high` | Recognized test sources as a share of all recognized source files: 10% to under 25%, 25% to under 50%, or at least 50%. Suppressed unless at least three files are recognized as tests using the same conventions as `test_pattern`. |
| `source_size` | `under_8`, `8_to_15`, `16_to_31`, `32_to_63`, and so on | Source-file count, suppressed below three. The first band pools 3-7; subsequent bands start at powers of two. |
| `source_layout` | `root`, `nested`, `mixed` | Counts source files directly in the root versus anywhere below it. Each category needs at least three files and 10% support; `mixed` means both qualify. A single category does not imply the other is absent. |

The bands reuse the same read-only scan and exclusions. Build metadata does not count toward them, and local mode does not open any additional files. Use each description to design its corresponding synthetic counterpart, not as a manifest or as verification evidence.

Keep the ordered pair in the approved offline environment. Unlike the intersection, separate descriptions reveal one-sided traits and differences; those can fingerprint a source or be linked to it by anyone who knows the input order. Thresholds and fixed labels reduce detail but do not guarantee anonymity. The flag does not enforce isolation or prevent copying. Do not put the output in shared logs, reports, benchmark inputs, or training data.

## Reject an unsafe outbound description before generation

`gateway/benchmark_outbound.py` is the outbound sanitizer for the [#211](https://github.com/gr3enarr0w/opencode-stack/issues/211) generation slice. Pass one coarse band object on stdin: either the shared `workload` object from `workload_profile.py` or one local-only `workloads` entry. Do not pass the surrounding `schema_version` envelope or source content. Supply the description privately and keep it out of logs and reports.

```sh
python3 -B gateway/benchmark_outbound.py < outbound-description.json
python3 -B -m unittest discover -s gateway -p test_benchmark_outbound.py
```

The sanitizer reads at most 8 KiB of UTF-8 JSON plus one byte to detect oversize input. It accepts no file argument, accesses no network or source tree, and writes nothing. It exits 0 with a fixed acceptance message, 1 with a fixed rejection message, and 2 for invalid arguments. Duplicate JSON keys and non-finite numbers are rejected, and diagnostics never echo input.

Every field and value must match the fixed band vocabularies above, including `source_size` power-of-two bands. Extra fields, missing fields, seeded identifiers, free text, paths, and source names are rejected as invalid fields or bands. Before schema checks, keys and string values are also screened for common credential patterns such as authorization headers, private-key markers, URL user info, JWT shapes, key assignments, and token prefixes; a match returns `credential detected`. This fixed pattern screen is a gate, not a complete secret detector, and acceptance does not establish isolation or authorize generation. The sanitizer is separate from the [#63](https://github.com/gr3enarr0w/opencode-stack/issues/63) manifest gate below and writes no generation inputs.

## Record provenance for an upstream RPG-Encoder graph locally

Issue [#211](https://github.com/gr3enarr0w/opencode-stack/issues/211) requires reusing Microsoft's upstream RPG-Encoder and ZeroRepo. **Upstream execution is pending.** `gateway/benchmark_graph.py` is only a small local adapter that records provenance for already-produced, opaque upstream RPG-Encoder graph bytes. It does not run or import RPG-Encoder or ZeroRepo, does not encode sources, does not parse the graph or assume any undocumented upstream schema, and produces no outbound payload.

Pass one UTF-8 JSON object on stdin with exactly `graph`, `output`, `source`, `revision`, `graph_sha256`, and `translation`. `graph` is the local path to the upstream-produced graph bytes and `output` is an existing local analysis directory; both must be absolute without `.` or `..` components and without symlink components. Supply both paths privately and keep them out of command arguments, logs, and reports.

```sh
python3 -B gateway/benchmark_graph.py < provenance-request.json
python3 -B -m unittest discover -s gateway -p test_benchmark_graph.py
```

`source` must be the pinned repository `https://github.com/microsoft/RPG-ZeroRepo`, and `revision` a lowercase 40- or 64-hex immutable commit digest. `graph_sha256` must be the lowercase SHA-256 digest of the graph bytes; a mismatch is rejected as `graph digest mismatch`. The graph file is read through no-follow handles, must be a regular non-empty single-link file up to 16 MiB, and is never decoded, executed, parsed, copied into the provenance record, or modified.

`translation` is the explicit ZeroRepo translation ledger. It has exactly `applied` (boolean), `transformed_fields` (entries with exactly `field` and `transformation`), and `dropped_edges` (entries with exactly `relationship` and `reason`). Each value is a non-empty, trimmed, bounded single-line string, entries must be unique and at most 1,024 per list, and `applied` must be `true` exactly when at least one field or edge is listed. Missing, duplicated, incomplete, or inconsistent entries are rejected as `incomplete evidence`; an empty graph is also rejected as `incomplete evidence`.

Existing credential screening from `gateway/benchmark_outbound.py` is applied to the recorded source and ledger strings; a match is rejected as `credential detected`. The outbound sanitizer remains unchanged and required before any generation. This adapter emits no outbound payload and writes no generation inputs.

On success it atomically writes `graph-provenance.json` in the output directory, recording only the pinned upstream source revision, graph digest and byte count, `upstream_execution: "pending"`, `outbound_payload: false`, and the translation ledger. It does not store raw graph contents or paths. An existing destination that is a symlink, directory, hard-linked file, or the graph input itself is rejected; leftover temporary files are not overwritten or removed. The CLI reads at most 64 KiB, rejects duplicate JSON keys and non-finite numbers, echoes no input paths or values, exits 0 with `saved: upstream graph provenance`, 1 with a fixed rejection, and 2 for invalid arguments.

Acceptance means only that the adapter recorded the supplied provenance and ledger shape locally. It does not prove that upstream RPG-Encoder or ZeroRepo ran, authenticate the source revision, verify the translation ledger, or establish source isolation. Keep the graph and provenance in the approved local environment and inspect outbound payloads independently. Upstream execution and live fidelity evidence remain pending.

## Compare a rebuilt synthetic counterpart locally

`gateway/benchmark_counterpart.py` is the local structural checker for the [#211](https://github.com/gr3enarr0w/opencode-stack/issues/211) counterpart slice. It compares one rebuilt synthetic Python repository on local storage against recorded expectations in a JSON object on stdin with exactly `root` (an absolute repository path with no symlink components) and `expectations`. Supply the path privately and keep it out of command arguments, logs, and reports.

`expectations` has exactly four fields, all recorded locally from the intended synthetic structure:

| Field | Contents |
| --- | --- |
| `build` | Relative paths of expected build metadata files (`pyproject.toml`, `package.json`, `makefile`, `cargo.toml`, `go.mod`, `pom.xml`, `build.gradle`, or `build.gradle.kts`). A counterpart produces a build mismatch if those files differ or a Python source does not compile. |
| `module_edges` | Sorted pairs of relative source files. The checker statically resolves repository-local imports, including relative package imports, without executing them. |
| `interfaces` | Top-level public functions and classes with parameter names, default counts, and public class methods. Private names are excluded. Any missing, extra, or changed public signature returns an interface mismatch. |
| `behavior` | Up to 64 local probes with `module`, `function`, `args`, and expected `result` JSON. Probes run in an isolated subprocess against restricted pure-Python builtins with a five-second timeout; imports and file access fail as a behavior mismatch. |

```sh
python3 -B gateway/benchmark_counterpart.py < comparison.json
python3 -B -m unittest discover -s gateway -p test_benchmark_counterpart.py
```

The request is at most 64 KiB of UTF-8 JSON. The checker reads the counterpart read-only through no-follow directory handles, skips hidden, vendor, generated, symlinked, and hard-linked entries, accesses no network, runs no build tool, and writes nothing. It exits 0 with a fixed acceptance message, 1 with a fixed rejection message, and 2 for invalid arguments. Duplicate JSON keys and non-finite numbers are rejected, and diagnostics never echo input paths, markers, or parser text. Acceptance means only that the observed structure matches the supplied expectations; it does not authenticate the expectations, prove rebuild provenance, or establish source isolation.

## Check a synthetic counterpart manifest locally

The [#63](https://github.com/gr3enarr0w/opencode-stack/issues/63) manifest gate checks a bounded JSON manifest, not a repository or benchmark artifact. Prepare the manifest from approved coarse workload bands and already-collected synthetic evidence. Do not put source, prompts, test code, paths, project or reviewer names, hashes, secrets, logs, or free text in it. The gate rejects extra fields; it does not redact or sanitize a manifest for reuse.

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
