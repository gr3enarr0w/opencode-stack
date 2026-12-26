import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler

import go_quota

NOW = datetime(2026, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
NOW_TEXT = "2026-01-10T12:00:00Z"
ROLLING_RESET = "2026-01-10T17:00:00Z"
WEEKLY_RESET = "2026-01-17T12:00:00Z"
MONTHLY_RESET = "2026-02-01T00:00:00Z"
SECRET = "fixture-secret-key-never-print"


def usage_payload(**overrides):
    usage = {
        "rolling": {"status": "ok", "percent": 42, "resetsAt": ROLLING_RESET},
        "weekly": {"status": "rate-limited", "percent": 100, "resetsAt": WEEKLY_RESET},
        "monthly": {"status": "ok", "percent": 0, "resetsAt": MONTHLY_RESET},
    }
    for name, value in overrides.items():
        if value is None:
            usage.pop(name, None)
        else:
            usage[name] = value
    return {"usage": usage}


class FakeResponse:
    def __init__(self, body=b"{}", status=200):
        self.body = body
        self.status = status
        self.read_limit = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, limit=-1):
        self.read_limit = limit
        return self.body if limit < 0 else self.body[:limit]


class FakeOpener:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return self.response


def hide_untrusted(value):
    text = json.dumps(value)
    return not any(token in text.lower() for token in ("$", "usd", "dollar", "cost"))


