# Managed remote tasks capability check and opt-in simulated pilot

Status: **opt-in local simulation and evidence only**. This change adds an
explicitly invoked local, loopback-only simulated pilot in
[`gateway/remote_tasks.py`](../gateway/remote_tasks.py) with offline regression
tests in [`gateway/test_remote_tasks.py`](../gateway/test_remote_tasks.py), plus
the existing capability check. It adds no managed remote task hosting, dispatch
route, credential, production deployment, auto-activation, or remote execution.
The Mac remains the execution owner. Any managed placement or hosting decision
is still blocked by #436, #438, #437 and #451. Disconnect handling and lifecycle
boundaries stay coordinated with #419 through #427, including #426.

The capability check is
[`gateway/opencode/test_remote_tasks_integration.py`](../gateway/opencode/test_remote_tasks_integration.py).
It runs only against a disposable temporary `HOME` and `XDG_{CONFIG,DATA,CACHE,STATE}_HOME`,
a loopback fixture provider or the loopback simulated worker, and the real
installed OpenCode binary supplied with `--binary`. It does not use external
accounts, hosted services, personal memory, Engram data, credentials, or a
network beyond `127.0.0.1`. The simulated worker is fixture code, not native
OpenCode or Forge support. The integration script imports the same simulated
worker implementation from `gateway/remote_tasks.py`.

## Prerequisites

- A real installed OpenCode **2.6.7** executable. Pass it explicitly:

  ```sh
  python3 -B gateway/opencode/test_remote_tasks_integration.py --binary /path/to/opencode
  ```

  `OPENCODE_TEST_BINARY` or the usual installed locations are fallback defaults.
  The probe fails if the binary does not report `2.6.7`; record any different
  binary as a separate result rather than silently treating it as this check.
- Python 3.12 with the repository's test environment. The capability script
  itself uses the standard library and the existing
  [`test_cli_ux.py`](../gateway/opencode/test_cli_ux.py) PTY/terminal harness;
  it does not need LiteLLM, Strands, Engram, Ollama, launchd, or a user profile.
- No pre-existing OpenCode service, session, model, provider key, or routed
  host configuration is read or reused. The script strips ambient settings to a
  fixture-only environment and creates temporary directories with `TemporaryDirectory`.
- The opt-in simulated pilot and its offline regressions need no OpenCode
  binary, service, model, or network:

  ```sh
  python3 -B -m unittest discover -s gateway -p 'test_remote_tasks.py'
  python3 -B gateway/remote_tasks.py pilot
  ```

  `pilot` creates and removes its own disposable temporary root, prints one JSON
  report and never starts a persistent server. `--fixture-root` accepts an
  explicit empty disposable directory when the fixture files should be retained
  for local inspection.
- Run the repository's normal checks separately. This change does not modify
  OpenCode behavior, permissions, configuration, or activation. The simulated
  lifecycle is registered in `tooling_changes.py` and
  `test_remote_tasks_integration.py` is run by
  [`cli_regressions.py`](../gateway/opencode/cli_regressions.py); changed-suite
  and `./test.sh --cli` selection follow [`AGENTS.md`](../AGENTS.md) and the
  [verification matrix](reference/verification.md).

## Opt-in local simulated pilot boundary

`gateway/remote_tasks.py` provides the smallest working simulation of the
proposed lifecycle without enabling remote execution or dispatch:

- Importing the module starts nothing and reads no state. Only an explicit
  client call or CLI `pilot` action runs the fixture.
- The simulated worker binds only `127.0.0.1`, and `SimulatedWorkerClient`
  accepts only an integer loopback port and constructs a `127.0.0.1` URL. Proxy
  environment settings are ignored for loopback requests.
- `SimulatedWorkerStore` copies a source directory only when it already exists
  under the caller's explicit allowed fixture root. It copies with symlinks
  preserved; a source/edit/artifact path that resolves outside its allowed root
  is refused. It applies only caller-supplied text to the isolated copy, with
  no shell, subprocess, provider, credential read, or external host contact.
- Each task gets an ephemeral task-scoped bearer token returned once; fixture
  state stores only its SHA-256 hash and is written privately (`0600`). Other
  tasks' tokens cannot read a task. The worker refuses missing/wrong tokens,
  cross-task access, unsafe paths, non-queued starts, and a different
  idempotency key.
- A disconnect after a durable worker commit surfaces as explicit
  `outcome-unknown`; an unreachable status request remains unknown with
  `retry_allowed` false rather than being silently converted into success or a
  retry. Restarting the fixture from its local state recovers the committed
  completion, and the same idempotency key replays without a second edit.
