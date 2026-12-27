#!/usr/bin/env python3
"""Isolated live macOS acceptance for managed LaunchAgent lifecycle changes.

Uses the real /bin/launchctl in the current unprivileged user's GUI domain, but
only with freshly generated labels, harmless never-scheduled jobs and a
disposable temporary home. It never reads or changes the user's LaunchAgents
or configuration directories.
"""

import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import stat
import sys
import tempfile

if __name__ == '__main__':
    sys.dont_write_bytecode = True

import managed_jobs
from preview_install import preview
import service_lifecycle
from service_lifecycle import Launchctl, inspect_lifecycle, manage
import stage_launchagents

LABEL_PREFIX = 'local.opencodestack.acceptance-'
STATE = service_lifecycle.STATE
ARTIFACTS_V1 = {
    '.config/rex/gateway/runtime/acceptance.json': (
        b'{"generation":"v1","mode":600}\n', 0o600),
    '.local/state/opencode/acceptance-helper.sh': (b'#!/bin/sh\nexit 0\n', 0o700),
}
ARTIFACTS_V2 = {
    '.config/rex/gateway/runtime/acceptance.json': (
        b'{"generation":"v2","mode":700}\n', 0o700),
    '.local/share/opencode/acceptance-extra.json': (
        b'{"generation":"v2","extra":true}\n', 0o600),
}


class AcceptanceError(ValueError):
    """A safe diagnostic for a failed acceptance check."""


def expect(condition, message):
    if not condition:
        raise AcceptanceError(message)


@contextmanager
def generated_job_names(names):
    """Allow only this run's generated job names for the managed-file code."""
    original = managed_jobs.JOBS
    managed_jobs.JOBS = set(names)
    try:
        yield
    finally:
        managed_jobs.JOBS = original


class InterruptAfterChange:
    """Delegate to real launchctl and interrupt after one real mutation."""

    def __init__(self, inner):
        self.inner = inner
        self.triggered = False

    @property
    def domain(self):
        return self.inner.domain

    def loaded(self, path):
        return self.inner.loaded(path)

    def change(self, path, active):
        self.inner.change(path, active)
        if not self.triggered:
            self.triggered = True
            raise KeyboardInterrupt('intentional acceptance interruption')


class InterruptOnActivation:
    """Delegate to real launchctl and interrupt after one real bootstrap."""

    def __init__(self, inner):
        self.inner = inner
        self.triggered = False

    @property
    def domain(self):
        return self.inner.domain

    def loaded(self, path):
        return self.inner.loaded(path)

    def change(self, path, active):
        self.inner.change(path, active)
        if active and not self.triggered:
            self.triggered = True
            raise KeyboardInterrupt('intentional acceptance upgrade interruption')


class InterruptingOS:
    """Module proxy that interrupts after the first verified plist unlink."""

    def __init__(self, inner, names):
        self._inner = inner
        self._names = set(names)
        self._unlinked = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def unlink(self, path, *args, **kwargs):
        result = self._inner.unlink(path, *args, **kwargs)
        if str(path) in self._names:
            self._unlinked += 1
            if self._unlinked == 1:
                raise KeyboardInterrupt('intentional acceptance file-removal interruption')
        return result


def _snapshot(root):
    result = {}
    for path in sorted(root.rglob('*')):
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            value = ('symlink', os.readlink(path))
        elif stat.S_ISDIR(info.st_mode):
            value = ('directory', mode, info.st_ino)
        else:
            value = ('file', mode, info.st_ino, info.st_nlink, path.read_bytes())
        result[path.relative_to(root).as_posix()] = value
    return result


def _write_fixture(path, data, mode=0o600):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


