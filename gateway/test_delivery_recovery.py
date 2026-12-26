import os
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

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

    def test_interrupted_consultation_retries_once_and_fences_old_acknowledgements(self):
        auth = dict(owner="alice", authorized=True)
        context = dict(auth, root=self.root, approved_paths=self.paths)
        worker = self.claim()
        original = self.journal.begin_consultation(self.aid, worker, "request", **context)
        restarted = Journal(self.db, existing_only=True)
        self.assertEqual(self.action(Journal(self.db, read_only=True)), "ready_for_consultation")
        for overrides, error in (({"owner": "bob"}, PermissionError), ({"authorized": False}, PermissionError),
                                 ({"approved_paths": ["one.txt"]}, RecoveryConflict)):
            with self.assertRaises(error):
                restarted.claim_consultation_retry(self.aid, **(context | overrides))
        target = self.root / "one.txt"
        target.write_text("changed")
        self.assertEqual(self.action(), "reconcile")
        with self.assertRaises(RecoveryConflict):
            restarted.claim_consultation_retry(self.aid, **context)
        target.write_text("base")

        with patch.object(restarted, "_increment", side_effect=sqlite3.OperationalError("fixture rollback")):
            with self.assertRaises(sqlite3.OperationalError):
                restarted.claim_consultation_retry(self.aid, **context)
        self.assertIsNone(restarted.read(self.aid, **auth).token)
        self.assertEqual(self.action(), "ready_for_consultation")
        retry, request = restarted.claim_consultation_retry(self.aid, **context)
        self.assertEqual(request, "request")
        self.assertNotEqual(retry, original)
        with self.assertRaises(RecoveryConflict):
            self.journal.close_consultation(self.aid, original, **context)
        with self.assertRaises(RecoveryConflict):
            self.complete(worker)
        with self.assertRaises(RecoveryConflict):
            self.complete(None)
        self.assertIsNone(restarted.close_consultation(self.aid, retry, resume_delivery=True, **context))
        self.assertIsNone(restarted.read(self.aid, **auth).token)
        with self.assertRaises(RecoveryConflict):
            restarted.close_consultation(self.aid, retry, **context)
        with self.assertRaises(RecoveryConflict):
            restarted.claim_consultation_retry(self.aid, **context)
        self.assertEqual(self.action(), "reconcile")
        counts = restarted.recovery_counts(self.aid, **auth)
        self.assertEqual((counts.duplicate_attempts, counts.stale_results, counts.recovered_assignments),
                         (1, 4, 1))

    def test_returned_original_consultation_only_releases_a_fresh_worker_claim(self):
        auth = dict(owner="alice", authorized=True)
        context = dict(auth, root=self.root, approved_paths=self.paths)
        worker = self.claim()
        original = self.journal.begin_consultation(self.aid, worker, "request", **context)
        fresh = self.journal.close_consultation(self.aid, original, resume_delivery=True, **context)
        self.assertNotEqual(fresh, worker)
        self.assertEqual(self.journal.read(self.aid, **auth).token, fresh)
        with self.assertRaises(RecoveryConflict):
            self.journal.claim_consultation_retry(self.aid, **context)
        with self.assertRaises(RecoveryConflict):
            self.complete(worker)
        self.assertEqual(self.complete(fresh).state, "completed")

    def test_verification_retry_rotates_token_and_rejects_late_approval(self):
        auth = dict(owner="alice", authorized=True)
        context = dict(auth, root=self.root, approved_paths=self.paths)
        token = self.claim()
        with self.assertRaises(RecoveryConflict):
            self.journal.claim_verification_retry(self.aid, "request", **context)
        completion = self.complete(token)
        with self.assertRaises(RecoveryConflict):
            self.journal.claim_verification_retry(self.aid, "request", **context)
        self.journal.begin_verification(self.aid, token, "request", **context)
        restarted = Journal(self.db, existing_only=True)
        recovered = restarted.claim_verification_retry(self.aid, "request", **context)
        self.assertNotEqual(recovered.token, token)
        self.assertEqual(recovered.resulting_revision, completion.resulting_revision)
        with self.assertRaises(RecoveryConflict):
            self.journal.close_verification(self.aid, token, **auth)
        with self.assertRaises(RecoveryConflict):
            self.accept(token)
        with self.assertRaises(RecoveryConflict):
            self.journal.claim_verification_retry(self.aid, "request", **context)
        self.assertEqual(restarted.read(self.aid, **auth), recovered)
        counts = restarted.recovery_counts(self.aid, **auth)
        self.assertEqual((counts.duplicate_attempts, counts.stale_results, counts.recovered_assignments),
                         (1, 2, 1))

    def test_failed_retry_claim_rolls_back_token_and_retry_budget(self):
        auth = dict(owner="alice", authorized=True)
        context = dict(auth, root=self.root, approved_paths=self.paths)
        token = self.claim()
        completion = self.complete(token)
        self.journal.begin_verification(self.aid, token, "request", **context)
        restarted = Journal(self.db, existing_only=True)
        with patch.object(restarted, "_increment", side_effect=sqlite3.OperationalError("fixture rollback")):
            with self.assertRaises(sqlite3.OperationalError):
                restarted.claim_verification_retry(self.aid, "request", **context)
        self.assertEqual(restarted.read(self.aid, **auth), completion)
        self.assertEqual(restarted.recovery_counts(self.aid, **auth).recovered_assignments, 0)
        restarted.claim_verification_retry(self.aid, "request", **context)
        self.assertEqual(restarted.recovery_counts(self.aid, **auth).recovered_assignments, 1)

    def test_returned_verification_is_not_eligible_for_retry(self):
        auth = dict(owner="alice", authorized=True)
        context = dict(auth, root=self.root, approved_paths=self.paths)
        token = self.claim()
        completion = self.complete(token)
        self.journal.begin_verification(self.aid, token, "request", **context)
        self.journal.close_verification(self.aid, token, **auth)
        with self.assertRaises(RecoveryConflict):
            Journal(self.db, existing_only=True).claim_verification_retry(self.aid, "request", **context)
        self.assertEqual(self.journal.read(self.aid, **auth), completion)
        self.assertEqual(self.journal.recovery_counts(self.aid, **auth).recovered_assignments, 0)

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

    def test_recovery_counts_survive_restart_without_counting_inspections(self):
        restarted = Journal(self.db)
        auth = dict(owner="alice", authorized=True)
        context = dict(auth, root=self.root, approved_paths=self.paths)
        for _ in range(2):
            self.assertEqual(self.action(Journal(self.db, read_only=True)), "ready_for_claim")
        self.assertEqual(restarted.recovery_counts(self.aid, **auth).recovered_assignments, 0)

        token = restarted.claim_once(self.aid, recovering=True, **context)
        with self.assertRaises(PermissionError):
            self.claim(restarted, authorized=False)
        with self.assertRaises(RecoveryConflict):
            restarted.claim_once(self.aid, recovering=True, **context)

        target = self.root / "one.txt"
        target.write_text("written once")
        produced = derive_revision_digest(self.root, self.paths)
        target.write_text("newer revision")
        with self.assertRaises(RecoveryConflict):
            self.complete(token, restarted, revision=produced)
        self.assertEqual(self.action(restarted), "reconcile")
        self.assertEqual(target.read_text(), "newer revision")
        with self.assertRaisesRegex(RecoveryConflict, "approved scope changed"):
            restarted.record_completion(
                self.aid, token, resulting_revision=produced,
                **dict(context, approved_paths=["one.txt"]))
        with self.assertRaisesRegex(RecoveryConflict, "cannot be verified"):
            restarted.record_completion(
                self.aid, token, resulting_revision=produced,
                **dict(context, root=self.root / "unavailable"))
        restarted.cancel(self.aid, **auth)
        with self.assertRaises(RecoveryConflict):
            self.complete(token, restarted)
        self.assertEqual(self.action(restarted), "cancelled")

        before = self.db.read_bytes()
        reader = Journal(self.db, read_only=True)
        counts = reader.recovery_counts(self.aid, **auth)
        self.assertEqual((counts.duplicate_attempts, counts.stale_results,
                          counts.recovered_assignments), (1, 3, 1))
        self.assertEqual(self.db.read_bytes(), before)
        with self.assertRaises(PermissionError):
            reader.recovery_counts(self.aid, owner="alice", authorized=False)

    def test_recovery_claim_counter_failure_rolls_back_claim(self):
        auth = dict(owner="alice", authorized=True)
        context = dict(auth, root=self.root, approved_paths=self.paths)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TRIGGER fail_count BEFORE INSERT ON recovery_counts "
                         "BEGIN SELECT RAISE(ABORT, 'fixture counter failure'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture counter failure"):
            self.journal.claim_once(self.aid, recovering=True, **context)
        reopened = Journal(self.db)
        self.assertEqual(self.action(reopened), "ready_for_claim")
        record = reopened.read(self.aid, **auth)
        self.assertIsNone(record.token)
        self.assertEqual(reopened.recovery_counts(self.aid, **auth).recovered_assignments, 0)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DROP TRIGGER fail_count")
        token = reopened.claim_once(self.aid, recovering=True, **context)
        self.assertEqual(reopened.read(self.aid, **auth).token, token)
        self.assertEqual(reopened.recovery_counts(self.aid, **auth).recovered_assignments, 1)

    def test_older_journal_stays_readable_before_counter_table_is_created(self):
        auth = dict(owner="alice", authorized=True)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DROP TABLE recovery_counts")
        before = self.db.read_bytes()
        reader = Journal(self.db, read_only=True)
        self.assertEqual(self.action(reader), "ready_for_claim")
        self.assertEqual(reader.recovery_counts(self.aid, **auth).recovered_assignments, 0)
        self.assertEqual(self.db.read_bytes(), before)

        writer = Journal(self.db)
        self.assertEqual(writer.read(self.aid, **auth), reader.read(self.aid, **auth))
        writer.claim_once(self.aid, root=self.root, approved_paths=self.paths, recovering=True, **auth)
        self.assertEqual(reader.recovery_counts(self.aid, **auth).recovered_assignments, 1)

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
        auth = dict(owner="alice", authorized=True)
        self.assertEqual(self.journal.recovery_counts(self.aid, **auth).stale_results, 0)
        self.assertEqual(self.journal.read(self.aid, **auth).state, "completed")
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
        obsolete = (
            (old_candidate, evidence),
            (replace(candidate, approved_scope_digest="obsolete"), evidence),
            (candidate, (replace(evidence[0], revision_digest=old_candidate.current_revision_digest),)),
        )
        for delayed, supplied in obsolete:
            with self.subTest(candidate=delayed, evidence=supplied):
                with self.assertRaises(RecoveryConflict):
                    self.journal.record_acceptance(
                        self.aid, token, owner="alice", authorized=True, root=self.root,
                        approved_paths=self.paths, candidate=delayed, evidence=supplied, review=review)
                self.assertEqual(self.journal.read(self.aid, owner="alice", authorized=True), completion)
                self.assertEqual(self.action(), "ready_for_verification")

        self.assertEqual(self.accept(token).state, "accepted")
        self.assertEqual(self.action(Journal(self.db)), "reuse")
        self.assertEqual(self.accept(token).state, "accepted")
        counts = self.journal.recovery_counts(self.aid, owner="alice", authorized=True)
        self.assertEqual((counts.duplicate_attempts, counts.stale_results,
                          counts.recovered_assignments), (0, 3, 0))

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
