"""Provision private launchd inputs, wire LiteLLM's wrapper, and activate setup."""

from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shlex
import stat
from xml.parsers.expat import ExpatError

from install_inventory import open_home
from managed_jobs import (absolute_directory, directory, file_at, inspect_batch,
                          make_directory, private_file, read_json, require)
from provider_profiles import generate
from stage_launchagents import MARKER, verify_access, write_new as write_stage_file
import service_lifecycle


SERVICE_PARTS = ('.config', 'rex', 'gateway-private')
PROFILE_NAME = 'providers.json'
WRAPPER_NAME = 'start-litellm.sh'
RECORD_NAME = '.opencode-stack-setup-service.json'
LITELLM_TEMPLATE = 'local.opencodestack.litellm.plist'
LITELLM_LABEL = 'local.opencodestack.litellm'
LEGACY_IDLE_LABELS = ('local.opencodestack.broker', 'local.opencodestack.laya')
FILE_LIMIT = 10_000_000
RECORD_LIMIT = 64_000
IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
DIGEST = re.compile(r'[0-9a-f]{64}')
DB_KEYCHAIN_SERVICE = 'opencode-stack/database-url'
MASTER_KEYCHAIN_SERVICE = 'opencode-stack/litellm-master-key'
SALT_KEYCHAIN_SERVICE = 'opencode-stack/litellm-salt-key'
PROVIDER_KEYCHAIN_PREFIX = 'opencode-stack/provider/'
PROFILE_IDENTIFIER = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]*')
RESERVED_ENV = {
    'DATABASE_URL', 'LITELLM_MASTER_KEY', 'LITELLM_SALT_KEY',
    'OPENCODE_STACK_PROFILE', 'OPENCODE_STACK_LEGACY',
    'OPENCODE_PAID_FALLBACK', 'OPENCODE_ALLOWANCE_POLICY',
    'OPENCODE_GATEWAY_KEY', 'OPENCODE_TRIAL_GATEWAY_URL',
    'OPENCODE_TRIAL_GATEWAY_KEY', 'OPENCODE_BROKER_MONTHLY_BUDGET_USD',
    'LITELLM_LOCAL_MODEL_COST_MAP', 'HOME', 'PATH', 'IFS', 'PYTHONPATH',
    'PYTHONSTARTUP', 'ENV', 'BASH_ENV', 'CDPATH', 'LD_PRELOAD',
    'DYLD_INSERT_LIBRARIES', 'DYLD_LIBRARY_PATH', 'gateway_dir', 'keychain',
    'account', 'salt', 'read_keychain_item',
}
FILE_MODES = {PROFILE_NAME: 0o600, WRAPPER_NAME: 0o700}
FILE_ORDER = (PROFILE_NAME, WRAPPER_NAME)
PHASES = ('prepared', 'applied', 'rollback', 'rolled-back')


class ServiceError(ValueError):
    """A diagnostic safe to print without secret values or absolute paths."""


def service_directory(home):
    return Path(home).joinpath(*SERVICE_PARTS)


def profile_path(home):
    return service_directory(home) / PROFILE_NAME


def wrapper_path(home):
    return service_directory(home) / WRAPPER_NAME


def _sha256(data):
    return sha256(data).hexdigest()


def _identity(info):
    return info.st_dev, info.st_ino


def _validate_gateway(gateway):
    require(isinstance(gateway, Path) and gateway.is_absolute() and '..' not in gateway.parts
            and gateway.is_dir(), 'gateway must be an existing absolute directory')
    try:
        fd = open_home(gateway)
    except OSError:
        raise ServiceError('Cannot verify the gateway directory safely.') from None
    os.close(fd)


