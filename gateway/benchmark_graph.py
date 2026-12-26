"""Record provenance for already-produced opaque upstream RPG-Encoder graph bytes.

Upstream Microsoft RPG-Encoder and ZeroRepo execution is pending. This adapter
does not run upstream code, encode sources, parse the graph, or assume any
undocumented upstream schema; it only records a pinned source revision, the
opaque graph digest, and an explicit translation ledger locally.
"""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
import re
import stat
import sys

try:
    from benchmark_outbound import OutboundError, reject_credentials
except ModuleNotFoundError:
    from .benchmark_outbound import OutboundError, reject_credentials

MAX_REQUEST_BYTES = 65_536
MAX_PATH_CHARS = 4096
MAX_DEPTH = 32
MAX_GRAPH_BYTES = 16 * 1024 * 1024
MAX_LEDGER_ENTRIES = 1024
MAX_FIELD_CHARS = 120
MAX_TEXT_CHARS = 240
PROVENANCE_NAME = "graph-provenance.json"
PROVENANCE_TEMP = ".graph-provenance.json.tmp"
SCHEMA_VERSION = 1
UPSTREAM_PROJECT = "microsoft/RPG-ZeroRepo"
UPSTREAM_COMPONENT = "RPG-Encoder"
UPSTREAM_SOURCE = "https://github.com/microsoft/RPG-ZeroRepo"
UPSTREAM_EXECUTION = "pending"
USAGE = "usage: benchmark_graph.py < provenance-request.json"
SAVED = "saved: upstream graph provenance"
REJECTED_JSON = "unreadable or invalid JSON"
INVALID_REQUEST = "invalid request"
GRAPH_REASON = "graph unavailable"
OUTPUT_REASON = "output unavailable"
DIGEST_REASON = "graph digest mismatch"
INCOMPLETE = "incomplete evidence"
CREDENTIAL = "credential detected"
UNPINNED = "unpinned upstream source"
REVISION = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
DIGEST = re.compile(r"[0-9a-f]{64}")
REQUEST_FIELDS = frozenset({
    "graph", "output", "source", "revision", "graph_sha256", "translation",
})
LEDGER_FIELDS = frozenset({"applied", "transformed_fields", "dropped_edges"})
FIELD_ENTRY = frozenset({"field", "transformation"})
EDGE_ENTRY = frozenset({"relationship", "reason"})


class GraphError(ValueError):
    """A fixed rejection; input paths, names, values, and parser text are never included."""


def require(condition, reason):
    if not condition:
        raise GraphError(reason)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate JSON field")
        obj[key] = value
    return obj


def reject_constant(_value):
    raise GraphError("non-finite JSON number")


