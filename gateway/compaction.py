"""Offline diagnostics for native OpenCode compaction continuity (#447).

This module does not start OpenCode, LiteLLM, or a provider. It audits
compaction/budget settings, reports routed model ceilings and configured
triggers, preserves legacy migration settings as visible data, accounts summary
calls/tokens including abandoned attempts, and evaluates guarded task-state
continuity (continue, recover from a durable checkpoint, or safe stop).
Scripted fixture usage is not a tokenizer measurement or proof that the
installed binary enforces a setting.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
from pathlib import Path
import re
import sys

VERSION = 1
DEFAULT_BUFFER_PERCENT = 30
LEGACY_COMPACTION_KEYS = ("tail_turns", "prune")
KNOWN_COMPACTION_KEYS = frozenset(("auto", "buffer", "keep", "tail_turns", "prune"))
SUMMARIZING_STAGES = frozenset(("summary", "compaction"))
SUMMARIZING_KINDS = frozenset(("summary", "compaction"))
CONTINUITY_FIELDS = ("goal", "constraints", "active_jobs", "next_action")
CONTINUITY_PROMPT_HEADER = "Continuity recovery checkpoint."

_BUFFER_PERCENT = re.compile(r"([0-9]{1,2})%")


def _positive_int(value):
    return type(value) is int and value > 0


def _nonnegative_int(value):
    return type(value) is int and value >= 0


def _config_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [f"<{len(value)} items>"]
    if isinstance(value, Mapping):
        return {f"<{len(value)} keys>": True}
    return f"<{type(value).__name__}>"


def parse_buffer_percent(value):
    """Parse an OpenCode percentage reserve such as ``"30%"``."""
    if not isinstance(value, str):
        return None
    match = _BUFFER_PERCENT.fullmatch(value.strip())
    if match is None:
        return None
    percent = int(match.group(1))
    return percent if 0 <= percent < 100 else None


def _checkpoint_fields(checkpoint):
    if not isinstance(checkpoint, Mapping):
        return None, ["invalid_checkpoint"]
    problems = []
    fields = {}
    for field in CONTINUITY_FIELDS:
        if field not in checkpoint:
            problems.append(f"missing_{field}")
            continue
        value = checkpoint[field]
        if not isinstance(value, str):
            problems.append(f"invalid_{field}")
            continue
        cleaned = value.strip()
        if not cleaned:
            problems.append(f"empty_{field}")
            continue
        fields[field] = cleaned
    return (fields if not problems else None), problems


def continuity_checkpoint(checkpoint):
    """Validate a durable task checkpoint for guarded continuity recovery."""
    fields, problems = _checkpoint_fields(checkpoint)
    return {
        "valid": not problems,
        "fields": fields or {},
        "problems": problems,
    }


def build_recovery_prompt(checkpoint):
    """Build a user prompt that restores all four saved task fields.

    The prompt is plain task state supplied to the next model request. It does
    not rely on hidden model state or on the provider inventing omitted fields.
    """
    report = continuity_checkpoint(checkpoint)
    if not report["valid"]:
        raise ValueError(
            "checkpoint is incomplete: " + ", ".join(report["problems"])
        )
    fields = report["fields"]
    return "\n".join((
        f"{CONTINUITY_PROMPT_HEADER} Restore the saved task state before continuing.",
        f"Goal: {fields['goal']}",
        f"Constraints: {fields['constraints']}",
        f"Active jobs: {fields['active_jobs']}",
        f"Next step: {fields['next_action']}",
        "Return the restored task state JSON after confirming every item.",
    ))


def continuity_decision(checkpoint, observed):
    """Decide whether to continue, recover from the checkpoint, or stop safely.

    ``observed`` records field presence proven in the next request (not in a
    reply claim). A missing field never produces ``continue``. Recovery is only
    requested when the durable checkpoint contains all four non-empty fields;
    otherwise the only safe action is ``stop``.
    """
    if not isinstance(observed, Mapping):
        raise ValueError("observed must be a mapping of task fields to booleans")
    present = {
        field: observed.get(field) is True for field in CONTINUITY_FIELDS
    }
    missing = [field for field in CONTINUITY_FIELDS if not present[field]]
    report = continuity_checkpoint(checkpoint)
    if not missing:
        return {
            "action": "continue",
            "safe_to_continue": True,
            "fields": present,
            "missing": [],
            "checkpoint_valid": report["valid"],
            "checkpoint_problems": report["problems"],
            "recovery_prompt": None,
        }
    if not report["valid"]:
        return {
            "action": "stop",
            "safe_to_continue": False,
            "fields": present,
            "missing": missing,
            "checkpoint_valid": False,
            "checkpoint_problems": report["problems"],
            "recovery_prompt": None,
            "reason": "checkpoint_incomplete",
        }
    return {
        "action": "recover",
        "safe_to_continue": False,
        "fields": present,
        "missing": missing,
        "checkpoint_valid": True,
        "checkpoint_problems": [],
        "recovery_prompt": build_recovery_prompt(checkpoint),
    }


def _model_report(alias, model, buffer_percent):
    problems = []
    if not isinstance(model, Mapping):
        return {
            "alias": alias,
            "configured_limit": None,
            "effective_input": None,
            "input_defaulted_to_context": False,
            "input_capped_to_context": False,
            "fit_ceiling": None,
            "buffer_trigger": None,
            "effective_trigger": None,
            "problems": ["invalid_model"],
        }

    limit = model.get("limit")
    configured = {"context": None, "input": None, "output": None}
    if limit is None:
        problems.append("missing_limit")
        return {
            "alias": alias,
            "configured_limit": configured,
            "effective_input": None,
            "input_defaulted_to_context": False,
            "input_capped_to_context": False,
            "fit_ceiling": None,
            "buffer_trigger": None,
            "effective_trigger": None,
            "problems": problems,
        }
    if not isinstance(limit, Mapping):
        problems.append("invalid_limit")
        return {
            "alias": alias,
            "configured_limit": None,
            "effective_input": None,
            "input_defaulted_to_context": False,
            "input_capped_to_context": False,
            "fit_ceiling": None,
            "buffer_trigger": None,
            "effective_trigger": None,
            "problems": problems,
        }

    for field in ("context", "input", "output"):
        if field in limit:
            value = limit[field]
            if _positive_int(value):
                configured[field] = value
            else:
                problems.append(f"invalid_{field}_limit")
        elif field == "context":
            problems.append("missing_context_limit")
        elif field == "output":
            problems.append("missing_output_limit")

    context = configured["context"]
    output = configured["output"]
    input_configured = configured["input"]
    effective_input = None
    input_defaulted = False
    input_capped = False
    fit_ceiling = None
    buffer_trigger = None
    effective_trigger = None

    if context is not None:
        if input_configured is None:
            effective_input = context
            input_defaulted = "input" not in limit
        else:
            effective_input = min(input_configured, context)
            input_capped = input_configured > context
            if input_capped:
                problems.append("input_exceeds_context")

        if buffer_percent is not None:
            buffer_trigger = (effective_input * (100 - buffer_percent)) // 100

        if output is not None:
            if output >= context:
                problems.append("output_not_below_context")
            else:
                fit_ceiling = min(effective_input, context - output)
                if fit_ceiling <= 0:
                    fit_ceiling = None
                    problems.append("no_fit_capacity")
                elif buffer_trigger is not None:
                    effective_trigger = min(buffer_trigger, fit_ceiling)

    return {
        "alias": alias,
        "configured_limit": configured,
        "effective_input": effective_input,
        "input_defaulted_to_context": input_defaulted,
        "input_capped_to_context": input_capped,
        "fit_ceiling": fit_ceiling,
        "buffer_trigger": buffer_trigger,
        "effective_trigger": effective_trigger,
        "problems": sorted(problems),
    }


def audit(config):
    """Return a redacted diagnostic report for one OpenCode client config."""
    if not isinstance(config, Mapping):
        raise ValueError("config must be a JSON object")

    problems = []
    warnings = []
    compaction_raw = config.get("compaction")
    if isinstance(compaction_raw, Mapping):
        compaction_present = True
        compaction = compaction_raw
    else:
        compaction_present = False
        compaction = {}
        problems.append("missing_compaction" if compaction_raw is None else "invalid_compaction")

    auto = None
    if "auto" in compaction:
        raw_auto = compaction["auto"]
        if type(raw_auto) is bool:
            auto = raw_auto
            auto_state = "configured_true" if auto else "configured_false"
            if not auto:
                warnings.append("auto_compaction_disabled")
        else:
            auto_state = "invalid"
            problems.append("invalid_auto")
    else:
        auto_state = "missing"
        if compaction_present:
            problems.append("missing_auto")

    raw_buffer = compaction.get("buffer") if "buffer" in compaction else None
    buffer_percent = parse_buffer_percent(raw_buffer) if "buffer" in compaction else None
    if "buffer" not in compaction:
        buffer_state = "missing"
        problems.append("missing_buffer")
    elif buffer_percent is None:
        buffer_state = "invalid"
        problems.append("invalid_buffer")
    else:
        buffer_state = "configured"

    keep_tokens = None
    if "keep" in compaction:
        keep = compaction["keep"]
        if not isinstance(keep, Mapping):
            problems.append("invalid_keep")
        elif "tokens" in keep:
            if _positive_int(keep["tokens"]):
                keep_tokens = keep["tokens"]
            else:
                problems.append("invalid_keep_tokens")

    legacy = {}
    for key in LEGACY_COMPACTION_KEYS:
        if key not in compaction:
            legacy[key] = {
                "present": False,
                "value": None,
                "valid": None,
                "runtime_effect": "not_probed",
            }
            continue
        value = compaction[key]
        valid = _nonnegative_int(value) if key == "tail_turns" else type(value) is bool
        if not valid:
            problems.append(f"invalid_{key}")
        legacy[key] = {
            "present": True,
            "value": _config_value(value),
            "valid": valid,
            "runtime_effect": "not_probed",
        }

    keys = sorted(key for key in compaction if isinstance(key, str))
    unknown_keys = sorted(key for key in keys if key not in KNOWN_COMPACTION_KEYS)

    providers = config.get("providers")
    if providers is None:
        providers = config.get("provider")
    models = None
    if isinstance(providers, Mapping):
        gateway = providers.get("local-gateway")
        if isinstance(gateway, Mapping) and isinstance(gateway.get("models"), Mapping):
            models = gateway["models"]

    model_reports = {}
    if models is None or not models:
        problems.append("missing_local_gateway_models")
    else:
        for alias, model in sorted(models.items()):
            if not isinstance(alias, str):
                continue
            report = _model_report(alias, model, buffer_percent)
            model_reports[alias] = report
            for problem in report["problems"]:
                problems.append(f"models.{alias}.{problem}")

    retained_budget = {
        "compaction_keys": keys,
        "buffer": _config_value(raw_buffer) if "buffer" in compaction else None,
        "buffer_percent": buffer_percent,
        "keep_tokens": keep_tokens,
        "tail_turns": legacy["tail_turns"]["value"] if legacy["tail_turns"]["valid"] else None,
        "prune": legacy["prune"]["value"] if legacy["prune"]["valid"] else None,
        "legacy_keys": [key for key in LEGACY_COMPACTION_KEYS if legacy[key]["present"]],
        "unknown_keys": unknown_keys,
    }

    return {
        "version": VERSION,
        "ok": not problems,
        "model": config.get("model") if isinstance(config.get("model"), str) else None,
        "compaction": {
            "present": compaction_present,
            "auto": auto,
            "auto_state": auto_state,
            "buffer": _config_value(raw_buffer) if "buffer" in compaction else None,
            "buffer_state": buffer_state,
            "buffer_percent": buffer_percent,
            "keep_tokens": keep_tokens,
            "keys": keys,
            "legacy": legacy,
            "unknown_keys": unknown_keys,
        },
        "models": model_reports,
        "retained_budget": retained_budget,
        "problems": sorted(set(problems)),
        "warnings": sorted(set(warnings)),
    }


def migration_audit(defaults, existing):
    """Audit the effective config produced by merge(existing, defaults).

    This mirrors the merge used by ``migrate_profile.py`` without writing files
    or changing either input. The real migration probe in the OpenCode
    integration test exercises the command itself.
    """
    if not isinstance(defaults, Mapping) or not isinstance(existing, Mapping):
        raise ValueError("defaults and existing must be JSON objects")
    try:
        from .migrate_profile import budget_conflicts, merge
    except ImportError:
        from migrate_profile import budget_conflicts, merge

    result = merge(existing, defaults)
    report = audit(result)
    conflicts = [
        {"path": path, "current": _config_value(current), "expected": _config_value(expected)}
        for path, current, expected in budget_conflicts(defaults, result)
    ]
    report["ok"] = report["ok"] and not conflicts
    report["migration"] = {
        "conflicts": conflicts,
        "retained_legacy_settings": [
            key for key in LEGACY_COMPACTION_KEYS
            if key in report["retained_budget"]["legacy_keys"]
        ],
        "retained_budget": report["retained_budget"],
    }
    return report


def _usage_values(row):
    usage = row.get("usage") if isinstance(row, Mapping) else None
    if isinstance(usage, Mapping):
        source = usage
    elif isinstance(row, Mapping) and any(
            key in row for key in (
                "prompt_tokens", "completion_tokens", "total_tokens",
                "input_tokens", "output_tokens",
            )):
        source = row
    else:
        return None, False

    prompt = source.get("prompt_tokens", source.get("input_tokens"))
    completion = source.get("completion_tokens", source.get("output_tokens"))
    if not (_nonnegative_int(prompt) and _nonnegative_int(completion)):
        return None, False
    total = prompt + completion
    explicit_total = source.get("total_tokens")
    inconsistent = (
        "total_tokens" in source
        and _nonnegative_int(explicit_total)
        and explicit_total != total
    )
    if _nonnegative_int(explicit_total) and not inconsistent:
        total = explicit_total
    return (prompt, completion, total), inconsistent


def _bucket(rows):
    sums = {"input": 0, "output": 0, "total": 0}
    missing = 0
    inconsistent = 0
    for row in rows:
        values, mismatch = _usage_values(row)
        if mismatch:
            inconsistent += 1
        if values is None:
            missing += 1
            continue
        sums["input"] += values[0]
        sums["output"] += values[1]
        sums["total"] += values[2]
    complete = missing == 0
    return {
        "calls": len(rows),
        "missing_usage_calls": missing,
        "inconsistent_total_calls": inconsistent,
        "tokens": dict(sums) if complete else None,
        "known_tokens": dict(sums),
    }


def _normalize_call(row):
    stage = row.get("stage")
    kind = row.get("kind")
    stage = stage.lower() if isinstance(stage, str) else None
    kind = kind.lower() if isinstance(kind, str) else None
    is_summary = stage in SUMMARIZING_STAGES or kind in SUMMARIZING_KINDS

    background_value = row.get("background")
    if type(background_value) is bool:
        background = background_value
    elif kind == "background" or stage == "background":
        background = True
    else:
        background = None

    raw_unused = row.get("unused")
    unused = raw_unused if type(raw_unused) is bool else None
    raw_used = row.get("used")
    used_flag = raw_used if type(raw_used) is bool else None
    conflict = unused is True and used_flag is True
    if conflict:
        usage_class = "unknown"
    elif unused is True or used_flag is False:
        usage_class = "abandoned"
    elif used_flag is True:
        usage_class = "used"
    else:
        usage_class = "unknown"
    return {
        "summary": is_summary,
        "background": background,
        "usage_class": usage_class,
        "conflict": conflict,
    }


def summary_accounting(records):
    """Count summary calls and tokens, retaining abandoned attempts."""
    if isinstance(records, Mapping):
        if isinstance(records.get("calls"), (list, tuple)):
            records = records["calls"]
        elif isinstance(records.get("upstream"), (list, tuple)):
            records = records["upstream"]
    if not isinstance(records, (list, tuple)):
        raise ValueError("records must be a list of JSON objects")

    rows = []
    invalid = 0
    conflicts = 0
    for record in records:
        if not isinstance(record, Mapping):
            invalid += 1
            continue
        normalized = _normalize_call(record)
        if normalized["conflict"]:
            conflicts += 1
        rows.append((record, normalized))

    summaries = [(row, norm) for row, norm in rows if norm["summary"]]
    used = [(row, norm) for row, norm in summaries if norm["usage_class"] == "used"]
    abandoned = [(row, norm) for row, norm in summaries if norm["usage_class"] == "abandoned"]
    unknown = [(row, norm) for row, norm in summaries if norm["usage_class"] == "unknown"]
    background_summaries = [
        (row, norm) for row, norm in summaries if norm["background"] is True
    ]
    background_abandoned = [
        (row, norm) for row, norm in background_summaries
        if norm["usage_class"] == "abandoned"
    ]
    background_rows = [
        row for row, norm in rows if norm["background"] is True
    ]

    summary_bucket = _bucket([row for row, _ in summaries])
    summary_report = {
        **summary_bucket,
        "used_calls": len(used),
        "used": _bucket([row for row, _ in used]),
        "abandoned_calls": len(abandoned),
        "abandoned": _bucket([row for row, _ in abandoned]),
        "background_calls": len(background_summaries),
        "background": _bucket([row for row, _ in background_summaries]),
        "background_abandoned_calls": len(background_abandoned),
        "background_abandoned": _bucket([row for row, _ in background_abandoned]),
        "unknown_reuse_calls": len(unknown),
        "unknown_reuse": _bucket([row for row, _ in unknown]),
        "missing_background_metadata_calls": sum(
            1 for _, norm in summaries if norm["background"] is None
        ),
    }

    usage_complete = summary_report["missing_usage_calls"] == 0
    inconsistent_total = sum(
        _bucket([row])["inconsistent_total_calls"] for row, _ in rows
    )
    return {
        "version": VERSION,
        "complete": (invalid == 0 and conflicts == 0
                     and usage_complete and inconsistent_total == 0),
        "all_calls": _bucket([row for row, _ in rows]),
        "summary": summary_report,
        "background": {
            "calls": len(background_rows),
            "requests": _bucket(background_rows),
        },
        "problems": {
            "invalid_records": invalid,
            "conflicting_reuse_evidence": conflicts,
            "inconsistent_total_usage": inconsistent_total,
        },
    }


def _read_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream)


def _read_records(path):
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        rows = []
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"invalid JSONL at line {number}: {error.msg}") from error
            if not isinstance(value, dict):
                raise ValueError(f"JSONL line {number} is not an object")
            rows.append(value)
        return rows
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        if isinstance(data.get("calls"), list):
            return data["calls"]
        if isinstance(data.get("upstream"), list):
            return data["upstream"]
    raise ValueError("accounting input must be a JSON call array, JSONL, or an object with calls/upstream")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    audit_parser = subcommands.add_parser("audit", help="audit an OpenCode client config")
    audit_parser.add_argument(
        "config",
        nargs="?",
        type=Path,
        default=Path(__file__).resolve().parent / "opencode/opencode.json",
    )
    accounting_parser = subcommands.add_parser(
        "accounting", help="account summary calls/tokens from fixture call records"
    )
    accounting_parser.add_argument("records", type=Path)
    migrate_parser = subcommands.add_parser(
        "migrate", help="audit retained compaction budget after migration merge"
    )
    migrate_parser.add_argument("--defaults", required=True, type=Path)
    migrate_parser.add_argument("--existing", required=True, type=Path)
    continuity_parser = subcommands.add_parser(
        "continuity",
        help="decide continue, recover, or safe stop from checkpoint and observed fields",
    )
    continuity_parser.add_argument("evidence", type=Path)
    args = parser.parse_args(argv)

    try:
        if args.command == "audit":
            report = audit(_read_json(args.config))
            print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
            return 0 if report["ok"] else 1
        if args.command == "migrate":
            report = migration_audit(_read_json(args.defaults), _read_json(args.existing))
            print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
            return 0 if report["ok"] else 1
        if args.command == "continuity":
            evidence = _read_json(args.evidence)
            if not isinstance(evidence, Mapping):
                raise ValueError("continuity input must be a JSON object")
            observed = evidence.get(
                "observed",
                evidence.get("observed_fields", evidence.get("fields")),
            )
            if not isinstance(observed, Mapping):
                raise ValueError("continuity input requires an observed object")
            report = continuity_decision(evidence.get("checkpoint"), observed)
            print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
            return 0 if report["action"] == "continue" else 1
        report = summary_accounting(_read_records(args.records))
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
        return 0 if report["complete"] else 1
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        print(f"compaction: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
