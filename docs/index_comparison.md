# Native retrieval and disposable-index comparison

This document describes an independent evidence check for the local-index story ([#435](https://github.com/gr3enarr0w/opencode-stack/issues/435); prerequisite context [#446](https://github.com/gr3enarr0w/opencode-stack/issues/446) and [#438](https://github.com/gr3enarr0w/opencode-stack/issues/438)). It records a comparison method only. It does not add a persistent index, activate one, alter provider or tool behavior, or claim that an index is warranted.

The executable fixture index, invariant controls and threshold/decision policy live in [`gateway/index_comparison.py`](../gateway/index_comparison.py), with focused regressions in [`gateway/test_index_comparison.py`](../gateway/test_index_comparison.py). The isolated OpenCode binary probe lives in [`gateway/opencode/test_index_comparison_integration.py`](../gateway/opencode/test_index_comparison_integration.py). Fixture and live evidence are kept distinct as described in the [verification matrix](reference/verification.md).

## Purpose and non-goals

The comparison answers one narrow question: on representative cross-module repository questions, does a disposable local index improve relevant-file recall, retrieval context size, and elapsed retrieval time enough to justify a follow-up against OpenCode's native text search plus local LSP workflow?

The native baseline is text search with symbol navigation through a local language server. The fixture does not assume that an LSP tool is offered. It records the tool schemas actually sent to the synthetic provider, including any symbol/LSP tool. If no local LSP baseline is observed and exercised, the baseline is reported as unverified.

The harness never asserts an unobserved improvement, never writes to a user's memory, never uses real accounts or credentials, and never sends paid inference requests.

## Prerequisites and blockers

Before using the binary mode result for a decision:

- The prerequisite controls from [#446](https://github.com/gr3enarr0w/opencode-stack/issues/446) and [#438](https://github.com/gr3enarr0w/opencode-stack/issues/438) are present in this checkout. This check remains evidence-only and activates nothing; any remaining tracker closure is separate from fixture results.
- Supply the real installed OpenCode executable with `--binary`; the report records its reported version and checks it against `2.6.7`. A different version remains an unverified blocker, not an inferred match.
- Use an authorized installed-profile/TUI session to reproduce the workflow on the target installation. The isolated fixture profile intentionally omits the installed profile's plugins, instructions, MCP servers, memory, and installed local LSP configuration.
- The isolated probe attaches the scoped loopback LSP bridge from [`gateway/lsp.py`](../gateway/lsp.py) with a deterministic local Python language-server fixture and exercises symbol tool calls in each baseline session. Establish and exercise the installed local language server on the target installation separately; fixture LSP evidence does not verify an installed `basedpyright`, `pyright`, or `pylsp` server.
- Use representative repositories and a real tokenizer or provider usage source for a production decision. The fixture's scripted token values are byte-based proxies, not tokenizer measurements.

## Modes

Run the offline fixture checks only:

```sh
python3 -B gateway/opencode/test_index_comparison_integration.py --unit
```

Run the disposable fixture index and invariant controls directly without an OpenCode binary (prints a JSON candidate-only report; it does not claim a native baseline or activate indexing):

```sh
python3 -B gateway/index_comparison.py
```

Run the isolated binary check against an installed OpenCode executable:

```sh
python3 -B gateway/opencode/test_index_comparison_integration.py --binary /path/to/opencode
```

Add `--tui` to exercise a real TUI prompt in a pseudo-terminal fixture. A TUI failure is recorded as a blocker; a passing pty fixture is still not a substitute for reproducing the installed effective profile.

Unit mode runs only the offline checks. Binary mode writes only to a temporary directory and prints a JSON report; it exits nonzero when a session fixture or a candidate-index control fails. Limited or missing evidence is reported in the JSON rather than converted into a false pass.

## Isolation and fixture services

Binary mode uses the existing loopback harness:

- `fixture_proxy.proxy` generates a disposable LiteLLM configuration from the fixture profile and a synthetic loopback token. The committed generator runs with paid routes disabled.
- The synthetic upstream is an in-process loopback HTTP server. It rejects unexpected paths, credentials, and model names and records the request bodies and tool schemas it actually receives.
- Each OpenCode run uses a fresh temporary `HOME` and XDG config/cache/data/state directories, with free-model discovery, model-list fetches, and automatic updates disabled. Project searches use a disposable fixture repository, not the user's home or real repository.
- The fixture repository includes cross-module Python files, decoy documentation and legacy notes, ignore-listed generated/log files, a synthetic fake-credential file, and either a git linked worktree or a separate fixture directory when git is unavailable. The fake credential is clearly synthetic and exists only in the temporary fixture.
- No external account, personal memory, ambient OpenCode session, or real external search service is used.

## Native baseline capture

For each cross-module question, the scripted upstream model inspects the tool schemas offered in the request. It selects an offered text-search tool by name/schema rather than assuming a tool name or parameter set, then issues search calls for the fixture's search terms. It also issues symbol calls through the offered loopback LSP tools (`lsp_status`, `lsp_definition`) so the local LSP half of the baseline is actually exercised. Retrieved paths are parsed from the actual tool-result content in the next provider request.

The report records:

- every observed tool name, description, parameter schema, and parameter-key inventory;
- offered text-search tools, file-discovery/read tools, and offered symbol/LSP tools;
- whether the native text-search baseline was actually established and whether local LSP symbol tools completed with ready/ok results, including tool statuses and session success;
- relevant-file recall, observed tool-result content bytes, native retrieval span from OpenCode tool event timestamps, and total session elapsed time;
- OpenCode step usage and scripted provider request receipts, labelled as fixture data.

If the source session fails, the search tool is absent, the schema cannot be exercised, the local LSP fixture is not offered or does not complete successfully, or the retrieval timing is missing, the corresponding metric is `null` or unverified and the baseline remains unverified.

## Disposable candidate index and invariants

The candidate is an in-process fixture index in `gateway/index_comparison.py`, not persistent product code. It exists only to make the comparison reproducible and must satisfy these controls before a report is considered complete:

- **Ignore-list exclusion:** `.gitignore` rules exclude ignored directories and files, including generated output and logs.
- **Synthetic credential exclusion:** files matching credential-like patterns are omitted from documents, serialized index data, and query results.
- **Invalidation:** refresh compares content hashes rather than trusting modification times. Changed content replaces old terms and deleted files are removed.
- **Worktree separation:** index instances are keyed by resolved worktree root. Two checkouts with the same relative paths keep separate documents and query results; refreshing one does not alter the other.
- **Disposable isolation:** the index stays in memory under the temporary fixture root and is never installed, persisted, or activated.

These controls are checked both by offline unit tests and during binary-mode collection. A failed control aborts the binary fixture rather than producing a comparison.

## Metrics and improvement threshold

Measurements compare the native text-search baseline with candidate queries over the same disposable fixture:

- **Relevant-file recall:** fraction of the question's expected files present in observed native tool output versus candidate retrieved paths. Candidate recall must be at least `1.0` and no lower than baseline recall.
- **Retrieval context use:** actual bytes of native tool-result content versus serialized candidate hit payload bytes. The improvement target is at least a `25%` reduction. Token values in the report use `ceil(bytes / 4)` as an explicitly synthetic proxy and must not be read as tokenizer counts.
- **Elapsed time:** native tool-call span from recorded tool-event timestamps versus candidate cold time (index construction plus query). The improvement target is at least a `20%` reduction. Warm query timings are reported for context but are not substituted for cold time.

All questions must meet all thresholds for the report to mark the threshold `met`. Missing metrics, zero baseline time/size, missing version/tool/LSP evidence, or incomplete sessions produce `unverified`; a measured failure to meet a threshold produces `missed`.

The decision rule is deliberately conservative:

- `unverified_retain_native`: evidence is incomplete, including a missing version match, missing text-search baseline, unverified LSP baseline, failed control/probe, or missing metrics. Retain the native workflow and activate nothing.
- `retain_native_workflow`: the baseline was verified and the candidate missed the stated threshold. Retain the native workflow and activate nothing.
- `warrants_disposable_index_followup`: the target version and baselines were verified and every threshold was met. This only warrants a disposable follow-up experiment; it still activates nothing.

## Evidence limits and open verification

The JSON report records the exercised binary, services, inventory, outcomes, failures or denials, candidate controls, threshold assessment, decision, and unverified cases. It also lists these limits:

- The fixture model, search terms, and tool plan are scripted. They do not measure live model query selection, answer quality, or multi-step investigation behavior.
- The two-question disposable corpus is not representative of user repositories.
- The candidate index is an in-process lexical fixture, not a persistent index; startup, file watching, reindexing, memory, and storage costs are not measured.
- The fixture intentionally omits installed plugins, instructions, MCP servers, memory, and the installed local LSP configuration. The isolated profile must not be reported as the installed effective profile.
- The local LSP baseline uses a deterministic fixture language server attached through the loopback bridge. A real installed `basedpyright`, `pyright`, or `pylsp` server on the target project remains unverified until exercised separately.
- Token counts are synthetic proxies. Live tokenizer/provider usage and elapsed investigation time must be measured separately.

Open verification items remain: reproducing the workflow in the installed OpenCode 2.6.7 TUI with the effective installed profile, exercising the installed local LSP server baseline, measuring real tokenizer/provider context use on representative repositories, and testing an actual disposable-index design including persistence and invalidation costs. Fixture runs in this repository never activate indexing.
