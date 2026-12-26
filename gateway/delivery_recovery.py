"""Private SQLite recovery journal for delivery edits and read-only recovery."""

import os
import sqlite3
import stat
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Sequence

if __package__:
    from .delivery_evidence import Candidate, CriterionEvidence, ReviewEvidence, check_acceptance
    from .delivery_revision import DeliveryBinding, RevisionBindingError, derive_delivery_binding
else:  # Direct discovery from gateway/.
    from delivery_evidence import Candidate, CriterionEvidence, ReviewEvidence, check_acceptance
    from delivery_revision import DeliveryBinding, RevisionBindingError, derive_delivery_binding

Action = Literal["ready_for_claim", "ready_for_consultation", "ready_for_verification",
                 "reuse", "reconcile", "cancelled"]
_Counter = Literal["duplicate_attempts", "stale_results", "recovered_assignments"]


class RecoveryConflict(RuntimeError):
    """The journal state cannot accept the requested transition."""


class _BindingChanged(RecoveryConflict):
    """The workspace or approved scope is readable but no longer matches."""


class _CountedRejection(Exception):
    """Reject before mutating the delivery record, but commit the counter."""

    def __init__(self, counter: _Counter, message: str) -> None:
        super().__init__(message)
        self.counter = counter


@dataclass(frozen=True)
class RecoveryCounts:
    """Denied repeat claims, obsolete results, and successful resumed claims."""

    duplicate_attempts: int = 0
    stale_results: int = 0
    recovered_assignments: int = 0


@dataclass(frozen=True)
class RecoveryRecord:
    assignment: str
    owner: str
    scope_digest: str
    base_revision: str
    state: str
    token: str | None = None
    resulting_revision: str | None = None
    accepted_revision: str | None = None


def _assignment(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError):
        raise ValueError("assignment must be a UUID") from None


def _authorize(row: sqlite3.Row, owner: str, authorized: bool) -> None:
    if authorized is not True or not isinstance(owner, str) or row["owner"] != owner:
        raise PermissionError("current authorization and matching owner are required")

def _record(row: sqlite3.Row) -> RecoveryRecord:
    return RecoveryRecord(
        row["assignment"], row["owner"], row["scope_digest"], row["base_revision"], row["state"],
        row["token"], row["resulting_revision"], row["accepted_revision"])


def _matching_binding(
    row: sqlite3.Row, root: str | os.PathLike[str], approved_paths: Sequence[str],
) -> DeliveryBinding:
    try:
        binding = derive_delivery_binding(root, approved_paths)
    except (RevisionBindingError, OSError) as exc:
        raise RecoveryConflict("workspace or approved scope cannot be verified") from exc
    if binding.workspace != (row["workspace_dev"], row["workspace_ino"]):
        raise _BindingChanged("workspace identity changed")
    if binding.scope_digest != row["scope_digest"]:
        raise _BindingChanged("approved scope changed")
    return binding


def _result_binding(
    row: sqlite3.Row, root: str | os.PathLike[str], approved_paths: Sequence[str],
) -> DeliveryBinding:
    try:
        return _matching_binding(row, root, approved_paths)
    except _BindingChanged as exc:
        raise _CountedRejection("stale_results", str(exc)) from exc


