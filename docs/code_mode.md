# Code Mode diagnostics and routine multi-tool workflows

This runbook covers issue #448: routine multi-tool workflows should use fewer model turns while preserving per-operation permissions and native OpenCode behavior. It is native-first. Nothing here enables Code Mode, changes the [production profile](../gateway/opencode/opencode.json), grants permissions or changes routing defaults.

See the [reference index](reference.md) and [verification matrix](reference/verification.md) for the surrounding checks.

## What is available natively

OpenCode already provides controls that reduce turns or constrain multi-operation work without a separate code surface:

- **Grouped native tool calls.** One assistant response can request several independent tools. OpenCode evaluates each operation separately. The fixture probe drives changed-file reads, an allowed test command and denied operations in one response and compares the result with one-call-per-turn operation.
- **Per-operation permissions.** Rules such as `read` allow plus a later `read`/`denied.txt` deny, or a wildcard `shell` deny plus an exact allowed command, stay attached to each operation. A denial stays blocked even when other calls in the same turn succeed.
- **Agent and delegation scopes.** Agent-specific permissions and tool visibility restrict what a primary or child session can call. They are separate from model instructions and remain the enforcement boundary.
- **MCP and plugin tool opt-outs.** The existing MCP profile sets `codemode: false` on the aggregate server in [mcp_profile.py](../gateway/mcp_profile.py). Plugin-added tools in the repository set `options: { codemode: false }` where they should not be exposed through a code surface. These are useful only when a Code Mode surface exists; they do not replace permissions.
- **Read-only scope preflight.** [auto_scope.py](../gateway/opencode/auto_scope.py) can summarize an offered scope before action. It is advisory and does not prove the effective runtime permission set.

External references for comparison:

