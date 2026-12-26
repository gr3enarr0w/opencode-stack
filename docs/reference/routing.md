# Inference routing and spend

Request routing, model eligibility, attachments, escalation, and budget windows. See the [reference index](../reference.md) for related sections.

## Routing contract

A deployment profile supplies the client model alias, compatible upstream deployments, classifier interface, and policy for fallback and paid admission. Eligibility depends on supported modality and request shape, credential scope, rates, configured limits, and approved model policy. The examples below describe the active EnMaaS installation and are not universal routing defaults.

The code has explicit profile assumptions. Review [the upstream profile contract](provider-profile.md) before changing the provider. The current paid callback can return without applying its reservation rule when both the runtime and registered upstream base URLs are outside the known EnMaaS set. A provider URL or key change alone therefore does not preserve the existing budget guarantee.

## Current Mac example routes

The `work` Auto Router classifies each request with a 10-second classifier timeout. Its fallback deployment is `enmaas-glm-5-3-max`. The OpenCode model advertises a 65,536-token context, 57,344 input tokens, and 8,192 output tokens, with text and image inputs and text output. The routable aliases name deployments in the local gateway registry. An upstream provider may publish a different catalog identifier.

| Tier | Starting deployment | Quality escalation and provider fallback |
| --- | --- | --- |
| Simple | Muse Spark Open Xhigh (`work-simple-muse`) | Free outage chain checks Muse, Inkling 2 Small, and GLM-5.3 Max. GPT-6 Luna at its provider default is eligible after the scoped free deployments are unavailable. |
| Medium | Inkling 2 Small (`rits/thinkingmachines/Inkling-2-Small`) | Claude Haiku 5.5 Max on qualifying quality failure. |
| Complex | GLM-5.3 Max (`work-complex-glm-max`) | GPT-6.2 Sol Xhigh on qualifying quality failure. |
| Reasoning | Gemini 4 Neon Xhigh (`gemini-4-neon`) | Claude Opus 5.5 Max on qualifying quality failure. Provider failure can try Opus, then GPT-6.2 Astra Xhigh. GLM-5.3 Max is the free degraded recovery route. |
| Image-bearing request | Muse Spark Open Xhigh (`enmaas-muse-spark-open-xhigh`) | Inkling 2 Small is the image-capable fallback. The image callback keeps these requests on verified vision deployments. |

One authenticated task can claim one quality-driven escalation. The route can use its next tier's normal starting model if classification changes. `repeated_tool_failure` covers repeated matching read failures. `check_failed_after_repair` covers a failed check that still fails after an observed edit. The OpenCode hook resends the stable signal ID until the gateway acknowledges it. The decision is separate from a provider outage, invalid request, content policy error, or budget denial.

At an authentication-time native budget rejection, the OpenCode hook retries once with the same credentials on the free Muse alias. The Simple Luna guard requires scoped outage evidence. For bounded text chat, a qualifying provider-error cooldown covering the eligible deployments of a route can count as evidence. Qualifying cooldown statuses are 408, 429, 500, 502, 503, and 504. The cached-health path is limited to standard text Chat Completions with at most 48,000 serialized bytes for messages and tools, and at most 8,192 output tokens when an output limit is supplied. Invalid requests and content policy failures do not establish a provider outage.

### Current Mac example spend and usage

| Account | Budget | Window |
| --- | ---: | --- |
| Production routing key, `opencode-native-auto` | $250 | UTC calendar month |
| Model-testing key, `opencode-model-testing` | $40 | UTC calendar month |

Both windows reset at midnight UTC on the first day of the month. The paid admission callback requires a LiteLLM reservation for the resolved paid deployment before transport. PostgreSQL holds the gateway’s authoritative spend record. The local usage ledger can help explain a charge or fallback, and upstream invoices still require reconciliation. Live prices are recorded in [enmaas-pricing.csv](../../gateway/enmaas-pricing.csv). Keep public list prices and EnMaaS account pricing distinct. Unconfirmed cache read and write prices remain unknown.

LiteLLM has an opt-in local exact-response cache for Chat Completions, with a five-minute default TTL and a two-message limit. Standard OpenCode requests use the normal routing path. Provider-side prefix cache counts are reported separately. See [cache behavior and usage fields](../../gateway/README.md#enmaas-prompt-caching).

The task usage ledger records requested model (`model`), selected route (`selected_model`), observed `deployment`, `deployment_id`, and provider `backend` as separate fields. It also records the validated inference `endpoint` path (never its host, query, or fragment), `classified_tier`, `reasoning_effort`, `status`, `outcome_signal`, and `fallback_depth` where present. Metering fields are `prompt_tokens`, `cache_read_input_tokens`, `cache_write_input_tokens`, `fresh_input_tokens`, `output_tokens`, `reasoning_tokens`, `recorded_cost_usd`, `allowance_usd`, `billed_usd`, `list_cost_usd`, and `response_time_seconds`. A null metering field means no matching value was available. `recorded_cost_usd` is LiteLLM's `response_cost`. `billed_usd` and `list_cost_usd` copy provider-reported OpenCode `usage.cost` and `usage.opencode.list_cost` only when `usage.opencode.billing_source` is an identified source and the payload is not estimated; a confirmed zero stays `0`, and missing, estimated or unidentified values stay null. These provider fields and recorded gateway costs remain separate from local list-price estimates and account reconciliation. `fresh_input_tokens` preserves only an explicitly reported native uncached-input count; normalized totals and generic cache misses do not establish it. The ledger is distinct from the Engram reviewed export and contains task identifiers for local correlation. [Task metering implementation](../../gateway/work_routing.py)
