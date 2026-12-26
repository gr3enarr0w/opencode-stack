"""Offline checks for the standalone training-data transport."""
import contextlib
import errno
import http.client
import io
import json
import multiprocessing
import os
from pathlib import Path
from queue import Empty
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import ollama_cloud_generator as cloud

KEY = "fixture-bearer-not-a-real-key"
WRITER = "deepseek-fixture:writer-v1"
VERIFIER = "kimi-k3-fixture:verifier-v1"


class Response:
    def __init__(self, status=200, body=None):
        self.status = status
        self.body = body if body is not None else json.dumps({
            "message": {"content": '{"label":"fixture"}'}
        }).encode()

    def read(self, limit):
        return self.body[:limit]

    def close(self):
        pass


def competing_job(root, model, events, release):
    """Keep both calls in flight in a local transport double until released."""
    blocked = False
    blocked_lock = threading.Lock()
    start = threading.Barrier(2, timeout=10)

    def wait_for_slot(delay):
        nonlocal blocked
        with blocked_lock:
            if not blocked:
                blocked = True
                events.put("blocked")
        time.sleep(delay)

    def lock_root():
        return Path(root)

    class PendingResponse(Response):
        def read(self, limit):
            events.put("entered")
            if not release.wait(30):
                raise RuntimeError("fixture release timed out")
            return super().read(limit)

    class Transport:
        def set_debuglevel(self, level):
            if level != 0:
                raise AssertionError("HTTP debug logging must stay disabled")

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return PendingResponse()

        def close(self):
            pass

    def connect(host, *, timeout):
        if host != "ollama.com" or timeout != 60:
            raise AssertionError("unexpected transport settings")
        return Transport()

    def worker():
        events.put("started")
        try:
            start.wait()
            cloud.generate(model, "fixture prompt")
        except cloud.GenerationError as exc:
            events.put(("failed", str(exc)))  # GenerationError is safe to report.
        except Exception as exc:
            events.put(("failed", type(exc).__name__))
        else:
            events.put("finished")

    with patch.dict(os.environ, {"OLLAMA_API_KEY": KEY}, clear=True), \
         patch.object(cloud, "_lock_root", new=lock_root), \
         patch.object(cloud, "sleep", new=wait_for_slot), \
         patch.object(http.client, "HTTPSConnection", new=connect):
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()


class SlotInitializationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "slots"
        self.enterContext(patch.object(cloud, "_lock_root", new=lambda: self.root))

    def test_directory_creation_collision_uses_open_not_a_path_stat(self):
        mkdir = os.mkdir

        def racing_mkdir(path, mode):
            self.assertEqual(Path(path), self.root)
            mkdir(path, mode)  # The other initializer wins.
            raise FileExistsError(errno.EEXIST, "simulated mkdir collision")

        with patch.object(os, "mkdir", new=racing_mkdir), \
             patch.object(Path, "is_dir", return_value=False):
            # Path.mkdir(exist_ok=True) would propagate EEXIST if its separate
            # is_dir probe failed; the opened directory is what matters.
            with cloud._request_slot():
                self.assertTrue((self.root / "slot-0").is_file())

    def test_slot_file_creation_collision_uses_winners_inode(self):
        open_file = os.open
        winner = None

        def racing_open(path, flags, mode=0o777, *, dir_fd=None):
            nonlocal winner
            if path == "slot-0" and flags & os.O_CREAT and winner is None:
                winner = open_file(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, mode, dir_fd=dir_fd)
                self.addCleanup(os.close, winner)
                cloud.fcntl.flock(winner, cloud.fcntl.LOCK_EX | cloud.fcntl.LOCK_NB)
                raise FileExistsError(errno.EEXIST, "simulated slot creation collision")
            return open_file(path, flags, mode, dir_fd=dir_fd)

        with patch.object(os, "open", new=racing_open), cloud._request_slot():
            self.assertEqual((self.root / "slot-0").stat().st_ino, os.fstat(winner).st_ino)
            self.assertTrue((self.root / "slot-1").is_file())

    def test_existing_lock_directory_must_be_private_and_not_a_symlink(self):
        target = self.root.with_name("private")
        target.mkdir(mode=0o700)
        self.root.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(cloud.GenerationError, "Could not open"), cloud._request_slot():
            self.fail("must not use a symlink as the lock directory")
        self.assertEqual(list(target.iterdir()), [])
        self.root.unlink()
        self.root.mkdir()
        self.root.chmod(0o755)
        with self.assertRaisesRegex(cloud.GenerationError, "require a private directory"), \
             cloud._request_slot():
            self.fail("must not use a non-private lock directory")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_existing_slot_file_must_not_be_a_symlink(self):
        self.root.mkdir(mode=0o700)
        target = self.root.with_name("outside")
        target.touch()
        (self.root / "slot-0").symlink_to(target)
        with self.assertRaisesRegex(cloud.GenerationError, "Could not open"), cloud._request_slot():
            self.fail("must not lock the symlink target")


class TransportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(cloud, "_lock_root", return_value=Path(directory) / "slots"))
        self.enterContext(patch.dict(os.environ, {"OLLAMA_API_KEY": KEY}, clear=True))
        factory = self.enterContext(patch.object(http.client, "HTTPSConnection"))
        self.factory = factory
        self.transport = factory.return_value
        self.transport.getresponse.return_value = Response()

    def test_direct_endpoint_and_exact_model_tags(self):
        for model in (WRITER, VERIFIER):
            with self.subTest(model=model):
                self.assertEqual(cloud.generate(model, "fixture prompt"), {"label": "fixture"})
                self.factory.assert_called_with("ollama.com", timeout=60)
                args, kwargs = self.transport.request.call_args
                self.assertEqual(args, ("POST", "/api/chat"))
                self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {KEY}")
                self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")
                self.assertNotIn(KEY.encode(), kwargs["body"])
                self.assertEqual(json.loads(kwargs["body"]), {
                    "model": model, "stream": False,
                    "messages": [{"role": "user", "content":
                                  "Return only one valid JSON object, with no Markdown or surrounding text."
                                  "\n\nfixture prompt"}],
                })
        self.assertEqual(self.transport.close.call_count, 2)

    def test_rejects_missing_key_unpinned_model_and_credential_in_prompt(self):
        for model, prompt, env, error in (
            (WRITER, "prompt", {}, "OLLAMA_API_KEY"),
            ("deepseek-fixture", "prompt", {"OLLAMA_API_KEY": KEY}, "explicit model tag"),
            (WRITER, KEY, {"OLLAMA_API_KEY": KEY}, "credential"),
        ):
            with self.subTest(error=error), patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(cloud.GenerationError, error) as caught:
                    cloud.generate(model, prompt)
                self.assertNotIn(KEY, str(caught.exception))
        self.factory.assert_not_called()

    def test_rate_limit_does_not_retry_or_read_provider_error_body(self):
        response = Response(429, KEY.encode())
        with patch.object(response, "read", wraps=response.read) as read:
            self.transport.getresponse.return_value = response
            with self.assertRaisesRegex(cloud.GenerationError, "rate limit.*429") as caught:
                cloud.generate(WRITER, "prompt")
            read.assert_not_called()
        self.assertNotIn(KEY, str(caught.exception))
        self.transport.request.assert_called_once()
        self.transport.close.assert_called_once()

    def test_malformed_and_credential_bearing_responses_are_not_returned(self):
        for response, message in (
            (Response(body=b"not JSON"), "invalid JSON"),
            (Response(body=b'{"message":{"content":"[]"}}'), "JSON object"),
            (Response(body=b'{"message":{"content":"{\\"n\\":1,\\"n\\":2}"}}'), "invalid JSON"),
            (Response(body=b'{"message":{"content":"{\\"n\\":NaN}"}}'), "invalid JSON"),
            (Response(body=json.dumps({"message": {"content": json.dumps({"value": KEY})}}).encode()),
             "credential"),
        ):
            with self.subTest(message=message):
                self.transport.getresponse.return_value = response
                with self.assertRaisesRegex(cloud.GenerationError, message) as caught:
                    cloud.generate(WRITER, "prompt")
                self.assertNotIn(KEY, str(caught.exception))

    def test_connection_failure_is_sanitized_and_releases_slot(self):
        # Two occupied slots make the call after the fault depend on releasing the third.
        with cloud._request_slot(), cloud._request_slot():
            self.transport.request.side_effect = OSError(KEY)
            with self.assertRaisesRegex(cloud.GenerationError, "request failed") as caught:
                cloud.generate(WRITER, "prompt")
            self.assertNotIn(KEY, str(caught.exception))
            self.assertIsNone(caught.exception.__context__)
            self.transport.request.side_effect = None
            with patch.object(cloud, "_SLOT_WAIT_SECONDS", 0.2):
                self.assertEqual(cloud.generate(VERIFIER, "prompt"), {"label": "fixture"})

    def test_cli_prints_only_generated_object_on_success(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", io.StringIO("fixture prompt")), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = cloud.main(["--model", WRITER])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(stdout.getvalue()), {"label": "fixture"})
        self.assertEqual(stderr.getvalue(), "")


class ProcessTests(unittest.TestCase):
    def test_cli_entrypoint_missing_key_fails_without_output(self):
        # Guard against live calls even if credential validation regresses.
        entrypoint = """\
import runpy
import sys

def deny_network(event, args):
    if event.startswith('socket.'):
        raise AssertionError('network is forbidden in this fixture')

sys.addaudithook(deny_network)
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", entrypoint, cloud.__file__, "--model", WRITER],
            input="fixture prompt", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env={}, timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("OLLAMA_API_KEY is required", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_two_jobs_share_three_slots_and_recover_after_worker_kill(self):
        ctx = multiprocessing.get_context("spawn")
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "slots"
        a_events, b_events = ctx.Queue(), ctx.Queue()
        self.addCleanup(a_events.close)
        self.addCleanup(b_events.close)
        a_release, b_release = ctx.Event(), ctx.Event()

        def start(model, events, release):
            job = ctx.Process(target=competing_job, args=(root, model, events, release))
            job.start()

            def stop():
                if job.is_alive():
                    job.kill()
                job.join(10)
                job.close()

            self.addCleanup(stop)
            return job

        a = start(WRITER, a_events, a_release)
        self.assertCountEqual([a_events.get(timeout=10) for _ in range(4)],
                              ["started", "started", "entered", "entered"])
        b = start(VERIFIER, b_events, b_release)
        self.assertCountEqual([b_events.get(timeout=10) for _ in range(4)],
                              ["started", "started", "entered", "blocked"])
        with self.assertRaises(Empty):
            b_events.get(timeout=0.2)  # The fourth call cannot enter while A holds two slots.

        a.kill()
        a.join(10)
        self.assertLess(a.exitcode, 0)
        self.assertEqual(b_events.get(timeout=10), "entered")
        b_release.set()
        self.assertEqual([b_events.get(timeout=10) for _ in range(2)], ["finished", "finished"])
        b.join(10)
        self.assertEqual(b.exitcode, 0)


if __name__ == "__main__":
    unittest.main()
