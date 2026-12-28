"""Offline regressions for the issue #440 scheduling pilot with a fake clock."""
import unittest

from steering import (FakeClock, InterruptSequences, PromptScheduler,
                      SteerFallback, cancellation_snapshot,
                      cancellation_transition, picker_selected_token,
                      status_diagnostics, verify_queue_removal)


class SteeringSchedulerTests(unittest.TestCase):
    def test_one_shot_runs_once_at_chosen_time_without_duplicates(self):
        clock = FakeClock(100)
        scheduler = PromptScheduler(clock)
        job = scheduler.schedule_once("review status", at=160, expires_at=200)
        self.assertEqual(scheduler.tick(), [])
        clock.advance(59)
        self.assertEqual(scheduler.tick(), [])
        clock.advance(1)
        fired = scheduler.tick()
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0].job_id, job.id)
        self.assertEqual(fired[0].prompt, "review status")
        self.assertEqual(fired[0].scheduled_for, 160)
        self.assertEqual(fired[0].fired_at, 160)
        self.assertEqual(fired[0].run_number, 1)
        # Repeated ticks and later wakeups never duplicate a one-shot run.
        self.assertEqual(scheduler.tick(), [])
        clock.advance(10_000)
        self.assertEqual(scheduler.tick(), [])
        self.assertEqual(scheduler.status(job.id).state, "completed")
        self.assertEqual(scheduler.status(job.id).runs, 1)

    def test_bounded_recurrence_stops_after_max_runs(self):
        clock = FakeClock(0)
        scheduler = PromptScheduler(clock)
        job = scheduler.schedule_recurrence("check queue", first_at=30, interval=15,
                                            max_runs=3)
        observed = []
        for _ in range(10):
            clock.advance(10)
            observed.extend((item.scheduled_for, item.run_number) for item in scheduler.tick())
        self.assertEqual(observed, [(30, 1), (45, 2), (60, 3)])
        status = scheduler.status(job.id)
        self.assertEqual((status.state, status.runs), ("completed", 3))
        self.assertEqual(scheduler.tick(), [])

    def test_expiry_prevents_runs_at_or_after_deadline(self):
        clock = FakeClock(0)
        scheduler = PromptScheduler(clock)
        job = scheduler.schedule_recurrence("bounded reminder", first_at=20, interval=20,
                                            max_runs=5, expires_at=60)
        fired = []
        clock.advance(20)
        fired.extend(scheduler.tick())
        clock.advance(20)
        fired.extend(scheduler.tick())
        self.assertEqual([item.scheduled_for for item in fired], [20, 40])
        clock.advance(20)  # Due exactly at expiry: expire instead of firing.
        self.assertEqual(scheduler.tick(), [])
        status = scheduler.status(job.id)
        self.assertEqual((status.state, status.runs), ("expired", 2))

    def test_expiry_can_occur_while_waiting_for_a_future_due_time(self):
        clock = FakeClock(0)
        scheduler = PromptScheduler(clock)
        job = scheduler.schedule_once("late prompt", at=100, expires_at=50)
        clock.advance(50)
        self.assertEqual(scheduler.tick(), [])
        self.assertEqual(scheduler.status(job.id).state, "expired")
        clock.advance(100)
        self.assertEqual(scheduler.tick(), [])

    def test_cancellation_is_terminal_and_idempotent(self):
        clock = FakeClock(0)
        scheduler = PromptScheduler(clock)
        job = scheduler.schedule_recurrence("cancel me", first_at=10, interval=10,
                                            max_runs=3)
        self.assertTrue(scheduler.cancel(job.id))
        self.assertFalse(scheduler.cancel(job.id))
        clock.advance(100)
        self.assertEqual(scheduler.tick(), [])
        self.assertEqual(scheduler.status(job.id).state, "cancelled")
        self.assertEqual(scheduler.status(job.id).runs, 0)

    def test_cancellation_after_first_run_stops_remaining_runs(self):
        clock = FakeClock(0)
        scheduler = PromptScheduler(clock)
        job = scheduler.schedule_recurrence("repeat", first_at=5, interval=5, max_runs=3)
        clock.advance(5)
        self.assertEqual([item.run_number for item in scheduler.tick()], [1])
        self.assertTrue(scheduler.cancel(job.id))
        clock.advance(50)
        self.assertEqual(scheduler.tick(), [])
        self.assertEqual(scheduler.status(job.id).state, "cancelled")
        self.assertEqual(scheduler.status(job.id).runs, 1)

    def test_multiple_jobs_fire_in_scheduled_order(self):
        clock = FakeClock(0)
        scheduler = PromptScheduler(clock)
        late = scheduler.schedule_once("late", at=20)
        early = scheduler.schedule_once("early", at=10)
        clock.advance(25)
        fired = scheduler.tick()
        self.assertEqual([(item.prompt, item.scheduled_for) for item in fired],
                         [("early", 10), ("late", 20)])
        self.assertEqual(fired[0].job_id, early.id)
        self.assertEqual(fired[1].job_id, late.id)

    def test_snapshot_omits_prompt_text_and_is_read_only(self):
        clock = FakeClock(5)
        scheduler = PromptScheduler(clock)
        job = scheduler.schedule_recurrence("private prompt body", first_at=10,
                                            interval=5, max_runs=2, expires_at=20)
        snapshot = scheduler.snapshot()
        self.assertEqual(snapshot, [{
            "id": job.id, "state": "scheduled", "runs": 0, "remaining": 2,
            "due_at": 10, "interval": 5, "expires_at": 20,
        }])
        self.assertNotIn("private prompt body", repr(snapshot))
        snapshot[0]["state"] = "tampered"
        self.assertEqual(scheduler.status(job.id).state, "scheduled")

    def test_invalid_requests_are_rejected_before_scheduling(self):
        clock = FakeClock(10)
        scheduler = PromptScheduler(clock)
        bad_calls = [
            lambda: scheduler.schedule_once("", at=20),
            lambda: scheduler.schedule_once("x", at=5),
            lambda: scheduler.schedule_once("x", at=float("nan")),
            lambda: scheduler.schedule_once("x", at=20, expires_at=10),
            lambda: scheduler.schedule_recurrence("x", 20, 0, 2),
            lambda: scheduler.schedule_recurrence("x", 20, 5, 0),
            lambda: scheduler.schedule_recurrence("x", 20, 5, 1.5),
            lambda: clock.advance(-1),
        ]
        for call in bad_calls:
            with self.subTest(call=call), self.assertRaises(ValueError):
                call()
        self.assertEqual(scheduler.snapshot(), [])
        self.assertFalse(scheduler.cancel(999))


