"""Test-only subprocess double for isolated Keychain provisioning regressions."""

import sys
from pathlib import Path

FAKE_SECURITY = '''\
import json
import sys
from pathlib import Path

state_dir = Path(sys.argv[1])
args = sys.argv[2:]
with (state_dir / 'calls.jsonl').open('a') as stream:
    stream.write(json.dumps(args) + '\\n')
state_path = state_dir / 'state.json'
state = json.loads(state_path.read_text()) if state_path.exists() else {'keychains': {}}


def save():
    tmp = state_path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, sort_keys=True))
    tmp.replace(state_path)


if not args:
    sys.exit(2)
command = args[0]
failure = state_dir / ('fail-' + command)
if failure.exists():
    message = failure.read_text().strip()
    if message:
        sys.stderr.write('security: ' + message + '\\n')
    sys.exit(90)

if command == 'create-keychain':
    if len(args) != 4 or args[1] != '-p':
        sys.exit(2)
    password, path = args[2], args[3]
    if path in state['keychains'] or Path(path).exists():
        sys.exit(1)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b'fake-keychain\\n')
    target.chmod(0o600)
    state['keychains'][path] = {'password': password, 'unlocked': False, 'items': {}}
    save()
    sys.exit(0)

if command == 'unlock-keychain':
    if len(args) != 4 or args[1] != '-p':
        sys.exit(2)
    password, path = args[2], args[3]
    entry = state['keychains'].get(path)
    if entry is None or entry['password'] != password:
        sys.exit(1)
    entry['unlocked'] = True
    save()
    sys.exit(0)

if command in ('add-generic-password', 'find-generic-password'):
    path = args[-1]
    entry = state['keychains'].get(path)
    if entry is None:
        sys.exit(1)
    if not entry['unlocked']:
        sys.exit(36)
    account = service = value = None
    write = False
    index = 1
    while index < len(args) - 1:
        token = args[index]
        if token == '-a':
            account = args[index + 1]
            index += 2
        elif token == '-s':
            service = args[index + 1]
            index += 2
        elif token == '-w':
            if command == 'find-generic-password':
                write = True
                index += 1
            else:
                value = args[index + 1]
                index += 2
        elif token == '-A' and command == 'add-generic-password':
            index += 1
        else:
            sys.exit(2)
    if account is None or service is None:
        sys.exit(2)
    if command == 'add-generic-password':
        if value is None or service in entry['items']:
            sys.exit(1)
        entry['items'][service] = {'account': account, 'value': value}
        save()
        sys.exit(0)
    if not write:
        sys.exit(2)
    item = entry['items'].get(service)
    if item is None or item['account'] != account:
        override = state_dir / 'missing-item-status'
        if override.exists():
            status = int(override.read_text().strip())
            if status != 44:
                sys.stderr.write(
                    'security: SecKeychainSearchCopyNext: The specified item '
                    'could not be found in the keychain.\\n'
                )
            sys.exit(status)
        sys.exit(44)
    sys.stdout.write(item['value'] + '\\n')
    sys.exit(0)

if command == 'delete-keychain':
    if len(args) != 2:
        sys.exit(2)
    path = args[1]
    if path not in state['keychains']:
        sys.exit(1)
    target = Path(path)
    if target.exists():
        target.unlink()
    del state['keychains'][path]
    save()
    sys.exit(0)

sys.exit(99)
'''


def install_fake_security(root):
    """Create an isolated fake `security` command and return (command, state_dir)."""
    state_dir = Path(root) / 'fake-security'
    state_dir.mkdir(mode=0o700)
    script = state_dir / 'security.py'
    script.write_text(FAKE_SECURITY, encoding='utf-8')
    script.chmod(0o600)
    return (sys.executable, str(script), str(state_dir)), state_dir
