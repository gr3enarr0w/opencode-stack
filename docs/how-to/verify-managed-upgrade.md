# Verify a managed upgrade in a clean disposable macOS VM

Use this runbook only in a fresh disposable macOS VM with a dedicated,
unprivileged GUI test account. It does not run against a personal home, real
Keychain items, provider credentials or the host. The account's home directory
is the disposable fixture; `service_lifecycle.py` intentionally uses the logged-in
account's real home and `gui/<uid>` domain.

The steps stage the checkout's seven actual LaunchAgent templates, exercise
read-only previews, provision and activate the batch, stage a second generation
from a local clone, verify upgrade preview, refusal, upgrade, registration
rollback, downgrade and uninstall, and check that unrelated fixtures and
retained records are preserved. Runtime health and provider checks remain
separate, as described in [Check the local services](operate-services.md) and
[the verification matrix](../reference/verification.md). Never run the
`service_lifecycle.py` commands as the VM's administrator account.

## 1. Check the VM and run the isolated ownership checks

Set `REPO` to the absolute path of a checkout of the revision under test. Use
Python 3 from the checkout's documented environment. Confirm the shell is the
dedicated unprivileged GUI account whose home is disposable:

```sh
set -eu
REPO=/absolute/path/to/opencode-stack
test "$(uname -s)" = Darwin
test "$(id -u)" != 0
test "$(id -u)" = "$(stat -f %u "$HOME")"
test "$HOME" = "$(python3 -c 'import os, pwd; print(pwd.getpwuid(os.getuid()).pw_dir)')"
cd "$REPO"
python3 -m unittest discover -s gateway -p test_lifecycle_live_acceptance.py
python3 -B gateway/lifecycle_live_acceptance.py
```

The first command runs the fake-launchctl regression. The second uses real
`/bin/launchctl` only with temporary generated labels and a disposable home,
and also exercises artifact ownership, unmanaged-artifact refusal, drift
refusal and exact restoration. Both must exit `0` before continuing. Do not
substitute this for the actual-template steps below.

## 2. Seed unrelated fixtures and record their identity

Create fixture-only files in the disposable home and record mode, inode and
SHA-256 so later steps can prove they are unchanged. These are not real
settings or credentials.

```sh
mkdir -m 700 -p "$HOME/opencode-run" "$HOME/.config/opencode" \
  "$HOME/.config/rex/gateway/runtime" "$HOME/.local/state/opencode" \
  "$HOME/Library/LaunchAgents"
printf '%s\n' '{"model":"fixture/keep","memory":"keep"}' \
  > "$HOME/.config/opencode/opencode.json"
printf '%s\n' '{"memory":"keep"}' \
  > "$HOME/.local/state/opencode/memory.json"
printf '%s\n' '{"profile":"keep"}' \
  > "$HOME/.config/rex/gateway/runtime/unrelated.json"
printf '%s\n' 'unrelated fixture LaunchAgent' \
  > "$HOME/Library/LaunchAgents/unrelated-fixture.plist"
chmod 600 "$HOME/.config/opencode/opencode.json" \
  "$HOME/.local/state/opencode/memory.json" \
  "$HOME/.config/rex/gateway/runtime/unrelated.json" \
  "$HOME/Library/LaunchAgents/unrelated-fixture.plist"
cat > "$HOME/opencode-run/preserve.py" <<'PY'
import hashlib
import json
from pathlib import Path
import stat
import sys

home = Path(sys.argv[1])
paths = [
    '.config/opencode/opencode.json',
    '.local/state/opencode/memory.json',
    '.config/rex/gateway/runtime/unrelated.json',
    'Library/LaunchAgents/unrelated-fixture.plist',
]

def snapshot():
    result = {}
    for relative in paths:
        path = home / relative
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or path.is_symlink():
            raise SystemExit(f'preserved fixture is missing or changed type: {relative}')
        result[relative] = [
            stat.S_IMODE(info.st_mode),
            info.st_ino,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        ]
    return result

if sys.argv[2] == 'record':
    Path(sys.argv[3]).write_text(json.dumps(snapshot(), indent=2, sort_keys=True) + '\n')
elif sys.argv[2] == 'check':
    if snapshot() != json.loads(Path(sys.argv[3]).read_text()):
        raise SystemExit('unrelated fixtures changed')
    print('Unrelated fixtures preserved.')
else:
    raise SystemExit('usage: preserve.py HOME record|check FILE')
PY
python3 "$HOME/opencode-run/preserve.py" "$HOME" record "$HOME/opencode-run/preserve.json"
```

