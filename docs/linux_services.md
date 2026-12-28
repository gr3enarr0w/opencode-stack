# Linux service adapter

[linux_services.py](../gateway/linux_services.py) is a narrow Linux counterpart
to the managed macOS launchd lifecycle. It consumes the placement plan
interface from [install_plan.py](../gateway/install_plan.py) and manages only
systemd user units that it stages and records itself. It does not modify the
macOS [service_lifecycle.py](../gateway/service_lifecycle.py) path or inherit
launchd registrations.

The adapter is intentionally not a general installer. It validates ownership,
dependencies, ports, permissions and credential references, reuses explicitly
adopted unmanaged services without taking them over, and preserves unrelated
units, data directories and user files. Live deployment, secret injection and
real two-host activation are not wired yet; see [Limitations](#limitations).

## Operations

All operations are available as Python functions and as CLI actions:

```sh
python3 -B gateway/linux_services.py inventory --plan plan.json --home "$HOME"
python3 -B gateway/linux_services.py stage --plan plan.json --home "$HOME" --destination /absolute/stage
python3 -B gateway/linux_services.py activate --plan plan.json --home "$HOME" --stage /absolute/stage --apply
python3 -B gateway/linux_services.py status --plan plan.json --home "$HOME"
python3 -B gateway/linux_services.py rollback --plan plan.json --home "$HOME" --apply
python3 -B gateway/linux_services.py recover --plan plan.json --home "$HOME" --apply
python3 -B gateway/linux_services.py restart --plan plan.json --home "$HOME" --apply
python3 -B gateway/linux_services.py uninstall --plan plan.json --home "$HOME" --apply
```

Without `--apply`, lifecycle actions are previews and make no service-manager
or file changes. `inventory` and `status` are read-only. A ready or applied
report exits `0`; a blocked report exits `1` without echoing credential values
or the absolute local home path. Invalid input, an unsafe path or a failed
service-manager transition exits `1` with a short error. The CLI requires Linux
and an unprivileged account for live actions; fixture tests inject an in-memory
manager instead.

The Python functions are `inventory`, `stage`, `activate`, `status`,
`rollback`, `recover`, `restart` and `uninstall`. They return deterministic
JSON-serializable reports and accept an injectable `manager`, `port_probe` and
`credential_check`. `restart` is a Linux process-recovery extension; the
lifecycle actions otherwise follow the macOS contract: preview by default,
explicit apply, drift checks, retained backup, recoverable interrupted
registrations and idempotent repeated uninstall.

## Owned units and ordering

Only local components with `ownership: managed` in the plan become owned units:

| Component | Unit | Service command |
| --- | --- | --- |
| `storage` | `opencode-stack-storage.service` | `run-service.sh postgres` |
| `litellm` | `opencode-stack-litellm.service` | `run-service.sh litellm` |
| `classification` | `opencode-stack-classification.service` | `run-service.sh laya` |

`litellm` depends on `storage`. Activation enables and starts `storage`, then
`litellm`, then `classification`. Deactivation and uninstall stop and disable
in reverse order. Unit files are private (`0600`) and rendered from the existing
gateway launcher with `UMask=0077` and no embedded secret values.

A local component with `ownership: unmanaged` and `adopt: true` is reported as
`external_reused`: its unit and data are never created, changed, started or
removed. A managed component that depends on it records the dependency without
a managed systemd `Requires=`. Remote services are reported as
`declared_remote_skipped`. `client`, `secrets` and `accounting` are reported as
`configuration_only`; they are not turned into units by this adapter.

The adapter writes only:

- `<home>/.config/systemd/user/opencode-stack-*.service` for planned owned units
- `<home>/.config/systemd/user/.opencode-stack-managed-units/` (private manifest and journal)

Unrelated unit files, databases, models and user settings are left untouched.
Existing data directories and their contents remain in place across rollback
and uninstall. Uninstall removes only verified owned unit files that still
match the recorded manifest and retains the managed backup; a second uninstall
is a read-only no-op reporting that the units are already uninstalled.

## Validation

Inventory, staging and lifecycle actions share `install_plan.preview` plus
Linux-specific checks:

- Ownership: unmanaged components require explicit adoption; an existing unit
  file or active manager unit at a reserved unit name is blocked unless it is
  proven owned by this adapter's recorded manifest. Drifted or missing owned
  files are reported as drift and never overwritten or removed.
- Dependencies: managed dependency edges must resolve to a managed local unit
  or an explicitly adopted external service; ordering is topological.
- Ports: listener endpoints declared for managed local services must not share
  a host and port. An optional `port_probe` can reject an occupied port before
  activation, except for ports already owned by active managed units.
- Permissions: the home and systemd user path must be safe and owned by the
  current user; existing managed service data paths must be private `0700`
  directories without symlink traversal. Missing planned data directories are
  accepted but not created; existing contents are preserved. Staged and
  installed files are verified by mode, digest and link count.
- Credential references: every reference is checked by presence only through an
  injected `credential_check`, or by environment presence for `env:` references
  by default. Missing references block inventory, staging, activation and
  restart; rollback, recovery, status and uninstall still verify unit ownership
  and can clean up without resolving secrets. No credential value is read into
  a report, unit file or error. Keychain references need an explicit Linux
  provider; the default carries an unwired-backend warning.

## Isolated fixture and verification

[test_linux_services.py](../gateway/test_linux_services.py) uses disposable
temporary homes and an in-memory `FakeManager`. It exercises inventory, staging,
activation order, status, rollback, rollback preview, process failure and
restore, restart after a failed unit, interrupted registration recovery, missing
secrets, plan port collisions, occupied-port probes, unmanaged external reuse,
foreign-unit refusal, private data-path validation, preservation of unrelated
units, databases, models, user settings and notes, repeated uninstall, and the
isolated CLI fixture flows including preview/apply options. It never touches a
real systemd user manager, network port, credential store or launchd. The paths
are registered in [tooling_changes.py](../gateway/tooling_changes.py) so Linux
adapter changes select the CLI regression suite; no live Linux or two-host
evidence is claimed by fixture tests.

Run the focused tests from the repository root:

```sh
python3 -B -m unittest discover -s gateway -p 'test_linux_services.py' -v
python3 -B -m unittest gateway.test_tooling_changes gateway.test_docs_links -v
```

See the [verification matrix](reference/verification.md) and the
[installation lifecycle guide](how-to/installation-lifecycle.md) for reporting
fixture and live evidence separately.

## Limitations

- Real systemd user manager wiring is present as a thin `Systemctl` wrapper and
  is not exercised by automatic tests. There is no live Linux acceptance run
  yet, and no two-host split deployment was performed or verified.
- Secret resolution and injection into the systemd user environment are not
  wired. The adapter only validates reference availability; keychain references
  require a provider supplied by the caller.
- PostgreSQL initialization, model downloads, client configuration migration,
  package installation and network/TLS checks are out of scope. Missing data
  paths are validated but not created, and existing data contents are never
  modified.
- Unit contents use the existing repository `run-service.sh` entrypoints and
  assume the selected gateway checkout path; this is staging input, not proof
  of a running installation.
- Remote hosts, firewalls, a real service-manager restart policy and an actual
  port owner remain unverified until an isolated Linux live check is run.
