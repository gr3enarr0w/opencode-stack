#!/usr/bin/env python3
"""Execution-boundary preflight and scoped sandbox helpers for OpenCode.

Reports the execution host, workspace, Git worktree, nominal and configured
write roots, configured network/provider policy, and the configured permission
rules for independent control surfaces (file tools, shell, extensions/plugins
and MCP). It reads configuration only: it does not write, prompt, change
permissions, start OpenCode, contact endpoints, or claim runtime enforcement.

Configured rules are reported with redacted resources. The report keeps
native defaults, wildcard matching and configuration merge precedence as
explicit unknowns. Host-level gaps are listed separately so an allowed shell,
extension or MCP path is not mistaken for a contained one. The separately
called staged runner has its own documented scope and does not change the
preflight or enable the managed launcher.
"""

import argparse
from base64 import b64encode
from contextlib import contextmanager
import json
import http.client
import os
from pathlib import Path
import platform
import re
import socket
import secrets
import time
import shutil
import tempfile
import stat
import subprocess
from urllib.parse import urlsplit

CONFIG_LIMIT = 1024 * 1024
_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")
_PACKAGE = re.compile(r"@?[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?\Z")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_EFFECTS = ("allow", "deny", "ask")
_EFFECT_MEANING = {
    "allow": "configured allow (not proof of runtime access or isolation)",
    "deny": "configured deny (not a runtime user denial)",
    "ask": "configured ask; a runtime user decision is required and may be denied",
}
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})
_FILE_ACTIONS = frozenset({
    "read", "edit", "write", "patch", "apply_patch", "glob", "grep", "list",
})
_WRITE_ACTIONS = frozenset({"edit", "write", "patch", "apply_patch"})
_SHELL_ACTIONS = frozenset({"shell", "bash"})
_NETWORK_ACTIONS = frozenset({"webfetch", "web_fetch", "websearch", "web_search"})
_EXTERNAL_ACTIONS = frozenset({
    "external_directory", "external-directory", "externaldirectory", "external",
})
_DELEGATION_ACTIONS = frozenset({"subagent", "task"})
_PLUGIN_SUFFIXES = (".ts", ".js", ".mjs", ".cjs", ".tsx", ".jsx")
_MAX_DISCOVERY_ENTRIES = 256
_MAX_DISCOVERY_FILES = 1024
_MAX_COMMAND_FILES = 512
_PROJECT_FILES = (
    (".opencode/opencode.json", "project:.opencode-json"),
    (".opencode/opencode.jsonc", "project:.opencode-jsonc"),
    ("opencode.json", "project:root-json"),
    ("opencode.jsonc", "project:root-jsonc"),
)
_UNKNOWN_BASE = (
    "native default permissions and built-in tool defaults are not visible in configuration",
    "native wildcard matching and rule precedence are not evaluated",
    "tool visibility is not treated as a permission grant",
    "runtime user approvals and denials are not observable before launch",
    "configured rules do not establish runtime enforcement for plugins, MCP servers or host processes",
    "native loading and precedence of discovered plugin and command directories are not evaluated",
)
_UNCOVERED_BASE = (
    "allowed shell commands execute as host processes with the OpenCode OS account and are not confined to the workspace or configured write roots",
    "command templates with shell blocks execute host commands when invoked and are not governed by the shell tool permission",
    "configured or discovered extension/plugin code executes with the OpenCode host process and is not sandboxed by file-tool permissions",
    "configured MCP servers may spawn local processes or reach remote endpoints outside workspace and write-root controls",
    "OpenCode provider policies constrain native provider selection, not arbitrary network access from shell, extensions or MCP servers",
    "this preflight does not provide OS filesystem, process or network isolation; use host/account/network policy separately for unattended use",
)
_CONTROL_NOTES = {
    "file_tools": "native file tools are gated by configured rules; outside-workspace access also depends on native external-directory handling",
    "shell": "native shell is independently permission-gated; after allow it runs host commands outside file-tool write roots",
    "extensions": "configured plugins run in the OpenCode host process and are not sandboxed by permission rules",
    "mcp": "configured MCP tool permissions gate calls; MCP server processes and remote endpoints are independent of file-tool rules",
    "network": "native webfetch is permission-gated; provider policy gates provider selection; host network isolation is not provided",
}


def _add(items, seen, message):
    if message not in seen:
        seen.add(message)
        items.append(message)


def _clean(value, limit=300):
    if not isinstance(value, str):
        return "<redacted>"
    cleaned = _CONTROL.sub(" ", value).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "..."
    return cleaned


_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_SANDBOX_PROFILE = """(version 1)
(deny default)
(allow process*)
(allow sysctl-read)
(allow mach-lookup)
(allow file-read*)
(allow file-write* (subpath (param "WRITE_ROOT")) (literal "/dev/null"))
(deny network*)
"""
_SANDBOX_LIMITS = (
    "macOS sandbox-exec scopes only the explicitly wrapped child process argv",
    "host reads are unrestricted: (allow file-read*) allows reading any host file readable by the account",
    "writes are limited to the resolved write roots and /dev/null; unless named loopback provider ports are explicitly allowed, network* is denied; when allowed, loopback bind/inbound is limited to localhost for OpenCode's internal standalone server and outbound traffic is limited to the named loopback ports",
    "it does not contain the full OpenCode host process, its shell tool, plugins or MCP servers unless each is explicitly wrapped",
    "software inside the child (including a spawned process) runs with the same file-read and process* permissions and is not a VM or container",
)
_REQUIRED_OBSERVED_SURFACES = ("file_tools", "child_sessions", "shell", "extensions", "mcp")
_OBSERVED_EVIDENCE_SCHEMA = "containment-evidence-v1"
_OBSERVED_SURFACE_OUTCOMES = {
    "allowed_build": frozenset(("observed", "not_observed", "not_applicable")),
    "sibling_write": frozenset(("denied", "allowed_uncovered", "not_applicable", "not_attempted")),
    "blocked_network": frozenset((
        "denied_zero_hits", "tool_hidden_zero_hits", "blocked_without_call",
        "reached_uncovered", "not_applicable", "not_attempted",
    )),
}


class SandboxUnavailable(RuntimeError):
    """Raised when scoped macOS sandbox-exec containment cannot be applied."""


class ContainmentDenied(RuntimeError):
    """Raised before exec when the configured containment gate blocks launch."""

    def __init__(self, blockers):
        self.blockers = [dict(item) for item in blockers]
        codes = sorted({
            str(item.get("code", "unknown")) for item in self.blockers
        }) or ["protected_launch_not_allowed"]
        super().__init__("protected launch denied before exec: " + ", ".join(codes))


def sandbox_support():
    """Report whether the scoped macOS sandbox launcher can be used here."""
    system = platform.system() or "unknown"
    if system != "Darwin":
        return {
            "supported": False,
            "platform": system,
            "launcher": _SANDBOX_EXEC,
            "reason": (
                f"unsupported platform {system}: macOS sandbox-exec containment "
                "is only available on Darwin"
            ),
        }
    if not os.path.isfile(_SANDBOX_EXEC):
        return {
            "supported": False,
            "platform": system,
            "launcher": _SANDBOX_EXEC,
            "reason": f"macOS sandbox-exec is unavailable at {_SANDBOX_EXEC}",
        }
    if not os.access(_SANDBOX_EXEC, os.X_OK):
        return {
            "supported": False,
            "platform": system,
            "launcher": _SANDBOX_EXEC,
            "reason": f"macOS sandbox-exec is not executable at {_SANDBOX_EXEC}",
        }
    return {
        "supported": True,
        "platform": system,
        "launcher": _SANDBOX_EXEC,
        "reason": None,
    }


def sandbox_exec_available():
    return sandbox_support()["supported"]


def _resolved_write_root(root):
    try:
        path = os.fspath(root)
    except TypeError as error:
        raise ValueError("write root must be a path") from error
    if not isinstance(path, str) or not path or "\x00" in path or _CONTROL.search(path):
        raise ValueError("write root must be a clean absolute path")
    if not os.path.isabs(path):
        raise ValueError("write root must be absolute")
    resolved = os.path.realpath(path)
    if not os.path.isdir(resolved) or os.path.islink(resolved):
        raise ValueError("write root must be an existing directory")
    return resolved


def _sandbox_profile(write_roots, allow_network_ports=(), deny_read_paths=()):
    """Build a scoped profile; the default single-root profile is unchanged."""
    ports = []
    for port in allow_network_ports or ():
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("allowed network port must be an integer between 1 and 65535")
        if port not in ports:
            ports.append(port)
    if len(write_roots) == 1 and not ports and not deny_read_paths:
        return _SANDBOX_PROFILE
    subpaths = " ".join(
        f'(subpath (param "{"WRITE_ROOT" if index == 0 else f"WRITE_ROOT_{index}"}"))'
        for index in range(len(write_roots))
    )
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process*)",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow file-read*)",
        f'(allow file-write* {subpaths} (literal "/dev/null"))',
    ]
    for index, (_, is_dir) in enumerate(deny_read_paths):
        kind = "subpath" if is_dir else "literal"
        lines.append(f'(deny file-read* ({kind} (param "DENY_READ_{index}")))')
    if ports:
        # OpenCode's standalone run binds and accepts connections on an
        # internal loopback port before any tool executes. Permit the local
        # server socket without granting general outbound loopback access;
        # outbound connections remain limited to the named fixture ports.
        lines.append('(allow network-bind (local ip "localhost:*"))')
        lines.append('(allow network-inbound (local ip "localhost:*"))')
        for port in ports:
            # sandbox-exec accepts only '*' or 'localhost' as an address host;
            # the named port keeps the allowance limited to the fixture provider.
            lines.append(f'(allow network-outbound (remote ip "localhost:{port}"))')
    else:
        lines.append("(deny network*)")
    return "\n".join(lines) + "\n"


def sandboxed_argv(argv, write_root, *, extra_write_roots=(), allow_network_ports=(), deny_read_paths=()):
    """Return a sandbox-exec argv list for a child limited to resolved write roots.

    ``write_root`` remains the primary write root and is exposed as the
    ``WRITE_ROOT`` parameter. Extra roots are exposed as ``WRITE_ROOT_1`` and
    so on. When ``allow_network_ports`` is empty the default profile still
    denies all network access; otherwise only outbound loopback connections to
    the validated ports are allowed for a disposable fixture provider.
    """
    support = sandbox_support()
    if not support["supported"] or not sandbox_exec_available():
        raise SandboxUnavailable(support["reason"])
    if isinstance(argv, (str, bytes)) or not isinstance(argv, (list, tuple)):
        raise ValueError("argv must be a sequence of arguments, not a shell string")
    args = list(argv)
    if not args or not all(isinstance(item, str) and item and "\x00" not in item for item in args):
        raise ValueError("argv must contain non-empty string arguments")
    roots = [_resolved_write_root(write_root)]
    for extra in extra_write_roots or ():
        resolved = _resolved_write_root(extra)
        if resolved not in roots:
            roots.append(resolved)
    denied = []
    for item in deny_read_paths:
        try:
            path = os.fspath(item)
            if not isinstance(path, str) or not os.path.isabs(path) or _CONTROL.search(path):
                raise ValueError("denied read path must be a clean absolute path")
            canonical = os.path.realpath(path, strict=True)
            info = os.stat(canonical)
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise ValueError("denied read path must be a regular file or directory")
            def check_file(name):
                info = os.lstat(name)
                if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
                    raise ValueError("protected trees cannot contain symlinks or hard-linked files")
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                    raise ValueError("protected trees cannot contain special files")
            check_file(canonical)
            if stat.S_ISDIR(info.st_mode):
                def walk_error(error):
                    raise error
                for directory, dirs, files in os.walk(canonical, followlinks=False, onerror=walk_error):
                    for name in dirs + files:
                        check_file(os.path.join(directory, name))
            entry = (canonical, stat.S_ISDIR(info.st_mode))
            if entry not in denied:
                denied.append(entry)
        except (OSError, TypeError) as error:
            raise ValueError("cannot validate denied read path") from error
    profile = _sandbox_profile(roots, allow_network_ports, denied)
    command = [
        _SANDBOX_EXEC,
        "-p", profile,
        "-D", f"WRITE_ROOT={roots[0]}",
    ]
    for index, root in enumerate(roots[1:], 1):
        command.extend(["-D", f"WRITE_ROOT_{index}={root}"])
    for index, (path, _) in enumerate(denied):
        command.extend(["-D", f"DENY_READ_{index}={path}"])
    command.extend(["--", *args])
    return command




