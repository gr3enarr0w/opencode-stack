"""Check trusted deployment evidence after an explicitly initiated login.

The caller must authenticate the evidence source; provider messages and probe
output alone are not evidence. This checker does not perform a probe or alter
routing, credentials, or account state.
"""
from dataclasses import dataclass
from enum import Enum


class Outcome(Enum):
    SUCCESS = 'success'
    FALLBACK = 'fallback'
    FAILED = 'failed'


@dataclass(frozen=True)
class TrustedEvidence:
    account_id: str
    deployment_id: str
    attempt_id: str
    observed_at: int
    outcome: Outcome


def recovery_confirmed(evidence, *, account_id, deployment_id, attempt_id,
                       login_at, now, max_age):
    """Match authenticated evidence to the exact account, deployment and attempt."""
    ids = (account_id, deployment_id, attempt_id)
    if (type(evidence) is not TrustedEvidence or
        any(type(value) is not str or not value for value in ids) or
        any(type(value) is not int for value in (login_at, now, max_age, evidence.observed_at)) or
        max_age <= 0):
        return False
    return ((evidence.account_id, evidence.deployment_id, evidence.attempt_id) == ids
            and evidence.outcome is Outcome.SUCCESS
            and login_at <= evidence.observed_at <= now
            and now - evidence.observed_at <= max_age)
