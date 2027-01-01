"""Terminal handoff and replay with local state and a simulated publisher."""

import io
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import gsd_recovery
import opencode_stack


class Terminal(io.StringIO):
    def isatty(self):
        return True


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        subprocess.run(["git", "init", "-q", "-b", "feature", str(self.project)], check=True)
        (self.project / "app.txt").write_text("verified\n")
        subprocess.run(["git", "-C", str(self.project), "add", "app.txt"], check=True)
        subprocess.run(["git", "-C", str(self.project), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True)
        self.head = subprocess.check_output(
            ["git", "-C", str(self.project), "rev-parse", "HEAD"], text=True).strip()
        self.owner = pwd.getpwuid(os.getuid()).pw_name
        self.store = gsd_recovery.open_project_store(self.state, self.project, profile="personal")
        plan = {"requirements": [{"id": "R1", "text": "fix the app"}], "phases": [
            {"id": "one", "tasks": [{"id": "fix", "objective": "fix app",
             "requirements": ["R1"], "reads": [], "writes": ["app.txt"],
             "checks": ["app is fixed"]}]}]}
        self.plan = plan
        self.delivery = self.store.create_delivery(
            plan, ["app.txt"], owner=self.owner, authorized=True,
            branch="feature", head=self.head)["delivery_id"]
        token = self.store.claim_task(self.delivery, "fix", owner=self.owner, authorized=True)
        self.store.complete_task(self.delivery, "fix", token,
                                 {"status": "completed", "checks": {"app is fixed": "passed"}},
                                 owner=self.owner, authorized=True)
        self.store.accept_task(self.delivery, "fix", owner=self.owner, authorized=True)
        self.args = ["gsd-handoff", "--project", str(self.project), "--state-dir", str(self.state),
                     "--profile", "personal", "--delivery-id", self.delivery,
                     "--remote", "acme/project", "--base", "main", "--title", "Fix app"]
        self.calls = []

    def publish(self, payload, head, **kwargs):
        self.calls.append(payload)
        self.assertEqual(head, self.head)
        return {"number": 7, "url": "https://github.com/acme/project/pull/7"}

    def run_cli(self, answer=""):
        output = Terminal()
        with patch("gsd_handoff._publish", side_effect=self.publish), \
                patch("gsd_handoff._preflight", return_value=self.head):
            code = opencode_stack.main(self.args, stdin=Terminal(answer), stdout=output)
        return code, output.getvalue()

    def review(self):
        self.store.record_review(self.delivery, reviewer="independent-reviewer", status="approved",
                                 owner=self.owner, authorized=True)

    def test_missing_review_refuses_then_approved_publication_replays_once(self):
        code, output = self.run_cli("publish\n")
        self.assertEqual(code, 2)
        self.assertIn("review: missing", output)
        self.assertEqual(self.calls, [])
        self.args.extend(["--reviewer", "independent-reviewer"])
        code, output = self.run_cli("record-review\npublish\n")
        self.assertEqual(code, 0, output)
        self.assertIn("gsd-handoff: published", output)
        self.assertIn("tracker reconciliation required after merge", output)
        self.assertNotIn("Closes #455", output)
        self.assertNotIn("Related issue #455", output)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["remote"], "acme/project")
        self.assertEqual(self.calls[0]["head"], "feature")
        code, output = self.run_cli()
        self.assertEqual(code, 0, output)
        self.assertIn("already_published", output)
        self.assertEqual(len(self.calls), 1)

    def test_denial_and_changed_evidence_never_publish(self):
        self.review()
        code, output = self.run_cli("no\n")
        self.assertEqual(code, 2)
        self.assertIn("denied", output)
        self.assertEqual(self.calls, [])
        code, _ = self.run_cli("publish\n")
        self.assertEqual(code, 2)
        self.assertEqual(self.calls, [])
        (self.project / "app.txt").write_text("changed after review\n")
        code, output = self.run_cli("publish\n")
        self.assertEqual(code, 2)
        self.assertIn("uncommitted", output)
        saved = self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)
        self.assertEqual(saved["tasks"][0]["status"], "stale")
        self.assertEqual(self.calls, [])

    def test_branch_change_requires_confirmation_and_invalidates_evidence(self):
        subprocess.run(["git", "-C", str(self.project), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "next"], check=True)
        code, output = self.run_cli("no\n")
        self.assertEqual(code, 2)
        self.assertIn("not confirmed", output)
        self.assertEqual(self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)["head"], self.head)
        code, output = self.run_cli("revalidate\n")
        self.assertEqual(code, 2)
        self.assertIn("rerun invalidated tasks: fix", output)
        self.assertEqual(self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)["tasks"][0]["status"], "stale")
        self.assertEqual(self.calls, [])
        self.head = subprocess.check_output(
            ["git", "-C", str(self.project), "rev-parse", "HEAD"], text=True).strip()
        token = self.store.claim_task(self.delivery, "fix", owner=self.owner, authorized=True)
        self.store.complete_task(self.delivery, "fix", token,
                                 {"status": "completed", "checks": {"app is fixed": "passed"}},
                                 owner=self.owner, authorized=True)
        self.store.accept_task(self.delivery, "fix", owner=self.owner, authorized=True)
        self.args.extend(["--reviewer", "independent-reviewer"])
        code, output = self.run_cli("record-review\npublish\n")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.calls), 1)
        code, output = self.run_cli()
        self.assertEqual(code, 0, output)
        self.assertIn("already_published", output)
        self.assertEqual(len(self.calls), 1)

    def test_active_task_is_not_revalidated_or_published(self):
        delivery = self.store.create_delivery(
            self.plan, ["app.txt"], owner=self.owner, authorized=True,
            branch="feature", head=self.head)["delivery_id"]
        self.store.claim_task(delivery, "fix", owner=self.owner, authorized=True)
        self.args[self.args.index("--delivery-id") + 1] = delivery
        code, output = self.run_cli("revalidate\npublish\n")
        self.assertEqual(code, 2)
        self.assertIn("active tasks require explicit reconciliation", output)
        self.assertEqual(self.store.get_delivery(delivery, owner=self.owner, authorized=True)
                         ["tasks"][0]["status"], "active")
        self.assertEqual(self.calls, [])

    def test_concurrent_claim_before_each_revalidation_remains_active(self):
        original = gsd_recovery.RecoveryStore.revalidate
        for branch_changed in (False, True):
            with self.subTest(branch_changed=branch_changed):
                current_head = subprocess.check_output(
                    ["git", "-C", str(self.project), "rev-parse", "HEAD"], text=True).strip()
                ident = self.store.create_delivery(
                    self.plan, ["app.txt"], owner=self.owner, authorized=True,
                    branch="feature", head=current_head)["delivery_id"]
                self.args[self.args.index("--delivery-id") + 1] = ident
                if branch_changed:
                    subprocess.run(["git", "-C", str(self.project), "-c", "user.name=Fixture", "-c",
                                    "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "next"], check=True)
                tokens = []
                def claim_before_transaction(store, *args, **kwargs):
                    tokens.append(self.store.claim_task(ident, "fix", owner=self.owner, authorized=True))
                    return original(store, *args, **kwargs)
                with patch.object(gsd_recovery.RecoveryStore, "revalidate", autospec=True,
                                  side_effect=claim_before_transaction):
                    code, output = self.run_cli("revalidate\n")
                self.assertEqual(code, 2)
                self.assertIn("active task requires explicit reconciliation", output)
                saved = self.store.get_delivery(ident, owner=self.owner, authorized=True)
                self.assertEqual(saved["head"], current_head)
                self.assertEqual((saved["tasks"][0]["status"], saved["tasks"][0]["claim_token"]),
                                 ("active", tokens[0]))
                self.assertEqual(self.calls, [])

    def test_publisher_rejects_remote_head_mismatch_without_creating_pr(self):
        import gsd_handoff
        payload = {"remote": "acme/project", "head": "feature", "base": "main",
                   "title": "Fix app", "body": "fixture"}
        with patch("gsd_handoff.subprocess.run") as run:
            run.return_value.stdout = "0" * 40 + "\n"
            with self.assertRaisesRegex(ValueError, "remote branch"):
                gsd_handoff._preflight(payload, self.head, project=self.project, approved_paths=["app.txt"])
            self.assertEqual(run.call_count, 1)

    def test_post_create_mismatch_remains_in_flight_and_replay_creates_nothing(self):
        import gsd_handoff
        self.review()
        actual_run = subprocess.run
        calls = []
        def fake_run(command, **kwargs):
            if command[0] != "gh":
                return actual_run(command, **kwargs)
            calls.append(command)
            if command[1] == "api":
                output = self.head + "\n"
            elif command[2] == "create":
                output = "https://github.com/acme/project/pull/7\n"
            else:
                output = json.dumps({"number": 7, "url": "https://github.com/acme/project/pull/7",
                    "title": "Fix app", "headRefName": "feature", "headRefOid": "0" * 40,
                    "baseRefName": "main", "baseRefOid": self.head})
            return subprocess.CompletedProcess(command, 0, output, "")
        with patch("gsd_handoff.subprocess.run", side_effect=fake_run):
            output = Terminal()
            code = opencode_stack.main(self.args, stdin=Terminal("publish\n"), stdout=output)
            self.assertEqual(code, 2)
            self.assertIn("differs from the approved handoff", output.getvalue())
            output = Terminal()
            code = opencode_stack.main(self.args, stdin=Terminal("publish\n"), stdout=output)
            self.assertEqual(code, 2)
            self.assertIn("publication-in-flight-reconcile", output.getvalue())
        self.assertEqual(sum(command[1:3] == ["pr", "create"] for command in calls), 1)
        self.assertEqual(self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)
                         ["publication"]["state"], "publishing")

    def test_publisher_accepts_only_matching_verified_pr_metadata(self):
        import gsd_handoff
        payload = {"remote": "acme/project", "head": "feature", "base": "main",
                   "title": "Fix app", "body": "fixture"}
        url = "https://github.com/acme/project/pull/7"
        outputs = [self.head, self.head, self.head, "", url,
                   json.dumps({"number": 7, "url": url, "title": "Fix app",
                   "headRefName": "feature", "headRefOid": self.head, "baseRefName": "main",
                   "baseRefOid": self.head})]
        with patch("gsd_handoff.subprocess.run", side_effect=[
                subprocess.CompletedProcess([], 0, output, "") for output in outputs]) as run:
            self.assertEqual(gsd_handoff._publish(payload, self.head, project=self.project,
                                                  approved_paths=["app.txt"]), {"number": 7, "url": url})
            self.assertEqual(run.call_count, 6)

    def test_out_of_scope_pr_is_rejected_before_publication_claim(self):
        self.review()
        actual_run = subprocess.run
        calls = []
        def fake_run(command, **kwargs):
            if command[0] == "gh":
                calls.append(command)
                return subprocess.CompletedProcess(command, 0, self.head + "\n", "")
            if command[0] == "git" and "--name-only" in command:
                return subprocess.CompletedProcess(command, 0, "unrelated.txt\0", "")
            return actual_run(command, **kwargs)
        with patch("gsd_handoff.subprocess.run", side_effect=fake_run):
            output = Terminal()
            code = opencode_stack.main(self.args, stdin=Terminal("publish\n"), stdout=output)
        self.assertEqual(code, 2)
        self.assertIn("outside the approved scope", output.getvalue())
        self.assertFalse(any(command[1:3] == ["pr", "create"] for command in calls))
        saved = self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)
        self.assertEqual(saved["publication"]["state"], "pending_approval")


if __name__ == "__main__":
    unittest.main()
