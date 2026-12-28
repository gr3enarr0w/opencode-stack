# Isolated GSD Core installation

`gateway/gsd_install.py` provisions the pinned `@opengsd/gsd-core` release into an
owner-only directory without running npm or its lifecycle scripts. It downloads or
reads the exact npm tarball, verifies the sha512 SRI pin, extracts only the
`package/` payload, and records file digests beside the target. It never edits the
OpenCode client, gateway configuration, providers, credentials, or skills.

The macOS stack installer exposes this integration only when explicitly requested.
Normal preview, apply, and rollback runs without `--gsd-core` remain unchanged and
do not inspect, install, or remove GSD Core payloads.

## Installer opt-in

The managed target is `~/.config/rex/gsd-core`, with ownership state in
`~/.config/rex/.gsd-core.gsd-core.json` and the previous verified generation in
`~/.config/rex/.gsd-core.gsd-core.previous`.

Preview is read-only and reports the current GSD Core status, whether repair is
needed, and the planned step:

```sh
python3 -B gateway/provision_mac.py --profile "$HOME/.config/rex/providers.json" --gsd-core
```

Apply installs the pinned, verified payload after runtime preparation:

```sh
python3 -B gateway/provision_mac.py --profile "$HOME/.config/rex/providers.json" --apply --gsd-core
```

Repeat apply verifies the existing payload and skips downloading when it is already
current. If the source gateway does not contain `gsd_install.py`, opt-in preview or
apply reports a conflict; normal OpenCode provisioning and use are unaffected.

Roll back the managed payload with the same opt-in flag:

```sh
python3 -B gateway/provision_mac.py --rollback --gsd-core
python3 -B gateway/provision_mac.py --rollback --gsd-core --apply
```

Rollback preview reports `uninstall` only for a verified managed payload. Drifted,
unsafe, unmanaged, or malformed state blocks rollback for manual inspection. Leaving
out `--gsd-core` preserves any existing GSD Core payload.

## Standalone usage

The helper also works directly against an explicit isolated target, which is useful
for a disposable project or checkout:

```sh
python3 -B gateway/gsd_install.py check --target "$PWD/.opencode/gsd-core"
python3 -B gateway/gsd_install.py install --target "$PWD/.opencode/gsd-core"
python3 -B gateway/gsd_install.py rollback --target "$PWD/.opencode/gsd-core"
python3 -B gateway/gsd_install.py uninstall --target "$PWD/.opencode/gsd-core"
```

`install` accepts `--tarball` for an already downloaded archive, but still verifies
it against the pinned SRI digest. The target must be absolute and its parent must
already exist as a private directory. Installed files are mode `0600`, directories
are `0700`, and no archive links, traversal, duplicate paths, or unsigned payloads
are accepted.

## Repair and failure states

`check` is read-only and reports one of:

- `current`: the exact pinned version, integrity pin, and recorded files match.
- `absent`: no managed payload exists; explicit install is available.
- `missing`: ownership state exists but the payload is gone; install repairs it.
- `drift`: a recorded file was edited, added, or removed; install replaces the
  payload with the pinned verified copy and retains the pre-repair tree as the
  previous generation. Because that snapshot is not tied to a verified tarball,
  restoring it with `rollback` reports `incompatible` rather than `current`.
- `incompatible`: another installed GSD Core version or integrity differs from the
  pin; install adopts and repairs it, retaining the prior generation for `rollback`.
- `unmanaged`: a recognizable unmanaged GSD Core package at the matching version can
  be adopted by install; any other directory, or `unsafe` or `invalid_state`, is
  refused to preserve unowned or unsafe data. Inspect and fix ownership manually.

`install` on a repairable state prints the resulting status and report. Exit 0 means
`ok`; exit 1 means the action could not be completed safely. `rollback` restores the
retained previous verified generation, while `uninstall` removes only verified
managed payload, backup, and state. Both refuse drifted or unowned content instead
of deleting user data. Existing project files, third-party skills, OpenCode client
configuration, provider choices, credentials, and unrelated home files are
preserved.
