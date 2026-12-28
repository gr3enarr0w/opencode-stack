#!/usr/bin/env python3
"""Read-only diagnostics and matched-workflow comparison for OpenCode Code Mode.

This module does not enable Code Mode, change permissions, call a model, or
contact a service.  It normalizes the native tool surface reported by an
OpenCode fixture, records per-operation workflow outcomes, checks partial-result
reporting, and compares paired runs only when their fixture input and policy
digests match.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path


CONFIG_LIMIT = 1024 * 1024
_CODE_MODE_NAMES = frozenset({
    "codemode",
    "code_mode",
    "code-mode",
    "code_mode_execute",
    "execute_code_mode",
    "execute_code",
    "run_code",
    "code_execution",
    "programmatic_tool_calling",
    "programmatic_tools",
})
_CODE_PARAMS = frozenset({
    "code", "script", "source", "program", "javascript", "typescript", "python",
})
_CODE_MODE_DESCRIPTION = re.compile(
    r"\bcode[\s_-]*mode\b"
    r"|\bprogrammatic\s+tool"
    r"|\bcall\s+tools?\s+(?:from|in)\s+(?:code|a\s+script)\b"
    r"|\b(?:execute|run)\s+(?:javascript|typescript|python|code)\b",
    re.IGNORECASE,
)
_DENIED_TEXT = re.compile(
    r"permission\.rejected"
    r"|\bpermission\s+denied\b"
    r"|\bnot\s+permitted\b"
    r"|\bnot\s+allowed\b"
    r"|\baccess\s+denied\b"
    r"|\bdenied\b(?!\.\w)",
    re.IGNORECASE,
)

CANDIDATE_RESULT_MARKER = "CODE_MODE_CANDIDATE_RESULT:"
_CANDIDATE_PARAMETER_ORDER = (
    "code", "script", "source", "program", "javascript", "typescript", "python",
)

NATIVE_CONTROLS = (
    "OpenCode evaluates configured permissions per tool operation, including "
    "calls issued together by one assistant response.",
    "Agent-scoped permissions, agent tool visibility, and provider policies "
    "constrain what a session may call without adding a code surface.",
    "Native tool calls can be grouped in one assistant response; independent "
    "reads and checks keep separate permission decisions and result entries.",
    "Per-server MCP codemode:false and plugin tool options: {codemode: false} "
    "keep those tools off a code surface where the profile sets them.",
)

_TRADEOFF = (
    "Fewer model turns can reduce repeated model/tool orchestration overhead, "
    "while grouping calls can increase concurrent resource use and carry more "
    "tool results into the next model request. Per-operation permissions and "
    "denial reporting must still hold for every operation. Fixture timings are "
    "local observations, not production latency, cost, or model-quality proof."
)


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("text", "")))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    if value is None:
        return ""
    return json.dumps(value, sort_keys=True)


def _tool_entries(tools):
    entries = []
    if isinstance(tools, dict):
        for name, spec in tools.items():
            if isinstance(spec, dict):
                function = spec.get("function") if isinstance(spec.get("function"), dict) else spec
                entries.append((
                    str(function.get("name") or name),
                    str(function.get("description") or ""),
                    function.get("parameters") or function.get("inputSchema") or {},
                ))
            else:
                entries.append((str(name), "", {}))
        return entries
    if not isinstance(tools, (list, tuple)):
        return entries
    for item in tools:
        if isinstance(item, str):
            entries.append((item, "", {}))
        elif isinstance(item, dict):
            function = item.get("function") if isinstance(item.get("function"), dict) else item
            name = function.get("name") or item.get("name")
            if not isinstance(name, str) or not name:
                continue
            description = function.get("description") or item.get("description") or ""
            parameters = (
                function.get("parameters")
                or function.get("inputSchema")
                or item.get("parameters")
                or item.get("inputSchema")
                or {}
            )
            entries.append((name, description, parameters))
    return entries


def classify_code_mode_surface(tools):
    """Report whether a runtime tool surface exposes a likely Code Mode tool.

    Detection is deliberately conservative: an exact Code Mode tool name, or a
    generic code/script name with a code-like schema and description.  Absence
    means only that the inspected surface did not match this detector; it is
    not a claim about unobserved runtime features or configuration.
    """
    entries = _tool_entries(tools)
    names = sorted({name for name, _, _ in entries})
    candidates = []
    for name, description, parameters in entries:
        normalized = name.lower().replace(" ", "_")
        properties = {}
        if isinstance(parameters, dict) and isinstance(parameters.get("properties"), dict):
            properties = parameters["properties"]
        parameter_names = sorted(str(key) for key in properties)
        normalized_params = {key.lower() for key in parameter_names}
        name_exact = normalized in _CODE_MODE_NAMES or "code_mode" in normalized or "codemode" in normalized
        code_parameter = bool(normalized_params & _CODE_PARAMS)
        description_match = bool(_CODE_MODE_DESCRIPTION.search(description))
        reason = None
        if name_exact:
            reason = "tool-name"
        elif normalized in {"code", "program", "script", "execute"} and description_match and code_parameter:
            reason = "name-description-schema"
        elif description_match and code_parameter:
            reason = "description-schema"
        if reason:
            candidates.append({
                "name": name,
                "reason": reason,
                "parameters": parameter_names,
            })
    candidates.sort(key=lambda item: item["name"])
    return {
        "status": "candidate" if candidates else "not_exposed",
        "exposed": bool(candidates),
        "candidates": candidates,
        "tools": names,
    }


def _codemode_declarations(config):
    declarations = []

    def walk(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                if not isinstance(key, str):
                    continue
                normalized = key.replace("_", "").replace("-", "").lower()
                if normalized == "codemode":
                    if isinstance(value, (bool, int, float, str)) and len(str(value)) <= 80:
                        shown = value
                    else:
                        shown = "<" + type(value).__name__ + ">"
                    declarations.append({
                        "path": ".".join((*path, key)),
                        "value": shown,
                        "value_type": type(value).__name__,
                    })
                if isinstance(value, (dict, list)):
                    walk(value, (*path, key))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                if isinstance(value, (dict, list)):
                    walk(value, (*path, str(index)))

    walk(config, ())
    return declarations


def profile_diagnostics(config):
    """Summarize static native controls without resolving effective permissions."""
    if not isinstance(config, dict):
        raise ValueError("configuration root must be an object")
    permissions = config.get("permissions")
    root_rules = permissions if isinstance(permissions, list) else []
    actions, effects = set(), set()
    for rule in root_rules:
        if not isinstance(rule, dict):
            continue
        if isinstance(rule.get("action"), str):
            actions.add(rule["action"])
        if isinstance(rule.get("effect"), str):
            effects.add(rule["effect"])
    agents = config.get("agents")
    agent_rules = {}
    if isinstance(agents, dict):
        for name, agent in sorted(agents.items()):
            if not isinstance(agent, dict):
                continue
            rules = agent.get("permissions")
            if isinstance(rules, list):
                agent_rules[str(name)] = len(rules)
    mcp = config.get("mcp")
    mcp_codemode = {}
    if isinstance(mcp, dict) and isinstance(mcp.get("servers"), dict):
        for name, server in sorted(mcp["servers"].items()):
            if isinstance(server, dict) and "codemode" in server:
                value = server["codemode"]
                mcp_codemode[str(name)] = value if isinstance(value, bool) else type(value).__name__
    declarations = _codemode_declarations(config)
    values = [item["value"] for item in declarations]
    if any(value is True for value in values):
        code_mode_status = "declared_enabled"
    elif declarations and all(value is False for value in values):
        code_mode_status = "declared_disabled"
    else:
        code_mode_status = "not_declared"
    return {
        "mode": "code-mode-profile-diagnostics",
        "read_only": True,
        "permissions": {
            "root_rule_count": len(root_rules),
            "root_actions": sorted(actions),
            "root_effects": sorted(effects),
            "agent_rule_counts": agent_rules,
        },
        "mcp_codemode": mcp_codemode,
        "code_mode_declarations": declarations,
        "code_mode_status": code_mode_status,
        "native_controls": list(NATIVE_CONTROLS),
        "unknowns": [
            "Absence of codemode keys in static config does not show the runtime "
            "tool list; use the native integration probe.",
            "Configured permission rules are not a complete effective permission "
            "list; native defaults, precedence, and runtime approvals are separate.",
            "This summary does not verify model compliance, code-sandbox behavior, "
            "MCP Code Mode, or hosted service behavior.",
        ],
    }


def is_denied(text):
    """Return whether a tool result reports a permission denial."""
    return bool(_DENIED_TEXT.search(_text(text)))


def _skipped_pairs(skipped):
    pairs = []
    for item in skipped:
        if isinstance(item, dict):
            label = item.get("label") or item.get("name") or item.get("operation") or "unnamed check"
            reason = item.get("reason") or item.get("status") or "unavailable"
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            label, reason = item
        else:
            label, reason = item, "unavailable"
        label, reason = str(label).strip(), str(reason).strip()
        if not label:
            raise ValueError("a skipped check needs a label")
        pairs.append((label, reason or "unavailable"))
    return pairs


def partial_result_text(completed, skipped):
    """Format a partial result that names completed work and skipped checks."""
    done = [str(item).strip() for item in completed if str(item).strip()]
    missing = _skipped_pairs(skipped)
    completed_text = ", ".join(done) if done else "none"
    skipped_text = (
        ", ".join(f"{label} ({reason})" for label, reason in missing)
        if missing
        else "none"
    )
    return f"Completed: {completed_text}. Skipped: {skipped_text}."


def _listed_item_present(section, item):
    cursor = 0
    while True:
        index = section.find(item, cursor)
        if index < 0:
            return False
        before = section[:index].rstrip()
        after = section[index + len(item):].lstrip()
        if (not before or before.endswith(",")) and (
            not after or after.startswith(",") or after.startswith(".")
        ):
            return True
        cursor = index + 1


def validate_partial_result(text, completed, skipped):
    """Check that text names every completed item and every skipped check/reason."""
    if not isinstance(text, str) or "Completed:" not in text or "Skipped:" not in text:
        return False
    _, _, remainder = text.partition("Completed:")
    completed_section, separator, skipped_section = remainder.partition("Skipped:")
    if not separator:
        return False
    completed_items = [str(item).strip() for item in completed if str(item).strip()]
    skipped_pairs = _skipped_pairs(skipped)
    for label in completed_items:
        if not _listed_item_present(completed_section, label):
            return False
    for label, reason in skipped_pairs:
        if f"{label} ({reason})" not in skipped_section:
            return False
    if not completed_items and "none" not in completed_section:
        return False
    if not skipped_pairs and "none" not in skipped_section:
        return False
    return True


def digest_json(value):
    """Return a stable digest for matched fixture inputs or policies."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _schema_default(property_schema, name=""):
    if not isinstance(property_schema, dict):
        return ""
    enum = property_schema.get("enum")
    if isinstance(enum, list) and enum:
        for preferred in ("javascript", "typescript", "js", "ts", "python"):
            for item in enum:
                if str(item).lower() == preferred:
                    return item
        return enum[0]
    default = property_schema.get("default")
    if isinstance(default, (str, int, float, bool, list, dict)):
        return default
    kind = property_schema.get("type")
    if kind in ("integer", "number"):
        return 0
    if kind == "boolean":
        return False
    if kind == "array":
        return []
    if kind == "object":
        return {}
    if str(name).lower() in ("language", "lang"):
        return "javascript"
    return ""


