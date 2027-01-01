# Transcript export

Treat native Markdown exports as sensitive. On OpenCode 2.7.0 and the 2.6.7 bundled CLI, a disposable TUI session saved the synthetic credential in the transcript. The saved file included the parent code, tool output and child brief. It omitted the child reply, child code and child read output. Review and redact before sharing. The [local exporter](../gateway/transcript_export.py) has separate redaction and overwrite checks.

The automated check opens the isolated session, submits `/export` and uses Enter only after the file-save control appears. It inspects newly created files inside the disposable project. The real clipboard, interactive editor and personal profile remain unverified. This contributes evidence for #435 and #438.

## Native controls to check first

The confirmed native CLI entry point is `opencode session export`; the TUI also exposes transcript copy and export-to-editor controls in the effective profile. Before relying on a local Markdown renderer, record the installed version's behavior for:

- transcript copy in the TUI;
- TUI export to the editor and its keybind;
- CLI JSON export and `--sanitize`;
- output destination flags and interactive overwrite confirmation;
- child-session coverage and whether code fences or tool output are lost in rendered text.

The standalone probe below collects the CLI facts and keeps observed capability gaps in its evidence report. Local Markdown rendering is only justified for details that native output demonstrably loses. Use the native control that the recorded check shows suffices: native copy/editor output when it keeps code fences, tool output and child activity; native JSON when a machine-readable transcript is needed; `--sanitize` only within the observed redaction scope; otherwise the local Markdown renderer. The local renderer does not replace the TUI checks.

## Local exporter

`gateway/transcript_export.py` reads the JSON/JSONL emitted by `opencode session export` (or already rendered Markdown) and writes readable Markdown or JSON. It preserves fenced code blocks, tool inputs and outputs, child-session sections, and recursively nested child sessions. Structured nested parts are rendered as Markdown rather than JSON-escaped. Nested fences use a longer fence delimiter so tool output is not cut off. Pass `-` as the input to sanitize a native export without writing the raw copy to disk.

The stack entry point exposes the same local exporter as
`python3 -B /path/to/opencode-stack/gateway/opencode/opencode_stack.py protected-export session-export.json transcript.md`. Use
`python3 -B /path/to/opencode-stack/gateway/opencode/opencode_stack.py protected-export --help` for options, including `--editor` and
explicit child binding. This command reads supplied local exports; it does not
automatically collect the current TUI session or modify native `/export`.

```sh
python3 -B gateway/transcript_export.py session-export.json transcript.md
python3 -B gateway/transcript_export.py session-export.json --format json --sanitize --output transcript.json
opencode session export "$session_id" | python3 -B gateway/transcript_export.py - --format json --output transcript.json
python3 -B gateway/transcript_export.py export session-export.json transcript.md --unsafe-raw
python3 -B gateway/transcript_export.py session-export.json --editor
```

With no destination, or with `-`, the rendered result is printed to standard output. New files are created privately with mode `0600`.

`--editor` (or `export_to_editor(...)` from Python) writes the sanitized export to a private local file and launches `$EDITOR`/`$VISUAL` directly with that path. It does not use or invoke the system clipboard. Existing destinations still require `--force`/`--confirm`, and the editor is not launched if the destination is refused.

`--session-id` selects a root in a local SQLite session store. It is rejected for JSON, Markdown, stdin and in-memory inputs so a requested session cannot be silently ignored.

When binding an explicit child, both the parent and child must contain renderable message content as well as matching session IDs; placeholder-only and native lifecycle-only parts are refused. An incomplete source is refused before writing or opening an editor; retry with a complete native JSON export or session store. If no complete child source is available, export the parent alone and treat child coverage as unverified. This check cannot prove that a nonempty source contains every message.

### Sensitive data

The local CLI sanitizes by default. `--unsafe-raw` opts out and is mutually exclusive with `--sanitize`. Sanitization replaces matching values with `[redacted]` in user text, code blocks, tool input and output, and child-session text while preserving surrounding content. This includes `OPENCODE_GATEWAY_KEY` and `OPENCODE_ORCHESTRATOR_KEY` assignments and structured fields, even when the value has no recognizable token prefix. Review exported files before sharing because a value without a recognizable pattern or field name can remain.

### Existing destinations

