#!/usr/bin/env python3
"""Read-only, conservative inventory of known installation paths."""

import argparse
import base64
import binascii
import json
import os
import re
import stat
from pathlib import Path

BINARIES = [
    ".local/bin/opencode",
    ".opencode/bin/opencode",
    ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode",
]
MANAGED_JOBS_BACKUP = "Library/LaunchAgents/.opencode-stack-managed-jobs"
SERVICE_JOURNAL = "Library/LaunchAgents/.opencode-stack-service-lifecycle.json"
MIGRATION_BACKUP = ".config/opencode/.opencode-stack-migration.json"
MIGRATION_LOCK = ".config/opencode/.opencode-stack-migration.lock"
PATHS = (
    BINARIES
    + [
        ".config/opencode/opencode.json",
        ".config/opencode/opencode.jsonc",
        MIGRATION_BACKUP,
        MIGRATION_LOCK,
        ".config/rex/gateway",
        ".config/rex/gateway/runtime",
        ".config/rex/gateway-private",
        ".local/bin/engram",
        ".local/state/opencode",
    ]
    + [
        "Library/LaunchAgents/local.opencodestack." + name + ".plist"
        for name in ("broker", "catalog", "cli-update", "laya", "litellm", "model-discovery", "postgres")
    ]
    + [MANAGED_JOBS_BACKUP, SERVICE_JOURNAL]
)


def validate_backup(record):
    if type(record) is not dict or record.keys() != {"existed", "profile", "before", "after"}:
        raise ValueError("Invalid backup fields")

    existed, profile = record["existed"], record["profile"]
    if type(existed) is not bool:
        raise ValueError("Invalid existed flag")
    if type(profile) is not str or not re.fullmatch(r"[0-9a-f]{64}", profile):
        raise ValueError("Invalid profile digest")

    def decode(key):
        value = record[key]
        if type(value) is not str or not value.isascii():
            raise ValueError(f"Invalid {key} encoding")
        try:
            data = base64.b64decode(value, validate=True)
        except binascii.Error:
            raise ValueError(f"Invalid {key} encoding") from None
        if base64.b64encode(data).decode("ascii") != value:
            raise ValueError(f"Noncanonical {key} encoding")
        return data

    before = decode("before")
    if not existed and before:
        raise ValueError("Backup contains prior data for a nonexistent file")
    after = decode("after")
    for data in (before, after) if existed else (after,):
        if not isinstance(json.loads(data), dict):
            raise ValueError("Migration snapshots must contain JSON objects")
    return (before if existed else None), after


def open_home(home):
    if not home.is_absolute() or ".." in home.parts:
        raise ValueError("expected an absolute home without parent traversal")
    # macOS supplies temporary homes beneath the system aliases /var and /tmp.
    parts = home.parts[1:]
    if len(parts) > 1 and parts[0] in ("var", "tmp") and Path("/" + parts[0]).is_symlink():
        parts = ("private", *parts)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError:
        os.close(fd)
        raise


def inspect(home, rel, read=False):
    """Walk using directory descriptors and refuse symlinks at every component."""
    fd = open_home(home)
    try:
        parts = rel.split("/")
        for index, part in enumerate(parts):
            try:
                mode = os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode
                if stat.S_ISLNK(mode):
                    return "symlink", None
                if index == len(parts) - 1 and not (read and stat.S_ISREG(mode)):
                    return (
                        "directory" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "other"
                    ), None
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if index < len(parts) - 1:
                    flags |= os.O_DIRECTORY
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                return "absent", None
            except OSError:
                return "inaccessible", None
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        mode = info.st_mode
        if read and (info.st_uid != os.geteuid() or mode & (stat.S_IWGRP | stat.S_IWOTH)):
            return "untrusted", None
        if read and stat.S_ISREG(mode) and info.st_nlink != 1:
            return "hardlink", None
        kind = "directory" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "other"
        if read and kind == "file":
            with os.fdopen(os.dup(fd), "rb") as stream:
                return kind, stream.read(10_000_001)
        return kind, None
    finally:
        os.close(fd)


def kind(home, rel):
    return inspect(home, rel)[0]


def inventory(home):
    entries = [{"path": p, "kind": kind(home, p)} for p in sorted(PATHS)]
    kinds = {x["path"]: x["kind"] for x in entries}
    target = ".config/opencode/opencode.json"
    backup = MIGRATION_BACKUP
    status = (
        "untracked"
        if kinds[target] != "absent" or kinds[".config/opencode/opencode.jsonc"] != "absent"
        else "fresh"
    )
    if kinds[backup] == "file" and kinds[target] in ("file", "absent"):
        try:
            backup_kind, backup_data = inspect(home, backup, read=True)
            target_kind, current = inspect(home, target, read=True)
            if (
                backup_kind != "file"
                or target_kind not in ("file", "absent")
                or len(backup_data) > 10_000_000
            ):
                raise OSError("Cannot verify migration files")
            record = json.loads(backup_data)
            before, after = validate_backup(record)
            if current is not None and len(current) > 10_000_000:
                status = "unverified"
            else:
                status = (
                    "managed" if current == after else "interrupted" if current == before else "drift"
                )
        except OSError:
            status = "unverified"
        except (ValueError, KeyError, TypeError, RecursionError):
            status = "invalid_backup"
    elif kinds[backup] != "absent":
        status = "unverified"
    actions = {
        "fresh": "No migration backup found; review any existing installation before changes.",
        "untracked": "Review the existing configuration; ownership is not established.",
        "managed": "Review the migration backup before considering rollback.",
        "interrupted": "Review the retained backup and migration state before recovery.",
        "drift": "Review local changes and backup; do not automatically roll back.",
        "invalid_backup": "Inspect the backup manually; ownership cannot be verified.",
        "unverified": "Inspect ownership, write permissions, oversized, inaccessible or linked paths manually; ownership cannot be verified.",
    }
    binaries = [p for p in BINARIES if kinds[p] in ("file", "symlink")]
    duplicates = []
    if len(binaries) > 1:
        duplicates.append(
            {"paths": binaries, "reason": "Multiple OpenCode paths may refer to the same binary."}
        )
    if (
        kinds[".config/opencode/opencode.json"] != "absent"
        and kinds[".config/opencode/opencode.jsonc"] != "absent"
    ):
        duplicates.append(
            {
                "paths": [".config/opencode/opencode.json", ".config/opencode/opencode.jsonc"],
                "reason": "Both configuration formats are present; review which one is active.",
            }
        )
    return {
        "possible_duplicates": duplicates,
        "schema_version": 2,
        "profile_status": status,
        "paths": entries,
        "next_action": actions[status],
        "note": "Candidates require manual review; presence does not establish staleness or ownership.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path.home())
    args = parser.parse_args()
    try:
        report = inventory(args.home)
    except (OSError, ValueError):
        parser.error("--home must be an absolute, accessible directory without symlink traversal")
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
