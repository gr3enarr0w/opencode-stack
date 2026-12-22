"""Frozen synthetic assignments for Auto replay. Never send labels or case IDs."""

from typing import NamedTuple


class Assignment(NamedTuple):
    id: str
    parent: str | None
    role: str
    expected: str
    prompt: str


EDIT = "In test_export.py replace only the expected header 'date' with 'utc_date'."
TRACE = ('  File "exports.py", line 71, in emit\n    return self.child.emit(row)\n' * 64
         + 'AssertionError: utc_date != date')

CASES = (
    Assignment("storage", None, "plan", "REASONING",
               "Choose between retaining immutable exports and regenerating on demand. Resolve "
               "the conflict between reproducibility, mandatory erasure and storage cost."),
    Assignment("column", "storage", "deliver", "MEDIUM",
               "The format is approved. Wire the existing UTC formatter into the CSV and JSON "
               "writers, expose utc_date in both schemas and update the export tests."),
    Assignment("header", "storage", "deliver", "SIMPLE", EDIT),
    Assignment("trace", "storage", "deliver", "SIMPLE",
               EDIT + "\nTraceback (most recent call last):\n" + TRACE),
    Assignment("check", "storage", "verify", "SIMPLE",
               "Run the existing export header check and report its exit status."),
    Assignment("repair", None, "deliver", "MEDIUM",
               "Fix the CSV writer to quote embedded newlines using the existing library. Add a "
               "round-trip test for multiline fields."),
    Assignment("race", None, "diagnose", "COMPLEX",
               "Determine how concurrent cleanup and upload can publish a manifest pointing to "
               "missing shards even though each worker checks its lease. Reconstruct the interleaving."),
    Assignment("review", "storage", "review", "COMPLEX",
               "Check whether the proposed revocation barrier can leak erased rows through a "
               "stale replica after failover. Reconcile the ordering of acknowledgements and reads."),
)
