import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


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

    def test_regular_install_defaults_to_primary_orchestrator(self):
        preview = json.loads(self.invoke("preview"))
        self.assertEqual(preview["default_agent"], "stack-orchestrator")
        self.assertEqual(
            {name: role["mode"] for name, role in preview["agents"].items()},
            {
                "stack-orchestrator": "primary",
                "stack-developer": "subagent",
                "stack-reviewer": "subagent",
                "stack-tester": "subagent",
            },
        )
        self.invoke("install")
        self.assertEqual(json.loads(self.target.read_text()), preview)
        self.invoke("remove")
        self.assertFalse(self.target.exists())

    def test_legacy_regular_settings_without_default_agent_remain_byte_exact(self):
        assignment = json.loads(self.assignment.read_text())
        legacy_settings = json.loads(self.invoke("preview"))
        self.assertEqual(legacy_settings.pop("default_agent"), "stack-orchestrator")
        legacy = (json.dumps(legacy_settings, indent=2) + "\n").encode()
        self.target.parent.mkdir(mode=0o700)
        self.target.write_bytes(legacy)

        with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
            from install_development_agents import install

        installed = self.invoke("install")
        self.assertIn("Already installed", installed)
        self.assertEqual(self.target.read_bytes(), legacy)
        self.assertIsNone(install(self.project, assignment, "start"))
        self.assertEqual(self.target.read_bytes(), legacy)
        self.invoke("remove")
        self.assertFalse(self.target.exists())

    def test_legacy_regular_drift_and_explicit_choice_fail_closed(self):
        legacy_settings = json.loads(self.invoke("preview"))
        legacy_settings.pop("default_agent")
        legacy = json.dumps(legacy_settings, indent=2) + "\n"
        cases = []
        explicit = json.loads(legacy)
        explicit["default_agent"] = "custom"
        cases.append(("explicit choice", json.dumps(explicit, indent=2) + "\n"))
        explicit_delivery = json.loads(legacy)
        explicit_delivery["default_agent"] = "stack-delivery"
        cases.append(("explicit direct choice", json.dumps(explicit_delivery, indent=2) + "\n"))
        drifted = json.loads(legacy)
        drifted["agents"]["stack-developer"]["permissions"].append(
            dict(action="edit", resource="src/*", effect="allow")
        )
        cases.append(("agent drift", json.dumps(drifted, indent=2) + "\n"))
        for label, text in cases:
            with self.subTest(case=label):
                self.target.parent.mkdir(parents=True, exist_ok=True)
                self.target.write_text(text)
                for action in ("install", "start", "remove"):
                    self.invoke(action, expected=2)
                    self.assertEqual(self.target.read_text(), text)

    def test_direct_and_adaptive_reject_missing_default_agent(self):
        def invoke(args, expected=0):
            result = subprocess.run(
                [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"), *args],
                capture_output=True, text=True, timeout=8,
            )
            self.assertEqual(result.returncode, expected, result.stderr)
            return result.stdout

        for label, mode, default_agent in (
            ("direct", "--direct", "stack-delivery"),
            ("adaptive", "--adaptive", "stack-auto"),
        ):
            with self.subTest(mode=label):
                self.target.unlink(missing_ok=True)
                args = [mode, "--project", self.project, "--assignment", self.assignment]
                invoke(["install", *args])
                settings = json.loads(self.target.read_text())
                self.assertEqual(settings.pop("default_agent"), default_agent)
                missing = (json.dumps(settings, indent=2) + "\n").encode()
                self.target.write_bytes(missing)
                for action in ("install", "remove"):
                    invoke([action, *args], expected=2)
                    self.assertEqual(self.target.read_bytes(), missing)

    def invoke_direct(self, action, *flags, expected=0):
        cmd = [
            sys.executable,
            "-B",
            Path(__file__).with_name("install_development_agents.py"),
            action,
            "--project",
            self.project,
            "--direct",
            *flags,
        ]
        result = subprocess.run(cmd, text=True, capture_output=True, timeout=8)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stdout

    def test_direct_delivery_primary_inherits_model_and_has_no_delegation(self):
        assignment = ("--assignment", self.assignment)
        preview = json.loads(self.invoke_direct("preview", *assignment))
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(preview["default_agent"], "stack-delivery")
        self.assertEqual(
            set(preview["agents"]),
            {"stack-orchestrator", "stack-developer", "stack-tester", "stack-reviewer", "stack-delivery"},
        )
        delivery = preview["agents"]["stack-delivery"]
        self.assertNotIn("model", delivery)
        permissions = delivery["permissions"]
        self.assertEqual(permissions[0], dict(action="*", resource="*", effect="deny"))
        self.assertFalse(any(rule["action"] == "subagent" for rule in permissions))
        for path in ("src/main.py", "test.py"):
            self.assertIn(dict(action="read", resource=path, effect="allow"), permissions)
        self.assertIn(dict(action="edit", resource="src/main.py", effect="allow"), permissions)
        self.assertFalse(any(rule["action"] == "edit" and rule["resource"] == "test.py" for rule in permissions))
        self.assertFalse(any(rule["action"] == "shell" for rule in permissions))
        installed = self.invoke_direct("install", *assignment)
        self.assertIn("Installed ", installed)
        for text in ("stack-delivery", "inherited", "src/main.py", "test.py",
                     "preapproved", "read-only", "not permitted", "No delegation"):
            self.assertIn(text, installed)
        self.assertEqual(json.loads(self.target.read_text()), preview)
        already = self.invoke_direct("install", *assignment)
        self.assertIn("Already installed", already)
        for text in ("stack-delivery", "src/main.py", "read-only", "No delegation"):
            self.assertIn(text, already)
        self.invoke_direct("remove", *assignment)
        self.assertFalse(self.target.exists())

    def test_direct_interactive_edits_install_and_remove(self):
        flags = ("--edit", "app.py", "--test", "test_app.py", "--check", "git diff --check")
        preview = json.loads(self.invoke_direct("preview", *flags))
        self.assertEqual(preview["default_agent"], "stack-delivery")
        delivery = preview["agents"]["stack-delivery"]
        self.assertNotIn("model", delivery)
        permissions = delivery["permissions"]
        self.assertFalse(any(rule["action"] == "subagent" for rule in permissions))
        self.assertIn(dict(action="read", resource="app.py", effect="allow"), permissions)
        self.assertIn(dict(action="edit", resource="app.py", effect="ask"), permissions)
        self.assertIn(dict(action="read", resource="test_app.py", effect="allow"), permissions)
        self.assertFalse(any(rule["action"] == "edit" and rule["resource"] == "test_app.py" for rule in permissions))
        self.assertFalse(any(rule["action"] == "shell" for rule in permissions))
        system = delivery["system"]
        self.assertIn("preapproved", system)
        self.assertIn("Interactive approval mode", system)
        self.assertIn("Allow once", system)
        self.invoke_direct("preview", "--assignment", self.assignment, "--edit", "app.py", expected=2)
        installed = self.invoke_direct("install", *flags)
        self.assertIn("Installed ", installed)
        for text in ("prompt before each edit", "read-only", "not permitted"):
            self.assertIn(text, installed)
        self.assertEqual(json.loads(self.target.read_text()), preview)
        self.invoke_direct("remove", *flags)
        self.assertFalse(self.target.exists())

    def test_adaptive_brief_maps_exact_owners_checks_and_fields(self):
        with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
            from install_development_agents import adaptive_brief

        brief = adaptive_brief(["src/main.py"], ["test.py"], ["git diff --check"])
        self.assertEqual(
            brief,
            {
                "owners": {"src/main.py": "stack-developer", "test.py": "stack-tester"},
                "checks": ["git diff --check"],
                "fields": ["objective", "paths", "decisions", "evidence",
                           "prerequisites", "expected_result"],
            },
        )
        with self.assertRaises(ValueError):
            adaptive_brief(["src/main.py"], ["src/main.py"], [])

    def test_adaptive_preview_install_remove(self):
        def invoke(action, *flags, expected=0):
            result = subprocess.run(
                [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
                 action, "--project", self.project, "--adaptive", *flags],
                capture_output=True, text=True, timeout=8,
            )
            self.assertEqual(result.returncode, expected, result.stderr)
            return result.stdout

        flags = ("--assignment", self.assignment)
        preview = json.loads(invoke("preview", *flags))
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(preview["default_agent"], "stack-auto")
        self.assertEqual(
            set(preview["agents"]),
            {"stack-orchestrator", "stack-developer", "stack-tester", "stack-reviewer", "stack-auto"},
        )
        auto = preview["agents"]["stack-auto"]
        prefix = "Assignment contract: "
        self.assertIn(prefix, auto["system"])
        self.assertEqual(auto["system"].count(prefix), 1)
        contract_text = auto["system"].split(prefix, 1)[1]
        self.assertNotIn("\n", contract_text)
        contract = json.loads(contract_text)
        self.assertEqual(
            contract,
            {
                "owners": {"src/main.py": "stack-developer", "test.py": "stack-tester"},
                "checks": [],
                "fields": ["objective", "paths", "decisions", "evidence",
                           "prerequisites", "expected_result"],
            },
        )
        self.assertEqual(auto["mode"], "primary")
        self.assertNotIn("model", auto)
        self.assertEqual(auto["steps"], 12)
        self.assertTrue(auto["system"].startswith("Role: stack-auto."))
        self.assertIn("Launch independent source and test children concurrently", auto["system"])
        self.assertIn("do not wait for source implementation before assigning test edits", auto["system"])
        self.assertIn("Do not re-dispatch or resume a role for an already-successful edit", auto["system"])
        permissions = auto["permissions"]
        self.assertEqual(permissions[0], dict(action="*", resource="*", effect="deny"))
        for path in ("src/main.py", "test.py"):
            self.assertIn(dict(action="read", resource=path, effect="allow"), permissions)
        self.assertIn(dict(action="edit", resource="src/main.py", effect="allow"), permissions)
        self.assertFalse(any(rule["action"] == "edit" and rule["resource"] == "test.py" for rule in permissions))
        for name in ("stack-developer", "stack-tester", "stack-reviewer"):
            self.assertIn(dict(action="subagent", resource=name, effect="allow"), permissions)
        self.assertFalse(any(rule["action"] == "shell" for rule in permissions))
        installed = invoke("install", *flags)
        self.assertIn("Installed ", installed)
        self.assertIn("stack-auto", installed)
        self.assertIn("src/main.py", installed)
        self.assertEqual(json.loads(self.target.read_text()), preview)
        already = invoke("install", *flags)
        self.assertIn("Already installed", already)
        self.assertIn("stack-auto", already)
        invoke("remove", *flags)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.target.parent.is_dir())

    def test_adaptive_stops_after_developer_and_tester_paths_complete(self):
        result = subprocess.run(
            [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
             "preview", "--project", self.project, "--adaptive", "--assignment", self.assignment],
            capture_output=True, text=True, timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        system = json.loads(result.stdout)["agents"]["stack-auto"]["system"]
        self.assertIn("Do not re-dispatch or resume a role for an already-successful edit", system)
        self.assertIn("Once both the developer and tester paths have completed successfully", system)
        self.assertIn("inspect the readback and evidence, report the result, and stop", system)
        self.assertIn("do not make duplicate subagent calls for verification", system)
        self.assertIn("Changed outcomes and legitimate additional approved checks remain permitted", system)

    def test_adaptive_contract_excludes_pending_and_executable_check_scripts(self):
        def preview(*flags, expected=0):
            result = subprocess.run(
                [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
                 "preview", "--project", self.project, "--adaptive", *flags],
                capture_output=True, text=True, timeout=8,
            )
            self.assertEqual(result.returncode, expected, result.stderr)
            return result.stdout

        self.git("init", "-q")
        self.track("src/main.py", "src/extra.py", "checks/test_app.py")
        (self.project / "checks/test_app.py").write_text("print('ok')\n")
        flags = ("--edit", "src/main.py", "--test", "tests/editable.py",
                 "--test", "checks/test_app.py", "--check", "python3 -I -B checks/test_app.py",
                 "--offer-source-dir", "src")
        system = json.loads(preview(*flags))["agents"]["stack-auto"]["system"]
        self.assertEqual(system.count("Assignment contract: "), 1)
        contract = json.loads(system.split("Assignment contract: ", 1)[1])
        self.assertEqual(
            contract["owners"],
            {"src/main.py": "stack-developer", "tests/editable.py": "stack-tester"},
        )
        self.assertEqual(contract["checks"], ["python3 -I -B checks/test_app.py"])
        self.assertNotIn("src/extra.py", contract["owners"])
        self.assertNotIn("checks/test_app.py", contract["owners"])
        self.assertNotIn("src/extra.py", json.dumps(contract))
        self.assertNotIn("checks/test_app.py", json.dumps(contract["owners"]))
        self.assertIn("src/extra.py", system.split("Assignment contract: ", 1)[0])
        self.assertFalse(any(rule["action"] == "edit" and rule["resource"] == "checks/test_app.py"
                             for rule in json.loads(preview(*flags))["agents"]["stack-tester"]["permissions"]))

    def test_adaptive_interactive_permission_checks(self):
        def invoke(action, *flags, expected=0):
            result = subprocess.run(
                [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
                 action, "--project", self.project, "--adaptive", *flags],
                capture_output=True, text=True, timeout=8,
            )
            if expected:
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(result.stdout, "")
                return result.stderr
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        flags = ("--edit", "app.py", "--test", "test_app.py")
        preview = json.loads(invoke("preview", *flags))
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(preview["default_agent"], "stack-auto")
        self.assertEqual(
            set(preview["agents"]),
            {"stack-orchestrator", "stack-developer", "stack-tester", "stack-reviewer", "stack-auto"},
        )
        auto = preview["agents"]["stack-auto"]
        self.assertEqual(auto["mode"], "primary")
        self.assertNotIn("model", auto)
        self.assertIn("Role: stack-auto.", auto["system"])
        permissions = auto["permissions"]
        self.assertEqual(permissions[0], dict(action="*", resource="*", effect="deny"))
        # Both assigned reads are permitted (developer and test files).
        self.assertIn(dict(action="read", resource="app.py", effect="allow"), permissions)
        self.assertIn(dict(action="read", resource="test_app.py", effect="allow"), permissions)
        # Editing the developer file is prompted; the test file is never editable.
        self.assertIn(dict(action="edit", resource="app.py", effect="ask"), permissions)
        self.assertFalse(any(rule["action"] == "edit" and rule["resource"] == "test_app.py" for rule in permissions))
        edits = [rule for rule in permissions if rule["action"] == "edit"]
        self.assertTrue(edits)
        self.assertTrue(all(rule["effect"] == "ask" for rule in edits))
        self.assertEqual({rule["resource"] for rule in edits}, {"app.py"})
        # No shell is ever offered, and subagent delegation stays allowed.
        self.assertFalse(any(rule["action"] == "shell" for rule in permissions))
        subagents = [rule for rule in permissions if rule["action"] == "subagent"]
        self.assertTrue(all(rule["effect"] == "allow" for rule in subagents))
        for name in ("stack-developer", "stack-tester", "stack-reviewer"):
            self.assertIn(dict(action="subagent", resource=name, effect="allow"), permissions)

        # Combining --adaptive with --direct is rejected for every action.
        for action in ("preview", "install", "remove"):
            error = invoke(action, *flags, "--direct", expected=2)
            self.assertIn("--adaptive cannot be combined with --direct", error)
        self.assertIn(
            "--adaptive cannot be combined with --direct",
            invoke("install", "--assignment", self.assignment, "--direct", expected=2),
        )
        self.assertFalse(self.target.exists())

        installed = invoke("install", *flags)
        self.assertIn("Installed ", installed)
        self.assertIn("stack-auto", installed)
        self.assertEqual(json.loads(self.target.read_text()), preview)
        self.assertIn("Already installed", invoke("install", *flags))
        invoke("remove", *flags)
        self.assertFalse(self.target.exists())

    def test_direct_preserves_foreign_config_and_rejects_drift(self):
        self.target.parent.mkdir()
        foreign = '{"default_agent":"build","agents":{"custom":{}}}'
        self.target.write_text(foreign)
        for action in ("install", "remove"):
            self.invoke_direct(action, "--assignment", self.assignment, expected=2)
            self.assertEqual(self.target.read_text(), foreign)
        self.target.unlink()
        self.invoke_direct("install", "--assignment", self.assignment)
        original = self.target.read_bytes()
        settings = json.loads(original)
        settings["default_agent"] = "custom"
        drifted = (json.dumps(settings, indent=2) + "\n").encode()
        self.target.write_bytes(drifted)
        self.invoke_direct("remove", "--assignment", self.assignment, expected=2)
        self.assertEqual(self.target.read_bytes(), drifted)
        self.target.write_bytes(original)
        self.invoke_direct("remove", "--assignment", self.assignment)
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

    def test_install_and_remove_preserve_permission_drift(self):
        self.invoke("install")
        original = self.target.read_bytes()
        cases = (
            ("stack-orchestrator", "subagent", "general"),
            ("stack-reviewer", "subagent", "stack-developer"),
            ("stack-tester", "role_fixture_status", "*"),
            ("stack-developer", "edit", "src/*"),
        )
        for role, action, resource in cases:
            with self.subTest(role=role, action=action, resource=resource):
                settings = json.loads(original)
                settings["agents"][role]["permissions"].append(
                    dict(action=action, resource=resource, effect="allow")
                )
                drifted = (json.dumps(settings, indent=2) + "\n").encode()
                self.target.write_bytes(drifted)
                for operation in ("install", "remove"):
                    self.invoke(operation, 2)
                    self.assertEqual(self.target.read_bytes(), drifted)
        self.target.write_bytes(original)
        self.invoke("remove")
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

    def git(self, *args, input=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run(["git", *args], cwd=self.project, env=env, input=input, text=True,
                              capture_output=True, check=True, timeout=8).stdout

    def track(self, *paths):
        for name in paths:
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# fixture\n")
        self.git("add", "-f", "--", *paths)

    def offer_cli(self, action, *flags, error=None):
        result = subprocess.run([sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
                                 action, "--project", self.project, *flags],
                                capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 2 if error else 0, result.stderr)
        if error:
            self.assertIn(error, result.stderr)
            self.assertEqual(result.stdout, "")
        return result.stdout

    def test_source_offers_prompt_for_exact_paths_and_only_in_scope(self):
        self.git("init", "-q")
        offered = {"src/main.py", "src/nested/util.ts", "lib/view.jsx"}
        excluded = {"src/test_main.py", "src/config/app.py", "src/.hidden.py", "src/notes.txt",
                    "src/deleted.py", "src/hardlink.py", "src/link.py", "src/untracked.py", "src2/other.py"}
        self.track(*sorted((offered | excluded) - {"src/link.py", "src/untracked.py"}))
        (self.project / "src/deleted.py").unlink()
        (self.project / "hardlink.py").hardlink_to(self.project / "src/hardlink.py")
        (self.project / "src/link.py").symlink_to("main.py")
        self.git("add", "-f", "--", "src/link.py")
        (self.project / "src/untracked.py").write_text("# untracked\n")
        flags = ("--offer-source-dir", "src", "--offer-source-dir", "lib")
        manual = ("--edit", "manual.py", "--test", "test_app.py", "--check", "git diff --check")
        roles = json.loads(self.offer_cli("preview", *flags, *manual))["agents"]
        manual_only = json.loads(self.offer_cli("preview", *manual))["agents"]
        self.assertFalse(self.target.parent.exists())
        deny = dict(action="*", resource="*", effect="deny")
        for name, agent in roles.items():
            with self.subTest(role=name):
                self.assertEqual(agent["permissions"][0], deny)
                rules = {(p["action"], p["resource"], p["effect"]) for p in agent["permissions"][1:]
                         if p["action"] != "subagent"}
                expected = {("read", path, "allow") for path in ("manual.py", "test_app.py")}
                if name in ("stack-developer", "stack-reviewer"):
                    expected |= {("read", path, "ask") for path in offered}
                if name == "stack-developer":
                    expected |= {("edit", path, "ask") for path in offered | {"manual.py"}}
                if name == "stack-tester":
                    expected |= {
                        ("edit", "test_app.py", "ask"),
                        ("shell", "/usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C "
                         "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "
                         "/usr/bin/git diff --check", "ask"),
                    }
                self.assertEqual(rules, expected)
                self.assertEqual(
                    [p for p in agent["permissions"] if p["resource"] not in offered],
                    manual_only[name]["permissions"],
                )
        orchestrator = roles["stack-orchestrator"]
        for path in offered:
            self.assertNotIn(path, orchestrator["description"])
        self.assertIn("Assigned developer files: manual.py.", orchestrator["system"])
        for path in excluded:
            self.assertNotIn(path, orchestrator["system"])

    def test_source_offer_install_and_exact_removal(self):
        self.git("init", "-q")
        self.track("src/main.py", "lib/util.ts")
        flags = ("--offer-source-dir", "src", "--offer-source-dir", "lib")
        preview = self.offer_cli("preview", *flags)
        self.offer_cli("install", *flags)
        snapshot = self.target.with_name("development-source-offers.json")
        self.assertTrue(snapshot.is_file())
        original = self.target.read_bytes()
        self.assertEqual(json.loads(original), json.loads(preview))
        self.assertIn("Already installed", self.offer_cli("install", *flags))
        self.offer_cli("remove", *flags[:2], error="settings differ")
        self.track("src/new.py")
        self.offer_cli("remove", *flags, error="settings differ")
        self.assertEqual(self.target.read_bytes(), original)
        (self.project / "src/new.py").unlink()
        self.offer_cli("remove", *flags)
        self.assertFalse(self.target.exists())
        self.assertFalse(snapshot.exists())

    def test_initial_assignment_and_pending_scope_are_distinct(self):
        self.git("init", "-q")
        self.track("src/main.py", "src/extra.py")
        roles = json.loads(self.offer_cli("preview", "--edit", "src/main.py",
                                         "--offer-source-dir", "src"))["agents"]
        self.assertIn("Assigned developer files: src/main.py.", roles["stack-orchestrator"]["system"])
        orchestrator = roles["stack-orchestrator"]
        self.assertIn("Offered source files (not assigned): src/extra.py.", orchestrator["system"])
        self.assertIn("follow-up in this session explicitly adding that path", orchestrator["system"])
        self.assertIn("An updated assignment is not permission approval", orchestrator["system"])
        self.assertFalse(any(p["resource"] == "src/extra.py" for p in orchestrator["permissions"]))
        developer = roles["stack-developer"]["permissions"]
        self.assertIn(dict(action="read", resource="src/main.py", effect="allow"), developer)
        self.assertIn(dict(action="read", resource="src/extra.py", effect="ask"), developer)
        self.assertIn(dict(action="edit", resource="src/extra.py", effect="ask"), developer)

    def test_checked_start_launches_mini_from_project(self):
        with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
            from install_development_agents import main

        self.git("init", "-q")
        self.track("src/main.py")
        flags = ("--offer-source-dir", "src", "--gateway-alias", "deep")
        self.offer_cli("install", *flags)
        argv = ["installer", "start", "--project", str(self.project), *flags, "--prompt", "initial task"]
        original_cwd = Path.cwd()
        self.addCleanup(os.chdir, original_cwd)

        def exec_mini(binary, args):
            self.assertEqual(Path.cwd(), self.project.resolve())
            self.assertEqual(binary, "opencode")
            self.assertEqual(args, ["opencode", "mini", "--standalone", "--agent", "stack-orchestrator",
                                    "--prompt", "initial task"])
            raise SystemExit(0)

        with patch.object(sys, "argv", argv), patch("install_development_agents.os.execvp", side_effect=exec_mini) as launch:
            with self.assertRaises(SystemExit) as exit_status:
                main()
            self.assertEqual(exit_status.exception.code, 0)
            launch.assert_called_once()

    def test_checked_start_refuses_substituted_offers(self):
        self.git("init", "-q")
        self.track("src/main.py", "src/nested/extra.py")
        flags = ("--edit", "src/main.py", "--offer-source-dir", "src")
        self.offer_cli("install", *flags)
        snapshot = self.target.with_name("development-source-offers.json")
        settings, identities = self.target.read_bytes(), snapshot.read_bytes()
        path = self.project / "src/nested/extra.py"
        outside = self.project.parent / "outside.py"
        outside.write_bytes(path.read_bytes())
        saved = path.with_name("saved.py")
        path.rename(saved)
        cases = (
            (lambda: path.symlink_to(outside), "installed settings differ"),
            (lambda: path.hardlink_to(outside), "installed settings differ"),
            (lambda: path.write_bytes(outside.read_bytes()), "installed source offers changed"),
        )
        for substitute, error in cases:
            with self.subTest(error=error):
                substitute()
                self.offer_cli("start", *flags, error=error)
                self.assertEqual(self.target.read_bytes(), settings)
                self.assertEqual(snapshot.read_bytes(), identities)
                self.assertEqual(outside.read_bytes(), b"# fixture\n")
                path.unlink()

    def test_invalid_source_offers_leave_project_untouched(self):
        self.git("init", "-q")
        self.track("src/main.py", "src/nested/util.py", "tests/only.py", "docs/notes.txt")
        (self.project / "alias").symlink_to("src", target_is_directory=True)
        offer = ("--offer-source-dir", "src")
        cases = [
            (offer + ("--assignment", self.assignment), "choose interactive"),
            (offer + ("--offer-source-dir", "SRC"), "duplicate file assignment"),
            (offer + ("--offer-source-dir", "src/nested"), "overlapping source directories"),
            (offer + ("--edit", "src/Main.py"), "duplicate file assignment"),
            (offer + ("--test", "src/main.py"), "file assignments overlap"),
            (offer + ("--check", "git diff --no-ext-diff --no-textconv HEAD -- src/main.py"),
             "shell checks cannot target offered source files"),
            (("--offer-source-dir", "docs"), "no eligible tracked source files"),
        ]
        cases += [(("--offer-source-dir", path), "invalid workspace path")
                  for path in ("", ".", "../src", "src/*", str(self.project / "src"))]
        cases += [(("--offer-source-dir", path), "expected an eligible, unlinked source directory")
                  for path in ("missing", "tests", "alias", "src/main.py")]
        for flags, error in cases:
            with self.subTest(flags=flags):
                self.offer_cli("install", *flags, error=error)
                self.assertFalse(self.target.parent.exists())

    def test_source_offer_rejects_case_colliding_index_paths(self):
        self.git("init", "-q")
        self.track("src/main.py")
        entry = self.git("ls-files", "--stage", "--", "src/main.py")
        self.git("-c", "core.ignorecase=false", "update-index", "--index-info",
                 input=entry.replace("\tsrc/main.py", "\tsrc/Main.py"))
        self.offer_cli("install", "--offer-source-dir", "src", error="tracked source path collision")
        self.assertFalse(self.target.parent.exists())

    def check_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
             "check", "--project", self.project, *args],
            capture_output=True, text=True, timeout=8,
        )

    def check_report(self, *args, code=0):
        result = self.check_cli(*args)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertTrue(result.stdout.strip(), result.stderr)
        return json.loads(result.stdout)

    def test_check_existing_project_accepts_generated_scope_and_denials(self):
        self.git("init", "-q")
        self.track("src/main.py", "tests/check.py", "tests/case.json")
        (self.project / "tests/check.py").write_text("print('ok')\n")
        self.assignment.write_text(json.dumps(dict(
            developer_files=["src/main.py"],
            test_files=["tests/check.py", "tests/case.json"],
            checks=[
                "git diff --check",
                "git diff --no-ext-diff --no-textconv HEAD -- src/main.py",
                "python3 -I -B tests/check.py",
            ],
        )))
        denied = {
            "mcp_denied", "out_of_scope_paths_denied", "reviewer_edit_denied",
            "orchestrator_edit_denied", "orchestrator_shell_denied",
            "unapproved_child_launch_denied", "shell_workaround_denied",
            "developer_shell_denied",
        }
        checks = {
            "settings_regular", "role_permissions_closed", "scope_denials",
            "path_integrity", "source_offers",
        }
        for mode, flags, default_agent, extra_role in (
            ("regular", [], "stack-orchestrator", None),
            ("direct", ["--direct"], "stack-delivery", "stack-delivery"),
            ("adaptive", ["--adaptive"], "stack-auto", "stack-auto"),
        ):
            with self.subTest(mode=mode):
                self.target.unlink(missing_ok=True)
                command = [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
                           "install", "--project", self.project, "--assignment", self.assignment, *flags]
                result = subprocess.run(command, capture_output=True, text=True, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr)
                settings = self.target.read_bytes()
                files = {path: (self.project / path).read_bytes()
                         for path in ("src/main.py", "tests/check.py", "tests/case.json")}
                report = self.check_report()
                self.assertEqual(report["mode"], "development-role-scope-check")
                self.assertTrue(report["read_only"])
                self.assertTrue(report["installed"])
                self.assertTrue(report["ok"], report["failures"])
                self.assertTrue(all(report["checks"][name] for name in checks))
                self.assertTrue(all(report["denied"][name] for name in denied))
                self.assertEqual(report["failures"], [])
                self.assertEqual(report["scope"]["default_agent"], default_agent)
                self.assertEqual(report["scope"]["developer_edits"], ["src/main.py"])
                self.assertEqual(report["scope"]["tester_edits"], ["tests/case.json"])
                self.assertEqual(report["scope"]["pending_offers"], [])
                self.assertEqual(len(report["scope"]["shell_commands"]), 3)
                expected_roles = {"stack-orchestrator", "stack-developer", "stack-reviewer", "stack-tester"}
                if extra_role:
                    expected_roles.add(extra_role)
                self.assertEqual(set(report["scope"]["roles"]), expected_roles)
                self.assertEqual(report["scope"]["delegates"], {
                    name: ["stack-developer", "stack-reviewer", "stack-tester"]
                    for name in sorted(expected_roles & {"stack-orchestrator", "stack-auto"})
                })
                self.assertEqual(self.target.read_bytes(), settings, "check wrote role settings")
                self.assertEqual(
                    {path: (self.project / path).read_bytes() for path in files}, files,
                    "check wrote project files",
                )
                if flags:
                    self.assertEqual(self.check_cli(*flags).returncode, 2, "check accepted scope flags")
        self.target.unlink(missing_ok=True)
        result = subprocess.run(
            [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
             "install", "--project", self.project, "--assignment", self.assignment],
            capture_output=True, text=True, timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        legacy = json.loads(self.target.read_bytes())
        legacy.pop("default_agent")
        self.target.write_text(json.dumps(legacy, indent=2) + "\n")
        report = self.check_report()
        self.assertTrue(report["ok"], report["failures"])
        self.assertEqual(report["scope"]["default_agent"], None)

    def test_check_existing_project_source_offers(self):
        self.git("init", "-q")
        self.track("src/main.py", "src/nested/extra.py")
        flags = ("--edit", "src/main.py", "--offer-source-dir", "src")
        self.offer_cli("install", *flags)
        report = self.check_report()
        self.assertTrue(report["ok"], report["failures"])
        self.assertTrue(report["checks"]["source_offers"])
        self.assertEqual(report["scope"]["developer_edits"], ["src/main.py", "src/nested/extra.py"])
        self.assertEqual(report["scope"]["tester_edits"], [])
        self.assertEqual(report["scope"]["pending_offers"], ["src/nested/extra.py"])
        self.assertTrue(all(report["denied"].values()))
        self.offer_cli("remove", *flags)
        self.assertFalse(self.target.exists())

    def test_check_detects_post_install_assignment_path_substitution(self):
        self.git("init", "-q")
        self.track("src/main.py")
        (self.project / "src/main.py").write_text("# fixture\n")
        self.assignment.write_text(json.dumps(dict(
            developer_files=["src/main.py"], test_files=[], checks=[],
        )))
        self.invoke("install")
        settings = self.target.read_bytes()
        path = self.project / "src/main.py"
        outside = self.project.parent / "outside.py"
        outside.write_text("# outside\n")
        saved = path.with_name("saved.py")

        def substitute_file(action):
            path.rename(saved)
            try:
                action()
            except Exception:
                saved.rename(path)
                raise
            report = self.check_report(code=1)
            self.assertFalse(report["ok"])
            self.assertFalse(report["checks"]["path_integrity"])
            self.assertIn("substituted_assignment_path", report["failures"])
            self.assertTrue(report["checks"]["scope_denials"], report["failures"])
            self.assertEqual(self.target.read_bytes(), settings)
            path.unlink()
            saved.rename(path)

        for label, action in (
            ("file-symlink", lambda: path.symlink_to(outside)),
            ("file-hardlink", lambda: path.hardlink_to(outside)),
        ):
            with self.subTest(case=label):
                substitute_file(action)

        source = self.project / "src"
        saved_source = self.project / "saved-src"
        outside_dir = self.project.parent / "outside-src"
        outside_dir.mkdir()
        (outside_dir / "main.py").write_text("# fixture\n")
        source.rename(saved_source)
        try:
            source.symlink_to(outside_dir, target_is_directory=True)
        except Exception:
            saved_source.rename(source)
            raise
        report = self.check_report(code=1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["path_integrity"])
        self.assertIn("substituted_assignment_path", report["failures"])
        self.assertTrue(report["checks"]["scope_denials"], report["failures"])
        self.assertEqual(self.target.read_bytes(), settings)
        source.unlink()
        saved_source.rename(source)
        self.assertTrue(self.check_report()["ok"])

    def test_check_detects_post_install_source_offer_substitution(self):
        self.git("init", "-q")
        self.track("src/main.py", "src/nested/extra.py")
        root = self.project / "src/nested/extra.py"
        root.write_text("# fixture\n")
        flags = ("--edit", "src/main.py", "--offer-source-dir", "src")
        snapshot = self.target.with_name("development-source-offers.json")

        def install_fresh():
            self.target.unlink(missing_ok=True)
            snapshot.unlink(missing_ok=True)
            self.offer_cli("install", *flags)

        outside = self.project.parent / "outside.py"
        outside.write_text("# outside\n")
        install_fresh()
        saved = root.with_name("saved.py")
        cases = (
            ("content", lambda: root.write_text("# changed\n"), lambda: root.write_text("# fixture\n")),
            ("symlink", lambda: (root.rename(saved), root.symlink_to(outside)),
             lambda: (root.unlink(), saved.rename(root))),
            ("hardlink", lambda: (root.rename(saved), root.hardlink_to(outside)),
             lambda: (root.unlink(), saved.rename(root))),
        )
        for label, substitute, restore in cases:
            with self.subTest(case=label):
                substitute()
                try:
                    report = self.check_report(code=1)
                    self.assertFalse(report["ok"])
                    self.assertFalse(report["checks"]["source_offers"])
                    self.assertIn("substituted_source_offer", report["failures"])
                    if label != "content":
                        self.assertFalse(report["checks"]["path_integrity"])
                        self.assertIn("substituted_assignment_path", report["failures"])
                finally:
                    restore()
                install_fresh()
                self.assertTrue(self.check_report()["ok"])
        # A missing, malformed, linked or mismatched snapshot fails closed.
        snapshot.unlink()
        report = self.check_report(code=1)
        self.assertIn("missing_source_offer_snapshot", report["failures"])
        self.assertFalse(report["checks"]["source_offers"])
        snapshot.write_text("{")
        report = self.check_report(code=1)
        self.assertIn("invalid_source_offer_snapshot", report["failures"])
        snapshot.unlink()
        other = self.project / "outside-snapshot.json"
        other.write_text('{"src/main.py":[1,2,3]}\n')
        snapshot.symlink_to(other)
        report = self.check_report(code=1)
        self.assertIn("invalid_source_offer_snapshot", report["failures"])
        snapshot.unlink()
        install_fresh()
        identities = json.loads(snapshot.read_text())
        identities["src/other.py"] = [1, 2, 3]
        snapshot.write_text(json.dumps(identities, sort_keys=True) + "\n")
        report = self.check_report(code=1)
        self.assertIn("substituted_source_offer", report["failures"])

    def test_check_rejects_mcp_grants_on_direct_and_adaptive_roles(self):
        assignment = json.loads(self.assignment.read_text())
        with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
            from install_development_agents import check_installed, install

        for label, flags, role in (
            ("direct", {"direct": True}, "stack-delivery"),
            ("adaptive", {"adaptive": True}, "stack-auto"),
        ):
            with self.subTest(mode=label):
                self.target.unlink(missing_ok=True)
                install(self.project, assignment, "install", **flags)
                report = check_installed(self.project)
                self.assertTrue(report["ok"], report["failures"])
                settings = json.loads(self.target.read_text())
                settings["agents"][role]["permissions"].append(
                    dict(action="role_fixture_status", resource="fixture", effect="allow")
                )
                mutated = (json.dumps(settings, indent=2) + "\n").encode()
                self.target.write_bytes(mutated)
                report = check_installed(self.project)
                self.assertFalse(report["ok"])
                self.assertFalse(report["checks"]["role_permissions_closed"])
                self.assertFalse(report["checks"]["scope_denials"])
                self.assertFalse(report["denied"]["mcp_denied"])
                self.assertIn("unexpected_action", report["failures"])
                self.assertEqual(self.target.read_bytes(), mutated)

    def test_check_rejects_scope_denial_violations(self):
        self.git("init", "-q")
        self.track("src/main.py", "tests/check.py", "tests/case.json")
        (self.project / "tests/check.py").write_text("print('ok')\n")
        self.assignment.write_text(json.dumps(dict(
            developer_files=["src/main.py"],
            test_files=["tests/check.py", "tests/case.json"],
            checks=["git diff --check", "python3 -I -B tests/check.py"],
        )))
        self.invoke("install")
        original = self.target.read_bytes()

        def mutate(mutator):
            settings = json.loads(original)
            mutator(settings)
            self.target.write_text(json.dumps(settings, indent=2) + "\n")
            report = self.check_report(code=1)
            self.assertFalse(report["ok"])
            self.assertFalse(report["checks"]["scope_denials"], report)
            self.assertEqual(self.target.read_bytes(), json.dumps(settings, indent=2).encode() + b"\n")

        cases = (
            ("top-level permissions", lambda s: s.update(permissions=[
                dict(action="role_fixture_status", resource="*", effect="allow"),
            ]), "unexpected_settings_field"),
            ("developer MCP grant", lambda s: s["agents"]["stack-developer"]["permissions"].append(
                dict(action="role_fixture_status", resource="fixture", effect="allow"),
            ), "unexpected_action"),
            ("reviewer edit", lambda s: s["agents"]["stack-reviewer"]["permissions"].append(
                dict(action="edit", resource="src/main.py", effect="allow"),
            ), "unexpected_role_action"),
            ("wildcard grant", lambda s: s["agents"]["stack-developer"]["permissions"].append(
                dict(action="read", resource="*", effect="allow"),
            ), "wildcard_grant"),
            ("missing wildcard deny", lambda s: s["agents"]["stack-orchestrator"]["permissions"].pop(0),
             "missing_wildcard_deny"),
            ("unauthorized child", lambda s: s["agents"]["stack-orchestrator"]["permissions"].append(
                dict(action="subagent", resource="general", effect="allow"),
            ), "unexpected_subagent"),
            ("extra role field", lambda s: s["agents"]["stack-developer"].update(tools=["shell"]),
             "unexpected_role_field"),
            ("default agent drift", lambda s: s.update(default_agent="custom"),
             "unexpected_default_agent"),
            ("editable executable test", lambda s: s["agents"]["stack-tester"]["permissions"].append(
                dict(action="edit", resource="tests/check.py", effect="allow"),
            ), "executable_test_editable"),
        )
        for label, mutator, failure in cases:
            with self.subTest(case=label):
                mutate(mutator)
                report = self.check_report(code=1)
                self.assertIn(failure, report["failures"])
        self.target.write_bytes(original)
        self.assertTrue(self.check_report()["ok"])

    def test_check_cli_missing_settings_and_invalid_flags(self):
        result = self.check_cli()
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertFalse(report["installed"])
        self.assertFalse(report["ok"])
        self.assertIn("missing_role_settings", report["failures"])
        self.assertFalse(self.target.parent.exists())
        self.target.parent.mkdir()
        other = self.project.parent / "foreign-settings.json"
        other.write_text("{}")
        self.target.symlink_to(other)
        result = self.check_cli()
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertIn("linked_settings", report["failures"])
        self.assertFalse(report["checks"]["settings_regular"])
        self.assertEqual(other.read_text(), "{}")
        self.target.unlink()
        result = self.check_cli("--assignment", self.assignment)
        self.assertEqual(result.returncode, 2)
        self.assertIn("check accepts only --project", result.stderr)
        outside = self.project.parent / "linked-project"
        outside.symlink_to(self.project, target_is_directory=True)
        result = subprocess.run(
            [sys.executable, "-B", Path(__file__).with_name("install_development_agents.py"),
             "check", "--project", outside],
            capture_output=True, text=True, timeout=8,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected an existing project directory", result.stderr)