- Failed runs expose `failed`, the error, and one attempt; same-key retry keeps
  the recorded failure. Queued tasks can be cancelled, and starting them after
  cancellation is refused. Repeating teardown is safe and removes only the
  isolated checkout.
- `stage_reviewed_file` stages returned content outside the source checkout.
  `apply_reviewed_copy` creates a new copy and applies only explicitly listed,
  path-confined reviewed files; the source remains unchanged. These helpers do
  not write a source worktree or auto-apply edits.

The pilot report contains fixture statuses, booleans and relative fixture paths,
never a bearer token. `fixture_failure` is a deterministic local simulated
failure control used by the tests, not a real worker error injector.

## What the check observes

### 1. Binary and CLI capability discovery

`probe_cli` invokes the supplied binary with `--version`, `--help`,
`serve --help`, and `attach --help` in a fresh isolated home with no network
requests. It asserts the observed version contains `2.6.7` and prints a
`CAPABILITY_CLI` JSON record of what the installed binary's help actually
reports:

- whether `run`, `serve`, `attach`, `mini`, `web`, and `acp` are listed;
- whether `serve` help mentions hostname/port options;
- whether `attach` help is available and mentions a URL/server;
- whether `--standalone` and remote/task/worker/dispatch terms appear in help.

The record is evidence from the run, not a pre-recorded claim. Absence of an
attach command, remote option, or dispatch wording is reported as observed
absence, not converted into an assertion about undocumented features.

### 2. Real OpenCode TUI and effective-profile fixture

With the same isolated environment and a loopback OpenAI-compatible fixture,
the script exercises:

- **TUI `--standalone`:** launches the installed binary through the existing
  PTY harness with `--standalone --prompt`, waits for the visible fixture reply,
  checks that the fixture request used the environment-supplied credential, and
  asserts that session state files were written under the temporary isolated
  data/state/home directories. The config is copied from the tracked
  `gateway/opencode/opencode.json` shape with plugins, instructions, and MCP
  removed and only the loopback provider URL, environment key reference, and
  permissions overridden.
- **Shared loopback `serve`:** starts `opencode serve --hostname 127.0.0.1` on a
  free loopback port with a generated Basic-auth password, creates a session
  through the local `/api/session` API, prompts it, and observes the fixture
  model request. The fixture returns a `write` tool call; with fixture
  permission `allow`, the script asserts the host OpenCode process writes the
  file only inside the temporary project worktree, completes the turn, and
  stores session state under isolated temporary directories. The config file
  contains only `{env:OPENCODE_GATEWAY_KEY}`, never the fixture token.
- **Standalone denial:** runs `opencode run --standalone --format json` with
  fixture permission `edit` denied. The script asserts the file is not created,
  the turn still completes with an observed reply, and local session state
  remains under the temporary directories. It records whether the host hid the
  `edit`/`write` tools or accepted the fixture's write attempt and denied it at
  runtime; either observed path must leave the worktree unchanged.

- **Loopback attach and approval boundary:** starts the same disposable
  isolated `serve` instance in `loopback-attach` with fixture permission `edit`
  denied, drives a denied-edit turn on the server (asserting the host worktree
  file stays absent and recording whether the tool was hidden or denied), then
  invokes the real TUI with `[binary, "--server", url]` (the native server
  flag, not the `attach` subcommand) against that disposable server, using the
  isolated Basic-auth environment. The harness checks the reply and summary,
  then a fresh attached turn that reaches the actual server and the
  model's denied-edit attempt while the host leaves the worktree file absent.
  It asserts the fixture model was reached with the environment credential, the
  host denied or hid the write path, the config file never held the key, and
  session state exists only under the temporary isolated directories. No remote
  URL, hosted service, or ambient profile is contacted.

The check therefore records the fixture ownership boundary for each tested
mode: the local OpenCode host process owns session persistence, the worktree,
tool execution, and configured approval/permission enforcement; the fixture
credential is supplied from the isolated environment and sent only to the
loopback provider. It exercises actual loopback `attach` against the
disposable denied-edit server; a shared TUI daemon without a disposable server
remains unverified as recorded below.

### 3. Simulated managed-worker pilot fixture

