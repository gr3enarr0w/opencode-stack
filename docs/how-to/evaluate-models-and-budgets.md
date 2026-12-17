# Evaluate model candidates and check paid admission

Use this procedure for a new model or materially changed preset. Existing production aliases stay in place while you collect evidence.

## Benchmark the personal native LiteLLM catalog

The personal profile shares the routing calibration cases and exact JSON scorer with the work profile. It selects models from the native gateway's active catalog on this Mac, not from the EnMaaS roster. It does not change production priorities, effort settings, or model access.

```sh
cd "$HOME/Development/opencode-stack"
runtime="$HOME/.config/rex/gateway/runtime"
"$runtime/litellm-venv/bin/python" -B gateway/calibrate_routing.py --personal \
  --output "$runtime/personal-calibration-$(date +%s).json"
```

The default screen runs one existing case each for debugging, implementation, planning, and review on each eligible model. Use `--personal-full` for every fixture or `--discover-only` to list active registrations without calling models. Use a fresh output file for each run. Reports distinguish transport or authorization failures from incorrect answers.

Go uses the existing native gateway's scoped key. For Claude, the benchmark uses Claude Code with the school OAuth login, a transient Claude-only LiteLLM key, and a session-local request for high effort. The CLI does not report effective effort, and the account may cap it. A model registered without an approved benchmark login is reported as untested; the benchmark does not call a paid API-key fallback. Results are comparable on the same prompts and scoring, but elapsed times include the client path and are not pure provider latency.

## Score the full personal roster against posted benchmarks

Run the existing public-mean calculation against every registered personal model:

```sh
runtime="$HOME/.config/rex/gateway/runtime"
"$runtime/litellm-venv/bin/python" -B gateway/score_personal.py --live \
  --local-dir "$runtime" --output "$runtime/personal-published-scores-$(date +%s).json"
```

Use `--roster` with a saved model list for an offline run. The report uses the [original panel](../../gateway/public-benchmarks-2026-12-14.json) plus [reviewed personal model evidence](../../gateway/personal-public-benchmarks.json). It keeps the published average, the number of observed benchmarks, and saved local calibration scores separate. Unmatched versions and missing scores stay visible; a different revision or effort does not fill the gap. Published model-page scores without a per-test effort label do not establish High or Max operation on the local route. A local retest never replaces the original result. The run makes no inference calls and does not edit routing or assign tiers.

## Discover and evaluate a model candidate

From the installed gateway directory, run discovery on demand:

```sh
cd "$HOME/.config/rex/gateway"
sh run-catalog.sh --discover-only
```

This uses the configured Keychain and gateway references to check for identifiers. Check the resulting discovery reports in the installed `runtime/` directory. For a candidate, record the exact endpoint, model ID, effort, modalities, scope, and token rates. Compare matching public benchmark evidence with the current route. Follow the [model intake runbook](../../gateway/README.md#add-or-update-a-model) to prepare a testing-only deployment and verify access, routing, and budget behavior. Live billable smoke checks require authorization and the separate testing key. Promote the candidate only after these checks pass.

### Refresh and verify the benchmark snapshot

After matching the reviewed evidence in [the pinned panel](../../gateway/public-benchmarks-2026-12-14.json) and updating the installed inputs, run a change-gated refresh from the installed gateway directory:

```sh
cd "$HOME/.config/rex/gateway"
sh run-catalog.sh --skip-unchanged
```

Check `runtime/catalog.json` for the exact variant, benchmark coverage, quality score, and company rate estimate. Compare with the last valid snapshot when a feed is unavailable. Keep inaccessible or missing observations unknown. A catalog result supplies benchmark evidence. It does not grant endpoint access or change the paid production roster.

## Check prices and budget before a paid verification

1. Match the exact deployment and reasoning effort to your approved upstream price sheet. Compare it with the deployment's configured per-token cost. This Mac's EnMaaS example keeps the company rates in [enmaas-pricing.csv](../../gateway/enmaas-pricing.csv) and the corresponding config in [litellm.json](../../gateway/litellm.json). Convert prices quoted per million tokens by dividing by 1,000,000.
2. Confirm the intended key has enough balance under its existing budget window. Use the provisioned production and testing windows for your installation. This Mac's example starts each calendar-month window at 00:00 UTC on the first day and budgets $250 for production and $40 for testing.
3. Review the paid reservation and fallback cases with `./test.sh`. Before an authorized billable smoke test, choose a bounded prompt that tests the capability at issue and use the testing key. Confirm the actual model, admitted spend, result, and token usage afterward.
4. Treat cache rates or other usage charges as unknown until the provider verifies them. If an exact rate, eligibility check, or reservation is missing, keep the candidate out of production. On budget denial, verify the free-route recovery using the isolated fixture. Avoid spending through a cap just to test it.

## Decide whether a candidate is ready to promote

| Check | Evidence to retain locally |
| --- | --- |
| Identity and eligibility | Exact provider endpoint, model identifier, effort, and credential-visible deployment scope. |
| Capability | Authorized results for the operations it must serve, such as streaming, tool calls, or images. |
| Ranking | Matched published evidence, coverage, and a comparison with the current eligible route. |
| Price and admission | Verified company rates and a passing budget reservation check for any paid route. |
| Operational fit | A reviewed config diff, fallback and budget-denial fixtures, and a previous working config for rollback. |

Apply a production change only after these checks pass. Keep the candidate in testing scope until then. See [Deploy a configuration change](deploy-config.md).

[All how-to guides](../how-to.md)
