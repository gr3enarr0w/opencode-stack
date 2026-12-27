#!/usr/bin/env python3
"""Reconcile GitHub issues against a reviewed snapshot of main."""

import argparse
import collections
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
    require(fields(review, ("repo", "main_sha", "reviewer", "issues"))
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
    return review, entries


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

    def cross_references(self, issue, merges):
        rows = self.pages(f"issues/{issue}/timeline?per_page=100")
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


def issue_snapshot(row):
    require(isinstance(row, dict) and "pull_request" not in row
            and number(row.get("number")) and isinstance(row.get("title"), str)
            and row.get("state") in ("open", "closed") and text(row.get("updated_at"))
            and "body" in row and (row["body"] is None or isinstance(row["body"], str)),
            "invalid issue record")
    snapshot = {key: row[key] for key in ("number", "title", "state", "updated_at", "body")}
    # Bind review to the content and revision, without printing the entire body.
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("ascii")
    del snapshot["body"]
    snapshot["snapshot"] = hashlib.sha256(encoded).hexdigest()
    return snapshot


def normalized_title(title):
    return " ".join(title.split()).casefold()


class Reconciliation:
    def __init__(self, tracker, main, review, entries):
        self.tracker = tracker
        self.main = main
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
        return blockers, unfinished, entry if fresh else None, verified

    def report(self, proposed_title):
        issues = self.tracker.issues()
        merges = self.tracker.merges()
        titles = collections.defaultdict(list)
        for issue in sorted(issues.values(), key=lambda row: row["number"]):
            key = normalized_title(issue["title"])
            if key:
                titles[key].append(issue["number"])
        roadmap = {key: [] for key in ("review_missed_merges", "triage_duplicates",
                                       "ready_for_authorized_close", "finish_criteria", "needs_review")}
        open_issues = []
        for issue_id in sorted(issues):
            issue = issues[issue_id]
            if issue["state"] != "open":
                continue
            blockers, unfinished, entry, verified = self.assess(issue)
            refs = self.tracker.cross_references(issue_id, merges)
            reviewed_prs = set(entry.get("related_prs", [])) if entry else set()
            reviewed_duplicates = set(entry.get("duplicate_candidates", [])) if entry else set()
            related = [dict(merges[pr], on_verified_main=self.landed(merges[pr]["merge_sha"]),
                            sources=[source for source, ids in (("github_cross_reference", refs),
                                                                 ("review", reviewed_prs)) if pr in ids])
                       for pr in sorted((refs | reviewed_prs) & merges.keys())]
            exact = set(titles.get(normalized_title(issue["title"]), [])) - {issue_id}
            duplicates = [dict(issues[other], sources=[source for source, ids in
                               (("exact_title", exact), ("review", reviewed_duplicates)) if other in ids])
                          for other in sorted((exact | reviewed_duplicates) & issues.keys())]
            unresolved = {"related_prs": sorted(reviewed_prs - merges.keys()),
                          "duplicate_candidates": sorted(reviewed_duplicates - issues.keys())}
            if any(pr["on_verified_main"] for pr in related):
                roadmap["review_missed_merges"].append(issue_id)
            if duplicates or unresolved["duplicate_candidates"]:
                roadmap["triage_duplicates"].append(issue_id)
            if not blockers and not unfinished:
                roadmap["ready_for_authorized_close"].append(issue_id)
            if unfinished and entry is not None:
                roadmap["finish_criteria"].append(issue_id)
            if blockers:
                roadmap["needs_review"].append(issue_id)
            open_issues.append(dict(issue, blockers=blockers, unfinished_criteria=unfinished,
                                    verified_criteria=verified, related_merged_prs=related,
                                    duplicate_candidates=duplicates, unresolved_review_links=unresolved))
        self.tracker.verify_main(self.main)
        return {"repo": self.tracker.repo, "main_sha": self.main, "roadmap": roadmap,
                "issue_count": len(issues), "open_issues": open_issues,
                "closed_issues": [issues[n] for n in sorted(issues) if issues[n]["state"] == "closed"],
                "merged_main_pr_count": len(merges),
                "evidence_referencing_missing_issues": sorted(self.entries.keys() - issues.keys()),
                "proposed_title": proposed_title,
                "proposed_title_candidates": [issues[n] for n in
                    titles.get(normalized_title(proposed_title), [])] if proposed_title else []}

    def apply(self, issue_id):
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