class SteerFallbackTests(unittest.TestCase):
    def test_native_delivery_needs_no_fallback(self):
        fallback = SteerFallback()
        self.assertTrue(fallback.observe_native(True))
        self.assertTrue(fallback.verify_delivery(
            task_requests=1, correction_requests=1, task_in_correction=True,
            sessions_before=1, sessions_after=1))
        self.assertEqual(fallback.summary(), {
            "native_steering_attempted": True,
            "native_steering_delivered": True,
            "native_failure_observed": False,
            "fallback_used": False,
            "fallback_interrupt_verified": False,
            "verifiable_delivery": True,
        })

    def test_native_failure_requires_verified_interrupt_before_resubmit(self):
        fallback = SteerFallback()
        fallback.observe_native(False)
        self.assertEqual(fallback.begin_fallback(), "interrupt")
        with self.assertRaises(RuntimeError):
            fallback.confirm_interrupt(False)
        with self.assertRaises(RuntimeError):
            fallback.verify_delivery(
                task_requests=1, correction_requests=1,
                task_in_correction=True, sessions_before=1, sessions_after=1)
        self.assertTrue(fallback.confirm_interrupt(True))
        self.assertTrue(fallback.verify_delivery(
            task_requests=1, correction_requests=1, task_in_correction=True,
            sessions_before=1, sessions_after=1))
        self.assertEqual(fallback.summary(), {
            "native_steering_attempted": True,
            "native_steering_delivered": False,
            "native_failure_observed": True,
            "fallback_used": True,
            "fallback_interrupt_verified": True,
            "verifiable_delivery": True,
        })

    def test_fallback_rejects_duplicate_task_or_correction_and_session_change(self):
        def prepared():
            fallback = SteerFallback()
            fallback.observe_native(False)
            fallback.begin_fallback()
            fallback.confirm_interrupt(True)
            return fallback

        invalid = [
            {"task_requests": 2, "correction_requests": 1,
             "task_in_correction": True, "sessions_before": 1, "sessions_after": 1},
            {"task_requests": 1, "correction_requests": 2,
             "task_in_correction": True, "sessions_before": 1, "sessions_after": 1},
            {"task_requests": 1, "correction_requests": 1,
             "task_in_correction": False, "sessions_before": 1, "sessions_after": 1},
            {"task_requests": 1, "correction_requests": 1,
             "task_in_correction": True, "sessions_before": 1, "sessions_after": 2},
        ]
        for kwargs in invalid:
            fallback = prepared()
            with self.subTest(kwargs=kwargs), self.assertRaises(RuntimeError):
                fallback.verify_delivery(**kwargs)
            self.assertFalse(fallback.summary()["verifiable_delivery"])

    def test_fallback_sequence_is_explicit(self):
        unstarted = SteerFallback()
        with self.assertRaises(RuntimeError):
            unstarted.begin_fallback()
        with self.assertRaises(TypeError):
            unstarted.observe_native(1)
        with self.assertRaises(RuntimeError):
            unstarted.confirm_interrupt(True)
        native_ok = SteerFallback()
        native_ok.observe_native(True)
        with self.assertRaises(RuntimeError):
            native_ok.observe_native(True)
        with self.assertRaises(RuntimeError):
            native_ok.begin_fallback()
        failed = SteerFallback()
        failed.observe_native(False)
        with self.assertRaises(RuntimeError):
            failed.verify_delivery(
                task_requests=1, correction_requests=1,
                task_in_correction=True)
        failed.begin_fallback()
        with self.assertRaises(RuntimeError):
            failed.begin_fallback()


