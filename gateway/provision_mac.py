#!/usr/bin/env python3
"""Preview, apply, verify, or roll back a fresh unattended macOS installation.

The installer composes the existing ownership-aware setup, migration, service
activation and health checks. It never prints provider credentials, owner
profile contents or personal paths, and it does not copy unrelated home data.
"""

import argparse
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

# Running the CLI must not create bytecode caches in a checkout.
if __name__ == '__main__':
    sys.dont_write_bytecode = True

import check_install
import installer_ssh
try:
    import gsd_install
except ImportError:  # Optional integration; normal setup remains usable without it.
    gsd_install = None
from install_inventory import inspect, open_home
from managed_jobs import (absolute_directory, directory, file_at, make_directory,
                          private_file, read_json, require)
import migrate_profile
from preview_install import preview
import provider_profiles
import service_lifecycle
import setup_mac
import setup_preflight
import setup_service

GATEWAY_REL = '.config/rex/gateway'
STAGE_REL = '.config/rex/gateway-install-stage'
PRIVATE_REL = '.config/rex/gateway-private'
RECORD_REL = '.config/rex/.opencode-stack-provision.json'
RECORD_NAME = '.opencode-stack-provision.json'
SOURCE_MANIFEST = '.opencode-stack-source-ownership.json'
COPY_STAGING = '.gateway-provision-staging'
RECORD_LIMIT = 64_000
MANIFEST_LIMIT = 4_000_000
FILE_LIMIT = 10_000_000
CLIENT_OVERRIDES = setup_mac.CLIENT_OVERRIDES
EXCLUDED_NAMES = {'runtime', '__pycache__', '.DS_Store', '.git'}
CLIENT_REL = '.config/opencode/opencode.json'
MIGRATION_REL = '.config/opencode/.opencode-stack-migration.json'
LIFECYCLE_REL = 'Library/LaunchAgents/.opencode-stack-service-lifecycle.json'
MANAGED_BACKUP_REL = 'Library/LaunchAgents/.opencode-stack-managed-jobs'
HEALTH_WAIT_LIMIT = 120.0
HEALTH_INTERVAL = 0.5
HEALTH_MAX_INTERVAL = 8.0
DCP_NAME = '@tarquinen/opencode-dcp'
DCP_REL = 'runtime/dcp/node_modules/@tarquinen/opencode-dcp'
GSD_CORE_REL = '.config/rex/gsd-core'
GSD_CORE_SCRIPT = 'gsd_install.py'


class ProvisionError(ValueError):
    """A diagnostic safe to print without secrets, personal data or paths."""


class FakeLaunchctlError(ProvisionError):
    pass


def _digest(data):
    return sha256(data).hexdigest()


def _require(condition, message):
    if not condition:
        raise ProvisionError(message)


def _safe_env(env):
    return dict(os.environ if env is None else env)


def _child_env(home, env):
    child = _safe_env(env)
    child['HOME'] = str(home)
    return child


