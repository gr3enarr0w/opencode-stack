# Gateway accounts

`gateway/gateway_accounts.py` is a read-only planning adapter that discovers
per-account model routes from a placement plan and an account catalog, resolves
scoped provider references at the gateway service, and produces scoped client
profiles plus allowance diagnostics.

It does not deploy services, start a gateway, call providers, mutate a machine or
print credential values.

## Catalog model

A catalog is a JSON object with `schema_version: 1`, `accounts`, `routes`,
optional `clients`, optional `secrets`, and optional `subscription_only`.

- Each account has a stable `id`, `operator`, distinct `allowed_providers`,
  optional `credentials`, optional `native_sign_in`, and optional `allowance`.
- Each route names an `alias`, `account`, `kind` (`subscription`, `api` or
  `local`), `provider` and `model`. Routes may declare capabilities, fallbacks,
  expiry, support status, a lead/adviser role, and paid/verified-free status.
- Each client has an `id`, `role` (`lead` or `worker`), local `host`, and a
  distinct env-backed `gateway_key_ref`. Model grants are explicit and worker
  grants cannot include lead or adviser aliases.

Provider references use `env:`, `keychain:` or
`infisical:<path>#<field>`. References are resolved only for the consuming
gateway service (`litellm`). Native sign-in remains on the authorized local
host. Client profiles contain only gateway credentials, never provider keys,
vault administrator credentials or refresh tokens.

## Routing and retries

Available routes share one generated Auto configuration. Lead and adviser
routes are isolated in a separate orchestrator provider with separate grants.
Retries are filtered per account: cross-account retries, retries to providers
outside the account's allowed list, worker attempts to use lead/adviser routes,
and retries to unavailable routes are blocked and reported in
`blocked_retries`.

Unsupported routes, expired routes, unauthorized or expired native sign-in,
missing/revoked credentials, and vault outages are reported as unavailable with
stable reason codes instead of disappearing silently.

## Allowances

Each account may configure `currency`, `amount`, `cadence` (`daily`, `weekly`,
`monthly` or `yearly`), local `cycle_anchor`, IANA `time_zone`,
`spending_authorized`, and current-cycle `spent`.

`AllowanceBook` evaluates half-open cycle bounds in UTC per account, supports
different schedules per account, denies unauthorized spending and
cross-account substitution, and resets spend in the next cycle. Verified free
routes remain available when a paid allowance is exhausted or unconfigured.

## Credential stores

- Native stores: `env:` and `keychain:` references resolved by
  `NativeResolver`.
- Infisical: references resolved by `InfisicalResolver`, which requires an
  injected fetch transport and optionally a separate vault administrator token
  reference. The CLI refuses Infisical catalogs because it has no injected
  transport; use it with an explicit resolver.

Infisical rotation changes the reported revision without exposing values.
Revocation and transport outages make affected routes unavailable. Reusing an
admin token or refresh token reference as a route, gateway or provider
credential is rejected.

## CLI

```
python3 gateway/gateway_accounts.py \
  --plan plan.json --catalog catalog.json --home /path/to/home --at 2026-02-01T12:00:00Z
```

Exit status is `0` when the prepared result has available routes, `1` when every
route is unavailable, and `2` for invalid input or an unsupported resolver
setup. Output is a redacted JSON plan result; diagnostics contain reference
names and reason codes only.

## Verification scope

Automated coverage lives in `gateway/test_gateway_accounts.py` and uses synthetic
fixture values only. It covers discovery, grants, retry restrictions, native and
Infisical rotation/revocation/outage, redaction, allowance schedules and
cross-account denial, plus isolated CLI subprocess checks. Paths are registered
in `gateway/tooling_changes.py` so affected CLI regressions run when they change.

Runtime LiteLLM key scoping, keychain/Infisical transport wiring, callback
registration, live provider checks and deployment activation remain separate
operational work and are not verified by these fixture tests.
