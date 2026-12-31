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
from secrets import token_hex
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
UPGRADING = 'upgrading'
MARKERS = PHASES + (UPGRADING,)
ARTIFACTS = 'artifacts'
PREVIOUS = 'previous'
STAGING = 'staging'
ARTIFACT_MODES = (0o600, 0o700)
JOB_LIMIT = 256 * 1024
ARTIFACT_LIMIT = 256 * 1024
MAX_ARTIFACTS = 32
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


def absolute_directory(stack, path, *, allow_system_parent=False):
    require(path.is_absolute() and '..' not in path.parts and len(path.parts) > 1,
            f'expected absolute non-root directory without parent traversal: {path}')
    parts = path.parts[1:]
    if sys.platform == 'darwin' and parts[0] in ('tmp', 'var'):
        alias = Path('/') / parts[0]
        if alias.is_symlink() and os.readlink(alias) == f'private/{parts[0]}':
            parts = ('private', *parts)
    fd = directory(stack, None, '/', ancestor=True)
    for index, name in enumerate(parts):
        fd = directory(stack, fd, name,
                       ancestor=allow_system_parent or index < len(parts) - 1)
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


def artifact_path(value):
    require(isinstance(value, str) and value and value.isascii()
            and '\\' not in value and '\x00' not in value
            and not value.startswith('/') and not value.endswith('/'),
            'invalid artifact path')
    parts = value.split('/')
    require(all(part not in ('', '.', '..') for part in parts)
            and not (len(parts) > 1 and parts[0] == 'Library' and parts[1] == 'LaunchAgents'),
            'invalid artifact path')
    return parts


# Linux's user service manager owns its unit metadata separately. These are
# the regular installer inputs that can also be restored from an owned snapshot.
LINUX_ROLLBACK_PATHS = frozenset({
    ".config/rex/gateway-private/providers.json",
    ".config/rex/gateway-private/start-litellm.sh",
    ".config/rex/gateway-private/.opencode-stack-setup-service.json",
    ".config/opencode/.opencode-stack-migration.json",
    ".config/opencode/opencode.json",
})
LINUX_ROLLBACK_STORE = ".opencode-stack-upgrade-rollback-backups"
LINUX_ROLLBACK_FILE_LIMIT = 10_000_000
OWNED_OPERATIONS = ("backup_owned", "observe_owned", "check_owned", "restore_owned", "verify_owned")


def _linux_owned_file(stack, home_fd, path):
    parent = artifact_parent(stack, home_fd, path)
    if parent is None:
        return parent, {"state": "missing"}, None
    name = Path(path).name
    item = file_at(parent, name, LINUX_ROLLBACK_FILE_LIMIT, optional=True)
    if item is None:
        return parent, {"state": "missing"}, None
    info, data = item
    mode = stat.S_IMODE(info.st_mode)
    require(info.st_nlink == 1 and mode <= 0o777, "unsafe owned file")
    return parent, {"state": "regular", "sha256": sha256(data).hexdigest(),
                    "mode": mode, "size": len(data)}, data


def _validate_linux_owned_entries(entries, paths):
    require(isinstance(entries, dict) and set(entries) <= set(paths),
            "invalid owned file entries")
    for entry in entries.values():
        require(isinstance(entry, dict), "invalid owned file entry")
        if entry == {"state": "missing"}:
            continue
        require(set(entry) == {"state", "sha256", "mode", "size"}
                and entry["state"] == "regular"
                and isinstance(entry["sha256"], str)
                and re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                and type(entry["size"]) is int
                and 0 <= entry["size"] <= LINUX_ROLLBACK_FILE_LIMIT
                and type(entry["mode"]) is int and 0 <= entry["mode"] <= 0o777
                and not entry["mode"] & 0o022, "invalid owned file entry")