def _run_tool(gateway, script, args, home, env, label, timeout=120):
    script_path = Path(gateway) / script
    try:
        result = subprocess.run(
            [sys.executable, '-B', str(script_path), *map(str, args)],
            cwd=str(gateway), env=_child_env(home, env),
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ProvisionError(f'{label} could not run. Check the installed gateway and host.') from None
    if result.returncode != 0:
        raise ProvisionError(
            f'{label} failed (exit {result.returncode}). '
            'Review local ownership, conflicts and credentials before retrying.'
        )
    return result


def _update_journal_runtime(source, deployment, runtimes_path, manager_factories=None,
                            ssh_binding=None):
    """Validate explicit journal inputs and local host identities before running."""
    try:
        import update_journal
    except ImportError:
        raise ProvisionError('The update journal tool is unavailable in the gateway source.') from None
    try:
        plan = update_journal.read_plan(deployment)
        if ssh_binding is not None:
            _require(manager_factories is None, 'SSH binding cannot be combined with manager factories.')
            host, config, runner = installer_ssh.bind(ssh_binding, plan, update_journal)
            manager_factories = {host: lambda unused: installer_ssh.RemoteManagerBinding(runner)}
        if manager_factories is None:
            hosts = update_journal.load_installer_runtimes(runtimes_path, plan, None)
        else:
            _require(isinstance(manager_factories, dict),
                     'manager factory bindings must be an explicit host mapping')
            bindings = {}
            for host_name, factory in manager_factories.items():
                bindings[host_name] = (
                    update_journal.bind_manager_factory(plan, host_name, factory)
                    if callable(factory) else factory
                )
            hosts = update_journal.load_installer_runtimes(runtimes_path, plan, bindings)
        if ssh_binding is not None:
            installer_ssh.attach(hosts, host, config, runner)
            checked = update_journal._validate_runtimes(plan, hosts, require_stage=True)
            _require(checked[host].get('remote_lifecycle') is hosts[host]['remote_lifecycle'],
                     'Update journal does not support host-bound remote lifecycle operations.')
    except update_journal.UpdateJournalError as exc:
        raise ProvisionError(str(exc)) from None
    except installer_ssh.BindingError as exc:
        raise ProvisionError(str(exc)) from None
    except (OSError, ValueError, TypeError, RecursionError):
        raise ProvisionError('Cannot validate update journal deployment and runtime identities.') from None
    script = Path(source) / 'update_journal.py'
    _require(script.is_file() and not script.is_symlink(),
             'Gateway source is missing update_journal.py.')
    return update_journal, script, plan, hosts


def _is_full_git_revision(value):
    return (isinstance(value, str) and len(value) == 40
            and all(char in '0123456789abcdef' for char in value))


def _git_revision(source):
    try:
        result = subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=str(source), env=_safe_env(None),
            capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ProvisionError('Cannot verify the current gateway Git revision.') from None
    revision = result.stdout.strip() if isinstance(result.stdout, str) else ''
    if result.returncode != 0 or not _is_full_git_revision(revision):
        raise ProvisionError('Cannot verify the current gateway Git revision.')
    return revision


def _bind_release_verification(hosts, rollback):
    """Bind the existing health checks to explicit, local installer inputs."""
    for runtime in hosts.values():
        spec = runtime.pop('verification', None)
        if spec is None:
            continue
        _require(isinstance(spec, dict) and set(spec) == {
            'discovery_url', 'discovery_token_file', 'client_binaries',
        }, 'Invalid release verification settings.')
        url = rollback._pinned_loopback_discovery_url(spec['discovery_url'])
        _require(url is not None, 'Release discovery requires a loopback URL.')
        endpoint = urlsplit(url)
        _require(endpoint.hostname in ('127.0.0.1', '::1')
                 and endpoint.port is not None and endpoint.path == '/v1/models'
                 and not endpoint.query, 'Release discovery requires an explicit loopback model endpoint.')

        binaries = spec['client_binaries']
        _require(isinstance(binaries, dict) and set(binaries) == {'terminal', 'desktop'},
                 'Release verification requires terminal and Desktop paths.')
        resolved = {role: rollback._explicit_client_binary({'client_binaries': binaries}, role)
                    for role in binaries}
        _require(all(resolved.values()), 'Release verification requires trusted executable paths.')

        reference = spec['discovery_token_file']
        _require(isinstance(reference, str), 'Release discovery requires a private credential file.')
        key_path = Path(reference)
        _require(key_path.is_absolute() and '..' not in key_path.parts,
                 'Release discovery requires an absolute credential file path.')
        with ExitStack() as stack:
            parent = absolute_directory(stack, key_path.parent)
            token = private_file(parent, key_path.name, 2048).decode('ascii').strip()
        _require(re.fullmatch(r'[!-~]+', token) is not None, 'Invalid scoped discovery credential.')

        runtime.update(discovery_url=url, discovery_token=token, client_binaries=resolved)


def release_update_command(source, deployment, runtimes_path, action, apply=False,
                           revision=None, manager_factories=None, health=None, ssh_binding=None,
                           local_linux_host=None, local_linux_factory=None):
    """Run a release plan only with validated host bindings."""
    import update_journal
    import upgrade_rollback
    deployment, runtimes_path = Path(deployment), Path(runtimes_path)
    _require(all(p.is_absolute() and ".." not in p.parts for p in (deployment, runtimes_path)),
             "Release paths must be absolute without parent traversal.")
    _require(action in ("preview", "update", "resume", "rollback"), "Unknown release action.")
    _require(action != "preview" or not apply, "Preview cannot apply changes.")
    try:
        plan = upgrade_rollback.read_plan(deployment)
        journal_plan = plan["journal_plan"]
        bindings = {}
        _require(not (ssh_binding is not None and local_linux_host is not None),
                 "Local Linux and SSH bindings cannot be combined.")
        if ssh_binding is not None:
            _require(manager_factories is None, "SSH binding cannot be combined with manager factories.")
            host_name, ssh_config, ssh_runner = installer_ssh.bind(
                ssh_binding, journal_plan, update_journal)
            manager_factories = {host_name: lambda unused: installer_ssh.RemoteManagerBinding(ssh_runner)}
        if local_linux_host is not None:
            _require(sys.platform.startswith("linux"), "Local Linux manager requires Linux.")
            _require(local_linux_host in journal_plan["hosts"], "Local Linux host is not in the plan.")
            spec = update_journal._load_cli_json(runtimes_path, update_journal.JOURNAL_LIMIT,
                                                  "runtime configuration", trusted=True)
            _require(isinstance(spec, dict) and set(spec) == set(journal_plan["hosts"]),
                     "Runtime host identities differ from the plan.")
            runtime = spec.get(local_linux_host)
            host = journal_plan["hosts"][local_linux_host]
            _require(isinstance(runtime, dict) and runtime.get("kind") == "linux_services"
                     and runtime.get("check_local", True) is True
                     and runtime.get("home") == str(Path.home())
                     and host.get("domain") == f"linux/{os.getuid()}",
                     "Local Linux manager destination is not bound to this user.")
            _require(not manager_factories, "Conflicting Linux manager bindings.")
            factory = local_linux_factory or update_journal._systemd_manager
            bindings[local_linux_host] = update_journal.bind_manager_factory(
                journal_plan, local_linux_host, factory)

        for name, factory in (manager_factories or {}).items():
            bindings[name] = (update_journal.bind_manager_factory(journal_plan, name, factory)
                              if callable(factory) else factory)
        hosts = update_journal.load_installer_runtimes(runtimes_path, journal_plan, bindings)
        if ssh_binding is not None:
            installer_ssh.attach(hosts, host_name, ssh_config, ssh_runner, allow_system_service=True)
            checked = update_journal._validate_runtimes(journal_plan, hosts, require_stage=True)
            _require(checked[host_name].get("remote_lifecycle") is hosts[host_name]["remote_lifecycle"],
                     "Release plan requires the host-bound remote lifecycle.")
        if action == "update":
            _require(_is_full_git_revision(revision), "Update revision must be a full Git SHA.")
            for host in journal_plan["hosts"].values():
                for component in host["components"].values():
                    _require(component["desired"] == revision, "Release revision mismatch.")
            _require(_git_revision(source) == revision, "Gateway checkout revision mismatch.")
        else:
            _require(revision is None, "Revision is only valid for update activation.")
        if apply and health is None:
            _bind_release_verification(hosts, upgrade_rollback)
        return upgrade_rollback.installer_update(
            deployment, hosts, action=action, apply=apply, health=health)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ProvisionError("Cannot validate or execute the release plan; nothing was bypassed.") from exc


def update_journal_command(source, deployment, runtimes_path, action, apply=False,
                           manager_factories=None, revision=None, ssh_binding=None):
    """Run only the fixed local update_journal preview, resume or update route."""
    _require(action in ('preview', 'resume', 'update'),
             'unknown update journal installer action')
    if action == 'update':
        _require(_is_full_git_revision(revision),
                 'Update revision must be a full 40-character lowercase Git SHA.')
    else:
        _require(revision is None, 'Update revision is only valid for update activation.')
    _require(action in ('resume', 'update') or not apply, 'preview cannot apply changes')
    source = Path(source)
    deployment = Path(deployment)
    runtimes_path = Path(runtimes_path)
    _require(deployment.is_absolute() and '..' not in deployment.parts,
             'Update deployment must be an absolute path without parent traversal.')
    _require(runtimes_path.is_absolute() and '..' not in runtimes_path.parts,
             'Update runtimes must be an absolute path without parent traversal.')
    update_journal, script, plan, hosts = _update_journal_runtime(
        source, deployment, runtimes_path, manager_factories, ssh_binding)
    if action == 'update':
        plan_hosts = plan.get('hosts')
        _require(isinstance(plan_hosts, dict) and hosts
                 and set(hosts) <= set(plan_hosts),
                 'Update deployment plan is missing selected host entries.')
        for host_name in sorted(hosts):
            host_plan = plan_hosts[host_name]
            components = host_plan.get('components') if isinstance(host_plan, dict) else None
            _require(isinstance(components, dict),
                     'Update deployment plan is missing selected host components.')
            for component in components.values():
                _require(isinstance(component, dict)
                         and component.get('desired') == revision,
                         'Every selected plan component must target the supplied update revision.')
        _require(_git_revision(source) == revision,
                 'Gateway checkout revision does not match the supplied update revision.')
        try:
            report = update_journal.manage(
                deployment, hosts, action='update', apply=apply)
        except update_journal.UpdateJournalError as exc:
            raise ProvisionError(str(exc)) from None
        except (OSError, ValueError, TypeError, RecursionError):
            raise ProvisionError(
                'The update journal refused or failed this action; nothing was bypassed.'
            ) from None
        if not apply:
            status = report.get('status') if isinstance(report, dict) else None
            _require(status in ('preview', 'noop'),
                     'Update preview must not apply changes.')
        return report
    if any(runtime.get('kind') == 'linux_services' for runtime in hosts.values()):
        try:
            if action == 'preview':
                return update_journal.preview(deployment, hosts)
            return update_journal.resume(deployment, hosts, apply=apply)
        except update_journal.UpdateJournalError as exc:
            raise ProvisionError(str(exc)) from None
        except (OSError, ValueError, TypeError, RecursionError):
            raise ProvisionError(
                'The update journal refused or failed this action; nothing was bypassed.'
            ) from None
    argv = [sys.executable, '-B', str(script), action,
            '--deployment', str(deployment), '--runtimes', str(runtimes_path)]
    if action == 'resume' and apply:
        argv.append('--apply')
    try:
        result = subprocess.run(
            argv, cwd=str(source), env=_safe_env(None), capture_output=True,
            text=True, timeout=3600, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ProvisionError(
            'The update journal could not run. Check the installed gateway and host.'
        ) from None
    if result.returncode != 0:
        message = None
        try:
            error = json.loads(result.stderr)
            if isinstance(error, dict) and isinstance(error.get('message'), str):
                message = error['message']
        except (TypeError, ValueError, RecursionError):
            pass
        raise ProvisionError(
            message or 'The update journal refused or failed this action; nothing was bypassed.'
        )
    try:
        report = json.loads(result.stdout)
    except (TypeError, ValueError, RecursionError):
        raise ProvisionError('The update journal returned an invalid response.') from None
    _require(isinstance(report, dict), 'The update journal returned an invalid response.')
    return {
        'mode': action,
        'apply': bool(action == 'resume' and apply),
        'deployment': plan['deployment'],
        'hosts': sorted(plan['hosts']),
        'journal': report,
    }


def _gsd_core_target(home):
    return Path(home) / GSD_CORE_REL


def _has_gsd_core_source(entries):
    return any(kind == 'file' and rel == GSD_CORE_SCRIPT
               for kind, rel, _, _ in entries)


def _require_gsd_module():
    if gsd_install is None:
        raise ProvisionError('GSD Core installer is not available in the gateway source.')
    return gsd_install


def _gsd_core_plan(report):
    return {
        key: report.get(key)
        for key in ('package', 'version', 'expected_version', 'status', 'ok',
                    'changed', 'repair_needed', 'repairable', 'message')
    }


def _gsd_core_check(home):
    module = _require_gsd_module()
    try:
        return module.check(
            _gsd_core_target(home),
            version=module.VERSION,
            integrity=module.INTEGRITY,
        )
    except (module.GsdInstallError, OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot verify the managed GSD Core payload safely.') from None


def _install_gsd_core(home):
    module = _require_gsd_module()
    _ensure_private_directory(home, ('.config', 'rex'))
    try:
        return module.install(
            _gsd_core_target(home),
            version=module.VERSION,
            integrity=module.INTEGRITY,
        )
    except (module.GsdInstallError, OSError, ValueError, RecursionError):
        raise ProvisionError(
            'Cannot install the pinned GSD Core payload. Review local ownership and retry.'
        ) from None


def _uninstall_gsd_core(home):
    module = _require_gsd_module()
    try:
        return module.uninstall(_gsd_core_target(home))
    except (module.GsdInstallError, OSError, ValueError, RecursionError):
        raise ProvisionError(
            'Cannot uninstall the managed GSD Core payload; inspect local ownership and retry.'
        ) from None


def _gsd_core_rollback_action(home):
    module = _require_gsd_module()
    try:
        status = module.check(
            _gsd_core_target(home),
            version=module.VERSION,
            integrity=module.INTEGRITY,
        )['status']
    except (module.GsdInstallError, OSError, ValueError, RecursionError):
        return 'inspect'
    if status == 'absent':
        return 'none'
    if status in ('current', 'incompatible', 'missing'):
        return 'uninstall'
    return 'inspect'


def inspect_profile(profile, env):
    """Validate the private input without returning or printing its contents."""
    try:
        profile = Path(profile).absolute()
        if '..' in profile.parts:
            raise ValueError
        raw, provider_credentials = setup_service._profile_input(profile)
        data = read_json(raw)
        synthetic = {name: 'validation-value' for name in provider_credentials}
        _, opencode = provider_profiles.generate(
            data['profiles'], data['routes'], data.get('helpers'), environ=synthetic,
            allow_paid=False, recovery=True, routing=data.get('routing'),
            connectors=data.get('connectors'),
            subscription_only=data.get('subscription_only', False),
            effort_routing=data.get('effort_routing', False),
            lead_policy=data.get('lead_policy'),
        )
        providers = opencode.get('providers') if isinstance(opencode, dict) else None
        required = ['OPENCODE_GATEWAY_KEY', *provider_credentials]
        if isinstance(providers, dict) and 'local-orchestrator' in providers:
            required.append('OPENCODE_ORCHESTRATOR_KEY')
        routing = 'fixed' if data.get('routing') is None else 'dynamic'
    except setup_service.ServiceError:
        raise ProvisionError('Cannot validate the private provider profile.') from None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ProvisionError('Cannot validate the private provider profile.') from None
    credentials = sorted(set(required))
    missing = sorted(name for name in credentials
                     if not isinstance(env.get(name), str)
                     or not env[name].strip()
                     or provider_profiles.PLACEHOLDER.search(env[name]))
    return {
        'profile': profile,
        'digest': _digest(raw),
        'credentials': credentials,
        'missing_credentials': missing,
        'routing': routing,
    }


def _read_record(home):
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, Path(home))
            parent = home_fd
            for name in ('.config', 'rex'):
                parent = directory(stack, parent, name, optional=True)
                if parent is None:
                    return None
            info, data = file_at(parent, RECORD_NAME, RECORD_LIMIT)
            require(info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
                    'unsafe provision record')
            record = read_json(data)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, RecursionError):
        raise ProvisionError('Cannot verify the provisioning ownership record.') from None
    if (type(record) is not dict or set(record) != {'version', 'profile_sha256'}
            or type(record['version']) is not int or record['version'] != 1
            or not isinstance(record['profile_sha256'], str)
            or not re.fullmatch(r'[0-9a-f]{64}', record['profile_sha256'])):
        raise ProvisionError('Cannot verify the provisioning ownership record.')
    return record


def _ensure_private_directory(home, relative_parts):
    """Create missing private parents without following symlinks."""
    try:
        with ExitStack() as stack:
            parent = absolute_directory(stack, Path(home))
            for index, name in enumerate(relative_parts):
                try:
                    child = directory(stack, parent, name)
                except FileNotFoundError:
                    child = make_directory(stack, parent, name)
                    os.fchmod(child, 0o700)
                parent = child
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot prepare a private installation directory.') from None


def _write_record(home, record):
    _ensure_private_directory(home, ('.config', 'rex'))
    payload = (json.dumps(record, indent=2, sort_keys=True) + '\n').encode('ascii')
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, Path(home))
            parent = directory(stack, home_fd, '.config')
            parent = directory(stack, parent, 'rex')
            try:
                existing = private_file(parent, RECORD_NAME, RECORD_LIMIT)
                if existing == payload:
                    return
                raise ProvisionError('Provisioning ownership record differs from this run.')
            except FileNotFoundError:
                pass
            template = f'{RECORD_NAME}.tmp'
            try:
                os.unlink(template, dir_fd=parent)
            except FileNotFoundError:
                pass
            fd = os.open(template, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    fd = None
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(template, RECORD_NAME, src_dir_fd=parent, dst_dir_fd=parent)
            except BaseException:
                if fd is not None:
                    os.close(fd)
                try:
                    os.unlink(template, dir_fd=parent)
                except OSError:
                    pass
                raise
            os.fsync(parent)
    except ProvisionError:
        raise
    except FileNotFoundError:
        raise ProvisionError('Cannot prepare the provisioning ownership record.') from None
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot save the provisioning ownership record.') from None


def _remove_record(home):
    _remove_owned_file(home, ('.config', 'rex', RECORD_NAME))


def _remove_owned_file(home, parts):
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, Path(home))
            parent = home_fd
            for name in parts[:-1]:
                parent = directory(stack, parent, name, optional=True)
                if parent is None:
                    return
            try:
                info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
                    'unsafe provisioning record')
            os.unlink(parts[-1], dir_fd=parent)
            os.fsync(parent)
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot remove the provisioning ownership record safely.') from None


