#!/usr/bin/env python3
"""Apply source-reviewed removals to the proposed skill catalog."""

from collections import Counter, defaultdict
import csv
import json
import re

from review_skill_catalog import HERE
from strands_skill_catalog_pass import EXCLUDED, file_rows


def write_rows(name, rows):
    with (HERE / name).open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def final_target(key, removals):
    visited = set()
    while key in removals:
        if key in visited:
            raise ValueError(f"Consolidation cycle at {key}")
        visited.add(key)
        key = removals[key]["retained"]
    return key


def use_strands_matches(pair_rows, removals, inventory, register):
    exceptions = {
        frozenset((row["first"], row["second"])): row["reason"]
        for row in file_rows("SKILL_MODEL_SCOPE_EXCEPTIONS.csv")
    }
    answered = {frozenset((r["first"], r["second"])) for r in pair_rows if r["strands"] == "same_workflow"}
    assert exceptions.keys() <= answered
    distinct = {frozenset((r["first"], r["second"])) for r in pair_rows if r["strands"] == "different_workflows"}
    distinct.update(exceptions)
    members = defaultdict(set)
    for key in inventory:
        if key not in removals or removals[key]["status"] != "Keep only as a linked resource":
            members[final_target(key, removals)].add(key)
    existing_choices = {row["retained"] for row in removals.values()}
    authority = {
        "Installed": 0,
        "anthropics/skills": 1,
        "github/awesome-copilot": 1,
        "mattpocock/skills": 1,
        "affaan-m/ECC": 1,
        "wshobson/agents": 1,
        "sickn33/agentic-awesome-skills": 3,
        "ComposioHQ/awesome-claude-skills": 3,
    }

    def priority(key, evidence):
        entry = inventory[key]
        has_reference = bool(evidence or entry["standard_signal"])
        return (not has_reference, key not in existing_choices,
                authority.get(entry["repository"], 2), key)

    def rank(row):
        return (-int(row["nominations"]), -float(row["body_overlap"] or 0), row["first"], row["second"])

    blocked = {}
    for pair in sorted(pair_rows, key=rank):
        if pair["strands"] != "same_workflow":
            continue
        first, second = pair["first"], pair["second"]
        original_pair = frozenset((first, second))
        if original_pair in exceptions:
            continue
        a, b = final_target(first, removals), final_target(second, removals)
        if a == b:
            continue
        if any(frozenset((x, y)) in distinct for x in members[a] for y in members[b]):
            blocked[original_pair] = "A member of the proposed group has a direct distinct-workflow verdict."
            continue
        if any(removals.get(item, {}).get("status") == "Keep only as a linked resource" for item in (first, second)):
            blocked[original_pair] = "The child already routes through a package. Its similarity does not establish equivalence between parent routes."
            continue
        first_priority = priority(a, pair["first_workflow_reference"] if a == first else "")
        second_priority = priority(b, pair["second_workflow_reference"] if b == second else "")
        kept, dropped = (a, b) if first_priority <= second_priority else (b, a)
        register(dropped, kept, "Consolidate duplicate",
                 "Strands explicitly judged the pair equivalent. Retain the alternate trigger and any distinct supporting files.")
        members[kept].update(members.pop(dropped))
    return exceptions, blocked


def apply_tool_scope(proposed):
    scope = json.loads((HERE / "SKILL_CATALOG_TOOL_SCOPE.json").read_text())
    keep = set(scope["keep"])
    unused = set(scope["unused_tool_names"])
    excluded_providers = set(scope["excluded_cloud_providers"])
    excluded_domains = scope.get("excluded_domains_by_catalog_key", {})
    deferred_domains = set(scope.get("deferred_domain_groups", ()))
    retained, excluded = [], []
    for row in proposed:
        skill = row["skill"]
        words = set(re.findall(r"[a-z0-9]+", skill.lower()))
        matched = words & unused
        if "azure" in excluded_providers and "azure" in words:
            matched.add("azure")
        if "google-cloud" in excluded_providers and (
            "gcp" in words or {"google", "cloud"} <= words
        ):
            matched.add("google-cloud")
        domains = excluded_domains.get(row["catalog_key"], [])
        if skill in keep or not (matched or domains):
            retained.append(row)
        else:
            excluded.append(dict(
                catalog_key=row["catalog_key"], skill=skill, excluded_tools="; ".join(sorted(matched)),
                excluded_domains="; ".join(domains),
                scope_status="Deferred for another catalog" if deferred_domains.intersection(domains) else "Excluded",
                definition_url=row["definition_url"],
            ))
    assert keep <= {row["skill"] for row in retained}
    return retained, excluded


