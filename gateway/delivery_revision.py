"""Derive delivery scope and revision digests without invoking git.

Only the explicitly approved relative paths are inspected.  Missing paths are
part of the revision, so creating or deleting one changes the digest.
"""

import hashlib
import os
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace

if __package__:
    from .delivery_evidence import (
        Acceptance,
        Candidate,
        CriterionEvidence,
        ReviewEvidence,
        check_acceptance,
    )
else:
    from delivery_evidence import (
        Acceptance,
        Candidate,
        CriterionEvidence,
        ReviewEvidence,
        check_acceptance,
    )

_CHUNK_SIZE = 1024 * 1024
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


class RevisionBindingError(ValueError):
    """The approved scope cannot be bound safely to this checkout."""


def _add_field(digest, value: bytes) -> None:
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


def _path_bytes(path: str) -> bytes:
    try:
        return path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RevisionBindingError("invalid approved path") from exc


def _approved_paths(approved_paths: Sequence[str]) -> tuple[str, ...]:
    if isinstance(approved_paths, (str, bytes)) or not isinstance(
        approved_paths, Sequence
    ):
        raise RevisionBindingError("approved paths must be a sequence")
    if not approved_paths:
        raise RevisionBindingError("approved paths must not be empty")
    paths: list[str] = []
    seen: set[str] = set()
    for raw in approved_paths:
        if (
            not isinstance(raw, str)
            or not raw
            or "\x00" in raw
            or "\\" in raw
            or raw.startswith(("/", "~"))
            or raw[1:2] == ":"
            or raw.endswith("/")
        ):
            raise RevisionBindingError("noncanonical approved path")
        components = raw.split("/")
        if any(
            not part or part in (".", "..") or part.casefold() == ".git"
            for part in components
        ):
            raise RevisionBindingError("noncanonical approved path")
        if raw.casefold() in seen:
            raise RevisionBindingError("duplicate approved path")
        seen.add(raw.casefold())
        paths.append(raw)
    for path in paths:
        _path_bytes(path)
    return tuple(sorted(paths))


def _root_path(root: str | os.PathLike[str]) -> str:
    try:
        raw = os.fspath(root)
    except TypeError as exc:
        raise RevisionBindingError("invalid checkout root") from exc
    if (
        not isinstance(raw, str)
        or not raw
        or "\x00" in raw
        or not os.path.isabs(raw)
        or raw.startswith("//")
        or os.path.normpath(raw) != raw
        or os.path.dirname(raw) == raw
        or any(part.casefold() == ".git" for part in raw.split("/"))
    ):
        raise RevisionBindingError("unsafe checkout root")
    return raw


@contextmanager
def _open_root(root: str | os.PathLike[str]) -> Iterator[int]:
    raw = _root_path(root)
    try:
        fd = os.open(raw, _DIRECTORY_FLAGS)
    except OSError as exc:
        raise RevisionBindingError("unsafe checkout root") from exc
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise RevisionBindingError("unsafe checkout root")
        yield fd
    finally:
        os.close(fd)


def _observe_path(
    root_fd: int,
    path: str,
    seen_inodes: set[tuple[int, int]],
    *,
    read_content: bool,
    capture_content: bool = False,
    remaining_bytes: int | None = None,
) -> tuple[int, int, bytes | None] | None:
    components = path.split("/")
    current = os.dup(root_fd)
    try:
        for component in components[:-1]:
            try:
                child = os.open(component, _DIRECTORY_FLAGS, dir_fd=current)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise RevisionBindingError(
                    f"unsafe parent for approved path: {path}"
                ) from exc
            os.close(current)
            current = child

        name = components[-1]
        try:
            before = os.stat(name, dir_fd=current, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise RevisionBindingError(f"cannot inspect approved path: {path}") from exc
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
            raise RevisionBindingError(f"unsafe approved path: {path}")
        if before.st_nlink != 1:
            raise RevisionBindingError(f"hardlinked approved path: {path}")

        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=current)
        except OSError as exc:
            raise RevisionBindingError(
                f"cannot safely open approved path: {path}"
            ) from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino)
            ):
                raise RevisionBindingError(f"unsafe approved path changed: {path}")
            identity = (info.st_dev, info.st_ino)
            if identity in seen_inodes:
                raise RevisionBindingError(f"duplicate approved file: {path}")
            seen_inodes.add(identity)
            mode = stat.S_IMODE(info.st_mode)
            if not read_content:
                return mode, info.st_size, None
            if remaining_bytes is not None and info.st_size > remaining_bytes:
                raise RevisionBindingError(
                    f"approved snapshot exceeds size limit: {path}"
                )

            content = hashlib.sha256()
            captured = bytearray() if capture_content else None
            total = 0
            while True:
                read_size = _CHUNK_SIZE
                if remaining_bytes is not None:
                    read_size = min(_CHUNK_SIZE, remaining_bytes - total + 1)
                chunk = os.read(fd, read_size)
                if not chunk:
                    break
                total += len(chunk)
                if remaining_bytes is not None and total > remaining_bytes:
                    raise RevisionBindingError(
                        f"approved snapshot exceeds size limit: {path}"
                    )
                content.update(chunk)
                if captured is not None:
                    captured.extend(chunk)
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
                raise RevisionBindingError(
                    f"approved path changed while reading: {path}"
                )
            return mode, total, (
                bytes(captured) if captured is not None else content.digest()
            )
        finally:
            os.close(fd)
    finally:
        os.close(current)


