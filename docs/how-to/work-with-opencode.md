# Run a task, attach a file, and preserve context

Use the installed OpenCode client on a repository you can access. Keep `local-gateway/auto` unless the workflow explicitly requires another approved route.

## Run an ordinary task and examine the selected route

Open OpenCode inside the target repository with `local-gateway/auto`. Include the file or behavior at issue and an observable acceptance check. For example, ask it to inspect a failing test, make a scoped repair, rerun that same check, and report what passed. A repeated failed check after an observed repair or repeated tool failures can qualify for escalation. The router still enforces model availability, eligibility, and budget. Repeating a request solely to force an upgrade provides no evidence that the original task needed it.

For an authorized task, use these installed private files when diagnosing routing:

- `~/.config/rex/gateway/runtime/work-task-usage.jsonl` shows the classified tier, actual deployment, token usage, and a gateway charge when available.
- `${XDG_STATE_HOME:-~/.local/state}/opencode/routing/outcomes.jsonl` records OpenCode outcome metadata.

Compare entries for the same task UUID. An upgrade candidate, a confirmed provider failure, and an actual charged deployment answer separate questions. Keep the files local. Use PostgreSQL-backed LiteLLM spend records when checking budget enforcement and the EnMaaS dashboard when reconciling account charges.

## Select a skill and check permissions

Ask for the specific workflow you need, such as a code review or browser test. Let the session choose from the [approved skill catalog](../../gateway/opencode/upstream-skills/catalog.json). If selection is unclear, identify the approved skill by name and inspect what the session loaded. Use the active rules in `~/.config/opencode/opencode.json` to diagnose grants or denials. Before a new session, `python3 gateway/opencode/auto_scope.py --project "$project"` reports only explicit ordinary Auto rules with paths redacted; see [the scope preflight](development-agents.md#inspect-ordinary-auto-permission-scope-without-starting-a-session). For a config change, compare the active rules with the [tracked OpenCode template](../../gateway/opencode/opencode.json) and test from a new session. A skill can guide a task only within the configured tool permissions and the user's authorization. See the [curated skill instructions](../../gateway/opencode/skill-usage.md).

## Carry a sprint across compaction

At a milestone, ask OpenCode to record the objective, acceptance criteria, decisions, test commands and results, open issues, and the immediate next action in the sprint note. Update the note before asking for compression. The normal location is `${XDG_STATE_HOME:-~/.local/state}/opencode/sprint-handoffs/`.

When continuing work, ask the agent to read the note and verify the next action against the current code. DCP can compress the active context and OpenCode's native auto-compaction remains available as a fallback. Keep the note outside version control and leave raw logs and secrets in their original protected locations. See the [sprint instructions](../../gateway/opencode/sprint-instructions.md).

## Send an image with the normal model

Run OpenCode from your project directory and attach the image with the CLI:

```sh
opencode run --model local-gateway/auto --file screenshot.png -- "Describe the UI state shown in this screenshot."
```

The image path can be relative to the project directory. The gateway routes image requests to Muse Spark Open and permits Inkling 2 Small as the verified image fallback. The text-only routing rules still apply to regular text requests. See [OpenCode attachments](https://opencode.ai/docs/attachments/).

## Diagnose a request with image history

When a follow-up still carries an image earlier in the conversation, the attachment routing rule can apply even if the newest message is text. To compare text routing alone, reproduce the text request in a fresh session without the image. If the attachment is rejected before inference, check that the file is readable, its format is supported, and the scoped key can reach the image route. Confirm the actual deployment in the runtime usage record rather than inferring it from the displayed `work` alias.

[All how-to guides](../how-to.md)
