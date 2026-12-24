import unittest
from dataclasses import replace

if __package__:
    from .delivery_evidence import (
        Candidate,
        CriterionEvidence,
        Gap,
        ReviewEvidence,
        check_acceptance,
    )
else:
    from delivery_evidence import (
        Candidate,
        CriterionEvidence,
        Gap,
        ReviewEvidence,
        check_acceptance,
    )

CANDIDATE = Candidate("A-1", "alice", "scope-1", "rev-2", ("a", "b"))
EVIDENCE = (
    CriterionEvidence("a", "A-1", "alice", "scope-1", "rev-2", "passed"),
    CriterionEvidence("b", "A-1", "alice", "scope-1", "rev-2", "passed"),
)
REVIEW = ReviewEvidence("A-1", "alice", "scope-1", "rev-2", "human-1", "approved")


class AcceptanceTests(unittest.TestCase):
    def test_criteria_required_and_unique(self):
        for criteria in ((), ("a", "a"), (" ",)):
            self.assertFalse(
                check_acceptance(
                    replace(CANDIDATE, criteria=criteria), EVIDENCE, REVIEW
                ).accepted
            )
        self.assertFalse(
            check_acceptance(
                replace(CANDIDATE, requires_review=None), EVIDENCE
            ).accepted
        )

    def test_conflicting_evidence_order_cannot_grant_acceptance(self):
        bad = replace(EVIDENCE[0], status="failed")
        for items in ([bad, *EVIDENCE], [*EVIDENCE, bad]):
            self.assertEqual(
                check_acceptance(CANDIDATE, items, REVIEW).gaps,
                (Gap("criterion:a", "conflicting-evidence"),),
            )
        self.assertTrue(
            check_acceptance(CANDIDATE, (*EVIDENCE, *EVIDENCE), REVIEW).accepted
        )

    def test_current_complete_evidence_and_review_accept(self):
        result = check_acceptance(CANDIDATE, EVIDENCE, REVIEW)
        self.assertTrue(result.accepted)
        self.assertEqual(
            (result.status, result.owner, result.gaps), ("accepted", "alice", ())
        )
        optional = replace(CANDIDATE, requires_review=False)
        self.assertTrue(check_acceptance(optional, EVIDENCE).accepted)

    def test_partial_success_is_blocked_and_reports_missing_criterion(self):
        result = check_acceptance(CANDIDATE, (EVIDENCE[0],), REVIEW)
        self.assertFalse(result.accepted)
        self.assertEqual(
            (result.status, result.gaps), ("blocked", (Gap("criterion:b", "missing"),))
        )

    def test_denied_failed_and_cancelled_are_distinguished(self):
        for status, expected in (
            ("denied", "blocked"),
            ("failed", "failed"),
            ("cancelled", "cancelled"),
        ):
            with self.subTest(status=status):
                bad = (replace(EVIDENCE[0], status=status), EVIDENCE[1])
                result = check_acceptance(CANDIDATE, bad, REVIEW)
                self.assertEqual(
                    (result.status, result.gaps[0]),
                    (expected, Gap("criterion:a", status)),
                )

    def test_context_mismatches_are_named(self):
        for field, value, reason in (
            ("assignment", "A-2", "assignment-mismatch"),
            ("owner", "bob", "owner-mismatch"),
            ("scope_digest", "scope-2", "stale-scope"),
            ("revision_digest", "rev-1", "stale-revision"),
        ):
            with self.subTest(reason=reason):
                bad = replace(EVIDENCE[0], **{field: value})
                result = check_acceptance(CANDIDATE, (bad, EVIDENCE[1]), REVIEW)
                self.assertEqual(result.gaps, (Gap("criterion:a", reason),))

    def test_missing_or_unapproved_review_withholds_acceptance(self):
        cases = (
            (None, "blocked", Gap("review", "missing")),
            (
                replace(REVIEW, status="denied"),
                "blocked",
                Gap("review", "review-denied"),
            ),
            (
                replace(REVIEW, status="failed"),
                "failed",
                Gap("review", "review-failed"),
            ),
            (
                replace(REVIEW, reviewer=" "),
                "blocked",
                Gap("review", "missing-reviewer"),
            ),
            (
                replace(REVIEW, revision_digest="rev-1"),
                "blocked",
                Gap("review", "stale-revision"),
            ),
        )
        for review, status, gap in cases:
            with self.subTest(gap=gap):
                result = check_acceptance(CANDIDATE, EVIDENCE, review)
                self.assertEqual((result.status, result.gaps), (status, (gap,)))

    def test_untracked_file_change_stales_evidence_then_recovery_accepts(self):
        old = replace(CANDIDATE, current_revision_digest="rev-1")
        old_evidence = tuple(replace(e, revision_digest="rev-1") for e in EVIDENCE)
        old_review = replace(REVIEW, revision_digest="rev-1")
        self.assertTrue(check_acceptance(old, old_evidence, old_review).accepted)
        # An untracked file changes the caller-supplied current revision digest.
        stale = check_acceptance(CANDIDATE, old_evidence, old_review)
        self.assertEqual(stale.status, "blocked")
        self.assertEqual({gap.reason for gap in stale.gaps}, {"stale-revision"})
        partial = check_acceptance(CANDIDATE, (EVIDENCE[0], old_evidence[1]), REVIEW)
        self.assertFalse(partial.accepted)
        self.assertEqual(partial.gaps, (Gap("criterion:b", "stale-revision"),))
        self.assertTrue(check_acceptance(CANDIDATE, EVIDENCE, REVIEW).accepted)


if __name__ == "__main__":
    unittest.main()
