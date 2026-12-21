"""Verify filesystem changes in disposable, isolated checkouts."""

import hashlib
import os
import stat
from pathlib import Path


def snapshot(root):
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("expected a disposable checkout")

    def unreadable(error):
        raise error

    result = {}
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=unreadable):
        base = Path(directory)
        for name in dirs + files:
            path = base / name
            if path.is_symlink():
                raise ValueError(f"symlink: {path.relative_to(root)}")
        for name in files:
            path = base / name
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"not an independent regular file: {path.relative_to(root)}")
            result[path.relative_to(root).as_posix()] = (
                hashlib.sha256(path.read_bytes()).hexdigest(),
                stat.S_IMODE(info.st_mode),
            )
    return result


def verify_changes(before, after, expected):
    if not expected:
        raise ValueError("expected at least one concrete change")
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    if changed != set(expected):
        raise ValueError("unexpected changed files")
    for path, content in expected.items():
        if path not in after or (path in before and before[path][1] != after[path][1]):
            raise ValueError(f"deletion or mode change: {path}")
        if path not in before and after[path][1] & 0o7111:
            raise ValueError(f"unexpected executable or special mode: {path}")
        if after[path][0] != hashlib.sha256(content).hexdigest():
            raise ValueError(f"wrong content: {path}")


def verify_parent_calls(calls, role, readable):
    if not isinstance(calls, list) or not calls:
        raise ValueError("Expected a nonempty list of tool parts")

    for index, part in enumerate(calls):
        tool, key = ("subagent", "agent") if index == 0 else ("read", "path")
        if not isinstance(part, dict) or part.get("tool") != tool:
            raise ValueError(f"Expected {tool} tool part at index {index}")

        state = part.get("state")
        if not isinstance(state, dict) or state.get("status") != "completed":
            raise ValueError(f"Expected completed state at index {index}")

        args = state.get("input")
        value = args.get(key) if isinstance(args, dict) else None
        if not isinstance(value, str) or not (value == role if index == 0 else value in readable):
            raise ValueError(f"Invalid {key} at index {index}")
