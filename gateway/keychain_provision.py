#!/usr/bin/env python3
"""Provision an ephemeral, isolated macOS Keychain for acceptance only.

The Keychain uses the fixed private name `opencode-acceptance.keychain-db`
inside a disposable home so macOS can unlock it without addressing the login
Keychain. The generated production wrapper still reads `login.keychain-db` and
is verified separately by reference. Callers must supply an isolated home
outside the current user's home; this module never addresses the login
Keychain, never changes the user's keychain search list, and records ownership
privately so repeated provisioning and cleanup remain reversible.
"""

from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import subprocess
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True

from managed_jobs import (absolute_directory, directory, file_at, make_directory,
                          private_file, read_json, require)
import setup_service

KEYCHAIN_PARTS = ('Library', 'Keychains')
KEYCHAIN_NAME = 'opencode-acceptance.keychain-db'
RECORD_NAME = '.opencode-stack-keychain.json'
RECORD_LIMIT = 64_000
PHASES = ('prepared', 'applied', 'cleanup')
TIMEOUT = 20
DEFAULT_SECURITY = ('/usr/bin/security',)
SERVICE_PATTERN = re.compile(
    r'opencode-stack/(?:database-url|litellm-master-key|litellm-salt-key|'
    r'provider/[A-Za-z_][A-Za-z0-9_]*)'
)
OPERATIONS = {
    'create-keychain', 'unlock-keychain', 'find-generic-password',
    'add-generic-password', 'delete-keychain',
}
MISSING_ITEM = 'the specified item could not be found in the keychain'
SAFE_REASONS = (
    (MISSING_ITEM, 'item-not-found'),
    ('specified keychain could not be found', 'keychain-not-found'),
    ('user interaction is not allowed', 'interaction-not-allowed'),
    ('keychain is locked', 'keychain-locked'),
    ('duplicate item', 'duplicate-item'),
    ('already exists', 'already-exists'),
    ('authorization denied', 'authorization-denied'),
    ('permission denied', 'permission-denied'),
    ('invalid argument', 'invalid-argument'),
    ('no such file or directory', 'missing-file'),
)


class KeychainError(ValueError):
    """A diagnostic safe to print without secret values or absolute paths."""


def keychain_path(home):
    return Path(home).joinpath(*KEYCHAIN_PARTS, KEYCHAIN_NAME)


def _identity(info):
    return [info.st_dev, info.st_ino]


def _isolated_home(home):
    try:
        home = Path(home)
    except TypeError:
        raise KeychainError(
            'Refusing to use a Keychain home outside the disposable test root.'
        ) from None
    if not home.is_absolute() or '..' in home.parts or len(home.parts) <= 1:
        raise KeychainError(
            'Refusing to use a Keychain home outside the disposable test root.'
        )
    try:
        if not home.exists() or not home.is_dir():
            raise KeychainError(
                'Expected an existing isolated home directory without symlinks.'
            )
        resolved = home.resolve(strict=True)
        real = Path.home().resolve(strict=True)
    except KeychainError:
        raise
    except (OSError, TypeError, ValueError, RuntimeError):
        raise KeychainError(
            'Refusing to use a Keychain home outside the disposable test root.'
        ) from None
    if resolved == real or real in resolved.parents:
        raise KeychainError(
            'Refusing to use the current user home for an isolated Keychain.'
        )
    if home.is_symlink():
        raise KeychainError(
            'Expected an existing isolated home directory without symlinks.'
        )
    real_keychains = real / 'Library' / 'Keychains'
    candidate = keychain_path(home).parent
    if candidate == real_keychains or real_keychains in candidate.parents:
        raise KeychainError('Refusing to address the current user Keychains directory.')
    return home


def default_account():
    try:
        name = pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        raise KeychainError('Cannot resolve the current Keychain account.') from None
    if (not isinstance(name, str) or not name
            or any(char in name for char in ('\r', '\n', '\0'))):
        raise KeychainError('Cannot resolve a safe Keychain account.')
    return name