class InterruptSequenceTests(unittest.TestCase):
    def test_rapid_double_escape_precedes_individual_spaced_controls(self):
        sent = []
        observed_windows = []
        observations = [None, None, {"stream_closed": True}]
        controls = InterruptSequences()
        verified = controls.recover(
            lambda chunks, gap: sent.append((chunks, gap)),
            lambda seconds: (observed_windows.append(seconds),
                             observations.pop(0))[1],
            seconds=4.0)
        self.assertEqual(verified, "escape-again")
        self.assertEqual(sent, [
            ((b"\x1b", b"\x1b"), 0.08),
            ((b"\x1b",), 0.0),
            ((b"\x1b",), 0.0),
        ])
        self.assertEqual(observed_windows, [4.0, 4.0, 4.0])
        self.assertEqual(controls.summary(), {
            "attempts": [
                {"control": "double-escape", "key_chunks": 2,
                 "key_gap_seconds": 0.08, "observation_seconds": 4.0,
                 "verified": False},
                {"control": "escape", "key_chunks": 1,
                 "key_gap_seconds": 0.0, "observation_seconds": 4.0,
                 "verified": False},
                {"control": "escape-again", "key_chunks": 1,
                 "key_gap_seconds": 0.0, "observation_seconds": 4.0,
                 "verified": True, "stream_closed": True,
                 "status_transition": False},
            ],
            "verified_control": "escape-again",
            "verified": True,
        })
        self.assertEqual(controls.evidence, {"stream_closed": True})

    def test_double_escape_verifies_only_with_observed_evidence(self):
        sent = []
        controls = InterruptSequences()
        verified = controls.recover(
            lambda chunks, gap: sent.append((chunks, gap)),
            lambda seconds: {"stream_closed": True, "status_evidence": None},
            seconds=2.5)
        self.assertEqual(verified, "double-escape")
        self.assertEqual(sent, [((b"\x1b", b"\x1b"), 0.08)])
        self.assertEqual(controls.summary()["attempts"], [{
            "control": "double-escape", "key_chunks": 2,
            "key_gap_seconds": 0.08, "observation_seconds": 2.5,
            "verified": True, "stream_closed": True,
            "status_transition": False,
        }])

    def test_no_termination_evidence_refuses_fallback_resubmit(self):
        controls = InterruptSequences()
        self.assertIsNone(controls.recover(
            lambda chunks, gap: None,
            lambda seconds: None,
            seconds=4.0))
        self.assertFalse(controls.summary()["verified"])
        self.assertIsNone(controls.summary()["verified_control"])
        self.assertEqual(len(controls.attempts), 3)
        self.assertFalse(any(attempt["verified"]
                             for attempt in controls.attempts))
        fallback = SteerFallback()
        fallback.observe_native(False)
        fallback.begin_fallback()
        with self.assertRaises(RuntimeError):
            fallback.confirm_interrupt(
                controls.summary()["verified_control"] is not None)
        with self.assertRaises(RuntimeError):
            fallback.verify_delivery(
                task_requests=1, correction_requests=1,
                task_in_correction=True, sessions_before=1, sessions_after=1)
        self.assertFalse(fallback.summary()["fallback_interrupt_verified"])
        self.assertFalse(fallback.summary()["verifiable_delivery"])

    def test_empty_interrupt_sequence_list_is_rejected(self):
        for sequences in ((), (("", (b"\x1b",)),), (("escape", ()),),
                          (("escape", (b"\x1b",), -1),),
                          (("escape", (b"\x1b",), float("nan")),)):
            with self.subTest(sequences=sequences), self.assertRaises(ValueError):
                InterruptSequences(sequences)