def _linux_owned_replace(parent, name, data, mode):
    scratch = ".owned-rollback-" + token_hex(12)
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, mode)
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        os.replace(scratch, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(scratch, dir_fd=parent)
        except FileNotFoundError:
            pass


def linux_owned_rollback(home, operation, request):
    """Return hashes and status only. The private snapshot stays on this host."""
    require(operation in OWNED_OPERATIONS and isinstance(request, dict)
            and not set(request) - {"backup", "paths", "receipt", "expected", "preserved"},
            "invalid owned operation")
    backup, paths = request.get("backup"), request.get("paths")
    require(isinstance(backup, str) and re.fullmatch(r"[0-9a-f]{64}", backup)
            and isinstance(paths, list)
            and all(isinstance(path, str) and path in LINUX_ROLLBACK_PATHS for path in paths)
            and paths == sorted(set(paths)), "invalid owned snapshot request")
    expected = request.get("expected", {})
    preserved = request.get("preserved", [])
    _validate_linux_owned_entries(expected, paths)
    require(isinstance(preserved, list) and all(path in paths for path in preserved),
            "invalid preserved owned files")

    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        mutating = operation in ("backup_owned", "restore_owned")
        fcntl.flock(home_fd, (fcntl.LOCK_EX if mutating else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        current = {path: _linux_owned_file(stack, home_fd, path) for path in paths}
        entries = {path: file[1] for path, file in current.items()}
        if operation == "observe_owned":
            return {"paths": entries}

        store = directory(stack, home_fd, LINUX_ROLLBACK_STORE, private=True,
                          optional=operation == "backup_owned")
        if store is None:
            store = make_directory(stack, home_fd, LINUX_ROLLBACK_STORE)
        target = directory(stack, store, backup, private=True, optional=operation == "backup_owned")
        if target is None:
            target = make_directory(stack, store, backup)
        record = file_at(target, "manifest.json", RECORD_LIMIT,
                         optional=operation == "backup_owned")
        identity = [os.fstat(home_fd).st_dev, os.fstat(home_fd).st_ino]
        if record is None:
            manifest = {"backup": backup, "home": identity, "paths": entries}
            for path, (_, entry, data) in current.items():
                if data is None:
                    continue
                name = entry["sha256"]
                if file_at(target, name, LINUX_ROLLBACK_FILE_LIMIT, optional=True) is None:
                    write_new(target, name, data)
            raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii")
            _linux_owned_replace(target, "manifest.json", raw, 0o600)
        else:
            raw = private_file(target, "manifest.json", RECORD_LIMIT)
            manifest = read_json(raw)
            require(isinstance(manifest, dict) and set(manifest) == {"backup", "home", "paths"}
                    and manifest["backup"] == backup and manifest["home"] == identity
                    and isinstance(manifest["paths"], dict)
                    and set(manifest["paths"]) == set(paths), "invalid owned snapshot")
        originals = manifest["paths"]
        receipt = sha256(raw).hexdigest()
        _validate_linux_owned_entries(originals, paths)
        objects = {}
        for path, entry in originals.items():
            if entry["state"] == "regular":
                data = private_file(target, entry["sha256"], LINUX_ROLLBACK_FILE_LIMIT)
                require(len(data) == entry["size"] and sha256(data).hexdigest() == entry["sha256"],
                        "owned backup contents differ")
                objects[path] = data
        if operation == "backup_owned":
            require(entries == originals, "owned files changed since backup")
            return {"receipt": receipt, "paths": originals}
        require(request.get("receipt") == receipt, "owned receipt differs")
        if operation == "check_owned":
            return {"verified": True}
        if operation == "verify_owned":
            require(all(entries[path] == originals[path] for path in paths if path not in preserved),
                    "owned files do not match their backup")
            return {"verified": True}

        drift = []
        # Keep private service inputs ahead of the OpenCode client config.
        for path in sorted(paths, key=lambda path: (not path.startswith(".config/rex/"), path)):
            parent, current_entry, _ = current[path]
            original = originals[path]
            if current_entry == original:
                continue
            if current_entry != expected.get(path):
                drift.append(path)
                continue
            parent = parent if parent is not None else artifact_parent(
                stack, home_fd, path, create=True)
            name = Path(path).name
            _, latest, _ = _linux_owned_file(stack, home_fd, path)
            if latest != current_entry:
                drift.append(path)
                continue
            if original["state"] == "missing":
                os.unlink(name, dir_fd=parent)
                os.fsync(parent)
            else:
                _linux_owned_replace(parent, name, objects[path], original["mode"])
        return {"preserved": sorted(drift)}


def artifact_key(path):
    return sha256(path.encode('ascii')).hexdigest()


def read_stage_batch(stack, stage):
    require(stage.is_absolute() and '..' not in stage.parts and stage.name,
            'expected an absolute stage path without parent traversal')
    parent = absolute_directory(stack, stage.parent)
    fd = directory(stack, parent, stage.name)
    record = read_json(private_file(parent, stage.name + '.ownership.json', RECORD_LIMIT))
    require(isinstance(record, dict) and (
        record.keys() == {'jobs'}
        or (record.keys() == {'version', 'jobs', 'artifacts'}
            and type(record.get('version')) is int and record['version'] == 2)),
        'invalid staging manifest')
    jobs = record['jobs']
    job_names(jobs)
    artifacts = {}
    if 'artifacts' in record:
        specs = record['artifacts']
        require(isinstance(specs, dict) and len(specs) <= MAX_ARTIFACTS,
                'invalid staged artifacts')
        expected_entries = set(jobs) | {ARTIFACTS}
        require(set(os.listdir(fd)) == expected_entries,
                'staging directory differs from manifest')
        artifacts_fd = directory(stack, fd, ARTIFACTS, private=True)
        sources = []
        for path, spec in sorted(specs.items()):
            artifact_path(path)
            require(isinstance(spec, dict)
                    and spec.keys() == {'source', 'sha256', 'mode'},
                    f'invalid staged artifact entry: {path}')
            source, digest, mode = spec['source'], spec['sha256'], spec['mode']
            require(isinstance(source, str) and source and '/' not in source
                    and source not in ('.', '..') and '\x00' not in source,
                    f'invalid staged artifact source: {path}')
            require(sources.count(source) == 0, f'duplicate staged artifact source: {source}')
            sources.append(source)
            require(type(mode) is int and mode in ARTIFACT_MODES,
                    f'invalid staged artifact mode: {path}')
            require(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest),
                    f'invalid staged artifact digest: {path}')
            info, data = file_at(artifacts_fd, source, ARTIFACT_LIMIT)
            require(info.st_nlink == 1, f'hard-linked staged artifact: {path}')
            require(sha256(data).hexdigest() == digest, f'staged artifact differs: {path}')
            artifacts[path] = (data, mode)
        require(set(os.listdir(artifacts_fd)) == set(sources),
                'staging artifacts differ from manifest')
    else:
        require(set(os.listdir(fd)) == jobs.keys(), 'staging directory differs from manifest')
    payloads = {}
    for name, digest in sorted(jobs.items()):
        info, data = file_at(fd, name, JOB_LIMIT)
        require(info.st_nlink == 1, f'hard-linked staged file: {name}')
        require(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest)
                and sha256(data).hexdigest() == digest, f'staged file differs: {name}')
        validate_plist(name, data)
        payloads[name] = data
    return payloads, artifacts


def read_stage(stack, stage):
    return read_stage_batch(stack, stage)[0]


def identity(info):
    return info.st_dev, info.st_ino


def write_new_mode(fd, name, data, mode):
    require(mode in ARTIFACT_MODES, 'invalid private file mode')
    file_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                      mode, dir_fd=fd)
    with os.fdopen(file_fd, 'wb') as stream:
        os.fchmod(file_fd, mode)
        stream.write(data)
        stream.flush()
        os.fsync(file_fd)
        return identity(os.fstat(file_fd))