def _clean_value(value, label):
    if (not isinstance(value, str) or not value
            or any(char in value for char in ('\r', '\n', '\0'))):
        raise KeychainError(f'Missing or unsafe Keychain value for {label}.')
    return value


def items_for_profile(profile, credentials):
    """Resolve Keychain service names and fixture values for a profile."""
    try:
        _, provider_names = setup_service._profile_input(Path(profile))
    except (setup_service.ServiceError, OSError, TypeError, ValueError):
        raise KeychainError(
            'Cannot validate the provider profile for Keychain provisioning.'
        ) from None
    if not isinstance(credentials, dict):
        raise KeychainError('Expected fixture credential values for Keychain provisioning.')
    items = {
        setup_service.DB_KEYCHAIN_SERVICE: _clean_value(
            credentials.get('DATABASE_URL'), 'DATABASE_URL'),
        setup_service.MASTER_KEYCHAIN_SERVICE: _clean_value(
            credentials.get('LITELLM_MASTER_KEY'), 'LITELLM_MASTER_KEY'),
    }
    if credentials.get('LITELLM_SALT_KEY') is not None:
        items[setup_service.SALT_KEYCHAIN_SERVICE] = _clean_value(
            credentials['LITELLM_SALT_KEY'], 'LITELLM_SALT_KEY')
    for name in provider_names:
        items[setup_service.PROVIDER_KEYCHAIN_PREFIX + name] = _clean_value(
            credentials.get(name), name)
    return items


def _validate_command(command):
    if (not isinstance(command, (tuple, list)) or not command
            or not all(isinstance(part, str) and part for part in command)):
        raise KeychainError('Invalid isolated Keychain command configuration.')
    return tuple(command)


def _operation(args):
    return args[0] if args and args[0] in OPERATIONS else 'security'


def _stderr_text(result):
    stderr = result.stderr
    if isinstance(stderr, (bytes, bytearray)):
        return stderr.decode('utf-8', 'replace').lower()
    return ''


def _missing_item(result):
    return MISSING_ITEM in _stderr_text(result)


def _command_failure(args, result):
    detail = f'{_operation(args)} (status {result.returncode}'
    stderr = _stderr_text(result)
    for needle, label in SAFE_REASONS:
        if needle in stderr:
            detail += f', reason {label}'
            break
    return detail + ')'


def _unexpected_failure(exc):
    detail = f'unexpected {type(exc).__name__}'
    if isinstance(exc, OSError) and isinstance(exc.errno, int):
        detail += f' (errno {exc.errno})'
    return detail


