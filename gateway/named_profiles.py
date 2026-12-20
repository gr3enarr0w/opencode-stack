#!/usr/bin/env python3
"""Create and run isolated OpenCode client profiles."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import fcntl
import hashlib

NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def root(home, create):
    home = Path(home)
    if not home.is_absolute() or home.is_symlink() or not home.is_dir():
        raise ValueError("--home must be an absolute existing directory")
    path = home
    for part in (".local", "share", "opencode-stack", "profiles"):
        path = path / part
        if path.is_symlink():
            raise ValueError("profile path contains a symlink")
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
    return path


def profile_path(base, name):
    if not NAME.fullmatch(name):
        raise ValueError("invalid profile name")
    path = base / name
    if path.is_symlink():
        raise ValueError("profile is a symlink")
    return path


def rewrite(config, port):
    # Import only the two generated aliases and supported capabilities. Never copy
    # provider keys, model labels, helpers, plugins, headers or other user state.
    if not isinstance(config, dict) or config.get("model") != "local-gateway/auto":
        raise ValueError("expected generated OpenCode profile")
    if config.get("mcp", {}) not in ({}, {"servers": {}}) or set(config) - {
        "$schema",
        "model",
        "providers",
        "policies",
        "mcp",
    }:
        raise ValueError("use a generated client profile without helpers, plugins or MCP grants")
    providers = config.get("providers", {})
    if not isinstance(providers, dict) or set(providers) != {"local-gateway"}:
        raise ValueError("expected local-gateway only")
    provider = providers["local-gateway"]
    package = "@opencode/ai/providers/openai-compatible"
    if provider.get("package") != package or provider.get("settings") != {
        "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
        "baseURL": "http://127.0.0.1:4412/v1",
    }:
        raise ValueError("expected generated loopback provider and key reference")
    models = {}
    for alias in ("auto", "work"):
        caps = provider["models"][alias]["capabilities"]
        if (
            type(caps.get("tools")) is not bool
            or caps.get("output") != ["text"]
            or caps.get("input") not in (["text"], ["text", "image"])
        ):
            raise ValueError("unsupported model capabilities")
        models[alias] = {
            "name": alias.title(),
            "capabilities": {k: caps[k] for k in ("input", "output", "tools")},
        }
    return {
        "model": "local-gateway/auto",
        "enabled_providers": ["local-gateway"],
        "providers": {
            "local-gateway": {
                "name": "Local Gateway",
                "package": package,
                "models": models,
                "env": ["OPENCODE_GATEWAY_KEY"],
                "settings": {
                    "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
                    "baseURL": f"http://127.0.0.1:{port}/v1",
                },
            }
        },
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
        ],
    }


CONFIG = "config/opencode/opencode.json"


def metadata(path):
    for entry in ("", "config", "config/opencode", "data", "cache", "state"):
        directory = path / entry
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("invalid or linked profile directory")
    for entry in ("profile.json", CONFIG):
        file = path / entry
        if file.is_symlink() or not file.is_file():
            raise ValueError("invalid or linked profile file")
    record = json.loads((path / "profile.json").read_bytes())
    if hashlib.sha256((path / CONFIG).read_bytes()).hexdigest() != record["digest"]:
        raise ValueError("generated client settings have changed")
    return record


def create_profile(base, path, config, port):
    if not 1 <= port <= 65535 or port == 4412:
        raise ValueError("choose a distinct gateway port other than the default 4412")
    client = rewrite(json.loads(Path(config).read_bytes()), port)
    with os.fdopen(os.open(base / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists() or path.is_symlink():
            raise ValueError("profile already exists")
        for other in base.iterdir():
            if NAME.fullmatch(other.name) and metadata(other)["port"] == port:
                raise ValueError("port already used by another profile")
        temp = Path(tempfile.mkdtemp(prefix=".profile-", dir=base))
        try:
            for folder in ("config", "config/opencode", "data", "cache", "state"):
                (temp / folder).mkdir(mode=0o700)
            raw = (json.dumps(client, indent=2) + "\n").encode()
            (temp / CONFIG).write_bytes(raw)
            record = {"port": port, "digest": hashlib.sha256(raw).hexdigest()}
            (temp / "profile.json").write_text(json.dumps(record) + "\n")
            os.rename(temp, path)
        finally:
            if temp.exists():
                shutil.rmtree(temp)
    print(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("create")
    create.add_argument("--home", required=True)
    create.add_argument("--profile", required=True)
    create.add_argument("--port", type=int, required=True)
    create.add_argument("--config", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--home", required=True)
    run = sub.add_parser("run")
    run.add_argument("--home", required=True)
    run.add_argument("--profile", required=True)
    run.add_argument("--binary", required=True)
    run.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        base = root(args.home, args.action == "create")
        if args.action == "list":
            if not base.exists():
                return 0
            for p in sorted(base.iterdir()):
                if not p.is_symlink() and p.is_dir() and NAME.fullmatch(p.name):
                    print(p.name)
            return 0
        path = profile_path(base, args.profile)
        if args.action == "create":
            create_profile(base, path, args.config, args.port)
            return 0
        metadata(path)
        binary = Path(args.binary)
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("--binary must be an absolute executable file")
        env = {
            "HOME": str(path),
            "XDG_CONFIG_HOME": str(path / "config"),
            "XDG_DATA_HOME": str(path / "data"),
            "XDG_CACHE_HOME": str(path / "cache"),
            "XDG_STATE_HOME": str(path / "state"),
            "PATH": os.defpath,
        }
        key_name = "OPENCODE_STACK_PROFILE_" + args.profile.upper().replace("-", "_") + "_API_KEY"
        if not os.environ.get(key_name, "").strip():
            raise ValueError(f"set the scoped key in {key_name}")
        env["OPENCODE_GATEWAY_KEY"] = os.environ[key_name]
        env["OPENCODE_CONFIG"] = str(path / CONFIG)
        env["OPENCODE_DISABLE_FREE_MODELS"] = "1"
        env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
        env["OPENCODE_DISABLE_MODELS_FETCH"] = "true"
        env["OPENCODE_DISABLE_DEFAULT_PLUGINS"] = "true"
        extra = args.args[1:] if args.args[:1] == ["--"] else args.args
        return subprocess.call([str(binary), *extra], env=env)
    except (KeyError, TypeError, AttributeError):
        print("Invalid profile data", file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"named-profiles: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
