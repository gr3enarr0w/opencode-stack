#!/usr/bin/env python3
"""Manage only the owned systemd user units for a Linux gateway plan.

The adapter consumes the read-only placement plan from install_plan.py. It is
deliberately narrow: unmanaged or remote components are reported and reused
or skipped, never adopted implicitly, and only unit files named and recorded by
this adapter are changed. Service-manager operations are injectable so fixture
tests never contact a real systemd user manager.
"""

import argparse
import base64
import binascii
from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
from secrets import token_hex
from urllib.parse import urlsplit

# Running the CLI must not create bytecode caches in a checkout.
if __name__ == '__main__':
    sys.dont_write_bytecode = True

from install_plan import preview as preview_plan
from managed_jobs import (absolute_directory, directory, file_at, make_directory,
                          private_file, read_json, require, write_new)

SCHEMA_VERSION = 1
UNIT_DIRECTORY = ('.config', 'systemd', 'user')
MANAGED_DIRECTORY = '.opencode-stack-managed-units'
MANIFEST_NAME = 'manifest.json'
STATE_NAME = 'state.json'
RECORD_LIMIT = 1024 * 1024
UNIT_LIMIT = 64 * 1024
PHASES = ('ready', 'upgrading', 'applied', 'rollback', 'rolled-back')
UNIT_ORDER = ('storage', 'litellm', 'classification')
UNITS = {
    'storage': {'name': 'opencode-stack-storage.service', 'mode': 'postgres'},
    'litellm': {'name': 'opencode-stack-litellm.service', 'mode': 'litellm'},
    'classification': {'name': 'opencode-stack-classification.service', 'mode': 'laya'},
}
UNIT_BY_NAME = {
    spec['name']: {'component': component, 'mode': spec['mode']}
    for component, spec in UNITS.items()
}
DEPENDENCIES = {
    'storage': (),
    'litellm': ('storage',),
    'classification': (),
}
DRIFT_CODES = {
    'unit_drift',
    'unmanaged_unit_conflict',
    'managed_state_drift',
    'unowned_unit_active',
}
NOTE = (
    'Linux adapter uses only the placement plan and an injected service-manager '
    'fixture unless a live Linux systemd user manager is explicitly supplied. '
    'Remote hosts and live service behavior are unverified.'
)


class ServiceManagerError(ValueError):
    """Service-manager operation failed without exposing secret values."""


class _Issues:
    def __init__(self):
        self.conflicts = set()
        self.conflict_codes = set()
        self.warnings = set()
        self.warning_codes = set()

    def conflict(self, code, message):
        self.conflict_codes.add(code)
        self.conflicts.add(message)

    def warning(self, code, message):
        self.warning_codes.add(code)
        self.warnings.add(message)

    @property
    def blocked(self):
        return bool(self.conflicts or self.conflict_codes)


