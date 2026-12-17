"""Stage the stable OpenCode CLI, test it in isolation and retain one rollback archive."""
import ctypes
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime"
CLI = Path("node_modules/.bin/opencode")


def swap(left, right):
    """Atomically exchange same-volume directories on macOS (sys/stdio.h)."""
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(os.fsencode(left), os.fsencode(right), 0x00000002):  # RENAME_SWAP
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def promote(candidate, runtime):
    active = runtime / "opencode"
    if not active.exists():
        candidate.rename(active)
        return
    if active.is_symlink() or not (active / CLI).is_file():
        raise ValueError("Unexpected installation layout. Check runtime/opencode.")
    backup = candidate.parent / "rollback.tar"
    with tarfile.open(backup, "w") as archive:
        archive.add(active, arcname="opencode")
    swap(candidate, active)
    try:
        backup.replace(runtime / "opencode-rollback.tar")
    except OSError:
        swap(candidate, active)
        raise


def update():
    spec = json.loads((ROOT / "versions.json").read_text())["opencode_npm"]
    if spec != "@opencode/cli@latest":
        raise ValueError("Expected the stable OpenCode channel")
    npm = ["npm", "--registry=https://registry.npmjs.org", "--fetch-retries=1"]
    version = subprocess.check_output(npm + ["view", spec, "version"], text=True, timeout=90).strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Invalid stable version")
    with tempfile.TemporaryDirectory(dir=RUNTIME, prefix=".cli-stage-") as tmp:
        stage = Path(tmp)
        active = RUNTIME / "opencode" / CLI
        env = {"PATH": os.environ["PATH"], "HOME": tmp, "XDG_DATA_HOME": str(stage / "data")}

        def installed(binary):
            return subprocess.check_output([binary, "--version"], text=True, cwd=stage,
                                           env=env, timeout=20).strip() == f"opencode v{version}"

        try:
            current = active.is_file() and installed(active)
        except (OSError, subprocess.SubprocessError):
            current = False
        if current:
            print(f"OpenCode {version} already current")
            return
        candidate = stage / "candidate"
        subprocess.run(npm + ["install", "--prefix", str(candidate), "--no-audit", "--no-fund",
                              "--ignore-scripts", "--save-exact", f"@opencode/cli@{version}"],
                       check=True, timeout=300)
        # Select the native macOS executable without running npm lifecycle scripts.
        arch = {"arm64": "arm64", "x86_64": "x64"}[platform.machine()]
        native = candidate / "node_modules/@opencode" / f"cli-darwin-{arch}/bin/opencode"
        entry = candidate / "node_modules/@opencode/cli/bin/opencode.exe"
        if not native.is_file() or native.is_symlink():
            raise ValueError("Missing native OpenCode package")
        entry.unlink(missing_ok=True)
        os.link(native, entry)
        if not installed(candidate / CLI):
            raise ValueError("Downloaded CLI version differs from registry")
        for mode in ("run", "mini", "tui"):
            subprocess.run([sys.executable, "-B", ROOT / "opencode/test_cli_ux.py",
                            "--binary", candidate / CLI, "--mode", mode], check=True, timeout=90)
        promote(candidate, RUNTIME)
        print(f"Activated OpenCode {version}")


if __name__ == "__main__":
    os.umask(0o077)
    RUNTIME.mkdir(exist_ok=True)
    with (RUNTIME / ".opencode-update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        update()
