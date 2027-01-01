"""Native GSD recovery binding tests using disposable local Git repositories."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import gsd_session


class RecoveryBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.state = self.root / "state"
        subprocess.run(["git", "init", "-q", "-b", "feature", str(self.project)], check=True)
        (self.project / "file.txt").write_text("fixture\n")
        subprocess.run(["git", "-C", str(self.project), "add", "file.txt"], check=True)
        subprocess.run(["git", "-C", str(self.project), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True)

    def test_binding_uses_current_revision_and_ignores_git_overrides(self):
        expected = subprocess.check_output(
            ["git", "-C", str(self.project), "rev-parse", "HEAD"], text=True).strip()
        with patch.dict(os.environ, {"GIT_DIR": str(self.root / "other")}, clear=False):
            actual = gsd_session.recovery_options(self.project, {
                "stateDir": str(self.state), "profile": "personal"})
        self.assertEqual(actual["branch"], "feature")
        self.assertEqual(actual["head"], expected)
        self.assertEqual(actual["state_dir"], str(self.state))
        self.assertTrue(actual["authorized"])
        self.assertEqual(actual["profile"], "personal")

    def test_rejects_in_project_state_unknown_options_and_detached_head(self):
        for value in ({"stateDir": str(self.project / "state"), "profile": "work"},
                      {"stateDir": str(self.state), "profile": "work", "owner": "other"},
                      {"stateDir": str(self.state), "profile": "work", "deliveryId": "bad"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                gsd_session.recovery_options(self.project, value)
        subprocess.run(["git", "-C", str(self.project), "checkout", "-q", "--detach"], check=True)
        with self.assertRaisesRegex(ValueError, "current Git revision"):
            gsd_session.recovery_options(self.project, {"stateDir": str(self.state), "profile": "work"})


if __name__ == "__main__":
    unittest.main()
