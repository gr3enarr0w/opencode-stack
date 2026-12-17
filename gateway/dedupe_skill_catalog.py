#!/usr/bin/env python3
"""Compare complete audited skill definitions and emit duplicate groups by workflow."""

import argparse
import csv
import hashlib
import json
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

from review_skill_catalog import HERE, load_inventory, normalize

REPOS = {
    "github/awesome-copilot": "awesome-copilot",
    "anthropics/skills": "skills",
    "instavm/open-skills": "open-skills",
    "affaan-m/ECC": "ECC",
    "sickn33/agentic-awesome-skills": "agentic-awesome-skills",
    "ComposioHQ/awesome-claude-skills": "awesome-claude-skills",
    "wshobson/agents": "agents",
    "mattpocock/skills": "skills",
}
PRIORITIES = {
    "anthropics/skills": 0,
    "affaan-m/ECC": 0,
    "wshobson/agents": 0,
    "mattpocock/skills": 0,
    "github/awesome-copilot": 0,
    "instavm/open-skills": 0,
    "ComposioHQ/awesome-claude-skills": 1,
    "sickn33/agentic-awesome-skills": 2,
    "Installed": 3,
}
TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)
FRONTMATTER = re.compile(r"\A---\s*\n.*?\n---\s*(?:\n|\Z)", re.S)
STANDARDS = [
    ("WCAG 2.2 audit", r"\bwcag\s+2\.2\b", r"\b(?:criterion|criteria|conformance)\b", r"\b(?:manual|keyboard|screen reader)\b"),
    ("OpenAPI contract", r"\bopenapi\s+3\.[012]\b", r"\boperation(?:id|s)?\b", r"\bvalidat\w*\b"),
    ("Diátaxis documentation", r"\bdi[aá]taxis\b", r"\btutorials?\b.*?\bhow.to\b", r"\breference\b.*?\bexplanation\b"),
    ("SLO workflow", r"\bservice level indicators?\b|\bsli\b", r"\berror budgets?\b", r"\bburn.rate\b"),
    ("OpenTelemetry instrumentation", r"\bopentelemetry\b", r"\b(?:spans?|traces?)\b", r"\b(?:metrics|otlp)\b"),
    ("Software provenance", r"\b(?:slsa|spdx|cyclonedx)\b", r"\b(?:attestations?|sbom)\b", r"\bverif\w+\b"),
]


def revisions(inventory):
    seen = {}
    for item in inventory:
        repo = item["repository"]
        if repo in REPOS:
            revision = item["definition_url"].split("/blob/", 1)[1].split("/", 1)[0]
            if seen.setdefault(repo, revision) != revision:
                raise ValueError(f"Multiple revisions for {repo}")
    return seen


def inspect_checkout(directory, revision, expected_paths):
    current = subprocess.check_output(["git", "-C", str(directory), "rev-parse", "HEAD"], text=True).strip()
    if current != revision:
        return None
    files = subprocess.check_output(["git", "-C", str(directory), "ls-tree", "-r", "-z", "HEAD"])
    package_files = defaultdict(list)
    for entry in files.split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        _, kind, blob = metadata.decode().split()
        path = Path(raw_path.decode())
        for parent in path.parents:
            if parent in expected_paths and path != parent / "SKILL.md":
                package_files[parent].append((path.relative_to(parent).as_posix(), kind, blob))
    return {parent: tuple(sorted(entries)) for parent, entries in package_files.items()}


def installed_support(directory):
    files = []
    for path in directory.rglob("*"):
        if path.name != "SKILL.md" and path.is_file() and not path.is_symlink():
            raw = path.read_bytes()
            blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            files.append((path.relative_to(directory).as_posix(), "blob", blob))
    return tuple(sorted(files))


def read_packages(inventory, roots):
    pins = revisions(inventory)
    checkouts = {}
    for repo, revision in pins.items():
        expected = {Path(row["path"]).parent for row in inventory if row["repository"] == repo}
        for root in roots:
            directory = root / REPOS[repo]
            if directory.is_dir():
                manifest = inspect_checkout(directory, revision, expected)
                if manifest is not None:
                    checkouts[repo] = directory, manifest
                    break
        if repo not in checkouts:
            raise FileNotFoundError(f"Missing pinned checkout {repo}@{revision} under supplied roots")
    for row in inventory:
        repo = row["repository"]
        if repo == "Installed":
            directory = HERE / "opencode/upstream-skills"
            row["support"] = installed_support((directory / row["path"]).parent)
        elif repo in checkouts:
            directory, manifest = checkouts[repo]
            row["support"] = manifest.get(Path(row["path"]).parent, ())
        else:
            continue
        raw = (directory / row["path"]).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if row["digest"] and digest != row["digest"]:
            raise ValueError(f"Content differs from the pinned audit for {row['key']}")
        text = raw.decode("utf-8-sig", errors="strict").replace("\r\n", "\n")
        body = FRONTMATTER.sub("", text, count=1).strip()
        row["body"] = body
        row["body_hash"] = hashlib.sha256(body.encode()).hexdigest()
        row["full_hash"] = digest
        words = TOKEN_RE.findall(body)
        row["shingles"] = {tuple(words[i:i + 5]) for i in range(len(words) - 4)}
        row["workflow_signals"] = tuple(
            name for name, *checks in STANDARDS
            if all(re.search(pattern, body, re.I | re.S) for pattern in checks)
        )
        row["include"] = row["scope"] != "Connector definition" and row["status"] not in {
            "Out of scope", "Defensive scope hold",
        }


