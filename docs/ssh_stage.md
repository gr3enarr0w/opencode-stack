# SSH staging adapter

[ssh_stage.py](../gateway/ssh_stage.py) is a narrow adapter for previewing and
staging an explicitly approved file set on the remote host declared by an
[install plan](install_plan.md). It consumes the read-only plan interface in
[install_plan.py](../gateway/install_plan.py) and never activates, restarts or
replaces a running release.

This module is not wired into `setup_mac.py` or the service lifecycle commands
yet. It is a staging adapter only: an operator still reviews the preview, runs
apply with the returned `preview_digest`, and separately performs any later
activation or service change. Automatic coverage lives in
[test_ssh_stage.py](../gateway/test_ssh_stage.py) and uses local temporary
fixtures plus a simulated SSH transport. No live SSH host or remote service is
verified by those tests.

## Command

Preview first:

```sh
python3 -B gateway/ssh_stage.py \
  --plan plan.json --home "$HOME" \
  --destination deploy@forge.internal \
  --source "$PWD" \
  --remote-root /srv/opencode/ssh-stage \
  --file gateway/service_lifecycle.py \
  --file scripts/run-service.sh
```

Then apply the approved preview:

```sh
python3 -B gateway/ssh_stage.py \
  --plan plan.json --home "$HOME" \
  --destination deploy@forge.internal \
  --source "$PWD" \
  --remote-root /srv/opencode/ssh-stage \
  --file gateway/service_lifecycle.py \
  --file scripts/run-service.sh \
  --apply --preview-digest REPORT_PREVIEW_DIGEST
```

`--plan` (or `--input`) accepts a plan JSON file, and `--plan -` reads one plan
from standard input. `--home` is the same isolated home inspected by the plan
preview. `--destination` is required for plans that declare a remote host and
must name the plan's remote host address, optionally with a user (`user@host`
or `host`). `--source` must be an absolute local directory without parent
traversal. `--remote-root` must be an absolute, non-root path without parent
traversal or `.`/`..` segments. `--file` is required for remote plans and must
be repeated for every approved source-relative file.

`--port` selects an optional SSH port and `--known-hosts` selects an optional
absolute `known_hosts` file for strict host-key checks. Malformed or unsafe
plan input, home, destination, port, known-hosts path or remote root exits `2`
without printing a report. A ready preview, local-only preview/apply, staged
apply or already-staged apply exits `0`. A blocked report exits `1` and is
printed as sorted JSON. Conflict messages and reports never echo source file
contents or credential values.

## Identity and SSH boundary

The adapter authenticates with the explicit destination and the user's existing
SSH agent. It invokes `ssh` with fixed safe options: `BatchMode=yes`,
`PasswordAuthentication=no`, `KbdInteractiveAuthentication=no`,
`PreferredAuthentications=publickey`, `IdentitiesOnly=no`,
`StrictHostKeyChecking=yes`, `UpdateHostKeys=no`, `ForwardAgent=no`,
`ForwardX11=no`, `PermitLocalCommand=no`, `ClearAllForwardings=yes`,
`RequestTTY=no`, connection liveness timeouts and no local command execution.
The destination is validated before use and cannot contain options or
whitespace. Unknown or changed host identity, denied authentication and remote
permission failures stop before any write. Remote work runs a fixed Python
standard-library helper under `python3 -I -B`; it does not read shell profiles,
install dependencies or read credential stores.

Plans with no remote host, including local-only installations, return
`status: "local-only"` without resolving a destination, reading an approved
payload or invoking SSH. Remote hosts are still declared-only in the base
install plan; this adapter performs the explicit read-only remote inspection
that the base preview deliberately omits.

## Preview and apply

Preview calls only the read-only `inspect` operation. It reports the plan
digests, normalized profile, target host id/address/destination/remote root,
remote identity and capability summary, the payload revision and per-file
SHA-256/mode/size, current remote release state, conflicts and warnings, and
the exact planned `upload`/`skip`/`commit` actions. It never creates the remote
root. The report is deterministic for unchanged local files, plan, home and
remote state.

