# OpenCode and LiteLLM checklist

Track remaining work in the linked issues. Mark work complete only after recording the relevant [verification](../docs/reference/verification.md).

## Provider-independent status

The checkout contains the OpenCode and LiteLLM stack, local classification and feedback, and fixture tests. The existing installation uses `~/.config/rex/gateway`, `~/.config/opencode`, and user LaunchAgents in `~/Library/LaunchAgents`. Changes in the checkout do not deploy automatically. [Set up a new Mac](../docs/how-to/set-up-a-new-mac.md) with an authorized provider; fresh-device setup remains manual and has not been verified end to end.

## Remaining work

**Historic merges.** Read-only GitHub reconciliation at `main` [`3761987`](https://github.com/gr3enarr0w/opencode-stack/commit/3761987) records PRs [#112](https://github.com/gr3enarr0w/opencode-stack/pull/112)–[#130](https://github.com/gr3enarr0w/opencode-stack/pull/130) merged through [#282](https://github.com/gr3enarr0w/opencode-stack/pull/282). Merging does not establish issue acceptance or close an issue. Since that snapshot, PR [#283](https://github.com/gr3enarr0w/opencode-stack/pull/283) merged on [`1b9d316`](https://github.com/gr3enarr0w/opencode-stack/commit/1b9d316) for [#195](https://github.com/gr3enarr0w/opencode-stack/issues/195).

**Current acceptance.** At `3761987`, the tracker open list includes [#4](https://github.com/gr3enarr0w/opencode-stack/issues/4), [#5](https://github.com/gr3enarr0w/opencode-stack/issues/5), [#6](https://github.com/gr3enarr0w/opencode-stack/issues/6), [#7](https://github.com/gr3enarr0w/opencode-stack/issues/7), [#8](https://github.com/gr3enarr0w/opencode-stack/issues/8), [#10](https://github.com/gr3enarr0w/opencode-stack/issues/10), [#13](https://github.com/gr3enarr0w/opencode-stack/issues/13), [#19](https://github.com/gr3enarr0w/opencode-stack/issues/19), [#27](https://github.com/gr3enarr0w/opencode-stack/issues/27), [#42](https://github.com/gr3enarr0w/opencode-stack/issues/42), [#43](https://github.com/gr3enarr0w/opencode-stack/issues/43), [#47](https://github.com/gr3enarr0w/opencode-stack/issues/47), [#53](https://github.com/gr3enarr0w/opencode-stack/issues/53), [#63](https://github.com/gr3enarr0w/opencode-stack/issues/63), [#91](https://github.com/gr3enarr0w/opencode-stack/issues/91), [#133](https://github.com/gr3enarr0w/opencode-stack/issues/133), [#135](https://github.com/gr3enarr0w/opencode-stack/issues/135), [#139](https://github.com/gr3enarr0w/opencode-stack/issues/139), [#140](https://github.com/gr3enarr0w/opencode-stack/issues/140), [#147](https://github.com/gr3enarr0w/opencode-stack/issues/147), [#150](https://github.com/gr3enarr0w/opencode-stack/issues/150), [#151](https://github.com/gr3enarr0w/opencode-stack/issues/151), [#155](https://github.com/gr3enarr0w/opencode-stack/issues/155), [#158](https://github.com/gr3enarr0w/opencode-stack/issues/158), [#162](https://github.com/gr3enarr0w/opencode-stack/issues/162), [#163](https://github.com/gr3enarr0w/opencode-stack/issues/163), [#165](https://github.com/gr3enarr0w/opencode-stack/issues/165), [#185](https://github.com/gr3enarr0w/opencode-stack/issues/185), [#186](https://github.com/gr3enarr0w/opencode-stack/issues/186), [#187](https://github.com/gr3enarr0w/opencode-stack/issues/187), and later issues. Acceptance remains tracked in those issues and the [verification matrix](../docs/reference/verification.md); a merged PR does not satisfy acceptance by itself.

The first milestone remains open. Model matching in [#17](https://github.com/gr3enarr0w/opencode-stack/issues/17) is complete. Continue provider configuration in [#4](https://github.com/gr3enarr0w/opencode-stack/issues/4). The milestone requires OpenCode to use only configured accounts, explain its model selection, respect spending limits, and safely reselect after a model or allowance change. It also requires MCP tool discovery and an authorized LiteLLM call from OpenCode, with denial after access is revoked. Verify local fixtures first, then the effective configuration on a Mac with a rollback path.

## Ongoing maintenance

- [ ] **Verify model evidence before live promotion.** Follow [model intake](README.md#add-or-update-a-model) to match published observations to exact variants and confirm endpoint eligibility and capability. Use published results for ranking and fixtures for gateway behavior. Preserve current routing when the evidence is incomplete. Discovery does not authorize promotion.

## EnMaaS deployment history and examples

The entries below record work on the existing Mac. They are not default provider settings or evidence that a fresh installation is ready. See the [gateway runbook](README.md) for deployment details and the [model comparison](COMPARISON.md) for benchmark results.

### Deferred routing research

- [ ] **Verify token savings and the direct-frontier rule.** Evaluate a read-only free OpenCode helper, stable cache prefixes, and bounded tool results. Compare whole-task cost and verified outcomes for direct frontier and one quality escalation. See the [research evidence and implementation plan](ROUTING_RESEARCH.md).
- [ ] Improve the cost ranking with measured gateway usage. Use end-to-end EnMaaS cost per verified completed task, with separately tracked input, cache reads, cache writes, and output. Include failed attempts, helpers, and compaction. Keep publisher estimates and fixed token-mix estimates separately labeled. Compare matched task classes, exact efforts, and coverage, and document uncertainty before changing the model order or enabling automatic Astra-first.

### Completed setup on the existing Mac

- [x] **Audit upstream skills and build the proposed catalog.** Reviewed all 4,807 candidates with local Strands. The proposed catalog contains 3,984 entries after the follow-up and scope review. See the [review and decisions](SKILL_DEDUPLICATION.md). Adoption into the live stack remains a separate step.

- [x] **Create the local OpenCode stack Git repository.** Tracked source, templates, vendored dependencies and skills, docs, and tests. Kept the running installation at its existing paths and kept credentials and runtime state local. Verified the checkout with the unit, regression, and local integration runner.
- [x] **Verify a production Atlassian write.** Created one synthetic Confluence page in the authorized personal space through LiteLLM’s shared MCP. A read-back confirmed its title and test marker. The page remains in place.
- [x] **Complete Engram feedback capture for Strands.** Explicit Approve, Reject, and Defer are exportable for preferences and reviewed routing, tool, and skill decisions. Dismissal creates no label. Isolated native OpenCode form tests passed for preferences and all three observed decision types. A private unified JSONL command exports reviewed labels for later training.
- [x] **Enable image attachments on OpenCode’s work alias.** Verified Muse Spark Open and Inkling 2 Small with synthetic images through EnMaaS, then verified an attached PNG through the installed OpenCode CLI and live LiteLLM. Image requests use the verified vision route.
- [x] **Review OpenCode V2 Intro and Configure.** Reviewed the complete list supplied in chat, including Warming, against the active local setup. See the [OpenCode V2 setup review](OPENCODE_REVIEW.md).
- [x] **Verify DCP and sprint handoffs.** Isolated OpenCode tests exercised DCP compression, native auto-compaction, and private checkpoint persistence after restart. DCP preserved the objective, acceptance criteria, decisions, test results, and open issues in the next turn. Milestone and pre-DCP note updates are agent-instructed, and native compaction automatically saves its completed checkpoint. See [context management verification](README.md#context-management-and-sprint-handoffs).
- [x] **Review skill sources and decide where skills live.** Reviewed the three upstream repositories, sampled representative workflows, identified the duplicate browser-testing skill, and chose `opencode/upstream-skills/` for approved skills. See [skills source review](SKILLS_REVIEW.md).
- [x] **Record the curated skill catalog.** The 59 approved core, ancillary, and tool workflows are listed with their source and triggers in the [catalog](opencode/upstream-skills/catalog.json). The [comparison](SKILLS_REVIEW.md#lifecycle-candidate-decisions) records the candidate decisions.
- [x] **Install and configure the selected skills.** OpenCode has allowlist entries for all 59 workflows. Strands has catalog-backed triggers. Slack and Google Workspace require approved connections before their skills can use live tools.
- [x] **Verify that OpenCode can load all 59 skills.** Isolated OpenCode V2 fixtures loaded every skill through the native skill tool with synthetic inference. The long Skill Creator tool response was verified in the compaction input. Already-open session behavior remains unverified.
- [x] **Verify representative Strands skill selection.** Nine eligibility fixtures passed. Local Strands picked browser testing, SQL impact analysis, and documentation drift audit, and skipped an unrelated request.
- [x] **Make all 59 skills selectable by Strands.** The local model passed 68 synthetic cases, including one positive case per skill plus overlap and no-skill cases. An isolated OpenCode session then loaded Slack, GitHub Release, and Google Docs after Strands selected them. Live connectors and already-open sessions were not tested.
- [x] **Implement and test workload model ranking.** The catalog reports available means and coverage and fits shared-evidence rankings behind an incumbent-change guard. Local ranking, tier restrictions, and outage fixtures passed. See the [ranking design](README.md#workload-ranking-design).
- [x] **Run the daily change-gated Artificial Analysis refresh.** The Keychain-backed LaunchAgent published a private snapshot of 800 models on its first launchd run. The job now requests only the Free model catalog. The public December 14 panel is recomputed separately, and the outage fixture passed.
- [x] **Check for new model IDs daily.** The read-only LaunchAgent tracks Artificial Analysis Free IDs, credential-visible EnMaaS IDs, and published entries from all eight benchmark feeds. Discovery alone does not rebuild the scoreboard. Register the EnMaaS alias for LiteLLM testing, call it through the testing key, and add it to reviewed evidence only after it passes. Reuse saved results and avoid rerunning benchmark suites.
- [x] **Import all eight public benchmark sources.** An authenticated local launchd run imported fresh public results from Harbor, both Scale leaderboards, ReviewBench, LongBench v2, BFCL, Vals, and LiveCodeBench. These imports are read-only and report-only.
- [x] **Pilot calibration of public model scores.** All 80 requests across four free routes completed through the persistent OpenCode key. The three calibrated scores and their equal blend tied the baseline on held-out coding cases. The pilot did not establish production weights. See the [pilot results](COMPARISON.md#free-route-calibration-pilot).
- [x] **Pilot long-context comprehension and multi-step tool recovery on free models.** All four free routes passed both synthetic repository comprehension tasks at three context sizes, the two-step tool fixture, and the harness-driven recovery fixture. See [free workflow pilots](COMPARISON.md#free-model-workflow-pilots).
- [x] **Pilot executable repository tasks on free models.** Four free routes attempted six synthetic Python patches with regression and acceptance checks. Twenty of 24 attempts passed and every task was solved by at least one route. See [repository patch results](COMPARISON.md#repository-patches-with-executable-checks).
- [x] **Verify OpenCode task outcome signaling.** An isolated OpenCode V2 session streamed a failed shell test, an edit, and a repeated failure, then emitted one escalation signal with the original task ID. The installed gateway fixtures exercised the one-escalation guard. Paid recovery remains under the activation verification below.
- [x] **Publish model rankings by workload.** Published nine tracks from the saved catalog. Coding uses the available mean, which had a 0.981 Spearman correlation with the Artificial Analysis Intelligence Index across 15 matched models. Free and paid coding candidates have separate outputs. The paid output also includes company-rate cost estimates. See [published workload rankings](COMPARISON.md#published-workload-rankings).
- [x] **Complete the frozen paid benchmark.** Recorded 20 outcomes per paid model through the dedicated testing key and retained free results. See [paid scores](COMPARISON.md#paid-benchmark-results).
- [x] **Define when to use free or paid models.** Keep Strands 2B for complexity and use meaningful failed checks or repeated no-progress tool failures for one quality escalation. Simple's paid exception is availability only. Reasoning has a separate ordered provider failover. Automatic Astra-first is deferred pending evidence from comparable tasks.
- [x] **Activate the approved tier map and verify paid routing.** The five paid presets passed live smoke testing. The production `work` alias streamed an Inkling response and a separate Haiku escalation, with spend recorded on the paid attempt. The standalone Simple outage chain into Luna and free recovery at the cap passed local fixtures. Production and testing use the existing $250 and $40 monthly windows.

### Routing implementation subtasks

- [x] Record the current ranking decision. Keep the published available-mean quality ranking and the planned Reasoning order for now. Published whole-task costs differ by workload and lack a matched OpenCode and EnMaaS comparison. See the [research ledger](ROUTING_RESEARCH.md).
- [x] Complete the paid availability path. The native chain is live, and a loopback provider fixture verified the isolated Simple-only Luna branch after three free outages.
- [x] Verify per-attempt paid budget enforcement and free recovery. Near-cap native reservation under concurrency and same-key OpenCode recovery passed local fixtures.
- [x] Connect OpenCode outcome signals and enforce one quality escalation per task. Enabled for fresh OpenCode processes and verified signal delivery and deduplication in isolated fixtures.
- [x] Cover signal replay, tier transitions, and Simple provider cooldowns. OpenCode resends unacknowledged signals, a previous upgrade does not suppress Reasoning’s Neon default, and the Luna guard accepts verified current cooldown evidence for bounded text chat. Observe classified tiers in the private usage log before considering any change to reclassification timing.
- [x] Add metadata-only task usage and outcome measurement. The real OpenCode fixture confirmed the free helper and output cap. The live gateway recorded an actual free deployment and token usage for the streamed tool call.
- [x] Run integrated local fixtures and verify the deployed free path. The gateway and OpenCode fixtures passed. Scoped live discovery and a free streamed tool call passed. See [deployed behavior and rollback](README.md#routing-behavior).

### Live tier map

This is the tier map recorded for the EnMaaS rollout.

| Tier | Free candidate | Paid candidates in rollout order |
| --- | --- | --- |
| Simple | Muse Spark Open Xhigh → Inkling 2 Small → GLM 5.3 Max | GPT-6 Luna at provider default, after confirmed outages on all three free routes |
| Medium | Inkling 2 Small | Claude Haiku 5.5 Max |
| Complex | GLM 5.3 Max | GPT-6.2 Sol Xhigh |
| Reasoning | GLM 5.3 Max for degraded recovery | Gemini 4 Neon Xhigh → Claude Opus 5.5 Max → GPT-6.2 Astra Xhigh |

The rollout used four tiers and ordered provider-error fallbacks within Reasoning. It ranked quality by the coding mean, broke close calls with the AA Intelligence Index, and used EnMaaS company rates for cost.

### Other verified behavior on the existing Mac

- OpenCode reached LiteLLM through `work`, with local Strands 2B classification.
- The shared LiteLLM MCP connection exposed search and call for Grounded Docs, Artificial Analysis, and Atlassian.
- The local LiteLLM response cache served opt-in exact repeats.
