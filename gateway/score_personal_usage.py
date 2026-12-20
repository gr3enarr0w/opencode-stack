"""Compare personal model intelligence with Go Plus monthly usage or non-Go cost.

This report-only copy does not run inference or change models, routing, or pricing.
"""

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
from model_identity import resolve


ROOT = Path(__file__).resolve().parent
DEFAULT_EVIDENCE = ROOT / "personal-intelligence-usage.json"


def roster_ids(payload):
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty LiteLLM model list")
    aliases = [r.get("id") if isinstance(r, dict) else r for r in rows]
    if any(not isinstance(a, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", a) for a in aliases):
        raise ValueError("Invalid model ID in personal roster")
    if len(set(aliases)) != len(aliases):
        raise ValueError("Duplicate model ID in personal roster")
    return sorted(aliases)


def nonnegative(value):
    if type(value) not in (int, float, str):
        raise ValueError("Expected a nonnegative finite number")
    try:
        n = Decimal(str(value))
    except ArithmeticError as exc:
        raise ValueError("Expected a nonnegative finite number") from exc
    if not n.is_finite() or n < 0:
        raise ValueError("Expected a nonnegative finite number")
    return n


def quality(alias, evidence):
    row = evidence.get("intelligence", {}).get(alias)
    if row is None or row.get("index") is None:
        return None
    if nonnegative(row["index"]) > 100:
        raise ValueError("Invalid AA Intelligence Index")
    return row


def usage_for(alias, evidence):
    row = evidence.get("go_plus", {}).get(alias)
    if row is None:
        return {"kind": "go_plus_monthly_requests", "estimated_monthly_requests": None,
                "status": "no_exact_official_request_estimate"}
    requests = row["estimated_requests_per_5h"]
    if type(requests) is not int or requests < 1:
        raise ValueError("Expected a positive official Go Plus estimate")
    # OpenCode's five-hour limit is 20% of the monthly allowance. Do not
    # multiply by the number of five-hour periods in a month.
    return {"kind": "go_plus_monthly_requests", "estimated_monthly_requests": requests * 5,
            "status": "official_estimate_scaled_from_twenty_percent_window",
            "source": row.get("source") or evidence.get("go_plus_source")}


def cost_for(alias, evidence, token_mix):
    if alias in evidence.get("chatgpt_subscription_aliases", ()):
        return {"kind": "usd", "basis": "chatgpt_subscription_included",
                "additional_usd_per_request": 0, "estimated_api_list_usd_per_request": None}
    row = evidence.get("other_costs", {}).get(alias)
    if row is None:
        return {"kind": "usd", "basis": "unverified", "additional_usd_per_request": None}
    if "additional_usd_per_request" in row:
        return {"kind": "usd", "basis": row["basis"], "source": row["source"],
                "additional_usd_per_request": float(nonnegative(row["additional_usd_per_request"]))}
    public = {k: float(nonnegative(row[k])) for k in ("input", "output")}
    threshold = row.get("above_input_tokens")
    above = ({k: float(nonnegative(row["above_rates"][k])) for k in public}
             if threshold is not None else None)
    if threshold is not None and (type(threshold) is not int or threshold < 1):
        raise ValueError("Invalid long-input rate threshold")
    estimated = None
    if token_mix is not None:
        rates = above if above is not None and token_mix["input"] > threshold else public
        estimated = float(sum(nonnegative(rates[k]) * token_mix[k] for k in rates) / 1_000_000)
    return {"kind": "usd", "basis": "api_list_price_not_subscription_billing",
            "additional_usd_per_request": None, "usd_per_million_uncached_tokens": public,
            "estimated_api_list_usd_per_request": estimated, "source": row["source"],
            "long_input_rates": {"above_input_tokens": threshold, "usd_per_million": above} if above else None}


def compare(roster, evidence, token_mix=None):
    if token_mix is not None and (set(token_mix) != {"input", "output"} or
                                 any(type(n) is not int or n < 0 for n in token_mix.values())):
        raise ValueError("Provide both uncached input and output tokens as nonnegative integers")
    models = []
    ids = roster_ids(roster)
    rows = roster["data"] if isinstance(roster, dict) else roster
    observations = {row["id"]: row.get("observed_model") for row in rows if isinstance(row, dict)}
    intelligence = evidence.get("intelligence", {})
    for alias in ids:
        go = alias.startswith("opencode-go-")
        match = resolve(alias, intelligence, evidence.get("intelligence_aliases"),
                        observed_model=observations.get(alias),
                        operator_prefixes=evidence.get("operator_prefixes"))
        models.append({"alias": alias, "identity_match": match,
                       "quality": quality(match['target'], evidence) if match['target'] else None,
                       "economics": usage_for(alias, evidence) if go else cost_for(alias, evidence, token_mix)})
    models.sort(key=lambda m: (m["quality"] is None,
                               -nonnegative(m["quality"]["index"]) if m["quality"] else 0,
                               m["alias"]))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "evidence_as_of": evidence.get("as_of"),
        "quality_metric": "Artificial Analysis overall Intelligence Index",
        "go_plus_plan_usd_per_month": 40,
        "go_usage_note": "Estimates assume exclusively using one model; subscriptions share the allowance. API requests are not whole tasks.",
        "cost_token_mix": token_mix,
        "quality_coverage": {"total": len(models),
                             "before_resolution": sum(quality(m['alias'], evidence) is not None for m in models),
                             "after_resolution": sum(m['quality'] is not None for m in models),
                             "ambiguous": sum(m['identity_match']['status'] == 'ambiguous' for m in models)},
        "models": models,
        "tier_assignments": None,
    }


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--roster", type=Path, help="Saved LiteLLM /v1/models response or model-ID list")
    source.add_argument("--live", action="store_true", help="Read /v1/models from the personal Mac gateway only")
    parser.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--uncached-input-tokens", type=int)
    parser.add_argument("--output-tokens", type=int)
    parser.add_argument("--output", type=Path, required=True, help="New output JSON (no overwrite)")
    args = parser.parse_args()
    if (args.uncached_input_tokens is None) != (args.output_tokens is None):
        parser.error("Pass both token counts or neither.")
    mix = None if args.uncached_input_tokens is None else {
        "input": args.uncached_input_tokens, "output": args.output_tokens,
    }
    if args.live:
        from personal_calibration import ROOT as REX_ROOT, model_ids, private_file
        key = json.loads(private_file(REX_ROOT / "gateway-private" / "secrets.json"))["LITELLM_MASTER_KEY"]
        roster = sorted(model_ids(key))
    else:
        roster = read(args.roster)
    report = compare(roster, read(args.evidence), mix)
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2, allow_nan=False)
        f.write("\n")
    print("{} routes; {} AA Intelligence scores; {} Go Plus monthly estimates".format(
        len(report["models"]),
        sum(m["quality"] is not None for m in report["models"]),
        sum(m["economics"].get("estimated_monthly_requests") is not None for m in report["models"]),
    ))


if __name__ == "__main__":
    main()
