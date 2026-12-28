#!/usr/bin/env python3
"""Opt-in resumable journal for coordinating one managed update across hosts.

The existing gateway primitives preview, provision, recover and downgrade a
single host.  This module composes them behind an explicit shared release plan
and deployment journal.  It never activates itself, contacts a network, reads
credentials or invokes a real launchctl: callers supply host homes, stages and
launchctl-compatible transports.

The workflow is preview-first:

    plan = update_journal.build_plan(deployment, hosts)
    update_journal.write_plan(deployment_dir, plan)
    update_journal.preview(deployment_dir, runtimes)
    update_journal.apply(deployment_dir, runtimes)
    update_journal.resume(deployment_dir, runtimes, apply=True)
    update_journal.rollback(deployment_dir, runtimes, apply=True)

Only explicit ``apply=True`` paths mutate host state or the deployment journal.
"""

from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import stat

import managed_jobs
import service_lifecycle
import setup_service


PLAN_NAME = 'plan.json'
JOURNAL_NAME = 'journal.json'
PLAN_VERSION = 1
JOURNAL_VERSION = 1
PLAN_LIMIT = 1_000_000
JOURNAL_LIMIT = 4 * 1024 * 1024
FILE_LIMIT = 10_000_000
STAGE_COMPONENT = 'managed_jobs'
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
    shared = None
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
        if shared is None:
            shared = desired_map
        else:
            _require(desired_map == shared,
                     'hosts disagree on desired component revisions or integrity')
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
    shared = None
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
        if shared is None:
            shared = desired_map
        else:
            _require(desired_map == shared,
                     'hosts disagree on desired component revisions or integrity')
        normalized[host_name] = {'domain': spec['domain'], 'components': normalized_components}
    return validate_plan({
        'version': PLAN_VERSION,
        'deployment': deployment,
        'revision': resolve_revision(shared),
        'hosts': normalized,
    })


def _stage_snapshot(stage):
    stage = Path(stage)
    _require(isinstance(stage, Path) and stage.is_absolute() and '..' not in stage.parts,
             'stage must be an absolute path without parent traversal')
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


def stage_integrity(stage):
    """Verify a stage manifest and return the canonical integrity digest of its payload."""
    return _stage_snapshot(stage)[1]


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


def _input_status_ok(observation):
    return observation['inputs'].get('status') in ('absent', 'applied', 'rolled-back')


def _require_before_valid(observation, host_name):
    _require(observation['managed'].get('status') == 'applied',
             f'host {host_name} managed jobs are not applied and verified')
    _require(observation['lifecycle'] == {'status': 'valid', 'active': True, 'pending': []},
             f'host {host_name} lifecycle is not active and valid')
    _require(_input_status_ok(observation),
             f'host {host_name} private service inputs are not verified')


def _matches_desired(observation, snapshot):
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
    return (observation['managed'].get('status') == 'interrupted'
            or observation['lifecycle'].get('status') == 'interrupted')


