"""Offline CLI regressions using real disposable Git history and fixture-only gh."""

from contextlib import redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import check_merge_queue


CLI = Path(__file__).resolve().with_name("check_merge_queue.py")
REPO = "fixture/project"
GH = '''
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
assert args[:5] == ["api", "--hostname", "github.com", "--method", "GET"], args
fixture = Path(os.environ["QUEUE_FIXTURE"])
data = json.loads(fixture.read_text())
endpoint = args[-1]
assert endpoint.startswith("repos/fixture/project/"), endpoint
endpoint = endpoint.removeprefix("repos/fixture/project/")
if endpoint == data.get("deny"):
    sys.exit("fixture forbids this read")
if endpoint == "git/ref/heads/main":
    marker = fixture.with_suffix(".ref-read")
    sha = data.get("moved_to", data["main"]) if marker.exists() else data["main"]
    marker.touch()
    output = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": sha}}
else:
    assert "--paginate" in args and "--slurp" in args, args
    output = {
        "issues?state=all&sort=created&direction=asc&per_page=100": data["issues"],
        "pulls?state=closed&base=main&sort=created&direction=asc&per_page=100": data["prs"],
        "issues/91/timeline?per_page=100": data["timeline"],
    }[endpoint]
print(json.dumps(output))
'''


class CheckMergeQueueTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        private = root / "private"
        private.mkdir(mode=0o700)
        self.state = private / "last.json"
        self.fixture = root / "fixture.json"
        self.source = root / "gh.py"
        self.source.write_text(GH, encoding="utf-8")
        gh = root / "gh"
        gh.write_text('#!/bin/sh\nexec "$QUEUE_PYTHON" "$QUEUE_GH" "$@"\n', encoding="utf-8")
        gh.chmod(0o700)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("GIT_", "GH_")) and key != "GITHUB_TOKEN"}
        self.env.update(PATH=f"{root}{os.pathsep}{os.environ['PATH']}",
                        QUEUE_FIXTURE=str(self.fixture), QUEUE_PYTHON=sys.executable,
                        QUEUE_GH=str(self.source), GIT_CONFIG_NOSYSTEM="1",
                        GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="Fixture",
                        GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_NAME="Fixture",
                        GIT_COMMITTER_EMAIL="fixture@example.invalid")
        self.git("init", "-q", "-b", "main")
        self.base = self.commit("baseline")
        self.data = {"main": self.base, "prs": [[], [self.pr(10, self.base, 1)]],
                     "issues": [[self.issue(91, "open", "Reconcile   tracker")],
                                [self.issue(80, "closed", "reconcile tracker"),
                                 {"number": 10, "pull_request": {}}]],
                     "timeline": [[]]}

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.checkout, env=self.env,
                                       text=True).strip()

    def commit(self, title):
        self.git("commit", "--allow-empty", "-qm", title)
        return self.git("rev-parse", "HEAD")

    @staticmethod
    def issue(number, state, title):
        return dict(number=number, title=title, state=state, body="Fixture",
                    updated_at="2026-12-01T00:00:00Z")

    @staticmethod
    def pr(number, sha, day):
        return dict(number=number, title=f"PR {number}", base={"ref": "main"},
                    merge_commit_sha=sha, merged_at=f"2026-12-{day:02}T00:00:00Z")

    def args(self, *extra, state=None):
        return ["--repo", REPO, "--checkout", str(self.checkout), "--state-file",
                str(self.state if state is None else state), *extra]

    def run_cli(self, *extra, state=None, error=None):
        self.fixture.write_text(json.dumps(self.data), encoding="utf-8")
        self.fixture.with_suffix(".ref-read").unlink(missing_ok=True)
        result = subprocess.run([sys.executable, "-B", str(CLI), *self.args(*extra, state=state)],
                                env=self.env, capture_output=True, text=True, timeout=30)
        if error is not None:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            self.assertEqual(result.stdout, "")
            return None
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_first_run_catch_up_and_same_main_with_live_inventory(self):
        first = self.run_cli()
        self.assertIsNone(first["previous_main_sha"])
        self.assertEqual([10], [pr["number"] for pr in first["unseen_main_merges"]])
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.git("switch", "-qc", "feature")
        self.commit("feature work")
        self.git("switch", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "PR merge", "feature")
        merged = self.git("rev-parse", "HEAD")
        squashed = self.commit("squash-style merge")
        self.data["main"] = squashed
        self.data["prs"][0] = [self.pr(20, squashed, 2), self.pr(30, merged, 2)]
        self.data["timeline"] = [[{"event": "cross-referenced", "source": {"issue": {
            "repository_url": f"https://api.github.com/repos/{REPO}",
            "number": 30, "pull_request": {}}}}]]
        report = self.run_cli("--proposed-title", "reconcile tracker")
        self.assertEqual(self.base, report["previous_main_sha"])
        self.assertEqual(squashed, report["main_sha"])
        self.assertEqual({"repo": REPO, "main_sha": squashed,
                          "reported_prs": {"10": self.base, "20": squashed, "30": merged}},
                         json.loads(self.state.read_bytes()))
        self.assertEqual([30, 20], [pr["number"] for pr in report["unseen_main_merges"]])
        issue, = report["open_issues"]
        self.assertEqual([80], [row["number"] for row in issue["duplicate_candidates"]])
        self.assertEqual([80, 91], [row["number"] for row in report["proposed_title_candidates"]])
        self.assertEqual([80], [row["number"] for row in report["closed_issues"]])
        self.assertEqual([91], report["roadmap"]["review_missed_merges"])
        self.assertEqual([], report["roadmap"]["ready_for_authorized_close"])
        self.assertIn("not historical", report["issue_report_scope"])
        inode = self.state.stat().st_ino
        self.data["issues"][1].append(self.issue(81, "closed", "Another completed issue"))
        repeat = self.run_cli()
        self.assertEqual([], repeat["unseen_main_merges"])
        self.assertEqual(3, repeat["issue_count"])
        self.assertEqual(inode, self.state.stat().st_ino)

    def test_late_pr_inventory_recovers_at_same_tip_without_replaying(self):
        first = self.commit("first squash merge")
        second = self.commit("second squash merge")
        self.data["main"] = second
        # The newer PR is visible before the earlier PR at the same branch tip.
        self.data["prs"][0] = [self.pr(20, second, 3)]
        self.assertEqual([10, 20], [pr["number"] for pr in self.run_cli()["unseen_main_merges"]])
        previous = self.state.read_bytes()

        self.data["prs"][1] = [self.pr(30, first, 2)]
        self.data["deny"] = "issues/91/timeline?per_page=100"
        self.run_cli(error="fixture forbids this read")
        self.assertEqual(previous, self.state.read_bytes())
        del self.data["deny"]

        recovered = self.run_cli()
        self.assertEqual(second, recovered["previous_main_sha"])
        self.assertEqual(second, recovered["main_sha"])
        self.assertEqual([(30, first)], [(pr["number"], pr["merge_sha"])
                                         for pr in recovered["unseen_main_merges"]])
        self.assertEqual([], self.run_cli()["unseen_main_merges"])

        # A temporarily absent record must not lose its delivery marker.
        late = self.data["prs"][1].pop()
        self.assertEqual([], self.run_cli()["unseen_main_merges"])
        self.data["prs"][1].append(late)
        self.assertEqual([], self.run_cli()["unseen_main_merges"])

    def test_changed_reported_merge_sha_requires_investigation(self):
        self.run_cli()
        previous = self.state.read_bytes()
        self.data["main"] = self.commit("new main")
        self.data["prs"][1] = [self.pr(10, self.data["main"], 2)]
        self.run_cli(error="recorded merge SHA changed for PR #10")
        self.assertEqual(previous, self.state.read_bytes())

    def test_cursor_rejects_invalid_pr_delivery_markers(self):
        for markers in ([10], {"010": self.base}, {"10": "not-a-sha"}):
            with self.subTest(markers=markers):
                self.state.write_text(json.dumps({"repo": REPO, "main_sha": self.base,
                                                  "reported_prs": markers}), encoding="utf-8")
                self.state.chmod(0o600)
                with self.assertRaisesRegex(check_merge_queue.ReconcileError, "invalid reported PRs"):
                    check_merge_queue.load_cursor(self.state, REPO, queue=True)

    def test_legacy_cursor_replays_once_to_establish_reported_prs(self):
        self.state.write_text(json.dumps({"repo": REPO, "main_sha": self.base}), encoding="utf-8")
        self.state.chmod(0o600)
        migrated = self.run_cli()
        self.assertEqual(self.base, migrated["previous_main_sha"])
        self.assertEqual([10], [pr["number"] for pr in migrated["unseen_main_merges"]])
        self.assertEqual([], self.run_cli()["unseen_main_merges"])

    def test_failed_reads_moved_main_and_missing_history_keep_cursor(self):
        self.data["deny"] = "pulls?state=closed&base=main&sort=created&direction=asc&per_page=100"
        self.run_cli(error="fixture forbids this read")
        self.assertFalse(self.state.exists())
        del self.data["deny"]
        self.run_cli()
        previous = self.state.read_bytes()
        self.data["main"] = self.commit("new main")
        self.data["deny"] = "issues/91/timeline?per_page=100"
        self.run_cli(error="fixture forbids this read")
        self.assertEqual(previous, self.state.read_bytes())
        del self.data["deny"]
        self.data["moved_to"] = self.base
        self.run_cli(error="GitHub main moved")
        self.assertEqual(previous, self.state.read_bytes())
        del self.data["moved_to"]
        self.data["prs"][0] = [self.pr(99, "1" * 40, 2)]
        self.run_cli(error="missing merge commit for PR #99")
        self.assertEqual(previous, self.state.read_bytes())
        self.data["prs"][0] = [self.pr(99, self.data["main"], 2)]
        self.assertEqual([99], [pr["number"] for pr in self.run_cli()["unseen_main_merges"]])

    def test_shallow_and_rewritten_main(self):
        self.data["main"] = self.commit("next")
        self.run_cli()
        previous = self.state.read_bytes()
        shallow = self.checkout.with_name("shallow")
        self.git("clone", "-q", "--depth=1", self.checkout.as_uri(), str(shallow))
        self.run_cli("--checkout", str(shallow), error="checkout is shallow")
        self.assertEqual(previous, self.state.read_bytes())
        self.git("switch", "-q", "--detach", self.base)
        self.run_cli(error="GitHub main is")
        self.data["main"] = self.commit("rewritten main")
        self.run_cli(error="stale or rewritten")
        self.assertEqual(previous, self.state.read_bytes())

    def test_missing_git_parent_keeps_cursor(self):
        self.run_cli()
        previous = self.state.read_bytes()
        self.data["main"] = self.commit("new main")
        parent_object = self.checkout / ".git" / "objects" / self.base[:2] / self.base[2:]
        parent_object.unlink()
        self.run_cli(error="git exited")
        self.assertEqual(previous, self.state.read_bytes())

    def test_state_location_permissions_and_concurrent_run(self):
        inside = self.checkout / "private"
        inside.mkdir(mode=0o700)
        self.run_cli(state=inside / "state", error="outside the checkout")
        link = self.state.parent / "inside"
        link.symlink_to(inside, target_is_directory=True)
        self.run_cli(state=link / "state", error="outside the checkout")
        self.assertFalse(list(inside.iterdir()))
        self.run_cli()
        previous = self.state.read_bytes()
        self.data["main"] = self.commit("next")
        with self.state.with_suffix(".json.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.run_cli(error="another audit")
        self.assertEqual(previous, self.state.read_bytes())
        self.state.chmod(0o644)
        self.run_cli(error="private regular files")
        self.state.chmod(0o600)
        self.run_cli()
        self.assertNotEqual(previous, self.state.read_bytes())

    def test_output_failure_and_interrupted_replace_preserve_cursor(self):
        self.run_cli()
        previous = self.state.read_bytes()
        self.data["main"] = self.commit("new main")
        self.fixture.write_text(json.dumps(self.data), encoding="utf-8")
        with patch.dict(os.environ, self.env, clear=True), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with patch.object(sys.stdout, "flush", side_effect=BrokenPipeError("fixture pipe")):
                self.assertEqual(1, check_merge_queue.main(self.args()))
            self.assertEqual(previous, self.state.read_bytes())
            with patch.object(check_merge_queue.os, "replace", side_effect=KeyboardInterrupt):
                self.assertEqual(1, check_merge_queue.main(self.args()))
        self.assertEqual(previous, self.state.read_bytes())
        self.assertEqual([], list(self.state.parent.glob(".audit-*")))


if __name__ == "__main__":
    unittest.main()