def write_new(fd, name, data):
    return write_new_mode(fd, name, data, 0o600)


def mark(fd, phase):
    os.mkdir(phase, 0o700, dir_fd=fd)
    os.fsync(fd)


def artifact_parent(stack, home_fd, path, create=False):
    parts = artifact_path(path)
    parent = home_fd
    for part in parts[:-1]:
        try:
            child = directory(stack, parent, part)
        except FileNotFoundError:
            if not create:
                return None
            child = make_directory(stack, parent, part)
        parent = child
    return parent


def encode_job(inode, data):
    return {'inode': list(inode), 'data': base64.b64encode(data).decode('ascii')}


def encode_artifact(inode, data, mode):
    return {'inode': list(inode), 'data': base64.b64encode(data).decode('ascii'), 'mode': mode}


def decode_entries(raw_jobs, raw_artifacts, target_id):
    jobs = {}
    artifacts = {}
    job_names(raw_jobs)
    require(isinstance(raw_artifacts, dict) and len(raw_artifacts) <= MAX_ARTIFACTS,
            'invalid backup artifacts')
    for name, entry in sorted(raw_jobs.items()):
        require(isinstance(entry, dict) and entry.keys() == {'inode', 'data'},
                'invalid backup entry')
        inode, encoded = entry['inode'], entry['data']
        require(isinstance(inode, list) and len(inode) == 2
                and all(type(i) is int for i in inode)
                and inode[0] == target_id[0] and inode[1] > 0
                and isinstance(encoded, str), 'invalid backup inode or encoding')
        data = base64.b64decode(encoded, validate=True)
        require(len(data) <= JOB_LIMIT, f'oversized backup job: {name}')
        validate_plist(name, data)
        jobs[name] = (tuple(inode), data)
    for path, entry in sorted(raw_artifacts.items()):
        artifact_path(path)
        require(isinstance(entry, dict) and entry.keys() == {'inode', 'data', 'mode'},
                'invalid backup artifact entry')
        inode, encoded, mode = entry['inode'], entry['data'], entry['mode']
        require(isinstance(inode, list) and len(inode) == 2
                and all(type(i) is int for i in inode)
                and inode[0] == target_id[0] and inode[1] > 0
                and isinstance(encoded, str), 'invalid backup inode or encoding')
        require(type(mode) is int and mode in ARTIFACT_MODES,
                f'invalid backup artifact mode: {path}')
        data = base64.b64decode(encoded, validate=True)
        require(len(data) <= ARTIFACT_LIMIT, f'oversized backup artifact: {path}')
        artifacts[path] = (tuple(inode), data, mode)
    require(len({inode for inode, _ in jobs.values()}) == len(jobs), 'duplicate backup inode')
    artifact_inodes = [inode for inode, _, _ in artifacts.values()]
    require(len(set(artifact_inodes)) == len(artifact_inodes), 'duplicate backup artifact inode')
    return jobs, artifacts


def read_batch(stack, backup, target):
    names = set(os.listdir(backup))
    require('ready' in names, 'incomplete backup initialization; see recovery documentation')
    markers = names.intersection(MARKERS)
    require('rolled-back' not in markers or 'rollback' in markers, 'invalid backup phase')
    for marker in markers:
        fd = directory(stack, backup, marker, private=True)
        require(not os.listdir(fd), f'unexpected contents in phase marker: {marker}')
    record = read_json(private_file(backup, 'backup.json', RECORD_LIMIT))
    target_id = identity(os.fstat(target))
    require(isinstance(record, dict)
            and type(record.get('version')) is int
            and record.get('target') == list(target_id), 'invalid or relocated backup')
    phases = markers - {UPGRADING}
    upgrading = UPGRADING in markers
    if record['version'] == 1:
        require(record.keys() == {'version', 'target', 'jobs'}, 'invalid backup record')
        jobs, artifacts = decode_entries(record['jobs'], {}, target_id)
        allowed = markers | {'backup.json'} | ({STAGING} if upgrading else set())
        require(names <= jobs.keys() | allowed, 'unexpected files in backup')
        for name in jobs:
            require(name in names, f'missing backup anchor: {name}')
        previous = None
        version = 1
    elif record['version'] == 2:
        require(record.keys() == {'version', 'target', 'jobs', 'artifacts', 'previous'},
                'invalid backup record')
        jobs, artifacts = decode_entries(record['jobs'], record['artifacts'], target_id)
        previous_raw = record['previous']
        if previous_raw is None:
            previous = None
        else:
            require(isinstance(previous_raw, dict)
                    and previous_raw.keys() == {'jobs', 'artifacts'},
                    'invalid previous generation')
            previous_jobs, previous_artifacts = decode_entries(
                previous_raw['jobs'], previous_raw['artifacts'], target_id)
            previous = {'jobs': previous_jobs, 'artifacts': previous_artifacts}
        allowed = markers | {'backup.json', ARTIFACTS, PREVIOUS}
        if upgrading:
            allowed |= {STAGING}
        require(names <= jobs.keys() | allowed, 'unexpected files in backup')
        if not upgrading:
            require(ARTIFACTS in names, f'missing backup anchor directory: {ARTIFACTS}')
            anchors = directory(stack, backup, ARTIFACTS, private=True)
            require(set(os.listdir(anchors))
                    == {artifact_key(path) for path in artifacts},
                    'backup artifact anchors differ')
            if previous is not None:
                require(PREVIOUS in names, 'missing previous generation anchors')
                previous_fd = directory(stack, backup, PREVIOUS, private=True)
                require(set(os.listdir(previous_fd)) == {'jobs', 'artifacts'},
                        'unexpected previous generation entries')
                previous_jobs_fd = directory(stack, previous_fd, 'jobs', private=True)
                require(set(os.listdir(previous_jobs_fd)) == set(previous['jobs']),
                        'previous job anchors differ')
                previous_artifacts_fd = directory(stack, previous_fd, 'artifacts', private=True)
                require(set(os.listdir(previous_artifacts_fd))
                        == {artifact_key(path) for path in previous['artifacts']},
                        'previous artifact anchors differ')
            else:
                require(PREVIOUS not in names, 'unexpected previous generation anchors')
        version = 2
    else:
        raise ValueError('invalid backup version')
    return {
        'version': version, 'record': record, 'jobs': jobs, 'artifacts': artifacts,
        'previous': previous, 'phases': phases, 'upgrading': upgrading,
    }


