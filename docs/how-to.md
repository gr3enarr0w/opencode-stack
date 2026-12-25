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

## Maintain routes and budgets

- [Evaluate model candidates and check paid admission](how-to/evaluate-models-and-budgets.md) for discovery, catalog refresh, pricing, testing, and promotion.
- [Freeze and check a public SWE-bench Verified Harbor subset](how-to/harbor-swe-bench.md) for pinned releases, image digests, and two-replay verdicts before a public comparison.

## Develop the stack

- [Delegate a scoped development task](how-to/development-agents.md) in a disposable checkout.

[Documentation index](../README.md)