def code_call_arguments(spec, code):
    """Build schema-shaped arguments that submit ``code`` to a candidate tool.

    Only the code-like parameter and required fields are supplied.  Unknown
    candidate contracts fail instead of being guessed.
    """
    if not isinstance(spec, dict):
        raise ValueError("candidate tool schema must be an object")
    parameters = spec.get("parameters") if isinstance(spec.get("parameters"), dict) else spec
    properties = parameters.get("properties") if isinstance(parameters, dict) else None
    if not isinstance(properties, dict):
        raise ValueError("candidate tool schema has no object properties")
    by_lower = {str(name).lower(): name for name in properties}
    code_key = next(
        (by_lower[name] for name in _CANDIDATE_PARAMETER_ORDER if name in by_lower),
        None,
    )
    if code_key is None:
        raise ValueError("candidate tool schema has no code-like parameter")
    arguments = {code_key: str(code)}
    required = parameters.get("required", [])
    if not isinstance(required, list):
        required = []
    for name in required:
        if name in arguments:
            continue
        if name not in properties:
            raise ValueError(f"required candidate parameter {name!r} is not described by the schema")
        arguments[name] = _schema_default(properties[name], name)
    return arguments


def parse_candidate_result(text):
    """Extract the fixture's structured result from a Code Mode tool result."""
    content = _text(text)
    marker = CANDIDATE_RESULT_MARKER
    index = content.rfind(marker)
    if index < 0:
        raise ValueError("candidate result marker missing")
    tail = content[index + len(marker):].lstrip()
    decoder = json.JSONDecoder()
    try:
        value, _ = decoder.raw_decode(tail)
    except json.JSONDecodeError as error:
        start = tail.find("{")
        unescaped = tail[start:].replace('\\"', '"') if start >= 0 else ""
        try:
            value, _ = decoder.raw_decode(unescaped)
        except json.JSONDecodeError:
            raise ValueError(f"invalid candidate result JSON: {error.msg}") from None
    if not isinstance(value, dict):
        raise ValueError("candidate result must be an object")
    return value


