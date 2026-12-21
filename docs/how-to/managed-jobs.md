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

## Backup and recovery

- The CLI handles one batch at a time. Every staged destination must be absent
  on first apply, even if an existing file is byte-for-byte identical. It does
  not adopt, upgrade, or restore pre-existing files. Other names are ignored.
  With no backup, rollback does not inspect or remove any candidate plist.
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
