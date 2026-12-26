"""Guard the boundary between OpenCode's background requests and visible chat."""
import io
import json
from types import SimpleNamespace
from pathlib import Path
import os
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from opencode import test_cli_ux as ux


class MiniTerminalTests(unittest.TestCase):
    def post(self, messages):
        data = json.dumps({"model": "work", "messages": messages}).encode()
        server = SimpleNamespace(calls=[])
        handler = SimpleNamespace(server=server, rfile=io.BytesIO(data), wfile=io.BytesIO(),
                                  headers={"Content-Length": str(len(data)), "Authorization": "Bearer " + ux.KEY},
                                  send_response=Mock(), send_header=Mock(), end_headers=Mock())
        with patch.object(ux.time, "sleep"):
            ux.Provider.do_POST(handler)
        return server.calls, handler.wfile.getvalue()

    def test_title_cannot_supply_the_first_answer(self):
        title = f"Here is the first message of the conversation:\n\n<message>\n{ux.ALPHA}\n</message>"
        calls, response = self.post([{"role": "user", "content": title}])
        self.assertEqual(calls, [])
        self.assertNotIn(ux.FIRST.encode(), response)

    def test_followup_requires_actual_history(self):
        beta = {"role": "user", "content": ux.BETA}
        calls, _ = self.post([{"role": "user", "content": "quoted " + ux.ALPHA}, beta])
        self.assertEqual(calls, [("work", ux.SECOND, False, True)])
        alpha = {"role": "user", "content": [{"type": "text", "text": ux.ALPHA}]}
        calls, response = self.post([alpha, beta])
        self.assertEqual(calls, [("work", ux.SECOND, False, True)])
        self.assertNotIn(ux.SECOND.encode(), response)
        calls, _ = self.post([alpha, {"role": "assistant", "content": ux.FIRST}, beta])
        self.assertEqual(calls, [("work", ux.SECOND, True, True)])

    def test_mini_waits_for_visible_reply_and_its_own_turn_summary(self):
        marker = ux.FIRST.encode()
        footer = "Build · Work · Local Gateway".encode()
        summary = "Build · Work · 198ms".encode()
        self.assertFalse(ux.mini_turn_complete(summary, marker))
        self.assertFalse(ux.mini_turn_complete(summary + marker + footer, marker))
        self.assertTrue(ux.mini_turn_complete(footer + marker + summary, marker))
        self.assertTrue(ux.mini_turn_complete(marker + summary.lower(), marker, b"work"))
        self.assertFalse(ux.mini_turn_complete(marker + summary, marker, b"another-route"))

    def test_redraw_requires_a_new_summary_and_exact_model(self):
        marker = b"reply"
        summary = " Work · 12ms".encode()
        self.assertFalse(ux.mini_turn_complete(marker + summary + marker, marker))
        self.assertFalse(ux.mini_turn_complete(marker + " OverWork · 12ms".encode(), marker))
        self.assertTrue(ux.mini_turn_complete(marker + summary + marker + summary, marker))
        self.assertTrue(ux.mini_turn_complete(marker + " A+B · 1s".encode(), marker, b"A+B"))

    def test_gateway_requires_loopback_and_a_real_route(self):
        from opencode.fixture_proxy import proxy
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError, "loopback"):
            with proxy(Path(tmp), "https://example.invalid/v1", "fake"):
                self.fail("External route was accepted")

    def test_live_mini_rejects_unlisted_alias_before_launch(self):
        from opencode import live_mini
        env = {"OPENCODE_TEST_GATEWAY": "http://127.0.0.1:4412/v1", "OPENCODE_TEST_KEY": "synthetic",
               "OPENCODE_TEST_BINARY": "/fixture/opencode", "OPENCODE_TEST_MODEL": "work"}
        with patch.dict(live_mini.os.environ, env), patch.object(live_mini, "HTTPConnection") as connection, \
                patch.object(live_mini, "terminal") as terminal:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.read = io.BytesIO(b'{"data":[{"id":"different"}]}').read
            with self.assertRaisesRegex(SystemExit, "unavailable"):
                live_mini.main()
            terminal.assert_not_called()

    def test_terminal_startup_flags_match_each_mode(self):
        for mode, expected in (
            ("tui", ["--standalone", "--prompt", ux.ALPHA]),
            ("interactive", ["--standalone"]),
            ("mini", ["mini", "--standalone", "--prompt", ux.ALPHA]),
            ("mini-stream", ["mini", "--standalone", "--prompt", ux.ALPHA]),
        ):
            with self.subTest(mode=mode):
                self.assertEqual(ux.terminal_flags(mode), expected)

    def test_missing_terminal_reply_reports_request_and_render_status(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ux.subprocess, "Popen") as launch, \
                patch.object(ux.select, "select", return_value=([], [], [])), patch("builtins.print"):
            root = Path(tmp)
            calls = root / "requests"
            calls.write_text("background\n" + ux.ALPHA + "\n")
            launch.return_value.poll.return_value = 1
            with self.assertRaisesRegex(AssertionError, "Missing visible reply") as error:
                ux.terminal(["cli", "mini", "--prompt", ux.ALPHA], root, {}, calls)
            self.assertIn(ux.ALPHA, str(error.exception))
            self.assertIn("assistant UI commit=False", str(error.exception))

    def test_mini_frame_on_closed_pty_is_redacted_and_turn_specific(self):
        from opencode.diagnose_mini import evidence
        import errno
        from contextlib import redirect_stdout

        summary = " Work · 14ms".encode()
        first = ux.FIRST.encode() + summary
        # A prior summary and a redrawn reply split by ANSI cannot pass.
        second = b"private-value" + summary + ux.SECOND[:3].encode() + b"\033[0m" + ux.SECOND[3:].encode()
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, patch.object(ux.subprocess, "Popen") as launch, \
                patch.object(ux.select, "select", return_value=([1], [], [])), \
                patch.object(ux.os, "read", side_effect=[first, second, OSError(errno.EIO, "closed")]), \
                patch.object(ux.os, "write"), patch.object(ux.time, "sleep"), redirect_stdout(output):
            launch.return_value.poll.return_value = 1
            with self.assertRaisesRegex(AssertionError, "Missing turn summary") as error:
                ux.terminal(["cli", "mini", "--prompt", ux.ALPHA], Path(tmp), {}, [])
        self.assertNotIn("private-value", output.getvalue() + str(error.exception))
        frame = evidence(output.getvalue().encode())["frame"]
        self.assertEqual((frame["turn"], frame["reads"], frame["eof"]), (2, 1, 1))
        self.assertEqual(frame["raw_bytes"], len(second))
        self.assertEqual((frame["raw_hits"], frame["stripped_hits"]), (0, 1))
        self.assertEqual((frame["prior_summaries"], frame["later_summaries"]), (1, 0))
        frame["extra"] = "private-value"
        row = evidence(b"MINI_FRAME " + json.dumps(frame).encode())
        self.assertNotIn("private-value", json.dumps(row))
        frame["reads"] = "private-value"
        self.assertIsNone(evidence(b"MINI_FRAME " + json.dumps(frame).encode())["frame"])

    def test_failed_mini_turn_replays_cursor_addressed_reply(self):
        from contextlib import redirect_stdout
        from opencode.diagnose_mini import suite_evidence
        from opencode.test_parallel_cli import report_worker

        marker = ux.SECOND.encode()
        # The terminal keeps the prefix in its cells and rewrites only the suffix.
        # If the synchronized redraw never closes, the reply is not painted.
        base = b"\x1b[5;1H" + marker[:3] + b"private-old"
        update = b"\x1b[?2026h\x1b[5;4H\x1b[K" + marker[3:]
        first = ux.FIRST.encode() + " Work · 14ms".encode() + base
        for closed in (True, False):
            with self.subTest(closed=closed):
                chunks = [first, update]
                if closed:
                    chunks.extend([b"\x1b[?20", b"26l\x1b[2J"])
                worker = io.StringIO()
                with tempfile.TemporaryDirectory() as tmp, patch.object(ux.subprocess, "Popen") as launch, \
                        patch.object(ux.select, "select", return_value=([1], [], [])), \
                        patch.object(ux.os, "read", side_effect=[*chunks, b""]), \
                        patch.object(ux.os, "write"), patch.object(ux.time, "sleep"), redirect_stdout(worker):
                    launch.return_value.poll.return_value = 1
                    with self.assertRaisesRegex(AssertionError, "Missing visible reply"):
                        ux.terminal(["cli", *ux.terminal_flags("mini-stream")], Path(tmp), {}, [])
                report = io.StringIO()
                with redirect_stdout(report):
                    report_worker(6, 1, "exited", worker.getvalue().encode())
                row = suite_evidence(report.getvalue().encode())["sessions"][0]
                self.assertEqual((row["exit"], row["frame"]["stripped_hits"]), (1, 0))
                self.assertIs(row["frame"]["screen_reply_seen"], closed)
                self.assertEqual(row["failure"], "screen-reply-without-text-match" if closed else "missing-visible-reply")
                self.assertNotIn("private-old", worker.getvalue() + report.getvalue())

    def test_failed_mini_turn_retains_only_recent_pty_read_metadata(self):
        from contextlib import redirect_stdout
        from itertools import count
        from opencode.diagnose_mini import suite_evidence
        from opencode.test_parallel_cli import report_worker

        first = ux.FIRST.encode() + " Work · 14ms".encode()
        # Distinct sizes make it possible to check chronology and truncation.
        reads = [b"private-value" + b"x" * i for i in range(12)]
        worker = io.StringIO()
        clock = count(0, 0.125)
        with tempfile.TemporaryDirectory() as tmp, patch.object(ux.subprocess, "Popen") as launch, \
                patch.object(ux.select, "select", return_value=([1], [], [])), \
                patch.object(ux.os, "read", side_effect=[first, *reads, b""]), \
                patch.object(ux.os, "write"), patch.object(ux.time, "sleep"), \
                patch.object(ux.time, "monotonic", side_effect=lambda: next(clock)), redirect_stdout(worker):
            launch.return_value.poll.return_value = 1
            with self.assertRaisesRegex(AssertionError, "Missing visible reply"):
                ux.terminal(["cli", *ux.terminal_flags("mini-stream")], Path(tmp), {}, [])

        report = io.StringIO()
        with redirect_stdout(report):
            report_worker(6, 1, "exited", worker.getvalue().encode())
        row = suite_evidence(report.getvalue().encode())["sessions"][0]
        self.assertEqual((row["exit"], row["frame"]["turn"], row["frame"]["reads"]), (1, 2, 12))
        self.assertEqual(row["frame"]["read_tail"], [[250 * i, len(reads[i - 1])] for i in range(5, 13)])
        self.assertNotIn("private-value", worker.getvalue() + report.getvalue())

    def test_both_mini_modes_require_two_visible_replies_and_two_summaries(self):
        summary = " Work · 14ms".encode()
        for mode in ("mini", "mini-stream"):
            for missing in (None, "reply", "summary"):
                with self.subTest(mode=mode, missing=missing), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    path = root / "data/opencode/log/direct/events.jsonl"
                    path.parent.mkdir(parents=True)
                    path.write_text(json.dumps({"type": "ui.commit", "data": {
                        "kind": "assistant", "text": ux.SECOND}}) + "\n")
                    chunks = []
                    for marker in (ux.FIRST, ux.SECOND):
                        if marker == ux.SECOND and missing == "reply":
                            chunks.append(summary)
                            continue
                        reply = marker.encode()
                        parts = [reply] if mode == "mini" else [reply[:3], reply[3:]]
                        if marker == ux.SECOND and missing == "summary":
                            chunks.extend(parts)
                        elif mode == "mini":
                            chunks.append(reply + summary)
                        else:
                            chunks.extend([*parts, summary])
                    with patch.object(ux.subprocess, "Popen") as launch, \
                            patch.object(ux.select, "select", return_value=([1], [], [])), \
                            patch.object(ux.os, "read", side_effect=[*chunks, b""]) as read, \
                            patch.object(ux.os, "write") as write, patch.object(ux.time, "sleep"), \
                            patch("builtins.print"):
                        launch.return_value.poll.return_value = 0
                        command = ["cli", *ux.terminal_flags(mode)]
                        if missing:
                            with self.assertRaisesRegex(AssertionError, f"Missing .*{missing}") as error:
                                ux.terminal(command, root, {}, [])
                            self.assertIn("assistant UI commit=True", str(error.exception))
                        else:
                            ux.terminal(command, root, {}, [])
                        self.assertEqual(read.call_count, len(chunks) + bool(missing))
                        self.assertEqual([call.args[1] for call in write.call_args_list], [ux.BETA.encode(), b"\r"])

    def test_terminal_cursor_reports_follow_incremental_screen_position(self):
        marker = ux.FIRST.encode() + b" Work \xc2\xb7 14ms"

        def run(chunks):
            with tempfile.TemporaryDirectory() as tmp, patch.object(ux.subprocess, "Popen") as launch, \
                    patch.object(ux.select, "select", return_value=([1], [], [])), \
                    patch.object(ux.os, "read", side_effect=[*chunks, b""]) as read, \
                    patch.object(ux.os, "write") as write, patch.object(ux.time, "sleep"):
                launch.return_value.poll.return_value = 0
                ux.terminal(["cli", *ux.terminal_flags("mini")], Path(tmp), {}, [],
                            turns=[(ux.ALPHA, ux.FIRST)])
            self.assertEqual(read.call_count, len(chunks))
            return [call.args[1] for call in write.call_args_list]

        multiple = (b"\x1b[5;7Hone\x1b[6n" + b"\x1b[12;3Hxy\x1b[6n"
                    + b"\x1b[2;40H\x1b[6n" + marker)
        self.assertEqual(run([multiple]),
                         [b"\x1b[5;10R", b"\x1b[12;5R", b"\x1b[2;40R"])

        split_stream = b"\x1b[5;7Hone\x1b[6n" + marker
        query_start = split_stream.index(b"\x1b[6n")
        for cut in range(1, len(b"\x1b[6n")):
            with self.subTest(split=cut):
                end = query_start + cut
                self.assertEqual(run([split_stream[:end], split_stream[end:]]),
                                 [b"\x1b[5;10R"])

    def test_cursor_report_counts_are_redacted_and_turn_specific(self):
        from contextlib import redirect_stdout
        from opencode.diagnose_mini import evidence

        output = io.StringIO()
        first = b"\x1b[3;4Habc\x1b[6n" + ux.FIRST.encode() + b" Work \xc2\xb7 14ms"
        second = b"\x1b[5;7Hprivate-value\x1b[6"
        third = b"n\x1b[2;4Hx\x1b[6n"
        with tempfile.TemporaryDirectory() as tmp, patch.object(ux.subprocess, "Popen") as launch, \
                patch.object(ux.select, "select", return_value=([1], [], [])), \
                patch.object(ux.os, "read", side_effect=[first, second, third, b""]), \
                patch.object(ux.os, "write") as write, patch.object(ux.time, "sleep"), \
                redirect_stdout(output):
            launch.return_value.poll.return_value = 0
            with self.assertRaisesRegex(AssertionError, "Missing visible reply"):
                ux.terminal(["cli", *ux.terminal_flags("mini")], Path(tmp), {}, [])
        self.assertEqual([call.args[1] for call in write.call_args_list],
                         [b"\x1b[3;7R", ux.BETA.encode(), b"\r",
                          b"\x1b[5;20R", b"\x1b[2;5R"])
        self.assertNotIn("private-value", output.getvalue())
        frame = evidence(output.getvalue().encode())["frame"]
        self.assertEqual((frame["turn"], frame["cursor_queries"], frame["cursor_responses"]), (2, 2, 2))

    def test_trace_distinguishes_receipt_from_assistant_rendering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "data/opencode/log/direct/events.jsonl"
            path.parent.mkdir(parents=True)
            received = {"type": "recv.event", "data": {"type": "session.text.ended", "data": {"text": ux.FIRST}}}
            title = {"type": "ui.commit", "data": {"kind": "user", "text": ux.FIRST}}
            path.write_text(json.dumps(received) + "\n" + json.dumps(title) + "\n")
            self.assertEqual(ux.mini_diagnostics(root, ux.FIRST), "mini text received=True, assistant UI commit=False")
            with path.open("a") as trace:
                for fragment in (ux.FIRST[:3], ux.FIRST[3:]):
                    trace.write(json.dumps({"type": "ui.commit", "data": {
                        "kind": "assistant", "messageID": "m", "partID": "p", "text": fragment}}) + "\n")
            self.assertEqual(ux.mini_diagnostics(root, ux.FIRST), "mini text received=True, assistant UI commit=True")
            self.assertEqual(ux.mini_diagnostics(root, ux.SECOND), "mini text received=False, assistant UI commit=False")


