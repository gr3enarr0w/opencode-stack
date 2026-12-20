"""Score skill predictions against a reviewed evaluation split, offline."""

import argparse
import json
from collections import Counter, defaultdict
from skill_dataset import CLASSES, read_jsonl, validate


def score(rows, predictions, reference):
    leaks = validate(reference + rows)
    if leaks:
        raise ValueError("Cross-split contamination: " + json.dumps(leaks, sort_keys=True))
    if (
        not rows
        or len({r["split"] for r in rows}) != 1
        or rows[0]["split"] not in {"validation", "held-out"}
    ):
        raise ValueError("Expected one nonempty validation or held-out split")
    by_id = {}
    for p in predictions:
        if (
            not isinstance(p, dict)
            or not isinstance(p.get("id"), str)
            or not isinstance(p.get("predicted_skills"), list)
            or any(not isinstance(s, str) or not s.strip() for s in p["predicted_skills"])
            or len(set(p["predicted_skills"])) != len(p["predicted_skills"])
        ):
            raise ValueError("Invalid prediction")
        if p["id"] in by_id:
            raise ValueError("Duplicate prediction id: " + p["id"])
        by_id[p["id"]] = set(p["predicted_skills"])
    ids = {r["id"] for r in rows}
    if ids != by_id.keys():
        raise ValueError(
            f"Missing IDs: {sorted(ids - by_id.keys())}; extra IDs: {sorted(by_id.keys() - ids)}"
        )
    counts = Counter()
    coverage = Counter(r["class"] for r in rows)
    stages = defaultdict(list)
    for r in rows:
        expected, predicted = set(r["expected_skills"]), by_id[r["id"]]
        if r["expected_mode"] == "any":
            tp = int(bool(expected & predicted))
            fp = len(predicted - expected)
            fn = int(not tp)
            exact = bool(tp) and not fp
        else:
            tp, fp, fn = len(expected & predicted), len(predicted - expected), len(expected - predicted)
            exact = expected == predicted
        counts.update(
            tp=tp,
            fp=fp,
            fn=fn,
            exact=int(exact),
            abstentions=int(not predicted),
            rejected=sum(s in predicted for s in r.get("rejected_skills", [])),
        )
        if r.get("scenario_id"):
            stages[r["scenario_id"]].append(r)
    changes = []
    for scenario, group in sorted(stages.items()):
        group.sort(key=lambda r: (r["stage"], r["id"]))
        for a, b in zip(group, group[1:]):
            changes.append(
                {
                    "scenario_id": scenario,
                    "ids": [a["id"], b["id"]],
                    "expected_changed": set(a["expected_skills"]) != set(b["expected_skills"]),
                    "predicted_changed": by_id[a["id"]] != by_id[b["id"]],
                }
            )
    return {
        "records": len(rows),
        "class_coverage": {c: coverage[c] for c in sorted(CLASSES)},
        "precision": counts["tp"] / (counts["tp"] + counts["fp"])
        if counts["tp"] + counts["fp"]
        else None,
        "recall": counts["tp"] / (counts["tp"] + counts["fn"]) if counts["tp"] + counts["fn"] else None,
        "exact_set_accuracy": counts["exact"] / len(rows),
        "abstentions": counts["abstentions"],
        "explicit_rejected_predictions": counts["rejected"],
        "stage_changes": changes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evaluation", required=True)
    parser.add_argument("--predictions", required=True)
    parser.add_argument(
        "--train", required=True, help="Exported training split for contamination checks"
    )
    parser.add_argument("--other-evaluation", required=True, help="Other exported evaluation split")
    args = parser.parse_args()
    evaluation = read_jsonl(args.evaluation)
    train = read_jsonl(args.train)
    other = read_jsonl(args.other_evaluation)
    if not evaluation or evaluation[0].get("split") not in {"validation", "held-out"}:
        raise ValueError("Expected validation or held-out evaluation")
    other_split = "held-out" if evaluation[0]["split"] == "validation" else "validation"
    if not train or not other:
        raise ValueError("Reference splits must be nonempty")
    if any(r.get("split") != "train" for r in train) or any(
        r.get("split") != other_split for r in other
    ):
        raise ValueError("Reference file contains an unexpected split")
    print(
        json.dumps(
            score(evaluation, read_jsonl(args.predictions), train + other), indent=2, sort_keys=True
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, AttributeError) as exc:
        raise SystemExit(str(exc))
