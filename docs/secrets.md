# Credential boundaries for OpenCode tools

This note records the credential-boundary inventory, native controls, the
routing plugin’s shell guard, the opt-in safe execution wrapper, and the
fixture checks for issue #438. The fixture checks use disposable profiles.

The diagnostics and opt-in wrapper live in
[gateway/credential_guard.py](../gateway/credential_guard.py). The inventory and scan commands do
not read credential values or mutate configuration; their reports identify
source/scope, configuration gaps, required environment names and canary matches
by label only. The separate `safe-run` command described below uses a temporary
protected configuration and a minimal child environment when explicitly asked.

## Existing native controls

The tracked [OpenCode profile](../gateway/opencode/opencode.json) already gives
`free-repo-reader` explicit `read` deny rules for `.env`, `.env.*`, `*/.env`,
`*/.env.*`, `*.pem`, `*.key`, `*id_rsa*` and `*id_ed25519*`, while allowing
only read, glob and grep in that agent's permission list. This is the #423
credential-read control in the tracked profile.

Running the inventory against that profile also shows the limits:

- `orchestrator`, `general` and `explore` have no agent-declared credential
  read deny rules.
- The global permission list contains only a compression allowance, so a
  deployed agent relies on its own rules or on unverified native defaults.
- Provider policy separately restricts `provider.use` to the configured
  provider; that is not a filesystem read rule.
- Tool permissions gate actions independently. A `read` deny rule does not
  remove shell execution, delegation, search, edits, plugins or process
  environment access. Restricting one action does not silently restrict the
  others.

The diagnostic reports a recommended set of explicit credential read deny
rules when it finds a gap, but never applies them. Any change to a deployed
profile still needs an explicit operator edit and verification on that profile.

## Inventory precedence and scope

`gateway/credential_guard.py inventory` reports candidate configuration sources in
discovery order:

1. an explicit `OPENCODE_CONFIG` path;
2. project `.opencode/opencode.json` and `.opencode/opencode.jsonc`;
3. project-root `opencode.json` and `opencode.jsonc`;
4. global `$XDG_CONFIG_HOME/opencode/opencode.json` and `.jsonc`, falling back
   to `$HOME/.config/opencode`.

Discovery order is not a claim about native merge precedence. Native merge
order, wildcard matching details and built-in default permissions are not
evaluated by the static diagnostic and remain unverified by it. Agent rules
are evaluated alone as an early-warning coverage check, not as a simulation of
native global-plus-agent merging.

The diagnostic opens only bounded regular files without following symlinks.
It rejects JSONC and duplicate JSON keys as unsupported rather than guessing.
For each loaded source it reports:

- provider environment references and provider `env` lists;
- `{env:VAR}` references used in configuration values;
- `{file:PATH}` credential references without reading the target;
- instruction and local plugin paths from configuration;
- credential-like fields with embedded literal values, by field path only;
- per-scope read-rule probes and uncovered credential-file probes.

Dotenv auto-loading, if any exists in a particular client version, is neither
assumed nor inferred from configuration. External paths are listed as
references only; the inventory does not open them. That includes the target of
a `{file:...}` reference and any `.env` file in a project or parent directory.

Useful commands:

```sh
python3 -B gateway/credential_guard.py inventory --config gateway/opencode/opencode.json
python3 -B gateway/credential_guard.py inventory --project .
```

Inventory always prints JSON and exits `0` when it can read/parse the requested
source, even when it reports gaps. Unsupported or unreadable candidates are
reported in the JSON; invalid command input exits `2`.

## Environment inheritance

The launching process environment is inherited by OpenCode. A provider's
`env` array names variables that provider resolution uses; it is not an
allowlist or a filter for the rest of the child environment. The static
inventory therefore reports the required environment names but no configured
filtering.

The CLI fixture verifies inheritance from the isolated launch environment into
the OpenCode plugin process and a process spawned by that plugin. In the read
boundary scenario, the required `OPENCODE_GATEWAY_KEY` and a non-credential
fixture marker reach both. With bare native execution and the routing plugin
absent, a permitted shell also inherits an unrelated credential-like fixture
variable. The fixture reports variable names, read outcomes and canary labels.

