"""Focused tests for the redacted, bounded compaction probe helper."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import compaction_probe


MARKER = "PROJECT-UNIQUE-7f3a"


class FakeClock:
    def __init__(self):
        self.time = 0.0

    def __call__(self):
        return self.time

    def sleep(self, seconds):
        self.time += max(0.0, seconds)


def idle(ident):
    return {"id": ident, "type": "idle"}


def user(ident, text):
    return {"id": ident, "type": "user", "content": [{"type": "text", "text": text}]}


def assistant(ident, text, *, finish="stop", completed=1):
    row = {
        "id": ident,
        "type": "assistant",
        "content": [{"type": "text", "text": text}],
    }
    if finish is not None:
        row["finish"] = finish
    row["time"] = {"created": 1, "completed": completed} if completed is not None else {"created": 1}
    return row


def tool_message(ident, text):
    return {
        "id": ident,
        "role": "tool",
        "type": "tool",
        "finish": "stop",
        "time": {"created": 1, "completed": 1},
        "content": [{"type": "text", "text": text}],
    }


class ScriptedSession:
    def __init__(self, initial, clock):
        self.clock = clock
        self.base = list(initial)
        self.schedule = []
        self.sent = []
        self.handlers = []

    def messages(self):
        rows = self.base
        for at, value in self.schedule:
            if self.clock() >= at:
                rows = value
        return list(rows)

    def send(self, text):
        self.sent.append(text)
        if not self.handlers:
            raise AssertionError("Unexpected extra turn")
        self.handlers.pop(0)(self, text)


def schedule_after(session, start, stages):
    session.base = session.messages()
    session.schedule = [(start + delay, rows) for delay, rows in stages]


class CompactionProbeFeedbackTests(unittest.TestCase):
    def probe(self, session, prompts, marker=MARKER, *, clock=None, timeout=2.0):
        clock = clock or FakeClock()
        return compaction_probe.run_probe(
            session.send,
            session.messages,
            prompts,
            marker,
            timeout=timeout,
            poll_interval=0.1,
            clock=clock,
            sleep=clock.sleep,
        )

    def test_stale_previous_correct_reply_is_not_used_when_new_reply_is_wrong(self):
        clock = FakeClock()
        initial = [
            idle("idle-old"),
            assistant("assistant-old", MARKER),
            user("user-old", "previous turn"),
        ]
        session = ScriptedSession(initial, clock)
        rows_after_first = {}

        def first_turn(session, text):
            start = clock()
            wrong = "WRONG-new-reply"
            rows = [
                idle("idle-new-1"),
                assistant("assistant-wrong", wrong),
                user("user-new-1", text),
                *initial,
            ]
            rows_after_first["rows"] = rows
            schedule_after(session, start, [
                (0.2, [user("user-new-1", text), *initial]),
                (0.4, [
                    assistant("assistant-partial", MARKER, finish=None, completed=None),
                    user("user-new-1", text),
                    *initial,
                ]),
                (0.6, rows),
            ])

        def second_turn(session, text):
            start = clock()
            previous = rows_after_first["rows"]
            rows = [
                idle("idle-new-2"),
                assistant("assistant-correct-2", MARKER),
                user("user-new-2", text),
                *previous,
            ]
            schedule_after(session, start, [
                (0.2, rows),
            ])

        session.handlers.extend([first_turn, second_turn])
        prompts = ("First forced-compaction prompt.", "Second repeat prompt.")
        report = self.probe(session, prompts, clock=clock)

        self.assertEqual(len(session.sent), 2)
        self.assertEqual(report["requested_turns"], 2)
        self.assertEqual(report["sent_turns"], 2)
        self.assertTrue(report["completed"])
        self.assertFalse(report["timed_out"])
        self.assertFalse(report["exact"])
        self.assertFalse(report["contains"])
        self.assertEqual(len(report["turns"]), 2)

        first, second = report["turns"]
        self.assertTrue(first["captured"])
        self.assertFalse(first["exact"])
        self.assertFalse(first["contains"])
        self.assertEqual(first["length"], len("WRONG-new-reply"))
        self.assertIsNone(first["error"])

        self.assertTrue(second["captured"])
        self.assertTrue(second["exact"])
        self.assertTrue(second["contains"])
        self.assertEqual(second["length"], len(MARKER))

        dumped = json.dumps(report)
        for forbidden in (
            MARKER,
            "WRONG-new-reply",
            "previous turn",
            "First forced-compaction prompt.",
            "Second repeat prompt.",
            "assistant-old",
            "assistant-wrong",
            "idle-new-1",
        ):
            self.assertNotIn(forbidden, dumped)

    def test_old_partial_and_tool_output_are_excluded(self):
        clock = FakeClock()
        initial = [
            idle("idle-old"),
            assistant("assistant-old", MARKER),
            user("user-old", "previous turn"),
        ]
        session = ScriptedSession(initial, clock)

        def send(session, text):
            start = clock()
            tool_call = assistant("assistant-tool-call", MARKER, finish="tool_calls")
            tool_call["content"].append({"type": "tool", "name": "read"})
            schedule_after(session, start, [
                (0.2, [
                    assistant("assistant-partial", MARKER, finish=None, completed=None),
                    user("user-new", text),
                    *initial,
                ]),
                (0.4, [
                    assistant("assistant-tool-call", MARKER, finish="tool_calls"),
                    tool_message("tool-result", MARKER),
                    user("user-new", text),
                    *initial,
                ]),
                (0.6, [
                    idle("idle-new"),
                    assistant("assistant-final", "final wrong text"),
                    tool_message("tool-result-2", MARKER),
                    tool_call,
                    user("user-new", text),
                    *initial,
                ]),
            ])

        session.handlers.append(send)
        report = self.probe(session, ("one prompt",), clock=clock)

        self.assertTrue(report["completed"])
        turn = report["turns"][0]
        self.assertTrue(turn["captured"])
        self.assertFalse(turn["exact"])
        self.assertFalse(turn["contains"])
        self.assertEqual(turn["length"], len("final wrong text"))
        self.assertNotIn(MARKER, json.dumps(report))

    def test_complete_new_assistant_without_new_idle_times_out(self):
        for include_idle, expected_exact in ((False, False), (True, True)):
            with self.subTest(include_idle=include_idle):
                clock = FakeClock()
                initial = [
                    idle("idle-old"),
                    assistant("assistant-old", MARKER),
                    user("user-old", "previous turn"),
                ]
                session = ScriptedSession(initial, clock)

                def send(session, text, include_idle=include_idle):
                    start = clock()
                    final = [
                        assistant("assistant-new", MARKER),
                        user("user-new", text),
                        *initial,
                    ]
                    stages = [(0.1, final)]
                    if include_idle:
                        stages.append((0.5, [idle("idle-new"), *final]))
                    schedule_after(session, start, stages)

                session.handlers.append(send)
                prompts = ("one prompt",) if include_idle else ("one prompt", "never sent")
                report = self.probe(
                    session, prompts, marker=MARKER,
                    clock=clock, timeout=0.3 if not include_idle else 1.0,
                )
                self.assertEqual(len(report["turns"]), 1)
                if include_idle:
                    self.assertTrue(report["completed"])
                    self.assertTrue(report["turns"][0]["captured"])
                    self.assertTrue(report["turns"][0]["exact"])
                    self.assertTrue(expected_exact)
                    self.assertEqual(len(session.sent), 1)
                else:
                    self.assertFalse(report["completed"])
                    self.assertTrue(report["timed_out"])
                    self.assertFalse(report["turns"][0]["captured"])
                    self.assertTrue(report["turns"][0]["timed_out"])
                    self.assertEqual(report["turns"][0]["error"], "timeout")
                    self.assertEqual(len(session.sent), 1)

    def test_empty_initial_session_requires_new_idle_after_response(self):
        clock = FakeClock()
        session = ScriptedSession([], clock)

        def send(session, text):
            start = clock()
            final = [
                assistant("assistant-new", MARKER),
                user("user-new", text),
            ]
            schedule_after(session, start, [
                (0.1, final),
                (0.5, [idle("idle-new"), *final]),
            ])

        session.handlers.append(send)
        report = self.probe(session, ("one prompt",), marker=MARKER, clock=clock)

        self.assertTrue(report["completed"])
        self.assertTrue(report["turns"][0]["captured"])
        self.assertTrue(report["turns"][0]["exact"])
        self.assertGreaterEqual(clock.time, 0.5)

    def test_busy_session_is_not_sent_to_and_waits_until_idle(self):
        clock = FakeClock()
        initial = [
            assistant("assistant-running", "partial", finish=None, completed=None),
            user("user-old", "previous"),
            idle("idle-old"),
        ]
        session = ScriptedSession(initial, clock)
        report = self.probe(session, ("must not send",), clock=clock, timeout=0.5)

        self.assertEqual(session.sent, [])
        self.assertEqual(report["sent_turns"], 0)
        self.assertFalse(report["completed"])
        self.assertTrue(report["timed_out"])
        turn = report["turns"][0]
        self.assertFalse(turn["sent"])
        self.assertFalse(turn["captured"])
        self.assertTrue(turn["timed_out"])
        self.assertEqual(turn["error"], "busy_timeout")

        # When the busy turn settles before the deadline, the send proceeds.
        clock = FakeClock()
        idle_rows = [idle("idle-old"), assistant("assistant-old", "done"), user("u", "old")]
        session = ScriptedSession(initial, clock)
        session.schedule = [(0.0, initial), (0.3, idle_rows)]

        def send(session, text):
            start = clock()
            schedule_after(session, start, [
                (0.1, [
                    idle("idle-new"),
                    assistant("assistant-new", MARKER),
                    user("user-new", text),
                    *idle_rows,
                ]),
            ])

        session.handlers.append(send)
        report = self.probe(session, ("sent after idle",), clock=clock, timeout=1.0)
        self.assertEqual(len(session.sent), 1)
        self.assertTrue(report["completed"])
        self.assertTrue(report["exact"])

    def test_response_timeout_stops_later_sends_and_redacts(self):
        clock = FakeClock()
        session = ScriptedSession([idle("idle-old")], clock)

        def send(session, text):
            schedule_after(session, clock(), [
                (0.1, [user("user-new", text), idle("idle-old")]),
            ])

        session.handlers.append(send)
        report = self.probe(
            session, ("first prompt secret", "second prompt secret"),
            clock=clock, timeout=0.4,
        )

        self.assertEqual(len(session.sent), 1)
        self.assertFalse(report["completed"])
        self.assertTrue(report["timed_out"])
        self.assertEqual(len(report["turns"]), 1)
        turn = report["turns"][0]
        self.assertTrue(turn["sent"])
        self.assertFalse(turn["captured"])
        self.assertTrue(turn["timed_out"])
        self.assertEqual(turn["error"], "timeout")
        dumped = json.dumps(report)
        for forbidden in (MARKER, "first prompt secret", "second prompt secret", "user-new"):
            self.assertNotIn(forbidden, dumped)

    def test_send_and_messages_timeouts_are_reported_and_recoverable(self):
        # A send timeout stops without attempting the next prompt.
        class SendTimeout:
            def __init__(self):
                self.calls = 0

            def send(self, text):
                self.calls += 1
                raise TimeoutError("secret timeout text " + MARKER)

            def messages(self):
                return []

        timing_out = SendTimeout()
        report = self.probe(timing_out, ("one", "two"), clock=FakeClock())
        self.assertEqual(timing_out.calls, 1)
        self.assertEqual(report["sent_turns"], 1)
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["turns"][0]["error"], "send_timeout")
        self.assertNotIn(MARKER, json.dumps(report))

        # Transient message timeout after send recovers on a later poll.
        clock = FakeClock()
        state = {"armed": False, "errors": 0}

        def messages():
            if state["armed"]:
                if state["errors"] < 2:
                    state["errors"] += 1
                    raise TimeoutError("raw transient detail")
                return [
                    idle("idle-new"),
                    assistant("assistant-new", MARKER),
                    user("user-new", "prompt"),
                ]
            return [idle("idle-old")]

        def send(text):
            state["armed"] = True

        report = compaction_probe.run_probe(
            send, messages, ("prompt",), MARKER,
            timeout=1.0, poll_interval=0.1, clock=clock, sleep=clock.sleep,
        )
        self.assertEqual(state["errors"], 2)
        self.assertTrue(report["completed"])
        self.assertTrue(report["exact"])

        # Persistent post-send message timeout is bounded.
        clock = FakeClock()
        state = {"armed": False}

        def broken_messages():
            if state["armed"]:
                raise TimeoutError("raw persistent detail")
            return [idle("idle-old")]

        def arm(text):
            state["armed"] = True

        report = compaction_probe.run_probe(
            arm, broken_messages, ("prompt",), MARKER,
            timeout=0.3, poll_interval=0.1, clock=clock, sleep=clock.sleep,
        )
        self.assertTrue(report["timed_out"])
        self.assertFalse(report["completed"])
        self.assertEqual(report["turns"][0]["error"], "timeout")
        self.assertNotIn("raw persistent detail", json.dumps(report))

    def test_exact_contains_lengths_and_redaction_across_both_turns(self):
        clock = FakeClock()
        initial = [idle("idle-old")]
        session = ScriptedSession(initial, clock)
        first_text = "explanation: " + MARKER
        second_text = "  " + MARKER + "\n"
        rows_after_first = {}

        def first_turn(session, text):
            start = clock()
            rows = [
                idle("idle-1"),
                assistant("assistant-1", first_text),
                user("user-1", text),
                *initial,
            ]
            rows_after_first["rows"] = rows
            schedule_after(session, start, [(0.2, rows)])

        def second_turn(session, text):
            start = clock()
            rows = [
                idle("idle-2"),
                assistant("assistant-2", second_text),
                user("user-2", text),
                *rows_after_first["rows"],
            ]
            schedule_after(session, start, [(0.2, rows)])

        session.handlers.extend([first_turn, second_turn])
        report = self.probe(session, ("prompt one", "prompt two"), clock=clock)

        self.assertTrue(report["completed"])
        self.assertFalse(report["exact"])
        self.assertTrue(report["contains"])
        first, second = report["turns"]
        self.assertEqual((first["exact"], first["contains"]), (False, True))
        self.assertEqual(first["length"], len(first_text))
        self.assertEqual((second["exact"], second["contains"]), (True, True))
        self.assertEqual(second["length"], len(MARKER))
        dumped = json.dumps(report)
        for forbidden in (MARKER, first_text, second_text, "prompt one", "prompt two"):
            self.assertNotIn(forbidden, dumped)

    def test_wrapped_info_parts_envelope_is_supported(self):
        clock = FakeClock()
        session = ScriptedSession([idle("idle-old")], clock)

        def send(session, text):
            start = clock()
            formatted = {
                "info": {"id": "assistant-wrapped", "role": "assistant"},
                "parts": [{"type": "text", "text": MARKER}],
                "finish": "stop",
                "time": {"created": 1, "completed": 1},
            }
            wrapped_idle = {"id": "idle-wrapped", "type": "idle", "time": {"completed": 1}}
            schedule_after(session, start, [
                (0.1, [wrapped_idle, formatted]),
            ])

        session.handlers.append(send)
        report = self.probe(session, ("one",), clock=clock)
        self.assertTrue(report["completed"])
        self.assertTrue(report["exact"])

    def test_input_validation_happens_before_any_send(self):
        calls = []

        def send(text):
            calls.append(text)

        def messages():
            return []

        for kwargs in (
            {"prompts": "not a list"},
            {"prompts": ()},
            {"prompts": ("",)},
            {"prompts": ("ok",), "marker": ""},
            {"prompts": ("ok",), "timeout": -1},
            {"prompts": ("ok",), "poll_interval": 0},
        ):
            arguments = {"prompts": ("ok",), "marker": MARKER}
            arguments.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    compaction_probe.run_probe(send, messages, **arguments)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
