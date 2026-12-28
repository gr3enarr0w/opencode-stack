#!/usr/bin/env python3
"""Preview known installation resources without changing them."""
import argparse
import json
from pathlib import Path
import sys

from install_inventory import (
    MANAGED_JOBS_BACKUP,
    MIGRATION_BACKUP,
    MIGRATION_LOCK,
    SERVICE_JOURNAL,
    inventory,
)
from managed_jobs import inspect_batch
from service_lifecycle import inspect_lifecycle


def preview(home):
    report = inventory(home)
    status = report['profile_status']
    unsafe = status in ('drift', 'interrupted', 'invalid_backup', 'unverified')
    target = '.config/opencode/opencode.json'
    managed = [target] if status == 'managed' else []
    launchagents = inspect_batch(home)
    if launchagents['status'] in ('drift', 'unverified', 'ready', 'interrupted'):
        unsafe = True
    if launchagents['status'] == 'applied':
        managed.extend('Library/LaunchAgents/' + name for name in launchagents['live_jobs'])
    lifecycle = inspect_lifecycle(home)
    if lifecycle['status'] in ('drift', 'unverified', 'interrupted'):
        unsafe = True
    records = {MANAGED_JOBS_BACKUP, MIGRATION_BACKUP, MIGRATION_LOCK, SERVICE_JOURNAL}
    retained = [entry for entry in report['paths']
                if entry['kind'] != 'absent' and entry['path'] not in managed
                and entry['path'] not in records]
    return {'profile_status': status, 'managed_candidates': managed, 'retained_unverified': retained,
            'managed_launchagents': launchagents, 'managed_lifecycle': lifecycle, 'blocked': unsafe,
            'note': 'Preview only; ownership of other paths is not established. No changes are made.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = preview(args.home)
    except (OSError, ValueError):
        parser.error('--home must be an absolute, accessible directory without symlink traversal')
    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if result['blocked'] else 0

if __name__ == '__main__':
    sys.exit(main())
