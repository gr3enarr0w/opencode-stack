# Provider profiles

Use `python gateway/provider_profiles.py profiles.json output-directory` to preflight connected profiles and generate separate `litellm.json` and `opencode.json` files. Use a fresh output directory to avoid collisions with existing files. Keep the input profile with your local gateway configuration. Set the named provider credential environment variables before generation. The outputs use environment references for provider credentials, `LITELLM_MASTER_KEY`, `DATABASE_URL`, and the OpenCode client key `OPENCODE_GATEWAY_KEY`.

For example:

```json
{
  "profiles": [
    {"id": "local", "operator": "local", "account": "personal", "connected": true, "endpoint": "http://127.0.0.1:11434/v1"},
    {"id": "remote", "operator": "provider", "account": "personal", "connected": true, "endpoint": "https://api.provider.com/v1", "paid": true, "api_key_env": "PROVIDER_KEY"}
  ],
  "routes": [
    {"alias": "work", "profile": "local", "model": "openai/local-model", "capabilities": {"tools": true}},
    {"alias": "vision", "profile": "remote", "model": "openai/vision-model", "effort": "high", "capabilities": {"image": true, "tools": true}}
  ],
  "helpers": {"text": ["work"], "image": ["vision"]}
}
```

Each connected profile explicitly identifies its operator, account and endpoint. Routes independently specify the LiteLLM model identifier, stable client alias, effort and capabilities, so two accounts can expose the same upstream model with different settings. OpenCode defaults to `local-gateway/auto`. Without a routing policy the generator creates a fixed profile. Both names point to the explicit `work` backend or the first enabled deployment and inherit its fallbacks. Set `enabled` to false to remove a route; disconnected profiles cannot be used by enabled routes. Paid profiles require a populated credential environment variable.

To set context budgets, include a verified `limit` inside each generation
route's `capabilities`, for example `{"context": 256000, "output": 32000}`.
Include `input` if the provider has a separate input limit. Declaring one
route requires limits for all reachable generation routes. Profiles without
capacity metadata retain their existing behavior.

Each client alias uses the lowest applicable limits across its tiers and
fallbacks, capped at 256,000 context tokens and 32,000 output tokens.
Automatic compaction reserves 30% by default, leaving a nominal 179,200
input tokens at 256K. OpenCode shares this buffer across models. An input
limit below 180,000 raises the reserve to at least 40%, and a larger
relative reply allowance can raise it further. Rebuild the profile when
changing destinations. These settings do not set a prompt cache size.


Optional `helpers.text` and `helpers.image` arrays list enabled route aliases in preference order. The generator creates corresponding OpenCode subagents and stable LiteLLM aliases, with the remaining entries as fallbacks. Image helpers require image-capable routes. Routes can also specify `fallbacks` as an ordered list of enabled aliases; image-capable routes require image-capable fallbacks, and tool-capable routes require tool-capable fallbacks. Cycles are rejected. Remove references when disabling routes. No fallback to an unlisted paid route is added.

Generation validates all enabled routes and references before writing either output. Use `--no-paid` to require `paid: false` on enabled remote profiles and reject profiles marked paid. A loopback profile can omit the field. Preflight relies on the configured account and capability information and runs without contacting providers.

## Portable configuration boundary

The generator builds both files from the private input; it does not merge the tracked configuration. The tracked provider roster, model restrictions, employer-specific callbacks, and budget constants are not portable defaults. Keep account identities, routing choices and environment variable names in the private input, and credentials in the environment or provider-managed auth. Do not put secrets in endpoints, model IDs or display labels; these fields are copied into the outputs as data, not scrubbed. Display labels must be plain strings without OpenCode environment or file substitutions.

