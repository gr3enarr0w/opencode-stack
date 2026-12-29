#!/usr/bin/env python3
"""Provision the pinned GSD Core package payload in an isolated directory.

The helper downloads or reads the exact npm tarball, verifies its SRI digest,
extracts only its ``package/`` payload without running any lifecycle scripts,
and keeps ownership metadata beside the target. It never invokes npm's global
installer and never edits the OpenCode client, gateway, providers or skills.
"""

import argparse
import base64
import binascii
from contextlib import ExitStack
from hashlib import sha256, sha512
import hmac
import io
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import sqlite3
import stat
import sys
import tarfile
import urllib.parse
import urllib.request

from managed_jobs import absolute_directory

PACKAGE = "@opengsd/gsd-core"
VERSION = "1.26.0"
INTEGRITY = (
    "sha512-de8Ou9DbGFVUjfL2Jq6wA9RYPeD1DhthDyLUH8EgftJmcCPpmSKGkmxHv6bAqn5k4v/"
    "9rHijbd4xdvPz8Li7Yg=="
)
REGISTRY_URL = "https://registry.npmjs.org/@opengsd/gsd-core/-/gsd-core-1.26.0.tgz"

SCHEMA_VERSION = 1
MAX_TARBALL = 32 * 1024 * 1024
MAX_PAYLOAD = 64 * 1024 * 1024
MAX_MEMBERS = 10000
MAX_STATE = 4 * 1024 * 1024
FILE_MODE = 0o600
DIR_MODE = 0o700
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?\Z")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")


class GsdInstallError(ValueError):
    """A safe diagnostic that does not include private paths or payloads."""


class _UnsafeTree(Exception):
    pass


def _error(message):
    return GsdInstallError(message)


def _validate_version(version):
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise _error("Expected a pinned GSD Core semantic version.")
    return version


def _integrity_digest(value):
    if not isinstance(value, str) or not value.startswith("sha512-"):
        raise _error("Expected a sha512 SRI integrity pin.")
    encoded = value[len("sha512-"):]
    try:
        digest = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise _error("Expected a valid sha512 SRI integrity pin.") from None
    if len(digest) != 64 or "sha512-" + base64.b64encode(digest).decode("ascii") != value:
        raise _error("Expected a valid canonical sha512 SRI integrity pin.")
    return digest


