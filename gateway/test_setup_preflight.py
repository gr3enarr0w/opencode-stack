import tempfile
import subprocess
import sys
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import setup_preflight as preflight


class PreflightTests(unittest.TestCase):
    def test_fresh_and_existing_without_reading_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with (
                patch("setup_preflight.executable", return_value=True),
                patch("setup_preflight.subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
            ):
                lines, status = preflight.inspect(
                    home, {}, system=lambda: "Darwin", which=lambda _: "/bin/tool"
                )
                self.assertEqual(status, 0)
                self.assertIn("fresh", "\n".join(lines))
                self.assertNotIn("secret-value", "\n".join(lines))
                (home / ".config/opencode").mkdir(parents=True)
                lines, _ = preflight.inspect(
                    home, {}, system=lambda: "Darwin", which=lambda _: "/bin/tool"
                )
                self.assertIn("existing artifacts", "\n".join(lines))

    def test_failures_and_port_conflict(self):
        def denied(*args):
            raise OSError("fixture")

        lines, status = preflight.inspect(
            Path("/nonexistent-preflight-fixture"),
            {},
            system=lambda: "Linux",
            which=lambda _: None,
            socket_factory=denied,
        )
        self.assertEqual(status, 1)
        self.assertIn("macOS is required", "\n".join(lines))
        self.assertIn("Missing git", "\n".join(lines))
        self.assertIn("Port 4412 (LiteLLM) cannot be bound", "\n".join(lines))

    def test_override_and_dangling_symlink_are_existing(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".config").mkdir()
            (home / ".config/opencode").symlink_to(home / "missing")
            with (
                patch("setup_preflight.executable", return_value=True),
                patch("setup_preflight.subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
            ):
                lines, _ = preflight.inspect(
                    home,
                    {"OPENCODE_CONFIG_CONTENT": "private-content"},
                    system=lambda: "Darwin",
                    which=lambda _: "/bin/tool",
                )
            self.assertIn("existing artifacts", "\n".join(lines))
            self.assertNotIn("private-content", "\n".join(lines))

    def test_searchable_directory_is_not_an_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch("setup_preflight.os.access", return_value=True),
                patch.object(Path, "is_file", return_value=False),
            ):
                lines, status = preflight.inspect(
                    Path(tmp), {"OPENCODE_STACK_POSTGRES_BIN": tmp}, system=lambda: "Darwin", which=lambda _: "/bin/tool"
                )
            self.assertEqual(status, 1)
            self.assertIn("PostgreSQL", str(lines))

    def test_cli_exit_and_redaction(self):
        env = dict(os.environ, OPENCODE_CONFIG_CONTENT="private-content")
        result = subprocess.run(
            [sys.executable, str(Path(preflight.__file__)), "--home", "/nonexistent-preflight-fixture"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("private-content", result.stdout + result.stderr)
        self.assertIn("OPENCODE_CONFIG_CONTENT is set", result.stdout)


if __name__ == "__main__":
    unittest.main()