class Journal:
    """SQLite journal for a trusted coordinator; keep it in a private local directory."""

    def __init__(self, path: str | os.PathLike[str], *, read_only: bool = False,
                 create_exclusive: bool = False, existing_only: bool = False) -> None:
        if create_exclusive and (read_only or existing_only):
            raise ValueError("conflicting journal open modes")
        self._path = os.fspath(path)
        self._read_only = read_only
        self._existing_only = existing_only
        flags = os.O_RDONLY if read_only else os.O_RDWR
        if not (read_only or existing_only):
            flags |= os.O_CREAT
        if create_exclusive:
            flags |= os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
        fd = os.open(self._path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("journal must be a regular, singly-linked file")
            if info.st_mode & 0o077:
                raise ValueError("journal file must have private permissions")
            self._inode = (info.st_dev, info.st_ino)
        finally:
            os.close(fd)
        with self._tx() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(recovery)")}
            required = {"assignment", "owner", "scope_digest", "base_revision", "workspace_dev",
                        "workspace_ino", "state", "token", "resulting_revision", "accepted_revision"}
            if columns and not required.issubset(columns):
                raise RecoveryConflict("incompatible recovery journal schema")
            if not columns:
                if read_only or existing_only:
                    raise RecoveryConflict("recovery journal has no schema")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS recovery ("
                    "assignment TEXT PRIMARY KEY, owner TEXT NOT NULL, "
                    "scope_digest TEXT NOT NULL, base_revision TEXT NOT NULL, "
                    "workspace_dev INTEGER NOT NULL, workspace_ino INTEGER NOT NULL, "
                    "state TEXT NOT NULL CHECK (state IN "
                    "('pending','active','completed','accepted','cancelled')), "
                    "token TEXT UNIQUE, resulting_revision TEXT, accepted_revision TEXT)"
                )
            if not (read_only or existing_only):
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS consultation_retry ("
                    "assignment TEXT PRIMARY KEY, request TEXT, token TEXT, "
                    "phase TEXT NOT NULL CHECK (phase IN ('running','closed','retrying','retried')))"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS verification_retry ("
                    "assignment TEXT PRIMARY KEY, request_digest TEXT NOT NULL, "
                    "phase TEXT NOT NULL CHECK (phase IN ('running','closed','retried')))"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS recovery_counts ("
                    "assignment TEXT PRIMARY KEY, duplicate_attempts INTEGER NOT NULL, "
                    "stale_results INTEGER NOT NULL, recovered_assignments INTEGER NOT NULL)"
                )

    @contextmanager
    def _tx(self):
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._path, flags)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_mode & 0o077 or (info.st_dev, info.st_ino) != self._inode):
                raise RecoveryConflict("journal file identity or permissions changed")
        finally:
            os.close(fd)
        use_uri = self._read_only or self._existing_only
        mode = "ro" if self._read_only else "rw"
        target = Path(self._path).absolute().as_uri() + f"?mode={mode}" if use_uri else self._path
        with closing(sqlite3.connect(target, uri=use_uri, timeout=10.0,
                                     isolation_level=None)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN" if self._read_only else "BEGIN IMMEDIATE")
            yield conn

    @staticmethod
    def _increment(conn: sqlite3.Connection, assignment: str, counter: _Counter) -> None:
        conn.execute(
            "INSERT INTO recovery_counts VALUES (?, ?, ?, ?) "
            "ON CONFLICT(assignment) DO UPDATE SET "
            "duplicate_attempts=duplicate_attempts+excluded.duplicate_attempts, "
            "stale_results=stale_results+excluded.stale_results, "
            "recovered_assignments=recovered_assignments+excluded.recovered_assignments",
            (assignment, int(counter == "duplicate_attempts"), int(counter == "stale_results"),
             int(counter == "recovered_assignments")),
        )

    @contextmanager
    def _counted_tx(self, assignment: str):
        rejection = None
        with self._tx() as conn:
            try:
                yield conn
            except _CountedRejection as exc:
                if not self._read_only:
                    self._increment(conn, assignment, exc.counter)
                rejection = str(exc)
        if rejection is not None:
            raise RecoveryConflict(rejection)

    @staticmethod
    def _load(conn: sqlite3.Connection, assignment: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM recovery WHERE assignment=?", (assignment,)).fetchone()
        if row is None: raise KeyError(assignment)
        return row

    def register_pending(
        self, assignment: str, owner: str, root: str | os.PathLike[str], approved_paths: Sequence[str],
    ) -> RecoveryRecord:
        aid = _assignment(assignment)
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner must be non-empty")
        with self._tx() as conn:
            binding = derive_delivery_binding(root, approved_paths)
            workspace, scope, revision = binding.workspace, binding.scope_digest, binding.revision_digest
            row = conn.execute("SELECT * FROM recovery WHERE assignment=?", (aid,)).fetchone()
            if row is not None:
                key = (row["owner"], row["scope_digest"], row["base_revision"], row["workspace_dev"], row["workspace_ino"])
                if key != (owner, scope, revision, *workspace):
                    raise RecoveryConflict("assignment already has another context")
                return _record(row)
            conn.execute(
                "INSERT INTO recovery (assignment, owner, scope_digest, base_revision, workspace_dev, workspace_ino, state) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending')", (aid, owner, scope, revision, *workspace),
            )
            return RecoveryRecord(aid, owner, scope, revision, "pending")

    def read(self, assignment: str, *, owner: str, authorized: bool) -> RecoveryRecord:
        aid = _assignment(assignment)
        with self._tx() as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            return _record(row)

    def recovery_counts(self, assignment: str, *, owner: str, authorized: bool) -> RecoveryCounts:
        """Read aggregate counts only; inspecting a journal never increments them."""
        aid = _assignment(assignment)
        with self._tx() as conn:
            _authorize(self._load(conn, aid), owner, authorized)
            # Older journals can still be opened read-only, before the first writer upgrades them.
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='recovery_counts'"
            ).fetchone()
            if table is None:
                return RecoveryCounts()
            row = conn.execute("SELECT * FROM recovery_counts WHERE assignment=?", (aid,)).fetchone()
            if row is None:
                return RecoveryCounts()
            return RecoveryCounts(
                row["duplicate_attempts"], row["stale_results"], row["recovered_assignments"]
            )

    def claim_once(
        self, assignment: str, *, owner: str, authorized: bool,
        root: str | os.PathLike[str], approved_paths: Sequence[str], recovering: bool = False,
    ) -> str:
        """Claim once; a coordinator marks a resumed claim with recovering=True."""
        aid = _assignment(assignment)
        with self._counted_tx(aid) as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            if row["state"] != "pending":
                raise _CountedRejection("duplicate_attempts", "assignment is not pending")
            binding = _matching_binding(row, root, approved_paths)
            if binding.revision_digest != row["base_revision"]:
                raise RecoveryConflict("pending revision changed before claim")
            token = str(uuid.uuid4())
            changed = conn.execute(
                "UPDATE recovery SET state='active', token=? "
                "WHERE assignment=? AND state='pending' AND owner=?", (token, aid, owner),
            )
            if changed.rowcount != 1: raise RecoveryConflict("claim lost compare-and-set")
            if recovering is True:
                self._increment(conn, aid, "recovered_assignments")
            return token

    def require_unchanged_claim(
        self, assignment: str, token: str, *, owner: str, authorized: bool,
        root: str | os.PathLike[str], approved_paths: Sequence[str],
    ) -> None:
        """Check that a live claim has not changed files before fresh routing."""
        with self._tx() as conn:
            row = self._load(conn, _assignment(assignment))
            _authorize(row, owner, authorized)
            if row["state"] != "active" or not token or row["token"] != token:
                raise RecoveryConflict("assignment claim is no longer active")
            if _matching_binding(row, root, approved_paths).revision_digest != row["base_revision"]:
                raise RecoveryConflict("claimed files changed before fresh routing")

    def record_completion(
        self, assignment: str, token: str, *, owner: str, authorized: bool,
        root: str | os.PathLike[str], approved_paths: Sequence[str], resulting_revision: str,
    ) -> RecoveryRecord:
        """Acknowledge the producer's revision, not whatever is on disk at replay time."""
        aid = _assignment(assignment)
        with self._counted_tx(aid) as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            if (row["state"] not in ("active", "completed", "accepted")
                    or not token or row["token"] != token):
                raise _CountedRejection("stale_results", "completion requires a matching claim token")
            revision = _result_binding(row, root, approved_paths).revision_digest
            if revision != resulting_revision:
                raise _CountedRejection("stale_results", "completion does not match current revision")
            if row["state"] != "active":
                if revision == row["resulting_revision"]:
                    return _record(row)
                raise _CountedRejection("stale_results", "completion replay does not match recorded revision")
            changed = conn.execute(
                "UPDATE recovery SET state='completed', resulting_revision=? "
                "WHERE assignment=? AND state='active' AND token=? AND owner=?",
                (revision, aid, token, owner),
            )
            if changed.rowcount != 1: raise RecoveryConflict("completion lost compare-and-set")
            return _record(self._load(conn, aid))

    @staticmethod
    def _consultation_marker(conn, assignment):
        # Journals created before consultation recovery have no such checkpoint.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='consultation_retry'").fetchone():
            return conn.execute("SELECT * FROM consultation_retry WHERE assignment=?", (assignment,)).fetchone()
        return None

    @staticmethod
    def _consultation_binding(row, root, approved_paths):
        if _matching_binding(row, root, approved_paths).revision_digest != row["base_revision"]:
            raise _BindingChanged("consultation revision changed")

    def begin_consultation(self, assignment, worker, request, *, owner, authorized, root, approved_paths):
        """Checkpoint the read-only request and suspend the worker's write acknowledgement."""
        aid = _assignment(assignment)
        with self._tx() as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            if row["state"] != "active" or not worker or row["token"] != worker:
                raise RecoveryConflict("consultation requires a current worker claim")
            self._consultation_binding(row, root, approved_paths)
            token = str(uuid.uuid4())
            conn.execute("INSERT INTO consultation_retry VALUES (?, ?, ?, 'running') "
                         "ON CONFLICT(assignment) DO UPDATE SET request=excluded.request, "
                         "token=excluded.token, phase='running'", (aid, request, token))
            conn.execute("UPDATE recovery SET token=NULL WHERE assignment=?", (aid,))
            return token

    def claim_consultation_retry(self, assignment, *, owner, authorized, root, approved_paths):
        aid = _assignment(assignment)
        with self._counted_tx(aid) as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            marker = self._consultation_marker(conn, aid)
            if row["state"] != "active" or row["token"] is not None or marker is None:
                raise RecoveryConflict("no interrupted consultation to retry")
            if marker["phase"] in ("retrying", "retried"):
                raise _CountedRejection("duplicate_attempts", "consultation retry already spent")
            if marker["phase"] != "running":
                raise RecoveryConflict("original consultation already returned")
            self._consultation_binding(row, root, approved_paths)
            token = str(uuid.uuid4())
            conn.execute("UPDATE consultation_retry SET phase='retrying', token=?, request=NULL "
                         "WHERE assignment=?", (token, aid))
            self._increment(conn, aid, "recovered_assignments")
            return token, marker["request"]

    def close_consultation(self, assignment, token, *, owner, authorized, root, approved_paths,
                           resume_delivery=False):
        """Accept only the current producer's result, never releasing delivery on recovery."""
        aid = _assignment(assignment)
        with self._counted_tx(aid) as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            marker = self._consultation_marker(conn, aid)
            if (row["state"] != "active" or row["token"] is not None or marker is None or not token
                    or marker["token"] != token or marker["phase"] not in ("running", "retrying")):
                raise _CountedRejection("stale_results", "consultation is no longer current")
            original = marker["phase"] == "running"
            conn.execute("UPDATE consultation_retry SET phase=?, token=NULL, request=NULL WHERE assignment=?",
                         ("closed" if original else "retried", aid))
            try:
                self._consultation_binding(row, root, approved_paths)
            except RecoveryConflict as exc:
                raise _CountedRejection("stale_results", str(exc)) from exc
            if original and resume_delivery:
                worker = str(uuid.uuid4())
                conn.execute("UPDATE recovery SET token=? WHERE assignment=?", (worker, aid))
                return worker
            return None

    def _verification_binding(self, row, token, owner, authorized, root, approved_paths):
        _authorize(row, owner, authorized)
        if row["state"] != "completed" or row["token"] != token or not token:
            raise RecoveryConflict("verification requires current completion")
        binding = _matching_binding(row, root, approved_paths)
        if binding.revision_digest != row["resulting_revision"]:
            raise RecoveryConflict("completed revision changed")

    def begin_verification(self, assignment, token, request_digest, *, owner, authorized,
                           root, approved_paths):
        """Mark initial verifier dispatch, not an approval or provider result."""
        aid = _assignment(assignment)
        with self._tx() as conn:
            row = self._load(conn, aid)
            self._verification_binding(row, token, owner, authorized, root, approved_paths)
            conn.execute("INSERT INTO verification_retry VALUES (?, ?, 'running')", (aid, request_digest))

    def require_current_completion(self, assignment, token, *, owner, authorized, root, approved_paths):
        with self._tx() as conn:
            row = self._load(conn, _assignment(assignment))
            self._verification_binding(row, token, owner, authorized, root, approved_paths)

    def close_verification(self, assignment, token, *, owner, authorized):
        """Close the retry window before any original result can reach approval."""
        aid = _assignment(assignment)
        with self._counted_tx(aid) as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            if row["state"] != "completed" or row["token"] != token or not token:
                raise _CountedRejection("stale_results", "verification no longer owns completion")
            changed = conn.execute("UPDATE verification_retry SET phase='closed' "
                                   "WHERE assignment=? AND phase='running'", (aid,))
            if changed.rowcount != 1:
                raise RecoveryConflict("original verification is no longer running")

    def claim_verification_retry(self, assignment, request_digest, *, owner, authorized,
                                 root, approved_paths):
        """Fence the old producer and spend the one read-only retry before dispatch."""
        aid = _assignment(assignment)
        with self._counted_tx(aid) as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            marker = conn.execute("SELECT * FROM verification_retry WHERE assignment=?", (aid,)).fetchone()
            if marker is None or marker["request_digest"] != request_digest:
                raise RecoveryConflict("original verification request cannot be confirmed")
            if marker["phase"] == "retried" and row["state"] != "cancelled":
                raise _CountedRejection("duplicate_attempts", "verification retry already spent")
            if marker["phase"] != "running":
                raise RecoveryConflict("original verification already returned")
            self._verification_binding(row, row["token"], owner, authorized, root, approved_paths)
            token = str(uuid.uuid4())
            conn.execute("UPDATE verification_retry SET phase='retried' WHERE assignment=?", (aid,))
            conn.execute("UPDATE recovery SET token=? WHERE assignment=?", (token, aid))
            self._increment(conn, aid, "recovered_assignments")
            return _record(self._load(conn, aid))

    def record_acceptance(
        self, assignment: str, token: str, *, owner: str, authorized: bool,
        root: str | os.PathLike[str], approved_paths: Sequence[str],
        candidate: Candidate, evidence: Sequence[CriterionEvidence],
        review: ReviewEvidence | None = None,
    ) -> RecoveryRecord:
        aid = _assignment(assignment)
        with self._counted_tx(aid) as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            if candidate.assignment != aid or candidate.owner != owner:
                raise _CountedRejection("stale_results", "acceptance candidate context mismatch")
            replay = row["state"] == "accepted"
            if row["state"] not in ("completed", "accepted") or row["token"] != token:
                raise _CountedRejection("stale_results", "acceptance requires recorded completion")
            binding = _result_binding(row, root, approved_paths)
            revision = binding.revision_digest
            if revision != row["resulting_revision"]:
                raise _CountedRejection("stale_results", "acceptance is not bound to the resulting revision")
            if (candidate.approved_scope_digest != binding.scope_digest
                    or candidate.current_revision_digest != revision):
                raise _CountedRejection("stale_results", "acceptance candidate is not bound to current scope and revision")
            acceptance = check_acceptance(candidate, evidence, review)
            if any(gap.reason in ("assignment-mismatch", "owner-mismatch", "stale-scope", "stale-revision")
                   for gap in acceptance.gaps):
                raise _CountedRejection("stale_results", "delivery acceptance was not verified")
            if (not acceptance.accepted or candidate.requires_review is not True
                    or review is None or review.reviewer == owner):
                raise RecoveryConflict("delivery acceptance was not verified")
            if _result_binding(row, root, approved_paths) != binding:
                raise _CountedRejection("stale_results", "revision changed during acceptance")
            if replay:
                if revision != row["accepted_revision"]:
                    raise _CountedRejection("stale_results", "accepted revision changed")
                return _record(row)
            changed = conn.execute(
                "UPDATE recovery SET state='accepted', accepted_revision=resulting_revision "
                "WHERE assignment=? AND state='completed' AND token=? "
                "AND resulting_revision=? AND owner=?", (aid, token, revision, owner),
            )
            if changed.rowcount != 1: raise RecoveryConflict("acceptance lost compare-and-set")
            return _record(self._load(conn, aid))

    def cancel(self, assignment: str, *, owner: str, authorized: bool) -> RecoveryRecord:
        aid = _assignment(assignment)
        with self._tx() as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            if row["state"] == "cancelled":
                return _record(row)
            if row["state"] == "accepted": raise RecoveryConflict("accepted assignment cannot be cancelled")
            changed = conn.execute(
                "UPDATE recovery SET state='cancelled', token=NULL "
                "WHERE assignment=? AND owner=? AND state IN ('pending','active','completed')",
                (aid, owner),
            )
            if changed.rowcount != 1: raise RecoveryConflict("cancellation lost compare-and-set")
            if self._consultation_marker(conn, aid) is not None:
                conn.execute("DELETE FROM consultation_retry WHERE assignment=?", (aid,))
            return _record(self._load(conn, aid))

    def recovery_action(
        self, assignment: str, *, owner: str, authorized: bool,
        root: str | os.PathLike[str], approved_paths: Sequence[str],
    ) -> Action:
        aid = _assignment(assignment)
        with self._tx() as conn:
            row = self._load(conn, aid)
            _authorize(row, owner, authorized)
            state = row["state"]
            if state == "cancelled":
                return "cancelled"
            if state == "active":
                marker = self._consultation_marker(conn, aid)
                if row["token"] is None and marker is not None and marker["phase"] == "running":
                    try:
                        self._consultation_binding(row, root, approved_paths)
                    except RecoveryConflict:
                        return "reconcile"
                    return "ready_for_consultation"
                return "reconcile"
            try:
                revision = _matching_binding(row, root, approved_paths).revision_digest
            except RecoveryConflict:
                return "reconcile"
            if state == "pending" and revision == row["base_revision"]:
                return "ready_for_claim"
            if state == "completed" and revision == row["resulting_revision"]:
                return "ready_for_verification"
            if state == "accepted" and revision == row["accepted_revision"]:
                return "reuse"
            return "reconcile"
