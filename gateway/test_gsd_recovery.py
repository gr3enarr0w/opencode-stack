"""Isolated regressions for project-scoped GSD recovery and handoff (#455)."""
from pathlib import Path
import json
import os
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

_GATEWAY = Path(__file__).resolve().parent
if str(_GATEWAY) not in sys.path:
    sys.path.insert(0, str(_GATEWAY))
_OPENCODE = _GATEWAY / "opencode"
if str(_OPENCODE) not in sys.path:
    sys.path.insert(0, str(_OPENCODE))

import approvals
import gsd_recovery
import gsd_waves
import hosted_delivery_adapter
import tooling_changes
import tracker_updates
from reconcile_tracker import issue_snapshot


OWNER = "operator"
BRANCH = "feature/gsd-recovery"
HEAD = "a1b2c3d4e5f6" + "0" * 28
BASE_OID = "b" * 40
REMOTE = "acme/project"
OWNER_URL = "https://github.com/gr3enarr0w/opencode-stack/issues/455"



def fixture_publisher(publish):
    def create_if_revisions(payload):
        if (payload["head_oid"], payload["base_oid"]) != (HEAD, BASE_OID):
            raise AssertionError("publisher received a different revision pair")
        return publish(payload)

    return SimpleNamespace(create_if_revisions=create_if_revisions)


def quick_plan(path="src/app.py"):
    return {
        "requirements": [{"id": "R1", "text": "quick fix is verified"}],
        "phases": [{
            "id": "phase-1",
            "tasks": [{
                "id": "fix",
                "objective": "fix the app value",
                "requirements": ["R1"],
                "reads": [],
                "writes": [path],
                "checks": ["regression passes"],
            }],
        }],
    }


def multi_plan():
    return {
        "requirements": [
            {"id": "R1", "text": "implement both independent pieces"},
            {"id": "R2", "text": "verify the combined result"},
        ],
        "phases": [
            {
                "id": "phase-1",
                "tasks": [
                    {
                        "id": "alpha",
                        "objective": "implement alpha",
                        "requirements": ["R1"],
                        "reads": ["src/input.txt"],
                        "writes": ["src/alpha.py"],
                        "checks": ["alpha regression"],
                    },
                    {
                        "id": "beta",
                        "objective": "implement beta",
                        "requirements": ["R1"],
                        "reads": ["src/input.txt"],
                        "writes": ["src/beta.py"],
                        "checks": ["beta regression"],
                    },
                ],
            },
            {
                "id": "phase-2",
                "tasks": [{
                    "id": "join",
                    "objective": "review the combined result",
                    "requirements": ["R2"],
                    "reads": ["src/alpha.py", "src/beta.py"],
                    "writes": [],
                    "depends_on": ["alpha", "beta"],
                    "checks": ["combined regression"],
                }],
            },
        ],
    }


MULTI_PATHS = ["src/input.txt", "src/alpha.py", "src/beta.py"]


class Fixture:
    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gsd-recovery-test-")
        self.base = Path(self._tmp.name)
        self.project = self.base / "project"
        self.state = self.base / "state"
        self.project.mkdir(mode=0o700)
        self.state.mkdir(mode=0o700)
        (self.project / "src").mkdir()
        (self.project / "src/input.txt").write_text("input\n")
        (self.project / "src/app.py").write_text("old\n")
        (self.project / "src/alpha.py").write_text("alpha\n")
        (self.project / "src/beta.py").write_text("beta\n")

    def open(self, profile="work", project=None):
        project = self.project if project is None else project
        path = gsd_recovery.store_path(self.state, project, profile=profile)
        return gsd_recovery.RecoveryStore(path, root=project, profile=profile)

    def close(self):
        self._tmp.cleanup()


class RecoveryStoreTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.store = self.fixture.open("work")
        self.owner = OWNER

    def count(self, delivery_id):
        return self.store.counts(delivery_id, owner=self.owner, authorized=True)

    def finish(self, delivery_id, task_id, checks=None, *, status="completed"):
        token = self.store.claim_task(
            delivery_id, task_id, owner=self.owner, authorized=True
        )
        if checks is None:
            delivery = self.store.get_delivery(
                delivery_id, owner=self.owner, authorized=True
            )
            task = next(row for row in delivery["tasks"] if row["id"] == task_id)
            checks = {name: "passed" for name in task["task"]["checks"]}
        outcome = {"status": status, "checks": checks}
        if status == "failed":
            outcome["failed_checks"] = [name for name, value in checks.items() if value == "failed"]
        self.store.complete_task(
            delivery_id, task_id, token, outcome,
            owner=self.owner, authorized=True,
        )
        return self.store.accept_task(
            delivery_id, task_id, owner=self.owner, authorized=True
        )

    def test_task_completion_never_records_checks_against_changed_bytes(self):
        owner = {"owner": self.owner, "authorized": True}
        path = "src/app.py"
        ident = self.store.create_delivery(
            quick_plan(path), [path], branch=BRANCH, head=HEAD, **owner,
        )["delivery_id"]
        token = self.store.claim_task(ident, "fix", **owner)
        source = self.fixture.project / path
        source.write_text("verified")
        verified = gsd_recovery.derive_delivery_binding(self.fixture.project, [path])
        binding = verified.scope_digest, verified.revision_digest
        snapshots = self.store._task_path_revisions

        def changed_between_observations(root, task):
            source.write_text("changed during completion")
            return snapshots(root, task)

        outcome = {"status": "completed", "checks": {"regression passes": "passed"}}
        with patch.object(self.store, "_task_path_revisions", side_effect=changed_between_observations):
            with self.assertRaisesRegex(gsd_recovery.RecoveryConflict, "verified files changed"):
                self.store.complete_task(ident, "fix", token, outcome, verified_binding=binding, **owner)
        saved = self.store.get_delivery(ident, **owner)["tasks"][0]
        self.assertEqual(saved["status"], "active")
        self.assertIsNone(saved["result_revision"])
        source.write_text("verified")
        saved = self.store.complete_task(
            ident, "fix", token, outcome, verified_binding=binding, **owner,
        )["tasks"][0]
        self.assertEqual(saved["result_revision"], verified.revision_digest)
        self.assertTrue(self.store.accept_task(ident, "fix", **owner).accepted)

    def test_revalidate_require_inactive_rechecks_claim_in_write_transaction(self):
        delivery = self.store.create_delivery(
            quick_plan(), ["src/app.py"], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=False,
        )
        ident = delivery["delivery_id"]
        before = self.store.get_delivery(ident, owner=self.owner, authorized=True)
        self.assertEqual(before["tasks"][0]["status"], "pending")
        other = self.fixture.open("work")
        token = other.claim_task(ident, "fix", owner=self.owner, authorized=True)
        with self.assertRaisesRegex(gsd_recovery.RecoveryConflict, "active task.*explicit reconciliation"):
            self.store.revalidate(ident, owner=self.owner, authorized=True,
                                  branch="feature/other", head="ffffffffffff", require_inactive=True)
        saved = self.store.get_delivery(ident, owner=self.owner, authorized=True)
        self.assertEqual((saved["branch"], saved["head"]), (BRANCH, HEAD))
        self.assertEqual((saved["tasks"][0]["status"], saved["tasks"][0]["claim_token"]), ("active", token))
        self.assertEqual(saved["counts"].stale_evidence, 0)
        other.complete_task(ident, "fix", token,
                            {"status": "completed", "checks": {"regression passes": "passed"}},
                            owner=self.owner, authorized=True)
        report = self.store.revalidate(ident, owner=self.owner, authorized=True,
                                       branch="feature/other", head="ffffffffffff", require_inactive=True)
        self.assertEqual(report.invalidated, ("fix",))

    def test_restart_status_requires_revalidation_when_prepared_handoff_is_stale(self):
        delivery = self.store.create_delivery(
            quick_plan(), ["src/app.py"], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=False,
        )
        delivery_id = delivery["delivery_id"]
        self.assertTrue(self.finish(delivery_id, "fix").accepted)
        self.store.prepare_handoff(delivery_id, title="Fix", owner=self.owner, authorized=True)
        (self.fixture.project / "src/app.py").write_text("changed after verification\n")
        self.store = self.fixture.open("work")
        status = self.store.handoff_status(delivery_id, owner=self.owner, authorized=True)
        self.assertFalse(status["accepted"])
        self.assertEqual(status["next_action"], "revalidate-delivery")
        self.assertTrue(status["handoff_prepared"])

    def test_quick_fix_persists_across_restart_without_credentials_and_work_profile_is_offline(self):
        secret_marker = "GH_TOKEN_SHOULD_NEVER_BE_STORED_455"
        with patch.dict(os.environ, {"GITHUB_TOKEN": secret_marker, "OPENCODE_API_KEY": secret_marker}):
            delivery = self.store.create_delivery(
                quick_plan(), ["src/app.py"], owner=self.owner, authorized=True,
                branch=BRANCH, head=HEAD, requires_review=False,
            )
            delivery_id = delivery["delivery_id"]
            self.assertEqual(
                self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
                ("fix",),
            )
            self.assertTrue(
                self.finish(delivery_id, "fix").accepted
            )
            self.assertEqual(
                self.store.delivery_acceptance(
                    delivery_id, owner=self.owner, authorized=True
                ).status,
                "accepted",
            )
            # Simulate closing the TUI and reopening the project from desktop.
            self.store = self.fixture.open("work")
            saved = self.store.get_delivery(
                delivery_id, owner=self.owner, authorized=True
            )
            self.assertEqual(saved["tasks"][0]["status"], "accepted")
            self.assertEqual(saved["profile"], "work")
            self.assertFalse(saved["forge_enabled"])
            counts = saved["counts"]
            self.assertEqual(counts.duplicate_attempts, 0)

            handoff = self.store.prepare_handoff(
                delivery_id, title="Fix the app value", owner=self.owner,
                authorized=True, risks=["Live Forge publication is out of scope"],
                links=[OWNER_URL],
            )
            self.assertIn("## Changes", handoff["body"])
            self.assertIn("## Checks", handoff["body"])
            self.assertIn("## Unresolved risks", handoff["body"])
            self.assertIn("## Links", handoff["body"])
            self.assertIn(OWNER_URL, handoff["body"])
            self.assertNotIn("Closes #455", handoff["body"])
            self.assertIn("#19", handoff["body"])
            self.assertIn("#91", handoff["body"])
            self.assertEqual(handoff["reconciliation"]["tracker_issue"], 91)
            self.assertEqual(handoff["reconciliation"]["roadmap_issue"], 19)
            self.assertEqual(handoff["changes"], ["fix: fix the app value"])
            self.assertEqual(handoff["risks"], ["Live Forge publication is out of scope"])
            self.assertEqual(handoff["links"], [OWNER_URL])

            broker = approvals.ApprovalBroker(
                approvals.Containment(str(self.fixture.project))
            )
            published = []
            result = self.store.publish_handoff(
                delivery_id, owner=self.owner, authorized=True, broker=broker,
                session_id="work-session", request_id="work-publish",
                forge=lambda payload: published.append(payload),
                remote=REMOTE,
            )
            self.assertEqual(result.status, "blocked")
            self.assertEqual(result.reason, "forge-disabled-in-work-profile")
            self.assertEqual(published, [])
            # Reopening still leaves the offline handoff ready.
            self.assertEqual(
                self.store.prepare_handoff(
                    delivery_id, title="Fix the app value", owner=self.owner,
                    authorized=True, risks=["Live Forge publication is out of scope"],
                    links=[OWNER_URL],
                )["digest"],
                handoff["digest"],
            )
        raw = Path(self.store.path).read_bytes()
        self.assertNotIn(secret_marker.encode(), raw)
        self.assertEqual(stat.S_IMODE(os.stat(self.store.path).st_mode), 0o600)
        self.assertNotIn(secret_marker.encode(), Path(self.store.path).read_bytes())

        path = Path(self.store.path)
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            gsd_recovery.RecoveryStore(path, root=self.fixture.project, profile="personal")
        other = self.fixture.base / "other"
        other.mkdir(mode=0o700)
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            gsd_recovery.RecoveryStore(path, root=other, profile="work")
        with self.assertRaises(PermissionError):
            self.store.get_delivery(delivery_id, owner="someone-else", authorized=True)
        with self.assertRaises(PermissionError):
            self.store.get_delivery(delivery_id, owner=self.owner, authorized=False)
        os.chmod(path, 0o644)
        with self.assertRaises(ValueError):
            gsd_recovery.RecoveryStore(path, root=self.fixture.project, profile="work")
        os.chmod(path, 0o600)

    def test_status_rejects_dispatch_after_branch_or_revision_drift(self):
        delivery = self.store.create_delivery(
            quick_plan(), ["src/app.py"], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=False,
        )
        for branch, head in [("different", HEAD), (BRANCH, "e" * 40)]:
            status = self.store.handoff_status(
                delivery["delivery_id"], owner=self.owner, authorized=True,
                branch=branch, head=head,
            )
            self.assertEqual(status["next_action"], "revalidate-branch")
            self.assertFalse(status["dispatch_tasks"])
            self.assertFalse(status["ready_tasks"])
            self.assertFalse(status["tasks"][0]["dispatchable"])

    def test_resumable_handoff_status_is_read_only_and_avoids_redispatch(self):
        delivery = self.store.create_delivery(
            quick_plan(), ["src/app.py"], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=False,
        )
        delivery_id = delivery["delivery_id"]
        token = self.store.claim_task(
            delivery_id, "fix", owner=self.owner, authorized=True
        )
        # Reopen after the first client closed with an active task. Status must
        # report recovery instead of offering the task for a duplicate dispatch.
        self.store = self.fixture.open("work")
        before = Path(self.store.path).read_bytes()
        status = self.store.handoff_status(
            delivery_id, owner=self.owner, authorized=True
        )
        self.assertEqual(
            status,
            gsd_recovery.resumable_handoff_status(
                self.store, delivery_id, owner=self.owner, authorized=True
            ),
        )
        self.assertTrue(status["read_only"])
        self.assertEqual(status["recovering_tasks"], ("fix",))
        self.assertEqual(status["dispatch_tasks"], ())
        self.assertEqual(status["next_action"], "recover-task")
        self.assertFalse(status["accepted"])
        self.assertEqual(status["tasks"][0]["status"], "active")
        self.assertEqual(Path(self.store.path).read_bytes(), before)
        self.assertEqual(self.count(delivery_id).duplicate_attempts, 0)
        with self.assertRaises(PermissionError):
            self.store.handoff_status(
                delivery_id, owner=self.owner, authorized=False
            )
        self.assertEqual(Path(self.store.path).read_bytes(), before)

        recovered = self.store.claim_task(
            delivery_id, "fix", owner=self.owner, authorized=True, recovering=True
        )
        self.assertNotEqual(recovered, token)
        self.store.complete_task(
            delivery_id, "fix", recovered,
            {"status": "completed", "checks": {"regression passes": "passed"}},
            owner=self.owner, authorized=True,
        )
        self.assertTrue(
            self.store.accept_task(
                delivery_id, "fix", owner=self.owner, authorized=True
            ).accepted
        )
        prepared = self.store.prepare_handoff(
            delivery_id, title="Status quick fix", owner=self.owner,
            authorized=True,
        )
        self.store = self.fixture.open("work")
        attempt_before = next(
            task["attempt"]
            for task in self.store.get_delivery(
                delivery_id, owner=self.owner, authorized=True
            )["tasks"]
            if task["id"] == "fix"
        )
        before = Path(self.store.path).read_bytes()
        status = self.store.handoff_status(
            delivery_id, owner=self.owner, authorized=True
        )
        self.assertEqual(status["tasks"][0]["status"], "accepted")
        self.assertEqual(status["tasks"][0]["attempt"], attempt_before)
        self.assertEqual(status["ready_tasks"], ())
        self.assertEqual(status["dispatch_tasks"], ())
        self.assertEqual(status["recovering_tasks"], ())
        self.assertTrue(status["accepted"])
        self.assertEqual(status["gaps"], ())
        self.assertTrue(status["handoff_prepared"])
        self.assertEqual(status["handoff_digest"], prepared["digest"])
        self.assertEqual(status["next_action"], "publish-handoff")
        attempt_after = next(
            task["attempt"]
            for task in self.store.get_delivery(
                delivery_id, owner=self.owner, authorized=True
            )["tasks"]
            if task["id"] == "fix"
        )
        self.assertEqual(attempt_after, attempt_before)
        self.assertEqual(Path(self.store.path).read_bytes(), before)
        self.assertEqual(self.count(delivery_id).duplicate_attempts, 0)
        # Repeating the read-only status must not claim, redispatch or mutate.
        reread = self.store.handoff_status(
            delivery_id, owner=self.owner, authorized=True
        )
        self.assertEqual(reread["tasks"][0]["attempt"], attempt_before)
        self.assertEqual(reread["dispatch_tasks"], ())
        self.assertEqual(reread["recovering_tasks"], ())
        self.assertEqual(Path(self.store.path).read_bytes(), before)
        self.assertEqual(self.count(delivery_id).duplicate_attempts, 0)

    def test_interrupted_multiphase_failed_test_repair_stale_revalidation_and_duplicate_effects(self):
        delivery = self.store.create_delivery(
            multi_plan(), MULTI_PATHS, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=True,
        )
        delivery_id = delivery["delivery_id"]
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("alpha", "beta"),
        )

        # First failure: explicit duplicate claim is rejected and counted.
        token = self.store.claim_task(
            delivery_id, "alpha", owner=self.owner, authorized=True
        )
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            self.store.claim_task(delivery_id, "alpha", owner=self.owner, authorized=True)
        self.assertEqual(self.count(delivery_id).duplicate_attempts, 1)
        self.store.complete_task(
            delivery_id, "alpha", token,
            {
                "status": "failed",
                "checks": {"alpha regression": "failed"},
                "failed_checks": ["alpha regression"],
            },
            owner=self.owner, authorized=True,
        )
        acceptance = self.store.accept_task(
            delivery_id, "alpha", owner=self.owner, authorized=True
        )
        self.assertFalse(acceptance.accepted)
        self.assertIn("criterion:alpha regression", {gap.name for gap in acceptance.gaps})
        repaired = self.store.repair_task(
            delivery_id, "alpha", owner=self.owner, authorized=True
        )
        alpha = next(row for row in repaired["tasks"] if row["id"] == "alpha")
        self.assertEqual(alpha["task"]["repair_attempt"], 1)
        self.assertEqual(alpha["status"], "pending")
        self.assertTrue(self.finish(delivery_id, "alpha").accepted)

        # Interrupted active task is recovered after reopen; stale tokens and
        # duplicate claims are rejected without losing the delivery.
        beta_token = self.store.claim_task(
            delivery_id, "beta", owner=self.owner, authorized=True
        )
        self.store = self.fixture.open("work")
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            self.store.claim_task(delivery_id, "beta", owner=self.owner, authorized=True)
        recovered_token = self.store.claim_task(
            delivery_id, "beta", owner=self.owner, authorized=True, recovering=True
        )
        self.assertNotEqual(beta_token, recovered_token)
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            self.store.complete_task(
                delivery_id, "beta", beta_token, {"status": "completed"},
                owner=self.owner, authorized=True,
            )
        self.store.complete_task(
            delivery_id, "beta", recovered_token,
            {"status": "completed", "checks": {"beta regression": "passed"}},
            owner=self.owner, authorized=True,
        )
        self.assertTrue(
            self.store.accept_task(
                delivery_id, "beta", owner=self.owner, authorized=True
            ).accepted
        )
        counts = self.count(delivery_id)
        self.assertEqual(counts.recovered_tasks, 1)
        self.assertEqual(counts.duplicate_attempts, 3)
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("join",),
        )
        self.assertTrue(self.finish(delivery_id, "join").accepted)

        # Final independent review is required and missing before it is given.
        before_review = self.store.delivery_acceptance(
            delivery_id, owner=self.owner, authorized=True, branch=BRANCH, head=HEAD
        )
        self.assertEqual(before_review.status, "blocked")
        self.assertIn(gsd_recovery.Gap("review", "missing"), before_review.gaps)
        with self.assertRaises(PermissionError):
            self.store.record_review(
                delivery_id, reviewer=self.owner, status="approved",
                owner=self.owner, authorized=True,
            )
        self.store.record_review(
            delivery_id, reviewer="independent-reviewer", status="approved",
            owner=self.owner, authorized=True,
        )
        self.assertTrue(
            self.store.delivery_acceptance(
                delivery_id, owner=self.owner, authorized=True
            ).accepted
        )

        # Duplicate execution is suppressed and an interrupted claim blocks
        # blind retry until its external result is reconciled.
        calls = []
        def executor(value):
            calls.append(value)
            return {"artifact": value["artifact"], "written": True}
        first = self.store.run_effect(
            delivery_id, "report:1", {"artifact": "report.txt"}, executor,
            owner=self.owner, authorized=True,
        )
        self.assertEqual(first.state, "completed")
        replay = self.store.run_effect(
            delivery_id, "report:1", {"artifact": "report.txt"}, executor,
            owner=self.owner, authorized=True,
        )
        self.assertTrue(replay.duplicate)
        self.assertEqual(len(calls), 1)
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            self.store.run_effect(
                delivery_id, "report:1", {"artifact": "other.txt"}, executor,
                owner=self.owner, authorized=True,
            )
        claimed = self.store.claim_effect(
            delivery_id, "deploy:1", {"target": "fixture"}, owner=self.owner,
            authorized=True,
        )
        self.assertEqual(claimed.state, "claimed")
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            self.store.claim_effect(
                delivery_id, "deploy:1", {"target": "fixture"}, owner=self.owner,
                authorized=True,
            )
        reconciled = self.store.reconcile_effect(
            delivery_id, "deploy:1", {"ok": True}, owner=self.owner, authorized=True
        )
        self.assertEqual(reconciled.state, "completed")
        replay_claimed = self.store.run_effect(
            delivery_id, "deploy:1", {"target": "fixture"},
            lambda _value: (_ for _ in ()).throw(AssertionError("must not rerun")),
            owner=self.owner, authorized=True,
        )
        self.assertTrue(replay_claimed.duplicate)
        self.assertEqual(replay_claimed.result, {"ok": True})
        self.assertEqual(self.count(delivery_id).duplicate_effects, 3)
        with self.assertRaises(ValueError):
            self.store.claim_effect(
                delivery_id, "bad-secret", {"token": "do-not-store"},
                owner=self.owner, authorized=True,
            )

        # An unrelated edit is ignored and preserved. An approved file edit
        # invalidates only beta (writer) and join (reader), not alpha.
        unrelated = self.fixture.project / "notes.txt"
        unrelated.write_text("user's unrelated edit\n")
        (self.fixture.project / "src/beta.py").write_text("beta repaired v2\n")
        report = self.store.revalidate(
            delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD,
        )
        self.assertFalse(report.branch_changed)
        self.assertTrue(report.revision_changed)
        self.assertEqual(report.changed_files, ("src/beta.py",))
        self.assertEqual(report.invalidated, ("beta", "join"))
        self.assertEqual(report.preserved, ("alpha",))
        self.assertEqual(self.count(delivery_id).stale_evidence, 2)
        self.assertEqual(unrelated.read_text(), "user's unrelated edit\n")
        stale = self.store.delivery_acceptance(
            delivery_id, owner=self.owner, authorized=True
        )
        self.assertFalse(stale.accepted)
        self.assertIn("review", {gap.name for gap in stale.gaps})
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("beta",),
        )
        self.assertTrue(self.finish(delivery_id, "beta").accepted)
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("join",),
        )
        self.assertTrue(self.finish(delivery_id, "join").accepted)
        # Alpha remained accepted and was not rerun.
        current = self.store.get_delivery(delivery_id, owner=self.owner, authorized=True)
        alpha = next(row for row in current["tasks"] if row["id"] == "alpha")
        self.assertEqual(alpha["status"], "accepted")
        self.assertEqual(alpha["attempt"], 2)
        stale_review = self.store.delivery_acceptance(
            delivery_id, owner=self.owner, authorized=True
        )
        self.assertFalse(stale_review.accepted)
        self.assertIn(gsd_recovery.Gap("review", "stale-revision"), stale_review.gaps)
        self.store.record_review(
            delivery_id, reviewer="independent-reviewer", status="approved",
            owner=self.owner, authorized=True,
        )
        self.assertTrue(
            self.store.delivery_acceptance(
                delivery_id, owner=self.owner, authorized=True
            ).accepted
        )

        # A branch/head change invalidates all valid work even when files match.
        branch_report = self.store.revalidate(
            delivery_id, owner=self.owner, authorized=True,
            branch="feature/other", head="ffffffffffff",
        )
        self.assertTrue(branch_report.branch_changed)
        self.assertEqual(branch_report.invalidated, ("alpha", "beta", "join"))
        self.assertEqual(branch_report.preserved, ())
        self.assertEqual(self.count(delivery_id).stale_evidence, 5)
        stale_branch = self.store.delivery_acceptance(
            delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD,
        )
        self.assertFalse(stale_branch.accepted)
        self.assertIn(gsd_recovery.Gap("branch", "stale"), stale_branch.gaps)
        self.assertIn(gsd_recovery.Gap("task", "stale"), stale_branch.gaps)

    def test_repair_limit_and_denied_never_retry(self):
        delivery = self.store.create_delivery(
            quick_plan(), ["src/app.py"], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=False,
        )
        delivery_id = delivery["delivery_id"]
        token = self.store.claim_task(
            delivery_id, "fix", owner=self.owner, authorized=True
        )
        self.store.complete_task(
            delivery_id, "fix", token,
            {"status": "failed", "checks": {"regression passes": "failed"}},
            owner=self.owner, authorized=True,
        )
        self.store.repair_task(delivery_id, "fix", owner=self.owner, authorized=True)
        token = self.store.claim_task(
            delivery_id, "fix", owner=self.owner, authorized=True
        )
        self.store.complete_task(
            delivery_id, "fix", token,
            {"status": "failed", "checks": {"regression passes": "failed"}},
            owner=self.owner, authorized=True,
        )
        with self.assertRaises(ValueError):
            self.store.repair_task(delivery_id, "fix", owner=self.owner, authorized=True)

        denied = self.store.create_delivery(
            quick_plan("src/other.py"), ["src/other.py"], owner=self.owner,
            authorized=True, branch=BRANCH, head=HEAD, requires_review=False,
        )
        did = denied["delivery_id"]
        token = self.store.claim_task(
            did, "fix", owner=self.owner, authorized=True
        )
        self.store.complete_task(
            did, "fix", token, {"status": "denied"},
            owner=self.owner, authorized=True,
        )
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            self.store.repair_task(did, "fix", owner=self.owner, authorized=True)

    def test_ready_tasks_follow_gsd_waves_conflict_order_and_require_explicit_acceptance(self):
        plan = {
            "requirements": [{"id": "R1", "text": "serialize the shared path"}],
            "phases": [{
                "id": "phase-1",
                "tasks": [
                    {
                        "id": "first", "objective": "first write",
                        "requirements": ["R1"], "reads": [],
                        "writes": ["src/shared.py"], "checks": ["first check"],
                    },
                    {
                        "id": "second", "objective": "second write",
                        "requirements": ["R1"], "reads": [],
                        "writes": ["src/shared.py"], "checks": ["second check"],
                    },
                    {
                        "id": "reader", "objective": "read after writes",
                        "requirements": ["R1"], "reads": ["src/shared.py"],
                        "writes": [], "checks": ["reader check"],
                    },
                ],
            }],
        }
        approved = {"src/shared.py"}
        translated = gsd_waves.translate_plan(plan, approved)
        self.assertEqual(
            gsd_waves.waves(translated, approved),
            (("first",), ("second",), ("reader",)),
        )
        (self.fixture.project / "src/shared.py").write_text("v1\n")
        delivery = self.store.create_delivery(
            plan, ["src/shared.py"], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=False,
        )
        delivery_id = delivery["delivery_id"]
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("first",),
        )
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            self.store.claim_task(
                delivery_id, "second", owner=self.owner, authorized=True
            )
        token = self.store.claim_task(
            delivery_id, "first", owner=self.owner, authorized=True
        )
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            (),
        )
        self.store.complete_task(
            delivery_id, "first", token,
            {"status": "completed", "checks": {"first check": "passed"}},
            owner=self.owner, authorized=True,
        )
        not_accepted = self.store.delivery_acceptance(
            delivery_id, owner=self.owner, authorized=True
        )
        self.assertFalse(not_accepted.accepted)
        self.assertIn(gsd_recovery.Gap("task", "completed"), not_accepted.gaps)
        with self.assertRaises(gsd_recovery.RecoveryConflict) as raised:
            self.store.prepare_handoff(
                delivery_id, title="Too early", owner=self.owner, authorized=True
            )
        self.assertIn("task:completed", str(raised.exception))
        self.assertTrue(
            self.store.accept_task(
                delivery_id, "first", owner=self.owner, authorized=True
            ).accepted
        )
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("second",),
        )
        self.assertTrue(self.finish(delivery_id, "second").accepted)
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("reader",),
        )
        self.assertTrue(self.finish(delivery_id, "reader").accepted)
        self.assertTrue(
            self.store.delivery_acceptance(
                delivery_id, owner=self.owner, authorized=True
            ).accepted
        )

    def test_revalidation_cascades_to_dependents_with_disjoint_file_scopes(self):
        plan = {
            "requirements": [{"id": "R1", "text": "dependent delivery"}],
            "phases": [{
                "id": "phase-1",
                "tasks": [
                    {
                        "id": "producer", "objective": "write alpha",
                        "requirements": ["R1"], "reads": [],
                        "writes": ["src/alpha.py"], "checks": ["alpha check"],
                    },
                    {
                        "id": "consumer", "objective": "write beta after alpha",
                        "requirements": ["R1"], "reads": [],
                        "writes": ["src/beta.py"], "depends_on": ["producer"],
                        "checks": ["beta check"],
                    },
                ],
            }],
        }
        delivery = self.store.create_delivery(
            plan, ["src/alpha.py", "src/beta.py"], owner=self.owner,
            authorized=True, branch=BRANCH, head=HEAD, requires_review=False,
        )
        delivery_id = delivery["delivery_id"]
        self.assertTrue(self.finish(delivery_id, "producer").accepted)
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("consumer",),
        )
        self.assertTrue(self.finish(delivery_id, "consumer").accepted)
        unrelated = self.fixture.project / "notes.txt"
        unrelated.write_text("keep my unrelated edit\n")
        (self.fixture.project / "src/alpha.py").write_text("alpha changed\n")
        report = self.store.revalidate(
            delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD,
        )
        self.assertEqual(report.changed_files, ("src/alpha.py",))
        self.assertEqual(report.invalidated, ("producer", "consumer"))
        self.assertEqual(report.preserved, ())
        self.assertEqual(self.count(delivery_id).stale_evidence, 2)
        self.assertEqual(unrelated.read_text(), "keep my unrelated edit\n")
        stale = self.store.delivery_acceptance(
            delivery_id, owner=self.owner, authorized=True
        )
        self.assertFalse(stale.accepted)
        self.assertIn(gsd_recovery.Gap("task", "stale"), stale.gaps)
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("producer",),
        )
        self.assertTrue(self.finish(delivery_id, "producer").accepted)
        self.assertEqual(
            self.store.ready_tasks(delivery_id, owner=self.owner, authorized=True),
            ("consumer",),
        )
        self.assertTrue(self.finish(delivery_id, "consumer").accepted)
        self.assertTrue(
            self.store.delivery_acceptance(
                delivery_id, owner=self.owner, authorized=True
            ).accepted
        )

    def test_fresh_process_client_resumes_project_scoped_state(self):
        delivery = self.store.create_delivery(
            quick_plan(), ["src/app.py"], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=False,
        )
        delivery_id = delivery["delivery_id"]
        self.assertTrue(self.finish(delivery_id, "fix").accepted)
        unrelated = self.fixture.project / "notes.txt"
        unrelated.write_text("desktop keeps this\n")
        code = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(_GATEWAY)!r})\n"
            "import gsd_recovery\n"
            f"store = gsd_recovery.RecoveryStore({self.store.path!r}, "
            f"root={str(self.fixture.project)!r}, profile='work')\n"
            f"delivery = store.get_delivery({delivery_id!r}, "
            f"owner={self.owner!r}, authorized=True)\n"
            "print(json.dumps({\n"
            "  'statuses': [task['status'] for task in delivery['tasks']],\n"
            "  'profile': delivery['profile'],\n"
            "  'forge_enabled': delivery['forge_enabled'],\n"
            "  'project': delivery['project'],\n"
            "  'duplicate_attempts': delivery['counts'].duplicate_attempts,\n"
            "}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code],
            cwd=self.fixture.project,
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(self.fixture.base),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = json.loads(result.stdout)
        self.assertEqual(observed["statuses"], ["accepted"])
        self.assertEqual(observed["profile"], "work")
        self.assertFalse(observed["forge_enabled"])
        self.assertEqual(observed["project"], str(self.fixture.project))
        self.assertEqual(observed["duplicate_attempts"], 0)
        self.assertEqual(unrelated.read_text(), "desktop keeps this\n")


class HostedAdapterRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.store = self.fixture.open("personal")
        self.owner = OWNER
        self.calls = []
        self.publisher = fixture_publisher(self.publish)

    def accepted_handoff(self, *, with_review=True, prepare=True):
        delivery = self.store.create_delivery(
            quick_plan(), ["src/app.py"], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=True,
        )
        delivery_id = delivery["delivery_id"]
        token = self.store.claim_task(
            delivery_id, "fix", owner=self.owner, authorized=True
        )
        self.store.complete_task(
            delivery_id, "fix", token,
            {"status": "completed", "checks": {"regression passes": "passed"}},
            owner=self.owner, authorized=True,
        )
        self.assertTrue(self.store.accept_task(
            delivery_id, "fix", owner=self.owner, authorized=True
        ).accepted)
        if with_review:
            self.store.record_review(
                delivery_id, reviewer="independent-reviewer", status="approved",
                owner=self.owner, authorized=True,
            )
        if prepare:
            self.store.prepare_handoff(
                delivery_id, title="Reviewed handoff", owner=self.owner,
                authorized=True, risks=[],
                links=["https://github.com/acme/project/issues/456"],
            )
        return delivery_id

    def broker(self):
        return approvals.ApprovalBroker(
            approvals.Containment(str(self.fixture.project)),
            [{"action": "shell", "resource": "gh pr create", "effect": "allow"}],
        )

    def publish(self, payload):
        self.calls.append(payload)
        return {"number": 21, "url": "https://github.com/acme/project/pull/21",
                "head_oid": HEAD, "base_oid": BASE_OID}

    def test_tracker_entry_recovers_interrupted_publication_and_replay(self):
        delivery_id = self.accepted_handoff()
        class FakeTracker:
            repo = REMOTE
        tracker = FakeTracker()
        args = dict(tracker=tracker, project=self.fixture.project,
                    state_dir=self.fixture.state, profile="personal",
                    delivery_id=delivery_id, owner=self.owner, authorized=True,
                    branch=BRANCH, head=HEAD, title="Reviewed handoff",
                    broker=self.broker(), session_id="fixture", request_id="publish",
                    remote=REMOTE, base_oid=BASE_OID)
        def interrupt(payload):
            self.calls.append(payload)
            raise RuntimeError("connection lost after publication")
        with self.assertRaises(RuntimeError):
            tracker_updates.resume_gsd_handoff(forge=fixture_publisher(interrupt), **args)
        blocked = tracker_updates.resume_gsd_handoff(forge=self.publisher, **args)
        self.assertEqual((blocked.status, blocked.reason),
                         ("blocked", "publication-in-flight-reconcile"))
        with self.assertRaises(ValueError):
            tracker_updates.resume_gsd_handoff(
                forge=self.publisher,
                published_result={"number": 21, "url": "https://github.com/other/repo/pull/21",
                                  "head_oid": HEAD, "base_oid": BASE_OID},
                **args)
        pr = {"number": 21, "url": "https://github.com/acme/project/pull/21"}
        published_result = dict(pr, head_oid=HEAD, base_oid=BASE_OID)
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            tracker_updates.resume_gsd_handoff(
                forge=self.publisher, published_result=published_result,
                **dict(args, base_oid="f" * 40),
            )
        self.store = self.fixture.open("personal")
        after_conflict = tracker_updates.resume_gsd_handoff(forge=self.publisher, **args)
        self.assertEqual((after_conflict.status, after_conflict.reason, after_conflict.effect_token),
                         (blocked.status, blocked.reason, blocked.effect_token))
        recovered = tracker_updates.resume_gsd_handoff(
            forge=self.publisher, published_result=published_result, **args)
        self.assertEqual((recovered.status, recovered.pr), ("already_published", pr))
        replay = tracker_updates.resume_gsd_handoff(forge=self.publisher, **args)
        self.assertEqual((replay.status, replay.pr), ("already_published", pr))
        self.assertEqual(len(self.calls), 1)
        with self.assertRaises(ValueError):
            tracker_updates.resume_gsd_handoff(forge=self.publisher, **dict(args, remote="other/repo"))
        with self.assertRaises(PermissionError):
            tracker_updates.resume_gsd_handoff(forge=self.publisher, **dict(args, authorized=False))
        stale = tracker_updates.resume_gsd_handoff(
            forge=self.publisher, **dict(args, head="f" * 12))
        self.assertEqual((stale.status, stale.reason), ("blocked", "branch-stale"))
        self.assertEqual(len(self.calls), 1)

    def test_adapter_reports_recovery_and_refuses_stale_or_unreviewed_handoff(self):
        # No real publishing occurs: the callback is synthetic and local only.
        before = hosted_delivery_adapter.recovery_handoff_status(
            self.store, "missing", owner=self.owner, authorized=True,
        )
        self.assertEqual(before["status"], "blocked")
        self.assertEqual(
            before["publication_blocked_reason"], "delivery_unavailable"
        )

        delivery_id = self.accepted_handoff()
        stale = hosted_delivery_adapter.prepare_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            title="Reviewed handoff", changes=["Fix the app value"],
            risks=[],
            links=["https://github.com/acme/project/issues/456"],
            branch="feature/other", head=HEAD,
        )
        self.assertEqual(stale.status, "blocked")
        self.assertEqual(stale.reason, "branch-stale")
        self.assertIn(gsd_recovery.Gap("branch", "stale"), stale.gaps)

        branch_change = hosted_delivery_adapter.revalidate_delivery(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch="feature/other", head=HEAD,
        )
        self.assertTrue(branch_change.branch_changed)
        self.assertIn("fix", branch_change.invalidated)
        self.assertEqual(
            hosted_delivery_adapter.publish_reviewed_handoff(
                self.store, delivery_id, owner=self.owner, authorized=True,
                broker=self.broker(), session_id="stale-session",
                request_id="stale-publish",
                forge=self.publisher, remote=REMOTE, base_oid=BASE_OID,
                branch="feature/other", head=HEAD,
            ).reason,
            "delivery-not-accepted",
        )
        self.assertEqual(self.calls, [])

    def test_adapter_reviewed_handoff_reopens_and_never_republishes(self):
        delivery_id = self.accepted_handoff(prepare=False)
        status = hosted_delivery_adapter.recovery_handoff_status(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD,
        )
        self.assertEqual(status["next_action"], "prepare-handoff")
        self.assertFalse(status["handoff_prepared"])
        prepared = hosted_delivery_adapter.prepare_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            title="Reviewed handoff", changes=["Fix the app value"],
            risks=[], links=["https://github.com/acme/project/issues/456"],
            branch=BRANCH, head=HEAD,
        )
        self.assertEqual(prepared.status, "prepared")
        self.assertTrue(prepared.handoff["digest"])
        self.assertEqual(prepared.handoff["branch"], BRANCH)
        self.assertEqual(prepared.handoff["head"], HEAD)

        self.store = self.fixture.open("personal")
        reopened = hosted_delivery_adapter.recovery_handoff_status(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD,
        )
        self.assertEqual(reopened["next_action"], "publish-handoff")
        self.assertTrue(reopened["handoff_prepared"])
        published = hosted_delivery_adapter.publish_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            broker=self.broker(), session_id="reopen-session",
            request_id="publish-reviewed",
            forge=self.publisher, remote=REMOTE, base_oid=BASE_OID,
            branch=BRANCH, head=HEAD,
        )
        self.assertEqual(published.status, "published")
        self.assertEqual(published.reason, "approved-and-published")
        self.assertEqual(len(self.calls), 1)
        self.store = self.fixture.open("personal")
        replay = hosted_delivery_adapter.publish_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            broker=self.broker(), session_id="replay-session",
            request_id="publish-reviewed-replay",
            forge=self.publisher, remote=REMOTE, base_oid=BASE_OID,
            branch=BRANCH, head=HEAD,
        )
        self.assertEqual(replay.status, "already_published")
        self.assertEqual(replay.reason, "recorded-publication")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            hosted_delivery_adapter.recovery_handoff_status(
                self.store, delivery_id, owner=self.owner, authorized=True,
                branch=BRANCH, head=HEAD,
            )["next_action"],
            "already-published",
        )
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            hosted_delivery_adapter.publish_reviewed_handoff(
                self.store, delivery_id, owner=self.owner, authorized=True,
                broker=self.broker(), session_id="other-session",
                request_id="other-remote", forge=self.publisher,
                remote="acme/other", base_oid=BASE_OID, branch=BRANCH, head=HEAD,
            )
        self.assertEqual(len(self.calls), 1)

    def test_adapter_blocks_unreviewed_handoff_and_work_profile_publish(self):
        delivery_id = self.accepted_handoff(with_review=False, prepare=False)
        refused = hosted_delivery_adapter.prepare_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            title="Unreviewed handoff", changes=["Fix the app value"],
            risks=[], links=[],
        )
        self.assertEqual(refused.status, "blocked")
        self.assertEqual(refused.reason, "delivery-not-accepted")
        self.assertIn(gsd_recovery.Gap("review", "missing"), refused.gaps)

    def test_adapter_blocks_unreviewed_and_inflight_publication_safely(self):
        delivery_id = self.accepted_handoff(with_review=False, prepare=False)

        work = self.fixture.open("work")
        work_id = work.create_delivery(
            quick_plan(), ["src/app.py"], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=False,
        )["delivery_id"]
        token = work.claim_task(
            work_id, "fix", owner=self.owner, authorized=True
        )
        work.complete_task(
            work_id, "fix", token,
            {"status": "completed", "checks": {"regression passes": "passed"}},
            owner=self.owner, authorized=True,
        )
        self.assertTrue(work.accept_task(
            work_id, "fix", owner=self.owner, authorized=True
        ).accepted)
        work.prepare_handoff(
            work_id, title="Offline reviewed handoff", owner=self.owner,
            authorized=True,
        )
        offline = hosted_delivery_adapter.publish_reviewed_handoff(
            work, work_id, owner=self.owner, authorized=True,
            broker=self.broker(), session_id="work-session",
            request_id="work-publish", forge=self.publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(offline.status, "blocked")
        self.assertEqual(offline.reason, "forge-disabled-in-work-profile")
        self.assertEqual(self.calls, [])

    def test_adapter_resumes_interrupted_reviewed_handoff_without_duplicate_publication(self):
        delivery_id = self.accepted_handoff(prepare=False)
        self.store = self.fixture.open("personal")
        prepared = hosted_delivery_adapter.resume_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, title="Reviewed handoff",
            changes=["Fix the app value"], risks=[],
            links=["https://github.com/acme/project/issues/456"],
        )
        self.assertEqual(prepared.status, "prepared")
        self.assertTrue(prepared.handoff["digest"])
        self.assertEqual(self.calls, [])

        self.store = self.fixture.open("personal")
        interrupted_calls = []

        def interrupt(payload):
            interrupted_calls.append(payload)
            raise RuntimeError("simulated interruption after local approval")

        with self.assertRaises(RuntimeError):
            hosted_delivery_adapter.resume_reviewed_handoff(
                self.store, delivery_id, owner=self.owner, authorized=True,
                branch=BRANCH, head=HEAD, title="Reviewed handoff",
                broker=self.broker(), session_id="interrupt-session",
                request_id="interrupt-publish", forge=fixture_publisher(interrupt),
                remote=REMOTE, base_oid=BASE_OID,
            )
        self.assertEqual(len(interrupted_calls), 1)
        self.assertEqual(self.calls, [])

        self.store = self.fixture.open("personal")
        replay_calls = []

        def replay_publish(payload):
            replay_calls.append(payload)
            raise AssertionError("interrupted publication must not rerun")

        replay_forge = fixture_publisher(replay_publish)
        blocked = hosted_delivery_adapter.resume_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, title="Reviewed handoff",
            broker=self.broker(), session_id="recovery-session",
            request_id="blocked-replay", forge=replay_forge,
            remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(blocked.status, "blocked")
        self.assertEqual(blocked.reason, "publication-in-flight-reconcile")
        self.assertEqual(replay_calls, [])
        self.assertEqual(self.calls, [])

        self.store.reconcile_effect(
            delivery_id, "handoff:publish",
            {"number": 34, "url": "https://github.com/acme/project/pull/34",
             "head_oid": HEAD, "base_oid": BASE_OID},
            owner=self.owner, authorized=True,
        )
        self.store = self.fixture.open("personal")
        stale = hosted_delivery_adapter.resume_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head="ffffffffffff", title="Reviewed handoff",
            broker=self.broker(), session_id="stale-head-session",
            request_id="stale-head-publish", forge=replay_forge,
            remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(stale.status, "blocked")
        self.assertEqual(stale.reason, "branch-stale")
        self.assertIn(gsd_recovery.Gap("branch", "stale"), stale.gaps)
        self.assertEqual(replay_calls, [])
        self.assertEqual(self.calls, [])

        recovered = hosted_delivery_adapter.resume_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, title="Reviewed handoff",
            broker=self.broker(), session_id="recover-session",
            request_id="recover-publish", forge=replay_forge,
            remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(recovered.status, "already_published")
        self.assertEqual(recovered.reason, "recorded-publication")
        self.assertEqual(recovered.pr, {
            "number": 34,
            "url": "https://github.com/acme/project/pull/34",
        })
        self.assertEqual(replay_calls, [])
        self.store = self.fixture.open("personal")
        duplicate = hosted_delivery_adapter.resume_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, title="Reviewed handoff",
            broker=self.broker(), session_id="duplicate-session",
            request_id="duplicate-publish", forge=replay_forge,
            remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(duplicate.status, "already_published")
        self.assertEqual(replay_calls, [])
        self.assertEqual(self.calls, [])

    def test_adapter_resume_reconciles_published_result_idempotently_and_covers_stale_duplicates(self):
        delivery_id = self.accepted_handoff()
        interrupted_calls = []

        def interrupt_after_create(payload):
            interrupted_calls.append(payload)
            raise RuntimeError("simulated interruption after publication")

        with self.assertRaises(RuntimeError):
            hosted_delivery_adapter.resume_reviewed_handoff(
                self.store, delivery_id, owner=self.owner, authorized=True,
                branch=BRANCH, head=HEAD, title="Reviewed handoff",
                broker=self.broker(), session_id="reconcile-session",
                request_id="reconcile-publish", forge=fixture_publisher(interrupt_after_create),
                remote=REMOTE, base_oid=BASE_OID,
            )
        self.assertEqual(len(interrupted_calls), 1)
        pr = {"number": 41, "url": "https://github.com/acme/project/pull/41"}
        published_result = dict(pr, head_oid=HEAD, base_oid=BASE_OID)
        stale = hosted_delivery_adapter.resume_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch="feature/other", head=HEAD, title="Reviewed handoff",
            broker=self.broker(), session_id="stale-session",
            request_id="stale-reconcile", forge=self.publisher, remote=REMOTE, base_oid=BASE_OID,
            published_result=published_result,
        )
        self.assertEqual(stale.status, "blocked")
        self.assertEqual(stale.reason, "branch-stale")
        self.assertEqual(
            self.store.handoff_status(
                delivery_id, owner=self.owner, authorized=True
            )["publication_state"],
            "publishing",
        )
        self.store = self.fixture.open("personal")
        reconciled = hosted_delivery_adapter.resume_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, title="Reviewed handoff",
            broker=self.broker(), session_id="reconcile-session",
            request_id="reconcile-publish", forge=self.publisher, remote=REMOTE, base_oid=BASE_OID,
            published_result=published_result,
        )
        self.assertEqual(reconciled.status, "already_published")
        self.assertEqual(reconciled.reason, "recorded-publication")
        self.assertEqual(reconciled.pr, pr)
        self.assertEqual(self.calls, [])
        self.assertEqual(len(interrupted_calls), 1)
        self.store = self.fixture.open("personal")
        duplicate = hosted_delivery_adapter.resume_reviewed_handoff(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, title="Reviewed handoff",
            broker=self.broker(), session_id="duplicate-session",
            request_id="duplicate-reconcile", forge=self.publisher,
            remote=REMOTE, base_oid=BASE_OID, published_result=published_result,
        )
        self.assertEqual(duplicate.status, "already_published")
        self.assertEqual(duplicate.pr, pr)
        self.assertEqual(self.calls, [])
        self.assertEqual(len(interrupted_calls), 1)
        self.assertEqual(
            self.store.counts(
                delivery_id, owner=self.owner, authorized=True
            ).duplicate_effects,
            1,
        )
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            hosted_delivery_adapter.resume_reviewed_handoff(
                self.store, delivery_id, owner=self.owner, authorized=True,
                branch=BRANCH, head=HEAD, title="Reviewed handoff",
                broker=self.broker(), session_id="conflict-session",
                request_id="conflict-reconcile", forge=self.publisher,
                remote=REMOTE, base_oid=BASE_OID,
                published_result={
                    "number": 42,
                    "url": "https://github.com/acme/project/pull/42",
                    "head_oid": HEAD, "base_oid": BASE_OID,
                },
            )
        self.assertEqual(self.calls, [])
        stored = self.store.get_delivery(
            delivery_id, owner=self.owner, authorized=True
        )
        self.assertEqual(stored["publication"]["state"], "published")
        self.assertEqual(stored["publication"]["pr"], pr)


