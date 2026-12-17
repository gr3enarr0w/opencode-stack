"""Report published and local calibration scores for a personal LiteLLM roster.

Published model evidence and local smoke-test scores are separate measures.
This does not call inference, pick tiers, or change any gateway settings.
"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re

from public_benchmarks import public_comparison


ROOT = Path(__file__).resolve().parent
PINNED = ROOT / "public-benchmarks-2026-12-14.json"
PERSONAL_PUBLISHED = ROOT / "personal-public-benchmarks.json"


def alias_slug(alias):
    return alias.removeprefix("opencode-go-").replace(".", "-").lower()


def roster_ids(payload):
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty LiteLLM model roster")
    aliases = [row.get("id") if isinstance(row, dict) else row for row in rows]
    if any(not isinstance(a, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", a) for a in aliases):
        raise ValueError("Invalid model ID in personal roster")
    if len(set(aliases)) != len(aliases):
        raise ValueError("Duplicate model ID in personal roster")
    return sorted(aliases)


def local_results(reports, roster):
    runs = {alias: [] for alias in roster}
    for report in reports:
        cases, seen = report["cases"], {}
        if not cases or len(set(cases)) != len(cases):
            raise ValueError("Invalid case list")
        for row in report["results"]:
            alias = row["alias"]
            case = row["case"]
            if alias not in runs:
                continue
            if case not in cases or case in seen.setdefault(alias, {}):
                raise ValueError("Unknown or repeated case for " + alias)
            seen[alias][case] = row
        for alias, rows in seen.items():
            comparable = [r for r in rows.values() if r.get("status") == 200]
            runs[alias].append({
                "scope": report.get("scope"),
                "client": report.get("client"),
                "collected_at": report.get("collected_at"),
                "fixture_sha256": report.get("fixture_sha256"),
                "scorer_version": report.get("scorer_version"),
                "requested_effort": report.get("requested_effort") or next(
                    (r["requested_effort"] for r in rows.values() if "requested_effort" in r), None
                ),
                "passed": sum(r.get("passed") is True for r in comparable),
                "expected": len(cases),
                "attempted": len(rows),
                "answered": len(comparable),
                "complete_score": len(comparable) == len(cases),
            })
    return runs


def make_report(roster, panel, extra, reports):
    aliases = roster_ids(roster)
    by_slug = {}
    for alias in aliases:
        slug = alias_slug(alias)
        if slug in by_slug:
            raise ValueError("Ambiguous published model ID for " + alias)
        by_slug[slug] = alias
    available = {}
    for label, sheet in (("repo_panel", panel), ("personal_publisher_review", extra)):
        seen = set()
        for row in sheet.get("models", []):
            slug = row["slug"]
            if slug in seen:
                raise ValueError("Duplicate publisher evidence: " + slug)
            seen.add(slug)
            if slug in by_slug:
                # Only separately reviewed, same-variant rows may replace a panel row.
                old = available.get(slug)
                if old and (old["published_effort"] != row["published_effort"] or
                            old["aa_variant"] != row["aa_variant"]):
                    raise ValueError("Mismatched benchmark variant: " + slug)
                available[slug] = {**row, "evidence_snapshot": label}
    scoring_input = {
        "as_of": max(panel["as_of"], extra.get("as_of", panel["as_of"])),
        "models": list(available.values()),
        "reference_slugs": [s for s in panel["reference_slugs"] if s in available],
    }
    scored = public_comparison(scoring_input, {})["rows"] if available else []
    evidence = {row["slug"]: {key: row.get(key) for key in (
        "model", "aa_variant", "published_effort", "source_url", "evidence_snapshot",
        "coding", "available_mean", "shared_mean", "benchmark_count",
    )} for row in scored if row["benchmark_count"] > 0}
    local = local_results(reports, aliases)
    models = []
    for alias in aliases:
        published = evidence.get(alias_slug(alias))
        models.append({
            "alias": alias,
            "published_status": "scored" if published else "no_exact_reviewed_published_scores",
            "published": published,
            "local_calibrations": local[alias],
        })
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "published_snapshot_as_of": scoring_input["as_of"],
        "method": "Existing public_comparison available_mean; no cross-scoring with local results",
        "registered": len(aliases),
        "scored_from_publisher": len(evidence),
        "with_complete_local_score": sum(any(item["complete_score"] for item in m["local_calibrations"]) for m in models),
        "published_rank_order": [by_slug[row["slug"]] for row in scored if row["slug"] in evidence],
        "models": models,
        "tier_assignments": None,
    }


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--roster", type=Path, help="A saved LiteLLM /v1/models response or a list of model IDs")
    src.add_argument("--live", action="store_true", help="Read only /v1/models from the personal Mac gateway")
    parser.add_argument("--panel", type=Path, default=PINNED)
    parser.add_argument("--published", type=Path, default=PERSONAL_PUBLISHED)
    parser.add_argument("--local-report", type=Path, action="append", default=[])
    parser.add_argument("--local-dir", type=Path, help="Include saved personal calibration reports")
    parser.add_argument("--output", type=Path, required=True, help="New JSON report; never overwrites an earlier run")
    args = parser.parse_args()
    if args.live:
        from personal_calibration import ROOT as REX_ROOT, model_ids, private_file
        private = REX_ROOT / "gateway-private" / "secrets.json"
        key = json.loads(private_file(private))["LITELLM_MASTER_KEY"]
        roster = sorted(model_ids(key))
    else:
        roster = load(args.roster)
    paths = set(args.local_report)
    if args.local_dir:
        for pattern in ("personal-calibration-*.json", "personal-codex-calibration-*.json", "personal-codex-luna-recheck-*.json"):
            paths.update(args.local_dir.glob(pattern))
    report = make_report(roster, load(args.panel), load(args.published), [load(p) for p in sorted(paths)])
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2, allow_nan=False)
        f.write("\n")
    print("{} routes; {} published scores; {} complete local scores".format(
        report["registered"], report["scored_from_publisher"], report["with_complete_local_score"]
    ))


if __name__ == "__main__":
    main()
