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
