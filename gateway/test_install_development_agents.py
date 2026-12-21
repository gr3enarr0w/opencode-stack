import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ProjectRoles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = root / "project"
        self.project.mkdir()
        self.target = self.project / ".opencode/opencode.json"
        self.assignment = root / "assignment.json"
        self.assignment.write_text(
            json.dumps(dict(developer_files=["src/main.py"], test_files=["test.py"], checks=[]))
        )

    def invoke(self, action, expected=0):
        cmd = [
            sys.executable,
            "-B",
            Path(__file__).with_name("install_development_agents.py"),
            action,
            "--project",
            self.project,
            "--assignment",
            self.assignment,
        ]
        result = subprocess.run(cmd, text=True, capture_output=True, timeout=8)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stdout

    def test_preview_install_remove(self):
        preview = self.invoke("preview")
        self.assertFalse(self.target.parent.exists())
        self.invoke("install")
        self.assertEqual(json.loads(preview), json.loads(self.target.read_text()))
        self.assertIn("Already installed", self.invoke("install"))
        self.invoke("remove")
        self.assertFalse(self.target.exists())

    def test_drift_and_existing_definitions(self):
        self.target.parent.mkdir()
        self.target.write_text('{"agents":{"custom":{}}}')
        for action in ("install", "remove"):
            self.invoke(action, 2)
            self.assertEqual(self.target.read_text(), '{"agents":{"custom":{}}}')
        self.target.unlink()
        (self.target.parent / "agents").mkdir()
        self.invoke("install", 2)
        self.assertFalse(self.target.exists())

    def test_linked_assignment_and_settings(self):
        source = self.project / "src"
        source.symlink_to(self.project.parent, target_is_directory=True)
        self.invoke("install", 2)
        source.unlink()
        self.target.parent.symlink_to(self.project.parent, target_is_directory=True)
        self.invoke("install", 2)
        self.assertFalse(self.target.exists())
