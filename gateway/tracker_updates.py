"""Plan and replay narrowly scoped, verified checklist and #19 body updates."""

from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re

from check_merge_queue import private_file
from reconcile_tracker import (Reconciliation, fields, guard_tracked_evidence, issue_snapshot, number, parse_review,
                               require, sha256_string, unique_object)

ROADMAP = 19
START = "<!-- tracker-reconciliation:start -->"
END = "<!-- tracker-reconciliation:end -->"
BOX = re.compile(r"(- \[)([ xX])(\] )([^\r\n]+)(\r?\n)?")
OTHER_TASK = re.compile(r"^\s*(?:>\s*)*(?:[-*+]|[0-9]+[.)])\s+\[[ xX]\]")
UNSAFE_MARKDOWN = re.compile(r"(?mi)^\s*(?:`{3,}|~{3,})|<!--|<\?|<![A-Z]|</?[a-z][\w-]*(?:\s|/?>)")


def resume_gsd_handoff(*, tracker, project, state_dir, profile, delivery_id,
                       owner, authorized, branch, head, title, broker,
                       session_id, request_id, forge, remote,
                       base_branch="main", base_oid=None, expected_handoff_digest=None, published_result=None,
                       changes=None, risks=None, links=None):
    """Resume a reviewed handoff for an explicitly bound tracker and project.

    The caller must independently verify any published_result before supplying
    it. This entry point does not infer approval from tracker data or read the
    tracker, and delegates all publication and replay decisions to the adapter.
    """
    if authorized is not True:
        raise PermissionError("explicit current authorization is required")
    if not isinstance(remote, str) or getattr(tracker, "repo", None) != remote:
        raise ValueError("tracker repository does not match the approved remote")
    if not isinstance(branch, str) or not branch or not isinstance(head, str) or not head:
        raise ValueError("branch and head are required")
    import gsd_recovery
    from opencode import hosted_delivery_adapter

    store = gsd_recovery.open_project_store(state_dir, project, profile=profile)
    return hosted_delivery_adapter.resume_reviewed_handoff(
        store, delivery_id, owner=owner, authorized=True, title=title,
        branch=branch, head=head, changes=changes, risks=risks, links=links,
        broker=broker, session_id=session_id, request_id=request_id,
        forge=forge, remote=remote, base_branch=base_branch, base_oid=base_oid,
        expected_handoff_digest=expected_handoff_digest, published_result=published_result,
    )


def deposit_frozen_acceptance(tracker, store, checklist_id, revision, *, owner, authorized):
    """Route independently reviewed criteria through #91's existing evidence deposit."""
    from acceptance_checklist import digest as checklist_digest, require_current_issue, tracker_review
    from reconcile_tracker import deposit_evidence

    frozen, target, review = store.acceptance_checklist_state(
        checklist_id, owner=owner, authorized=authorized, revision=revision,
    )
    require(tracker.repo == frozen["repo"], "tracker repository differs from frozen issue")
    require(tracker.verify_main(target.revision) == target.revision,
            "tracker main differs from reviewed candidate")
    issue = tracker.api(f"issues/{frozen['issue']}")
    require_current_issue(frozen, issue)
    landed = [pr["number"] for pr in tracker.merges() if pr["merge_sha"] == target.revision]
    require(len(landed) == 1, "reviewed revision requires one landed PR")
    payload = tracker_review(frozen, target, review, project=store.root, merged_pr=landed[0])
    payload["tracked_checklist"] = {
        "project": store.root, "state_dir": str(Path(store.path).parent), "profile": store.profile,
        "owner": owner, "checklist_id": checklist_id, "review_digest": checklist_digest(review),
    }
    payload, entries = parse_review(payload)
    successful = tracker.successful_checks(target.revision)
    require(all(set(criterion["checks"]) <= successful for entry in entries.values()
                for criterion in entry["criteria"]),
            "tracker proof needs current successful checks at the reviewed revision")
    deposit_evidence(tracker.repo, store.root, payload, entries, target.revision,
                     {"open_issues": [issue_snapshot(issue)], "closed_issues": []},
                     allow_tracked_redeposit=True)
    return payload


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


def current_issue(tracker, issue, saved=None):
    row = tracker.api(f"issues/{issue}")
    identity = details(row)
    require(identity["number"] == issue, f"GitHub returned a different issue for #{issue}")
    if row["state"] == "closed" and saved and saved.get("close_attempted"):
        require(dict(identity, state="open") == saved["identity"] and row["body"] == saved["body"]
                and row.get("state_reason") == "completed"
                and ("closed" not in saved or issue_snapshot(row)["snapshot"] == saved["closed"]),
                f"issue #{issue} changed during closure")
    else:
        require(row["state"] == "open" and not (saved and "closed" in saved),
                f"issue #{issue} changed or is not open")
    return row