def read_backup(stack, backup, target):
    batch = read_batch(stack, backup, target)
    require(not batch['artifacts'] and not batch['upgrading'] and batch['previous'] is None,
            'batch has wider lifecycle state; use the lifecycle command')
    return batch['jobs'], batch['phases']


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


def inspect_artifact(stack, home_fd, artifacts_fd, path, entry, phases):
    key = artifact_key(path)
    pending = file_at(artifacts_fd, key, ARTIFACT_LIMIT, optional=True)
    require(pending is None or key in os.listdir(artifacts_fd),
            f'backup artifact spelling changed: {path}')
    parent = artifact_parent(stack, home_fd, path)
    live = None
    leaf = path.split('/')[-1]
    if parent is not None:
        live = file_at(parent, leaf, ARTIFACT_LIMIT, optional=True)
        require(live is None or leaf in os.listdir(parent),
                f'artifact destination spelling changed: {path}')
    links = int(live is not None) + int(pending is not None)
    inode, data, mode = entry
    for info, content in (item for item in (live, pending) if item is not None):
        require(identity(info) == inode and content == data and info.st_nlink == links
                and stat.S_IMODE(info.st_mode) == mode,
                f'unmanaged or drifted artifact: {path}')
    require(pending is not None, f'missing backup artifact anchor: {path}')
    if 'rolled-back' in phases:
        require(live is None, f'artifact appeared after rollback: {path}')
    elif 'applied' in phases and 'rollback' not in phases:
        require(live is not None, f'missing managed artifact: {path}')
    return live is not None


def inspect_previous(stack, backup, previous):
    require(previous is not None, 'no previous managed generation retained')
    previous_fd = directory(stack, backup, PREVIOUS, private=True)
    jobs_fd = directory(stack, previous_fd, 'jobs', private=True)
    artifacts_fd = directory(stack, previous_fd, 'artifacts', private=True)
    require(set(os.listdir(previous_fd)) == {'jobs', 'artifacts'},
            'unexpected previous generation entries')
    require(set(os.listdir(jobs_fd)) == set(previous['jobs']),
            'previous job anchors differ')
    require(set(os.listdir(artifacts_fd))
            == {artifact_key(path) for path in previous['artifacts']},
            'previous artifact anchors differ')
    for name, (inode, data) in previous['jobs'].items():
        info, content = file_at(jobs_fd, name, JOB_LIMIT)
        require(identity(info) == inode and content == data and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600,
                f'previous job anchor drifted: {name}')
    for path, (inode, data, mode) in previous['artifacts'].items():
        key = artifact_key(path)
        info, content = file_at(artifacts_fd, key, ARTIFACT_LIMIT)
        require(identity(info) == inode and content == data and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == mode,
                f'previous artifact anchor drifted: {path}')


def save_backup_record(backup, record):
    scratch = 'backup.json.' + token_hex(8) + '.tmp'
    data = json.dumps(record, sort_keys=True).encode('ascii') + b'\n'
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=backup)
    try:
        os.fchmod(fd, 0o600)
        stream = os.fdopen(fd, 'wb')
        fd = None
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(scratch, 'backup.json', src_dir_fd=backup, dst_dir_fd=backup)
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(scratch, dir_fd=backup)
        except OSError:
            pass
        raise
    os.fsync(backup)


def clear_marker(stack, fd, marker):
    marker_fd = directory(stack, fd, marker, private=True)
    require(not os.listdir(marker_fd), f'unexpected contents in phase marker: {marker}')
    os.rmdir(marker, dir_fd=fd)
    os.fsync(fd)


def remove_internal_tree(stack, parent, name, nested=False):
    tree = directory(stack, parent, name, private=True, optional=True)
    if tree is None:
        return
    if nested:
        for child in ('jobs', 'artifacts'):
            child_fd = directory(stack, tree, child, private=True, optional=True)
            if child_fd is None:
                continue
            for entry in os.listdir(child_fd):
                info, _ = file_at(child_fd, entry, max(JOB_LIMIT, ARTIFACT_LIMIT))
                require(info.st_nlink == 1 and stat.S_IMODE(info.st_mode) in ARTIFACT_MODES,
                        f'unexpected staged anchor: {entry}')
                os.unlink(entry, dir_fd=child_fd)
            os.rmdir(child, dir_fd=tree)
        require(not os.listdir(tree), f'unexpected contents in {name}')
    else:
        for entry in os.listdir(tree):
            info, _ = file_at(tree, entry, max(JOB_LIMIT, ARTIFACT_LIMIT))
            require(info.st_nlink == 1 and stat.S_IMODE(info.st_mode) in ARTIFACT_MODES,
                    f'unexpected staged anchor: {entry}')
            os.unlink(entry, dir_fd=tree)
    os.rmdir(name, dir_fd=parent)
    os.fsync(parent)


