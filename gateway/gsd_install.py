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
import stat
import sys
import tarfile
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


def main(argv=None):
    if __name__ == "__main__":
        sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "install", "uninstall", "rollback"))
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--tarball", type=Path, help="Verified pinned package archive for install")
    args = parser.parse_args(argv)
    if args.tarball is not None and args.action != "install":
        parser.error("--tarball is only valid for install")
    try:
        if args.action == "check":
            report = check(args.target)
        elif args.action == "install":
            report = install(args.target, args.tarball)
        elif args.action == "uninstall":
            report = uninstall(args.target)
        else:
            report = rollback(args.target)
    except (GsdInstallError, OSError, ValueError, RecursionError) as exc:
        print(f"Cannot {args.action} GSD Core: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
