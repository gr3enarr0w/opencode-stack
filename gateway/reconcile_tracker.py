#!/usr/bin/env python3
"""Reconcile GitHub issues against a reviewed snapshot of main."""

import argparse
import collections
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlencode
import re
import subprocess
import sys
from functools import lru_cache


REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
SHA = re.compile(r"[0-9a-f]{40}")
CHECKLIST_ITEM = re.compile(r"- \[([ xX])\] ([^\r\n]+)")
ISSUE_REFERENCE = re.compile(r"(?<![A-Za-z0-9_/])#([1-9][0-9]*)\b")
LINK_REFERENCE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(issues|pull)/([1-9][0-9]*)\b",
    re.IGNORECASE)


class ReconcileError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ReconcileError(message)


def number(value):
    return type(value) is int and value > 0


def text(value):
    return isinstance(value, str) and bool(value.strip())


def sha(value):
    return isinstance(value, str) and bool(SHA.fullmatch(value))


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def fields(value, required, optional=()):
    return (isinstance(value, dict) and set(required) <= value.keys()
            and value.keys() <= set(required) | set(optional))


def file_map(value):
    return isinstance(value, dict) and bool(value) and all(
        not set(path.split('/')) & {'', '.', '..'} and '\0' not in path
        and sha(blob) for path, blob in value.items()
    )


def read_review(path):
    if path is None:
        return None, {}
    return parse_review(json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object))


def parse_review(review):
    require(fields(review, ("repo", "main_sha", "reviewer", "issues"), ("tracked_checklist",))
            and text(review["repo"]) and REPO.fullmatch(review["repo"])
            and sha(review["main_sha"]) and text(review["reviewer"])
            and isinstance(review["issues"], list), "invalid evidence header")
    entries = {}
    for entry in review["issues"]:
        require(fields(entry, ("number", "snapshot", "complete", "criteria"),
                       ("related_prs", "duplicate_candidates"))
                and number(entry["number"]) and sha256_string(entry["snapshot"])
                and type(entry["complete"]) is bool
                and isinstance(entry["criteria"], list), "invalid issue evidence")
        issue = entry["number"]
        require(issue not in entries, f"duplicate evidence for issue #{issue}")
        entries[issue] = entry
        for key in ("related_prs", "duplicate_candidates"):
            values = entry.get(key, [])
            require(isinstance(values, list) and all(map(number, values))
                    and len(set(values)) == len(values) and issue not in values,
                    f"invalid {key} for issue #{issue}")
        ids = set()
        for criterion in entry["criteria"]:
            basic = ("id", "description", "status", "note")
            proof = ("implementation", "tests", "checks")
            require(fields(criterion, basic, proof)
                    and all(text(criterion[key]) for key in ("id", "description", "note"))
                    and criterion["status"] in ("met", "unfinished"),
                    f"invalid criterion for issue #{issue}")
            key = criterion["id"]
            require(key not in ids, f"duplicate criterion {key!r} for issue #{issue}")
            ids.add(key)
            if criterion["status"] == "met":
                require(fields(criterion, basic + proof)
                        and file_map(criterion["implementation"]) and file_map(criterion["tests"])
                        and isinstance(criterion["checks"], list) and criterion["checks"]
                        and all(map(number, criterion["checks"]))
                        and len(set(criterion["checks"])) == len(criterion["checks"]),
                        f"missing or invalid proof for issue #{issue} criterion {key!r}")
            else:
                require(fields(criterion, basic), f"unexpected proof for unfinished criterion {key!r}")
    if "tracked_checklist" in review:
        binding = review["tracked_checklist"]
        require(len(entries) == 1
                and fields(binding, ("project", "state_dir", "profile", "owner", "checklist_id", "review_digest"))
                and all(text(binding[key]) and Path(binding[key]).is_absolute() for key in ("project", "state_dir"))
                and binding["profile"] in ("work", "personal") and text(binding["owner"])
                and all(sha256_string(binding[key]) for key in ("checklist_id", "review_digest")),
                "invalid tracked checklist binding")
    return review, entries


@contextmanager
def guard_tracked_evidence(review):
    """Keep a deposited tracked-source proof current across the guarded write."""
    binding = review.get("tracked_checklist") if isinstance(review, dict) else None
    if binding is None:
        yield
        return
    _, entries = parse_review(review)
    issue, entry = next(iter(entries.items()))
    from gsd_recovery import RecoveryConflict, hold_tracked_review

    with ExitStack() as stack:
        try:
            stack.enter_context(hold_tracked_review(
                binding, review["repo"], review["main_sha"], issue, entry["snapshot"],
            ))
        except RecoveryConflict as error:
            raise ReconcileError(str(error)) from error
        yield


