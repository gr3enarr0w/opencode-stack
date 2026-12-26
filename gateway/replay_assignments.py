"""Compare decision models and Resume modes for assignment routing on loopback."""

import argparse
from collections import Counter
from functools import cache
from http.client import HTTPException
import json
from urllib.request import ProxyHandler, build_opener

from assignment_cases import ORIGINAL, FRESH
from assignment_rubric import question
from compare_local_classifiers import NoRedirect, endpoint
from replay_auto import ask, grade, input_sha256

PANELS = (("original", ORIGINAL), ("fresh", FRESH))
MODES = (("resume", True), ("four", False))


def summarize(rows):
    groups, by_expected, role_tiers = {}, {}, {}
    raw_actions, tiers = Counter(), Counter()
    for row in rows:
        grade_value = row["grade"]
        role = row["role"]
        tier = row["resolved"] or "unknown"
        groups.setdefault(role, Counter())[grade_value] += 1
        by_expected.setdefault(row["expected"], Counter())[grade_value] += 1
        role_tiers.setdefault(role, Counter())[tier] += 1
        raw_actions[row["raw"] or "unknown"] += 1
        tiers[tier] += 1
    missed = sorted(
        row["id"] for row in rows if row["grade"] == "missed_escalation"
    )
    return {
        "by_role": groups,
        "by_tier": by_expected,
        "by_expected_tier": by_expected,
        "role_tiers": role_tiers,
        "tiers": tiers,
        "raw_actions": raw_actions,
        "errors": sorted(row["id"] for row in rows if row["error"]),
        "missed_escalations": missed,
        "missed_escalation_ids": missed,
        "repeated_over": sorted(
            role for role, counts in groups.items() if counts["over"] > 1
        ),
        "repeated_under": sorted(
            role for role, counts in groups.items()
            if counts["under"] + counts["missed_escalation"] > 1
        ),
        "repeated_missed_escalation": sorted(
            role for role, counts in groups.items() if counts["missed_escalation"] > 1
        ),
    }


def evaluate(cases, classify, resume):
    # Fresh changed-scope turns can reference the original assignments.
    prompts = {case.id: case.prompt for case in ORIGINAL}
    prompts.update({case.id: case.prompt for case in cases})
    rows = []
    for case in cases:
        raw = resolved = error = None
        digest = input_sha256(
            dict(state=case.prompt, questions={"tier": question(resume)})
        )
        try:
            raw = classify(case.prompt, resume)
            if raw == "RESUME":
                if case.parent in prompts:
                    resolved = classify(prompts[case.parent], False)
            else:
                resolved = raw
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
            error = type(exc).__name__
        action = "classify"
        if raw == "RESUME":
            action = "resumed" if resolved else "unresolved"
        rows.append(dict(id=case.id, parent=case.parent, role=case.role,
                         expected=case.expected, raw=raw, action=action,
                         resolved=resolved, grade=grade(case.expected, resolved),
                         error=error, input_sha256=digest))
    return dict(matches=sum(r["grade"] == "match" for r in rows), total=len(rows),
                rows=rows, summary=summarize(rows))