def remove_previous_tree(stack, backup):
    previous_fd = directory(stack, backup, PREVIOUS, private=True, optional=True)
    if previous_fd is None:
        return
    for child in ('jobs', 'artifacts'):
        child_fd = directory(stack, previous_fd, child, private=True, optional=True)
        if child_fd is None:
            continue
        require(not os.listdir(child_fd), f'unexpected previous anchor in {child}')
        os.rmdir(child, dir_fd=previous_fd)
    require(not os.listdir(previous_fd), 'unexpected contents in previous generation')
    os.rmdir(PREVIOUS, dir_fd=backup)
    os.fsync(backup)


def _file_kind(parent, name, entry, limit, mode, links=None):
    if parent is None:
        return 'absent', None
    item = file_at(parent, name, limit, optional=True)
    if item is None:
        return 'absent', None
    info, content = item
    require(name in os.listdir(parent), f'destination spelling changed: {name}')
    inode, data = entry[:2]
    if (identity(info) == inode and content == data
            and stat.S_IMODE(info.st_mode) == mode
            and (links is None or info.st_nlink == links)):
        return 'match', info
    return 'foreign', info


def _unlink_known(parent, name, entry, limit, mode):
    kind, info = _file_kind(parent, name, entry, limit, mode, links=2)
    if kind == 'absent':
        return False
    require(kind == 'match', f'unmanaged or drifted file during upgrade: {name}')
    os.unlink(name, dir_fd=parent)
    return True


def _live_owned(item, entries, label, kind):
    if item is None:
        return False
    info, content = item
    for entry in entries:
        inode, data = entry[:2]
        mode = entry[2] if len(entry) == 3 else 0o600
        if (identity(info) == inode and content == data
                and stat.S_IMODE(info.st_mode) == mode
                and info.st_nlink in (1, 2)):
            return True
    raise ValueError(f'unmanaged or drifted {kind} during upgrade rollback: {label}')


def restore_previous_batch(stack, home_fd, target, backup, batch):
    previous = batch['previous']
    require(previous is not None, 'no previous managed generation retained')
    old_jobs = dict(previous['jobs'])
    old_artifacts = dict(previous['artifacts'])
    new_jobs = batch['jobs']
    new_artifacts = batch['artifacts']
    staging = directory(stack, backup, STAGING, private=True, optional=True)
    staging_jobs = None if staging is None else directory(
        stack, staging, 'jobs', private=True, optional=True)
    staging_artifacts = None if staging is None else directory(
        stack, staging, 'artifacts', private=True, optional=True)
    previous_fd = directory(stack, backup, PREVIOUS, private=True, optional=True)
    previous_jobs = None if previous_fd is None else directory(
        stack, previous_fd, 'jobs', private=True, optional=True)
    previous_artifacts = None if previous_fd is None else directory(
        stack, previous_fd, 'artifacts', private=True, optional=True)
    artifacts_fd = directory(stack, backup, ARTIFACTS, private=True, optional=True)

    # Remove every live file that belongs to either generation; links are rebuilt below.
    for name in set(old_jobs) | set(new_jobs):
        item = file_at(target, name, JOB_LIMIT, optional=True)
        if item is None:
            continue
        entries = [candidate[name] for candidate in (old_jobs, new_jobs) if name in candidate]
        require(_live_owned(item, entries, name, 'file'),
                f'unmanaged or drifted file during upgrade rollback: {name}')
        os.unlink(name, dir_fd=target)
    os.fsync(target)
    for path in set(old_artifacts) | set(new_artifacts):
        parent = artifact_parent(stack, home_fd, path)
        if parent is None:
            continue
        item = file_at(parent, path.split('/')[-1], ARTIFACT_LIMIT, optional=True)
        if item is None:
            continue
        entries = [candidate[path]
                   for candidate in (old_artifacts, new_artifacts) if path in candidate]
        require(_live_owned(item, entries, path, 'artifact'),
                f'unmanaged or drifted artifact during upgrade rollback: {path}')
        os.unlink(path.split('/')[-1], dir_fd=parent)
        os.fsync(parent)

    # Remove new anchors from any prepared location.
    for name, entry in new_jobs.items():
        for parent in (staging_jobs, backup, previous_jobs):
            if parent is None:
                continue
            kind, _ = _file_kind(parent, name, entry, JOB_LIMIT, 0o600, links=1)
            if kind == 'foreign':
                # An old-generation anchor at the same path is allowed; it is handled below.
                old = old_jobs.get(name)
                if old is not None:
                    old_kind, _ = _file_kind(parent, name, old, JOB_LIMIT, 0o600, links=1)
                    if old_kind == 'match':
                        continue
                raise ValueError(f'foreign file during upgrade rollback: {name}')
            if kind == 'match':
                os.unlink(name, dir_fd=parent)
    for path, entry in new_artifacts.items():
        key = artifact_key(path)
        for parent in (staging_artifacts, artifacts_fd, previous_artifacts):
            if parent is None:
                continue
            kind, _ = _file_kind(parent, key, entry, ARTIFACT_LIMIT, entry[2], links=1)
            if kind == 'foreign':
                old = old_artifacts.get(path)
                if old is not None:
                    old_kind, _ = _file_kind(
                        parent, key, old, ARTIFACT_LIMIT, old[2], links=1)
                    if old_kind == 'match':
                        continue
                raise ValueError(f'foreign artifact during upgrade rollback: {path}')
            if kind == 'match':
                os.unlink(key, dir_fd=parent)

    if artifacts_fd is None:
        artifacts_fd = make_directory(stack, backup, ARTIFACTS)
    # Restore old job anchors, preserving their inodes when still present.
    for name, entry in sorted(old_jobs.items()):
        found = []
        for parent in (backup, previous_jobs, staging_jobs):
            if parent is None:
                continue
            kind, _ = _file_kind(parent, name, entry, JOB_LIMIT, 0o600, links=1)
            if kind == 'foreign':
                raise ValueError(f'foreign file during upgrade rollback: {name}')
            if kind == 'match':
                found.append(parent)
        if not found:
            inode = write_new(backup, name, entry[1])
            old_jobs[name] = (inode, entry[1])
        else:
            keep = backup if backup in found else found[0]
            if keep is not backup:
                os.rename(name, name, src_dir_fd=keep, dst_dir_fd=backup)
            for duplicate in found:
                if duplicate is not keep:
                    os.unlink(name, dir_fd=duplicate)
    # Restore old artifact anchors.
    for path, entry in sorted(old_artifacts.items()):
        key = artifact_key(path)
        found = []
        for parent in (artifacts_fd, previous_artifacts, staging_artifacts):
            if parent is None:
                continue
            kind, _ = _file_kind(parent, key, entry, ARTIFACT_LIMIT, entry[2], links=1)
            if kind == 'foreign':
                raise ValueError(f'foreign artifact during upgrade rollback: {path}')
            if kind == 'match':
                found.append(parent)
        if not found:
            inode = write_new_mode(artifacts_fd, key, entry[1], entry[2])
            old_artifacts[path] = (inode, entry[1], entry[2])
        else:
            keep = artifacts_fd if artifacts_fd in found else found[0]
            if keep is not artifacts_fd:
                os.rename(key, key, src_dir_fd=keep, dst_dir_fd=artifacts_fd)
            for duplicate in found:
                if duplicate is not keep:
                    os.unlink(key, dir_fd=duplicate)
    os.fsync(backup)

    # Publish exact prior files again.
    for name, entry in sorted(old_jobs.items()):
        require(_file_kind(backup, name, entry, JOB_LIMIT, 0o600, links=1)[0] == 'match',
                f'missing restored anchor: {name}')
        require(file_at(target, name, JOB_LIMIT, optional=True) is None,
                f'file appeared during upgrade rollback: {name}')
        os.link(name, name, src_dir_fd=backup, dst_dir_fd=target, follow_symlinks=False)
    os.fsync(target)
    for path, entry in sorted(old_artifacts.items()):
        key = artifact_key(path)
        require(_file_kind(artifacts_fd, key, entry, ARTIFACT_LIMIT, entry[2], links=1)[0] == 'match',
                f'missing restored artifact anchor: {path}')
        parent = artifact_parent(stack, home_fd, path, create=True)
        require(file_at(parent, path.split('/')[-1], ARTIFACT_LIMIT, optional=True) is None,
                f'artifact appeared during upgrade rollback: {path}')
        os.link(key, path.split('/')[-1], src_dir_fd=artifacts_fd, dst_dir_fd=parent,
                follow_symlinks=False)
        os.fsync(parent)

    remove_internal_tree(stack, backup, STAGING, nested=True)
    remove_previous_tree(stack, backup)
    record = {
        'version': 2, 'target': list(identity(os.fstat(target))),
        'jobs': {name: encode_job(inode, data) for name, (inode, data) in old_jobs.items()},
        'artifacts': {path: encode_artifact(inode, data, mode)
                      for path, (inode, data, mode) in old_artifacts.items()},
        'previous': None,
    }
    save_backup_record(backup, record)
    result = {
        'version': 2, 'record': record, 'jobs': old_jobs, 'artifacts': old_artifacts,
        'previous': None, 'phases': set(batch['phases']), 'upgrading': False,
    }
    batch_live_status(stack, home_fd, target, backup, result)
    return result


