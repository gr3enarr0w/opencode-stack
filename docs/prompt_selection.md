# Prompt selection (PERS-713)

This change adds the smallest opt-in selection layer around the existing prompt-preparation plugin and bridge: [`gateway/prompt_selection.py`](../gateway/prompt_selection.py), offline regressions in [`gateway/test_prompt_selection.py`](../gateway/test_prompt_selection.py), and an isolated scenario in [`gateway/opencode/test_prompt_selection_integration.py`](../gateway/opencode/test_prompt_selection_integration.py). The ordinary profile [`gateway/opencode/opencode.json`](../gateway/opencode/opencode.json) is unchanged and still exposes no prompt-preparation plugin or `prepare_prompt` tool.

The production module is pure and offline. It never invokes a model, reads credentials, edits the tracked profile, escalates permissions, dispatches a child or performs a live assignment.

## Run

The default Python suite discovers the unit and fixture regressions:

```sh
python3 -B -m unittest discover -s gateway -p 'test_prompt_selection.py'
```

The isolated selection scenario is appended to the existing CLI regression flow without changing prior scenario order or options:

```sh
python3 -B gateway/opencode/test_prompt_selection_integration.py
```

Node is required for the local plugin fixture; both tests fail explicitly if `node` is unavailable instead of skipping. Every case uses temporary directories, a synthetic executable, a temporary `agent_prompt` fixture module, or a local Node fixture. They make no network or hosted-provider calls and change no user state or installed profile.

## Implemented selection contract

| Acceptance area | Implementation and fixture checks | Boundary |
| --- | --- | --- |
| Opt-in selection decisions | `decide_selection` / `should_prepare` choose from current user text only: explicit skip wins, explicit preparation wins over routine bypass conditions including edits, already-supplied answers/plans and incidental prompt mentions, materially complex example/dependency requests may prepare unless preparation is skipped, and clear edits/direct requests bypass. Unavailable or denied preparation always bypasses without retry, alternate route or escalation, even for an explicit preparation request. `SelectionDecision.outcome_code` is only `bypass` or `attempted`. | The production helper is deterministic text classification, not a new inference call. The existing plugin description fixture checks the actual opt-in wording and precedence semantics; hosted model selection is not established here. |
| Exact task text and orchestration separation | `separate_task` returns the exact original request fields (`id`, `user_text`, `project_overrides`) and keeps orchestration instructions separate. It exposes exact `task_boundaries` (`only` sentences) and `mandatory_requirements` (`must` sentences) from user text and explicit overrides without rewriting either. Unknown or malformed orchestration fields are rejected before preparation. | This covers the local schema/separation path and existing plugin/bridge exact-text rejection; there is no hosted orchestrator prompt integration in this checkout. |
| Redacted outcome taxonomy | `classify_outcome` maps existing plugin/bridge outcomes to only `bypass`, `attempted`, `clarification`, `withheld`, `legacy response`, `fallback`, `applied`, or `interrupted`. `RedactedOutcomeLog` stores only fixed code/failure counters. Verification tests scan snapshots for leaked task text, identifiers, overrides, secret markers and generated reasons. | These are local redacted outcomes; no production telemetry destination or live store is configured. |
| Exhausted review versus service failure | `classify_outcome` records `failure_kind="exhausted_review"` as `withheld` with that distinct failure kind and `service_failure` as `fallback` with its own kind. Existing fallback reasons are categorized without echoing them. | The real graph does not emit a production exhausted-review signal in this checkout; the distinction is exercised with explicit fixture inputs and fixed bridge/plugin reasons. |
| No unverified application claim | Guidance without a verified application remains `attempted`; `applied` is returned only when the caller supplies verified application and the result still preserves original request, overrides, grounded advice scope, format guidance and sequencing guidance. Tampered overrides or expanded boundaries are `withheld` even with a verification flag. | The fixture never proves real model compliance with guidance. `applied` requires an explicit caller verification assertion. |
| Guidance preservation and one handoff | `advice_violations` rejects dropped project overrides, expanded/ungrounded constraints, boundaries or criteria, weakened mandatory criteria and contradictory boundaries using fixed categories. `build_handoff` preserves exact original text, scope, format guidance, sequencing guidance and a deep copy of permissions. `SelectionHandoff` prepares once per revision ID+content, dispatches once, marks the attempt before invoking the child so a missing or raised result is never retried, requires the child result before acceptance, dedupes resume/replay, and rejects reused IDs with changed content. | This is a local one-owner ledger fixture, not installed OpenCode parent/child dispatch. No duplicate execution or repeated preparation is asserted across the ledger and plugin receipt paths. |
| Reversible activation and rollback | `selection_activation` / `activate_selection` add only the prompt-preparation plugin entry to a supplied isolated config, pin absolute graph Python, bridge, state directory and timeout, require an env-reference scoped gateway credential, and preserve providers, permissions, agents, instructions and existing plugins. `disable_selection` removes only that candidate and refuses drifted settings; `rollback_selection` verifies candidate absence, preserved settings, custom choices, permissions and optional ordinary-execution callback. | Activation mutates no tracked or installed profile and reads no credential environment variable. Rollback ordinary execution is a fixture callback; installed OpenCode ordinary execution after rollback remains covered only by the separate existing CLI/manual probes when available. |
| Existing plugin/bridge behavior and fixture evidence | The pre-existing acceptance fixtures remain and still cover opt-in exposure, exact request preservation, bridge guidance example/dependency delivery, replay without repeat, clarification/redaction, fallback/timeout/malformed/service failure, cancellation/interruption/reconciliation and profile/options/config immutability. The new isolated scenario exercises activation, bridge guidance once, one ledger handoff, redacted outcomes and rollback in temporary state. | Existing plugin outcomes (`draft`, `clarify`, `fallback-original`, `cancelled`, `rejected`, `reconcile`) are unchanged; the new selection layer maps them without replacing them. |

## Limitations and verification separation

These are local fixture results only. They do not establish real `agent_prompt` graph availability, model quality or autonomous model selection, real guidance application, installed OpenCode parent/child dispatch, a live-service check, hosted traffic or a production activation decision.

- The real #399 graph package and agent-prompt guidance PR #313 are not vendored. Bridge tests use a temporary fixture package and bridge version negotiation is exercised locally.
- The ordinary OpenCode profile is intentionally untouched. No user or installed machine configuration is activated or rolled back by these tests.
- Permission denial itself is enforced by OpenCode, not by these helpers. Existing CLI/manual probes remain the place for installed denial, ordinary execution after rollback and live handoff observation.
- Any hosted or live verification requires explicit authorization and must record the actual binary, services, simulated dependencies and unverified cases per [`verification.md`](reference/verification.md). See [`prompt-preparation.md`](reference/prompt-preparation.md) and [`prompt-preparation-acceptance.md`](prompt-preparation-acceptance.md) for the existing contract and manually observed limits.