def main():
    inventory = {
        f'{row["repository"]}:{row["path"]}': row for row in file_rows("SKILL_CATALOG_REVIEW.csv")
    }
    original_groups = file_rows("SKILL_DEDUP_GROUPS.csv")
    old_aliases = {row["source_alias_or_variant"] for row in original_groups}
    active = {key for key, row in inventory.items() if row["status"] not in EXCLUDED} - old_aliases
    decisions = file_rows("SKILL_STRANDS_PER_SKILL.csv")
    assert len(active) == 4807 and active == {row["target"] for row in decisions}
    unresolved = [row for row in decisions if row["status"] == "unclear"]
    review = {row["target"]: row for row in file_rows("SKILL_UNCLEAR_MANUAL.csv")}
    assert len(unresolved) == len(review) == 39
    assert set(review) == {row["target"] for row in unresolved}

    removals = {}
    unclear_rows = []

    def register(variant, original, status, reason):
        if variant not in active or original not in active or variant == original:
            raise ValueError(f"Invalid consolidation {variant} -> {original}")
        if variant in removals and removals[variant]["retained"] != original:
            raise ValueError(f"Conflicting targets for {variant}")
        removals[variant] = dict(removed=variant, retained=original, status=status, reason=reason)

    for initial in unresolved:
        target = initial["target"]
        manual = review[target]
        counterpart = manual["alternate_or_retained"]
        outcome = manual["decision"]
        reason = manual["reason"]
        if outcome == "Keep and consolidate alternate":
            register(counterpart, target, "Consolidate duplicate", reason)
        elif outcome in {"Consolidate", "Package resource"}:
            register(target, counterpart,
                     "Keep only as a linked resource" if outcome == "Package resource" else "Consolidate duplicate",
                     reason)
        unclear_rows.append(dict(
            skill=initial["skill"], source=target, decision=outcome, counterpart=counterpart,
            reason=reason, original_strands_shortlist=initial["candidate_keys"],
        ))

    for row in file_rows("SKILL_DUPLICATE_MANUAL.csv"):
        register(row["variant"], row["retained"], "Consolidate duplicate", row["reason"])

    pair_rows = file_rows("SKILL_DUPLICATE_FOLLOWUP.csv")
    assert len(pair_rows) == len({frozenset((row["first"], row["second"])) for row in pair_rows}) == 402
    if any(row["strands"] == "error" for row in pair_rows):
        raise ValueError("A local Strands pairwise read failed")
    exceptions, blocked = use_strands_matches(pair_rows, removals, inventory, register)
    planned = []
    for raw in pair_rows:
        first, second = raw["first"], raw["second"]
        first_final, second_final = final_target(first, removals), final_target(second, removals)
        if first_final == second_final:
            records = [removals[key] for key in (first, second) if key in removals]
            status = "Consolidated to one route"
            reason = " ".join(dict.fromkeys(row["reason"] for row in records))
        elif frozenset((first, second)) in exceptions:
            status = "Keep distinct"
            reason = exceptions[frozenset((first, second))]
        elif frozenset((first, second)) in blocked:
            status = "Keep distinct"
            reason = blocked[frozenset((first, second))]
        elif raw["strands"] == "different_workflows":
            status = "Keep distinct"
            reason = "Pairwise Strands found different workflows. No source-backed equivalence decision applies."
        else:
            status = "Retain after Strands abstention"
            reason = "Strands did not give an equivalence verdict."
        planned.append(dict(decision=status, review_reason=reason,
                            first_retained=first_final, second_retained=second_final, **raw))

    removal_rows = []
    for key, row in sorted(removals.items()):
        retained = final_target(key, removals)
        removal_rows.append(dict(
            removed=key, retained=retained, status=row["status"], reason=row["reason"],
            removed_url=inventory[key]["definition_url"], retained_url=inventory[retained]["definition_url"],
        ))

    proposed = [dict(row, catalog_key=key) for key, row in inventory.items()
                if key in active and key not in removals]
    assert len(proposed) + len(removal_rows) == len(active)
    assert {row["retained"] for row in removal_rows} <= {row["catalog_key"] for row in proposed}
    write_rows("SKILL_UNCLEAR_DECISIONS.csv", unclear_rows)
    write_rows("SKILL_DUPLICATE_DECISIONS.csv", planned)
    write_rows("SKILL_CATALOG_REMOVALS.csv", removal_rows)
    proposed, tool_exclusions = apply_tool_scope(proposed)
    write_rows("SKILL_CATALOG_TOOL_EXCLUSIONS.csv", tool_exclusions)
    write_rows("SKILL_PROPOSED_CATALOG.csv", proposed)
    print("Tool scope exclusions:", len(tool_exclusions))

    print("Unclear entry decisions", dict(Counter(row["decision"] for row in unclear_rows)))
    print("Possible-pair decisions", dict(Counter(row["decision"] for row in planned)))
    print("New removals", dict(Counter(row["status"] for row in removal_rows)))
    print("Proposed catalog entries:", len(proposed))


if __name__ == "__main__":
    main()