def summarize_run(
    arm,
    records,
    *,
    wall_latency_ms,
    final_output,
    transcript_bytes=0,
    input_digest="",
    policy_digest="",
    status="completed",
    notes=None,
):
    """Summarize model turns, timing, and output size from fixture records."""
    if not isinstance(records, list):
        raise ValueError("records must be a list")
    valid_records = [record for record in records if isinstance(record, dict)]
    model_latency_us = 0
    model_output_bytes = 0
    observed_results = 0
    denied_results = 0
    tool_output_bytes = 0
    for record in valid_records:
        started = record.get("started_ns")
        ended = record.get("ended_ns")
        if isinstance(started, int) and isinstance(ended, int) and ended >= started:
            model_latency_us += ended - started
        output_bytes = 0
        for field in ("output_text", "output_args_text"):
            value = record.get(field)
            if isinstance(value, str):
                output_bytes += len(value.encode("utf-8"))
        if not output_bytes and isinstance(record.get("output_bytes"), int):
            output_bytes = max(0, record["output_bytes"])
        model_output_bytes += output_bytes
        results = record.get("tool_results")
        if isinstance(results, list):
            observed_results += len(results)
            denied_results += sum(1 for item in results if is_denied(item))
            tool_output_bytes += sum(len(_text(item).encode("utf-8")) for item in results)
    final_text = _text(final_output)
    wall = max(0.0, float(wall_latency_ms))
    return {
        "arm": str(arm),
        "status": str(status),
        "model_turns": len(valid_records),
        "model_latency_ms": round(model_latency_us / 1_000_000, 3),
        "wall_latency_ms": round(wall, 3),
        "final_output_bytes": len(final_text.encode("utf-8")),
        "model_output_bytes": model_output_bytes,
        "tool_output_bytes": tool_output_bytes,
        "transcript_bytes": max(0, int(transcript_bytes)),
        "observed_tool_results": observed_results,
        "denied_tool_results": denied_results,
        "input_digest": str(input_digest),
        "policy_digest": str(policy_digest),
        "notes": list(notes or []),
    }


