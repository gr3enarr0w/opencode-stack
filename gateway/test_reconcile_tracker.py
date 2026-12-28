#!/usr/bin/env python3
"""Exercise the tracker CLI with real Git and a disposable gh executable."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from reconcile_tracker import ReconcileError, Reconciliation, Tracker, issue_snapshot


CLI = Path(__file__).with_name("reconcile_tracker.py").resolve()
REPO = "example/opencode"
REF = "git/ref/heads/main"
ISSUES = "issues?state=all&sort=created&direction=asc&per_page=100"
PULLS = "pulls?state=closed&base=main&sort=created&direction=asc&per_page=100"

GH_FIXTURE = '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

root = Path(os.environ["TRACKER_FIXTURE"])
args = sys.argv[1:]
assert args[:5] == ["api", "--hostname", "github.com", "--method", args[4]]
method = args[4]
assert method in ("GET", "PATCH")
assert args[-1].startswith("repos/example/opencode/")
endpoint = args[-1][len("repos/example/opencode/"):]
assert os.environ["GH_PROMPT_DISABLED"] == "1"
data = json.load(sys.stdin) if method == "PATCH" else None
if method == "PATCH":
    assert args[-3:-1] == ["--input", "-"]
assert ("--paginate" in args) == ("per_page=" in endpoint)
assert ("--slurp" in args) == ("--paginate" in args)
key = method + " " + endpoint
log = root / "requests.jsonl"
previous = [json.loads(line)["key"] for line in log.read_text().splitlines()]
count = previous.count(key)
with log.open("a") as stream:
    stream.write(json.dumps({"key": key, "data": data}) + "\\n")
edit = root / "issue-after-main-recheck.json"
if key == "GET issues/91" and previous.count("GET git/ref/heads/main") >= 2 and edit.exists():
    print(edit.read_text())
else:
    responses = json.loads((root / "routes.json").read_text())[key]
    response = responses[min(count, len(responses) - 1)]
    if isinstance(response, dict) and "fixture_error" in response:
        sys.exit(response["fixture_error"])
    print(json.dumps(response))
'''


class CriterionPreviewTests(unittest.TestCase):
    def test_only_fresh_criteria_with_matching_blobs_and_checks_are_verified(self):
        commit = "1" * 40
        oid = "2" * 40
        snapshot = "3" * 64
        issue = {"number": 91, "snapshot": snapshot}
        criterion = {"id": "verified", "description": "Review evidence", "status": "met",
                     "note": "Reviewed fixture results", "implementation": {"feature.py": oid},
                     "tests": {"test_feature.py": oid}, "checks": [42]}
        criteria = [criterion, dict(criterion, id="wrong-blob", tests={"test_feature.py": "4" * 40}),
                    dict(criterion, id="wrong-check", checks=[43])]
        entry = {"number": 91, "snapshot": snapshot, "complete": True, "criteria": criteria}
        tracker = Mock(spec=Tracker, repo=REPO)
        tracker.successful_checks.return_value = {42}
        header = {"repo": REPO, "main_sha": commit}

        fresh = Reconciliation(tracker, commit, header, {91: entry})
        with patch.object(fresh, "blob", return_value=oid):
            blockers, unfinished, _, verified = fresh.assess(issue)
        self.assertEqual(blockers, [])
        self.assertEqual(verified, [criterion])
        self.assertEqual([row["id"] for row in unfinished], ["wrong-blob", "wrong-check"])
        tracker.successful_checks.assert_called_once_with(commit)

        tracker.reset_mock()
        for current_issue, review in ((dict(issue, snapshot="5" * 64), header),
                                      (issue, dict(header, main_sha="6" * 40))):
            with self.subTest(issue=current_issue, review=review):
                stale = Reconciliation(tracker, commit, review, {91: entry})
                blockers, unfinished, _, verified = stale.assess(current_issue)
                self.assertTrue(blockers)
                self.assertEqual(verified, [])
                self.assertTrue(all(row["reasons"] == ["criterion evidence is stale"] for row in unfinished))
                self.assertEqual(len(unfinished), len(criteria))
        tracker.successful_checks.assert_not_called()
        tracker.git.assert_not_called()


class ReopenedIssueTests(unittest.TestCase):
    def test_preclosure_review_cannot_authorize_reclosing_an_unchanged_issue(self):
        commit = "1" * 40
        reviewed = {"number": 91, "title": "Reconcile tracker", "state": "open",
                    "updated_at": "2026-12-01T00:00:00Z", "body": "Reviewed criteria"}
        reopened = dict(reviewed, updated_at="2026-12-03T00:00:00Z")
        tracker = Mock(spec=Tracker, repo=REPO)
        tracker.api.return_value = reopened
        tracker.successful_checks.return_value = {42}
        oid = "2" * 40
        criterion = {"id": "works", "description": "Feature works", "note": "Previously verified",
                     "status": "met", "implementation": {"feature.py": oid},
                     "tests": {"test_feature.py": oid}, "checks": [42]}
        entry = {"number": 91, "snapshot": issue_snapshot(reviewed)["snapshot"],
                 "complete": True, "criteria": [criterion]}
        review = Reconciliation(tracker, commit, {"repo": REPO, "main_sha": commit}, {91: entry})

        with patch.object(review, "blob", return_value=oid) as blob:
            with self.assertRaisesRegex(ReconcileError, "cannot close"):
                review.apply(91)
            blob.assert_not_called()

        tracker.api.assert_called_once_with("issues/91")
        tracker.successful_checks.assert_not_called()
        tracker.verify_main.assert_not_called()


class ApplyRaceTests(unittest.TestCase):
    def test_issue_edit_during_main_recheck_blocks_patch(self):
        commit = "1" * 40
        issue = {"number": 91, "title": "Reconcile tracker", "state": "open",
                 "updated_at": "2026-12-01T00:00:00Z", "body": "Reviewed criteria"}
        tracker = Mock(spec=Tracker, repo=REPO)
        current = issue

        def verify_main(expected):
            nonlocal current
            self.assertEqual(expected, commit)
            current = dict(issue, body="New criterion added during main verification")
            return commit

        def api(endpoint, *, patch=None):
            self.assertEqual(endpoint, "issues/91")
            return current if patch is None else dict(current, state="closed")

        tracker.verify_main.side_effect = verify_main
        tracker.api.side_effect = api
        review = Reconciliation(tracker, commit, None, {})
        with patch.object(review, "assess", return_value=([], [], None, [])):
            with self.assertRaisesRegex(ReconcileError, "issue changed"):
                review.apply(91)
        tracker.verify_main.assert_called_once_with(commit)
        self.assertTrue(all("patch" not in call.kwargs for call in tracker.api.call_args_list))


class ReconcileTrackerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(GH_FIXTURE, encoding="utf-8")
        gh.chmod(0o755)
        self.env = {"PATH": os.pathsep.join((str(bin_dir), os.environ["PATH"])),
                    "HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
                    "TRACKER_FIXTURE": str(self.root)}
        self.git("init", "-q", "--template=")
        (self.checkout / "feature.py").write_text("enabled = True\n", encoding="utf-8")
        (self.checkout / "test_feature.py").write_text("assert True\n", encoding="utf-8")
        self.git("add", "--", "feature.py", "test_feature.py")
        self.git("-c", "user.name=Reviewer", "-c", "user.email=reviewer@example.invalid",
                 "commit", "-qm", "fixture main")
        self.commit = self.git("rev-parse", "HEAD")
        self.issue = self.issue_row(91, "Reconcile tracker")
        self.closed = dict(self.issue, state="closed", updated_at="2026-12-02T00:00:00Z")
        self.check_path = f"commits/{self.commit}/check-runs?filter=latest&per_page=100"
        self.check = {"id": 42, "head_sha": self.commit, "status": "completed", "conclusion": "success"}
        self.routes = {
            f"GET {REF}": [self.main_ref(self.commit)],
            f"GET {ISSUES}": [[[self.issue], []]],
            f"GET {PULLS}": [[[]]],
            "GET issues/91/timeline?per_page=100": [[[]]],
            "GET issues/91": [self.issue],
            "PATCH issues/91": [self.closed],
            f"GET {self.check_path}": [[{"check_runs": []}, {"check_runs": [self.check]}]],
        }
        self.criterion = {"id": "works", "description": "Feature works", "status": "met",
                          "note": "Reviewed the behavior and the matching test run",
                          "implementation": {"feature.py": self.git("rev-parse", "HEAD:feature.py")},
                          "tests": {"test_feature.py": self.git("rev-parse", "HEAD:test_feature.py")},
                          "checks": [42]}
        self.entry = {"number": 91, "snapshot": issue_snapshot(self.issue)["snapshot"],
                      "complete": True, "criteria": [self.criterion]}
        self.review = {"repo": REPO, "main_sha": self.commit, "reviewer": "maintainer",
                       "issues": [self.entry]}

    @staticmethod
    def main_ref(commit):
        return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": commit}}

    @staticmethod
    def issue_row(number, title, **changes):
        return dict({"number": number, "title": title, "state": "open",
                     "updated_at": "2026-12-01T00:00:00Z", "body": "Acceptance criteria"}, **changes)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.checkout, env=self.env, capture_output=True,
                              check=True, text=True, timeout=30).stdout.strip()

    def invoke(self, *args, reviewed=True, ok=True, expect_failed_patch=False, env=None):
        routes = self.root / "routes.json"
        routes.write_text(json.dumps(self.routes), encoding="utf-8")
        log = self.root / "requests.jsonl"
        log.write_text("", encoding="utf-8")
        command = [sys.executable, "-B", str(CLI), "--checkout", str(self.checkout)]
        if reviewed:
            evidence = self.root / "review.json"
            evidence.write_text(json.dumps(self.review), encoding="utf-8")
            command += ["--evidence", str(evidence)]
        if "--repo" not in args:
            command += ["--repo", REPO]
        process_env = dict(self.env)
        if env:
            process_env.update(env)
        result = subprocess.run([*command, *args], env=process_env, capture_output=True,
                                text=True, timeout=30)
        self.requests = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout, "")
        if not expect_failed_patch:
            self.assert_no_write()
        return result.stderr

    def assert_no_write(self):
        self.assertFalse(any(row["key"].startswith("PATCH ") for row in self.requests), self.requests)

    def test_read_only_full_inventory_and_roadmap(self):
        duplicate = self.issue_row(15, "  RECONCILE  tracker ", state="closed")
        unrelated = self.issue_row(16, "Tracker keyword overlap", state="closed")
        self.routes[f"GET {ISSUES}"] = [[[self.issue, dict(self.issue, number=73, pull_request={})],
                                        [duplicate, unrelated]]]
        self.routes[f"GET {PULLS}"] = [[[dict(number=71, merged_at=None)], [
            dict(number=73, title="Not a keyword match", merged_at="2026-12-01T00:00:00Z",
                 merge_commit_sha=self.commit, base={"ref": "main"}),
            dict(number=74, title="Reconcile tracker", merged_at="2026-12-01T00:00:00Z",
                 merge_commit_sha=self.commit, base={"ref": "main"}),
        ]]]
        source = dict(number=73, pull_request={}, repository_url=f"https://api.github.com/repos/{REPO}")
        self.routes["GET issues/91/timeline?per_page=100"] = [[[], [
            dict(event="cross-referenced", source={"issue": source}),
            dict(event="cross-referenced", source={"issue": dict(
                source, number=74, repository_url="https://api.github.com/repos/elsewhere/opencode")}),
        ]]]
        result = self.invoke("--proposed-title", "Reconcile tracker", reviewed=False)
        self.assertEqual(result["issue_count"], 3)
        self.assertEqual(result["merged_main_pr_count"], 2)
        issue, = result["open_issues"]
        related, = issue["related_merged_prs"]
        self.assertEqual(related["number"], 73)
        self.assertTrue(related["on_verified_main"])
        self.assertEqual(result["roadmap"]["review_missed_merges"], [91])
        self.assertEqual(result["roadmap"]["needs_review"], [91])
        self.assertEqual(result["roadmap"]["ready_for_authorized_close"], [])
        self.assertEqual(issue["verified_criteria"], [])
        self.assertEqual([item["number"] for item in issue["duplicate_candidates"]], [15])
        self.assertEqual([item["number"] for item in result["proposed_title_candidates"]], [15, 91])
        self.assert_no_write()

    def test_verified_criterion_ready_without_writing(self):
        result = self.invoke()
        self.assertEqual(result["roadmap"]["ready_for_authorized_close"], [91])
        self.assert_no_write()

    def test_review_links_report_unresolved_ids_and_unverified_ancestry(self):
        self.entry["related_prs"] = [92, 93]
        self.entry["duplicate_candidates"] = [80, 81]
        other = self.issue_row(80, "Different title", state="closed")
        self.routes[f"GET {ISSUES}"] = [[[self.issue], [other]]]
        self.routes[f"GET {PULLS}"] = [[[dict(number=92, title="Earlier work", merged_at="2026-12-01",
                                              merge_commit_sha="3" * 40, base={"ref": "main"})]]]
        result = self.invoke()
        issue, = result["open_issues"]
        pr, = issue["related_merged_prs"]
        self.assertEqual(pr["sources"], ["review"])
        self.assertFalse(pr["on_verified_main"])
        candidate, = issue["duplicate_candidates"]
        self.assertEqual(candidate["number"], 80)
        self.assertEqual(candidate["sources"], ["review"])
        self.assertEqual(issue["unresolved_review_links"], {"related_prs": [93], "duplicate_candidates": [81]})
        self.assertEqual(result["roadmap"]["review_missed_merges"], [])
        self.assert_no_write()

    def test_check_api_failure_blocks_apply(self):
        del self.routes[f"GET {self.check_path}"]
        self.assertIn("gh exited", self.invoke("--apply", "91", ok=False))

    def test_rate_limited_evidence_read_refuses_apply_and_allows_retry_preview(self):
        checks = f"GET {self.check_path}"
        available = self.routes[checks]
        self.routes[checks] = [{"fixture_error": "HTTP 429: Too Many Requests"}]
        self.assertIn("HTTP 429", self.invoke("--apply", "91", ok=False))
        self.assertEqual([row["key"] for row in self.requests], [f"GET {REF}", "GET issues/91", checks])

        self.routes[checks] = available
        self.assertEqual(self.invoke()["roadmap"]["ready_for_authorized_close"], [91])
        self.assert_no_write()

    def test_denied_closure_reports_error_without_retrying_or_touching_other_issues(self):
        other = self.issue_row(92, "Unrelated work")
        self.routes[f"GET {ISSUES}"] = [[[self.issue], [other]]]
        self.routes["GET issues/92/timeline?per_page=100"] = [[[]]]
        self.routes["PATCH issues/91"] = [{"fixture_error": "HTTP 403: Resource not accessible"}]
        self.assertIn("HTTP 403", self.invoke("--apply", "91", ok=False, expect_failed_patch=True))
        self.assertEqual([row for row in self.requests if row["key"].startswith("PATCH ")], [
            {"key": "PATCH issues/91", "data": {"state": "closed", "state_reason": "completed"}},
        ])

        preview = self.invoke()
        self.assertEqual([row["number"] for row in preview["open_issues"]], [91, 92])
        self.assertEqual(preview["roadmap"]["needs_review"], [92])
        self.assert_no_write()

    def test_unfinished_criterion_prevents_partial_close(self):
        self.entry["criteria"].append(dict(id="second", description="Support another case",
                                           status="unfinished", note="Add its regression"))
        result = self.invoke()
        self.assertEqual(result["main_sha"], self.commit)
        issue, = result["open_issues"]
        self.assertEqual(issue["verified_criteria"], [self.criterion])
        unfinished, = issue["unfinished_criteria"]
        self.assertEqual(unfinished["id"], "second")
        self.assertEqual(result["roadmap"]["finish_criteria"], [91])
        self.assertEqual(result["roadmap"]["ready_for_authorized_close"], [])
        self.assert_no_write()
        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))

    def test_proof_requires_exact_tree_and_successful_check(self):
        self.criterion["implementation"]["feature.py"] = "1" * 40
        self.criterion["tests"]["test_feature.py"] = "2" * 40
        for check in (dict(self.check, conclusion="failure"), dict(self.check, head_sha="3" * 40)):
            with self.subTest(check=check):
                self.routes[f"GET {self.check_path}"] = [[{"check_runs": [check]}]]
                result = self.invoke()
                reasons = result["open_issues"][0]["unfinished_criteria"][0]["reasons"]
                self.assertIn("implementation blob missing or changed: feature.py", reasons)
                self.assertIn("tests blob missing or changed: test_feature.py", reasons)
                self.assertIn("check run 42 is not a latest successful run on main", reasons)
                self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))

    def test_valid_closed_write_then_idempotent_noop(self):
        self.assertEqual(self.invoke("--apply", "91")["result"], "closed")
        self.assertEqual(self.requests[-3:], [
            {"key": f"GET {REF}", "data": None}, {"key": "GET issues/91", "data": None},
            {"key": "PATCH issues/91", "data": {"state": "closed", "state_reason": "completed"}},
        ])
        self.routes["GET issues/91"] = [self.closed]
        self.assertEqual(self.invoke("--apply", "91")["result"], "already_closed")
        self.assert_no_write()

    def test_reopened_issue_requires_fresh_review_on_the_same_merge(self):
        initial = self.invoke()
        self.assertEqual(initial["roadmap"]["ready_for_authorized_close"], [91])
        self.assert_no_write()

        self.routes[f"GET {ISSUES}"] = [[[self.closed], []]]
        closed = self.invoke()
        self.assertEqual(closed["open_issues"], [])
        self.assertEqual(closed["closed_issues"], [issue_snapshot(self.closed)])
        self.assert_no_write()

        # Reopening changes the issue revision, but not the issue text or main.
        reopened = dict(self.closed, state="open", updated_at="2026-12-03T00:00:00Z")
        self.routes[f"GET {ISSUES}"] = [[[reopened], []]]
        self.routes["GET issues/91"] = [reopened]
        preview = self.invoke()
        self.assertEqual(preview["main_sha"], initial["main_sha"])
        self.assertEqual(preview["closed_issues"], [])
        self.assertEqual(preview["roadmap"]["needs_review"], [91])
        self.assertEqual(preview["roadmap"]["ready_for_authorized_close"], [])
        issue, = preview["open_issues"]
        self.assertEqual(issue["number"], 91)
        self.assertEqual(issue["state"], "open")
        self.assertEqual(issue["verified_criteria"], [])
        unfinished, = issue["unfinished_criteria"]
        self.assertEqual(unfinished["id"], self.criterion["id"])
        self.assertEqual(unfinished["reasons"], ["criterion evidence is stale"])
        self.assert_no_write()

        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))
        self.assertEqual([row["key"] for row in self.requests], [f"GET {REF}", "GET issues/91"])

        # Simulate a new review of the reopened issue without authorizing a write.
        self.entry["snapshot"] = issue["snapshot"]
        refreshed = self.invoke()
        self.assertEqual(refreshed["roadmap"]["needs_review"], [])
        self.assertEqual(refreshed["roadmap"]["ready_for_authorized_close"], [91])
        self.assertEqual(refreshed["open_issues"][0]["verified_criteria"], [self.criterion])
        self.assert_no_write()

    def test_checklist_coverage_reports_each_criterion_and_blocks_missing_or_ambiguous(self):
        incomplete = dict(self.issue, body="- [ ] Feature works\n- [ ] Second feature\n")
        self.issue = incomplete
        self.routes[f"GET {ISSUES}"] = [[[self.issue], []]]
        self.routes["GET issues/91"] = [self.issue]
        self.entry["snapshot"] = issue_snapshot(self.issue)["snapshot"]
        result = self.invoke()
        issue, = result["open_issues"]
        coverage = issue["criterion_coverage"]
        self.assertEqual([(row["description"], row["status"]) for row in coverage["criteria"]],
                         [("Feature works", "verified"), ("Second feature", "unreviewed")])
        self.assertEqual({key: coverage[key] for key in
                          ("verified", "unfinished", "unreviewed", "ambiguous")},
                         {"verified": 1, "unfinished": 0, "unreviewed": 1, "ambiguous": 0})
        self.assertEqual(issue["verified_criteria"], [self.criterion])
        self.assertIn("review does not cover checklist criteria: Second feature", issue["blockers"])
        self.assertEqual(result["roadmap"]["needs_review"], [91])
        self.assertEqual(result["roadmap"]["finish_criteria"], [])
        self.assertEqual(result["roadmap"]["ready_for_authorized_close"], [])
        self.assertEqual(result["criterion_coverage"]["unreviewed"], 1)
        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))

        self.issue = dict(self.issue, body="- [ ] Feature works\n- [ ] Feature works\n")
        self.routes[f"GET {ISSUES}"] = [[[self.issue], []]]
        self.routes["GET issues/91"] = [self.issue]
        self.entry["snapshot"] = issue_snapshot(self.issue)["snapshot"]
        result = self.invoke()
        issue, = result["open_issues"]
        coverage = issue["criterion_coverage"]
        self.assertEqual(coverage["ambiguous"], 2)
        self.assertEqual(coverage["verified"], 0)
        self.assertEqual(issue["verified_criteria"], [])
        self.assertTrue(any("ambiguous issue checklist criteria" in row for row in issue["blockers"]))
        self.assertEqual(result["roadmap"]["ready_for_authorized_close"], [])
        self.assertEqual(result["roadmap"]["needs_review"], [91])
        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))

    def test_ambiguous_review_criteria_only_block_matching_checklist_mapping(self):
        self.issue = dict(self.issue, body="- [ ] Feature works\n")
        self.routes[f"GET {ISSUES}"] = [[[self.issue], []]]
        self.routes["GET issues/91"] = [self.issue]
        self.entry["snapshot"] = issue_snapshot(self.issue)["snapshot"]
        self.entry["criteria"].append(dict(self.criterion, id="extra", description="Extra review note"))
        result = self.invoke()
        issue, = result["open_issues"]
        self.assertEqual(issue["criterion_coverage"]["ambiguous"], 0)
        self.assertEqual(issue["criterion_coverage"]["verified"], 2)
        self.assertEqual(result["roadmap"]["ready_for_authorized_close"], [91])

        self.entry["criteria"][-1] = dict(self.criterion, id="duplicate")
        result = self.invoke()
        issue, = result["open_issues"]
        self.assertEqual(issue["criterion_coverage"]["ambiguous"], 1)
        self.assertEqual(issue["criterion_coverage"]["verified"], 0)
        self.assertEqual(issue["verified_criteria"], [])
        self.assertIn("ambiguous review criteria: Feature works", issue["blockers"])
        self.assertEqual(result["roadmap"]["ready_for_authorized_close"], [])
        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))

    def test_automatic_indirect_evidence_discovers_body_links_and_path_overlaps(self):
        earlier = self.issue_row(80, "Earlier completed work", state="closed")
        self.issue = dict(self.issue, body="Related to #80 and #73\n- [ ] Feature works\n")
        self.routes[f"GET {ISSUES}"] = [[[self.issue], [earlier]]]
        self.routes["GET issues/91"] = [self.issue]
        self.entry["snapshot"] = issue_snapshot(self.issue)["snapshot"]
        self.routes[f"GET {PULLS}"] = [[[dict(
            number=73, title="Indirect delivery", merged_at="2026-12-01T00:00:00Z",
            merge_commit_sha=self.commit, base={"ref": "main"})]]]
        result = self.invoke()
        issue, = result["open_issues"]
        pr, = issue["related_merged_prs"]
        self.assertEqual(pr["number"], 73)
        self.assertEqual(pr["sources"], ["issue_body_reference", "path_overlap"])
        self.assertEqual(pr["matched_paths"], ["feature.py", "test_feature.py"])
        self.assertTrue(pr["on_verified_main"])
        indirect = issue["indirect_evidence"]
        self.assertEqual(indirect["referenced_issues"], [{"number": 80, "state": "closed"}])
        self.assertEqual(indirect["referenced_prs"], [73])
        self.assertEqual(indirect["path_overlap_prs"], [{
            "number": 73, "merge_sha": self.commit,
            "matched_paths": ["feature.py", "test_feature.py"]}])
        self.assertEqual(result["roadmap"]["inspect_indirect_evidence"], [91])
        self.assertEqual(result["indirect_evidence"]["issues"], [91])
        self.assertEqual(result["criterion_coverage"]["verified"], 1)
        self.assert_no_write()

    def test_shared_review_evidence_and_merge_become_overlap_leads(self):
        other = self.issue_row(92, "Other work")
        self.routes[f"GET {ISSUES}"] = [[[self.issue], [other]]]
        self.routes["GET issues/92/timeline?per_page=100"] = [[[]]]
        self.routes[f"GET {PULLS}"] = [[[dict(
            number=73, title="Shared indirect delivery", merged_at="2026-12-01T00:00:00Z",
            merge_commit_sha=self.commit, base={"ref": "main"})]]]
        self.review["issues"].append(dict(
            number=92, snapshot=issue_snapshot(other)["snapshot"], complete=True,
            criteria=[dict(self.criterion, id="other-works", description="Other feature works")]))
        result = self.invoke()
        issues = {row["number"]: row for row in result["open_issues"]}
        self.assertEqual(issues[91]["related_merged_prs"][0]["sources"], ["path_overlap"])
        self.assertEqual(issues[92]["related_merged_prs"][0]["sources"], ["path_overlap"])
        self.assertEqual([(row["number"], row["sources"]) for row in
                          issues[91]["duplicate_candidates"]],
                         [(92, ["shared_evidence_paths", "shared_merged_pr"])])
        self.assertEqual(issues[91]["indirect_evidence"]["shared_evidence_issues"], [
            {"number": 92, "state": "open", "paths": ["feature.py", "test_feature.py"]}])
        self.assertEqual(issues[91]["indirect_evidence"]["shared_merged_pr_issues"],
                         [{"number": 92, "prs": [73]}])
        self.assertEqual(result["roadmap"]["triage_duplicates"], [91, 92])
        self.assertEqual(result["roadmap"]["inspect_indirect_evidence"], [91, 92])
        self.assert_no_write()

    def test_ambiguous_issue_reference_is_reported_without_guessing(self):
        collision = self.issue_row(73, "Collision", state="closed")
        self.issue = dict(self.issue, body="See #73")
        self.routes[f"GET {ISSUES}"] = [[[self.issue], [collision]]]
        self.routes[f"GET {PULLS}"] = [[[dict(
            number=73, title="Colliding number", merged_at="2026-12-01T00:00:00Z",
            merge_commit_sha=self.commit, base={"ref": "main"})]]]
        result = self.invoke(reviewed=False)
        issue, = result["open_issues"]
        self.assertEqual(issue["indirect_evidence"]["ambiguous_references"], [73])
        self.assertEqual(issue["indirect_evidence"]["referenced_issues"], [])
        self.assertEqual(issue["indirect_evidence"]["referenced_prs"], [])
        self.assertEqual(issue["related_merged_prs"], [])
        self.assertEqual(result["indirect_evidence"]["ambiguous_references"], [73])
        self.assertEqual(result["roadmap"]["inspect_indirect_evidence"], [91])
        self.assert_no_write()

    def tracker_env(self, state, **changes):
        return dict({"OPENCODE_TRACKER_RECONCILE": "1", "OPENCODE_TRACKER_REPO": REPO,
                     "OPENCODE_TRACKER_STATE_DIR": str(state)}, **changes)

    def test_configured_evidence_deposits_private_review_for_watcher(self):
        state = self.root / "state"
        state.mkdir(mode=0o700)
        state.chmod(0o700)
        result = self.invoke(env=self.tracker_env(state))
        self.assertEqual(result["roadmap"]["ready_for_authorized_close"], [91])
        directory = state / "example+opencode"
        path = directory / f"evidence-{self.commit}.json"
        self.assertTrue(path.is_file())
        self.assertEqual(0, path.stat().st_mode & 0o077)
        self.assertEqual(0, directory.stat().st_mode & 0o077)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), self.review)
        saved = path.stat().st_ino, path.read_bytes()
        self.invoke(env=self.tracker_env(state))
        self.assertEqual(saved, (path.stat().st_ino, path.read_bytes()))
        self.assert_no_write()

    def test_deposit_only_runs_for_configured_normal_report(self):
        state = self.root / "state"
        state.mkdir(mode=0o700)
        directory = state / "example+opencode"
        configured = self.tracker_env(state)
        unconfigured = {"OPENCODE_TRACKER_REPO": REPO, "OPENCODE_TRACKER_STATE_DIR": str(state)}
        for env, args, reviewed in (
                (unconfigured, (), True),
                (dict(unconfigured, OPENCODE_TRACKER_RECONCILE="0"), (), True),
                (configured, ("--proposed-title", "Reconcile tracker"), True),
                (configured, (), False)):
            with self.subTest(env=env, args=args, reviewed=reviewed):
                self.invoke(*args, reviewed=reviewed, env=env)
                self.assertFalse(directory.exists())
        self.assertEqual(self.invoke("--apply", "91", env=configured)["result"], "closed")
        self.assertFalse(directory.exists())

    def test_deposit_refuses_stale_foreign_and_unsafe_input(self):
        state = self.root / "state"
        state.mkdir(mode=0o700)
        env = self.tracker_env(state)
        target = state / "example+opencode" / f"evidence-{self.commit}.json"
        self.review["main_sha"] = "3" * 40
        self.assertIn("stale", self.invoke(env=env, ok=False))
        self.assertFalse(target.exists())
        self.review["main_sha"] = self.commit
        self.review["repo"] = "elsewhere/opencode"
        self.assertIn("different repository", self.invoke(env=env, ok=False))
        self.assertFalse(target.exists())
        self.review["repo"] = REPO
        self.assertIn("OPENCODE_TRACKER_REPO", self.invoke(
            env=dict(env, OPENCODE_TRACKER_REPO="other/repo"), ok=False))
        missing = self.root / "missing"
        self.assertIn("OPENCODE_TRACKER_STATE_DIR", self.invoke(
            env=dict(env, OPENCODE_TRACKER_STATE_DIR=str(missing)), ok=False))
        self.assertFalse(missing.exists())
        self.assertIn("OPENCODE_TRACKER_STATE_DIR", self.invoke(
            env=dict(env, OPENCODE_TRACKER_STATE_DIR="relative"), ok=False))
        open_state = self.root / "open"
        open_state.mkdir()
        open_state.chmod(0o755)
        self.assertIn("private", self.invoke(
            env=dict(env, OPENCODE_TRACKER_STATE_DIR=str(open_state)), ok=False))
        self.assertFalse((open_state / "example+opencode").exists())
        inside = self.checkout / "state"
        inside.mkdir(mode=0o700)
        inside.chmod(0o700)
        self.assertIn("outside", self.invoke(
            env=dict(env, OPENCODE_TRACKER_STATE_DIR=str(inside)), ok=False))
        changed = dict(self.issue, body="Acceptance criteria changed")
        self.routes[f"GET {ISSUES}"] = [[[changed], []]]
        self.assertIn("stale", self.invoke(env=env, ok=False))
        self.assertFalse(target.exists())

    def test_deposit_refuses_conflicting_or_unsafe_existing_evidence(self):
        state = self.root / "state"
        state.mkdir(mode=0o700)
        env = self.tracker_env(state)
        directory = state / "example+opencode"
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
        path = directory / f"evidence-{self.commit}.json"
        path.write_text(json.dumps(dict(self.review, reviewer="conflicting review")), encoding="utf-8")
        path.chmod(0o600)
        saved = path.stat().st_ino, path.read_bytes()
        self.assertIn("conflicting", self.invoke(env=env, ok=False))
        self.assertEqual(saved, (path.stat().st_ino, path.read_bytes()))
        path.write_text(json.dumps(self.review), encoding="utf-8")
        path.chmod(0o600)
        saved = path.stat().st_ino, path.read_bytes()
        self.invoke(env=env)
        self.assertEqual(saved, (path.stat().st_ino, path.read_bytes()))
        path.write_text(json.dumps(self.review), encoding="utf-8")
        path.chmod(0o644)
        saved = path.stat().st_ino, path.read_bytes()
        self.assertIn("private", self.invoke(env=env, ok=False))
        self.assertEqual(saved, (path.stat().st_ino, path.read_bytes()))
        path.write_text("{not json", encoding="utf-8")
        path.chmod(0o600)
        self.assertIn("refusing to overwrite", self.invoke(env=env, ok=False))
        self.assertEqual("{not json", path.read_text(encoding="utf-8"))

    def test_deposit_respects_watcher_lock(self):
        state = self.root / "state"
        state.mkdir(mode=0o700)
        directory = state / "example+opencode"
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
        lock_path = directory / "audit.lock"
        lock_path.write_text("", encoding="utf-8")
        lock_path.chmod(0o600)
        target = directory / f"evidence-{self.commit}.json"
        with lock_path.open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("another audit", self.invoke(env=self.tracker_env(state), ok=False))
            self.assertFalse(target.exists())
        self.invoke(env=self.tracker_env(state))
        self.assertTrue(target.is_file())

    def test_requires_explicit_evidence_and_complete_review(self):
        self.invoke("--apply", "91", reviewed=False, ok=False)
        self.assertEqual(self.requests, [])
        self.entry["complete"] = False
        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))
        self.entry["complete"] = True
        self.entry["criteria"] = []
        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))

    def test_refuses_stale_review_even_if_only_body_changed(self):
        self.routes["GET issues/91"] = [dict(self.issue, body="Another criterion")]
        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))
        self.routes["GET issues/91"] = [self.issue]
        self.review["main_sha"] = "3" * 40
        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))
        self.review["main_sha"] = self.commit
        self.review["repo"] = "elsewhere/opencode"
        self.assertIn("cannot close", self.invoke("--apply", "91", ok=False))

    def test_refuses_changes_during_apply(self):
        self.routes["GET issues/91"] = [self.issue, dict(self.issue, title="Edited")]
        self.assertIn("issue changed", self.invoke("--apply", "91", ok=False))
        self.routes["GET issues/91"] = [self.issue]
        self.routes[f"GET {REF}"] = [self.main_ref(self.commit), self.main_ref("3" * 40)]
        self.assertIn("main moved", self.invoke("--apply", "91", ok=False))

    def test_apply_rejects_issue_edit_during_final_main_check(self):
        edited = dict(self.issue, body="Acceptance criteria changed during the main recheck")
        (self.root / "issue-after-main-recheck.json").write_text(json.dumps(edited), encoding="utf-8")
        self.assertIn("issue changed", self.invoke("--apply", "91", ok=False))

    def test_rejects_dirty_or_wrong_checkout_and_duplicates_in_inventory(self):
        self.routes[f"GET {REF}"] = [self.main_ref("3" * 40)]
        self.assertIn("checkout HEAD", self.invoke(ok=False))
        self.routes[f"GET {REF}"] = [self.main_ref(self.commit)]
        self.routes[f"GET {ISSUES}"] = [[[self.issue], [self.issue]]]
        self.assertIn("duplicate issue", self.invoke(ok=False))
        (self.checkout / "feature.py").write_text("enabled = False\n", encoding="utf-8")
        self.assertIn("not clean", self.invoke(ok=False))

    def test_rejects_input_that_could_be_interpreted_as_options(self):
        self.invoke("--repo", "example/opencode?per_page=1", ok=False)
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
