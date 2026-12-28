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
    from reconcile_tracker import ReconcileError, issue_snapshot
    from tracker_updates import END, START, check_target, checklist_body, digest, roadmap_body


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
assert args[:4] == ["api", "--hostname", "github.com", "--method"], args
method = args[4]
assert method in ("GET", "PATCH"), args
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
    moved = data.get("tip_after_first_patch") if data.get("patches") else None
    if data.get("patches") and data.pop("edit_checklist_after_first_patch", False):
        row = next(row for page in data["issues"] for row in page if row["number"] == 91)
        row["body"] += "Edited by checklist owner.\\n"
        path.write_text(json.dumps(data))
    output = {"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": moved or data["main"]}}
elif endpoint.startswith(repo + "/issues/") and endpoint.rsplit("/", 1)[1].isdigit():
    issue = int(endpoint.rsplit("/", 1)[1])
    output = next(row for page in data["issues"] for row in page if row["number"] == issue)
    if method == "PATCH":
        assert issue in (19, 91) and "--input" in args, args
        edit = json.load(sys.stdin)
        assert set(edit) == {"body"} or (issue == 91 and edit == {"state": "closed", "state_reason": "completed"}), edit
        if data.get("deny_issue") == issue:
            sys.exit("fixture write denied")
        output.update(edit, updated_at="2026-12-25T00:00:00Z")
        data.setdefault("patches", []).append([issue, edit])
        pending = path.with_suffix(".write")
        pending.write_text(json.dumps(data))
        pending.replace(path)
        if issue == data.get("lose_response_for") or ("state" in edit and data.get("lose_close_response")):
            sys.exit("fixture response lost after write")
else:
    assert method == "GET" and "--paginate" in args and "--slurp" in args, args
    if endpoint.startswith(repo + "/commits/"):
        commit = endpoint.split("/")[4]
        print(json.dumps([{"check_runs": [{"id": check, "head_sha": commit, "status": "completed",
                                          "conclusion": "success"} for check in data.get("checks", {}).get(commit, [])]}]))
        sys.exit(0)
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


