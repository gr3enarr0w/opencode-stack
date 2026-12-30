# Outage recovery

This page describes the opt-in outage reconciliation store in [`gateway/outage_recovery.py`](../gateway/outage_recovery.py) and its synthetic acceptance fixtures for story [#426](https://github.com/gr3enarr0w/opencode-stack/issues/426). The implementation is local, requires explicit opt-in, and is not wired into client or service startup. The fixtures do not activate routes, modify live configuration or user state, contact hosted providers, or spend provider credits.

## Opt-in implementation

`OutageRecovery` is a private local SQLite reconciliation journal. Constructing it requires either `OPENCODE_OUTAGE_RECOVERY=1` or explicit `enabled=True`; no repository launcher, plugin, broker or service sets that flag. Callers also supply the local state path, so there is no machine-specific default. The journal file is created with private `0600` permissions and rejects links, shared permissions or non-regular files.

The store records each chat request or local write/tool action with:

- the requested work and a payload digest, so reusing an ID for different work is rejected;
- an exact destination fingerprint (`endpoint`, gateway `identity`, client `surface`, optional `account` and `provider`) and the requested model alias, without storing credentials;
- the last interruption stage (`before_dispatch`, `during_stream`, `after_tool_action`, `before_acknowledgement`), attempt count, response digest and per-action status;
- a reported work state of `unsent`, `completed` or `uncertain`, an acknowledgement state, and a reconciliation recommendation (`resume`, `acknowledge`, `reconcile`, `cancel` or `none`).

Behavior enforced by the implementation:

| Recovery requirement | Implementation behavior |
| --- | --- |
| Preserve local and session work | The journal never edits workspace files, session history or client configuration. It records digests and states only; cancellation, acknowledgement and refusal leave local files and session history untouched. |
| Report disconnection before dispatch | A request interrupted before dispatch remains `unsent` with no transport attempt. Unsent work may be resumed once after reconnecting. |
| Report disconnection during streaming | A dispatch interrupted before a complete response is `uncertain`. Repeating `resume` is refused, so an uncertain request is never automatically replayed or charged twice. |
| Report disconnection after a tool action | Applied local tool actions keep their local changes and are reported as completed work with acknowledgement pending. Repeating the same action or resuming uncertain work raises `OutageConflict`. An uncertain action cannot be completed or replayed automatically. |
| Report disconnection before final acknowledgement | A complete response received before acknowledgement is reported as completed with acknowledgement pending. After reconnect, `acknowledge` records confirmation without sending the request again. |
| Reconnect to the authenticated destination | `reconnect` compares the exact stored endpoint, identity, surface, account and provider and calls the authenticated client's model discovery. A mismatch is denied with `PermissionError` instead of switching account, endpoint, direct provider or paid fallback. |
| Deny routes when authorization changed | A 401/403 authentication failure or a model no longer in the client's grant marks the route `denied` and refuses resume. A transport-unreachable destination is reported separately as `unreachable` and does not redirect to another route. |
| Cancel and resume | Cancellation is terminal for incomplete work, invokes the active in-flight stream's `cancel()` (and any supplied stream), and preserves local changes. `GatewayClient.cancel(request_id)` and the recovery journal coordinate so an interrupted stream reports `cancelled` rather than being replayed. Resume is limited to `unsent` work; completed or uncertain work must be acknowledged or explicitly cancelled. Pending or applied tool actions must be reconciled before a request can resume or be acknowledged. |
| Local-only independence | Local work preparation, tool-action tracking, reporting, acknowledgement, cancellation and the SQLite journal perform no socket operations and need no remote client or endpoint. |

## Client reconciliation entrypoint

`reconcile_existing(path, request_id, client, *, account=None, provider=None, enabled=None, environ=None)` maps an existing private journal record to a safe action for terminal or desktop clients. It refuses a missing journal instead of creating one, reconnects only through the exact stored destination and client model grant, and returns the report whose `next_action` tells the caller whether to resume explicitly, acknowledge, reconcile or cancel. It never dispatches or replays chat work. Previously denied records and any destination or authorization change fail closed with `PermissionError` before contacting the candidate client, so retries cannot silently switch routes.

## Fixture coverage

[`gateway/test_outage_recovery.py`](../gateway/test_outage_recovery.py) is discovered by the default suite and can also be run directly:

```sh
python3 -B -m unittest discover -s gateway -p 'test_outage_recovery.py'
```

The file keeps the prerequisite-independent fixtures and adds opt-in store and simulated-client regressions:

| Recovery requirement | Existing interface or fixture exercised | Fixture behavior |
| --- | --- | --- |
| Reconcile interrupted requests before retry | [`delivery_recovery.py`](../gateway/delivery_recovery.py), [`delivery_revision.py`](../gateway/delivery_revision.py), and `OutageRecovery` | An active claim with an interrupted local edit returns `reconcile`, rejects a duplicate or recovering claim, rejects stale completion against a newer revision, and refuses further retry after cancellation. `OutageRecovery` refuses resume of dispatched, uncertain or acknowledged work and rejects duplicate different work under the same request ID. |
| Preserve local and session work | Local workspace files, delivery journal, and outage SQLite journal | Reconciliation, cancellation, reconnect and acknowledgement leave the current local edit and an unrelated local session history file unchanged. A later edit is never overwritten by a delayed acknowledgement or replayed tool action. |
| Report unsent, completed, and uncertain state | `OutageRecovery.disconnect`, `report`, `resume`, `reconnect`, `acknowledge`, `cancel`; `Journal.recovery_action`, `read`, and `recovery_counts` | Before-dispatch disconnection reports `unsent`; during-stream stream or non-stream disconnection reports `uncertain` only after a dispatched attempt, and a completed response with pending acknowledgement survives before-acknowledgement disconnection; after-tool-action disconnection reports completed work with pending acknowledgement. Calling `disconnect` for during-stream while work is still unsent, or before-dispatch while dispatched, still raises `OutageConflict`, and terminal work cannot record a new disconnect. `reconcile_existing` reconciles the dispatched-then-interrupted records for both clients against the original authenticated destination and fails closed on changed auth or destination without dispatch. Disconnect stages are exercised with a simulated client and with the authenticated loopback adapter. |
| Deny changed authorization and unavailable routes | `OutageRecovery` destination and model-grant checks; journal owner/authorization checks; local broker | A changed endpoint, identity, surface, account or provider raises `PermissionError` without contacting the candidate destination. Revoked credentials, a valid credential with a reduced grant, a swapped server identity and removed model grants mark the route `denied`; an unreachable listener is reported as `unreachable` without fallback. Owner mismatch or revoked journal authorization raises `PermissionError`. Unapproved broker routes and routes without configured keys are not dispatched. |
| Use only explicitly eligible failover | [`broker.py`](../gateway/broker.py), [`policy.py`](../gateway/policy.py) | A synthetic transport failure fails over only to the next eligible configured route and returns no response when no route remains. A synthetic disconnect after a paid reservation returns no response; reopening the budget preserves that reservation and prevents an unreserved paid retry. |
| Never silently use another account, direct route, or paid fallback | [`gateway_stream.py`](../gateway/gateway_stream.py), [`account_recovery.py`](../gateway/account_recovery.py), [`recovery_evidence.py`](../gateway/recovery_evidence.py), [`paid_fallback.py`](../gateway/paid_fallback.py) | Terminal and desktop credentials issued by the simulated loopback adapter are revoked after a disconnect; resume is denied and no alternate credential or provider is selected. Changed provider authentication quarantines only the exact mapped account and its sibling deployments. Direct Anthropic rows without credentials are reported rather than restored. Tool history disables configured fallbacks for that request. Recovery evidence must be a fresh exact account/deployment/attempt success. Paid fallback generation requires explicit opt-in and keeps metered routes as terminal fallbacks. |
| Verify cancellation, reconnect and resume for terminal and desktop | `GatewayAdapter`, `GatewayClient`, `CredentialStore` and `AccountingLedger` from [`gateway_stream.py`](../gateway/gateway_stream.py) with an in-process simulated upstream transport | For both `terminal` and `desktop` surfaces, `configured_recovery_cancels_inflight_stream_for_both_clients` cancels an in-flight stream after its first event, checks one terminal `cancelled` ledger row with no second dispatch, and confirms request-ID replay is refused. `configured_recovery_reconnect_denies_revoked_authorization_without_dispatch` revokes the credential while disconnected and asserts reconnect and resume fail closed with no upstream dispatch or fallback. Existing fixture checks also record interrupted dispatches as `uncertain` without replay, reconnect to the authenticated gateway, acknowledge complete work without resending, survive listener stop/restart while unsent or awaiting acknowledgement, and deny swapped identity or reduced grants. Local files remain unchanged and the stored journal does not contain the credential token. |
| Local-only independence from remote connectivity | Outage journal, delivery journal, saved usage snapshots, paid budget | Journal, usage-report and budget operations succeed while socket creation is patched to fail. Local-only outage preparation, tool-action tracking, acknowledgement and cancellation succeed with no remote client or endpoint under the same socket denial. |

The terminal and desktop checks use `GatewayClient`/`GatewayAdapter` loopback fixtures and an in-process upstream transport. They do not launch a real OpenCode terminal or desktop application. The paid reservation fixture proves local state behavior only; it does not stand in for a live gateway, LiteLLM or paid provider.

## Synthetic setup and limits

All fixtures use temporary directories that are removed on cleanup. The delivery journal, outage journal, budget and any emitted ledger are local files in those directories. Workspace edits, session history, provider rows, authorization flags, recovery evidence, saved usage snapshots, credentials, stored destinations and transport responses are synthetic. No Keychain item, LaunchAgent, user configuration, provider credential, or live service is read or changed.

Broker tests replace the send function with a synthetic in-process response or exception, so no remote endpoint is contacted. The outage-store tests use simulated client objects and, for the terminal/desktop check, a loopback `GatewayAdapter` with an in-process transport; the adapter binds `127.0.0.1` only. The account-recovery tests construct a temporary profile describing synthetic mapped accounts and a missing direct Anthropic credential. The paid-fallback generator test uses a synthetic profile and allowance policy and makes no provider requests.

These fixtures establish local opt-in store behavior, refusal paths and simulated protocol behavior only. They do not establish activation readiness, live availability, real billing, or end-to-end recovery of a running terminal or desktop session.

## Related regression coverage

The new file complements existing offline and fixture checks:

- [Delivery recovery lifecycle](../gateway/test_delivery_recovery.py) and [recovery binding](../gateway/test_recovery_binding.py)
- [Saved account usage reconciliation](../gateway/test_account_usage.py)
- [Account quarantine, probe, and fallback guards](../gateway/test_account_recovery.py)
- [Paid fallback generation, runtime guard, and staging](../gateway/test_paid_fallback.py)
- [Broker, budget, routing, and outage snapshots](../gateway/test_gateway.py)
- [Authenticated streaming gateway adapter and client fixture](../gateway/test_gateway_stream.py)
- [Free budget-cap fallback client guard](../gateway/opencode/free-budget-fallback.test.ts)
- [Native routing integration with a synthetic provider](../gateway/opencode/test_routing_integration.py)

The existing Node budget guard checks one free retry at the native cap and rejection of authentication, throttling, upstream, remote, and concrete-model requests. It does not simulate a terminal or desktop outage.

## Remaining gaps and prerequisite blockers

### Production wiring and client activation

`OutageRecovery` is an opt-in library only. It is not imported by `gateway/opencode/plugins/local-routing/index.ts`, `gateway/broker.py`, generated client configuration, service launchers or profile migration, and no launcher sets `OPENCODE_OUTAGE_RECOVERY=1`. The journal records request and action metadata; it does not itself perform tool edits, persist OpenCode session history, or own client UI state. Real deployment wiring needs a reviewed integration that decides how a client persists and resumes these records and how local work stays independent when no remote gateway is configured.

### Terminal and desktop outage simulation ([#422](https://github.com/gr3enarr0w/opencode-stack/issues/422))

The fixtures do not launch a real OpenCode terminal or desktop application, inject a provider or network outage into that user-visible session, cancel from the terminal or desktop UI, restart the real client, or assert an observable recovery result in the UI. The `GatewayClient`/`GatewayAdapter` checks prove the local protocol and coordinator behavior with simulated transports only. Completing that acceptance path depends on the prerequisite work tracked by [#422](https://github.com/gr3enarr0w/opencode-stack/issues/422) and separate live client checks.

### Authenticated reconnect and live service behavior ([#423](https://github.com/gr3enarr0w/opencode-stack/issues/423))

The simulated reconnect authenticates against an in-memory loopback credential store and compares destination metadata. It does not establish an authenticated reconnect to a live gateway, durable credential issuance or rotation across processes, live authorization changes on an active session, TLS/remote endpoint setup, active LiteLLM runtime behavior during a real outage, real provider failure semantics, real account billing, or continuation of a live session across an actual process restart. Those paths depend on the prerequisite work tracked by [#423](https://github.com/gr3enarr0w/opencode-stack/issues/423) and the separate live-service verification process.

Real provider charges, provider-side duplicate-request behavior, keychain revocation and paid-fallback behavior remain outside these automatic synthetic checks. They require explicit authorization where hosted usage would occur; no hosted checks or provider credits are used by this fixture set. The new cancellation and revocation checks use the loopback `GatewayAdapter` and in-process simulated transport only; they do not launch or verify a real OpenCode terminal or desktop application, a live gateway, or an actual provider account.

## Registration and verification status

Because the implementation adds an opt-in gateway module and regression file, [`gateway/tooling_changes.py`](../gateway/tooling_changes.py) registers `gateway/outage_recovery.py` and `gateway/test_outage_recovery.py` for CLI regression selection. It also registers the loopback fixture dependency `gateway/gateway_stream.py` and `gateway/test_gateway_stream.py`. The documentation path is not an OpenCode integration path.

This document describes fixture and unit coverage and claims no executed test output or live verification. Record the actual suite command, results, binaries, simulated dependencies and unverified live checks in the parent verification run.
