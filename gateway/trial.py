#!/usr/bin/env python3
"""Launch an isolated, persistent OpenCode trial."""

import argparse
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

if __package__:
    from .install_inventory import open_home
else:
    from install_inventory import open_home

CONFIG = "config/opencode/opencode.json"
LOCK = ".trial.lock"
TRIAL_PARENT = (".local", "share", "opencode-stack")
STORAGE = ("data", "cache", "state")
TRIAL_ENTRIES = {"trial.json", "config", *STORAGE}
NPM_CACHE = "npm"
DISCARD_LAYOUT = {
    (): TRIAL_ENTRIES,
    ("config",): {"opencode"},
    ("cache",): {"opencode", NPM_CACHE},
    ("data",): {"opencode", "opentui"},
    ("state",): {"opencode"},
}
QUARANTINE = "trial.discarded"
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


def validate_url(url):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", url)
    if not match or not 1 <= int(match[1]) <= 65535 or int(match[1]) == 4412:
        raise ValueError(
            "set OPENCODE_TRIAL_GATEWAY_URL to a dedicated http://127.0.0.1:PORT/v1 (not port 4412)"
        )
    return url


def config_bytes(url):
    return (json.dumps(client_config(url), indent=2) + "\n").encode()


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
        yield parent


def check_owned(info):
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("untrusted trial ownership or permissions")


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
        def directory(parent, name):
            fd = os.open(name, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            check_owned(os.fstat(fd))
            return fd

        check_owned(os.fstat(root))
        config = directory(directory(root, "config"), "opencode")
        for folder in STORAGE:
            storage = directory(root, folder)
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


def prepare_trial(home, url):
    base = home.joinpath(*TRIAL_PARENT)
    path = base / "trial"
    raw = config_bytes(url)
    with trial_parent(home, create=True) as parent, trial_lock(parent, create=True):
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
        fd = os.open("trial", DIR_FLAGS, dir_fd=parent)
        try:
            validate_trial(fd, url)
        finally:
            os.close(fd)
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


def discard_trial(home):
    with ExitStack() as stack:
        try:
            parent = stack.enter_context(trial_parent(home, create=False))
        except FileNotFoundError:
            raise ValueError("no trial to discard") from None
        if entry_info(parent, "trial") is None:
            raise ValueError("no trial to discard")
        if os.fstat(parent).st_mode & 0o077:
            raise ValueError("trial parent is not private")
        lock = stack.enter_context(trial_lock(parent, create=False))
        url = validate_url(os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", ""))
        before = discard_snapshot(parent, url)
        if entry_info(parent, QUARANTINE) is not None:
            raise ValueError("trial quarantine already exists")
        path = home.joinpath(*TRIAL_PARENT, "trial")
        destination = path.with_name(QUARANTINE) / "trial"
        print(f"Discard preview: move {str(path)!r} to {str(destination)!r}.")
        print("Trial settings and sessions will be retained there; nothing will be deleted.")
        try:
            answer = input("Type discard to confirm: ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer != "discard":
            print("Discard cancelled; trial unchanged.")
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
            or discard_snapshot(parent, url) != before
        ):
            raise ValueError("trial changed after preview")
        check_owned(current_lock)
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
        print(f"Trial quarantined at {str(destination)!r}.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--binary")
    parser.add_argument(
        "--continue", dest="resume", action="store_true", help="resume the latest trial session"
    )
    parser.add_argument("--prompt", help="run a single prompt instead of opening the terminal interface")
    parser.add_argument("--discard", action="store_true", help="preview and quarantine the trial")
    args = parser.parse_args(argv)
    if args.discard and (args.resume or args.prompt is not None or args.binary is not None):
        parser.error("--discard cannot be combined with --continue, --prompt or --binary")
    try:
        home = Path(args.home)
        if not home.is_absolute() or home.is_symlink() or not home.is_dir():
            raise ValueError("home must be an absolute existing directory")
        if args.discard:
            discard_trial(home)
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
        os.execve(str(binary), [str(binary), *extra], env)
    except (ValueError, OSError, RecursionError) as exc:
        print(f"trial: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
