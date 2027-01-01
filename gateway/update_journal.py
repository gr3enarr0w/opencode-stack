#!/usr/bin/env python3
"""Opt-in resumable journal for coordinating one managed update across hosts.

The existing gateway primitives preview, provision, recover and downgrade a
single host.  This module composes them behind an explicit shared release plan
and deployment journal.  It never activates itself, contacts a network, reads
credentials or invokes a real launchctl: callers supply host homes, stages and
launchctl- or systemd-compatible transports.  Linux hosts may use the narrow
``linux_services`` lifecycle and optional explicit ``ssh_stage`` staging; both
still require caller-supplied managers/transports and never perform live SSH or
systemd work implicitly.

The workflow is preview-first:

    plan = update_journal.build_plan(deployment, hosts)
    update_journal.write_plan(deployment_dir, plan)
    update_journal.preview(deployment_dir, runtimes)
    update_journal.apply(deployment_dir, runtimes)
    update_journal.resume(deployment_dir, runtimes, apply=True)
    update_journal.rollback(deployment_dir, runtimes, apply=True)

Only explicit ``apply=True`` paths mutate host state or the deployment journal.
"""

import argparse
from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import stat
import subprocess
import sys

import forge_system_service
import install_plan
import linux_services
import managed_jobs
import service_lifecycle
import setup_service
import ssh_stage


PLAN_NAME = 'plan.json'
JOURNAL_NAME = 'journal.json'
PLAN_VERSION = 1
JOURNAL_VERSION = 1
PLAN_LIMIT = 1_000_000
JOURNAL_LIMIT = 4 * 1024 * 1024
FILE_LIMIT = 10_000_000
STAGE_COMPONENT = 'managed_jobs'
LINUX_COMPONENT = 'linux_services'
SSH_COMPONENT = 'ssh_stage'
LINUX_UNIT_DIRECTORY = '/'.join(linux_services.UNIT_DIRECTORY)
DIGEST = re.compile(r'^[0-9a-f]{64}$')
NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
PHASES = (
    'prepared', 'staged', 'switching', 'completed', 'failed', 'interrupted',
    'rolled-back',
)
HOST_STATUSES = ('pending', 'staged', 'switching', 'switched', 'failed', 'rolled-back')
INPUT_STATUSES = (
    'absent', 'applied', 'rolled-back', 'unmanaged', 'interrupted', 'drift', 'unverified',
)


class UpdateJournalError(ValueError):
    """A diagnostic safe to print without secret values."""

    def __init__(self, message, failure=None):
        super().__init__(message)
        self.failure = failure


def _require(condition, message):
    if not condition:
        raise UpdateJournalError(message)


def _canonical(value):
    try:
        return json.dumps(
            value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False,
        ).encode('ascii')
    except (TypeError, ValueError):
        raise UpdateJournalError('value must contain finite JSON-compatible data') from None


def _digest(value):
    return sha256(_canonical(value)).hexdigest()


def _valid_name(value):
    return isinstance(value, str) and bool(NAME.fullmatch(value))


def _valid_text(value):
    return (isinstance(value, str) and value and len(value) <= 512
            and all(ord(ch) >= 32 for ch in value))


def resolve_revision(components):
    """Derive one immutable release revision from component desired identities."""
    _require(isinstance(components, dict) and components, 'release components must be nonempty')
    selected = {}
    for name, entry in sorted(components.items()):
        _require(_valid_name(name), 'invalid component name')
        _require(isinstance(entry, dict) and 'desired' in entry and 'integrity' in entry,
                 f'invalid component entry: {name}')
        desired, integrity = entry['desired'], entry['integrity']
        _require(_valid_text(desired), f'invalid desired revision: {name}')
        _require(isinstance(integrity, str) and bool(DIGEST.fullmatch(integrity)),
                 f'invalid integrity digest: {name}')
        selected[name] = {'desired': desired, 'integrity': integrity}
    return _digest({'version': PLAN_VERSION, 'components': selected})


def validate_plan(plan):
    """Validate a shared plan and recompute its immutable release revision."""
    _require(isinstance(plan, dict)
             and set(plan) == {'version', 'deployment', 'revision', 'hosts'},
             'invalid release plan')
    _require(type(plan['version']) is int and plan['version'] == PLAN_VERSION,
             'unsupported release plan version')
    _require(_valid_name(plan['deployment']), 'invalid deployment identity')
    _require(isinstance(plan['hosts'], dict) and plan['hosts'],
             'release plan must contain hosts')
    hosts = plan['hosts']
    shared = {}
    for host_name, host in hosts.items():
        _require(_valid_name(host_name), 'invalid host name')
        _require(isinstance(host, dict) and set(host) == {'domain', 'components'},
                 f'invalid host entry: {host_name}')
        _require(_valid_text(host['domain']), f'invalid domain for host: {host_name}')
        components = host['components']
        _require(isinstance(components, dict) and components,
                 f'host has no components: {host_name}')
        desired_map = {}
        for component, entry in components.items():
            _require(_valid_name(component), f'invalid component name on {host_name}')
            _require(isinstance(entry, dict)
                     and set(entry) == {'previous', 'desired', 'integrity'},
                     f'invalid component entry: {host_name}/{component}')
            previous, desired, integrity = (
                entry['previous'], entry['desired'], entry['integrity'])
            _require(_valid_text(previous), f'invalid previous revision: {host_name}/{component}')
            _require(_valid_text(desired), f'invalid desired revision: {host_name}/{component}')
            _require(isinstance(integrity, str) and bool(DIGEST.fullmatch(integrity)),
                     f'invalid integrity digest: {host_name}/{component}')
            desired_map[component] = {'desired': desired, 'integrity': integrity}
        for component, entry in desired_map.items():
            if component in shared:
                _require(shared[component] == entry,
                         'hosts disagree on desired component revisions or integrity')
            else:
                shared[component] = entry
    expected = resolve_revision(shared)
    _require(isinstance(plan['revision'], str) and plan['revision'] == expected,
             'release plan revision does not match its components')
    return plan


def plan_id(plan):
    validate_plan(plan)
    return _digest(plan)


def build_plan(deployment, hosts):
    """Create a deterministic plan recording each host's previous and desired revisions."""
    _require(_valid_name(deployment), 'invalid deployment identity')
    _require(isinstance(hosts, dict) and hosts, 'plan requires at least one host')
    normalized = {}
    shared = {}
    for host_name, spec in sorted(hosts.items()):
        _require(_valid_name(host_name), 'invalid host name')
        _require(isinstance(spec, dict) and set(spec) == {'domain', 'components'},
                 f'invalid host specification: {host_name}')
        _require(_valid_text(spec['domain']), f'invalid domain for host: {host_name}')
        components = spec['components']
        _require(isinstance(components, dict) and components,
                 f'host has no components: {host_name}')
        normalized_components = {}
        desired_map = {}
        for component, entry in sorted(components.items()):
            _require(_valid_name(component), 'invalid component name')
            _require(isinstance(entry, dict)
                     and set(entry) == {'previous', 'desired', 'integrity'},
                     f'invalid component entry: {host_name}/{component}')
            previous, desired, integrity = (
                entry['previous'], entry['desired'], entry['integrity'])
            _require(_valid_text(previous), f'invalid previous revision: {host_name}/{component}')
            _require(_valid_text(desired), f'invalid desired revision: {host_name}/{component}')
            _require(isinstance(integrity, str) and bool(DIGEST.fullmatch(integrity)),
                     f'invalid integrity digest: {host_name}/{component}')
            normalized_components[component] = {
                'previous': previous, 'desired': desired, 'integrity': integrity,
            }
            desired_map[component] = {'desired': desired, 'integrity': integrity}
        for component, entry in desired_map.items():
            if component in shared:
                _require(shared[component] == entry,
                         'hosts disagree on desired component revisions or integrity')
            else:
                shared[component] = entry
        normalized[host_name] = {'domain': spec['domain'], 'components': normalized_components}
    return validate_plan({
        'version': PLAN_VERSION,
        'deployment': deployment,
        'revision': resolve_revision(shared),
        'hosts': normalized,
    })


def _linux_stage_snapshot(stage):
    with ExitStack() as stack:
        parent = managed_jobs.absolute_directory(stack, stage.parent)
        manifest_name = stage.name + '.ownership.json'
        raw = managed_jobs.private_file(parent, manifest_name, linux_services.RECORD_LIMIT)
        record = managed_jobs.read_json(raw)
        _require(isinstance(record, dict)
                 and set(record) in (
                     {'version', 'plan_digest', 'units'},
                     {'version', 'plan_digest', 'release_revision', 'units'},
                 )
                 and type(record['version']) is int and record['version'] == 1,
                 'invalid Linux staging manifest')
        plan_digest = record['plan_digest']
        units = record['units']
        _require(isinstance(plan_digest, str) and bool(DIGEST.fullmatch(plan_digest)),
                 'invalid Linux staging plan digest')
        release_revision = record.get('release_revision')
        if release_revision is not None:
            _require(_valid_text(release_revision), 'invalid Linux staging release revision')
        _require(isinstance(units, dict) and units, 'invalid Linux staging manifest')
        fd = managed_jobs.directory(stack, parent, stage.name, private=True)
        _require(set(os.listdir(fd)) == set(units),
                 'Linux staging directory differs from manifest')
        hashes = {}
        for name, digest in sorted(units.items()):
            _require(isinstance(name, str) and name in linux_services.UNIT_BY_NAME,
                     f'unknown managed unit name: {name}')
            _require(isinstance(digest, str) and bool(DIGEST.fullmatch(digest)),
                     f'invalid staged unit digest: {name}')
            data = managed_jobs.private_file(fd, name, linux_services.UNIT_LIMIT)
            _require(sha256(data).hexdigest() == digest, f'staged unit differs: {name}')
            linux_services.validate_unit(name, data, plan_digest)
            hashes[name] = digest
    snapshot = {
        'linux_units': hashes,
        'plan_digest': plan_digest,
        'manifest_sha256': sha256(raw).hexdigest(),
        'manifest_size': len(raw),
    }
    if release_revision is not None:
        snapshot['release_revision'] = release_revision
    return snapshot, _digest({'version': PLAN_VERSION, **snapshot})


def _stage_snapshot(stage):
    stage = Path(stage)
    _require(isinstance(stage, Path) and stage.is_absolute() and '..' not in stage.parts,
             'stage must be an absolute path without parent traversal')
    with ExitStack() as stack:
        parent = managed_jobs.absolute_directory(stack, stage.parent)
        manifest = managed_jobs.file_at(
            parent, stage.name + '.ownership.json', managed_jobs.RECORD_LIMIT, optional=True)
    if manifest is not None:
        try:
            record = managed_jobs.read_json(manifest[1])
        except (ValueError, TypeError, RecursionError):
            record = None
        if isinstance(record, dict) and set(record) in (
                {'version', 'plan_digest', 'units'},
                {'version', 'plan_digest', 'release_revision', 'units'}):
            return _linux_stage_snapshot(stage)
    with ExitStack() as stack:
        jobs, artifacts = managed_jobs.read_stage_batch(stack, stage)
    snapshot = {
        'jobs': {name: sha256(data).hexdigest() for name, data in sorted(jobs.items())},
        'artifacts': {
            path: {'sha256': sha256(data).hexdigest(), 'mode': mode}
            for path, (data, mode) in sorted(artifacts.items())
        },
    }
    return snapshot, _digest({'version': PLAN_VERSION, **snapshot})