def _source_entries(source):
    """Return a deterministic, clean source file list without following links."""
    source = Path(source)
    entries = []
    seen = set()

    def walk(directory_path, relative_parts):
        try:
            names = sorted(os.listdir(directory_path))
        except OSError:
            raise ProvisionError('Cannot read the gateway source directory.') from None
        for name in names:
            if name in EXCLUDED_NAMES or name == SOURCE_MANIFEST or name.endswith('.pyc'):
                continue
            path = directory_path / name
            rel = '/'.join((*relative_parts, name))
            if rel in seen:
                raise ProvisionError('Duplicate gateway source entry.')
            seen.add(rel)
            try:
                info = path.lstat()
            except OSError:
                raise ProvisionError('Cannot inspect the gateway source directory.') from None
            if stat.S_ISLNK(info.st_mode):
                raise ProvisionError('Refuse symlinks in the gateway source directory.')
            if stat.S_ISDIR(info.st_mode):
                entries.append(('directory', rel, None, 0o700))
                walk(path, (*relative_parts, name))
            elif stat.S_ISREG(info.st_mode):
                try:
                    data = path.read_bytes()
                except OSError:
                    raise ProvisionError('Cannot read a gateway source file.') from None
                if len(data) > FILE_LIMIT * 10:
                    raise ProvisionError('Gateway source file exceeds the installation limit.')
                mode = 0o700 if info.st_mode & 0o111 else 0o600
                entries.append(('file', rel, data, mode))
            else:
                raise ProvisionError('Unsupported entry in the gateway source directory.')

    walk(source, ())
    return entries


def validate_source(source):
    source = Path(source)
    _require(source.is_absolute() and '..' not in source.parts and source.is_dir(),
             'Gateway source must be an existing absolute directory.')
    try:
        fd = open_home(source)
        os.close(fd)
    except (OSError, ValueError):
        raise ProvisionError(
            'Gateway source must be an accessible directory without symlink traversal.'
        ) from None
    for required in ('setup_mac.py', 'migrate_profile.py', 'provider_profiles.py',
                     'provision_runtime.py'):
        _require((source / required).is_file() and not (source / required).is_symlink(),
                 f'Gateway source is missing required file: {required}.')
    templates = [path for path in source.glob('local.opencodestack.*.plist')
                 if path.is_file() and not path.is_symlink()]
    _require(bool(templates), 'Gateway source is missing LaunchAgent templates.')
    entries = _source_entries(source)
    _require(any(kind == 'file' and rel == 'provider_profiles.py' for kind, rel, _, _ in entries),
             'Gateway source is incomplete.')
    return entries