An existing destination is never replaced silently. Without `--force` or `--confirm` (or `confirm=True` from Python) the exporter exits with status 3, reports that the destination already exists, and leaves the original bytes and mode unchanged. `--force` and `--confirm` are explicit overwrite confirmations. Writes are private, atomic when replacing, and refuse symbolic links or non-regular destinations. Native interactive overwrite confirmation is a separate manual check below.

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
- one native `subagent` child task with unique child prompt, child read-tool and code-block markers (the child attempts a native `read` of `fixture-child-input.txt`, or records that no read tool was offered, then returns a fenced code block with the fake credential);
- a final assistant response with a second fenced code block and the fake credential.

The check verifies that the fixture itself was built (loopback provider stages, written file, session-store markers and a distinct child session) before collecting export evidence. The `TRANSCRIPT_EXPORT_EVIDENCE` line contains only booleans, counts, synthetic marker names and help flag names, not raw transcript text or the fixture credential value; the probe asserts that the synthetic credential is absent from the evidence line. It also records the local exporter's fixture result: preserved parent/child code, tool output and child markers, code-fence counts, credential redaction scope, blocked overwrite recovery, and a local editor-stub export (private mode, child/code coverage, redaction and untouched clipboard stub).

The local exporter's `--editor` path is also checked with a disposable editor stub and clipboard shims in `local_export_evidence`, proving that the stub receives the sanitized private Markdown with parent/child code and tool output while no clipboard shim is invoked. The probe also drives the TUI export-to-editor control through a pseudo-terminal with isolated `EDITOR` and clipboard capture stubs (`tui_export`). It never invokes or accesses the real clipboard, and inspects only disposable capture files to verify Markdown formatting, parent/child code blocks, tool output and synthetic markers. This proves the fixture surface only, not the real editor or desktop clipboard. If the TUI control cannot be located or emits no capture, `tui_export` records that surface as unverified rather than claiming a result. `skipped_surfaces` explicitly records that TUI transcript copy (desktop clipboard) was skipped, interactive overwrite confirmation and effective-profile behavior remain operator-driven, and the TUI run uses only the isolated disposable profile.

### Evidence output

The command prints one `TRANSCRIPT_EXPORT_EVIDENCE {...}` JSON line and a short summary. The report records:

- observed binary version and the help-advertised `opencode session export` flags (including whether `--sanitize`, `--format`, and an output destination flag are advertised);
- fixture completeness: provider stages, database markers, discovered child session count, and whether the child read-tool stage or its absence was recorded;
- raw CLI export: exit status, output byte count, detected format, JSON validity, code-fence presence and occurrence count, marker presence and occurrence counts (including child tool output and child code), and whether the parent/child session identifiers appear;
- `--sanitize` export even when the flag is absent from help, with the help advertisement recorded; exit status, format, per-marker raw-versus-sanitized occurrence counts and code-fence counts show the actual scope of redaction (user text, code blocks, tool output, child activity and credential occurrences separately);
- the local exporter's JSON output from the native raw export on standard input, including the synthetic gateway credential's removal and the retained transcript marker and code fence counts;
- output-file destination attempt when the help advertises one, followed by a non-interactive overwrite attempt against an existing `0600` sentinel file in the fixture and then a pseudo-terminal overwrite attempt answered with a decline using the same successful command; the report records whether each file remained unchanged, its mode, whether output mentioned existing/confirmation language, whether the interactive command timed out and whether a response was sent;
- Markdown-format export if the CLI help advertises that format, with the same marker and code-fence checks;
- the number of additional provider requests observed during export, to show whether the export path stayed local.

Without `--strict`, collection exits 0 once the fixture and raw export succeed even when the observed capabilities have gaps; the gaps remain in the JSON evidence. Exit is nonzero for a missing/wrong binary, an unavailable `opencode session export` command, failure to construct the fixture, or failure to complete the raw export.

`--strict` is an optional later acceptance gate. It applies expectations after observation: JSON raw export, preserved code fences/code-block occurrence count/tool output/child activity (including child prompt, child read tool and child code), credential redaction without dropping those details or changing code-fence coverage under `--sanitize`, and an unchanged existing file with an existing/confirmation/refusal message for both the non-interactive attempt and the interactive decline. Do not enable it as a release claim until the installed 2.6.7 behavior has been observed and the blocked decision in #438 is resolved.

## Manual TUI and interactive verification

These checks remain manual because they need the real TUI, the effective profile and an operator terminal; the isolated probe covers only CLI output and a pseudo-terminal decline of the output-flag overwrite attempt. Keep all fixtures disposable and never record raw transcript text or credential values.

### Prepare disposable fixtures

