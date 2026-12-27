#!/usr/bin/env python3
"""Preview or change the launchd registration of a proven managed LaunchAgent batch."""

import argparse
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import pwd
from secrets import token_hex
import subprocess
import sys
import time

from managed_jobs import (ARTIFACTS, BACKUP, RECORD_LIMIT, SERVICE_JOURNAL_NAME,
                          UPGRADING, absolute_directory, artifact_parent,
                          batch_live_status, directory, downgrade_batch,
                          file_at, finish_upgrade, identity, inspect_artifact, inspect_job,
                          inspect_previous, mark, private_file, read_batch, read_json,
                          read_stage_batch, recover_upgrade_batch, require, upgrade_batch,
                          write_new)

STATE = SERVICE_JOURNAL_NAME


class LaunchctlTimeout(ValueError):
    pass


class Launchctl:
    def __init__(self, command, uid):
        self.command = command
        self.uid = uid
        self.domain = f'gui/{uid}'

    def run(self, *args):
        try:
            return subprocess.run([*self.command, *args], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, encoding='utf-8',
                                  errors='replace', timeout=30, check=False)
        except subprocess.TimeoutExpired as exc:
            raise LaunchctlTimeout(f'launchctl {args[0]} timed out') from exc

    def loaded(self, path):
        service = f'{self.domain}/{path.stem}'
        result = self.run('print', service)
        missing = f'Could not find service "{path.stem}" in domain for user gui: {self.uid}'
        if result.returncode == 113 and missing in result.stderr.splitlines():
            return False
        require(result.returncode == 0, f'cannot inspect {service} (exit {result.returncode})')
        lines = result.stdout.splitlines()
        paths = [line[len('\tpath = '):] for line in lines if line.startswith('\tpath = ')]
        require(lines and lines[0] == f'{service} = {{' and paths == [str(path)],
                f'cannot verify registered plist path for {service}')
        return True

    def change(self, path, active):
        args = ('bootstrap', self.domain, str(path)) if active else (
            'bootout', f'{self.domain}/{path.stem}')
        result = self.run(*args)
        require(result.returncode == 0, f'launchctl {args[0]} failed for {path.stem} '
                f'(exit {result.returncode})')


def validate_state(state, binding, names):
    require(type(state) is dict and state.keys() == {'binding', 'active', 'pending'}
            and state['binding'] == binding and type(state['active']) is bool
            and type(state['pending']) is list
            and state['pending'] == names[:len(state['pending'])],
            'invalid lifecycle journal or journal belongs to another batch/domain')
    return state


def read_state(target, binding, names):
    if file_at(target, STATE, RECORD_LIMIT, optional=True) is None:
        return {'binding': binding, 'active': False, 'pending': []}
    require(STATE in os.listdir(target), 'lifecycle journal spelling changed')
    state = read_json(private_file(target, STATE, RECORD_LIMIT))
    return validate_state(state, binding, names)


def lifecycle_directory(home):
    directory_path = home / 'Library' / 'LaunchAgents'
    # Normalize only the standard aliases accepted by managed_jobs.
    first = directory_path.parts[1]
    alias = Path('/') / first
    if sys.platform == 'darwin' and first in ('tmp', 'var') and alias.is_symlink():
        require(os.readlink(alias) == f'private/{first}', f'unexpected system alias: {alias}')
        directory_path = Path('/private').joinpath(*directory_path.parts[1:])
    return directory_path


def lifecycle_binding(directory_path, domain, target, backup, entries):
    target_id = identity(os.fstat(target))
    backup_id = identity(os.fstat(backup))
    return [1, domain, str(directory_path), list(backup_id),
            [list(inode) for inode, _ in entries.values()]]


