#!/usr/bin/env python3
"""Audit unseen merges on verified GitHub main and the current issue tracker."""

import argparse
from datetime import datetime
import fcntl
from functools import cached_property
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from reconcile_tracker import REPO, ReconcileError, Reconciliation, Tracker, require, sha, unique_object


class AuditTracker(Tracker):
    @cached_property
    def merge_inventory(self):
        # Use the same PR inventory for the queue and the live issue report.
        return super().merges()

    def merges(self):
        return self.merge_inventory


def private_file(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & 0o077 and info.st_nlink == 1,
                "state and lock must be private regular files owned by this user")
        return os.fdopen(fd, encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def state_path(tracker, path):
    require(path.is_absolute() and path.name and not path.name.endswith(".lock"),
            "--state-file must be absolute and must not end in .lock")
    parent = path.parent.resolve(strict=True)
    roots = tracker.git("rev-parse", "--path-format=absolute", "--show-toplevel",
                        "--absolute-git-dir", "--git-common-dir").stdout.splitlines()
    require(len(roots) == 3, "cannot identify checkout and Git directories")
    for root in (Path(os.fsdecode(item)).resolve() for item in roots):
        require(root != parent and root not in parent.parents,
                "state must be outside the checkout and Git directories")
    info = parent.stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077, "state directory must be private and owned by this user")
    return parent / path.name


def load_cursor(path, repo, *, queue=False):
    try:
        stream = private_file(path, os.O_RDONLY)
    except FileNotFoundError:
        return {}
    with stream:
        state = json.load(stream, object_pairs_hook=unique_object)
    base = {"repo", "main_sha"}
    require(isinstance(state, dict) and (state.keys() == base or
            (queue and state.keys() == base | {"reported_prs"}))
            and state["repo"] == repo and sha(state["main_sha"]),
            "invalid cursor or cursor belongs to a different repository")
    reported = state.get("reported_prs", {})
    require(isinstance(reported, dict) and all(
        key.isascii() and key.isdecimal() and not key.startswith("0") and sha(commit)
        for key, commit in reported.items()), "invalid reported PRs in cursor")
    return state


def read_cursor(path, repo):
    return load_cursor(path, repo).get("main_sha")


def save_cursor(path, repo, main, *, reported=None):
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".audit-", delete=False)
    pending = Path(stream.name)
    try:
        with stream:
            state = {"repo": repo, "main_sha": main}
            if reported is not None:
                state["reported_prs"] = reported
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def unseen_merges(tracker, previous, main, *, reported=None):
    reported = {} if reported is None else reported
    require(tracker.git("rev-parse", "--is-shallow-repository").stdout.strip() == b"false",
            "full Git history required; checkout is shallow")
    if previous is not None:
        chain = tracker.git("rev-list", "--first-parent", main).stdout.splitlines()
        require(previous.encode("ascii") in chain,
                "cursor is not on main's first-parent history; main is stale or rewritten")
    history = tracker.git("rev-list", "--topo-order", "--reverse", main).stdout.splitlines()
    order = {commit.decode("ascii"): i for i, commit in enumerate(history)}
    queue = []
    for pr in tracker.merges().values():
        commit = pr["merge_sha"]
        key = str(pr["number"])
        if key in reported:
            require(reported[key] == commit, f"recorded merge SHA changed for PR #{key}; investigate")
            continue
        if commit not in order:
            require(tracker.git("cat-file", "-t", commit, codes=(0, 128)).stdout.strip()
                    == b"commit", f"missing merge commit for PR #{pr['number']}: {commit}")
        else:
            when = datetime.fromisoformat(pr["merged_at"].replace("Z", "+00:00"))
            require(when.utcoffset() is not None, "PR merge time lacks a timezone")
            queue.append((when, order[commit], pr["number"], pr))
    # Oldest PR merge first; Git topology breaks timestamp ties before PR number.
    return [pr for _, _, _, pr in sorted(queue)]


def audit(tracker, path, proposed_title):
    path = state_path(tracker, path)
    repo = tracker.repo.lower()
    with private_file(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ReconcileError("another audit is using this state file") from error
        state = load_cursor(path, repo, queue=True)
        previous = state.get("main_sha")
        reported = state.get("reported_prs", {})
        main = tracker.verify_main()
        # A PR can first appear after the ref reaches its merge SHA. Deduplicate
        # by PR, while retaining the branch cursor to detect rewritten history.
        queue = unseen_merges(tracker, previous, main, reported=reported)
        report = Reconciliation(tracker, main, None, {}).report(proposed_title)
        report.update(previous_main_sha=previous, unseen_main_merges=queue,
                      issue_report_scope="current inventory only, not historical or completion evidence")
        print(json.dumps(report, indent=2), flush=True)
        if main != previous or queue or "reported_prs" not in state:
            reported.update((str(pr["number"]), pr["merge_sha"]) for pr in queue)
            save_cursor(path, repo, main, reported=reported)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub.com OWNER/REPO")
    parser.add_argument("--checkout", type=Path, default=Path.cwd())
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--proposed-title", help="check exact-title overlaps before assigning work")
    args = parser.parse_args(argv)
    if not REPO.fullmatch(args.repo) or args.repo.split("/")[1] in (".", ".."):
        parser.error("--repo must be a GitHub.com OWNER/REPO")
    tracker = AuditTracker(args.repo, args.checkout)
    tracker.env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_GRAFT_FILE=os.devnull)
    try:
        audit(tracker, args.state_file, args.proposed_title)
    except (ReconcileError, OSError, ValueError, subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        print(f"check-merge-queue: {json.dumps(str(error) or 'interrupted')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