class GoQuotaReportTests(unittest.TestCase):
    def test_valid_report_has_percentages_resets_source_timestamp_and_no_money(self):
        payload = usage_payload()
        payload["observedAt"] = "2026-01-10T11:59:00Z"
        result = go_quota.report(payload, source="fixture:sample.json", now=NOW)
        self.assertTrue(result["redacted"])
        self.assertEqual(result["source"], "fixture:sample.json")
        self.assertEqual(result["observed_at"], "2026-01-10T11:59:00Z")
        self.assertEqual(result["evaluated_at"], NOW_TEXT)
        self.assertEqual(result["max_age_seconds"], 300)
        self.assertEqual((result["state"], result["error"], result["issues"]), ("ok", None, []))
        self.assertIsNone(result["http_status"])
        self.assertIsNone(result["message"])
        self.assertEqual(set(result["usage"]), {"rolling", "weekly", "monthly"})

        rolling = result["usage"]["rolling"]
        self.assertEqual(rolling["window"], "5-hour")
        self.assertEqual((rolling["status"], rolling["state"]), ("ok", "ok"))
        self.assertEqual((rolling["used_percent"], rolling["remaining_percent"]), (42, 58))
        self.assertEqual(rolling["resets_at"], ROLLING_RESET)
        self.assertEqual(rolling["issues"], [])

        weekly = result["usage"]["weekly"]
        self.assertEqual((weekly["status"], weekly["state"]), ("rate-limited", "ok"))
        self.assertEqual((weekly["used_percent"], weekly["remaining_percent"]), (100, 0))

        monthly = result["usage"]["monthly"]
        self.assertEqual((monthly["used_percent"], monthly["remaining_percent"]), (0, 100))
        self.assertTrue(hide_untrusted(result))
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertNotIn("Bearer", json.dumps(result))

    def test_fractional_utc_reset_is_accepted(self):
        payload = usage_payload(rolling={
            "status": "ok", "percent": 1, "resetsAt": "2026-01-10T17:00:00.250Z"})
        result = go_quota.report(payload, now=NOW)
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["usage"]["rolling"]["resets_at"], "2026-01-10T17:00:00.250Z")

    def test_invalid_fields_are_distinct_from_missing_fields(self):
        cases = (
            ("status", "okay", "invalid_status"),
            ("status", None, "invalid_status"),
            ("percent", -1, "invalid_percent"),
            ("percent", 101, "invalid_percent"),
            ("percent", 42.0, "invalid_percent"),
            ("percent", True, "invalid_percent"),
            ("percent", "42", "invalid_percent"),
            ("resetsAt", "2026-01-10T17:00:00+00:00", "invalid_resets_at"),
            ("resetsAt", "2026-01-10T17:00:00", "invalid_resets_at"),
            ("resetsAt", "2026-02-30T17:00:00Z", "invalid_resets_at"),
            ("resetsAt", 123, "invalid_resets_at"),
        )
        for field, value, issue in cases:
            with self.subTest(field=field, value=value):
                rolling = {"status": "ok", "percent": 42, "resetsAt": ROLLING_RESET}
                rolling[field] = value
                result = go_quota.report(usage_payload(rolling=rolling), now=NOW)
                row = result["usage"]["rolling"]
                self.assertEqual(result["state"], "invalid")
                self.assertEqual(result["error"], "invalid_usage")
                self.assertIn(issue, row["issues"])
                if field == "percent":
                    self.assertIsNone(row["used_percent"])
                    self.assertIsNone(row["remaining_percent"])
                else:
                    self.assertEqual((row["used_percent"], row["remaining_percent"]), (42, 58))
                if field == "resetsAt":
                    self.assertIsNone(row["resets_at"])
                self.assertEqual(result["usage"]["weekly"]["state"], "ok")
                self.assertTrue(hide_untrusted(result))

        for field, issue in (("status", "missing_status"), ("percent", "missing_percent"),
                             ("resetsAt", "missing_resets_at")):
            with self.subTest(missing=field):
                rolling = {"status": "ok", "percent": 42, "resetsAt": ROLLING_RESET}
                del rolling[field]
                result = go_quota.report(usage_payload(rolling=rolling), now=NOW)
                row = result["usage"]["rolling"]
                self.assertEqual(row["state"], "missing")
                self.assertEqual(row["issues"], [issue])
                self.assertEqual(result["state"], "missing")
                self.assertEqual(result["error"], "usage_incomplete")

    def test_missing_usage_and_missing_window_shapes(self):
        result = go_quota.report({}, source="stdin", now=NOW)
        self.assertEqual((result["state"], result["error"]), ("missing", "usage_missing"))
        self.assertEqual(result["observed_at"], NOW_TEXT)
        self.assertEqual(result["issues"], ["usage_missing"])
        for row in result["usage"].values():
            self.assertEqual(row["state"], "missing")
            self.assertEqual(row["issues"], ["missing"])
            self.assertIsNone(row["used_percent"])

        result = go_quota.report({"usage": []}, now=NOW)
        self.assertEqual((result["state"], result["error"]), ("invalid", "invalid_usage"))
        self.assertTrue(all(row["state"] == "invalid" for row in result["usage"].values()))

        body = usage_payload(rolling=None)
        result = go_quota.report(body, now=NOW)
        self.assertEqual((result["state"], result["error"]), ("missing", "usage_incomplete"))
        self.assertIn("rolling:missing", result["issues"])
        self.assertEqual(result["usage"]["rolling"]["issues"], ["missing"])
        self.assertIsNone(result["usage"]["rolling"]["used_percent"])
        self.assertEqual(result["usage"]["weekly"]["state"], "ok")

        result = go_quota.report(usage_payload(rolling=["not", "object"]), now=NOW)
        self.assertEqual(result["usage"]["rolling"]["state"], "invalid")
        self.assertEqual(result["usage"]["rolling"]["issues"], ["invalid_window"])
        self.assertEqual(result["state"], "invalid")

        result = go_quota.report([], now=NOW)
        self.assertEqual((result["state"], result["error"]), ("invalid", "invalid_usage"))
        self.assertEqual(result["issues"], ["invalid_usage"])

    def test_expired_quota_window_including_exact_reset_boundary(self):
        result = go_quota.report(usage_payload(rolling={
            "status": "ok", "percent": 42, "resetsAt": NOW_TEXT}), now=NOW)
        row = result["usage"]["rolling"]
        self.assertEqual((row["state"], row["issues"]), ("expired", ["expired"]))
        self.assertEqual((row["used_percent"], row["remaining_percent"]), (42, 58))
        self.assertEqual(row["resets_at"], NOW_TEXT)
        self.assertEqual((result["state"], result["error"]), ("expired", "quota_expired"))
        self.assertEqual(result["usage"]["weekly"]["state"], "ok")

        result = go_quota.report(usage_payload(rolling={
            "status": "ok", "percent": 42, "resetsAt": "2026-01-10T12:00:00.000001Z"}), now=NOW)
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["usage"]["rolling"]["state"], "ok")

    def test_stale_observation_boundary_and_alias(self):
        exactly_max = NOW - timedelta(seconds=300)
        body = usage_payload()
        body["observedAt"] = go_quota.format_utc(exactly_max)
        result = go_quota.report(body, now=NOW, max_age_seconds=300)
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["observed_at"], "2026-01-10T11:55:00Z")

        too_old = NOW - timedelta(seconds=300, microseconds=1)
        body = usage_payload()
        body["observed_at"] = go_quota.format_utc(too_old)
        result = go_quota.report(body, now=NOW, max_age_seconds=300)
        self.assertEqual((result["state"], result["error"]), ("stale", "observation_stale"))
        self.assertEqual(result["observed_at"], "2026-01-10T11:54:59.999999Z")
        self.assertIn("rolling:stale", result["issues"])
        for row in result["usage"].values():
            self.assertEqual(row["state"], "stale")
            self.assertIn("stale", row["issues"])
            self.assertIsNotNone(row["remaining_percent"])

        body = usage_payload()
        result = go_quota.report(body, observed_at=too_old, now=NOW, max_age_seconds=300)
        self.assertEqual(result["state"], "stale")

        body["observedAt"] = NOW_TEXT
        result = go_quota.report(body, observed_at=too_old, now=NOW, max_age_seconds=300)
        self.assertEqual(result["state"], "ok")

    def test_future_or_invalid_observation_is_invalid(self):
        body = usage_payload()
        body["observedAt"] = "2026-01-10T12:00:01Z"
        result = go_quota.report(body, now=NOW)
        self.assertEqual((result["state"], result["error"]), ("invalid", "invalid_observation"))
        self.assertIn("future_observation", result["issues"])
        self.assertTrue(all(row["state"] == "invalid" for row in result["usage"].values()))

        body = usage_payload()
        body["observedAt"] = "2026-01-10T12:00:00+00:00"
        result = go_quota.report(body, now=NOW)
        self.assertEqual((result["state"], result["error"]), ("invalid", "invalid_observation"))
        self.assertIsNone(result["observed_at"])

        body = usage_payload()
        body["observedAt"] = "2026-01-10T11:59:00Z"
        body["observed_at"] = "2026-01-10T11:58:00Z"
        result = go_quota.report(body, now=NOW)
        self.assertEqual((result["state"], result["error"]), ("invalid", "invalid_observation"))
        self.assertIsNone(result["observed_at"])

    def test_report_argument_validation_and_duplicate_json(self):
        for bad in (-1, 1.5, True, "300"):
            with self.subTest(max_age=bad), self.assertRaises(ValueError):
                go_quota.report(usage_payload(), now=NOW, max_age_seconds=bad)
        with self.assertRaises(ValueError):
            go_quota.report(usage_payload(), now=datetime(2026, 1, 10, 12, 0))
        with self.assertRaises(ValueError):
            go_quota.report(usage_payload(), now=NOW, observed_at="not-a-time")
        with self.assertRaises(ValueError):
            go_quota.parse_utc("2026-01-10T12:00:00+00:00")
        with self.assertRaises(ValueError):
            go_quota.load_json('{"usage": {}, "usage": {}}')
        self.assertIsNone(go_quota.NoRedirect().redirect_request(
            None, None, 302, "Found", {}, "https://example.invalid"))


