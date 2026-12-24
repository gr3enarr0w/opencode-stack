"""Fixture tests for the personal calibration Claude subscription path."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import personal_calibration as pc

MASTER = "fixture-master-credential"
GO_KEY = "fixture-go-credential"
BINARY = "/fixture/bin/claude"
GO_ALIAS = "go-fixture"
SONNET = "claude-sonnet-fixture"
OPUS = "claude-opus-fixture"
EMAIL = "fixture-student@uchicago.edu"
OTHER_EMAIL = "other-fixture-student@uchicago.edu"
CASE = {"id": "case-1", "workload": "debug", "prompt": "Return ok", "answer": "ok"}


class FakeClaude:
    def __init__(self, auth=None, on_request=None, status_sequence=None, delay=0):
        self.auth = auth or {"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL}
        self.on_request = on_request
        self.status_sequence = status_sequence
        self.delay = delay
        self.status_envs = []
        self.request_envs = []
        self.executables = []
        self.calls = []
        self.status_calls = 0
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def __call__(self, args, **kwargs):
        env = dict(kwargs.get("env") or {})
        with self.lock:
            self.executables.append(args[0])
        if args[1:3] == ["auth", "status"]:
            with self.lock:
                self.status_envs.append(env)
                self.status_calls += 1
                if self.status_sequence is not None and self.status_calls <= len(self.status_sequence):
                    data = self.status_sequence[self.status_calls - 1]
                else:
                    data = {**self.auth}
            if data.get("loggedIn") is False:
                data = {**data, "authMethod": "none"}
                return subprocess.CompletedProcess(args, 1, json.dumps(data), "")
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")
        self._assert_request(args, env)
        model = args[args.index("--model") + 1]
        with self.lock:
            self.calls.append(model)
            self.request_envs.append(env)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            call_index = len(self.calls)
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.on_request:
                self.on_request(model, call_index)
            data = {
                "result": '{"answer": "ok"}', "stop_reason": "end_turn", "is_error": False,
                "modelUsage": {model: {
                    "inputTokens": 10, "outputTokens": 2,
                    "cacheReadInputTokens": 7, "cacheCreationInputTokens": 3,
                }},
                "usage": {"cache_read_input_tokens": 7, "cache_creation_input_tokens": 3},
            }
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")
        finally:
            with self.lock:
                self.active -= 1

    @staticmethod
    def _assert_request(args, env):
        assert args[1] == "-p", args
        assert "--model" in args and "--output-format" in args, args
        assert env.get("ANTHROPIC_BASE_URL") == pc.URL
        assert "x-litellm-api-key: Bearer " in env.get("ANTHROPIC_CUSTOM_HEADERS", "")


class PersonalCalibrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "rex"
        runtime = self.root / "gateway/runtime"
        runtime.mkdir(parents=True)
        private = self.root / "gateway-private"
        private.mkdir()
        for name, content in {
            "opencode-key": GO_KEY,
            "secrets.json": json.dumps({"LITELLM_MASTER_KEY": MASTER}),
        }.items():
            path = private / name
            path.write_text(content)
            path.chmod(0o600)
        self.fixtures = Path(tmp.name) / "fixtures.json"
        self.fixtures.write_text(json.dumps([CASE]))
        self.configure()

    def configure(self, go_aliases=(GO_ALIAS,), claude_models=(SONNET, OPUS)):
        rows = [{"model_name": alias, "litellm_params": {"model": "opencode_go/upstream-" + alias}}
                for alias in go_aliases]
        rows += [{"model_name": alias, "litellm_params": {"model": "anthropic/" + alias}}
                 for alias in claude_models]
        config = self.root / "gateway/runtime/podman-models-native.yaml"
        config.write_text(json.dumps({"model_list": rows}))

    def gateway(self, *, chat_handler=None, go_aliases=(GO_ALIAS,), claude_models=(SONNET, OPUS)):
        state = {"keys": [], "deleted": [], "paths": [], "generation": 0}
        lock = threading.Lock()

        def request(path, key, payload=None, session=False, timeout=12):
            with lock:
                state["paths"].append(path)
            if path == "/v1/models":
                if key == MASTER:
                    rows = list(go_aliases) + list(claude_models)
                elif key == GO_KEY:
                    rows = list(go_aliases)
                elif key in state["keys"]:
                    rows = list(claude_models)
                else:
                    raise AssertionError("Unexpected fixture credential")
                return {"data": [{"id": row} for row in rows]}
            if path == "/key/generate":
                with lock:
                    state["generation"] += 1
                    generated = "fixture-scoped-credential-" + str(state["generation"])
                    state["keys"].append(generated)
                return {"key": generated}
            if path == "/key/delete":
                with lock:
                    state["deleted"].extend(payload["keys"])
                return {"deleted": True}
            if path == "/v1/chat/completions":
                if chat_handler:
                    return chat_handler(key, payload)
                model = payload["model"]
                return {"model": model, "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"answer": "ok"})},
                }]}
            raise AssertionError("Unexpected fixture path")

        return state, request

    def collect(self, claude, request, binary=BINARY):
        with patch.object(pc, "ROOT", self.root), \
                patch.object(pc, "local_request", side_effect=request), \
                patch.object(pc.shutil, "which", return_value=binary), \
                patch.object(pc.subprocess, "run", side_effect=claude):
            return pc.collect(self.fixtures, max_output_tokens=128)

    def assert_safe_status_env(self, claude):
        self.assertTrue(claude.status_envs)
        for env in claude.status_envs:
            for name in pc.CLAUDE_ENV_VARS:
                self.assertNotIn(name, env)
            self.assertNotIn("fixture-scoped-credential", " ".join(env.values()))

    def test_login_loss_after_sonnet_stops_opus_and_retries_after_reauth(self):
        auth = {"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL}
        claude = FakeClaude(auth=auth, on_request=lambda model, index: auth.update(loggedIn=False)
                            if model == SONNET else None)
        state, request = self.gateway()
        report = self.collect(claude, request)

        self.assertEqual(claude.calls, [SONNET])
        self.assertGreaterEqual(claude.status_calls, 3)
        self.assert_safe_status_env(claude)
        rows = [row for row in report["results"] if row["alias"] == SONNET]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["status"], rows[0]["outcome"], rows[0]["passed"]),
                         (200, "claude_login_lost", False))
        self.assertEqual(rows[0]["session_stopped"], "claude_login_lost")
        self.assertEqual((rows[0]["cache_read_input_tokens"], rows[0]["cache_creation_input_tokens"]), (7, 3))
        self.assertIn("claude auth login", report["not_tested"][OPUS])
        self.assertIn(BINARY + " auth login --claudeai", report["operator_action"])
        self.assertIn("auth login --claudeai", report["operator_action"])
        self.assertEqual(state["deleted"], state["keys"])
        self.assertEqual(len(state["keys"]), 1)
        dumped = json.dumps(report)
        for forbidden in (EMAIL, MASTER, GO_KEY, *state["keys"], "fixture-scoped-credential"):
            self.assertNotIn(forbidden, dumped)
        self.assertTrue(any(row["alias"] == GO_ALIAS and row["passed"] for row in report["results"]))

        # After the operator restores the school login, a fresh run succeeds.
        auth["loggedIn"] = True
        claude_retry = FakeClaude(auth=auth)
        state_retry, request_retry = self.gateway()
        retry = self.collect(claude_retry, request_retry)
        self.assertEqual(claude_retry.calls, [SONNET, OPUS])
        self.assertNotIn(SONNET, retry["not_tested"])
        self.assertNotIn(OPUS, retry["not_tested"])
        claude_rows = [row for row in retry["results"] if row["provider"] == "anthropic"]
        self.assertEqual({(row["alias"], row["status"]) for row in claude_rows},
                         {(SONNET, 200), (OPUS, 200)})
        self.assertTrue(all(row["passed"] for row in claude_rows))
        self.assertEqual(state_retry["deleted"], state_retry["keys"])

    def test_account_change_stops_immediately_without_recording_identities(self):
        auth = {"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL}
        claude = FakeClaude(auth=auth, on_request=lambda model, index: auth.update(email=OTHER_EMAIL))
        state, request = self.gateway()
        report = self.collect(claude, request)

        self.assertEqual(claude.calls, [SONNET])
        self.assertIn("account changed", report["not_tested"][OPUS])
        self.assertIn("claude auth login", report["not_tested"][OPUS])
        row, = [row for row in report["results"] if row["alias"] == SONNET]
        self.assertEqual(row.get("session_stopped"), "claude_account_changed")
        self.assertEqual((row["status"], row["outcome"], row["passed"]),
                         (200, "claude_account_changed", False))
        self.assertEqual(state["deleted"], state["keys"])
        dumped = json.dumps(report)
        for forbidden in (EMAIL, OTHER_EMAIL, *state["keys"]):
            self.assertNotIn(forbidden, dumped)

    def test_login_loss_before_next_request_is_not_attempted(self):
        verified = {"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL}
        signed_out = {"loggedIn": False}
        # Initial verification, before/after Sonnet, then before Opus signed out.
        claude = FakeClaude(status_sequence=[verified, verified, verified, signed_out])
        state, request = self.gateway()
        report = self.collect(claude, request)

        self.assertEqual(claude.calls, [SONNET])
        self.assertEqual(claude.status_calls, 4)
        self.assertIn("login was lost", report["not_tested"][OPUS])
        self.assertNotIn("session_stopped", report["results"][0])
        self.assertTrue(report["results"][0]["passed"])
        self.assertEqual(state["deleted"], state["keys"])

    def test_unverified_initial_login_creates_no_key_and_still_runs_go(self):
        claude = FakeClaude(auth={"loggedIn": False})
        state, request = self.gateway()
        report = self.collect(claude, request)

        self.assertEqual(claude.calls, [])
        self.assertEqual(state["keys"], [])
        self.assertEqual(state["deleted"], [])
        self.assertEqual(claude.status_calls, 1)
        for alias in (SONNET, OPUS):
            self.assertIn(BINARY + " auth login --claudeai", report["not_tested"][alias])
        self.assertIn(BINARY + " auth login --claudeai", report["operator_action"])
        self.assertTrue(any(row["alias"] == GO_ALIAS and row["passed"] for row in report["results"]))
        self.assertNotIn(EMAIL, json.dumps(report))

    def test_claude_attempt_verifies_model_and_tracks_cache_counts_only_on_success(self):
        case = {**CASE, "id": "cache-case"}
        row = {"alias": SONNET, "upstream": SONNET}

        def run(stdout, returncode=0, stderr=""):
            return subprocess.CompletedProcess(["claude"], returncode, json.dumps(stdout), stderr)

        data = {
            "result": '{"answer": "ok"}', "stop_reason": "end_turn", "is_error": False,
            "modelUsage": {SONNET: {"cacheReadInputTokens": 0, "cacheCreationInputTokens": 5}},
        }
        with patch.object(pc.subprocess, "run", return_value=run(data)) as launch:
            pc.claude_attempt(row, case, BINARY, {"FIXTURE": "env"}, "/fixture")
        self.assertEqual((row["status"], row["outcome"]), (200, "pass"))
        self.assertEqual(row["reported_models"], [SONNET])
        self.assertEqual((row["cache_read_input_tokens"], row["cache_creation_input_tokens"]), (0, 5))
        command = launch.call_args.args[0]
        self.assertEqual(command[command.index("--model") + 1], SONNET)

        row = {"alias": SONNET, "upstream": SONNET}
        data = {
            "result": '{"answer": "ok"}', "stop_reason": "end_turn", "is_error": False,
            "modelUsage": {SONNET: {}},
            "usage": {"cache_read_input_tokens": 11, "cache_creation_input_tokens": 2},
        }
        with patch.object(pc.subprocess, "run", return_value=run(data)):
            pc.claude_attempt(row, case, BINARY, {}, "/fixture")
        self.assertEqual((row["cache_read_input_tokens"], row["cache_creation_input_tokens"]), (11, 2))

        for models in ({OPUS: {"cacheReadInputTokens": 9}}, {SONNET: {}, OPUS: {}},
                       {"SECRET_PROVIDER_MODEL": {"cacheReadInputTokens": 9}}):
            row = {"alias": SONNET, "upstream": SONNET}
            data = {"result": '{"answer": "ok"}', "stop_reason": "end_turn", "is_error": False,
                    "modelUsage": models}
            with patch.object(pc.subprocess, "run", return_value=run(data)):
                pc.claude_attempt(row, case, BINARY, {}, "/fixture")
            self.assertEqual((row["status"], row["outcome"]), ("route_mismatch", "route_mismatch"))
            self.assertNotIn("cache_read_input_tokens", row)
            self.assertNotIn("reported_models", row)
            self.assertEqual(row["reported_model_count"], len(models))
            dumped = json.dumps(row)
            self.assertNotIn("SECRET_PROVIDER_MODEL", dumped)
            for key in models:
                if key != SONNET:
                    self.assertNotIn(key, dumped)

    def test_failures_distinguish_gateway_auth_model_access_and_service_outages(self):
        case = {**CASE, "id": "failure-case"}
        samples = {
            "gateway_auth": "API Error: 401 invalid proxy server token RAW_SECRET_A",
            "model_access": "API Error: 403 key not allowed to access model RAW_SECRET_B",
            "service_outage": "API Error: 503 service unavailable RAW_SECRET_C",
            "claude_client_error": "opaque failure RAW_SECRET_D",
        }
        for expected, message in samples.items():
            with self.subTest(expected=expected):
                row = {"alias": SONNET, "upstream": SONNET}
                output = {"is_error": True, "result": message}
                done = subprocess.CompletedProcess(
                    ["claude"], 1, json.dumps(output), "raw stderr " + message + " " + EMAIL)
                with patch.object(pc.subprocess, "run", return_value=done):
                    pc.claude_attempt(row, case, BINARY, {}, "/fixture")
                self.assertEqual((row["status"], row["outcome"]), ("client_error", expected))
                dumped = json.dumps(row)
                for forbidden in ("RAW_SECRET", EMAIL, "invalid proxy", "not allowed", "unavailable"):
                    self.assertNotIn(forbidden, dumped)

        self.assertEqual(pc.gateway_failure_outcome(401), "gateway_auth")
        self.assertEqual(pc.gateway_failure_outcome(403), "model_access")
        self.assertEqual(pc.gateway_failure_outcome(404), "model_access")
        self.assertEqual(pc.gateway_failure_outcome(429), "service_outage")
        self.assertEqual(pc.gateway_failure_outcome(503), "service_outage")

    def test_go_gateway_failures_are_classified_in_report(self):
        self.configure(go_aliases=("go-auth", "go-access", "go-outage"), claude_models=())
        codes = {"go-auth": 401, "go-access": 403, "go-outage": 503}

        def handler(key, payload):
            raise HTTPError(pc.URL + "/v1/chat/completions", codes[payload["model"]],
                            "fixture error body SECRET", {}, None)

        state, request = self.gateway(chat_handler=handler, go_aliases=tuple(codes), claude_models=())
        report = self.collect(FakeClaude(), request)
        outcomes = {row["alias"]: (row["status"], row["outcome"]) for row in report["results"]}
        self.assertEqual(outcomes["go-auth"], (401, "gateway_auth"))
        self.assertEqual(outcomes["go-access"], (403, "model_access"))
        self.assertEqual(outcomes["go-outage"], (503, "service_outage"))
        self.assertNotIn("SECRET", json.dumps(report))
        self.assertEqual(state["keys"], [])

    def test_claude_attempts_are_serialized_while_go_runs_concurrently(self):
        self.configure(go_aliases=("go-a", "go-b"), claude_models=(SONNET, OPUS))
        go_started = threading.Event()
        go_count = 0
        go_lock = threading.Lock()
        barrier = threading.Barrier(2, timeout=3)

        def handler(key, payload):
            nonlocal go_count
            with go_lock:
                go_count += 1
                if go_count == 2:
                    go_started.set()
            barrier.wait()
            model = payload["model"]
            return {"model": model, "choices": [{
                "finish_reason": "stop", "message": {"content": json.dumps({"answer": "ok"})},
            }]}

        def on_request(model, index):
            if index == 1:
                self.assertTrue(go_started.wait(timeout=3))

        claude = FakeClaude(on_request=on_request, delay=0.02)
        state, request = self.gateway(chat_handler=handler, go_aliases=("go-a", "go-b"))
        report = self.collect(claude, request)
        self.assertEqual(claude.max_active, 1)
        self.assertEqual(claude.calls, [SONNET, OPUS])
        self.assertEqual(state["deleted"], state["keys"])

    def test_claude_timeout_is_reported_as_service_outage(self):
        self.configure(go_aliases=(), claude_models=(SONNET,))

        def timeout(*args, **kwargs):
            if args[0][1:3] == ["auth", "status"]:
                return subprocess.CompletedProcess(
                    args[0], 0,
                    json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL}), "")
            raise subprocess.TimeoutExpired(args[0], 70)

        state, request = self.gateway(go_aliases=(), claude_models=(SONNET,))
        report = self.collect(timeout, request)
        row, = report["results"]
        self.assertEqual((row["status"], row["outcome"]), ("client_error", "service_outage"))
        self.assertEqual(state["deleted"], state["keys"])

    def test_clean_environment_clears_oauth_and_provider_overrides(self):
        overrides = {name: "fixture-override" for name in (
            "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH",
            "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL",
            "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_FOUNDRY_API_KEY",
        )}
        with patch.dict(os.environ, overrides, clear=False):
            clean = pc.claude_environment()
            claude = FakeClaude()
            _, request = self.gateway()
            report = self.collect(claude, request)
        for name in overrides:
            self.assertNotIn(name, clean)
        self.assert_safe_status_env(claude)
        for env in claude.status_envs:
            self.assertNotIn("fixture-override", " ".join(env.values()))
        self.assertNotIn("fixture-override", json.dumps(report))

    def test_cli_status_error_is_unavailable_not_signed_out(self):
        for code, stdout in (
            (1, ""),
            (1, "not json"),
            (1, json.dumps({"authMethod": "none"})),
            (1, json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL})),
            (1, json.dumps({"loggedIn": False, "authMethod": "claude.ai"})),
            (2, json.dumps({"loggedIn": False, "authMethod": "none"})),
        ):
            with self.subTest(code=code, stdout=stdout):
                failed_status = subprocess.CompletedProcess([BINARY, "auth", "status"], code, stdout, "")
                with patch.object(pc.subprocess, "run", return_value=failed_status):
                    state, account = pc.claude_auth(BINARY, {})
                self.assertEqual((state, account), ("status_unavailable", None))

        def failed(*args, **kwargs):
            return subprocess.CompletedProcess(args[0], 1, "", "raw status error SECRET")

        _, request = self.gateway()
        report = self.collect(failed, request)
        reason = report["not_tested"][SONNET]
        self.assertIn("Could not verify school Claude Code login", reason)
        self.assertNotIn("not active", reason)
        self.assertIn(BINARY + " auth login --claudeai", report["operator_action"])
        self.assertNotIn("SECRET", json.dumps(report))

    def test_exit_one_valid_signed_out_json_before_and_after_attempt(self):
        signed_out = {"loggedIn": False, "authMethod": "none"}
        before = subprocess.CompletedProcess([BINARY, "auth", "status"], 1, json.dumps(signed_out), "")

        def signed_out_runner(*args, **kwargs):
            return before

        state, request = self.gateway()
        report = self.collect(signed_out_runner, request)
        self.assertIn("login is not active", report["not_tested"][SONNET])
        self.assertNotIn("Could not verify", report["not_tested"][SONNET])
        self.assertEqual(state["keys"], [])

        verified = {"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL}
        claude = FakeClaude(status_sequence=[verified, verified, signed_out])
        state, request = self.gateway()
        report = self.collect(claude, request)
        self.assertEqual(claude.calls, [SONNET])
        row, = [row for row in report["results"] if row["alias"] == SONNET]
        self.assertEqual((row["status"], row["outcome"], row["passed"]),
                         (200, "claude_login_lost", False))
        self.assertIn("login was lost", report["not_tested"][OPUS])
        self.assertEqual(state["deleted"], state["keys"])

    def test_guidance_uses_exact_shell_safe_executable_and_claudeai(self):
        home = Path("/Users/fixture-operator")
        nested = home / "Applications/Claude Code/bin/claude"
        with patch.object(Path, "home", return_value=home):
            label = pc.claude_executable_label(str(nested))
            guidance = pc.claude_reauth_guidance(str(nested))
            outside = pc.claude_executable_label("/opt/Claude Code/claude")
        self.assertTrue(label.startswith("~/"))
        self.assertNotIn("fixture-operator", label)
        self.assertIn("Applications/Claude Code/bin/claude", label)
        self.assertNotIn(str(home), guidance)
        self.assertIn(f"{label} auth login --claudeai", guidance)
        self.assertIn(f"{label} auth status", guidance)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", guidance)
        self.assertIn("CLAUDE_CODE_USE_BEDROCK", guidance)
        self.assertEqual(outside, "'/opt/Claude Code/claude'")

    def test_report_guidance_uses_resolved_home_relative_executable(self):
        home = self.root.parent / "operator-home"
        target = home / "install/claude"
        target.parent.mkdir(parents=True)
        target.write_text("fixture executable")
        link = home / "local/bin/claude"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        auth = {"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL}
        claude = FakeClaude(auth=auth,
                            on_request=lambda model, index: auth.update(loggedIn=False))
        state, request = self.gateway()
        with patch.object(Path, "home", return_value=home):
            report = self.collect(claude, request, binary=str(link))
        self.assertEqual(set(claude.executables), {str(target.resolve())})
        self.assertIn("~/install/claude auth login --claudeai", report["operator_action"])
        dumped = json.dumps(report)
        self.assertNotIn(str(home), dumped)
        self.assertNotIn("operator-home", dumped)
        self.assertEqual(state["deleted"], state["keys"])


if __name__ == "__main__":
    unittest.main()