## 3. Stage the actual services and verify preview refusals

Use fresh staging paths under the disposable home, with the checkout's actual
`gateway` directory so the rendered plists retain real `run-service.sh`
commands:

```sh
STAGE_V1="$HOME/opencode-stack-stage-v1"
STAGE_V2="$HOME/opencode-stack-stage-v2"
python3 gateway/stage_launchagents.py --gateway "$REPO/gateway" \
  --destination "$STAGE_V1" --record-ownership
```

Check that a matching pre-existing LaunchAgent name is refused, not adopted.
The sentinel is removed only after confirming it is untouched:

```sh
printf '%s\n' 'unrelated pre-existing plist' \
  > "$HOME/Library/LaunchAgents/local.opencodestack.broker.plist"
if python3 gateway/managed_jobs.py --home "$HOME" --stage "$STAGE_V1"; then
  echo 'unexpected: adopted a pre-existing LaunchAgent' >&2
  exit 1
fi
test "$(cat "$HOME/Library/LaunchAgents/local.opencodestack.broker.plist")" = \
  'unrelated pre-existing plist'
rm "$HOME/Library/LaunchAgents/local.opencodestack.broker.plist"
python3 gateway/managed_jobs.py --home "$HOME" --stage "$STAGE_V1"
python3 gateway/preview_install.py --home "$HOME" \
  > "$HOME/opencode-run/preview-fresh.json"
python3 "$HOME/opencode-run/preserve.py" "$HOME" check \
  "$HOME/opencode-run/preserve.json"
```

The refused command must exit nonzero without changing the sentinel, and the
next command must print `Would provision:` for seven plists. The preview
reports existing files as unverified; it never authorizes deletion. Confirm
that no `Library/LaunchAgents/local.opencodestack.*.plist` or managed backup
was created by the preview.

## 4. Provision and activate the first generation

```sh
python3 gateway/managed_jobs.py --home "$HOME" --apply --stage "$STAGE_V1"
python3 gateway/service_lifecycle.py activate
python3 gateway/service_lifecycle.py activate --apply
python3 gateway/preview_install.py --home "$HOME" \
  > "$HOME/opencode-run/preview-v1.json"
```

After activation, verify the installed files and registrations without
printing private configuration:

```sh
python3 - "$HOME" "$STAGE_V1" "$HOME/opencode-run/v1-installed.json" <<'PY'
import hashlib
import json
from pathlib import Path
import stat
import sys

home, stage, output = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
agents = home / 'Library/LaunchAgents'
names = sorted(path.name for path in stage.glob('local.opencodestack.*.plist'))
assert len(names) == 7, names
record = {}
for name in names:
    live = agents / name
    info = live.lstat()
    data = live.read_bytes()
    assert not live.is_symlink() and data == (stage / name).read_bytes(), name
    assert stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 2, name
    record[name] = [info.st_ino, stat.S_IMODE(info.st_mode),
                    hashlib.sha256(data).hexdigest()]
output.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
PY
for label in broker catalog cli-update laya litellm model-discovery postgres; do
  launchctl print "gui/$(id -u)/local.opencodestack.$label" >/dev/null
done
python3 - "$HOME/opencode-run/preview-v1.json" <<'PY'
import json
from pathlib import Path
import sys
report = json.loads(Path(sys.argv[1]).read_text())
assert report['managed_launchagents']['status'] == 'applied', report
assert len(report['managed_launchagents']['live_jobs']) == 7, report
assert report['managed_lifecycle'] == {
    'status': 'valid', 'active': True, 'pending': []}, report
assert not report['blocked'], report
PY
python3 "$HOME/opencode-run/preserve.py" "$HOME" check \
  "$HOME/opencode-run/preserve.json"
```

If actual runtime dependencies are unavailable in the VM, a registered job can
exit after `launchctl` accepts it. This still verifies ownership and
registration, not service health; diagnose health separately without supplied
provider credentials.

## 5. Stage a second generation from a local clone

Clone the same committed revision locally, add a harmless environment marker
to all seven actual templates, and stage that copy. The programs still point at
a complete `gateway` directory with real `run-service.sh` files.