def _make_stage(root, labels, version, artifacts=None):
    gateway = root / ('gateway-v' + version)
    gateway.mkdir(mode=0o700)
    for label in labels:
        plist = {
            'Label': label,
            'ProgramArguments': ['/usr/bin/true', '__OPENCODE_STACK_GATEWAY__/noop'],
            'EnvironmentVariables': {'OPENCODE_STACK_ACCEPTANCE_VERSION': version},
            'RunAtLoad': False,
            'KeepAlive': False,
        }
        (gateway / (label + '.plist')).write_bytes(plistlib.dumps(plist))
    destination = root / ('stage-v' + version)
    stage_launchagents.stage(gateway, destination, record_ownership=True)
    if artifacts is not None:
        manifest = destination.with_name(destination.name + '.ownership.json')
        record = json.loads(manifest.read_bytes())
        artifacts_dir = destination / managed_jobs.ARTIFACTS
        artifacts_dir.mkdir(mode=0o700)
        specs = {}
        for index, (path, (data, mode)) in enumerate(sorted(artifacts.items())):
            source = f'source-{index}'
            (artifacts_dir / source).write_bytes(data)
            (artifacts_dir / source).chmod(0o600)
            specs[path] = {'source': source, 'sha256': sha256(data).hexdigest(), 'mode': mode}
        record = {'version': 2, 'jobs': record['jobs'], 'artifacts': specs}
        manifest.write_bytes((json.dumps(record, indent=2, sort_keys=True) + '\n').encode())
        manifest.chmod(0o600)
    return destination


def _check_protected(protected, home):
    for relative, expected in protected.items():
        path = home / relative
        expect(path.is_file() and not path.is_symlink(), f'protected fixture changed: {relative}')
        info = path.lstat()
        actual = (stat.S_IMODE(info.st_mode), info.st_ino, path.read_bytes())
        expect(actual == expected, f'protected fixture changed: {relative}')


def _check_artifacts(home, artifacts, inodes=None):
    result = {}
    for relative, (data, mode) in sorted(artifacts.items()):
        path = home / relative
        expect(path.is_file() and not path.is_symlink(),
               f'managed artifact missing or redirected: {relative}')
        info = path.lstat()
        expect(path.read_bytes() == data and stat.S_IMODE(info.st_mode) == mode
               and info.st_nlink == 2,
               f'managed artifact content, mode or anchor drifted: {relative}')
        if inodes is not None:
            expect(info.st_ino == inodes[relative], f'managed artifact inode changed: {relative}')
        result[relative] = info.st_ino
    return result


