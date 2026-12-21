#!/usr/bin/env python3
"""Render LaunchAgent templates into a new staging directory; never install them."""
import argparse
import os
from pathlib import Path
import plistlib
import sys
from xml.parsers.expat import ExpatError

MARKER = '__OPENCODE_STACK_GATEWAY__'


def stage(gateway, destination):
    if not gateway.is_absolute() or '..' in gateway.parts or not gateway.is_dir():
        raise ValueError('gateway must be an existing absolute directory without parent traversal')
    if not destination.is_absolute() or '..' in destination.parts:
        raise ValueError('destination must be absolute without parent traversal')
    if gateway.is_symlink() or destination.parent.is_symlink():
        raise ValueError('refusing linked gateway or staging parent')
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
        rendered[template.name] = plistlib.dumps(data)
    destination.mkdir(mode=0o700)
    for name, content in rendered.items():
        fd = os.open(destination / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as output:
            output.write(content)
    return len(rendered)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gateway', required=True, type=Path)
    parser.add_argument('--destination', required=True, type=Path)
    args = parser.parse_args()
    try:
        count = stage(args.gateway, args.destination)
    except (OSError, ValueError, plistlib.InvalidFileException, ExpatError) as exc:
        print(f'Cannot stage LaunchAgents: {exc}', file=sys.stderr)
        return 1
    print(f'Staged {count} LaunchAgents in {args.destination}; none installed or started.')
    return 0

if __name__ == '__main__':
    sys.exit(main())
