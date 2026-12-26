#!/usr/bin/env python3
"""Preview, provision or roll back managed LaunchAgent files without loading them."""

import argparse
import base64
from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import sys
from xml.parsers.expat import ExpatError

from install_inventory import PATHS, SERVICE_JOURNAL

JOBS = {Path(path).name for path in PATHS
        if path.startswith('Library/LaunchAgents/') and path.endswith('.plist')}
BACKUP = '.opencode-stack-managed-jobs'
# Inventory paths are home-relative; journal operations use the LaunchAgents fd.
SERVICE_JOURNAL_NAME = Path(SERVICE_JOURNAL).name
PHASES = ('ready', 'applied', 'rollback', 'rolled-back')
JOB_LIMIT = 256 * 1024
RECORD_LIMIT = 4 * 1024 * 1024
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def require(condition, message):
    if not condition:
        raise ValueError(message)


def directory(stack, parent, name, *, private=False, ancestor=False, optional=False):
    try:
        fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        if optional:
            return None
        raise
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    mode = stat.S_IMODE(info.st_mode)
    # Root-owned sticky system directories (e.g. /private/tmp) may be traversed,
    # but never used as the immediate parent of a manifest or managed directory.
    safe = info.st_uid == os.geteuid() and not mode & 0o022
    if ancestor and info.st_uid == 0:
        safe = not mode & 0o022 or bool(mode & stat.S_ISVTX)
    require(safe and (not private or mode == 0o700), f'unsafe directory: {name}')
    return fd


def absolute_directory(stack, path):
    require(path.is_absolute() and '..' not in path.parts and len(path.parts) > 1,
            f'expected absolute non-root directory without parent traversal: {path}')
    parts = path.parts[1:]
    if sys.platform == 'darwin' and parts[0] in ('tmp', 'var'):
        alias = Path('/') / parts[0]
        if alias.is_symlink() and os.readlink(alias) == f'private/{parts[0]}':
            parts = ('private', *parts)
    fd = directory(stack, None, '/', ancestor=True)
    for index, name in enumerate(parts):
        fd = directory(stack, fd, name, ancestor=index < len(parts) - 1)
    return fd


def make_directory(stack, parent, name):
    os.mkdir(name, 0o700, dir_fd=parent)
    fd = directory(stack, parent, name, private=True)
    os.fsync(parent)
    return fd


def file_at(parent, name, limit, *, optional=False):
    if parent is None:
        return None
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        if optional:
            return None
        raise
    require(stat.S_ISREG(info.st_mode), f'not a regular file: {name}')
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, 'rb') as stream:
        opened = os.fstat(fd)
        require(os.path.samestat(info, opened) and opened.st_uid == os.geteuid()
                and not opened.st_mode & 0o022, f'unsafe file: {name}')
        data = stream.read(limit + 1)
        require(len(data) <= limit, f'oversized file: {name}')
        return opened, data


def private_file(parent, name, limit):
    info, data = file_at(parent, name, limit)
    require(info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
            f'expected a private, unlinked file: {name}')
    return data


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), 'duplicate JSON key')
    return result


def read_json(data):
    return json.loads(data, object_pairs_hook=unique_object)


def job_names(jobs):
    require(isinstance(jobs, dict) and jobs and jobs.keys() <= JOBS,
            'expected a nonempty set of known LaunchAgent names')


def validate_plist(name, data):
    try:
        plist = plistlib.loads(data, fmt=plistlib.FMT_XML)
    except (ValueError, TypeError, IndexError, AttributeError, OverflowError, ExpatError) as exc:
        raise ValueError(f'invalid plist: {name}') from exc
    require(isinstance(plist, dict) and plist.get('Label') == name[:-6],
            f'plist label mismatch: {name}')
    args = plist.get('ProgramArguments')
    require(isinstance(args, list) and args and all(isinstance(a, str) for a in args),
            f'invalid ProgramArguments: {name}')


def read_stage(stack, stage):
    require(stage.is_absolute() and '..' not in stage.parts and stage.name,
            'expected an absolute stage path without parent traversal')
    parent = absolute_directory(stack, stage.parent)
    fd = directory(stack, parent, stage.name)
    record = read_json(private_file(parent, stage.name + '.ownership.json', RECORD_LIMIT))
    require(isinstance(record, dict) and record.keys() == {'jobs'}, 'invalid staging manifest')
    jobs = record['jobs']
    job_names(jobs)
    require(set(os.listdir(fd)) == jobs.keys(), 'staging directory differs from manifest')
    payloads = {}
    for name, digest in sorted(jobs.items()):
        info, data = file_at(fd, name, JOB_LIMIT)
        require(info.st_nlink == 1, f'hard-linked staged file: {name}')
        require(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest)
                and sha256(data).hexdigest() == digest, f'staged file differs: {name}')
        validate_plist(name, data)
        payloads[name] = data
    return payloads


