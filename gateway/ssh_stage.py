#!/usr/bin/env python3
"""Preview and stage an approved file set on a remote host over SSH.

This is a narrow staging adapter: it authenticates with an explicit SSH
destination and the user's existing agent, previews remote state before any
write, uploads only explicitly approved files, verifies every checksum, and
never activates, restarts or replaces a running release.
"""

import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys

# Running the CLI must not create bytecode caches in a checkout.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

import install_plan
from managed_jobs import absolute_directory, directory, file_at

SCHEMA_VERSION = 1
MAX_FILES = 128
MAX_FILE_BYTES = 10_000_000
MAX_TOTAL_BYTES = 64_000_000
FREE_SPACE_MARGIN = 4 * 1024 * 1024
MANIFEST_NAME = ".ssh-stage-manifest.json"
REVISION_DOMAIN = b"opencode-stack-ssh-stage-v1\n"
DESTINATION = re.compile(
    r"(?:[A-Za-z0-9._-]+@)?(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|"
    r"\[[0-9A-Fa-f:]+\])"
)
REVISION = re.compile(r"[0-9a-f]{64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
EXCLUDED_SEGMENTS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".ssh",
        ".gnupg",
        ".aws",
        ".config",
        ".local",
        ".opencode",
        ".docker",
        ".kube",
        ".npm",
        "keychains",
        "launchagents",
        "sessions",
        "session",
        "credentials",
        "repositories",
        "repos",
    }
)
EXCLUDED_BASENAMES = frozenset(
    {
        ".env",
        ".envrc",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        ".htpasswd",
        "known_hosts",
        "authorized_keys",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials",
        "credentials.json",
        "cookies",
        "cookies.json",
        "session.json",
        "sessions.json",
        "login.keychain-db",
    }
)
EXCLUDED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keychain", ".keychain-db")
SSH_OPTIONS = (
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "PasswordAuthentication=no",
    "-o",
    "KbdInteractiveAuthentication=no",
    "-o",
    "PreferredAuthentications=publickey",
    "-o",
    "IdentitiesOnly=no",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "UpdateHostKeys=no",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ForwardX11=no",
    "-o",
    "PermitLocalCommand=no",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "RequestTTY=no",
    "-o",
    "ConnectTimeout=15",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=3",
)
NOTE = (
    "Staging only: no service is activated or restarted, no running release or "
    "current pointer is changed, and no credential value is read."
)


