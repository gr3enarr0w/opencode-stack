# How-to guides

Make source changes in `~/Development/opencode-stack`. The existing installation uses `~/.config/rex/gateway`, `~/.config/opencode`, and user LaunchAgents in `~/Library/LaunchAgents`. Source changes do not deploy automatically. See the [setup checklist](../gateway/CHECKLIST.md) for remaining work and the [verification matrix](reference/verification.md) for what the checks cover.

## Keep the installation healthy

- [Set up a new Mac](how-to/set-up-a-new-mac.md) for manual setup with an authorized provider, including paths, dependencies, credentials, and verification.
- [Check the local services](how-to/operate-services.md) for launchd, PostgreSQL, Ollama, and LiteLLM liveness, plus local tests.
- [Deploy a configuration change and roll it back](how-to/deploy-config.md) for validation, private backups, atomic replacement, and readiness checks.
- [Inspect an existing installation](how-to/installation-lifecycle.md) before planning cleanup or recovery.

## Use OpenCode on a project

- [Run a task, attach a file, and preserve context](how-to/work-with-opencode.md) for routing evidence, screenshots, skill selection, permissions, and sprint handoffs.
- [Review an OpenCode decision and export it](how-to/review-and-export-feedback.md) for preference and routing feedback, privacy, and export verification.
- [Verify the shared MCP connection](how-to/verify-mcp.md) for tool discovery, reads, OAuth diagnosis, and an authorized write check.
- [Watch the native Claude subscription session](how-to/claude-session.md) for the personal Claude fallback and session status without storing tokens or raw CLI output.

## Maintain routes and budgets

- [Provider profiles](how-to/provider-profiles.md) for generating, migrating, and connecting provider profiles, launcher modes, tiers, and tools.
- [Evaluate model candidates and check paid admission](how-to/evaluate-models-and-budgets.md) for discovery, catalog refresh, pricing, testing, and promotion.
- [Reconcile account usage from snapshots](how-to/account-usage.md) for provider balances, holds, and unknown attribution in native units.
- [Guard a deployment with overlapping allowance meters](how-to/overlapping-meters.md) for multi-meter admission and freshness requirements.
- [Reconcile synthetic model costs offline](how-to/model-costs.md) for supplied attempts, rates, and account terms.
- [Freeze and check a public SWE-bench Verified Harbor subset](how-to/harbor-swe-bench.md) for pinned releases, image digests, isolated replay fixtures, and two-replay verdicts before a public comparison.

## Experiment and review proposals

- [Experiments and design proposals](experiments.md) for design-only protocols, offline replay tools, and the boundary between fixture and live evidence.

## Develop the stack

- [Delegate a scoped development task](how-to/development-agents.md) in a disposable checkout.
- [Record a comprehensive verification run](how-to/verification-record.md) for release evidence and concurrent checks.
- [Reconcile the GitHub tracker against main](how-to/reconcile-tracker.md) for the user-directed post-merge review workflow.
- [Development roadmap reconciliation](roadmap.md) for the current open inventory, in-review drafts, remaining gates and closure recommendations.
- [Build the skill dataset](how-to/skill-dataset.md) for reviewed training and held-out splits.
- [Review the upstream skills catalog prompt](prompts/review-upstream-skills.md) for catalog curation.

[Documentation index](../README.md)