def identity(info):
    return info.st_dev, info.st_ino


def write_new(fd, name, data):
    file_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                      0o600, dir_fd=fd)
    with os.fdopen(file_fd, 'wb') as stream:
        os.fchmod(file_fd, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(file_fd)
        return identity(os.fstat(file_fd))


def mark(fd, phase):
    os.mkdir(phase, 0o700, dir_fd=fd)
    os.fsync(fd)


def start_backup(stack, target, payloads):
    backup = make_directory(stack, target, BACKUP)
    entries = {name: (write_new(backup, name, data), data) for name, data in payloads.items()}
    record = {'version': 1, 'target': identity(os.fstat(target)), 'jobs': {
        name: {'inode': inode, 'data': base64.b64encode(data).decode('ascii')}
        for name, (inode, data) in entries.items()
    }}
    write_new(backup, 'backup.json', json.dumps(record, sort_keys=True).encode('ascii') + b'\n')
    os.fsync(backup)
    mark(backup, 'ready')
    return backup, entries


def read_backup(stack, backup, target):
    names = set(os.listdir(backup))
    require('ready' in names, 'incomplete backup initialization; see recovery documentation')
    phases = names.intersection(PHASES)
    require('rolled-back' not in phases or 'rollback' in phases, 'invalid backup phase')
    for phase in phases:
        fd = directory(stack, backup, phase, private=True)
        require(not os.listdir(fd), f'unexpected contents in phase marker: {phase}')
    record = read_json(private_file(backup, 'backup.json', RECORD_LIMIT))
    target_id = identity(os.fstat(target))
    require(isinstance(record, dict) and record.keys() == {'version', 'target', 'jobs'}
            and type(record['version']) is int and record['version'] == 1
            and record['target'] == list(target_id), 'invalid or relocated backup')
    jobs = record['jobs']
    job_names(jobs)
    require(names <= jobs.keys() | phases | {'backup.json'}, 'unexpected files in backup')
    entries = {}
    for name, entry in sorted(jobs.items()):
        require(name in names, f'missing backup anchor: {name}')
        require(isinstance(entry, dict) and entry.keys() == {'inode', 'data'}, 'invalid backup entry')
        inode, encoded = entry['inode'], entry['data']
        require(isinstance(inode, list) and len(inode) == 2 and all(type(i) is int for i in inode)
                and inode[0] == target_id[0] and inode[1] > 0 and isinstance(encoded, str),
                'invalid backup inode or encoding')
        data = base64.b64decode(encoded, validate=True)
        require(len(data) <= JOB_LIMIT, f'oversized backup job: {name}')
        validate_plist(name, data)
        entries[name] = (tuple(inode), data)
    require(len({inode for inode, _ in entries.values()}) == len(entries), 'duplicate backup inode')
    return entries, phases


def inspect_job(target, backup, name, entry, phases):
    live = file_at(target, name, JOB_LIMIT, optional=True)
    pending = file_at(backup, name, JOB_LIMIT, optional=True)
    # Case-insensitive filesystems can resolve a differently spelled entry.
    require(live is None or name in os.listdir(target), f'destination spelling changed: {name}')
    require(pending is None or name in os.listdir(backup), f'backup spelling changed: {name}')
    links = int(live is not None) + int(pending is not None)
    inode, data = entry
    for info, content in (item for item in (live, pending) if item is not None):
        require(identity(info) == inode and content == data and info.st_nlink == links
                and stat.S_IMODE(info.st_mode) == 0o600, f'unmanaged or drifted file: {name}')
    require(pending is not None, f'missing backup anchor: {name}')
    if 'rolled-back' in phases:
        require(live is None, f'file appeared after rollback: {name}')
    elif 'applied' in phases and 'rollback' not in phases:
        require(live is not None, f'missing managed file: {name}')
    return live is not None


def inspect_batch(home):
    """Return a read-only summary of the retained managed LaunchAgent batch."""
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, home)
            fcntl.flock(home_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            library = directory(stack, home_fd, 'Library', optional=True)
            target = None if library is None else directory(
                stack, library, 'LaunchAgents', optional=True)
            backup = None if target is None else directory(
                stack, target, BACKUP, private=True, optional=True)
            if backup is None:
                return {'status': 'absent', 'jobs': [], 'live_jobs': []}
            entries, phases = read_backup(stack, backup, target)
            try:
                status = {name: inspect_job(target, backup, name, entry, phases)
                          for name, entry in entries.items()}
            except (OSError, ValueError, RecursionError):
                return {'status': 'drift', 'jobs': sorted(entries), 'live_jobs': []}
            live = sorted(name for name, present in status.items() if present)
            if 'rolled-back' in phases:
                state = 'rolled-back'
            elif 'rollback' in phases:
                state = 'interrupted'
            elif 'applied' in phases:
                state = 'applied'
            elif live:
                state = 'interrupted'
            else:
                state = 'ready'
            return {'status': state, 'jobs': sorted(entries), 'live_jobs': live}
    except (OSError, ValueError, RecursionError):
        return {'status': 'unverified', 'jobs': [], 'live_jobs': []}


def require_no_lifecycle_journal(target):
    if target is None:
        return
    try:
        os.stat(SERVICE_JOURNAL_NAME, dir_fd=target, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError:
        raise ValueError('cannot inspect lifecycle journal; refusing managed file changes') from None
    raise ValueError('lifecycle journal exists; use service_lifecycle.py for managed job changes')


def manage(home, stage, mode):
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        # Serialize cooperating invocations without creating a lock file in preview.
        lock = fcntl.LOCK_SH if mode == 'preview' else fcntl.LOCK_EX
        fcntl.flock(home_fd, lock | fcntl.LOCK_NB)
        library = directory(stack, home_fd, 'Library', optional=True)
        target = None if library is None else directory(stack, library, 'LaunchAgents', optional=True)
        if mode != 'preview':
            require_no_lifecycle_journal(target)
        backup = None if target is None else directory(stack, target, BACKUP, private=True, optional=True)
        if backup is None:
            if mode == 'rollback':
                return 'No managed backup; nothing to roll back.'
            require(stage is not None, '--stage is required for a new batch')
            payloads = read_stage(stack, stage)
            for name in payloads:
                require(file_at(target, name, JOB_LIMIT, optional=True) is None,
                        f'unmanaged destination already exists: {name}')
            if mode == 'preview':
                return 'Would provision: ' + ', '.join(payloads)
            if library is None:
                library = make_directory(stack, home_fd, 'Library')
            if target is None:
                target = make_directory(stack, library, 'LaunchAgents')
            backup, entries = start_backup(stack, target, payloads)
            phases = {'ready'}
        else:
            entries, phases = read_backup(stack, backup, target)
            if stage is not None:
                require(read_stage(stack, stage) == {name: data for name, (_, data) in entries.items()},
                        'stage does not match retained backup')
        status = {name: inspect_job(target, backup, name, entry, phases)
                  for name, entry in entries.items()}
        if 'rolled-back' in phases:
            require(mode != 'apply', 'batch was rolled back; archive the backup before a new apply')
            return 'Batch already rolled back.'
        if mode == 'preview':
            if 'rollback' in phases:
                remaining = [name for name, live in status.items() if live]
                return 'Rollback interrupted; rerun --rollback. Remaining: ' + (', '.join(remaining) or 'none')
            pending = [name for name, live in status.items() if not live]
            if 'applied' in phases:
                return 'All jobs already provisioned.'
            return 'Would finish provisioning: ' + (', '.join(pending) or 'none')
        if mode == 'apply' and 'applied' in phases and 'rollback' not in phases:
            return 'All jobs already provisioned.'
        if mode == 'rollback' and 'rollback' not in phases:
            mark(backup, 'rollback')
            phases.add('rollback')
        require(mode == 'rollback' or 'rollback' not in phases, 'rerun --rollback before any new apply')
        os.fsync(backup)
        for name, entry in entries.items():
            live = inspect_job(target, backup, name, entry, phases)
            if mode == 'rollback' and live:
                os.unlink(name, dir_fd=target)
            elif mode == 'apply' and not live:
                # Publish without clobbering. Keep the anchor to pin the inode;
                # backup.json holds an independent copy of the original bytes.
                os.link(name, name, src_dir_fd=backup, dst_dir_fd=target, follow_symlinks=False)
        os.fsync(target)
        for name, entry in entries.items():
            live = inspect_job(target, backup, name, entry, phases)
            require(live == (mode == 'apply'), f'unexpected final state: {name}')
        mark(backup, 'rolled-back' if mode == 'rollback' else 'applied')
        return f'{"Rolled back" if mode == "rollback" else "Provisioned"} batch: ' + ', '.join(entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path.home())
    parser.add_argument('--stage', type=Path, help='Fresh stage with sibling .ownership.json')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--apply', action='store_const', dest='mode', const='apply')
    modes.add_argument('--rollback', action='store_const', dest='mode', const='rollback')
    parser.set_defaults(mode='preview')
    args = parser.parse_args()
    if args.stage is not None and args.mode == 'rollback':
        parser.error('--rollback uses the retained backup, not --stage')
    try:
        print(manage(args.home, args.stage, args.mode))
    except (OSError, ValueError, RecursionError) as exc:
        print(f'Cannot manage LaunchAgents: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