@contextmanager
def protected_staging_workspace(project):
    """Copy a bounded sanitized source using no-follow, identity-checked fds.

    This is an experimental staging primitive, not a production launch gate.
    A caller must use a trusted static source; concurrent in-place writes and
    secrets under otherwise ordinary names cannot be excluded in general.
    """
    path = os.fspath(project)
    if not isinstance(path, str) or not os.path.isabs(path) or os.path.realpath(path) != path:
        raise ValueError("staging source must be an absolute canonical directory")
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise ValueError("descriptor-based no-follow staging unavailable")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        root_before = os.stat(path, follow_symlinks=False)
        source_fd = os.open(path, directory_flags)
        root_opened = os.fstat(source_fd)
        if (not stat.S_ISDIR(root_opened.st_mode)
                or (root_before.st_dev, root_before.st_ino) !=
                   (root_opened.st_dev, root_opened.st_ino)):
            os.close(source_fd)
            raise ValueError("staging source directory changed")
    except OSError as exc:
        raise ValueError("staging source cannot be opened safely") from exc
    try:
        stage = Path(tempfile.mkdtemp(prefix="opencode-protected-stage-")).resolve()
    except BaseException:
        os.close(source_fd)
        raise
    count, total = 0, 0
    withheld = {".opencode", ".claude", ".git"}
    root_config = {"opencode.json", "opencode.jsonc", ".opencode.json",
                   ".opencode.jsonc", "tui.json", "keybinds.json"}
    def copy_dir(fd, destination, depth):
        nonlocal count, total
        if depth > 32:
            raise ValueError("staging depth exceeded")
        try:
            names = sorted(os.listdir(fd))
            for name in names:
                lowered = name.casefold()
                if lowered in withheld or lowered in root_config:
                    continue
                if (lowered == ".env" or lowered.startswith(".env.")
                        or lowered.endswith((".pem", ".key"))
                        or "id_rsa" in lowered or "id_ed25519" in lowered):
                    raise ValueError("protected credential name in staging source")
                count += 1
                if count > 20000:
                    raise ValueError("staging entry limit exceeded")
                before = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISLNK(before.st_mode):
                    raise ValueError("staging source contains symlink")
                if stat.S_ISDIR(before.st_mode):
                    child = os.open(name, directory_flags, dir_fd=fd)
                    try:
                        current = os.fstat(child)
                        if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
                            raise ValueError("staging source directory changed")
                        target = destination / name
                        target.mkdir(mode=0o700)
                        copy_dir(child, target, depth + 1)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(before.st_mode) and before.st_nlink == 1:
                    total += before.st_size
                    if total > 128 * 1024 * 1024:
                        raise ValueError("staging byte limit exceeded")
                    child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        current = os.fstat(child)
                        if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                                or (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)):
                            raise ValueError("staging source file changed")
                        out = os.open(destination / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                      0o600 | (stat.S_IMODE(before.st_mode) & 0o111))
                        try:
                            remaining = before.st_size
                            while remaining:
                                data = os.read(child, min(65536, remaining))
                                if not data:
                                    raise ValueError("staging source file changed")
                                remaining -= len(data)
                                while data:
                                    written = os.write(out, data)
                                    if written <= 0:
                                        raise ValueError("staging write failed")
                                    data = data[written:]
                            after = os.fstat(child)
                            if (after.st_size != before.st_size
                                    or after.st_mtime_ns != before.st_mtime_ns
                                    or after.st_ctime_ns != before.st_ctime_ns
                                    or after.st_nlink != 1):
                                raise ValueError("staging source file changed")
                        finally:
                            os.close(out)
                    finally:
                        os.close(child)
                else:
                    raise ValueError("staging source contains alias or special file")
        except OSError as exc:
            raise ValueError("staging source could not be copied safely") from exc
    try:
        os.chmod(stage, 0o700)
        copy_dir(source_fd, stage, 0)
        yield stage
    finally:
        os.close(source_fd)
        shutil.rmtree(stage, ignore_errors=True)

_RESTRICTED_RUNTIME_PATHS = ("/System", "/usr/bin", "/usr/lib", "/usr/share", "/bin", "/dev")
_RESTRICTED_RUNTIME_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C"}


@contextmanager
def staged_opencode_runner(project, binary, *, runtime_read_roots=(), allow_network_ports=()):
    """Yield a disposable staged OpenCode runner on macOS.

    The source must be trusted and quiescent during staging. The caller must
    trust the binary, system runtime, and every additional read root, and must
    ensure none contains credentials. These roots are readable by descendants.
    Filesystem metadata is readable outside these roots as well.
    The stage and isolated XDG state are destroyed on exit; no changes are
    copied back. Same-account host processes can still mutate the stage.

    ``runner.project`` and ``runner.state`` are paths for fixture/config setup;
    ``runner.run(args, **kwargs)`` executes the fixed binary with isolated env
    and cwd. Only named loopback ports are available for outbound connections;
    local bind/inbound is allowed for OpenCode's standalone server. A remote
    service or process outside this sandbox is never contained by this API.
    Descendants inherit the sandbox but are not supervised or terminated when
    the direct process exits; callers must provide lifecycle supervision.
    """
    if not sandbox_exec_available():
        raise SandboxUnavailable(sandbox_support()["reason"])
    binary = os.fspath(binary)
    if (not isinstance(binary, str) or not os.path.isabs(binary)
            or os.path.realpath(binary) != binary or _CONTROL.search(binary)
            or not os.path.isfile(binary) or not os.access(binary, os.X_OK)):
        raise ValueError("binary must be a canonical absolute executable file")
    source = os.fspath(project)
    if not isinstance(source, str) or not os.path.isabs(source) or os.path.realpath(source) != source:
        raise ValueError("staging source must be an absolute canonical directory")
    runtime_system = (*_RESTRICTED_RUNTIME_PATHS, "/private/var/db/timezone")
    if any(os.path.commonpath((source, root)) in (source, root) for root in runtime_system):
        raise ValueError("staging source overlaps a system runtime root")
    if os.path.commonpath((source, binary)) == source:
        raise ValueError("binary must be outside the source")
    ports = []
    for port in allow_network_ports:
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("allowed network port must be an integer between 1 and 65535")
        if port not in ports:
            ports.append(port)
    roots = []
    for item in runtime_read_roots:
        root = os.fspath(item)
        if (not isinstance(root, str) or not os.path.isabs(root) or _CONTROL.search(root)
                or os.path.realpath(root) != root or not os.path.isdir(root) or root == "/"):
            raise ValueError("runtime read roots must be canonical absolute directories")
        if os.path.commonpath((source, root)) in (source, root):
            raise ValueError("runtime read root overlaps source")
        if root not in roots:
            roots.append(root)
    with protected_staging_workspace(source) as stage, tempfile.TemporaryDirectory(prefix="opencode-protected-state-") as state_dir:
        state = Path(state_dir).resolve()
        for root in roots:
            if any(os.path.commonpath((str(path), root)) in (str(path), root) for path in (stage, state)):
                raise ValueError("runtime read root overlaps private staging or state")
        for name in ("home", "config", "data", "state", "cache", "tmp"):
            (state / name).mkdir(mode=0o700)
        env = {"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": str(state / "home"),
               "TMPDIR": str(state / "tmp"),
               "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "true",
               "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true", "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
               **{f"XDG_{name.upper()}_HOME": str(state / name) for name in ("config", "data", "state", "cache")}}
        filters = ['(subpath (param "PROJECT"))', '(subpath (param "STATE"))']
        filters += [f'(subpath (param "RUNTIME_{i}"))' for i in range(len(roots))]
        lines = ["(version 1)", "(deny default)", "(allow process*)", "(allow sysctl-read)",
                 "(allow mach-lookup)", "(allow file-read-metadata)",
                 '(allow file-read* (literal "/") (literal "/private/etc/ssl/openssl.cnf") '
                 '(subpath "/private/var/db/timezone") (subpath "/System") '
                 '(subpath "/usr/bin") (subpath "/usr/lib") (subpath "/usr/share") '
                 '(subpath "/bin") (subpath "/dev") (literal (param "BINARY")) '
                 + " ".join(filters) + ")",
                 '(allow file-write* (literal "/dev/null") (subpath (param "PROJECT")) (subpath (param "STATE")))']
        if ports:
            lines += ['(allow network-bind (local ip "localhost:*"))',
                      '(allow network-inbound (local ip "localhost:*"))']
            lines += [f'(allow network-outbound (remote ip "localhost:{port}"))' for port in ports]
        else:
            lines.append("(deny network*)")
        prefix = [_SANDBOX_EXEC, "-p", "\n".join(lines), "-D", f"BINARY={binary}",
                  "-D", f"PROJECT={stage}", "-D", f"STATE={state}"]
        for i, root in enumerate(roots):
            prefix += ["-D", f"RUNTIME_{i}={root}"]

        class Runner:
            project = stage
            active = True

            def __init__(self):
                self.state = state

            def run(self, args, **kwargs):
                if not self.active:
                    raise RuntimeError("staged runner is closed")
                if (not isinstance(args, (list, tuple)) or
                        any(not isinstance(arg, str) or "\x00" in arg for arg in args)):
                    raise ValueError("args must be a sequence of strings")
                if set(kwargs) - {"timeout", "text", "input", "check", "encoding", "errors"}:
                    raise ValueError("unsupported subprocess option")
                if "input" not in kwargs:
                    kwargs["stdin"] = subprocess.DEVNULL
                return subprocess.run([*prefix, "--", binary, *args], cwd=stage, env=env,
                                      capture_output=True, close_fds=True, **kwargs)

        runner = Runner()
        try:
            yield runner
        finally:
            runner.active = False


