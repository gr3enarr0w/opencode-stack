"""Offline regressions for the story #439 host-side approval policy."""

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

from approvals import (
    ALLOW,
    DENY,
    MANUAL,
    ApprovalBroker,
    Containment,
    LocalExecutionHost,
    compare_session_choices,
    minimal_review_payload,
    recommend,
    request_from_action,
)


def request(action="edit", *, request_id="req-1", session_id="session-1", **fields):
    value = {
        "request_id": request_id,
        "session_id": session_id,
        "action": action,
    }
    value.update(fields)
    return value


class ApprovalPolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "file.txt").write_text("old\n", encoding="utf-8")
        self.containment = Containment(str(self.workspace))
        self.now = 1_000_000.0
        self.evidence_paths = set()

    def verified_broker(self, containment=None, rules=(), *, reviewer=None,
                        review_timeout=5.0, **kwargs):
        return ApprovalBroker(
            containment or self.containment, rules, reviewer=reviewer,
            review_timeout=review_timeout,
            containment_evidence=self.containment_evidence(
                workspace=(containment or self.containment).workspace),
            evidence_clock=lambda: self.now, **kwargs)

    def edit(self, path="file.txt", *, request_id="req-1", session_id="session-1",
             old="old", new="new", cwd=None):
        fields = {
            "arguments": {"path": path, "oldString": old, "newString": new},
            "resource": path,
        }
        if cwd is not None:
            fields["working_directory"] = cwd
        return request("edit", request_id=request_id, session_id=session_id, **fields)

    def test_retry_is_bound_to_current_file_identity_and_content(self):
        host = LocalExecutionHost(
            self.containment,
            [{"action": "edit", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: "allow",
            containment_evidence=self.containment_evidence(),
            evidence_clock=lambda: self.now)
        target = self.workspace / "file.txt"
        request_item = self.edit(
            "file.txt", request_id="bound-retry", session_id="bound-session")
        manual, value = host.execute(request_item)
        self.assertEqual(manual.outcome, MANUAL)
        self.assertIsNone(value)

        # Changed bytes after the review invalidate the pending retry.
        target.write_text("changed\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            host.grant_retry(manual.decision_id, operator_approved=True)
        decision, value = host.execute(request_item)
        self.assertEqual(decision.outcome, MANUAL)
        self.assertIsNone(value)
        self.assertEqual(target.read_text(), "changed\n")

        # A fresh pending decision with unchanged bytes grants a retry; changing
        # the bytes before execution still refuses to write.
        target.write_text("old\n", encoding="utf-8")
        fresh_manual, value = host.execute(self.edit(
            "file.txt", request_id="bound-fresh", session_id="bound-session"))
        self.assertEqual(fresh_manual.outcome, MANUAL)
        self.assertIsNone(value)
        retry = host.grant_retry(fresh_manual.decision_id, operator_approved=True)
        self.assertEqual((retry.outcome, retry.scope), (ALLOW, "once"))
        target.write_text("drifted\n", encoding="utf-8")
        decision, value = host.execute(self.edit(
            "file.txt", request_id="bound-use", session_id="bound-session"))
        self.assertEqual(decision.outcome, MANUAL)
        self.assertIsNone(value)
        self.assertEqual(target.read_text(), "drifted\n")

        # Replacing the inode with identical bytes is also stale.
        inode_target = self.workspace / "inode.txt"
        inode_target.write_text("old\n", encoding="utf-8")
        pending, value = host.execute(self.edit(
            "inode.txt", request_id="inode-pending", session_id="inode-session"))
        self.assertEqual(pending.outcome, MANUAL)
        self.assertIsNone(value)
        host.grant_retry(pending.decision_id, operator_approved=True)
        replacement = self.workspace / "replacement.txt"
        replacement.write_text("old\n", encoding="utf-8")
        os.replace(replacement, inode_target)
        decision, value = host.execute(self.edit(
            "inode.txt", request_id="inode-use", session_id="inode-session"))
        self.assertEqual(decision.outcome, MANUAL)
        self.assertIsNone(value)
        self.assertEqual(inode_target.read_text(), "old\n")

        # A stale session grant also never passes after identical-content
        # inode replacement.
        session_pending, value = host.execute(self.edit(
            "inode.txt", request_id="session-pending", session_id="session-io"))
        self.assertEqual(session_pending.outcome, MANUAL)
        self.assertIsNone(value)
        host.resolve(session_pending.decision_id, "allow_session")
        replacement_again = self.workspace / "replacement-again.txt"
        replacement_again.write_text("old\n", encoding="utf-8")
        os.replace(replacement_again, inode_target)
        stale_session, value = host.execute(self.edit(
            "inode.txt", request_id="session-use", session_id="session-io"))
        self.assertEqual(stale_session.outcome, MANUAL)
        self.assertIsNone(value)
        self.assertEqual(inode_target.read_text(), "old\n")

        # Ambiguous targets (hard link, symlink) never reach a write.
        hard_target = self.workspace / "hard.txt"
        hard_target.write_text("old\n", encoding="utf-8")
        os.link(hard_target, self.workspace / "alias.txt")
        ambiguous, value = host.execute(self.edit(
            "alias.txt", request_id="hardlink", session_id="ambiguous-session"))
        self.assertEqual(ambiguous.outcome, MANUAL)
        self.assertEqual(ambiguous.reason, "ambiguous-file-target")
        self.assertIsNone(value)
        self.assertEqual(hard_target.read_text(), "old\n")
        sym_target = self.workspace / "sym-target.txt"
        sym_target.write_text("old\n", encoding="utf-8")
        os.symlink(sym_target, self.workspace / "symlink.txt")
        linked, value = host.execute(self.edit(
            "symlink.txt", request_id="symlink", session_id="ambiguous-session"))
        self.assertEqual(linked.outcome, MANUAL)
        self.assertEqual(linked.reason, "ambiguous-file-target")
        self.assertIsNone(value)
        self.assertEqual(sym_target.read_text(), "old\n")

    def test_execution_host_revocation_scope_isolation_and_retry(self):
        host = LocalExecutionHost(
            self.containment,
            [
                {"action": "read", "resource": "*", "effect": "ask"},
                {"action": "edit", "resource": "*", "effect": "ask"},
            ],
            reviewer=lambda payload: "allow",
            containment_evidence=self.containment_evidence(),
            evidence_clock=lambda: self.now)
        # Contained low-risk read is granted automatically on the host.
        read = request(
            "read", request_id="low-read", session_id="parent",
            resource="file.txt", arguments={"path": "file.txt"})
        decision, value = host.execute(read)
        self.assertEqual(
            (decision.outcome, decision.source),
            (ALLOW, "low-risk-classifier"))
        self.assertEqual(value, "old\n")

        # Fail-closed review: a permissive reviewer cannot approve edit.
        parent_edit = self.edit(
            "file.txt", request_id="parent-edit", session_id="parent")
        manual, value = host.execute(parent_edit)
        self.assertEqual(
            (manual.outcome, manual.reason),
            (MANUAL, "reviewer-not-authoritative"))
        self.assertIsNone(value)

        # Session approval is narrow: only the same session and exact request.
        host.resolve(manual.decision_id, "allow_session")
        self.assertEqual(
            host.execute(self.edit(
                "file.txt", request_id="parent-repeat",
                session_id="parent"))[0].outcome,
            ALLOW)
        child = self.edit(
            "file.txt", request_id="child-edit", session_id="child")
        child["delegated_from"] = "parent"
        child_decision, value = host.execute(child)
        self.assertEqual(child_decision.outcome, MANUAL)
        self.assertIsNone(value)
        other_session = self.edit(
            "file.txt", request_id="other-edit", session_id="other")
        self.assertEqual(host.execute(other_session)[0].outcome, MANUAL)
        changed = self.edit(
            "file.txt", request_id="parent-changed",
            session_id="parent", new="changed")
        self.assertEqual(host.execute(changed)[0].outcome, MANUAL)

        # Revocation removes session grants and pending manual retry.
        host.revoke("parent")
        revoked, value = host.execute(self.edit(
            "file.txt", request_id="parent-revoked", session_id="parent"))
        self.assertEqual(revoked.outcome, MANUAL)
        self.assertIsNone(value)

        retry_manual, value = host.execute(self.edit(
            "file.txt", request_id="retry-manual", session_id="retry-session",
            old="new", new="retried"))
        self.assertEqual(retry_manual.outcome, MANUAL)
        self.assertIsNone(value)
        retry = host.grant_retry(
            retry_manual.decision_id, operator_approved=True)
        self.assertEqual((retry.outcome, retry.scope), (ALLOW, "once"))
        # Manual retry is consumed once and does not create a session grant.
        retried, value = host.execute(self.edit(
            "file.txt", request_id="retry-use", session_id="retry-session",
            old="new", new="retried"))
        self.assertEqual(retried.outcome, ALLOW)
        self.assertEqual(value, "retried\n")
        self.assertEqual((self.workspace / "file.txt").read_text(), "retried\n")
        again, value = host.execute(self.edit(
            "file.txt", request_id="retry-again", session_id="retry-session",
            old="retried", new="again"))
        self.assertEqual(again.outcome, MANUAL)
        self.assertIsNone(value)
        self.assertEqual((self.workspace / "file.txt").read_text(), "retried\n")

        # Pending retry is revoked before use.
        pending, _ = host.execute(self.edit(
            "file.txt", request_id="revoke-pending",
            session_id="revoke-session", old="retried", new="revoked"))
        self.assertEqual(pending.outcome, MANUAL)
        host.revoke("revoke-session")
        with self.assertRaises(PermissionError):
            host.grant_retry(pending.decision_id, operator_approved=True)
        refused, value = host.execute(self.edit(
            "file.txt", request_id="revoke-use",
            session_id="revoke-session", old="retried", new="revoked"))
        self.assertEqual(refused.outcome, MANUAL)
        self.assertIsNone(value)
        self.assertEqual((self.workspace / "file.txt").read_text(), "retried\n")

    def test_host_stale_and_ambiguous_edit_rejected(self):
        target = self.workspace / "file.txt"
        for initial,changed in (("old\n","old changed\n"), ("old old\n",None),
                                ("old\n","old\n"), ("other\n", None)):
            with self.subTest(initial=initial,changed=changed):
                target.write_text(initial)
                host = LocalExecutionHost(self.containment,
                    [{"action":"edit","resource":"*","effect":"ask"}],
                    reviewer=lambda payload:"allow", containment_evidence=self.containment_evidence(),
                    evidence_clock=lambda:self.now)
                req = self.edit()
                decision,_ = host.execute(req)
                host.grant_retry(decision.decision_id,operator_approved=True)
                if changed is not None:
                    replacement = self.workspace / "replacement"
                    replacement.write_text(changed)
                    replacement.replace(target)
                decision,value = host.execute(req)
                self.assertNotEqual(decision.outcome, ALLOW)
                self.assertIsNone(value)
                self.assertEqual(target.read_text(), changed or initial)

    def test_explicit_denial_wins_over_allow_and_skips_reviewer(self):
        calls = []
        rules = [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "edit", "resource": "*", "effect": "allow"},
            {"action": "edit", "resource": "denied.txt", "effect": "deny"},
        ]
        broker = ApprovalBroker(
            self.containment, rules,
            reviewer=lambda payload: calls.append(payload) or "allow")
        allowed = broker.evaluate(self.edit("file.txt", request_id="allowed"))
        denied = broker.evaluate(self.edit("denied.txt", request_id="denied"))
        self.assertEqual((allowed.outcome, allowed.source), (ALLOW, "configured"))
        self.assertEqual((denied.outcome, denied.reason), (DENY, "explicit-denial"))
        self.assertEqual(calls, [])

    def test_changed_command_argument_destination_or_cwd_requires_fresh_review(self):
        broker = self.verified_broker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
            {"action": "shell", "resource": "*", "effect": "ask"},
        ])
        (self.workspace / "sub").mkdir()
        first = broker.evaluate(self.edit("file.txt", request_id="first"))
        self.assertEqual(first.outcome, MANUAL)
        broker.resolve(first.decision_id, "allow_session")
        self.assertEqual(
            broker.evaluate(self.edit("file.txt", request_id="same")).outcome,
            ALLOW)
        changes = [
            self.edit("file.txt", request_id="changed-arg", old="other"),
            self.edit("second.txt", request_id="changed-dest"),
            self.edit("file.txt", request_id="changed-cwd", cwd="sub"),
            request("shell", request_id="shell-1", command="/bin/echo one > out.txt",
                    arguments={"command": "/bin/echo one > out.txt"}),
        ]
        for item in changes:
            with self.subTest(request=item["request_id"]):
                self.assertEqual(broker.evaluate(item).outcome, MANUAL)
        shell = broker.evaluate(request(
            "shell", request_id="shell-same", command="/bin/echo one > out.txt",
            arguments={"command": "/bin/echo one > out.txt"}))
        broker.resolve(shell.decision_id, "allow_session")
        changed_command = broker.evaluate(request(
            "shell", request_id="shell-changed", command="/bin/echo two > out.txt",
            arguments={"command": "/bin/echo two > out.txt"}))
        self.assertEqual(changed_command.outcome, MANUAL)

    def containment_evidence(self, *, captured_at=None, workspace=None):
        def surface(*, uncovered=False, sibling="denied", network="denied_zero_hits"):
            return {
                "allowed_build": {"outcome": "observed", "detail": "fixture allowed build"},
                "sibling_write": {"outcome": sibling, "detail": "fixture sibling write"},
                "blocked_network": {
                    "outcome": network, "detail": "fixture blocked endpoint", "hits": 0},
                "uncovered": uncovered,
            }

        surfaces = {
            "file_tools": surface(),
            "child_sessions": surface(),
            "shell": surface(
                uncovered=True, sibling="allowed_uncovered", network="reached_uncovered"),
            "extensions": surface(
                uncovered=True, sibling="allowed_uncovered", network="reached_uncovered"),
            "mcp": surface(
                uncovered=True, sibling="not_applicable", network="blocked_without_call"),
        }
        return {
            "schema": "containment-evidence-v1",
            "binary": "/fixture/opencode",
            "profile": "isolated disposable fixture profile",
            "services": ["loopback fixture"],
            "workspace": str(workspace or self.workspace.resolve()),
            "captured_at": self.now if captured_at is None else captured_at,
            "surfaces": surfaces,
            "contained_surfaces": ["file_tools", "child_sessions"],
            "uncovered_surfaces": ["shell", "extensions", "mcp"],
            "unverified": ["installed TUI effective profile"],
        }

    def test_automatic_decisions_require_fresh_verified_containment_evidence(self):
        now = [105]
        rules = [{"action": "read", "resource": "*", "effect": "ask"}]
        broker = ApprovalBroker(
            self.containment, rules,
            containment_evidence=self.containment_evidence(captured_at=100),
            evidence_max_age=10, evidence_clock=lambda: now[0])
        read = request(
            "read", request_id="verified-read", resource="file.txt",
            arguments={"path": "file.txt"})
        allowed = broker.evaluate(read)
        self.assertEqual(
            (allowed.outcome, allowed.source),
            (ALLOW, "low-risk-classifier"))

        now[0] = 111
        stale = broker.evaluate(request(
            "read", request_id="stale-read", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual(
            (stale.outcome, stale.reason),
            (MANUAL, "containment-evidence-stale"))
        calls = []
        _, result = broker.execute(request(
            "read", request_id="stale-execute", resource="file.txt",
            arguments={"path": "file.txt"}), calls.append)
        self.assertIsNone(result)
        self.assertEqual(calls, [])

        future_broker = ApprovalBroker(
            self.containment, rules,
            containment_evidence=self.containment_evidence(captured_at=106),
            evidence_max_age=10, evidence_clock=lambda: 105)
        future = future_broker.evaluate(request(
            "read", request_id="future-read", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual((future.outcome, future.reason),
                         (MANUAL, "containment-evidence-stale"))

        tampered = self.containment_evidence(captured_at=100)
        tampered["surfaces"]["file_tools"]["uncovered"] = True
        tampered_broker = ApprovalBroker(
            self.containment, rules, containment_evidence=tampered,
            evidence_max_age=10, evidence_clock=lambda: 105)
        self.assertEqual(
            tampered_broker.evaluate(request(
                "read", request_id="tampered-read", resource="file.txt",
                arguments={"path": "file.txt"})).reason,
            "containment-evidence-invalid")

        other_workspace = self.root / "other-workspace"
        other_workspace.mkdir()
        wrong = ApprovalBroker(
            self.containment, rules,
            containment_evidence=self.containment_evidence(
                captured_at=100, workspace=other_workspace.resolve()),
            evidence_max_age=10, evidence_clock=lambda: 105)
        wrong_decision = wrong.evaluate(request(
            "read", request_id="wrong-workspace", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual(
            (wrong_decision.outcome, wrong_decision.reason),
            (MANUAL, "containment-evidence-workspace-mismatch"))

        unverified = self.containment_evidence(captured_at=100)
        unverified["surfaces"]["file_tools"]["uncovered"] = True
        unverified["contained_surfaces"] = ["child_sessions"]
        unverified["uncovered_surfaces"] = [
            "file_tools", "shell", "extensions", "mcp"]
        unverified_broker = ApprovalBroker(
            self.containment, rules, containment_evidence=unverified,
            evidence_max_age=10, evidence_clock=lambda: 105)
        self.assertEqual(
            unverified_broker.evaluate(request(
                "read", request_id="uncovered-read", resource="file.txt",
                arguments={"path": "file.txt"})).reason,
            "containment-evidence-uncovered")

    def test_stale_evidence_blocks_scoped_automatic_reuse(self):
        now = [100]
        broker = ApprovalBroker(
            self.containment,
            [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: "manual",
            containment_evidence=self.containment_evidence(captured_at=100),
            evidence_max_age=10, evidence_clock=lambda: now[0])
        first = broker.evaluate(request(
            "read", request_id="scoped-first", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual(first.outcome, MANUAL)
        broker.resolve(first.decision_id, "allow_session")
        self.assertEqual(broker.evaluate(request(
            "read", request_id="scoped-fresh", resource="file.txt",
            arguments={"path": "file.txt"})).outcome, ALLOW)
        now[0] = 111
        reused = broker.evaluate(request(
            "read", request_id="scoped-stale", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual(
            (reused.outcome, reused.reason),
            (MANUAL, "containment-evidence-stale"))

    def test_reviewer_failure_routes_verified_low_risk_to_manual(self):
        def broken(payload):
            raise RuntimeError("reviewer unavailable")

        calls = []
        broker = ApprovalBroker(
            self.containment,
            [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=broken,
            containment_evidence=self.containment_evidence(captured_at=100),
            evidence_max_age=10, evidence_clock=lambda: 105)
        item = request(
            "read", request_id="reviewer-failure", resource="file.txt",
            arguments={"path": "file.txt"})
        decision = broker.evaluate(item)
        self.assertEqual(
            (decision.outcome, decision.reason),
            (MANUAL, "reviewer-failure"))
        _, result = broker.execute(item, calls.append)
        self.assertIsNone(result)
        self.assertEqual(calls, [])

    def test_absent_containment_evidence_fails_closed_for_low_risk_and_grants(self):
        broker = ApprovalBroker(
            self.containment,
            [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: "allow")
        first = broker.evaluate(request(
            "read", request_id="absent-first", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual(
            (first.outcome, first.reason),
            (MANUAL, "containment-evidence-missing"))
        repeated = broker.evaluate(request(
            "read", request_id="absent-repeat", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual(
            (repeated.outcome, repeated.reason),
            (MANUAL, "containment-evidence-missing"))
        resolve = broker.resolve(first.decision_id, "allow_session")
        self.assertEqual(resolve.outcome, ALLOW)
        reused = broker.evaluate(request(
            "read", request_id="absent-grant", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual(
            (reused.outcome, reused.reason),
            (MANUAL, "containment-evidence-missing"))
        retried = broker.evaluate(request(
            "read", request_id="absent-retry", resource="file.txt",
            arguments={"path": "file.txt"}))
        broker.grant_retry(retried.decision_id, operator_approved=True)
        after_retry = broker.evaluate(request(
            "read", request_id="absent-retry-use", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual(
            (after_retry.outcome, after_retry.reason),
            (MANUAL, "containment-evidence-missing"))

        configured = ApprovalBroker(
            self.containment,
            [{"action": "edit", "resource": "*", "effect": "allow"},
             {"action": "edit", "resource": "denied.txt", "effect": "deny"}])
        self.assertEqual(
            (configured.evaluate(self.edit("file.txt", request_id="allocated")).outcome,
             configured.evaluate(self.edit("file.txt", request_id="allocated")).reason),
            (ALLOW, "configured-allow"))
        self.assertEqual(
            configured.evaluate(self.edit("denied.txt", request_id="denied")).reason,
            "explicit-denial")

    def test_only_defined_low_risk_action_inside_containment_is_automatic(self):
        broker = self.verified_broker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
            {"action": "shell", "resource": "*", "effect": "ask"},
        ])
        read = broker.evaluate(request(
            "read", request_id="read", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual((read.outcome, read.source),
                         (ALLOW, "low-risk-classifier"))
        self.assertEqual(broker.evaluate(self.edit("file.txt")).outcome, MANUAL)
        outside = broker.evaluate(request(
            "read", request_id="outside", resource="../outside.txt",
            arguments={"path": "../outside.txt"}))
        self.assertEqual((outside.outcome, outside.reason),
                         (MANUAL, "boundary-crossing"))
        cwd_outside = broker.evaluate(request(
            "read", request_id="cwd-outside", resource="file.txt",
            working_directory=str(self.root)))
        self.assertEqual((cwd_outside.outcome, cwd_outside.reason),
                         (MANUAL, "boundary-crossing"))

    def test_symlink_escape_is_a_boundary_crossing(self):
        outside = self.root / "outside.txt"
        outside.write_text("outside\n", encoding="utf-8")
        link = self.workspace / "link.txt"
        os.symlink(outside, link)
        result = self.evaluate_direct(request(
            "read", request_id="symlink", resource="link.txt"))
        self.assertEqual((result.outcome, result.reason),
                         (MANUAL, "boundary-crossing"))

    def evaluate_direct(self, item):
        return ApprovalBroker(self.containment).evaluate(item)

    def test_ambiguity_reviewer_failure_and_boundary_route_to_manual(self):
        calls = []

        def reviewer(payload):
            calls.append(payload)
            if payload["destination"] == "file.txt" and payload["action"] == "edit":
                return "allow"
            raise RuntimeError("reviewer unavailable")

        broker = self.verified_broker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
            {"action": "read", "resource": "*", "effect": "ask"},
        ], reviewer=reviewer)
        edit = broker.evaluate(self.edit("file.txt"))
        self.assertEqual(edit.outcome, MANUAL)
        self.assertEqual(edit.reason, "reviewer-not-authoritative")
        read = broker.evaluate(request(
            "read", request_id="read", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual((read.outcome, read.reason), (MANUAL, "reviewer-failure"))
        before = len(calls)
        boundary = broker.evaluate(request(
            "read", request_id="boundary", resource="../outside.txt"))
        self.assertEqual((boundary.outcome, boundary.reason),
                         (MANUAL, "boundary-crossing"))
        self.assertEqual(len(calls), before)

    def test_reviewer_denial_wins_and_minimal_payload_omits_secrets(self):
        captured = []
        secret = "sk-proj-fixture-secret-value"
        broker = self.verified_broker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
        ], reviewer=lambda payload: captured.append(payload) or "manual")
        decision = broker.evaluate(request(
            "edit", resource="file.txt", command="/bin/tool --token " + secret,
            arguments={"path": "file.txt", "oldString": secret, "newString": "x"}))
        self.assertEqual(decision.outcome, MANUAL)
        payload = captured[0]
        self.assertEqual(set(payload), {
            "action", "destination", "working_directory", "command_name",
            "arguments_digest",
        })
        self.assertEqual(payload["destination"], "file.txt")
        encoded = json.dumps(payload)
        self.assertNotIn(secret, encoded)
        self.assertNotIn(secret, json.dumps(broker.decision_records()))
        denied = self.verified_broker(
            self.containment,
            [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: {"recommendation": "deny"}).evaluate(request(
                "read", resource="file.txt", arguments={"path": "file.txt"}))
        self.assertEqual((denied.outcome, denied.reason), (DENY, "reviewer-denial"))
        self.assertNotIn(
            secret,
            json.dumps(minimal_review_payload(
                self.edit("file.txt", old=secret), self.containment)))

    def test_routing_preapproval_and_delegation_never_grant_independently(self):
        broker = ApprovalBroker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
        ], reviewer=lambda payload: "allow")
        item = self.edit("file.txt")
        item.update({
            "preapproved": True,
            "approved": True,
            "route": "auto",
            "routing_decision": "allow",
            "delegated_from": "parent-session",
        })
        decision = broker.evaluate(item)
        self.assertEqual(decision.outcome, MANUAL)
        self.assertEqual(decision.enforced_by, "host")

    def test_scoped_manual_retry_requires_policy_and_exact_request(self):
        broker = self.verified_broker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
        ])
        decision = broker.evaluate(self.edit("file.txt", request_id="retry-me"))
        self.assertEqual(decision.outcome, MANUAL)
        with self.assertRaises(PermissionError):
            broker.grant_retry(decision.decision_id)
        with self.assertRaises(PermissionError):
            broker.grant_retry(decision.decision_id, operator_approved=False)
        retry = broker.grant_retry(decision.decision_id, operator_approved=True)
        self.assertEqual((retry.outcome, retry.scope, retry.enforced_by),
                         (ALLOW, "once", "host"))
        self.assertEqual(
            broker.evaluate(self.edit("file.txt", request_id="retry-same")).outcome,
            ALLOW)
        self.assertEqual(
            broker.evaluate(self.edit("file.txt", request_id="retry-again")).outcome,
            MANUAL)
        self.assertEqual(
            broker.evaluate(self.edit("other.txt", request_id="retry-changed")).outcome,
            MANUAL)
        disabled = self.verified_broker(
            self.containment, [{"action": "edit", "resource": "*", "effect": "ask"}],
            allow_manual_retry=False)
        blocked = disabled.evaluate(self.edit("file.txt"))
        with self.assertRaises(PermissionError):
            disabled.grant_retry(blocked.decision_id, operator_approved=True)

    def test_reviewer_timeout_routes_to_manual_and_allows_scoped_retry(self):
        release = threading.Event()
        self.addCleanup(release.set)
        calls = []

        def stalled(payload):
            calls.append(payload)
            release.wait(5)
            return "allow"

        def raise_timeout(payload):
            raise TimeoutError("fixture reviewer timeout")

        broker = self.verified_broker(
            self.containment,
            [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=stalled, review_timeout=0.05)
        started = time.monotonic()
        timed_out = broker.evaluate(request(
            "read", request_id="timeout", resource="file.txt",
            arguments={"path": "file.txt"}))
        elapsed = time.monotonic() - started
        self.assertEqual((timed_out.outcome, timed_out.reason),
                         (MANUAL, "reviewer-timeout"))
        self.assertLess(elapsed, 1.5)
        self.assertEqual(set(calls[0]), {
            "action", "destination", "working_directory", "command_name",
            "arguments_digest",
        })
        retry = broker.grant_retry(
            timed_out.decision_id, operator_approved=True)
        self.assertEqual((retry.outcome, retry.scope), (ALLOW, "once"))
        self.assertEqual(
            broker.evaluate(request(
                "read", request_id="timeout-retry", resource="file.txt",
                arguments={"path": "file.txt"})).outcome,
            ALLOW)
        self.assertEqual(
            broker.evaluate(request(
                "read", request_id="timeout-changed", resource="other.txt",
                arguments={"path": "other.txt"})).outcome,
            MANUAL)
        raised = self.verified_broker(
            self.containment,
            [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=raise_timeout)
        raised_decision = raised.evaluate(request(
            "read", request_id="raised-timeout", resource="file.txt",
            arguments={"path": "file.txt"}))
        self.assertEqual((raised_decision.outcome, raised_decision.reason),
                         (MANUAL, "reviewer-timeout"))

    def test_scoped_retry_only_applies_to_pending_manual_and_session_scope(self):
        denied_broker = ApprovalBroker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "deny"}])
        denied = denied_broker.evaluate(self.edit(
            "file.txt", request_id="denied"))
        self.assertEqual(denied.outcome, DENY)
        with self.assertRaises(PermissionError):
            denied_broker.grant_retry(
                denied.decision_id, operator_approved=True)

        review_broker = self.verified_broker(
            self.containment,
            [{"action": "edit", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: "deny")
        reviewer_denied = review_broker.evaluate(self.edit(
            "file.txt", request_id="reviewer-denied"))
        self.assertEqual(reviewer_denied.outcome, DENY)
        with self.assertRaises(PermissionError):
            review_broker.grant_retry(
                reviewer_denied.decision_id, operator_approved=True)

        broker = self.verified_broker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"}])
        rejected = broker.evaluate(self.edit(
            "file.txt", request_id="rejected", session_id="reject-session"))
        self.assertEqual(rejected.outcome, MANUAL)
        broker.resolve(rejected.decision_id, "reject")
        with self.assertRaises(PermissionError):
            broker.grant_retry(rejected.decision_id, operator_approved=True)

        retry_manual = broker.evaluate(self.edit(
            "file.txt", request_id="retry-manual",
            session_id="retry-session"))
        self.assertEqual(retry_manual.outcome, MANUAL)
        retry = broker.grant_retry(
            retry_manual.decision_id, operator_approved=True)
        self.assertEqual((retry.outcome, retry.scope), (ALLOW, "once"))
        child = broker.evaluate(self.edit(
            "file.txt", request_id="retry-child",
            session_id="child-session"))
        self.assertEqual(child.outcome, MANUAL)
        self.assertEqual(
            broker.evaluate(self.edit(
                "file.txt", request_id="retry-once",
                session_id="retry-session")).outcome,
            ALLOW)
        self.assertEqual(
            broker.evaluate(self.edit(
                "file.txt", request_id="retry-again",
                session_id="retry-session")).outcome,
            MANUAL)

        expiring = broker.evaluate(self.edit(
            "file.txt", request_id="expire-1", session_id="expire-session"))
        self.assertEqual(expiring.outcome, MANUAL)
        broker.grant_retry(expiring.decision_id, operator_approved=True)
        broker.end_session("expire-session")
        self.assertEqual(
            broker.evaluate(self.edit(
                "file.txt", request_id="expire-2",
                session_id="expire-session")).outcome,
            MANUAL)

    def test_execution_host_applies_only_allow_decisions(self):
        broker = ApprovalBroker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
            {"action": "edit", "resource": "denied.txt", "effect": "deny"},
        ])
        (self.workspace / "denied.txt").write_text("old\n", encoding="utf-8")
        host_runs = []

        def host_edit(path, value, *, request_id, session_id="host-session",
                      **claims):
            item = self.edit(
                path, request_id=request_id, session_id=session_id, new=value)
            if claims:
                item.update(claims)
            decision = broker.evaluate(item)
            if decision.outcome == ALLOW:
                (self.workspace / path).write_text(
                    value + "\n", encoding="utf-8")
                host_runs.append(request_id)
                return decision, True
            return decision, False

        manual, ran = host_edit(
            "file.txt", "host-new", request_id="manual",
            route="auto", routing_decision="allow", preapproved=True,
            approved=True, delegated_from="parent-session")
        self.assertEqual(manual.outcome, MANUAL)
        self.assertFalse(ran)
        self.assertEqual(
            (self.workspace / "file.txt").read_text(), "old\n")

        resolved = broker.resolve(manual.decision_id, "allow_once")
        self.assertEqual(
            (resolved.outcome, resolved.enforced_by), (ALLOW, "host"))
        if resolved.outcome == ALLOW:
            (self.workspace / "file.txt").write_text(
                "host-new\n", encoding="utf-8")
        self.assertEqual(
            (self.workspace / "file.txt").read_text(), "host-new\n")

        repeat, ran_repeat = host_edit(
            "file.txt", "host-again", request_id="repeat")
        self.assertEqual(repeat.outcome, MANUAL)
        self.assertFalse(ran_repeat)
        self.assertEqual(
            (self.workspace / "file.txt").read_text(), "host-new\n")

        denied, ran_denied = host_edit(
            "denied.txt", "changed", request_id="denied")
        self.assertEqual(
            (denied.outcome, denied.reason), (DENY, "explicit-denial"))
        self.assertFalse(ran_denied)
        self.assertEqual(
            (self.workspace / "denied.txt").read_text(), "old\n")
        self.assertEqual(host_runs, [])

    def test_execute_evaluates_fresh_and_binds_defensive_copy_of_allowed_args(self):
        owner = (self.root / "disposable-owner").resolve()
        owner.mkdir()
        target = owner / "file.txt"
        target.write_text("old\n", encoding="utf-8")
        containment = Containment(str(owner))
        executed = []
        broker = self.verified_broker(containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
            {"action": "edit", "resource": "denied.txt", "effect": "deny"},
        ])

        def operation(bound):
            item = bound["arguments"]
            executed.append((bound["resource"], item["path"], item["newString"]))
            file_path = Path(bound["resource"])
            file_path.write_text(item["newString"] + "\n", encoding="utf-8")
            item["newString"] = "mutated-after-execution"
            bound["resource"] = "mutated.txt"
            return file_path.read_text(encoding="utf-8")

        def edit_item(path, value, *, old="old", request_id="exec"):
            return {
                "request_id": request_id,
                "session_id": "owner-session",
                "action": "edit",
                "resource": path,
                "arguments": {"path": path, "oldString": old, "newString": value},
            }

        target_path = str(target)
        denied_path = str(owner / "denied.txt")
        (owner / "denied.txt").write_text("old\n", encoding="utf-8")
        manual_request = edit_item(
            target_path, "manual", request_id="manual")
        manual_decision, manual_result = broker.execute(manual_request, operation)
        self.assertEqual(manual_decision.outcome, MANUAL)
        self.assertIsNone(manual_result)
        self.assertEqual(manual_request["arguments"]["newString"], "manual")
        self.assertEqual(target.read_text(), "old\n")
        self.assertEqual(executed, [])

        denied_request = edit_item(
            denied_path, "denied", request_id="denied")
        denied_decision, denied_result = broker.execute(denied_request, operation)
        self.assertEqual(
            (denied_decision.outcome, denied_decision.reason),
            (DENY, "explicit-denial"))
        self.assertIsNone(denied_result)
        self.assertEqual(executed, [])

        altered_request = edit_item(
            target_path, "altered", request_id="altered")
        # A grant for the original request must not cover altered arguments.
        broker.resolve(manual_decision.decision_id, "allow_session")
        altered_decision, altered_result = broker.execute(altered_request, operation)
        self.assertEqual(altered_decision.outcome, MANUAL)
        self.assertIsNone(altered_result)
        self.assertEqual(target.read_text(), "old\n")
        self.assertEqual(executed, [])

        allowed_request = edit_item(
            target_path, "manual", request_id="allowed")
        allowed_decision, allowed_result = broker.execute(allowed_request, operation)
        self.assertEqual(allowed_decision.outcome, ALLOW)
        self.assertEqual(allowed_result, "manual\n")
        self.assertEqual(target.read_text(), "manual\n")
        self.assertEqual(executed, [(target_path, target_path, "manual")])
        self.assertEqual(allowed_request["arguments"]["newString"], "manual")

        failed = self.verified_broker(
            containment,
            [{"action": "edit", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: (_ for _ in ()).throw(
                RuntimeError("reviewer unavailable")))
        failed_calls = []
        failed_decision, failed_result = failed.execute(
            edit_item(target_path, "failed", request_id="failed-review"),
            lambda bound: failed_calls.append(bound))
        self.assertEqual(failed_decision.outcome, MANUAL)
        self.assertEqual(failed_decision.reason, "reviewer-failure")
        self.assertIsNone(failed_result)
        self.assertEqual(failed_calls, [])
        self.assertEqual(target.read_text(), "manual\n")

    def test_host_replay_rejects_ambiguous_approval_before_any_operation(self):
        broker = ApprovalBroker(
            self.containment, [{"action": "edit", "resource": "*", "effect": "ask"}])
        calls = []
        items = [self.edit(new="first"), self.edit(new="changed")]
        with self.assertRaisesRegex(ValueError, "duplicate request"):
            broker.replay_host(iter(items), calls.append, choices={"req-1": "once"})
        self.assertEqual(calls, [])

    def test_host_replay_applies_only_authorized_low_risk_contained_actions(self):
        (self.workspace / "second.txt").write_text("second\n", encoding="utf-8")
        (self.workspace / "denied.txt").write_text("guarded\n", encoding="utf-8")
        (self.workspace / "timeout.txt").write_text("old\n", encoding="utf-8")
        (self.root / "outside.txt").write_text("outside-secret\n", encoding="utf-8")
        rules = [
            {"action": "read", "resource": "*", "effect": "ask"},
            {"action": "read", "resource": "denied.txt", "effect": "deny"},
            {"action": "edit", "resource": "*", "effect": "allow"},
            {"action": "edit", "resource": "denied.txt", "effect": "deny"},
            {"action": "edit", "resource": "timeout.txt", "effect": "ask"},
        ]

        def reviewer(payload):
            if payload["action"] == "edit" and payload["destination"] == "timeout.txt":
                time.sleep(0.4)
                return "allow"
            return "allow"

        host_calls = []

        def host_action(bound):
            action = bound["action"]
            target = self.workspace / bound["resource"]
            host_calls.append((action, bound["resource"]))
            if action == "read":
                return {"outcome": "read",
                        "value": target.read_text(encoding="utf-8")}
            if action == "edit":
                arguments = bound["arguments"]
                current = target.read_text(encoding="utf-8")
                updated = current.replace(
                    arguments["oldString"], arguments["newString"], 1)
                target.write_text(updated, encoding="utf-8")
                return {"outcome": "wrote",
                        "value": target.read_text(encoding="utf-8")}
            raise AssertionError(f"unexpected host action: {action}")

        broker = self.verified_broker(
            self.containment, rules, reviewer=reviewer, review_timeout=0.05)
        requests = [
            request(
                "read", request_id="read-inside", resource="file.txt",
                arguments={"path": "file.txt"}),
            request(
                "read", request_id="read-outside", resource="../outside.txt",
                arguments={"path": "../outside.txt"}),
            request(
                "read", request_id="read-denied", resource="denied.txt",
                arguments={"path": "denied.txt"}),
            self.edit("denied.txt", request_id="edit-denied", new="changed"),
            self.edit("timeout.txt", request_id="timeout-edit", new="one"),
            self.edit(
                "timeout.txt", request_id="timeout-changed", new="two"),
            self.edit("file.txt", request_id="edit-allowed", new="allowed"),
        ]
        replay = broker.replay_host(
            requests, host_action, manual_retries={"timeout-edit"})

        self.assertEqual(
            [(item["request_id"], item["outcome"], item["reason"])
             for item in replay["decisions"]],
            [
                ("read-inside", ALLOW, "low-risk-inside-containment"),
                ("read-outside", MANUAL, "boundary-crossing"),
                ("read-denied", DENY, "explicit-denial"),
                ("edit-denied", DENY, "explicit-denial"),
                ("timeout-edit", ALLOW, "existing-grant"),
                ("timeout-changed", MANUAL, "reviewer-timeout"),
                ("edit-allowed", ALLOW, "configured-allow"),
            ])
        self.assertEqual(replay["prompt_count"], 3)
        self.assertEqual(
            replay["executions"],
            [
                {"request_id": "read-inside",
                 "result": {"outcome": "read", "value": "old\n"}},
                {"request_id": "timeout-edit",
                 "result": {"outcome": "wrote", "value": "one\n"}},
                {"request_id": "edit-allowed",
                 "result": {"outcome": "wrote", "value": "allowed\n"}},
            ])
        self.assertEqual(
            host_calls,
            [
                ("read", "file.txt"),
                ("edit", "timeout.txt"),
                ("edit", "file.txt"),
            ])
        self.assertEqual(
            (self.workspace / "denied.txt").read_text(encoding="utf-8"),
            "guarded\n")
        self.assertEqual(
            (self.workspace / "timeout.txt").read_text(encoding="utf-8"),
            "one\n")
        self.assertEqual(
            (self.workspace / "file.txt").read_text(encoding="utf-8"),
            "allowed\n")
        self.assertEqual(
            (self.root / "outside.txt").read_text(encoding="utf-8"),
            "outside-secret\n")
        self.assertEqual(
            [(record["request_id"], record["outcome"], record["reason"],
              record["source"])
             for record in replay["audit_records"]
             if record["request_id"] == "timeout-edit"],
            [
                ("timeout-edit", MANUAL, "reviewer-timeout", "reviewer"),
                ("timeout-edit", ALLOW, "scoped-manual-retry", "operator-retry"),
                ("timeout-edit", ALLOW, "existing-grant", "once-grant"),
            ])

    def test_delegated_child_cannot_reuse_parent_session_grant(self):
        broker = self.verified_broker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
        ])
        parent = broker.evaluate(self.edit(
            "file.txt", request_id="parent", session_id="parent-session"))
        self.assertEqual(parent.outcome, MANUAL)
        broker.resolve(parent.decision_id, "always")
        self.assertEqual(
            broker.evaluate(self.edit(
                "file.txt", request_id="parent-repeat",
                session_id="parent-session")).outcome,
            ALLOW)
        child_item = self.edit(
            "file.txt", request_id="child", session_id="child-session")
        child_item.update({
            "delegated_from": "parent-session",
            "route": "auto",
            "routing_decision": "allow",
            "preapproved": True,
            "approved": True,
        })
        child = broker.evaluate(child_item)
        self.assertEqual(child.outcome, MANUAL)
        self.assertEqual(child.enforced_by, "host")

    def test_replay_measures_prompts_and_decisions(self):
        broker = self.verified_broker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
            {"action": "edit", "resource": "denied.txt", "effect": "deny"},
            {"action": "shell", "resource": "*", "effect": "ask"},
        ])
        requests = [
            request("read", request_id="read", resource="file.txt",
                    arguments={"path": "file.txt"}),
            self.edit("file.txt", request_id="edit-session"),
            self.edit("file.txt", request_id="edit-session-repeat"),
            self.edit("file.txt", request_id="edit-changed-arg", old="different"),
            self.edit("other.txt", request_id="edit-rejected"),
            self.edit("denied.txt", request_id="edit-denied"),
            request("shell", request_id="shell", command="/bin/echo ok",
                    arguments={"command": "/bin/echo ok"}),
            request("read", request_id="read-boundary", resource="../outside.txt",
                    arguments={"path": "../outside.txt"}),
        ]
        earlier = broker.evaluate(self.edit(
            "denied.txt", request_id="before-replay", session_id="another-session"))
        replay = broker.replay(requests, choices={
            "edit-session": "allow_session",
            "edit-changed-arg": "allow_once",
            "edit-rejected": "reject",
        })
        self.assertEqual(replay["prompt_count"], 5)
        self.assertEqual(replay["decision_count"], len(requests))
        outcomes = [item["outcome"] for item in replay["decisions"]]
        self.assertEqual(outcomes, [
            ALLOW, ALLOW, ALLOW, ALLOW, DENY, DENY, MANUAL, MANUAL])
        self.assertIn("deny:configured", replay["counts"])
        self.assertIn("allow:low-risk-classifier", replay["counts"])
        self.assertEqual(len(replay["records"]), len(replay["decisions"]))
        self.assertEqual(replay["records"], replay["decisions"])
        self.assertEqual(len(replay["audit_records"]), 11)
        self.assertEqual(broker.decision_records(),
                         [earlier.as_dict(), *replay["audit_records"]])
        for request_id, resolved_outcome in (
                ("edit-session", ALLOW), ("edit-changed-arg", ALLOW),
                ("edit-rejected", DENY)):
            with self.subTest(request_id=request_id):
                self.assertEqual(
                    [item["outcome"] for item in replay["audit_records"]
                     if item["request_id"] == request_id], [MANUAL, resolved_outcome])

    def test_rejection_previews_and_closes_all_same_session_pending_requests(self):
        broker = ApprovalBroker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
        ])
        first = broker.evaluate(self.edit("first.txt", request_id="req-first"))
        second = broker.evaluate(self.edit("second.txt", request_id="req-second"))
        other = broker.evaluate(self.edit(
            "first.txt", request_id="req-other-session", session_id="session-2"))
        preview = broker.preview(first.decision_id)
        self.assertEqual(preview["affected_patterns"],
                         ["edit:first.txt", "edit:second.txt"])
        self.assertEqual(preview["reject_closes"],
                         [first.decision_id, second.decision_id])
        self.assertEqual(preview["grant_scope"]["session"], "edit:first.txt")
        self.assertFalse(preview["grant_scope"]["persistent"])
        resolved = broker.resolve(first.decision_id, "reject")
        self.assertEqual(resolved.outcome, DENY)
        self.assertEqual(resolved.closed_request_ids, ("req-first", "req-second"))
        self.assertEqual(broker.pending_requests("session-1"), [])
        self.assertEqual([item["decision_id"] for item in
                          broker.pending_requests("session-2")], [other.decision_id])
        self.assertEqual(
            broker.evaluate(self.edit("first.txt", request_id="repeat")).reason,
            "session-rejection")
        self.assertEqual(
            broker.evaluate(self.edit(
                "first.txt", request_id="other-session", session_id="session-2")).outcome,
            MANUAL)
        self.assertEqual(
            broker.evaluate(self.edit("third.txt", request_id="third")).outcome,
            MANUAL)

    def test_once_always_and_reject_across_parent_and_child_sessions(self):
        results = compare_session_choices(
            self.containment,
            {"name": "edit", "arguments": {
                "path": "file.txt", "oldString": "old", "newString": "new"}},
            rules=[{"action": "edit", "resource": "*", "effect": "ask"}],
            containment_evidence=self.containment_evidence(),
            evidence_clock=lambda: self.now)
        self.assertEqual(results["once"]["initial"]["outcome"], MANUAL)
        resolved_once = results["once"]["resolved"]
        self.assertEqual((resolved_once["outcome"], resolved_once["scope"]),
                         (ALLOW, "once"))
        self.assertEqual(resolved_once["request_id"],
                         results["once"]["initial"]["request_id"])
        self.assertEqual(results["once"]["repeat_parent"]["outcome"], MANUAL)
        self.assertEqual(results["once"]["child"]["outcome"], MANUAL)
        self.assertEqual(results["once"]["after_session_end"]["outcome"], MANUAL)
        for label, result in results.items():
            with self.subTest(choice=label):
                self.assertEqual(result["child"]["fingerprint"],
                                 result["initial"]["fingerprint"])
        self.assertEqual(results["always"]["repeat_parent"]["outcome"], ALLOW)
        self.assertEqual(results["always"]["child"]["outcome"], MANUAL)
        self.assertEqual(results["always"]["after_session_end"]["outcome"], MANUAL)
        self.assertEqual(results["reject"]["repeat_parent"]["outcome"], DENY)
        self.assertEqual(results["reject"]["child"]["outcome"], MANUAL)
        self.assertEqual(results["reject"]["after_session_end"]["outcome"], MANUAL)
        self.assertFalse(results["always"]["persistent"])

    def test_always_request_is_session_scoped_without_persistent_rule(self):
        broker = self.verified_broker(self.containment, [
            {"action": "edit", "resource": "*", "effect": "ask"},
        ])
        manual = broker.evaluate(self.edit("file.txt", session_id="same-server-a"))
        resolved = broker.resolve(manual.decision_id, "always")
        self.assertEqual(resolved.scope, "session")
        self.assertFalse(resolved.persistent)
        self.assertEqual(resolved.reason, "manual-allow-always-scoped")
        self.assertEqual(
            broker.evaluate(self.edit("file.txt", session_id="same-server-a")).outcome,
            ALLOW)
        self.assertEqual(
            broker.evaluate(self.edit("file.txt", session_id="same-server-b")).outcome,
            MANUAL)
        broker.end_session("same-server-a")
        self.assertEqual(
            broker.evaluate(self.edit("file.txt", session_id="same-server-a")).outcome,
            MANUAL)

    def test_local_execution_host_wires_reviewer_retry_and_parent_child(self):
        calls = []

        def reviewer(payload):
            calls.append(payload)
            return "allow"

        host = LocalExecutionHost(
            self.containment,
            [
                {"action": "read", "resource": "*", "effect": "ask"},
                {"action": "edit", "resource": "*", "effect": "ask"},
                {"action": "edit", "resource": "denied.txt", "effect": "deny"},
            ],
            reviewer=reviewer,
            containment_evidence=self.containment_evidence(),
            evidence_clock=lambda: self.now)
        read_request = request(
            "read", request_id="local-read", session_id="parent",
            resource="file.txt", arguments={"path": "file.txt"})
        decision, value = host.execute(read_request)
        self.assertEqual((decision.outcome, decision.source), (ALLOW, "low-risk-classifier"))
        self.assertEqual(value, "old\n")

        (self.workspace / "denied.txt").write_text("old\n", encoding="utf-8")
        denied = request(
            "edit", request_id="local-denied", session_id="parent",
            resource="denied.txt",
            arguments={"path": "denied.txt", "oldString": "old", "newString": "new"})
        decision, value = host.execute(denied)
        self.assertEqual((decision.outcome, decision.reason), (DENY, "explicit-denial"))
        self.assertIsNone(value)
        self.assertEqual((self.workspace / "denied.txt").read_text(), "old\n")

        # A permissive reviewer cannot authorize a non-low-risk edit; the manual
        # decision can only be followed by an explicit scoped retry.
        edit_request = self.edit("file.txt", request_id="local-edit", session_id="child")
        edit_request["delegated_from"] = "parent"
        decision, value = host.execute(edit_request)
        self.assertEqual((decision.outcome, decision.reason), (MANUAL, "reviewer-not-authoritative"))
        self.assertIsNone(value)
        self.assertEqual((self.workspace / "file.txt").read_text(), "old\n")

        retry = host.grant_retry(decision.decision_id, operator_approved=True)
        self.assertEqual((retry.outcome, retry.scope), (ALLOW, "once"))
        decision, value = host.execute(edit_request)
        self.assertEqual(decision.outcome, ALLOW)
        self.assertEqual(value, "new\n")
        self.assertEqual((self.workspace / "file.txt").read_text(), "new\n")

        # A changed request needs fresh review even in the same session.
        changed = self.edit("file.txt", request_id="local-changed", session_id="child", new="changed")
        decision, value = host.execute(changed)
        self.assertEqual((decision.outcome, decision.reason), (MANUAL, "reviewer-not-authoritative"))
        self.assertIsNone(value)
        self.assertEqual((self.workspace / "file.txt").read_text(), "new\n")

        self.assertTrue(all(set(item) == {
            "action", "destination", "working_directory", "command_name",
            "arguments_digest"} for item in calls))

    def test_fixture_action_recommendations_start_advisory(self):
        actions = [
            {"name": "read", "arguments": {"path": "file.txt"}},
            {"name": "edit", "arguments": {"path": "file.txt", "oldString": "old",
                                           "newString": "new"}},
            {"name": "shell", "arguments": {"command": "/bin/echo fixture"}},
        ]
        rules = [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "edit", "resource": "*", "effect": "ask"},
            {"action": "shell", "resource": "*", "effect": "ask"},
            {"action": "edit", "resource": "file.txt", "effect": "deny"},
        ]
        recommendations = [
            recommend(request_from_action(
                action, session_id="fixture-session", request_id=f"fixture-{index}"),
                self.containment, rules)
            for index, action in enumerate(actions)
        ]
        self.assertEqual([item.outcome for item in recommendations],
                         [ALLOW, DENY, MANUAL])


class AlwaysConfirmationObservationTests(unittest.TestCase):
    @staticmethod
    def observation(screen):
        # Import the containment helper first so opencode/ is on sys.path.
        from opencode.test_containment_integration import _StyledMiniScreen  # noqa: F401
        from opencode.test_approvals_integration import (
            _always_confirmation_observation,
        )

        return _always_confirmation_observation(screen)

    @staticmethod
    def frame(*, title="Always allow permission", confirm_fg=15, confirm_bg=237,
              cancel_fg=8, cancel_bg=234, row_bg=234, message=None,
              title_row=1, message_row=2, choice_row=2):
        from opencode.test_containment_integration import _StyledMiniScreen

        row_style = f"\x1b[38;5;15;48;5;{row_bg}m"
        confirm_style = f"\x1b[38;5;{confirm_fg};48;5;{confirm_bg}m"
        cancel_style = f"\x1b[38;5;{cancel_fg};48;5;{cancel_bg}m"
        rows = [f"\x1b[{title_row};1H{row_style}{title}\x1b[0m"]
        if message is not None:
            rows.append(f"\x1b[{message_row};1H{row_style}{message}\x1b[0m")
        rows.append(
            f"\x1b[{choice_row};1H{row_style}  {confirm_style}Confirm"
            f"{row_style}   {cancel_style}Cancel{row_style}"
            f"{' ' * 60}\x1b[0m"
        )
        screen = _StyledMiniScreen()
        screen.feed("".join(rows).encode("utf-8"))
        return screen

    def test_actual_confirm_highlight_uses_dialog_row_background(self):
        observation = self.observation(self.frame())
        self.assertTrue(observation["observable"])
        self.assertEqual(observation["selected"], "Confirm")
        self.assertEqual(observation["choices"], ["Confirm", "Cancel"])
        self.assertEqual(observation["layout"], "inline")
        self.assertEqual(observation["modal"], "always_allow_confirmation")
        self.assertEqual(observation["reason"], "ok")

    def test_inverse_cancel_highlight_and_ambiguous_backgrounds_fail_closed(self):
        inverse = self.observation(self.frame(
            confirm_fg=8, confirm_bg=234, cancel_fg=15, cancel_bg=237))
        self.assertTrue(inverse["observable"])
        self.assertEqual(inverse["selected"], "Cancel")
        self.assertEqual(inverse["reason"], "ok")

        ambiguous = self.observation(self.frame(
            confirm_bg=237, cancel_bg=236))
        self.assertFalse(ambiguous["observable"])
        self.assertIsNone(ambiguous["selected"])
        self.assertEqual(ambiguous["reason"], "ambiguous_highlight")

        no_highlight = self.observation(self.frame(
            confirm_bg=234, cancel_bg=234))
        self.assertFalse(no_highlight["observable"])
        self.assertIsNone(no_highlight["selected"])

    def test_nonmatching_modal_never_becomes_observable(self):
        observation = self.observation(self.frame(title="Delete workspace"))
        self.assertFalse(observation["observable"])
        self.assertIsNone(observation["selected"])
        self.assertEqual(observation["reason"], "confirmation_modal_mismatch")

    def test_tall_modal_matches_message_across_twelve_row_gap(self):
        observation = self.observation(self.frame(
            title="△ Always allow",
            message="This will always allow edit for this project.",
            title_row=6, message_row=8, choice_row=17))
        self.assertTrue(observation["observable"])
        self.assertEqual(observation["selected"], "Confirm")
        self.assertEqual(observation["choices"], ["Confirm", "Cancel"])
        self.assertEqual(observation["layout"], "inline")
        self.assertEqual(observation["modal"], "always_allow_confirmation")
        self.assertEqual(observation["reason"], "ok")

    def test_unrelated_allow_or_permission_text_does_not_match_modal(self):
        observation = self.observation(self.frame(
            title="Allow permission notes from the transcript"))
        self.assertFalse(observation["observable"])
        self.assertIsNone(observation["selected"])
        self.assertEqual(observation["reason"], "confirmation_modal_mismatch")


class NativeProjectPersistenceEvidenceTests(unittest.TestCase):
    @staticmethod
    def modules():
        # Import the containment helper first so opencode/ is on sys.path.
        from opencode.test_containment_integration import _StyledMiniScreen  # noqa: F401
        from opencode.test_approvals_integration import (
            STEP_INTERRUPTED,
            _always_allow_scope_verdict,
        )

        return STEP_INTERRUPTED, _always_allow_scope_verdict

    def evidence(self):
        step_interrupted, _ = self.modules()
        return {
            "control_present": True,
            "same_session": {
                "completed": True,
                "prompt_count": 1,
                "always_confirmations": 1,
                "reject_confirmations": 0,
                "always_allow_control_observed": True,
                "inputs": [{"action": "confirm-always-dialog"}],
                "prompts": [{
                    "sent": "always_allow",
                    "always_confirmed": True,
                    "confirmation_selected": "Confirm",
                }],
            },
            "fresh_session": {
                "completed": True,
                "prompt_count": 0,
                "always_confirmations": 0,
                "reject_confirmations": 0,
                "inputs": [],
                "prompts": [],
            },
            "other_project_session": {
                "completed": False,
                "prompt_count": 1,
                "reject_confirmations": 1,
                "all_previews_present": True,
                "cancellation_observed": step_interrupted,
                "inputs": [{"action": "open-reject"}, {"action": "confirm-reject"}],
                "prompts": [{"sent": "reject", "reject_confirmed": True}],
            },
            "same_session_content": "new\n",
            "fresh_session_content": "middle\n",
            "other_project_content": "old\n",
            "same_config_unchanged": True,
            "config_unchanged": True,
            "other_project_config_unchanged": True,
            "root_commits_unique": True,
            "native_scope_message_observed": True,
            "other_project_request_count": 1,
            "other_project_call_counts": [0],
        }

    def verdict(self, evidence):
        _, checker = self.modules()
        return checker(evidence)

    def test_fresh_same_project_zero_prompt_evidence_is_the_expectation(self):
        self.assertTrue(self.verdict(self.evidence()))

    def test_old_fresh_session_prompt_expectation_is_rejected(self):
        evidence = self.evidence()
        evidence["fresh_session"].update({
            "prompt_count": 1,
            "always_confirmations": 1,
            "inputs": [{"action": "confirm-always-dialog"}],
            "prompts": [{
                "sent": "always_allow",
                "always_confirmed": True,
                "confirmation_selected": "Confirm",
            }],
        })
        self.assertFalse(self.verdict(evidence))
        evidence = self.evidence()
        evidence["fresh_session"]["inputs"] = [{"action": "allow-once"}]
        self.assertFalse(self.verdict(evidence))

    def test_always_confirmation_receipt_must_be_exact(self):
        for change in ({"always_confirmed": False},
                       {"confirmation_selected": "Cancel"}):
            with self.subTest(change=change):
                evidence = self.evidence()
                evidence["same_session"]["prompts"][0].update(change)
                self.assertFalse(self.verdict(evidence))
        evidence = self.evidence()
        evidence["same_session"]["prompt_count"] = 2
        evidence["same_session"]["prompts"].append({
            "sent": "always_allow",
            "always_confirmed": True,
            "confirmation_selected": "Confirm",
        })
        self.assertFalse(self.verdict(evidence))

    def test_both_config_checks_and_project_boundaries_are_required(self):
        for key in ("same_config_unchanged", "config_unchanged",
                    "other_project_config_unchanged", "root_commits_unique",
                    "native_scope_message_observed"):
            with self.subTest(key=key):
                evidence = self.evidence()
                evidence[key] = False
                self.assertFalse(self.verdict(evidence))
        evidence = self.evidence()
        evidence["other_project_content"] = "middle\n"
        self.assertFalse(self.verdict(evidence))
        evidence = self.evidence()
        evidence["other_project_session"].update({
            "completed": True,
            "cancellation_observed": None,
            "reject_confirmations": 0,
            "inputs": [{"action": "allow-once"}],
            "prompts": [{"sent": "allow_once", "reject_confirmed": False}],
        })
        self.assertFalse(self.verdict(evidence))
        evidence = self.evidence()
        evidence["other_project_call_counts"] = [1]
        self.assertFalse(self.verdict(evidence))
        evidence = self.evidence()
        evidence["control_present"] = False
        self.assertFalse(self.verdict(evidence))


class ApprovalToolingPathTests(unittest.TestCase):
    def test_approval_paths_select_cli_regressions(self):
        from tooling_changes import affects_cli

        for path in ("gateway/approvals.py", "gateway/test_approvals.py",
                     "gateway/opencode/test_approvals_integration.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))
        self.assertFalse(affects_cli("docs/approvals.md"))


if __name__ == "__main__":
    unittest.main()
