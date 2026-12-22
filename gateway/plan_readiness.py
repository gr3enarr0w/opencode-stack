"""Pure readiness checks for planner assignments; no I/O, dispatch, or routing."""
from collections.abc import Collection, Mapping

_FIELDS = frozenset(("id", "reads", "writes", "depends_on"))

def _path(path):
    if not isinstance(path, str) or not path or path.startswith(("/", "~")) or "\\" in path or "\x00" in path:
        raise ValueError("invalid path")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts) or (len(parts[0]) > 1 and parts[0][1] == ":"):
        raise ValueError("non-canonical path")

def _ids(value, label):
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Collection):
        raise ValueError("invalid collection for " + label)
    result = set()
    for ident in value:
        if not isinstance(ident, str) or not ident or ident in result:
            raise ValueError("invalid or duplicate ID in " + label)
        result.add(ident)
    return result

def _conflicts(reads, writes, other_reads, other_writes):
    return bool(writes & (other_reads | other_writes) or reads & other_writes)

def _parse(plan, approved):
    if not isinstance(approved, (set, frozenset)):
        raise ValueError("approved must be a set of paths")
    for path in approved:
        _path(path)
    if not isinstance(plan, list):
        raise ValueError("plan must be a list")
    parsed = {}
    for entry in plan:
        if not isinstance(entry, dict) or set(entry) != _FIELDS:
            raise ValueError("malformed plan entry")
        ident = entry["id"]
        if not isinstance(ident, str) or not ident or ident in parsed:
            raise ValueError("invalid or duplicate assignment ID")
        for field in ("reads", "writes"):
            if not isinstance(entry[field], list):
                raise ValueError("plan resources must be lists")
            for path in entry[field]:
                _path(path)
                if path not in approved:
                    raise ValueError("plan path is outside approved scope")
        depends = entry["depends_on"]
        if not isinstance(depends, list) or any(not isinstance(dep, str) or not dep for dep in depends):
            raise ValueError("invalid dependency list")
        parsed[ident] = (frozenset(p.casefold() for p in entry["reads"]),
                         frozenset(p.casefold() for p in entry["writes"]), tuple(depends))
    return parsed

def _check_graph(parsed, accepted):
    indegree, dependents = {}, {ident: [] for ident in parsed}
    for ident, (_, _, depends) in parsed.items():
        if any(dep not in parsed and dep not in accepted for dep in depends):
            raise ValueError("unknown dependency")
        plan_deps = {dep for dep in depends if dep in parsed}
        indegree[ident] = len(plan_deps)
        for dep in plan_deps:
            dependents[dep].append(ident)
    queue, seen = [i for i in parsed if not indegree[i]], 0
    while seen < len(queue):
        for nxt in dependents[queue[seen]]:
            indegree[nxt] -= 1
            if not indegree[nxt]:
                queue.append(nxt)
        seen += 1
    if seen != len(parsed):
        raise ValueError("dependency cycle")

def _check_state(parsed, accepted, running):
    if accepted & running:
        raise ValueError("accepted and running assignments overlap")
    if not running <= parsed.keys():
        raise ValueError("running assignment resources are unknown")
    held = (set(), set())
    for ident, (reads, writes, depends) in parsed.items():
        if ident not in accepted and ident not in running:
            continue
        if any(dep not in accepted for dep in depends):
            raise ValueError("inconsistent accepted/running assignment state")
        if ident in running:
            if _conflicts(reads, writes, *held):
                raise ValueError("running assignments conflict")
            held[0].update(reads)
            held[1].update(writes)
    return held

def ready_assignments(plan, approved, accepted=(), running=()):
    """Return ready assignment IDs in plan order; conflicts serialize in plan order."""
    parsed = _parse(plan, approved)
    accepted_ids = _ids(accepted, "accepted")
    running_ids = _ids(running, "running")
    _check_graph(parsed, accepted_ids)
    held = _check_state(parsed, accepted_ids, running_ids)
    picked, result = (set(), set()), []
    for ident, (reads, writes, depends) in parsed.items():
        if ident in accepted_ids or ident in running_ids:
            continue
        if any(dep not in accepted_ids for dep in depends):
            continue
        if _conflicts(reads, writes, *held) or _conflicts(reads, writes, *picked):
            continue
        result.append(ident)
        picked[0].update(reads)
        picked[1].update(writes)
    return tuple(result)
