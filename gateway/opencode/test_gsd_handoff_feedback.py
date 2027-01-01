"""Terminal handoff and replay with local state and a simulated publisher."""

import io
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import approvals
import gsd_handoff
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
        self.base_oid = "a" * len(self.head)
        self.calls = []

    def publish(self, payload):
        self.assertEqual((payload["head_oid"], payload["base_oid"]), (self.head, self.base_oid))
        self.calls.append(payload)
        return {"number": 7, "url": "https://github.com/acme/project/pull/7",
                "head_oid": self.head, "base_oid": self.base_oid}

    def run_cli(self, answer=""):
        output = Terminal()
        publisher = SimpleNamespace(create_if_revisions=self.publish)
        with patch("gsd_handoff._preflight", return_value=self.base_oid):
            code = gsd_handoff.main(self.args[1:], stdin=Terminal(answer), stdout=output, publisher=publisher)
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
        publication = self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)["publication"]
        self.assertEqual((publication["head_oid"], publication["base_oid"]), (self.head, self.base_oid))
        code, output = self.run_cli()
        self.assertEqual(code, 0, output)
        self.assertIn("already_published", output)
        self.assertEqual(len(self.calls), 1)
        self.args[self.args.index("--base") + 1] = "release"
        code, output = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("another handoff or publication target", output)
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
        payload = {"remote": "acme/project", "head": "feature", "base": "main",
                   "title": "Fix app", "body": "fixture"}
        with patch("gsd_handoff.subprocess.run") as run:
            run.return_value.stdout = "0" * 40 + "\n"
            with self.assertRaisesRegex(ValueError, "remote branch"):
                gsd_handoff._preflight(payload, self.head, project=self.project, approved_paths=["app.txt"])
            self.assertEqual(run.call_count, 1)

    def test_branch_move_at_create_boundary_cannot_open_a_pull_request(self):
        self.review()
        actual_run = subprocess.run
        created = []
        moved_head = "0" * 40

        def fake_run(command, **kwargs):
            if command[0] != "gh":
                return actual_run(command, **kwargs)
            if command[1] == "api":
                output = self.head + "\n"
            elif command[2] == "create":
                # A branch-name-only create sees the changed ref after the
                # final read. The installed path must never issue this call.
                created.append(moved_head)
                output = "https://github.com/acme/project/pull/7\n"
            else:
                output = json.dumps({"number": 7, "url": "https://github.com/acme/project/pull/7",
                    "title": "Fix app", "headRefName": "feature", "headRefOid": moved_head,
                    "baseRefName": "main", "baseRefOid": self.head})
            return subprocess.CompletedProcess(command, 0, output, "")

        output = Terminal()
        with patch("gsd_handoff.subprocess.run", side_effect=fake_run):
            code = opencode_stack.main(self.args, stdin=Terminal("publish\n"), stdout=output)
        self.assertEqual(code, 2)
        self.assertEqual(created, [])
        self.assertIn("no publisher can enforce the exact reviewed revisions", output.getvalue())
        self.assertIn("Title: Fix app", output.getvalue())
        self.assertNotIn("Type publish", output.getvalue())
        self.assertIsNone(self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)["publication"])

    def test_base_move_after_approval_prompt_keeps_the_original_binding_and_creates_nothing(self):
        self.review()
        output = Terminal()
        created = []
        publisher = SimpleNamespace(create_if_revisions=created.append)
        with patch("gsd_handoff._preflight", side_effect=[self.base_oid, "b" * len(self.head)]):
            code = gsd_handoff.main(self.args[1:], stdin=Terminal("publish\n"), stdout=output, publisher=publisher)
        self.assertEqual(code, 2)
        self.assertEqual(created, [])
        self.assertIn(f"Base: main ({self.base_oid})", output.getvalue())
        self.assertIn("remote base changed after preview; request a fresh approval", output.getvalue())
        publication = self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)["publication"]
        self.assertEqual((publication["state"], publication["head_oid"], publication["base_oid"]),
                         ("pending_approval", self.head, self.base_oid))

    def test_approval_cannot_be_reused_for_another_base_oid(self):
        self.review()
        self.store.prepare_handoff(self.delivery, title="Fix app", owner=self.owner, authorized=True)
        broker = approvals.ApprovalBroker(approvals.Containment(str(self.project)))
        options = dict(owner=self.owner, authorized=True, broker=broker, session_id="fixture-session",
                       request_id="fixture-request", forge=SimpleNamespace(create_if_revisions=self.publish),
                       remote="acme/project")
        first = self.store.publish_handoff(self.delivery, base_oid=self.base_oid, **options)
        self.assertEqual(first.status, "approval_required")
        broker.resolve(first.approval["decision_id"], "allow_once")
        moved_base = "b" * len(self.head)
        changed = self.store.publish_handoff(self.delivery, base_oid=moved_base, **options)
        self.assertEqual(changed.status, "approval_required")
        self.assertNotEqual(first.approval["decision_id"], changed.approval["decision_id"])
        self.assertEqual(self.calls, [])

    def test_handoff_changed_during_preview_does_not_request_approval(self):
        self.review()
        publisher = SimpleNamespace(create_if_revisions=self.publish)
        output = Terminal()

        def replace_handoff(*args, **kwargs):
            self.store.prepare_handoff(self.delivery, title="Replacement",
                                       owner=self.owner, authorized=True, changes=["different change"])
            return self.base_oid

        with patch("gsd_handoff._preflight", side_effect=replace_handoff):
            code = gsd_handoff.main(self.args[1:], stdin=Terminal("publish\n"), stdout=output, publisher=publisher)
        self.assertEqual(code, 2)
        self.assertIn("reviewed-handoff-changed", output.getvalue())
        self.assertNotIn("Type publish", output.getvalue())
        delivery = self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)
        self.assertEqual(delivery["handoff"]["title"], "Replacement")
        self.assertIsNone(delivery["publication"])
        self.assertEqual(self.calls, [])

    def test_head_move_during_preview_can_revalidate_unclaimed_approval(self):
        self.review()
        output = Terminal()
        stdin = Terminal()

        def move_head():
            subprocess.run(["git", "-C", str(self.project), "-c", "user.name=Fixture", "-c",
                            "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "move"], check=True)
            return "publish\n"

        with patch.object(stdin, "readline", side_effect=move_head), patch("gsd_handoff._preflight", return_value=self.base_oid):
            code = gsd_handoff.main(self.args[1:], stdin=stdin, stdout=output,
                                    publisher=SimpleNamespace(create_if_revisions=self.publish))
        self.assertEqual(code, 2)
        self.assertIn("Git revision changed after preview", output.getvalue())
        state = self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)["publication"]
        self.assertEqual(state["state"], "pending_approval")
        revalidate = Terminal()
        self.assertEqual(opencode_stack.main(self.args, stdin=Terminal("revalidate\n"), stdout=revalidate), 2)
        self.assertIn("revalidated; rerun invalidated tasks", revalidate.getvalue())
        self.assertEqual(self.calls, [])

    def test_conditional_backend_rejects_a_ref_move_after_approval_before_create(self):
        self.review()
        observed = []
        created = []
        remote = {"head": self.head, "base": self.base_oid}

        def create_if_revisions(payload):
            observed.append((payload["head_oid"], payload["base_oid"]))
            # Emulate a concurrent update just before an atomic compare/create.
            remote["head"] = "b" * len(self.head)
            if observed[-1] != (remote["head"], remote["base"]):
                raise ValueError("ref moved before conditional creation")
            created.append(payload)
            return {"number": 7, "url": "https://github.com/acme/project/pull/7"}

        publisher = SimpleNamespace(create_if_revisions=create_if_revisions)
        output = Terminal()
        with patch("gsd_handoff._preflight", return_value=self.base_oid):
            code = gsd_handoff.main(self.args[1:], stdin=Terminal("publish\n"), stdout=output, publisher=publisher)
        self.assertEqual(code, 2)
        self.assertIn("ref moved before conditional creation", output.getvalue())
        self.assertEqual(observed, [(self.head, self.base_oid)])
        self.assertEqual(created, [])
        with self.assertRaisesRegex(gsd_recovery.RecoveryConflict, "revision cannot change after publication begins"):
            self.store.revalidate(self.delivery, owner=self.owner, authorized=True,
                                  branch="feature", head=remote["head"], require_inactive=True)
        saved = self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)
        self.assertEqual((saved["head"], saved["publication"]["state"]), (self.head, "publishing"))
        replay = Terminal()
        self.assertEqual(opencode_stack.main(self.args, stdin=Terminal("publish\n"), stdout=replay), 2)
        self.assertIn("publication-in-flight-reconcile", replay.getvalue())
        self.assertEqual(observed, [(self.head, self.base_oid)])
        self.assertEqual(created, [])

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
            code = gsd_handoff.main(self.args[1:], stdin=Terminal("publish\n"), stdout=output,
                                    publisher=SimpleNamespace(create_if_revisions=self.publish))
        self.assertEqual(code, 2)
        self.assertIn("outside the approved scope", output.getvalue())
        self.assertFalse(any(command[1:3] == ["pr", "create"] for command in calls))
        saved = self.store.get_delivery(self.delivery, owner=self.owner, authorized=True)
        self.assertIsNone(saved["publication"])


if __name__ == "__main__":
    unittest.main()