```sh
REPO_V2="$HOME/opencode-stack-v2"
git clone --quiet "$REPO" "$REPO_V2"
python3 - "$REPO_V2/gateway" <<'PY'
import pathlib
import plistlib
import sys
for path in sorted(pathlib.Path(sys.argv[1]).glob('local.opencodestack.*.plist')):
    data = plistlib.loads(path.read_bytes())
    environment = dict(data.get('EnvironmentVariables', {}))
    environment['OPENCODE_STACK_UPGRADE_FIXTURE'] = 'v2'
    data['EnvironmentVariables'] = environment
    path.write_bytes(plistlib.dumps(data))
PY
python3 gateway/stage_launchagents.py --gateway "$REPO_V2/gateway" \
  --destination "$STAGE_V2" --record-ownership
```

Preview the upgrade and prove it is read-only. Then confirm drift is refused
before applying: copy one live plist aside, append a byte locally, check the
nonzero refusal, and restore the exact bytes to the same inode.

```sh
python3 gateway/service_lifecycle.py upgrade --stage "$STAGE_V2"
python3 "$HOME/opencode-run/preserve.py" "$HOME" check \
  "$HOME/opencode-run/preserve.json"
cp "$HOME/Library/LaunchAgents/local.opencodestack.broker.plist" \
  "$HOME/opencode-run/broker.plist"
printf '\n' >> "$HOME/Library/LaunchAgents/local.opencodestack.broker.plist"
if python3 gateway/service_lifecycle.py upgrade --stage "$STAGE_V2"; then
  echo 'unexpected: accepted a drifted managed plist' >&2
  exit 1
fi
cat "$HOME/opencode-run/broker.plist" \
  > "$HOME/Library/LaunchAgents/local.opencodestack.broker.plist"
chmod 600 "$HOME/Library/LaunchAgents/local.opencodestack.broker.plist"
python3 gateway/service_lifecycle.py upgrade --stage "$STAGE_V2"
```

The preview must say `Would upgrade` and `previous generation retained for
downgrade`, must not change plists, retained records, registrations or the new
stage, and the drifted attempt must fail without creating an upgrade marker.

## 6. Apply the upgrade and verify ownership and retained state

```sh
python3 gateway/service_lifecycle.py upgrade --apply --stage "$STAGE_V2"
python3 gateway/preview_install.py --home "$HOME" \
  > "$HOME/opencode-run/preview-v2.json"
python3 - "$HOME" "$STAGE_V2" "$HOME/opencode-run/preview-v2.json" <<'PY'
import json
from pathlib import Path
import stat
import sys

home, stage, preview = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
agents = home / 'Library/LaunchAgents'
names = sorted(path.name for path in stage.glob('local.opencodestack.*.plist'))
assert len(names) == 7, names
for name in names:
    live = agents / name
    info = live.lstat()
    assert not live.is_symlink() and live.read_bytes() == (stage / name).read_bytes(), name
    assert stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 2, name
assert (agents / '.opencode-stack-managed-jobs/previous/jobs').is_dir()
assert (agents / '.opencode-stack-managed-jobs/previous/artifacts').is_dir()
report = json.loads(preview.read_text())
assert report['managed_launchagents']['status'] == 'applied', report
assert report['managed_lifecycle'] == {
    'status': 'valid', 'active': True, 'pending': []}, report
assert not report['blocked'], report
PY
for label in broker catalog cli-update laya litellm model-discovery postgres; do
  launchctl print "gui/$(id -u)/local.opencodestack.$label" >/dev/null
done
python3 "$HOME/opencode-run/preserve.py" "$HOME" check \
  "$HOME/opencode-run/preserve.json"
```

## 7. Verify registration rollback and downgrade restoration

First verify registration rollback keeps the new plists, then reactivate and
verify downgrade restores the exact first-generation bytes, modes and inodes:

```sh
python3 gateway/service_lifecycle.py rollback
python3 gateway/service_lifecycle.py rollback --apply
for label in broker catalog cli-update laya litellm model-discovery postgres; do
  if launchctl print "gui/$(id -u)/local.opencodestack.$label" >/dev/null 2>&1; then
    echo "unexpected: $label remained loaded after rollback" >&2
    exit 1
  fi
done
test -f "$HOME/Library/LaunchAgents/local.opencodestack.broker.plist"
python3 gateway/service_lifecycle.py activate --apply
python3 gateway/service_lifecycle.py downgrade
python3 gateway/service_lifecycle.py downgrade --apply
python3 - "$HOME" "$STAGE_V1" "$HOME/opencode-run/v1-installed.json" \
  "$HOME/opencode-run/preview-v1.json" <<'PY'
import hashlib
import json
from pathlib import Path
import stat
import sys

home, stage = Path(sys.argv[1]), Path(sys.argv[2])
old = json.loads(Path(sys.argv[3]).read_text())
preview = Path(sys.argv[4])
agents = home / 'Library/LaunchAgents'
names = sorted(path.name for path in stage.glob('local.opencodestack.*.plist'))
for name in names:
    live = agents / name
    info = live.lstat()
    data = live.read_bytes()
    assert not live.is_symlink() and data == (stage / name).read_bytes(), name
    assert [info.st_ino, stat.S_IMODE(info.st_mode),
            hashlib.sha256(data).hexdigest()] == old[name], name
assert not (agents / '.opencode-stack-managed-jobs/previous').exists()
PY
python3 gateway/preview_install.py --home "$HOME" \
  > "$HOME/opencode-run/preview-downgraded.json"
for label in broker catalog cli-update laya litellm model-discovery postgres; do
  launchctl print "gui/$(id -u)/local.opencodestack.$label" >/dev/null
done
python3 "$HOME/opencode-run/preserve.py" "$HOME" check \
  "$HOME/opencode-run/preserve.json"
```

The downgraded batch must match the original inodes and bytes, all seven
registrations must be loaded, and the previous-generation directory must be
gone.

## 8. Preview and apply uninstall, then check retained state

```sh
python3 gateway/service_lifecycle.py uninstall
python3 "$HOME/opencode-run/preserve.py" "$HOME" check \
  "$HOME/opencode-run/preserve.json"
python3 gateway/service_lifecycle.py uninstall --apply
for label in broker catalog cli-update laya litellm model-discovery postgres; do
  test ! -e "$HOME/Library/LaunchAgents/local.opencodestack.$label.plist"
  if launchctl print "gui/$(id -u)/local.opencodestack.$label" >/dev/null 2>&1; then
    echo "unexpected: $label remained loaded after uninstall" >&2
    exit 1
  fi
done
test -f "$HOME/Library/LaunchAgents/.opencode-stack-managed-jobs/backup.json"
test -d "$HOME/Library/LaunchAgents/.opencode-stack-managed-jobs/rolled-back"
test -f "$HOME/Library/LaunchAgents/.opencode-stack-service-lifecycle.json"
python3 gateway/service_lifecycle.py uninstall --apply
python3 "$HOME/opencode-run/preserve.py" "$HOME" check \
  "$HOME/opencode-run/preserve.json"
```

The repeated uninstall must report that the batch is already uninstalled and
make no changes. The backup and lifecycle journal stay for inspection; archive
them together before provisioning another batch in the same disposable account.

## What is verified, retained and when to stop

- Verified: read-only previews, refusal of a matching pre-existing name and
  drifted managed plist, exact staged bytes and private two-link ownership,
  real launchd preview/activation/rollback/downgrade/uninstall, exact previous
  generation restoration, archive retention, and byte/inode/mode preservation of
  unrelated fixtures. The isolated harness additionally exercises artifact
  manifests, unmanaged-artifact refusal, interruption recovery and replacement
  after archiving.
- Retained after uninstall: the private backup and lifecycle journal, unrelated
  LaunchAgents and files, OpenCode settings, credentials, grants, memory,
  profiles, executables and shared dependencies. Inventory and preview never
  infer ownership from a matching name and do not authorize removing shared
  dependencies.
- Stop and inspect manually instead of deleting records if a preview reports
  drift, an interrupted operation or an unverified journal; if launchctl reports
  a different source path or an unknown state; or if cleanup cannot confirm a
  bootout. See [Provision managed LaunchAgent files](managed-jobs.md) and
  [Installation inventory](installation-lifecycle.md).
- Known limits to review before production: the ownership manifest checks stage
  consistency, not template provenance; the backup is not authenticated against
  another process with the same user or administrator privileges; `launchctl`
  identifies a source path, not an inode or reload generation; and an upgrade
  preview names staged units, so review both generations and the retained backup
  when an artifact exists only in the old generation and will leave the live
  tree. Runtime health, Keychain contents, database migration and effective
  OpenCode plugin behavior are separate device checks.