def finish_upgrade(stack, backup):
    clear_marker(stack, backup, UPGRADING)


def recover_upgrade_batch(stack, home_fd, target, backup):
    batch = read_batch(stack, backup, target)
    require(batch['upgrading'], 'no interrupted upgrade to recover')
    if batch['previous'] is not None:
        return restore_previous_batch(stack, home_fd, target, backup, batch)
    # The record was not advanced yet (or was already restored before a crash).
    remove_internal_tree(stack, backup, STAGING, nested=True)
    remove_previous_tree(stack, backup)
    artifacts_fd = directory(stack, backup, ARTIFACTS, private=True, optional=True)
    if batch['version'] == 2 and artifacts_fd is None:
        make_directory(stack, backup, ARTIFACTS)
    if batch['version'] == 1:
        for name, entry in batch['jobs'].items():
            require(_file_kind(backup, name, entry, JOB_LIMIT, 0o600)[0] == 'match',
                    f'missing backup anchor: {name}')
    result = {**batch, 'upgrading': False}
    batch_live_status(stack, home_fd, target, backup, result)
    return result


def upgrade_batch(stack, home_fd, target, backup, batch, payloads, artifacts):
    require(not batch['upgrading'], 'upgrade already interrupted; recover first')
    require('applied' in batch['phases'] and 'rollback' not in batch['phases']
            and 'rolled-back' not in batch['phases'], 'managed batch is not applied')
    require(batch['previous'] is None,
            'only one previous managed generation is retained; downgrade before upgrading again')
    require(set(payloads) == set(batch['jobs']),
            'upgrade stage must contain the same LaunchAgent names')
    old_jobs, old_artifacts = batch['jobs'], batch['artifacts']
    for path in artifacts:
        if path not in old_artifacts:
            parent = artifact_parent(stack, home_fd, path)
            if parent is not None:
                require(file_at(parent, path.split('/')[-1], ARTIFACT_LIMIT, optional=True)
                        is None, f'unmanaged artifact already exists: {path}')
    current = batch_live_status(stack, home_fd, target, backup, batch)
    require(all(current['jobs'].values()) and all(current['artifacts'].values()),
            'managed batch files must all be present before upgrade')
    mark(backup, UPGRADING)
    staging = make_directory(stack, backup, STAGING)
    staging_jobs = make_directory(stack, staging, 'jobs')
    staging_artifacts = make_directory(stack, staging, 'artifacts')
    new_jobs = {}
    for name, data in sorted(payloads.items()):
        new_jobs[name] = (write_new(staging_jobs, name, data), data)
    new_artifacts = {}
    for path, (data, mode) in sorted(artifacts.items()):
        new_artifacts[path] = (
            write_new_mode(staging_artifacts, artifact_key(path), data, mode), data, mode)
    record = {
        'version': 2, 'target': list(identity(os.fstat(target))),
        'jobs': {name: encode_job(inode, data)
                 for name, (inode, data) in new_jobs.items()},
        'artifacts': {path: encode_artifact(inode, data, mode)
                      for path, (inode, data, mode) in new_artifacts.items()},
        'previous': {
            'jobs': {name: encode_job(inode, data)
                     for name, (inode, data) in old_jobs.items()},
            'artifacts': {path: encode_artifact(inode, data, mode)
                          for path, (inode, data, mode) in old_artifacts.items()},
        },
    }
    save_backup_record(backup, record)
    previous_fd = make_directory(stack, backup, PREVIOUS)
    previous_jobs = make_directory(stack, previous_fd, 'jobs')
    previous_artifacts = make_directory(stack, previous_fd, 'artifacts')
    artifacts_fd = directory(stack, backup, ARTIFACTS, private=True, optional=True)

    for name, entry in sorted(old_jobs.items()):
        require(_file_kind(backup, name, entry, JOB_LIMIT, 0o600)[0] == 'match',
                f'missing backup anchor: {name}')
        os.rename(name, name, src_dir_fd=backup, dst_dir_fd=previous_jobs)
        if _unlink_known(target, name, entry, JOB_LIMIT, 0o600):
            pass
    os.fsync(target)
    if old_artifacts:
        require(artifacts_fd is not None, 'missing backup artifact anchors')
        for path, entry in sorted(old_artifacts.items()):
            key = artifact_key(path)
            require(_file_kind(artifacts_fd, key, entry, ARTIFACT_LIMIT, entry[2])[0] == 'match',
                    f'missing backup artifact anchor: {path}')
            os.rename(key, key, src_dir_fd=artifacts_fd, dst_dir_fd=previous_artifacts)
            parent = artifact_parent(stack, home_fd, path)
            require(parent is not None, f'missing managed artifact: {path}')
            require(_unlink_known(parent, path.split('/')[-1], entry, ARTIFACT_LIMIT, entry[2]),
                    f'missing managed artifact: {path}')
            os.fsync(parent)
    if artifacts_fd is None:
        artifacts_fd = make_directory(stack, backup, ARTIFACTS)
    for name in sorted(payloads):
        os.rename(name, name, src_dir_fd=staging_jobs, dst_dir_fd=backup)
    for path in sorted(artifacts):
        key = artifact_key(path)
        os.rename(key, key, src_dir_fd=staging_artifacts, dst_dir_fd=artifacts_fd)
    for name in sorted(payloads):
        os.link(name, name, src_dir_fd=backup, dst_dir_fd=target, follow_symlinks=False)
    os.fsync(target)
    for path in sorted(artifacts):
        key = artifact_key(path)
        parent = artifact_parent(stack, home_fd, path, create=True)
        require(file_at(parent, path.split('/')[-1], ARTIFACT_LIMIT, optional=True) is None,
                f'artifact appeared during upgrade: {path}')
        os.link(key, path.split('/')[-1], src_dir_fd=artifacts_fd, dst_dir_fd=parent,
                follow_symlinks=False)
        os.fsync(parent)
    remove_internal_tree(stack, backup, STAGING, nested=True)
    result = {
        'version': 2, 'record': record, 'jobs': new_jobs, 'artifacts': new_artifacts,
        'previous': {'jobs': old_jobs, 'artifacts': old_artifacts},
        'phases': set(batch['phases']), 'upgrading': False,
    }
    validate = {**result, 'previous': None}
    batch_live_status(stack, home_fd, target, backup, validate)
    return result


