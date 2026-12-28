# Inspect agent edits and recover a working checkout

Use the installed OpenCode controls first when you need to inspect or undo an agent edit in a checkout that already has your own work. Keep a small local file checkpoint when native undo has not been verified for the target checkout, when files are outside Git, or before a risky edit that touches a dirty tracked file. Neither native undo nor the local checkpoint is a backup of irreversible actions such as shell side effects, commits, network writes, or service changes.

## Start native-first

1. **Inspect the native review surface.** Open the diff or review action exposed by the installed TUI and its command palette. Record the command source (built-in, project config, or plugin), the diff scope (working tree, tracked files, or all files), and whether both a tracked edit and an untracked file appear. The [integration probe](../gateway/opencode/test_rollback_integration.py) prints the observed palette lines and the edit screen so an installation-specific result stays visible instead of being assumed.
2. **Exercise the native history controls.** Try the installed `/undo` and `/redo` controls. Record whether `/undo` changes only the agent edit and whether `/redo` reapplies it; after each action compare pre-existing dirty tracked files and untracked files with their original bytes. Native undo is the preferred first recovery only when that observed check preserves your work.
3. **Choose a restore scope deliberately.** Check the command palette for code-only, conversation-only, and combined restore entries. Prefer code-only or the narrowest scope when only file edits should move; do not use a conversation restore to repair files, or a combined restore when the conversation must stay. If an installed version does not expose the needed scope, record that as a native gap rather than assuming the label exists.
4. **Do not rely on snapshots for side effects.** A native snapshot, `/undo`, and `/redo` do not safely prove that a shell command, external file, commit, upload, or service mutation was reversed. Verify those outcomes independently with a direct file check, `git status`, or the service's own status. The integration probe writes a file outside the project and checks it after native undo and redo.

Native snapshot behavior can depend on whether the checkout is Git-backed and whether the snapshot can capture the files it encounters. Run the probe against the actual installed binary before relying on a native control for a Git-backed or non-Git fixture. Its report keeps the installed version, observed native outcomes, and unverified paths separate from the local fallback checks.

## Capture a local checkpoint

`gateway/rollback.py` captures only the explicitly listed regular files. It stores content and SHA-256 digests in a new private checkpoint directory and creates no checkpoint if any capture fails. It refuses symlinks, hardlinked files, special files, unsafe parents, missing paths unless `--allow-missing` is explicit, and captures over the size limit.

```sh
python3 -B gateway/rollback.py create \
  --root /path/to/checkout \
  --store /path/to/checkpoint \
  --path tracked.txt \
  --path user-untracked.txt
```

Capture the affected file and any existing untracked file you need to protect before the risky agent edit. The checkpoint is outside the checkout by convention and is not added to Git. The command prints the manifest, including each path, mode, size, and digest.

## Preview and confirm a restore

Always preview before writing. The preview lists every captured path, its checkpoint state, current state, capture health, and any drift or missing-capture warning. It also prints a `token` that fingerprints the checkpoint and the current previewed checkout, including current file bytes, modes, and paths.

```sh
python3 -B gateway/rollback.py preview \
  --root /path/to/checkout \
  --store /path/to/checkpoint
```

To restore, confirm explicitly and pass the reviewed token with `--token`. If a path changed after capture, the preview reports drift and restore refuses until the operator also uses `--force`:

```sh
python3 -B gateway/rollback.py restore \
  --root /path/to/checkout \
  --store /path/to/checkpoint \
  --confirm --token <reviewed-preview-token> --force
```

If any file would be written or removed, restore requires a token that matches a fresh preview. A missing token, or a token whose reviewed bytes, mode, checkpoint, or paths no longer match, is refused as a stale preview even with `--force`; preview again and reread the changed paths before confirming. A restore that changes nothing does not need a token. The same binding is available to callers as `preview.token` and `restore_checkpoint(..., token=...)`.

Restore only touches paths named in the checkpoint. Unrelated files remain untouched. A captured path that was missing at capture time is removed only after the same preview, token, confirmation, and drift checks. A captured present file restores its bytes and mode atomically. If a later path fails partway through, restore rolls back paths already changed to their pre-restore bytes and mode, and reports the failed path, the original error, what was rolled back, and any path that could not be recovered so partial changes are not mistaken for success. `verify` is a read-only status check for whether the checkout still matches the checkpoint:

