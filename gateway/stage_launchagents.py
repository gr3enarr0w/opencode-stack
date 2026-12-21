#!/usr/bin/env python3
"""Render LaunchAgent templates into a new staging directory; never install them."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import stat
import sys
from xml.parsers.expat import ExpatError

from install_inventory import open_home

MARKER = '__OPENCODE_STACK_GATEWAY__'


def verify_access(fd, name):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ValueError(f'unsafe ownership or write permissions on {name}')
    return info


def verify_existing(destination, rendered):
    directory = open_home(destination)
    try:
        verify_access(directory, destination)
        if set(os.listdir(directory)) != set(rendered):
            raise ValueError('existing stage has missing or extra files')
        for name, expected in rendered.items():
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f'expected regular staged file {name}')
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, 'rb') as source:
                opened = verify_access(fd, name)
                if not os.path.samestat(info, opened):
                    raise ValueError(f'staged file changed during verification at {name}')
                if source.read(len(expected) + 1) != expected:
                    raise ValueError(f'existing stage differs at {name}')
    finally:
        os.close(directory)


def write_new(directory, name, content, created):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    try:
        created.append((directory, name, os.fstat(fd)))
        output = os.fdopen(fd, 'wb')
    except BaseException:
        os.close(fd)
        raise
    with output:
        output.write(content)


def stage(gateway, destination, *, reuse_matching=False, check=False, record_ownership=False):
    if record_ownership and (check or reuse_matching):
        raise ValueError('recording ownership requires fresh staging')
    if not gateway.is_absolute() or '..' in gateway.parts or not gateway.is_dir():
        raise ValueError('gateway must be an existing absolute directory without parent traversal')
    if not destination.is_absolute() or '..' in destination.parts:
        raise ValueError('destination must be absolute without parent traversal')
    # Refuse symlinks in every component, including ancestors.
    gateway_fd = open_home(gateway)
    os.close(gateway_fd)
    parent_fd = open_home(destination.parent)
    os.close(parent_fd)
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
    parent_fd = open_home(destination.parent)
    stage_fd = None
    created = []
    try:
        if check or reuse_matching:
            try:
                os.stat(destination.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                if check:
                    return len(rendered)
            else:
                verify_existing(destination, rendered)
                return len(rendered)
        if record_ownership:
            # Don't attest to entries in a parent other users can modify.
            verify_access(parent_fd, destination.parent)
            manifest = {'jobs': {name: sha256(content).hexdigest()
                                 for name, content in rendered.items()}}
            record = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode('utf-8')
        os.mkdir(destination.name, mode=0o700, dir_fd=parent_fd)
        stage_fd = os.open(destination.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            for name, content in rendered.items():
                write_new(stage_fd, name, content, created)
            if record_ownership:
                write_new(parent_fd, destination.name + '.ownership.json', record, created)
        except BaseException:
            # Roll back only entries that still denote the inodes we created.
            for directory, name, info in reversed(created):
                try:
                    current_file = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if os.path.samestat(current_file, info):
                        os.unlink(name, dir_fd=directory)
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
        os.close(parent_fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gateway', required=True, type=Path)
    parser.add_argument('--destination', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Validate templates and any existing stage without writing')
    mode.add_argument('--reuse-matching', action='store_true', help='Accept an unchanged stage without rewriting it')
    mode.add_argument('--record-ownership', action='store_true',
                      help='Write a private sibling <destination>.ownership.json for a fresh stage')
    args = parser.parse_args()
    try:
        count = stage(args.gateway, args.destination, reuse_matching=args.reuse_matching,
                      check=args.check, record_ownership=args.record_ownership)
    except (OSError, ValueError, plistlib.InvalidFileException, ExpatError) as exc:
        print(f'Cannot stage LaunchAgents: {exc}', file=sys.stderr)
        return 1
    if args.check:
        print(f'Validated {count} templates for {args.destination}.')
    else:
        print(f'{count} LaunchAgents ready in {args.destination}. None installed or started.')
    return 0

if __name__ == '__main__':
    sys.exit(main())
