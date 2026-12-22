"""Compare four tiers with and without an optional Resume action on loopback."""

import argparse
from functools import cache
from http.client import HTTPException
import json
from urllib.request import ProxyHandler, build_opener

from assignment_cases import ORIGINAL, FRESH
from assignment_rubric import question
from compare_local_classifiers import NoRedirect, endpoint
from replay_auto import ask, grade


def evaluate(cases, classify, resume):
    # Fresh changed-scope turns can reference the original assignments.
    prompts = {case.id: case.prompt for case in ORIGINAL}
    prompts.update({case.id: case.prompt for case in cases})
    rows = []
    for case in cases:
        raw = resolved = error = None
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
        rows.append(dict(id=case.id, parent=case.parent, expected=case.expected, raw=raw, action=action,
                         resolved=resolved, grade=grade(case.expected, resolved), error=error))
    return dict(matches=sum(r["grade"] == "match" for r in rows), total=len(rows), rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", type=endpoint, default="http://127.0.0.1:11434/v1/systemone")
    parser.add_argument("--model", required=True, help="Installed local classifier tag")
    args = parser.parse_args()
    opener = build_opener(ProxyHandler({}), NoRedirect())

    # Match the original experiment's per-run request reuse, including repeated confirmations.
    @cache
    def classify(prompt, resume):
        body = dict(model=args.model, state=prompt, questions={"tier": question(resume)})
        choice, _ = ask(opener, args.endpoint, body, timeout=45)
        return choice

    results = {panel: {mode: evaluate(cases, classify, resume)
                       for mode, resume in (("resume", True), ("four", False))}
               for panel, cases in (("original", ORIGINAL), ("fresh", FRESH))}
    print(json.dumps(dict(model=args.model, results=results, cache_hits=classify.cache_info().hits), indent=2))
    return int(any(row["error"] for panel in results.values() for mode in panel.values() for row in mode["rows"]))


if __name__ == "__main__":
    raise SystemExit(main())
