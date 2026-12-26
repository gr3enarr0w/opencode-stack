"""Reproducible bounded quality, latency and token comparison for effort selection.

This operator tool never enables automatic effort selection, edits a profile or
runs in the automatic test suites. It sends a fixed, bounded fixture set to one
existing gateway only when invoked with --live and a scoped key supplied through
an environment variable. The explicit baseline is request-only. With operator
declared --levels for a known capable deployment alias, the automatic arm is
computed locally by decide() and sent as reasoning_effort before callback
activation; otherwise it sends evidence metadata to an unverified callback.
For explicitly declared Go effort route aliases, requests that send
reasoning_effort also set x-litellm-session-id and allow only that parameter;
other routes keep their normal headers and bodies.
The report keeps requested, selected, adapter-serialized and provider-observed
effort separate, omits prompt contents and credentials, and is inconclusive
without proof that the provider observed the expected selection. A separate
offline adapter transport check and bounded route-readiness report never
replace provider observation.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

try:
    from .calibrate_routing import NoRedirect, answer_outcome
    from .effort_decision import Decision, Deployment, Event, Evidence, decide, record
    from .provider_profiles import EFFORTS
except ImportError:  # Direct discovery from gateway/.
    from calibrate_routing import NoRedirect, answer_outcome
    from effort_decision import Decision, Deployment, Event, Evidence, decide, record
    from provider_profiles import EFFORTS

SCHEMA_VERSION = 1
SCOPE = "effort-comparison"
TRANSPORT_SCOPE = "opencode-go-minimax-m4-transport-validation"
READINESS_SCOPE = "effort-route-readiness"
ARMS = ("baseline", "automatic")
BASELINE_MODE = "explicit_request"
LOCAL_MODE = "local_decide"
CALLBACK_MODE = "gateway_callback_unverified"
SELECTION_PROOF = "provider_response_reasoning_effort_matches_expected"
OPENCODE_GO_PROVIDER = "opencode_go"
OPENCODE_GO_ADAPTER_MODEL = "minimax-m4"
OPENCODE_GO_MINIMAX_M4_ROUTES = frozenset({
    "opencode-go-minimax-m4",
    "opencode-go/minimax-m4",
    "opencode_go-minimax-m4",
    "opencode_go/minimax-m4",
})
DOCUMENTED_GO_EFFORTS = ("low", "medium", "high", "xhigh", "max")
GO_EFFORT_ROUTE_PREFIXES = (
    "opencode-go-",
    "opencode-go/",
    "opencode_go-",
    "opencode_go/",
)
REASONING_EFFORT_ALLOWLIST = ("reasoning_effort",)
INCONCLUSIVE_ORDER = (
    "request_failed",
    "requests_incomplete",
    "automatic_selection_not_declared",
    "provider_effort_not_reported",
    "provider_effort_mismatch",
    "selection_not_proven",
)
MAX_REPEATS = 2
MAX_OUTPUT_TOKENS = 256
MAX_REQUESTS = 24
MAX_PROMPT_BYTES = 1024
MAX_RESPONSE_BYTES = 1_000_000
REQUEST_TIMEOUT_S = 60
MAX_TIMEOUT_S = 120
KEY_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")
USAGE_FIELDS = (
    "prompt_tokens",
    "cache_read_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "response_time_seconds",
)
NOTE = (
    "Bounded comparison only. It does not enable effort routing, edit profiles "
    "or run automatically. Prompt contents and credentials are omitted. The "
    "baseline is an explicit request only and confirmed_effort remains null "
    "unless the gateway confirms it. With operator-declared --levels the "
    "automatic arm is computed locally with decide() and sent as "
    "reasoning_effort; without them it relies on an unverified gateway "
    "callback. The runner never infers observed effort, and a comparison is "
    "inconclusive unless the provider reports the expected effort for every "
    "completed row."
)
TRANSPORT_NOTE = (
    "Offline LiteLLM adapter serialization check only. It sends no network "
    "request and uses no key. A declared level is adapter-serialized when the "
    "installed OpenCode Go adapter's transformed request carries that "
    "reasoning_effort; this is not a selected decision or provider-observed "
    "proof. Unsupported routes and levels fail closed."
)
READINESS_NOTE = (
    "Separate bounded controlled-use readiness, not provider effort proof. "
    "Ready requires the supported OpenCode Go MiniMax M4 route, documented "
    "requested levels all adapter-serialized offline, a complete comparison "
    "with quality passing on both arms and no observed provider effort "
    "mismatch. Missing provider effort echo remains unproven absence, not "
    "proof, and other routes fail closed. It does not enable effort routing."
)


@dataclass(frozen=True)
class Turn:
    prompt: str
    evidence: Evidence
    expected: object
    new_assignment: bool = True


@dataclass(frozen=True)
class Fixture:
    id: str
    scenario: str
    turns: tuple[Turn, ...]


FIXTURES = (
    Fixture(
        "routine_edit",
        "routine_edit",
        (
            Turn(
                "Change `limit = 1` to `limit = 2`. Return the resulting line as the answer string.",
                Evidence(uncertainty=0.1, risk=0.1, constraints=0.0),
                "limit = 2",
            ),
        ),
    ),
    Fixture(
        "ambiguous_request",
        "ambiguous_work",
        (
            Turn(
                "A user says 'make the report faster' without naming a metric or target. "
                "Choose the best next step: A) ask which metric and target matter B) change "
                "code immediately C) rewrite the report. Return only the letter as the answer string.",
                Evidence(uncertainty=0.9, risk=0.2, constraints=0.2),
                "A",
            ),
        ),
    ),
    Fixture(
        "architecture_decision",
        "architecture",
        (
            Turn(
                "Choose the safer boundary for a shared cache: A) share one mutable cache "
                "across tenants B) disable all caching C) key entries by tenant and scope. "
                "Return only the letter as the answer string.",
                Evidence(uncertainty=0.9, risk=0.9, constraints=0.9),
                "C",
            ),
        ),
    ),
    Fixture(
        "failed_verification",
        "failed_verification",
        (
            Turn(
                "A test failed after a repair. Choose the next action: A) claim success "
                "B) rerun the exact failing check and inspect the failure C) delete the test. "
                "Return only the letter as the answer string.",
                Evidence(uncertainty=0.3, risk=0.4, constraints=0.1, failures=2),
                "B",
            ),
        ),
    ),
    Fixture(
        "planning_handoff",
        "handoff",
        (
            Turn(
                "Choose the plan step: A) read the failing test and identify the smallest "
                "change B) edit before reading C) rewrite the module. Return only the letter "
                "as the answer string.",
                Evidence(uncertainty=0.9, risk=0.9, constraints=0.9),
                "A",
            ),
            Turn(
                "The plan is approved. Choose the scoped delivery step: A) rewrite unrelated "
                "files B) skip verification C) apply only the planned smallest edit. Return "
                "only the letter as the answer string.",
                Evidence(uncertainty=0.1, risk=0.1, constraints=0.0),
                "C",
            ),
        ),
    ),
)


def _evidence_dict(evidence):
    return {
        "uncertainty": evidence.uncertainty,
        "risk": evidence.risk,
        "constraints": evidence.constraints,
        "failures": evidence.failures,
    }


def _fixture_data():
    return [
        {
            "id": fixture.id,
            "scenario": fixture.scenario,
            "turns": [
                {
                    "prompt": turn.prompt,
                    "evidence": _evidence_dict(turn.evidence),
                    "expected": turn.expected,
                    "new_assignment": turn.new_assignment,
                }
                for turn in fixture.turns
            ],
        }
        for fixture in FIXTURES
    ]


def fixture_digest():
    encoded = json.dumps(
        _fixture_data(), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    return sha256(encoded).hexdigest()


def _prompt_byte_sizes():
    sizes = [len(turn.prompt.encode("utf-8")) for fixture in FIXTURES for turn in fixture.turns]
    if not sizes or max(sizes) > MAX_PROMPT_BYTES:
        raise ValueError("fixture prompts exceed the configured byte limit")
    return sizes


def _validate_bounds(repeats, max_output_tokens, timeout):
    if type(repeats) is not int or not 1 <= repeats <= MAX_REPEATS:
        raise ValueError(f"repeats must be an integer between 1 and {MAX_REPEATS}")
    if (type(max_output_tokens) is not int
            or not 16 <= max_output_tokens <= MAX_OUTPUT_TOKENS):
        raise ValueError(
            f"max output tokens must be an integer between 16 and {MAX_OUTPUT_TOKENS}"
        )
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout must be an integer between 1 and {MAX_TIMEOUT_S}")


def _validate_baseline(level):
    if level not in EFFORTS:
        raise ValueError("baseline effort must be a supported effort level")


def _normalize_levels(levels):
    """Accept operator-declared supported levels, preserving distinct values."""
    if levels is None:
        return None
    if isinstance(levels, str):
        raw = levels.split(",")
    elif isinstance(levels, (list, tuple)):
        raw = []
        for item in levels:
            if not isinstance(item, str):
                raise ValueError("levels must be text")
            raw.extend(item.split(","))
    else:
        raise ValueError("levels must be comma-separated text or a sequence")
    values = []
    for item in raw:
        value = item.strip()
        if not value:
            raise ValueError("levels must contain nonempty supported effort levels")
        if value not in EFFORTS:
            raise ValueError("levels must contain only supported effort levels")
        if value in values:
            raise ValueError("levels must not contain duplicates")
        values.append(value)
    if not values:
        raise ValueError("levels must not be empty")
    return tuple(values)


def _validate_model(model):
    if not isinstance(model, str) or not model.strip() or any(ch.isspace() for ch in model):
        raise ValueError("model must be a nonempty gateway alias without whitespace")


def _safe_effort(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", value):
        return value
    return None


def _normalize_transport_levels(levels):
    """Parse declared labels for offline transport validation without guessing."""
    if levels is None:
        return tuple(DOCUMENTED_GO_EFFORTS)
    if isinstance(levels, str):
        raw = levels.split(",")
    elif isinstance(levels, (list, tuple)):
        raw = []
        for item in levels:
            if not isinstance(item, str):
                raise ValueError("levels must be text")
            raw.extend(item.split(","))
    else:
        raise ValueError("levels must be comma-separated text or a sequence")
    values = []
    for item in raw:
        value = item.strip()
        if not value:
            raise ValueError("levels must contain nonempty effort levels")
        if _safe_effort(value) is None:
            raise ValueError("levels must contain safe effort labels")
        if value in values:
            raise ValueError("levels must not contain duplicates")
        values.append(value)
    if not values:
        raise ValueError("levels must not be empty")
    return tuple(values)


def _load_opencode_go_adapter():
    from litellm.utils import get_optional_params
    from litellm.llms.opencode.chat.transformation import OpenCodeGoChatConfig
    return get_optional_params, OpenCodeGoChatConfig


def _adapter_serializes_level(adapter, level):
    try:
        get_optional_params, config_cls = adapter
        params = get_optional_params(
            model=OPENCODE_GO_ADAPTER_MODEL,
            custom_llm_provider=OPENCODE_GO_PROVIDER,
            reasoning_effort=level,
            allowed_openai_params=list(REASONING_EFFORT_ALLOWLIST),
        )
        if not isinstance(params, Mapping):
            return None, "invalid_adapter_params"
        request = config_cls().transform_request(
            OPENCODE_GO_ADAPTER_MODEL,
            [{"role": "user", "content": "test"}],
            params,
            {},
            {},
        )
    except Exception:
        return None, "adapter_error"
    if not isinstance(request, Mapping):
        return None, "invalid_adapter_request"
    serialized = _safe_effort(request.get("reasoning_effort"))
    return serialized, None


def validate_transport(model="opencode-go-minimax-m4", levels=None, *, adapter=None):
    """Validate offline adapter serialization for an explicitly declared route."""
    if not isinstance(model, str):
        model = None
    requested = _normalize_transport_levels(levels)
    supported_model = model in OPENCODE_GO_MINIMAX_M4_ROUTES
    supported_levels = all(level in DOCUMENTED_GO_EFFORTS for level in requested)
    reasons = []
    if not supported_model:
        reasons.append("unsupported_route")
    if not supported_levels:
        reasons.append("unsupported_levels")
    entries = []
    status = "unsupported"
    if reasons:
        for level in requested:
            entries.append({
                "declared_effort": level,
                "adapter_serialized": False,
                "adapter_serialized_effort": None,
                "provider_observed_effort": None,
                "status": "unsupported",
            })
        all_serialized = False
    else:
        loader = _load_opencode_go_adapter if adapter is None else adapter
        try:
            loaded = loader() if callable(loader) else loader
        except Exception:
            loaded = None
            reasons.append("adapter_unavailable")
        if loaded is None and "adapter_unavailable" not in reasons:
            reasons.append("adapter_unavailable")
        if "adapter_unavailable" in reasons:
            for level in requested:
                entries.append({
                    "declared_effort": level,
                    "adapter_serialized": False,
                    "adapter_serialized_effort": None,
                    "provider_observed_effort": None,
                    "status": "adapter_unavailable",
                    "error": "adapter_unavailable",
                })
            all_serialized = False
            status = "blocked"
        else:
            issues = []
            for level in requested:
                serialized_effort, error = _adapter_serializes_level(loaded, level)
                serialized = serialized_effort == level
                entry = {
                    "declared_effort": level,
                    "adapter_serialized": serialized,
                    "adapter_serialized_effort": serialized_effort,
                    "provider_observed_effort": None,
                    "status": "serialized" if serialized else (
                        "adapter_error" if error else (
                            "mismatch" if serialized_effort is not None else "missing"
                        )
                    ),
                }
                if error is not None:
                    entry["error"] = error
                if not serialized:
                    if error is not None:
                        issues.append("adapter_error")
                    elif serialized_effort is not None:
                        issues.append("adapter_serialization_mismatch")
                    else:
                        issues.append("adapter_serialization_missing")
                entries.append(entry)
            all_serialized = all(entry["adapter_serialized"] for entry in entries)
            status = "serialized" if all_serialized else "blocked"
            for issue in ("adapter_error", "adapter_serialization_mismatch",
                          "adapter_serialization_missing"):
                if issue in issues:
                    reasons.append(issue)
    return {
        "scope": TRANSPORT_SCOPE,
        "schema_version": SCHEMA_VERSION,
        "model": _safe_label(model),
        "provider": OPENCODE_GO_PROVIDER,
        "adapter_model": OPENCODE_GO_ADAPTER_MODEL,
        "documented_levels": list(DOCUMENTED_GO_EFFORTS),
        "requested_levels": list(requested),
        "supported_route": supported_model and supported_levels,
        "levels": entries,
        "all_requested_serialized": all_serialized,
        "adapter_serialized": all_serialized,
        "provider_observed_effort": None,
        "provider_observed": False,
        "selection_proven": False,
        "proof_scope": "litellm_adapter_request_serialization_only",
        "network_used": False,
        "status": status,
        "reasons": reasons,
        "note": TRANSPORT_NOTE,
    }


def route_readiness(model, levels, report=None, *, transport=None, adapter=None):
    """Report bounded controlled-use readiness separately from selection proof."""
    reasons = []
    normalized = None
    if levels is not None:
        normalized = _normalize_transport_levels(levels)
    supported_model = isinstance(model, str) and model in OPENCODE_GO_MINIMAX_M4_ROUTES
    supported_levels = bool(normalized) and all(
        level in DOCUMENTED_GO_EFFORTS for level in normalized)
    if not supported_model:
        reasons.append("unsupported_route")
    if levels is None:
        reasons.append("levels_not_declared")
    elif not supported_levels:
        reasons.append("unsupported_levels")
    route_supported = supported_model and supported_levels
    if transport is None and normalized is not None:
        transport = validate_transport(model=model, levels=normalized, adapter=adapter)
    adapter_serialized = False
    serialized_levels = []
    transport_status = None
    if isinstance(transport, Mapping):
        transport_status = transport.get("status")
        requested = transport.get("requested_levels")
        entries = transport.get("levels")
        if (route_supported
                and transport.get("supported_route") is True
                and transport.get("all_requested_serialized") is True
                and isinstance(requested, list)
                and tuple(requested) == (normalized or ())
                and isinstance(entries, list) and entries):
            covered = set()
            valid = True
            for entry in entries:
                if not isinstance(entry, Mapping):
                    valid = False
                    break
                label = entry.get("declared_effort")
                if (entry.get("adapter_serialized") is not True
                        or entry.get("adapter_serialized_effort") != label
                        or label not in (normalized or ())):
                    valid = False
                    break
                covered.add(label)
            if valid and len(entries) == len(normalized or ()) and covered == set(normalized or ()):
                adapter_serialized = True
                serialized_levels = list(normalized or ())
    if route_supported and not adapter_serialized:
        transport_reasons = transport.get("reasons", []) if isinstance(transport, Mapping) else []
        if "adapter_unavailable" in transport_reasons:
            reasons.append("adapter_unavailable")
        elif isinstance(transport, Mapping) and transport.get("supported_route") is not True:
            reasons.append("unsupported_transport_route")
        else:
            reasons.append("transport_not_serialized")

    quality_ok = False
    observed_mismatch = None
    selected_efforts = []
    observed_summary = {
        "status": "unavailable",
        "reported_count": 0,
        "missing_count": 0,
        "matched_count": 0,
        "mismatch_count": 0,
        "absence_is_provider_proof": False,
    }
    if not isinstance(report, Mapping):
        reasons.append("comparison_missing")
    else:
        if report.get("model") != model:
            reasons.append("report_model_mismatch")
        report_levels = report.get("levels")
        if normalized is not None:
            if report_levels is None:
                reasons.append("automatic_selection_not_declared")
            elif report_levels != list(normalized):
                reasons.append("report_levels_mismatch")
        if (report.get("mode") != LOCAL_MODE
                or report.get("automatic_mode") != LOCAL_MODE):
            reasons.append("automatic_mode_not_local")
        request_count = report.get("request_count")
        completed = report.get("completed_requests")
        if (report.get("stopped_early") is not None
                or type(request_count) is not int or request_count <= 0
                or type(completed) is not int or completed != request_count):
            reasons.append("run_incomplete")
        rows = report.get("rows")
        arms = report.get("arms")
        rows_valid = (isinstance(rows, list) and bool(rows)
                      and all(isinstance(row, Mapping) for row in rows))
        arms_ok = isinstance(arms, Mapping)
        both_arms_quality = rows_valid and arms_ok
        if both_arms_quality:
            if type(request_count) is not int or len(rows) != request_count:
                both_arms_quality = False
            for arm in ARMS:
                summary = arms.get(arm)
                arm_count = sum(1 for row in rows if row.get("arm") == arm)
                if (not isinstance(summary, Mapping)
                        or type(summary.get("completed")) is not int
                        or summary.get("completed") <= 0
                        or summary.get("completed") != summary.get("requests")
                        or summary.get("requests") != arm_count
                        or type(summary.get("quality_total")) is not int
                        or summary.get("quality_total") <= 0
                        or summary.get("quality_total") != summary.get("completed")
                        or summary.get("quality_pass") != summary.get("quality_total")):
                    both_arms_quality = False
                    break
            if both_arms_quality:
                if {row.get("arm") for row in rows} != set(ARMS):
                    both_arms_quality = False
                elif any(row.get("status") != 200 or row.get("pass") is not True
                         for row in rows):
                    both_arms_quality = False
        quality_ok = both_arms_quality
        if not quality_ok:
            reasons.append("quality_not_passed")
        if rows_valid:
            reported = missing = matched = mismatch = 0
            expected_missing = False
            expected_unverified = False
            selection_mismatch = False
            verified_levels = set(serialized_levels)
            for row in rows:
                expected = row.get("expected_effort")
                observed = row.get("observed_effort")
                if row.get("arm") == "automatic":
                    selected = _safe_effort(row.get("selected_effort"))
                    if selected is not None and selected not in selected_efforts:
                        selected_efforts.append(selected)
                    if selected != expected:
                        selection_mismatch = True
                safe_expected = _safe_effort(expected)
                if safe_expected is None:
                    expected_missing = True
                elif safe_expected not in verified_levels:
                    expected_unverified = True
                if observed is None:
                    missing += 1
                else:
                    reported += 1
                    if (isinstance(expected, str) and expected
                            and isinstance(observed, str) and observed == expected):
                        matched += 1
                    else:
                        mismatch += 1
                if row.get("selection_issue") == "provider_effort_mismatch":
                    mismatch = max(mismatch, 1)
            if expected_missing:
                reasons.append("selection_not_declared")
            if expected_unverified:
                reasons.append("expected_effort_not_verified")
            if selection_mismatch:
                reasons.append("automatic_selection_mismatch")
            if mismatch:
                reasons.append("observed_effort_mismatch")
            observed_mismatch = bool(mismatch)
            if mismatch:
                observation_status = "mismatch"
            elif reported and not missing:
                observation_status = "matched"
            elif reported:
                observation_status = "partial"
            else:
                observation_status = "not_observed"
            observed_summary = {
                "status": observation_status,
                "reported_count": reported,
                "missing_count": missing,
                "matched_count": matched,
                "mismatch_count": mismatch,
                "absence_is_provider_proof": False,
            }
    deduped = []
    for reason in reasons:
        if reason not in deduped:
            deduped.append(reason)
    ready = not deduped
    return {
        "scope": READINESS_SCOPE,
        "schema_version": SCHEMA_VERSION,
        "model": _safe_label(model),
        "levels": list(normalized) if normalized is not None else None,
        "documented_levels": list(DOCUMENTED_GO_EFFORTS),
        "supported_route": route_supported,
        "ready": ready,
        "status": "unsupported" if not route_supported else (
            "ready" if ready else "not_ready"),
        "reasons": deduped,
        "proof_scope": "bounded_controlled_use_not_provider_effort_proof",
        "adapter_serialized": adapter_serialized,
        "adapter_serialized_levels": serialized_levels,
        "transport_status": transport_status,
        "selected_efforts": sorted(selected_efforts),
        "quality_pass_both_arms": quality_ok,
        "observed_mismatch": observed_mismatch,
        "provider_observation": observed_summary,
        "note": READINESS_NOTE,
    }


def _plan_directions(levels):
    return [
        "The baseline arm is only an explicit request; confirmed_effort stays null "
        "unless the gateway confirms it.",
        (
            "Pass --levels low,medium,high for an operator-chosen known capable "
            "deployment alias to compute each automatic level locally with decide() "
            "and send it as reasoning_effort before callback activation."
            if levels is None else
            "Automatic levels are computed locally with decide() from the declared "
            "levels and sent as reasoning_effort; no gateway callback is required."
        ),
        "Without --levels the automatic arm sends evidence metadata to an unverified "
        "gateway callback and the report is inconclusive.",
        "A comparison is conclusive only when every planned request completes and "
        "the provider response reports the expected effort for every row.",
    ]


def plan(*, repeats=1, max_output_tokens=128, baseline_effort="high", timeout=REQUEST_TIMEOUT_S,
         levels=None):
    _validate_bounds(repeats, max_output_tokens, timeout)
    _validate_baseline(baseline_effort)
    levels = _normalize_levels(levels)
    prompt_sizes = _prompt_byte_sizes()
    turns = sum(len(fixture.turns) for fixture in FIXTURES)
    requests = turns * len(ARMS) * repeats
    if requests > MAX_REQUESTS:
        raise ValueError("fixture plan exceeds the bounded request cap")
    automatic_mode = LOCAL_MODE if levels is not None else CALLBACK_MODE
    return {
        "scope": SCOPE,
        "schema_version": SCHEMA_VERSION,
        "fixture_sha256": fixture_digest(),
        "fixtures": [
            {"id": fixture.id, "scenario": fixture.scenario, "turns": len(fixture.turns)}
            for fixture in FIXTURES
        ],
        "arms": list(ARMS),
        "baseline_effort": baseline_effort,
        "baseline_mode": BASELINE_MODE,
        "levels": list(levels) if levels is not None else None,
        "deployment_mode": "effort" if levels is not None else "unknown",
        "automatic_mode": automatic_mode,
        "mode": automatic_mode,
        "selection_proof": SELECTION_PROOF,
        "repeats": repeats,
        "max_output_tokens": max_output_tokens,
        "timeout_seconds": timeout,
        "max_prompt_bytes": max(prompt_sizes),
        "prompt_byte_limit": MAX_PROMPT_BYTES,
        "request_count": requests,
        "max_requests": MAX_REQUESTS,
        "note": (
            "Plan only. No gateway request or spend. Use --live with an explicit "
            "key environment variable and --levels low,medium,high to compare "
            "operator-declared capable levels before callback activation."
        ),
        "directions": _plan_directions(levels),
    }


def _identifiers(fixture, arm, repeat, assignment_index, nonce=""):
    session = "ses_" + sha256(
        f"{nonce}:{fixture.id}:{arm}:{repeat}".encode()
    ).hexdigest()[:24]
    task = sha256(
        f"{nonce}:{fixture.id}:{arm}:{repeat}:assignment:{assignment_index}".encode()
    ).hexdigest()[:32]
    return session, task


def _automatic_deployment(model, levels):
    return Deployment(name=model, mode="effort", levels=tuple(levels))


def _is_go_effort_route(model):
    return isinstance(model, str) and (
        model in ("opencode-go", "opencode_go")
        or model.startswith(GO_EFFORT_ROUTE_PREFIXES)
    )


def select_automatic(turn, task, model, levels, *, previous=None):
    """Compute the automatic arm locally from declared levels and fixture evidence."""
    levels = _normalize_levels(levels)
    if levels is None:
        return None
    deployment = _automatic_deployment(model, levels)
    evidence = Evidence(
        assignment=task,
        uncertainty=turn.evidence.uncertainty,
        risk=turn.evidence.risk,
        constraints=turn.evidence.constraints,
        failures=turn.evidence.failures,
    )
    if previous is None:
        event = Event.NEW_TURN
    elif previous.deployment != deployment.name:
        event = Event.FALLBACK
    elif evidence.failures > 0:
        event = Event.RETRY
    elif previous.assignment is not None and evidence.assignment != previous.assignment:
        event = Event.HANDOFF
    else:
        event = Event.CONTINUATION
    return decide(evidence, deployment, previous=previous, event=event)


def build_request(
    fixture,
    turn,
    arm,
    *,
    model,
    baseline_effort,
    max_output_tokens,
    repeat,
    assignment_index,
    nonce="",
    levels=None,
    previous=None,
    decision=None,
):
    """Build one bounded request with deterministic, arm-isolated identifiers."""
    if arm not in ARMS:
        raise ValueError("unknown comparison arm")
    levels = _normalize_levels(levels)
    session, task = _identifiers(fixture, arm, repeat, assignment_index, nonce)
    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": turn.prompt + "\nReply with strict JSON only, one object with key answer.",
        }],
        "max_tokens": max_output_tokens,
        "stream": False,
        "num_retries": 0,
        "disable_fallbacks": True,
    }
    headers = {
        "x-local-session": session,
        "x-local-task": task,
        "x-local-assignment": task,
        "x-local-kind": "primary",
    }
    if arm == "baseline":
        payload["reasoning_effort"] = baseline_effort
    else:
        payload["metadata"] = {"effort_evidence": _evidence_dict(turn.evidence)}
        if turn.evidence.failures > 0:
            headers["x-local-tool-failures"] = str(min(turn.evidence.failures, 1000))
        if decision is None and levels is not None:
            decision = select_automatic(
                turn, task, model, levels, previous=previous)
        if decision is not None and decision.confirmed is not None:
            payload["reasoning_effort"] = decision.confirmed
    if ("reasoning_effort" in payload and levels is not None
            and _is_go_effort_route(model)):
        headers["x-litellm-session-id"] = session
        payload["allowed_openai_params"] = list(REASONING_EFFORT_ALLOWLIST)
    return payload, headers, session, task


def _number(value):
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return value
    return None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def usage_from_response(payload, elapsed):
    if not isinstance(payload, dict):
        return {}
    usage = _mapping(payload.get("usage"))
    prompting = _mapping(usage.get("prompt_tokens_details"))
    completion = _mapping(usage.get("completion_tokens_details"))
    output_details = _mapping(usage.get("output_tokens_details"))
    values = {
        "prompt_tokens": usage.get("prompt_tokens", usage.get("input_tokens")),
        "cache_read_input_tokens": prompting.get(
            "cached_tokens",
            usage.get("prompt_cache_hit_tokens", usage.get("cache_read_input_tokens")),
        ),
        "cache_write_input_tokens": prompting.get(
            "cache_creation_tokens", usage.get("cache_creation_input_tokens")
        ),
        "output_tokens": usage.get("completion_tokens", usage.get("output_tokens")),
        "reasoning_tokens": completion.get(
            "reasoning_tokens", output_details.get("reasoning_tokens")
        ),
        "response_time_seconds": elapsed,
    }
    return {key: _number(value) for key, value in values.items() if _number(value) is not None}


def _observed_effort(payload):
    if not isinstance(payload, dict):
        return None
    value = payload.get("reasoning_effort")
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", value):
        return value
    return None


def _safe_label(value):
    return value if isinstance(value, str) and SAFE_LABEL.fullmatch(value) else None


def score_response(payload, expected):
    try:
        if not isinstance(payload, dict):
            return "invalid_response", False
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return "invalid_response", False
        choice = choices[0]
        if not isinstance(choice, dict):
            return "invalid_response", False
        message = choice.get("message")
        if not isinstance(message, dict):
            return "invalid_response", False
        content = message.get("content")
        finish = choice.get("finish_reason")
    except (KeyError, IndexError, TypeError):
        return "invalid_response", False
    if not isinstance(content, str):
        return "invalid_response", False
    outcome = answer_outcome(content, expected, finish)
    return outcome, outcome == "pass"


def validate_endpoint(endpoint):
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValueError("endpoint must be an HTTP(S) URL without credentials")
    url = urlsplit(endpoint)
    if (url.scheme not in ("http", "https") or not url.hostname
            or url.username or url.password):
        raise ValueError("endpoint must be an HTTP(S) URL without credentials")
    if url.query or url.fragment or (
            url.scheme == "http" and url.hostname not in ("127.0.0.1", "::1", "localhost")):
        raise ValueError("Use HTTPS or loopback HTTP, without query parameters or fragments")
    return endpoint


def http_json(endpoint, path, key, payload=None, headers=None, timeout=REQUEST_TIMEOUT_S):
    request_headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload, allow_nan=False).encode()
        request_headers["Content-Type"] = "application/json"
    request = Request(
        endpoint.rstrip("/") + path,
        data=data,
        headers=request_headers,
        method="POST" if data is not None else "GET",
    )
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=timeout) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("response too large")
        return json.loads(raw), dict(response.headers)


def _decision(fixture, arm, task, model, baseline_effort, *, local_decision=None):
    if arm == "baseline":
        return (
            Decision(
                assignment=task,
                deployment=model,
                requested=baseline_effort,
                confirmed=None,
                supported=(),
                reason="explicit_baseline_request",
                explicit=True,
                fallback=False,
            ),
            None,
            BASELINE_MODE,
        )
    if local_decision is not None:
        selected = local_decision.confirmed
        return (
            Decision(
                assignment=task,
                deployment=model,
                requested=selected,
                confirmed=None,
                supported=local_decision.supported,
                reason=local_decision.reason,
                explicit=False,
                fallback=local_decision.fallback,
                previous=local_decision.previous,
            ),
            selected,
            LOCAL_MODE,
        )
    return (
        Decision(
            assignment=task,
            deployment=model,
            requested=None,
            confirmed=None,
            supported=(),
            reason="gateway_callback_unverified",
            explicit=False,
            fallback=False,
        ),
        None,
        CALLBACK_MODE,
    )


def _selection_issue(status, arm, selected, expected, observed):
    if status != 200:
        return "request_failed"
    if expected is None:
        return "automatic_selection_not_declared" if arm == "automatic" else "selection_not_proven"
    if observed is None:
        return "provider_effort_not_reported"
    if observed != expected:
        return "provider_effort_mismatch"
    return None


def _row(fixture, arm, repeat, turn_index, task, model, baseline_effort, *,
         status, levels=None, local_decision=None, deployment_mode="unknown",
         payload=None, elapsed=None, headers=None, error=None):
    payload = payload if isinstance(payload, dict) else {}
    headers = headers if isinstance(headers, dict) else {}
    response_headers = {str(key).lower(): value for key, value in headers.items()}
    usage = usage_from_response(payload, elapsed) if elapsed is not None else {}
    observed = _observed_effort(payload)
    decision, selected, mode = _decision(
        fixture, arm, task, model, baseline_effort,
        local_decision=local_decision,
    )
    report = record(
        decision,
        usage=usage,
        observed_effort=observed,
    )
    if arm == "baseline":
        expected = baseline_effort
    else:
        expected = selected
    issue = _selection_issue(status, arm, selected, expected, observed)
    proven = status == 200 and expected is not None and observed == expected
    row = {
        "fixture": fixture.id,
        "scenario": fixture.scenario,
        "arm": arm,
        "repeat": repeat + 1,
        "turn": turn_index + 1,
        "status": status,
        "quality": None,
        "pass": False,
        "deployment_id": _safe_label(response_headers.get("x-litellm-model-id")),
        "reported_model": _safe_label(payload.get("model")),
        "selected_effort": selected,
        "expected_effort": expected,
        "selection_proven": proven,
        "mode": mode,
        "deployment_mode": deployment_mode,
        **report,
    }
    if issue is not None:
        row["selection_issue"] = issue
    if error is not None:
        row["error"] = error
    return row


def summarize(rows):
    arms = {}
    for arm in ARMS:
        arm_rows = [row for row in rows if row["arm"] == arm]
        completed = [row for row in arm_rows if row["status"] == 200]
        passes = sum(1 for row in completed if row.get("pass") is True)
        usage = {}
        for field in USAGE_FIELDS:
            if field == "response_time_seconds":
                continue
            values = [row["usage"][field] for row in completed if field in row["usage"]]
            usage[field] = {
                "known_count": len(values),
                "missing_count": len(completed) - len(values),
                "sum": sum(values) if len(values) == len(completed) else None,
            }
        latencies = [
            row["usage"]["response_time_seconds"]
            for row in completed
            if "response_time_seconds" in row["usage"]
        ]
        arms[arm] = {
            "requests": len(arm_rows),
            "completed": len(completed),
            "quality_pass": passes,
            "quality_total": len(completed),
            "quality_rate": passes / len(completed) if completed else None,
            "latency_seconds": {
                "known_count": len(latencies),
                "missing_count": len(completed) - len(latencies),
                "mean": sum(latencies) / len(latencies) if latencies else None,
            },
            "selection_proven_count": sum(
                1 for row in arm_rows if row.get("selection_proven") is True
            ),
            "selection_unproven_count": sum(
                1 for row in arm_rows if row.get("selection_proven") is not True
            ),
            "modes": sorted({
                row["mode"] for row in arm_rows
                if isinstance(row.get("mode"), str)
            }),
            "usage": usage,
        }
    return arms


def _delta(left, right):
    if left is None or right is None:
        return None
    return left - right


def comparison(arms):
    baseline, automatic = arms["baseline"], arms["automatic"]
    return {
        "quality_rate_delta": _delta(
            automatic["quality_rate"], baseline["quality_rate"]
        ),
        "mean_latency_seconds_delta": _delta(
            automatic["latency_seconds"]["mean"], baseline["latency_seconds"]["mean"]
        ),
        "output_tokens_delta": _delta(
            automatic["usage"]["output_tokens"]["sum"],
            baseline["usage"]["output_tokens"]["sum"],
        ),
        "reasoning_tokens_delta": _delta(
            automatic["usage"]["reasoning_tokens"]["sum"],
            baseline["usage"]["reasoning_tokens"]["sum"],
        ),
    }


def run_live(
    *,
    endpoint,
    model,
    key,
    baseline_effort,
    levels=None,
    repeats=1,
    max_output_tokens=128,
    timeout=REQUEST_TIMEOUT_S,
    request=http_json,
):
    validate_endpoint(endpoint)
    _validate_bounds(repeats, max_output_tokens, timeout)
    _validate_baseline(baseline_effort)
    _validate_model(model)
    levels = _normalize_levels(levels)
    if not isinstance(key, str) or not key.strip():
        raise ValueError("gateway key is empty")
    planned = plan(
        repeats=repeats,
        max_output_tokens=max_output_tokens,
        baseline_effort=baseline_effort,
        timeout=timeout,
        levels=levels,
    )
    try:
        models, _ = request(endpoint, "/models", key, timeout=timeout)
        aliases = {entry["id"] for entry in models["data"]}
    except (HTTPError, URLError, OSError, ValueError, KeyError, TypeError):
        raise RuntimeError("Could not read the scoped gateway model list") from None
    if model not in aliases:
        raise RuntimeError("Selected model is unavailable to this gateway key")

    rows = []
    stopped = None
    nonce = secrets.token_hex(8)
    previous = {}
    automatic_mode = LOCAL_MODE if levels is not None else CALLBACK_MODE
    deployment_mode = "effort" if levels is not None else "unknown"
    for repeat in range(repeats):
        for fixture_index, fixture in enumerate(FIXTURES):
            assignment_index = 0
            arms = ARMS if (fixture_index + repeat) % 2 == 0 else tuple(reversed(ARMS))
            for arm in arms:
                for turn_index, turn in enumerate(fixture.turns):
                    if turn.new_assignment:
                        assignment_index += 1
                    state_key = (repeat, fixture.id, arm)
                    prior = previous.get(state_key)
                    _session, task = _identifiers(
                        fixture, arm, repeat, assignment_index, nonce)
                    local_decision = None
                    if arm == "automatic" and levels is not None:
                        local_decision = select_automatic(
                            turn, task, model, levels, previous=prior)
                        previous[state_key] = local_decision
                    payload, headers, _session, task = build_request(
                        fixture,
                        turn,
                        arm,
                        model=model,
                        baseline_effort=baseline_effort,
                        max_output_tokens=max_output_tokens,
                        repeat=repeat,
                        assignment_index=assignment_index,
                        nonce=nonce,
                        levels=levels,
                        previous=prior,
                        decision=local_decision,
                    )
                    started = time.monotonic()
                    try:
                        response, response_headers = request(
                            endpoint,
                            "/chat/completions",
                            key,
                            payload=payload,
                            headers=headers,
                            timeout=timeout,
                        )
                    except HTTPError as error:
                        rows.append(_row(
                            fixture, arm, repeat, turn_index, task, model, baseline_effort,
                            status=error.code, elapsed=time.monotonic() - started,
                            levels=levels, local_decision=local_decision,
                            deployment_mode=deployment_mode,
                            error="http_error",
                        ))
                        stopped = "request_failed"
                        break
                    except (URLError, OSError, ValueError, TypeError) as error:
                        rows.append(_row(
                            fixture, arm, repeat, turn_index, task, model, baseline_effort,
                            status="error", elapsed=time.monotonic() - started,
                            levels=levels, local_decision=local_decision,
                            deployment_mode=deployment_mode,
                            error=type(error).__name__,
                        ))
                        stopped = "request_failed"
                        break
                    elapsed = time.monotonic() - started
                    outcome, passed = score_response(response, turn.expected)
                    row = _row(
                        fixture, arm, repeat, turn_index, task, model, baseline_effort,
                        status=200, payload=response, elapsed=elapsed,
                        headers=response_headers, levels=levels,
                        local_decision=local_decision,
                        deployment_mode=deployment_mode,
                    )
                    row["quality"] = outcome
                    row["pass"] = passed
                    rows.append(row)
                if stopped:
                    break
            if stopped:
                break
        if stopped:
            break

    arms_summary = summarize(rows)
    completed_count = sum(1 for row in rows if row["status"] == 200)
    issues = set()
    if stopped is not None:
        issues.add("request_failed")
    if completed_count != planned["request_count"]:
        issues.add("requests_incomplete")
    for row in rows:
        issue = row.get("selection_issue")
        if issue in (
                "automatic_selection_not_declared",
                "provider_effort_not_reported",
                "provider_effort_mismatch"):
            issues.add(issue)
        if row.get("selection_proven") is not True:
            issues.add("selection_not_proven")
    reasons = [name for name in INCONCLUSIVE_ORDER if name in issues]
    conclusive = not reasons
    result = {
        "scope": SCOPE,
        "schema_version": SCHEMA_VERSION,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "note": NOTE,
        "fixture_sha256": planned["fixture_sha256"],
        "model": model,
        "baseline_effort": baseline_effort,
        "baseline_mode": BASELINE_MODE,
        "levels": list(levels) if levels is not None else None,
        "deployment_mode": deployment_mode,
        "automatic_mode": automatic_mode,
        "mode": automatic_mode,
        "selection_proof": SELECTION_PROOF,
        "repeats": repeats,
        "max_output_tokens": max_output_tokens,
        "timeout_seconds": timeout,
        "request_count": planned["request_count"],
        "attempted_requests": len(rows),
        "completed_requests": completed_count,
        "stopped_early": stopped,
        "conclusive": conclusive,
        "status": "conclusive" if conclusive else "inconclusive",
        "inconclusive_reasons": reasons,
        "arms": arms_summary,
        "comparison": comparison(arms_summary),
        "rows": rows,
    }
    transport = (
        validate_transport(model=model, levels=levels)
        if levels is not None else None
    )
    result["transport_validation"] = transport
    result["route_readiness"] = route_readiness(
        model, levels, report=result, transport=transport)
    return result


def validate_output_path(path):
    path = Path(path)
    if path.exists() or path.is_symlink():
        raise ValueError("output path already exists")
    if not path.parent.is_dir():
        raise ValueError("output directory does not exist")
    return path


def write_private(path, text):
    path = validate_output_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", action="store_true",
                        help="Print the bounded fixture plan without network access")
    parser.add_argument("--live", action="store_true",
                        help="Explicitly send bounded requests to one existing gateway")
    parser.add_argument("--validate-transport", action="store_true",
                        help="Offline OpenCode Go MiniMax M4 adapter serialization "
                             "check for its documented levels; no network or key")
    parser.add_argument("--endpoint", help="Gateway OpenAI-compatible base URL")
    parser.add_argument("--model", help="Gateway model alias to compare or validate")
    parser.add_argument("--key-env", help="Environment variable holding the scoped gateway key")
    parser.add_argument("--baseline-effort", default=None,
                        help="Explicit effort level for the baseline arm")
    parser.add_argument("--levels", nargs="+", default=None,
                        help="Supported effort levels declared for a known capable "
                             "deployment alias, comma- or space-separated; enables "
                             "local decide() comparison before callback activation")
    parser.add_argument("--repeats", type=int, default=1,
                        help=f"1 to {MAX_REPEATS} matched repeats; total requests stay at most {MAX_REQUESTS}")
    parser.add_argument("--max-output-tokens", type=int, default=128,
                        help=f"Per-request output cap, 16 to {MAX_OUTPUT_TOKENS} tokens")
    parser.add_argument("--timeout", type=int, default=REQUEST_TIMEOUT_S,
                        help=f"Per-request timeout, 1 to {MAX_TIMEOUT_S} seconds")
    parser.add_argument("--output", type=Path,
                        help="Optional private JSON report path; must not already exist")
    args = parser.parse_args(argv)
    modes = sum((args.plan, args.live, args.validate_transport))
    if modes != 1:
        parser.error("Choose exactly one of --plan, --live or --validate-transport")
    if args.validate_transport and args.output is not None:
        parser.error("--output requires --live")
    baseline = args.baseline_effort
    if args.plan and baseline is None:
        baseline = "high"
    if args.live and baseline is None:
        parser.error("--baseline-effort is required with --live")
    try:
        _validate_bounds(args.repeats, args.max_output_tokens, args.timeout)
        if args.validate_transport:
            if args.baseline_effort is not None:
                _validate_baseline(args.baseline_effort)
            if args.model is not None:
                _validate_model(args.model)
            levels = _normalize_transport_levels(
                ",".join(args.levels) if args.levels else None
            )
        else:
            _validate_baseline(baseline)
            levels = _normalize_levels(
                ",".join(args.levels) if args.levels else None
            )
    except ValueError as error:
        parser.error(str(error))
    if args.plan:
        result = plan(
            repeats=args.repeats,
            max_output_tokens=args.max_output_tokens,
            baseline_effort=baseline,
            timeout=args.timeout,
            levels=levels,
        )
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.validate_transport:
        model = args.model or "opencode-go-minimax-m4"
        result = validate_transport(model=model, levels=levels)
        print(json.dumps(result, sort_keys=True, indent=2))
        return 0 if result["all_requested_serialized"] else 1
    for name in ("endpoint", "model", "key_env"):
        if not getattr(args, name):
            parser.error(f"--{name.replace('_', '-')} is required with --live")
    if not KEY_ENV.fullmatch(args.key_env):
        parser.error("--key-env must name an environment variable")
    try:
        validate_endpoint(args.endpoint)
        _validate_model(args.model)
        _validate_bounds(args.repeats, args.max_output_tokens, args.timeout)
        if args.output is not None:
            validate_output_path(args.output)
    except ValueError as error:
        parser.error(str(error))
    key = os.environ.get(args.key_env)
    if not isinstance(key, str) or not key.strip():
        parser.error("selected key environment variable is empty or missing")
    try:
        result = run_live(
            endpoint=args.endpoint,
            model=args.model,
            key=key,
            baseline_effort=baseline,
            levels=levels,
            repeats=args.repeats,
            max_output_tokens=args.max_output_tokens,
            timeout=args.timeout,
        )
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    text = json.dumps(result, sort_keys=True, indent=2) + "\n"
    if args.output is not None:
        try:
            write_private(args.output, text)
        except (OSError, ValueError) as error:
            print(f"Could not write private report: {error}", file=sys.stderr)
            return 2
    else:
        print(text, end="")
    complete = (
        result["stopped_early"] is None
        and result["completed_requests"] == result["request_count"]
    )
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
