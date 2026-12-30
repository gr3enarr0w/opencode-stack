"""Opt-in outage reconciliation for client requests and local tool work.

This module is deliberately not wired into a running client or gateway. It is
activated only by an explicit environment flag or constructor opt-in, and it
stores private reconciliation state in a caller-supplied local SQLite file. It
never selects another account, endpoint or provider, and it never replays an
uncertain request or write.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import uuid

OPT_IN_ENV = "OPENCODE_OUTAGE_RECOVERY"
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_TERMINAL = {"completed", "cancelled"}
_AUTH_CODES = {
    "missing_credentials", "invalid_credentials", "revoked_credentials",
    "model_not_granted",
}


class OutageConflict(RuntimeError):
    """The local outage journal cannot accept the requested transition."""


@dataclass(frozen=True)
class ToolActionStatus:
    action_id: str
    request_id: str
    kind: str
    digest: str
    state: str


@dataclass(frozen=True)
class RecoveryReport:
    request_id: str
    kind: str
    state: str
    stage: str
    work: str
    acknowledgement: str
    next_action: str
    attempts: int
    route_status: str
    reason: str | None
    destination: dict
    tool_actions: tuple[ToolActionStatus, ...]

    def as_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "kind": self.kind,
            "state": self.state,
            "stage": self.stage,
            "work": self.work,
            "acknowledgement": self.acknowledgement,
            "next_action": self.next_action,
            "attempts": self.attempts,
            "route_status": self.route_status,
            "reason": self.reason,
            "destination": dict(self.destination),
            "tool_actions": [
                {
                    "action_id": action.action_id,
                    "kind": action.kind,
                    "digest": action.digest,
                    "state": action.state,
                }
                for action in self.tool_actions
            ],
        }


def enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(OPT_IN_ENV) == "1"


def _require_opt_in(*, enabled_flag=None, environ=None) -> None:
    env = os.environ if environ is None else environ
    opted_in = env.get(OPT_IN_ENV) == "1" if enabled_flag is None else enabled_flag is True
    if not opted_in:
        raise ValueError(f"outage recovery requires {OPT_IN_ENV}=1 or explicit enabled=True")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _identifier(value, label) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"{label} must be a short identifier")
    return value


def _digest(value, label) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _body_digest(body) -> str:
    if not isinstance(body, dict):
        raise ValueError("chat body must be a JSON object")
    try:
        encoded = json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError):
        raise ValueError("chat body must be finite JSON") from None
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest(), encoded


def _value_digest(value) -> str:
    try:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError):
        raise ValueError("response must be finite JSON") from None
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _client_destination(client, account, provider) -> dict:
    if client is None:
        raise ValueError("chat work requires a client destination")
    endpoint = getattr(client, "endpoint", None)
    identity = getattr(client, "expected_identity", None)
    surface = getattr(client, "surface", None)
    if not isinstance(endpoint, str) or not endpoint:
        raise ValueError("client destination requires an endpoint")
    if not isinstance(identity, str) or not identity:
        raise ValueError("client destination requires an expected identity")
    for value, label in ((account, "account"), (provider, "provider")):
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"{label} must be a non-empty string when supplied")
    return {
        "endpoint": endpoint,
        "identity": identity,
        "surface": surface,
        "account": account,
        "provider": provider,
    }


def _is_auth_error(exc) -> bool:
    status = getattr(exc, "status", None)
    code = getattr(exc, "code", None)
    if code in _AUTH_CODES or code == "identity_mismatch":
        return True
    return status in (401, 403) and code != "upstream_denied"


def _is_unreachable(exc) -> bool:
    code = getattr(exc, "code", None)
    return code == "unreachable" or isinstance(exc, ConnectionRefusedError)


def _public_error(exc) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    return type(exc).__name__


def reconcile_existing(
    path,
    request_id: str,
    client,
    *,
    account=None,
    provider=None,
    enabled: bool | None = None,
    environ=None,
) -> RecoveryReport:
    """Reconcile one record in an existing journal and return its safe action.

    This is the read/reconnect client entrypoint. It never creates a journal,
    never resumes or replays work, and fails closed when the stored destination
    or authorization was denied. Only model discovery is called; dispatch stays
    an explicit caller decision based on the returned ``next_action``.
    """
    journal = Path(path)
    try:
        os.lstat(journal)
    except FileNotFoundError:
        raise FileNotFoundError(f"outage journal does not exist: {journal}") from None
    with OutageRecovery(journal, enabled=enabled, environ=environ) as recovery:
        report = recovery.report(request_id)
        if report.route_status == "denied":
            raise PermissionError(
                f"route denied: {report.reason or 'authorization or destination changed'}"
            )
        if report.state in _TERMINAL:
            return report
        return recovery.reconnect(
            request_id, client, account=account, provider=provider
        )


class OutageRecovery:
    """Private local journal for opt-in outage reconciliation.

    Callers supply the only accepted destination through the authenticated
    client itself. A reconnect compares endpoint, identity, surface, account and
    provider exactly and refuses any mismatch instead of switching routes.
    """

    def __init__(self, path, *, enabled: bool | None = None, environ=None) -> None:
        _require_opt_in(enabled_flag=enabled, environ=environ)
        self.path = Path(path)
        fd = os.open(
            self.path,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("outage journal must be a regular, singly-linked file")
            if info.st_mode & 0o077:
                raise ValueError("outage journal file must have private permissions")
        finally:
            os.close(fd)
        import threading

        self._active_streams = {}
        self._cancelled = set()
        self._streams_lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS work (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                state TEXT NOT NULL,
                stage TEXT NOT NULL,
                destination TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                body TEXT,
                model TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                dispatch_id TEXT,
                response_digest TEXT,
                route_status TEXT NOT NULL DEFAULT 'not_checked',
                reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tool_actions (
                id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL REFERENCES work(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                digest TEXT NOT NULL,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )

    def close(self) -> None:
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    @contextmanager
    def _tx(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        else:
            self._db.execute("COMMIT")

    @staticmethod
    def _load(conn, request_id: str):
        row = conn.execute("SELECT * FROM work WHERE id=?", (request_id,)).fetchone()
        if row is None:
            raise KeyError(request_id)
        return row

    @staticmethod
    def _actions(conn, request_id: str):
        rows = conn.execute(
            "SELECT * FROM tool_actions WHERE request_id=? ORDER BY created_at, id",
            (request_id,),
        ).fetchall()
        return tuple(
            ToolActionStatus(
                row["id"], row["request_id"], row["kind"], row["digest"], row["state"]
            )
            for row in rows
        )

    @staticmethod
    def _report(row, actions) -> RecoveryReport:
        state = row["state"]
        stage = row["stage"]
        applied = [action for action in actions if action.state == "applied"]
        if state == "completed":
            work = "completed"
        elif state == "unsent":
            work = "unsent"
        elif state == "awaiting_ack" or row["response_digest"]:
            work = "completed"
        elif state == "cancelled":
            if row["attempts"] == 0 and not actions:
                work = "unsent"
            elif row["response_digest"] or applied:
                work = "completed"
            else:
                work = "uncertain"
        elif stage == "after_tool_action":
            work = "completed" if applied and len(applied) == len(actions) else "uncertain"
        else:
            work = "uncertain"

        if state == "completed" and stage == "acknowledged":
            acknowledgement = "confirmed"
        elif state == "cancelled":
            acknowledgement = "cancelled"
        elif state == "awaiting_ack":
            acknowledgement = "pending"
        elif state == "uncertain" and stage in (
            "before_acknowledgement", "after_tool_action",
        ):
            acknowledgement = "pending"
        elif row["route_status"] == "denied":
            acknowledgement = "denied"
        else:
            acknowledgement = "not_sent"

        if state in _TERMINAL:
            next_action = "none"
        elif work == "completed":
            next_action = "acknowledge"
        elif work == "unsent":
            next_action = "cancel" if row["route_status"] == "denied" else "resume"
        elif row["route_status"] == "denied":
            next_action = "cancel"
        else:
            next_action = "reconcile"

        return RecoveryReport(
            request_id=row["id"],
            kind=row["kind"],
            state=state,
            stage=stage,
            work=work,
            acknowledgement=acknowledgement,
            next_action=next_action,
            attempts=row["attempts"],
            route_status=row["route_status"],
            reason=row["reason"],
            destination=json.loads(row["destination"]),
            tool_actions=actions,
        )

    def report(self, request_id: str) -> RecoveryReport:
        request_id = _identifier(request_id, "request_id")
        with self._tx() as conn:
            return self._report(
                self._load(conn, request_id), self._actions(conn, request_id)
            )

    def pending(self) -> list[RecoveryReport]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM work WHERE state NOT IN ('completed','cancelled') "
                "ORDER BY created_at, id"
            ).fetchall()
            return [
                self._report(row, self._actions(conn, row["id"])) for row in rows
            ]

    def prepare(
        self,
        request_id: str,
        *,
        client=None,
        body=None,
        kind: str = "chat",
        target=None,
        content_digest=None,
        account=None,
        provider=None,
    ) -> RecoveryReport:
        request_id = _identifier(request_id, "request_id")
        if kind not in ("chat", "write", "local"):
            raise ValueError("kind must be chat, write or local")
        if kind == "chat":
            if body is None:
                raise ValueError("chat work requires a request body")
            digest, encoded_body = _body_digest(body)
            model = body.get("model")
            if not isinstance(model, str) or not model:
                raise ValueError("chat body requires a model alias")
            destination = _client_destination(client, account, provider)
        else:
            if client is not None or body is not None:
                raise ValueError("local work must not carry a remote client or body")
            if target is None or not str(target):
                raise ValueError("local work requires a target")
            digest = _digest(content_digest, "content_digest")
            encoded_body = None
            model = None
            destination = {
                "local": str(target),
                "account": account,
                "provider": provider,
            }
        destination_text = json.dumps(
            destination, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        now = _now()
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM work WHERE id=?", (request_id,)
            ).fetchone()
            if existing is not None:
                if (
                    existing["kind"] != kind
                    or existing["payload_digest"] != digest
                    or existing["destination"] != destination_text
                ):
                    raise OutageConflict(
                        "request ID already has different work or destination"
                    )
                return self._report(existing, self._actions(conn, request_id))
            conn.execute(
                "INSERT INTO work (id, kind, state, stage, destination, payload_digest, "
                "body, model, created_at, updated_at) "
                "VALUES (?, ?, 'unsent', 'before_dispatch', ?, ?, ?, ?, ?, ?)",
                (
                    request_id, kind, destination_text, digest, encoded_body,
                    model, now, now,
                ),
            )
            return self._report(self._load(conn, request_id), ())

    def _assert_destination(self, row, client, account, provider) -> None:
        if row["kind"] != "chat":
            raise OutageConflict("local work has no remote destination")
        expected = json.loads(row["destination"])
        actual = _client_destination(client, account, provider)
        if actual != expected:
            raise PermissionError(
                "destination changed; refusing to use another account, endpoint or provider"
            )

    def reconnect(self, request_id: str, client, *, account=None, provider=None) -> RecoveryReport:
        request_id = _identifier(request_id, "request_id")
        changed = False
        with self._tx() as conn:
            row = self._load(conn, request_id)
            if row["state"] in _TERMINAL:
                raise OutageConflict("terminal work cannot reconnect")
            try:
                self._assert_destination(row, client, account, provider)
            except (PermissionError, ValueError):
                conn.execute(
                    "UPDATE work SET route_status='denied', reason='destination_changed', "
                    "updated_at=? WHERE id=?",
                    (_now(), request_id),
                )
                changed = True
            else:
                body = json.loads(row["body"]) if row["body"] else None
                model = row["model"]
        if changed:
            raise PermissionError(
                "destination changed; refusing to use another account, endpoint or provider"
            )
        try:
            listing = client.models()
        except Exception as exc:
            reason = _public_error(exc)
            if _is_auth_error(exc):
                with self._tx() as conn:
                    conn.execute(
                        "UPDATE work SET route_status='denied', reason=?, updated_at=? WHERE id=?",
                        (reason, _now(), request_id),
                    )
                raise PermissionError(f"route denied after reconnect: {reason}") from None
            if _is_unreachable(exc):
                with self._tx() as conn:
                    conn.execute(
                        "UPDATE work SET route_status='unreachable', reason=?, updated_at=? "
                        "WHERE id=?",
                        (reason, _now(), request_id),
                    )
                raise ConnectionError(f"destination unavailable: {reason}") from None
            with self._tx() as conn:
                conn.execute(
                    "UPDATE work SET route_status='denied', reason=?, updated_at=? WHERE id=?",
                    (reason, _now(), request_id),
                )
            raise PermissionError(f"route unavailable after reconnect: {reason}") from None
        if not isinstance(listing, dict) or not isinstance(listing.get("data"), list):
            with self._tx() as conn:
                conn.execute(
                    "UPDATE work SET route_status='denied', reason='model_list_malformed', "
                    "updated_at=? WHERE id=?",
                    (_now(), request_id),
                )
            raise PermissionError("destination model list was malformed")
        models = {
            item.get("id") for item in listing["data"]
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        if not isinstance(model, str) or model not in models:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE work SET route_status='denied', reason='model_not_granted', "
                    "updated_at=? WHERE id=?",
                    (_now(), request_id),
                )
            raise PermissionError(f"requested route is not authorized: {model or body}")
        with self._tx() as conn:
            conn.execute(
                "UPDATE work SET route_status='authenticated', reason=NULL, updated_at=? "
                "WHERE id=?",
                (_now(), request_id),
            )
            return self._report(
                self._load(conn, request_id), self._actions(conn, request_id)
            )

    def resume(
        self,
        request_id: str,
        client,
        *,
        account=None,
        provider=None,
        disconnect_before_dispatch: bool = False,
        disconnect_after_response: bool = False,
        acknowledge: bool = True,
        on_event=None,
    ) -> RecoveryReport:
        request_id = _identifier(request_id, "request_id")
        changed = False
        with self._tx() as conn:
            row = self._load(conn, request_id)
            if row["kind"] != "chat":
                raise OutageConflict("only unsent chat requests can resume")
            if row["state"] != "unsent":
                raise OutageConflict(
                    "only unsent work can resume; reconcile uncertain or completed work"
                )
            actions = self._actions(conn, request_id)
            if actions:
                raise OutageConflict(
                    "pending or applied tool actions must be reconciled before resuming"
                )
            try:
                self._assert_destination(row, client, account, provider)
            except (PermissionError, ValueError):
                conn.execute(
                    "UPDATE work SET route_status='denied', reason='destination_changed', "
                    "updated_at=? WHERE id=?",
                    (_now(), request_id),
                )
                changed = True
            else:
                body = json.loads(row["body"])
        if changed:
            raise PermissionError(
                "destination changed; refusing to use another account, endpoint or provider"
            )
        if disconnect_before_dispatch:
            return self.disconnect(request_id, "before_dispatch")
        self.reconnect(request_id, client, account=account, provider=provider)
        with self._tx() as conn:
            row = self._load(conn, request_id)
            if row["state"] != "unsent":
                raise OutageConflict("work changed before dispatch")
            conn.execute(
                "UPDATE work SET state='dispatched', stage='during_stream', "
                "attempts=attempts+1, dispatch_id=?, reason=NULL, updated_at=? WHERE id=?",
                (uuid.uuid4().hex, _now(), request_id),
            )
            body = json.loads(row["body"])

        stream = body.get("stream") is True
        with self._streams_lock:
            already_cancelled = request_id in self._cancelled
        if already_cancelled:
            return self.report(request_id)
        try:
            if stream:
                stream_obj = client.stream_chat(body)
                with self._streams_lock:
                    self._active_streams[request_id] = stream_obj
                    cancel_now = request_id in self._cancelled
                if cancel_now:
                    cancel = getattr(stream_obj, "cancel", None)
                    if callable(cancel):
                        cancel()
                events = []
                try:
                    for event in stream_obj:
                        with self._streams_lock:
                            if request_id in self._cancelled:
                                break
                        events.append(event)
                        if on_event is not None:
                            on_event(event)
                finally:
                    with self._streams_lock:
                        if self._active_streams.get(request_id) is stream_obj:
                            del self._active_streams[request_id]
                error_event = getattr(stream_obj, "error_event", None)
                if error_event is None:
                    error_event = next(
                        (event.get("error") for event in events
                         if isinstance(event, dict) and isinstance(event.get("error"), dict)),
                        None,
                    )
                with self._streams_lock:
                    cancelled_now = request_id in self._cancelled
                if cancelled_now:
                    return self.report(request_id)
                if error_event is not None:
                    raise OutageConflict("stream reported an error event")
                digest = _value_digest(events)
            else:
                payload = client.chat(body)
                digest = _value_digest(payload)
        except Exception as exc:
            return self._fail_dispatch(request_id, exc)
        with self._tx() as conn:
            row = self._load(conn, request_id)
            if row["state"] == "cancelled":
                return self._report(row, self._actions(conn, request_id))
            if row["state"] != "dispatched":
                raise OutageConflict("dispatch state changed before response acknowledgement")
            conn.execute(
                "UPDATE work SET state='awaiting_ack', stage='before_acknowledgement', "
                "response_digest=?, route_status='authenticated', reason=NULL, updated_at=? "
                "WHERE id=?",
                (digest, _now(), request_id),
            )
        if disconnect_after_response:
            return self.disconnect(request_id, "before_acknowledgement")
        if acknowledge:
            return self.acknowledge(request_id)
        return self.report(request_id)

    def _fail_dispatch(self, request_id: str, exc) -> RecoveryReport:
        with self._streams_lock:
            if request_id in self._cancelled:
                return self.report(request_id)
        if isinstance(exc, OutageConflict):
            # A stream error event after dispatch is still an uncertain response.
            return self.disconnect(request_id, "during_stream", reason="stream_error")
        reason = _public_error(exc)
        if _is_auth_error(exc):
            with self._tx() as conn:
                conn.execute(
                    "UPDATE work SET state='unsent', stage='before_dispatch', "
                    "route_status='denied', reason=?, updated_at=? WHERE id=?",
                    (reason, _now(), request_id),
                )
                return self._report(
                    self._load(conn, request_id), self._actions(conn, request_id)
                )
        return self.disconnect(request_id, "during_stream", reason=reason)

    def disconnect(
        self, request_id: str, stage: str, *, reason: str | None = None
    ) -> RecoveryReport:
        request_id = _identifier(request_id, "request_id")
        now = _now()
        with self._tx() as conn:
            row = self._load(conn, request_id)
            if row["state"] in _TERMINAL:
                raise OutageConflict("terminal work cannot record a new disconnect")
            if stage == "before_dispatch":
                if row["state"] != "unsent":
                    raise OutageConflict("dispatched work cannot be reported as unsent")
                conn.execute(
                    "UPDATE work SET stage='before_dispatch', reason=?, updated_at=? WHERE id=?",
                    (reason, now, request_id),
                )
            elif stage == "during_stream":
                if row["state"] not in ("dispatched", "streaming"):
                    raise OutageConflict("only dispatched or streaming work can be interrupted")
                conn.execute(
                    "UPDATE work SET state='uncertain', stage='during_stream', reason=?, "
                    "updated_at=? WHERE id=?",
                    (reason, now, request_id),
                )
            elif stage == "after_tool_action":
                actions = self._actions(conn, request_id)
                if not actions:
                    raise OutageConflict("no local tool action is recorded for this request")
                if any(action.state == "unsent" for action in actions):
                    raise OutageConflict("the tool action has not reached a reconciled state")
                conn.execute(
                    "UPDATE work SET state='uncertain', stage='after_tool_action', reason=?, "
                    "updated_at=? WHERE id=?",
                    (reason, now, request_id),
                )
            elif stage == "before_acknowledgement":
                if row["state"] != "awaiting_ack" or not row["response_digest"]:
                    raise OutageConflict("no completed response is awaiting acknowledgement")
                conn.execute(
                    "UPDATE work SET stage='before_acknowledgement', reason=?, updated_at=? "
                    "WHERE id=?",
                    (reason, now, request_id),
                )
            else:
                raise ValueError(
                    "stage must be before_dispatch, during_stream, after_tool_action "
                    "or before_acknowledgement"
                )
            return self._report(
                self._load(conn, request_id), self._actions(conn, request_id)
            )

    def begin_tool_action(
        self, action_id: str, request_id: str, *, digest: str, kind: str = "write"
    ) -> ToolActionStatus:
        action_id = _identifier(action_id, "action_id")
        request_id = _identifier(request_id, "request_id")
        digest = _digest(digest, "digest")
        if kind not in ("write", "edit", "local"):
            raise ValueError("tool action kind must be write, edit or local")
        now = _now()
        with self._tx() as conn:
            row = self._load(conn, request_id)
            if row["state"] in _TERMINAL:
                raise OutageConflict("terminal work cannot start another tool action")
            existing = conn.execute(
                "SELECT * FROM tool_actions WHERE id=?", (action_id,)
            ).fetchone()
            if existing is not None:
                if (
                    existing["request_id"] != request_id
                    or existing["kind"] != kind
                    or existing["digest"] != digest
                ):
                    raise OutageConflict("tool action ID already has different work")
                if existing["state"] == "applied":
                    raise OutageConflict("tool action already applied; do not replay it")
                if existing["state"] == "uncertain":
                    raise OutageConflict("tool action is uncertain; reconcile before retry")
                return ToolActionStatus(
                    existing["id"], existing["request_id"], existing["kind"],
                    existing["digest"], existing["state"],
                )
            conn.execute(
                "INSERT INTO tool_actions (id, request_id, kind, digest, state, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, 'unsent', ?, ?)",
                (action_id, request_id, kind, digest, now, now),
            )
            return ToolActionStatus(action_id, request_id, kind, digest, "unsent")

    def complete_tool_action(
        self, action_id: str, *, applied: bool = True, digest: str | None = None
    ) -> ToolActionStatus:
        action_id = _identifier(action_id, "action_id")
        if digest is not None:
            digest = _digest(digest, "digest")
        now = _now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM tool_actions WHERE id=?", (action_id,)
            ).fetchone()
            if row is None:
                raise KeyError(action_id)
            if digest is not None and digest != row["digest"]:
                raise OutageConflict("tool action digest changed")
            if row["state"] == "applied":
                if applied:
                    return ToolActionStatus(
                        row["id"], row["request_id"], row["kind"], row["digest"], row["state"]
                    )
                raise OutageConflict("applied tool action cannot be made uncertain")
            if row["state"] == "uncertain":
                raise OutageConflict("uncertain tool action cannot be replayed or completed")
            state = "applied" if applied else "uncertain"
            conn.execute(
                "UPDATE tool_actions SET state=?, updated_at=? WHERE id=?",
                (state, now, action_id),
            )
            return ToolActionStatus(
                row["id"], row["request_id"], row["kind"], row["digest"], state
            )

    def record_tool_action(
        self,
        request_id: str,
        action_id: str,
        *,
        digest: str,
        kind: str = "write",
        applied: bool = True,
    ) -> ToolActionStatus:
        self.begin_tool_action(action_id, request_id, digest=digest, kind=kind)
        return self.complete_tool_action(action_id, applied=applied)

    def acknowledge(self, request_id: str) -> RecoveryReport:
        request_id = _identifier(request_id, "request_id")
        with self._tx() as conn:
            row = self._load(conn, request_id)
            actions = self._actions(conn, request_id)
            if row["state"] == "completed" and row["stage"] == "acknowledged":
                return self._report(row, actions)
            if row["state"] == "cancelled":
                raise OutageConflict("cancelled work cannot be acknowledged")
            if any(action.state != "applied" for action in actions):
                raise OutageConflict(
                    "pending or uncertain tool actions must be reconciled before acknowledgement"
                )
            response_complete = (
                row["state"] == "awaiting_ack" and bool(row["response_digest"])
            )
            tool_complete = (
                row["stage"] == "after_tool_action" and bool(actions)
            )
            if not (response_complete or tool_complete):
                raise OutageConflict(
                    "work is not complete and must be reconciled before acknowledgement"
                )
            conn.execute(
                "UPDATE work SET state='completed', stage='acknowledged', reason=NULL, "
                "updated_at=? WHERE id=?",
                (_now(), request_id),
            )
            return self._report(
                self._load(conn, request_id), self._actions(conn, request_id)
            )

    def cancel(self, request_id: str, *, stream=None) -> RecoveryReport:
        request_id = _identifier(request_id, "request_id")
        with self._tx() as conn:
            row = self._load(conn, request_id)
            if row["state"] == "cancelled":
                return self._report(row, self._actions(conn, request_id))
            if row["state"] == "completed" and row["stage"] == "acknowledged":
                raise OutageConflict("acknowledged work cannot be cancelled")
        with self._streams_lock:
            self._cancelled.add(request_id)
            active = self._active_streams.get(request_id)
        targets = [target for target in (stream, active) if target is not None]
        seen = set()
        for target in targets:
            if id(target) in seen:
                continue
            seen.add(id(target))
            cancel = getattr(target, "cancel", None)
            if callable(cancel):
                cancel()
        try:
            with self._tx() as conn:
                row = self._load(conn, request_id)
                if row["state"] == "completed" and row["stage"] == "acknowledged":
                    raise OutageConflict("acknowledged work cannot be cancelled")
                conn.execute(
                    "UPDATE work SET state='cancelled', stage='cancelled', reason='cancelled', "
                    "updated_at=? WHERE id=?",
                    (_now(), request_id),
                )
                return self._report(
                    self._load(conn, request_id), self._actions(conn, request_id)
                )
        except BaseException:
            with self._streams_lock:
                self._cancelled.discard(request_id)
            raise
