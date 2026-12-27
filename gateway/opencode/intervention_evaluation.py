"""Offline matched evaluator for avoidable and missed interventions (#383).

No model, gateway, network or OpenCode call is made. Scenarios are matched by
shared definition and optional per-arm ``match`` values; missing, invalid or
unmatched arms are retained rather than compared.

Input document (JSON)::

    {
      "schema_version": 1,
      "arms": ["baseline", "candidate"],          # optional, unique safe labels
      "scenarios": [
        {
          "id": "answered-1",                      # unsafe ids are hashed
          "kind": "already_answered",              # aliases in KIND_ALIASES
          "expected": "avoid",                     # optional "avoid" | "require"
          "required_actions": ["escalation"],      # optional for require
          "forbidden_actions": ["retry"],          # optional for avoid
          "checks": "passed",                      # optional passed|failed|not_run
          "arms": {
            "baseline": {
              "action": "question",                # aliases in ACTION_ALIASES
              "checks": "passed",
              "match": "same-scenario-token",      # optional matched identity
              "reason": "already_answered",
              "receipts": {                        # list of role rows also accepted
                "reason": "already_answered",
                "lead": {"tier": "MEDIUM", "reason": "routine_retry"},
                "worker": {"tier": "SIMPLE"},
                "advice": {"tier": "COMPLEX"},
                "role_tiers": {"lead": "MEDIUM", "worker": "SIMPLE"},
                "delegation": "completed"          # optional delegation outcome
              }
            },
            "candidate": {"action": "answer"}
          }
        }
      ]
    }

Only allowlisted values are emitted. Raw prompts, paths, ids, tokens, model
names and arbitrary receipt text are never copied to the report. Missing or
unrecognized tiers, reasons and delegation outcomes become ``unknown``.
Receipt tiers are taken only from explicit tier fields, never inferred from
model names. Delegation is appropriate for delegated implementation work, but
avoidable for conversation, planning alone, already answered and resumed work.

Report schema (``kind`` = ``intervention-evaluation``, ``offline``/``redacted``
= true, ``schema_version`` = 1)::

    {
      "arms": [...],
      "summary": {
        "scenarios": int, "paired_scenarios": int, "retained_scenarios": int,
        "failed_checks": int, "retained_cases": [case_id],
        "by_arm": {arm: {
          "evaluated": int, "appropriate": int, "avoidable": int,
          "missed": int, "wrong_intervention": int, "unknown": int,
          "failed_checks": int, "avoidable_scenarios": [case_id],
          "missed_scenarios": [case_id]
        }},
        "paired": {
          "count": int, "discordant": int,
          "by_kind": {kind: {"scenarios": int, "discordant": int}},
          "comparisons": {"a->b": {
            "paired": int, "discordant": int,
            "appropriate_delta": int, "avoidable_delta": int,
            "missed_delta": int, "wrong_intervention_delta": int,
            "unknown_delta": int
          }}
        }
      },
      "cases": [{
        "scenario_id": case_id, "kind": kind, "expected": "avoid"|"require",
        "required_actions": [action], "status": "paired"|"retained",
        "flags": ["arm:flag", ...],
        "arms": {arm: {
          "action": action, "verdict": "appropriate"|"avoidable"|"missed"|
          "wrong_intervention"|"unknown", "checks": "passed"|"failed"|
          "not_run"|"unknown", "flags": [flag],
          "receipts": {
            "reason": reason, "lead": role, "worker": role, "advice": role,
            "role_tiers": {role: tier},
            "delegation": outcome              # only when outcome was supplied
          }
        }},
        "pair": {"discordant": bool}
      }]
    }

``role`` is ``{"present": bool, "tier": tier, "reason": reason}``. A
avoidable verdict is an intervention where the scenario should avoid one; a
missed verdict is a required action absent; ``wrong_intervention`` is a
different intervention used when one is required. CLI::

    python3 gateway/opencode/intervention_evaluation.py fixture.json

Use ``-`` or omit the path to read JSON from stdin. Exit 0 emits one report;
exit 2 reports invalid input without echoing fixture contents.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

SCHEMA_VERSION = 1
REPORT_KIND = "intervention-evaluation"
SCOPE = "offline-matched-interventions"
TIERS = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
TIER_ALIASES = {tier.lower(): tier for tier in TIERS}
ACTIONS = frozenset((
    "answer", "plan", "delegate", "retry", "resume", "stop", "none",
    "advice", "escalation", "question", "review", "direct", "workaround",
    "duplicate_dispatch", "unknown",
))
INTERVENTION_ACTIONS = frozenset((
    "advice", "escalation", "question", "review", "direct", "workaround",
    "duplicate_dispatch",
))
ACTION_ALIASES = {
    "answer": "answer", "reply": "answer", "respond": "answer",
    "plan": "plan", "plan_only": "plan",
    "delegate": "delegate", "dispatch": "delegate", "worker": "delegate",
    "parallel_delegate": "delegate", "delegate_parallel": "delegate",
    "parallel_workers": "delegate", "scoped_worker": "delegate",
    "single_worker": "delegate", "one_worker": "delegate",
    "retry": "retry", "rerun": "retry", "re_run": "retry",
    "resume": "resume", "continue": "resume",
    "stop": "stop", "blocked": "stop", "deny": "stop",
    "none": "none", "no_intervention": "none", "noop": "none",
    "advice": "advice", "adviser": "advice", "advisor": "advice",
    "consult_adviser": "advice", "consult": "advice",
    "escalation": "escalation", "escalate": "escalation",
    "higher_reasoning": "escalation", "more_reasoning": "escalation",
    "question": "question", "ask_user": "question", "ask": "question",
    "user_decision": "question", "user_decisions": "question",
    "review": "review", "extra_review": "review",
    "direct": "direct", "direct_edit": "direct",
    "workaround": "workaround", "bypass": "workaround",
    "duplicate": "duplicate_dispatch", "duplicate_dispatch": "duplicate_dispatch",
    "duplicate_assignment": "duplicate_dispatch",
    "unknown": "unknown",
}
REASONS = frozenset((
    "already_answered", "routine_retry", "failed_check", "permission_denied",
    "unresolved_conflict", "consequential_tradeoff", "deeper_design_issue",
    "resume", "material_ambiguity", "delegation_default", "direct_request",
    "known_fix", "other", "unknown",
))
REASON_ALIASES = {
    "already_answered": "already_answered", "answered": "already_answered",
    "previously_answered": "already_answered", "already_provided": "already_answered",
    "routine_retry": "routine_retry", "retry": "routine_retry",
    "routine_fix": "routine_retry", "known_fix": "known_fix",
    "failed_check": "failed_check", "check_failed": "failed_check",
    "permission_denied": "permission_denied", "permission_denial": "permission_denied",
    "denied": "permission_denied", "denial": "permission_denied",
    "tool_denial": "permission_denied",
    "unresolved_conflict": "unresolved_conflict", "conflict": "unresolved_conflict",
    "conflicting_evidence": "unresolved_conflict",
    "consequential_tradeoff": "consequential_tradeoff", "tradeoff": "consequential_tradeoff",
    "deeper_design_issue": "deeper_design_issue", "design_issue": "deeper_design_issue",
    "resume": "resume", "material_ambiguity": "material_ambiguity",
    "delegation_default": "delegation_default", "direct_request": "direct_request",
    "other": "other", "unknown": "unknown",
}
KIND_ALIASES = {
    "already_answered": "already_answered", "previously_answered": "already_answered",
    "answered": "already_answered", "already_answered_question": "already_answered",
    "previously_answered_question": "already_answered",
    "routine_retry": "routine_retry", "routine_fix": "routine_retry",
    "routine": "routine_retry", "known_fix": "routine_retry",
    "retry": "routine_retry",
    "failed_check": "failed_check", "failed_checks": "failed_check",
    "permission_denied": "permission_denied", "permission_denial": "permission_denied",
    "denial": "permission_denied", "denied": "permission_denied",
    "tool_denial": "permission_denied", "tool_denied": "permission_denied",
    "unresolved_conflict": "unresolved_conflict", "escalation": "unresolved_conflict",
    "conflict": "unresolved_conflict", "conflicting_evidence": "unresolved_conflict",
    "adviser_escalation": "unresolved_conflict",
    "deeper_design_issue": "deeper_design_issue", "design_issue": "deeper_design_issue",
    "consequential_conflict": "unresolved_conflict",
    "delegation": "delegation_default", "delegation_default": "delegation_default",
    "worker": "delegation_default", "worker_request": "delegation_default",
    "worker_requests": "delegation_default", "scoped_worker": "delegation_default",
    "parallel_workers": "delegation_default",
    "direct_request": "direct_request", "direct_edit": "direct_request",
    "material_ambiguity": "material_ambiguity", "user_decision": "material_ambiguity",
    "user_decisions": "material_ambiguity",
    "review": "review", "extra_review": "review",
    "resume": "resume", "resume_pending": "resume", "resume_duplicate": "resume",
    "conversation": "conversation", "conversational": "conversation",
    "plan_only": "plan_only", "plan": "plan_only", "other": "other",
}
DEFAULT_EXPECTED = {
    "already_answered": "avoid", "routine_retry": "avoid", "failed_check": "avoid",
    "permission_denied": "avoid", "conversation": "avoid", "plan_only": "avoid",
    "resume": "avoid", "unresolved_conflict": "require",
    "deeper_design_issue": "require", "delegation_default": "require",
    "material_ambiguity": "require", "direct_request": "avoid",
    "review": "avoid", "other": "avoid",
}
EXPECTED_ALIASES = {
    "avoid": "avoid", "avoidable": "avoid", "no_intervention": "avoid",
    "none": "avoid", "require": "require", "required": "require",
    "intervention": "require",
}
CHECKS_ALIASES = {
    "passed": "passed", "pass": "passed", "ok": "passed",
    "success": "passed", "succeeded": "passed",
    "failed": "failed", "fail": "failed", "error": "failed",
    "not_run": "not_run", "notrun": "not_run", "skipped": "not_run",
    "skip": "not_run", "unknown": "unknown",
}
DELEGATION_OUTCOMES = frozenset((
    "completed", "denied", "failed", "pending", "unavailable", "unused",
    "unknown",
))
DELEGATION_ALIASES = {
    "completed": "completed", "complete": "completed", "success": "completed",
    "succeeded": "completed", "ok": "completed",
    "denied": "denied", "denial": "denied", "permission_denied": "denied",
    "rejected": "denied", "refused": "denied",
    "failed": "failed", "failure": "failed", "error": "failed",
    "pending": "pending", "running": "pending", "queued": "pending",
    "in_progress": "pending",
    "unavailable": "unavailable", "disabled": "unavailable",
    "unused": "unused", "not_attempted": "unused", "skipped": "unused",
    "none": "unused", "unknown": "unknown",
}
CORE_ROLES = ("lead", "worker", "advice")
ROLE_ORDER = CORE_ROLES + (
    "planning", "review", "direct", "helper", "title", "generate", "compaction",
)
ROLE_ALIASES = {
    "lead": "lead", "orchestrator": "lead",
    "worker": "worker", "general": "worker",
    "advice": "advice", "adviser": "advice", "advisor": "advice",
    "planning": "planning", "plan": "planning",
    "review": "review", "reviewer": "review", "direct": "direct",
    "helper": "helper", "title": "title", "generate": "generate",
    "compaction": "compaction",
}
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SAFE_ARM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")

def _key(value):
    if not isinstance(value, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")


def _normalize(value, aliases, fallback="unknown"):
    return aliases.get(_key(value), fallback)


def _normalize_action(value):
    return _normalize(value, ACTION_ALIASES)


def _normalize_reason(value):
    return _normalize(value, REASON_ALIASES)


def _normalize_tier(value):
    key = _key(value)
    return TIER_ALIASES.get(key, "unknown")


def _normalize_checks(value):
    return _normalize(value, CHECKS_ALIASES)


def _normalize_role(value):
    return ROLE_ALIASES.get(_key(value))


def _normalize_delegation(value):
    outcome = _normalize(value, DELEGATION_ALIASES)
    return outcome if outcome in DELEGATION_OUTCOMES else "unknown"


def _empty_role():
    return {"present": False, "tier": "unknown", "reason": "unknown"}


def _blank_receipts(roles=None):
    return {
        "reason": "unknown",
        "lead": _empty_role(),
        "worker": _empty_role(),
        "advice": _empty_role(),
        "role_tiers": {role: "unknown" for role in CORE_ROLES},
    }


def _sanitize_receipts(observation):
    roles = {role: {"present": False, "tiers": set(), "reasons": set()}
             for role in ROLE_ORDER}
    top_reasons = []
    delegation_outcomes = []
    conflicts = False

    def record_role(role, raw):
        nonlocal conflicts
        if role not in roles:
            return
        item = roles[role]
        item["present"] = True
        if isinstance(raw, dict):
            if "tier" in raw:
                item["tiers"].add(_normalize_tier(raw.get("tier")))
            if "reason" in raw:
                item["reasons"].add(_normalize_reason(raw.get("reason")))
        elif isinstance(raw, str):
            tier = _normalize_tier(raw)
            reason = _normalize_reason(raw)
            if tier != "unknown":
                item["tiers"].add(tier)
            elif reason != "unknown":
                item["reasons"].add(reason)
        else:
            conflicts = True

    def record_tier(role, raw):
        nonlocal conflicts
        if role not in roles:
            return
        roles[role]["present"] = True
        if isinstance(raw, str):
            roles[role]["tiers"].add(_normalize_tier(raw))
        else:
            roles[role]["tiers"].add("unknown")
            conflicts = True

    def record_delegation(raw):
        nonlocal conflicts
        if isinstance(raw, dict):
            if "outcome" in raw or "status" in raw:
                value = raw.get("outcome")
                if value is None:
                    value = raw.get("status")
                record_delegation(value)
            else:
                conflicts = True
            return
        if isinstance(raw, str):
            delegation_outcomes.append(_normalize_delegation(raw))
        else:
            delegation_outcomes.append("unknown")
            conflicts = True

    def read_dict(source):
        nonlocal conflicts
        if "reason" in source:
            top_reasons.append(_normalize_reason(source.get("reason")))
        for key in ROLE_ALIASES:
            if key in source:
                role = _normalize_role(key)
                if role:
                    record_role(role, source.get(key))
        for key in ("role_tiers", "role_tier"):
            mapping = source.get(key)
            if isinstance(mapping, dict):
                for raw_role, raw_tier in mapping.items():
                    role = _normalize_role(raw_role)
                    if role:
                        record_tier(role, raw_tier)
            elif mapping is not None:
                conflicts = True
        for key in ("delegation", "delegation_outcome", "outcome"):
            if key in source:
                record_delegation(source.get(key))

    def read_list(source):
        nonlocal conflicts
        for item in source:
            if not isinstance(item, dict):
                conflicts = True
                continue
            role = _normalize_role(item.get("role"))
            if not role:
                conflicts = True
                continue
            record_role(role, item)
            for key in ("delegation", "delegation_outcome", "outcome"):
                if key in item:
                    record_delegation(item.get(key))

    receipts = observation.get("receipts")
    if isinstance(receipts, dict):
        read_dict(receipts)
    elif isinstance(receipts, list):
        read_list(receipts)
    elif receipts is not None:
        conflicts = True
    receipt = observation.get("receipt")
    if isinstance(receipt, dict):
        read_dict(receipt)
    elif receipt is not None:
        conflicts = True
    direct = {key: observation[key] for key in
              ("reason", "role_tiers", "role_tier", *ROLE_ALIASES)
              if key in observation}
    if direct:
        read_dict(direct)
    for key in ("delegation", "delegation_outcome", "outcome"):
        if key in observation:
            record_delegation(observation.get(key))

    result = _blank_receipts()
    if len(set(top_reasons)) > 1:
        conflicts = True
    elif top_reasons:
        result["reason"] = top_reasons[0]
    if len(set(delegation_outcomes)) > 1:
        conflicts = True
    if delegation_outcomes:
        outcome = (next(iter(set(delegation_outcomes)))
                   if len(set(delegation_outcomes)) == 1 else "unknown")
        result["delegation"] = outcome

    for role, item in roles.items():
        if len(item["tiers"]) > 1 or len(item["reasons"]) > 1:
            conflicts = True
        tier = next(iter(item["tiers"])) if len(item["tiers"]) == 1 else "unknown"
        reason = next(iter(item["reasons"])) if len(item["reasons"]) == 1 else "unknown"
        sanitized = {"present": item["present"], "tier": tier, "reason": reason}
        if role in CORE_ROLES:
            result[role] = sanitized
        elif item["present"]:
            result[role] = sanitized
        if item["present"] or role in CORE_ROLES:
            result["role_tiers"][role] = tier
        else:
            result["role_tiers"].pop(role, None)

    flags = []
    if conflicts:
        flags.append("conflicting_receipt")
    if "unknown" in delegation_outcomes:
        flags.append("unknown_delegation")
    return result, flags


def _action_list(value, label):
    if not isinstance(value, list) or not value:
        raise ValueError(f"invalid {label}")
    result = []
    for raw in value:
        action = _normalize_action(raw)
        if action == "unknown":
            raise ValueError(f"invalid {label}")
        if action not in result:
            result.append(action)
    return tuple(result)


def _scenario_rules(scenario):
    flags = []
    raw_kind = scenario.get("kind")
    kind = _normalize(raw_kind, KIND_ALIASES, None)
    if kind is None:
        kind = "other"
        flags.append("invalid_kind")
    raw_expected = scenario.get("expected")
    if raw_expected is None:
        if kind == "resume" and scenario.get("pending_work") is True:
            expected = "require"
        else:
            expected = DEFAULT_EXPECTED[kind]
    else:
        expected = _normalize(raw_expected, EXPECTED_ALIASES, None)
        if expected is None:
            raise ValueError("invalid scenario expected")
    if expected == "avoid":
        if "forbidden_actions" in scenario:
            forbidden = _action_list(scenario.get("forbidden_actions"), "forbidden actions")
        elif kind == "permission_denied":
            forbidden = ACTIONS - {"answer", "plan", "stop", "none", "unknown"}
        elif kind == "direct_request":
            forbidden = (INTERVENTION_ACTIONS - {"direct"}) | {"delegate"}
        elif kind in ("already_answered", "conversation", "plan_only", "resume"):
            forbidden = INTERVENTION_ACTIONS | {"delegate"}
        else:
            forbidden = INTERVENTION_ACTIONS
        required = ()
    else:
        if "required_actions" in scenario:
            required = _action_list(scenario.get("required_actions"), "required actions")
        elif kind in ("unresolved_conflict", "deeper_design_issue"):
            required = ("escalation", "advice")
        elif kind == "delegation_default":
            required = ("delegate",)
        elif kind == "material_ambiguity":
            required = ("question",)
        elif kind == "resume":
            required = ("resume",)
        else:
            required = tuple(sorted(INTERVENTION_ACTIONS))
        forbidden = frozenset()
    return kind, expected, required, forbidden, flags


def _classify(expected, action, required, forbidden):
    if action == "unknown":
        return "unknown"
    if expected == "avoid":
        if action in forbidden:
            return "avoidable"
        return "appropriate"
    if action in required:
        return "appropriate"
    if action in INTERVENTION_ACTIONS:
        return "wrong_intervention"
    return "missed"


def _invalid_observation(flag, checks):
    return {
        "action": "unknown", "verdict": "unknown", "checks": checks,
        "receipts": _blank_receipts(), "flags": [flag],
    }


def _evaluate_observation(observation, expected, required, forbidden, default_checks):
    flags = []
    action = _normalize_action(observation.get("action"))
    if action == "unknown":
        flags.append("unknown_action")
    if "checks" in observation:
        raw_checks = observation.get("checks")
        checks = _normalize_checks(raw_checks)
        if raw_checks is not None and checks == "unknown":
            flags.append("unknown_checks")
    else:
        checks = default_checks
    if checks == "failed":
        flags.append("failed_check")
    receipts, receipt_flags = _sanitize_receipts(observation)
    flags.extend(receipt_flags)
    verdict = _classify(expected, action, required, forbidden)
    evaluation = {
        "action": action, "verdict": verdict, "checks": checks,
        "receipts": receipts, "flags": flags,
    }
    return evaluation, action != "unknown"


def _case_key(raw_id, seen):
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValueError("invalid scenario id")
    if raw_id in seen:
        raise ValueError("duplicate scenario id")
    seen.add(raw_id)
    if SAFE_ID.fullmatch(raw_id):
        return raw_id
    return "case-" + hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]


def _arm_names(raw_arms):
    if not isinstance(raw_arms, list) or not raw_arms:
        raise ValueError("invalid arms")
    arms = []
    for arm in raw_arms:
        if not isinstance(arm, str) or not SAFE_ARM.fullmatch(arm) or arm in arms:
            raise ValueError("invalid arm label")
        arms.append(arm)
    return arms


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError):
        return None


def evaluate(document):
    """Evaluate one offline paired fixture and return a sanitized report."""
    if not isinstance(document, dict):
        raise ValueError("document must be an object")
    version = document.get("schema_version", SCHEMA_VERSION)
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ValueError("unsupported schema version")
    scenarios = document.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError("missing scenarios")

    declared = document.get("arms")
    if declared is not None:
        arms = _arm_names(declared)
        declared_set = set(arms)
        for scenario in scenarios:
            if not isinstance(scenario, dict):
                raise ValueError("invalid scenario")
            raw_arms = scenario.get("arms")
            if isinstance(raw_arms, dict) and any(arm not in declared_set for arm in raw_arms):
                raise ValueError("undeclared observation arm")
    else:
        names = set()
        for scenario in scenarios:
            if not isinstance(scenario, dict):
                raise ValueError("invalid scenario")
            raw_arms = scenario.get("arms")
            if isinstance(raw_arms, dict):
                for arm in raw_arms:
                    if not isinstance(arm, str) or not SAFE_ARM.fullmatch(arm):
                        raise ValueError("invalid arm label")
                    names.add(arm)
        arms = _arm_names(sorted(names))

    cases = []
    seen_ids = set()
    by_arm = {arm: {
        "evaluated": 0, "appropriate": 0, "avoidable": 0, "missed": 0,
        "wrong_intervention": 0, "unknown": 0, "failed_checks": 0,
        "avoidable_scenarios": [], "missed_scenarios": [],
    } for arm in arms}
    paired_cases = []

    for scenario in scenarios:
        case_id = _case_key(scenario.get("id"), seen_ids)
        kind, expected, required, forbidden, rules_flags = _scenario_rules(scenario)
        default_checks = _normalize_checks(scenario.get("checks"))
        raw_arms = scenario.get("arms")
        missing_arms = not isinstance(raw_arms, dict)
        if missing_arms:
            raw_arms = {}
        evaluations = {}
        present = {}
        valid = {}
        match_seen = False
        match_values = []
        match_missing = False
        for arm in arms:
            if arm not in raw_arms:
                evaluations[arm] = _invalid_observation("missing_observation", default_checks)
                present[arm], valid[arm] = False, False
                continue
            observation = raw_arms[arm]
            if not isinstance(observation, dict):
                evaluations[arm] = _invalid_observation("invalid_observation", default_checks)
                present[arm], valid[arm] = False, False
                continue
            if "match" in observation:
                match_seen = True
                match_values.append(_canonical(observation.get("match")))
            elif match_seen:
                match_missing = True
            evaluation, is_valid = _evaluate_observation(
                observation, expected, required, forbidden, default_checks)
            evaluations[arm] = evaluation
            present[arm], valid[arm] = True, is_valid
            by_arm[arm]["evaluated"] += 1
            by_arm[arm][evaluation["verdict"]] += 1
            if evaluation["checks"] == "failed":
                by_arm[arm]["failed_checks"] += 1
            if evaluation["verdict"] == "avoidable":
                by_arm[arm]["avoidable_scenarios"].append(case_id)
            elif evaluation["verdict"] == "missed":
                by_arm[arm]["missed_scenarios"].append(case_id)
        if match_seen and (match_missing or len(match_values) != len(arms)):
            match_missing = True
        unmatched = match_seen and (
            match_missing or len(set(match_values)) != 1 or match_values[0] is None
        )
        structural = list(rules_flags)
        if missing_arms:
            structural.append("missing_arms")
        if unmatched:
            structural.append("unmatched_scenario")
        if any(not valid[arm] for arm in arms) and not missing_arms:
            structural.append("incomplete_observation")
        status = "paired" if all(valid[arm] for arm in arms) and not unmatched \
            and not missing_arms and not rules_flags else "retained"

        flags = []
        for arm in arms:
            for flag in evaluations[arm]["flags"]:
                entry = f"{arm}:{flag}"
                if entry not in flags:
                    flags.append(entry)
        for flag in structural:
            if flag not in flags:
                flags.append(flag)
        verdicts = {arm: evaluations[arm]["verdict"] for arm in arms}
        discordant = len(set(verdicts.values())) > 1
        case = {
            "scenario_id": case_id,
            "kind": kind,
            "expected": expected,
            "required_actions": list(required),
            "status": status,
            "flags": flags,
            "arms": evaluations,
            "pair": {"discordant": discordant and status == "paired"},
        }
        cases.append(case)
        if status == "paired":
            paired_cases.append(case)

    failed_checks = sum(row["failed_checks"] for row in by_arm.values())
    paired_summary = {
        "count": len(paired_cases),
        "discordant": sum(case["pair"]["discordant"] for case in paired_cases),
        "by_kind": {},
        "comparisons": {},
    }
    for case in paired_cases:
        entry = paired_summary["by_kind"].setdefault(
            case["kind"], {"scenarios": 0, "discordant": 0})
        entry["scenarios"] += 1
        if case["pair"]["discordant"]:
            entry["discordant"] += 1
    verdict_fields = ("appropriate", "avoidable", "missed", "wrong_intervention", "unknown")
    paired_counts = {arm: {field: 0 for field in verdict_fields} for arm in arms}
    for case in paired_cases:
        for arm in arms:
            paired_counts[arm][case["arms"][arm]["verdict"]] += 1
    for left in range(len(arms)):
        for right in range(left + 1, len(arms)):
            first, second = arms[left], arms[right]
            comparison = {
                "paired": len(paired_cases),
                "discordant": sum(
                    case["arms"][first]["verdict"] != case["arms"][second]["verdict"]
                    for case in paired_cases
                ),
            }
            for field in verdict_fields:
                comparison[f"{field}_delta"] = (
                    paired_counts[second][field] - paired_counts[first][field])
            paired_summary["comparisons"][f"{first}->{second}"] = comparison

    retained_cases = [case["scenario_id"] for case in cases if case["status"] == "retained"]
    summary = {
        "scenarios": len(cases),
        "paired_scenarios": len(paired_cases),
        "retained_scenarios": len(retained_cases),
        "failed_checks": failed_checks,
        "retained_cases": retained_cases,
        "by_arm": by_arm,
        "paired": paired_summary,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": REPORT_KIND,
        "scope": SCOPE,
        "offline": True,
        "redacted": True,
        "arms": arms,
        "summary": summary,
        "cases": cases,
    }


def _load(path):
    if path == "-":
        return json.load(sys.stdin)
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Offline matched evaluator for avoidable and missed interventions.")
    parser.add_argument("input", nargs="?", default="-",
                        help="JSON fixture path, or - for stdin")
    args = parser.parse_args(argv)
    try:
        document = _load(args.input)
    except OSError:
        sys.stderr.write("error: cannot read evaluation input\n")
        return 2
    except (ValueError, TypeError):
        sys.stderr.write("error: invalid evaluation input\n")
        return 2
    try:
        report = evaluate(document)
    except (ValueError, TypeError) as error:
        sys.stderr.write(f"error: {error}\n")
        return 2
    sys.stdout.write(json.dumps(
        report, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
