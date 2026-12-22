import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import tempfile
import unittest
from unittest.mock import patch

import select_classifier

SCRIPT = Path(__file__).with_name("compare_local_classifiers.py")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body["model"] == "truncated":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"20\r\n{}")
            self.close_connection = True
            return
        if body["model"] == "broken":
            self.send_error(500)
            return
        choice = next(iter(body["questions"]["decision"]["criteria"]))
        payload = json.dumps({"answers": {"decision": {"choice": choice}}}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class ComparisonTests(unittest.TestCase):
    def test_command_and_failure(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/v1/systemone"
        run = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--endpoint",
                url,
                "--model",
                "ok",
                "--model",
                "broken",
                "--model",
                "truncated",
                "--model",
                "again",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(run.returncode, 1, run.stderr)
        results = json.loads(run.stdout)["results"]
        self.assertEqual(results[0]["coverage"], 1)
        self.assertEqual(results[0]["correct"], 4)
        self.assertTrue(results[0]["compatible"])
        self.assertEqual(results[0]["cases"], 13)
        self.assertFalse(results[1]["compatible"])
        self.assertEqual(results[2]["cases"], 0)
        self.assertEqual(results[1]["errors"], 1)
        self.assertEqual(results[1]["coverage"], 0)

        self.assertEqual(results[2]["errors"], 1)
        self.assertEqual(results[3]["coverage"], 1)

    def test_select_and_rollback(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as root:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            profile = Path(root) / "profile.json"
            previous = {"profiles": [{"id": "local", "connected": True,
                                       "endpoint": f"http://127.0.0.1:{server.server_port}"}],
                        "routes": [{"alias": "classifier", "profile": "local", "model": "strands_decider/default"},
                                   {"alias": "chat", "model": "openai/local"}],
                        "routing": {"classifier": "classifier"}}
            original = (json.dumps(previous, indent=2) + "\n").replace("\n", "\r\n").encode("utf-16")
            profile.write_bytes(original)

            def run(*args):
                return subprocess.run([sys.executable, "-B", str(SCRIPT.with_name("select_classifier.py")),
                                       str(profile), *args], capture_output=True, text=True, timeout=10)

            self.assertNotEqual(run("--select", "broken").returncode, 0)
            self.assertEqual(profile.read_bytes(), original)
            result = run("--select", "ok")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["cases"], 13)
            selected = profile.read_bytes()
            previous["routes"][0]["model"] = "strands_decider/ok"
            self.assertEqual(json.loads(selected), previous)
            self.assertNotEqual(run("--select", "again").returncode, 0)
            profile.write_bytes(selected + b" ")
            self.assertNotEqual(run("--rollback").returncode, 0)
            self.assertEqual(profile.read_bytes(), selected + b" ")
            profile.write_bytes(selected)
            self.assertEqual(run("--rollback").returncode, 0)
            self.assertEqual(profile.read_bytes(), original)
            self.assertEqual(list(Path(root).iterdir()), [profile])

    def test_failed_backup_write_leaves_profile_unchanged(self):
        def fail_after_partial_write(record, stream):
            stream.write('{"prior":')
            stream.flush()
            raise OSError("backup write failed")

        with tempfile.TemporaryDirectory() as root:
            profile = Path(root) / "profile.json"
            original = b'{ "original": true }\r\n'
            profile.write_bytes(original)
            with patch.object(select_classifier, "selection", return_value=b"{}\n"), patch.object(
                    select_classifier.json, "dump", side_effect=fail_after_partial_write):
                with self.assertRaisesRegex(OSError, "backup write failed"):
                    select_classifier.update(profile, "ok")
            self.assertEqual(profile.read_bytes(), original)
            self.assertEqual(list(profile.parent.iterdir()), [profile])

    def select_local_classifier(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        profile = root / "profile.json"
        backup = root / "profile.json.classifier-rollback"
        original = json.dumps({
            "profiles": [{"id": "local", "connected": True,
                          "endpoint": f"http://127.0.0.1:{server.server_port}"}],
            "routes": [{"alias": "classifier", "profile": "local", "model": "strands_decider/default"}],
            "routing": {"classifier": "classifier"},
        }, indent=4).encode() + b"\n"
        profile.write_bytes(original)

        def run(*args):
            return subprocess.run([sys.executable, "-B", str(SCRIPT.with_name("select_classifier.py")),
                                   str(profile), *args], capture_output=True, text=True, timeout=10)

        result = run("--select", "ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["coverage"], 1)
        self.assertEqual(json.loads(profile.read_bytes())["routes"][0]["model"], "strands_decider/ok")
        return run, profile, backup, original

    def test_rollback_rejects_malformed_or_unrelated_prior(self):
        run, profile, backup, original = self.select_local_classifier()
        selected = profile.read_bytes()
        trusted = backup.read_bytes()
        record = json.loads(trusted)
        unrelated = json.loads(original)
        unrelated["routes"].append({"alias": "chat", "model": "openai/local"})
        for prior, diagnostic in (
            (None, "Malformed rollback record"),
            ("not JSON", "Malformed or unrelated prior classifier profile"),
            ("{}", "Malformed or unrelated prior classifier profile"),
            (json.dumps(unrelated), "Malformed or unrelated prior classifier profile"),
        ):
            with self.subTest(prior=prior):
                invalid = json.dumps(dict(record, prior=prior)).encode()
                backup.write_bytes(invalid)
                result = run("--rollback")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(diagnostic, result.stderr)
                self.assertEqual(profile.read_bytes(), selected)
                self.assertEqual(backup.read_bytes(), invalid)

        backup.write_bytes(trusted)
        result = run("--rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(profile.read_bytes(), original)
        self.assertEqual(list(profile.parent.iterdir()), [profile])

    def test_rollback_rejects_untrusted_backup_files(self):
        run, profile, backup, original = self.select_local_classifier()
        selected = profile.read_bytes()
        info = backup.stat()
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual(info.st_uid, os.geteuid())
        self.assertEqual(info.st_nlink, 1)
        self.assertEqual(stat.S_IMODE(info.st_mode) & ~0o600, 0)

        trusted = backup.rename(backup.with_suffix(".trusted"))
        contents = trusted.read_bytes()
        for kind in ("symlink", "hard link", "directory", "group writable", "world writable"):
            with self.subTest(kind=kind):
                if kind == "symlink":
                    backup.symlink_to(trusted.name)
                elif kind == "hard link":
                    os.link(trusted, backup)
                elif kind == "directory":
                    backup.mkdir()
                else:
                    backup.write_bytes(contents)
                    backup.chmod(0o620 if kind == "group writable" else 0o602)
                try:
                    before = backup.lstat()
                    result = run("--rollback")
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("Rollback file must be regular", result.stderr)
                    self.assertEqual(profile.read_bytes(), selected)
                    after = backup.lstat()
                    self.assertEqual((after.st_ino, after.st_mode), (before.st_ino, before.st_mode))
                    self.assertEqual(trusted.read_bytes(), contents)
                    if kind != "directory":
                        self.assertEqual(backup.read_bytes(), contents)
                finally:
                    if kind == "directory":
                        backup.rmdir()
                    else:
                        backup.unlink()

        trusted.rename(backup)
        result = run("--rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(profile.read_bytes(), original)
        self.assertEqual(list(profile.parent.iterdir()), [profile])

    def test_invalid_timeout(self):
        for value in ["inf", "nan", "0", "301"]:
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--timeout", value, "--model", "x"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("timeout must be finite", result.stderr)

    def test_remote_rejected(self):
        run = subprocess.run(
            [sys.executable, str(SCRIPT), "--endpoint", "http://example.com/", "--model", "x"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("loopback", run.stderr)

    def test_select_classifier_on_another_local_server_and_restore(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as root:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                profile = Path(root) / "profile.json"
                previous = {
                    "profiles": [
                        {"id": "local", "connected": True, "endpoint": "http://127.0.0.1:1"},
                        {"id": "chat", "connected": True, "endpoint": "http://127.0.0.1:12345/v1"},
                    ],
                    "routes": [
                        {"alias": "classifier", "profile": "local", "model": "strands_decider/old"},
                        {"alias": "light", "profile": "chat", "model": "openai/fake"},
                    ],
                    "routing": {"classifier": "classifier"},
                }
                original = json.dumps(previous, indent=4).encode()
                profile.write_bytes(original)
                loopback = f"http://127.0.0.1:{server.server_port}"
                argv = [sys.executable, "-B", str(SCRIPT.with_name("select_classifier.py")), str(profile)]
                result = subprocess.run([*argv, "--select", "Winnow-12B", "--endpoint", loopback],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                previous["profiles"][0]["endpoint"] = loopback
                previous["routes"][0]["model"] = "strands_decider/Winnow-12B"
                self.assertEqual(json.loads(profile.read_bytes()), previous)
                result = subprocess.run([*argv, "--rollback"], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(profile.read_bytes(), original)
                self.assertEqual(list(profile.parent.iterdir()), [profile])
            finally:
                server.shutdown()
                worker.join()

    def test_alternate_endpoint_rejects_remote_malformed_and_shared_profiles(self):
        base = {"profiles": [{"id": "local", "connected": True, "endpoint": "http://127.0.0.1:11434"}],
                "routes": [{"alias": "classifier", "profile": "local", "model": "strands_decider/old"}],
                "routing": {"classifier": "classifier"}}
        valid = "http://127.0.0.1:4417"
        with patch.object(select_classifier, "compare") as compare:
            for target in ("https://127.0.0.1:4417", "http://example.com:4417",
                           valid + "/v1", valid + "?q=1", valid + "#frag",
                           "http://user@127.0.0.1:4417", "http://127.0.0.1:70000",
                           "http://127.0.0.1", valid + "\n"):
                with self.subTest(target=target), self.assertRaises((ValueError, select_classifier.argparse.ArgumentTypeError)):
                    select_classifier.selection(json.dumps(base), "Winnow-12B", target)
            for profile in (
                {**base, "routes": [*base["routes"], {"alias": "light", "profile": "local"}]},
                {**base, "profiles": [{**base["profiles"][0], "api_key_env": "FIXTURE_KEY"}]},
            ):
                with self.assertRaisesRegex(ValueError, "dedicated classifier profile"):
                    select_classifier.selection(json.dumps(profile), "Winnow-12B", valid)
            compare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