The tracked stack profile loads `local-routing`. The plugin registers OpenCode’s
[`ctx.shell.hook("create.before")`](https://opencode.ai/docs/build/plugins/server#shell)
at the start of setup. On installed CLI 2.7.0 the hook removes inherited
credential-like environment entries, including the gateway and orchestrator keys
and database connection settings, before the first observed native shell tool
launch. Provider authentication still uses the server’s environment. Ordinary
runtime variables and shell-specific overrides continue to reach the shell.
The hook checks credential names and removes only values that match the server
environment. It records no credential values.

The guard applies once the plugin has registered in the server that creates the
shell. Bare invocations and Desktop profiles that lack the plugin still use
native inheritance. The CLI fixture does not cover the Desktop frontend, PTY
terminals, shells created before plugin registration or arbitrary child processes
spawned directly by trusted extensions. Shell permission still governs tool use,
and an allowed shell can read accessible files and obtain credentials from other
sources. Use the protected launcher for the separate OS-enforced boundary.

Operator guidance:

- launch OpenCode from a minimal dedicated wrapper that contains only the
  scoped gateway credential, its endpoint and necessary local runtime settings;
- keep unrelated cloud, database, source-control and provider credentials out
  of that wrapper, rather than relying on read deny rules;
- do not expose a broad personal environment to delegated workers or shell
  tools;
- when stronger isolation is required, use a separate OS user, container or
  sandbox with its own credential injection boundary.

## Opt-in safe execution path

`gateway/credential_guard.py safe-run` is an explicit wrapper for local invocations that
need credentials without inheriting the whole launching environment. It is
opt-in: ordinary OpenCode commands are unchanged and no live profile is edited.

```sh
python3 -B gateway/credential_guard.py safe-run \
  --config /path/to/opencode.json \
  --required-env OPENCODE_GATEWAY_KEY \
  --allow-env XDG_DATA_HOME --allow-env XDG_STATE_HOME \
  --allow-env XDG_CACHE_HOME --allow-env OPENCODE_DISABLE_MODELS_FETCH \
  --protect-credentials \
  -- opencode run --standalone --agent orchestrator "..."
```

The wrapper:

- passes only a small baseline runtime environment (`PATH`, `HOME`, `TMPDIR`,
  `LANG`, `TERM`, timezone/user names) plus names explicitly listed with
  `--required-env` and `--allow-env`; unrelated credential-like and application
  variables from the parent process are dropped;
- fails closed with exit status `2` when a required variable is missing or
  empty, or when the requested configuration cannot be parsed or protected;
- with `--protect-credentials`, reads the source configuration without
  modifying it, writes a private temporary copy with explicit credential-file
  read deny rules and `shell` denial appended globally and at the end of every
  agent's permission list after any existing allows, and launches the command
  with `OPENCODE_CONFIG` pointing at that copy. It removes inherited
  `OPENCODE_CONFIG_CONTENT`, `OPENCODE_CONFIG_DIR`,
  `OPENCODE_DISABLE_PROJECT_CONFIG` and `OPENCODE_DISABLE_DEFAULT_PLUGINS`
  overrides, then forces `OPENCODE_DISABLE_PROJECT_CONFIG=true` and
  `OPENCODE_DISABLE_DEFAULT_PLUGINS=true` and uses an isolated
  `XDG_CONFIG_HOME`. The appended read denies cover the same `.env`, key and SSH
  patterns as the recommended rules, so a source profile that lacks those rules
  still denies credential-file reads in the protected copy. This denies
  credential reads, uncontained shell and implicit default/project plugin hooks
  instead of relying on source rules alone. It does not remove plugins
  explicitly configured in the source profile;
- gives the child private `XDG_DATA_HOME`, `XDG_STATE_HOME` and `XDG_CACHE_HOME`
  directories inside the temporary runtime root when those names are not
  explicitly passed through `--required-env` or `--allow-env`, so logs, session
  exports and indexes do not default to the user's ordinary state. An explicitly
  allowed path is respected as supplied;
- makes relative global instruction and local plugin paths absolute against the
  source configuration directory before writing the temporary copy, and removes
  the temporary copy and default state directories after the child exits;
- leaves the child's stdout and stderr inherited by default, so existing
  interactive command execution is neither buffered nor redirected, and
  propagates the child's exit status. This also keeps non-credential required
  values such as `SAFE_REQUIRED` visible;
- with explicit opt-in `--redact-output` (intended for bounded noninteractive
  helpers), captures the child's stdout and stderr, replaces the values of
  required credentials and allowed credential-like variables with `[redacted]`,
  writes the filtered streams, and propagates the child's exit status. The
  wrapper seeds the redaction values only from authorized credential-like
  names in the minimal child environment, never from non-credential values or
  unrelated parent variables. Capturing buffers output until the child exits
  and does not preserve relative stdout/stderr timing.

Without `--protect-credentials`, the command still uses the minimal environment
but does not create a protected configuration or deny shell. Use the flag when
any credential is present in the child environment. Add `--redact-output` only
for bounded noninteractive helpers where credential output filtering is needed.

Limitations of this local wrapper:

- it is not an OS sandbox or container; it removes unrelated environment
  variables and denies the shell tool, but the required credential remains in
  the OpenCode process environment where allowed plugins or provider code can
  read it. Explicitly configured plugin hooks still execute in that process,
  can spawn child processes that inherit the required credential, and can write
  or export it despite the shell permission denial. Use OS/container isolation
  or omit untrusted plugins when that boundary matters;
- its default `XDG_DATA_HOME`, `XDG_STATE_HOME` and `XDG_CACHE_HOME` isolation
  is removed after the child exits and is not a sandbox. Explicitly allowed XDG
  paths, `HOME` and files written directly by trusted plugins or child processes
  are not contained; pass dedicated directories or use a separate account,
  container or sandbox when state must not persist or reach the user's home.
  Default redirection also does not prove where every client version stores
  logs or exports;
- opt-in `--redact-output` filtering targets exact authorized credential values
  in stdout and stderr. It does not redact non-credential required values,
  transformed encodings, partial fragments, data written directly to files,
  logs, sockets or other descriptors, nor does it prevent a process from using
  its authorized credential. Capturing output also buffers it until the child
  exits and does not preserve relative stdout/stderr timing, which is why it is
  opt-in rather than the default for interactive clients. Use the canary
  scanner and OS/container isolation for stronger boundaries;
- JSONC, unreadable/symlink configurations and non-list permission declarations
  are rejected rather than parsed or repaired;
- only global instructions and local plugin package paths are rewritten for the
  temporary location; other relative references or provider-specific files may
  need absolute paths, and project/global configuration sources are
  intentionally not merged into the protected launch;
- it does not change an existing interactive session, daemon or service, and
  signal/terminal edge cases are left to the wrapped command.

## Canary tracing and fixture coverage

The real CLI regression is
[gateway/opencode/test_secrets_integration.py](../gateway/opencode/test_secrets_integration.py).
It uses a disposable home, project, XDG config/data/state/cache directories, a
temporary LiteLLM loopback proxy and a scripted local streaming provider. It
selects the installed OpenCode binary from `OPENCODE_TEST_BINARY` and seeds
unique fake canaries into permitted and denied fixtures. No hosted provider or
personal state is used.

The parent/child scenario gives the parent and child agents explicit deny-all
permission lists followed by only the required read/subagent allowances and
the credential read deny rules. It asserts that:

- the parent can read the permitted fixture;
- the parent is denied reading `.env` and a nested `.env.local`, receiving
  native `permission.rejected` output without credential contents;
- the parent delegates to a child whose only allowed tool is `read`;
- the child can read the permitted fixture and is denied both credential files
  in the same way;
- the child's permitted result reaches the parent's background result, while
  neither denied credential value is present.

The fixture then traces the seeded canary values across:

- provider request JSON (model context, tool results and delegated child
  output);
- CLI stdout and stderr;
- a read-only probe plugin's session context and tool hooks;
- OpenCode data/log locations, state exports/indexes, cache, home, config,
  project exports and the fixture plugin directory;
- the plugin process environment and a child environment spawned by the plugin,
  recording canary labels (never values) for both the plugin process and its
  spawned child.

Only labels and counts are reported. The fixture does not include the seeded
source fixture files themselves in the state scan. It asserts that denied
canaries are absent from every traced non-environment surface, that no canary
value appears in a report, and that the process environment contains the
required gateway key plus only the intentionally seeded labels.

The bare native shell scenario records an inherited credential-like environment
variable and a byte count for the same `.env` file the `read` tool denied.
The same scenario with `local-routing` verifies that the first permitted shell
gets the runtime marker while inherited gateway credentials, the extra token,
and the database URL are absent. The provider remains authenticated and shell
permission behaves as configured. The fixture reports names and counts only.

The safe-execution scenario then runs the same fixture through
`gateway/credential_guard.py safe-run --protect-credentials`. The source profile allows
both `read` and `shell` but deliberately omits the recommended credential read
deny rules, and the parent launch environment contains two unrelated credential
canaries plus the required gateway key. The fixture asserts that the required
key reaches the OpenCode process, both unrelated canaries are absent from the
plugin process and the child process spawned by the active hook, the permitted
fixture is still readable, both the denied `.env` and nested `.env.local`
return `permission.rejected` because the temporary protected configuration adds
the missing read denials, the shell tool is absent even though the source
profile allowed it, no canary appears outside the intentional parent-environment
surface in hook output, logs, state exports/indexes, cache, home,
configuration, project or plugin paths, and the source profile bytes are
unchanged. The source profile's shell allowance and missing read denials
existing before launch are checked separately so the denials are attributable
to the temporary protected configuration. The fixture passes dedicated XDG
data/state/cache paths through explicit allow options so those scanned surfaces
remain inspectable; the unit regression additionally checks that omitted XDG
paths receive private temporary directories that are removed after exit. The
hook and its spawned child still receive the required gateway key because hooks
are in-process host code; that remaining exposure is recorded rather than
treated as contained by OpenCode permissions.

The scanner is bounded and does not follow symlinks. Symlinks and other
non-regular entries encountered anywhere in a scanned tree are reported as a
problem, so a surface containing them is `unreadable` and listed under
`unverified_surfaces` rather than `clean_surfaces`; a symlink at the requested
root is also `unreadable`. A complete, truncated, missing or unreadable scan is
reported in JSON with its status and problem, and truncation is not treated as
proof that a surface is clean. Exclusions skip both files and excluded directory
roots; excluding a path intentionally removes it from the scan rather than
marking it unverified.

## Verification commands

The focused offline unit checks are:

```sh
python3 -B -m unittest discover -s gateway -p 'test_secrets.py'
```

The focused real-binary fixture, using the same pinned test interpreter and
OpenCode binary expected by the CLI suite, is:

```sh
OPENCODE_TEST_BINARY=/path/to/opencode \
  "${OPENCODE_STACK_TEST_PYTHON:-python3}" -B gateway/opencode/test_secrets_integration.py
```

The CLI wiring is also covered by the repository checks:

```sh
./test.sh --changed main
./test.sh --cli
```

The fixture prints only a short summary and no canary values. `./test.sh --cli`
runs it after the existing integration scenarios; a change to
`gateway/credential_guard.py`, `gateway/test_secrets.py` or the integration fixture is
selected by [gateway/tooling_changes.py](../gateway/tooling_changes.py) for
CLI regressions.

## Verified gaps and unverified surfaces

Observed or statically established gaps:

- the tracked profile only has the explicit #423 read-deny block on
  `free-repo-reader`; other agents and global scope lack explicit credential
  read deny rules. `safe-run --protect-credentials` appends the recommended read
  deny rules to the temporary copy for every launch, but the tracked source
  profile is unchanged and still needs an explicit operator edit for ordinary
  launches;
- read rules do not constrain shell execution, child processes, plugins,
  search tools, delegation or inherited environment variables;
- the routing plugin filters recognized inherited credential names at shell
  creation. `safe-run --protect-credentials` also supplies a minimal process
  environment, protected read and shell rules, and default temporary state,
  log, and cache directories for opted-in local launches;
- explicit configured plugins and their hooks are host code: they receive the
  authorized credential, can spawn children that inherit it, and are not bound
  by the shell permission denial. `safe-run --protect-credentials` disables
  implicit default/project plugins but leaves explicitly configured plugin
  entries in the temporary copy; the fixture records the authorized-key
  exposure on the hook-spawned child and verifies no unrelated canary or denied
  credential value reaches hook output or scanned export/index paths;
- the fixture shows that explicit per-agent rules are needed for both parent
  and delegated child; do not assume a child inherits a parent's rule.

Not established by the static inventory or this fixture:

- native configuration merge precedence, wildcard semantics beyond the tested
  file patterns, config reload behavior and built-in default permissions;
- dotenv auto-loading behavior in other launch modes or client versions;
- TUI/interactive terminal flows, browser or remote provider storage, OS
  process tables, external service logs, MCP connectors, Engram memory and
  arbitrary third-party plugins;
- scanning after symlinks, files beyond the bounded scanner limits, or
  credentials obtained through other tools and channels;
- enforcement in a real hosted deployment or under concurrent sessions.

For those surfaces, use the OS/process isolation and least-privilege wrapper
guidance above and verify separately on the deployed binary and services.