def _read_manifest(destination):
    try:
        with ExitStack() as stack:
            dest_fd = absolute_directory(stack, Path(destination))
            info, data = file_at(dest_fd, SOURCE_MANIFEST, MANIFEST_LIMIT)
            require(info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
                    'unsafe source ownership manifest')
            record = read_json(data)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, RecursionError):
        raise ProvisionError('Cannot verify the installed gateway ownership manifest.') from None
    if (type(record) is not dict or set(record) != {'version', 'files'}
            or type(record['version']) is not int or record['version'] != 1
            or not isinstance(record['files'], dict)):
        raise ProvisionError('Installed gateway ownership manifest is invalid.')
    files = record['files']
    for rel, entry in files.items():
        if (not isinstance(rel, str) or not rel or rel.startswith('/') or '..' in rel.split('/')
                or rel == SOURCE_MANIFEST or rel.split('/')[0] in EXCLUDED_NAMES
                or not isinstance(entry, dict)
                or set(entry) != {'sha256', 'mode'}
                or not isinstance(entry['sha256'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', entry['sha256'])
                or entry['mode'] not in (0o600, 0o700)):
            raise ProvisionError('Installed gateway ownership manifest is invalid.')
    return files


def _walk_installed(destination):
    destination = Path(destination)
    actual = {}

    def walk(directory_path, rel_parts):
        try:
            names = sorted(os.listdir(directory_path))
        except OSError:
            raise ProvisionError('Cannot inspect the installed gateway directory.') from None
        for name in names:
            if name in EXCLUDED_NAMES or name == SOURCE_MANIFEST or name.endswith('.pyc'):
                continue
            path = directory_path / name
            rel = '/'.join((*rel_parts, name))
            try:
                info = path.lstat()
            except OSError:
                raise ProvisionError('Cannot inspect the installed gateway directory.') from None
            if stat.S_ISLNK(info.st_mode):
                raise ProvisionError('Installed gateway contains a symlink; inspect it manually.')
            if stat.S_ISDIR(info.st_mode):
                walk(path, (*rel_parts, name))
            elif stat.S_ISREG(info.st_mode):
                try:
                    data = path.read_bytes()
                except OSError:
                    raise ProvisionError('Cannot read an installed gateway file.') from None
                actual[rel] = (info, data)
            else:
                raise ProvisionError('Installed gateway contains an unsupported entry.')

    walk(destination, ())
    return actual


def _verify_manifest_files(destination, files):
    """Verify only manifest-owned files, leaving unrelated entries untouched."""
    try:
        root_info = destination.lstat()
        _require(stat.S_ISDIR(root_info.st_mode) and not stat.S_ISLNK(root_info.st_mode)
                 and root_info.st_uid == os.geteuid(),
                 'Installed gateway path is not an owned directory.')
        for rel, entry in files.items():
            parts = rel.split('/')
            parent = destination
            for part in parts[:-1]:
                parent = parent / part
                info = parent.lstat()
                _require(stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                         and info.st_uid == os.geteuid(),
                         'Installed gateway drift detected; inspect before retrying.')
            target = parent / parts[-1]
            info = target.lstat()
            _require(stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                     and info.st_uid == os.geteuid() and info.st_nlink == 1
                     and stat.S_IMODE(info.st_mode) == entry['mode'],
                     'Installed gateway drift detected; inspect before retrying.')
            _require(_digest(target.read_bytes()) == entry['sha256'],
                     'Installed gateway drift detected; inspect before retrying.')
    except ProvisionError:
        raise
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Installed gateway drift detected; inspect before retrying.') from None


def verify_installed_source(destination, allow_extra=False):
    """Return manifest files and verify the installed source matches it."""
    destination = Path(destination)
    if not destination.exists() and not destination.is_symlink():
        return None
    _require(destination.is_dir() and not destination.is_symlink(),
             'Installed gateway path is not an owned directory.')
    files = _read_manifest(destination)
    _require(files is not None, 'Refuse an untracked existing gateway directory.')
    if allow_extra:
        _verify_manifest_files(destination, files)
        return files
    actual = _walk_installed(destination)
    _require(set(actual) == set(files), 'Installed gateway files changed since installation.')
    for rel, (info, data) in actual.items():
        entry = files[rel]
        _require(info.st_uid == os.geteuid() and info.st_nlink == 1
                 and stat.S_IMODE(info.st_mode) == entry['mode']
                 and _digest(data) == entry['sha256'],
                 'Installed gateway drift detected; inspect before retrying.')
    return files


def _remove_tree_owned(path):
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    _require(stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
             and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
             'Refusing to remove an unexpected gateway staging directory.')
    for child in sorted(path.iterdir(), key=lambda item: item.name):
        child_info = child.lstat()
        _require(child_info.st_uid == os.geteuid() and not stat.S_ISLNK(child_info.st_mode),
                 'Refusing to remove an unexpected entry from gateway staging.')
        if stat.S_ISDIR(child_info.st_mode):
            _remove_tree_owned(child)
        elif stat.S_ISREG(child_info.st_mode):
            child.unlink()
        else:
            raise ProvisionError('Refusing to remove an unsupported gateway staging entry.')
    path.rmdir()


def copy_installed_source(source, home):
    """Copy only clean gateway source into a fresh private stable directory."""
    source = Path(source)
    destination = Path(home) / GATEWAY_REL
    entries = validate_source(source)
    source_files = {
        rel: (data, mode) for kind, rel, data, mode in entries if kind == 'file'
    }
    if destination.exists() or destination.is_symlink():
        files = verify_installed_source(destination)
        _require(files is not None, 'Refuse to overwrite an untracked gateway installation.')
        _require(set(files) == set(source_files)
                 and all(files[rel]['sha256'] == _digest(data)
                         and files[rel]['mode'] == mode
                         for rel, (data, mode) in source_files.items()),
                 'Installed gateway differs from this source; roll back before reinstalling.')
        return 'already installed'
    _ensure_private_directory(home, ('.config', 'rex'))
    rex = Path(home) / '.config/rex'
    staging = None
    try:
        staging = Path(tempfile.mkdtemp(prefix=COPY_STAGING + '-', dir=rex))
        manifest = {'version': 1, 'files': {}}
        for kind, rel, data, mode in entries:
            target = staging / rel
            if kind == 'directory':
                target.mkdir(mode=0o700)
                target.chmod(0o700)
            else:
                target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
                try:
                    os.fchmod(fd, mode)
                    with os.fdopen(fd, 'wb') as stream:
                        fd = None
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                finally:
                    if fd is not None:
                        os.close(fd)
                manifest['files'][rel] = {'sha256': _digest(data), 'mode': mode}
        marker = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode('ascii')
        fd = os.open(staging / SOURCE_MANIFEST,
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                fd = None
                stream.write(marker)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if fd is not None:
                os.close(fd)
        os.rename(staging, destination)
        return 'copied'
    except (OSError, ValueError, RecursionError):
        try:
            if staging is not None and staging.exists() and not staging.is_symlink():
                _remove_tree_owned(staging)
        except (OSError, ProvisionError):
            pass
        raise ProvisionError('Cannot copy clean gateway source into the stable directory.') from None


def remove_installed_source(home, source_gateway=None):
    """Remove only verified files installed by this source copy; retain runtime."""
    destination = Path(home) / GATEWAY_REL
    if not destination.exists() and not destination.is_symlink():
        return 'absent'
    if source_gateway is not None:
        try:
            if Path(__file__).resolve().parent == destination.resolve():
                return 'preserved running gateway source'
        except OSError:
            pass
    if _read_manifest(destination) is None:
        return 'preserved untracked gateway directory'
    files = verify_installed_source(destination, allow_extra=True)
    if files is None:
        return 'preserved untracked gateway directory'
    owned_dirs = set()
    for rel in sorted(files, reverse=True):
        parts = rel.split('/')
        (destination / rel).unlink()
        for index in range(1, len(parts)):
            owned_dirs.add('/'.join(parts[:index]))
    for rel in sorted(owned_dirs, key=lambda item: (item.count('/'), item), reverse=True):
        if rel.split('/')[0] in EXCLUDED_NAMES:
            continue
        candidate = destination / rel
        try:
            info = candidate.lstat()
            if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                candidate.rmdir()
        except OSError:
            pass
    try:
        os.unlink(destination / SOURCE_MANIFEST)
    except FileNotFoundError:
        pass
    remaining = sorted(destination.iterdir(), key=lambda path: path.name)
    if not remaining:
        destination.rmdir()
        return 'removed'
    runtime = destination / 'runtime'
    if (remaining == [runtime] and runtime.is_dir() and not runtime.is_symlink()
            and runtime.lstat().st_uid == os.geteuid()):
        return 'removed copied source; retained runtime'
    return 'removed copied source; retained other files'


STAGE_LAYOUT = {'litellm.json', 'opencode.json', 'configs.ownership.json',
                'LaunchAgents', 'LaunchAgents.ownership.json'}


def _verify_installed_stage(home):
    """Validate this installer's stage layout before rollback removal."""
    destination = Path(home) / STAGE_REL
    try:
        with ExitStack() as stack:
            parent = absolute_directory(stack, destination.parent)
            stage_fd = directory(stack, parent, destination.name, private=True)
            require(set(os.listdir(stage_fd)) == STAGE_LAYOUT,
                    'unexpected staging directory contents')
            for name in ('litellm.json', 'opencode.json', 'configs.ownership.json',
                         'LaunchAgents.ownership.json'):
                private_file(stage_fd, name, 10_000_000)
            manifest = read_json(private_file(stage_fd, 'LaunchAgents.ownership.json',
                                              1_000_000))
            require(isinstance(manifest, dict) and set(manifest) == {'jobs'}
                    and isinstance(manifest['jobs'], dict) and manifest['jobs'],
                    'invalid staging agent manifest')
            jobs = manifest['jobs']
            agents_fd = directory(stack, stage_fd, 'LaunchAgents', private=True)
            require(set(os.listdir(agents_fd)) == set(jobs),
                    'staging agent files differ from manifest')
            for name, digest in jobs.items():
                require(isinstance(name, str) and name.startswith('local.opencodestack.')
                        and name.endswith('.plist') and '/' not in name
                        and isinstance(digest, str)
                        and re.fullmatch(r'[0-9a-f]{64}', digest),
                        'invalid staging agent manifest entry')
                data = private_file(agents_fd, name, 256 * 1024)
                require(_digest(data) == digest, 'staging agent file drift')
        setup_mac.verify_stage_configs(destination)
    except setup_mac.SetupError:
        raise ProvisionError('Cannot verify the installer staging directory.') from None
    except (OSError, ValueError, TypeError, RecursionError):
        raise ProvisionError('Cannot verify the installer staging directory.') from None


def remove_installed_stage(home):
    """Remove only a fully verified installer stage; retain partial or unknown dirs."""
    destination = Path(home) / STAGE_REL
    if not destination.exists() and not destination.is_symlink():
        return 'absent'
    _verify_installed_stage(home)
    try:
        with ExitStack() as stack:
            parent = absolute_directory(stack, destination.parent)
            stage_fd = directory(stack, parent, destination.name, private=True)
            agents_fd = directory(stack, stage_fd, 'LaunchAgents', private=True)
            manifest = read_json(private_file(stage_fd, 'LaunchAgents.ownership.json',
                                              1_000_000))
            for name in sorted(manifest['jobs']):
                os.unlink(name, dir_fd=agents_fd)
            os.fsync(agents_fd)
            os.unlink('configs.ownership.json', dir_fd=stage_fd)
            for name in ('litellm.json', 'opencode.json'):
                os.unlink(name, dir_fd=stage_fd)
            os.unlink('LaunchAgents.ownership.json', dir_fd=stage_fd)
            os.rmdir('LaunchAgents', dir_fd=stage_fd)
            os.fsync(stage_fd)
            os.rmdir(destination.name, dir_fd=parent)
            os.fsync(parent)
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot remove the verified installer staging directory.') from None
    return 'removed'


def _stage_kind(home):
    return inspect(Path(home), STAGE_REL)[0]


def _gateway_kind(home):
    return inspect(Path(home), GATEWAY_REL)[0]


def _prerequisites(home, env):
    try:
        findings, status = setup_preflight.inspect(Path(home), env)
    except (OSError, ValueError, TypeError, RecursionError):
        return ['ERROR: Unable to inspect host prerequisites safely.'], 1
    return findings, status


def _port_conflicts(findings):
    conflicts = []
    for finding in findings:
        if 'Port 4412 (LiteLLM) cannot be bound' in finding:
            conflicts.append('port 4412 is already in use')
        elif 'Port 4414 (PostgreSQL) cannot be bound' in finding:
            conflicts.append('port 4414 is already in use')
    return conflicts


def _existing_conflicts(home, preflight_state, record, service_status, gateway_kind,
                        stage_kind, overrides, findings, lifecycle):
    conflicts = []
    if overrides:
        conflicts.append('active client configuration overrides are set: ' + ', '.join(overrides))
    if record is None:
        if preflight_state.get('profile_status') != 'fresh':
            conflicts.append('an existing OpenCode client configuration is already present')
        managed = preflight_state.get('managed_launchagents', {}).get('status')
        if managed != 'absent':
            conflicts.append('existing managed LaunchAgent records are present')
        lifecycle_status = preflight_state.get('managed_lifecycle', {}).get('status')
        if lifecycle_status != 'absent':
            conflicts.append('an existing service lifecycle journal is present')
        if gateway_kind != 'absent':
            conflicts.append('an untracked gateway directory already exists')
        if service_status not in ('absent', 'rolled-back'):
            conflicts.append('existing private service inputs are present')
        if stage_kind != 'absent':
            conflicts.append('an untracked staging directory already exists')
        for entry in preflight_state.get('retained_unverified', []):
            path = entry.get('path') if isinstance(entry, dict) else None
            kind = entry.get('kind') if isinstance(entry, dict) else None
            if kind in ('absent', None) or not isinstance(path, str):
                continue
            if (path.startswith('Library/LaunchAgents/local.opencodestack.')
                    or path in (GATEWAY_REL, PRIVATE_REL, MIGRATION_REL, LIFECYCLE_REL,
                                MANAGED_BACKUP_REL)):
                conflicts.append('an untracked installation artifact already exists')
                break
        if inspect(Path(home), '.config/opencode/opencode.jsonc')[0] != 'absent':
            conflicts.append('an existing JSONC client configuration is present')
    else:
        if preflight_state.get('profile_status') not in ('fresh', 'managed', 'interrupted'):
            conflicts.append('the existing client configuration cannot be verified')
        managed = preflight_state.get('managed_launchagents', {}).get('status')
        if managed in ('drift', 'unverified'):
            conflicts.append('managed LaunchAgent files cannot be verified')
        lifecycle_status = preflight_state.get('managed_lifecycle', {}).get('status')
        if lifecycle_status in ('drift', 'unverified'):
            conflicts.append('the service lifecycle journal cannot be verified')
        if lifecycle_status in ('valid', 'interrupted') and managed != 'applied':
            conflicts.append(
                'managed LaunchAgents are not applied; complete rollback or inspect the lifecycle'
            )
        if service_status in ('drift', 'unverified', 'unmanaged'):
            conflicts.append('private service inputs need inspection or rollback recovery')
        if service_status == 'rolled-back':
            conflicts.append('private service inputs were rolled back; complete rollback first')
        if gateway_kind not in ('absent', 'directory'):
            conflicts.append('the installed gateway path is not a safe directory')
        if stage_kind not in ('absent', 'directory'):
            conflicts.append('the staging path is not a safe directory')
        if gateway_kind == 'directory':
            try:
                verify_installed_source(Path(home) / GATEWAY_REL)
            except ProvisionError:
                conflicts.append('installed gateway source ownership cannot be verified')
    already_active = bool(record is not None and (
        lifecycle.get('status') in ('valid', 'interrupted') and lifecycle.get('active')))
    if not already_active:
        for conflict in _port_conflicts(findings):
            if conflict not in conflicts:
                conflicts.append(conflict)
    return conflicts


def _inspect_state(home, env):
    try:
        preflight_state = preview(home)
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot inventory the home directory safely.') from None
    service_status = setup_service.inspect_inputs(home)['status']
    record = _read_record(home)
    gateway_kind = _gateway_kind(home)
    stage_kind = _stage_kind(home)
    overrides = [name for name in CLIENT_OVERRIDES if env.get(name)]
    findings, prerequisite_status = _prerequisites(home, env)
    lifecycle = preflight_state.get('managed_lifecycle', {})
    return {
        'preflight': preflight_state,
        'service_inputs': service_status,
        'record': record,
        'gateway_kind': gateway_kind,
        'stage_kind': stage_kind,
        'overrides': overrides,
        'prerequisites': findings,
        'prerequisite_status': prerequisite_status,
        'lifecycle': lifecycle,
    }


def _verify_existing_stage(home, installed, profile, stage, env):
    _run_tool(installed, 'setup_mac.py',
              ['--home', home, '--gateway', installed, '--stage', stage, '--profile', profile],
              home, env, 'Stage verification')


def _inspect_state_simple(home, relative):
    return inspect(Path(home), relative)[0]


def _read_tool_json(path, *, private=False):
    path = Path(path)
    try:
        with ExitStack() as stack:
            parent = absolute_directory(stack, path.parent)
            data = (private_file(parent, path.name, FILE_LIMIT) if private
                    else file_at(parent, path.name, FILE_LIMIT)[1])
            return read_json(data)
    except (OSError, ValueError, TypeError, RecursionError):
        raise ProvisionError('Cannot read the installed OpenCode migration inputs.') from None


def _verify_tool_path(path, *, directory=True):
    path = Path(path)
    try:
        with ExitStack() as stack:
            if directory:
                absolute_directory(stack, path)
            else:
                parent = absolute_directory(stack, path.parent)
                file_at(parent, path.name, FILE_LIMIT)
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot verify installed OpenCode plugin paths.') from None


def _plugin_key(package):
    value = package.replace('\\', '/').rstrip('/')
    if value == DCP_NAME or value.startswith(DCP_NAME + '@') or value.endswith('/' + DCP_NAME):
        return DCP_NAME
    if '/plugins/' in value:
        return value.split('/plugins/', 1)[1]
    return value


def _mapped_plugin(package, tool_gateway, installed_files):
    if package.startswith('./plugins/'):
        name = package[len('./plugins/'):]
        _require(name and '/' not in name and name not in ('.', '..'),
                 'Installed OpenCode template has an invalid plugin path.')
        path = tool_gateway / 'opencode' / 'plugins' / name
        _verify_tool_path(path)
        _require(('opencode/plugins/' + name + '/index.ts') in installed_files,
                 'Installed gateway is missing required OpenCode plugin files.')
        return str(path)
    if (package == DCP_NAME or package.startswith(DCP_NAME + '@')
            or package.endswith('/' + DCP_NAME)):
        version = package[len(DCP_NAME) + 1:] if package.startswith(DCP_NAME + '@') else None
        _require(version is None or (version and '@' not in version),
                 'Installed OpenCode template has an invalid DCP package spec.')
        path = tool_gateway / DCP_REL
        _verify_tool_path(path)
        metadata = _read_tool_json(path / 'package.json')
        _require(isinstance(metadata, dict) and metadata.get('name') == DCP_NAME
                 and isinstance(metadata.get('version'), str)
                 and (version is None or metadata['version'] == version),
                 'Installed DCP package metadata is invalid.')
        return str(path)
    return package


def _template_instruction(value, tool_gateway, installed_files):
    _require(isinstance(value, str) and value and '\x00' not in value,
             'Installed OpenCode template has an invalid instruction path.')
    if not value.startswith('./'):
        return value
    parts = value[2:].split('/')
    _require(parts and all(part and part not in ('.', '..') for part in parts),
             'Installed OpenCode template has an invalid instruction path.')
    path = tool_gateway / 'opencode'
    for part in parts:
        path = path / part
    _verify_tool_path(path, directory=False)
    _require('/'.join(('opencode', *parts)) in installed_files,
             'Installed gateway is missing required OpenCode instructions.')
    return str(path)


def _derived_migration_profile(tool_gateway, stage, installed_files):
    tool_gateway = Path(tool_gateway)
    _require('opencode/opencode.json' in installed_files,
             'Installed gateway is missing the OpenCode template.')
    generated = _read_tool_json(Path(stage) / 'opencode.json', private=True)
    template = _read_tool_json(tool_gateway / 'opencode' / 'opencode.json')
    _require(isinstance(generated, dict) and isinstance(template, dict),
             'Cannot derive the installed OpenCode client profile.')
    template_plugins = template.get('plugins')
    _require(isinstance(template_plugins, list) and template_plugins
             and all(isinstance(entry, dict) and isinstance(entry.get('package'), str)
                     for entry in template_plugins),
             'Installed OpenCode template has an invalid plugin list.')
    generated_plugins = generated.get('plugins')
    if generated_plugins is None:
        generated_plugins = []
    _require(isinstance(generated_plugins, list) and all(
        isinstance(entry, dict)
        and isinstance(entry.get('package', entry.get('name')), str)
        for entry in generated_plugins),
        'Staged OpenCode client has an invalid plugin list.')
    generated_by_key = {}
    for entry in generated_plugins:
        generated_by_key.setdefault(
            _plugin_key(entry.get('package', entry.get('name'))), entry
        )
    plugins, used = [], set()
    for template_entry in template_plugins:
        package = template_entry['package']
        key = _plugin_key(package)
        plugin = dict(template_entry)
        plugin['package'] = _mapped_plugin(package, tool_gateway, installed_files)
        matched = generated_by_key.get(key)
        template_options = template_entry.get('options')
        generated_options = matched.get('options') if isinstance(matched, dict) else None
        if isinstance(template_options, dict) or isinstance(generated_options, dict):
            options = {}
            if isinstance(template_options, dict):
                options.update(template_options)
            if isinstance(generated_options, dict):
                options.update(generated_options)
            plugin['options'] = options
        if isinstance(matched, dict):
            for name, value in matched.items():
                if name not in ('package', 'name', 'options'):
                    plugin.setdefault(name, value)
            used.add(id(matched))
        plugins.append(plugin)
    for entry in generated_plugins:
        if id(entry) in used:
            continue
        plugin = dict(entry)
        package = plugin.get('package', plugin.get('name'))
        if isinstance(package, str):
            mapped = _mapped_plugin(package, tool_gateway, installed_files)
            if 'package' in plugin or 'name' not in plugin:
                plugin['package'] = mapped
            else:
                plugin['name'] = mapped
        plugins.append(plugin)
    generated_instructions = generated.get('instructions', [])
    _require(isinstance(generated_instructions, list)
             and all(isinstance(item, str) for item in generated_instructions),
             'Staged OpenCode client has an invalid instruction list.')
    template_instructions = template.get('instructions', [])
    _require(isinstance(template_instructions, list),
             'Installed OpenCode template has an invalid instruction list.')
    instructions = list(generated_instructions)
    for value in template_instructions:
        resolved = _template_instruction(value, tool_gateway, installed_files)
        if resolved not in instructions:
            instructions.append(resolved)
    derived = dict(generated)
    derived['plugins'] = plugins
    if instructions or 'instructions' in generated or template_instructions:
        derived['instructions'] = instructions
    return derived


@contextmanager
def _temporary_migration_profile(profile):
    payload = (json.dumps(profile, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    try:
        temporary = tempfile.TemporaryDirectory(prefix='opencode-stack-migration-')
    except OSError:
        raise ProvisionError('Cannot prepare a private client migration profile.') from None
    try:
        try:
            os.chmod(temporary.name, 0o700)
            path = Path(temporary.name) / 'opencode.json'
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    fd = None
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                if fd is not None:
                    os.close(fd)
        except OSError:
            raise ProvisionError('Cannot prepare a private client migration profile.') from None
        yield path
    finally:
        temporary.cleanup()


def _verify_active_client(home, derived, *, exact):
    try:
        kind, raw = inspect(Path(home), CLIENT_REL, read=True)
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot verify the active OpenCode client profile.') from None
    if kind != 'file' or raw is None:
        raise ProvisionError('Cannot verify the active OpenCode client profile.')
    try:
        client = read_json(raw)
        if not isinstance(client, dict):
            raise ValueError
        migrate_profile.validate_access(client)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ProvisionError('Cannot verify the active OpenCode client profile.') from None
    plugins = client.get('plugins')
    if (not isinstance(plugins, list) or not plugins
            or not all(isinstance(entry, dict)
                       and isinstance(entry.get('package', entry.get('name')), str)
                       for entry in plugins)):
        raise ProvisionError('Active OpenCode client lacks a valid plugin configuration.')
    instructions = client.get('instructions')
    if instructions is not None and (
            not isinstance(instructions, list)
            or not all(isinstance(item, str) for item in instructions)):
        raise ProvisionError('Active OpenCode client has an invalid instruction configuration.')
    if exact and client != derived:
        raise ProvisionError('Active OpenCode client differs from the staged migration profile.')


def _stage_migration(home, tool_gateway, stage, profile, env):
    try:
        installed_files = verify_installed_source(tool_gateway, allow_extra=True)
    except ProvisionError:
        raise ProvisionError(
            'Cannot verify the installed gateway tool for client migration.'
        ) from None
    _require(isinstance(installed_files, dict),
             'Cannot verify the installed gateway tool for client migration.')
    try:
        preflight_state = preview(home)
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot verify client migration state safely.') from None
    profile_status = preflight_state.get('profile_status')
    if _inspect_state_simple(home, MIGRATION_REL) == 'file':
        if profile_status == 'managed':
            derived = _derived_migration_profile(tool_gateway, stage, installed_files)
            with _temporary_migration_profile(derived) as migration_profile:
                _run_tool(tool_gateway, 'migrate_profile.py',
                          ['apply', '--home', home, '--profile', migration_profile],
                          home, env, 'Client migration')
            _verify_active_client(home, derived, exact=False)
            return 'already applied'
        if profile_status == 'interrupted':
            _run_tool(tool_gateway, 'migrate_profile.py', ['rollback', '--home', home],
                      home, env, 'Client migration recovery')
        else:
            raise ProvisionError(
                'Existing client configuration changed since migration; inspect before retrying.'
            )
    elif profile_status != 'fresh':
        raise ProvisionError('Existing client configuration is not managed by this installation.')
    derived = _derived_migration_profile(tool_gateway, stage, installed_files)
    with _temporary_migration_profile(derived) as migration_profile:
        _run_tool(tool_gateway, 'migrate_profile.py',
                  ['apply', '--home', home, '--profile', migration_profile],
                  home, env, 'Client migration')
    _verify_active_client(home, derived, exact=profile_status == 'fresh')
    return 'applied'


def default_launchctl():
    return service_lifecycle.Launchctl(('/bin/launchctl',), os.getuid())


def _activate(home, launchctl_factory):
    if sys.platform != 'darwin' or os.getuid() != os.geteuid() or os.getuid() == 0:
        raise ProvisionError(
            'Service activation requires macOS and the unprivileged owner of the GUI session.'
        )
    launchctl = launchctl_factory()
    lifecycle = service_lifecycle.inspect_lifecycle(Path(home), launchctl.domain)
    if lifecycle.get('status') == 'interrupted':
        try:
            service_lifecycle.manage(Path(home), launchctl, 'recover', apply=True)
        except (OSError, ValueError, TypeError, RecursionError):
            raise ProvisionError(
                'Cannot recover the interrupted service lifecycle operation before activation.'
            ) from None
    try:
        return setup_service.activate(Path(home), launchctl, apply=True), launchctl
    except setup_service.ServiceError as exc:
        raise ProvisionError(str(exc)) from None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ProvisionError('Cannot activate managed LaunchAgents safely.') from None


def verify_health(home, env):
    client = Path(home) / CLIENT_REL
    names = ('OPENCODE_GATEWAY_KEY', 'OPENCODE_ORCHESTRATOR_KEY')
    saved = {name: os.environ.get(name) for name in names}
    try:
        for name in names:
            if env.get(name) is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = env[name]
        check_install.check(client, 4412)
    except check_install.CheckError as exc:
        raise ProvisionError(str(exc)) from None
    except (OSError, HTTPException, ValueError, TypeError, RecursionError):
        raise ProvisionError(
            'Cannot verify the local gateway roster. Check the activated service and scoped keys.'
        ) from None
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    return 'local roster exposes auto and work; no inference was sent'


def _health_with_retry(home, env, health_check, sleep):
    last = None
    waited = 0.0
    interval = HEALTH_INTERVAL
    while True:
        try:
            return health_check(home, env)
        except ProvisionError as exc:
            last = exc
        except (OSError, HTTPException, ValueError, TypeError, RecursionError):
            last = ProvisionError(
                'Cannot verify the local gateway roster. Check the activated service and scoped keys.'
            )
        remaining = HEALTH_WAIT_LIMIT - waited
        if remaining <= 0:
            break
        delay = min(interval, remaining)
        sleep(delay)
        waited += delay
        interval = min(interval * 2, HEALTH_MAX_INTERVAL)
    raise last or ProvisionError('Cannot verify the local gateway roster.')


def _validate_resume_profile(record, profile_info):
    if record is None:
        return
    if record['profile_sha256'] != profile_info['digest']:
        raise ProvisionError(
            'Provider profile differs from the interrupted installation; roll back before changing it.'
        )


def _profile_inside_source(profile, source):
    try:
        profile_resolved = Path(profile).resolve(strict=True)
        source_resolved = Path(source).resolve(strict=True)
    except (OSError, RuntimeError):
        raise ProvisionError('Cannot verify the private provider profile location.') from None
    if profile_resolved == source_resolved or source_resolved in profile_resolved.parents:
        raise ProvisionError(
            'Keep the private provider profile outside the gateway source directory.'
        )


def _provision_apply(home, source, profile, env, state, report, *,
                     launchctl_factory, health_check, sleep, gsd_core=False):
    home = Path(home)
    source = Path(source)
    profile_info = report['profile_validation']
    profile_path = profile_info['profile']
    if report['conflicts']:
        raise ProvisionError('Installation stopped on a conflict: ' + report['conflicts'][0] + '.')
    if report['missing_credentials']:
        raise ProvisionError(
            'Missing required owner credentials: ' + ', '.join(report['missing_credentials']) + '.'
        )
    if state['prerequisite_status'] != 0:
        raise ProvisionError('Host prerequisites are incomplete; resolve the prerequisite findings.')

    record = state['record']
    if record is None:
        record = {'version': 1, 'profile_sha256': profile_info['digest']}
        _write_record(home, record)
    else:
        _validate_resume_profile(record, profile_info)
    report['steps']['ownership'] = 'applied'

    installed = home / GATEWAY_REL
    stage = home / STAGE_REL
    if state['gateway_kind'] != 'absent':
        verify_installed_source(installed)
    report['steps']['source'] = copy_installed_source(source, home)

    _run_tool(installed, 'provision_runtime.py',
              ['--gateway', installed, '--apply'], home, env,
              'Gateway runtime preparation', timeout=3600)
    report['steps']['runtime'] = 'applied'

    if gsd_core:
        current = _gsd_core_check(home)
        if current['ok']:
            report['steps']['gsd_core'] = 'already installed'
            gsd_report = _gsd_core_plan(current)
            gsd_report.update(action='install', changed=False)
        else:
            if current['repair_needed'] and not current['repairable']:
                raise ProvisionError(
                    'Managed GSD Core payload needs manual inspection before repair.'
                )
            installed_payload = _install_gsd_core(home)
            verified = _gsd_core_check(home)
            if not verified['ok']:
                raise ProvisionError(
                    'Pinned GSD Core payload did not verify after installation.'
                )
            report['steps']['gsd_core'] = (
                'repaired' if installed_payload.get('status') == 'repaired' else 'installed'
            )
            gsd_report = _gsd_core_plan(verified)
            gsd_report.update(
                action='install', changed=bool(installed_payload.get('changed')),
            )
        report['gsd_core'] = gsd_report

    if _stage_kind(home) == 'absent':
        # The stable gateway directory is owned by this installer and already
        # exists at the documented install path. --trial is setup_mac.py's
        # explicit acknowledgement for preparing outside a fresh inventory.
        _run_tool(installed, 'setup_mac.py',
                  ['--home', home, '--gateway', installed, '--profile', profile_path,
                   '--trial', '--prepare', stage],
                  home, env, 'Configuration staging')
        report['steps']['stage'] = 'prepared'
    else:
        _verify_existing_stage(home, installed, profile_path, stage, env)
        report['steps']['stage'] = 'verified existing'

    lifecycle_status = state['lifecycle'].get('status')
    if lifecycle_status in ('valid', 'interrupted'):
        # Once a lifecycle journal exists, managed job file changes must go
        # through service_lifecycle.py; verify the files but do not reapply.
        report['steps']['launchagents'] = 'already managed'
    else:
        _run_tool(installed, 'setup_mac.py',
                  ['--home', home, '--gateway', installed, '--stage', stage,
                   '--profile', profile_path, '--apply'],
                  home, env, 'Managed LaunchAgent provisioning')
        report['steps']['launchagents'] = 'applied'

    if state['service_inputs'] == 'applied':
        _run_tool(installed, 'setup_mac.py',
                  ['--home', home, '--gateway', installed, '--profile', profile_path,
                   '--provision-service', '--apply'],
                  home, env, 'Private service input verification')
        report['steps']['service_inputs'] = 'already applied'
    else:
        _run_tool(installed, 'setup_mac.py',
                  ['--home', home, '--gateway', installed, '--profile', profile_path,
                   '--provision-service', '--apply'],
                  home, env, 'Private service input provisioning')
        report['steps']['service_inputs'] = 'applied'

    report['steps']['migration'] = _stage_migration(
        home, installed, stage, profile_path, env
    )
    try:
        activation_result, launchctl = _activate(home, launchctl_factory)
    except ProvisionError:
        raise
    report['steps']['activation'] = 'applied'
    lifecycle = service_lifecycle.inspect_lifecycle(home, launchctl.domain)
    if lifecycle.get('status') != 'valid' or not lifecycle.get('active'):
        raise ProvisionError('Managed LaunchAgent registrations did not verify after activation.')
    report['lifecycle'] = {
        'status': lifecycle.get('status'),
        'active': bool(lifecycle.get('active')),
    }
    try:
        report['health'] = _health_with_retry(home, env, health_check, sleep)
    except ProvisionError as exc:
        raise ProvisionError(
            str(exc) + ' Setup was applied; rerun apply after services are ready or roll back.'
        ) from None
    report['steps']['health'] = 'verified'
    return report


def _rollback_state(home, env, *, gsd_core=False):
    try:
        preflight_state = preview(home)
    except (OSError, ValueError, RecursionError):
        raise ProvisionError('Cannot inventory the home directory safely.') from None
    record = _read_record(home)
    service = setup_service.inspect_inputs(home)
    lifecycle = preflight_state.get('managed_lifecycle', {})
    managed = preflight_state.get('managed_launchagents', {})
    source_kind = _gateway_kind(home)
    stage_kind = _stage_kind(home)
    profile_status = preflight_state.get('profile_status')
    conflicts = []
    if lifecycle.get('status') in ('drift', 'unverified'):
        conflicts.append('the service lifecycle journal cannot be verified')
    if managed.get('status') in ('drift', 'unverified'):
        conflicts.append('managed LaunchAgent files cannot be verified')
    if service['status'] in ('drift', 'unverified', 'unmanaged'):
        conflicts.append('private service inputs cannot be verified')
    if profile_status in ('drift', 'invalid_backup', 'unverified'):
        conflicts.append('the client migration state cannot be verified')
    source_action = 'absent'
    if source_kind != 'absent':
        if source_kind != 'directory':
            conflicts.append('the installed gateway path is not a safe directory')
        else:
            installed = Path(home) / GATEWAY_REL
            try:
                manifest = _read_manifest(installed)
            except ProvisionError:
                manifest = False
                conflicts.append('installed gateway source ownership cannot be verified')
                source_action = 'preserved untracked gateway directory'
            if manifest is None:
                source_action = 'preserved untracked gateway directory'
            elif manifest is not False:
                try:
                    verify_installed_source(installed, allow_extra=True)
                except ProvisionError:
                    conflicts.append('installed gateway source ownership cannot be verified')
                    source_action = 'preserved untracked gateway directory'
                else:
                    source_action = 'remove copied source'
    stage_action = 'absent'
    if stage_kind != 'absent':
        if stage_kind != 'directory':
            conflicts.append('the installer staging path is not a safe directory')
        else:
            try:
                _verify_installed_stage(home)
            except ProvisionError:
                conflicts.append('installer staging directory ownership cannot be verified')
            else:
                stage_action = 'remove'
    if record is None and profile_status == 'untracked':
        profile_status = 'untracked-preserved'
    gsd_action = None
    if gsd_core:
        gsd_action = _gsd_core_rollback_action(home)
        if gsd_action == 'inspect':
            conflicts.append('managed GSD Core payload needs manual inspection before rollback')
    lifecycle_status = lifecycle.get('status')
    batch_status = managed.get('status')
    if lifecycle_status == 'interrupted':
        lifecycle_action = 'recover-uninstall'
    elif lifecycle_status == 'valid' and (
            lifecycle.get('active') or lifecycle.get('pending') or batch_status != 'rolled-back'):
        lifecycle_action = 'uninstall'
    elif lifecycle_status == 'valid':
        lifecycle_action = 'none'
    elif lifecycle_status == 'absent':
        if batch_status in ('applied', 'ready', 'interrupted'):
            lifecycle_action = 'rollback-files'
        elif batch_status in ('rolled-back', 'absent'):
            lifecycle_action = 'none'
        else:
            lifecycle_action = 'inspect'
    else:
        lifecycle_action = 'inspect'
    if service['status'] in ('applied', 'interrupted'):
        service_action = 'rollback'
    elif service['status'] in ('absent', 'rolled-back'):
        service_action = 'none'
    else:
        service_action = 'inspect'
    if _inspect_state_simple(home, MIGRATION_REL) == 'file':
        if profile_status in ('managed', 'interrupted'):
            migration_action = 'rollback'
        elif profile_status == 'drift':
            migration_action = 'inspect'
        else:
            migration_action = 'inspect' if profile_status not in ('fresh',) else 'none'
    else:
        migration_action = 'none'
    return {
        'conflicts': conflicts,
        'record': record,
        'lifecycle_action': lifecycle_action,
        'service_action': service_action,
        'migration_action': migration_action,
        'migration_status': profile_status,
        'source_action': source_action,
        'stage_action': stage_action,
        'gsd_core_action': gsd_action,
        'profile_status': profile_status,
    }


def _rollback_tool_gateway(home, source, state):
    installed = Path(home) / GATEWAY_REL
    if state.get('source_action') == 'remove copied source':
        try:
            if verify_installed_source(installed, allow_extra=True) is not None:
                return installed
        except ProvisionError:
            pass
    validate_source(source)
    return Path(source)


def _rollback_apply(home, source, env, state, report, *, launchctl_factory):
    home = Path(home)
    if report['conflicts']:
        raise ProvisionError('Rollback stopped on a conflict: ' + report['conflicts'][0] + '.')
    tool_gateway = None

    def tool():
        nonlocal tool_gateway
        if tool_gateway is None:
            tool_gateway = _rollback_tool_gateway(home, source, state)
        return tool_gateway

    actions = state
    if actions['lifecycle_action'] in ('uninstall', 'recover-uninstall'):
        launchctl = launchctl_factory()
        try:
            if actions['lifecycle_action'] == 'recover-uninstall':
                service_lifecycle.manage(home, launchctl, 'recover', apply=True)
                recovered = service_lifecycle.inspect_lifecycle(home, launchctl.domain)
                if recovered.get('status') != 'valid':
                    raise ProvisionError(
                        'Cannot recover the interrupted service lifecycle operation; '
                        'inspect the lifecycle journal before retrying.'
                    )
                service_lifecycle.manage(home, launchctl, 'uninstall', apply=True)
            else:
                service_lifecycle.manage(home, launchctl, 'uninstall', apply=True)
        except ProvisionError:
            raise
        except (OSError, ValueError, TypeError, RecursionError):
            raise ProvisionError(
                'Cannot uninstall managed LaunchAgent files safely. '
                'Inspect the lifecycle journal before retrying.'
            ) from None
        report['steps']['launchagents'] = 'uninstalled'
    elif actions['lifecycle_action'] == 'rollback-files':
        gateway = tool()
        _run_tool(gateway, 'setup_mac.py',
                  ['--home', home, '--gateway', gateway, '--rollback'],
                  home, env, 'Managed file rollback')
        report['steps']['launchagents'] = 'rolled-back'
    else:
        report['steps']['launchagents'] = 'none'

    if actions['service_action'] == 'rollback':
        _run_tool(tool(), 'setup_mac.py',
                  ['--home', home, '--rollback-service', '--apply'],
                  home, env, 'Private service input rollback')
        report['steps']['service_inputs'] = 'rolled-back'
    else:
        report['steps']['service_inputs'] = 'none'

    if actions['migration_action'] == 'rollback':
        _run_tool(tool(), 'migrate_profile.py', ['rollback', '--home', home],
                  home, env, 'Client migration rollback')
        report['steps']['migration'] = 'rolled-back'
    else:
        report['steps']['migration'] = 'none'

    if state.get('gsd_core_action') is not None:
        if state['gsd_core_action'] == 'uninstall':
            removed = _uninstall_gsd_core(home)
            report['steps']['gsd_core'] = (
                'uninstalled' if removed.get('changed') else 'absent'
            )
        else:
            report['steps']['gsd_core'] = 'none'

    report['steps']['source'] = remove_installed_source(home, source)
    if actions['stage_action'] == 'remove':
        report['steps']['stage'] = remove_installed_stage(home)
    else:
        report['steps']['stage'] = 'none'
    if state['record'] is not None:
        _remove_record(home)
        report['steps']['ownership'] = 'removed'
    else:
        report['steps']['ownership'] = 'none'
    report['status'] = 'rolled-back'
    return report


def provision(home, source, profile, env=None, apply=False, *,
              launchctl_factory=None, health_check=None, sleep=time.sleep,
              gsd_core=False):
    env = _safe_env(env)
    home = Path(home)
    source = Path(source)
    if launchctl_factory is None:
        launchctl_factory = default_launchctl
    if health_check is None:
        health_check = verify_health
    _require(home.is_absolute() and '..' not in home.parts and home.is_dir(),
             'Home must be an existing absolute directory.')
    try:
        fd = open_home(home)
        os.close(fd)
    except (OSError, ValueError):
        raise ProvisionError('Home must be an accessible absolute directory without symlink traversal.') from None
    source_entries = validate_source(source)
    if profile is None and apply:
        raise ProvisionError('Apply requires --profile pointing to the private provider profile.')
    if profile is not None:
        _profile_inside_source(profile, source)
        profile_info = inspect_profile(profile, env)
    else:
        profile_info = None
    state = _inspect_state(home, env)
    record = state['record']
    if profile_info is not None:
        _validate_resume_profile(record, profile_info)
    conflicts = _existing_conflicts(
        home, state['preflight'], record, state['service_inputs'], state['gateway_kind'],
        state['stage_kind'], state['overrides'], state['prerequisites'], state['lifecycle'],
    )
    gsd_info = None
    if gsd_core:
        if not _has_gsd_core_source(source_entries):
            conflicts.append('GSD Core installer is missing from the gateway source')
        else:
            try:
                gsd_info = _gsd_core_plan(_gsd_core_check(home))
            except ProvisionError:
                conflicts.append('managed GSD Core payload cannot be verified safely')
            else:
                if gsd_info['repair_needed'] and not gsd_info['repairable']:
                    conflicts.append('managed GSD Core payload needs manual inspection')
    missing = profile_info['missing_credentials'] if profile_info else []
    public = {
        'mode': 'apply' if apply else 'preview',
        'action': 'apply' if apply else 'preview',
        'installation': 'managed-interrupted' if record is not None else 'fresh',
        # Public reports never include the private profile path or contents.
        'profile': ({'digest': profile_info['digest'], 'routing': profile_info['routing']}
                    if profile_info else None),
        'credentials': profile_info['credentials'] if profile_info else [],
        'missing_credentials': missing,
        'staged_routing': profile_info['routing'] if profile_info else None,
        'conflicts': conflicts,
        'prerequisites': state['prerequisites'],
        'steps': {},
        'status': 'planned',
    }
    if gsd_info is not None:
        public['gsd_core'] = gsd_info
    if profile_info is None:
        public['profile_required'] = True
    if conflicts or missing:
        public['status'] = 'blocked'
        return public
    if not apply:
        public['steps'] = {
            'ownership': 'record private install ownership',
            'source': 'copy clean gateway source to stable home',
            'runtime': 'run provision_runtime.py --apply for the installed gateway',
            'stage': 'generate and stage configs and LaunchAgent templates',
            'launchagents': 'apply managed LaunchAgent files',
            'service_inputs': 'provision private Keychain-reference wrapper and profile',
            'migration': 'apply reversible OpenCode profile migration',
            'activation': 'activate verified managed LaunchAgents',
            'health': 'verify loopback alias and roster without inference',
        }
        if gsd_core:
            public['steps']['gsd_core'] = (
                'verify existing pinned GSD Core payload'
                if gsd_info and gsd_info['ok']
                else 'install pinned @opengsd/gsd-core payload in an isolated home directory'
            )
        public['status'] = 'ready'
        return public
    if state['prerequisite_status'] != 0:
        public['status'] = 'blocked'
        public['conflicts'] = ['host prerequisites are incomplete']
        return public
    internal = dict(public)
    internal['profile_validation'] = profile_info
    try:
        result = _provision_apply(
            home, source, profile, env, state, internal,
            launchctl_factory=launchctl_factory, health_check=health_check, sleep=sleep,
            gsd_core=gsd_core,
        )
    except ProvisionError as exc:
        public['status'] = 'failed'
        public['error'] = str(exc)
        public['steps'] = internal.get('steps', {})
        return public
    result.pop('profile_validation', None)
    public.update(result)
    public['status'] = 'applied'
    return public


def rollback(home, source, env=None, apply=False, *, launchctl_factory=None,
             gsd_core=False):
    env = _safe_env(env)
    home = Path(home)
    source = Path(source)
    _require(home.is_absolute() and '..' not in home.parts and home.is_dir(),
             'Home must be an existing absolute directory.')
    try:
        fd = open_home(home)
        os.close(fd)
    except (OSError, ValueError):
        raise ProvisionError('Home must be an accessible absolute directory without symlink traversal.') from None
    state = _rollback_state(home, env, gsd_core=gsd_core)
    report = {
        'mode': 'rollback',
        'action': 'apply' if apply else 'preview',
        'conflicts': state['conflicts'],
        'steps': {},
        'status': 'planned' if not state['conflicts'] else 'blocked',
        'lifecycle': state['lifecycle_action'],
        'service_inputs': state['service_action'],
        'migration': state['migration_action'],
        'source': state['source_action'],
        'stage': state['stage_action'],
    }
    if gsd_core:
        report['gsd_core'] = state['gsd_core_action']
    if state['conflicts']:
        return report
    if not apply:
        return report
    if launchctl_factory is None:
        launchctl_factory = default_launchctl
    internal = dict(report)
    internal['conflicts'] = []
    try:
        result = _rollback_apply(
            home, source, env, state, internal, launchctl_factory=launchctl_factory,
        )
    except ProvisionError as exc:
        report['status'] = 'failed'
        report['error'] = str(exc)
        report['steps'] = internal.get('steps', {})
        return report
    report.update(result)
    return report


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=None,
                        help='Home to inspect or provision (default: current home)')
    parser.add_argument('--gateway', type=Path, default=None,
                        help='Clean gateway source directory')
    parser.add_argument('--profile', type=Path,
                        help='Private generated provider profile JSON (required for apply)')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--rollback', action='store_true',
                       help='Preview rollback, or apply rollback with --apply')
    parser.add_argument('--apply', action='store_true',
                        help='Apply the verified noninteractive installation or rollback plan')
    parser.add_argument('--gsd-core', action='store_true',
                        help='Explicitly install or verify the isolated pinned GSD Core payload; '
                             'with --rollback, remove it')
    parser.add_argument('--update-deployment',
                        help='Existing update journal deployment directory (preview or resume only)')
    parser.add_argument('--update-runtimes',
                        help='Explicit validated per-host runtime JSON file for the update journal')
    parser.add_argument('--update-release', action='store_true',
                        help='Use a validated upgrade rollback release plan')
    parser.add_argument('--update-local-linux-host',
                        help='Bind one release host to this Linux user systemd manager')
    parser.add_argument('--update-release-rollback', action='store_true',
                        help='Preview or apply rollback of a release plan')
    parser.add_argument('--update-resume', action='store_true',
                        help='Preview an interrupted update journal; use --apply to resume it')
    parser.add_argument('--update-revision',
                        help='Activate an update plan targeting one full lowercase 40-char Git SHA')
    parser.add_argument('--update-ssh-binding',
                        help='Absolute path to the explicit SSH host binding JSON')
    return parser


def main(argv=None, *, env=None, launchctl_factory=None, health_check=None, sleep=time.sleep):
    parser = build_parser()
    args = parser.parse_args(argv)
    update_requested = bool(args.update_deployment or args.update_runtimes
                            or args.update_resume or args.update_revision or args.update_ssh_binding
                            or args.update_release or args.update_release_rollback
                            or args.update_local_linux_host)
    if args.home is None:
        args.home = Path.home()
    if args.gateway is None:
        args.gateway = Path(__file__).resolve().parent
    try:
        if update_requested:
            if not (args.update_deployment and args.update_runtimes):
                raise ProvisionError(
                    'Update journal mode requires --update-deployment and --update-runtimes.'
                )
            if args.rollback or args.profile is not None or args.gsd_core:
                raise ProvisionError(
                    'Update journal mode cannot be combined with provisioning or rollback options.'
                )
            if args.update_local_linux_host and not args.update_release:
                raise ProvisionError('Local Linux binding requires --update-release.')
            if args.update_release_rollback and (not args.update_release or args.update_resume or args.update_revision):
                raise ProvisionError('Release rollback requires --update-release and no other update action.')
            if args.update_resume and args.update_revision:
                raise ProvisionError(
                    'Update journal mode cannot combine --update-resume and --update-revision.'
                )
            if (args.home != Path.home()
                    or args.gateway != Path(__file__).resolve().parent):
                raise ProvisionError(
                    'Update journal mode uses explicit deployment and runtime files, not --home or --gateway.'
                )
            if args.update_release_rollback:
                action, revision = 'rollback', None
            elif args.update_revision:
                action, revision = 'update', args.update_revision
            else:
                action, revision = ('resume' if args.update_resume else 'preview'), None
            command = release_update_command if args.update_release else update_journal_command
            options = {'revision': revision}
            if args.update_release:
                options['local_linux_host'] = args.update_local_linux_host
            report = command(
                args.gateway, args.update_deployment, args.update_runtimes,
                action, args.apply, ssh_binding=args.update_ssh_binding, **options,
            )
        elif args.rollback:
            report = rollback(args.home, args.gateway, env, args.apply,
                              launchctl_factory=launchctl_factory,
                              gsd_core=args.gsd_core)
        else:
            report = provision(
                args.home, args.gateway, args.profile, env, args.apply,
                launchctl_factory=launchctl_factory,
                health_check=health_check, sleep=sleep, gsd_core=args.gsd_core,
            )
    except ProvisionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('Provisioning interrupted. Review ownership state before rerunning or rolling back.',
              file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError):
        print('Cannot complete provisioning. Check paths, ownership and permissions.', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    if (report.get('status') in ('blocked', 'failed', 'rollback-incomplete')
            or (update_requested and action == 'update'
                and report.get('status') == 'rolled-back')):
        if report.get('error'):
            print(report['error'], file=sys.stderr)
        elif report.get('conflicts'):
            print(report['conflicts'][0], file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
