"""Project-scoped GSD recovery and handoff state for issue #455.

The module reuses the existing GSD wave contracts (``gsd_waves``), delivery
scope/revision binding (``delivery_revision``), acceptance evidence checks
(``delivery_evidence``) and host-approved publication decisions
(``approvals.ApprovalBroker``). It never runs a model or command, edits project
files, grants permissions, contacts a Forge, or reads credentials and provider
configuration. Callers supply approved paths, worker outcomes, evidence,
reviews, an approved publisher callback and explicit authorization.

State lives in one private SQLite file per project/profile under a private
state directory. Only structured task metadata, digests, statuses, evidence,
side-effect markers and approved handoff text are persisted; approved file
contents are hashed through ``delivery_revision`` and never copied into the
store. A fresh store instance pointing at the same file resumes work from a TUI
or desktop process after restart.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import uuid

if __package__:
    from . import acceptance_checklist, gsd_waves
    from .plan_readiness import ready_assignments
    from .reconcile_tracker import ReconcileError
    from .delivery_evidence import (
        Acceptance,
        Candidate,
        CriterionEvidence,
        Gap,
        ReviewEvidence,
        check_acceptance,
    )
    from .delivery_revision import (
        RevisionBindingError,
        derive_delivery_binding,
        derive_revision_digest,
    )
else:  # Direct discovery from gateway/.
    import acceptance_checklist
    import gsd_waves
    from plan_readiness import ready_assignments
    from reconcile_tracker import ReconcileError
    from delivery_evidence import (
        Acceptance,
        Candidate,
        CriterionEvidence,
        Gap,
        ReviewEvidence,
        check_acceptance,
    )
    from delivery_revision import (
        RevisionBindingError,
        derive_delivery_binding,
        derive_revision_digest,
    )


SCHEMA_VERSION = "1"
FORGE_PROFILES = {"work": False, "personal": True}
STATUSES = frozenset((
    "pending", "active", "completed", "accepted", "failed", "denied",
    "blocked", "cancelled", "stale",
))
EVIDENCE_STATUSES = frozenset(("passed", "failed", "denied", "cancelled"))
REVIEW_STATUSES = frozenset(("approved", "denied", "failed", "cancelled"))
OUTCOME_STATUSES = frozenset(("completed", "failed", "denied", "blocked", "cancelled"))
TRACKER_ISSUE = 91
ROADMAP_ISSUE = 19
ISSUE = 455
_LOCAL_FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | _LOCAL_FLAGS
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}")
_REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}")
_GIT_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_PR_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)"
)
_LINK_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(issues|pull)/([1-9][0-9]*)"
)


class RecoveryConflict(RuntimeError):
    """The persisted project state cannot accept the requested transition."""


@dataclass(frozen=True)
class RecoveryCounts:
    duplicate_attempts: int = 0
    stale_evidence: int = 0
    recovered_tasks: int = 0
    duplicate_effects: int = 0


@dataclass(frozen=True)
class Revalidation:
    branch_changed: bool
    revision_changed: bool
    changed_files: tuple[str, ...]
    invalidated: tuple[str, ...]
    preserved: tuple[str, ...]
    gaps: tuple[Gap, ...] = ()


@dataclass(frozen=True)
class EffectClaim:
    effect_key: str
    token: str | None
    state: str
    duplicate: bool
    result: object | None = None


@dataclass(frozen=True)
class Publication:
    status: str
    reason: str
    handoff_digest: str | None = None
    approval: Mapping[str, object] | None = None
    pr: Mapping[str, object] | None = None
    effect_token: str | None = None
    gaps: tuple[Gap, ...] = ()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _text(value, label: str, *, limit: int = 4000) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or _CONTROL.search(value)
    ):
        raise ValueError(f"invalid {label}")
    return value.strip()


def _lines(values, label: str, *, allow_empty=True, limit: int = 100) -> tuple[str, ...]:
    if values is None:
        values = ()
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{label} must be a list")
    result = []
    for item in values:
        result.append(_text(item, label + " item", limit=500))
    if len(result) > limit:
        raise ValueError(f"too many {label}")
    if not allow_empty and not result:
        raise ValueError(f"missing {label}")
    return tuple(result)


def _flag(value, label: str) -> None:
    if value is not True:
        raise PermissionError(f"explicit {label} authorization is required")


def _owner(value) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or _CONTROL.search(value):
        raise ValueError("invalid owner")
    return value.strip()


def _project_dir(root: str | os.PathLike[str]) -> tuple[str, tuple[int, int]]:
    """Open an absolute project directory without following a symlink."""
    try:
        raw = os.fspath(root)
    except TypeError:
        raise ValueError("invalid project root") from None
    if (
        not isinstance(raw, str)
        or not raw
        or "\x00" in raw
        or not os.path.isabs(raw)
        or raw.startswith("//")
        or os.path.normpath(raw) != raw
        or os.path.dirname(raw) == raw
    ):
        raise ValueError("unsafe project root")
    try:
        fd = os.open(raw, _DIR_FLAGS)
    except OSError as exc:
        raise ValueError("unsafe project root") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("unsafe project root")
        return raw, (info.st_dev, info.st_ino)
    finally:
        os.close(fd)


def _private_directory(path: str | os.PathLike[str], *, create: bool) -> str:
    try:
        raw = os.fspath(path)
    except TypeError:
        raise ValueError("invalid state directory") from None
    if not isinstance(raw, str) or not raw or "\x00" in raw or not os.path.isabs(raw):
        raise ValueError("state directory must be an absolute path")
    raw = os.path.normpath(raw)
    if raw.startswith("//") or os.path.dirname(raw) == raw:
        raise ValueError("invalid state directory")
    if create:
        try:
            os.makedirs(raw, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise ValueError("cannot create private state directory") from exc
    try:
        fd = os.open(raw, _DIR_FLAGS)
    except OSError as exc:
        raise ValueError("unsafe state directory") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("state directory must be owned and private (0700)")
        return raw
    finally:
        os.close(fd)


def _profile(value) -> str:
    if value not in FORGE_PROFILES:
        raise ValueError("profile must be 'work' or 'personal'")
    return value


def store_path(state_dir: str | os.PathLike[str], root: str | os.PathLike[str],
               *, profile: str = "work", create_state_dir: bool = False) -> Path:
    """Return the private project/profile database path."""
    prof = _profile(profile)
    directory = _private_directory(state_dir, create=create_state_dir)
    _, workspace = _project_dir(root)
    identity = hashlib.sha256(
        f"gsd-recovery-v1\0{workspace[0]}:{workspace[1]}\0{prof}".encode("ascii")
    ).hexdigest()[:24]
    return Path(directory) / f"gsd-{identity}.sqlite3"


def require_current_tracked_acceptance(root, frozen):
    """Use #91's configured read-only tracker before a tracked wave dispatch."""
    tracker = acceptance_checklist.configured_tracker(root, frozen["repo"])
    try:
        issue = tracker.api(f"issues/{frozen['issue']}")
        acceptance_checklist.require_current_issue(frozen, issue)
    except acceptance_checklist.ChecklistConflict as exc:
        raise RecoveryConflict(str(exc)) from exc
    except (OSError, ValueError, ReconcileError) as exc:
        raise RecoveryConflict("cannot verify the current tracked issue revision") from exc


def project_id(root: str | os.PathLike[str]) -> str:
    """Return a stable digest-like identifier for a project directory."""
    _, workspace = _project_dir(root)
    value = f"{workspace[0]}:{workspace[1]}".encode("ascii")
    return hashlib.sha256(b"gsd-project-v1\0" + value).hexdigest()


def open_project_store(state_dir: str | os.PathLike[str], root: str | os.PathLike[str],
                       *, profile: str = "work") -> RecoveryStore:
    """Open the private project/profile recovery store, creating its directory."""
    path = store_path(state_dir, root, profile=profile, create_state_dir=True)
    return RecoveryStore(path, root=root, profile=profile)


@contextmanager
def hold_tracked_review(binding, repo, revision, issue, snapshot):
    """Serialize tracker effects with review updates for the bound delivery."""
    with ExitStack() as stack:
        try:
            path = store_path(binding["state_dir"], binding["project"], profile=binding["profile"])
            store = RecoveryStore(path, root=binding["project"], profile=binding["profile"], create=False)
            # BEGIN IMMEDIATE excludes a concurrent new receipt until the guarded
            # tracker operation ends. The transaction makes no recovery writes.
            conn = stack.enter_context(store._tx())
            row = store._checklist_row(conn, binding["checklist_id"], binding["owner"])
            frozen = json.loads(row["frozen"])
            review = json.loads(row["review"]) if row["review"] else None
            fresh = (
                acceptance_checklist.digest(frozen) == binding["checklist_id"]
                and (frozen["repo"], frozen["issue"], frozen["snapshot"]) == (repo, issue, snapshot)
                and review is not None and review["revision"] == revision
                and acceptance_checklist.digest(review) == binding["review_digest"]
            )
        except (RecoveryConflict, OSError, ValueError, KeyError, sqlite3.Error) as error:
            raise RecoveryConflict("current tracked acceptance is unavailable; reconcile evidence before tracker writes") from error
        if not fresh:
            raise RecoveryConflict("deposited tracked acceptance changed; reconcile evidence before tracker writes")
        yield


def resumable_handoff_status(store: RecoveryStore, delivery_id: str, *,
                             owner: str, authorized: bool,
                             branch: str | None = None,
                             head: str | None = None) -> dict:
    """Read-only status command for reopened client handoff workflows.

    Delegates to ``RecoveryStore.handoff_status`` without dispatching work or
    changing persisted state. Active tasks are surfaced for explicit recovery.
    """
    if not isinstance(store, RecoveryStore):
        raise TypeError("store must be a RecoveryStore")
    return store.handoff_status(
        delivery_id, owner=owner, authorized=authorized, branch=branch, head=head,
    )


def recovery_status(store: RecoveryStore, delivery_id: str, *,
                    owner: str, authorized: bool,
                    branch: str | None = None,
                    head: str | None = None) -> dict:
    """Return read-only handoff safety state for a reopened client.

    This never dispatches work, mutates state or publishes. A stale branch,
    unaccepted delivery, missing handoff or in-flight publication blocks a
    safe reviewed handoff. ``pending_approval`` remains publishable so a
    reopened client can resume the already-scoped approval flow.
    """
    status = resumable_handoff_status(
        store, delivery_id, owner=owner, authorized=authorized,
        branch=branch, head=head,
    )
    publication = status["publication_state"]
    gap_names = {gap.name for gap in status["gaps"]}
    if status["next_action"] == "revalidate-branch" or "branch" in gap_names:
        reason = "branch-stale"
    elif not status["accepted"]:
        reason = "delivery-not-accepted"
    elif not status["handoff_prepared"]:
        reason = "handoff-not-prepared"
    elif publication == "published":
        reason = "already-published"
    elif publication == "denied":
        reason = "publication-denied"
    elif publication == "publishing":
        reason = "publication-in-flight-reconcile"
    elif publication not in (None, "pending_approval"):
        reason = "publication-state-unresolved"
    else:
        reason = None
    status["publication_allowed"] = reason is None
    status["publication_blocked_reason"] = reason
    return status


def _open_private_file(path: str, *, create: bool) -> tuple[int, int]:
    flags = os.O_RDWR | _LOCAL_FLAGS
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise ValueError("unsafe recovery store file") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("recovery store must be an owned private single-link file")
        return fd, (info.st_dev, info.st_ino)
    except Exception:
        os.close(fd)
        raise


def _safe_revision(value, label: str) -> str:
    if not isinstance(value, str) or not _REVISION.fullmatch(value):
        raise ValueError(f"invalid {label}")
    return value


def _safe_branch(value, label: str) -> str:
    if (
        not isinstance(value, str)
        or not _BRANCH.fullmatch(value)
        or ".." in value
        or value.startswith(("-", "/"))
        or value.endswith(("/", "."))
    ):
        raise ValueError(f"invalid {label}")
    return value