class IsolatedTracker:
    """In-memory fixture tracker for #91 reconciliation (no git, gh or network)."""

    def __init__(self, commit, issue_row, roadmap_row):
        self.repo = "acme/project"
        self.default_branch = "main"
        self.commit = commit
        self.rows = {
            91: dict(issue_row, updated_at="2026-12-01T00:00:00Z"),
            19: dict(roadmap_row, updated_at="2026-12-01T00:00:00Z"),
        }
        self.blobs = {}
        self.writes = []
        self.verifications = 0

    def api(self, endpoint, *, paginate=False, patch=None):
        issue = int(endpoint.rsplit("/", 1)[1])
        if patch is None:
            return dict(self.rows[issue])
        self.writes.append((issue, patch))
        self.rows[issue].update(patch, updated_at="2026-12-02T00:00:00Z")
        return dict(self.rows[issue])

    def verify_live_tip(self, expected):
        if expected != self.commit:
            raise AssertionError("tip mismatch")
        self.verifications += 1

    def issue_timeline(self, issue):
        return []

    def cross_references(self, issue, prs, *, timeline=None):
        return {91: {21}}[issue] & set(prs)

    def successful_checks(self, main):
        return {501}

    def git(self, *args, codes=(0,)):
        if args[:2] == ("ls-tree", "-z"):
            path = args[-1]
            oid = self.blobs.get(path)
            if oid is None:
                return subprocess.CompletedProcess(args, 0, b"", b"")
            data = f"100644 blob {oid}\t".encode() + os.fsencode(path) + b"\0"
            return subprocess.CompletedProcess(args, 0, data, b"")
        raise AssertionError(f"unexpected git command: {args}")

    def update_verified_body(self, issue, body):
        return self.api(f"issues/{issue}", patch={"body": body})

    def close_verified_issue(self, issue):
        return self.api(f"issues/{issue}", patch={"state": "closed", "state_reason": "completed"})


class HandoffAndPublicationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.store = self.fixture.open("personal")
        self.owner = OWNER

    def accepted_delivery(self, path="src/app.py", requires_review=True):
        delivery = self.store.create_delivery(
            quick_plan(path), [path], owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD, requires_review=requires_review,
        )
        delivery_id = delivery["delivery_id"]
        token = self.store.claim_task(
            delivery_id, "fix", owner=self.owner, authorized=True
        )
        self.store.complete_task(
            delivery_id, "fix", token,
            {"status": "completed", "checks": {"regression passes": "passed"}},
            owner=self.owner, authorized=True,
        )
        self.assertTrue(
            self.store.accept_task(
                delivery_id, "fix", owner=self.owner, authorized=True
            ).accepted
        )
        return delivery_id

    def broker(self, rules=()):
        return approvals.ApprovalBroker(
            approvals.Containment(str(self.fixture.project)), rules
        )

    def test_gaps_are_surfaced_before_handoff_and_once_approval_prevents_duplicate_pr(self):
        delivery_id = self.accepted_delivery()
        before_review = self.store.delivery_acceptance(
            delivery_id, owner=self.owner, authorized=True
        )
        self.assertFalse(before_review.accepted)
        self.assertIn(gsd_recovery.Gap("review", "missing"), before_review.gaps)
        with self.assertRaises(gsd_recovery.RecoveryConflict) as raised:
            self.store.prepare_handoff(
                delivery_id, title="Fix app", owner=self.owner, authorized=True
            )
        self.assertIn("review:missing", str(raised.exception))
        with self.assertRaises(PermissionError):
            self.store.record_review(
                delivery_id, reviewer=self.owner, status="approved",
                owner=self.owner, authorized=True,
            )
        self.store.record_review(
            delivery_id, reviewer="independent-reviewer", status="approved",
            owner=self.owner, authorized=True,
        )
        self.assertTrue(
            self.store.delivery_acceptance(
                delivery_id, owner=self.owner, authorized=True
            ).accepted
        )
        handoff = self.store.prepare_handoff(
            delivery_id, title="Fix the app value", owner=self.owner,
            authorized=True,
            changes=["Fix src/app.py"], risks=["Rollback is a single revert"],
            links=[OWNER_URL], related_issues=[455],
        )
        self.assertEqual(handoff["related_issues"], [455, 19])
        self.assertEqual(handoff["reconciliation"]["tracker_issue"], 91)
        self.assertEqual(handoff["reconciliation"]["roadmap_issue"], 19)
        self.assertIn("- Fix src/app.py", handoff["body"])
        self.assertIn("regression passes", handoff["body"])
        self.assertIn("Rollback is a single revert", handoff["body"])
        self.assertIn("- Related issue #455", handoff["body"])
        self.assertNotIn("Closes #455", handoff["body"])
        self.assertIn("- Roadmap #19", handoff["body"])
        self.assertIn("#91 tracker reconciliation required after merge", handoff["body"])
        self.assertEqual(
            self.store.prepare_handoff(
                delivery_id, title="Fix the app value", owner=self.owner,
                authorized=True,
                changes=["Fix src/app.py"], risks=["Rollback is a single revert"],
                links=[OWNER_URL], related_issues=[455],
            )["digest"],
            handoff["digest"],
        )

        published = []
        def publish(payload):
            published.append(payload)
            return {
                "number": 7,
                "url": "https://github.com/acme/project/pull/7",
                "head_oid": HEAD, "base_oid": BASE_OID,
            }
        publisher = fixture_publisher(publish)
        broker = self.broker()
        waiting = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=broker,
            session_id="desktop-session", request_id="publish-once",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(waiting.status, "approval_required")
        self.assertEqual(published, [])
        # A restart between requesting and resolving approval preserves the
        # pending marker and continues from the same approval decision.
        self.store = self.fixture.open("personal")
        decision_id = waiting.approval["decision_id"]
        resolved = broker.resolve(decision_id, "allow_once")
        self.assertEqual(resolved.scope, "once")
        result = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=broker,
            session_id="desktop-session", request_id="publish-once",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(result.status, "published")
        self.assertEqual(result.approval["outcome"], "allow")
        self.assertEqual(result.approval["scope"], "once")
        self.assertEqual(result.pr, {
            "number": 7,
            "url": "https://github.com/acme/project/pull/7",
        })
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["head"], BRANCH)
        self.assertIn("Related issue #455", published[0]["body"])
        records_before = len(broker.decision_records())
        replay = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=broker,
            session_id="desktop-session", request_id="publish-replay",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(replay.status, "already_published")
        self.assertEqual(replay.pr, result.pr)
        self.assertEqual(len(published), 1)
        self.assertEqual(len(broker.decision_records()), records_before)
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            self.store.prepare_handoff(
                delivery_id, title="A different title", owner=self.owner,
                authorized=True,
            )
        with self.assertRaises(gsd_recovery.RecoveryConflict):
            self.store.publish_handoff(
                delivery_id, owner=self.owner, authorized=True, broker=broker,
                session_id="desktop-session", request_id="publish-other-remote",
                forge=publisher, remote="acme/other", base_oid=BASE_OID,
            )

    def test_client_restart_handoff_publishes_one_pr_and_hands_to_isolated_tracker(self):
        # An isolated completion of a restarted personal-profile handoff: the
        # accepted handoff is published once (synthetic callback), then #91/#19
        # reconciliation runs against an in-memory tracker with no Forge writes
        # on replay.
        delivery_id = self.accepted_delivery()
        self.store.record_review(
            delivery_id, reviewer="independent-reviewer", status="approved",
            owner=self.owner, authorized=True,
        )
        prepared = self.store.prepare_handoff(
            delivery_id, title="Fix the app value", owner=self.owner,
            authorized=True, risks=["Tracker reconciliation follows merge"],
            links=["https://github.com/acme/project/issues/456"],
        )
        self.assertIn("#91 tracker reconciliation required after merge", prepared["body"])
        self.assertEqual(prepared["reconciliation"]["tracker_issue"], 91)

        # Restart the client before publication; status is read-only.
        self.store = self.fixture.open("personal")
        before = Path(self.store.path).read_bytes()
        status = gsd_recovery.recovery_status(
            self.store, delivery_id, owner=self.owner, authorized=True,
            branch=BRANCH, head=HEAD,
        )
        self.assertTrue(status["publication_allowed"])
        self.assertEqual(status["next_action"], "publish-handoff")
        self.assertEqual(Path(self.store.path).read_bytes(), before)

        broker = self.broker()
        calls = []
        def publish(payload):
            calls.append(payload)
            return {"number": 21, "url": "https://github.com/acme/project/pull/21",
                    "head_oid": HEAD, "base_oid": BASE_OID}

        publisher = fixture_publisher(publish)
        waiting = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=broker,
            session_id="restart-session", request_id="restart-publish",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(waiting.status, "approval_required")
        self.assertEqual(calls, [])
        # A further restart preserves the pending approval marker.
        self.store = self.fixture.open("personal")
        again = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=broker,
            session_id="restart-session", request_id="restart-publish",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(again.status, "approval_required")
        broker.resolve(waiting.approval["decision_id"], "allow_once")
        self.store = self.fixture.open("personal")
        published = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=broker,
            session_id="restart-session", request_id="restart-publish",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(published.status, "published")
        self.assertEqual(published.pr["number"], 21)
        self.assertEqual(len(calls), 1)
        self.store = self.fixture.open("personal")
        replay = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=broker,
            session_id="restart-replay", request_id="restart-replay",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(replay.status, "already_published")
        self.assertEqual(len(calls), 1)

        # Approved handoff to #91: reconcile an isolated tracker against the
        # verified merged PR and reviewed criteria. Replay never writes again.
        opencode = "src/app.py"
        fake_commit = "a" * 40
        blob_oid = "b" * 40
        tracker = IsolatedTracker(
            fake_commit,
            {"number": 91, "title": "Tracker", "state": "open",
             "body": "- [ ] Acceptance met\n"},
            {"number": 19, "title": "Roadmap", "state": "open",
             "body": f"Plans\n{tracker_updates.START}\nold\n{tracker_updates.END}\n"},
        )
        tracker.blobs = {opencode: blob_oid, "test_app.py": blob_oid}
        criterion = {
            "id": "c1", "description": "Acceptance met", "status": "met",
            "note": "verified fixture", "implementation": {opencode: blob_oid},
            "tests": {"test_app.py": blob_oid}, "checks": [501],
        }
        review = {
            "repo": "acme/project",
            "main_sha": fake_commit,
            "reviewer": "independent-reviewer",
            "issues": [{
                "number": 91,
                "snapshot": issue_snapshot(tracker.rows[91])["snapshot"],
                "complete": True,
                "related_prs": [21],
                "criteria": [criterion],
            }],
        }
        merges = [{"number": 21, "merge_sha": fake_commit}]
        directory = self.fixture.base / "tracker-state"
        directory.mkdir(mode=0o700)
        evidence = directory / f"evidence-{fake_commit}.json"
        evidence.write_text(json.dumps(review))
        evidence.chmod(0o600)
        status_state = {}

        def publish_journal(path, data):
            path.write_text(json.dumps(data))
            path.chmod(0o600)

        first = tracker_updates.reconcile(
            tracker, directory, fake_commit, merges, status_state,
            apply=True, publish=publish_journal,
        )
        self.assertEqual(first["result"], "applied")
        self.assertEqual([issue for issue, _ in tracker.writes], [91, 19])
        self.assertEqual(tracker.rows[91]["body"], "- [x] Acceptance met\n")
        self.assertIn("PR #21 at", tracker.rows[19]["body"])
        writes_after_first = list(tracker.writes)
        replay_tracker = tracker_updates.reconcile(
            tracker, directory, fake_commit, merges, status_state,
            apply=True, publish=publish_journal,
        )
        self.assertEqual(replay_tracker["result"], "replayed")
        self.assertEqual(tracker.writes, writes_after_first)
        self.assertEqual(len(calls), 1)

    def test_manual_denial_and_crashed_publication_are_replay_safe(self):
        denied_id = self.accepted_delivery()
        self.store.record_review(
            denied_id, reviewer="independent-reviewer", status="approved",
            owner=self.owner, authorized=True,
        )
        self.store.prepare_handoff(
            denied_id, title="Denied publication", owner=self.owner, authorized=True
        )
        broker = self.broker()
        published = []
        publisher = fixture_publisher(published.append)
        waiting = self.store.publish_handoff(
            denied_id, owner=self.owner, authorized=True, broker=broker,
            session_id="reject-session", request_id="reject-request",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(waiting.status, "approval_required")
        broker.resolve(waiting.approval["decision_id"], "reject")
        self.store = self.fixture.open("personal")
        denied = self.store.publish_handoff(
            denied_id, owner=self.owner, authorized=True, broker=broker,
            session_id="reject-session", request_id="reject-request",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(denied.status, "denied")
        self.assertEqual(published, [])
        repeated = self.store.publish_handoff(
            denied_id, owner=self.owner, authorized=True, broker=broker,
            session_id="reject-session", request_id="reject-request-2",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(repeated.status, "denied")
        self.assertEqual(published, [])

        crash_id = self.accepted_delivery("src/crash.py")
        self.store.record_review(
            crash_id, reviewer="independent-reviewer", status="approved",
            owner=self.owner, authorized=True,
        )
        self.store.prepare_handoff(
            crash_id, title="Crash-safe publication", owner=self.owner,
            authorized=True,
        )
        allowed = self.broker([{
            "action": "shell", "resource": "gh pr create", "effect": "allow",
        }])
        calls = []
        def crash_after_create(payload):
            calls.append(payload)
            raise RuntimeError("connection lost after the Forge accepted the PR")
        crash_publisher = fixture_publisher(crash_after_create)
        with self.assertRaises(RuntimeError):
            self.store.publish_handoff(
                crash_id, owner=self.owner, authorized=True, broker=allowed,
                session_id="allow-session", request_id="crash-request",
                forge=crash_publisher, remote=REMOTE, base_oid=BASE_OID,
            )
        self.assertEqual(len(calls), 1)
        self.store = self.fixture.open("personal")
        blocked = self.store.publish_handoff(
            crash_id, owner=self.owner, authorized=True, broker=allowed,
            session_id="allow-session", request_id="crash-request",
            forge=crash_publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(blocked.status, "blocked")
        self.assertEqual(blocked.reason, "publication-in-flight-reconcile")
        self.assertEqual(len(calls), 1)
        self.store.reconcile_effect(
            crash_id, "handoff:publish",
            {"number": 9, "url": "https://github.com/acme/project/pull/9",
             "head_oid": HEAD, "base_oid": BASE_OID},
            owner=self.owner, authorized=True,
        )
        self.store = self.fixture.open("personal")
        recovered = self.store.publish_handoff(
            crash_id, owner=self.owner, authorized=True, broker=allowed,
            session_id="allow-session", request_id="crash-replay",
            forge=crash_publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(recovered.status, "already_published")
        self.assertEqual(recovered.pr, {
            "number": 9,
            "url": "https://github.com/acme/project/pull/9",
        })
        self.assertEqual(len(calls), 1)
        stored = self.store.get_delivery(crash_id, owner=self.owner, authorized=True)
        self.assertEqual(stored["publication"]["state"], "published")
        self.assertEqual(stored["publication"]["pr"]["number"], 9)

    def test_durable_denial_is_final_across_restart_and_fresh_broker(self):
        delivery_id = self.accepted_delivery(requires_review=False)
        self.store.prepare_handoff(
            delivery_id, title="Denied publication", owner=self.owner, authorized=True
        )
        broker = self.broker()
        published = []
        publisher = fixture_publisher(published.append)
        waiting = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=broker,
            session_id="deny-session", request_id="deny-request",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(waiting.status, "approval_required")
        broker.resolve(waiting.approval["decision_id"], "reject")
        self.store = self.fixture.open("personal")
        denied = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=broker,
            session_id="deny-session", request_id="deny-request",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(denied.status, "denied")
        self.assertEqual(published, [])
        self.store = self.fixture.open("personal")
        fresh_broker = self.broker()
        replay = self.store.publish_handoff(
            delivery_id, owner=self.owner, authorized=True, broker=fresh_broker,
            session_id="after-restart", request_id="after-restart",
            forge=publisher, remote=REMOTE, base_oid=BASE_OID,
        )
        self.assertEqual(replay.status, "denied")
        self.assertEqual(published, [])
        self.assertEqual(fresh_broker.decision_records(), [])

    def test_new_publication_refuses_an_unbound_publisher_before_approval(self):
        delivery_id = self.accepted_delivery(requires_review=False)
        self.store.prepare_handoff(delivery_id, title="Fix app", owner=self.owner, authorized=True)
        broker = self.broker()
        calls = []
        for publisher, base_oid in (
            (calls.append, None),
            (calls.append, BASE_OID),
            (fixture_publisher(calls.append), None),
        ):
            with self.subTest(publisher=publisher, base_oid=base_oid):
                result = self.store.publish_handoff(
                    delivery_id, owner=self.owner, authorized=True, broker=broker,
                    session_id="unbound-session", request_id="unbound-publish",
                    forge=publisher, remote=REMOTE, base_oid=base_oid,
                )
                self.assertEqual((result.status, result.reason),
                                 ("blocked", "revision-bound-publisher-required"))
                self.assertFalse(broker.decision_records())
                self.assertFalse(calls)
                saved = self.store.get_delivery(delivery_id, owner=self.owner, authorized=True)
                self.assertIsNone(saved["publication"])

    def test_validation_project_scope_and_tooling_registration(self):
        delivery_id = self.accepted_delivery("src/app.py", requires_review=False)
        with self.assertRaises(ValueError):
            self.store.prepare_handoff(
                delivery_id, title="Bad link", owner=self.owner, authorized=True,
                links=["https://user:token@example.invalid/secret"],
            )
        with self.assertRaises(ValueError):
            self.store.prepare_handoff(
                delivery_id, title="Bad risk", owner=self.owner, authorized=True,
                risks=["line one\nline two"],
            )
        with self.assertRaises(ValueError):
            self.store.publish_handoff(
                delivery_id, owner=self.owner, authorized=True,
                broker=self.broker(), session_id="s", request_id="r",
                forge=lambda payload: {}, remote="https://user:pass@github.com/a/b",
            )
        with self.assertRaises(PermissionError):
            self.store.get_delivery(
                delivery_id, owner="not-owner", authorized=True
            )
        store_again = gsd_recovery.open_project_store(
            self.fixture.state, self.fixture.project, profile="personal"
        )
        self.assertEqual(store_again.path, self.store.path)
        self.assertTrue(tooling_changes.affects_cli("gateway/gsd_recovery.py"))
        self.assertTrue(tooling_changes.affects_cli("gateway/test_gsd_recovery.py"))
        self.assertTrue(tooling_changes.affects_cli("docs/gsd_recovery.md"))
        self.assertTrue(
            tooling_changes.affects_cli("gateway/opencode/test_gsd_recovery_integration.py")
        )


if __name__ == "__main__":
    unittest.main()
