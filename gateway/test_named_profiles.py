import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from provider_profiles import generate

SCRIPT = Path(__file__).with_name("named_profiles.py")


class NamedProfilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        _, config = generate(
            [
                {
                    "id": "local",
                    "connected": True,
                    "operator": "local",
                    "account": "local",
                    "endpoint": "http://127.0.0.1:9000",
                }
            ],
            [{"alias": "local", "profile": "local", "model": "openai/local"}],
            environ={},
        )
        self.config = self.home / "client.json"
        self.config.write_text(json.dumps(config))

    def call(self, *args, env=None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env
        )

    def create(self, name="work", port=4001):
        return self.call(
            "create",
            "--home",
            str(self.home),
            "--profile",
            name,
            "--port",
            str(port),
            "--config",
            str(self.config),
        )

    def test_generated_profile_and_collisions(self):
        result = self.create()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.create().returncode, 0)
        self.assertNotEqual(self.create("other").returncode, 0)
        self.assertEqual(self.create("other", 4002).returncode, 0)
        listed = self.call("list", "--home", str(self.home))
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(set(listed.stdout.splitlines()), {"work", "other"})
        profile = self.home / ".local/share/opencode-stack/profiles/work"
        config = json.loads((profile / "config/opencode/opencode.json").read_text())
        self.assertEqual(
            config["providers"]["local-gateway"]["settings"]["baseURL"], "http://127.0.0.1:4001/v1"
        )

    def test_run_isolates_environment(self):
        self.assertEqual(self.create().returncode, 0)
        env = dict(
            os.environ,
            OPENAI_API_KEY="ambient-secret",
            OPENCODE_GATEWAY_KEY="ambient-key",
            OPENCODE_CONFIG="ambient-config",
            OPENCODE_STACK_PROFILE_WORK_API_KEY="scoped-key",
        )
        result = self.call(
            "run", "--home", str(self.home), "--profile", "work", "--binary", "/usr/bin/env", env=env
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OPENCODE_GATEWAY_KEY=scoped-key", result.stdout)
        self.assertNotIn("ambient-secret", result.stdout)
        self.assertNotIn("ambient-key", result.stdout)
        self.assertNotIn("ambient-config", result.stdout)
        self.assertIn(
            "HOME=" + str(self.home / ".local/share/opencode-stack/profiles/work"), result.stdout
        )
        env.pop("OPENCODE_STACK_PROFILE_WORK_API_KEY")
        self.assertNotEqual(
            self.call(
                "run", "--home", str(self.home), "--profile", "work", "--binary", "/usr/bin/env", env=env
            ).returncode,
            0,
        )

    def test_rejects_symlink_and_invalid_names(self):
        base = self.home / ".local/share/opencode-stack/profiles"
        base.mkdir(parents=True)
        (base / "work").symlink_to(self.home, target_is_directory=True)
        self.assertNotEqual(self.create().returncode, 0)
        self.assertNotEqual(
            self.call(
                "run", "--home", str(self.home), "--profile", "work", "--binary", "/usr/bin/env"
            ).returncode,
            0,
        )
        for name in ("Work", "a_b", "1name", "a" * 33, "../escape"):
            with self.subTest(name=name):
                self.assertNotEqual(self.create(name).returncode, 0)

    def test_refuses_drift_and_linked_config(self):
        self.assertEqual(self.create().returncode, 0)
        env = dict(os.environ, OPENCODE_STACK_PROFILE_WORK_API_KEY="scoped-key")
        config = self.home / ".local/share/opencode-stack/profiles/work/config/opencode/opencode.json"
        original = config.read_bytes()
        config.write_text("{}")
        for reason in ("changed", "linked"):
            result = self.call(
                "run", "--home", str(self.home), "--profile", "work", "--binary", "/usr/bin/env", env=env
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn(reason, result.stderr)
            self.assertNotIn("scoped-key", result.stdout + result.stderr)
            if reason == "changed":
                self.config.write_bytes(original)
                config.unlink()
                config.symlink_to(self.config)

    def test_requires_absolute_home(self):
        self.assertNotEqual(self.call("list", "--home", ".").returncode, 0)


if __name__ == "__main__":
    unittest.main()
