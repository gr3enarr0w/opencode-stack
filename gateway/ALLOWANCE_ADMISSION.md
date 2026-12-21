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
Account for use outside this ledger before refreshing the observation. In the
same reset window, the ledger already subtracts its `used` tally (including
unsettled holds). If the provider reports 100 units for the window and 20 units
were consumed outside the ledger, a conservative ceiling before local usage is
at most 80, not 100. If starting from a provider-reported *remaining* amount
that already reflects confirmed local charges, add back only the local charges
you can verify are already deducted in that report. For example, if the
provider reports 70 remaining after 10 confirmed local units and the ledger
also holds another 5 unresolved units, use at most 80 as the ceiling: the
ledger subtracts all 15 and leaves at most 65. Never add back an unresolved
hold or assume a provider dashboard includes pending usage. If you cannot
reconcile provider and ledger figures, stop the paid session until the balance
is trustworthy.
Guard all deployments sharing the account and avoid untracked concurrent use;
SQLite reservations cannot prevent external charges.

The bounded text guard checks the authenticated key's alias scope and reserves
before each guarded deployment attempt. A metered attempt requires a covered
charge ceiling and no eligible nonpaid peer with sufficient allowance. A
provider error is not itself evidence that the included allowance is exhausted.
Provider SDK and router retries are disabled by this generator; LiteLLM still
selects fallback deployments. A reservation stays held on success, failure,
or cancellation. Use `settle` for a verified charge or `cancel` only when
verified that no charge occurred. Reconcile holds before refreshing a reset
window. Stale or unknown observations can block admission, and a crash can
leave a hold indefinitely.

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
