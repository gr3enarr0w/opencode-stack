#!/usr/bin/python3 -I
"""Root-owned, host-local release transactions for the existing Forge gateway."""
from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import socket
import stat
import subprocess
import sys

UNIT = "forge-litellm.service"
ACCOUNT = "forge-litellm"
ROOT = Path("/opt/forge-litellm")
LIVE = ROOT / "subscription-v1"
STORE = Path("/var/lib/opencode-forge-release")
HELPER = "/usr/local/libexec/opencode-forge-release"
PYTHON_LINK = ROOT / "venv/bin/python"
PYTHON = ROOT / "python/bin/python3.12"
FRAGMENT = "/etc/systemd/system/" + UNIT
DROP_INS = frozenset((
    "/usr/lib/systemd/system/service.d/10-timeout-abort.conf",
    "/run/systemd/system.control/forge-litellm.service.d/50-IPAddressAllow.conf",
    *("/etc/systemd/system/forge-litellm.service.d/" + name
      for name in ("60-go.conf", "70-stream.conf", "80-auto.conf")),
))
OWNED = ("active.json", "gateway.py")
LIMIT = 10_000_000
HEX = re.compile(r"[0-9a-f]{64}")
REVISION = re.compile(r"[0-9a-f]{40}")
NAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
OPERATIONS = frozenset(("observe", "preview", "activate", "recover", "restore",
                        "backup_owned", "observe_owned", "check_owned",
                        "restore_owned", "verify_owned"))


class ServiceError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ServiceError(message)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def digest(value):
    return sha256(encode(value)).hexdigest()


def load(raw):
    def unique(pairs):
        value = dict(pairs)
        require(len(value) == len(pairs), "Duplicate Forge release metadata.")
        return value
    return json.loads(raw, object_pairs_hook=unique)


def matches(expression, value):
    return isinstance(value, str) and expression.fullmatch(value) is not None


def validate_approval(value):
    require(isinstance(value, dict) and set(value) == {
        "version", "unit", "hostname", "account", "previous_revision", "release_revision",
        "policy", "previous", "desired",
    } and type(value["version"]) is int and value["version"] == 1 and value["unit"] == UNIT
        and matches(HOST, value["hostname"]) and matches(NAME, value["account"])
        and matches(REVISION, value["previous_revision"]) and matches(REVISION, value["release_revision"])
        and value["previous_revision"] != value["release_revision"] and matches(HEX, value["policy"]),
        "Invalid Forge system service approval.")
    for generation in ("previous", "desired"):
        files = value[generation]
        require(isinstance(files, dict) and set(files) == set(OWNED)
                and all(matches(HEX, item) for item in files.values()),
                "Forge release files are outside the approved service ownership.")
    require(value["previous"] != value["desired"], "Forge release has no owned file changes.")
    return value


def dir_at(stack, parent, name, uid, *, private=False, ancestor=False):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    mode = stat.S_IMODE(info.st_mode)
    owned = info.st_uid == uid and (mode == 0o700 if private else not mode & 0o022)
    fixture_ancestor = ancestor and uid != 0 and info.st_uid == 0 and (
        not mode & 0o022 or bool(mode & stat.S_ISVTX))
    require(owned or fixture_ancestor,
            "Unsafe Forge service directory ownership.")
    return fd


def open_dir(stack, path, uid, *, private=False):
    fd = dir_at(stack, None, "/", 0)
    for index, name in enumerate(path.parts[1:], start=1):
        final = index == len(path.parts) - 1
        fd = dir_at(stack, fd, name, uid, private=private and final, ancestor=not final)
    return fd


def read_file(parent, name, uid, *, mode=None, limit=LIMIT):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        permissions = stat.S_IMODE(info.st_mode)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_nlink == 1
                and permissions <= 0o777 and not permissions & 0o022
                and (uid != 0 or info.st_gid == 0)
                and (mode is None or mode == permissions),
                "Unsafe Forge service file ownership.")
        raw = stream.read(limit + 1)
        after = os.fstat(fd)
        require(len(raw) <= limit and (info.st_size, info.st_ctime_ns, info.st_mtime_ns)
                == (after.st_size, after.st_ctime_ns, after.st_mtime_ns),
                "Forge service file changed while reading.")
        return raw, permissions


