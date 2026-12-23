from pathlib import Path
import subprocess
import tempfile
import unittest

from development_agents import build_agents


DIFF_CHECKS = ("git diff --check", "git diff --cached --check")
CLEAN_GIT = (
    "/usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C "
    "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null /usr/bin/"
)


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
        self.assertEqual(
            [p for p in agents["stack-tester"]["permissions"] if p["action"] == "shell"],
            [{"action": "shell", "resource": CLEAN_GIT + DIFF_CHECKS[0], "effect": "allow"}],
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

    def test_role_instructions_define_scoped_delivery_and_result_handling(self):
        roles = build_agents(["app.py"], ["tests/test_app.py"], [])
        for name, agent in roles.items():
            self.assertTrue(agent["system"].startswith(f"Role: {name}."))
        orchestrator = roles["stack-orchestrator"]["system"]
        for phrase in (
            "compact brief",
            "parent/assignment IDs",
            "direct delivery for routine work",
            "Omit sessionID on fresh assignments",
            "original worker sessionID for a scoped follow-up",
            "preserve settled decisions",
            "reconsider only the open question",
            "read-only review",
            "verified acceptance",
            "stale or duplicate results",
            "blocked from failed",
            "automatic repeats",
        ):
            self.assertIn(phrase, orchestrator)
        self.assertIn("delivery owner", roles["stack-developer"]["system"])
        self.assertIn("read-only review", roles["stack-reviewer"]["system"])
        self.assertIn("delivery owner", roles["stack-reviewer"]["system"])
        self.assertIn("acceptance evidence", roles["stack-tester"]["system"])
        for agent in roles.values():
            instructions = agent["system"].lower()
            for forbidden in ("tier", "raw history", "keyword threshold"):
                self.assertNotIn(forbidden, instructions)

    def test_diff_checks_ignore_inherited_git_config_and_check_the_right_diff(self):
        roles = build_agents([], [], list(DIFF_CHECKS))
        tester = roles["stack-tester"]
        commands = [p["resource"] for p in tester["permissions"] if p["action"] == "shell"]
        self.assertEqual(commands, [CLEAN_GIT + check for check in DIFF_CHECKS])
        self.assertIn("verbatim: " + ", ".join(commands), tester["system"])
        for command in commands:
            with self.subTest(command=command), self.assertRaises(ValueError):
                build_agents([], [], [command])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            config = root / ".gitconfig"
            config.write_text("[core]\n\twhitespace = -blank-at-eol\n")
            env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": str(root),
                   "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}

            def run(command, process_env=env, *, check=False):
                return subprocess.run(command.split(), cwd=repo, env=process_env, text=True,
                                      capture_output=True, timeout=8, check=check)

            run("/usr/bin/git init -q", check=True)
            path = repo / "tracked.txt"
            path.write_text("staged sentinel \n")
            run("/usr/bin/git add -f -- tracked.txt", check=True)
            path.write_text("worktree sentinel \n")
            injected = dict(env, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_COUNT="1",
                            GIT_CONFIG_KEY_0="core.whitespace", GIT_CONFIG_VALUE_0="-blank-at-eol")
            trace = root / "git-trace"
            for check, command, marker in zip(DIFF_CHECKS, commands, ("worktree", "staged")):
                for process_env in (env, injected):
                    with self.subTest(check=check, config=process_env["GIT_CONFIG_GLOBAL"]):
                        process_env = dict(process_env, GIT_TRACE=str(trace))
                        control = run("/usr/bin/" + check, process_env)
                        self.assertEqual((control.returncode, control.stdout, control.stderr), (0, "", ""))
                        self.assertTrue(trace.is_file())
                        trace.unlink()
                        result = run(command, process_env)
                        self.assertFalse(trace.exists())
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stderr, "")
                        self.assertIn("tracked.txt:1: trailing whitespace.", result.stdout)
                        self.assertIn(f"+{marker} sentinel ", result.stdout)
                        other = "staged" if marker == "worktree" else "worktree"
                        self.assertNotIn(f"+{other} sentinel ", result.stdout)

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
        executing = build_agents([], ["tests/check.py"], [test])
        self.assertNotIn("tests/check.py", executing["stack-orchestrator"]["system"])
        self.assertIn("stack-tester has no writable paths", executing["stack-orchestrator"]["system"])
        empty = build_agents([], [], [])
        self.assertIn("stack-developer has no writable paths", empty["stack-orchestrator"]["system"])
        self.assertIn("stack-tester has no writable paths", empty["stack-orchestrator"]["system"])
        self.assertIn("stack-reviewer has no writable paths", empty["stack-orchestrator"]["system"])
        for command in [test + " && true", "python3 -I -B app.py", diff + " private.py",
                        "git diff", "python3 -I -B tests/other.py", clean_test, clean_diff]:
            with self.subTest(command=command), self.assertRaises(ValueError):
                build_agents(["app.py"], ["tests/check.py"], [command])
