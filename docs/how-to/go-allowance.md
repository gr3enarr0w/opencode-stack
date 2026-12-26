# Account for an OpenCode Go shared percentage allowance

Use `gateway/go_allowance.py` to compare a synthetic or recorded OpenCode Go
shared percentage plan with explicit operator terms. It reads one local JSON
document and writes a JSON report to stdout:

```sh
python3 gateway/go_allowance.py go-fixture.json
```

The tool never contacts a provider, discovers a plan, chooses an active plan,
or invents a price. Every account, plan, effective date and model limit must
come from the operator-supplied document. `delivery_accounting.py` can include
the same report under an optional `go_allowance` key:

```sh
python3 gateway/delivery_accounting.py receipts.jsonl usage.jsonl \
  --go-allowance go-fixture.json
```

## Explicit input

The root object has `plans` and `requests` arrays, plus optional explicit
provider reset bounds. Unknown fields, duplicate plan versions, overlapping
effective windows for one account/plan and duplicate request IDs are rejected.

Each plan version declares:

| Field | Meaning |
| --- | --- |
| `account` | Explicit account identifier. Accounts never merge. |
| `plan` | Explicit plan identifier. Different plans never merge. |
| `effective_from` | Inclusive `YYYY-MM-DD` start. |
| `effective_to` | Optional exclusive `YYYY-MM-DD` end. |
| `models` | Nonempty object mapping exact model IDs to positive monthly list-price limits in USD. |
| `normalized_monthly_limit` | Optional positive denominator in the provider's normalized units. |
| `currency` | Optional; only `USD` is supported. |
| `source` | Optional operator source note. |
| `reset_bounds` | Optional explicit provider reset bounds; see below. |

Each request declares `account`, `plan`, `model` and `at` (timestamp with a UTC
offset), plus optional `id`, `task`, `list_cost_usd`, `opencode.allowance` (or
`opencode_allowance`), `allowance_denominator` (or
`opencode.allowance_denominator`), `cash_usd`, `overage_usd`, `billing` and
explicit `reset_bounds`. `billing` is `allowance` by default, or explicit
`overage`/`cash`. A request is matched to the plan version for its explicit
account and plan whose effective window contains the request's UTC date. No
active match reports `no_active_plan`; it is not assigned to another plan.

`task` is an optional explicit task identifier. When supplied it is echoed on
the request and groups that request in each meter's `by_task` array; a missing
or null task stays `null` rather than being guessed from another log. Task rows
keep the known fraction, unknown count, separate local list-cost estimate, and
separate `list_cost_usd`, `cash_usd` and `overage_usd` streams. A task with any
unknown allowance fraction reports `used_fraction`/`used_percent` as `null`
while retaining its `known_used_fraction` and other known streams. Provider
windows with unknown reset bounds likewise leave per-task `used_fraction`
unknown while preserving the known part.

### Request fraction and matching denominators

A request reports one shared allowance fraction:

- **Provider-reported normalized allowance:** When `opencode.allowance` is
  supplied, its value is a normalized usage amount. The denominator must be
  explicitly supplied by `allowance_denominator` or the plan's
  `normalized_monthly_limit` (request and plan values must agree). The
  fraction is the exact ratio of those two normalized amounts. If the
  denominator is missing or mismatched, the fraction is unknown. A normalized
  amount is never divided by a model's retail monthly limit, and a missing
  denominator does not fall back to list cost. All provider amounts in one
  account/plan version must use the same denominator.
- **Model-specific list cost otherwise:** Without `opencode.allowance`, divide
  the request's `list_cost_usd` by that model's `models[model]` monthly limit
  on the active plan version. This is a request estimate, not a hard cap.

`list_cost_fraction` shows the list-cost ratio when it can be computed. When a
provider amount is used, `reconciliation_delta_fraction` reports the exact
provider fraction minus the list-cost fraction. Missing list cost, a missing
model limit, or missing/mismatched denominators leave the normalized fraction
`null` with an issue. Explicit zero list cost is a known zero. A total fraction
is `null` if any contributing request is unknown; `known_used_fraction`/
`unknown_count` retain the known part.