def _profile_input(profile):
    try:
        profile = profile.absolute()
        fd = open_home(profile.parent)
        os.close(fd)
        if profile.parent == profile or '..' in profile.parts:
            raise OSError
        kind, raw = _inspect_profile(profile)
        if kind != 'file' or len(raw) > FILE_LIMIT:
            raise ValueError
    except (AttributeError, OSError, ValueError):
        raise ServiceError('Cannot read the provider profile safely.') from None
    try:
        data = read_json(raw)
        if not isinstance(data, dict):
            raise ValueError
        profiles = data.get('profiles')
        routes = data.get('routes')
        if not isinstance(profiles, list) or not isinstance(routes, list):
            raise ValueError
        by_id = {}
        for entry in profiles:
            if not isinstance(entry, dict) or not isinstance(entry.get('id'), str):
                raise ValueError
            if (not PROFILE_IDENTIFIER.fullmatch(entry['id'])
                    or entry['id'] in by_id):
                raise ValueError
            by_id[entry['id']] = entry
        credentials = set()
        for route in routes:
            if not isinstance(route, dict):
                raise ValueError
            enabled = route.get('enabled', True)
            if type(enabled) is not bool:
                raise ValueError
            if not enabled:
                continue
            target = by_id.get(route.get('profile'))
            if target is None or target.get('connected') is not True:
                raise ValueError
            name = target.get('api_key_env')
            if name is not None:
                if (not isinstance(name, str) or not IDENTIFIER.fullmatch(name)
                        or name in RESERVED_ENV):
                    raise ValueError
                credentials.add(name)
        # Match run-service.sh generated mode before any private input is written.
        generate(
            profiles, routes, data.get('helpers'),
            environ={name: 'setup-validation-value' for name in credentials},
            allow_paid=False, recovery=True, routing=data.get('routing'),
            connectors=data.get('connectors'),
            subscription_only=data.get('subscription_only', False),
            effort_routing=data.get('effort_routing', False),
            lead_policy=data.get('lead_policy'),
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError,
            RecursionError):
        raise ServiceError('Cannot validate the private provider profile. Check its JSON fields.') from None
    return raw, sorted(credentials)


def _inspect_profile(profile):
    from install_inventory import inspect
    return inspect(profile.parent, profile.name, read=True)


def _wrapper_content(gateway, home, credentials):
    gateway_dir = str(gateway)
    profile = str(profile_path(home))
    lines = [
        '#!/bin/sh',
        '# Generated by gateway/setup_mac.py. Contains service references only.',
        'set +x',
        'set -eu',
        'umask 077',
        '',
        f'gateway_dir={shlex.quote(gateway_dir)}',
        'keychain="$HOME/Library/Keychains/login.keychain-db"',
        'account=$(/usr/bin/id -un)',
        '',
        'read_keychain_item() {',
        '  /usr/bin/security find-generic-password -w -s "$1" -a "$account" "$keychain"',
        '}',
        '',
        f'DATABASE_URL=$(read_keychain_item {shlex.quote(DB_KEYCHAIN_SERVICE)})',
        f'LITELLM_MASTER_KEY=$(read_keychain_item {shlex.quote(MASTER_KEYCHAIN_SERVICE)})',
    ]
    for name in credentials:
        service = PROVIDER_KEYCHAIN_PREFIX + name
        lines.append(f'{name}=$(read_keychain_item {shlex.quote(service)})')
    lines.extend([
        'unset LITELLM_SALT_KEY',
        f"salt=$(/usr/bin/security find-generic-password -w -s {shlex.quote(SALT_KEYCHAIN_SERVICE)} "
        '-a "$account" "$keychain" 2>/dev/null) || salt=',
        'if [ -n "$salt" ]; then',
        '  LITELLM_SALT_KEY=$salt',
        '  export LITELLM_SALT_KEY',
        'fi',
        'unset salt',
        '',
        'unset OPENCODE_STACK_LEGACY OPENCODE_PAID_FALLBACK OPENCODE_ALLOWANCE_POLICY',
        f'OPENCODE_STACK_PROFILE={shlex.quote(profile)}',
        ': "${DATABASE_URL:?Missing database URL}"',
        ': "${LITELLM_MASTER_KEY:?Missing LiteLLM master key}"',
    ])
    for name in credentials:
        lines.append(f': "${{{name}:?Missing provider credential {name}}}"')
    lines.append('export DATABASE_URL LITELLM_MASTER_KEY OPENCODE_STACK_PROFILE')
    if credentials:
        lines.append('export ' + ' '.join(credentials))
    lines.extend([
        'exec /bin/sh "$gateway_dir/run-service.sh" litellm',
        '',
    ])
    return '\n'.join(lines).encode('utf-8')