The simulated worker is an in-process loopback HTTP service with persistent
fixture state under the temporary root, implemented in
[`gateway/remote_tasks.py`](../gateway/remote_tasks.py), exercised directly by
[`gateway/test_remote_tasks.py`](../gateway/test_remote_tasks.py), and called by
the integration script. It is intentionally separate from OpenCode product code
and is not evidence of managed hosting or dispatch support. It demonstrates the
minimum pilot lifecycle expected before a managed option is proposed:

- **Isolated checkout provisioning:** creates a copy of a fixture source repo
  under the worker's temporary checkout root; the source fixture remains
  unchanged.
- **Status:** exposes task id, status, attempts, error, and result availability
  over loopback with a per-task bearer token.
- **Disconnect recovery:** commits an edit and persists completion, then drops
  the response connection. The client treats the outcome as `outcome-unknown`
  rather than assuming failure or success. After the worker is stopped and
  restarted on the same loopback port from persisted state, status reports
  completed with one attempt.
- **Retry safety:** retrying with the same idempotency key replays the stored
  result without a second edit or attempt; a different idempotency key returns
  a conflict. A failed worker run reports `failed` with one attempt, and a
  same-key retry keeps the recorded failure without duplicating work. The
  failed status reports `retry_allowed` true only to mean that same-key replay
  is safe; it does not start a new attempt, and a different key still conflicts.
  Automatic failure recovery is not simulated.
- **Unreachable worker:** after stopping the worker, a status request fails as
  unreachable and the client-side record remains unknown; it is not silently
  converted to a successful or retried result.
- **Cancellation:** a queued task can be cancelled; starting it afterward is
  refused with a conflict.
- **Diff and artifact retrieval:** returns a unified diff and file content;
  paths are confined to the checkout and traversal/absolute paths are refused.
- **Scoped credentials and enforcement:** task tokens are task-scoped, stored
  only as hashes in persisted fixture state, rejected when missing or wrong, and
  a token for one task cannot read another. Source paths must stay under the
  fixture projects root.
- **User review of returned edits:** returned content is staged outside the
  source checkout; the source remains unchanged until an explicit review
  decision copies it into a disposable reviewed copy.
- **Teardown:** removes the isolated checkout and invalidates its diff/artifact;
  repeated teardown is safe, while the source fixture and its notes file remain
  unchanged.

## Ownership and boundary comparison

| Mode / path | Session state | Credentials | Worktree | Tools and approvals | Evidence status |
| --- | --- | --- | --- | --- | --- |
| Local shared `serve` (loopback fixture) | Local OpenCode host process; isolated temporary XDG/HOME | Fixture environment reference; only loopback provider key | Temporary project directory on the local host | Local OpenCode process and configured permission rules | Exercised by `native_capabilities`; session persistence, host tool write, and permission allow asserted |
| TUI / `run` with `--standalone` | Local OpenCode process; isolated temporary XDG/HOME | Fixture environment reference; only loopback provider key | Temporary project directory on the local host | Local OpenCode process and configured permission rules | TUI reply/state and standalone denied-edit tool removal exercised; cross-daemon sharing not separately asserted |
| Native `attach` to loopback disposable `serve` | Disposable server process; isolated temporary XDG/HOME | Generated Basic Auth password in isolated env; fixture key only to loopback provider | Temporary project directory on the local host | Disposable server's `edit` deny rule; worktree write stayed absent | Exercised by `attach_approval_boundary`; real remote URL and any dispatch remain manual-only open verification below |
| Existing managed delivery / dispatch on this Mac | Local OpenCode sessions and dispatch journal/state | Local gateway/scoped key handling; no remote worker credential | Local checkout/worktree | Local permissions, scoped roles, and review/verification controls | Covered by existing local suites (see below), not a remote task queue |
| Proposed Forge placement / Mac execution boundary | Forge routing/classification/accounting claim is design context only; no Forge host contact | Design context only | Mac execution workspace claim is design context only | Design context only | Not implemented or observed; blocked by #436, #438, #437, #451 |
| Simulated local worker pilot fixture (`gateway/remote_tasks.py`) | Fixture loopback service state under temp root; module import starts nothing | Per-task token in memory; hash in private fixture state | Isolated temp checkout copy | Fixture host-side path/token checks; review gate before applying returned edits | Exercised by offline unit regressions and `simulated_worker_lifecycle`; explicitly simulated, opt-in, loopback-only, not managed hosting |

### Documented hosted lifecycle comparison

