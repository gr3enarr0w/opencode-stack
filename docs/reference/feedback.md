# Engram feedback and telemetry

The memory plugin uses the gateway Python environment when present, with the macOS framework Python 3.12 as fallback. Set `OPENCODE_STACK_MEMORY_PYTHON` to an absolute interpreter path to override it. Engram must be installed at `~/.local/bin/engram`.

Reviewed labels, local storage, and task outcome fields. See the [reference index](../reference.md) for related sections.

## Engram feedback and context

| Export `decision_task` | Version | Stored judgment and context |
| --- | ---: | --- |
| `preference_review` | 1 for Approve and Reject, 2 for explicit Defer | Reviewed proposal, sanitized evidence, category and review type, project identifier, Strands choice, and review timestamp |
| `route_review` | 1 | Observed deployment, effort and tier when recorded, outcome, task class, and explicit review |
| `tool_review` | 1 | Observed allowed tool name, and target only when allowed, outcome, task class, and explicit review |
| `skill_review` | 1 | Observed curated skill name, outcome, task class, and explicit review |

Each export entry has a decision type and version plus its review. Route, tool, and skill reviews require explicit feedback through the form and omit prompts, raw tool arguments, tool output, and task or session identifiers. An outcome in an observation describes what the instrumentation saw. The person’s Approve, Reject, or Defer is the training judgment. Dismissing the form or letting it expire creates no label. Deferring a proposed replacement keeps the current approved memory. The export is private local JSONL and requires a new destination file. [Export implementation](../../gateway/opencode/plugins/engram-memory/memory.py) · [Observed decisions](../../gateway/opencode/plugins/engram-memory/decision_feedback.py)

## Preference review

Local memory starts empty. OpenCode proposes standing instructions and recurring corrections with a short evidence summary. Strands screens the proposal and compares it with active project and global rules by meaning. The review form shows the proposed and existing rules with their scopes. Recall uses Strands to find relevant paraphrases and includes local preferences as a fallback when semantic matching is unavailable. Current user instructions take precedence over project rules, followed by global rules.

- **Keep current rules** records a rejection of the proposed change.
- **Replace the listed rules** saves the proposal and retires the listed rules from recall when they share its scope. Retired notes remain in local history.
- **Save the narrower rule** keeps the existing rules and saves an exception under a separate topic. When narrowing a global proposal to a project, the form offers **Save for this project only**.
- **Defer** records the decision and preserves the approved rules. Dismissal, timeout, and Strands uncertainty preserve the approved rules without adding a label.

Conflict exports identify the chosen action in `review_type`, using `conflict_keep`, `conflict_replace`, `conflict_narrow`, or `conflict_defer`. The evidence field holds a sanitized summary. The plugin sends only the material needed for each decision to the loopback Strands service and screens proposals for common credential patterns before making a request.

DCP runs in automatic mode and allows model-initiated compression. OpenCode’s native auto-compaction remains available. Sprint handoffs preserve milestone notes and a native checkpoint. The free `free-repo-reader` helper uses read, glob, and grep on the pinned Muse route. The shell output preview limit is 1,000 lines or 32 KiB.

## Local telemetry fields

| Store | Record details |
| --- | --- |
| `~/.engram/opencode-policy/policy.sqlite3` | Preference labels and scoped Engram policy. An explicit deferral creates a label without changing the note. |
| `~/.engram/opencode-policy/decisions.sqlite3` | Explicit review labels for observed routes, tools, and skills, with a local deduplication receipt. |
| `~/.engram/opencode-policy/engram/` | Local Engram memory state. |
| `${XDG_STATE_HOME:-~/.local/state}/opencode/routing/outcomes.jsonl` | OpenCode-side task outcomes for local troubleshooting. |
| `~/.config/rex/gateway/runtime/work-task-usage.jsonl` | Gateway-side deployment, effort, tier, usage, cost, and fallback observations. This ledger contains task identifiers for local correlation. |

The decision export uses `review` values `approve`, `reject`, and `defer`. The task classes are `debug`, `feature`, `planning`, `review`, `documentation`, `testing`, and `other`. `tool_target` is present only for a supported target from the configured allowlist. The exported decision rows use a local pseudonymous project identifier. [Feedback schema and allowlists](../../gateway/opencode/plugins/engram-memory/decision_feedback.py) · [Routing metering](routing.md#current-mac-example-spend-and-usage)
