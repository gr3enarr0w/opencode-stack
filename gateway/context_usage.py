#!/usr/bin/env python3
"""Local-first context, capacity, compaction, usage, recap and sampling diagnostics.

This module never calls a model provider, never triggers compaction, and never
changes OpenCode or gateway configuration. It reads supplied config, receipt,
ledger, session-message and sprint data and emits JSON-friendly reports.

Unknown values stay ``None`` (serialized as JSON ``null``), never zero. Provider-
confirmed billed cost stays separate from gateway-recorded cost, list price and
explicit estimates. Identifiers in reports are opaque references. Dispatch
decisions are advisory: they do not enforce a budget or perform a dispatch.
"""
from __future__ import annotations

import argparse
from collections import OrderedDict
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from pathlib import Path
import re
import sys

VERSION = 1

TOKEN_FIELDS = (
    "prompt_tokens",
    "fresh_input_tokens",
    "cache_read_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_tokens",
)
COST_FIELDS = (
    "recorded_cost_usd",
    "billed_usd",
    "list_cost_usd",
    "allowance_usd",
    "estimated_cost_usd",
)
SAMPLING_FIELDS = (
    "reasoning_effort",
    "thinking",
    "temperature",
    "top_p",
    "top_k",
    "max_tokens",
    "max_completion_tokens",
    "seed",
)
OUTPUT_CAP_FIELDS = ("max_completion_tokens", "max_tokens")
CONFIG_ONLY_VARIANT_FIELDS = frozenset({"allowed_openai_params"})
AUDITED_BODY_FIELDS = SAMPLING_FIELDS + tuple(sorted(CONFIG_ONLY_VARIANT_FIELDS))

_CHECKPOINT_START = "<!-- OpenCode native checkpoint -->"
_CHECKPOINT_END = "<!-- End OpenCode native checkpoint -->"
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_CHECKBOX = re.compile(r"^\[( |x|X)\]\s*(.*)$")
_PENDING_LINE = re.compile(
    r"^(?:pending\s+decision|decision\s+pending|unresolved\s+decision|open\s+question)"
    r"\s*[:\-]\s*(.+)$",
    re.I,
)
_BLOCKED_LINE = re.compile(r"^(?:blocked|blocker|open\s+issue)\s*[:\-]\s*(.+)$", re.I)
_NEXT_LINE = re.compile(
    r"^(?:next\s+move|next\s+step|next\s+action|active\s+work|in\s+progress|todo)"
    r"\s*[:\-]\s*(.+)$",
    re.I,
)
_SAFE_LABEL = re.compile(r"[A-Za-z0-9_.:/@+=-]{1,160}")


def reference(namespace, value):
    """Return a stable opaque reference for a non-empty identifier."""
    if not isinstance(namespace, str) or not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(f"{namespace}:{value}".encode("utf-8")).hexdigest()


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _positive_int(value):
    return value if type(value) is int and value > 0 else None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _decimal(value):
    if isinstance(value, Decimal):
        return value
    if _number(value) is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def _money(value):
    return None if value is None else float(value)


def _safe_text(value, limit=200):
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).strip()
    return text[:limit] if text else None


