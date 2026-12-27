"""Run the post-merge CLI against real disposable Git history and fixture GitHub reads."""

from collections import Counter
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

# Also support discovery from the repository root, not just direct execution.
with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import review_after_merge as audit_cli


CLI = Path(__file__).resolve().with_name("review_after_merge.py")
REPO = "fixture/project"

# Only the transport is substituted; all ancestry and ref checks use real Git.
GIT = '''
import os
import sys
args = sys.argv[1:]
for i, arg in enumerate(args):
    if arg == "https://github.com/fixture/project.git":
        assert "fetch" in args
        assert "credential.https://github.com.helper=!gh auth git-credential" in args
        assert "http.followRedirects=false" in args
        assert "credential.helper=" in args
        args[i] = os.environ["FIXTURE_REMOTE"]
        os.environ["GIT_ALLOW_PROTOCOL"] = "file"
        break
os.execv(os.environ["FIXTURE_GIT"], ["git", *args])
'''

GH = '''
import json
import os
from pathlib import Path
import sys
from urllib.parse import quote
args = sys.argv[1:]
assert args[:5] == ["api", "--hostname", "github.com", "--method", "GET"], args
repo = "repos/fixture/project"
endpoint = args[-1]
path = Path(os.environ["FIXTURE_DATA"])
data = json.loads(path.read_text())
with path.with_suffix(".log").open("a") as log:
    log.write(endpoint + "\\n")
branch = data.get("branch", "main")
if endpoint == repo:
    output = {"default_branch": branch, "private": True}
elif endpoint == repo + "/git/ref/heads/" + quote(branch, safe="/"):
    output = {"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": data["main"]}}
else:
    assert "--paginate" in args and "--slurp" in args, args
    if endpoint == repo + "/issues/91/timeline?per_page=100" and data.get("fail_on_timeline"):
        sys.exit("fixture tracker read failed")
    output = {
        repo + "/pulls?state=closed&base=" + quote(branch, safe="") + "&sort=created&direction=asc&per_page=100": data["prs"],
        repo + "/issues?state=all&sort=created&direction=asc&per_page=100": data["issues"],
        repo + "/issues/19/timeline?per_page=100": [[], []],
        repo + "/issues/91/timeline?per_page=100": data["timeline"],
        repo + "/issues/92/timeline?per_page=100": [[], []],
    }[endpoint]
print(json.dumps(output))
'''


class ReviewAfterMergeTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.remote = self.root / "external"
        self.remote.mkdir()
        self.state = self.root / "private"
        self.state.mkdir(mode=0o700)
        self.output = self.state / "fixture+project"
        self.fixture = self.root / "github.json"
        self.real_git = shutil.which("git")
        self.assertIsNotNone(self.real_git, "Git is required for the end-to-end regression")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("GIT_", "GH_")) and key != "GITHUB_TOKEN"}
        self.env.update(PATH=f"{self.root}{os.pathsep}{os.environ['PATH']}",
                        FIXTURE_DATA=str(self.fixture), FIXTURE_GIT=self.real_git,
                        FIXTURE_REMOTE=str(self.remote), GIT_CONFIG_NOSYSTEM="1",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="Fixture",
                        GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_NAME="Fixture",
                        GIT_COMMITTER_EMAIL="fixture@example.invalid")
        for name, source in (("git", GIT), ("gh", GH)):
            executable = self.root / name
            executable.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
            executable.chmod(0o700)
        self.git("init", "-qb", "main", "--template=")
        self.base = self.commit("baseline")
        self.data = {"main": self.base, "prs": [[], []],
                     "issues": [[self.issue(91, "open")],
                                [self.issue(19, "closed"), {"number": 8, "pull_request": {}}]],
                     "timeline": [[], []]}
        self.sync()

    def git(self, *args):
        return subprocess.check_output([self.real_git, *args], cwd=self.remote, env=self.env,
                                       text=True, timeout=10).strip()

    def commit(self, title):
        self.git("commit", "--allow-empty", "-qm", title)
        return self.git("rev-parse", "HEAD")

    @staticmethod
    def issue(number, state):
        return dict(number=number, title="Related work", state=state, body="Fixture",
                    updated_at="2026-12-01T00:00:00Z")

    def merge(self, number):
        commit = self.commit(f"Squash PR {number} outside OpenCode")
        self.data["main"] = commit
        self.data["prs"][1].append(dict(number=number, title=f"PR {number}", base={"ref": self.data.get("branch", "main")},
                                        merge_commit_sha=commit, merged_at=f"2026-12-{number:02}T00:00:00Z"))
        self.data["timeline"][1].append({"event": "cross-referenced", "source": {"issue": {
            "repository_url": f"https://api.github.com/repos/{REPO}", "number": number,
            "pull_request": {}}}})
        return commit

    def sync(self):
        pending = self.fixture.with_suffix(".pending")
        pending.write_text(json.dumps(self.data), encoding="utf-8")
        pending.replace(self.fixture)

    def command(self, mode, *args):
        return [sys.executable, "-B", str(CLI), mode, "--repo", REPO,
                "--state-dir", str(self.state), *args]

    def run_cli(self, mode, code=0):
        result = subprocess.run(self.command(mode), env=self.env, capture_output=True,
                                text=True, timeout=20)
        self.assertEqual(result.returncode, code, result.stderr or result.stdout)
        return json.loads(result.stdout) if result.stdout else None

    def read(self, name):
        return json.loads((self.output / name).read_bytes())

    def wait_for(self, predicate):
        deadline = time.monotonic() + 20
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("timed out waiting for watcher; output: " + self.log.read_text())
            time.sleep(0.05)

    def test_opt_in_watch_external_merge_and_duplicate_observations(self):
        self.assertIsNone(self.run_cli("summary", code=1))
        self.assertFalse(self.output.exists())
        self.assertFalse(self.fixture.with_suffix(".log").exists())
        self.log = self.root / "watch.log"
        with self.log.open("w") as log:
            with subprocess.Popen(self.command("watch", "--interval", "1"), env=self.env,
                                  stdout=log, stderr=subprocess.STDOUT) as watcher:
                try:
                    self.wait_for(lambda: (self.output / "status.json").exists())
                    merged = self.merge(10)
                    # Ref appears before the PR in the closed PR inventory.
                    pr = self.data["prs"][1].pop()
                    self.sync()
                    self.wait_for(lambda: self.read("status.json").get("observed_main_sha") == merged)
                    self.assertFalse((self.output / "pr-10.json").exists())
                    self.data["prs"][1].append(pr)
                    self.sync()
                    report = self.output / "pr-10.json"
                    self.wait_for(report.exists)
                    inode = report.stat().st_ino
                    self.wait_for(lambda: self.read("status.json").get("audited") == []
                                  and self.log.read_text().count('"observed_main_sha"') >= 4)
                    self.assertEqual(inode, report.stat().st_ino)
                    self.assertEqual(merged, self.read(report.name)["main_sha"])
                    self.assertEqual([str(report.resolve())], self.run_cli("summary")["saved_reports"])
                finally:
                    watcher.terminate()

    def tracker_reads(self):
        return Counter(endpoint for endpoint in self.fixture.with_suffix(".log").read_text().splitlines()
                       if endpoint.startswith(f"repos/{REPO}/issues"))

    def test_tracker_reads_once_per_cycle_and_checks_ancestry_for_each_pr(self):
        first, second = self.merge(11), self.merge(12)
        self.data["issues"][0].append(self.issue(92, "open"))
        self.sync()
        self.output.mkdir(mode=0o700)
        inventory = f"repos/{REPO}/issues?state=all&sort=created&direction=asc&per_page=100"
        timeline_91 = f"repos/{REPO}/issues/91/timeline?per_page=100"
        timeline_92 = f"repos/{REPO}/issues/92/timeline?per_page=100"
        with patch.dict(os.environ, self.env, clear=True):
            initial = audit_cli.cycle(REPO, self.output)
            self.assertEqual("ok", initial["result"], initial)
            self.assertEqual([11, 12], [row["pr"] for row in initial["audited"]])
            self.assertEqual({inventory: 1, timeline_91: 1, timeline_92: 1}, self.tracker_reads())
            for number, commit, membership in ((11, first, [True, False]), (12, second, [True, True])):
                report = self.read(f"pr-{number}.json")
                self.assertEqual(commit, report["main_sha"])
                issue, empty = report["open_issues"]
                self.assertEqual([11, 12], [row["number"] for row in issue["related_merged_prs"]])
                self.assertEqual(membership, [row["on_verified_main"] for row in issue["related_merged_prs"]])
                self.assertEqual([], empty["related_merged_prs"])

            self.merge(13)
            self.data["issues"][0][1] = self.issue(92, "closed")
            self.data["timeline"][1] = self.data["timeline"][1][-1:]
            self.sync()
            refreshed = audit_cli.cycle(REPO, self.output)
            self.assertEqual("ok", refreshed["result"], refreshed)
            self.assertEqual([13], [row["pr"] for row in refreshed["audited"]])
            issue, = self.read("pr-13.json")["open_issues"]
            self.assertEqual([13], [row["number"] for row in issue["related_merged_prs"]])
            expected = {inventory: 2, timeline_91: 2, timeline_92: 1}
            self.assertEqual(expected, self.tracker_reads())
            idle = audit_cli.cycle(REPO, self.output)
            self.assertEqual("ok", idle["result"], idle)
            self.assertEqual([], idle["audited"])
            self.assertEqual(expected, self.tracker_reads())

    def test_before_work_follows_the_actual_default_branch(self):
        branch = "release/stable"
        self.git("branch", "-m", branch)
        self.data["branch"] = branch
        merged = self.merge(11)
        self.sync()
        report = self.run_cli("before-work")
        self.assertEqual(branch, report["default_branch"])
        self.assertEqual(merged, self.read("pr-11.json")["main_sha"])
        self.assertEqual(branch, self.read("pr-11.json")["default_branch"])

    def test_before_work_refreshes_tracker_without_a_new_merge_or_completion_claim(self):
        merged = self.merge(11)
        self.sync()
        self.run_cli("catch-up")  # The watcher already processed this external merge.
        path = self.output / "pr-11.json"
        saved = path.stat().st_ino, path.read_bytes()
        self.data["issues"][0].append(dict(self.issue(92, "open"), title="Newly proposed work"))
        self.data["issues"][1][0] = self.issue(19, "open")
        self.sync()
        result = subprocess.run(self.command("before-work", "--proposed-title", " newly PROPOSED work "),
                                env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(0, result.returncode, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([], report["audited"])
        self.assertEqual([{"pr": 11, "merge_sha": merged}], report["saved_merges"])
        self.assertEqual({"number": 19, "state": "open"}, report["inventory"]["roadmap_19"])
        self.assertEqual([19, 91, 92], report["inventory"]["needs_review"])
        self.assertEqual([92], report["inventory"]["proposed_title_candidates"])
        self.assertEqual([], report["inventory"]["verified_complete"])
        self.assertEqual("missing", report["inventory"]["criterion_evidence"])
        self.assertIs(report["tracker_writes"], False)
        self.assertEqual(saved, (path.stat().st_ino, path.read_bytes()))

    def test_catch_up_retries_tracker_failure_without_republishing_saved_reports(self):
        first = self.merge(11)
        self.sync()
        initial = self.run_cli("catch-up")
        self.assertEqual([11], [row["pr"] for row in initial["audited"]])
        saved = self.output / "pr-11.json"
        saved_before = saved.stat().st_ino, saved.read_bytes()
        second = self.merge(12)
        self.data["prs"][0].append({"number": 13, "merged_at": None, "draft": True})
        self.data["fail_on_timeline"] = True
        self.sync()
        with patch.dict(os.environ, self.env, clear=True):
            failed = audit_cli.cycle(REPO, self.output)
        self.assertEqual("failed", failed["result"])
        self.assertEqual([], failed["audited"])
        self.assertEqual({"pr": 12, "merge_sha": second}, failed["pending_merge"])
        self.assertIn("fixture tracker read failed", failed["error"])
        self.assertEqual(first, self.read("observed.json")["main_sha"])
        self.assertFalse((self.output / "pr-12.json").exists())
        log = self.fixture.with_suffix(".log")
        before = log.read_bytes()
        status = self.output / "status.json"
        status_before = status.stat().st_ino, status.read_bytes()
        self.assertEqual("failed", self.run_cli("summary", code=1)["result"])
        self.assertEqual(before, log.read_bytes())
        self.assertEqual(status_before, (status.stat().st_ino, status.read_bytes()))
        del self.data["fail_on_timeline"]
        self.data["issues"][0].append(dict(self.issue(92, "closed"), title="Newly filed work"))
        self.sync()
        with patch.dict(os.environ, self.env, clear=True):
            recovered = audit_cli.cycle(REPO, self.output)
        self.assertEqual("ok", recovered["result"], recovered)
        self.assertEqual([12], [row["pr"] for row in recovered["audited"]])
        self.assertEqual(saved_before, (saved.stat().st_ino, saved.read_bytes()))
        self.assertEqual(3, self.tracker_reads()[f"repos/{REPO}/issues/91/timeline?per_page=100"])
        self.assertEqual(second, self.read("observed.json")["main_sha"])
        self.assertEqual([], self.run_cli("catch-up")["audited"])
        for number, commit, observed in ((11, first, first), (12, second, second)):
            report = self.read(f"pr-{number}.json")
            self.assertEqual(commit, report["merge"]["merge_sha"])
            self.assertEqual(commit, report["main_sha"])
            self.assertEqual(observed, report["observed_main_sha"])
            self.assertEqual(2 if number == 11 else 3, report["issue_count"])
            self.assertEqual(19, report["roadmap_issue"]["number"])
            self.assertEqual([], report["roadmap"]["ready_for_authorized_close"])
            issue, = report["open_issues"]
            self.assertEqual([19], [row["number"] for row in issue["duplicate_candidates"]])
            self.assertEqual(list(range(11, number + 1)), [row["number"] for row in
                             issue["related_merged_prs"] if row["on_verified_main"]])
        self.assertEqual(2, len(self.run_cli("summary")["saved_reports"]))
        self.data["branch"] = "bad branch"
        self.sync()
        self.assertIn("default branch", self.run_cli("catch-up", code=1)["error"])

    def test_late_older_merge_gets_its_own_report_without_replaying_newer_merge(self):
        older, newer = self.merge(11), self.merge(12)
        late = self.data["prs"][1].pop(0)
        self.sync()
        first = self.run_cli("catch-up")
        self.assertEqual([12], [row["pr"] for row in first["audited"]])
        path = self.output / "pr-12.json"
        saved = path.stat().st_ino, path.read_bytes()

        self.data["prs"][1].append(late)
        self.sync()
        second = self.run_cli("catch-up")
        self.assertEqual([11], [row["pr"] for row in second["audited"]])
        report = self.read("pr-11.json")
        self.assertEqual(older, report["main_sha"])
        self.assertEqual(newer, report["observed_main_sha"])
        issue, = report["open_issues"]
        self.assertEqual([11], [pr["number"] for pr in issue["related_merged_prs"] if pr["on_verified_main"]])
        self.assertEqual([], report["roadmap"]["ready_for_authorized_close"])
        self.assertEqual(saved, (path.stat().st_ino, path.read_bytes()))
        self.assertEqual([], self.run_cli("catch-up")["audited"])

    def test_automatic_tracker_refuses_patch_before_invoking_transport(self):
        tracker = audit_cli.MergeTracker(REPO, self.root)
        with patch.object(tracker, "run") as run:
            with self.assertRaisesRegex(audit_cli.ReconcileError, "tracker writes denied"):
                tracker.api("issues/91", patch={"state": "closed"})
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
