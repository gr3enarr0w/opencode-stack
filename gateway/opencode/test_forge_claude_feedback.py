"""Isolated regressions for the opt-in remote Claude transport."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import claude_sdk
import personal_calibration as pc

KEY = "fixture-claude-sdk-credential"
EVENT = {"kind": "new_interaction", "question": "which format?", "evidence": "two formats"}
DECISION = json.dumps({"decision": "use first", "evidence": "approved dependency"})
REMOTE_COMMAND = [
    "/usr/bin/ssh", "-T",
    "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
    "-oConnectTimeout=8", "-oClearAllForwardings=yes",
    "forge", "~/.local/share/forge-auto/consult-stdin",
]


class ForgeClaudeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()
        self.root = self.home / ".config/rex"
        self.private = self.root / "gateway-private"
        self.private.mkdir(parents=True)
        self.marker = self.private / claude_sdk.REMOTE_MARKER_NAME
        self.key = self.private / claude_sdk.KEY_NAME

    def test_only_verified_forge_quota_triggers(self):
        import dispatch
        event = dict(type="error", error=dict(type="provider.quota", status=429,
                     message="quota", retryAfterMs=1000,
                     response={"body": '{"category": "insufficient_quota"}'}))
        with patch.object(pc, "ROOT", self.root):
            self.assertFalse(dispatch._account_recovery_event(event))
            self.write_marker()
            self.assertTrue(dispatch._account_recovery_event(event))
            for override in (dict(status=403), dict(type="provider.invalid-request"),
                             dict(response={"body": '{"category": "rate_limit_error"}'}),
                             dict(extra=True), dict(retryAfterMs=-1)):
                self.assertFalse(dispatch._account_recovery_event(dict(event,error=dict(event["error"],**override))))

    def write_marker(self, value="forge-v1", mode=0o600):
        self.reset_marker()
        if isinstance(value, bytes):
            self.marker.write_bytes(value)
        else:
            self.marker.write_text(value)
        self.marker.chmod(mode)

    def reset_marker(self):
        if self.marker.is_symlink() or self.marker.is_file():
            self.marker.unlink()
        elif self.marker.is_dir():
            self.marker.rmdir()

    def write_key(self, value=KEY, mode=0o600):
        self.key.write_text(value)
        self.key.chmod(mode)

    def completed(self, payload, *, returncode=0, stderr=""):
        if not isinstance(payload, str):
            payload = json.dumps(payload)
        return subprocess.CompletedProcess(["ssh"], returncode, payload, stderr)

    def run_remote(self, result, *, model, system, prompt, expect_error=False):
        run = Mock(return_value=result)
        with patch.object(pc, "ROOT", self.root), \
                patch.object(claude_sdk.subprocess, "run", run):
            if expect_error:
                with self.assertRaises(ValueError) as raised:
                    claude_sdk.request(model, system, prompt)
                return raised.exception, run
            value = claude_sdk.request(model, system, prompt)
            return value, run

    def test_absent_marker_preserves_local_defaults(self):
        with patch.object(pc, "ROOT", self.root):
            self.assertFalse(claude_sdk.key_present())
            self.write_key()
            self.assertTrue(claude_sdk.key_present())
            self.key.chmod(0o644)
            self.assertFalse(claude_sdk.key_present())
            self.write_key()
            self.key.unlink()

            preflight = Mock()
            with patch.object(claude_sdk, "_session_preflight", preflight):
                claude_sdk.preflight()
            preflight.assert_called_once_with()

            run = Mock()
            with patch.object(claude_sdk.subprocess, "run", run):
                with self.assertRaises(ValueError) as raised:
                    claude_sdk.consult("COMPLEX", EVENT)
            self.assertIn("claude-sdk-key", str(raised.exception))
            run.assert_not_called()

    def test_enabled_marker_routes_consult_and_request_without_local_state(self):
        for marker in ("forge-v1", "forge-v1\n"):
            for mode in (0o600, 0o400):
                self.write_marker(marker, mode)
                with patch.object(pc, "ROOT", self.root):
                    self.assertTrue(claude_sdk.key_present())
                    preflight = Mock()
                    with patch.object(claude_sdk, "_session_preflight", preflight):
                        claude_sdk.preflight()
                    preflight.assert_not_called()

                    run = Mock(return_value=self.completed({"text": DECISION}))
                    with patch.object(claude_sdk.subprocess, "run", run):
                        result = claude_sdk.consult("COMPLEX", EVENT)
                    self.assertEqual(result, DECISION)
                    run.assert_called_once()
                    args, kwargs = run.call_args
                    self.assertEqual(args, (REMOTE_COMMAND,))
                    self.assertEqual(kwargs["input"], json.dumps({
                        "model": "claude-sonnet-5-5",
                        "system": claude_sdk.SYSTEM_PROMPT,
                        "prompt": json.dumps({
                            "question": EVENT["question"],
                            "evidence": EVENT["evidence"],
                        }, ensure_ascii=False, separators=(",", ":")),
                    }, ensure_ascii=False, separators=(",", ":")))
                    self.assertEqual(kwargs["timeout"], 130)
                    self.assertTrue(kwargs["text"])
                    self.assertTrue(kwargs["capture_output"])
                    self.assertIs(kwargs.get("shell"), False)
                    self.assertNotIn(EVENT["question"], " ".join(args[0]))

                    run = Mock(return_value=self.completed({"text": DECISION}))
                    with patch.object(claude_sdk.subprocess, "run", run):
                        result = claude_sdk.consult("REASONING", EVENT)
                    self.assertEqual(result, DECISION)
                    payload = json.loads(run.call_args.kwargs["input"])
                    self.assertEqual(payload["model"], "claude-opus-5-5")

                    raw = "{\"checks\":[{\"status\":\"passed\"}]}"
                    run = Mock(return_value=self.completed({"text": raw}))
                    with patch.object(claude_sdk.subprocess, "run", run):
                        result = claude_sdk.request(
                            "claude-sonnet-5-5", "review system", "review prompt")
                    self.assertEqual(result, raw)
                    payload = json.loads(run.call_args.kwargs["input"])
                    self.assertEqual(payload, {
                        "model": "claude-sonnet-5-5",
                        "system": "review system",
                        "prompt": "review prompt",
                    })

    def test_remote_parse_uses_finalize_and_rejects_empty_text(self):
        self.write_marker()
        with patch.object(pc, "ROOT", self.root):
            run = Mock(return_value=self.completed(
                {"text": json.dumps({"decision": "only"})}))
            with patch.object(claude_sdk.subprocess, "run", run):
                with self.assertRaises(ValueError) as raised:
                    claude_sdk.consult("COMPLEX", EVENT)
            self.assertIn("invalid decision JSON", str(raised.exception))
            self.assertEqual(run.call_count, 1)

            for text in ("", "  \n"):
                run = Mock(return_value=self.completed({"text": text}))
                with patch.object(claude_sdk.subprocess, "run", run):
                    with self.assertRaises(ValueError) as raised:
                        claude_sdk.consult("COMPLEX", EVENT)
                self.assertIn("no decision", str(raised.exception))
                self.assertEqual(run.call_count, 1)

    def test_invalid_marker_fails_closed_instead_of_using_local_fallback(self):
        self.write_key()

        def invalid_cases():
            yield "empty", lambda: self.write_marker("")
            yield "bad version", lambda: self.write_marker("forge-v2")
            yield "extra newline", lambda: self.write_marker("forge-v1\n\n")
            yield "carriage return", lambda: self.write_marker("forge-v1\r\n")
            yield "leading space", lambda: self.write_marker(" forge-v1")
            yield "invalid bytes", lambda: self.write_marker(b"\xff")
            yield "group readable", lambda: self.write_marker(mode=0o640)
            yield "world readable", lambda: self.write_marker(mode=0o644)

            def make_directory():
                self.reset_marker()
                self.marker.mkdir()
            yield "directory", make_directory

            def make_symlink():
                self.reset_marker()
                target = self.private / "marker-target"
                target.write_text("forge-v1")
                target.chmod(0o600)
                self.marker.symlink_to(target)
            yield "symlink", make_symlink

        for label, setup in invalid_cases():
            with self.subTest(case=label):
                setup()
                with patch.object(pc, "ROOT", self.root):
                    self.assertFalse(claude_sdk.key_present())
                    preflight = Mock()
                    with patch.object(claude_sdk, "_session_preflight", preflight):
                        claude_sdk.preflight()
                    preflight.assert_not_called()
                    run = Mock()
                    with patch.object(claude_sdk.subprocess, "run", run):
                        with self.assertRaises(ValueError) as raised:
                            claude_sdk.consult("COMPLEX", EVENT)
                    self.assertIn("forge-claude.enabled", str(raised.exception))
                    run.assert_not_called()

    def test_marker_owned_by_another_user_is_rejected(self):
        self.write_marker()
        self.write_key()
        with patch.object(pc, "ROOT", self.root), \
                patch.object(claude_sdk.os, "getuid", return_value=os.getuid() + 1):
            self.assertFalse(claude_sdk.key_present())
            preflight = Mock()
            with patch.object(claude_sdk, "_session_preflight", preflight):
                claude_sdk.preflight()
            preflight.assert_not_called()
            run = Mock()
            with patch.object(claude_sdk.subprocess, "run", run):
                with self.assertRaises(ValueError) as raised:
                    claude_sdk.consult("COMPLEX", EVENT)
            self.assertIn("forge-claude.enabled", str(raised.exception))
            run.assert_not_called()

    def test_remote_failures_fail_closed_without_leaking_inputs_or_output(self):
        self.write_marker()
        secret_prompt = "SENTINEL_PRIVATE_PROMPT"
        secret_system = "SENTINEL_PRIVATE_SYSTEM"

        def fail(error=None, result=None):
            run = Mock(side_effect=error) if error is not None else Mock(return_value=result)
            with patch.object(pc, "ROOT", self.root), \
                    patch.object(claude_sdk.subprocess, "run", run):
                with self.assertRaises(ValueError) as raised:
                    claude_sdk.request(
                        "claude-sonnet-5-5", secret_system, secret_prompt)
            text = str(raised.exception)
            for leaked in (
                    secret_prompt, secret_system, "SENTINEL_RAW", "SENTINEL_STDERR",
                    "SENTINEL_OS_ERROR", "claude-sdk-key", "auth login"):
                self.assertNotIn(leaked, text)
            self.assertEqual(run.call_count, 1)
            return text

        self.assertIn("timeout", fail(error=subprocess.TimeoutExpired(["ssh"], 130)))
        self.assertIn("transport", fail(error=OSError("SENTINEL_OS_ERROR")))
        self.assertIn("transport", fail(error=subprocess.SubprocessError("SENTINEL_RAW")))
        self.assertIn("remote", fail(result=self.completed(
            {"text": DECISION}, returncode=1, stderr="SENTINEL_STDERR SENTINEL_RAW")))
        for payload in (
                "SENTINEL_RAW", "[]", "{}", "{\"text\": 1}",
                "{\"text\": \"ok\", \"extra\": \"SENTINEL_RAW\"}"):
            self.assertIn("invalid output", fail(result=self.completed(payload)))

    def test_remote_model_is_restricted_before_transport(self):
        self.write_marker()
        run = Mock()
        with patch.object(pc, "ROOT", self.root), \
                patch.object(claude_sdk.subprocess, "run", run):
            with self.assertRaises(ValueError) as raised:
                claude_sdk._run(
                    "claude-haiku-5-5", "system", "prompt", "empty", finalize=None)
        self.assertEqual(str(raised.exception), "Unsupported model for Claude fallback")
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
