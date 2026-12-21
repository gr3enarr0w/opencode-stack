#!/usr/bin/env python3
"""Preview macOS setup or explicitly prepare a private, inactive stage."""

import argparse
import json
import os
from pathlib import Path
import plistlib
import sys
from xml.parsers.expat import ExpatError

# Running the CLI must not create bytecode caches in the gateway checkout.
if __name__ == '__main__':
    sys.dont_write_bytecode = True

from install_inventory import PATHS, inspect, open_home
from preview_install import preview
from provider_profiles import generate
from stage_launchagents import stage, verify_access, write_new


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
        raise SetupError('--prepare requires an absolute, new staging path without parent traversal.')
    # Compare canonical parents so macOS aliases such as /var cannot hide overlap.
    target = destination.parent.resolve(strict=True) / destination.name
    home = home.resolve(strict=True)
    for entry in (*PATHS, '.config/opencode', 'Library/LaunchAgents'):
        live = home / entry
        if target == live or live in target.parents or target in live.parents:
            raise SetupError('Choose a staging path outside known installation paths.')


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
            try:
                return stage(gateway, destination / 'LaunchAgents')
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path.home(), help='Home to inventory (default: current home)')
    parser.add_argument('--gateway', type=Path, default=Path(__file__).absolute().parent,
                        help='Absolute gateway directory containing LaunchAgent templates')
    parser.add_argument('--profile', type=Path, help='Provider profile input JSON; optional in preview')
    parser.add_argument('--prepare', type=Path, metavar='DESTINATION',
                        help='Write configs and plists to a new private directory; never install them')
    parser.add_argument('--trial', action='store_true',
                        help='Acknowledge an existing installation and prepare only an isolated trial')
    parser.add_argument('--no-paid', action='store_true', help='Reject enabled paid routes')
    parser.add_argument('--recovery', action='store_true', help='Generate a recovery profile (requires --no-paid)')
    args = parser.parse_args()
    if args.trial and args.prepare is None:
        parser.error('--trial requires --prepare')
    if args.profile is None and (args.prepare is not None or args.no_paid or args.recovery):
        parser.error('--prepare and provider options require --profile')

    try:
        preflight = preview(args.home)
    except (OSError, ValueError):
        print('Cannot inventory home. Use an absolute, accessible directory without symlink traversal.',
              file=sys.stderr)
        return 1
    existing = (preflight['profile_status'] != 'fresh' or bool(preflight['retained_unverified'])
                or bool(preflight['managed_candidates']))
    report = {'mode': 'preview', 'installation': 'existing' if existing else 'fresh', 'preflight': preflight}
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
        if args.profile is not None:
            outputs, report['routing'] = generate_configs(args)
        if args.prepare is not None:
            report['launchagents'] = prepare(args.home, args.gateway, args.prepare, outputs)
            report['mode'] = 'prepared'
            report['note'] = 'Configs and LaunchAgents staged only; nothing installed or started.'
    except SetupError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError):
        print('Cannot prepare stage. Check the new path and its parent ownership and permissions.', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('Setup interrupted.', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
