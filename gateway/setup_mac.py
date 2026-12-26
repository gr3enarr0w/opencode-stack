#!/usr/bin/env python3
"""Preview or stage macOS setup, manage inactive job files, and check local health."""

import argparse
from contextlib import ExitStack
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import sys
from xml.parsers.expat import ExpatError

# Running the CLI must not create bytecode caches in the gateway checkout.
if __name__ == '__main__':
    sys.dont_write_bytecode = True

from check_install import CheckError, check
from install_inventory import PATHS, inspect, open_home
from managed_jobs import (BACKUP, absolute_directory, directory as safe_directory, file_at,
                          manage, private_file, read_json, require)
from preview_install import preview
from provider_profiles import generate
from setup_preflight import inspect as inspect_prerequisites
from stage_launchagents import stage, verify_access, write_new


CLIENT_OVERRIDES = ('OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT', 'XDG_CONFIG_HOME')
STAGE_CONFIG_FILES = ('litellm.json', 'opencode.json')
STAGE_CONFIG_MANIFEST = 'configs.ownership.json'
STAGE_CONFIG_LIMIT = 10_000_000
STAGE_MANIFEST_LIMIT = 1_000_000


class SetupError(ValueError):
    """A diagnostic safe to print without source data or absolute paths."""


def generate_configs(args):
    try:
        profile = args.profile.absolute()
        kind, raw = inspect(profile.parent, profile.name, read=True)
        if kind != 'file' or len(raw) > 10_000_000:
            raise ValueError('expected a regular profile file within the size limit')
        data = json.loads(raw)
        litellm, opencode = generate(
            data['profiles'], data['routes'], data.get('helpers'),
            allow_paid=not args.no_paid, recovery=args.recovery,
            routing=data.get('routing'), connectors=data.get('connectors'),
            subscription_only=data.get('subscription_only', False),
        )
        outputs = {
            name: (json.dumps(config, indent=2, allow_nan=False) + '\n').encode('utf-8')
            for name, config in (('litellm.json', litellm), ('opencode.json', opencode))
        }
    except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError):
        raise SetupError('Cannot generate provider configs. Check the profile and required credentials.') from None
    return outputs, 'fixed' if data.get('routing') is None else 'dynamic'