def _scope_digest(paths: tuple[str, ...]) -> str:
    digest = hashlib.sha256()
    _add_field(digest, b"gateway-delivery-scope-v1")
    _add_field(digest, len(paths).to_bytes(8, "big"))
    for path in paths:
        _add_field(digest, _path_bytes(path))
    return digest.hexdigest()


def _revision_digest(root_fd: int, paths: tuple[str, ...]) -> str:
    digest = hashlib.sha256()
    _add_field(digest, b"gateway-delivery-revision-v1")
    _add_field(digest, _scope_digest(paths).encode("ascii"))
    seen_inodes: set[tuple[int, int]] = set()
    for path in paths:
        _add_field(digest, _path_bytes(path))
        state = _observe_path(root_fd, path, seen_inodes, read_content=True)
        if state is None:
            _add_field(digest, b"missing")
            continue
        mode, size, content = state
        _add_field(digest, b"regular")
        _add_field(digest, mode.to_bytes(8, "big"))
        _add_field(digest, size.to_bytes(8, "big"))
        _add_field(digest, content)
    return digest.hexdigest()


def derive_scope_digest(
    root: str | os.PathLike[str], approved_paths: Sequence[str]
) -> str:
    """Return the SHA256 digest of the canonical approved path set."""
    paths = _approved_paths(approved_paths)
    with _open_root(root) as root_fd:
        seen_inodes: set[tuple[int, int]] = set()
        for path in paths:
            _observe_path(root_fd, path, seen_inodes, read_content=False)
    return _scope_digest(paths)


def derive_revision_digest(
    root: str | os.PathLike[str], approved_paths: Sequence[str]
) -> str:
    """Return the SHA256 digest of approved paths in the actual checkout."""
    paths = _approved_paths(approved_paths)
    with _open_root(root) as root_fd:
        return _revision_digest(root_fd, paths)


def approved_text_snapshot(
    root: str | os.PathLike[str],
    paths: Sequence[str],
    *,
    max_bytes: int = 98304,
    allow_missing: bool = False,
) -> dict[str, str | None]:
    """Return bounded UTF-8 text for approved paths from one checked root."""
    if type(max_bytes) is not int or max_bytes < 0:
        raise RevisionBindingError("invalid snapshot size limit")
    if type(allow_missing) is not bool:
        raise RevisionBindingError("invalid missing-path mode")
    canonical = _approved_paths(paths)
    with _open_root(root) as root_fd:
        seen_inodes: set[tuple[int, int]] = set()
        declared_total = 0
        for path in canonical:
            state = _observe_path(root_fd, path, seen_inodes, read_content=False)
            if state is None:
                if not allow_missing:
                    raise RevisionBindingError(f"missing approved path: {path}")
                continue
            declared_total += state[1]
            if declared_total > max_bytes:
                raise RevisionBindingError("approved snapshot exceeds size limit")

        seen_inodes = set()
        remaining = max_bytes
        snapshot: dict[str, str | None] = {}
        for path in canonical:
            state = _observe_path(
                root_fd,
                path,
                seen_inodes,
                read_content=True,
                capture_content=True,
                remaining_bytes=remaining,
            )
            if state is None:
                if not allow_missing:
                    raise RevisionBindingError(f"missing approved path: {path}")
                snapshot[path] = None
                continue
            _, size, content = state
            if content is None:
                raise RevisionBindingError(f"missing approved snapshot: {path}")
            if b"\x00" in content:
                raise RevisionBindingError(f"binary approved path: {path}")
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                raise RevisionBindingError(
                    f"non-UTF-8 approved path: {path}"
                ) from None
            remaining -= size
            snapshot[path] = text
    return snapshot


@dataclass(frozen=True)
class DeliveryBinding:
    workspace: tuple[int, int]
    scope_digest: str
    revision_digest: str


def derive_delivery_binding(
    root: str | os.PathLike[str], approved_paths: Sequence[str]
) -> DeliveryBinding:
    """Bind workspace identity and approved content using the same open directory."""
    paths = _approved_paths(approved_paths)
    with _open_root(root) as root_fd:
        info = os.fstat(root_fd)
        return DeliveryBinding(
            (info.st_dev, info.st_ino), _scope_digest(paths), _revision_digest(root_fd, paths)
        )


def check_delivery_acceptance(
    root: str | os.PathLike[str],
    approved_paths: Sequence[str],
    candidate: Candidate,
    evidence: Sequence[CriterionEvidence],
    review: ReviewEvidence | None = None,
) -> Acceptance:
    """Check acceptance against freshly bound scope and revision digests."""
    paths = _approved_paths(approved_paths)
    with _open_root(root) as root_fd:
        scope_digest = _scope_digest(paths)
        revision_digest = _revision_digest(root_fd, paths)
    trusted = replace(
        candidate,
        approved_scope_digest=scope_digest,
        current_revision_digest=revision_digest,
    )
    return check_acceptance(trusted, evidence, review)