LINUX_LIFECYCLE_FILES = frozenset(f'{name}.py' for name in (
    'install_inventory', 'managed_jobs', 'service_lifecycle', 'preview_install',
    'install_plan', 'linux_services',
)) | {'run-service.sh'}


def _with_ssh_lifecycle(stage, snapshot):
    """Read the fixed bundle without modifying the stage during preview."""
    _require('linux_units' in snapshot, 'SSH lifecycle bundle requires a Linux stage')
    stage = Path(stage)
    with ExitStack() as stack:
        parent = managed_jobs.absolute_directory(stack, stage.parent)
        bundle = managed_jobs.directory(stack, parent, 'lifecycle', private=True)
        _require(set(os.listdir(bundle)) == LINUX_LIFECYCLE_FILES,
                 'SSH lifecycle bundle differs from the approved module set')
        files = {}
        for name in sorted(LINUX_LIFECYCLE_FILES):
            data = managed_jobs.private_file(bundle, name, FILE_LIMIT)
            files['lifecycle/' + name] = {
                'sha256': sha256(data).hexdigest(), 'mode': 0o600, 'size': len(data),
            }
        units = managed_jobs.directory(stack, parent, stage.name, private=True)
        manifest_path = stage.name + '.ownership.json'
        staged = {manifest_path: {
            'sha256': snapshot['manifest_sha256'],
            'mode': 0o600, 'size': snapshot['manifest_size'],
        }}
        unit_ports = {}
        unit_launchers = {}
        for name, digest in sorted(snapshot['linux_units'].items()):
            data = managed_jobs.private_file(units, name, linux_services.UNIT_LIMIT)
            _require(sha256(data).hexdigest() == digest,
                     f'staged unit changed while preparing SSH lifecycle: {name}')
            unit_ports[name] = linux_services.unit_listen_port(name, data)
            unit_launchers[name] = linux_services.unit_launcher_path(data)
            staged[stage.name + '/' + name] = {
                'sha256': digest, 'mode': 0o600, 'size': len(data),
            }
    _require(len(set(unit_ports.values())) == len(unit_ports),
             'staged managed units share a loopback port')
    return {**snapshot, 'unit_ports': unit_ports, 'unit_launchers': unit_launchers, 'lifecycle_files': files, 'ssh_stage_files': {**staged, **files}}


def _system_stage_snapshot(stage):
    with ExitStack() as stack:
        parent = managed_jobs.absolute_directory(stack, stage.parent)
        raw = managed_jobs.private_file(parent, stage.name, JOURNAL_LIMIT)
    approval = forge_system_service.validate_approval(forge_system_service.load(raw))
    return {'system_service': approval, 'plan_digest': forge_system_service.digest(approval['desired']),
            'release_revision': approval['release_revision']}


def stage_integrity(stage, revision=None, *, ssh_lifecycle=False, system_service=False):
    """Verify the stage and bind a release revision and optional SSH lifecycle."""
    if system_service:
        _require(not ssh_lifecycle, 'Select one Forge lifecycle.')
        snapshot = _system_stage_snapshot(Path(stage))
        _require(revision is None or revision == snapshot['release_revision'],
                 'Forge approval has a different release revision.')
        revision = snapshot['release_revision']
    else:
        snapshot, _ = _stage_snapshot(stage)
        if ssh_lifecycle:
            snapshot = _with_ssh_lifecycle(stage, snapshot)
    if revision is not None:
        _require(_valid_text(revision), 'invalid stage release revision')
    return _stage_bound_integrity(snapshot, revision)


def _verify_bundle_commit(gateway, revision, files):
    """Bind descriptor-read bundle bytes to blobs in the requested Git commit."""
    source = Path(gateway)
    _require(source.is_absolute() and '..' not in source.parts and not source.is_symlink(),
             'lifecycle source must be an absolute checkout gateway')
    try:
        source = source.resolve(strict=True)
    except OSError:
        raise UpdateJournalError('lifecycle source is unavailable') from None
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith('GIT_')}
    environment['GIT_NO_REPLACE_OBJECTS'] = '1'

    def git(*args):
        try:
            result = subprocess.run(['git', '-C', str(source), '--no-replace-objects', *args],
                                    env=environment, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError):
            raise UpdateJournalError('cannot verify lifecycle release commit') from None
        _require(result.returncode == 0, 'cannot verify lifecycle release commit')
        return result.stdout

    try:
        root = Path(os.fsdecode(git('rev-parse', '--show-toplevel')).strip()).resolve(strict=True)
    except (OSError, ValueError):
        raise UpdateJournalError('cannot verify lifecycle checkout root') from None
    _require(source == root / 'gateway', 'lifecycle source must be the checkout gateway')
    actual = git('rev-parse', '--verify', revision + '^{commit}').decode('ascii').strip()
    _require(actual == revision, 'lifecycle release is not the requested commit')
    for name, content in sorted(files.items()):
        blob = git('cat-file', 'blob', revision + ':gateway/' + name)
        _require(blob == content, f'lifecycle source differs from requested commit: {name}')


def prepare_ssh_lifecycle(stage, gateway, revision):
    """Create a private, immutable-input bundle before release approval."""
    from remote_linux_runtime import build_bundle

    _require(isinstance(revision, str) and bool(re.fullmatch(r'[0-9a-f]{40}', revision)),
             'SSH lifecycle requires a full Git release revision')
    stage = Path(stage)
    snapshot, _ = _stage_snapshot(stage)
    _require('linux_units' in snapshot, 'SSH lifecycle bundle requires a Linux stage')
    _require(snapshot.get('release_revision') in (None, revision),
             'Linux stage does not match the requested release')
    bundle = build_bundle(gateway)
    files = bundle['files']
    _require(set(files) == LINUX_LIFECYCLE_FILES, 'invalid SSH lifecycle module set')
    _verify_bundle_commit(gateway, revision, files)
    with ExitStack() as stack:
        parent = managed_jobs.absolute_directory(stack, stage.parent)
        destination = managed_jobs.make_directory(stack, parent, 'lifecycle')
        created = []
        try:
            for name in sorted(files):
                managed_jobs.write_new(destination, name, files[name])
                created.append(name)
            os.fsync(destination)
        except BaseException:
            for name in created:
                os.unlink(name, dir_fd=destination)
            os.rmdir('lifecycle', dir_fd=parent)
            raise
    return {
        'status': 'prepared', 'release_revision': revision,
        'integrity': stage_integrity(stage, revision, ssh_lifecycle=True),
    }


def _private_json(fd, name, limit):
    return managed_jobs.read_json(managed_jobs.private_file(fd, name, limit))


def _write_new_json(fd, name, value):
    managed_jobs.write_new(fd, name, _canonical(value) + b'\n')
    os.fsync(fd)