class GoQuotaLiveTests(unittest.TestCase):
    def test_live_requires_environment_key_without_calling_network(self):
        opener = FakeOpener(error=AssertionError("must not open"))
        for env in ({}, {"OPENCODE_API_KEY": ""}, {"OPENCODE_API_KEY": "   "},
                    {"OPENCODE_API_KEY": None}):
            with self.subTest(env=env):
                result = go_quota.live_report(env=env, opener=opener, now=NOW)
                self.assertEqual((result["state"], result["error"]), ("missing", "missing_api_key"))
                self.assertEqual(result["observed_at"], NOW_TEXT)
                self.assertIsNone(result["http_status"])
                self.assertEqual(result["usage"]["rolling"]["used_percent"], None)
                self.assertEqual(opener.calls, [])
                self.assertNotIn(SECRET, json.dumps(result))

    def test_live_success_uses_get_bearer_env_key_and_redacts_output(self):
        body = json.dumps(usage_payload()).encode()
        response = FakeResponse(body)
        opener = FakeOpener(response=response)
        result = go_quota.live_report(
            env={"OPENCODE_API_KEY": SECRET}, opener=opener, now=NOW, timeout=7)
        request, timeout = opener.calls[0]
        self.assertEqual((request.full_url, request.get_method()), (go_quota.URL, "GET"))
        self.assertEqual(request.get_header("Authorization"), "Bearer " + SECRET)
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(timeout, 7)
        self.assertEqual(response.read_limit, go_quota.MAX_RESPONSE_BYTES + 1)
        self.assertNotIn(SECRET, request.full_url)
        self.assertEqual(result["source"], "live:" + go_quota.URL)
        self.assertEqual(result["observed_at"], NOW_TEXT)
        self.assertEqual((result["state"], result["error"]), ("ok", None))
        self.assertEqual(result["usage"]["rolling"]["used_percent"], 42)
        self.assertEqual(result["usage"]["rolling"]["remaining_percent"], 58)
        rendered = json.dumps(result)
        self.assertNotIn(SECRET, rendered)
        self.assertTrue(hide_untrusted(result))

    def test_live_default_opener_disables_proxies_and_redirects(self):
        body = json.dumps(usage_payload()).encode()
        fake = FakeOpener(response=FakeResponse(body))
        with patch.object(go_quota, "build_opener", return_value=fake) as build:
            result = go_quota.live_report(
                env={"OPENCODE_API_KEY": SECRET, "HTTPS_PROXY": "http://127.0.0.1:9"},
                now=NOW)
        self.assertEqual(result["state"], "ok")
        args = build.call_args.args
        self.assertEqual(len(args), 2)
        self.assertIsInstance(args[0], ProxyHandler)
        self.assertEqual(args[0].proxies, {})
        self.assertIsInstance(args[1], go_quota.NoRedirect)
        self.assertIsNone(args[1].redirect_request(None, None, 302, "", {}, "https://evil.invalid"))

    def test_http_errors_401_403_redirect_other_and_secret_redaction(self):
        for code, error in ((401, "invalid_api_key"), (403, "no_go_subscription"),
                            (302, "redirect_blocked"), (429, "http_error"),
                            (500, "http_error")):
            with self.subTest(code=code):
                body = io.BytesIO(("provider body " + SECRET).encode())
                fail = HTTPError(go_quota.URL, code, "error " + SECRET, {}, body)
                opener = FakeOpener(error=fail)
                result = go_quota.live_report(
                    env={"OPENCODE_API_KEY": SECRET}, opener=opener, now=NOW)
                self.assertEqual(result["state"], "http_error")
                self.assertEqual(result["error"], error)
                self.assertEqual(result["http_status"], code)
                self.assertEqual(result["observed_at"], NOW_TEXT)
                self.assertEqual(result["issues"], [error])
                self.assertTrue(all(row["used_percent"] is None
                                    for row in result["usage"].values()))
                rendered = json.dumps(result)
                self.assertNotIn(SECRET, rendered)
                self.assertNotIn("provider body", rendered)
                self.assertTrue(hide_untrusted(result))
                if code == 401:
                    self.assertIn("401", result["message"])
                    self.assertIn("API key", result["message"])
                if code == 403:
                    self.assertIn("403", result["message"])
                    self.assertIn("Go", result["message"])

    def test_non_200_response_network_failures_and_invalid_responses(self):
        opener = FakeOpener(response=FakeResponse(b"{}", status=429))
        result = go_quota.live_report(env={"OPENCODE_API_KEY": SECRET}, opener=opener, now=NOW)
        self.assertEqual((result["state"], result["error"], result["http_status"]),
                         ("http_error", "http_error", 429))

        for failure in (URLError("secret " + SECRET), TimeoutError("secret " + SECRET),
                        OSError("secret " + SECRET)):
            with self.subTest(failure=type(failure).__name__):
                result = go_quota.live_report(
                    env={"OPENCODE_API_KEY": SECRET}, opener=FakeOpener(error=failure), now=NOW)
                self.assertEqual((result["state"], result["error"]),
                                 ("network_error", "network_error"))
                self.assertEqual(result["observed_at"], NOW_TEXT)
                self.assertNotIn(SECRET, json.dumps(result))

        for body, error in ((b"not json " + SECRET.encode(), "invalid_json"),
                            (b"\xff\xfe", "invalid_json"),
                            (b"x" * (go_quota.MAX_RESPONSE_BYTES + 1), "response_too_large")):
            with self.subTest(error=error, size=len(body)):
                result = go_quota.live_report(
                    env={"OPENCODE_API_KEY": SECRET},
                    opener=FakeOpener(response=FakeResponse(body)), now=NOW)
                self.assertEqual((result["state"], result["error"]), ("invalid", error))
                self.assertNotIn(SECRET, json.dumps(result))


class GoQuotaCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.script = Path(__file__).with_name("go_quota.py")

    def run_cli(self, args, *, stdin_text=None, env=None):
        child_env = {**os.environ, **(env or {})}
        return subprocess.run(
            [sys.executable, "-B", str(self.script), *args],
            input=stdin_text, text=True, capture_output=True, env=child_env, timeout=20)

    def test_file_fixture_and_stdin_cli_exit_status_and_source(self):
        fixture = self.root / "valid.json"
        fixture.write_text(json.dumps(usage_payload()), encoding="utf-8")
        done = self.run_cli(["--now", NOW_TEXT, str(fixture)], env={"OPENCODE_API_KEY": SECRET})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr, "")
        result = json.loads(done.stdout)
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["source"], "fixture:" + str(fixture))
        self.assertEqual(result["observed_at"], NOW_TEXT)
        self.assertEqual(result["usage"]["rolling"]["used_percent"], 42)
        self.assertNotIn(SECRET, done.stdout + done.stderr)
        self.assertTrue(hide_untrusted(result))

        done = self.run_cli(["--now", NOW_TEXT], stdin_text=json.dumps(usage_payload()),
                            env={"OPENCODE_API_KEY": SECRET})
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result["source"], result["state"]), ("stdin", "ok"))
        self.assertEqual(result["observed_at"], NOW_TEXT)
        self.assertNotIn(SECRET, done.stdout + done.stderr)

        done = self.run_cli(["--input", "-", "--now", NOW_TEXT],
                            stdin_text=json.dumps(usage_payload()))
        self.assertEqual((done.returncode, json.loads(done.stdout)["source"]), (0, "stdin"))

    def test_cli_invalid_expired_stale_and_missing_input_exit_nonzero(self):
        done = self.run_cli(["--now", NOW_TEXT], stdin_text="{not json")
        self.assertEqual(done.returncode, 1)
        result = json.loads(done.stdout)
        self.assertEqual((result["state"], result["error"]), ("invalid", "invalid_json"))
        self.assertEqual(done.stderr, "")

        expired = usage_payload(rolling={
            "status": "ok", "percent": 10, "resetsAt": NOW_TEXT})
        done = self.run_cli(["--now", NOW_TEXT], stdin_text=json.dumps(expired))
        self.assertEqual(done.returncode, 1)
        result = json.loads(done.stdout)
        self.assertEqual((result["state"], result["error"]), ("expired", "quota_expired"))
        self.assertEqual(result["usage"]["rolling"]["remaining_percent"], 90)

        old = usage_payload()
        old["observedAt"] = "2026-01-10T11:50:00Z"
        done = self.run_cli(["--now", NOW_TEXT], stdin_text=json.dumps(old))
        self.assertEqual(done.returncode, 1)
        result = json.loads(done.stdout)
        self.assertEqual((result["state"], result["error"]), ("stale", "observation_stale"))

        missing = self.root / "missing.json"
        done = self.run_cli(["--now", NOW_TEXT, "--input", str(missing)])
        self.assertEqual(done.returncode, 1)
        result = json.loads(done.stdout)
        self.assertEqual((result["state"], result["error"]), ("missing", "input_missing"))
        self.assertEqual(done.stderr, "")

    def test_local_cli_never_calls_network_and_reports_never_use_key(self):
        stdin = io.StringIO(json.dumps(usage_payload()))
        out, err = io.StringIO(), io.StringIO()
        with patch.object(go_quota, "build_opener", side_effect=AssertionError("network called")):
            code = go_quota.main(
                ["--now", NOW_TEXT], stdin=stdin, stdout=out, stderr=err,
                env={"OPENCODE_API_KEY": SECRET}, now=NOW)
        self.assertEqual(code, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["state"], "ok")
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())
        self.assertTrue(hide_untrusted(result))

    def test_live_cli_missing_key_and_http_errors_do_not_leak_key_to_logs(self):
        opener = FakeOpener(error=AssertionError("network must not run without key"))
        out, err = io.StringIO(), io.StringIO()
        code = go_quota.main(["--live"], stdout=out, stderr=err, env={}, opener=opener, now=NOW)
        self.assertEqual(code, 1)
        result = json.loads(out.getvalue())
        self.assertEqual((result["state"], result["error"]), ("missing", "missing_api_key"))
        self.assertEqual(opener.calls, [])
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())

        fail = HTTPError(go_quota.URL, 401, "Unauthorized " + SECRET, {}, io.BytesIO(b"x"))
        opener = FakeOpener(error=fail)
        out, err = io.StringIO(), io.StringIO()
        code = go_quota.main(
            ["--live"], stdout=out, stderr=err, env={"OPENCODE_API_KEY": SECRET},
            opener=opener, now=NOW)
        self.assertEqual(code, 1)
        result = json.loads(out.getvalue())
        self.assertEqual((result["state"], result["error"], result["http_status"]),
                         ("http_error", "invalid_api_key", 401))
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())

    def test_live_cli_success_output_has_no_secret(self):
        response = FakeResponse(json.dumps(usage_payload()).encode())
        opener = FakeOpener(response=response)
        out, err = io.StringIO(), io.StringIO()
        code = go_quota.main(
            ["--live"], stdout=out, stderr=err, env={"OPENCODE_API_KEY": SECRET},
            opener=opener, now=NOW)
        self.assertEqual(code, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["source"], "live:" + go_quota.URL)
        self.assertEqual(result["observed_at"], NOW_TEXT)
        self.assertEqual(opener.calls[0][0].get_header("Authorization"), "Bearer " + SECRET)
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())

    def test_cli_rejects_conflicting_or_invalid_flags_without_network(self):
        fixture = self.root / "valid.json"
        fixture.write_text(json.dumps(usage_payload()), encoding="utf-8")
        cases = (
            ["--live", str(fixture)],
            ["--live", "--input", "-"],
            ["--live", "--now", NOW_TEXT],
            ["--max-age", "-1"],
            ["--now", "not-a-timestamp"],
            ["--input", str(fixture), str(fixture)],
            ["--api-key", SECRET],
        )
        for args in cases:
            with self.subTest(args=args[0]):
                out = io.StringIO()
                err_text = io.StringIO()
                with contextlib.redirect_stderr(err_text), self.assertRaises(SystemExit) as raised:
                    go_quota.main(args, stdin=io.StringIO("{}"), stdout=out, env={})
                self.assertEqual(raised.exception.code, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertNotIn(SECRET, err_text.getvalue())


if __name__ == "__main__":
    unittest.main()
