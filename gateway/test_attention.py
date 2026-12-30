"""Offline regressions for the compact attention/navigation fallback (#444)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

try:
    from . import attention
except ImportError:
    import attention


class AttentionIndexTests(unittest.TestCase):
    def test_pending_child_approval_locates_child_session_parent_and_worktree(self):
        event = {
            "kind": "approval",
            "id": "approval-1",
            "session": "ses_child",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktrees/right-owner",
            "resource": "attention-child.txt",
            "preview": "Allow once edit attention-child.txt",
        }
        report = attention.build_report([event])
        self.assertEqual(report["schema"], "opencode-attention-v1")
        self.assertEqual(len(report["items"]), 1)
        item = report["items"][0]
        self.assertEqual(item["kind"], "approval")
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["parent_session"], "ses_parent")
        self.assertEqual(item["worktree_name"], "right-owner")
        self.assertEqual(item["target"], {
            "session": "ses_child",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktrees/right-owner",
        })
        self.assertIn("pending approval", report["indicator"])
        self.assertIn("right-owner", report["indicator"])
        self.assertIn("ses_child", report["indicator"])

        index = attention.AttentionIndex()
        index.ingest([event])
        located = index.locate(kind="approval", worktree="/fixture/worktrees/right-owner")
        self.assertIsNotNone(located)
        self.assertEqual(located["target"]["session"], "ses_child")
        self.assertEqual(located["target"]["parent_session"], "ses_parent")
        self.assertIsNone(index.locate(kind="approval", worktree="/fixture/other"))

    def test_parent_active_lookup_selects_child_and_matching_worktree(self):
        events = [
            {
                "kind": "approval",
                "id": "approval-a",
                "session": "ses_child_a",
                "parent_session": "ses_parent_a",
                "worktree": "/fixture/worktrees/child-a",
                "resource": "a.txt",
            },
            {
                "kind": "approval",
                "id": "approval-b",
                "session": "ses_child_b",
                "parent_session": "ses_parent_b",
                "worktree": "/fixture/worktrees/child-b",
                "resource": "b.txt",
            },
        ]
        index = attention.AttentionIndex()
        index.ingest(events)
        located = index.locate(
            kind="approval",
            session="ses_parent_a",
            worktree="/fixture/worktrees/child-a",
        )
        self.assertIsNotNone(located)
        self.assertEqual(located["target"], {
            "session": "ses_child_a",
            "parent_session": "ses_parent_a",
            "worktree": "/fixture/worktrees/child-a",
        })
        self.assertEqual(located["worktree_name"], "child-a")
        self.assertIsNone(index.locate(
            kind="approval",
            session="ses_parent_a",
            worktree="/fixture/worktrees/child-b",
        ))
        by_child = index.locate(kind="approval", session="ses_child_b")
        self.assertEqual(by_child["target"]["worktree"], "/fixture/worktrees/child-b")

    def test_child_wrapper_normalization_is_exact_and_expected_marker_only(self):
        marker = "ATTN-RECONNECT-CHILD-5EC5819C"
        wrapped = "You are a subagent spawned by another session.\n" + marker
        self.assertEqual(len(wrapped), 76)
        self.assertEqual(attention.child_wrapper_marker(wrapped, [marker]), marker)
        self.assertEqual(
            attention.child_wrapper_marker(
                wrapped[:47] + "context\n" + marker + "  \n", [marker]),
            marker)
        self.assertIsNone(attention.child_wrapper_marker(wrapped, ["OTHER"]))
        self.assertIsNone(attention.child_wrapper_marker(marker, [marker]))
        self.assertIsNone(attention.child_wrapper_marker(
            "Unrelated prefix\n" + marker, [marker]))
        self.assertIsNone(attention.child_wrapper_marker(wrapped + "-extra", [marker]))
        self.assertIsNone(attention.child_wrapper_marker(
            wrapped + "\ntrailing", [marker]))

        originals = ["parent prompt", wrapped, "ATTN-OTHER"]
        normalized = attention.normalize_child_wrappers(
            originals, expected=[marker])
        self.assertEqual(normalized[:len(originals)], originals)
        self.assertEqual(normalized.count(marker), 1)
        self.assertEqual(normalized[-1], marker)
        self.assertEqual(
            attention.normalize_child_wrappers(originals, expected=["OTHER"]),
            originals)

    def test_cancel_events_clear_pending_items_and_reconnect_stays_clear(self):
        approval = {
            "kind": "approval",
            "id": "approval-cancel-1",
            "session": "ses_child",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktrees/cancel",
            "resource": "attention-child.txt",
        }
        failed = {
            "kind": "failed_test",
            "id": "failed-cancel-1",
            "session": "ses_parent",
            "worktree": "/fixture/worktrees/cancel",
            "marker": "FAIL-1",
        }
        index = attention.AttentionIndex()
        index.ingest([approval, failed])
        self.assertIsNotNone(index.locate(kind="approval"))

        index.ingest([{
            "kind": "approval_cancelled",
            "target_id": "approval-cancel-1",
            "worktree": "/fixture/worktrees/cancel",
        }])
        self.assertIsNone(index.locate(kind="approval"))
        self.assertIsNotNone(index.locate(kind="failed_test"))
        self.assertEqual(index.invalid_events, 0)

        # Reconnecting with just the cancel event keeps the report clear; a
        # replayed still-active event after a cancel is re-surfaced as a new alert
        # because the index no longer holds it.
        report = attention.build_report(
            [{"kind": "approval_cancelled", "target_id": "approval-cancel-1"}],
            previous=index.snapshot(),
        )
        self.assertEqual(report["alerts"], [])
        self.assertEqual([item["kind"] for item in report["items"]], ["failed_test"])
        self.assertEqual(report["invalid_events"], 0)
        cancelled_again = attention.build_report(
            [{"kind": "cancel", "target_id": "approval-cancel-1"}],
            previous=index.snapshot(),
        )
        self.assertEqual(cancelled_again["items"][0]["kind"], "failed_test")

        # Unknown target ids and mismatched ids leave other items untouched.
        untouched = attention.build_report([failed, approval, {
            "kind": "cancel", "target_id": "does-not-exist",
        }])
        self.assertEqual(len(untouched["items"]), 2)
        cleared = attention.build_report([failed], previous=index.snapshot())
        self.assertEqual(len(cleared["items"]), 1)
        self.assertEqual(cleared["items"][0]["kind"], "failed_test")

    def test_cancel_by_kind_and_resolve_alias_clear_matching_items(self):
        events = [
            {"kind": "approval", "id": "a1", "session": "ses_child"},
            {"kind": "approval", "id": "a2", "session": "ses_child"},
            {"kind": "completed_job", "id": "j1", "session": "ses_parent"},
        ]
        index = attention.AttentionIndex()
        index.ingest(events)
        index.ingest([{"kind": "permission_resolved"}])
        self.assertEqual(
            [item["kind"] for item in index.items()], ["completed_job"])
        self.assertIsNone(index.locate(kind="approval"))
        index.ingest([{"kind": "resolve", "target_id": "j1"}])
        self.assertEqual(index.items(), [])
        # Malformed cancels without a resolvable kind are defaulted to approval
        # only when they carry a recognised resolve/cancel alias.
        index.ingest([{"kind": "approval", "session": "ses_child"}])
        index.ingest([{"kind": "unknown_thing"}])
        self.assertEqual(len(index.items()), 1)
        self.assertEqual(index.invalid_events, 1)

    def test_unread_tab_fallback_is_compact_cancellable_and_does_not_change_base_counts(self):
        report = attention.build_report([{
            "kind": "unread_tab",
            "id": "unread-1",
            "session": "ses_inactive",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktrees/unread",
            "resource": "unread-child.txt",
        }])
        self.assertEqual(len(report["items"]), 1)
        item = report["items"][0]
        self.assertEqual(item["kind"], "unread_tab")
        self.assertEqual(item["status"], "unread")
        self.assertEqual(item["priority"], 3)
        self.assertEqual(item["target"], {
            "session": "ses_inactive",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktrees/unread",
        })
        self.assertEqual(report["counts"], {
            "approval": 0, "failed_test": 0, "completed_job": 0, "unread_tab": 1,
        })
        self.assertEqual(
            report["indicator"], "attention: 1 unread tab (unread @ ses_inactive)")
        with_secret = attention.build_report([{
            "kind": "unread_tab",
            "session": "ses-unread-secret",
            "preview": "unread sk-ant-FAKE-444-UNREAD1234 token",
            "redact": "ses-unread-secret",
        }])
        serialized = json.dumps(with_secret, sort_keys=True)
        self.assertNotIn("ses-unread-secret", serialized)
        self.assertNotIn("sk-ant-FAKE", serialized)
        self.assertIn(attention.REDACTED, serialized)
        index = attention.AttentionIndex()
        index.ingest([{
            "kind": "unread_tab",
            "id": "unread-1",
            "session": "ses_inactive",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktrees/unread",
        }])
        self.assertIsNotNone(index.locate(kind="unread_tab", session="ses_inactive"))
        self.assertIsNotNone(index.locate(kind="unread_tab", session="ses_parent"))
        index.ingest([{"kind": "unread_tab_resolved", "target_id": "unread-1"}])
        self.assertEqual(index.items(), [])
        index.ingest([
            {"kind": "unread_tab", "id": "unread-2", "session": "ses_inactive"},
            {"kind": "unread_tab", "id": "unread-3", "session": "ses_other"},
        ])
        index.ingest([{"kind": "unread_tab_cancelled"}])
        self.assertEqual(index.items(), [])
        self.assertEqual(index.invalid_events, 0)
        # Existing reports without unread rows keep the original counts shape.
        base = attention.build_report([])
        self.assertEqual(base["counts"], {
            "approval": 0, "failed_test": 0, "completed_job": 0,
        })

    def test_failed_test_and_completed_job_are_compact_and_ordered(self):
        report = attention.build_report([
            {
                "kind": "completed_job",
                "session": "ses_parent",
                "parent_session": "ses_root",
                "worktree": "/fixture/worktree",
                "job": "job-1",
                "output": "ATTN-JOB-OUTPUT fixture",
            },
            {
                "kind": "failed_test",
                "session": "ses_parent",
                "worktree": "/fixture/worktree",
                "description": "python fixture_test.py",
                "preview": "ATTN-TEST-FAIL exit code 1",
            },
        ])
        self.assertEqual([item["kind"] for item in report["items"]],
                         ["failed_test", "completed_job"])
        self.assertEqual(report["counts"], {
            "approval": 0, "failed_test": 1, "completed_job": 1,
        })
        self.assertEqual([item["status"] for item in report["items"]],
                         ["failed", "completed"])
        self.assertIn("failed test", report["indicator"])
        self.assertIn("completed job", report["indicator"])
        self.assertEqual(report["items"][0]["target"]["worktree"], "/fixture/worktree")
        self.assertEqual(report["items"][1]["target"]["session"], "ses_parent")

    def test_empty_and_invalid_events_do_not_create_items(self):
        report = attention.build_report([
            "not-an-object",
            {"kind": "unknown"},
            {"kind": "job", "state": "running"},
            {},
        ])
        self.assertEqual(report["items"], [])
        self.assertEqual(report["alerts"], [])
        self.assertEqual(report["indicator"], "attention: clear")
        self.assertEqual(report["invalid_events"], 4)

    def test_reconnect_replay_suppresses_duplicate_alerts(self):
        event = {
            "kind": "completed_job",
            "id": "job-complete-1",
            "session": "ses_child",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktree",
            "job": "job-build",
            "output": "ATTN-JOB-COMPLETE",
        }
        first = attention.build_report([event])
        self.assertEqual(len(first["alerts"]), 1)
        self.assertEqual(len(first["items"]), 1)

        reconnect = attention.build_report([event, event], previous=first)
        self.assertEqual(reconnect["alerts"], [])
        self.assertEqual(len(reconnect["items"]), 1)
        self.assertEqual(reconnect["duplicates_suppressed"], 2)
        self.assertEqual(reconnect["indicator"], first["indicator"])

        # Stable identity works even when an event has no explicit id and the
        # reconnect replay refreshes only presentation text.
        no_id = {
            "kind": "failed_test",
            "session": "ses_parent",
            "worktree": "/fixture/worktree",
            "marker": "TEST-FAIL-1",
            "preview": "first preview",
        }
        replay = dict(no_id, preview="refreshed preview", at="later")
        initial = attention.build_report([no_id])
        resumed = attention.build_report([replay], previous=initial)
        self.assertEqual(resumed["alerts"], [])
        self.assertEqual(resumed["duplicates_suppressed"], 1)
        self.assertEqual(len(resumed["items"]), 1)
        self.assertEqual(resumed["items"][0]["preview"], "first preview")

    def test_reconnect_explicit_id_ignores_refreshed_and_partial_replay(self):
        event = {
            "kind": "approval",
            "id": "approval-stable",
            "session": "ses_child",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktree",
            "resource": "attention-child.txt",
            "preview": "Allow once edit attention-child.txt",
        }
        first = attention.build_report([event])
        refreshed = dict(
            event,
            preview="refreshed preview",
            description="refreshed label",
            at="later",
        )
        resumed = attention.build_report([refreshed], previous=first)
        self.assertEqual(resumed["alerts"], [])
        self.assertEqual(resumed["duplicates_suppressed"], 1)
        self.assertEqual(resumed["items"][0]["preview"],
                         "Allow once edit attention-child.txt")
        self.assertEqual(resumed["items"][0]["target"], {
            "session": "ses_child",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktree",
        })

        partial = attention.build_report(
            [{"kind": "approval", "id": "approval-stable",
              "preview": "partial replay"}],
            previous=first,
        )
        self.assertEqual(partial["alerts"], [])
        self.assertEqual(partial["duplicates_suppressed"], 1)
        self.assertEqual(partial["items"][0]["target"]["worktree"],
                         "/fixture/worktree")

        new_event = {
            "kind": "failed_test",
            "id": "failed-stable",
            "session": "ses_parent",
            "worktree": "/fixture/worktree",
            "preview": "fixture test failed",
        }
        mixed = attention.build_report([refreshed, new_event], previous=first)
        self.assertEqual([item["kind"] for item in mixed["alerts"]],
                         ["failed_test"])
        self.assertEqual(mixed["duplicates_suppressed"], 1)
        self.assertEqual(len(mixed["items"]), 2)

    def test_output_preview_and_labels_omit_fake_credentials(self):
        fake = "sk-ant-FAKE-444-0123456789ABCDEF"
        explicit = "fixture-explicit-secret-value"
        report = attention.build_report([{
            "kind": "completed_job",
            "session": "ses_parent",
            "worktree": "/fixture/worktree",
            "command": f"fixture --token {explicit}",
            "preview": (
                f"ATTN-PREVIEW-PREFIX {fake}\nAuthorization: Bearer {fake}\n"
                f"password={explicit} trailing proof"
            ),
            "redact": [explicit],
        }])
        serialized = json.dumps(report, sort_keys=True)
        self.assertNotIn(fake, serialized)
        self.assertNotIn(explicit, serialized)
        self.assertNotIn("sk-ant-FAKE", serialized)
        self.assertIn("ATTN-PREVIEW-PREFIX", serialized)
        self.assertIn("trailing proof", serialized)
        self.assertIn(attention.REDACTED, report["items"][0]["preview"])
        self.assertIn(attention.REDACTED, report["items"][0]["label"])

    def test_explicit_secrets_are_redacted_from_location_fields_and_targets(self):
        secret = "fixture-location-secret-444"
        fake = "sk-ant-FAKE-444-LOCATION1234"
        report = attention.build_report([{
            "kind": "approval",
            "id": "approval-location-secret",
            "session": f"ses-{secret}-{fake}",
            "parent_session": f"parent-{secret}",
            "worktree": f"/fixture/{secret}/{fake}",
            "redact": [secret],
        }])
        serialized = json.dumps(report, sort_keys=True)
        self.assertNotIn(secret, serialized)
        self.assertNotIn(fake, serialized)
        item = report["items"][0]
        for value in (item["session"], item["parent_session"], item["worktree"],
                      item["worktree_name"], item["target"]["session"],
                      item["target"]["parent_session"], item["target"]["worktree"]):
            self.assertNotIn(secret, value)
            self.assertNotIn(fake, value)
        self.assertIn(attention.REDACTED, report["indicator"])

    def test_single_string_secret_and_all_preview_fields_are_redacted(self):
        one_secret = "fixture-single-secret-444"
        self.assertEqual(
            attention.redact_preview(one_secret, secrets=one_secret),
            attention.REDACTED)
        self.assertEqual(
            attention.redact_preview(f"prefix {one_secret} suffix",
                                     secrets=one_secret),
            f"prefix {attention.REDACTED} suffix")
        fake = "sk-ant-FAKE-444-SINGLESTRING1234"
        for key in ("preview", "output", "output_preview", "snippet",
                    "text", "message", "error"):
            with self.subTest(field=key):
                report = attention.build_report([{
                    "kind": "completed_job",
                    "session": "ses_parent",
                    "worktree": "/fixture/worktree",
                    "description": f"fixture --token {one_secret}",
                    key: f"KEEP-{key} {fake} {one_secret}",
                    "redact": one_secret,
                }])
                serialized = json.dumps(report, sort_keys=True)
                self.assertNotIn(fake, serialized)
                self.assertNotIn(one_secret, serialized)
                self.assertIn(f"KEEP-{key}", serialized)
                item = report["items"][0]
                self.assertIn("fixture", item["label"])
                self.assertIn(attention.REDACTED, item["label"])
                self.assertEqual(
                    item["preview"],
                    f"KEEP-{key} {attention.REDACTED} {attention.REDACTED}",
                )

    def test_preview_is_bounded_and_single_line(self):
        preview = attention.redact_preview("first\nsecond\tthird fourth fifth", limit=20)
        self.assertNotIn("\n", preview)
        self.assertNotIn("\t", preview)
        self.assertLessEqual(len(preview), 20)
        self.assertTrue(preview.endswith("..."))
        self.assertIsNone(attention.redact_preview("   \n  "))
        self.assertIsNone(attention.redact_preview(None))


class AttentionCliTests(unittest.TestCase):
    def test_cli_reads_events_and_previous_report_without_duplicate_alert(self):
        event = {
            "kind": "completed_job",
            "id": "job-cli",
            "session": "ses_parent",
            "worktree": "/fixture/worktree",
            "output": "ATTN-OUTPUT sk-ant-FAKE-444-ABCDEFGHIJ",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            events = root / "events.json"
            previous = root / "previous.json"
            events.write_text(json.dumps({"events": [event]}))
            first = subprocess.run(
                [sys.executable, "-B", str(HERE / "attention.py"), str(events)],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            first_report = json.loads(first.stdout)
            self.assertEqual(len(first_report["alerts"]), 1)
            self.assertNotIn("sk-ant-FAKE", first.stdout)
            previous.write_text(json.dumps(first_report))
            second = subprocess.run(
                [sys.executable, "-B", str(HERE / "attention.py"),
                 "--previous", str(previous), str(events)],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            second_report = json.loads(second.stdout)
            self.assertEqual(second_report["alerts"], [])
            self.assertEqual(second_report["duplicates_suppressed"], 1)
            self.assertEqual(len(second_report["items"]), 1)

    def test_cli_rejects_malformed_input_without_printing_secret(self):
        with tempfile.TemporaryDirectory() as temp:
            bad = Path(temp) / "bad.json"
            bad.write_text('{"events": [sk-ant-FAKE-444-SECRETVALUE')
            result = subprocess.run(
                [sys.executable, "-B", str(HERE / "attention.py"), str(bad)],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("sk-ant-FAKE", result.stdout + result.stderr)

    def test_cli_previous_suppresses_replayed_alert_and_keeps_new_alert(self):
        original = {
            "kind": "approval",
            "id": "approval-cli-stable",
            "session": "ses_child",
            "parent_session": "ses_parent",
            "worktree": "/fixture/worktree",
            "resource": "attention-child.txt",
            "preview": "Allow once sk-ant-FAKE-444-CLIPREVIOUS",
        }
        replayed = dict(original, preview="refreshed replay text", at="later")
        new_event = {
            "kind": "failed_test",
            "id": "failed-cli-new",
            "session": "ses_parent",
            "worktree": "/fixture/worktree",
            "preview": "fixture test failed",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            events = root / "events.json"
            previous = root / "previous.json"
            events.write_text(json.dumps({"events": [original]}))
            first = subprocess.run(
                [sys.executable, "-B", str(HERE / "attention.py"), str(events)],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertNotIn("sk-ant-FAKE", first.stdout)
            previous.write_text(first.stdout)
            events.write_text(json.dumps({"events": [replayed, new_event]}))
            second = subprocess.run(
                [sys.executable, "-B", str(HERE / "attention.py"),
                 "--previous", str(previous), str(events)],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            second_report = json.loads(second.stdout)
            self.assertEqual([item["kind"] for item in second_report["alerts"]],
                             ["failed_test"])
            self.assertEqual(second_report["duplicates_suppressed"], 1)
            self.assertEqual(len(second_report["items"]), 2)
            self.assertEqual(second_report["items"][0]["kind"], "approval")
            self.assertEqual(second_report["items"][0]["target"]["session"],
                             "ses_child")


class AttentionProbeHelperTests(unittest.TestCase):
    @staticmethod
    def _probe():
        import importlib.util
        path = HERE / "opencode" / "test_attention_integration.py"
        spec = importlib.util.spec_from_file_location(
            "attention_probe_helpers_for_tests", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_elapsed_ms_handles_valid_missing_and_skewed_timestamps(self):
        probe = self._probe()
        self.assertEqual(probe.elapsed_ms(1000, 1250), 250)
        self.assertEqual(probe.elapsed_ms(1250, 1000), 0)
        self.assertIsNone(probe.elapsed_ms(None, 1250))
        self.assertIsNone(probe.elapsed_ms(1000, None))

    def test_last_event_ms_filters_scenario_and_stage_for_discovery_time(self):
        probe = self._probe()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rows = [
                {"scenario": "failed_job", "stage": "test-command-dispatched",
                 "epoch_ms": 100},
                {"scenario": "redaction", "stage": "test-command-dispatched",
                 "epoch_ms": 999},
                {"scenario": "failed_job", "stage": "test-command-dispatched",
                 "epoch_ms": 200},
                {"scenario": "failed_job", "stage": "job-child-responded",
                 "epoch_ms": 500},
            ]
            (root / "attention-events.jsonl").write_text(
                "\n".join([json.dumps(row) for row in rows]
                          + ["not-json", ""]))
            self.assertEqual(
                probe.last_event_ms(root, "failed_job",
                                    "test-command-dispatched"), 200)
            self.assertEqual(
                probe.last_event_ms(root, "failed_job", "job-child-responded"),
                500)
            self.assertIsNone(
                probe.last_event_ms(root, "failed_job", "missing-stage"))

    def test_visible_elapsed_only_reports_time_for_visible_markers(self):
        probe = self._probe()
        self.assertEqual(probe.visible_elapsed_ms(1000, True, 1350), 350)
        self.assertIsNone(probe.visible_elapsed_ms(1000, False, 1350))
        self.assertIsNone(probe.visible_elapsed_ms(1000, True, None))
        self.assertIsNone(probe.visible_elapsed_ms(None, True, 1350))

    def test_failed_test_detection_uses_visible_failure_report_not_raw_output(self):
        probe = self._probe()
        raw = {"visible": True, "visible_ms": 1250}
        report = {"visible": True, "visible_ms": 1700}
        timing = probe.failed_test_timing(1000, raw, report)
        self.assertEqual(timing["failed_test_elapsed_ms"], 700)
        self.assertEqual(timing["failed_test_detection_source"], "report")
        self.assertTrue(timing["failed_test_output_visible"])
        self.assertTrue(timing["failed_test_report_visible"])
        self.assertEqual(timing["failed_test_output_elapsed_ms"], 250)

        # Raw output may be collapsed/absent while the failure report is visible.
        timing = probe.failed_test_timing(
            2000, {"visible": False, "visible_ms": None}, report)
        self.assertEqual(timing["failed_test_elapsed_ms"], 0)
        self.assertFalse(timing["failed_test_output_visible"])
        self.assertIsNone(timing["failed_test_output_elapsed_ms"])

        # No visible failure report is null, never a timeout-derived or raw-output time.
        timing = probe.failed_test_timing(1000, raw, {"visible": False, "visible_ms": None})
        self.assertIsNone(timing["failed_test_elapsed_ms"])
        self.assertIsNone(timing["failed_test_detection_source"])
        self.assertEqual(timing["failed_test_output_elapsed_ms"], 250)
        self.assertIsNone(probe.failed_test_timing(1000, None, None)["failed_test_elapsed_ms"])

    def test_duplicate_replay_detection_requires_observable_growth_or_requests(self):
        probe = self._probe()
        before = {"rows_with_marker": 1, "occurrences": 1}
        same = {"rows_with_marker": 1, "occurrences": 1}
        self.assertFalse(probe.duplicate_replay_observed(
            resumed=True, provider_requests=0,
            before_stats=before, after_stats=same,
            before_occurrences=1, after_occurrences=1))
        self.assertTrue(probe.duplicate_replay_observed(
            resumed=True, provider_requests=1,
            before_stats=before, after_stats=same,
            before_occurrences=1, after_occurrences=1))
        self.assertTrue(probe.duplicate_replay_observed(
            resumed=True, provider_requests=0,
            before_stats=before,
            after_stats={"rows_with_marker": 2, "occurrences": 2},
            before_occurrences=1, after_occurrences=1))
        self.assertTrue(probe.duplicate_replay_observed(
            resumed=True, provider_requests=0,
            before_stats=before, after_stats=same,
            before_occurrences=1, after_occurrences=2))
        self.assertIsNone(probe.duplicate_replay_observed(
            resumed=False, provider_requests=0,
            before_stats=before, after_stats=same,
            before_occurrences=1, after_occurrences=1))
        self.assertIsNone(probe.duplicate_replay_observed(
            resumed=True, provider_requests=0,
            before_stats=None, after_stats=same,
            before_occurrences=1, after_occurrences=1))

    def test_failure_result_is_visible_scrubbed_and_persists_no_screen_data(self):
        probe = self._probe()
        exc = RuntimeError(
            f"terminal frame \x1b[31mraw text\x1b[0m {probe.FAKE_CREDENTIAL} "
            "and another sk-ant-FAKE-444-ERROR12345 token")
        failure = probe.failure_result(exc)
        self.assertEqual(failure["status"], "error")
        self.assertTrue(failure["failure_visible"])
        self.assertFalse(failure["raw_screen_persisted"])
        self.assertEqual(failure["unverified"], [failure["failure_reason"]])
        serialized = json.dumps(failure, sort_keys=True)
        self.assertNotIn("raw text", serialized)
        self.assertNotIn("sk-ant-FAKE", serialized)
        self.assertNotIn("RuntimeError", serialized)
        self.assertIn("details omitted", serialized)

    def test_duplicate_alert_requires_replay_duplicate_and_visible_alert_word(self):
        probe = self._probe()
        self.assertTrue(probe.duplicate_alert_observed(
            duplicate_replay=True, alert_words_visible=True))
        self.assertFalse(probe.duplicate_alert_observed(
            duplicate_replay=False, alert_words_visible=True))
        self.assertFalse(probe.duplicate_alert_observed(
            duplicate_replay=True, alert_words_visible=False))
        self.assertIsNone(probe.duplicate_alert_observed(
            duplicate_replay=None, alert_words_visible=True))
        self.assertIsNone(probe.duplicate_alert_observed(
            duplicate_replay=True, alert_words_visible=None))

    def test_unread_tab_record_preserves_native_observation_and_fallback_decision(self):
        probe = self._probe()
        observed = probe.unread_tab_record({
            "native_unread_indicator_observed": True,
            "active_view_contains_inactive_title": True,
            "active_view_contains_unread_word": False,
            "session_list_opened": True,
            "session_list_shows_inactive_title": True,
            "session_list_shows_both_titles": True,
        })
        self.assertTrue(observed["native_unread_tab_observed"])
        self.assertEqual(
            observed["fallback_decision"],
            "native_unread_tab_observed_fallback_not_required")
        self.assertEqual(observed["effective_profile"], probe.PROFILE_RECORD)
        self.assertFalse(observed["effective_profile"]["effective_operator_profile"])

        not_observed = probe.unread_tab_record({
            "native_unread_indicator_observed": False,
            "active_view_contains_inactive_title": False,
            "active_view_contains_unread_word": False,
            "session_list_opened": True,
            "session_list_shows_inactive_title": True,
            "session_list_shows_both_titles": True,
        })
        self.assertFalse(not_observed["native_unread_tab_observed"])
        self.assertEqual(
            not_observed["fallback_decision"],
            "native_unread_tab_not_observed_fallback_attention_index")

        unverified = probe.unread_tab_record({})
        self.assertIsNone(unverified["native_unread_tab_observed"])
        self.assertEqual(
            unverified["fallback_decision"], "unread_tab_unverified")

    def test_fallback_decision_reuses_child_navigation_and_redaction_observations(self):
        probe = self._probe()
        evidence = {"scenarios": {
            "unread": {"native_unread_indicator_observed": False},
            "approval": {"child_session_navigated": False},
            "redaction": {"preview_omits_fake_credential": True},
        }}
        decision = probe.fallback_decision_record(evidence)
        self.assertEqual(
            decision["decision"],
            "native_unread_tab_not_observed_use_compact_fallback")
        self.assertEqual(decision["reused_observations"], {
            "child_session_navigated": False,
            "preview_omits_fake_credential": True,
        })
        self.assertEqual(decision["effective_profile"], probe.PROFILE_RECORD)

        evidence["scenarios"]["approval"]["child_session_navigated"] = True
        self.assertEqual(
            probe.fallback_decision_record(evidence)["decision"],
            "fallback_decision_unverified")
        evidence["scenarios"]["approval"]["child_session_navigated"] = False
        evidence["scenarios"]["redaction"]["preview_omits_fake_credential"] = False
        self.assertEqual(
            probe.fallback_decision_record(evidence)["decision"],
            "fallback_decision_unverified")
        evidence["scenarios"]["unread"]["native_unread_indicator_observed"] = True
        self.assertEqual(
            probe.fallback_decision_record(evidence)["decision"],
            "native_unread_tab_observed_fallback_not_required")
        self.assertEqual(
            probe.fallback_decision_record({})["decision"],
            "fallback_decision_unverified")

    def test_acceptance_evidence_requires_both_timings_even_when_collection_exits_zero(self):
        probe = self._probe()
        evidence = {"scenarios": {"failed_job": {
            "status": "collected",
            "failed_test_elapsed_ms": 700,
            "completed_job_elapsed_ms": 0,
        }}}
        accepted = probe.acceptance_evidence(evidence)
        self.assertFalse(accepted["failure_visible"])
        self.assertEqual(accepted["missing_required_timings"], [])
        self.assertEqual(
            accepted["required_timings"],
            ["failed_test_elapsed_ms", "completed_job_elapsed_ms"])

        for missing in (
                {"failed_test_elapsed_ms": 700},
                {"completed_job_elapsed_ms": 0},
                {"failed_test_elapsed_ms": None, "completed_job_elapsed_ms": 0},
                {"failed_test_elapsed_ms": 700, "completed_job_elapsed_ms": None},
                {"failed_test_elapsed_ms": True, "completed_job_elapsed_ms": 0},
                {"failed_test_elapsed_ms": -1, "completed_job_elapsed_ms": 0},
        ):
            with self.subTest(missing=missing):
                record = probe.acceptance_evidence({
                    "scenarios": {"failed_job": {"status": "collected", **missing}}
                })
                self.assertTrue(record["failure_visible"])
                self.assertTrue(record["missing_required_timings"])
        missing_job = probe.acceptance_evidence({"scenarios": {}})
        self.assertTrue(missing_job["failure_visible"])
        self.assertEqual(
            missing_job["missing_required_timings"],
            ["failed_test_elapsed_ms", "completed_job_elapsed_ms"])
        malformed = probe.acceptance_evidence({"scenarios": {"failed_job": []}})
        self.assertTrue(malformed["failure_visible"])
        self.assertEqual(
            malformed["missing_required_timings"],
            ["failed_test_elapsed_ms", "completed_job_elapsed_ms"])
        malformed_decision = probe.fallback_decision_record(
            {"scenarios": {"unread": [], "approval": [], "redaction": []}})
        self.assertEqual(malformed_decision["decision"], "fallback_decision_unverified")
        self.assertEqual(malformed_decision["effective_profile"], probe.PROFILE_RECORD)
        fallback_with_missing_timings = probe.acceptance_evidence({
            "scenarios": {
                "failed_job": {"failed_test_elapsed_ms": 700},
                "unread": {"native_unread_indicator_observed": False},
                "approval": {"child_session_navigated": False},
                "redaction": {"preview_omits_fake_credential": True},
            },
        })
        self.assertTrue(fallback_with_missing_timings["failure_visible"])
        self.assertEqual(
            fallback_with_missing_timings["missing_required_timings"],
            ["completed_job_elapsed_ms"])
        self.assertEqual(
            fallback_with_missing_timings["fallback_decision"]["decision"],
            "native_unread_tab_not_observed_use_compact_fallback")

    def test_strict_acceptance_fails_missing_scenarios_and_timings(self):
        probe = self._probe()
        complete = {"scenarios": {
            "failed_job": {"status": "collected",
                           "failed_test_elapsed_ms": 700,
                           "completed_job_elapsed_ms": 250},
            "unread": {"status": "collected"},
        }}
        self.assertEqual(probe.strict_acceptance_failures(complete), [])

        incomplete = {"scenarios": {
            "failed_job": {"status": "collected", "failed_test_elapsed_ms": 700},
            "unread": {"status": "unverified"},
        }}
        failures = probe.strict_acceptance_failures(incomplete)
        self.assertIn("scenario unread was not collected", failures)
        self.assertIn("required timing missing: completed_job_elapsed_ms", failures)
        self.assertTrue(probe.acceptance_evidence(incomplete)["failure_visible"])
        self.assertEqual(
            probe.strict_acceptance_failures({"scenarios": {"failed_job": []}}),
            ["scenario failed_job was not collected",
             "required timing missing: failed_test_elapsed_ms",
             "required timing missing: completed_job_elapsed_ms"])


class AttentionToolingPathTests(unittest.TestCase):
    def test_attention_paths_select_cli_regressions(self):
        from tooling_changes import affects_cli

        for path in ("gateway/attention.py", "gateway/test_attention.py",
                     "gateway/opencode/test_attention_integration.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))
        self.assertFalse(affects_cli("docs/attention.md"))


if __name__ == "__main__":
    unittest.main()
