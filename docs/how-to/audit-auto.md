# Audit an Auto migration

Run the offline audit from the repository root with Python and PyYAML available.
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
Each must have one unblocked dynamic LiteLLM route. The audit distinguishes
static and mixed routes and compares routing parameters, access groups and
ordered fallback policies. The model selection need not be `local-gateway/auto`:
a selected gateway model must be defined in the client and visible in the
roster. Choices from other providers are not validated against that roster.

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
python3 -B -m unittest discover -s gateway -p test_audit_auto.py
```
