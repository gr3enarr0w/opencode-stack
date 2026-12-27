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
import subprocess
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
import service_lifecycle
import setup_service


CLIENT_OVERRIDES = ('OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT', 'XDG_CONFIG_HOME')
STAGE_CONFIG_FILES = ('litellm.json', 'opencode.json')
STAGE_CONFIG_MANIFEST = 'configs.ownership.json'
STAGE_CONFIG_LIMIT = 10_000_000
STAGE_MANIFEST_LIMIT = 1_000_000
TRIAL_SCRIPT = Path(__file__).with_name('trial.py')
TRIAL_COMMANDS = {
    'preflight': 'python3 gateway/trial.py --preflight',
    'launch': 'python3 gateway/trial.py',
    'continue': 'python3 gateway/trial.py --continue',
    'discard': 'python3 gateway/trial.py --discard',
    'adopt': 'python3 gateway/trial.py --adopt',
    'rollback_adoption': 'python3 gateway/trial.py --rollback-adoption',
}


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
            lead_policy=data.get('lead_policy'),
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
                return setup_service.stage_wired(
                    gateway, destination / 'LaunchAgents', setup_service.wrapper_path(home)
                )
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


def lifecycle_handoff(preflight):
    """Describe safe lifecycle handoff without running launchctl or trial commands."""
    jobs = preflight['managed_launchagents']
    journal = preflight['managed_lifecycle']
    status = journal['status']
    active = bool(journal['active'])
    pending = list(journal['pending'])
    managed = jobs['status']
    next_steps = []
    manual = False
    allow_rollback = False
    if status in ('drift', 'unverified'):
        manual = True
        message = ('Cannot verify the managed service lifecycle state. Inspect launchd registrations, '
                   'the retained backup and lifecycle journal manually; setup will not change them.')
    elif status == 'interrupted':
        message = ('A service lifecycle operation was interrupted. Preview and apply recover before '
                   'any other lifecycle action.')
        next_steps.append({
            'preview': 'python3 gateway/service_lifecycle.py recover',
            'apply': 'python3 gateway/service_lifecycle.py recover --apply',
            'reason': 'restore registrations to the state recorded before the interrupted operation',
        })
    elif status == 'valid':
        if managed == 'rolled-back' and not active and not pending:
            message = ('The managed batch was already uninstalled; archive its retained backup and '
                       'lifecycle journal before provisioning a new batch.')
        elif active:
            message = ('Managed jobs are registered with launchd. Use service_lifecycle.py to roll '
                       'back registrations or uninstall the verified batch; setup rollback is refused.')
            next_steps.extend([
                {
                    'preview': 'python3 gateway/service_lifecycle.py rollback',
                    'apply': 'python3 gateway/service_lifecycle.py rollback --apply',
                    'reason': 'boot out the managed jobs and leave their verified plist files in place',
                },
                {
                    'preview': 'python3 gateway/service_lifecycle.py uninstall',
                    'apply': 'python3 gateway/service_lifecycle.py uninstall --apply',
                    'reason': 'boot out the managed jobs and remove only their verified plist files',
                },
            ])
        else:
            message = ('The managed batch has a valid lifecycle journal with inactive registrations. '
                       'Preview activate to load it again or uninstall to remove verified files.')
            next_steps.extend([
                {
                    'preview': 'python3 gateway/service_lifecycle.py activate',
                    'apply': 'python3 gateway/service_lifecycle.py activate --apply',
                    'reason': 'bootstrap the verified managed batch into the logged-in GUI domain',
                },
                {
                    'preview': 'python3 gateway/service_lifecycle.py uninstall',
                    'apply': 'python3 gateway/service_lifecycle.py uninstall --apply',
                    'reason': 'boot out any registrations and remove verified managed plist files',
                },
            ])
    elif managed == 'applied':
        allow_rollback = True
        message = ('Managed job files are provisioned but not registered with launchd. Preview and '
                   'apply activation through service_lifecycle.py; setup never calls launchctl.')
        next_steps.append({
            'preview': 'python3 gateway/service_lifecycle.py activate',
            'apply': 'python3 gateway/service_lifecycle.py activate --apply',
            'reason': 'bootstrap the verified managed batch into the logged-in GUI domain',
        })
    elif managed == 'ready':
        allow_rollback = True
        message = ('A retained managed backup is ready without verified live files. Finish managed '
                   'provisioning or roll back before considering lifecycle activation.')
    elif managed == 'interrupted':
        allow_rollback = True
        message = ('Managed provisioning was interrupted. Preview the retained batch and rerun setup '
                   'apply to finish or setup rollback to remove verified live files; lifecycle '
                   'activation is not ready.')
    elif managed in ('drift', 'unverified'):
        allow_rollback = True
        manual = True
        message = ('Managed LaunchAgent files or their backup cannot be verified. Inspect them '
                   'manually before lifecycle activation or setup rollback.')
    elif managed == 'rolled-back':
        allow_rollback = True
        message = ('The managed batch was rolled back; archive its retained backup before '
                   'provisioning a new batch.')
    else:
        allow_rollback = True
        message = ('No managed LaunchAgent batch is provisioned. Apply a verified stage before '
                   'requesting lifecycle activation.')
    return {
        'status': status,
        'active': active,
        'pending': pending,
        'managed_jobs': managed,
        'manual_review': manual,
        'setup_rollback_allowed': allow_rollback,
        'next': next_steps,
        'message': message,
    }


