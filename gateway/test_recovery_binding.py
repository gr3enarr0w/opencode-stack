import os
import stat
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4

if __package__:
    from .delivery_evidence import Candidate, CriterionEvidence, ReviewEvidence
    from .delivery_recovery import Journal, RecoveryConflict
    from .delivery_revision import derive_revision_digest
else:
    from delivery_evidence import Candidate, CriterionEvidence, ReviewEvidence
    from delivery_recovery import Journal, RecoveryConflict
    from delivery_revision import derive_revision_digest


class JournalRecoveryBindingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.checkout = self.make_checkout('original')
        self.journal_path = self.root / 'journal'
        self.journal = Journal(self.journal_path)
        self.assignment = str(uuid4())
        self.params = dict(
            owner='worker', authorized=True, root=self.checkout, approved_paths=['one']
        )
        self.journal.register_pending(self.assignment, 'worker', self.checkout, ['one'])

    def make_checkout(self, name):
        checkout = self.root / name
        checkout.mkdir()
        (checkout / 'one').write_text('initial', encoding='utf-8')
        return checkout

    def test_identical_content_in_another_checkout_requires_reconciliation(self):
        other = self.make_checkout('other')
        params = dict(self.params, root=other)

        self.assertEqual(self.journal.recovery_action(self.assignment, **params), 'reconcile')
        with self.assertRaises(RecoveryConflict):
            self.journal.claim_once(self.assignment, **params)

    def test_first_delayed_completion_cannot_acknowledge_a_newer_edit(self):
        token = self.journal.claim_once(self.assignment, **self.params)
        approved_file = self.checkout / 'one'
        approved_file.write_text('produced', encoding='utf-8')
        produced = derive_revision_digest(self.checkout, ['one'])
        approved_file.write_text('newer edit', encoding='utf-8')
        reopened = Journal(self.journal_path)

        with self.assertRaisesRegex(RecoveryConflict, 'current revision'):
            reopened.record_completion(self.assignment, token, resulting_revision=produced, **self.params)
        record = reopened.read(self.assignment, owner='worker', authorized=True)
        self.assertEqual((record.state, record.resulting_revision), ('active', None))
        self.assertEqual(reopened.recovery_action(self.assignment, **self.params), 'reconcile')
        self.assertEqual(approved_file.read_text(encoding='utf-8'), 'newer edit')

    def test_missing_checkout_or_unsafe_scope_pauses_pending_assignment(self):
        for params in (
            dict(self.params, root=self.root / 'missing'),
            dict(self.params, approved_paths=['../one']),
        ):
            with self.subTest(params=params):
                self.assertEqual(self.journal.recovery_action(self.assignment, **params), 'reconcile')
                with self.assertRaises(RecoveryConflict):
                    self.journal.claim_once(self.assignment, **params)
        self.assertEqual(self.journal.recovery_action(self.assignment, **self.params), 'ready_for_claim')

    def test_acceptance_replay_after_edit_requires_reconciliation(self):
        token = self.journal.claim_once(self.assignment, **self.params)
        approved_file = self.checkout / 'one'
        approved_file.write_text('changed', encoding='utf-8')
        revision = derive_revision_digest(self.checkout, ['one'])
        completion = self.journal.record_completion(
            self.assignment, token, resulting_revision=revision, **self.params
        )
        context = (
            self.assignment, 'worker', completion.scope_digest, completion.resulting_revision
        )
        acceptance = dict(
            self.params,
            candidate=Candidate(*context, ('check',)),
            evidence=[CriterionEvidence('check', *context, 'passed')],
            review=ReviewEvidence(*context, 'other', 'approved'),
        )
        self.journal.record_acceptance(self.assignment, token, **acceptance)

        approved_file.write_text('stale', encoding='utf-8')
        with self.assertRaises(RecoveryConflict):
            self.journal.record_acceptance(self.assignment, token, **acceptance)
        self.assertEqual(
            self.journal.recovery_action(self.assignment, **self.params), 'reconcile'
        )

    def test_concurrent_claims_from_two_journals_issue_only_one_token(self):
        other_journal = Journal(self.journal_path)
        start = Barrier(2, timeout=5)

        def claim(journal):
            start.wait()
            return journal.claim_once(self.assignment, **self.params)

        tokens = []
        conflicts = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim, journal) for journal in (self.journal, other_journal)]
            for future in futures:
                try:
                    tokens.append(future.result(timeout=10))
                except RecoveryConflict as conflict:
                    conflicts.append(conflict)

        self.assertEqual(len(tokens), 1)
        self.assertIsNotNone(tokens[0])
        self.assertEqual(len(conflicts), 1)

    def test_hardlinked_journal_is_rejected_without_chmod_of_target(self):
        target = self.journal_path
        target.chmod(0o644)
        original_mode = stat.S_IMODE(target.stat().st_mode)
        alias = self.root / 'journal-link'
        os.link(target, alias)

        with self.assertRaisesRegex(ValueError, 'singly-linked'):
            Journal(alias).claim_once(self.assignment, **self.params)

        self.assertEqual(stat.S_IMODE(target.stat().st_mode), original_mode)


if __name__ == '__main__':
    unittest.main()
