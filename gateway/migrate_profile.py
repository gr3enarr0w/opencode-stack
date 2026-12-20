#!/usr/bin/env python3
"""Preview and reversibly add missing OpenCode profile settings."""
import argparse
import base64
import json
import os
from pathlib import Path
import tempfile
import fcntl
import hashlib


def merge(existing, defaults):
    if not isinstance(existing, dict) or not isinstance(defaults, dict):
        return existing
    result = dict(existing)
    for key, value in defaults.items():
        result[key] = merge(result[key], value) if key in result else value
    return result


def atomic(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.profile-')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['preview', 'apply', 'rollback'])
    parser.add_argument('--home', type=Path, default=Path.home())
    parser.add_argument('--profile', type=Path, help='Generated provider profile (required for preview and apply)')
    args = parser.parse_args()
    directory = args.home / '.config' / 'opencode'
    if directory.parent.is_symlink() or directory.is_symlink():
        raise ValueError('Refusing symlink configuration directory')
    if args.action == 'preview':
        return migrate(args, directory)
    if args.action == 'apply':
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(directory / '.opencode-stack-migration.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        migrate(args, directory)


def migrate(args, directory):
    target = directory / 'opencode.json'
    state = directory / '.opencode-stack-migration.json'
    for path in (directory, target, state):
        if path.is_symlink():
            raise ValueError(f'Refusing symlink: {path}')
    if args.action == 'rollback':
        record = json.loads(state.read_text())
        before = base64.b64decode(record['before']) if record['existed'] else None
        after = base64.b64decode(record['after'])
        current = target.read_bytes() if target.exists() else None
        if current != after and current != before:
            raise ValueError('Profile changed since migration; refusing rollback')
        if current == after:
            if before is None:
                target.unlink()
            else:
                atomic(target, before)
        state.unlink()
        print('Migration rolled back')
        return
    if not args.profile:
        raise ValueError('--profile is required')
    if target.with_suffix('.jsonc').exists():
        raise ValueError('Review the existing JSONC config before migration')
    raw = args.profile.read_bytes()
    profile_id = hashlib.sha256(raw).hexdigest()
    if state.exists():
        record = json.loads(state.read_text())
        current = target.read_bytes() if target.exists() else None
        if (args.action == 'apply' and record.get('profile') == profile_id
                and current == base64.b64decode(record['after'])):
            print('Migration already applied')
            return
        raise ValueError('Migration backup exists; roll it back before another apply')
    before = target.read_bytes() if target.exists() else None
    existing = json.loads(before) if before is not None else {}
    if not isinstance(existing, dict):
        raise ValueError('Profile must be a JSON object')
    defaults = json.loads(raw)
    if not isinstance(defaults, dict):
        raise ValueError('Generated profile must be a JSON object')
    if defaults.get('model') != 'local-gateway/auto':
        raise ValueError('Expected a generated OpenCode client profile')
    settings = defaults.get('providers', {}).get('local-gateway', {}).get('settings', {})
    if settings.get('baseURL') != 'http://127.0.0.1:4412/v1' or settings.get('apiKey') != '{env:OPENCODE_GATEWAY_KEY}':
        raise ValueError('Use the generated loopback gateway and scoped environment key')
    for keys in [('model',), ('providers', 'local-gateway', 'settings', 'baseURL'),
                 ('providers', 'local-gateway', 'settings', 'apiKey')]:
        def lookup(obj):
            for key in keys:
                if not isinstance(obj, dict) or key not in obj:
                    return None
                obj = obj[key]
            return obj
        old, new = lookup(existing), lookup(defaults)
        if old is not None and new is not None and old != new:
            if keys != ('model',):
                raise ValueError('Resolve gateway conflict before migration at ' + '.'.join(keys))
            print('Conflict retained: ' + '.'.join(keys))
    result = merge(existing, defaults)
    after = (json.dumps(result, indent=2, ensure_ascii=False) + '\n').encode()
    if args.action == 'preview':
        def paths(old, new, prefix=''):
            for key, value in new.items():
                path = f'{prefix}.{key}' if prefix else key
                if key not in old:
                    print('Add ' + path)
                elif isinstance(value, dict) and isinstance(old[key], dict):
                    paths(old[key], value, path)
        paths(existing, defaults)
        return
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {'profile': profile_id, 'existed': before is not None, 'before': base64.b64encode(before or b'').decode(),
              'after': base64.b64encode(after).decode()}
    # Publish the complete backup before replacing the profile.
    atomic(state, json.dumps(record).encode())
    if (target.read_bytes() if target.exists() else None) != before:
        raise ValueError('Profile changed during migration; backup retained')
    atomic(target, after)
    print(f'Profile migrated; backup: {state}')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        raise SystemExit(str(exc))