def downgrade_batch(stack, home_fd, target, backup, batch):
    require(not batch['upgrading'], 'upgrade already interrupted; recover first')
    require('applied' in batch['phases'] and 'rollback' not in batch['phases']
            and 'rolled-back' not in batch['phases'], 'managed batch is not applied')
    require(batch['previous'] is not None, 'no previous managed generation to restore')
    current = batch_live_status(stack, home_fd, target, backup, batch)
    require(all(current['jobs'].values()) and all(current['artifacts'].values()),
            'managed batch files must all be present before downgrade')
    inspect_previous(stack, backup, batch['previous'])
    mark(backup, UPGRADING)
    return restore_previous_batch(stack, home_fd, target, backup,
                                  {**batch, 'upgrading': True})


def start_backup(stack, target, home_fd, payloads, artifacts):
    backup = make_directory(stack, target, BACKUP)
    entries = {name: (write_new(backup, name, data), data) for name, data in payloads.items()}
    if not artifacts:
        record = {'version': 1, 'target': identity(os.fstat(target)), 'jobs': {
            name: encode_job(inode, data) for name, (inode, data) in entries.items()
        }}
        batch = {'version': 1, 'record': record, 'jobs': entries, 'artifacts': {},
                 'previous': None, 'phases': {'ready'}, 'upgrading': False}
    else:
        artifacts_fd = make_directory(stack, backup, ARTIFACTS)
        artifact_entries = {
            path: (write_new_mode(artifacts_fd, artifact_key(path), data, mode), data, mode)
            for path, (data, mode) in artifacts.items()
        }
        record = {
            'version': 2, 'target': identity(os.fstat(target)),
            'jobs': {name: encode_job(inode, data)
                     for name, (inode, data) in entries.items()},
            'artifacts': {path: encode_artifact(inode, data, mode)
                          for path, (inode, data, mode) in artifact_entries.items()},
            'previous': None,
        }
        batch = {'version': 2, 'record': record, 'jobs': entries,
                 'artifacts': artifact_entries, 'previous': None,
                 'phases': {'ready'}, 'upgrading': False}
    write_new(backup, 'backup.json', json.dumps(record, sort_keys=True).encode('ascii') + b'\n')
    os.fsync(backup)
    mark(backup, 'ready')
    return backup, batch