LiteLLM receives the enabled provider endpoints and declared credential references. OpenCode receives only the loopback gateway provider, route aliases and capabilities, and a separate gateway key reference. With recovery enabled, eligible gateway deployments receive derived account IDs, not raw operator or account names. A keyless loopback OpenAI-compatible deployment uses a non-secret `local-no-auth` value instead of an ambient OpenAI key. These are generation guarantees, not an audit of provider auth, permissions, or spending at runtime. A profile's `paid` flag is an operator declaration, not budget enforcement. Direct `anthropic/*` rows without a gateway credential are not recoverable through native Claude Code sign-in. Subscription-only users should run `claude auth status` and sign in with `claude auth login` if needed, then use `claude` separately; for the gateway route, use a permitted configured fallback. `recover_account.py --status` reports these and other local recovery states without reading credentials or exposing raw errors. Explicit launcher options such as `OPENCODE_ALLOWANCE_POLICY` are separate from the base generator.

## Disconnect a backup account

Set the account's `connected` flag to `false`, disable its routes and remove
references to them from fallbacks, helpers and routing tiers. In a dynamic
profile, replace any removed tier target or routing default with an enabled
route. A stale tier reference makes preflight reject the profile without
writing either generated file. To go local-only, disable all remote routes,
remove their references and provider credentials from the service environment,
and leave at least one enabled loopback chat route. `--no-paid` alone does not
mean local-only: it still permits explicitly unpaid remote routes.

Regenerate both files, restart LiteLLM with the new configuration, and reload
OpenCode with the regenerated client configuration. This is not a hot reload:
removing a credential or editing the input profile alone leaves the running
gateway's route configuration unchanged. With `OPENCODE_STACK_PROFILE` set,
the LiteLLM launcher regenerates the files at startup; a failed preflight
stops startup.

OpenCode still defaults to `local-gateway/auto`, and existing callers can keep
using `local-gateway/work`. In a fixed profile the aliases share a backend and
its fallbacks; in a dynamic profile both classify each request using the same
tiers. Neither alias can use the removed backup after the restart.

The CLI suite runs the [provider loss scenario](../../gateway/opencode/test_recovery_integration.py)
with real OpenCode and LiteLLM and two disposable HTTP providers. Both aliases
fall back to the backup when the primary is down. After regeneration and
restart without the backup credential, both error on the unavailable primary
instead of reaching the backup. The dynamic case also checks that a complex
request moves from the backup to the remaining target and that the disconnected
provider receives no requests. The fixture disables retries and cooldowns to
count attempts. A one-request loopback relay checks the requested alias and
converts upstream errors to a terminal rejection. This check uses no hosted
credentials.

## Keep Claude subscription-only

Native Claude Code remains a separate client. Do not route Auto through keyless `anthropic/claude-*` deployments: LiteLLM direct fallbacks without provider credentials fail with HTTP 401 even when native Claude Code is signed in. Keep those registered model rows for direct use outside Auto, but remove them from Auto fallback routing.

Inspect an existing private gateway YAML without writing or accessing credentials:

```sh
python gateway/subscription_routes.py inspect active.yaml
```

Create a new filtered YAML file with exclusive mode `0600` permissions:

```sh
python gateway/subscription_routes.py filter active.yaml new-subscription-filtered.yaml
```

The equivalent `--input` and `--output` form is also accepted. The tool validates the input, removes every fallback target whose registered row uses an `anthropic/claude-*` model (or whose target is itself an `anthropic/claude-*` name) from all `router_settings` fallback lists, and drops entries emptied by that removal. It adds no replacement target, performs no cross-tier downgrade, preserves registered direct Claude model rows, Auto settings, other fallbacks and unrelated configuration, and verifies idempotence before writing. It never edits the input file or overwrites an existing output. Counts and fixed native Claude Code guidance (`claude auth status`, `claude auth login`, and `claude`) are printed without reading or changing credentials. To roll back, keep using the original configuration and restart the service.

For generated profiles, opt in during regeneration with `--subscription-only` or set `"subscription_only": true` in the private input JSON. The same fallback filter then applies to the generated LiteLLM fallback lists; leaving the option unset preserves existing profiles. Registered `anthropic/claude-*` rows remain present for separate native use, but Auto does not treat them as available fallbacks. Verify native sign-in separately with `claude auth status`; use `claude auth login` only when interactive login is needed.

