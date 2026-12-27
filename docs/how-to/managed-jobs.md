# Provision managed LaunchAgent files

`gateway/managed_jobs.py` previews by default. It consumes the private sibling
manifest from a fresh `stage_launchagents.py --record-ownership` run. Review the
staged plists and their program paths before applying: the manifest checks
consistency, not provenance, and does not certify the programs they reference.

Use absolute paths. Replace `/absolute/path/to/gateway` with the repository's
`gateway` directory and choose a **new** staging path under an existing,
user-owned parent. From the repository root:

```sh
python3 gateway/stage_launchagents.py --gateway /absolute/path/to/gateway \
  --destination "$HOME/opencode-launchagents-stage" --record-ownership
python3 gateway/managed_jobs.py --stage "$HOME/opencode-launchagents-stage"
python3 gateway/managed_jobs.py --apply --stage "$HOME/opencode-launchagents-stage"
python3 gateway/managed_jobs.py --rollback
```

Pass `--home /absolute/path/to/disposable-home` to every management invocation to
exercise the flow without touching your actual home. That directory must
already exist. Preview does not create directories or write files. Apply can
create `Library` and `Library/LaunchAgents`; rollback leaves directories in
place. The CLI does not call `launchctl`, start or stop jobs, or manage runtime
files. It does not control what macOS or other software does with the files.

## Opt-in macOS job lifecycle

After provisioning and reviewing the plists, use `gateway/service_lifecycle.py`
from the owning account's logged-in macOS GUI session. Unlike the file-only CLI,
this command uses `/bin/launchctl` in that account's `gui/<uid>` domain. It uses
the account's real home, not `--home`; use the isolated fake-subprocess tests
for a dry exercise. Every action previews by default. Preview validates files
and queries launchd with `print`, but does not write or change registrations.

| Preview | Confirmed action |
| --- | --- |
| `python3 gateway/service_lifecycle.py activate` | Add `--apply` to bootstrap the managed batch. |
| `python3 gateway/service_lifecycle.py rollback` | Add `--apply` to boot out the batch, leaving provisioned plists. |
| `python3 gateway/service_lifecycle.py recover` | Add `--apply` to restore the registrations from before an interrupted runtime operation. |
| `python3 gateway/service_lifecycle.py uninstall` | Add `--apply` to boot out the batch and remove only its verified live plists. |

Only the retained `managed_jobs.py` batch is eligible. The lifecycle validates
its inode anchors, byte snapshots, modes, and live paths; it also checks runtime
presence against its journal and verifies the source path of loaded jobs. It
never adopts a pre-existing registration, even when launchd reports the same
label and source path. Unknown `launchctl print` results are errors, not proof
of absence. Jobs auto-loaded by macOS at login or changed by another tool can
therefore require manual inspection. Once a lifecycle journal exists, the file
CLI refuses its changing modes (`--apply` and `--rollback`); use
`service_lifecycle.py` for lifecycle-managed changes, including `uninstall`, so
launchd is checked before plist removal. Preview remains read-only. If the
journal is orphaned or damaged, inspect it and the retained files manually; do
not delete the journal to bypass the refusal.

On command failure the lifecycle attempts to restore the prior registrations.
If that fails or the operation is interrupted, preview `recover` and then run
`recover --apply`. If removal of the plists was interrupted after bootout,
preview and rerun `uninstall --apply` instead. The private lifecycle journal
beside the backup records the prior registration state and in-flight jobs.
An interrupted journal write can leave a private `.tmp` file beside it; recovery
uses only the journal, not the scratch file. Do not delete the journal to bypass drift. If a job or file cannot be verified, the GUI
session changed, or launchctl cannot report or restore a job, inspect the
registrations and retained files manually before retrying. A timeout may leave
launchd work in flight; reconcile any drift before issuing more commands.

Uninstall retains the backup and any lifecycle journal, along with settings,
credentials, grants, memory, other profiles, executables and shared dependencies.
For a new batch after confirmed uninstall, archive the `.opencode-stack-managed-jobs/`
backup and `.opencode-stack-service-lifecycle.json` journal (if present) together
before provisioning again. The managed baseline is absent; an older unrelated
setup is not backed up, removed, or reloaded by this tool. To return to it, undo
the new batch, then use the old setup's own installer or backup after verifying
its files and service ownership. `gateway/install_inventory.py` can help locate
possible leftovers, but does not establish ownership or authorize cleanup.

