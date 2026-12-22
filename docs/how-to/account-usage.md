# Reconcile account usage from snapshots

```sh
python3 gateway/account_usage.py --input snapshots.json --output usage-report.json
```

This standalone CLI reads trusted, normalized snapshots; it does not fetch or
verify provider data, read the task audit ledger, rank routes, or combine meters.
It reports provider balances in their native units; estimates and gateway cost
reports are not evidence of provider charges.
The output path must not already exist.

## Input JSON schema

The root object has three required fields and one optional field:

| Field | Type | Meaning |
| --- | --- | --- |
| `as_of` | timestamp | Time at which to evaluate the report. |
| `max_age_seconds` | nonnegative integer | Maximum age of a cutoff at `as_of`, inclusive. Use `0` to require an exact cutoff. |
| `snapshots` | array of objects | Saved snapshots. Input order does not matter. |
| `targets` | array of objects, optional | Each target has a `harness`, an exact `model` identifier, and a nonempty `meters` array of distinct `{pool, scope, unit}` references. List every applicable counter explicitly. A shared counter can be referenced by multiple targets. |

Each snapshot has the following fields. Only `account` and `local` are optional.
Unknown keys are rejected. Timestamps use `YYYY-MM-DDTHH:MM:SS[.ffffff]Z` or a
numeric UTC offset (`+HH:MM` or `-HH:MM`). The period is half-open, and
`period_start <= cutoff < period_end` and `cutoff <= observed_at` must hold.

| Field | Type | Meaning |
| --- | --- | --- |
| `pool`, `scope`, `unit` | nonempty strings | Together identify one independent counter. Namespace pool/scope IDs by provider and account where needed. Use the same identity across harnesses for a shared counter, and distinct identities for independent counters even if their units match. |
| `period_start`, `period_end` | timestamps | The window for the cumulative totals. Periods for the same counter may not overlap. |
| `cutoff` | timestamp | Effective point through which the account and local figures agree. |
| `observed_at` | timestamp | When the snapshot was available; observations after `as_of` cannot supply values. |
| `account` | object or null | Account-wide `limit`, `used` (net settled usage, including local usage), `held` (outstanding reservations not in `used`), and optional `confirmed_external_used` (settled usage explicitly identified by provider evidence as outside the tracked local harnesses and included in `used`). |
| `local` | object or null | `attributed_used` (net local usage confirmed included in account `used` at this cutoff) and `unreflected_held` (outstanding local holds confirmed not included in account `used` or `held`). Alternatively, supply only `by_harness`, a nonempty object mapping harness IDs to objects with these same two amounts, or null for a harness with unknown amounts. |

With `by_harness`, supply one entry for every tracked harness on the counter at
that cutoff. The quantities must be disjoint: deduplicate work and holds that
appear in more than one harness. Each amount is summed independently and is
null if any listed harness lacks that amount. Multiple snapshots of the same
counter are account views, not separate harness debits; never add their totals.

Amounts inside `account` and `local` are nonnegative JSON integers, in the
meter's native unit (for example, `percentage_point`, `basis_point`, `usd_cent`
or `requests`). Missing or null amounts mean unknown, not zero. Supply an
explicit zero when known. Do not use raw local estimates for attribution or put
all local holds in `unreflected_held` unless none is already reflected by the
account. If overlap cannot be determined, leave the amount unknown.

```json
{
  "as_of": "2026-01-10T12:00:00Z",
  "max_age_seconds": 300,
  "snapshots": [
    {
      "pool": "shared",
      "scope": "account",
      "unit": "percentage_point",
      "period_start": "2026-01-01T00:00:00Z",
      "period_end": "2026-02-01T00:00:00Z",
      "cutoff": "2026-01-10T12:00:00Z",
      "observed_at": "2026-01-10T12:00:00Z",
      "account": {"limit": 100, "used": 70, "held": 0},
      "local": {"attributed_used": 20, "unreflected_held": 0}
    }
  ]
}
```

## Output JSON schema and reconciliation

The output object contains `as_of` (UTC timestamp), `max_age_seconds` (integer),
and `meters` (array of objects, one per pool/scope/unit/period present in the
input). Each row repeats its identity fields and reports the selected `cutoff`
(UTC timestamp or null). Amounts in a row are integers or null:

| Output field | Meaning |
| --- | --- |
| `account_limit`, `account_used`, `account_held` | Selected account inputs. |
| `attributed_used`, `unreflected_local_held` | Selected local inputs (inconsistent attribution is suppressed). |
| `external_used` | Legacy field retained for compatibility: `account_used - attributed_used`. This is the residual, **not** confirmed external usage or a separate debit. |
| `confirmed_external_used` | Provider-confirmed external usage at the selected cutoff, or null without valid evidence. |
| `unattributed_used` | The residual less any confirmed external usage. If external usage is unknown, the entire known residual is unattributed. If the residual cannot be calculated or external evidence exceeds it, this is null. |
| `account_remaining` | `max(0, account_limit - account_used - account_held)`. Local settled usage is already in `account_used`. |
| `available_after_local_holds` | `max(0, account_remaining - unreflected_local_held)`. Only holds not counted by the account further reduce availability. |

`issues` is an array of strings (empty if all figures are known). An inactive
period (`inactive_period`), no observation by `as_of` (`no_snapshot`), a cutoff
older than the age limit (`stale_snapshot`), or disagreeing snapshots at the
selected cutoff (`conflicting_snapshots`) leaves all amounts null. Identical
normalized values at the same cutoff collapse to one observation. The latest
eligible cutoff wins, even if incomplete; fields are never filled from older
snapshots. Missing operands leave only dependent amounts null and are signaled
by `account_incomplete`, `attribution_incomplete`, or `local_holds_unknown`.
If attributed usage exceeds total usage, `attribution_exceeds_account_usage`
leaves local attribution and the residual unknown without overriding known
account remaining. Local-only data cannot establish account remaining.

External evidence that exceeds account usage (or the known residual) is
suppressed with `external_attribution_exceeds_account_usage`. This does not
change the account balance. Missing external evidence is not an error and does
not imply confirmed zero external usage.

If supplied, `targets` are echoed with each applicable counter's active period,
cutoff, `available_after_local_holds`, and `issues`. A reference with no active
period has null values and `no_active_period`. Each counter uses its own
freshness check; one fresh counter cannot fill in a stale or missing peer.
Targets are not admission decisions: no counters are added, converted, or
ranked, even when their units happen to match.

## Worked synthetic examples

- **Shared subscription and model cap:** The provider reports 70 of 100 points
  used. A CLI accounts for 12 points and an agent for 8. Provider records confirm
  45 external points, leaving 5 unattributed and 30 remaining. After 5 more
  confirmed external points, 25 remain; with 3 unreflected local holds, 22 are
  available. A separate 5-request cap on the CLI model can be exhausted at the
  same time. The agent sees the same shared balance, but not the CLI model cap.
- **$300 discounted plan:** Local work estimated at $50 list price cost $20 in
  confirmed charges. The provider reports $90 used, including the $20 local and
  $60 confirmed external, leaving $10 unattributed. With $10 in provider holds,
  $200 remains; with another $5 in unreflected local holds, $195 is available.
  Enter all cash values in `usd_cent`. If the same model also has an included
  subscription meter, report it separately. Neither the list estimate nor the
  cash balance implies how much of that subscription is left.

A reset starts a new period with its own totals; no balance carries over. A
refund changes the net totals in the next snapshot, even if they decrease.
Releasing or settling a hold must be reflected in the next snapshot's outstanding
holds. The report is as of its selected cutoff, not a forecast of unobserved
charges, refunds, or hold changes.
