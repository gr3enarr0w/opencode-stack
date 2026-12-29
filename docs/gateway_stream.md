# Private streaming gateway adapter

[`gateway/gateway_stream.py`](../gateway/gateway_stream.py) is a narrow,
authenticated gateway adapter and client fixture for the distributed
installation work. It consumes a read-only placement preview from
[`install_plan.py`](../gateway/install_plan.py) and proves the client and
streaming contract against synthetic loopback upstreams. It does not deploy,
activate, restart or configure a service, and it never reads or renders real
credential values.

## What the adapter owns

- It reads a schema version 1 `install_plan` preview report and prepares the
  same provider, model alias, `/v1` endpoint, environment reference and
  gateway-only posture for both the `terminal` and `desktop` surfaces. It
  rejects client settings that change the preview's `provider_access` or
  `policies`; the prepared settings keep a wildcard `provider.use` deny and
  allow only the configured gateway provider.
- It issues distinct `lead` and `worker` model grants. By default the lead can
  discover and call the plan model alias (`auto`) plus `work`, while a worker
  can discover and call only `work`. Both grants must be nonempty, valid and
  distinct.
- It authenticates bearer tokens for `/v1/models` and
  `/v1/chat/completions` only. Missing, unknown and revoked tokens return 401;
  a granted credential calling a model outside its scope returns 403 without
  contacting the upstream.
- Responses carry the expected public gateway identity header. The client
  rejects responses with a missing or mismatched identity before interpreting
  the response body, including error responses.
- It supports model discovery, incremental SSE text, fragmented tool-call
  arguments, final usage, and non-streaming chat responses through the
  OpenAI-compatible `/v1` paths. Tool calls are forwarded as the upstream
  emitted them and are folded for inspection without granting local tool
  permissions. Local OpenCode permissions remain authoritative and unchanged.
- It does not expose administrative, usage, account or data routes. Unknown
  methods and paths return 404 and do not contact the upstream.

## Command

Prepare client settings from a placement plan without touching the home
directory or contacting the network:

```sh
python3 -B gateway/gateway_stream.py --plan plan.json --home "$HOME" --identity public-gateway-name
```

`--plan -` reads one JSON plan from standard input. A ready preview prints a
sorted JSON `client-config` report containing the shared terminal and desktop
settings, the public endpoint and identity header, the environment reference
for the client key and the derived grants. A blocked placement preview prints
a blocked report with sorted `conflict_codes` and exits `1`. Malformed input,
an invalid home or an invalid configuration exits `2` without echoing plan
contents or credentials.

The prepared configuration contains only `{env:NAME}` references. Actual
scoped tokens are issued separately in memory by `CredentialStore` and are not
written to the configuration, logs or accounting rows.

## Streaming, cancellation and accounting

Every authorized chat request receives one dispatch identifier and one dispatch
attempt. The adapter sends `stream` requests to the configured upstream and
relays validated SSE events as they arrive. A non-streaming response uses the
same request validation and accounting path.

The adapter records exactly one terminal row per dispatched request in an
in-memory `AccountingLedger`, or in a private append-only JSONL file when a
path is supplied. Rows are created with mode `0600` and include:

- `dispatch`, `attempt_id`, timestamp, client surface, grant, model and stream
  flag;
- `status` (`completed`, `cancelled`, `malformed_stream`,
  `malformed_response`, `upstream_denied`, `upstream_error` or `ambiguous`);
- `terminal`, `upstream_dispatched`, `upstream_cancelled` and
  `dispatch_attempts` (always `1`);
- normalized prompt, completion/output, total, reasoning and cache token
  counts when supplied by the upstream, and `tool_call_count`.

Malformed JSON, truncated events, invalid SSE fields, missing completion
markers, invalid choices and malformed non-streaming bodies end as terminal
`malformed_stream` or `malformed_response` records. Upstream 401/403 responses
end as `upstream_denied`; other non-200 responses end as `upstream_error`.
Network failures or interruptions after dispatch end as `ambiguous` unless the
client disconnected first.

An ambiguous outcome is never silently redispatched. The client receives a
terminal error or error event and must reconcile before an operator chooses to
retry. Closing or cancelling a stream closes the upstream connection, prevents
further relay, and records one terminal `cancelled` row with
`upstream_cancelled` set when cancellation was observed. The client-disconnect
signal is recorded before the upstream socket is shut down, and the shared
upstream response object is closed only by the request handler, so a close race
or an idle upstream still resolves deterministically to `cancelled`. An
upstream interruption observed while the client is still connected remains
`ambiguous`. Duplicate accounting for the same dispatch is rejected by the
ledger.