Separately from the normalized fraction, every request with usable
`list_cost_usd` and a model limit reports a local list-cost estimate:
`local_estimate_fraction`, `local_estimate_percent` and
`local_estimate_dashboard_percent` (whole-percent half-even display).
Meters report the exact summed estimate in `local_estimate_fraction`,
`local_estimate_percent` and `local_estimate_dashboard_percent`, plus
`known_local_estimate_fraction`, `known_local_estimate_percent` and
`local_estimate_unknown_count` when some requests lack a list-cost estimate.
This estimate is never substituted for a missing normalized denominator: a
provider amount with no explicit matching denominator still leaves
`allowance_fraction`, `used_fraction`, `used_percent` and `dashboard_percent`
unknown with `missing_allowance_denominator`, never dividing the provider
amount by the model's retail limit. The local estimate is also never added to
provider-normalized usage, so a known provider fraction and its separate
list-cost estimate do not double count. Explicit `overage`/`cash` requests keep
a zero local allowance estimate because they are reported as cash/overage, not
shared-allowance consumption.

### Separate provider windows and local reporting buckets

All requests consume the same shared monthly allowance; the 5-hour, weekly and
monthly caps are 20%, 50% and 100% of that allowance. Arbitrary calendar
windows do not establish when the provider actually resets a quota. Therefore
the report separates two concepts:

- **Provider windows (`provider_windows`, also exposed as `provider_meters`).**
  A provider window is emitted only from explicit operator-supplied reset
  bounds. Bounds can be supplied as `reset_bounds` on a plan, on a request, or
  on the root document, using `provider_windows` or `provider_reset_bounds` as
  accepted aliases. Bounds use timezone-aware ISO timestamps with `Z` or an
  explicit UTC offset, for example:

  ```json
  {
    "5h": [
      {"start": "2026-01-20T18:00:00-05:00",
       "end": "2026-01-20T23:00:00-05:00"}
    ],
    "monthly": {
      "start": "2026-01-01T00:00:00-05:00",
      "end": "2026-02-01T00:00:00-05:00"
    }
  }
  ```

  Bounds are converted to UTC, must have an end later than the start, and must
  not overlap for the same account, plan and window kind. Naive timestamps are
  rejected. Request-level bounds take precedence over plan bounds, which take
  precedence over document bounds. A request outside the supplied bounds, or a
  window kind with no supplied bounds, reports `window_start`/`window_end` as
  `null`, `bounds_status` as `"unknown"`, and unknown used/remaining/exceeded
  values rather than inventing a reset. Each request row also carries the
  resolved bounds under `provider_windows`.
- **Local reporting buckets (`meters`, also exposed as `reporting_buckets` and
  `local_buckets`).** These are labeled `"estimate_only": true`,
  `"bounds_status": "local_estimate"` and `"provider_reset_bounds": "unknown"`.
  They are useful local grouping estimates only and must not be treated as
  proof of a provider reset. Their five-hour buckets are fixed, non-overlapping
  intervals anchored at the UTC epoch (`1970-01-01T00:00:00Z`), not at local
  midnight. This avoids the old bug where a 23:59 UTC request produced a
  `20:00`–`01:00` bucket overlapping the next day's `00:00`–`05:00` bucket.
  Weekly buckets are Monday 00:00 UTC to the next Monday and monthly buckets
  are calendar months in UTC, still as local estimates only.

Each meter row reports its `account`, `plan`, `plan_effective_from`, exact
`window_start`/`window_end`, `cap_fraction`/`cap_percent`, `used_fraction` and
`used_percent` of the shared monthly allowance, remaining fraction/percent,
`exceeded`, and totals for `list_cost_usd`, `cash_usd` and `overage_usd`. Its
`by_model` array shows the same plan summed across models, and `by_task` shows
the same window attributed to explicit request tasks (with `null` for missing
task IDs). Both breakdowns preserve the exact shared-allowance fraction apart
from separate list, cash and overage streams. Different accounts, different
plan names and different plan effective versions always have separate meters.