def emit_duplicates(inventory):
    indexed = {row["key"]: row for row in inventory}
    exact_groups = defaultdict(list)
    eligible = [row for row in inventory if row.get("include") and row["body"]]
    for row in eligible:
        exact_groups[row["body_hash"]].append(row)

    def priority(row):
        return -len(row["workflow_signals"]), PRIORITIES[row["repository"]], row["key"]

    output = []
    known = set()
    for group in exact_groups.values():
        if len(group) < 2:
            continue
        kept = min(group, key=priority)
        for other in group:
            if other is kept:
                continue
            known.add(frozenset((kept["key"], other["key"])))
            same_assets = kept["support"] == other["support"]
            kind = "Exact workflow duplicate" if same_assets else "Same workflow, package variant"
            evidence = ("Identical full instructions" if kept["full_hash"] == other["full_hash"]
                        else "Identical workflow body with different frontmatter")
            record(output, kept, other, kind, evidence, 1.0)
    # Examine every identical indexed long description plus every equivalent title.
    compare = defaultdict(list)
    for row in eligible:
        description = normalize(row["description"])
        compare[("title", normalize(row["skill"]))].append(row)
        if len(description.split()) >= 10:
            compare[("description", description)].append(row)
    by_id = defaultdict(list)
    paragraphs = defaultdict(list)
    for row in eligible:
        by_id[row["skill"]].append(row)
        # Longer shared passages identify renamed forks independently of their titles.
        anchors = {normalize(part) for part in re.split(r"\n\s*\n", row["body"])}
        for anchor in anchors:
            if len(anchor) >= 230:
                paragraphs[anchor].append(row)
    for other in eligible:
        alias = re.search(r"compatibility alias (?:of|for) ([\w-]+)", other["description"], re.I)
        if not alias:
            continue
        targets = [r for r in by_id[alias.group(1)] if r is not other]
        if not targets:
            continue
        kept = min(targets, key=lambda r: (r["repository"] != other["repository"], priority(r)))
        pair = frozenset((kept["key"], other["key"]))
        if pair not in known:
            known.add(pair)
            record(output, kept, other, "Publisher-declared alias",
                   "Publisher documents this entry as a compatibility alias for the same workflow. Retain the alias name for search.", None)
    checked = set()
    close_anchors = [group for group in paragraphs.values() if 1 < len(group) <= 8]
    for group in (*compare.values(), *close_anchors):
        ordered = sorted(group, key=priority)
        for offset, kept in enumerate(ordered):
            for other in ordered[offset + 1:]:
                pair = frozenset((kept["key"], other["key"]))
                if pair in checked or pair in known or kept["body_hash"] == other["body_hash"]:
                    continue
                checked.add(pair)
                denominator = len(kept["shingles"] | other["shingles"])
                similarity = len(kept["shingles"] & other["shingles"]) / denominator if denominator else 0
                if similarity >= 0.75:
                    record(output, kept, other, "Near duplicate under review",
                           "Matched metadata or a distinctive shared passage and substantial full-body text overlap. Verify unique steps and support before collapsing.",
                           similarity)
    with (HERE / "SKILL_OVERLAP_DECISIONS.csv").open(newline="") as handle:
        for item in csv.DictReader(handle):
            if item["decision"] not in {"Overlap candidate", "Contextual alternative"}:
                continue
            other, kept = indexed[item["other_key"]], indexed[item["preferred_key"]]
            pair = frozenset((other["key"], kept["key"]))
            if not any(frozenset((r["representative"], r["variant"])) == pair for r in output):
                record(output, kept, other, "Functional overlap under review", item["reason"], None)
    return output, len(eligible), len(checked)


def record(output, kept, other, kind, evidence, similarity):
    output.append(dict(
        capability=kept["capability"] or other["capability"], decision=kind,
        representative=kept["key"], variant=other["key"],
        representative_url=kept["definition_url"], variant_url=other["definition_url"],
        representative_workflow_evidence="; ".join(kept["workflow_signals"]),
        variant_workflow_evidence="; ".join(other["workflow_signals"]),
        matching_support_files=kept["support"] == other["support"],
        body_similarity=f"{similarity:.3f}" if similarity is not None else "",
        evidence=evidence,
    ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot_roots", type=Path, nargs="+", help="Directories containing pinned audit checkouts")
    args = parser.parse_args()
    inventory, _ = load_inventory()
    with (HERE / "SKILL_CATALOG_REVIEW.csv").open(newline="") as handle:
        reviewed = {f'{row["repository"]}:{row["path"]}': row for row in csv.DictReader(handle)}
    for row in inventory:
        review = reviewed[row["key"]]
        row.update(status=review["status"], capability=review["capability"])
    read_packages(inventory, args.snapshot_roots)
    rows, eligible, pairs = emit_duplicates(inventory)
    if not rows:
        raise ValueError("Deduplication produced no results")
    rows.sort(key=lambda row: (tuple(map(int, (row["capability"] or "99.0").split("."))),
                               row["representative"], row["variant"]))
    with (HERE / "SKILL_DEDUPLICATION.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps({"full_definitions_compared": eligible, "nonidentical_candidate_pairs_compared": pairs,
                      "decisions": dict(Counter(row["decision"] for row in rows))}, indent=2))


if __name__ == "__main__":
    main()
