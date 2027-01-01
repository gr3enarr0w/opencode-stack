"""Frozen issue acceptance across existing GSD and tracker recovery boundaries."""
from collections import Counter
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import acceptance_checklist as checklist
from gsd_recovery import RecoveryConflict, open_project_store
from gsd_waves import _dispatch_module, translate_plan, waves
from reconcile_tracker import ReconcileError, Reconciliation, Tracker, parse_review
from review_after_merge import publish
from tracker_updates import END, START, deposit_frozen_acceptance, reconcile


REPO = "acme/checklist"
OWNER = "operator"
BRANCH = "main"
PR = 17
ISSUE = {
    "number": 560, "state": "open", "title": "Tracked fixture",
    "updated_at": "2026-12-30T18:33:19Z",
    "body": (
        "## Acceptance criteria\n"
        "- [ ] The alpha regression passes.\n"
        "- [ ] The beta regression passes.\n"
        "- [ ] Desktop independently confirms the result.\n"
        "\n## Verification\n- Do not import this as a fourth criterion.\n"
    ),
}
ALPHA = ["src/alpha.py", "tests/check.py"]
BETA = ["src/beta.py", "tests/check.py"]
GUI = ["docs/ui.md", "tests/check.py"]
APPROVED = set(ALPHA + BETA + GUI)


def evidence(source, surface="unit", version=None):
    return {"source": source, "surface": surface, "version": version, "service": None}


def git(project, *args):
    return subprocess.run(["git", "-C", str(project), *args], capture_output=True,
                          text=True, check=True, timeout=15).stdout.strip()


class FixtureTracker(Tracker):
    def __init__(self, project, issue=ISSUE):
        super().__init__(REPO, project)
        self.rows = {
            issue["number"]: dict(issue),
            19: {"number": 19, "state": "open", "title": "Roadmap",
                 "body": f"{START}\nold\n{END}\n", "updated_at": issue["updated_at"]},
        }
        self.writes = []
        self.write_denied = False
        self.tip = git(project, "rev-parse", "HEAD")

    def api(self, endpoint, *, paginate=False, patch=None):
        number = int(endpoint.split("/")[1])
        if patch is not None:
            if self.write_denied:
                raise PermissionError("synthetic tracker denied write")
            self.writes.append((number, patch))
            self.rows[number].update(patch, updated_at="2026-12-31T01:00:00Z")
        return dict(self.rows[number])

    def merges(self):
        return [{"number": PR, "merge_sha": self.tip}]

    def verify_main(self, expected=None):
        self.verify_live_tip(expected)
        return self.tip

    def verify_live_tip(self, expected):
        if self.tip != expected or self.tip != git(self.checkout, "rev-parse", "HEAD"):
            raise ReconcileError("tracker tip moved")

    def issue_timeline(self, issue):
        return []

    def cross_references(self, issue, merges, *, timeline=None):
        return {PR} & set(merges)

    def successful_checks(self, main):
        self.verify_live_tip(main)
        return {501, 502, 503}

    def update_verified_body(self, issue, body):
        return self.api(f"issues/{issue}", patch={"body": body})

    def close_verified_issue(self, issue):
        return self.api(f"issues/{issue}", patch={"state": "closed", "state_reason": "completed"})


