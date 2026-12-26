# Experimental account admission and metered fallback

## Choose a launch mode

Standard launch remains no-paid and keeps its existing recovery behavior. A
standard profile can opt into allowance admission for its nonpaid deployments
by setting `OPENCODE_STACK_PROFILE` and `OPENCODE_ALLOWANCE_POLICY`; it still
runs the `--no-paid` preflight. A policy alone does not enable paid routes.

For a dedicated metered-fallback launch, set `OPENCODE_PAID_FALLBACK=1` and
supply both `OPENCODE_STACK_PROFILE` and `OPENCODE_ALLOWANCE_POLICY` as paths
to the intended profile and policy JSON files. Use an absolute policy path.
Do not use a wildcard or the LiteLLM master key for OpenCode requests. Use a
scoped virtual key with explicit chat routes and model aliases. To reach a
metered target, the key must cover all nonpaid policy aliases as well as that
target: narrowing the key must not make a funded nonpaid peer appear
unavailable. The metered alias is for internal fallback, not direct requests.
Do not give OpenCode the upstream provider credential.

The paid launch generates a `paid-text-only` primary agent. Select it explicitly
with `opencode run --agent paid-text-only "Reply with plain text"`. A plain-text
prompt alone is not enough: OpenCode 2.6.6 can advertise tools even for that
prompt when using a normal agent. The dedicated agent denies all tool permissions
without changing the default agent or normal development permissions. Use the
standard no-paid launch for tool-enabled development. The paid gateway still
rejects requests carrying tool definitions before any guarded upstream attempt
or allowance reservation; the client agent does not replace server admission.

To opt out, stop the metered-fallback session and relaunch with
`OPENCODE_PAID_FALLBACK` unset and a no-paid profile (or unset
`OPENCODE_STACK_PROFILE` for the standard configuration). Unset
`OPENCODE_ALLOWANCE_POLICY` too if no allowance guard is wanted. Opting out
does not cancel reservations or undo charges. Do not reuse a paid-enabled
proxy or its scoped key for the standard session.

## Describe the deployments

Set `paid` explicitly to JSON `true` or `false` on every connected profile.
A paid alias must use `metered` terms and appear only as the last fallback
of a nonpaid route, never as a primary, helper target, routing-tier target,
or direct OpenCode model choice. Nonpaid aliases use `free`, `included`, or
`unlimited` terms, as verified for that provider account.

Give every concrete deployment its own policy ID, including fixed `auto` and
`work` copies. Copies share the account, terms, and all bounds of the original.
Use a single ledger account for deployments drawing on the same provider
balance. This generator requires each metered policy's `included` list to
contain **all** nonpaid concrete deployment IDs (not their aliases), including
fixed copies. The callback filters those peers by key scope and request bounds
when evaluating eligibility. It does not discover account sharing or route
equivalence, nor does it make an unconfigured fallback path. The internal
complexity router and local Strands classifier are not billable deployment
policies; that exemption is not a validation of dynamic routing end to end.

Example policy for one included route, its fixed copies, and one metered
fallback. All amounts and evidence below are synthetic, not provider prices.
In the profile, `chat` would declare `fallbacks: ["cash"]` and use the nonpaid
profile; `cash` would use the paid profile.

```json
{
  "ledger": "/absolute/private/path/allowances.sqlite",
  "deployments": {
    "chat-id": {"alias": "chat", "account": "shared-plan", "terms": "included",
      "units": 1, "max_bytes": 4096, "max_tokens": 128, "max_age_seconds": 300,
      "evidence": "synthetic subscription limits"},
    "auto-id": {"alias": "auto", "account": "shared-plan", "terms": "included",
      "units": 1, "max_bytes": 4096, "max_tokens": 128, "max_age_seconds": 300,
      "evidence": "synthetic subscription limits"},
    "work-id": {"alias": "work", "account": "shared-plan", "terms": "included",
      "units": 1, "max_bytes": 4096, "max_tokens": 128, "max_age_seconds": 300,
      "evidence": "synthetic subscription limits"},
    "cash-id": {"alias": "cash", "account": "cash-budget", "terms": "metered",
      "units": 3, "max_bytes": 4096, "max_tokens": 128, "max_age_seconds": 300,
      "evidence": "synthetic whole-request price ceiling",
      "included": ["chat-id", "auto-id", "work-id"]}
  }
}
```

