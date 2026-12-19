# Experimental account admission

The profile launcher can add the native LiteLLM deployment callback by setting
`OPENCODE_ALLOWANCE_POLICY` to an absolute JSON file path alongside
`OPENCODE_STACK_PROFILE`. Nothing is enabled by default. The profile's existing
`--no-paid` preflight remains in force, so this switch does not enable paid
profiles. A missing, empty, or mismatched policy stops profile startup.

Every concrete alias requires a separate policy ID, including fixed `auto` and
`work` copies. Use the same account for all copies. Only the complexity router
and local Strands classifier are exempt.

Example policy shape (all values are illustrative, not verified prices):

```json
{
  "ledger": "/absolute/private/path/allowances.sqlite",
  "deployments": {
    "included-id": {"alias": "included-route", "account": "shared-plan",
      "terms": "included", "units": 1, "max_bytes": 4096, "max_tokens": 128, "max_age_seconds": 3600,
      "evidence": "operator verified provider terms"},
    "paid-id": {"alias": "paid-route", "account": "cash-budget",
      "terms": "metered", "units": 10, "max_bytes": 4096, "max_tokens": 128, "max_age_seconds": 3600,
      "evidence": "operator verified complete request price ceiling",
      "included": ["included-id"]}
  }
}
```

Before launch, configure each account in the SQLite ledger using
`AllowanceLedger.configure`, supplying provider evidence, remaining kind,
observation time, reset time, and limits in integer provider units. Set
`max_age_seconds` to the longest trustworthy age of each observation. Metered
units must be integer currency subunits and remain separate from subscription
units. Aliases sharing a plan must use the same account. The operator must
verify that each `units` value covers *all* possible provider charges for a
request within the byte and output-token limits, including overhead and fees.
The evidence field records the source; this code cannot verify prices.

The guard accepts bounded text chat and streaming, denies other request shapes,
checks the authenticated key's alias scope, and reserves before every resolved
deployment attempt. Paid admission checks eligible listed included accounts in
the same transaction. The operator must list every equivalent included route
and guard every route that can spend from these accounts, including aliases;
the callback does not discover provider accounts or route equivalence. SDK
retries are disabled; LiteLLM remains responsible for selecting fallback routes.

Reservations stay fully held even on success, cancellation, or transport
failure. Reconcile each reservation against verified provider charges with
`settle` or `cancel` before refreshing a reset window. Never release an
ambiguous charge. Stale resets and unknown evidence fail closed. Crashes can
leave holds indefinitely. This is an experimental integration, not proof that a
provider's billing or all LiteLLM retry paths are bounded. Validate against an
isolated provider fixture and current provider terms before any use.
