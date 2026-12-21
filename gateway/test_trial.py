import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("trial.py")


class TrialTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.binary = self.home / "opencode"
        self.binary.write_text(
            f"#!{sys.executable}\n"
            "import os\nimport sys\n"
            "for name, value in os.environ.items():\n"
            "    print(f'{name}={value}')\n"
            "print('ARGS:' + ' '.join(sys.argv[1:]))\n"
        )
        self.binary.chmod(0o700)
        self.env = dict(
            os.environ,
            OPENCODE_TRIAL_GATEWAY_URL="http://127.0.0.1:4001/v1",
            OPENCODE_TRIAL_GATEWAY_KEY="trial-key",
            OPENAI_API_KEY="ambient-secret",
        )
        self.path = self.home / ".local/share/opencode-stack/trial"

    def call(self, *args, answer=""):
        discard = "--discard" in args
        binary = [] if discard else ["--binary", str(self.binary)]
        env = self.env
        if discard:
            env = {"OPENCODE_TRIAL_GATEWAY_URL": self.env["OPENCODE_TRIAL_GATEWAY_URL"]}
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--home", str(self.home), *binary, *args],
            env=env,
            capture_output=True,
            text=True,
            input=answer,
            timeout=10,
        )

    def test_discard_previews_then_quarantines_without_launching(self):
        self.assertEqual(self.call().returncode, 0)
        storage = self.path / "data/opencode"
        storage.mkdir()
        (storage / "session").write_bytes(b"trial session")
        quarantine = self.path.with_name("trial.discarded")
        for answer in ("", "no\n"):
            result = self.call("--discard", answer=answer)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Discard preview:", result.stdout)
            self.assertIn(str(quarantine / "trial"), result.stdout)
            self.assertIn("cancelled", result.stdout)
            self.assertTrue(self.path.is_dir())
            self.assertFalse(quarantine.exists())
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Trial quarantined", result.stdout)
        self.assertNotIn("ARGS:", result.stdout)
        self.assertFalse(self.path.exists())
        retained = quarantine / "trial/data/opencode/session"
        self.assertEqual(retained.read_bytes(), b"trial session")
        self.assertEqual(self.call().returncode, 0)
        self.assertFalse((self.path / "data/opencode/session").exists())
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2)
        self.assertIn("quarantine already exists", result.stderr)
        self.assertTrue(self.path.is_dir())
        self.assertEqual(retained.read_bytes(), b"trial session")

    def test_discard_retains_opentui_data(self):
        self.assertEqual(self.call().returncode, 0)
        storage = self.path / "data/opentui"
        storage.mkdir(mode=0o700)
        (storage / "marker").write_text("trial TUI state")

        result = self.call("--discard", answer="discard\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Trial quarantined", result.stdout)
        self.assertFalse(self.path.exists())
        retained = self.path.with_name("trial.discarded") / "trial/data/opentui/marker"
        self.assertEqual(retained.read_text(), "trial TUI state")

    def test_discard_refuses_opentui_impostor_file(self):
        self.assertEqual(self.call().returncode, 0)
        impostor = self.path / "data/opentui"
        impostor.write_text("unrelated user data")

        result = self.call("--discard", answer="discard\n")

        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertEqual(impostor.read_text(), "unrelated user data")
        self.assertFalse(self.path.with_name("trial.discarded").exists())

    def test_discard_missing_and_incompatible_options_do_not_create_paths(self):
        for options in (("--continue",), ("--prompt", "hello"), ("--binary", str(self.binary))):
            self.assertEqual(self.call("--discard", *options, answer="discard\n").returncode, 2)
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2)
        self.assertIn("no trial to discard", result.stderr)
        self.assertFalse((self.home / ".local").exists())

    def test_discard_refuses_unknown_trial_contents_and_links(self):
        self.assertEqual(self.call().returncode, 0)
        manifest = self.path / "trial.json"
        original_manifest = manifest.read_bytes()
        manifest.write_text('{"version": 2}\n')
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2)
        self.assertIn("trial configuration has changed", result.stderr)
        manifest.write_bytes(original_manifest)
        for folder, category in (
            ("", "trial root"), ("config", "config"), ("data", "data"), ("cache", "cache")
        ):
            with self.subTest(category=category):
                parent = self.path / folder
                parent.mkdir(parents=True, exist_ok=True)
                unknown = parent / "private-user-file"
                unknown.write_text("not trial state")
                result = self.call("--discard", answer="discard\n")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, f"trial: unknown trial contents (under {category})\n")
                self.assertEqual(result.stdout, "")
                self.assertEqual(unknown.read_text(), "not trial state")
                unknown.unlink()
        for name in (".npm", ".local/share/opencode", ".cache/opencode"):
            with self.subTest(name=name):
                unknown = self.path / name
                unknown.mkdir(parents=True)
                marker = unknown / "marker"
                marker.write_text("unrelated user data")
                result = self.call("--discard", answer="discard\n")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, "trial: unknown trial contents (under trial root)\n")
                self.assertEqual(result.stdout, "")
                self.assertEqual(marker.read_text(), "unrelated user data")
                marker.unlink()
                while unknown != self.path:
                    unknown.rmdir()
                    unknown = unknown.parent
        original = self.home / "ordinary-session"
        original.write_text("untouched")
        storage = self.path / "data/opencode"
        storage.mkdir()
        linked = storage / "session"
        for link in (linked.symlink_to, linked.hardlink_to):
            link(original)
            result = self.call("--discard", answer="discard\n")
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertNotIn("Discard preview:", result.stdout)
            linked.unlink()
        self.assertEqual(original.read_text(), "untouched")
        self.assertTrue(self.path.is_dir())
        self.assertFalse(self.path.with_name("trial.discarded").exists())

    def test_discard_rechecks_trial_after_preview(self):
        self.assertEqual(self.call().returncode, 0)
        with subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "--home", str(self.home), "--discard"],
            env={"OPENCODE_TRIAL_GATEWAY_URL": self.env["OPENCODE_TRIAL_GATEWAY_URL"]},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            try:
                self.assertIn("Discard preview:", process.stdout.readline())
                storage = self.path / "data/opencode"
                storage.mkdir()
                (storage / "session").write_text("new state after preview")
                _, stderr = process.communicate("discard\n", timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
            self.assertEqual(process.returncode, 2)
            self.assertIn("trial changed after preview", stderr)
        self.assertTrue(self.path.is_dir())
        self.assertFalse(self.path.with_name("trial.discarded").exists())

    def test_initialization_resume_and_isolation(self):
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ARGS:--standalone", result.stdout)
        self.assertIn("OPENCODE_GATEWAY_KEY=trial-key", result.stdout)
        self.assertNotIn("ambient-secret", result.stdout)
        config = json.loads((self.path / "config/opencode/opencode.json").read_text())
        self.assertEqual(config["enabled_providers"], ["local-gateway"])
        result = self.call("--prompt", "hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ARGS:run --standalone hello", result.stdout)
        self.assertNotEqual(self.call("--", "run", "hello").returncode, 0)

    def test_npm_cache_is_private_and_discardable(self):
        # Use labels that remain distinct on case-insensitive filesystems.
        labels = {"npm_config_cache": "lowercase", "NPM_CONFIG_CACHE": "uppercase"}
        for name, label in labels.items():
            ambient = self.home / f"ambient-npm-{label}"
            ambient.mkdir()
            (ambient / "marker").write_text("existing npm state")
            self.env[name] = str(ambient)
        self.binary.write_text(
            f"#!{sys.executable}\n"
            "import os\nfrom pathlib import Path\n"
            f"for name, label in {labels!r}.items():\n"
            "    cache = Path(os.environ.get(name, str(Path.home() / '.npm')))\n"
            "    cache.mkdir(parents=True, exist_ok=True)\n"
            "    (cache / label).write_text('trial npm state')\n"
        )
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.path / ".npm").exists())
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Trial quarantined", result.stdout)
        self.assertFalse(self.path.exists())
        retained = self.path.with_name("trial.discarded") / "trial/cache/npm"
        for name, label in labels.items():
            self.assertEqual((retained / label).read_text(), "trial npm state")
            ambient = Path(self.env[name])
            self.assertEqual(list(ambient.iterdir()), [ambient / "marker"])
            self.assertEqual((ambient / "marker").read_text(), "existing npm state")

    def test_invalid_url_and_key(self):
        for url in ("http://localhost:4001/v1", "http://127.0.0.1:4412/v1", "http://127.0.0.1:65536/v1"):
            self.env["OPENCODE_TRIAL_GATEWAY_URL"] = url
            self.assertEqual(self.call().returncode, 2)
        self.env["OPENCODE_TRIAL_GATEWAY_URL"] = "http://127.0.0.1:4001/v1"
        self.env["OPENCODE_TRIAL_GATEWAY_KEY"] = ""
        self.assertEqual(self.call().returncode, 2)

    def test_unknown_and_drift(self):
        self.path.mkdir(parents=True)
        self.assertEqual(self.call().returncode, 2)
        self.path.rmdir()
        self.assertEqual(self.call().returncode, 0)
        (self.path / "config/opencode/opencode.json").write_text("{}")
        self.assertEqual(self.call().returncode, 2)

    def test_symlink(self):
        self.path.parent.mkdir(parents=True)
        self.path.symlink_to(self.home, target_is_directory=True)
        self.assertEqual(self.call().returncode, 2)

    def test_no_override_or_implicit_adoption(self):
        for args in (("--profile", "work"), ("--prompt", "--attach"), ("--config", "existing.json")):
            self.assertEqual(self.call(*args).returncode, 2)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.call().returncode, 0)
        self.assertIn("ARGS:--standalone --continue", self.call("--continue").stdout)
        self.env["OPENCODE_TRIAL_GATEWAY_URL"] = "http://127.0.0.1:4002/v1"
        self.assertEqual(self.call().returncode, 2)
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2)
        self.assertIn("trial configuration has changed", result.stderr)
        self.assertFalse(self.path.with_name("trial.discarded").exists())
        self.assertNotIn("trial-key", (self.path / "config/opencode/opencode.json").read_text())

    def test_linked_config_cannot_redirect_trial(self):
        self.assertEqual(self.call().returncode, 0)
        config = self.path / "config/opencode/opencode.json"
        original = self.home / "original.json"
        config.rename(original)
        config.symlink_to(original)
        result = self.call()
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("trial-key", result.stdout + result.stderr)

    def test_linked_client_storage_refused_before_launch(self):
        self.assertEqual(self.call().returncode, 0)
        original = self.home / "existing"
        original.mkdir()
        for directory in (
            "data/opencode", "data/opentui", "state/opencode", "cache/opencode", "cache/npm"
        ):
            with self.subTest(directory=directory):
                linked = self.path / directory
                linked.symlink_to(original, target_is_directory=True)
                result = self.call("--continue")
                linked.unlink()
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("ARGS:", result.stdout)
        self.assertEqual(list(original.iterdir()), [])