def sri_integrity(data):
    """Return the canonical sha512 SRI string for package bytes."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("expected bytes")
    return "sha512-" + base64.b64encode(sha512(data).digest()).decode("ascii")


def verify_integrity(data, expected=INTEGRITY):
    """Verify package bytes against the pinned npm SRI digest."""
    _integrity_digest(expected)
    if not isinstance(data, (bytes, bytearray)):
        raise _error("Package archive bytes are missing.")
    if not hmac.compare_digest(sri_integrity(data), expected):
        raise _error("Package integrity does not match the pinned verification digest.")


def state_path(target):
    target = Path(target)
    return target.with_name("." + target.name + ".gsd-core.json")


def backup_path(target):
    target = Path(target)
    return target.with_name("." + target.name + ".gsd-core.previous")


def _validate_target_path(target):
    target = Path(target)
    if (
        not target.is_absolute()
        or ".." in target.parts
        or len(target.parts) <= 1
        or not target.name
        or target.name in (".", "..")
    ):
        raise _error("Expected an absolute managed package path without parent traversal.")
    return target


def _safe_file_info(info):
    mode = stat.S_IMODE(info.st_mode)
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
        and not mode & 0o022
        and not mode & 0o111
        and bool(mode & stat.S_IRUSR)
    )


def _safe_dir_info(info):
    mode = stat.S_IMODE(info.st_mode)
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and not mode & 0o022
        and bool(mode & stat.S_IRUSR)
        and bool(mode & stat.S_IXUSR)
    )


def _lstat_at(parent_fd, name):
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _valid_relpath(value):
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("/")
        or value.endswith("/")
        or "\\" in value
        or "\x00" in value
    ):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _validate_manifest(value):
    if not isinstance(value, dict) or set(value) != {
        "version", "integrity", "files", "directories"
    }:
        raise _error("Managed GSD Core manifest is invalid.")
    version = _validate_version(value["version"])
    integrity = value["integrity"]
    if integrity is not None:
        _integrity_digest(integrity)
    files = value["files"]
    directories = value["directories"]
    if not isinstance(files, dict) or not files:
        raise _error("Managed GSD Core manifest is invalid.")
    if not isinstance(directories, list) or any(
        not isinstance(item, str) for item in directories
    ):
        raise _error("Managed GSD Core manifest is invalid.")
    folded = {}
    for path in directories:
        if not _valid_relpath(path):
            raise _error("Managed GSD Core manifest is invalid.")
        key = path.casefold()
        if key in folded:
            raise _error("Managed GSD Core manifest is invalid.")
        folded[key] = "dir"
    file_paths = {}
    for path, digest in files.items():
        if (
            not _valid_relpath(path)
            or not isinstance(digest, str)
            or not _DIGEST_RE.fullmatch(digest)
        ):
            raise _error("Managed GSD Core manifest is invalid.")
        key = path.casefold()
        if key in folded or key in file_paths:
            raise _error("Managed GSD Core manifest is invalid.")
        file_paths[key] = path
        parts = path.split("/")
        for index in range(1, len(parts)):
            parent = "/".join(parts[:index])
            if folded.get(parent.casefold()) != "dir":
                raise _error("Managed GSD Core manifest is invalid.")
    return {
        "version": version,
        "integrity": integrity,
        "files": dict(files),
        "directories": sorted(directories),
    }


def _validate_state(value):
    if not isinstance(value, dict) or set(value) != {
        "schema", "package", "current", "previous"
    }:
        raise _error("Managed GSD Core state file is invalid.")
    if type(value["schema"]) is not int or value["schema"] != SCHEMA_VERSION:
        raise _error("Managed GSD Core state file is invalid.")
    if value["package"] != PACKAGE:
        raise _error("Managed GSD Core state file belongs to another package.")
    current = _validate_manifest(value["current"])
    previous = value["previous"]
    if previous is not None:
        previous = _validate_manifest(previous)
    return {
        "schema": SCHEMA_VERSION,
        "package": PACKAGE,
        "current": current,
        "previous": previous,
    }


def _read_state(parent_fd, name):
    info = _lstat_at(parent_fd, name)
    if info is None:
        return None
    if (
        not _safe_file_info(info)
        or stat.S_IMODE(info.st_mode) != FILE_MODE
    ):
        raise _error("Managed GSD Core state file is unsafe.")
    descriptor = None
    try:
        descriptor = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd
        )
        opened = os.fstat(descriptor)
        if (
            not os.path.samestat(info, opened)
            or not _safe_file_info(opened)
            or stat.S_IMODE(opened.st_mode) != FILE_MODE
        ):
            raise _error("Managed GSD Core state file is unsafe.")
        chunks = []
        remaining = MAX_STATE + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except GsdInstallError:
        raise
    except OSError:
        raise _error("Managed GSD Core state file is unreadable.") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if len(raw) > MAX_STATE:
        raise _error("Managed GSD Core state file is oversized.")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _error("Managed GSD Core state file is invalid.") from None
    return _validate_state(data)


def _write_state(parent_fd, name, state):
    try:
        validated = _validate_state(state)
    except GsdInstallError:
        raise
    payload = (
        json.dumps(validated, indent=2, sort_keys=True, allow_nan=False) + "\n"
    ).encode("utf-8")
    scratch = ".gsd-core-state-" + token_hex(8) + ".tmp"
    descriptor = None
    try:
        descriptor = os.open(
            scratch,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            FILE_MODE,
            dir_fd=parent_fd,
        )
        os.fchmod(descriptor, FILE_MODE)
        stream = os.fdopen(descriptor, "wb")
        descriptor = None
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(scratch, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    except OSError:
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(scratch, dir_fd=parent_fd)
        except OSError:
            pass
        raise _error("Cannot write managed GSD Core state.") from None
    try:
        os.fsync(parent_fd)
    except OSError:
        pass


def _manifest_from_payload(payload, integrity):
    return {
        "version": payload["version"],
        "integrity": integrity,
        "files": {
            path: sha256(content).hexdigest()
            for path, content in sorted(payload["files"].items())
        },
        "directories": list(payload["directories"]),
    }


def parse_payload(data, *, version=VERSION, integrity=INTEGRITY, package=PACKAGE):
    """Verify an npm tarball and return only its validated package payload."""
    _validate_version(version)
    _integrity_digest(integrity)
    if package != PACKAGE:
        raise _error("Unexpected GSD Core package name.")
    verify_integrity(data, integrity)
    if len(data) > MAX_TARBALL:
        raise _error("Package archive exceeds the size limit.")
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError, ValueError):
        raise _error("Package archive is invalid.") from None
    with archive:
        try:
            members = archive.getmembers()
        except (tarfile.TarError, OSError, EOFError, ValueError):
            raise _error("Package archive is invalid.") from None
        if len(members) > MAX_MEMBERS:
            raise _error("Package archive contains too many entries.")
        files = {}
        directories = set()
        kinds = {}
        total = 0

        def add_directory(path):
            key = path.casefold()
            existing = kinds.get(key)
            if existing is not None:
                if existing != ("dir", path):
                    raise _error("Package archive contains conflicting paths.")
                return
            kinds[key] = ("dir", path)
            directories.add(path)

        for member in members:
            name = member.name
            if "\\" in name or "\x00" in name:
                raise _error("Package archive contains an unsafe path.")
            if name in ("package", "package/"):
                if not member.isdir():
                    raise _error("Package archive has an invalid package root.")
                continue
            if not name.startswith("package/"):
                raise _error("Package archive contains an unexpected root entry.")
            relative = name[len("package/"):]
            if member.isdir():
                if relative.endswith("/"):
                    relative = relative[:-1]
                if not _valid_relpath(relative):
                    raise _error("Package archive contains an unsafe path.")
                add_directory(relative)
                continue
            if getattr(member, "issparse", lambda: False)() or not member.isreg():
                raise _error("Package archive contains a link or special entry.")
            if not _valid_relpath(relative):
                raise _error("Package archive contains an unsafe path.")
            key = relative.casefold()
            if key in kinds:
                raise _error("Package archive contains duplicate or conflicting paths.")
            if not isinstance(member.size, int) or member.size < 0:
                raise _error("Package archive contains an invalid entry size.")
            if member.size > MAX_PAYLOAD - total:
                raise _error("Package payload exceeds the size limit.")
            try:
                stream = archive.extractfile(member)
                if stream is None:
                    raise _error("Package archive contains an unreadable entry.")
                with stream:
                    content = stream.read(member.size + 1)
            except GsdInstallError:
                raise
            except (tarfile.TarError, OSError, EOFError, ValueError):
                raise _error("Package archive contains an unreadable entry.") from None
            if len(content) != member.size:
                raise _error("Package archive entry size differs from its header.")
            total += len(content)
            kinds[key] = ("file", relative)
            files[relative] = content
            parts = relative.split("/")
            for index in range(1, len(parts)):
                add_directory("/".join(parts[:index]))

    metadata_raw = files.get("package.json")
    if metadata_raw is None:
        raise _error("Package archive is missing package.json.")
    try:
        metadata = json.loads(
            metadata_raw.decode("utf-8"), object_pairs_hook=_unique_pairs
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _error("Package metadata is invalid.") from None
    if not isinstance(metadata, dict):
        raise _error("Package metadata is invalid.")
    if metadata.get("name") != package or metadata.get("version") != version:
        raise _error("Package identity or version differs from the pin.")
    payload = {
        "package": package,
        "version": version,
        "files": files,
        "directories": tuple(sorted(directories)),
    }
    payload["manifest"] = _manifest_from_payload(payload, integrity)
    _validate_manifest(payload["manifest"])
    return payload


def _read_tarball_path(path):
    path = Path(path)
    try:
        info = os.lstat(path)
        if not _safe_file_info(info):
            raise _error("Expected an unlinked regular package archive file.")
        if info.st_size > MAX_TARBALL:
            raise _error("Package archive exceeds the size limit.")
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        try:
            opened = os.fstat(descriptor)
            if (
                not os.path.samestat(info, opened)
                or not _safe_file_info(opened)
            ):
                raise _error("Package archive changed while opening.")
            chunks = []
            remaining = MAX_TARBALL + 1
            while remaining:
                chunk = os.read(descriptor, min(remaining, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
        finally:
            os.close(descriptor)
        data = b"".join(chunks)
    except GsdInstallError:
        raise
    except OSError:
        raise _error("Cannot safely read the package archive.") from None
    if len(data) > MAX_TARBALL:
        raise _error("Package archive exceeds the size limit.")
    return data


def fetch_tarball():
    """Download the pinned npm tarball directly over HTTPS without npm scripts."""
    request = urllib.request.Request(
        REGISTRY_URL,
        headers={"User-Agent": "opencode-stack/gsd-core-pin"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=90) as response:
            status = getattr(response, "status", None)
            if status != 200:
                raise _error("Pinned GSD Core package download failed.")
            chunks = []
            remaining = MAX_TARBALL + 1
            while remaining:
                chunk = response.read(min(remaining, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
    except GsdInstallError:
        raise
    except (OSError, ValueError):
        raise _error("Pinned GSD Core package could not be downloaded.") from None
    data = b"".join(chunks)
    if len(data) > MAX_TARBALL:
        raise _error("Pinned GSD Core package exceeds the size limit.")
    return data


def _expected_node(manifest):
    root = {"files": {}, "dirs": {}}
    for path in manifest["directories"]:
        node = root
        for part in path.split("/"):
            node = node["dirs"].setdefault(part, {"files": {}, "dirs": {}})
    for path, digest in manifest["files"].items():
        parts = path.split("/")
        node = root
        for part in parts[:-1]:
            node = node["dirs"].setdefault(part, {"files": {}, "dirs": {}})
        node["files"][parts[-1]] = digest
    return root


def _hash_file_at(parent_fd, name):
    info = _lstat_at(parent_fd, name)
    if info is None or not _safe_file_info(info):
        raise _UnsafeTree
    descriptor = None
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=parent_fd,
        )
        opened = os.fstat(descriptor)
        if not os.path.samestat(info, opened) or not _safe_file_info(opened):
            raise _UnsafeTree
        digest = sha256()
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()
    except _UnsafeTree:
        raise
    except OSError:
        raise _UnsafeTree from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _open_tree_dir(parent_fd, name):
    info = _lstat_at(parent_fd, name)
    if info is None or not _safe_dir_info(info):
        raise _UnsafeTree
    try:
        descriptor = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
    except OSError:
        raise _UnsafeTree from None
    try:
        opened = os.fstat(descriptor)
        if not os.path.samestat(info, opened) or not _safe_dir_info(opened):
            raise _UnsafeTree
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _walk_tree(fd, prefix, expected, collected):
    try:
        names = sorted(os.listdir(fd))
    except OSError:
        raise _UnsafeTree from None
    if expected is not None and set(names) != (
        set(expected["files"]) | set(expected["dirs"])
    ):
        return False
    for name in names:
        relative = prefix + "/" + name if prefix else name
        if not _valid_relpath(relative):
            raise _UnsafeTree
        info = _lstat_at(fd, name)
        if info is None:
            raise _UnsafeTree
        if stat.S_ISDIR(info.st_mode):
            if not _safe_dir_info(info):
                raise _UnsafeTree
            child_expected = None
            if expected is not None:
                child_expected = expected["dirs"].get(name)
                if child_expected is None:
                    return False
            try:
                child_fd = os.open(name, DIR_FLAGS, dir_fd=fd)
            except OSError:
                raise _UnsafeTree from None
            try:
                opened = os.fstat(child_fd)
                if not os.path.samestat(info, opened) or not _safe_dir_info(opened):
                    raise _UnsafeTree
                if not _walk_tree(child_fd, relative, child_expected, collected):
                    return False
            finally:
                os.close(child_fd)
            if collected is not None:
                collected["directories"].append(relative)
        elif stat.S_ISREG(info.st_mode):
            if not _safe_file_info(info):
                raise _UnsafeTree
            expected_digest = None
            if expected is not None:
                expected_digest = expected["files"].get(name)
                if expected_digest is None:
                    return False
            digest = _hash_file_at(fd, name)
            if expected_digest is not None and digest != expected_digest:
                return False
            if collected is not None:
                collected["files"][relative] = digest
        else:
            raise _UnsafeTree
    return True


def _verify_exact(parent_fd, name, manifest):
    expected = _expected_node(manifest)
    descriptor = _open_tree_dir(parent_fd, name)
    try:
        return _walk_tree(descriptor, "", expected, None)
    finally:
        os.close(descriptor)


def _read_package_metadata(fd):
    info = _lstat_at(fd, "package.json")
    if info is None or not _safe_file_info(info):
        return None
    descriptor = None
    try:
        descriptor = os.open(
            "package.json",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=fd,
        )
        opened = os.fstat(descriptor)
        if (
            not os.path.samestat(info, opened)
            or not _safe_file_info(opened)
            or opened.st_size > 1024 * 1024
        ):
            return None
        chunks = []
        remaining = 1024 * 1024 + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if len(raw) > 1024 * 1024:
        return None
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _snapshot_tree(parent_fd, name, *, fallback_version=None):
    descriptor = _open_tree_dir(parent_fd, name)
    collected = {"files": {}, "directories": []}
    try:
        if not _walk_tree(descriptor, "", None, collected):
            raise _UnsafeTree
        metadata = _read_package_metadata(descriptor)
    finally:
        os.close(descriptor)
    version = fallback_version
    if (
        isinstance(metadata, dict)
        and metadata.get("name") == PACKAGE
        and isinstance(metadata.get("version"), str)
        and _VERSION_RE.fullmatch(metadata["version"])
    ):
        version = metadata["version"]
    if version is None:
        raise _UnsafeTree
    try:
        manifest = _validate_manifest({
            "version": version,
            # A live tree snapshot is not tied to a verified tarball digest.
            "integrity": None,
            "files": collected["files"],
            "directories": sorted(collected["directories"]),
        })
    except GsdInstallError:
        raise _UnsafeTree from None
    return manifest, metadata


def _create_stage(parent_fd):
    name = ".gsd-core-stage-" + token_hex(8)
    try:
        os.mkdir(name, DIR_MODE, dir_fd=parent_fd)
        descriptor = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
        try:
            os.fchmod(descriptor, DIR_MODE)
            if not _safe_dir_info(os.fstat(descriptor)):
                raise _error("Cannot create a safe package staging directory.")
        except BaseException:
            os.close(descriptor)
            raise
    except GsdInstallError:
        try:
            os.rmdir(name, dir_fd=parent_fd)
        except OSError:
            pass
        raise
    except OSError:
        try:
            os.rmdir(name, dir_fd=parent_fd)
        except OSError:
            pass
        raise _error("Cannot create a safe package staging directory.") from None
    return name, descriptor


def _open_child_dir(root_fd, parts):
    descriptor = os.dup(root_fd)
    try:
        for part in parts:
            child = os.open(part, DIR_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except OSError:
        os.close(descriptor)
        raise


def _write_payload(stage_fd, payload):
    try:
        for path in sorted(
            payload["directories"], key=lambda item: (len(item.split("/")), item)
        ):
            parts = path.split("/")
            parent_fd = _open_child_dir(stage_fd, parts[:-1])
            try:
                os.mkdir(parts[-1], DIR_MODE, dir_fd=parent_fd)
                child_fd = os.open(parts[-1], DIR_FLAGS, dir_fd=parent_fd)
                try:
                    os.fchmod(child_fd, DIR_MODE)
                finally:
                    os.close(child_fd)
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        for path in sorted(payload["files"]):
            parts = path.split("/")
            content = payload["files"][path]
            parent_fd = _open_child_dir(stage_fd, parts[:-1])
            try:
                descriptor = os.open(
                    parts[-1],
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    FILE_MODE,
                    dir_fd=parent_fd,
                )
                try:
                    os.fchmod(descriptor, FILE_MODE)
                    offset = 0
                    while offset < len(content):
                        offset += os.write(descriptor, content[offset:])
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        os.fsync(stage_fd)
    except GsdInstallError:
        raise
    except OSError:
        raise _error("Cannot extract the package payload safely.") from None


def _delete_expected(fd, node):
    for name in sorted(node["files"]):
        info = _lstat_at(fd, name)
        if info is None or not _safe_file_info(info):
            raise _UnsafeTree
        os.unlink(name, dir_fd=fd)
    for name in sorted(node["dirs"]):
        info = _lstat_at(fd, name)
        if info is None or not _safe_dir_info(info):
            raise _UnsafeTree
        try:
            child_fd = os.open(name, DIR_FLAGS, dir_fd=fd)
        except OSError:
            raise _UnsafeTree from None
        try:
            opened = os.fstat(child_fd)
            if not os.path.samestat(info, opened) or not _safe_dir_info(opened):
                raise _UnsafeTree
            _delete_expected(child_fd, node["dirs"][name])
        finally:
            os.close(child_fd)
        os.rmdir(name, dir_fd=fd)


def _remove_verified(parent_fd, name, manifest):
    try:
        verified = _verify_exact(parent_fd, name, manifest)
    except _UnsafeTree:
        raise _error("Managed GSD Core directory is unsafe.") from None
    if not verified:
        raise _error("Managed GSD Core directory differs from its recorded state.")
    try:
        descriptor = _open_tree_dir(parent_fd, name)
        try:
            _delete_expected(descriptor, _expected_node(manifest))
        finally:
            os.close(descriptor)
        os.rmdir(name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    except _UnsafeTree:
        raise _error("Managed GSD Core directory changed during removal.") from None
    except OSError:
        raise _error("Could not remove the managed GSD Core directory.") from None


def _report(action, status, *, ok, changed=False, version=None,
            expected_version=None, repair_needed=False, repairable=False,
            message=""):
    return {
        "package": PACKAGE,
        "action": action,
        "status": status,
        "ok": ok,
        "changed": changed,
        "version": version,
        "expected_version": expected_version,
        "repair_needed": repair_needed,
        "repairable": repairable,
        "message": message,
    }


def _matching_manifest(left, right):
    return (
        left["version"] == right["version"]
        and left["integrity"] == right["integrity"]
        and left["files"] == right["files"]
        and left["directories"] == right["directories"]
    )


def install(target, tarball=None, *, version=VERSION, integrity=INTEGRITY):
    """Install or repair the pinned package payload without running npm scripts."""
    target = _validate_target_path(target)
    _validate_version(version)
    _integrity_digest(integrity)
    if isinstance(tarball, (bytes, bytearray)):
        data = bytes(tarball)
    elif tarball is None:
        data = fetch_tarball()
    else:
        data = _read_tarball_path(tarball)
    payload = parse_payload(data, version=version, integrity=integrity)
    new_manifest = payload["manifest"]

    with ExitStack() as stack:
        try:
            parent_fd = absolute_directory(stack, target.parent)
        except FileNotFoundError:
            raise _error("Managed package parent directory is missing.") from None
        except (OSError, ValueError, RecursionError):
            raise _error("Managed package parent directory is missing or unsafe.") from None
        state_name = state_path(target).name
        backup_name = backup_path(target).name
        target_name = target.name
        try:
            old_state = _read_state(parent_fd, state_name)
        except GsdInstallError:
            raise
        target_info = _lstat_at(parent_fd, target_name)
        backup_info = _lstat_at(parent_fd, backup_name)
        previous_manifest = old_state["previous"] if old_state else None
        backup_valid = False
        if old_state is not None:
            if previous_manifest is None:
                if backup_info is not None:
                    raise _error("Unexpected unmanaged GSD Core backup is present.")
            elif backup_info is not None:
                try:
                    backup_valid = _verify_exact(parent_fd, backup_name, previous_manifest)
                except _UnsafeTree:
                    raise _error("Managed GSD Core backup is unsafe.") from None
                if not backup_valid:
                    raise _error("Managed GSD Core backup differs from its recorded state.")
        elif backup_info is not None:
            raise _error("Unexpected unmanaged GSD Core backup is present.")

        owned_exact = False
        old_actual_manifest = None
        adopted = False
        target_exists = target_info is not None
        if target_exists:
            if not _safe_dir_info(target_info):
                raise _error("Managed package path is not a safe directory.")
            if old_state is not None:
                try:
                    descriptor = _open_tree_dir(parent_fd, target_name)
                    try:
                        empty = not os.listdir(descriptor)
                    finally:
                        os.close(descriptor)
                except OSError:
                    raise _error("Managed package path is unreadable.") from None
                except _UnsafeTree:
                    raise _error(
                        "Managed package directory is unsafe and cannot be repaired."
                    ) from None
                if empty:
                    try:
                        os.rmdir(target_name, dir_fd=parent_fd)
                    except OSError:
                        raise _error("Cannot clear an empty package directory.") from None
                    target_exists = False
                    target_info = None
                else:
                    try:
                        owned_exact = _verify_exact(
                            parent_fd, target_name, old_state["current"]
                        )
                        if not owned_exact:
                            old_actual_manifest, _ = _snapshot_tree(
                                parent_fd,
                                target_name,
                                fallback_version=old_state["current"]["version"],
                            )
                    except _UnsafeTree:
                        raise _error(
                            "Managed package directory is unsafe and cannot be repaired."
                        ) from None
            else:
                try:
                    descriptor = _open_tree_dir(parent_fd, target_name)
                    try:
                        empty = not os.listdir(descriptor)
                    finally:
                        os.close(descriptor)
                except OSError:
                    raise _error("Managed package path is unreadable.") from None
                except _UnsafeTree:
                    raise _error("Managed package path is unsafe.") from None
                if empty:
                    try:
                        os.rmdir(target_name, dir_fd=parent_fd)
                    except OSError:
                        raise _error("Cannot clear an empty package directory.") from None
                    target_exists = False
                    target_info = None
                else:
                    try:
                        descriptor = _open_tree_dir(parent_fd, target_name)
                        try:
                            metadata = _read_package_metadata(descriptor)
                        finally:
                            os.close(descriptor)
                    except _UnsafeTree:
                        raise _error(
                            "Refusing to replace an unsafe unmanaged package directory."
                        ) from None
                    if (
                        not isinstance(metadata, dict)
                        or metadata.get("name") != PACKAGE
                        or not isinstance(metadata.get("version"), str)
                        or not _VERSION_RE.fullmatch(metadata["version"])
                    ):
                        raise _error(
                            "Refusing to replace an unmanaged package directory."
                        )
                    try:
                        old_actual_manifest, _ = _snapshot_tree(
                            parent_fd, target_name
                        )
                    except _UnsafeTree:
                        raise _error(
                            "Refusing to replace an unsafe unmanaged package directory."
                        ) from None
                    adopted = True
        elif target_info is not None:
            raise _error("Managed package path is not safe.")

        if (
            old_state is not None
            and owned_exact
            and _matching_manifest(old_state["current"], new_manifest)
        ):
            return _report(
                "install",
                "current",
                ok=True,
                changed=False,
                version=new_manifest["version"],
                expected_version=version,
                message="Pinned GSD Core payload is already installed.",
            )

        if target_exists and old_actual_manifest is None and owned_exact:
            old_actual_manifest = old_state["current"]
        if target_exists and old_actual_manifest is None:
            old_actual_manifest = old_state["current"] if old_state else None
        if target_exists and old_actual_manifest is None:
            raise _error("Cannot verify the existing package directory before repair.")

        preserved_previous = None
        if not target_exists and old_state is not None and backup_valid:
            preserved_previous = previous_manifest

        stage_name, stage_fd = _create_stage(parent_fd)
        stage_created = True
        try:
            try:
                _write_payload(stage_fd, payload)
            finally:
                os.close(stage_fd)
        except BaseException:
            _discard_owned(parent_fd, stage_name)
            raise

        moved_old = False
        installed_new = False
        backup_swapped = None
        try:
            if target_exists and old_actual_manifest is not None:
                if backup_info is not None:
                    backup_swapped = ".gsd-core-trash-" + token_hex(8)
                    os.rename(
                        backup_name,
                        backup_swapped,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                    )
                os.rename(
                    target_name,
                    backup_name,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                )
                moved_old = True
            os.rename(
                stage_name,
                target_name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            stage_created = False
            installed_new = True
            new_previous = (
                old_actual_manifest if moved_old else preserved_previous
            )
            new_state = {
                "schema": SCHEMA_VERSION,
                "package": PACKAGE,
                "current": new_manifest,
                "previous": new_previous,
            }
            _write_state(parent_fd, state_name, new_state)
        except BaseException:
            if installed_new:
                try:
                    _remove_verified(parent_fd, target_name, new_manifest)
                except Exception:
                    pass
            if moved_old:
                try:
                    os.rename(
                        backup_name,
                        target_name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                    )
                except OSError:
                    pass
            if backup_swapped is not None:
                try:
                    os.rename(
                        backup_swapped,
                        backup_name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                    )
                except OSError:
                    pass
            if stage_created:
                _discard_owned(parent_fd, stage_name)
            if isinstance(sys.exc_info()[1], GsdInstallError):
                raise
            raise _error("Could not install the package payload safely.") from None

        if backup_swapped is not None and previous_manifest is not None:
            try:
                _remove_verified(parent_fd, backup_swapped, previous_manifest)
            except GsdInstallError:
                pass
        try:
            os.fsync(parent_fd)
        except OSError:
            pass

        status = "repaired" if (target_exists or adopted or old_state) else "installed"
        return _report(
            "install",
            status,
            ok=True,
            changed=True,
            version=new_manifest["version"],
            expected_version=version,
            message="Installed isolated GSD Core package payload.",
        )


def _delete_any_owned(fd):
    for name in sorted(os.listdir(fd)):
        info = _lstat_at(fd, name)
        if info is None:
            raise _UnsafeTree
        if stat.S_ISDIR(info.st_mode):
            if not _safe_dir_info(info):
                raise _UnsafeTree
            try:
                child_fd = os.open(name, DIR_FLAGS, dir_fd=fd)
            except OSError:
                raise _UnsafeTree from None
            try:
                opened = os.fstat(child_fd)
                if not os.path.samestat(info, opened) or not _safe_dir_info(opened):
                    raise _UnsafeTree
                _delete_any_owned(child_fd)
            finally:
                os.close(child_fd)
            os.rmdir(name, dir_fd=fd)
        elif stat.S_ISREG(info.st_mode):
            if not _safe_file_info(info):
                raise _UnsafeTree
            os.unlink(name, dir_fd=fd)
        else:
            raise _UnsafeTree


def _discard_owned(parent_fd, name):
    try:
        descriptor = _open_tree_dir(parent_fd, name)
        try:
            _delete_any_owned(descriptor)
        finally:
            os.close(descriptor)
        os.rmdir(name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    except (_UnsafeTree, OSError):
        pass


def check(target, *, version=VERSION, integrity=INTEGRITY):
    """Read-only inspection of the isolated installation and its repair status."""
    target = _validate_target_path(target)
    _validate_version(version)
    _integrity_digest(integrity)
    with ExitStack() as stack:
        try:
            parent_fd = absolute_directory(stack, target.parent)
        except FileNotFoundError:
            return _report(
                "check",
                "absent",
                ok=False,
                expected_version=version,
                repair_needed=True,
                repairable=True,
                message="No GSD Core payload is installed; explicit install is available.",
            )
        except (OSError, ValueError, RecursionError):
            raise _error("Managed package parent directory is missing or unsafe.") from None
        state_name = state_path(target).name
        try:
            state = _read_state(parent_fd, state_name)
        except GsdInstallError:
            return _report(
                "check",
                "invalid_state",
                ok=False,
                expected_version=version,
                repair_needed=True,
                repairable=False,
                message="Managed GSD Core state is unsafe or invalid; inspect manually.",
            )
        target_name = target.name
        backup_name = backup_path(target).name
        target_info = _lstat_at(parent_fd, target_name)
        backup_info = _lstat_at(parent_fd, backup_name)
        if state is None:
            if target_info is None:
                if backup_info is not None:
                    return _report(
                        "check",
                        "unmanaged",
                        ok=False,
                        expected_version=version,
                        repair_needed=True,
                        repairable=False,
                        message="An unmanaged GSD Core backup is present; inspect manually.",
                    )
                return _report(
                    "check",
                    "absent",
                    ok=False,
                    expected_version=version,
                    repair_needed=True,
                    repairable=True,
                    message="No GSD Core payload is installed; explicit install is available.",
                )
            if not _safe_dir_info(target_info):
                return _report(
                    "check",
                    "unsafe",
                    ok=False,
                    expected_version=version,
                    repair_needed=True,
                    repairable=False,
                    message="Package target is not a safe directory; inspect manually.",
                )
            try:
                descriptor = _open_tree_dir(parent_fd, target_name)
                try:
                    empty = not os.listdir(descriptor)
                finally:
                    os.close(descriptor)
            except OSError:
                return _report(
                    "check",
                    "unsafe",
                    ok=False,
                    expected_version=version,
                    repair_needed=True,
                    repairable=False,
                    message="Package target is unreadable; inspect manually.",
                )
            except _UnsafeTree:
                return _report(
                    "check",
                    "unsafe",
                    ok=False,
                    expected_version=version,
                    repair_needed=True,
                    repairable=False,
                    message="Package target is unsafe; inspect manually.",
                )
            if empty:
                return _report(
                    "check",
                    "absent",
                    ok=False,
                    expected_version=version,
                    repair_needed=True,
                    repairable=True,
                    message="Package target is empty; explicit install is available.",
                )
            try:
                descriptor = _open_tree_dir(parent_fd, target_name)
                try:
                    metadata = _read_package_metadata(descriptor)
                    collected = {"files": {}, "directories": []}
                    if not _walk_tree(descriptor, "", None, collected):
                        raise _UnsafeTree
                finally:
                    os.close(descriptor)
            except _UnsafeTree:
                return _report(
                    "check",
                    "unsafe",
                    ok=False,
                    expected_version=version,
                    repair_needed=True,
                    repairable=False,
                    message="Unmanaged package target is unsafe; inspect manually.",
                )
            if (
                isinstance(metadata, dict)
                and metadata.get("name") == PACKAGE
                and isinstance(metadata.get("version"), str)
                and _VERSION_RE.fullmatch(metadata["version"])
            ):
                detected = metadata["version"]
                compatible = detected == version
                return _report(
                    "check",
                    "unmanaged" if compatible else "incompatible",
                    ok=False,
                    version=detected,
                    expected_version=version,
                    repair_needed=True,
                    repairable=True,
                    message=(
                        "Unmanaged GSD Core payload found; explicit install will back it up "
                        "and install the pinned payload."
                    ),
                )
            return _report(
                "check",
                "unmanaged",
                ok=False,
                expected_version=version,
                repair_needed=True,
                repairable=False,
                message="Unmanaged directory is present; inspect manually before installing.",
            )

        if target_info is None:
            return _report(
                "check",
                "missing",
                ok=False,
                version=state["current"]["version"],
                expected_version=version,
                repair_needed=True,
                repairable=True,
                message="Managed GSD Core payload is missing; explicit install can repair it.",
            )
        if not _safe_dir_info(target_info):
            return _report(
                "check",
                "unsafe",
                ok=False,
                version=state["current"]["version"],
                expected_version=version,
                repair_needed=True,
                repairable=False,
                message="Managed package target is unsafe; inspect manually.",
            )
        try:
            exact = _verify_exact(parent_fd, target_name, state["current"])
        except _UnsafeTree:
            return _report(
                "check",
                "unsafe",
                ok=False,
                version=state["current"]["version"],
                expected_version=version,
                repair_needed=True,
                repairable=False,
                message="Managed package target is unsafe; inspect manually.",
            )
        if not exact:
            try:
                manifest, metadata = _snapshot_tree(
                    parent_fd,
                    target_name,
                    fallback_version=state["current"]["version"],
                )
            except _UnsafeTree:
                return _report(
                    "check",
                    "unsafe",
                    ok=False,
                    version=state["current"]["version"],
                    expected_version=version,
                    repair_needed=True,
                    repairable=False,
                    message="Drifted package target is unsafe; inspect manually.",
                )
            detected = manifest["version"]
            return _report(
                "check",
                "drift",
                ok=False,
                version=detected,
                expected_version=version,
                repair_needed=True,
                repairable=True,
                message="Managed payload differs from its recorded state; install can repair it.",
            )
        current = state["current"]
        if current["version"] == version and current["integrity"] == integrity:
            return _report(
                "check",
                "current",
                ok=True,
                version=current["version"],
                expected_version=version,
                message="Pinned isolated GSD Core payload is installed.",
            )
        return _report(
            "check",
            "incompatible",
            ok=False,
            version=current["version"],
            expected_version=version,
            repair_needed=True,
            repairable=True,
            message="Installed GSD Core version or integrity differs from the pin; install can repair it.",
        )


def rollback(target):
    """Restore the previously retained managed payload generation."""
    target = _validate_target_path(target)
    with ExitStack() as stack:
        try:
            parent_fd = absolute_directory(stack, target.parent)
        except (OSError, ValueError, RecursionError, FileNotFoundError):
            raise _error("Managed package parent directory is missing or unsafe.") from None
        state_name = state_path(target).name
        backup_name = backup_path(target).name
        target_name = target.name
        state = _read_state(parent_fd, state_name)
        if state is None:
            raise _error("No managed GSD Core installation to roll back.")
        previous = state["previous"]
        if previous is None:
            raise _error("No previous managed GSD Core installation is retained.")
        if _lstat_at(parent_fd, target_name) is None:
            raise _error("Current managed GSD Core installation is missing.")
        if _lstat_at(parent_fd, backup_name) is None:
            raise _error("Previous managed GSD Core installation is missing.")
        try:
            if not _verify_exact(parent_fd, target_name, state["current"]):
                raise _error(
                    "Current GSD Core installation differs from its managed state; leaving it untouched."
                )
            if not _verify_exact(parent_fd, backup_name, previous):
                raise _error(
                    "Previous GSD Core installation differs from its managed state; leaving it untouched."
                )
        except _UnsafeTree:
            raise _error("Managed GSD Core path is unsafe; refusing to roll back.") from None
        swap_name = ".gsd-core-swap-" + token_hex(8)
        swapped = False
        try:
            os.rename(target_name, swap_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            try:
                os.rename(backup_name, target_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except OSError:
                os.rename(swap_name, target_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                raise
            try:
                os.rename(swap_name, backup_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except OSError:
                os.rename(target_name, backup_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                os.rename(swap_name, target_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                raise
            swapped = True
            new_state = {
                "schema": SCHEMA_VERSION,
                "package": PACKAGE,
                "current": previous,
                "previous": state["current"],
            }
            _write_state(parent_fd, state_name, new_state)
        except GsdInstallError:
            if swapped:
                try:
                    os.rename(target_name, swap_name,
                              src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    os.rename(backup_name, target_name,
                              src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    os.rename(swap_name, backup_name,
                              src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                except OSError:
                    pass
            raise
        except OSError:
            raise _error("Could not roll back the managed GSD Core installation.") from None
        try:
            os.fsync(parent_fd)
        except OSError:
            pass
        return _report(
            "rollback",
            "rolled_back",
            ok=True,
            changed=True,
            version=previous["version"],
            expected_version=state["current"]["version"],
            message="Restored the previously retained GSD Core payload.",
        )


def uninstall(target):
    """Remove only the verified managed payload, backup and ownership state."""
    target = _validate_target_path(target)
    with ExitStack() as stack:
        try:
            parent_fd = absolute_directory(stack, target.parent)
        except FileNotFoundError:
            return _report(
                "uninstall",
                "absent",
                ok=True,
                changed=False,
                message="No managed GSD Core installation is present.",
            )
        except (OSError, ValueError, RecursionError):
            raise _error("Managed package parent directory is missing or unsafe.") from None
        state_name = state_path(target).name
        backup_name = backup_path(target).name
        target_name = target.name
        state = _read_state(parent_fd, state_name)
        target_info = _lstat_at(parent_fd, target_name)
        backup_info = _lstat_at(parent_fd, backup_name)
        if state is None:
            if target_info is None and backup_info is None:
                return _report(
                    "uninstall",
                    "absent",
                    ok=True,
                    changed=False,
                    message="No managed GSD Core installation is present.",
                )
            raise _error("Refusing to remove an unmanaged GSD Core target or backup.")
        if target_info is not None:
            if not _safe_dir_info(target_info):
                raise _error("Managed GSD Core target is unsafe; leaving it untouched.")
            try:
                if not _verify_exact(parent_fd, target_name, state["current"]):
                    raise _error(
                        "Managed GSD Core payload differs from its recorded state; leaving it untouched."
                    )
            except _UnsafeTree:
                raise _error("Managed GSD Core target is unsafe; leaving it untouched.") from None
        if backup_info is not None:
            if state["previous"] is None:
                raise _error("Refusing to remove an unmanaged GSD Core backup.")
            try:
                if not _verify_exact(parent_fd, backup_name, state["previous"]):
                    raise _error(
                        "Managed GSD Core backup differs from its recorded state; leaving it untouched."
                    )
            except _UnsafeTree:
                raise _error("Managed GSD Core backup is unsafe; leaving it untouched.") from None
        removed = False
        if target_info is not None:
            _remove_verified(parent_fd, target_name, state["current"])
            removed = True
        if backup_info is not None:
            _remove_verified(parent_fd, backup_name, state["previous"])
            removed = True
        state_info = _lstat_at(parent_fd, state_name)
        if state_info is None or not _safe_file_info(state_info):
            raise _error("Managed GSD Core state file changed during uninstall.")
        try:
            os.unlink(state_name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except OSError:
            raise _error("Cannot remove the managed GSD Core state file.") from None
        return _report(
            "uninstall",
            "uninstalled",
            ok=True,
            changed=removed,
            version=state["current"]["version"],
            message="Removed the managed GSD Core payload and ownership state.",
        )


COMPANY_PROVIDER = "local-gateway"
COMPANY_ADAPTER = "@opencode/ai/providers/openai-compatible"
COMPANY_MODEL = "local-gateway/auto"
COMPANY_POLICIES = (
    {"action": "provider.use", "resource": "*", "effect": "deny"},
    {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
)
_COMPANY_CHECKS = (
    "client_default",
    "client_model",
    "orchestrator_primary",
    "worker_models",
    "company_provider",
    "provider_settings",
    "provider_policies",
    "mcp_empty",
    "company_roster",
    "gateway_deployments",
    "gateway_mcp",
    "no_forge",
)
_MAX_CONFIG = 4 * 1024 * 1024
_MAX_SESSION_JSON = 2 * 1024 * 1024
_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_MODEL_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z"
)


def _safe_label(value):
    if isinstance(value, str) and _LABEL_RE.fullmatch(value):
        return value
    return "<invalid>" if value is not None else None


def _safe_model(value):
    if isinstance(value, str) and _MODEL_RE.fullmatch(value):
        return value
    return "<invalid>" if value is not None else None


def _company_url_ok(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    if any(ch.isspace() or ch == "\\" for ch in value):
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return False
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return False
    return not (parsed.scheme == "http"
                and parsed.hostname.lower() not in ("localhost", "127.0.0.1", "::1"))


def _mentions_forge(value):
    try:
        serialized = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
    except (TypeError, ValueError, RecursionError):
        return True
    return "forge" in serialized.casefold()


def _empty_company_report(failures=()):
    return {
        "mode": "company-only-config-check",
        "read_only": True,
        "ok": False,
        "checks": {name: False for name in _COMPANY_CHECKS},
        "observed": {
            "default_agent": None,
            "model": None,
            "providers": [],
            "models": [],
            "gateway_models": [],
        },
        "failures": sorted(set(failures)),
    }


def validate_company_config(client_config, gateway_config=None, *, expected_models=None):
    """Validate parsed company-only OpenCode and LiteLLM configuration objects."""
    expected = None
    if expected_models is not None:
        if isinstance(expected_models, (str, bytes)):
            raise ValueError("expected_models must be a collection of model aliases.")
        try:
            names = list(expected_models)
        except TypeError:
            raise ValueError("expected_models must be a collection of model aliases.") from None
        if not names or any(
            not isinstance(name, str) or not _LABEL_RE.fullmatch(name) for name in names
        ):
            raise ValueError("expected_models must contain safe model aliases.")
        expected = set(names)

    checks = {name: True for name in _COMPANY_CHECKS}
    failures = set()
    observed = {
        "default_agent": None,
        "model": None,
        "providers": [],
        "models": [],
        "gateway_models": [],
    }

    def fail(code, check=None):
        failures.add(code)
        if check is not None:
            checks[check] = False

    client_aliases = set()
    if not isinstance(client_config, dict):
        fail("invalid_client_config")
        for name in (
            "client_default", "client_model", "orchestrator_primary", "worker_models",
            "company_provider", "provider_settings", "provider_policies", "mcp_empty",
            "company_roster", "no_forge",
        ):
            checks[name] = False
    else:
        default_agent = client_config.get("default_agent")
        observed["default_agent"] = _safe_label(default_agent)
        if default_agent != "orchestrator":
            fail("client_default_agent", "client_default")
        model = client_config.get("model")
        observed["model"] = _safe_model(model)
        if model != COMPANY_MODEL:
            fail("client_model", "client_model")

        agents = client_config.get("agents")
        orchestrator = agents.get("orchestrator") if isinstance(agents, dict) else None
        if not isinstance(orchestrator, dict) or orchestrator.get("mode") != "primary":
            fail("orchestrator_primary", "orchestrator_primary")
        orchestrator_model = (
            orchestrator.get("model") if isinstance(orchestrator, dict) else None
        )
        if orchestrator_model is not None and not (
            isinstance(orchestrator_model, str)
            and orchestrator_model.startswith(COMPANY_PROVIDER + "/")
            and _LABEL_RE.fullmatch(orchestrator_model[len(COMPANY_PROVIDER) + 1:])
        ):
            fail("orchestrator_model", "orchestrator_primary")
        for worker in ("general", "explore"):
            entry = agents.get(worker) if isinstance(agents, dict) else None
            if not isinstance(entry, dict) or entry.get("model") != COMPANY_MODEL:
                fail("worker_model", "worker_models")

        providers = client_config.get("providers")
        provider = None
        if isinstance(providers, dict):
            observed["providers"] = sorted(
                _safe_label(name) or "<invalid>" for name in providers
            )
            provider = providers.get(COMPANY_PROVIDER)
        if not isinstance(providers, dict) or set(providers) != {COMPANY_PROVIDER}:
            fail("client_providers", "company_provider")
        enabled = client_config.get("enabled_providers")
        if enabled is not None and not (
            isinstance(enabled, list)
            and enabled
            and all(item == COMPANY_PROVIDER for item in enabled)
        ):
            fail("client_enabled_providers", "company_provider")
        if not isinstance(provider, dict):
            fail("gateway_provider", "provider_settings")
            fail("gateway_model_roster", "company_roster")
        else:
            models = provider.get("models")
            if isinstance(models, dict):
                observed["models"] = sorted(
                    _safe_label(name) or "<invalid>" for name in models
                )
                client_aliases = {name for name in models if isinstance(name, str)}
            if (
                not isinstance(models, dict)
                or not models
                or any(not isinstance(name, str) for name in models)
                or not {"auto", "work"} <= client_aliases
            ):
                fail("gateway_model_roster", "company_roster")
            elif expected is not None and client_aliases != expected:
                fail("gateway_model_roster", "company_roster")
            settings = provider.get("settings")
            if not (
                isinstance(settings, dict)
                and _company_url_ok(settings.get("baseURL"))
                and settings.get("apiKey") == "{env:OPENCODE_GATEWAY_KEY}"
                and provider.get("package") == COMPANY_ADAPTER
                and provider.get("env") == ["OPENCODE_GATEWAY_KEY"]
            ):
                fail("gateway_provider_settings", "provider_settings")

        if isinstance(agents, dict):
            for entry in agents.values():
                if not isinstance(entry, dict) or entry.get("model") is None:
                    continue
                model_ref = entry.get("model")
                valid_ref = (
                    isinstance(model_ref, str)
                    and model_ref.startswith(COMPANY_PROVIDER + "/")
                )
                alias = (
                    model_ref[len(COMPANY_PROVIDER) + 1:]
                    if valid_ref else ""
                )
                if (
                    not valid_ref
                    or not _LABEL_RE.fullmatch(alias)
                    or (client_aliases and alias not in client_aliases)
                ):
                    fail("agent_model", "company_provider")

        policies = client_config.get("policies")
        if not isinstance(policies, list) or any(
            not isinstance(entry, dict) for entry in policies
        ):
            fail("provider_policies", "provider_policies")
        else:
            provider_policies = [
                entry for entry in policies if entry.get("action") == "provider.use"
            ]
            if provider_policies != list(COMPANY_POLICIES):
                fail("provider_policies", "provider_policies")

        mcp = client_config.get("mcp")
        if mcp is not None and not (
            isinstance(mcp, dict)
            and set(mcp) <= {"servers"}
            and isinstance(mcp.get("servers", {}), dict)
            and not mcp.get("servers", {})
        ):
            fail("client_mcp", "mcp_empty")
        if _mentions_forge(client_config):
            fail("forge_reference", "no_forge")

    gateway_aliases = set()
    if gateway_config is not None:
        if not isinstance(gateway_config, dict):
            fail("invalid_gateway_config")
            checks["gateway_deployments"] = False
            checks["gateway_mcp"] = False
            checks["no_forge"] = False
        else:
            mcp_servers = gateway_config.get("mcp_servers", {})
            if not (mcp_servers == {} or mcp_servers == []):
                fail("gateway_mcp", "gateway_mcp")
            rows = gateway_config.get("model_list")
            seen = set()
            if not isinstance(rows, list) or not rows:
                fail("gateway_deployments", "gateway_deployments")
            else:
                for row in rows:
                    if not isinstance(row, dict):
                        fail("gateway_deployments", "gateway_deployments")
                        continue
                    alias = row.get("model_name")
                    params = row.get("litellm_params")
                    valid_alias = isinstance(alias, str) and _LABEL_RE.fullmatch(alias)
                    if not valid_alias or alias in seen:
                        fail("gateway_deployments", "gateway_deployments")
                        if valid_alias:
                            seen.add(alias)
                        continue
                    seen.add(alias)
                    if (
                        not isinstance(params, dict)
                        or not isinstance(params.get("model"), str)
                        or not params["model"].strip()
                    ):
                        fail("gateway_deployments", "gateway_deployments")
                        continue
                    if params["model"].startswith("auto_router/"):
                        if params.get("api_base") is not None and not _company_url_ok(
                            params.get("api_base")
                        ):
                            fail("gateway_deployments", "gateway_deployments")
                    elif not _company_url_ok(params.get("api_base")):
                        fail("gateway_deployments", "gateway_deployments")
            gateway_aliases = set(seen)
            router = gateway_config.get("router_settings")
            if isinstance(router, dict):
                aliases_map = router.get("model_group_alias")
                if isinstance(aliases_map, dict):
                    for alias, target in aliases_map.items():
                        if (
                            isinstance(alias, str)
                            and _LABEL_RE.fullmatch(alias)
                            and isinstance(target, str)
                            and target
                        ):
                            gateway_aliases.add(alias)
                        else:
                            fail("gateway_deployments", "gateway_deployments")
            if not {"auto", "work"} <= gateway_aliases:
                fail("gateway_deployments", "gateway_deployments")
            if client_aliases and not client_aliases <= gateway_aliases:
                fail("gateway_model_roster", "company_roster")
            observed["gateway_models"] = sorted(
                _safe_label(name) or "<invalid>" for name in gateway_aliases
            )
            if _mentions_forge(gateway_config):
                fail("forge_reference", "no_forge")

    failures = sorted(failures)
    return {
        "mode": "company-only-config-check",
        "read_only": True,
        "ok": not failures and all(checks.values()),
        "checks": checks,
        "observed": observed,
        "failures": failures,
    }


def _load_json_readonly(path):
    path = Path(path)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unreadable", None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return "unsafe", None
    descriptor = None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        opened = os.fstat(descriptor)
        if not os.path.samestat(info, opened) or not stat.S_ISREG(opened.st_mode):
            return "unsafe", None
        if opened.st_size > _MAX_CONFIG:
            return "invalid", None
        chunks = []
        remaining = _MAX_CONFIG + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return "unreadable", None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if len(raw) > _MAX_CONFIG:
        return "invalid", None
    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_pairs
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return "invalid", None
    return "ok", value


def _default_home(home, environ):
    if home is not None:
        return Path(home)
    value = environ.get("HOME")
    return Path(value) if isinstance(value, str) and value else Path.home()


def _default_client_path(home, environ):
    configured = environ.get("OPENCODE_CONFIG")
    if isinstance(configured, str) and configured:
        return Path(configured)
    xdg = environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if isinstance(xdg, str) and xdg else home / ".config"
    return base / "opencode" / "opencode.json"


def _default_gateway_path(home):
    base = home / ".config" / "rex" / "gateway"
    runtime = base / "runtime" / "profile-litellm.json"
    legacy = base / "litellm.json"
    if not runtime.exists() and not runtime.is_symlink():
        if legacy.exists() or legacy.is_symlink():
            return legacy
    return runtime


def _default_database_path(home, environ):
    xdg = environ.get("XDG_DATA_HOME")
    base = Path(xdg) if isinstance(xdg, str) and xdg else home / ".local" / "share"
    return base / "opencode" / "opencode.db"


def check_company_config(client_path=None, gateway_path=None, *, home=None,
                         environ=None, expected_models=None):
    """Read-only validation of live OpenCode and gateway company-only files."""
    env = os.environ if environ is None else environ
    home_path = _default_home(home, env)
    client_file = (
        Path(client_path) if client_path is not None
        else _default_client_path(home_path, env)
    )
    gateway_file = (
        Path(gateway_path) if gateway_path is not None
        else _default_gateway_path(home_path)
    )
    client_status, client_config = _load_json_readonly(client_file)
    gateway_status, gateway_config = _load_json_readonly(gateway_file)
    failures = []
    if client_status != "ok":
        failures.append(client_status + "_client_config")
    if gateway_status != "ok":
        failures.append(gateway_status + "_gateway_config")
    if failures:
        return _empty_company_report(failures)
    return validate_company_config(
        client_config, gateway_config, expected_models=expected_models
    )


def _session_key(value):
    if not isinstance(value, str):
        return None
    return "".join(ch for ch in value.casefold() if ch.isalnum())


def _session_json_text(value):
    return isinstance(value, str) and value.lstrip()[:1] in ("{", "[", '"')


def _session_items(sources, keys):
    wanted = [_session_key(key) for key in keys]
    for target in wanted:
        for source in sources:
            if not isinstance(source, dict):
                continue
            for key, value in source.items():
                if _session_key(key) == target and value is not None:
                    yield value


def _session_value(sources, keys):
    for value in _session_items(sources, keys):
        return value
    return None


def _session_time(sources):
    values = []
    for value in _session_items(sources, (
        "time_updated", "timeUpdated", "updatedAt", "updated",
        "time_created", "timeCreated", "createdAt", "created",
        "timestamp",
    )):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            values.append(value)
    for nested in _session_items(sources, ("time", "times")):
        if isinstance(nested, dict):
            for key in ("updated", "created", "start", "completed"):
                for value in _session_items((nested,), (key,)):
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        values.append(value)
    return max(values) if values else None


def _session_stamp(time_value, ordinal):
    return (time_value is not None, time_value if time_value is not None else 0, ordinal)


_SESSION_PROVIDER_KEYS = (
    "providerID", "providerId", "provider_id", "provider",
    "providerName", "provider_name", "modelProvider", "model_provider",
)
_SESSION_MODEL_ID_KEYS = (
    "modelID", "modelId", "model_id", "modelIDValue", "modelIdentifier",
)
_SESSION_MODEL_OBJECT_KEYS = (
    "model", "modelRef", "model_ref", "modelSelection", "model_selection",
    "modelConfig", "model_config",
)
_SESSION_AGENT_KEYS = (
    "agent", "agentID", "agentId", "agent_id", "agentName", "agent_name",
    "mode", "modeID", "modeId", "mode_id",
)
_SESSION_SKIP_KEYS = frozenset({
    "parts", "content", "text", "title", "prompt", "output", "input",
    "system", "tools", "args", "arguments", "reasoning", "thinking",
    "description", "summary", "error", "messages", "events", "history",
})
_SESSION_ENVELOPE_KEYS = frozenset({"content"})
_SESSION_NATIVE_WRAPPERS = frozenset({"data", "info", "message", "metadata", "payload"})
_SESSION_SELECTION_KEYS = frozenset(map(
    _session_key, _SESSION_MODEL_ID_KEYS + _SESSION_MODEL_OBJECT_KEYS + _SESSION_PROVIDER_KEYS
))
_SESSION_AGENT_FIELDS = frozenset(map(_session_key, _SESSION_AGENT_KEYS))
_SESSION_MAX_JSON_DEPTH = 10
_SESSION_MAX_JSON_ITEMS = 96
_SESSION_NESTED_METADATA_KEYS = (
    "agent", "info", "metadata", "config", "selection", "value", "data",
    "message", "context", "options", "state", "mode",
)


def _session_string(sources, keys):
    for value in _session_items(sources, keys):
        if isinstance(value, str) and value and not _session_json_text(value):
            return value
    return None


def _session_decoded(value, depth=0):
    if depth > 5:
        return None
    if isinstance(value, str) and value:
        if not _session_json_text(value):
            return value
        try:
            return _session_decoded(
                json.loads(value, object_pairs_hook=_unique_pairs), depth + 1
            )
        except (ValueError, RecursionError):
            return None
    return value


def _session_provider(sources):
    for value in _session_items(sources, _SESSION_PROVIDER_KEYS):
        if isinstance(value, str) and value and not _session_json_text(value):
            return value
        if isinstance(value, str) and _session_json_text(value):
            decoded = _session_decoded(value)
            nested = _session_string(
                (decoded,),
                ("id", "name", "providerID", "providerId", "provider_id", "provider"),
            ) if isinstance(decoded, dict) else None
            if nested:
                return nested
        if isinstance(value, dict):
            nested = _session_string(
                (value,),
                ("id", "name", "providerID", "providerId", "provider_id", "provider"),
            )
            if nested:
                return nested
    return None


def _session_agent_value(value, depth=0):
    if depth > 5:
        return None
    if isinstance(value, str) and value:
        if _session_json_text(value):
            decoded = _session_decoded(value)
            if decoded is not None and decoded != value:
                return _session_agent_value(decoded, depth + 1)
            return None
        return value
    if isinstance(value, dict):
        nested = _session_string(
            (value,),
            ("id", "slug", "agentID", "agentId", "agent_id", "name",
             "agent", "agentName", "agent_name", "mode"),
        )
        if nested:
            return nested
        for key in _SESSION_NESTED_METADATA_KEYS:
            for child in _session_items((value,), (key,)):
                if isinstance(child, (dict, str)):
                    nested = _session_agent_value(child, depth + 1)
                    if nested:
                        return nested
    return None


def _session_agent(sources):
    for value in _session_items(sources, _SESSION_AGENT_KEYS):
        agent = _session_agent_value(value)
        if agent:
            return agent
    return None


def _session_model_value(value, depth=0):
    if depth > 5:
        return None
    if isinstance(value, str) and value:
        if _session_json_text(value):
            decoded = _session_decoded(value)
            if decoded is not None and decoded != value:
                return _session_model_value(decoded, depth + 1)
            return None
        return value
    if isinstance(value, dict):
        direct = _session_string(
            (value,), ("modelID", "modelId", "model_id", "id", "model", "name")
        )
        if direct:
            return direct
        for key in _SESSION_NESTED_METADATA_KEYS:
            for child in _session_items((value,), (key,)):
                if isinstance(child, (dict, str)):
                    nested = _session_model_value(child, depth + 1)
                    if nested:
                        return nested
    return None


def _session_role(sources):
    for key in (
        "role", "roleType", "roleName", "messageRole", "messageType",
        "type", "kind", "sender", "author", "speaker",
    ):
        for value in _session_items(sources, (key,)):
            if not isinstance(value, str):
                continue
            role = value.strip().lower()
            if role in ("user", "assistant"):
                return role
    return None


def _session_session_id(sources):
    value = _session_string(
        sources, ("sessionID", "sessionId", "session_id", "session")
    )
    if value:
        return value
    for value in _session_items(sources, ("session", "sessionRef", "session_ref")):
        if isinstance(value, dict):
            nested = _session_string(
                (value,), ("id", "sessionID", "sessionId", "session_id")
            )
            if nested:
                return nested
        elif isinstance(value, str) and _session_json_text(value):
            decoded = _session_decoded(value)
            if isinstance(decoded, dict):
                nested = _session_string(
                    (decoded,), ("id", "sessionID", "sessionId", "session_id")
                )
                if nested:
                    return nested
    return None


def _session_model(sources):
    provider = _session_provider(sources)
    model = _session_string(sources, _SESSION_MODEL_ID_KEYS)
    if not model:
        for value in _session_items(sources, _SESSION_MODEL_OBJECT_KEYS):
            value = _session_decoded(value)
            candidate = _session_model_value(value)
            if candidate:
                if provider is None and isinstance(value, dict):
                    provider = _session_provider((value,))
                model = candidate
                break
    if isinstance(provider, str) and isinstance(model, str) and model.startswith(provider + "/"):
        model = model[len(provider) + 1:]
    elif (not isinstance(provider, str) or not provider) and isinstance(model, str) and "/" in model:
        provider, model = model.split("/", 1)
    return (
        provider if isinstance(provider, str) and provider else None,
        model if isinstance(model, str) and model else None,
    )


def _session_sources(record, *, native=False):
    parsed = []
    seen = set()

    def add(value, depth):
        if depth > _SESSION_MAX_JSON_DEPTH:
            return
        for _ in range(3):
            if not isinstance(value, str) or not _session_json_text(value):
                break
            if len(value) > _MAX_SESSION_JSON:
                return
            try:
                value = json.loads(value, object_pairs_hook=_unique_pairs)
            except (ValueError, RecursionError):
                return
        if isinstance(value, list):
            for item in value[:_SESSION_MAX_JSON_ITEMS]:
                if isinstance(item, (dict, list, str)):
                    add(item, depth + 1)
            return
        if not isinstance(value, dict):
            return
        marker = id(value)
        if marker in seen:
            return
        seen.add(marker)
        parsed.append(value)
        for key, child in value.items():
            if not isinstance(key, str) or key.casefold() in _SESSION_SKIP_KEYS:
                continue
            if native and _session_key(key) not in _SESSION_NATIVE_WRAPPERS:
                continue
            if isinstance(child, (dict, list, str)):
                add(child, depth + 1)

    def parse_column(raw):
        if not isinstance(raw, str) or len(raw) > _MAX_SESSION_JSON:
            return
        if not _session_json_text(raw):
            return
        try:
            value = json.loads(raw, object_pairs_hook=_unique_pairs)
        except (ValueError, RecursionError):
            return
        add(value, 0)

    if native:
        parse_column(record.get("data"))
        return [record, *parsed]

    # Trusted metadata columns precede a message-envelope content column, and
    # none of the skipped fields is traversed as nested message metadata.
    for key, raw in record.items():
        if not isinstance(key, str):
            continue
        lowered = key.casefold()
        if lowered in _SESSION_SKIP_KEYS:
            continue
        parse_column(raw)
    for key, raw in record.items():
        if not isinstance(key, str):
            continue
        if key.casefold() in _SESSION_ENVELOPE_KEYS:
            parse_column(raw)
    # Keep outer message metadata ahead of arbitrary nested payloads so a
    # prompt or tool payload cannot override the persisted selection.
    sources = [record]
    sources.extend(parsed)
    return sources


_SESSION_V2_MESSAGE_COLUMNS = frozenset({
    "id", "session_id", "type", "seq", "time_created", "time_updated", "data",
})


def _empty_session_result(code):
    return {
        "store_present": False,
        "session_found": False,
        "user_messages": 0,
        "assistant_messages": 0,
        "agent": None,
        "provider": None,
        "model": None,
    }, {
        "session_store": False,
        "session_found": False,
        "session_agent": False,
        "session_model": False,
        "session_assistant_model": False,
    }, [code]


def _inspect_session_store(database_path, session_id):
    if session_id is not None and (
        not isinstance(session_id, str)
        or not session_id
        or len(session_id) > 256
        or any(ch.isspace() for ch in session_id)
    ):
        raise ValueError("Expected a non-empty session identifier without whitespace.")
    path = Path(database_path)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return _empty_session_result("missing_session_store")
    except OSError:
        return _empty_session_result("unreadable_session_store")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return _empty_session_result("unsafe_session_store")

    connection = None
    sessions = {}
    users = []
    assistants = []
    ordinal = 0
    try:
        connection = sqlite3.connect(
            path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2
        )
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")  # Keep session and message rows in one WAL snapshot.
        raw_tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        tables = sorted(row[0] for row in raw_tables if isinstance(row[0], str))

        def is_part_table(name):
            lowered = name.casefold()
            return "part" in lowered and "message" not in lowered

        native_tables = {"session_message", "session_v2"}
        if native_tables <= set(tables):
            native_columns = {
                row[1] for row in connection.execute('PRAGMA table_info("session_message")')
            }
            if _SESSION_V2_MESSAGE_COLUMNS <= native_columns:
                # Other tables in this store (parts, tool state or legacy data)
                # cannot provide evidence of a native turn.
                tables = sorted(native_tables)

        ordered = [name for name in tables if not is_part_table(name)]
        ordered += [name for name in tables if is_part_table(name)]
        for table in ordered:
            if is_part_table(table) and users:
                break
            quoted = '"' + table.replace('"', '""') + '"'
            try:
                columns = [
                    row[1] for row in connection.execute(f"PRAGMA table_info({quoted})")
                ]
            except sqlite3.Error:
                continue
            if not columns:
                continue
            table_key = table.casefold()
            native_message = (
                table_key == "session_message"
                and _SESSION_V2_MESSAGE_COLUMNS <= set(columns)
            )
            native_session = table_key == "session_v2"
            try:
                cursor = connection.execute(f"SELECT rowid, * FROM {quoted}")
                has_rowid = True
                column_names = [item[0] for item in cursor.description][1:]
            except sqlite3.Error:
                try:
                    cursor = connection.execute(f"SELECT * FROM {quoted}")
                except sqlite3.Error:
                    continue
                has_rowid = False
                column_names = [item[0] for item in cursor.description]
            try:
                for row in cursor:
                    ordinal += 1
                    if ordinal > 500000:
                        break
                    values = row[1:] if has_rowid else row
                    record = {}
                    for column, value in zip(column_names, values):
                        if isinstance(value, bytes):
                            try:
                                value = value.decode("utf-8")
                            except UnicodeDecodeError:
                                continue
                        if value is None or isinstance(value, (str, int, float)):
                            record[column] = value
                    if native_session:
                        sources = [record]
                        role = None
                    else:
                        # The native discriminator is SQL type, not payload type.
                        if native_message:
                            role = _session_role(({"type": record.get("type")},))
                            if role is None:
                                continue
                        sources = _session_sources(record, native=native_message)
                        if not native_message:
                            role = _session_role(sources)
                    time_value = _session_time(sources)
                    stamp = _session_stamp(time_value, ordinal)
                    if role is None:
                        record_id = _session_value(sources, ("id",))
                        session_table = (
                            native_session or table_key in ("session", "sessions")
                            or table_key.endswith(("_session", "_sessions"))
                        )
                        if isinstance(record_id, str) and (
                            record_id.startswith("ses_") or session_table
                        ):
                            parent = _session_value(
                                sources, ("parentID", "parentId", "parent_id", "parent")
                            )
                            previous = sessions.get(record_id)
                            if previous is None or (
                                (native_session, stamp) > (previous["native"], previous["stamp"])
                            ):
                                sessions[record_id] = {
                                    "stamp": stamp,
                                    "native": native_session,
                                    "agent": _session_agent(sources) if native_session else None,
                                    "selection": (
                                        _session_model(sources) if native_session else (None, None)
                                    ),
                                    "parent": (
                                        parent if isinstance(parent, str) and parent
                                        else None
                                    ),
                                }
                        continue
                    session = (
                        record.get("session_id") if native_message else _session_session_id(sources)
                    )
                    agent_sources = model_sources = sources
                    if native_message:
                        # Keep explicit outer selections (including invalid ones)
                        # ahead of aliases in nested metadata.
                        agent_sources, model_sources = (), ()
                        for source in sources:
                            fields = {_session_key(key) for key in source}
                            if not agent_sources and not fields.isdisjoint(_SESSION_AGENT_FIELDS):
                                agent_sources = (source,)
                            if not model_sources and not fields.isdisjoint(_SESSION_SELECTION_KEYS):
                                model_sources = (source,)
                    agent = _session_agent(agent_sources)
                    provider, model = _session_model(model_sources)
                    seq = record.get("seq") if native_message else None
                    can_use_session_selection = native_message and role == "user" and len(sources) > 1
                    entry = {
                        "session": session if isinstance(session, str) and session else None,
                        "stamp": stamp,
                        "seq": seq if isinstance(seq, int) else None,
                        "agent": agent if isinstance(agent, str) and agent else None,
                        "provider": provider,
                        "model": model,
                        "session_agent": can_use_session_selection and not agent_sources,
                        "session_model": can_use_session_selection and not model_sources,
                    }
                    (users if role == "user" else assistants).append(entry)
            except sqlite3.Error:
                continue
    except (sqlite3.Error, OSError):
        return _empty_session_result("unreadable_session_store")
    finally:
        if connection is not None:
            connection.close()

    candidates = set(sessions)
    candidates.update(entry["session"] for entry in users if entry["session"])
    candidates.update(entry["session"] for entry in assistants if entry["session"])
    target = session_id
    if target is None:
        def latest_for(candidate):
            stamps = []
            if candidate in sessions:
                stamps.append(sessions[candidate]["stamp"])
            stamps.extend(
                entry["stamp"]
                for entry in users + assistants
                if entry["session"] == candidate
            )
            return max(stamps) if stamps else (-1, 0, -1)

        if candidates:
            roots = [
                candidate for candidate in candidates
                if candidate in sessions and not sessions[candidate]["parent"]
            ]
            if not roots:
                roots = [
                    candidate for candidate in candidates
                    if not (sessions.get(candidate) or {}).get("parent")
                ]
            pool = roots or list(candidates)
            target = max(sorted(pool), key=lambda item: (latest_for(item), item))

    failures = []
    checks = {
        "session_store": True,
        "session_found": False,
        "session_agent": False,
        "session_model": False,
        "session_assistant_model": False,
    }
    session_report = {
        "store_present": True,
        "session_found": False,
        "user_messages": 0,
        "assistant_messages": 0,
        "agent": None,
        "provider": None,
        "model": None,
    }
    user_messages = [entry for entry in users if target and entry["session"] == target]
    assistant_messages = [
        entry for entry in assistants if target and entry["session"] == target
    ]
    if not user_messages:
        failures.append(
            "missing_session_messages" if target in candidates
            else "missing_session"
        )
        return session_report, checks, sorted(set(failures))

    use_seq = all(entry["seq"] is not None for entry in user_messages + assistant_messages)

    def turn_order(entry):
        return entry["seq"] if use_seq else entry["stamp"]

    latest = max(user_messages, key=turn_order)
    agent, provider, model = latest["agent"], latest["provider"], latest["model"]
    stored = sessions.get(target)
    if stored and stored["native"]:
        # Native user rows can omit selection metadata. Only use the same
        # session's persisted selection, never config or the assistant's model.
        if latest["session_agent"]:
            agent = stored["agent"]
        if latest["session_model"]:
            provider, model = stored["selection"]
    checks["session_found"] = True
    session_report["session_found"] = True
    session_report["user_messages"] = len(user_messages)
    session_report["assistant_messages"] = len(assistant_messages)
    session_report["agent"] = _safe_label(agent)
    session_report["provider"] = _safe_label(provider)
    session_report["model"] = _safe_label(model)
    checks["session_agent"] = agent == "orchestrator"
    checks["session_model"] = provider == COMPANY_PROVIDER and model == "auto"
    if not checks["session_agent"]:
        failures.append("session_agent")
    if not checks["session_model"]:
        failures.append("session_model")
    after_user = [
        entry for entry in assistant_messages if turn_order(entry) > turn_order(latest)
    ]
    assistant_ok = bool(after_user)
    for entry in after_user:
        if entry["provider"] is None and entry["model"] is None:
            assistant_ok = False
            break
        if entry["provider"] != COMPANY_PROVIDER or entry["model"] != "auto":
            assistant_ok = False
            break
    checks["session_assistant_model"] = assistant_ok
    if not assistant_ok:
        failures.append("session_assistant_model")
    return session_report, checks, sorted(set(failures))


def check_desktop_session(config_path=None, gateway_path=None, database_path=None, *,
                          session_id=None, home=None, environ=None,
                          expected_models=None):
    """Read-only check of company-only config and a persisted OpenCode session."""
    env = os.environ if environ is None else environ
    home_path = _default_home(home, env)
    company = check_company_config(
        config_path,
        gateway_path,
        home=home_path,
        environ=env,
        expected_models=expected_models,
    )
    database = (
        Path(database_path) if database_path is not None
        else _default_database_path(home_path, env)
    )
    session_report, session_checks, session_failures = _inspect_session_store(
        database, session_id
    )
    checks = {"company_config": company["ok"], **session_checks}
    failures = sorted(set(company["failures"]) | set(session_failures))
    return {
        "mode": "desktop-session-check",
        "read_only": True,
        "ok": not failures and all(checks.values()),
        "checks": checks,
        "failures": failures,
        "company": company,
        "session": session_report,
    }


check_desktop = check_desktop_session


def main(argv=None):
    if __name__ == "__main__":
        sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=("check", "install", "uninstall", "rollback",
                 "check-company", "check-desktop"),
    )
    parser.add_argument("--target", type=Path)
    parser.add_argument("--tarball", type=Path, help="Verified pinned package archive for install")
    parser.add_argument("--config", type=Path, help="OpenCode client config for company checks")
    parser.add_argument("--gateway", type=Path, help="LiteLLM gateway profile for company checks")
    parser.add_argument("--database", type=Path, help="Read-only OpenCode session database")
    parser.add_argument("--session", dest="session_id", help="Persisted session identifier to inspect")
    parser.add_argument(
        "--model-alias", action="append", default=[],
        help="Require an exact company client model roster (repeatable)",
    )
    args = parser.parse_args(argv)
    package_action = args.action in ("check", "install", "uninstall", "rollback")
    if package_action:
        if args.target is None:
            parser.error(f"{args.action} requires --target")
        if any((args.config, args.gateway, args.database, args.session_id, args.model_alias)):
            parser.error("config and session options are only valid for company checks")
    else:
        if args.target is not None or args.tarball is not None:
            parser.error("--target and --tarball are not valid for company checks")
        if args.action == "check-company" and (args.database or args.session_id):
            parser.error("--database and --session are only valid for check-desktop")
    if args.tarball is not None and args.action != "install":
        parser.error("--tarball is only valid for install")
    try:
        if args.action == "check":
            report = check(args.target)
        elif args.action == "install":
            report = install(args.target, args.tarball)
        elif args.action == "uninstall":
            report = uninstall(args.target)
        elif args.action == "rollback":
            report = rollback(args.target)
        elif args.action == "check-company":
            report = check_company_config(
                args.config, args.gateway,
                expected_models=args.model_alias or None,
            )
        else:
            report = check_desktop_session(
                args.config, args.gateway, args.database,
                session_id=args.session_id,
                expected_models=args.model_alias or None,
            )
    except (GsdInstallError, OSError, ValueError, RecursionError) as exc:
        print(f"Cannot {args.action} GSD Core: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