class TrackerUpdateGuardsTest(unittest.TestCase):
    def test_exact_checklist_edit_is_idempotent(self):
        before = "Heading\r\n- [ ] Delivered\r\n- [X] Also done\n- [ ] Still pending"
        expected = before.replace("[ ] Delivered", "[x] Delivered")
        selected = {"first": 2, "second": 3}
        verified = {"first": {"description": "Delivered"}, "second": {"description": "Also done"}}
        self.assertEqual(expected, checklist_body(before, selected, verified))
        self.assertEqual(expected, checklist_body(expected, selected, verified))

    def test_roadmap_preserves_unmanaged_text_and_refuses_ambiguous_markers(self):
        body = f"Plans\r\n{START}\r\nOld text\r\n{END}\r\nOwner note"
        expected = body.replace("Old text", "New text")
        self.assertEqual(expected, roadmap_body(body, ["New text"]))
        self.assertEqual(expected, roadmap_body(expected, ["New text"]))
        for invalid in (body.replace(END, START), f"{END}\n{START}", body + f" ({START})"):
            with self.subTest(body=invalid), self.assertRaisesRegex(ReconcileError, "managed markers"):
                roadmap_body(invalid, ["New text"])

    def test_desired_body_at_unexpected_revision_requires_a_prior_attempt(self):
        row = {"number": 91, "title": "Fixture", "state": "open", "body": "- [x] Delivered",
               "updated_at": "2026-12-25T00:00:00Z"}
        expected = issue_snapshot(dict(row, body="- [ ] Delivered"))["snapshot"]
        intent = {"identity": {key: row[key] for key in ("number", "title", "state")}, "body": row["body"]}
        with self.assertRaisesRegex(ReconcileError, "changed during reconciliation"):
            check_target(row, expected, intent)
        intent["attempted"] = True
        self.assertEqual(issue_snapshot(row), check_target(row, expected, intent))
        intent["confirmed"] = issue_snapshot(row)["snapshot"]
        with self.assertRaisesRegex(ReconcileError, "changed after its body update"):
            check_target(dict(row, updated_at="2026-12-26T00:00:00Z"), expected, intent)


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

    def current_issue_row(self, number):
        return next(row for page in self.data["issues"] for row in page if row["number"] == number)

    def write_reconciliation_plan(self, pr, commit, issues, checklists, roadmap_snapshot):
        plan = dict(pr=pr, branch=self.data.get("branch", "main"),
                    review=dict(repo=REPO, main_sha=commit, reviewer="fixture reviewer", issues=issues),
                    checklists=checklists, roadmap_snapshot=roadmap_snapshot)
        self.output.mkdir(mode=0o700, exist_ok=True)
        path = self.output / f"reconcile-{commit}.json"
        path.write_text(json.dumps(plan))
        path.chmod(0o600)
        return plan, path

    def write_current_reconciliation_plan(self, pr, commit, criteria, checklists, *,
                                          issue=91, related_prs=(), duplicate_candidates=(19,), check_id=None):
        if check_id is not None:
            self.data.setdefault("checks", {})[commit] = [check_id]
        entry = dict(number=issue, snapshot=issue_snapshot(self.current_issue_row(issue))["snapshot"],
                     complete=True, related_prs=list(related_prs),
                     duplicate_candidates=list(duplicate_candidates), criteria=criteria)
        plan, path = self.write_reconciliation_plan(
            pr, commit, [entry], checklists,
            issue_snapshot(self.current_issue_row(19))["snapshot"])
        self.sync()
        return plan, path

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

    def prepare_reconciliation(self, pr):
        issue = self.data["issues"][0][0]
        issue["body"] = "## Acceptance criteria\r\n- [ ] Delivered\r\n- [ ] Still pending\r\n\r\nDepends on #42\r\n"
        roadmap = dict(self.issue(19, "open"), body=(
            "Plans maintained by hand.\n\n<!-- tracker-reconciliation:start -->\n"
            "Old summary\n<!-- tracker-reconciliation:end -->\n\nKeep this note.\n"))
        self.data["issues"][1][0] = roadmap
        for name in ("implementation.py", "test_implementation.py"):
            (self.remote / name).write_text(f"# {name}\n")
            self.git("add", name)
        commit = self.merge(pr)
        self.data["checks"] = {commit: [123]}
        entry = dict(
            number=91, snapshot=issue_snapshot(issue)["snapshot"], complete=True,
            related_prs=[pr], duplicate_candidates=[19], criteria=[dict(
                id="delivered", description="Delivered", status="met", note="Simulated fixture assertion",
                implementation={"implementation.py": self.git("rev-parse", "HEAD:implementation.py")},
                tests={"test_implementation.py": self.git("rev-parse", "HEAD:test_implementation.py")}, checks=[123]),
                dict(id="pending", description="Still pending", status="unfinished", note="Not implemented")])
        plan, path = self.write_reconciliation_plan(
            pr, commit, [entry], {"91": {"delivered": 2}}, issue_snapshot(roadmap)["snapshot"])
        self.sync()
        return plan, path

    def delivery_only(self, plan, path):
        delivery = path.with_name(f"evidence-{plan['review']['main_sha']}.json")
        audit_cli.publish(delivery, plan["review"])
        path.unlink()
        return delivery

    def opt_in(self, flag="--reconcile", code=0, *, allow_close=False):
        extra = ["--allow-close"] if allow_close else []
        result = subprocess.run(self.command("before-work", flag, *extra), env=self.env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(code, result.returncode, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def test_automatic_checklists_and_roadmap_preview_recover_and_replay(self):
        self.merge(10)
        plan, path = self.prepare_reconciliation(11)
        self.data["issues"][0].append(self.issue(92, "open"))
        self.data["prs"][0].append({"number": 13, "merged_at": None, "draft": True})
        delivery = self.delivery_only(plan, path)
        self.sync()
        self.run_cli("before-work")  # Existing read-only receipts do not consume delivery evidence.
        preview = self.opt_in("--preview-reconciliation")["reconciliation"]
        self.assertEqual("planned", preview["result"])
        self.assertEqual({"91": {"delivered": 2}}, preview["checklist_lines"])
        self.assertFalse(path.exists())
        self.assertNotIn("patches", json.loads(self.fixture.read_text()))
        self.data["deny_issue"] = 19
        self.sync()
        refused = self.opt_in(code=1)
        self.assertIn("fixture write denied", refused["error"])
        self.data = json.loads(self.fixture.read_text())
        self.assertEqual([91], [row[0] for row in self.data["patches"]])
        original = self.data["issues"][0][0]["body"]
        self.assertEqual("## Acceptance criteria\r\n- [x] Delivered\r\n- [ ] Still pending\r\n\r\nDepends on #42\r\n", original)
        preview = self.opt_in("--preview-reconciliation")
        self.assertEqual("planned", preview["reconciliation"]["result"])
        self.assertEqual(self.data, json.loads(self.fixture.read_text()))
        evidence = delivery.read_bytes()
        delivery.unlink()
        self.assertIn("missing or conflicts", self.opt_in(code=1)["error"])
        delivery.write_bytes(evidence)
        delivery.chmod(0o600)
        del self.data["deny_issue"]
        self.sync()
        recovered = self.opt_in()
        self.assertEqual("applied", recovered["reconciliation"]["result"])
        self.data = json.loads(self.fixture.read_text())
        self.assertEqual([91, 19], [row[0] for row in self.data["patches"]])
        roadmap = self.data["issues"][1][0]["body"]
        self.assertTrue(roadmap.startswith("Plans maintained by hand.\n\n"))
        self.assertTrue(roadmap.endswith("\n\nKeep this note.\n"))
        self.assertIn(f"PR #11 at `{plan['review']['main_sha']}`", roadmap)
        self.assertIn("1 verified; 1 unfinished", roadmap)
        self.assertEqual("open", self.data["issues"][0][0]["state"])
        self.assertEqual(self.issue(92, "open"), self.data["issues"][0][1])
        self.assertFalse((self.output / "pr-13.json").exists())
        self.assertEqual("replayed", self.opt_in()["reconciliation"]["result"])
        self.assertEqual(self.data, json.loads(self.fixture.read_text()))
        self.merge(12)
        self.sync()
        self.assertEqual("missing", self.opt_in()["reconciliation"]["result"])
        self.assertEqual(self.data, json.loads(self.fixture.read_text()))

    def test_consecutive_external_merges_preview_apply_overlap_and_replay(self):
        self.merge(10)
        issue = self.current_issue_row(91)
        issue["body"] = ("## Acceptance criteria\r\n- [ ] First delivered\r\n"
                         "- [ ] Second delivered\r\n\r\nDepends on #42\r\n")
        roadmap = dict(self.issue(19, "open"), body=(
            "Plans maintained by hand.\n\n<!-- tracker-reconciliation:start -->\n"
            "Old summary\n<!-- tracker-reconciliation:end -->\n\nKeep this note.\n"))
        self.data["issues"][1][0] = roadmap
        unrelated = dict(self.issue(92, "open"), title="Unrelated work")
        self.data["issues"][0].append(unrelated)
        self.data["prs"][0].append({"number": 13, "merged_at": None, "draft": True})
        for name in ("implementation.py", "test_implementation.py"):
            (self.remote / name).write_text(f"# {name}\n")
            self.git("add", name)
        first = self.merge(11)
        self.data["checks"] = {first: [123]}
        implemented = self.git("rev-parse", "HEAD:implementation.py")
        tested = self.git("rev-parse", "HEAD:test_implementation.py")
        first_criteria = [
            dict(id="first", description="First delivered", status="met", note="Fixture first delivery",
                 implementation={"implementation.py": implemented},
                 tests={"test_implementation.py": tested}, checks=[123]),
            dict(id="second", description="Second delivered", status="unfinished", note="Not yet delivered"),
        ]
        self.write_reconciliation_plan(11, first, [dict(
            number=91, snapshot=issue_snapshot(issue)["snapshot"], complete=True,
            related_prs=[11], duplicate_candidates=[19], criteria=first_criteria)],
            {"91": {"first": 2}}, issue_snapshot(roadmap)["snapshot"])
        self.sync()

        preview = self.opt_in("--preview-reconciliation")
        self.assertEqual("planned", preview["reconciliation"]["result"])
        self.assertFalse(preview["tracker_writes"])
        proof, = preview["reconciliation"]["evidence"]
        self.assertEqual([19], proof["overlap_candidates"])
        self.assertEqual({"91": {"first": 2}}, preview["reconciliation"]["checklist_lines"])
        self.assertNotIn("patches", json.loads(self.fixture.read_text()))

        applied = self.opt_in()
        self.assertEqual("applied", applied["reconciliation"]["result"])
        self.assertTrue(applied["tracker_writes"])
        self.data = json.loads(self.fixture.read_text())
        self.assertEqual([91, 19], [row[0] for row in self.data["patches"]])
        self.assertEqual(
            "## Acceptance criteria\r\n- [x] First delivered\r\n- [ ] Second delivered\r\n\r\nDepends on #42\r\n",
            self.current_issue_row(91)["body"])
        first_roadmap = self.current_issue_row(19)["body"]
        self.assertTrue(first_roadmap.startswith("Plans maintained by hand.\n\n"))
        self.assertTrue(first_roadmap.endswith("\n\nKeep this note.\n"))
        self.assertIn(f"PR #11 at `{first}`", first_roadmap)
        self.assertIn("- #91: 1 verified; 1 unfinished; overlap leads: #19.", first_roadmap)
        self.assertEqual("open", self.current_issue_row(91)["state"])
        self.assertEqual(unrelated, self.current_issue_row(92))
        self.assertFalse((self.output / "pr-13.json").exists())
        replay = self.opt_in()
        self.assertEqual("replayed", replay["reconciliation"]["result"])
        self.assertFalse(replay["tracker_writes"])
        self.assertEqual(self.data, json.loads(self.fixture.read_text()))

        for name in ("second.py", "second_test.py"):
            (self.remote / name).write_text(f"# {name}\n")
            self.git("add", name)
        second = self.merge(12)
        self.data.setdefault("checks", {})[second] = [124]
        second_impl = self.git("rev-parse", "HEAD:second.py")
        second_tests = self.git("rev-parse", "HEAD:second_test.py")
        second_criteria = [
            dict(id="first", description="First delivered", status="met",
                 note="Fixture first delivery reverified",
                 implementation={"implementation.py": implemented},
                 tests={"test_implementation.py": tested}, checks=[124]),
            dict(id="second", description="Second delivered", status="met",
                 note="Fixture second delivery",
                 implementation={"second.py": second_impl},
                 tests={"second_test.py": second_tests}, checks=[124]),
        ]
        self.write_reconciliation_plan(12, second, [dict(
            number=91, snapshot=issue_snapshot(self.current_issue_row(91))["snapshot"],
            complete=True, related_prs=[11, 12], duplicate_candidates=[19],
            criteria=second_criteria)], {"91": {"second": 3}},
            issue_snapshot(self.current_issue_row(19))["snapshot"])
        self.sync()
        preview = self.opt_in("--preview-reconciliation")
        self.assertEqual("planned", preview["reconciliation"]["result"])
        self.assertEqual({"91": {"second": 3}}, preview["reconciliation"]["checklist_lines"])
        self.assertEqual([19], preview["reconciliation"]["evidence"][0]["overlap_candidates"])
        self.assertEqual(self.data, json.loads(self.fixture.read_text()))
        applied = self.opt_in()
        self.assertEqual("applied", applied["reconciliation"]["result"])
        self.assertTrue(applied["tracker_writes"])
        self.data = json.loads(self.fixture.read_text())
        self.assertEqual([91, 19, 91, 19], [row[0] for row in self.data["patches"]])
        self.assertTrue(all(set(edit) == {"body"} for _, edit in self.data["patches"]))
        self.assertEqual(
            "## Acceptance criteria\r\n- [x] First delivered\r\n- [x] Second delivered\r\n\r\nDepends on #42\r\n",
            self.current_issue_row(91)["body"])
        second_roadmap = self.current_issue_row(19)["body"]
        self.assertIn(f"PR #12 at `{second}`", second_roadmap)
        self.assertIn("- #91: 2 verified; 0 unfinished; overlap leads: #19.", second_roadmap)
        self.assertEqual(unrelated, self.current_issue_row(92))
        self.assertEqual("open", self.current_issue_row(91)["state"])
        self.assertFalse((self.output / "pr-13.json").exists())
        replay = self.opt_in()
        self.assertEqual("replayed", replay["reconciliation"]["result"])
        self.assertFalse(replay["tracker_writes"])
        self.assertEqual(self.data, json.loads(self.fixture.read_text()))

    def complete_delivery(self):
        plan, path = self.prepare_reconciliation(11)
        entry, = plan["review"]["issues"]
        met, _ = entry["criteria"]
        entry["criteria"][1] = dict(met, id="pending", description="Still pending")
        return plan, path

    def test_automatic_closure_previews_and_recovers_lost_response(self):
        plan, path = self.complete_delivery()
        self.delivery_only(plan, path)
        self.assertEqual([], self.opt_in("--preview-reconciliation")["reconciliation"]["would_close"])
        preview = self.opt_in("--preview-reconciliation", allow_close=True)
        self.assertEqual([91], preview["reconciliation"]["would_close"])
        self.assertNotIn("patches", json.loads(self.fixture.read_text()))
        self.data["lose_close_response"] = True
        self.sync()
        failed = self.opt_in(code=1, allow_close=True)
        self.assertIn("fixture response lost", failed["error"])
        saved = json.loads(self.fixture.read_text())
        self.assertEqual([[91, {"state": "closed", "state_reason": "completed"}]], saved["patches"][2:])
        self.assertIn("closure opt-in", self.opt_in(code=1)["error"])
        recovered = self.opt_in(allow_close=True)
        self.assertEqual([91], recovered["reconciliation"]["closed"])
        self.assertFalse(recovered["tracker_writes"])
        self.assertEqual("replayed", self.opt_in(allow_close=True)["reconciliation"]["result"])
        self.assertEqual(saved, json.loads(self.fixture.read_text()))

    def test_delivery_conflicts_fail_before_writes(self):
        plan, path = self.prepare_reconciliation(11)
        delivery = path.with_name(f"evidence-{self.data['main']}.json")
        audit_cli.publish(delivery, dict(plan["review"], reviewer="different evidence"))
        self.assertIn("conflicts with delivery evidence", self.opt_in(code=1)["error"])
        self.delivery_only(plan, path)
        self.data["checks"] = {}
        self.sync()
        self.assertIn("not verified", self.opt_in(code=1)["error"])
        self.data["checks"] = {self.data["main"]: [123]}
        row = self.current_issue_row(91)
        row["body"] += "- [ ] Delivered\n"
        plan["review"]["issues"][0]["snapshot"] = issue_snapshot(row)["snapshot"]
        audit_cli.publish(delivery, plan["review"])
        self.sync()
        self.assertIn("ambiguous criterion", self.opt_in(code=1)["error"])
        self.assertNotIn("patches", json.loads(self.fixture.read_text()))

    def test_automatic_closure_refuses_reopened_indirect_and_unreviewed_tasks(self):
        plan, path = self.complete_delivery()
        entry, = plan["review"]["issues"]
        original = self.data["timeline"]
        delivery = self.delivery_only(plan, path)
        for timeline in ([[], []], [[], [*original[1], {"event": "reopened"}]]):
            with self.subTest(timeline=timeline):
                self.data["timeline"] = timeline
                self.sync()
                preview = self.opt_in("--preview-reconciliation", allow_close=True)
                self.assertEqual([], preview["reconciliation"]["would_close"])
        self.data["timeline"] = original
        row = self.current_issue_row(91)
        row["body"] += "  - [ ] Unreviewed nested task\n"
        entry["snapshot"] = issue_snapshot(row)["snapshot"]
        audit_cli.publish(delivery, plan["review"])
        self.sync()
        self.assertEqual([], self.opt_in(allow_close=True)["reconciliation"]["closed"])
        self.assertEqual([91, 19], [issue for issue, _ in json.loads(self.fixture.read_text())["patches"]])

    def test_automatic_updates_recover_lost_response_but_refuse_later_edits(self):
        plan, _ = self.prepare_reconciliation(11)
        self.data["lose_response_for"] = 91
        self.sync()
        self.assertIn("fixture response lost", self.opt_in(code=1)["error"])
        self.data = json.loads(self.fixture.read_text())
        self.assertEqual([91], [row[0] for row in self.data["patches"]])
        self.assertEqual("planned", self.opt_in("--preview-reconciliation")["reconciliation"]["result"])
        del self.data["lose_response_for"]
        self.data["issues"][1][0]["body"] += "Edited by roadmap owner.\n"
        self.sync()
        self.assertIn("issue #19 changed", self.opt_in(code=1)["error"])
        self.assertEqual([91], [row[0] for row in json.loads(self.fixture.read_text())["patches"]])
        self.assertFalse(self.read(f"reconciled-{plan['review']['main_sha']}.json")["complete"])

    def test_automatic_updates_reject_old_pr_and_unreviewed_line_in_current_plan(self):
        older = self.merge(10)
        plan, path = self.prepare_reconciliation(11)
        plan["pr"] = 10
        path.write_text(json.dumps(plan))
        self.assertIn("landed PR at the current", self.opt_in(code=1)["error"])
        plan["pr"] = 11
        plan["checklists"]["91"]["delivered"] = 3
        path.write_text(json.dumps(plan))
        self.assertIn("not an exact checklist line match", self.opt_in(code=1)["error"])
        self.assertEqual(older, self.read("pr-10.json")["main_sha"])
        self.assertNotIn("patches", json.loads(self.fixture.read_text()))

    def test_automatic_updates_stop_when_live_tip_moves_after_a_patch(self):
        plan, _ = self.prepare_reconciliation(11)
        main = plan["review"]["main_sha"]
        roadmap_before = self.data["issues"][1][0]
        # Keep the initial fetch at the reviewed tip. The API exposes the new SHA
        # only after the first PATCH.
        self.git("switch", "--detach", main)
        self.data["tip_after_first_patch"] = self.commit("New default-branch tip")
        self.sync()
        self.assertEqual("GitHub default branch changed; reconcile again with fresh evidence",
                         self.opt_in(code=1)["error"])
        saved = json.loads(self.fixture.read_text())
        self.assertEqual([91], [row[0] for row in saved["patches"]])
        self.assertEqual(roadmap_before, saved["issues"][1][0])
        journal = self.read(f"reconciled-{main}.json")
        self.assertFalse(journal["complete"])
        self.assertNotIn("attempted", journal["intents"]["19"])

    def test_automatic_updates_recheck_checklists_after_live_tip_read(self):
        plan, _ = self.prepare_reconciliation(11)
        roadmap_before = self.data["issues"][1][0]
        self.data["edit_checklist_after_first_patch"] = True
        self.sync()
        failure = self.opt_in(code=1)
        self.assertIn("issue #91 changed", failure["error"])
        saved = json.loads(self.fixture.read_text())
        self.assertEqual([91], [row[0] for row in saved["patches"]])
        self.assertIn("Edited by checklist owner.", saved["issues"][0][0]["body"])
        self.assertEqual(roadmap_before, saved["issues"][1][0])
        journal = self.read(f"reconciled-{plan['review']['main_sha']}.json")
        self.assertFalse(journal["complete"])
        self.assertNotIn("attempted", journal["intents"]["19"])

    def test_automatic_updates_recover_lost_roadmap_response_without_resending(self):
        plan, _ = self.prepare_reconciliation(11)
        self.data["lose_response_for"] = 19
        self.sync()
        self.assertIn("fixture response lost", self.opt_in(code=1)["error"])
        saved = json.loads(self.fixture.read_text())
        self.assertEqual([91, 19], [row[0] for row in saved["patches"]])
        result = self.opt_in()
        self.assertEqual("applied", result["reconciliation"]["result"])
        self.assertFalse(result["tracker_writes"])
        self.assertEqual(saved, json.loads(self.fixture.read_text()))
        self.assertTrue(self.read(f"reconciled-{plan['review']['main_sha']}.json")["complete"])

    def test_automatic_updates_refuse_incomplete_journal_claiming_replay(self):
        plan, _ = self.prepare_reconciliation(11)
        path = self.output / f"reconciled-{plan['review']['main_sha']}.json"
        audit_cli.publish(path, {"plan": digest(plan), "complete": True, "intents": {}})
        result = self.opt_in(code=1)
        self.assertIn("invalid reconciliation journal", result["error"])
        self.assertFalse(result["tracker_writes"])
        self.assertNotIn("patches", json.loads(self.fixture.read_text()))

    def test_automatic_updates_refuse_stale_issue_and_checks(self):
        self.prepare_reconciliation(11)
        self.data["checks"] = {}
        self.sync()
        self.assertIn("not verified", self.opt_in(code=1)["error"])
        self.data["checks"] = {self.data["main"]: [123]}
        issue = self.current_issue_row(91)
        issue["state"] = "closed"
        self.sync()
        self.assertIn("changed or is not open", self.opt_in(code=1)["error"])
        issue["state"] = "open"
        issue["updated_at"] = "2026-12-26T00:00:00Z"  # Reopened since review.
        self.sync()
        self.assertIn("changed since review", self.opt_in(code=1)["error"])
        self.assertNotIn("patches", json.loads(self.fixture.read_text()))

    def test_automatic_tracker_refuses_patch_before_invoking_transport(self):
        tracker = audit_cli.MergeTracker(REPO, self.root)
        with patch.object(tracker, "run") as run:
            with self.assertRaisesRegex(audit_cli.ReconcileError, "tracker writes denied"):
                tracker.api("issues/91", patch={"state": "closed"})
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