def derive_plan(tracker, main, merges, review):
    _, entries = parse_review(review)
    require(review["repo"].lower() == tracker.repo and review["main_sha"] == main,
            "reconciliation evidence is for a different repo or commit")
    prs = [row["number"] for row in merges if row["merge_sha"] == main]
    require(len(prs) == 1, "delivery evidence requires a unique landed PR at the current tip")
    checklists, unmapped = {}, []
    for issue, entry in sorted(entries.items()):
        if issue == ROADMAP:
            continue
        row = current_issue(tracker, issue)
        snapshot = check_target(row, entry["snapshot"], None)
        items = snapshot["checklist_criteria"]
        targets = {}
        for criterion in entry["criteria"]:
            if criterion["status"] != "met":
                continue
            description = criterion["description"]
            matches = [item for item in items if item["description"] == description]
            require(len(matches) <= 1 and sum(c["description"] == description for c in entry["criteria"]) == 1,
                    f"ambiguous criterion {criterion['id']!r} for issue #{issue}")
            if not matches:
                unmapped.append({"issue": issue, "criterion": criterion["id"]})
            elif not matches[0]["checked"]:
                targets[criterion["id"]] = matches[0]["line"]
        if targets:
            # Literal task lines inside Markdown examples/comments are not tasks.
            require(not UNSAFE_MARKDOWN.search(row["body"])
                    and not re.search(r"\r(?!\n)|[\v\f\x1c-\x1e\x85\u2028\u2029]", row["body"]),
                    f"issue #{issue} has Markdown that prevents safe task mapping")
            checklists[str(issue)] = targets
    if not checklists:
        return None, unmapped
    roadmap = issue_snapshot(current_issue(tracker, ROADMAP))
    return dict(pr=prs[0], branch=tracker.default_branch, review=review, checklists=checklists,
                roadmap_snapshot=roadmap["snapshot"]), unmapped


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
        require(fields(target, ("identity", "body"), ("attempted", "confirmed", "close", "close_attempted", "closed"))
                and fields(target["identity"], ("number", "title", "state"))
                and number(target["identity"]["number"]) and str(target["identity"]["number"]) == issue
                and isinstance(target["identity"]["title"], str) and target["identity"]["state"] == "open"
                and isinstance(target["body"], str)
                and ("attempted" not in target or target["attempted"] is True)
                and ("confirmed" not in target or sha256_string(target["confirmed"]))
                and ("close" not in target or (issue != str(ROADMAP) and target["close"] is True))
                and ("close_attempted" not in target or (target.get("close") and "confirmed" in target
                                                        and target["close_attempted"] is True))
                and ("closed" not in target or (target.get("close_attempted") and sha256_string(target["closed"])))
                and (not journal["complete"] or ("confirmed" in target
                     and (not target.get("close") or "closed" in target))), "invalid reconciliation journal")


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


def direct_unreopened(tracker, issue, pr, *, closing=False):
    timeline = tracker.issue_timeline(issue)
    forbidden = {"reopened"} if closing else {"reopened", "closed"}
    return (all(isinstance(event.get("event"), str) and event["event"] not in forbidden for event in timeline)
            and pr in tracker.cross_references(issue, {pr}, timeline=timeline))


def prepare(tracker, main, plan, review, entries, scope, intents, *, allow_close):
    audit = Reconciliation(tracker, main, review, entries)
    lines = [f"Verified reconciliation for PR #{plan['pr']} at `{main}`.", ""]
    proof = []
    changes = {}

    def read_target(issue, expected):
        saved = intents.get(str(issue))
        row = current_issue(tracker, issue, saved)
        snapshot = issue_snapshot(row) if row["state"] == "closed" else check_target(row, expected, saved)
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
            body = checklist_body(row["body"], selected, by_id)
            target(issue, row, body)
            tasks = snapshot["checklist_criteria"]
            eligible = (not blockers and not unfinished and tasks
                        and {task["description"] for task in tasks} == {c["description"] for c in verified}
                        and all(task["checked"] or task["line"] in selected.values() for task in tasks)
                        and not UNSAFE_MARKDOWN.search(body)
                        and all(not OTHER_TASK.match(line) or BOX.fullmatch(line) for line in body.splitlines()))
            saved = intents.get(str(issue))
            eligible = eligible and plan["pr"] in entries[issue].get("related_prs", [])
            if saved and saved.get("close"):
                require(eligible, f"issue #{issue} no longer has full closure evidence")
            elif saved is None and allow_close and eligible and direct_unreopened(tracker, issue, plan["pr"]):
                changes[str(issue)]["close"] = True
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


