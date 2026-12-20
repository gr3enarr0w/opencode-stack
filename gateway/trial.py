#!/usr/bin/env python3
"""Launch an isolated, persistent OpenCode trial."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

CONFIG = "config/opencode/opencode.json"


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


def prepare_trial(home, url):
    base = home
    for part in (".local", "share", "opencode-stack"):
        base = base / part
        if base.is_symlink():
            raise ValueError("linked trial path")
        base.mkdir(mode=0o700, exist_ok=True)
    path = base / "trial"
    raw = (json.dumps(client_config(url), indent=2) + "\n").encode()
    record = {"version": 1, "digest": hashlib.sha256(raw).hexdigest()}
    with os.fdopen(
        os.open(base / ".trial.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists() and not path.is_symlink():
            temp = Path(tempfile.mkdtemp(prefix=".trial-", dir=base))
            try:
                for folder in ("config", "config/opencode", "data", "cache", "state"):
                    (temp / folder).mkdir(mode=0o700)
                (temp / CONFIG).write_bytes(raw)
                (temp / "trial.json").write_text(json.dumps(record) + "\n")
                os.rename(temp, path)
            finally:
                if temp.exists():
                    shutil.rmtree(temp)
        for entry in ("", "config", "config/opencode", "data", "cache", "state"):
            item = path / entry
            if item.is_symlink() or not item.is_dir():
                raise ValueError("invalid or linked trial directory")
        # OpenCode creates these beneath the XDG roots on first launch.
        for folder in ("data", "state", "cache"):
            storage = path / folder / "opencode"
            if storage.is_symlink() or (storage.exists() and not storage.is_dir()):
                raise ValueError("invalid or linked OpenCode storage")
        for entry in ("trial.json", CONFIG):
            item = path / entry
            if item.is_symlink() or not item.is_file():
                raise ValueError("invalid or linked trial file")
        if (
            json.loads((path / "trial.json").read_text()) != record
            or (path / CONFIG).read_bytes() != raw
        ):
            raise ValueError("trial configuration has changed")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--binary", default=shutil.which("opencode"))
    parser.add_argument(
        "--continue", dest="resume", action="store_true", help="resume the latest trial session"
    )
    parser.add_argument("--prompt", help="run a single prompt instead of opening the terminal interface")
    args = parser.parse_args(argv)
    try:
        url = os.environ.get("OPENCODE_TRIAL_GATEWAY_URL", "")
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", url)
        if not match or not 1 <= int(match[1]) <= 65535 or int(match[1]) == 4412:
            raise ValueError(
                "set OPENCODE_TRIAL_GATEWAY_URL to a dedicated http://127.0.0.1:PORT/v1 (not port 4412)"
            )
        key = os.environ.get("OPENCODE_TRIAL_GATEWAY_KEY", "")
        if not key.strip():
            raise ValueError("missing trial gateway key in OPENCODE_TRIAL_GATEWAY_KEY")
        binary = Path(args.binary or "")
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("binary must be an absolute executable file")
        home = Path(args.home)
        if not home.is_absolute() or home.is_symlink() or not home.is_dir():
            raise ValueError("home must be an absolute existing directory")
        extra = ["--standalone"]
        if args.resume:
            extra.append("--continue")
        if args.prompt is not None:
            if not args.prompt.strip() or args.prompt.startswith("-"):
                raise ValueError("expected a nonempty prompt without a leading dash")
            extra = ["run", *extra, args.prompt]
        path = prepare_trial(home, url)
        env = {
            "HOME": str(path),
            "XDG_CONFIG_HOME": str(path / "config"),
            "XDG_DATA_HOME": str(path / "data"),
            "XDG_CACHE_HOME": str(path / "cache"),
            "XDG_STATE_HOME": str(path / "state"),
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
    except (ValueError, OSError, TypeError, KeyError) as exc:
        print(f"trial: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
