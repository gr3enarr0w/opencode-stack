import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

import dispatch
from delivery_evidence import Candidate, CriterionEvidence, ReviewEvidence
from delivery_recovery import Journal, RecoveryConflict
from delivery_revision import derive_delivery_binding


class DispatchRecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.project = root / "project"
        self.project.mkdir()
        self.db = root / "delivery.sqlite"
        self.target = self.project / "one.txt"
        self.target.write_text("before")
        self.assignment = str(uuid.uuid4())
        self.paths = ["one.txt"]
        self.context = dict(owner="worker", authorized=True, root=self.project,
                            approved_paths=self.paths)
        self.journal = Journal(self.db)
        self.journal.register_pending(self.assignment, "worker", self.project, self.paths)

    def complete(self, *, accepted=False):
        token = self.journal.claim_once(self.assignment, **self.context)
        self.target.write_text("after")
        binding = derive_delivery_binding(self.project, self.paths)
        scope, revision = binding.scope_digest, binding.revision_digest
        self.journal.record_completion(self.assignment, token, **self.context,
                                       resulting_revision=revision)
        if accepted:
            self.journal.record_acceptance(
                self.assignment, token, **self.context,
                candidate=Candidate(self.assignment, "worker", scope, revision, ("check",)),
                evidence=[CriterionEvidence("check", self.assignment, "worker", scope, revision, "passed")],
                review=ReviewEvidence(self.assignment, "worker", scope, revision, "operator", "approved"),
            )

    def recover(self, *, owner="worker", paths=("one.txt",), authorized=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        confirmation = ["--confirm-current-authorization"] if authorized else []
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), patch.multiple(
            dispatch, _preflight=self.unexpected, _plan=self.unexpected,
            _dispatch=self.unexpected, _gate=self.unexpected, _verify=self.unexpected,
        ):
            status = dispatch.main([
                "--recover", str(self.db), "--assignment", self.assignment, "--owner", owner,
                "--project", str(self.project), "--approved", *paths, *confirmation,
            ])
        return status, stdout.getvalue(), stderr.getvalue()

    def unexpected(self, *args, **kwargs):
        self.fail("recovery must not call providers, dispatch edits, or prompt for approval")

    def test_reuse_only_while_owner_scope_and_revision_match(self):
        self.complete(accepted=True)
        before = self.db.read_bytes()
        for _ in range(2):
            self.assertEqual(self.recover(), (0, "recovery: reuse recorded acceptance\n", ""))
        self.assertEqual(self.target.read_text(), "after")
        self.assertEqual(self.db.read_bytes(), before)
        for kwargs in ({"owner": "other"}, {"paths": ("one.txt", "two.txt")}):
            with self.subTest(kwargs=kwargs):
                status, out, error = self.recover(**kwargs)
                self.assertEqual((status, out), (2, ""))
                self.assertIn("paused", error)
        self.target.write_text("changed after acceptance")
        status, out, error = self.recover()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("paused", error)

    def test_recovery_requires_current_authorization(self):
        self.complete(accepted=True)
        before = self.db.read_bytes()
        status, out, error = self.recover(authorized=False)
        self.assertEqual((status, out), (2, ""))
        self.assertIn("paused", error)
        self.assertNotIn("reuse recorded acceptance", out)
        self.assertEqual(self.db.read_bytes(), before)

    def test_recorded_completion_does_not_grant_acceptance(self):
        self.complete()
        status, out, error = self.recover()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("fresh verification", error)
        self.assertEqual(self.journal.read(self.assignment, owner="worker", authorized=True).state,
                         "completed")

    def test_interrupted_write_and_cancelled_late_ack_do_not_restart_edit(self):
        token = self.journal.claim_once(self.assignment, **self.context)
        self.target.write_text("written before interruption")
        status, out, error = self.recover()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("reconcile", error)
        self.journal.cancel(self.assignment, owner="worker", authorized=True)
        status, out, error = self.recover()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("cancelled", error)
        with self.assertRaises(RecoveryConflict):
            Journal(self.db).record_completion(
                self.assignment, token, **self.context,
                resulting_revision=derive_delivery_binding(self.project, self.paths).revision_digest,
            )
        self.assertEqual(self.target.read_text(), "written before interruption")
        self.assertIn("cancelled", self.recover()[2])

    def test_interrupted_claim_stays_paused_even_if_files_match_the_base(self):
        token = self.journal.claim_once(self.assignment, **self.context)
        self.target.write_text("partial edit")
        self.target.write_text("before")
        before = self.db.read_bytes()
        for _ in range(2):
            status, out, error = self.recover()
            self.assertEqual((status, out), (2, ""))
            self.assertIn("reconcile", error)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(self.target.read_text(), "before")
        record = Journal(self.db, read_only=True).read(
            self.assignment, owner="worker", authorized=True)
        self.assertEqual((record.state, record.token), ("active", token))

    def test_pending_recovery_does_not_claim(self):
        status, out, error = self.recover()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("not yet claimed", error)
        self.assertEqual(self.journal.read(self.assignment, owner="worker", authorized=True).state,
                         "pending")

    def test_missing_journal_is_not_created(self):
        self.db = self.db.with_name("missing.sqlite")
        status, out, error = self.recover()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("paused", error)
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