def _directory_flags():
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _opened(name, flags, parent=None, mode=0o600):
    fd = os.open(name, flags, mode, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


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


@contextmanager
def _open_directory(parts, reason):
    try:
        with _opened("/", _directory_flags()) as start:
            with _descend(start, parts, set()) as result:
                yield result
    except GraphError:
        raise
    except (OSError, ValueError, NotImplementedError, AttributeError):
        raise GraphError(reason) from None


def _path_parts(value, reason):
    require(type(value) is str and 0 < len(value) <= MAX_PATH_CHARS
            and "\0" not in value and value.startswith("/"), reason)
    parts = value.split("/")[1:]
    require(parts and len(parts) <= MAX_DEPTH
            and all(part and part not in {".", ".."} for part in parts), reason)
    return parts


def _read_regular(parent, name):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with _opened(name, flags, parent) as fd:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise GraphError(GRAPH_REASON)
        chunks = []
        remaining = MAX_GRAPH_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    if len(data) > MAX_GRAPH_BYTES:
        raise GraphError(GRAPH_REASON)
    return data, _identity(opened)


def _read_graph(parts):
    try:
        if len(parts) == 1:
            with _opened("/", _directory_flags()) as parent:
                return _read_regular(parent, parts[0])
        with _open_directory(parts[:-1], GRAPH_REASON) as (parent, _ancestors):
            return _read_regular(parent, parts[-1])
    except GraphError:
        raise
    except (OSError, ValueError, NotImplementedError, AttributeError):
        raise GraphError(GRAPH_REASON) from None


def _valid_text(value, limit):
    return (type(value) is str and 0 < len(value) <= limit
            and value == value.strip()
            and all(ord(char) >= 0x20 and ord(char) != 0x7F for char in value))


def _validate_ledger(ledger):
    require(type(ledger) is dict and set(ledger) == LEDGER_FIELDS,
            INVALID_REQUEST)
    applied = ledger["applied"]
    fields = ledger["transformed_fields"]
    edges = ledger["dropped_edges"]
    require(type(applied) is bool, INVALID_REQUEST)
    require(type(fields) is list and type(edges) is list, INVALID_REQUEST)
    require(len(fields) <= MAX_LEDGER_ENTRIES
            and len(edges) <= MAX_LEDGER_ENTRIES, INCOMPLETE)

    normalized_fields = []
    seen_fields = set()
    for item in fields:
        require(type(item) is dict and set(item) == FIELD_ENTRY, INCOMPLETE)
        name, transformation = item["field"], item["transformation"]
        require(_valid_text(name, MAX_FIELD_CHARS)
                and _valid_text(transformation, MAX_TEXT_CHARS), INCOMPLETE)
        require(name not in seen_fields, INCOMPLETE)
        seen_fields.add(name)
        normalized_fields.append({"field": name, "transformation": transformation})

    normalized_edges = []
    seen_edges = set()
    for item in edges:
        require(type(item) is dict and set(item) == EDGE_ENTRY, INCOMPLETE)
        relationship, reason = item["relationship"], item["reason"]
        require(_valid_text(relationship, MAX_TEXT_CHARS)
                and _valid_text(reason, MAX_TEXT_CHARS), INCOMPLETE)
        require(relationship not in seen_edges, INCOMPLETE)
        seen_edges.add(relationship)
        normalized_edges.append({"relationship": relationship, "reason": reason})

    populated = bool(normalized_fields or normalized_edges)
    require(applied == populated, INCOMPLETE)
    return {
        "applied": applied,
        "transformed_fields": normalized_fields,
        "dropped_edges": normalized_edges,
    }


def _reject_credentials(source, revision, translation):
    try:
        reject_credentials({
            "source": source,
            "revision": revision,
            "translation": translation,
        })
    except OutboundError:
        raise GraphError(CREDENTIAL) from None


def _cleanup(output_fd):
    try:
        os.unlink(PROVENANCE_TEMP, dir_fd=output_fd)
    except OSError:
        pass


def _write_record(output_fd, payload, graph_id):
    try:
        existing = os.stat(PROVENANCE_NAME, dir_fd=output_fd, follow_symlinks=False)
    except FileNotFoundError:
        existing = None
    except OSError:
        raise GraphError(OUTPUT_REASON) from None
    if existing is not None and (
            not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1
            or _identity(existing) == graph_id):
        raise GraphError(OUTPUT_REASON)
    created = False
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with _opened(PROVENANCE_TEMP, flags, output_fd) as fd:
            created = True
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
            os.fsync(fd)
        os.replace(PROVENANCE_TEMP, PROVENANCE_NAME,
                   src_dir_fd=output_fd, dst_dir_fd=output_fd)
        created = False
    except GraphError:
        if created:
            _cleanup(output_fd)
        raise
    except OSError:
        if created:
            _cleanup(output_fd)
        raise GraphError(OUTPUT_REASON) from None


def record_provenance(graph, output, source, revision, expected_digest, ledger):
    """Record provenance for one already-produced opaque upstream graph."""
    graph_parts = _path_parts(graph, INVALID_REQUEST)
    output_parts = _path_parts(output, INVALID_REQUEST)
    data, graph_id = _read_graph(graph_parts)
    require(len(data) > 0, INCOMPLETE)
    actual_digest = sha256(data).hexdigest()
    require(actual_digest == expected_digest, DIGEST_REASON)
    record = {
        "schema_version": SCHEMA_VERSION,
        "upstream_execution": UPSTREAM_EXECUTION,
        "outbound_payload": False,
        "upstream": {
            "project": UPSTREAM_PROJECT,
            "component": UPSTREAM_COMPONENT,
            "source": source,
            "revision": revision,
        },
        "graph": {
            "format": "opaque",
            "sha256": actual_digest,
            "bytes": len(data),
        },
        "translation_ledger": ledger,
    }
    payload = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with _open_directory(output_parts, OUTPUT_REASON) as (output_fd, _ancestors):
        _write_record(output_fd, payload, graph_id)
    return record


def save_request(request):
    require(type(request) is dict and set(request) == REQUEST_FIELDS,
            INVALID_REQUEST)
    _reject_credentials(request["source"], request["revision"],
                        request["translation"])
    source = request["source"]
    revision = request["revision"]
    require(type(source) is str and source == UPSTREAM_SOURCE, UNPINNED)
    require(type(revision) is str and REVISION.fullmatch(revision), UNPINNED)
    expected_digest = request["graph_sha256"]
    require(type(expected_digest) is str and DIGEST.fullmatch(expected_digest),
            INVALID_REQUEST)
    ledger = _validate_ledger(request["translation"])
    return record_provenance(request["graph"], request["output"], source, revision,
                             expected_digest, ledger)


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
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        require(len(raw) <= MAX_REQUEST_BYTES, "request exceeds size limit")
        request = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                             parse_constant=reject_constant)
        save_request(request)
    except GraphError as error:
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError):
        print(f"rejected: {REJECTED_JSON}", file=sys.stderr)
        return 1
    print(SAVED)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