## Security boundaries and fixture use

`GatewayAdapter` binds only a loopback address and is intended for isolated
fixtures. The listener remains plain HTTP by default. Passing a caller-provided
server `ssl.SSLContext` to `GatewayAdapter` (or `server_ssl_context` to
`prepare_adapter`) opts into a TLS listener and advertises an `https://`
loopback endpoint; non-loopback bind addresses are still rejected. It bounds
inbound request bodies, upstream events and total stream size.

`GatewayClient`, `client_from_config` and `HttpUpstream` accept caller-provided
client `ssl.SSLContext` objects for private endpoint trust. Client contexts must
verify certificates and hostnames; contexts with verification disabled are
rejected. Certificate chain and hostname verification failures fail closed as
`IdentityError` with code `tls_identity_mismatch` before the response body is
accepted or a gateway request is dispatched. `GatewayClient` also validates
HTTP(S) endpoints, requires HTTPS for a non-loopback endpoint, verifies the
public identity header and bounds response sizes.
`client_from_config(config, surface, credential)` rejects a surface or prepared
endpoint that does not match the issued credential or configuration.
`prepare_adapter` derives the adapter grants from the same validated preview
report used by `prepare_clients`.

## Real Desktop client verification path

[`gateway/opencode/test_gateway_stream_integration.py`](../gateway/opencode/test_gateway_stream_integration.py)
exercises a real OpenCode TUI for the terminal surface. The Desktop surface is
verified only through an explicit real Desktop client launcher supplied with
`--desktop-client PATH` or `OPENCODE_DESKTOP_TEST_CLIENT`. No PATH lookup or
OpenCode CLI fallback is performed: a value that resolves to the same binary as
`--binary` is rejected as `cli_surrogate_rejected`, and invalid or missing
configured paths fail closed.

When the Desktop client is not configured, the integration run prints
`DESKTOP UNVERIFIED (fail-closed)` and does not claim Desktop acceptance;
`--require-desktop` converts absence into a configuration error. The CLI is
never treated as a Desktop client or given a Desktop credential.

The launcher must drive the installed Desktop application with the disposable
client profile and implement:

```sh
<desktop-client> --gateway-stream-verify <scenario.json>
```

The scenario names the loopback endpoint, expected server identity, identity
header, synthetic allowed/denied/cancel/malformed prompts, model aliases,
evidence file and admin/data routes. The launcher must print one JSON object
containing schema version `1`, surface `desktop`, Desktop client
kind/name/version, verified expected identity, incremental streaming text with a
permitted `read` tool call and positive final usage, an out-of-grant `auto`
model denial, an in-flight cancellation that observed terminal completion, a
terminal `malformed_stream` error with code `malformed_stream`, and `404`
statuses for `/v1/admin`, `/v1/data`, `/v1/usage`, `/v1/accounts` and `/admin`.
`validate_desktop_verification` rejects missing or false claims. The integration
run also independently checks the gateway ledger and scripted upstream: the
allowed turn spans two completed dispatches with one accounted tool call, the
denied model produces no upstream dispatch or accounting row, cancellation
produces one terminal `cancelled` row with `upstream_cancelled`, the malformed
stream produces one terminal `malformed_stream` row without retry, every
upstream request is a `/v1/chat/completions` call, and credentials never reach
upstream requests, accounting rows, launcher output or the scenario file.

The synthetic suite in [`test_gateway_stream.py`](../gateway/test_gateway_stream.py)
uses temporary homes and local loopback servers. It covers:

- read-only, deterministic client preparation from a real `install_plan`
  preview, terminal/desktop equivalence, prepared provider policies, blocked
  and tampered reports, CLI exit behavior and no secret leakage;
- missing, invalid, revoked and wrongly scoped credentials; server identity
  mismatches; unreachable admin/data routes; and surface/configuration checks;
- incremental text delivery, fragmented tool-call arguments, final usage,
  non-streaming tool responses and response size/format failures;
- synthetic upstream denial and server errors, malformed stream variants, and
  ambiguous stream/dispatch/read outcomes with no redispatch;
- in-flight client cancellation, cancellation while the upstream is idle or
  closing, upstream close and exactly one terminal accounting row, including
  private JSONL append and duplicate rejection;
- permitted tool calls and denials from both terminal and desktop fixture
  surfaces with unchanged local permission files;
