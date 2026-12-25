# Guard a deployment with overlapping allowance meters

Use `additional_meters` when one upstream attempt consumes more than one
account-wide allowance, such as a deployment quota and a shared provider quota.
The ledger must contain every applicable meter; the gateway cannot infer them
from the provider, model name, or credential.

In the policy selected by `OPENCODE_ALLOWANCE_POLICY`, add the list to the
existing deployment-ID entry. For example, the `deployments` entry for `chat-id`
could be:

```json
{
  "alias": "chat",
  "account": "deployment-quota",
  "terms": "included",
  "units": 2,
  "max_age_seconds": 120,
  "max_bytes": 4096,
  "max_tokens": 256,
  "evidence": "Operator-verified whole-attempt bounds",
  "additional_meters": [
    {
      "account": "shared-provider-quota",
      "terms": "included",
      "units": 3,
      "max_age_seconds": 60
    }
  ]
}
```

Within one deployment, the primary and additional meters use distinct ledger
accounts. Each meter declares expected terms, a positive integer whole-attempt
bound in that meter's own units, and a positive integer freshness limit in
seconds. An additional meter may carry its own `evidence` string.
A ledger account has one set of terms: every deployment and additional meter
that names the same account must declare the same terms, or profile staging and
guard startup are rejected. Different accounts may use different terms.
`max_bytes` and `max_tokens` still constrain the entire deployment attempt.
Configure the full meter list for every concrete deployment ID, including alias
copies that spend the same balances. Existing deployment, endpoint, and scoped
key checks still apply. Omitting the list or setting it to `[]` keeps the legacy
single-meter path.

## Keep evidence current

1. Configure each bounded meter (`included` or `metered`) with its expected
   terms, then use `AllowanceLedger.reconcile` to record observed account-wide
   snapshots. `configure` alone does not qualify a bounded meter for overlapping
   admission. Free and unlimited meters still need fresh observed evidence.
2. Report the provider's usage and holds across the whole account, including
   spend outside the gateway. Freshness is measured from the provider snapshot
   cutoff, not its receipt time. Missing, stale, unknown, or invalidated evidence
   on any required meter blocks the attempt without holding any meter.
3. Each admitted provider attempt has its own ledger `attempt` ID, shared by all
   its reservation rows. Holds are not automatically released. Use
   `settle_many` with confirmed charges for exactly those meters, or acknowledge
   provider-reflected charges in `reconcile` using the attempt ID. Do not mark a
   charge as reflected unless the provider total actually includes it.

## Paid fallback compatibility

A route with any `metered` term is paid, even if its primary meter is included.
The admission hook can evaluate explicitly listed multi-meter nonpaid peers as
whole routes. It requires their aliases in the key scope and denies paid
admission if an eligible peer still fits or if exhaustion cannot be verified.
Do not mix legacy and multi-meter policies in a paid fallback's peer list.

The dedicated `paid_fallback.fallback_only` guard does not bind additional
meters. The guarded paid fallback profile (`OPENCODE_PAID_FALLBACK=1`) therefore
rejects nonempty `additional_meters` lists. Do not drop applicable meters to
make a paid deployment pass preflight.