class NativeCancellationStatusTests(unittest.TestCase):
    def test_new_explicit_aborted_status_is_verified(self):
        before = cancellation_snapshot([(("session_part", 1), {
            "type": "text", "state": {"status": "running"}})])
        after = cancellation_snapshot([(("session_part", 1), {
            "type": "text", "state": {"status": "error",
                                       "error": {"type": "aborted"}}})])
        evidence = cancellation_transition(before, after)
        self.assertIsNotNone(evidence)
        self.assertTrue(evidence["explicit_abort"])
        self.assertFalse(evidence["status_transition"])

    def test_abort_error_name_counts_but_message_text_does_not(self):
        before = cancellation_snapshot([(("message", 1), {
            "role": "assistant", "content": "progress"})])
        text_only = cancellation_snapshot([(("message", 1), {
            "role": "assistant", "content": "aborted text is not state"})])
        self.assertIsNone(cancellation_transition(before, text_only))
        aborted_error = cancellation_snapshot([(("message", 1), {
            "role": "assistant", "error": {
                "name": "MessageAbortedError",
                "data": {"message": "The user aborted the request."}}})])
        evidence = cancellation_transition(before, aborted_error)
        self.assertIsNotNone(evidence)
        self.assertTrue(evidence["explicit_abort"])

    def test_preexisting_aborted_status_is_not_new_evidence(self):
        rows = [(("session_part", 1), {
            "type": "tool", "state": {"error": {"type": "aborted"}}})]
        snapshot = cancellation_snapshot(rows)
        self.assertIsNone(cancellation_transition(snapshot, snapshot))

    def test_active_to_idle_status_transition_is_verified(self):
        before = cancellation_snapshot([(("session", 1), {
            "id": "ses_1", "status": "busy"})])
        after = cancellation_snapshot([(("session", 1), {
            "id": "ses_1", "status": "idle"})])
        evidence = cancellation_transition(before, after)
        self.assertIsNotNone(evidence)
        self.assertTrue(evidence["status_transition"])
        unrelated = cancellation_snapshot([
            (("session", 1), {"id": "ses_1", "status": "busy"}),
            (("session", 2), {"id": "ses_2", "status": "idle"}),
        ])
        self.assertIsNone(cancellation_transition(before, unrelated))
        completed = cancellation_snapshot([(("session", 1), {
            "id": "ses_1", "status": "completed"})])
        self.assertIsNone(cancellation_transition(before, completed))

    def test_missing_baseline_or_after_snapshot_never_verifies(self):
        snapshot = cancellation_snapshot([(("session", 1), {
            "status": "aborted"})])
        self.assertIsNone(cancellation_transition(None, snapshot))
        self.assertIsNone(cancellation_transition(snapshot, None))

    def test_redacted_diagnostics_trace_status_fields_not_prompt_text(self):
        before_rows = [(("session", 1), {
            "id": "ses_1", "status": "busy", "title": "SECRET TASK TEXT"})]
        after_rows = [(("session", 1), {
            "id": "ses_1", "status": "completed", "title": "SECRET TASK TEXT"})]
        diagnostics = status_diagnostics(before_rows, after_rows)
        self.assertTrue(diagnostics["available"])
        self.assertEqual(diagnostics["changed"], [{
            "field": "status", "path": ["session", "1", "status"],
            "from": "busy", "to": "completed",
        }])
        self.assertNotIn("SECRET TASK TEXT", repr(diagnostics))

    def test_unavailable_baseline_diagnostics_still_redact_prompt_text(self):
        rows = [(("session", 1), {
            "status": "aborted", "content": "SECRET PROMPT BODY"})]
        diagnostics = status_diagnostics(None, rows)
        self.assertFalse(diagnostics["available"])
        self.assertFalse(diagnostics["before_readable"])
        self.assertTrue(diagnostics["after_readable"])
        self.assertIn("aborted", repr(diagnostics))
        self.assertNotIn("SECRET PROMPT BODY", repr(diagnostics))


