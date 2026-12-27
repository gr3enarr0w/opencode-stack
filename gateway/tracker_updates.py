"""Plan and replay narrowly scoped, verified checklist and #19 body updates."""

from functools import partial
import hashlib
import json
import os
import re

from check_merge_queue import private_file
from reconcile_tracker import (Reconciliation, fields, issue_snapshot, number, parse_review,
                               require, sha256_string, unique_object)

ROADMAP = 19
START = "<!-- tracker-reconciliation:start -->"
END = "<!-- tracker-reconciliation:end -->"
BOX = re.compile(r"(- \[)([ xX])(\] )([^\r\n]+)(\r?\n)?")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def read_optional(path):
    try:
        stream = private_file(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with stream:
        value = json.load(stream, object_pairs_hook=unique_object)
        require(isinstance(value, dict), "invalid reconciliation state or plan")
        return value


def checklist_body(body, targets, verified):
    require(isinstance(body, str), "checklist issue has no body")
    lines = body.splitlines(keepends=True)
    for key, line in targets.items():
        match = BOX.fullmatch(lines[line - 1]) if line <= len(lines) else None
        require(match and match[4] == verified[key]["description"],
                f"criterion {key!r} is not an exact checklist line match")
        if match[2] == " ":
            lines[line - 1] = match[1] + "x" + match[3] + match[4] + (match[5] or "")
    return "".join(lines)


def roadmap_body(body, lines):
    require(isinstance(body, str), "roadmap has no body")
    parts = body.splitlines(keepends=True)
    starts = [i for i, line in enumerate(parts) if line.rstrip("\r\n") == START]
    ends = [i for i, line in enumerate(parts) if line.rstrip("\r\n") == END]
    require(body.count(START) == body.count(END) == len(starts) == len(ends) == 1
            and starts[0] < ends[0], "roadmap must have exactly one ordered pair of managed markers")
    start, end = starts[0], ends[0]
    nl = "\r\n" if parts[start].endswith("\r\n") else "\n"
    return "".join(parts[:start + 1] + [line + nl for line in lines] + parts[end:])


def details(row):
    snapshot = issue_snapshot(row)
    # Replaying a body edit must never mask a reopen or a title change.
    return {key: snapshot[key] for key in ("number", "title", "state")}


def current_issue(tracker, issue):
    row = tracker.api(f"issues/{issue}")
    require(details(row)["number"] == issue and row["state"] == "open",
            f"issue #{issue} changed or is not open")
    return row


def validate_plan(plan, tracker, main, merges):
    require(fields(plan, ("pr", "branch", "review", "checklists", "roadmap_snapshot"))
            and number(plan["pr"]) and plan["branch"] == tracker.default_branch
            and isinstance(plan["checklists"], dict) and plan["checklists"]
            and sha256_string(plan["roadmap_snapshot"]), "invalid reconciliation scope")
    review, entries = parse_review(plan["review"])
    require(review["repo"].lower() == tracker.repo and review["main_sha"] == main,
            "reconciliation evidence is for a different repo or commit")
    pr = next((row for row in merges if row["number"] == plan["pr"] and row["merge_sha"] == main), None)
    require(pr is not None, "reconciliation requires a landed PR at the current default-branch tip")
    scope = {}
    for key, targets in plan["checklists"].items():
        require(re.fullmatch(r"[1-9][0-9]*", key) and isinstance(targets, dict) and targets
                and all(map(number, targets.values())) and len(set(targets.values())) == len(targets),
                "invalid checklist scope")
        issue = int(key)
        require(issue != ROADMAP and issue in entries, f"no scoped review for issue #{issue}")
        scope[issue] = targets
    return review, entries, scope


def validate_journal(journal, identity, issues):
    require(journal.get("plan") == identity, "a different plan already has an intent at this SHA")
    intents = journal.get("intents")
    require(type(journal.get("complete")) is bool and isinstance(intents, dict)
            and intents.keys() == {str(issue) for issue in issues}, "invalid reconciliation journal")
    for issue, target in intents.items():
        require(fields(target, ("identity", "body"), ("attempted", "confirmed"))
                and fields(target["identity"], ("number", "title", "state"))
                and number(target["identity"]["number"]) and str(target["identity"]["number"]) == issue
                and isinstance(target["identity"]["title"], str) and target["identity"]["state"] == "open"
                and isinstance(target["body"], str)
                and ("attempted" not in target or target["attempted"] is True)
                and ("confirmed" not in target or sha256_string(target["confirmed"]))
                and (not journal["complete"] or "confirmed" in target), "invalid reconciliation journal")


def check_target(row, expected, saved):
    snapshot = issue_snapshot(row)
    issue = snapshot["number"]
    revision = snapshot["snapshot"]
    if saved is None:
        require(revision == expected, f"issue #{issue} changed since review")
    else:
        require(details(row) == saved["identity"], f"issue #{issue} changed during reconciliation")
        if "confirmed" in saved:
            require(revision == saved["confirmed"] and row["body"] == saved["body"],
                    f"issue #{issue} changed after its body update")
        else:
            # Only an attempted write can explain a new revision with the desired body.
            require(revision == expected or (saved.get("attempted") and row["body"] == saved["body"]),
                    f"issue #{issue} changed during reconciliation")
    return snapshot


def prepare(tracker, main, plan, review, entries, scope, intents):
    audit = Reconciliation(tracker, main, review, entries)
    lines = [f"Verified reconciliation for PR #{plan['pr']} at `{main}`.", ""]
    proof = []
    changes = {}

    def read_target(issue, expected):
        row = current_issue(tracker, issue)
        snapshot = check_target(row, expected, intents.get(str(issue)))
        return row, dict(snapshot, snapshot=expected)

    def target(issue, row, body):
        saved = intents.get(str(issue))
        require(saved is None or saved["body"] == body, f"reconciliation intent changed for issue #{issue}")
        changes[str(issue)] = saved if saved is not None else {"identity": details(row), "body": body}

    try:
        for issue, selected in sorted(scope.items()):
            row, snapshot = read_target(issue, entries[issue]["snapshot"])
            blockers, unfinished, _, verified = audit.assess(snapshot)
            by_id = {criterion["id"]: criterion for criterion in verified}
            require(selected.keys() <= by_id.keys(), f"scoped criteria for issue #{issue} are not verified")
            target(issue, row, checklist_body(row["body"], selected, by_id))
            overlap = sorted(set(entries[issue].get("duplicate_candidates", [])))
            leads = "; overlap leads: " + ", ".join(f"#{n}" for n in overlap) if overlap else ""
            remaining = f"{len(unfinished)} unfinished" if not blockers else f"{len(unfinished)} unfinished; review incomplete"
            lines.append(f"- #{issue}: {len(verified)} verified; {remaining}{leads}.")
            proof.append({"issue": issue, "verified_criteria": verified, "unfinished_criteria": unfinished,
                          "blockers": blockers, "overlap_candidates": overlap})
        row, _ = read_target(ROADMAP, plan["roadmap_snapshot"])
        target(ROADMAP, row, roadmap_body(row["body"], lines))
    finally:
        audit.blob.cache_clear()
    return changes, proof


def reconcile(tracker, directory, main, merges, status, *, apply, publish):
    plan = read_optional(directory / f"reconcile-{main}.json")
    if plan is None:
        return {"result": "missing", "main_sha": main}
    review, entries, scope = validate_plan(plan, tracker, main, merges)
    identity = digest(plan)
    journal_path = directory / f"reconciled-{main}.json"
    journal = read_optional(journal_path)
    if journal is None:
        journal = {"plan": identity, "complete": False, "intents": {}}
    else:
        validate_journal(journal, identity, {*scope, ROADMAP})
    result = {"pr": plan["pr"], "main_sha": main, "issues": sorted(scope)}
    if journal["complete"]:
        return dict(result, result="replayed")
    intents, proof = prepare(tracker, main, plan, review, entries, scope, journal["intents"])
    counts = [{"issue": item["issue"], "verified": len(item["verified_criteria"]),
               "unfinished": len(item["unfinished_criteria"]), "review_incomplete": bool(item["blockers"])}
              for item in proof]
    result.update(criteria=counts, roadmap=ROADMAP)
    if not apply:
        tracker.verify_live_tip(main)
        return dict(result, result="planned", evidence=proof,
                    checklist_lines=plan["checklists"])

    # Publish the exact desired bodies before any write. A retry can recognize
    # an accepted PATCH even if its response or the local confirmation was lost.
    journal.update(intents=intents, evidence=proof, review={"repo": tracker.repo, "branch": tracker.default_branch,
                                                          "main_sha": main, "pr": plan["pr"], "reviewer": review["reviewer"]})
    save = partial(publish, journal_path, journal)
    save()
    status["pending_reconciliation"] = result
    for issue in [*sorted(scope), ROADMAP]:
        target = intents[str(issue)]
        expected = entries[issue]["snapshot"] if issue != ROADMAP else plan["roadmap_snapshot"]
        tracker.verify_live_tip(main)
        if issue == ROADMAP:
            # Do not summarize checklist updates that changed again during the run.
            for checked in sorted(scope):
                check_target(current_issue(tracker, checked), entries[checked]["snapshot"], intents[str(checked)])
        row = current_issue(tracker, issue)
        check_target(row, expected, target)
        if row["body"] != target["body"]:
            target["attempted"] = True
            save()
            status["tracker_writes"] = True  # The outcome may be unknown on transport failure.
            row = tracker.update_verified_body(issue, target["body"])
            require(details(row) == target["identity"] and row["body"] == target["body"],
                    f"GitHub did not confirm body update for issue #{issue}")
        target["confirmed"] = issue_snapshot(row)["snapshot"]
        save()
    journal["complete"] = True
    save()
    del status["pending_reconciliation"]
    return dict(result, result="applied", roadmap=ROADMAP)
