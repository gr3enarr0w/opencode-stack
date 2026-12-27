# Experiments and design proposals

These documents describe optional comparison work and design proposals. They do not change production routing by themselves. Use the [tutorials](tutorial.md), [how-to guides](how-to.md), [reference](reference.md), and [explanations](explanation.md) for the installed stack, measured behavior, and operations.

## Design proposals

| Document | Status | Purpose | Issue |
| --- | --- | --- | --- |
| [Adaptive Router evaluation protocol](adaptive-router-evaluation.md) | Design only; no evaluation has run | Protocol for comparing Adaptive Router with current and corrected complexity routing | [#135](https://github.com/gr3enarr0w/opencode-stack/issues/135), motivated by [#131](https://github.com/gr3enarr0w/opencode-stack/issues/131), baseline defect [#133](https://github.com/gr3enarr0w/opencode-stack/issues/133) |
| [Auto context and prefix reuse matched comparison](auto-context-comparison.md) | Design only; no measurements yet | Matched context-window, prefix-reuse, and compaction comparisons; tracing is a prerequisite | [#214](https://github.com/gr3enarr0w/opencode-stack/issues/214), tracing [#215](https://github.com/gr3enarr0w/opencode-stack/issues/215), counters [#195](https://github.com/gr3enarr0w/opencode-stack/issues/195), cost [#6](https://github.com/gr3enarr0w/opencode-stack/issues/6) |
| [Retail KPI scenario contract](retail-kpi-scenarios.md) | Design only; synthetic contract and validation fixtures, no generation or training | Versioned lifecycle, KPI units/formulas, decision policy, worked scenarios, and held-out family coverage | [#242](https://github.com/gr3enarr0w/opencode-stack/issues/242) |

## Offline and local experiment tools

These commands use recorded inputs or local fixtures. They establish modeled behavior, not live provider availability, quality, or cost.

| Document | Status | Purpose | Issue |
| --- | --- | --- | --- |
| [Compare classifier variants offline](how-to/classifier-variants.md) | Offline recorded-decision comparison | Promotion gates for stock, retrieval-only, and trained classifiers; the live export/load pilot remains separate | [#12](https://github.com/gr3enarr0w/opencode-stack/issues/12), training [#18](https://github.com/gr3enarr0w/opencode-stack/issues/18) |
| [Local classifier comparison](local-classifier-comparison.md) | Explicitly invoked local comparison | Compares local SystemOne classifiers on synthetic cases; not production quality evidence | |
| [Replay matched context policies offline](how-to/context-replay.md) | Offline fixture; separate loopback OpenCode fixture | Synthetic context accounting and constraint retention; not provider cache or model quality | [#8](https://github.com/gr3enarr0w/opencode-stack/issues/8) |
| [Replay LiteLLM tier selections offline](how-to/replay-tiers.md) | Offline snapshot replay and local CLI check | Rehearses tier selection from a saved account roster and pricing snapshot | [#7](https://github.com/gr3enarr0w/opencode-stack/issues/7) |
| [Reconcile synthetic model costs offline](how-to/model-costs.md) | Offline fixture | Reconciles supplied attempts, rates, and account terms without provider discovery or live billing | |
| [Validate and execute matched delivery comparisons](reference/verification.md#validate-matched-delivery-comparison-evidence) | Offline fixture harness and structural gate; explicit manual runner for live observations | Compares direct and orchestrated Auto tasks with independent executable acceptance and retained failures; scripted output is not model quality evidence | [#163](https://github.com/gr3enarr0w/opencode-stack/issues/163) |
| [Describe workloads and check synthetic counterparts locally](how-to/benchmark-privacy.md) | Local privacy gates; upstream RPG-Encoder execution pending | Band extraction, outbound sanitization, local opaque upstream graph provenance/ledger adapter, and synthetic counterpart manifest checks; not generation or release approval | [#211](https://github.com/gr3enarr0w/opencode-stack/issues/211), manifest gate [#63](https://github.com/gr3enarr0w/opencode-stack/issues/63) |
| [Review the upstream skills catalog prompt](prompts/review-upstream-skills.md) | Reusable prompt | Reviews upstream skill catalogs before curating entries | |

## Trials and live comparisons

These paths need a running service or explicitly authorized requests. Record any hosted request separately from fixture evidence.

- [Try the stack alongside OpenCode](how-to/trial.md) keeps a separate client profile and sessions against another running gateway; automatic service setup is tracked in [#13](https://github.com/gr3enarr0w/opencode-stack/issues/13).
- [Evaluate model candidates and check paid admission](how-to/evaluate-models-and-budgets.md) runs the personal calibration and published-score reports and requires separate authorization for paid smoke checks. Paid admission for generated profiles is tracked in [#5](https://github.com/gr3enarr0w/opencode-stack/issues/5).
- [Compare personal model intelligence, usage, and cost](how-to/compare-personal-usage.md) is a report-only comparison of quality evidence, usage, and cost; it does not invoke models or change routing.
- [Freeze and check a public SWE-bench Verified Harbor subset](how-to/harbor-swe-bench.md) validates its manifest offline; a live Harbor replay remains separate.
- [Run the bounded effort comparison](how-to/provider-profiles.md#run-the-bounded-effort-comparison) is an explicit manual opt-in through one existing gateway; it reports quality, latency and token counts for synthetic fixtures and never enables effort routing automatically.

[Documentation index](../README.md)
