# Transcript export

Use the installed OpenCode native controls when they satisfy the need, and use the local exporter as a small readable fallback around native export output. This work addresses [#435](https://github.com/gr3enarr0w/opencode-stack/issues/435) and its prerequisite [#438](https://github.com/gr3enarr0w/opencode-stack/issues/438). It does not claim that the native TUI or CLI behavior has been live-verified on the installed binary.

**Current status:** the local exporter and its offline fixture regressions are implemented and exercised by isolated tests. The separate native capability probe targets installed OpenCode **2.6.7** and has not been recorded as live evidence in this change. Do not treat native export, sanitization, child-coverage, formatting or overwrite behavior as verified until the probe is run against the installed binary and its evidence is recorded.

## Native controls to check first

The confirmed native CLI entry point is `opencode session export`; the TUI also exposes transcript copy and export-to-editor controls in the effective profile. Before relying on a local Markdown renderer, record the installed version's behavior for:

- transcript copy in the TUI;
- TUI export to the editor and its keybind;
- CLI JSON export and `--sanitize`;
- output destination flags and interactive overwrite confirmation;
- child-session coverage and whether code fences or tool output are lost in rendered text.

The standalone probe below collects those facts and keeps observed capability gaps in its evidence report. Local Markdown rendering is only justified for details that native output demonstrably loses.

## Local exporter

`gateway/transcript_export.py` reads the JSON/JSONL emitted by `opencode session export` (or already rendered Markdown) and writes readable Markdown or JSON. It preserves fenced code blocks, tool inputs and outputs, and child-session sections. Nested fences use a longer fence delimiter so tool output is not cut off.

```sh
python3 -B gateway/transcript_export.py session-export.json transcript.md --sanitize
python3 -B gateway/transcript_export.py session-export.json --format json --sanitize --output transcript.json
python3 -B gateway/transcript_export.py export session-export.json transcript.md
```

With no destination, or with `-`, the rendered result is printed to standard output. New files are created privately with mode `0600`.

### Sensitive data

`--sanitize` redacts common credential forms in user text, code blocks, tool inputs/outputs and child-session text. It replaces only matching values with `[redacted]`; surrounding prose, code fences and tool output remain in place. Credential-shaped JSON keys such as `apiKey` or `authorization` are redacted for JSON output as well. It is a pattern-based aid, not a guarantee that every possible secret or personal detail is removed: review the exported file before sharing it, and prefer not to export secrets at all.

### Existing destinations

An existing destination is never replaced silently. Without `--force` (or `confirm=True` from Python) the exporter exits with status 3, reports that the destination already exists, and leaves the original bytes and mode unchanged. `--force` is the explicit overwrite confirmation. Writes are private, atomic when replacing, and refuse symbolic links or non-regular destinations.

## Native capability probe

This independent evidence-collection procedure targets an installed OpenCode **2.6.7** binary.

### Prerequisites

- An absolute path to the real installed OpenCode 2.6.7 executable (`--version` must report 2.6.7). Pass it with `--binary` or `OPENCODE_TEST_BINARY`.
- Python 3.12 with the pinned local LiteLLM 1.113.4 fixture environment, as used by the existing [CLI harness](../gateway/opencode/test_cli_ux.py). The harness starts a temporary LiteLLM proxy bound only to `127.0.0.1` and a scripted provider also bound to `127.0.0.1`.
- Disposable filesystem space under the system temporary directory. The check creates a new temporary root containing `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_CACHE_HOME`, `XDG_RUNTIME_DIR`, `TMPDIR` and a project workspace.
- No hosted provider credentials, real accounts, personal memory, external services, or network beyond loopback. The config removes plugins, instructions, MCP entries and the remote schema URL, disables free-model/catalog fetches and automatic updates, and grants only the fixture's `read`, `write`, `edit` and `subagent` tools.

### Run the probe

From the repository checkout using the pinned Python environment:

```sh
python3 -B gateway/opencode/test_transcript_export_integration.py \
  --binary /absolute/path/to/opencode
```

The existing CLI harness also runs this isolated scenario against the same binary after its earlier scenarios, without changing their order or options.

### What the fixture builds

The loopback scripted provider creates one native session containing:

- a user prompt with a fenced code block and an obviously synthetic `sk-proj-FAKE...` credential;
- native `read` tool output from `fixture-input.txt`, including another fenced code block and the fake credential;
- a native `write` tool call creating `exported-note.txt`;
- one native `subagent` child task with unique child prompt and reply markers (the child reply also carries the fake credential);
- a final assistant response with a second fenced code block and the fake credential.

The check verifies that the fixture itself was built (loopback provider stages, written file, session-store markers and a distinct child session) before collecting export evidence. The `TRANSCRIPT_EXPORT_EVIDENCE` line contains only booleans, counts, synthetic marker names and help flag names, not raw transcript text or the fixture credential value. It also records the local exporter's fixture result: preserved code/tool/child markers, credential redaction scope, and blocked overwrite recovery.

### Evidence output

The command prints one `TRANSCRIPT_EXPORT_EVIDENCE {...}` JSON line and a short summary. The report records:

- observed binary version and the help-advertised `opencode session export` flags (including whether `--sanitize`, `--format`, and an output destination flag are advertised);
- fixture completeness: provider stages, database markers and discovered child session count;
- raw CLI export: exit status, output byte count, detected format, JSON validity, code-fence presence, marker presence and occurrence counts, and whether the parent/child session identifiers appear;
- `--sanitize` export even when the flag is absent from help, with the help advertisement recorded; exit status, format and a per-marker comparison of raw versus sanitized occurrences show the actual scope of redaction (user text, code blocks, tool output, child activity and credential occurrences separately);
- output-file destination attempt when the help advertises one, followed by a non-interactive overwrite attempt against an existing `0600` sentinel file in the fixture; the report records whether the file remained unchanged, its mode and whether output mentioned existing/confirmation language;
- Markdown-format export if the CLI help advertises that format, with the same marker and code-fence checks;
- the number of additional provider requests observed during export, to show whether the export path stayed local.

Without `--strict`, collection exits 0 once the fixture and raw export succeed even when the observed capabilities have gaps; the gaps remain in the JSON evidence. Exit is nonzero for a missing/wrong binary, an unavailable `opencode session export` command, failure to construct the fixture, or failure to complete the raw export.

`--strict` is an optional later acceptance gate. It applies expectations after observation: JSON raw export, preserved code fences/tool output/child activity, credential redaction without dropping those details under `--sanitize`, and an unchanged existing file with an existing/confirmation/refusal message. Do not enable it as a release claim until the installed 2.6.7 behavior has been observed and the blocked decision in #438 is resolved.

## Open verification

The local exporter fixtures do not establish native or live behavior. Record these separately with the effective profile and disposable fixtures:

- transcript copy in the real OpenCode 2.6.7 TUI;
- TUI export to the editor and its export binding/keybind;
- clipboard or editor destination behavior and any interactive overwrite confirmation;
- rendered-text completeness and formatting gaps compared with the exported content;
- child-session inclusion or omission beyond the fixture's child prompt/reply markers, especially when the child performs tools or grows longer than the parent context;
- exact sanitization patterns beyond the synthetic credential and whether sanitized exports preserve tool output, code blocks and child activity;
- behavior with the user's effective profile, configured plugins, MCP servers or real credentials (must not be exercised by automatic checks).

The installed version's own `--help` output is the source for command flags during a run; external OpenCode documentation and TUI bindings were not checked by this procedure. Existing general verification guidance is in the [verification matrix](reference/verification.md). Offline regressions are in [gateway/test_transcript_export.py](../gateway/test_transcript_export.py) and the native probe is [test_transcript_export_integration.py](../gateway/opencode/test_transcript_export_integration.py).
