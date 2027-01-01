"""Explicit, host-bound SSH configuration for the installer journal route."""

from pathlib import Path
import re
import stat

import ssh_stage


class BindingError(ValueError):
    pass


class RemoteManagerBinding:
    """Identity only; accidental local service-manager calls fail closed."""

    def __init__(self, runner):
        self.ssh_runner = runner
        self.ssh_destination = runner.destination
        self.effective_port = runner.port or 22


def bind(path, plan, journal, runner_factory=ssh_stage.SSHRunner):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise BindingError('SSH binding must be an absolute path without parent traversal.')
    config = journal._load_cli_json(path, journal.JOURNAL_LIMIT, 'SSH binding')
    if not isinstance(config, dict) or set(config) - {
            'host', 'placement_host', 'destination', 'port', 'known_hosts', 'remote_root', 'expected_hostname'}:
        raise BindingError('Invalid SSH binding fields.')
    host = config.get('host')
    if not isinstance(host, str) or host not in plan.get('hosts', {}):
        raise BindingError('SSH binding host is not in the release plan.')
    known = config.get('known_hosts')
    if not isinstance(known, str) or not Path(known).is_absolute() or '..' in Path(known).parts:
        raise BindingError('SSH binding requires an absolute known_hosts file.')
    try:
        if not stat.S_ISREG(Path(known).lstat().st_mode):
            raise BindingError('SSH known_hosts must be a regular file.')
    except OSError:
        raise BindingError('SSH known_hosts file is unreadable.') from None
    expected = config.get('expected_hostname')
    if not isinstance(expected, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', expected):
        raise BindingError('SSH binding requires an expected hostname.')
    ssh_stage._validate_remote_root(config.get('remote_root'))
    runner = runner_factory(config.get('destination'), port=config.get('port'), known_hosts=known)
    return host, config, runner


def attach(hosts, host, config, runner):
    runtime = hosts.get(host)
    if not isinstance(runtime, dict) or runtime.get('kind') != 'linux_services':
        raise BindingError('SSH binding must select a Linux runtime.')
    placement_host = config.get('placement_host', host)
    placement_hosts = runtime['placement'].get('hosts', [])
    matches = [item for item in placement_hosts if isinstance(item, dict)
               and item.get('id') == placement_host and item.get('kind') == 'remote']
    address = runner.destination.rsplit('@', 1)[-1].strip('[]').lower().rstrip('.')
    if (len(matches) != 1 or not isinstance(matches[0].get('address'), str)
            or matches[0]['address'].lower().rstrip('.') != address):
        raise BindingError('SSH destination does not match the selected placement host.')
    runtime['ssh'] = {
        'plan': runtime['placement'], 'destination': runner.destination,
        'remote_root': config['remote_root'], 'host': placement_host,
        'port': runner.port, 'known_hosts': config['known_hosts'],
        'expected_hostname': config['expected_hostname'], 'runner': runner,
    }
    try:
        import remote_linux_runtime
    except ImportError:
        raise BindingError('The remote Linux lifecycle is unavailable.') from None
    runtime['remote_lifecycle'] = remote_linux_runtime.make_lifecycle(runtime)
    if not callable(runtime['remote_lifecycle']):
        raise BindingError('The remote Linux lifecycle is invalid.')
