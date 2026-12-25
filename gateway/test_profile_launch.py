"""Run the real launcher against a disposable gateway and a recording CLI."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class ProfileLaunchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.root = home / "gateway checkout"
        self.root.mkdir()
        for name in ("provider_profiles.py", "subscription_routes.py", "mcp_profile.py", "run-service.sh"):
            shutil.copy(Path(__file__).with_name(name), self.root)
        self.runtime = self.root / "runtime"
        binary = self.runtime / "litellm-venv/bin"
        binary.mkdir(parents=True)
        (binary / "python").symlink_to(sys.executable)
        cli = binary / "litellm"
        cli.write_text(
            '#!/bin/sh\nset -eu\n'
            '[ "$1" = --config ]\n'
            '[ "$3 $4 $5 $6" = "--host 127.0.0.1 --port 4412" ]\n'
            '[ "$LITELLM_SALT_KEY" = "${EXPECTED_SALT:-$LITELLM_MASTER_KEY}" ]\n'
            'if [ "${OPENCODE_STACK_PROFILE+x}" = x ]; then\n'
            '    [ "$STACK_RECOVERY_DIR/profile-litellm.json" = "$2" ]\n'
            '    [ "$OPENCODE_STACK_PROFILE" = "${EXPECTED_PROFILE:-$OPENCODE_STACK_PROFILE}" ]\n'
            'fi\n'
            'cat "$2"\n')
        cli.chmod(0o700)
        self.legacy = self.root / "litellm.json"
        self.legacy.write_text('{"fixture": "legacy"}\n')
        self.checked = self.root / "policy-checked"
        (self.root / "policy.py").write_text(
            'import os, sys\nfrom pathlib import Path\n'
            'assert Path(sys.argv[1]) == Path(__file__).with_name("litellm.json")\n'
            'Path(__file__).with_name("policy-checked").touch()\n'
            'if "REFUSE_POLICY" in os.environ:\n    sys.exit("Policy refused")\n')
        self.profile = self.root / "private profile.json"
        self.data = {"profiles": [{"id": "local", "account": "test", "operator": "local",
                                   "connected": True, "endpoint": "http://127.0.0.1:11434/v1",
                                   "api_key_env": "TEST_PROVIDER_KEY"}],
                     "routes": [{"alias": "work", "profile": "local", "model": "openai/deepseek-test"}]}
        self.profile.write_text(json.dumps(self.data))
        self.env = dict(PATH=os.defpath, HOME=str(home), LITELLM_MASTER_KEY="fixture-master",
                        DATABASE_URL="fixture-database", TEST_PROVIDER_KEY="fixture-provider")

    def launch(self, service="litellm", **settings):
        return subprocess.run(["/bin/sh", str(self.root / "run-service.sh"), service],
                              cwd=self.root, env={**self.env, **settings},
                              capture_output=True, text=True, timeout=15)

    def assert_refused(self, result, message):
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn(message, result.stderr)

    def test_default_refuses_before_credentials_or_legacy_policy(self):
        result = self.launch()
        self.assert_refused(result, "Set OPENCODE_STACK_PROFILE")
        self.assertIn("docs/how-to/provider-profiles.md", result.stderr)
        self.assertIn("OPENCODE_STACK_LEGACY=1", result.stderr)
        del self.env["LITELLM_MASTER_KEY"], self.env["DATABASE_URL"]
        self.assert_refused(self.launch(), "Set OPENCODE_STACK_PROFILE")
        self.assertFalse(self.checked.exists())

    def test_broker_requires_legacy_selection_and_explicit_budget(self):
        for settings, message in (
            ({}, "OPENCODE_STACK_LEGACY=1"),
            ({"OPENCODE_STACK_LEGACY": ""}, "OPENCODE_STACK_LEGACY=1"),
            ({"OPENCODE_STACK_LEGACY": "0"}, "OPENCODE_STACK_LEGACY=1"),
            ({"OPENCODE_STACK_LEGACY": "fixture-do-not-echo"}, "OPENCODE_STACK_LEGACY=1"),
            ({"OPENCODE_STACK_PROFILE": ""}, "OPENCODE_STACK_PROFILE"),
            ({"OPENCODE_STACK_PROFILE": str(self.profile)}, "OPENCODE_STACK_PROFILE"),
            ({"OPENCODE_STACK_PROFILE": str(self.profile), "OPENCODE_STACK_LEGACY": "1"},
             "OPENCODE_STACK_PROFILE"),
            ({"OPENCODE_STACK_LEGACY": "1"}, "OPENCODE_BROKER_MONTHLY_BUDGET_USD"),
            ({"OPENCODE_STACK_LEGACY": "1", "OPENCODE_BROKER_MONTHLY_BUDGET_USD": ""},
             "OPENCODE_BROKER_MONTHLY_BUDGET_USD"),
        ):
            with self.subTest(settings=settings):
                result = self.launch("broker", **settings)
                self.assert_refused(result, message)
                self.assertNotIn("fixture-do-not-echo", result.stderr)
                self.assertFalse(self.checked.exists())

    def test_rejects_invalid_and_mixed_selectors(self):
        for settings, message in (
            ({"OPENCODE_STACK_LEGACY": ""}, "OPENCODE_STACK_LEGACY must be 1"),
            ({"OPENCODE_STACK_LEGACY": "0"}, "OPENCODE_STACK_LEGACY must be 1"),
            ({"OPENCODE_STACK_LEGACY": "fixture-do-not-echo"}, "OPENCODE_STACK_LEGACY must be 1"),
            ({"OPENCODE_STACK_PROFILE": ""}, "Set OPENCODE_STACK_PROFILE"),
            ({"OPENCODE_STACK_PROFILE": str(self.profile), "OPENCODE_STACK_LEGACY": "1"}, "Set only one"),
            ({"OPENCODE_STACK_PROFILE": "", "OPENCODE_STACK_LEGACY": ""}, "Set only one"),
            ({"OPENCODE_STACK_PROFILE": str(self.profile), "OPENCODE_STACK_LEGACY": ""}, "Set only one"),
        ):
            with self.subTest(settings=settings):
                result = self.launch(**settings)
                self.assert_refused(result, message)
                self.assertNotIn("fixture-do-not-echo", result.stderr)
                self.assertFalse(self.checked.exists())
                self.assertFalse((self.runtime / "profile-litellm.json").exists())

    def test_explicit_legacy_checks_policy_and_uses_tracked_config(self):
        result = self.launch(OPENCODE_STACK_LEGACY="1", LITELLM_SALT_KEY="fixture-salt",
                             EXPECTED_SALT="fixture-salt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.checked.exists())
        self.assertEqual(result.stdout, self.legacy.read_text())
        self.assertFalse((self.runtime / "profile-litellm.json").exists())
        self.assert_refused(self.launch(OPENCODE_STACK_LEGACY="1", REFUSE_POLICY="1"), "Policy refused")

    def test_profile_accepts_dash_prefixed_relative_path(self):
        filename = "-private profile.json"
        self.profile.rename(self.root / filename)

        result = self.launch(OPENCODE_STACK_PROFILE=filename, EXPECTED_PROFILE=f"./{filename}")

        self.assertEqual(result.returncode, 0, result.stderr)
        gateway = json.loads(result.stdout)
        self.assertEqual(gateway["model_list"][0]["litellm_params"]["model"], "openai/deepseek-test")

    def test_profile_skips_legacy_and_never_reuses_stale_routes(self):
        settings = dict(OPENCODE_STACK_PROFILE=str(self.profile), ENMAAS_KEYCHAIN_SERVICE="must-not-be-read")
        result = self.launch(**settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Fixed profile", result.stderr)
        gateway = json.loads(result.stdout)
        params = gateway["model_list"][0]["litellm_params"]
        self.assertEqual(params["model"], "openai/deepseek-test")
        self.assertEqual(params["api_key"], "os.environ/TEST_PROVIDER_KEY")
        self.assertEqual(gateway["litellm_settings"]["callbacks"], ["account_recovery.guard"])
        client_file = self.runtime / "profile-opencode.json"
        client = json.loads(client_file.read_text())
        self.assertIn(client["model"].split("/", 1)[1], {m["model_name"] for m in gateway["model_list"]})
        for name in ("LITELLM_MASTER_KEY", "DATABASE_URL", "TEST_PROVIDER_KEY"):
            self.assertNotIn(self.env[name], result.stdout + result.stderr + client_file.read_text())
        self.assert_refused(self.launch(), "Set OPENCODE_STACK_PROFILE")

        for changes, message in (({"paid": True}, "explicitly unpaid profile"),
                                 ({"connected": False}, "unconnected profile")):
            with self.subTest(changes=changes):
                data = {**self.data, "profiles": [{**self.data["profiles"][0], **changes}]}
                self.profile.write_text(json.dumps(data))
                self.assert_refused(self.launch(**settings), message)
        self.assertFalse(self.checked.exists())