def paired(runs, unavailable=()):
    """Compare models on identical inputs and separate mode effects."""
    models = list(dict.fromkeys(run["model"] for run in runs))
    panels = list(dict.fromkeys(
        panel for run in runs for panel in run["results"]
    ))
    modes = list(dict.fromkeys(
        mode for run in runs for panel in run["results"]
        for mode in run["results"][panel]
    ))
    by_panel_mode, mismatches = {}, []
    for panel in panels:
        for mode in modes:
            entries = [
                run for run in runs
                if panel in run["results"] and mode in run["results"][panel]
            ]
            row_maps = {
                run["model"]: {
                    row["id"]: row for row in run["results"][panel][mode]["rows"]
                }
                for run in entries
            }
            group_models = list(dict.fromkeys(run["model"] for run in entries))
            digests, input_ids = {}, []
            for run in entries:
                for row in run["results"][panel][mode]["rows"]:
                    if row["id"] not in input_ids:
                        input_ids.append(row["id"])
                    digests.setdefault(row["id"], set()).add(row.get("input_sha256"))
            for model in group_models:
                present = set(row_maps[model])
                for case_id in input_ids:
                    if case_id not in present:
                        digests.setdefault(case_id, set()).add(None)
            variant_mismatches = sorted(
                case_id for case_id, values in digests.items() if len(values) > 1
            )
            mismatches.extend(
                {"panel": panel, "mode": mode, "id": case_id}
                for case_id in variant_mismatches
            )
            disagreements = []
            for case_id in input_ids:
                rows_for_case = {
                    model: rows.get(case_id) for model, rows in row_maps.items()
                }
                raw = {model: row.get("raw") for model, row in rows_for_case.items()}
                resolved = {
                    model: row.get("resolved") for model, row in rows_for_case.items()
                }
                if len(set(raw.values())) < 2 and len(set(resolved.values())) < 2:
                    continue
                present = [row for row in rows_for_case.values() if row]
                disagreements.append({
                    "id": case_id,
                    "role": present[0]["role"] if present else None,
                    "expected": present[0]["expected"] if present else None,
                    "raw": raw,
                    "resolved": resolved,
                    "grade": {
                        model: row and row.get("grade")
                        for model, row in rows_for_case.items()
                    },
                    "error": {
                        model: row and row.get("error")
                        for model, row in rows_for_case.items()
                    },
                })
            by_panel_mode[f"{panel}:{mode}"] = {
                "panel": panel,
                "mode": mode,
                "models": group_models,
                "inputs_identical": not variant_mismatches,
                "input_mismatches": variant_mismatches,
                "failures": {
                    model: sorted(
                        case_id for case_id, row in rows.items() if row.get("error")
                    )
                    for model, rows in row_maps.items()
                },
                "model_disagreements": disagreements,
                "missed_escalations": {
                    model: sorted(
                        case_id for case_id, row in rows.items()
                        if row.get("grade") == "missed_escalation"
                    )
                    for model, rows in row_maps.items()
                },
                "repeated_over": {
                    run["model"]: run["results"][panel][mode]["summary"]["repeated_over"]
                    for run in entries
                },
                "repeated_missed_escalation": {
                    run["model"]: run["results"][panel][mode]["summary"]
                    ["repeated_missed_escalation"]
                    for run in entries
                },
            }
    mode_effects = {}
    for model in models:
        model_runs = [run for run in runs if run["model"] == model]
        effects = {}
        for panel in panels:
            mode_rows = {
                mode: {
                    row["id"]: row
                    for row in run["results"][panel][mode]["rows"]
                }
                for run in model_runs if panel in run["results"]
                for mode in run["results"][panel]
            }
            if "four" not in mode_rows or "resume" not in mode_rows:
                continue
            four_rows, resume_rows = mode_rows["four"], mode_rows["resume"]
            shared = [case_id for case_id in four_rows if case_id in resume_rows]
            effects[panel] = {
                "raw_action_disagreement_ids": [
                    case_id for case_id in shared
                    if four_rows[case_id]["raw"] != resume_rows[case_id]["raw"]
                ],
                "resolved_disagreement_ids": [
                    case_id for case_id in shared
                    if four_rows[case_id]["resolved"] != resume_rows[case_id]["resolved"]
                ],
            }
        mode_effects[model] = effects
    return {
        "available_models": models,
        "unavailable_models": list(unavailable),
        "inputs_identical": not mismatches,
        "input_mismatches": mismatches,
        "failed_models": {
            model: sorted(
                f"{panel}:{mode}:{row['id']}"
                for run in runs if run["model"] == model
                for panel, panel_results in run["results"].items()
                for mode, result in panel_results.items()
                for row in result["rows"] if row.get("error")
            )
            for model in models
        },
        "by_panel_mode": by_panel_mode,
        "mode_effects": mode_effects,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", type=endpoint, default="http://127.0.0.1:11434/v1/systemone")
    parser.add_argument("--model", action="append", required=True,
                        help="Installed local classifier tag; repeat to compare")
    parser.add_argument("--unavailable", action="append", default=[],
                        help="Record missing tag without requesting it")
    args = parser.parse_args()
    if len(set(args.model + args.unavailable)) != len(args.model + args.unavailable):
        parser.error("Each model must appear once")
    runs = []
    for model in args.model:
        opener = build_opener(ProxyHandler({}), NoRedirect())

        # Match the original experiment's per-run request reuse, including
        # repeated confirmations. Each model gets its own cache.
        @cache
        def classify(prompt, resume, _model=model, _opener=opener):
            body = dict(model=_model, state=prompt,
                        questions={"tier": question(resume)})
            choice, _ = ask(_opener, args.endpoint, body, timeout=45)
            return choice

        results = {
            panel: {
                mode: evaluate(cases, classify, resume)
                for mode, resume in MODES
            }
            for panel, cases in PANELS
        }
        runs.append(dict(model=model, results=results,
                         cache_hits=classify.cache_info().hits))
    first = runs[0]
    print(json.dumps(dict(model=first["model"], results=first["results"],
                          cache_hits=first["cache_hits"], models=args.model,
                          unavailable=args.unavailable, runs=runs,
                          paired=paired(runs, args.unavailable)), indent=2))
    return int(bool(args.unavailable) or any(
        row["error"]
        for run in runs for panel in run["results"].values()
        for result in panel.values() for row in result["rows"]
    ))


if __name__ == "__main__":
    raise SystemExit(main())
