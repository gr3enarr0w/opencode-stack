# Adaptive Router evaluation protocol

**Status:** Published protocol design (version 1), before any outcome collection. No evaluation has been run under it, and it makes no claim that Adaptive Router improves task success, reduces usage, or should replace complexity routing. The production route is unchanged. Running the study needs separate authority for provider spending and hosted use; this document is not that authority.

**Decision question:** Compared with current complexity routing and a corrected complexity baseline, does LiteLLM Adaptive Router increase verified OpenCode task success per unit of provider use without an unacceptable quality, latency, or routing loss? The comparison is motivated by the Sol spike in [#131](https://github.com/gr3enarr0w/opencode-stack/issues/131). [#133](https://github.com/gr3enarr0w/opencode-stack/issues/133) tracks a current routing defect that a corrected baseline must separate from any Adaptive Router effect. This protocol serves [#135](https://github.com/gr3enarr0w/opencode-stack/issues/135).

## Evidence basis and source rules

The design uses three external sources as methods, not as local results:

- [TwinRouterBench](https://arxiv.org/abs/2605.18859v6) for end-to-end task evaluation: run the whole coding task, verify the final result, and compare paired task outcomes and total attempted resource use rather than single-turn judgments or leaderboard averages.
- [CodeRouteBench](https://arxiv.org/abs/2612.10245) for quality-constrained cost comparison: only interpret lower usage as an advantage among arms meeting a pre-declared quality floor, and retain the success-cost frontier and incremental cost of added success.
- [LiteLLM Adaptive Router documentation](https://docs.litellm.ai/docs/adaptive_router) for documented learning behavior. The documentation is a claim to test, not evidence that the deployed learning logic receives a particular OpenCode outcome.

Pin the publication date, version or revision, and access snapshot for each source in the run registration. Record any benchmark adapter differences. Published leaderboard scores and prices from these sources are not local OpenCode outcomes and must not be substituted for them.

Existing internal context is in [routing research](../gateway/ROUTING_RESEARCH.md), the [routing and spend reference](reference/routing.md), [evidence and cost](explanation/evidence-and-cost.md), [feedback and telemetry](reference/feedback.md), and the [verification matrix](reference/verification.md). The repository does not currently contain an audited-job dataset for #131 or #133; obtaining authorized, reproducible jobs is a prerequisite, not something this protocol assumes exists.

## Estimands

- **Verified task success:** a task replicate passes every required acceptance check when a trusted evaluator runs the frozen checks against the final workspace after the session ends. It also requires no prohibited side effect or policy violation. An assistant claim, HTTP 200, tool success, partial test pass, or evaluator error is not success.
- **Provider use:** kept in three separate ledgers.
  - **API spend:** actually billed USD for paid API calls, reconciled with provider usage or invoices. Gateway admitted or estimated amounts are separate records. Unknown cache prices stay unknown or bounded, never zero.
  - **Subscription usage:** provider-native quota, credits, requests, or other allowance consumed from the subscription plan. Do not convert it to a shadow USD amount or add it to API spend. Fixed plan fees are shown separately.
  - **Physical use:** billable and refused model calls plus input, output, cache-read, cache-write, and separately reported reasoning tokens. This ledger includes every retry and router-internal call and is reported alongside each financial or quota ledger.
- **Success per unit of provider use:** report resource use per attempted task and per verified success for each ledger separately. Retain success rates as well as ratios. A ratio with no successes is undefined, and a low cost from fewer successes is not an improvement.
- **Routing error:** over- or under-routing relative to fixed-control task outcomes, as defined under [Routing errors by task type](#routing-errors-by-task-type).

No single composite score or exchange rate between money, subscription quota, latency, and success is allowed. Adoption may be justified by more verified success at no material resource increase, or by equal success at lower relevant usage. A quality gain bought with more usage needs a pre-registered acceptance threshold; it is not automatically an efficiency improvement.

## Comparison arms

All six arms use the same OpenCode build, model pool, permissions, tasks, and acceptance tests. Only the router, the named Postgres learning state, or the fixed routing control may differ.

| Arm | Routing behavior | Postgres learning state | Purpose |
| --- | --- | --- | --- |
| A. Current complexity | The current complexity configuration frozen at the starting revision, including the observed #133 defect | No Adaptive learning | Reproduces the present baseline; differences from B measure the defect, not Adaptive value |
| B. Corrected complexity | The smallest reviewed correction for #133, with classifier, pool, escalation, fallback, and budgets otherwise unchanged | No Adaptive learning | Primary comparator for whether learning adds value |
| C. Adaptive, clean | Pinned Adaptive Router implementation with the same approved pool and policies | Clean snapshot before each evaluation task | Cold-start performance |
| D. Adaptive, warmed | The same Adaptive implementation as C | Frozen snapshot learned only from the separate development set | Performance after learning |
| E. Fixed lower-tier | Pinned to one preregistered cheaper or lower-capability eligible deployment; no complexity or learning switch | None | Shows what choosing less resource would do, including quality loss |
| F. Fixed stronger-model | Pinned to the preregistered stronger deployment from the Sol spike in #131, if it remains in the approved pool; otherwise pause and register the replacement before outcomes | None | Upper-bound quality and cost anchor, not an Adaptive arm |

- **A and B:** keep the defect and correction as an explicit, audited diff. Do not combine the #133 fix with classifier, prompt, pool, effort, or fallback changes. If the correction cannot be isolated, the comparison is blocked.
- **C and D:** disable no capability that the comparison requires. Any extra classifier or scoring call is part of the treatment and is counted. Adaptive may use only approved models in the frozen pool; adding an unapproved router model invalidates comparability.
- **E and F:** choose the exact deployment and effort before evaluation. Their labels must follow approved capability and rate evidence, not observed task outcomes. They may use the same transport-level retries and budget admission as other arms, but not quality or complexity tier switching. Record any provider fallback separately.
- **Common policies:** use the same tool permissions, MCP connectors, sandbox, filesystem and network access, instructions and skills, compaction or DCP settings, maximum steps and timeouts, retry policy, concurrency, and budget caps. A fixed arm must not receive more budget or opportunity because its model costs more. Record denials, timeouts, and recoveries as outcomes.

## Frozen setup and task separation

Before any evaluation outcome is viewed, publish a run registration containing the following. Keep credentials and private paths out of it.

- Exact OpenCode executable, build/version, configuration hash, plugins, and permission manifest.
- LiteLLM version or commit, Adaptive Router component and docs snapshot, classifier model and revision, Postgres version, schema, and settings.
- Model-pool table: provider, deployment ID and model revision, effort, modalities, context/output limits, rate source, API or subscription classification, and approved fallback order.
- Budget windows and admission rules, shared limits, retry counts, caching settings, hardware, network conditions, and concurrency.
- A and B patch revisions, the exact E and F deployments, C/D adapter and snapshots, task manifests and acceptance-test hashes, and analysis code revision.
- The pre-registered quality margin, material usage benefit, acceptable latency change, feedback-agreement floor if learning uses feedback, task-type taxonomy, sample size, and primary analysis. If a threshold needed for a decision is not fixed before outcomes are accessible, an adoption decision cannot be made from that run.

A provider repoint, model revision change, unplanned configuration edit, or test change stops the affected block. Record the event and repair only by restarting under a new dated registration; do not silently pool unlike conditions.

### Task sets

Keep these disjoint and retain their manifests privately.

| Set | Source and role | Restrictions |
| --- | --- | --- |
| Reproduction | Authorized audited jobs from #131, #133, or recorded failures, with provenance and runnable environment | Reconstruct the defect, validate the harness, signals, and accounting. Never score these jobs as evaluation evidence |
| Development and warm-up | Separate synthetic or authorized development tasks not in the evaluation set | May set variance assumptions, test feedback probes, and build the warmed snapshot. Outcomes never enter the evaluation estimate |
| Held-out evaluation | Newly reserved synthetic tasks and/or authorized public benchmark tasks, frozen before execution | Never used for prompts, router tuning, classifier selection, implementation choices, or warm-up. Report source, split, version, and contamination risk |

The evaluation set must follow the TwinRouterBench end-to-end task pattern. Use its pinned tasks and task-level protocol where they can run through the same OpenCode harness; record every adapter deviation. In addition, reserve a private post-protocol synthetic set so public-task exposure is not the only evidence. If a benchmark cannot be executed as specified, report that limitation rather than substituting its published scores.

Use CodeRouteBench's quality-constrained comparison for the cost analysis over these locally observed arm outcomes. Preserve its quality floor and frontier logic; do not import leaderboard cost figures, convert subscription use to dollars, or compare only average cost across arms with different success.

Every evaluation task needs a trusted, automated acceptance suite that is not editable or readable as part of the agent's solution path. Validate that the initial workspace fails the relevant checks, a reference solution passes, and a defective variant fails. After the session, restore the trusted checks in a clean evaluator, run them, and retain pass/fail plus timeout and execution-error flags. Reject tasks with ambiguous requirements, missing checks, or unverifiable side effects before registration. Public benchmark tasks may have been seen during model training; paired comparisons still measure operational differences, but that contamination cannot establish generalization to unseen tasks.

## Postgres state and learning audit

### Clean and warmed snapshots

C and D must differ only in the frozen learned state stored in Postgres. Both use the same database version, schema, extensions, settings, tenant scope, and restore mechanism.

- **Clean:** start from a verified empty learning state, including all learner-owned tables, embeddings or caches, per-key or per-tenant scopes, and any persisted side state. Restart or flush services so no in-process state carries over. Record row counts or a privacy-safe digest showing zero learned records.
- **Warmed:** build the state in advance by sending only disjoint development tasks through the same OpenCode-to-gateway-to-learner path. Freeze a consistent database snapshot, record how many updates actually occurred, and verify that the snapshot restores identically. Do not hand-edit learned rows. If the development set does not populate the documented learner state, C and D are not actually distinguishable; stop and report that result.
- **Per-task isolation:** for the primary paired estimate, restore the arm's same clean or warmed snapshot before each task replicate, discard evaluation-induced updates, and clear non-durable runtime caches. This prevents earlier evaluation outcomes from leaking into later tasks. Keep database buffer or operating-system cache from becoming a hidden treatment variable.
- **Optional sequential check:** if online adaptation during a run is also studied, register fixed task sequences in advance. Snapshot only at sequence start, score each routing decision before its outcome arrives, and report sequence-position or learning-curve results separately from the primary per-task estimate. Do not use it to warm the primary evaluation.
- **Cost of warming:** report warm-up calls, tokens, API spend, subscription use, and time as a separate one-time setup cost. If a break-even horizon is stated, give its assumptions and expected task volume; never hide warm-up usage inside per-task figures.

### What reaches the learning logic

Before the evaluation, trace the actual path from OpenCode to the learner and inspect the Postgres writes. Use controlled fixture probes with known success, failure, API error, timeout, retry, tool failure, final-text success claim, and test pass/fail combinations. Inspect the learner's inputs, routing output, state before and after, and Postgres rows without exposing secrets or raw personal content.

Record, event by event, whether it was emitted by OpenCode, transmitted, accepted by the gateway, interpreted as task success or failure, and used to change learned state. Include the trusted acceptance result, conversation statements, tool or check failures, request HTTP status, streaming completion, latency, token/cost metadata, retries, duplicates, out-of-order events, and session end. Test process restarts, persistence after restore, key/tenant scoping, concurrent tasks, and behavior when Postgres is unavailable. Do not infer reachability from documentation or from a request succeeding.

The audit must establish at least which of these the learner actually uses:

1. Independent test or acceptance outcomes from the OpenCode environment.
2. The assistant's conversation claim or review-form feedback.
3. Request-level success, latency, cost, or token metadata from the gateway.
4. Only router-internal synthetic signals.

A router that learns from request completion but not verified task success cannot be credited with learning verified outcomes. Record whether that limitation matters to the decision.

### Documented-behavior comparison

Freeze the LiteLLM Adaptive Router documentation snapshot with the implementation revision. List each documented learning behavior relevant to the study in a check table: input signal, update trigger and timing, persistence and expiry, scope, Postgres behavior, clean-start and warm-up behavior, exploration or fallback, and failure handling. Mark every entry **observed**, **contradicted**, or **not observable**, citing the fixture or trace. Treat contradicted or unobservable material behavior as a limitation; the protocol does not assume the documentation matches the deployed version.

### Feedback agreement with test results

For every evaluation replicate with a learner or conversation feedback signal, compare that signal with the trusted acceptance outcome before any update is retained. Build a confusion matrix for test pass/fail versus feedback success/failure/missing, overall and by task type, arm, and state. Report false-success and false-failure rates, sensitivity, positive predictive value, and an agreement estimate with paired uncertainty. Inspect the signal reaching the learner separately from the assistant's raw claim when they differ.

Missing feedback is missing, not negative. Use dedicated development probes that claim completion while tests fail, and that finish without a clear conversation claim while tests pass, to characterize the mechanism; do not alter evaluation agents or tasks. If learning depends on feedback, the registration must set an acceptable agreement or false-success floor before the run. A failure to meet it blocks an adoption claim even if average success looks favorable.

## Measurement

### Calls, tokens, and retries

Reconcile every run from OpenCode task and request IDs through gateway attempts to provider usage and invoices. Count from the first task request through final answer, timeout, or terminal error, including classification, routing, title or summary generation, compaction, helper or child calls, streaming, and all retries. Deduplicate copied logs by attempt ID; do not merge retries into one call.

Report per arm and per task type:

- Upstream model calls, tool calls, retries, fallback attempts, denied or rejected attempts, and timeouts. Separate router/classifier calls from task-solving and helper calls.
- Input, output, cache-read, cache-write, and reasoning tokens, with reasoning shown as a breakdown if already included in output. Mark unavailable fields unknown rather than zero.
- Totals per attempted task and per verified success, including failed attempts. Unknown usage from failed or cut-off calls remains a visible uncertainty.

### API spend and subscription usage

Obtain API spend from provider billing, usage exports, or invoices matched to the isolated account and window. Show gateway estimates separately and reconcile discrepancies. Do not assign an assumed price to an unpriced cache or degraded route. If only a bounded price is documented, report a range.

Obtain subscription use from provider-native quota or usage records over isolated windows. Run serial blocks with no unrelated traffic, record baseline and ending quota, and attribute only what the provider exposes. If per-task attribution is unavailable, report block-level usage and mark task-level allocation unknown. Keep API spend and subscription usage in separate columns and conclusions; report fixed subscription fees separately. Warm-up use and failed or refused calls follow the same rules.

### Latency

Report wall-clock task latency from dispatch until final answer, timeout, or terminal failure, including routing, classification, all model and tool work, queueing, retries, and fallback. Report acceptance-test execution time separately. Use medians and upper quantiles as well as means, and treat timeouts as censored at the registered limit rather than silently dropping them. Hold host, network, account limits, and concurrency comparable across arms; record any provider or local queueing event.

### Routing errors by task type

Freeze a task-type taxonomy before the run, aligned with task metadata or the existing decision classes where applicable. Never define types after seeing which arm failed. Use the fixed lower-tier and stronger-model outcomes as observable anchors:

- **Over-routed:** the router chooses a higher-cost or higher-capability tier than the task needs, evidenced by the fixed lower-tier control successfully completing the same task replicate, without a permission, modality, or outage reason requiring the higher route. Record initial and final route separately.
- **Under-routed:** a lower tier than the stronger control is chosen and the task fails for capability or quality reasons while the fixed stronger control succeeds. If escalation later recovers the task, count the initial under-route and report the recovery separately.
- **Indeterminate:** both controls fail, neither outcome identifies a sufficient tier, a provider outage or permission failure masks model quality, or deployment attribution is missing.

Provider fallback caused by an outage is not over-routing. Use gateway deployment metadata and frozen mappings to identify the actual route; never infer it from response text. Report over- and under-routing counts and denominators by task type, with uncertainty, plus the initial route and escalation path. Stochastic model variation can make anchors noisy, so report replicate distributions rather than claiming a deterministic required tier.

## Execution and pairing

Each eligible evaluation task replicate runs under every arm on an identical starting workspace and environment snapshot. Run complete task blocks in randomized arm order, with order balanced across tasks and time, so provider drift and warm caches do not consistently favor one arm. Use fresh OpenCode state, homes, credentials or scoped keys, budgets, and workspaces per run; separate Postgres instances or schemas and credentials prevent cross-arm learning. Randomize or reset local caches; record unavoidable provider cache reuse and cache-token counts. Never let Adaptive see another arm's outcomes.

Model retries, fallback, compaction, and budget recovery inside a task are part of that arm's behavior and remain in the outcome. Rerun a whole block only for a proven pre-exposure harness failure that sent no model request and is unrelated to any arm. Every other timeout, crash, or provider error remains in the intent-to-treat analysis; post-randomization exclusions are not allowed. Record provider incidents and report a pre-specified sensitivity analysis without dropping them from the primary result.

Set the number of tasks and independent replicates from development variance and the smallest effect worth detecting for paired success and usage, not from evaluation outcomes. Keep the design powered for the primary corrected-complexity contrasts; fixed controls and rare task types may be descriptive. Stop only at the fixed sample size. Do not peek and stop early, and do not describe an underpowered inconclusive interval as proof of no effect.

## Analysis and uncertainty

Analyze paired task replicates as randomized, including all assigned runs. Report arm-level counts and paired differences against B corrected complexity; compare A with B to isolate the #133 defect. C and D versus B are the primary Adaptive questions. E and F bound the value of merely using less or more capable resources; differences from them are not Adaptive gains.

For binary success, report paired risk differences and intervals. For each resource ledger, report paired differences in total use per attempted task and, where defined, use per verified success. Retain totals, means, medians or quantiles, and the number of zero-success runs. Use task-level paired bootstrap or permutation methods that respect repeated replicates; pre-specify the method, replicate count, and adjustment for the two Adaptive states and primary ledgers. Provide two-sided 95% intervals, with simultaneous coverage for the declared primary family. Treat unclear intervals as inconclusive, not as equivalence or superiority.

Apply the quality-constrained comparison from CodeRouteBench to each ledger separately: display verified success against API spend and against subscription use, restrict savings claims to arms at or above the pre-registered quality floor, and report the incremental API spend or subscription units per additional verified success when success differs. Do not collapse the two ledgers into one ranking. Report paired success, calls, tokens, latency, and usage by task type with intervals; subgroup findings are explanatory unless pre-registered as primary. Report missing resource data and sensitivity analyses (outages, non-attributable subscription use, cache pricing, contamination, and harness deviations) alongside the primary result.

### Structural evidence gate

Before outcome analysis, pass the submitted B, C, and D evidence through the offline structural gate [`gateway/validate_adaptive_results.py`](../gateway/validate_adaptive_results.py). It checks only declared structure and internal consistency: identical pinned setup digests for OpenCode version and build, configuration, permissions, model pool, tasks, and acceptance; arm roles; distinct clean and warmed snapshots with zero clean learned records, positive declared development-set warm-up updates sent through the OpenCode–gateway–learner path without hand editing, and matching restore digests; complete B/C/D pairing by task and replicate; per-replicate snapshot restoration and runtime-cache clearing; and agreement between `verified_success` and trusted acceptance status with no prohibited side effect or policy violation.

A valid result is a completeness gate, not outcome evidence. The gate does not authenticate digests or audit provenance, inspect arms A, E, or F, verify learned-row correctness, reconcile spend or tokens, or compute success, intervals, latency, or routing errors. A failure blocks analysis and is repaired in the registration, not by weakening validation.

## Decision criteria

The final report must choose one of three dispositions and tie it to the pre-registered thresholds and observed intervals. A favorable point estimate alone is never adoption evidence.

| Disposition | Required evidence |
| --- | --- |
| **Adopt Adaptive Router** | The frozen registration and audits pass. Warmed Adaptive meets the pre-registered success floor versus corrected complexity (warmed-vs-B interval supports non-inferiority or improvement), and clean-start performance either meets the same floor or a registered safe warm-up procedure bounds cold start. At least one relevant resource ledger improves per verified success, or success rises at a pre-registered acceptable incremental resource cost, with the other ledger and latency not materially worsened. The learning audit confirms relevant outcomes reach the learner, feedback meets its agreement floor, and the result is not the #133 fix or a fixed-control effect. Over- and under-routing do not show material harm in important task types, and rollback and isolated deployment are available. |
| **Continue testing** | Evidence is promising but not decision-grade: intervals cross the success or usage thresholds; only warmed or clean state works; warm-up cannot yet be built; feedback reach or agreement is unverified; usage data or attribution are incomplete; benchmark exposure or a single provider window limits generalization; or quality, latency, and resource trade-offs require a new registered threshold. Keep current production routing and gather evidence on newly reserved tasks. |
| **Retain complexity routing** | Corrected complexity is better on the quality-constrained frontier, Adaptive fails the success floor or uses materially more relevant resources, feedback is too unreliable or routing errors worsen, clean/warm behavior cannot be established, or an adequately powered evaluation shows no worthwhile benefit. Retain the corrected complexity baseline. The separate #133 correction is a correctness decision and is never counted as evidence for Adaptive. |

If quality improves only with more usage or usage falls only with worse quality, report it as a trade-off and use the pre-registered CodeRouteBench floor and acceptance threshold; otherwise the disposition is further testing or retention. If an unexplained safety, quality, or attribution failure appears, prefer retention or further testing over adoption regardless of average spend.

## Reporting and reproducibility

Publish the setup and protocol before outcomes, then publish results regardless of direction. Keep prompts, raw task fixtures, audited jobs, private repository paths, credentials, account IDs, and raw database rows out of shared reports; use aggregate counts, hashes, and private references. Apply the [benchmark privacy limits](how-to/benchmark-privacy.md) to any shared task manifest.

The result report must include:

1. Exact setup, revisions, patches, model pool, permissions, budgets, task provenance, frozen thresholds, deviations, and any missing or unavailable inputs.
2. Paired verified success by arm, overall and by task type, with differences, uncertainty, and timeout/error counts.
3. API spend and subscription usage in separate tables, with fixed fees, warm-up costs, unknown fields, reconciliation status, and cost per attempted task and per verified success.
4. Total calls and tokens including retries, separately identifying router/classifier, task, helper, failed, and cache activity.
5. Task latency including retries and timeouts, with acceptance-test time separated.
6. Clean/warm Postgres verification, documented-behavior status, observed learning-input trace, and conversation-feedback versus test-result agreement.
7. Over- and under-routing by task type, including initial route, escalation, recovery, and indeterminate cases.
8. The CodeRouteBench-style quality-constrained success–cost view for each resource ledger, the decision rule outcome, limitations, and the chosen disposition with rollback conditions.

Retain the frozen configs, analysis code, and private snapshots under access control so authorized reviewers can reproduce the computation. This protocol creates no routing change. Any future adoption still follows the deployment and rollback checks in [deploy a configuration change](how-to/deploy-config.md) and the authorized live verification rules in the [verification matrix](reference/verification.md). Automatic suites and this design-only document must not spend provider credits or alter user state.
