import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("install_inventory.py")
MIGRATE = SCRIPT.with_name("migrate_profile.py")


class InventoryTest(unittest.TestCase):
    def test_rejects_linked_home_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "real/home").mkdir(parents=True)
            (root / "linked").symlink_to(root / "real", target_is_directory=True)
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--home", root / "linked/home"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertFalse(result.stdout)

    def test_reports_managed_artifact_records_without_reading_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            agents = home / "Library/LaunchAgents"
            backup = agents / ".opencode-stack-managed-jobs"
            backup.mkdir(parents=True)
            journal = agents / ".opencode-stack-service-lifecycle.json"
            journal.write_text('{"private":"do-not-print"}')
            result = subprocess.run([sys.executable, str(SCRIPT), "--home", tmp],
                                    capture_output=True, text=True, check=True)
            report = json.loads(result.stdout)
            self.assertEqual(report["schema_version"], 2)
            kinds = {entry["path"]: entry["kind"] for entry in report["paths"]}
            self.assertEqual(kinds["Library/LaunchAgents/.opencode-stack-managed-jobs"], "directory")
            self.assertEqual(kinds["Library/LaunchAgents/.opencode-stack-service-lifecycle.json"], "file")
            self.assertNotIn("do-not-print", result.stdout)
            journal.unlink()
            journal.symlink_to("/etc/passwd")
            report = json.loads(subprocess.run([sys.executable, str(SCRIPT), "--home", tmp],
                                               capture_output=True, text=True, check=True).stdout)
            kinds = {entry["path"]: entry["kind"] for entry in report["paths"]}
            self.assertEqual(
                kinds["Library/LaunchAgents/.opencode-stack-service-lifecycle.json"],
                "symlink",
            )

    def test_rejects_inconsistent_record_and_linked_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / ".config/opencode"
            directory.mkdir(parents=True)
            target = directory / "opencode.json"
            target.write_bytes(b"{}")
            backup = directory / ".opencode-stack-migration.json"
            record = {"profile": "a" * 64, "existed": False, "before": "e30=", "after": "e30="}
            backup.write_text(json.dumps(record))
            def status():
                result = subprocess.run([sys.executable, str(SCRIPT), "--home", tmp],
                                        capture_output=True, text=True, check=True)
                return json.loads(result.stdout)["profile_status"]
            self.assertEqual(status(), "invalid_backup")
            record["before"] = ""
            backup.write_text(json.dumps(record))
            self.assertEqual(status(), "managed")
            os.link(target, Path(tmp) / "linked")
            self.assertEqual(status(), "unverified")

    def test_real_migration_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            profile = home / "profile.json"
            profile.write_text(
                json.dumps(
                    {
                        "model": "local-gateway/auto",
                        "providers": {
                            "local-gateway": {
                                "models": {"auto": {"name": "Auto"}, "work": {"name": "Work"}},
                                "settings": {
                                    "baseURL": "http://127.0.0.1:4412/v1",
                                    "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
                                },
                            }
                        },
                    }
                )
            )

            def inventory():
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "--home", tmp],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                return json.loads(result.stdout)

            def migrate(action):
                subprocess.run(
                    [sys.executable, str(MIGRATE), action, "--home", tmp, "--profile", str(profile)],
                    capture_output=True,
                    text=True,
                    check=True,
                )

            self.assertEqual(inventory()["profile_status"], "fresh")
            target = home / ".config/opencode/opencode.json"
            target.parent.mkdir(parents=True)
            target.write_text("{}")
            self.assertEqual(inventory()["profile_status"], "untracked")
            migrate("apply")
            after = target.read_bytes()
            self.assertEqual(inventory()["profile_status"], "managed")
            target.write_text("{}")
            self.assertEqual(inventory()["profile_status"], "interrupted")
            target.write_text('{"changed":true}')
            self.assertEqual(inventory()["profile_status"], "drift")
            with target.open("wb") as larger:
                larger.truncate(10_000_001)
            self.assertEqual(inventory()["profile_status"], "unverified")
            target.write_bytes(after)
            migrate("rollback")
            self.assertEqual(inventory()["profile_status"], "untracked")
            (target.parent / "opencode.jsonc").write_text("{}")
            self.assertTrue(inventory()["possible_duplicates"])
            for name in (".local/bin/opencode", ".opencode/bin/opencode"):
                binary = home / name
                binary.parent.mkdir(parents=True)
                binary.touch()
            self.assertEqual(len(inventory()["possible_duplicates"]), 2)
            (target.parent / ".opencode-stack-migration.json").write_text("invalid")
            self.assertEqual(inventory()["profile_status"], "invalid_backup")
            target.unlink()
            target.symlink_to("/etc/passwd")
            report = inventory()
            self.assertEqual(
                next(x["kind"] for x in report["paths"] if x["path"].endswith("/opencode.json")),
                "symlink",
            )
            self.assertNotIn("root:", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