- Record the absolute binary path, `--version` output and effective config path without printing secret values. Use a disposable temporary root and scratch project. If the effective profile holds hosted credentials, personal memory, MCP servers or plugins, prefer a disposable `HOME`/`XDG_*` profile copy with those entries removed and the provider redirected to the loopback fixture, and record that it was not the live effective profile. Otherwise an operator-authorized run in the effective profile must stay in the scratch project and must not ask the model to save memory or edit personal files.
- Put only synthetic markers and one fake `sk-proj-FAKE...` credential in the scratch fixture files (`fixture-input.txt`, `fixture-child-input.txt`) with fenced code blocks. Prompt one turn that reads the file, starts one child task whose child reads the child fixture and returns a fenced code block with the fake credential, then returns a final fenced code block with the fake credential.
- Redirect TUI editor export into a disposable capture script so no real editor or user file is touched:

```sh
fixture_root=${fixture_root:?Set fixture_root to a new disposable directory under TMPDIR}
export CAPTURE_DIR="$fixture_root/editor-capture"
mkdir -p "$CAPTURE_DIR"
cat > "$fixture_root/capture-editor.sh" <<'SH'
#!/bin/sh
for path in "$@"; do
  if [ -f "$path" ]; then
    dest=$(mktemp "$CAPTURE_DIR/editor.XXXXXX")
    cp "$path" "$dest"
  fi
done
exit 0
SH
chmod 700 "$fixture_root/capture-editor.sh"
export EDITOR="$fixture_root/capture-editor.sh"
```

### Run the checks

1. **TUI transcript copy:** launch the TUI in the scratch project with the disposable or effective profile, let the fixture turn finish, and locate the current transcript-copy control from the TUI help/command palette (record the binding actually shown; do not assume one). Copy the transcript and write the clipboard to a new file under `$fixture_root` (for example `pbpaste > "$fixture_root/tui-copy.md"` on macOS, or paste into a temporary editor). Check for the parent/child code blocks, read-tool output, child brief/reply markers, code fences, fake-credential occurrences and any omitted or flattened text compared with native JSON export. Do not write over the repository or user documents.
2. **TUI export to the editor:** with the capture wrapper as `EDITOR`, trigger export to the editor from the TUI and record the binding actually shown. Inspect the newest `editor.*` snapshot under `$CAPTURE_DIR` for the same code, tool, child and fake-credential markers and compare it with `tui-copy.md` and native JSON. Record formatting or content gaps.
3. **CLI interactive overwrite protection:** use the successful `opencode session export` command/output flag reported by the probe. Pre-create a private fixture file with sentinel bytes and mode `0600`, then run the export to that existing path in a real terminal without redirecting stdin and without any force flag. Decline the prompt if one appears, and verify the sentinel bytes and mode are unchanged. If the command overwrites without asking, record that failure; repeat to a fresh fixture path to confirm normal export. Never point it at a real user file.
4. **TUI destination overwrite:** if the TUI export destination prompt accepts an existing path, point it at an existing sentinel under `$fixture_root` and decline; verify unchanged bytes/mode, then export to a fresh fixture path to confirm success. If editor export only writes a temporary file and opens the editor, record that no destination overwrite prompt exists and rely on the explicit CLI confirmation and the local exporter refusal.
5. **Child/code coverage and sanitization scope:** run native CLI raw JSON and `--sanitize` against the same fixture (the probe does this) and compare with the TUI copy/editor snapshots. Confirm the child session identifier, child prompt/reply, child read-tool output and child code block are present; confirm `--sanitize` removes the fake credential from every surface while preserving code fences, tool output and child activity. Record whether TUI copy/editor output is unsanitized and keep those fixture files private.
6. **Record the result:** note the binary version, effective-versus-disposable profile choice, observed bindings/commands, marker and code-fence counts, overwrite outcomes and any remaining gaps. Do not include raw transcript text or the credential value.

### Isolated commands

Run the offline regressions and the native probe separately from the manual TUI checks:

```sh
python3 -B -m unittest discover -s gateway -p 'test_transcript_export.py'
python3 -B gateway/opencode/test_transcript_export_integration.py --local
python3 -B gateway/opencode/test_transcript_export_integration.py --unit
python3 -B gateway/opencode/test_transcript_export_integration.py --binary /absolute/path/to/opencode
./test.sh --cli
```

The installed version's own `--help` output is the source for command flags during a run; external OpenCode documentation and TUI bindings were not checked by this procedure. Existing general verification guidance is in the [verification matrix](reference/verification.md). Offline regressions are in [gateway/test_transcript_export.py](../gateway/test_transcript_export.py) and the native probe is [test_transcript_export_integration.py](../gateway/opencode/test_transcript_export_integration.py).