class Systemctl:
    """Small systemctl --user wrapper; fixture tests inject their own manager."""

    def __init__(self, command=('systemctl',), timeout=30):
        self.command = tuple(command)
        self.timeout = timeout

    def _run(self, *args):
        try:
            return subprocess.run(
                [*self.command, '--user', *args],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ServiceManagerError(f'systemctl {args[0]} failed') from exc

    def state(self, unit):
        result = self._run('show', '-p', 'LoadState', '-p', 'ActiveState',
                           '--value', unit)
        require(result.returncode == 0,
                f'cannot inspect systemd user state for {unit} (exit {result.returncode})')
        lines = result.stdout.splitlines()
        load = lines[0] if lines else ''
        active = lines[1] if len(lines) > 1 else ''
        if load == 'not-found' or active in ('inactive', ''):
            return 'inactive'
        if active == 'active':
            return 'active'
        if active == 'failed':
            return 'failed'
        return 'unknown'

    def _change(self, action, unit):
        result = self._run(action, unit)
        require(result.returncode == 0,
                f'systemctl --user {action} failed for {unit} (exit {result.returncode})')

    def enable(self, unit):
        self._change('enable', unit)

    def disable(self, unit):
        self._change('disable', unit)

    def start(self, unit):
        self._change('start', unit)

    def stop(self, unit):
        self._change('stop', unit)

    def restart(self, unit):
        self._change('restart', unit)

    def reset_failed(self, unit):
        self._change('reset-failed', unit)


def _is_loopback(host):
    host = host.lower().rstrip('.')
    if host == 'localhost':
        return True
    import ipaddress
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _endpoint_port(endpoint):
    if not isinstance(endpoint, str):
        return None
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        return None
    if not parsed.hostname:
        return None
    if port is None:
        port = 443 if parsed.scheme == 'https' else 80
    return parsed.hostname.rstrip('.').lower(), port


def _topo_order(specs, issues):
    by_name = {spec['name']: spec for spec in specs}
    remaining = list(specs)
    ordered = []
    while remaining:
        ready = [spec for spec in remaining
                 if all(dep not in {item['name'] for item in remaining}
                        for dep in spec['dependencies'])]
        if not ready:
            issues.conflict('dependency_cycle', 'managed unit dependencies contain a cycle')
            return sorted(specs, key=lambda item: UNIT_ORDER.index(item['component']))
        ready.sort(key=lambda item: UNIT_ORDER.index(item['component']))
        chosen = ready[0]
        ordered.append(chosen)
        remaining.remove(chosen)
    for spec in ordered:
        for dep in spec['dependencies']:
            require(dep in by_name, 'dependency is not in the managed unit batch')
    return ordered


def _plan_units(report, issues):
    services = report.get('services') if isinstance(report.get('services'), dict) else {}
    external = []
    remote = []
    config_only = []
    handling = []
    managed_local = {}
    for component in sorted(services):
        info = services[component]
        if not isinstance(info, dict):
            continue
        ownership = info.get('ownership')
        local = bool(info.get('local'))
        host = info.get('host')
        if not local:
            remote.append({
                'component': component, 'host': host,
                'host_kind': info.get('host_kind'), 'ownership': ownership,
                'handling': 'declared_remote_skipped',
            })
            handling.append({'component': component, 'handling': 'declared_remote_skipped'})
            continue
        if ownership == 'unmanaged':
            if not info.get('adopt'):
                issues.conflict(
                    'unmanaged_adoption',
                    f'unmanaged component {component} requires explicit adoption (set adopt to true)',
                )
            external.append({
                'component': component, 'host': host,
                'adopted': bool(info.get('adopt')), 'handling': 'external_reused',
            })
            handling.append({'component': component, 'handling': 'external_reused'})
            continue
        if ownership != 'managed':
            continue
        if component in UNITS:
            managed_local[component] = info
            handling.append({
                'component': component, 'handling': 'owned_unit',
                'unit': UNITS[component]['name'],
            })
        else:
            config_only.append({
                'component': component, 'host': host,
                'handling': 'configuration_only',
            })
            handling.append({'component': component, 'handling': 'configuration_only'})

    specs = []
    external_components = {item['component'] for item in external}
    for component in UNIT_ORDER:
        if component not in managed_local:
            continue
        info = managed_local[component]
        dependencies = []
        external_dependencies = []
        for dep in DEPENDENCIES[component]:
            if dep in managed_local:
                dependencies.append(UNITS[dep]['name'])
            elif dep in external_components:
                external_dependencies.append(dep)
            else:
                issues.conflict(
                    'missing_dependency',
                    f'managed service {component} requires local managed or adopted dependency {dep}',
                )
        ports = []
        if component in ('litellm', 'classification'):
            parsed = _endpoint_port(info.get('endpoint'))
            if parsed is not None:
                ports.append({'host': parsed[0], 'port': parsed[1], 'loopback': _is_loopback(parsed[0])})
        data_paths = info.get('data_paths')
        if not isinstance(data_paths, list):
            data_paths = []
        specs.append({
            'name': UNITS[component]['name'],
            'component': component,
            'mode': UNITS[component]['mode'],
            'dependencies': dependencies,
            'external_dependencies': external_dependencies,
            'data_paths': sorted(path for path in data_paths if isinstance(path, str)),
            'ports': ports,
            'ownership': 'managed',
        })
    return _topo_order(specs, issues), external, remote, config_only, handling


def _check_ports(specs, issues, port_probe=None, active_owned=None):
    owners = {}
    for spec in specs:
        for entry in spec['ports']:
            key = (entry['host'], entry['port'])
            owners.setdefault(key, []).append(spec['component'])
    for (host, port), components in sorted(owners.items()):
        if len(set(components)) > 1:
            issues.conflict(
                'port_collision',
                f'managed local services share {host}:{port}: '
                + ', '.join(sorted(set(components))),
            )
    if port_probe is None:
        return
    active_owned = active_owned or set()
    for (host, port), components in sorted(owners.items()):
        try:
            occupied = bool(port_probe(host, port))
        except Exception:
            issues.conflict('port_check_failed', f'cannot check port {port} on {host}')
            continue
        if not occupied:
            continue
        if all(UNITS[component]['name'] in active_owned for component in components):
            continue
        issues.conflict(
            'port_in_use',
            f'port {port} on {host} is already in use by another process',
        )


def _default_credential_check(reference):
    if reference.startswith('env:'):
        return bool(os.environ.get(reference[4:]))
    return False


def _credential_report(report, credential_check=None):
    services = report.get('services') if isinstance(report.get('services'), dict) else {}
    refs = set()
    secrets = services.get('secrets')
    if isinstance(secrets, dict) and isinstance(secrets.get('references'), list):
        refs.update(ref for ref in secrets['references'] if isinstance(ref, str))
    client = services.get('client')
    if isinstance(client, dict) and isinstance(client.get('gateway_key_ref'), str):
        refs.add(client['gateway_key_ref'])
    providers = report.get('providers') if isinstance(report.get('providers'), list) else []
    for provider in providers:
        if isinstance(provider, dict) and isinstance(provider.get('credential_ref'), str):
            refs.add(provider['credential_ref'])
    rows = []
    missing = []
    checker = credential_check or _default_credential_check
    for reference in sorted(refs):
        try:
            available = bool(checker(reference))
        except Exception:
            available = False
        rows.append({'reference': reference, 'available': available})
        if not available:
            missing.append(reference)
    return rows, missing


def _check_credentials(report, issues, credential_check=None):
    rows, missing = _credential_report(report, credential_check)
    for reference in missing:
        issues.conflict(
            'missing_secret',
            f'credential reference {reference} is unavailable',
        )
    if any(ref.startswith('keychain:') for ref in (row['reference'] for row in rows)):
        if credential_check is None:
            issues.warning(
                'secret_backend_unwired',
                'keychain references require an explicit Linux credential provider',
            )
    return rows


def _walk_unit_dir(stack, home_fd, create=False):
    fd = home_fd
    for part in UNIT_DIRECTORY:
        child = directory(stack, fd, part, optional=True)
        if child is None:
            if not create:
                return None
            child = make_directory(stack, fd, part)
        fd = child
    return fd


def _atomic_json(parent_fd, name, value):
    scratch = name + '.' + token_hex(8) + '.tmp'
    data = json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii') + b'\n'
    write_new(parent_fd, scratch, data)
    try:
        os.replace(scratch, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    except OSError:
        try:
            os.unlink(scratch, dir_fd=parent_fd)
        except OSError:
            pass
        raise
    os.fsync(parent_fd)


def _safe_relative_path(value):
    return (
        isinstance(value, str) and bool(value) and not value.startswith('/')
        and '\\' not in value and '\x00' not in value
        and all(part not in ('', '.', '..') for part in value.split('/'))
    )


def _unit_command(data):
    """Parse a fixed launcher command without shell or systemd expansions."""
    try:
        lines = bytes(data).decode("utf-8").splitlines()
        commands = [line[len("ExecStart="):] for line in lines if line.startswith("ExecStart=")]
        require(len(commands) == 1, "invalid managed unit command")
        parts = shlex.split(commands[0])
    except (UnicodeDecodeError, ValueError):
        raise ValueError("invalid managed unit command") from None
    require(len(parts) in (3, 4) and parts[0] == "/bin/sh"
            and parts[2] in ("postgres", "litellm", "laya")
            and (len(parts) == 3 or (parts[2] == "litellm"
                 and re.fullmatch(r"[1-9][0-9]{0,4}", parts[3]) is not None
                 and int(parts[3]) <= 65535))
            and Path(parts[1]).is_absolute() and ".." not in Path(parts[1]).parts
            and Path(parts[1]).name == "run-service.sh"
            and not any(ch in parts[1] for ch in '\r\n"\\%$')
            and all(ord(ch) >= 32 and ord(ch) != 127 for ch in parts[1])
            and os.path.normpath(parts[1]) == parts[1],
            "invalid managed launcher path")
    return parts


def unit_launcher_path(data):
    return _unit_command(data)[1]


def unit_listen_port(name, data):
    """Read the fixed loopback port from the pinned launcher command."""
    defaults = {"opencode-stack-storage.service": 4414,
                "opencode-stack-litellm.service": 4412,
                "opencode-stack-classification.service": 4413}
    require(name in defaults, "invalid managed unit")
    parts = _unit_command(data)
    require(parts[2] == UNIT_BY_NAME[name]["mode"], "invalid managed unit mode")
    return int(parts[3]) if len(parts) == 4 else defaults[name]


def validate_unit(name, data, plan_digest):
    require(name in UNIT_BY_NAME, 'unknown managed unit name')
    require(isinstance(data, (bytes, bytearray)) and len(data) <= UNIT_LIMIT,
            f'invalid managed unit payload: {name}')
    data = bytes(data)
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'invalid managed unit text: {name}') from None
    require('\x00' not in text and '\r' not in text and text.endswith('\n'),
            f'invalid managed unit text: {name}')
    lines = text.splitlines()
    info = UNIT_BY_NAME[name]
    unit_listen_port(name, data)
    unit_launcher_path(data)
    require(not any(line.startswith(("Environment=", "EnvironmentFile=", "PassEnvironment=", "UnsetEnvironment=",
                                      "ExecStartPre=", "ExecStartPost=", "ExecCondition=",
                                      "ExecStop=", "ExecStopPost=")) for line in lines),
            'unsupported unit environment or command directive')
    require(f'# plan-digest: {plan_digest}' in lines, f'unit plan digest mismatch: {name}')
    require(f'# component: {info["component"]}' in lines, f'unit component mismatch: {name}')
    require('Description=' in text and '[Unit]' in lines and '[Service]' in lines
            and '[Install]' in lines, f'invalid unit sections: {name}')
    exec_lines = [line for line in lines if line.startswith('ExecStart=')]
    require(len(exec_lines) == 1 and '/run-service.sh' in exec_lines[0]
            and _unit_command(data)[2] == info['mode'],
            f'invalid unit ExecStart: {name}')
    require('UMask=0077' in lines and 'NoNewPrivileges=yes' in lines,
            f'invalid unit hardening: {name}')
    if info['component'] == 'litellm':
        require(('Requires=opencode-stack-storage.service' in lines)
                != ('# external-dependency: storage' in lines),
                f'invalid unit dependency: {name}')
    else:
        require(not any(line.startswith('Requires=') for line in lines),
                f'invalid unit dependency: {name}')
    require(not any('__OPENCODE_STACK_GATEWAY__' in line for line in lines),
            f'unrendered unit marker: {name}')
    expected = [
        '# managed-by: opencode-stack linux_services.py',
        f'# plan-digest: {plan_digest}',
        f'# component: {info["component"]}',
        '[Unit]', f'Description=OpenCode Stack {info["component"]} managed user unit',
        'After=network.target',
    ]
    if info["component"] == "litellm":
        if 'Requires=opencode-stack-storage.service' in lines:
            expected.extend(['After=opencode-stack-storage.service',
                             'Requires=opencode-stack-storage.service'])
        else:
            expected.append('# external-dependency: storage')
    expected.extend(['[Service]', 'Type=simple', exec_lines[0],
                     'Restart=on-failure', 'RestartSec=5', 'TimeoutStopSec=15',
                     'UMask=0077', 'NoNewPrivileges=yes', '[Install]',
                     'WantedBy=default.target'])
    require(lines == expected, f'unsupported managed unit directive: {name}')
    return True


def _render_units(specs, plan_digest, gateway):
    gateway = Path(gateway)
    if not gateway.is_absolute() or '..' in gateway.parts or not gateway.is_dir():
        raise ValueError('gateway must be an existing absolute directory without parent traversal')
    script = str(gateway / 'run-service.sh')
    if any(ch in script for ch in '\r\n"\\%$') or any(ord(ch) < 32 for ch in script):
        raise ValueError('gateway path contains unsupported unit characters')
    quoted = f'"{script}"' if any(ch.isspace() for ch in script) else script
    rendered = {}
    for spec in specs:
        lines = [
            '# managed-by: opencode-stack linux_services.py',
            f'# plan-digest: {plan_digest}',
            f'# component: {spec["component"]}',
            '[Unit]',
            f'Description=OpenCode Stack {spec["component"]} managed user unit',
            'After=network.target',
        ]
        for dep in spec['dependencies']:
            lines.append(f'After={dep}')
            lines.append(f'Requires={dep}')
        for dep in spec['external_dependencies']:
            lines.append(f'# external-dependency: {dep}')
        lines.extend([
            '[Service]',
            'Type=simple',
            f'ExecStart=/bin/sh {quoted} {spec["mode"]}',
            'Restart=on-failure',
            'RestartSec=5',
            'TimeoutStopSec=15',
            'UMask=0077',
            'NoNewPrivileges=yes',
            '[Install]',
            'WantedBy=default.target',
        ])
        if spec['component'] == 'litellm':
            port = spec['ports'][0]['port'] if spec['ports'] else 4412
            require(type(port) is int and 1 <= port <= 65535, 'invalid LiteLLM port')
            if port != 4412:
                index = next(i for i, line in enumerate(lines) if line.startswith('ExecStart='))
                lines[index] += ' ' + str(port)
        data = ('\n'.join(lines) + '\n').encode('utf-8')
        validate_unit(spec['name'], data, plan_digest)
        rendered[spec['name']] = data
    return rendered


def _manifest_entry(spec, data):
    return {
        'component': spec['component'],
        'mode': spec['mode'],
        'sha256': sha256(data).hexdigest(),
        'data': base64.b64encode(data).decode('ascii'),
        'dependencies': list(spec['dependencies']),
        'external_dependencies': list(spec['external_dependencies']),
        'data_paths': list(spec['data_paths']),
    }


def _decode_entry(name, entry, plan_digest):
    require(isinstance(entry, dict)
            and entry.keys() == {'component', 'mode', 'sha256', 'data', 'dependencies',
                                 'external_dependencies', 'data_paths'},
            f'invalid managed unit record: {name}')
    component, mode = entry['component'], entry['mode']
    require(component in UNITS and UNITS[component]['name'] == name
            and mode == UNITS[component]['mode'], f'invalid managed unit identity: {name}')
    encoded = entry['data']
    require(isinstance(encoded, str) and encoded.isascii(), f'invalid managed unit encoding: {name}')
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(f'invalid managed unit encoding: {name}') from None
    require(base64.b64encode(data).decode('ascii') == encoded,
            f'noncanonical managed unit encoding: {name}')
    require(isinstance(entry['sha256'], str) and re.fullmatch('[0-9a-f]{64}', entry['sha256'])
            and sha256(data).hexdigest() == entry['sha256'],
            f'managed unit digest mismatch: {name}')
    validate_unit(name, data, plan_digest)
    for field in ('dependencies', 'external_dependencies', 'data_paths'):
        require(isinstance(entry[field], list)
                and all(isinstance(item, str) for item in entry[field]),
                f'invalid managed unit {field}: {name}')
    require(all(_safe_relative_path(path) for path in entry['data_paths']),
            f'invalid managed data path in record: {name}')
    return data


def validate_manifest(record):
    require(isinstance(record, dict)
            and (record.keys() == {'version', 'plan_digest', 'units'}
                 or record.keys() == {'version', 'plan_digest', 'release_revision', 'units'})
            and record.get('version') == 1
            and isinstance(record.get('plan_digest'), str)
            and re.fullmatch('[0-9a-f]{64}', record['plan_digest']),
            'invalid managed unit manifest')
    release_revision = record.get('release_revision')
    if release_revision is not None:
        require(isinstance(release_revision, str) and release_revision
                and len(release_revision) <= 512
                and all(ord(ch) >= 32 for ch in release_revision),
                'invalid managed unit release revision')
    units = record.get('units')
    require(isinstance(units, dict) and len(units) <= len(UNITS),
            'invalid managed unit manifest')
    for name, entry in sorted(units.items()):
        _decode_entry(name, entry, record['plan_digest'])
        for dep in entry['dependencies']:
            require(dep in units and dep != name, f'invalid managed unit dependency: {name}')
    return record


def validate_state(state, manifest):
    require(isinstance(state, dict)
            and state.keys() == {'version', 'plan_digest', 'phase', 'active', 'pending'}
            and state.get('version') == 1
            and state.get('plan_digest') == manifest['plan_digest']
            and state.get('phase') in PHASES
            and type(state.get('active')) is bool
            and isinstance(state.get('pending'), list)
            and all(isinstance(name, str) and name in manifest['units']
                    for name in state['pending'])
            and len(set(state['pending'])) == len(state['pending']),
            'invalid lifecycle journal or journal belongs to another plan')
    if state['phase'] == 'ready':
        require(not state['active'] and not state['pending'], 'invalid ready lifecycle journal')
    if state['phase'] == 'upgrading':
        require(not state['pending'], 'invalid upgrading lifecycle journal')
    if state['phase'] in ('rollback', 'rolled-back'):
        require(not state['active'] and not state['pending'],
                'invalid rollback lifecycle journal')
    return state


def _load_managed(stack, unit_fd):
    md = directory(stack, unit_fd, MANAGED_DIRECTORY, private=True, optional=True)
    if md is None:
        return None
    has_manifest = file_at(md, MANIFEST_NAME, RECORD_LIMIT, optional=True) is not None
    has_state = file_at(md, STATE_NAME, RECORD_LIMIT, optional=True) is not None
    require(has_manifest and has_state, 'incomplete managed unit record')
    manifest = validate_manifest(read_json(private_file(md, MANIFEST_NAME, RECORD_LIMIT)))
    state = validate_state(read_json(private_file(md, STATE_NAME, RECORD_LIMIT)), manifest)
    return {'fd': md, 'manifest': manifest, 'state': state}


def _write_manifest(md, manifest):
    validated = validate_manifest(manifest)
    _atomic_json(md, MANIFEST_NAME, validated)
    return validated


def _write_state(md, manifest, state):
    validated = validate_state(state, manifest)
    _atomic_json(md, STATE_NAME, validated)
    return validated


PREVIOUS_NAME = 'previous.json'


def validate_previous(record):
    require(isinstance(record, dict)
            and set(record) in (
                {'version', 'manifest', 'active'},
                {'version', 'manifest', 'active', 'next'},
            )
            and record.get('version') == 1
            and type(record.get('active')) is bool,
            'invalid retained previous managed unit generation')
    validate_manifest(record['manifest'])
    if 'next' in record:
        validate_manifest(record['next'])
    return record


def _load_previous(md):
    raw = file_at(md, PREVIOUS_NAME, RECORD_LIMIT, optional=True)
    if raw is None:
        return None
    return validate_previous(read_json(private_file(md, PREVIOUS_NAME, RECORD_LIMIT)))


def _write_previous(md, manifest, active, next_manifest=None):
    record = {'version': 1, 'manifest': manifest, 'active': active}
    if next_manifest is not None:
        record['next'] = next_manifest
    validate_previous(record)
    _atomic_json(md, PREVIOUS_NAME, record)
    return record


def _remove_previous(md):
    if file_at(md, PREVIOUS_NAME, RECORD_LIMIT, optional=True) is not None:
        os.unlink(PREVIOUS_NAME, dir_fd=md)
        os.fsync(md)


def _ordered_specs(manifest):
    names = {spec['name'] for spec in manifest['units'].values()}
    ordered = []
    for component in UNIT_ORDER:
        spec = UNITS[component]
        if spec['name'] in names:
            ordered.append({'name': spec['name'], 'component': component})
    require(len(ordered) == len(names), 'unknown managed unit in manifest')
    return ordered


def _replace_unit_file(fd, name, data):
    scratch = '.' + name + '.' + token_hex(8) + '.tmp'
    write_new(fd, scratch, data)
    try:
        os.replace(scratch, name, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        try:
            os.unlink(scratch, dir_fd=fd)
        except OSError:
            pass
        raise


def _check_data_path(stack, home_fd, rel, component, issues):
    fd = home_fd
    parts = rel.split('/')
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        try:
            info = os.stat(part, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return 'absent'
        except OSError:
            issues.conflict(
                'unsafe_permissions',
                f'managed data path {rel} for {component} is inaccessible',
            )
            return 'blocked'
        if not stat.S_ISDIR(info.st_mode):
            issues.conflict(
                'unsafe_permissions',
                f'managed data path {rel} for {component} is not a directory',
            )
            return 'blocked'
        try:
            fd = directory(stack, fd, part, private=last)
        except (OSError, ValueError):
            issues.conflict(
                'unsafe_permissions',
                f'managed data path {rel} for {component} must be a private directory '
                'owned by the current user',
            )
            return 'blocked'
    return 'private'


def _existing_owned_and_states(stack, unit_fd, record, specs, manager, issues):
    existing_owned = set()
    manager_states = {}
    state = record['state'] if record else None
    phase = state['phase'] if state else None
    manifest_units = record['manifest']['units'] if record else {}
    for spec in specs:
        name = spec['name']
        live = None
        unreadable = False
        if unit_fd is not None:
            try:
                live = file_at(unit_fd, name, UNIT_LIMIT, optional=True)
            except (OSError, ValueError, RecursionError) as exc:
                unreadable = True
                issues.conflict(
                    'unit_drift',
                    f'unit file at reserved name {name} is unsafe or unreadable: {exc}',
                )
        entry = manifest_units.get(name)
        expected = _decode_entry(name, entry, record['manifest']['plan_digest']) if entry else None
        if live is not None:
            info, data = live
            owned = (expected is not None and data == expected
                     and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600)
            if owned:
                if phase == 'rolled-back':
                    issues.conflict('unit_drift', f'unit file appeared after uninstall: {name}')
                else:
                    existing_owned.add(name)
            elif phase == 'rolled-back':
                issues.conflict('unit_drift', f'unexpected unit file after uninstall: {name}')
            elif expected is not None:
                issues.conflict('unit_drift', f'managed unit file drifted: {name}')
            else:
                issues.conflict(
                    'unmanaged_unit_conflict',
                    f'a different unit file already exists at reserved name {name}',
                )
        elif expected is not None and not unreadable:
            if phase == 'applied':
                issues.conflict('unit_drift', f'managed unit file is missing: {name}')
            elif phase == 'rolled-back':
                pass
        if manager is not None:
            try:
                value = manager.state(name)
            except Exception:
                issues.conflict('manager_unavailable',
                                f'cannot inspect service manager state for {name}')
                value = 'unknown'
            if value not in ('active', 'inactive', 'failed', 'unknown'):
                issues.conflict('manager_unavailable',
                                f'unexpected service manager state for {name}: {value}')
                value = 'unknown'
            manager_states[name] = value
            if value in ('active', 'failed') and name not in existing_owned:
                issues.conflict(
                    'unowned_unit_active',
                    f'service manager reports unit {name} {value} but it is not owned by this installation',
                )
            if phase in ('rollback', 'rolled-back') and value in ('active', 'failed'):
                issues.conflict('unit_drift',
                                f'unit {name} should be inactive after rollback or uninstall')
            if (phase == 'applied' and state['active'] is False and name in existing_owned
                    and value in ('active', 'failed') and name not in state['pending']):
                issues.conflict('unit_drift',
                                f'unit {name} is active while the lifecycle journal records inactive')
    return existing_owned, manager_states


def _analyze(plan, home, *, manager=None, port_probe=None, credential_check=None,
             check_local=True, check_ports=True, check_credentials=True,
             allow_uninstall_resume=False, allow_upgrade=False):
    preview = preview_plan(plan, home, check_local=check_local)
    issues = _Issues()
    issues.conflicts.update(preview.get('conflicts', []))
    issues.conflict_codes.update(preview.get('conflict_codes', []))
    issues.warnings.update(preview.get('warnings', []))
    issues.warning_codes.update(preview.get('warning_codes', []))
    credentials, _missing = _credential_report(preview, credential_check)
    specs = []
    external = []
    remote = []
    config_only = []
    handling = []
    existing_owned = set()
    manager_states = {}
    record_summary = None
    if not preview.get('blocked'):
        specs, external, remote, config_only, handling = _plan_units(preview, issues)
        if check_credentials:
            _check_credentials(preview, issues, credential_check)
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, home)
            try:
                unit_fd = _walk_unit_dir(stack, home_fd, create=False)
            except (OSError, ValueError, RecursionError) as exc:
                unit_fd = None
                issues.conflict('unsafe_permissions',
                                f'systemd user unit directory is unsafe: {exc}')
            record = None
            if unit_fd is not None:
                try:
                    record = _load_managed(stack, unit_fd)
                except (OSError, ValueError, RecursionError) as exc:
                    issues.conflict('managed_state_drift',
                                    f'managed unit record is invalid or drifted: {exc}')
            if record is not None:
                manifest = record['manifest']
                state = record['state']
                record_summary = {
                    'plan_digest': manifest['plan_digest'],
                    'phase': state['phase'],
                    'active': state['active'],
                    'pending': list(state['pending']),
                    'units': sorted(manifest['units']),
                    'release_revision': manifest.get('release_revision'),
                }
                if manifest['plan_digest'] != preview['plan_digest'] and not allow_upgrade:
                    issues.conflict('managed_plan_mismatch',
                                    'existing managed units belong to a different plan')
                if sorted(manifest['units']) != sorted(spec['name'] for spec in specs):
                    issues.conflict('managed_plan_mismatch',
                                    'existing managed unit set differs from the plan')
                if state['phase'] == 'ready':
                    issues.conflict('managed_state_drift',
                                    'managed unit provisioning was interrupted; inspect or uninstall')
                if state['phase'] == 'upgrading' and not allow_upgrade:
                    issues.conflict('managed_state_drift',
                                    'managed unit upgrade was interrupted; inspect or recover')
                if state['phase'] == 'rollback' and not allow_uninstall_resume:
                    issues.conflict('uninstall_interrupted',
                                    'file removal interrupted; rerun uninstall --apply')
            existing_owned, manager_states = _existing_owned_and_states(
                stack, unit_fd, record, specs, manager, issues)
            if check_ports:
                active_owned = {
                    name for name in existing_owned
                    if manager_states.get(name) == 'active'
                }
                _check_ports(specs, issues, port_probe, active_owned)
            for spec in specs:
                for rel in spec['data_paths']:
                    _check_data_path(stack, home_fd, rel, spec['component'], issues)
    return {
        'preview': preview,
        'plan_digest': preview['plan_digest'],
        'preview_digest': preview['preview_digest'],
        'profile': preview.get('profile'),
        'specs': specs,
        'external': external,
        'remote': remote,
        'config_only': config_only,
        'handling': sorted(handling, key=lambda item: item['component']),
        'credentials': credentials,
        'issues': issues,
        'manager_states': manager_states,
        'existing_owned': sorted(existing_owned),
        'record': record_summary,
    }


def _base_report(ctx, mode):
    issues = ctx['issues']
    units = []
    for spec in ctx['specs']:
        name = spec['name']
        units.append({
            'name': name,
            'component': spec['component'],
            'mode': spec['mode'],
            'dependencies': list(spec['dependencies']),
            'external_dependencies': list(spec['external_dependencies']),
            'data_paths': list(spec['data_paths']),
            'ports': [{'host': entry['host'], 'port': entry['port']}
                      for entry in spec['ports']],
            'manager_state': ctx['manager_states'].get(name, 'unknown'),
            'owned': name in ctx['existing_owned'],
        })
    return {
        'schema_version': SCHEMA_VERSION,
        'mode': mode,
        'status': 'blocked' if issues.blocked else 'ready',
        'blocked': issues.blocked,
        'plan_digest': ctx['plan_digest'],
        'preview_digest': ctx['preview_digest'],
        'profile': ctx['profile'],
        'units': units,
        'startup_order': [spec['name'] for spec in ctx['specs']],
        'services': ctx['handling'],
        'external_services': sorted(ctx['external'], key=lambda item: item['component']),
        'remote_services': sorted(ctx['remote'], key=lambda item: item['component']),
        'configuration_only': sorted(ctx['config_only'], key=lambda item: item['component']),
        'credentials': ctx['credentials'],
        'managed': ctx['record'],
        'conflicts': sorted(issues.conflicts),
        'conflict_codes': sorted(issues.conflict_codes),
        'warnings': sorted(issues.warnings),
        'warning_codes': sorted(issues.warning_codes),
        'note': NOTE,
    }


def _block(report, code, message):
    result = dict(report)
    result['blocked'] = True
    result['status'] = 'blocked'
    result['conflicts'] = sorted(set(result.get('conflicts', [])) | {message})
    result['conflict_codes'] = sorted(set(result.get('conflict_codes', [])) | {code})
    return result


def inventory(plan, home, *, manager=None, port_probe=None, credential_check=None,
              check_local=True):
    ctx = _analyze(plan, home, manager=manager, port_probe=port_probe,
                   credential_check=credential_check, check_local=check_local)
    report = _base_report(ctx, 'inventory')
    report['message'] = ('Inventory blocked.' if report['blocked']
                         else 'Inventory ready; no services or files were changed.')
    return report


def _read_stage(stack, stage, expected_digest, expected_revision=None):
    stage = Path(stage)
    require(stage.is_absolute() and '..' not in stage.parts and stage.name,
            'expected an absolute stage path without parent traversal')
    parent = absolute_directory(stack, stage.parent)
    manifest_raw = private_file(parent, stage.name + '.ownership.json', RECORD_LIMIT)
    record = read_json(manifest_raw)
    require(isinstance(record, dict)
            and set(record) in ({'version', 'plan_digest', 'units'},
                                {'version', 'plan_digest', 'release_revision', 'units'})
            and type(record.get('version')) is int and record.get('version') == 1
            and record.get('plan_digest') == expected_digest,
            'invalid staging manifest or stage belongs to another plan')
    if 'release_revision' in record:
        revision = record['release_revision']
        require(isinstance(revision, str) and revision and len(revision) <= 512
                and all(32 <= ord(ch) < 127 for ch in revision),
                'invalid staged release revision')
        require(expected_revision is not None and revision == expected_revision,
                'staged release revision differs from requested revision')
    units = record.get('units')
    require(isinstance(units, dict) and units and set(units) <= set(UNIT_BY_NAME),
            'invalid staging manifest')
    fd = directory(stack, parent, stage.name, private=True)
    require(set(os.listdir(fd)) == set(units), 'staging directory differs from manifest')
    payloads = {}
    for name, digest in sorted(units.items()):
        require(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest),
                f'invalid staged unit digest: {name}')
        data = private_file(fd, name, UNIT_LIMIT)
        require(sha256(data).hexdigest() == digest, f'staged unit differs: {name}')
        validate_unit(name, data, expected_digest)
        payloads[name] = data
    return payloads, record


def stage(plan, home, destination, *, manager=None, port_probe=None,
          credential_check=None, check_local=True, gateway=None):
    destination = Path(destination)
    ctx = _analyze(plan, home, manager=manager, port_probe=port_probe,
                   credential_check=credential_check, check_local=check_local)
    report = _base_report(ctx, 'stage')
    if report['blocked']:
        report['message'] = 'Staging refused; plan or host validation is blocked.'
        return report
    specs = ctx['specs']
    if not specs:
        report['status'] = 'empty'
        report['message'] = 'Plan has no managed local service units; nothing staged.'
        return report
    require(destination.is_absolute() and '..' not in destination.parts and destination.name,
            'expected an absolute stage destination without parent traversal')
    gateway = Path(__file__).resolve().parent if gateway is None else Path(gateway)
    payloads = _render_units(specs, ctx['plan_digest'], gateway)
    ownership_name = destination.name + '.ownership.json'
    with ExitStack() as stack:
        parent = absolute_directory(stack, destination.parent)
        require(file_at(parent, destination.name, UNIT_LIMIT, optional=True) is None
                and file_at(parent, ownership_name, RECORD_LIMIT, optional=True) is None,
                'stage destination or ownership manifest already exists')
        fd = make_directory(stack, parent, destination.name)
        created = []
        manifest_written = False
        try:
            for spec in specs:
                name = spec['name']
                data = payloads[name]
                write_new(fd, name, data)
                created.append(name)
            record = {
                'version': 1,
                'plan_digest': ctx['plan_digest'],
                'units': {spec['name']: sha256(payloads[spec['name']]).hexdigest()
                          for spec in specs},
            }
            raw = json.dumps(record, sort_keys=True, separators=(',', ':')).encode('ascii') + b'\n'
            write_new(parent, ownership_name, raw)
            manifest_written = True
            os.fsync(parent)
        except BaseException:
            for name in created:
                try:
                    os.unlink(name, dir_fd=fd)
                except OSError:
                    pass
            try:
                os.rmdir(destination.name, dir_fd=parent)
            except OSError:
                pass
            if manifest_written:
                try:
                    os.unlink(ownership_name, dir_fd=parent)
                except OSError:
                    pass
            raise
    report['status'] = 'staged'
    report['staged_units'] = {name: sha256(payloads[name]).hexdigest()
                              for name in sorted(payloads)}
    report['message'] = (f'Staged {len(payloads)} managed Linux units. '
                         'None installed or started.')
    return report


def _force_active(manager, unit):
    state = manager.state(unit)
    if state == 'active':
        return
    if state not in ('inactive', 'failed'):
        raise ServiceManagerError(f'cannot activate {unit} from state {state}')
    if state == 'failed':
        manager.reset_failed(unit)
        state = manager.state(unit)
        if state == 'active':
            return
    manager.enable(unit)
    manager.start(unit)
    current = manager.state(unit)
    require(current == 'active', f'managed unit {unit} failed to start (state: {current})')


def _force_inactive(manager, unit):
    state = manager.state(unit)
    if state == 'failed':
        manager.reset_failed(unit)
        state = manager.state(unit)
    if state == 'active':
        manager.stop(unit)
    manager.disable(unit)
    current = manager.state(unit)
    if current == 'failed':
        manager.reset_failed(unit)
        current = manager.state(unit)
    require(current == 'inactive', f'managed unit {unit} did not stop (state: {current})')


def _restore_registrations(md, manifest, state, manager, specs, desired, pending):
    try:
        if desired:
            for spec in specs:
                if spec['name'] in pending:
                    _force_active(manager, spec['name'])
            for spec in specs:
                require(manager.state(spec['name']) == 'active',
                        f'managed unit {spec["name"]} is not active after restore')
        else:
            for spec in reversed(specs):
                if spec['name'] in pending:
                    _force_inactive(manager, spec['name'])
            for spec in specs:
                require(manager.state(spec['name']) == 'inactive',
                        f'managed unit {spec["name"]} is not inactive after restore')
        return _write_state(md, manifest, {**state, 'active': desired, 'pending': []})
    except (OSError, ValueError) as exc:
        raise ServiceManagerError(f'restore failed: {exc}') from exc


def _handle_manager_failure(md, manifest, state, manager, specs, desired, pending, exc):
    try:
        _restore_registrations(md, manifest, state, manager, specs, desired, pending)
    except (OSError, ValueError) as recovery_error:
        raise ServiceManagerError(
            f'{exc}; rollback incomplete: {recovery_error}; run recover'
        ) from recovery_error
    raise ServiceManagerError(f'{exc}; restored prior registrations') from exc


def _activate_units(md, manifest, state, manager, specs):
    names = [spec['name'] for spec in specs]
    if (state['active'] and not state['pending']
            and all(manager.state(name) == 'active' for name in names)):
        return state
    original = state['active']
    pending = list(state['pending'])
    try:
        for spec in specs:
            name = spec['name']
            current = manager.state(name)
            if current == 'active':
                continue
            if current not in ('inactive', 'failed'):
                raise ServiceManagerError(
                    f'cannot activate managed unit {name} from state {current}')
            state = _write_state(md, manifest, {**state, 'pending': [*pending, name]})
            pending.append(name)
            if current == 'failed':
                manager.reset_failed(name)
                current = manager.state(name)
                if current == 'active':
                    continue
            manager.enable(name)
            manager.start(name)
            now = manager.state(name)
            require(now == 'active', f'managed unit {name} failed to start (state: {now})')
        for name in names:
            require(manager.state(name) == 'active',
                    f'managed unit {name} is not active after activation')
    except (OSError, ValueError) as exc:
        if not pending:
            raise
        _handle_manager_failure(md, manifest, state, manager, specs, original, pending, exc)
    return _write_state(md, manifest, {**state, 'active': True, 'pending': []})


def _deactivate_units(md, manifest, state, manager, specs):
    names = [spec['name'] for spec in specs]
    if (not state['active'] and not state['pending']
            and all(manager.state(name) == 'inactive' for name in names)):
        return state
    original = state['active']
    pending = list(state['pending'])
    try:
        for spec in reversed(specs):
            name = spec['name']
            state = _write_state(md, manifest, {**state, 'pending': [*pending, name]})
            pending.append(name)
            _force_inactive(manager, name)
        for name in names:
            require(manager.state(name) == 'inactive',
                    f'managed unit {name} is active after deactivation')
    except (OSError, ValueError) as exc:
        if not pending:
            raise
        _handle_manager_failure(md, manifest, state, manager, specs, original, pending, exc)
    return _write_state(md, manifest, {**state, 'active': False, 'pending': []})


def _restart_units(md, manifest, state, manager, specs):
    original = state['active']
    pending = list(state['pending'])
    try:
        for spec in specs:
            name = spec['name']
            current = manager.state(name)
            if current not in ('active', 'failed'):
                raise ServiceManagerError(f'managed unit {name} is not active; cannot restart')
            state = _write_state(md, manifest, {**state, 'pending': [*pending, name]})
            pending.append(name)
            if current == 'failed':
                manager.reset_failed(name)
            manager.restart(name)
            now = manager.state(name)
            require(now == 'active', f'managed unit {name} failed to restart (state: {now})')
        for spec in specs:
            require(manager.state(spec['name']) == 'active',
                    f'managed unit {spec["name"]} is not active after restart')
    except (OSError, ValueError) as exc:
        if not pending:
            raise
        _handle_manager_failure(md, manifest, state, manager, specs, original, pending, exc)
    return _write_state(md, manifest, {**state, 'active': True, 'pending': []})


def _post_apply_report(plan, home, mode, manager, credential_check, check_local, message,
                       allow_upgrade=False):
    post = _analyze(plan, home, manager=manager, credential_check=credential_check,
                    check_local=check_local, check_ports=False,
                    check_credentials=mode in ('activate', 'restart'),
                    allow_upgrade=allow_upgrade)
    result = _base_report(post, mode)
    result['applied'] = True
    result['message'] = message
    if not result['blocked']:
        result['status'] = _derive_status(result)
    return result


def activate(plan, home, stage_path=None, *, manager, apply=False, port_probe=None,
             credential_check=None, check_local=True, upgrade=False,
             release_revision=None, expected_stage_units=None):
    require(manager is not None, 'a service manager is required')
    require(release_revision is None or (
        isinstance(release_revision, str) and release_revision
        and len(release_revision) <= 512 and all(ord(ch) >= 32 for ch in release_revision)),
        'release revision must be nonempty printable text')
    ctx = _analyze(plan, home, manager=manager, port_probe=port_probe,
                   credential_check=credential_check, check_local=check_local,
                   allow_upgrade=upgrade)
    report = _base_report(ctx, 'activate')
    if report['blocked']:
        report['message'] = 'Activation refused; validation is blocked.'
        return report
    specs = ctx['specs']
    record = ctx['record']
    if not specs:
        report['status'] = 'empty'
        report['applied'] = False
        report['message'] = 'Plan has no managed local service units; no changes.'
        return report
    if record and record['phase'] == 'rolled-back':
        return _block(report, 'batch_uninstalled',
                      'managed units were uninstalled; archive the managed backup before provisioning again')
    if record and record['phase'] == 'rollback':
        return _block(report, 'uninstall_interrupted',
                      'file removal interrupted; rerun uninstall --apply')
    if record and record['pending']:
        return _block(report, 'runtime_interrupted',
                      'runtime operation interrupted; preview recover, then run recover --apply')
    same_plan = bool(record and record['plan_digest'] == ctx['plan_digest'])
    if record and not same_plan:
        require(upgrade, 'existing managed units belong to a different plan')
        require(record['phase'] == 'applied' and not record['pending'],
                'managed unit batch is not ready for upgrade')
    payloads = None
    if stage_path is not None:
        with ExitStack() as stack:
            payloads, _stage_record = _read_stage(stack, Path(stage_path), ctx['plan_digest'], release_revision)
        if expected_stage_units is not None:
            require(isinstance(expected_stage_units, dict)
                    and {name: sha256(data).hexdigest() for name, data in payloads.items()}
                    == expected_stage_units,
                    'stage differs from pinned unit snapshot')
        for spec in specs:
            if spec['component'] == 'litellm' and spec['name'] in payloads:
                expected_port = spec['ports'][0]['port'] if spec['ports'] else 4412
                require(unit_listen_port(spec['name'], payloads[spec['name']]) == expected_port,
                        'staged LiteLLM port differs from approved plan')
        expected_names = {spec['name'] for spec in specs}
        require(set(payloads) == expected_names, 'stage does not match planned managed units')
        if record and same_plan:
            with ExitStack() as stack:
                home_fd = absolute_directory(stack, home)
                unit_fd = _walk_unit_dir(stack, home_fd, create=False)
                loaded = _load_managed(stack, unit_fd)
                require(loaded is not None, 'managed unit record is missing')
                manifest_units = loaded['manifest']['units']
                retained = {
                    name: _decode_entry(name, entry, loaded['manifest']['plan_digest'])
                    for name, entry in manifest_units.items()
                }
            require(payloads == retained, 'stage does not match retained managed units')
    elif apply and not record:
        raise ValueError('activate requires --stage for a new managed unit batch')
    if not apply:
        report['applied'] = False
        if record and not same_plan:
            report['message'] = ('Would upgrade managed Linux units and retain the previous '
                                 'generation: ' + ', '.join(report['startup_order']) + '.')
        elif record:
            if record['active']:
                unhealthy = [unit['name'] for unit in report['units']
                             if unit['manager_state'] != 'active']
                if unhealthy:
                    report['message'] = ('Would start or restart managed Linux units: '
                                         + ', '.join(unhealthy) + '.')
                else:
                    report['message'] = ('No registration changes for managed Linux units: '
                                         + ', '.join(report['startup_order']) + '.')
            else:
                report['message'] = ('Would activate managed Linux units: '
                                     + ', '.join(report['startup_order']) + '.')
        else:
            report['message'] = ('Would install and activate managed Linux units: '
                                 + ', '.join(report['startup_order']) + '.')
        return report

    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        fcntl.flock(home_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if record is None:
            unit_fd = _walk_unit_dir(stack, home_fd, create=True)
            require(_load_managed(stack, unit_fd) is None,
                    'managed unit record appeared before activation')
            md = make_directory(stack, unit_fd, MANAGED_DIRECTORY)
            manifest_record = {
                'version': 1,
                'plan_digest': ctx['plan_digest'],
                'units': {spec['name']: _manifest_entry(spec, payloads[spec['name']])
                          for spec in specs},
            }
            if release_revision is not None:
                manifest_record['release_revision'] = release_revision
            manifest = validate_manifest(manifest_record)
            _write_manifest(md, manifest)
            state = _write_state(md, manifest, {
                'version': 1, 'plan_digest': ctx['plan_digest'],
                'phase': 'ready', 'active': False, 'pending': [],
            })
            created = []
            try:
                for spec in specs:
                    name = spec['name']
                    require(file_at(unit_fd, name, UNIT_LIMIT, optional=True) is None,
                            f'unmanaged destination already exists: {name}')
                    write_new(unit_fd, name, payloads[name])
                    created.append(name)
                os.fsync(unit_fd)
            except BaseException:
                for name in created:
                    try:
                        item = file_at(unit_fd, name, UNIT_LIMIT, optional=True)
                        if item is not None and item[1] == payloads[name]:
                            os.unlink(name, dir_fd=unit_fd)
                    except (OSError, ValueError):
                        pass
                try:
                    for internal_name in (MANIFEST_NAME, STATE_NAME):
                        try:
                            os.unlink(internal_name, dir_fd=md)
                        except OSError:
                            pass
                    os.rmdir(MANAGED_DIRECTORY, dir_fd=unit_fd)
                except OSError:
                    pass
                raise
            state = _write_state(md, manifest, {**state, 'phase': 'applied'})
        else:
            unit_fd = _walk_unit_dir(stack, home_fd, create=False)
            loaded = _load_managed(stack, unit_fd)
            require(loaded is not None, 'managed unit record disappeared')
            md = loaded['fd']
            old_manifest = loaded['manifest']
            old_state = loaded['state']
            require(old_state['phase'] == 'applied' and not old_state['pending'],
                    'managed unit batch is not ready for activation')
            if same_plan:
                manifest = old_manifest
                state = old_state
            else:
                manifest_record = {
                    'version': 1,
                    'plan_digest': ctx['plan_digest'],
                    'units': {spec['name']: _manifest_entry(spec, payloads[spec['name']])
                              for spec in specs},
                }
                if release_revision is not None:
                    manifest_record['release_revision'] = release_revision
                target_manifest = validate_manifest(manifest_record)
                previous = _load_previous(md)
                if previous is None:
                    _write_previous(md, old_manifest, old_state['active'], target_manifest)
                else:
                    require(previous['manifest'] == old_manifest,
                            'retained previous managed generation differs from installed units')
                    active_was = previous['active']
                    require(active_was == old_state['active']
                            or (active_was and old_state['phase'] == 'upgrading'),
                            'retained previous managed generation state differs')
                    if 'next' not in previous:
                        _write_previous(md, old_manifest, active_was, target_manifest)
                old_specs = _ordered_specs(old_manifest)
                old_payloads = {
                    name: _decode_entry(name, entry, old_manifest['plan_digest'])
                    for name, entry in old_manifest['units'].items()
                }
                for spec in old_specs:
                    item = file_at(unit_fd, spec['name'], UNIT_LIMIT, optional=True)
                    require(item is not None and item[1] == old_payloads[spec['name']]
                            and stat.S_IMODE(item[0].st_mode) == 0o600,
                            f'managed unit file drifted before upgrade: {spec["name"]}')
                if old_state['active']:
                    state = _deactivate_units(
                        md, old_manifest, old_state, manager, old_specs)
                _write_state(md, old_manifest, {
                    **old_state, 'phase': 'upgrading', 'pending': []})
                for spec in specs:
                    _replace_unit_file(unit_fd, spec['name'], payloads[spec['name']])
                os.fsync(unit_fd)
                manifest = _write_manifest(md, target_manifest)
                state = _write_state(md, manifest, {
                    'version': 1, 'plan_digest': ctx['plan_digest'],
                    'phase': 'applied', 'active': False, 'pending': [],
                })
                _write_previous(md, old_manifest, old_state['active'])
        state = _activate_units(md, manifest, state, manager, specs)
    message = ('Managed Linux units upgraded; previous generation retained: '
               if record and not same_plan else 'Managed Linux units active: ')
    message += ', '.join(report['startup_order']) + '.'
    return _post_apply_report(plan, home, 'activate', manager, credential_check,
                              check_local, message, allow_upgrade=upgrade)


def _derive_status(report):
    managed = report.get('managed')
    if not managed:
        return 'absent'
    phase = managed.get('phase')
    units = report.get('units', [])
    if phase == 'rolled-back':
        return 'rolled-back'
    if phase in ('rollback', 'ready', 'upgrading') or managed.get('pending'):
        return 'interrupted'
    if phase == 'applied':
        if not managed.get('active'):
            return 'inactive'
        if units and all(unit.get('manager_state') == 'active' for unit in units):
            return 'active'
        return 'degraded'
    return 'unknown'


def _upgrade_base_phase(loaded):
    # A manifest replaced mid-upgrade is the new generation; its state.json is
    # rewritten as applied immediately after the manifest.  Otherwise the
    # retained previous generation's plan digest identifies the old phase.
    manifest = loaded['manifest']
    state = loaded['state']
    if state['phase'] != 'upgrading':
        return state['phase']
    previous = _load_previous(loaded['fd'])
    if previous is not None and previous['manifest']['plan_digest'] == manifest['plan_digest']:
        return 'applied'
    return 'upgrading'


def _restore_generation_files(md, unit_fd, old_manifest, old_payloads, new_manifest):
    own = {spec['name'] for spec in _ordered_specs(new_manifest)}
    for name, data in sorted(old_payloads.items()):
        if name in own:
            _replace_unit_file(unit_fd, name, data)
        else:
            require(file_at(unit_fd, name, UNIT_LIMIT, optional=True) is None,
                    f'unmanaged destination already exists: {name}')
            write_new(unit_fd, name, data)
    os.fsync(unit_fd)


def _previous_generation(md, unit_fd, record):
    previous = _load_previous(md)
    require(previous is not None, 'no previous managed generation retained')
    old_manifest = previous['manifest']
    old_state = {'phase': 'applied', 'active': previous['active'], 'pending': []}
    old_payloads = {
        name: _decode_entry(name, entry, old_manifest['plan_digest'])
        for name, entry in old_manifest['units'].items()
    }
    return previous, old_manifest, old_state, old_payloads


def _previous_record(manifest, active):
    return {'version': 1, 'manifest': manifest, 'active': active}


def restore_previous(plan, home, *, manager, apply=False, port_probe=None,
                     credential_check=None, check_local=True):
    require(manager is not None, 'a service manager is required')
    ctx = _analyze(plan, home, manager=manager, port_probe=port_probe,
                   credential_check=credential_check, check_local=check_local,
                   check_credentials=False, allow_upgrade=True)
    report = _base_report(ctx, 'restore')
    if report['blocked']:
        report['message'] = 'Restore refused; validation is blocked.'
        return report
    specs, record = ctx['specs'], ctx['record']
    if not specs or record is None:
        report['status'] = 'absent'
        report['applied'] = False
        report['message'] = 'No managed Linux units; no previous generation to restore.'
        return report
    if record['phase'] == 'rolled-back':
        return _block(report, 'batch_uninstalled',
                      'managed units were uninstalled; archive the managed backup before restoring')
    if record['phase'] == 'rollback':
        return _block(report, 'uninstall_interrupted',
                      'file removal interrupted; rerun uninstall --apply')
    if record['pending']:
        return _block(report, 'runtime_interrupted',
                      'runtime operation interrupted; preview recover, then run recover --apply')
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        unit_fd = _walk_unit_dir(stack, home_fd, create=False)
        require(unit_fd is not None, 'managed unit directory is missing')
        loaded = _load_managed(stack, unit_fd)
        require(loaded is not None, 'managed unit record disappeared')
        md, manifest, state = loaded['fd'], loaded['manifest'], loaded['state']
        previous_record = _load_previous(md)
        if previous_record is None:
            report['status'] = 'absent'
            report['applied'] = False
            report['message'] = 'No previous managed Linux generation retained.'
            return report
        old_manifest = previous_record['manifest']
        old_active = previous_record['active']
        if not apply:
            report['applied'] = False
            report['message'] = ('Would restore previous managed Linux generation'
                                 + (' and activate it'
                                    if old_active else ' (inactive)') + '.')
            return report
        fcntl.flock(home_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        loaded = _load_managed(stack, unit_fd)
        require(loaded is not None, 'managed unit record disappeared')
        md, manifest, state = loaded['fd'], loaded['manifest'], loaded['state']
        previous_record = _load_previous(md)
        require(previous_record is not None, 'previous managed generation disappeared')
        old_manifest = previous_record['manifest']
        old_active = previous_record['active']
        old_specs = _ordered_specs(old_manifest)
        old_payloads = {
            name: _decode_entry(name, entry, old_manifest['plan_digest'])
            for name, entry in old_manifest['units'].items()
        }
        new_specs = _ordered_specs(manifest)
        old_names = {spec['name'] for spec in old_specs}
        if state['phase'] == 'upgrading':
            next_manifest = previous_record.get('next')
            next_names = (set(next_manifest['units'])
                          if isinstance(next_manifest, dict) else set())
            checking = next_manifest or manifest
            checking_payloads = {
                name: _decode_entry(name, entry, checking['plan_digest'])
                for name, entry in checking['units'].items()
            }
            allowed = old_names | next_names
            manager_names = old_names | next_names
            for name in manager_names:
                if name not in allowed:
                    continue
            for spec in old_specs:
                name = spec['name']
                item = file_at(unit_fd, name, UNIT_LIMIT, optional=True)
                require(item is None or (
                    stat.S_IMODE(item[0].st_mode) == 0o600
                    and item[1] in (old_payloads[name],
                                    checking_payloads.get(name, old_payloads[name]))),
                    f'managed unit file drifted during upgrade: {name}')
            for name in next_names - old_names:
                item = file_at(unit_fd, name, UNIT_LIMIT, optional=True)
                require(item is None or (
                    stat.S_IMODE(item[0].st_mode) == 0o600
                    and item[1] == checking_payloads[name]),
                    f'unexpected unit file during restore: {name}')
            if not old_active or any(manager.state(name) not in ('inactive', 'unknown')
                                     for name in manager_names):
                for name in reversed([spec['name'] for spec in old_specs]):
                    _force_inactive(manager, name)
                for name in sorted(next_names - old_names):
                    current = manager.state(name)
                    if current != 'inactive':
                        _force_inactive(manager, name)
            _restore_generation_files(md, unit_fd, old_manifest, old_payloads, manifest)
            for name in sorted(next_names - old_names):
                live = file_at(unit_fd, name, UNIT_LIMIT, optional=True)
                if live is not None:
                    info, data = live
                    require(data == checking_payloads[name]
                            and stat.S_IMODE(info.st_mode) == 0o600,
                            f'unexpected unit file during restore: {name}')
                    os.unlink(name, dir_fd=unit_fd)
            os.fsync(unit_fd)
            _write_manifest(md, old_manifest)
            restored_state = _write_state(md, old_manifest, {
                'version': 1, 'plan_digest': old_manifest['plan_digest'],
                'phase': 'applied', 'active': False, 'pending': [],
            })
            if old_active:
                restored_state = _activate_units(
                    md, old_manifest, restored_state, manager, old_specs)
            _remove_previous(md)
            return _post_apply_report(
                plan, home, 'restore', manager, credential_check, check_local,
                'Restored previous managed Linux generation.', allow_upgrade=True,
            )
        new_payloads = {
            name: _decode_entry(name, entry, manifest['plan_digest'])
            for name, entry in manifest['units'].items()
        }
        for spec in new_specs:
            item = file_at(unit_fd, spec['name'], UNIT_LIMIT, optional=True)
            require(item is not None and item[1] == new_payloads[spec['name']]
                    and stat.S_IMODE(item[0].st_mode) == 0o600,
                    f'managed unit file drifted before restore: {spec["name"]}')
        for spec in old_specs:
            if spec['name'] in new_payloads:
                continue
            item = file_at(unit_fd, spec['name'], UNIT_LIMIT, optional=True)
            require(item is None, f'unmanaged destination already exists: {spec["name"]}')
        if state['active']:
            state = _deactivate_units(md, manifest, state, manager, new_specs)
        _restore_generation_files(md, unit_fd, old_manifest, old_payloads, manifest)
        _write_manifest(md, old_manifest)
        restored_state = {
            'version': 1, 'plan_digest': old_manifest['plan_digest'],
            'phase': 'applied', 'active': False, 'pending': [],
        }
        restored_state = _write_state(md, old_manifest, restored_state)
        if old_active:
            restored_state = _activate_units(
                md, old_manifest, restored_state, manager, old_specs)
        _remove_previous(md)
    return _post_apply_report(
        plan, home, 'restore', manager, credential_check, check_local,
        'Restored previous managed Linux generation.', allow_upgrade=True,
    )


def rollback(plan, home, *, manager, apply=False, port_probe=None,
             credential_check=None, check_local=True):
    require(manager is not None, 'a service manager is required')
    ctx = _analyze(plan, home, manager=manager, port_probe=port_probe,
                   credential_check=credential_check, check_local=check_local,
                   check_credentials=False, allow_upgrade=True)
    report = _base_report(ctx, 'rollback')
    if report['blocked']:
        report['message'] = 'Rollback refused; validation is blocked.'
        return report
    specs, record = ctx['specs'], ctx['record']
    if not specs or record is None:
        report['status'] = 'absent'
        report['applied'] = False
        report['message'] = 'No managed Linux units; no unit files will be changed.'
        return report
    if record['phase'] == 'rolled-back':
        report['status'] = 'rolled-back'
        report['applied'] = False
        report['message'] = 'Managed Linux units already uninstalled (unit files removed; backup retained).'
        return report
    if record['phase'] == 'rollback':
        return _block(report, 'uninstall_interrupted',
                      'file removal interrupted; rerun uninstall --apply')
    if record['pending']:
        return _block(report, 'runtime_interrupted',
                      'runtime operation interrupted; preview recover, then run recover --apply')
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        unit_fd = _walk_unit_dir(stack, home_fd, create=False)
        if unit_fd is None:
            return _block(report, 'managed_state_drift', 'managed unit directory is missing')
        loaded = _load_managed(stack, unit_fd)
        if loaded is None:
            return _block(report, 'managed_state_drift', 'managed unit record is missing')
        previous = _load_previous(loaded['fd'])
    if previous is not None:
        if not apply:
            report['applied'] = False
            report['message'] = ('Would restore previous managed Linux generation'
                                 + (' and activate it'
                                    if previous['active'] else ' (inactive)') + '.')
            return report
        return restore_previous(
            plan, home, manager=manager, apply=True, port_probe=port_probe,
            credential_check=credential_check, check_local=check_local)
    if not apply:
        report['applied'] = False
        if record['active'] or any(unit['manager_state'] in ('active', 'failed')
                                   for unit in report['units']):
            report['message'] = ('Would stop and disable managed Linux units (unit files retained): '
                                 + ', '.join(report['startup_order']) + '.')
        else:
            report['message'] = ('No registration changes for managed Linux units; '
                                 'unit files retained.')
        return report
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        fcntl.flock(home_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        unit_fd = _walk_unit_dir(stack, home_fd, create=False)
        require(unit_fd is not None, 'managed unit directory is missing')
        loaded = _load_managed(stack, unit_fd)
        require(loaded is not None, 'managed unit record disappeared')
        md, manifest, state = loaded['fd'], loaded['manifest'], loaded['state']
        require(state['phase'] == 'applied' and not state['pending'],
                'managed unit batch is not ready for rollback')
        _deactivate_units(md, manifest, state, manager, specs)
    return _post_apply_report(
        plan, home, 'rollback', manager, credential_check, check_local,
        'Managed Linux units inactive; unit files retained.',
    )


def uninstall(plan, home, *, manager, apply=False, port_probe=None,
              credential_check=None, check_local=True):
    require(manager is not None, 'a service manager is required')
    ctx = _analyze(plan, home, manager=manager, port_probe=port_probe,
                   credential_check=credential_check, check_local=check_local,
                   check_credentials=False, allow_uninstall_resume=True)
    report = _base_report(ctx, 'uninstall')
    if report['blocked']:
        report['message'] = 'Uninstall refused; validation is blocked.'
        return report
    specs, record = ctx['specs'], ctx['record']
    if not specs:
        report['status'] = 'empty'
        report['applied'] = False
        report['message'] = 'Plan has no managed local service units; no changes.'
        return report
    if record is None:
        report['status'] = 'absent'
        report['applied'] = False
        report['message'] = 'No managed Linux units; no unit files will be changed.'
        return report
    if record['phase'] == 'rolled-back':
        report['status'] = 'rolled-back'
        report['applied'] = False
        report['message'] = 'Managed Linux units already uninstalled (unit files removed; backup retained).'
        return report
    if record['pending']:
        return _block(report, 'runtime_interrupted',
                      'runtime operation interrupted; preview recover, then run recover --apply')
    if not apply:
        report['applied'] = False
        if record['phase'] == 'rollback':
            report['message'] = ('File removal interrupted; would finish removing verified owned '
                                 'Linux unit files and retain the managed backup.')
        else:
            report['message'] = ('Would stop and disable managed Linux units, then remove verified '
                                 'owned unit files and retain the managed backup: '
                                 + ', '.join(report['startup_order']) + '.')
        return report
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        fcntl.flock(home_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        unit_fd = _walk_unit_dir(stack, home_fd, create=False)
        require(unit_fd is not None, 'managed unit directory is missing')
        loaded = _load_managed(stack, unit_fd)
        require(loaded is not None, 'managed unit record disappeared')
        md, manifest, state = loaded['fd'], loaded['manifest'], loaded['state']
        if state['phase'] == 'rolled-back':
            report['status'] = 'rolled-back'
            report['applied'] = True
            report['message'] = ('Managed Linux units already uninstalled '
                                 '(unit files removed; backup retained).')
            return report
        if state['phase'] == 'applied':
            state = _deactivate_units(md, manifest, state, manager, specs)
            state = _write_state(md, manifest, {
                **state, 'phase': 'rollback', 'active': False, 'pending': [],
            })
        require(state['phase'] == 'rollback' and not state['active'] and not state['pending'],
                'file removal interrupted; rerun uninstall --apply')
        for spec in specs:
            name = spec['name']
            entry = manifest['units'].get(name)
            require(entry is not None, f'managed unit record missing {name}')
            expected = _decode_entry(name, entry, manifest['plan_digest'])
            live = file_at(unit_fd, name, UNIT_LIMIT, optional=True)
            if live is not None:
                info, data = live
                require(data == expected and info.st_nlink == 1
                        and stat.S_IMODE(info.st_mode) == 0o600,
                        f'unmanaged or drifted file during uninstall: {name}')
                os.unlink(name, dir_fd=unit_fd)
        os.fsync(unit_fd)
        for spec in specs:
            name = spec['name']
            require(file_at(unit_fd, name, UNIT_LIMIT, optional=True) is None,
                    f'file appeared during uninstall: {name}')
        _write_state(md, manifest, {
            **state, 'phase': 'rolled-back', 'active': False, 'pending': [],
        })
    return _post_apply_report(
        plan, home, 'uninstall', manager, credential_check, check_local,
        'Uninstalled managed Linux units; backup retained.',
    )


def recover(plan, home, *, manager, apply=False, port_probe=None,
            credential_check=None, check_local=True, allow_upgrade=False):
    require(manager is not None, 'a service manager is required')
    ctx = _analyze(plan, home, manager=manager, port_probe=port_probe,
                   credential_check=credential_check, check_local=check_local,
                   check_credentials=False, allow_upgrade=allow_upgrade)
    report = _base_report(ctx, 'recover')
    if report['blocked']:
        report['message'] = 'Recovery refused; validation is blocked.'
        return report
    specs, record = ctx['specs'], ctx['record']
    if record is None:
        report['status'] = 'absent'
        report['applied'] = False
        report['message'] = 'No managed Linux units; nothing to recover.'
        return report

    if record['phase'] == 'rollback':
        return _block(report, 'uninstall_interrupted',
                      'file removal interrupted; rerun uninstall --apply')
    if record['phase'] == 'rolled-back':
        report['status'] = 'rolled-back'
        report['applied'] = False
        report['message'] = 'Managed Linux units already uninstalled; no runtime operation to recover.'
        return report
    if record['phase'] == 'ready':
        return _block(report, 'managed_state_drift',
                      'managed unit provisioning was interrupted; inspect or uninstall')
    if record['phase'] == 'upgrading':
        with ExitStack() as stack:
            unit_fd = _walk_unit_dir(stack, absolute_directory(stack, home), create=False)
            loaded = _load_managed(stack, unit_fd)
            base_phase = _upgrade_base_phase(loaded)
        if not apply:
            report['applied'] = False
            report['message'] = 'Would restore the previous managed Linux generation.'
            return report
        if base_phase == 'rolled-back':
            return _block(report, 'uninstall_interrupted',
                          'file removal interrupted; rerun uninstall --apply')
        return restore_previous(
            plan, home, manager=manager, apply=True, port_probe=port_probe,
            credential_check=credential_check, check_local=check_local)
    pending = record['pending']
    if not pending:
        report['applied'] = False
        report['status'] = _derive_status(report)
        report['message'] = 'No interrupted runtime operation.'
        return report
    if not apply:
        report['applied'] = False
        report['message'] = ('Would restore managed Linux units to '
                             f'{"active" if record["active"] else "inactive"}: '
                             + ', '.join(pending) + '.')
        return report
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        fcntl.flock(home_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        unit_fd = _walk_unit_dir(stack, home_fd, create=False)
        require(unit_fd is not None, 'managed unit directory is missing')
        loaded = _load_managed(stack, unit_fd)
        require(loaded is not None, 'managed unit record disappeared')
        md, manifest, state = loaded['fd'], loaded['manifest'], loaded['state']
        require(state['phase'] == 'applied' and state['pending'],
                'no interrupted runtime operation to recover')
        _restore_registrations(md, manifest, state, manager, specs,
                               state['active'], list(state['pending']))
    return _post_apply_report(
        plan, home, 'recover', manager, credential_check, check_local,
        'Restored managed Linux unit registrations to their state before the interrupted operation.',
        allow_upgrade=allow_upgrade,
    )


def restart(plan, home, *, manager, apply=False, port_probe=None,
            credential_check=None, check_local=True):
    require(manager is not None, 'a service manager is required')
    ctx = _analyze(plan, home, manager=manager, port_probe=port_probe,
                   credential_check=credential_check, check_local=check_local)
    report = _base_report(ctx, 'restart')
    if report['blocked']:
        report['message'] = 'Restart refused; validation is blocked.'
        return report
    specs, record = ctx['specs'], ctx['record']
    if not specs or record is None:
        report['status'] = 'absent'
        report['message'] = 'No managed Linux units to restart.'
        return report
    if record['phase'] == 'rolled-back':
        return _block(report, 'batch_uninstalled',
                      'managed units were uninstalled; archive the managed backup before provisioning again')
    if record['phase'] == 'rollback':
        return _block(report, 'uninstall_interrupted',
                      'file removal interrupted; rerun uninstall --apply')
    if record['pending']:
        return _block(report, 'runtime_interrupted',
                      'runtime operation interrupted; preview recover, then run recover --apply')
    if not record['active']:
        report['status'] = 'inactive'
        report['message'] = 'Managed Linux units are inactive; activate them before restarting.'
        return report
    if not apply:
        report['applied'] = False
        report['message'] = ('Would restart managed Linux units in order: '
                             + ', '.join(report['startup_order']) + '.')
        return report
    with ExitStack() as stack:
        home_fd = absolute_directory(stack, home)
        fcntl.flock(home_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        unit_fd = _walk_unit_dir(stack, home_fd, create=False)
        require(unit_fd is not None, 'managed unit directory is missing')
        loaded = _load_managed(stack, unit_fd)
        require(loaded is not None, 'managed unit record disappeared')
        md, manifest, state = loaded['fd'], loaded['manifest'], loaded['state']
        require(state['phase'] == 'applied' and state['active'] and not state['pending'],
                'managed unit batch is not active')
        _restart_units(md, manifest, state, manager, specs)
    return _post_apply_report(
        plan, home, 'restart', manager, credential_check, check_local,
        'Restarted managed Linux units: ' + ', '.join(report['startup_order']) + '.',
    )


def status(plan, home, *, manager=None, credential_check=None, check_local=True,
           allow_upgrade=False):
    ctx = _analyze(plan, home, manager=manager, credential_check=credential_check,
                   check_local=check_local, check_ports=False, check_credentials=False,
                   allow_uninstall_resume=True, allow_upgrade=allow_upgrade)
    report = _base_report(ctx, 'status')
    unrelated = []
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, home)
            unit_fd = _walk_unit_dir(stack, home_fd, create=False)
            if unit_fd is not None:
                own = {spec['name'] for spec in ctx['specs']} | {MANAGED_DIRECTORY}
                unrelated = sorted(name for name in os.listdir(unit_fd) if name not in own)
    except (OSError, ValueError, RecursionError):
        unrelated = []
    report['unrelated_units'] = unrelated
    report['active'] = bool(
        report['managed'] and report['managed']['active']
        and report['units']
        and all(unit['manager_state'] == 'active' for unit in report['units'])
    )
    report['healthy'] = report['active'] and not report['blocked']
    report['credentials_missing'] = [row['reference'] for row in report['credentials']
                                     if not row['available']]
    if report['blocked']:
        report['status'] = ('drift' if set(report['conflict_codes']) & DRIFT_CODES
                            else 'blocked')
    else:
        report['status'] = _derive_status(report)
    report['message'] = f'Managed Linux unit status: {report["status"]}.'
    return report


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        'action',
        choices=('inventory', 'stage', 'activate', 'status', 'rollback',
                 'recover', 'restart', 'uninstall'),
    )
    parser.add_argument('--plan', '--input', dest='plan', required=True,
                        help='Placement plan JSON path, or - for stdin')
    parser.add_argument('--home', type=Path, default=Path.home())
    parser.add_argument('--stage', type=Path, help='Fresh verified stage for activate')
    parser.add_argument('--destination', type=Path,
                        help='Fresh destination directory for stage')
    parser.add_argument('--gateway', type=Path,
                        help='Gateway checkout used to render staged units')
    parser.add_argument('--apply', action='store_true', help='Confirm the selected changes')
    return parser


def main(argv=None, *, manager=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.action == 'stage':
        if args.destination is None:
            parser.error('stage requires --destination')
        if args.stage is not None:
            parser.error('--stage is only valid for activate')
    elif args.destination is not None:
        parser.error('--destination is only valid for stage')
    if args.stage is not None and args.action != 'activate':
        parser.error('--stage is only valid for activate')
    if args.gateway is not None and args.action != 'stage':
        parser.error('--gateway is only valid for stage')
    if args.apply and args.action in ('inventory', 'stage', 'status'):
        parser.error('--apply is only valid for activate, rollback, recover, restart or uninstall')
    from install_plan import PlanError, load_plan
    try:
        plan = load_plan(args.plan)
    except (PlanError, OSError, ValueError):
        parser.error('--plan must be a safe readable JSON plan object')
    if manager is None and args.action not in ('inventory', 'stage'):
        if (sys.platform != 'linux' or os.getuid() != os.geteuid()
                or os.getuid() == 0):
            print('Cannot manage Linux services: requires Linux and an unprivileged '
                  'account with a systemd user manager', file=sys.stderr)
            return 1
        manager = Systemctl()
    try:
        if args.action == 'inventory':
            result = inventory(plan, args.home, manager=manager)
        elif args.action == 'stage':
            result = stage(plan, args.home, args.destination, manager=manager,
                           gateway=args.gateway)
        elif args.action == 'activate':
            result = activate(plan, args.home, args.stage, manager=manager,
                              apply=args.apply)
        elif args.action == 'status':
            result = status(plan, args.home, manager=manager)
        elif args.action == 'rollback':
            result = rollback(plan, args.home, manager=manager, apply=args.apply)
        elif args.action == 'recover':
            result = recover(plan, args.home, manager=manager, apply=args.apply)
        elif args.action == 'restart':
            result = restart(plan, args.home, manager=manager, apply=args.apply)
        else:
            result = uninstall(plan, args.home, manager=manager, apply=args.apply)
    except (OSError, ValueError, RecursionError) as exc:
        print(f'Cannot manage Linux services: {exc}', file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    return 1 if result.get('blocked') else 0


if __name__ == '__main__':
    sys.exit(main())