The hosted task lifecycles documented for Claude Code on the web and Codex
cloud describe remote/cloud task intake, managed environment/checkout
provisioning, task status and output, continuation or cancellation, and
returned edits/diffs or repository updates for review. The public references
provided for this story are
[Claude hosted work](https://code.claude.com/docs/en/claude-code-on-the-web)
and the [Codex cloud command history](https://learn.chatgpt.com/docs/changelog).
Those vendor descriptions are external documentation, not executed by this
check and not a statement of current account features. Verify the current
vendor documentation separately before turning any comparison into a
requirement.

The local comparison is narrower:

- Native OpenCode here gives local shared-service and standalone execution,
  local session persistence, host-owned worktrees and tools, configured
  permissions, and local dispatch/role controls. Existing local verification
  covers scoped roles, permission denial, local dispatch planning/review, and
  hosted-delivery adapter fixtures; see
  [development agents](how-to/development-agents.md),
  [`install_development_agents.py`](../gateway/install_development_agents.py),
  [`opencode_stack.py`](../gateway/opencode/opencode_stack.py),
  [`dispatch.py`](../gateway/opencode/dispatch.py),
  [`test_development_agents_integration.py`](../gateway/opencode/test_development_agents_integration.py),
  [`test_native_dispatch_feedback.py`](../gateway/opencode/test_native_dispatch_feedback.py),
  [`test_hosted_delivery_adapter_feedback.py`](../gateway/opencode/test_hosted_delivery_adapter_feedback.py),
  and [`hosted_probe.py`](../gateway/opencode/hosted_probe.py).
- Those controls do not by themselves provide a remote durable task queue,
  worker reachability/status, disconnect recovery, retry-safe remote
  idempotency, or remote host-side enforcement. The opt-in local simulated
  fixture in `gateway/remote_tasks.py` makes the minimum observable controls
  executable and regression-tested, but it is not an implementation of a
  remote durable queue, managed hosting, remote execution, or dispatch.
- Existing repository "managed jobs" are local LaunchAgent provisioning and
  lifecycle checks ([`managed_jobs.py`](../gateway/managed_jobs.py),
  [managed upgrade verification](how-to/verify-managed-upgrade.md)); they are
  not managed remote task execution.

## Decision and open verification

The opt-in module closes only the local demonstration and regression gap: the
simulated lifecycle can be run explicitly against disposable local fixtures
without touching a live host, profile, provider, credential, or service. It does
not enable remote execution, dispatch, or hosting, and does not by itself
justify them. No hosting, credential, routing, dispatch, or activation change is
proposed by this work. The installed native controls already cover local
shared/standalone execution, local worktree ownership, host-side
tool/permission enforcement, and local review. A managed option is not
justified until a run on the real installed 2.6.7 binary records a demonstrated
gap that the local controls cannot close, and until blockers #436, #438, #437
and #451 clear with coordination through #426 and #419–#427.

### Acceptance audit of the simulated worker

This audit is limited to the opt-in local simulation and its documentation. It
does not authorize hosting, dispatch, credentials, activation, or a Forge/Mac
placement change.

| Acceptance criterion | Audit status | Evidence and remaining limit |
| --- | --- | --- |
| Installed OpenCode 2.6.7 TUI and effective profile; shared service, `--standalone`, attach/dispatch support and host ownership | Partially automated; manual-only items remain | `probe_cli` and `native_capabilities` record version/help, isolated TUI `--standalone`, loopback `serve` with a host-side write, a denied standalone edit, and actual loopback `attach` to a disposable denied-edit server. Remote attach URLs, shared-service TUI without a disposable server, and the real effective user profile remain manual-only below. |
| Record installed controls and close verified gaps | Satisfied for documented controls | The ownership table and linked local suites record session, worktree, tool, permission, dispatch and review ownership. No product behavior or permission was changed. |
| Compare Mac/Forge boundary, remote attachment fixture and existing managed dispatch with Codex/Claude lifecycle | Satisfied as a documentation comparison; live paths unverified | The ownership table and hosted-lifecycle comparison cover the design-context Forge boundary, existing local dispatch/hosted-delivery controls and the generic hosted stages. The local attachment fixture uses a disposable server. It does not contact Forge or a vendor service. |
| Simulated worker checkout provisioning, status, disconnect recovery, cancellation, diff/artifact retrieval, teardown | Satisfied in simulation only | `gateway/remote_tasks.py pilot`, offline regressions and the integration fixture assert the isolated copy, status, dropped-response `outcome-unknown`, restart recovery, idempotent replay, queued cancellation, confined diff/artifact and safe teardown. |
| Failed/unreachable status, retry safety, scoped credentials, host-side enforcement, user review | Satisfied in simulation only | Tests assert failed status and attempts, same-key failed replay without duplicate work, conflict on a different key, unreachable `outcome-unknown` with `retry_allowed` false, task-scoped hashed tokens on all task routes, source/path confinement, and review staging that applies only explicitly listed files. This is retry safety, not automatic failure recovery. |
| Decide whether a managed option closes a demonstrated gap | **Decision: no managed option or hosting/dispatch change proposed** | The simulated worker demonstrates the pilot lifecycle and regression boundary, not a gap beyond the documented native local controls. A managed option would need a demonstrated gap on the installed binary plus clearing #436, #438, #437 and #451 with #426 and #419–#427 coordination. |

Remaining limitations of the opt-in simulated pilot:

- The worker is a local fixture over loopback and applies caller-supplied text
  to a copied fixture. It does not run a model, shell, build, or real remote
  worker, and it is not an OS sandbox or container.
- Its persisted state is a private local JSON file, not a distributed durable
  queue; disconnect recovery is simulated within one local process lifetime and
  a restart on the same loopback port. Host crashes, concurrent multi-host
  workers, and clock/session expiry are untested.
- Task tokens are fixture tokens whose hashes are stored locally; there is no
  external secret store, token rotation, or live service authentication. The
  create operation is local fixture provisioning under the allowed root, not a
  remote intake endpoint.
- Review helpers stage and copy files in disposable local directories only.
  They do not integrate with a live worktree, editor, Git push, or UI, and the
  operator must still decide what to keep.
- Real OpenCode `attach`, shared daemon behavior, a real Forge boundary, hosted
  providers, and deployed services remain unverified as listed below.

Open verification remains:

- `opencode attach` against a real remote URL, including remote URL handling,
  authentication beyond the loopback disposable server, and visibility of
  session ownership across machines. Loopback attach against a disposable
  isolated server is now exercised by `attach_approval_boundary`; no remote
  host is contacted.
- Any native remote dispatch/worker management, if present in a future binary;
  help discovery records wording but does not exercise it.
- A shared-service TUI without `--standalone` (not launched here to avoid an
  ambient or orphaned service daemon); shared service behavior is exercised
  through explicit loopback `serve`.
- The effective installed user profile and real Mac/Forge boundary. The check
  uses a disposable config copy and never contacts Forge; no Forge host,
  credentials, or external account is exercised.
- Vendor hosted lifecycle details in the Claude and Codex documentation above.
  They are documentation comparison only, not live hosted evidence.
- The separate repository verification requirements for any future behavior
  change, including the relevant fixture scenario and `./test.sh --cli`, and
  separate live-service checks when an affected integration is available.

### Manual-only non-destructive checks

These checks are not automated because they exercise the real installed
profile, `attach`, or an operator environment. Use only disposable directories
and fixture credentials, never the user's profile, personal memory, or
production credentials. Do not start a persistent service or contact Forge.

1. **Installed binary and disposable mode fixture.** Run the existing check
   against the installed executable:

   ```sh
   python3 -B gateway/opencode/test_remote_tasks_integration.py --binary "$(command -v opencode)"
   ```

   Record the printed `CAPABILITY_CLI` facts and the observed TUI, loopback
   `serve`, denial, loopback `attach`, and simulated-worker outcomes. This does
   not exercise remote attach URLs or the effective user profile.
2. **Actual loopback `attach` and shared-service TUI fixture.** The loopback
   `attach` portion of this step is now exercised by `attach_approval_boundary`
   in the script above: it starts an isolated disposable `serve` with `edit`
   denied, drives a denied-edit server turn, then invokes
   `opencode --server http://127.0.0.1:<free-port>` in the same isolated
   environment and asserts the credential reached only the loopback provider,
   no host-side write occurred, and session state stayed in the disposable root.
   Any shared-service TUI without a disposable server, or attach against a
   non-loopback URL, remains manual-only: isolate `HOME` and all
   `XDG_{CONFIG,DATA,CACHE,STATE}_HOME` variables, use only a disposable fixture
   config and temporary credentials, stop the server, remove the root, and
   record any failure or timeout as an unverified path. Never dispatch to a real
   remote host.
3. **Effective installed profile and Mac/Forge boundary.** Inspect the effective
   profile path and configuration shape read-only without printing secret
   values, and run a session only with separate explicit authorization for any
   hosted request. Record the observed ownership boundary using the table above.
   Do not contact Forge or change placement as part of this audit; record the
   Forge boundary as design context until a separately authorized check exists.

[Documentation index](../README.md)