def reconcile(tracker, directory, main, merges, status, *, apply, publish, allow_close=False):
    plan = read_optional(directory / f"reconcile-{main}.json")
    delivery = read_optional(directory / f"evidence-{main}.json")
    journal_path = directory / f"reconciled-{main}.json"
    journal = read_optional(journal_path)
    unmapped = []
    derived = journal is not None and "derived_plan" in journal
    if derived:
        # Never derive from post-PATCH checkboxes or take a newer roadmap snapshot on retry.
        saved = journal["derived_plan"]
        require(plan is None or plan == saved, "reviewed plan conflicts with recorded delivery intent")
        require(delivery is not None and isinstance(saved, dict) and saved.get("review") == delivery,
                "delivery evidence is missing or conflicts with recorded intent")
        plan = saved
        unmapped = journal.get("unmapped", [])
    elif plan is not None:
        require(delivery is None or plan.get("review") == delivery,
                "reviewed plan conflicts with delivery evidence")
    elif journal is not None:
        require(False, "reviewed plan is missing for recorded intent")
    elif delivery is not None:
        plan, unmapped = derive_plan(tracker, main, merges, delivery)
        if plan is None:
            tracker.verify_live_tip(main)
            return {"result": "no_targets", "main_sha": main, "unmapped": unmapped}
        derived = True
    else:
        return {"result": "missing", "main_sha": main}
    review, entries, scope = validate_plan(plan, tracker, main, merges)
    identity = digest(plan)
    if journal is None:
        journal = {"plan": identity, "complete": False, "intents": {}}
        if derived:
            journal.update(derived_plan=plan, unmapped=unmapped)
    else:
        validate_journal(journal, identity, {*scope, ROADMAP})
    result = {"pr": plan["pr"], "main_sha": main, "issues": sorted(scope)}
    if unmapped:
        result["unmapped"] = unmapped
    if journal["complete"]:
        return dict(result, result="replayed",
                    closed=[issue for issue in sorted(scope) if "closed" in journal["intents"][str(issue)]])
    with guard_tracked_evidence(review):
        return _reconcile_current(
            tracker, main, plan, review, entries, scope, journal, journal_path, result, status,
            apply=apply, publish=publish, allow_close=allow_close,
        )


def _reconcile_current(tracker, main, plan, review, entries, scope, journal, journal_path, result, status,
                       *, apply, publish, allow_close):
    intents, proof = prepare(tracker, main, plan, review, entries, scope, journal["intents"],
                             allow_close=allow_close)
    closures = [issue for issue in sorted(scope) if intents[str(issue)].get("close")]
    require(not apply or not closures or allow_close, "pending closures require the separate closure opt-in")
    counts = [{"issue": item["issue"], "verified": len(item["verified_criteria"]),
               "unfinished": len(item["unfinished_criteria"]), "review_incomplete": bool(item["blockers"])}
              for item in proof]
    result.update(criteria=counts, roadmap=ROADMAP)
    if not apply:
        tracker.verify_live_tip(main)
        return dict(result, result="planned", evidence=proof,
                    checklist_lines=plan["checklists"], would_close=closures if allow_close else [])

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
                saved = intents[str(checked)]
                row = current_issue(tracker, checked, saved)
                if row["state"] == "open":
                    check_target(row, entries[checked]["snapshot"], saved)
        row = current_issue(tracker, issue, target)
        if row["state"] == "closed":
            continue  # A prior run reached closure only after confirming all body updates.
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
    for issue in closures:
        target = intents[str(issue)]
        row = current_issue(tracker, issue, target)
        require(direct_unreopened(tracker, issue, plan["pr"], closing=row["state"] == "closed"),
                f"issue #{issue} was reopened or no longer directly linked to the merged PR")
        checks = tracker.successful_checks(main)
        require(all(set(criterion["checks"]) <= checks for criterion in entries[issue]["criteria"]),
                f"issue #{issue} closure checks are no longer verified")
        tracker.verify_live_tip(main)
        row = current_issue(tracker, issue, target)
        if row["state"] == "open":
            check_target(row, entries[issue]["snapshot"], target)
            target["close_attempted"] = True
            save()
            status["tracker_writes"] = True
            row = tracker.close_verified_issue(issue)
            require(details(row) == dict(target["identity"], state="closed") and row["body"] == target["body"]
                    and row.get("state_reason") == "completed", f"GitHub did not confirm closure of issue #{issue}")
        target["closed"] = issue_snapshot(row)["snapshot"]
        save()
    journal["complete"] = True
    save()
    del status["pending_reconciliation"]
    return dict(result, result="applied", roadmap=ROADMAP, closed=closures)