def _replace_json(fd, name, value):
    scratch = name + '.' + token_hex(8) + '.tmp'
    managed_jobs.write_new(fd, scratch, _canonical(value) + b'\n')
    try:
        os.replace(scratch, name, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        try:
            os.unlink(scratch, dir_fd=fd)
        except OSError:
            pass
        raise
    os.fsync(fd)


def _load_plan_fd(fd):
    if managed_jobs.file_at(fd, PLAN_NAME, PLAN_LIMIT, optional=True) is None:
        raise UpdateJournalError('release plan is missing')
    return validate_plan(_private_json(fd, PLAN_NAME, PLAN_LIMIT))


def read_plan(directory):
    """Read and validate the immutable plan stored in a deployment directory."""
    with ExitStack() as stack:
        fd = managed_jobs.absolute_directory(stack, Path(directory))
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return _load_plan_fd(fd)


def write_plan(directory, plan):
    """Store a plan once; writing an identical plan is a no-op, a different one is refused."""
    validate_plan(plan)
    with ExitStack() as stack:
        fd = managed_jobs.absolute_directory(stack, Path(directory))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if managed_jobs.file_at(fd, PLAN_NAME, PLAN_LIMIT, optional=True) is not None:
            existing = _private_json(fd, PLAN_NAME, PLAN_LIMIT)
            _require(_canonical(existing) == _canonical(plan),
                     'release plan is immutable; existing plan differs')
            return plan_id(plan)
        _write_new_json(fd, PLAN_NAME, plan)
        return plan_id(plan)


def _file_digest(home, relative):
    parts = relative.split('/')
    _require(all(part not in ('', '.', '..') for part in parts), 'invalid host path')
    try:
        with ExitStack() as stack:
            parent = managed_jobs.absolute_directory(stack, home)
            for part in parts[:-1]:
                parent = managed_jobs.directory(stack, parent, part, optional=True)
                if parent is None:
                    return None
            item = managed_jobs.file_at(parent, parts[-1], FILE_LIMIT, optional=True)
            if item is None:
                return None
            info, data = item
            return {'sha256': sha256(data).hexdigest(), 'mode': stat.S_IMODE(info.st_mode)}
    except FileNotFoundError:
        return None


def _observe_host(home, domain, snapshot=None, file_paths=None):
    batch = managed_jobs.inspect_batch(home)
    lifecycle = service_lifecycle.inspect_lifecycle(home, domain)
    inputs = setup_service.inspect_inputs(home)
    paths = set()
    if snapshot is not None:
        names = set(batch.get('jobs', [])) | set(snapshot['jobs'])
        paths.update('Library/LaunchAgents/' + name for name in names)
        paths.update(snapshot['artifacts'])
    else:
        paths.update(file_paths or ())
        paths.update('Library/LaunchAgents/' + name for name in batch.get('jobs', []))
    files = {relative: _file_digest(home, relative) for relative in sorted(paths)}
    return {
        'managed': batch,
        'lifecycle': lifecycle,
        'inputs': inputs,
        'files': files,
    }


def _observe_linux_host(runtime, snapshot=None, file_paths=None):
    if runtime.get('ssh') is not None:
        result = runtime['remote_lifecycle'](
            'observe', snapshot=snapshot, file_paths=tuple(file_paths or ()))
        paths = (set(_linux_expected_files(snapshot)) if snapshot is not None
                 else set(file_paths or ()))
        _require(isinstance(result, dict) and set(result) == {'linux', 'files'}
                 and isinstance(result['linux'], dict)
                 and isinstance(result['files'], dict) and set(result['files']) == paths,
                 'invalid remote lifecycle observation')
        summary = result['linux']
        _require(set(summary) == {'status', 'blocked', 'conflict_codes', 'active',
                                  'healthy', 'managed', 'units'}
                 and isinstance(summary['status'], str)
                 and all(type(summary[key]) is bool for key in ('blocked', 'active', 'healthy'))
                 and isinstance(summary['conflict_codes'], list)
                 and all(isinstance(code, str) for code in summary['conflict_codes'])
                 and (summary['managed'] is None or isinstance(summary['managed'], dict))
                 and isinstance(summary['units'], dict),
                 'invalid remote lifecycle observation')
        for entry in result['files'].values():
            _require(entry is None or (isinstance(entry, dict)
                     and set(entry) == {'sha256', 'mode'}
                     and isinstance(entry['sha256'], str)
                     and DIGEST.fullmatch(entry['sha256'])
                     and type(entry['mode']) is int and 0 <= entry['mode'] <= 0o7777),
                     'invalid remote lifecycle file observation')
        return result
    report = linux_services.status(
        runtime['placement'], runtime['home'], manager=runtime['manager'],
        credential_check=runtime['credential_check'], check_local=runtime['check_local'],
        allow_upgrade=True)
    if snapshot is not None:
        paths = sorted(
            f'{LINUX_UNIT_DIRECTORY}/{name}' for name in snapshot['linux_units'])
    else:
        paths = sorted(file_paths or ())
    files = {relative: _file_digest(runtime['home'], relative) for relative in paths}
    units = {
        unit['name']: {
            'manager_state': unit['manager_state'],
            'owned': bool(unit['owned']),
        }
        for unit in report.get('units', [])
    }
    return {
        'linux': {
            'status': report['status'],
            'blocked': bool(report['blocked']),
            'conflict_codes': sorted(report['conflict_codes']),
            'active': bool(report['active']),
            'healthy': bool(report['healthy']),
            'managed': report['managed'],
            'units': units,
        },
        'files': files,
    }


def _observe_runtime(runtime, snapshot=None, file_paths=None):
    if runtime['kind'] == 'linux_services':
        return _observe_linux_host(runtime, snapshot=snapshot, file_paths=file_paths)
    return _observe_host(
        runtime['home'], runtime['launchctl'].domain,
        snapshot=snapshot, file_paths=file_paths)


def _input_status_ok(observation):
    return observation['inputs'].get('status') in ('absent', 'applied', 'rolled-back')


def _require_before_valid(observation, host_name, runtime, plan=None):
    supported_kind = ('linux_services' if runtime['kind'] == 'linux_services'
                      else 'managed_jobs')
    component_name = (LINUX_COMPONENT if supported_kind == 'linux_services'
                      else STAGE_COMPONENT)
    component = (plan['hosts'][host_name]['components'].get(component_name)
                 if isinstance(plan, dict) else None)
    expected = component.get('previous') if isinstance(component, dict) else None
    if runtime['kind'] == 'linux_services':
        summary = observation['linux']
        managed = summary.get('managed')
        if expected is not None and expected != 'absent':
            observed = (managed.get('release_revision')
                        if isinstance(managed, dict) else 'absent')
            if observed != expected:
                raise UpdateJournalError(
                    f'host {host_name} component {LINUX_COMPONENT} baseline revision '
                    f'mismatch: expected {expected}, observed {observed}')
            _require(not summary['blocked'] and summary['status'] == 'active'
                     and summary.get('active') and summary.get('healthy')
                     and isinstance(managed, dict)
                     and managed.get('phase') == 'applied'
                     and managed.get('active') is True
                     and not managed.get('pending'),
                     f'host {host_name} Linux managed units are not active and verified '
                     'for installed-to-installed upgrade')
            return
        if managed is not None:
            observed = (managed.get('release_revision')
                        if isinstance(managed, dict) else 'installed')
            raise UpdateJournalError(
                f'host {host_name} component {LINUX_COMPONENT} baseline revision '
                f'mismatch: expected absent, observed {observed}')
        _require(summary['status'] == 'absent' and not summary['blocked'],
                 f'host {host_name} Linux managed units are not absent')
        _require(all(entry is None for entry in observation['files'].values()),
                 f'host {host_name} has unexpected managed unit files')
        return
    _require(observation['managed'].get('status') == 'applied',
             f'host {host_name} managed jobs are not applied and verified')
    _require(observation['lifecycle'] == {'status': 'valid', 'active': True, 'pending': []},
             f'host {host_name} lifecycle is not active and valid')
    _require(_input_status_ok(observation),
             f'host {host_name} private service inputs are not verified')


def _linux_expected_files(snapshot):
    if 'system_service' in snapshot:
        return {name: {'sha256': digest, 'mode': 0o644}
                for name, digest in snapshot['system_service']['desired'].items()}
    return {
        f'{LINUX_UNIT_DIRECTORY}/{name}': {'sha256': digest, 'mode': 0o600}
        for name, digest in snapshot['linux_units'].items()
    }


def _linux_matches_desired(observation, snapshot):
    summary = observation.get('linux')
    if not isinstance(summary, dict):
        return False
    if (summary.get('blocked') or summary.get('status') != 'active'
            or not summary.get('active') or not summary.get('healthy')):
        return False
    managed = summary.get('managed') or {}
    if (managed.get('phase') != 'applied' or managed.get('active') is not True
            or managed.get('pending')):
        return False
    if managed.get('plan_digest') != snapshot['plan_digest']:
        return False
    if (snapshot.get('release_revision') is not None
            and managed.get('release_revision') != snapshot['release_revision']):
        return False
    if 'system_service' in snapshot:
        return (summary.get('units') == {
                    forge_system_service.UNIT: {'owned': True, 'manager_state': 'active'}}
                and observation['files'] == _linux_expected_files(snapshot))
    if set(summary.get('units', {})) != set(snapshot['linux_units']):
        return False
    expected = _linux_expected_files(snapshot)
    for name in snapshot['linux_units']:
        unit = summary['units'].get(name, {})
        if not unit.get('owned') or unit.get('manager_state') != 'active':
            return False
        relative = f'{LINUX_UNIT_DIRECTORY}/{name}'
        if observation['files'].get(relative) != expected[relative]:
            return False
    return True


def _linux_matches_before(observation, before):
    summary = observation.get('linux')
    previous = before.get('linux')
    if not isinstance(summary, dict) or not isinstance(previous, dict):
        return False
    if summary.get('blocked'):
        return False
    if previous.get('status') == 'absent' and previous.get('managed') is None:
        if (summary.get('status') not in ('absent', 'rolled-back')
                or summary.get('active') or summary.get('healthy')):
            return False
        previous_units = previous.get('units')
        units = summary.get('units')
        if (not isinstance(previous_units, dict) or not isinstance(units, dict)
                or set(units) != set(previous_units)):
            return False
        if any(entry is not None for entry in observation.get('files', {}).values()):
            return False
        for unit in units.values():
            if unit.get('owned') or unit.get('manager_state') != 'inactive':
                return False
        return True
    return observation == before


def _linux_activation_ready(observation, snapshot):
    if 'system_service' in snapshot:
        return _linux_matches_desired(observation, snapshot)
    summary = observation.get('linux')
    if not isinstance(summary, dict) or summary.get('blocked'):
        return False
    managed = summary.get('managed')
    if not isinstance(managed, dict):
        return False
    if (managed.get('phase') != 'applied' or managed.get('pending')
            or managed.get('plan_digest') != snapshot['plan_digest']):
        return False
    if (snapshot.get('release_revision') is not None
            and managed.get('release_revision') != snapshot['release_revision']):
        return False
    units = summary.get('units')
    if not isinstance(units, dict) or set(units) != set(snapshot['linux_units']):
        return False
    expected = _linux_expected_files(snapshot)
    for name in snapshot['linux_units']:
        unit = units.get(name) or {}
        if not unit.get('owned') or unit.get('manager_state') not in (
                'active', 'inactive', 'failed'):
            return False
        relative = f'{LINUX_UNIT_DIRECTORY}/{name}'
        if observation.get('files', {}).get(relative) != expected[relative]:
            return False
    return True


def _linux_has_pending(observation):
    summary = observation.get('linux')
    if not isinstance(summary, dict) or summary.get('blocked'):
        return False
    managed = summary.get('managed')
    plan_digest = managed.get('plan_digest') if isinstance(managed, dict) else None
    return (
        isinstance(managed, dict)
        and isinstance(plan_digest, str) and bool(DIGEST.fullmatch(plan_digest))
        and managed.get('phase') == 'applied'
        and bool(managed.get('pending'))
    )


def _linux_recoverable(observation, snapshot, before=None):
    summary = observation.get('linux')
    if not isinstance(summary, dict) or summary.get('blocked'):
        return False
    managed = summary.get('managed')
    if not isinstance(managed, dict):
        return False
    digest = managed.get('plan_digest')
    allowed = {snapshot['plan_digest']}
    previous = (before or {}).get('linux', {}).get('managed')
    if isinstance(previous, dict) and isinstance(previous.get('plan_digest'), str):
        allowed.add(previous['plan_digest'])
    if digest not in allowed:
        return False
    if managed.get('phase') == 'upgrading':
        return True
    return (managed.get('phase') == 'applied' and bool(managed.get('pending')))


def _linux_cleanup_ready(observation):
    summary = observation.get('linux')
    if not isinstance(summary, dict) or summary.get('blocked'):
        return False
    managed = summary.get('managed')
    if not isinstance(managed, dict):
        return False
    phase = managed.get('phase')
    plan_digest = managed.get('plan_digest')
    if (not isinstance(plan_digest, str) or not DIGEST.fullmatch(plan_digest)
            or phase not in ('applied', 'rollback') or managed.get('pending')):
        return False
    units = summary.get('units')
    files = observation.get('files')
    if (not isinstance(units, dict) or not units or not isinstance(files, dict)
            or set(files) != {
                f'{LINUX_UNIT_DIRECTORY}/{name}' for name in units
            }):
        return False
    if phase == 'applied':
        if any(entry is None for entry in files.values()):
            return False
        return all(
            unit.get('owned')
            and unit.get('manager_state') in ('active', 'inactive', 'failed')
            for unit in units.values()
        )
    if managed.get('active'):
        return False
    for name, unit in units.items():
        relative = f'{LINUX_UNIT_DIRECTORY}/{name}'
        entry = files.get(relative)
        if unit.get('manager_state') != 'inactive':
            return False
        if entry is None:
            if unit.get('owned'):
                return False
        elif not unit.get('owned'):
            return False
    return True


def _linux_switched_active(observation):
    summary = observation.get('linux')
    if not isinstance(summary, dict) or summary.get('blocked'):
        return False
    if (summary.get('status') != 'active' or not summary.get('active')
            or not summary.get('healthy')):
        return False
    managed = summary.get('managed')
    if not isinstance(managed, dict):
        return False
    plan_digest = managed.get('plan_digest')
    if (not isinstance(plan_digest, str) or not DIGEST.fullmatch(plan_digest)
            or managed.get('phase') != 'applied' or managed.get('active') is not True
            or managed.get('pending')):
        return False
    units = summary.get('units')
    files = observation.get('files')
    if (not isinstance(units, dict) or not units or not isinstance(files, dict)
            or set(files) != {
                f'{LINUX_UNIT_DIRECTORY}/{name}' for name in units
            }
            or any(entry is None for entry in files.values())):
        return False
    return all(
        unit.get('owned') and unit.get('manager_state') == 'active'
        for unit in units.values()
    )


def _matches_before(observation, before):
    if 'linux' in before:
        return _linux_matches_before(observation, before)
    return observation == before


def _matches_desired(observation, snapshot):
    if 'linux_units' in snapshot or 'system_service' in snapshot:
        return _linux_matches_desired(observation, snapshot)
    if observation['managed'].get('status') != 'applied':
        return False
    names = sorted(snapshot['jobs'])
    if observation['managed'].get('jobs') != names:
        return False
    if observation['managed'].get('live_jobs') != names:
        return False
    if observation['lifecycle'] != {'status': 'valid', 'active': True, 'pending': []}:
        return False
    if not _input_status_ok(observation):
        return False
    for name in names:
        entry = observation['files'].get('Library/LaunchAgents/' + name)
        if entry is None or entry.get('sha256') != snapshot['jobs'][name] or entry.get('mode') != 0o600:
            return False
    for path, expected in snapshot['artifacts'].items():
        entry = observation['files'].get(path)
        if (entry is None or entry.get('sha256') != expected['sha256']
                or entry.get('mode') != expected['mode']):
            return False
    return True


def _interrupted(observation):
    if 'linux' in observation:
        summary = observation['linux']
        managed = summary.get('managed') or {}
        return summary.get('status') == 'interrupted' or bool(managed.get('pending'))
    return (observation['managed'].get('status') == 'interrupted'
            or observation['lifecycle'].get('status') == 'interrupted')


def _interrupted_consistent(observation, before, snapshot):
    if 'linux' in observation:
        summary = observation['linux']
        if summary.get('blocked'):
            return False
        managed = summary.get('managed')
        if managed is None:
            return _linux_matches_before(observation, before)
        allowed = {snapshot['plan_digest']}
        previous_managed = (before.get('linux') or {}).get('managed')
        if (isinstance(previous_managed, dict)
                and isinstance(previous_managed.get('plan_digest'), str)):
            allowed.add(previous_managed['plan_digest'])
        if managed.get('plan_digest') not in allowed:
            return False
        expected = _linux_expected_files(snapshot)
        previous_files = before.get('files') or {}
        for relative, entry in observation.get('files', {}).items():
            if entry is None:
                continue
            if entry != expected.get(relative) and entry != previous_files.get(relative):
                return False
        return True
    if observation['inputs'] != before['inputs']:
        return False
    desired_files = {}
    for name, digest in snapshot['jobs'].items():
        desired_files['Library/LaunchAgents/' + name] = {
            'sha256': digest, 'mode': 0o600,
        }
    desired_files.update(snapshot['artifacts'])
    for path in set(before['files']) | set(desired_files):
        actual = observation['files'].get(path)
        if actual is None:
            continue
        if actual == before['files'].get(path) or actual == desired_files.get(path):
            continue
        return False
    return True


def _validate_journal(journal, plan):
    _require(isinstance(journal, dict)
             and set(journal) == {
                 'version', 'deployment', 'plan', 'revision', 'phase', 'hosts', 'failure',
             },
             'invalid update journal')
    _require(type(journal['version']) is int and journal['version'] == JOURNAL_VERSION,
             'unsupported update journal version')
    _require(journal['deployment'] == plan['deployment']
             and journal['revision'] == plan['revision']
             and journal['plan'] == plan_id(plan),
             'update journal belongs to another release plan')
    _require(journal['phase'] in PHASES, 'invalid update journal phase')
    _require(isinstance(journal['hosts'], dict)
             and set(journal['hosts']) == set(plan['hosts']),
             'update journal hosts differ from release plan')
    for host_name, entry in journal['hosts'].items():
        _require(isinstance(entry, dict) and set(entry) == {'status', 'before', 'error'},
                 f'invalid host journal entry: {host_name}')
        _require(entry['status'] in HOST_STATUSES,
                 f'invalid host journal status: {host_name}')
        _require(entry['error'] is None or isinstance(entry['error'], str),
                 f'invalid host journal error: {host_name}')
        before = entry['before']
        legacy_observation = (
            isinstance(before, dict)
            and set(before) == {'managed', 'lifecycle', 'inputs', 'files'}
            and isinstance(before['managed'], dict)
            and isinstance(before['lifecycle'], dict)
            and isinstance(before['inputs'], dict)
            and isinstance(before['files'], dict))
        linux_observation = (
            isinstance(before, dict)
            and set(before) == {'linux', 'files'}
            and isinstance(before['linux'], dict)
            and isinstance(before['files'], dict))
        _require(legacy_observation or linux_observation,
                 f'invalid host observation: {host_name}')
    failure = journal['failure']
    if failure is not None:
        _require(isinstance(failure, dict)
                 and set(failure) == {'host', 'component', 'operation', 'message'}
                 and failure['host'] in plan['hosts']
                 and all(isinstance(failure[key], str) and failure[key]
                         for key in ('component', 'operation', 'message')),
                 'invalid update failure result')
    return journal


def _load_journal(fd, plan):
    if managed_jobs.file_at(fd, JOURNAL_NAME, JOURNAL_LIMIT, optional=True) is None:
        return None
    return _validate_journal(_private_json(fd, JOURNAL_NAME, JOURNAL_LIMIT), plan)


def _save_journal(fd, plan, journal):
    _validate_journal(journal, plan)
    _replace_json(fd, JOURNAL_NAME, journal)


def _validate_runtimes(plan, hosts, require_stage):
    _require(isinstance(hosts, dict) and set(hosts) == set(plan['hosts']),
             'host configuration differs from release plan')
    runtimes = {}
    for host_name in sorted(plan['hosts']):
        spec = hosts[host_name]
        _require(isinstance(spec, dict) and 'home' in spec,
                 f'invalid host runtime: {host_name}')
        kind = spec.get('kind', 'managed_jobs')
        _require(kind in ('managed_jobs', 'linux_services'),
                 f'invalid host runtime kind: {host_name}')
        home = Path(spec['home'])
        _require(home.is_absolute() and '..' not in home.parts,
                 f'invalid host home: {host_name}')
        stage = spec.get('stage')
        if stage is not None:
            stage = Path(stage)
            _require(stage.is_absolute() and '..' not in stage.parts,
                     f'invalid host stage: {host_name}')
        elif require_stage:
            raise UpdateJournalError(f'host runtime has no stage: {host_name}')
        if kind == 'linux_services':
            _require((spec.get('ssh') is not None or spec.get('manager') is not None)
                     and isinstance(spec.get('placement'), dict),
                     f'invalid host runtime: {host_name}')
            credential_check = spec.get('credential_check')
            _require(credential_check is None or callable(credential_check),
                     f'invalid host runtime: {host_name}')
            check_local = spec.get('check_local', True)
            _require(type(check_local) is bool, f'invalid host runtime: {host_name}')
            if spec.get('ssh') is not None:
                _require(isinstance(spec['ssh'], dict),
                         f'invalid SSH staging configuration: {host_name}')
                _require_remote_binding(spec, host_name)
            runtimes[host_name] = {
                'kind': kind, 'home': home, 'stage': stage,
                'manager': spec.get('manager'), 'placement': spec['placement'],
                'credential_check': credential_check, 'check_local': check_local,
                'ssh': spec.get('ssh'),
                'remote_lifecycle': spec.get('remote_lifecycle'),
            }
            continue
        _require(spec.get('ssh') is None,
                 f'SSH staging is only integrated for linux_services hosts: {host_name}')
        _require('launchctl' in spec, f'invalid host runtime: {host_name}')
        launchctl = spec['launchctl']
        _require(getattr(launchctl, 'domain', None) == plan['hosts'][host_name]['domain'],
                 f'host {host_name} launchctl domain differs from release plan')
        runtimes[host_name] = {
            'kind': kind, 'home': home, 'launchctl': launchctl, 'stage': stage,
        }
    return runtimes


def _component_revision(plan, host_name, component):
    entry = plan['hosts'][host_name]['components'].get(component)
    return entry['desired'] if isinstance(entry, dict) else None


def _stage_bound_integrity(snapshot, revision):
    content = {key: value for key, value in snapshot.items()
               if key not in ('release_revision', 'ssh_stage_files')}
    payload = {'version': PLAN_VERSION, **content}
    if revision is not None:
        payload['release_revision'] = revision
    return _digest(payload)


def _runtime_stage_snapshot(runtime):
    stage = runtime['stage']
    if _system_service_runtime(runtime):
        return _system_stage_snapshot(stage)
    snapshot, _ = _stage_snapshot(stage)
    if (runtime.get('ssh') is not None
            and getattr(runtime.get('remote_lifecycle'), 'requires_bundle', False) is True):
        snapshot = _with_ssh_lifecycle(stage, snapshot)
    return snapshot


def _system_service_runtime(runtime):
    return (runtime.get('ssh') or {}).get('system_service') == forge_system_service.UNIT


def _require_system_approval(plan, runtime, snapshot, host_name):
    host = plan['hosts'][host_name]
    component = host['components'][LINUX_COMPONENT]
    approval = snapshot['system_service']
    config = runtime['ssh']
    _require(host['domain'] == 'linux/system'
             and approval['hostname'] == config['expected_hostname']
             and approval['account'] == config['destination'].split('@', 1)[0]
             and approval['previous_revision'] == component['previous']
             and approval['release_revision'] == component['desired']
             and _stage_bound_integrity(snapshot, component['desired']) == component['integrity'],
             f'Forge system approval differs from the release plan on {host_name}')


def _verify_stages(plan, runtimes):
    snapshots = {}
    for host_name in sorted(plan['hosts']):
        runtime = runtimes[host_name]
        snapshot = _runtime_stage_snapshot(runtime)
        component_name = (LINUX_COMPONENT if runtime['kind'] == 'linux_services'
                          else STAGE_COMPONENT)
        component = plan['hosts'][host_name]['components'].get(component_name)
        _require(component is not None,
                 f'release plan has no {component_name} component for {host_name}')
        declared_revision = snapshot.get('release_revision')
        if declared_revision is not None:
            _require(declared_revision == component['desired'],
                     f'staged artifacts do not match pinned revision for '
                     f'{host_name}/{component_name}: expected {component["desired"]}, '
                     f'observed {declared_revision}')
        bound = _stage_bound_integrity(snapshot, component['desired'])
        legacy = _stage_bound_integrity(snapshot, None)
        if _system_service_runtime(runtime):
            _require_system_approval(plan, runtime, snapshot, host_name)
        elif runtime['kind'] == 'linux_services':
            _require(bound == component['integrity'],
                     f'staged artifacts do not bind to pinned revision for '
                     f'{host_name}/{component_name}: expected {component["desired"]}, '
                     f'observed {declared_revision or "unbound"}')
            _require('linux_units' in snapshot,
                     f'Linux host {host_name} requires a linux_services stage')
            report = install_plan.preview(
                runtime['placement'], runtime['home'],
                check_local=runtime['check_local'] if runtime.get('ssh') is None else False)
            _require(not report.get('blocked'),
                     f'Linux placement plan is blocked for {host_name}')
            _require(report.get('plan_digest') == snapshot['plan_digest'],
                     f'Linux placement plan does not match staged units for {host_name}')
        else:
            _require('linux_units' not in snapshot,
                     f'host {host_name} requires a managed_jobs stage')
            _require(bound == component['integrity']
                     or (declared_revision is None
                         and legacy == component['integrity']),
                     f'staged artifacts do not bind to pinned revision for '
                     f'{host_name}/{component_name}: expected {component["desired"]}, '
                     f'observed {declared_revision or "unbound"}')
        snapshot['release_revision'] = component['desired']
        snapshots[host_name] = snapshot
    return snapshots


def _ssh_stage_settings(runtime, snapshot, host_name):
    config = runtime.get('ssh')
    if config is None:
        return None
    _require(runtime['kind'] == 'linux_services',
             f'SSH staging is only integrated for linux_services hosts: {host_name}')
    _require(isinstance(config, dict), f'invalid SSH staging configuration: {host_name}')
    allowed = {
        'plan', 'source', 'destination', 'remote_root', 'home', 'host', 'port',
        'known_hosts', 'runner', 'expected_hostname',
    }
    _require(set(config) <= allowed, f'invalid SSH staging configuration: {host_name}')
    _require(isinstance(config.get('plan'), dict), f'invalid SSH staging plan: {host_name}')
    stage = runtime['stage']
    _require(stage is not None, f'host runtime has no stage: {host_name}')
    raw_source = config.get('source')
    _require(raw_source is None or isinstance(raw_source, (str, Path)),
             f'invalid SSH staging source: {host_name}')
    source = stage.parent if raw_source is None else Path(raw_source)
    _require(source.is_absolute() and '..' not in source.parts and source == stage.parent,
             f'SSH staging source must be the verified stage parent on {host_name}')
    raw_home = config.get('home')
    _require(raw_home is None or isinstance(raw_home, (str, Path)),
             f'invalid SSH staging home: {host_name}')
    home = runtime['home'] if raw_home is None else Path(raw_home)
    _require(home.is_absolute() and '..' not in home.parts,
             f'invalid SSH staging home: {host_name}')
    runner = config.get('runner')
    _require(callable(getattr(runner, 'call', None)),
             f'SSH staging requires a caller-supplied runner on {host_name}')
    approved = [
        f'{stage.name}/{name}' for name in sorted(snapshot['linux_units'])
    ] + [stage.name + '.ownership.json'] + sorted(snapshot.get('lifecycle_files', {}))
    return {
        'plan': config['plan'], 'home': home, 'source': source,
        'approved_files': approved, 'destination': config.get('destination'),
        'remote_root': config.get('remote_root'), 'host': config.get('host'),
        'port': config.get('port'), 'known_hosts': config.get('known_hosts'),
        'runner': runner, 'release_revision': snapshot['release_revision'],
        'expected_hostname': config.get('expected_hostname'),
    }


def _verify_ssh_payload(report, runtime, snapshot, host_name):
    payload = report.get('payload')
    _require(isinstance(payload, dict) and isinstance(payload.get('files'), list),
             f'invalid SSH staging payload on {host_name}')
    files = {}
    for item in payload['files']:
        _require(isinstance(item, dict) and isinstance(item.get('path'), str)
                 and item['path'] not in files,
                 f'invalid SSH staging payload on {host_name}')
        files[item['path']] = item
    stage = runtime['stage']
    expected = {
        f'{stage.name}/{name}': {'sha256': digest, 'mode': 0o600}
        for name, digest in snapshot['linux_units'].items()
    }
    manifest_path = stage.name + '.ownership.json'
    expected[manifest_path] = {
        'sha256': snapshot['manifest_sha256'], 'mode': 0o600,
    }
    expected.update(snapshot.get('lifecycle_files', {}))
    _require(payload.get('count') == len(expected) and set(files) == set(expected),
             f'SSH staged payload differs from verified Linux stage on {host_name}')
    metrics = {}
    for path, spec in expected.items():
        item = files[path]
        _require(item.get('sha256') == spec['sha256']
                 and item.get('mode') == spec['mode']
                 and type(item.get('size')) is int and item['size'] >= 0,
                 f'SSH staged payload differs from verified Linux stage on {host_name}')
        pinned = snapshot.get('ssh_stage_files', {}).get(path)
        if path == manifest_path or pinned is not None:
            size = pinned['size'] if pinned is not None else snapshot['manifest_size']
            _require(item.get('size') == size,
                     f'SSH staged payload differs from verified Linux stage on {host_name}')
        metrics[path] = {
            'sha256': item['sha256'], 'mode': item['mode'], 'size': item['size'],
        }
    revision = payload.get('revision')
    _require(isinstance(revision, str) and bool(DIGEST.fullmatch(revision)),
             f'invalid SSH staging revision on {host_name}')
    expected_revision = ssh_stage.payload_revision(
        metrics, snapshot['release_revision'])
    _require(revision == expected_revision,
             f'SSH staging revision does not bind pinned release for {host_name}: '
             f'expected {snapshot["release_revision"]}')


def _require_ssh_manager_binding(runtime, host_name):
    """Refuse a local manager or a manager bound to another SSH transport."""
    config = runtime.get('ssh')
    if config is None:
        return
    _require_remote_binding(runtime, host_name)


def _require_remote_binding(runtime, host_name):
    """Require an explicit lifecycle attested to the configured SSH transport."""
    config = runtime['ssh']
    lifecycle = runtime.get('remote_lifecycle')
    runner = config.get('runner')
    port = 22 if config.get('port') is None else config['port']
    allowed = {'plan', 'source', 'destination', 'remote_root', 'home', 'host', 'port',
               'known_hosts', 'runner', 'expected_hostname', 'system_service'}
    _require(set(config) <= allowed and isinstance(config.get('plan'), dict)
             and ('system_service' not in config or _system_service_runtime(runtime))
             and isinstance(config.get('remote_root'), str)
             and Path(config['remote_root']).is_absolute()
             and '..' not in Path(config['remote_root']).parts
             and callable(lifecycle)
             and isinstance(config.get('destination'), str) and config['destination']
             and isinstance(config.get('expected_hostname'), str) and config['expected_hostname']
             and runner is not None and callable(getattr(runner, 'call', None))
             and getattr(runner, 'destination', None) == config['destination']
             and (getattr(runner, 'port', None) or 22) == port
             and getattr(lifecycle, 'ssh_destination', None) == config['destination']
             and type(port) is int and 1 <= port <= 65535
             and getattr(lifecycle, 'effective_port', None) == port
             and getattr(lifecycle, 'ssh_runner', None) is runner
             and getattr(lifecycle, 'expected_hostname', None) == config['expected_hostname'],
             f'SSH remote lifecycle requires matching runner and host identity on {host_name}')


def _preview_ssh_host(runtime, snapshot, host_name):
    if _system_service_runtime(runtime):
        # The root-owned approval and objects are checked by lifecycle preview.
        return None
    settings = _ssh_stage_settings(runtime, snapshot, host_name)
    if settings is None:
        return None
    runner = settings['runner']
    _require(getattr(runner, 'destination', None) == settings['destination']
             and (getattr(runner, 'port', None) or 22) == (settings['port'] or 22),
             f'SSH runner differs from expected host on {host_name}')
    try:
        report = ssh_stage.preview(
            settings['plan'], settings['home'],
            destination=settings['destination'], source=settings['source'],
            approved_files=settings['approved_files'],
            remote_root=settings['remote_root'], host=settings['host'],
            port=settings['port'], known_hosts=settings['known_hosts'],
            runner=settings['runner'], release_revision=settings['release_revision'])
    except ssh_stage.StageError as exc:
        raise UpdateJournalError(
            f'SSH staging preview failed on {host_name}: {exc.message}') from exc
    except install_plan.PlanError as exc:
        raise UpdateJournalError(
            f'SSH staging preview failed on {host_name}: {exc}') from exc
    if report.get('blocked') or report.get('status') == 'blocked':
        conflicts = '; '.join(report.get('conflicts', [])) or 'SSH staging blocked'
        raise UpdateJournalError(f'SSH staging blocked on {host_name}: {conflicts}')
    _require(report.get('status') == 'ready',
             f'SSH staging is not ready on {host_name}')
    _verify_ssh_payload(report, runtime, snapshot, host_name)
    _require_ssh_manager_binding(runtime, host_name)
    expected = settings['expected_hostname']
    _require(isinstance(expected, str) and bool(expected)
             and report.get('identity', {}).get('hostname') == expected,
             f'SSH remote hostname differs from expected host on {host_name}')
    return {'settings': settings, 'report': report}


def _preview_ssh_stages(plan, runtimes, snapshots):
    previews = {}
    for host_name in sorted(plan['hosts']):
        item = _preview_ssh_host(runtimes[host_name], snapshots[host_name], host_name)
        if item is not None:
            previews[host_name] = item
    return previews



def _observe_ssh_release(item, host_name):
    settings = item['settings']
    files = {entry['path']: {key: entry[key] for key in ('sha256', 'mode', 'size')}
             for entry in item['report']['payload']['files']}
    try:
        return ssh_stage.observe_release(
            runner=settings['runner'], destination=settings['destination'],
            port=settings['port'] or 22, remote_root=settings['remote_root'],
            expected_hostname=settings['expected_hostname'], files=files,
            release_revision=settings['release_revision'])
    except ssh_stage.StageError as exc:
        raise UpdateJournalError(f'SSH release observation failed on {host_name}: {exc.message}') from exc

def _apply_ssh_stages(fd, plan, journal, runtimes, previews):
    for host_name, item in sorted(previews.items()):
        settings = item['settings']
        report = item['report']
        try:
            result = ssh_stage.apply(
                settings['plan'], settings['home'],
                expected_preview_digest=report['preview_digest'],
                destination=settings['destination'], source=settings['source'],
                approved_files=settings['approved_files'],
                remote_root=settings['remote_root'], host=settings['host'],
                port=settings['port'], known_hosts=settings['known_hosts'],
                runner=settings['runner'], release_revision=settings['release_revision'])
            if result.get('blocked') or result.get('status') == 'blocked':
                conflicts = '; '.join(result.get('conflicts', [])) or 'SSH staging blocked'
                raise UpdateJournalError('SSH staging blocked: ' + conflicts)
            _require(result.get('status') in ('staged', 'already-staged'),
                     f'SSH staging did not complete on {host_name}')
            _require(isinstance(result.get('result'), dict)
                     and result['result'].get('revision')
                     == report['payload']['revision'],
                     f'SSH staging revision differs on {host_name}')
            _observe_ssh_release(item, host_name)
        except (OSError, ValueError, RecursionError) as exc:
            raise _record_failure(
                fd, plan, journal, host_name, 'stage', exc,
                component=SSH_COMPONENT) from exc


def _verify_ssh_completed(plan, runtimes, snapshots, fd=None, journal=None):
    for host_name in sorted(plan['hosts']):
        try:
            item = _preview_ssh_host(runtimes[host_name], snapshots[host_name], host_name)
            if item is None:
                continue
            action = item['report'].get('planned_changes', {}).get('action')
            _require(action == 'already-staged',
                     f'live drift after completed release on {host_name}')
            _observe_ssh_release(item, host_name)
        except (OSError, ValueError, RecursionError) as exc:
            if fd is not None and journal is not None:
                raise _record_failure(
                    fd, plan, journal, host_name, 'verify', exc,
                    component=SSH_COMPONENT) from exc
            raise


def _validate_journal_backends(journal, runtimes):
    for host_name, entry in journal['hosts'].items():
        linux = 'linux' in entry['before']
        _require(linux == (runtimes[host_name]['kind'] == 'linux_services'),
                 f'journal host backend differs from runtime: {host_name}')


def _record_failure(fd, plan, journal, host_name, operation, exc,
                    component=STAGE_COMPONENT):
    message = str(exc) or exc.__class__.__name__
    journal['phase'] = 'failed'
    journal['hosts'][host_name]['status'] = 'failed'
    journal['hosts'][host_name]['error'] = message
    failure = {
        'host': host_name,
        'component': component,
        'operation': operation,
        'message': message,
    }
    journal['failure'] = failure
    _save_journal(fd, plan, journal)
    return UpdateJournalError(
        f'update {operation} failed on {host_name}: {message}', failure=failure)


def _perform_switch_managed(fd, plan, runtimes, snapshots, journal, host_name):
    runtime = runtimes[host_name]
    host_journal = journal['hosts'][host_name]
    host_journal['status'] = 'switching'
    host_journal['error'] = None
    journal['phase'] = 'switching'
    _save_journal(fd, plan, journal)
    try:
        service_lifecycle.manage(
            runtime['home'], runtime['launchctl'], 'upgrade',
            apply=True, stage=runtime['stage'])
        observation = _observe_runtime(runtime, snapshot=snapshots[host_name])
        _require(_matches_desired(observation, snapshots[host_name]),
                 f'host {host_name} state differs from desired release after switch')
    except (OSError, ValueError, RecursionError) as exc:
        raise _record_failure(fd, plan, journal, host_name, 'upgrade', exc) from exc
    host_journal['status'] = 'switched'
    host_journal['error'] = None
    _save_journal(fd, plan, journal)


def _linux_preview(runtime, host_name, upgrade=False, release_revision=None, snapshot=None):
    report = runtime['remote_lifecycle']('preview', snapshot=snapshot, upgrade=upgrade,
        release_revision=release_revision) if runtime.get('ssh') is not None else linux_services.activate(
        runtime['placement'], runtime['home'], runtime['stage'],
        manager=runtime['manager'], credential_check=runtime['credential_check'],
        check_local=runtime['check_local'], apply=False, upgrade=upgrade,
        release_revision=release_revision)
    if report.get('blocked'):
        conflicts = '; '.join(report.get('conflicts', [])) or 'Linux activation blocked'
        raise UpdateJournalError(
            f'Linux activation preview blocked on {host_name}: {conflicts}')
    return report


def _linux_activate(runtime, host_name, upgrade=False, release_revision=None, snapshot=None):
    result = runtime['remote_lifecycle']('activate', snapshot=snapshot, upgrade=upgrade,
        release_revision=release_revision) if runtime.get('ssh') is not None else linux_services.activate(
        runtime['placement'], runtime['home'], runtime['stage'],
        manager=runtime['manager'], credential_check=runtime['credential_check'],
        check_local=runtime['check_local'], apply=True, upgrade=upgrade,
        release_revision=release_revision)
    if result.get('blocked'):
        conflicts = '; '.join(result.get('conflicts', [])) or 'Linux activation blocked'
        raise UpdateJournalError('Linux activation blocked: ' + conflicts)
    return result


def _linux_recover(runtime, host_name, allow_plan_change=False):
    result = runtime['remote_lifecycle']('recover', allow_plan_change=allow_plan_change) if runtime.get('ssh') is not None else linux_services.recover(
        runtime['placement'], runtime['home'],
        manager=runtime['manager'], credential_check=runtime['credential_check'],
        check_local=runtime['check_local'], apply=True,
        allow_upgrade=allow_plan_change)
    if result.get('blocked'):
        conflicts = '; '.join(result.get('conflicts', [])) or 'Linux recovery blocked'
        raise UpdateJournalError('Linux recovery blocked: ' + conflicts)
    return result


def _linux_restore(runtime, host_name, before=None):
    result = runtime['remote_lifecycle']('restore', snapshot=before) if runtime.get('ssh') is not None else linux_services.restore_previous(
        runtime['placement'], runtime['home'],
        manager=runtime['manager'], credential_check=runtime['credential_check'],
        check_local=runtime['check_local'], apply=True)
    if result.get('blocked'):
        conflicts = '; '.join(result.get('conflicts', [])) or 'Linux restore blocked'
        raise UpdateJournalError('Linux restore blocked: ' + conflicts)
    return result


def _linux_uninstall(runtime, host_name, before=None):
    result = runtime['remote_lifecycle']('restore', snapshot=before) if runtime.get('ssh') is not None else linux_services.uninstall(
        runtime['placement'], runtime['home'],
        manager=runtime['manager'], credential_check=runtime['credential_check'],
        check_local=runtime['check_local'], apply=True)
    if result.get('blocked'):
        conflicts = '; '.join(result.get('conflicts', [])) or 'Linux uninstall blocked'
        raise UpdateJournalError('Linux uninstall blocked: ' + conflicts)
    return result


def _perform_linux_switch(fd, plan, runtimes, snapshots, journal, host_name):
    runtime = runtimes[host_name]
    host_journal = journal['hosts'][host_name]
    host_journal['status'] = 'switching'
    host_journal['error'] = None
    journal['phase'] = 'switching'
    _save_journal(fd, plan, journal)
    try:
        if runtime.get('ssh') is not None:
            observation = _observe_runtime(runtime, snapshot=snapshots[host_name])
            _require(observation == host_journal['before'],
                     f'live drift on {host_name} before activation')
        before = host_journal['before']['linux']
        upgrade = before.get('managed') is not None
        _linux_activate(
            runtime, host_name, upgrade=upgrade,
            snapshot=snapshots[host_name],
            release_revision=_component_revision(plan, host_name, LINUX_COMPONENT))
        observation = _observe_runtime(runtime, snapshot=snapshots[host_name])
        _require(_matches_desired(observation, snapshots[host_name]),
                 f'host {host_name} state differs from desired release after switch')
    except (OSError, ValueError, RecursionError) as exc:
        raise _record_failure(
            fd, plan, journal, host_name, 'activate', exc,
            component=LINUX_COMPONENT) from exc
    host_journal['status'] = 'switched'
    host_journal['error'] = None
    _save_journal(fd, plan, journal)


def _perform_switch(fd, plan, runtimes, snapshots, journal, host_name):
    if runtimes[host_name]['kind'] == 'linux_services':
        _perform_linux_switch(fd, plan, runtimes, snapshots, journal, host_name)
    else:
        _perform_switch_managed(fd, plan, runtimes, snapshots, journal, host_name)


def _update(stack, fd, plan, hosts, apply):
    runtimes = _validate_runtimes(plan, hosts, require_stage=True)
    snapshots = _verify_stages(plan, runtimes)
    journal = _load_journal(fd, plan)
    order = sorted(plan['hosts'])
    if journal is not None:
        _validate_journal_backends(journal, runtimes)
        if journal['phase'] == 'completed':
            for host_name in order:
                runtime = runtimes[host_name]
                observation = _observe_runtime(runtime, snapshot=snapshots[host_name])
                _require(_matches_desired(observation, snapshots[host_name]),
                         f'live drift after completed release on {host_name}')
            _verify_ssh_completed(plan, runtimes, snapshots)
            return {
                'status': 'noop',
                'message': 'Release already applied; no changes.',
                'hosts': {name: 'already at desired release' for name in order},
            }
        if journal['phase'] == 'rolled-back':
            raise UpdateJournalError('release was rolled back; plan a new release before applying')
        raise UpdateJournalError(
            'update journal has unfinished state; preview and resume the journal')
    observations = {}
    for host_name in order:
        runtime = runtimes[host_name]
        observation = _observe_runtime(runtime, snapshot=snapshots[host_name])
        _require_before_valid(observation, host_name, runtime, plan)
        _require(not _matches_desired(observation, snapshots[host_name]),
                 f'host {host_name} already matches desired release without a matching journal')
        observations[host_name] = observation
    previews = {}
    for host_name in order:
        runtime = runtimes[host_name]
        if runtime['kind'] == 'linux_services':
            upgrade = observations[host_name]['linux'].get('managed') is not None
            previews[host_name] = _linux_preview(
                runtime, host_name, upgrade=upgrade,
                snapshot=snapshots[host_name],
                release_revision=_component_revision(plan, host_name, LINUX_COMPONENT))
        else:
            previews[host_name] = service_lifecycle.manage(
                runtime['home'], runtime['launchctl'], 'upgrade',
                apply=False, stage=runtime['stage'])
    ssh_previews = _preview_ssh_stages(plan, runtimes, snapshots)
    if not apply:
        result = {
            'status': 'preview',
            'message': 'Would update hosts: ' + ', '.join(order),
            'hosts': previews,
        }
        if ssh_previews:
            result['ssh_staging'] = {
                name: item['report'] for name, item in sorted(ssh_previews.items())
            }
        return result
    journal = {
        'version': JOURNAL_VERSION,
        'deployment': plan['deployment'],
        'plan': plan_id(plan),
        'revision': plan['revision'],
        'phase': 'prepared',
        'hosts': {
            name: {'status': 'pending', 'before': observations[name], 'error': None}
            for name in order
        },
        'failure': None,
    }
    _save_journal(fd, plan, journal)
    _apply_ssh_stages(fd, plan, journal, runtimes, ssh_previews)
    journal['phase'] = 'staged'
    for name in order:
        journal['hosts'][name]['status'] = 'staged'
    _save_journal(fd, plan, journal)
    results = {}
    for host_name in order:
        _perform_switch(fd, plan, runtimes, snapshots, journal, host_name)
        results[host_name] = 'upgraded'
    _verify_ssh_completed(plan, runtimes, snapshots, fd=fd, journal=journal)
    journal['phase'] = 'completed'
    journal['failure'] = None
    _save_journal(fd, plan, journal)
    return {
        'status': 'applied',
        'message': 'Updated and activated hosts: ' + ', '.join(order),
        'hosts': results,
    }


def _resume(fd, plan, hosts, apply):
    runtimes = _validate_runtimes(plan, hosts, require_stage=True)
    snapshots = _verify_stages(plan, runtimes)
    journal = _load_journal(fd, plan)
    if journal is None:
        raise UpdateJournalError('no update journal to resume')
    _validate_journal_backends(journal, runtimes)
    order = sorted(plan['hosts'])
    if journal['phase'] == 'completed':
        for host_name in order:
            runtime = runtimes[host_name]
            observation = _observe_runtime(runtime, snapshot=snapshots[host_name])
            _require(_matches_desired(observation, snapshots[host_name]),
                     f'live drift after completed release on {host_name}')
        _verify_ssh_completed(plan, runtimes, snapshots)
        return {
            'status': 'noop',
            'message': 'Release already completed; no changes.',
            'hosts': {name: 'already at desired release' for name in order},
        }
    if journal['phase'] == 'rolled-back':
        raise UpdateJournalError('release was rolled back; nothing to resume')
    ssh_previews = _preview_ssh_stages(plan, runtimes, snapshots)
    actions = {}
    observed_before_actions = {}
    for host_name in order:
        runtime = runtimes[host_name]
        host_journal = journal['hosts'][host_name]
        status = host_journal['status']
        observation = _observe_runtime(runtime, snapshot=snapshots[host_name])
        observed_before_actions[host_name] = observation
        if status in ('pending', 'staged'):
            _require(observation == host_journal['before'],
                     f'live drift on {host_name} before resume')
            actions[host_name] = 'upgrade'
        elif status == 'switched':
            _require(_matches_desired(observation, snapshots[host_name]),
                     f'live drift on {host_name} after switch')
            actions[host_name] = 'complete'
        elif status in ('switching', 'failed'):
            if _matches_desired(observation, snapshots[host_name]):
                actions[host_name] = 'complete'
            elif observation == host_journal['before']:
                actions[host_name] = 'upgrade'
            elif runtime['kind'] == 'linux_services':
                if _linux_recoverable(observation, snapshots[host_name], host_journal['before']):
                    _require(
                        _interrupted_consistent(
                            observation, host_journal['before'], snapshots[host_name]),
                        f'live drift on {host_name} before resume')
                    actions[host_name] = 'recover-upgrade'
                elif _linux_activation_ready(observation, snapshots[host_name]):
                    actions[host_name] = 'upgrade'
                else:
                    raise UpdateJournalError(f'live drift on {host_name} before resume')
            elif _interrupted(observation):
                _require(
                    _interrupted_consistent(
                        observation, host_journal['before'], snapshots[host_name]),
                    f'live drift on {host_name} before resume')
                actions[host_name] = 'recover-upgrade'
            else:
                raise UpdateJournalError(f'live drift on {host_name} before resume')
        else:
            raise UpdateJournalError(f'cannot resume host {host_name} in state {status}')
    if not apply:
        return {
            'status': 'preview',
            'message': 'Would resume update: '
                       + ', '.join(f'{name}={actions[name]}' for name in order),
            'hosts': actions,
        }
    _apply_ssh_stages(fd, plan, journal, runtimes, ssh_previews)
    journal['phase'] = 'switching'
    _save_journal(fd, plan, journal)
    for host_name in order:
        action = actions[host_name]
        host_journal = journal['hosts'][host_name]
        runtime = runtimes[host_name]
        if action == 'complete':
            host_journal['status'] = 'switched'
            host_journal['error'] = None
            _save_journal(fd, plan, journal)
            continue
        host_journal['status'] = 'switching'
        host_journal['error'] = None
        _save_journal(fd, plan, journal)
        if runtime['kind'] == 'linux_services':
            operation = 'recover' if action == 'recover-upgrade' else 'activate'
            try:
                if runtime.get('ssh') is not None:
                    observation = _observe_runtime(runtime, snapshot=snapshots[host_name])
                    _require(observation == observed_before_actions[host_name],
                             f'live drift on {host_name} before resume action')
                if action == 'recover-upgrade':
                    _linux_recover(runtime, host_name)
                    observation = _observe_runtime(
                        runtime, snapshot=snapshots[host_name])
                    _require(
                        _linux_activation_ready(observation, snapshots[host_name]),
                        f'host {host_name} did not return to a recoverable state after recover')
                    operation = 'activate'
                _linux_activate(
                    runtime, host_name,
                    snapshot=snapshots[host_name],
                    upgrade=host_journal['before']['linux'].get('managed') is not None,
                    release_revision=_component_revision(plan, host_name, LINUX_COMPONENT))
                observation = _observe_runtime(
                    runtime, snapshot=snapshots[host_name])
                _require(_matches_desired(observation, snapshots[host_name]),
                         f'host {host_name} state differs from desired release after switch')
            except (OSError, ValueError, RecursionError) as exc:
                raise _record_failure(
                    fd, plan, journal, host_name, operation, exc,
                    component=LINUX_COMPONENT) from exc
        else:
            operation = 'recover' if action == 'recover-upgrade' else 'upgrade'
            try:
                if action == 'recover-upgrade':
                    service_lifecycle.manage(
                        runtime['home'], runtime['launchctl'], 'recover', apply=True)
                    observation = _observe_runtime(
                        runtime, snapshot=snapshots[host_name])
                    _require(observation == host_journal['before'],
                             f'host {host_name} did not return to its previous state after recover')
                    operation = 'upgrade'
                service_lifecycle.manage(
                    runtime['home'], runtime['launchctl'], 'upgrade',
                    apply=True, stage=runtime['stage'])
                observation = _observe_runtime(
                    runtime, snapshot=snapshots[host_name])
                _require(_matches_desired(observation, snapshots[host_name]),
                         f'host {host_name} state differs from desired release after switch')
            except (OSError, ValueError, RecursionError) as exc:
                raise _record_failure(fd, plan, journal, host_name, operation, exc) from exc
        host_journal['status'] = 'switched'
        host_journal['error'] = None
        _save_journal(fd, plan, journal)
    _verify_ssh_completed(plan, runtimes, snapshots, fd=fd, journal=journal)
    journal['phase'] = 'completed'
    journal['failure'] = None
    _save_journal(fd, plan, journal)
    return {
        'status': 'resumed',
        'message': 'Resumed and completed update on: ' + ', '.join(order),
        'hosts': actions,
    }


def _rollback(fd, plan, hosts, apply):
    runtimes = _validate_runtimes(plan, hosts, require_stage=False)
    journal = _load_journal(fd, plan)
    if journal is None:
        raise UpdateJournalError('no update journal to roll back')
    _validate_journal_backends(journal, runtimes)
    order = sorted(plan['hosts'])
    for host_name in order:
        _require_ssh_manager_binding(runtimes[host_name], host_name)
    if journal['phase'] == 'rolled-back':
        return {
            'status': 'noop',
            'message': 'Release already rolled back; no changes.',
            'hosts': {name: 'already rolled back' for name in order},
        }
    actions = {}
    for host_name in order:
        runtime = runtimes[host_name]
        host_journal = journal['hosts'][host_name]
        status = host_journal['status']
        paths = sorted(host_journal['before']['files'])
        snapshot = None
        if _system_service_runtime(runtime):
            _require(runtime['stage'] is not None, f'Forge rollback requires an approval on {host_name}')
            snapshot = _runtime_stage_snapshot(runtime)
            _require_system_approval(plan, runtime, snapshot, host_name)
            observation = _observe_runtime(runtime, snapshot=snapshot, file_paths=paths)
            equals_before = _matches_before(observation, host_journal['before'])
            if equals_before:
                actions[host_name] = 'none'
            else:
                _require(status in ('switching', 'failed', 'switched')
                         and _interrupted_consistent(observation, host_journal['before'], snapshot),
                         f'live drift on {host_name} before Forge rollback')
                actions[host_name] = 'restore'
            continue
        if runtime.get('ssh') is not None and status in ('switching', 'failed', 'switched'):
            _require(runtime['stage'] is not None,
                     f'SSH rollback requires the verified stage on {host_name}')
            snapshot = _runtime_stage_snapshot(runtime)
            component = plan['hosts'][host_name]['components'][LINUX_COMPONENT]
            _require('linux_units' in snapshot
                     and _stage_bound_integrity(snapshot, component['desired']) == component['integrity'],
                     f'SSH rollback stage differs from release plan on {host_name}')
            snapshot['release_revision'] = component['desired']
        # A fresh process must bind the staged release before reading remote state.
        observation = _observe_runtime(runtime, snapshot=snapshot, file_paths=paths)
        equals_before = _matches_before(observation, host_journal['before'])
        if snapshot is not None:
            if status == 'switched':
                _require(_matches_desired(observation, snapshot),
                         f'live drift on {host_name} before rollback')
            elif not equals_before:
                _require(_interrupted_consistent(observation, host_journal['before'], snapshot),
                         f'live drift on {host_name} before rollback')
        if status in ('pending', 'staged'):
            _require(observation == host_journal['before'],
                     f'live drift on {host_name} before rollback')
            actions[host_name] = 'none'
        elif status == 'rolled-back':
            actions[host_name] = 'none'
        elif runtime['kind'] == 'linux_services':
            before_managed = host_journal['before']['linux'].get('managed')
            had_generation = before_managed is not None
            desired_action = 'restore' if had_generation else 'uninstall'
            current_managed = observation['linux'].get('managed')
            new_generation = (
                had_generation and isinstance(current_managed, dict)
                and current_managed.get('plan_digest')
                != before_managed.get('plan_digest'))
            if status in ('switching', 'failed'):
                if equals_before:
                    actions[host_name] = 'none'
                elif _linux_recoverable(observation, {
                        'plan_digest': (current_managed or {}).get('plan_digest'),
                        'linux_units': {}}):
                    actions[host_name] = 'recover-' + desired_action
                elif _linux_has_pending(observation):
                    actions[host_name] = 'recover-uninstall'
                elif new_generation and (
                        _linux_cleanup_ready(observation)
                        or _linux_switched_active(observation)):
                    actions[host_name] = 'restore'
                elif _linux_cleanup_ready(observation):
                    actions[host_name] = 'uninstall'
                else:
                    raise UpdateJournalError(f'live drift on {host_name} before rollback')
            elif status == 'switched':
                _require(_linux_switched_active(observation),
                         f'live drift on {host_name} before rollback')
                actions[host_name] = desired_action
            else:
                raise UpdateJournalError(f'cannot roll back host {host_name} in state {status}')
        elif status in ('switching', 'failed'):
            if equals_before:
                actions[host_name] = 'none'
            elif _interrupted(observation):
                actions[host_name] = 'recover'
            elif (observation['managed'].get('status') == 'applied'
                  and observation['lifecycle'] == {
                      'status': 'valid', 'active': True, 'pending': []}):
                actions[host_name] = 'downgrade'
            else:
                raise UpdateJournalError(f'live drift on {host_name} before rollback')
        elif status == 'switched':
            _require(observation['managed'].get('status') == 'applied'
                     and observation['lifecycle'] == {
                         'status': 'valid', 'active': True, 'pending': []},
                     f'live drift on {host_name} before rollback')
            actions[host_name] = 'downgrade'
        else:
            raise UpdateJournalError(f'cannot roll back host {host_name} in state {status}')
    if not apply:
        return {
            'status': 'preview',
            'message': 'Would roll back update: '
                       + ', '.join(f'{name}={actions[name]}' for name in order),
            'hosts': actions,
        }
    for host_name in order:
        action = actions[host_name]
        runtime = runtimes[host_name]
        host_journal = journal['hosts'][host_name]
        if action != 'none':
            paths = sorted(host_journal['before']['files'])
            if runtime['kind'] == 'linux_services':
                operation = action
                try:
                    if action.startswith('recover-'):
                        operation = 'recover'
                        _linux_recover(
                            runtime, host_name,
                            allow_plan_change=action == 'recover-restore')
                        observation = _observe_runtime(runtime, file_paths=paths)
                        _require(
                            _linux_cleanup_ready(observation)
                            or _matches_before(observation, host_journal['before']),
                            f'host {host_name} did not become uninstallable after recover')
                        operation = ('none' if runtime.get('ssh') is not None
                                     and _matches_before(observation, host_journal['before'])
                                     else action[len('recover-'):])
                    if operation == 'restore':
                        _linux_restore(runtime, host_name, host_journal['before'])
                    elif operation == 'uninstall':
                        _linux_uninstall(runtime, host_name, host_journal['before'])
                    observation = _observe_runtime(runtime, file_paths=paths)
                    _require(_matches_before(observation, host_journal['before']),
                             f'host {host_name} did not return to its previous state')
                except (OSError, ValueError, RecursionError) as exc:
                    raise _record_failure(
                        fd, plan, journal, host_name, operation, exc,
                        component=LINUX_COMPONENT) from exc
            else:
                try:
                    service_lifecycle.manage(
                        runtime['home'], runtime['launchctl'], action, apply=True)
                    observation = _observe_runtime(runtime, file_paths=paths)
                    _require(observation == host_journal['before'],
                             f'host {host_name} did not return to its previous state')
                except (OSError, ValueError, RecursionError) as exc:
                    raise _record_failure(fd, plan, journal, host_name, action, exc) from exc
        host_journal['status'] = 'rolled-back'
        host_journal['error'] = None
        _save_journal(fd, plan, journal)
    journal['phase'] = 'rolled-back'
    _save_journal(fd, plan, journal)
    return {
        'status': 'rolled-back',
        'message': 'Rolled back update on: ' + ', '.join(order),
        'hosts': actions,
        'failure': journal['failure'],
    }


def manage(directory, hosts, action='update', apply=False):
    """Preview or apply a plan, resume an interrupted journal, or roll it back."""
    _require(action in ('update', 'preview', 'resume', 'rollback'),
             'unknown update journal action')
    if action == 'preview':
        _require(not apply, 'preview cannot apply changes')
        action = 'update'
    mutating = bool(apply) and action != 'preview'
    with ExitStack() as stack:
        fd = managed_jobs.absolute_directory(stack, Path(directory))
        fcntl.flock(fd, (fcntl.LOCK_EX if mutating else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        plan = _load_plan_fd(fd)
        if action == 'update':
            return _update(stack, fd, plan, hosts, apply)

        if action == 'resume':
            return _resume(fd, plan, hosts, apply)
        return _rollback(fd, plan, hosts, apply)


def preview(directory, hosts):
    return manage(directory, hosts, 'update', apply=False)


def apply(directory, hosts):
    return manage(directory, hosts, 'update', apply=True)


def resume(directory, hosts, apply=False):
    return manage(directory, hosts, 'resume', apply=apply)


def rollback(directory, hosts, apply=False):
    return manage(directory, hosts, 'rollback', apply=apply)


def status(directory):
    """Return a read-only journal summary without host changes."""
    with ExitStack() as stack:
        fd = managed_jobs.absolute_directory(stack, Path(directory))
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        plan = _load_plan_fd(fd)
        journal = _load_journal(fd, plan)
        if journal is None:
            return {
                'phase': 'absent',
                'deployment': plan['deployment'],
                'plan': plan_id(plan),
                'revision': plan['revision'],
                'hosts': {},
                'failure': None,
            }
        return {
            'phase': journal['phase'],
            'deployment': journal['deployment'],
            'plan': journal['plan'],
            'revision': journal['revision'],
            'hosts': {
                name: {'status': entry['status'], 'error': entry['error']}
                for name, entry in sorted(journal['hosts'].items())
            },
            'failure': journal['failure'],
        }


def _load_cli_json(path, limit, label, *, trusted=False):
    target = Path(path)

    def unique_object(items):
        result = {}
        for key, value in items:
            _require(key not in result, f'{label} contains duplicate keys')
            result[key] = value
        return result

    def reject_constant(value):
        raise UpdateJournalError(f'{label} contains a non-finite number')

    try:
        if trusted:
            # An installer runtime can select executables and a discovery
            # credential. Read the same verified inode under owned parents.
            with ExitStack() as stack:
                parent = managed_jobs.absolute_directory(
                    stack, target.parent, allow_system_parent=True)
                info, raw = managed_jobs.file_at(parent, target.name, limit)
                _require(info.st_nlink == 1, f'{label} must be unlinked')
        else:
            try:
                info = target.lstat()
            except OSError:
                raise UpdateJournalError(f'{label} is unreadable') from None
            _require(stat.S_ISREG(info.st_mode), f'{label} must be a regular file')
            _require(info.st_size <= limit, f'{label} is too large')
            raw = target.read_bytes()
        _require(len(raw) <= limit, f'{label} is too large')
        return json.loads(
            raw.decode('utf-8'), object_pairs_hook=unique_object,
            parse_constant=reject_constant)
    except UpdateJournalError:
        raise
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        if trusted:
            raise UpdateJournalError(f'{label} must be safe, owned JSON') from None
        raise UpdateJournalError(f'invalid JSON in {label}') from None


def _systemd_manager(host_name):
    """Return the local systemctl --user transport for CLI Linux runtimes."""
    return linux_services.Systemctl()


def _local_launchctl(domain, host_name):
    match = re.fullmatch(r'gui/([0-9]{1,10})', domain)
    _require(match is not None,
             f'CLI managed_jobs runtime requires a local gui/<uid> domain on {host_name}')
    _require(int(match.group(1)) == os.getuid(),
             f'CLI managed_jobs host identity does not match the local user on {host_name}')
    return service_lifecycle.Launchctl(('launchctl',), int(match.group(1)))


class _ManagerFactoryBinding:
    """Opaque Python-API binding of one factory to one plan host."""

    __slots__ = ('_identity', '_host_name', '_host_spec', '_factory')

    def __init__(self, plan, host_name, factory):
        self._identity = (plan.get('deployment'), plan.get('revision'))
        self._host_name = host_name
        self._host_spec = plan['hosts'][host_name]
        self._factory = factory

    def _manager(self, plan, host_name):
        _require(
            self._identity == (plan.get('deployment'), plan.get('revision'))
            and self._host_name == host_name
            and self._host_spec == plan['hosts'][host_name]
            and callable(self._factory),
            'manager factory is bound to another host')
        manager = self._factory(host_name)
        _require(manager is not None, f'invalid manager factory result: {host_name}')
        return manager


def bind_manager_factory(plan, host_name, factory):
    """Explicitly bind a Python manager factory to one validated plan host."""
    _require(isinstance(plan, dict) and isinstance(plan.get('hosts'), dict)
             and host_name in plan['hosts'],
             'manager factory host is not in the release plan')
    _require(callable(factory), 'manager factory must be callable')
    return _ManagerFactoryBinding(plan, host_name, factory)


def _cli_runtime_host(plan, hosts, installer=False):
    """Build existing local managed runtimes from explicit validated JSON."""
    _require(isinstance(hosts, dict), 'runtime configuration must be a JSON object')
    _require(set(hosts) == set(plan['hosts']),
             'host configuration differs from release plan')
    runtimes = {}
    for host_name in sorted(plan['hosts']):
        spec = hosts[host_name]
        _require(isinstance(spec, dict), f'invalid host runtime: {host_name}')
        kind = spec.get('kind', 'managed_jobs')
        _require(kind in ('managed_jobs', 'linux_services'),
                 f'invalid host runtime kind: {host_name}')
        allowed = {'kind', 'home', 'stage'}
        if installer:
            allowed.add('verification')
        if kind == 'linux_services':
            allowed.update({'placement', 'check_local'})
            if installer:
                allowed.add('ssh')
        unknown = sorted(set(spec) - allowed)
        _require(not unknown,
                 f'unsupported runtime field "{unknown[0] if unknown else ""}" '
                 f'for {host_name}')
        for field in ('home', 'stage'):
            value = spec.get(field)
            _require(isinstance(value, str) and value and Path(value).is_absolute()
                     and '..' not in Path(value).parts,
                     f'invalid host {field}: {host_name}')
        if kind == 'linux_services':
            _require(isinstance(spec.get('placement'), dict),
                     f'invalid host placement: {host_name}')
            check_local = spec.get('check_local', True)
            _require(type(check_local) is bool, f'invalid host runtime: {host_name}')
            ssh = spec.get('ssh')
            if ssh is not None:
                _require(isinstance(ssh, dict) and 'runner' not in ssh,
                         f'invalid SSH staging configuration: {host_name}')
            runtimes[host_name] = {
                'kind': kind,
                'home': spec['home'],
                'stage': spec['stage'],
                'manager': None if ssh is not None else _systemd_manager(host_name),
                'placement': spec['placement'],
                'credential_check': None,
                'check_local': check_local,
            }
            if ssh is not None:
                runtimes[host_name]['ssh'] = dict(ssh)
            if 'verification' in spec:
                runtimes[host_name]['verification'] = spec['verification']
            continue
        runtimes[host_name] = {
            'home': spec['home'],
            'stage': spec['stage'],
            'launchctl': _local_launchctl(
                plan['hosts'][host_name]['domain'], host_name),
        }
        if 'verification' in spec:
            runtimes[host_name]['verification'] = spec['verification']
    return runtimes


def load_cli_runtimes(path, plan):
    """Validate explicit runtime JSON and bind hosts to plan identities."""
    hosts = _load_cli_json(path, JOURNAL_LIMIT, 'runtime configuration')
    return _cli_runtime_host(plan, hosts)


def load_installer_runtimes(path, plan, factory_binding):
    """Bind installer Linux transports to plan hosts.

    For an SSH runtime the bound factory returns a mapping containing ``runner``
    and ``remote_lifecycle``. The lifecycle attests its destination, effective
    port, runner and expected hostname in attributes with those same names
    (``ssh_destination``, ``effective_port``, ``ssh_runner``,
    ``expected_hostname``). Restore receives the journal's before observation as
    its snapshot; it must restore that generation or remove a new installation.
    """
    hosts = _load_cli_json(path, JOURNAL_LIMIT, 'runtime configuration', trusted=True)
    runtimes = _cli_runtime_host(plan, hosts, installer=True)
    linux_hosts = [
        host_name for host_name in sorted(runtimes)
        if runtimes[host_name].get('kind') == 'linux_services'
    ]
    for host_name in linux_hosts:
        binding = factory_binding
        if isinstance(factory_binding, dict):
            binding = factory_binding.get(host_name)
        _require(isinstance(binding, _ManagerFactoryBinding),
                 'installer requires an explicitly bound manager factory')
        adapter = binding._manager(plan, host_name)
        runtime = runtimes[host_name]
        if runtime.get('ssh') is None:
            runtime['manager'] = adapter
        else:
            _require(isinstance(adapter, dict) and set(adapter) == {'runner', 'remote_lifecycle'},
                     f'invalid SSH installer adapter: {host_name}')
            runtime['ssh']['runner'] = adapter['runner']
            runtime['remote_lifecycle'] = adapter['remote_lifecycle']
            _require_remote_binding(runtime, host_name)
    return runtimes


def _load_cli_runtimes(path, plan):
    return load_cli_runtimes(path, plan)


def _cli_parser():
    parser = argparse.ArgumentParser(
        prog='update_journal.py',
        description='Plan and drive a local managed update journal. '
                    'Runtimes come from explicit validated JSON; no code is loaded from it.')
    commands = parser.add_subparsers(dest='command', required=True)

    plan = commands.add_parser('plan', help='validate and store an immutable release plan')
    plan.add_argument('--deployment', required=True)
    plan.add_argument('--plan', required=True, help='explicit release plan JSON file')

    lifecycle = commands.add_parser('prepare-ssh-lifecycle',
                                    help='stage the fixed Linux lifecycle before release approval')
    lifecycle.add_argument('--stage', required=True, type=Path)
    lifecycle.add_argument('--gateway', required=True, type=Path)
    lifecycle.add_argument('--revision', required=True)

    status_command = commands.add_parser('status', help='print the journal summary')
    status_command.add_argument('--deployment', required=True)

    for name in ('preview', 'apply'):
        command = commands.add_parser(name, help=f'{name} the stored release plan')
        command.add_argument('--deployment', required=True)
        command.add_argument('--runtimes', required=True,
                             help='explicit per-host runtime JSON file')

    for name in ('resume', 'rollback'):
        command = commands.add_parser(name, help=f'{name} an existing update journal')
        command.add_argument('--deployment', required=True)
        command.add_argument('--runtimes', required=True,
                             help='explicit per-host runtime JSON file')
        command.add_argument('--apply', action='store_true',
                             help='perform changes; otherwise preview only')
    return parser


def _emit(value, stream=None):
    text = json.dumps(
        value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
    print(text, file=sys.stdout if stream is None else stream)


def main(argv=None):
    """Command-line entry point returning an exit status instead of raising."""
    args = _cli_parser().parse_args(argv)
    try:
        if args.command == 'prepare-ssh-lifecycle':
            _emit(prepare_ssh_lifecycle(args.stage, args.gateway, args.revision))
            return 0
        if args.command == 'plan':
            plan = validate_plan(_load_cli_json(args.plan, PLAN_LIMIT, 'release plan'))
            identifier = write_plan(args.deployment, plan)
            _emit({
                'status': 'planned',
                'plan': identifier,
                'deployment': plan['deployment'],
                'revision': plan['revision'],
            })
            return 0
        if args.command == 'status':
            summary = status(args.deployment)
            _emit({
                'status': 'ok',
                'phase': summary['phase'],
                'journal': None if summary['phase'] == 'absent' else summary,
            })
            return 0
        plan = read_plan(args.deployment)
        hosts = _load_cli_runtimes(args.runtimes, plan)
        if args.command == 'preview':
            result = preview(args.deployment, hosts)
        elif args.command == 'apply':
            result = apply(args.deployment, hosts)
        elif args.command == 'resume':
            result = resume(args.deployment, hosts, apply=args.apply)
        else:
            result = rollback(args.deployment, hosts, apply=args.apply)
        _emit(result)
        return 0
    except (UpdateJournalError, OSError, ValueError, KeyError, TypeError,
            RecursionError) as exc:
        message = str(exc) or exc.__class__.__name__
        _emit({
            'status': 'error',
            'message': message,
            'failure': getattr(exc, 'failure', None),
        }, stream=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
