"""Reduce redacted compaction receipts and TaskMeter usage into a trace.

The reducer never emits prompts, paths, credentials, or raw identifiers. Receipt
rows contain only opaque session/request/dispatch tokens and structural counts.
TaskMeter rows are correlated by a digest of their dispatch identifier, and
deployment names and IDs are emitted only as opaque references.

Structural message/tool matches are reported separately from measured cache
reads. A structural match never implies a cache hit, and a missing counter
remains null rather than becoming zero.
"""
from __future__ import annotations

import argparse
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Mapping
from hashlib import sha256
import json
import math
from pathlib import Path
import re

VERSION = 1
HEX64 = re.compile(r"[a-f0-9]{64}")
DISPATCH = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})")
KNOWN_KINDS = {
    "primary", "compaction", "background", "summary", "title", "generate",
    "helper", "resume", "ordinary", "next_ordinary", "last_ordinary",
    "first_resumed",
}
STAGE_ALIASES = {
    "summary": "summary", "compaction": "summary", "background": "background",
    "resume": "first_resumed", "first_resumed": "first_resumed",
    "last_ordinary": "last_ordinary", "next_ordinary": "next_ordinary",
}
STAGES = ("last_ordinary", "summary", "first_resumed", "next_ordinary")
ALIASES = {"auto", "work"}


def digest(namespace, value):
    return sha256(f"{namespace}:{value}".encode("utf-8")).hexdigest()


def dispatch_digest(value):
    """Match the local-routing plugin's redacted dispatch token."""
    return digest("dispatch", value) if isinstance(value, str) and DISPATCH.fullmatch(value) else None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _raw_key(value):
    return value if isinstance(value, str) and 0 < len(value) <= 256 else None


def _kind(value):
    return value if isinstance(value, str) and value in KNOWN_KINDS else None


def _stage(value):
    return STAGE_ALIASES.get(value) if isinstance(value, str) else None


