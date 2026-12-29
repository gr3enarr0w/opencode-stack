# GSD wave adapter

Isolated adapter for routing phased GSD plans through the existing Orchestrator and scoped workers. It relates to roadmap [#19](https://github.com/gr3enarr0w/opencode-stack/issues/19) and requires [#186](https://github.com/gr3enarr0w/opencode-stack/issues/186). It is a pure Python contract, not a new agent loop, service, model route or permission grant.

## Status

- Implemented in [`gateway/gsd_waves.py`](../gateway/gsd_waves.py) with isolated fixture regressions in [`gateway/test_gsd_waves.py`](../gateway/test_gsd_waves.py) and a dedicated native OpenCode CLI scenario in [`gateway/opencode/test_gsd_waves_integration.py`](../gateway/opencode/test_gsd_waves_integration.py).
- All three paths are registered in [`gateway/tooling_changes.py`](../gateway/tooling_changes.py), and the integration scenario is selected by [`gateway/opencode/cli_regressions.py`](../gateway/opencode/cli_regressions.py). A change to any of them selects the existing CLI regression suite under `./test.sh --changed`; the default suite discovers the fixture tests, while `./test.sh --cli` runs the dedicated native scenario.
- Not wired into the generated Orchestrator profile, an OpenCode plugin/config or an installed session. The dedicated scenario invokes the adapter directly against the native dispatcher in disposable state; do not treat its existence or the fixture tests as activation of #19.

## Interface for Orchestrator

The adapter never runs a model or command, edits files, grants permissions or delegates on its own. The caller (Orchestrator or an integrating tool) supplies approved scope and evidence and remains responsible for actual delegation, review, operator decisions and final reporting. All validation failures raise `ValueError`.

| Function | Contract |
| --- | --- |
| `translate_plan(phased_plan, approved)` | Validate a plan and return bounded task dictionaries. `phased_plan` has `phases` (required) and optional `requirements` (ID-to-text mapping or `[{id, text, source?}]`). Each phase has `id` and nonempty `tasks`; each task has `id`, `objective`, at least one literal `source_requirements` or resolved `requirements`, at least one `reads`/`writes` path, nonempty `checks` (or `criteria`), optional `depends_on`, `commands`, `decisions`, `evidence`, `prerequisites`, `expected_result`, `worker`. Every read/write path must be in `approved`. Returned fields: `id`, `phase`, `objective`, `source_requirements`, `requirement_ids`, `reads`, `writes`, `depends_on`, `checks`, `criteria`, `commands`, `decisions`, `evidence`, `prerequisites`, `expected_result`, `worker`. Reuses readiness validation for approved scope, duplicates, cycles and conflicts. |
| `resource_plan(tasks)` | Return only `id`, `reads`, `writes`, `depends_on` for existing readiness, planning and dispatch helpers. |
| `worker_for(task)` | Return the scoped worker (`stack-developer`, `stack-tester` or `stack-reviewer`); explicit `stack-orchestrator` and invalid combinations are rejected. Defaults: commands -> tester, writes -> developer, otherwise reviewer. Reviewer is read-only; developer cannot run commands. |
| `bounded_brief(task, approved)` | Validate and return the compact child brief (`objective`, `paths`, `decisions`, `evidence`, `prerequisites`, `expected_result`) through existing child-brief and role contracts. Developer paths are writes; tester paths are writes or reads with approved commands validated; reviewer paths are reads only. |
| `permission_roles(developer_files, editable_tests, checks)` | Build existing Auto permission roles and validate them with `assert_worker_boundaries`. Returns `stack-orchestrator`, `stack-developer`, `stack-tester` and `stack-reviewer`. |
| `assert_worker_boundaries(roles)` | Require exactly those four roles, model `local-gateway/auto`, leading wildcard deny, orchestrator delegation only to the three scoped workers with no edit/shell, no worker subagent grants, developer no shell, reviewer read-only with only reviewed-diff shell on read paths, and tester shell only for the existing diff checks or an approved read-only Python test path. |
| `planning_state(tasks)` | Return an existing `DispatchState` with one `Decision` per task ID. |
| `planning_event(state, task_id, kind, reason, evidence, tasks, approved, accepted=(), running=())` | Apply one existing planning transition using `EventKind` or its string name. Recognized planning events route through `apply_planning_dispatch`; routine `unrelated` events return the same state with no actions. Reassessment and fresh-routing actions are returned without selecting a model or tier. The caller still invokes any planner/operator path and applies returned actions. |
| `waves(tasks, approved)` | Return readiness-gated waves as tuples of task IDs using existing dispatch decomposition. Independent nondependent tasks share a wave; conflicting writes and unmet dependencies serialize. |
| `dispatch_waves(project, tasks, approved, gateway_alias=None, gate=None, *, journal=None, owner=None)` | Delegate to the existing native dispatcher (`gateway/opencode/dispatch.py`) and return its accepted task set. Only developer or read-only reviewer tasks are accepted; tasks with commands or tester workers are rejected before launch. |
| `targeted_repair(task, failed_checks, *, attempt=1)` | Return a deep copy of one failed task with identical scope and one bounded repair (`attempt` must be 1). Adds `repair_attempt` and `repair_gaps` entries named `criterion:<check>`. Failed checks must belong to the task's check text. |
| `repair_from_outcome(task, outcome)` | Derive a targeted repair only for `status: "failed"` using `failed_checks` or failed entries in `checks`. Denials, non-failed statuses, missing failed-check evidence and attempts beyond one raise. Denied commands are never retried. |
| `summarize_outcomes(tasks, outcomes)` | Summarize supplied outcomes without executing checks or erasing accepted work. Statuses are `accepted`, `failed`, `denied`, `blocked`, `cancelled`, `pending`; omitted tasks are `pending`, and pending tasks with unmet accepted prerequisites become `blocked` with `reason: "dependency:<id>"`. Accepted tasks require accepted prerequisites. Returns overall `status`, status lists, `preserved`, `repair_candidates` (failed only), `counts` and per-task `tasks`. |

### Plan and role details

`translate_plan` requires `approved` as a set or frozenset of exact relative paths; strings, lists, duplicates, unknown requirements, missing checks and out-of-scope or protected paths are rejected. A task with `commands` is treated as executable checks and must pass the same permission validation as `permission_roles`; a tester task cannot edit the script it runs. Returned tasks remain dictionaries compatible with existing readiness, brief and dispatch helpers.

The scoped roles are exactly `stack-orchestrator`, `stack-developer`, `stack-tester` and `stack-reviewer`. `stack-orchestrator` may delegate only to the other three and has no edit or shell grants. Workers cannot delegate further, preventing nested coordinator loops. Roles use the existing `local-gateway/auto` model; no new model, provider or tier policy is introduced.

## Automated evidence and remaining gaps

Fixture tests cover plan translation and rejection, role boundaries and denied commands, forged wildcard/action grants, escalation and scoped return through `dispatch_planning`, fan-out/join with mocked dispatch delivery and acceptance, conflicting-write serialization, partial success after failed/denied tasks, blocked dependents, one targeted repair and refusal to retry a denial. The native dispatcher fixture also checks one failed-check repair followed by re-verification and a denial that stops without retry. A regression asserts that `gateway/gsd_waves.py`, `gateway/test_gsd_waves.py` and `gateway/opencode/test_gsd_waves_integration.py` are registered in `gateway/tooling_changes.py`.

The dedicated native CLI scenario runs the supplied OpenCode binary in a disposable HOME/XDG tree, project and loopback fixture provider. It invokes `dispatch_waves` with a two-producer wave and a dependent reviewer wave, proves the producers overlap, checks the verifier reads every assigned path and accepts only matching fixture files, and asserts the final accepted set and gate order. It never touches personal configuration, credentials or hosted providers.

Remaining gaps:

- No Orchestrator tool, plugin or generated profile wiring invokes the adapter from an installed session. The dedicated scenario invokes the adapter directly through the existing native dispatcher; registration alone does not activate an installed Orchestrator.
- `dispatch_waves` covers developer and read-only reviewer tasks only; tester command tasks are rejected rather than dispatched.
- Outcome summaries, check results, reviews and dispatch delivery are fixture-supplied. The native scenario proves the adapter-to-dispatcher-to-CLI boundary with a loopback model, but it cannot prove live model behavior, real shell-test execution or hosted-provider acceptance adjudication.
- A separate live installed-profile check in a disposable checkout with recorded OpenCode version and isolated state remains required before making an activation claim. Local verification commands are `python3 -B gateway/opencode/test_gsd_waves_integration.py --binary /path/to/opencode`, `./test.sh --changed main` and `./test.sh --cli`; no live-service, hosted-provider or activation claim is made here.
