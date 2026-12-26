"""Offline fixtures for the native Claude session companion."""

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import claude_quota as cq
import claude_session as cs
import personal_calibration as pc

BINARY = "/fixture/bin/claude"
EMAIL = "fixture-student@uchicago.edu"
TOKEN = "fixture-secret-token"
RAW = "RAW_CLI_OUTPUT_SECRET"
LATEST = "2027-01-23T11:51:55.341Z"
EARLIER = "2027-01-20T00:00:00Z"
TEXT = f"Sign-in ends: between 2027-01-20 and 2027-01-23 ({LATEST})."
NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
FORBIDDEN_STATE_KEYS = {"email", "token", "access_token", "refresh_token", "path", "message", "raw", "stdout", "stderr"}


def signed_in(latest=LATEST, **extra):
    return json.dumps({
        "loggedIn": True, "authMethod": "claude.ai", "email": EMAIL,
        "loginExpiresAt": latest, "token": TOKEN, **extra,
    })


def signed_out(**extra):
    return json.dumps({"loggedIn": False, "authMethod": "none", **extra})


def done(args, code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args, code, stdout, stderr)


class FakeCLI:
    def __init__(self, status=None, text=TEXT, status_code=0, text_code=0, login_code=0):
        self.status = status if status is not None else signed_in()
        self.text = text
        self.status_code = status_code
        self.text_code = text_code
        self.login_code = login_code
        self.status_calls = 0
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), dict(kwargs)))
        if args[1:3] == ["auth", "login"]:
            self.assert_login(args, kwargs)
            return done(args, self.login_code, RAW, RAW)
        if args[1:3] == ["auth", "status"] and args[3:] == ["--text"]:
            return done(args, self.text_code, self.text, RAW)
        if args[1:3] == ["auth", "status"]:
            self.status_calls += 1
            value = self.status
            code = self.status_code
            if isinstance(value, list):
                index = min(self.status_calls - 1, len(value) - 1)
                value, code = value[index]
            return done(args, code, value, RAW)
        raise AssertionError("Unexpected fixture command")

    @staticmethod
    def assert_login(args, kwargs):
        assert args == [BINARY, "auth", "login", "--claudeai"], args
        assert "capture_output" not in kwargs or not kwargs["capture_output"], kwargs


class ClaudeSessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "private/state.json"
        self.stderr = io.StringIO()
        self.stdout = io.StringIO()

    def observe(self, runner, *, now=NOW, state=None, **kwargs):
        return cs.observe(binary=BINARY, now=now, run=runner, state=self.state if state is None else state, **kwargs)

    def assert_clean(self, result, *values):
        dumped = json.dumps(result, sort_keys=True) + str(self.stdout.getvalue()) + str(self.stderr.getvalue())
        for value in values or (EMAIL, TOKEN, RAW, str(self.root)):
            self.assertNotIn(value, dumped)
        state_text = self.state.read_text() if self.state.exists() and not self.state.is_symlink() else ""
        for value in (EMAIL, TOKEN, RAW, str(self.root)):
            self.assertNotIn(value, state_text)

    def assert_safe_state(self, path):
        data = json.loads(path.read_text())

        def walk(item):
            if isinstance(item, dict):
                for key, value in item.items():
                    self.assertNotIn(key, FORBIDDEN_STATE_KEYS)
                    walk(value)
            elif isinstance(item, list):
                for value in item:
                    walk(value)
            elif isinstance(item, str):
                self.assertNotIn(EMAIL, item)
                self.assertNotIn(TOKEN, item)
                self.assertNotIn(RAW, item)
                self.assertNotIn(str(self.root), item)

        walk(data)
        self.assertLessEqual(path.stat().st_size, cs.STATE_LIMIT)

    def test_signed_in_far_future_no_warning_and_clean_env(self):
        overrides = {name: "fixture-override" for name in cs.AUTH_ENV_VARS}
        overrides["UNRELATED"] = "kept"
        runner = FakeCLI()
        result = self.observe(runner, env=overrides)

        self.assertEqual(result["status"], "signed_in")
        self.assertIsNone(result["warning"])
        self.assertEqual(result["expires_earlier"], EARLIER)
        self.assertEqual(result["expires_latest"], LATEST)
        self.assertTrue(result["state_recorded"])
        self.assertEqual([call[0] for call in runner.calls], [
            [BINARY, "auth", "status"], [BINARY, "auth", "status", "--text"],
        ])
        for _, kwargs in runner.calls:
            for name in cs.AUTH_ENV_VARS:
                self.assertNotIn(name, kwargs["env"])
            self.assertNotIn("CLAUDE_CONFIG_DIR", kwargs["env"])
            self.assertNotIn("OPENCODE_GATEWAY_KEY", kwargs["env"])
            self.assertNotIn("fixture-override", " ".join(kwargs["env"].values()))
            self.assertEqual(kwargs["env"]["UNRELATED"], "kept")
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)
        self.assert_safe_state(self.state)
        line = cs.format_result(result)
        self.assertIn("signed in", line)
        self.assertIn("2027-01-20", line)
        self.assertNotIn(EMAIL, line)
        self.assertNotIn(TOKEN, line)
        self.assert_clean(result)

        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "fixture-config",
                                     "OPENCODE_GATEWAY_KEY": "fixture-gateway-key"}, clear=False):
            default_runner = FakeCLI()
            cs.observe(binary=BINARY, now=NOW, run=default_runner, state=self.root / "default-env.json")
        for _, kwargs in default_runner.calls:
            self.assertNotIn("CLAUDE_CONFIG_DIR", kwargs["env"])
            self.assertNotIn("OPENCODE_GATEWAY_KEY", kwargs["env"])

    def test_pinned_binary_and_missing_binary(self):
        home = self.root / "home"
        fake = home / ".local/bin/claude"
        fake.parent.mkdir(parents=True)
        fake.write_text("#!/bin/sh\n")
        fake.chmod(0o755)
        runner = FakeCLI()
        result = cs.observe(home=home, now=NOW, run=runner, state=self.state)
        self.assertEqual(result["status"], "signed_in")
        self.assertTrue(all(call[0][0] == str(fake) for call in runner.calls))

        missing_home = self.root / "missing-home"
        other = FakeCLI()
        missing = cs.observe(home=missing_home, now=NOW, run=other, state=self.root / "other-state.json")
        self.assertEqual((missing["status"], missing["reason"]), ("unresolved", "binary_missing"))
        self.assertEqual(other.calls, [])
        self.assertNotIn(str(missing_home), cs.format_result(missing))

    def test_malformed_missing_date_unsupported_and_signed_out(self):
        cases = [
            ("malformed_json", {"status": "not json " + RAW}, "unresolved", "malformed_status", 1),
            ("missing_date", {"status": json.dumps({"loggedIn": True, "authMethod": "claude.ai"})},
             "unresolved", "expiry_missing", 1),
            ("invalid_date", {"status": signed_in("not-a-date")}, "unresolved", "expiry_invalid", 1),
            ("unsupported", {"status": json.dumps({"loggedIn": True, "authMethod": "api_key"})},
             "unresolved", "unsupported_auth", 1),
            ("signed_out_zero", {"status": signed_out()}, "signed_out", None, 1),
            ("signed_out_one", {"status": signed_out(), "status_code": 1}, "signed_out", None, 1),
            ("logged_out_ambiguous", {"status": signed_out(authMethod="claude.ai"), "status_code": 1},
             "unresolved", "malformed_status", 1),
        ]
        for name, kwargs, status, reason, calls in cases:
            with self.subTest(name=name):
                state = self.root / f"{name}.json"
                runner = FakeCLI(**kwargs)
                result = self.observe(runner, state=state)
                self.assertEqual((result["status"], result["reason"]), (status, reason))
                self.assertEqual(runner.status_calls, calls)
                self.assertEqual(result["warning"], None)
                self.assertNotIn(RAW, cs.format_result(result))
                self.assertNotIn(EMAIL, state.read_text() if state.exists() else "")
                self.assertNotIn(TOKEN, state.read_text() if state.exists() else "")
                self.assertNotIn(RAW, state.read_text() if state.exists() else "")

        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(args[0], 10)

        timed = self.observe(timeout, state=self.root / "timeout.json")
        self.assertEqual((timed["status"], timed["reason"]), ("unresolved", "status_unavailable"))
        self.assertNotIn("timeout", cs.format_result(timed).lower())

    def test_impending_warning_boundary_and_expiry_window(self):
        def at(when):
            runner = FakeCLI()
            result = self.observe(runner, now=when, state=self.root / f"state-{when.isoformat()}.json")
            return result, cs.format_result(result)

        result, line = at(datetime(2027, 1, 10, tzinfo=timezone.utc))
        self.assertEqual((result["status"], result["warning"]), ("signed_in", "expiring_soon"))
        self.assertIn("within 10 days", line)
        self.assertEqual(cs.exit_code(result), 1)

        result, _ = at(datetime(2027, 1, 9, 23, 59, 59, tzinfo=timezone.utc))
        self.assertEqual((result["status"], result["warning"]), ("signed_in", None))
        self.assertEqual(cs.exit_code(result), 0)

        result, line = at(datetime(2027, 1, 15, tzinfo=timezone.utc))
        self.assertEqual(result["warning"], "expiring_soon")
        self.assertIn("renew before 2027-01-20", line)

        result, line = at(datetime(2027, 1, 21, tzinfo=timezone.utc))
        self.assertEqual((result["status"], result["warning"]), ("signed_in", "renew_now"))
        self.assertIn("within the expiry window", line)
        self.assertNotIn("expired", line)

    def test_expired_is_distinct_from_signed_out(self):
        runner = FakeCLI()
        expired = self.observe(runner, now=datetime(2027, 1, 24, tzinfo=timezone.utc),
                               state=self.root / "expired.json")
        self.assertEqual(expired["status"], "expired")
        self.assertEqual(expired["expires_latest"], LATEST)
        self.assertEqual(cs.exit_code(expired), 1)
        self.assertIn("expired", cs.format_result(expired))

        signed = self.observe(FakeCLI(status=signed_out()), now=NOW, state=self.root / "signed-out.json")
        self.assertEqual(signed["status"], "signed_out")
        self.assertEqual(signed["diagnosis"], "prior_expiry_unknown")
        self.assertIn("signed out", cs.format_result(signed))
        self.assertNotIn("expired", cs.format_result(signed))

    def test_missing_earlier_bound_is_not_unexpected_early_logout(self):
        moment = datetime(2027, 1, 22, tzinfo=timezone.utc)
        self.assertEqual(
            cs._diagnose({"expires_latest": "2027-01-23T11:51:55Z"}, moment),
            "prior_expiry_unknown",
        )
        self.assertEqual(
            cs._diagnose({"expires_latest": "2027-01-23T11:51:55Z"},
                         datetime(2027, 1, 24, tzinfo=timezone.utc)),
            "after_prior_expiry_estimate",
        )
        state = self.root / "missing-earlier.json"
        cs.observe(binary=BINARY, now=NOW, run=FakeCLI(text="no range"), state=state)
        result = cs.observe(binary=BINARY, now=moment, run=FakeCLI(status=signed_out(), status_code=1), state=state)
        self.assertEqual(result["diagnosis"], "prior_expiry_unknown")
        self.assertNotIn("unexpectedly early", cs.format_result(result))
        self.assertIn("prior expiry window unavailable", cs.format_result(result))

    def test_missing_or_mismatched_text_falls_back_to_latest_estimate(self):
        texts = (
            "no expiry text " + RAW,
            "Sign-in ends: between 2027-01-20 and 2027-01-23 (2027-02-01T00:00:00Z).",
            "Sign-in ends: between 2027-01-25 and 2027-01-23 (2027-01-23T11:51:55.341Z).",
        )
        for index, text in enumerate(texts):
            with self.subTest(text=text):
                runner = FakeCLI(text=text)
                result = self.observe(runner, now=datetime(2027, 1, 15, tzinfo=timezone.utc),
                                      state=self.root / f"fallback-{index}.json")
                self.assertEqual(result["status"], "signed_in")
                self.assertIsNone(result["expires_earlier"])
                self.assertEqual(result["expires_latest"], LATEST)
                self.assertEqual(result["warning"], "expiring_soon")
                self.assertNotIn(RAW, cs.format_result(result))

    def test_unexpected_early_logout_within_window_after_and_login_recovery(self):
        first = self.observe(FakeCLI(), now=NOW)
        self.assertEqual(first["status"], "signed_in")
        early = self.observe(FakeCLI(status=signed_out(), status_code=1),
                             now=datetime(2027, 1, 5, tzinfo=timezone.utc))
        self.assertEqual((early["status"], early["diagnosis"]), ("signed_out", "unexpected_early_logout"))
        early_line = cs.format_result(early)
        self.assertIn("unexpectedly early", early_line)
        self.assertIn("cause not determined", early_line)
        self.assertNotIn("because", early_line.lower())
        state = json.loads(self.state.read_text())
        self.assertEqual(state["last_known_expiry"]["expires_earlier"], EARLIER)
        self.assertEqual([row["to"] for row in state["transitions"]], ["signed_in", "signed_out"])
        self.assertEqual(state["transitions"][-1]["diagnosis"], "unexpected_early_logout")

        repeated = self.observe(FakeCLI(status=signed_out(), status_code=1),
                                now=datetime(2027, 1, 26, tzinfo=timezone.utc))
        self.assertEqual(repeated["diagnosis"], "unexpected_early_logout")
        self.assertEqual(len(json.loads(self.state.read_text())["transitions"]), 2)

        within_path = self.root / "within.json"
        cs.observe(binary=BINARY, now=NOW, run=FakeCLI(), state=within_path)
        within = cs.observe(binary=BINARY, now=datetime(2027, 1, 21, tzinfo=timezone.utc),
                            run=FakeCLI(status=signed_out(), status_code=1), state=within_path)
        self.assertEqual(within["diagnosis"], "within_prior_expiry_window")
        self.assertIn("within the prior expiry window", cs.format_result(within))

        after_path = self.root / "after.json"
        cs.observe(binary=BINARY, now=NOW, run=FakeCLI(), state=after_path)
        after = cs.observe(binary=BINARY, now=datetime(2027, 1, 24, tzinfo=timezone.utc),
                           run=FakeCLI(status=signed_out(), status_code=1), state=after_path)
        self.assertEqual(after["diagnosis"], "after_prior_expiry_estimate")
        self.assertIn("not unexpectedly early", cs.format_result(after))

        recovered = self.observe(FakeCLI(status=signed_in("2027-02-13T00:00:00Z"),
                                         text="Sign-in ends: between 2027-02-10 and 2027-02-13 (2027-02-13T00:00:00Z)."),
                                 now=datetime(2027, 1, 26, tzinfo=timezone.utc))
        self.assertEqual(recovered["status"], "signed_in")
        self.assertIsNone(recovered["diagnosis"])
        state = json.loads(self.state.read_text())
        self.assertIsNone(state["last_logout"])
        self.assertEqual(state["last_known_expiry"]["expires_earlier"], "2027-02-10T00:00:00Z")
        self.assertEqual(state["transitions"][-1]["to"], "signed_in")
        next_early = self.observe(FakeCLI(status=signed_out(), status_code=1),
                                  now=datetime(2027, 2, 5, tzinfo=timezone.utc))
        self.assertEqual(next_early["diagnosis"], "unexpected_early_logout")
        self.assert_safe_state(self.state)

    def test_login_cli_is_explicit_interactive_and_uses_clean_env(self):
        overrides = {name: "fixture-override" for name in cs.AUTH_ENV_VARS}

        class LoginRunner(FakeCLI):
            @staticmethod
            def assert_login(args, kwargs):
                FakeCLI.assert_login(args, kwargs)
                assert kwargs["check"] is False, kwargs
                assert "text" not in kwargs and "timeout" not in kwargs, kwargs

        runner = LoginRunner()
        code = cs.main(["login", "--quiet"], run=runner, binary=BINARY, env=overrides,
                       now=NOW, state=self.state, stdout=self.stdout, stderr=self.stderr)
        self.assertEqual(code, 0)
        self.assertEqual([call[0][1:4] for call in runner.calls], [
            ["auth", "login", "--claudeai"], ["auth", "status"], ["auth", "status", "--text"],
        ])
        for _, kwargs in runner.calls:
            for name in cs.AUTH_ENV_VARS:
                self.assertNotIn(name, kwargs["env"])
            self.assertNotIn("CLAUDE_CONFIG_DIR", kwargs["env"])
            self.assertNotIn("OPENCODE_GATEWAY_KEY", kwargs["env"])
        output = self.stdout.getvalue()
        self.assertIn("status=signed_in", output)
        self.assertNotIn(RAW, output)
        self.assertNotIn(EMAIL, output)
        self.assertNotIn(TOKEN, output)
        self.assert_safe_state(self.state)

        self.stdout = io.StringIO()
        status_runner = FakeCLI(status=signed_out(), status_code=1)
        code = cs.main(["--quiet"], run=status_runner, binary=BINARY, now=NOW,
                       state=self.root / "status.json", stdout=self.stdout)
        self.assertEqual(code, 1)
        self.assertEqual([call[0][1:3] for call in status_runner.calls], [["auth", "status"]])
        self.assertIn("status=signed_out", self.stdout.getvalue())

        failed_runner = FakeCLI(login_code=1)
        self.stdout = io.StringIO()
        failed = cs.main(["login"], run=failed_runner, binary=BINARY, now=NOW,
                         state=self.root / "login-failed.json", stdout=self.stdout)
        self.assertEqual(failed, 1)
        self.assertNotIn(RAW, self.stdout.getvalue())

    def test_preflight_records_warns_on_stderr_and_isolates_failures(self):
        healthy = cs.preflight(binary=BINARY, run=FakeCLI(), now=NOW, state=self.state, stderr=self.stderr)
        self.assertEqual(healthy["status"], "signed_in")
        self.assertTrue(healthy["state_recorded"])
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertTrue(self.state.exists())

        self.stderr = io.StringIO()
        cs.preflight(binary=BINARY, run=FakeCLI(), now=datetime(2027, 1, 15, tzinfo=timezone.utc),
                     state=self.state, stderr=self.stderr)
        warning = self.stderr.getvalue()
        self.assertIn("renewal due within 10 days", warning)
        self.assertNotIn(EMAIL, warning)
        self.assertNotIn(TOKEN, warning)
        self.assert_clean(healthy)

        self.stderr = io.StringIO()
        def broken(*args, **kwargs):
            raise RuntimeError(RAW + " " + EMAIL)

        failed = cs.preflight(binary=BINARY, run=broken, now=NOW, state=self.root / "broken.json",
                              stderr=self.stderr)
        self.assertEqual((failed["status"], failed["reason"]), ("unresolved", "status_unavailable"))
        self.assertNotIn(RAW, self.stderr.getvalue())
        self.assertNotIn(EMAIL, self.stderr.getvalue())

        self.stderr = io.StringIO()
        victim = self.root / "victim"
        victim.write_text("do not overwrite")
        link = self.root / "unsafe-state.json"
        link.symlink_to(victim)
        isolated = cs.preflight(binary=BINARY, run=FakeCLI(), now=NOW, state=link, stderr=self.stderr)
        self.assertEqual(isolated["status"], "signed_in")
        self.assertFalse(isolated["state_recorded"])
        self.assertEqual(victim.read_text(), "do not overwrite")
        self.assertIn("state not recorded", self.stderr.getvalue())
        self.assertNotIn(str(self.root), self.stderr.getvalue())

        self.stderr = io.StringIO()
        missing = cs.preflight(home=self.root / "no-cli", now=NOW, state=self.root / "missing.json",
                               stderr=self.stderr)
        self.assertEqual((missing["status"], missing["reason"]), ("unresolved", "binary_missing"))
        self.assertIn("~/.local/bin/claude", self.stderr.getvalue())

    def test_corrupt_state_is_replaced_privately_and_history_is_bounded(self):
        self.state.parent.mkdir(parents=True)
        self.state.write_text("not json " + RAW + " " + EMAIL)
        self.state.chmod(0o600)
        result = self.observe(FakeCLI())
        self.assertEqual(result["status"], "signed_in")
        self.assertTrue(result["state_recorded"])
        self.assert_safe_state(self.state)

        path = self.root / "bounded.json"
        for index in range(30):
            status = signed_in() if index % 2 == 0 else signed_out()
            runner = FakeCLI(status=status, status_code=0 if index % 2 == 0 else 1)
            cs.observe(binary=BINARY, now=NOW, run=runner, state=path)
        data = json.loads(path.read_text())
        self.assertLessEqual(len(data["transitions"]), cs.TRANSITIONS_LIMIT)
        self.assert_safe_state(path)

        unlocked = self.root / "open.json"
        unlocked.write_text("{}")
        unlocked.chmod(0o644)
        insecure = self.observe(FakeCLI(), state=unlocked)
        self.assertFalse(insecure["state_recorded"])
        self.assertEqual(unlocked.read_text(), "{}")

    def test_cli_subprocess_with_fake_native_binary(self):
        home = self.root / "operator-home"
        fake = home / ".local/bin/claude"
        fake.parent.mkdir(parents=True)
        marker = self.root / "login-called"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"marker = {str(marker)!r}\n"
            "args = sys.argv[1:]\n"
            "if args[:3] == ['auth', 'login', '--claudeai']:\n"
            "    open(marker, 'w').write('yes')\n"
            "    print('RAW_LOGIN_OUTPUT')\n"
            "    sys.exit(0)\n"
            "if args == ['auth', 'status', '--text']:\n"
            "    print('Sign-in ends: between 2030-01-20 and 2030-01-23 (2030-01-23T11:51:55.341Z).')\n"
            "    sys.exit(0)\n"
            "print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', "
            "'email': 'fixture@example.edu', 'loginExpiresAt': '2030-01-23T11:51:55.341Z'}))\n"
        )
        fake.chmod(0o755)
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["XDG_STATE_HOME"] = str(self.root / "state-home")
        env["CLAUDE_CODE_OAUTH_TOKEN"] = "fixture-override"
        script = str(Path(cs.__file__).resolve())
        quiet = subprocess.run([sys.executable, script, "--quiet"], env=env,
                               capture_output=True, text=True, timeout=20)
        self.assertEqual(quiet.returncode, 0, quiet.stderr)
        self.assertIn("status=signed_in", quiet.stdout)
        self.assertNotIn("fixture@example.edu", quiet.stdout + quiet.stderr)
        self.assertNotIn(str(home), quiet.stdout + quiet.stderr)
        self.assertFalse(marker.exists())

        login = subprocess.run([sys.executable, script, "login", "--quiet"], env=env,
                               capture_output=True, text=True, timeout=20)
        self.assertEqual(login.returncode, 0, login.stderr)
        self.assertTrue(marker.exists())
        self.assertIn("RAW_LOGIN_OUTPUT", login.stdout)
        self.assertIn("status=signed_in", login.stdout)
        state_file = self.root / "state-home/opencode/claude-session/state.json"
        self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)
        state_text = state_file.read_text()
        for forbidden in ("fixture@example.edu", "RAW_LOGIN_OUTPUT", str(home), "fixture-override"):
            self.assertNotIn(forbidden, state_text)

    def test_quota_readout_is_optional_and_preserves_unknown(self):
        result = self.observe(FakeCLI())
        quota = result["quota"]
        self.assertIsNotNone(quota)
        self.assertIsNone(quota["observed_at"])
        for window in cq.WINDOWS:
            self.assertEqual(quota["windows"][window], {
                "used_percent": None, "resets_at": None, "source": None,
                "observed_at": None,
            })
        default_line = cs.format_result(result, quiet=True)
        self.assertNotIn("quota.", default_line)
        quiet = cs.format_result(result, quiet=True, show_quota=True)
        for window in cq.WINDOWS:
            self.assertIn(f"quota.{window}=unknown", quiet)
        self.assertNotIn("=0%", quiet)
        human = cs.format_result(result, show_quota=True)
        self.assertIn("Claude quota:", human)
        self.assertIn("five_hour=unknown", human)
        self.assertIn("Claude session:", cs.format_result(result))
        self.assertNotIn("quota.", cs.format_result(result, quiet=True))
        self.assert_clean(result)

    def test_quota_capture_uses_private_sibling_and_cli_readout(self):
        quota_state = self.state.parent / "quota.json"
        captured = cq.capture_statusline(
            {"rate_limits": {
                "five_hour": {"used_percentage": 0, "resets_at": 1893456000},
                "seven_day": {"used_percentage": 42.5},
            }},
            state=quota_state, now=NOW,
        )
        self.assertIsNotNone(captured)
        self.assertEqual(cs.quota_state_path(state=self.state), quota_state)
        result = self.observe(FakeCLI())
        self.assertEqual(result["quota"]["windows"]["five_hour"]["used_percent"], 0.0)
        self.assertEqual(
            result["quota"]["windows"]["five_hour"]["observed_at"],
            "2026-12-24T12:00:00Z",
        )
        self.assertEqual(result["quota"]["windows"]["seven_day"]["used_percent"], 42.5)
        self.assertIsNone(result["quota"]["windows"]["seven_day_opus"]["used_percent"])
        quiet = cs.format_result(result, quiet=True, show_quota=True)
        self.assertIn("status=signed_in", quiet)
        self.assertIn("quota.five_hour=0%", quiet)
        self.assertIn("quota.seven_day=42.5%", quiet)
        self.assertIn("quota.seven_day_opus=unknown", quiet)
        human = cs.format_result(result, show_quota=True)
        self.assertIn("five_hour=0%", human)
        self.assertIn("seven_day_opus=unknown", human)
        self.assertNotIn(str(self.root), quiet + human)
        self.assert_clean(result)

        cq.capture_rate_limit_event(
            {"type": "rate_limit_event", "rate_limit_info": {
                "rate_limit_type": "seven_day_opus", "utilization": 0.5,
                "resets_at": 1893456060,
            }},
            state=quota_state, now=NOW,
        )
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        code = cs.main(
            ["status", "--quiet", "--quota"], run=FakeCLI(), binary=BINARY,
            now=NOW, state=self.state, stdout=self.stdout, stderr=self.stderr,
        )
        self.assertEqual(code, 0)
        output = self.stdout.getvalue()
        self.assertIn("status=signed_in", output)
        self.assertIn("quota.five_hour=0%", output)
        self.assertIn("quota.seven_day_opus=50%", output)
        self.assertIn("quota.seven_day_sonnet=unknown", output)
        self.assertEqual(self.stderr.getvalue(), "")
        self.assert_clean(result)

    def test_quota_expiry_uses_observation_time(self):
        quota_state = self.state.parent / "quota.json"
        reset = int((NOW + timedelta(hours=1)).timestamp())
        cq.capture_statusline(
            {"rate_limits": {"five_hour": {
                "used_percentage": 33, "resets_at": reset,
            }}},
            state=quota_state, now=NOW,
        )
        current = self.observe(FakeCLI(), now=NOW)
        self.assertEqual(current["quota"]["windows"]["five_hour"]["used_percent"], 33.0)
        expired = self.observe(FakeCLI(), now=NOW + timedelta(hours=2))
        self.assertIsNone(expired["quota"]["windows"]["five_hour"]["used_percent"])
        quiet = cs.format_result(expired, quiet=True, show_quota=True)
        self.assertIn("quota.five_hour=unknown", quiet)
        self.assertNotIn("quota.five_hour=33%", quiet)
        self.assert_clean(expired)

    def test_preflight_reads_quota_without_changing_healthy_silence(self):
        quota_state = self.state.parent / "quota.json"
        cq.capture_statusline(
            {"rate_limits": {"five_hour": {"used_percentage": 33}}},
            state=quota_state, now=NOW,
        )
        result = cs.preflight(
            binary=BINARY, run=FakeCLI(), now=NOW, state=self.state, stderr=self.stderr,
        )
        self.assertEqual(result["status"], "signed_in")
        self.assertTrue(result["state_recorded"])
        self.assertEqual(result["quota"]["windows"]["five_hour"]["used_percent"], 33.0)
        self.assertEqual(self.stderr.getvalue(), "")
        self.assert_clean(result)


if __name__ == "__main__":
    unittest.main()
