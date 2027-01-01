import importlib.util
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, Mock, call, patch

try:
    import background_jobs
    import session_handoff
    from opencode import managed_session
    from tooling_changes import affects_cli
except ModuleNotFoundError:
    from gateway import background_jobs, session_handoff
    from gateway.opencode import managed_session
    from gateway.tooling_changes import affects_cli

SCRIPT = Path(__file__).with_name("session_handoff.py").resolve()
MISSING_JOB = "job_0123456789abcdef"


def load_handoff_integration():
    path = Path(__file__).with_name("opencode") / "test_session_handoff_integration.py"
    spec = importlib.util.spec_from_file_location("test_session_handoff_integration", path)
    integration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(integration)
    return integration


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

    def test_native_permission_digest_tracks_gated_resources(self):
        permission = {
            "id": "per_fixture_permission",
            "sessionID": self.owner,
            "action": "shell",
            "resources": ["write one marker"],
            "save": ["write *"],
            "source": {"type": "tool", "messageID": "msg_fixture", "id": "tool_fixture"},
        }
        original = session_handoff.approval_digest(permission, owner=self.owner)
        for field, value in (
            ("action", "edit"),
            ("resources", ["write another marker"]),
            ("save", []),
            ("source", {**permission["source"], "id": "another_tool"}),
        ):
            with self.subTest(field=field):
                changed = session_handoff.approval_digest(
                    {**permission, field: value}, owner=self.owner)
                self.assertNotEqual(changed, original)

    def test_managed_approval_listing_requires_a_complete_same_service_snapshot(self):
        state = self.root / "opencode/service.json"
        state.parent.mkdir()
        service = {"url": "http://127.0.0.1:43210", "password": "fixture-password", "pid": 101}
        state.write_text(json.dumps(service))
        state.chmod(0o600)
        env = {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root)}
        permission = {"id": "per_fixture", "sessionID": self.owner, "action": "shell",
                      "resources": ["fixture-resource"]}

        def response(data, status=200, *, restart=False):
            result = MagicMock()
            result.__enter__.return_value = result
            result.status = status

            def read(_limit):
                if restart:
                    state.write_text(json.dumps({**service, "pid": 102}))
                return json.dumps(data).encode()

            result.read.side_effect = read
            return result

        with patch.object(managed_session, "HTTPConnection") as connect:
            get_response = connect.return_value.getresponse
            get_response.side_effect = [response({"data": [permission]}), response({"data": []})]
            self.assertEqual(managed_session.managed_pending_approvals(self.owner, env), [permission])
            connect.assert_called_once_with("127.0.0.1", 43210, timeout=3)
            self.assertEqual([item.args[:2] for item in connect.return_value.request.call_args_list], [
                ("GET", f"/api/session/{self.owner}/permission"),
                ("GET", f"/api/session/{self.owner}/form"),
            ])
            get_response.side_effect = [response({"data": []}), response({"data": []})]
            self.assertEqual(managed_session.managed_pending_approvals(self.owner, env), [])
            for permission_response, form_response in (
                (response({"data": [{**permission, "sessionID": self.other}]}), response({"data": []})),
                (response({"data": []}), response({}, 503)),
                (response({"data": []}), response({"unexpected": []})),
                (response({"data": []}), response({"data": []}, restart=True)),
            ):
                get_response.side_effect = [permission_response, form_response]
                self.assertIsNone(managed_session.managed_pending_approvals(self.owner, env))
            state.write_text(json.dumps({**service, "url": "http://192.0.2.1:43210"}))
            connect.reset_mock()
            self.assertIsNone(managed_session.managed_pending_approvals(self.owner, env))
            connect.assert_not_called()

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
        # Recovery commands may contain paths like /review451/repo.
        # Check every JSON object for duplicated native fields, independent of values.
        stored_keys = set()

        def collect_keys(obj):
            stored_keys.update(obj)
            return obj

        self.assertEqual(json.loads(path.read_text(), object_hook=collect_keys), summary)
        for native_field in (
            "worktree", "changed_files", "test_results", "open_approvals",
            "review", "recap", "findings", "decisions", "unfinished_tasks",
        ):
            with self.subTest(native_field=native_field):
                self.assertNotIn(native_field, stored_keys)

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

        active_brief = session_handoff.reconnect_brief(
            self.owner, {}, summary=summary)
        self.assertTrue(active_brief["active_jobs"])
        self.assertIn(
            "Do not retry an active job", active_brief["retry_guidance"])
        self.assertIn(
            "still active", rows[0]["recovery_path"]["instruction"])

        background_jobs.cancel_job(self.jobs, self.owner, owned["job"], grace=0.5)
        refreshed = session_handoff.refresh_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs)
        row = refreshed["lost_state"]["background_jobs"]["jobs"][0]
        self.assertEqual(row["state"], "cancelled")
        self.assertFalse(row["active"])
        self.assertTrue(row["retry_allowed"])
        self.assertNotIn("cancel_command", row["recovery_path"])
        self.assertIn("no automatic retry", row["recovery_path"]["instruction"])
        terminal_brief = session_handoff.reconnect_brief(
            self.owner, {}, summary=refreshed)
        self.assertFalse(terminal_brief["active_jobs"])
        self.assertNotIn(
            "Do not retry an active job", terminal_brief["retry_guidance"])
        self.assertEqual(session_handoff.read_summary(
            self.owner, state_dir=self.summaries), refreshed)
        repeated = session_handoff.refresh_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs)
        self.assertEqual(repeated, refreshed)
        self.assertEqual(
            [row["job"] for row in repeated["lost_state"]["background_jobs"]["jobs"]],
            [owned["job"]],
        )
        self.assertEqual(
            repeated["lost_state"]["background_jobs"]["unavailable_jobs"], [])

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
        integration = load_handoff_integration()

        for banner, canonical in (
            ("2.7.0\n", "2.7.0"),
            ("v2.7.0\n", "2.7.0"),
            ("opencode 2.7.0\n", "2.7.0"),
            ("opencode v2.7.0\n", "2.7.0"),
        ):
            with self.subTest(banner=banner):
                self.assertEqual(integration.canonical_version(banner), canonical)
                self.assertEqual(
                    integration.require_baseline_version(banner, 0),
                    banner.strip(),
                )

        for banner in (
            "", "2.6.7", "2.7.00", "v2.7.00", "opencode v2.7.00", "12.7.0",
            "2.7.0-beta", "2.7.0.1", "opencode v2.6.8", "2.6.6",
            "opencode vv2.7.0", "OpenCode v2.7.0", "opencode v2.7.0 extra",
            "prefix opencode v2.7.0",
        ):
            with self.subTest(banner=banner):
                with self.assertRaises(integration.PrerequisiteError) as raised:
                    integration.require_baseline_version(banner, 0)
                self.assertIn("requires OpenCode 2.7.0", str(raised.exception))
                self.assertIn("observed ", str(raised.exception))

        with self.assertRaises(integration.PrerequisiteError) as raised:
            integration.require_baseline_version("opencode v2.7.0\n", 1)
        self.assertIn("observed opencode v2.7.0", str(raised.exception))

        with self.assertRaises(integration.PrerequisiteError) as raised:
            integration.require_baseline_version("opencode v2.6.8\n", 0)
        self.assertIn("observed opencode v2.6.8", str(raised.exception))

    def test_summary_server_waits_for_a_successful_session_list(self):
        integration = load_handoff_integration()
        with patch.object(integration.subprocess, "Popen") as spawn, \
                patch.object(integration, "free_port", return_value=12345), \
                patch.object(integration, "api_request", side_effect=[
                    (503, {}), (200, None), (200, []),
                ]) as api, patch.object(integration.time, "sleep"), \
                patch.object(integration.os, "killpg"):
            spawn.return_value.poll.return_value = None
            with integration.opencode_server(
                Path("fixture-binary"), {}, self.root, self.root / "serve.log",
                deadline=time.monotonic() + 10,
            ):
                self.assertEqual(api.call_count, 3)
                self.assertTrue(all(request.args[2:4] == ("GET", "/api/session")
                                    for request in api.call_args_list))

    def test_disconnect_waits_for_the_exact_pending_approval(self):
        integration = load_handoff_integration()
        question = integration.APPROVAL_QUESTION
        approval = {"id": "frm_fixture", "state": {"status": "pending"},
                    "fields": [{"description": question}]}
        api = Mock(side_effect=[
            (200, {"data": [{"id": "form_other", "title": "Other approval"}],
                   "unrelated": {"title": question}}),
            (200, {"data": [dict(approval, fields=[{"description": question + " Extra"}])]}),
            (200, {"data": [dict(approval, state={"status": "cancelled"})]}),
            (200, {"data": [approval]}),
        ])
        stop = Mock(return_value="SIGTERM")
        events = Mock()
        events.attach_mock(api, "api")
        events.attach_mock(stop, "stop")
        with patch.object(integration.time, "sleep"):
            form_id, before = integration.disconnect_with_approval(
                {"api": api, "stop": stop}, self.owner)
        self.assertEqual(form_id, approval["id"])
        self.assertTrue(before["approval_pending"])
        self.assertTrue(before["approval_question_listed"])
        self.assertEqual(events.mock_calls, [
            call.api("GET", f"/api/session/{self.owner}/form"),
        ] * 4 + [call.stop()])

        with self.assertRaisesRegex(integration.PrerequisiteError, "did not stop on SIGTERM"):
            integration.disconnect_with_approval({
                "api": Mock(return_value=(200, [approval])),
                "stop": Mock(return_value="SIGKILL"),
            }, self.owner)

    def test_missing_approval_blocks_restart_and_replacement_is_not_preservation(self):
        integration = load_handoff_integration()
        api = Mock(return_value=(200, {"data": []}))
        stop = Mock()
        with patch.object(integration.time, "monotonic", side_effect=[0, 0, 2]), \
                patch.object(integration.time, "sleep"):
            with self.assertRaisesRegex(integration.PrerequisiteError,
                                        "approval not confirmed before restart"):
                integration.disconnect_with_approval({"api": api, "stop": stop}, self.owner,
                                                     seconds=1)
        api.assert_called_once_with("GET", f"/api/session/{self.owner}/form")
        stop.assert_not_called()

        approval = {"id": "frm_fixture", "title": integration.APPROVAL_QUESTION}
        for rows, pending, confirmed in (
            ([], False, False),
            ([dict(approval, id="frm_replacement")], False, False),
            ([dict(approval, title="Other approval"), dict(approval, id="frm_replacement")],
             True, False),
            ([approval], True, True),
        ):
            with self.subTest(rows=rows):
                api = Mock(return_value=(200, {"data": rows}))
                snapshot = integration.approval_snapshot(api, self.owner, "frm_fixture")
                self.assertEqual(snapshot["approval_pending"], pending)
                self.assertEqual(snapshot["approval_question_listed"], confirmed)
                self.assertEqual(snapshot["confirmed_id"], "frm_fixture" if confirmed else None)
                api.assert_called_once_with("GET", f"/api/session/{self.owner}/form")

    def test_summary_records_only_pending_approval_presence_and_opaque_digests(self):
        descriptor = {
            "id": "frm_SECRET_ID",
            "question": "APPROVAL_SECRET_QUESTION",
            "fields": [{"description": "APPROVAL_SECRET_QUESTION"}],
            "authorization": "GRANT_SECRET_AUTHORIZATION",
        }
        digest = session_handoff.approval_digest(descriptor, owner=self.owner)
        self.assertRegex(digest, r"^sha256:[0-9a-f]{64}$")
        other_digest = session_handoff.approval_digest(descriptor, owner=self.other)
        self.assertNotEqual(digest, other_digest)

        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            approvals=[descriptor],
        )
        pending = summary["lost_state"]["pending_approvals"]
        self.assertEqual(pending, {"present": True, "digests": [digest]})
        path = session_handoff.summary_path(self.owner, self.summaries)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        text = path.read_text()
        for marker in ("frm_SECRET_ID", "APPROVAL_SECRET_QUESTION",
                       "GRANT_SECRET_AUTHORIZATION", "authorization", "question"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, text)

        other = session_handoff.write_summary(
            self.other, state_dir=self.summaries, job_state_dir=self.jobs,
            approvals=[descriptor],
        )
        self.assertEqual(
            other["lost_state"]["pending_approvals"]["digests"], [other_digest])
        self.assertNotEqual(
            other["lost_state"]["pending_approvals"]["digests"], pending["digests"])

        refreshed = session_handoff.refresh_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs)
        self.assertEqual(refreshed["lost_state"]["pending_approvals"], pending)
        self.assertEqual(session_handoff.read_summary(
            self.owner, state_dir=self.summaries), refreshed)

        tampered = json.loads(path.read_text())
        tampered["lost_state"]["pending_approvals"]["digests"] = ["APPROVAL_SECRET_QUESTION"]
        path.write_text(json.dumps(tampered))
        with self.assertRaises(ValueError):
            session_handoff.read_summary(self.owner, state_dir=self.summaries)

        tampered = json.loads(json.dumps(refreshed))
        tampered["lost_state"]["pending_approvals"]["question"] = "APPROVAL_SECRET_QUESTION"
        path.write_text(json.dumps(tampered))
        with self.assertRaises(ValueError):
            session_handoff.read_summary(self.owner, state_dir=self.summaries)

    def test_reconnect_distinguishes_exact_pending_from_lost_or_changed_approvals(self):
        descriptor = {"id": "frm_fixture", "question": "APPROVAL_SECRET_QUESTION"}
        replacement = {"id": "frm_replacement", "question": "APPROVAL_SECRET_QUESTION"}
        digest = session_handoff.approval_digest(descriptor, owner=self.owner)
        replacement_digest = session_handoff.approval_digest(
            replacement, owner=self.owner)
        self.assertNotEqual(digest, replacement_digest)
        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            approvals=[descriptor],
        )
        path = session_handoff.summary_path(self.owner, self.summaries)
        stored = path.read_text()

        exact_native = {"open_approvals": {
            "pending": True,
            "question_listed": True,
            "pending_digests": [digest],
        }}
        exact = session_handoff.reconnect_brief(
            self.owner, exact_native, summary=summary)
        exact_recovery = exact["approval_recovery"]
        self.assertEqual(exact_recovery["status"], "exact_pending")
        self.assertTrue(exact_recovery["exact_pending_actionable"])
        self.assertFalse(exact_recovery["manual_fresh_approval_required"])
        self.assertFalse(exact_recovery["automatic_retry_allowed"])
        self.assertFalse(exact_recovery["automatic_grant_performed"])
        self.assertTrue(exact_recovery["native_observed"])
        self.assertEqual(exact_recovery["matched_digest_count"], 1)
        self.assertEqual(
            exact["before_retry"]["open_approvals"], exact_native["open_approvals"])
        self.assertFalse(any(
            entry.get("kind") == "pending_approval"
            for entry in exact["recovery_paths"]))

        lost_native = {"open_approvals": {
            "pending": False,
            "question_listed": False,
            "pending_digests": [],
        }}
        lost = session_handoff.reconnect_brief(
            self.owner, lost_native, summary=summary)
        lost_recovery = lost["approval_recovery"]
        self.assertEqual(lost_recovery["status"], "lost")
        self.assertFalse(lost_recovery["exact_pending_actionable"])
        self.assertTrue(lost_recovery["manual_fresh_approval_required"])
        self.assertFalse(lost_recovery["automatic_retry_allowed"])
        self.assertFalse(lost_recovery["automatic_grant_performed"])
        self.assertTrue(lost_recovery["native_observed"])
        self.assertEqual(
            lost_recovery["native_observation"], lost_native["open_approvals"])
        self.assertEqual(
            lost["before_retry"]["open_approvals"], lost_native["open_approvals"])
        self.assertIn("fresh manual approval", lost_recovery["instruction"])
        self.assertIn("Do not retry", lost_recovery["instruction"])
        lost_path = next(
            entry for entry in lost["recovery_paths"]
            if entry.get("kind") == "pending_approval")
        self.assertEqual(lost_path["state"], "lost")
        self.assertEqual(lost_path["instruction"], lost_recovery["instruction"])
        self.assertIn(lost_recovery["instruction"], lost["recovery_instructions"])
        self.assertIn("Do not retry the gated action", lost["retry_guidance"])
        self.assertEqual(path.read_text(), stored)

        false_native = {"open_approvals": False}
        false_brief = session_handoff.reconnect_brief(
            self.owner, false_native, summary=summary)
        self.assertEqual(false_brief["approval_recovery"]["status"], "lost")
        self.assertTrue(false_brief["approval_recovery"]["native_observed"])
        self.assertIs(false_brief["approval_recovery"]["native_observation"], False)
        self.assertIs(false_brief["before_retry"]["open_approvals"], False)
        self.assertNotIn("open_approvals", false_brief["missing_native"])
        self.assertTrue(false_brief["approval_recovery"]["manual_fresh_approval_required"])

        changed_native = {"open_approvals": {
            "pending": False,
            "question_listed": False,
            "pending_digests": [replacement_digest],
        }}
        changed = session_handoff.reconnect_brief(
            self.owner, changed_native, summary=summary)
        self.assertEqual(changed["approval_recovery"]["status"], "changed")
        self.assertFalse(changed["approval_recovery"]["exact_pending_actionable"])
        self.assertTrue(changed["approval_recovery"]["manual_fresh_approval_required"])
        self.assertIn("fresh manual approval", changed["approval_recovery"]["instruction"])
        self.assertTrue(any(
            entry.get("kind") == "pending_approval"
            and entry.get("state") == "changed"
            for entry in changed["recovery_paths"]))

        unverified = session_handoff.reconnect_brief(
            self.owner,
            {"open_approvals": {"pending": True, "question_listed": True}},
            summary=summary,
        )
        self.assertEqual(unverified["approval_recovery"]["status"], "unverified")
        self.assertFalse(unverified["approval_recovery"]["exact_pending_actionable"])
        self.assertTrue(unverified["approval_recovery"]["manual_fresh_approval_required"])
        self.assertTrue(unverified["approval_recovery"]["fresh_review_required"])

    def test_exact_surviving_approval_requires_matching_set_and_positive_pending(self):
        descriptor = {"id": "frm_fixture", "question": "APPROVAL_SECRET_QUESTION"}
        extra = {"id": "frm_extra", "question": "Extra approval"}
        digest = session_handoff.approval_digest(descriptor, owner=self.owner)
        extra_digest = session_handoff.approval_digest(extra, owner=self.owner)
        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            approvals=[descriptor],
        )
        exact = session_handoff.reconnect_brief(
            self.owner,
            {"open_approvals": {"pending": True, "pending_digests": [digest]}},
            summary=summary,
        )
        recovery = exact["approval_recovery"]
        self.assertEqual(recovery["status"], "exact_pending")
        self.assertTrue(recovery["exact_pending_actionable"])
        self.assertFalse(recovery["manual_fresh_approval_required"])
        self.assertFalse(recovery["automatic_retry_allowed"])
        self.assertFalse(recovery["automatic_grant_performed"])
        self.assertTrue(exact["lost_approval_recovery"]["visible"])
        self.assertFalse(exact["lost_approval_recovery"]["requires_fresh_approval"])
        self.assertFalse(exact["lost_approval_recovery"]["replay_allowed"])
        self.assertFalse(exact["lost_approval_recovery"]["resubmit_allowed"])
        for native in (
            {"pending": False, "pending_digests": [digest]},
            {"pending": None, "pending_digests": [digest]},
            {"pending_digests": [digest]},
            {"pending": True, "pending_digests": [digest, extra_digest]},
        ):
            with self.subTest(native=native):
                brief = session_handoff.reconnect_brief(
                    self.owner, {"open_approvals": native}, summary=summary)
                failed = brief["approval_recovery"]
                self.assertNotEqual(failed["status"], "exact_pending")
                self.assertFalse(failed["exact_pending_actionable"])
                self.assertTrue(failed["manual_fresh_approval_required"])
                self.assertTrue(failed["fresh_review_required"])
                self.assertFalse(failed["automatic_retry_allowed"])
                self.assertFalse(failed["automatic_grant_performed"])
                self.assertTrue(brief["lost_approval_recovery"]["visible"])
                self.assertTrue(
                    brief["lost_approval_recovery"]["requires_fresh_approval"])
                self.assertFalse(brief["lost_approval_recovery"]["replay_allowed"])
                self.assertTrue(any(
                    entry.get("kind") == "pending_approval"
                    for entry in brief["recovery_paths"]))

        fork_native = {
            "forked_from": self.owner,
            "open_approvals": {"pending": True, "pending_digests": [digest]},
        }
        fork = session_handoff.reconnect_brief(
            "ses_fixture_fork", fork_native, summary=summary)
        self.assertEqual(fork["approval_recovery"]["status"], "changed")
        self.assertTrue(fork["approval_recovery"]["fork_stale_approval"])
        self.assertTrue(fork["approval_recovery"]["manual_fresh_approval_required"])
        self.assertFalse(fork["approval_recovery"]["exact_pending_actionable"])

    def test_unavailable_job_state_is_visible_and_fails_closed(self):
        job_dir = self.jobs / "jobs" / "job_0123456789abcdef"
        job_dir.mkdir(parents=True)
        (job_dir / "meta.json").write_text("{not valid json")
        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs)
        jobs = summary["lost_state"]["background_jobs"]
        self.assertFalse(jobs["available"])
        self.assertTrue(jobs["error"])
        self.assertEqual(jobs["jobs"], [])
        self.assertTrue(any(
            entry.get("kind") == "unavailable_job"
            and entry.get("state") == "unavailable"
            and entry.get("instruction")
            for entry in summary["recovery_paths"]))
        brief = session_handoff.reconnect_brief(self.owner, {}, summary=summary)
        self.assertIn(
            "Local job state is unavailable",
            json.dumps(brief["recovery_paths"]))

    def test_missing_pending_authorization_requires_fresh_review_after_restart(self):
        descriptor = {"id": "frm_fixture", "question": "APPROVAL_SECRET_QUESTION"}
        digest = session_handoff.approval_digest(descriptor, owner=self.owner)
        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            approvals=[descriptor],
        )
        # A summary loaded again after a process restart keeps the pending
        # authorization requirement: the missing native form must not look
        # already reviewed or permit an automatic retry/grant.
        restarted = session_handoff.read_summary(
            self.owner, state_dir=self.summaries)
        self.assertEqual(
            restarted["lost_state"]["pending_approvals"]["digests"], [digest])
        for native in (
            {},
            {"open_approvals": None},
            {"open_approvals": {"pending": False, "question_listed": False}},
            {"open_approvals": {"pending": True, "question_listed": True}},
        ):
            with self.subTest(native=native):
                brief = session_handoff.reconnect_brief(
                    self.owner, native, summary=restarted)
                recovery = brief["approval_recovery"]
                self.assertNotEqual(recovery["status"], "exact_pending")
                self.assertFalse(recovery["exact_pending_actionable"])
                self.assertTrue(recovery["manual_fresh_approval_required"])
                self.assertTrue(recovery["fresh_review_required"])
                self.assertFalse(recovery["automatic_retry_allowed"])
                self.assertFalse(recovery["automatic_grant_performed"])
                self.assertIn("fresh review", recovery["instruction"])
                self.assertIn("Do not retry", recovery["instruction"])
                self.assertIn("fresh manual approval", recovery["instruction"])
                self.assertTrue(any(
                    entry.get("kind") == "pending_approval"
                    for entry in brief["recovery_paths"]))
                self.assertIn("Do not retry the gated action", brief["retry_guidance"])

    def test_unrecorded_missing_authorization_requires_fresh_review(self):
        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs)
        self.assertNotIn("pending_approvals", summary["lost_state"])
        empty = session_handoff.reconnect_brief(
            self.owner, {"open_approvals": []}, summary=summary)
        self.assertFalse(empty["approval_recovery"]["manual_fresh_approval_required"])
        brief = session_handoff.reconnect_brief(
            self.owner, {}, summary=summary)
        recovery = brief["approval_recovery"]
        self.assertEqual(recovery["status"], "not_recorded")
        self.assertFalse(recovery["exact_pending_actionable"])
        self.assertTrue(recovery["manual_fresh_approval_required"])
        self.assertTrue(recovery["fresh_review_required"])
        self.assertFalse(recovery["automatic_retry_allowed"])
        self.assertFalse(recovery["automatic_grant_performed"])
        self.assertIn("fresh review", recovery["instruction"])
        path = next(
            entry for entry in brief["recovery_paths"]
            if entry.get("kind") == "pending_approval")
        self.assertEqual(path["state"], "not_recorded")
        self.assertEqual(path["instruction"], recovery["instruction"])
        self.assertIn("Do not retry the gated action", brief["retry_guidance"])

    def test_cli_reconnect_renders_manual_fresh_approval_recovery_when_lost(self):
        descriptor = {"id": "frm_fixture", "question": "APPROVAL_SECRET_QUESTION"}
        digest = session_handoff.approval_digest(descriptor, owner=self.owner)
        written = self.cli(
            "write", "--session", self.owner, "--approval-digest", digest)
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertEqual(
            json.loads(written.stdout)["summary"]["lost_state"][
                "pending_approvals"]["digests"],
            [digest],
        )

        lost_file = self.root / "native-lost.json"
        lost_file.write_text(json.dumps({"open_approvals": {
            "pending": False,
            "question_listed": False,
            "pending_digests": [],
        }}))
        lost = self.cli(
            "reconnect", "--session", self.owner, "--native", lost_file)
        self.assertEqual(lost.returncode, 0, lost.stderr)
        lost_brief = json.loads(lost.stdout)["brief"]
        self.assertEqual(lost_brief["approval_recovery"]["status"], "lost")
        self.assertTrue(lost_brief["approval_recovery"]["manual_fresh_approval_required"])
        self.assertFalse(lost_brief["approval_recovery"]["exact_pending_actionable"])
        self.assertFalse(lost_brief["approval_recovery"]["automatic_retry_allowed"])
        self.assertFalse(lost_brief["approval_recovery"]["automatic_grant_performed"])
        self.assertIn(
            "fresh manual approval", lost_brief["approval_recovery"]["instruction"])
        self.assertIn(lost_brief["approval_recovery"]["instruction"], lost.stdout)
        self.assertTrue(any(
            entry.get("kind") == "pending_approval"
            and entry.get("state") == "lost"
            for entry in lost_brief["recovery_paths"]))
        self.assertIs(lost_brief["before_retry"]["open_approvals"]["pending"], False)

        exact_file = self.root / "native-exact.json"
        exact_file.write_text(json.dumps({"open_approvals": {
            "pending": True,
            "question_listed": True,
            "pending_digests": [digest],
        }}))
        exact = self.cli(
            "reconnect", "--session", self.owner, "--native", exact_file)
        self.assertEqual(exact.returncode, 0, exact.stderr)
        exact_brief = json.loads(exact.stdout)["brief"]
        self.assertEqual(exact_brief["approval_recovery"]["status"], "exact_pending")
        self.assertTrue(exact_brief["approval_recovery"]["exact_pending_actionable"])
        self.assertFalse(exact_brief["approval_recovery"]["manual_fresh_approval_required"])
        self.assertFalse(any(
            entry.get("kind") == "pending_approval"
            for entry in exact_brief["recovery_paths"]))

        invalid = self.cli(
            "write", "--session", self.owner, "--approval-digest", "plaintext")
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("invalid", invalid.stderr)

    def test_cli_reconnect_after_restart_blocks_missing_native_approval_for_fresh_review(self):
        descriptor = {"id": "frm_fixture", "question": "APPROVAL_SECRET_QUESTION"}
        digest = session_handoff.approval_digest(descriptor, owner=self.owner)
        written = self.cli(
            "write", "--session", self.owner, "--approval-digest", digest)
        self.assertEqual(written.returncode, 0, written.stderr)
        path = session_handoff.summary_path(self.owner, self.summaries)
        stored = path.read_text()

        observations = (
            ({}, "unverified"),
            ({"open_approvals": None}, "unverified"),
            ({"open_approvals": {
                "pending": False,
                "question_listed": False,
                "pending_digests": [],
            }}, "lost"),
        )
        for index, (native, status) in enumerate(observations):
            native_file = self.root / f"native-missing-approval-{index}.json"
            native_file.write_text(json.dumps(native))
            done = self.cli(
                "reconnect", "--session", self.owner, "--native", native_file)
            self.assertEqual(done.returncode, 0, done.stderr)
            brief = json.loads(done.stdout)["brief"]
            recovery = brief["approval_recovery"]
            with self.subTest(native=native):
                self.assertEqual(recovery["status"], status)
                self.assertFalse(recovery["exact_pending_actionable"])
                self.assertTrue(recovery["blocked"])
                self.assertTrue(recovery["retry_blocked"])
                self.assertTrue(brief["retry_blocked"])
                self.assertTrue(recovery["manual_fresh_approval_required"])
                self.assertTrue(recovery["fresh_review_required"])
                self.assertFalse(recovery["automatic_retry_allowed"])
                self.assertFalse(recovery["automatic_grant_performed"])
                self.assertIn("blocked", recovery["instruction"])
                self.assertIn("fresh review", recovery["instruction"])
                self.assertIn("fresh manual approval", recovery["instruction"])
                self.assertIn(recovery["instruction"], done.stdout)
                self.assertTrue(any(
                    entry.get("kind") == "pending_approval"
                    and entry.get("state") == status
                    and entry.get("instruction") == recovery["instruction"]
                    for entry in brief["recovery_paths"]))
                lost = brief["lost_approval_recovery"]
                self.assertTrue(lost["blocked"])
                self.assertTrue(lost["retry_blocked"])
                self.assertTrue(lost["requires_fresh_approval"])
                self.assertTrue(lost["requires_fresh_review"])
                self.assertFalse(lost["replay_allowed"])
                self.assertFalse(lost["resubmit_allowed"])
                self.assertFalse(lost["automatic_retry_allowed"])
                self.assertFalse(lost["automatic_grant_performed"])
                self.assertEqual(path.read_text(), stored)

    def test_lost_approval_recovery_is_visible_and_never_replays(self):
        descriptor = {"id": "frm_fixture", "question": "APPROVAL_SECRET_QUESTION"}
        digest = session_handoff.approval_digest(descriptor, owner=self.owner)
        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            expected_jobs=[MISSING_JOB], approvals=[descriptor],
        )
        path = session_handoff.summary_path(self.owner, self.summaries)
        before = path.read_text()
        lost_native = {"open_approvals": {
            "pending": False,
            "question_listed": False,
            "pending_digests": [],
        }}
        brief = session_handoff.reconnect_brief(
            self.owner, lost_native, summary=summary)
        losing = brief["lost_approval_recovery"]
        self.assertEqual(losing["status"], "lost")
        self.assertTrue(losing["visible"])
        self.assertTrue(losing["recovered"])
        self.assertTrue(losing["requires_fresh_approval"])
        self.assertTrue(losing["requires_fresh_review"])
        self.assertFalse(losing["replay_allowed"])
        self.assertFalse(losing["resubmit_allowed"])
        self.assertFalse(losing["automatic_retry_allowed"])
        self.assertFalse(losing["automatic_grant_performed"])
        self.assertTrue(losing["lost_job_visible"])
        self.assertEqual(losing["lost_job_count"], 1)
        self.assertTrue(losing["next_steps"])
        self.assertIn("do not replay", losing["instruction"])
        self.assertEqual(
            session_handoff.reconcile_lost_approval(
                self.owner, lost_native, summary=summary),
            losing,
        )
        # The focused view must not persist or grant anything.
        self.assertEqual(path.read_text(), before)
        self.assertNotIn(digest, json.dumps(losing))

        exact_native = {"open_approvals": {
            "pending": True,
            "question_listed": True,
            "pending_digests": [digest],
        }}
        exact = session_handoff.reconnect_brief(
            self.owner, exact_native, summary=summary)
        exact_recovery = exact["lost_approval_recovery"]
        self.assertEqual(exact_recovery["status"], "exact_pending")
        self.assertFalse(exact_recovery["requires_fresh_approval"])
        self.assertFalse(exact_recovery["recovered"])
        self.assertFalse(exact_recovery["replay_allowed"])
        self.assertTrue(exact_recovery["visible"])
        self.assertTrue(exact_recovery["lost_job_visible"])

        lost_file = self.root / "native-lost-recovery.json"
        lost_file.write_text(json.dumps(lost_native))
        done = self.cli(
            "reconnect", "--session", self.owner, "--native", lost_file)
        self.assertEqual(done.returncode, 0, done.stderr)
        reported = json.loads(done.stdout)["brief"]["lost_approval_recovery"]
        self.assertTrue(reported["visible"])
        self.assertTrue(reported["requires_fresh_approval"])
        self.assertFalse(reported["replay_allowed"])
        self.assertEqual(path.read_text(), before)

    def test_native_fork_evidence_rejects_existing_sessions_and_unreadable_source(self):
        integration = load_handoff_integration()
        result = {
            "exit": 0, "timeout": False, "error_events": 0,
            "event_sessions": ["ses_fork"], "reply_sessions": ["ses_fork"],
        }
        known = {"ses_source", "ses_other"}
        self.assertEqual(integration.opened_cli_fork(result, known), "ses_fork")
        for overrides in (
            {"event_sessions": [], "sessions": ["ses_fork"]},
            {"event_sessions": ["ses_source", "ses_fork"]},
            {"event_sessions": ["ses_other"], "reply_sessions": ["ses_other"]},
            {"reply_sessions": []}, {"exit": 1}, {"error_events": 1}, {"timeout": True},
        ):
            with self.subTest(overrides=overrides):
                self.assertIsNone(integration.opened_cli_fork({**result, **overrides}, known))
        self.assertFalse(integration.fork_source_preserved(None, None))
        self.assertFalse(integration.fork_source_preserved("before", "after"))
        self.assertTrue(integration.fork_source_preserved("same", "same"))

    def test_recovery_visibility_requires_visible_lost_approval_and_live_job_without_replay(self):
        integration = load_handoff_integration()
        observed = {
            "approval_observed": True,
            "approval_status": "lost",
            "approval_native_observed": True,
            "approval_native_pending": False,
            "approval_native_preserved": False,
            "approval_native_lost": True,
            "approval_blocked": True,
            "approval_visible": True,
            "approval_requires_fresh": True,
            "approval_automatic_retry": False,
            "approval_automatic_grant": False,
            "approval_replay_allowed": False,
            "approval_resubmit_allowed": False,
            "job_visible": True,
            "job_active": True,
            "job_recovery_command": True,
            "job_retry_guidance": True,
            "provider_requests_before_reconnect": 4,
            "provider_requests_after_reconnect": 4,
        }
        lost_state = integration.approval_state_checks(observed)
        self.assertTrue(lost_state["lost approval surfaced as blocked"])
        self.assertTrue(lost_state["approval never auto grants or replays"])
        self.assertFalse(
            lost_state["preserved approval verified without fresh review"])
        self.assertFalse(
            lost_state["changed or unverified approval surfaced as blocked"])
        checks = integration.recovery_visibility_checks(observed)
        self.assertTrue(all(checks.values()), checks)

        preserved = {**observed, "approval_status": "exact_pending",
                     "approval_native_pending": True,
                     "approval_native_preserved": True,
                     "approval_native_lost": False,
                     "approval_blocked": False,
                     "approval_requires_fresh": False}
        preserved_state = integration.approval_state_checks(preserved)
        self.assertTrue(
            preserved_state["preserved approval verified without fresh review"])
        self.assertTrue(preserved_state["approval never auto grants or replays"])
        self.assertFalse(preserved_state["lost approval surfaced as blocked"])
        preserved_checks = integration.recovery_visibility_checks(preserved)
        self.assertTrue(all(preserved_checks.values()), preserved_checks)

        changed = {**observed, "approval_status": "changed",
                   "approval_native_pending": True,
                   "approval_native_preserved": False,
                   "approval_native_lost": False}
        changed_state = integration.approval_state_checks(changed)
        self.assertTrue(
            changed_state["changed or unverified approval surfaced as blocked"])
        self.assertTrue(changed_state["approval never auto grants or replays"])
        self.assertFalse(changed_state["lost approval surfaced as blocked"])

        for overrides in (
            {"approval_observed": False},
            {"approval_native_observed": False},
            {"approval_native_observed": None},
            {"approval_native_pending": True},
            {"approval_native_pending": None},
            {"approval_native_preserved": True},
            {"approval_native_preserved": None},
            {"approval_native_lost": False},
            {"approval_blocked": False},
            {"approval_visible": False},
            {"approval_requires_fresh": False},
            {"approval_replay_allowed": True},
            {"approval_resubmit_allowed": True},
            {"approval_automatic_retry": True},
            {"approval_automatic_grant": True},
            {"approval_status": "unavailable", "approval_requires_fresh": True},
            {"approval_status": "changed", "approval_requires_fresh": True},
            {"approval_status": None, "approval_requires_fresh": True},
            {"job_visible": False},
            {"job_recovery_command": False},
            {"job_retry_guidance": False},
            {"provider_requests_after_reconnect": 5},
            {"provider_requests_before_reconnect": 0, "provider_requests_after_reconnect": 0},
        ):
            with self.subTest(overrides=overrides):
                failed = integration.recovery_visibility_checks({**observed, **overrides})
                self.assertFalse(all(failed.values()), failed)
        for overrides in (
            {"approval_observed": False},
            {"approval_native_observed": False},
            {"approval_native_pending": False},
            {"approval_native_pending": None},
            {"approval_native_preserved": False},
            {"approval_blocked": True},
            {"approval_requires_fresh": True},
            {"approval_replay_allowed": True},
            {"approval_automatic_grant": True},
            {"approval_status": "lost"},
            {"job_visible": False},
        ):
            with self.subTest(preserved_overrides=overrides):
                failed = integration.recovery_visibility_checks({**preserved, **overrides})
                self.assertFalse(all(failed.values()), failed)

    def test_preserved_and_lost_approvals_verify_separately_without_grant_or_replay(self):
        descriptor = {"id": "frm_fixture", "question": "APPROVAL_SECRET_QUESTION"}
        digest = session_handoff.approval_digest(descriptor, owner=self.owner)
        summary = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            approvals=[descriptor],
        )
        preserved_native = {"open_approvals": {
            "pending": True,
            "question_listed": True,
            "pending_digests": [digest],
        }}
        preserved = session_handoff.reconnect_brief(
            self.owner, preserved_native, summary=summary)
        preserved_recovery = preserved["approval_recovery"]
        self.assertEqual(preserved_recovery["status"], "exact_pending")
        self.assertTrue(preserved_recovery["native_approval_preserved"])
        self.assertFalse(preserved_recovery["native_approval_lost"])
        self.assertFalse(preserved_recovery["blocked"])
        self.assertFalse(preserved_recovery["retry_blocked"])
        self.assertFalse(preserved["retry_blocked"])
        self.assertTrue(preserved_recovery["exact_pending_actionable"])
        self.assertFalse(preserved_recovery["manual_fresh_approval_required"])
        self.assertFalse(preserved_recovery["automatic_retry_allowed"])
        self.assertFalse(preserved_recovery["automatic_grant_performed"])
        self.assertFalse(preserved["lost_approval_recovery"]["blocked"])
        self.assertTrue(
            preserved["lost_approval_recovery"]["native_approval_preserved"])
        self.assertFalse(preserved["lost_approval_recovery"]["native_approval_lost"])
        self.assertFalse(preserved["lost_approval_recovery"]["requires_fresh_approval"])
        self.assertFalse(preserved["lost_approval_recovery"]["replay_allowed"])
        self.assertFalse(any(entry.get("kind") == "pending_approval"
                             for entry in preserved["recovery_paths"]))

        lost_native = {"open_approvals": {
            "pending": False,
            "question_listed": False,
            "pending_digests": [],
        }}
        lost = session_handoff.reconnect_brief(
            self.owner, lost_native, summary=summary)
        lost_recovery = lost["approval_recovery"]
        self.assertEqual(lost_recovery["status"], "lost")
        self.assertFalse(lost_recovery["native_approval_preserved"])
        self.assertTrue(lost_recovery["native_approval_lost"])
        self.assertTrue(lost_recovery["blocked"])
        self.assertTrue(lost_recovery["retry_blocked"])
        self.assertTrue(lost["retry_blocked"])
        self.assertFalse(lost_recovery["exact_pending_actionable"])
        self.assertTrue(lost_recovery["manual_fresh_approval_required"])
        self.assertTrue(lost_recovery["fresh_review_required"])
        self.assertFalse(lost_recovery["automatic_retry_allowed"])
        self.assertFalse(lost_recovery["automatic_grant_performed"])
        self.assertIn("blocked", lost_recovery["instruction"])
        self.assertIn("fresh review", lost_recovery["instruction"])
        self.assertIn("fresh manual approval", lost_recovery["instruction"])
        lost_view = lost["lost_approval_recovery"]
        self.assertTrue(lost_view["blocked"])
        self.assertTrue(lost_view["retry_blocked"])
        self.assertTrue(lost_view["requires_fresh_approval"])
        self.assertTrue(lost_view["requires_fresh_review"])
        self.assertFalse(lost_view["native_approval_preserved"])
        self.assertTrue(lost_view["native_approval_lost"])
        self.assertFalse(lost_view["replay_allowed"])
        self.assertFalse(lost_view["resubmit_allowed"])
        self.assertFalse(lost_view["automatic_grant_performed"])
        self.assertEqual(
            session_handoff.reconcile_lost_approval(
                self.owner, lost_native, summary=summary),
            lost_view,
        )
        self.assertNotEqual(preserved_recovery["status"], lost_recovery["status"])
        self.assertTrue(any(
            entry.get("kind") == "pending_approval" and entry.get("state") == "lost"
            for entry in lost["recovery_paths"]))

    def test_tui_control_evidence_requires_distinct_history_and_actual_branch(self):
        integration = load_handoff_integration()
        expected = {"expected_history_displayed": True, "other_history_displayed": False}
        explicit = {**expected, "sessions_command_submitted": True,
                    "sessions_titles_seen": ["Handoff source", "Handoff selected"],
                    "sessions_new_titles": ["Handoff selected"], "sessions_picker_displayed": True}
        resume = {"continue": expected, "explicit_session": explicit}
        fork = {"branch_opened": True, "inherited_source_history": True,
                "source_payload_unchanged": True}
        self.assertTrue(all(integration.tui_control_checks(resume, fork).values()))
        gaps = integration.tui_control_checks({
            "continue": {**expected, "other_history_displayed": True},
            "explicit_session": {**explicit, "sessions_picker_displayed": False},
        }, {**fork, "branch_opened": False})
        self.assertFalse(gaps["--continue latest history"])
        self.assertTrue(gaps["--session older history"])
        self.assertFalse(gaps["/sessions fixture list"])
        self.assertFalse(gaps["--fork opens branch with source intact"])

    def test_interactive_fork_requires_selection_and_source_isolation(self):
        integration = load_handoff_integration()
        observed = {key: True for key in (
            "initial_history_displayed", "picker_displayed", "source_filter_displayed",
            "selected_source_history", "palette_displayed", "fork_action_displayed",
            "fork_selector_displayed", "branch_view_opened", "branch_opened",
            "inherited_source_history", "source_payload_unchanged")}
        observed["new_session_count"] = 1
        self.assertTrue(all(integration.interactive_fork_checks(observed).values()))
        for key in ("selected_source_history", "fork_selector_displayed", "branch_opened",
                    "source_payload_unchanged"):
            self.assertFalse(all(integration.interactive_fork_checks({**observed, key: False}).values()))
        self.assertFalse(integration.interactive_fork_checks(
            {**observed, "new_session_count": 2})["branch opened with source intact"])

        report = {
            "opencode_version": "opencode v2.7.0", "open_verification": [],
            "observations": {"interactive_fork_by_mode": {
                "standalone": observed, "shared_loopback": observed,
            }},
        }
        with patch.object(integration, "collect", return_value=report), patch("builtins.print"):
            self.assertEqual(integration.main(["--require-interactive-fork"]), 0)
            report["observations"]["interactive_fork_by_mode"]["shared_loopback"] = {
                **observed, "source_payload_unchanged": False,
            }
            self.assertEqual(integration.main(["--require-interactive-fork"]), 1)
            self.assertEqual(report["strict_failures"], ["shared_loopback: interactive branch opened with source intact"])
            del report["observations"]["interactive_fork_by_mode"]["shared_loopback"]
            self.assertEqual(integration.main(["--require-interactive-fork"]), 1)

    def test_shared_service_restart_recall_requires_same_session_and_no_repeated_side_effect(self):
        integration = load_handoff_integration()
        observed = {
            "api_restart_observed": True,
            "session_created": True,
            "session_listed": True,
            "history_preserved": True,
            "recall_reply_visible": True,
            "recall_session_matched": True,
            "standalone_created": True,
            "standalone_listed": True,
            "standalone_history_preserved": True,
            "standalone_recap_preserved": True,
            "review_preserved": True,
            "recap_preserved": True,
            "retained_markers_preserved": True,
            "live_job_visible": True,
            "live_job_state_dir_preserved": True,
            "live_job_recovery_command": True,
            "provider_requests_before": 2,
            "provider_requests_after": 2,
            "message_digest_before": "same",
            "message_digest_after": "same",
        }
        checks = integration.shared_restart_recall_checks(observed)
        self.assertTrue(all(checks.values()), checks)
        gaps = integration.shared_restart_recall_checks({
            **observed,
            "session_listed": False,
            "provider_requests_after": 3,
            "message_digest_after": "changed",
        })
        self.assertFalse(gaps["shared service session recalled"])
        self.assertFalse(gaps["no repeated provider side effect"])
        self.assertFalse(gaps["session payload unchanged"])
        for field, check in (
            ("standalone_created", "standalone restart recall preserved"),
            ("standalone_listed", "standalone restart recall preserved"),
            ("standalone_history_preserved", "standalone restart recall preserved"),
            ("standalone_recap_preserved", "standalone restart recall preserved"),
            ("review_preserved", "pending review and recap state preserved"),
            ("recap_preserved", "pending review and recap state preserved"),
            ("retained_markers_preserved", "pending review and recap state preserved"),
            ("live_job_visible", "live job state visible after restart"),
            ("live_job_state_dir_preserved", "live job state visible after restart"),
            ("live_job_recovery_command", "live job state visible after restart"),
        ):
            with self.subTest(field=field):
                failed = integration.shared_restart_recall_checks({
                    **observed, field: False})
                self.assertFalse(failed[check], failed)
        failed_zero = integration.shared_restart_recall_checks({
            **observed, "provider_requests_before": 0, "provider_requests_after": 0})
        self.assertFalse(failed_zero["no repeated provider side effect"])

    def test_shared_recall_uses_distinct_alternate_marker_not_same_session_recap(self):
        integration = load_handoff_integration()
        scenario = integration.Scenario("fixture")
        self.assertNotEqual(scenario.alternate_reply, scenario.source_reply)
        self.assertNotEqual(scenario.alternate_reply, scenario.recap_reply)
        passed = {"expected_history_displayed": True, "other_history_displayed": False}
        self.assertTrue(integration.shared_recall_observed(scenario, passed))
        self.assertFalse(integration.shared_recall_observed(
            scenario, {**passed, "other_history_displayed": True}))
        self.assertFalse(integration.shared_recall_observed(
            scenario, {**passed, "expected_history_displayed": False}))
        recap_as_other = integration.Scenario("fixture")
        recap_as_other.alternate_reply = recap_as_other.recap_reply
        self.assertFalse(integration.shared_recall_observed(recap_as_other, passed))
        source_as_other = integration.Scenario("fixture")
        source_as_other.alternate_reply = source_as_other.source_reply
        self.assertFalse(integration.shared_recall_observed(source_as_other, passed))

    def test_reconnect_brief_accepts_only_declared_fork_source_summary(self):
        source = session_handoff.write_summary(
            self.owner, state_dir=self.summaries, job_state_dir=self.jobs,
            expected_jobs=[MISSING_JOB],
        )
        fork = "ses_fixture_fork"
        native = {
            "open_approvals": {"pending": False, "pending_digests": []},
            "forked_from": self.owner,
        }
        brief = session_handoff.reconnect_brief(fork, native, summary=source)
        self.assertEqual(brief["session_id"], fork)
        self.assertEqual(brief["approval_recovery"]["fork_source"], self.owner)
        self.assertEqual(
            session_handoff.read_summary(self.owner, state_dir=self.summaries), source)
        with self.assertRaises(ValueError):
            session_handoff.reconnect_brief(
                fork, native, summary={**source, "session_id": self.other})
        with self.assertRaises(ValueError):
            session_handoff.reconnect_brief(
                fork, {**native, "forked_from": fork}, summary=source)

    def test_fork_isolation_requires_distinct_source_unchanged_and_fresh_approval_review(self):
        integration = load_handoff_integration()
        recovery = {
            "fork_source": "session-original",
            "fork_stale_approval": True,
            "status": "changed",
            "exact_pending_actionable": False,
            "manual_fresh_approval_required": True,
            "fresh_review_required": True,
            "automatic_retry_allowed": False,
            "automatic_grant_performed": False,
        }
        observed = {
            "source_session": "session-original",
            "api_restart_observed": True,
            "source_session_listed": True,
            "fork_created": True,
            "fork_distinct": True,
            "fork_source_history_present": True,
            "source_payload_unchanged": True,
            "source_approval_unchanged": True,
            "fork_pending_approval_observed": True,
            "fork_approval_recovery": recovery,
        }
        # A pending approval copied into the fork must fail, even though the
        # stale status still tells the user to obtain fresh review.
        copied_approval = integration.fork_isolation_checks(observed)
        self.assertFalse(
            copied_approval["fork approval requires fresh review"], copied_approval)
        outcomes = integration.fork_isolation_outcomes(observed, copied_approval)
        self.assertEqual(outcomes["status"], "failed")
        self.assertEqual(outcomes["failed"], ["fork approval requires fresh review"])
        self.assertEqual(outcomes["missing"], [])

        no_observed_pending = integration.fork_isolation_outcomes({
            **observed, "fork_pending_approval_observed": None})
        self.assertEqual(no_observed_pending["status"], "missing")
        self.assertEqual(
            no_observed_pending["missing"], ["fork approval requires fresh review"])

        # The original had a pending request. Its absence on a new fork must
        # leave no grant and must still require a new review before retry.
        lost = {**observed, "fork_pending_approval_observed": False,
                "fork_approval_recovery": {**recovery, "status": "lost",
                    "native_pending": False, "recorded_present": True,
                    "fork_stale_approval": False}}
        self.assertEqual(integration.fork_isolation_outcomes(lost)["status"], "passed")
        lost["fork_approval_recovery"]["fresh_review_required"] = False
        self.assertEqual(integration.fork_isolation_outcomes(lost)["status"], "failed")

        no_pending = integration.fork_isolation_checks({
            **observed,
            "fork_pending_approval_observed": False,
            "fork_approval_recovery": {
                **recovery,
                "fork_stale_approval": False,
                "status": "not_recorded",
                "manual_fresh_approval_required": False,
                "fresh_review_required": False,
            },
        })
        self.assertTrue(all(no_pending.values()), no_pending)
        no_pending_outcomes = integration.fork_isolation_outcomes(observed, no_pending)
        self.assertEqual(no_pending_outcomes["status"], "failed")
        self.assertEqual(
            no_pending_outcomes["failed"], ["fork approval requires fresh review"])
        for overrides in (
            {"source_session": "different-session"},
            {"fork_pending_approval_observed": None},
            {"fork_pending_approval_observed": False},
            {"fork_distinct": False},
            {"fork_created": False},
            {"fork_source_history_present": False},
            {"source_payload_unchanged": False},
            {"source_approval_unchanged": False},
            {"fork_approval_recovery": {**recovery, "status": "exact_pending",
                                        "exact_pending_actionable": True,
                                        "manual_fresh_approval_required": False,
                                        "fresh_review_required": False}},
            {"fork_approval_recovery": {**recovery, "fork_stale_approval": False,
                                        "status": "not_recorded",
                                        "manual_fresh_approval_required": False,
                                        "fresh_review_required": False}},
            {"fork_approval_recovery": {**recovery, "automatic_retry_allowed": True}},
            {"fork_approval_recovery": {**recovery, "automatic_grant_performed": True}},
            {"fork_approval_recovery": None},
        ):
            with self.subTest(overrides=overrides):
                failed = integration.fork_isolation_checks({**observed, **overrides})
                self.assertFalse(all(failed.values()), failed)
                self.assertFalse(failed["fork approval requires fresh review"], failed)

    def test_changed_paths_select_cli_regressions(self):
        for path in (
            "gateway/session_handoff.py",
            "gateway/test_session_handoff.py",
            "gateway/opencode/test_session_handoff_integration.py",
            "gateway/opencode/cli_regressions.py",
            "docs/session_handoff.md",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))


if __name__ == "__main__":
    unittest.main()
