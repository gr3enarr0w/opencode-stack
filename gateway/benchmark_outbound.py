"""Reject an outbound workload description before synthetic generation."""
from __future__ import annotations

import json
import re
import sys

MAX_DESCRIPTION_BYTES = 8192
USAGE = "usage: benchmark_outbound.py < outbound-description.json"
SHARED_BANDS = {
    "size": frozenset({"generalized", "small", "medium", "large"}),
    "language_mix": frozenset({
        "generalized", "python", "javascript", "typescript", "go", "rust", "java", "mixed",
    }),
    "framework_mix": frozenset({"generalized", "server", "client", "mixed"}),
    "module_relationships": frozenset({"generalized", "relative_imports"}),
    "dependency_categories": frozenset({"generalized", "data", "testing", "mixed"}),
    "interface_shapes": frozenset({"generalized", "functions", "types", "mixed"}),
    "build_pattern": frozenset({"generalized", "build_metadata"}),
    "test_pattern": frozenset({"generalized", "test_sources"}),
}
LOCAL_BANDS = {
    "test_share": frozenset({"generalized", "low", "medium", "high"}),
    "source_layout": frozenset({"generalized", "root", "nested", "mixed"}),
}
LOCAL_FIELDS = frozenset(SHARED_BANDS) | frozenset(LOCAL_BANDS) | {"source_size"}
SHARED_FIELDS = frozenset(SHARED_BANDS)
SOURCE_SIZE = re.compile(r"([1-9][0-9]*)_to_([1-9][0-9]*)")
CREDENTIAL = re.compile(
    r"(?i)"
    r"\bauthorization\s*[:=]\s*(?:bearer|basic)\s+\S+"
    r"|\bbearer\s+[A-Za-z0-9._~+/-]{8,}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|(?:^|[\s\"'(])[A-Z0-9_]*(?:secret|token|key|password|passwd)[A-Z0-9_]*"
    r"\s*[:=]\s*['\"]?\S{8,}"
    r"|\b(?:sk-(?:proj-|ant-|live-|test-)?|gh[pousr]_|github_pat_|glpat-|"
    r"xox[baprs]-|AKIA|ASIA)[A-Za-z0-9_-]{8,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
    r"|[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@"
    r"|\b(?:secret|token|credential|api[_-]?key)[-_][A-Za-z0-9_-]{8,}\b"
)


class OutboundError(ValueError):
    """A fixed rejection; input values and credentials are never included."""


def require(condition, reason):
    if not condition:
        raise OutboundError(reason)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def reject_credentials(description):
    if any(CREDENTIAL.search(text) for text in _strings(description)):
        raise OutboundError("credential detected")


def _valid_band(field, value):
    if field == "source_size":
        if value in ("generalized", "under_8"):
            return True
        match = SOURCE_SIZE.fullmatch(value)
        if not match:
            return False
        low, high = int(match[1]), int(match[2])
        return low >= 8 and low & (low - 1) == 0 and high == 2 * low - 1
    allowed = SHARED_BANDS.get(field) or LOCAL_BANDS.get(field)
    return value in allowed


def validate_description(description):
    """Reject credentials, identifiers, and anything outside the band schema."""
    reject_credentials(description)
    require(type(description) is dict, "invalid outbound description")
    fields = set(description)
    require(fields in (SHARED_FIELDS, LOCAL_FIELDS), "invalid outbound fields")
    for field, value in description.items():
        require(type(value) is str and _valid_band(field, value),
                f"invalid outbound band: {field}")


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate JSON field")
        obj[key] = value
    return obj


def reject_constant(_value):
    raise OutboundError("non-finite JSON number")


def main():
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(__doc__)
        print(USAGE)
        return 0
    if args:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        raw = sys.stdin.buffer.read(MAX_DESCRIPTION_BYTES + 1)
        require(len(raw) <= MAX_DESCRIPTION_BYTES, "outbound description exceeds size limit")
        description = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                                 parse_constant=reject_constant)
        validate_description(description)
    except OutboundError as error:
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError):
        print("rejected: unreadable or invalid JSON", file=sys.stderr)
        return 1
    print("accepted: outbound description checks only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
