"""Private provider observation and restart-stable native subprocess ownership."""

import json
import os
from pathlib import Path
import re
import select
import socket
import stat
import subprocess
import sys
import tempfile
import time
from threading import Lock

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_pause import OwnedProcess, RunSupervisor


OPERATION = re.compile(r"[0-9a-f]{32}")
STATUS_ENV = "OPENCODE_RUN_PROVIDER_STATUS_SOCKET"
OPERATION_ENV = "OPENCODE_OWNED_OPERATION"
MAX_REPLY = 16 * 1024 * 1024
MAX_OUTPUT = MAX_REPLY // 4
ORPHAN_RETENTION = 7 * 24 * 3600


def _private_socket(path):
    path = Path(path)
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise ValueError("owned socket path must be canonical and absolute")
    RunSupervisor._ensure_private_directory(path.parent)
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("owned socket is not private")


def _read(stream, limit):
    data = stream.readline(limit + 1)
    if not data.endswith(b"\n") or len(data) > limit:
        raise ValueError("missing or oversized owned operation packet")
    message = json.loads(data)
    if not isinstance(message, dict):
        raise ValueError("invalid owned operation packet")
    return message


def _send(connection, packet):
    connection.sendall((json.dumps(packet, separators=(",", ":")) + "\n").encode())


class ProviderStatus:
    """Query the separate provider authority. Absence of evidence is unknown."""

    def __init__(self, endpoint):
        self.endpoint = Path(endpoint)
        if not self.endpoint.is_absolute() or self.endpoint.parent.resolve() != self.endpoint.parent:
            raise ValueError("provider status socket must be absolute and canonical")
        RunSupervisor._ensure_private_directory(self.endpoint.parent)

    def _query(self, action, operation, timeout=0.5):
        try:
            _private_socket(self.endpoint)
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(timeout)
                connection.connect(str(self.endpoint))
                _send(connection, {"action": action, "operation": operation})
                with connection.makefile("rb") as stream:
                    return _read(stream, 2048)
        except (OSError, ValueError):
            return {}

    def settled(self, operation):
        reply = self._query("status", operation)
        return (set(reply) == {"operation", "state", "continuable"} and reply["operation"] == operation
                and reply["state"] == "settled" and reply["continuable"] is True)

    def authorized(self, operation):
        reply = self._query("authorize", operation, timeout=2)
        return (set(reply) == {"operation", "authorized"}
                and reply["operation"] == operation and reply["authorized"] is True)


