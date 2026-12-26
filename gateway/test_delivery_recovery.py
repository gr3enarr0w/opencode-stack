import os
import tempfile
import unittest
import uuid
from dataclasses import replace
from pathlib import Path

try:
    from gateway.delivery_evidence import Candidate, CriterionEvidence
    from gateway.delivery_recovery import Journal, RecoveryConflict, ReviewEvidence
    from gateway.delivery_revision import derive_revision_digest, derive_scope_digest
except ImportError:
    from delivery_evidence import Candidate, CriterionEvidence
    from delivery_recovery import Journal, RecoveryConflict, ReviewEvidence
    from delivery_revision import derive_revision_digest, derive_scope_digest


def make_evidence(root, paths, aid, owner, status="passed"):
    scope, revision = derive_scope_digest(root, paths), derive_revision_digest(root, paths)
    candidate = Candidate(aid, owner, scope, revision, ("check",), True)
    return candidate, (CriterionEvidence("check", aid, owner, scope, revision, status),)


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "journal.sqlite"
        self.paths = ["one.txt", "untracked.txt"]
        (self.root / "one.txt").write_text("base")
        self.aid = str(uuid.uuid4())
        self.journal = Journal(self.db)
        self.journal.register_pending(self.aid, "alice", self.root, self.paths)

    def claim(self, journal=None, aid=None, owner="alice", authorized=True):
        return (journal or self.journal).claim_once(
            aid or self.aid, owner=owner, authorized=authorized,
            root=self.root, approved_paths=self.paths)

    def complete(self, token, journal=None, owner="alice", authorized=True, revision=None):
        return (journal or self.journal).record_completion(
            self.aid, token, owner=owner, authorized=authorized,
            root=self.root, approved_paths=self.paths,
            resulting_revision=revision or derive_revision_digest(self.root, self.paths))

    def accept(self, token, status="passed"):
        candidate, evidence = make_evidence(self.root, self.paths, self.aid, "alice", status)
        return self.journal.record_acceptance(
            self.aid, token, owner="alice", authorized=True, root=self.root,
            approved_paths=self.paths, candidate=candidate, evidence=evidence,
            review=ReviewEvidence(self.aid, "alice", candidate.approved_scope_digest,
                                  candidate.current_revision_digest, "reviewer", "approved"))

    def action(self, journal=None, owner="alice", authorized=True):
        return (journal or self.journal).recovery_action(
            self.aid, owner=owner, authorized=authorized,
            root=self.root, approved_paths=self.paths)

    def test_private_file_restart_and_repeated_claim(self):
        self.assertEqual(os.stat(self.db).st_mode & 0o777, 0o600)
        self.assertEqual(self.action(Journal(self.db)), "ready_for_claim")
        token = self.claim()
        self.assertEqual(self.action(Journal(self.db)), "reconcile")
        with self.assertRaises(RecoveryConflict):
            self.claim(Journal(self.db))
        record = Journal(self.db).read(self.aid, owner="alice", authorized=True)
        self.assertEqual((record.state, record.token), ("active", token))
        self.assertNotIn(b"one.txt", self.db.read_bytes())

    def test_revoke_and_changed_owner_never_resume(self):
        with self.assertRaises(PermissionError):
            self.claim(authorized=False)
        with self.assertRaises(PermissionError):
            self.action(owner="mallory")
        token = self.claim()
        for owner, authorized in (("alice", False), ("mallory", True)):
            with self.assertRaises(PermissionError):
                self.action(owner=owner, authorized=authorized)
            with self.assertRaises(PermissionError):
                self.complete(token, owner=owner, authorized=authorized)
            with self.assertRaises(PermissionError):
                self.journal.cancel(self.aid, owner=owner, authorized=authorized)
        record = self.journal.read(self.aid, owner="alice", authorized=True)
        self.assertEqual((record.state, record.token), ("active", token))

    def test_untracked_file_acceptance_replay_and_reuse(self):
        token = self.claim()
        (self.root / "one.txt").write_text("edited")
        (self.root / "untracked.txt").write_text("new")
        completed = self.complete(token)
        self.assertEqual((completed.state, self.complete(token)), ("completed", completed))
        accepted = self.accept(token)
        self.assertEqual((accepted.state, accepted.accepted_revision),
                         ("accepted", completed.resulting_revision))
        self.assertEqual((self.action(Journal(self.db)), self.accept(token), self.complete(token)),
                         ("reuse", accepted, accepted))
        (self.root / "untracked.txt").write_text("changed")
        self.assertEqual(self.action(Journal(self.db)), "reconcile")

    def test_restart_after_completion_can_verify_without_reclaiming_edit(self):
        token = self.claim()
        target = self.root / "one.txt"
        target.write_text("edited before restart")
        completion = self.complete(token)

        self.journal = Journal(self.db)
        self.assertEqual(self.action(), "ready_for_verification")
        with self.assertRaises(RecoveryConflict):
            self.claim()
        self.assertEqual(self.journal.read(self.aid, owner="alice", authorized=True), completion)
        self.assertEqual(self.accept(token).state, "accepted")
        self.assertEqual(self.action(Journal(self.db)), "reuse")
        self.assertEqual(target.read_text(), "edited before restart")

    def test_completed_recovery_only_offers_verification_for_current_binding(self):
        token = self.claim()
        (self.root / "one.txt").write_text("edited")
        self.complete(token)
        restarted = Journal(self.db)

        for owner, authorized in (("alice", False), ("mallory", True)):
            with self.subTest(owner=owner, authorized=authorized), self.assertRaises(PermissionError):
                self.action(restarted, owner=owner, authorized=authorized)
        self.assertEqual(restarted.recovery_action(
            self.aid, owner="alice", authorized=True, root=self.root, approved_paths=["one.txt"]),
            "reconcile")
        (self.root / "untracked.txt").write_text("changed after completion")
        self.assertEqual(self.action(restarted), "reconcile")
        restarted.cancel(self.aid, owner="alice", authorized=True)
        (self.root / "untracked.txt").unlink()
        self.assertEqual(self.action(Journal(self.db)), "cancelled")

    def test_acceptance_requires_verified_resulting_revision(self):
        token = self.claim()
        (self.root / "one.txt").write_text("edited")
        self.complete(token)
        with self.assertRaises(RecoveryConflict):
            self.accept(token, status="failed")
        self.assertEqual(self.journal.read(self.aid, owner="alice", authorized=True).state, "completed")
        (self.root / "one.txt").write_text("changed after ack")
        with self.assertRaises(RecoveryConflict):
            self.accept(token)
        self.assertEqual(self.journal.read(self.aid, owner="alice", authorized=True).state, "completed")
        self.assertEqual(self.action(), "reconcile")

    def test_restart_does_not_rebind_an_obsolete_acceptance_candidate(self):
        old_candidate, _ = make_evidence(self.root, self.paths, self.aid, "alice")
        token = self.claim()
        target = self.root / "one.txt"
        target.write_text("edited")
        completion = self.complete(token)
        self.journal = Journal(self.db)
        candidate, evidence = make_evidence(self.root, self.paths, self.aid, "alice")
        review = ReviewEvidence(self.aid, "alice", candidate.approved_scope_digest,
                                candidate.current_revision_digest, "reviewer", "approved")
        obsolete = (old_candidate, replace(candidate, approved_scope_digest="obsolete"))
        for delayed in obsolete:
            with self.subTest(candidate=delayed):
                with self.assertRaises(RecoveryConflict):
                    self.journal.record_acceptance(
                        self.aid, token, owner="alice", authorized=True, root=self.root,
                        approved_paths=self.paths, candidate=delayed, evidence=evidence, review=review)
                self.assertEqual(self.journal.read(self.aid, owner="alice", authorized=True), completion)
                self.assertEqual(self.action(), "ready_for_verification")

        self.assertEqual(self.accept(token).state, "accepted")
        self.assertEqual(self.action(Journal(self.db)), "reuse")

    def test_interrupted_write_after_claim_before_ack(self):
        token = self.claim()
        (self.root / "one.txt").write_text("interrupted")
        restarted = Journal(self.db)
        self.assertEqual(self.action(restarted), "reconcile")
        with self.assertRaises(RecoveryConflict):
            self.claim(restarted)
        record = restarted.read(self.aid, owner="alice", authorized=True)
        self.assertEqual((record.state, record.token), ("active", token))

    def test_acceptance_rejects_missing_review_and_downgraded_candidate(self):
        token = self.claim()
        (self.root / "one.txt").write_text("edited")
        self.complete(token)
        candidate, evidence = make_evidence(self.root, self.paths, self.aid, "alice")
        with self.assertRaises(RecoveryConflict):
            self.journal.record_acceptance(
                self.aid, token, owner="alice", authorized=True, root=self.root,
                approved_paths=self.paths, candidate=candidate, evidence=evidence)
        self.assertEqual(self.journal.read(self.aid, owner="alice", authorized=True).state, "completed")
        scope = derive_scope_digest(self.root, self.paths)
        revision = derive_revision_digest(self.root, self.paths)
        downgraded = Candidate(self.aid, "alice", scope, revision, ("check",), False)
        downgraded_evidence = (
            CriterionEvidence("check", self.aid, "alice", scope, revision, "passed"),
        )
        with self.assertRaises(RecoveryConflict):
            self.journal.record_acceptance(
                self.aid, token, owner="alice", authorized=True, root=self.root,
                approved_paths=self.paths, candidate=downgraded, evidence=downgraded_evidence)
        self.assertEqual(self.journal.read(self.aid, owner="alice", authorized=True).state, "completed")

    def test_cancellation_terminal_and_delayed_ack(self):
        token = self.claim()
        cancelled = self.journal.cancel(self.aid, owner="alice", authorized=True)
        self.assertEqual(cancelled.state, "cancelled")
        self.assertEqual(self.journal.register_pending(self.aid, "alice", self.root, self.paths), cancelled)
        (self.root / "one.txt").write_text("unexpected")
        with self.assertRaises(RecoveryConflict):
            self.complete(token)
        self.assertEqual(self.action(Journal(self.db)), "cancelled")
        self.assertEqual(self.journal.cancel(self.aid, owner="alice", authorized=True), cancelled)
        with self.assertRaises(RecoveryConflict):
            self.claim()
        other = str(uuid.uuid4())
        self.journal.register_pending(other, "alice", self.root, self.paths)
        self.journal.cancel(other, owner="alice", authorized=True)
        with self.assertRaises(RecoveryConflict):
            self.claim(aid=other)