def sha256_string(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


class Tracker:
    default_branch = "main"

    def __init__(self, repo, checkout):
        self.repo = repo
        self.checkout = checkout
        self.env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_PAGER": ""}

    def run(self, args, *, data=None, codes=(0,)):
        result = subprocess.run(
            args, cwd=self.checkout, env=self.env,
            stdin=subprocess.DEVNULL if data is None else None, input=data,
            capture_output=True, timeout=120, check=False, shell=False,
        )
        if result.returncode not in codes:
            detail = result.stderr.decode("utf-8", errors="replace").strip()[:500]
            raise ReconcileError(f"{args[0]} exited {result.returncode}: {detail}")
        return result

    def git(self, *args, codes=(0,)):
        return self.run(["git", "--no-optional-locks", "--no-replace-objects",
                         "--literal-pathspecs", "-c", "core.fsmonitor=false", *args], codes=codes)

    def api(self, endpoint, *, paginate=False, patch=None):
        args = ["gh", "api", "--hostname", "github.com", "--method",
                "PATCH" if patch is not None else "GET",
                "-H", "Accept: application/vnd.github+json",
                "-H", "X-GitHub-Api-Version: 2022-11-28"]
        if paginate:
            args += ["--paginate", "--slurp"]
        if patch is not None:
            args += ["--input", "-"]
        args.append(f"repos/{self.repo}/{endpoint}")
        data = None if patch is None else json.dumps(patch).encode("utf-8")
        return json.loads(self.run(args, data=data).stdout)

    def pages(self, endpoint, *, key=None):
        pages = self.api(endpoint, paginate=True)
        require(isinstance(pages, list) and pages, f"missing pages from {endpoint}")
        rows = []
        for page in pages:
            if key is not None:
                require(isinstance(page, dict), f"invalid page from {endpoint}")
                page = page.get(key)
            require(isinstance(page, list) and all(isinstance(row, dict) for row in page),
                    f"invalid page from {endpoint}")
            rows.extend(page)
        return rows

    def verify_main(self, expected=None):
        ref = self.api("git/ref/heads/main")
        obj = ref.get("object") if isinstance(ref, dict) else None
        require(isinstance(obj, dict) and ref.get("ref") == "refs/heads/main"
                and obj.get("type") == "commit" and sha(obj.get("sha")), "invalid GitHub main ref")
        main = obj["sha"]
        require(expected is None or main == expected, "GitHub main moved; reconcile again")
        head = self.git("rev-parse", "--verify", "HEAD").stdout.strip().decode("ascii")
        require(head == main, f"checkout HEAD is {head}; GitHub main is {main}")
        require(not self.git("status", "--porcelain=v1", "--untracked-files=no",
                             "--ignore-submodules=none").stdout, "tracked checkout is not clean")
        return main

    def issues(self):
        rows = self.pages("issues?state=all&sort=created&direction=asc&per_page=100")
        result = {}
        for row in rows:
            if "pull_request" in row:
                continue
            issue = issue_snapshot(row)
            require(issue["number"] not in result, "duplicate issue in paginated inventory; retry")
            result[issue["number"]] = issue
        return result

    def merges(self):
        query = urlencode(dict(state="closed", base=self.default_branch, sort="created",
                               direction="asc", per_page=100))
        rows = self.pages(f"pulls?{query}")
        result = {}
        for row in rows:
            require("merged_at" in row, "missing PR merge status")
            if row["merged_at"] is None:
                continue
            pr = row.get("number")
            require(number(pr) and text(row.get("title")) and text(row["merged_at"])
                    and sha(row.get("merge_commit_sha")) and isinstance(row.get("base"), dict)
                    and row["base"].get("ref") == self.default_branch, "invalid merged PR record")
            require(pr not in result, "duplicate merged PR in paginated inventory; retry")
            result[pr] = {"number": pr, "title": row["title"], "merged_at": row["merged_at"],
                          "merge_sha": row["merge_commit_sha"]}
        return result

    def issue_timeline(self, issue):
        return self.pages(f"issues/{issue}/timeline?per_page=100")

    def cross_references(self, issue, merges, *, timeline=None):
        rows = self.issue_timeline(issue) if timeline is None else timeline
        source_repo = f"https://api.github.com/repos/{self.repo}".lower()
        result = set()
        for row in rows:
            source = row.get("source")
            if row.get("event") != "cross-referenced" or not isinstance(source, dict):
                continue
            linked = source.get("issue")
            if (isinstance(linked, dict) and "pull_request" in linked
                    and str(linked.get("repository_url", "")).lower() == source_repo
                    and number(linked.get("number")) and linked["number"] in merges):
                result.add(linked["number"])
        return result

    def successful_checks(self, main):
        rows = self.pages(f"commits/{main}/check-runs?filter=latest&per_page=100", key="check_runs")
        return {row["id"] for row in rows if number(row.get("id"))
                and row.get("head_sha") == main and row.get("status") == "completed"
                and row.get("conclusion") == "success"}


def checklist_items(body):
    if not isinstance(body, str):
        return []
    items = []
    for line_number, line in enumerate(body.splitlines(), 1):
        match = CHECKLIST_ITEM.fullmatch(line)
        if match:
            items.append({"line": line_number, "description": match.group(2),
                          "checked": match.group(1) != " "})
    return items


def body_references(body):
    if not isinstance(body, str):
        return {"numbers": [], "links": []}
    numbers = sorted({int(value) for value in ISSUE_REFERENCE.findall(body)})
    links = sorted({(match.group(1).lower(), match.group(2).lower(),
                     match.group(3).lower(), int(match.group(4)))
                    for match in LINK_REFERENCE.finditer(body)})
    return {"numbers": numbers,
            "links": [{"repo": f"{owner}/{repo}", "kind": kind, "number": value}
                      for owner, repo, kind, value in links]}


def issue_snapshot(row):
    require(isinstance(row, dict) and "pull_request" not in row
            and number(row.get("number")) and isinstance(row.get("title"), str)
            and row.get("state") in ("open", "closed") and text(row.get("updated_at"))
            and "body" in row and (row["body"] is None or isinstance(row["body"], str)),
            "invalid issue record")
    checklist = checklist_items(row["body"])
    references = body_references(row["body"])
    snapshot = {key: row[key] for key in ("number", "title", "state", "updated_at", "body")}
    # Bind review to the content and revision, without printing the entire body.
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("ascii")
    del snapshot["body"]
    snapshot["snapshot"] = hashlib.sha256(encoded).hexdigest()
    snapshot["checklist_criteria"] = checklist
    snapshot["body_references"] = references
    return snapshot


def normalized_title(title):
    return " ".join(title.split()).casefold()


class Reconciliation:
    def __init__(self, tracker, main, review, entries):
        self.tracker = tracker
        self.main = main
        self.review = review
        self.entries = entries
        self.review_matches = (review is not None and review["repo"].lower() == tracker.repo.lower()
                               and review["main_sha"] == main)
        self.checks = None

    @lru_cache(maxsize=None)
    def blob(self, path):
        data = self.tracker.git("ls-tree", "-z", "--full-tree", self.main, "--", path).stdout
        if data.endswith(b"\0") and data.count(b"\0") == 1 and b"\t" in data:
            metadata, name = data[:-1].split(b"\t", 1)
            mode, kind, oid = metadata.split()
            if name == os.fsencode(path) and mode in (b"100644", b"100755") and kind == b"blob":
                return oid.decode("ascii")
        return None

    @lru_cache(maxsize=None)
    def landed(self, commit):
        # A missing object (for example in a shallow checkout) is not proof.
        obj = self.tracker.git("cat-file", "-t", commit, codes=(0, 1, 128))
        if obj.returncode or obj.stdout.strip() != b"commit":
            return False
        return self.tracker.git("merge-base", "--is-ancestor", commit, self.main,
                                codes=(0, 1)).returncode == 0

    @lru_cache(maxsize=None)
    def changed_paths(self, commit):
        if not sha(commit):
            return frozenset()
        parents = self.tracker.git("rev-list", "--parents", "-n", "1", commit, codes=(0, 1, 128))
        if parents.returncode:
            return frozenset()
        parts = parents.stdout.decode("ascii", "ignore").split()
        if not parts or parts[0] != commit:
            return frozenset()
        if len(parts) >= 2:
            diff = self.tracker.git("diff", "-z", "--name-only", "--no-renames",
                                    parts[1], commit, codes=(0, 1, 128))
        else:
            diff = self.tracker.git("diff-tree", "-z", "--no-commit-id", "--name-only",
                                    "--no-renames", "--root", "-r", commit, codes=(0, 1, 128))
        if diff.returncode:
            return frozenset()
        return frozenset(os.fsdecode(path) for path in diff.stdout.split(b"\0") if path)

    def coverage(self, issue, entry, fresh, unfinished, verified):
        checklist = issue.get("checklist_criteria")
        if not isinstance(checklist, list):
            checklist = []
        criteria = entry["criteria"] if entry is not None else []
        verified_ids = {row["id"] for row in verified}
        unfinished_map = {row["id"]: row for row in unfinished}
        blockers = []
        checklist_by_description = collections.defaultdict(list)
        for item in checklist:
            checklist_by_description[item["description"]].append(item)
        duplicate_checklist = sorted(description for description, items in
                                     checklist_by_description.items() if len(items) > 1)
        if duplicate_checklist:
            blockers.append("ambiguous issue checklist criteria: " + ", ".join(duplicate_checklist))
        criteria_by_description = collections.defaultdict(list)
        for criterion in criteria:
            criteria_by_description[criterion["description"]].append(criterion)
        ambiguous_criteria = sorted(
            set(description for description, items in criteria_by_description.items()
                if len(items) > 1) & set(checklist_by_description))
        if fresh and ambiguous_criteria:
            blockers.append("ambiguous review criteria: " + ", ".join(ambiguous_criteria))
        if checklist and fresh:
            missing = sorted(set(checklist_by_description) - set(criteria_by_description))
            if missing:
                blockers.append("review does not cover checklist criteria: " + ", ".join(missing))

        def reviewed_status(criterion):
            if criterion["id"] in verified_ids:
                return "verified", []
            row = unfinished_map.get(criterion["id"])
            if row is not None:
                return "unfinished", list(row["reasons"])
            return "unreviewed", ["review is incomplete or ambiguous"]

        rows = []
        if checklist:
            for item in checklist:
                description = item["description"]
                if description in duplicate_checklist:
                    status, reasons = "ambiguous", ["duplicate issue checklist description"]
                elif not fresh:
                    status, reasons = "unreviewed", ["review is stale or missing"]
                else:
                    matches = criteria_by_description.get(description, [])
                    if not matches:
                        status, reasons = "unreviewed", ["no reviewed criterion for checklist item"]
                    elif len(matches) > 1:
                        status, reasons = "ambiguous", ["duplicate reviewed criterion description"]
                    else:
                        status, reasons = reviewed_status(matches[0])
                rows.append({"source": "checklist", "line": item["line"],
                             "description": description, "checked": item["checked"],
                             "status": status, "reasons": reasons})
            if fresh:
                for criterion in criteria:
                    if criterion["description"] not in checklist_by_description:
                        status, reasons = reviewed_status(criterion)
                        rows.append({"source": "review", "line": None,
                                     "criterion_id": criterion["id"],
                                     "description": criterion["description"], "checked": None,
                                     "status": status, "reasons": reasons})
        else:
            for criterion in criteria:
                if not fresh:
                    status, reasons = "unreviewed", ["criterion evidence is stale"]
                else:
                    status, reasons = reviewed_status(criterion)
                rows.append({"source": "review", "line": None,
                             "criterion_id": criterion["id"],
                             "description": criterion["description"], "checked": None,
                             "status": status, "reasons": reasons})
        counts = {status: sum(1 for row in rows if row["status"] == status)
                  for status in ("verified", "unfinished", "unreviewed", "ambiguous")}
        coverage = dict(counts, checklist_found=bool(checklist),
                        complete=bool(fresh and entry["complete"] and rows
                                      and not counts["unreviewed"] and not counts["ambiguous"]),
                        criteria=rows)
        return coverage, blockers

    def assess(self, issue):
        entry = self.entries.get(issue["number"])
        fresh = (entry is not None and self.review_matches
                 and entry["snapshot"] == issue["snapshot"])
        blockers = []
        if entry is None:
            blockers.append("review and enumerate acceptance criteria")
        elif not fresh:
            blockers.append("review is stale or for a different repository")
        elif not entry["complete"] or not entry["criteria"]:
            blockers.append("review has not enumerated all acceptance criteria")
        unfinished = []
        verified = []
        for criterion in entry["criteria"] if entry else []:
            reasons = []
            if not fresh:
                reasons.append("criterion evidence is stale")
            elif criterion["status"] == "unfinished":
                reasons.append("reviewed as unfinished")
            else:
                for kind in ("implementation", "tests"):
                    for path, oid in criterion[kind].items():
                        if self.blob(path) != oid:
                            reasons.append(f"{kind} blob missing or changed: {path}")
                if self.checks is None:
                    self.checks = self.tracker.successful_checks(self.main)
                for check in criterion["checks"]:
                    if check not in self.checks:
                        reasons.append(f"check run {check} is not a latest successful run on main")
            if reasons:
                unfinished.append({"id": criterion["id"], "description": criterion["description"],
                                   "note": criterion["note"], "reasons": reasons})
            else:
                verified.append(criterion)
        _, coverage_blockers = self.coverage(issue, entry if fresh else None, fresh,
                                             unfinished, verified)
        blockers.extend(coverage_blockers)
        if blockers[:len(blockers) - len(coverage_blockers)] or any(
                row.startswith("ambiguous") for row in coverage_blockers):
            verified = []
        return blockers, unfinished, entry if fresh else None, verified

    def resolve_body_references(self, issue, issues, merges):
        references = issue.get("body_references")
        if not isinstance(references, dict):
            return set(), set(), set(), set()
        referenced_prs, referenced_issues = set(), set()
        ambiguous, unresolved = set(), set()
        issue_id = issue["number"]
        for value in references.get("numbers", []):
            if not number(value) or value == issue_id:
                continue
            in_issues, in_merges = value in issues, value in merges
            if in_issues and in_merges:
                ambiguous.add(value)
            elif in_issues:
                referenced_issues.add(value)
            elif in_merges:
                referenced_prs.add(value)
            else:
                unresolved.add(value)
        repo = self.tracker.repo.lower()
        for link in references.get("links", []):
            if not isinstance(link, dict) or str(link.get("repo", "")).lower() != repo:
                continue
            value, kind = link.get("number"), link.get("kind")
            if not number(value) or value == issue_id:
                continue
            if kind == "pull":
                if value in merges and value not in issues:
                    referenced_prs.add(value)
                elif value in merges and value in issues:
                    ambiguous.add(value)
                else:
                    unresolved.add(value)
            elif kind == "issues":
                if value in issues and value not in merges:
                    referenced_issues.add(value)
                elif value in issues and value in merges:
                    ambiguous.add(value)
                else:
                    unresolved.add(value)
        return referenced_prs, referenced_issues, ambiguous, unresolved

    def report(self, proposed_title):
        issues = self.tracker.issues()
        merges = self.tracker.merges()
        titles = collections.defaultdict(list)
        for issue in sorted(issues.values(), key=lambda row: row["number"]):
            key = normalized_title(issue["title"])
            if key:
                titles[key].append(issue["number"])
        roadmap = {key: [] for key in ("review_missed_merges", "triage_duplicates",
                                       "ready_for_authorized_close", "finish_criteria",
                                       "needs_review", "inspect_indirect_evidence")}
        open_ids = [issue_id for issue_id in sorted(issues)
                    if issues[issue_id]["state"] == "open"]
        refs_by_issue = {issue_id: self.tracker.cross_references(issue_id, merges)
                         for issue_id in open_ids}
        entry_paths = {}
        for issue_id, issue in issues.items():
            entry = self.entries.get(issue_id)
            if self.review_matches and entry and entry["snapshot"] == issue["snapshot"]:
                paths = set()
                for criterion in entry["criteria"]:
                    if criterion["status"] == "met":
                        paths.update(criterion["implementation"])
                        paths.update(criterion["tests"])
                if paths:
                    entry_paths[issue_id] = paths
        path_to_issues = collections.defaultdict(set)
        for issue_id, paths in entry_paths.items():
            for path in paths:
                path_to_issues[path].add(issue_id)
        records = []
        for issue_id in open_ids:
            issue = issues[issue_id]
            blockers, unfinished, entry, verified = self.assess(issue)
            coverage, _ = self.coverage(issue, entry, entry is not None, unfinished, verified)
            refs = refs_by_issue[issue_id]
            reviewed_prs = set(entry.get("related_prs", [])) if entry else set()
            reviewed_duplicates = set(entry.get("duplicate_candidates", [])) if entry else set()
            referenced_prs, referenced_issues, ambiguous_refs, unresolved_refs = \
                self.resolve_body_references(issue, issues, merges)
            pr_sources = collections.defaultdict(set)
            for pr in refs:
                pr_sources[pr].add("github_cross_reference")
            for pr in reviewed_prs:
                pr_sources[pr].add("review")
            for pr in referenced_prs:
                pr_sources[pr].add("issue_body_reference")
            matched_paths = {}
            paths = entry_paths.get(issue_id, set())
            if paths:
                for pr, merge in merges.items():
                    changed = self.changed_paths(merge["merge_sha"]) & paths
                    if changed:
                        pr_sources[pr].add("path_overlap")
                        matched_paths[pr] = sorted(changed)
            source_order = ("github_cross_reference", "review", "issue_body_reference",
                            "path_overlap")
            related = []
            for pr in sorted(pr_sources):
                if pr not in merges:
                    continue
                row = dict(merges[pr], on_verified_main=self.landed(merges[pr]["merge_sha"]),
                           sources=[source for source in source_order
                                    if source in pr_sources[pr]])
                if pr in matched_paths:
                    row["matched_paths"] = matched_paths[pr]
                related.append(row)
            shared_evidence = []
            if paths:
                shared_paths = collections.defaultdict(set)
                for path in paths:
                    for other in path_to_issues[path]:
                        if other != issue_id and other in issues:
                            shared_paths[other].add(path)
                shared_evidence = [{"number": other, "state": issues[other]["state"],
                                    "paths": sorted(shared_paths[other])}
                                   for other in sorted(shared_paths)]
            records.append({
                "issue": issue, "blockers": blockers, "unfinished": unfinished,
                "entry": entry, "verified": verified, "coverage": coverage,
                "related": related, "related_prs": {row["number"] for row in related},
                "reviewed_prs": reviewed_prs, "reviewed_duplicates": reviewed_duplicates,
                "referenced_prs": referenced_prs, "referenced_issues": referenced_issues,
                "ambiguous_refs": ambiguous_refs, "unresolved_refs": unresolved_refs,
                "path_overlaps": [{"number": pr, "merge_sha": merges[pr]["merge_sha"],
                                   "matched_paths": matched_paths[pr]}
                                  for pr in sorted(matched_paths)],
                "shared_evidence": shared_evidence,
            })
        pr_to_issues = collections.defaultdict(set)
        for record in records:
            for pr in record["related_prs"]:
                pr_to_issues[pr].add(record["issue"]["number"])
        open_issues = []
        for record in records:
            issue = record["issue"]
            issue_id = issue["number"]
            exact = set(titles.get(normalized_title(issue["title"]), [])) - {issue_id}
            duplicate_sources = collections.defaultdict(set)
            for other in exact:
                if other in issues:
                    duplicate_sources[other].add("exact_title")
            for other in record["reviewed_duplicates"]:
                if other in issues:
                    duplicate_sources[other].add("review")
            for item in record["shared_evidence"]:
                duplicate_sources[item["number"]].add("shared_evidence_paths")
            for pr in record["related_prs"]:
                for other in pr_to_issues[pr]:
                    if other != issue_id:
                        duplicate_sources[other].add("shared_merged_pr")
            shared_pr_map = collections.defaultdict(set)
            for other, sources in duplicate_sources.items():
                if "shared_merged_pr" in sources:
                    shared_pr_map[other] = sorted(record["related_prs"] &
                                                  next(row["related_prs"] for row in records
                                                       if row["issue"]["number"] == other))
            shared_pr_issues = [{"number": other, "prs": shared_pr_map[other]}
                                for other in sorted(shared_pr_map)]
            duplicate_order = ("exact_title", "review", "shared_evidence_paths",
                               "shared_merged_pr")
            duplicate_ids = sorted((exact | record["reviewed_duplicates"] |
                                    set(duplicate_sources)) & issues.keys())
            duplicates = [dict(issues[other], sources=[source for source in duplicate_order
                                                       if source in duplicate_sources[other]])
                          for other in duplicate_ids]
            unresolved = {"related_prs": sorted(record["reviewed_prs"] - merges.keys()),
                          "duplicate_candidates": sorted(record["reviewed_duplicates"] - issues.keys())}
            indirect = {
                "referenced_issues": [{"number": value, "state": issues[value]["state"]}
                                      for value in sorted(record["referenced_issues"])],
                "referenced_prs": sorted(record["referenced_prs"]),
                "path_overlap_prs": record["path_overlaps"],
                "shared_evidence_issues": record["shared_evidence"],
                "shared_merged_pr_issues": shared_pr_issues,
                "ambiguous_references": sorted(record["ambiguous_refs"]),
                "unresolved_references": sorted(record["unresolved_refs"]),
            }
            has_indirect = any(indirect[key] for key in (
                "referenced_issues", "referenced_prs", "path_overlap_prs",
                "shared_evidence_issues", "shared_merged_pr_issues", "ambiguous_references"))
            if any(pr["on_verified_main"] for pr in record["related"]):
                roadmap["review_missed_merges"].append(issue_id)
            if duplicates or unresolved["duplicate_candidates"]:
                roadmap["triage_duplicates"].append(issue_id)
            if not record["blockers"] and not record["unfinished"]:
                roadmap["ready_for_authorized_close"].append(issue_id)
            if record["unfinished"] and record["entry"] is not None:
                roadmap["finish_criteria"].append(issue_id)
            if record["blockers"]:
                roadmap["needs_review"].append(issue_id)
            if has_indirect:
                roadmap["inspect_indirect_evidence"].append(issue_id)
            open_issues.append(dict(issue, blockers=record["blockers"],
                                    unfinished_criteria=record["unfinished"],
                                    verified_criteria=record["verified"],
                                    criterion_coverage=record["coverage"],
                                    indirect_evidence=indirect,
                                    related_merged_prs=record["related"],
                                    duplicate_candidates=duplicates,
                                    unresolved_review_links=unresolved))
        self.tracker.verify_main(self.main)
        coverage_summary = {
            key: sum(issue["criterion_coverage"][key] for issue in open_issues)
            for key in ("verified", "unfinished", "unreviewed", "ambiguous")}
        coverage_summary["issues"] = [
            {"number": issue["number"], **{key: issue["criterion_coverage"][key]
             for key in ("verified", "unfinished", "unreviewed", "ambiguous")}}
            for issue in open_issues]
        indirect_summary = {
            "issues": roadmap["inspect_indirect_evidence"],
            "ambiguous_references": sorted({value for issue in open_issues
                                            for value in issue["indirect_evidence"]["ambiguous_references"]}),
            "unresolved_references": sorted({value for issue in open_issues
                                             for value in issue["indirect_evidence"]["unresolved_references"]}),
        }
        return {"repo": self.tracker.repo, "main_sha": self.main, "roadmap": roadmap,
                "issue_count": len(issues), "open_issues": open_issues,
                "closed_issues": [issues[n] for n in sorted(issues) if issues[n]["state"] == "closed"],
                "merged_main_pr_count": len(merges),
                "criterion_coverage": coverage_summary,
                "indirect_evidence": indirect_summary,
                "evidence_referencing_missing_issues": sorted(self.entries.keys() - issues.keys()),
                "proposed_title": proposed_title,
                "proposed_title_candidates": [issues[n] for n in
                    titles.get(normalized_title(proposed_title), [])] if proposed_title else []}

    def apply(self, issue_id):
        with guard_tracked_evidence(self.review):
            return self._apply(issue_id)

    def _apply(self, issue_id):
        endpoint = f"issues/{issue_id}"
        issue = issue_snapshot(self.tracker.api(endpoint))
        require(issue["number"] == issue_id, "GitHub returned a different issue")
        if issue["state"] == "closed":
            return "already_closed"
        blockers, unfinished, _, _ = self.assess(issue)
        require(not blockers and not unfinished,
                f"issue #{issue_id} cannot close; run the read-only report for evidence blockers")
        # Verify main before the final issue read so an edit during that check is
        # observed. GitHub has no CAS covering both inputs; changes after the final
        # reads and before the write still remain possible.
        self.tracker.verify_main(self.main)
        current = issue_snapshot(self.tracker.api(endpoint))
        require(current == issue, "issue changed during reconciliation; review again")
        result = issue_snapshot(self.tracker.api(endpoint, patch={"state": "closed", "state_reason": "completed"}))
        require(result["number"] == issue_id and result["state"] == "closed",
                "GitHub did not confirm the closure; inspect the issue before retrying")
        return "closed"


def _same_stale_tracked_scope(existing, review):
    """A different live digest can replace only evidence for the same tracked freeze."""
    if not isinstance(existing, dict) or "tracked_checklist" not in existing or "tracked_checklist" not in review:
        return False
    _, old_entries = parse_review(existing)
    _, new_entries = parse_review(review)
    old, new = existing["tracked_checklist"], review["tracked_checklist"]
    return (
        (existing["repo"], existing["main_sha"]) == (review["repo"], review["main_sha"])
        and old["review_digest"] != new["review_digest"]
        and all(old[key] == new[key] for key in
                ("project", "state_dir", "profile", "owner", "checklist_id"))
        and {issue: entry["snapshot"] for issue, entry in old_entries.items()}
        == {issue: entry["snapshot"] for issue, entry in new_entries.items()}
    )


def deposit_evidence(repo, checkout, review, entries, commit, report, *, allow_tracked_redeposit=False):
    if os.environ.get("OPENCODE_TRACKER_RECONCILE") != "1":
        return
    env_repo = os.environ.get("OPENCODE_TRACKER_REPO")
    require(text(env_repo) and REPO.fullmatch(env_repo)
            and env_repo.split("/")[1] not in (".", "..")
            and env_repo.lower() == repo.lower(),
            "OPENCODE_TRACKER_REPO does not match --repo")
    state = os.environ.get("OPENCODE_TRACKER_STATE_DIR")
    require(text(state) and Path(state).is_absolute(),
            "OPENCODE_TRACKER_STATE_DIR must be an absolute existing private directory")
    require(review["repo"].lower() == repo.lower(),
            "review evidence is for a different repository")
    require(review["main_sha"] == commit, "review evidence is stale for the current main")
    current = {row["number"]: row["snapshot"]
               for row in report["open_issues"] + report["closed_issues"]}
    for issue, entry in entries.items():
        require(current.get(issue) == entry["snapshot"],
                f"review evidence for issue #{issue} is stale or references a missing issue")
    import fcntl
    from check_merge_queue import private_file
    from review_after_merge import publish, require_private_directory
    try:
        root = Path(state).resolve(strict=True)
    except OSError as error:
        raise ReconcileError("OPENCODE_TRACKER_STATE_DIR must be an existing private directory") from error
    for source in (Path(__file__).resolve().parents[1], Path(checkout).resolve()):
        require(root != source and source not in root.parents,
                "state directory must be outside the checkout")
    require_private_directory(root)
    directory = root / repo.lower().replace("/", "+")
    directory.mkdir(mode=0o700, exist_ok=True)
    require_private_directory(directory)
    path = directory / f"evidence-{commit}.json"
    with guard_tracked_evidence(review), private_file(directory / "audit.lock", os.O_RDWR | os.O_CREAT) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ReconcileError("another audit is running; retry after it finishes") from error
        try:
            with private_file(path, os.O_RDONLY) as stream:
                try:
                    existing = json.load(stream, object_pairs_hook=unique_object)
                except (ReconcileError, ValueError) as error:
                    raise ReconcileError(
                        "existing reconciliation evidence is invalid; refusing to overwrite") from error
        except FileNotFoundError:
            publish(path, review)
        else:
            if existing == review:
                return
            require(allow_tracked_redeposit and _same_stale_tracked_scope(existing, review),
                    "conflicting reconciliation evidence already exists; refusing to overwrite")
            # Audit/apply uses this same lock and persists any write intent before
            # calling the tracker. Never reinterpret an existing plan or intent.
            require(not any(os.path.lexists(directory / f"{name}-{commit}.json")
                            for name in ("reconcile", "reconciled")),
                    "cannot replace tracked evidence after a reconciliation plan or write intent exists")
            publish(path, review)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub.com OWNER/REPO")
    parser.add_argument("--checkout", type=Path, default=Path.cwd(), help="trusted checkout of GitHub main")
    parser.add_argument("--evidence", type=Path, help="local human-reviewed evidence JSON")
    parser.add_argument("--proposed-title", help="check exact-title duplicates before opening an issue")
    parser.add_argument("--apply", metavar="ISSUE", type=int, help="authorize closing exactly one issue")
    args = parser.parse_args(argv)
    if not REPO.fullmatch(args.repo) or args.repo.split('/')[1] in ('.', '..'):
        parser.error("--repo must be a GitHub.com OWNER/REPO")
    if args.apply is not None and (not number(args.apply) or args.evidence is None
                                   or args.proposed_title is not None):
        parser.error("--apply requires a positive issue number and --evidence, without --proposed-title")
    try:
        review, entries = read_review(args.evidence)
        tracker = Tracker(args.repo, args.checkout)
        commit = tracker.verify_main()
        reconciliation = Reconciliation(tracker, commit, review, entries)
        if args.apply is None:
            output = reconciliation.report(args.proposed_title)
            if review is not None and args.proposed_title is None:
                deposit_evidence(args.repo, args.checkout, review, entries, commit, output)
        else:
            output = {"repo": args.repo, "main_sha": commit, "number": args.apply,
                      "result": reconciliation.apply(args.apply)}
        print(json.dumps(output, indent=2))
    except (ReconcileError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"reconcile-tracker: {json.dumps(str(error))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