class QueuedPickerVerificationTests(unittest.TestCase):
    TOKENS = ("QUEUE-FIRST-aa", "QUEUE-SECOND-bb")

    def test_selected_row_requires_unambiguous_visible_marker(self):
        first, second = self.TOKENS
        self.assertEqual(picker_selected_token(
            f"> {first}\n  {second}", self.TOKENS), first)
        self.assertEqual(picker_selected_token(
            f"  {first}\n> {second}", self.TOKENS), second)
        self.assertIsNone(picker_selected_token(
            f"  {first}\n  {second}", self.TOKENS))
        self.assertIsNone(picker_selected_token(
            f"> {first}\n> {second}", self.TOKENS))

    def test_observed_pager_selection_with_footer_and_queue_summary(self):
        # Exact UI observed in OpenCode 2.6.7: the selected row has no arrow,
        # only an exact "2 of 2" pager; a separate summary line also names the
        # other queued prompt and must not be mistaken for the selection.
        first = "QUEUE-FIRST-cfe336f6"
        second = "QUEUE-SECOND-504a392c"
        screen = "\n".join((
            f"             {second}                         2 of 2",
            "delete ctrl+d   undo ctrl+u   steer enter",
            f"┃  2 queued · {first}",
        ))
        self.assertEqual(
            picker_selected_token(screen, (first, second)), second)
        self.assertEqual(
            picker_selected_token(screen, (second, first)), second)

    def test_observed_bar_prefixed_selected_row_among_two_paged_rows(self):
        # Exact stripped screen rows observed in OpenCode 2.6.7 at removal:
        # both queued rows have pagers, only the selected row has a leading bar,
        # and the queue summary near the footer also starts with a bar.
        task = "QUEUE-TASK-5430370d"
        first = "QUEUE-FIRST-77d504eb"
        second = "QUEUE-SECOND-93f88a2e"
        screen = "\n".join((
            f"┃  {task}",
            f"┃   {first}                          1 of 2",
            f"{second}                         2 of 2",
            "delete ctrl+d   undo ctrl+u   steer enter",
            f"┃  2 queued · {first}",
        ))
        self.assertEqual(
            picker_selected_token(screen, (first, second)), first)
        self.assertEqual(
            picker_selected_token(screen, (second, first)), first)
        # The summary is never the selection, even when it names a token.
        self.assertEqual(
            picker_selected_token(
                "\n".join((f"{second}                         2 of 2",
                           "delete ctrl+d   undo ctrl+u   steer enter",
                           f"┃  2 queued · {first}")),
                (first, second)),
            second)
        # Ambiguous bar-prefixed paged rows are refused, as is a bar row
        # without the required footer or a bar row naming both tokens.
        for ambiguous in (
            "\n".join((
                f"┃   {first}                          1 of 2",
                f"┃   {second}                         2 of 2",
                "delete ctrl+d   undo ctrl+u   steer enter",
            )),
            "\n".join((
                f"┃   {first}                          1 of 2",
                f"{second}                         2 of 2",
            )),
            "\n".join((
                f"┃   {first} {second}                 1 of 2",
                "delete ctrl+d   undo ctrl+u   steer enter",
            )),
        ):
            with self.subTest(ambiguous=ambiguous):
                self.assertIsNone(
                    picker_selected_token(ambiguous, (first, second)))

    def test_pager_selection_requires_footer_and_unambiguous_row(self):
        first = "QUEUE-FIRST-cfe336f6"
        second = "QUEUE-SECOND-504a392c"
        row = f"             {second}                         2 of 2"
        footer = "delete ctrl+d   undo ctrl+u   steer enter"
        summary = f"┃  2 queued · {first}"
        # Pager without the action footer is not a verified picker selection.
        self.assertIsNone(picker_selected_token(
            f"{row}\n{summary}", (first, second)))
        # Summary alone, even with footer, is not a selected row.
        self.assertIsNone(picker_selected_token(
            f"{footer}\n{summary}", (first, second)))
        # Incomplete footer, ambiguous row, invalid pager, and multiple pager
        # rows are all rejected rather than guessing a selected token.
        for screen in (
            f"{row}\n{summary}\ndelete ctrl+d   steer enter",
            f"{first} {second}                         2 of 2\n{footer}",
            f"{second}                         2 of 1\n{footer}",
            f"{row}\n{first}                         1 of 2\n{footer}",
            f"                                        2 of 2\n{footer}",
        ):
            with self.subTest(screen=screen):
                self.assertIsNone(picker_selected_token(screen, (first, second)))

    def test_filtered_disappearance_is_not_accepted_as_removal(self):
        # Regression: a letter key filtered the picker to one visible row; the
        # removed prompt was still queued and ran after the paused task.
        with self.assertRaisesRegex(ValueError, "reopened picker"):
            verify_queue_removal(self.TOKENS, self.TOKENS[1], self.TOKENS)

    def test_removed_prompt_must_match_selected_row(self):
        # With the first row visibly selected, reopening to show only that
        # same row proves the other (unselected) prompt disappeared instead.
        with self.assertRaisesRegex(ValueError, "selected picker row"):
            verify_queue_removal(self.TOKENS, self.TOKENS[0], (self.TOKENS[0],))

    def test_reopened_picker_confirms_selected_removal_and_retained_prompt(self):
        for selected, retained in (
                (self.TOKENS[1], self.TOKENS[0]),
                (self.TOKENS[0], self.TOKENS[1])):
            with self.subTest(selected=selected, retained=retained):
                removed, kept = verify_queue_removal(
                    self.TOKENS, selected, (retained,))
                self.assertEqual((removed, kept), (selected, retained))

    def test_invalid_removal_evidence_is_rejected(self):
        first, second = self.TOKENS
        bad = [
            (None, (first,)),
            (second, ()),
            (second, (first, first)),
            (second, ("OTHER",)),
            (first, (first,)),
        ]
        for selected, reopened in bad:
            with self.subTest(selected=selected, reopened=reopened), \
                    self.assertRaises(ValueError):
                verify_queue_removal(self.TOKENS, selected, reopened)


class SteeringToolingPathTests(unittest.TestCase):
    def test_steering_paths_select_cli_regressions(self):
        from tooling_changes import affects_cli

        for path in ("gateway/steering.py", "gateway/test_steering.py",
                     "gateway/opencode/test_steering_integration.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))
        self.assertFalse(affects_cli("docs/steering.md"))


if __name__ == "__main__":
    unittest.main()
