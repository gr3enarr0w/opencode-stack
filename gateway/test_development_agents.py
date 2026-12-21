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