def check_destination(home, destination):
    if not destination.is_absolute() or '..' in destination.parts or not destination.name:
        raise SetupError('Use an absolute staging path without parent traversal.')
    # Compare canonical parents so macOS aliases such as /var cannot hide overlap.
    target = destination.parent.resolve(strict=True) / destination.name
    home = home.resolve(strict=True)
    known = [home / entry for entry in (*PATHS, '.config/opencode', 'Library/LaunchAgents')]
    live_paths = known + [path.resolve() for path in known]
    for name in ('OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'XDG_CONFIG_HOME'):
        value = os.environ.get(name)
        if value:
            override = Path(value).resolve()
            live_paths.append((override / 'opencode').resolve() if name == 'XDG_CONFIG_HOME' else override)
    for live in live_paths:
        if target == live or live in target.parents or target in live.parents:
            raise SetupError('Choose a staging path outside known installation and client override paths.')


def prepare(home, gateway, destination, outputs):
    parent = open_home(destination.parent)
    directory = None
    try:
        verify_access(parent, 'staging parent')
        check_destination(home, destination)
        try:
            os.mkdir(destination.name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            raise SetupError('Staging path already exists. Choose a new path; nothing was replaced.') from None
        owned = os.stat(destination.name, dir_fd=parent, follow_symlinks=False)
        created = []
        try:
            directory = os.open(destination.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=parent)
            if not os.path.samestat(owned, os.fstat(directory)):
                raise SetupError('Staging path changed during preparation.')
            for name, content in outputs.items():
                write_new(directory, name, content, created)
            manifest = {
                'version': 1,
                'files': {name: sha256(content).hexdigest()
                          for name, content in sorted(outputs.items())},
            }
            record = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode('ascii')
            write_new(directory, STAGE_CONFIG_MANIFEST, record, created)
            try:
                return stage(gateway, destination / 'LaunchAgents', record_ownership=True)
            except (OSError, ValueError, TypeError, IndexError, KeyError, OverflowError,
                    RecursionError, plistlib.InvalidFileException, ExpatError):
                raise SetupError('Cannot stage LaunchAgents. Check the gateway directory and templates.') from None
        except BaseException:
            try:
                if directory is not None and os.path.samestat(owned, os.fstat(directory)):
                    for fd, name, info in reversed(created):
                        if os.path.samestat(info, os.stat(name, dir_fd=fd, follow_symlinks=False)):
                            os.unlink(name, dir_fd=fd)
                # The renderer handles its own rollback; never recursively remove unknown entries.
                if os.path.samestat(owned, os.stat(destination.name, dir_fd=parent, follow_symlinks=False)):
                    os.rmdir(destination.name, dir_fd=parent)
            except OSError:
                raise SetupError('Preparation failed and rollback was incomplete. Inspect the requested stage.') from None
            raise
    finally:
        if directory is not None:
            os.close(directory)
        os.close(parent)


def verify_stage_configs(bundle):
    """Validate generated configs against the private stage manifest, read-only."""
    try:
        with ExitStack() as stack:
            parent = absolute_directory(stack, bundle.parent)
            directory = safe_directory(stack, parent, bundle.name)
            names = set(os.listdir(directory))
            require(STAGE_CONFIG_MANIFEST in names, 'missing config manifest')
            record = read_json(private_file(directory, STAGE_CONFIG_MANIFEST, STAGE_MANIFEST_LIMIT))
            require(
                isinstance(record, dict) and record.keys() == {'version', 'files'}
                and type(record['version']) is int and record['version'] == 1,
                'invalid config manifest',
            )
            files = record['files']
            require(isinstance(files, dict) and files.keys() == set(STAGE_CONFIG_FILES),
                    'invalid config manifest files')
            for name in sorted(files):
                require(name in names, f'missing staged config: {name}')
                digest = files[name]
                require(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest),
                        'invalid config manifest digest')
                info, content = file_at(directory, name, STAGE_CONFIG_LIMIT)
                require(info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
                        f'unsafe staged config: {name}')
                require(sha256(content).hexdigest() == digest, f'staged config differs: {name}')
    except (OSError, ValueError, RecursionError):
        raise SetupError('Cannot verify staged configs against the manifest. '
                         'Review the stage and manifest before retrying.') from None


def verify_generated(bundle, outputs):
    for name, expected in outputs.items():
        kind, current = inspect(bundle, name, read=True)
        if kind != 'file' or current != expected:
            raise SetupError('Staged provider configs differ from the generated profile. Nothing was replaced.')


def manage_jobs(home, jobs, mode):
    try:
        return manage(home, jobs, mode)
    except (OSError, ValueError, RecursionError):
        raise SetupError('Cannot manage LaunchAgents. Check for unmanaged files, stage or backup drift, '
                         'or an interrupted transaction. See the setup guide for recovery.') from None


def check_health(bundle, port):
    kind, data = inspect(bundle, 'opencode.json', read=True)
    if kind != 'file' or len(data) > 10_000_000:
        raise SetupError('Health check requires a safe staged OpenCode config.')
    try:
        check(bundle / 'opencode.json', port)
    except CheckError as exc:
        raise SetupError(str(exc)) from None
    except (OSError, HTTPException, RecursionError, ValueError):
        raise SetupError('Cannot verify the local gateway roster. Check the staged config and service status.') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path.home(),
                        help='Home to inspect or manage (default: current home)')
    parser.add_argument('--gateway', type=Path, default=Path(__file__).absolute().parent,
                        help='Absolute gateway directory containing LaunchAgent templates')
    parser.add_argument('--profile', type=Path, help='Provider profile input JSON; optional in preview')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--prepare', type=Path, metavar='DESTINATION',
                       help='Write configs, plists and a manifest to a new private directory')
    modes.add_argument('--apply', action='store_true', help='Provision managed job files without loading them')
    modes.add_argument('--rollback', action='store_true', help='Roll back managed job files using the retained backup')
    modes.add_argument('--health', action='store_true', help='Check only the staged client and the local model roster')
    modes.add_argument('--prerequisites', action='store_true', help='Check runtime prerequisites and loopback port conflicts')
    parser.add_argument('--stage', type=Path, metavar='BUNDLE',
                        help='Prepared bundle to preview, apply or health-check')
    parser.add_argument('--port', type=int, help='Health check port (default: 4412; must match staged client)')
    parser.add_argument('--trial', action='store_true',
                        help='Acknowledge an existing installation and prepare only an isolated trial')
    parser.add_argument('--no-paid', action='store_true', help='Reject enabled paid routes')
    parser.add_argument('--recovery', action='store_true', help='Generate a recovery profile (requires --no-paid)')
    args = parser.parse_args()
    if args.trial and args.prepare is None:
        parser.error('--trial requires --prepare')
    if args.profile is None and (args.prepare is not None or args.no_paid or args.recovery):
        parser.error('--prepare and provider options require --profile')
    if args.stage is not None and (args.prepare is not None or args.rollback or args.prerequisites):
        parser.error('--stage cannot be combined with --prepare, --rollback or --prerequisites')
    if args.health and args.stage is None:
        parser.error('--health requires --stage')
    if args.port is not None and (not args.health or not 1 <= args.port <= 65535):
        parser.error('--port requires --health and a port from 1 to 65535')
    if args.profile is not None and (args.rollback or args.prerequisites or (args.apply and args.stage is None)):
        parser.error('--profile is not used in this mode')

    try:
        if args.rollback:
            print(json.dumps({'mode': 'rollback', 'managed_jobs': manage_jobs(args.home, None, 'rollback')}))
            return 0
        preflight = preview(args.home)
    except SetupError as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('Setup interrupted. Inspect the retained backup before retrying.', file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print('Cannot inventory home. Use an absolute, accessible directory without symlink traversal.',
              file=sys.stderr)
        return 1
    existing = (preflight['profile_status'] != 'fresh' or bool(preflight['retained_unverified'])
                or bool(preflight['managed_candidates']) or preflight['blocked'])
    overrides = [name for name in CLIENT_OVERRIDES if os.environ.get(name)]
    existing = existing or bool(overrides)
    report = {'mode': 'preview', 'installation': 'existing' if existing else 'fresh',
              'preflight': preflight, 'client_overrides': overrides}
    if existing:
        report['options'] = {
            'upgrade': 'Review the existing profile and migration preview before considering an upgrade.',
            'cleanup': 'Review inventory candidates and verify ownership before considering cleanup.',
            'trial': 'Use --trial with --prepare to write only to a new isolated stage.',
        }
        if args.prepare is not None and not args.trial:
            print(json.dumps(report, indent=2, sort_keys=True))
            print('Existing installation detected. Review the options or explicitly select --trial.', file=sys.stderr)
            return 1
    try:
        if args.prerequisites:
            findings, status = inspect_prerequisites(args.home, os.environ)
            report.update(mode='prerequisites', findings=findings)
            print(json.dumps(report, indent=2, sort_keys=True))
            return status
        if args.stage is not None:
            check_destination(args.home, args.stage)
            if not args.health:
                verify_stage_configs(args.stage)
                report['staged_configs'] = 'match stage manifest'
        if args.profile is not None:
            outputs, report['routing'] = generate_configs(args)
            if args.stage is not None:
                verify_generated(args.stage, outputs)
                report['staged_configs'] = 'match generated profile'
        if args.prepare is not None:
            report['launchagents'] = prepare(args.home, args.gateway, args.prepare, outputs)
            report['mode'] = 'prepared'
            report['note'] = 'Configs and LaunchAgents staged only; nothing installed or started.'
        elif args.health:
            check_health(args.stage, args.port if args.port is not None else 4412)
            report.update(mode='health', note='Staged client uses local-gateway/auto; loopback roster exposes '
                          'auto and work. No inference or live OpenCode/plugin verification performed.')
        elif (args.stage is not None or args.apply
              or inspect(args.home, 'Library/LaunchAgents/' + BACKUP)[0] != 'absent'):
            jobs = args.stage / 'LaunchAgents' if args.stage is not None else None
            mode = 'apply' if args.apply else 'preview'
            report['managed_jobs'] = manage_jobs(args.home, jobs, mode)
            report.update(mode=mode, note='LaunchAgent files only. No jobs loaded or configs installed.')
    except SetupError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError):
        print('Cannot complete setup. Check paths, ownership and permissions.', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('Setup interrupted. Inspect the stage or retained backup before retrying.', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
