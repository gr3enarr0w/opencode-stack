#!/usr/bin/env python3
"""Recheck every possible duplicate from the full Strands catalog pass."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from pathlib import Path
import re
import time

from dedupe_skill_catalog import read_packages
from review_skill_catalog import HERE, load_inventory
from strands_skill_catalog_pass import file_rows
from strands_skill_similarity import ask


def pairs_from_nominations(rows):
    pairs = defaultdict(list)
    for row in rows:
        if row["status"] == "candidate_match":
            pair = tuple(sorted((row["target"], row["selected_candidate"])))
            pairs[pair].append(row["target"])
    return pairs


def publisher_source(row):
    source = re.search(r'(?m)^source_repo:\s*["\x27]?([^"\x27\s]+)', row["raw_frontmatter"])
    return source[1].strip().lower() if source else ""


def same_source(a, b):
    return (a["skill"] == b["skill"] and a["repository"] != b["repository"]
            and publisher_source(a) == b["repository"].lower())


def compare(item):
    first, second, nominees, old = item
    exact = first.get("body_hash") and first.get("body_hash") == second.get("body_hash")
    if not first.get("body") or not second.get("body"):
        verdict, note = "unclear", "Full instructions unavailable for a standalone definition."
    elif exact:
        verdict, note = "same_workflow", "Full workflow bodies are identical."
    elif old in {"same_workflow", "different_workflows"}:
        verdict, note = old, "Reused the prior explicit pairwise Strands judgment."
    else:
        # Use the counterpart as focal when only one of the two skills nominated the other.
        forward = (first, second) if len(nominees) > 1 or nominees[0] == second["key"] else (second, first)
        verdict, note = ask(forward)
        if verdict == "same_workflow":
            back, back_note = ask(forward[::-1])
            if back != verdict:
                verdict = "unclear"
                note = "Order-dependent judgment. " + back_note
    shared = first.get("shingles", set()) & second.get("shingles", set())
    union = first.get("shingles", set()) | second.get("shingles", set())
    first_source = publisher_source(first)
    second_source = publisher_source(second)
    return dict(
        first=first["key"], second=second["key"], nominations=len(nominees),
        first_purpose=" ".join(first["description"].split())[:330],
        second_purpose=" ".join(second["description"].split())[:330],
        first_source_repo=first_source, second_source_repo=second_source,
        body_overlap=f"{len(shared) / len(union):.3f}" if union else "",
        identical_workflow=bool(exact),
        same_support=first.get("support") == second.get("support"),
        first_workflow_reference="; ".join(first.get("workflow_signals", ())),
        second_workflow_reference="; ".join(second.get("workflow_signals", ())),
        strands=verdict, evidence=note,
        attributed_original=(second["key"] if same_source(first, second)
                             else first["key"] if same_source(second, first) else ""),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot_roots", nargs="+", type=Path)
    args = parser.parse_args()
    lookup = {f'{r["repository"]}:{r["path"]}': r for r in file_rows("SKILL_CATALOG_REVIEW.csv")}
    rows, _ = load_inventory()
    for row in rows:
        info = lookup[row["key"]]
        row.update(status=info["status"], capability=info["capability"], raw_frontmatter="")
    read_packages(rows, args.snapshot_roots)
    repos = {
        "affaan-m/ECC": "ECC", "sickn33/agentic-awesome-skills": "agentic-awesome-skills",
        "wshobson/agents": "agents", "github/awesome-copilot": "awesome-copilot",
        "ComposioHQ/awesome-claude-skills": "awesome-claude-skills",
    }
    for row in rows:
        name = repos.get(row["repository"])
        if not name:
            continue
        for root in args.snapshot_roots:
            path = root / name / row["path"]
            if path.is_file():
                text = path.read_text(errors="replace")
                row["raw_frontmatter"] = text.split("---", 2)[1] if text.startswith("---") else ""
                break
    indexed = {row["key"]: row for row in rows}
    pairs = pairs_from_nominations(file_rows("SKILL_STRANDS_PER_SKILL.csv"))
    old = {tuple(sorted((r["representative"], r["variant"]))): r["strands_relation"]
           for r in file_rows("SKILL_STRANDS_REVIEW.csv")}
    destination = HERE / "SKILL_DUPLICATE_FOLLOWUP.csv"
    tasks = [(indexed[a], indexed[b], peers, old.get((a, b)))
             for (a, b), peers in sorted(pairs.items())]
    assert len(tasks) == 402
    started = time.monotonic()
    with destination.open("w", newline="") as handle, ThreadPoolExecutor(max_workers=6) as executor:
        writer = None
        for number, result in enumerate(executor.map(compare, tasks), 1):
            if writer is None:
                writer = csv.DictWriter(handle, fieldnames=list(result), lineterminator="\n")
                writer.writeheader()
            writer.writerow(result)
            handle.flush()
            if number % 50 == 0 or number == len(tasks):
                print(f"{number}/{len(tasks)} pairs after {time.monotonic() - started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