def _run_security(command, home, *args):
    env = {
        'HOME': str(home),
        'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
        'LC_ALL': 'C',
    }
    try:
        return subprocess.run(
            [*command, *map(str, args)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            timeout=TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise KeychainError(
            'Isolated Keychain command could not run: '
            f'{_operation(args)} timed out.'
        ) from None
    except (OSError, TypeError, ValueError, subprocess.SubprocessError):
        raise KeychainError(
            'Isolated Keychain command could not run: '
            f'{_operation(args)}.'
        ) from None


def _checked_security(command, home, *args):
    result = _run_security(command, home, *args)
    if result.returncode != 0:
        raise KeychainError(
            'Isolated Keychain command failed: '
            + _command_failure(args, result) + '.'
        )
    return result


def _keychain_identity(dir_fd, expected, missing, replaced):
    info = _keychain_info(dir_fd)
    if info is None:
        raise KeychainError(missing)
    if expected is not None and _identity(info) != list(expected):
        raise KeychainError(replaced)
    return info


def _tracked_security(command, home, dir_fd, record, *args):
    missing = 'Recorded isolated Keychain is missing; inspect before retrying.'
    replaced = 'Isolated Keychain file was replaced; inspect before retrying.'
    expected = record['keychain']
    _keychain_identity(dir_fd, expected, missing, replaced)
    result = _checked_security(command, home, *args)
    info = _keychain_info(dir_fd)
    if info is None:
        raise KeychainError(missing)
    identity = _identity(info)
    if identity != expected:
        record['keychain'] = identity
        _save_record(dir_fd, record)
    return result


def _checked_read_item(command, home, dir_fd, record, account, service, path):
    missing = 'Recorded isolated Keychain is missing; inspect before retrying.'
    replaced = 'Isolated Keychain file was replaced; inspect before retrying.'
    expected = record['keychain']
    _keychain_identity(dir_fd, expected, missing, replaced)
    value = _read_item(command, home, account, service, path)
    _keychain_identity(dir_fd, expected, missing, replaced)
    return value


def _read_item(command, home, account, service, path):
    args = (
        'find-generic-password', '-w', '-a', account, '-s', service, path,
    )
    result = _run_security(command, home, *args)
    if result.returncode == 44 or (
        result.returncode != 0 and _missing_item(result)
    ):
        return None
    if result.returncode != 0:
        raise KeychainError(
            'Isolated Keychain item lookup failed: '
            + _command_failure(args, result) + '.'
        )
    data = result.stdout
    if data.endswith(b'\n'):
        data = data[:-1]
    return data


def _add_item(command, home, dir_fd, record, account, service, value, path):
    _tracked_security(
        command, home, dir_fd, record, 'add-generic-password',
        '-a', account, '-s', service, '-w', value, '-A', path,
    )


def _items_match(command, home, dir_fd, record, account, path, items):
    for service, expected in sorted(items.items()):
        if (_checked_read_item(command, home, dir_fd, record, account, service, path)
                != expected.encode('utf-8')):
            return False
    return True


def _keychain_info(dir_fd):
    try:
        info = os.stat(KEYCHAIN_NAME, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        raise KeychainError('Cannot verify the isolated Keychain file.') from None
    try:
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
                'unsafe isolated Keychain file')
    except ValueError:
        raise KeychainError('Cannot verify the isolated Keychain file.') from None
    return info


def _save_record(directory_fd, record):
    payload = (json.dumps(record, indent=2, sort_keys=True) + '\n').encode('ascii')
    scratch = f'{RECORD_NAME}.{secrets.token_hex(8)}.tmp'
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory_fd)
    try:
        os.fchmod(fd, 0o600)
        stream = os.fdopen(fd, 'wb')
        fd = None
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(scratch, RECORD_NAME, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(scratch, dir_fd=directory_fd)
        except OSError:
            pass
        raise
    os.fsync(directory_fd)


def _read_record(directory_fd):
    try:
        if file_at(directory_fd, RECORD_NAME, RECORD_LIMIT, optional=True) is None:
            return None
        record = read_json(private_file(directory_fd, RECORD_NAME, RECORD_LIMIT))
        require(isinstance(record, dict)
                and set(record) == {
                    'version', 'directory', 'keychain', 'phase', 'account', 'services'
                },
                'invalid isolated Keychain record')
        require(type(record['version']) is int and record['version'] == 1
                and record['phase'] in PHASES,
                'invalid isolated Keychain record')
        require(isinstance(record['account'], str) and record['account']
                and not any(char in record['account'] for char in ('\r', '\n', '\0')),
                'invalid isolated Keychain account')
        directory_id = record['directory']
        keychain_id = record['keychain']
        for identity in (directory_id, keychain_id):
            require(isinstance(identity, list) and len(identity) == 2
                    and all(type(part) is int for part in identity),
                    'invalid isolated Keychain identity')
        require(tuple(directory_id) == tuple(_identity(os.fstat(directory_fd))),
                'isolated Keychain record belongs to another directory')
        services = record['services']
        require(isinstance(services, list)
                and services == sorted(set(services))
                and all(isinstance(service, str)
                        and SERVICE_PATTERN.fullmatch(service) for service in services),
                'invalid isolated Keychain services')
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise KeychainError('Cannot verify the isolated Keychain record.') from None
    return record


def _open_keychain_dir(stack, home_fd, create):
    parent = home_fd
    for name in KEYCHAIN_PARTS:
        try:
            child = directory(stack, parent, name, private=name == 'Keychains')
        except FileNotFoundError:
            if not create:
                return None
            try:
                child = make_directory(stack, parent, name)
            except (OSError, ValueError):
                raise KeychainError(
                    'Cannot verify the isolated Keychain directory.'
                ) from None
        except (OSError, ValueError):
            raise KeychainError('Cannot verify the isolated Keychain directory.') from None
        parent = child
    return parent


def _report(status, action, items, message):
    return {
        'status': status,
        'action': action,
        'services': sorted(items),
        'message': message,
    }


def _rollback_initial(home, dir_fd, command, record, expected_identity):
    ok = True
    keychain_absent = False
    try:
        info = _keychain_info(dir_fd)
    except KeychainError:
        info = None
        ok = False
    else:
        if info is None:
            keychain_absent = True
        elif expected_identity is not None and _identity(info) == expected_identity:
            try:
                _run_security(command, home, 'delete-keychain', keychain_path(home))
                keychain_absent = _keychain_info(dir_fd) is None
            except KeychainError:
                keychain_absent = False
            if not keychain_absent:
                ok = False
        else:
            ok = False
    if record is not None:
        if not keychain_absent:
            ok = False
        else:
            try:
                os.unlink(RECORD_NAME, dir_fd=dir_fd)
                os.fsync(dir_fd)
            except FileNotFoundError:
                pass
            except OSError:
                ok = False
    return ok


def _finish_prepared(command, home, dir_fd, record, account, password, items):
    path = keychain_path(home)
    _tracked_security(
        command, home, dir_fd, record,
        'unlock-keychain', '-p', password, path,
    )
    changed = False
    for service, value in sorted(items.items()):
        current = _checked_read_item(
            command, home, dir_fd, record, account, service, path
        )
        if current is None:
            _add_item(
                command, home, dir_fd, record, account, service, value, path
            )
            changed = True
        elif current != value.encode('utf-8'):
            raise KeychainError(
                'Isolated Keychain item differs from the requested profile; '
                'clean up and provision again.'
            )
    if not _items_match(command, home, dir_fd, record, account, path, items):
        raise KeychainError('Provisioned isolated Keychain items could not be verified.')
    record['phase'] = 'applied'
    _save_record(dir_fd, record)
    return changed


def _create_initial(home, dir_fd, command, account, password, items):
    path = keychain_path(home)
    record = None
    expected_identity = None
    try:
        _checked_security(command, home, 'create-keychain', '-p', password, path)
        try:
            raw = os.stat(KEYCHAIN_NAME, dir_fd=dir_fd, follow_symlinks=False)
            require(stat.S_ISREG(raw.st_mode) and raw.st_uid == os.geteuid()
                    and raw.st_nlink == 1, 'unsafe created Keychain')
            keychain_fd = os.open(
                KEYCHAIN_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
            try:
                opened = os.fstat(keychain_fd)
                require(os.path.samestat(raw, opened)
                        and stat.S_ISREG(opened.st_mode)
                        and opened.st_uid == os.geteuid()
                        and opened.st_nlink == 1, 'unsafe created Keychain')
                os.fchmod(keychain_fd, 0o600)
                expected_identity = _identity(opened)
            finally:
                os.close(keychain_fd)
        except (OSError, ValueError):
            raise KeychainError('Cannot verify the newly created isolated Keychain.') from None
        info = _keychain_info(dir_fd)
        if info is None or _identity(info) != expected_identity:
            raise KeychainError('Cannot verify the newly created isolated Keychain.')
        record = {
            'version': 1,
            'directory': _identity(os.fstat(dir_fd)),
            'keychain': expected_identity,
            'phase': 'prepared',
            'account': account,
            'services': sorted(items),
        }
        _save_record(dir_fd, record)
        changed = _finish_prepared(
            command, home, dir_fd, record, account, password, items
        )
        return _report(
            'applied', 'apply', items,
            ('Provisioned isolated Keychain items: ' if changed else
             'Isolated Keychain already provisioned: ') + ', '.join(sorted(items)),
        )
    except BaseException as exc:
        current_identity = record['keychain'] if record is not None else expected_identity
        if isinstance(exc, KeyboardInterrupt):
            if not _rollback_initial(home, dir_fd, command, record, current_identity):
                raise KeychainError(
                    'Isolated Keychain provisioning was interrupted and cleanup was '
                    'incomplete. Inspect the disposable home before retrying.'
                ) from None
            raise
        reason = (str(exc) if isinstance(exc, KeychainError)
                  else _unexpected_failure(exc))
        if not _rollback_initial(home, dir_fd, command, record, current_identity):
            raise KeychainError(
                f'Cannot provision the isolated Keychain ({reason}). '
                'Isolated Keychain provisioning failed and cleanup was incomplete. '
                'Inspect the disposable home before retrying.'
            ) from None
        raise KeychainError(
            f'Cannot provision the isolated Keychain ({reason}); '
            'no managed Keychain was left.'
        ) from None


def provision(home, profile, credentials, *, apply=False, password=None,
              command=DEFAULT_SECURITY, account=None):
    """Preview, provision or repeat an isolated Keychain from a provider profile."""
    home = _isolated_home(home)
    command = _validate_command(command)
    items = items_for_profile(profile, credentials)
    account = default_account() if account is None else account
    if (not isinstance(account, str) or not account
            or any(char in account for char in ('\r', '\n', '\0'))):
        raise KeychainError('Invalid isolated Keychain account.')
    if apply and (not isinstance(password, str) or not password
                  or any(char in password for char in ('\r', '\n', '\0'))):
        raise KeychainError('An ephemeral Keychain password is required for apply.')
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, home)
            fcntl.flock(home_fd, (fcntl.LOCK_EX if apply else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            dir_fd = _open_keychain_dir(stack, home_fd, create=False)
            if dir_fd is None:
                if not apply:
                    return _report(
                        'absent', 'preview', items,
                        'Would provision isolated Keychain items: ' + ', '.join(sorted(items)),
                    )
                dir_fd = _open_keychain_dir(stack, home_fd, create=True)
            record = _read_record(dir_fd)
            info = _keychain_info(dir_fd)
            if record is None:
                if info is not None:
                    if not apply:
                        return _report(
                            'unmanaged', 'preview', items,
                            'An unmanaged Keychain exists; nothing will be changed.',
                        )
                    raise KeychainError(
                        'Refusing to overwrite an existing isolated Keychain; nothing was changed.'
                    )
                if not apply:
                    return _report(
                        'absent', 'preview', items,
                        'Would provision isolated Keychain items: ' + ', '.join(sorted(items)),
                    )
                return _create_initial(
                    home, dir_fd, command, account, password, items
                )
            if record['account'] != account:
                raise KeychainError('Isolated Keychain record belongs to another account.')
            if record['services'] != sorted(items):
                raise KeychainError(
                    'Isolated Keychain is recorded with different services; '
                    'clean it up before provisioning again.'
                )
            if record['phase'] == 'cleanup':
                raise KeychainError(
                    'Isolated Keychain cleanup was interrupted; finish cleanup first.'
                )
            if info is None:
                raise KeychainError(
                    'Recorded isolated Keychain is missing; inspect before retrying.'
                )
            if _identity(info) != record['keychain']:
                raise KeychainError(
                    'Isolated Keychain file was replaced; inspect before retrying.'
                )
            path = keychain_path(home)
            if apply:
                _tracked_security(
                    command, home, dir_fd, record,
                    'unlock-keychain', '-p', password, path,
                )
            if record['phase'] == 'applied':
                if _items_match(command, home, dir_fd, record, account, path, items):
                    return _report(
                        'applied', 'apply' if apply else 'preview', items,
                        'Isolated Keychain already provisioned.' if apply else
                        'Isolated Keychain items already provisioned; no changes needed.',
                    )
                raise KeychainError(
                    'Isolated Keychain items differ from the requested profile; '
                    'clean up and provision again.'
                )
            if not apply:
                return _report(
                    'interrupted', 'preview', items,
                    'Isolated Keychain provisioning was interrupted; apply would finish it.',
                )
            changed = _finish_prepared(
                command, home, dir_fd, record, account, password, items
            )
            return _report(
                'applied', 'apply', items,
                ('Finished provisioning isolated Keychain items: ' if changed else
                 'Isolated Keychain already provisioned: ') + ', '.join(sorted(items)),
            )
    except KeychainError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise KeychainError(
            f'Cannot provision the isolated Keychain ({_unexpected_failure(exc)}). '
            'Check the disposable home and retry.'
        ) from None


def cleanup(home, *, apply=False, command=DEFAULT_SECURITY):
    """Preview or remove only a Keychain originally provisioned by this module."""
    home = _isolated_home(home)
    command = _validate_command(command)
    action = 'apply' if apply else 'preview'
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, home)
            fcntl.flock(home_fd, (fcntl.LOCK_EX if apply else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            dir_fd = _open_keychain_dir(stack, home_fd, create=False)
            if dir_fd is None:
                return {
                    'status': 'absent', 'action': action, 'services': [],
                    'message': 'No isolated Keychain provisioned; nothing to clean up.',
                }
            record = _read_record(dir_fd)
            info = _keychain_info(dir_fd)
            if record is None:
                if info is not None:
                    raise KeychainError(
                        'Refusing to remove an unmanaged isolated Keychain; nothing was changed.'
                    )
                return {
                    'status': 'absent', 'action': action, 'services': [],
                    'message': 'No isolated Keychain provisioned; nothing to clean up.',
                }
            if info is not None and _identity(info) != record['keychain']:
                raise KeychainError(
                    'Recorded isolated Keychain was replaced; refusing cleanup.'
                )
            if record['phase'] == 'cleanup':
                if not apply:
                    return {
                        'status': 'interrupted', 'action': action,
                        'services': record['services'],
                        'message': 'Isolated Keychain cleanup was interrupted; apply would finish it.',
                    }
                if info is not None:
                    _keychain_identity(
                        dir_fd, record['keychain'],
                        'Recorded isolated Keychain is missing; inspect before cleanup.',
                        'Recorded isolated Keychain was replaced; refusing cleanup.',
                    )
                    _checked_security(command, home, 'delete-keychain', keychain_path(home))
                    if _keychain_info(dir_fd) is not None:
                        raise KeychainError('Isolated Keychain remains after cleanup.')
                os.unlink(RECORD_NAME, dir_fd=dir_fd)
                os.fsync(dir_fd)
                return {
                    'status': 'rolled-back', 'action': action,
                    'services': record['services'],
                    'message': 'Finished removing isolated Keychain items: '
                               + ', '.join(record['services']),
                }
            if info is None:
                raise KeychainError(
                    'Recorded isolated Keychain is missing; inspect before cleanup.'
                )
            if not apply:
                return {
                    'status': record['phase'], 'action': action,
                    'services': record['services'],
                    'message': 'Would remove isolated Keychain items: '
                               + ', '.join(record['services']),
                }
            record['phase'] = 'cleanup'
            _save_record(dir_fd, record)
            _keychain_identity(
                dir_fd, record['keychain'],
                'Recorded isolated Keychain is missing; inspect before cleanup.',
                'Recorded isolated Keychain was replaced; refusing cleanup.',
            )
            _checked_security(command, home, 'delete-keychain', keychain_path(home))
            if _keychain_info(dir_fd) is not None:
                raise KeychainError('Isolated Keychain remains after cleanup.')
            os.unlink(RECORD_NAME, dir_fd=dir_fd)
            os.fsync(dir_fd)
            return {
                'status': 'rolled-back', 'action': action,
                'services': record['services'],
                'message': 'Removed isolated Keychain items: ' + ', '.join(record['services']),
            }
    except KeychainError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise KeychainError(
            f'Cannot clean up the isolated Keychain ({_unexpected_failure(exc)}). '
            'Check the disposable home and retry.'
        ) from None