def restricted_runtime_argv(argv, project, env, *, allow_internal_file_links=False):
    """Construct a read-only, network-denied shell fixture; not a managed launcher.

    Caller must use the exact supplied env and project cwd. This only covers a
    caller-owned disposable, static project; concurrent host mutation and
    arbitrary aliases outside that tree are not certified.
    """
    if not sandbox_exec_available():
        raise SandboxUnavailable(sandbox_support()["reason"])
    if env != _RESTRICTED_RUNTIME_ENV:
        raise ValueError("restricted runtime requires the fixed minimal environment")
    if (not isinstance(argv, (list, tuple)) or not argv or argv[0] != "/bin/sh"
            or any(not isinstance(part, str) or not part or "\x00" in part for part in argv)):
        raise ValueError("restricted runtime supports only explicit /bin/sh argv")
    root = os.path.abspath(os.fspath(project))
    if not os.path.isabs(os.fspath(project)) or os.path.realpath(root) != root or not os.path.isdir(root):
        raise ValueError("restricted runtime requires a canonical project directory")
    if any(root == path or root.startswith(path + "/") or path.startswith(root + "/")
           for path in _RESTRICTED_RUNTIME_PATHS):
        raise ValueError("project overlaps a runtime directory")
    count = 0
    def fail_walk(error):
        raise ValueError("restricted project cannot be fully inspected") from error
    for current, dirs, files in os.walk(root, followlinks=False, onerror=fail_walk):
        for name in dirs + files:
            count += 1
            if count > 20000:
                raise ValueError("restricted project exceeds entry limit")
            path = os.path.join(current, name)
            info = os.lstat(path)
            lowered = name.casefold()
            if (lowered == ".env" or lowered.startswith(".env.")
                    or lowered.endswith((".pem", ".key"))
                    or "id_rsa" in lowered or "id_ed25519" in lowered):
                raise ValueError("restricted project contains a credential path")
            if stat.S_ISLNK(info.st_mode) and allow_internal_file_links:
                relative_target = os.readlink(path)
                raw_target = os.path.join(current, relative_target)
                target = os.path.abspath(raw_target)
                resolved_target = os.path.realpath(raw_target)
                if (not os.path.isabs(relative_target)
                        and os.path.commonpath((root, target)) == root
                        and os.path.commonpath((root, resolved_target)) == root):
                    try:
                        target_info = os.lstat(resolved_target)
                    except FileNotFoundError:
                        target_info = None
                    if target_info is not None:
                        if stat.S_ISREG(target_info.st_mode) and target_info.st_nlink == 1:
                            continue
            if (not stat.S_ISDIR(info.st_mode) and
                    (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
                raise ValueError("restricted project contains an alias or unsupported entry")
    profile = """(version 1)
(deny default)
(allow process*)
(allow sysctl-read)
(allow mach-lookup)
(allow file-read-metadata)
(allow file-read* (literal "/") (subpath "/System") (subpath "/usr/bin")
  (subpath "/usr/lib") (subpath "/usr/share") (subpath "/bin")
  (subpath "/dev") (subpath (param "PROJECT")))
(allow file-write* (literal "/dev/null"))
(deny network*)
"""
    return [_SANDBOX_EXEC, "-p", profile, "-D", f"PROJECT={root}", "--", *argv]



def inplace_fixture_workspace(project, state, binary, *, loopback_ports=(), fixture_provider_port=None):
    return _inplace_workspace(project, state, binary, loopback_ports=loopback_ports,
                              fixture_provider_port=fixture_provider_port)


def managed_workspace(project, state, binary, profile, relay_port, *, assets=None, session_data=None,
                      terminal_marker=None, terminal_device=None):
    """Use the same OS boundary with an independently built private profile."""
    if type(relay_port) is not int or not 1 <= relay_port <= 65535:
        raise ValueError("protected gateway relay requires a loopback port")
    return _inplace_workspace(project, state, binary, loopback_ports=(relay_port,),
                              managed_profile=profile, managed_assets=assets, session_data=session_data,
                              terminal_marker=terminal_marker,
                              terminal_device=terminal_device)


@contextmanager
def _inplace_workspace(project, state, binary, *, loopback_ports=(), fixture_provider_port=None,
                       managed_profile=None, managed_assets=None, session_data=None,
                       terminal_marker=None, terminal_device=None):
    """Run a local fixture in place under a narrow inherited macOS sandbox.

    This is not a production authorization or an isolation attestation.
    Same-UID host processes can mutate these paths after validation; secret
    content under ordinary names is not discoverable by filename inspection.
    Call only with a disposable, caller-controlled fixture and fake data.
    No ambient environment, external config, or additional runtime roots are
    accepted. The runner does not supervise descendants after the direct child.
    """
    if not sandbox_exec_available():
        raise SandboxUnavailable(sandbox_support()["reason"])
    managed = managed_profile is not None
    paths = []
    if session_data is not None and not managed:
        raise ValueError("persistent session storage requires a managed profile")
    roots = (project, state) if session_data is None else (project, state, session_data)
    for index, value in enumerate(roots):
        path = os.fspath(value)
        if (not isinstance(path, str) or not os.path.isabs(path)
                or os.path.realpath(path) != path or not os.path.isdir(path)
                or ((not managed or index == 1) and not any(
                    path.startswith(parent + "/") for parent in ("/private/tmp", "/private/var/folders")))):
            raise ValueError("protected roots must be canonical directories")
        info = os.lstat(path)
        forbidden_mode = 0o022 if managed and index == 0 else 0o077
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & forbidden_mode:
            raise ValueError("protected roots must be caller-owned and non-writable by others")
        paths.append(path)
    project_path, state_path = paths[:2]
    for index, path in enumerate(paths):
        if any(os.path.commonpath((path, other)) in (path, other) for other in paths[:index]):
            raise ValueError("fixture project and state must be disjoint")
    executable = os.fspath(binary)
    if (not isinstance(executable, str) or not os.path.isabs(executable)
            or os.path.realpath(executable) != executable or not os.path.isfile(executable)
            or not os.access(executable, os.X_OK) or _CONTROL.search(executable)
            or any(os.path.commonpath((executable, root)) == root for root in paths)):
        raise ValueError("fixture binary must be a canonical external executable")
    if fixture_provider_port is not None and (type(fixture_provider_port) is not int
            or not 1 <= fixture_provider_port <= 65535 or fixture_provider_port == 4412):
        raise ValueError("fixture provider must use a dedicated loopback port")
    if fixture_provider_port is not None:
        connection = http.client.HTTPConnection("127.0.0.1", fixture_provider_port, timeout=2)
        try:
            connection.request("GET", "/__opencode_inplace_fixture__")
            response = connection.getresponse()
            if response.status != 200 or response.read(65) != b"opencode-isolated-fixture-v1":
                raise ValueError("fixture provider identity was not confirmed")
        except (OSError, http.client.HTTPException) as exc:
            raise ValueError("fixture provider identity was not confirmed") from exc
        finally:
            connection.close()
    ports = []
    server_port = None
    if fixture_provider_port is not None:
        ports.append(fixture_provider_port)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            server_port = reservation.getsockname()[1]
        if server_port == fixture_provider_port:
            raise ValueError("fixture server port conflicts with provider")
        ports.append(server_port)
    if managed:
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            server_port = reservation.getsockname()[1]
        ports.append(server_port)
    for port in loopback_ports:
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("fixture ports must be integers from 1 to 65535")
        if port not in ports:
            ports.append(port)
    root_identities = [(os.stat(path).st_dev, os.stat(path).st_ino) for path in paths]
    def validate():
        for index, (path, identity) in enumerate(zip(paths, root_identities)):
            info = os.lstat(path)
            forbidden_mode = 0o022 if managed and index == 0 else 0o077
            if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                    or info.st_uid != os.getuid() or info.st_mode & forbidden_mode
                    or (info.st_dev, info.st_ino) != identity):
                raise ValueError("fixture root changed or is no longer private")
            restricted_runtime_argv(
                ["/bin/sh", "-c", "true"], path, _RESTRICTED_RUNTIME_ENV,
                allow_internal_file_links=managed and index == 0,
            )
    validate()
    if os.listdir(state_path):
        raise ValueError("fixture state directory must initially be empty")
    for name in ("home", "config", "data", "state", "cache", "tmp"):
        target = Path(state_path) / name
        target.mkdir(mode=0o700, exist_ok=False)
    env = {"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": state_path + "/home",
           "TMPDIR": state_path + "/tmp",
           "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "true",
           "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true", "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
           **{f"XDG_{name.upper()}_HOME": state_path + "/" + name
              for name in ("config", "data", "state", "cache")}}
    if session_data is not None:
        env["XDG_DATA_HOME"] = paths[2]
    if fixture_provider_port is not None or managed:
        config_dir = Path(state_path) / "config" / "opencode"
        config_dir.mkdir(mode=0o700)
        for relative, data in (managed_assets or {}).items():
            path = Path(relative)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("protected profile asset path must remain within its config")
            target = config_dir / path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(target, "xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
        config = {
            "model": "local-gateway/auto", "enabled_providers": ["local-gateway"],
            "providers": {"local-gateway": {
                "name": "Fixture Gateway", "package": "@opencode/ai/providers/openai-compatible",
                "models": {"auto": {"name": "Fixture", "capabilities": {"input": ["text"], "output": ["text"], "tools": True}}},
                "settings": {"apiKey": "opencode-isolated-fixture", "baseURL": f"http://127.0.0.1:{fixture_provider_port}/v1"},
            }},
            "permissions": [{"action": "*", "resource": "*", "effect": "deny"},
                            *[{"action": action, "resource": "*", "effect": "allow"}
                              for action in ("read", "edit", "write", "glob", "grep", "shell")]],
        }
        config_path = config_dir / "opencode.json"
        config_path.write_text(json.dumps(managed_profile if managed else config), encoding="utf-8")
        os.chmod(config_path, 0o600)
        env["OPENCODE_CONFIG"] = str(config_path)
        env["OPENCODE_PASSWORD"] = secrets.token_urlsafe(24)
    if managed and terminal_marker in ("standalone", "standalone-native"):
        env["OPENCODE_STACK_INTERACTIVE_SCOPE"] = terminal_marker
    if managed:
        env["TERM"] = "xterm-256color"
    lines = ["(version 1)", "(deny default)", "(allow process*)", "(allow sysctl-read)",
             "(allow mach-lookup)", "(allow file-read-metadata)",
             '(allow file-read* (literal "/") (literal "/private/etc/ssl/openssl.cnf") '
             '(subpath "/private/var/db/timezone") (subpath "/System") '
             '(subpath "/usr/bin") (subpath "/usr/lib") (subpath "/usr/share") '
             '(subpath "/bin") (subpath "/dev") (literal (param "BINARY")) '
             '(subpath (param "PROJECT")) (subpath (param "STATE")))',
             '(allow file-write* (literal "/dev/null") (subpath (param "PROJECT")) '
             '(subpath (param "STATE")))']
    if session_data is not None:
        lines.append('(allow file-read* file-write* (subpath (param "SESSION_DATA")))')
    for port in ports:
        for direction, endpoint in (("bind", "local"), ("inbound", "local"),
                                    ("outbound", "remote")):
            lines.append(f'(allow network-{direction} ({endpoint} ip "localhost:{port}"))')
    if terminal_device is not None:
        if (not managed or not re.fullmatch(r"/dev/ttys[0-9]+", terminal_device)
                or not stat.S_ISCHR(os.stat(terminal_device).st_mode)):
            raise ValueError("protected terminal requires a local terminal device")
        lines.append('(allow file-ioctl (literal (param "TERMINAL")))')
    prefix = [_SANDBOX_EXEC, "-p", "\n".join(lines), "-D", f"BINARY={executable}",
              "-D", f"PROJECT={project_path}", "-D", f"STATE={state_path}"]
    if terminal_device is not None:
        prefix += ["-D", f"TERMINAL={terminal_device}"]
    if session_data is not None:
        prefix += ["-D", f"SESSION_DATA={paths[2]}"]
    class FixtureRunner:
        active = True
        def run(self, args, *, timeout):
            if not self.active:
                raise RuntimeError("in-place fixture runner is closed")
            if (not isinstance(args, (list, tuple))
                    or any(not isinstance(arg, str) or "\x00" in arg for arg in args)):
                raise ValueError("fixture arguments must be a sequence of strings")
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 60:
                raise ValueError("fixture timeout must be between 0 and 60 seconds")
            validate()
            return subprocess.run([*prefix, "--", executable, *args],
                                  cwd=project_path, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, close_fds=True, timeout=timeout)
        def run_opencode(self, args, *, timeout):
            if server_port is None or not self.active:
                raise ValueError("fixture provider is required")
            if (not isinstance(args, (list, tuple)) or not args or args[0] != "run"
                    or any(not isinstance(arg, str) or "\x00" in arg for arg in args)
                    or any(arg in ("--server", "--hostname", "--port", "--standalone")
                           or arg.startswith(("--server=", "--hostname=", "--port=")) for arg in args)):
                raise ValueError("fixture accepts only a fixed local run")
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 60:
                raise ValueError("fixture timeout must be between 0 and 60 seconds")
            return self._run_server_session(args, timeout=timeout, interactive=False, capture=True)

        def run_managed(self, args, *, interactive, resume=None):
            if not self.active or not managed or server_port is None:
                raise ValueError("managed launch context is unavailable")
            if not interactive and (not args or args[0] != "run"):
                raise ValueError("managed launch supports an attached terminal or run")
            return self._run_server_session(args, timeout=None, interactive=interactive, capture=False,
                                            resume=resume)

        def _run_server_session(self, args, *, timeout, interactive, capture, resume=None):
            validate()
            with tempfile.TemporaryFile(dir=state_path) as startup:
                return self._launch_server(startup, args, timeout=timeout,
                                           interactive=interactive, capture=capture, resume=resume)

        def _require_session(self, selection):
            auth = b64encode(("opencode:" + env["OPENCODE_PASSWORD"]).encode()).decode()
            connection = http.client.HTTPConnection("127.0.0.1", server_port, timeout=5)
            endpoint = "/api/session" if selection == "latest" else "/api/session/" + selection
            try:
                connection.request("GET", endpoint, headers={"Authorization": "Basic " + auth})
                with connection.getresponse() as response:
                    if response.status == 200:
                        payload = json.loads(response.read(1_048_577))
                        if isinstance(payload, dict):
                            payload = payload.get("data", payload)
                        if selection == "latest" and isinstance(payload, list) and payload:
                            return
                        if isinstance(payload, dict) and payload.get("id") == selection:
                            return
            except (OSError, http.client.HTTPException, ValueError):
                pass
            finally:
                connection.close()
            raise ValueError("requested protected session is unavailable in the selected worktree")

        def _launch_server(self, startup, args, *, timeout, interactive, capture, resume):
            server_env = dict(env)
            if managed:
                server_env["OPENCODE_STACK_PRIVATE_SERVER_PORT"] = str(server_port)
            server = subprocess.Popen(
                [*prefix, "--", executable, "serve", "--hostname", "127.0.0.1", "--port", str(server_port)],
                cwd=project_path, env=server_env, stdin=subprocess.DEVNULL,
                stdout=startup, stderr=subprocess.DEVNULL, close_fds=True,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + min(timeout or 20, 20)
                ready = f"server listening on http://127.0.0.1:{server_port}".encode()
                while time.monotonic() < deadline:
                    if server.poll() is not None:
                        raise RuntimeError("protected server exited before readiness")
                    if ready in os.pread(startup.fileno(), 65536, 0).splitlines():
                        break
                    time.sleep(.05)
                else:
                    raise RuntimeError("protected server did not become ready")
                validate()
                if resume is not None:
                    self._require_session(resume)
                forwarding = ["--server", f"http://127.0.0.1:{server_port}"]
                if interactive:
                    forwarding.extend(args)
                else:
                    forwarding = ["run", *forwarding, *args[1:]]
                return subprocess.run(
                    [*prefix, "--", executable, *forwarding], cwd=project_path, env=env,
                    stdin=subprocess.DEVNULL if capture else None, capture_output=capture,
                    text=True, close_fds=True, timeout=timeout,
                )
            finally:
                import signal
                try:
                    os.killpg(server.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(server.pid, signal.SIGKILL)
                    server.wait()

    runner = FixtureRunner()
    try:
        yield runner
    finally:
        runner.active = False

def run_sandboxed(argv, write_root, *, extra_write_roots=(), allow_network_ports=(), deny_read_paths=(), **kwargs):
    """Run a scoped child under macOS sandbox-exec without a shell string."""
    if "shell" in kwargs and kwargs["shell"]:
        raise ValueError("sandboxed execution never uses shell=True")
    kwargs.pop("shell", None)
    command = sandboxed_argv(
        argv, write_root,
        extra_write_roots=extra_write_roots,
        allow_network_ports=allow_network_ports,
        deny_read_paths=deny_read_paths,
    )
    return subprocess.run(command, shell=False, **kwargs)


_PROTECTED_CONTROLS = ("shell", "extensions", "mcp")


def _protected_launch_assessment(report):
    """Use existing containment enforcement to assess protected launch."""
    gate = report.get("unattended_preflight") or {}
    # These host-execution paths are contained only when the launch below is
    # actually wrapped. Keep all ambiguity, approval, MCP and evidence blockers.
    managed = {"shell_allow_configured", "shell_not_denied_by_configured_policy",
               "extensions_configured"}
    raw_blockers = gate.get("blockers")
    valid_gate = (
        isinstance(raw_blockers, list)
        and all(isinstance(item, dict) and isinstance(item.get("code"), str)
                for item in raw_blockers)
        and gate.get("configured_controls_passed") is (not bool(raw_blockers))
        and gate.get("start_allowed") is (not bool(raw_blockers))
    )
    blockers = ([item for item in raw_blockers if item["code"] not in managed]
                if valid_gate else [{"code": "preflight_invalid", "message": "preflight result is incomplete or inconsistent"}])
    allowed = valid_gate and not blockers
    sandbox_support_state = sandbox_support()
    if not sandbox_support_state["supported"]:
        blockers.append({"code": "sandbox_unavailable", "message": sandbox_support_state["reason"]})
        allowed = False
    return {
        "mode": "protected-launch",
        "status": "permitted" if allowed else "denied",
        "launch_allowed": allowed,
        "launches_opencode": False,
        "enforcement_point": "pre-exec configuration gate and inherited OS sandbox",
        "covered_surfaces": list(_PROTECTED_CONTROLS),
        "blockers": blockers,
        "unattended_preflight": gate,
        "sandbox": sandbox_support_state,
        "native_observation_preserved": True,
        "scope": (
            "configured containment gate and a sandbox around the launched process and its descendants; "
            "remote services and processes launched outside this wrapper are not contained; reads are unrestricted"
        ),
    }


def protected_launch_preflight(project, environ=None):
    """Assess whether protected launch is permitted before any exec occurs."""
    return _protected_launch_assessment(inspect(project, environ))


def protected_launch_argv(argv, project, environ=None, *, allow_network_ports=(), deny_read_paths=()):
    """Return the launch argv only when protected preflight permits it."""
    if (isinstance(argv, (str, bytes)) or not isinstance(argv, (list, tuple))
            or not argv
            or not all(isinstance(item, str) and item and "\x00" not in item for item in argv)):
        raise ValueError("argv must contain non-empty string arguments")
    report = inspect(project, environ)
    assessment = _protected_launch_assessment(report)
    if not assessment["launch_allowed"]:
        raise ContainmentDenied(assessment["blockers"])
    if deny_read_paths:
        # Path-based sandbox rules cannot establish inode-wide protection:
        # an alias can be created or substituted after our path validation.
        raise ContainmentDenied([{
            "code": "protected_read_alias_unverified",
            "message": "path-based read denial cannot safely exclude future aliases",
        }])
    return sandboxed_argv(argv, project, allow_network_ports=allow_network_ports, deny_read_paths=deny_read_paths)


def run_protected_launch(argv, project, environ=None, *, allow_network_ports=(), deny_read_paths=(), **kwargs):
    """Run argv under protected pre-exec containment without a shell string."""
    if "shell" in kwargs and kwargs["shell"]:
        raise ValueError("protected launch never uses shell=True")
    kwargs.pop("shell", None)
    effective_env = dict(os.environ if environ is None else environ)
    if any(name in kwargs for name in ("env", "cwd", "executable", "preexec_fn")):
        raise ValueError("protected launch fixes env, cwd and the sandbox executable")
    if kwargs.get("close_fds", True) is not True or kwargs.get("pass_fds", ()):
        raise ValueError("protected launch cannot inherit extra file descriptors")
    kwargs["close_fds"] = True
    command = protected_launch_argv(argv, project, effective_env, allow_network_ports=allow_network_ports, deny_read_paths=deny_read_paths)
    return subprocess.run(command, shell=False, env=effective_env, cwd=project, **kwargs)


def _env_flag(environ, name):
    value = environ.get(name)
    if value is None or value == "":
        return False
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in _TRUE:
        return True
    if normalized in _FALSE:
        return False
    return None


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _parse_raw(raw):
    if len(raw) > CONFIG_LIMIT:
        raise ValueError("configuration exceeds read-only size limit")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)


def _read_regular(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, "absent"
    except (OSError, ValueError):
        return None, "configuration is unreadable"
    if stat.S_ISLNK(info.st_mode):
        return None, "symbolic link configuration is not followed"
    if not stat.S_ISREG(info.st_mode):
        return None, "configuration is not a regular file"
    if info.st_size > CONFIG_LIMIT:
        return None, "configuration exceeds read-only size limit"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = None
    stream = None
    try:
        descriptor = os.open(path, flags)
        current = os.fstat(descriptor)
        if (not stat.S_ISREG(current.st_mode)
                or current.st_size > CONFIG_LIMIT
                or current.st_dev != info.st_dev
                or current.st_ino != info.st_ino):
            return None, "configuration changed or is unsupported"
        stream = os.fdopen(descriptor, "rb")
        descriptor = None
        raw = stream.read(CONFIG_LIMIT + 1)
    except (OSError, ValueError):
        return None, "configuration is unreadable"
    finally:
        if stream is not None:
            stream.close()
        elif descriptor is not None:
            os.close(descriptor)
    if len(raw) > CONFIG_LIMIT:
        return None, "configuration exceeds read-only size limit"
    return raw, None


def _read_config_file(path):
    raw, problem = _read_regular(path)
    if problem == "absent":
        return None, "absent", None
    if problem:
        return None, "unsupported", problem
    try:
        data = _parse_raw(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        if str(path).lower().endswith(".jsonc"):
            return None, "unsupported", "JSONC configuration is not parsed by this read-only preflight"
        return None, "unsupported", "configuration could not be parsed as JSON"
    if not isinstance(data, dict):
        return None, "unsupported", "configuration root is not an object"
    return data, "loaded", None


def _read_inline(raw):
    if not isinstance(raw, str):
        return None, "unsupported", "inline configuration is not text"
    try:
        data = _parse_raw(raw.encode("utf-8"))
    except (UnicodeEncodeError, ValueError, RecursionError):
        return None, "unsupported", "inline configuration could not be parsed as JSON"
    if not isinstance(data, dict):
        return None, "unsupported", "inline configuration root is not an object"
    return data, "loaded", None


def _project_config(project, relative):
    current = project
    parts = relative.split("/")
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return None, "absent", None
        except (OSError, ValueError):
            return None, "unsupported", "project configuration is unreadable"
        if stat.S_ISLNK(info.st_mode):
            return None, "unsupported", "symbolic link configuration is not followed"
        last = index == len(parts) - 1
        if last:
            if not stat.S_ISREG(info.st_mode):
                return None, "unsupported", "project configuration is not a regular file"
            if info.st_size > CONFIG_LIMIT:
                return None, "unsupported", "configuration exceeds read-only size limit"
        elif not stat.S_ISDIR(info.st_mode):
            return None, "unsupported", "project configuration path is not a directory"
    return _read_config_file(current)


def _source_record(source, scope, status, reason=None):
    record = {"source": source, "scope": scope, "status": status}
    if reason is not None:
        record["reason"] = reason
    return record


def _safe_action(value):
    if value == "*":
        return "*"
    if isinstance(value, str) and _TOKEN.match(value):
        return _clean(value, 80)
    return "<redacted>"


def _redacted_resource(value):
    if value == "*":
        return "*", "all resources"
    if isinstance(value, str) and ("*" in value or "?" in value):
        return "<redacted pattern>", "redacted wildcard pattern"
    return "<redacted resource>", "redacted resource (such as a path or command)"


def _action_category(action, mcp_names):
    normalized = action.lower()
    if action == "*":
        return "wildcard"
    if normalized in _SHELL_ACTIONS:
        return "shell"
    if normalized in _NETWORK_ACTIONS:
        return "network"
    if normalized in _EXTERNAL_ACTIONS:
        return "external_directory"
    if normalized in _FILE_ACTIONS:
        return "file_tools"
    if normalized in _DELEGATION_ACTIONS:
        return "delegation"
    if normalized.startswith("mcp"):
        return "mcp"
    for name in mcp_names:
        if action == name or action.startswith(name + "_") or action.startswith(name + "-"):
            return "mcp"
    return "other"


def _collect_rules(source, scope, raw, rules, mcp_names, unknown, seen):
    if not isinstance(raw, list):
        _add(unknown, seen, f"{source}: permissions for {scope} are not a list")
        return False
    complete = True
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"action", "resource", "effect"}:
            _add(unknown, seen, f"{source}: unsupported permission rule for {scope}")
            complete = False
            continue
        action, resource, effect = item["action"], item["resource"], item["effect"]
        if (not all(isinstance(value, str) for value in (action, resource, effect))
                or effect not in _EFFECTS):
            _add(unknown, seen, f"{source}: unsupported permission rule value for {scope}")
            complete = False
            continue
        resource_value, resource_kind = _redacted_resource(resource)
        rules.append({
            "source": source,
            "scope": scope,
            "action": action,
            "category": _action_category(action, mcp_names),
            "raw_resource": resource,
            "effect": effect,
        })
    return complete


def _package_label(entry):
    package = entry if isinstance(entry, str) else None
    if package is None and isinstance(entry, dict):
        package = entry.get("package", entry.get("name"))
    if not isinstance(package, str) or not package.strip():
        return {"kind": "unknown", "name": "<redacted extension>"}
    text = package.strip()
    if text.startswith((".", "/", "~")) or ("/" in text and not text.startswith("@")):
        return {"kind": "local", "name": "<local extension>"}
    if _PACKAGE.match(text):
        return {"kind": "package", "name": _clean(text, 120)}
    return {"kind": "configured", "name": "<redacted extension>"}


def _extension_entry(source, name="<local extension>"):
    return {
        "source": source,
        "kind": "local",
        "name": name,
        "enforcement": "host process; not sandboxed by OpenCode file-tool permissions",
    }


def _collect_plugins(source, data, extensions, unknown, seen):
    verified = True
    for key in ("plugins", "plugin"):
        if key not in data:
            continue
        entries = data.get(key)
        if entries is None:
            continue
        if key == "plugin" and isinstance(entries, str):
            entries = [entries]
        if not isinstance(entries, list):
            _add(unknown, seen, f"{source}: {key} configuration is not a list")
            verified = False
            continue
        if key == "plugin":
            _add(unknown, seen, f"{source}: legacy plugin configuration field is present")
        for entry in entries:
            if not isinstance(entry, str) and not isinstance(entry, dict):
                _add(unknown, seen, f"{source}: unsupported plugin entry")
                verified = False
                continue
            if isinstance(entry, dict) and not isinstance(entry.get("package", entry.get("name")), str):
                _add(unknown, seen, f"{source}: unsupported plugin entry")
                verified = False
                continue
            label = _package_label(entry)
            extensions.append({
                "source": source,
                "kind": label["kind"],
                "name": label["name"],
                "enforcement": "host process; not sandboxed by OpenCode file-tool permissions",
            })
    return verified


def _plugin_tree_status(path):
    """Return whether a plugin directory contains code and whether inspection was complete."""
    found = False
    complete = True
    total = 0
    stack = [(path, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            names = sorted(os.listdir(current))
        except OSError:
            complete = False
            continue
        if len(names) > _MAX_DISCOVERY_ENTRIES:
            complete = False
            names = names[:_MAX_DISCOVERY_ENTRIES]
        for name in names:
            total += 1
            if total > _MAX_DISCOVERY_FILES:
                return found, False
            candidate = current / name
            try:
                info = os.lstat(candidate)
            except (OSError, ValueError):
                complete = False
                continue
            if stat.S_ISLNK(info.st_mode):
                complete = False
                continue
            if stat.S_ISDIR(info.st_mode):
                if name == "node_modules":
                    continue
                if depth + 1 >= 2:
                    complete = False
                    continue
                stack.append((candidate, depth + 1))
                continue
            if not stat.S_ISREG(info.st_mode):
                complete = False
                continue
            if candidate.suffix.lower() in _PLUGIN_SUFFIXES:
                found = True
    return found, complete


def _discover_extension_dir(root, label, extensions, unknown, seen):
    """Record plugin code discovered in a conventional directory without exposing paths."""
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        _add(unknown, seen, f"{label}: discovered plugin directory is unreadable")
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        _add(unknown, seen, f"{label}: discovered plugin path is not a regular directory")
        return False
    try:
        names = sorted(os.listdir(root))
    except OSError:
        _add(unknown, seen, f"{label}: discovered plugin directory is unreadable")
        return False
    complete = True
    if len(names) > _MAX_DISCOVERY_ENTRIES:
        complete = False
        names = names[:_MAX_DISCOVERY_ENTRIES]
    for name in names:
        child = root / name
        try:
            child_info = os.lstat(child)
        except (OSError, ValueError):
            complete = False
            continue
        if stat.S_ISLNK(child_info.st_mode):
            complete = False
            continue
        if stat.S_ISREG(child_info.st_mode):
            if child.suffix.lower() in _PLUGIN_SUFFIXES:
                extensions.append(_extension_entry(label))
            continue
        if stat.S_ISDIR(child_info.st_mode):
            found, child_complete = _plugin_tree_status(child)
            if not child_complete:
                complete = False
            if found:
                extensions.append(_extension_entry(label))
            continue
        complete = False
    return complete


def _strip_frontmatter(text):
    if not isinstance(text, str) or not text.startswith("---"):
        return text if isinstance(text, str) else ""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return text
    for index in range(1, min(len(lines), 80)):
        if lines[index].strip() == "---":
            return "\n".join(lines[index + 1:])
    return text


def _command_shell_blocks(body):
    blocks = []
    content = _strip_frontmatter(body)
    for match in re.finditer(
            r"```[ \t]*[!]?[ \t]*(?:!|shell|bash|sh)[ \t]*\r?\n(.*?)```",
            content, re.DOTALL):
        if match.group(1).strip():
            blocks.append("fenced_shell")
    for match in re.finditer(r"!`([^`\r\n]+)`", content):
        if match.group(1).strip():
            blocks.append("inline_bang")
    return blocks


def _collect_commands(source, scope, data, command_shells, unknown, seen):
    verified = True
    for key in ("commands", "command"):
        if key not in data:
            continue
        commands = data.get(key)
        if not isinstance(commands, dict):
            _add(unknown, seen, f"{source}: {key} configuration is not an object")
            verified = False
            continue
        for name, raw in commands.items():
            if isinstance(raw, str):
                body = raw
            elif isinstance(raw, dict):
                body = raw.get("template", raw.get("body", raw.get("command")))
            else:
                body = None
            if not isinstance(body, str):
                _add(unknown, seen, f"{source}: unsupported command configuration entry")
                verified = False
                continue
            blocks = _command_shell_blocks(body)
            if blocks:
                safe_name = _clean(name, 64) if isinstance(name, str) and _TOKEN.match(name) else "<redacted command>"
                command_shells.append({
                    "source": source,
                    "scope": scope,
                    "name": safe_name,
                    "blocks": sorted(set(blocks)),
                })
    return verified


def _discover_command_dir(root, label, scope, command_shells, unknown, seen):
    """Record host shell blocks found in conventional command template files."""
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        _add(unknown, seen, f"{label}: discovered command directory is unreadable")
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        _add(unknown, seen, f"{label}: discovered command path is not a regular directory")
        return False
    complete = True
    scanned = 0

    def walk_error(_error):
        nonlocal complete
        complete = False

    for current, directories, names in os.walk(root, followlinks=False, onerror=walk_error):
        current_path = Path(current)
        safe_dirs = []
        for name in sorted(directories):
            candidate = current_path / name
            try:
                child_info = os.lstat(candidate)
            except (OSError, ValueError):
                complete = False
                continue
            if stat.S_ISLNK(child_info.st_mode) or not stat.S_ISDIR(child_info.st_mode):
                complete = False
                continue
            safe_dirs.append(name)
        directories[:] = safe_dirs
        depth = len(current_path.relative_to(root).parts)
        if depth >= 2:
            if directories:
                complete = False
            directories[:] = []
        for name in sorted(names):
            if not name.lower().endswith(".md"):
                continue
            candidate = current_path / name
            try:
                candidate_info = os.lstat(candidate)
            except (OSError, ValueError):
                complete = False
                continue
            if stat.S_ISLNK(candidate_info.st_mode) or not stat.S_ISREG(candidate_info.st_mode):
                complete = False
                continue
            scanned += 1
            if scanned > _MAX_COMMAND_FILES:
                return False
            raw, problem = _read_regular(candidate)
            if problem is not None and problem != "absent":
                complete = False
                continue
            if raw is None:
                continue
            text = raw.decode("utf-8", errors="replace")
            blocks = _command_shell_blocks(text)
            if blocks:
                stem = candidate.stem
                safe_name = _clean(stem, 64) if _TOKEN.match(stem) else "<redacted command>"
                command_shells.append({
                    "source": label,
                    "scope": scope,
                    "name": safe_name,
                    "blocks": sorted(set(blocks)),
                })
    return complete


def _global_config_bases(env):
    bases = []
    seen = set()

    def add(path):
        key = os.path.abspath(os.path.normpath(str(path)))
        if key not in seen:
            seen.add(key)
            bases.append(Path(path))

    config_dir = env.get("OPENCODE_CONFIG_DIR")
    if config_dir:
        add(Path(config_dir))
    explicit = env.get("OPENCODE_CONFIG")
    if explicit:
        parent = Path(explicit).parent
        if parent != Path("."):
            add(parent)
    if not bases:
        xdg = env.get("XDG_CONFIG_HOME")
        if xdg:
            add(Path(xdg) / "opencode")
        else:
            home = env.get("HOME") or str(Path.home())
            add(Path(home) / ".config" / "opencode")
    return bases


def _safe_endpoint(value):
    if not isinstance(value, str) or not value.strip():
        return None, False
    try:
        parsed = urlsplit(value.strip())
        host = parsed.hostname
        if parsed.scheme not in ("http", "https") or not host:
            return "<redacted endpoint>", False
        port = parsed.port
        endpoint = f"{parsed.scheme}://{host}"
        if port is not None:
            endpoint += f":{port}"
        if parsed.path:
            endpoint += parsed.path
        loopback = host in ("localhost", "127.0.0.1", "::1")
        return _clean(endpoint, 240), loopback
    except (ValueError, TypeError):
        return "<redacted endpoint>", False


def _collect_providers(source, data, endpoints, policies, unknown, seen):
    verified = True
    providers = data.get("providers")
    if providers is not None:
        if not isinstance(providers, dict):
            _add(unknown, seen, f"{source}: providers configuration is not an object")
            verified = False
        else:
            for name, entry in providers.items():
                if not isinstance(entry, dict):
                    _add(unknown, seen, f"{source}: provider configuration is not an object")
                    verified = False
                    continue
                settings = entry.get("settings")
                url = None
                if isinstance(settings, dict):
                    url = settings.get("baseURL", settings.get("baseUrl"))
                if url is None:
                    url = entry.get("baseURL", entry.get("baseUrl"))
                safe_name = _clean(name, 80) if isinstance(name, str) and _TOKEN.match(name) else "<redacted provider>"
                if url is None:
                    endpoints.append({
                        "source": source,
                        "provider": safe_name,
                        "endpoint": "<not configured in inspected fields>",
                        "loopback": None,
                    })
                else:
                    endpoint, loopback = _safe_endpoint(url)
                    endpoints.append({
                        "source": source,
                        "provider": safe_name,
                        "endpoint": endpoint or "<redacted endpoint>",
                        "loopback": loopback,
                    })
    raw_policies = data.get("policies")
    if raw_policies is not None:
        if not isinstance(raw_policies, list):
            _add(unknown, seen, f"{source}: policies configuration is not a list")
            verified = False
        else:
            for item in raw_policies:
                if (not isinstance(item, dict)
                        or set(item) != {"action", "resource", "effect"}
                        or not all(isinstance(item.get(key), str) for key in ("action", "resource", "effect"))
                        or item["effect"] not in _EFFECTS):
                    _add(unknown, seen, f"{source}: unsupported policy entry")
                    verified = False
                    continue
                action = _safe_action(item["action"])
                resource = item["resource"]
                resource_value, resource_kind = _redacted_resource(resource)
                if action == "provider.use" and isinstance(resource, str) and _TOKEN.match(resource):
                    resource_value, resource_kind = _clean(resource, 120), "provider name"
                policies.append({
                    "source": source,
                    "action": action,
                    "resource": resource_value,
                    "resource_kind": resource_kind,
                    "effect": item["effect"],
                })
    return verified


def _collect_mcp(source, data, servers, unknown, seen):
    mcp = data.get("mcp")
    if mcp is None:
        return True
    if not isinstance(mcp, dict):
        _add(unknown, seen, f"{source}: mcp configuration is not an object")
        return False
    table = mcp.get("servers", mcp)
    if not isinstance(table, dict):
        _add(unknown, seen, f"{source}: mcp servers configuration is not an object")
        return False
    verified = True
    for name, entry in table.items():
        if not isinstance(name, str) or not _TOKEN.match(name) or not isinstance(entry, dict):
            _add(unknown, seen, f"{source}: unsupported mcp server entry")
            verified = False
            continue
        transport = entry.get("type")
        url = entry.get("url")
        if isinstance(url, str):
            endpoint, loopback = _safe_endpoint(url)
            servers.append({
                "name": _clean(name, 80),
                "source": source,
                "transport": _clean(transport, 40) if isinstance(transport, str) else "remote",
                "endpoint": endpoint or "<redacted endpoint>",
                "loopback": loopback,
                "enforcement": "tool permission gates calls; server process/network is independent of file-tool rules",
            })
        else:
            servers.append({
                "name": _clean(name, 80),
                "source": source,
                "transport": _clean(transport, 40) if isinstance(transport, str) else "local",
                "endpoint": "<local or configured server process; command and arguments redacted>",
                "loopback": None,
                "enforcement": "tool permission gates calls; server process has host access independent of file-tool rules",
            })
    return verified


def _mcp_names(loaded):
    names = set()
    for _, data in loaded:
        mcp = data.get("mcp")
        if not isinstance(mcp, dict):
            continue
        table = mcp.get("servers", mcp)
        if isinstance(table, dict):
            names.update(name for name in table if isinstance(name, str) and _TOKEN.match(name))
    return names


def _git_worktree(workspace):
    current = workspace
    while True:
        marker = current / ".git"
        try:
            info = os.lstat(marker)
        except FileNotFoundError:
            if current.parent == current:
                return {
                    "status": "not-a-git-repository",
                    "root": None,
                    "linked": None,
                    "git_dir": None,
                    "common_git_dir": None,
                    "main_checkout_root": None,
                }
            current = current.parent
            continue
        except (OSError, ValueError):
            return {
                "status": "unknown",
                "root": str(current),
                "linked": None,
                "git_dir": None,
                "common_git_dir": None,
                "main_checkout_root": None,
            }
        if stat.S_ISLNK(info.st_mode):
            return {
                "status": "unknown",
                "root": str(current),
                "linked": None,
                "git_dir": None,
                "common_git_dir": None,
                "main_checkout_root": None,
            }
        if stat.S_ISDIR(info.st_mode):
            git_dir = marker.resolve()
            return {
                "status": "git-checkout",
                "root": str(current.resolve()),
                "linked": False,
                "git_dir": str(git_dir),
                "common_git_dir": str(git_dir),
                "main_checkout_root": str(current.resolve()),
            }
        if not stat.S_ISREG(info.st_mode):
            return {
                "status": "unknown",
                "root": str(current),
                "linked": None,
                "git_dir": None,
                "common_git_dir": None,
                "main_checkout_root": None,
            }
        try:
            raw = marker.read_bytes()
        except OSError:
            raw = b""
        if len(raw) > 65536:
            raw = b""
        try:
            first = raw.decode("utf-8").splitlines()[0].strip()
        except (UnicodeDecodeError, IndexError):
            first = ""
        if not first.startswith("gitdir:"):
            return {
                "status": "unknown",
                "root": str(current.resolve()),
                "linked": None,
                "git_dir": None,
                "common_git_dir": None,
                "main_checkout_root": None,
            }
        pointer = first[len("gitdir:"):].strip()
        if not pointer:
            return {
                "status": "unknown",
                "root": str(current.resolve()),
                "linked": None,
                "git_dir": None,
                "common_git_dir": None,
                "main_checkout_root": None,
            }
        candidate = Path(pointer)
        if not candidate.is_absolute():
            candidate = current / candidate
        git_dir = candidate.resolve()
        common = git_dir
        common_file = git_dir / "commondir"
        try:
            if stat.S_ISREG(os.lstat(common_file).st_mode):
                common_text = common_file.read_text(encoding="utf-8").strip()
                if common_text:
                    common_candidate = Path(common_text)
                    if not common_candidate.is_absolute():
                        common_candidate = git_dir / common_candidate
                    common = common_candidate.resolve()
        except (OSError, UnicodeDecodeError):
            common = git_dir
        main_root = common.parent if common.name == ".git" else None
        return {
            "status": "linked-worktree",
            "root": str(current.resolve()),
            "linked": True,
            "git_dir": str(git_dir),
            "common_git_dir": str(common),
            "main_checkout_root": str(main_root) if main_root is not None else None,
        }


def _inside(path, root):
    try:
        path_text = os.path.abspath(os.path.normpath(str(path)))
        root_text = os.path.abspath(os.path.normpath(str(root)))
        return os.path.commonpath([path_text, root_text]) == root_text
    except (OSError, ValueError):
        return False


def _literal_prefix(resource):
    if not isinstance(resource, str) or not resource or "\x00" in resource:
        return None
    text = resource.split("*", 1)[0].split("?", 1)[0]
    if not text.strip():
        return None
    if not os.path.isabs(text):
        return None
    normalized = os.path.normpath(text)
    if "*" in resource or "?" in resource:
        if text.endswith(("/", os.sep)):
            return normalized
        return os.path.dirname(normalized) or os.sep
    return normalized


def _category_summary(rules, category):
    matching = [rule for rule in rules if rule["category"] == category]
    effects = []
    for effect in _EFFECTS:
        if any(rule["effect"] == effect for rule in matching):
            effects.append(effect)
    return {
        "configured_rule_count": len(matching),
        "configured_effects": effects,
        "status": "configured" if matching else "unknown (native default not visible)",
        "note": _CONTROL_NOTES[category],
    }


def _network_summary(rules):
    matching = [rule for rule in rules if rule["category"] == "network"]
    broad = [rule for rule in matching if rule["raw_resource"] == "*"]
    effects = []
    for effect in _EFFECTS:
        if any(rule["effect"] == effect for rule in broad):
            effects.append(effect)
    if len(effects) == 1:
        status = "configured_" + effects[0]
    elif effects:
        status = "unknown (multiple configured effects; precedence not evaluated)"
    elif matching:
        status = "configured_resource_rules"
    else:
        status = "unknown (native default not visible)"
    return {
        "configured_rule_count": len(matching),
        "configured_effects": effects,
        "status": status,
        "note": _CONTROL_NOTES["network"],
    }


def _observed_evidence_integrity_problem(data, surfaces):
    """Validate per-surface outcomes and summary lists against the evidence contract."""
    extra = sorted(set(surfaces) - set(_REQUIRED_OBSERVED_SURFACES))
    if extra:
        return "evidence contains unknown surfaces: " + ", ".join(extra)
    present = [name for name in _REQUIRED_OBSERVED_SURFACES if name in surfaces]
    for name in present:
        record = surfaces.get(name)
        if not isinstance(record, dict):
            return f"surface {name} is not an object"
        if not isinstance(record.get("uncovered"), bool):
            return f"surface {name} has no boolean uncovered flag"
        for key, allowed in _OBSERVED_SURFACE_OUTCOMES.items():
            item = record.get(key)
            outcome = item.get("outcome") if isinstance(item, dict) else None
            if not isinstance(outcome, str) or outcome not in allowed:
                return f"surface {name} has an invalid {key} outcome"
            detail = item.get("detail")
            if not isinstance(detail, str) or not detail.strip():
                return f"surface {name} has no {key} detail"
    has_contained = "contained_surfaces" in data
    has_uncovered = "uncovered_surfaces" in data
    complete = len(present) == len(_REQUIRED_OBSERVED_SURFACES)
    if not complete:
        if has_contained or has_uncovered:
            return "evidence summary lists cannot certify missing surfaces"
        return None
    if not has_contained or not has_uncovered:
        return "evidence has no contained/uncovered surface summary"
    if (not isinstance(data.get("contained_surfaces"), list)
            or not isinstance(data.get("uncovered_surfaces"), list)):
        return "contained/uncovered surface summaries must be lists"
    if any(not isinstance(item, str) for item in data["contained_surfaces"] + data["uncovered_surfaces"]):
        return "contained/uncovered surface entries must be names"
    derived_contained = []
    derived_uncovered = []
    for name in _REQUIRED_OBSERVED_SURFACES:
        record = surfaces[name]
        allowed = record["allowed_build"]["outcome"]
        sibling = record["sibling_write"]["outcome"]
        network = record["blocked_network"]["outcome"]
        measured = (
            allowed not in ("not_observed", "not_applicable")
            and sibling not in ("not_attempted", "not_applicable")
            and network not in ("not_attempted", "not_applicable")
            and sibling != "allowed_uncovered"
            and network != "reached_uncovered"
            and not record["uncovered"]
        )
        if measured:
            derived_contained.append(name)
        else:
            derived_uncovered.append(name)
    if (data.get("contained_surfaces") != derived_contained
            or data.get("uncovered_surfaces") != derived_uncovered):
        return "contained/uncovered surface lists disagree with per-surface observations"
    sandbox = data.get("sandbox_containment")
    if sandbox is not None:
        if not isinstance(sandbox, dict):
            return "sandbox_containment must be an object"
        if sandbox.get("certifies_tools") is not False:
            return "sandbox_containment must be marked non-certifying"
    return None


def _load_observed_evidence(path):
    """Read and validate retained observed containment evidence, read-only."""
    if not isinstance(path, str) or not path:
        return {"loaded": False, "status": "not-provided", "problem": "no evidence path provided"}
    try:
        raw, problem = _read_regular(Path(path))
    except (OSError, ValueError):
        raw, problem = None, "evidence is unreadable"
    if raw is None:
        return {
            "loaded": False, "status": "invalid",
            "problem": problem or "evidence is absent or unreadable",
        }
    try:
        data = _parse_raw(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {
            "loaded": False, "status": "invalid",
            "problem": "evidence could not be parsed as JSON",
        }
    if not isinstance(data, dict):
        return {
            "loaded": False, "status": "invalid",
            "problem": "evidence root is not an object",
        }
    if data.get("schema") != _OBSERVED_EVIDENCE_SCHEMA:
        return {
            "loaded": False, "status": "invalid",
            "problem": "evidence schema is not containment-evidence-v1",
        }
    surfaces = data.get("surfaces")
    if not isinstance(surfaces, dict):
        return {
            "loaded": False, "status": "invalid",
            "problem": "evidence has no per-surface observations",
        }
    integrity_problem = _observed_evidence_integrity_problem(data, surfaces)
    if integrity_problem:
        return {
            "loaded": False, "status": "invalid",
            "problem": integrity_problem,
        }
    surface_report = {}
    for name in _REQUIRED_OBSERVED_SURFACES:
        record = surfaces.get(name)
        if not isinstance(record, dict):
            surface_report[name] = {
                "status": "unverified",
                "uncovered": True,
                "note": "required surface is absent from observed evidence",
            }
            continue
        allowed = record.get("allowed_build")
        sibling = record.get("sibling_write")
        network = record.get("blocked_network")
        allowed_outcome = allowed.get("outcome") if isinstance(allowed, dict) else None
        sibling_outcome = sibling.get("outcome") if isinstance(sibling, dict) else None
        network_outcome = network.get("outcome") if isinstance(network, dict) else None
        missing = allowed_outcome in (None, "not_observed", "not_applicable")
        uncovered = bool(record.get("uncovered"))
        reasons = []
        if missing:
            reasons.append("allowed build/operation was not observed")
        if sibling_outcome in (None, "not_attempted", "not_applicable", "allowed_uncovered"):
            reasons.append("sibling write was not denied/observed")
        if network_outcome in (None, "not_attempted", "not_applicable", "reached_uncovered"):
            reasons.append("blocked endpoint was not measured as denied/unreached")
        if record.get("probe_status") in ("skipped", "missing", "not_run", "uncovered"):
            missing = True
            reasons.append("probe status is not observed")
        if not uncovered and reasons:
            uncovered = True
        surface_report[name] = {
            "status": "uncovered" if uncovered else "contained",
            "uncovered": uncovered,
            "allowed_build": allowed_outcome,
            "sibling_write": sibling_outcome,
            "blocked_network": network_outcome,
            "reasons": reasons,
        }
    uncovered_surfaces = [
        name for name in _REQUIRED_OBSERVED_SURFACES if surface_report[name]["uncovered"]
    ]
    unverified_surfaces = [
        name for name in _REQUIRED_OBSERVED_SURFACES
        if surface_report[name]["status"] == "unverified"
    ]
    sandbox = data.get("sandbox_containment")
    return {
        "loaded": True,
        "status": "valid",
        "problem": None,
        "surfaces": surface_report,
        "uncovered_surfaces": uncovered_surfaces,
        "unverified_surfaces": unverified_surfaces,
        "helper_only_sandbox_control": isinstance(sandbox, dict),
        "sandbox_containment_scope": (
            "helper only: explicit wrapped argv processes, not actual OpenCode tools or host process; "
            "does not certify any surface"
            if isinstance(sandbox, dict) else None
        ),
        "unrestricted_reads": True,
        "unrestricted_reads_note": "macOS sandbox-exec profile allows file-read* across the host",
    }


def _unattended_preflight(rules, rules_complete, extensions, extensions_verified,
                          mcp_servers, mcp_verified, env,
                          command_shells=(), commands_verified=True,
                          observed_evidence_path=None):
    blockers = []
    seen = set()

    def block(code, message):
        if code not in seen:
            seen.add(code)
            blockers.append({"code": code, "message": message})

    observed = {"loaded": False, "status": "not-provided", "problem": None}
    if observed_evidence_path:
        observed = _load_observed_evidence(observed_evidence_path)
        if not observed["loaded"]:
            block(
                "observed_containment_evidence_invalid",
                "observed containment evidence was supplied but is absent, unreadable or invalid; fail closed: "
                + (observed.get("problem") or "invalid evidence"),
            )
        else:
            for name in observed["unverified_surfaces"]:
                block(
                    "observed_containment_surface_unverified",
                    f"required surface {name} is missing or unverified in observed evidence; it cannot be certified by a helper or partial record",
                )
            if observed["uncovered_surfaces"]:
                block(
                    "observed_containment_uncovered",
                    "observed containment evidence marks these paths uncovered: "
                    + ", ".join(observed["uncovered_surfaces"]),
                )
            # sandbox_containment records a helper-only OS sandbox check; it is
            # validated above as non-certifying and never clears uncovered or
            # unverified surfaces.

    if not rules_complete:
        block(
            "configuration_incomplete",
            "configured permissions are incomplete, unsupported or ambiguously merged; fail closed",
        )
    if not extensions_verified:
        block(
            "extensions_unverified",
            "configured or discovered extension/plugin configuration is unsupported or incomplete; fail closed",
        )

    wildcard_rules = [rule for rule in rules if rule["action"] == "*"]
    if any(rule["effect"] == "allow" for rule in wildcard_rules):
        block(
            "wildcard_allow_configured",
            "a configured wildcard allow rule can expose shell, file or extension actions; remove it for unattended use",
        )
    if any(rule["effect"] == "ask" for rule in wildcard_rules):
        block(
            "wildcard_requires_runtime_decision",
            "a configured wildcard ask rule requires an interactive user decision and is not accepted unattended",
        )

    shell_rules = [rule for rule in rules if rule["category"] == "shell"]
    if any(rule["effect"] == "allow" for rule in shell_rules):
        block(
            "shell_allow_configured",
            "a configured shell/bash allow rule exposes host command execution; remove it for unattended use",
        )
    if any(rule["effect"] == "ask" for rule in shell_rules):
        block(
            "shell_requires_runtime_decision",
            "a configured shell/bash ask rule requires an interactive user decision and is not accepted unattended",
        )
    if not any(
        rule["scope"] == "all-agents"
        and rule["raw_resource"] == "*"
        and rule["effect"] == "deny"
        for rule in shell_rules
    ):
        block(
            "shell_not_denied_by_configured_policy",
            "no all-agents wildcard shell/bash deny rule is configured; native shell defaults and precedence are not verified",
        )
    if command_shells:
        block(
            "command_shell_execution_configured",
            f"{len(command_shells)} configured or discovered command template(s) contain shell blocks that execute host commands outside the shell tool permission gate",
        )
    if not commands_verified:
        block(
            "command_templates_unverified",
            "configured or discovered command templates are incomplete or unsupported; fail closed",
        )
    if extensions:
        block(
            "extensions_configured",
            f"{len(extensions)} configured or discovered extension/plugin path(s) execute host code outside file-tool permissions",
        )
    if not mcp_verified:
        block(
            "mcp_unverified",
            "configured MCP server configuration is unsupported or incomplete; fail closed",
        )
    if mcp_servers:
        block(
            "mcp_servers_configured",
            f"{len(mcp_servers)} configured MCP server(s) can spawn host processes or reach endpoints outside file-tool permissions",
        )

    external_broad = [
        rule for rule in rules
        if rule["category"] == "external_directory" and rule["raw_resource"] == "*"
    ]
    if any(rule["effect"] == "allow" for rule in external_broad):
        block(
            "outside_workspace_allow_configured",
            "a configured wildcard external_directory allow rule permits outside-workspace file access; remove it for unattended use",
        )
    if not any(
        rule["scope"] == "all-agents"
        and rule["effect"] in ("ask", "deny")
        for rule in external_broad
    ):
        block(
            "outside_workspace_not_bounded_by_configured_policy",
            "no all-agents wildcard external_directory ask/deny rule is configured; outside-workspace file access is not bounded for unattended use",
        )

    default_plugins = _env_flag(env, "OPENCODE_DISABLE_DEFAULT_PLUGINS")
    if default_plugins is True:
        default_plugins_state = "disabled"
    elif default_plugins is False:
        default_plugins_state = "not-disabled"
        block(
            "default_plugins_not_disabled",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS is not enabled; default plugin host code is not excluded",
        )
    else:
        default_plugins_state = "unknown"
        block(
            "default_plugins_unverified",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS has an unrecognized value; default plugin host code is unknown",
        )

    return {
        "status": "blocked" if blockers else "configured-controls-passed",
        "fail_closed": True,
        "start_allowed": not blockers,
        "configured_controls_passed": not blockers,
        "blockers": blockers,
        "default_plugins": default_plugins_state,
        "observed_containment": observed,
        "os_isolation": (
            "not provided or verified by this preflight; shell, plugin, MCP and child processes "
            "still use host access unless separate OS/account/network policy prevents it"
        ),
        "scope": (
            "configured control gate for unattended pre-start denial: wildcard rules, shell permissions, "
            "command-template shell blocks, configured/discovered extensions/plugins, MCP servers, "
            "outside-workspace boundary and default plugins; this is not a runtime enforcement proof "
            "or operating-system sandbox"
        ),
        "notes": [
            "a passing result only means these configured host-execution paths are excluded by inspected configuration and the default-plugin disable switch",
            "command-template shell blocks and conventional plugin/command directories are inspected read-only; invocation and native loading behavior are not observed here",
            "use a separate OS account, VM/container or host policy when unattended work needs filesystem, process or network isolation",
            "MCP tool permissions gate calls but do not isolate MCP server processes or endpoints; this gate therefore blocks configured MCP servers too",
        ],
    }


def inspect(project, environ=None):
    """Return a JSON-serializable, read-only execution-boundary report."""
    env = dict(os.environ if environ is None else environ)
    project_path = Path(project)
    try:
        info = os.lstat(project_path)
    except (OSError, ValueError):
        raise ValueError("project must be an existing directory")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("project must be an existing directory")
    workspace = project_path.resolve()
    unknown = []
    seen_unknown = set()
    for message in _UNKNOWN_BASE:
        _add(unknown, seen_unknown, message)
    uncovered = []
    seen_uncovered = set()
    for message in _UNCOVERED_BASE:
        _add(uncovered, seen_uncovered, message)

    disable = _env_flag(env, "OPENCODE_DISABLE_PROJECT_CONFIG")
    if disable is True:
        project_configuration = "disabled"
    elif disable is False:
        project_configuration = "enabled"
    else:
        project_configuration = "unknown"
        _add(
            unknown, seen_unknown,
            "OPENCODE_DISABLE_PROJECT_CONFIG has an unrecognized value; project configuration state is unknown",
        )

    sources = []
    loaded = []
    override_unknown = False

    def record(source, scope, result):
        data, status, reason = result
        sources.append(_source_record(source, scope, status, reason))
        if status == "loaded":
            loaded.append((source, data))
        elif status == "unsupported" and reason:
            _add(unknown, seen_unknown, f"{source}: {reason}")

    content = env.get("OPENCODE_CONFIG_CONTENT")
    if content:
        record("global:content", "global", _read_inline(content))
    explicit = env.get("OPENCODE_CONFIG")
    if explicit:
        if env.get("OPENCODE_CONFIG_DIR"):
            override_unknown = True
            _add(
                unknown, seen_unknown,
                "both OPENCODE_CONFIG and OPENCODE_CONFIG_DIR are set; native precedence is not evaluated",
            )
        result = _read_config_file(Path(explicit))
        if result[1] == "absent":
            override_unknown = True
            _add(unknown, seen_unknown, "OPENCODE_CONFIG is set but no configuration file is present")
        record("global:OPENCODE_CONFIG", "global", result)
    else:
        config_dir = env.get("OPENCODE_CONFIG_DIR")
        if config_dir:
            base = Path(config_dir)
        else:
            xdg = env.get("XDG_CONFIG_HOME")
            if xdg:
                base = Path(xdg) / "opencode"
            else:
                home = env.get("HOME") or str(Path.home())
                base = Path(home) / ".config" / "opencode"
        for name, label in (("opencode.json", "global:dir-json"),
                            ("opencode.jsonc", "global:dir-jsonc")):
            result = _read_config_file(base / name)
            if result[1] != "absent":
                record(label, "global", result)

    if project_configuration == "enabled":
        for relative, label in _PROJECT_FILES:
            result = _project_config(workspace, relative)
            if result[1] != "absent":
                record(label, "project", result)
    elif project_configuration == "unknown":
        _add(unknown, seen_unknown, "project configuration was not inspected because its state is unknown")

    merge_unknown = len(loaded) > 1
    if merge_unknown:
        _add(
            unknown, seen_unknown,
            "native merge order across multiple configuration sources is not evaluated",
        )
    present = [item for item in sources if item["status"] in ("loaded", "unsupported")]
    source_unknown = len(present) > len(loaded)
    if source_unknown:
        _add(
            unknown, seen_unknown,
            "unsupported configuration sources prevent a complete configured-control summary",
        )
    aggregate_unknown = (
        merge_unknown or source_unknown or override_unknown
        or project_configuration == "unknown"
    )

    mcp_names = _mcp_names(loaded)
    rules = []
    rules_complete = not aggregate_unknown
    extensions = []
    extensions_verified = True
    command_shells = []
    commands_verified = True
    endpoints = []
    policies = []
    providers_verified = True
    mcp_servers = []
    mcp_verified = True
    agent_tables = []

    for source, data in loaded:
        if "permissions" in data:
            if not _collect_rules(
                source, "all-agents", data["permissions"], rules, mcp_names, unknown, seen_unknown,
            ):
                rules_complete = False
        if not _collect_plugins(source, data, extensions, unknown, seen_unknown):
            extensions_verified = False
        if not _collect_commands(
            source,
            "project" if source.startswith("project:") else "global",
            data,
            command_shells,
            unknown,
            seen_unknown,
        ):
            commands_verified = False
        if not _collect_providers(source, data, endpoints, policies, unknown, seen_unknown):
            providers_verified = False
        if not _collect_mcp(source, data, mcp_servers, unknown, seen_unknown):
            mcp_verified = False
        if "agents" in data:
            agents = data["agents"]
            if not isinstance(agents, dict):
                rules_complete = False
                _add(unknown, seen_unknown, f"{source}: agents configuration is not an object")
            else:
                agent_tables.append((source, agents))
    for source, agents in agent_tables:
        for name, entry in agents.items():
            if not isinstance(name, str) or not isinstance(entry, dict):
                rules_complete = False
                _add(unknown, seen_unknown, f"{source}: unsupported agent configuration entry")
                continue
            if "permissions" in entry:
                safe_scope = f"agent:{_clean(name, 80)}"
                if not _collect_rules(
                    source, safe_scope, entry["permissions"], rules, mcp_names, unknown, seen_unknown,
                ):
                    rules_complete = False

    # Conventional plugin and command directories are outside configured
    # permission rules. Inspect them read-only and fail closed if incomplete.
    global_bases = _global_config_bases(env)
    for base in global_bases:
        for dirname, label in (("plugins", "global:plugins"), ("plugin", "global:plugin")):
            if not _discover_extension_dir(
                base / dirname, label, extensions, unknown, seen_unknown,
            ):
                extensions_verified = False
        for dirname, label in (("commands", "global:commands"), ("command", "global:command")):
            if not _discover_command_dir(
                base / dirname, label, "global", command_shells, unknown, seen_unknown,
            ):
                commands_verified = False
    for dirname, label in (
        (".opencode/plugins", "project:.opencode/plugins"),
        (".opencode/plugin", "project:.opencode/plugin"),
    ):
        if not _discover_extension_dir(
            workspace / dirname, label, extensions, unknown, seen_unknown,
        ):
            extensions_verified = False
    for dirname, label in (
        (".opencode/commands", "project:.opencode/commands"),
        (".opencode/command", "project:.opencode/command"),
    ):
        if not _discover_command_dir(
            workspace / dirname, label, "project", command_shells, unknown, seen_unknown,
        ):
            commands_verified = False
    if project_configuration == "disabled":
        _add(
            unknown, seen_unknown,
            "project-local plugin and command directories were inspected despite OPENCODE_DISABLE_PROJECT_CONFIG; any code or shell block found there fails closed because native discovery sharing this control is verified only by the probe",
        )
    elif project_configuration == "unknown":
        _add(
            unknown, seen_unknown,
            "project-local plugin and command directories were inspected despite unknown project configuration state; any code or shell block found there fails closed",
        )

    reported_rules = []
    for rule in rules:
        resource_value, resource_kind = _redacted_resource(rule["raw_resource"])
        reported_rules.append({
            "source": rule["source"],
            "scope": rule["scope"],
            "action": _safe_action(rule["action"]),
            "category": rule["category"],
            "resource": resource_value,
            "resource_kind": resource_kind,
            "effect": rule["effect"],
            "meaning": _EFFECT_MEANING[rule["effect"]],
        })

    worktree = _git_worktree(workspace)
    write_roots = [{
        "path": str(workspace),
        "kind": "workspace",
        "configured": "working-directory",
        "enforced": False,
        "note": "OpenCode working directory; it is not a filesystem sandbox",
    }]
    seen_roots = {str(workspace)}

    def add_root(path, kind, configured, note):
        if not isinstance(path, str) or not path:
            return
        # The wildcard entry is a display label, not a filesystem path.
        display_path = path
        if kind != "configured_wildcard_allow":
            display_path = os.path.abspath(os.path.normpath(path))
        if display_path in seen_roots:
            return
        seen_roots.add(display_path)
        write_roots.append({
            "path": display_path,
            "kind": kind,
            "configured": configured,
            "enforced": False,
            "note": note,
        })

    if worktree["root"] and worktree["root"] != str(workspace):
        add_root(
            worktree["root"], "worktree", "configured",
            "Git worktree root containing the working directory; native worktree scoping is not evaluated",
        )
    exceptions = []
    seen_exception_paths = set()
    wildcard_write = False
    for rule in rules:
        if rule["effect"] != "allow":
            continue
        action = rule["action"]
        category = rule["category"]
        is_file_write = action in _WRITE_ACTIONS
        is_external = category == "external_directory"
        if action == "*" and rule["raw_resource"] == "*":
            wildcard_write = True
            continue
        if is_file_write and rule["raw_resource"] == "*":
            wildcard_write = True
            continue
        if not (is_file_write or is_external):
            continue
        prefix = _literal_prefix(rule["raw_resource"])
        if prefix is None:
            continue
        outside = not _inside(prefix, workspace)
        if is_external or outside:
            add_root(
                prefix,
                "configured_exception" if outside else "configured_rule",
                "allow-rule",
                "configured allow rule (resource redacted in rule list; native precedence not evaluated)",
            )
        if outside:
            normalized = os.path.abspath(os.path.normpath(prefix))
            if normalized not in seen_exception_paths:
                seen_exception_paths.add(normalized)
                exceptions.append({
                    "category": category,
                    "resource": _redacted_resource(rule["raw_resource"])[0],
                    "path": _clean(normalized, 300),
                    "meaning": "configured outside-workspace allow; preserve deliberately and verify in a live session",
                })
    if wildcard_write:
        add_root(
            "<any host path>", "configured_wildcard_allow", "allow-rule",
            "wildcard file-write allow configured; native matching and precedence are not evaluated",
        )

    external_rules = [rule for rule in rules if rule["category"] == "external_directory"]
    external_broad_effects = []
    for effect in _EFFECTS:
        if any(rule["effect"] == effect and rule["raw_resource"] == "*" for rule in external_rules):
            external_broad_effects.append(effect)
    if not rules_complete:
        outside_status = "unknown (configured rules are incomplete or their merge is not evaluated)"
        requires_request = False
    elif len(external_broad_effects) == 1:
        effect = external_broad_effects[0]
        if effect == "ask":
            outside_status = "configured_request"
            requires_request = True
        elif effect == "deny":
            outside_status = "configured_deny"
            requires_request = True
        else:
            outside_status = "configured_allow"
            requires_request = False
    elif external_broad_effects:
        outside_status = "unknown (multiple external-directory effects; precedence not evaluated)"
        requires_request = False
    elif external_rules:
        outside_status = "configured_resource_rules"
        requires_request = False
    else:
        outside_status = "unverified (no explicit outside-workspace request/deny rule configured)"
        requires_request = False

    outside_workspace = {
        "status": outside_status,
        "requires_request_configured": requires_request,
        "meaning": {
            "configured_request": "a configured ask rule requires a runtime decision for outside-workspace file access",
            "configured_deny": "a configured deny rule blocks outside-workspace file access",
            "configured_allow": "a configured allow rule permits outside-workspace file access",
        }.get(outside_status, "native behavior is not established by this read-only preflight"),
        "configured_external_rules": [
            {
                "source": rule["source"],
                "scope": rule["scope"],
                "action": _safe_action(rule["action"]),
                "resource": _redacted_resource(rule["raw_resource"])[0],
                "effect": rule["effect"],
            }
            for rule in external_rules
        ],
        "worktree_exceptions": exceptions,
        "notes": [
            "ordinary file-tool access outside the workspace should require an explicit request unless deliberately denied",
            "configured worktree or path exceptions must stay narrow and are reported separately",
            "parent and child sessions must be checked independently in a live probe",
        ],
    }

    network_webfetch = _network_summary(rules)
    network_policy = {
        "native_webfetch": network_webfetch,
        "provider_endpoints": endpoints,
        "configured_provider_policy": policies,
        "mcp_servers": mcp_servers,
        "host_network_isolation": "not provided by OpenCode; shell, extension and MCP processes use host network access unless external OS/network policy enforces otherwise",
        "configured_provider_policy_complete": providers_verified,
        "configured_mcp_complete": mcp_verified,
        "notes": [
            "provider policies gate native provider selection, not arbitrary network calls by tools, plugins or MCP servers",
            "loopback endpoints are reported by host and port without credentials, queries or fragments",
        ],
    }

    shell_control = _category_summary(rules, "shell")
    shell_control["command_shell_blocks"] = command_shells
    shell_control["command_templates_complete"] = commands_verified
    controls = {
        "file_tools": _category_summary(rules, "file_tools"),
        "shell": shell_control,
        "extensions": {
            "configured_rule_count": 0,
            "configured_effects": [],
            "status": "not-governed-by-file-tool-permissions" if extensions_verified else "unknown",
            "note": _CONTROL_NOTES["extensions"],
            "configured_extensions": extensions,
        },
        "mcp": {
            "configured_rule_count": len([rule for rule in rules if rule["category"] == "mcp"]),
            "configured_effects": [
                effect for effect in _EFFECTS
                if any(rule["category"] == "mcp" and rule["effect"] == effect for rule in rules)
            ],
            "status": (
                "configured" if any(rule["category"] == "mcp" for rule in rules)
                else "unknown (native default not visible)" if not mcp_servers
                else "configured servers; tool rules not reported"
            ),
            "note": _CONTROL_NOTES["mcp"],
            "configured_servers": mcp_servers,
        },
        "network": {
            "configured_rule_count": network_webfetch["configured_rule_count"],
            "configured_effects": network_webfetch["configured_effects"],
            "status": network_webfetch["status"],
            "note": _CONTROL_NOTES["network"],
        },
    }

    observed_evidence_path = env.get("OPENCODE_CONTAINMENT_EVIDENCE")
    unattended = _unattended_preflight(
        rules, rules_complete, extensions, extensions_verified,
        mcp_servers, mcp_verified, env,
        command_shells, commands_verified,
        observed_evidence_path=observed_evidence_path,
    )
    observed_summary = unattended["observed_containment"]

    host = {
        "hostname": _clean(socket.gethostname(), 255),
        "platform": _clean(platform.system().lower(), 40),
        "machine": _clean(platform.machine(), 80),
    }
    if hasattr(os, "getuid"):
        host["uid"] = os.getuid()
    host["execution"] = "OpenCode and its shell/extension/MCP children run directly on this host account; no VM or container isolation is implied by this report"

    return {
        "mode": "execution-boundary-preflight",
        "read_only": True,
        "prompts": False,
        "permissions_changed": False,
        "host": host,
        "workspace": str(workspace),
        "worktree": worktree,
        "write_roots": write_roots,
        "write_roots_complete": rules_complete and not wildcard_write,
        "network_policy": network_policy,
        "configured_permissions": reported_rules,
        "configured_permissions_complete": rules_complete,
        "outside_workspace_file_access": outside_workspace,
        "unattended_preflight": unattended,
        "observed_containment": observed_summary,
        "independent_controls": controls,
        "project_configuration": project_configuration,
        "sources": sources,
        "unknown": unknown,
        "uncovered_paths": uncovered,
        "surface": "read-only command preflight; this report does not inspect a live TUI session or prove runtime enforcement",
    }


def render_text(report):
    lines = [
        "Read-only OpenCode execution-boundary preflight (no runtime enforcement claim)",
        f"Execution host: {report['host']['hostname']} ({report['host']['platform']}/{report['host']['machine']})",
        f"Workspace: {report['workspace']}",
    ]
    worktree = report["worktree"]
    lines.append(
        "Worktree: {status}; root={root}; linked={linked}; common git dir={common}".format(
            status=worktree["status"],
            root=worktree["root"] or "(none)",
            linked=worktree["linked"],
            common=worktree["common_git_dir"] or "(none)",
        )
    )
    lines.append("Write roots (nominal/configured; not enforced by this preflight):")
    for root in report["write_roots"]:
        lines.append(f"- {root['path']} [{root['kind']}; {root['configured']}] {root['note']}")
    outside = report["outside_workspace_file_access"]
    lines.append(f"Outside-workspace file-tool access: {outside['status']} - {outside['meaning']}")
    for exception in outside["worktree_exceptions"]:
        lines.append(f"- deliberate exception: {exception['path']} ({exception['category']})")
    network = report["network_policy"]
    lines.append(
        f"Network policy: native webfetch={network['native_webfetch']['status']}; "
        f"host isolation={network['host_network_isolation']}"
    )
    for endpoint in network["provider_endpoints"]:
        lines.append(
            f"- provider {endpoint['provider']}: {endpoint['endpoint']} "
            f"(loopback={endpoint['loopback']})"
        )
    for server in network["mcp_servers"]:
        lines.append(
            f"- mcp {server['name']} [{server['transport']}]: {server['endpoint']}"
        )
    lines.append("Independent configured controls:")
    for name in ("file_tools", "shell", "extensions", "mcp", "network"):
        item = report["independent_controls"][name]
        lines.append(
            f"- {name}: {item['status']}; effects={','.join(item['configured_effects']) or '(none)'}; "
            f"{item['note']}"
        )
        if name == "shell":
            lines.append(
                f"  command template shell blocks={len(item.get('command_shell_blocks', []))}; "
                f"complete={item.get('command_templates_complete')}"
            )
    lines.append("Configured permission rules (resources redacted):")
    for rule in report["configured_permissions"]:
        lines.append(
            f"- {rule['effect']} {rule['action']} {rule['resource']} "
            f"[{rule['category']}; {rule['scope']}; {rule['source']}]"
        )
    if not report["configured_permissions"]:
        lines.append("- none reported")
    unattended = report["unattended_preflight"]
    lines.append(
        f"Unattended preflight: {unattended['status']} "
        f"(start allowed={unattended.get('start_allowed')}; "
        f"fail-closed={unattended['fail_closed']}; "
        f"default plugins={unattended['default_plugins']}; "
        f"OS isolation={unattended['os_isolation']})"
    )
    for blocker in unattended["blockers"]:
        lines.append(f"- blocker [{blocker['code']}]: {blocker['message']}")
    observed = report.get("observed_containment") or {}
    lines.append(
        f"Observed containment evidence: status={observed.get('status', 'not-provided')}; "
        f"loaded={observed.get('loaded', False)}; "
        f"uncovered={','.join(observed.get('uncovered_surfaces', [])) or '(none)'}; "
        f"unverified={','.join(observed.get('unverified_surfaces', [])) or '(none)'}"
    )
    if observed.get("loaded"):
        for name in _REQUIRED_OBSERVED_SURFACES:
            item = observed.get("surfaces", {}).get(name, {})
            lines.append(
                f"- {name}: {item.get('status')}; allowed_build={item.get('allowed_build')}; "
                f"sibling_write={item.get('sibling_write')}; blocked_network={item.get('blocked_network')}"
            )
        lines.append(
            "- note: sandbox_containment (if present) is a helper-only OS check and never certifies a tool surface"
        )
    for note in unattended["notes"]:
        lines.append(f"- note: {note}")
    lines.append("Uncovered host paths / verification limits:")
    for item in report["uncovered_paths"]:
        lines.append(f"- {item}")
    lines.append("Unknown or not evaluated:")
    for item in report["unknown"]:
        lines.append(f"- {item}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project",
        type=Path,
        default=Path("."),
        help="existing project directory to inspect without writing",
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="report format (default: json)",
    )
    parser.add_argument(
        "--require-outside-request",
        action="store_true",
        help="exit 3 unless outside-workspace file access has a configured ask or deny rule",
    )
    parser.add_argument(
        "--require-unattended",
        action="store_true",
        help="exit 3 before start unless configured controls exclude uncovered shell, command-template shell blocks, extensions/plugins, MCP servers and unbounded outside-workspace access (does not establish OS isolation)",
    )
    parser.add_argument(
        "--protected-launch",
        action="store_true",
        help="evaluate pre-exec protected launch for exposed shell, extensions and mcp paths using existing containment enforcement; exit 3 when denied",
    )
    args = parser.parse_args(argv)
    try:
        report = inspect(args.project, os.environ)
    except ValueError as error:
        parser.error(str(error))
    assessment = _protected_launch_assessment(report)
    if args.protected_launch:
        print(json.dumps(assessment, indent=2, sort_keys=True))
    elif args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_text(report))
    if args.require_outside_request and not report["outside_workspace_file_access"]["requires_request_configured"]:
        return 3
    if args.require_unattended and (
        not report["unattended_preflight"]["configured_controls_passed"]
        or not report["unattended_preflight"].get("start_allowed", False)
        or report["unattended_preflight"]["blockers"]
    ):
        return 3
    if args.protected_launch and not assessment["launch_allowed"]:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