def _run_checks(launchctl, root, token):
    checks = []
    home = root / 'home'
    home.mkdir(mode=0o700)
    labels = sorted([f'{LABEL_PREFIX}{token}-a', f'{LABEL_PREFIX}{token}-b'])
    names = [label + '.plist' for label in labels]
    agents = home / 'Library' / 'LaunchAgents'
    library = home / 'Library'
    library.mkdir(mode=0o700)
    library.chmod(0o700)
    agents.mkdir(mode=0o700)
    agents.chmod(0o700)

    fixture_files = {
        '.config/opencode/opencode.json': b'{"model":"existing/model","memory":"keep"}\n',
        '.config/opencode/skills/existing/SKILL.md': b'---\nname: existing\n---\nkeep\n',
        '.config/rex/gateway-private/gateway.env': b'FIXTURE_ONLY=acceptance\n',
        '.config/rex/gateway/runtime/profiles/existing.json': b'{"profile":"existing"}\n',
        '.engram/opencode-policy/engram/memory.json': b'{"memory":"keep","profile":"existing"}\n',
        '.local/share/opencode/auth.json': (
            b'{"fixture-provider":{"type":"fixture","key":"fixture-only"}}\n'
        ),
        '.local/share/opencode/storage/permission/existing.json': (
            b'{"permission":"allow","fixture":true}\n'
        ),
        '.local/share/opencode/storage/session/existing.json': (
            b'{"id":"ses_existing","memory":"keep"}\n'
        ),
        '.local/state/opencode/memory.json': b'{"memory":"keep"}\n',
        '.local/state/opencode/routing/outcomes.jsonl': (
            b'{"task":"existing","outcome":"keep"}\n'
        ),
    }
    protected = {}
    for relative, data in fixture_files.items():
        path = home / relative
        _write_fixture(path, data)
        info = path.lstat()
        protected[relative] = (stat.S_IMODE(info.st_mode), info.st_ino, data)
    unrelated = agents / ('unrelated-' + token + '.plist')
    _write_fixture(unrelated, b'unrelated sentinel\n')
    info = unrelated.lstat()
    protected[unrelated.relative_to(home).as_posix()] = (
        stat.S_IMODE(info.st_mode), info.st_ino, b'unrelated sentinel\n')

    stage_v1 = _make_stage(root, labels, '1', ARTIFACTS_V1)
    stage_v2 = _make_stage(root, labels, '2', ARTIFACTS_V2)
    stage_v2_before = _snapshot(stage_v2)
    v1_units = names + sorted(ARTIFACTS_V1)
    v2_units = names + sorted(ARTIFACTS_V2)
    agents_paths = {name: agents / name for name in names}
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is False,
               'generated label is already registered; refusing to touch it')
    checks.append('generated_labels_absent_before_run')

    home_before = _snapshot(home)
    message = managed_jobs.manage(home, stage_v1, 'preview')
    expect(message == 'Would provision: ' + ', '.join(v1_units),
           'fresh managed-file preview did not describe the generated batch')
    expect(_snapshot(home) == home_before, 'managed-file preview changed the disposable home')
    message = manage(home, launchctl, 'activate')
    expect('No managed backup' in message, 'lifecycle preview did not refuse without a batch')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is False,
               'preview registered a generated job')
    checks.append('fresh_previews_are_read_only')

    message = managed_jobs.manage(home, stage_v1, 'apply')
    expect('Provisioned batch: ' in message, 'managed-file apply did not provision the batch')
    for name in names:
        path = agents_paths[name]
        staged = (stage_v1 / name).read_bytes()
        expect(path.read_bytes() == staged and not path.is_symlink(),
               'provisioned plist differs from the verified stage')
        info = path.lstat()
        expect(info.st_nlink == 2 and stat.S_IMODE(info.st_mode) == 0o600,
               'provisioned plist is not a private two-link anchor')
        expect(launchctl.loaded(path) is False, 'file apply registered a generated job')
    inodes = {name: agents_paths[name].lstat().st_ino for name in names}
    artifact_inodes_v1 = _check_artifacts(home, ARTIFACTS_V1)
    message = managed_jobs.manage(home, stage_v1, 'apply')
    expect('All jobs already provisioned' in message, 'completed file apply was not idempotent')
    expect(inodes == {name: agents_paths[name].lstat().st_ino for name in names},
           'repeated file apply replaced provisioned plists')
    _check_artifacts(home, ARTIFACTS_V1, artifact_inodes_v1)
    report = preview(home)
    expect(report['managed_launchagents'] == {
        'status': 'applied', 'jobs': names, 'live_jobs': names},
        'preview did not report the verified file batch')
    expect(set(report['managed_candidates']) == {
        'Library/LaunchAgents/' + name for name in names},
        'preview did not list only the verified managed jobs')
    expect(report['managed_lifecycle']['status'] == 'absent',
           'preview reported an unexpected lifecycle journal')
    _check_protected(protected, home)
    checks.append('file_provision_and_preview')
    checks.append('artifact_provision_and_preview')

    home_before = _snapshot(home)
    message = manage(home, launchctl, 'activate')
    expect(message.startswith(f'Would bootstrap {launchctl.domain}: '),
           'activation preview did not describe the generated batch')
    expect(_snapshot(home) == home_before, 'activation preview changed the disposable home')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is False,
               'activation preview registered a generated job')
    checks.append('activation_preview_read_only')

    interrupter = InterruptAfterChange(launchctl)
    try:
        manage(home, interrupter, 'activate', True)
        raise AcceptanceError('activation interruption did not propagate')
    except KeyboardInterrupt:
        pass
    expect(interrupter.triggered, 'activation interruption did not reach a real mutation')
    expect(launchctl.loaded(agents_paths[names[0]]) is True,
           'first generated job was not registered before interruption')
    expect(launchctl.loaded(agents_paths[names[1]]) is False,
           'second generated job registered despite interruption')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'interrupted', 'active': False, 'pending': [names[0]]},
        'activation interruption did not retain pending journal state')
    checks.append('activation_interruption_journal')

    home_before = _snapshot(home)
    message = manage(home, launchctl, 'recover')
    expect(message.startswith('Would restore '), 'recover preview did not describe restoration')
    expect(_snapshot(home) == home_before, 'recover preview changed the disposable home')
    expect(launchctl.loaded(agents_paths[names[0]]) is True
           and launchctl.loaded(agents_paths[names[1]]) is False,
           'recover preview changed generated registrations')
    message = manage(home, launchctl, 'recover', True)
    expect(message.startswith('Restored registrations'),
           'recover did not restore the prior absent registrations')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is False,
               'recover left a generated job registered')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'valid', 'active': False, 'pending': []},
        'recover did not commit the restored journal state')
    checks.append('activation_interruption_recovered')

    message = manage(home, launchctl, 'activate', True)
    expect('registrations loaded' in message, 'activation did not load the generated batch')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'activated generated job is not registered')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'valid', 'active': True, 'pending': []},
        'activation did not commit the active journal state')
    message = manage(home, launchctl, 'activate', True)
    expect('registrations loaded' in message, 'repeated activation was not idempotent')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'repeated activation changed generated registrations')
    checks.append('activation_actual_launchctl')

    unmanaged_extra = home / '.local/share/opencode/acceptance-extra.json'
    _write_fixture(unmanaged_extra, b'unmanaged artifact sentinel\n')
    home_before = _snapshot(home)
    try:
        manage(home, launchctl, 'upgrade', stage=stage_v2)
        raise AcceptanceError('unmanaged artifact path was unexpectedly accepted')
    except ValueError as exc:
        expect('unmanaged artifact already exists' in str(exc),
               'unmanaged artifact refusal did not name the ownership check')
    expect(_snapshot(home) == home_before, 'unmanaged artifact refusal changed the home')
    expect(_snapshot(stage_v2) == stage_v2_before, 'unmanaged artifact refusal changed the stage')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'unmanaged artifact refusal changed generated registrations')
    unmanaged_extra.unlink()
    checks.append('upgrade_refuses_unmanaged_artifact')

    drifted_artifact = home / '.config/rex/gateway/runtime/acceptance.json'
    drifted_data, drifted_mode = ARTIFACTS_V1['.config/rex/gateway/runtime/acceptance.json']
    home_before = _snapshot(home)
    drifted_artifact.write_bytes(b'{"generation":"drifted"}\n')
    try:
        try:
            manage(home, launchctl, 'upgrade', stage=stage_v2)
            raise AcceptanceError('drifted managed artifact was unexpectedly accepted')
        except ValueError as exc:
            expect('drifted artifact' in str(exc),
                   'drifted artifact refusal did not name the ownership check')
        expect(_snapshot(stage_v2) == stage_v2_before, 'drift refusal changed the new stage')
        expect(not (agents / managed_jobs.BACKUP / managed_jobs.UPGRADING).exists()
               and not (agents / managed_jobs.BACKUP / managed_jobs.PREVIOUS).exists(),
               'drift refusal marked the retained batch for upgrade')
        for name in names:
            expect(launchctl.loaded(agents_paths[name]) is True,
                   'drift refusal changed generated registrations')
    finally:
        drifted_artifact.write_bytes(drifted_data)
        drifted_artifact.chmod(drifted_mode)
    expect(_snapshot(home) == home_before, 'drift refusal left the disposable home changed')
    expect(managed_jobs.inspect_batch(home)['status'] == 'applied',
           'restored artifact did not verify as applied')
    checks.append('upgrade_refuses_drifted_artifact')

    home_before = _snapshot(home)
    message = manage(home, launchctl, 'upgrade', stage=stage_v2)
    expect(message == (
        f'Would upgrade {launchctl.domain} managed batch (boot out and bootstrap): '
        + ', '.join(v2_units) + '; previous generation retained for downgrade.'),
        'upgrade preview did not describe the generated batch')
    expect(_snapshot(home) == home_before, 'upgrade preview changed the disposable home')
    expect(_snapshot(stage_v2) == stage_v2_before, 'upgrade preview changed the new stage')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'upgrade preview changed generated registrations')
    checks.append('upgrade_preview_read_only')

    upgrader = InterruptOnActivation(launchctl)
    try:
        manage(home, upgrader, 'upgrade', True, stage_v2)
        raise AcceptanceError('upgrade interruption did not propagate')
    except KeyboardInterrupt:
        pass
    expect(upgrader.triggered, 'upgrade interruption did not reach a real activation')
    for name in names:
        expect(agents_paths[name].read_bytes() == (stage_v2 / name).read_bytes(),
               'upgraded plist was not published before bootstrap interruption')
    expect(launchctl.loaded(agents_paths[names[0]]) is True,
           'first upgraded job was not registered before interruption')
    expect(launchctl.loaded(agents_paths[names[1]]) is False,
           'second upgraded job registered despite interruption')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'interrupted', 'active': True, 'pending': names},
        'upgrade interruption did not retain pending journal state')
    _check_artifacts(home, ARTIFACTS_V2)
    expect(not (home / '.local/state/opencode/acceptance-helper.sh').exists(),
           'upgraded batch left the obsolete artifact behind before interruption')
    checks.append('upgrade_interruption_journal')

    home_before = _snapshot(home)
    message = manage(home, launchctl, 'recover')
    expect(message == (
        f'Would restore the previous managed generation and {launchctl.domain} '
        'registrations to loaded.'), 'upgrade recover preview did not describe restoration')
    expect(_snapshot(home) == home_before, 'upgrade recover preview changed the disposable home')
    expect(launchctl.loaded(agents_paths[names[0]]) is True
           and launchctl.loaded(agents_paths[names[1]]) is False,
           'upgrade recover preview changed generated registrations')
    message = manage(home, launchctl, 'recover', True)
    expect(message == 'Restored previous managed generation and registrations.',
           'recover did not restore the previous managed generation')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'upgrade recovery did not restore a generated registration')
        expect(agents_paths[name].read_bytes() == (stage_v1 / name).read_bytes(),
               'upgrade recovery did not restore the previous verified plist')
    _check_artifacts(home, ARTIFACTS_V1, artifact_inodes_v1)
    expect(not (home / '.local/share/opencode/acceptance-extra.json').exists(),
           'upgrade recovery left the new artifact behind')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'valid', 'active': True, 'pending': []},
        'upgrade recovery did not commit the restored journal state')
    expect(not (agents / managed_jobs.BACKUP / managed_jobs.PREVIOUS).exists(),
           'upgrade recovery retained the previous generation')
    expect(not (agents / managed_jobs.BACKUP / managed_jobs.UPGRADING).exists(),
           'upgrade recovery retained the interruption marker')
    checks.append('upgrade_interruption_recovered')

    message = manage(home, launchctl, 'upgrade', True, stage_v2)
    expect(message == (
        f'{launchctl.domain} upgraded; registrations loaded; '
        'previous generation retained.'), 'upgrade did not complete on the generated batch')
    for name in names:
        expect(agents_paths[name].read_bytes() == (stage_v2 / name).read_bytes(),
               'upgrade did not publish the new verified plist')
        expect(agents_paths[name].stat().st_nlink == 2,
               'upgraded plist is not a private two-link anchor')
        expect(launchctl.loaded(agents_paths[name]) is True,
               'upgrade did not register a generated job')
    _check_artifacts(home, ARTIFACTS_V2)
    expect(not (home / '.local/state/opencode/acceptance-helper.sh').exists(),
           'upgrade left the obsolete artifact behind')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'valid', 'active': True, 'pending': []},
        'upgrade did not commit the active journal state')
    expect((agents / managed_jobs.BACKUP / managed_jobs.PREVIOUS / 'jobs').is_dir(),
           'upgrade did not retain the previous generation')
    expect((agents / managed_jobs.BACKUP / managed_jobs.PREVIOUS / 'artifacts').is_dir(),
           'upgrade did not retain the previous artifact generation')
    report = preview(home)
    expect(report['managed_launchagents'] == {
        'status': 'applied', 'jobs': names, 'live_jobs': names},
        'preview did not report the applied upgraded batch')
    expect(not report['blocked'], 'preview unexpectedly blocked the applied upgraded batch')
    _check_protected(protected, home)
    expect(_snapshot(stage_v2) == stage_v2_before, 'upgrade changed the new stage')
    checks.append('upgrade_actual_launchctl')

    home_before = _snapshot(home)
    message = manage(home, launchctl, 'downgrade')
    expect(message == (
        f'Would downgrade {launchctl.domain} managed batch (boot out and bootstrap): '
        + ', '.join(v1_units) + '; previous generation restored.'),
        'downgrade preview did not describe the generated batch')
    expect(_snapshot(home) == home_before, 'downgrade preview changed the disposable home')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'downgrade preview changed generated registrations')
    checks.append('downgrade_preview_read_only')

    message = manage(home, launchctl, 'downgrade', True)
    expect(message == (
        f'{launchctl.domain} downgraded; registrations loaded; '
        'previous generation restored.'), 'downgrade did not restore the previous generation')
    for name in names:
        expect(agents_paths[name].read_bytes() == (stage_v1 / name).read_bytes(),
               'downgrade did not restore the previous verified plist')
        expect(launchctl.loaded(agents_paths[name]) is True,
               'downgrade did not restore a generated registration')
    _check_artifacts(home, ARTIFACTS_V1, artifact_inodes_v1)
    expect(not (home / '.local/share/opencode/acceptance-extra.json').exists(),
           'downgrade left the newer artifact behind')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'valid', 'active': True, 'pending': []},
        'downgrade did not commit the active journal state')
    expect(not (agents / managed_jobs.BACKUP / managed_jobs.PREVIOUS).exists(),
           'downgrade retained the previous generation')
    _check_protected(protected, home)
    checks.append('downgrade_actual_launchctl')
    checks.append('downgrade_restores_artifacts')

    home_before = _snapshot(home)
    try:
        managed_jobs.manage(home, stage_v2, 'apply')
        raise AcceptanceError('active batch upgrade was unexpectedly accepted')
    except ValueError as exc:
        expect('lifecycle journal' in str(exc) or 'service_lifecycle' in str(exc),
               'active upgrade refusal did not point to the lifecycle command')
    expect(_snapshot(home) == home_before, 'refused active upgrade changed the disposable home')
    expect(_snapshot(stage_v2) == stage_v2_before, 'refused active upgrade changed the new stage')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'refused active upgrade changed registered jobs')
    checks.append('active_upgrade_refused')

    home_before = _snapshot(home)
    message = manage(home, launchctl, 'rollback')
    expect(message.startswith(f'Would boot out {launchctl.domain}: '),
           'rollback preview did not describe the generated batch')
    expect(_snapshot(home) == home_before, 'rollback preview changed the disposable home')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'rollback preview changed generated registrations')
    checks.append('rollback_preview_read_only')

    interrupter = InterruptAfterChange(launchctl)
    try:
        manage(home, interrupter, 'rollback', True)
        raise AcceptanceError('rollback interruption did not propagate')
    except KeyboardInterrupt:
        pass
    expect(interrupter.triggered, 'rollback interruption did not reach a real mutation')
    expect(launchctl.loaded(agents_paths[names[0]]) is False
           and launchctl.loaded(agents_paths[names[1]]) is True,
           'rollback interruption did not leave the expected partial registration')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'interrupted', 'active': True, 'pending': [names[0]]},
        'rollback interruption did not retain pending journal state')
    checks.append('rollback_interruption_journal')

    message = manage(home, launchctl, 'recover', True)
    expect(message.startswith('Restored registrations'),
           'recover did not restore prior active registrations')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'recover did not restore a generated job')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'valid', 'active': True, 'pending': []},
        'rollback interruption recovery did not commit active state')
    checks.append('rollback_interruption_recovered')

    message = manage(home, launchctl, 'rollback', True)
    expect('registrations absent' in message, 'rollback did not boot out the generated batch')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is False,
               'rollback left a generated job registered')
        path = agents_paths[name]
        expect(path.is_file() and path.read_bytes() == (stage_v1 / name).read_bytes(),
               'rollback did not retain the verified live plist')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'valid', 'active': False, 'pending': []},
        'rollback did not commit the inactive journal state')
    _check_artifacts(home, ARTIFACTS_V1, artifact_inodes_v1)
    message = manage(home, launchctl, 'rollback', True)
    expect('registrations absent' in message, 'repeated rollback was not idempotent')
    checks.append('rollback_retains_files')

    message = manage(home, launchctl, 'activate', True)
    expect('registrations loaded' in message, 'reactivation did not load the generated batch')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'reactivated generated job is not registered')
    home_before = _snapshot(home)
    message = manage(home, launchctl, 'uninstall')
    expect(message.startswith(f'Would boot out {launchctl.domain}: ')
           and 'would remove verified live plist files' in message,
           'uninstall preview did not describe runtime and file changes')
    expect(_snapshot(home) == home_before, 'uninstall preview changed the disposable home')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'uninstall preview changed generated registrations')
    checks.append('uninstall_preview_read_only')

    interrupter = InterruptAfterChange(launchctl)
    try:
        manage(home, interrupter, 'uninstall', True)
        raise AcceptanceError('uninstall bootout interruption did not propagate')
    except KeyboardInterrupt:
        pass
    expect(interrupter.triggered, 'uninstall interruption did not reach a real mutation')
    expect(launchctl.loaded(agents_paths[names[0]]) is False
           and launchctl.loaded(agents_paths[names[1]]) is True,
           'uninstall interruption did not leave the expected partial registration')
    for name in names:
        expect(agents_paths[name].is_file(), 'uninstall interruption removed a plist before bootout')
    _check_artifacts(home, ARTIFACTS_V1, artifact_inodes_v1)
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'interrupted', 'active': True, 'pending': [names[0]]},
        'uninstall interruption did not retain pending journal state')
    checks.append('uninstall_bootout_interruption_journal')

    message = manage(home, launchctl, 'recover', True)
    expect(message.startswith('Restored registrations'),
           'recover did not restore registrations after uninstall interruption')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'recover did not restore a generated job after uninstall interruption')
    checks.append('uninstall_bootout_interruption_recovered')

    original_os = service_lifecycle.os
    service_lifecycle.os = InterruptingOS(original_os, names)
    try:
        try:
            manage(home, launchctl, 'uninstall', True)
            raise AcceptanceError('uninstall file-removal interruption did not propagate')
        except KeyboardInterrupt:
            pass
    finally:
        service_lifecycle.os = original_os
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is False,
               'uninstall file interruption left a generated job registered')
    expect(not agents_paths[names[0]].exists(), 'first plist was not removed before interruption')
    expect(agents_paths[names[1]].is_file(), 'second plist was removed despite interruption')
    _check_artifacts(home, ARTIFACTS_V1, artifact_inodes_v1)
    expect((agents / managed_jobs.BACKUP / 'rollback').is_dir(),
           'uninstall file interruption did not retain the rollback marker')
    expect(managed_jobs.inspect_batch(home)['status'] == 'interrupted',
           'uninstall file interruption was not reported as resumable')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'valid', 'active': False, 'pending': []},
        'uninstall file interruption lost the inactive journal state')
    checks.append('uninstall_file_interruption_resumable')

    home_before = _snapshot(home)
    message = manage(home, launchctl, 'uninstall')
    expect('would remove verified live plist files' in message,
           'uninstall resume preview did not describe remaining file removal')
    expect(_snapshot(home) == home_before, 'uninstall resume preview changed the home')
    message = manage(home, launchctl, 'uninstall', True)
    expect('Uninstalled managed LaunchAgents' in message,
           'uninstall did not resume file removal')
    for name in names:
        expect(not agents_paths[name].exists(), 'uninstall left a generated plist behind')
        expect(launchctl.loaded(agents_paths[name]) is False,
               'uninstall left a generated job registered')
    for relative in ARTIFACTS_V1:
        expect(not (home / relative).exists(), f'uninstall left a managed artifact behind: {relative}')
    expect(not (home / '.local/share/opencode/acceptance-extra.json').exists(),
           'uninstall left a newer generation artifact behind')
    expect((agents / managed_jobs.BACKUP / 'rolled-back').is_dir(),
           'uninstall did not retain the rolled-back backup')
    expect((agents / STATE).is_file(), 'uninstall did not retain the lifecycle journal')
    expect(inspect_lifecycle(home, launchctl.domain) == {
        'status': 'valid', 'active': False, 'pending': []},
        'uninstall did not commit the inactive journal state')
    home_before = _snapshot(home)
    message = manage(home, launchctl, 'uninstall', True)
    expect('already uninstalled' in message, 'repeated uninstall was not idempotent')
    expect(_snapshot(home) == home_before, 'repeated uninstall changed the disposable home')
    _check_protected(protected, home)
    checks.append('uninstall_retains_backup_and_fixtures')
    checks.append('opencode_state_preserved_after_uninstall')

    archived_backup = agents / (managed_jobs.BACKUP + '.v1-archive')
    archived_journal = agents / (STATE + '.v1-archive')
    os.rename(agents / managed_jobs.BACKUP, archived_backup)
    os.rename(agents / STATE, archived_journal)
    message = managed_jobs.manage(home, stage_v2, 'apply')
    expect('Provisioned batch: ' in message, 'replacement batch did not provision after archive')
    for name in names:
        path = agents_paths[name]
        expected = (stage_v2 / name).read_bytes()
        expect(path.read_bytes() == expected and path.read_bytes() != (stage_v1 / name).read_bytes(),
               'replacement batch did not publish the upgraded plist')
        expect(launchctl.loaded(path) is False, 'replacement file apply registered a job')
    _check_artifacts(home, ARTIFACTS_V2)
    expect(not (home / '.local/state/opencode/acceptance-helper.sh').exists(),
           'replacement batch left the obsolete artifact behind')
    message = manage(home, launchctl, 'activate', True)
    expect('registrations loaded' in message, 'replacement batch did not activate')
    for name in names:
        expect(launchctl.loaded(agents_paths[name]) is True,
               'replacement generated job is not registered')
    message = manage(home, launchctl, 'uninstall', True)
    expect('Uninstalled managed LaunchAgents' in message,
           'replacement batch did not uninstall')
    for name in names:
        expect(not agents_paths[name].exists(), 'replacement uninstall left a plist behind')
        expect(launchctl.loaded(agents_paths[name]) is False,
               'replacement uninstall left a job registered')
    for relative in ARTIFACTS_V2:
        expect(not (home / relative).exists(),
               f'replacement uninstall left a managed artifact behind: {relative}')
    expect(archived_backup.is_dir() and archived_journal.is_file(),
           'archived prior batch records were not retained')
    _check_protected(protected, home)
    checks.append('archive_then_replacement_batch')
    checks.append('opencode_state_preserved_after_replacement')
    return {'status': 'passed', 'labels': labels, 'checks': checks}