def _render_templates(gateway, wrapper):
    templates = sorted(gateway.glob('local.opencodestack.*.plist'))
    if not templates:
        raise ValueError('no LaunchAgent templates found')
    rendered = {}
    for template in templates:
        if template.is_symlink() or not template.is_file():
            raise ValueError('invalid template')
        data = plistlib.loads(template.read_bytes())
        if not isinstance(data, dict):
            raise ValueError('expected a plist dictionary')
        args = data.get('ProgramArguments')
        if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
            raise ValueError('invalid ProgramArguments')
        if not any(MARKER in a for a in args):
            raise ValueError('missing gateway marker')

        def replace(value):
            if isinstance(value, str):
                return value.replace(MARKER, str(gateway))
            if isinstance(value, list):
                return [replace(item) for item in value]
            if isinstance(value, dict):
                return {key: replace(item) for key, item in value.items()}
            return value

        data = replace(data)
        if data.get('Label') != template.stem:
            raise ValueError('template label mismatch')
        if data.get('Label') in LEGACY_IDLE_LABELS:
            # Managed profiles use LiteLLM rather than the historical broker
            # and Laya services. Keep their files in the verified inventory but
            # prevent launchd from starting or repeatedly retrying them.
            data['KeepAlive'] = False
            data['RunAtLoad'] = False
        if (template.name == LITELLM_TEMPLATE and data.get('Label') == LITELLM_LABEL
                and data.get('ProgramArguments') == ['/bin/sh', str(gateway / 'run-service.sh'), 'litellm']):
            data['ProgramArguments'] = [str(wrapper)]
        rendered[template.name] = plistlib.dumps(data)
    return rendered


def stage_wired(gateway, destination, wrapper):
    """Render templates afresh with LiteLLM wired to the private wrapper."""
    if (not isinstance(wrapper, Path) or not wrapper.is_absolute() or '..' in wrapper.parts
            or not wrapper.name):
        raise ValueError('wrapper must be an absolute path without parent traversal')
    if not gateway.is_absolute() or '..' in gateway.parts or not gateway.is_dir():
        raise ValueError('gateway must be an existing absolute directory without parent traversal')
    if not destination.is_absolute() or '..' in destination.parts:
        raise ValueError('destination must be absolute without parent traversal')
    gateway_fd = open_home(gateway)
    os.close(gateway_fd)
    parent_fd = open_home(destination.parent)
    parent_fd_open = parent_fd
    stage_fd = None
    created = []
    try:
        rendered = _render_templates(gateway, wrapper)
        verify_access(parent_fd, destination.parent)
        manifest = {'jobs': {name: _sha256(content) for name, content in rendered.items()}}
        record = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode('utf-8')
        os.mkdir(destination.name, mode=0o700, dir_fd=parent_fd)
        stage_fd = os.open(destination.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                           dir_fd=parent_fd)
        try:
            for name, content in rendered.items():
                write_stage_file(stage_fd, name, content, created)
            write_stage_file(parent_fd, destination.name + '.ownership.json', record, created)
        except BaseException:
            for directory_fd, name, info in reversed(created):
                try:
                    current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if os.path.samestat(current, info):
                        os.unlink(name, dir_fd=directory_fd)
                except OSError:
                    pass
            try:
                current = os.stat(destination.name, dir_fd=parent_fd, follow_symlinks=False)
                owned = os.fstat(stage_fd)
                if (current.st_dev, current.st_ino) == (owned.st_dev, owned.st_ino):
                    os.rmdir(destination.name, dir_fd=parent_fd)
            except OSError:
                pass
            raise
        return len(rendered)
    finally:
        if stage_fd is not None:
            os.close(stage_fd)
        os.close(parent_fd_open)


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
                and set(record) == {'version', 'directory', 'files', 'phase'},
                'invalid private service setup record')
        require(type(record['version']) is int and record['version'] == 1
                and record['phase'] in PHASES,
                'invalid private service setup record')
        directory_id = record['directory']
        require(isinstance(directory_id, list) and len(directory_id) == 2
                and all(type(part) is int for part in directory_id)
                and tuple(directory_id) == _identity(os.fstat(directory_fd)),
                'private service setup record belongs to another directory')
        files = record['files']
        require(isinstance(files, dict) and set(files) == set(FILE_ORDER),
                'invalid private service setup record files')
        for name in FILE_ORDER:
            entry = files[name]
            require(isinstance(entry, dict)
                    and set(entry) == {'sha256', 'mode', 'inode'}
                    and isinstance(entry['sha256'], str)
                    and DIGEST.fullmatch(entry['sha256'])
                    and type(entry['mode']) is int
                    and entry['mode'] == FILE_MODES[name],
                    'invalid private service setup record entry')
            inode = entry['inode']
            require(inode is None or (isinstance(inode, list) and len(inode) == 2
                                      and all(type(part) is int for part in inode)),
                    'invalid private service setup record inode')
        if record['phase'] == 'applied':
            require(all(record['files'][name]['inode'] is not None for name in FILE_ORDER),
                    'applied private service setup record lacks inodes')
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ServiceError('Cannot verify the private service setup record.') from None
    return record


