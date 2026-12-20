import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("migrate_profile.py")


class ProfileMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.target = self.home / ".config/opencode/opencode.json"
        self.state = self.target.parent / ".opencode-stack-migration.json"
        self.profile = self.home / "generated.json"
        self.profile.write_text(
            json.dumps(
                {
                    "model": "local-gateway/auto",
                    "providers": {
                        "local-gateway": {
                            "settings": {
                                "baseURL": "http://127.0.0.1:4412/v1",
                                "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
                            }
                        }
                    },
                }
            )
        )

    def run_tool(self, action, expected=0):
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                action,
                "--home",
                str(self.home),
                "--profile",
                str(self.profile),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        return result

    def test_fresh_preview_apply_rollback(self):
        preview = self.run_tool("preview").stdout
        self.assertIn("Add model", preview)
        self.assertFalse(self.target.parent.exists())
        self.run_tool("apply")
        self.assertEqual(json.loads(self.target.read_text())["model"], "local-gateway/auto")
        self.run_tool("apply")
        self.run_tool("rollback")
        self.assertFalse(self.target.exists())
        self.run_tool("apply")

    def test_refuses_incompatible_permissions_and_malformed_providers(self):
        from provider_profiles import generate

        _, client = generate(
            [
                dict(
                    id="local",
                    operator="local",
                    account="test",
                    connected=True,
                    endpoint="http://127.0.0.1:1234/v1",
                )
            ],
            [dict(alias="chat", profile="local", model="openai/chat")],
            connectors=[dict(name="docs", url="https://example.org/mcp", tools=["read"])],
        )
        self.profile.write_text(json.dumps(client))
        self.target.parent.mkdir(parents=True)
        for existing in (
            {"permissions": [{"action": "*", "resource": "*", "effect": "allow"}]},
            {"providers": None},
            {"providers": {"local-gateway": {"settings": None}}},
        ):
            original = json.dumps(existing)
            self.target.write_text(original)
            self.run_tool("apply", 1)
            self.assertFalse(self.state.exists())
            self.assertEqual(self.target.read_text(), original)
        self.target.write_text("{}")
        self.run_tool("apply")
        self.assertEqual(json.loads(self.target.read_text())["permissions"], client["permissions"])

    def test_wrong_endpoint_and_new_profile_are_rejected(self):
        self.target.parent.mkdir(parents=True)
        original = b'{"providers":{"local-gateway":{"settings":{"baseURL":"https://example.org"}}}}'
        self.target.write_bytes(original)
        self.run_tool("apply", 1)
        self.assertEqual(self.target.read_bytes(), original)
        self.assertFalse(self.state.exists())
        self.target.unlink()
        self.run_tool("apply")
        self.profile.write_text("{}")
        self.run_tool("apply", 1)
        self.run_tool("rollback")

    def test_existing_drift_and_interrupted_recovery(self):
        self.target.parent.mkdir(parents=True, exist_ok=True)
        original = b'{"model":"mine", "custom":{"memory":"keep"}}\n'
        self.target.write_bytes(original)
        self.run_tool("apply")
        self.assertEqual(json.loads(self.target.read_text())["model"], "mine")
        self.assertEqual(json.loads(self.target.read_text())["custom"]["memory"], "keep")
        self.target.write_text("{}")
        self.run_tool("rollback", 1)
        self.assertTrue(self.state.exists())
        self.target.write_bytes(original)  # interruption before profile replacement
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)
        self.assertFalse(self.state.exists())

    def test_existing_rollback_restores_exact_bytes(self):
        self.target.parent.mkdir(parents=True, exist_ok=True)
        original = b'{ "model": "mine" }\n'
        self.target.write_bytes(original)
        self.run_tool("apply")
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