class DecisionReviewDiagnosticsTest(unittest.TestCase):
    def test_recording_ignores_late_success_from_previous_session(self):
        from opencode.test_decision_review_integration import completed_recording

        observations = {"ses_previous": "old"}
        usage = Mock()
        usage.read_bytes.return_value = b'{"task":"old","execution":"succeeded"}\n'
        self.assertIsNone(completed_recording(usage, observations, "ses_route"))
        observations["ses_route"] = "current"
        self.assertIsNone(completed_recording(usage, observations, "ses_route"))
        usage.read_bytes.return_value += b'{"task":"current",'
        self.assertIsNone(completed_recording(usage, observations, "ses_route"))
        usage.read_bytes.return_value += b'"execution":"succeeded"}\n'
        self.assertEqual(completed_recording(usage, observations, "ses_route"), "current")

    def test_review_waits_for_recording_session_after_usage_is_logged(self):
        from opencode import test_decision_review_integration as review

        ref = "/api/session/ses_recording"
        history = ref + "/message"
        api = Mock(side_effect=[
            [],
            [{"parts": [{"type": "text", "text": "Record a read."}]}],
            [{"parts": [{"type": "text", "text": "Fixture complete."}]}],
            None,
            {"pending": [{"id": "frm_fixture"}]},
            None,
        ])
        with patch.object(review.time, "monotonic", return_value=0), \
                patch.object(review.time, "sleep"), patch("builtins.print"):
            review.submit_review(api, Mock(), Mock(), ref, "route", "reject", record_deadline=25)
        self.assertEqual([request.args for request in api.call_args_list], [
            (history,), (history,), (history,),
            (ref + "/prompt", {"text": "Review the preceding route decision."}),
            (ref + "/form",),
            (ref + "/form/frm_fixture/reply", {"answer": {"decision": "reject"}}),
        ])

    def test_review_does_not_submit_when_recording_budget_expires(self):
        from opencode import test_decision_review_integration as review

        ref = "/api/session/ses_recording"
        api = Mock(return_value=[])
        process = Mock()
        process.poll.return_value = None
        provider = SimpleNamespace(events=[])
        with patch.object(review.time, "monotonic", side_effect=[23, 24, 25, 25]), \
                patch.object(review.time, "sleep"), patch("builtins.print"):
            with self.assertRaisesRegex(AssertionError, "route/record-ready"):
                review.submit_review(api, process, provider, ref, "route", "reject", record_deadline=25)
        api.assert_called_once_with(ref + "/message")

    def test_form_prefixes_are_checked_on_the_same_snapshot(self):
        from opencode import test_decision_review_integration as review

        for form in ("form_fixture", "frm_fixture"):
            with self.subTest(form=form):
                api = Mock(side_effect=[{"pending": [{"id": form}]}, {}])
                self.assertEqual(review.pending_form(api, "/api/session/ses_fixture"), form)
                api.assert_called_once_with("/api/session/ses_fixture/form")

    def test_form_failure_is_stage_specific_and_redacted(self):
        from collections import deque
        from contextlib import redirect_stdout
        from opencode import test_decision_review_integration as review

        output = io.StringIO()
        provider = SimpleNamespace(events=deque([{"request": "review", "review_tool_selected": True}]))
        process = Mock()
        process.poll.return_value = None
        with redirect_stdout(output), self.assertRaisesRegex(AssertionError, "route/form"):
            with review.stage(process, provider, "route", "form"):
                error = review.HTTPError("http://127.0.0.1/private", 503, "secret", None, None)
                with patch.object(review.time, "monotonic", side_effect=[0, 0, 25]), \
                        patch.object(review.time, "sleep"):
                    review.poll(Mock(side_effect=error))
        row = json.loads(output.getvalue().removeprefix("REVIEW_STAGE "))
        self.assertEqual((row["case"], row["stage"], row["last_sample"]), ("route", "form", "HTTP 503"))
        self.assertIsNone(row["server_exit"])
        self.assertTrue(row["provider"][0]["review_tool_selected"])
        self.assertNotIn("private", output.getvalue())
        self.assertNotIn("secret", output.getvalue())