def _read_live(directory_fd, entries):
    names = set(os.listdir(directory_fd))
    live = {}
    for name in FILE_ORDER:
        if name not in names:
            live[name] = None
            continue
        try:
            item = file_at(directory_fd, name, FILE_LIMIT, optional=True)
            if item is None:
                live[name] = None
                continue
            info, data = item
            require(info.st_uid == os.geteuid() and info.st_nlink == 1
                    and stat.S_IMODE(info.st_mode) == FILE_MODES[name],
                    f'unsafe private service input: {name}')
            require(_sha256(data) == entries[name]['sha256'],
                    f'private service input differs from its record: {name}')
            inode = entries[name]['inode']
            if inode is not None:
                require(list(_identity(info)) == inode,
                        f'private service input was replaced: {name}')
        except (OSError, ValueError, RecursionError):
            raise ServiceError(f'Private service input drift: {name}. Inspect it manually.') from None
        live[name] = (info, data)
    return live


def _desired_specs(contents):
    return {
        name: {'sha256': _sha256(contents[name]), 'mode': FILE_MODES[name]}
        for name in FILE_ORDER
    }


def _require_present(live):
    missing = [name for name in FILE_ORDER if live[name] is None]
    if missing:
        raise ServiceError('Private service input is missing: ' + missing[0])


def _require_absent(live):
    present = [name for name in FILE_ORDER if live[name] is not None]
    if present:
        raise ServiceError('Private service input appeared after rollback: ' + present[0])


def _desired_matches(record, desired):
    if any(record['files'][name]['sha256'] != desired[name]['sha256']
           or record['files'][name]['mode'] != desired[name]['mode']
           for name in FILE_ORDER):
        raise ServiceError(
            'Private service inputs are managed with different content; roll them back first.'
        )


def _target_present(directory_fd, name):
    names = os.listdir(directory_fd)
    if name in names:
        return True
    if any(entry.lower() == name.lower() for entry in names):
        raise ServiceError('A case-colliding private service input already exists.')
    return False


def _write_input(directory_fd, name, content):
    mode = FILE_MODES[name]
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 mode, dir_fd=directory_fd)
    inode = None
    try:
        os.fchmod(fd, mode)
        inode = _identity(os.fstat(fd))
        stream = os.fdopen(fd, 'wb')
        fd = None
        with stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if inode is not None and _identity(current) == inode:
                os.unlink(name, dir_fd=directory_fd)
        except OSError:
            pass
        raise
    os.fsync(directory_fd)
    return inode


def _walk_service(stack, home_fd, create):
    parent = home_fd
    for index, name in enumerate(SERVICE_PARTS):
        private = index == len(SERVICE_PARTS) - 1
        try:
            child = directory(stack, parent, name, private=private)
        except FileNotFoundError:
            if not create:
                return None
            child = make_directory(stack, parent, name)
        parent = child
    return parent


