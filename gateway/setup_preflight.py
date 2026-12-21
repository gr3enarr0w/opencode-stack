#!/usr/bin/env python3
"""Read-only host and installation preflight; never reads configuration contents."""

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess

PORTS = (
    (4412, "LiteLLM"),
    (4413, "Laya (optional)"),
    (4414, "PostgreSQL"),
    (4418, "Grounded Docs (optional)"),
    (11434, "Ollama"),
)
TOOLS = ("git", "brew", "node", "npm", "uv", "ollama")


def executable(path):
    return Path(path).is_file() and os.access(path, os.X_OK)


def inspect(home, environ, system=platform.system, which=shutil.which, socket_factory=socket.socket):
    findings = []
    blocked = False

    def report(level, message):
        nonlocal blocked
        findings.append(f"{level}: {message}")
        blocked |= level == "ERROR"

    if not home.is_dir():
        report("ERROR", "Home directory does not exist or is not a directory.")
    if system() != "Darwin":
        report("ERROR", "macOS is required by the documented installation.")
    for name in TOOLS:
        if not which(name):
            report("ERROR", f"Missing {name}; install it before setup.")
    try:
        result = subprocess.run(
            ["/bin/sh", Path(__file__).with_name("resolve-python.sh")],
            env=environ,
            timeout=15,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            report(
                "ERROR", "Python 3.12 unavailable. Check OPENCODE_STACK_PYTHON or install CPython 3.12."
            )
        else:
            report("INFO", "Python 3.12 runtime verified.")
    except (OSError, subprocess.TimeoutExpired):
        report("ERROR", "Unable to verify Python 3.12 runtime.")
    version = json.loads((Path(__file__).parent / "versions.json").read_text())["postgres_local"]
    try:
        pg = subprocess.run(["/bin/sh", Path(__file__).with_name("resolve-postgres.sh"), version],
                            env=environ, timeout=15, capture_output=True, check=False)
        if pg.returncode:
            report("ERROR", f"Pinned PostgreSQL {version} executables are unavailable.")
    except (OSError, subprocess.TimeoutExpired):
        report("ERROR", "Unable to verify PostgreSQL executables.")
    gateway = home / ".config/rex/gateway"
    config = home / ".config/opencode"
    overrides = ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT", "XDG_CONFIG_HOME")
    existing = any(p.exists() or p.is_symlink() for p in (gateway, config)) or any(
        environ.get(k) for k in overrides
    )
    report(
        "INFO",
        "Installation: existing artifacts detected."
        if existing
        else "Installation: fresh (no default gateway or client directory detected).",
    )
    report(
        "INFO",
        "Choices: upgrade preserves existing state after backup; clean setup requires a new empty location; side-by-side requires separate paths and ports.",
    )
    for key in overrides:
        if environ.get(key):
            report(
                "WARN", f"{key} is set; review the active client configuration path before proceeding."
            )
    for port, name in PORTS:
        try:
            with socket_factory(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", port))
        except OSError:
            report(
                "WARN",
                f"Port {port} ({name}) cannot be bound; identify its owner and choose an appropriate existing service or separate port.",
            )
        else:
            report("INFO", f"Port {port} ({name}) is available on IPv4 loopback at check time.")
    report(
        "INFO",
        "Runtime requires PostgreSQL, LiteLLM, a compatible Ollama Strands checkpoint and authorized provider configuration; verify versions and credentials separately.",
    )
    return findings, 1 if blocked else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path.home(), help="home directory to inspect")
    args = parser.parse_args()
    findings, status = inspect(args.home, os.environ)
    print("\n".join(findings))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