def batch_live_status(stack, home_fd, target, backup, batch):
    status = {'jobs': {}, 'artifacts': {}}
    for name, entry in batch['jobs'].items():
        status['jobs'][name] = inspect_job(target, backup, name, entry, batch['phases'])
    if batch['artifacts']:
        anchors = directory(stack, backup, ARTIFACTS, private=True)
        for path, entry in batch['artifacts'].items():
            status['artifacts'][path] = inspect_artifact(
                stack, home_fd, anchors, path, entry, batch['phases'])
    else:
        require(batch['version'] == 1 or ARTIFACTS not in os.listdir(backup)
                or not os.listdir(directory(stack, backup, ARTIFACTS, private=True)),
                'unexpected artifact anchors')
    return status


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
            batch = read_batch(stack, backup, target)
            entries = batch['jobs']
            if batch['upgrading']:
                return {'status': 'interrupted', 'jobs': sorted(entries), 'live_jobs': []}
            try:
                status = batch_live_status(stack, home_fd, target, backup, batch)
                if batch['previous'] is not None:
                    inspect_previous(stack, backup, batch['previous'])
            except (OSError, ValueError, RecursionError):
                return {'status': 'drift', 'jobs': sorted(entries), 'live_jobs': []}
            live = sorted(name for name, present in status['jobs'].items() if present)
            phases = batch['phases']
            if 'rolled-back' in phases:
                state = 'rolled-back'
            elif 'rollback' in phases:
                state = 'interrupted'
            elif 'applied' in phases:
                state = 'applied'
            elif live or any(status['artifacts'].values()):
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
            payloads, artifacts = read_stage_batch(stack, stage)
            for name in payloads:
                require(file_at(target, name, JOB_LIMIT, optional=True) is None,
                        f'unmanaged destination already exists: {name}')
            for path in artifacts:
                parent = artifact_parent(stack, home_fd, path)
                if parent is not None:
                    require(file_at(parent, path.split('/')[-1], ARTIFACT_LIMIT, optional=True)
                            is None, f'unmanaged artifact already exists: {path}')
            units = list(payloads) + list(artifacts)
            if mode == 'preview':
                return 'Would provision: ' + ', '.join(units)
            if library is None:
                library = make_directory(stack, home_fd, 'Library')
            if target is None:
                target = make_directory(stack, library, 'LaunchAgents')
            backup, batch = start_backup(stack, target, home_fd, payloads, artifacts)
        else:
            batch = read_batch(stack, backup, target)
            require(not batch['upgrading'], 'upgrade interrupted; use service_lifecycle.py recover')
            if stage is not None:
                staged_jobs, staged_artifacts = read_stage_batch(stack, stage)
                require(staged_jobs == {name: data for name, (_, data) in batch['jobs'].items()}
                        and staged_artifacts == {path: (data, mode)
                                                for path, (_, data, mode)
                                                in batch['artifacts'].items()},
                        'stage does not match retained backup')
        phases = batch['phases']
        raw_status = batch_live_status(stack, home_fd, target, backup, batch)
        status = {**raw_status['jobs'], **raw_status['artifacts']}
        units = list(batch['jobs']) + list(batch['artifacts'])
        if 'rolled-back' in phases:
            require(mode != 'apply', 'batch was rolled back; archive the backup before a new apply')
            return 'Batch already rolled back.'
        if mode == 'preview':
            if 'rollback' in phases:
                remaining = [unit for unit, live in status.items() if live]
                return 'Rollback interrupted; rerun --rollback. Remaining: ' + (', '.join(remaining) or 'none')
            pending = [unit for unit, live in status.items() if not live]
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
        anchors = batch['artifacts'] and directory(stack, backup, ARTIFACTS, private=True)
        for name, entry in batch['jobs'].items():
            live = inspect_job(target, backup, name, entry, phases)
            if mode == 'rollback' and live:
                os.unlink(name, dir_fd=target)
            elif mode == 'apply' and not live:
                # Publish without clobbering. Keep the anchor to pin the inode;
                # backup.json holds an independent copy of the original bytes.
                os.link(name, name, src_dir_fd=backup, dst_dir_fd=target, follow_symlinks=False)
        for path, entry in batch['artifacts'].items():
            live = inspect_artifact(stack, home_fd, anchors, path, entry, phases)
            if mode == 'rollback' and live:
                parent = artifact_parent(stack, home_fd, path)
                os.unlink(path.split('/')[-1], dir_fd=parent)
                os.fsync(parent)
            elif mode == 'apply' and not live:
                parent = artifact_parent(stack, home_fd, path, create=True)
                os.link(artifact_key(path), path.split('/')[-1],
                        src_dir_fd=anchors, dst_dir_fd=parent, follow_symlinks=False)
                os.fsync(parent)
        os.fsync(target)
        final = batch_live_status(stack, home_fd, target, backup, batch)
        for section in ('jobs', 'artifacts'):
            for unit, live in final[section].items():
                require(live == (mode == 'apply'), f'unexpected final state: {unit}')
        mark(backup, 'rolled-back' if mode == 'rollback' else 'applied')
        return f'{"Rolled back" if mode == "rollback" else "Provisioned"} batch: ' + ', '.join(units)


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
