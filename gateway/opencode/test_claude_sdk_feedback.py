"""Regressions for the native Claude SDK consultation fallback."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import fcntl
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import claude_sdk
import dispatch
import personal_calibration as pc

KEY = "fixture-claude-sdk-credential"
EMAIL = "fixture-student@uchicago.edu"
OTHER_EMAIL = "other-fixture-student@uchicago.edu"
CONFIGURED_EMAIL = "Developer@Example.ORG"
PERSONAL_EMAIL = "developer@example.org"
OTHER_PERSONAL_EMAIL = "other-developer@example.net"
EVENT = {"kind": "new_interaction", "question": "which format?", "evidence": "two formats"}
ITEM = {
    "id": "a1", "objective": "finish task", "reads": ["src.py"], "writes": ["out.py"],
    "depends_on": [], "decisions": ["seed decision"], "evidence": ["seed evidence"],
}
DECISION = json.dumps({"decision": "use first", "evidence": "approved dependency"})


def step_start():
    return {"type": "step_start", "timestamp": 1, "part": {"type": "step-start"}}


def recovery_event(*, status=424, provider_type="provider.invalid-request",
                   body=None, message="human text"):
    if body is None:
        body = json.dumps({"error": {"type": "account_recovery_required", "code": "424"}})
    return {"type": "error", "error": {
        "type": provider_type, "status": status, "message": message,
        "response": {"body": body},
    }}


def text_event(text="partial"):
    return {"type": "text", "timestamp": 1, "part": {"type": "text", "text": text}}


def tool_event(path="src.py"):
    return {"type": "tool_use", "timestamp": 1, "part": {
        "tool": "read", "state": {"status": "completed", "input": {"path": path}},
    }}


class FakeNative:
    def __init__(self, *, result=DECISION, delay=0.0):
        self.auth = {"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL}
        self.result = result
        self.delay = delay
        self.model_usage = None
        self.returncode = 0
        self.is_error = False
        self.permission_denials = []
        self.stop_reason = "end_turn"
        self.raw_stdout = None
        self.stderr = ""
        self.on_request = None
        self.on_status = None
        self.raise_request = None
        self.side_effect = False
        self.status_envs = []
        self.request_envs = []
        self.request_args = []
        self.inputs = []
        self.cwds = []
        self.calls = []
        self.status_calls = 0
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def __call__(self, args, **kwargs):
        if list(args[1:]) == ["auth", "status"]:
            with self.lock:
                self.status_envs.append(dict(kwargs.get("env") or {}))
                self.status_calls += 1
            if self.on_status:
                self.on_status()
            data = self.auth
            if data.get("loggedIn") is False:
                data = {**data, "authMethod": "none"}
                return subprocess.CompletedProcess(args, 1, json.dumps(data), "")
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")
        model = args[args.index("--model") + 1]
        with self.lock:
            self.request_envs.append(dict(kwargs.get("env") or {}))
            self.request_args.append(list(args))
            self.inputs.append(kwargs.get("input"))
            self.cwds.append(kwargs.get("cwd"))
            self.calls.append(model)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            index = len(self.calls)
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.on_request:
                self.on_request(model, index)
            if self.raise_request is not None:
                raise self.raise_request
            if self.side_effect:
                Path(kwargs["cwd"], "side-effect.txt").write_text("unexpected")
            if self.raw_stdout is not None:
                return subprocess.CompletedProcess(args, self.returncode, self.raw_stdout, self.stderr)
            usage_model = self.model_usage or model
            data = {
                "result": self.result, "stop_reason": self.stop_reason, "is_error": self.is_error,
                "modelUsage": {usage_model: {"inputTokens": 1, "outputTokens": 1}},
                "permission_denials": self.permission_denials,
            }
            return subprocess.CompletedProcess(args, self.returncode, json.dumps(data), self.stderr)
        finally:
            with self.lock:
                self.active -= 1


class ClaudeSdkFallbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.home = base / "home"
        self.home.mkdir()
        self.root = self.home / ".config/rex"
        self.private = self.root / "gateway-private"
        self.private.mkdir(parents=True)
        self.key_path = self.private / "claude-sdk-key"
        self.key_path.write_text(KEY)
        self.key_path.chmod(0o600)
        self.binary = self.home / ".local/bin/claude"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text("#!/bin/sh\nexit 99\n")
        self.binary.chmod(0o755)

    def consult(self, fake, *, tier="COMPLEX", event=None, models=None, key=KEY,
                root=None, extra_env=None, preflight=None):
        event = EVENT if event is None else event
        if models is None:
            models = set(claude_sdk.MODELS.values())
        seen_keys = []

        def model_ids(value):
            seen_keys.append(value)
            if isinstance(models, Exception):
                raise models
            return models

        env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}
        if extra_env:
            env.update(extra_env)
        patches = [
            patch.object(pc, "ROOT", self.root if root is None else root),
            patch.dict(os.environ, env, clear=True),
            patch.object(pc, "model_ids", side_effect=model_ids),
            patch.object(pc.subprocess, "run", side_effect=fake),
        ]
        if preflight is not None:
            patches.append(patch.object(claude_sdk, "_session_preflight", preflight))
        with patches[0], patches[1], patches[2], patches[3]:
            if preflight is not None:
                with patches[4]:
                    result = claude_sdk.consult(tier, event)
            else:
                result = claude_sdk.consult(tier, event)
        return result, seen_keys

    def request(self, fake, *, model="claude-sonnet-5-5", system="review system",
                prompt="review prompt", models=None, extra_env=None):
        if models is None:
            models = set(claude_sdk.MODELS.values())
        seen_keys = []

        def model_ids(value):
            seen_keys.append(value)
            if isinstance(models, Exception):
                raise models
            return models

        env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}
        if extra_env:
            env.update(extra_env)
        with patch.object(pc, "ROOT", self.root), \
                patch.dict(os.environ, env, clear=True), \
                patch.object(pc, "model_ids", side_effect=model_ids), \
                patch.object(pc.subprocess, "run", side_effect=fake):
            result = claude_sdk.request(model, system, prompt)
        return result, seen_keys

    def assert_safe(self, error, *secrets):
        text = str(error)
        for secret in (*secrets, KEY):
            self.assertNotIn(secret, text)
        return text

    def test_complex_and_reasoning_use_expected_models_flags_and_clean_environment(self):
        for tier, model in (("COMPLEX", "claude-sonnet-5-5"),
                            ("REASONING", "claude-opus-5-5")):
            fake = FakeNative()
            sentinel_env = {
                "ANTHROPIC_API_KEY": "SENTINEL_API_KEY",
                "ANTHROPIC_AUTH_TOKEN": "SENTINEL_AUTH_TOKEN",
                "ANTHROPIC_BASE_URL": "http://127.0.0.1:1/override",
                "ANTHROPIC_CUSTOM_HEADERS": "SENTINEL_HEADERS",
                "CLAUDE_CODE_OAUTH_TOKEN": "SENTINEL_OAUTH",
                "CLAUDE_CONFIG_DIR": str(self.home / "untrusted-claude-config"),
                "CLAUDE_CODE_USE_BEDROCK": "1",
                "OPENCODE_GATEWAY_KEY": "SENTINEL_GATEWAY_KEY",
                "LITELLM_MASTER_KEY": "SENTINEL_MASTER_KEY",
                "SERVICE_PASS": "SENTINEL_SERVICE_PASS",
                "PWD": str(self.home / "repository"),
                "OLDPWD": str(self.home / "repository"),
            }
            result, keys = self.consult(fake, tier=tier, extra_env=sentinel_env)
            self.assertEqual(result, DECISION)
            self.assertEqual(keys, [KEY])
            self.assertEqual(fake.calls, [model])
            self.assertEqual(fake.status_calls, 2)
            args = fake.request_args[0]
            self.assertEqual(args[0], str(self.binary))
            self.assertEqual(args[1], "-p")
            self.assertIn("--no-session-persistence", args)
            self.assertIn("--strict-mcp-config", args)
            self.assertIn("--disable-slash-commands", args)
            self.assertEqual(args[args.index("--setting-sources") + 1], "")
            self.assertNotIn("empty", args)
            self.assertEqual(args[args.index("--system-prompt") + 1], claude_sdk.SYSTEM_PROMPT)
            self.assertEqual(args[args.index("--tools") + 1], "")
            self.assertEqual(args[args.index("--output-format") + 1], "json")
            self.assertEqual(args[args.index("--model") + 1], model)
            self.assertNotIn("--effort", args)
            self.assertLessEqual(len(claude_sdk.SYSTEM_PROMPT), 1024)
            self.assertIn("JSON", claude_sdk.SYSTEM_PROMPT)
            self.assertNotIn(EVENT["question"], " ".join(args))
            self.assertNotIn("seed decision", " ".join(args))
            prompt = fake.inputs[0]
            self.assertEqual(json.loads(prompt), {
                "question": EVENT["question"], "evidence": EVENT["evidence"],
            })
            for private in ("finish task", "src.py", "seed decision", "seed evidence"):
                self.assertNotIn(private, prompt)
            cwd = Path(fake.cwds[0])
            self.assertTrue(cwd.name.startswith("claude-sdk-consult-"))
            self.assertEqual(cwd.parent, Path(tempfile.gettempdir()))
            for env in (fake.request_envs[0], fake.status_envs[0], fake.status_envs[1]):
                for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                             "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR",
                             "CLAUDE_CODE_USE_BEDROCK", "OPENCODE_GATEWAY_KEY",
                             "LITELLM_MASTER_KEY", "SERVICE_PASS", "PWD", "OLDPWD"):
                    self.assertNotIn(name, env)
                self.assertFalse(
                    any("SENTINEL" in str(name) or "SENTINEL" in str(value)
                        for name, value in env.items()),
                    "Native environment included a disallowed sentinel",
                )
            for env in (fake.status_envs[0], fake.status_envs[1]):
                self.assertFalse(
                    any(KEY in str(value) for value in env.values()),
                    "Native auth environment included the fallback credential",
                )
            request_env = fake.request_envs[0]
            self.assertEqual(request_env["ANTHROPIC_BASE_URL"], pc.URL)
            self.assertEqual(request_env["ANTHROPIC_CUSTOM_HEADERS"],
                             "x-litellm-api-key: Bearer " + KEY)
            self.assertEqual(request_env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")
            self.assertEqual(request_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
            self.assertNotIn("ANTHROPIC_BASE_URL", fake.status_envs[0])
            self.assertNotIn("ANTHROPIC_CUSTOM_HEADERS", fake.status_envs[0])

    def test_key_presence_check_is_private_and_safe(self):
        with patch.object(pc, "ROOT", self.root), \
                patch.object(pc, "private_file", wraps=pc.private_file):
            self.assertTrue(claude_sdk.key_present())
            self.key_path.chmod(0o644)
            self.assertFalse(claude_sdk.key_present())
            self.key_path.chmod(0o600)
            self.key_path.write_text("")
            self.assertFalse(claude_sdk.key_present())
            self.key_path.unlink()
            self.assertFalse(claude_sdk.key_present())

    def test_scope_is_exact_and_key_gateway_failures_are_classified_safely(self):
        fake = FakeNative()
        with self.assertRaises(ValueError) as raised:
            self.consult(fake, models={"claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"})
        self.assertIn("approved Claude models", str(raised.exception))
        self.assert_safe(raised.exception)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.status_calls, 0)
        with self.assertRaises(ValueError):
            self.consult(fake, models={"claude-sonnet-5-5"})
        with self.assertRaises(ValueError) as raised:
            self.consult(fake, models=RuntimeError("SENTINEL_SCOPE_ERROR"))
        self.assert_safe(raised.exception, "SENTINEL_SCOPE_ERROR")
        for code, outcome in ((401, "gateway_auth"), (403, "model_access"),
                              (503, "service_outage"), (418, "gateway_http_error")):
            error = HTTPError(pc.URL + "/v1/models", code, "SENTINEL_HTTP_ERROR",
                              {}, BytesIO(b"SENTINEL_BODY"))
            with self.assertRaises(ValueError) as raised:
                self.consult(fake, models=error)
            text = self.assert_safe(raised.exception, "SENTINEL_HTTP_ERROR", "SENTINEL_BODY")
            self.assertIn(outcome, text)
            self.assertNotIn("auth login", text)
            self.assertNotIn("auth status", text)
        with self.assertRaises(ValueError) as raised:
            self.consult(fake, models=URLError("SENTINEL_URL_ERROR"))
        text = self.assert_safe(raised.exception, "SENTINEL_URL_ERROR")
        self.assertIn("service_outage", text)
        self.assertNotIn("auth login", text)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.status_calls, 0)
        self.key_path.unlink()
        with self.assertRaises(ValueError) as raised:
            self.consult(fake)
        self.assertIn("claude-sdk-key", str(raised.exception))
        self.assert_safe(raised.exception)
        self.key_path.write_text(KEY)
        self.key_path.chmod(0o644)
        with self.assertRaises(ValueError) as raised:
            self.consult(fake)
        self.assert_safe(raised.exception)
        self.assertEqual(fake.calls, [])

    def test_only_trusted_home_binary_is_used(self):
        fake = FakeNative()
        self.binary.unlink()
        other = self.home / "bin/claude"
        other.parent.mkdir()
        other.write_text("#!/bin/sh\n")
        other.chmod(0o755)
        with self.assertRaises(ValueError) as raised:
            self.consult(fake, extra_env={"PATH": str(other.parent) + ":" + os.environ["PATH"]})
        self.assertIn("~/.local/bin/claude", str(raised.exception))
        self.assertNotIn("auth login", str(raised.exception))
        self.assert_safe(raised.exception)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.status_calls, 0)
        self.binary.write_text("#!/bin/sh\n")
        self.binary.chmod(0o644)
        with self.assertRaises(ValueError) as raised:
            self.consult(fake)
        self.assertNotIn("auth login", str(raised.exception))
        self.assert_safe(raised.exception)

    def test_native_login_failures_include_safe_actionable_guidance_and_preflight(self):
        for auth in (
            {"loggedIn": False, "authMethod": "none"},
            {"loggedIn": True, "authMethod": "claude.ai", "email": "outside-fixture@example.invalid"},
            {"loggedIn": True, "authMethod": "apiKey"},
        ):
            fake = FakeNative()
            fake.auth = auth
            preflight = Mock()
            with self.assertRaises(ValueError) as raised:
                self.consult(fake, preflight=preflight)
            text = self.assert_safe(raised.exception, EMAIL, "outside-fixture@example.invalid")
            self.assertIn("auth login --claudeai", text)
            self.assertIn("auth status", text)
            self.assertEqual(preflight.call_count, 1)
            self.assertEqual(fake.calls, [])
            self.assertNotIn("SENTINEL", text)

    def test_identity_is_verified_after_request_and_inside_fixed_lock(self):
        for state_change in ("account", "logout"):
            fake = FakeNative()
            events = []
            preflight = Mock()

            def change(model, index):
                if state_change == "account":
                    fake.auth = {**fake.auth, "email": OTHER_EMAIL}
                else:
                    fake.auth = {"loggedIn": False, "authMethod": "none"}

            fake.on_request = change
            fake.on_status = lambda: events.append("auth")
            real_flock = claude_sdk.fcntl.flock

            def tracked(fd, operation):
                real_flock(fd, operation)
                if operation == fcntl.LOCK_EX:
                    events.append("lock")
                elif operation == fcntl.LOCK_UN:
                    events.append("unlock")

            with patch.object(claude_sdk.fcntl, "flock", side_effect=tracked):
                with self.assertRaises(ValueError) as raised:
                    self.consult(fake, preflight=preflight)
            text = self.assert_safe(raised.exception, EMAIL, OTHER_EMAIL)
            self.assertIn("auth login --claudeai", text)
            self.assertEqual(fake.calls, ["claude-sonnet-5-5"])
            self.assertEqual(fake.status_calls, 2)
            self.assertEqual(preflight.call_count, 1)
            self.assertEqual(events, ["lock", "auth", "auth", "unlock"])

        fake = FakeNative()
        events = []
        fake.on_request = lambda model, index: events.append("request")
        fake.on_status = lambda: events.append("auth")
        real_flock = claude_sdk.fcntl.flock

        def tracked(fd, operation):
            real_flock(fd, operation)
            if operation == fcntl.LOCK_EX:
                events.append("lock")
            elif operation == fcntl.LOCK_UN:
                events.append("unlock")

        with patch.object(claude_sdk.fcntl, "flock", side_effect=tracked):
            result, _ = self.consult(fake)
        self.assertEqual(result, DECISION)
        self.assertEqual(events, ["lock", "auth", "request", "auth", "unlock"])
        names = sorted(path.name for path in self.private.iterdir())
        self.assertEqual(names, ["claude-sdk-key", "claude-sdk.lock"])
        lock_text = (self.private / "claude-sdk.lock").read_text()
        self.assertNotIn(EMAIL, lock_text)
        self.assertNotIn(KEY, lock_text)

    def test_native_errors_are_classified_safely_without_login_guidance(self):
        prompt_secret = "SENTINEL_PROMPT_SECRET"
        event = {"kind": "new_interaction", "question": prompt_secret, "evidence": "proof"}
        cases = [
            (dict(returncode=1, stderr="invalid api key SENTINEL_RAW_STDERR"), "gateway_auth"),
            (dict(is_error=True, result="rate limit SENTINEL_RAW_RESULT"), "service_outage"),
            (dict(returncode=1, stderr="model not found SENTINEL_RAW_STDERR"), "model_access"),
            (dict(returncode=1, stderr="syntax SENTINEL_RAW_STDERR"), "claude_client_error"),
        ]
        for changes, outcome in cases:
            fake = FakeNative()
            for name, value in changes.items():
                setattr(fake, name, value)
            with self.subTest(changes=changes), self.assertRaises(ValueError) as raised:
                self.consult(fake, event=event)
            text = self.assert_safe(raised.exception, prompt_secret, "SENTINEL_RAW")
            self.assertIn(outcome, text)
            self.assertNotIn("auth login", text)
            self.assertNotIn("auth status", text)
            self.assertEqual(fake.calls, ["claude-sonnet-5-5"])
            self.assertEqual(fake.status_calls, 2)

    def test_invalid_native_output_and_side_effects_fail_closed_without_guidance(self):
        prompt_secret = "SENTINEL_PROMPT_SECRET"
        event = {"kind": "new_interaction", "question": prompt_secret, "evidence": "proof"}
        cases = [
            dict(model_usage="claude-haiku-5-5"),
            dict(stop_reason="max_tokens"),
            dict(stop_reason=None),
            dict(result="not json SENTINEL_RAW_RESULT"),
            dict(result=json.dumps({"decision": "only"})),
            dict(result=json.dumps({"decision": "", "evidence": "x"})),
            dict(permission_denials=[{"tool": "shell"}]),
            dict(raw_stdout="SENTINEL_RAW_STDOUT"),
            dict(raw_stdout="SENTINEL_RAW_STDOUT", returncode=1),
            dict(side_effect=True),
        ]
        for case in cases:
            fake = FakeNative()
            for name, value in case.items():
                setattr(fake, name, value)
            with self.subTest(case=case), self.assertRaises(ValueError) as raised:
                self.consult(fake, event=event)
            text = self.assert_safe(raised.exception, prompt_secret, "SENTINEL_RAW")
            self.assertNotIn("auth login", text)
            self.assertNotIn("auth status", text)
            self.assertEqual(fake.calls, ["claude-sonnet-5-5"])
            self.assertEqual(fake.status_calls, 2)

    def test_timeouts_and_start_errors_fail_closed_without_login_guidance(self):
        for error, outcome in (
            (subprocess.TimeoutExpired(["claude"], 1), "service_outage"),
            (OSError("SENTINEL_START_ERROR"), "claude_client_error"),
        ):
            fake = FakeNative()
            fake.raise_request = error
            with self.assertRaises(ValueError) as raised:
                self.consult(fake)
            text = self.assert_safe(raised.exception, "SENTINEL_START_ERROR")
            self.assertIn(outcome, text)
            self.assertNotIn("auth login", text)
            self.assertNotIn("auth status", text)
            self.assertEqual(fake.status_calls, 2)

    def test_lock_failures_fail_closed_without_login_guidance(self):
        fake = FakeNative()
        lock = self.private / claude_sdk.LOCK_NAME
        lock.symlink_to(self.private / "elsewhere")
        with self.assertRaises(ValueError) as raised:
            self.consult(fake)
        text = self.assert_safe(raised.exception)
        self.assertIn("lock", text)
        self.assertNotIn("auth login", text)
        self.assertNotIn("auth status", text)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.status_calls, 0)
        lock.unlink()
        with patch.object(claude_sdk.fcntl, "flock", side_effect=OSError("SENTINEL_LOCK")):
            with self.assertRaises(ValueError) as raised:
                self.consult(fake)
        text = self.assert_safe(raised.exception, "SENTINEL_LOCK")
        self.assertIn("serialize", text)
        self.assertNotIn("auth login", text)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.status_calls, 0)

    def test_oversized_or_invalid_planning_input_is_rejected_before_native_use(self):
        fake = FakeNative()
        with self.assertRaises(ValueError):
            self.consult(fake, tier="SIMPLE")
        self.assertEqual(fake.calls, [])
        with self.assertRaises(ValueError):
            self.consult(fake, event={"kind": "new_interaction", "question": "x" * 5000,
                                      "evidence": "proof"})
        self.assertEqual(fake.calls, [])
        with self.assertRaises(ValueError):
            self.consult(fake, event={"kind": "new_interaction", "question": "",
                                      "evidence": "proof"})
        self.assertEqual(fake.calls, [])
        with self.assertRaises(ValueError):
            self.consult(fake, event={"kind": "new_interaction", "question": "x",
                                      "evidence": "\\" * 5000})
        self.assertEqual(fake.calls, [])

    def test_serial_per_account_across_concurrent_callers_with_one_lock(self):
        fake = FakeNative(delay=0.15)
        event = {"kind": "new_interaction", "question": "which format?",
                 "evidence": "two formats"}
        with patch.object(pc, "ROOT", self.root), \
                patch.dict(os.environ, {"HOME": str(self.home), "PATH": os.environ["PATH"]},
                           clear=True), \
                patch.object(pc, "model_ids", return_value=set(claude_sdk.MODELS.values())), \
                patch.object(pc.subprocess, "run", side_effect=fake):
            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(lambda _: claude_sdk.consult("COMPLEX", event), range(3)))
        self.assertEqual(results, [DECISION] * 3)
        self.assertEqual(fake.calls, ["claude-sonnet-5-5"] * 3)
        self.assertEqual(fake.max_active, 1)
        self.assertEqual(fake.status_calls, 6)
        self.assertEqual(sorted(path.name for path in self.private.iterdir()),
                         ["claude-sdk-key", "claude-sdk.lock"])

    def test_request_uses_exact_flags_clean_environment_and_stdin_for_planning_and_review(self):
        cases = (
            (
                "claude-sonnet-5-5",
                "Role: plan-readonly. Return only raw JSON containing an assignments list.",
                json.dumps({"role": "plan-readonly", "request": "build feature",
                            "approved_paths": ["src.py", "out.py"]}),
                '{"assignments":[{"id":"a1"}]}',
            ),
            (
                "claude-opus-5-5",
                "Role: stack-reviewer. Return evidence only.",
                json.dumps({"paths": ["src.py"], "criteria": {"0": "result is correct"}}),
                '{"checks":[{"index":0,"status":"passed","observation":"verified"}]}',
            ),
        )
        sentinel_env = {
            "ANTHROPIC_API_KEY": "SENTINEL_API_KEY",
            "ANTHROPIC_AUTH_TOKEN": "SENTINEL_AUTH_TOKEN",
            "OPENCODE_GATEWAY_KEY": "SENTINEL_GATEWAY_KEY",
            "LITELLM_MASTER_KEY": "SENTINEL_MASTER_KEY",
            "CLAUDE_CONFIG_DIR": str(self.home / "untrusted-claude-config"),
            "PWD": str(self.home / "repository"),
        }
        for model, system, prompt, raw in cases:
            fake = FakeNative(result=raw)
            result, keys = self.request(
                fake, model=model, system=system, prompt=prompt, extra_env=sentinel_env,
            )
            self.assertEqual(result, raw)
            self.assertEqual(keys, [KEY])
            self.assertEqual(fake.calls, [model])
            self.assertEqual(fake.status_calls, 2)
            args = fake.request_args[0]
            self.assertEqual(args, [
                str(self.binary), "-p", "--no-session-persistence",
                "--strict-mcp-config", "--disable-slash-commands",
                "--setting-sources", "", "--system-prompt", system,
                "--tools", "", "--output-format", "json", "--model", model,
            ])
            self.assertEqual(fake.inputs[0], prompt)
            self.assertNotIn(prompt, " ".join(args))
            cwd = Path(fake.cwds[0])
            self.assertEqual(cwd.parent, Path(tempfile.gettempdir()))
            for env in (fake.request_envs[0], fake.status_envs[0], fake.status_envs[1]):
                self.assertFalse(any("SENTINEL" in str(item) or "SENTINEL" in str(value)
                                     for item, value in env.items()))
            request_env = fake.request_envs[0]
            self.assertEqual(request_env["ANTHROPIC_BASE_URL"], pc.URL)
            self.assertEqual(request_env["ANTHROPIC_CUSTOM_HEADERS"],
                             "x-litellm-api-key: Bearer " + KEY)
            self.assertEqual(request_env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")
            self.assertEqual(request_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
            for status_env in (fake.status_envs[0], fake.status_envs[1]):
                self.assertNotIn(KEY, " ".join(str(value) for value in status_env.values()))

    def test_request_auth_fails_closed_before_call_and_after_account_change(self):
        for auth in (
            {"loggedIn": False, "authMethod": "none"},
            {"loggedIn": True, "authMethod": "claude.ai", "email": "outside-fixture@example.invalid"},
            {"loggedIn": True, "authMethod": "apiKey"},
        ):
            fake = FakeNative()
            fake.auth = auth
            preflight = Mock()
            with patch.object(claude_sdk, "_session_preflight", preflight):
                with self.assertRaises(ValueError) as raised:
                    self.request(fake)
            text = self.assert_safe(raised.exception, EMAIL, "outside-fixture@example.invalid")
            self.assertIn("auth login --claudeai", text)
            self.assertEqual(preflight.call_count, 1)
            self.assertEqual(fake.calls, [])

        fake = FakeNative()
        preflight = Mock()
        fake.on_request = lambda model, index: setattr(
            fake, "auth", {"loggedIn": True, "authMethod": "claude.ai", "email": OTHER_EMAIL})
        with patch.object(claude_sdk, "_session_preflight", preflight):
            with self.assertRaises(ValueError) as raised:
                self.request(fake)
        text = self.assert_safe(raised.exception, EMAIL, OTHER_EMAIL)
        self.assertIn("auth login --claudeai", text)
        self.assertEqual(preflight.call_count, 1)
        self.assertEqual(fake.calls, ["claude-sonnet-5-5"])
        self.assertEqual(fake.status_calls, 2)

    def test_request_rejects_wrong_model_and_unapproved_scope_before_any_call(self):
        fake = FakeNative()
        for model in ("claude-haiku-5-5", "other", "", None, ["claude-sonnet-5-5"]):
            with self.subTest(model=model), self.assertRaises(ValueError) as raised:
                self.request(fake, model=model)
            self.assertEqual(str(raised.exception), "Unsupported model for Claude fallback")
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.status_calls, 0)
        seen = []
        with patch.object(pc, "model_ids", side_effect=lambda key: seen.append(key)):
            with self.assertRaises(ValueError):
                claude_sdk.request("claude-haiku-5-5", "system", "prompt")
        self.assertEqual(seen, [])

        with self.assertRaises(ValueError) as raised:
            self.request(fake, models={"claude-sonnet-5-5"})
        self.assertIn("approved Claude models", str(raised.exception))
        self.assert_safe(raised.exception)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.status_calls, 0)

        fake = FakeNative()
        fake.model_usage = "claude-haiku-5-5"
        with self.assertRaises(ValueError) as raised:
            self.request(fake)
        self.assertIn("unexpected model", str(raised.exception))
        self.assertEqual(fake.calls, ["claude-sonnet-5-5"])
        self.assertEqual(fake.status_calls, 2)

    def test_request_validates_bounded_nonempty_system_and_prompt_before_native_use(self):
        fake = FakeNative()
        cases = (
            ("", "prompt"), ("   ", "prompt"), ("s" * 8193, "prompt"), (None, "prompt"),
            ("system", ""), ("system", " \n "), ("system", "x" * 131073),
            ("system", "é" * 65537), ("system", None),
        )
        for system, prompt in cases:
            with self.subTest(system=system, prompt=prompt), self.assertRaises(ValueError):
                self.request(fake, system=system, prompt=prompt)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.status_calls, 0)
        accepted = FakeNative(result="raw response")
        result, _ = self.request(
            accepted, system="s" * claude_sdk.MAX_SYSTEM,
            prompt="é" * (claude_sdk.MAX_REQUEST_PROMPT // 2),
        )
        self.assertEqual(result, "raw response")
        self.assertEqual(accepted.inputs[0], "é" * (claude_sdk.MAX_REQUEST_PROMPT // 2))

    def test_request_fails_closed_on_invalid_completion_permissions_and_side_effects(self):
        for case in (
            dict(stop_reason="max_tokens"), dict(permission_denials=[{"tool": "shell"}]),
            dict(model_usage="claude-haiku-5-5"), dict(result="   "),
            dict(raw_stdout="not json"), dict(side_effect=True),
        ):
            fake = FakeNative(result="raw response")
            for name, value in case.items():
                setattr(fake, name, value)
            with self.subTest(case=case), self.assertRaises(ValueError) as raised:
                self.request(fake)
            self.assert_safe(raised.exception)
            self.assertEqual(fake.calls, ["claude-sonnet-5-5"])
            self.assertEqual(fake.status_calls, 2)

    def test_configured_account_allows_exact_non_school_email_without_leaking_or_storing(self):
        account = self.private / claude_sdk.ACCOUNT_NAME
        account.write_text(CONFIGURED_EMAIL + "\n")
        account.chmod(0o600)
        fake = FakeNative(result="planning output")
        fake.auth = {"loggedIn": True, "authMethod": "claude.ai", "email": PERSONAL_EMAIL}
        result, keys = self.request(fake, system="planning system", prompt="planning prompt")
        self.assertEqual(result, "planning output")
        self.assertEqual(keys, [KEY])
        self.assertEqual(fake.calls, ["claude-sonnet-5-5"])
        self.assertEqual(fake.status_calls, 2)
        emitted = " ".join(fake.request_args[0]) + " " + str(fake.inputs[0])
        emitted += " ".join(
            str(value)
            for env in (*fake.request_envs, *fake.status_envs)
            for value in env.values()
        )
        for address in (CONFIGURED_EMAIL, PERSONAL_EMAIL):
            self.assertNotIn(address.lower(), emitted.lower())
        self.assertEqual(sorted(path.name for path in self.private.iterdir()), [
            "claude-sdk-account", "claude-sdk-key", "claude-sdk.lock",
        ])
        for path in self.private.iterdir():
            if path.name != claude_sdk.ACCOUNT_NAME:
                self.assertNotIn(PERSONAL_EMAIL.lower(), path.read_text().lower())
        self.assertEqual(account.read_text(), CONFIGURED_EMAIL + "\n")

        fake = FakeNative()
        fake.auth = {"loggedIn": True, "authMethod": "claude.ai", "email": CONFIGURED_EMAIL}
        consult_result, _ = self.consult(fake)
        self.assertEqual(consult_result, DECISION)

    def test_configured_account_rejects_wrong_account_with_neutral_guidance_and_no_leak(self):
        account = self.private / claude_sdk.ACCOUNT_NAME
        account.write_text(CONFIGURED_EMAIL)
        account.chmod(0o600)
        fake = FakeNative()
        fake.auth = {"loggedIn": True, "authMethod": "claude.ai", "email": OTHER_PERSONAL_EMAIL}
        preflight = Mock()
        with patch.object(claude_sdk, "_session_preflight", preflight):
            with self.assertRaises(ValueError) as raised:
                self.request(fake)
        text = self.assert_safe(raised.exception, CONFIGURED_EMAIL, OTHER_PERSONAL_EMAIL)
        self.assertIn("auth login --claudeai", text)
        self.assertIn("auth status", text)
        self.assertNotIn("school", text.lower())
        self.assertEqual(preflight.call_count, 1)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.status_calls, 1)

    def test_configured_account_detects_login_and_account_changes_without_leaks(self):
        account = self.private / claude_sdk.ACCOUNT_NAME
        account.write_text(PERSONAL_EMAIL)
        account.chmod(0o600)
        for change in ("account", "logout"):
            fake = FakeNative()
            fake.auth = {"loggedIn": True, "authMethod": "claude.ai", "email": PERSONAL_EMAIL}

            def mutate(model, index, change=change, fake=fake):
                if change == "account":
                    fake.auth = {"loggedIn": True, "authMethod": "claude.ai",
                                 "email": OTHER_PERSONAL_EMAIL}
                else:
                    fake.auth = {"loggedIn": False, "authMethod": "none"}

            fake.on_request = mutate
            preflight = Mock()
            with self.subTest(change=change), \
                    patch.object(claude_sdk, "_session_preflight", preflight):
                with self.assertRaises(ValueError) as raised:
                    self.request(fake)
            text = self.assert_safe(raised.exception, CONFIGURED_EMAIL, PERSONAL_EMAIL,
                                    OTHER_PERSONAL_EMAIL)
            self.assertIn("auth login --claudeai", text)
            self.assertNotIn("school", text.lower())
            self.assertEqual(preflight.call_count, 1)
            self.assertEqual(fake.calls, ["claude-sonnet-5-5"])
            self.assertEqual(fake.status_calls, 2)

    def test_configured_account_file_fails_closed_when_unsafe_or_malformed(self):
        path = self.private / claude_sdk.ACCOUNT_NAME
        target = self.private / "account-target"
        target.write_text(PERSONAL_EMAIL)
        target.chmod(0o600)

        def reset():
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()

        def reject(setup, *secrets):
            reset()
            setup()
            fake = FakeNative()
            with self.assertRaises(ValueError) as raised:
                self.request(fake)
            text = str(raised.exception)
            self.assertIn("claude-sdk-account", text)
            for secret in secrets:
                self.assertNotIn(secret, text)
            self.assertEqual(fake.calls, [])
            self.assertEqual(fake.status_calls, 0)

        reject(lambda: path.symlink_to(target), PERSONAL_EMAIL)

        def make_directory():
            path.mkdir()

        reject(make_directory)

        def unsafe_mode():
            path.write_text(PERSONAL_EMAIL)
            path.chmod(0o644)

        reject(unsafe_mode, PERSONAL_EMAIL)

        def owner_only_but_not_600():
            path.write_text(PERSONAL_EMAIL)
            path.chmod(0o400)

        reject(owner_only_but_not_600, PERSONAL_EMAIL)

        def unreadable():
            path.write_text(PERSONAL_EMAIL)
            path.chmod(0o000)

        reject(unreadable, PERSONAL_EMAIL)

        for value in ("", "  \n", "not-an-email", "a@b", "a@@b.com",
                      "user name@example.org", "valid@example.org\nextra@example.org"):
            def write_value(value=value):
                path.write_text(value)
                path.chmod(0o600)
            reject(write_value, "valid@example.org", "extra@example.org")

        def invalid_utf8():
            path.write_bytes(b"\xff\xfe")
            path.chmod(0o600)

        reject(invalid_utf8)

        reset()
        self.assertFalse(path.exists())
        fake = FakeNative(result=DECISION)
        result, _ = self.request(fake)
        self.assertEqual(result, DECISION)
        self.assertFalse(path.exists())


class DispatchFallbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()
        self.root = self.home / ".config/rex"
        self.root.mkdir(parents=True)
        env_patch = patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        root_patch = patch.object(pc, "ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def run_dispatch(self, stdout, returncode=1, agent="plan-readonly"):
        completed = subprocess.CompletedProcess(["opencode"], returncode, stdout, "")
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(dispatch.subprocess, "run", return_value=completed):
            return dispatch._run(Path(folder), agent, "{}", {}, 10)

    def test_typed_424_after_step_start_is_account_recovery(self):
        stdout = "\n".join(json.dumps(event) for event in (step_start(), recovery_event()))
        with self.assertRaises(dispatch.AccountRecoveryRequired):
            self.run_dispatch(stdout)

    def test_typed_424_denials_and_partial_streams_do_not_trigger_recovery(self):
        error = recovery_event()
        wrong_body = deepcopy(error)
        wrong_body["error"]["response"]["body"] = json.dumps(
            {"error": {"type": "invalid_api_key", "code": "424"}}
        )
        wrong_code = deepcopy(error)
        wrong_code["error"]["response"]["body"] = json.dumps(
            {"error": {"type": "account_recovery_required", "code": 424}}
        )
        extra_inner = deepcopy(error)
        extra_inner["error"]["response"]["body"] = json.dumps(
            {"error": {"type": "account_recovery_required", "code": "424", "extra": 1}}
        )
        message_only = recovery_event(
            body=json.dumps({"error": {"type": "unrelated", "code": "424"}}),
            message='{"error":{"type":"account_recovery_required","code":"424"}}',
        )
        legacy = {"type": "error", "error": {"data": {
            "statusCode": 424, "responseBody": json.dumps(
                {"error": {"type": "account_recovery_required"}})}}}
        cases = (
            (json.dumps(error), 1, "plan-readonly"),
            (json.dumps(step_start()), 1, "plan-readonly"),
            ("", 1, "plan-readonly"),
            ("\n".join((json.dumps(step_start()), json.dumps(text_event()),
                        json.dumps(error))), 1, "plan-readonly"),
            ("\n".join((json.dumps(step_start()), json.dumps(tool_event()),
                        json.dumps(error))), 1, "plan-readonly"),
            ("\n".join((json.dumps(step_start()), json.dumps({"type": "unknown"}),
                        json.dumps(error))), 1, "plan-readonly"),
            ("\n".join((json.dumps(step_start()), json.dumps(error),
                        json.dumps({"type": "step_finish"}))), 1, "plan-readonly"),
            ("\n".join((json.dumps(step_start()), json.dumps(error),
                        json.dumps(step_start()))), 1, "plan-readonly"),
            ("\n".join((json.dumps(step_start()), json.dumps(error),
                        json.dumps(text_event()))), 1, "plan-readonly"),
            ("\n".join((json.dumps(step_start()), json.dumps(error), "not-json")),
             1, "plan-readonly"),
            ("\n".join(("not-json", json.dumps(step_start()), json.dumps(error))),
             1, "plan-readonly"),
            (json.dumps([step_start(), error]), 1, "plan-readonly"),
            ("\n".join((json.dumps(step_start()), json.dumps(error),
                        json.dumps(error))), 1, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(error), 0, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(error), 2, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(recovery_event(status=401)),
             1, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(recovery_event(status="424")),
             1, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(
                recovery_event(provider_type="provider.error")), 1, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(wrong_body), 1, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(wrong_code), 1, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(extra_inner), 1, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(message_only), 1, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps(legacy), 1, "plan-readonly"),
            (json.dumps(step_start()) + "\n" + json.dumps({
                **error, "extra": "unknown"}), 1, "plan-readonly"),
        )
        for stdout, returncode, agent in cases:
            with self.subTest(stdout=stdout, returncode=returncode, agent=agent), \
                    self.assertRaises(ValueError) as raised:
                self.run_dispatch(stdout, returncode, agent)
            self.assertNotIsInstance(raised.exception, dispatch.AccountRecoveryRequired)

    def test_successful_run_still_returns_final_text(self):
        stdout = json.dumps(text_event("{}"))
        self.assertEqual(self.run_dispatch(stdout, 0), "{}")

    def test_consult_falls_back_once_for_eligible_tiers_and_auto_alias(self):
        for tier, alias in (("COMPLEX", None), ("REASONING", None), ("COMPLEX", "auto")):
            event = dict(EVENT)
            with tempfile.TemporaryDirectory() as folder, \
                    patch.object(dispatch, "_run",
                                 side_effect=dispatch.AccountRecoveryRequired("recovery")) as run, \
                    patch.object(claude_sdk, "consult", return_value=DECISION) as consult:
                result = dispatch._consult(Path(folder), ITEM, event, tier, alias)
            self.assertEqual(result, DECISION)
            run.assert_called_once()
            consult.assert_called_once_with(tier, event)

    def test_consult_fallback_failure_propagates_without_second_attempt(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(dispatch, "_run",
                             side_effect=dispatch.AccountRecoveryRequired("recovery")) as run, \
                patch.object(claude_sdk, "consult", side_effect=ValueError("fallback failed")) as consult:
            with self.assertRaises(ValueError):
                dispatch._consult(Path(folder), ITEM, dict(EVENT), "COMPLEX", None)
        run.assert_called_once()
        consult.assert_called_once_with("COMPLEX", EVENT)

    def test_consult_does_not_fall_back_for_other_alias_or_tier(self):
        for tier, alias in (("COMPLEX", "other"), ("REASONING", "other"),
                            (None, None), ("NEW", None), ("COMPLEX", "")):
            with tempfile.TemporaryDirectory() as folder, \
                    patch.object(dispatch, "_run",
                                 side_effect=dispatch.AccountRecoveryRequired("recovery")), \
                    patch.object(claude_sdk, "consult") as consult:
                with self.subTest(tier=tier, alias=alias):
                    with self.assertRaises((ValueError, KeyError)):
                        dispatch._consult(Path(folder), ITEM, dict(EVENT), tier, alias)
            consult.assert_not_called()

    def test_delivery_plan_and_verification_never_fall_back_without_sdk_key(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(dispatch, "_run",
                             side_effect=dispatch.AccountRecoveryRequired("recovery")), \
                patch.object(claude_sdk, "key_present", return_value=False), \
                patch.object(claude_sdk, "request") as request, \
                patch.object(claude_sdk, "consult") as consult:
            project = Path(folder)
            with self.assertRaises(dispatch.AccountRecoveryRequired):
                dispatch._deliver(project, ITEM, None, {"src.py", "out.py"})
            with self.assertRaises(dispatch.AccountRecoveryRequired):
                dispatch._plan(project, "objective", {"src.py", "out.py"})
            review_item = dict(ITEM, writes=[], criteria=["result"])
            with self.assertRaises(dispatch.AccountRecoveryRequired):
                dispatch._verify(project, review_item, ["result"], None)
        consult.assert_not_called()
        request.assert_not_called()

    def test_preflight_only_runs_before_plan_for_auto_with_key_and_never_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            for alias in (None, "auto", "other"):
                order = []
                with patch.object(dispatch.claude_sdk, "key_present", return_value=True), \
                        patch.object(dispatch.claude_sdk, "preflight",
                                     side_effect=lambda: order.append("preflight")), \
                        patch.object(dispatch, "_plan",
                                     side_effect=lambda *args, **kwargs: order.append("plan") or []):
                    argv = ["first", "--project", tmp, "--approved", "one.txt"]
                    if alias is not None:
                        argv += ["--gateway-alias", alias]
                    self.assertEqual(dispatch.main(argv), 0)
                if alias == "other":
                    self.assertEqual(order, ["plan"])
                else:
                    self.assertEqual(order, ["preflight", "plan"])
            with patch.object(dispatch.claude_sdk, "key_present", return_value=False), \
                    patch.object(dispatch.claude_sdk, "preflight") as preflight, \
                    patch.object(dispatch, "_plan", return_value=[]):
                self.assertEqual(dispatch.main(
                    ["first", "--project", tmp, "--approved", "one.txt"]), 0)
            preflight.assert_not_called()
            with patch.object(dispatch.claude_sdk, "key_present", return_value=True), \
                    patch.object(dispatch.claude_sdk, "preflight",
                                 side_effect=RuntimeError("SENTINEL_PREFLIGHT")), \
                    patch.object(dispatch, "_plan", return_value=[]):
                self.assertEqual(dispatch.main(
                    ["first", "--project", tmp, "--approved", "one.txt"]), 0)


if __name__ == "__main__":
    unittest.main()
