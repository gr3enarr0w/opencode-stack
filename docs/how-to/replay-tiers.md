# Replay LiteLLM tier selections offline

Run from the repo root with an explicit replay time. The CLI reads one local JSON file and prints a report to stdout; it does not contact providers or read or change gateway configuration.

```sh
python3 gateway/replay_tiers.py --snapshot account-roster.json --at 2026-12-21T12:00:00Z
```

## Prepare a snapshot

Use a single account and a consistent task definition across routes. The following is synthetic example data, not a rate card or benchmark claim:

```json
{
  "schema": 1,
  "account": "local-account-alias",
  "captured_at": "2026-12-21T12:00:00Z",
  "aa": {
    "version": "example-version",
    "as_of": "2026-12-20T00:00:00Z",
    "source": "example AA export",
    "scores": {"model-a-1": 50, "model-b-2": 60, "model-c-3": 70}
  },
  "roster": [
    {"id": "unlimited-route", "model": "model-a-1", "kind": "unlimited", "status": "available",
     "price": {"usd_per_task": 0, "source": "account plan and task estimate"}},
    {"id": "included-route", "model": "model-b-2", "kind": "included", "status": "available",
     "price": {"usd_per_task": 0, "source": "account plan and task estimate"},
     "allowance": "shared", "units_per_task": 2},
    {"id": "paid-route", "model": "model-c-3", "kind": "paid", "status": "available",
     "price": {"usd_per_task": 0.15, "source": "account rates and task estimate"}}
  ],
  "allowances": {
    "shared": {"remaining_units": 200, "valid_until": "2026-12-21T17:00:00Z", "source": "account meter"}
  },
  "paid_budget": {
    "remaining_usd": 0.20, "valid_until": "2026-12-21T17:00:00Z", "source": "operator budget"
  }
}
```

- Use actual LiteLLM deployment IDs, not virtual `auto` or `work` routes. Set `model` to the observed concrete release and configuration (including effort where it matters), not the deployment alias or a moving `latest` label. The existing identity matcher uses exact IDs first, then unambiguous normalization. Use one Artificial Analysis (AA) Intelligence Index version and one evidence date per snapshot; do not merge versions or infer scores for unmeasured releases.
- Set availability to `available`, `outage`, or `unknown` from this account's observation. Set the plan kind from the account's entitlement, not the provider name. Supply comparable USD estimates per whole task (including estimated multiple requests if applicable), not rates per token or per request. Use zero only where supported by account evidence; paid estimates must be positive. Use JSON numbers, not numeric strings.
- `allowances` and `paid_budget` are optional. An included route needs its pool reference and a positive `units_per_task` in the same units as `remaining_units`. Reference the same pool for routes sharing allowance. Use the binding window if known; do not treat an unknown allowance as unlimited. `valid_until` is exclusive. At renewal, supply a new capture with verified remaining balance; replay never refills a meter or budget.
- Times are UTC with a `Z` suffix. Capture must not be after replay or more than 24 hours old. AA evidence must not be newer than capture or more than 90 days old at replay. These are policy freshness bounds, not guarantees that the observations still hold. Malformed fields, duplicate keys or route IDs, and stale top-level evidence reject the snapshot. Missing route evidence, ambiguous or unresolved model identity, unavailable routes, and expired windows exclude the affected route and appear in `excluded`.

## Interpret the report

`tiers` contains `SIMPLE`, `MEDIUM`, `COMPLEX`, and `REASONING`, each with one selected deployment ID, or an empty list if nothing qualifies. `decisions` includes the ranked candidates, their score components, and the selection reason. A single eligible deployment can fill all four tiers. `pool` distinguishes nonpaid selection from paid fallback or no eligible routes. A paid route can compete only when no nonpaid route qualifies and its estimated task cost fits within the current remaining USD budget; otherwise an eligible paid route is held in reserve.

The `relative-aa-v1` policy subtracts three penalties from each candidate's AA score:

| Tier | Price weight | Included penalty | Allowance weight |
| --- | ---: | ---: | ---: |
| SIMPLE | 4 | 7 | 6 |
| MEDIUM | 3 | 6 | 5 |
| COMPLEX | 2 | 5 | 4 |
| REASONING | 1 | 4 | 3 |