def replace_file(parent, name, raw, mode, *, retain_label=False):
    scratch = ".forge-release-" + token_hex(12)
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if retain_label and sys.platform == "linux":
                source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                try:
                    attributes = os.listxattr(source)
                    require(set(attributes) <= {"security.selinux"}, "Unsupported Forge file metadata.")
                    for key in attributes:
                        value = os.getxattr(source, key)
                        if key not in os.listxattr(fd) or os.getxattr(fd, key) != value:
                            os.setxattr(fd, key, value)
                finally:
                    os.close(source)
            os.fchmod(fd, mode)
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
        os.replace(scratch, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(scratch, dir_fd=parent)
        except FileNotFoundError:
            pass


def systemctl(*args):
    result = subprocess.run(
        ["/usr/bin/systemctl", *args, "--", UNIT], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45, check=False,
        env={"PATH": "/usr/sbin:/usr/bin", "LANG": "C", "SYSTEMD_PAGER": "cat"},
    )
    require(result.returncode == 0 and len(result.stdout) <= 64_000,
            "Forge system service operation failed.")
    return result.stdout.decode("utf-8")


def inspect_policy():
    """Observe the running unit and pin its effective execution policy."""
    identity = {
        "Id": UNIT, "LoadState": "loaded", "FragmentPath": FRAGMENT,
        "User": ACCOUNT, "Group": ACCOUNT, "WorkingDirectory": str(ROOT),
        "DynamicUser": "yes", "Type": "simple", "NeedDaemonReload": "no",
        "RootDirectory": "", "RootImage": "",
    }
    keys = (*identity, "DropInPaths", "ExecStart", "ActiveState", "SubState", "InvocationID")
    lines = systemctl("show", *("--property=" + key for key in keys)).splitlines()
    values = dict(line.split("=", 1) for line in lines)
    require(len(lines) == len(keys) and set(values) == set(keys)
            and all(values[key] == value for key, value in identity.items()),
            "Forge system service identity differs.")
    command = f"{{ path={PYTHON_LINK} ; argv[]={PYTHON_LINK} -IB {LIVE / 'gateway.py'} ; ignore_errors=no ; "
    execution = values["ExecStart"]
    require(execution.startswith(command) and execution.endswith(" }")
            and "{" not in execution[len(command):] and "}" not in execution[len(command):-2],
            "Forge system service launcher differs.")
    drop_ins = values["DropInPaths"].split()
    require(len(drop_ins) == len(DROP_INS) and set(drop_ins) == DROP_INS,
            "Forge system service drop-ins differ.")
    fingerprints = {}
    for path in (Path(FRAGMENT), *map(Path, drop_ins), PYTHON, LIVE / "opencode_stream.py"):
        with ExitStack() as stack:
            parent = open_dir(stack, path.parent, 0)
            raw, mode = read_file(parent, path.name, 0, limit=64_000_000 if path == PYTHON else LIMIT)
            fingerprints[str(path)] = [sha256(raw).hexdigest(), mode]
    with ExitStack() as stack:
        parent = open_dir(stack, PYTHON_LINK.parent, 0)
        info = os.stat(PYTHON_LINK.name, dir_fd=parent, follow_symlinks=False)
        require(stat.S_ISLNK(info.st_mode) and info.st_uid == 0 and info.st_gid == 0
                and os.readlink(PYTHON_LINK.name, dir_fd=parent) == "../../python/bin/python3.12",
                "Forge system service interpreter differs.")
    active = values["ActiveState"] == "active" and values["SubState"] == "running"
    invocation = values["InvocationID"]
    require(not active or bool(re.fullmatch(r"(?!0{32})[0-9a-f]{32}", invocation)),
            "Forge service process identity is unavailable.")
    return (digest({"unit": identity, "command": command, "drop_ins": drop_ins,
                    "files": fingerprints}),
            active, invocation)


def file_hashes(files):
    return {name: sha256(raw).hexdigest() for name, raw in files.items()}


def transact(request, *, store=STORE, live=LIVE, uid=0, hostname=None, account=None,
             policy_probe=inspect_policy, restart=None):
    """Use a root-approved release and return controller-safe metadata only."""
    require(isinstance(request, dict) and set(request) <= {"operation", "approval", "receipt"}
            and isinstance(request.get("operation"), str) and request["operation"] in OPERATIONS
            and matches(HEX, request.get("approval")), "Invalid Forge release operation.")
    operation = request["operation"]
    approval_id = request["approval"]
    file_modes = 0o644
    with ExitStack() as stack:
        store_fd = open_dir(stack, store, uid, private=True)
        fcntl.flock(store_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        approvals = dir_at(stack, store_fd, "approvals", uid, private=True)
        source = dir_at(stack, approvals, approval_id, uid, private=True)
        approval = validate_approval(load(read_file(source, "approval.json", uid, mode=0o600)[0]))
        require(digest(approval) == approval_id and approval["hostname"] == hostname
                and approval["account"] == account, "Forge release approval identity differs.")
        desired = {name: read_file(source, name, uid, mode=0o600)[0] for name in OWNED}
        require(file_hashes(desired) == approval["desired"], "Forge release objects differ from approval.")
        live_fd = open_dir(stack, live, uid)
        inode = os.fstat(live_fd)
        identity = {"approval": approval_id, "directory": [inode.st_dev, inode.st_ino]}
        policy, active, invocation = policy_probe()
        require(policy == approval["policy"], "Forge service policy differs from approval.")
        current = {name: read_file(live_fd, name, uid, mode=file_modes)[0] for name in OWNED}
        actual = file_hashes(current)
        paths = {name: {"state": "regular", "sha256": actual[name], "mode": file_modes,
                        "size": len(current[name])} for name in OWNED}
        is_previous = actual == approval["previous"]
        is_desired = actual == approval["desired"]
        require(all(actual[name] in (approval["previous"][name], approval["desired"][name])
                    for name in OWNED), "Forge owned files changed since approval.")

        backups = dir_at(stack, store_fd, "backups", uid, private=True)
        try:
            target = dir_at(stack, backups, approval_id, uid, private=True)
        except FileNotFoundError:
            target = None
        if operation == "backup_owned" and target is None:
            require(is_previous and active, "Forge baseline is not active and verified.")
            os.mkdir(approval_id, 0o700, dir_fd=backups)
            os.fsync(backups)
            target = dir_at(stack, backups, approval_id, uid, private=True)
        previous = None
        pending = None
        if target is not None:
            try:
                receipt_raw = read_file(target, "receipt.json", uid, mode=0o600)[0]
            except FileNotFoundError:
                require(operation in ("observe", "preview", "backup_owned") and is_previous and active,
                        "Forge backup receipt is missing.")
                if operation == "backup_owned":
                    require(set(os.listdir(target)) <= set(OWNED), "Unexpected Forge backup objects.")
                    for name, raw in current.items():
                        replace_file(target, name, raw, 0o600)
                    receipt_raw = encode(identity)
                    replace_file(target, "receipt.json", receipt_raw, 0o600)
                else:
                    receipt_raw = None
            if receipt_raw is not None:
                require(load(receipt_raw) == identity, "Forge backup identity differs.")
                previous = {name: read_file(target, name, uid, mode=0o600)[0] for name in OWNED}
                require(file_hashes(previous) == approval["previous"], "Forge backup objects differ.")
                try:
                    pending = load(read_file(target, "pending.json", uid, mode=0o600)[0])
                    require(pending in ("desired", "previous"), "Invalid Forge transaction state.")
                except FileNotFoundError:
                    pass

        if operation == "observe":
            require((is_previous and pending is None) or previous is not None,
                    "Forge service state has no verified transaction.")
            generation = "previous" if is_previous else "desired"
            revision = approval["previous_revision" if is_previous else "release_revision"]
            healthy = active and pending is None and (is_previous or is_desired)
            return {"linux": {"status": "active" if healthy else "interrupted", "blocked": False,
                              "conflict_codes": [], "active": active, "healthy": healthy,
                              "managed": {"phase": "applied", "active": active,
                                          "pending": [pending] if pending else [],
                                          "plan_digest": digest(approval[generation]),
                                          "release_revision": revision},
                              "units": {UNIT: {"owned": True,
                                               "manager_state": "active" if active else "inactive"}}},
                    "files": {name: {"sha256": actual[name], "mode": file_modes} for name in OWNED}}
        if operation == "preview":
            require(is_previous and active and pending is None, "Forge baseline is not active and verified.")
            return {"status": "ready", "blocked": False, "applied": False}
        if operation == "observe_owned":
            require(previous is not None, "Forge backup receipt is missing.")
            return {"paths": paths}

        require(previous is not None, "Forge backup receipt is missing.")
        receipt = sha256(receipt_raw).hexdigest()
        if operation == "backup_owned":
            require(is_previous and active and pending is None, "Forge baseline changed since backup.")
            return {"receipt": receipt, "paths": paths}
        if operation in ("check_owned", "restore_owned", "verify_owned"):
            require(request.get("receipt") == receipt, "Forge backup receipt differs.")
            if operation == "check_owned":
                return {"verified": True}
            require(is_previous and active and pending is None, "Forge baseline has not been restored.")
            return {"preserved": []} if operation == "restore_owned" else {"verified": True}

        generation = {"activate": "desired", "restore": "previous", "recover": pending}[operation]
        if generation is None or (pending is None and active and
                                  (is_previous if generation == "previous" else is_desired)):
            return {"status": "active", "blocked": False, "applied": False}
        require(operation != "activate" or (is_previous and active and pending is None),
                "Forge activation requires the verified prior release.")
        # Persist intent before replacement. Recovery accepts only the two
        # approved versions of every file and restarts even after a partial write.
        replace_file(target, "pending.json", encode(generation), 0o600)
        payload = previous if generation == "previous" else desired
        for name in OWNED:
            latest = read_file(live_fd, name, uid, mode=file_modes)[0]
            require(sha256(latest).hexdigest() == actual[name], "Forge owned files changed during switch.")
            if latest != payload[name]:
                replace_file(live_fd, name, payload[name], file_modes, retain_label=True)
        require(policy_probe()[0] == policy, "Forge service policy changed during switch.")
        (restart or (lambda: systemctl("restart")))()
        final_policy, final_active, final_invocation = policy_probe()
        require(final_policy == policy and final_active and final_invocation and final_invocation != invocation,
                "Forge system service restart did not verify.")
        require(file_hashes({name: read_file(live_fd, name, uid, mode=file_modes)[0] for name in OWNED})
                == approval[generation], "Forge release changed during restart.")
        os.unlink("pending.json", dir_fd=target)
        os.fsync(target)
        return {"status": "active", "blocked": False, "applied": True}


def main():
    try:
        require(sys.platform == "linux" and os.getuid() == os.geteuid() == 0,
                "Forge release helper requires its installed root context.")
        if sys.argv[1:] == ["--inspect-policy"]:
            print(inspect_policy()[0])
            return 0
        require(len(sys.argv) == 1, "Unexpected Forge release arguments.")
        import pwd
        account = os.environ.get("SUDO_USER")
        require(matches(NAME, account) and os.environ.get("SUDO_UID") == str(pwd.getpwnam(account).pw_uid)
                and account != "root", "Forge release helper requires an authenticated login account.")
        raw = sys.stdin.buffer.read(8193)
        require(len(raw) <= 8192, "Forge release request exceeds limit.")
        result = transact(load(raw), hostname=socket.gethostname(), account=account)
        reply = {"ok": True, "result": result}
    except ServiceError as exc:
        reply = {"ok": False, "code": "forge_release_refused", "message": str(exc)}
    except (OSError, ValueError, KeyError, RecursionError, subprocess.SubprocessError):
        reply = {"ok": False, "code": "forge_release_failed",
                 "message": "Cannot verify or recover the Forge system release."}
    print(encode(reply).decode("ascii"))
    return 0 if reply["ok"] else 3


if __name__ == "__main__":
    sys.exit(main())