class NativeKeeper:
    """Client of the same worker's long-lived, owner-only process supervisor."""

    def __init__(self, directory, operation):
        if not OPERATION.fullmatch(operation):
            raise ValueError("invalid native operation identity")
        self.path = Path(directory) / ("k-" + operation[:11])
        self.operation = operation
        self.connection = None
        self.stream = None
        self.spawned = None
        self.lock = Lock()

    def connect(self):
        if self.connection is not None:
            return
        deadline = time.monotonic() + 4
        while True:
            connection = socket.socket(socket.AF_UNIX)
            try:
                connection.settimeout(5)
                _private_socket(self.path)
                connection.connect(str(self.path))
                self.connection = connection
                self.stream = connection.makefile("rb")
                self.request("status")
                return
            except (ValueError, OSError):
                connection.close()
                self.close()
                if time.monotonic() >= deadline or (self.spawned and self.spawned.poll() is not None):
                    raise ValueError("native keeper unavailable") from None
                time.sleep(0.04)

    def start(self, command, cwd, env, expires):
        self.spawned = subprocess.Popen(
            [sys.executable, "-B", __file__, str(self.path), self.operation, str(expires)],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
        self.connect()
        return self.request("launch", command=command)

    def request(self, action, **fields):
        with self.lock:
            _send(self.connection, {"action": action, "operation": self.operation, **fields})
            reply = _read(self.stream, MAX_REPLY)
        if reply.get("operation") != self.operation or "error" in reply:
            raise ValueError("native keeper refused the operation")
        return reply

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def release(self):
        try:
            self.request("release")
        finally:
            self.close()
        if self.spawned is not None:
            self.spawned.wait(timeout=5)


def _serve(path, operation, expires):
    """Own the child and its anonymous output until the durable claim is settled."""
    if not OPERATION.fullmatch(operation):
        raise ValueError("invalid native operation identity")
    RunSupervisor._ensure_private_directory(path.parent)
    process = group = controller = stream = None
    returncode = ended = None
    released = False
    detached_at = time.monotonic()
    with socket.socket(socket.AF_UNIX) as listener, tempfile.TemporaryFile() as output, \
            tempfile.TemporaryDirectory(prefix="opencode-owned-config-") as config:
        worker_env = dict(os.environ)
        config_dir = worker_env.get("OPENCODE_CONFIG_DIR")
        if config_dir:
            (Path(config) / "opencode.json").write_bytes((Path(config_dir) / "opencode.json").read_bytes())
            worker_env["OPENCODE_CONFIG_DIR"] = config
        previous = os.umask(0o177)
        try:
            listener.bind(str(path))
        finally:
            os.umask(previous)
        try:
            listener.listen()
            while not released and path.exists():
                if group is not None and returncode is None and os.fstat(output.fileno()).st_size > MAX_OUTPUT:
                    group._signal("SIGKILL")
                if group is not None and returncode is None and group.drained():
                    returncode = process.wait()
                    ended = time.monotonic()
                if time.time() >= expires:
                    if returncode is None and group is not None:
                        group._signal("SIGKILL")
                    # Allow the supervisor to report the final/expired result.
                    if controller is None:
                        break
                if controller is None and time.monotonic() >= detached_at + ORPHAN_RETENTION:
                    break
                watched = [listener] if controller is None else [controller]
                ready, _, _ = select.select(watched, [], [], 0.15)
                if not ready:
                    continue
                if controller is None:
                    controller, _ = listener.accept()
                    controller.settimeout(5)
                    stream = controller.makefile("rb")
                    continue
                try:
                    request = _read(stream, 2 * 1024 * 1024)
                    action = request.get("action")
                    if request.get("operation") != operation:
                        raise ValueError("invalid operation")
                    response = {"operation": operation}
                    if action == "launch":
                        if process is not None or time.time() >= expires:
                            raise ValueError("native operation already launched or expired")
                        process, group = OwnedProcess.start_group(
                            request["command"], stdin=subprocess.DEVNULL, stdout=output,
                            stderr=subprocess.DEVNULL, env=worker_env,
                        )
                    elif action in ("result", "events"):
                        if returncode is None and (action == "result" or group is None
                                                   or not group.observed("stopped")):
                            raise ValueError("native output is still being written")
                        output.seek(0)
                        raw = output.read(MAX_OUTPUT)
                        if output.read(1):
                            raise ValueError("native result too large to recover")
                        response.update(stdout=raw.decode("utf-8"), code=returncode)
                    elif action == "terminate":
                        if returncode is None and group is not None:
                            group._signal("SIGKILL")
                    elif action == "release":
                        if process is not None and returncode is None:
                            raise ValueError("cannot release a running native process")
                        released = True
                    elif action != "status":
                        raise ValueError("invalid action")
                    if group is not None:
                        response.update(pid=group.pid, started=group.expected_start,
                                        ended=ended, code=returncode)
                    _send(controller, response)
                except (OSError, ValueError, KeyError):
                    stream.close()
                    controller.close()
                    controller = stream = None
                    detached_at = time.monotonic()
                    if group is not None and returncode is None:
                        group.stop()
        finally:
            if controller is not None:
                stream.close()
                controller.close()
            path.unlink(missing_ok=True)
            if process is not None and returncode is None:
                group._signal("SIGKILL")
                process.wait(timeout=5)


if __name__ == "__main__":
    _serve(Path(sys.argv[1]), sys.argv[2], float(sys.argv[3]))