## Choose a mode for the installed gateway

Before restarting an existing LiteLLM service with the updated launcher, choose a mode in its service environment. With neither selector set, the launcher refuses to start; it does not load the tracked provider configuration or reuse generated files from an earlier launch. Set only one selector. Empty values are not treated as unset.

- **Generated profile (recommended):** Unset `OPENCODE_STACK_LEGACY` and set `OPENCODE_STACK_PROFILE` to the absolute path of your private input JSON. The LiteLLM launcher regenerates both configurations at startup using the gateway virtual environment with no-paid preflight and recovery enabled. Use only verified included or local routes. The example above includes a paid account for offline generation and will fail this launch check. Provider-independent budget admission is tracked in [#5](https://github.com/gr3enarr0w/opencode-stack/issues/5).
- **Tracked configuration (compatibility):** Unset `OPENCODE_STACK_PROFILE` and set `OPENCODE_STACK_LEGACY=1` only if you intend to keep using the tracked `gateway/litellm.json`. The existing policy check and credential requirements still apply. No other value enables legacy mode.

The rollback broker does not use generated profiles. Running `gateway/run-service.sh broker` also requires `OPENCODE_STACK_LEGACY=1` and an explicit `OPENCODE_BROKER_MONTHLY_BUDGET_USD` value in USD in the service environment. Without them it refuses to start instead of selecting the tracked broker routes with a built-in budget.

In generated mode, the service reads `runtime/profile-litellm.json`. After backing up the active client configuration, apply `runtime/profile-opencode.json`. Preserve portable installed plugins and instructions, but remove legacy provider entries and employer-specific plugins for escalation, accounting and attachments if migrating away from legacy. Generated files do not remove entries from an existing client configuration. A dynamic profile uses the native LiteLLM complexity router.

A failed profile preflight stops startup without falling back to the tracked configuration. To roll back to the tracked configuration, unset `OPENCODE_STACK_PROFILE`, explicitly set `OPENCODE_STACK_LEGACY=1`, restore the matching client configuration and restart the service.

## Route through existing tiers

Use a top-level `routing` object when generating a new profile. Define concrete chat routes for each target and a separate classifier route using a loopback profile with endpoint `http://127.0.0.1:11434` and model `strands_decider/strands-decider:2b-nvfp4`. Use the alias of that route in `classifier`. Reserve `auto` and `work` for the generator.

```json
{
  "routing": {
    "classifier": "local-decider",
    "default": "simple",
    "tiers": {
      "SIMPLE": ["simple"],
      "MEDIUM": ["medium"],
      "COMPLEX": ["complex"],
      "REASONING": ["reasoning"]
    }
  }
}
```

Use your actual deployment names. The generator creates one `auto` router and redirects legacy `work` requests to it. The built-in policy classifies each request. The default handles classifier outages. Put provider recovery routes in the existing deployment fallback lists. Check each provider's authorization, cost, tool support and API compatibility independently.

### Opt in to assignment routing

Set `"assignment_routing": true` inside `routing` on a generated profile. This registers both `assignment_classifier.stamp` and `work_routing.task_meter`. Use the gateway launcher or add the checkout’s `gateway` directory to the proxy’s `PYTHONPATH` so LiteLLM can import both `assignment_classifier` and `work_routing`; the `work_routing` module must be importable in the same way as `assignment_classifier`. Omit the flag and regenerate to restore the built-in classifier.

`work_routing.task_meter` writes private usage records to `gateway/runtime/work-task-usage.jsonl` with mode 0600. It does not capture prompts or classifier input by default; leave `STACK_CLASSIFIER_CAPTURE_DIR` unset so no capture occurs.

The plugin sends the latest user text to the configured local Strands deployment. It keeps the start and end of assignments longer than 2,400 characters. The worker still receives the conversation. The [rubric](../../gateway/assignment_rubric.py) asks Strands to prefer Medium when unsure. An unavailable classifier, invalid answer or missing user text uses the configured default. For a confirmation, Strands can select Resume. The plugin then classifies the sole preceding user assignment in the supplied conversation. It uses Medium if that assignment is missing or several user turns could apply. Resume never selects a worker directly.

A tool continuation can reuse the tier within the same OpenCode session and user-message history. The gateway derives this key locally and discards any caller-supplied assignment key. A new instruction triggers classification. Missing session IDs disable reuse. Workers continue to see the full conversation.

## Migrate an installed profile

Inspect the actual service launch arguments to find the active YAML and the JSON files read by each client. On macOS, check the LaunchAgent and its startup script. A checkout can differ from the active profile. Use the gateway Python environment with PyYAML installed.

Prepare a private JSON file using the existing deployment names. Include every reachable fallback in `allowed`. This list expresses the operator's approved routing policy and does not grant access on a LiteLLM key. Specify `replace_static` only if existing static aliases exactly match the named deployment. To consolidate an existing matching pair of generated dynamic routers, set `consolidate_dynamic` to `true` instead of `replace_static`.

```json
{
  "allowed": ["simple", "medium", "complex", "reasoning", "backup"],
  "tiers": {
    "SIMPLE": ["simple"], "MEDIUM": ["medium"],
    "COMPLEX": ["complex"], "REASONING": ["reasoning"]
  },
  "classifier_row": {
    "model_name": "local-decider",
    "litellm_params": {
      "model": "strands_decider/strands-decider:2b-nvfp4",
      "api_base": "http://127.0.0.1:11434"
    }
  },
  "default": "simple",
  "replace_static": "backup"
}
```

```sh
python gateway/migrate_auto.py active.yaml policy.json opencode.json
python gateway/migrate_auto.py active.yaml policy.json opencode.json --apply
```

Pass additional client files after the first. The first command validates without writing. The second creates exclusive sibling `.bak` files, rewrites YAML and JSON, and changes the selected model only for clients using `local-gateway/work`. Formatting and comments can change. Preserve older backups separately before repeating a migration.

Restart the service. Confirm the scoped key lists both aliases, then check `opencode models` and any private launcher. Verify fresh sessions default to `auto`. With explicit spending approval, use `./test.sh --live-mini` with a scoped local gateway and compare the actual upstream recorded by LiteLLM with the selected tier. A successful response can come from a fallback. Review authentication failures separately. Keep `work` available for existing clients and sessions until they have migrated. To roll back, restore every sibling backup to its original path, restart LiteLLM and repeat the catalog checks.

## Connect tools through LiteLLM

The generated profile always configures the MCP gateway. With an empty `connectors` list OpenCode has no remote tool connection. Add a top-level list to the same private input profile to enable selected tools independently of the model roster.

```json
{
  "connectors": [
    {"name": "docs", "url": "http://127.0.0.1:4418/mcp", "tools": ["search", "read"]}
  ]
}
```

Use an approved endpoint and its exact unprefixed tool names. Configure upstream grants separately in LiteLLM. Keep tokens, authorization headers and query credentials out of the profile. The generated client connects only to the aggregate local LiteLLM endpoint. Search is allowed and tool execution asks for approval. The scoped key limits which underlying tools can run even after approval.

Start LiteLLM with the generated profile and its database. From a private management shell with the local `LITELLM_MASTER_KEY` already set, run the following once. Choose a new destination outside the checkout in a private directory.

```sh
python gateway/mcp_profile.py profiles.json "$HOME/.config/rex/gateway-private/mcp-key"
```

The command contacts loopback port 4412 and creates an exclusive mode 0600 file. In the normal OpenCode launcher, load that file as `OPENCODE_MCP_KEY` alongside the separate inference key. Never give the client the management credential. Revoke the old LiteLLM key before removing a grant or changing scopes, provision a replacement if needed, and restart the client. Removing a file alone leaves a key valid.

The CLI suite creates disposable PostgreSQL and LiteLLM services, a synthetic chat backend and a controlled HTTP MCP server. Install the pinned proxy dependencies with Prisma and its cached engine. Set `OPENCODE_TEST_PG_BIN` to the directory containing `initdb` and `pg_ctl` if they are outside PATH. The checks exercise empty discovery, one permitted read, native denial, gateway denial, inference isolation, expiry and revocation without external tools or real grants.

To evaluate the client before migrating an existing installation, see [Try the stack alongside OpenCode](trial.md).

## Choose reasoning effort per route

For a model that supports OpenAI-style reasoning effort, add verified levels
to the existing route's capabilities. For example, preserve any existing
tool and image settings alongside these fields.

```json
{"reasoning": "effort", "efforts": ["low", "high"]}
```

Regenerate the profile and select a variant in OpenCode. For example,
`opencode run -m local-gateway/auto#low "Summarize this change"` selects low
only when the generated Auto model lists it. Omitting the variant preserves
the configured route default. Omitting both the variant and the route's
`effort` leaves the choice to the provider.

The generator relies on explicit declarations. Use `fixed` or `unknown`
without levels for routes with no selectable effort. With DeepSeek V4.1
routes that support a switch, `"reasoning": "toggle"` offers `off` and `on`
instead of levels. Keep switches separate from an explicit effort default.
DeepSeek effort levels are limited to `none`, `low`, `high` and `max`; `none`
uses the disabled thinking control. Preflight rejects contradictory or
unsupported capability declarations with an error instead of offering those
controls. Only declare controls supported by your provider and gateway.

Shared aliases and direct routes with fallbacks advertise only controls
with identical request bodies across all reachable deployments. A route
with unknown support removes those shared choices. Changing a profile
does not change the installed gateway until you deploy it. Keep the
previous client and gateway files together for rollback.

### Opt in to per-task effort decisions

The [effort decision module](../../gateway/effort_decision.py) evaluates
structured assignment evidence against the resolved deployment's declared
capabilities when explicitly enabled. It does not map routing tiers to effort
levels. It keeps an explicit route default on that resolved deployment, carries
an explicit developer override across reassessment, preserves effort during
continuation of the same known assignment on the same resolved deployment, and
otherwise reassesses on handoff, retry, a new turn or fallback. It returns no
automatic selection for unknown, fixed or toggle capabilities and never
automatically requests `none` or `off`. Its record keeps requested, confirmed
and observed effort distinct and accepts only allowlisted usage counters without
prompt contents.

Enable it with `--effort-routing`, `"effort_routing": true` in the input JSON,
or `"effort_routing": true` inside the `routing` object. These options combine
with OR; omit them to preserve the existing profile without automatic effort
selection. Opt-in generation stamps normalized deployment metadata and registers
`effort_decision.selector` once in the gateway callbacks. As with assignment
routing, use the gateway launcher or add the checkout's `gateway` directory to
the proxy's `PYTHONPATH` so LiteLLM can import the module. Regenerate, restart
and verify before relying on automatic selection. The default remains opt-in:
neither the CLI nor automatic tests enable it. No live bounded comparison result
is recorded in this checkout; run the operator tool below only with explicit
authorization and review its evidence before deciding whether to keep the opt-in.

#### Run the bounded effort comparison

The [comparison runner](../../gateway/effort_comparison.py) is a separate,
explicitly invoked operator tool. It compares a fixed explicit baseline effort
request with an automatic evidence-selected arm on synthetic fixtures through
one existing OpenAI-compatible gateway. It reports quality, latency and
reported token counts, keeps requested, selected, confirmed and observed effort
distinct, and never enables effort routing, edits a profile, restarts a service
or sends a request from the automatic suites. No inference is sent by `--plan`.

1. Check the bounded plan without contacting a gateway or spending credit:

   ```sh
   runtime="$HOME/.config/rex/gateway/runtime"
   "$runtime/litellm-venv/bin/python" -B gateway/effort_comparison.py \
     --plan --levels low,medium,high
   ```

   The plan shows the fixture digest, request count, the actual comparison mode
   and operator directions. Pass `--levels` naming the effort levels that an
   operator-chosen known capable deployment alias supports (for example
   `low,medium,high`). The runner uses the existing `decide()` policy locally
   from each fixture's evidence and sends the selected level as an explicit
   `reasoning_effort` request. This makes the automatic comparison meaningful
   **before** callback activation: it does not require the gateway to have
   `effort_decision.selector` installed or deployment `effort_decision`
   metadata. For an explicitly declared `opencode_go/` effort route alias (for
   example `opencode-go-minimax-m4`), requests that send `reasoning_effort`
   with `--levels` also carry `x-litellm-session-id` matching
   `x-local-session` and include
   `allowed_openai_params: ["reasoning_effort"]`; other routes and requests
   without a sent effort keep their normal headers and bodies. The runner
   cannot verify that the chosen alias resolves to a single capable deployment
   or that the provider accepts every declared level; that capability
   declaration remains the operator's responsibility. Without
   `--levels`, the automatic arm only sends evidence metadata to the callback;
   it is labelled `gateway_callback_unverified` and cannot be conclusive.

   For the OpenCode Go MiniMax M4 route on documented values `low`, `medium`,
   `high`, `xhigh` and `max`, run the separate redacted offline transport
   validation before relying on a `--levels` comparison:

   ```sh
   "$runtime/litellm-venv/bin/python" -B gateway/effort_comparison.py \
     --validate-transport --model opencode-go-minimax-m4 \
     --levels low,medium,high,xhigh,max
   ```

   This sends no request and needs no gateway or key. It calls the installed
   LiteLLM `get_optional_params` for provider `opencode_go`, model
   `minimax-m4`, each explicitly declared level and
   `allowed_openai_params: ["reasoning_effort"]`, then checks the transformed
   request from `OpenCodeGoChatConfig().transform_request`. The redacted output
   records requested, adapter-serialized and (always null) provider-observed
   effort separately; it omits messages and keys. Exit 0 means every requested
   level serialized as `reasoning_effort`; unsupported routes or levels fail
   closed and return nonzero. Adapter serialization is not a selected decision
   or proof that the provider observed or honored the setting.

2. Put a scoped gateway inference key in a private shell environment variable,
   not `LITELLM_MASTER_KEY`, select one running gateway endpoint and a known
   capable deployment alias it advertises, and choose an explicit baseline
   effort (normally the current route default or intended fixed control). Then
   run:

   ```sh
   "$runtime/litellm-venv/bin/python" -B gateway/effort_comparison.py \
     --live --endpoint http://127.0.0.1:4412/v1 --model auto \
     --key-env OPENCODE_GATEWAY_KEY --baseline-effort high \
     --levels low,medium,high \
     --repeats 1 --max-output-tokens 128 --timeout 60 \
     --output "$runtime/effort-comparison-$(date +%s).json"
   ```

   `--live` is required; `--key-env` names the environment variable holding the
   key. The runner first reads the scoped `/models` roster without inference and
   refuses an unavailable alias. It then sends one bounded chat request per
   fixture turn and arm: 12 requests by default, at most 24 with `--repeats 2`.
   Output is capped at 16–256 tokens per request, timeout at 1–120 seconds,
   `num_retries: 0` and `disable_fallbacks: true` are sent, and the run stops at
   the first failed request while retaining partial rows. It never retries
   automatically. The output path must not exist; a new report is written with
   mode `0600`. Exit 0 means every planned request completed (inspect the report
   `status`/`conclusive` fields for proof), exit 1 means some request failed or
   did not run, and exit 2 means invalid usage or output path.

3. Read the report before deciding whether to activate anything. The baseline
   arm is an explicit request only: `requested_effort` is the baseline level,
   `selected_effort` is null and `confirmed_effort` stays null unless the
   gateway confirms it. With `--levels`, the automatic arm's `selected_effort`
   is the locally computed level, `requested_effort` is that same level sent as
   `reasoning_effort`, `mode` is `local_decide` and `deployment_mode` is the
   operator-declared `effort`. `observed_effort` is kept separate and comes
   only from the provider response; the runner never infers it from token
   counts. The report is `conclusive` only when every planned request completed
   and the provider reported the expected effort for every row (the baseline
   request or the automatic selection). Missing or different provider effort
   leaves `status` as `inconclusive` with `inconclusive_reasons`, including
   `automatic_selection_not_declared` when no levels were declared. Keep the
   report private: prompt contents, credentials and raw errors are omitted,
   while fixture cases, outcomes, deployment identifiers, token usage, latency,
   modes and effort fields remain. Token sums are withheld when any completed
   row lacks that field. The report does not establish billing, provider-side
   latency or production task quality.

   With `--levels` the live report also carries a separate
   `transport_validation` result and `route_readiness` summary. It keeps
   selected effort, adapter-serialized effort and provider-observed effort
   distinct. For the supported OpenCode Go MiniMax M4 route,
   `route_readiness.ready` is true only when all explicitly declared documented
   levels serialize through the installed LiteLLM adapter offline, the
   comparison completed with quality passing on both arms, and no observed
   provider effort mismatched the expected level. A missing provider effort
   echo stays unproven absence: it does not create a mismatch, but it also
   never counts as provider observation or proof, so the comparison itself
   remains inconclusive. Unsupported routes or levels fail closed in both
   fields. Route readiness is only for bounded controlled use of documented
   values and does not enable effort routing or establish a provider's
   behavior.

4. Activate the opt-in path only after reviewing a conclusive comparison, and
   only if you choose to rely on automatic selection. In the private profile,
   add `"effort_routing": true` inside `routing` (or set it at the top level for
   a fixed profile, or pass `--effort-routing` when generating to a fresh output
   directory with `gateway/provider_profiles.py`). The generated launcher
   already adds the checkout's `gateway` directory to `PYTHONPATH`. With
   `OPENCODE_PAID_FALLBACK=1`, use nested `routing.effort_routing`; the paid
   fallback generator does not copy the top-level flag. Regenerate, restart and
   verify before relying on automatic selection. The runner never performs
   this activation or edits installed files.

**Wiring still left outside this runner:** the normal OpenCode plugin sends
session, task, assignment, outcome and failure headers, but does not emit the
numeric `effort_evidence` uncertainty/risk/constraint signals; the runner
supplies deterministic evidence in each automatic request's metadata for this
comparison. When opt-in effort routing runs through ordinary Auto, the private
TaskMeter JSONL ledger records the selector's redacted requested, confirmed and
reason fields, plus provider-reported `reasoning_effort` as observed evidence
when available. Gateway HTTP responses still do not expose selector-confirmed
effort. Passing calls and adapter serialization do not substitute for the
provider response field in comparison runs. The runner is not connected to the
launcher, migration, CLI or `./test.sh`, and it neither deploys profiles nor
collects live evidence automatically.

### Verified live coverage

Live checks of generated OpenCode variants on `main` have covered only
DeepSeek V4.1 Flash through a disposable LiteLLM fixture. The default request,
`low`, `high` and the `off` and `on` thinking controls were accepted. The `off`
request reported zero reasoning tokens; one run missed an expected text marker
and a retry passed. Other DeepSeek routes, providers, models and gateways have
not been verified live. Opt-in automatic effort selection is tracked separately
in [#191](https://github.com/gr3enarr0w/opencode-stack/issues/191) and exercised
locally through the generated fixture profile; its bounded comparison runner is
covered by offline and loopback fixture tests, not a recorded live run. The
separate OpenCode Go MiniMax M4 adapter transport validation and route readiness
are likewise offline checks; they do not record provider-observed effort.
