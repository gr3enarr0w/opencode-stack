"""Bind an independent read-only review and operator verdict to the same files."""
import json

from delivery_evidence import Acceptance, Candidate, CriterionEvidence, Gap, ReviewEvidence
from delivery_revision import check_delivery_acceptance, derive_revision_digest, derive_scope_digest


def _checks(raw, criteria):
    if not isinstance(raw, str):
        raise ValueError("missing review report")
    data = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
    if not isinstance(data, dict) or set(data) != {"checks"} or not isinstance(data["checks"], list):
        raise ValueError("invalid review report")
    results = {}
    for row in data["checks"]:
        if not isinstance(row, dict) or set(row) != {"index", "status", "observation"}:
            raise ValueError("invalid criterion report")
        i = row["index"]
        if type(i) is not int or not 0 <= i < len(criteria) or i in results:
            raise ValueError("unexpected or duplicate criterion")
        if row["status"] not in ("passed", "failed", "denied", "cancelled"):
            raise ValueError("invalid criterion status")
        if not isinstance(row["observation"], str) or not row["observation"].strip():
            raise ValueError("missing criterion observation")
        results[i] = row
    return results


def verify_assignment(project, item, raw, review, gate):
    ident = item["id"]
    owner = "stack-delivery" if item["writes"] else "stack-reviewer"
    paths = sorted(set(item["reads"] + item["writes"]))
    criteria = tuple(dict.fromkeys([item["expected_result"], *item["criteria"]]))
    if not isinstance(raw, str) or not raw.strip():
        return Acceptance("blocked", owner, (Gap("delivery", "missing"),))
    scope = derive_scope_digest(project, paths)
    revision = derive_revision_digest(project, paths)
    candidate = Candidate(ident, owner, scope, revision, criteria)
    rows = _checks(review(item, criteria), criteria)
    checks = [CriterionEvidence(criteria[i], ident, owner, scope, revision, row["status"])
              for i, row in rows.items()]
    # Check completeness before presenting the work for a human verdict.
    preliminary = check_delivery_acceptance(project, paths, candidate, checks, None)
    gaps = tuple(gap for gap in preliminary.gaps if gap.name != "review")
    if gaps:
        return Acceptance(preliminary.status, owner, gaps)
    observations = "\n".join(f"{name}: {rows[i]['observation']}" for i, name in enumerate(criteria))
    verdict = gate(item, raw + "\n" + observations)
    if not isinstance(verdict, str) or verdict.strip().lower() != "accepted":
        return Acceptance("cancelled", owner, (Gap("review", "operator-rejected"),))
    approval = ReviewEvidence(ident, owner, scope, revision, "operator", "approved")
    return check_delivery_acceptance(project, paths, candidate, checks, approval)
