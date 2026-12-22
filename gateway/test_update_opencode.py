import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import update_opencode as updater


@unittest.skipUnless(sys.platform == "darwin", "macOS directory exchange")
class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runtime = self.root / "runtime"
        self.active = self.runtime / "opencode" / updater.CLI
        self.active.parent.mkdir(parents=True)
        self.active.write_text("old")
        (self.root / "versions.json").write_text(json.dumps({"opencode_npm": "@opencode/cli@latest"}))
        self.enterContext(patch.object(updater, "ROOT", self.root))
        self.enterContext(patch.object(updater, "RUNTIME", self.runtime))
        self.enterContext(patch.object(updater.platform, "machine", return_value="arm64"))
        self.version = self.enterContext(patch.object(updater.subprocess, "check_output"))
        self.version.side_effect = ["2.6.1", "opencode v2.5.0", "opencode v2.6.1"]
        self.checks = []

    def stage(self, command, **kwargs):
        if command[0] == "npm":
            directory = Path(command[command.index("--prefix") + 1])
            native = directory / "node_modules/@opencode/cli-darwin-arm64/bin/opencode"
            native.parent.mkdir(parents=True)
            native.write_text("new")
            entry = directory / "node_modules/@opencode/cli/bin/opencode.exe"
            entry.parent.mkdir(parents=True)
            link = directory / updater.CLI
            link.parent.mkdir(parents=True)
            link.symlink_to("../@opencode/cli/bin/opencode.exe")
        else:
            self.assertEqual(command[0], sys.executable)
            self.assertEqual(command[-2], "--binary")
            self.assertEqual(command[-1].read_text(), "new")
            self.checks.append(command[2].name)

    def test_current_version_skips_installation(self):
        self.version.side_effect = ["2.6.1", "opencode v2.6.1"]
        with patch.object(subprocess, "run") as run:
            updater.update()
            run.assert_not_called()

    def test_failed_cli_regression_keeps_old_binary(self):
        def fail(command, **kwargs):
            self.stage(command)
            if self.checks:
                raise subprocess.CalledProcessError(1, command)
        with patch.object(subprocess, "run", side_effect=fail), self.assertRaises(subprocess.CalledProcessError):
            updater.update()
        self.assertEqual(self.active.read_text(), "old")

    def test_review_plugin_failure_reaches_updater_before_promotion(self):
        from contextlib import nullcontext
        from opencode import cli_regressions

        seen = []
        archive = self.runtime / "opencode-rollback.tar"
        archive.write_bytes(b"last working archive")

        def stage_or_check(command, **kwargs):
            self.assertTrue(kwargs["check"])
            if command[0] == "npm":
                self.stage(command)
            elif command[2].name == "cli_regressions.py":
                self.stage(command)
                cli_regressions.run(command[-1])
            else:
                candidate = Path(kwargs["env"]["OPENCODE_TEST_BINARY"])
                self.assertEqual(candidate.read_text(), "new")
                self.assertNotEqual(candidate, self.active)
                seen.append(command[2].name)
                if seen[-1] == "test_decision_review_integration.py":
                    raise subprocess.CalledProcessError(7, command)

        with patch.object(cli_regressions, "gateway_session", return_value=nullcontext({})), \
             patch.object(subprocess, "run", side_effect=stage_or_check), \
             patch.object(updater, "promote") as promote, \
             self.assertRaises(subprocess.CalledProcessError) as error:
            updater.update()
        self.assertEqual(error.exception.returncode, 7)
        self.assertEqual(seen[-1], "test_decision_review_integration.py")
        self.assertEqual(self.active.read_text(), "old")
        self.assertEqual(archive.read_bytes(), b"last working archive")
        self.assertFalse(list(self.runtime.glob(".cli-stage-*")))
        promote.assert_not_called()

    def test_failed_activation_restores_old_binary(self):
        archive = self.runtime / "opencode-rollback.tar"
        archive.write_bytes(b"last working archive")
        missing = self.runtime / "stage/missing"
        missing.parent.mkdir()
        with self.assertRaises(FileNotFoundError):
            updater.promote(missing, self.runtime)
        self.assertEqual(archive.read_bytes(), b"last working archive")
        self.assertEqual(self.active.read_text(), "old")

    def test_hung_version_probe_does_not_block_repair(self):
        self.version.side_effect = ["2.6.1", subprocess.TimeoutExpired("probe", 20), "opencode v2.6.1"]
        with patch.object(subprocess, "run", side_effect=self.stage):
            updater.update()
        self.assertEqual(self.active.read_text(), "new")

    def test_install_archives_old_runtime_after_all_checks(self):
        with patch.object(subprocess, "run", side_effect=self.stage):
            updater.update()
        self.assertEqual(self.checks, ["cli_regressions.py"])
        self.assertEqual(self.active.read_text(), "new")
        with tarfile.open(self.runtime / "opencode-rollback.tar") as archive:
            self.assertEqual(archive.extractfile("opencode/" + str(updater.CLI)).read(), b"old")
