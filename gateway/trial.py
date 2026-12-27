#!/usr/bin/env python3
"""Launch an isolated, persistent OpenCode trial."""

import argparse
import base64
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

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
ENGRAM_BINARY = "engram"
ENGRAM_PLUGIN = "engram-memory"
ENGRAM_PLUGIN_SOURCE = Path(__file__).resolve().parent / "opencode" / "plugins" / ENGRAM_PLUGIN
ENGRAM_PLUGIN_FILES = ("decision_feedback.py", "index.ts", "instructions.md", "memory.py")
ENGRAM_PLUGIN_LIMIT = 2_000_000
ENGRAM_BINARY_LIMIT = 256 * 1024 * 1024
ENGRAM_BINARY_PATH = (".local", "bin", ENGRAM_BINARY)
ENGRAM_PLUGIN_PATH = ("config", "opencode", "plugins", ENGRAM_PLUGIN)
STAGE_NAME = re.compile(r"\.trial-[A-Za-z0-9_-]+")
STAGE_TEMP_NAME = re.compile(r"\.trial-[a-z0-9_]{8}")
GATEWAY_CONFIG = "config.json"
GATEWAY_URL = "url"
GATEWAY_PID = "gateway.pid"
GATEWAY_LOG = "gateway.log"
GATEWAY_FILES = {GATEWAY_CONFIG, GATEWAY_URL, GATEWAY_PID, GATEWAY_LOG}
GATEWAY_ENTRIES = set(GATEWAY_FILES)
STAGE_LAYOUT = {
    (): {"config", "data", "cache", "state", "trial.json", ".local"},
    ("config",): {"opencode"},
    ("config", "opencode"): {"opencode.json", "plugins"},
    ("config", "opencode", "plugins"): {ENGRAM_PLUGIN},
    ("config", "opencode", "plugins", ENGRAM_PLUGIN): set(ENGRAM_PLUGIN_FILES),
    (".local",): {"bin"},
    (".local", "bin"): {ENGRAM_BINARY},
    ("data",): set(),
    ("cache",): set(),
    ("state",): {"gateway"},
    ("state", "gateway"): GATEWAY_FILES,
}
STAGE_FILES = {
    (): {"trial.json"},
    ("config", "opencode"): {"opencode.json"},
    ("config", "opencode", "plugins", ENGRAM_PLUGIN): set(ENGRAM_PLUGIN_FILES),
    (".local", "bin"): {ENGRAM_BINARY},
    ("state", "gateway"): {GATEWAY_CONFIG, GATEWAY_URL},
}
NPM_CACHE = "npm"
BUN_DIRECTORY = "bun"
BUN_TEMP = "@t@"
BUN_PILE = re.compile(r"[0-9a-f]{16}\.pile")
BUN_PILE_PATH = ("cache", BUN_DIRECTORY, BUN_TEMP)
DISCARD_LAYOUT = {
    (): TRIAL_ENTRIES,
    ("config",): {"opencode"},
    ("cache",): {"opencode", NPM_CACHE, "yarn", BUN_DIRECTORY},
    ("data",): {"opencode", "opentui", "yarn"},
    ("state",): {"opencode", "gateway"},
    ("state", "gateway"): GATEWAY_FILES,
    ("cache", BUN_DIRECTORY): {BUN_TEMP},
    BUN_PILE_PATH: set(),
    ("cache", "yarn"): {"v6"},
    ("cache", "yarn", "v6"): {".tmp"},
    ("cache", "yarn", "v6", ".tmp"): set(),
    ("data", "yarn"): {"global"},
    ("data", "yarn", "global"): set(),
}
DISCARD_FILES = {
    (): {"trial.json"},
    ("config", "opencode"): {"opencode.json"},
    ("state", "gateway"): GATEWAY_FILES,
}
QUARANTINE = "trial.discarded"
ORDINARY_URL = "http://127.0.0.1:4412/v1"
ADOPTION_BACKUP = ".opencode-stack-adoption.json"
PROFILE = "opencode.json"
PROFILE_LIMIT = 1024 * 1024
GATEWAY_CONFIG_LIMIT = 10_000_000
GATEWAY_PROFILE_LIMIT = 10_000_000
GATEWAY_PROFILE_ENV = "OPENCODE_TRIAL_PROFILE"
GATEWAY_EXECUTABLE_ENV = "OPENCODE_TRIAL_LITELLM"
OLLAMA_HOST = "127.0.0.1"
OLLAMA_PORT = 11434
OLLAMA_TIMEOUT = 2.0
OLLAMA_DISCOVERY_TIMEOUT = 5.0
OLLAMA_BODY_LIMIT = 1_000_000
OLLAMA_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,254}")
GATEWAY_TIMEOUT = 50
ENV_REFERENCE = re.compile(r"os\.environ/([A-Za-z_][A-Za-z0-9_]*)")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def client_config(url, engram=False):
    config = {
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
    if engram:
        config["plugins"] = [{"package": f"./plugins/{ENGRAM_PLUGIN}"}]
        config["instructions"] = [f"./plugins/{ENGRAM_PLUGIN}/instructions.md"]
    return config


def loopback_port(url):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", url)
    return int(match[1]) if match and int(match[1]) <= 65535 else None


def validate_url(url):
    if loopback_port(url) in (None, 4412):
        raise ValueError(
            "set OPENCODE_TRIAL_GATEWAY_URL to a dedicated http://127.0.0.1:PORT/v1 (not port 4412)"
        )
    return url


def config_bytes(url, engram=False):
    return (json.dumps(client_config(url, engram=engram), indent=2) + "\n").encode()


def managed_manifest(client_raw, url, gateway_raw, engram=None):
    record = ownership_record(client_raw, engram)
    record["gateway"] = {
        "url": url,
        "config": hashlib.sha256(gateway_raw).hexdigest(),
    }
    return record


def manifest_bytes(record):
    return (json.dumps(record) + "\n").encode()


def parse_client_config(raw):
    try:
        config = json.loads(raw)
        settings = config["providers"]["local-gateway"]["settings"]
        url = settings["baseURL"]
    except (TypeError, KeyError, ValueError, json.JSONDecodeError):
        raise ValueError("trial configuration has changed") from None
    if not isinstance(url, str) or loopback_port(url) in (None, 4412):
        raise ValueError("trial configuration has changed")
    if raw == config_bytes(url):
        return url, False
    if raw == config_bytes(url, engram=True):
        return url, True
    raise ValueError("trial configuration has changed")


def client_gateway_url(raw):
    return parse_client_config(raw)[0]


def valid_engram_record(record):
    return (
        type(record) is dict
        and set(record) == {"binary", "plugin"}
        and isinstance(record.get("binary"), str)
        and re.fullmatch(r"[0-9a-f]{64}", record["binary"]) is not None
        and type(record.get("plugin")) is dict
        and set(record["plugin"]) == set(ENGRAM_PLUGIN_FILES)
        and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None
                for value in record["plugin"].values())
    )