def _deployment(value):
    """Return one opaque reference for any untrusted deployment label.

    Names and IDs can contain paths, tokens, or other private identifiers.
    Hashing the whole bounded value preserves equality and difference without
    emitting it, and null stays null. Do not hash an already-derived reference
    a second time: callers keep the value returned here.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not 0 < len(value) <= 256:
        return None
    return digest("deployment-ref", value)


def _deployment_ref(value):
    return _deployment(value)


def _counter(structure, row, key):
    if key in structure:
        return _count(structure[key])
    return _count(row.get(key))


def _tools_match(structure, row):
    value = structure["tools_match"] if "tools_match" in structure else row.get("tools_match")
    return value if type(value) is bool else None


def _receipt_dispatch(value):
    if isinstance(value, str) and HEX64.fullmatch(value):
        return value
    return dispatch_digest(value)


def _fresh_input(prompt, reads, writes, explicit=None):
    if None not in (prompt, reads, writes):
        if reads + writes > prompt:
            return None, False
        derived = prompt - reads - writes
        if explicit is not None and explicit != derived:
            return None, False
        return (derived if explicit is None else explicit), True
    if explicit is None:
        return None, None
    # The provider's explicit fresh count can stand without a complete total
    # or write bucket, but it still cannot exceed any known total component.
    if prompt is not None:
        if explicit > prompt:
            return None, False
        if reads is not None and explicit + reads > prompt:
            return None, False
        if writes is not None and explicit + writes > prompt:
            return None, False
    return explicit, None


def _normalize_receipt(row, sequence):
    event = row.get("event")
    session = _raw_key(row.get("session"))
    request_id = _raw_key(row.get("id"))
    if session is None or request_id is None:
        return None, None
    if event == "response":
        status = _count(row.get("status"))
        if status is not None and not 100 <= status <= 599:
            status = None
        return "response", {
            "session": session, "id": request_id, "sequence": sequence,
            "status": status, "latency_ms": _number(row.get("latency_ms")),
        }
    if event not in (None, "request"):
        return None, None
    structure = row.get("structure")
    if not isinstance(structure, Mapping):
        structure = {}
    raw_alias = row.get("alias")
    alias = raw_alias if isinstance(raw_alias, str) and raw_alias in ALIASES else None
    dispatch = _receipt_dispatch(row.get("dispatch"))
    kind = _kind(row.get("kind"))
    stage = _stage(row.get("stage"))
    raw_background = row.get("background")
    explicit_background = raw_background if type(raw_background) is bool else None
    if explicit_background is not None:
        background_known = True
        background = explicit_background
    elif kind == "background" or stage == "background":
        background_known = True
        background = True
    else:
        # Absence of background metadata is unknown, not a negative inference.
        background_known = False
        background = None
    raw_unused = row.get("unused")
    unused = raw_unused if type(raw_unused) is bool else None
    return "request", {
        "session": session, "id": request_id, "sequence": sequence,
        "alias": alias, "kind": kind, "stage": stage, "background": background,
        "background_known": background_known, "unused": unused,
        "dispatch": dispatch,
        "messages": _counter(structure, row, "messages"),
        "tools": _counter(structure, row, "tools"),
        "shared_messages": _counter(structure, row, "shared_messages"),
        "reference_messages": _counter(structure, row, "reference_messages"),
        "tools_match": _tools_match(structure, row),
    }


def _normalize_usage(row):
    if row.get("kind") == "classifier":
        return None, None
    attempt_id = row.get("attempt_id")
    if not isinstance(attempt_id, str) or not HEX64.fullmatch(attempt_id):
        return None, "unidentified_attempt"
    dispatch = dispatch_digest(row.get("dispatch"))
    if dispatch is None:
        return None, "unidentified_dispatch"
    raw_kind = row.get("kind")
    kind = raw_kind if isinstance(raw_kind, str) and raw_kind in KNOWN_KINDS else None
    raw_status = row.get("status")
    status = "succeeded" if raw_status == "succeeded" else (
        "failed" if raw_status == "attempt_failed" else "unknown")
    prompt = _count(row.get("prompt_tokens"))
    reads = _count(row.get("cache_read_input_tokens"))
    writes = _count(row.get("cache_write_input_tokens"))
    explicit = _count(row.get("fresh_input_tokens"))
    fresh, cache_consistent = _fresh_input(prompt, reads, writes, explicit)
    raw_unused = row.get("unused")
    unused = raw_unused if type(raw_unused) is bool else None
    normalized = {
        "attempt_id": attempt_id, "dispatch": dispatch, "kind": kind,
        "status": status, "unused": unused,
        "deployment": _deployment(row.get("deployment")),
        "deployment_id": _deployment_ref(row.get("deployment_id")),
        "prompt_tokens": prompt,
        "cache_read_input_tokens": reads,
        "cache_write_input_tokens": writes,
        "fresh_input_tokens": fresh,
        "cache_consistent": cache_consistent,
        "output_tokens": _count(row.get("output_tokens")),
        "response_time_seconds": _number(row.get("response_time_seconds")),
        "retry_index": _count(row.get("retry_index")),
        "fallback_depth": _count(row.get("fallback_depth")),
    }
    return normalized, None


def _is_compaction(request):
    return (request["kind"] in ("compaction", "summary")
            or request["stage"] in ("summary", "compaction"))


def _is_primary(request):
    return (request["kind"] in ("primary", "resume", "ordinary", "next_ordinary", "last_ordinary", "first_resumed")
            or request["stage"] in ("first_resumed", "last_ordinary", "next_ordinary"))


def _declared_stage(request):
    """Return only stage metadata, never a stage inferred from position."""
    stage = request["stage"]
    if stage in STAGES:
        return stage
    kind = request["kind"]
    if kind in ("first_resumed", "resume"):
        return "first_resumed"
    if kind in ("next_ordinary", "last_ordinary"):
        return kind
    if kind in ("summary", "compaction"):
        return "summary"
    return None


def _classify_session(requests):
    cycles = []
    active = None
    last_primary = None

    def new_cycle():
        return {"members": [], "first_resumed": False, "unknown_stage": False}

    def add(member, stage, background=None):
        active["members"].append({"request": member, "stage": stage,
                                  "background": background})

    for request in requests:
        background = request["background"]
        stage = _declared_stage(request)
        compaction = _is_compaction(request)
        primary = _is_primary(request)

        if active is None:
            if compaction:
                active = new_cycle()
                if last_primary is not None:
                    add(last_primary, "last_ordinary", background=last_primary["background"])
                add(request, "summary", background=background)
            elif stage in ("first_resumed", "next_ordinary"):
                # An explicit resumed stage still belongs to a cycle even when
                # earlier events are missing, so the gap remains visible.
                active = new_cycle()
                if last_primary is not None:
                    add(last_primary, "last_ordinary", background=last_primary["background"])
                if stage == "first_resumed":
                    add(request, "first_resumed", background=background)
                    active["first_resumed"] = True
                else:
                    add(request, "next_ordinary", background=background)
                    last_primary = request
                    cycles.append(active)
                    active = None
            elif stage == "last_ordinary" or (primary and not background):
                last_primary = request
            # Unrelated title/generate/helper calls and stray background calls
            # do not start a compaction cycle.
            continue

        if compaction:
            add(request, "summary", background=background)
        elif stage == "first_resumed":
            # A repeated explicit resumed stage is a retry of the resumed
            # request, not evidence of the next ordinary turn. Keep the
            # declared stage and leave the cycle open until an explicit
            # next_ordinary request closes it.
            add(request, "first_resumed", background=background)
            active["first_resumed"] = True
        elif stage == "next_ordinary":
            add(request, "next_ordinary", background=background)
            last_primary = request
            cycles.append(active)
            active = None
        elif stage == "last_ordinary":
            active["unknown_stage"] = True
            add(request, "unknown", background=background)
        elif primary or request["kind"] == "background":
            # Without an explicit post-compaction stage, an ordinary request
            # could be the resumed continuation or a new user turn. Structure
            # and position cannot distinguish them, so the stage stays unknown.
            active["unknown_stage"] = True
            add(request, "unknown", background=background)
        elif request["kind"] is None and request["stage"] is None:
            active["unknown_stage"] = True
            add(request, "unknown", background=background)
        # Title, generate and helper calls are unrelated to the compaction cycle.

    if active is not None:
        cycles.append(active)
    return cycles


def _usage_attempts(usage_by_dispatch, dispatch):
    return usage_by_dispatch.get(dispatch, []) if dispatch else []


def _structure(request):
    shared = request["shared_messages"]
    reference = request["reference_messages"]
    tools_match = request["tools_match"]
    prefix_match = shared == reference if shared is not None and reference is not None else None
    structure_match = (bool(prefix_match and tools_match)
                       if prefix_match is not None and tools_match is not None else None)
    return {
        "messages": request["messages"],
        "tools": request["tools"],
        "shared_messages": shared,
        "reference_messages": reference,
        "tools_match": tools_match,
        "prefix_match": prefix_match,
        "structure_match": structure_match,
    }


def _measured_cache_hit(reads):
    return None if reads is None else reads > 0


def _attempt(request, stage, usage, response, background, retried, unused=None,
             shared_response=False):
    latency = usage["response_time_seconds"] if usage else None
    latency_source = "task_meter" if latency is not None else "missing"
    # The HTTP hook measures the whole request. One request with several
    # TaskMeter attempts may include retries or client fallback, so do not copy
    # that duration onto attempts that did not report their own latency.
    if (latency is None and not shared_response
            and response is not None and response["latency_ms"] is not None):
        latency = round(response["latency_ms"] / 1000, 6)
        latency_source = "http_hook"
    if usage:
        status = usage["status"]
        failed = status == "failed"
    else:
        status = "missing" if request["dispatch"] else "unknown"
        failed = (response is not None and response["status"] is not None
                  and response["status"] >= 400)
    structure = _structure(request)
    reads = usage["cache_read_input_tokens"] if usage else None
    if unused is None and failed:
        # A failed attempt cannot have contributed to a reused cached prefix.
        unused = True
    return {
        "stage": stage,
        "stage_known": stage != "unknown",
        "request": digest("request", request["id"]),
        "attempt": digest("attempt", usage["attempt_id"]) if usage else None,
        "alias": request["alias"],
        "kind": request["kind"],
        "background": background if type(background) is bool else None,
        "http_status": response["status"] if response else None,
        "response_recorded": response is not None,
        "structure": structure,
        "structural_match": structure["structure_match"],
        "measured_cache_hit": _measured_cache_hit(reads),
        "usage": {
            "status": status,
            "deployment": usage["deployment"] if usage else None,
            "deployment_id": usage["deployment_id"] if usage else None,
            "model_changed": None,
            "prompt_tokens": usage["prompt_tokens"] if usage else None,
            "cache_read_input_tokens": reads,
            "cache_write_input_tokens": usage["cache_write_input_tokens"] if usage else None,
            "fresh_input_tokens": usage["fresh_input_tokens"] if usage else None,
            "cache_consistent": usage["cache_consistent"] if usage else None,
            "output_tokens": usage["output_tokens"] if usage else None,
            "latency_seconds": latency,
            "latency_source": latency_source,
            "retry_index": usage["retry_index"] if usage else None,
            "fallback_depth": usage["fallback_depth"] if usage else None,
        },
        "failed": failed,
        "retried": bool(retried),
        "unused": unused if type(unused) is bool else None,
        "missing_usage": usage is None,
    }


def _deployment_transition(previous, current):
    if previous is None or current is None:
        return None
    p_name, c_name = previous["deployment"], current["deployment"]
    p_id, c_id = previous["deployment_id"], current["deployment_id"]
    # Any differing known evidence is a switch, even when another field is
    # absent. Absence never proves the deployment stayed the same.
    if p_name is not None and c_name is not None and p_name != c_name:
        return True
    if p_id is not None and c_id is not None and p_id != c_id:
        return True
    if p_id is not None and c_id is not None:
        return False
    return None


def _expand_cycle(cycle, responses, usage_by_dispatch, number):
    members = cycle["members"]
    attempts = []

    for member in members:
        request = member["request"]
        stage = member["stage"]
        response = responses.get((request["session"], request["id"]))
        usage_list = _usage_attempts(usage_by_dispatch, request["dispatch"])
        background = member["background"]
        if not usage_list:
            unused = request["unused"]
            attempt = _attempt(request, stage, None, response, background, False,
                               unused=unused)
            attempts.append(attempt)
            continue
        multiple = len(usage_list) > 1
        for usage in usage_list:
            retried = bool(
                multiple or (usage["retry_index"] or 0) > 0
                or (usage["fallback_depth"] or 0) > 0
            )
            unused = usage["unused"]
            if unused is None:
                unused = request["unused"]
            if unused is None and usage["status"] == "failed":
                # A failed summary attempt cannot have been reused, so its
                # unused marker is proven rather than inferred.
                unused = True
            attempts.append(_attempt(request, stage, usage, response, background,
                                     retried, unused=unused, shared_response=multiple))

    for index, attempt in enumerate(attempts):
        if not attempt["failed"]:
            continue
        later = next((other for other in attempts[index + 1:]
                      if other["stage"] == attempt["stage"]), None)
        if later is not None:
            attempt["retried"] = True
            later["retried"] = True

    previous = None
    for attempt in attempts:
        # Compare only the opaque deployment references so raw identifiers
        # never enter the trace. A missing observation breaks the comparison
        # chain rather than implying the same deployment held across the gap.
        current = {
            "deployment": attempt["usage"]["deployment"],
            "deployment_id": attempt["usage"]["deployment_id"],
        }
        changed = _deployment_transition(previous, current)
        if changed is not None:
            attempt["usage"]["model_changed"] = changed
        previous = current if (
            current["deployment"] is not None or current["deployment_id"] is not None
        ) else None

    deployments = sorted({
        attempt["usage"]["deployment"] for attempt in attempts
        if attempt["usage"]["deployment"] is not None
    })
    deployment_ids = sorted({
        attempt["usage"]["deployment_id"] for attempt in attempts
        if attempt["usage"]["deployment_id"] is not None
    })
    transitions = [attempt["usage"]["model_changed"] for attempt in attempts
                   if attempt["usage"]["model_changed"] is not None]
    if any(changed is True for changed in transitions) or len(deployments) > 1 or len(deployment_ids) > 1:
        model_switched = True
    elif (len(attempts) >= 2
          and all(attempt["usage"]["deployment_id"] is not None for attempt in attempts)
          and len(deployment_ids) == 1):
        model_switched = False
    else:
        model_switched = None

    stages_present = {attempt["stage"] for attempt in attempts}
    missing = [stage for stage in STAGES if stage not in stages_present]
    if cycle["unknown_stage"] or "unknown" in stages_present:
        missing.append("stage_metadata")

    by_request = defaultdict(list)
    for attempt in attempts:
        by_request[attempt["request"]].append(attempt)
    recovered = True
    for group in by_request.values():
        if any(attempt["usage"]["status"] == "succeeded" for attempt in group):
            continue
        if not any(attempt["failed"] for attempt in group):
            continue
        position = attempts.index(group[-1])
        if not any(later["stage"] == group[-1]["stage"] and later["usage"]["status"] == "succeeded"
                   for later in attempts[position + 1:]):
            recovered = False

    missing_response = any(
        not attempt["response_recorded"] or attempt["http_status"] is None
        for attempt in attempts
    )
    reasons = []
    if missing:
        reasons.append("missing_stages")
    if missing_response:
        reasons.append("missing_response")
    if any(attempt["usage"]["status"] == "unknown" for attempt in attempts):
        reasons.append("unknown_usage")
    if any(attempt["missing_usage"] for attempt in attempts):
        reasons.append("missing_usage")
    if any(attempt["usage"]["cache_consistent"] is False for attempt in attempts):
        reasons.append("inconsistent_cache")
    if not recovered:
        reasons.append("unrecovered_failure")

    unused_summaries = [
        index for index, attempt in enumerate(attempts)
        if attempt["stage"] == "summary" and attempt["unused"] is True
    ]
    summary_attempts = [attempt for attempt in attempts if attempt["stage"] == "summary"]
    if not summary_attempts:
        # No observed summary cannot prove that no summary was unused.
        unused_summary_marker = None
    elif any(attempt["unused"] is True for attempt in summary_attempts):
        unused_summary_marker = True
    elif any(attempt["unused"] is None for attempt in summary_attempts):
        unused_summary_marker = None
    else:
        unused_summary_marker = False
    background_values = [attempt["background"] for attempt in attempts]
    if any(value is True for value in background_values):
        background_marker = True
    elif any(value is None for value in background_values):
        background_marker = None
    else:
        background_marker = False
    failed_attempts = [
        index for index, attempt in enumerate(attempts) if attempt["failed"]
    ]
    retried_attempts = [
        index for index, attempt in enumerate(attempts) if attempt["retried"]
    ]
    return {
        "cycle": number,
        "attempts": attempts,
        "attempt_count": len(attempts),
        "request_count": len({attempt["request"] for attempt in attempts}),
        "aliases": sorted({attempt["alias"] for attempt in attempts if attempt["alias"] is not None}),
        "deployments": deployments,
        "deployment_ids": deployment_ids,
        "model_switch_detected": model_switched,
        "missing_stages": missing,
        "complete": not reasons,
        "incomplete_reasons": reasons,
        "markers": {
            "background": background_marker,
            "background_attempts": [
                index for index, attempt in enumerate(attempts) if attempt["background"]
            ],
            "unused_summary": unused_summary_marker,
            "unused_summaries": unused_summaries,
            "summary_attempts": len(summary_attempts),
            "failed": any(attempt["failed"] for attempt in attempts),
            "failed_attempts": failed_attempts,
            "retried": any(attempt["retried"] for attempt in attempts),
            "retried_attempts": retried_attempts,
            "missing_stages": list(missing),
            "missing_usage": any(attempt["missing_usage"] for attempt in attempts),
            "missing_response": missing_response,
        },
    }


def trace(receipts, usage):
    problems = Counter()
    duplicates = 0
    requests = OrderedDict()
    responses = OrderedDict()
    session_order = []

    for sequence, row in enumerate(receipts):
        if not isinstance(row, Mapping):
            problems["invalid_receipt"] += 1
            continue
        kind, normalized = _normalize_receipt(row, sequence)
        if kind is None:
            problems["invalid_receipt"] += 1
            continue
        table = requests if kind == "request" else responses
        key = (normalized["session"], normalized["id"])
        if kind == "request" and normalized["session"] not in session_order:
            session_order.append(normalized["session"])
        if key in table:
            comparable = {name: value for name, value in normalized.items() if name != "sequence"}
            existing = {name: value for name, value in table[key].items() if name != "sequence"}
            if comparable == existing:
                duplicates += 1
            else:
                problems["conflicting_receipt"] += 1
            continue
        table[key] = normalized

    attempts_by_id = OrderedDict()
    for sequence, row in enumerate(usage):
        if not isinstance(row, Mapping):
            problems["invalid_usage"] += 1
            continue
        normalized, problem = _normalize_usage(row)
        if problem:
            problems[problem] += 1
            continue
        if normalized is None:
            continue
        attempt_id = normalized["attempt_id"]
        if attempt_id in attempts_by_id:
            existing = attempts_by_id[attempt_id]
            if existing["normalized"] == normalized:
                duplicates += 1
            else:
                problems["conflicting_attempt"] += 1
            continue
        attempts_by_id[attempt_id] = {"order": sequence, "normalized": normalized}

    usage_by_dispatch = defaultdict(list)
    for entry in attempts_by_id.values():
        normalized = entry["normalized"]
        usage_by_dispatch[normalized["dispatch"]].append((entry["order"], normalized))
    for rows in usage_by_dispatch.values():
        rows.sort(key=lambda item: item[0])
        rows[:] = [normalized for _, normalized in rows]

    known_dispatches = {request["dispatch"] for request in requests.values() if request["dispatch"]}
    for dispatch, rows in usage_by_dispatch.items():
        if dispatch not in known_dispatches:
            problems["unmatched_attempt"] += len(rows)

    dispatch_owners = {}
    for key, request in requests.items():
        dispatch = request["dispatch"]
        if dispatch is None:
            continue
        if dispatch in dispatch_owners and dispatch_owners[dispatch] != key:
            problems["conflicting_dispatch"] += 1
        else:
            dispatch_owners[dispatch] = key

    for key in responses:
        if key not in requests:
            problems["orphan_response"] += 1

    request_by_session = defaultdict(list)
    for request in requests.values():
        request_by_session[request["session"]].append(request)
    for rows in request_by_session.values():
        rows.sort(key=lambda row: row["sequence"])

    sessions = []
    all_cycles = []
    all_attempts = []
    for session in session_order:
        cycles = _classify_session(request_by_session[session])
        response_index = {
            key: value for key, value in responses.items() if key[0] == session
        }
        expanded = [
            _expand_cycle(cycle, response_index, usage_by_dispatch, index)
            for index, cycle in enumerate(cycles, 1)
        ]
        all_cycles.extend(expanded)
        for cycle in expanded:
            all_attempts.extend(cycle["attempts"])
        sessions.append({
            "session": digest("session", session),
            "cycles": expanded,
            "attempt_count": sum(cycle["attempt_count"] for cycle in expanded),
        })

    complete = bool(all_cycles) and not problems and all(cycle["complete"] for cycle in all_cycles)
    return {
        "version": VERSION,
        "redacted": True,
        "complete": complete,
        "sessions": sessions,
        "session_count": len(sessions),
        "cycle_count": len(all_cycles),
        "request_count": len(requests),
        "attempt_count": len(all_attempts),
        "usage_record_count": sum(1 for attempt in all_attempts if not attempt["missing_usage"]),
        "missing_usage_count": sum(1 for attempt in all_attempts if attempt["missing_usage"]),
        "duplicates": duplicates,
        "problems": dict(problems),
    }


def rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("Expected JSON objects")
            yield row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", type=Path)
    parser.add_argument("usage", type=Path)
    args = parser.parse_args(argv)
    try:
        report = trace(rows(args.receipts), rows(args.usage))
    except (OSError, ValueError, TypeError, OverflowError):
        parser.error("Cannot read compaction evidence as JSONL objects")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
