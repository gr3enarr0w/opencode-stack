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

    def test_project_alias_stays_on_the_gateway_and_must_match_on_removal(self):
        def invoke(action, alias, code):
            cmd = [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
                   action, "--project", self.project, "--assignment", self.assignment, "--gateway-alias", alias]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
            self.assertEqual(result.returncode, code, result.stderr)
            return result.stdout

        for value in ["", "openai/model", "../outside", "foo *", "https://example.org", "a\nb"]:
            invoke("install", value, 2)
            self.assertFalse(self.target.exists())
        preview = json.loads(invoke("preview", "team-1", 0))
        original = json.loads(self.invoke("preview"))
        for agent in original["agents"].values():
            self.assertEqual(agent["model"], "local-gateway/auto")
            agent["model"] = "local-gateway/team-1"
        self.assertEqual(preview, original)
        invoke("install", "team-1", 0)
        self.invoke("remove", 2)
        self.assertTrue(self.target.is_file())
        invoke("remove", "team-1", 0)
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

    def test_approved_runner_must_exist_and_cannot_be_edited(self):
        self.assignment.write_text(json.dumps(dict(
            developer_files=[], test_files=["test.py"], checks=["python3 -I -B test.py"]
        )))
        self.invoke("preview", 2)
        (self.project / "test.py").write_text("print('ok')")
        preview = json.loads(self.invoke("preview"))
        rules = preview["agents"]["stack-tester"]["permissions"]
        self.assertFalse(any(rule["action"] == "edit" for rule in rules))

    def test_interactive_flags_prompt_without_assignment_file(self):
        def run(action, *args, expected=0):
            result = subprocess.run([sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
                                     action, "--project", self.project, *args],
                                    capture_output=True, text=True, timeout=8)
            self.assertEqual(result.returncode, expected, result.stderr)
            return result.stdout
        flags = ["--edit", "app.py", "--test", "test_app.py", "--check", "git diff --check"]
        roles = json.loads(run("preview", *flags))["agents"]
        self.assertFalse(self.target.exists())
        for name in ("stack-developer", "stack-tester"):
            actions = [p for p in roles[name]["permissions"] if p["action"] in ("edit", "shell")]
            self.assertTrue(actions)
            self.assertTrue(all(p["effect"] == "ask" for p in actions))
        run("install", "--edit", "*.py", expected=2)
        run("install", "--edit", "../outside.py", expected=2)
        run("install", "--assignment", self.assignment, *flags, expected=2)
        run("install", *flags)
        self.assertEqual(json.loads(self.target.read_text())["agents"], roles)
        run("remove", *flags)
        self.assertFalse(self.target.exists())

    def test_remove_after_approved_script_disappears_preserves_config_drift(self):
        script = self.project / "test.py"
        script.write_text("print('ok')")
        self.assignment.write_text(json.dumps(dict(
            developer_files=[], test_files=["test.py"], checks=["python3 -I -B test.py"]
        )))
        self.invoke("install")
        original = self.target.read_bytes()
        script.unlink()
        self.target.write_text("{}")
        self.invoke("remove", 2)
        self.assertEqual(self.target.read_text(), "{}")
        self.target.write_bytes(original)
        self.invoke("remove")
        self.assertFalse(self.target.exists())
