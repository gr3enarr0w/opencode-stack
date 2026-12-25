# Audit an Auto migration

## Preview, apply, verify, and roll back

Run from the repository root with Python and PyYAML available. Confirm which
launchd job and OpenCode profile are active, then supply their files explicitly.
If you pass multiple client profiles, put the active one first. Capture the
original `/v1/models` response with the existing **scoped** client key; save just
the JSON response, not headers, command transcripts, or the key. Store artifacts
in a private directory. The commands do not discover active processes or read
keys from your environment.

```sh
python3 -B gateway/migrate_auto.py /path/to/litellm.yaml /path/to/spec.json /path/to/opencode.json \
  --plist /path/to/gateway.plist --before-roster /path/to/prior-scoped-models.json \
  --evidence /private/path/to/preview.json
```

The spec uses `allowed`, `tiers`, `classifier_row`, `default`, and optional
`replace_static`. Optionally add `--launcher /private/path/to/launcher` to every
invocation. The launcher must be an owner-only regular file; migration records
its fingerprint, not its contents, and never interprets or runs it. If the job
runs a wrapper, confirm separately that the running process uses the supplied
settings and profile. The service's config and explicit port must still pass
the plist checks below.

- **Preview:** Validates the proposed routing and profile against the supplied
  baseline, using the original roster plus `auto` and `work` as projected grants.
  Creates a mode-0600 evidence record with only version and fingerprints of
  artifact paths and bytes. It does not write configs or backups. A dry run
  without audit flags does not produce evidence and cannot authorize apply.
- **Apply:** Repeat the same command with `--apply`. It refuses changes to the
  reviewed inputs or result and creates exclusive mode-0600 `.bak` files. These
  contain the original bytes, including any existing secrets; do not publish
  them. Pause other config writers during apply and rollback. Restart the job
  separately and capture a fresh scoped `/v1/models` response with the same key.
- **Verify:** Repeat with `--verify --roster /path/to/scoped-models.json`. It
  checks the applied files against the preview, the retained model selection and
  profile restrictions, the two aliases' shared dynamic policy, and the exact
  set of concrete scoped grants. Existing gateway accounting settings are left
  in place. Verify does not change files or grants.
- **Rollback:** Repeat with `--rollback` (no `--roster`). It checks the same
  preview and backups, refuses if any applied file has drifted, and restores
  original bytes. Restart separately. Keep the evidence and private backups until
  recovery is confirmed; remove them deliberately before a new migration. This
  does not undo external changes to scoped grants or the running job. If a
  process is interrupted partway through a multi-file write and rollback refuses
  the resulting mixed state, recover manually from the private backups.

Offline checks do not prove live session or accounting behavior. On an authorized
local or test installation, resume the same OpenCode session after the restart
and confirm the prior conversation and selection are intact. Use equivalent
requests to `auto` and `work`, then compare the gateway's observed route and
scoped accounting records: both aliases should follow the shared policy and the
requests should be attributed to the intended account. Keep only the necessary
non-secret observations, not prompts, raw logs, or credentials. After rollback,
check the resumed session, original route, and original scoped roster again. If
the running client, gateway, or accounting records are unavailable, report those
checks as unverified rather than inferring them from the preview or roster.

## Audit existing artifacts

Run the standalone offline audit from the repository root with Python and PyYAML available.
Supply the launchd job plist, the active OpenCode JSON config, the LiteLLM YAML
settings referenced by the job, and a saved `/v1/models` JSON response for the
OpenCode **scoped** key (not a master-key roster).

```sh
python3 -B gateway/audit_auto.py \
  --plist /path/to/gateway.plist \
  --client /path/to/opencode.json \
  --settings /path/to/litellm.yaml \
  --roster /path/to/scoped-models.json \
  --before-client /path/to/prior-opencode.json \
  --before-roster /path/to/prior-scoped-models.json
```

The audit compares the plist's `--config`/`-c` argument with the supplied
settings and checks `OPENCODE_CONFIG` if the job sets it. Use the same path
spelling as in the plist; paths are compared without following plist references
or resolving symlink aliases. A relative job reference requires an absolute
`WorkingDirectory`. The job must pass `--port`/`-p` explicitly and the port must
match the active profile's loopback endpoint. The audit reads `ProgramArguments`;
it does not interpret wrapper scripts. The client must reference the scoped key
by environment variable.

Both `auto` and `work` must appear in the active profile and the scoped roster.
LiteLLM must have one unblocked dynamic `auto` route and a `work` model-group
alias pointing to it. The audit rejects duplicate deployments, invalid routing
settings, access groups and fallback policies. The model selection need not be `local-gateway/auto`:
a selected gateway model must be defined in the client and visible in the
roster. Choices from other providers are not validated against that roster.

Configured recovery ownership is checked offline as well. A `stack.<account>.<alias>`
deployment ID must match its row's model name, must not be assigned to `auto` or
`work`, and cannot repeat an alias. A configured credential reference (or
ChatGPT OAuth) must belong to one account across bound rows. Other deployment IDs
remain allowed as unmapped. Diagnostics never include account IDs, credential
values, paths, or callback names.

When any row has a recovery binding, `litellm_settings.callbacks` must contain
`account_recovery.guard` exactly once:

- A missing guard (no recovery callback configured) fails.
- More than one guard fails as a duplicate.
- Another callback name is treated as a custom callback. The audit fails closed
  without whitelisting, importing, or executing callback modules or launcher
  wrappers. Its diagnostic asks for manual confirmation instead.

Before accepting a configuration whose recovery callback has a different name,
check the running service's loaded callback manually. Compare its implementation
with the repository's `account_recovery.guard` and confirm it constructs the same
`Guard(Accounts(runtime))` against the intended private runtime directory.
Confirm the callback is registered once, is on the service's Python import path,
and preserves the same provider-auth blocking and local state behavior. Record
the reviewed implementation's fingerprint and how the running service was
observed loading it in private operator notes; do not put credentials, raw logs,
personal paths, or wrapper names into shared notes or the repository. The
offline audit cannot establish these facts and continues to exit `1` while the
callback is not the expected guard. Registering a new alias or trusted callback
name is not a substitute for the manual evidence.

The `--before-*` inputs are optional. Use them to check retention of an explicit
model choice, existing OpenCode provider and permission settings, and the exact
set of concrete scoped model grants. Compare rosters captured with the same
scope; adding `auto` or `work` is allowed. Without a baseline, the audit cannot
establish what changed. If a migration deliberately changed the selected model,
the audit reports that change rather than treating it as preserved.

Exit status is `0` for a pass, `1` for unreadable artifacts or drift, and `2` for
invalid usage. Diagnostics omit paths, model IDs, credentials, and input values.
The audit reads only the supplied files. It does not discover installations,
query launchd or the gateway, validate the roster's provenance, or probe live
routing and inference. It never rewrites configs or grants.

Run the disposable regression tests with:

```sh
python3 -B -m unittest discover -s gateway -p test_migrate_auto.py
python3 -B -m unittest discover -s gateway -p test_audit_auto.py
```
