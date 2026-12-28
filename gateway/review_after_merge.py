#!/usr/bin/env python3
"""Opt-in post-merge tracker audits and explicitly scoped verified reconciliation."""

import argparse
from datetime import datetime, timezone
import fcntl
from functools import cached_property
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import MappingProxyType
from urllib.parse import quote

# Even the local-only summary must not write bytecode beside the tool.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

from check_merge_queue import AuditTracker, private_file, read_cursor, save_cursor, unseen_merges
from reconcile_tracker import REPO, ReconcileError, Reconciliation, number, require, sha
from tracker_updates import reconcile


class MergeTracker(AuditTracker):
    def __init__(self, repo, checkout):
        super().__init__(repo, checkout)
        # Only the explicitly named HTTPS remote may supply objects. Do not
        # import the user's checkout, Git config, hooks or credential helpers.
        self.env = {key: value for key, value in self.env.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_GRAFT_FILE=os.devnull, GIT_NO_LAZY_FETCH="1",
                        GIT_ALLOW_PROTOCOL="https", GIT_TERMINAL_PROMPT="0")

        self._cross_references = {}

    @cached_property
    def _issue_inventory(self):
        return MappingProxyType({number: MappingProxyType(row)
                                 for number, row in super().issues().items()})

    def issues(self):
        # Reports include issue rows directly; give them JSON-ready copies.
        return {number: dict(row) for number, row in self._issue_inventory.items()}

    def cross_references(self, issue, merges, *, timeline=None):
        # Every report uses the same cycle's merge inventory from AuditTracker.
        # Cache only tracker links, not their ancestry at a particular PR's SHA.
        if timeline is not None:
            return super().cross_references(issue, merges, timeline=timeline)
        if issue not in self._cross_references:
            # A failed read raises before it can populate the cache.
            self._cross_references[issue] = frozenset(super().cross_references(issue, merges))
        return self._cross_references[issue]

    def api(self, endpoint, *, paginate=False, patch=None):
        require(patch is None, "tracker writes denied in automatic reconciliation")
        return super().api(endpoint, paginate=paginate)

    def update_verified_body(self, issue, body):
        require(number(issue) and isinstance(body, str), "invalid verified body update")
        return super().api(f"issues/{issue}", patch={"body": body})

    def close_verified_issue(self, issue):
        require(number(issue) and issue != 19, "invalid verified closure")
        return super().api(f"issues/{issue}", patch={"state": "closed", "state_reason": "completed"})

    def remote_tip(self):
        metadata = json.loads(self.run(["gh", "api", "--hostname", "github.com", "--method",
                                        "GET", f"repos/{self.repo}"]).stdout)
        branch = metadata.get("default_branch") if isinstance(metadata, dict) else None
        require(isinstance(branch, str) and branch and not branch.startswith("-")
                and self.git("check-ref-format", f"refs/heads/{branch}", codes=(0, 1)).returncode == 0,
                "invalid GitHub default branch")
        head = f"refs/heads/{branch}"
        ref = self.api("git/ref/heads/" + quote(branch, safe="/"))
        obj = ref.get("object") if isinstance(ref, dict) else None
        require(isinstance(obj, dict) and ref.get("ref") == head
                and obj.get("type") == "commit" and sha(obj.get("sha")), "invalid GitHub default branch ref")
        return branch, head, obj["sha"], metadata.get("private") is True

    def verify_live_tip(self, expected):
        branch, _, main, _ = self.remote_tip()
        require((branch, main) == (self.default_branch, expected),
                "GitHub default branch changed; reconcile again with fresh evidence")

    def observe_main(self):
        branch, head, main, private = self.remote_tip()
        self.default_branch = branch
        local = "refs/tracker/main"
        if self.git("rev-parse", "--verify", local, codes=(0, 128)).stdout.strip() != main.encode():
            # Use the same authenticated GitHub CLI as the inventory, only for
            # this private HTTPS fetch. Never place a token in Git arguments.
            auth = ()
            if private:
                auth = ("-c", "credential.helper=", "-c",
                        "credential.https://github.com.helper=!gh auth git-credential",
                        "-c", "http.followRedirects=false")
            self.git("-c", "core.hooksPath=/dev/null", *auth, "fetch", "--no-tags",
                     "--no-recurse-submodules", "--no-write-fetch-head",
                     "--no-auto-gc", "--",
                     f"https://github.com/{self.repo}.git", f"+{head}:{local}")
        require(self.git("rev-parse", "--verify", local).stdout.strip() == main.encode(),
                "fetched default branch differs from the GitHub API; retry")
        return main

    def verify_main(self, expected=None):
        # unseen_merges has verified this exact commit is on the observed main.
        # The live issue inventory is not a historical tracker snapshot.
        require(expected == self.snapshot, "unexpected reconciliation snapshot")
        return self.snapshot