class Fixture:
    def __init__(self, root):
        self.root = root.resolve()
        self.project = self.root / "project"
        self.project.mkdir(exist_ok=True)
        self.state = self.root / "recovery"
        self.state.mkdir(mode=0o700)
        git(self.project, "init", "--quiet", "--initial-branch=main")
        git(self.project, "config", "user.email", "fixture@example.invalid")
        git(self.project, "config", "user.name", "Acceptance fixture")
        for path in sorted(APPROVED):
            (self.project / path).parent.mkdir(exist_ok=True)
            (self.project / path).write_text("initial\n")
        self.base = self.commit("approved base")
        self.issue = dict(ISSUE)
        self.frozen = self.freeze()
        self.checklist_id = self.store().freeze_acceptance(self.frozen, owner=OWNER, authorized=True)

    def freeze(self, issue=None):
        return checklist.freeze_issue(REPO, issue or self.issue, [
            {"line": 2, "check": "alpha check", "expected": "alpha output 7", "paths": ALPHA,
             "depends_on": [], "evidence": [evidence("alpha-test")]},
            {"line": 3, "check": "beta check", "expected": "beta output 7", "paths": BETA,
             "depends_on": [], "evidence": [evidence("beta-test")]},
            {"line": 4, "check": "client observation", "expected": "shows 7", "paths": GUI,
             "depends_on": [2, 3], "evidence": [
                 evidence("tui", "installed_tui", "2.7.0"),
                 evidence("desktop", "real_desktop_gui", "2.7.0"),
             ]},
        ], {"kind": "dependent_change", "dependencies": ["alpha", "beta"]}, base=self.base)

    def store(self):
        return open_project_store(self.state, self.project)

    def commit(self, message):
        git(self.project, "add", "--all")
        git(self.project, "commit", "--quiet", "-m", message)
        return git(self.project, "rev-parse", "HEAD")

    def target(self):
        return checklist.inspect_target(self.project, self.frozen, "HEAD")

    def review(self, specs, *, previous=None, proof=False):
        target = self.target()
        report = {"reviewer": "independent-bmad", "revision": target.revision,
                  "diff_digest": target.diff_digest, "observation": "read the actual fixture diff",
                  "receipts": list(previous or ())}
        for index, source, status, observation in specs:
            row = self.frozen["criteria"][index]
            need = next(need for need in row["evidence"] if need["source"] == source)
            report["receipts"].append(dict(
                need, criterion=row["id"], status=status, observation=observation,
                artifact=checklist.digest([source, observation]),
                scope=target.scopes[row["id"]], revision=target.revision,
            ))
        if proof:
            report["tracker_proof"] = {
                row["id"]: {"implementation": [row["paths"][0]], "tests": ["tests/check.py"],
                            "checks": [501 + index]}
                for index, row in enumerate(self.frozen["criteria"])
            }
        return report

    def record(self, report):
        return self.store().record_checklist_review(
            self.checklist_id, self.issue, report, owner=OWNER, authorized=True,
        )

    def status(self):
        frozen, target, report = self.store().acceptance_checklist_state(
            self.checklist_id, owner=OWNER, authorized=True,
        )
        return checklist.evaluate(frozen, target, report)

    def plan(self):
        requirements, tasks = [], []
        for index, (name, row) in enumerate(zip(("alpha", "beta", "parity"), self.frozen["criteria"])):
            requirements.append({"id": row["id"], "text": row["text"]})
            tasks.append({
                "id": name, "objective": row["text"], "requirements": [row["id"]],
                "writes": row["paths"][:1] if index < 2 else [],
                "reads": row["paths"][1:] if index < 2 else row["paths"],
                "depends_on": ["alpha", "beta"] if index == 2 else [],
                "checks": [row["check"]], "expected_result": row["expected"],
            })
        return {"requirements": requirements, "tracked_acceptance": self.frozen,
                "phases": [{"id": "work", "tasks": tasks}]}


class AcceptanceChecklistTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="acceptance-checklist-")
        self.addCleanup(temp.cleanup)
        self.fixture = Fixture(Path(temp.name))

    def test_source_revision_and_ids_survive_import_and_reject_scope_changes(self):
        fixture = self.fixture
        duplicate = fixture.freeze(dict(fixture.issue, number=561))
        self.assertEqual(fixture.frozen["criteria"][0]["text"], duplicate["criteria"][0]["text"])
        self.assertNotEqual(fixture.frozen["criteria"][0]["id"], duplicate["criteria"][0]["id"])
        self.assertEqual(len(fixture.frozen["criteria"]), 3)
        changed = dict(fixture.issue, body=fixture.issue["body"].replace("alpha", "changed alpha"))
        with self.assertRaisesRegex(checklist.ChecklistConflict, "issue revision"):
            checklist.require_current_issue(fixture.frozen, changed)
        with self.assertRaisesRegex(checklist.ChecklistConflict, "issue revision"):
            fixture.store().record_checklist_review(
                fixture.checklist_id, changed, fixture.review([]), owner=OWNER, authorized=True,
            )
        with self.assertRaisesRegex(RecoveryConflict, "owner"):
            fixture.store().acceptance_checklist_state(
                fixture.checklist_id, owner="someone-else", authorized=True,
            )

    def test_ordinary_wrapped_and_duplicate_bullets_are_distinct_sources(self):
        fixture = self.fixture
        issue = dict(fixture.issue, body=(
            "## Acceptance\n- First criterion can wrap\n  on the next line.\n"
            "- First criterion can wrap on the next line.\n"
            "- Final observation.\n\n## Verification\n- Separate instructions.\n"
        ))
        frozen = checklist.freeze_issue(REPO, issue, [
            {"line": line, "check": "return expected outcome", "expected": "passes",
             "paths": ALPHA, "depends_on": [], "evidence": [evidence("unit")]}
            for line in (2, 4, 5)
        ], {"kind": "bounded_fix"}, base=fixture.base)
        first, second = frozen["criteria"][:2]
        self.assertEqual(first["text"], second["text"])
        self.assertNotEqual(first["id"], second["id"])
        checklist.require_current_issue(frozen, issue)

    def test_direct_and_quick_use_existing_route_and_do_not_dispatch_waves(self):
        fixture = self.fixture
        advice = checklist.freeze_issue(REPO, fixture.issue, [], {"kind": "advice"}, base=fixture.base)
        self.assertEqual(advice["route"], "advice")
        self.assertNotIn("criteria", advice)
        issue = dict(fixture.issue, body="## Acceptance\n- One bounded edit\n")
        bindings = [{"line": 2, "check": "verify edit", "expected": "one edit",
                     "paths": ALPHA, "depends_on": [], "evidence": [evidence("check")]}]
        for route in ("direct", "gsd_quick"):
            with self.subTest(route=route):
                result = checklist.freeze_issue(
                    REPO, issue, bindings, {"kind": "bounded_fix", "delivery": route}, base=fixture.base,
                )
                self.assertEqual(result["route"], route)
                ident = fixture.store().freeze_acceptance(result, owner=OWNER, authorized=True)
                self.assertEqual(fixture.store().acceptance_checklist_state(
                    ident, owner=OWNER, authorized=True,
                )[0], result)

    def test_existing_approved_bindings_resolve_repeat_intake(self):
        from opencode.acceptance_checklist_cli import main

        fixture = self.fixture
        tracker = FixtureTracker(fixture.project, fixture.issue)
        owner = pwd.getpwuid(os.getuid()).pw_name
        checklist_id = fixture.store().freeze_acceptance(fixture.frozen, owner=owner, authorized=True)
        intake = fixture.root / "reuse-intake.json"
        intake.write_text(json.dumps({
            "request": {"kind": "dependent_change", "dependencies": ["alpha", "beta"]},
            "repo": REPO, "issue": 560, "reuse_checklist_id": checklist_id,
        }))
        args = ["--project", str(fixture.project), "--state-dir", str(fixture.state), "intake", str(intake)]
        stdout, stderr = io.StringIO(), io.StringIO()
        self.assertEqual(main(args, stdout=stdout, stderr=stderr, tracker_factory=lambda *_: tracker), 0)
        self.assertEqual(json.loads(stdout.getvalue()), {"checklist_id": checklist_id, "frozen": fixture.frozen})
        tracker.rows[560]["body"] += "new issue scope\n"
        self.assertEqual(main(args, stdout=io.StringIO(), stderr=stderr, tracker_factory=lambda *_: tracker), 3)
        self.assertIn("issue revision", stderr.getvalue())

    def test_frozen_acceptance_controls_gsd_waves_and_targeted_repair(self):
        fixture = self.fixture
        tasks = translate_plan(fixture.plan(), APPROVED)
        self.assertEqual(waves(tasks, APPROVED), (("alpha", "beta"), ("parity",)))
        conflict = fixture.plan()
        conflict["phases"][0]["tasks"][1]["writes"].append(ALPHA[0])
        translated = translate_plan(conflict, APPROVED)
        self.assertEqual(waves(translated, APPROVED), (("alpha",), ("beta",), ("parity",)))
        omitted = fixture.plan()
        omitted["phases"][0]["tasks"][2]["depends_on"] = ["alpha"]
        with self.assertRaisesRegex(checklist.ChecklistConflict, "omits a frozen acceptance dependency"):
            translate_plan(omitted, APPROVED)
        store = fixture.store()
        recovery = store.create_delivery(
            fixture.plan(), sorted(APPROVED), owner=OWNER, authorized=True,
            branch=BRANCH, head=fixture.base,
        )
        delivery_id = recovery["delivery_id"]
        authority = {"owner": OWNER, "authorized": True}
        with self.assertRaisesRegex(RecoveryConflict, "tracked acceptance scope changed"):
            store.require_delivery_checklist(delivery_id, None, **authority)
        counts = Counter()

        def run(task_id, check_name, passed):
            current = fixture.store()  # Fresh process-equivalent transaction boundary.
            token = current.claim_task(delivery_id, task_id, **authority)
            counts[task_id] += 1
            outcome = {"status": "completed" if passed else "failed",
                       "checks": {check_name: "passed" if passed else "failed"}}
            if not passed:
                outcome["failed_checks"] = [check_name]
            current.complete_task(delivery_id, task_id, token, outcome, **authority)
            if passed:
                self.assertTrue(current.accept_task(delivery_id, task_id, **authority).accepted)

        run("alpha", "alpha check", True)
        run("beta", "beta check", False)
        self.assertEqual(fixture.store().ready_tasks(delivery_id, **authority), ())
        fixture.store().repair_task(delivery_id, "beta", **authority)
        self.assertEqual(fixture.store().ready_tasks(delivery_id, **authority), ("beta",))
        run("beta", "beta check", True)
        run("parity", "client observation", True)
        self.assertEqual(counts, {"alpha": 1, "beta": 2, "parity": 1})
        acceptance = fixture.store().delivery_acceptance(delivery_id, **authority)
        self.assertFalse(acceptance.accepted)
        self.assertTrue(any(gap.reason == "tracked-acceptance-unverified" for gap in acceptance.gaps))

    def test_review_preserves_alpha_when_beta_is_fixed_and_rejects_wrong_desktop_surface(self):
        fixture = self.fixture
        (fixture.project / ALPHA[0]).write_text("alpha = 7\n")
        (fixture.project / BETA[0]).write_text("beta = 8\n")
        fixture.commit("alpha passes, beta fails")
        first = fixture.review([(0, "alpha-test", "pass", "got alpha 7"),
                                (1, "beta-test", "fail", "expected beta 7; got 8")])
        statuses = fixture.record(first)
        self.assertEqual([row["status"] for row in statuses], ["pass", "fail", "blocked"])
        self.assertEqual(statuses[1]["failed"], ["expected beta 7; got 8"])
        unchanged = deepcopy(first)
        unchanged["observation"] = "changed only the wording of the attestation"
        with self.assertRaisesRegex(checklist.ChecklistConflict, "unchanged review retry"):
            fixture.record(unchanged)
        stale = first["receipts"][1]
        (fixture.project / BETA[0]).write_text("beta = 7\n")
        fixture.commit("repair only beta")
        self.assertEqual(fixture.status()[0]["reusable_receipts"], ["alpha-test"])
        self.assertEqual(fixture.status()[1]["missing"], ["beta-test"])
        with self.assertRaisesRegex(ValueError, "current criterion scope"):
            fixture.record(fixture.review([], previous=[stale]))
        first_good = fixture.review([(1, "beta-test", "pass", "got beta 7"),
                                    (2, "tui", "pass", "installed terminal displayed seven")])
        statuses = fixture.record(first_good)
        self.assertEqual([row["status"] for row in statuses], ["pass", "pass", "unverified"])
        self.assertEqual(statuses[2]["missing"], ["desktop"])
        wrong = fixture.review([(2, "desktop", "pass", "terminal fixture only")])
        wrong["receipts"][0]["surface"] = "terminal_fixture"
        with self.assertRaisesRegex(checklist.ChecklistConflict, "required surface"):
            fixture.record(wrong)
        wrong = fixture.review([(2, "desktop", "pass", "older Desktop observation")])
        wrong["receipts"][0]["version"] = "2.6.7"
        with self.assertRaisesRegex(checklist.ChecklistConflict, "required surface"):
            fixture.record(wrong)
        wrong["reviewer"] = OWNER
        with self.assertRaisesRegex(PermissionError, "independent reviewer"):
            fixture.record(wrong)

    def test_independent_regression_overturns_only_the_failed_pass(self):
        fixture = self.fixture
        fixture.record(fixture.review([(0, "alpha-test", "pass", "alpha 7"),
                                       (1, "beta-test", "pass", "beta 7"),
                                       (2, "tui", "pass", "synthetic TUI receipt")]))
        new_fail = fixture.review([(0, "alpha-test", "fail", "fresh run observed alpha 9")])
        statuses = fixture.record(new_fail)
        self.assertEqual([row["status"] for row in statuses], ["fail", "pass", "blocked"])
        self.assertEqual(statuses[0]["failed"], ["fresh run observed alpha 9"])
        self.assertEqual(statuses[1]["reusable_receipts"], ["beta-test"])

    def test_moved_head_cannot_replace_newer_review_even_after_checkout_reset(self):
        fixture = self.fixture
        original = fixture.review([(0, "alpha-test", "pass", "original observation")])
        fixture.record(original)
        (fixture.project / ALPHA[0]).write_text("alpha = 7\n")
        reviewed_head = fixture.commit("review a newer revision")
        fixture.record(fixture.review([(0, "alpha-test", "pass", "newer observation")]))
        with self.assertRaisesRegex(checklist.ChecklistConflict, "current exact HEAD"):
            fixture.record(original)
        _, old_target, saved = fixture.store().acceptance_checklist_state(
            fixture.checklist_id, owner=OWNER, authorized=True, revision=fixture.base,
        )
        self.assertEqual(old_target.revision, fixture.base)
        self.assertEqual(saved["revision"], reviewed_head)
        git(fixture.project, "checkout", "--detach", fixture.base)
        with self.assertRaisesRegex(checklist.ChecklistConflict, "last reviewed revision"):
            fixture.record(original)
        revived = fixture.store().acceptance_checklist_state(
            fixture.checklist_id, owner=OWNER, authorized=True, revision=reviewed_head,
        )[2]
        self.assertEqual(revived, saved)

    def test_bmad_failure_reopens_designated_task_and_only_its_dependents(self):
        fixture = self.fixture
        authority = {"owner": OWNER, "authorized": True}
        store = fixture.store()
        delivery = store.create_delivery(
            fixture.plan(), sorted(APPROVED), **authority, branch=BRANCH, head=fixture.base,
        )["delivery_id"]

        def complete(task, check):
            current = fixture.store()
            token = current.claim_task(delivery, task, **authority)
            current.complete_task(delivery, task, token, {
                "status": "completed", "checks": {check: "passed"},
            }, **authority)
            self.assertTrue(current.accept_task(delivery, task, **authority).accepted)

        complete("alpha", "alpha check")
        complete("beta", "beta check")
        complete("parity", "client observation")
        fixture.record(fixture.review([
            (0, "alpha-test", "pass", "alpha 7"),
            (1, "beta-test", "pass", "beta 7"),
            (2, "tui", "pass", "terminal confirmed"),
        ]))
        self.assertEqual(fixture.store().ready_tasks(delivery, **authority), ())
        failure = fixture.review([(1, "beta-test", "fail", "actual output was 9")])
        fixture.record(failure)
        reopened = fixture.store()
        rows = {row["id"]: row for row in reopened.get_delivery(delivery, **authority)["tasks"]}
        self.assertEqual({ident: row["status"] for ident, row in rows.items()},
                         {"alpha": "accepted", "beta": "failed", "parity": "stale"})
        self.assertEqual(rows["beta"]["last_outcome"]["independent_observations"],
                         {"beta check": ["actual output was 9"]})
        with self.assertRaisesRegex(checklist.ChecklistConflict, "unchanged review retry"):
            fixture.record(failure)
        with self.assertRaisesRegex(RecoveryConflict, "dependency is not accepted"):
            reopened.claim_task(delivery, "parity", **authority)
        dispatch = _dispatch_module()
        observed = []

        def execute(project, item, *args, **kwargs):
            observed.append((item["id"], item.get("repair_observations")))
            return item, "synthetic scoped result"

        def verify(project, item, criteria, alias):
            return json.dumps({"checks": [
                {"index": index, "status": "passed", "observation": "fixture confirmed " + criterion}
                for index, criterion in enumerate(criteria)
            ]})

        context = {"store": reopened, "delivery_id": delivery, "owner": OWNER,
                   "branch": BRANCH, "head": fixture.base}
        token = dispatch._GSD_RECOVERY.set(context)
        try:
            with patch.object(dispatch, "_execute", side_effect=execute), patch.object(
                dispatch, "_verify", side_effect=verify,
            ):
                accepted = dispatch._dispatch(
                    fixture.project, translate_plan(fixture.plan(), APPROVED), APPROVED, "auto",
                    lambda item, observations: "accepted",
                )
        finally:
            dispatch._GSD_RECOVERY.reset(token)
        self.assertEqual(accepted, {"alpha", "beta", "parity"})
        self.assertEqual(observed, [("beta", {"beta check": ["actual output was 9"]}), ("parity", None)])
        with self.assertRaisesRegex(checklist.ChecklistConflict, "unchanged review retry"):
            fixture.record(failure)
        self.assertEqual(fixture.store().ready_tasks(delivery, **authority), ())
        fixture.record(fixture.review([(1, "beta-test", "pass", "new artifact confirmed beta 7")]))
        rows = fixture.store().get_delivery(delivery, **authority)["tasks"]
        self.assertEqual({row["id"]: row["attempt"] for row in rows}, {"alpha": 1, "beta": 2, "parity": 2})
        self.assertEqual(fixture.status()[2]["status"], "unverified")

    def test_deployed_receipt_requires_exact_version_service_and_revision(self):
        fixture = self.fixture
        fixture.frozen["criteria"][0]["evidence"] = [{
            "source": "deployment", "surface": "deployed_service", "version": "release-7",
            "service": "synthetic-status",
        }]
        fixture.checklist_id = fixture.store().freeze_acceptance(fixture.frozen, owner=OWNER, authorized=True)
        report = fixture.review([(0, "deployment", "pass", "service returned release-7")])
        wrong = deepcopy(report)
        wrong["receipts"][0]["version"] = "release-6"
        with self.assertRaisesRegex(checklist.ChecklistConflict, "required surface, service, or version"):
            fixture.record(wrong)
        wrong = deepcopy(report)
        wrong["receipts"][0]["service"] = "other-service"
        with self.assertRaisesRegex(checklist.ChecklistConflict, "required surface, service, or version"):
            fixture.record(wrong)
        self.assertEqual(fixture.record(report)[0]["status"], "pass")
        (fixture.project / BETA[0]).write_text("unrelated to alpha scope\n")
        fixture.commit("different deployment revision")
        self.assertEqual(fixture.status()[0]["missing"], ["deployment"])
        new = fixture.review([(0, "deployment", "pass", "service observed at new exact revision")])
        self.assertEqual(fixture.record(new)[0]["status"], "pass")

    def test_tracker_deposit_then_denial_and_replay(self):
        fixture = self.fixture
        (fixture.project / ALPHA[0]).write_text("alpha = 7\n")
        (fixture.project / BETA[0]).write_text("beta = 7\n")
        revision = fixture.commit("verified fixture merge")
        report = fixture.review([
            (0, "alpha-test", "pass", "got alpha 7"),
            (1, "beta-test", "pass", "got beta 7"),
            (2, "tui", "pass", "synthetic TUI receipt"),
        ], proof=True)
        desktop_id = fixture.frozen["criteria"][2]["id"]
        desktop_proof = report["tracker_proof"].pop(desktop_id)
        fixture.record(report)
        tracker = FixtureTracker(fixture.project, fixture.issue)
        state = fixture.root / "tracker"
        state.mkdir(mode=0o700)
        env = {"OPENCODE_TRACKER_RECONCILE": "1", "OPENCODE_TRACKER_REPO": REPO,
               "OPENCODE_TRACKER_STATE_DIR": str(state)}
        with patch.dict("os.environ", env):
            with self.assertRaisesRegex(checklist.ChecklistConflict, "partial acceptance stays local"):
                deposit_frozen_acceptance(
                    tracker, fixture.store(), fixture.checklist_id, revision, owner=OWNER, authorized=True,
                )
            self.assertEqual(tracker.writes, [])
            self.assertEqual(list(state.iterdir()), [])
            self.assertEqual(revision, fixture.target().revision)
            reviewed = fixture.review([(2, "desktop", "pass", "synthetic GUI receipt shape")])
            reviewed["tracker_proof"] = {desktop_id: desktop_proof}
            fixture.record(reviewed)
            tracker.rows[560]["body"] += "changed issue after independent review\n"
            with self.assertRaisesRegex(checklist.ChecklistConflict, "issue revision"):
                deposit_frozen_acceptance(
                    tracker, fixture.store(), fixture.checklist_id, revision, owner=OWNER, authorized=True,
                )
            tracker.rows[560] = dict(fixture.issue)
            with patch.object(tracker, "successful_checks", return_value={501, 502}):
                with self.assertRaisesRegex(ReconcileError, "current successful checks"):
                    deposit_frozen_acceptance(
                        tracker, fixture.store(), fixture.checklist_id, revision, owner=OWNER, authorized=True,
                    )
            self.assertEqual(list(state.iterdir()), [])
            payload = deposit_frozen_acceptance(
                tracker, fixture.store(), fixture.checklist_id, revision, owner=OWNER, authorized=True,
            )
            self.assertTrue(all(row["status"] == "met" for row in payload["issues"][0]["criteria"]))
            self.assertEqual(deposit_frozen_acceptance(
                tracker, fixture.store(), fixture.checklist_id, revision, owner=OWNER, authorized=True,
            ), payload)
        directory = state / REPO.replace("/", "+")
        tracker.write_denied = True
        with self.assertRaisesRegex(PermissionError, "synthetic tracker denied write"):
            reconcile(tracker, directory, revision, tracker.merges(), {},
                      apply=True, publish=publish)
        self.assertEqual(tracker.writes, [])
        tracker.write_denied = False
        write = tracker.update_verified_body
        recovery_path = fixture.store().path

        def locked_write(issue, body):
            with sqlite3.connect(recovery_path, timeout=0, isolation_level=None) as competing:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    competing.execute("BEGIN IMMEDIATE")
            return write(issue, body)

        def lose_first_response(issue, body):
            locked_write(issue, body)
            raise ReconcileError("synthetic PATCH response lost")

        with patch.object(tracker, "update_verified_body", side_effect=lose_first_response):
            with self.assertRaisesRegex(ReconcileError, "synthetic PATCH response lost"):
                reconcile(tracker, directory, revision, tracker.merges(), {},
                          apply=True, publish=publish)
        self.assertEqual([number for number, _ in tracker.writes], [560])
        with patch.object(tracker, "update_verified_body", side_effect=locked_write):
            applied = reconcile(tracker, directory, revision, tracker.merges(), {},
                                apply=True, publish=publish)
        self.assertEqual(applied["result"], "applied")
        self.assertEqual([number for number, _ in tracker.writes], [560, 19])
        self.assertEqual(tracker.rows[560]["state"], "open")
        self.assertIn("- [x] Desktop", tracker.rows[560]["body"])
        repeated = reconcile(tracker, directory, revision, tracker.merges(), {},
                             apply=True, publish=publish, allow_close=True)
        self.assertEqual(repeated["result"], "replayed")
        self.assertEqual([number for number, _ in tracker.writes], [560, 19])

    def test_new_desktop_failure_blocks_old_deposit_and_fresh_evidence_repairs_same_sha(self):
        fixture = self.fixture
        revision = fixture.target().revision
        fixture.record(fixture.review([
            (0, "alpha-test", "pass", "got alpha 7"),
            (1, "beta-test", "pass", "got beta 7"),
            (2, "tui", "pass", "synthetic TUI receipt"),
            (2, "desktop", "pass", "synthetic GUI receipt shape"),
        ], proof=True))
        tracker = FixtureTracker(fixture.project, fixture.issue)
        state = fixture.root / "tracker"
        state.mkdir(mode=0o700)
        with patch.dict("os.environ", {"OPENCODE_TRACKER_RECONCILE": "1",
                                      "OPENCODE_TRACKER_REPO": REPO,
                                      "OPENCODE_TRACKER_STATE_DIR": str(state)}):
            payload = deposit_frozen_acceptance(
                tracker, fixture.store(), fixture.checklist_id, revision, owner=OWNER, authorized=True,
            )
        directory = state / REPO.replace("/", "+")
        evidence_path = directory / f"evidence-{revision}.json"
        earlier = evidence_path.read_bytes()
        preview = reconcile(tracker, directory, revision, tracker.merges(), {},
                            apply=False, publish=publish, allow_close=True)
        self.assertEqual(preview["would_close"], [560])

        result = fixture.record(fixture.review([(2, "desktop", "fail", "GUI resumed the wrong run")]))
        self.assertEqual(result[2]["status"], "fail")
        self.assertEqual(evidence_path.read_bytes(), earlier)
        with self.assertRaisesRegex(ReconcileError, "deposited tracked acceptance changed"):
            reconcile(tracker, directory, revision, tracker.merges(), {},
                      apply=True, publish=publish, allow_close=True)
        with self.assertRaisesRegex(ReconcileError, "deposited tracked acceptance changed"):
            Reconciliation(tracker, revision, *parse_review(payload)).apply(560)
        self.assertEqual(tracker.writes, [])
        self.assertEqual(tracker.rows[560], fixture.issue)
        self.assertFalse((directory / f"reconciled-{revision}.json").exists())

        with self.assertRaisesRegex(checklist.ChecklistConflict, "superseded artifact"):
            fixture.record(fixture.review([(2, "desktop", "pass", "synthetic GUI receipt shape")]))
        self.assertEqual(fixture.status()[2]["status"], "fail")
        recovered = fixture.record(fixture.review([(2, "desktop", "pass", "fresh GUI run resumed the selected run")]))
        self.assertEqual(recovered[2]["status"], "pass")
        self.assertEqual(fixture.target().revision, revision)
        with patch.dict("os.environ", {"OPENCODE_TRACKER_RECONCILE": "1",
                                      "OPENCODE_TRACKER_REPO": REPO,
                                      "OPENCODE_TRACKER_STATE_DIR": str(state)}):
            fresh = deposit_frozen_acceptance(
                tracker, fixture.store(), fixture.checklist_id, revision, owner=OWNER, authorized=True,
            )
        self.assertNotEqual(evidence_path.read_bytes(), earlier)
        self.assertNotEqual(fresh["tracked_checklist"]["review_digest"],
                            payload["tracked_checklist"]["review_digest"])
        self.assertEqual(tracker.writes, [])
        applied = reconcile(tracker, directory, revision, tracker.merges(), {},
                            apply=True, publish=publish, allow_close=True)
        self.assertEqual(applied["closed"], [560])
        self.assertEqual([issue for issue, _ in tracker.writes], [560, 19, 560])
        writes = deepcopy(tracker.writes)
        replay = reconcile(tracker, directory, revision, tracker.merges(), {},
                           apply=True, publish=publish, allow_close=True)
        self.assertEqual(replay["result"], "replayed")
        self.assertEqual(tracker.writes, writes)

    def test_redeposit_refuses_legacy_evidence_foreign_store_and_existing_intent(self):
        fixture = self.fixture
        revision = fixture.target().revision
        fixture.record(fixture.review([
            (0, "alpha-test", "pass", "got alpha 7"),
            (1, "beta-test", "pass", "got beta 7"),
            (2, "tui", "pass", "synthetic TUI receipt"),
            (2, "desktop", "pass", "synthetic GUI receipt shape"),
        ], proof=True))
        tracker = FixtureTracker(fixture.project, fixture.issue)
        state = fixture.root / "tracker"
        state.mkdir(mode=0o700)
        with patch.dict("os.environ", {"OPENCODE_TRACKER_RECONCILE": "1",
                                      "OPENCODE_TRACKER_REPO": REPO,
                                      "OPENCODE_TRACKER_STATE_DIR": str(state)}):
            def deposit():
                return deposit_frozen_acceptance(
                    tracker, fixture.store(), fixture.checklist_id, revision, owner=OWNER, authorized=True,
                )

            original = deposit()
            directory = state / REPO.replace("/", "+")
            evidence_file = directory / f"evidence-{revision}.json"
            tracker.write_denied = True
            with self.assertRaisesRegex(PermissionError, "synthetic tracker denied write"):
                reconcile(tracker, directory, revision, tracker.merges(), {},
                          apply=True, publish=publish, allow_close=True)
            journal = directory / f"reconciled-{revision}.json"
            intent = journal.read_bytes()
            observed = fixture.review([(2, "desktop", "fail", "new GUI failure")])
            fixture.record(observed)
            fixture.record(fixture.review([(2, "desktop", "pass", "new GUI recovery")]))
            with self.assertRaisesRegex(ReconcileError, "reconciliation plan or write intent"):
                deposit()
            self.assertEqual(journal.read_bytes(), intent)
            self.assertEqual(json.loads(evidence_file.read_text()), original)

            legacy = {key: value for key, value in original.items() if key != "tracked_checklist"}
            foreign = deepcopy(original)
            foreign["tracked_checklist"]["state_dir"] = str(fixture.root / "other-store")
            for other in (legacy, foreign):
                publish(evidence_file, other)
                with self.assertRaisesRegex(ReconcileError, "conflicting reconciliation evidence"):
                    deposit()
                self.assertEqual(json.loads(evidence_file.read_text()), other)
        self.assertEqual(tracker.writes, [])

    def test_plain_markdown_criteria_are_no_tracker_write_targets(self):
        fixture = self.fixture
        issue = dict(fixture.issue, body=fixture.issue["body"].replace("- [ ] ", "- "))
        fixture.issue = issue
        fixture.frozen = fixture.freeze()
        fixture.checklist_id = fixture.store().freeze_acceptance(fixture.frozen, owner=OWNER, authorized=True)
        (fixture.project / ALPHA[0]).write_text("alpha = 7\n")
        revision = fixture.commit("ordinary acceptance bullets")
        fixture.record(fixture.review([
            (0, "alpha-test", "pass", "got alpha 7"),
            (1, "beta-test", "pass", "got beta 7"),
            (2, "tui", "pass", "synthetic TUI receipt"),
            (2, "desktop", "pass", "synthetic GUI receipt shape"),
        ], proof=True))
        tracker = FixtureTracker(fixture.project, issue)
        state = fixture.root / "tracker"
        state.mkdir(mode=0o700)
        with patch.dict("os.environ", {"OPENCODE_TRACKER_RECONCILE": "1",
                                      "OPENCODE_TRACKER_REPO": REPO,
                                      "OPENCODE_TRACKER_STATE_DIR": str(state)}):
            deposit_frozen_acceptance(
                tracker, fixture.store(), fixture.checklist_id, revision, owner=OWNER, authorized=True,
            )
        result = reconcile(tracker, state / REPO.replace("/", "+"), revision, tracker.merges(), {},
                           apply=True, publish=publish, allow_close=True)
        self.assertEqual(result["result"], "no_targets")
        self.assertEqual(result["unmapped"][0]["criterion"], fixture.frozen["criteria"][0]["id"])
        self.assertEqual(tracker.writes, [])
        self.assertEqual(tracker.rows[560]["state"], "open")

    def test_scope_diff_and_green_collection_cannot_close(self):
        fixture = self.fixture
        statuses = fixture.record(fixture.review([(0, "alpha-test", "collected", "green test collection")]))
        self.assertEqual(statuses[0]["status"], "unverified")
        (fixture.project / "unrelated").write_text("unapproved path\n")
        revision = fixture.commit("scope change")
        self.assertTrue(all(row["status"] == "blocked" for row in fixture.status()))
        with self.assertRaisesRegex(checklist.ChecklistConflict, "outside the frozen scope"):
            fixture.record(fixture.review([]))
        previous = checklist.inspect_target(fixture.project, fixture.frozen, fixture.base)
        self.assertNotEqual(previous.revision, revision)


if __name__ == "__main__":
    unittest.main()