Registration rollback does not restore process IDs, live state, or side effects
from launched programs. Launchd reports a source path, not a file inode or a
registration generation; the tool cannot distinguish an external reload from
that same path. Do not run other service-management tools on this batch during
lifecycle operations.

Run `python3 -m unittest discover -s gateway -p test_service_lifecycle.py` for
the isolated regression tests. They invoke a fake subprocess, not `/bin/launchctl`.

## Isolated live macOS acceptance

Run `python3 -B gateway/lifecycle_live_acceptance.py` from an unprivileged
macOS GUI session to exercise the managed lifecycle against the real
`/bin/launchctl`. Each run creates a disposable temporary home and unique
labels beginning with `local.opencodestack.acceptance-`, stages harmless
never-scheduled `RunAtLoad=false` jobs whose program is `/usr/bin/true`, and
removes its temporary root after booting out any generated registrations. It
does not read or change the user's LaunchAgents, configuration, memory or
credentials.

The run checks read-only previews, managed-file provisioning, refusal of an
active-batch upgrade, interruption after the first `bootstrap` or `bootout`
followed by `recover`, interruption during uninstall file removal followed by
resumed `uninstall`, registration rollback that keeps plists, and uninstall
that removes only verified live plists while retaining its backup and journal.
Throughout these steps it verifies that pre-existing OpenCode settings,
sessions, credentials, permission grants, memory, a separate profile, and an
unrelated LaunchAgent remain unchanged by mode, inode and exact bytes. It then
archives those retained records and provisions, activates and uninstalls a
replacement batch with the same generated labels, checking the same existing
state after the replacement and its uninstall. A failed run still attempts to
boot out only its generated registrations and retains the temporary root for
inspection if launchctl cannot confirm cleanup.

The isolated regression test uses a fake launchctl subprocess for the same
flow: `python3 -m unittest discover -s gateway -p test_lifecycle_live_acceptance.py`.

## File backup and recovery

- The CLI handles one batch at a time. Every staged destination must be absent
  on first apply, even if an existing file is byte-for-byte identical. It does
  not adopt, upgrade, or restore pre-existing files. Other names are ignored.
  With no backup, rollback does not inspect or remove any candidate plist. When
  the service-lifecycle journal is present, `--apply` and `--rollback` refuse
  before changing files or creating a backup; use the lifecycle command.
- The private `~/Library/LaunchAgents/.opencode-stack-managed-jobs/` backup holds
  an independent byte snapshot, inode anchors, and phase markers. It records an
  absent baseline. A provisioned file has exactly two links: the live name and
  its private anchor. An extra link, replaced inode, changed content or mode,
  untrusted path, or missing file after completed apply causes refusal. Do not
  edit either link in place. The backup is not encrypted.
- If apply stops after the backup is ready, rerun preview with no `--stage`.
  Rerun `--apply` to finish publishing from the backup, or `--rollback` to
  remove only verified live entries. If rollback stops, rerun `--rollback`.
  Repeating a completed operation does not rewrite files. Apply after completed
  rollback requires archiving the retained backup and starting a fresh batch.
- If the private backup directory exists but has no `ready` marker, no live
  files were intentionally published by that attempt. Inspect the backup and
  all intended destinations before moving the incomplete backup aside, then
  retry with a fresh stage. If a backup is damaged or any destination has
  drifted, stop and inspect manually. Preserve the files and backup; do not
  remove the backup to bypass a conflict. After successful rollback, you can
  move the retained backup aside before provisioning a new batch.

## Limits

Only the repository's known LaunchAgent names are accepted. Each plist is
limited to 256 KiB; each JSON record to 4 MiB. Use a local filesystem that
supports POSIX ownership, advisory locks, hard links, and file and directory
`fsync`. Publication is atomic per file, not across the batch. The CLI checks
ownership and POSIX mode bits and refuses symlink traversal except for standard
macOS `/tmp` and `/var` aliases. It assumes no ACL grants write access beyond
those permissions. Its advisory lock coordinates this CLI only: do not run it
while other tools or users are editing, moving, or replacing these paths. The
backup is not proof against another process with the same user privileges or
administrator access, and filesystem or storage failures can require manual
recovery.
