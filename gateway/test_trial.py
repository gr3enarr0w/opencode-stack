import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("trial.py")


class TrialTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.binary = self.home / "opencode"
        self.binary.write_text('#!/bin/sh\nenv\nprintf "ARGS:%s\\n" "$*"\n')
        self.binary.chmod(0o700)
        self.env = dict(
            os.environ,
            OPENCODE_TRIAL_GATEWAY_URL="http://127.0.0.1:4001/v1",
            OPENCODE_TRIAL_GATEWAY_KEY="trial-key",
            OPENAI_API_KEY="ambient-secret",
        )
        self.path = self.home / ".local/share/opencode-stack/trial"

    def call(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--home", str(self.home), "--binary", str(self.binary), *args],
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_initialization_resume_and_isolation(self):
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ARGS:--standalone", result.stdout)
        self.assertIn("OPENCODE_GATEWAY_KEY=trial-key", result.stdout)
        self.assertNotIn("ambient-secret", result.stdout)
        config = json.loads((self.path / "config/opencode/opencode.json").read_text())
        self.assertEqual(config["enabled_providers"], ["local-gateway"])
        result = self.call("--prompt", "hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ARGS:run --standalone hello", result.stdout)
        self.assertNotEqual(self.call("--", "run", "hello").returncode, 0)

    def test_invalid_url_and_key(self):
        for url in ("http://localhost:4001/v1", "http://127.0.0.1:4412/v1", "http://127.0.0.1:65536/v1"):
            self.env["OPENCODE_TRIAL_GATEWAY_URL"] = url
            self.assertEqual(self.call().returncode, 2)
        self.env["OPENCODE_TRIAL_GATEWAY_URL"] = "http://127.0.0.1:4001/v1"
        self.env["OPENCODE_TRIAL_GATEWAY_KEY"] = ""
        self.assertEqual(self.call().returncode, 2)

    def test_unknown_and_drift(self):
        self.path.mkdir(parents=True)
        self.assertEqual(self.call().returncode, 2)
        self.path.rmdir()
        self.assertEqual(self.call().returncode, 0)
        (self.path / "config/opencode/opencode.json").write_text("{}")
        self.assertEqual(self.call().returncode, 2)

    def test_symlink(self):
        self.path.parent.mkdir(parents=True)
        self.path.symlink_to(self.home, target_is_directory=True)
        self.assertEqual(self.call().returncode, 2)

    def test_no_override_or_implicit_adoption(self):
        for args in (("--profile", "work"), ("--prompt", "--attach"), ("--config", "existing.json")):
            self.assertEqual(self.call(*args).returncode, 2)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.call().returncode, 0)
        self.assertIn("ARGS:--standalone --continue", self.call("--continue").stdout)
        self.env["OPENCODE_TRIAL_GATEWAY_URL"] = "http://127.0.0.1:4002/v1"
        self.assertEqual(self.call().returncode, 2)
        self.assertNotIn("trial-key", (self.path / "config/opencode/opencode.json").read_text())

    def test_linked_config_cannot_redirect_trial(self):
        self.assertEqual(self.call().returncode, 0)
        config = self.path / "config/opencode/opencode.json"
        original = self.home / "original.json"
        config.rename(original)
        config.symlink_to(original)
        result = self.call()
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("trial-key", result.stdout + result.stderr)

    def test_linked_client_storage_refused_before_launch(self):
        self.assertEqual(self.call().returncode, 0)
        original = self.home / "existing"
        original.mkdir()
        for folder in ("data", "state", "cache"):
            with self.subTest(folder=folder):
                linked = self.path / folder / "opencode"
                linked.symlink_to(original, target_is_directory=True)
                result = self.call("--continue")
                linked.unlink()
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("ARGS:", result.stdout)
        self.assertEqual(list(original.iterdir()), [])