class StageError(ValueError):
    """A bounded staging error whose message is safe to report."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _canonical_bytes(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _digest(value):
    return sha256(_canonical_bytes(value)).hexdigest()


def payload_revision(files, release_revision=None):
    if release_revision is not None and (not isinstance(release_revision, str)
            or not release_revision or len(release_revision) > 512
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in release_revision)):
        raise StageError("invalid_release_revision", "Invalid release revision.")
    body = {"files": files}
    if release_revision is not None:
        body["release_revision"] = release_revision
    return sha256(REVISION_DOMAIN + _canonical_bytes(body)).hexdigest()


def _compute_revision(files):
    return payload_revision(files)


def _manifest_bytes(revision, files):
    record = {"schema_version": SCHEMA_VERSION, "revision": revision, "files": files}
    return _canonical_bytes(record) + b"\n"


def _validate_relative(rel):
    if (
        not isinstance(rel, str)
        or not rel
        or len(rel) > 512
        or "\\" in rel
        or "\x00" in rel
        or rel.startswith(("/", "~"))
        or rel[1:2] == ":"
        or rel.endswith("/")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in rel)
    ):
        raise StageError("invalid_path", "Approved file paths must be canonical relative paths.")
    parts = rel.split("/")
    if len(parts) > 32 or any(not part or part in (".", "..") for part in parts):
        raise StageError("invalid_path", "Approved file paths must be canonical relative paths.")
    return rel


def _is_excluded(rel):
    parts = rel.split("/")
    for part in parts:
        lower = part.casefold()
        if lower in EXCLUDED_SEGMENTS or lower.startswith(".tmp-"):
            return True
    base = parts[-1].casefold()
    if base == MANIFEST_NAME or base in EXCLUDED_BASENAMES:
        return True
    if base.startswith(".env.") or base.endswith(EXCLUDED_SUFFIXES):
        return True
    return False


def _validate_destination(destination):
    if (
        not isinstance(destination, str)
        or not destination
        or len(destination) > 255
        or not DESTINATION.fullmatch(destination)
        or destination.startswith("-")
        or ".." in destination
        or any(ord(ch) < 32 or ch.isspace() for ch in destination)
    ):
        raise StageError(
            "invalid_destination",
            "Use an explicit SSH destination such as user@host or host without options.",
        )
    return destination


def _validate_remote_root(remote_root):
    if (
        not isinstance(remote_root, str)
        or not remote_root
        or len(remote_root) > 512
        or not remote_root.startswith("/")
        or remote_root == "/"
        or remote_root.endswith("/")
        or "\\" in remote_root
        or "\x00" in remote_root
        or any(part in ("", ".", "..") for part in remote_root.split("/")[1:])
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in remote_root)
    ):
        raise StageError(
            "invalid_remote_root",
            "The remote staging root must be an absolute non-root path without parent traversal.",
        )
    return remote_root


def _build_payload(source, approved_files, release_revision=None):
    if not approved_files:
        raise StageError("payload_required", "At least one approved --file path is required.")
    if isinstance(approved_files, (str, bytes)) or not isinstance(approved_files, (list, tuple)):
        raise StageError("invalid_path", "Approved files must be a list of relative paths.")
    if len(approved_files) > MAX_FILES:
        raise StageError("payload_too_large", "The approved payload contains too many files.")
    try:
        source = Path(source)
    except TypeError:
        raise StageError("invalid_source", "Source must be an absolute accessible directory.") from None
    if not source.is_absolute() or ".." in source.parts:
        raise StageError("invalid_source", "Source must be an absolute path without parent traversal.")
    canonical = []
    seen = set()
    for raw in approved_files:
        rel = _validate_relative(raw)
        folded = rel.casefold()
        if folded in seen:
            raise StageError("duplicate_path", "Approved file paths must be unique.")
        seen.add(folded)
        if _is_excluded(rel):
            raise StageError(
                "excluded_path",
                f"Refusing local configuration, credential, session or repository path: {rel}",
            )
        canonical.append(rel)
    canonical.sort()
    for index, path in enumerate(canonical):
        for other in canonical[index + 1 :]:
            if other.startswith(path + "/"):
                raise StageError("invalid_path", "Approved file paths conflict as file and directory.")
            if path.startswith(other + "/"):
                break
    files = {}
    data = {}
    total = 0
    try:
        with ExitStack() as stack:
            root_fd = absolute_directory(stack, source)
            for rel in canonical:
                parts = rel.split("/")
                parent = root_fd
                try:
                    for part in parts[:-1]:
                        parent = directory(stack, parent, part)
                except FileNotFoundError:
                    raise StageError("missing_file", f"Approved file is missing: {rel}") from None
                except (OSError, ValueError):
                    raise StageError("unsafe_file", f"Approved path is unsafe: {rel}") from None
                try:
                    info, content = file_at(parent, parts[-1], MAX_FILE_BYTES)
                except FileNotFoundError:
                    raise StageError("missing_file", f"Approved file is missing: {rel}") from None
                except (OSError, ValueError):
                    raise StageError("unsafe_file", f"Approved path is unsafe: {rel}") from None
                if info.st_nlink != 1 or info.st_uid != os.geteuid():
                    raise StageError("unsafe_file", f"Approved path is unsafe: {rel}")
                if total + len(content) > MAX_TOTAL_BYTES:
                    raise StageError("payload_too_large", "The approved payload exceeds the size limit.")
                total += len(content)
                mode = 0o700 if stat.S_IMODE(info.st_mode) & 0o111 else 0o600
                files[rel] = {
                    "sha256": sha256(content).hexdigest(),
                    "mode": mode,
                    "size": len(content),
                }
                data[rel] = content
    except StageError:
        raise
    except (OSError, ValueError, RecursionError):
        raise StageError("invalid_source", "Source must be an accessible directory without symlink traversal.") from None
    revision = payload_revision(files, release_revision)
    return {
        "revision": revision,
        "files": files,
        "data": data,
        "manifest": _manifest_bytes(revision, files),
        "total_bytes": total,
        "count": len(files),
    }


class SSHRunner:
    """Run fixed remote-helper operations through a strict SSH command."""

    def __init__(self, destination, *, port=None, known_hosts=None, ssh="ssh", timeout=120):
        self.destination = _validate_destination(destination)
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise StageError("invalid_port", "SSH port must be between 1 and 65535.")
        self.port = port
        if known_hosts is not None:
            known_hosts = str(known_hosts)
            if (
                not known_hosts
                or "\n" in known_hosts
                or "\r" in known_hosts
                or '"' in known_hosts
                or "\\" in known_hosts
                or not os.path.isabs(known_hosts)
            ):
                raise StageError("invalid_known_hosts", "Known-hosts path must be an absolute path.")
        self.known_hosts = known_hosts
        self.ssh = ssh
        self.timeout = timeout

    def remote_command(self, operation, arguments):
        if operation == "forge_system_release":
            if arguments:
                raise StageError("invalid_operation", "Forge release accepts input only on stdin.")
            from forge_system_service import HELPER
            return "/usr/bin/sudo -n -- " + HELPER
        if operation not in {"inspect", "observe_release", "observe_services", "observe_absent_baseline", "observe_installed", "owned_lifecycle", "linux_lifecycle", "prepare", "put", "commit"}:
            raise StageError("invalid_operation", "Unsupported staging operation.")
        payload = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        helper = REMOTE_HELPER
        if operation in ("linux_lifecycle", "observe_installed", "owned_lifecycle"):
            import inspect
            import remote_linux_runtime
            bootstrap = ("import re\nBUNDLE_MODULES = " + repr(remote_linux_runtime.BUNDLE_MODULES)
                         + "\nOWNED_OPERATIONS = " + repr(remote_linux_runtime.OWNED_OPERATIONS)
                         + "\nBUNDLE_FILES = " + repr(remote_linux_runtime.BUNDLE_FILES)
                         + "\n" + inspect.getsource(remote_linux_runtime.verify_bundle)
                         + "\n" + inspect.getsource(remote_linux_runtime.execute_verified_bundle) + "\n")
            helper = helper.replace("def main():\n    try:", bootstrap + "def main():\n    try:", 1)
        return " ".join(
            [
                "python3",
                "-I",
                "-B",
                "-c",
                shlex.quote(helper),
                shlex.quote(operation),
                shlex.quote(payload),
            ]
        )

    def command(self, operation, arguments):
        argv = [self.ssh, *SSH_OPTIONS]
        if self.port is not None:
            argv.extend(["-p", str(self.port)])
        if self.known_hosts is not None:
            argv.extend(["-o", "UserKnownHostsFile=" + self.known_hosts])
        argv.extend(["--", self.destination, self.remote_command(operation, arguments)])
        return argv

    def call(self, operation, arguments, input_bytes=b""):
        argv = self.command(operation, arguments)
        try:
            result = subprocess.run(
                argv,
                input=input_bytes,
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise StageError("ssh_timeout", "SSH operation timed out.") from None
        except OSError:
            raise StageError("ssh_unavailable", "Cannot execute the SSH client.") from None
        stdout = result.stdout or b""
        stderr = result.stderr or b""
        if len(stdout) > 1_000_000:
            raise StageError("invalid_remote_response", "Remote staging response was oversized.")
        try:
            response = json.loads(stdout.decode("ascii"))
        except (UnicodeDecodeError, ValueError, TypeError):
            response = None
        if isinstance(response, dict) and type(response.get("ok")) is bool:
            if response["ok"] is True and result.returncode == 0:
                return response.get("result")
            if response["ok"] is False:
                code = response.get("code")
                message = response.get("message")
                if (
                    isinstance(code, str)
                    and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code)
                    and isinstance(message, str)
                    and 0 < len(message) <= 500
                    and "\x00" not in message
                ):
                    raise StageError(code, message)
        stderr_text = stderr[:8192].decode("utf-8", "replace")
        detail = stderr_text.strip().splitlines()
        detail_text = detail[0][:300] if detail else ""
        lowered = stderr_text.lower()
        if "host key verification failed" in lowered or "remote host identification has changed" in lowered:
            code = "host_key_unverified"
            message = "SSH host identity was not verified by known_hosts."
        elif "permission denied" in lowered:
            code = "ssh_denied"
            message = "SSH authentication or remote permission was denied."
        elif any(word in lowered for word in ("connection refused", "could not resolve", "timed out", "no route to host")):
            code = "ssh_unreachable"
            message = "SSH destination could not be reached."
        else:
            code = "ssh_failed"
            message = "SSH staging operation failed."
        if detail_text and code in ("host_key_unverified", "ssh_failed"):
            message = message + " (" + detail_text + ")"
        raise StageError(code, message)


def _base_report(plan_report, mode="preview"):
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "status": "blocked",
        "blocked": False,
        "ssh_used": False,
        "plan_digest": plan_report["plan_digest"],
        "install_preview_digest": plan_report["preview_digest"],
        "profile": plan_report["profile"],
        "target": None,
        "identity": None,
        "payload": None,
        "remote": None,
        "planned_changes": None,
        "conflicts": [],
        "conflict_codes": [],
        "warnings": [],
        "warning_codes": [],
        "note": NOTE,
    }


def _blocked_report(plan_report, conflicts, codes, *, mode="preview", ssh_used=False, target=None):
    report = _base_report(plan_report, mode)
    report["status"] = "blocked"
    report["blocked"] = True
    report["ssh_used"] = ssh_used
    report["target"] = target
    ordered = sorted(set(conflicts))
    report["conflicts"] = ordered
    report["conflict_codes"] = sorted(set(codes))
    if mode == "preview":
        report["preview_digest"] = _digest(report)
    return report


def _remote_summary(remote, expected_files):
    if type(remote) is not dict:
        raise StageError("invalid_remote_response", "Remote preflight response was invalid.")
    identity = remote.get("identity")
    if (
        type(identity) is not dict
        or type(identity.get("uid")) is not int
        or not isinstance(identity.get("platform"), str)
        or not isinstance(identity.get("python"), str)
        or not (identity.get("hostname") is None or isinstance(identity.get("hostname"), str))
        or not (identity.get("user") is None or isinstance(identity.get("user"), str))
    ):
        raise StageError("invalid_remote_response", "Remote preflight identity was invalid.")
    root_exists = remote.get("root_exists")
    root_creatable = remote.get("root_creatable", False)
    free_bytes = remote.get("free_bytes")
    if (
        type(root_exists) is not bool
        or type(root_creatable) is not bool
        or type(free_bytes) is not int
        or free_bytes < 0
    ):
        raise StageError("invalid_remote_response", "Remote preflight root information was invalid.")
    release = remote.get("release")
    if (
        type(release) is not dict
        or type(release.get("exists")) is not bool
        or type(release.get("matches", False)) is not bool
        or not isinstance(release.get("issues", []), list)
    ):
        raise StageError("invalid_remote_response", "Remote release state was invalid.")
    incoming = remote.get("incoming")
    if type(incoming) is not dict or type(incoming.get("exists")) is not bool:
        raise StageError("invalid_remote_response", "Remote incoming state was invalid.")
    for key in ("present", "missing", "drift", "unexpected"):
        values = incoming.get(key, [])
        if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
            raise StageError("invalid_remote_response", "Remote incoming state was invalid.")
    current = remote.get("current", {})
    if type(current) is not dict or type(current.get("present", False)) is not bool:
        raise StageError("invalid_remote_response", "Remote current pointer state was invalid.")
    other = remote.get("other_releases", [])
    if not isinstance(other, list) or any(not isinstance(item, str) for item in other):
        raise StageError("invalid_remote_response", "Remote release list was invalid.")
    expected = set(expected_files)
    incoming_present = sorted(item for item in incoming.get("present", []) if item in expected)
    incoming_missing = sorted(item for item in incoming.get("missing", []) if item in expected)
    incoming_drift = sorted(
        set(item for item in incoming.get("drift", []) if isinstance(item, str))
        | set(item for item in incoming.get("unexpected", []) if isinstance(item, str))
    )
    release_issues = sorted(
        str(item) for item in release.get("issues", []) if isinstance(item, (str, int))
    )
    return {
        "identity": {
            "hostname": identity.get("hostname"),
            "user": identity.get("user"),
            "uid": identity.get("uid"),
            "platform": identity.get("platform"),
            "python": identity.get("python"),
        },
        "root_exists": root_exists,
        "root_creatable": root_creatable,
        "free_bytes": free_bytes,
        "release": {
            "exists": release["exists"],
            "matches": bool(release.get("matches", False)),
            "issues": release_issues[:MAX_FILES + 2],
        },
        "incoming": {
            "exists": incoming["exists"],
            "present": incoming_present,
            "missing": incoming_missing,
            "drift": incoming_drift[:MAX_FILES + 2],
        },
        "current": {
            "present": bool(current.get("present", False)),
            "kind": current.get("kind") if isinstance(current.get("kind"), str) else None,
            "target": current.get("target") if isinstance(current.get("target"), str) else None,
        },
        "other_releases": sorted(set(other))[:MAX_FILES],
    }


def _preview_state(
    plan,
    home,
    *,
    destination=None,
    source=None,
    approved_files=None,
    remote_root=None,
    host=None,
    port=None,
    known_hosts=None,
    runner=None,
    release_revision=None,
):
    plan_report = install_plan.preview(plan, home)
    base = _base_report(plan_report, "preview")
    if plan_report["blocked"]:
        report = _blocked_report(
            plan_report,
            plan_report["conflicts"],
            plan_report["conflict_codes"],
            mode="preview",
            ssh_used=False,
        )
        return report, None, None
    remote_hosts = [item for item in plan_report["hosts"] if item.get("kind") == "remote"]
    if not remote_hosts:
        report = base
        report["status"] = "local-only"
        report["blocked"] = False
        report["ssh_used"] = False
        report["planned_changes"] = {"action": "none", "upload": [], "skip": [], "commit": False}
        report["preview_digest"] = _digest(report)
        return report, None, None
    if host is not None:
        matches = [item for item in remote_hosts if item["id"] == host]
        if not matches:
            raise StageError("unknown_host", "--host must name a remote host declared by the plan.")
        target = matches[0]
    else:
        if len(remote_hosts) != 1:
            raise StageError("host_required", "The plan declares multiple remote hosts; specify --host.")
        target = remote_hosts[0]
    if destination is None or destination == "":
        raise StageError("destination_required", "An explicit SSH destination is required for a remote plan.")
    destination = _validate_destination(destination)
    remote_root = _validate_remote_root(remote_root)
    host_part = destination.rsplit("@", 1)[-1].strip("[]").lower().rstrip(".")
    address = (target.get("address") or "").lower().rstrip(".")
    if not address or host_part != address:
        raise StageError(
            "destination_mismatch",
            "The SSH destination host must match the plan's remote host address.",
        )
    target_info = {
        "id": target["id"],
        "address": target["address"],
        "destination": destination,
        "remote_root": remote_root,
    }
    base["target"] = target_info
    try:
        payload = _build_payload(source, approved_files, release_revision)
    except StageError as exc:
        report = _blocked_report(
            plan_report, [exc.message], [exc.code], mode="preview", ssh_used=False, target=target_info
        )
        return report, None, None
    if runner is None:
        runner = SSHRunner(destination, port=port, known_hosts=known_hosts)
    try:
        remote = runner.call(
            "inspect",
            {"root": remote_root, "revision": payload["revision"], "files": payload["files"],
             **({"release_revision": release_revision} if release_revision is not None else {})},
        )
        summary = _remote_summary(remote, payload["files"])
    except StageError as exc:
        report = _blocked_report(
            plan_report, [exc.message], [exc.code], mode="preview", ssh_used=True, target=target_info
        )
        return report, None, runner
    conflicts = []
    issue_codes = set()

    def conflict(code, message):
        conflicts.append(message)
        issue_codes.add(code)

    identity = summary["identity"]
    if identity["platform"] not in ("darwin", "linux"):
        conflict("unsupported_platform", "Remote platform is not supported for staging.")
    try:
        major = int(identity["python"].split(".", 1)[0])
    except (ValueError, AttributeError):
        major = 0
    if major < 3:
        conflict("python_unsupported", "Remote Python 3 is required for staging.")
    if not summary["root_exists"] and not summary["root_creatable"]:
        conflict(
            "root_unwritable",
            "Remote staging root does not exist and its parent is not a safe writable directory.",
        )
    required_bytes = payload["total_bytes"] + FREE_SPACE_MARGIN
    if summary["free_bytes"] < required_bytes:
        conflict("insufficient_space", "Remote host does not have enough free space for staging.")
    release = summary["release"]
    incoming = summary["incoming"]
    if release["exists"] and not release["matches"]:
        conflict("release_drift", "An existing remote release at this revision differs from the payload.")
    if not release["exists"] and incoming["drift"]:
        conflict("incoming_drift", "Interrupted remote staging state differs from the payload.")
    files = payload["files"]
    if conflicts:
        action = "none"
        upload = []
        skip = sorted(incoming["present"]) if not release["exists"] else []
        commit = False
    elif release["exists"]:
        action = "already-staged"
        upload = []
        skip = sorted(files)
        commit = False
    else:
        present = set(incoming["present"])
        upload = sorted(set(files) - present)
        skip = sorted(present)
        action = "resume" if present else "stage"
        commit = True
    warnings = [("staging_only", "Staging only; no service is started or restarted.")]
    ordered_warnings = sorted(set(warnings))
    report = base
    report["status"] = "blocked" if conflicts else "ready"
    report["blocked"] = bool(conflicts)
    report["ssh_used"] = True
    report["identity"] = identity
    report["payload"] = {
        "revision": payload["revision"],
        "count": payload["count"],
        "total_bytes": payload["total_bytes"],
        "files": [{"path": path, **files[path]} for path in sorted(files)],
    }
    report["remote"] = {
        "root_exists": summary["root_exists"],
        "release_exists": release["exists"],
        "release_matches": release["matches"],
        "release_issues": release["issues"],
        "incoming_exists": incoming["exists"],
        "incoming_present": incoming["present"],
        "incoming_missing": incoming["missing"],
        "incoming_drift": incoming["drift"],
        "current": summary["current"],
        "other_releases": summary["other_releases"],
        "free_space_sufficient": summary["free_bytes"] >= required_bytes,
        "required_bytes": required_bytes,
    }
    report["planned_changes"] = {
        "action": action,
        "upload": upload,
        "skip": skip,
        "commit": commit,
        "preserves_running_release": True,
    }
    report["conflicts"] = sorted(set(conflicts))
    report["conflict_codes"] = sorted(issue_codes)
    report["warnings"] = [message for _, message in ordered_warnings]
    report["warning_codes"] = sorted(code for code, _ in ordered_warnings)
    report["preview_digest"] = _digest(report)
    return report, payload, runner



def observe_release(*, runner, destination, port, remote_root, expected_hostname,
                    files, release_revision):
    """Read and verify a staged generation through one host-bound SSH runner."""
    destination = _validate_destination(destination)
    remote_root = _validate_remote_root(remote_root)
    if (not isinstance(expected_hostname, str) or not expected_hostname
            or len(expected_hostname) > 253 or any(ord(c) < 33 or ord(c) > 126 for c in expected_hostname)):
        raise StageError("invalid_identity", "Expected remote hostname is invalid.")
    if (type(port) is not int or not 1 <= port <= 65535
            or getattr(runner, "destination", None) != destination
            or (getattr(runner, "port", None) or 22) != port
            or not callable(getattr(runner, "call", None))):
        raise StageError("host_mismatch", "SSH runner does not match the expected host and port.")
    revision = payload_revision(files, release_revision)
    response = runner.call("observe_release", {
        "root": remote_root, "files": files, "revision": revision,
        "release_revision": release_revision, "expected_hostname": expected_hostname,
    })
    expected_manifest = sha256(_manifest_bytes(revision, files)).hexdigest()
    if (not isinstance(response, dict) or response.get("hostname") != expected_hostname
            or response.get("root") != remote_root or response.get("revision") != revision
            or response.get("manifest_sha256") != expected_manifest):
        raise StageError("invalid_remote_response", "Remote release observation did not match its binding.")
    return response

def observe_services(*, runner, destination, port, remote_root, expected_hostname,
                     files, release_revision, services):
    """Observe only explicitly listed managed units bound to a verified release."""
    allowed = {"opencode-stack-storage.service", "opencode-stack-litellm.service",
               "opencode-stack-classification.service"}
    if (not isinstance(services, list) or not services or len(set(services)) != len(services)
            or any(not isinstance(name, str) or name not in allowed
                   or sum(path.endswith("/" + name) for path in files) != 1 for name in services)):
        raise StageError("invalid_services", "Services must be unique managed units in the release manifest.")
    binding = observe_release(runner=runner, destination=destination, port=port,
                              remote_root=remote_root, expected_hostname=expected_hostname,
                              files=files, release_revision=release_revision)
    result = runner.call("observe_services", {
        "root": remote_root, "files": files, "revision": binding["revision"],
        "release_revision": release_revision, "expected_hostname": expected_hostname,
        "services": services,
    })
    states = result.get("services") if isinstance(result, dict) else None
    if (not isinstance(result, dict) or result.get("hostname") != expected_hostname
            or result.get("revision") != binding["revision"]
            or result.get("manifest_sha256") != binding["manifest_sha256"]
            or not isinstance(states, dict) or set(states) != set(services)
            or any(value not in ("active", "inactive", "failed", "activating", "deactivating")
                   for value in states.values())):
        raise StageError("invalid_remote_response", "Remote service observation did not match its binding.")
    return result


def preview(
    plan,
    home,
    *,
    destination=None,
    source=None,
    approved_files=None,
    remote_root=None,
    host=None,
    port=None,
    known_hosts=None,
    runner=None,
    release_revision=None,
):
    """Return a bounded preview; local-only plans never invoke SSH."""
    report, _, _ = _preview_state(
        plan,
        home,
        destination=destination,
        source=source,
        approved_files=approved_files,
        remote_root=remote_root,
        host=host,
        port=port,
        known_hosts=known_hosts,
        runner=runner,
        release_revision=release_revision,
    )
    return report


def apply(
    plan,
    home,
    *,
    expected_preview_digest,
    destination=None,
    source=None,
    approved_files=None,
    remote_root=None,
    host=None,
    port=None,
    known_hosts=None,
    runner=None,
    release_revision=None,
):
    """Apply an approved preview, resuming any matching interrupted staging."""
    if (
        not isinstance(expected_preview_digest, str)
        or not REVISION.fullmatch(expected_preview_digest)
    ):
        raise StageError(
            "preview_required",
            "Apply requires --preview-digest from a current ready preview report.",
        )
    report, payload, runner = _preview_state(
        plan,
        home,
        destination=destination,
        source=source,
        approved_files=approved_files,
        remote_root=remote_root,
        host=host,
        port=port,
        known_hosts=known_hosts,
        runner=runner,
        release_revision=release_revision,
    )
    result = {
        "schema_version": SCHEMA_VERSION,
        "mode": "apply",
        "status": report["status"],
        "blocked": bool(report.get("blocked")),
        "ssh_used": bool(report.get("ssh_used")),
        "plan_digest": report["plan_digest"],
        "install_preview_digest": report["install_preview_digest"],
        "preview_digest": report.get("preview_digest"),
        "profile": report["profile"],
        "target": report.get("target"),
        "identity": report.get("identity"),
        "payload": report.get("payload"),
        "result": None,
        "conflicts": list(report.get("conflicts", [])),
        "conflict_codes": list(report.get("conflict_codes", [])),
        "warnings": list(report.get("warnings", [])),
        "warning_codes": list(report.get("warning_codes", [])),
        "note": NOTE,
    }
    if report.get("preview_digest") != expected_preview_digest:
        result["status"] = "blocked"
        result["blocked"] = True
        result["conflicts"] = sorted(
            set(result["conflicts"]) | {"Preview digest does not match current plan, payload or remote state."}
        )
        result["conflict_codes"] = sorted(set(result["conflict_codes"]) | {"preview_mismatch"})
        return result
    if report["status"] == "local-only":
        result["status"] = "local-only"
        result["blocked"] = False
        result["ssh_used"] = False
        result["result"] = {
            "action": "none",
            "revision": None,
            "uploaded": [],
            "skipped": [],
            "resumed": False,
        }
        return result
    if report["blocked"]:
        return result
    planned = report["planned_changes"]
    revision = payload["revision"]
    if planned["action"] == "already-staged":
        result["status"] = "already-staged"
        result["blocked"] = False
        result["result"] = {
            "action": "already-staged",
            "revision": revision,
            "uploaded": [],
            "skipped": list(planned["skip"]),
            "resumed": False,
            "current": report["remote"]["current"],
        }
        return result
    root = report["target"]["remote_root"]
    try:
        runner.call("prepare", {"root": root})
    except StageError as exc:
        result["status"] = "blocked"
        result["blocked"] = True
        result["conflicts"] = sorted(set(result["conflicts"]) | {exc.message})
        result["conflict_codes"] = sorted(set(result["conflict_codes"]) | {exc.code})
        return result
    uploaded = []
    skipped = list(planned["skip"])
    for path in planned["upload"]:
        spec = payload["files"][path]
        arguments = {
            "root": root,
            "revision": revision,
            "path": path,
            "sha256": spec["sha256"],
            "mode": spec["mode"],
            "size": spec["size"],
        }
        try:
            runner.call("put", arguments, payload["data"][path])
        except StageError as exc:
            result["status"] = "blocked"
            result["blocked"] = True
            result["result"] = {
                "action": "interrupted",
                "revision": revision,
                "uploaded": uploaded,
                "skipped": skipped,
                "resumed": bool(planned["skip"]),
                "retained_incoming": True,
            }
            result["conflicts"] = sorted(set(result["conflicts"]) | {exc.message})
            result["conflict_codes"] = sorted(set(result["conflict_codes"]) | {exc.code})
            return result
        uploaded.append(path)
    try:
        committed = runner.call(
            "commit",
            {"root": root, "revision": revision, "files": payload["files"],
             **({"release_revision": release_revision} if release_revision is not None else {})},
        )
    except StageError as exc:
        result["status"] = "blocked"
        result["blocked"] = True
        result["result"] = {
            "action": "interrupted",
            "revision": revision,
            "uploaded": uploaded,
            "skipped": skipped,
            "resumed": bool(planned["skip"]),
            "retained_incoming": True,
        }
        result["conflicts"] = sorted(set(result["conflicts"]) | {exc.message})
        result["conflict_codes"] = sorted(set(result["conflict_codes"]) | {exc.code})
        return result
    if (
        type(committed) is not dict
        or committed.get("revision") != revision
        or committed.get("status") not in ("staged", "present")
    ):
        result["status"] = "blocked"
        result["blocked"] = True
        result["conflicts"] = sorted(
            set(result["conflicts"]) | {"Remote commit returned an unexpected reference."}
        )
        result["conflict_codes"] = sorted(set(result["conflict_codes"]) | {"invalid_remote_response"})
        return result
    result["status"] = "already-staged" if committed["status"] == "present" else "staged"
    result["blocked"] = False
    result["result"] = {
        "action": "staged",
        "revision": revision,
        "uploaded": uploaded,
        "skipped": skipped,
        "resumed": bool(planned["skip"]),
        "current": report["remote"]["current"],
    }
    return result


REMOTE_HELPER = r'''
import hashlib
import json
import os
import shutil
import socket
import stat
import sys

try:
    import pwd
except ImportError:
    pwd = None

MAX_FILES = 128
MAX_FILE_BYTES = 10000000
MAX_TOTAL_BYTES = 64000000
MANIFEST_NAME = ".ssh-stage-manifest.json"
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
HEX = set("0123456789abcdef")
EXCLUDED_SEGMENTS = {".git", ".hg", ".svn", ".ssh", ".gnupg", ".aws", ".config",
                     ".local", ".opencode", ".docker", ".kube", ".npm",
                     "keychains", "launchagents", "sessions", "session",
                     "credentials", "repositories", "repos"}
EXCLUDED_BASENAMES = {".env", ".envrc", ".netrc", ".npmrc", ".pypirc",
                      ".git-credentials", ".htpasswd", "known_hosts", "authorized_keys",
                      "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials",
                      "credentials.json", "cookies", "cookies.json",
                      "session.json", "sessions.json", "login.keychain-db"}
EXCLUDED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keychain", ".keychain-db")
DOMAIN = b"opencode-stack-ssh-stage-v1\n"


class Fail(Exception):
    def __init__(self, code, message):
        Exception.__init__(self, message)
        self.code = code
        self.message = message


def fail(code, message):
    raise Fail(code, message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def is_hex64(value):
    return isinstance(value, str) and len(value) == 64 and all(c in HEX for c in value)


def check_root(root):
    if (not isinstance(root, str) or not root or len(root) > 512
            or not root.startswith("/") or root == "/" or root.endswith("/")
            or "\\" in root or "\x00" in root
            or any(p in ("", ".", "..") for p in root.split("/")[1:])
            or any(ord(c) < 32 or ord(c) == 127 for c in root)):
        fail("invalid_remote_root", "Invalid remote staging root.")


def check_rel(rel):
    if (not isinstance(rel, str) or not rel or len(rel) > 512 or "\\" in rel
            or "\x00" in rel or rel.startswith(("/", "~")) or rel[1:2] == ":"
            or rel.endswith("/") or any(ord(c) < 32 or ord(c) == 127 for c in rel)):
        fail("invalid_path", "Invalid approved relative path.")
    parts = rel.split("/")
    if len(parts) > 32 or any(not p or p in (".", "..") for p in parts):
        fail("invalid_path", "Invalid approved relative path.")
    for part in parts:
        low = part.casefold()
        if low in EXCLUDED_SEGMENTS or low.startswith(".tmp-"):
            fail("excluded_path", "Excluded local configuration or data path.")
    base = parts[-1].casefold()
    if (base == MANIFEST_NAME or base in EXCLUDED_BASENAMES
            or base.startswith(".env.") or base.endswith(EXCLUDED_SUFFIXES)):
        fail("excluded_path", "Excluded local configuration or data path.")
    return rel


def check_spec(spec):
    if (type(spec) is not dict or set(spec) != {"sha256", "mode", "size"}
            or not is_hex64(spec.get("sha256"))
            or spec.get("mode") not in (0o600, 0o700)
            or type(spec.get("size")) is not int
            or not 0 <= spec["size"] <= MAX_FILE_BYTES):
        fail("invalid_payload", "Invalid payload file specification.")
    return spec


def validate_payload(args):
    files = args.get("files")
    revision = args.get("revision")
    if (type(files) is not dict or not files or len(files) > MAX_FILES
            or not is_hex64(revision)):
        fail("invalid_payload", "Invalid payload manifest.")
    total = 0
    paths = sorted(files)
    for path in paths:
        check_rel(path)
        check_spec(files[path])
        total += files[path]["size"]
    if total > MAX_TOTAL_BYTES:
        fail("payload_too_large", "Payload exceeds the size limit.")
    for i, path in enumerate(paths):
        for other in paths[i + 1:]:
            if other.startswith(path + "/"):
                fail("invalid_path", "Payload paths conflict as file and directory.")
    release_revision = args.get("release_revision")
    if release_revision is not None and (not isinstance(release_revision, str)
            or not release_revision or len(release_revision) > 512
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in release_revision)):
        fail("invalid_release_revision", "Invalid release revision.")
    body = {"files": files}
    if release_revision is not None:
        body["release_revision"] = release_revision
    digest = hashlib.sha256(DOMAIN + canonical(body)).hexdigest()
    if digest != revision:
        fail("revision_mismatch", "Payload revision does not match the supplied files.")
    return files, revision


def manifest_bytes(revision, files):
    return canonical({"schema_version": 1, "revision": revision, "files": files}) + b"\n"


def identity():
    try:
        user = pwd.getpwuid(os.geteuid()).pw_name if pwd is not None else None
    except Exception:
        user = None
    try:
        hostname = socket.gethostname()
    except Exception:
        hostname = None
    return {"hostname": hostname, "user": user, "uid": os.geteuid(),
            "platform": sys.platform,
            "python": "%d.%d" % sys.version_info[:2]}


def ancestor_ok(info):
    mode = stat.S_IMODE(info.st_mode)
    if info.st_uid == os.geteuid():
        return not (mode & 0o022)
    return info.st_uid == 0 and (not (mode & 0o022) or bool(mode & stat.S_ISVTX))


def locate_root(root):
    check_root(root)
    parts = root.split("/")[1:]
    fd = os.open("/", DIR_FLAGS)
    try:
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if last:
                    return fd, None, True
                fail("root_parent_missing", "The parent of the remote staging root is missing.")
            except OSError:
                fail("root_inaccessible", "Cannot access the remote staging root.")
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            if not stat.S_ISDIR(info.st_mode):
                fail("unsafe_root", "Remote staging root is not a directory.")
            if last:
                if info.st_uid != os.geteuid() or (mode & 0o022):
                    fail("unsafe_root", "Remote staging root is not a safe owned directory.")
                return None, fd, False
            if not ancestor_ok(info):
                fail("unsafe_root", "Remote staging root has an unsafe ancestor.")
        fail("unsafe_root", "Invalid remote staging root.")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def open_root(root, create=False):
    parent_fd, root_fd, missing = locate_root(root)
    if root_fd is not None:
        return root_fd
    try:
        if not missing:
            fail("root_inaccessible", "Remote staging root is unavailable.")
        info = os.fstat(parent_fd)
        mode = stat.S_IMODE(info.st_mode)
        if (info.st_uid != os.geteuid() or (mode & 0o022)
                or (mode & 0o300) != 0o300):
            fail("root_unwritable", "Remote staging root parent is not a safe writable directory.")
        if not create:
            fail("root_unwritable", "Remote staging root does not exist.")
        part = root.split("/")[-1]
        try:
            os.mkdir(part, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except PermissionError:
            fail("permission_denied", "Remote permission denied creating staging root.")
        except OSError:
            fail("root_unwritable", "Cannot create remote staging root.")
        try:
            child = os.open(part, DIR_FLAGS, dir_fd=parent_fd)
        except OSError:
            fail("root_inaccessible", "Cannot open remote staging root.")
        try:
            info = os.fstat(child)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or (stat.S_IMODE(info.st_mode) & 0o022)):
                fail("unsafe_root", "Remote staging root is not a safe owned directory.")
            os.fsync(parent_fd)
            return child
        except BaseException:
            os.close(child)
            raise
    finally:
        os.close(parent_fd)


def open_sub(parent_fd, name, create=False, private=True):
    created = False
    try:
        fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            return None
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            created = True
        except FileExistsError:
            pass
        except PermissionError:
            fail("permission_denied", "Remote permission denied creating staging directory.")
        except OSError:
            fail("unsafe_directory", "Cannot create remote staging directory.")
        try:
            fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
        except OSError:
            fail("unsafe_directory", "Cannot open remote staging directory.")
    except OSError:
        fail("unsafe_directory", "Remote staging directory is unsafe.")
    try:
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or (private and mode != 0o700) or (not private and (mode & 0o022))):
            fail("unsafe_directory", "Remote staging directory is unsafe.")
        if created:
            os.fsync(parent_fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def check_file(parent_fd, name, spec):
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "drift"
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid()
            or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != spec["mode"]
            or before.st_size != spec["size"]):
        return "drift"
    try:
        fd = os.open(name, FILE_FLAGS, dir_fd=parent_fd)
    except OSError:
        return "drift"
    try:
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.geteuid()
                or opened.st_nlink != 1 or not os.path.samestat(before, opened)):
            return "drift"
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > spec["size"]:
                return "drift"
            digest.update(chunk)
        after = os.fstat(fd)
        if total != spec["size"] or digest.hexdigest() != spec["sha256"]:
            return "drift"
        if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
             after.st_ctime_ns) !=
                (opened.st_dev, opened.st_ino, opened.st_size,
                 opened.st_mtime_ns, opened.st_ctime_ns)):
            return "drift"
        return "match"
    finally:
        os.close(fd)


def check_manifest(parent_fd, expected):
    try:
        before = os.stat(MANIFEST_NAME, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "drift"
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid()
            or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_size != len(expected)):
        return "drift"
    try:
        fd = os.open(MANIFEST_NAME, FILE_FLAGS, dir_fd=parent_fd)
    except OSError:
        return "drift"
    try:
        opened = os.fstat(fd)
        if not os.path.samestat(before, opened):
            return "drift"
        data = b""
        while len(data) <= len(expected):
            chunk = os.read(fd, len(expected) + 1 - len(data))
            if not chunk:
                break
            data += chunk
        return "match" if data == expected else "drift"
    finally:
        os.close(fd)


def build_children(files):
    children = {}
    for path in files:
        parts = path.split("/")
        for i in range(len(parts) - 1):
            prefix = "/".join(parts[:i])
            children.setdefault(prefix, {"dirs": set(), "files": {}})["dirs"].add(parts[i])
        prefix = "/".join(parts[:-1])
        children.setdefault(prefix, {"dirs": set(), "files": {}})["files"][parts[-1]] = files[path]
    return children


def verify_tree(base_fd, files, revision, allow_missing, allow_manifest, allow_temp,
                require_manifest):
    children = build_children(files)
    statuses = {path: "missing" for path in files}
    unexpected = []
    manifest_state = ["absent"]

    def walk(fd, prefix):
        try:
            names = set(os.listdir(fd))
        except OSError:
            unexpected.append(prefix or ".")
            return
        exp = children.get(prefix, {"dirs": set(), "files": {}})
        for name in sorted(names):
            rel = prefix + "/" + name if prefix else name
            if (prefix == "" and name == MANIFEST_NAME
                    and (allow_manifest or require_manifest)):
                manifest_state[0] = check_manifest(fd, manifest_bytes(revision, files))
                continue
            if prefix == "" and allow_temp and name.startswith(".tmp-"):
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    unexpected.append(rel)
                    continue
                if (stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid()
                        and st.st_nlink == 1
                        and stat.S_IMODE(st.st_mode) in (0o600, 0o700)):
                    continue
                unexpected.append(rel)
                continue
            if name in exp["dirs"]:
                try:
                    child = open_sub(fd, name, False, True)
                except Fail:
                    unexpected.append(rel)
                    continue
                try:
                    walk(child, rel)
                finally:
                    os.close(child)
            elif name in exp["files"]:
                statuses[rel] = check_file(fd, name, exp["files"][name])
            else:
                unexpected.append(rel)

    walk(base_fd, "")
    if require_manifest and manifest_state[0] != "match":
        unexpected.append(MANIFEST_NAME)
    if not require_manifest and manifest_state[0] == "drift":
        unexpected.append(MANIFEST_NAME)
    match_paths = [p for p in files if statuses[p] == "match"]
    missing_paths = [p for p in files if statuses[p] == "missing"]
    drift_paths = [p for p in files if statuses[p] == "drift"]
    if allow_missing and not require_manifest:
        pass
    return {"match": sorted(match_paths), "missing": sorted(missing_paths),
            "drift": sorted(drift_paths),
            "unexpected": sorted(set(unexpected)),
            "manifest": manifest_state[0]}


def inspect(args):
    files, revision = validate_payload(args)
    root = args.get("root")
    check_root(root)
    report = {"identity": identity(), "root_exists": False,
              "root_creatable": False, "free_bytes": 0,
              "release": {"exists": False, "matches": False, "issues": []},
              "incoming": {"exists": False, "present": [], "missing": sorted(files),
                           "drift": []},
              "current": {"present": False, "kind": None, "target": None},
              "other_releases": []}
    parent_fd, root_fd, missing = locate_root(root)
    try:
        if root_fd is None:
            info = os.fstat(parent_fd)
            mode = stat.S_IMODE(info.st_mode)
            report["root_creatable"] = (
                info.st_uid == os.geteuid() and not (mode & 0o022)
                and (mode & 0o300) == 0o300)
            disk_base = os.path.dirname(root) or "/"
        else:
            report["root_exists"] = True
            report["root_creatable"] = True
            releases = open_sub(root_fd, "releases", False, True)
            other = []
            if releases is not None:
                try:
                    names = os.listdir(releases)
                except OSError:
                    os.close(releases)
                    fail("unsafe_directory", "Cannot inspect remote releases.")
                for name in names:
                    if is_hex64(name):
                        other.append(name)
                try:
                    st = os.stat(revision, dir_fd=releases, follow_symlinks=False)
                except FileNotFoundError:
                    st = None
                except OSError:
                    st = None
                    report["release"] = {"exists": True, "matches": False,
                                         "issues": ["unsafe"]}
                if st is not None and report["release"]["exists"] is False:
                    if (not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)
                            or st.st_uid != os.geteuid()
                            or stat.S_IMODE(st.st_mode) != 0o700):
                        report["release"] = {"exists": True, "matches": False,
                                             "issues": ["unsafe"]}
                    else:
                        try:
                            rev_fd = os.open(revision, DIR_FLAGS, dir_fd=releases)
                        except OSError:
                            fail("unsafe_directory", "Cannot open remote release.")
                        try:
                            tree = verify_tree(rev_fd, files, revision,
                                               False, True, False, True)
                            issues = sorted(set(tree["drift"] + tree["unexpected"]))
                            matches = (tree["manifest"] == "match"
                                       and not tree["missing"] and not issues
                                       and len(tree["match"]) == len(files))
                            report["release"] = {
                                "exists": True, "matches": matches,
                                "issues": issues[:MAX_FILES + 2]}
                        finally:
                            os.close(rev_fd)
                os.close(releases)
            incoming = open_sub(root_fd, ".incoming", False, True)
            if incoming is not None:
                try:
                    try:
                        st = os.stat(revision, dir_fd=incoming, follow_symlinks=False)
                    except FileNotFoundError:
                        st = None
                    except OSError:
                        st = None
                        report["incoming"] = {"exists": True, "present": [],
                                              "missing": sorted(files), "drift": ["."]}
                    if st is not None and report["incoming"]["exists"] is False:
                        if (not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)
                                or st.st_uid != os.geteuid()
                                or stat.S_IMODE(st.st_mode) != 0o700):
                            report["incoming"] = {"exists": True, "present": [],
                                                  "missing": sorted(files),
                                                  "drift": ["."]}
                        else:
                            try:
                                rev_fd = os.open(revision, DIR_FLAGS, dir_fd=incoming)
                            except OSError:
                                fail("unsafe_directory", "Cannot open incoming stage.")
                            try:
                                tree = verify_tree(rev_fd, files, revision,
                                                   True, True, True, False)
                                drift = sorted(set(tree["drift"] + tree["unexpected"]))
                                if tree["manifest"] == "drift" and MANIFEST_NAME not in drift:
                                    drift.append(MANIFEST_NAME)
                                    drift.sort()
                                report["incoming"] = {
                                    "exists": True, "present": tree["match"],
                                    "missing": tree["missing"],
                                    "drift": drift[:MAX_FILES + 2]}
                            finally:
                                os.close(rev_fd)
                finally:
                    os.close(incoming)
            try:
                st = os.stat("current", dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            except OSError:
                st = None
            if st is not None:
                if stat.S_ISLNK(st.st_mode):
                    kind = "symlink"
                elif stat.S_ISDIR(st.st_mode):
                    kind = "directory"
                elif stat.S_ISREG(st.st_mode):
                    kind = "file"
                else:
                    kind = "other"
                target = None
                if kind == "symlink":
                    try:
                        target = os.readlink("current", dir_fd=root_fd)
                    except OSError:
                        target = None
                report["current"] = {"present": True, "kind": kind,
                                     "target": target}
            report["other_releases"] = sorted(other)[:MAX_FILES]
            disk_base = root
        try:
            report["free_bytes"] = int(shutil.disk_usage(disk_base).free)
        except OSError:
            fail("root_inaccessible", "Cannot inspect remote staging filesystem.")
        return report
    finally:
        if root_fd is not None:
            os.close(root_fd)
        if parent_fd is not None:
            os.close(parent_fd)


def prepare(args):
    root = args.get("root")
    check_root(root)
    root_fd = open_root(root, True)
    try:
        rel = open_sub(root_fd, "releases", True, True)
        os.close(rel)
        inc = open_sub(root_fd, ".incoming", True, True)
        os.close(inc)
        os.fsync(root_fd)
        return {"root_ready": True, "identity": identity()}
    finally:
        os.close(root_fd)


def atomic_new(revision_fd, parent_fd, name, data, mode):
    temp = ".tmp-" + os.urandom(8).hex()
    fd = None
    created = False
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=revision_fd)
        created = True
        try:
            os.fchmod(fd, mode)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    fail("remote_error", "Cannot write remote staging file.")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
            fd = None
        try:
            os.link(temp, name, src_dir_fd=revision_fd, dst_dir_fd=parent_fd,
                    follow_symlinks=False)
            created_result = True
        except FileExistsError:
            created_result = False
        try:
            os.unlink(temp, dir_fd=revision_fd)
            created = False
        except OSError:
            pass
        return created_result
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if created:
            try:
                os.unlink(temp, dir_fd=revision_fd)
            except OSError:
                pass
        raise


def put(args):
    root = args.get("root")
    revision = args.get("revision")
    path = check_rel(args.get("path"))
    size = args.get("size")
    if not is_hex64(revision) or type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
        fail("invalid_payload", "Invalid staged file request.")
    spec = check_spec({"sha256": args.get("sha256"), "mode": args.get("mode"),
                       "size": size})
    data = sys.stdin.buffer.read(size + 1)
    if len(data) != size:
        fail("size_mismatch", "Uploaded file size differs from the manifest.")
    if hashlib.sha256(data).hexdigest() != spec["sha256"]:
        fail("checksum_mismatch", "Uploaded file checksum differs from the manifest.")
    check_root(root)
    root_fd = open_root(root, False)
    incoming = None
    rev_fd = None
    parent_fd = None
    try:
        releases = open_sub(root_fd, "releases", False, True)
        if releases is not None:
            try:
                try:
                    os.stat(revision, dir_fd=releases, follow_symlinks=False)
                    fail("release_exists", "Release already exists; rerun preview.")
                except FileNotFoundError:
                    pass
            finally:
                os.close(releases)
        incoming = open_sub(root_fd, ".incoming", False, True)
        if incoming is None:
            fail("not_prepared", "Run apply to prepare remote staging.")
        rev_fd = open_sub(incoming, revision, True, True)
        parts = path.split("/")
        parent_fd = os.dup(rev_fd)
        for part in parts[:-1]:
            child = open_sub(parent_fd, part, True, True)
            os.close(parent_fd)
            parent_fd = child
        leaf = parts[-1]
        state = check_file(parent_fd, leaf, spec)
        if state == "match":
            return {"status": "present", "path": path}
        if state == "drift":
            fail("incoming_drift", "Interrupted staging file differs from the manifest.")
        if not atomic_new(rev_fd, parent_fd, leaf, data, spec["mode"]):
            state = check_file(parent_fd, leaf, spec)
            if state != "match":
                fail("incoming_drift", "Interrupted staging file differs from the manifest.")
            return {"status": "present", "path": path}
        os.fsync(parent_fd)
        os.fsync(rev_fd)
        return {"status": "stored", "path": path}
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
        if rev_fd is not None:
            os.close(rev_fd)
        if incoming is not None:
            os.close(incoming)
        os.close(root_fd)


def commit(args):
    files, revision = validate_payload(args)
    root = args.get("root")
    check_root(root)
    root_fd = open_root(root, False)
    incoming = None
    rev_fd = None
    releases = None
    try:
        incoming = open_sub(root_fd, ".incoming", False, True)
        if incoming is None:
            fail("incomplete_stage", "No incoming staging state exists.")
        try:
            st = os.stat(revision, dir_fd=incoming, follow_symlinks=False)
        except FileNotFoundError:
            fail("incomplete_stage", "No incoming staging revision exists.")
        if (not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)
                or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700):
            fail("incoming_drift", "Incoming staging directory is unsafe.")
        rev_fd = os.open(revision, DIR_FLAGS, dir_fd=incoming)
        releases = open_sub(root_fd, "releases", False, True)
        if releases is None:
            fail("not_prepared", "Remote release directory is missing.")
        try:
            existing = os.stat(revision, dir_fd=releases, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if (not stat.S_ISDIR(existing.st_mode) or stat.S_ISLNK(existing.st_mode)
                    or existing.st_uid != os.geteuid()
                    or stat.S_IMODE(existing.st_mode) != 0o700):
                fail("release_drift", "Existing remote release is unsafe.")
            ex_fd = os.open(revision, DIR_FLAGS, dir_fd=releases)
            try:
                tree = verify_tree(ex_fd, files, revision, False, True, False, True)
                matches = (tree["manifest"] == "match" and not tree["missing"]
                           and not tree["drift"] and not tree["unexpected"]
                           and len(tree["match"]) == len(files))
            finally:
                os.close(ex_fd)
            if not matches:
                fail("release_drift", "Existing remote release differs from the payload.")
            return {"status": "present", "revision": revision, "files": len(files)}
        for name in list(os.listdir(rev_fd)):
            if name.startswith(".tmp-"):
                st = os.stat(name, dir_fd=rev_fd, follow_symlinks=False)
                if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                        or st.st_nlink != 1
                        or stat.S_IMODE(st.st_mode) not in (0o600, 0o700)):
                    fail("incoming_drift", "Unexpected temporary file in stage.")
                os.unlink(name, dir_fd=rev_fd)
        tree = verify_tree(rev_fd, files, revision, False, True, False, False)
        if tree["missing"] or tree["drift"] or tree["unexpected"]:
            if tree["drift"] or tree["unexpected"]:
                fail("incoming_drift", "Incoming staging files differ from the manifest.")
            fail("incomplete_stage", "Incoming staging files are incomplete.")
        expected_manifest = manifest_bytes(revision, files)
        manifest_state = check_manifest(rev_fd, expected_manifest)
        if manifest_state == "absent":
            if not atomic_new(rev_fd, rev_fd, MANIFEST_NAME, expected_manifest, 0o600):
                fail("incoming_drift", "Manifest appeared during commit.")
            manifest_state = check_manifest(rev_fd, expected_manifest)
        if manifest_state != "match":
            fail("incoming_drift", "Incoming manifest differs from the payload.")
        final_tree = verify_tree(rev_fd, files, revision, False, True, False, True)
        if (final_tree["manifest"] != "match" or final_tree["missing"]
                or final_tree["drift"] or final_tree["unexpected"]
                or len(final_tree["match"]) != len(files)):
            fail("incoming_drift", "Incoming staging tree failed final verification.")
        os.fsync(rev_fd)
        try:
            os.rename(revision, revision, src_dir_fd=incoming, dst_dir_fd=releases)
        except OSError:
            try:
                ex_fd = os.open(revision, DIR_FLAGS, dir_fd=releases)
            except OSError:
                fail("commit_failed", "Cannot publish remote staging release.")
            try:
                tree = verify_tree(ex_fd, files, revision, False, True, False, True)
                matches = (tree["manifest"] == "match" and not tree["missing"]
                           and not tree["drift"] and not tree["unexpected"]
                           and len(tree["match"]) == len(files))
            finally:
                os.close(ex_fd)
            if not matches:
                fail("release_drift", "Existing remote release differs from the payload.")
            return {"status": "present", "revision": revision, "files": len(files)}
        os.fsync(releases)
        os.fsync(root_fd)
        return {"status": "staged", "revision": revision, "files": len(files)}
    finally:
        if releases is not None:
            os.close(releases)
        if rev_fd is not None:
            os.close(rev_fd)
        if incoming is not None:
            os.close(incoming)
        os.close(root_fd)



def observe_release(args):
    files, revision = validate_payload(args)
    expected = args.get("expected_hostname")
    actual = identity().get("hostname")
    if not isinstance(expected, str) or not expected or actual != expected:
        fail("host_mismatch", "Remote hostname does not match the expected host.")
    report = inspect(args)
    release = report["release"]
    if not report["root_exists"] or not release["exists"] or not release["matches"]:
        fail("release_mismatch", "Remote staged generation is missing or differs.")
    return {"hostname": actual, "root": args["root"], "revision": revision,
            "manifest_sha256": hashlib.sha256(manifest_bytes(revision, files)).hexdigest()}

def observe_services(args):
    import subprocess
    services = args.get("services")
    files = args.get("files")
    allowed = {"opencode-stack-storage.service", "opencode-stack-litellm.service",
               "opencode-stack-classification.service"}
    if (type(services) is not list or not services or len(services) != len(set(services))
            or any(not isinstance(name, str) or name not in allowed
                   or not isinstance(files, dict)
                   or sum(path.endswith("/" + name) for path in files) != 1
                   for name in services)):
        fail("invalid_services", "Services must be managed units in the release manifest.")
    binding = observe_release(args)
    states = {}
    for name in services:
        try:
            result = subprocess.run(
                ["/usr/bin/systemctl", "--user", "show", "--property=ActiveState",
                 "--value", "--", name], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            fail("service_unavailable", "Cannot observe remote service state.")
        state = result.stdout.decode("ascii", "strict").strip()
        if result.returncode != 0 or state not in (
                "active", "inactive", "failed", "activating", "deactivating"):
            fail("service_unavailable", "Cannot observe remote service state.")
        states[name] = state
    return dict(binding, services=states)


def observe_absent_baseline(args):
    import subprocess
    expected_host, expected_user = args.get("expected_hostname"), args.get("expected_user")
    ident = identity()
    if (ident["hostname"] != expected_host or ident["user"] != expected_user
            or ident["platform"] != "linux" or pwd is None):
        fail("host_mismatch", "Remote account or hostname does not match.")
    home = os.path.realpath(pwd.getpwuid(os.geteuid()).pw_dir)
    if args.get("home") != home:
        fail("host_mismatch", "Remote home does not match the account.")
    allowed = {"opencode-stack-storage.service", "opencode-stack-litellm.service",
               "opencode-stack-classification.service"}
    paths = args.get("file_paths")
    prefix = ".config/systemd/user/"
    if (type(paths) is not list or len(paths) != len(set(paths))
            or any(type(path) is not str or not path.startswith(prefix)
                   or path[len(prefix):] not in allowed for path in paths)):
        fail("invalid_request", "Unsupported observation paths.")
    # Descriptor-relative traversal refuses symlinks and never follows user input.
    fd = os.open(home, DIR_FLAGS)
    try:
        for part in (".config", "systemd", "user"):
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                fd = None
                break
            os.close(fd)
            fd = child
        if fd is not None:
            for name in allowed | {".opencode-stack-managed-units"}:
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                fail("baseline_not_absent", "Managed service files or state already exist.")
    finally:
        if fd is not None:
            os.close(fd)
    for name in sorted(allowed):
        try:
            result = subprocess.run(
                ["/usr/bin/systemctl", "--user", "show", "-p", "LoadState",
                 "-p", "ActiveState", "--value", "--", name],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            fail("service_unavailable", "Cannot observe remote service state.")
        lines = result.stdout.decode("ascii", "strict").splitlines()
        if result.returncode != 0 or len(lines) != 2 or lines[1] != "inactive":
            fail("baseline_not_absent", "Remote service is not confirmed inactive.")
    return {"hostname": ident["hostname"], "user": ident["user"], "home": home,
            "linux": {"status": "absent", "blocked": False, "conflict_codes": [],
                      "active": False, "healthy": False, "managed": None, "units": {}},
            "files": {path: None for path in paths}}


def verify_launcher(snapshot):
    launchers = snapshot.get("unit_launchers")
    units = snapshot.get("linux_units")
    metadata = snapshot.get("lifecycle_files")
    if (not isinstance(units, dict) or not isinstance(launchers, dict)
            or set(launchers) != set(units) or not isinstance(metadata, dict)
            or not isinstance(metadata.get("lifecycle/run-service.sh"), dict)):
        fail("invalid_payload", "Pinned launcher metadata is missing.")
    expected = metadata["lifecycle/run-service.sh"]
    for path in sorted(set(launchers.values())):
        if (not isinstance(path, str) or not path.startswith("/")
                or os.path.normpath(path) != path or os.path.basename(path) != "run-service.sh"):
            fail("invalid_path", "Invalid approved launcher path.")
        parts = path.split("/")[1:]
        fd = os.open("/", DIR_FLAGS)
        try:
            for part in parts[:-1]:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
                if not ancestor_ok(os.fstat(fd)):
                    fail("unsafe_directory", "Launcher directory is unsafe.")
            file_fd = os.open(parts[-1], FILE_FLAGS, dir_fd=fd)
            try:
                info = os.fstat(file_fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                        or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o022
                        or info.st_size != expected["size"]):
                    fail("launcher_mismatch", "Installed launcher differs from approved release.")
                digest = hashlib.sha256()
                size = 0
                while True:
                    data = os.read(file_fd, 65536)
                    if not data:
                        break
                    size += len(data)
                    if size > expected["size"]:
                        fail("launcher_mismatch", "Installed launcher differs from approved release.")
                    digest.update(data)
                after = os.fstat(file_fd)
                if (size != expected["size"] or digest.hexdigest() != expected["sha256"]
                        or (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                        != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                    fail("launcher_mismatch", "Installed launcher differs from approved release.")
            finally:
                os.close(file_fd)
        except OSError:
            fail("launcher_mismatch", "Approved launcher is missing or unsafe.")
        finally:
            os.close(fd)


def verify_vendor_timeout_dropin(path):
    expected_path = "/usr/lib/systemd/user/service.d/10-timeout-abort.conf"
    if path != expected_path:
        return False
    fd = os.open("/", DIR_FLAGS)
    try:
        parts = path.split("/")[1:]
        for part in parts[:-1]:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid != 0 or info.st_mode & 0o022:
                return False
        file_fd = os.open(parts[-1], FILE_FLAGS, dir_fd=fd)
        try:
            info = os.fstat(file_fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or info.st_mode & 0o022 or info.st_size > 4096):
                return False
            with os.fdopen(os.dup(file_fd), "rb") as stream:
                content = stream.read(4097)
            if len(content) > 4096:
                return False
            settings = [line.strip() for line in content.splitlines()
                        if line.strip() and not line.lstrip().startswith((b"#", b";"))]
            return settings == [b"[Service]", b"TimeoutStopFailureMode=abort"]
        finally:
            os.close(file_fd)
    except OSError:
        return False
    finally:
        os.close(fd)


def verify_no_dropins(snapshot):
    import subprocess
    units = snapshot.get("linux_units")
    allowed = {"opencode-stack-storage.service", "opencode-stack-litellm.service",
               "opencode-stack-classification.service"}
    if not isinstance(units, dict) or not units or not set(units) <= allowed:
        fail("invalid_payload", "Invalid managed unit set.")
    for name in sorted(units):
        try:
            result = subprocess.run(
                ["/usr/bin/systemctl", "--user", "show", "--property=DropInPaths",
                 "--value", "--", name], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            fail("service_unavailable", "Cannot inspect effective unit overrides.")
        if result.returncode != 0 or len(result.stdout) > 16384:
            fail("unit_override", "Managed unit has overrides or cannot be inspected.")
        paths = result.stdout.decode("ascii", errors="replace").split()
        if paths and (len(paths) != 1 or not verify_vendor_timeout_dropin(paths[0])):
            fail("unit_override", "Managed unit has overrides or cannot be inspected.")


def observe_installed(args, *, owned=False):
    import base64
    ident = identity()
    if (ident["hostname"] != args.get("expected_hostname")
            or ident["user"] != args.get("expected_user") or pwd is None
            or ident["platform"] != "linux"
            or os.path.realpath(pwd.getpwuid(os.geteuid()).pw_dir) != args.get("home")):
        fail("host_mismatch", "Remote account, hostname or home does not match.")
    snapshot = args.get("stage_snapshot")
    names = ("install_inventory", "managed_jobs", "service_lifecycle",
             "preview_install", "install_plan", "linux_services")
    if not isinstance(snapshot, dict):
        fail("invalid_payload", "Pinned lifecycle snapshot is required.")
    metadata = snapshot.get("lifecycle_files")
    artifacts = tuple(name + ".py" for name in names) + ("run-service.sh",)
    if not isinstance(metadata, dict) or set(metadata) != {"lifecycle/" + name for name in artifacts}:
        fail("invalid_payload", "Invalid pinned lifecycle metadata.")
    raw = sys.stdin.buffer.read(8000001)
    if len(raw) > 8000000:
        fail("invalid_payload", "Lifecycle input exceeds limit.")
    try:
        encoded = json.loads(raw.decode("ascii"))
        if not isinstance(encoded, dict) or set(encoded) != set(artifacts):
            fail("invalid_payload", "Invalid lifecycle input.")
        bundle = {name: base64.b64decode(value, validate=True) for name, value in encoded.items()}
        for name, data in bundle.items():
            spec = metadata["lifecycle/" + name]
            if (not isinstance(spec, dict) or spec.get("mode") != 0o600
                    or spec.get("size") != len(data)
                    or spec.get("sha256") != hashlib.sha256(data).hexdigest()):
                fail("invalid_payload", "Lifecycle input differs from pinned manifest.")
        operation = args.get("owned_operation") if owned else args.get("read_only_operation", "observe")
        if operation not in (OWNED_OPERATIONS if owned else ("observe", "check_ports")):
            fail("invalid_operation", "Unsupported operation on the verified lifecycle channel.")
        if operation == "check_ports":
            verify_launcher(snapshot)
            verify_no_dropins(snapshot)
        return execute_verified_bundle(
            files=bundle, expected_digest=args["bundle_digest"],
            expected_hostname=args["expected_hostname"], expected_user=args["expected_user"],
            home=args["home"], operation=operation, plan=args["plan"],
            snapshot=snapshot, file_paths=args.get("file_paths", []),
            owned=args.get("owned") if owned else None)
    except Fail:
        raise
    except Exception:
        if owned:
            fail("owned_lifecycle_failed", "Cannot verify or recover the remote owned snapshot.")
        fail("observation_failed", "Cannot verify remote installed baseline.")


def linux_lifecycle(args):
    files, revision = validate_payload(args)
    ident = identity()
    if (ident["hostname"] != args.get("expected_hostname")
            or ident["user"] != args.get("expected_user") or pwd is None
            or ident["platform"] != "linux"
            or os.path.realpath(pwd.getpwuid(os.geteuid()).pw_dir) != args.get("home")):
        fail("host_mismatch", "Remote account, hostname or home does not match.")
    operation = args.get("operation")
    if operation not in ("observe", "activate", "recover", "restore"):
        fail("invalid_operation", "Unsupported lifecycle operation.")
    observe_release(args)
    snapshot = args.get("stage_snapshot")
    if not isinstance(snapshot, dict) or snapshot.get("ssh_stage_files") != files:
        fail("invalid_payload", "Staged lifecycle manifest differs from pinned snapshot.")
    metadata = snapshot.get("lifecycle_files")
    names = ("install_inventory", "managed_jobs", "service_lifecycle",
             "preview_install", "install_plan", "linux_services")
    if (not isinstance(metadata, dict)
            or set(metadata) != ({"lifecycle/" + name + ".py" for name in names} | {"lifecycle/run-service.sh"})
            or any(files.get(path) != spec for path, spec in metadata.items())):
        fail("invalid_payload", "Lifecycle bundle differs from pinned snapshot.")
    if operation != "observe":
        verify_launcher(snapshot)
        verify_no_dropins(snapshot)
    root_fd = open_root(args["root"])
    releases = release = bundle_fd = None
    try:
        releases = open_sub(root_fd, "releases")
        release = open_sub(releases, revision) if releases is not None else None
        bundle_fd = open_sub(release, "lifecycle") if release is not None else None
        if bundle_fd is None:
            fail("release_mismatch", "Lifecycle bundle is missing.")
        bundle = {}
        for filename in tuple(name + ".py" for name in names) + ("run-service.sh",):
            spec = metadata["lifecycle/" + filename]
            if check_file(bundle_fd, filename, spec) != "match":
                fail("release_mismatch", "Lifecycle bundle differs from manifest.")
            fd = os.open(filename, FILE_FLAGS, dir_fd=bundle_fd)
            try:
                data = bytearray()
                while len(data) <= spec["size"]:
                    chunk = os.read(fd, min(65536, spec["size"] + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                if len(data) != spec["size"] or hashlib.sha256(data).hexdigest() != spec["sha256"]:
                    fail("release_mismatch", "Lifecycle bundle changed while reading.")
                bundle[filename] = bytes(data)
            finally:
                os.close(fd)
        stage_name = args.get("stage_name")
        if (not isinstance(stage_name, str) or not stage_name
                or "/" in stage_name or stage_name in (".", "..")):
            fail("invalid_path", "Invalid staged unit directory.")
        stage_path = os.path.join(args["root"], "releases", revision, stage_name)
        kwargs = {"files": bundle, "expected_digest": args["bundle_digest"],
                  "expected_hostname": args["expected_hostname"], "expected_user": args["expected_user"],
                  "home": args["home"], "operation": operation, "plan": args["plan"],
                  "stage": stage_path, "snapshot": args.get("operation_snapshot", snapshot),
                  "file_paths": args.get("file_paths", []), "upgrade": args.get("upgrade", False),
                  "release_revision": args.get("release_revision"),
                  "allow_plan_change": args.get("allow_plan_change", False)}
        return execute_verified_bundle(**kwargs)
    finally:
        for fd in (bundle_fd, release, releases, root_fd):
            if fd is not None:
                os.close(fd)


def main():
    try:
        if len(sys.argv) != 3:
            fail("invalid_request", "Invalid staging request.")
        operation = sys.argv[1]
        args = json.loads(sys.argv[2])
        if type(args) is not dict:
            fail("invalid_request", "Invalid staging request.")
        if operation == "inspect":
            result = inspect(args)
        elif operation == "observe_release":
            result = observe_release(args)
        elif operation == "observe_services":
            result = observe_services(args)
        elif operation == "observe_absent_baseline":
            result = observe_absent_baseline(args)
        elif operation == "linux_lifecycle":
            result = linux_lifecycle(args)
        elif operation == "observe_installed":
            result = observe_installed(args)
        elif operation == "owned_lifecycle":
            result = observe_installed(args, owned=True)
        elif operation == "prepare":
            result = prepare(args)
        elif operation == "put":
            result = put(args)
        elif operation == "commit":
            result = commit(args)
        else:
            fail("invalid_operation", "Unsupported staging operation.")
        sys.stdout.write(json.dumps({"ok": True, "result": result}, sort_keys=True,
                                    separators=(",", ":"), ensure_ascii=True) + "\n")
        return 0
    except Fail as exc:
        sys.stdout.write(json.dumps({"ok": False, "code": exc.code,
                                     "message": exc.message}, sort_keys=True,
                                    ensure_ascii=True) + "\n")
        return 3
    except Exception:
        sys.stdout.write(json.dumps({"ok": False, "code": "remote_error",
                                     "message": "Remote staging operation failed."},
                                    sort_keys=True, ensure_ascii=True) + "\n")
        return 3


if __name__ == "__main__":
    sys.exit(main())
'''


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan",
        "--input",
        dest="plan",
        required=True,
        help="Placement plan JSON path, or - for stdin",
    )
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--host", help="Remote host id from the plan when more than one exists")
    parser.add_argument(
        "--destination",
        help="Explicit SSH destination such as user@host or host (required for remote plans)",
    )
    parser.add_argument("--port", type=int, help="Optional SSH port")
    parser.add_argument("--known-hosts", help="Optional absolute known_hosts path for strict host checks")
    parser.add_argument("--source", help="Local source root containing the approved files")
    parser.add_argument(
        "--file",
        dest="files",
        action="append",
        default=[],
        help="Approved source-relative file to stage; repeat for each file",
    )
    parser.add_argument("--remote-root", help="Absolute remote staging root directory")
    parser.add_argument("--apply", action="store_true", help="Stage after an approved preview")
    parser.add_argument("--preview-digest", help="preview_digest from a current preview report")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.apply and not args.preview_digest:
        parser.error("--apply requires --preview-digest from a current preview report")
    if not args.apply and args.preview_digest:
        parser.error("--preview-digest requires --apply")
    try:
        plan = install_plan.load_plan(args.plan)
    except (install_plan.PlanError, OSError, ValueError):
        parser.error("--plan must be a safe readable JSON plan object")
    common = {
        "destination": args.destination,
        "source": args.source,
        "approved_files": args.files,
        "remote_root": args.remote_root,
        "host": args.host,
        "port": args.port,
        "known_hosts": args.known_hosts,
    }
    try:
        if args.apply:
            report = apply(
                plan,
                args.home,
                expected_preview_digest=args.preview_digest,
                **common,
            )
        else:
            report = preview(plan, args.home, **common)
    except install_plan.PlanError:
        parser.error("--plan must be a safe readable JSON plan object")
    except StageError as exc:
        parser.error(exc.message)
    except (OSError, ValueError):
        parser.error("--home must be an absolute, accessible directory without symlink traversal")
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    if report.get("blocked") or report.get("status") == "blocked":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