def publish(path, data):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".pending-", delete=False) as stream:
        pending = Path(stream.name)
        try:
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def read_json(path):
    with private_file(path, os.O_RDONLY) as stream:
        return json.load(stream)


def require_private_directory(path):
    info = path.stat()
    require(not path.is_symlink() and path.is_dir() and info.st_uid == os.getuid()
            and not info.st_mode & 0o077, "state directories must be private and owned by this user")


def preview(tracker, proposed_title=None):
    review = Reconciliation(tracker, tracker.snapshot, None, {})
    try:
        return review.report(proposed_title)
    finally:
        review.landed.cache_clear()


def inventory_summary(report):
    roadmap = next((row for row in report["open_issues"] + report["closed_issues"]
                    if row["number"] == 19), None)
    return {"roadmap_19": {"number": 19, "state": roadmap["state"]} if roadmap else None,
            "open_issues": len(report["open_issues"]),
            "needs_review": report["roadmap"]["needs_review"],
            "overlap_candidates": report["roadmap"]["triage_duplicates"],
            "proposed_title_candidates": [row["number"] for row in report["proposed_title_candidates"]],
            "verified_complete": [], "criterion_evidence": "missing"}


def audit(repo, directory, status, *, before_work=False, proposed_title=None, updates=None, allow_close=False):
    history = directory / "history.git"
    # One tracker per cycle keeps the live inventory and timeline caches local.
    tracker = MergeTracker(repo, directory)
    require(not history.is_symlink(), "history repository must not be a symlink")
    if not history.exists():
        tracker.git("init", "--bare", "--template=", history.name)
    tracker.checkout = history
    require(tracker.git("rev-parse", "--is-bare-repository").stdout.strip() == b"true"
            and Path(os.fsdecode(tracker.git("rev-parse", "--absolute-git-dir").stdout.rstrip(b"\n"))) == history,
            "expected a dedicated bare repository")
    cursor = directory / "observed.json"
    previous = read_cursor(cursor, repo)
    main = tracker.observe_main()
    status.update(observed_main_sha=main, default_branch=tracker.default_branch)
    saved = []
    if previous is not None and previous != main:
        require(previous.encode() in tracker.git("rev-list", "--first-parent", main).stdout.splitlines(),
                "observed main was rewritten; investigate before starting with fresh state")

    # Scan even at the same tip: a PR can appear in GitHub's inventory after
    # the ref has already advanced. The report itself is the delivery marker.
    merges = unseen_merges(tracker, None, main)
    for pr in merges:
        path = directory / f"pr-{pr['number']}.json"
        try:
            existing = read_json(path)
        except FileNotFoundError:
            pass
        else:
            require(isinstance(existing, dict) and existing.get("repo") == repo
                    and isinstance(existing.get("merge"), dict)
                    and existing["merge"].get("number") == pr["number"]
                    and existing.get("main_sha") == pr["merge_sha"],
                    f"stored report does not match PR #{pr['number']}; investigate")
            saved.append({"pr": pr["number"], "merge_sha": pr["merge_sha"]})
            continue
        status["pending_merge"] = {"pr": pr["number"], "merge_sha": pr["merge_sha"]}
        tracker.snapshot = pr["merge_sha"]
        report = preview(tracker)
        roadmap = next((row for row in report["open_issues"] + report["closed_issues"]
                        if row["number"] == 19), None)
        report.update(merge=pr, observed_main_sha=main, default_branch=tracker.default_branch, roadmap_issue=roadmap,
                      audited_at=datetime.now(timezone.utc).isoformat(),
                      issue_report_scope="live inventory; criterion evidence not reviewed; no tracker writes")
        publish(path, report)
        del status["pending_merge"]
        status["audited"].append({"pr": pr["number"], "merge_sha": pr["merge_sha"],
                                  "report": str(path), "open_issues": len(report["open_issues"]),
                                  "needs_review": report["roadmap"]["needs_review"],
                                  "roadmap_19": roadmap["state"] if roadmap else "missing"})
        publish(directory / "status.json", dict(status, result="in_progress"))
    if updates is not None:
        status["reconciliation"] = {"result": "failed", "main_sha": main}
        status["reconciliation"] = reconcile(tracker, directory, main, merges, status,
                                             apply=updates == "apply", publish=publish, allow_close=allow_close)
        # The per-merge audit retains its original live inventory. Refresh the
        # before-work inventory after any confirmed writes in this cycle.
        if status["tracker_writes"]:
            tracker.__dict__.pop("_issue_inventory", None)
            tracker._cross_references.clear()
    if before_work:
        tracker.snapshot = main
        report = preview(tracker, proposed_title)
        path = directory / "before-work.json"
        publish(path, dict(report, default_branch=tracker.default_branch,
                           audited_at=status["attempted_at"], tracker_writes=status["tracker_writes"]))
        status["inventory"] = inventory_summary(report)
        status["inventory_report"] = str(path)
        status["saved_merges"] = saved
    if main != previous:
        save_cursor(cursor, repo, main)


