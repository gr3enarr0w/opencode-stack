#!/usr/bin/env python3
"""Capture, preview, and restore a small local checkpoint of approved files.

The checkpoint is a compatibility fallback for changes made through an agent:
it captures only the explicitly named paths, refuses unsafe filesystem
objects, and never rewrites a path until the operator has reviewed a preview.
A restore with drift requires both confirmation and --force. Missing or
corrupt captured content always blocks restoration.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import sys
from typing import Iterator, Sequence

FORMAT = "gateway-rollback-checkpoint-v1"
MANIFEST = "manifest.json"
OBJECTS = "objects"
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
_CHUNK_SIZE = 1024 * 1024
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


class RollbackError(ValueError):
    """The checkpoint cannot be captured or restored safely."""


class CaptureError(RollbackError):
    """One or more approved paths cannot be captured safely."""


class CheckpointError(RollbackError):
    """The saved checkpoint is invalid, incomplete, or belongs elsewhere."""


class ConfirmationRequired(RollbackError):
    """Restore needs an explicit operator confirmation after preview."""

    def __init__(self, preview: "RestorePreview"):
        super().__init__("review the restore preview before confirming")
        self.preview = preview


class DriftDetected(RollbackError):
    """Current files differ from the checkpoint; --force is also required."""

    def __init__(self, preview: "RestorePreview"):
        super().__init__("files changed since capture; review and use --force")
        self.preview = preview


class RestoreBlocked(RollbackError):
    """Missing capture or an unsafe current path makes restore impossible."""

    def __init__(self, message: str, preview: "RestorePreview"):
        super().__init__(message)
        self.preview = preview


class StalePreview(RollbackError):
    """The confirmation token is missing or does not match the current preview."""

    def __init__(self, message: str, preview: "RestorePreview"):
        super().__init__(message)
        self.preview = preview


class RestoreFailed(RollbackError):
    """Restore failed partway through; diagnostics report recovery results."""

    def __init__(
        self,
        message: str,
        *,
        preview: "RestorePreview",
        failed_path: str,
        failed_action: str,
        failed_error: str,
        restored_before_failure: Sequence[str],
        recovered: Sequence[str],
        unrecovered: Sequence[str],
        recovery_errors: Sequence[str],
    ):
        super().__init__(message)
        self.preview = preview
        self.failed_path = failed_path
        self.failed_action = failed_action
        self.failed_error = failed_error
        self.restored_before_failure = tuple(restored_before_failure)
        self.recovered = tuple(recovered)
        self.unrecovered = tuple(unrecovered)
        self.recovery_errors = tuple(recovery_errors)

    def as_dict(self) -> dict:
        return {
            "failed_path": self.failed_path,
            "failed_action": self.failed_action,
            "failed_error": self.failed_error,
            "restored_before_failure": list(self.restored_before_failure),
            "recovered": list(self.recovered),
            "unrecovered": list(self.unrecovered),
            "recovery_errors": list(self.recovery_errors),
            "preview": self.preview.as_dict(),
        }


@dataclass(frozen=True)
class PathPreview:
    path: str
    checkpoint_state: str
    current_state: str
    capture_state: str
    status: str
    action: str
    drift: bool
    warning: str | None = None


@dataclass(frozen=True)
class RestorePreview:
    root: str
    checkpoint_created: str
    paths: tuple[PathPreview, ...]
    warnings: tuple[str, ...]
    errors: tuple[str, ...]
    requires_force: bool
    can_restore: bool
    token: str

    def as_dict(self) -> dict:
        return {
            "root": self.root,
            "checkpoint_created": self.checkpoint_created,
            "paths": [asdict(path) for path in self.paths],
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "requires_force": self.requires_force,
            "can_restore": self.can_restore,
            "token": self.token,
        }


@dataclass(frozen=True)
class RestoreResult:
    root: str
    restored: tuple[str, ...]
    warnings: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "root": self.root,
            "restored": list(self.restored),
            "warnings": list(self.warnings),
        }


def _root_path(root: str | os.PathLike[str]) -> str:
    try:
        raw = os.fspath(root)
    except TypeError as exc:
        raise RollbackError("invalid checkout root") from exc
    if (
        not isinstance(raw, str)
        or not raw
        or "\x00" in raw
        or not os.path.isabs(raw)
        or raw.startswith("//")
        or os.path.normpath(raw) != raw
        or os.path.dirname(raw) == raw
    ):
        raise RollbackError("unsafe checkout root")
    return raw


def _checkout_identity(root: str | os.PathLike[str]) -> str:
    raw = _root_path(root)
    return os.path.realpath(raw)


def _canonical_paths(paths: Sequence[str]) -> tuple[str, ...]:
    if isinstance(paths, (str, bytes)) or not isinstance(paths, Sequence):
        raise RollbackError("paths must be a sequence")
    if not paths:
        raise RollbackError("at least one path is required")
    result: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        if (
            not isinstance(raw, str)
            or not raw
            or "\x00" in raw
            or "\\" in raw
            or raw.startswith(("/", "~"))
            or raw[1:2] == ":"
            or raw.endswith("/")
        ):
            raise RollbackError(f"noncanonical path: {raw!r}")
        components = raw.split("/")
        if any(
            not part or part in (".", "..") or part.casefold() == ".git"
            for part in components
        ):
            raise RollbackError(f"noncanonical path: {raw}")
        if raw.casefold() in seen:
            raise RollbackError(f"duplicate path: {raw}")
        seen.add(raw.casefold())
        try:
            raw.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise RollbackError("path is not valid UTF-8") from exc
        result.append(raw)
    return tuple(sorted(result))


@contextmanager
def _open_root(root: str | os.PathLike[str]) -> Iterator[int]:
    raw = _root_path(root)
    try:
        fd = os.open(raw, _DIRECTORY_FLAGS)
    except OSError as exc:
        raise RollbackError("unsafe or missing checkout root") from exc
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise RollbackError("checkout root is not a directory")
        yield fd
    finally:
        os.close(fd)


def _read_current(
    root_fd: int, path: str, *, limit: int | None = None
) -> tuple[str, bytes | None, int | None, str | None]:
    """Return (state, content, mode, error); state is missing/present/unsafe."""
    components = path.split("/")
    current = os.dup(root_fd)
    try:
        for component in components[:-1]:
            try:
                child = os.open(component, _DIRECTORY_FLAGS, dir_fd=current)
            except FileNotFoundError:
                return "missing", None, None, None
            except OSError:
                return "unsafe", None, None, f"unsafe parent: {path}"
            os.close(current)
            current = child
        name = components[-1]
        try:
            before = os.stat(name, dir_fd=current, follow_symlinks=False)
        except FileNotFoundError:
            return "missing", None, None, None
        except OSError:
            return "unsafe", None, None, f"cannot inspect: {path}"
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
            return "unsafe", None, None, f"not a regular file: {path}"
        if before.st_nlink != 1:
            return "unsafe", None, None, f"hardlinked file: {path}"
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=current)
        except OSError:
            return "unsafe", None, None, f"cannot safely open: {path}"
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino)
            ):
                return "unsafe", None, None, f"file changed while opening: {path}"
            chunks = bytearray()
            total = 0
            while True:
                wanted = _CHUNK_SIZE
                if limit is not None:
                    wanted = min(wanted, limit - total + 1)
                    if wanted <= 0:
                        return "unsafe", None, None, f"capture exceeds size limit: {path}"
                chunk = os.read(fd, wanted)
                if not chunk:
                    break
                total += len(chunk)
                if limit is not None and total > limit:
                    return "unsafe", None, None, f"capture exceeds size limit: {path}"
                chunks.extend(chunk)
            after = os.fstat(fd)
            if (
                after.st_dev,
                after.st_ino,
                after.st_mode,
                after.st_size,
                after.st_nlink,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ) != (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_size,
                info.st_nlink,
                info.st_mtime_ns,
                info.st_ctime_ns,
            ) or total != info.st_size:
                return "unsafe", None, None, f"file changed while reading: {path}"
            return "present", bytes(chunks), stat.S_IMODE(info.st_mode), None
        finally:
            os.close(fd)
    finally:
        os.close(current)


def _manifest_digest(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _validate_store(store: str | os.PathLike[str]) -> str:
    raw = _root_path(store)
    if os.path.lexists(raw):
        try:
            info = os.lstat(raw)
        except OSError as exc:
            raise CheckpointError("cannot inspect checkpoint store") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise CheckpointError("checkpoint store is not a safe directory")
    return raw


def create_checkpoint(
    root: str | os.PathLike[str],
    store: str | os.PathLike[str],
    paths: Sequence[str],
    *,
    allow_missing: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict:
    """Capture approved paths into a new store directory.

    Capture is all-or-nothing: unsafe objects, unreadable files, disallowed
    missing paths, duplicate paths and size overruns leave no checkpoint behind.
    """
    if type(allow_missing) is not bool:
        raise CaptureError("invalid missing-path mode")
    if type(max_bytes) is not int or max_bytes < 0:
        raise CaptureError("invalid capture size limit")
    canonical = _canonical_paths(paths)
    root_raw = _root_path(root)
    store_raw = _validate_store(store)
    if os.path.lexists(store_raw):
        raise CheckpointError("checkpoint store already exists")
    parent = os.path.dirname(store_raw)
    if not os.path.isdir(parent):
        raise CheckpointError("checkpoint store parent does not exist")
    staging = os.path.join(parent, f".{os.path.basename(store_raw)}-{secrets.token_hex(6)}")
    try:
        os.mkdir(staging, 0o700)
        objects = os.path.join(staging, OBJECTS)
        os.mkdir(objects, 0o700)
        entries: list[dict] = []
        total = 0
        with _open_root(root_raw) as root_fd:
            for path in canonical:
                state, content, mode, error = _read_current(
                    root_fd, path, limit=max_bytes - total
                )
                if state == "missing":
                    if not allow_missing:
                        raise CaptureError(f"missing path: {path}")
                    entries.append({"path": path, "state": "missing"})
                    continue
                if state != "present" or content is None or mode is None:
                    raise CaptureError(error or f"cannot capture path: {path}")
                total += len(content)
                if total > max_bytes:
                    raise CaptureError(f"capture exceeds size limit: {path}")
                digest = hashlib.sha256(content).hexdigest()
                object_path = os.path.join(objects, digest)
                if not os.path.exists(object_path):
                    fd = os.open(
                        object_path,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                        0o600,
                    )
                    try:
                        view = memoryview(content)
                        while view:
                            written = os.write(fd, view)
                            view = view[written:]
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                entries.append(
                    {
                        "path": path,
                        "state": "regular",
                        "mode": mode,
                        "size": len(content),
                        "sha256": digest,
                    }
                )
        payload = {
            "format": FORMAT,
            "root": _checkout_identity(root_raw),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "paths": entries,
        }
        manifest = {**payload, "manifest_sha256": _manifest_digest(payload)}
        manifest_path = os.path.join(staging, MANIFEST)
        fd = os.open(
            manifest_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            encoded = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
            view = memoryview(encoded)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(staging, store_raw)
        staging = ""
        return manifest
    except CaptureError:
        raise
    except RollbackError:
        raise
    except OSError as exc:
        raise CaptureError("checkpoint capture failed") from exc
    finally:
        if staging and os.path.lexists(staging):
            shutil.rmtree(staging, ignore_errors=True)


def load_checkpoint(store: str | os.PathLike[str]) -> dict:
    """Read and validate checkpoint metadata and its manifest digest."""
    store_raw = _validate_store(store)
    if not os.path.isdir(store_raw):
        raise CheckpointError("checkpoint store is missing")
    manifest_path = os.path.join(store_raw, MANIFEST)
    try:
        info = os.lstat(manifest_path)
    except FileNotFoundError as exc:
        raise CheckpointError("checkpoint manifest is missing") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise CheckpointError("unsafe checkpoint manifest")
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CheckpointError("invalid checkpoint manifest") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise CheckpointError("unsupported checkpoint format")
    digest = manifest.get("manifest_sha256")
    payload = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    if not isinstance(digest, str) or digest != _manifest_digest(payload):
        raise CheckpointError("checkpoint manifest digest mismatch")
    entries = manifest.get("paths")
    if not isinstance(entries, list) or not entries:
        raise CheckpointError("checkpoint manifest has no paths")
    if not all(isinstance(entry, dict) for entry in entries):
        raise CheckpointError("checkpoint manifest paths are invalid")
    try:
        canonical = _canonical_paths([entry.get("path") for entry in entries])
    except RollbackError as exc:
        raise CheckpointError("checkpoint manifest paths are invalid") from None
    by_path = {entry.get("path"): entry for entry in entries}
    if len(by_path) != len(entries) or tuple(sorted(by_path)) != canonical:
        raise CheckpointError("checkpoint manifest paths are invalid")
    for entry in entries:
        state = entry.get("state")
        if state == "missing":
            if set(entry) != {"path", "state"}:
                raise CheckpointError("invalid missing-path record")
        elif state == "regular":
            if (
                set(entry) != {"path", "state", "mode", "size", "sha256"}
                or type(entry.get("mode")) is not int
                or not 0 <= entry["mode"] <= 0o7777
                or type(entry.get("size")) is not int
                or entry["size"] < 0
                or not isinstance(entry.get("sha256"), str)
                or len(entry["sha256"]) != 64
            ):
                raise CheckpointError("invalid regular-file record")
            try:
                int(entry["sha256"], 16)
            except ValueError as exc:
                raise CheckpointError("invalid file digest") from exc
        else:
            raise CheckpointError("unknown checkpoint path state")
    if not isinstance(manifest.get("root"), str) or not os.path.isabs(manifest["root"]):
        raise CheckpointError("checkpoint root is missing")
    if not isinstance(manifest.get("created_at"), str):
        raise CheckpointError("checkpoint timestamp is missing")
    return manifest


def _read_object(store_raw: str, digest: str, size: int) -> tuple[str, bytes | None]:
    objects = os.path.join(store_raw, OBJECTS)
    try:
        objects_info = os.lstat(objects)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "corrupt", None
    if stat.S_ISLNK(objects_info.st_mode) or not stat.S_ISDIR(objects_info.st_mode):
        return "corrupt", None
    path = os.path.join(objects, digest)
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "corrupt", None
    if (
        stat.S_ISLNK(before.st_mode)
        or not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_size != size
    ):
        return "corrupt", None
    try:
        fd = os.open(path, _FILE_FLAGS)
    except OSError:
        return "corrupt", None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino)
            or info.st_size != size
        ):
            return "corrupt", None
        data = bytearray()
        while True:
            chunk = os.read(fd, _CHUNK_SIZE)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > size:
                return "corrupt", None
    except OSError:
        return "corrupt", None
    finally:
        os.close(fd)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        return "corrupt", None
    return "ok", bytes(data)


def _build_preview(
    root: str | os.PathLike[str], store: str | os.PathLike[str]
) -> tuple[RestorePreview, dict[str, tuple[str, bytes | None, int | None]]]:
    root_raw = _root_path(root)
    store_raw = _validate_store(store)
    manifest = load_checkpoint(store_raw)
    if _checkout_identity(root_raw) != manifest["root"]:
        raise CheckpointError("checkpoint belongs to a different checkout root")
    items: list[PathPreview] = []
    warnings: list[str] = []
    errors: list[str] = []
    current_states: dict[str, tuple[str, bytes | None, int | None]] = {}
    current_fingerprints: dict[str, tuple[str | None, int | None]] = {}
    with _open_root(root_raw) as root_fd:
        for entry in manifest["paths"]:
            path = entry["path"]
            checkpoint_state = entry["state"]
            if checkpoint_state == "regular":
                capture_state, data = _read_object(
                    store_raw, entry["sha256"], entry["size"]
                )
            else:
                capture_state, data = "ok", None
            current_state, current, current_mode, current_error = _read_current(
                root_fd, path
            )
            if (
                current_state == "present"
                and current is not None
                and current_mode is not None
            ):
                current_states[path] = ("present", current, current_mode)
                current_fingerprints[path] = (
                    hashlib.sha256(current).hexdigest(),
                    current_mode,
                )
            else:
                current_states[path] = (current_state, None, None)
                current_fingerprints[path] = (None, None)
            if current_state == "unsafe":
                warning = f"unsafe current path: {current_error or path}"
                errors.append(warning)
                items.append(
                    PathPreview(
                        path, checkpoint_state, current_state, capture_state,
                        "unsafe_current", "blocked", True, warning,
                    )
                )
                warnings.append(warning)
                continue
            if capture_state != "ok":
                warning = (
                    f"missing capture: {path} object is {capture_state}; "
                    "restore is blocked"
                )
                warnings.append(warning)
                errors.append(warning)
                items.append(
                    PathPreview(
                        path, checkpoint_state, current_state, capture_state,
                        "missing_capture", "blocked", True, warning,
                    )
                )
                continue
            if checkpoint_state == "missing":
                if current_state == "missing":
                    items.append(
                        PathPreview(
                            path, "missing", "missing", "ok", "unchanged", "keep",
                            False, None,
                        )
                    )
                else:
                    warning = f"drift: {path} exists now but was missing at capture"
                    warnings.append(warning)
                    items.append(
                        PathPreview(
                            path, "missing", "present", "ok",
                            "created_since_capture", "remove", True, warning,
                        )
                    )
                continue
            if current_state == "missing":
                warning = f"drift: {path} is missing since capture"
                warnings.append(warning)
                items.append(
                    PathPreview(
                        path, "regular", "missing", "ok", "current_missing",
                        "write", True, warning,
                    )
                )
                continue
            assert current is not None and current_mode is not None
            if current == data and current_mode == entry["mode"]:
                items.append(
                    PathPreview(
                        path, "regular", "present", "ok", "unchanged", "keep",
                        False, None,
                    )
                )
            else:
                warning = f"drift: {path} changed since capture"
                warnings.append(warning)
                items.append(
                    PathPreview(
                        path, "regular", "present", "ok", "modified",
                        "write", True, warning,
                    )
                )
    requires_force = any(item.drift for item in items)
    can_restore = not errors
    records = []
    for item in items:
        current_digest, current_mode = current_fingerprints[item.path]
        records.append(
            {
                "path": item.path,
                "checkpoint_state": item.checkpoint_state,
                "current_state": item.current_state,
                "current_sha256": current_digest,
                "current_mode": current_mode,
                "capture_state": item.capture_state,
                "status": item.status,
                "action": item.action,
                "drift": item.drift,
                "warning": item.warning,
            }
        )
    token = _manifest_digest(
        {
            "format": FORMAT,
            "root": root_raw,
            "checkpoint_root": manifest["root"],
            "manifest_sha256": manifest["manifest_sha256"],
            "paths": records,
            "warnings": warnings,
            "errors": errors,
            "requires_force": requires_force,
            "can_restore": can_restore,
        }
    )
    preview = RestorePreview(
        root=root_raw,
        checkpoint_created=str(manifest["created_at"]),
        paths=tuple(items),
        warnings=tuple(warnings),
        errors=tuple(errors),
        requires_force=requires_force,
        can_restore=can_restore,
        token=token,
    )
    return preview, current_states


def preview_restore(
    root: str | os.PathLike[str], store: str | os.PathLike[str]
) -> RestorePreview:
    """Show what restore would do, including drift and missing capture."""
    return _build_preview(root, store)[0]


def _open_parent(root_fd: int, path: str, *, create: bool) -> tuple[int, str]:
    component_list = path.split("/")
    current = os.dup(root_fd)
    try:
        for component in component_list[:-1]:
            try:
                child = os.open(component, _DIRECTORY_FLAGS, dir_fd=current)
            except FileNotFoundError:
                if not create:
                    raise RollbackError(f"missing parent directory for {path}")
                os.mkdir(component, 0o755, dir_fd=current)
                child = os.open(component, _DIRECTORY_FLAGS, dir_fd=current)
            os.close(current)
            current = child
        return current, component_list[-1]
    except Exception:
        os.close(current)
        raise


def _write_restored(root_fd: int, path: str, data: bytes, mode: int) -> None:
    parent, name = _open_parent(root_fd, path, create=True)
    try:
        try:
            existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        except OSError as exc:
            raise RollbackError(f"cannot inspect restore target: {path}") from exc
        if existing is not None and (
            stat.S_ISLNK(existing.st_mode)
            or not stat.S_ISREG(existing.st_mode)
            or existing.st_nlink != 1
        ):
            raise RollbackError(f"unsafe restore target: {path}")
        temp_name = f".gateway-rollback-{secrets.token_hex(8)}"
        replaced = False
        try:
            fd = os.open(
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=parent,
            )
            try:
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fchmod(fd, mode)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temp_name, name, src_dir_fd=parent, dst_dir_fd=parent)
            replaced = True
        finally:
            if not replaced:
                try:
                    os.unlink(temp_name, dir_fd=parent)
                except OSError:
                    pass
    finally:
        os.close(parent)


def _remove_restored(root_fd: int, path: str) -> None:
    parent, name = _open_parent(root_fd, path, create=False)
    try:
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise RollbackError(f"unsafe restore target: {path}")
        os.unlink(name, dir_fd=parent)
    finally:
        os.close(parent)


def restore_checkpoint(
    root: str | os.PathLike[str],
    store: str | os.PathLike[str],
    *,
    confirm: bool = False,
    force: bool = False,
    token: str | None = None,
) -> RestoreResult:
    """Restore after preview; confirmation token binds the reviewed state.

    Drift needs the reviewed token plus force. Missing capture or an unsafe
    current path blocks restoration. If a write fails partway through, paths
    already changed are rolled back and the failure reports the recovery result.
    """
    if type(confirm) is not bool or type(force) is not bool:
        raise RollbackError("invalid confirmation mode")
    if token is not None and not isinstance(token, str):
        raise RollbackError("invalid confirmation token")
    store_raw = _validate_store(store)
    preview, current_states = _build_preview(root, store_raw)
    if not confirm:
        raise ConfirmationRequired(preview)
    if not preview.can_restore:
        raise RestoreBlocked("checkpoint capture is incomplete or unsafe", preview)
    modifies = any(item.action in ("write", "remove") for item in preview.paths)
    if modifies:
        if not token:
            raise StalePreview(
                "confirmation token is required to modify files; "
                "preview again before confirming",
                preview,
            )
        if token != preview.token:
            raise StalePreview(
                "restore preview is stale; files or checkpoint changed since "
                "preview; preview again before confirming",
                preview,
            )
    if preview.requires_force and not force:
        raise DriftDetected(preview)
    manifest = load_checkpoint(store_raw)
    objects: dict[str, bytes] = {}
    for entry in manifest["paths"]:
        if entry["state"] == "regular" and entry["sha256"] not in objects:
            state, data = _read_object(store_raw, entry["sha256"], entry["size"])
            if state != "ok" or data is None:
                raise CheckpointError(f"missing capture for {entry['path']}")
            objects[entry["sha256"]] = data
    actions = {item.path: item for item in preview.paths}
    snapshots = {
        item.path: current_states[item.path]
        for item in preview.paths
        if item.action in ("write", "remove")
    }
    restored: list[str] = []
    completed: list[tuple[str, str, tuple[str, bytes | None, int | None]]] = []
    with _open_root(root) as root_fd:
        for entry in manifest["paths"]:
            path = entry["path"]
            action = actions[path].action
            if action not in ("write", "remove"):
                continue
            snapshot = snapshots[path]
            try:
                if action == "write":
                    assert entry["state"] == "regular"
                    _write_restored(
                        root_fd, path, objects[entry["sha256"]], entry["mode"]
                    )
                else:
                    _remove_restored(root_fd, path)
            except (RollbackError, OSError) as exc:
                failed_error = str(exc) or exc.__class__.__name__
                recovered: list[str] = []
                unrecovered: list[str] = []
                recovery_errors: list[str] = []
                for done_path, _done_action, done_snapshot in reversed(completed):
                    state, data, mode = done_snapshot
                    try:
                        if state == "present":
                            assert data is not None and mode is not None
                            _write_restored(root_fd, done_path, data, mode)
                        elif state == "missing":
                            _remove_restored(root_fd, done_path)
                        else:
                            raise RollbackError(
                                f"unsupported recovery state for {done_path}"
                            )
                        recovered.append(done_path)
                    except (RollbackError, OSError) as recovery_exc:
                        unrecovered.append(done_path)
                        recovery_errors.append(f"{done_path}: {recovery_exc}")
                message = f"restore {action} failed for {path}: {failed_error}"
                if not completed:
                    message += "; no files were changed"
                elif not unrecovered:
                    message += (
                        f"; rolled back {len(recovered)} previously restored "
                        f"path(s): {', '.join(recovered)}; checkout unchanged"
                    )
                else:
                    message += (
                        f"; partial restore: rolled back {len(recovered)} path(s)"
                    )
                    if recovered:
                        message += f": {', '.join(recovered)}"
                    message += (
                        f"; could not roll back {len(unrecovered)} path(s): "
                        f"{', '.join(unrecovered)}"
                    )
                    if recovery_errors:
                        message += (
                            f"; recovery errors: {'; '.join(recovery_errors)}"
                        )
                    message += (
                        "; inspect the affected paths and preview again before "
                        "retrying"
                    )
                raise RestoreFailed(
                    message,
                    preview=preview,
                    failed_path=path,
                    failed_action=action,
                    failed_error=failed_error,
                    restored_before_failure=[done for done, _, _ in completed],
                    recovered=recovered,
                    unrecovered=unrecovered,
                    recovery_errors=recovery_errors,
                ) from exc
            completed.append((path, action, snapshot))
            restored.append(path)
    return RestoreResult(
        root=_root_path(root), restored=tuple(restored), warnings=preview.warnings
    )


def verify_checkpoint(
    root: str | os.PathLike[str], store: str | os.PathLike[str]
) -> dict:
    """Return an independent status check without changing any file."""
    preview = preview_restore(root, store)
    matches = preview.can_restore and not preview.requires_force
    return {
        "matches_checkpoint": matches,
        "can_restore": preview.can_restore,
        "requires_force": preview.requires_force,
        "warnings": list(preview.warnings),
        "errors": list(preview.errors),
        "paths": [asdict(item) for item in preview.paths],
    }


def _print_json(value: object) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="capture approved paths")
    create.add_argument("--root", required=True, type=Path)
    create.add_argument("--store", required=True, type=Path)
    create.add_argument("--path", action="append", required=True)
    create.add_argument("--allow-missing", action="store_true")
    create.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    for name in ("preview", "verify"):
        command = commands.add_parser(name)
        command.add_argument("--root", required=True, type=Path)
        command.add_argument("--store", required=True, type=Path)
    restore = commands.add_parser("restore", help="restore a reviewed checkpoint")
    restore.add_argument("--root", required=True, type=Path)
    restore.add_argument("--store", required=True, type=Path)
    restore.add_argument("--confirm", action="store_true")
    restore.add_argument("--force", action="store_true")
    restore.add_argument("--token")
    args = parser.parse_args(argv)
    root = Path(os.path.abspath(str(args.root)))
    store = Path(os.path.abspath(str(args.store)))
    try:
        if args.command == "create":
            manifest = create_checkpoint(
                root,
                store,
                args.path,
                allow_missing=args.allow_missing,
                max_bytes=args.max_bytes,
            )
            _print_json(manifest)
        elif args.command == "preview":
            _print_json(preview_restore(root, store).as_dict())
        elif args.command == "verify":
            _print_json(verify_checkpoint(root, store))
        else:
            result = restore_checkpoint(
                root,
                store,
                confirm=args.confirm,
                force=args.force,
                token=args.token,
            )
            _print_json(result.as_dict())
        return 0
    except RestoreFailed as exc:
        _print_json(exc.as_dict())
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (ConfirmationRequired, DriftDetected, RestoreBlocked, StalePreview) as exc:
        _print_json(exc.preview.as_dict())
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except RollbackError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