def _delta(reference, candidate, key):
    left, right = reference.get(key), candidate.get(key)
    if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
        return None
    difference = right - left
    if isinstance(left, int) and isinstance(right, int):
        return difference
    return round(float(difference), 3)


def compare_runs(reference, candidate):
    """Compare two summaries only when their inputs and policies match."""
    if not isinstance(reference, dict) or not isinstance(candidate, dict):
        return {"status": "not_comparable", "reason": "summary must be an object"}
    for key in ("input_digest", "policy_digest"):
        if not reference.get(key) or not candidate.get(key):
            return {"status": "not_comparable", "reason": f"missing {key}"}
        if reference[key] != candidate[key]:
            return {
                "status": "not_comparable",
                "reason": f"{key} mismatch",
                "reference": reference.get("arm"),
                "candidate": candidate.get("arm"),
            }
    keys = (
        "model_turns",
        "model_latency_ms",
        "wall_latency_ms",
        "final_output_bytes",
        "model_output_bytes",
        "tool_output_bytes",
        "transcript_bytes",
    )
    missing = [key for key in keys if reference.get(key) is None or candidate.get(key) is None]
    if missing:
        return {
            "status": "not_comparable",
            "reason": "missing metrics: " + ", ".join(missing),
            "reference": reference.get("arm"),
            "candidate": candidate.get("arm"),
        }
    invalid = [
        key for key in keys
        if not all(
            isinstance(summary.get(key), (int, float))
            and not isinstance(summary.get(key), bool)
            for summary in (reference, candidate)
        )
    ]
    if invalid:
        return {
            "status": "not_comparable",
            "reason": "invalid metrics: " + ", ".join(invalid),
            "reference": reference.get("arm"),
            "candidate": candidate.get("arm"),
        }
    deltas = {key: _delta(reference, candidate, key) for key in keys}

    def signed(value):
        return f"{value:+d}" if isinstance(value, int) else f"{value:+g}"

    summary = (
        f"{candidate.get('arm')} used {candidate.get('model_turns')} model turns "
        f"vs {reference.get('arm')} {reference.get('model_turns')} "
        f"({signed(deltas['model_turns'])}); wall latency "
        f"{candidate.get('wall_latency_ms')} ms vs {reference.get('wall_latency_ms')} ms "
        f"({signed(deltas['wall_latency_ms'])} ms); final output "
        f"{candidate.get('final_output_bytes')} bytes vs "
        f"{reference.get('final_output_bytes')} bytes "
        f"({signed(deltas['final_output_bytes'])} bytes); model output "
        f"{candidate.get('model_output_bytes')} bytes vs "
        f"{reference.get('model_output_bytes')} bytes "
        f"({signed(deltas['model_output_bytes'])} bytes); tool output "
        f"{candidate.get('tool_output_bytes')} bytes vs "
        f"{reference.get('tool_output_bytes')} bytes "
        f"({signed(deltas['tool_output_bytes'])} bytes)."
    )
    return {
        "status": "comparable",
        "reference": reference.get("arm"),
        "candidate": candidate.get("arm"),
        "input_digest": reference["input_digest"],
        "policy_digest": reference["policy_digest"],
        "deltas": deltas,
        "summary": summary,
        "tradeoff": _TRADEOFF,
    }


