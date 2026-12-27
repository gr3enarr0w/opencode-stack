# Verification matrix

Use fixture results to verify behavior and live checks to verify your installation. Neither a passing fixture nor a model roster proves that a new device is fully activated. See the [reference index](../reference.md) for related sections.

## Verify the running installation

1. Inspect the loaded LaunchAgent in the logged-in user's launchd domain and confirm which process owns the loopback listener ([service operations](../how-to/operate-services.md)). Check the installed plist and any private wrapper for the selected mode and effective config path, without printing the service's secret environment. A plist on disk, an inactive bundle, or a generated file left by an earlier run does not prove it was loaded.
2. Confirm that the running gateway uses the intended [explicit launcher mode](../how-to/provider-profiles.md#choose-a-mode-for-the-installed-gateway): generated (`runtime/profile-litellm.json`) or legacy (tracked `litellm.json`). Compare the live `/v1/models` roster with the approved aliases using the **OpenCode scoped inference key**, never a master key. The [service operations guide](../how-to/operate-services.md#check-the-gateway-and-run-tests) points to `gateway/check_install.py` for this roster check without inference. Check the effective model in a fresh OpenCode session as well: a visible alias need not be the selected one.
3. For a direct-config dynamic deployment, the [offline Auto audit](../how-to/audit-auto.md) checks supplied config and saved scoped rosters. Capture those rosters with the same scope before and after a migration. The audit does not interpret wrapper scripts, prove the roster came from the running process, or send inference.
4. Verify inference separately for the intended route, with explicit authorization for any hosted request. Verify optional connectors with a separate [authorized MCP read](../how-to/verify-mcp.md). Repeat the live checks after a restart or rollback; a healthy response may have used a fallback.

**Remaining activation work:** Preparing files and provisioning managed plists do not configure private launchd inputs or start jobs. Fresh-device sign-off ([#13](https://github.com/gr3enarr0w/opencode-stack/issues/13)) still needs local provisioning, an actual restart, and live checks. A dynamic profile needs a compatible Strands service; hosted routes and connectors need their own authorization. Generated mode does not support paid admission ([#5](https://github.com/gr3enarr0w/opencode-stack/issues/5)).

## Explain a routing decision

| Evidence | Source and limit |
| --- | --- |
| Approved candidates | Review the active [profile and tier policy](../how-to/provider-profiles.md#route-through-existing-tiers) and scoped roster. The policy defines the fixed backend or dynamic tiers, outage default and ordered fallbacks; it does not say which deployment answered. |
| Why a route was attempted | Compare observed classifier result or outage with configured tiers and defaults, then correlate authorized gateway logs for attempt order, cooldown, admission or account failures. If telemetry is missing, report the tier or reason as unknown, not inferred from the reply. Legacy EnMaaS admission and escalation are not generic profile rules. |
| Which route answered | Compare `x-litellm-model-id` with the deployment mapping in use for that request ([deployment check](#check-which-deployment-answered)). An alias or successful reply alone cannot distinguish a fallback or identify the billing account. |
| Price, usage and quality | Use authorized rates, gateway usage and provider billing or quota records; keep estimates and unknown rates separate from observed charges. Use [catalog and evaluation records](../how-to/evaluate-models-and-budgets.md) for dated capability or quality evidence, not as proof of compatibility with the current deployment. |

Record the requested alias, policy revision, observed tier or default, attempts and reasons, and final deployment, marking unavailable facts as unknown. Keep prompts, personal settings and credentials out of shared reports. Recheck after model, endpoint, capability, pricing, account, fallback, key scope or classifier changes. Regenerate and restart for profile changes; editing the input alone does not update the running policy.

## Reconcile one Auto delivery

Use matching JSONL snapshots from the same delivery window. The local routing plugin writes `dispatches.jsonl` under `$XDG_STATE_HOME/opencode/routing` (default `~/.local/state/opencode/routing`). The gateway writes `runtime/work-task-usage.jsonl` beside its installed `work_routing.py`. Keep both private. To isolate a parent, select the same `parent` UUID in both snapshots and keep all roles, attempts and statuses. Preserve the receipt even when no usage arrives.

```sh
python3 -B gateway/delivery_accounting.py dispatches.jsonl work-task-usage.jsonl
```

The command works offline. Exit 0 means the observed dispatches have matched attribution and input/output counts. Exit 1 means incomplete coverage. Exit 2 indicates an input error. Historical rows without attempt IDs cannot establish coverage. Exclude older windows when preparing the snapshots.

- Each HTTP request has a dispatch ID. The independent receipt binds the parent, task, assignment and responsibility. Direct and planning calls use the task ID as their assignment. A scoped worker or reviewer uses its own assignment ID, which changes on resume. The client labels are diagnostic and grant no permissions.
- For ordinary Auto's scoped edits, `workers.jsonl` records `briefBytes` and `dispatchOrder` on `bound` rows. These are the parent-supplied brief's UTF-8 byte count before the worker marker is appended and the one-based reservation order within a `scopeRevision`. Rows are written when workers bind, so row order can differ from reservation order. The trace does not include brief text.
- Inspect `classified_tier` and `decision_reason` alongside `backend` and `deployment_id` in the private usage row. The reason identifies the observed routing path, such as a complexity decision or continuation. A selected tier may be served by a fallback. The report never infers a tier from a model name.
- `by_role`, `by_parent`, `by_assignment` and `by_tier` are separate views of output tokens. `lower_share` divides Simple plus Medium output by all tiered output. Compare that ratio with `role_tiers.worker.lower_share`. Classifier output contributes to overall output only. Reasoning is already included in output.
- `by_task` rolls up each validated task receipt separately, including failed attempts, `additional_attempts`, `failed_dispatches` and `missing_dispatches`. Each task field reports `known_count` and `missing_count`. A field `total` is reported only when at least one value is known, none are missing, and the task's attempt set is complete, so a genuine zero differs from partial or absent coverage. An incomplete attempt set also includes a dispatch with no usage row (`missing_dispatches`) or missing failed attempts implied by a retry index or fallback depth; such a task's field totals are withheld while its counters and every unaffected task's totals are preserved. Repeated copies of an attempt count once in both overall and per-task totals.
- Repeated copies of an attempt count once. `additional_attempts` counts extra non-classifier attempts under the same dispatch. A new HTTP request has a new ID. An exhausted request appears in `failed_dispatches`, while an absent callback appears in `missing_dispatches`. Missing retry evidence can be detected when a retry index or fallback depth is available. A request absent from both sources is unobservable.
- With incomplete coverage, counts are known subtotals. Shares and cost totals are withheld. `unknown_fields` counts missing or invalid counters by field. A missing optional amount suppresses its own total. Recorded cost, allowance and billed amounts have distinct meanings. This report makes no savings claim.

## Validate matched delivery comparison evidence

`gateway/validate_delivery_comparison.py` is an offline structural gate for matched direct/orchestrated Auto delivery evidence ([#163](https://github.com/gr3enarr0w/opencode-stack/issues/163)). It does not run comparisons, send inference, change routing or claim readiness. It requires paired outcomes with identical task, starting-file, outcome-only prompt and independent acceptance digests that differ from both the prompt and starting-file digests. Acceptance criteria and held-out examples must be non-empty and separate from development examples and other tasks, including each other.

```sh
python3 -B gateway/validate_delivery_comparison.py evidence.json
```

The command exits 0 for structurally valid evidence, 1 for rejection and 2 for input usage errors. It reuses `delivery_accounting.reconcile` for each arm's receipts and usage, including tier, retry, output and unknown-field accounting, and reports latency by responsibility from matched usage rows. Unattributed, conflicting, unidentified or missing-dispatch usage stays unknown and leaves latency by responsibility unsupported. Scripted fixtures, live local services and hosted coding observations stay in separate summaries by scenario. Missing outcomes, failed checks, missed defects and incomplete or missing accounting remain in `retained_cases` with the affected conclusions listed in `unsupported`. This check covers only supplied fixture structure; it establishes no model quality, cost or live-service result.

### Execute matched delivery tasks locally

`gateway/delivery_comparison_harness.py` runs the bundled local tasks for both direct and orchestrated arms, then feeds the generated evidence through the validator. The default command uses an isolated temporary workspace per arm, a deterministic scripted fixture service and executable acceptance checks, with no inference call, network request, OpenCode session or routing change:

```sh
python3 -B gateway/delivery_comparison_harness.py --output matched-delivery.json
```

Each arm receives the same starting file tree and an outcome-only prompt. After the arm returns, criteria and held-out checks run independently in separate temporary directories with a sanitized environment; the harness records first-pass and final check counts, missed defects, receipts and usage. Blocked, missing, timed-out, failing and rejected deliveries remain in the evidence and validator report, including `missed_defects` and unsupported conclusions. The default fixture run covers all eight scenarios, including a first-pass failure with retry and a rejected delivery, but remains scripted evidence with synthetic accounting. It establishes no model quality, provider cost, subscription savings or live-service result.

`--live-local` and `--hosted` label live local service or hosted coding observations and require explicit `--opt-in-live --runner PATH`. The runner is an operator-supplied absolute executable invoked with `PATH`, `HOME`, `TMPDIR`, `LANG`, `LC_ALL` and only explicitly named `--pass-env` variables. It receives the task, scenario, arm, prompt and starting file names, and works in the arm workspace with the starting files. It returns JSON with changes (and optional first changes, blocked status, receipts and usage). The harness itself starts no service, provider request or credential; the operator remains responsible for authorization, upstream limits and credential handling. `--check-timeout` (1-60 seconds) and `--runner-timeout` (1-600 seconds) bound execution. `--output` creates a new private `0600` file and refuses to overwrite. Task and check code are trusted operator input run in temporary directories, not a security sandbox. Automatic tests use scripted fixtures and local fake runners only; an actual live local or hosted comparison requires a separately authorized operator run and its own record.

## Replay Auto tier decisions

Use the pinned LiteLLM 1.113.4 Python environment and a local SystemOne service with an installed tag.

```sh
python3 -B gateway/replay_auto.py --model strands-decider:2b-nvfp4
python3 -B gateway/replay_auto.py --model strands-decider:2b-nvfp4 --omit-parent
```

The [eight synthetic assignments](../../gateway/auto_holdout.py) stay separate from the historical benchmark. The replay captures the native question before inference, then varies instructions and criteria independently. Each run sends 32 loopback requests per installed tag. Repeat `--model` to compare tags with identical inputs. Use `--unavailable TAG` for missing tags to record them without a request. Missing tags and request errors produce exit 1 with a report. Tier disagreements remain visible without a pass quota.

Compare raw grades by responsibility and expected tier first. The simulated policy maps explicit abstentions or low-confidence flags to Medium, leaves failures on the untiered default, counts policy causes and outage IDs, and shows one continuation separately. The `paired` report lists each available model once, verifies that models received identical inputs per variant, keeps parent and root-only input contexts separate, and retains variants as distinct even when their input hashes match. It lists model disagreements separately from each model's variant effects, flags repeated over-routing, repeated under-routing and missed escalations by responsibility, and keeps failed and unavailable models visible. Absent flags are unknown. Only the scripted header correction runs in a temporary directory. Final deployed tiers and model task completion remain unmeasured.

### Assignment and confirmation replay

Run `python3 -B gateway/replay_assignments.py --model strands-decider:2b-nvfp4` against the installed local classifier. The replay sends only the current synthetic assignment and a [fixed choice question](../../gateway/assignment_rubric.py). It compares four choices with the same four plus an optional Resume action. Resume reclassifies the linked assignment once with four choices. Missing assignments and abstentions stay unknown. Request failures produce a report and exit 1. Repeat `--model` to compare tags with identical inputs; `--unavailable TAG` records a missing tag without a request. The paired report separates the four-choice and Resume mode effects within each model from model disagreements on identical inputs, flags repeated over-routing and missed escalations by responsibility and expected tier, and keeps failed and unavailable models visible.

The [original 52 rows](../../gateway/assignment_cases.py) include 24 initial requests, 12 scope changes and 16 confirmations. Twelve fresh rows are scored separately. Identical requests share a per-run result, so repeated confirmations do not provide independent votes. The report scores resolved tiers. Inspect raw actions separately because a correct tier can still follow an incorrect Resume. Assignment links are supplied by the fixtures. The replay does not validate live session tracking or task completion.

## Verify the delivery recovery journal

The [delivery recovery journal](../../gateway/delivery_recovery.py) is a private local SQLite contract for resuming approved edits, not a permission grant. Keep the journal in a private, trusted local directory outside the approved edit paths. The file must remain a regular, singly linked `0600` file. Scope is bound by digest, and the journal does not grant permissions.

- **Pending and scope:** registration binds one owner, workspace identity, approved scope and base revision. Recovery returns `ready_for_claim` only when the workspace is inspectable and one consolidated workspace/scope/revision snapshot still matches. A claim uses compare-and-set to issue one token.
- **Completion:** active records return `reconcile` unless an interrupted read-only consultation can be retried. First completion requires the producer-observed `resulting_revision` and rejects it unless it matches the freshly derived snapshot and the approved scope is unchanged. Replaying completion requires the same token, scope and resulting revision. A completed record returns `ready_for_verification` only when the workspace, approved scope and resulting revision still match. This permits verification only, not another edit claim or automatic acceptance. Missing, unsafe or changed bindings return `reconcile`.
- **Acceptance and reuse:** acceptance requires the bound candidate context, passing evidence for every approved criterion and independent review, all against the freshly derived scope and resulting revision. Accepted records bind `accepted_revision` to that revision. Reuse requires the same workspace, scope and accepted revision; later edits return `reconcile`. Cancellation is terminal, and accepted deliveries cannot be cancelled.
- **Authorization and trust:** the trusted coordinator authorizes registration and supplies current authorization and matching owner for subsequent operations; missing or revoked authorization fails closed. It also supplies approved scope, criteria and evidence. `accepted` is a bound verdict over supplied evidence, not raw evidence or proof of live behavior. Workspace observations do not lock out external edits; the journal serializes only journal transitions.

The [native dispatch CLI](../../gateway/opencode/dispatch.py) supports inspection with `--recover JOURNAL --assignment UUID --owner OWNER --project PROJECT --approved PATH ... --confirm-current-authorization`. To retry an interrupted verifier, add `--retry-verification` and repeat `--criterion` for the original expected result and each distinct criterion, in order. Repeat the original `--gateway-alias` if supplied. Use this only after stopping the interrupted session. The journal stores a digest of the verification request, not its text. The retry is spent before dispatch, uses the existing read-only verifier and routing policy, and requires a fresh operator verdict. It does not recover edits or a verifier that already returned to the coordinator. Plain inspection remains read-only.

For an interrupted consultation, stop the original session and add `--retry-consultation` to the same inspection command. The private journal temporarily checkpoints the consultation context and original alias; treat it as sensitive. The retry rechecks the owner, authorization, exact scope and unchanged revision, then uses the existing consultation routing policy. It returns advice to the operator only. It does not replay the worker or ask for approval; reconcile the assignment before continuing delivery.

The journal checks use temporary local fixtures with no Git repository, network, or inference:

```sh
python3 -B -m unittest discover -s gateway -p 'test_delivery_*.py'
python3 -B -m unittest discover -s gateway -p 'test_recovery_binding.py'
```

## Verification inventory

| Command | Coverage |
| --- | --- |
| `./test.sh` | Gateway Python fixtures, Engram feedback Python regressions, and OpenCode routing signal and budget recovery Node tests |
| `python3 -B -m unittest discover -s gateway -p test_docs_links.py` | Local Markdown file targets and the documented setup and cleanup previews against disposable homes; no launchd, inference, or live installation checks |
| `python3 -B gateway/acceptance_mac.py` | Isolated fresh macOS rehearsal with the seven real templates, setup CLI, private input provisioning, in-memory launchctl lifecycle, rollback, refusal paths and preservation checks; no user state, Keychain, ports, launchd, or inference |
| `python3 -B gateway/keychain_live_acceptance.py` | Opt-in isolated macOS acceptance for an ephemeral Keychain inside a disposable home: real `/usr/bin/security` isolated item preview, create, verify, repeat and cleanup behavior and unrelated-state preservation; generated production wrapper checked by references and shell syntax only, not executed; no real login Keychain, user jobs, ports, launchd, or inference. Offline regressions inject a fake `security` command and cover refusal paths. |
| `./test.sh --cli` | Default suite, immediate and streamed mini replies, four TUI and two mini sessions sharing a temporary LiteLLM proxy, including a generated profile, hosted probe transport over loopback, routing recovery and review forms with fixture services |
| `./test.sh --integration` | CLI checks with actual local Strands classification and isolated Engram readback in place of simulated preference forms |
| `./test.sh --live-mini` | Explicitly billable mini turn through a running local LiteLLM gateway and a selected hosted alias |
| `./test.sh --comprehensive` | Both fixture and real preference checks, followed by an explicitly authorized hosted probe |
| `python3 -B gateway/opencode/test_cli_ux.py --mode tui` | Exercise the installed CLI in a pseudo-terminal with two prompts and a local provider. [Other modes and limitations](../how-to/update-opencode.md). |
| [Delegation](../../gateway/opencode/test_delegation_integration.py) in `./test.sh --cli` | OpenCode with a disposable LiteLLM Auto route and synthetic model. Verify denial by default, one permitted child without tools and a final answer only after the parent receives the child's unique result. This checks the handoff protocol. Independent code quality and repository edits require separate review. |
| [Development roles](../../gateway/opencode/test_development_agents_integration.py) in `./test.sh --cli` | Two isolated OpenCode sessions must reach their developer children concurrently through separate LiteLLM proxies with synthetic providers. Check exact file contents, modes, ignored files and Git metadata in disposable repositories. Exercise reviewer and tester permissions, denied delegation and child failure reporting, plus MCP denial with an enabled loopback server under merged broad permissions and a working control session beside the same roles. Hosted concurrency and shared spending remain unverified. |
| `python3 -B gateway/install_development_agents.py check --project PATH` | Read-only check of installed project role settings, permission closure, scope denials, assigned path identity and source-offer snapshots for an existing project. Regression cases include MCP grants on direct and adaptive roles, assigned file and directory symlink or hard-link substitution, and changed or linked source-offer snapshots. It performs no writes, inference or global/ancestor configuration merge inspection; hosted model behavior remains separate. |
| [Trial client](../../gateway/opencode/test_trial_integration.py) in `./test.sh --cli` | Run the original client, try the stack through a second disposable LiteLLM endpoint, discard the verified trial including interrupted staging, explicitly adopt the ordinary profile, and roll back. Check credential refusal, backup consistency refusal, separated sessions and unchanged existing settings. |
| [Effort comparison runner](../../gateway/test_effort_comparison.py) | Offline plan and validation, bounded fake-transport reports, loopback HTTP transport, private output and CLI refusal/success behavior for the manual one-gateway comparison in [`docs/how-to/provider-profiles.md`](../how-to/provider-profiles.md#run-the-bounded-effort-comparison). Covers local `decide()` selection from operator-declared `--levels`, explicit-request-only baseline, matching `x-litellm-session-id`, the scoped `opencode_go/` reasoning-effort allowlist without globally dropping effort, distinct selected/observed effort, inconclusive proof failures and the unverified callback mode. No hosted inference or effort-routing activation is run. |
| `python3 -B gateway/opencode/test_routing_integration.py` | Isolated synthetic provider, typed failure replay and acknowledgment, free recovery at the budget cap, and read-only helper |
| `python3 -B gateway/opencode/test_engram_form_integration.py` | Native preference approval, rejection, deferral, and dismissal against isolated Engram state with local Strands |
| `python3 -B gateway/opencode/test_decision_review_integration.py` | Native forms over an observed read, isolated route telemetry, and a loaded skill |
| `python3 -B gateway/lifecycle_live_acceptance.py` | Opt-in isolated macOS live acceptance for actual launchctl preview, activation interruption and recovery, refused active upgrade, rollback, uninstall interruption and resume, and replacement after archiving retained records. Only generated labels and harmless temporary jobs are used; no user stack labels or real configs are touched. |

The default suite covers text and attachment routing, classifier and provider outages, budget denial and concurrency, catalog pagination and fallback, task signals, and preference and decision export. It runs without a company API key. Local integration uses the installed OpenCode binary, with local Engram and Strands for the preference fixture. Paid provider smoke testing is a separate activity. [Test runner](../../test.sh) · [Verification checklist](../../gateway/CHECKLIST.md)

## Comprehensive verification for tooling changes

Run the relevant local checks for each change. For release readiness after changes to provider, terminal or memory integrations, record the full run against the exact revision. A serial retry cannot clear a failed concurrent check. Serial TUI checks submit with `--prompt`. Concurrent TUI sessions wait for the configured model display name to appear before typing. The temporary LiteLLM proxy checks authentication and uses one LiteLLM native complexity router for `auto`, with `work` redirected to it. A simulated Strands endpoint selects two different upstream models on successive turns. A separate probe forces a classifier outage and requires the default deployment. The upstream distinguishes title generation from chat and requires the preceding user and assistant messages on follow-up. It separates visible text from the stop event by 250 ms to exercise rendering. This does not establish that an immediate stop or simultaneous `--prompt` launches work on every OpenCode version. The CLI suite requires the provider profile generator and fails before launching OpenCode if it is missing. Report missing dependencies and failed stages explicitly. Routine tests and the automatic updater never run the billable probe.

1. Start the local System One endpoint with `strands-decider:2b-nvfp4`. Supply `ENGRAM_TEST_BINARY` if Engram is outside PATH and `~/.local/bin`. The live test observes the plugin’s actual classifier requests and reports unavailable services, missing models, unusable decisions and UI timeouts separately. The suite uses a disposable home, approves a synthetic rule, reads it through Engram, keeps it after Strands detects a contradiction and checks that the proposed replacement was not stored.
2. Select a scoped inference key and a single inexpensive hosted alias with no local fallback. Supply the key privately as `OPENCODE_TEST_KEY`. Set `OPENCODE_TEST_GATEWAY` to the gateway base URL including `/v1` and `OPENCODE_TEST_MODEL` to the alias. Use HTTPS for remote gateways.
3. With explicit authorization, run `./test.sh --comprehensive`. Optionally select the executable with an absolute `OPENCODE_TEST_BINARY`. The final stage sends one short synthetic prompt through a standalone OpenCode session. It denies tools, requests an exact random reply and checks the completed response. A temporary loopback server counts all POSTs from the probe, forwards at most one authenticated synthetic request and fails the check on extra calls, including title generation. The scoped key stays in the server process. Gateway retries and billing beyond that boundary depend on the selected route. Check upstream attribution separately for aliases with fallback.
4. Record the executable version, selected service versions, hosted alias and exit status. Keep credentials out of reports. A passing hosted probe covers the selected route only. Recovery and permission denial use controlled fixtures.

### Hosted mini

For a separate manual check, set the same scoped gateway, alias and key as above and set `OPENCODE_TEST_BINARY` to the absolute executable path. Run `./test.sh --live-mini` only with spending approval. Use a local HTTP gateway on 127.0.0.1 or ::1. The check confirms the scoped model list and launches OpenCode in a disposable home with tools denied. A local guard blocks title generation and forwards one exact synthetic chat to LiteLLM with up to 256 output tokens. The terminal must show the joined random strings and a turn summary for that alias. Gateway retries and charges remain under the operator's control. Automatic suites never run this check.

## Tests by area

| Scope | Files | Verified behavior |
| --- | --- | --- |
| Gateway core and catalog | [test_gateway.py](../../gateway/test_gateway.py) | Alias scope, unknown-price rules, monthly broker budget, daily discovery and refresh behavior, outage snapshots, matching model evidence, and outcome grading |
| Tier refresh and replay | [test_replay_tiers.py](../../gateway/test_replay_tiers.py), [test_refresh_tiers.py](../../gateway/test_refresh_tiers.py), [test_refresh_routing.py](../../gateway/test_refresh_routing.py), [CLI integration](../../gateway/opencode/test_tier_refresh_integration.py) | Relative AA scoring without a fixed cutoff, price/allowance/version/outage replay, roster changes across allowance exhaustion and verified reset, guarded retention of the last accepted mapping, paid reserve and generated-config boundaries, plus native OpenCode and disposable LiteLLM selection before and after an outage. The CLI case simulates the upstream provider and classifier; production feeds, live billing, and deploying the mapping remain separate. |
| Native routing | [test_work_routing.py](../../gateway/test_work_routing.py) | Tier defaults, escalation ledger, retry acknowledgments, cooldown evidence, and scoped fallback |
| Paid admission | [test_paid_admission.py](../../gateway/test_paid_admission.py) | Concrete deployment prices, key/window matching, rejecting unreserved paid requests, and concurrent cap reservation |
| Attachments | [test_attachment_routing.py](../../gateway/test_attachment_routing.py) | Image detection, vision-only route fallback and authentication scope |
| Instruction precedence | [Native recall fixture](../../gateway/opencode/test_engram_form_integration.py) with `--fixture-services` | OpenCode sends the precedence policy, a one-turn override and project-before-global recall to a scripted model. No approval form or policy writes occur. Live model compliance remains unverified. |
| Engram records | [preference regressions](../../gateway/opencode/test_engram_preference_feedback.py), [decision regressions](../../gateway/opencode/test_decision_feedback.py) | Defer versus dismissal, preservation of approved memory, migration, combined export, deduplication, and exclusion of raw tool arguments |
| OpenCode client guards | [task signals](../../gateway/opencode/task-signals.test.ts), [budget recovery](../../gateway/opencode/free-budget-fallback.test.ts) | Stable acknowledgment IDs, qualifying failure detection, helper isolation, and one free retry at the native cap |
| Public Harbor manifest | [harbor manifest](../../gateway/test_harbor_manifest.py) | Frozen release, IDs, selection rule, image digests and replay command; identical reference-pass and baseline-fail replays; refusal of a changed image digest before an injected task runner. Fixtures only; live Harbor replay remains separate. |
| Public Harbor replay | [harbor replay](../../gateway/test_harbor_replay.py) | Replays a pinned task twice in fresh disposable fixture directories, retains inputs, seeds, tool revisions, workspace hashes, verdicts and frozen replay commands, rejects changed digests before any attempt, and probes hidden answers, dummy host credentials and a loopback simulated paid endpoint for leaks or requests. The CLI refuses without `--trusted-local-fixtures` because supplied tests run with host permissions; temporary directories are not security isolation. Fixtures only; live Harbor containers remain separate. |
| Matched delivery harness | [delivery comparison harness](../../gateway/test_delivery_comparison_harness.py) | Default fixture execution across all eight scenarios, independent criteria and held-out checks, first-pass/retry/rejected and blocked/missing/timeout retention, accounting and path validation, opt-in evidence separation, command-runner environment isolation, and CLI private-output and refusal behavior. No inference, hosted call or service activation. |

The fixtures covering the previous broker exercise that historical code path. The separate native routing and paid-admission suites target the active LiteLLM design. A loopback fixture can establish request and state behavior without establishing upstream availability.

## Investigate Mini rendering

From the repository root, run the following with the pinned LiteLLM environment.
Use an absolute path to the installed or candidate binary.

```sh
python3 -B gateway/opencode/diagnose_mini.py --binary "$HOME/.local/bin/opencode" --rounds 2
```

When a synthetic Mini reply is missing in a normal CLI suite, look for
`MINI_FRAME` in that suite's output. The comparison command also
retains those counts in `frame` on failure. Compare `started_ms` (Unix time)
and `elapsed_ms` across runs. Turn 0 is startup. For each reply, counts cover
only bytes read while waiting for that turn. Compare marker hits before and
after ANSI removal, summaries before and after the last marker, and PTY
closure (`eof`) versus a timeout. `read_tail` preserves up to the last eight
nonempty PTY reads for the failed wait as `[elapsed_ms, byte_count]` pairs.
`cursor_queries` and `cursor_responses` count cursor-position requests answered
during the wait. Compare the last read time with `elapsed_ms` to tell whether
bytes were still arriving near the timeout or the PTY had gone quiet. Failed reply waits also
report `screen_reply_seen`: the fixture replays cursor-addressed PTY updates
and checks for the reply in screen cells, not just in the stripped byte stream.
A true value with zero `stripped_hits` points to a text-matcher discrepancy
(`screen-reply-without-text-match` in overlap reports). A false value only
means this limited replay did not see the reply; it does not prove a rendering
bug. Replay neither verifies the completed summary nor changes the verdict.
The report omits raw terminal contents.

Each round runs immediate and streamed replies separately, then launches both
clients together with independent local gateways. Each client checks two visible
answers and their summaries. The JSON rows contain timings, the CLI version,
terminal size and fixed diagnostic fields. Receipt and UI commit flags come from
failure traces only. The command keeps all failures and exits nonzero if any
session fails. A passing run cannot rule out an intermittent bug across whole
suites. No hosted credentials are needed.

To overlap two six-terminal checks once instead of running the Mini comparison
rounds, use the optional diagnostic:

```sh
python3 -B gateway/opencode/diagnose_mini.py --binary "$HOME/.local/bin/opencode" --overlap-suites
```

This starts two copies of `test_parallel_cli.py` together. Each runs four TUI
and two Mini sessions with its own local gateway and disposable home. The
command prints both suite rows with their elapsed times and all reported
session results, then one `summary` row with the elapsed time for the overlap
and failure rates for suites, sessions, and each mode. Rates are fractions of
reported results; unreported sessions are counted separately, not assumed to
have passed or failed. A rate is `null` when no results were reported.

For a failed Mini session, `failure` distinguishes a PTY deadline without a
matched marker, a screen reply without a text match, a matched marker without
a completed turn summary, and `no-capture` (no valid `MINI_FRAME`). The report infers `pty_stop` from EOF and
the 45-second wait recorded in the frame; a runner or worker timeout is not
evidence of a PTY deadline. The report keeps only redacted evidence,
including numeric frame counts and timing and a validated numeric `read_tail`
of recent PTY read times and byte counts, not raw terminal output or secrets.

Either suite failing still yields a nonzero exit, with no retries. This is a
local fixture diagnostic for [#47](https://github.com/gr3enarr0w/opencode-stack/issues/47); it does not establish the cause of missing
replies. A pass covers only these checks, not a complete `./test.sh --cli` run
alongside a live `./test.sh --integration` run.

## Check which deployment answered

A successful Auto response can come from a fallback. The native recovery scenario
in the CLI suite uses two synthetic credentials behind a disposable LiteLLM proxy.
It checks the ordered attempts and the gateway's `x-litellm-model-id` after a
401 and after restoring the primary. Both providers return the requested token.
The fixture supplies the known mapping between account and deployment.

After a manual login, an operator who already knows the expected deployment ID
from a trusted gateway configuration can opt into one potentially billable check.

```sh
python3 -B gateway/opencode/hosted_probe.py --endpoint "$OPENCODE_TEST_GATEWAY" \
  --model auto --key-env OPENCODE_TEST_KEY --expect-deployment "${EXPECTED_DEPLOYMENT_ID:?}"
```

The probe fails if the exact response or deployment ID is missing, ambiguous
or different. It does not force a route. A different selected deployment leaves
the intended account unverified. A deployment ID alone cannot attest to an
account when several credentials share a deployment or its mapping has changed.
The probe neither signs in nor changes routing state. Never revoke a real login
to exercise the regression.

## Recover an account after signing in

The profile launcher uses the configured operator and account together to group
routes. Use the same pair for every alias of a subscription and distinct pairs
for independent accounts. A credential reference must have one owner. This
assumes one account per upstream credential, including one ChatGPT OAuth store.
Shared or rotating identities behind another proxy cannot be verified this way.
The legacy static gateway has no such mapping.

The recovery map reads the full active `model_list` in
`runtime/profile-litellm.json`, not only rows generated with stack IDs. Rows
without a `stack.<account>.<alias>` ID remain active but unmapped: they are never
assigned to another account and cannot be probed or auto-restored. In particular,
a direct `anthropic/*` row with no gateway `api_key` is reported as a missing
direct credential. Native Claude Code sign-in cannot supply direct Anthropic
gateway credentials. A subscription-only user should run `claude auth status`,
sign in with `claude auth login` if needed, and use `claude` separately; for
the gateway route, use a permitted configured fallback. Do not assume native
sign-in will supply the gateway route.

The no-paid profile launcher registers a LiteLLM callback for credentialed
routes. A provider authentication failure blocks the account across aliases.
Configured fallbacks still run through LiteLLM. The callback adds no new routes
and never signs in. A caller credential error remains a caller error and does
not quarantine a provider account. Outages and rate limits do not block an
account. The private runtime directory holds availability and one-use challenge
state in SQLite. Keep this directory local to the gateway.

To inspect safe local status without a gateway key, network request or provider
credential access, run:

```sh
runtime/litellm-venv/bin/python -B recover_account.py --status [ALIAS]
```

It reports provider, alias, local state and guidance, never secrets, account IDs
or raw provider errors. `missing_direct_credential` means native Claude Code
sign-in cannot supply direct Anthropic gateway credentials; a subscription-only
user should run `claude auth status`, sign in with `claude auth login` if
needed, and use `claude` separately, while the gateway route needs a permitted
configured fallback.
`credential_rejected_or_expired` means only that account is blocked;
reauthenticate outside the gateway and use the exact-alias probe below.
`not_blocked` means no local credential block is recorded: a caller key failure
or a 429/5xx/timeout outage needs separate handling. `unmapped` is an active
route outside the recovery map and cannot be probed.

Local recovery is provider-specific. For ChatGPT, refresh the gateway credential
with the gateway venv and do not print the token:

```sh
runtime/litellm-venv/bin/python -c "from litellm.llms.chatgpt.authenticator import Authenticator; Authenticator().get_access_token()"
```

For Go, update the Go credential in macOS Keychain and reload the gateway. After
local recovery, check `recover_account.py --status` with
`runtime/litellm-venv/bin/python -B recover_account.py --status` and retry only
the affected account with `--direct` and its scoped Go alias:
`runtime/litellm-venv/bin/python -B recover_account.py --direct "$GO_ROUTE_ALIAS"`.

After signing in outside the service, run the following from the installed
gateway directory with the scoped OPENCODE_GATEWAY_KEY in the environment.
For an environment key change, reload the service with the new key first.
Use the chat alias Auto should select for a simple prompt.

```sh
runtime/litellm-venv/bin/python -B recover_account.py "$ROUTE_ALIAS"
```

`--direct` requests the exact mapped alias for both the isolated OpenCode client
and the gateway model instead of asking Auto to choose the route. Use it with the
scoped Go alias when recovering a Go account; it uses the same scoped gateway key
without key expansion, and unmapped routes remain refused. Direct probes still
require the same one-use challenge claim, exact response and expected deployment
ID.

Without `--direct`, this explicitly requests one synthetic OpenCode turn through
local LiteLLM Auto. It may consume subscription quota. The dedicated recovery probe accepts an
appended client suffix only to relay the exact trusted synthetic challenge; normal
chat traffic is not rewritten. The gateway must admit the matching
challenge once, then the client must receive the exact token and expected
deployment ID within two minutes. A second in-flight probe for the same account
is refused, even through another alias. A failed attempt releases the probe slot;
an abandoned attempt releases it on expiry after two minutes. Another failure
invalidates the attempt. A fallback, another tier, missing metadata or an active LiteLLM cooldown
leaves the account blocked. Wait for cooldown expiry before trying again.
A route Auto never selects cannot be verified by this check. Untracked aliases,
including direct Anthropic routes missing a gateway credential, are refused
without changing availability state.

The CLI regression uses the generated profile mapping, local provider and
classifier fixtures, real OpenCode and real LiteLLM. It checks the healthy
primary, rejection, unsuccessful probe, continued isolation, recovery and
the next ordinary Auto turn. It also checks an untracked direct Anthropic route:
its permitted fallback remains usable, exhaustion returns safe missing-credential
guidance instead of a raw provider error, and no account is blocked by it. It
shortens native cooldowns to one second. For hosted sign-off, use an already
affected mapped account after login, then verify an ordinary Auto turn. Never
revoke credentials to create a test.

### Rehearse on a healthy gateway

For an explicitly authorized live check, use the same command with
`--rehearse`. It creates a synthetic unavailable record in a separate
SQLite file. The live availability guard runs first. A real account block
therefore cannot be bypassed by a rehearsal. Other callers continue using
the normal availability database. The rehearsal sends one hosted request
and verifies the exact response and deployment through the same claim and
recovery path. Follow it with the ordinary hosted probe above using the
same expected ID. Both requests can consume quota. This verifies routing
and recovery handling without testing a real credential revocation.

Operators of an existing static gateway can bind a subset of single-owner
routes without changing their tiers. Assign each a unique LiteLLM
`model_info.id` of the form `stack.<opaque-account-id>.<alias>` and put
the corresponding model names and IDs in a private
`runtime/profile-litellm.json` model list. Keep the binding file and active
configuration synchronized. Set `STACK_RECOVERY_DIR` to that runtime
directory and register `account_recovery.guard` as a LiteLLM callback with
the gateway modules on the Python path. A local callback module can also
construct `Guard(Accounts(runtime))` directly. The offline audit only accepts the
standard `account_recovery.guard` callback name; a custom callback name fails
closed as unverified. Follow [manual evidence for custom recovery callbacks](../how-to/audit-auto.md#audit-existing-artifacts)
before accepting one. Preserve the existing admission checks and authorized
fallback policy. Back up the configuration, restart the service and compare the
visible model roster before probing.
