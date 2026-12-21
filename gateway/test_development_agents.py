import unittest

from development_agents import build_agents


class DevelopmentAgentsTest(unittest.TestCase):
    def test_scopes(self):
        agents = build_agents(
            ["src/app.py", "fixtures/candidate.json"], ["tests/test_app.py"], ["git diff --check"]
        )
        for agent in agents.values():
            self.assertEqual(agent["model"], "local-gateway/auto")
            self.assertGreater(agent["steps"], 0)
            self.assertIn("system", agent)
            self.assertNotIn("prompt", agent)
            self.assertNotIn("permission", agent)
            self.assertEqual(agent["permissions"][0], {"action": "*", "resource": "*", "effect": "deny"})
        self.assertIn(
            {"action": "edit", "resource": "src/app.py", "effect": "allow"},
            agents["stack-developer"]["permissions"],
        )
        self.assertIn(
            {"action": "shell", "resource": "git diff --check", "effect": "allow"},
            agents["stack-tester"]["permissions"],
        )
        self.assertIn(
            {"action": "read", "resource": "src/app.py", "effect": "allow"},
            agents["stack-orchestrator"]["permissions"],
        )
        self.assertEqual(
            {
                p["resource"]
                for p in agents["stack-orchestrator"]["permissions"]
                if p["action"] == "subagent"
            },
            {"stack-developer", "stack-reviewer", "stack-tester"},
        )
        self.assertFalse(
            any(
                p["action"] in ("bash", "task", "shell", "edit", "subagent")
                for p in agents["stack-reviewer"]["permissions"]
            )
        )

    def test_rejects_unsafe_inputs(self):
        for path in [
            "../a.py",
            "/tmp/a.py",
            "src/*.py",
            ".env",
            "opencode.json",
            "opencode.jsonc",
            "AGENTS.md",
            "src//a.py",
        ]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                build_agents([path], [], [])
        for dev, tests in [(["a.py"], ["A.py"]), (["a.py", "A.py"], [])]:
            with self.assertRaises(ValueError):
                build_agents(dev, tests, [])
        for check in ["git diff --check; touch bad", "python3 -B -m unittest discover -s tests"]:
            with self.assertRaises(ValueError):
                build_agents([], [], [check])

    def test_project_checks_are_opt_in_and_role_specific(self):
        diff = "git diff --no-ext-diff --no-textconv HEAD -- app.py"
        test = "python3 -I -B tests/check.py"
        roles = build_agents(["app.py"], ["tests/check.py"], [diff, test])
        clean_env = "/usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C"
        clean_test = f"{clean_env} /usr/bin/{test}"
        clean_diff = f"{clean_env} GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null /usr/bin/{diff}"
        for name, expected in (("stack-tester", [clean_test]), ("stack-reviewer", [clean_diff]),
                               ("stack-orchestrator", []), ("stack-developer", [])):
            grants = roles[name]["permissions"]
            self.assertEqual([p["resource"] for p in grants if p["action"] == "shell"], expected)
            for command in expected:
                self.assertIn("verbatim: " + command, roles[name]["system"])
        self.assertFalse(any(p["action"] == "edit" for p in roles["stack-tester"]["permissions"]))
        for command in [test + " && true", "python3 -I -B app.py", diff + " private.py",
                        "git diff", "python3 -I -B tests/other.py", clean_test, clean_diff]:
            with self.subTest(command=command), self.assertRaises(ValueError):
                build_agents(["app.py"], ["tests/check.py"], [command])
