# Prompt preparation

Design for review after #379 and #380. Implementation requires a separate decision. No production adapter exists or is approved by this document before [#385](https://github.com/gr3enarr0w/opencode-stack/issues/385) supplies measured evidence. Keep the current flow unless assignment errors are measured and justify a change. Issue #400 adds an isolated, explicitly configured candidate integration for evaluation only; it is absent from the ordinary profile and makes no production change. OpenCode alone owns conversation, permissions, execution (including delegation), recovery and acceptance. Preparation supplies advice, never a dispatch, approval or verdict.

## Options and boundaries

| Option | Status | Implementation boundary if approved |
| --- | --- | --- |
| Native template (first choice) | Default; use the existing turn | Add a checklist to the default orchestrator instructions described in [development agents](../how-to/development-agents.md). No extra inference, plugin, service or change to project-defined roles. The fields below guide composition, not a required wire exchange. |
| Preparation-only adapter | Isolated candidate only (#400); no production adapter before measured template gaps and #385 evidence | An explicitly invoked, local, side-effect-free formatter and strict validator at that same point. Take only the request below; return data to the caller. No graph imports, model calls, tools, session access or dispatch hooks. Leave [routing](routing.md) and [native dispatch](../../gateway/opencode/dispatch.py) unchanged. The #400 candidate plugin is opt-in through an isolated profile only; see below. |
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

## Isolated candidate integration (#400)

The candidate plugin lives at `gateway/opencode/plugins/prompt-preparation/` and is **not** listed in the ordinary [`gateway/opencode/opencode.json`](../../gateway/opencode/opencode.json) profile. An isolated candidate config opts in by adding that plugin and configuring an absolute local executable implementing the preparation interface. Without an absolute configured executable the plugin registers no tool; it installs no prompt, context or event hooks and never invokes preparation automatically. The orchestrator chooses whether to call its explicit `prepare_prompt` tool.

```json
{
  "plugins": [
    {
      "package": "/absolute/path/to/gateway/opencode/plugins/prompt-preparation",
      "options": {
        "executable": "/absolute/path/to/configured-preparation-executable",
        "arguments": ["--stdin-json"],
        "stateDir": "/absolute/path/to/isolated/candidate/state",
        "timeoutMs": 15000
      }
    }
  ]
}
```

The executable may also be supplied through `OPENCODE_PROMPT_PREPARATION_EXECUTABLE`, with optional `OPENCODE_PROMPT_PREPARATION_STATE_DIR` and `OPENCODE_PROMPT_PREPARATION_TIMEOUT_MS`; explicit plugin options take precedence. The configured executable receives exactly one request JSON object on stdin, with no conversation history or repository contents, and writes exactly one result JSON object on stdout with exit status 0. The plugin passes the configured `cwd` or the session project directory as the child working directory, bounds stdout/stderr size and timeout, and never forwards arbitrary command output to the model.

### Graph runner for #399

To call the real #399 `agent-prompt` preparation package, configure the candidate plugin to launch the shipped bridge with an explicitly selected isolated graph Python environment that contains `agent_prompt`. There is no ambient, production or system-Python default:

```json
{
  "plugins": [
    {
      "package": "/absolute/path/to/gateway/opencode/plugins/prompt-preparation",
      "options": {
        "executable": "/absolute/path/to/isolated-agent-prompt-venv/bin/python",
        "arguments": ["-I", "/absolute/path/to/gateway/prompt_preparation_bridge.py"],
        "stateDir": "/absolute/path/to/isolated/candidate/state",
        "timeoutMs": 120000
      }
    }
  ]
}
```

Set `timeoutMs` above the runner's 95-second graph session bound. [`gateway/prompt_preparation_bridge.py`](../../gateway/prompt_preparation_bridge.py) reads one bounded request JSON object from stdin and calls `from agent_prompt.core.preparation import PreparationSession; result = PreparationSession(timeout_seconds=95).prepare(request)`. It writes only the validated `result.response` JSON object on stdout for status `prepared` or `clarify`, preserving the request ID. Other statuses, malformed or duplicate-key input, invalid or mismatched responses, graph errors and any graph logging or output fail closed with a fixed non-secret error on stderr and no stdout. The runner removes working-directory and script-directory imports, rejects command-line arguments, disables dotenv and tracing, isolates HOME/XDG/memory paths and logging under a disposable directory, and never dispatches, edits, grants permission or weakens the plugin validator.

The tool result preserves `original` (the exact request) alongside the candidate decision. Outcomes are:

| Outcome | Meaning |
| --- | --- |
| `draft` | Validated advice with no material missing information and no authority violation; `advice` is present and the original stays authoritative. |
| `clarify` | Validated advice with nonempty `material_missing_information`; pause for OpenCode clarification and use a new revision ID after the answer. |
| `fallback-original` | Timeout, invalid/malformed result, expanded/conflicting/weakened instruction or unavailable executable; `advice` is null and only the unchanged original is preserved. Continue only if the original is independently clear and authorized; otherwise clarify or stop. |
| `cancelled` | The call was aborted before or during execution; zero dispatch or edits occurred. |
| `rejected` | Malformed request, or a reused task revision ID whose input digest changed. No executable call occurs. |
| `reconcile` | A pending, corrupt or interrupted durable receipt exists. Do not resubmit, retry through another route or dispatch until that receipt is reconciled. |

A private candidate state directory stores one durable receipt per opaque task revision ID, binding it to the SHA-256 input digest and terminal decision. Duplicate delivery of identical content returns the recorded terminal decision (`duplicate: true`) without invoking the executable again, even across session resume. A pending receipt is written before execution and replaced atomically with the terminal receipt afterward. Reusing an ID with changed content, a partial/corrupt write, or a killed/interrupted call requires explicit reconciliation before retry; interrupted calls are never resubmitted automatically. Rejected generated instructions are reported only by violation category, so discarded draft text is not returned to the model as apparent advice. Assumptions are tentative and conflicting assumptions do not authorize action.

### Candidate verification and current gaps

Offline checks in [`gateway/test_prompt_preparation.py`](../../gateway/test_prompt_preparation.py) run a deterministic local executable fixture (`gateway/prompt_preparation_fixture.py`) and the Node plugin contract suite (`gateway/opencode/plugins/prompt-preparation/index.test.ts`). They cover the request/result schema, exact permissions and grounding, scope/override preservation, clarifying revisions, duplicate and concurrent delivery, contradictory/invalid/timeout fallback, late-reply rejection, cancellation, blocked clarification, durable receipts and interrupted-write reconciliation. [`gateway/test_prompt_preparation_bridge.py`](../../gateway/test_prompt_preparation_bridge.py) exercises the graph runner with a fixture `agent_prompt` module only: accepted statuses, strict stdin/result validation, duplicate keys and size bounds, fixed non-secret failures, rejected graph output/logging, cwd import exclusion, and isolated paths, dotenv, tracing, memory and environment flags.

The CLI fixture [`gateway/prompt_preparation_cli.py`](../../gateway/prompt_preparation_cli.py) uses a disposable HOME/config/state and synthetic loopback provider to observe real OpenCode `run` turns. It keeps separate unscored controls: an ordinary profile that exposes no tool and never invokes the executable, and an isolated candidate profile that invokes the configured executable through `prepare_prompt`. It also asserts duplicate delivery calls the executable once, contradictory/invalid/timeout results fall back with no leaked instructions, clarification pauses, a denied write leaves no file, exactly one write occurs for one permitted revision, and a killed pending run returns `reconcile` on retry without resubmission. It is wired into `gateway/opencode/cli_regressions.py` and runs under `./test.sh --cli`.

Current gaps: this repository does not vendor the real #399 `agent-prompt` package, so bridge tests use a fixture module and the CLI fixture uses the local executable stand-in. Configure the candidate plugin to the isolated operator-configured graph Python environment and bridge path above to establish a genuine graph invocation, and record graph-vs-bypass unscored controls only when that executable is available. These checks establish no model quality, hosted traffic, installed acceptance evidence or live #385 decision. The full installed delegation and one-child acceptance check described above remains proposed.

## Executable contract examples

[Prompt-preparation feedback examples](../../gateway/opencode/test_prompt_preparation_feedback.py) are local, deterministic reference examples for the request and result contract, scope and override preservation, clarification revisions, fallback, duplicate and late replies, cancellation, denial, uncertain dispatch recovery, one-owner dispatch and parent acceptance. They run in the default offline suite and implement no production adapter. They establish no model quality, hosted result, external traffic, installed OpenCode behavior or live acceptance evidence.