Apply requires the `preview_digest` from a current preview. Apply recomputes the
preview before writing anything; a changed plan, home, payload or remote state
changes the digest and blocks with `preview_mismatch`. For a blocked preview,
apply returns the blocked report without writing. During apply the adapter:

1. Calls `prepare` to create a private `0o700` root layout when absent.
2. Uploads only files listed in the approved payload that are not already
   present and verified in the incoming stage.
3. Verifies the streamed byte count and SHA-256 on the remote host before the
   file becomes visible under its final name.
4. Calls `commit`, which re-verifies the complete tree and manifest, removes
   only owned temporary files, and atomically renames the revision from
   `.incoming/<revision>` into `releases/<revision>`.

The revision is derived from the canonical approved file metadata (path, mode,
size and SHA-256). File modes are normalized to `0o600` for non-executable
files and `0o700` for executable files. The remote layout is:

```text
<remote-root>/
  releases/<revision>/
    .ssh-stage-manifest.json
    <approved relative paths>
  .incoming/<revision>/          # retained after an interrupted upload
  current                        # never created or changed by this adapter
```

An existing matching release at the revision is reported as `already-staged`
and apply returns without writing. An interrupted incoming revision is
resumable: matching files are skipped, missing files are uploaded, and any
mode, size, checksum, symlink or unexpected-entry drift blocks further work
rather than being overwritten. Existing releases, a `current` file or symlink,
and unrelated files in the root are never deleted or changed. No service is
activated or restarted.

## Approved payload and exclusions

The payload is an explicit allowlist of `--file` paths. The adapter refuses to
preview or stage local configuration, credential, session and repository state,
including path segments `.config`, `.local`, `.opencode`, `.ssh`, `.gnupg`,
`.aws`, `.docker`, `.kube`, `.npm`, `.git`, `.hg`, `.svn`, `keychains`,
`launchagents`, `sessions`, `session`, `credentials`, `repositories` and
`repos`; basenames such as `.env`, `.env.*`, `.envrc`, `.netrc`, `.npmrc`,
`.pypirc`, `.git-credentials`, `.htpasswd`, `known_hosts`, `authorized_keys`,
`id_*`, `credentials.json`, cookie, session and keychain database files;
credential suffixes `.pem`, `.key`, `.p12`, `.pfx`, `.keychain` and
`.keychain-db`; temporary `.tmp-*` names; and the staging manifest itself.
Paths must be canonical relative paths
without absolute roots, backslashes, control characters, empty/dot/parent
components, duplicates or file/directory conflicts. Missing files, symlinks,
hardlinks and files with group/other write bits are rejected before SSH is
used.

Payloads are bounded to 128 files, 10,000,000 bytes per file and 64,000,000
bytes total. Remote staging requires Python 3 on `darwin` or `linux`, an owned
safe absolute root (or a safe owned writable parent to create it), and enough
free space for the payload plus a 4 MiB margin. Remote failures are reported as
bounded conflict codes such as `ssh_denied`, `host_key_unverified`,
`ssh_unreachable`, `checksum_mismatch`, `incoming_drift` or `release_drift`.

## Verification status

The automatic regressions cover local-only plans avoiding SSH, deterministic
read-only preview, destination binding, strict SSH option construction and
error mapping including multi-line changed host-key warnings and denied access,
exclusions and unsafe source rejection, spaces in source, remote and file
paths, preview-digest enforcement, staged checksum/manifest verification,
resumed uploads, idempotent repeat runs, remote/incoming drift blocking,
preflight space/privilege/platform checks, unwritable remote parents, malformed
remote responses and CLI exit behavior using a simulated SSH transport. They
do not establish live SSH host-key or agent behavior, a real remote filesystem,
service activation or full installation readiness. See
[verification](reference/verification.md) for the repository's evidence
conventions; live-service checks remain a separate, explicit step.