def inspect_lifecycle(home, domain=None):
    """Return a read-only summary of the retained lifecycle journal for a batch."""
    if domain is None:
        domain = f'gui/{os.getuid()}'
    absent = {'status': 'absent', 'active': False, 'pending': []}
    unverified = {'status': 'unverified', 'active': False, 'pending': []}
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, home)
            fcntl.flock(home_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            library = directory(stack, home_fd, 'Library', optional=True)
            target = None if library is None else directory(
                stack, library, 'LaunchAgents', optional=True)
            if target is None:
                return absent
            try:
                os.stat(STATE, dir_fd=target, follow_symlinks=False)
            except FileNotFoundError:
                return absent
            except OSError:
                return unverified
            backup = directory(stack, target, BACKUP, private=True, optional=True)
            if backup is None:
                return unverified
            batch = read_batch(stack, backup, target)
            entries, phases = batch['jobs'], batch['phases']
            directory_path = lifecycle_directory(home)
            binding = lifecycle_binding(directory_path, domain, target, backup, entries)
            names = list(entries)
            try:
                raw = private_file(target, STATE, RECORD_LIMIT)
            except (OSError, ValueError):
                return unverified
            try:
                state = read_json(raw)
            except (ValueError, RecursionError):
                return {'status': 'drift', 'active': False, 'pending': []}
            if batch['upgrading']:
                bindings = [binding]
                if batch['previous'] is not None:
                    bindings.append(lifecycle_binding(
                        directory_path, domain, target, backup, batch['previous']['jobs']))
                try:
                    require(isinstance(state, dict) and state.keys() == {'binding', 'active', 'pending'}
                            and state['binding'] in bindings
                            and type(state['active']) is bool
                            and type(state['pending']) is list
                            and state['pending'] == names[:len(state['pending'])]
                            and (state['active'] or not state['pending']),
                            'invalid lifecycle journal')
                except (ValueError, TypeError, RecursionError):
                    return {'status': 'drift', 'active': False, 'pending': []}
                active, pending = state['active'], state['pending']
                return {'status': 'interrupted', 'active': active, 'pending': pending}
            try:
                state = validate_state(state, binding, names)
            except (ValueError, TypeError, RecursionError):
                return {'status': 'drift', 'active': False, 'pending': []}
            try:
                batch_live_status(stack, home_fd, target, backup, batch)
                if batch['previous'] is not None:
                    inspect_previous(stack, backup, batch['previous'])
            except (OSError, ValueError, RecursionError):
                return {'status': 'drift', 'active': False, 'pending': []}
            active, pending = state['active'], state['pending']
            inconsistent = (
                ('rolled-back' in phases and (active or pending))
                or ('rollback' in phases and active)
                or ('applied' not in phases and 'rollback' not in phases)
            )
            if inconsistent:
                return {'status': 'drift', 'active': active, 'pending': pending}
            if pending:
                return {'status': 'interrupted', 'active': active, 'pending': pending}
            return {'status': 'valid', 'active': active, 'pending': []}
    except (OSError, ValueError, RecursionError):
        return unverified


def save_state(target, state):
    # Unique names let recovery ignore an interrupted write without adopting it.
    scratch = STATE + '.' + token_hex(8) + '.tmp'
    write_new(target, scratch, json.dumps(state, sort_keys=True).encode('ascii') + b'\n')
    try:
        os.replace(scratch, STATE, src_dir_fd=target, dst_dir_fd=target)
    except OSError:
        os.unlink(scratch, dir_fd=target)
        raise
    os.fsync(target)


def manage(home, launchctl, action='activate', apply=False, stage=None):
    require(action in ('activate', 'rollback', 'recover', 'uninstall', 'upgrade', 'downgrade'),
            'unknown lifecycle action')
    require(action == 'upgrade' or stage is None, '--stage is only valid with upgrade')
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        fcntl.flock(home_fd, (fcntl.LOCK_EX if apply else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        library = directory(stack, home_fd, 'Library', optional=True)
        target = None if library is None else directory(stack, library, 'LaunchAgents', optional=True)
        backup = None if target is None else directory(stack, target, BACKUP, private=True, optional=True)
        if backup is None:
            require(file_at(target, STATE, RECORD_LIMIT, optional=True) is None,
                    'lifecycle journal has no managed backup; inspect manually')
            return 'No managed backup; no launchd jobs or files will be changed.'
        batch = read_batch(stack, backup, target)
        entries, phases, artifacts = batch['jobs'], batch['phases'], batch['artifacts']
        require('applied' in phases or 'rollback' in phases or batch['upgrading'],
                'finish provisioning with managed_jobs.py before changing registrations')
        names = list(entries)
        directory_path = lifecycle_directory(home)
        target_id = identity(os.fstat(target))
        backup_id = identity(os.fstat(backup))

        def raw_state():
            if file_at(target, STATE, RECORD_LIMIT, optional=True) is None:
                return None
            require(STATE in os.listdir(target), 'lifecycle journal spelling changed')
            return read_json(private_file(target, STATE, RECORD_LIMIT))

        def verify_dirs():
            # launchctl takes a pathname, not a directory descriptor.
            with ExitStack() as check:
                fd = absolute_directory(check, directory_path)
                anchor = directory(check, fd, BACKUP, private=True)
                require(identity(os.fstat(fd)) == target_id
                        and identity(os.fstat(anchor)) == backup_id, 'managed directories moved')

        def verify(name):
            verify_dirs()
            return inspect_job(target, backup, name, entries[name], phases)

        def verify_artifacts():
            if not artifacts:
                return
            anchors = directory(stack, backup, ARTIFACTS, private=True)
            for path, entry in artifacts.items():
                inspect_artifact(stack, home_fd, anchors, path, entry, phases)

        def verify_all():
            verify_dirs()
            for name in names:
                inspect_job(target, backup, name, entries[name], phases)
            verify_artifacts()
            if batch['previous'] is not None:
                inspect_previous(stack, backup, batch['previous'])

        def raw_loaded(name):
            verify_dirs()
            return launchctl.loaded(directory_path / name)

        def bootout_raw(name):
            if not raw_loaded(name):
                return
            launchctl.change(directory_path / name, False)
            deadline = time.monotonic() + 15
            while raw_loaded(name):
                if time.monotonic() >= deadline:
                    raise LaunchctlTimeout(f'waiting for bootout of {name} timed out')
                time.sleep(0.1)

        def probe(name):
            verify(name)
            return launchctl.loaded(directory_path / name)

        def expect(name, loaded):
            require(probe(name) == loaded, f'launchd registration drift for {name}: '
                    f'expected {"loaded" if loaded else "absent"}')

        def change(name, loaded):
            require(verify(name), f'missing managed file: {name}')
            launchctl.change(directory_path / name, loaded)
            if loaded:
                expect(name, True)
                return
            # bootout can return before the service disappears from launchctl
            # print. Recheck ownership on each poll and never repeat bootout.
            deadline = time.monotonic() + 15
            while probe(name):
                if time.monotonic() >= deadline:
                    raise LaunchctlTimeout(f'waiting for bootout of {name} timed out')
                time.sleep(0.1)

        def check_registrations():
            for name in names:
                if name in pending:
                    probe(name)  # Either state is possible, but a foreign path is not.
                else:
                    expect(name, active)

        def restore():
            check_registrations()
            for name in reversed(pending):
                if probe(name) != active:
                    change(name, active)
            for name in names:
                expect(name, active)
            save_state(target, {**state, 'pending': []})

        if batch['upgrading']:
            current_binding = lifecycle_binding(
                directory_path, launchctl.domain, target, backup, batch['jobs'])
            bindings = [current_binding]
            if batch['previous'] is not None:
                bindings.append(lifecycle_binding(
                    directory_path, launchctl.domain, target, backup, batch['previous']['jobs']))
            raw = raw_state()
            require(raw is not None, 'interrupted upgrade has no lifecycle journal; inspect manually')
            require(isinstance(raw, dict) and raw.keys() == {'binding', 'active', 'pending'}
                    and raw['binding'] in bindings and type(raw['active']) is bool
                    and type(raw['pending']) is list
                    and raw['pending'] == names[:len(raw['pending'])]
                    and (raw['active'] or not raw['pending']),
                    'invalid lifecycle journal for interrupted upgrade')
            original_active = raw['active']
            if action != 'recover':
                require(not apply, 'managed batch upgrade interrupted; preview recover, then run recover --apply')
                return 'Managed batch upgrade interrupted; preview recover, then run recover --apply.'
            if not apply:
                return (f'Would restore the previous managed generation and {launchctl.domain} '
                        f'registrations to {"loaded" if original_active else "absent"}.')
            old_entries = (batch['previous']['jobs'] if batch['previous'] is not None
                           else batch['jobs'])
            require(set(old_entries) == set(names),
                    'interrupted upgrade changed the managed LaunchAgent set; inspect manually')
            old_binding = lifecycle_binding(
                directory_path, launchctl.domain, target, backup, old_entries)
            for name in names:
                bootout_raw(name)
            # Commit the target binding before file recovery so another interruption can rerun.
            save_state(target, {
                'binding': old_binding, 'active': original_active,
                'pending': list(names) if original_active else [],
            })
            recovered = recover_upgrade_batch(stack, home_fd, target, backup)
            recovered_entries = recovered['jobs']
            require(list(recovered_entries) == names or set(recovered_entries) == set(names),
                    'interrupted upgrade changed the managed LaunchAgent set; inspect manually')
            old_binding = lifecycle_binding(
                directory_path, launchctl.domain, target, backup, recovered_entries)
            if original_active:
                save_state(target, {'binding': old_binding, 'active': True, 'pending': names})
                for name in names:
                    launchctl.change(directory_path / name, True)
                    require(raw_loaded(name), f'launchd registration failed to load for {name}')
                for name in names:
                    require(raw_loaded(name), f'launchd registration drift for {name}')
                save_state(target, {'binding': old_binding, 'active': True, 'pending': []})
            else:
                save_state(target, {'binding': old_binding, 'active': False, 'pending': []})
            finish_upgrade(stack, backup)
            return 'Restored previous managed generation and registrations.'

        binding = lifecycle_binding(directory_path, launchctl.domain, target, backup, entries)
        state = read_state(target, binding, names)
        active, pending = state['active'], state['pending']

        verify_all()
        if 'rollback' in phases:
            require(not active and not pending, 'file rollback began with a live lifecycle journal; '
                    'inspect manually before changing jobs')
            if 'rolled-back' in phases:
                for name in names:
                    expect(name, False)
                require(action != 'activate' or not apply,
                        'batch was uninstalled; archive the backup and journal before provisioning again')
                return 'Managed batch already uninstalled (file rollback complete).'
            require(action == 'uninstall' or not apply, 'file removal interrupted; rerun uninstall --apply')
            if action != 'uninstall':
                return 'File removal interrupted; preview with uninstall, then rerun uninstall --apply.'

        check_registrations()
        if pending:
            if action != 'recover':
                require(not apply, 'runtime operation interrupted; preview recover, then run recover --apply')
                return 'Runtime operation interrupted; preview recover, then run recover --apply.'
            if not apply:
                return f'Would restore {launchctl.domain} registrations to {"loaded" if active else "absent"}: ' + ', '.join(pending)
            restore()
            return 'Restored registrations to their state before the interrupted operation.'
        if action == 'recover':
            return 'No interrupted runtime operation.'

        if action in ('upgrade', 'downgrade'):
            require('applied' in phases and 'rollback' not in phases and 'rolled-back' not in phases,
                    'managed batch is not applied')
            if action == 'upgrade':
                require(stage is not None, 'upgrade requires --stage PATH')
                require(batch['previous'] is None,
                        'only one previous managed generation is retained; downgrade before upgrading again')
                staged_jobs, staged_artifacts = read_stage_batch(stack, stage)
                require(set(staged_jobs) == set(names),
                        'upgrade stage must contain the same LaunchAgent names')
                for path in staged_artifacts:
                    if path not in artifacts:
                        parent = artifact_parent(stack, home_fd, path)
                        if parent is not None:
                            require(file_at(parent, path.split('/')[-1], 256 * 1024,
                                            optional=True) is None,
                                    f'unmanaged artifact already exists: {path}')
                units = names + list(staged_artifacts)
                if not apply:
                    runtime = ('boot out and bootstrap' if active
                               else 'replace files without changing registrations')
                    return (f'Would upgrade {launchctl.domain} managed batch ({runtime}): '
                            + ', '.join(units) + '; previous generation retained for downgrade.')
            else:
                require(stage is None, 'downgrade uses the retained previous generation, not --stage')
                require(batch['previous'] is not None, 'no previous managed generation to downgrade to')
                inspect_previous(stack, backup, batch['previous'])
                units = names + list(batch['previous']['artifacts'])
                if not apply:
                    runtime = ('boot out and bootstrap' if active
                               else 'replace files without changing registrations')
                    return (f'Would downgrade {launchctl.domain} managed batch ({runtime}): '
                            + ', '.join(units) + '; previous generation restored.')
            if active:
                try:
                    for name in names:
                        expect(name, active)
                        save_state(target, {**state, 'pending': [*pending, name]})
                        pending.append(name)
                        change(name, False)
                except LaunchctlTimeout as exc:
                    if not pending:
                        raise
                    raise ValueError(f'{exc}; inspect launchd before running recover') from exc
                except (OSError, ValueError) as exc:
                    if not pending:
                        raise
                    try:
                        restore()
                    except (OSError, ValueError) as recovery_error:
                        raise ValueError(f'{exc}; rollback incomplete: {recovery_error}; run recover') from recovery_error
                    raise ValueError(f'{exc}; restored prior registrations') from exc
            else:
                # Record the verified binding before replacing files so an
                # interruption without registrations remains recoverable.
                save_state(target, state)
            try:
                if action == 'upgrade':
                    changed = upgrade_batch(stack, home_fd, target, backup, batch,
                                            staged_jobs, staged_artifacts)
                else:
                    changed = downgrade_batch(stack, home_fd, target, backup, batch)
            except (OSError, ValueError) as exc:
                if UPGRADING not in os.listdir(backup) and pending:
                    try:
                        restore()
                    except (OSError, ValueError) as recovery_error:
                        raise ValueError(f'{exc}; rollback incomplete: {recovery_error}; run recover') from recovery_error
                    raise ValueError(f'{exc}; restored prior registrations') from exc
                raise ValueError(f'{exc}; preview recover, then run recover --apply') from exc
            entries = changed['jobs']
            artifacts = changed['artifacts']
            phases = changed['phases']
            batch = changed
            names[:] = list(entries)
            new_binding = lifecycle_binding(directory_path, launchctl.domain, target, backup, entries)
            state = {'binding': new_binding, 'active': active, 'pending': pending}
            save_state(target, state)
            if active:
                for name in names:
                    change(name, True)
                for name in names:
                    expect(name, True)
                state = {'binding': new_binding, 'active': True, 'pending': []}
                save_state(target, state)
            finish_upgrade(stack, backup)
            verify_all()
            verb = 'upgraded' if action == 'upgrade' else 'downgraded'
            retained = ('previous generation retained.' if action == 'upgrade'
                        else 'previous generation restored.')
            return (f'{launchctl.domain} {verb}; registrations '
                    f'{"loaded" if active else "absent"}; {retained}')

        desired = action == 'activate'
        if not apply:
            operation = {'activate': 'bootstrap', 'rollback': 'boot out', 'uninstall': 'boot out'}[action]
            runtime = f'Would {operation}' if active != desired else 'No registration changes for'
            files = '; would remove verified live plist files and retain the backup' if action == 'uninstall' else ''
            return f'{runtime} {launchctl.domain}: ' + ', '.join(names) + files + '.'

        if active != desired:
            try:
                for name in names:
                    expect(name, active)
                    # Record intent before invoking a command that may complete even on error.
                    save_state(target, {**state, 'pending': [*pending, name]})
                    pending.append(name)
                    change(name, desired)
                for name in names:
                    expect(name, desired)
            except LaunchctlTimeout as exc:
                if not pending:
                    raise
                # Killing the client need not cancel work already sent to launchd.
                raise ValueError(f'{exc}; inspect launchd before running recover') from exc
            except (OSError, ValueError) as exc:
                if not pending:
                    raise
                try:
                    restore()
                except (OSError, ValueError) as recovery_error:
                    raise ValueError(f'{exc}; rollback incomplete: {recovery_error}; run recover') from recovery_error
                raise ValueError(f'{exc}; restored prior registrations') from exc
            # If the commit cannot be confirmed, leave the journal for inspection/recovery.
            save_state(target, {**state, 'active': desired, 'pending': []})

        if action != 'uninstall':
            return f'{launchctl.domain} registrations {"loaded" if desired else "absent"}; plist files retained.'

        # Resume the same absent-baseline file rollback used by managed_jobs.
        for name in names:
            expect(name, False)
        if 'rollback' not in phases:
            mark(backup, 'rollback')
            phases.add('rollback')
        os.fsync(backup)
        for name in names:
            expect(name, False)
            if verify(name):
                os.unlink(name, dir_fd=target)
        if artifacts:
            anchors = directory(stack, backup, ARTIFACTS, private=True)
            for path, entry in artifacts.items():
                if inspect_artifact(stack, home_fd, anchors, path, entry, phases):
                    parent = artifact_parent(stack, home_fd, path)
                    require(parent is not None, f'missing managed artifact: {path}')
                    os.unlink(path.split('/')[-1], dir_fd=parent)
                    os.fsync(parent)
        os.fsync(target)
        for name in names:
            require(not verify(name), f'file appeared during uninstall: {name}')
            expect(name, False)
        if artifacts:
            anchors = directory(stack, backup, ARTIFACTS, private=True)
            for path, entry in artifacts.items():
                require(not inspect_artifact(stack, home_fd, anchors, path, entry, phases),
                        f'artifact appeared during uninstall: {path}')
        mark(backup, 'rolled-back')
        return 'Uninstalled managed LaunchAgents; backup retained.'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', default='activate',
                        choices=('activate', 'rollback', 'recover', 'uninstall',
                                 'upgrade', 'downgrade'))
    parser.add_argument('--stage', type=Path, help='Fresh verified stage for upgrade')
    parser.add_argument('--apply', action='store_true', help='Confirm the selected changes')
    args = parser.parse_args()
    if args.stage is not None and args.action != 'upgrade':
        parser.error('--stage is only valid with upgrade')
    if sys.platform != 'darwin' or os.getuid() != os.geteuid() or os.getuid() == 0:
        parser.error('requires macOS and the unprivileged account that owns the GUI session')
    uid = os.getuid()
    try:
        print(manage(Path(pwd.getpwuid(uid).pw_dir), Launchctl(('/bin/launchctl',), uid),
                     args.action, args.apply, args.stage))
    except (OSError, ValueError, RecursionError) as exc:
        print(f'Cannot change LaunchAgent lifecycle: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