- [OpenCode tools documentation](https://opencode.ai/docs/tools/)
- [Claude dynamic workflows documentation](https://code.claude.com/docs/en/workflows)

## Probe the installed CLI and TUI

Run the fixture probe against the installed OpenCode binary. It uses a disposable temporary home, profile, project and XDG directories, a loopback HTTP fixture provider and a pseudo-terminal for the TUI. It does not call a hosted provider, start LiteLLM, write personal memory or inspect the real user profile.

```sh
python3 -B gateway/opencode/test_code_mode_integration.py --binary "$HOME/.local/bin/opencode"
```

The [integration probe](../gateway/opencode/test_code_mode_integration.py) records:

1. The actual OpenCode version and the static controls in the isolated effective profile and the production profile.
2. The runtime tool list returned on model requests, passed through conservative Code Mode detection in [code_mode.py](../gateway/code_mode.py). Detection reports a candidate only for a Code-Mode-like tool name or a code/script parameter with matching description. Absence means this inspected profile did not expose a matching tool.
3. The same changed-files/test-results workflow under one fixture policy:
   - `separate`: one native tool call per model turn (four operations plus final response).
   - `grouped_native`: the same four native calls in one assistant response, followed by the final response.
   - `tui_separate`: the separate-call workflow typed into the real TUI over a pseudo-terminal.
   - `code_mode_candidate`: when a conservative Code Mode candidate is exposed, one call to that candidate tool executes a generated program that performs the same four operations through native tools, followed by the final response.
   - `tui_code_mode_candidate`: when a candidate is exposed, the same candidate workflow typed into the real TUI over a pseudo-terminal.
4. Observable denial and partial-result behavior. The denied read must not reveal its fixture secret; the denied shell command must not create `blocked.txt` or print its marker. The final text must use `Completed:` and `Skipped:` sections, name the completed changed-file/test work, and name both skipped checks with `permission denied`. For the candidate arm, the structured result from the invoked tool must itself carry both completed results, both denials and the partial report, and the final response is derived from that partial report.
5. A `CODE_MODE_REPORT` JSON line with matched input and policy digests, model turns, wall and scripted-model latency, final/model/tool output byte counts, denial counts, tool events, TUI visible-token checks, the Code Mode availability result, candidate execution checks and comparisons of grouped native, individual and candidate runs.

The fixture's expected scripted sequence is five model turns for `separate` and two for `grouped_native`. A successful candidate arm also uses two model turns: one candidate tool call plus the final response. The report contains the observed values. A passing pass does not turn those local timings into production latency, cost or model-quality evidence.

### Candidate invocation contract

Exposure is not success. When `availability.status` is `candidate_exposed`, the probe invokes the candidate and fails if the equivalent workflow, denials or partial reporting do not hold.

The fixture derives the call from the exposed JSON schema through `code_call_arguments` in [code_mode.py](../gateway/code_mode.py): it selects the code-like parameter (`code`, `script`, `source`, `program`, `javascript`, `typescript` or `python`) and fills required fields using the schema's enum/type defaults. Unknown required fields or a schema with no code-like parameter fail the fixture rather than being guessed.

The generated program finds the runtime's native-tool interface at execution time. It checks common exposed objects and functions such as `tools`, `tool`, `tools.call`/`tools.invoke`, `callTool`/`invokeTool`, and global `read`/`shell` functions, choosing the first interface that successfully reads the allowed changed-file fixture. It then invokes the allowed shell test, the denied read and the blocked shell command sequentially, catching per-operation failures so one denial does not hide later results. It returns a marked JSON payload containing each operation outcome and a `Completed:`/`Skipped:` partial result; the fixture validates that payload, the final text, the absence of secret leakage and the absence of the blocked side effect. The script uses a function-body `return` wrapper, or an expression wrapper when the tool description only documents console/stdout output. A different language or invocation contract fails with fixture diagnostics instead of being recorded as passing.

### Interpreting Code Mode availability

- `availability.status` is `not_exposed` when the installed runtime's inspected tool list contains no conservative Code Mode candidate. The report records `observations.code_mode_arm: not_run_not_exposed`. It is a gap for this binary/profile, not proof that no other configuration or version can expose Code Mode.
- `availability.status` is `candidate_exposed` when a matching tool appears. The probe then runs the `code_mode_candidate` and `tui_code_mode_candidate` arms and records `observations.code_mode_arm: candidate_exercised`, the invoked tool name, discovered invoker, script size, completed/skipped outcomes and the partial result. An exposed candidate that cannot be invoked, leaks a denied result, runs a blocked command, drops completed work or hides a skipped check fails the probe.
- If no candidate is exposed, the existing native grouped-call control is the verified turn-reduction mechanism for this fixture. It preserves separate permission decisions and observable denial results.

## Compare matched runs

The helper module is read-only and can summarize a profile or compare two JSON run summaries:

```sh
python3 -B gateway/code_mode.py profile gateway/opencode/opencode.json
python3 -B gateway/code_mode.py compare separate.json grouped.json
```

`profile` reports configured permissions, agent rule counts, `codemode` declarations and unknowns. It does not resolve effective permissions. `compare` returns exit 0 only when both summaries have matching input and policy digests and required metrics; mismatched inputs or policies exit 1, and invalid input exits 2. Its summary includes model turns, wall/model latency, final/model/tool output sizes, a tradeoff note and no production cost or latency claim. The integration report uses this comparison for `separate` versus `grouped_native`, `separate` versus `code_mode_candidate`, and `grouped_native` versus `code_mode_candidate` using the same input and policy digests.

## Tradeoff

Grouping independent tool calls reduces model turns and can avoid repeated orchestration overhead. It can also run more work concurrently, consume more local or upstream resources at once, and place more tool output into the next model request. A lower turn count does not guarantee lower wall latency or total tokens. The candidate program in this fixture reduces model turns like grouped calls, but its script payload increases model output bytes and may change tool-result formatting and combined tool output bytes; compare the recorded `model_turns`, `model_latency_ms`, `wall_latency_ms`, `model_output_bytes` and `tool_output_bytes` from the matched runs rather than assuming a speed or token win. Code Mode per-operation permission inheritance, sandbox behavior, output shape and failure reporting must remain verified against the actual installed tool before adoption.

## Partial results and denials

Routine workflows must keep completed work visible while naming skipped checks and their reasons. The fixture final result has this shape:

```text
Completed: changed files: src/example.py, tests: FIXTURE_CHECK_PASSED. Skipped: denied.txt read (permission denied), blocked check (permission denied). [marker]
```

For the candidate arm, the generated program formats this partial result from the actual operation outcomes returned inside the code execution, and the fixture's final response is built from that partial result. If a denial is dropped, an allowed result is missing, or an unexpected result appears, the candidate arm fails rather than settling for exposure. Do not retry a denied operation through another agent, route or fallback. Record allowed results, leave blocked actions pending, and name the denied operation and reason in the final report. The probe checks that denied read content and the denied shell side effect are absent, not only that an error string appeared.

## Focused checks

```sh
python3 -B -m unittest discover -s gateway -p test_code_mode.py
python3 -B gateway/opencode/test_code_mode_integration.py --binary "$HOME/.local/bin/opencode"
./test.sh --changed main
./test.sh --cli
```

The [unit and CLI diagnostics](../gateway/test_code_mode.py) cover detection, profile summaries, candidate schema argument construction, candidate result parsing, partial-result validation, denial detection, matched comparison refusal including candidate output tradeoffs and command exit statuses. The native probe is wired into `./test.sh --cli` and its paths are selected by [tooling_changes.py](../gateway/tooling_changes.py).

## Unverified paths

The automatic probe uses local fixtures only. It does not verify hosted model compliance, real provider latency or cost, live LiteLLM or production gateway behavior, live MCP/OAuth authorization, personal memory writes, paid routes, arbitrary candidate programs or languages, or sandbox escape resistance. Candidate execution is limited to the one exposed tool contract this fixture discovers and exercises on the installed binary; a different candidate language or invocation API fails with diagnostics and needs a contract extension. `./test.sh --comprehensive` and live-service suites require separate explicit authorization and are not part of this probe. Report the actual binary, services, observed result and these remaining gaps rather than treating fixture output as full production readiness.