```sh
python3 -B gateway/rollback.py verify \
  --root /path/to/checkout \
  --store /path/to/checkpoint
```

## Failure and recovery cases

| Situation | Behavior and recovery |
| --- | --- |
| Pre-existing tracked edit and untracked file | Capture both before the risky edit. Capture does not alter either file; a later restore writes only changed captured paths, so the untracked file is preserved when unchanged and recovered if a native action changed it. |
| Manual edit after capture | `preview` marks the path `modified` or `current_missing`, adds a `drift` warning, and sets `requires_force`. `restore --confirm` alone refuses and leaves the file untouched. Review the preview, then use `--confirm --token <token> --force` only if restoring is intended. |
| Manual edit after preview | The fresh preview fingerprint changes. `restore --confirm --force --token <old-token>` refuses with a stale-preview error and leaves the later edit untouched. Missing tokens on any modifying restore are refused the same way. Preview again, inspect the new drift, and confirm with the new token if restoring is still intended. |
| Partial write or remove failure | Restore stops at the failed path and attempts to roll back every path already changed to its pre-restore bytes and mode. Diagnostics name the failed path, original error, recovered paths, and any unrecovered paths with their recovery errors. If recovery completes, re-check the files before retrying; if it does not, inspect the unrecovered paths and preview again before any further restore. |
| Missing or corrupt stored object | `preview` reports `missing_capture`, sets `can_restore` false, and lists the affected path. Restore is blocked even with `--force`; no partial write occurs. Recover from a separate copy or repeat the edit intentionally. |
| Capture fails | Symlinks, hardlinks, special files, unsafe parents, missing paths without `--allow-missing`, unreadable files, and size overruns fail before the checkpoint directory is created. The error names the path without printing its contents. Fix the path or choose a regular file, then capture again; do not assume the native session left the file unchanged. |
| Native undo is incomplete or unavailable | Use the captured checkpoint as the fallback: preview, inspect drift and affected paths, then confirm. The probe compares originals before and after and verifies the local restore on both a Git-backed and a non-Git fixture. |
| Earlier Git-backed snapshot versus non-Git checkout | The native outcome is reported separately for each fixture; do not infer one from the other. The local checkpoint has no Git dependency and works the same way in either checkout. |
| Side effect outside the capture | The checkpoint does not include it, and preview/restore never claims to reverse it. Check the external file, commit, or service state independently after native undo and checkpoint restore. |

## Verification and remaining limits

The unit regressions in [gateway/test_rollback.py](../gateway/test_rollback.py) cover safe capture, atomic refusal, drift preview, token-bound confirmation against post-preview edits and mode/path changes, missing/corrupt capture blocking, partial-failure rollback and recovery diagnostics, mode preservation, and CLI exit behavior without an OpenCode session. The integration probe exercises the real TUI with a scripted loopback provider, disposable homes, and local Git and non-Git fixtures; it makes no hosted inference call. The matrix in [verification](reference/verification.md) describes how fixture evidence differs from live installation evidence.

```sh
python3 -B -m unittest discover -s gateway -p 'test_rollback.py'
python3 -B gateway/opencode/test_rollback_integration.py --binary "$HOME/.local/bin/opencode"
./test.sh --changed main
```

Limits to keep explicit:

- Native palette labels, keybindings, review command sources, diff coverage, and which restore scopes are available belong to the installed OpenCode build and effective configuration. Read the probe's `ROLLBACK_REPORT` for that installation; an absent control is a gap needing upstream or configuration work, not a local success.
- The local checkpoint captures only explicitly named regular files. It does not recursively copy a repository, preserve directories, capture symlinks or special files, restore conversation history, grant permissions, or reverse external side effects.
- The integration probe reports native behavior for the fixtures it can run. If a fixture cannot reproduce a specific capture failure because of host permissions or platform behavior, retain that as unverified rather than treating the local refusal test as proof of native handling.
- Live GUI review beyond the terminal fixture, hosted model behavior, and production service rollback remain separate verification activities.
