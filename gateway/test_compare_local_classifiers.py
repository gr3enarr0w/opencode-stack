import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import threading
import unittest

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


if __name__ == "__main__":
    unittest.main()
