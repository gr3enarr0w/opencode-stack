# Verification matrix

Test suites and the guarantees their fixtures check. See the [reference index](../reference.md) for related sections.

## Verification inventory

| Command | Coverage |
| --- | --- |
| `./test.sh` | Gateway Python fixtures, Engram feedback Python regressions, and OpenCode routing signal and budget recovery Node tests |
| `./test.sh --integration` | Default suite plus installed OpenCode V2 loopback tests for routing, preference forms, and route, tool, and skill review forms |
| `python3 -B gateway/opencode/test_cli_ux.py --mode tui` | Exercise the installed CLI in a pseudo-terminal with two prompts and a local provider. [Other modes and limitations](../how-to/update-opencode.md). |
| `python3 -B gateway/opencode/test_routing_integration.py` | Isolated synthetic provider, typed failure replay and acknowledgment, free recovery at the budget cap, and read-only helper |
| `python3 -B gateway/opencode/test_engram_form_integration.py` | Native preference approval, rejection, deferral, and dismissal against isolated Engram state with local Strands |
| `python3 -B gateway/opencode/test_decision_review_integration.py` | Native forms over an observed read, isolated route telemetry, and a loaded skill |

The default suite covers text and attachment routing, classifier and provider outages, budget denial and concurrency, catalog pagination and fallback, task signals, and preference and decision export. It runs without a company API key. Local integration uses the installed OpenCode binary, with local Engram and Strands for the preference fixture. Paid provider smoke testing is a separate activity. [Test runner](../../test.sh) · [Verification checklist](../../gateway/CHECKLIST.md)

## Tests by area

| Scope | Files | Verified behavior |
| --- | --- | --- |
| Gateway core and catalog | [test_gateway.py](../../gateway/test_gateway.py) | Alias scope, unknown-price rules, monthly broker budget, daily discovery and refresh behavior, outage snapshots, matching model evidence, and outcome grading |
| Native routing | [test_work_routing.py](../../gateway/test_work_routing.py) | Tier defaults, escalation ledger, retry acknowledgments, cooldown evidence, and scoped fallback |
| Paid admission | [test_paid_admission.py](../../gateway/test_paid_admission.py) | Concrete deployment prices, key/window matching, rejecting unreserved paid requests, and concurrent cap reservation |
| Attachments | [test_attachment_routing.py](../../gateway/test_attachment_routing.py) | Image detection, vision-only route fallback and authentication scope |
| Engram records | [preference regressions](../../gateway/opencode/test_engram_preference_feedback.py), [decision regressions](../../gateway/opencode/test_decision_feedback.py) | Defer versus dismissal, preservation of approved memory, migration, combined export, deduplication, and exclusion of raw tool arguments |
| OpenCode client guards | [task signals](../../gateway/opencode/task-signals.test.ts), [budget recovery](../../gateway/opencode/free-budget-fallback.test.ts) | Stable acknowledgment IDs, qualifying failure detection, helper isolation, and one free retry at the native cap |

The fixtures covering the previous broker exercise that historical code path. The separate native routing and paid-admission suites target the active LiteLLM design. A loopback fixture can establish request and state behavior without establishing upstream availability.