def engram_record(binary, plugin):
    return {
        "binary": hashlib.sha256(binary).hexdigest(),
        "plugin": {
            name: hashlib.sha256(plugin[name]).hexdigest()
            for name in sorted(ENGRAM_PLUGIN_FILES)
        },
    }


def read_bounded_stream(stream, limit):
    digest = hashlib.sha256()
    chunks = []
    total = 0
    while True:
        chunk = stream.read(min(1 << 20, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError("file is too large")
        chunks.append(chunk)
        digest.update(chunk)
    return b"".join(chunks), digest.hexdigest()


def read_engram_binary(path_text):
    message = (
        "engram binary must be an absolute executable regular file owned by the "
        "current user without links"
    )
    if not isinstance(path_text, str) or not path_text.strip():
        raise ValueError(message)
    path = Path(path_text)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(message)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ValueError(message) from None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o022
                or not info.st_mode & stat.S_IXUSR
            ):
                raise ValueError(message)
            try:
                raw, _ = read_bounded_stream(stream, ENGRAM_BINARY_LIMIT)
            except ValueError:
                raise ValueError(message) from None
            current = entry_info_path(path)
            if current is None or file_token(info) != file_token(current):
                raise ValueError("engram binary changed during inspection")
            return raw
    except OSError:
        raise ValueError(message) from None


def entry_info_path(path):
    try:
        return os.stat(path, follow_symlinks=False)
    except OSError:
        return None


def bundled_plugin_files():
    message = "bundled Engram plugin is missing or incomplete"
    try:
        info = os.lstat(ENGRAM_PLUGIN_SOURCE)
    except OSError:
        raise ValueError(message) from None
    if info.st_uid != os.geteuid() or not stat.S_ISDIR(info.st_mode):
        raise ValueError(message)
    plugin = {}
    for name in ENGRAM_PLUGIN_FILES:
        path = ENGRAM_PLUGIN_SOURCE / name
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            raise ValueError(message) from None
        try:
            with os.fdopen(fd, "rb") as stream:
                file_info = os.fstat(stream.fileno())
                if (file_info.st_uid != os.geteuid() or not stat.S_ISREG(file_info.st_mode)
                        or file_info.st_nlink != 1):
                    raise ValueError(message)
                try:
                    raw, _ = read_bounded_stream(stream, ENGRAM_PLUGIN_LIMIT)
                except ValueError:
                    raise ValueError(message) from None
                current = entry_info_path(path)
                if current is None or file_token(file_info) != file_token(current):
                    raise ValueError(message)
                plugin[name] = raw
        except OSError:
            raise ValueError(message) from None
    return plugin


def load_engram_bundle(path_text):
    binary = read_engram_binary(path_text)
    plugin = bundled_plugin_files()
    return {"binary": binary, "plugin": plugin, "record": engram_record(binary, plugin)}


def read_bounded_file(parent, name, limit, message="invalid or linked trial file"):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        check_owned(info)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(message)
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError(message)
        current = entry_info(parent, name)
        if current is None or file_token(info) != file_token(current):
            raise ValueError(message)
        return raw


def validate_gateway_files(state_fd, manifest, actual_url):
    if manifest.get("gateway") is None:
        if entry_info(state_fd, "gateway") is None:
            return
        try:
            gateway = os.open("gateway", DIR_FLAGS, dir_fd=state_fd)
        except OSError:
            raise ValueError("trial configuration has changed") from None
        try:
            check_owned(os.fstat(gateway))
            check_private(os.fstat(gateway), "directory")
            if os.listdir(gateway):
                raise ValueError("trial configuration has changed")
        finally:
            os.close(gateway)
        return
    try:
        fd = os.open("gateway", DIR_FLAGS, dir_fd=state_fd)
    except OSError:
        raise ValueError("trial configuration has changed") from None
    try:
        check_owned(os.fstat(fd))
        check_private(os.fstat(fd), "directory")
        gateway_record = manifest.get("gateway")
        if (type(gateway_record) is not dict
                or set(gateway_record) != {"url", "config"}
                or gateway_record.get("url") != actual_url
                or not isinstance(gateway_record.get("config"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", gateway_record["config"])):
            raise ValueError("trial configuration has changed")
        try:
            raw = read_bounded_file(fd, GATEWAY_CONFIG, GATEWAY_CONFIG_LIMIT,
                                    "trial configuration has changed")
        except OSError:
            raise ValueError("trial configuration has changed") from None
        if hashlib.sha256(raw).hexdigest() != gateway_record["config"]:
            raise ValueError("trial configuration has changed")
        try:
            config = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise ValueError("trial configuration has changed") from None
        if (type(config) is not dict or not isinstance(config.get("model_list"), list)
                or not any(isinstance(row, dict) and row.get("model_name") == "auto"
                           for row in config["model_list"])
                or type(config.get("general_settings")) is not dict
                or "database_url" in config["general_settings"]):
            raise ValueError("trial configuration has changed")
        try:
            url_raw = read_bounded_file(fd, GATEWAY_URL, 1024, "trial configuration has changed")
        except OSError:
            raise ValueError("trial configuration has changed") from None
        if url_raw != (actual_url + "\n").encode():
            raise ValueError("trial configuration has changed")
        if entry_info(fd, GATEWAY_PID) is not None:
            try:
                pid_raw = read_bounded_file(fd, GATEWAY_PID, 32, "trial configuration has changed")
            except OSError:
                raise ValueError("trial configuration has changed") from None
            if not re.fullmatch(rb"[1-9][0-9]{0,9}\n?", pid_raw):
                raise ValueError("trial configuration has changed")
        if entry_info(fd, GATEWAY_LOG) is not None:
            info = os.stat(GATEWAY_LOG, dir_fd=fd, follow_symlinks=False)
            check_owned(info)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("trial configuration has changed")
    finally:
        os.close(fd)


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


def ownership_record(raw, engram=None):
    record = {"version": 1, "digest": hashlib.sha256(raw).hexdigest()}
    if engram is not None:
        record["engram"] = engram
    return record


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


def validate_trial(root, url=None):
    changed = "trial configuration has changed"
    with ExitStack() as stack:
        def directory(parent, name, private=False):
            fd = os.open(name, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            check_owned(info)
            if private:
                check_private(info, "directory")
            return fd

        def verify_installed_file(parent, name, limit, expected, mode):
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            except OSError:
                raise ValueError(changed) from None
            try:
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    check_owned(info)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or stat.S_IMODE(info.st_mode) != mode
                    ):
                        raise ValueError(changed)
                    try:
                        _, digest = read_bounded_stream(stream, limit)
                    except ValueError:
                        raise ValueError(changed) from None
                    current = entry_info(parent, name)
                    if current is None or file_token(info) != file_token(current):
                        raise ValueError(changed)
                    if digest != expected:
                        raise ValueError(changed)
            except OSError:
                raise ValueError(changed) from None

        def verify_installed_engram(record):
            local = directory(root, ".local", private=True)
            bin_dir = directory(local, "bin", private=True)
            verify_installed_file(bin_dir, ENGRAM_BINARY, ENGRAM_BINARY_LIMIT,
                                  record["binary"], 0o700)
            plugins = directory(config, "plugins", private=True)
            plugin_dir = directory(plugins, ENGRAM_PLUGIN, private=True)
            try:
                names = set(os.listdir(plugin_dir))
            except OSError:
                raise ValueError(changed) from None
            if names != set(ENGRAM_PLUGIN_FILES):
                raise ValueError(changed)
            for name in ENGRAM_PLUGIN_FILES:
                verify_installed_file(plugin_dir, name, ENGRAM_PLUGIN_LIMIT,
                                      record["plugin"][name], 0o600)

        check_owned(os.fstat(root))
        check_private(os.fstat(root), "directory")
        config = directory(directory(root, "config", private=True), "opencode", private=True)
        state_fd = None
        for folder in STORAGE:
            storage = directory(root, folder, private=True)
            if folder == "state":
                state_fd = storage
            # Client storage directories may not exist until after launch.
            for name in sorted(DISCARD_LAYOUT[(folder,)]):
                if entry_info(storage, name) is not None:
                    directory(storage, name)
        raw = read_trial_file(config, "opencode.json")
        try:
            manifest = json.loads(read_trial_file(root, "trial.json"))
        except (TypeError, ValueError, json.JSONDecodeError):
            raise ValueError(changed) from None
        actual_url, has_engram = parse_client_config(raw)
        if (
            type(manifest) is not dict
            or type(manifest.get("version")) is not int
            or manifest.get("version") != 1
            or manifest.get("digest") != hashlib.sha256(raw).hexdigest()
        ):
            raise ValueError(changed)
        engram = manifest.get("engram")
        if has_engram:
            if not valid_engram_record(engram):
                raise ValueError(changed)
        expected_keys = {"version", "digest"}
        if manifest.get("gateway") is not None:
            expected_keys.add("gateway")
        if has_engram:
            expected_keys.add("engram")
        if set(manifest) != expected_keys:
            raise ValueError(changed)
        gateway_record = manifest.get("gateway")
        if gateway_record is None:
            if manifest != ownership_record(raw, engram if has_engram else None):
                raise ValueError(changed)
            if url is None:
                raise ValueError(
                    "set OPENCODE_TRIAL_GATEWAY_URL to a dedicated http://127.0.0.1:PORT/v1 (not port 4412)"
                )
            if actual_url != url:
                raise ValueError(changed)
            mode = "external"
        else:
            if url is not None and actual_url != url:
                raise ValueError(changed)
            mode = "managed"
        validate_gateway_files(state_fd, manifest, actual_url)
        if has_engram:
            try:
                verify_installed_engram(engram)
                if entry_info(root, ".engram") is not None:
                    directory(root, ".engram", private=True)
            except (OSError, ValueError):
                raise ValueError(changed) from None
        return mode, actual_url


def validate_existing_trial(parent, url=None):
    root = os.open("trial", DIR_FLAGS, dir_fd=parent)
    try:
        return validate_trial(root, url)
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
        return {
            "state": "fresh",
            "gateway_mode": "managed" if url is None else "external",
            "verified_interrupted_staging": [],
        }
    try:
        check_owned(os.fstat(parent))
        if entry_info(parent, LOCK) is not None:
            with trial_lock(parent, create=False):
                pass
        has_trial = entry_info(parent, "trial") is not None
        result = {}
        if has_trial:
            mode, actual_url = validate_existing_trial(parent, url)
            result.update(gateway_mode=mode, gateway_url=actual_url)
        staging = staging_snapshots(parent, url)
        state = "existing" if has_trial else "staging" if staging else "fresh"
        if not has_trial:
            result["gateway_mode"] = "managed" if url is None else "external"
        result.update(state=state, verified_interrupted_staging=sorted(staging))
        return result
    finally:
        os.close(parent)


def preflight_report(home, url):
    state = preflight_trial(home, url)
    key = os.environ.get("OPENCODE_TRIAL_GATEWAY_KEY", "")
    profile = os.environ.get(GATEWAY_PROFILE_ENV, "")
    managed = state.get("gateway_mode") == "managed"
    overrides = ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT",
                 "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")
    report = {
        "mode": "preflight",
        "gateway_mode": "managed" if managed else "external",
        "gateway_url": state.get("gateway_url", url),
        "gateway_key": "managed" if managed else ("present" if key.strip() else "missing"),
        "trial_state": state["state"],
        "verified_interrupted_staging": state["verified_interrupted_staging"],
        "isolation": {
            "trial_home": ".local/share/opencode-stack/trial",
            "trial_config": ".local/share/opencode-stack/trial/config/opencode/opencode.json",
            "trial_data": ".local/share/opencode-stack/trial/data",
            "trial_cache": ".local/share/opencode-stack/trial/cache",
            "trial_state": ".local/share/opencode-stack/trial/state",
            "trial_gateway": ".local/share/opencode-stack/trial/state/gateway",
            "trial_npm_cache": ".local/share/opencode-stack/trial/cache/npm",
            "ordinary_paths": [".config/opencode", ".local/state/opencode", ".config/rex/gateway"],
            "ignored_client_overrides": sorted(name for name in overrides if os.environ.get(name)),
            "same_os_account_limit": (
                "Trial isolation keeps private paths under the current OS account; "
                "same-account tools can still access other files and working directories."
            ),
            "separate_services": (
                "The trial uses a separate, dedicated LiteLLM endpoint (either a disposable "
                "managed local process or a separate already-running endpoint) and does not share "
                "LiteLLM data, existing Engram memory, MCP grants, personal plugins, or logs. "
                "With --engram-binary on a fresh trial, only a verified copy of that executable "
                "and the bundled Engram memory plugin are provisioned."
            ),
            "not_imported": (
                "Existing OpenCode configuration, accounts, sessions, grants, plugins, and memory "
                "are not imported. Without OPENCODE_TRIAL_PROFILE, a fresh managed trial discovers "
                "an installed local Ollama tool-capable chat model through fixed loopback "
                "/api/tags and /api/show only and generates a local loopback-only default "
                "provider profile without credentials; no model is downloaded and missing "
                "suitable models fail launch before trial state is written."
            ),
        },
    }
    if managed:
        report["gateway_profile"] = "present" if profile.strip() else "default"
    return report


def write_private_file(path, data, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def install_engram(root, bundle):
    for folder in (".local", ".local/bin", "config/opencode/plugins",
                   "config/opencode/plugins/" + ENGRAM_PLUGIN):
        (root / folder).mkdir(mode=0o700)
    write_private_file(root.joinpath(*ENGRAM_BINARY_PATH), bundle["binary"], 0o700)
    plugin = root.joinpath(*ENGRAM_PLUGIN_PATH)
    for name in ENGRAM_PLUGIN_FILES:
        write_private_file(plugin / name, bundle["plugin"][name], 0o600)


def existing_engram_record(parent):
    root = os.open("trial", DIR_FLAGS, dir_fd=parent)
    try:
        manifest = json.loads(read_trial_file(root, "trial.json"))
    except (TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("trial configuration has changed") from None
    finally:
        os.close(root)
    return manifest.get("engram") if type(manifest) is dict else None


def prepare_trial(home, url, engram_binary=None):
    preflight_trial(home, url)
    bundle = load_engram_bundle(engram_binary) if engram_binary is not None else None
    base = home.joinpath(*TRIAL_PARENT)
    path = base / "trial"
    with trial_parent(home, create=True) as parent, trial_lock(parent, create=True):
        if entry_info(parent, "trial") is not None:
            mode, _ = validate_existing_trial(parent, url)
            if mode != "external":
                raise ValueError("trial configuration has changed")
            if bundle is not None and existing_engram_record(parent) != bundle["record"]:
                raise ValueError("trial configuration has changed")
        cleanup_staging(parent, url)
        if entry_info(parent, "trial") is None:
            raw = config_bytes(url, engram=bundle is not None)
            record = bundle["record"] if bundle is not None else None
            temp = Path(tempfile.mkdtemp(prefix=".trial-", dir=base))
            try:
                for folder in ("config", "config/opencode", *STORAGE):
                    (temp / folder).mkdir(mode=0o700)
                if bundle is not None:
                    install_engram(temp, bundle)
                write_private_file(temp / CONFIG, raw)
                write_private_file(temp / "trial.json",
                                   (json.dumps(ownership_record(raw, record)) + "\n").encode())
                os.rename(temp, path)
            finally:
                if temp.exists():
                    shutil.rmtree(temp)
        validate_existing_trial(parent, url)
    return path


def load_private_profile(path_text):
    if not isinstance(path_text, str) or not path_text.strip():
        raise ValueError(
            f"set {GATEWAY_PROFILE_ENV} to a private provider profile for the managed trial gateway"
        )
    path = Path(path_text)
    if not path.is_absolute():
        raise ValueError(f"{GATEWAY_PROFILE_ENV} must be an absolute path")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ValueError("trial provider profile is unavailable or linked") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise ValueError("trial provider profile must be an owner-only regular file")
        raw = stream.read(GATEWAY_PROFILE_LIMIT + 1)
        if len(raw) > GATEWAY_PROFILE_LIMIT:
            raise ValueError("oversized trial provider profile")
        current = os.stat(path, follow_symlinks=False)
        if file_token(info) != file_token(current):
            raise ValueError("trial provider profile changed during inspection")
    try:
        return json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("trial provider profile is not valid JSON") from None


def ollama_json(path, payload, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("local Ollama discovery timed out")
    timeout = min(OLLAMA_TIMEOUT, remaining)
    connection = HTTPConnection(OLLAMA_HOST, OLLAMA_PORT, timeout=timeout)
    try:
        if payload is None:
            connection.request("GET", path)
        else:
            connection.request(
                "POST", path, json.dumps(payload).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"local Ollama {path} returned HTTP {response.status}")
        length = response.getheader("Content-Length")
        if length is not None:
            if (re.fullmatch(r"[0-9]+", length) is None
                    or int(length) > OLLAMA_BODY_LIMIT):
                raise ValueError("local Ollama response is too large")
        raw = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("local Ollama discovery timed out")
            if connection.sock is not None:
                connection.sock.settimeout(min(OLLAMA_TIMEOUT, remaining))
            chunk = response.read1(min(65536, OLLAMA_BODY_LIMIT + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > OLLAMA_BODY_LIMIT:
                raise ValueError("local Ollama response is too large")
        return json.loads(raw)
    finally:
        connection.close()


def ollama_model_supported(show):
    if not isinstance(show, dict) or show.get("remote_host") or show.get("remote_model"):
        return False
    capabilities = show.get("capabilities")
    if not isinstance(capabilities, list) or not all(
        isinstance(name, str) for name in capabilities
    ):
        return False
    return (
        "completion" in capabilities
        and "tools" in capabilities
        and "embedding" not in capabilities
    )


def ollama_candidate(name, entry):
    if not isinstance(name, str) or not OLLAMA_MODEL_NAME.fullmatch(name):
        return False
    if entry.get("remote_host") or entry.get("remote_model") or entry.get("remote") is True:
        return False
    lower = name.lower()
    if any(part in ("cloud", "remote") for part in re.split(r"[-:/_]", lower)):
        return False
    base = lower.rsplit("/", 1)[-1].split(":", 1)[0]
    if "decider" in base or "classifier" in base:
        return False
    return True


def discover_local_ollama_model():
    deadline = time.monotonic() + OLLAMA_DISCOVERY_TIMEOUT
    try:
        inventory = ollama_json("/api/tags", None, deadline)
    except (OSError, HTTPException, TimeoutError, ValueError, TypeError,
            json.JSONDecodeError):
        inventory = None
    models = inventory.get("models") if isinstance(inventory, dict) else None
    if isinstance(models, list):
        for entry in models:
            if time.monotonic() >= deadline:
                break
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            if not isinstance(name, str):
                name = entry.get("model")
            if not ollama_candidate(name, entry):
                continue
            try:
                show = ollama_json("/api/show", {"model": name}, deadline)
            except (OSError, HTTPException, TimeoutError, ValueError, TypeError,
                    json.JSONDecodeError):
                continue
            if ollama_model_supported(show):
                return name
    raise ValueError(
        "no suitable local Ollama tool-capable chat model was found on "
        f"{OLLAMA_HOST}:{OLLAMA_PORT}; start Ollama with an installed local chat model "
        "that supports tools (models are never downloaded), or set "
        f"{GATEWAY_PROFILE_ENV} to a private provider profile"
    )


def default_profile(model):
    return {
        "profiles": [{
            "id": "local",
            "connected": True,
            "operator": "local",
            "account": "local-trial",
            "endpoint": f"http://{OLLAMA_HOST}:{OLLAMA_PORT}/v1",
        }],
        "routes": [{
            "alias": "local",
            "profile": "local",
            "model": f"openai/{model}",
            "capabilities": {"tools": True},
        }],
    }


def managed_profile(profile_text):
    if profile_text is None or not profile_text.strip():
        return default_profile(discover_local_ollama_model())
    return load_private_profile(profile_text)


def generate_gateway_config(profile):
    if not isinstance(profile, dict):
        raise ValueError("trial provider profile must be a JSON object")
    if profile.get("connectors"):
        raise ValueError("trial provider profile cannot configure MCP connectors or grants")
    if __package__:
        from .provider_profiles import generate
    else:
        from provider_profiles import generate
    subscription_only = profile.get("subscription_only", False)
    effort_routing = profile.get("effort_routing", False)
    if type(subscription_only) is not bool or type(effort_routing) is not bool:
        raise ValueError("trial profile boolean settings are invalid")
    try:
        gateway, _ = generate(
            profile.get("profiles"), profile.get("routes"), profile.get("helpers"),
            environ=os.environ, allow_paid=False, recovery=False,
            routing=profile.get("routing"), subscription_only=subscription_only,
            effort_routing=effort_routing,
        )
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError(f"invalid trial provider profile: {exc}") from None
    settings = gateway.get("general_settings")
    if not isinstance(settings, dict):
        raise ValueError("invalid trial provider profile")
    settings.pop("database_url", None)
    settings["master_key"] = "os.environ/LITELLM_MASTER_KEY"
    if not any(isinstance(row, dict) and row.get("model_name") == "auto"
               for row in gateway.get("model_list", [])):
        raise ValueError("trial provider profile must provide an auto route")
    raw = (json.dumps(gateway, indent=2, allow_nan=False) + "\n").encode()
    validate_gateway_config_bytes(raw)
    return raw


def validate_gateway_config_bytes(raw):
    try:
        config = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("invalid trial gateway configuration") from None
    if (type(config) is not dict or not isinstance(config.get("model_list"), list)
            or not any(isinstance(row, dict) and row.get("model_name") == "auto"
                       for row in config["model_list"])
            or type(config.get("general_settings")) is not dict
            or "database_url" in config["general_settings"]):
        raise ValueError("invalid trial gateway configuration")
    return config


def gateway_environment_names(config_raw):
    try:
        text = config_raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("invalid trial gateway configuration") from None
    return set(ENV_REFERENCE.findall(text)) - {"LITELLM_MASTER_KEY"}


def allocate_gateway_url():
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port != 4412:
            return f"http://127.0.0.1:{port}/v1"


def find_opencode(binary=None):
    if binary is not None:
        candidates = [Path(binary)]
    else:
        candidates = [
            Path.home() / ".local/bin/opencode",
            Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode",
        ]
        found = shutil.which("opencode")
        if found:
            candidates.append(Path(found))
    for candidate in candidates:
        if (candidate.is_absolute() and candidate.is_file()
                and os.access(candidate, os.X_OK)):
            return candidate
    raise ValueError("binary must be an absolute executable file")


def find_litellm():
    override = os.environ.get(GATEWAY_EXECUTABLE_ENV)
    if override is not None:
        if not override.strip():
            raise ValueError(f"{GATEWAY_EXECUTABLE_ENV} must name an executable")
        candidates = [Path(override)]
    else:
        candidates = [Path(sys.executable).with_name("litellm")]
        found = shutil.which("litellm")
        if found:
            candidates.append(Path(found))
        candidates.append(Path.home() / ".config/rex/gateway/runtime/litellm-venv/bin/litellm")
    for candidate in candidates:
        if (candidate.is_absolute() and candidate.is_file()
                and os.access(candidate, os.X_OK)):
            return candidate
    raise ValueError("trial LiteLLM executable was not found")


def read_managed_gateway_config(parent):
    root = os.open("trial", DIR_FLAGS, dir_fd=parent)
    try:
        state = os.open("state", DIR_FLAGS, dir_fd=root)
        try:
            gateway = os.open("gateway", DIR_FLAGS, dir_fd=state)
            try:
                return read_bounded_file(gateway, GATEWAY_CONFIG, GATEWAY_CONFIG_LIMIT,
                                         "trial configuration has changed")
            finally:
                os.close(gateway)
        finally:
            os.close(state)
    finally:
        os.close(root)


def prepare_managed_trial(home, profile_text, engram_binary=None):
    preflight = preflight_trial(home, None)
    bundle = load_engram_bundle(engram_binary) if engram_binary is not None else None
    generated = None
    url = None
    if preflight["state"] != "existing":
        gateway_raw = generate_gateway_config(managed_profile(profile_text))
        url = allocate_gateway_url()
        generated = (url, gateway_raw)
    base = home.joinpath(*TRIAL_PARENT)
    path = base / "trial"
    with trial_parent(home, create=True) as parent, trial_lock(parent, create=True):
        if entry_info(parent, "trial") is not None:
            mode, actual_url = validate_existing_trial(parent, None)
            if mode != "managed":
                raise ValueError("trial configuration has changed")
            if bundle is not None and existing_engram_record(parent) != bundle["record"]:
                raise ValueError("trial configuration has changed")
            return {
                "path": path,
                "url": actual_url,
                "config_raw": read_managed_gateway_config(parent),
                "created": False,
            }
        if generated is None:
            gateway_raw = generate_gateway_config(managed_profile(profile_text))
            url = allocate_gateway_url()
        else:
            url, gateway_raw = generated
        cleanup_staging(parent, None)
        raw = config_bytes(url, engram=bundle is not None)
        engram = bundle["record"] if bundle is not None else None
        record = managed_manifest(raw, url, gateway_raw, engram)
        temp = Path(tempfile.mkdtemp(prefix=".trial-", dir=base))
        try:
            for folder in ("config", "config/opencode", *STORAGE, "state/gateway"):
                (temp / folder).mkdir(mode=0o700)
            if bundle is not None:
                install_engram(temp, bundle)
            write_private_file(temp / CONFIG, raw)
            write_private_file(temp / "state" / "gateway" / GATEWAY_CONFIG, gateway_raw)
            write_private_file(temp / "state" / "gateway" / GATEWAY_URL,
                               (url + "\n").encode())
            write_private_file(temp / "trial.json", manifest_bytes(record))
            os.rename(temp, path)
        finally:
            if temp.exists():
                shutil.rmtree(temp, ignore_errors=True)
        validate_existing_trial(parent, None)
        return {
            "path": path,
            "url": url,
            "config_raw": gateway_raw,
            "created": True,
        }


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
        allowed = layout.get(path)
        category = "/".join(path) or "trial root"
        if path == BUN_PILE_PATH:
            if any(BUN_PILE.fullmatch(name) is None for name in names):
                raise ValueError(f"unknown trial contents (under {category})")
            allowed = names
            files[path] = names
        elif allowed is not None:
            if names - allowed or (not path and TRIAL_ENTRIES - names):
                raise ValueError(f"unknown trial contents (under {category})")
        for name in names:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            child_path = (*path, name)
            if path == BUN_PILE_PATH and not stat.S_ISREG(info.st_mode):
                raise ValueError(f"unknown trial contents (under {category})")
            if (allowed is not None and name not in files.get(path, set())
                    and not stat.S_ISDIR(info.st_mode)):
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
        manifest = json.loads(read_trial_file(root, "trial.json"))
        engram = type(manifest) is dict and "engram" in manifest
        layout = {path: set(names) for path, names in DISCARD_LAYOUT.items()}
        files = {path: set(names) for path, names in DISCARD_FILES.items()}
        if engram:
            layout[()].update({".local", ".engram"})
            layout[(".local",)] = {"bin"}
            layout[(".local", "bin")] = {ENGRAM_BINARY}
            files[(".local", "bin")] = {ENGRAM_BINARY}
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

    def fingerprint(info):
        check_owned(info)
        if info.st_dev != device or not (
            stat.S_ISDIR(info.st_mode)
            or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        ):
            raise ValueError("unknown interrupted trial staging")
        return snapshot_token(info)

    def read_staged_file(fd, filename, limit):
        staged = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(staged, "rb") as stream:
            opened = os.fstat(stream.fileno())
            check_owned(opened)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise ValueError("unknown interrupted trial staging")
            raw = stream.read(limit + 1)
            if len(raw) > limit:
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
                if child == ("state", "gateway", GATEWAY_CONFIG):
                    limit = GATEWAY_CONFIG_LIMIT
                elif child == ENGRAM_BINARY_PATH:
                    limit = ENGRAM_BINARY_LIMIT
                elif child[:4] == ENGRAM_PLUGIN_PATH:
                    limit = ENGRAM_PLUGIN_LIMIT
                else:
                    limit = 4096
                raw = read_staged_file(fd, item, limit)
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

    def staged_engram_record():
        binary = contents.get(ENGRAM_BINARY_PATH)
        plugin = {
            name: contents.get((*ENGRAM_PLUGIN_PATH, name))
            for name in ENGRAM_PLUGIN_FILES
        }
        present = binary is not None or any(value is not None for value in plugin.values())
        if not present:
            return None
        if (not binary or any(not value for value in plugin.values())
                or any(value is None for value in plugin.values())):
            raise ValueError("unknown interrupted trial staging")
        if (ENGRAM_BINARY_PATH not in snapshot
                or stat.S_IMODE(snapshot[ENGRAM_BINARY_PATH][1]) != 0o700):
            raise ValueError("unknown interrupted trial staging")
        for name in ENGRAM_PLUGIN_FILES:
            path = (*ENGRAM_PLUGIN_PATH, name)
            if path not in snapshot or stat.S_IMODE(snapshot[path][1]) != 0o600:
                raise ValueError("unknown interrupted trial staging")
        return engram_record(binary, plugin)

    def staged_engram_path(path, engram):
        return engram and (
            path == ENGRAM_BINARY_PATH
            or (len(path) == 5 and path[:4] == ENGRAM_PLUGIN_PATH
                and path[4] in ENGRAM_PLUGIN_FILES)
        )

    def validate_managed_stage():
        client = contents.get(("config", "opencode", "opencode.json"))
        gateway_raw = contents.get(("state", "gateway", GATEWAY_CONFIG))
        url_raw = contents.get(("state", "gateway", GATEWAY_URL))
        manifest_raw = contents.get(("trial.json",))

        def staged_url(raw):
            if raw is None or not raw.endswith(b"\n"):
                return None
            try:
                candidate = raw[:-1].decode("ascii")
            except UnicodeDecodeError:
                return None
            return candidate if loopback_port(candidate) not in (None, 4412) and \
                raw == (candidate + "\n").encode() else None

        engram = staged_engram_record()
        candidate = url
        if candidate is None:
            candidate = staged_url(url_raw)
        if candidate is None and client is not None:
            try:
                full_url, _ = parse_client_config(client)
            except ValueError:
                full_url = None
            if full_url is not None:
                candidate = full_url
        if candidate is None and manifest_raw is not None:
            try:
                parsed = json.loads(manifest_raw)
                record_url = parsed.get("gateway", {}).get("url")
                if isinstance(record_url, str) and loopback_port(record_url) not in (None, 4412):
                    candidate = record_url
            except (TypeError, ValueError, AttributeError, json.JSONDecodeError):
                pass
        if candidate is None:
            if not contents:
                return
            if engram is not None and all(staged_engram_path(path, True) for path in contents):
                return
            raise ValueError("unknown interrupted trial staging")
        expected_url = (candidate + "\n").encode()
        if url_raw is not None and not expected_url.startswith(url_raw):
            raise ValueError("unknown interrupted trial staging")
        if gateway_raw is not None:
            if client is None:
                raise ValueError("unknown interrupted trial staging")
            try:
                validate_gateway_config_bytes(gateway_raw)
            except ValueError:
                raise ValueError("unknown interrupted trial staging") from None
        if (url_raw is not None or manifest_raw is not None) and gateway_raw is None:
            raise ValueError("unknown interrupted trial staging")
        for use_engram in (False, True):
            if (engram is not None) != use_engram:
                continue
            expected_config = config_bytes(candidate, engram=use_engram)
            if client is not None and not expected_config.startswith(client):
                continue
            if manifest_raw is not None:
                if client != expected_config or url_raw != expected_url or gateway_raw is None:
                    continue
                expected_manifest = manifest_bytes(managed_manifest(
                    client, candidate, gateway_raw, engram if use_engram else None
                ))
                if not expected_manifest.startswith(manifest_raw):
                    continue
            return
        raise ValueError("unknown interrupted trial staging")

    try:
        walk(root, ())
        managed_stage = ("state", "gateway") in snapshot
        if managed_stage:
            validate_managed_stage()
        else:
            if not contents:
                pass
            elif url is None:
                raise ValueError("unknown interrupted trial staging")
            else:
                engram = staged_engram_record()
                for use_engram in (False, True):
                    if (engram is not None) != use_engram:
                        continue
                    config = config_bytes(url, engram=use_engram)
                    manifest = manifest_bytes(ownership_record(
                        config, engram if use_engram else None
                    ))
                    valid = True
                    for path, raw in contents.items():
                        if path in (("config", "opencode", "opencode.json"), ("trial.json",)):
                            expected = manifest if path == ("trial.json",) else config
                            if not expected.startswith(raw):
                                valid = False
                                break
                        elif not staged_engram_path(path, use_engram):
                            valid = False
                            break
                    if (valid and ("trial.json",) in contents
                            and contents.get(("config", "opencode", "opencode.json")) != config):
                        valid = False
                    if valid:
                        break
                else:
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


def read_gateway_pid(trial_root):
    path = Path(trial_root) / "state" / "gateway" / GATEWAY_PID
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("invalid or linked trial gateway process file") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        check_owned(info)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid or linked trial gateway process file")
        raw = stream.read(33)
    if not re.fullmatch(rb"[1-9][0-9]{0,9}\n?", raw):
        raise ValueError("invalid trial gateway process file")
    return int(raw.strip())


def process_exists(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop_recorded_gateway(trial_root, url):
    pid = read_gateway_pid(trial_root)
    if pid is None:
        return
    if process_exists(pid):
        raise ValueError(
            "recorded trial gateway process is still running; "
            "refusing to stop an unverified PID"
        )
    remove_gateway_pid(trial_root)


def remove_gateway_pid(trial_root):
    path = Path(trial_root) / "state" / "gateway" / GATEWAY_PID
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def open_gateway_log(trial_root):
    directory = Path(trial_root) / "state" / "gateway"
    try:
        dir_fd = os.open(directory, DIR_FLAGS)
    except OSError:
        raise ValueError("invalid trial gateway log") from None
    try:
        fd = os.open(GATEWAY_LOG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                     0o600, dir_fd=dir_fd)
        info = os.fstat(fd)
        check_owned(info)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(fd)
            raise ValueError("invalid trial gateway log")
        return fd
    except OSError:
        raise ValueError("invalid trial gateway log") from None
    finally:
        os.close(dir_fd)


def write_gateway_pid(trial_root, pid):
    directory = Path(trial_root) / "state" / "gateway"
    dir_fd = os.open(directory, DIR_FLAGS)
    try:
        try:
            fd = os.open(GATEWAY_PID, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                         0o600, dir_fd=dir_fd)
        except OSError:
            raise ValueError("invalid trial gateway process file") from None
        with os.fdopen(fd, "wb") as stream:
            info = os.fstat(stream.fileno())
            check_owned(info)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid trial gateway process file")
            stream.write(f"{pid}\n".encode())
            stream.flush()
    finally:
        os.close(dir_fd)


def gateway_environment(config_raw, key, runtime):
    names = gateway_environment_names(config_raw)
    missing = sorted(name for name in names if not os.environ.get(name, "").strip())
    if missing:
        raise ValueError(
            "missing trial gateway credential environment: " + ", ".join(missing)
        )
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": runtime,
        "TMPDIR": runtime,
        "XDG_CONFIG_HOME": runtime,
        "XDG_DATA_HOME": runtime,
        "XDG_CACHE_HOME": runtime,
        "XDG_STATE_HOME": runtime,
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "LITELLM_MASTER_KEY": key,
        "LITELLM_TELEMETRY": "False",
        "PYTHONPATH": str(Path(__file__).resolve().parent),
    }
    for name in ("LANG", "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR",
                 "REQUESTS_CA_BUNDLE"):
        if name in os.environ:
            env[name] = os.environ[name]
    for name in names:
        env[name] = os.environ[name]
    return env


def wait_for_gateway(process, url, key):
    client = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + GATEWAY_TIMEOUT
    while process.poll() is None and time.monotonic() < deadline:
        try:
            request = Request(url + "/models", headers={"Authorization": "Bearer " + key})
            with client.open(request, timeout=2) as response:
                if response.status == 200:
                    data = json.load(response)
                    models = {
                        row.get("id") for row in data.get("data", [])
                        if isinstance(row, dict)
                    }
                    if "auto" in models:
                        break
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, TypeError):
            pass
        time.sleep(0.2)
    else:
        raise RuntimeError(
            f"managed trial gateway failed to start (exit={process.poll()})"
        )
    try:
        invalid = Request(url + "/models", headers={"Authorization": "Bearer invalid"})
        client.open(invalid, timeout=3).close()
    except HTTPError as error:
        if error.code not in (401, 403):
            raise RuntimeError(
                f"managed trial gateway rejected health validation with HTTP {error.code}"
            ) from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("managed trial gateway health validation failed") from None
    else:
        raise RuntimeError("managed trial gateway accepted an invalid trial key")


def terminate_gateway(process):
    try:
        if os.getpgid(process.pid) == process.pid:
            os.killpg(process.pid, signal.SIGTERM)
        elif process.poll() is None:
            process.terminate()
    except ProcessLookupError:
        pass
    if process.poll() is None:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                if os.getpgid(process.pid) == process.pid:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
            process.wait()


@contextmanager
def managed_gateway(trial_root, config_raw, url, executable):
    port = loopback_port(url)
    if port in (None, 4412):
        raise ValueError("managed trial gateway has an invalid loopback endpoint")
    validate_gateway_config_bytes(config_raw)
    stop_recorded_gateway(trial_root, url)
    key = "sk-" + secrets.token_hex(24)
    config_path = Path(trial_root) / "state" / "gateway" / GATEWAY_CONFIG
    runtime = tempfile.TemporaryDirectory(prefix="opencode-trial-gateway-")
    process = None
    log_fd = None
    try:
        env = gateway_environment(config_raw, key, runtime.name)
        log_fd = open_gateway_log(trial_root)
        process = subprocess.Popen(
            [str(executable), "--config", str(config_path),
             "--host", "127.0.0.1", "--port", str(port)],
            env=env, cwd=runtime.name, stdin=subprocess.DEVNULL,
            stdout=log_fd, stderr=subprocess.STDOUT, close_fds=True,
            start_new_session=True,
        )
        write_gateway_pid(trial_root, process.pid)
        wait_for_gateway(process, url, key)
        yield key
    finally:
        if process is not None:
            terminate_gateway(process)
            remove_gateway_pid(trial_root)
        if log_fd is not None:
            os.close(log_fd)
        runtime.cleanup()


def client_environment(path, key):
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
        "OPENCODE_STACK_MEMORY_PYTHON": str(Path(sys.executable).absolute()),
    }
    for name in ("TERM", "LANG"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def start_client(binary, extra, env):
    return subprocess.Popen([str(binary), *extra], env=env)


def wait_client(process):
    previous = {}

    def stop(signum, frame):
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, stop)
        except (OSError, ValueError):
            pass
    try:
        code = process.wait()
        return code if code >= 0 else 128 - code
    finally:
        for signum, handler in previous.items():
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def cleanup_created_trial(home, path):
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISDIR(info.st_mode):
            return
        check_owned(info)
        check_private(info, "directory")
        shutil.rmtree(path)
    lock = path.parent / LOCK
    try:
        lock_info = os.stat(lock, follow_symlinks=False)
    except FileNotFoundError:
        lock_info = None
    if lock_info is not None and stat.S_ISREG(lock_info.st_mode) and lock_info.st_uid == os.geteuid():
        lock.unlink()
    current = path.parent
    for _ in range(len(TRIAL_PARENT)):
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def launch_managed(home, args, binary, extra):
    executable = find_litellm()
    engram_binary = getattr(args, "engram_binary", None) if args is not None else None
    details = prepare_managed_trial(
        home, os.environ.get(GATEWAY_PROFILE_ENV, ""), engram_binary
    )
    path = details["path"]
    try:
        with managed_gateway(path, details["config_raw"], details["url"], executable) as key:
            print(delegation_preflight(details["url"]), flush=True)
            process = start_client(binary, extra, client_environment(path, key))
            return wait_client(process)
    except SystemExit:
        raise
    except (ValueError, OSError, RuntimeError, AssertionError):
        if details["created"]:
            cleanup_created_trial(home, path)
        raise


def discard_trial(home):
    base = home.joinpath(*TRIAL_PARENT)
    explicit = os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", "")
    expected_url = validate_url(explicit) if explicit else None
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
        trial_mode = None
        trial_url = None
        if has_trial:
            trial_mode, trial_url = validate_existing_trial(parent, expected_url)
        staging = staging_snapshots(parent, expected_url)
        if not has_trial and not staging:
            raise ValueError("no trial to discard")
        before = discard_snapshot(parent, expected_url) if has_trial else None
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
            or staging_snapshots(parent, expected_url) != staging
            or (has_trial and discard_snapshot(parent, expected_url) != before)
        ):
            raise ValueError("trial changed after preview")
        check_owned(current_lock)
        if has_trial and trial_mode == "managed":
            stop_recorded_gateway(path, trial_url)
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
            remove_staging(parent, name, expected_url, snapshot)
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
    explicit = os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", "")
    expected_url = validate_url(explicit) if explicit else None
    with ExitStack() as stack:
        parent = stack.enter_context(trial_parent(home, create=False))
        if os.fstat(parent).st_mode & 0o077:
            raise ValueError("trial parent is not private")
        lock = stack.enter_context(trial_lock(parent, create=False))
        if entry_info(parent, "trial") is None:
            raise ValueError("no trial to adopt")
        _, trial_url = validate_existing_trial(parent, expected_url)
        if loopback_port(ordinary_url) is None or ordinary_url == trial_url:
            raise ValueError("ordinary gateway must be a distinct http://127.0.0.1:PORT/v1 endpoint")
        trial_before = discard_snapshot(parent, expected_url)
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
                or current_lock.st_nlink != 1
                or discard_snapshot(parent, expected_url) != trial_before):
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
        "--engram-binary",
        help="install a verified copy of this absolute Engram executable and the bundled memory plugin in a fresh trial",
    )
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
        or args.engram_binary is not None
    ):
        parser.error(
            "discard, adoption, rollback and preflight cannot be combined with "
            "--continue, --prompt, --binary or --engram-binary"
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
            explicit = os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", "")
            url = validate_url(explicit) if explicit else None
            print(json.dumps(preflight_report(home, url), indent=2, sort_keys=True))
            return 0
        explicit = os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", "")
        if explicit:
            url = validate_url(explicit)
            key = os.environ.get("OPENCODE_TRIAL_GATEWAY_KEY", "")
            if not key.strip():
                raise ValueError("missing trial gateway key in OPENCODE_TRIAL_GATEWAY_KEY")
        else:
            url = None
            key = None
        binary = find_opencode(args.binary)
        extra = ["--standalone"]
        if args.resume:
            extra.append("--continue")
        if args.prompt is not None:
            if not args.prompt.strip() or args.prompt.startswith("-"):
                raise ValueError("expected a nonempty prompt without a leading dash")
            extra = ["run", *extra, args.prompt]
        if url is None:
            return launch_managed(home, args, binary, extra)
        path = prepare_trial(home, url, args.engram_binary)
        env = client_environment(path, key)
        print(delegation_preflight(url), flush=True)
        os.execve(str(binary), [str(binary), *extra], env)
    except (ValueError, OSError, TypeError, KeyError, RecursionError,
            RuntimeError, AssertionError) as exc:
        print(f"trial: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
