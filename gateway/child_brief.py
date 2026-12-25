"""Validate compact adaptive child briefs against the assignment contract."""

if __package__:
    from .development_agents import _paths
else:
    from development_agents import _paths

REQUIRED_FIELDS = (
    "objective",
    "paths",
    "decisions",
    "evidence",
    "prerequisites",
    "expected_result",
)
_TEXT_FIELDS = ("objective", "expected_result")
_LIST_FIELDS = ("decisions", "evidence", "prerequisites")


def validate_child_brief(brief, contract, role):
    """Return a compact copy of a child brief scoped to one contract role."""
    if not isinstance(contract, dict):
        raise ValueError("invalid assignment contract")
    fields = contract.get("fields")
    owners = contract.get("owners")
    if (
        not isinstance(fields, list)
        or any(not isinstance(field, str) for field in fields)
        or len(fields) != len(REQUIRED_FIELDS)
        or set(fields) != set(REQUIRED_FIELDS)
    ):
        raise ValueError("invalid assignment contract")
    if not isinstance(owners, dict) or any(
        not isinstance(path, str) or not isinstance(owner, str) or not owner.strip()
        for path, owner in owners.items()
    ):
        raise ValueError("invalid assignment contract")
    if not isinstance(role, str) or not role.strip():
        raise ValueError("child role must be named")
    if not isinstance(brief, dict) or set(brief) != set(REQUIRED_FIELDS):
        raise ValueError("child brief must contain exactly the contract fields")

    for field in _TEXT_FIELDS:
        value = brief[field]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"missing or invalid {field}")
    for field in _LIST_FIELDS:
        values = brief[field]
        if not isinstance(values, list) or any(
            not isinstance(item, str) or not item.strip() for item in values
        ):
            raise ValueError(f"missing or invalid {field}")

    paths = _paths(brief["paths"])
    for path in paths:
        if owners.get(path) != role:
            raise ValueError("child brief path is outside the role's assignment")

    return {
        field: list(brief[field]) if isinstance(brief[field], list) else brief[field]
        for field in fields
    }