- fail-closed Desktop client resolution: absence, missing/non-executable paths
  and any path resolving to the OpenCode CLI are rejected, and Desktop
  verification evidence with missing or false identity, streaming, tool,
  usage, denial, cancellation, malformed-stream or admin/data-boundary claims
  is rejected;
- opt-in TLS listener and client certificate verification using disposable
  certificates generated under temporary directories by local `openssl`:
  trusted certificate positive model/chat/stream coverage, TLS cancellation
  with one accounting row, wrong-host and untrusted-CA rejection before
  dispatch, rejected unverified client contexts and unchanged loopback HTTP
  fixtures;
- `gateway_stream.py`, `test_gateway_stream.py` and
  `opencode/test_gateway_stream_integration.py` select the CLI regression
  boundary in `tooling_changes.py`.

Run the focused fixtures offline:

```sh
python3 -B -m unittest discover -s gateway -p 'test_gateway_stream.py' -v
```

The fixture results establish only this isolated adapter behavior against
synthetic upstreams. They do not establish a live deployment.

## Missing runtime wiring and acceptance checks

This story intentionally leaves deployment and activation out of scope. The
following work is still required before treating the adapter as a production
gateway:

- The fixture adapter is not wired into the managed LiteLLM/OpenCode service
  launchers, generated provider profiles, profile migration or client startup
  configuration. Preparing JSON settings does not apply them to any client.
- TLS is available only as an opt-in loopback fixture listener with
  caller-supplied SSL contexts. Split/remote installation still needs managed
  certificate provisioning and rotation, SNI configuration, service launcher
  wiring, client trust-store deployment and a real private remote-host
  acceptance check. Automated TLS checks generate disposable certificates in
  temporary directories; no private keys are committed and no public or remote
  listener is started.
- Credential issuance in `CredentialStore` is in-memory for fixtures. Durable
  credential provisioning, secure rotation, revocation propagation across
  processes and real keychain/environment loading remain unverified and must
  not use real secrets in automatic tests.
- The accounting ledger is a local contract/append file, not wired into the
  production task-metering or delivery reconciliation pipeline. Operator
  rollout must define retention, permissions, rotation and reconciliation with
  existing receipts before relying on it for billing or credits.
- Upstream cancellation is connection close where the HTTP transport supports
  it. Provider-specific cancellation endpoints, billing finalization after a
  cancelled stream and ambiguous-charge reconciliation remain live-service
  checks.
- Local tool permissions are deliberately not implemented or changed by this
  adapter. Real terminal and desktop OpenCode sessions must still be checked
  for permission enforcement, MCP boundaries and tool behavior through the
  relevant CLI/integration suite.
- The supervised macOS executable
  `gateway/opencode/desktop_stream_launcher.py` provides the opt-in real
  Desktop path with no unattended GUI control. Quit an idle Desktop first, then
  run:
  `python3 -B gateway/opencode/test_gateway_stream_integration.py --binary "$HOME/.local/bin/opencode" --require-desktop --desktop-client "$PWD/gateway/opencode/desktop_stream_launcher.py"`.
  It launches the actual `/Applications/OpenCode.app` isolated under a
  generated temporary desktop-client folder and writes `instructions.json`
  there. The operator uses the real GUI with new sessions per prompt and
  clicks Stop during a partial stream; never substitute the CLI. Within 720
  seconds the operator must atomically provide private `observations.json`
  (`0600`) there with `streaming` (`model`, `incremental`, `final_text`,
  `tool_calls`, `usage` containing `prompt_tokens`, `completion_tokens`,
  `total_tokens`), `denied` (`model`, `rejected`, `reason`), `cancellation`
  (`in_flight`, `cancelled`, `terminal`) and `malformed_stream` (`model`,
  `terminal`, `error_code`). Observations must not be guessed or hardcoded.
  Identity and boundary probes run via the launcher, and the ledger is checked
  separately.
- No real remote host, SSH trust, TLS certificate, keychain entry, provider
  endpoint, paid inference or actual desktop client was contacted by the
  automatic fixtures. Report actual binaries, simulated dependencies and
  unverified live checks separately when signing off an installation; see the
  [verification matrix](reference/verification.md).

### Desktop worker requests

The adapter accepts a validated reasoning effort. For Desktop, an invalid
first event returns a 502 response with `x-should-retry: false` before any
stream headers are committed. Errors after streaming starts remain error
events. Terminal clients retain early headers for idle cancellation.

OpenCode 2.6.7 and 2.7.0 can send the first user message for automatic titling
even when the selected model is denied. The worker grant blocks the observed
tool-free title template before dispatch. This check only recognizes the
tested template. Repeat the upstream denial check on client upgrades.
