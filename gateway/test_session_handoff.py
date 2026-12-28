import importlib.util
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

try:
    import background_jobs
    import session_handoff
    from tooling_changes import affects_cli
except ModuleNotFoundError:
    from gateway import background_jobs, session_handoff
    from gateway.tooling_changes import affects_cli

SCRIPT = Path(__file__).with_name("session_handoff.py").resolve()
MISSING_JOB = "job_0123456789abcdef"


class SessionHandoffSummaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.summaries = self.root / "summaries"
        self.jobs = self.root / "jobs"
        self.owner = "ses_fixture_handoff_owner"
        self.other = "ses_fixture_other_owner"
        self.started = []
        self.addCleanup(self.cancel_started)

    def cancel_started(self):
        for owner, job in reversed(self.started):
            try:
                background_jobs.cancel_job(self.jobs, owner, job, grace=0.2)
            except Exception:
                pass

    def start_sleep_job(self, owner, label):
        row = background_jobs.start_job(
            self.jobs, owner,
            [sys.executable, "-B", "-c", "import time; time.sleep(30)"],
            label=label, cwd=self.root,
        )
        self.started.append((owner, row["job"]))
        return row

    def wait_running(self, owner, job):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = background_jobs._refresh_job(self.jobs, owner, job)
            if row["state"] == "running":
                return row
            time.sleep(.05)
        self.fail(f"fixture job did not reach running: {row}")

    def test_summary_is_private_and_contains_only_lost_state(self):
        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            services=[{"name": "gateway", "available": False,
                       "detail": "fixture service unavailable"}],
            expected_jobs=[MISSING_JOB],
        )
        path = session_handoff.summary_path(self.owner, self.summaries)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(summary["session_id"], self.owner)
        self.assertFalse(summary["native_controls"]["duplicated_here"])
        self.assertEqual(set(summary["lost_state"]), {"background_jobs", "services"})
        missing = summary["lost_state"]["background_jobs"]["unavailable_jobs"]
        self.assertEqual([row["job"] for row in missing], [MISSING_JOB])
        self.assertEqual(missing[0]["state"], "unavailable")
        self.assertIn("status_command", missing[0]["recovery_path"])
        self.assertIn(MISSING_JOB, missing[0]["recovery_path"]["status_command"])
        service = summary["lost_state"]["services"][0]
        self.assertFalse(service["available"])
        self.assertIn("instruction", service["recovery_path"])
        self.assertTrue(service["recovery_path"]["instruction"])
        kinds = {entry["kind"] for entry in summary["recovery_paths"]}
        self.assertEqual(kinds, {"unavailable_job", "unavailable_service"})
        self.assertEqual(session_handoff.read_summary(
            self.owner, state_dir=self.summaries), summary)
        stored_text = path.read_text()
        for native_field in (
            "worktree", "changed_files", "test_results", "open_approvals",
            "review", "recap", "findings", "decisions", "unfinished_tasks",
        ):
            with self.subTest(native_field=native_field):
                self.assertNotIn(native_field, stored_text)

    def test_live_owned_job_state_refreshes_without_leaking_other_owners(self):
        owned = self.start_sleep_job(self.owner, "fixture-build")
        self.wait_running(self.owner, owned["job"])
        other = background_jobs.start_job(
            self.jobs, self.other,
            [sys.executable, "-B", "-c", "pass"], label="other", cwd=self.root,
        )
        self.started.append((self.other, other["job"]))

        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            expected_jobs=[owned["job"]],
        )
        rows = summary["lost_state"]["background_jobs"]["jobs"]
        self.assertEqual([row["job"] for row in rows], [owned["job"]])
        self.assertTrue(rows[0]["active"])
        self.assertIn("status_command", rows[0]["recovery_path"])
        self.assertIn("output_command", rows[0]["recovery_path"])
        self.assertIn("cancel_command", rows[0]["recovery_path"])
        self.assertNotIn(other["job"], json.dumps(summary))

        background_jobs.cancel_job(self.jobs, self.owner, owned["job"], grace=0.5)
        refreshed = session_handoff.refresh_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs)
        row = refreshed["lost_state"]["background_jobs"]["jobs"][0]
        self.assertEqual(row["state"], "cancelled")
        self.assertFalse(row["active"])
        self.assertTrue(row["retry_allowed"])
        self.assertNotIn("cancel_command", row["recovery_path"])
        self.assertEqual(session_handoff.read_summary(
            self.owner, state_dir=self.summaries), refreshed)

    def test_reconnect_brief_identifies_native_state_without_persisting_it(self):
        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            expected_jobs=[MISSING_JOB],
        )
        path = session_handoff.summary_path(self.owner, self.summaries)
        before = path.read_text()
        native = {
            "worktree": "/fixture/worktree",
            "changed_files": ["app.py", "test_app.py"],
            "test_results": {"exit": 0, "marker": "TEST_FINDING"},
            "open_approvals": {"pending": 1, "question": "APPROVAL_FINDING"},
            "review": {"findings": ["REVIEW_FINDING"]},
            "recap": "RECAP_FINDING",
            "findings": ["FINDING_VALUE"],
            "decisions": ["DECISION_VALUE"],
            "unfinished_tasks": ["UNFINISHED_VALUE"],
        }
        brief = session_handoff.reconnect_brief(self.owner, native, summary=summary)
        self.assertTrue(brief["inspection_complete"])
        self.assertEqual(brief["missing_native"], [])
        self.assertEqual(brief["before_retry"]["worktree"], "/fixture/worktree")
        self.assertEqual(brief["before_retry"]["changed_files"], ["app.py", "test_app.py"])
        self.assertEqual(brief["review_and_recap"]["recap"], "RECAP_FINDING")
        self.assertEqual(brief["review_and_recap"]["decisions"], ["DECISION_VALUE"])
        self.assertEqual(brief["unavailable_jobs"][0]["job"], MISSING_JOB)
        self.assertFalse(brief["active_jobs"])
        self.assertEqual(path.read_text(), before)
        serialized = json.dumps(summary)
        for marker in ("/fixture/worktree", "TEST_FINDING", "APPROVAL_FINDING",
                       "REVIEW_FINDING", "RECAP_FINDING", "DECISION_VALUE",
                       "UNFINISHED_VALUE"):
            self.assertNotIn(marker, serialized)

        incomplete = session_handoff.reconnect_brief(self.owner, {}, summary=summary)
        self.assertFalse(incomplete["inspection_complete"])
        self.assertIn("worktree", incomplete["missing_native"])
        self.assertTrue(any(entry["kind"] == "native_recheck"
                            for entry in incomplete["recovery_paths"]))

    def test_rejects_symlinks_traversal_and_non_lost_fields(self):
        with self.assertRaises(ValueError):
            session_handoff.summary_path("../outside", self.summaries)
        with self.assertRaises(ValueError):
            session_handoff.build_summary("not-a-session")
        with self.assertRaises(ValueError):
            session_handoff._expected_jobs(["../job"])

        self.summaries.mkdir()
        target = self.summaries / f"{self.owner}.json"
        real = self.root / "real.json"
        real.write_text(json.dumps({
            "version": 1, "session_id": self.owner,
            "lost_state": {"background_jobs": {"jobs": []}, "services": []},
            "worktree": "/fixture/not-lost",
        }))
        target.symlink_to(real)
        with self.assertRaises(ValueError):
            session_handoff.read_summary(self.owner, state_dir=self.summaries)
        with self.assertRaises(ValueError):
            session_handoff.write_summary(
                self.owner, state_dir=self.summaries, job_state_dir=self.jobs)

        target.unlink()
        target.write_text(real.read_text())
        with self.assertRaises(ValueError):
            session_handoff.read_summary(self.owner, state_dir=self.summaries)

        session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs)
        tampered = json.loads(target.read_text())
        tampered["lost_state"]["background_jobs"]["jobs"] = [{
            "job": MISSING_JOB,
            "label": None,
            "state": "running",
            "active": True,
            "timed_out": False,
            "retry_allowed": False,
            "exit_code": None,
            "output_available": False,
            "recap": "native state must not be accepted here",
            "recovery_path": {
                "instruction": "inspect",
                "status_command": ["python3", "background_jobs.py"],
                "output_command": ["python3", "background_jobs.py"],
            },
        }]
        target.write_text(json.dumps(tampered))
        with self.assertRaises(ValueError):
            session_handoff.read_summary(self.owner, state_dir=self.summaries)

        bad_dir = self.root / "bad-dir"
        bad_dir.mkdir()
        link_dir = self.root / "link-dir"
        link_dir.symlink_to(bad_dir, target_is_directory=True)
        with self.assertRaises(ValueError):
            session_handoff.write_summary(
                self.owner, state_dir=link_dir, job_state_dir=self.jobs)

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT),
             "--state-dir", str(self.summaries),
             "--job-state-dir", str(self.jobs), *map(str, args)],
            cwd=self.root, capture_output=True, text=True, timeout=15,
        )

    def test_cli_round_trip_and_missing_summary_recovery(self):
        missing = self.cli("show", "--session", self.owner)
        self.assertEqual(missing.returncode, 4, missing.stderr)
        missing_report = json.loads(missing.stdout)
        self.assertFalse(missing_report["available"])
        self.assertIn("instruction", missing_report["recovery_path"])
        self.assertIn("command", missing_report["recovery_path"])

        written = self.cli(
            "write", "--session", self.owner,
            "--service", "gateway=unavailable",
            "--unavailable-service", "engram",
            "--expect-job", MISSING_JOB,
        )
        self.assertEqual(written.returncode, 0, written.stderr)
        write_report = json.loads(written.stdout)
        self.assertTrue(write_report["available"])
        self.assertEqual(write_report["session_id"], self.owner)
        summary = write_report["summary"]
        self.assertEqual(
            [row["name"] for row in summary["lost_state"]["services"]],
            ["engram", "gateway"])
        self.assertTrue(all(not row["available"] for row in summary["lost_state"]["services"]))

        shown = self.cli("show", "--session", self.owner)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(json.loads(shown.stdout)["summary"], summary)

        native_file = self.root / "native.json"
        native_file.write_text(json.dumps({
            "worktree": "/fixture/worktree",
            "changed_files": ["app.py"],
            "test_results": {"ok": True},
            "open_approvals": {"pending": 0},
            "review": {"findings": ["fixture finding"]},
            "recap": "fixture recap",
            "findings": ["fixture finding"],
            "decisions": ["fixture decision"],
            "unfinished_tasks": ["fixture task"],
        }))
        reconnect = self.cli(
            "reconnect", "--session", self.owner, "--native", native_file)
        self.assertEqual(reconnect.returncode, 0, reconnect.stderr)
        brief = json.loads(reconnect.stdout)["brief"]
        self.assertTrue(brief["inspection_complete"])
        self.assertEqual(brief["review_and_recap"]["recap"], "fixture recap")
        self.assertEqual(brief["before_retry"]["worktree"], "/fixture/worktree")

        invalid = self.cli("show", "--session", "../bad")
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("invalid", invalid.stderr)

    def test_prerequisite_normalizes_only_known_banner_and_requires_exact_version(self):
        integration_path = (
            Path(__file__).with_name("opencode") / "test_session_handoff_integration.py")
        spec = importlib.util.spec_from_file_location(
            "test_session_handoff_integration", integration_path)
        integration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(integration)

        for banner, canonical in (
            ("2.6.7\n", "2.6.7"),
            ("v2.6.7\n", "2.6.7"),
            ("opencode 2.6.7\n", "2.6.7"),
            ("opencode v2.6.7\n", "2.6.7"),
        ):
            with self.subTest(banner=banner):
                self.assertEqual(integration.canonical_version(banner), canonical)
                self.assertEqual(
                    integration.require_baseline_version(banner, 0),
                    banner.strip(),
                )

        for banner in (
            "", "2.6.70", "v2.6.70", "opencode v2.6.70", "12.6.7",
            "2.6.7-beta", "2.6.7.1", "opencode v2.6.8", "2.6.6",
            "opencode vv2.6.7", "OpenCode v2.6.7", "opencode v2.6.7 extra",
            "prefix opencode v2.6.7",
        ):
            with self.subTest(banner=banner):
                with self.assertRaises(integration.PrerequisiteError) as raised:
                    integration.require_baseline_version(banner, 0)
                self.assertIn("requires OpenCode 2.6.7", str(raised.exception))
                self.assertIn("observed ", str(raised.exception))

        with self.assertRaises(integration.PrerequisiteError) as raised:
            integration.require_baseline_version("opencode v2.6.7\n", 1)
        self.assertIn("observed opencode v2.6.7", str(raised.exception))

        with self.assertRaises(integration.PrerequisiteError) as raised:
            integration.require_baseline_version("opencode v2.6.8\n", 0)
        self.assertIn("observed opencode v2.6.8", str(raised.exception))

    def test_changed_paths_select_cli_regressions(self):
        for path in (
            "gateway/session_handoff.py",
            "gateway/test_session_handoff.py",
            "gateway/opencode/test_session_handoff_integration.py",
            "docs/session_handoff.md",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))


if __name__ == "__main__":
    unittest.main()
