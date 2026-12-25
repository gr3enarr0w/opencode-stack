# Upstream provider profile

A provider profile defines how LiteLLM reaches the selected inference service and how local policy applies to those deployments. OpenCode continues to address the LiteLLM gateway. Strands and Engram continue to use their local interfaces. The shipped configuration and some callback code implement the current EnMaaS profile.

## Required profile inputs

| Input | What the deployment must declare or verify |
| --- | --- |
| Upstream endpoint and dialect | Base URL, provider adapter, request dialect, transport and authentication method. Validate translation from the client-facing Chat Completions endpoint through LiteLLM. |
| Model registry | Exact upstream IDs, local route aliases, supported effort settings, modality, input and output limits, and tool support. Declare the scoped models for every LiteLLM key. |
| Routing behavior | Primary model for each supported task tier or mode, quality escalation rules, provider failure behavior, and eligible fallback alternatives. Map terminal, unsupported, and content policy errors to the intended response. |
| Attachment handling | Verify a primary and any fallback that support the actual vision request shape, or expose text-only input for the profile. |
| Spending | Confirm billed units, input and output rates, cache rates when used, quotas, window boundaries, and any limits on concurrent reservations. Decide how zero-cost and unknown-cost routes are represented. Verify failed, cancelled, and streamed requests reconcile correctly. |
| Model catalog and benchmarks | Define discovery authentication, approved evidence and pricing sources, ID mapping, and the rules for enabling newly discovered deployments. |
| Credentials | Use environment or Keychain references and retain distinct identities for the provider, LiteLLM administration, scoped client inference, and MCP. |

## Profile-specific implementation points

| Component | Existing EnMaaS assumptions | What to adapt and test for another profile |
| --- | --- | --- |
| [Registry and routes](../../gateway/litellm.json) | Defines deployed aliases, vendor adapters, rates, and current fallbacks. | Replace the matched registry entries and align the policy, client model configuration, key scopes, and tests. |
| [Routing policy](../../gateway/work_routing.py) and [OpenCode routing hook](../../gateway/opencode/plugins/local-routing/) | Use current tier, budget-recovery, and free outage aliases. Recognize configured LiteLLM errors and particular cooldown evidence. | Keep the routing acknowledgment/version contract when changing models. Verify per-tier choices, budget recovery, failover, and that unsupported requests are still rejected. |
| [Paid admission](../../gateway/paid_admission.py) | Recognizes specific EnMaaS base URLs, key aliases, budget windows, request types, and zero-cost deployments. | Bind the guard to the new provider base and supported calls. Verify key scopes and active reservations for every billable path, including retries and concurrent requests. Confirm the callback runs for the new base URL. |
| [Attachment routing](../../gateway/attachment_routing.py) | Rewrites image-bearing requests to the current Muse and Inkling aliases. | Use verified image-capable aliases or disable the image capability and matching callback behavior. Exercise image scope and modality-specific failover. |
| [Launcher](../../gateway/run-service.sh), [previous broker](../../gateway/broker.py), and [catalog](../../gateway/catalog.py) | Use EnMaaS credential references, an EnMaaS discovery path, and an explicit rollback budget from `OPENCODE_BROKER_MONTHLY_BUDGET_USD` instead of a compiled-in monthly limit. | Update credential lookup and discovery for the provider. Update pricing and exact model mappings independently of public benchmark ingestion. Supply any rollback budget in the service environment. |

The existing budget reservation guard can return without enforcing the EnMaaS-specific policy when it does not recognize the base URL. Update the profile and run the matching regression, loopback, and explicitly authorized upstream checks before enabling billable routes. [Verification matrix](verification.md)
