import hashlib
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import stat
import tempfile
import unittest

try:
    import remote_tasks
    from tooling_changes import affects_cli
except ModuleNotFoundError:
    from gateway import remote_tasks
    from gateway.tooling_changes import affects_cli


class RemoteTasksSimulatedPilotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.projects = self.base / "projects"
        self.projects.mkdir()
        self.source = self.projects / "source-repo"
        self.source.mkdir()
        (self.source / "app.py").write_text("value = 1\n")
        (self.source / "notes.txt").write_text("untouched\n")
        self.outside = self.base / "outside-repo"
        self.outside.mkdir()
        (self.outside / "app.py").write_text("outside\n")
        self.worker_root = self.base / "worker"
        self.worker_root.mkdir()
        self.store = remote_tasks.SimulatedWorkerStore(self.worker_root, self.projects)
        self.server = None
        self.thread = None
        self.addCleanup(self.stop_current)
        self.start_current()
        self.port = self.server.server_port
        self.client = remote_tasks.SimulatedWorkerClient(self.port, timeout=3)

    def start_current(self, port=0):
        self.server, self.thread = remote_tasks.start_worker(self.store, port=port)

    def stop_current(self):
        if self.server is not None:
            remote_tasks.stop_worker(self.server, self.thread)
            self.server = None
            self.thread = None

    def restart(self):
        port = self.port
        self.stop_current()
        self.store = remote_tasks.SimulatedWorkerStore(self.worker_root, self.projects)
        self.start_current(port=port)

    def checkout(self, task_id):
        return self.worker_root / "checkouts" / task_id

    def test_opt_in_client_is_loopback_only_and_paths_are_confined(self):
        self.assertEqual(self.client.base_url, f"http://127.0.0.1:{self.port}")
        for bad_port in (0, -1, 65536, True, "80"):
            with self.subTest(port=bad_port), self.assertRaises(ValueError):
                remote_tasks.SimulatedWorkerClient(bad_port)
        for bad_timeout in (0, -1, True, "5"):
            with self.subTest(timeout=bad_timeout), self.assertRaises(ValueError):
                remote_tasks.SimulatedWorkerClient(self.port, timeout=bad_timeout)

        base = self.base / "path-root"
        base.mkdir()
        self.assertEqual(remote_tasks.safe_child(base, "dir/file.txt"),
                         (base / "dir/file.txt").resolve())
        for bad_path in ("", ".", "../escape", "/etc/hosts", "a\x00b"):
            with self.subTest(path=bad_path), self.assertRaises(ValueError):
                remote_tasks.safe_child(base, bad_path)

        # Invalid task ids and idempotency keys fail before any request.
        with self.assertRaises(ValueError):
            self.client.status("../other", "token")
        with self.assertRaises(ValueError):
            self.client.start("task_000000000000", "token", "bad\nkey")

        for source, edit_path, content in (
            (str(self.outside), "app.py", "x\n"),
            (str(self.source), "../escape.txt", "x\n"),
            (str(self.source), "/etc/hosts", "x\n"),
            (str(self.source), "app.py", 42),
            (str(self.projects), "app.py", "x\n"),
            (str(self.projects / "missing"), "app.py", "x\n"),
        ):
            with self.subTest(source=source, edit_path=edit_path):
                error = self.assertRequestError(
                    lambda s=source, p=edit_path, c=content:
                        self.client.create_task(s, p, c)
                )
                self.assertEqual(error.status, 400)
        self.assertFalse((self.base / "escape.txt").exists())

        # A symlinked source or edit path that resolves outside its root is refused.
        escape_source = self.projects / "escape-source"
        try:
            escape_source.symlink_to(self.outside, target_is_directory=True)
        except OSError:
            escape_source = None
        if escape_source is not None:
            error = self.assertRequestError(
                lambda: self.client.create_task(str(escape_source), "app.py", "x\n")
            )
            self.assertEqual(error.status, 400)
            escape_source.unlink()
        link = self.source / "link.py"
        try:
            link.symlink_to(self.outside / "app.py")
        except OSError:
            link = None
        if link is not None:
            error = self.assertRequestError(
                lambda: self.client.create_task(str(self.source), "link.py", "x\n")
            )
            self.assertEqual(error.status, 400)
            link.unlink()
        self.assertEqual((self.source / "app.py").read_text(), "value = 1\n")

    def test_scoped_credentials_cancellation_and_repeated_teardown(self):
        created = self.client.create_task(str(self.source), "app.py", "value = 2\n")
        task_id, token = created["id"], created["token"]
        state_text = (self.worker_root / "state.json").read_text()
        self.assertNotIn(token, state_text)
        self.assertIn(hashlib.sha256(token.encode()).hexdigest(), state_text)
        self.assertEqual(stat.S_IMODE((self.worker_root / "state.json").stat().st_mode), 0o600)

        error = self.assertRequestError(lambda: self.client.status(task_id, None))
        self.assertEqual(error.status, 401)
        error = self.assertRequestError(
            lambda: self.client.status(task_id, "wrong-" + token)
        )
        self.assertEqual(error.status, 403)
        error = self.assertRequestError(
            lambda: self.client.status("task_000000000000", token)
        )
        self.assertEqual(error.status, 404)
        summary = self.client.status(task_id, token)
        self.assertEqual((summary["status"], summary["attempts"]), ("queued", 0))

        created2 = self.client.create_task(str(self.source), "app.py", "value = 3\n")
        task2, token2 = created2["id"], created2["token"]
        error = self.assertRequestError(lambda: self.client.status(task_id, token2))
        self.assertEqual(error.status, 403)
        error = self.assertRequestError(lambda: self.client.status(task2, token))
        self.assertEqual(error.status, 403)
        for cross_task_call in (
            lambda: self.client.diff(task_id, token2),
            lambda: self.client.artifact(task_id, token2, "app.py"),
            lambda: self.client.cancel(task_id, token2),
            lambda: self.client.teardown(task_id, token2),
        ):
            error = self.assertRequestError(cross_task_call)
            self.assertEqual(error.status, 403)

        cancelled = self.client.cancel(task2, token2)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.client.cancel(task2, token2)["status"], "cancelled")
        error = self.assertRequestError(
            lambda: self.client.start(task2, token2, "cancelled-key")
        )
        self.assertIsInstance(error, remote_tasks.TaskConflict)
        self.assertEqual(error.status, 409)

        torn = self.client.teardown(task2, token2)
        self.assertEqual(torn["status"], "torn_down")
        self.assertFalse(torn["result_available"])
        self.assertFalse(self.checkout(task2).exists())
        self.assertEqual(self.client.teardown(task2, token2)["status"], "torn_down")
        self.assertEqual(
            self.assertRequestError(lambda: self.client.diff(task2, token2)).status, 404
        )
        self.assertEqual(
            self.assertRequestError(lambda: self.client.artifact(task2, token2, "app.py")).status,
            404,
        )
        self.assertEqual(self.client.teardown(task_id, token)["status"], "torn_down")
        self.assertFalse(self.checkout(task_id).exists())
        self.assertEqual((self.source / "app.py").read_text(), "value = 1\n")
        self.assertEqual((self.source / "notes.txt").read_text(), "untouched\n")

    def test_disconnect_recovery_idempotency_diff_and_artifacts(self):
        escape_link = self.source / "escape-link.txt"
        try:
            escape_link.symlink_to(self.outside / "app.py")
        except OSError:
            escape_link = None
        created = self.client.create_task(str(self.source), "app.py", "value = 2\n")
        task_id, token = created["id"], created["token"]
        checkout = self.checkout(task_id)
        self.assertEqual((checkout / "app.py").read_text(), "value = 1\n")

        self.server.control["drop_after_next_commit"] = True
        lost = self.assertOutcomeUnknown(
            lambda: self.client.start(task_id, token, "retry-key-1")
        )
        self.assertEqual(lost.outcome, "outcome-unknown")
        self.assertEqual((checkout / "app.py").read_text(), "value = 2\n")
        self.assertEqual((self.source / "app.py").read_text(), "value = 1\n")

        self.stop_current()
        error = self.assertUnreachable(lambda: self.client.status(task_id, token))
        self.assertIn("unreachable", str(error))
        unknown = self.client.observe_status(task_id, token)
        self.assertEqual(unknown["status"], "outcome-unknown")
        self.assertFalse(unknown["reachable"])
        self.assertFalse(unknown["retry_allowed"])
        self.assertOutcomeUnknown(lambda: self.client.start(task_id, token, "retry-key-1"))

        self.restart()
        recovered = self.client.status(task_id, token)
        self.assertEqual((recovered["status"], recovered["attempts"]), ("completed", 1))
        replay = self.client.start(task_id, token, "retry-key-1")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["attempts"], 1)
        self.assertEqual((checkout / "app.py").read_text(), "value = 2\n")
        error = self.assertRequestError(
            lambda: self.client.start(task_id, token, "retry-key-2")
        )
        self.assertIsInstance(error, remote_tasks.TaskConflict)
        self.assertEqual(error.status, 409)
        self.assertEqual(
            self.assertRequestError(lambda: self.client.cancel(task_id, token)).status, 409
        )

        diff = self.client.diff(task_id, token)
        self.assertIn("-value = 1", diff["diff"])
        self.assertIn("+value = 2", diff["diff"])
        self.assertEqual(diff["changed"], ["app.py"])
        artifact = self.client.artifact(task_id, token, "app.py")
        self.assertEqual(artifact, {"path": "app.py", "content": "value = 2\n"})
        for bad_path in (
            "../escape.txt",
            "/etc/hosts",
            "sub/../../escape.txt",
            str(checkout / "app.py"),
        ):
            with self.subTest(path=bad_path):
                error = self.assertRequestError(
                    lambda p=bad_path: self.client.artifact(task_id, token, p)
                )
                self.assertEqual(error.status, 400)
        if escape_link is not None:
            error = self.assertRequestError(
                lambda: self.client.artifact(task_id, token, "escape-link.txt")
            )
            self.assertEqual(error.status, 400)

        torn = self.client.teardown(task_id, token)
        self.assertEqual(torn["status"], "torn_down")
        self.assertFalse(torn["result_available"])
        self.assertFalse(checkout.exists())
        self.assertEqual(self.client.teardown(task_id, token)["status"], "torn_down")
        self.assertEqual(
            self.assertRequestError(lambda: self.client.diff(task_id, token)).status, 404
        )
        self.assertEqual(
            self.assertRequestError(
                lambda: self.client.artifact(task_id, token, "app.py")
            ).status,
            404,
        )
        self.assertEqual((self.source / "app.py").read_text(), "value = 1\n")
        self.assertEqual((self.source / "notes.txt").read_text(), "untouched\n")

    def test_failed_worker_status_retry_safety_and_missing_key(self):
        created = self.client.create_task(
            str(self.source), "app.py", "value = 9\n", fixture_failure=True
        )
        task_id, token = created["id"], created["token"]
        status, _ = remote_tasks.request_json(
            self.port, "POST", f"/tasks/{task_id}/start", {}, token=token
        )
        self.assertEqual(status, 400)

        failed = self.client.start(task_id, token, "failure-key")
        self.assertEqual((failed["status"], failed["attempts"]), ("failed", 1))
        self.assertIn("simulated worker failure", failed["error"])
        self.assertFalse(failed["result_available"])
        self.assertEqual(
            (self.checkout(task_id) / "app.py").read_text(), "value = 1\n"
        )
        observed = self.client.observe_status(task_id, token)
        self.assertEqual(observed["status"], "failed")
        self.assertTrue(observed["reachable"])
        self.assertTrue(observed["retry_allowed"])
        replay = self.client.start(task_id, token, "failure-key")
        self.assertEqual((replay["status"], replay["attempts"]), ("failed", 1))
        self.assertTrue(replay["replayed"])
        self.assertEqual(
            self.assertRequestError(
                lambda: self.client.start(task_id, token, "different-key")
            ).status,
            409,
        )
        self.assertEqual(
            self.assertRequestError(lambda: self.client.diff(task_id, token)).status, 404
        )
        self.assertEqual(self.client.teardown(task_id, token)["status"], "torn_down")

    def test_review_gate_stages_outside_source_and_updates_only_a_copy(self):
        created = self.client.create_task(str(self.source), "app.py", "value = 2\n")
        task_id, token = created["id"], created["token"]
        started = self.client.start(task_id, token, "review-key")
        self.assertEqual(started["status"], "completed")
        artifact = self.client.artifact(task_id, token, "app.py")

        review_root = self.base / "review"
        staged = remote_tasks.stage_reviewed_file(review_root, "app.py", artifact["content"])
        staged_unapproved = remote_tasks.stage_reviewed_file(
            review_root, "extra.txt", "not approved\n"
        )
        self.assertEqual(staged_unapproved.read_text(), "not approved\n")
        self.assertEqual(staged, (review_root / "app.py").resolve())
        self.assertEqual(staged.read_text(), "value = 2\n")
        self.assertEqual((self.source / "app.py").read_text(), "value = 1\n")
        self.assertEqual(stat.S_IMODE(review_root.stat().st_mode), 0o700)
        with self.assertRaises(ValueError):
            remote_tasks.stage_reviewed_file(review_root, "../escape.txt", "x\n")
        with self.assertRaises(ValueError):
            remote_tasks.stage_reviewed_file(review_root, "app.py", b"bytes")

        reviewed = remote_tasks.apply_reviewed_copy(
            self.source, self.base / "reviewed-repo", review_root, ["app.py"]
        )
        self.assertEqual((reviewed / "app.py").read_text(), "value = 2\n")
        self.assertEqual((reviewed / "notes.txt").read_text(), "untouched\n")
        self.assertFalse((reviewed / "extra.txt").exists())
        self.assertEqual((self.source / "app.py").read_text(), "value = 1\n")
        with self.assertRaises(ValueError):
            remote_tasks.apply_reviewed_copy(
                self.source, reviewed, review_root, ["app.py"]
            )
        with self.assertRaises(ValueError):
            remote_tasks.apply_reviewed_copy(
                self.source, self.source / "nested-copy", review_root, ["app.py"]
            )
        with self.assertRaises(ValueError):
            remote_tasks.apply_reviewed_copy(
                self.source, self.base / "other-copy", review_root, ["missing.py"]
            )
        with self.assertRaises(ValueError):
            remote_tasks.apply_reviewed_copy(
                self.source, self.base / "other-copy", review_root, ["../escape.txt"]
            )
        self.assertFalse((self.base / "other-copy").exists())

    def test_pilot_cli_runs_disposable_simulated_lifecycle(self):
        report = remote_tasks.run_simulated_pilot()
        self.assertEqual(report["mode"], "simulated-loopback-only")
        self.assertEqual(report["execution_owner"], "local-mac")
        self.assertFalse(report["remote_execution_enabled"])
        self.assertFalse(report["shell_used"])
        self.assertEqual(report["tasks"]["completed"]["status"], "completed")
        self.assertEqual(report["tasks"]["completed"]["attempts"], 1)
        self.assertEqual(report["tasks"]["completed"]["disconnect_outcome"], "outcome-unknown")
        self.assertTrue(report["tasks"]["completed"]["idempotent_replay"])
        self.assertEqual(report["tasks"]["completed"]["teardown"], "torn_down")
        self.assertEqual(
            report["tasks"]["cancelled"], {"status": "cancelled", "start_conflict": 409}
        )
        self.assertEqual(report["tasks"]["failed"]["status"], "failed")
        self.assertEqual(report["tasks"]["failed"]["attempts"], 1)
        self.assertTrue(report["tasks"]["failed"]["idempotent_replay"])
        self.assertEqual(
            report["unreachable_status"],
            {"status": "outcome-unknown", "reachable": False, "retry_allowed": False},
        )
        self.assertEqual(
            report["credentials"], {"task_scoped": True, "plaintext_persisted": False}
        )
        self.assertTrue(report["review"]["source_unchanged"])
        self.assertTrue(report["review"]["staged_outside_source"])
        self.assertTrue(report["teardown"]["repeated_safe"])
        self.assertTrue(report["teardown"]["checkout_removed"])
        self.assertTrue(report["teardown"]["source_notes_unchanged"])
        self.assertNotIn("worker-task-", json.dumps(report))

        explicit_root = self.base / "explicit-pilot"
        explicit_root.mkdir()
        explicit_report = remote_tasks.run_simulated_pilot(explicit_root)
        self.assertEqual(explicit_report["mode"], "simulated-loopback-only")
        self.assertTrue((explicit_root / "worker/state.json").is_file())
        source_app = explicit_root / "projects" / "source-repo" / "app.py"
        reviewed_app = explicit_root / "reviewed-repo" / "app.py"
        self.assertEqual(source_app.read_text(), "value = 1\n")
        self.assertEqual(reviewed_app.read_text(), "value = 2\n")
        with self.assertRaises(ValueError):
            remote_tasks.run_simulated_pilot(explicit_root)

        output = io.StringIO()
        with redirect_stdout(output):
            code = remote_tasks.main(["pilot"])
        self.assertEqual(code, 0)
        cli_report = json.loads(output.getvalue())
        self.assertEqual(cli_report["mode"], "simulated-loopback-only")
        self.assertNotIn("worker-task-", output.getvalue())

    def test_native_server_command_uses_server_flag_not_attach_subcommand(self):
        command = remote_tasks.native_server_command(
            "/fixture/opencode", "http://127.0.0.1:43210"
        )
        self.assertEqual(
            command,
            ["/fixture/opencode", "--server", "http://127.0.0.1:43210"],
        )
        self.assertNotIn("attach", command)

    def test_tooling_changes_registers_remote_task_paths(self):
        for path in (
            "gateway/remote_tasks.py",
            "gateway/test_remote_tasks.py",
            "gateway/opencode/test_remote_tasks_integration.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def assertRequestError(self, callback):
        try:
            callback()
        except remote_tasks.TaskRequestError as error:
            return error
        except remote_tasks.RemoteTaskError as error:
            self.fail(f"expected TaskRequestError, observed {type(error).__name__}: {error}")
        self.fail("expected TaskRequestError, request succeeded")

    def assertUnreachable(self, callback):
        try:
            callback()
        except remote_tasks.WorkerUnreachable as error:
            return error
        except Exception as error:  # pragma: no cover - converted to assertion failure
            self.fail(f"expected WorkerUnreachable, observed {type(error).__name__}: {error}")
        self.fail("expected WorkerUnreachable, request succeeded")

    def assertOutcomeUnknown(self, callback):
        try:
            callback()
        except remote_tasks.TaskOutcomeUnknown as error:
            return error
        except Exception as error:  # pragma: no cover - converted to assertion failure
            self.fail(f"expected TaskOutcomeUnknown, observed {type(error).__name__}: {error}")
        self.fail("expected TaskOutcomeUnknown, request succeeded")


if __name__ == "__main__":
    unittest.main()
