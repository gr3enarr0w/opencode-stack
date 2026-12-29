#!/usr/bin/env python3
"""Verify GSD Core beside a normal Orchestrator company-only TUI session.

Runs an explicitly supplied OpenCode binary in disposable HOME/XDG and project
directories. A loopback company provider serves a generated client profile with
no Forge provider, connector or MCP server. The TUI must show the generated Auto
model, run with Orchestrator (selecting it if the installed TUI ignores
default_agent), exchange one synthetic prompt, and leave the isolated GSD Core
lifecycle and project artifacts unchanged. Desktop launch remains a documented
manual check; this fixture never starts an app or contacts a hosted service.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

import gsd_install
from fixture_proxy import serve_proxy
from mini_screen import COLUMNS, ROWS, MiniScreen
from provider_profiles import generate
from test_gsd_install import integrity_for, make_tar

CURSOR_QUERY = b"\x1b[6n"
MANAGED_PATHS = (
    ".opencode/gsd-core",
    ".opencode/.gsd-core.gsd-core.json",
    ".opencode/.gsd-core.gsd-core.previous",
)
ARTIFACTS = {
    ".planning/PROJECT.md": "# Project\n",
    ".planning/ROADMAP.md": "# Roadmap\n",
    ".planning/phases/01/PLAN.md": "# Phase one\n",
    "docs/design.md": "# Design\n",
    "src/app.py": "print('keep')\n",
    "skills/third-party/SKILL.md": "# Third party\n",
    ".opencode/settings.json": '{"keep":true}\n',
    ".opencode/notes/preserved.txt": "keep\n",
}


class SetupError(Exception):
    pass


def user_text(content):
    if isinstance(content, list):
        return "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return content if isinstance(content, str) else ""


class CompanyProvider(BaseHTTPRequestHandler):
    """Single-model loopback company upstream with no Forge routes."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.server.records.append({"path": self.path, "rejected": "path"})
            return self.send_error(404)
        if self.headers.get("Authorization") != "Bearer " + self.server.upstream_key:
            self.server.records.append({"path": self.path, "rejected": "credential"})
            return self.send_error(403)
        size = int(self.headers.get("Content-Length", "0"))
        data = json.loads(self.rfile.read(size))
        if data.get("model") != self.server.expected_model:
            self.server.records.append({
                "path": self.path,
                "rejected": "model",
                "model": data.get("model"),
            })
            return self.send_error(403)
        users = [
            user_text(message.get("content"))
            for message in data.get("messages", [])
            if message.get("role") == "user"
        ]
        prompt_match = any(text.strip() == self.server.prompt for text in users)
        self.server.records.append({
            "path": self.path,
            "model": data.get("model"),
            "stream": bool(data.get("stream")),
            "tools": sorted(
                str(item.get("function", {}).get("name"))
                for item in data.get("tools", [])
                if isinstance(item, dict)
            ),
            "prompt": prompt_match,
        })
        answer = self.server.reply if prompt_match else "Company fixture title"
        completion_id = "chatcmpl-company-" + secrets.token_hex(4)
        if data.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for delta, finish in (
                ({"role": "assistant", "content": answer}, None),
                ({}, "stop"),
            ):
                chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "model": data.get("model"),
                    "created": 1,
                    "choices": [{
                        "index": 0,
                        "delta": delta,
                        "finish_reason": finish,
                    }],
                }
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.flush()
                if finish is None:
                    time.sleep(0.05)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        body = json.dumps({
            "id": completion_id,
            "object": "chat.completion",
            "created": 1,
            "model": data.get("model"),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": answer},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TuiSession:
    def __init__(self, binary, project, env):
        self.raw = bytearray()
        self.screen = MiniScreen()
        self.cursor_scan = 0
        self.screen_offset = 0
        self.master, slave = pty.openpty()
        fcntl.ioctl(
            slave,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", ROWS, COLUMNS, 0, 0),
        )
        try:
            self.proc = subprocess.Popen(
                [str(binary), "--standalone"],
                cwd=project,
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
        finally:
            os.close(slave)

    def pump(self, timeout):
        if not select.select([self.master], [], [], max(0, timeout))[0]:
            return False
        try:
            chunk = os.read(self.master, 65536)
        except OSError as exc:
            if exc.errno in (errno.EIO, errno.EBADF):
                return False
            raise
        if not chunk:
            return False
        self.raw.extend(chunk)
        while True:
            at = self.raw.find(CURSOR_QUERY, self.cursor_scan)
            if at < 0:
                self.cursor_scan = max(
                    self.cursor_scan, len(self.raw) - (len(CURSOR_QUERY) - 1)
                )
                break
            end = at + len(CURSOR_QUERY)
            if self.screen_offset < end:
                self.screen.feed(bytes(self.raw[self.screen_offset:end]))
                self.screen_offset = end
            row = min(ROWS, self.screen.row + 1)
            column = min(COLUMNS, self.screen.column + 1)
            try:
                os.write(self.master, f"\x1b[{row};{column}R".encode())
            except OSError:
                pass
            self.cursor_scan = end
        if self.screen_offset < len(self.raw):
            self.screen.feed(bytes(self.raw[self.screen_offset:]))
            self.screen_offset = len(self.raw)
        return True

    def wait_for(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            self.pump(min(0.2, max(0.0, remaining)))
            if self.screen.ready and predicate(self.screen):
                return True, time.time() * 1000
            if self.proc.poll() is not None:
                try:
                    if not select.select([self.master], [], [], 0)[0]:
                        break
                except (OSError, ValueError):
                    break
        if self.screen.ready and predicate(self.screen):
            return True, time.time() * 1000
        return False, None

    def sleep(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.pump(min(0.15, max(0.0, deadline - time.monotonic())))

    def send(self, payload):
        if isinstance(payload, str):
            payload = payload.encode()
        while payload:
            written = os.write(self.master, payload)
            if not written:
                raise OSError("PTY did not accept input")
            payload = payload[written:]

    def submit(self, text):
        self.send(text)
        visible, _ = self.wait_for(lambda screen: screen.contains(text), 10)
        if not visible:
            raise AssertionError(
                "Typed prompt did not appear in the isolated TUI: "
                + safe_screen(self)
            )
        self.sleep(0.15)
        self.send(b"\r")
        self.sleep(0.1)

    def screen_text(self):
        return "\n".join("".join(line).rstrip() for line in self.screen.lines)

    def terminate(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    self.proc.kill()
                self.proc.wait()
        try:
            os.close(self.master)
        except OSError:
            pass


def safe_screen(session):
    text = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-[redacted]", session.screen_text())
    return text[-2000:]


def select_orchestrator(session):
    """Use the configured primary agent, cycling only if the TUI ignores it."""
    def visible():
        return bool(re.search(r"orchestrator", session.screen_text(), re.I))

    already = visible()
    attempts = []
    selected = already
    if not selected:
        for step in range(1, 7):
            before = session.screen_text()
            session.send(b"\x1b[Z")
            session.wait_for(
                lambda screen: session.screen_text() != before or visible(),
                2.0,
            )
            session.sleep(0.4)
            after = session.screen_text()
            selected = bool(re.search(r"orchestrator", after, re.I))
            attempts.append({
                "step": step,
                "screen_changed": after != before,
                "orchestrator_visible": selected,
            })
            if selected:
                break
    return {
        "already_visible": already,
        "attempts": attempts,
        "orchestrator_visible": selected,
    }


def snapshot(root, excluded=()):
    entries = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if any(
            relative == item or relative.startswith(item + "/")
            for item in excluded
        ):
            continue
        mode = stat.S_IMODE(path.lstat().st_mode)
        if path.is_dir():
            entries[relative] = ("dir", mode)
        elif path.is_file():
            entries[relative] = ("file", mode, path.read_bytes())
        else:
            entries[relative] = ("other", mode)
    return entries


def fixture_databases(root):
    # OpenCode can create separate stores for release channels. Do not look
    # outside the disposable tree or inspect unrelated application databases.
    return sorted(
        path for path in root.rglob("opencode*.db")
        if path.name == "opencode.db"
        or path.name.startswith(("opencode-", "opencode_", "opencode."))
    )


def safe_fixture_database(root, database):
    try:
        if not database.parent.resolve().is_relative_to(root):
            return False
        for path in (database, Path(str(database) + "-wal"), Path(str(database) + "-shm")):
            try:
                if not stat.S_ISREG(path.lstat().st_mode):
                    return False
            except FileNotFoundError:
                if path == database:
                    return False
    except (OSError, RuntimeError):
        return False
    return True


def session_store_diagnostics(root, databases):
    """Return bounded schema and metadata-shape diagnostics, never row values."""
    summary = []
    structural = {
        "role", "roletype", "rolename", "messagerole", "messagetype", "type",
        "kind", "sender", "author", "speaker", "agent", "agentid", "mode",
        "provider", "providerid", "model", "modelid", "session", "sessionid",
        "parent", "parentid", "time", "timecreated", "timeupdated", "createdat",
        "updatedat", "timestamp", "metadata", "data", "info", "content",
        "message", "messageid", "value", "state", "id", "name", "slug",
        "payload", "selection", "seq",
    }
    role_keys = {"role", "roletype", "rolename", "messagerole", "messagetype",
                 "type", "kind", "sender", "author", "speaker"}
    role_labels = {"user", "assistant", "system", "tool", "prompt", "message", "response"}

    def role_label(value):
        normalized = value.strip().lower() if isinstance(value, str) else None
        return normalized if normalized in role_labels else "other"

    for database in databases:
        entry = {"path": database.relative_to(root).as_posix()}
        try:
            confined = database.parent.resolve().is_relative_to(root)
        except (OSError, RuntimeError):
            confined = False
        if not confined:
            summary.append({**entry, "state": "unsafe"})
            continue
        for label, path in (
            ("database", database),
            ("wal", Path(str(database) + "-wal")),
            ("shm", Path(str(database) + "-shm")),
        ):
            try:
                info = path.lstat()
            except FileNotFoundError:
                entry[label] = None
                continue
            except OSError as exc:
                entry[label] = {"error": type(exc).__name__}
                continue
            entry[label] = {
                "size": info.st_size,
                "symlink": stat.S_ISLNK(info.st_mode),
                "mode": oct(stat.S_IMODE(info.st_mode)),
            }
        try:
            if not safe_fixture_database(root, database):
                entry["state"] = "unsafe"
                summary.append(entry)
                continue
            connection = sqlite3.connect(
                database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2
            )
            try:
                connection.execute("PRAGMA query_only = ON")
                connection.execute("BEGIN")
                journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
                entry["wal_mode"] = journal_mode == "wal"
                tables = sorted(
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%'"
                    )
                    if isinstance(row[0], str)
                )
                rendered = {}
                for table in tables:
                    quoted = '"' + table.replace('"', '""') + '"'
                    detail = {}
                    try:
                        detail["columns"] = [
                            row[1] for row in connection.execute(
                                f"PRAGMA table_info({quoted})"
                            )
                        ]
                        detail["rows"] = connection.execute(
                            f"SELECT count(*) FROM {quoted}"
                        ).fetchone()[0]
                        if table not in {"session", "session_v2", "message", "session_message", "session_part", "part"}:
                            rendered[table] = detail
                            continue
                        selected = [
                            name for name in detail["columns"]
                            if gsd_install._session_key(name) in structural
                        ]
                        if not selected:
                            rendered[table] = detail
                            continue
                        field_list = ", ".join('"' + name.replace('"', '""') + '"' for name in selected)
                        keys = set()
                        shapes = {}
                        roles = {}
                        column_roles = {}
                        cursor = connection.execute(
                            f"SELECT {field_list} FROM {quoted} LIMIT 200"
                        )
                        names = [item[0] for item in cursor.description]
                        for row in cursor:
                            row_kind = "other"
                            if table == "session_message" and "type" in names:
                                row_kind = role_label(row[names.index("type")])
                            row_shapes = shapes.setdefault(row_kind, set())
                            for name, value in zip(names, row):
                                field = gsd_install._session_key(name)
                                if field not in structural:
                                    continue
                                row_shapes.add(f"{field}:{type(value).__name__}")
                                if isinstance(value, bytes):
                                    try:
                                        value = value.decode("utf-8")
                                    except UnicodeDecodeError:
                                        continue
                                if field in role_keys:
                                    label = role_label(value)
                                    column_roles[label] = column_roles.get(label, 0) + 1
                                if not isinstance(value, str):
                                    continue
                                stack = [(field, value, 0)]
                                seen = 0
                                while stack and seen < 512:
                                    field_path, item, depth = stack.pop()
                                    seen += 1
                                    if depth > 8:
                                        continue
                                    shape = type(item).__name__
                                    row_shapes.add(f"{field_path}:{shape}")
                                    if isinstance(item, str):
                                        if (len(item) <= 2 * 1024 * 1024
                                                and item.lstrip()[:1] in ("{", "[", '"')):
                                            try:
                                                parsed = json.loads(item)
                                            except (ValueError, RecursionError):
                                                continue
                                            stack.append((field_path + "$", parsed, depth + 1))
                                    elif isinstance(item, list):
                                        stack.extend((field_path + "[]", child, depth + 1)
                                                     for child in item[:32])
                                    elif isinstance(item, dict):
                                        for key, child in item.items():
                                            normalized = gsd_install._session_key(key)
                                            if normalized not in structural:
                                                continue
                                            keys.add(normalized)
                                            if normalized in role_keys:
                                                label = role_label(child)
                                                roles[label] = roles.get(label, 0) + 1
                                            if normalized != "content":
                                                stack.append((
                                                    field_path + "." + normalized, child, depth + 1,
                                                ))
                        detail["json_keys"] = sorted(keys)
                        detail["shapes"] = {
                            kind: sorted(fields) for kind, fields in shapes.items()
                        }
                        detail["column_roles"] = column_roles
                        detail["json_roles"] = roles
                    except sqlite3.Error as exc:
                        detail["error"] = type(exc).__name__
                    rendered[table] = detail
                entry["tables"] = rendered
            finally:
                connection.close()
        except (sqlite3.Error, OSError) as exc:
            entry["error"] = type(exc).__name__
        summary.append(entry)
    return summary


def assert_company_profile(gateway_config, client_config, upstream_url):
    if client_config.get("default_agent") != "orchestrator":
        raise AssertionError(
            f"expected Orchestrator default, got {client_config.get('default_agent')!r}"
        )
    agents = client_config.get("agents", {})
    orchestrator = agents.get("orchestrator")
    if not isinstance(orchestrator, dict) or orchestrator.get("mode") != "primary":
        raise AssertionError(f"missing primary Orchestrator: {orchestrator!r}")
    for worker in ("general", "explore"):
        if agents.get(worker, {}).get("model") != "local-gateway/auto":
            raise AssertionError(f"unexpected {worker} model: {agents.get(worker)!r}")
    if client_config.get("model") != "local-gateway/auto":
        raise AssertionError(f"unexpected client model: {client_config.get('model')!r}")
    providers = client_config.get("providers", {})
    if set(providers) != {"local-gateway"}:
        raise AssertionError(f"expected company gateway only, got {sorted(providers)}")
    if set(providers["local-gateway"]["models"]) != {"auto", "work", "company"}:
        raise AssertionError(
            "unexpected company model roster: "
            + repr(sorted(providers["local-gateway"]["models"]))
        )
    expected_policies = [
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
    ]
    if client_config.get("policies") != expected_policies:
        raise AssertionError(f"unexpected provider policies: {client_config.get('policies')!r}")
    if client_config.get("mcp") != {"servers": {}}:
        raise AssertionError(f"unexpected MCP servers: {client_config.get('mcp')!r}")
    if gateway_config.get("mcp_servers") != {}:
        raise AssertionError(f"unexpected gateway MCP servers: {gateway_config.get('mcp_servers')!r}")
    rows = gateway_config.get("model_list", [])
    if not rows:
        raise AssertionError("company gateway has no deployments")
    for row in rows:
        params = row.get("litellm_params", {})
        if params.get("api_base") != upstream_url:
            raise AssertionError(f"unexpected gateway endpoint: {params.get('api_base')!r}")
        if params.get("model") != "openai/fixture-light":
            raise AssertionError(f"unexpected gateway model: {params.get('model')!r}")
    serialized = json.dumps(
        {"gateway": gateway_config, "client": client_config}, sort_keys=True
    ).lower()
    if "forge" in serialized:
        raise AssertionError("company-only fixture unexpectedly references Forge")


def validate_binary(value):
    if not value:
        raise SetupError("Supply --binary /path/to/opencode")
    path = Path(value)
    if not path.is_absolute():
        raise SetupError("--binary must be an absolute executable path")
    if not path.is_file():
        raise SetupError("--binary is not a regular file")
    if not os.access(path, os.X_OK):
        raise SetupError("--binary is not executable")
    with tempfile.TemporaryDirectory(prefix="opencode-gsd-version-") as temp:
        root = Path(temp)
        for name in ("home", "config", "data", "cache", "state", "tmp"):
            (root / name).mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"),
            "LANG": "en_US.UTF-8",
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        for name in ("config", "data", "cache", "state"):
            env[f"XDG_{name.upper()}_HOME"] = str(root / name)
        try:
            result = subprocess.run(
                [str(path), "--version"],
                env=env,
                capture_output=True,
                timeout=15,
                cwd=root,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise SetupError(f"Could not run --version: {type(exc).__name__}") from exc
    output = " ".join((result.stdout + result.stderr).decode(errors="replace").split())
    if result.returncode != 0:
        raise SetupError(f"opencode --version exited {result.returncode}: {output[:200]}")
    return str(path), output[:200]


def run(binary, version_output):
    with tempfile.TemporaryDirectory(prefix="opencode-gsd-integration-") as temp:
        root = Path(temp).resolve()
        root.chmod(0o700)
        for name in ("home", "config", "data", "cache", "state", "tmp", "project"):
            directory = root / name
            directory.mkdir()
            directory.chmod(0o700)
        project = root / "project"
        for relative, content in ARTIFACTS.items():
            path = project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            path.chmod(0o600)
        for relative in (
            ".planning",
            ".planning/phases",
            ".planning/phases/01",
            ".opencode",
            ".opencode/notes",
        ):
            (project / relative).chmod(0o700)
        before = snapshot(project)
        target = project / ".opencode" / "gsd-core"
        first = make_tar(version="1.26.0")
        first_integrity = integrity_for(first)
        installed = gsd_install.install(
            target, first, version="1.26.0", integrity=first_integrity
        )
        if not installed["ok"]:
            raise AssertionError(f"GSD Core fixture install failed: {installed}")
        if snapshot(project, MANAGED_PATHS) != before:
            raise AssertionError("GSD Core install changed project artifacts")
        prompt = "GSD_ASK_" + secrets.token_hex(3)
        reply = "GSD_OK_" + secrets.token_hex(3)
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), CompanyProvider)
        upstream.upstream_key = "company-upstream-" + secrets.token_hex(8)
        upstream.expected_model = "fixture-light"
        upstream.prompt = prompt
        upstream.reply = reply
        upstream.records = []
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            upstream_url = f"http://127.0.0.1:{upstream.server_port}/v1"
            profiles = [{
                "id": "company",
                "operator": "company",
                "account": "company",
                "connected": True,
                "endpoint": upstream_url,
                "api_key_env": "FIXTURE_UPSTREAM_KEY",
            }]
            routes = [{
                "profile": "company",
                "alias": "company",
                "model": "openai/fixture-light",
                "name": "Company Model",
                "capabilities": {
                    "tools": True,
                    "image": False,
                    "limit": {"context": 128000, "output": 8192},
                },
            }]
            gateway_config, client_config = generate(
                profiles,
                routes,
                environ={"FIXTURE_UPSTREAM_KEY": upstream.upstream_key},
                allow_paid=False,
            )
            assert_company_profile(gateway_config, client_config, upstream_url)
            # Match fixture_proxy.proxy(): no database-backed virtual keys here.
            gateway_config["general_settings"].pop("database_url", None)
            gateway_path = root / "company-litellm.json"
            gateway_path.write_text(
                json.dumps(gateway_config, indent=2, allow_nan=False) + "\n",
                encoding="utf-8",
            )
            gateway_path.chmod(0o600)
            gateway_before = gateway_path.read_bytes()
            with serve_proxy(root, gateway_path, upstream.upstream_key) as (endpoint, token):
                client_config["providers"]["local-gateway"]["settings"]["baseURL"] = endpoint
                client_config["enabled_providers"] = ["local-gateway"]
                config_path = root / "config" / "opencode" / "opencode.json"
                config_path.parent.mkdir(parents=True, exist_ok=True)
                config_path.parent.chmod(0o700)
                config_path.write_text(
                    json.dumps(client_config, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8",
                )
                config_path.chmod(0o600)
                config_before = config_path.read_bytes()
                company_check = gsd_install.check_company_config(
                    config_path,
                    gateway_path,
                    expected_models={"auto", "work", "company"},
                )
                if not company_check["ok"]:
                    raise AssertionError(
                        f"Company-only config check failed: {company_check}"
                    )
                if (
                    config_path.read_bytes() != config_before
                    or gateway_path.read_bytes() != gateway_before
                ):
                    raise AssertionError("Company checker modified live config files")
                env = {
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": str(root / "home"),
                    "TMPDIR": str(root / "tmp"),
                    "TERM": "xterm-256color",
                    "LANG": "en_US.UTF-8",
                    "OPENCODE_CONFIG": str(config_path),
                    "OPENCODE_GATEWAY_KEY": token,
                    "OPENCODE_DISABLE_FREE_MODELS": "1",
                    "OPENCODE_DISABLE_MODELS_FETCH": "true",
                    "OPENCODE_DISABLE_AUTOUPDATE": "true",
                    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                }
                for name in ("config", "data", "cache", "state"):
                    env[f"XDG_{name.upper()}_HOME"] = str(root / name)
                if any(
                    upstream.upstream_key in str(value) for value in env.values()
                ):
                    raise AssertionError("TUI fixture received the upstream credential")
                session = TuiSession(binary, project, env)
                try:
                    started, _ = session.wait_for(
                        lambda screen: screen.contains("Auto"), 35
                    )
                    if not started:
                        raise AssertionError(
                            "TUI did not show generated Auto model: "
                            + safe_screen(session)
                        )
                    session.sleep(0.4)
                    selection = select_orchestrator(session)
                    if not selection["orchestrator_visible"]:
                        raise AssertionError(
                            "TUI did not show Orchestrator: "
                            + safe_screen(session)
                            + " selection="
                            + json.dumps(selection["attempts"])
                        )
                    session.submit(prompt)
                    replied, _ = session.wait_for(
                        lambda screen: screen.contains(reply), 40
                    )
                    if not replied:
                        raise AssertionError(
                            "TUI did not display the company reply: "
                            + safe_screen(session)
                        )
                    if session.proc.poll() is not None:
                        raise AssertionError(
                            "TUI exited before the launch check completed: "
                            f"exit={session.proc.poll()}"
                        )
                finally:
                    session.terminate()
                if config_path.read_bytes() != config_before:
                    raise AssertionError("TUI launch changed the isolated client config")
                if gateway_path.read_bytes() != gateway_before:
                    raise AssertionError("TUI launch changed the isolated gateway config")
                if snapshot(project, MANAGED_PATHS) != before:
                    raise AssertionError("TUI launch changed project artifacts")
                databases = fixture_databases(root)
                if not databases:
                    raise AssertionError("TUI fixture did not create an OpenCode SQLite store")
                session_reports = {}
                passing = False
                for database in databases:
                    relative = database.relative_to(root).as_posix()
                    if not safe_fixture_database(root, database):
                        session_reports[relative] = {"failures": ["unsafe_session_store"]}
                        continue
                    report = gsd_install.check_desktop_session(
                        config_path,
                        gateway_path,
                        database,
                        expected_models={"auto", "work", "company"},
                    )
                    passing = passing or report["ok"]
                    session_reports[relative] = {
                        "checks": report["checks"],
                        "failures": report["failures"],
                        "counts": {
                            key: report["session"][key]
                            for key in ("user_messages", "assistant_messages")
                        },
                    }
                if not passing:
                    raise AssertionError(
                        "Persisted company session check failed: "
                        + json.dumps({
                            "version": version_output,
                            "reports": session_reports,
                            "diagnostics": session_store_diagnostics(root, databases),
                        }, sort_keys=True)
                    )
                if config_path.read_bytes() != config_before:
                    raise AssertionError("Session checker changed the client config")
                if gateway_path.read_bytes() != gateway_before:
                    raise AssertionError("Session checker changed the gateway config")
                checked = gsd_install.check(
                    target, version="1.26.0", integrity=first_integrity
                )
                if not checked["ok"] or checked["status"] != "current":
                    raise AssertionError(f"GSD Core was not current after TUI: {checked}")
                records = list(upstream.records)
                rejected = [record for record in records if record.get("rejected")]
                if rejected:
                    raise AssertionError(f"Company upstream rejected requests: {rejected}")
                if not records or any(
                    record.get("path") != "/v1/chat/completions"
                    or record.get("model") != "fixture-light"
                    for record in records
                ):
                    raise AssertionError(f"Unexpected upstream company records: {records}")
                if not any(record.get("prompt") for record in records):
                    raise AssertionError(f"Company upstream missed the TUI prompt: {records}")
                if "forge" in json.dumps(client_config, sort_keys=True).lower():
                    raise AssertionError("client config gained a Forge reference")
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)
        second = make_tar(version="1.26.1")
        second_integrity = integrity_for(second)
        upgraded = gsd_install.install(
            target, second, version="1.26.1", integrity=second_integrity
        )
        if not upgraded["ok"] or upgraded["status"] != "repaired":
            raise AssertionError(f"GSD Core upgrade failed: {upgraded}")
        if snapshot(project, MANAGED_PATHS) != before:
            raise AssertionError("GSD Core upgrade changed project artifacts")
        if config_path.read_bytes() != config_before:
            raise AssertionError("GSD Core upgrade changed the client config")
        rolled = gsd_install.rollback(target)
        if not rolled["ok"] or rolled["version"] != "1.26.0":
            raise AssertionError(f"GSD Core rollback failed: {rolled}")
        if snapshot(project, MANAGED_PATHS) != before:
            raise AssertionError("GSD Core rollback changed project artifacts")
        if config_path.read_bytes() != config_before:
            raise AssertionError("GSD Core rollback changed the client config")
        removed = gsd_install.uninstall(target)
        if not removed["ok"] or removed["status"] != "uninstalled":
            raise AssertionError(f"GSD Core uninstall failed: {removed}")
        if snapshot(project) != before:
            raise AssertionError("GSD Core uninstall changed project artifacts")
        if config_path.read_bytes() != config_before:
            raise AssertionError("GSD Core uninstall changed the client config")
        for path in (
            target,
            gsd_install.state_path(target),
            gsd_install.backup_path(target),
        ):
            if path.exists():
                raise AssertionError(f"GSD Core removal left managed path {path.name}")
        print(
            "GSD Core integration passed: "
            f"{version_output}; TUI Auto + Orchestrator "
            f"(visible on launch={selection['already_visible']}, "
            f"selection attempts={len(selection['attempts'])}); "
            "company-only/no-Forge profile and persisted session check; "
            "artifacts preserved through install, upgrade, rollback and uninstall"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        default=os.environ.get("OPENCODE_TEST_BINARY"),
        help="absolute path to the installed OpenCode executable",
    )
    args = parser.parse_args(argv)
    try:
        binary, version_output = validate_binary(args.binary)
    except SetupError as exc:
        print(f"setup error: {exc}", file=sys.stderr)
        return 2
    run(binary, version_output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
