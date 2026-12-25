"""Pin the developer role independently of the other roles and install modes."""

import json
from pathlib import Path
import tempfile
import unittest

from install_development_agents import install

DIFF = "git diff --no-ext-diff --no-textconv HEAD -- src/main.py"
TEST = "python3 -I -B tests/check.py"


class DeveloperRoleTests(unittest.TestCase):
    def test_developer_grants_stay_scoped_across_install_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            (project / "src").mkdir(parents=True)
            (project / "tests").mkdir()
            (project / "src/main.py").write_text("value = 1\n")
            (project / "tests/check.py").write_text("print('ok')\n")
            (project / "tests/test_app.py").write_text("")
            assignment = {
                "developer_files": ["src/main.py"],
                "test_files": ["tests/check.py", "tests/test_app.py"],
                "checks": [DIFF, TEST, "git diff --check"],
            }
            expected = [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "src/main.py", "effect": "allow"},
                {"action": "read", "resource": "tests/check.py", "effect": "allow"},
                {"action": "read", "resource": "tests/test_app.py", "effect": "allow"},
                {"action": "edit", "resource": "src/main.py", "effect": "allow"},
            ]
            for label, flags in (
                ("default", {}),
                ("adaptive", {"adaptive": True}),
                ("direct", {"direct": True}),
            ):
                with self.subTest(mode=label):
                    roles = json.loads(
                        install(project, assignment, "preview", **flags)
                    )["agents"]
                    developer = roles["stack-developer"]
                    self.assertEqual(developer["permissions"], expected)
                    self.assertEqual(developer["mode"], "subagent")
                    self.assertEqual(developer["model"], "local-gateway/auto")
                    # The leading wildcard deny masks inherited MCP, shell,
                    # delegation and external-path grants without any explicit
                    # allow for those actions on the developer role.
                    self.assertLessEqual(
                        {rule["action"] for rule in developer["permissions"]},
                        {"*", "read", "edit"},
                    )
                    self.assertFalse(any(
                        rule["resource"] in ("src/sibling.py", "outside.txt")
                        for rule in developer["permissions"]
                    ))


if __name__ == "__main__":
    unittest.main()
