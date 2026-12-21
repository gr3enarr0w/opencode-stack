# Compare personal model intelligence, usage, and cost

Use this report-only copy to compare the Artificial Analysis overall Intelligence
Index with Go Plus monthly usage or non-Go dollar cost. It does not invoke models
or change routing or the earlier published-coding scorer.

```sh
runtime="$HOME/.config/rex/gateway/runtime"
"$runtime/litellm-venv/bin/python" -B gateway/score_personal_usage.py --live \
  --output "$runtime/personal-intelligence-usage-$(date +%s).json"
```

- **Quality:** Use the exact Artificial Analysis model variant when available.
  Max is preferred where verified; non-Max and unspecified publisher settings
  are labeled, not treated as verified High/Max on your own route. Missing
  Index scores stay blank. Coding and calibration scores are not substitutes.
- **OpenCode Go Plus:** Show estimated monthly requests, not dollar cost.
  [OpenCode's public table](https://opencode.ai/console/go) shows an estimate
  for a five-hour window. [That window is 20% of monthly usage](https://opencode.ai/docs/console/go/#usage-limits),
  so multiply by five. These are typical API requests and one shared allowance,
  not a guarantee or separate quota for each model. Do not transfer the
  Step 5 estimate to the distinct Step 5 Preview route.
- **ChatGPT through Codex:** Show $0 additional cost for the explicitly mapped
  ChatGPT subscription aliases while covered by the subscription. This is not
  an API price and does not mean unlimited usage.
- **Claude:** Show [standard uncached API list prices](https://platform.claude.com/docs/en/about-claude/pricing)
  as a reference, not a claim about the school subscription's bill. A dollar
  estimate per API request requires explicit `--uncached-input-tokens` and
  `--output-tokens`; a Haiku request above 100,000 uncached input
  tokens uses the published long-input price. Cached, batch, and Fast pricing
  are outside this estimate. Other unknown prices remain blank.

Use `--roster` to compare offline with a saved LiteLLM model list.
For a subsequent publisher refresh, supply a reviewed evidence snapshot with
`--evidence`. This report does not choose or change tier pairs.

The report retains the route alias and records the benchmark match and its
provenance. Coverage counts show exact matches before resolution and scored
matches afterward; ambiguous matches remain unscored. Reviewed snapshots may
provide `intelligence_aliases` mapping a route ID to an object with `target`
(an intelligence key) and `source` (provider or publisher evidence). Do not
use an alias to transfer a score between releases or effort variants without
evidence that they are equivalent. Normalization only removes a known operator
prefix and punctuation differences; it preserves all name components.

For a rolling alias, include `observed_model` in its evidence entry with the
concrete upstream model ID covered by the source. Add the independently
observed upstream ID as `observed_model` in that route's saved roster row. The
report attaches the score only when these IDs agree. An alias ending in
`-latest` requires this evidence and observation automatically. A changed or
unobserved rolling alias stays unscored.

### Review an operator prefix

When an operator consistently adds a prefix to its published model IDs, add
an optional `operator_prefixes` mapping to the offline evidence JSON. Use a
source you have checked. This synthetic example shows the format.

```json
{
  "operator_prefixes": {"vendor-": "Example operator catalog, 2026-12-01"},
  "intelligence": {"luna-6.1": {"index": 42}}
}
```

The report keeps the original route ID and records the prefix and source in
`identity_match` for a resolved match. Only one configured prefix can be
removed. Exact IDs and reviewed aliases take precedence. Conflicting candidates
remain ambiguous. A new version, date or effort needs separate evidence.
A rolling alias still requires a matching current observation. Prefix mappings
do not change costs, permissions or routing.
