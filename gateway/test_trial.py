import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from threading import Thread
import time
from unittest import mock
import unittest

SCRIPT = Path(__file__).with_name("trial.py")
sys.path.insert(0, str(SCRIPT.parent))
import trial as trial_module


class OllamaFixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, response):
        status = response.get("status", 200)
        headers = response.get("headers", {})
        body = response.get("body", b"{}")
        delay = response.get("delay", 0)
        if delay:
            time.sleep(delay)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        headers = {name.lower(): value for name, value in self.headers.items()}
        self.server.requests.append(("GET", self.path, headers, None))
        if self.path != "/api/tags":
            self.respond({"status": 404, "body": b"{}"})
            return
        if self.server.tags_response is not None:
            self.respond(self.server.tags_response)
            return
        body = json.dumps({"models": self.server.tags}).encode()
        self.respond({"headers": {"Content-Type": "application/json"}, "body": body})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        headers = {name.lower(): value for name, value in self.headers.items()}
        self.server.requests.append(("POST", self.path, headers, raw))
        if self.path != "/api/show":
            self.respond({"status": 404, "body": b"{}"})
            return
        try:
            data = json.loads(raw)
            name = data.get("model") if isinstance(data, dict) else None
        except (TypeError, ValueError, json.JSONDecodeError):
            name = None
        self.server.show_requests.append(name)
        spec = self.server.shows.get(name)
        if spec is None:
            self.respond({"status": 404, "body": b"{}"})
            return
        if isinstance(spec, list):
            body = json.dumps({"capabilities": spec}).encode()
            self.respond({"headers": {"Content-Type": "application/json"}, "body": body})
            return
        self.respond(spec)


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

    def command(self, *args):
        maintenance = {"--discard", "--adopt", "--rollback-adoption", "--preflight"}.intersection(args)
        binary = [] if maintenance else ["--binary", str(self.binary)]
        env = self.env if not maintenance else {
            "OPENCODE_TRIAL_GATEWAY_URL": self.env["OPENCODE_TRIAL_GATEWAY_URL"]
        }
        return [sys.executable, "-B", str(SCRIPT), "--home", str(self.home), *binary, *args], env

    def call(self, *args, answer="", env=None):
        command, default_env = self.command(*args)
        return subprocess.run(
            command,
            env=default_env if env is None else env,
            capture_output=True,
            text=True,
            input=answer,
            timeout=10,
        )

    def ordinary_profile(self):
        target = self.home / ".config/opencode/opencode.json"
        target.parent.mkdir(parents=True)
        target.write_bytes(b'{"model":"old/model","custom":"ordinary-secret","providers":{"old":{}}}\n')
        target.chmod(0o640)
        return target

    def start_ollama(self, tags=(), shows=None, tags_response=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), OllamaFixtureHandler)
        server.requests = []
        server.show_requests = []
        server.tags = list(tags)
        server.shows = dict(shows or {})
        server.tags_response = tags_response
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server

    def test_adoption_requires_trial_consent_and_separate_endpoint(self):
        target = self.ordinary_profile()
        before = target.read_bytes()
        backup = target.with_name(".opencode-stack-adoption.json")
        self.assertEqual(self.call("--adopt", answer="adopt\n").returncode, 2)
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.call("--continue").returncode, 0)
        self.assertEqual(target.read_bytes(), before)
        storage = self.path / "data/opencode"
        storage.mkdir()
        session = storage / "session"
        session.write_bytes(b"private trial session and credential")
        self.assertEqual(self.call("--adopt", "--ordinary-gateway-url",
                                   self.env["OPENCODE_TRIAL_GATEWAY_URL"], answer="adopt\n").returncode, 2)
        for answer in ("", "no\n"):
            result = self.call("--adopt", answer=answer)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Adoption preview:", result.stdout)
            self.assertIn("http://127.0.0.1:4412/v1", result.stdout)
            self.assertIn("cancelled", result.stdout)
            self.assertNotIn("ordinary-secret", result.stdout + result.stderr)
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse(backup.exists())
        result = self.call("--adopt", answer="adopt\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        adopted = target.read_bytes()
        config = json.loads(adopted)
        self.assertEqual(config["model"], "local-gateway/auto")
        self.assertEqual(config["providers"]["local-gateway"]["settings"], {
            "baseURL": "http://127.0.0.1:4412/v1", "apiKey": "{env:OPENCODE_GATEWAY_KEY}"
        })
        self.assertEqual(config["providers"]["old"], {})
        self.assertEqual(config["custom"], "ordinary-secret")
        record = json.loads(backup.read_bytes())["migration"]
        self.assertEqual(base64.b64decode(record["before"]), before)
        self.assertEqual(base64.b64decode(record["after"]), adopted)
        for secret in (b"trial-key", b"private trial session", b"127.0.0.1:4001"):
            self.assertNotIn(secret, adopted)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.call("--adopt", answer="adopt\n").returncode, 2)
        self.assertIn("Rollback cancelled", self.call("--rollback-adoption").stdout)
        self.assertEqual(target.read_bytes(), adopted)
        self.assertTrue(backup.is_file())
        self.assertEqual(self.call("--discard", answer="discard\n").returncode, 0)
        self.assertEqual(target.read_bytes(), adopted)
        self.assertEqual((self.path.with_name("trial.discarded") / "trial/data/opencode/session").read_bytes(),
                         b"private trial session and credential")
        result = self.call("--rollback-adoption", answer="rollback\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        self.assertFalse(backup.exists())

    def test_adoption_and_rollback_refuse_post_preview_drift(self):
        target = self.ordinary_profile()
        before = target.read_bytes()
        backup = target.with_name(".opencode-stack-adoption.json")
        self.assertEqual(self.call().returncode, 0)

        def confirm_after_change(action, answer, change):
            command, env = self.command(action)
            with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as process:
                try:
                    self.assertIn("preview:", process.stdout.readline())
                    change()
                    _, stderr = process.communicate(answer + "\n", timeout=10)
                finally:
                    if process.poll() is None:
                        process.kill()
                self.assertEqual(process.returncode, 2)
                self.assertIn("changed after preview", stderr)

        confirm_after_change("--adopt", "adopt", lambda: target.write_bytes(b"{}"))
        self.assertEqual(target.read_bytes(), b"{}")
        self.assertFalse(backup.exists())
        target.write_bytes(before)
        trial_state = self.path / "state/opencode"
        confirm_after_change("--adopt", "adopt", trial_state.mkdir)
        self.assertEqual(target.read_bytes(), before)
        self.assertFalse(backup.exists())
        result = self.call("--adopt", answer="adopt\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        confirm_after_change("--rollback-adoption", "rollback", lambda: target.write_bytes(b"{}"))
        self.assertEqual(target.read_bytes(), b"{}")
        self.assertTrue(backup.exists())
        self.assertIn("changed since adoption", self.call("--rollback-adoption", answer="rollback\n").stderr)

    def test_adoption_refuses_config_conflicts(self):
        target = self.ordinary_profile()
        before = target.read_bytes()
        self.assertEqual(self.call().returncode, 0)
        competing = target.with_suffix(".jsonc")
        competing.symlink_to(self.home / "missing")
        self.assertIn("competing ordinary JSONC", self.call("--adopt", answer="adopt\n").stderr)
        competing.unlink()
        other = self.home / "unrelated.json"
        target.rename(other)
        target.symlink_to(other)
        self.assertEqual(self.call("--adopt", answer="adopt\n").returncode, 2)
        self.assertEqual(other.read_bytes(), before)
        self.assertFalse(target.with_name(".opencode-stack-adoption.json").exists())

    def test_rollback_refuses_inconsistent_adoption_backup(self):
        target = self.ordinary_profile()
        before = target.read_bytes()
        self.assertEqual(self.call().returncode, 0)
        result = self.call("--adopt", answer="adopt\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        adopted = target.read_bytes()
        backup = target.with_name(".opencode-stack-adoption.json")
        original_backup = backup.read_bytes()
        mutations = (
            {"migration": {"profile": "0" * 64}},
            {"unexpected": True},
        )
        for changes in mutations:
            record = json.loads(original_backup)
            for key, value in changes.items():
                if isinstance(value, dict):
                    record[key].update(value)
                else:
                    record[key] = value
            damaged = json.dumps(record).encode()
            backup.write_bytes(damaged)
            with self.subTest(changes=changes):
                result = self.call("--rollback-adoption", answer="rollback\n")
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertIn("invalid adoption backup", result.stderr)
                self.assertEqual(target.read_bytes(), adopted)
                self.assertEqual(backup.read_bytes(), damaged)
        backup.write_bytes(original_backup)
        result = self.call("--rollback-adoption", answer="rollback\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_bytes(), before)
        self.assertFalse(backup.exists())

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

    def test_discard_retains_yarn_state(self):
        self.assertEqual(self.call().returncode, 0)
        for category in ("cache", "data"):
            yarn = self.path / category / "yarn"
            yarn.mkdir()
        (self.path / "cache/yarn/v6/.tmp").mkdir(parents=True)
        (self.path / "data/yarn/global").mkdir()
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        for category in ("cache", "data"):
            self.assertTrue((self.path.with_name("trial.discarded") / "trial" / category / "yarn").is_dir())

    def test_prepare_cleans_verified_interrupted_staging(self):
        self.assertEqual(self.call().returncode, 0)
        config = (self.path / "config/opencode/opencode.json").read_bytes()
        shutil.rmtree(self.path)
        stage = self.path.with_name(".trial-deadbeef")
        (stage / "config/opencode").mkdir(parents=True, mode=0o700)
        (stage / "config/opencode/opencode.json").write_bytes(config[:25])
        (stage / "data").mkdir(mode=0o700)
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(stage.exists())
        self.assertEqual((self.path / "config/opencode/opencode.json").read_bytes(), config)

    def test_prepare_refuses_unrecognized_staging_before_changes(self):
        self.assertEqual(self.call().returncode, 0)
        config = (self.path / "config/opencode/opencode.json").read_bytes()
        shutil.rmtree(self.path)
        stage = self.path.with_name(".trial-deadbeef")
        (stage / "config/opencode").mkdir(parents=True, mode=0o700)
        (stage / "config/opencode/opencode.json").write_bytes(config)
        marker = stage / "unexpected"
        marker.write_text("preserve")
        result = self.call()
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown interrupted trial staging", result.stderr)
        self.assertFalse(self.path.exists())
        self.assertEqual(marker.read_text(), "preserve")

    def test_discard_cleans_interrupted_staging_without_trial(self):
        self.assertEqual(self.call().returncode, 0)
        config = (self.path / "config/opencode/opencode.json").read_bytes()
        shutil.rmtree(self.path)
        stage = self.path.with_name(".trial-deadbeef")
        (stage / "config/opencode").mkdir(parents=True, mode=0o700)
        (stage / "config/opencode/opencode.json").write_bytes(config)
        empty_stage = self.path.with_name(".trial-dcba9876")
        empty_stage.mkdir(mode=0o700)
        quarantine = self.path.with_name("trial.discarded")
        for answer in ("", "no\n"):
            result = self.call("--discard", answer=answer)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Interrupted trial staging preview:", result.stdout)
            self.assertIn("cancelled", result.stdout)
            self.assertTrue(stage.is_dir())
            self.assertTrue(empty_stage.is_dir())
            self.assertFalse(quarantine.exists())
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Interrupted trial staging removed.", result.stdout)
        self.assertFalse(stage.exists())
        self.assertFalse(empty_stage.exists())
        self.assertFalse(quarantine.exists())
        self.assertIn("no trial to discard", self.call("--discard").stderr)

    def test_discard_refuses_unverified_interrupted_staging(self):
        self.assertEqual(self.call().returncode, 0)
        config = (self.path / "config/opencode/opencode.json").read_bytes()
        shutil.rmtree(self.path)
        stage = self.path.with_name(".trial-deadbeef")
        (stage / "config/opencode").mkdir(parents=True, mode=0o700)
        staged_config = stage / "config/opencode/opencode.json"
        staged_config.write_bytes(b"not trial configuration")
        marker = stage / "unexpected"
        marker.write_text("preserve")
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("unknown interrupted trial staging", result.stderr)
        self.assertTrue(stage.is_dir())
        self.assertEqual(marker.read_text(), "preserve")
        marker.unlink()
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown interrupted trial staging", result.stderr)
        self.assertEqual(staged_config.read_text(), "not trial configuration")
        staged_config.write_bytes(config)
        target = self.home / "unrelated"
        target.write_text("keep")
        link = self.path.with_name(".trial-abcd1234")
        link.symlink_to(target, target_is_directory=True)
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown interrupted trial staging", result.stderr)
        self.assertEqual(target.read_text(), "keep")
        self.assertTrue(stage.is_dir())
        link.unlink()
        self.assertEqual(self.call("--discard", answer="discard\n").returncode, 0)
        self.assertFalse(stage.exists())

    def test_discard_quarantines_trial_and_cleans_interrupted_staging(self):
        self.assertEqual(self.call().returncode, 0)
        config = (self.path / "config/opencode/opencode.json").read_bytes()
        stage = self.path.with_name(".trial-deadbeef")
        (stage / "config/opencode").mkdir(parents=True, mode=0o700)
        (stage / "config/opencode/opencode.json").write_bytes(config)
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Trial quarantined", result.stdout)
        self.assertIn("Interrupted trial staging removed.", result.stdout)
        self.assertFalse(stage.exists())
        self.assertFalse(self.path.exists())
        self.assertTrue((self.path.with_name("trial.discarded") / "trial/trial.json").is_file())

    def test_discard_refuses_yarn_links_and_impostors(self):
        self.assertEqual(self.call().returncode, 0)
        target = self.home / "ordinary-state"
        target.write_text("untouched")
        for category in ("cache", "data"):
            yarn = self.path / category / "yarn"
            for create in (lambda: yarn.write_text("impostor"), lambda: yarn.symlink_to(target)):
                create()
                self.assertEqual(self.call("--discard", answer="discard\n").returncode, 2)
                yarn.unlink()
            yarn.mkdir()
            (yarn / "link").symlink_to(target)
            self.assertEqual(self.call("--discard", answer="discard\n").returncode, 2)
            (yarn / "link").unlink()
            (yarn / "unexpected").write_text("untouched")
            self.assertEqual(self.call("--discard", answer="discard\n").returncode, 2)
            (yarn / "unexpected").unlink()
            yarn.rmdir()
        self.assertEqual(target.read_text(), "untouched")
        self.assertFalse(self.path.with_name("trial.discarded").exists())

    def test_discard_refuses_unknown_yarn_descendants(self):
        self.assertEqual(self.call().returncode, 0)
        for folder in ("cache/yarn/v6/.tmp", "data/yarn/global"):
            directory = self.path / folder
            directory.mkdir(parents=True)
            marker = directory / "unexpected"
            marker.write_text("preserve")
            result = self.call("--discard", answer="discard\n")
            self.assertEqual(result.returncode, 2)
            self.assertIn(f"unknown trial contents (under {folder})", result.stderr)
            self.assertEqual(marker.read_text(), "preserve")
            marker.unlink()

    def test_discard_quarantines_opencode_bun_cache_pile(self):
        self.assertEqual(self.call().returncode, 0)
        bun = self.path / "cache/bun/@t@"
        bun.mkdir(parents=True)
        (bun / "d6bd084622fe5ce3.pile").write_bytes(b"opencode bun cache pile")

        result = self.call("--discard", answer="discard\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Trial quarantined", result.stdout)
        self.assertFalse(self.path.exists())
        retained = (
            self.path.with_name("trial.discarded")
            / "trial/cache/bun/@t@/d6bd084622fe5ce3.pile"
        )
        self.assertEqual(retained.read_bytes(), b"opencode bun cache pile")

    def test_discard_refuses_unexpected_or_linked_bun_cache(self):
        self.assertEqual(self.call().returncode, 0)
        bun = self.path / "cache/bun"
        temp = bun / "@t@"
        temp.mkdir(parents=True)
        original = self.home / "ordinary-bun-file"
        original.write_bytes(b"untouched")
        quarantine = self.path.with_name("trial.discarded")

        for name in (
            "d6bd084622fe5ce.pile",
            "d6bd084622fe5ce33.pile",
            "D6BD084622FE5CE3.pile",
            "d6bd084622fe5ce3.PILE",
            "d6bd084622fe5ce3.pile.tmp",
            "d6bd084622fe5ce_g.pile",
        ):
            with self.subTest(name=name):
                unexpected = temp / name
                unexpected.write_bytes(b"preserve")
                result = self.call("--discard", answer="discard\n")
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("unknown trial contents (under cache/bun/@t@)", result.stderr)
                self.assertNotIn("Discard preview:", result.stdout)
                self.assertFalse(quarantine.exists())
                self.assertEqual(unexpected.read_bytes(), b"preserve")
                unexpected.unlink()

        extra = bun / "unexpected"
        extra.mkdir()
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("unknown trial contents (under cache/bun)", result.stderr)
        self.assertNotIn("Discard preview:", result.stdout)
        self.assertFalse(quarantine.exists())
        extra.rmdir()

        pile = temp / "d6bd084622fe5ce3.pile"
        for create in (pile.symlink_to, pile.hardlink_to):
            with self.subTest(link=create.__name__):
                create(original)
                result = self.call("--discard", answer="discard\n")
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertNotIn("Discard preview:", result.stdout)
                self.assertFalse(quarantine.exists())
                self.assertEqual(original.read_bytes(), b"untouched")
                pile.unlink()

        temp.rmdir()
        target = self.home / "ordinary-bun-dir"
        target.mkdir()
        (target / "d6bd084622fe5ce3.pile").write_bytes(b"keep")
        temp.symlink_to(target, target_is_directory=True)
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertNotIn("Discard preview:", result.stdout)
        self.assertFalse(quarantine.exists())
        self.assertEqual((target / "d6bd084622fe5ce3.pile").read_bytes(), b"keep")
        temp.unlink()

        bun.rmdir()
        bun.symlink_to(target, target_is_directory=True)
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertNotIn("Discard preview:", result.stdout)
        self.assertFalse(quarantine.exists())
        self.assertEqual((target / "d6bd084622fe5ce3.pile").read_bytes(), b"keep")
        bun.unlink()
        self.assertFalse(quarantine.exists())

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
        for options in (("--continue",), ("--prompt", "hello"), ("--binary", str(self.binary)),
                        ("--engram-binary", str(self.binary))):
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

    def test_nonprivate_trial_parent_is_refused_before_changes(self):
        self.ordinary_profile()
        history = self.home / ".local/state/opencode/session"
        history.parent.mkdir(parents=True)
        history.write_bytes(b"ordinary history")
        parent = self.path.parent
        parent.mkdir(parents=True, mode=0o700)
        parent.chmod(0o750)

        def snapshot():
            return {
                str(path.relative_to(self.home)): (
                    path.stat().st_mode & 0o777,
                    path.read_bytes() if path.is_file() else None,
                )
                for path in self.home.rglob("*")
            }

        before = snapshot()
        for args in (("--preflight",), ()):
            result = self.call(*args)
            self.assertEqual(result.returncode, 2)
            self.assertIn("trial parent is not private", result.stderr)
            self.assertEqual(snapshot(), before)
            self.assertFalse((parent / ".trial.lock").exists())
            self.assertFalse((parent / "trial").exists())
        parent.chmod(0o700)
        self.assertEqual(self.call().returncode, 0)
        parent.chmod(0o750)
        existing = snapshot()
        for args, answer in (
            (("--preflight",), ""),
            (("--continue",), ""),
            (("--discard",), "discard\n"),
            (("--adopt",), "adopt\n"),
        ):
            result = self.call(*args, answer=answer)
            self.assertEqual(result.returncode, 2)
            self.assertIn("trial parent is not private", result.stderr)
            self.assertFalse(self.path.with_name("trial.discarded").exists())
            self.assertEqual(snapshot(), existing)

    def test_trial_directories_must_remain_private(self):
        self.assertEqual(self.call().returncode, 0)
        config = self.path / "config/opencode/opencode.json"
        before = config.read_bytes()
        quarantine = self.path.with_name("trial.discarded")
        for relative in ("", "config", "config/opencode", "data", "cache", "state"):
            directory = self.path / relative if relative else self.path
            original_mode = stat.S_IMODE(directory.stat().st_mode)
            with self.subTest(directory=relative or "trial root"):
                directory.chmod(0o755)
                try:
                    for args, answer in (
                        (("--preflight",), ""),
                        ((), ""),
                        (("--continue",), ""),
                        (("--discard",), "discard\n"),
                        (("--adopt",), "adopt\n"),
                    ):
                        result = self.call(*args, answer=answer)
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn("trial directory is not private", result.stderr)
                        self.assertEqual(result.stdout, "")
                        self.assertFalse(quarantine.exists())
                        self.assertEqual(config.read_bytes(), before)
                        self.assertTrue(self.path.is_dir())
                finally:
                    directory.chmod(original_mode)
        self.assertEqual(self.call().returncode, 0)

    def test_preflight_reports_isolation_without_changing_existing_installation(self):
        target = self.ordinary_profile()
        history = self.home / ".local/state/opencode/session"
        history.parent.mkdir(parents=True)
        history.write_bytes(b"ordinary session history")
        gateway = self.home / ".config/rex/gateway/runtime"
        gateway.mkdir(parents=True)
        (gateway / "profile-litellm.json").write_bytes(b'{"credential":"ordinary-secret"}')
        before = {
            str(path.relative_to(self.home)): (path.stat().st_mode & 0o777,
                                               path.read_bytes() if path.is_file() else None)
            for path in self.home.rglob("*")
        }
        overrides = {
            "OPENCODE_CONFIG": str(self.home / "private-config.json"),
            "XDG_DATA_HOME": str(self.home / "private-data"),
            "OPENAI_API_KEY": "ambient-secret",
        }
        env = {
            "OPENCODE_TRIAL_GATEWAY_URL": self.env["OPENCODE_TRIAL_GATEWAY_URL"],
            "OPENCODE_TRIAL_GATEWAY_KEY": self.env["OPENCODE_TRIAL_GATEWAY_KEY"],
            **overrides,
        }
        result = self.call("--preflight", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "preflight")
        self.assertEqual(report["gateway_url"], self.env["OPENCODE_TRIAL_GATEWAY_URL"])
        self.assertEqual(report["gateway_key"], "present")
        self.assertEqual(report["trial_state"], "fresh")
        self.assertEqual(report["verified_interrupted_staging"], [])
        isolation = report["isolation"]
        self.assertEqual(isolation["trial_home"], ".local/share/opencode-stack/trial")
        self.assertEqual(isolation["ordinary_paths"],
                         [".config/opencode", ".local/state/opencode", ".config/rex/gateway"])
        self.assertEqual(isolation["ignored_client_overrides"],
                         ["OPENCODE_CONFIG", "XDG_DATA_HOME"])
        for phrase in ("current OS account", "working directories", "Engram memory",
                       "MCP grants", "plugins", "not imported"):
            self.assertIn(phrase, "\n".join(str(value) for value in isolation.values()))
        transcript = result.stdout + result.stderr
        for secret in ("ordinary-secret", "ordinary session history", "ambient-secret",
                       "private-config.json", self.env["OPENCODE_TRIAL_GATEWAY_KEY"]):
            self.assertNotIn(secret, transcript)
        after = {
            str(path.relative_to(self.home)): (path.stat().st_mode & 0o777,
                                               path.read_bytes() if path.is_file() else None)
            for path in self.home.rglob("*")
        }
        self.assertEqual(after, before)
        self.assertEqual(target.read_bytes(),
                         b'{"model":"old/model","custom":"ordinary-secret","providers":{"old":{}}}\n')

    def test_preflight_reports_verified_staging_without_cleaning_it(self):
        self.assertEqual(self.call().returncode, 0)
        config = (self.path / "config/opencode/opencode.json").read_bytes()
        shutil.rmtree(self.path)
        stage = self.path.with_name(".trial-deadbeef")
        (stage / "config/opencode").mkdir(parents=True, mode=0o700)
        (stage / "config/opencode/opencode.json").write_bytes(config[:25])
        (stage / "data").mkdir(mode=0o700)
        before = sorted(str(path.relative_to(stage)) for path in stage.rglob("*"))
        result = self.call("--preflight", env={
            "OPENCODE_TRIAL_GATEWAY_URL": self.env["OPENCODE_TRIAL_GATEWAY_URL"],
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["trial_state"], "staging")
        self.assertEqual(report["verified_interrupted_staging"], [".trial-deadbeef"])
        self.assertEqual(report["gateway_key"], "missing")
        self.assertEqual(sorted(str(path.relative_to(stage)) for path in stage.rglob("*")), before)
        self.assertFalse(self.path.exists())

    def test_preflight_and_launch_refuse_conflicts_before_cleaning_staging(self):
        self.assertEqual(self.call().returncode, 0)
        config = (self.path / "config/opencode/opencode.json").read_bytes()

        def snapshot():
            return {
                str(path.relative_to(self.home)): (path.stat().st_mode & 0o777,
                                                   path.read_bytes() if path.is_file() else None)
                for path in self.home.rglob("*")
            }

        stage = self.path.with_name(".trial-deadbeef")
        (stage / "config/opencode").mkdir(parents=True, mode=0o700)
        (stage / "config/opencode/opencode.json").write_bytes(config[:25])
        (stage / "data").mkdir(mode=0o700)
        before = snapshot()
        self.env["OPENCODE_TRIAL_GATEWAY_URL"] = "http://127.0.0.1:4002/v1"
        preflight = self.call("--preflight", env={
            "OPENCODE_TRIAL_GATEWAY_URL": self.env["OPENCODE_TRIAL_GATEWAY_URL"],
        })
        self.assertEqual(preflight.returncode, 2)
        self.assertIn("trial configuration has changed", preflight.stderr)
        self.assertEqual(snapshot(), before)
        self.env["OPENCODE_TRIAL_GATEWAY_URL"] = "http://127.0.0.1:4001/v1"

        trial_config = self.path / "config/opencode/opencode.json"
        trial_config.write_bytes(b"{}")
        before = snapshot()
        for args in (("--preflight",), ()):
            result = self.call(*args)
            self.assertEqual(result.returncode, 2)
            self.assertIn("trial configuration has changed", result.stderr)
            self.assertEqual(snapshot(), before)
            self.assertTrue(stage.is_dir(), "conflict refused after changing staging")
        trial_config.write_bytes(config)
        (stage / "unexpected").write_text("preserve")
        before = snapshot()
        for args in (("--preflight",), ()):
            result = self.call(*args)
            self.assertEqual(result.returncode, 2)
            self.assertIn("unknown interrupted trial staging", result.stderr)
            self.assertEqual(snapshot(), before)
            self.assertEqual((stage / "unexpected").read_text(), "preserve")

    def test_launch_reports_effective_delegation_preflight_before_exec(self):
        self.binary.write_text(
            f"#!{sys.executable}\n"
            "print('BINARY_STARTED', flush=True)\n"
        )
        self.binary.chmod(0o700)
        command, env = self.command()
        result = subprocess.run(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        report, marker, _ = result.stdout.partition("BINARY_STARTED")
        self.assertEqual(marker, "BINARY_STARTED", result.stdout)
        self.assertTrue(report.strip(), "trial launch omitted its effective delegation preflight")
        normalized = "".join(character for character in report.lower()
                             if character.isalnum() or character == "/")
        for label in ("agent", "roles", "permission", "tool"):
            self.assertIn(label, normalized)
        self.assertIn("local-gateway/auto", report.lower())
        self.assertIn("build", normalized)
        self.assertIn("subagent", normalized)
        self.assertIn("delegation", normalized)
        self.assertTrue(
            any(term in normalized for term in
                ("unavailable", "disabled", "notavailable", "nodelegation")),
            report,
        )
        self.assertIn("project", normalized)
        self.assertTrue(
            any(term in normalized for term in ("disabled", "ignored", "isolated")),
            report,
        )
        self.assertNotIn("trial-key", report)
        self.assertNotIn("ambient-secret", report)
        config = json.loads((self.path / "config/opencode/opencode.json").read_text())
        for key in ("agents", "plugins", "permissions"):
            self.assertNotIn(key, config, "preflight must not install roles or change permissions")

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

    def test_private_profile_requires_owner_only_permissions(self):
        profile = self.home / "profile.json"
        profile.write_text('{"profiles": []}\n')
        for mode in (0o600, 0o400):
            profile.chmod(mode)
            self.assertEqual(trial_module.load_private_profile(str(profile)), {"profiles": []})
        for mode in (0o601, 0o610, 0o640, 0o604, 0o660, 0o644):
            profile.chmod(mode)
            with self.subTest(mode=oct(mode)):
                with self.assertRaisesRegex(ValueError, "owner-only regular file"):
                    trial_module.load_private_profile(str(profile))

    def test_private_profile_requires_current_owner(self):
        profile = self.home / "profile.json"
        profile.write_text('{"profiles": []}\n')
        profile.chmod(0o600)
        other = os.geteuid() + 1
        with mock.patch.object(trial_module.os, "geteuid", return_value=other):
            with self.assertRaisesRegex(ValueError, "owner-only regular file"):
                trial_module.load_private_profile(str(profile))

    def test_stop_recorded_gateway_refuses_live_unverified_pid(self):
        root = self.home / "trial"
        gateway = root / "state/gateway"
        gateway.mkdir(parents=True)
        pid_file = gateway / "gateway.pid"
        config_path = gateway / "config.json"
        process = subprocess.Popen([
            sys.executable, "-c", "import time; time.sleep(30)",
            str(config_path), "4517",
        ])
        try:
            pid_file.write_text(f"{process.pid}\n")
            pid_file.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "refusing to stop an unverified PID"):
                trial_module.stop_recorded_gateway(root, "http://127.0.0.1:4517/v1")
            self.assertIsNone(process.poll())
            self.assertTrue(pid_file.exists())
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()

    def test_stop_recorded_gateway_removes_dead_recorded_pid(self):
        root = self.home / "trial"
        gateway = root / "state/gateway"
        gateway.mkdir(parents=True)
        pid_file = gateway / "gateway.pid"
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        pid_file.write_text(f"{process.pid}\n")
        pid_file.chmod(0o600)
        trial_module.stop_recorded_gateway(root, "http://127.0.0.1:4518/v1")
        self.assertFalse(pid_file.exists())

    def managed_fixture(self):
        gateway_raw = (json.dumps({
            "model_list": [{
                "model_name": "auto",
                "litellm_params": {
                    "model": "openai/fixture",
                    "api_base": "http://127.0.0.1:4999/v1",
                },
                "model_info": {},
            }],
            "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY"},
        }, indent=2) + "\n").encode()
        profile = self.home / "managed-profile.json"
        profile.write_text(json.dumps({"profiles": [], "routes": []}))
        profile.chmod(0o600)
        return profile, gateway_raw

    def managed_mocks(self, gateway_raw, url):
        return (
            mock.patch.object(trial_module, "generate_gateway_config", return_value=gateway_raw),
            mock.patch.object(trial_module, "allocate_gateway_url", return_value=url),
        )

    def local_ollama_fixture(self):
        tags = [
            {"name": "remote-chat:latest", "remote_host": "https://ollama.com"},
            {"name": "remote-model:latest", "remote_model": "remote-model"},
            {"name": "cloud-chat:latest"},
            {"name": "embed:latest"},
            {"name": "strands-decider:2b-nvfp4"},
            {"name": "plain-chat:latest"},
            {"name": "fixture-chat:latest"},
        ]
        shows = {
            "embed:latest": ["embedding"],
            "strands-decider:2b-nvfp4": ["completion", "tools"],
            "plain-chat:latest": ["completion"],
            "fixture-chat:latest": ["completion", "tools", "thinking"],
        }
        return self.start_ollama(tags, shows), shows

    def test_managed_default_profile_prepare_and_no_personal_import(self):
        ordinary = self.ordinary_profile()
        before_ordinary = ordinary.read_bytes()
        history = self.home / ".local/state/opencode/session"
        history.parent.mkdir(parents=True)
        history.write_bytes(b"ordinary session")
        url = "http://127.0.0.1:4522/v1"
        server, _ = self.local_ollama_fixture()
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        with mock.patch.dict(os.environ, {
            "OPENAI_API_KEY": "ambient-secret",
            "ENMAAS_API_KEY": "personal-credential",
            "OLLAMA_HOST": "192.0.2.1:11434",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
        }), mock.patch.object(
            trial_module, "OLLAMA_PORT", server.server_port
        ), mock.patch.object(
            trial_module, "allocate_gateway_url", return_value=url
        ):
            os.environ.pop("OPENCODE_TRIAL_PROFILE", None)
            details = trial_module.prepare_managed_trial(self.home, "")
            self.assertTrue(details["created"])
            self.assertEqual(details["url"], url)
            gateway = json.loads(details["config_raw"])
            rows = {row["model_name"]: row for row in gateway["model_list"]}
            self.assertEqual(set(rows), {"local", "work", "auto"})
            for name in ("local", "work", "auto"):
                self.assertEqual(rows[name]["litellm_params"], {
                    "model": "openai/fixture-chat:latest",
                    "api_base": endpoint,
                    "api_key": "local-no-auth",
                })
            client = json.loads((self.path / "config/opencode/opencode.json").read_text())
            self.assertEqual(client["providers"]["local-gateway"]["models"]["auto"]
                             ["capabilities"]["tools"], True)
            raw_text = details["config_raw"].decode()
            for secret in ("ambient-secret", "personal-credential", "ordinary-secret"):
                self.assertNotIn(secret, raw_text)
                self.assertNotIn(secret, (self.path / "config/opencode/opencode.json").read_text())
            env = trial_module.gateway_environment(details["config_raw"], "trial-master", "/runtime")
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("ENMAAS_API_KEY", env)
            self.assertNotIn("ambient-secret", env.values())
            self.assertEqual(server.show_requests,
                             ["embed:latest", "plain-chat:latest", "fixture-chat:latest"])
            for method, path, headers, body in server.requests:
                self.assertIn(path, ("/api/tags", "/api/show"))
                self.assertNotIn("authorization", headers)
                self.assertNotIn("cookie", headers)
                if path == "/api/tags":
                    self.assertEqual(method, "GET")
                    self.assertIsNone(body)
                else:
                    self.assertEqual(method, "POST")
                    self.assertIn(json.loads(body)["model"], server.show_requests)
            self.assertEqual(trial_module.preflight_report(self.home, None)["gateway_profile"],
                             "default")
            requests_before = len(server.requests)
            renewed = trial_module.prepare_managed_trial(self.home, "")
            self.assertFalse(renewed["created"])
            self.assertEqual(renewed["url"], url)
            self.assertEqual(renewed["config_raw"], details["config_raw"])
            self.assertEqual(len(server.requests), requests_before)
        self.assertEqual(ordinary.read_bytes(), before_ordinary)
        self.assertEqual(history.read_bytes(), b"ordinary session")
        result = self.call("--discard", answer="discard\n", env={"HOME": str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Trial quarantined", result.stdout)
        self.assertEqual(ordinary.read_bytes(), before_ordinary)

    def test_explicit_profile_skips_ollama_discovery(self):
        profile, _ = self.managed_fixture()
        with mock.patch.object(trial_module, "discover_local_ollama_model",
                               side_effect=AssertionError("discovery must be skipped")):
            self.assertEqual(trial_module.managed_profile(str(profile)),
                             {"profiles": [], "routes": []})

    def test_implicit_profile_fails_before_writes_without_suitable_ollama_model(self):
        server = self.start_ollama(
            [
                {"name": "remote-chat:latest", "remote_host": "https://ollama.com"},
                {"name": "embed:latest"},
                {"name": "classifier:latest"},
                {"name": "plain-chat:latest"},
            ],
            {
                "embed:latest": ["embedding"],
                "classifier:latest": ["completion", "tools"],
                "plain-chat:latest": ["completion"],
            },
        )
        def snapshot():
            return {
                str(path.relative_to(self.home)): path.read_bytes() if path.is_file() else None
                for path in [self.home, *self.home.rglob("*")]
            }

        before = snapshot()
        ambient = {
            "OPENCODE_TRIAL_GATEWAY_URL": "http://127.0.0.1:4001/v1",
            "OPENCODE_TRIAL_GATEWAY_KEY": "ambient-secret",
            "OPENAI_API_KEY": "ambient-secret",
            "ENMAAS_API_KEY": "personal-credential",
        }
        with mock.patch.dict(os.environ, ambient, clear=True), \
                mock.patch.object(trial_module, "OLLAMA_PORT", server.server_port), \
                mock.patch.object(trial_module, "allocate_gateway_url") as allocate:
            with self.assertRaisesRegex(ValueError, "no suitable local Ollama"):
                trial_module.prepare_managed_trial(self.home, "")
        allocate.assert_not_called()
        self.assertEqual(snapshot(), before)
        self.assertFalse(self.path.exists())
        self.assertEqual(server.show_requests, ["embed:latest", "plain-chat:latest"])

    def test_ollama_discovery_bounds_redirect_time_and_body(self):
        redirect = self.start_ollama(tags_response={
            "status": 302,
            "headers": {"Location": "http://192.0.2.1/tags"},
            "body": b"{}",
        })
        with mock.patch.object(trial_module, "OLLAMA_PORT", redirect.server_port):
            with self.assertRaisesRegex(ValueError, "no suitable local Ollama"):
                trial_module.discover_local_ollama_model()
        self.assertEqual([(method, path) for method, path, _, _ in redirect.requests],
                         [("GET", "/api/tags")])

        oversized = self.start_ollama(tags_response={
            "headers": {"Content-Type": "application/json"},
            "body": b'{"models":[' + b" " * 200 + b"]}",
        })
        with mock.patch.object(trial_module, "OLLAMA_PORT", oversized.server_port), \
                mock.patch.object(trial_module, "OLLAMA_BODY_LIMIT", 64):
            with self.assertRaisesRegex(ValueError, "no suitable local Ollama"):
                trial_module.discover_local_ollama_model()
        self.assertEqual(len(oversized.requests), 1)

        slow = self.start_ollama(tags_response={"body": b'{"models":[]}', "delay": 1.0})
        with mock.patch.object(trial_module, "OLLAMA_PORT", slow.server_port), \
                mock.patch.object(trial_module, "OLLAMA_TIMEOUT", 0.1), \
                mock.patch.object(trial_module, "OLLAMA_DISCOVERY_TIMEOUT", 0.2):
            started = time.monotonic()
            with self.assertRaisesRegex(ValueError, "no suitable local Ollama"):
                trial_module.discover_local_ollama_model()
            self.assertLess(time.monotonic() - started, 1.0)

    def test_cli_discovers_local_default_profile_and_binary(self):
        ordinary = self.ordinary_profile()
        before_ordinary = ordinary.read_bytes()
        server, _ = self.local_ollama_fixture()
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        discoverable = self.home / ".local/bin/opencode"
        discoverable.parent.mkdir(parents=True, mode=0o700)
        self.home.joinpath(".local").chmod(0o700)
        discoverable.write_bytes(self.binary.read_bytes())
        discoverable.chmod(0o700)
        litellm = self.home / "fake-litellm"
        expected = {
            "model": "openai/fixture-chat:latest",
            "api_base": endpoint,
            "api_key": "local-no-auth",
        }
        litellm.write_text(
            f"#!{sys.executable}\n"
            "import json\nimport os\nimport sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "args = sys.argv[1:]\n"
            "config_path = args[args.index('--config') + 1]\n"
            "port = int(args[args.index('--port') + 1])\n"
            "for name in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'ENMAAS_API_KEY'):\n"
            "    if name in os.environ:\n"
            "        raise SystemExit('ambient credential leaked')\n"
            "with open(config_path, encoding='utf-8') as stream:\n"
            "    config = json.load(stream)\n"
            "rows = {row['model_name']: row for row in config['model_list']}\n"
            f"expected = {expected!r}\n"
            "if set(rows) != {'local', 'work', 'auto'} or any(\n"
            "        rows[name]['litellm_params'] != expected for name in rows):\n"
            "    raise SystemExit('unexpected default trial profile')\n"
            "key = os.environ['LITELLM_MASTER_KEY']\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if (self.path != '/v1/models' or\n"
            "                self.headers.get('Authorization') != 'Bearer ' + key):\n"
            "            self.send_response(401)\n"
            "            self.end_headers()\n"
            "            return\n"
            "        self.send_response(200)\n"
            "        self.end_headers()\n"
            "        self.wfile.write(json.dumps({'data': [{'id': 'auto'}]}).encode())\n"
            "    def log_message(self, *args):\n"
            "        pass\n"
            "HTTPServer(('127.0.0.1', port), Handler).serve_forever()\n"
        )
        litellm.chmod(0o700)
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "OPENCODE_TRIAL_LITELLM": str(litellm),
            "OPENAI_API_KEY": "ambient-secret",
            "ANTHROPIC_API_KEY": "ambient-secret",
            "OLLAMA_HOST": "192.0.2.1:11434",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "LANG": "en_US.UTF-8",
        }
        launch = [
            "--home", str(self.home), "--prompt", "hello",
        ]
        wrapper = (
            "import sys\n"
            f"sys.path.insert(0, {str(SCRIPT.parent)!r})\n"
            "import trial\n"
            f"trial.OLLAMA_PORT = {server.server_port}\n"
            f"sys.exit(trial.main({launch!r}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", wrapper],
            cwd=self.home, env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Delegation preflight:", result.stdout)
        self.assertIn("ARGS:run --standalone hello", result.stdout)
        self.assertNotIn("ambient-secret", result.stdout + result.stderr)
        self.assertFalse((self.path / "state/gateway/gateway.pid").exists())
        gateway = json.loads((self.path / "state/gateway/config.json").read_text())
        rows = {row["model_name"]: row for row in gateway["model_list"]}
        self.assertEqual(set(rows), {"local", "work", "auto"})
        for name in ("local", "work", "auto"):
            self.assertEqual(rows[name]["litellm_params"], expected)
        self.assertEqual(server.show_requests,
                         ["embed:latest", "plain-chat:latest", "fixture-chat:latest"])
        for _, path, headers, _ in server.requests:
            self.assertIn(path, ("/api/tags", "/api/show"))
            self.assertNotIn("authorization", headers)
        self.assertEqual(ordinary.read_bytes(), before_ordinary)
        result = self.call("--discard", answer="discard\n", env={"HOME": str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Trial quarantined", result.stdout)

    def test_managed_default_refuses_missing_binary_and_unsafe_explicit_profile(self):
        empty = self.home / "empty-home"
        empty.mkdir(mode=0o700)
        empty_bin = self.home / "empty-bin"
        empty_bin.mkdir(mode=0o700)
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--home", str(empty),
             "--prompt", "hello"],
            env={"HOME": str(empty), "PATH": str(empty_bin)},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("binary must be an absolute executable file", result.stderr)
        self.assertEqual(list(empty.iterdir()), [])

        unsafe = self.home / "unsafe-profile.json"
        unsafe.write_text('{"profiles": [], "routes": []}')
        unsafe.chmod(0o644)
        binary = self.home / "opencode-binary"
        binary.write_bytes(self.binary.read_bytes())
        binary.chmod(0o700)
        env = {
            "HOME": str(self.home),
            "PATH": str(empty_bin),
            "OPENCODE_TRIAL_PROFILE": str(unsafe),
            "OPENCODE_TRIAL_LITELLM": str(binary),
        }
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--home", str(self.home),
             "--binary", str(binary), "--prompt", "hello"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("owner-only regular file", result.stderr)
        self.assertFalse(self.path.exists())

    def test_managed_prepare_resume_collision_and_discard(self):
        profile, gateway_raw = self.managed_fixture()
        url = "http://127.0.0.1:4519/v1"
        ordinary = self.ordinary_profile()
        before_ordinary = ordinary.read_bytes()
        history = self.home / ".local/state/opencode/session"
        history.parent.mkdir(parents=True)
        history.write_bytes(b"ordinary session")
        generate, allocate = self.managed_mocks(gateway_raw, url)
        with mock.patch.dict(os.environ, {"OPENCODE_TRIAL_PROFILE": str(profile)}), \
                generate, allocate:
            details = trial_module.prepare_managed_trial(self.home, str(profile))
            self.assertTrue(details["created"])
            self.assertEqual(details["url"], url)
            self.assertEqual(details["config_raw"], gateway_raw)
            manifest = json.loads((self.path / "trial.json").read_text())
            self.assertEqual(manifest["gateway"]["url"], url)
            self.assertEqual(
                trial_module.preflight_trial(self.home, None),
                {
                    "state": "existing",
                    "gateway_mode": "managed",
                    "gateway_url": url,
                    "verified_interrupted_staging": [],
                },
            )
            renewed = trial_module.prepare_managed_trial(self.home, str(profile))
            self.assertFalse(renewed["created"])
            self.assertEqual(renewed["url"], url)
            self.assertEqual(renewed["config_raw"], gateway_raw)
            with self.assertRaisesRegex(ValueError, "trial configuration has changed"):
                trial_module.prepare_trial(self.home, url)
        self.assertEqual(ordinary.read_bytes(), before_ordinary)
        self.assertEqual(history.read_bytes(), b"ordinary session")

        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        pid = self.path / "state/gateway/gateway.pid"
        pid.write_text(f"{process.pid}\n")
        pid.chmod(0o600)
        result = self.call("--discard", answer="discard\n", env={"HOME": str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Trial quarantined", result.stdout)
        self.assertFalse(self.path.exists())
        quarantine = self.path.with_name("trial.discarded")
        self.assertTrue((quarantine / "trial/trial.json").is_file())
        self.assertFalse((quarantine / "trial/state/gateway/gateway.pid").exists())
        self.assertEqual(ordinary.read_bytes(), before_ordinary)
        self.assertEqual(history.read_bytes(), b"ordinary session")

    def test_managed_interrupted_staging_is_verified_and_discardable(self):
        profile, gateway_raw = self.managed_fixture()
        url = "http://127.0.0.1:4519/v1"
        generate, allocate = self.managed_mocks(gateway_raw, url)
        with mock.patch.dict(os.environ, {"OPENCODE_TRIAL_PROFILE": str(profile)}), \
                generate, allocate:
            trial_module.prepare_managed_trial(self.home, str(profile))
        config = (self.path / "config/opencode/opencode.json").read_bytes()
        shutil.rmtree(self.path)
        parent = self.path.parent
        stage = parent / ".trial-deadbeef"
        (stage / "config/opencode").mkdir(parents=True, mode=0o700)
        (stage / "state/gateway").mkdir(parents=True, mode=0o700)
        (stage / "config/opencode/opencode.json").write_bytes(config[:25])
        (stage / "state/gateway/config.json").write_bytes(gateway_raw)
        (stage / "state/gateway/url").write_bytes((url + "\n").encode())
        result = self.call("--preflight", env={"HOME": str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["trial_state"], "staging")
        self.assertEqual(report["gateway_mode"], "managed")
        self.assertEqual(report["verified_interrupted_staging"], [".trial-deadbeef"])
        result = self.call("--discard", answer="discard\n", env={"HOME": str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Interrupted trial staging removed.", result.stdout)
        self.assertFalse(stage.exists())
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.with_name("trial.discarded").exists())

        bad = parent / ".trial-badc0ffe"
        (bad / "config/opencode").mkdir(parents=True, mode=0o700)
        (bad / "state/gateway").mkdir(parents=True, mode=0o700)
        (bad / "config/opencode/opencode.json").write_bytes(config)
        (bad / "state/gateway/url").write_bytes((url + "\n").encode())
        corrupt = bad / "state/gateway/config.json"
        corrupt.write_bytes(b'{"model_list":')
        result = self.call("--discard", answer="discard\n", env={"HOME": str(self.home)})
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown interrupted trial staging", result.stderr)
        self.assertTrue(bad.is_dir())
        self.assertEqual(corrupt.read_bytes(), b'{"model_list":')

    def test_managed_interrupted_staging_refuses_unverified_gateway_files(self):
        profile, gateway_raw = self.managed_fixture()
        url = "http://127.0.0.1:4520/v1"
        generate, allocate = self.managed_mocks(gateway_raw, url)
        with mock.patch.dict(os.environ, {"OPENCODE_TRIAL_PROFILE": str(profile)}), \
                generate, allocate:
            trial_module.prepare_managed_trial(self.home, str(profile))
        config = (self.path / "config/opencode/opencode.json").read_bytes()
        shutil.rmtree(self.path)
        parent = self.path.parent

        def build(name, gateway, url_raw):
            stage = parent / name
            (stage / "config/opencode").mkdir(parents=True, mode=0o700)
            (stage / "state/gateway").mkdir(parents=True, mode=0o700)
            (stage / "config/opencode/opencode.json").write_bytes(config)
            if gateway is not None:
                (stage / "state/gateway/config.json").write_bytes(gateway)
            if url_raw:
                (stage / "state/gateway/url").write_bytes(url_raw)
            return stage

        cases = (
            ("brace_prefix", b'{"model_list":', b""),
            ("empty", b"", (url + "\n").encode()),
            ("missing_gateway", None, (url + "\n").encode()),
        )
        for name, gateway, url_raw in cases:
            with self.subTest(case=name):
                stage = build(f".trial-{name}", gateway, url_raw)
                before = {
                    path: path.read_bytes() for path in stage.rglob("*") if path.is_file()
                }
                result = self.call("--discard", answer="discard\n", env={"HOME": str(self.home)})
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("unknown interrupted trial staging", result.stderr)
                self.assertTrue(stage.is_dir())
                self.assertEqual(
                    {
                        path: path.read_bytes()
                        for path in stage.rglob("*")
                        if path.is_file()
                    },
                    before,
                )
                shutil.rmtree(stage)

    def test_failed_managed_launch_cleans_created_trial_only(self):
        profile, gateway_raw = self.managed_fixture()
        url = "http://127.0.0.1:4519/v1"
        ordinary = self.ordinary_profile()
        before_ordinary = ordinary.read_bytes()
        env = {"OPENCODE_TRIAL_PROFILE": str(profile)}
        generate, allocate = self.managed_mocks(gateway_raw, url)
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(trial_module, "find_litellm", return_value=self.binary), \
                mock.patch.object(trial_module, "managed_gateway",
                                  side_effect=RuntimeError("gateway failed")), \
                generate, allocate:
            with self.assertRaisesRegex(RuntimeError, "gateway failed"):
                trial_module.launch_managed(self.home, None, self.binary, ["--standalone"])
            self.assertFalse(self.path.exists())
            self.assertFalse((self.path.parent / ".trial.lock").exists())
            self.assertFalse(self.path.parent.exists())
        self.assertEqual(ordinary.read_bytes(), before_ordinary)

        generate, allocate = self.managed_mocks(gateway_raw, url)
        with mock.patch.dict(os.environ, env), generate, allocate:
            trial_module.prepare_managed_trial(self.home, str(profile))
            before = (
                (self.path / "trial.json").read_bytes(),
                (self.path / "config/opencode/opencode.json").read_bytes(),
                (self.path / "state/gateway/config.json").read_bytes(),
            )
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(trial_module, "find_litellm", return_value=self.binary), \
                mock.patch.object(trial_module, "managed_gateway",
                                  side_effect=RuntimeError("gateway failed")):
            with self.assertRaisesRegex(RuntimeError, "gateway failed"):
                trial_module.launch_managed(self.home, None, self.binary, ["--standalone"])
        self.assertTrue(self.path.is_dir())
        self.assertEqual(before, (
            (self.path / "trial.json").read_bytes(),
            (self.path / "config/opencode/opencode.json").read_bytes(),
            (self.path / "state/gateway/config.json").read_bytes(),
        ))
        self.assertTrue((self.path.parent / ".trial.lock").is_file())
        self.assertEqual(ordinary.read_bytes(), before_ordinary)

    def test_managed_gateway_environment_excludes_ambient_secrets(self):
        config = json.dumps({
            "model_list": [{
                "model_name": "auto",
                "litellm_params": {
                    "model": "openai/fixture",
                    "api_key": "os.environ/FIXTURE_TRIAL_KEY",
                },
                "model_info": {},
            }],
            "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY"},
        }).encode()
        runtime = "/private/tmp/runtime"
        with mock.patch.dict(os.environ, {
            "PATH": "/usr/bin",
            "FIXTURE_TRIAL_KEY": "fixture-key",
            "OPENAI_API_KEY": "ambient-secret",
            "ANTHROPIC_API_KEY": "ambient-secret",
        }, clear=True):
            env = trial_module.gateway_environment(config, "trial-master", runtime)
        self.assertEqual(env["FIXTURE_TRIAL_KEY"], "fixture-key")
        self.assertEqual(env["LITELLM_MASTER_KEY"], "trial-master")
        for name in ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                     "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            self.assertEqual(env[name], runtime)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("ambient-secret", env.values())
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            with self.assertRaisesRegex(ValueError, "missing trial gateway credential"):
                trial_module.gateway_environment(config, "trial-master", runtime)

    def test_invalid_url_and_key(self):
        for url in ("http://localhost:4001/v1", "http://127.0.0.1:4412/v1", "http://127.0.0.1:65536/v1"):
            self.env["OPENCODE_TRIAL_GATEWAY_URL"] = url
            self.assertEqual(self.call().returncode, 2)
        self.env["OPENCODE_TRIAL_GATEWAY_URL"] = "http://127.0.0.1:4001/v1"
        self.env["OPENCODE_TRIAL_GATEWAY_KEY"] = ""
        self.assertEqual(self.call().returncode, 2)

    def test_unknown_and_drift(self):
        self.path.parent.mkdir(parents=True, mode=0o700)
        self.path.mkdir(mode=0o700)
        self.assertEqual(self.call().returncode, 2)
        self.path.rmdir()
        self.assertEqual(self.call().returncode, 0)
        (self.path / "config/opencode/opencode.json").write_text("{}")
        self.assertEqual(self.call().returncode, 2)

    def test_symlink(self):
        self.path.parent.mkdir(parents=True, mode=0o700)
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

    def engram_binary(self, name="fixture-engram", body=b"#!/bin/sh\necho 'Memory saved: fixture'\n"):
        path = self.home / name
        path.write_bytes(body)
        path.chmod(0o700)
        return path

    def test_engram_trial_installs_verified_copy_and_bundled_plugin_only(self):
        source = self.engram_binary()
        personal_state = self.home / ".engram/opencode-policy/engram/memory.json"
        personal_state.parent.mkdir(parents=True, mode=0o700)
        personal_state.write_bytes(b'{"personal":"keep"}\n')
        personal_bin = self.home / ".local/bin/engram"
        personal_bin.parent.mkdir(parents=True, mode=0o700)
        (self.home / ".local").chmod(0o700)
        personal_bin.write_text("personal engram")
        personal_bin.chmod(0o700)
        result = self.call("--engram-binary", str(source))
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = self.path / ".local/bin/engram"
        self.assertEqual(installed.read_bytes(), source.read_bytes())
        self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o700)
        plugin = self.path / "config/opencode/plugins/engram-memory"
        self.assertEqual(sorted(path.name for path in plugin.iterdir()),
                         sorted(trial_module.ENGRAM_PLUGIN_FILES))
        for name in trial_module.ENGRAM_PLUGIN_FILES:
            copied = plugin / name
            self.assertEqual(copied.read_bytes(),
                             (trial_module.ENGRAM_PLUGIN_SOURCE / name).read_bytes())
            self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o600)
        config = json.loads((self.path / "config/opencode/opencode.json").read_text())
        self.assertEqual(config["plugins"], [{"package": "./plugins/engram-memory"}])
        self.assertEqual(config["instructions"], ["./plugins/engram-memory/instructions.md"])
        self.assertFalse((self.path / ".engram").exists())
        self.assertEqual(personal_state.read_bytes(), b'{"personal":"keep"}\n')
        self.assertEqual(personal_bin.read_text(), "personal engram")
        self.assertEqual(self.call("--continue").returncode, 0)
        self.assertEqual(self.call("--continue", "--engram-binary", str(source)).returncode, 0)
        other = self.engram_binary("other-engram", b"#!/bin/sh\necho other\n")
        result = self.call("--continue", "--engram-binary", str(other))
        self.assertEqual(result.returncode, 2)
        self.assertIn("trial configuration has changed", result.stderr)
        preflight = self.call("--preflight", env={
            "OPENCODE_TRIAL_GATEWAY_URL": self.env["OPENCODE_TRIAL_GATEWAY_URL"],
        })
        self.assertEqual(preflight.returncode, 0, preflight.stderr)
        self.assertEqual(json.loads(preflight.stdout)["trial_state"], "existing")
        runtime = self.path / ".engram/opencode-policy/policy.sqlite3"
        runtime.parent.mkdir(parents=True, mode=0o700)
        runtime.parent.chmod(0o700)
        runtime.parent.parent.chmod(0o700)
        runtime.write_bytes(b"fresh trial memory")
        runtime.chmod(0o600)
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        quarantine = self.path.with_name("trial.discarded") / "trial"
        self.assertEqual((quarantine / ".local/bin/engram").read_bytes(), source.read_bytes())
        self.assertEqual(
            (quarantine / "config/opencode/plugins/engram-memory/memory.py").read_bytes(),
            (trial_module.ENGRAM_PLUGIN_SOURCE / "memory.py").read_bytes(),
        )
        self.assertEqual((quarantine / ".engram/opencode-policy/policy.sqlite3").read_bytes(),
                         b"fresh trial memory")
        self.assertEqual(personal_state.read_bytes(), b'{"personal":"keep"}\n')
        self.assertEqual(personal_bin.read_text(), "personal engram")

    def test_engram_trial_lifecycle_verification_refuses_tampering(self):
        source = self.engram_binary()
        self.assertEqual(self.call("--engram-binary", str(source)).returncode, 0)
        binary = self.path / ".local/bin/engram"
        plugin = self.path / "config/opencode/plugins/engram-memory"
        original_binary = binary.read_bytes()
        original_plugin = (plugin / "memory.py").read_bytes()
        original_config = (self.path / "config/opencode/opencode.json").read_bytes()
        cases = (
            ("binary-content", lambda: binary.write_bytes(b"tampered"), lambda: binary.write_bytes(original_binary)),
            ("binary-mode", lambda: binary.chmod(0o600), lambda: binary.chmod(0o700)),
            ("plugin-content", lambda: (plugin / "memory.py").write_bytes(b"tampered"),
             lambda: (plugin / "memory.py").write_bytes(original_plugin)),
            ("plugin-extra", lambda: (plugin / "extra.py").write_text("extra"),
             lambda: (plugin / "extra.py").unlink()),
            ("config-plugin", lambda: (self.path / "config/opencode/opencode.json").write_bytes(
                original_config.replace(b'./plugins/engram-memory', b'./plugins/other')),
             lambda: (self.path / "config/opencode/opencode.json").write_bytes(original_config)),
        )
        for label, mutate, restore in cases:
            with self.subTest(case=label):
                mutate()
                try:
                    for args, extra_env in (
                        (("--continue",), None),
                        (("--preflight",), {"OPENCODE_TRIAL_GATEWAY_URL": self.env["OPENCODE_TRIAL_GATEWAY_URL"]}),
                    ):
                        result = self.call(*args, env=extra_env)
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertIn("trial configuration has changed", result.stderr)
                    result = self.call("--discard", answer="discard\n")
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("trial configuration has changed", result.stderr)
                    self.assertFalse(self.path.with_name("trial.discarded").exists())
                finally:
                    restore()
        self.assertEqual(self.call("--continue").returncode, 0)
        self.assertEqual(self.call("--discard", answer="discard\n").returncode, 0)

    def test_engram_binary_validation_and_fresh_trial_requirement(self):
        source = self.engram_binary()
        symlink = self.home / "linked-engram"
        symlink.symlink_to(source)
        directory = self.home / "engram-directory"
        directory.mkdir()
        not_executable = self.home / "engram-no-exec"
        not_executable.write_text("#!/bin/sh\n")
        not_executable.chmod(0o600)
        group_writable = self.engram_binary("engram-writable")
        group_writable.chmod(0o770)
        for path in ("relative/engram", str(self.home / "missing-engram"),
                     str(directory), str(not_executable), str(symlink),
                     str(group_writable), ""):
            with self.subTest(path=path):
                result = self.call("--engram-binary", path)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("engram binary", result.stderr)
                self.assertFalse(self.path.exists())
        with mock.patch.object(trial_module, "ENGRAM_PLUGIN_SOURCE",
                               self.home / "missing-bundled-plugin"):
            with self.assertRaisesRegex(ValueError, "bundled Engram plugin"):
                trial_module.prepare_trial(
                    self.home, self.env["OPENCODE_TRIAL_GATEWAY_URL"], str(source)
                )
        self.assertFalse(self.path.exists())
        self.assertEqual(self.call().returncode, 0)
        result = self.call("--engram-binary", str(source))
        self.assertEqual(result.returncode, 2)
        self.assertIn("trial configuration has changed", result.stderr)
        self.assertFalse((self.path / ".local").exists())
        self.assertEqual(self.call("--continue").returncode, 0)
        result = self.call("--preflight", "--engram-binary", str(source))
        self.assertEqual(result.returncode, 2)

    def test_managed_engram_prepare_verify_and_discard(self):
        profile, gateway_raw = self.managed_fixture()
        url = "http://127.0.0.1:4521/v1"
        source = self.engram_binary()
        generate, allocate = self.managed_mocks(gateway_raw, url)
        with mock.patch.dict(os.environ, {"OPENCODE_TRIAL_PROFILE": str(profile)}), \
                generate, allocate:
            details = trial_module.prepare_managed_trial(self.home, str(profile), str(source))
            self.assertTrue(details["created"])
            manifest = json.loads((self.path / "trial.json").read_text())
            self.assertIn("engram", manifest)
            self.assertEqual((self.path / ".local/bin/engram").read_bytes(), source.read_bytes())
            config = json.loads((self.path / "config/opencode/opencode.json").read_text())
            self.assertEqual(config["plugins"], [{"package": "./plugins/engram-memory"}])
            renewed = trial_module.prepare_managed_trial(self.home, str(profile))
            self.assertFalse(renewed["created"])
            other = self.engram_binary("other-managed-engram", b"#!/bin/sh\necho other\n")
            with self.assertRaisesRegex(ValueError, "trial configuration has changed"):
                trial_module.prepare_managed_trial(self.home, str(profile), str(other))
        result = self.call("--discard", answer="discard\n", env={"HOME": str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        quarantine = self.path.with_name("trial.discarded") / "trial"
        self.assertEqual((quarantine / ".local/bin/engram").read_bytes(), source.read_bytes())
        self.assertTrue(
            (quarantine / "config/opencode/plugins/engram-memory/index.ts").is_file()
        )

    def test_engram_trial_interrupted_staging_is_verified_and_discardable(self):
        source = self.engram_binary()
        self.assertEqual(self.call("--engram-binary", str(source)).returncode, 0)
        stage = self.path.with_name(".trial-deadbeef")
        shutil.move(str(self.path), str(stage))
        result = self.call("--preflight", env={
            "OPENCODE_TRIAL_GATEWAY_URL": self.env["OPENCODE_TRIAL_GATEWAY_URL"],
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["trial_state"], "staging")
        self.assertEqual(report["verified_interrupted_staging"], [".trial-deadbeef"])
        result = self.call("--discard", answer="discard\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Interrupted trial staging removed.", result.stdout)
        self.assertFalse(stage.exists())
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.with_name("trial.discarded").exists())
