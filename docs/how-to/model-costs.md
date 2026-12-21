# Reconcile synthetic model costs offline

Run `python3 gateway/model_costs.py fixture.json` from the repository root.
The command reads one local JSON fixture and writes a JSON report to stdout. It
uses only the Python standard library. It does not activate anything, discover
rates, contact providers, or change gateway configuration.

## Input format

```json
{
  "rates": [
    {
      "model": "example",
      "currency": "USD",
      "effective_date": "2026-01-01",
      "per_token": {
        "uncached_input": "0.001",
        "cache_read": "0.0001",
        "cache_write": "0.002",
        "visible_output": "0.004",
        "reasoning": "0.004"
      },
      "per_request": "0.01"
    }
  ],
  "accounts": [
    {
      "pool": "synthetic",
      "account": "demo",
      "period": "2026-01",
      "currency": "USD",
      "discount": "0.50",
      "fixed_fee": {"list": "2", "gateway": "2", "confirmed": "2"},
      "plan": {"kind": "dollars", "budget": "300"}
    }
  ],
  "attempts": [
    {
      "charge_id": "attempt-001",
      "task": "task-a",
      "pool": "synthetic",
      "account": "demo",
      "period": "2026-01",
      "currency": "USD",
      "model": "example",
      "date": "2026-01-10",
      "source": "synthetic-log",
      "status": "failed",
      "counts": {
        "uncached_input": 10,
        "cache_read": 20,
        "cache_write": 3,
        "visible_output": 5,
        "reasoning": 2
      },
      "confirmed_debit": "0.03"
    }
  ]
}
```

- `attempts` is required. `rates` and `accounts` default to empty arrays. Every
  attempt, including a failed attempt or a retry, needs a globally unique
  `charge_id`. `status` and `source` are labels, not pricing rules. `period` is a
  fixture-defined billing period; `date` and `effective_date` use `YYYY-MM-DD`.
- Counts are observed, nonnegative whole tokens for the attempt's model. Split
  input into **uncached**, **cache read**, and **cache write**, with each token
  counted at most once. Split output into **visible output** and **reasoning**;
  visible output must exclude any separately counted reasoning. Normalize
  provider counters before creating a fixture; inclusive totals are not accepted.
- Rates are in the row's currency **per token**, not per million tokens. The
  latest rate for the model and currency on or before the attempt date applies.
  `per_request` defaults to zero; explicit `null` means unknown. A missing or
  `null` count or token rate is unknown unless the other factor is explicitly
  zero. No matching rate version means the list debit is unknown.
- Account terms match `(pool, account, period, currency)`. `discount` is a
  fraction from `0` (full price) to `1` (free); omission or `null` means unknown.
  Optional `model_discounts` overrides that fraction by model. The discount
  applies to the whole list debit, including the per-request amount, not to
  fixed fees. A known free attempt or known zero list debit has zero gateway debit.
- Amounts can be JSON numbers or decimal strings with at most 24 integral and
  24 fractional digits. Use explicit `0` for confirmed zeros; absent or `null`
  `confirmed_debit` stays unknown. Malformed inputs and duplicate keys, charges,
  rate versions, or account scopes fail with exit status `2` and no report.

## Report and shared plans

`attempts` preserves input order and includes the rate effective date (or
`null`). Each row separates `list` (counts times rates plus per-request cost),
`gateway` (after discount), and `confirmed` (provided, never inferred).
Monetary calculations use exact decimals and output decimal strings, not floats.

`by_account_period` groups by the account scope, and `by_model` and `by_task`
break those same scopes down by model and task. Each debit rollup contains
`total`, `known_subtotal`, and `unknown_count`; `total` is `null` if any debit in
that stream is unknown. `fixed_fee` contributes once per account scope, even
with no attempts, and is not allocated to models or tasks. Omit the fee when
there is no fee to include. For a fee with a missing debit, use an object with
that debit omitted or `null`.

- **Dollars:** `{"kind":"dollars","budget":"300"}` subtracts gateway attempt
  debits, excluding fixed fees. Three $1 list debits at full price, half price,
  and free leave $298.50. Remaining balance is `null` if spend is incomplete;
  a negative balance indicates overspend.
- **Allowance:** `{"kind":"allowance","limits":{"a":60,"b":400}}` adds
  `allowance_units / limit[model]` across attempts, then multiplies by 100.
  Model `a` using `0.6` units and model `b` using `4` units consume 2% together.
  A missing usage value or missing limit for nonzero usage leaves
  `used_percent` unknown; `known_used_percent` and `unknown_count` still report
  what is known. Percentages round half-even to 18 decimal places after summing
  the exact ratios.

Run the subprocess-based checks with `python3 -m unittest discover -s gateway -p 'test_model_costs.py'`.