- **Price:** weight times task price divided by the maximum task price in the eligible scoring pool, or zero when all prices are zero.
- **Included preference:** subtract the included penalty only on included routes, so unlimited usually wins at comparable intelligence and cost.
- **Allowance pressure:** on included routes, subtract `allowance weight * 10 / (10 + task capacity)`, where capacity is remaining account units divided by units per task. Less than one task's capacity disqualifies the route.

There is no minimum AA cutoff or fixed gap for switching plans. A 10-point advantage can win with ample allowance and similar costs, but can lose at a higher task cost or under allowance pressure. More demanding tiers make smaller trade-offs against AA. To check sensitivity, change one input at a time (price, allowance, or the entire version-specific AA dataset) and compare rankings. Adding or removing the highest-priced eligible route can change the price normalization. Exact ties use ascending route ID; displayed components are rounded but ranking uses exact arithmetic.

## Refresh local assignments automatically

Use the same snapshot format and replay policy. Give the refresher a dedicated output file in an existing local directory; it does not generate LiteLLM or OpenCode configuration.

```sh
python3 gateway/refresh_tiers.py --snapshot account-roster.json --output tier-assignments.json --watch 5
python3 gateway/refresh_tiers.py --snapshot account-roster.json --output tier-assignments.json --at 2026-12-21T12:00:00Z
```

`--watch` replays the snapshot at each poll using UTC now, so an exclusive balance window can close without a file edit. `--at` handles one deterministic delivery. Run only one writer per output file. The evidence producer should replace the entire snapshot atomically whenever a concrete release, AA evidence, price, availability, allowance, or budget changes. A new release needs its own measured score; do not copy a prior release's score. No balances are fetched, refilled, reserved, or decremented by refresh.

Refresh is stricter than one-shot replay: every route must resolve to measured AA evidence and have a sourced task price, included routes must have a complete allowance reference and task estimate, and any paid route requires a sourced budget. An explicit outage, unknown availability, exhausted balance, or closed window is valid input but makes the route ineligible. `pool` and `excluded` distinguish a relative quality decision from an availability or budget exclusion.

The CLI emits a JSON line with the outcome (`updated`, `unchanged`, or `rejected`), tier assignments, and concise reasons. One-shot rejection exits 2; watch mode continues and suppresses repeated identical rejections and unchanged results. The artifact is replaced atomically only when its content changes. It stores the accepted snapshot and mapping under `last_good`; read only the top-level `tiers` for the effective mapping. On rejection, the stored accepted mapping stays intact, but a previous target is exposed only if the current snapshot still verifies the same deployment and its eligibility, including access and budget. Unreadable or unverifiable access yields empty effective tiers, not a new fallback. A rejected initial delivery creates no artifact. Treat the file as sensitive account data, and do not rely on it once the refresher stops running.

## Scope and limits

This is a one-task policy replay, not a cost forecast, benchmark, budget reservation, health check, or deployable router config. Repeated tier selections do not reserve or consume shared balance. The policy does not model retries, concurrency, task-specific capabilities, latency, secondary quota windows, or changing provider state after capture. A source label records provenance; the CLI cannot independently verify the account, entitlement, availability, price, or benchmark. Keep snapshots and reports local if account aliases, route IDs, or balances are sensitive; never include credentials or prompts.

Regression checks: `python3 -m unittest gateway.test_replay_tiers gateway.test_refresh_tiers gateway.test_refresh_routing`. The refresh and routing tests use temporary local files, the existing synthetic roster, and a simulated poll clock. They cover update, no change, price sensitivity, a separately scored release reversal, version and allowance-window replay, outage, invalid delivery, budget checks, renewal, roster changes across allowance exhaustion and verified reset, paid reserve, generated-config boundaries, and atomic replace failure. No live dependencies are exercised by the offline unit suites.

`./test.sh --cli` also runs [test_tier_refresh_integration.py](../../gateway/opencode/test_tier_refresh_integration.py) against native OpenCode and a disposable local LiteLLM proxy, with a simulated upstream provider and classifier. It checks the selected deployment for `auto` and `work` before and after a refresh outage and confirms that a budgeted paid route stays in reserve and is never generated into the routed configuration. The fixture uses no hosted credentials, production gateway files, or provider billing. A production evidence feed, live provider availability and billing, and deploying the refreshed mapping remain outside these checks.
