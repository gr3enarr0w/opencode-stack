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
    def test_opt_in_profile_skips_legacy_config_and_never_reuses_stale_routes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("provider_profiles.py", "mcp_profile.py", "run-service.sh"):
                shutil.copy(Path(__file__).with_name(name), root)
            binary = root / "runtime/litellm-venv/bin"
            binary.mkdir(parents=True)
            (binary / "python").symlink_to(sys.executable)
            cli = binary / "litellm"
            cli.write_text('#!/bin/sh\ncat "$2"\n')
            cli.chmod(0o700)
            profile = root / "input.json"
            data = {"profiles": [{"id": "local", "account": "test", "operator": "local",
                                  "connected": True, "endpoint": "http://127.0.0.1:11434/v1"}],
                    "routes": [{"alias": "work", "profile": "local", "model": "openai/deepseek-test"}]}
            env = dict(PATH=os.defpath, OPENCODE_STACK_PROFILE=str(profile),
                       LITELLM_MASTER_KEY="test", DATABASE_URL="test")

            def launch():
                profile.write_text(json.dumps(data))
                return subprocess.run(["/bin/sh", str(root / "run-service.sh"), "litellm"],
                                      env=env, capture_output=True, text=True, timeout=15)

            result = launch()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Fixed profile", result.stderr)
            gateway = json.loads(result.stdout)
            self.assertEqual(gateway["model_list"][0]["litellm_params"]["model"], "openai/deepseek-test")
            client = json.loads((root / "runtime/profile-opencode.json").read_text())
            self.assertIn(client["model"].split("/", 1)[1], {m["model_name"] for m in gateway["model_list"]})
            data["profiles"][0]["connected"] = False
            refused = launch()
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(refused.stdout, "")
