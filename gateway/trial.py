#!/usr/bin/env python3
"""Launch an isolated, persistent OpenCode trial."""

import argparse
import base64
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import tempfile

if __package__:
    from .install_inventory import open_home, validate_backup
else:
    sys.dont_write_bytecode = True
    from install_inventory import open_home, validate_backup

CONFIG = "config/opencode/opencode.json"
LOCK = ".trial.lock"
TRIAL_PARENT = (".local", "share", "opencode-stack")
STORAGE = ("data", "cache", "state")
TRIAL_ENTRIES = {"trial.json", "config", *STORAGE}
STAGE_NAME = re.compile(r"\.trial-[A-Za-z0-9_-]+")
STAGE_TEMP_NAME = re.compile(r"\.trial-[a-z0-9_]{8}")
STAGE_LAYOUT = {
    (): {"config", "data", "cache", "state", "trial.json"},
    ("config",): {"opencode"},
    ("config", "opencode"): {"opencode.json"},
    ("data",): set(),
    ("cache",): set(),
    ("state",): set(),
}
STAGE_FILES = {(): {"trial.json"}, ("config", "opencode"): {"opencode.json"}}
NPM_CACHE = "npm"
DISCARD_LAYOUT = {
    (): TRIAL_ENTRIES,
    ("config",): {"opencode"},
    ("cache",): {"opencode", NPM_CACHE, "yarn"},
    ("data",): {"opencode", "opentui", "yarn"},
    ("state",): {"opencode"},
    ("cache", "yarn"): {"v6"},
    ("cache", "yarn", "v6"): {".tmp"},
    ("cache", "yarn", "v6", ".tmp"): set(),
    ("data", "yarn"): {"global"},
    ("data", "yarn", "global"): set(),
}
QUARANTINE = "trial.discarded"
ORDINARY_URL = "http://127.0.0.1:4412/v1"
ADOPTION_BACKUP = ".opencode-stack-adoption.json"
PROFILE = "opencode.json"
PROFILE_LIMIT = 1024 * 1024
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def client_config(url):
    return {
        "model": "local-gateway/auto",
        "enabled_providers": ["local-gateway"],
        "providers": {
            "local-gateway": {
                "name": "Local Gateway",
                "package": "@opencode/ai/providers/openai-compatible",
                "models": {
                    "auto": {
                        "name": "Auto",
                        "capabilities": {"input": ["text"], "output": ["text"], "tools": True},
                    }
                },
                "env": ["OPENCODE_GATEWAY_KEY"],
                "settings": {"apiKey": "{env:OPENCODE_GATEWAY_KEY}", "baseURL": url},
            }
        },
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
        ],
    }


def loopback_port(url):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", url)
    return int(match[1]) if match and int(match[1]) <= 65535 else None


def validate_url(url):
    if loopback_port(url) in (None, 4412):
        raise ValueError(
            "set OPENCODE_TRIAL_GATEWAY_URL to a dedicated http://127.0.0.1:PORT/v1 (not port 4412)"
        )
    return url


def config_bytes(url):
    return (json.dumps(client_config(url), indent=2) + "\n").encode()


def delegation_preflight(url):
    """Describe the effective trial launch without reading or changing user secrets."""
    return (
        "Delegation preflight: "
        f"agent=build; model={client_config(url)['model']}; "
        "roles=none (no project roles loaded); "
        "permissions=default trial profile (no permission overrides); "
        "tools=default native tools; subagent=unavailable; delegation=disabled; "
        "project configuration=disabled and isolated."
    )


def ownership_record(raw):
    return {"version": 1, "digest": hashlib.sha256(raw).hexdigest()}