def _cleanup_initial(directory_fd, desired):
    ok = True
    for name in reversed(FILE_ORDER):
        try:
            item = file_at(directory_fd, name, FILE_LIMIT, optional=True)
        except (OSError, ValueError):
            ok = False
            continue
        if item is None:
            continue
        info, data = item
        if (info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == desired[name]['mode']
                and _sha256(data) == desired[name]['sha256']):
            try:
                os.unlink(name, dir_fd=directory_fd)
            except OSError:
                ok = False
        else:
            ok = False
    try:
        if file_at(directory_fd, RECORD_NAME, RECORD_LIMIT, optional=True) is not None:
            record = _read_record(directory_fd)
            if (tuple(record['directory']) == _identity(os.fstat(directory_fd))
                    and all(record['files'][name]['sha256'] == desired[name]['sha256']
                            and record['files'][name]['mode'] == desired[name]['mode']
                            for name in FILE_ORDER)):
                os.unlink(RECORD_NAME, dir_fd=directory_fd)
            else:
                ok = False
    except (OSError, ValueError):
        ok = False
    if ok:
        try:
            os.fsync(directory_fd)
        except OSError:
            ok = False
    return ok


def _create_initial(directory_fd, contents, desired):
    record = {
        'version': 1,
        'directory': list(_identity(os.fstat(directory_fd))),
        'files': {
            name: {'sha256': desired[name]['sha256'],
                   'mode': desired[name]['mode'], 'inode': None}
            for name in FILE_ORDER
        },
        'phase': 'prepared',
    }
    try:
        _save_record(directory_fd, record)
        for name in FILE_ORDER:
            live = _read_live(directory_fd, record['files'])
            if live[name] is None:
                inode = _write_input(directory_fd, name, contents[name])
                record['files'][name]['inode'] = list(inode)
            else:
                record['files'][name]['inode'] = list(_identity(live[name][0]))
        # Confirm every entry one last time before committing the applied marker.
        live = _read_live(directory_fd, record['files'])
        if any(live[name] is None for name in FILE_ORDER):
            raise ServiceError('Private service input creation did not complete.')
        record['phase'] = 'applied'
        _save_record(directory_fd, record)
    except BaseException as exc:
        if not _cleanup_initial(directory_fd, desired):
            raise ServiceError(
                'Provisioning private service inputs failed and cleanup was incomplete. '
                'Rerun apply or rollback after inspecting them.'
            ) from None
        if isinstance(exc, (ServiceError, KeyboardInterrupt)):
            raise
        raise ServiceError('Cannot provision private launchd inputs; no files were left.') from None
    return {
        'status': 'applied',
        'action': 'apply',
        'files': list(FILE_ORDER),
        'message': 'Provisioned private service inputs: ' + ', '.join(FILE_ORDER),
    }


def _finish_prepared(directory_fd, record, contents, desired, apply):
    live = _read_live(directory_fd, record['files'])
    missing = [name for name in FILE_ORDER if live[name] is None]
    if not apply:
        return {
            'status': 'interrupted',
            'action': 'preview',
            'files': list(FILE_ORDER),
            'message': 'Private service input provisioning was interrupted; would finish: '
                       + (', '.join(missing) or 'verify existing files'),
        }
    try:
        for name in FILE_ORDER:
            live = _read_live(directory_fd, record['files'])
            if live[name] is None:
                inode = _write_input(directory_fd, name, contents[name])
                record['files'][name]['inode'] = list(inode)
            else:
                record['files'][name]['inode'] = list(_identity(live[name][0]))
        live = _read_live(directory_fd, record['files'])
        _require_present(live)
        record['phase'] = 'applied'
        _save_record(directory_fd, record)
    except (OSError, ValueError, RecursionError):
        raise ServiceError(
            'Cannot finish provisioning private launchd inputs. Rerun apply or rollback.'
        ) from None
    return {
        'status': 'applied',
        'action': 'apply',
        'files': list(FILE_ORDER),
        'message': 'Finished provisioning private service inputs: ' + ', '.join(FILE_ORDER),
    }