## Observe balances and reconcile charges

Before launch, configure the accounts in the absolute-path SQLite ledger using
`AllowanceLedger.configure`. Supply the provider source, observation time,
`remaining_kind="observed"`, the applicable reset time, and limits in integer
provider units. Metered units must be integer currency subunits, separate from
subscription units. Use `max_age_seconds` to bound the time you are willing to
rely on an observation. For every deployment, verify that `units` is a ceiling
for **one entire request** within the message-byte and output-token bounds:
include input and output charges, overhead and fees. The evidence text records
where the operator got the ceiling; it cannot establish that the price is true
or that the upstream honors the requested output cap.

The provider's nominal plan limit or original funding is not a fresh balance.
For the current manual workflow, `configure(..., used=...)` replaces the total
with the provider's account-wide usage, including verified local charges and
external use. Include provider-side holds in that tally if applicable. Do not
add local charges again. `configure` requires all ledger holds to be settled
first. If the total cannot be verified, stop automated spending. Guard all
sharing deployments; SQLite cannot prevent external charges.

The bounded text guard checks the authenticated key's alias scope and reserves
before each guarded deployment attempt. A metered attempt requires a covered
charge ceiling and no eligible nonpaid peer with sufficient allowance. A
provider error is not itself evidence that the included allowance is exhausted.
Provider SDK and router retries are disabled by this generator; LiteLLM still
selects fallback deployments. A reservation stays held on success, failure,
or cancellation. Use `settle` for a verified charge or `cancel` only when
verified that no charge occurred. Reconcile holds before refreshing a reset
window. Stale or unknown observations can block admission, and a crash can
leave a hold indefinitely. Startup preflight checks the entire roster. After
startup, an expired balance on a different metered account does not block a
fallback whose own balance and applicable nonpaid balances are current. Use
provider-side spending limits if you need a hard cap against other clients:
local reservations cannot prevent an external client from spending between the
balance check and dispatch.

## Ledger API for the next integration (not wired)

Use one stable ledger account ID per `(pool, scope, unit)` from `account_usage`.
All local clients drawing on that meter must use the same ID and SQLite file.
Do not combine currency, subscription units or request counters. `configure`
seeds verified terms; after the first `reconcile` on a bounded account, only
`reconcile` can refresh its balance and only `reserve_many` can admit an
attempt against it. Stop old writers before upgrading the DB. For databases
with pre-upgrade settlements, do one verified manual refresh after resolving
outstanding holds before switching those meters to snapshots.

```python
ledger.reconcile(account, period_start=start, reset_at=end, cutoff=cutoff,
                 observed_at=received_at, source=source, limit_units=limit,
                 used=provider_used, held=provider_held, remaining_kind="observed",
                 covered={attempt_id: verified_charge}, prior={})
ledger.reserve_many({account: (bound, expected_terms, max_age_seconds), ...},
                    attempt_id=attempt_id, included=None)
ledger.settle_many(attempt_id, {account: actual, ...})
ledger.invalidate(affected_accounts, at=quota_denial_time)
```

- `reconcile` takes raw account-wide counters, **not** the report's remaining
  or available columns. Use Unix seconds for window, cutoff and receipt times.
  `cutoff` is the provider's data time, not the poll time. Pass `None` for each
  missing counter (including a missing provider hold counter); it blocks
  admission. Send `estimated` or `unknown` when evidence is not observed.
  A zero counter must be known. New windows must not overlap. Each valid write
  atomically replaces one meter's provider totals and preserves unreflected
  local charges. It returns `True` if applied, `False` for a delayed or duplicate
  snapshot. Conflicting content at the current cutoff also returns `False` and
  blocks the meter until a strictly newer cutoff. Receipt time does not make
  an old snapshot fresh. A rejected refresh must not be treated as new evidence.
