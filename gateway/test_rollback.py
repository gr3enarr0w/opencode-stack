import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from pathlib import Path

if __package__:
    from . import rollback
    from .rollback import (
        CaptureError,
        CheckpointError,
        ConfirmationRequired,
        DriftDetected,
        RestoreBlocked,
        RestoreFailed,
        RollbackError,
        StalePreview,
        create_checkpoint,
        preview_restore,
        restore_checkpoint,
        verify_checkpoint,
    )
else:
    import rollback
    from rollback import (
        CaptureError,
        CheckpointError,
        ConfirmationRequired,
        DriftDetected,
        RestoreBlocked,
        RestoreFailed,
        RollbackError,
        StalePreview,
        create_checkpoint,
        preview_restore,
        restore_checkpoint,
        verify_checkpoint,
    )


class RollbackCheckpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "project"
        self.root.mkdir()
        self.store = self.base / "checkpoint"

    def _write(self, relative, content, mode=0o644):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        path.chmod(mode)
        return path

    def test_capture_and_restore_preserve_unapproved_user_work(self):
        tracked = self._write("tracked.txt", "base\nuser edit\n")
        untracked = self._write("notes.txt", "user notes\n")
        untouched = self._write("other.txt", "not captured\n")
        create_checkpoint(self.root, self.store, ["tracked.txt"])
        self.assertEqual(untracked.read_text(encoding="utf-8"), "user notes\n")

        tracked.write_text("agent overwrite\n", encoding="utf-8")
        untracked.write_text("user later edit\n", encoding="utf-8")
        preview = preview_restore(self.root, self.store)
        self.assertTrue(preview.requires_force)
        self.assertEqual(preview.paths[0].status, "modified")
        with self.assertRaises(DriftDetected):
            restore_checkpoint(
                self.root, self.store, confirm=True, token=preview.token
            )

        result = restore_checkpoint(
            self.root, self.store, confirm=True, force=True, token=preview.token
        )
        self.assertEqual(result.restored, ("tracked.txt",))
        self.assertEqual(tracked.read_text(encoding="utf-8"), "base\nuser edit\n")
        self.assertEqual(untracked.read_text(encoding="utf-8"), "user later edit\n")
        self.assertEqual(untouched.read_text(encoding="utf-8"), "not captured\n")

    def test_restore_requires_confirmation_and_reports_unchanged_status(self):
        target = self._write("a.txt", "one\n")
        create_checkpoint(self.root, self.store, ["a.txt"])
        target.write_text("two\n", encoding="utf-8")

        with self.assertRaises(ConfirmationRequired) as caught:
            restore_checkpoint(self.root, self.store)
        self.assertEqual(caught.exception.preview.paths[0].status, "modified")
        self.assertEqual(target.read_text(encoding="utf-8"), "two\n")

        result = restore_checkpoint(
            self.root,
            self.store,
            confirm=True,
            force=True,
            token=caught.exception.preview.token,
        )
        self.assertEqual(result.restored, ("a.txt",))
        self.assertTrue(verify_checkpoint(self.root, self.store)["matches_checkpoint"])

    def test_drift_preview_warns_before_restore_and_force_is_required(self):
        tracked = self._write("tracked.txt", "captured\n")
        created_later = self.root / "missing.txt"
        create_checkpoint(
            self.root, self.store, ["tracked.txt", "missing.txt"], allow_missing=True
        )
        tracked.write_text("post-capture manual edit\n", encoding="utf-8")
        created_later.write_text("created after capture\n", encoding="utf-8")

        preview = preview_restore(self.root, self.store)
        self.assertEqual(
            [(item.path, item.status) for item in preview.paths],
            [("missing.txt", "created_since_capture"), ("tracked.txt", "modified")],
        )
        self.assertTrue(preview.requires_force)
        self.assertTrue(any("post-capture" not in w and "drift" in w for w in preview.warnings))
        with self.assertRaises(DriftDetected) as caught:
            restore_checkpoint(
                self.root, self.store, confirm=True, token=preview.token
            )
        self.assertEqual(caught.exception.preview.warnings, preview.warnings)
        self.assertEqual(tracked.read_text(encoding="utf-8"), "post-capture manual edit\n")
        self.assertEqual(created_later.read_text(encoding="utf-8"), "created after capture\n")

        result = restore_checkpoint(
            self.root, self.store, confirm=True, force=True, token=preview.token
        )
        self.assertEqual(result.restored, ("missing.txt", "tracked.txt"))
        self.assertEqual(tracked.read_text(encoding="utf-8"), "captured\n")
        self.assertFalse(created_later.exists())

    def test_missing_capture_warns_and_blocks_restore_even_with_force(self):
        target = self._write("tracked.txt", "captured\n")
        manifest = create_checkpoint(self.root, self.store, ["tracked.txt"])
        digest = manifest["paths"][0]["sha256"]
        (self.store / rollback.OBJECTS / digest).unlink()
        target.write_text("agent edit\n", encoding="utf-8")

        preview = preview_restore(self.root, self.store)
        self.assertEqual(preview.paths[0].status, "missing_capture")
        self.assertTrue(preview.warnings)
        self.assertIn("missing capture", preview.warnings[0])
        self.assertFalse(preview.can_restore)
        with self.assertRaises(RestoreBlocked) as caught:
            restore_checkpoint(self.root, self.store, confirm=True, force=True)
        self.assertIn("missing capture", caught.exception.preview.warnings[0])
        self.assertEqual(target.read_text(encoding="utf-8"), "agent edit\n")

    def test_corrupt_capture_is_reported_as_missing_capture(self):
        target = self._write("tracked.txt", "captured\n")
        manifest = create_checkpoint(self.root, self.store, ["tracked.txt"])
        digest = manifest["paths"][0]["sha256"]
        (self.store / rollback.OBJECTS / digest).write_bytes(b"tampered")
        target.write_text("agent edit\n", encoding="utf-8")

        preview = preview_restore(self.root, self.store)
        self.assertEqual(preview.paths[0].capture_state, "corrupt")
        self.assertFalse(preview.can_restore)
        with self.assertRaises(RestoreBlocked):
            restore_checkpoint(self.root, self.store, confirm=True, force=True)
        self.assertEqual(target.read_text(encoding="utf-8"), "agent edit\n")

    def test_capture_preserves_modes_binary_content_and_missing_paths(self):
        script = self._write("bin/tool.dat", b"\x00\xff\n", mode=0o755)
        create_checkpoint(
            self.root, self.store, ["bin/tool.dat", "absent.txt"], allow_missing=True
        )
        script.write_bytes(b"changed\n")
        script.chmod(0o600)
        (self.root / "absent.txt").write_text("appeared\n", encoding="utf-8")

        preview = preview_restore(self.root, self.store)
        restore_checkpoint(
            self.root, self.store, confirm=True, force=True, token=preview.token
        )
        self.assertEqual(script.read_bytes(), b"\x00\xff\n")
        self.assertEqual(script.stat().st_mode & 0o777, 0o755)
        self.assertFalse((self.root / "absent.txt").exists())

    def test_capture_refuses_unsafe_or_missing_paths_atomically(self):
        self._write("good.txt", "good\n")
        self._write("target.txt", "secret-target\n")
        (self.root / "link.txt").symlink_to(self.root / "target.txt")
        os.link(self.root / "target.txt", self.root / "hard.txt")
        real = self.root / "real"
        real.mkdir()
        self._write("real/inside.txt", "secret-inside\n")
        (self.root / "linkdir").symlink_to(real, target_is_directory=True)
        os.mkfifo(self.root / "fifo")

        cases = (
            (["missing.txt"], False, "missing path"),
            (["link.txt"], False, "regular file"),
            (["hard.txt"], False, "hardlinked"),
            (["linkdir/inside.txt"], False, "unsafe parent"),
            (["fifo"], False, "regular file"),
            (["real"], False, "regular file"),
        )
        for paths, allow_missing, message in cases:
            with self.subTest(paths=paths):
                store = self.base / ("case-" + "-".join(paths).replace("/", "_"))
                with self.assertRaises(CaptureError) as caught:
                    create_checkpoint(
                        self.root, store, ["good.txt", *paths],
                        allow_missing=allow_missing,
                    )
                self.assertIn(message, str(caught.exception).lower())
                self.assertNotIn("secret", str(caught.exception))
                self.assertFalse(store.exists())
        self.assertEqual(list(self.base.glob(".case-*")), [])

    def test_capture_refuses_noncanonical_paths_and_size_overrun(self):
        self._write("a.txt", "12345")
        self._write("b.txt", "67890")
        for paths, message in (
            (["/etc/passwd"], "noncanonical"),
            (["../outside"], "noncanonical"),
            (["dir/"], "noncanonical"),
            ([".git/config"], "noncanonical"),
            (["a.txt", "A.TXT"], "duplicate"),
            ([], "at least one"),
        ):
            with self.subTest(paths=paths):
                with self.assertRaisesRegex(RollbackError, message):
                    create_checkpoint(self.root, self.store, paths)
                self.assertFalse(self.store.exists())

        with self.assertRaisesRegex(CaptureError, "size limit"):
            create_checkpoint(self.root, self.store, ["a.txt", "b.txt"], max_bytes=9)
        self.assertFalse(self.store.exists())
        self.assertEqual(list(self.base.glob(".checkpoint-*")), [])
        create_checkpoint(self.root, self.store, ["a.txt", "b.txt"], max_bytes=10)
        self.assertTrue(self.store.is_dir())

    def test_existing_store_is_not_overwritten(self):
        self._write("a.txt", "one\n")
        create_checkpoint(self.root, self.store, ["a.txt"])
        manifest_before = (self.store / rollback.MANIFEST).read_bytes()
        self._write("a.txt", "two\n")
        with self.assertRaisesRegex(CheckpointError, "already exists"):
            create_checkpoint(self.root, self.store, ["a.txt"])
        self.assertEqual((self.store / rollback.MANIFEST).read_bytes(), manifest_before)

    def test_wrong_root_and_tampered_manifest_are_refused(self):
        target = self._write("a.txt", "one\n")
        create_checkpoint(self.root, self.store, ["a.txt"])
        other = self.base / "other"
        other.mkdir()
        with self.assertRaisesRegex(CheckpointError, "different checkout root"):
            preview_restore(other, self.store)

        manifest_path = self.store / rollback.MANIFEST
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["paths"][0]["mode"] = 0o600
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(CheckpointError, "digest mismatch"):
            preview_restore(self.root, self.store)
        target.write_text("changed\n", encoding="utf-8")
        with self.assertRaises(CheckpointError):
            restore_checkpoint(self.root, self.store, confirm=True, force=True)
        self.assertEqual(target.read_text(encoding="utf-8"), "changed\n")

    def test_confirmation_token_rejects_edit_after_preview_even_with_force(self):
        target = self._write("a.txt", "captured\n")
        create_checkpoint(self.root, self.store, ["a.txt"])
        target.write_text("agent edit\n", encoding="utf-8")
        preview = preview_restore(self.root, self.store)

        target.write_text("manual edit after preview\n", encoding="utf-8")
        with self.assertRaises(StalePreview) as caught:
            restore_checkpoint(
                self.root,
                self.store,
                confirm=True,
                force=True,
                token=preview.token,
            )
        self.assertIn("stale", str(caught.exception))
        self.assertEqual(
            target.read_text(encoding="utf-8"), "manual edit after preview\n"
        )

        with self.assertRaises(StalePreview) as missing:
            restore_checkpoint(self.root, self.store, confirm=True, force=True)
        self.assertIn("token", str(missing.exception))
        self.assertEqual(
            target.read_text(encoding="utf-8"), "manual edit after preview\n"
        )

        fresh = preview_restore(self.root, self.store)
        self.assertNotEqual(fresh.token, preview.token)
        restore_checkpoint(
            self.root,
            self.store,
            confirm=True,
            force=True,
            token=fresh.token,
        )
        self.assertEqual(target.read_text(encoding="utf-8"), "captured\n")

    def test_confirmation_token_binds_mode_and_checkpoint_paths(self):
        target = self._write("a.txt", "captured\n", mode=0o644)
        create_checkpoint(self.root, self.store, ["a.txt"])
        target.write_text("agent edit\n", encoding="utf-8")
        preview = preview_restore(self.root, self.store)

        target.chmod(0o600)
        with self.assertRaises(StalePreview):
            restore_checkpoint(
                self.root,
                self.store,
                confirm=True,
                force=True,
                token=preview.token,
            )
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        mode_preview = preview_restore(self.root, self.store)
        self.assertNotEqual(mode_preview.token, preview.token)

        other_store = self.base / "checkpoint-with-second-path"
        self._write("b.txt", "other\n")
        create_checkpoint(self.root, other_store, ["a.txt", "b.txt"])
        target.write_text("later edit\n", encoding="utf-8")
        other_preview = preview_restore(self.root, other_store)
        self.assertNotEqual(other_preview.token, mode_preview.token)
        with self.assertRaises(StalePreview):
            restore_checkpoint(
                self.root,
                other_store,
                confirm=True,
                force=True,
                token=mode_preview.token,
            )
        self.assertEqual(target.read_text(encoding="utf-8"), "later edit\n")
        restore_checkpoint(
            self.root,
            other_store,
            confirm=True,
            force=True,
            token=other_preview.token,
        )
        self.assertEqual(target.read_text(encoding="utf-8"), "agent edit\n")

    def test_token_not_required_when_restore_changes_nothing(self):
        self._write("a.txt", "one\n")
        create_checkpoint(self.root, self.store, ["a.txt"])
        result = restore_checkpoint(self.root, self.store, confirm=True)
        self.assertEqual(result.restored, ())
        with self.assertRaises(ConfirmationRequired):
            restore_checkpoint(self.root, self.store)

    def test_partial_restore_failure_rolls_back_completed_paths(self):
        first = self._write("a.txt", "a0\n")
        second = self._write("b.txt", "b0\n")
        create_checkpoint(self.root, self.store, ["a.txt", "b.txt"])
        first.write_text("a1\n", encoding="utf-8")
        second.write_text("b1\n", encoding="utf-8")
        preview = preview_restore(self.root, self.store)
        original_write = rollback._write_restored

        def flaky(root_fd, path, data, mode):
            if path == "b.txt" and data == b"b0\n":
                raise RollbackError("simulated write failure")
            return original_write(root_fd, path, data, mode)

        with mock.patch.object(rollback, "_write_restored", side_effect=flaky):
            with self.assertRaises(RestoreFailed) as caught:
                restore_checkpoint(
                    self.root,
                    self.store,
                    confirm=True,
                    force=True,
                    token=preview.token,
                )
        failure = caught.exception
        self.assertEqual(failure.failed_path, "b.txt")
        self.assertEqual(failure.restored_before_failure, ("a.txt",))
        self.assertEqual(failure.recovered, ("a.txt",))
        self.assertEqual(failure.unrecovered, ())
        self.assertIn("simulated write failure", str(failure))
        self.assertIn("checkout unchanged", str(failure))
        self.assertEqual(first.read_text(encoding="utf-8"), "a1\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "b1\n")

    def test_partial_restore_reports_failed_recovery(self):
        first = self._write("a.txt", "a0\n")
        second = self._write("b.txt", "b0\n")
        create_checkpoint(self.root, self.store, ["a.txt", "b.txt"])
        first.write_text("a1\n", encoding="utf-8")
        second.write_text("b1\n", encoding="utf-8")
        preview = preview_restore(self.root, self.store)
        original_write = rollback._write_restored

        def flaky(root_fd, path, data, mode):
            if path == "a.txt" and data == b"a0\n":
                return original_write(root_fd, path, data, mode)
            if path == "b.txt" and data == b"b0\n":
                raise RollbackError("simulated write failure")
            if path == "a.txt" and data == b"a1\n":
                raise RollbackError("simulated recovery failure")
            return original_write(root_fd, path, data, mode)

        with mock.patch.object(rollback, "_write_restored", side_effect=flaky):
            with self.assertRaises(RestoreFailed) as caught:
                restore_checkpoint(
                    self.root,
                    self.store,
                    confirm=True,
                    force=True,
                    token=preview.token,
                )
        failure = caught.exception
        self.assertEqual(failure.failed_path, "b.txt")
        self.assertEqual(failure.recovered, ())
        self.assertEqual(failure.unrecovered, ("a.txt",))
        self.assertIn("partial restore", str(failure))
        self.assertIn("simulated recovery failure", str(failure))
        self.assertIn("a.txt", " ".join(failure.recovery_errors))
        self.assertEqual(first.read_text(encoding="utf-8"), "a0\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "b1\n")

    def test_cli_previews_then_requires_confirm_and_force_for_drift(self):
        target = self._write("a.txt", "captured\n")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = rollback.main([
                "create", "--root", str(self.root), "--store", str(self.store),
                "--path", "a.txt",
            ])
        self.assertEqual(status, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["paths"][0]["path"], "a.txt")

        target.write_text("manual drift\n", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = rollback.main([
                "preview", "--root", str(self.root), "--store", str(self.store),
            ])
        self.assertEqual(status, 0, err.getvalue())
        preview = json.loads(out.getvalue())
        self.assertTrue(preview["requires_force"])
        self.assertEqual(preview["paths"][0]["status"], "modified")
        self.assertTrue(any("drift" in warning for warning in preview["warnings"]))
        self.assertIsInstance(preview["token"], str)
        token = preview["token"]

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = rollback.main([
                "restore", "--root", str(self.root), "--store", str(self.store),
                "--confirm", "--token", token,
            ])
        self.assertEqual(status, 2)
        self.assertIn("drift", out.getvalue())
        self.assertIn("force", err.getvalue())
        self.assertEqual(target.read_text(encoding="utf-8"), "manual drift\n")

        target.write_text("manual edit after preview\n", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = rollback.main([
                "restore", "--root", str(self.root), "--store", str(self.store),
                "--confirm", "--force", "--token", token,
            ])
        self.assertEqual(status, 2)
        self.assertIn("stale", err.getvalue())
        self.assertEqual(
            target.read_text(encoding="utf-8"), "manual edit after preview\n"
        )

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = rollback.main([
                "restore", "--root", str(self.root), "--store", str(self.store),
                "--confirm", "--force",
            ])
        self.assertEqual(status, 2)
        self.assertIn("token", err.getvalue())
        self.assertEqual(
            target.read_text(encoding="utf-8"), "manual edit after preview\n"
        )

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = rollback.main([
                "preview", "--root", str(self.root), "--store", str(self.store),
            ])
        self.assertEqual(status, 0, err.getvalue())
        fresh = json.loads(out.getvalue())
        self.assertNotEqual(fresh["token"], token)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = rollback.main([
                "restore", "--root", str(self.root), "--store", str(self.store),
                "--confirm", "--force", "--token", fresh["token"],
            ])
        self.assertEqual(status, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["restored"], ["a.txt"])
        self.assertEqual(target.read_text(encoding="utf-8"), "captured\n")


if __name__ == "__main__":
    unittest.main()
