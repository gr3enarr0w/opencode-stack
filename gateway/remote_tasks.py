#!/usr/bin/env python3
"""Opt-in local simulated pilot for managed remote task lifecycle controls.

This module does not enable remote execution, dispatch, hosting or activation.
It provides a loopback-only simulated worker fixture and a client that stays on
127.0.0.1, using local disposable directories supplied by the caller. The Mac
remains the execution owner: the fixture copies files under an allowed local
root, applies caller-supplied text to an isolated copy, and gates returned edits
behind an explicit local review step. It never runs a shell, calls a provider,
reads credentials or contacts a non-loopback host.

Run the self-contained disposable lifecycle with::

    python3 -B gateway/remote_tasks.py pilot
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import stat
import sys
import tempfile
import threading
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

LOOPBACK_HOST = "127.0.0.1"
TASK_ID_PATTERN = re.compile(r"task_[0-9a-f]{12}\Z")
TOKEN_PREFIX = "worker-task-"
DEFAULT_TIMEOUT = 8.0
MAX_BODY_BYTES = 1024 * 1024


class RemoteTaskError(Exception):
    """Base error for the local simulated task lifecycle."""


class PilotCheckError(RemoteTaskError):
    """A simulated lifecycle invariant was not observed."""


class TaskRequestError(RemoteTaskError):
    """The worker rejected a request with an HTTP status."""

    def __init__(self, status, payload):
        if isinstance(payload, dict):
            message = payload.get("error") or payload.get("message") or str(payload)
        else:
            text = str(payload or "").strip()
            message = text[:300] if text else "request failed"
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.payload = payload


class TaskConflict(TaskRequestError):
    """The task state or idempotency key conflicts with the request."""


class WorkerUnreachable(RemoteTaskError):
    """The loopback simulated worker could not be reached."""


class TaskOutcomeUnknown(RemoteTaskError):
    """A start request lost its response after it may have been committed."""

    outcome = "outcome-unknown"

    def __init__(self, task_id, message="worker response lost; outcome unknown"):
        super().__init__(message)
        self.task_id = task_id


def _require(condition, message):
    if not condition:
        raise PilotCheckError(message)


def _expect_error(callback, error_type):
    try:
        callback()
    except error_type as error:
        return error
    except RemoteTaskError as error:
        raise PilotCheckError(
            f"expected {error_type.__name__}, observed {type(error).__name__}: {error}"
        ) from error
    raise PilotCheckError(f"expected {error_type.__name__}, request succeeded")


def safe_child(base, relative):
    """Resolve a relative file path confined to *base*; reject escapes."""
    if not isinstance(relative, str) or not relative or "\x00" in relative:
        raise ValueError("invalid relative path")
    relative_path = Path(relative)
    if relative_path.is_absolute():
        raise ValueError("absolute paths are not allowed")
    base_path = Path(base).resolve()
    candidate = (base_path / relative_path).resolve()
    try:
        candidate.relative_to(base_path)
    except ValueError as error:
        raise ValueError("path escapes allowed root") from error
    if candidate == base_path:
        raise ValueError("path must identify a file")
    return candidate


def _ensure_private_dir(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"refusing symlinked state directory: {path}")
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"state path is not a directory: {path}")
        return path
    parent = path.parent
    if parent != path and not parent.exists():
        _ensure_private_dir(parent)
    os.mkdir(path, 0o700)
    return path


def _write_private_json(path, value):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"refusing symlinked state file: {path}")
    if path.exists():
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"refusing non-independent state file: {path}")
    data = (json.dumps(value, sort_keys=True) + "\n").encode("utf-8")
    scratch = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = None
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(scratch, path)
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(scratch)
        except OSError:
            pass
        raise


class SimulatedWorkerStore:
    """Durable local fixture state for the loopback simulated worker."""

    def __init__(self, root, allowed_source_root):
        self.root = _ensure_private_dir(root)
        self.allowed_source_root = Path(allowed_source_root).resolve()
        self.state_path = self.root / "state.json"
        self.lock = threading.RLock()
        self.tasks = {}
        if self.state_path.exists():
            if self.state_path.is_symlink():
                raise ValueError("refusing symlinked worker state")
            data = json.loads(self.state_path.read_text())
            if not isinstance(data, dict):
                raise ValueError("worker state must be a JSON object")
            self.tasks = data

    def persist(self):
        with self.lock:
            _write_private_json(self.state_path, self.tasks)

    def validate_source(self, source):
        if not isinstance(source, str) or not source or "\x00" in source:
            raise ValueError("invalid source path")
        path = Path(source).resolve()
        try:
            path.relative_to(self.allowed_source_root)
        except ValueError as error:
            raise ValueError("source outside allowed fixture root") from error
        if path == self.allowed_source_root or not path.is_dir():
            raise ValueError("source must be an existing fixture directory")
        return path

    def summary(self, task):
        return {
            "id": task["id"],
            "status": task["status"],
            "attempts": task["attempts"],
            "error": task.get("error"),
            "result_available": bool(task.get("result")),
        }


class WorkerServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class WorkerHandler(BaseHTTPRequestHandler):
    """Loopback-only simulated worker; no shell and no external state."""

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (OSError, HTTPException):
            pass

    def finish(self):
        try:
            super().finish()
        except (OSError, HTTPException):
            pass

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("request body is too large")
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw) if raw else {}

    def authenticate(self, task_id):
        task = self.server.store.tasks.get(task_id)
        if task is None:
            self.send_error(404)
            return None
        authorization = self.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            self.send_error(401)
            return None
        token_hash = hashlib.sha256(authorization[7:].encode()).hexdigest()
        if not secrets.compare_digest(token_hash, task["token_hash"]):
            self.send_error(403)
            return None
        return task

    def do_GET(self):
        parsed = urlsplit(self.path)
        parts = parsed.path.strip("/").split("/")
        with self.server.store.lock:
            if len(parts) == 2 and parts[0] == "tasks":
                task = self.authenticate(parts[1])
                if task is not None:
                    self.send_json(200, self.server.store.summary(task))
                return
            if len(parts) == 3 and parts[0] == "tasks" and parts[2] in ("diff", "artifact"):
                task = self.authenticate(parts[1])
                if task is None:
                    return
                if parts[2] == "diff":
                    if task["status"] != "completed" or not task.get("result"):
                        self.send_error(404)
                        return
                    self.send_json(200, task["result"])
                    return
                if task["status"] != "completed" or not task.get("result"):
                    self.send_error(404)
                    return
                paths = parse_qs(parsed.query).get("path", [])
                if len(paths) != 1:
                    self.send_error(400)
                    return
                try:
                    target = safe_child(
                        self.server.store.root / task["checkout"], paths[0]
                    )
                except ValueError:
                    self.send_error(400)
                    return
                if not target.is_file():
                    self.send_error(404)
                    return
                try:
                    content = target.read_text()
                except (OSError, UnicodeDecodeError):
                    self.send_error(400)
                    return
                self.send_json(200, {"path": paths[0], "content": content})
                return
        self.send_error(404)

    def create_task(self):
        try:
            body = self.read_body()
            if not isinstance(body, dict):
                raise ValueError("request body must be a JSON object")
            with self.server.store.lock:
                store = self.server.store
                source = store.validate_source(body.get("source"))
                edit_path = body.get("edit_path")
                content = body.get("content")
                if not isinstance(content, str):
                    raise ValueError("content must be text")
                target = safe_child(source, edit_path)
                if not target.is_file():
                    raise ValueError("edit_path must name an existing source file")
                base_content = target.read_text()
                task_id = "task_" + secrets.token_hex(6)
                token = TOKEN_PREFIX + secrets.token_hex(12)
                checkout = store.root / "checkouts" / task_id
                shutil.copytree(source, checkout, symlinks=True)
                task = {
                    "id": task_id,
                    "token_hash": hashlib.sha256(token.encode()).hexdigest(),
                    "source": str(source),
                    "edit_path": edit_path,
                    "content": content,
                    "base_content": base_content,
                    "status": "queued",
                    "attempts": 0,
                    "idempotency_key": None,
                    "result": None,
                    "error": None,
                    "checkout": f"checkouts/{task_id}",
                    "fixture_failure": bool(body.get("fixture_failure", False)),
                }
                store.tasks[task_id] = task
                store.persist()
            self.send_json(201, {"id": task_id, "token": token, "status": "queued"})
        except (ValueError, OSError, shutil.Error) as error:
            self.send_error(400, str(error))

    def start_task(self, task_id):
        with self.server.store.lock:
            task = self.authenticate(task_id)
            if task is None:
                return
            key = (self.headers.get("Idempotency-Key") or "").strip()
            if not key:
                self.send_error(400, "Idempotency-Key required")
                return
            if len(key) > 256:
                self.send_error(400, "Idempotency-Key too long")
                return
            if task.get("idempotency_key"):
                if task["idempotency_key"] == key:
                    payload = self.server.store.summary(task)
                    payload["replayed"] = True
                    self.send_json(200, payload)
                    return
                self.send_error(409, "Task already started with another idempotency key")
                return
            if task["status"] != "queued":
                self.send_error(409, "Task is not queued")
                return
            store = self.server.store
            task["idempotency_key"] = key
            task["status"] = "running"
            task["attempts"] = 1
            store.persist()
            if task["fixture_failure"]:
                task["status"] = "failed"
                task["error"] = "simulated worker failure before edit"
                store.persist()
                self.send_json(200, store.summary(task))
                return
            try:
                checkout = store.root / task["checkout"]
                target = safe_child(checkout, task["edit_path"])
                if not target.is_file():
                    raise ValueError("checkout edit path missing")
                old = target.read_text()
                diff = "".join(difflib.unified_diff(
                    old.splitlines(keepends=True),
                    task["content"].splitlines(keepends=True),
                    fromfile="a/" + task["edit_path"],
                    tofile="b/" + task["edit_path"],
                ))
                target.write_text(task["content"])
                task["result"] = {"diff": diff, "changed": [task["edit_path"]]}
                task["status"] = "completed"
                store.persist()
            except (OSError, ValueError) as error:
                task["status"] = "failed"
                task["error"] = str(error)
                store.persist()
                self.send_json(200, store.summary(task))
                return
            if self.server.control.get("drop_after_next_commit"):
                # Simulate a lost response after durable worker commit.
                self.server.control["drop_after_next_commit"] = False
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    self.connection.close()
                except OSError:
                    pass
                return
            payload = store.summary(task)
            payload["replayed"] = False
            self.send_json(200, payload)

    def cancel_task(self, task_id):
        with self.server.store.lock:
            task = self.authenticate(task_id)
            if task is None:
                return
            if task["status"] in ("completed", "failed", "torn_down"):
                self.send_error(409, "Task cannot be cancelled")
                return
            if task["status"] != "cancelled":
                task["status"] = "cancelled"
                self.server.store.persist()
            self.send_json(200, self.server.store.summary(task))

    def delete_task(self, task_id):
        with self.server.store.lock:
            task = self.authenticate(task_id)
            if task is None:
                return
            if task["status"] == "running":
                self.send_error(409, "Running task cannot be torn down")
                return
            if task["status"] != "torn_down":
                try:
                    checkout = safe_child(
                        self.server.store.root, task["checkout"]
                    )
                except ValueError:
                    self.send_error(500, "invalid checkout path")
                    return
                if checkout.exists():
                    shutil.rmtree(checkout)
                task["status"] = "torn_down"
                task["result"] = None
                self.server.store.persist()
            self.send_json(200, self.server.store.summary(task))

    def do_POST(self):
        parsed = urlsplit(self.path)
        parts = parsed.path.strip("/").split("/")
        if parts == ["tasks"]:
            self.create_task()
            return
        if len(parts) == 3 and parts[0] == "tasks":
            if parts[2] == "start":
                self.start_task(parts[1])
                return
            if parts[2] == "cancel":
                self.cancel_task(parts[1])
                return
        self.send_error(404)

    def do_DELETE(self):
        parts = urlsplit(self.path).path.strip("/").split("/")
        if len(parts) == 2 and parts[0] == "tasks":
            self.delete_task(parts[1])
            return
        self.send_error(404)


def native_server_command(binary, url):
    """Return the native TUI command that attaches to an existing server."""
    return [str(binary), "--server", url]


def start_worker(store, port=0):
    server = WorkerServer((LOOPBACK_HOST, port), WorkerHandler)
    server.store = store
    server.control = {}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def stop_worker(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def request_json(port, method, path, body=None, token=None, headers=None, timeout=8):
    """Send a fixture request to a loopback worker, returning (status, payload)."""
    request_headers = {"Content-Type": "application/json"}
    if token is not None:
        request_headers["Authorization"] = "Bearer " + token
    if headers:
        request_headers.update(headers)
    data = None if body is None else json.dumps(body).encode()
    request = Request(
        f"http://{LOOPBACK_HOST}:{port}{path}", data, method=method, headers=request_headers
    )
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except HTTPError as error:
        raw = error.read()
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = raw.decode(errors="replace")
        return error.code, payload


class SimulatedWorkerClient:
    """Client confined to a loopback simulated worker with explicit outcomes."""

    def __init__(self, port, *, timeout=DEFAULT_TIMEOUT):
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("port must be an integer between 1 and 65535")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("timeout must be positive")
        self.port = port
        self.timeout = float(timeout)
        self.base_url = f"http://{LOOPBACK_HOST}:{port}"

    @staticmethod
    def _task_id(task_id):
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            raise ValueError("invalid task identifier")
        return task_id

    @classmethod
    def _task_path(cls, task_id, suffix=""):
        return f"/tasks/{cls._task_id(task_id)}{suffix}"

    def _request(self, method, path, *, body=None, token=None, headers=None):
        request_headers = {"Content-Type": "application/json"}
        if token is not None:
            request_headers["Authorization"] = "Bearer " + token
        if headers:
            request_headers.update(headers)
        data = None if body is None else json.dumps(body).encode()
        request = Request(
            self.base_url + path, data, method=method, headers=request_headers
        )
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else {}
        except HTTPError as error:
            raw = error.read()
            try:
                payload = json.loads(raw) if raw else {}
            except ValueError:
                payload = raw.decode(errors="replace")
            if error.code == 409:
                raise TaskConflict(error.code, payload) from error
            raise TaskRequestError(error.code, payload) from error
        except (OSError, HTTPException) as error:
            raise WorkerUnreachable(
                f"simulated worker at {self.base_url} is unreachable: {error}"
            ) from error

    def create_task(self, source, edit_path, content, *, fixture_failure=False):
        status, payload = self._request(
            "POST", "/tasks",
            body={
                "source": source,
                "edit_path": edit_path,
                "content": content,
                "fixture_failure": bool(fixture_failure),
            },
        )
        if status != 201:
            raise TaskRequestError(status, payload)
        return payload

    def status(self, task_id, token):
        status, payload = self._request(
            "GET", self._task_path(task_id), token=token
        )
        if status != 200:
            raise TaskRequestError(status, payload)
        return payload

    def observe_status(self, task_id, token):
        """Return a status record, preserving unknown outcomes when unreachable."""
        try:
            summary = self.status(task_id, token)
        except WorkerUnreachable as error:
            return {
                "id": task_id,
                "status": "outcome-unknown",
                "outcome": "outcome-unknown",
                "reachable": False,
                "retry_allowed": False,
                "error": str(error),
            }
        record = dict(summary)
        record.update({
            "outcome": summary["status"],
            "reachable": True,
            "retry_allowed": summary["status"] == "failed",
        })
        return record

    def start(self, task_id, token, idempotency_key):
        if (not isinstance(idempotency_key, str) or not idempotency_key.strip()
                or "\r" in idempotency_key or "\n" in idempotency_key
                or len(idempotency_key) > 256):
            raise ValueError("invalid idempotency key")
        path = self._task_path(task_id, "/start")
        try:
            status, payload = self._request(
                "POST", path, body={}, token=token,
                headers={"Idempotency-Key": idempotency_key},
            )
        except WorkerUnreachable as error:
            raise TaskOutcomeUnknown(
                task_id, f"start response lost; outcome unknown: {error}"
            ) from error
        if status != 200:
            raise TaskRequestError(status, payload)
        return payload

    def cancel(self, task_id, token):
        status, payload = self._request(
            "POST", self._task_path(task_id, "/cancel"), body={}, token=token
        )
        if status != 200:
            raise TaskRequestError(status, payload)
        return payload

    def diff(self, task_id, token):
        status, payload = self._request(
            "GET", self._task_path(task_id, "/diff"), token=token
        )
        if status != 200:
            raise TaskRequestError(status, payload)
        return payload

    def artifact(self, task_id, token, path):
        if not isinstance(path, str):
            raise ValueError("artifact path must be text")
        status, payload = self._request(
            "GET",
            self._task_path(task_id, "/artifact?path=" + quote(path, safe="")),
            token=token,
        )
        if status != 200:
            raise TaskRequestError(status, payload)
        return payload

    def teardown(self, task_id, token):
        status, payload = self._request(
            "DELETE", self._task_path(task_id), token=token
        )
        if status != 200:
            raise TaskRequestError(status, payload)
        return payload


def stage_reviewed_file(review_root, relative_path, content):
    """Stage one returned edit outside the source checkout for user review."""
    if not isinstance(content, str):
        raise ValueError("review content must be text")
    root = Path(review_root)
    if root.is_symlink():
        raise ValueError("refusing symlinked review directory")
    _ensure_private_dir(root)
    target = safe_child(root, relative_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    return target


def apply_reviewed_copy(source_root, reviewed_copy, staged_root, paths):
    """Create a new reviewed copy and apply only explicitly approved paths."""
    source = Path(source_root).resolve()
    reviewed = Path(reviewed_copy).resolve()
    staged = Path(staged_root).resolve()
    if not source.is_dir():
        raise ValueError("source checkout must be an existing directory")
    if reviewed.exists():
        raise ValueError("reviewed copy destination must be new")
    if reviewed.is_relative_to(source):
        raise ValueError("reviewed copy must be outside the source checkout")
    if not isinstance(paths, (list, tuple)) or not paths:
        raise ValueError("at least one reviewed path is required")
    staged_files = []
    for relative_path in paths:
        staged_file = safe_child(staged, relative_path)
        if not staged_file.is_file():
            raise ValueError(f"staged review file missing: {relative_path}")
        safe_child(source, relative_path)
        staged_files.append((relative_path, staged_file))
    shutil.copytree(source, reviewed, symlinks=True)
    for relative_path, staged_file in staged_files:
        target = safe_child(reviewed, relative_path)
        if target.exists() and target.is_dir():
            raise ValueError(f"review target is a directory: {relative_path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(staged_file.read_text())
    return reviewed


def _run_pilot(base):
    raw_base = Path(base)
    if raw_base.is_symlink():
        raise ValueError("fixture root must not be a symlink")
    base = raw_base.resolve()
    if base.exists():
        if any(base.iterdir()):
            raise ValueError("fixture root must be empty")
    else:
        base.mkdir(parents=True)
    projects = base / "projects"
    projects.mkdir()
    source = projects / "source-repo"
    source.mkdir()
    source_app = source / "app.py"
    source_app.write_text("value = 1\n")
    (source / "notes.txt").write_text("untouched\n")
    outside = base / "outside-repo"
    outside.mkdir()
    (outside / "app.py").write_text("outside\n")
    worker_root = base / "worker"
    worker_root.mkdir()
    store = SimulatedWorkerStore(worker_root, projects)
    server = None
    thread = None
    second = None
    second_thread = None
    try:
        server, thread = start_worker(store)
        port = server.server_port
        client = SimulatedWorkerClient(port, timeout=3)
        created = client.create_task(str(source), "app.py", "value = 2\n")
        _require(created["status"] == "queued", "new task was not queued")
        task_id, token = created["id"], created["token"]
        checkout = worker_root / "checkouts" / task_id
        _require(
            checkout.is_dir() and (checkout / "app.py").read_text() == "value = 1\n",
            "isolated checkout was not provisioned as a copy",
        )
        _require(source_app.read_text() == "value = 1\n", "source changed during provisioning")
        state_text = (worker_root / "state.json").read_text()
        _require(token not in state_text, "plaintext task token persisted")
        _require(
            hashlib.sha256(token.encode()).hexdigest() in state_text,
            "task token hash missing from fixture state",
        )
        _require(stat.S_IMODE((worker_root / "state.json").stat().st_mode) == 0o600,
                 "fixture state is not private")

        _require(
            _expect_error(lambda: client.status(task_id, None), TaskRequestError).status
            in (401, 403),
            "missing task credential was not rejected",
        )
        _require(
            _expect_error(
                lambda: client.status(task_id, "wrong-" + token), TaskRequestError
            ).status in (401, 403),
            "wrong task credential was not rejected",
        )
        summary = client.status(task_id, token)
        _require(
            summary["status"] == "queued" and summary["attempts"] == 0,
            "queued summary was not visible",
        )
        for bad_source, bad_path in ((str(outside), "app.py"), (str(source), "../escape.txt")):
            error = _expect_error(
                lambda s=bad_source, p=bad_path: client.create_task(s, p, "x\n"),
                TaskRequestError,
            )
            _require(error.status == 400, "unsafe create request was not rejected")
        _require(not (base / "escape.txt").exists(), "path escape created a file")

        server.control["drop_after_next_commit"] = True
        disconnect = _expect_error(
            lambda: client.start(task_id, token, "retry-key-1"), TaskOutcomeUnknown
        )
        _require(disconnect.outcome == "outcome-unknown", "disconnect outcome was not unknown")
        _require((checkout / "app.py").read_text() == "value = 2\n",
                 "durable worker edit was not committed")
        _require(source_app.read_text() == "value = 1\n", "source changed by worker edit")

        stop_worker(server, thread)
        server = thread = None
        unreachable = client.observe_status(task_id, token)
        _require(unreachable["status"] == "outcome-unknown",
                 "unreachable worker was not reported as unknown")
        _require(unreachable["reachable"] is False and unreachable["retry_allowed"] is False,
                 "unreachable task did not keep retry safety visible")

        store = SimulatedWorkerStore(worker_root, projects)
        second, second_thread = start_worker(store, port=port)
        recovered = client.status(task_id, token)
        _require(
            recovered["status"] == "completed" and recovered["attempts"] == 1,
            "restart did not recover durable completion",
        )
        replay = client.start(task_id, token, "retry-key-1")
        _require(
            replay.get("replayed") is True and replay["attempts"] == 1,
            "same-key retry did not replay the stored result",
        )
        _require((checkout / "app.py").read_text() == "value = 2\n",
                 "same-key retry duplicated the edit")
        _require(
            _expect_error(
                lambda: client.start(task_id, token, "retry-key-2"), TaskRequestError
            ).status == 409,
            "different idempotency key was not refused",
        )

        diff = client.diff(task_id, token)
        _require(
            "-value = 1" in diff["diff"] and "+value = 2" in diff["diff"]
            and diff["changed"] == ["app.py"],
            "unified diff did not describe the committed edit",
        )
        artifact = client.artifact(task_id, token, "app.py")
        _require(artifact["content"] == "value = 2\n", "artifact content mismatch")
        for bad_path in ("../escape.txt", "/etc/hosts", "sub/../../escape.txt"):
            error = _expect_error(
                lambda p=bad_path: client.artifact(task_id, token, p),
                TaskRequestError,
            )
            _require(error.status == 400, f"unsafe artifact path accepted: {bad_path}")

        staged = stage_reviewed_file(base / "review", "app.py", artifact["content"])
        _require(source_app.read_text() == "value = 1\n", "review staging changed source")
        reviewed = apply_reviewed_copy(
            source, base / "reviewed-repo", base / "review", ["app.py"]
        )
        _require(staged.read_text() == "value = 2\n", "staged review content mismatch")
        _require((reviewed / "app.py").read_text() == "value = 2\n",
                 "approved review copy was not updated")
        _require(source_app.read_text() == "value = 1\n", "source changed after review")

        created2 = client.create_task(str(source), "app.py", "value = 3\n")
        task2, token2 = created2["id"], created2["token"]
        cancelled = client.cancel(task2, token2)
        _require(cancelled["status"] == "cancelled", "queued task was not cancelled")
        _require(
            _expect_error(
                lambda: client.start(task2, token2, "cancelled-key"), TaskRequestError
            ).status == 409,
            "cancelled task could be started",
        )
        _require(
            _expect_error(lambda: client.status(task2, token), TaskRequestError).status
            in (401, 403),
            "task token crossed task scope",
        )

        failed_created = client.create_task(
            str(source), "app.py", "value = 9\n", fixture_failure=True
        )
        task3, token3 = failed_created["id"], failed_created["token"]
        failed = client.start(task3, token3, "failure-key")
        _require(
            failed["status"] == "failed" and failed["attempts"] == 1
            and "simulated worker failure" in (failed.get("error") or ""),
            "failed worker run was not visible",
        )
        _require(
            (worker_root / "checkouts" / task3 / "app.py").read_text() == "value = 1\n",
            "failed worker edit mutated its checkout",
        )
        failed_replay = client.start(task3, token3, "failure-key")
        _require(
            failed_replay["status"] == "failed" and failed_replay["attempts"] == 1
            and failed_replay.get("replayed") is True,
            "failed same-key retry duplicated work",
        )

        torn = client.teardown(task_id, token)
        _require(torn["status"] == "torn_down", "task was not torn down")
        _require(not checkout.exists(), "torn-down checkout still exists")
        _require(
            _expect_error(lambda: client.diff(task_id, token), TaskRequestError).status == 404,
            "diff remained available after teardown",
        )
        torn_again = client.teardown(task_id, token)
        _require(torn_again["status"] == "torn_down", "repeat teardown was not safe")
        for cleanup_task, cleanup_token in ((task2, token2), (task3, token3)):
            cleanup = client.teardown(cleanup_task, cleanup_token)
            _require(cleanup["status"] == "torn_down", "cleanup teardown failed")
        _require(source_app.read_text() == "value = 1\n", "source changed after teardown")
        _require((source / "notes.txt").read_text() == "untouched\n",
                 "source notes changed after teardown")
        _require(not list((worker_root / "checkouts").iterdir()),
                 "teardown left checkouts behind")
        report = {
            "mode": "simulated-loopback-only",
            "execution_owner": "local-mac",
            "transport": f"http://{LOOPBACK_HOST}:{port}",
            "remote_execution_enabled": False,
            "shell_used": False,
            "tasks": {
                "completed": {
                    "status": recovered["status"],
                    "attempts": recovered["attempts"],
                    "disconnect_outcome": disconnect.outcome,
                    "idempotent_replay": replay.get("replayed") is True,
                    "diff_changed": diff["changed"],
                    "artifact_path": artifact["path"],
                    "teardown": torn["status"],
                },
                "cancelled": {"status": cancelled["status"], "start_conflict": 409},
                "failed": {
                    "status": failed["status"],
                    "attempts": failed["attempts"],
                    "idempotent_replay": failed_replay.get("replayed") is True,
                },
            },
            "unreachable_status": {
                "status": unreachable["status"],
                "reachable": unreachable["reachable"],
                "retry_allowed": unreachable["retry_allowed"],
            },
            "review": {
                "source_unchanged": source_app.read_text() == "value = 1\n",
                "staged_outside_source": staged.is_relative_to(base / "review"),
                "reviewed_copy": str(reviewed.relative_to(base)),
            },
            "credentials": {
                "task_scoped": True,
                "plaintext_persisted": False,
            },
            "teardown": {
                "repeated_safe": torn_again["status"] == "torn_down",
                "checkout_removed": not checkout.exists(),
                "source_notes_unchanged": (source / "notes.txt").read_text() == "untouched\n",
            },
        }
        _require(token not in json.dumps(report), "task token appeared in report")
        return report
    finally:
        if second is not None:
            stop_worker(second, second_thread)
        if server is not None:
            stop_worker(server, thread)


def run_simulated_pilot(base_dir=None):
    """Run the complete disposable simulated lifecycle over loopback only."""
    if base_dir is not None:
        return _run_pilot(base_dir)
    with tempfile.TemporaryDirectory(prefix="remote-tasks-pilot-") as tmp:
        return _run_pilot(Path(tmp))


def simulated_worker_lifecycle(base_dir=None):
    """Backward-compatible scenario name used by the integration check."""
    return run_simulated_pilot(base_dir)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("pilot",),
        help="run the explicit local simulated lifecycle in a disposable directory",
    )
    parser.add_argument(
        "--fixture-root", type=Path, default=None,
        help="optional empty disposable local directory to retain fixture files",
    )
    args = parser.parse_args(argv)
    report = run_simulated_pilot(args.fixture_root)
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
