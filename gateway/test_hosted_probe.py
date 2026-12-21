import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from opencode import hosted_probe, test_cli_ux

PROBE = Path(__file__).parent / 'opencode/hosted_probe.py'


class HostedProbeTest(unittest.TestCase):
    def test_background_post_counts_even_without_marker(self):
        server = SimpleNamespace(probe=True, calls=[], posts=[])
        for prompt in ("generate title", "probe_123456abcdef"):
            request = self.request(server, prompt, test_cli_ux.KEY)
            test_cli_ux.Provider.do_POST(request)
        self.assertEqual(len(server.posts), 2)
        self.assertEqual(len(server.calls), 1)

    @staticmethod
    def request(server, prompt, key, **options):
        body = json.dumps({**options, "model": "fixture", "messages": [{"role": "user", "content": prompt}]}).encode()
        return SimpleNamespace(server=server, path="/v1/chat/completions",
                               headers={"Content-Length": str(len(body)), "Authorization": "Bearer " + key},
                               rfile=io.BytesIO(body), wfile=io.BytesIO(), send_response=Mock(),
                               send_header=Mock(), end_headers=Mock(), send_error=Mock())

    def test_mini_rejects_multiple_completions_and_ambiguous_limits(self):
        for options in ({"n": 3}, {"max_tokens": 10, "max_completion_tokens": 5000}):
            gate = SimpleNamespace(posts=0, token="local", key="scoped", model="fixture", marker="hello",
                                   mini_prompt="hello", url=urlsplit("https://example.invalid/v1"))
            with self.subTest(options=options), patch.object(hosted_probe, "HTTPSConnection") as connect:
                request = self.request(gate, "hello", gate.token, **options)
                hosted_probe.OneShotGateway.do_POST(request)
                connect.assert_not_called()
                request.send_error.assert_called_once_with(400)

    def test_mini_rejects_background_title_and_bounds_chat(self):
        gate = SimpleNamespace(posts=0, token="local", key="scoped", model="fixture", marker="hello",
                               mini_prompt="hello", url=urlsplit("https://example.invalid/v1"))
        with patch.object(hosted_probe, "HTTPSConnection") as connect:
            title = self.request(gate, "title for hello", gate.token)
            hosted_probe.OneShotGateway.do_POST(title)
            title.send_error.assert_called_once_with(403)
            connect.assert_not_called()
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read1.return_value = b""
            hosted_probe.OneShotGateway.do_POST(self.request(gate, "hello", gate.token))
            self.assertEqual(json.loads(connect.return_value.request.call_args.args[2])["max_completion_tokens"], 256)
            retry = self.request(gate, "hello", gate.token)
            hosted_probe.OneShotGateway.do_POST(retry)
            retry.send_error.assert_called_once_with(403)
            connect.return_value.request.assert_called_once()

    def test_only_one_request_can_reach_the_gateway(self):
        gate = SimpleNamespace(posts=0, token="local", key="scoped", model="fixture",
                               marker="probe_123456abcdef", url=urlsplit("https://example.invalid/v1"))
        with patch.object(hosted_probe, "HTTPSConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read1.side_effect = [b"reply", b""]
            first = self.request(gate, gate.marker, gate.token)
            first.headers.update({"x-opencode-session": "ses_fixture", "x-session-id": "session",
                                  "x-session-affinity": "affinity", "Cookie": "private"})
            hosted_probe.OneShotGateway.do_POST(first)
            headers = connect.return_value.request.call_args.args[3]
            self.assertEqual(headers["x-opencode-session"], "ses_fixture")
            self.assertEqual(headers["x-session-id"], "session")
            self.assertEqual(headers["x-session-affinity"], "affinity")
            self.assertEqual(headers["Authorization"], "Bearer scoped")
            self.assertNotIn("Cookie", headers)
            self.assertTrue(gate.completed)
            for prompt in ("generate title", gate.marker):
                extra = self.request(gate, prompt, gate.token)
                hosted_probe.OneShotGateway.do_POST(extra)
                extra.send_error.assert_called_once_with(403)
            self.assertEqual(gate.posts, 3)
            connect.return_value.request.assert_called_once()

    @patch("builtins.print")
    def test_structured_response_and_exit_status(self, _print):
        args = SimpleNamespace(binary="cli", model="fixture")
        gate = SimpleNamespace(marker="abc", token="temporary", server_port=1)
        events = '{"type":"text","part":{"text":"abc"}}\n{"type":"step_finish","part":{"reason":"stop"}}'
        for status, output, expected in [(0, events, 0), (1, events, 1), (0, "abc", 1)]:
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], status, output)):
                self.assertEqual(hosted_probe.invoke(args, gate), expected)

    @patch("builtins.print")
    def test_echo_without_transport_and_missing_key_fail(self, _print):
        args = [str(PROBE), '--endpoint', 'http://127.0.0.1:1/v1', '--model', 'fixture',
                '--key-env', 'FIXTURE_KEY', '--binary', 'fake-cli']
        with patch.object(sys, 'argv', args), patch.dict(os.environ, FIXTURE_KEY='fixture'), \
                patch.object(hosted_probe, 'HTTPServer') as server, patch.object(hosted_probe, 'invoke', return_value=0):
            self.assertEqual(hosted_probe.main(), 1)
            server.assert_called_once()
        env = dict(os.environ)
        env.pop('FIXTURE_KEY', None)
        result = subprocess.run([sys.executable, *args], env=env, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b'empty or missing', result.stderr)

    @patch("builtins.print")
    def test_explicit_deployment_requires_the_exact_gateway_header(self, _print):
        args = [str(PROBE), "--endpoint", "http://127.0.0.1:1/v1", "--model", "auto",
                "--key-env", "FIXTURE_KEY", "--expect-deployment", "fixture-A"]
        for reported, expected in [(None, 1), ("fixture-B", 1), ("fixture-A, fixture-B", 1), ("fixture-A", 0)]:
            def reply(args, gate):
                gate.posts, gate.completed, gate.deployment_id = 1, True, reported
                return 0

            with self.subTest(reported=reported), patch.object(sys, "argv", args), \
                 patch.dict(os.environ, FIXTURE_KEY="fixture"), patch.object(hosted_probe, "HTTPServer"), \
                 patch.object(hosted_probe, "Thread"), patch.object(hosted_probe, "invoke", side_effect=reply):
                self.assertEqual(hosted_probe.main(), expected)