@contextmanager
def trial_parent(home, create):
    with ExitStack() as stack:
        parent = open_home(home)
        stack.callback(os.close, parent)
        check_owned(os.fstat(parent))
        for part in TRIAL_PARENT:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            parent = os.open(part, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
            check_owned(os.fstat(parent))
        check_private(os.fstat(parent), "parent")
        yield parent


def check_owned(info):
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("untrusted trial ownership or permissions")


def check_private(info, label):
    if info.st_mode & 0o077:
        raise ValueError(f"trial {label} is not private")


def entry_info(parent, name):
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


@contextmanager
def trial_lock(parent, create):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(LOCK, flags | (os.O_CREAT if create else 0), 0o600, dir_fd=parent)
    try:
        info = os.fstat(fd)
        check_owned(info)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid or linked trial lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield info
    finally:
        os.close(fd)


def read_trial_file(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        check_owned(info)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid or linked trial file")
        raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError("oversized trial metadata")
        return raw


def validate_trial(root, url):
    with ExitStack() as stack:
        def directory(parent, name, private=False):
            fd = os.open(name, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            check_owned(info)
            if private:
                check_private(info, "directory")
            return fd

        check_owned(os.fstat(root))
        check_private(os.fstat(root), "directory")
        config = directory(directory(root, "config", private=True), "opencode", private=True)
        for folder in STORAGE:
            storage = directory(root, folder, private=True)
            # Client storage directories may not exist until after launch.
            for name in sorted(DISCARD_LAYOUT[(folder,)]):
                if entry_info(storage, name) is not None:
                    directory(storage, name)
        raw = read_trial_file(config, "opencode.json")
        manifest = json.loads(read_trial_file(root, "trial.json"))
        if (
            raw != config_bytes(url)
            or type(manifest) is not dict
            or type(manifest.get("version")) is not int
            or manifest != ownership_record(raw)
        ):
            raise ValueError("trial configuration has changed")


def validate_existing_trial(parent, url):
    root = os.open("trial", DIR_FLAGS, dir_fd=parent)
    try:
        validate_trial(root, url)
    finally:
        os.close(root)


def existing_trial_parent(home):
    """Return an owned trial parent without creating any path components."""
    fd = open_home(home)
    try:
        check_owned(os.fstat(fd))
        for part in TRIAL_PARENT:
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                fd = None
                return None
            os.close(fd)
            fd = child
            check_owned(os.fstat(fd))
        check_private(os.fstat(fd), "parent")
        parent = fd
        fd = None
        return parent
    finally:
        if fd is not None:
            os.close(fd)


def preflight_trial(home, url):
    """Check trial conflicts and verified staging without changing the home."""
    parent = existing_trial_parent(home)
    if parent is None:
        return {"state": "fresh", "verified_interrupted_staging": []}
    try:
        check_owned(os.fstat(parent))
        if entry_info(parent, LOCK) is not None:
            with trial_lock(parent, create=False):
                pass
        has_trial = entry_info(parent, "trial") is not None
        if has_trial:
            validate_existing_trial(parent, url)
        staging = staging_snapshots(parent, url)
        state = "existing" if has_trial else "staging" if staging else "fresh"
        return {"state": state, "verified_interrupted_staging": sorted(staging)}
    finally:
        os.close(parent)


def preflight_report(home, url):
    state = preflight_trial(home, url)
    key = os.environ.get("OPENCODE_TRIAL_GATEWAY_KEY", "")
    overrides = ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT",
                 "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")
    return {
        "mode": "preflight",
        "gateway_url": url,
        "gateway_key": "present" if key.strip() else "missing",
        "trial_state": state["state"],
        "verified_interrupted_staging": state["verified_interrupted_staging"],
        "isolation": {
            "trial_home": ".local/share/opencode-stack/trial",
            "trial_config": ".local/share/opencode-stack/trial/config/opencode/opencode.json",
            "trial_data": ".local/share/opencode-stack/trial/data",
            "trial_cache": ".local/share/opencode-stack/trial/cache",
            "trial_state": ".local/share/opencode-stack/trial/state",
            "trial_npm_cache": ".local/share/opencode-stack/trial/cache/npm",
            "ordinary_paths": [".config/opencode", ".local/state/opencode", ".config/rex/gateway"],
            "ignored_client_overrides": sorted(name for name in overrides if os.environ.get(name)),
            "same_os_account_limit": (
                "Trial isolation keeps private paths under the current OS account; "
                "same-account tools can still access other files and working directories."
            ),
            "separate_services": (
                "The trial uses a dedicated, already-running LiteLLM endpoint and does not provision "
                "or share LiteLLM, Engram memory, MCP grants, plugins, or logs."
            ),
            "not_imported": (
                "Existing OpenCode configuration, accounts, sessions, grants, plugins, and memory "
                "are not imported."
            ),
        },
    }


def prepare_trial(home, url):
    preflight_trial(home, url)
    base = home.joinpath(*TRIAL_PARENT)
    path = base / "trial"
    raw = config_bytes(url)
    with trial_parent(home, create=True) as parent, trial_lock(parent, create=True):
        if entry_info(parent, "trial") is not None:
            validate_existing_trial(parent, url)
        cleanup_staging(parent, url)
        if entry_info(parent, "trial") is None:
            temp = Path(tempfile.mkdtemp(prefix=".trial-", dir=base))
            try:
                for folder in ("config", "config/opencode", *STORAGE):
                    (temp / folder).mkdir(mode=0o700)
                (temp / CONFIG).write_bytes(raw)
                (temp / "trial.json").write_text(json.dumps(ownership_record(raw)) + "\n")
                os.rename(temp, path)
            finally:
                if temp.exists():
                    shutil.rmtree(temp)
        validate_existing_trial(parent, url)
    return path


def discard_snapshot(parent, url):
    """Verify ownership and fingerprint the tree without reading session contents."""
    if entry_info(parent, "trial") is None:
        raise ValueError("no trial to discard")
    root = os.open("trial", DIR_FLAGS, dir_fd=parent)
    snapshot = {}
    device = os.fstat(parent).st_dev

    def fingerprint(info):
        check_owned(info)
        if info.st_dev != device or not (
            stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        ):
            raise ValueError("invalid or linked trial contents")
        return (info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def walk(fd, path):
        snapshot[path] = fingerprint(os.fstat(fd))
        names = set(os.listdir(fd))
        allowed = DISCARD_LAYOUT.get(path)
        if allowed is not None:
            category = "/".join(path) or "trial root"
            if names - allowed or (not path and TRIAL_ENTRIES - names):
                raise ValueError(f"unknown trial contents (under {category})")
        for name in names:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            child_path = (*path, name)
            if allowed is not None and child_path != ("trial.json",) and not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"unknown trial contents (under {category})")
            snapshot[child_path] = fingerprint(info)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
                try:
                    walk(child, child_path)
                finally:
                    os.close(child)

    try:
        validate_trial(root, url)
        walk(root, ())
        if snapshot[()] != fingerprint(os.stat("trial", dir_fd=parent, follow_symlinks=False)):
            raise ValueError("trial changed during inspection")
        return snapshot
    finally:
        os.close(root)


def snapshot_token(info):
    return (info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def staging_snapshot(parent, name, url):
    """Verify an interrupted staging directory and fingerprint its partial tree."""
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("unknown interrupted trial staging")
    check_owned(info)
    device = os.fstat(parent).st_dev
    root = os.open(name, DIR_FLAGS, dir_fd=parent)
    snapshot = {}
    contents = {}
    config = config_bytes(url)
    manifest = (json.dumps(ownership_record(config)) + "\n").encode()

    def fingerprint(info):
        check_owned(info)
        if info.st_dev != device or not (
            stat.S_ISDIR(info.st_mode)
            or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        ):
            raise ValueError("unknown interrupted trial staging")
        return snapshot_token(info)

    def read_staged_file(fd, filename):
        staged = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(staged, "rb") as stream:
            opened = os.fstat(stream.fileno())
            check_owned(opened)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise ValueError("unknown interrupted trial staging")
            raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError("unknown interrupted trial staging")
            current = entry_info(fd, filename)
            if current is None or file_token(opened) != file_token(current):
                raise ValueError("trial staging changed during inspection")
            return raw

    def walk(fd, path):
        snapshot[path] = fingerprint(os.fstat(fd))
        names = set(os.listdir(fd))
        if names - STAGE_LAYOUT.get(path, set()):
            raise ValueError("unknown interrupted trial staging")
        for item in sorted(names):
            child = (*path, item)
            current = os.stat(item, dir_fd=fd, follow_symlinks=False)
            if item in STAGE_FILES.get(path, set()):
                if not stat.S_ISREG(current.st_mode):
                    raise ValueError("unknown interrupted trial staging")
                raw = read_staged_file(fd, item)
                expected = manifest if child == ("trial.json",) else config
                if not expected.startswith(raw):
                    raise ValueError("unknown interrupted trial staging")
                contents[child] = raw
            elif not stat.S_ISDIR(current.st_mode) or child not in STAGE_LAYOUT:
                raise ValueError("unknown interrupted trial staging")
            snapshot[child] = fingerprint(current)
            if stat.S_ISDIR(current.st_mode):
                child_fd = os.open(item, DIR_FLAGS, dir_fd=fd)
                try:
                    walk(child_fd, child)
                finally:
                    os.close(child_fd)

    try:
        walk(root, ())
        if (("trial.json",) in snapshot
                and contents.get(("config", "opencode", "opencode.json")) != config):
            raise ValueError("unknown interrupted trial staging")
        current = entry_info(parent, name)
        if current is None or snapshot[()] != fingerprint(current):
            raise ValueError("trial staging changed during inspection")
        return snapshot
    except OSError:
        raise ValueError("unknown interrupted trial staging") from None
    finally:
        os.close(root)


def looks_like_staging(parent, name):
    if not STAGE_NAME.fullmatch(name):
        return False
    info = entry_info(parent, name)
    if info is None:
        return False
    exact = STAGE_TEMP_NAME.fullmatch(name) is not None
    if not stat.S_ISDIR(info.st_mode):
        return exact
    if exact:
        return True
    root = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        names = set(os.listdir(root))
    finally:
        os.close(root)
    return bool(names & STAGE_LAYOUT[()])


def staging_snapshots(parent, url):
    snapshots = {}
    for name in sorted(os.listdir(parent)):
        if looks_like_staging(parent, name):
            snapshots[name] = staging_snapshot(parent, name, url)
    return snapshots


def remove_staging(parent, name, url, expected):
    if staging_snapshot(parent, name, url) != expected:
        raise ValueError("trial staging changed after preview")
    root = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        root_info = os.fstat(root)
        if snapshot_token(root_info) != expected[()]:
            raise ValueError("trial staging changed after preview")

        def remove(fd, path):
            for item in sorted(os.listdir(fd)):
                child = (*path, item)
                current = os.stat(item, dir_fd=fd, follow_symlinks=False)
                if snapshot_token(current) != expected.get(child):
                    raise ValueError("trial staging changed after preview")
                if stat.S_ISDIR(current.st_mode):
                    child_fd = os.open(item, DIR_FLAGS, dir_fd=fd)
                    try:
                        remove(child_fd, child)
                        observed = os.stat(item, dir_fd=fd, follow_symlinks=False)
                        if not os.path.samestat(observed, os.fstat(child_fd)):
                            raise ValueError("trial staging changed after preview")
                        os.fsync(child_fd)
                    finally:
                        os.close(child_fd)
                    os.rmdir(item, dir_fd=fd)
                else:
                    os.unlink(item, dir_fd=fd)

        remove(root, ())
        os.fsync(root)
    finally:
        os.close(root)
    current = entry_info(parent, name)
    if current is None or not os.path.samestat(current, root_info):
        raise ValueError("trial staging changed after preview")
    os.rmdir(name, dir_fd=parent)


def cleanup_staging(parent, url):
    snapshots = staging_snapshots(parent, url)
    for name, snapshot in snapshots.items():
        remove_staging(parent, name, url, snapshot)


def discard_trial(home):
    base = home.joinpath(*TRIAL_PARENT)
    with ExitStack() as stack:
        try:
            parent = stack.enter_context(trial_parent(home, create=False))
        except FileNotFoundError:
            raise ValueError("no trial to discard") from None
        has_trial = entry_info(parent, "trial") is not None
        if not has_trial:
            # Keep the missing-parent refusal above, but allow cleanup after an
            # interrupted first launch that left only a stage directory.
            if not any(looks_like_staging(parent, name) for name in os.listdir(parent)):
                raise ValueError("no trial to discard")
        if os.fstat(parent).st_mode & 0o077:
            raise ValueError("trial parent is not private")
        lock = stack.enter_context(trial_lock(
            parent, create=not has_trial and entry_info(parent, LOCK) is None
        ))
        url = validate_url(os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", ""))
        staging = staging_snapshots(parent, url)
        if not has_trial and not staging:
            raise ValueError("no trial to discard")
        before = discard_snapshot(parent, url) if has_trial else None
        if has_trial and entry_info(parent, QUARANTINE) is not None:
            raise ValueError("trial quarantine already exists")
        path = base / "trial"
        destination = path.with_name(QUARANTINE) / "trial"
        if has_trial:
            print(f"Discard preview: move {str(path)!r} to {str(destination)!r}.")
            print("Trial settings and sessions will be retained there; nothing will be deleted.")
        for name in staging:
            print(f"Interrupted trial staging preview: remove {str(base / name)!r}.")
        if not has_trial:
            print("No completed trial exists; only verified interrupted staging will be removed.")
        try:
            answer = input("Type discard to confirm: ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer != "discard":
            print("Discard cancelled; trial unchanged." if has_trial
                  else "Discard cancelled; trial staging unchanged.")
            return
        current = stack.enter_context(trial_parent(home, create=False))
        current_info = os.fstat(current)
        current_lock = entry_info(current, LOCK)
        if (
            not os.path.samestat(current_info, os.fstat(parent))
            or current_info.st_mode & 0o077
            or current_lock is None
            or not os.path.samestat(current_lock, lock)
            or current_lock.st_nlink != 1
            or staging_snapshots(parent, url) != staging
            or (has_trial and discard_snapshot(parent, url) != before)
        ):
            raise ValueError("trial changed after preview")
        check_owned(current_lock)
        if has_trial:
            # Reserve the destination atomically, including collisions after the preview.
            try:
                os.mkdir(QUARANTINE, mode=0o700, dir_fd=parent)
            except FileExistsError:
                raise ValueError("trial quarantine already exists") from None
            try:
                quarantine = os.open(QUARANTINE, DIR_FLAGS, dir_fd=parent)
                try:
                    os.rename("trial", "trial", src_dir_fd=parent, dst_dir_fd=quarantine)
                finally:
                    os.close(quarantine)
            except OSError:
                os.rmdir(QUARANTINE, dir_fd=parent)
                raise
        for name, snapshot in staging.items():
            remove_staging(parent, name, url, snapshot)
        if has_trial:
            print(f"Trial quarantined at {str(destination)!r}.")
        if staging:
            print("Interrupted trial staging removed.")


@contextmanager
def ordinary_directory(home):
    path = home / ".config" / "opencode"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    overrides = ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT")
    if (xdg and Path(xdg) != path.parent) or any(os.environ.get(name) for name in overrides):
        raise ValueError("adoption requires the ordinary default config location without overrides")
    with ExitStack() as stack:
        fd = open_home(home)
        stack.callback(os.close, fd)
        check_owned(os.fstat(fd))
        for part in (".config", "opencode"):
            fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            stack.callback(os.close, fd)
            check_owned(os.fstat(fd))
        if entry_info(fd, "opencode.jsonc") is not None:
            raise ValueError("review the competing ordinary JSONC config before adoption or rollback")
        yield fd, path


def profile_file(parent, name, limit, *, private=False):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        check_owned(info)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (private and stat.S_IMODE(info.st_mode) != 0o600)):
            raise ValueError(f"unsafe ordinary profile file: {name}")
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError(f"oversized ordinary profile file: {name}")
        current = entry_info(parent, name)
        token = file_token(info)
        if current is None or file_token(current) != token:
            raise ValueError(f"ordinary profile file changed during inspection: {name}")
        return raw, token


def file_token(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def pending_profile(parent, data, mode):
    name = ".adoption-" + secrets.token_hex(12)
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        yield name
    finally:
        if entry_info(parent, name) is not None:
            os.unlink(name, dir_fd=parent)


def confirm(action):
    try:
        return input(f"Type {action} to confirm: ") == action
    except (EOFError, KeyboardInterrupt):
        return False


def adoption_profile(before, url):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON keys in ordinary profile")
        return result

    current = json.loads(before, object_pairs_hook=unique)
    if not isinstance(current, dict) or not isinstance(current.get("providers", {}), dict):
        raise ValueError("expected an ordinary JSON profile with a providers object")
    for field in ("enabled_providers", "disabled_providers"):
        if field in current:
            names = current[field]
            if (not isinstance(names, list) or not all(isinstance(name, str) for name in names)
                    or ("local-gateway" in names) != (field == "enabled_providers")):
                raise ValueError(f"resolve existing {field} restrictions before adoption")
    generated = client_config(url)
    current["model"] = generated["model"]
    providers = current.setdefault("providers", {})
    existing = providers.get("local-gateway", {})
    if not isinstance(existing, dict) or not isinstance(existing.get("models", {}), dict):
        raise ValueError("resolve invalid ordinary local-gateway provider before adoption")
    provider = generated["providers"]["local-gateway"]
    providers["local-gateway"] = {
        **existing, **provider,
        "models": {**existing.get("models", {}), **provider["models"]},
    }
    return (json.dumps(current, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def adopt_profile(home, ordinary_url):
    trial_url = validate_url(os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", ""))
    if loopback_port(ordinary_url) is None or ordinary_url == trial_url:
        raise ValueError("ordinary gateway must be a distinct http://127.0.0.1:PORT/v1 endpoint")
    with ExitStack() as stack:
        parent = stack.enter_context(trial_parent(home, create=False))
        if os.fstat(parent).st_mode & 0o077:
            raise ValueError("trial parent is not private")
        lock = stack.enter_context(trial_lock(parent, create=False))
        trial_before = discard_snapshot(parent, trial_url)
        directory, path = stack.enter_context(ordinary_directory(home))
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if entry_info(directory, ADOPTION_BACKUP) is not None:
            raise ValueError("adoption backup already exists; roll back before adopting again")
        original = profile_file(directory, PROFILE, PROFILE_LIMIT)
        before, token = original
        after = adoption_profile(before, ordinary_url)
        if len(after) > PROFILE_LIMIT:
            raise ValueError("oversized adopted profile")
        if before == after:
            print("Ordinary profile already matches; nothing to adopt.")
            return
        mode = stat.S_IMODE(token[2])
        if mode & 0o7000:
            raise ValueError("unsupported ordinary profile permissions")
        print(f"Adoption preview: update {str(path / PROFILE)!r}.")
        print("Set model to local-gateway/auto and update the local-gateway adapter and auto model.")
        print(f"Replace local-gateway connection settings with {ordinary_url} and the ordinary "
              "OPENCODE_GATEWAY_KEY reference; do not import trial data or keys.")
        print(f"Back up the current file to {str(path / ADOPTION_BACKUP)!r} (private).")
        if not confirm("adopt"):
            print("Adoption cancelled; ordinary profile unchanged.")
            return
        current_parent = stack.enter_context(trial_parent(home, create=False))
        current_lock = entry_info(current_parent, LOCK)
        if (not os.path.samestat(os.fstat(current_parent), os.fstat(parent))
                or current_lock is None or not os.path.samestat(current_lock, lock)
                or current_lock.st_nlink != 1 or discard_snapshot(parent, trial_url) != trial_before):
            raise ValueError("trial changed after preview")
        check_owned(current_lock)
        check_ordinary(home, directory, original)
        record = {"profile": hashlib.sha256(after).hexdigest(), "existed": True,
                  "before": base64.b64encode(before).decode("ascii"),
                  "after": base64.b64encode(after).decode("ascii")}
        backup = json.dumps({"mode": mode, "migration": record}).encode()
        with pending_profile(directory, backup, 0o600) as name:
            os.link(name, ADOPTION_BACKUP, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
        with pending_profile(directory, after, mode) as name:
            check_ordinary(home, directory, original)
            os.replace(name, PROFILE, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
        print("Ordinary profile adopted. Use --rollback-adoption to restore the backup.")


def check_ordinary(home, directory, original):
    with ordinary_directory(home) as (current, _):
        if (not os.path.samestat(os.fstat(current), os.fstat(directory))
                or profile_file(current, PROFILE, PROFILE_LIMIT) != original):
            raise ValueError("ordinary profile changed after preview")


def rollback_adoption(home):
    with ordinary_directory(home) as (directory, path):
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        backup = profile_file(directory, ADOPTION_BACKUP, 3 * PROFILE_LIMIT, private=True)
        record = json.loads(backup[0])
        if (not isinstance(record, dict) or set(record) != {"mode", "migration"}
                or type(record.get("mode")) is not int
                or record["mode"] & ~0o755 or record["mode"] & 0o022):
            raise ValueError("invalid adoption backup")
        migration = record["migration"]
        before, after = validate_backup(migration)
        if (before is None or max(len(before), len(after)) > PROFILE_LIMIT
                or migration["profile"] != hashlib.sha256(after).hexdigest()):
            raise ValueError("invalid adoption backup")
        original = profile_file(directory, PROFILE, PROFILE_LIMIT)
        if original[0] not in (before, after) or stat.S_IMODE(original[1][2]) != record["mode"]:
            raise ValueError("ordinary profile changed since adoption; refusing rollback")
        print(f"Rollback preview: restore the original {str(path / PROFILE)!r} and remove the private backup.")
        if not confirm("rollback"):
            print("Rollback cancelled; ordinary profile and backup unchanged.")
            return
        with pending_profile(directory, before, record["mode"]) as name:
            check_ordinary(home, directory, original)
            if profile_file(directory, ADOPTION_BACKUP, 3 * PROFILE_LIMIT, private=True) != backup:
                raise ValueError("adoption backup changed after preview")
            if original[0] != before:
                os.replace(name, PROFILE, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            os.unlink(ADOPTION_BACKUP, dir_fd=directory)
            os.fsync(directory)
        print("Ordinary profile restored.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--binary")
    parser.add_argument(
        "--continue", dest="resume", action="store_true", help="resume the latest trial session"
    )
    parser.add_argument("--prompt", help="run a single prompt instead of opening the terminal interface")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--discard", action="store_true", help="preview and quarantine the trial")
    actions.add_argument("--adopt", action="store_true", help="preview and confirm ordinary profile adoption")
    actions.add_argument("--rollback-adoption", action="store_true", help="restore the pre-adoption profile")
    actions.add_argument("--preflight", action="store_true",
                         help="check trial conflicts and isolation without changing the home")
    parser.add_argument("--ordinary-gateway-url", help=f"ordinary loopback gateway for --adopt (default: {ORDINARY_URL})")
    args = parser.parse_args(argv)
    if (args.discard or args.adopt or args.rollback_adoption or args.preflight) and (
        args.resume or args.prompt is not None or args.binary is not None
    ):
        parser.error(
            "discard, adoption, rollback and preflight cannot be combined with --continue, --prompt or --binary"
        )
    if args.ordinary_gateway_url is not None and not args.adopt:
        parser.error("--ordinary-gateway-url requires --adopt")
    try:
        home = Path(args.home)
        if not home.is_absolute() or home.is_symlink() or not home.is_dir():
            raise ValueError("home must be an absolute existing directory")
        if args.discard:
            discard_trial(home)
            return 0
        if args.adopt:
            adopt_profile(home, args.ordinary_gateway_url if args.ordinary_gateway_url is not None else ORDINARY_URL)
            return 0
        if args.rollback_adoption:
            rollback_adoption(home)
            return 0
        if args.preflight:
            url = validate_url(os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", ""))
            print(json.dumps(preflight_report(home, url), indent=2, sort_keys=True))
            return 0
        url = validate_url(os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", ""))
        key = os.environ.get("OPENCODE_TRIAL_GATEWAY_KEY", "")
        if not key.strip():
            raise ValueError("missing trial gateway key in OPENCODE_TRIAL_GATEWAY_KEY")
        binary = Path((shutil.which("opencode") if args.binary is None else args.binary) or "")
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("binary must be an absolute executable file")
        extra = ["--standalone"]
        if args.resume:
            extra.append("--continue")
        if args.prompt is not None:
            if not args.prompt.strip() or args.prompt.startswith("-"):
                raise ValueError("expected a nonempty prompt without a leading dash")
            extra = ["run", *extra, args.prompt]
        path = prepare_trial(home, url)
        npm_cache = str(path / "cache" / NPM_CACHE)
        env = {
            "HOME": str(path),
            "XDG_CONFIG_HOME": str(path / "config"),
            "XDG_DATA_HOME": str(path / "data"),
            "XDG_CACHE_HOME": str(path / "cache"),
            "XDG_STATE_HOME": str(path / "state"),
            "npm_config_cache": npm_cache,
            "NPM_CONFIG_CACHE": npm_cache,
            "PATH": os.environ.get("PATH", os.defpath),
            "OPENCODE_GATEWAY_KEY": key,
            "OPENCODE_CONFIG": str(path / CONFIG),
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        for name in ("TERM", "LANG"):
            if name in os.environ:
                env[name] = os.environ[name]
        print(delegation_preflight(url), flush=True)
        os.execve(str(binary), [str(binary), *extra], env)
    except (ValueError, OSError, TypeError, KeyError, RecursionError) as exc:
        print(f"trial: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
