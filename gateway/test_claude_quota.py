"""Offline fixtures for Claude subscription quota tracking."""

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

import claude_quota as cq

NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
RESET = 1893456000
SECRETS = ("RAW_EMAIL_SECRET", "RAW_TOKEN_SECRET", "RAW_SESSION_SECRET", "RAW_STATUS_SECRET")


def rate_event(info, **extra):
    return {
        "type": "rate_limit_event",
        "rate_limit_info": info,
        "uuid": "RAW_SESSION_SECRET",
        "session_id": "RAW_SESSION_SECRET",
        "email": "RAW_EMAIL_SECRET",
        "token": "RAW_TOKEN_SECRET",
        **extra,
    }


class QuotaParsingTests(unittest.TestCase):
    def test_rate_limit_event_fraction_types_and_resets(self):
        cases = (
            ("five_hour", 0, 0.0),
            ("seven_day", 0.425, 42.5),
            ("seven_day_opus", 1, 100.0),
            ("seven_day_sonnet", 0.29, 29.0),
        )
        for window, utilization, expected in cases:
            with self.subTest(window=window):
                parsed = cq.parse_rate_limit_event(rate_event({
                    "rate_limit_type": window,
                    "utilization": utilization,
                    "resets_at": RESET,
                }))
                self.assertEqual(parsed, {
                    window: {"used_percent": expected, "resets_at": RESET},
                })

        obj = SimpleNamespace(
            type="rate_limit_event",
            rate_limit_info=SimpleNamespace(
                rate_limit_type="seven_day", utilization=0.5, resets_at=float(RESET),
            ),
        )
        self.assertEqual(cq.parse_rate_limit_event(obj), {
            "seven_day": {"used_percent": 50.0, "resets_at": RESET},
        })

        class RateLimitEvent:
            def __init__(self):
                self.uuid = "RAW_SESSION_SECRET"
                self.rate_limit_info = SimpleNamespace(
                    rate_limit_type="five_hour", utilization=0.25, resets_at=RESET,
                )

        self.assertEqual(cq.parse_rate_limit_event(RateLimitEvent()), {
            "five_hour": {"used_percent": 25.0, "resets_at": RESET},
        })

    def test_rate_limit_event_camel_case_and_status_only(self):
        self.assertEqual(cq.parse_rate_limit_event(rate_event({
            "rateLimitType": "seven_day",
            "utilization": 0.75,
            "resetsAt": RESET,
        })), {
            "seven_day": {"used_percent": 75.0, "resets_at": RESET},
        })
        obj = SimpleNamespace(
            type="rate_limit_event",
            rate_limit_info=SimpleNamespace(
                rateLimitType="five_hour", utilization=0.5, resetsAt=float(RESET),
            ),
        )
        self.assertEqual(cq.parse_rate_limit_event(obj), {
            "five_hour": {"used_percent": 50.0, "resets_at": RESET},
        })
        for info in (
            {"rate_limit_type": "five_hour", "status": "allowed", "resets_at": RESET},
            {"rateLimitType": "five_hour", "status": "allowed", "resetsAt": RESET},
        ):
            with self.subTest(info=info):
                self.assertEqual(cq.parse_rate_limit_event(rate_event(info)), {
                    "five_hour": {"used_percent": None, "resets_at": RESET},
                })
        self.assertIsNone(cq.parse_rate_limit_event(rate_event({"status": "allowed"})))

    def test_rate_limit_event_missing_and_invalid_values_stay_unknown(self):
        self.assertEqual(
            cq.parse_rate_limit_event(rate_event({"rate_limit_type": "five_hour"})),
            {"five_hour": {"used_percent": None, "resets_at": None}},
        )
        for value in (None, -0.1, 1.1, True, False, "0.5", float("nan"), float("inf")):
            with self.subTest(utilization=value):
                parsed = cq.parse_rate_limit_event(rate_event({
                    "rate_limit_type": "five_hour", "utilization": value,
                    "resets_at": RESET,
                }))
                self.assertIsNone(parsed["five_hour"]["used_percent"])
        for value in (None, -1, True, "1798000000", float("nan"), float("inf")):
            with self.subTest(resets_at=value):
                parsed = cq.parse_rate_limit_event(rate_event({
                    "rate_limit_type": "five_hour", "utilization": 0.5,
                    "resets_at": value,
                }))
                self.assertIsNone(parsed["five_hour"]["resets_at"])
        for info in (
            {"rate_limit_type": "overage", "utilization": 0.5},
            {"rate_limit_type": None, "utilization": 0.5},
            {"utilization": 0.5},
            None,
        ):
            self.assertIsNone(cq.parse_rate_limit_event(rate_event(info)))
        self.assertIsNone(cq.parse_rate_limit_event({"type": "assistant"}))
        self.assertIsNone(cq.parse_rate_limit_event(None))
        # Raw SDK metadata is not copied into observations.
        parsed = cq.parse_rate_limit_event(rate_event({
            "rate_limit_type": "five_hour", "utilization": 0.5, "resets_at": RESET,
        }))
        text = json.dumps(parsed)
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    def test_statusline_only_uses_supported_fields_and_never_defaults_zero(self):
        data = {
            "cwd": "/RAW_STATUS_SECRET",
            "model": {"id": "RAW_STATUS_SECRET"},
            "rate_limits": {
                "five_hour": {"used_percentage": 0, "resets_at": RESET},
                "seven_day": {"used_percentage": 37.5},
                "seven_day_opus": {"used_percentage": 99},
            },
        }
        parsed = cq.parse_statusline(data)
        self.assertEqual(parsed, {
            "five_hour": {"used_percent": 0.0, "resets_at": RESET},
            "seven_day": {"used_percent": 37.5, "resets_at": None},
        })
        text = json.dumps(parsed)
        for secret in SECRETS:
            self.assertNotIn(secret, text)

        self.assertIsNone(cq.parse_statusline({"cwd": "x"}))
        self.assertIsNone(cq.parse_statusline({"rate_limits": []}))
        self.assertIsNone(cq.parse_statusline([]))
        self.assertEqual(cq.parse_statusline({"rate_limits": {}}), {})
        self.assertEqual(
            cq.parse_statusline({"rate_limits": {"five_hour": None}}),
            {"five_hour": {"used_percent": None, "resets_at": None}},
        )
        for value in (None, -0.1, 100.1, True, False, "50", float("nan"), float("inf")):
            with self.subTest(used_percentage=value):
                parsed = cq.parse_statusline({
                    "rate_limits": {"five_hour": {"used_percentage": value}},
                })
                self.assertIsNone(parsed["five_hour"]["used_percent"])
        for value in (-1, True, "1798000000", float("nan"), float("inf")):
            with self.subTest(resets_at=value):
                parsed = cq.parse_statusline({
                    "rate_limits": {"seven_day": {"used_percentage": 0, "resets_at": value}},
                })
                self.assertIsNone(parsed["seven_day"]["resets_at"])


class QuotaStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "private/quota.json"

    def test_missing_readout_is_unknown_and_capture_preserves_unknown(self):
        initial = cq.readout(state=self.state)
        self.assertIsNone(initial["observed_at"])
        for window in cq.WINDOWS:
            self.assertEqual(initial["windows"][window], {
                "used_percent": None, "resets_at": None, "source": None,
                "observed_at": None,
            })
        quiet = cq.format_readout(initial, quiet=True)
        for window in cq.WINDOWS:
            self.assertIn(f"{window}=unknown", quiet)
            self.assertIn(f"{window}.resets_at=unknown", quiet)
            self.assertIn(f"{window}.observed_at=unknown", quiet)
        self.assertNotIn("=0%", quiet)
        human = cq.format_readout(initial)
        self.assertIn("Claude quota:", human)
        self.assertIn("five_hour=unknown", human)
        self.assertNotIn("0%", human)

        captured = cq.capture_statusline(
            {"rate_limits": {"five_hour": {"used_percentage": 0, "resets_at": RESET}}},
            state=self.state, now=NOW,
        )
        self.assertIsNotNone(captured)
        self.assertTrue(self.state.exists())
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)
        self.assertEqual(captured["observed_at"], "2026-12-24T12:00:00Z")
        self.assertEqual(captured["windows"]["five_hour"], {
            "used_percent": 0.0, "resets_at": RESET, "source": "statusline",
            "observed_at": "2026-12-24T12:00:00Z",
        })
        for window in ("seven_day", "seven_day_opus", "seven_day_sonnet"):
            self.assertEqual(captured["windows"][window], {
                "used_percent": None, "resets_at": None, "source": None,
                "observed_at": None,
            })
        saved = json.loads(self.state.read_text())
        self.assertEqual(saved["schema"], cq.STATE_SCHEMA)
        self.assertEqual(set(saved["windows"]), {"five_hour"})

        later = NOW + timedelta(hours=1)
        merged = cq.capture_rate_limit_event(
            rate_event({
                "rate_limit_type": "seven_day_opus",
                "utilization": 0.25,
                "resets_at": RESET + 60,
            }),
            state=self.state, now=later,
        )
        self.assertEqual(merged["windows"]["five_hour"], captured["windows"]["five_hour"])
        self.assertEqual(merged["windows"]["seven_day_opus"], {
            "used_percent": 25.0, "resets_at": RESET + 60, "source": "rate_limit_event",
            "observed_at": "2026-12-24T13:00:00Z",
        })
        self.assertIsNone(merged["windows"]["seven_day"]["used_percent"])
        self.assertIsNone(merged["windows"]["seven_day"]["observed_at"])
        saved = json.loads(self.state.read_text())
        for secret in SECRETS:
            self.assertNotIn(secret, self.state.read_text())

        merged = cq.capture_statusline(
            {"rate_limits": {"seven_day": {"used_percentage": 100}}},
            state=self.state, now=later,
        )
        self.assertEqual(merged["windows"]["seven_day"], {
            "used_percent": 100.0, "resets_at": None, "source": "statusline",
            "observed_at": "2026-12-24T13:00:00Z",
        })
        self.assertEqual(merged["windows"]["seven_day_opus"]["used_percent"], 25.0)
        quiet = cq.format_readout(merged, quiet=True)
        self.assertIn("five_hour=0%", quiet)
        self.assertIn("seven_day=100%", quiet)
        self.assertIn("seven_day_opus=25%", quiet)
        self.assertIn("seven_day_sonnet=unknown", quiet)
        human = cq.format_readout(merged)
        self.assertIn("five_hour=0%", human)
        self.assertIn("seven_day_opus=25%", human)

        missing = cq.capture_rate_limit_event(
            rate_event({"rate_limit_type": "five_hour"}),
            state=self.state, now=later,
        )
        self.assertEqual(missing["windows"]["five_hour"], {
            "used_percent": None, "resets_at": None, "source": "rate_limit_event",
            "observed_at": "2026-12-24T13:00:00Z",
        })
        self.assertEqual(missing["windows"]["seven_day"]["used_percent"], 100.0)

    def test_window_expiry_and_independent_freshness(self):
        first_reset = int((NOW + timedelta(hours=2)).timestamp())
        second_reset = int((NOW + timedelta(hours=5)).timestamp())
        t2 = NOW + timedelta(hours=1)
        captured_first = cq.capture_statusline(
            {"rate_limits": {"five_hour": {
                "used_percentage": 12, "resets_at": first_reset,
            }}},
            state=self.state, now=NOW,
        )
        self.assertEqual(
            captured_first["windows"]["five_hour"]["observed_at"],
            "2026-12-24T12:00:00Z",
        )
        cq.capture_statusline(
            {"rate_limits": {"seven_day": {
                "used_percentage": 34, "resets_at": second_reset,
            }}},
            state=self.state, now=t2,
        )
        cq.capture_rate_limit_event(
            rate_event({
                "rate_limit_type": "seven_day_opus",
                "utilization": 0.5,
            }),
            state=self.state, now=NOW,
        )
        current = cq.readout(state=self.state, now=t2)
        self.assertEqual(current["observed_at"], "2026-12-24T13:00:00Z")
        self.assertEqual(current["windows"]["five_hour"], {
            "used_percent": 12.0, "resets_at": first_reset,
            "source": "statusline", "observed_at": "2026-12-24T12:00:00Z",
        })
        self.assertEqual(current["windows"]["seven_day"], {
            "used_percent": 34.0, "resets_at": second_reset,
            "source": "statusline", "observed_at": "2026-12-24T13:00:00Z",
        })
        saved = json.loads(self.state.read_text())
        self.assertEqual(
            saved["windows"]["five_hour"]["observed_at"], "2026-12-24T12:00:00Z",
        )
        self.assertEqual(
            saved["windows"]["seven_day"]["observed_at"], "2026-12-24T13:00:00Z",
        )

        at_reset = cq.readout(
            state=self.state,
            now=datetime.fromtimestamp(first_reset, tz=timezone.utc),
        )
        self.assertEqual(
            at_reset["windows"]["five_hour"],
            cq.unknown_readout()["windows"]["five_hour"],
        )
        self.assertEqual(at_reset["windows"]["seven_day"]["used_percent"], 34.0)

        later = cq.readout(state=self.state, now="2026-12-24T15:00:00Z")
        self.assertEqual(
            later["windows"]["five_hour"],
            cq.unknown_readout()["windows"]["five_hour"],
        )
        self.assertEqual(later["windows"]["seven_day"], {
            "used_percent": 34.0, "resets_at": second_reset,
            "source": "statusline", "observed_at": "2026-12-24T13:00:00Z",
        })
        self.assertEqual(later["windows"]["seven_day_opus"], {
            "used_percent": 50.0, "resets_at": None, "source": "rate_limit_event",
            "observed_at": "2026-12-24T12:00:00Z",
        })
        quiet = cq.format_readout(later, quiet=True)
        self.assertIn("five_hour=unknown", quiet)
        self.assertNotIn("five_hour=12%", quiet)
        self.assertIn("seven_day=34%", quiet)
        self.assertIn("seven_day.observed_at=2026-12-24T13:00:00Z", quiet)

    def test_actual_sdk_status_only_stays_unknown(self):
        captured = cq.capture_rate_limit_event(rate_event({
            "rateLimitType": "five_hour",
            "status": "allowed",
            "resetsAt": RESET,
        }), state=self.state, now=NOW)
        self.assertEqual(captured["windows"]["five_hour"], {
            "used_percent": None, "resets_at": RESET,
            "source": "rate_limit_event", "observed_at": "2026-12-24T12:00:00Z",
        })
        quiet = cq.format_readout(captured, quiet=True)
        self.assertIn("five_hour=unknown", quiet)
        self.assertNotIn("five_hour=0%", quiet)
        saved = json.loads(self.state.read_text())
        self.assertIsNone(saved["windows"]["five_hour"]["used_percent"])

    def test_no_observation_does_not_write_state(self):
        self.assertIsNone(cq.capture_statusline({"rate_limits": {}}, state=self.state, now=NOW))
        self.assertIsNone(cq.capture_statusline({"no": "limits"}, state=self.state, now=NOW))
        self.assertIsNone(cq.capture_rate_limit_event(
            {"type": "assistant", "message": "RAW_SESSION_SECRET"}, state=self.state, now=NOW,
        ))
        self.assertIsNone(cq.capture_rate_limit_events([], state=self.state, now=NOW))
        self.assertFalse(self.state.exists())

    def test_event_stream_ignores_other_events_and_keeps_latest_window(self):
        events = [
            {"type": "assistant", "token": "RAW_TOKEN_SECRET"},
            rate_event({
                "rate_limit_type": "five_hour", "utilization": 0.4, "resets_at": RESET,
            }),
            rate_event({
                "rate_limit_type": "five_hour", "utilization": 0.6, "resets_at": RESET + 10,
            }),
            rate_event({
                "rate_limit_type": "seven_day", "utilization": 0.2, "resets_at": RESET + 20,
            }),
        ]
        result = cq.capture_rate_limit_events(events, state=self.state, now=NOW)
        self.assertEqual(result["windows"]["five_hour"], {
            "used_percent": 60.0, "resets_at": RESET + 10, "source": "rate_limit_event",
            "observed_at": "2026-12-24T12:00:00Z",
        })
        self.assertEqual(result["windows"]["seven_day"], {
            "used_percent": 20.0, "resets_at": RESET + 20, "source": "rate_limit_event",
            "observed_at": "2026-12-24T12:00:00Z",
        })
        self.assertIsNone(result["windows"]["seven_day_opus"]["used_percent"])
        self.assertIsNone(result["windows"]["seven_day_sonnet"]["observed_at"])
        text = self.state.read_text()
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    def test_unsafe_or_corrupt_state_is_never_silently_trusted(self):
        target = self.root / "victim"
        target.write_text("do not overwrite")
        link = self.root / "link/quota.json"
        link.parent.mkdir()
        link.symlink_to(target)
        self.assertIsNone(cq.readout(state=link)["windows"]["five_hour"]["used_percent"])
        with self.assertRaises(ValueError):
            cq.capture_statusline(
                {"rate_limits": {"five_hour": {"used_percentage": 10}}},
                state=link, now=NOW,
            )
        self.assertEqual(target.read_text(), "do not overwrite")
        self.assertTrue(link.is_symlink())

        open_file = self.root / "open.json"
        open_file.write_text("{}")
        open_file.chmod(0o644)
        with self.assertRaises(ValueError):
            cq.capture_statusline(
                {"rate_limits": {"five_hour": {"used_percentage": 10}}},
                state=open_file, now=NOW,
            )
        self.assertEqual(open_file.read_text(), "{}")

        corrupt = self.root / "corrupt.json"
        corrupt.write_text("not json RAW_TOKEN_SECRET")
        corrupt.chmod(0o600)
        read = cq.readout(state=corrupt)
        self.assertIsNone(read["windows"]["five_hour"]["used_percent"])
        self.assertNotIn("RAW_TOKEN_SECRET", cq.format_readout(read))
        written = cq.capture_statusline(
            {"rate_limits": {"five_hour": {"used_percentage": 12}}},
            state=corrupt, now=NOW,
        )
        self.assertEqual(written["windows"]["five_hour"]["used_percent"], 12.0)
        self.assertNotIn("RAW_TOKEN_SECRET", corrupt.read_text())
        self.assertEqual(stat.S_IMODE(corrupt.stat().st_mode), 0o600)


class QuotaCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "private/quota.json"

    def test_main_status_uses_injected_now_for_expiry(self):
        reset = int((NOW + timedelta(hours=1)).timestamp())
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["capture", "--source", "statusline", "--quiet"],
            stdin=io.StringIO(json.dumps({
                "rate_limits": {"five_hour": {
                    "used_percentage": 42.5, "resets_at": reset,
                }},
            })),
            stdout=out, stderr=err, state=self.state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertIn("five_hour=42.5%", out.getvalue())

        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["status", "--quiet"], stdout=out, stderr=err,
            state=self.state, now=NOW + timedelta(hours=2),
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("five_hour=unknown", out.getvalue())
        self.assertNotIn("five_hour=42.5%", out.getvalue())

    def test_main_status_capture_and_fixed_errors(self):
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(["status", "--quiet"], stdout=out, stderr=err, state=self.state)
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("five_hour=unknown", out.getvalue())
        self.assertNotIn("=0%", out.getvalue())

        secret_payload = {
            "email": "RAW_EMAIL_SECRET",
            "token": "RAW_TOKEN_SECRET",
            "rate_limits": {"five_hour": {"used_percentage": 42.5, "resets_at": RESET}},
        }
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["capture", "--source", "statusline", "--quiet"],
            stdin=io.StringIO(json.dumps(secret_payload)),
            stdout=out, stderr=err, state=self.state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("five_hour=42.5%", out.getvalue())
        self.assertIn("seven_day=unknown", out.getvalue())
        for secret in SECRETS:
            self.assertNotIn(secret, out.getvalue() + err.getvalue())
            self.assertNotIn(secret, self.state.read_text())

        lines = "\n".join([
            json.dumps({"type": "assistant", "message": "RAW_SESSION_SECRET"}),
            json.dumps(rate_event({
                "rate_limit_type": "seven_day_opus",
                "utilization": 0.5,
                "resets_at": RESET,
            })),
        ])
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["capture", "--source", "rate-limit-event", "--quiet"],
            stdin=io.StringIO(lines), stdout=out, stderr=err, state=self.state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertIn("seven_day_opus=50%", out.getvalue())
        self.assertIn("five_hour=42.5%", out.getvalue())
        saved = json.loads(self.state.read_text())
        self.assertEqual(saved["windows"]["seven_day_opus"]["source"], "rate_limit_event")

        before = self.state.read_text()
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["capture", "--source", "statusline"],
            stdin=io.StringIO("{not json RAW_TOKEN_SECRET"), stdout=out, stderr=err,
            state=self.state, now=NOW,
        )
        self.assertEqual(code, 1)
        self.assertNotIn("RAW_TOKEN_SECRET", out.getvalue() + err.getvalue())
        self.assertIn("capture failed", err.getvalue())
        self.assertEqual(self.state.read_text(), before)

        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["capture", "--source", "statusline"],
            stdin=io.StringIO(json.dumps({"rate_limits": {}})),
            stdout=out, stderr=err, state=self.state, now=NOW,
        )
        self.assertEqual(code, 1)
        self.assertIn("no supported quota observation", err.getvalue())
        self.assertEqual(self.state.read_text(), before)

        input_file = self.root / "statusline.json"
        input_file.write_text(json.dumps({
            "rate_limits": {"seven_day": {"used_percentage": 12}},
        }))
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["capture", "--source", "statusline", "--quiet", "--input", str(input_file)],
            stdout=out, stderr=err, state=self.state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertIn("seven_day=12%", out.getvalue())
        self.assertIn("seven_day_opus=50%", out.getvalue())

        out, err = io.StringIO(), io.StringIO()
        code = cq.main(["status"], stdout=out, stderr=err, state=self.state)
        self.assertEqual(code, 0)
        self.assertIn("Claude quota:", out.getvalue())
        self.assertIn("seven_day=12%", out.getvalue())

    def test_statusline_command_capture_short_line_and_no_leaks(self):
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["statusline"], stdin=io.StringIO(""), stdout=out, stderr=err,
            state=self.state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(out.getvalue(), "Claude 5h unknown | 7d unknown\n")
        self.assertFalse(self.state.exists())

        payload = {
            "cwd": "/RAW_STATUS_SECRET/path",
            "prompt": "RAW_SESSION_SECRET",
            "token": "RAW_TOKEN_SECRET",
            "email": "RAW_EMAIL_SECRET",
            "rate_limits": {
                "five_hour": {"used_percentage": 25, "resets_at": RESET},
                "seven_day": {"used_percentage": 30.5},
                "seven_day_opus": {"used_percentage": 88},
            },
        }
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["statusline"], stdin=io.StringIO(json.dumps(payload)),
            stdout=out, stderr=err, state=self.state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(out.getvalue(), "Claude 5h 25% | 7d 30.5%\n")
        self.assertTrue(self.state.exists())
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)
        state_text = self.state.read_text()
        saved = json.loads(state_text)
        self.assertEqual(set(saved["windows"]), {"five_hour", "seven_day"})
        for secret in SECRETS:
            self.assertNotIn(secret, out.getvalue() + err.getvalue() + state_text)

        before = state_text
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["statusline"], stdin=io.StringIO("{invalid RAW_TOKEN_SECRET"),
            stdout=out, stderr=err, state=self.state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(out.getvalue(), "Claude 5h 25% | 7d 30.5%\n")
        self.assertEqual(self.state.read_text(), before)
        self.assertNotIn("RAW_TOKEN_SECRET", out.getvalue() + err.getvalue())

        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["statusline"], stdin=io.StringIO("{" + " " * cq.CAPTURE_LIMIT),
            stdout=out, stderr=err, state=self.state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(out.getvalue(), "Claude 5h 25% | 7d 30.5%\n")
        self.assertEqual(self.state.read_text(), before)

    def test_statusline_command_unknown_when_absent_or_expired(self):
        reset = int((NOW + timedelta(hours=1)).timestamp())
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["statusline"],
            stdin=io.StringIO(json.dumps({"rate_limits": {
                "five_hour": {"used_percentage": 40, "resets_at": reset},
                "seven_day": {"used_percentage": 60},
            }})),
            stdout=out, stderr=err, state=self.state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "Claude 5h 40% | 7d 60%\n")

        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["statusline"], stdin=io.StringIO(json.dumps({"rate_limits": {}})),
            stdout=out, stderr=err, state=self.state, now=NOW + timedelta(hours=2),
        )
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "Claude 5h unknown | 7d 60%\n")

        missing = self.root / "other/state/quota.json"
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["statusline"],
            stdin=io.StringIO(json.dumps({
                "prompt": "RAW_SESSION_SECRET", "rate_limits": {},
            })),
            stdout=out, stderr=err, state=missing, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "Claude 5h unknown | 7d unknown\n")
        self.assertFalse(missing.exists())
        self.assertNotIn("RAW_SESSION_SECRET", out.getvalue() + err.getvalue())

    def test_statusline_command_state_errors_stay_unknown(self):
        target = self.root / "victim"
        target.write_text("do not overwrite RAW_SESSION_SECRET")
        link = self.root / "link/quota.json"
        link.parent.mkdir()
        link.symlink_to(target)
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["statusline"],
            stdin=io.StringIO(json.dumps({
                "prompt": "RAW_SESSION_SECRET",
                "rate_limits": {"five_hour": {"used_percentage": 25}},
            })),
            stdout=out, stderr=err, state=link, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(out.getvalue(), "Claude 5h unknown | 7d unknown\n")
        self.assertEqual(target.read_text(), "do not overwrite RAW_SESSION_SECRET")
        self.assertTrue(link.is_symlink())
        self.assertNotIn("RAW_SESSION_SECRET", out.getvalue() + err.getvalue())

        directory_state = self.root / "dir"
        directory_state.mkdir()
        out, err = io.StringIO(), io.StringIO()
        code = cq.main(
            ["statusline"],
            stdin=io.StringIO(json.dumps({"rate_limits": {
                "seven_day": {"used_percentage": 50},
            }})),
            stdout=out, stderr=err, state=directory_state, now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(out.getvalue(), "Claude 5h unknown | 7d unknown\n")

    def test_cli_statusline_subprocess_isolated_state(self):
        home = self.root / "home"
        home.mkdir()
        xdg = self.root / "state-home"
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["XDG_STATE_HOME"] = str(xdg)
        script = str(Path(cq.__file__).resolve())
        state_file = xdg / "opencode" / "claude-session" / "quota.json"

        initial = subprocess.run(
            [sys.executable, "-B", script, "statusline"],
            input="", env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(initial.returncode, 0, initial.stderr)
        self.assertEqual(initial.stdout, "Claude 5h unknown | 7d unknown\n")
        self.assertEqual(initial.stderr, "")
        self.assertFalse(state_file.exists())

        payload = {
            "cwd": "/RAW_STATUS_SECRET",
            "prompt": "RAW_SESSION_SECRET",
            "token": "RAW_TOKEN_SECRET",
            "email": "RAW_EMAIL_SECRET",
            "rate_limits": {
                "five_hour": {"used_percentage": 25},
                "seven_day": {"used_percentage": 30},
            },
        }
        captured = subprocess.run(
            [sys.executable, "-B", script, "statusline"],
            input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(captured.returncode, 0, captured.stderr)
        self.assertEqual(captured.stdout, "Claude 5h 25% | 7d 30%\n")
        self.assertEqual(captured.stderr, "")
        self.assertTrue(state_file.exists())
        self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(state_file.parent.stat().st_mode), 0o700)
        state_text = state_file.read_text()
        for secret in SECRETS:
            self.assertNotIn(secret, captured.stdout + captured.stderr + state_text)

        invalid = subprocess.run(
            [sys.executable, "-B", script, "statusline"],
            input="{bad RAW_TOKEN_SECRET", env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(invalid.returncode, 0, invalid.stderr)
        self.assertEqual(invalid.stdout, "Claude 5h 25% | 7d 30%\n")
        self.assertEqual(invalid.stderr, "")
        self.assertNotIn("RAW_TOKEN_SECRET", invalid.stdout + invalid.stderr)
        self.assertEqual(state_file.read_text(), state_text)

    def test_cli_subprocess_isolated_state_and_exit_status(self):
        home = self.root / "home"
        home.mkdir()
        xdg = self.root / "state-home"
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["XDG_STATE_HOME"] = str(xdg)
        script = str(Path(cq.__file__).resolve())
        state_file = xdg / "opencode" / "claude-session" / "quota.json"

        status = subprocess.run(
            [sys.executable, "-B", script, "status", "--quiet"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("five_hour=unknown", status.stdout)
        self.assertNotIn("=0%", status.stdout)
        self.assertFalse(state_file.exists())

        payload = {
            "email": "RAW_EMAIL_SECRET",
            "token": "RAW_TOKEN_SECRET",
            "rate_limits": {
                "five_hour": {"used_percentage": 0, "resets_at": RESET},
                "seven_day": {"used_percentage": 25.5},
            },
        }
        capture = subprocess.run(
            [sys.executable, "-B", script, "capture", "--source", "statusline", "--quiet"],
            input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(capture.returncode, 0, capture.stderr)
        self.assertIn("five_hour=0%", capture.stdout)
        self.assertIn("seven_day=25.5%", capture.stdout)
        self.assertTrue(state_file.exists())
        self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(state_file.parent.stat().st_mode), 0o700)
        for secret in SECRETS:
            self.assertNotIn(secret, capture.stdout + capture.stderr)
            self.assertNotIn(secret, state_file.read_text())

        status = subprocess.run(
            [sys.executable, "-B", script, "status", "--quiet"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("five_hour=0%", status.stdout)
        self.assertIn("seven_day=25.5%", status.stdout)
        self.assertIn("seven_day_opus=unknown", status.stdout)

        before = state_file.read_text()
        bad = subprocess.run(
            [sys.executable, "-B", script, "capture", "--source", "statusline"],
            input="{bad RAW_TOKEN_SECRET", env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(bad.returncode, 1)
        self.assertNotIn("RAW_TOKEN_SECRET", bad.stdout + bad.stderr)
        self.assertEqual(state_file.read_text(), before)


if __name__ == "__main__":
    unittest.main()