AUDIT_ERRORS = (ReconcileError, OSError, ValueError, subprocess.TimeoutExpired)


def cycle(repo, directory, *, before_work=False, proposed_title=None, updates=None, allow_close=False):
    with private_file(directory / "audit.lock", os.O_RDWR | os.O_CREAT) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ReconcileError("another audit is running; retry after it finishes") from error
        status = {"repo": repo, "result": "ok", "audited": [], "tracker_writes": False,
                  "attempted_at": datetime.now(timezone.utc).isoformat()}
        try:
            audit(repo, directory, status, before_work=before_work, proposed_title=proposed_title,
                  updates=updates, allow_close=allow_close)
        except AUDIT_ERRORS as error:
            status.update(result="failed", error=str(error))
        publish(directory / "status.json", status)
        return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("watch", "catch-up", "before-work", "summary"))
    parser.add_argument("--proposed-title", help="find exact-title overlaps in before-work mode")
    parser.add_argument("--repo", required=True, help="GitHub.com OWNER/REPO")
    parser.add_argument("--state-dir", type=Path, required=True, help="existing private directory outside the checkout")
    parser.add_argument("--interval", type=int, default=60, help="seconds between watch attempts (default: 60)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview-reconciliation", dest="updates", action="store_const", const="preview",
                      help="verify private current-tip evidence without applying changes")
    mode.add_argument("--reconcile", dest="updates", action="store_const", const="apply",
                      help="allow verified checklist and roadmap updates for this repo")
    parser.add_argument("--allow-close", action="store_true",
                        help="separately opt this repo into verified closure (preview remains read-only)")
    args = parser.parse_args(argv)
    if args.allow_close and args.updates is None:
        parser.error("--allow-close requires --reconcile or --preview-reconciliation")
    if args.updates is not None and args.mode == "summary":
        parser.error("summary does not read or apply reconciliation plans")
    if not REPO.fullmatch(args.repo) or args.repo.split("/")[1] in (".", ".."):
        parser.error("--repo must be a GitHub.com OWNER/REPO")
    if args.interval < 1:
        parser.error("--interval must be positive")
    if args.proposed_title is not None and args.mode != "before-work":
        parser.error("--proposed-title requires before-work")
    if not args.state_dir.is_absolute():
        parser.error("--state-dir must be absolute")
    repo = args.repo.lower()
    try:
        root = args.state_dir.resolve(strict=True)
        checkout = Path(__file__).resolve().parents[1]
        require(root != checkout and checkout not in root.parents, "state must be outside the source checkout")
        directory = root / repo.replace("/", "+")
        # summary must not create files or change local state.
        require_private_directory(root)
        if args.mode != "summary":
            directory.mkdir(mode=0o700, exist_ok=True)
        require_private_directory(directory)
        if args.mode == "summary":
            status = read_json(directory / "status.json")
            status["saved_reports"] = sorted(str(path) for path in directory.glob("pr-*.json"))
            print(json.dumps(status, indent=2))
            return int(status["result"] != "ok")
        while True:
            try:
                status = cycle(repo, directory, before_work=args.mode == "before-work",
                               proposed_title=args.proposed_title, updates=args.updates, allow_close=args.allow_close)
            except AUDIT_ERRORS as error:
                status = {"repo": repo, "result": "failed", "error": str(error), "tracker_writes": False}
            print(json.dumps(status), flush=True)
            if args.mode in ("catch-up", "before-work"):
                return int(status["result"] != "ok")
            time.sleep(args.interval)
    except AUDIT_ERRORS as error:
        print(f"review-after-merge: {json.dumps(str(error))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