class MiniDiagnosticsTest(unittest.TestCase):
    def test_frame_keeps_only_valid_read_metadata_without_requiring_it(self):
        from opencode.diagnose_mini import frame_counts

        frame = dict(started_ms=1, elapsed_ms=100, reads=2, eof=0, raw_bytes=12,
                     stripped_bytes=12, raw_hits=0, stripped_hits=0, prior_summaries=0,
                     later_summaries=0, rows=36, columns=120, turn=1)

        def parse(**extras):
            return frame_counts(b"MINI_FRAME " + json.dumps(dict(frame, **extras)).encode())

        self.assertEqual(parse(), frame)
        self.assertEqual(parse(screen_reply_seen=True), dict(frame, screen_reply_seen=True))
        self.assertEqual(parse(screen_reply_seen=False), dict(frame, screen_reply_seen=False))
        for invalid in (0, 1, "private-value", None):
            self.assertEqual(parse(screen_reply_seen=invalid), frame)
        counts = dict(cursor_queries=2, cursor_responses=2)
        self.assertEqual(parse(**counts), dict(frame, **counts))
        for key in counts:
            for invalid in (True, -1, "private-value", None):
                self.assertEqual(parse(**{key: invalid}), frame)
        valid = [[0, 5], [100, 7]]
        self.assertEqual(parse(read_tail=valid), dict(frame, read_tail=valid))
        for tail in ([[0, 5], [100, "private"]], [[0, 5], [100, 7, "private"]],
                     [[100, 5], [99, 7]], [[0, 5], [101, 7]], [[0, 5], [100, 0]],
                     [[0, 5], [100, 8]], [[False, 5], [100, 7]], [valid[0]], valid * 5):
            with self.subTest(tail=tail):
                self.assertEqual(parse(read_tail=tail), frame)

    def test_parallel_runner_reports_capture_and_worker_failures_separately(self):
        from contextlib import redirect_stdout
        from opencode import diagnose_mini as driver, test_parallel_cli as runner

        frame = dict(started_ms=1, elapsed_ms=20, reads=1, eof=1, raw_bytes=120,
                     stripped_bytes=100, raw_hits=0, stripped_hits=1, prior_summaries=0,
                     later_summaries=0, rows=36, columns=120, turn=2)
        captured = (b"MINI_FRAME " + json.dumps(frame).encode()
                    + b"\nAssertionError: Missing turn summary after b'private'; exit=3; calls=[]\n")
        passed = b"PASS: LiteLLM light and deep tiers\n"

        def run(command, **kwargs):
            self.assertEqual(kwargs["timeout"], 180)
            if command[-1] == "mini-stream":
                raise subprocess.TimeoutExpired(command, 180, output=b"private")
            if command[-1] == "mini":
                return SimpleNamespace(returncode=1, stdout=captured)
            return SimpleNamespace(returncode=0, stdout=passed)

        output = io.StringIO()
        with patch.object(sys, "argv", ["test_parallel_cli.py", "--binary", "/fixture/opencode"]), \
                patch.dict(os.environ, {"OPENCODE_FIXTURE_GATEWAY": "fixture"}), \
                patch.object(runner.subprocess, "run", side_effect=run) as workers, redirect_stdout(output):
            with self.assertRaises(SystemExit) as status:
                runner.main()
        self.assertEqual(status.exception.code, 1)
        self.assertEqual(workers.call_count, 6)
        text = output.getvalue()
        self.assertNotIn("private", text)
        reports = [json.loads(line.removeprefix("CLI_WORKER "))
                   for line in text.splitlines() if line.startswith("CLI_WORKER ")]
        rows = {row["mode"]: row for row in reports}
        self.assertEqual((rows["mini"]["failure"], rows["mini"]["opencode_exit"]), ("incomplete-turn-summary", 3))
        self.assertEqual((rows["mini-stream"]["failure"], rows["mini-stream"]["worker"]), ("no-capture", "timeout"))
        parsed = driver.suite_evidence(text.encode())
        self.assertTrue(parsed["worker_timeout"])
        self.assertEqual({row["session"]: row["exit"] for row in parsed["sessions"]},
                         {1: 0, 2: 0, 3: 0, 4: 0, 5: 1, 6: 124})
        sessions = {row["mode"]: row for row in parsed["sessions"]}
        self.assertEqual((sessions["mini"]["worker"], sessions["mini"]["opencode_exit"]), ("exited", 3))
        self.assertEqual((sessions["mini-stream"]["worker"], sessions["mini-stream"]["opencode_exit"]),
                         ("timeout", None))

    def test_overlap_accepts_only_fixed_worker_fields_for_the_reported_mode(self):
        from opencode.diagnose_mini import suite_evidence

        worker = dict(mode="mini", worker="exited", opencode_exit=-15, extra="private-value")

        def parse(report):
            output = b"Session 5: exit 1\nCLI_WORKER " + report + b"\nSession 6: exit 124\n"
            return suite_evidence(output)["sessions"]

        first, second = parse(json.dumps(worker).encode())
        self.assertEqual((first["worker"], first["opencode_exit"]), ("exited", -15))
        self.assertNotIn("private-value", json.dumps(first))
        self.assertNotIn("worker", second)
        self.assertNotIn("opencode_exit", second)
        invalid = [b"{", b"[]", b'{"mode":"mini","worker":"exited"}']
        invalid.extend(json.dumps(dict(worker, **updates)).encode() for updates in (
            {"mode": "mini-stream"}, {"worker": "private-value"}, {"opencode_exit": True},
            {"opencode_exit": "private-value"},
        ))
        for report in invalid:
            with self.subTest(report=report):
                first, _ = parse(report)
                self.assertNotIn("worker", first)
                self.assertNotIn("opencode_exit", first)

    def test_internal_commit_is_not_visible_and_diagnostic_is_redacted(self):
        from opencode.diagnose_mini import evidence
        data = evidence(b"opencode v2.6.6 mini\nMissing visible reply: fake-secret "
                        b"mini text received=True, assistant UI commit=True")
        self.assertTrue(data["received"] and data["committed"] and data["missing_reply"])
        self.assertFalse(data["visible_turns_verified"])
        self.assertNotIn("fake-secret", json.dumps(data))

    def test_later_success_does_not_clear_a_failed_session(self):
        from contextlib import nullcontext
        from opencode import diagnose_mini as driver
        good = SimpleNamespace(stdout=b"PASS: LiteLLM light and deep tiers", returncode=0)
        failed = SimpleNamespace(stdout=b"Missing turn summary", returncode=1)
        with patch.object(driver, "gateway_session", side_effect=lambda: nullcontext({})), \
             patch.object(driver.subprocess, "run", side_effect=[failed, good, good, good]) as run, \
             patch("builtins.print"):
            self.assertFalse(driver.compare("fixture", 1))
        self.assertEqual(run.call_count, 4)

    def test_overlap_classifies_mini_failures_from_pty_counts(self):
        from opencode.diagnose_mini import suite_evidence

        frame = dict(started_ms=1, elapsed_ms=45_002, reads=3, eof=0, raw_bytes=120,
                     stripped_bytes=100, raw_hits=0, stripped_hits=0, prior_summaries=1,
                     later_summaries=0, rows=36, columns=120, turn=2)
        cases = [({}, "timeout-before-visible-reply", "deadline"),
                 ({"stripped_hits": 1}, "incomplete-turn-summary", "deadline"),
                 ({"eof": 1}, "missing-visible-reply", "eof"),
                 ({"elapsed_ms": 20}, "missing-visible-reply", "early-stop"),
                 ({"turn": 0}, "startup-incomplete", "deadline"),
                 ({"reads": "invalid"}, "no-capture", None)]
        for updates, failure, stop in cases:
            with self.subTest(updates=updates):
                output = b"Session 5: exit 1\nMINI_FRAME " + json.dumps(dict(frame, **updates)).encode()
                row = suite_evidence(output)["sessions"][0]
                self.assertEqual((row["failure"], row["pty_stop"]), (failure, stop))

    def test_overlap_suites_keeps_both_failures_without_retrying(self):
        from contextlib import redirect_stdout
        from opencode import diagnose_mini as driver

        ready = Barrier(2)
        private = b"Bearer secret-token /private/user/home ORCHID12345678"
        frame = dict(started_ms=1, elapsed_ms=20, reads=3, eof=1, raw_bytes=120,
                     stripped_bytes=100, raw_hits=0, stripped_hits=1, prior_summaries=0,
                     later_summaries=0, rows=36, columns=120, turn=2, raw=private.decode())
        passed = b"PASS: LiteLLM light and deep tiers\n"
        pending = [
            b"".join(b"Session %d: exit 0\n" % index + passed for index in range(1, 5))
            + b'Session 5: exit 1\nCLI_WORKER {"mode":"mini","worker":"exited","opencode_exit":3}\n'
            + b"opencode v2.6.6 mini\nMINI_FRAME " + json.dumps(frame).encode()
            + b"\nMissing turn summary\n" + private + b"\nSession 6: exit 0\n" + passed,
            b"Session 6: exit 1\nopencode v2.6.6 mini-stream\nMissing visible reply\n"
            b"mini text received=True, assistant UI commit=False\n" + private,
        ]
        children = []

        def launch(command, *, cwd, env, **kwargs):
            index = len(children)
            child = Mock(pid=100 + index, returncode=7)
            children.append(child)
            child.__enter__ = Mock(return_value=child)
            child.__exit__ = Mock(return_value=False)

            def communicate(*, timeout):
                ready.wait(timeout=5)  # A serial invocation cannot get past this point.
                if index == 1:
                    raise subprocess.TimeoutExpired(command, timeout, output=pending[index])
                return pending[index], None

            child.communicate.side_effect = communicate
            return child

        output = io.StringIO()
        with patch.dict(os.environ, {"OPENCODE_FIXTURE_GATEWAY": "https://example.invalid/v1",
                                     "OPENAI_API_KEY": "secret-token", "HTTPS_PROXY": "https://example.invalid"}), \
                patch.object(sys, "argv", ["diagnose_mini.py", "--binary", "/fixture/opencode",
                                          "--overlap-suites", "--rounds", "3"]), \
                patch.object(driver.subprocess, "Popen", side_effect=launch) as popen, \
                patch.object(driver.os, "killpg") as kill, patch.object(driver, "compare") as compare, \
                redirect_stdout(output):
            self.assertEqual(driver.main(), 1)
        compare.assert_not_called()
        self.assertEqual(popen.call_count, 2)
        kill.assert_called_once_with(101, driver.signal.SIGKILL)
        for child in children:
            child.communicate.assert_called_once()
        roots = []
        for call in popen.call_args_list:
            command = call.args[0]
            self.assertEqual(command[3].name, "test_parallel_cli.py")
            self.assertEqual(command[4:], ["--binary", Path("/fixture/opencode")])
            root = call.kwargs["cwd"]
            env = call.kwargs["env"]
            self.assertEqual(Path(env["TMPDIR"]), root)
            for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
                self.assertEqual(Path(env[key]).parent, root)
            for key in ("OPENCODE_FIXTURE_GATEWAY", "OPENAI_API_KEY", "HTTPS_PROXY"):
                self.assertNotIn(key, env)
            self.assertFalse(root.exists())
            roots.append(root)
        self.assertNotEqual(*roots)

        first, second, summary = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual({first["suite"], second["suite"]}, {1, 2})
        outcomes = {row["exit"]: row for row in (first, second)}
        self.assertEqual(set(outcomes), {7, "timeout"})
        failed, timed_out = outcomes[7]["sessions"][4], outcomes["timeout"]["sessions"][0]
        self.assertEqual((failed["session"], failed["exit"], failed["frame"]["turn"]), (5, 1, 2))
        self.assertTrue(failed["missing_summary"])
        self.assertEqual((failed["failure"], failed["pty_stop"]), ("incomplete-turn-summary", "eof"))
        self.assertEqual((failed["worker"], failed["opencode_exit"]), ("exited", 3))
        self.assertEqual(timed_out["session"], 6)
        self.assertNotIn("worker", timed_out)
        self.assertTrue(timed_out["missing_reply"] and timed_out["received"])
        self.assertEqual(timed_out["failure"], "no-capture")
        self.assertIsNone(timed_out["frame"])
        self.assertTrue(summary["summary"])
        self.assertGreaterEqual(summary["elapsed_s"], max(first["elapsed_s"], second["elapsed_s"]))
        self.assertEqual(summary["suites"], dict(expected=2, reported=2, unreported=0, failed=2, failure_rate=1.0))
        self.assertEqual(summary["sessions"], dict(expected=12, reported=7, unreported=5, failed=2, failure_rate=0.286))
        self.assertEqual({mode: counts["failure_rate"] for mode, counts in summary["by_mode"].items()},
                         {"interactive": 0.0, "mini": 1.0, "mini-stream": 0.5})
        self.assertEqual(summary["mini_failures"], {"incomplete-turn-summary": 1, "no-capture": 1})
        for value in private.decode().split():
            self.assertNotIn(value, output.getvalue())

    def test_overlap_summary_leaves_unreported_sessions_unknown(self):
        from opencode.diagnose_mini import suite_evidence, suite_summary

        row = dict(suite_evidence(b"subprocess.TimeoutExpired: private command"), exit=1)
        self.assertTrue(row["worker_timeout"])
        summary = suite_summary([row], 180.0)
        self.assertEqual(summary["elapsed_s"], 180.0)
        self.assertEqual(summary["sessions"], dict(expected=6, reported=0, unreported=6, failed=0, failure_rate=None))
        self.assertEqual(summary["mini_failures"], {})

    def test_diagnostics_default_still_compares_mini_sessions(self):
        from opencode import diagnose_mini as driver

        with patch.object(sys, "argv", ["diagnose_mini.py", "--binary", "/fixture/opencode"]), \
                patch.object(driver, "compare", return_value=True) as compare, \
                patch.object(driver, "overlap_suites") as overlap:
            self.assertEqual(driver.main(), 0)
        compare.assert_called_once_with(Path("/fixture/opencode"), 2)
        overlap.assert_not_called()