def availability_report(static_profile, runtime_surfaces):
    """Combine static config diagnostics with observed runtime tool surfaces."""
    exposed = any(bool(surface.get("exposed")) for surface in runtime_surfaces)
    candidates = []
    tools = set()
    for surface in runtime_surfaces:
        tools.update(surface.get("tools", []))
        candidates.extend(surface.get("candidates", []))
    unique_candidates = {}
    for item in candidates:
        unique_candidates[(item.get("name"), item.get("reason"))] = item
    candidates = [unique_candidates[key] for key in sorted(unique_candidates)]
    return {
        "status": "candidate_exposed" if exposed else "not_exposed",
        "exposed": exposed,
        "candidates": candidates,
        "observed_tools": sorted(tools),
        "static_profile_status": static_profile.get("code_mode_status"),
        "static_code_mode_declarations": static_profile.get("code_mode_declarations", []),
        "limits": [
            "Detection reports only the inspected runtime tool surface.",
            "A candidate tool is not proof of an equivalent workflow, sandbox behavior, "
            "or permission inheritance by name alone; its invocation contract must be exercised "
            "and checked separately.",
            "Absence means this fixture did not observe a matching tool; it does not prove "
            "that another profile, MCP server, plugin, or future version cannot expose one.",
        ],
    }


def _read_config(path):
    raw = Path(path).read_bytes()
    if len(raw) > CONFIG_LIMIT:
        raise ValueError("configuration exceeds read-only size limit")
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("configuration root must be an object")
    return value


def _read_summary(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("summary root must be an object")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    profile_parser = subparsers.add_parser(
        "profile", help="Summarize static native controls and Code Mode declarations"
    )
    profile_parser.add_argument("config", type=Path)
    compare_parser = subparsers.add_parser(
        "compare", help="Compare two matched run summaries"
    )
    compare_parser.add_argument("reference", type=Path)
    compare_parser.add_argument("candidate", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "profile":
            result = profile_diagnostics(_read_config(args.config))
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        reference = _read_summary(args.reference)
        candidate = _read_summary(args.candidate)
        result = compare_runs(reference, candidate)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["status"] == "comparable" else 1
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as error:
        print(f"code_mode: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
