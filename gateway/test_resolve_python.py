"""Exercise the shell resolver and all runtime entry points with local executables."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

GATEWAY = Path(__file__).resolve().parent
RESOLVER = GATEWAY / "resolve-python.sh"


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="runtime fixture ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = dict(HOME=str(self.root), PATH=str(self.root) + os.pathsep + os.defpath)
        self.marker = self.root / "called"
        self.resolver = self.root / RESOLVER.name
        # Keep globally installed interpreters out of deterministic discovery tests.
        self.resolver.write_text(
            RESOLVER.read_text()
            .replace(
                "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3",
                '"$HOME/framework python"',
            )
            .replace("/opt/homebrew/bin /usr/local/bin", '"$HOME/brew" "$HOME/intel"')
        )

    def executable(self, name, script):
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("#!/bin/sh\n" + script + "\n")
        target.chmod(0o700)
        return target

    def invoke(self, script, *args):
        return subprocess.run(
            ["/bin/sh", script, *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=8,
            cwd=self.root,
        )

    def test_continue_past_incompatible_python(self):
        self.executable("python3.12", "exit 1")
        good = self.executable("bin/python3.12", "echo cpython 3 12")
        self.env["PATH"] += os.pathsep + str(good.parent)
        self.assertEqual(self.invoke(self.resolver).stdout.strip(), str(good))

    def test_sparse_service_path_finds_homebrew(self):
        self.env["PATH"] = os.defpath
        target = self.executable("brew/python3.12", "echo cpython 3 12")
        self.assertEqual(self.invoke(self.resolver).stdout.strip(), str(target))

    def test_missing_python_override_does_not_fall_back(self):
        self.executable("python3.12", ': > "$HOME/called"')
        for override in ("", "python3.12", "/usr/bin/true", str(self.root / "missing"), str(self.root)):
            self.env["OPENCODE_STACK_PYTHON"] = override
            result = self.invoke(RESOLVER)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.marker.exists())
            self.assertFalse(result.stdout)

    def test_framework_path_and_offline_uv(self):
        framework = self.executable(
            "framework python", 'test "$1" = -I && test "$4" = -c && echo cpython 3 12'
        )
        local = self.executable("python3.12", "echo cpython 3 12")
        self.assertEqual(self.invoke(self.resolver).stdout.strip(), str(framework))
        framework.unlink()
        self.assertEqual(self.invoke(self.resolver).stdout.strip(), str(local))
        local.unlink()
        self.assertNotEqual(self.invoke(self.resolver).returncode, 0)
        managed = self.executable("managed python", "echo cpython 3 12")
        self.executable(
            ".local/bin/uv",
            'test "$*" = "--no-cache --no-config python find --offline --no-python-downloads --system 3.12" && echo "$HOME/managed python"',
        )
        self.assertEqual(self.invoke(self.resolver).stdout.strip(), str(managed))

    def test_launchers_refuse_missing_python_before_changes_and_use_override(self):
        self.env["OPENCODE_STACK_PYTHON"] = str(self.root / "missing")
        self.env["OPENCODE_STACK_LEGACY"] = "1"
        self.env["OPENCODE_BROKER_MONTHLY_BUDGET_USD"] = "1"
        for name, args in (
            ("prepare-local.sh", []),
            ("run-catalog.sh", []),
            ("run-service.sh", ["broker"]),
        ):
            shutil.copy(GATEWAY / name, self.root)
            result = self.invoke(self.root / name, *args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("OPENCODE_STACK_PYTHON", result.stderr)
            self.assertFalse((self.root / "runtime").exists())
        binary = self.executable(
            "selected python", 'if [ "$1" = -I ]; then echo cpython 3 12; exit 0; fi\necho "$2"'
        )
        self.env.update(OPENCODE_STACK_PYTHON=str(binary), AA_API_KEY="fixture")
        for name, args, expected in (
            ("run-catalog.sh", [], "catalog.py"),
            ("run-catalog.sh", ["--discover-only"], "catalog.py"),
            ("run-service.sh", ["broker"], "broker.py"),
        ):
            result = self.invoke(self.root / name, *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(self.root / expected))