def validate_publication_target(remote, base_branch):
    if not isinstance(remote, str) or not _REPO.fullmatch(remote):
        raise ValueError("remote must be owner/repository without credentials")
    _safe_branch(base_branch, "base branch")


def _issue_list(values, label: str) -> tuple[int, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{label} must be a list")
    result = []
    for value in values:
        if type(value) is not int or value <= 0:
            raise ValueError(f"invalid issue in {label}")
        if value not in result:
            result.append(value)
    if not result:
        raise ValueError(f"missing {label}")
    return tuple(result)


def _link_list(values) -> tuple[str, ...]:
    if values is None:
        values = ()
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError("links must be a list")
    result = []
    for value in values:
        if not isinstance(value, str) or len(value) > 300 or _CONTROL.search(value):
            raise ValueError("invalid link")
        if not _LINK_URL.fullmatch(value):
            raise ValueError("link must be a credential-free GitHub issue or pull URL")
        if value not in result:
            result.append(value)
    return tuple(result)


def _normalize_checked(value, label: str):
    """Keep only structured check names and states, never raw output."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        result = {}
        for name, status in value.items():
            name = _text(name, label + " check", limit=500)
            if status not in ("passed", "failed", "denied", "cancelled", "pending"):
                raise ValueError("invalid check status")
            result[name] = status
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        result = []
        for row in value:
            if not isinstance(row, Mapping):
                raise ValueError("malformed check evidence")
            name = _text(row.get("name", row.get("check")), label + " check", limit=500)
            status = row.get("status")
            if status not in ("passed", "failed", "denied", "cancelled", "pending"):
                raise ValueError("invalid check status")
            result.append({"name": name, "status": status})
        return result
    raise ValueError("malformed check evidence")


def _normalize_outcome(outcome) -> dict:
    if not isinstance(outcome, Mapping):
        raise ValueError("malformed task outcome")
    status = outcome.get("status")
    if status == "accepted":
        status = "completed"
    if status not in OUTCOME_STATUSES:
        raise ValueError("invalid task outcome status")
    result = {"status": status}
    failed = outcome.get("failed_checks")
    if failed is not None:
        result["failed_checks"] = list(_lines(failed, "failed checks", allow_empty=False))
    checks = _normalize_checked(outcome.get("checks"), "outcome")
    if checks is not None:
        result["checks"] = checks
    repair = outcome.get("repair_attempt", 0)
    if type(repair) is not int or repair < 0 or repair > 1:
        raise ValueError("invalid repair attempt")
    result["repair_attempt"] = repair
    return result


class RecoveryStore:
    """Private project/profile recovery store and GSD delivery coordinator."""

    def __init__(self, path: str | os.PathLike[str], *, root: str | os.PathLike[str],
                 profile: str = "work", create: bool = True) -> None:
        self._profile = _profile(profile)
        root_path, self._workspace = _project_dir(root)
        self._root = root_path
        try:
            raw = os.fspath(path)
        except TypeError:
            raise ValueError("invalid recovery store path") from None
        if not isinstance(raw, str) or not raw or "\x00" in raw or not os.path.isabs(raw):
            raise ValueError("recovery store path must be absolute")
        raw = os.path.normpath(raw)
        self._path = raw
        parent = _private_directory(os.path.dirname(raw), create=create)
        if os.path.basename(raw) in ("", ".", ".."):
            raise ValueError("invalid recovery store filename")
        self._path = os.path.join(parent, os.path.basename(raw))
        fd, self._inode = _open_private_file(self._path, create=create)
        os.close(fd)
        if create:
            self._initialize()

    @property
    def path(self) -> str:
        return self._path

    @property
    def profile(self) -> str:
        return self._profile

    @property
    def root(self) -> str:
        return self._root

    @property
    def forge_enabled(self) -> bool:
        return FORGE_PROFILES[self._profile]

    @contextmanager
    def _tx(self, *, write: bool = True):
        flags = (os.O_RDWR if write else os.O_RDONLY) | _LOCAL_FLAGS
        try:
            fd = os.open(self._path, flags)
        except OSError as exc:
            raise RecoveryConflict("recovery store is unavailable") from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or (info.st_dev, info.st_ino) != self._inode
            ):
                raise RecoveryConflict("recovery store identity or permissions changed")
        finally:
            os.close(fd)
        with closing(sqlite3.connect(self._path, timeout=10.0, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def _initialize(self) -> None:
        with self._tx() as conn:
            version = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
            if version is None:
                conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            meta = {row["key"]: row["value"] for row in conn.execute("SELECT * FROM meta")}
            if meta:
                if meta.get("schema") != SCHEMA_VERSION:
                    raise RecoveryConflict("incompatible GSD recovery schema")
                if meta.get("profile") != self._profile:
                    raise RecoveryConflict("recovery store belongs to another profile")
                if meta.get("workspace") != f"{self._workspace[0]}:{self._workspace[1]}":
                    raise RecoveryConflict("recovery store belongs to another project")
            else:
                conn.executemany(
                    "INSERT INTO meta (key, value) VALUES (?, ?)",
                    (("schema", SCHEMA_VERSION), ("profile", self._profile),
                     ("workspace", f"{self._workspace[0]}:{self._workspace[1]}")),
                )
                conn.execute(
                    "CREATE TABLE deliveries ("
                    "delivery_id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
                    "approved_paths TEXT NOT NULL, scope_digest TEXT NOT NULL, "
                    "workspace_dev INTEGER NOT NULL, workspace_ino INTEGER NOT NULL, "
                    "branch TEXT NOT NULL, head TEXT NOT NULL, base_revision TEXT NOT NULL, "
                    "requires_review INTEGER NOT NULL CHECK (requires_review IN (0,1)), "
                    "status TEXT NOT NULL, handoff TEXT, publication TEXT, "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE tasks ("
                    "delivery_id TEXT NOT NULL, task_id TEXT NOT NULL, position INTEGER NOT NULL, "
                    "phase TEXT NOT NULL, task_json TEXT NOT NULL, worker TEXT NOT NULL, "
                    "status TEXT NOT NULL, attempt INTEGER NOT NULL, claim_token TEXT, "
                    "base_revision TEXT, result_revision TEXT, path_revisions TEXT, "
                    "last_outcome TEXT, updated_at TEXT NOT NULL, "
                    "PRIMARY KEY (delivery_id, task_id), "
                    "FOREIGN KEY (delivery_id) REFERENCES deliveries(delivery_id) ON DELETE CASCADE)"
                )
                conn.execute(
                    "CREATE TABLE evidence ("
                    "delivery_id TEXT NOT NULL, task_id TEXT NOT NULL, criterion TEXT NOT NULL, "
                    "assignment TEXT NOT NULL, owner TEXT NOT NULL, scope_digest TEXT NOT NULL, "
                    "revision_digest TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL, "
                    "PRIMARY KEY (delivery_id, task_id, criterion), "
                    "FOREIGN KEY (delivery_id, task_id) REFERENCES tasks(delivery_id, task_id) "
                    "ON DELETE CASCADE)"
                )
                conn.execute(
                    "CREATE TABLE reviews ("
                    "delivery_id TEXT NOT NULL, reviewer TEXT NOT NULL, scope_digest TEXT NOT NULL, "
                    "revision_digest TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL, "
                    "PRIMARY KEY (delivery_id), "
                    "FOREIGN KEY (delivery_id) REFERENCES deliveries(delivery_id) ON DELETE CASCADE)"
                )
                conn.execute(
                    "CREATE TABLE effects ("
                    "delivery_id TEXT NOT NULL, effect_key TEXT NOT NULL, "
                    "payload_digest TEXT NOT NULL, state TEXT NOT NULL, token TEXT, result TEXT, "
                    "updated_at TEXT NOT NULL, PRIMARY KEY (delivery_id, effect_key), "
                    "FOREIGN KEY (delivery_id) REFERENCES deliveries(delivery_id) ON DELETE CASCADE)"
                )
                conn.execute(
                    "CREATE TABLE counters ("
                    "delivery_id TEXT PRIMARY KEY, duplicate_attempts INTEGER NOT NULL, "
                    "stale_evidence INTEGER NOT NULL, recovered_tasks INTEGER NOT NULL, "
                    "duplicate_effects INTEGER NOT NULL, "
                    "FOREIGN KEY (delivery_id) REFERENCES deliveries(delivery_id) ON DELETE CASCADE)"
                )

            conn.execute(
                "CREATE TABLE IF NOT EXISTS acceptance_checklists ("
                "checklist_id TEXT NOT NULL, owner TEXT NOT NULL, frozen TEXT NOT NULL, "
                "review TEXT, delivery_id TEXT UNIQUE, "
                "PRIMARY KEY (checklist_id, owner), "
                "FOREIGN KEY (delivery_id) REFERENCES deliveries(delivery_id) ON DELETE CASCADE)"
            )

    # --- authorization and row helpers ---------------------------------
    @staticmethod
    def _delivery_row(conn: sqlite3.Connection, delivery_id: str, owner: str,
                      authorized: bool) -> sqlite3.Row:
        _flag(authorized, "current")
        owner = _owner(owner)
        row = conn.execute(
            "SELECT * FROM deliveries WHERE delivery_id=?", (delivery_id,)
        ).fetchone()
        if row is None:
            raise KeyError(delivery_id)
        if row["owner"] != owner:
            raise PermissionError("current authorization and matching owner are required")
        return row

    @staticmethod
    def _counter(conn: sqlite3.Connection, delivery_id: str, field: str, amount: int = 1) -> None:
        if field not in ("duplicate_attempts", "stale_evidence", "recovered_tasks",
                         "duplicate_effects"):
            raise ValueError("unknown counter")
        if amount <= 0:
            return
        conn.execute(
            "INSERT INTO counters VALUES (?, 0, 0, 0, 0) ON CONFLICT(delivery_id) DO NOTHING",
            (delivery_id,),
        )
        conn.execute(
            f"UPDATE counters SET {field}={field}+? WHERE delivery_id=?",
            (amount, delivery_id),
        )

    @staticmethod
    def _binding(root: str, approved_paths: Sequence[str]):
        try:
            return derive_delivery_binding(root, approved_paths)
        except (RevisionBindingError, OSError) as exc:
            raise RecoveryConflict("approved scope can no longer be verified") from exc

    @staticmethod
    def _current_branch(row_or_branch, branch, head):
        if branch is None and head is None:
            return None
        if branch is None or head is None:
            raise ValueError("branch and head must be supplied together")
        return _safe_branch(branch, "branch"), _safe_revision(head, "head digest")

    def _check_branch(self, row: sqlite3.Row, branch, head) -> bool:
        supplied = self._current_branch(row, branch, head)
        if supplied is None:
            return False
        if supplied != (row["branch"], row["head"]):
            raise RecoveryConflict("branch or head changed; revalidate the delivery first")
        return True

    def _task_row(self, conn: sqlite3.Connection, delivery_id: str, task_id: str) -> sqlite3.Row:
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("invalid task id")
        row = conn.execute(
            "SELECT * FROM tasks WHERE delivery_id=? AND task_id=?", (delivery_id, task_id)
        ).fetchone()
        if row is None:
            raise KeyError(task_id)
        return row

    def _task_binding(self, root: str, task: Mapping):
        paths = list(dict.fromkeys(list(task["reads"]) + list(task["writes"])))
        if not paths:
            raise RecoveryConflict("task has no scoped paths")
        return self._binding(root, paths)

    def _task_path_revisions(self, root: str, task: Mapping) -> dict[str, str]:
        paths = list(dict.fromkeys(list(task["reads"]) + list(task["writes"])))
        return {
            path: derive_revision_digest(root, [path])
            for path in sorted(paths)
        }

    def _task(self, row: sqlite3.Row) -> dict:
        return json.loads(row["task_json"])

    def _delivery_summary(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        tasks = []
        for task_row in conn.execute(
            "SELECT * FROM tasks WHERE delivery_id=? ORDER BY position", (row["delivery_id"],)
        ):
            tasks.append({
                "id": task_row["task_id"],
                "phase": task_row["phase"],
                "status": task_row["status"],
                "attempt": task_row["attempt"],
                "worker": task_row["worker"],
                "claim_token": task_row["claim_token"],
                "result_revision": task_row["result_revision"],
                "last_outcome": json.loads(task_row["last_outcome"]) if task_row["last_outcome"] else None,
                "task": self._task(task_row),
            })
        counts = self._counts(conn, row["delivery_id"])
        return {
            "delivery_id": row["delivery_id"],
            "owner": row["owner"],
            "profile": self._profile,
            "forge_enabled": self.forge_enabled,
            "project": self._root,
            "approved_paths": json.loads(row["approved_paths"]),
            "scope_digest": row["scope_digest"],
            "branch": row["branch"],
            "head": row["head"],
            "base_revision": row["base_revision"],
            "requires_review": bool(row["requires_review"]),
            "status": row["status"],
            "tasks": tasks,
            "handoff": json.loads(row["handoff"]) if row["handoff"] else None,
            "publication": json.loads(row["publication"]) if row["publication"] else None,
            "counts": counts,
            "root": self._root,
        }

    @staticmethod
    def _counts(conn: sqlite3.Connection, delivery_id: str) -> RecoveryCounts:
        row = conn.execute(
            "SELECT * FROM counters WHERE delivery_id=?", (delivery_id,)
        ).fetchone()
        if row is None:
            return RecoveryCounts()
        return RecoveryCounts(
            row["duplicate_attempts"], row["stale_evidence"],
            row["recovered_tasks"], row["duplicate_effects"],
        )

    # --- delivery creation, inspection and readiness --------------------
    def create_delivery(self, plan: Mapping, approved_paths: Sequence[str], *,
                        owner: str, authorized: bool, branch: str, head: str,
                        requires_review: bool = True, delivery_id: str | None = None) -> dict:
        _flag(authorized, "current")
        owner = _owner(owner)
        if type(requires_review) is not bool:
            raise ValueError("requires_review must be boolean")
        branch = _safe_branch(branch, "branch")
        head = _safe_revision(head, "head digest")
        if isinstance(approved_paths, (str, bytes)) or not isinstance(approved_paths, Sequence):
            raise ValueError("approved paths must be a list")
        paths = list(approved_paths)
        if not paths:
            raise ValueError("approved paths must not be empty")
        try:
            if not isinstance(plan, Mapping):
                raise ValueError("phased plan must be an object")
            tasks = gsd_waves.translate_plan(dict(plan), set(paths))
            binding = derive_delivery_binding(self._root, paths)
        except (ValueError, RevisionBindingError, OSError) as exc:
            raise ValueError(str(exc)) from exc
        if binding.workspace != self._workspace:
            raise RecoveryConflict("project identity changed")
        canonical_paths = sorted(set(paths))
        if len(canonical_paths) != len(set(p.lower() for p in paths)):
            raise ValueError("duplicate approved path")
        used = set()
        for task in tasks:
            used.update(task["reads"])
            used.update(task["writes"])
        if used != set(canonical_paths):
            raise ValueError("every approved path must be covered by a task in the plan")
        if delivery_id is None:
            delivery_id = str(uuid.uuid4())
        else:
            try:
                delivery_id = str(uuid.UUID(delivery_id))
            except (TypeError, ValueError, AttributeError):
                raise ValueError("delivery id must be a UUID") from None
        now = _now()
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT 1 FROM deliveries WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
            if existing is not None:
                raise RecoveryConflict("delivery id already exists")
            conn.execute(
                "INSERT INTO deliveries (delivery_id, owner, approved_paths, scope_digest, "
                "workspace_dev, workspace_ino, branch, head, base_revision, requires_review, "
                "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (delivery_id, owner, _canonical(canonical_paths), binding.scope_digest,
                 *binding.workspace, branch, head, binding.revision_digest,
                 int(requires_review), now, now),
            )
            for position, task in enumerate(tasks):
                conn.execute(
                    "INSERT INTO tasks (delivery_id, task_id, position, phase, task_json, worker, "
                    "status, attempt, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?)",
                    (delivery_id, task["id"], position, task["phase"], _canonical(task),
                     task["worker"], now),
                )
            conn.execute("INSERT INTO counters VALUES (?, 0, 0, 0, 0)", (delivery_id,))
            if "tracked_acceptance" in plan:
                frozen = plan["tracked_acceptance"]
                if frozen["base"] != head:
                    raise RecoveryConflict("new GSD delivery must start at the frozen base revision")
                self._save_checklist(conn, frozen, owner, delivery_id)
        return self.get_delivery(delivery_id, owner=owner, authorized=True)

    @staticmethod
    def _save_checklist(conn, frozen, owner, delivery_id=None):
        frozen = _structured(frozen, "frozen acceptance checklist")
        acceptance_checklist.validate_checklist(frozen)
        checklist_id = acceptance_checklist.digest(frozen)
        conn.execute(
            "INSERT INTO acceptance_checklists (checklist_id, owner, frozen, delivery_id) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (checklist_id, owner) DO NOTHING",
            (checklist_id, owner, _canonical(frozen), delivery_id),
        )
        row = RecoveryStore._checklist_row(conn, checklist_id, owner)
        if json.loads(row["frozen"]) != frozen:
            raise RecoveryConflict("acceptance checklist freeze changed")
        if delivery_id is not None:
            if row["delivery_id"] is None:
                conn.execute(
                    "UPDATE acceptance_checklists SET delivery_id=? WHERE checklist_id=? AND owner=?",
                    (delivery_id, checklist_id, owner),
                )
            elif row["delivery_id"] != delivery_id:
                raise RecoveryConflict("acceptance checklist already belongs to another delivery")
        return checklist_id

    @staticmethod
    def _checklist_row(conn, checklist_id, owner):
        row = conn.execute(
            "SELECT * FROM acceptance_checklists WHERE checklist_id=? AND owner=?",
            (checklist_id, _owner(owner)),
        ).fetchone()
        if row is None:
            raise RecoveryConflict("no frozen checklist for this project, profile and owner")
        return row

    def freeze_acceptance(self, frozen, *, owner, authorized):
        """Save direct, Quick, or approved phased intake in the existing private store."""
        _flag(authorized, "current")
        owner = _owner(owner)
        acceptance_checklist.validate_checklist(frozen)
        self._binding(self._root, acceptance_checklist.approved_paths(frozen))
        with self._tx() as conn:
            return self._save_checklist(conn, frozen, owner)

    def require_delivery_checklist(self, delivery_id, frozen, *, owner, authorized):
        """Decline an added, removed, or altered checklist on an existing delivery."""
        with self._tx(write=False) as conn:
            self._delivery_row(conn, delivery_id, owner, authorized)
            row = conn.execute(
                "SELECT frozen FROM acceptance_checklists WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
            if (json.loads(row["frozen"]) if row else None) != frozen:
                raise RecoveryConflict("tracked acceptance scope changed; decide before resuming")

    def acceptance_checklist_state(self, checklist_id, *, owner, authorized, revision="HEAD"):
        """Inspect without claiming work or rewriting valid receipts."""
        _flag(authorized, "current")
        with self._tx(write=False) as conn:
            row = self._checklist_row(conn, checklist_id, owner)
            frozen = json.loads(row["frozen"])
            target = acceptance_checklist.inspect_target(self._root, frozen, revision)
            review = json.loads(row["review"]) if row["review"] else None
            return frozen, target, review

    def record_checklist_review(self, checklist_id, issue, report, *, owner, authorized):
        """Store only new independently reviewed evidence that matches the checked Git delta."""
        _flag(authorized, "current")
        with self._tx() as conn:
            row = self._checklist_row(conn, checklist_id, owner)
            frozen = json.loads(row["frozen"])
            acceptance_checklist.require_current_issue(frozen, issue)
            report = _structured(report, "BMAD review")
            if not isinstance(report, dict) or "revision" not in report:
                raise ValueError("BMAD review needs a target revision")
            target = acceptance_checklist.inspect_target(self._root, frozen, "HEAD")
            if report["revision"] != target.revision:
                raise acceptance_checklist.ChecklistConflict("BMAD review must name the current exact HEAD")
            previous = json.loads(row["review"]) if row["review"] else None
            if previous is not None and previous["revision"] != target.revision:
                acceptance_checklist.require_ancestor(
                    self._root, previous["revision"], target.revision,
                    "current HEAD does not descend from the last reviewed revision; decide scope",
                )
            review = acceptance_checklist.update_review(frozen, target, previous, report, owner=owner)
            if row["delivery_id"] is not None:
                failures = acceptance_checklist.new_failures(target, previous, review)
                if failures:
                    self._invalidate_review_failures(conn, row["delivery_id"], frozen, failures)
            if acceptance_checklist.resolve_revision(self._root, "HEAD") != target.revision:
                raise acceptance_checklist.ChecklistConflict("HEAD changed while recording BMAD review")
            conn.execute(
                "UPDATE acceptance_checklists SET review=? WHERE checklist_id=? AND owner=?",
                (_canonical(review), checklist_id, owner),
            )
        return acceptance_checklist.evaluate(frozen, target, review)

    def _invalidate_review_failures(self, conn, delivery_id, frozen, failures):
        rows = conn.execute(
            "SELECT * FROM tasks WHERE delivery_id=? ORDER BY position", (delivery_id,)
        ).fetchall()
        tasks = {row["task_id"]: self._task(row) for row in rows}
        designated = acceptance_checklist.designated_checks(frozen, tasks.values())
        checks = {}
        for criterion in frozen["criteria"]:
            ident = criterion["id"]
            if ident in failures:
                checks.setdefault(designated[ident], {})[criterion["check"]] = failures[ident]
        affected = set(checks)
        while True:
            downstream = {ident for ident, task in tasks.items() if affected.intersection(task["depends_on"])}
            if downstream <= affected:
                break
            affected.update(downstream)
        if any(row["task_id"] in affected and row["status"] == "active" for row in rows):
            raise RecoveryConflict("reconcile affected active tasks before recording an independent failure")
        invalidated = 0
        now = _now()
        for row in rows:
            ident = row["task_id"]
            if ident not in affected or row["status"] not in ("accepted", "completed"):
                continue
            outcome = json.loads(row["last_outcome"]) if row["last_outcome"] else None
            status = "stale"
            if ident in checks:
                status = "failed"
                outcome = {
                    "status": "failed", "failed_checks": list(checks[ident]),
                    "checks": {name: "failed" for name in checks[ident]},
                    "independent_observations": checks[ident],
                }
            conn.execute(
                "UPDATE tasks SET status=?, last_outcome=?, updated_at=? WHERE delivery_id=? AND task_id=?",
                (status, _canonical(outcome) if outcome is not None else None, now, delivery_id, ident),
            )
            invalidated += 1
        if invalidated:
            self._counter(conn, delivery_id, "stale_evidence", invalidated)
            conn.execute(
                "UPDATE deliveries SET status='blocked', updated_at=? WHERE delivery_id=?", (now, delivery_id),
            )

    def get_delivery(self, delivery_id: str, *, owner: str, authorized: bool) -> dict:
        with self._tx(write=False) as conn:
            row = self._delivery_row(conn, delivery_id, owner, authorized)
            return self._delivery_summary(conn, row)

    def list_deliveries(self, *, owner: str, authorized: bool) -> tuple[str, ...]:
        _flag(authorized, "current")
        owner = _owner(owner)
        with self._tx(write=False) as conn:
            return tuple(
                row["delivery_id"]
                for row in conn.execute(
                    "SELECT delivery_id FROM deliveries WHERE owner=? ORDER BY created_at, delivery_id",
                    (owner,),
                )
            )

    def counts(self, delivery_id: str, *, owner: str, authorized: bool) -> RecoveryCounts:
        with self._tx(write=False) as conn:
            self._delivery_row(conn, delivery_id, owner, authorized)
            return self._counts(conn, delivery_id)

    def _ready_ids(self, conn: sqlite3.Connection, delivery: sqlite3.Row, *,
                   ignore_running: str | None = None) -> tuple[str, ...]:
        task_rows = list(conn.execute(
            "SELECT * FROM tasks WHERE delivery_id=? ORDER BY position",
            (delivery["delivery_id"],),
        ))
        tasks = [self._task(row) for row in task_rows]
        approved = set(json.loads(delivery["approved_paths"]))
        accepted = {
            row["task_id"] for row in task_rows if row["status"] == "accepted"
        }
        running = {
            row["task_id"] for row in task_rows
            if row["status"] == "active" and row["task_id"] != ignore_running
        }
        return ready_assignments(
            gsd_waves.resource_plan(tasks), approved, accepted, running
        )

    def ready_tasks(self, delivery_id: str, *, owner: str, authorized: bool) -> tuple[str, ...]:
        """Return pending/stale tasks ready in GSD wave order.

        This mirrors ``gsd_waves`` readiness: dependencies must be accepted and
        conflicting reads/writes serialize in plan order, including against
        active tasks held by another TUI or desktop process.
        """
        with self._tx(write=False) as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            task_rows = list(conn.execute(
                "SELECT * FROM tasks WHERE delivery_id=? ORDER BY position", (delivery_id,)
            ))
            statuses = {task["task_id"]: task["status"] for task in task_rows}
            ready = self._ready_ids(conn, delivery)
            return tuple(
                task_id for task_id in ready
                if statuses.get(task_id) in ("pending", "stale")
            )

    def handoff_status(self, delivery_id: str, *, owner: str, authorized: bool,
                       branch: str | None = None, head: str | None = None) -> dict:
        """Return a read-only resumable handoff status snapshot.

        This is a status command for a reopened TUI/desktop client: it opens a
        deferred read transaction, never claims tasks, writes counters,
        revalidates or mutates delivery state. Active tasks are reported as
        ``recovering_tasks`` and are excluded from ``dispatch_tasks`` so a
        reopened client resumes them explicitly with ``claim_task(...,
        recovering=True)`` instead of redispatching duplicate work.
        """
        supplied = self._current_branch(None, branch, head)
        with self._tx(write=False) as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            mismatch = supplied is not None and supplied != (
                delivery["branch"], delivery["head"]
            )
            acceptance = self._evaluate_delivery(
                conn, delivery, branch_mismatch=mismatch
            )
            task_rows = list(conn.execute(
                "SELECT * FROM tasks WHERE delivery_id=? ORDER BY position",
                (delivery_id,),
            ))
            ready = set() if mismatch else set(self._ready_ids(conn, delivery))
            recovering = tuple(
                row["task_id"] for row in task_rows if row["status"] == "active"
            )
            dispatch = tuple(
                row["task_id"] for row in task_rows
                if row["status"] in ("pending", "stale") and row["task_id"] in ready
            )
            tasks = tuple({
                "id": row["task_id"],
                "phase": row["phase"],
                "status": row["status"],
                "attempt": row["attempt"],
                "worker": row["worker"],
                "recovering": row["status"] == "active",
                "dispatchable": row["task_id"] in dispatch,
                "last_outcome": (
                    json.loads(row["last_outcome"]) if row["last_outcome"] else None
                ),
            } for row in task_rows)
            handoff = json.loads(delivery["handoff"]) if delivery["handoff"] else None
            publication = (
                json.loads(delivery["publication"]) if delivery["publication"] else None
            )
            publication_state = (
                publication.get("state") if isinstance(publication, dict) else None
            )
            counts = self._counts(conn, delivery_id)
            if mismatch:
                next_action = "revalidate-branch"
            elif recovering:
                next_action = "recover-task"
            elif dispatch:
                next_action = "dispatch-task"
            elif publication_state == "published":
                next_action = "already-published"
            elif publication_state == "denied":
                next_action = "resolve-publication-denial"
            elif publication_state == "pending_approval":
                next_action = "await-publication-approval"
            elif publication_state is not None:
                next_action = "reconcile-publication"
            elif handoff is not None and not acceptance.accepted:
                next_action = "revalidate-delivery"
            elif handoff is not None:
                next_action = "publish-handoff"
            elif acceptance.accepted:
                next_action = "prepare-handoff"
            elif any(row["status"] == "completed" for row in task_rows):
                next_action = "accept-task"
            elif any(row["status"] in ("failed", "blocked") for row in task_rows):
                next_action = "resolve-task"
            elif any(row["status"] in ("denied", "cancelled") for row in task_rows):
                next_action = "stopped"
            elif any(row["status"] in ("pending", "stale") for row in task_rows):
                next_action = "wait-for-dependencies"
            else:
                next_action = "resolve-gaps"
            return {
                "delivery_id": delivery_id,
                "owner": delivery["owner"],
                "profile": self._profile,
                "forge_enabled": self.forge_enabled,
                "branch": delivery["branch"],
                "head": delivery["head"],
                "scope_digest": delivery["scope_digest"],
                "read_only": True,
                "status": delivery["status"],
                "tasks": tasks,
                "ready_tasks": tuple(
                    row["task_id"] for row in task_rows if row["task_id"] in ready
                ),
                "dispatch_tasks": dispatch,
                "recovering_tasks": recovering,
                "accepted": acceptance.accepted,
                "gaps": acceptance.gaps,
                "handoff_prepared": isinstance(handoff, dict),
                "handoff_digest": handoff.get("digest") if isinstance(handoff, dict) else None,
                "publication_state": publication_state,
                "counts": counts,
                "next_action": next_action,
            }

    # --- task claims, outcomes, repair and evidence ---------------------
    def _counted_tx(self, delivery_id: str):
        return _CountedTransaction(self, delivery_id)

    def claim_task(self, delivery_id: str, task_id: str, *, owner: str, authorized: bool,
                   recovering: bool = False, branch: str | None = None,
                   head: str | None = None) -> str:
        if type(recovering) is not bool:
            raise ValueError("recovering must be boolean")
        with self._counted_tx(delivery_id) as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            self._check_branch(delivery, branch, head)
            row = self._task_row(conn, delivery_id, task_id)
            task = self._task(row)
            status = row["status"]
            if status == "active":
                if not recovering:
                    raise _CountedRejection(
                        "duplicate_attempts", "task is already active; explicit recovery is required"
                    )
            elif status not in ("pending", "stale"):
                raise RecoveryConflict(f"task is {status} and cannot be claimed")
            for dep in task["depends_on"]:
                dep_row = self._task_row(conn, delivery_id, dep)
                if dep_row["status"] != "accepted":
                    raise RecoveryConflict(f"dependency is not accepted: {dep}")
            ready = self._ready_ids(
                conn, delivery,
                ignore_running=task_id if status == "active" else None,
            )
            if task_id not in ready:
                raise RecoveryConflict(
                    "task is not ready in GSD wave order: conflicting active or earlier work"
                )
            binding = self._task_binding(self._root, task)
            token = str(uuid.uuid4())
            now = _now()
            changed = conn.execute(
                "UPDATE tasks SET status='active', claim_token=?, attempt=attempt+1, "
                "base_revision=?, result_revision=NULL, path_revisions=NULL, last_outcome=NULL, "
                "updated_at=? WHERE delivery_id=? AND task_id=? AND status=?",
                (token, binding.revision_digest, now, delivery_id, task_id, status),
            )
            if changed.rowcount != 1:
                raise RecoveryConflict("task claim lost compare-and-set")
            if recovering:
                self._counter(conn, delivery_id, "recovered_tasks")
            conn.execute(
                "UPDATE deliveries SET updated_at=? WHERE delivery_id=?", (now, delivery_id)
            )
            return token

    def complete_task(self, delivery_id: str, task_id: str, token: str, outcome: Mapping, *,
                      owner: str, authorized: bool, branch: str | None = None,
                      head: str | None = None, verified_binding=None) -> dict:
        normalized = _normalize_outcome(outcome)
        with self._counted_tx(delivery_id) as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            self._check_branch(delivery, branch, head)
            row = self._task_row(conn, delivery_id, task_id)
            if (
                row["status"] != "active"
                or not isinstance(token, str)
                or not token
                or row["claim_token"] != token
            ):
                raise _CountedRejection(
                    "duplicate_attempts", "completion requires the current active claim token"
                )
            task = self._task(row)
            binding = self._task_binding(self._root, task)
            path_revisions = self._task_path_revisions(self._root, task)
            if verified_binding is not None:
                observed = (binding.scope_digest, binding.revision_digest)
                current = self._task_binding(self._root, task)
                if (verified_binding != observed or current.workspace != (
                    delivery["workspace_dev"], delivery["workspace_ino"]
                ) or verified_binding != (current.scope_digest, current.revision_digest)):
                    raise RecoveryConflict("verified files changed before task completion")
            now = _now()
            changed = conn.execute(
                "UPDATE tasks SET status=?, claim_token=NULL, result_revision=?, "
                "path_revisions=?, last_outcome=?, updated_at=? "
                "WHERE delivery_id=? AND task_id=? AND status='active' AND claim_token=?",
                (normalized["status"], binding.revision_digest, _canonical(path_revisions),
                 _canonical(normalized), now, delivery_id, task_id, token),
            )
            if changed.rowcount != 1:
                raise RecoveryConflict("task completion lost compare-and-set")
            checks = normalized.get("checks")
            failed = normalized.get("failed_checks", ())
            updates = {}
            if isinstance(checks, Mapping):
                updates.update(checks)
            elif isinstance(checks, list):
                updates.update({item["name"]: item["status"] for item in checks})
            for name in failed:
                updates[name] = "failed"
            for criterion, status in updates.items():
                if criterion not in task["checks"] or status not in EVIDENCE_STATUSES:
                    continue
                self._upsert_evidence(
                    conn, delivery, task_id, criterion, status,
                    binding.scope_digest, binding.revision_digest, owner, now,
                )
            conn.execute(
                "UPDATE deliveries SET updated_at=? WHERE delivery_id=?", (now, delivery_id)
            )
        return self.get_delivery(delivery_id, owner=owner, authorized=True)

    def _upsert_evidence(self, conn, delivery, task_id, criterion, status,
                         scope_digest, revision_digest, owner, now) -> None:
        conn.execute(
            "INSERT INTO evidence (delivery_id, task_id, criterion, assignment, owner, "
            "scope_digest, revision_digest, status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(delivery_id, task_id, criterion) DO UPDATE SET "
            "assignment=excluded.assignment, owner=excluded.owner, "
            "scope_digest=excluded.scope_digest, revision_digest=excluded.revision_digest, "
            "status=excluded.status, updated_at=excluded.updated_at",
            (delivery["delivery_id"], task_id, criterion, task_id, delivery["owner"],
             scope_digest, revision_digest, status, now),
        )

    def native_claim_dependencies(self, delivery_id, task_id, token, *, owner, authorized,
                                  branch, head):
        """Recheck the live GSD claim and saved prerequisite file revisions."""
        with self._tx(write=False) as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            self._check_branch(delivery, branch, head)
            row = self._task_row(conn, delivery_id, task_id)
            if row["status"] != "active" or row["claim_token"] != token:
                raise RecoveryConflict("native recovery requires the original active claim")
            task = self._task(row)
            writes = set(task["writes"])
            pending = set(task["depends_on"])
            observed = {}
            while pending:
                ident = min(pending)
                pending.remove(ident)
                dependency = self._task_row(conn, delivery_id, ident)
                if dependency["status"] != "accepted" or dependency["path_revisions"] is None:
                    raise RecoveryConflict(f"native recovery dependency is no longer accepted: {ident}")
                revisions = json.loads(dependency["path_revisions"])
                for path, saved in revisions.items():
                    if path not in writes and derive_revision_digest(self._root, [path]) != saved:
                        raise RecoveryConflict(f"native recovery dependency files changed: {ident}")
                observed[ident] = (dependency["result_revision"], revisions)
                pending.update(set(self._task(dependency)["depends_on"]) - observed.keys())
            return observed

    def approval_checkpoint(self, delivery_id, task_id, token, *, owner, authorized,
                            branch, head, verified_binding=None):
        """Read or save the verified task checkpoint for its exact active claim."""
        key = self._effect_key("verified-approval:" + str(token))
        with self._tx(write=verified_binding is not None) as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            self._check_branch(delivery, branch, head)
            row = self._task_row(conn, delivery_id, task_id)
            if row["status"] != "active" or row["claim_token"] != token:
                raise RecoveryConflict("verification checkpoint requires the active task claim")
            task = self._task(row)
            binding = self._task_binding(self._root, task)
            if binding.workspace != (delivery["workspace_dev"], delivery["workspace_ino"]):
                raise RecoveryConflict("approval checkpoint project identity changed")
            if verified_binding is not None and verified_binding != (
                binding.scope_digest, binding.revision_digest
            ):
                raise RecoveryConflict("verified files changed before saving the approval checkpoint")
            for dep in task["depends_on"]:
                dep_row = self._task_row(conn, delivery_id, dep)
                if (dep_row["status"] != "accepted" or dep_row["result_revision"]
                        != self._task_binding(self._root, self._task(dep_row)).revision_digest):
                    raise RecoveryConflict("verification checkpoint depends on changed work")
            expected = {
                "task": task_id,
                "scope": binding.scope_digest,
                "revision": binding.revision_digest,
                "checks": list(dict.fromkeys([task["expected_result"], *task["checks"]])),
            }
            prior = conn.execute(
                "SELECT result FROM effects WHERE delivery_id=? AND effect_key=? AND state='completed'",
                (delivery_id, key),
            ).fetchone()
            if prior is not None:
                if json.loads(prior["result"]) != expected:
                    raise RecoveryConflict("verified approval checkpoint no longer matches its revision")
                return expected
            if verified_binding is None:
                return None
            conn.execute(
                "INSERT INTO effects (delivery_id, effect_key, payload_digest, state, token, result, updated_at) "
                "VALUES (?, ?, ?, 'completed', NULL, ?, ?)",
                (delivery_id, key, _digest(expected), _canonical(expected), _now()),
            )
            return expected

    def record_evidence(self, delivery_id: str, task_id: str, criterion: str, status: str, *,
                        owner: str, authorized: bool, branch: str | None = None,
                        head: str | None = None) -> dict:
        if status not in EVIDENCE_STATUSES:
            raise ValueError("invalid evidence status")
        criterion = _text(criterion, "criterion", limit=500)
        with self._tx() as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            self._check_branch(delivery, branch, head)
            row = self._task_row(conn, delivery_id, task_id)
            if row["status"] not in ("active", "completed", "failed"):
                raise RecoveryConflict(f"task is {row['status']} and cannot record evidence")
            task = self._task(row)
            if criterion not in task["checks"]:
                raise ValueError("criterion is outside the task checks")
            binding = self._task_binding(self._root, task)
            if delivery["workspace_dev"] != binding.workspace[0] or delivery["workspace_ino"] != binding.workspace[1]:
                raise RecoveryConflict("project identity changed")
            now = _now()
            self._upsert_evidence(
                conn, delivery, task_id, criterion, status,
                binding.scope_digest, binding.revision_digest, delivery["owner"], now,
            )
            conn.execute(
                "UPDATE tasks SET updated_at=? WHERE delivery_id=? AND task_id=?",
                (now, delivery_id, task_id),
            )
            conn.execute(
                "UPDATE deliveries SET updated_at=? WHERE delivery_id=?", (now, delivery_id)
            )
        return self.get_delivery(delivery_id, owner=owner, authorized=True)

    def _evaluate_task(self, conn, delivery, row, *, branch_mismatch=False,
                       allow_completed=False) -> Acceptance:
        task = self._task(row)
        gaps: list[Gap] = []
        binding = self._task_binding(self._root, task)
        if binding.workspace != (delivery["workspace_dev"], delivery["workspace_ino"]):
            gaps.append(Gap("workspace", "stale-workspace"))
        if binding.scope_digest != delivery["scope_digest"]:
            pass  # Task scope is narrower than the delivery scope by design.
        evidence_rows = conn.execute(
            "SELECT * FROM evidence WHERE delivery_id=? AND task_id=?",
            (delivery["delivery_id"], row["task_id"]),
        ).fetchall()
        evidence = tuple(
            CriterionEvidence(
                item["criterion"], item["assignment"], item["owner"],
                item["scope_digest"], item["revision_digest"], item["status"],
            )
            for item in evidence_rows
        )
        candidate = Candidate(
            assignment=row["task_id"],
            owner=delivery["owner"],
            approved_scope_digest=binding.scope_digest,
            current_revision_digest=binding.revision_digest,
            criteria=tuple(task["checks"]),
            requires_review=False,
        )
        checked = check_acceptance(candidate, evidence)
        if row["status"] != "accepted" and not (
            allow_completed and row["status"] == "completed"
        ):
            gaps.append(Gap("task", row["status"]))
        gaps.extend(checked.gaps)
        for dep in task["depends_on"]:
            dep_row = self._task_row(conn, delivery["delivery_id"], dep)
            if dep_row["status"] != "accepted":
                gaps.append(Gap(f"dependency:{dep}", dep_row["status"]))
        if branch_mismatch:
            gaps.append(Gap("branch", "stale"))
        # Keep a deterministic order and avoid duplicate gaps.
        unique = tuple(dict.fromkeys(gaps))
        return _acceptance_from_gaps(delivery["owner"], unique)

    def task_acceptance(self, delivery_id: str, task_id: str, *, owner: str,
                        authorized: bool, branch: str | None = None,
                        head: str | None = None) -> Acceptance:
        with self._tx(write=False) as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            row = self._task_row(conn, delivery_id, task_id)
            supplied = self._current_branch(row, branch, head)
            mismatch = supplied is not None and supplied != (delivery["branch"], delivery["head"])
            return self._evaluate_task(conn, delivery, row, branch_mismatch=mismatch)

    def accept_task(self, delivery_id: str, task_id: str, *, owner: str, authorized: bool,
                    branch: str | None = None, head: str | None = None) -> Acceptance:
        with self._tx() as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            self._check_branch(delivery, branch, head)
            row = self._task_row(conn, delivery_id, task_id)
            if row["status"] == "accepted":
                return self._evaluate_task(conn, delivery, row)
            if row["status"] != "completed":
                return self._evaluate_task(conn, delivery, row)
            acceptance = self._evaluate_task(
                conn, delivery, row, allow_completed=True
            )
            if not acceptance.accepted:
                return acceptance
            task = self._task(row)
            binding = self._task_binding(self._root, task)
            now = _now()
            changed = conn.execute(
                "UPDATE tasks SET status='accepted', result_revision=?, updated_at=? "
                "WHERE delivery_id=? AND task_id=? AND status='completed'",
                (binding.revision_digest, now, delivery_id, task_id),
            )
            if changed.rowcount != 1:
                raise RecoveryConflict("task acceptance lost compare-and-set")
            conn.execute(
                "UPDATE deliveries SET updated_at=? WHERE delivery_id=?", (now, delivery_id)
            )
            return Acceptance("accepted", delivery["owner"], ())

    def repair_task(self, delivery_id: str, task_id: str, *, owner: str,
                    authorized: bool) -> dict:
        with self._tx() as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            row = self._task_row(conn, delivery_id, task_id)
            if row["status"] != "failed":
                raise RecoveryConflict("only a failed task can receive a targeted repair")
            task = self._task(row)
            try:
                outcome = json.loads(row["last_outcome"]) if row["last_outcome"] else {}
            except ValueError:
                outcome = {}
            if not isinstance(outcome, dict):
                outcome = {}
            outcome = dict(outcome)
            outcome["repair_attempt"] = task.get("repair_attempt", 0)
            try:
                repaired = gsd_waves.repair_from_outcome(task, outcome)
                if "independent_observations" in outcome:
                    repaired["repair_observations"] = outcome["independent_observations"]
            except ValueError:
                raise
            now = _now()
            changed = conn.execute(
                "UPDATE tasks SET task_json=?, status='pending', claim_token=NULL, "
                "base_revision=NULL, result_revision=NULL, path_revisions=NULL, "
                "last_outcome=NULL, updated_at=? "
                "WHERE delivery_id=? AND task_id=? AND status='failed'",
                (_canonical(repaired), now, delivery_id, task_id),
            )
            if changed.rowcount != 1:
                raise RecoveryConflict("task repair lost compare-and-set")
            conn.execute(
                "UPDATE deliveries SET updated_at=? WHERE delivery_id=?", (now, delivery_id)
            )
        return self.get_delivery(delivery_id, owner=owner, authorized=True)

    def record_review(self, delivery_id: str, *, reviewer: str, status: str, owner: str,
                      authorized: bool, branch: str | None = None,
                      head: str | None = None) -> dict:
        _flag(authorized, "current")
        owner = _owner(owner)
        reviewer = _text(reviewer, "reviewer", limit=200)
        if reviewer.casefold() == owner.casefold():
            raise PermissionError("independent review requires a non-owner reviewer")
        if status not in REVIEW_STATUSES:
            raise ValueError("invalid review status")
        with self._tx() as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            self._check_branch(delivery, branch, head)
            tasks = list(conn.execute(
                "SELECT * FROM tasks WHERE delivery_id=? ORDER BY position", (delivery_id,)
            ))
            for row in tasks:
                if row["status"] != "accepted":
                    raise RecoveryConflict("delivery tasks must be accepted before final review")
                if not self._evaluate_task(conn, delivery, row).accepted:
                    raise RecoveryConflict("delivery tasks are stale before final review")
            binding = self._binding(
                self._root, json.loads(delivery["approved_paths"])
            )
            if (
                binding.workspace != (delivery["workspace_dev"], delivery["workspace_ino"])
                or binding.scope_digest != delivery["scope_digest"]
            ):
                raise RecoveryConflict("delivery scope changed before review")
            now = _now()
            conn.execute(
                "INSERT INTO reviews (delivery_id, reviewer, scope_digest, revision_digest, "
                "status, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(delivery_id) DO UPDATE SET reviewer=excluded.reviewer, "
                "scope_digest=excluded.scope_digest, revision_digest=excluded.revision_digest, "
                "status=excluded.status, updated_at=excluded.updated_at",
                (delivery_id, reviewer, binding.scope_digest, binding.revision_digest,
                 status, now),
            )
            conn.execute(
                "UPDATE deliveries SET updated_at=? WHERE delivery_id=?", (now, delivery_id)
            )
        return self.get_delivery(delivery_id, owner=owner, authorized=True)

    # --- delivery acceptance and revalidation ---------------------------
    def _evaluate_delivery(self, conn, delivery, *, branch_mismatch=False) -> Acceptance:
        gaps: list[Gap] = []
        paths = json.loads(delivery["approved_paths"])
        binding = self._binding(self._root, paths)
        if binding.workspace != (delivery["workspace_dev"], delivery["workspace_ino"]):
            gaps.append(Gap("workspace", "stale-workspace"))
        if binding.scope_digest != delivery["scope_digest"]:
            gaps.append(Gap("scope", "stale-scope"))
        tasks = list(conn.execute(
            "SELECT * FROM tasks WHERE delivery_id=? ORDER BY position",
            (delivery["delivery_id"],),
        ))
        for row in tasks:
            checked = self._evaluate_task(
                conn, delivery, row, branch_mismatch=branch_mismatch
            )
            gaps.extend(checked.gaps)
        checklist = conn.execute(
            "SELECT frozen, review FROM acceptance_checklists WHERE delivery_id=?",
            (delivery["delivery_id"],),
        ).fetchone()
        if delivery["requires_review"] and checklist is None:
            review_row = conn.execute(
                "SELECT * FROM reviews WHERE delivery_id=?", (delivery["delivery_id"],)
            ).fetchone()
            review = None
            if review_row is not None:
                review = ReviewEvidence(
                    "delivery", delivery["owner"], review_row["scope_digest"],
                    review_row["revision_digest"], review_row["reviewer"],
                    review_row["status"],
                )
            synthetic = CriterionEvidence(
                "delivery", "delivery", delivery["owner"], binding.scope_digest,
                binding.revision_digest, "passed",
            )
            candidate = Candidate(
                "delivery", delivery["owner"], binding.scope_digest,
                binding.revision_digest, ("delivery",), True,
            )
            gaps.extend(check_acceptance(candidate, (synthetic,), review).gaps)
        if checklist is not None:
            frozen = json.loads(checklist["frozen"])
            try:
                target = acceptance_checklist.inspect_target(self._root, frozen, delivery["head"])
                saved = json.loads(checklist["review"]) if checklist["review"] else None
                verdicts = acceptance_checklist.evaluate(frozen, target, saved)
                gaps.extend(
                    Gap(row["id"], "tracked-acceptance-" + row["status"])
                    for row in verdicts if row["status"] != "pass"
                )
            except (OSError, ValueError, subprocess.SubprocessError):
                gaps.append(Gap("tracked-acceptance", "revision-unverified"))
        if branch_mismatch:
            gaps.append(Gap("branch", "stale"))
        unique = tuple(dict.fromkeys(gaps))
        return _acceptance_from_gaps(delivery["owner"], unique)

    def delivery_acceptance(self, delivery_id: str, *, owner: str, authorized: bool,
                            branch: str | None = None, head: str | None = None) -> Acceptance:
        with self._tx() as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            supplied = self._current_branch(delivery, branch, head)
            mismatch = supplied is not None and supplied != (delivery["branch"], delivery["head"])
            acceptance = self._evaluate_delivery(
                conn, delivery, branch_mismatch=mismatch
            )
            now = _now()
            if delivery["status"] != acceptance.status:
                conn.execute(
                    "UPDATE deliveries SET status=?, updated_at=? WHERE delivery_id=?",
                    (acceptance.status, now, delivery_id),
                )
            return acceptance

    def revalidate(self, delivery_id: str, *, owner: str, authorized: bool,
                   branch: str | None = None, head: str | None = None,
                   require_inactive: bool = False) -> Revalidation:
        """Recheck approved files and the supplied branch/head identity.

        Unrelated files outside the approved scope are never inspected or
        modified. Only tasks whose read/write scope overlaps a changed approved
        path (or all valid tasks when the branch/head changed) are invalidated.
        ``require_inactive`` rejects active claims inside the write transaction
        before changing any evidence, branch binding or task status.
        """
        if type(require_inactive) is not bool:
            raise ValueError("require_inactive must be boolean")
        supplied = self._current_branch(None, branch, head)
        with self._tx() as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            if require_inactive:
                active = conn.execute(
                    "SELECT task_id FROM tasks WHERE delivery_id=? AND status='active' "
                    "ORDER BY position LIMIT 1", (delivery_id,),
                ).fetchone()
                if active is not None:
                    raise RecoveryConflict(
                        f"active task requires explicit reconciliation before resume: {active['task_id']}"
                    )
            paths = json.loads(delivery["approved_paths"])
            binding = self._binding(self._root, paths)
            if binding.workspace != (delivery["workspace_dev"], delivery["workspace_ino"]):
                raise RecoveryConflict("project identity changed")
            if binding.scope_digest != delivery["scope_digest"]:
                raise RecoveryConflict("approved scope changed")
            branch_changed = supplied is not None and supplied != (
                delivery["branch"], delivery["head"]
            )
            if branch_changed and conn.execute(
                "SELECT 1 FROM effects WHERE delivery_id=? AND effect_key='handoff:publish'",
                (delivery_id,),
            ).fetchone():
                raise RecoveryConflict("Git revision cannot change after publication begins")
            invalidate_all = branch_changed
            if branch_changed:
                checklist = conn.execute(
                    "SELECT frozen FROM acceptance_checklists WHERE delivery_id=?", (delivery_id,),
                ).fetchone()
                if checklist is not None:
                    frozen = json.loads(checklist["frozen"])
                    try:
                        target = acceptance_checklist.inspect_target(self._root, frozen, supplied[1])
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        raise RecoveryConflict("tracked Git revision changed; decide scope") from error
                    if target.outside_scope or supplied[0] != delivery["branch"]:
                        raise RecoveryConflict("tracked Git scope changed; decide scope")
                    invalidate_all = False
            task_rows = list(conn.execute(
                "SELECT * FROM tasks WHERE delivery_id=? ORDER BY position", (delivery_id,)
            ))
            stored_revisions: dict[str, str] = {}
            for row in task_rows:
                if row["status"] not in ("completed", "accepted") or not row["path_revisions"]:
                    continue
                values = json.loads(row["path_revisions"])
                for path, digest in values.items():
                    # Tasks are in plan order; a later task that rewrites a
                    # shared path supplies the newest snapshot for that path.
                    stored_revisions[path] = digest
            current_paths = {}
            changed_files = []
            for path in sorted(stored_revisions):
                current = derive_revision_digest(self._root, [path])
                current_paths[path] = current
                if current != stored_revisions[path]:
                    changed_files.append(path)
            review_row = conn.execute(
                "SELECT * FROM reviews WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
            revision_changed = branch_changed or bool(changed_files) or (
                review_row is not None
                and review_row["revision_digest"] != binding.revision_digest
            )
            changed_set = set(changed_files)
            tasks_by_id = {row["task_id"]: self._task(row) for row in task_rows}
            statuses = {row["task_id"]: row["status"] for row in task_rows}
            stale_ids: set[str] = set()
            for row in task_rows:
                task = tasks_by_id[row["task_id"]]
                status = row["status"]
                scoped = set(task["reads"]) | set(task["writes"])
                if status not in ("completed", "accepted", "active"):
                    continue
                if invalidate_all:
                    stale_ids.add(row["task_id"])
                elif status in ("completed", "accepted"):
                    if scoped & changed_set:
                        stale_ids.add(row["task_id"])
                    else:
                        current_task = self._task_binding(self._root, task)
                        if row["result_revision"] != current_task.revision_digest:
                            stale_ids.add(row["task_id"])
            # A dependent task cannot remain accepted when its prerequisite is
            # stale or no longer accepted, even if their file scopes differ.
            changed = True
            while changed:
                changed = False
                for row in task_rows:
                    task_id = row["task_id"]
                    status = row["status"]
                    if task_id in stale_ids or status not in (
                        "completed", "accepted", "active"
                    ):
                        continue
                    task = tasks_by_id[task_id]
                    if any(
                        dep in stale_ids or statuses.get(dep) != "accepted"
                        for dep in task["depends_on"]
                    ):
                        stale_ids.add(task_id)
                        changed = True
            invalidated: list[str] = []
            preserved: list[str] = []
            now = _now()
            for row in task_rows:
                task_id = row["task_id"]
                status = row["status"]
                if task_id in stale_ids:
                    invalidated.append(task_id)
                    conn.execute(
                        "UPDATE tasks SET status='stale', claim_token=NULL, updated_at=? "
                        "WHERE delivery_id=? AND task_id=?",
                        (now, delivery_id, task_id),
                    )
                elif status in ("completed", "accepted", "active"):
                    preserved.append(task_id)
            if invalidated:
                self._counter(conn, delivery_id, "stale_evidence", len(invalidated))
            status = delivery["status"]
            if status == "accepted" and (invalidated or branch_changed):
                status = "blocked"
            new_branch, new_head = supplied if supplied is not None else (
                delivery["branch"], delivery["head"]
            )
            conn.execute(
                "UPDATE deliveries SET status=?, branch=?, head=?, updated_at=? "
                "WHERE delivery_id=?",
                (status, new_branch, new_head, now, delivery_id),
            )
            gaps: list[Gap] = []
            if branch_changed:
                gaps.append(Gap("branch", "changed"))
            if changed_files:
                gaps.append(Gap("files", "changed"))
            return Revalidation(
                branch_changed=branch_changed,
                revision_changed=revision_changed,
                changed_files=tuple(changed_files),
                invalidated=tuple(invalidated),
                preserved=tuple(preserved),
                gaps=tuple(gaps),
            )

    # --- idempotent side effects ----------------------------------------
    @staticmethod
    def _effect_key(value) -> str:
        if (
            not isinstance(value, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}", value)
        ):
            raise ValueError("invalid effect key")
        return value

    def claim_effect(self, delivery_id: str, effect_key: str, payload, *, owner: str,
                     authorized: bool) -> EffectClaim:
        key = self._effect_key(effect_key)
        payload_digest = _digest(_structured(payload, "effect payload"))
        with self._counted_tx(delivery_id) as conn:
            self._delivery_row(conn, delivery_id, owner, authorized)
            row = conn.execute(
                "SELECT * FROM effects WHERE delivery_id=? AND effect_key=?",
                (delivery_id, key),
            ).fetchone()
            if row is not None:
                if row["payload_digest"] != payload_digest:
                    raise RecoveryConflict("effect key was already used with another payload")
                if row["state"] == "completed":
                    self._counter(conn, delivery_id, "duplicate_effects")
                    return EffectClaim(
                        key, None, "completed", True,
                        json.loads(row["result"]) if row["result"] else None,
                    )
                raise _CountedRejection(
                    "duplicate_effects",
                    "effect is already claimed; reconcile the prior attempt before retrying",
                )
            token = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO effects (delivery_id, effect_key, payload_digest, state, token, "
                "result, updated_at) VALUES (?, ?, ?, 'claimed', ?, NULL, ?)",
                (delivery_id, key, payload_digest, token, _now()),
            )
            conn.execute(
                "UPDATE deliveries SET updated_at=? WHERE delivery_id=?",
                (_now(), delivery_id),
            )
            return EffectClaim(key, token, "claimed", False, None)

    def complete_effect(self, delivery_id: str, effect_key: str, token: str, result, *,
                        owner: str, authorized: bool) -> EffectClaim:
        key = self._effect_key(effect_key)
        normalized = _structured(result, "effect result")
        result_digest = _digest(normalized)
        with self._tx() as conn:
            self._delivery_row(conn, delivery_id, owner, authorized)
            row = conn.execute(
                "SELECT * FROM effects WHERE delivery_id=? AND effect_key=?",
                (delivery_id, key),
            ).fetchone()
            if row is None:
                raise KeyError(key)
            if row["state"] == "completed":
                if row["result"] and _digest(json.loads(row["result"])) == result_digest:
                    return EffectClaim(key, None, "completed", True, normalized)
                raise RecoveryConflict("effect was already completed with another result")
            if not isinstance(token, str) or not token or row["token"] != token:
                raise RecoveryConflict("effect completion requires the claiming token")
            conn.execute(
                "UPDATE effects SET state='completed', result=?, updated_at=? "
                "WHERE delivery_id=? AND effect_key=? AND state='claimed' AND token=?",
                (_canonical(normalized), _now(), delivery_id, key, token),
            )
            return EffectClaim(key, None, "completed", False, normalized)

    def reconcile_effect(self, delivery_id: str, effect_key: str, result, *,
                         owner: str, authorized: bool, publication_target: Mapping | None = None) -> EffectClaim:
        """Record an externally verified result for an interrupted claim."""
        key = self._effect_key(effect_key)
        normalized = _structured(result, "effect result")
        with self._tx() as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            if key == "handoff:publish":
                publication = json.loads(delivery["publication"] or "null")
                if not isinstance(publication, dict) or not publication.get("remote"):
                    raise RecoveryConflict("publication binding is unavailable")
                if publication_target is not None:
                    self._check_branch(delivery, publication_target["branch"], publication_target["head"])
                    if any(publication_target[name] != publication.get(name) for name in ("remote", "base", "base_oid")):
                        raise RecoveryConflict("reconciliation target differs from the publication claim")
                revisions = {name: publication[name] for name in ("head_oid", "base_oid") if name in publication}
                normalized = _validated_pr(normalized, publication["remote"], revisions=revisions)
            result_digest = _digest(normalized)
            row = conn.execute(
                "SELECT * FROM effects WHERE delivery_id=? AND effect_key=?",
                (delivery_id, key),
            ).fetchone()
            if row is None:
                raise KeyError(key)
            if row["state"] == "completed":
                if row["result"] and _digest(json.loads(row["result"])) == result_digest:
                    self._counter(conn, delivery_id, "duplicate_effects")
                    return EffectClaim(key, None, "completed", True, normalized)
                raise RecoveryConflict("effect was already completed with another result")
            conn.execute(
                "UPDATE effects SET state='completed', result=?, updated_at=? "
                "WHERE delivery_id=? AND effect_key=? AND state='claimed'",
                (_canonical(normalized), _now(), delivery_id, key),
            )
            return EffectClaim(key, None, "completed", False, normalized)

    def run_effect(self, delivery_id: str, effect_key: str, payload,
                   executor: Callable[[object], object], *, owner: str,
                   authorized: bool) -> EffectClaim:
        """Execute an effect at most once through a durable claim marker."""
        if not callable(executor):
            raise ValueError("executor must be callable")
        claim = self.claim_effect(
            delivery_id, effect_key, payload, owner=owner, authorized=authorized
        )
        if claim.state == "completed":
            return claim
        value = executor(_structured(payload, "effect payload"))
        return self.complete_effect(
            delivery_id, effect_key, claim.token, value,
            owner=owner, authorized=authorized,
        )

    # --- concise PR handoff and replay-safe publication ----------------
    def prepare_handoff(self, delivery_id: str, *, title: str, owner: str,
                        authorized: bool, branch: str | None = None,
                        head: str | None = None, changes: Sequence[str] | None = None,
                        risks: Sequence[str] | None = None, links: Sequence[str] | None = None,
                        related_issues: Sequence[int] | None = None,
                        reconciliation: Mapping | None = None) -> dict:
        title = _text(title, "handoff title", limit=160)
        changes = _lines(changes, "changes", allow_empty=False) if changes is not None else None
        risks = _lines(risks, "unresolved risks", allow_empty=True)
        links = _link_list(links)
        related = list(_issue_list(
            (ROADMAP_ISSUE,) if related_issues is None else related_issues,
            "related issues",
        ))
        related = ([ISSUE] if ISSUE in related else []) + [ROADMAP_ISSUE] + [
            number for number in related if number not in (ISSUE, ROADMAP_ISSUE)
        ]
        rec_status = "required-after-merge"
        if reconciliation is not None:
            if not isinstance(reconciliation, Mapping):
                raise ValueError("reconciliation must be a mapping")
            allowed = {"tracker_issue", "roadmap_issue", "status"}
            if not set(reconciliation) <= allowed:
                raise ValueError("unsupported reconciliation fields")
            if reconciliation.get("tracker_issue", TRACKER_ISSUE) != TRACKER_ISSUE:
                raise ValueError("reconciliation must use tracker issue #91")
            if reconciliation.get("roadmap_issue", ROADMAP_ISSUE) != ROADMAP_ISSUE:
                raise ValueError("reconciliation must use roadmap issue #19")
            rec_status = reconciliation.get("status", rec_status)
            if rec_status not in ("required-after-merge", "recorded"):
                raise ValueError("invalid reconciliation status")
        reconciliation_record = {
            "tracker_issue": TRACKER_ISSUE,
            "roadmap_issue": ROADMAP_ISSUE,
            "status": rec_status,
            "flow": "gateway/tracker_updates.py",
        }
        with self._tx() as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            self._check_branch(delivery, branch, head)
            paths = json.loads(delivery["approved_paths"])
            binding = self._binding(self._root, paths)
            branch_mismatch = False
            acceptance = self._evaluate_delivery(
                conn, delivery, branch_mismatch=branch_mismatch
            )
            if not acceptance.accepted:
                detail = ", ".join(f"{gap.name}:{gap.reason}" for gap in acceptance.gaps)
                raise RecoveryConflict("delivery is not accepted: " + detail)
            task_rows = list(conn.execute(
                "SELECT * FROM tasks WHERE delivery_id=? ORDER BY position", (delivery_id,)
            ))
            if changes is None:
                changes = tuple(
                    f"{row['task_id']}: {self._task(row)['objective']}"
                    for row in task_rows if row["status"] == "accepted"
                )
                if not changes:
                    raise RecoveryConflict("delivery has no accepted changes to hand off")
            checks = []
            for row in task_rows:
                if row["status"] != "accepted":
                    continue
                task = self._task(row)
                rows = {
                    item["criterion"]: item
                    for item in conn.execute(
                        "SELECT * FROM evidence WHERE delivery_id=? AND task_id=?",
                        (delivery_id, row["task_id"]),
                    )
                }
                for criterion in task["checks"]:
                    item = rows.get(criterion)
                    if item is None:
                        raise RecoveryConflict("accepted task is missing criterion evidence")
                    checks.append({
                        "task": row["task_id"],
                        "criterion": criterion,
                        "status": item["status"],
                        "revision_digest": item["revision_digest"],
                    })
            body_lines = ["## Changes"]
            body_lines.extend(f"- {item}" for item in changes)
            body_lines.extend(["", "## Checks"])
            body_lines.extend(
                f"- {item['task']}: {item['criterion']} — {item['status']} "
                f"({item['revision_digest'][:12]})"
                for item in checks
            )
            body_lines.extend(["", "## Unresolved risks"])
            if risks:
                body_lines.extend(f"- {item}" for item in risks)
            else:
                body_lines.append("- None reported.")
            body_lines.extend(["", "## Links"])
            body_lines.extend(f"- Roadmap #{number}" for number in related if number == ROADMAP_ISSUE)
            body_lines.extend(f"- Related issue #{number}" for number in related
                              if number != ROADMAP_ISSUE)
            if rec_status == "recorded":
                body_lines.append("- #91 tracker reconciliation recorded")
            else:
                body_lines.append("- #91 tracker reconciliation required after merge")
            body_lines.extend(f"- {url}" for url in links)
            body = "\n".join(body_lines) + "\n"
            digest = _digest({
                "title": title,
                "body": body,
                "branch": delivery["branch"],
                "head": delivery["head"],
                "acceptance_revision": binding.revision_digest,
                "scope_digest": binding.scope_digest,
            })
            handoff = {
                "title": title,
                "body": body,
                "digest": digest,
                "changes": list(changes),
                "checks": checks,
                "risks": list(risks),
                "links": list(links),
                "related_issues": related,
                "reconciliation": reconciliation_record,
                "branch": delivery["branch"],
                "head": delivery["head"],
                "scope_digest": binding.scope_digest,
                "acceptance_revision": binding.revision_digest,
            }
            publication = json.loads(delivery["publication"]) if delivery["publication"] else None
            if isinstance(publication, dict) and publication.get("state") == "published":
                raise RecoveryConflict("delivery handoff is already published")
            old_handoff = json.loads(delivery["handoff"]) if delivery["handoff"] else None
            if isinstance(old_handoff, dict) and old_handoff.get("digest") == digest:
                return old_handoff
            if isinstance(publication, dict) and publication.get("state") == "publishing":
                raise RecoveryConflict("delivery handoff cannot change after publication begins")
            conn.execute(
                "UPDATE deliveries SET handoff=?, publication=NULL, updated_at=? "
                "WHERE delivery_id=?",
                (_canonical(handoff), _now(), delivery_id),
            )
            return handoff

    def publish_handoff(self, delivery_id: str, *, owner: str, authorized: bool,
                        broker, session_id: str, request_id: str,
                        forge, remote: str,
                        base_branch: str = "main", branch: str | None = None,
                        head: str | None = None, base_oid: str | None = None,
                        expected_handoff_digest: str | None = None) -> Publication:
        """Publish once after a scoped host approval and accepted handoff.

        The work profile is disconnected from a Forge and returns ``blocked``.
        The personal profile may call a trusted conditional publisher. The
        publisher is invoked at most once for a handoff/remote binding; replay
        returns the recorded PR without calling it again.

        A base OID binds both exact Git revisions into the approval and the
        publisher payload. Its caller must enforce both OIDs at creation.
        """
        create_if_revisions = getattr(forge, "create_if_revisions", None)
        if not hasattr(broker, "evaluate") or not callable(broker.evaluate):
            raise ValueError("an approval broker is required")
        session_id = _text(session_id, "session id", limit=200)
        request_id = _text(request_id, "request id", limit=200)
        validate_publication_target(remote, base_branch)
        if base_oid is not None and (not isinstance(base_oid, str) or not _GIT_OID.fullmatch(base_oid)):
            raise ValueError("the approved base must be an exact Git object ID")
        pending_action = None
        with self._tx() as conn:
            delivery = self._delivery_row(conn, delivery_id, owner, authorized)
            self._check_branch(delivery, branch, head)
            handoff = json.loads(delivery["handoff"]) if delivery["handoff"] else None
            if not isinstance(handoff, dict):
                raise RecoveryConflict("prepare a handoff before publication")
            handoff_digest = handoff.get("digest")
            if expected_handoff_digest is not None and handoff_digest != expected_handoff_digest:
                return Publication("blocked", "reviewed-handoff-changed", handoff_digest=handoff_digest)
            publication = json.loads(delivery["publication"]) if delivery["publication"] else None
            if isinstance(publication, dict) and publication.get("state") == "published":
                if (
                    publication.get("handoff_digest") != handoff_digest
                    or publication.get("remote") != remote
                    or publication.get("base") != base_branch
                    or (base_oid is not None and publication.get("base_oid") != base_oid)
                ):
                    raise RecoveryConflict("another handoff or publication target is already published")
                return Publication(
                    "already_published", "recorded-publication",
                    handoff_digest=handoff_digest,
                    approval=publication.get("approval"),
                    pr=publication.get("pr"),
                )
            if base_oid is None and isinstance(publication, dict) and publication.get("state") in ("publishing", "denied"):
                base_oid = publication.get("base_oid")
            revisions = {}
            if base_oid is not None:
                head_oid = delivery["head"]
                if not _GIT_OID.fullmatch(head_oid) or len(head_oid) != len(base_oid):
                    raise ValueError("the approved head must be an exact Git object ID")
                revisions = {"head_oid": head_oid, "base_oid": base_oid}
            publish_payload = {
                "operation": "gsd-handoff-publish",
                "delivery_id": delivery_id,
                "handoff_digest": handoff_digest,
                "remote": remote,
                "head": delivery["branch"],
                "base": base_branch,
                "title": handoff["title"],
                "body_digest": hashlib.sha256(handoff["body"].encode("utf-8")).hexdigest(),
                **revisions,
            }
            payload_digest = _digest(publish_payload)
            if (
                isinstance(publication, dict)
                and publication.get("state") == "denied"
                and publication.get("handoff_digest") == handoff_digest
                and publication.get("remote") == remote
                and publication.get("payload_digest") == payload_digest
            ):
                return Publication(
                    "denied", publication.get("reason", "operator-denied"),
                    handoff_digest=handoff_digest,
                    approval=publication.get("approval"),
                )
            effect = conn.execute(
                "SELECT * FROM effects WHERE delivery_id=? AND effect_key='handoff:publish'",
                (delivery_id,),
            ).fetchone()
            if effect is not None:
                if effect["payload_digest"] != payload_digest:
                    raise RecoveryConflict("handoff changed after a publication attempt")
                if effect["state"] == "completed":
                    pr = _validated_pr(json.loads(effect["result"]), remote)
                    approval = (
                        publication.get("approval")
                        if isinstance(publication, dict) else None
                    )
                    recorded = {
                        "state": "published",
                        "handoff_digest": handoff_digest,
                        "remote": remote,
                        "head": delivery["branch"],
                        "base": base_branch,
                        "pr": pr,
                        "approval": approval,
                        **revisions,
                    }
                    conn.execute(
                        "UPDATE deliveries SET publication=?, updated_at=? WHERE delivery_id=?",
                        (_canonical(recorded), _now(), delivery_id),
                    )
                    return Publication(
                        "already_published", "recorded-publication",
                        handoff_digest=handoff_digest, approval=approval, pr=pr,
                    )
                approval = (
                    publication.get("approval")
                    if isinstance(publication, dict) else None
                )
                return Publication(
                    "blocked", "publication-in-flight-reconcile",
                    handoff_digest=handoff_digest, approval=approval,
                    effect_token=effect["token"],
                )
            if branch is not None or head is not None:
                supplied = self._current_branch(delivery, branch, head)
                mismatch = supplied != (delivery["branch"], delivery["head"])
            else:
                mismatch = False
            acceptance = self._evaluate_delivery(
                conn, delivery, branch_mismatch=mismatch
            )
            if not acceptance.accepted:
                return Publication(
                    "blocked", "delivery-not-accepted",
                    handoff_digest=handoff_digest, gaps=acceptance.gaps,
                )
            if not self.forge_enabled:
                return Publication(
                    "blocked", "forge-disabled-in-work-profile",
                    handoff_digest=handoff_digest,
                )
            if base_oid is None or not callable(create_if_revisions):
                return Publication("blocked", "revision-bound-publisher-required", handoff_digest=handoff_digest)
            request = {
                "request_id": request_id,
                "session_id": session_id,
                "action": "shell",
                "resource": "gh pr create",
                "command": "gh pr create",
                "working_directory": os.path.realpath(self._root),
                "arguments": publish_payload,
            }
            approved = None
            marker = (
                publication
                if isinstance(publication, dict)
                and publication.get("state") == "pending_approval"
                and publication.get("payload_digest") == payload_digest
                else None
            )
            if marker is not None:
                records = broker.decision_records()
                matches = [
                    record for record in records
                    if isinstance(record, dict)
                    and record.get("request_id") == request_id
                    and record.get("session_id") == session_id
                    and record.get("fingerprint") == marker.get("fingerprint")
                    and record.get("outcome") in ("allow", "deny")
                    and record.get("source") in ("operator", "operator-reject")
                ]
                if matches:
                    resolved = matches[-1]
                    if resolved["outcome"] == "deny":
                        denied_record = {
                            "state": "denied",
                            "handoff_digest": handoff_digest,
                            "remote": remote,
                            "payload_digest": payload_digest,
                            "reason": "operator-denied",
                            "approval": _approval_summary(resolved),
                            **revisions,
                        }
                        conn.execute(
                            "UPDATE deliveries SET publication=?, updated_at=? "
                            "WHERE delivery_id=?",
                            (_canonical(denied_record), _now(), delivery_id),
                        )
                        return Publication(
                            "denied", denied_record["reason"],
                            handoff_digest=handoff_digest,
                            approval=denied_record["approval"],
                        )
                    approved = _approval_summary(resolved)
                else:
                    pending = ()
                    if hasattr(broker, "pending_requests"):
                        pending = broker.pending_requests(session_id)
                    still_pending = any(
                        isinstance(item, dict)
                        and item.get("decision_id") == marker.get("decision_id")
                        for item in pending
                    )
                    if still_pending:
                        return Publication(
                            "approval_required", "manual-approval-pending",
                            handoff_digest=handoff_digest,
                            approval=marker.get("approval"),
                        )
                    marker = None
            if approved is None:
                decision = broker.evaluate(request)
                record = decision.as_dict() if hasattr(decision, "as_dict") else dict(decision)
                outcome = record.get("outcome")
                approval = _approval_summary(record)
                if outcome == "manual":
                    marker = {
                        "state": "pending_approval",
                        "handoff_digest": handoff_digest,
                        "remote": remote,
                        "payload_digest": payload_digest,
                        "fingerprint": record.get("fingerprint"),
                        "decision_id": record.get("decision_id"),
                        "approval": approval,
                        **revisions,
                    }
                    conn.execute(
                        "UPDATE deliveries SET publication=?, updated_at=? WHERE delivery_id=?",
                        (_canonical(marker), _now(), delivery_id),
                    )
                    return Publication(
                        "approval_required", "manual-approval-required",
                        handoff_digest=handoff_digest, approval=approval,
                    )
                if outcome == "deny":
                    reason = record.get("reason", "approval-denied")
                    denied_record = {
                        "state": "denied",
                        "handoff_digest": handoff_digest,
                        "remote": remote,
                        "payload_digest": payload_digest,
                        "reason": reason,
                        "approval": approval,
                        **revisions,
                    }
                    conn.execute(
                        "UPDATE deliveries SET publication=?, updated_at=? WHERE delivery_id=?",
                        (_canonical(denied_record), _now(), delivery_id),
                    )
                    return Publication(
                        "denied", reason,
                        handoff_digest=handoff_digest, approval=approval,
                    )
                if outcome != "allow":
                    raise RecoveryConflict("unsupported approval outcome")
                approved = approval
            token = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO effects (delivery_id, effect_key, payload_digest, state, token, "
                "result, updated_at) VALUES (?, 'handoff:publish', ?, 'claimed', ?, NULL, ?)",
                (delivery_id, payload_digest, token, _now()),
            )
            publishing = {
                "state": "publishing",
                "handoff_digest": handoff_digest,
                "remote": remote,
                "head": delivery["branch"],
                "base": base_branch,
                "approval": approved,
                **revisions,
            }
            conn.execute(
                "UPDATE deliveries SET publication=?, updated_at=? WHERE delivery_id=?",
                (_canonical(publishing), _now(), delivery_id),
            )
            pending_action = {
                "token": token,
                "pr_payload": {
                    "delivery_id": delivery_id,
                    "handoff_digest": handoff_digest,
                    "remote": remote,
                    "head": delivery["branch"],
                    "base": base_branch,
                    "title": handoff["title"],
                    "body": handoff["body"],
                    **revisions,
                },
                "approval": approved,
            }
        # The publisher callback runs outside the SQLite transaction. A crash
        # after this point leaves the durable claim in place so replay cannot
        # create a duplicate PR; reconcile_effect records the known result.
        raw = create_if_revisions(pending_action["pr_payload"])
        pr = _validated_pr(raw, remote, revisions=revisions)
        with self._tx() as conn:
            self._delivery_row(conn, delivery_id, owner, authorized)
            row = conn.execute(
                "SELECT * FROM effects WHERE delivery_id=? AND effect_key='handoff:publish'",
                (delivery_id,),
            ).fetchone()
            if (
                row is None
                or row["state"] != "claimed"
                or row["token"] != pending_action["token"]
            ):
                raise RecoveryConflict("publication claim changed before completion")
            published = {
                "state": "published",
                "handoff_digest": pending_action["pr_payload"]["handoff_digest"],
                "remote": remote,
                "head": pending_action["pr_payload"]["head"],
                "base": base_branch,
                "pr": pr,
                "approval": pending_action["approval"],
                **revisions,
            }
            conn.execute(
                "UPDATE effects SET state='completed', result=?, updated_at=? "
                "WHERE delivery_id=? AND effect_key='handoff:publish' AND token=?",
                (_canonical(pr), _now(), delivery_id, pending_action["token"]),
            )
            conn.execute(
                "UPDATE deliveries SET publication=?, updated_at=? WHERE delivery_id=?",
                (_canonical(published), _now(), delivery_id),
            )
        return Publication(
            "published", "approved-and-published",
            handoff_digest=pending_action["pr_payload"]["handoff_digest"],
            approval=pending_action["approval"], pr=pr,
        )


class _CountedRejection(Exception):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class _CountedTransaction:
    """Commit a rejection counter even though the operation is refused."""

    def __init__(self, store: RecoveryStore, delivery_id: str) -> None:
        self.store = store
        self.delivery_id = delivery_id
        self._context = None
        self._conn = None

    def __enter__(self):
        self._context = self.store._tx()
        self._conn = self._context.__enter__()
        return self._conn

    def __exit__(self, exc_type, exc, traceback):
        if isinstance(exc, _CountedRejection):
            self.store._counter(self._conn, self.delivery_id, exc.field)
            self._context.__exit__(None, None, None)
            raise RecoveryConflict(str(exc))
        return self._context.__exit__(exc_type, exc, traceback)


def _acceptance_from_gaps(owner: str, gaps: Sequence[Gap]) -> Acceptance:
    unique = tuple(dict.fromkeys(gaps))
    if not unique:
        return Acceptance("accepted", owner, ())
    if any(gap.reason.endswith("failed") for gap in unique):
        status = "failed"
    elif any(gap.reason.endswith("cancelled") for gap in unique):
        status = "cancelled"
    else:
        status = "blocked"
    return Acceptance(status, owner, unique)


def _reject_credentials(value, path="value") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("structured keys must be strings")
            normalized = key.casefold().replace("-", "_")
            if normalized == "token" or any(part in normalized for part in (
                "secret", "password", "passwd", "credential", "authorization",
                "api_key", "apikey", "access_token", "refresh_token",
                "private_key", "cookie",
            )):
                raise ValueError("credentials are not stored in recovery state")
            _reject_credentials(item, path + "." + key)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_credentials(item, path)
    elif isinstance(value, str):
        if _CONTROL.search(value):
            raise ValueError("control characters are not allowed in recovery state")


def _structured(value, label: str):
    try:
        _reject_credentials(value)
        text = json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and "credentials" in str(exc):
            raise
        raise ValueError(f"invalid {label}") from None
    if len(text.encode("utf-8")) > 65536:
        raise ValueError(f"{label} is too large")
    return json.loads(text)


def _approval_summary(record) -> dict:
    if not isinstance(record, Mapping):
        raise ValueError("malformed approval record")
    keys = (
        "decision_id", "request_id", "outcome", "reason", "source", "pattern",
        "scope", "persistent", "enforced_by",
    )
    result = {}
    for key in keys:
        if key in record:
            value = record[key]
            if key == "persistent":
                result[key] = bool(value)
            elif value is not None:
                result[key] = str(value)
    if result.get("outcome") not in ("allow", "deny", "manual"):
        raise ValueError("malformed approval outcome")
    return result


def _validated_pr(value, remote: str, *, revisions=None) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError("publisher must return a PR mapping")
    structured = _structured(value, "publisher result")
    if not isinstance(structured, dict):
        raise ValueError("publisher must return a PR mapping")
    number = structured.get("number")
    url = structured.get("url")
    if type(number) is not int or number <= 0 or not isinstance(url, str):
        raise ValueError("publisher result needs a PR number and URL")
    match = _PR_URL.fullmatch(url)
    if match is None:
        raise ValueError("publisher URL must be a credential-free GitHub PR URL")
    owner, repo, path_number = match.groups()
    expected_owner, expected_repo = remote.split("/", 1)
    if (
        owner.casefold() != expected_owner.casefold()
        or repo.casefold() != expected_repo.casefold()
        or int(path_number) != number
    ):
        raise ValueError("publisher PR URL does not match the approved remote or number")
    if revisions and any(structured.get(key) != oid for key, oid in revisions.items()):
        raise RecoveryConflict("published PR revisions do not match the approval")
    return {"number": number, "url": url}
