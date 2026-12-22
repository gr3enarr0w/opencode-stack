"""Describe two local read-only repository roots for synthetic workload design."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import json
import os
import re
import stat
import sys

MAX_INPUT = 8192
MAX_ENTRIES = 50_000  # Per root, including skipped directory entries.
MAX_DEPTH = 32
MAX_PREFIX = 16_384
MIN_SUPPORT = 3
GENERALIZED = "generalized"
LOCAL_ONLY = "--local-only"
USAGE = f"usage: workload_profile.py [{LOCAL_ONLY}] < local-roots.json"
REJECTED = "rejected: workload description unavailable"

EXCLUDED = frozenset({
    "vendor", "vendors", "third_party", "third-party", "node_modules", "deps",
    "dist", "build", "out", "target", "coverage", "generated", "gen", "__pycache__",
    "venv", "site-packages", "bower_components", "external", "_build", "_generated",
    "thirdparty", "vendored",
})
GENERATED_NAMES = (".generated.", "_generated.", ".gen.", ".g.", ".min.", ".pb.", "_pb2.")
GENERATED_HEADER = re.compile(
    rb"(?im)^[ \t]*(?://|#|/\*|\*|<!--)[ \t]*<?(?:@generated|auto[- ]generated|"
    rb"generated (?:by|from)|code generated|do not edit)\b"
)
LANGUAGES = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".go": "go", ".rs": "rust",
    ".java": "java",
}
BUILD_FILES = frozenset({"pyproject.toml", "package.json", "makefile", "cargo.toml",
                         "go.mod", "pom.xml", "build.gradle", "build.gradle.kts"})
TEST_DIRS = frozenset({"test", "tests", "__tests__", "spec"})
# Fixed, deliberately shallow source conventions; no parser or tooling from a root.
SIGNALS = {
    "framework_mix": {
        "server": rb"(?:from|import)\s+(?:django|flask|fastapi)\b|import\b[^\n]*?\bfrom\s+['\"]express['\"]",
        "client": rb"import\b[^\n]*?\bfrom\s+['\"](?:react|vue)['\"]",
    },
    "module_relationships": {
        "relative_imports": rb"from\s+\.+[\w.]*\s+import\b|import\b[^\n]*?\bfrom\s+['\"]\.{1,2}/",
    },
    "dependency_categories": {
        "data": rb"(?:from|import)\s+(?:sqlalchemy|pandas)\b|import\b[^\n]*?\bfrom\s+['\"](?:pg|sequelize)['\"]",
        "testing": rb"(?:from|import)\s+(?:pytest|unittest)\b|import\b[^\n]*?\bfrom\s+['\"](?:vitest|@jest/globals)['\"]",
    },
    "interface_shapes": {
        "functions": rb"(?:async\s+)?def\s+[^_\W]\w*\s*\(|export\s+(?:async\s+)?function\s+\w+\s*\(",
        "types": rb"class\s+[^_\W]\w*\s*[:(]|export\s+(?:class|interface)\s+\w+\b",
    },
}
SIGNALS = {
    field: {bucket: re.compile(rb"(?m)^[ \t]*(?:" + pattern + rb")")
            for bucket, pattern in patterns.items()}
    for field, patterns in SIGNALS.items()
}


class ProfileError(ValueError):
    """A fixed diagnostic; never attach filesystem or parser exceptions."""


@contextmanager
def _opened(name, flags, parent=None):
    fd = os.open(name, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _directory_flags():
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _root(path):
    # Do not normalize away symlink components or permit traversal via '..'.
    parts = path.split("/")[1:]
    if (not path.startswith("/") or not parts or len(parts) > MAX_DEPTH
            or any(not part or part in {".", ".."} or _excluded(part.lower()) for part in parts)):
        raise ProfileError(REJECTED)
    with _opened("/", _directory_flags()) as start:
        with _descend(start, parts, set()) as result:
            yield result


def _identity(info):
    return info.st_dev, info.st_ino


@contextmanager
def _descend(parent, parts, ancestors):
    ancestors.add(_identity(os.fstat(parent)))
    with _opened(parts[0], _directory_flags(), parent) as fd:
        if len(parts) == 1:
            yield fd, ancestors
        else:
            with _descend(fd, parts[1:], ancestors) as result:
                yield result


def _excluded(name):
    return (name.startswith(".") or name in EXCLUDED
            or any(marker in name for marker in GENERATED_NAMES)
            or name.endswith(("_pb2_grpc.py", "_test.go.generated")))


def _prefix(parent, name, info):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with _opened(name, flags, parent) as fd:
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or _identity(opened) != _identity(info)):
            raise ProfileError(REJECTED)
        return os.read(fd, MAX_PREFIX)


def _walk(fd, device, counts, budget, depth=0, test_dir=False, *, layout=None):
    if depth > MAX_DEPTH:
        raise ProfileError(REJECTED)
    with os.scandir(fd) as entries:
        for entry in entries:
            budget[0] -= 1
            if budget[0] < 0:
                raise ProfileError(REJECTED)
            name = entry.name.lower()
            if _excluded(name):
                continue
            info = entry.stat(follow_symlinks=False)
            if info.st_dev != device:
                continue
            if stat.S_ISDIR(info.st_mode):
                with _opened(entry.name, _directory_flags(), fd) as child:
                    if _identity(os.fstat(child)) != _identity(info):
                        raise ProfileError(REJECTED)
                    _walk(child, device, counts, budget, depth + 1,
                          test_dir or name in TEST_DIRS, layout=layout)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                language = LANGUAGES.get(os.path.splitext(name)[1])
                if language is None and name not in BUILD_FILES:
                    continue
                prefix = _prefix(fd, entry.name, info)
                if b"\0" in prefix or GENERATED_HEADER.search(prefix):
                    continue
                if language is None:
                    counts["build_pattern"]["build_metadata"] += 1
                    continue
                counts["language_mix"][language] += 1
                if layout is not None:
                    layout["nested" if depth else "root"] += 1
                if (test_dir or name.startswith("test_") or name.endswith(("_test.py", "_test.go"))
                        or ".test." in name or ".spec." in name):
                    counts["test_pattern"]["test_sources"] += 1
                if language in {"python", "javascript", "typescript"}:
                    for field, patterns in SIGNALS.items():
                        for bucket, pattern in patterns.items():
                            if pattern.search(prefix):
                                counts[field][bucket] += 1


def _local_bands(total, test_count, layout, minimum):
    test_share = GENERALIZED
    if test_count >= minimum:
        test_share = "high" if 2 * test_count >= total else (
            "medium" if 4 * test_count >= total else "low")

    source_size = GENERALIZED
    if total >= MIN_SUPPORT:
        if total < 8:
            source_size = "under_8"
        else:
            lower = 1 << (total.bit_length() - 1)
            source_size = f"{lower}_to_{2 * lower - 1}"

    root = layout["root"] >= minimum
    nested = layout["nested"] >= minimum
    source_layout = "mixed" if root and nested else (
        "root" if root else "nested" if nested else GENERALIZED)
    return {"test_share": test_share, "source_size": source_size, "source_layout": source_layout}


def _scan(fd, *, local_only=False):
    counts = {field: Counter() for field in (
        "language_mix", "build_pattern", "test_pattern", *SIGNALS,
    )}
    layout = Counter() if local_only else None
    _walk(fd, os.fstat(fd).st_dev, counts, [MAX_ENTRIES], layout=layout)
    total = sum(counts["language_mix"].values())
    # Require both absolute and proportional support independently in each root.
    minimum = max(MIN_SUPPORT, (total + 9) // 10)
    supported = {field: {bucket for bucket, count in counter.items()
                         if count >= minimum}
                 for field, counter in counts.items()}
    size = GENERALIZED if total < MIN_SUPPORT else (
        "small" if total < 30 else "medium" if total < 300 else "large")
    local = (_local_bands(total, counts["test_pattern"]["test_sources"], layout, minimum)
             if local_only else {})
    return supported, size, local


def _describe(supported, size):
    bands = {"size": size}
    for field, buckets in supported.items():
        bands[field] = (next(iter(buckets)) if len(buckets) == 1 else
                        "mixed" if buckets else GENERALIZED)
    return bands


def extract_workload(roots, *, local_only=False):
    """Return shared bands by default, or independent bands for local use only."""
    if type(roots) not in (list, tuple) or len(roots) != 2 or any(
        type(root) is not str or len(root) > MAX_INPUT for root in roots
    ):
        raise ProfileError(REJECTED)
    try:
        with _root(roots[0]) as (left, left_parents), _root(roots[1]) as (right, right_parents):
            a, b = _identity(os.fstat(left)), _identity(os.fstat(right))
            if a == b or a in right_parents or b in left_parents:
                raise ProfileError(REJECTED)
            first, first_size, first_local = _scan(left, local_only=local_only)
            second, second_size, second_local = _scan(right, local_only=local_only)
    except (OSError, ValueError, NotImplementedError, AttributeError):
        pass  # Raise outside the handler so even a traceback has no raw exception chain.
    else:
        if local_only:
            return {"schema_version": 1, "workloads": [
                {**_describe(first, first_size), **first_local},
                {**_describe(second, second_size), **second_local},
            ]}
        shared = {field: first[field] & second[field] for field in first}
        size = first_size if first_size == second_size else GENERALIZED
        return {"schema_version": 1, "workload": _describe(shared, size)}
    raise ProfileError(REJECTED)


def main():
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(USAGE)
        return 0
    if args not in ([], [LOCAL_ONLY]):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ProfileError(REJECTED)
        result = extract_workload(json.loads(raw.decode("utf-8")), local_only=bool(args))
    except (OSError, ValueError, RecursionError):
        print(REJECTED, file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