def _cleanup(launchctl, agents, names):
    errors = []
    for name in names:
        path = agents / name
        try:
            loaded = launchctl.loaded(path)
        except Exception as exc:
            errors.append(f'cannot verify cleanup registration for {name}: {exc}')
            continue
        if not loaded:
            continue
        try:
            launchctl.change(path, False)
            if launchctl.loaded(path):
                errors.append(f'cleanup registration still loaded for {name}')
        except Exception as exc:
            errors.append(f'cannot boot out cleanup registration for {name}: {exc}')
    return errors


def run_acceptance(launchctl, *, work_parent=None, token=None):
    """Run all checks with a generated disposable home and clean up afterwards."""
    token = secrets.token_hex(8) if token is None else token
    labels = sorted([f'{LABEL_PREFIX}{token}-a', f'{LABEL_PREFIX}{token}-b'])
    names = [label + '.plist' for label in labels]
    root = Path(tempfile.mkdtemp(prefix='opencode-stack-lifecycle-', dir=work_parent))
    root = root.resolve(strict=True)
    os.chmod(root, 0o700)
    report = None
    failure = None
    try:
        with generated_job_names(names):
            report = _run_checks(launchctl, root, token)
    except BaseException as exc:
        failure = exc
    finally:
        cleanup_errors = _cleanup(launchctl, root / 'home' / 'Library' / 'LaunchAgents', names)
        if not cleanup_errors:
            shutil.rmtree(root)
        else:
            cleanup_errors.append(f'temporary root retained for inspection: {root}')
    if failure is not None:
        if cleanup_errors:
            raise AcceptanceError(f'{failure}; cleanup failed: ' + '; '.join(cleanup_errors)) from None
        raise failure
    if cleanup_errors:
        raise AcceptanceError('cleanup failed: ' + '; '.join(cleanup_errors))
    report['temporary_root_removed'] = True
    return report


def main(argv=None, *, platform=sys.platform, uid=os.getuid(), euid=os.geteuid(),
         launchctl_factory=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    if platform != 'darwin' or uid != euid or uid == 0:
        parser.error('requires macOS and the unprivileged account that owns the GUI session')
    if launchctl_factory is None:
        launchctl_factory = lambda: Launchctl(('/bin/launchctl',), uid)
    try:
        report = run_acceptance(launchctl_factory())
    except (OSError, ValueError, KeyboardInterrupt) as exc:
        print(f'Lifecycle acceptance failed: {exc}', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