- `covered` maps attempt IDs (or legacy reservation IDs) to final per-meter
  charges verified in that snapshot's `used`. It settles those items, including
  unresolved holds, without charging them a second time. Neither aggregate
  attribution nor timestamps alone prove that a particular charge is included.
  Provider holds do not prove final charges; conservatively count ambiguous
  overlap with local holds twice. Once a charge is acknowledged, successive
  snapshots must be authoritative cumulative totals for their windows (net of
  verified refunds). Unacknowledged holds and charges carry forward at reset.
  Use `prior` only to verify a final charge belongs exclusively to an earlier
  window, not to discard an unresolved charge or one posted in the new window.
- `reserve_many` takes the complete meter map for **one upstream attempt**. It
  requires positive whole-attempt bounds, exact verified terms and a finite
  positive max age. Each bounded meter needs a complete observed snapshot. If
  any meter is `metered`, pass `included` as an iterable of complete maps for
  the authenticated, request-eligible nonpaid routes. No peers, incomplete
  evidence for a peer, a peer that fits on every meter, or any target meter
  that cannot fit denies paid admission. Keep all existing scope, shape and
  paid opt-in checks outside the ledger. Never dispatch on `AllowanceDenied`,
  bad input or a DB error. A successful ID is one grant, not a redispatch token:
  reuse of an admitted ID is denied even after settlement. Actual upstream
  retries or fallbacks get new IDs and rerun every check.
- `settle_many` requires actuals for exactly the reserved meters, including
  zero for verified no-charge cancellations. Exact replays are no-ops;
  conflicting actuals reject the entire settlement. Keep holds for ambiguous
  outcomes. An actual above its bound becomes debt. Legacy `settle` and
  `cancel` retain their signatures and also accept identical replays for
  settlements recorded by this version.
- `invalidate` atomically marks affected meters after a provider quota denial.
  Invalidate before releasing any holds for the denied attempt, and reuse the
  original denial timestamp on retries. Only a cutoff strictly newer than the
  denial can clear the block. Refresh affected meters before another attempt;
  a denial is not proof that an included route is exhausted. If a refresh
  cannot yield trustworthy evidence, do not dispatch from the old balance.

### Regression evidence and gaps

[`test_account_allowance.py`](test_account_allowance.py) races independent
connections against the same file-backed SQLite database for multi-meter
admission and settlement. It also exercises synthetic provider snapshots with
external use, missing counters, delayed delivery, quota denial and reset. No
provider service, gateway or credentials are involved in these cases.
The next integration needs trusted snapshot ingestion and per-attempt charge
attribution, stable IDs on lifecycle hooks, and a concurrent gateway regression
with a controlled local provider that verifies upstream call counts, denial,
reset and recovery. Live provider freshness, attribution and behavior remain
unverified; SQLite cannot make an external balance check and upstream dispatch
atomic. Do not mix the snapshot-managed workflow with the current paid launch.

## Stage and verify

With the opt-in variables set, `python3 -B gateway/paid_fallback.py INPUT STAGE`
reads the profile from `INPUT` and the policy from `OPENCODE_ALLOWANCE_POLICY`.
It checks the ledger observations and writes `litellm.json` and `opencode.json`
into an existing empty `STAGE` directory. This only generates configuration;
it neither starts the services nor issues a client key. Keep the staged
configuration, policy, and ledger private.

The initial supported case is bounded OpenAI-compatible text chat, optionally
streaming, with fixed routing. The isolated integration test selects
`paid-text-only` in native OpenCode and uses synthetic charges. It also sends
a standard tool-bearing chat request and checks that denial leaves upstream
traffic, balances, and reservations unchanged. Dynamic routing is not verified
end to end for this path. Do not use it for tools or multimodal requests.
This is an experimental admission control, not a provider-side spending cap or
proof that all request shapes, retry paths, and provider billing are bounded.
