# Reconcile account usage from snapshots

```sh
python3 gateway/account_usage.py --input snapshots.json --output usage-report.json
```

This standalone CLI reads trusted, normalized snapshots; it does not fetch or
verify provider data, read the task audit ledger, rank routes, or combine meters.
The output path must not already exist.

## Input JSON schema

The root object has three required fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `as_of` | timestamp | Time at which to evaluate the report. |
| `max_age_seconds` | nonnegative integer | Maximum age of a cutoff at `as_of`, inclusive. Use `0` to require an exact cutoff. |
| `snapshots` | array of objects | Saved snapshots. Input order does not matter. |

Each snapshot has the following fields. Only `account` and `local` are optional.
Unknown keys are rejected. Timestamps use `YYYY-MM-DDTHH:MM:SS[.ffffff]Z` or a
numeric UTC offset (`+HH:MM` or `-HH:MM`). The period is half-open, and
`period_start <= cutoff < period_end` and `cutoff <= observed_at` must hold.

| Field | Type | Meaning |
| --- | --- | --- |
| `pool`, `scope`, `unit` | nonempty strings | Together identify one independent counter. Use separate pool/scope IDs when counters are independent, even if the same account or unit is involved. |
| `period_start`, `period_end` | timestamps | The window for the cumulative totals. Periods for the same counter may not overlap. |
| `cutoff` | timestamp | Effective point through which the account and local figures agree. |
| `observed_at` | timestamp | When the snapshot was available; observations after `as_of` cannot supply values. |
| `account` | object or null | Account-wide `limit`, `used` (net settled usage, including local usage), and `held` (outstanding reservations not in `used`, including any already counted local holds). |
| `local` | object or null | `attributed_used` (net local usage confirmed included in account `used` at this cutoff; may also be supplied without account totals) and `unreflected_held` (outstanding local holds confirmed not included in account `used` or `held`). |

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
| `external_used` | `account_used - attributed_used`. This is settled usage outside the supplied local attribution, not a separate debit. |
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
leaves both attribution and external usage unknown without overriding known
account remaining. Local-only data cannot establish account remaining.

With no holds, **70% used, of which 20 percentage points are local**, means
50 points external and 30 remaining. At a fresh cutoff after another **5 points
of external usage**, account usage is 75, local stays 20, external is 55, and
remaining is 25. A **$300 limit with $90 used, of which $20 is local**, means
$70 external and $210 remaining (`7000` and `21000` in `usd_cent`).

A reset starts a new period with its own totals; no balance carries over. A
refund changes the net totals in the next snapshot, even if they decrease.
Releasing or settling a hold must be reflected in the next snapshot's outstanding
holds. The report is as of its selected cutoff, not a forecast of unobserved
charges, refunds, or hold changes.
