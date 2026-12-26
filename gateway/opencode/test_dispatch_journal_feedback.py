"""Native dispatch CLI journal regressions with an isolated checkout and fake runner."""
import contextlib
import io
import json
import os
from pathlib import Path
import pwd
import re
import tempfile
import unittest
from unittest.mock import patch

import dispatch
from delivery_recovery import Journal


class DispatchJournalFeedbackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.project = root / "project"
        self.project.mkdir()
        self.target = self.project / "one.txt"
        self.target.write_text("before")
        self.db = root / "run.sqlite"
        self.owner = pwd.getpwuid(os.geteuid()).pw_name
        self.out, self.err = io.StringIO(), io.StringIO()
        self.calls = []

    def assignment(self):
        match = re.search(r"journal assignment=([0-9a-f-]{36})", self.out.getvalue())
        self.assertIsNotNone(match)
        return match.group(1)

    def record(self):
        return Journal(self.db, read_only=True).read(
            self.assignment(), owner=self.owner, authorized=True,
        )

    def invoke(self, *, fail_at=None, verdict="accepted", owner=None, confirm=True):
        def run(project, agent, prompt, config, timeout):
            self.calls.append(agent)
            if agent == dispatch.PLANNER:
                if len(self.calls) > 1:
                    self.assertEqual(self.record().state, "active")
                    if fail_at == "interrupt-consultation":
                        raise KeyboardInterrupt
                    if fail_at == "unresolved-consultation":
                        return '{}'
                    self.assertEqual(fail_at, "consult")
                    raise ValueError("consultation runner lost")
                return json.dumps({"assignments": [{
                    "id": "edit", "objective": "update the fixture", "reads": [],
                    "writes": ["one.txt"], "depends_on": [], "decisions": [],
                    "evidence": [], "criteria": [], "prerequisites": [],
                    "expected_result": "the file contains after",
                }]})
            if agent == dispatch.DELIVERY:
                record = self.record()
                self.assertEqual(record.state, "active")
                self.assertIsNotNone(record.token)
                consultation = fail_at in ("consult", "interrupt-consultation", "unresolved-consultation")
                if not consultation:
                    self.target.write_text("after")
                if fail_at == "write":
                    raise ValueError("runner lost after write")
                if fail_at == "blocker" or consultation:
                    return json.dumps({"planning_event": {
                        "kind": "new_interaction", "question": "which format?", "evidence": "ambiguous",
                    }})
                return "delivered"
            self.assertEqual(agent, "stack-verifier")
            self.assertEqual(self.record().state, "completed")
            self.assertEqual(self.target.read_text(), "after")
            if fail_at == "verify":
                raise ValueError("verification runner lost")
            if fail_at == "interrupt-verifier":
                raise KeyboardInterrupt
            if fail_at == "stale-verifier":
                self.target.write_text("changed during verification")
            return json.dumps({"checks": [{"index": 0,
                "status": "failed" if fail_at == "criteria" else "passed",
                "observation": "observed fixture content",
            }]})

        def gate(_prompt):
            self.calls.append("operator")
            self.assertEqual(self.record().state, "completed")
            if fail_at == "interrupt-approval":
                raise KeyboardInterrupt
            if fail_at == "approval":
                self.target.write_text("changed during approval")
            if fail_at == "cancel":
                Journal(self.db).cancel(self.assignment(), owner=self.owner, authorized=True)
            return verdict

        args = ["update fixture", "--project", str(self.project), "--approved", "one.txt",
                "--journal", str(self.db), "--owner", self.owner if owner is None else owner]
        if confirm:
            args.append("--confirm-current-authorization")
        claim_once = Journal.claim_once

        def claim(journal, assignment, **context):
            self.assertEqual(self.record().state, "pending")
            if fail_at == "claim":
                self.target.write_text("changed before claim")
            return claim_once(journal, assignment, **context)

        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err), \
                patch.object(dispatch, "_preflight"), patch.object(dispatch, "_choose", return_value=None), \
                patch.object(Journal, "claim_once", new=claim), \
                patch.object(dispatch, "_run", side_effect=run), patch("builtins.input", side_effect=gate):
            return dispatch.main(args)

    def recover(self, *, confirm=True):
        out, err = io.StringIO(), io.StringIO()
        args = ["--project", str(self.project), "--approved", "one.txt", "--recover", str(self.db),
                "--assignment", self.assignment(), "--owner", self.owner]
        if confirm:
            args.append("--confirm-current-authorization")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch.object(dispatch, "_run", side_effect=AssertionError("recovery must not dispatch")):
            status = dispatch.main(args)
        return status, out.getvalue() + err.getvalue()

    def retry_verification(self, *, confirm=True, owner=None, paths=("one.txt",),
                           criterion="the file contains after", alias=None, run=None, gate=None):
        out, err = io.StringIO(), io.StringIO()
        args = ["--project", str(self.project), "--approved", *paths, "--recover", str(self.db),
                "--assignment", self.assignment(), "--owner", self.owner if owner is None else owner,
                "--retry-verification", "--criterion", criterion]
        if confirm:
            args.append("--confirm-current-authorization")
        if alias is not None:
            args += ["--gateway-alias", alias]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch.object(dispatch, "_choose", return_value=None) as choose, \
                patch.object(dispatch, "_run", side_effect=run or AssertionError("unexpected worker")), \
                patch.object(dispatch, "_gate", side_effect=gate or AssertionError("unexpected approval")):
            status = dispatch.main(args)
        return status, out.getvalue(), err.getvalue(), choose.call_args_list

    def verifier(self, project, agent, prompt, config, timeout):
        self.calls.append(agent)
        self.assertEqual(agent, "stack-verifier")
        self.assertEqual(json.loads(prompt), {"paths": ["one.txt"],
                                              "criteria": {"0": "the file contains after"}})
        permissions = config["agents"][agent]["permissions"]
        self.assertEqual([rule["action"] for rule in permissions if rule["effect"] == "allow"], ["read"])
        return '{"checks":[{"index":0,"status":"passed","observation":"fresh read"}]}'

    def test_interrupted_verification_retries_once_with_fresh_operator_verdict(self):
        self.assertEqual(self.invoke(fail_at="interrupt-verifier"), 2)
        original = self.record()
        self.assertEqual(original.state, "completed")
        self.assertIn("fresh verification", self.recover()[1])

        def gate(item, result):
            self.calls.append("fresh operator")
            self.assertIn("fresh read", result)
            self.assertNotIn("delivered", result)
            return "accepted"

        status, out, error, _ = self.retry_verification(run=self.verifier, gate=gate)
        self.assertEqual((status, error), (0, ""))
        self.assertIn("verification accepted", out)
        self.assertEqual(self.retry_verification()[0], 2)
        self.assertEqual(self.recover(), (0, "recovery: reuse recorded acceptance\n"))
        self.assertEqual(self.calls, [dispatch.PLANNER, dispatch.DELIVERY, "stack-verifier",
                                      "stack-verifier", "fresh operator"])
        self.assertEqual(self.target.read_text(), "after")
        journal = Journal(self.db)
        context = dict(owner=self.owner, authorized=True, root=self.project, approved_paths=["one.txt"])
        with self.assertRaises(dispatch.RecoveryConflict):
            journal.record_completion(self.assignment(), original.token, **context,
                                      resulting_revision=original.resulting_revision)
        counts = journal.recovery_counts(self.assignment(), owner=self.owner, authorized=True)
        self.assertEqual((counts.duplicate_attempts, counts.stale_results, counts.recovered_assignments),
                         (1, 1, 1))

    def test_recovery_outage_spends_retry_without_fallback_or_approval(self):
        self.assertEqual(self.invoke(fail_at="interrupt-verifier"), 2)

        def unavailable(*args):
            self.verifier(*args)
            raise ValueError("gateway unavailable: private fixture detail")

        status, out, error, choices = self.retry_verification(run=unavailable)
        self.assertEqual((status, out), (2, ""))
        self.assertIn("paused", error)
        self.assertNotIn("private fixture detail", error)
        self.assertEqual(len(choices), 1)
        self.assertFalse(choices[0].kwargs["fallback"])
        self.assertEqual(self.retry_verification()[0], 2)
        self.assertEqual(self.record().state, "completed")
        self.assertEqual(self.calls.count("stack-verifier"), 2)

    def test_cancel_during_retry_blocks_late_verifier_before_approval(self):
        self.assertEqual(self.invoke(fail_at="interrupt-verifier"), 2)

        def delayed(*args):
            result = self.verifier(*args)
            Journal(self.db).cancel(self.assignment(), owner=self.owner, authorized=True)
            return result

        self.assertEqual(self.retry_verification(run=delayed)[0], 2)
        self.assertEqual(self.record().state, "cancelled")
        self.assertEqual(self.retry_verification()[0], 2)
        self.assertEqual(self.calls.count("stack-verifier"), 2)

    def test_interrupted_approval_is_not_replayed(self):
        self.assertEqual(self.invoke(fail_at="interrupt-approval"), 2)
        original = self.record()
        self.assertEqual(original.state, "completed")
        self.assertEqual(self.calls[-1], "operator")
        self.assertEqual(self.retry_verification()[0], 2)
        self.assertEqual(self.record(), original)

    def test_retry_checks_current_context_before_contacting_provider(self):
        self.assertEqual(self.invoke(fail_at="interrupt-verifier"), 2)
        original = self.record()
        for kwargs in ({"confirm": False}, {"owner": "different"}, {"paths": ("other.txt",)},
                       {"criterion": "different outcome"}, {"alias": "different-route"}):
            with self.subTest(kwargs=kwargs):
                status, out, error, choices = self.retry_verification(**kwargs)
                self.assertEqual((status, out, choices), (2, "", []))
                self.assertIn("paused", error)
                self.assertEqual(self.record(), original)
        self.target.write_text("changed")
        self.assertEqual(self.retry_verification()[0], 2)
        self.target.write_text("after")
        Journal(self.db).cancel(self.assignment(), owner=self.owner, authorized=True)
        self.assertEqual(self.retry_verification()[0], 2)
        self.assertEqual(self.record().state, "cancelled")

    def test_claim_completion_and_acceptance_are_visible_at_worker_boundaries(self):
        self.assertEqual(self.invoke(), 0, self.err.getvalue())
        self.assertEqual(self.calls, [dispatch.PLANNER, dispatch.DELIVERY, "stack-verifier", "operator"])
        self.assertEqual(self.record().state, "accepted")
        self.assertEqual(self.db.stat().st_mode & 0o077, 0)
        self.assertEqual(self.recover(), (0, "recovery: reuse recorded acceptance\n"))
        denied_status, denied_text = self.recover(confirm=False)
        self.assertEqual(denied_status, 2)
        self.assertIn("paused", denied_text)
        self.assertNotIn("reuse recorded acceptance", denied_text)
        self.calls.clear()
        self.assertEqual(self.invoke(), 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.target.read_text(), "after")

    def test_changed_pending_revision_prevents_worker_start(self):
        self.assertEqual(self.invoke(fail_at="claim"), 2)
        self.assertEqual(self.calls, [dispatch.PLANNER])
        self.assertEqual(self.record().state, "pending")
        self.assertIn("reconcile", self.recover()[1])

    def test_lost_write_acknowledgment_leaves_active_claim_for_reconciliation(self):
        self.assertEqual(self.invoke(fail_at="write"), 2)
        self.assertEqual(self.record().state, "active")
        self.assertEqual(self.target.read_text(), "after")
        self.assertEqual(self.calls, [dispatch.PLANNER, dispatch.DELIVERY])
        status, text = self.recover()
        self.assertEqual(status, 2)
        self.assertIn("reconcile", text)

    def test_blocker_after_write_does_not_dispatch_again(self):
        self.assertEqual(self.invoke(fail_at="blocker"), 2)
        self.assertEqual(self.record().state, "active")
        self.assertEqual(self.calls, [dispatch.PLANNER, dispatch.DELIVERY])

    def retry_consultation(self, run=None):
        out, err = io.StringIO(), io.StringIO()
        args = ["--project", str(self.project), "--approved", "one.txt", "--recover", str(self.db),
                "--assignment", self.assignment(), "--owner", self.owner,
                "--confirm-current-authorization", "--retry-consultation"]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch.object(dispatch, "_choose", return_value=None) as choose, \
                patch.object(dispatch, "_run", side_effect=run or AssertionError("unexpected dispatch")), \
                patch.object(dispatch, "_gate", side_effect=AssertionError("unexpected approval")):
            status = dispatch.main(args)
        return status, out.getvalue(), err.getvalue(), choose.call_args_list

    def test_consult_config_directs_evidence_first_and_exact_reads(self):
        item = {"id": "edit", "objective": "update the fixture",
                "reads": ["sum.py", "notes.md"], "writes": ["one.txt", "sum.py"],
                "decisions": []}
        calls = []

        def run(*args):
            calls.append(args)
            return '{"decision":"ok","evidence":"ok"}'

        with patch.object(dispatch, "_choose", return_value=None), \
                patch.object(dispatch, "_run", side_effect=run):
            result = dispatch._consult(self.project, item, {"kind": "blocker"},
                                       "MEDIUM", None)

        self.assertEqual(result, '{"decision":"ok","evidence":"ok"}')
        self.assertEqual(len(calls), 1)
        project, agent_name, prompt, config, timeout = calls[0]
        self.assertEqual((project, agent_name, timeout), (self.project, dispatch.PLANNER, 600))
        self.assertEqual(config["default_agent"], dispatch.PLANNER)
        agent = config["agents"][dispatch.PLANNER]
        system = agent["system"]
        self.assertIn("Use supplied evidence first", system)
        self.assertIn("only if needed use the read tool on the exact listed relative file paths",
                      system)
        self.assertIn("Do not read directories or list files, and do not use other tools", system)
        self.assertIn("or {} if insufficient", system)
        self.assertEqual(agent["permissions"], [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "notes.md", "effect": "allow"},
            {"action": "read", "resource": "one.txt", "effect": "allow"},
            {"action": "read", "resource": "sum.py", "effect": "allow"},
        ])
        self.assertEqual(json.loads(prompt)["paths"], ["notes.md", "one.txt", "sum.py"])

    def test_cancel_during_consultation_retry_discards_delayed_advice(self):
        self.assertEqual(self.invoke(fail_at="interrupt-consultation"), 2)
        self.assertIn("--retry-consultation", self.recover()[1])

        def delayed(project, agent, prompt, config, timeout):
            self.assertEqual(agent, dispatch.PLANNER)
            Journal(self.db).cancel(self.assignment(), owner=self.owner, authorized=True)
            return '{"decision":"late advice","evidence":"late evidence"}'

        status, out, error, choices = self.retry_consultation(delayed)
        self.assertEqual((status, out, len(choices)), (2, "", 1))
        self.assertIn("paused", error)
        self.assertEqual(self.record().state, "cancelled")
        self.assertEqual(self.retry_consultation()[0], 2)
        self.assertEqual(self.target.read_text(), "before")
        counts = Journal(self.db, read_only=True).recovery_counts(
            self.assignment(), owner=self.owner, authorized=True)
        self.assertEqual((counts.recovered_assignments, counts.stale_results), (1, 1))

    def test_consultation_retry_discards_advice_if_revision_changes_during_request(self):
        self.assertEqual(self.invoke(fail_at="interrupt-consultation"), 2)

        def delayed(*args):
            self.target.write_text("external edit")
            return '{"decision":"obsolete advice","evidence":"obsolete evidence"}'

        status, out, error, _ = self.retry_consultation(delayed)
        self.assertEqual((status, out), (2, ""))
        self.assertIn("reconcile", error)
        self.assertEqual(self.target.read_text(), "external edit")
        self.assertEqual(self.retry_consultation()[0], 2)

    def test_consultation_retry_outage_spends_retry_without_new_fallback(self):
        self.assertEqual(self.invoke(fail_at="interrupt-consultation"), 2)

        def unavailable(*args):
            raise ValueError("gateway unavailable: private fixture detail")

        status, out, error, choices = self.retry_consultation(unavailable)
        self.assertEqual((status, out, len(choices)), (2, "", 1))
        self.assertFalse(choices[0].kwargs["fallback"])
        self.assertNotIn("private fixture detail", error)
        self.assertIn("reconcile", self.recover()[1])
        self.assertEqual(self.retry_consultation()[0], 2)

    def test_returned_unresolved_consultation_is_not_interrupted(self):
        self.assertEqual(self.invoke(fail_at="unresolved-consultation"), 2)
        self.assertIn("reconcile", self.recover()[1])
        self.assertEqual(self.retry_consultation()[0], 2)

    def test_consultation_outage_leaves_claim_active_without_redispatch(self):
        self.assertEqual(self.invoke(fail_at="consult"), 2)
        self.assertEqual(self.calls, [dispatch.PLANNER, dispatch.DELIVERY, dispatch.PLANNER])
        self.assertEqual(self.record().state, "active")
        self.assertEqual(self.target.read_text(), "before")
        self.assertIn("reconcile", self.recover()[1])

    def test_verifier_outage_keeps_completion_without_edit_or_approval_replay(self):
        self.assertEqual(self.invoke(fail_at="verify"), 2)
        self.assertEqual(self.calls, [dispatch.PLANNER, dispatch.DELIVERY, "stack-verifier"])
        self.assertEqual(self.record().state, "completed")
        status, text = self.recover()
        self.assertEqual(status, 2)
        self.assertIn("fresh verification", text)
        self.assertEqual(self.retry_verification()[0], 2)
        self.assertEqual(self.calls.count("stack-verifier"), 1)

    def test_failed_criteria_do_not_repair_a_completed_write(self):
        self.assertEqual(self.invoke(fail_at="criteria"), 2)
        self.assertEqual(self.calls, [dispatch.PLANNER, dispatch.DELIVERY, "stack-verifier"])
        self.assertEqual(self.record().state, "completed")

    def test_verifier_result_for_changed_files_never_reaches_approval(self):
        self.assertEqual(self.invoke(fail_at="stale-verifier"), 2)
        self.assertEqual(self.calls, [dispatch.PLANNER, dispatch.DELIVERY, "stack-verifier"])
        self.assertEqual(self.record().state, "completed")
        self.assertIn("reconcile", self.recover()[1])

    def test_revision_moved_during_approval_is_not_accepted(self):
        self.assertEqual(self.invoke(fail_at="approval"), 2)
        self.assertEqual(self.record().state, "completed")
        counts = Journal(self.db, read_only=True).recovery_counts(
            self.assignment(), owner=self.owner, authorized=True,
        )
        self.assertEqual(counts.stale_results, 1)
        self.assertNotIn("accepted:", self.out.getvalue())
        self.assertIn("reconcile", self.recover()[1])

    def test_operator_rejection_is_final(self):
        self.assertEqual(self.invoke(verdict="rejected"), 2)
        self.assertEqual(self.record().state, "cancelled")
        self.assertIn("cancelled", self.recover()[1])

    def test_late_operator_acceptance_cannot_reopen_cancelled_work(self):
        self.assertEqual(self.invoke(fail_at="cancel"), 2)
        record = self.record()
        self.assertEqual(record.state, "cancelled")
        self.assertIsNone(record.token)
        counts = Journal(self.db, read_only=True).recovery_counts(
            self.assignment(), owner=self.owner, authorized=True,
        )
        self.assertEqual(counts.stale_results, 1)
        self.assertNotIn("accepted:", self.out.getvalue())
        self.assertIn("cancelled", self.recover()[1])

    def test_untrusted_owner_and_nonprivate_parent_fail_before_dispatch(self):
        self.assertEqual(self.invoke(owner=self.owner + "-other"), 2)
        self.assertFalse(self.db.exists())
        public = self.db.parent / "public"
        public.mkdir()
        public.chmod(0o755)
        self.db = public / "run.sqlite"
        self.assertEqual(self.invoke(), 2)
        self.assertFalse(self.db.exists())
        self.assertEqual(self.calls, [])

    def test_missing_authorization_fails_before_journal_creation(self):
        with self.assertRaises(SystemExit) as error:
            self.invoke(confirm=False)
        self.assertEqual(error.exception.code, 2)
        self.assertFalse(self.db.exists())
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