def _safe_label(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if _SAFE_LABEL.fullmatch(value) else None


def _first_valid(*values):
    return next((value for value in values if value is not None), None)


def parse_model_ref(value):
    """Split ``provider/model#variant`` without guessing missing parts."""
    if not isinstance(value, str):
        return {"reference": None, "provider": None, "model": None, "variant": None}
    text = value.strip()
    variant = None
    if "#" in text:
        text, raw_variant = text.split("#", 1)
        variant = raw_variant.strip() or None
    provider = model = None
    if "/" in text:
        provider, model = text.split("/", 1)
        provider = provider.strip() or None
        model = model.strip() or None
    elif text:
        model = text
    return {
        "reference": (provider + "/" + model + ("#" + variant if variant else ""))
        if provider and model else None,
        "provider": provider,
        "model": model,
        "variant": variant,
    }


def _provider_models(config):
    providers = _mapping(config.get("providers")) or _mapping(config.get("provider"))
    return providers if isinstance(providers, Mapping) else {}


def _model_entry(config, provider, alias):
    providers = _provider_models(config)
    provider_cfg = _mapping(providers.get(provider))
    models = _mapping(provider_cfg.get("models"))
    entry = models.get(alias)
    return entry if isinstance(entry, Mapping) else None


def _variant_bodies(model_cfg):
    """Return configured variant id -> body mapping for list or legacy shapes."""
    if not isinstance(model_cfg, Mapping):
        return {}
    raw = model_cfg.get("variants")
    result = OrderedDict()
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            variant_id = item.get("id")
            if not isinstance(variant_id, str) or not variant_id:
                continue
            body = item.get("body", item.get("request"))
            if isinstance(body, Mapping):
                result[variant_id] = dict(body)
            else:
                result[variant_id] = {}
    elif isinstance(raw, Mapping):
        for variant_id, body in raw.items():
            if isinstance(variant_id, str) and isinstance(body, Mapping):
                result[variant_id] = dict(body)
    return result


def _effective_sampling(agent_cfg, entry, variant, variant_supported):
    """Resolve configured sampling fields without inventing unconfigured ones."""
    merged = {}
    agent_body = _mapping(agent_cfg.get("body"))
    if agent_body:
        merged.update(agent_body)
    if entry is not None and variant is not None and variant_supported:
        body = _variant_bodies(entry).get(variant)
        if isinstance(body, Mapping):
            merged.update(body)
    result = {
        key: value for key, value in merged.items()
        if key not in CONFIG_ONLY_VARIANT_FIELDS
    }
    return result or None


def compaction_config(config):
    comp = _mapping(_mapping(config).get("compaction"))
    keep = comp.get("keep")
    keep_tokens = None
    if isinstance(keep, Mapping):
        keep_tokens = _positive_int(keep.get("tokens"))
    elif _positive_int(keep) is not None:
        keep_tokens = _positive_int(keep)
    return {
        "auto": comp.get("auto") if type(comp.get("auto")) is bool else None,
        "buffer": comp.get("buffer") if isinstance(comp.get("buffer"), str) else None,
        "keep_tokens": keep_tokens,
        "prune": comp.get("prune") if type(comp.get("prune")) is bool else None,
    }


def capacity_status(config, *, agent=None, model=None, used_tokens=None):
    """Report effective agent/model capacity from an OpenCode config.

    Missing limits, missing model entries and missing usage stay null. Explicit
    ``#variant`` names are resolved against the model's configured variant list.
    """
    config = _mapping(config)
    agents = _mapping(config.get("agents"))
    default_agent = config.get("default_agent") if isinstance(config.get("default_agent"), str) else None
    active_agent = agent.strip() if isinstance(agent, str) and agent.strip() else default_agent
    agent_cfg = _mapping(agents.get(active_agent)) if active_agent else {}
    agent_configured = bool(active_agent and active_agent in agents and isinstance(agents.get(active_agent), Mapping))

    explicit_model = model.strip() if isinstance(model, str) and model.strip() else None
    agent_model = agent_cfg.get("model") if isinstance(agent_cfg.get("model"), str) and agent_cfg.get("model").strip() else None
    config_model = config.get("model") if isinstance(config.get("model"), str) and config.get("model").strip() else None
    model_ref = explicit_model or agent_model or config_model
    parsed = parse_model_ref(model_ref)
    provider, alias, variant = parsed["provider"], parsed["model"], parsed["variant"]
    if variant is None:
        agent_variant = agent_cfg.get("variant") or agent_cfg.get("model_variant")
        if isinstance(agent_variant, str) and agent_variant.strip():
            variant = agent_variant.strip()

    entry = _model_entry(config, provider, alias) if provider and alias else None
    limit_cfg = _mapping(entry.get("limit")) if entry else {}
    limits = {
        "context": _positive_int(limit_cfg.get("context")),
        "input": _positive_int(limit_cfg.get("input")),
        "output": _positive_int(limit_cfg.get("output")),
    }

    variant_supported = None
    variant_body = None
    if variant is not None:
        if entry is not None:
            bodies = _variant_bodies(entry)
            variant_supported = variant in bodies
            variant_body = bodies.get(variant) if variant_supported else None
        else:
            variant_supported = False

    used = _count(used_tokens)
    context_limit = limits["context"]
    remaining = max(context_limit - used, 0) if context_limit is not None and used is not None else None
    over_limit = max(used - context_limit, 0) if context_limit is not None and used is not None else None
    percent = (used * 100.0 / context_limit) if context_limit and used is not None else None

    missing = []
    if entry is None:
        missing.append("model_config")
    for field, value in limits.items():
        if value is None:
            missing.append(f"{field}_limit")
    if used is None:
        missing.append("used_tokens")
    if variant is not None and variant_supported is False:
        missing.append("variant")

    return {
        "version": VERSION,
        "source": "opencode-config",
        "active_agent": active_agent,
        "agent_configured": agent_configured,
        "agent_model_override": bool(not explicit_model and agent_model is not None),
        "model_ref": model_ref,
        "provider": provider,
        "model": alias,
        "model_configured": entry is not None,
        "variant": variant,
        "variant_supported": variant_supported,
        "variant_body": variant_body,
        "effective_sampling": _effective_sampling(
            agent_cfg, entry, variant, variant_supported),
        "limits": limits,
        "used_tokens": used,
        "remaining_tokens": remaining,
        "over_limit_tokens": over_limit,
        "usage_percent": percent,
        "compaction_config": compaction_config(config),
        "missing": missing,
    }


def _normalize_native_tokens(tokens):
    if not isinstance(tokens, Mapping):
        return None
    cache = _mapping(tokens.get("cache"))
    prompt = _first_valid(_count(tokens.get("prompt_tokens")), _count(tokens.get("input")))
    output = _first_valid(_count(tokens.get("output_tokens")), _count(tokens.get("output")))
    cache_read = _first_valid(
        _count(tokens.get("cache_read_input_tokens")),
        _count(tokens.get("cache_read")),
        _count(cache.get("read")),
    )
    cache_write = _first_valid(
        _count(tokens.get("cache_write_input_tokens")),
        _count(tokens.get("cache_write")),
        _count(cache.get("write")),
    )
    reasoning = _first_valid(_count(tokens.get("reasoning_tokens")), _count(tokens.get("reasoning")))
    fresh = _count(tokens.get("fresh_input_tokens"))
    if all(value is None for value in (prompt, output, cache_read, cache_write, reasoning, fresh)):
        return None
    return {
        "prompt_tokens": prompt,
        "fresh_input_tokens": fresh,
        "cache_read_input_tokens": cache_read,
        "cache_write_input_tokens": cache_write,
        "output_tokens": output,
        "reasoning_tokens": reasoning,
    }


def token_usage_from_events(events):
    """Extract the latest native JSON event usage object, keeping absent fields null."""
    if events is None or isinstance(events, (str, bytes, Mapping)):
        return None
    latest = None
    for event in events:
        if not isinstance(event, Mapping):
            continue
        tokens = None
        part = event.get("part")
        if isinstance(part, Mapping) and isinstance(part.get("tokens"), Mapping):
            tokens = part.get("tokens")
        elif event.get("type") == "step_finish" and isinstance(event.get("tokens"), Mapping):
            tokens = event.get("tokens")
        elif _normalize_native_tokens(event.get("tokens")) is not None:
            tokens = event.get("tokens")
        normalized = _normalize_native_tokens(tokens)
        if normalized is not None:
            latest = normalized
    return latest


def token_usage_from_messages(messages):
    """Find the last recognizable native token object in session-message data."""
    latest = None

    def walk(value, depth=0):
        nonlocal latest
        if depth > 8:
            return
        if isinstance(value, Mapping):
            if "tokens" in value:
                normalized = _normalize_native_tokens(value.get("tokens"))
                if normalized is not None:
                    latest = normalized
            if all(key in value for key in ("input", "output")):
                normalized = _normalize_native_tokens(value)
                if normalized is not None:
                    latest = normalized
            for child in value.values():
                walk(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                walk(child, depth + 1)

    walk(messages)
    return latest


def latest_compaction(receipts, session=None):
    """Find the latest redacted compaction/summary request receipt."""
    session_values = set()
    if isinstance(session, str) and session:
        session_values.add(session)
        session_values.add(reference("session", session))
    requests = []
    responses = {}
    count = 0
    for index, row in enumerate(receipts or ()):
        if not isinstance(row, Mapping):
            continue
        event = row.get("event")
        if event == "response":
            key = (row.get("session"), row.get("id"))
            response = {
                "status": _count(row.get("status")) if isinstance(row.get("status"), int) and 100 <= row.get("status", 0) <= 599 else None,
                "latency_ms": _number(row.get("latency_ms")),
            }
            responses[key] = response
            continue
        if event not in (None, "request", "compaction"):
            continue
        row_session = row.get("session")
        if session_values and row_session not in session_values:
            continue
        kind = row.get("kind")
        stage = row.get("stage")
        is_summary = event == "compaction" or kind in ("compaction", "summary") or stage in ("summary", "compaction")
        if not is_summary:
            continue
        count += 1
        requests.append((index, row))
    if not requests:
        return {"observed": False, "latest": None, "summary_request_count": 0,
                "session_filtered": bool(session_values)}
    _, row = requests[-1]
    key = (row.get("session"), row.get("id"))
    response = responses.get(key, {})
    latest = {
        "event": _safe_label(row.get("event")) or "request",
        "kind": _safe_label(row.get("kind")) if row.get("kind") in ("compaction", "summary") else None,
        "stage": _safe_label(row.get("stage")) if row.get("stage") in ("summary", "compaction") else None,
        "alias": row.get("alias") if row.get("alias") in ("auto", "work") else None,
        "background": row.get("background") if type(row.get("background")) is bool else None,
        "session_ref": reference("session-ref", row.get("session")) if isinstance(row.get("session"), str) else None,
        "at": _safe_label(row.get("at")) if isinstance(row.get("at"), str) and len(row.get("at")) <= 40 else None,
        "messages": _count(row.get("messages")),
        "tools": _count(row.get("tools")),
        "status": response.get("status"),
        "latency_ms": response.get("latency_ms"),
    }
    return {
        "observed": True,
        "latest": latest,
        "summary_request_count": count,
        "session_filtered": bool(session_values),
    }


def _field_summary(values, *, money):
    known = []
    missing = 0
    for value in values:
        converted = _decimal(value) if money else _count(value)
        if converted is None:
            missing += 1
        else:
            known.append(converted)
    total = None
    if known:
        summed = sum(known)
        total = _money(summed) if money else int(summed)
    status = "unknown" if not known else ("complete" if missing == 0 else "partial")
    return {
        "total": total,
        "known_count": len(known),
        "missing_count": missing,
        "complete": bool(known and missing == 0),
        "status": status,
    }


def _normalized_values(row):
    result = {}
    for field in TOKEN_FIELDS:
        result[field] = _count(row.get(field))
    for field in COST_FIELDS:
        value = row.get(field)
        if field == "estimated_cost_usd" and value is None:
            value = _first_valid(row.get("estimate_usd"), row.get("estimated_usd"))
        result[field] = _decimal(value)
    return result


def usage_summary(rows):
    """Summarize token and cost fields without turning missing values into zero."""
    raw_rows = list(rows or ())
    normalized = []
    invalid = 0
    for row in raw_rows:
        if isinstance(row, Mapping):
            normalized.append(_normalized_values(row))
        else:
            invalid += 1
    tokens = {
        field: _field_summary([row[field] for row in normalized], money=False)
        for field in TOKEN_FIELDS
    }
    costs = {
        field: _field_summary([row[field] for row in normalized], money=True)
        for field in COST_FIELDS
    }
    if invalid:
        for group in (tokens, costs):
            for item in group.values():
                if item["complete"]:
                    item["complete"] = False
                    item["status"] = "partial"
    return {
        "row_count": len(raw_rows),
        "valid_rows": len(normalized),
        "invalid_rows": invalid,
        "tokens": tokens,
        "costs": costs,
        "estimated_vs_billed": {
            "billed_usd": costs["billed_usd"]["total"],
            "billed_status": costs["billed_usd"]["status"],
            "recorded_cost_usd": costs["recorded_cost_usd"]["total"],
            "list_cost_usd": costs["list_cost_usd"]["total"],
            "estimated_cost_usd": costs["estimated_cost_usd"]["total"],
            "allowance_usd": costs["allowance_usd"]["total"],
            "combined": False,
            "note": (
                "Provider-confirmed billed cost stays separate from gateway-recorded, "
                "list-price and estimated amounts; missing fields stay null."
            ),
        },
        "problems": {"invalid_row": invalid} if invalid else {},
    }


def dispatch_decision(usage, *, limit_usd=None, next_dispatch_usd=0, reserve_usd=0,
                      stop_on_unknown=False):
    """Return an advisory stop/continue decision at an estimated cost limit.

    A known cost total is required: provider-confirmed billed cost, explicit
    estimate, recorded gateway cost or provider list cost, in that order. Missing
    values are never treated as zero; a partial total uses only known amounts,
    and ``stop_on_unknown`` conservatively stops when any spend is missing.
    """
    invalid = []
    limit = _decimal(limit_usd) if limit_usd is not None else None
    if limit_usd is not None and limit is None:
        invalid.append("limit_usd")
    next_amount = _decimal(0 if next_dispatch_usd is None else next_dispatch_usd)
    if next_amount is None:
        invalid.append("next_dispatch_usd")
    reserve_amount = _decimal(0 if reserve_usd is None else reserve_usd)
    if reserve_amount is None:
        invalid.append("reserve_usd")

    basis = None
    basis_complete = True
    used = None
    costs = _mapping(_mapping(usage).get("costs"))
    for field in ("billed_usd", "estimated_cost_usd", "recorded_cost_usd", "list_cost_usd"):
        item = _mapping(costs.get(field))
        value = _decimal(item.get("total"))
        if value is not None:
            basis = field
            used = value
            basis_complete = not (
                item.get("complete") is False or item.get("status") in ("partial", "unknown")
            )
            break

    stop = None
    reason = None
    projected = None
    remaining = None
    overshoot = None
    if invalid:
        reason = "invalid_input"
    elif limit is None:
        reason = "limit_unknown"
    elif used is None:
        if stop_on_unknown:
            stop = True
            reason = "spend_unknown_conservative_stop"
        else:
            reason = "spend_unknown"
    else:
        projected = used + next_amount + reserve_amount
        remaining = max(limit - used, Decimal(0))
        overshoot = max(projected - limit, Decimal(0))
        if not basis_complete and stop_on_unknown:
            stop = True
            reason = "spend_unknown_conservative_stop"
        else:
            stop = projected >= limit
            reason = "projected_at_or_above_limit" if stop else "projected_below_limit"

    decision = "unknown" if stop is None else ("stop" if stop else "continue")
    return {
        "version": VERSION,
        "advisory": True,
        "enforced": False,
        "decision": decision,
        "allow_dispatch": (not stop) if stop is not None else None,
        "stop": stop,
        "overshoot_risk": stop,
        "reason": reason,
        "cost_basis": basis,
        "confirmed_billed": basis == "billed_usd",
        "limit_usd": _money(limit),
        "used_usd": _money(used),
        "next_dispatch_usd": _money(next_amount),
        "reserve_usd": _money(reserve_amount),
        "projected_usd": _money(projected),
        "remaining_usd": _money(remaining),
        "overshoot_usd": _money(overshoot),
        "stop_on_unknown": bool(stop_on_unknown),
        "invalid": invalid,
    }


def _row_key(row, group_by):
    fields = (
        ("task", "task_hash", "session", "session_id", "id")
        if group_by == "task" else
        ("session", "session_id", "task", "task_hash", "id")
    )
    for field in fields:
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _row_parent(row, group_by):
    fields = (
        ("parent_task", "parent_assignment", "parent")
        if group_by == "task" else
        ("parent_session", "parent_session_id", "parent_task", "parent", "parent_assignment")
    )
    for field in fields:
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _infer_group_by(rows, requested):
    if requested in ("task", "session"):
        return requested
    if requested not in (None, "auto"):
        raise ValueError("group_by must be auto, task or session")
    if any(row.get("parent_session") or row.get("parent_session_id") for row in rows):
        return "session"
    if any(row.get("task") or row.get("task_hash") for row in rows):
        return "task"
    return "session"


def _collect_descendant_rows(key, rows_by_key, children, stack, problems):
    if key in stack:
        problems["parent_cycle"] = problems.get("parent_cycle", 0) + 1
        return []
    stack = stack | {key}
    collected = list(rows_by_key.get(key, ()))
    for child in children.get(key, ()):
        collected.extend(_collect_descendant_rows(child, rows_by_key, children, stack, problems))
    return collected


def aggregate_usage(rows, *, root=None, group_by="auto", limit_usd=None,
                    next_dispatch_usd=0, reserve_usd=0, stop_on_unknown=False):
    """Aggregate parent and child usage and optionally evaluate dispatch stop.

    Rows are grouped by task or session. Parent links aggregate child rows into
    the parent subtree; missing fields remain null with partial status instead of
    becoming zero. Reports use opaque unit references.
    """
    raw_rows = list(rows or ())
    valid_rows = [row for row in raw_rows if isinstance(row, Mapping)]
    invalid_rows = [row for row in raw_rows if not isinstance(row, Mapping)]
    invalid_count = len(invalid_rows)
    group = _infer_group_by(valid_rows, group_by)
    problems = {}
    if invalid_count:
        problems["invalid_row"] = invalid_count

    alias_map = {}
    rows_by_key = OrderedDict()
    for index, row in enumerate(valid_rows):
        key = _row_key(row, group)
        if key is None:
            key = f"#unattributed-{index + 1}"
        rows_by_key.setdefault(key, []).append(row)
        identifiers = set()
        for field in ("session", "session_id", "task", "task_hash", "id"):
            value = row.get(field)
            if isinstance(value, str) and value.strip():
                identifiers.add(value.strip())
        for identifier in identifiers:
            alias_map.setdefault(identifier, set()).add(key)

    parents = {}
    stubs = set()
    for key in list(rows_by_key):
        candidates = []
        for row in rows_by_key[key]:
            parent = _row_parent(row, group)
            # A row may name its own task/session as the parent marker; it is a root.
            # Another row for the same unit may still carry the real parent link.
            if parent is not None and parent != key and parent not in candidates:
                candidates.append(parent)
        if not candidates:
            parents[key] = None
            continue
        resolved = []
        ambiguous = False
        for parent in candidates:
            if parent in rows_by_key:
                target = parent
            else:
                matches = alias_map.get(parent, set())
                if len(matches) == 1:
                    target = next(iter(matches))
                elif len(matches) > 1:
                    ambiguous = True
                    target = None
                else:
                    target = parent
            if target == key:
                target = None
            if target is not None and target not in resolved:
                resolved.append(target)
        if ambiguous or len(resolved) > 1:
            problems["ambiguous_parent"] = problems.get("ambiguous_parent", 0) + 1
            parents[key] = None
        elif len(resolved) == 1:
            parent = resolved[0]
            parents[key] = parent
            if parent not in rows_by_key:
                stubs.add(parent)
                rows_by_key[parent] = []
                parents.setdefault(parent, None)
        else:
            parents[key] = None
    for key in list(parents):
        if key not in rows_by_key:
            rows_by_key[key] = []

    children = {key: [] for key in rows_by_key}
    for key, parent in parents.items():
        if parent is not None:
            children.setdefault(parent, []).append(key)

    roots = [key for key in rows_by_key if parents.get(key) is None]
    reachable = set()

    def mark(key, stack):
        if key in stack:
            problems["parent_cycle"] = problems.get("parent_cycle", 0) + 1
            return
        reachable.add(key)
        for child in children.get(key, ()):
            mark(child, stack | {key})

    for root_key in roots:
        mark(root_key, set())
    for key in rows_by_key:
        if key not in reachable:
            roots.append(key)
            problems["parent_cycle"] = problems.get("parent_cycle", 0) + 1
            mark(key, set())

    units = OrderedDict()
    for key in rows_by_key:
        direct_rows = list(rows_by_key.get(key, ()))
        subtree_rows = _collect_descendant_rows(key, rows_by_key, children, set(), problems)
        unit_ref = reference("unit", key)
        units[unit_ref] = {
            "children": [reference("unit", child) for child in children.get(key, ())],
            "parent": reference("unit", parents.get(key)) if parents.get(key) else None,
            "direct_rows": len(direct_rows),
            "stub": key in stubs,
            "direct": usage_summary(direct_rows),
            "subtree": usage_summary(subtree_rows),
        }

    root_key = None
    if isinstance(root, str) and root.strip():
        root_text = root.strip()
        if root_text in rows_by_key:
            root_key = root_text
        else:
            matches = alias_map.get(root_text, set())
            if len(matches) == 1:
                root_key = next(iter(matches))
    root_known = bool(root_key is not None)
    if root_key is not None:
        total_rows = _collect_descendant_rows(root_key, rows_by_key, children, set(), problems)
        total = usage_summary(total_rows + invalid_rows)
        scope = "root"
    else:
        total_rows = []
        seen = set()

        def gather(key, stack):
            if key in stack or key in seen:
                return
            seen.add(key)
            total_rows.extend(rows_by_key.get(key, ()))
            for child in children.get(key, ()):
                gather(child, stack | {key})

        if not (isinstance(root, str) and root.strip()):
            for root_key_item in roots:
                gather(root_key_item, set())
        total = usage_summary(total_rows + invalid_rows)
        scope = "unknown_root" if isinstance(root, str) and root.strip() else "forest"

    decision = dispatch_decision(
        total,
        limit_usd=limit_usd,
        next_dispatch_usd=next_dispatch_usd,
        reserve_usd=reserve_usd,
        stop_on_unknown=stop_on_unknown,
    )
    return {
        "version": VERSION,
        "redacted": True,
        "group_by": group,
        "root": reference("unit", root_key) if root_key is not None else None,
        "root_known": root_known,
        "roots": [reference("unit", key) for key in roots],
        "units": units,
        "total": total,
        "scope": scope,
        "dispatch": decision,
        "problems": problems,
    }


def _task_selection(raw, task):
    selected = set()
    keys = set()
    for row in raw:
        if row.get("task") == task or row.get("task_hash") == task:
            selected.add(id(row))
            for field in ("task", "task_hash", "session", "session_id"):
                value = row.get(field)
                if isinstance(value, str) and value:
                    keys.add(value)
    changed = True
    while changed:
        changed = False
        for row in raw:
            if id(row) in selected:
                continue
            parent = row.get("parent_task") or row.get("parent_assignment") or row.get("parent")
            if isinstance(parent, str) and parent in keys:
                selected.add(id(row))
                for field in ("task", "task_hash", "session", "session_id"):
                    value = row.get(field)
                    if isinstance(value, str) and value:
                        keys.add(value)
                changed = True
    return selected


def _session_selection(raw, session):
    selected = set()
    sessions = {session}
    for row in raw:
        if row.get("session") == session or row.get("session_id") == session:
            selected.add(id(row))
            value = row.get("task")
            if isinstance(value, str) and value:
                sessions.add(value)
    changed = True
    while changed:
        changed = False
        for row in raw:
            if id(row) in selected:
                continue
            parent = (
                row.get("parent_session")
                or row.get("parent_session_id")
                or row.get("parent_task")
                or row.get("parent")
            )
            if isinstance(parent, str) and parent in sessions:
                selected.add(id(row))
                for field in ("session", "session_id", "task", "task_hash"):
                    value = row.get(field)
                    if isinstance(value, str) and value:
                        sessions.add(value)
                changed = True
    return selected


def _filter_usage(rows, session=None, task=None):
    all_rows = list(rows or ())
    raw = [row for row in all_rows if isinstance(row, Mapping)]
    task_active = isinstance(task, str) and bool(task)
    session_active = isinstance(session, str) and bool(session)
    if not task_active and not session_active:
        return all_rows
    selected = _task_selection(raw, task) if task_active else None
    if session_active:
        session_selected = _session_selection(raw, session)
        selected = session_selected if selected is None else selected & session_selected
    # Invalid rows cannot match a filter, but they still make selected totals incomplete.
    return [
        row for row in all_rows
        if not isinstance(row, Mapping) or id(row) in selected
    ]


def _usage_filter_scope(rows, session=None, task=None):
    mappings = [row for row in rows if isinstance(row, Mapping)]
    if task and any(row.get("task") == task or row.get("task_hash") == task or
                    row.get("parent_task") == task for row in mappings):
        return "task", task
    if session and any(row.get("session") == session or row.get("session_id") == session or
                       row.get("parent_session") == session or row.get("parent_task") == session
                       for row in mappings):
        return "session", session
    return "auto", None


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_PALETTE_EVIDENCE = re.compile(
    r"\bsearch\s+(?:for\s+)?commands?\b|\bcommand\s+palette\b|\btype\s+to\s+search\b",
    re.I,
)
_PALETTE_CONTROL = re.compile(
    r"\b(?:budget|cost|spend|limit|usage|pricing)\b.*\b(?:limit|budget|cost|spend|report|usage|control|setting)\b"
    r"|\b(?:limit|budget|cost|spend)\b"
    r"|\b(?:token|context)\s+usage\b",
    re.I,
)


def _visible_screen(text):
    """Return terminal text that was actually drawn, excluding control sequences."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if not isinstance(text, str):
        return ""
    cleaned = _ANSI_ESCAPE.sub("", text)
    cleaned = cleaned.replace("\r", "\n").replace("\b", "\n")
    return "\n".join(
        line for line in cleaned.splitlines()
        if line.strip() and all(char.isprintable() or char.isspace() for char in line)
    )


def palette_evidence(capture, *, searched=False):
    """Return drawn palette evidence and any visible budget/cost actions.

    Only drawn text after a visible command-palette/search prompt is considered;
    OSC/CSI controls, hidden titles, raw session content before the palette,
    echoed search queries and frame hints are excluded. ``observed_rows`` keeps
    the actual drawn palette result rows (including non-budget ones) so a
    missing control can be distinguished from an unobserved palette. A blank or
    slow PTY, a missing palette or an empty/unrelated search stays
    ``not_observed`` rather than inferring that native controls are unsupported.
    Once a real search was performed and the palette drew actual result rows (or
    an explicit no-match state), an absent budget action is ``unsupported``.
    """
    lines = []
    for line in _visible_screen(capture).splitlines():
        item = _safe_text(line, limit=240)
        if item:
            lines.append(item)
    palette_at = None
    for index, item in enumerate(lines):
        if _PALETTE_EVIDENCE.search(item):
            palette_at = index
    if palette_at is None:
        return {
            "status": "not_observed",
            "visible_actions": [],
            "palette_observed": False,
            "query_seen": False,
            "no_match": False,
            "observed_rows": [],
        }
    visible = []
    result_rows = []
    no_match = False
    query_seen = False
    for item in lines[palette_at + 1:]:
        low = item.strip().lower()
        if re.match(r"^(?:esc|enter|↑|↓|type|press|ctrl|tab)\b", low):
            continue
        if re.search(r"\bno matching(?: commands?| results?)?\b|\bno commands? found\b|\bno results?\b",
                     low):
            no_match = True
            continue
        # A redrawn search input such as "budget" or "> budget" is an echo of
        # the query, not a visible palette action or an actual result row.
        query_echo = re.sub(r"^[\s>❯›$#]+", "", item).strip(" \t_:-")
        if re.fullmatch(r"(?:budget|cost|spend|limit|usage|pricing)", query_echo, re.I):
            query_seen = True
            continue
        result_rows.append(item)
        if re.search(r"\bcompact(?:ion)?\b|\bsummar(?:y|ize)\b|\bmodel switch\b|\bswitch model\b",
                     item, re.I):
            continue
        if _PALETTE_CONTROL.search(item):
            visible.append(item)
    unique = list(OrderedDict.fromkeys(visible))
    if unique:
        status = "supported"
    elif searched and (no_match or (query_seen and result_rows)):
        status = "unsupported"
    else:
        status = "not_observed"
    return {
        "status": status,
        "visible_actions": unique,
        "palette_observed": True,
        "query_seen": query_seen,
        "no_match": no_match,
        "observed_rows": result_rows,
    }


def palette_budget_actions(capture, *, searched=False):
    """Detect visible budget/cost palette actions in drawn palette output."""
    evidence = palette_evidence(capture, searched=searched)
    return {
        "status": evidence["status"],
        "visible_actions": evidence["visible_actions"],
    }


def budget_status(config=None, *, receipts=(), usage=(), session=None, task=None,
                  used_tokens=None, agent=None, model=None, limit_usd=None,
                  next_dispatch_usd=0, reserve_usd=0, stop_on_unknown=False):
    """Combine capacity/config, latest compaction and task usage without guessing."""
    config = _mapping(config)
    capacity = capacity_status(config, agent=agent, model=model, used_tokens=used_tokens)
    compaction = latest_compaction(receipts, session=session)
    raw_usage = list(usage or ())
    filtered = _filter_usage(raw_usage, session=session, task=task)
    group_by, root = _usage_filter_scope(filtered, session=session, task=task)
    aggregate = aggregate_usage(
        filtered,
        root=root,
        group_by=group_by,
        limit_usd=limit_usd,
        next_dispatch_usd=next_dispatch_usd,
        reserve_usd=reserve_usd,
        stop_on_unknown=stop_on_unknown,
    )
    return {
        "version": VERSION,
        "redacted": True,
        "read_only": True,
        "capacity": capacity,
        "compaction": {
            "config": capacity["compaction_config"],
            "observed": compaction["observed"],
            "latest": compaction["latest"],
            "summary_request_count": compaction["summary_request_count"],
            "session_filtered": compaction["session_filtered"],
        },
        "usage": aggregate["total"],
        "aggregate": aggregate,
        "dispatch": aggregate["dispatch"],
        "task_budget": {
            "limit_usd": aggregate["dispatch"]["limit_usd"],
            "dispatch": aggregate["dispatch"],
            "usage": aggregate["total"],
        },
        "filters": {
            "session_ref": reference("session", session) if isinstance(session, str) and session else None,
            "task_ref": reference("task", task) if isinstance(task, str) and task else None,
            "input_rows": len(raw_usage),
            "selected_rows": len(filtered),
            "group_by": aggregate["group_by"],
        },
    }


def _strip_checkpoint_markers(text):
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in (_CHECKPOINT_START, _CHECKPOINT_END):
            continue
        lines.append(line)
    return "\n".join(lines)


def _meaningful(text):
    if not isinstance(text, str):
        return False
    value = " ".join(text.split()).strip()
    if not value:
        return False
    normalized = value.casefold().strip(" .:-*")
    return normalized not in {"none", "n/a", "na", "no", "nothing", "nil", "not applicable", "-", "—"}


def _clean_item(text):
    value = " ".join(str(text).split()).strip()
    value = re.sub(r"\*\*(.*?)\*\*", r"\1", value)
    value = re.sub(r"`([^`]*)`", r"\1", value)
    value = value.strip(" -*\t")
    if len(value) > 500:
        value = value[:497].rstrip() + "..."
    return value


def _unfenced_lines(lines):
    in_fence = False
    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence:
            yield raw


def _parse_section_entries(lines):
    entries = []
    for raw in _unfenced_lines(lines):
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        match = _BULLET.match(raw)
        if match:
            text = match.group(1).strip()
            checkbox = None
            checkbox_match = _CHECKBOX.match(text)
            if checkbox_match:
                checkbox = checkbox_match.group(1).lower() == "x"
                text = checkbox_match.group(2).strip()
            if _meaningful(text):
                entries.append((_clean_item(text), checkbox))
        elif not stripped.startswith("#"):
            if _meaningful(stripped):
                entries.append((_clean_item(stripped), None))
    return entries


def _parse_sections(text):
    sections = []
    preamble = []
    current = None
    in_fence = False
    for line in _strip_checkpoint_markers(text).splitlines():
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            (preamble if current is None else current["lines"]).append(line)
            continue
        match = None if in_fence else _HEADING.match(line)
        if match:
            current = {"level": len(match.group(1)), "title": match.group(2).strip(), "lines": []}
            sections.append(current)
        elif current is None:
            preamble.append(line)
        else:
            current["lines"].append(line)
    return sections, preamble


def _dedupe(items, limit=30):
    seen = set()
    result = []
    for item in items:
        if not _meaningful(item):
            continue
        cleaned = _clean_item(item)
        key = cleaned.casefold().rstrip(".")
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
        if len(result) >= limit:
            break
    return result


def _message_text(message):
    if isinstance(message, str):
        return message
    if not isinstance(message, Mapping):
        return ""
    pieces = []
    content = message.get("content")
    if isinstance(content, str):
        pieces.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                pieces.append(part)
            elif isinstance(part, Mapping) and isinstance(part.get("text"), str):
                pieces.append(part["text"])
    parts = message.get("parts")
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                pieces.append(part["text"])
            elif isinstance(part, Mapping) and isinstance(part.get("content"), str):
                pieces.append(part["content"])
    elif isinstance(parts, Mapping):
        for part in parts.values():
            if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                pieces.append(part["text"])
    if isinstance(message.get("text"), str):
        pieces.append(message["text"])
    return "\n".join(pieces)


def _recap_block(text):
    result = {
        "objective": None,
        "pending": [],
        "active": [],
        "blocked": [],
        "next": [],
    }
    if not isinstance(text, str) or not text.strip():
        return result

    def add_marker_lines(lines, target):
        for line in _unfenced_lines(lines):
            stripped = line.strip()
            if not stripped:
                continue
            match = _PENDING_LINE.match(stripped)
            if match and _meaningful(match.group(1)):
                target["pending"].append(_clean_item(stripped))
                continue
            match = _BLOCKED_LINE.match(stripped)
            if match and _meaningful(match.group(1)):
                target["blocked"].append(_clean_item(match.group(1)))
                continue
            match = _NEXT_LINE.match(stripped)
            if match and _meaningful(match.group(1)):
                target["next"].append(_clean_item(match.group(1)))

    sections, preamble = _parse_sections(text)
    add_marker_lines(preamble, result)
    for section in sections:
        title = section["title"].casefold()
        entries = _parse_section_entries(section["lines"])
        add_marker_lines(section["lines"], result)
        if any(word in title for word in ("pending", "open question", "unresolved", "decision needed",
                                          "awaiting decision")):
            for item, checkbox in entries:
                if checkbox is not True:
                    result["pending"].append(item)
            continue
        if "decision" in title:
            for item, checkbox in entries:
                normalized = item.casefold()
                explicit = bool(_PENDING_LINE.match(item)) or any(
                    word in normalized
                    for word in ("pending", "unresolved", "open question", "tbd", "todo",
                                 "awaiting", "to decide", "needs decision")
                )
                if checkbox is False or explicit:
                    result["pending"].append(item)
            continue
        if any(word in title for word in ("objective", "goal")):
            if result["objective"] is None:
                for item, _ in entries:
                    if _meaningful(item):
                        result["objective"] = item[:300]
                        break
            continue
        if any(word in title for word in ("blocked", "blocker", "open issue", "known issue")):
            for item, checkbox in entries:
                if checkbox is not True:
                    result["blocked"].append(item)
            continue
        if any(word in title for word in ("next move", "next action", "next step", "immediate next")):
            for item, checkbox in entries:
                if checkbox is not True:
                    result["next"].append(item)
            continue
        if any(word in title for word in ("active", "in progress", "in-progress", "current work",
                                          "doing")):
            for item, checkbox in entries:
                if checkbox is not True:
                    result["active"].append(item)
            continue
        # Unchecked tasks outside the usual headings still describe active work.
        for item, checkbox in entries:
            if checkbox is False and not any(word in item.casefold() for word in ("decision", "blocked")):
                result["active"].append(item)
    return result


def recap(sprint=None, summary=None, messages=(), *, session=None):
    """Summarize pending decisions and active work from local data only.

    No provider request, model call or compaction is performed.
    """
    sprint_text = sprint if isinstance(sprint, str) else None
    summary_text = summary if isinstance(summary, str) else None
    message_list = list(messages) if messages is not None and not isinstance(
        messages, (str, bytes, Mapping)) else []
    sprint_block = _recap_block(sprint_text or "")
    summary_block = _recap_block(summary_text or "")

    message_pending, message_active, message_blocked, message_next = [], [], [], []
    for message in message_list[-100:]:
        text = _message_text(message)
        if not text:
            continue
        for line in _unfenced_lines(text.splitlines()):
            stripped = line.strip()
            if not stripped:
                continue
            match = _PENDING_LINE.match(stripped)
            if match and _meaningful(match.group(1)):
                message_pending.append(_clean_item(stripped))
                continue
            match = _BLOCKED_LINE.match(stripped)
            if match and _meaningful(match.group(1)):
                message_blocked.append(_clean_item(match.group(1)))
                continue
            match = _NEXT_LINE.match(stripped)
            if match and _meaningful(match.group(1)):
                message_active.append(_clean_item(match.group(1)))
                if "next" in stripped.split(":", 1)[0].casefold():
                    message_next.append(_clean_item(match.group(1)))
                continue
            bullet = _BULLET.match(line)
            if bullet:
                text_item = bullet.group(1).strip()
                checkbox_match = _CHECKBOX.match(text_item)
                if checkbox_match and checkbox_match.group(1) == " ":
                    item = _clean_item(checkbox_match.group(2))
                    if _meaningful(item):
                        if "decision" in item.casefold():
                            message_pending.append(item)
                        else:
                            message_active.append(item)

    pending = _dedupe(
        sprint_block["pending"] + summary_block["pending"] + message_pending
    )
    active = _dedupe(
        sprint_block["active"] + summary_block["active"] + message_active
    )
    blocked = _dedupe(
        sprint_block["blocked"] + summary_block["blocked"] + message_blocked
    )
    next_items = _dedupe(
        sprint_block["next"] + summary_block["next"] + message_next
    )
    objective = sprint_block["objective"] or summary_block["objective"]
    sources = {
        "sprint": bool(sprint_text and sprint_text.strip()),
        "summary": bool(summary_text and summary_text.strip()),
        "messages": len(message_list),
    }
    notes = []
    if not any((sources["sprint"], sources["summary"], sources["messages"])):
        notes.append("No sprint note, summary, or session messages supplied.")
    notes.append("Recap uses only supplied local data and does not verify current repository state.")
    return {
        "version": VERSION,
        "session": reference("session", session) if isinstance(session, str) and session else None,
        "sources": sources,
        "objective": objective,
        "pending_decisions": pending,
        "active_work": active,
        "blocked": blocked,
        "next_move": next_items[0] if next_items else None,
        "next_moves": next_items,
        "provider_calls": 0,
        "compaction_performed": False,
        "read_only": True,
        "notes": notes,
    }


def _agent_config(config, agent):
    if not isinstance(agent, str) or not agent.strip():
        return {}
    agents = _mapping(_mapping(config).get("agents"))
    return _mapping(agents.get(agent.strip()))


def audit_sampling(config, requests):
    """Audit observed request-body sampling against configured agent/model variants.

    Each request record may contain ``agent``, ``model_ref`` (or
    ``requested_model``), optional ``variant`` and either a ``body`` mapping or
    the request body fields directly. Only sampling fields and expected variant
    bodies are emitted; prompts and tool payloads are never included.
    """
    config = _mapping(config)
    raw_requests = list(requests or ())
    default_agent = config.get("default_agent") if isinstance(config.get("default_agent"), str) else None
    details = []
    agent_summary = OrderedDict()
    invalid_rows = 0
    matched = mismatched = unverified = 0
    unexpected_total = 0
    for index, record in enumerate(raw_requests):
        if not isinstance(record, Mapping):
            invalid_rows += 1
            continue
        agent = record.get("agent") or record.get("agent_name")
        if not isinstance(agent, str) or not agent.strip():
            agent = default_agent
        agent = agent.strip() if isinstance(agent, str) and agent.strip() else None
        agent_cfg = _agent_config(config, agent)

        model_ref = record.get("model_ref") or record.get("requested_model") or record.get("configured_model")
        if not isinstance(model_ref, str) or not model_ref.strip():
            configured_model = agent_cfg.get("model")
            model_ref = configured_model if isinstance(configured_model, str) and configured_model.strip() else None
        if not model_ref:
            fallback = config.get("model")
            model_ref = fallback if isinstance(fallback, str) and fallback.strip() else None
        parsed = parse_model_ref(model_ref)
        provider, alias, ref_variant = parsed["provider"], parsed["model"], parsed["variant"]

        variant = record.get("variant") or record.get("model_variant")
        if not isinstance(variant, str) or not variant.strip():
            variant = ref_variant
        if not isinstance(variant, str) or not variant.strip():
            variant = agent_cfg.get("variant") or agent_cfg.get("model_variant")
        variant = variant.strip() if isinstance(variant, str) and variant.strip() else None

        entry = _model_entry(config, provider, alias) if provider and alias else None
        limit_cfg = _mapping(entry.get("limit")) if entry else {}
        configured_output_limit = _positive_int(limit_cfg.get("output"))
        expected_body = {}
        expected_source = None
        variant_supported = None
        reasons = []
        agent_body = _mapping(agent_cfg.get("body"))
        if agent_body:
            expected_body.update(agent_body)
            expected_source = "agent_body"
        if variant is not None:
            if entry is None:
                variant_supported = False
                reasons.append("model_config_missing")
            else:
                bodies = _variant_bodies(entry)
                variant_supported = variant in bodies
                if variant_supported:
                    expected_body.update(bodies[variant])
                    expected_source = "model_variant"
                else:
                    reasons.append("unsupported_variant")
        expected_wire = {
            key: value for key, value in expected_body.items()
            if key not in CONFIG_ONLY_VARIANT_FIELDS
        }
        body = record.get("body") if isinstance(record.get("body"), Mapping) else record
        observed_sampling = {
            key: body.get(key) for key in SAMPLING_FIELDS if key in body
        }
        explicit_cap_fields = [
            key for key in OUTPUT_CAP_FIELDS if key in expected_wire
        ]
        implicit_output_cap = None
        if configured_output_limit is not None and not explicit_cap_fields:
            observed_caps = [
                key for key in OUTPUT_CAP_FIELDS
                if key in body and key not in expected_wire
            ]
            if len(observed_caps) == 1:
                cap_field = observed_caps[0]
                cap_value = body.get(cap_field)
                if type(cap_value) is int and cap_value == configured_output_limit:
                    implicit_output_cap = {
                        "field": cap_field,
                        "value": cap_value,
                    }
        accepted_implicit_field = (
            implicit_output_cap["field"] if implicit_output_cap else None
        )
        missing_fields = []
        mismatches = []
        for key, expected in expected_wire.items():
            if key not in body:
                missing_fields.append(key)
            elif body.get(key) != expected:
                mismatches.append({
                    "field": key,
                    "expected": expected,
                    "observed": body.get(key),
                })
        unexpected = sorted(
            key for key in AUDITED_BODY_FIELDS
            if key in body and key not in expected_wire
            and key != accepted_implicit_field
        )
        unexpected_mismatch = bool(unexpected) and expected_source is not None
        if unexpected:
            unexpected_total += len(unexpected)
            if unexpected_mismatch:
                reasons.append("unexpected_sampling_fields")

        verifiable = bool(expected_wire) and variant_supported is not False and not any(
            reason == "model_config_missing" for reason in reasons
        )
        if reasons or missing_fields or mismatches or unexpected_mismatch:
            if "model_config_missing" in reasons and not (
                missing_fields or mismatches or unexpected_mismatch
            ):
                status = "unverified"
            else:
                status = "mismatch"
        elif not verifiable:
            status = "unverified"
            if expected_source is None:
                reasons.append("no_expected_variant_or_body")
            elif not expected_wire:
                reasons.append("expected_body_has_no_wire_fields")
        else:
            status = "match"

        if status == "match":
            matched += 1
        elif status == "mismatch":
            mismatched += 1
        else:
            unverified += 1

        detail = {
            "index": index,
            "agent": agent,
            "model_ref": _safe_label(model_ref),
            "provider": provider,
            "model": alias,
            "model_configured": entry is not None,
            "configured_output_limit": configured_output_limit,
            "variant": variant,
            "variant_supported": variant_supported,
            "expected_source": expected_source,
            "expected_body": expected_body,
            "expected_wire_body": expected_wire,
            "observed_sampling": observed_sampling,
            "effective_sampling": dict(expected_wire),
            "omitted_fields": list(missing_fields),
            "implicit_output_cap": implicit_output_cap,
            "unexpected_sampling_fields": unexpected,
            "missing_fields": missing_fields,
            "mismatches": mismatches,
            "status": status,
            "reasons": reasons,
        }
        details.append(detail)
        key = agent or "unattributed"
        summary = agent_summary.setdefault(key, {
            "requests": 0, "matched": 0, "mismatched": 0, "unverified": 0,
            "configured_model": _safe_label(agent_cfg.get("model")) if isinstance(agent_cfg.get("model"), str) else None,
            "configured_variant": agent_cfg.get("variant") if isinstance(agent_cfg.get("variant"), str) else None,
            "observed_variants": [],
            "observed_efforts": [],
        })
        summary["requests"] += 1
        if status == "match":
            summary["matched"] += 1
        elif status == "mismatch":
            summary["mismatched"] += 1
        else:
            summary["unverified"] += 1
        if variant is not None and variant not in summary["observed_variants"]:
            summary["observed_variants"].append(variant)
        effort = observed_sampling.get("reasoning_effort")
        if effort is not None and effort not in summary["observed_efforts"]:
            summary["observed_efforts"].append(effort)

    complete = bool(details and mismatched == 0 and unverified == 0 and invalid_rows == 0)
    problems = {}
    if invalid_rows:
        problems["invalid_request"] = invalid_rows
    if not details:
        problems["no_requests"] = 1
    return {
        "version": VERSION,
        "redacted": True,
        "read_only": True,
        "samples": len(details),
        "matched": matched,
        "mismatched": mismatched,
        "unverified": unverified,
        "valid_samples": len(details),
        "invalid_samples": invalid_rows,
        "unexpected_sampling_fields": unexpected_total,
        "complete": complete,
        "agents": agent_summary,
        "requests": details,
        "problems": problems,
    }


def _read_json(path, label):
    try:
        text = path.read_text(encoding="utf-8")
        return json.loads(text)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read {label}: {exc}") from exc


def _read_rows(path, label="JSONL rows"):
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Cannot read {label}: {exc}") from exc
    stripped = text.strip()
    if not stripped:
        return []
    try:
        whole = json.loads(stripped)
    except ValueError:
        whole = None
    if isinstance(whole, list):
        return whole
    if isinstance(whole, Mapping):
        for key in ("requests", "rows"):
            if isinstance(whole.get(key), list):
                return whole[key]
        return [whole]
    rows = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"Invalid JSON on line {number} of {label}: {exc}") from exc
        rows.append(row)
    return rows


def _emit(report):
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))


def _default_config():
    import os
    configured = os.environ.get("OPENCODE_CONFIG")
    if configured:
        return configured
    return str(Path.home() / ".config/opencode/opencode.json")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    status_parser = subparsers.add_parser("status", help="Report capacity, compaction and task usage")
    status_parser.add_argument("--config", type=Path)
    status_parser.add_argument("--agent")
    status_parser.add_argument("--model")
    status_parser.add_argument("--used-tokens", type=int)
    status_parser.add_argument("--receipts", type=Path)
    status_parser.add_argument("--usage", type=Path)
    status_parser.add_argument("--session")
    status_parser.add_argument("--task")
    status_parser.add_argument("--limit-usd", type=float)
    status_parser.add_argument("--next-dispatch-usd", type=float, default=0)
    status_parser.add_argument("--reserve-usd", type=float, default=0)
    status_parser.add_argument("--stop-on-limit", action="store_true",
                               help="Return exit status 3 when the advisory decision is stop")
    status_parser.add_argument("--stop-on-unknown", action="store_true",
                               help="Conservatively stop when spend is unknown")

    recap_parser = subparsers.add_parser("recap", help="Name pending decisions and active work locally")
    recap_parser.add_argument("--sprint", type=Path)
    recap_parser.add_argument("--summary", type=Path)
    recap_parser.add_argument("--messages", type=Path)
    recap_parser.add_argument("--session")

    aggregate_parser = subparsers.add_parser("aggregate", help="Aggregate parent and child usage")
    aggregate_parser.add_argument("--usage", type=Path, required=True)
    aggregate_parser.add_argument("--group-by", choices=("auto", "task", "session"), default="auto")
    aggregate_parser.add_argument("--root")
    aggregate_parser.add_argument("--limit-usd", type=float)
    aggregate_parser.add_argument("--next-dispatch-usd", type=float, default=0)
    aggregate_parser.add_argument("--reserve-usd", type=float, default=0)
    aggregate_parser.add_argument("--stop-on-limit", action="store_true")
    aggregate_parser.add_argument("--stop-on-unknown", action="store_true")

    audit_parser = subparsers.add_parser("audit-sampling", help="Audit request-body sampling against config variants")
    audit_parser.add_argument("--config", type=Path)
    audit_parser.add_argument("--requests", type=Path, required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            config_path = args.config or Path(_default_config())
            config = _read_json(config_path, "OpenCode config")
            receipts = _read_rows(args.receipts, "compaction receipts") if args.receipts else []
            usage = _read_rows(args.usage, "usage ledger") if args.usage else []
            report = budget_status(
                config,
                receipts=receipts,
                usage=usage,
                session=args.session,
                task=args.task,
                used_tokens=args.used_tokens,
                agent=args.agent,
                model=args.model,
                limit_usd=args.limit_usd,
                next_dispatch_usd=args.next_dispatch_usd,
                reserve_usd=args.reserve_usd,
                stop_on_unknown=args.stop_on_unknown,
            )
            _emit(report)
            if args.stop_on_limit and report["dispatch"]["decision"] == "stop":
                return 3
            return 0
        if args.command == "recap":
            sprint = args.sprint.read_text(encoding="utf-8") if args.sprint else None
            summary = args.summary.read_text(encoding="utf-8") if args.summary else None
            messages = _read_rows(args.messages, "session messages") if args.messages else []
            report = recap(sprint, summary, messages, session=args.session)
            _emit(report)
            return 0
        if args.command == "aggregate":
            usage = _read_rows(args.usage, "usage ledger")
            report = aggregate_usage(
                usage,
                root=args.root,
                group_by=args.group_by,
                limit_usd=args.limit_usd,
                next_dispatch_usd=args.next_dispatch_usd,
                reserve_usd=args.reserve_usd,
                stop_on_unknown=args.stop_on_unknown,
            )
            _emit(report)
            if args.stop_on_limit and report["dispatch"]["decision"] == "stop":
                return 3
            return 0
        if args.command == "audit-sampling":
            config_path = args.config or Path(_default_config())
            config = _read_json(config_path, "OpenCode config")
            requests = _read_rows(args.requests, "sample requests")
            report = audit_sampling(config, requests)
            _emit(report)
            return 0 if report["complete"] else 1
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
