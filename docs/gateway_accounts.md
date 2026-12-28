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
  `NativeResolver`. Environment values and injected keychain mappings remain
  supported for tests and callers that supply their own scoped transport.
- Opt-in Keychain reader: `KeychainReader` is the production-capable reader
  for `keychain:` references at the consuming gateway service. It uses
  `/usr/bin/security find-generic-password -w -a <account> -s <service>
  <keychain>` with the login Keychain by default, matching the generated
  service wrapper. The account, keychain path and command are configurable.
  Only the service name, account and path appear in argv; the value is read
  from stdout. Tests and previews inject a synthetic `runner` and never invoke
  the machine command.
- Opt-in Infisical reader: `InfisicalReader` is the production-capable reader
  for `infisical:<path>#<field>` references. The base URL, project id,
  environment, administrator token reference, timeout and HTTP request
  transport are explicit deployment inputs. The separate administrator token
  is resolved at the gateway from an `env:` or `keychain:` reference and sent
  only in the `Authorization` header, never in the URL, argv or diagnostics.
  Tests inject a synthetic `request` transport and never make a network call.
- `InfisicalResolver` accepts either a plain injected `fetch` callable or an
  `InfisicalReader`. The CLI still refuses Infisical catalogs because it has no
  configured Infisical transport; use it with an explicit reader/resolver.

Both readers resolve fresh values on each call without caching. Infisical
rotation changes the reported revision without exposing values. Missing items,
revocation, unsafe configuration, scope denial and transport outages make
affected routes unavailable with stable reason codes while independent free
routes remain available. Reusing an admin token reference or value as a route,
gateway or provider credential, or resolving any provider reference outside
the consuming gateway service/host, is rejected.

## CLI

```
python3 gateway/gateway_accounts.py \
  --plan plan.json --catalog catalog.json --home /path/to/home --at 2026-02-01T12:00:00Z
```

Keychain access is off by default. Pass `--opt-in-keychain` to allow `keychain:`
references to read the login Keychain; `--keychain-account` and
`--keychain-path` customize that lookup and require the opt-in flag. Without
opt-in, keychain references report `credential_missing` and no machine Keychain
command is run.

Exit status is `0` when the prepared result has available routes, `1` when every
route is unavailable, and `2` for invalid input or an unsupported resolver
setup. Output is a redacted JSON plan result; diagnostics contain reference
names and reason codes only.

## Verification scope

Automated coverage lives in `gateway/test_gateway_accounts.py` and uses synthetic
fixture values only. It covers discovery, grants, retry restrictions, native and
Infisical rotation/revocation/outage, redaction, allowance schedules and
cross-account denial, plus isolated CLI subprocess checks. Synthetic transports
for `KeychainReader` and `InfisicalReader` cover successful scoped reads,
rotation, missing/revoked/outage handling, denial of client-scope reads and
admin-token reuse, no secrets in argv/URLs/diagnostics, and opt-in CLI wiring
without invoking external commands. Paths are registered in
`gateway/tooling_changes.py` so affected CLI regressions run when they change.

Runtime LiteLLM key scoping, callback registration, live provider checks,
deployment activation, real login Keychain reads and live Infisical service
calls remain separate operational work and are not verified by these fixture
tests.