def _interrupted_consistent(observation, before, snapshot):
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
        _require(isinstance(before, dict)
                 and set(before) == {'managed', 'lifecycle', 'inputs', 'files'}
                 and isinstance(before['managed'], dict)
                 and isinstance(before['lifecycle'], dict)
                 and isinstance(before['inputs'], dict)
                 and isinstance(before['files'], dict),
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
        _require(isinstance(spec, dict) and 'home' in spec and 'launchctl' in spec,
                 f'invalid host runtime: {host_name}')
        home = Path(spec['home'])
        _require(home.is_absolute() and '..' not in home.parts,
                 f'invalid host home: {host_name}')
        launchctl = spec['launchctl']
        _require(getattr(launchctl, 'domain', None) == plan['hosts'][host_name]['domain'],
                 f'host {host_name} launchctl domain differs from release plan')
        stage = spec.get('stage')
        if stage is not None:
            stage = Path(stage)
            _require(stage.is_absolute() and '..' not in stage.parts,
                     f'invalid host stage: {host_name}')
        elif require_stage:
            raise UpdateJournalError(f'host runtime has no stage: {host_name}')
        runtimes[host_name] = {'home': home, 'launchctl': launchctl, 'stage': stage}
    return runtimes


def _verify_stages(plan, runtimes):
    snapshots = {}
    for host_name in sorted(plan['hosts']):
        runtime = runtimes[host_name]
        snapshot, integrity = _stage_snapshot(runtime['stage'])
        component = plan['hosts'][host_name]['components'].get(STAGE_COMPONENT)
        _require(component is not None,
                 f'release plan has no {STAGE_COMPONENT} component for {host_name}')
        _require(integrity == component['integrity'],
                 f'staged artifacts do not match release plan integrity for {host_name}')
        snapshots[host_name] = snapshot
    return snapshots


def _record_failure(fd, plan, journal, host_name, operation, exc):
    message = str(exc) or exc.__class__.__name__
    journal['phase'] = 'failed'
    journal['hosts'][host_name]['status'] = 'failed'
    journal['hosts'][host_name]['error'] = message
    failure = {
        'host': host_name,
        'component': STAGE_COMPONENT,
        'operation': operation,
        'message': message,
    }
    journal['failure'] = failure
    _save_journal(fd, plan, journal)
    return UpdateJournalError(
        f'update {operation} failed on {host_name}: {message}', failure=failure)


def _perform_switch(fd, plan, runtimes, snapshots, journal, host_name):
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
        observation = _observe_host(
            runtime['home'], runtime['launchctl'].domain, snapshot=snapshots[host_name])
        _require(_matches_desired(observation, snapshots[host_name]),
                 f'host {host_name} state differs from desired release after switch')
    except (OSError, ValueError, RecursionError) as exc:
        raise _record_failure(fd, plan, journal, host_name, 'upgrade', exc) from exc
    host_journal['status'] = 'switched'
    host_journal['error'] = None
    _save_journal(fd, plan, journal)


def _update(stack, fd, plan, hosts, apply):
    runtimes = _validate_runtimes(plan, hosts, require_stage=True)
    snapshots = _verify_stages(plan, runtimes)
    journal = _load_journal(fd, plan)
    order = sorted(plan['hosts'])
    if journal is not None:
        if journal['phase'] == 'completed':
            for host_name in order:
                runtime = runtimes[host_name]
                observation = _observe_host(
                    runtime['home'], runtime['launchctl'].domain, snapshot=snapshots[host_name])
                _require(_matches_desired(observation, snapshots[host_name]),
                         f'live drift after completed release on {host_name}')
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
        observation = _observe_host(
            runtime['home'], runtime['launchctl'].domain, snapshot=snapshots[host_name])
        _require_before_valid(observation, host_name)
        _require(not _matches_desired(observation, snapshots[host_name]),
                 f'host {host_name} already matches desired release without a matching journal')
        observations[host_name] = observation
    previews = {}
    for host_name in order:
        runtime = runtimes[host_name]
        previews[host_name] = service_lifecycle.manage(
            runtime['home'], runtime['launchctl'], 'upgrade',
            apply=False, stage=runtime['stage'])
    if not apply:
        return {
            'status': 'preview',
            'message': 'Would update hosts: ' + ', '.join(order),
            'hosts': previews,
        }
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
    journal['phase'] = 'staged'
    for name in order:
        journal['hosts'][name]['status'] = 'staged'
    _save_journal(fd, plan, journal)
    results = {}
    for host_name in order:
        _perform_switch(fd, plan, runtimes, snapshots, journal, host_name)
        results[host_name] = 'upgraded'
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
    order = sorted(plan['hosts'])
    if journal['phase'] == 'completed':
        for host_name in order:
            runtime = runtimes[host_name]
            observation = _observe_host(
                runtime['home'], runtime['launchctl'].domain, snapshot=snapshots[host_name])
            _require(_matches_desired(observation, snapshots[host_name]),
                     f'live drift after completed release on {host_name}')
        return {
            'status': 'noop',
            'message': 'Release already completed; no changes.',
            'hosts': {name: 'already at desired release' for name in order},
        }
    if journal['phase'] == 'rolled-back':
        raise UpdateJournalError('release was rolled back; nothing to resume')
    actions = {}
    for host_name in order:
        runtime = runtimes[host_name]
        host_journal = journal['hosts'][host_name]
        status = host_journal['status']
        observation = _observe_host(
            runtime['home'], runtime['launchctl'].domain, snapshot=snapshots[host_name])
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
        operation = 'recover' if action == 'recover-upgrade' else 'upgrade'
        try:
            if action == 'recover-upgrade':
                service_lifecycle.manage(
                    runtime['home'], runtime['launchctl'], 'recover', apply=True)
                observation = _observe_host(
                    runtime['home'], runtime['launchctl'].domain,
                    snapshot=snapshots[host_name])
                _require(observation == host_journal['before'],
                         f'host {host_name} did not return to its previous state after recover')
                operation = 'upgrade'
            service_lifecycle.manage(
                runtime['home'], runtime['launchctl'], 'upgrade',
                apply=True, stage=runtime['stage'])
            observation = _observe_host(
                runtime['home'], runtime['launchctl'].domain, snapshot=snapshots[host_name])
            _require(_matches_desired(observation, snapshots[host_name]),
                     f'host {host_name} state differs from desired release after switch')
        except (OSError, ValueError, RecursionError) as exc:
            raise _record_failure(fd, plan, journal, host_name, operation, exc) from exc
        host_journal['status'] = 'switched'
        host_journal['error'] = None
        _save_journal(fd, plan, journal)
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
    order = sorted(plan['hosts'])
    if journal['phase'] == 'rolled-back':
        return {
            'status': 'noop',
            'message': 'Release already rolled back; no changes.',
            'hosts': {name: 'already rolled back' for name in order},
        }
    actions = {}
    observations = {}
    for host_name in order:
        runtime = runtimes[host_name]
        host_journal = journal['hosts'][host_name]
        status = host_journal['status']
        paths = sorted(host_journal['before']['files'])
        observation = _observe_host(
            runtime['home'], runtime['launchctl'].domain, file_paths=paths)
        observations[host_name] = observation
        equals_before = observation == host_journal['before']
        if status in ('pending', 'staged'):
            _require(equals_before, f'live drift on {host_name} before rollback')
            actions[host_name] = 'none'
        elif status == 'rolled-back':
            actions[host_name] = 'none'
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
            try:
                service_lifecycle.manage(
                    runtime['home'], runtime['launchctl'], action, apply=True)
                paths = sorted(host_journal['before']['files'])
                observation = _observe_host(
                    runtime['home'], runtime['launchctl'].domain, file_paths=paths)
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
