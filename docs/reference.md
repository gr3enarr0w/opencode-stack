# Reference

Technical facts for the OpenCode, LiteLLM, Strands, and Engram stack. The interface requirements apply to any deployment profile. Paths, routes, account labels, and budgets below describe the current Mac example.

| Document | Contents |
| --- | --- |
| [Upstream provider profile](reference/provider-profile.md) | Provider contracts, adapter boundaries, and migration checks. |
| [Deployment and configuration](reference/deployment.md) | Versions, paths, process endpoints, and credential references. |
| [Inference routing and spend](reference/routing.md) | Request routing, model eligibility, attachments, escalation, and budget windows. |
| [MCP access and permissions](reference/mcp.md) | Tool surfaces, virtual key grants, and upstream access. |
| [Catalog and ranking](reference/catalog.md) | Discovery schedules, source feeds, and the ranking artifacts. |
| [Engram feedback and telemetry](reference/feedback.md) | Reviewed labels, local storage, and task outcome fields. |
| [Verification matrix](reference/verification.md) | Test suites and the guarantees their fixtures check. |

## Current Mac example

| Item | Value |
| --- | --- |
| Tracked source | `~/Development/opencode-stack` |
| Live gateway | `~/.config/rex/gateway` |
| OpenCode default | `local-gateway/auto` |
| Local endpoints | LiteLLM `127.0.0.1:4412`, PostgreSQL `127.0.0.1:4414`, Grounded Docs `127.0.0.1:4418`, Ollama `127.0.0.1:11434` |
| Budget reset | Midnight UTC on the first of the month |
| Scheduled catalog jobs | Discovery at 10:00 and scoring at 10:15 local time |
| Test runner | `./test.sh` for unit tests. Add `--integration` for the local OpenCode fixtures. |

See the [tutorials](tutorial.md) for guided practice, the [how-to guides](how-to.md) for operations, and the [explanations](explanation.md) for design tradeoffs.
