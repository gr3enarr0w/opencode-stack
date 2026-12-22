"""Pin generated role boundaries independently of the installer and native CLI."""

import unittest

from development_agents import build_agents


class RoleBoundaries(unittest.TestCase):
    def test_roles_deny_inherited_permissions_except_for_exact_grants(self):
        review = "git diff --no-ext-diff --no-textconv HEAD -- src/main.py"
        checks = [review, "git diff --check", "git diff --cached --check"]
        roles = build_agents(["src/main.py"], ["tests/case.json"], checks)
        reads = [("read", "src/main.py", "allow"), ("read", "tests/case.json", "allow")]
        scopes = {
            "stack-orchestrator": ("primary", [
                ("subagent", "stack-developer", "allow"),
                ("subagent", "stack-reviewer", "allow"),
                ("subagent", "stack-tester", "allow"),
            ]),
            "stack-developer": ("subagent", [("edit", "src/main.py", "allow")]),
            "stack-reviewer": ("subagent", [
                ("shell", "/usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C "
                 "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "
                 "/usr/bin/git diff --no-ext-diff --no-textconv HEAD -- src/main.py", "allow"),
            ]),
            "stack-tester": ("subagent", [
                ("edit", "tests/case.json", "allow"),
                ("shell", "/usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C "
                 "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "
                 "/usr/bin/git diff --check", "allow"),
                ("shell", "/usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C "
                 "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "
                 "/usr/bin/git diff --cached --check", "allow"),
            ]),
        }
        self.assertEqual(set(roles), set(scopes))
        for name, (mode, grants) in scopes.items():
            with self.subTest(role=name):
                self.assertEqual(roles[name]["mode"], mode)
                rules = [(p["action"], p["resource"], p["effect"]) for p in roles[name]["permissions"]]
                # The leading deny masks inherited allows without masking the exact grants.
                self.assertEqual(rules[:1], [("*", "*", "deny")])
                self.assertCountEqual(rules[1:], reads + grants)


if __name__ == "__main__":
    unittest.main()
