"""Pure acceptance check for delivery evidence; no I/O and no permission grants."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

EvidenceStatus = Literal["passed", "failed", "denied", "cancelled"]
ReviewStatus = Literal["approved", "denied", "failed", "cancelled"]
OutcomeStatus = Literal["accepted", "blocked", "failed", "cancelled"]


@dataclass(frozen=True)
class Candidate:
    assignment: str
    owner: str
    approved_scope_digest: str
    current_revision_digest: str  # Includes caller-supplied untracked content.
    criteria: tuple[str, ...]
    requires_review: bool = True


@dataclass(frozen=True)
class CriterionEvidence:
    criterion: str
    assignment: str
    owner: str
    scope_digest: str
    revision_digest: str
    status: EvidenceStatus


@dataclass(frozen=True)
class ReviewEvidence:
    assignment: str
    owner: str
    scope_digest: str
    revision_digest: str
    reviewer: str
    status: ReviewStatus


@dataclass(frozen=True)
class Gap:
    name: str
    reason: str


@dataclass(frozen=True)
class Acceptance:
    status: OutcomeStatus
    owner: str
    gaps: tuple[Gap, ...]

    @property
    def accepted(self) -> bool:
        return self.status == "accepted"


def _context(
    candidate: Candidate, assignment: str, owner: str, scope: str, revision: str
) -> str | None:
    if assignment != candidate.assignment:
        return "assignment-mismatch"
    if owner != candidate.owner:
        return "owner-mismatch"
    if scope != candidate.approved_scope_digest:
        return "stale-scope"
    if revision != candidate.current_revision_digest:
        return "stale-revision"
    return None


def _outcome(gaps: Sequence[Gap]) -> OutcomeStatus:
    if not gaps:
        return "accepted"
    if any(gap.reason.endswith("failed") for gap in gaps):
        return "failed"
    if any(gap.reason.endswith("cancelled") for gap in gaps):
        return "cancelled"
    return "blocked"


def check_acceptance(
    candidate: Candidate,
    evidence: Sequence[CriterionEvidence],
    review: ReviewEvidence | None = None,
) -> Acceptance:
    """Match current evidence and review; never grants permissions or approvals."""
    gaps: list[Gap] = []
    if (
        any(
            not isinstance(v, str) or not v.strip()
            for v in (
                candidate.owner,
                candidate.assignment,
                candidate.current_revision_digest,
                candidate.approved_scope_digest,
            )
        )
        or type(candidate.requires_review) is not bool
    ):
        return Acceptance(
            "blocked", candidate.owner, (Gap("candidate", "invalid-context"),)
        )
    if (
        not candidate.criteria
        or any(not isinstance(c, str) or not c.strip() for c in candidate.criteria)
        or len(set(candidate.criteria)) != len(candidate.criteria)
    ):
        return Acceptance("blocked", candidate.owner, (Gap("criteria", "invalid"),))
    supplied = {}
    conflicts = set()
    for item in evidence:
        if item.criterion in supplied and item != supplied[item.criterion]:
            conflicts.add(item.criterion)
        supplied[item.criterion] = item
    for criterion in candidate.criteria:
        item = supplied.get(criterion)
        name = f"criterion:{criterion}"
        if criterion in conflicts:
            gaps.append(Gap(name, "conflicting-evidence"))
            continue
        if item is None:
            gaps.append(Gap(name, "missing"))
            continue
        reason = _context(
            candidate,
            item.assignment,
            item.owner,
            item.scope_digest,
            item.revision_digest,
        )
        if reason:
            gaps.append(Gap(name, reason))
        elif item.status != "passed":
            gaps.append(Gap(name, item.status))
    if candidate.requires_review:
        if review is None:
            gaps.append(Gap("review", "missing"))
        else:
            reason = _context(
                candidate,
                review.assignment,
                review.owner,
                review.scope_digest,
                review.revision_digest,
            )
            if reason:
                gaps.append(Gap("review", reason))
            elif not review.reviewer.strip():
                gaps.append(Gap("review", "missing-reviewer"))
            elif review.status != "approved":
                gaps.append(Gap("review", f"review-{review.status}"))
    return Acceptance(_outcome(gaps), candidate.owner, tuple(gaps))