Fractions are calculated and summed exactly across requests and models before
display. Decimal output is rounded once, half-even, to 18 places.
`dashboard_percent` is the whole-percent, half-even display value of the exact
total. A small nonzero fraction therefore keeps a nonzero `allowance_fraction`
and a smaller remaining fraction even when `dashboard_percent` is `0`; whole
percent values are always summed from exact fractions, not from rounded
per-request display values.

### Cash, list cost and explicit overage

`list_cost_usd` is retail list value, `allowance_fraction` is Go shared
allowance consumption, and `cash_usd` is explicit cash billed. They are never
substituted for one another. An ordinary allowance request has known zero cash
and overage unless amounts are supplied.

For explicit overage billing (`"billing": "overage"`), the request consumes
zero Go allowance and is reported only in cash/overage so it is not counted
twice. `cash_usd` is the total cash amount including any overage;
`overage_usd` is an explicit breakdown. If both are supplied, total cash is
`cash_usd`, not their sum, and overage greater than cash is flagged. If only
`overage_usd` is supplied, cash equals it. Missing cash on an overage request is
unknown. A nonzero provider allowance on an explicitly overage-billed request
is flagged rather than added to both streams.

## Mandatory worked example

Two models share one Go plan on one account. Model `a` has a $60 monthly limit;
model `b` has a $400 monthly limit. Request `r1` uses $0.60 of list cost on `a`
and request `r2` uses $4 on `b`.

```json
{
  "plans": [
    {
      "account": "personal", "plan": "go-plus",
      "effective_from": "2026-01-01",
      "source": "operator supplied plan terms",
      "models": {"a": "60", "b": "400"}
    }
  ],
  "requests": [
    {"id": "r1", "account": "personal", "plan": "go-plus",
     "model": "a", "at": "2026-01-10T12:00:00Z", "list_cost_usd": "0.60"},
    {"id": "r2", "account": "personal", "plan": "go-plus",
     "model": "b", "at": "2026-01-10T12:01:00Z", "list_cost_usd": "4"}
  ]
}
```

`r1` consumes `0.60 / 60 = 0.01` (1%); `r2` consumes `4 / 400 = 0.01` (1%).
Their exact sum is `0.02`, so the shared plan total is 2% of the monthly
allowance: `used_fraction` is `0.02`, `used_percent` is `2`, and the local
5-hour, weekly and monthly reporting buckets all report that same 2% consumed
against caps of 20%, 50% and 100%. Because this fixture supplies no operator
reset bounds, `provider_windows` reports unknown bounds rather than treating
those local buckets as provider resets. The 5-hour and weekly local buckets
retain their separate estimate-only bounds and remaining amounts. If plan
limits change at an explicit `effective_from` date, requests before and after
that date appear in separate `plan_effective_from` meters rather than being
merged.

For a tiny-usage fixture on limits of $60 and $200, requests of `0.0000432` and
`0.00002865` list cost give exact fractions `0.0000432 / 60` and
`0.00002865 / 200`. Their summed local monthly display value is
`0.000086325` percent (`used_percent`), while `dashboard_percent` remains `0`;
the exact nonzero fractions and remaining amount are preserved. If those same
observed Go Plus requests also carry raw `opencode_allowance` amounts
`0.0001728` and `0.00003438` with no normalized denominator, the normalized
fraction and meter `used_percent` stay unknown, while the separate local
estimate reports `local_estimate_percent` `0.000086325` and
`local_estimate_dashboard_percent` `0` in the request and meter rows.

For an explicit overage example, the same plan receiving
`{"billing": "overage", "list_cost_usd": "6", "cash_usd": "0.70",
"overage_usd": "0.50"}` reports list cost $6, zero allowance fraction, and
$0.70 cash total with a $0.50 overage breakdown.