def provision_inputs(home, gateway, profile, apply=False):
    """Preview or provision the private provider profile and LiteLLM wrapper."""
    try:
        raw_profile, credentials = _profile_input(profile)
        _validate_gateway(gateway)
    except ValueError as exc:
        if isinstance(exc, ServiceError):
            raise
        raise ServiceError('Cannot validate private launchd inputs.') from None
    contents = {
        PROFILE_NAME: raw_profile,
        WRAPPER_NAME: _wrapper_content(gateway, home, credentials),
    }
    desired = _desired_specs(contents)
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        fcntl.flock(home_fd, (fcntl.LOCK_EX if apply else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        directory_fd = _walk_service(stack, home_fd, create=apply)
        action = 'apply' if apply else 'preview'
        if directory_fd is None:
            return {
                'status': 'absent',
                'action': action,
                'files': list(FILE_ORDER),
                'message': ('Provisioned private service inputs: ' if apply
                            else 'Would provision private service inputs: ')
                           + ', '.join(FILE_ORDER),
            }
        try:
            record = _read_record(directory_fd)
        except ServiceError:
            raise
        if record is None:
            existing = [name for name in FILE_ORDER if _target_present(directory_fd, name)]
            if existing:
                raise ServiceError(
                    'Refusing to overwrite unmanaged private service inputs: '
                    + ', '.join(existing)
                )
            if not apply:
                return {
                    'status': 'absent',
                    'action': 'preview',
                    'files': list(FILE_ORDER),
                    'message': 'Would provision private service inputs: ' + ', '.join(FILE_ORDER),
                }
            return _create_initial(directory_fd, contents, desired)

        live = _read_live(directory_fd, record['files'])
        phase = record['phase']
        if phase == 'rolled-back':
            _require_absent(live)
            if apply:
                raise ServiceError(
                    'Private service inputs were rolled back; archive the retained setup record '
                    'before provisioning them again.'
                )
            return {
                'status': 'rolled-back',
                'action': 'preview',
                'files': list(FILE_ORDER),
                'message': 'Private service inputs were rolled back; archive their setup record '
                           'before provisioning again.',
            }
        if phase == 'rollback':
            raise ServiceError(
                'Private service input rollback was interrupted; resume rollback first.'
            )
        _desired_matches(record, desired)
        if phase == 'applied':
            _require_present(live)
            if apply:
                return {
                    'status': 'applied',
                    'action': 'apply',
                    'files': list(FILE_ORDER),
                    'message': 'Private service inputs already provisioned.',
                }
            return {
                'status': 'applied',
                'action': 'preview',
                'files': list(FILE_ORDER),
                'message': 'Private service inputs already provisioned; no changes needed.',
            }
        return _finish_prepared(directory_fd, record, contents, desired, apply)


def _rollback_blocker(home):
    batch = inspect_batch(home).get('status')
    if batch not in ('absent', 'rolled-back'):
        if batch in ('drift', 'unverified'):
            return ('Cannot verify managed LaunchAgent files; inspect them before removing '
                    'private service inputs.')
        return ('Managed LaunchAgent files are still provisioned; roll back or uninstall them '
                'before removing private service inputs.')
    lifecycle = service_lifecycle.inspect_lifecycle(home)
    status = lifecycle.get('status')
    if status not in ('absent', 'valid'):
        return ('The managed LaunchAgent lifecycle is interrupted or cannot be verified; use '
                'gateway/service_lifecycle.py to recover before removing private service inputs.')
    if status == 'valid' and (lifecycle.get('active') or lifecycle.get('pending')):
        return ('Managed LaunchAgents are registered with launchd; use gateway/service_lifecycle.py '
                'to roll back or uninstall them before removing private service inputs.')
    return None


def rollback_inputs(home, apply=False):
    """Preview or remove only the managed private service profile and wrapper."""
    action = 'apply' if apply else 'preview'
    if inspect_inputs(home)['status'] not in ('absent', 'unmanaged', 'rolled-back'):
        blocker = _rollback_blocker(home)
        if blocker is not None:
            raise ServiceError(blocker)
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        fcntl.flock(home_fd, (fcntl.LOCK_EX if apply else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        directory_fd = _walk_service(stack, home_fd, create=False)
        if directory_fd is None:
            return {
                'status': 'absent',
                'action': action,
                'files': [],
                'message': 'No managed private service inputs; nothing to roll back.',
            }
        record = _read_record(directory_fd)
        if record is None:
            return {
                'status': 'absent',
                'action': action,
                'files': [],
                'message': 'No managed private service inputs; nothing to roll back.',
            }
        live = _read_live(directory_fd, record['files'])
        phase = record['phase']
        if phase == 'rolled-back':
            _require_absent(live)
            return {
                'status': 'rolled-back',
                'action': action,
                'files': [],
                'message': 'Private service inputs already rolled back.',
            }
        if phase == 'applied':
            _require_present(live)
        present = [name for name in FILE_ORDER if live[name] is not None]
        if not apply:
            if phase == 'rollback':
                return {
                    'status': 'interrupted',
                    'action': 'preview',
                    'files': present,
                    'message': 'Private service input rollback was interrupted; would remove: '
                               + (', '.join(present) or 'none'),
                }
            return {
                'status': 'applied' if phase == 'applied' else 'interrupted',
                'action': 'preview',
                'files': present,
                'message': 'Would roll back private service inputs: '
                           + (', '.join(present) or 'none'),
            }
        if phase != 'rollback':
            record['phase'] = 'rollback'
            _save_record(directory_fd, record)
        for name in FILE_ORDER:
            item = file_at(directory_fd, name, FILE_LIMIT, optional=True)
            if item is None:
                continue
            info, data = item
            entry = record['files'][name]
            if (info.st_uid != os.geteuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != FILE_MODES[name]
                    or _sha256(data) != entry['sha256']
                    or (entry['inode'] is not None
                        and list(_identity(info)) != entry['inode'])):
                raise ServiceError(
                    f'Private service input drifted before removal: {name}. Inspect it manually.'
                )
            if live[name] is not None and _identity(info) != _identity(live[name][0]):
                raise ServiceError(f'Private service input changed during rollback: {name}.')
            os.unlink(name, dir_fd=directory_fd)
        os.fsync(directory_fd)
        for name in FILE_ORDER:
            if file_at(directory_fd, name, FILE_LIMIT, optional=True) is not None:
                raise ServiceError(f'Private service input remains after rollback: {name}.')
        record['phase'] = 'rolled-back'
        _save_record(directory_fd, record)
    return {
        'status': 'rolled-back',
        'action': 'apply',
        'files': [],
        'message': 'Rolled back private service inputs: ' + ', '.join(present),
    }


def inspect_inputs(home):
    """Return a read-only summary of private launchd input ownership and drift."""
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, home)
            fcntl.flock(home_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            directory_fd = _walk_service(stack, home_fd, create=False)
            if directory_fd is None:
                return {'status': 'absent', 'files': []}
            try:
                record = _read_record(directory_fd)
                if record is None:
                    existing = [name for name in FILE_ORDER if _target_present(directory_fd, name)]
                    if existing:
                        return {'status': 'unmanaged', 'files': existing}
                    return {'status': 'absent', 'files': []}
                live = _read_live(directory_fd, record['files'])
                phase = record['phase']
                if phase == 'rolled-back':
                    _require_absent(live)
                    return {'status': 'rolled-back', 'files': []}
                if phase == 'rollback':
                    return {'status': 'interrupted', 'files': list(FILE_ORDER)}
                if phase == 'prepared':
                    return {'status': 'interrupted', 'files': list(FILE_ORDER)}
                _require_present(live)
                return {'status': 'applied', 'files': list(FILE_ORDER)}
            except ServiceError:
                return {'status': 'drift', 'files': []}
    except (OSError, ValueError, RecursionError):
        return {'status': 'unverified', 'files': []}


def activate(home, launchctl, apply=False):
    """Activate the managed batch only after private inputs verify as applied."""
    if inspect_inputs(home)['status'] != 'applied':
        raise ServiceError(
            'Private launchd inputs are not provisioned and verified; provision them before '
            'service activation.'
        )
    if inspect_batch(home)['status'] != 'applied':
        raise ServiceError(
            'Managed LaunchAgent files are not provisioned and verified; apply a verified '
            'stage before service activation.'
        )
    try:
        return service_lifecycle.manage(home, launchctl, 'activate', apply)
    except ValueError as exc:
        raise ServiceError('Cannot activate managed LaunchAgents: ' + str(exc)) from None
    except (OSError, RecursionError):
        raise ServiceError(
            'Cannot activate managed LaunchAgents. Check launchd state and retained files.'
        ) from None
