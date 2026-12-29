"""Native OpenCode versions covered by the local integration fixtures."""

SUPPORTED_VERSIONS = ("2.6.7", "2.7.0")


def canonical_version(value):
    """Normalize only the known optional CLI banner prefix."""
    return value.strip().removeprefix("opencode ").removeprefix("v")
