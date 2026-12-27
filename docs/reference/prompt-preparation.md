# Prompt preparation

Design for review after #379 and #380. Implementation requires a separate decision. No production adapter exists or is approved by this document before [#385](https://github.com/gr3enarr0w/opencode-stack/issues/385) supplies measured evidence. Keep the current flow unless assignment errors are measured and justify a change. OpenCode alone owns conversation, permissions, execution (including delegation), recovery and acceptance. Preparation supplies advice, never a dispatch, approval or verdict.

## Options and boundaries

| Option | Status | Implementation boundary if approved |
| --- | --- | --- |
| Native template (first choice) | Default; use the existing turn | Add a checklist to the default orchestrator instructions described in [development agents](../how-to/development-agents.md). No extra inference, plugin, service or change to project-defined roles. The fields below guide composition, not a required wire exchange. |
| Preparation-only adapter | Not implemented; only with measured template gaps and #385 evidence | An explicitly invoked, local, side-effect-free formatter and strict validator at that same point. Take only the request below; return data to the caller. No graph imports, model calls, tools, session access or dispatch hooks. Leave [routing](routing.md) and [native dispatch](../../gateway/opencode/dispatch.py) unchanged. |
| Full A2A handoff | Rejected for preparation | Do not register an executor, send a task or interpret a final answer as a draft. A real handoff would require a separate execution ownership decision, not an adapter flag or fallback. |

From the parent review of `agent-prompt` at `0daa736`: the A2A entry runs `core/graph.py` through `final_response`. Clarification can bypass delegation, but other paths can delegate and record evaluation. Exhausted preflight can still proceed with the best attempt; it is not an acceptance gate.

Treat the graph and `core/nodes/route.py`, `core/nodes/generate.py` and `core/nodes/pre_flight_eval.py` as outside the adapter boundary. Before considering reuse, trace graph initialization and evaluation storage, routing and generation provider clients and credentials, preflight retries, and logging of inputs, drafts and scores through transitive dependencies. The findings above do not establish that individual imports are pure. Require no new credential, external transfer, delegated action, persistent storage, memory write or prompt logging by default. Do not introduce a second model router.

## Proposed contract

OpenCode retains the exact user text and applicable project overrides as authoritative inputs. Pass only the current task and relevant explicit overrides, not conversation history or repository contents. The caller assigns an opaque ID per task revision and reuses it for duplicate deliveries. An answer creates a new revision and a new ID.

Request:

```json
{
  "id": "task-7-r1",
  "user_text": "Fix the broken link in README.md. Change only that file. The link must resolve locally.",
  "project_overrides": ["Use relative links."]
}
```

Response:

```json
{
  "id": "task-7-r1",
  "intent": "Fix the broken link in README.md.",
  "material_missing_information": [],
  "constraints": ["Use relative links."],
  "assumptions": [],
  "task_boundaries": ["Change only that file."],
  "acceptance_criteria": ["The link must resolve locally."]
}
```

| Field | Type | Rule |
| --- | --- | --- |
| `id` | nonempty string | Same opaque ID on request and response; reuse for duplicate deliveries of one revision |
| `user_text` | nonempty string | Exact current task text; preserved as authoritative |
| `project_overrides` | array of nonempty strings | Only explicit applicable overrides; preserved, empty array allowed |
| `intent` | nonempty string | Advice only; never replaces `user_text` |
| `material_missing_information` | array of nonempty strings | Any entry pauses for clarification; empty array allowed |
| `constraints` | array of nonempty strings | Preserves explicit project overrides; empty array allowed |
| `assumptions` | array of nonempty strings | Tentative advice, not authorization; empty array allowed |
| `task_boundaries` | array of nonempty strings | Preserves explicit scope; empty array allowed |
| `acceptance_criteria` | array of nonempty strings | Preserves explicit success conditions; empty array allowed |

Require exactly the shown fields and types, matching ID, nonempty strings and arrays of nonempty strings (empty arrays allowed). Extra fields such as conversation history, repository contents or a final answer are invalid. Keep the original alongside the draft; never substitute the summary for it. Reject conflicting or expanded scope, weakened criteria and invented requirements. Assumptions are tentative, not authorization.

If missing information or a conflict changes what may be done or how success is judged, pause for OpenCode clarification through [#381](https://github.com/gr3enarr0w/opencode-stack/issues/381). No adapter conversation or dispatch happens while blocked. An answer creates a new revision with a new task ID.

## Fallback and one-owner examples

These are contract scenarios, not production outcomes or installed acceptance evidence.

- **Fallback example:** For `task-7-r1`, preparation times out or returns a scope-expanding draft such as `task_boundaries: ["Change README.md and CHANGELOG.md."]`. OpenCode discards the draft and keeps the exact original request and override. It continues with the unchanged original only if the task is independently clear and authorized; otherwise it clarifies through #381 or stops. It never substitutes the draft, widens scope or retries through another route.
- **One-owner example:** For one permitted single-assignment revision, OpenCode makes at most one decision per revision and rechecks permission immediately before dispatch. Duplicate delivery of `task-7-r1` and a late reply after fallback are ignored. OpenCode remains the sole execution owner and performs exactly one dispatch, even after fallback. Parent acceptance is recorded only after the actual child result returns; draft IDs and adapter replies never stand in for that result.
- **Blocked or denied example:** While clarification is pending, or when execution is cancelled or denied, there are zero dispatches. If dispatch status is uncertain, use existing recovery and reconcile; never resubmit.

## Verification before adoption

Compare unchanged, template and (only if warranted) adapter flows on the same local fixtures. Score lost constraints, unsupported additions, missed and unnecessary clarifications, acceptance coverage, latency and extra calls. Prefer the smallest option that fixes demonstrated failures without regressions.

- Test malformed, incomplete, mismatched and scope-expanding results and timeout. Discard the draft; use the unchanged original and overrides only if independently clear and authorized. Otherwise clarify or stop. Never retry through another route.
- Race duplicate and late replies against fallback, cancellation and denial. OpenCode consumes at most one decision per revision, ignores stale replies and rechecks permission before dispatch. Cancellation or denied execution means zero dispatches; uncertain dispatch status goes to existing recovery, never resubmission.
- Extend [installed delegation checks](../../gateway/opencode/test_delegation_integration.py) under `./test.sh --cli` using isolated state and synthetic providers per [verification](verification.md). Observe one OpenCode parent, exactly one child for a permitted single-assignment case even on duplicate delivery or fallback, none while blocked or denied, and parent acceptance only after the child result. Check actual child starts and final output, not just draft IDs. Assert preserved overrides, no extra inference, external traffic, memory writes or second executor. These are proposed checks, not installed evidence.

## Executable contract examples

[Prompt-preparation feedback examples](../../gateway/opencode/test_prompt_preparation_feedback.py) are local, deterministic reference examples for the request and result contract, scope and override preservation, clarification revisions, fallback, duplicate and late replies, cancellation, denial, uncertain dispatch recovery, one-owner dispatch and parent acceptance. They run in the default offline suite and implement no production adapter. They establish no model quality, hosted result, external traffic, installed OpenCode behavior or live acceptance evidence.