def rollback_refusal(preflight):
    handoff = lifecycle_handoff(preflight)
    if handoff['setup_rollback_allowed']:
        return None
    if handoff['status'] == 'valid':
        if handoff['active']:
            return ('Managed LaunchAgents are registered with launchd. Preview and use '
                    'gateway/service_lifecycle.py uninstall (or rollback) instead of setup rollback; '
                    'nothing was changed.')
        if handoff['managed_jobs'] == 'rolled-back':
            return ('Managed LaunchAgents were already uninstalled. Archive the retained backup and '
                    'lifecycle journal before provisioning a new batch; nothing was changed.')
        return ('Managed LaunchAgents use the service lifecycle journal. Preview and use '
                'gateway/service_lifecycle.py uninstall to remove verified files; nothing was changed.')
    if handoff['status'] == 'interrupted':
        return ('Service lifecycle operation is interrupted. Preview and run '
                'gateway/service_lifecycle.py recover before rolling back files; nothing was changed.')
    return ('Cannot verify the managed service lifecycle journal. Inspect launchd registrations and '
            'retained files manually; nothing was changed.')


def trial_handoff(home):
    external = bool(os.environ.get('OPENCODE_TRIAL_GATEWAY_URL'))
    result = {
        'gateway_mode': 'external' if external else 'managed',
        'required_environment': (
            ['OPENCODE_TRIAL_GATEWAY_URL', 'OPENCODE_TRIAL_GATEWAY_KEY']
            if external else []
        ),
        'commands': TRIAL_COMMANDS,
        'note': ('The trial keeps separate client paths and uses either a disposable managed '
                 'gateway or a dedicated, already-running loopback gateway. Setup does not start '
                 'a gateway, launch a trial, import ordinary configuration, credentials, '
                 'sessions, grants, plugins, or memory, or print credential values. Managed '
                 'trials use a private profile from OPENCODE_TRIAL_PROFILE when set, or a '
                 'default loopback-only profile discovered from an installed local Ollama '
                 'chat model that supports tools through fixed loopback /api/tags and '
                 '/api/show only; no models are downloaded. Managed trials reuse the '
                 "launcher's automatic LiteLLM and OpenCode binary discovery."),
    }
    try:
        completed = subprocess.run(
            [sys.executable, '-B', str(TRIAL_SCRIPT), '--home', str(home), '--preflight'],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        result.update(
            state='unavailable',
            message=('Cannot inspect trial state with gateway/trial.py --preflight. Run it '
                     'separately before launching; setup changed nothing.'),
        )
        return result
    if completed.returncode != 0:
        result.update(
            state='unverified',
            message=('Trial preflight refused the configured endpoint or found conflicting trial '
                     'state. Resolve it with gateway/trial.py --preflight before launching; setup '
                     'changed nothing.'),
        )
        return result
    try:
        report = json.loads(completed.stdout)
        if not isinstance(report, dict) or report.get('mode') != 'preflight':
            raise ValueError('unexpected trial report')
        state = report['trial_state']
        if state not in ('fresh', 'existing', 'staging'):
            raise ValueError('unexpected trial state')
        mode = report.get('gateway_mode', 'external' if external else 'managed')
        if mode not in ('managed', 'external'):
            raise ValueError('unexpected trial gateway mode')
        key = report.get('gateway_key')
        if (mode == 'managed' and key != 'managed') or (
                mode == 'external' and key not in ('present', 'missing')):
            raise ValueError('unexpected trial gateway key state')
        profile = report.get('gateway_profile')
        if mode == 'managed' and profile not in ('present', 'default'):
            raise ValueError('unexpected trial profile state')
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        result.update(
            state='unavailable',
            message=('Trial preflight returned an unrecognized report. Inspect it separately with '
                     'gateway/trial.py --preflight; setup changed nothing.'),
        )
        return result
    result['state'] = state
    result['gateway_mode'] = mode
    result['gateway_key'] = key
    if mode == 'managed':
        result['gateway_profile'] = profile
        result['required_environment'] = (
            ['OPENCODE_TRIAL_PROFILE'] if profile == 'present' else []
        )
    else:
        result['required_environment'] = ['OPENCODE_TRIAL_GATEWAY_URL', 'OPENCODE_TRIAL_GATEWAY_KEY']
    staging = report.get('verified_interrupted_staging')
    if (isinstance(staging, list) and all(isinstance(name, str) for name in staging)):
        result['verified_interrupted_staging'] = sorted(staging)
    if isinstance(report.get('isolation'), dict):
        result['isolation'] = report['isolation']
    if state == 'fresh':
        if mode == 'managed' and profile == 'default':
            result['message'] = (
                'No trial exists yet. Managed trials start a disposable local gateway with a '
                'default provider profile discovered from an installed local Ollama chat model '
                'that supports tools through fixed loopback /api/tags and /api/show only; no '
                'models are downloaded and launch fails before writing trial state if none is '
                'suitable. No explicit profile, personal credentials, or manual binary discovery '
                'is required when the launcher finds LiteLLM and OpenCode. Set '
                'OPENCODE_TRIAL_PROFILE privately to use your own provider profile instead; '
                'setup does not import ordinary settings or credentials.')
        elif mode == 'managed':
            result['message'] = (
                'A private managed trial profile is configured and no trial exists yet. Launch '
                'from a fresh process with referenced provider credentials in the environment; '
                'the launcher creates a disposable local gateway and reuses existing LiteLLM and '
                'OpenCode binary discovery. Discovery is skipped for an explicit profile. Setup '
                'does not import ordinary settings or credentials.')
        elif key == 'missing':
            result['message'] = (
                'The configured trial endpoint is valid and no trial exists yet. Set '
                'OPENCODE_TRIAL_GATEWAY_KEY privately before launching; setup does not import '
                'ordinary settings or credentials.')
        else:
            result['message'] = (
                'The configured trial endpoint is valid and no trial exists yet. Launch from a '
                'fresh process with the required environment; setup does not import ordinary '
                'settings or credentials.')
    elif state == 'existing':
        result['message'] = (
            ('A verified managed trial exists.' if mode == 'managed'
             else 'A verified trial exists for this endpoint.')
            + ' Continue, discard, adopt, or roll back adoption with the explicit trial '
            'commands; none were run.'
        )
    else:
        result['message'] = (
            'Verified interrupted trial staging exists and the next launcher or discard '
            'will clear it. Review the trial preflight before continuing.'
        )
    return result


def build_handoff(home):
    try:
        state = preview(home)
    except (OSError, ValueError, RecursionError):
        return {
            'error': ('Cannot inspect lifecycle and trial handoff state. Review both commands '
                      'manually; nothing was changed by this inspection.'),
        }
    return {
        'note': ('Read-only handoff only; no lifecycle registration, service activation, trial '
                 'launch, adoption, or discard was performed.'),
        'service_inputs': setup_service.inspect_inputs(home),
        'lifecycle': lifecycle_handoff(state),
        'trial': trial_handoff(home),
    }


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


def manage_service_inputs(home, gateway, profile, apply):
    try:
        return setup_service.provision_inputs(home, gateway, profile, apply)
    except setup_service.ServiceError as exc:
        raise SetupError(str(exc)) from None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise SetupError('Cannot provision private launchd inputs. Check paths, ownership, '
                         'permissions and the provider profile.') from None


def rollback_service_inputs(home, apply):
    try:
        return setup_service.rollback_inputs(home, apply)
    except setup_service.ServiceError as exc:
        raise SetupError(str(exc)) from None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise SetupError('Cannot roll back private launchd inputs. Inspect their paths and '
                         'ownership before retrying.') from None


def activate_setup(home, apply):
    if sys.platform != 'darwin' or os.getuid() != os.geteuid() or os.getuid() == 0:
        raise SetupError('Service activation requires macOS and the unprivileged account that owns '
                         'the logged-in GUI session.')
    launchctl = service_lifecycle.Launchctl(('/bin/launchctl',), os.getuid())
    try:
        return setup_service.activate(home, launchctl, apply)
    except setup_service.ServiceError as exc:
        raise SetupError(str(exc)) from None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise SetupError('Cannot activate managed LaunchAgents. Check private inputs, retained '
                         'files and launchd state before retrying.') from None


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
    modes.add_argument('--rollback', action='store_true', help='Roll back managed job files using the retained backup')
    modes.add_argument('--health', action='store_true', help='Check only the staged client and the local model roster')
    modes.add_argument('--prerequisites', action='store_true', help='Check runtime prerequisites and loopback port conflicts')
    modes.add_argument('--provision-service', action='store_true',
                       help='Preview or apply the private provider profile and LiteLLM wrapper')
    modes.add_argument('--rollback-service', action='store_true',
                       help='Preview or apply removal of managed private service inputs')
    modes.add_argument('--activate', action='store_true',
                       help='Preview or apply activation through the managed service lifecycle')
    parser.add_argument('--apply', action='store_true',
                        help='Provision managed job files, or confirm private input or activation previews')
    parser.add_argument('--stage', type=Path, metavar='BUNDLE',
                        help='Prepared bundle to preview, apply or health-check')
    parser.add_argument('--port', type=int, help='Health check port (default: 4412; must match staged client)')
    parser.add_argument('--trial', action='store_true',
                        help='Acknowledge an existing installation and prepare only an isolated trial')
    parser.add_argument('--no-paid', action='store_true', help='Reject enabled paid routes')
    parser.add_argument('--recovery', action='store_true', help='Generate a recovery profile (requires --no-paid)')
    args = parser.parse_args()
    service_mode = args.provision_service or args.rollback_service or args.activate
    if args.apply and (args.prepare is not None or args.rollback or args.health
                       or args.prerequisites):
        parser.error('--apply cannot be combined with this mode')
    if args.trial and args.prepare is None:
        parser.error('--trial requires --prepare')
    if args.provision_service and args.profile is None:
        parser.error('--provision-service requires --profile')
    if args.profile is None and (args.prepare is not None or args.no_paid or args.recovery):
        parser.error('--prepare and provider options require --profile')
    if args.stage is not None and (args.prepare is not None or args.rollback or args.prerequisites
                                   or service_mode):
        parser.error('--stage cannot be combined with this mode')
    if args.health and args.stage is None:
        parser.error('--health requires --stage')
    if args.port is not None and (not args.health or not 1 <= args.port <= 65535):
        parser.error('--port requires --health and a port from 1 to 65535')
    if args.profile is not None and (args.rollback or args.prerequisites or args.rollback_service
                                     or args.activate
                                     or (args.apply and args.stage is None
                                         and not args.provision_service)):
        parser.error('--profile is not used in this mode')

    try:
        if args.rollback:
            preflight = preview(args.home)
            refusal = rollback_refusal(preflight)
            if refusal is not None:
                raise SetupError(refusal)
            report = {'mode': 'rollback',
                      'managed_jobs': manage_jobs(args.home, None, 'rollback')}
            report['handoff'] = build_handoff(args.home)
            print(json.dumps(report, indent=2, sort_keys=True))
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
            report['handoff'] = build_handoff(args.home)
            print(json.dumps(report, indent=2, sort_keys=True))
            print('Existing installation detected. Review the options or explicitly select --trial.', file=sys.stderr)
            return 1
    try:
        if args.provision_service:
            report.update(mode='provision-service', action='apply' if args.apply else 'preview')
            report['service_inputs'] = manage_service_inputs(
                args.home, args.gateway, args.profile, args.apply
            )
            report['handoff'] = build_handoff(args.home)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if args.rollback_service:
            report.update(mode='rollback-service', action='apply' if args.apply else 'preview')
            report['service_inputs'] = rollback_service_inputs(args.home, args.apply)
            report['handoff'] = build_handoff(args.home)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if args.activate:
            report.update(mode='activate', action='apply' if args.apply else 'preview')
            report['activation'] = activate_setup(args.home, args.apply)
            report['handoff'] = build_handoff(args.home)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if args.prerequisites:
            findings, status = inspect_prerequisites(args.home, os.environ)
            report.update(mode='prerequisites', findings=findings)
            report['handoff'] = build_handoff(args.home)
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
    report['handoff'] = build_handoff(args.home)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
