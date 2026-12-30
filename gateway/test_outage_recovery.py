"""Prerequisite-independent synthetic fixtures for outage recovery.

These tests call existing local interfaces using temporary directories, synthetic
credentials and fake transport only. They do not activate routes, read user state,
make network requests or spend provider credits.
"""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
import uuid

try:
    from .account_usage import report as usage_report
    from .broker import Broker, Deployment, Handler, response_chunks
    from .delivery_evidence import Candidate, CriterionEvidence, ReviewEvidence
    from .delivery_recovery import Journal, RecoveryConflict
    from .delivery_revision import derive_revision_digest, derive_scope_digest
    from .paid_fallback import generate_guarded
    from .policy import PaidBudget, Route, TOKEN_MIX
    from .outage_recovery import (
        OutageConflict, OutageRecovery, OPT_IN_ENV, reconcile_existing,
    )
    from .recovery_evidence import Outcome, TrustedEvidence, recovery_confirmed
    from .tooling_changes import affects_cli
except ImportError:  # Direct discovery from gateway/.
    from account_usage import report as usage_report
    from broker import Broker, Deployment, Handler, response_chunks
    from delivery_evidence import Candidate, CriterionEvidence, ReviewEvidence
    from delivery_recovery import Journal, RecoveryConflict
    from delivery_revision import derive_revision_digest, derive_scope_digest
    from outage_recovery import (
        OutageConflict, OutageRecovery, OPT_IN_ENV, reconcile_existing,
    )
    from paid_fallback import generate_guarded
    from policy import PaidBudget, Route, TOKEN_MIX
    from recovery_evidence import Outcome, TrustedEvidence, recovery_confirmed
    from tooling_changes import affects_cli

try:
    from . import gateway_stream
except ImportError:  # Direct discovery from gateway/.
    import gateway_stream


UTC = timezone.utc
DATE = datetime(2026, 12, 14, tzinfo=UTC)


class DeliveryJournalOutageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.approved = self.workspace / "approved.txt"
        self.approved.write_text("base", encoding="utf-8")
        self.paths = ["approved.txt"]
        self.assignment = str(uuid.uuid4())
        self.db = self.root / "journal.sqlite"
        self.journal = Journal(self.db)
        self.journal.register_pending(
            self.assignment, "owner", self.workspace, self.paths
        )
        self.auth = dict(owner="owner", authorized=True)
        self.context = dict(self.auth, root=self.workspace, approved_paths=self.paths)

    def action(self, journal=None, **overrides):
        return (journal or self.journal).recovery_action(
            self.assignment, **dict(self.context, **overrides)
        )

    def claim(self, journal=None, **overrides):
        return (journal or self.journal).claim_once(
            self.assignment, **dict(self.context, **overrides)
        )

    def complete(self, token, journal=None, **overrides):
        return (journal or self.journal).record_completion(
            self.assignment,
            token,
            resulting_revision=derive_revision_digest(self.workspace, self.paths),
            **dict(self.context, **overrides),
        )

    def evidence(self):
        scope = derive_scope_digest(self.workspace, self.paths)
        revision = derive_revision_digest(self.workspace, self.paths)
        candidate = Candidate(
            self.assignment, "owner", scope, revision, ("check",), True
        )
        evidence = (
            CriterionEvidence(
                "check", self.assignment, "owner", scope, revision, "passed"
            ),
        )
        review = ReviewEvidence(
            self.assignment,
            "owner",
            scope,
            revision,
            "independent-reviewer",
            "approved",
        )
        return candidate, evidence, review

    def test_interrupted_request_reconciles_before_retry_and_preserves_local_work(self):
        session = self.root / "session" / "history.json"
        session.parent.mkdir()
        session_text = '{"turns":[{"role":"user","content":"preserve this local work"}]}'
        session.write_text(session_text, encoding="utf-8")

        self.assertEqual(self.action(), "ready_for_claim")
        self.assertEqual(
            Journal(self.db, read_only=True).read(
                self.assignment, **self.auth
            ).state,
            "pending",
        )
        token = self.claim()
        self.assertEqual(
            self.journal.read(self.assignment, **self.auth).state, "active"
        )
        self.approved.write_text("partial local edit", encoding="utf-8")
        restarted = Journal(self.db, existing_only=True)

        # An interrupted active request is uncertain until reconciled, not retried.
        self.assertEqual(self.action(restarted), "reconcile")
        with self.assertRaises(RecoveryConflict):
            self.claim(restarted, recovering=True)
        with self.assertRaises(RecoveryConflict):
            restarted.require_unchanged_claim(
                self.assignment, token, **self.context
            )

        produced = derive_revision_digest(self.workspace, self.paths)
        self.approved.write_text("newer local edit", encoding="utf-8")
        with self.assertRaises(RecoveryConflict):
            restarted.record_completion(
                self.assignment,
                token,
                resulting_revision=produced,
                **self.context,
            )
        self.assertEqual(self.approved.read_text(encoding="utf-8"), "newer local edit")
        counts = restarted.recovery_counts(self.assignment, **self.auth)
        self.assertEqual(
            (
                counts.duplicate_attempts,
                counts.stale_results,
                counts.recovered_assignments,
            ),
            (1, 1, 0),
        )

        cancelled = restarted.cancel(self.assignment, **self.auth)
        self.assertEqual(cancelled.state, "cancelled")
        with self.assertRaises(RecoveryConflict):
            self.claim(restarted)
        with self.assertRaises(RecoveryConflict):
            self.complete(token, restarted)
        self.assertEqual(self.action(Journal(self.db, read_only=True)), "cancelled")
        self.assertEqual(self.approved.read_text(encoding="utf-8"), "newer local edit")
        self.assertEqual(session.read_text(encoding="utf-8"), session_text)

    def test_recovery_actions_report_unsent_completed_uncertain_and_reused_states(self):
        self.assertEqual(self.action(), "ready_for_claim")
        token = self.claim()
        self.approved.write_text("delivered edit", encoding="utf-8")
        completed = self.complete(token)
        self.assertEqual(completed.state, "completed")
        restarted = Journal(self.db, existing_only=True)

        self.assertEqual(self.action(restarted), "ready_for_verification")
        self.assertEqual(self.complete(token, restarted), completed)
        with self.assertRaises(RecoveryConflict):
            self.claim(restarted)

        self.approved.write_text("later edit after ack", encoding="utf-8")
        self.assertEqual(self.action(restarted), "reconcile")
        with self.assertRaises(RecoveryConflict):
            self.complete(token, restarted)
        self.assertEqual(
            self.approved.read_text(encoding="utf-8"), "later edit after ack"
        )

    def test_interrupted_consultation_retry_is_fenced_and_spent_once(self):
        worker = self.claim()
        original = self.journal.begin_consultation(
            self.assignment, worker, "saved request", **self.context
        )
        restarted = Journal(self.db, existing_only=True)
        self.assertEqual(self.action(restarted), "ready_for_consultation")
        for overrides in (
            {"owner": "another-owner", "authorized": True},
            {"owner": "owner", "authorized": False},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(PermissionError):
                restarted.claim_consultation_retry(
                    self.assignment, **dict(self.context, **overrides)
                )

        retry, request = restarted.claim_consultation_retry(
            self.assignment, **self.context
        )
        self.assertEqual(request, "saved request")
        self.assertNotEqual(retry, original)
        with self.assertRaises(RecoveryConflict):
            restarted.claim_consultation_retry(self.assignment, **self.context)
        with self.assertRaises(RecoveryConflict):
            restarted.close_consultation(
                self.assignment, original, **self.context
            )
        with self.assertRaises(RecoveryConflict):
            self.complete(worker, restarted)
        self.assertIsNone(
            restarted.close_consultation(
                self.assignment, retry, resume_delivery=True, **self.context
            )
        )
        self.assertEqual(self.action(restarted), "reconcile")
        with self.assertRaises(RecoveryConflict):
            restarted.close_consultation(self.assignment, retry, **self.context)
        counts = restarted.recovery_counts(self.assignment, **self.auth)
        self.assertEqual(
            (
                counts.duplicate_attempts,
                counts.stale_results,
                counts.recovered_assignments,
            ),
            (1, 3, 1),
        )
        restarted.cancel(self.assignment, **self.auth)
        self.assertEqual(self.action(restarted), "cancelled")

    def test_interrupted_verification_retry_rotates_token_and_accepts_current_result(self):
        old_token = self.claim()
        self.approved.write_text("verified edit", encoding="utf-8")
        completed = self.complete(old_token)
        self.journal.begin_verification(
            self.assignment, old_token, "request-digest", **self.context
        )
        restarted = Journal(self.db, existing_only=True)
        self.assertEqual(self.action(restarted), "ready_for_verification")

        for overrides in (
            {"owner": "another-owner", "authorized": True},
            {"owner": "owner", "authorized": False},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(PermissionError):
                restarted.claim_verification_retry(
                    self.assignment,
                    "request-digest",
                    **dict(self.context, **overrides),
                )
        recovered = restarted.claim_verification_retry(
            self.assignment, "request-digest", **self.context
        )
        self.assertNotEqual(recovered.token, old_token)
        self.assertEqual(recovered.resulting_revision, completed.resulting_revision)
        with self.assertRaises(RecoveryConflict):
            restarted.claim_verification_retry(
                self.assignment, "request-digest", **self.context
            )
        with self.assertRaises(RecoveryConflict):
            restarted.close_verification(self.assignment, old_token, **self.auth)
        candidate, evidence, review = self.evidence()
        with self.assertRaises(RecoveryConflict):
            restarted.record_acceptance(
                self.assignment,
                old_token,
                candidate=candidate,
                evidence=evidence,
                review=review,
                **self.context,
            )
        accepted = restarted.record_acceptance(
            self.assignment,
            recovered.token,
            candidate=candidate,
            evidence=evidence,
            review=review,
            **self.context,
        )
        self.assertEqual(accepted.state, "accepted")
        self.assertEqual(accepted.accepted_revision, completed.resulting_revision)
        self.assertEqual(self.action(Journal(self.db, read_only=True)), "reuse")
        with self.assertRaises(RecoveryConflict):
            restarted.cancel(self.assignment, **self.auth)

    def test_changed_authorization_scope_and_missing_workspace_deny_recovery(self):
        for overrides in (
            {"owner": "another-owner", "authorized": True},
            {"owner": "owner", "authorized": False},
        ):
            with self.subTest(overrides=overrides):
                for operation in (
                    lambda: self.action(**overrides),
                    lambda: self.claim(**overrides),
                    lambda: self.journal.read(self.assignment, **overrides),
                    lambda: self.journal.cancel(self.assignment, **overrides),
                ):
                    with self.assertRaises(PermissionError):
                        operation()

        token = self.claim()
        for overrides in (
            {"owner": "another-owner", "authorized": True},
            {"owner": "owner", "authorized": False},
        ):
            with self.subTest(overrides=overrides):
                for operation in (
                    lambda: self.journal.require_unchanged_claim(
                        self.assignment, token, **dict(self.context, **overrides)
                    ),
                    lambda: self.complete(token, **overrides),
                    lambda: self.journal.cancel(
                        self.assignment, **overrides
                    ),
                ):
                    with self.assertRaises(PermissionError):
                        operation()
        record = self.journal.read(self.assignment, **self.auth)
        self.assertEqual((record.state, record.token), ("active", token))

        other = str(uuid.uuid4())
        self.journal.register_pending(other, "owner", self.workspace, self.paths)
        changed_scope = [*self.paths, "second.txt"]
        missing_workspace = self.root / "unavailable"
        for changed in (
            {"approved_paths": changed_scope},
            {"root": missing_workspace},
        ):
            with self.subTest(changed=changed):
                self.assertEqual(
                    self.journal.recovery_action(
                        other, **dict(self.context, **changed)
                    ),
                    "reconcile",
                )
                with self.assertRaises(RecoveryConflict):
                    self.journal.claim_once(
                        other, **dict(self.context, **changed)
                    )
        self.assertEqual(
            self.journal.recovery_action(other, **self.context), "ready_for_claim"
        )


USAGE_START = "2026-01-01T00:00:00Z"
USAGE_END = "2026-02-01T00:00:00Z"
USAGE_FIRST = "2026-01-10T12:00:00Z"
USAGE_LATER = "2026-01-10T12:05:00Z"


def usage_snapshot(cutoff=USAGE_FIRST, **fields):
    row = dict(
        pool="shared",
        scope="account",
        unit="percentage_point",
        period_start=USAGE_START,
        period_end=USAGE_END,
        cutoff=cutoff,
        observed_at=cutoff,
        account=dict(limit=100, used=70, held=0),
        local=dict(attributed_used=20, unreflected_held=0),
    )
    row.update(fields)
    return row


def usage_payload(*snapshots, as_of=USAGE_FIRST, max_age=300):
    return dict(
        as_of=as_of,
        max_age_seconds=max_age,
        snapshots=list(snapshots),
    )


class AccountUsageOutageTests(unittest.TestCase):
    def test_saved_snapshots_report_fresh_stale_missing_conflicting_and_incomplete(self):
        fresh = usage_snapshot(
            account=dict(limit=100, used=70, held=8),
            local=dict(attributed_used=20, unreflected_held=5),
        )
        row, = usage_report(usage_payload(fresh))["meters"]
        self.assertEqual(row["issues"], [])
        self.assertEqual(
            (
                row["account_remaining"],
                row["available_after_local_holds"],
                row["attributed_used"],
                row["external_used"],
            ),
            (22, 17, 20, 50),
        )
        self.assertEqual(row["unreflected_local_held"], 5)

        row, = usage_report(
            usage_payload(fresh, as_of="2026-01-10T12:06:00Z")
        )["meters"]
        self.assertEqual(row["issues"], ["stale_snapshot"])
        self.assertIsNone(row["account_remaining"])
        self.assertIsNone(row["available_after_local_holds"])

        delayed = usage_snapshot(observed_at=USAGE_LATER)
        row, = usage_report(usage_payload(delayed, as_of=USAGE_FIRST))["meters"]
        self.assertEqual(row["issues"], ["no_snapshot"])

        conflicting = [
            fresh,
            usage_snapshot(
                account=dict(limit=100, used=71, held=8),
                local=dict(attributed_used=20, unreflected_held=5),
            ),
        ]
        row, = usage_report(usage_payload(*conflicting))["meters"]
        self.assertEqual(row["issues"], ["conflicting_snapshots"])
        self.assertIsNone(row["account_remaining"])

        unknown_holds = usage_snapshot(
            account=dict(limit=100, used=70, held=0),
            local=dict(attributed_used=20),
        )
        row, = usage_report(usage_payload(unknown_holds))["meters"]
        self.assertEqual(row["issues"], ["local_holds_unknown"])
        self.assertEqual(row["account_remaining"], 30)
        self.assertIsNone(row["available_after_local_holds"])

        incomplete = usage_snapshot(
            account=dict(limit=100, used=70),
            local=dict(attributed_used=20, unreflected_held=0),
        )
        row, = usage_report(usage_payload(incomplete))["meters"]
        self.assertEqual(row["issues"], ["account_incomplete"])
        self.assertIsNone(row["account_remaining"])

    def test_local_only_meters_and_local_holds_do_not_invent_account_evidence(self):
        account_row = usage_snapshot(
            account=dict(limit=100, used=70, held=8),
            local=dict(attributed_used=20, unreflected_held=5),
        )
        local_only = usage_snapshot(
            scope="workspace",
            account=None,
            local=dict(attributed_used=20, unreflected_held=5),
        )
        independent = usage_snapshot(
            pool="independent", account=dict(limit=100, used=40, held=0)
        )
        rows = usage_report(
            usage_payload(account_row, local_only, independent)
        )["meters"]
        meters = {
            (row["pool"], row["scope"], row["unit"]): row for row in rows
        }
        local = meters["shared", "workspace", "percentage_point"]
        self.assertEqual(local["attributed_used"], 20)
        self.assertEqual(local["unreflected_local_held"], 5)
        self.assertIsNone(local["account_remaining"])
        self.assertIsNone(local["external_used"])
        self.assertIsNone(local["confirmed_external_used"])
        self.assertEqual(
            local["issues"], ["account_incomplete", "attribution_incomplete"]
        )
        account = meters["shared", "account", "percentage_point"]
        self.assertEqual(account["account_remaining"], 22)
        self.assertEqual(account["available_after_local_holds"], 17)
        other = meters["independent", "account", "percentage_point"]
        self.assertEqual(other["account_remaining"], 60)


class _Response(io.BytesIO):
    def __init__(self, data=b"", status=200):
        super().__init__(data)
        self.status = status


def classifier_response():
    return _Response(b'{"answers":{"complexity":{"choice":"routine"}}}')


def free_route(route_id="free-a", rank=1):
    return Route(
        route_id,
        rank,
        65536,
        8192,
        frozenset({"fixture"}),
        frozenset(TOKEN_MIX),
        True,
        True,
        "company_free",
        (0, 0, 0, 0),
    )


PAID_ROUTE = Route(
    "paid",
    3,
    65536,
    8192,
    frozenset({"fixture"}),
    frozenset(TOKEN_MIX),
    True,
    True,
    "paid",
    (3, 0.1, 4, 15),
    65536,
)


class BrokerOutageTests(unittest.TestCase):
    def test_loopback_dispatch_fails_over_only_between_eligible_configured_routes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            budget = PaidBudget(root / "budget.sqlite", 1000)
            catalog = root / "catalog.json"
            calls = []

            def send(port, path, request, **kwargs):
                if port == 11434:
                    response = classifier_response()
                    return response, response
                self.assertEqual(port, 4412)
                self.assertEqual(path, "/v1/chat/completions")
                calls.append((request["model"], kwargs.get("key")))
                if request["model"] == "free-a":
                    raise ConnectionResetError("synthetic outage")
                if request["model"] == "free-b":
                    response = _Response(
                        b'{"model":"backend","choices":[{"message":{"content":"ok"}}]}'
                    )
                    return response, response
                raise AssertionError("unexpected route dispatch")

            request = {
                "model": "work",
                "messages": [{"role": "user", "content": "Fix the bug"}],
            }
            env = {
                "OUTAGE_FIXTURE_KEY_A": "fixture-key-a",
                "OUTAGE_FIXTURE_KEY_B": "fixture-key-b",
            }
            with patch.dict(os.environ, env, clear=True):
                routes = [
                    Deployment(free_route(), "OUTAGE_FIXTURE_KEY_A", True),
                    Deployment(free_route("free-b", rank=3), "OUTAGE_FIXTURE_KEY_B", True),
                ]
                broker = Broker(routes, budget, catalog, "fixture", send=send)
                dispatch = broker.dispatch(request, "fixture-session", 0)
                self.assertIsNotNone(dispatch)
                connection, response = dispatch
                chunks = list(response_chunks(response, False))
                self.assertEqual([json.loads(chunk)["model"] for chunk in chunks], ["work"])
                self.assertEqual(
                    calls,
                    [
                        ("free-a", "fixture-key-a"),
                        ("free-b", "fixture-key-b"),
                    ],
                )

                calls.clear()
                single = Broker(routes[:1], budget, catalog, "fixture", send=send)
                self.assertIsNone(single.dispatch(request, "fixture-session-fail", 0))
                self.assertEqual(calls, [("free-a", "fixture-key-a")])

                calls.clear()
                unavailable = [
                    Deployment(
                        replace(free_route(), id="unapproved", approved=False),
                        "OUTAGE_FIXTURE_KEY_A",
                        True,
                    ),
                    Deployment(
                        free_route("missing-key", rank=2),
                        "OUTAGE_FIXTURE_MISSING_KEY",
                        True,
                    ),
                ]
                denied = Broker(unavailable, budget, catalog, "fixture", send=send)
                self.assertIsNone(denied.dispatch(request, "fixture-session-denied", 0))
                self.assertEqual(calls, [])

    def test_paid_reservation_survives_disconnect_and_prevents_unreserved_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            reservation = PAID_ROUTE.reservation(8192)
            self.assertGreater(reservation, 0)
            budget = PaidBudget(root / "budget.sqlite", reservation + 1)
            sent = []

            def send(port, path, request, **kwargs):
                if port == 11434:
                    response = classifier_response()
                    return response, response
                self.assertEqual(port, 4412)
                sent.append(request["model"])
                raise ConnectionResetError("synthetic disconnect after reservation")

            request = {
                "model": "work",
                "messages": [{"role": "user", "content": "Fix the bug"}],
            }
            with patch.dict(
                os.environ,
                {"OUTAGE_FIXTURE_PAID_KEY": "fixture-paid-key"},
                clear=True,
            ):
                deployment = Deployment(
                    PAID_ROUTE, "OUTAGE_FIXTURE_PAID_KEY", True
                )
                broker = Broker(
                    [deployment], budget, root / "catalog.json", "fixture", send=send
                )
                self.assertIsNone(broker.dispatch(request, "paid-session", 0))
                self.assertEqual(sent, ["paid"])

                reopened = PaidBudget(budget.path, reservation + 1)
                restarted = Broker(
                    [Deployment(PAID_ROUTE, "OUTAGE_FIXTURE_PAID_KEY", True)],
                    reopened,
                    root / "catalog.json",
                    "fixture",
                    send=send,
                )
                self.assertIsNone(restarted.dispatch(request, "paid-session-retry", 0))
                self.assertEqual(sent, ["paid"])
                self.assertFalse(reopened.reserve(2))

    def test_handler_requires_exact_scoped_bearer_key(self):
        handler = object.__new__(Handler)
        handler.key = "fixture-scoped-key"
        for headers, expected in (
            ({}, False),
            ({"Authorization": "Bearer fixture-scoped-key-extra"}, False),
            ({"Authorization": "Bearer fixture-scoped-key"}, True),
        ):
            with self.subTest(headers=headers):
                handler.headers = headers
                self.assertIs(handler.authenticated(), expected)


class RecoveryEvidenceTests(unittest.TestCase):
    def test_recovery_requires_fresh_exact_authenticated_success(self):
        now = 1000
        login_at = 900
        max_age = 200
        good = TrustedEvidence(
            "account-a", "deployment-a", "attempt-1", 950, Outcome.SUCCESS
        )
        ids = dict(
            account_id="account-a",
            deployment_id="deployment-a",
            attempt_id="attempt-1",
            login_at=login_at,
            now=now,
            max_age=max_age,
        )
        self.assertTrue(recovery_confirmed(good, **ids))

        rejected = (
            replace(good, account_id="account-b"),
            replace(good, deployment_id="deployment-b"),
            replace(good, attempt_id="attempt-2"),
            replace(good, outcome=Outcome.FALLBACK),
            replace(good, outcome=Outcome.FAILED),
            replace(good, observed_at=login_at - 1),
            replace(good, observed_at=now + 1),
            replace(good, observed_at=now - max_age - 1),
            object(),
        )
        for evidence in rejected:
            with self.subTest(evidence=evidence):
                self.assertFalse(recovery_confirmed(evidence, **ids))
        self.assertFalse(recovery_confirmed(good, **dict(ids, max_age=0)))


class AccountRecoveryOutageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.a = "stack.alpha.one"
        self.sibling = "stack.alpha.two"
        self.b = "stack.beta.backup"
        self.direct = "claude-fixture"
        rows = [
            {
                "model_name": "one",
                "litellm_params": {
                    "model": "openai/fixture-one",
                    "api_key": "os.environ/OUTAGE_ALPHA_KEY",
                },
                "model_info": {"id": self.a},
            },
            {
                "model_name": "two",
                "litellm_params": {
                    "model": "openai/fixture-two",
                    "api_key": "os.environ/OUTAGE_ALPHA_KEY",
                },
                "model_info": {"id": self.sibling},
            },
            {
                "model_name": "backup",
                "litellm_params": {
                    "model": "openai/fixture-backup",
                    "api_key": "os.environ/OUTAGE_BETA_KEY",
                },
                "model_info": {"id": self.b},
            },
            {
                "model_name": self.direct,
                "litellm_params": {"model": "anthropic/claude-fixture"},
            },
        ]
        (self.root / "profile-litellm.json").write_text(
            json.dumps({"model_list": rows}), encoding="utf-8"
        )
        environment = patch.dict(
            os.environ,
            {
                "OUTAGE_ALPHA_KEY": "fixture-alpha-secret",
                "OUTAGE_BETA_KEY": "fixture-beta-secret",
            },
            clear=False,
        )
        environment.start()
        self.addCleanup(environment.stop)
        from account_recovery import Accounts

        self.state = Accounts(self.root)

    def test_exact_account_quarantine_never_restores_through_another_deployment(self):
        from account_recovery import Guard
        from litellm import AuthenticationError

        status = {row["alias"]: row for row in self.state.status()}
        self.assertEqual(status[self.direct]["status"], "missing_direct_credential")
        self.assertFalse(status[self.direct]["mapped"])
        self.assertIsNone(
            self.state.route_for(
                {"model_info": {"id": "stack.unknown.one"}, "model_name": "one"}
            )
        )

        guard = Guard(self.state)
        error = AuthenticationError(
            message="synthetic private diagnostics",
            llm_provider="openai",
            model="one",
        )
        asyncio.run(
            guard.async_post_call_failure_deployment_hook(
                {"model_info": {"id": self.a}}, error, "acompletion"
            )
        )
        self.assertFalse(self.state.allowed(self.a, []))
        self.assertFalse(self.state.allowed(self.sibling, []))
        self.assertTrue(self.state.allowed(self.b, []))

        challenge = [
            {
                "role": "user",
                "content": "Reply with exactly this token and nothing else: challenge",
            }
        ]
        self.assertTrue(self.state.begin(self.a, "challenge"))
        self.assertTrue(self.state.allowed(self.a, challenge))
        self.assertFalse(self.state.finish(self.a, "challenge", self.b))
        self.assertFalse(self.state.finish(self.a, "challenge", self.sibling))
        self.assertFalse(self.state.allowed(self.a, []))

        second = [
            {
                "role": "user",
                "content": "Reply with exactly this token and nothing else: second",
            }
        ]
        self.assertTrue(self.state.begin(self.a, "second"))
        self.assertTrue(self.state.allowed(self.a, second))
        self.assertTrue(self.state.finish(self.a, "second", self.a))
        self.assertTrue(self.state.allowed(self.sibling, []))
        self.assertTrue(self.state.allowed(self.b, []))

    def test_tool_history_disables_configured_fallbacks_only_for_that_request(self):
        from account_recovery import Guard

        guard = Guard(self.state)
        clean = {
            "model": "backup",
            "messages": [{"role": "user", "content": "hello"}],
        }
        history = {
            **clean,
            "messages": [
                *clean["messages"],
                {"role": "tool", "tool_call_id": "call_fixture", "content": "result"},
            ],
        }

        async def check():
            protected = await guard.async_pre_call_hook(
                None, None, history, "completion"
            )
            allowed = await guard.async_pre_call_hook(None, None, clean, "completion")
            return protected, allowed

        protected, allowed = asyncio.run(check())
        self.assertEqual(protected, {**history, "disable_fallbacks": True})
        self.assertIsNone(allowed)


PAID_PEERS = {
    "chat": "included-chat-id",
    "reserve": "included-reserve-id",
    "auto": "fixed-auto-id",
    "work": "fixed-work-id",
}
PAID_ID = "metered-cash-id"


def paid_fallback_fixture():
    env = dict(
        OPENCODE_PAID_FALLBACK="1",
        OPENCODE_STACK_PROFILE="/fixture/profile.json",
        OPENCODE_ALLOWANCE_POLICY="/fixture/allowances.json",
        FIXTURE_INCLUDED_KEY="synthetic-included-key",
        FIXTURE_METERED_KEY="synthetic-metered-key",
    )
    profiles = [
        dict(
            id=name,
            operator="fixture",
            account=name,
            connected=True,
            paid=name == "metered",
            endpoint=f"http://127.0.0.1:1/{name}/v1",
            api_key_env=f"FIXTURE_{name.upper()}_KEY",
        )
        for name in ("included", "metered")
    ]
    profile = dict(
        profiles=profiles,
        routes=[
            dict(
                profile="included",
                alias="chat",
                model="openai/fixture-chat",
                fallbacks=["reserve", "cash"],
            ),
            dict(profile="included", alias="reserve", model="openai/fixture-reserve"),
            dict(profile="metered", alias="cash", model="openai/fixture-cash"),
        ],
    )
    bounds = dict(max_bytes=4096, max_tokens=128, max_age_seconds=300)
    policies = {
        ident: dict(
            alias=alias,
            account="shared-included",
            terms="included",
            units=1,
            evidence="synthetic included allowance",
            **bounds,
        )
        for alias, ident in PAID_PEERS.items()
    }
    policies[PAID_ID] = dict(
        alias="cash",
        account="shared-cash",
        terms="metered",
        units=3,
        evidence="synthetic whole-request price ceiling",
        included=list(PAID_PEERS.values()),
        **bounds,
    )
    return profile, policies, env


class PaidFallbackOutageTests(unittest.TestCase):
    def test_paid_fallback_requires_opt_in_and_terminal_nonpaid_route(self):
        with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
            os.environ.pop("OPENCODE_ALLOWANCE_POLICY", None)

            profile, policies, env = paid_fallback_fixture()
            env.pop("OPENCODE_PAID_FALLBACK")
            with self.assertRaisesRegex(
                ValueError, "requires OPENCODE_PAID_FALLBACK=1"
            ):
                generate_guarded(profile, policies, environ=env)

            profile, policies, env = paid_fallback_fixture()
            gateway, client = generate_guarded(profile, policies, environ=env)
            fallbacks = {
                source: targets
                for entry in gateway["router_settings"]["fallbacks"]
                for source, targets in entry.items()
            }
            self.assertEqual(
                fallbacks,
                {alias: ["reserve", "cash"] for alias in ("chat", "auto", "work")},
            )
            self.assertNotIn(
                "cash", client["providers"]["local-gateway"]["models"]
            )

            profile, policies, env = paid_fallback_fixture()
            profile["routes"].insert(0, profile["routes"].pop())
            with self.assertRaisesRegex(ValueError, "cannot be primary"):
                generate_guarded(profile, policies, environ=env)

            profile, policies, env = paid_fallback_fixture()
            profile["routes"][0]["fallbacks"] = ["cash", "reserve"]
            with self.assertRaisesRegex(ValueError, "terminal fallbacks"):
                generate_guarded(profile, policies, environ=env)

            profile, policies, env = paid_fallback_fixture()
            profile["routes"][0]["fallbacks"] = ["reserve"]
            with self.assertRaisesRegex(ValueError, "explicit fallback target"):
                generate_guarded(profile, policies, environ=env)


class _FakeClientError(Exception):
    def __init__(self, message="synthetic failure", *, status=None, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


class _FakeStream:
    def __init__(self, events, error=None):
        self.events = list(events)
        self.error = error
        self.cancelled = False
        self.error_event = None

    def __iter__(self):
        for event in self.events:
            yield event
        if self.error is not None:
            raise self.error

    def cancel(self):
        self.cancelled = True


class _FakeClient:
    def __init__(
        self,
        *,
        endpoint="http://127.0.0.1:4412/v1",
        identity="gateway-fixture",
        surface="terminal",
        models=("auto", "work"),
    ):
        self.endpoint = endpoint
        self.expected_identity = identity
        self.surface = surface
        self.models_list = tuple(models)
        self.models_error = None
        self.chat_error = None
        self.stream_call_error = None
        self.stream_iter_error = None
        self.stream_events = [{"choices": [{"index": 0, "delta": {"content": "partial"}}]}]
        self.model_calls = 0
        self.chat_calls = 0
        self.stream_calls = 0
        self.requests = []
        self.last_stream = None

    def models(self):
        self.model_calls += 1
        if self.models_error is not None:
            raise self.models_error
        return {
            "object": "list",
            "data": [{"id": model} for model in self.models_list],
        }

    def chat(self, body):
        self.chat_calls += 1
        self.requests.append(body)
        if self.chat_error is not None:
            raise self.chat_error
        return {
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "ok"}}
            ]
        }

    def stream_chat(self, body):
        self.stream_calls += 1
        self.requests.append(body)
        if self.stream_call_error is not None:
            raise self.stream_call_error
        self.last_stream = _FakeStream(self.stream_events, self.stream_iter_error)
        return self.last_stream


class _ManualRawResponse:
    def __init__(self, mode):
        self.mode = mode
        self.index = 0

    @staticmethod
    def _event(payload):
        return b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n"

    def readline(self, limit=-1):
        if self.mode == "interrupted_stream":
            self.index += 1
            if self.index == 1:
                line = self._event(
                    {"choices": [{"index": 0, "delta": {"content": "partial"}}]}
                )
            elif self.index == 2:
                line = b"\n"
            else:
                raise ConnectionResetError("synthetic stream interruption")
        else:
            lines = [
                self._event(
                    {"choices": [{"index": 0, "delta": {"content": "ok"}}]}
                ),
                b"\n",
                b"data: [DONE]\n",
                b"\n",
            ]
            line = lines[self.index] if self.index < len(lines) else b""
            self.index += 1
        return line if limit is None or limit < 0 else line[:limit]

    def read(self, limit=-1):
        if self.mode == "interrupted_json":
            raise ConnectionResetError("synthetic response interruption")
        data = json.dumps({
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }],
        }).encode("utf-8")
        if self.index:
            return b""
        self.index = 1
        return data if limit is None or limit < 0 else data[:limit]

    def close(self):
        pass


class _ManualConnection:
    def close(self):
        pass


class _ManualResponse:
    def __init__(self, mode):
        self.mode = mode
        self.status = 200
        self.headers = {}
        self.response = _ManualRawResponse(mode)
        self.connection = _ManualConnection()
        self.closed = False
        self.cancelled = False

    def read_all(self, limit):
        raw = self.response.read(limit + 1)
        if len(raw) > limit:
            raise gateway_stream.SSEProtocolError("upstream response too large")
        return raw

    def cancel(self):
        self.cancelled = True

    def close(self):
        self.closed = True
        self.response.close()
        self.connection.close()


class _ManualTransport:
    def __init__(self):
        self.dispatches = 0
        self.requests = []

    def dispatch(self, body, *, stream=False, timeout=None):
        self.dispatches += 1
        self.requests.append(body)
        messages = body.get("messages") if isinstance(body, dict) else []
        prompt = next((
            message.get("content")
            for message in reversed(messages or [])
            if isinstance(message, dict) and message.get("role") == "user"
        ), "")
        if stream and prompt == "interrupt":
            mode = "interrupted_stream"
        elif stream:
            mode = "complete_stream"
        elif prompt == "interrupt-json":
            mode = "interrupted_json"
        else:
            mode = "json"
        return _ManualResponse(mode)


class OutageRecoveryTests(unittest.TestCase):
    def test_controller_commits_cancel_before_raising_callback_and_late_completion(self):
        entered, release = Event(), Event()
        client = _FakeClient()
        original_chat = client.chat

        def delayed_chat(body):
            entered.set()
            if not release.wait(4):
                raise AssertionError("fixture completion was never released")
            return original_chat(body)

        client.chat = delayed_chat
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "journal.sqlite"
            with OutageRecovery(path, enabled=True) as recovery:
                recovery.prepare("late", client=client, body={"model": "auto"})

                class RaisingCallback:
                    def cancel(callback_self):
                        with OutageRecovery(path, enabled=True) as reopened:
                            self.assertEqual(reopened.report("late").state, "cancelled")
                        release.set()
                        raise RuntimeError("controller callback failed")

                with ThreadPoolExecutor(max_workers=1) as worker:
                    pending = worker.submit(recovery.resume, "late", client)
                    try:
                        self.assertTrue(entered.wait(2))
                        with self.assertRaisesRegex(RuntimeError, "controller callback failed"):
                            recovery.cancel("late", stream=RaisingCallback())
                    finally:
                        release.set()
                    self.assertEqual(pending.result(timeout=2).state, "cancelled")
            with OutageRecovery(path, enabled=True) as reopened:
                report = reopened.report("late")
                self.assertEqual((report.state, report.work, report.attempts),
                                 ("cancelled", "uncertain", 1))
                with self.assertRaises(OutageConflict):
                    reopened.resume("late", client)
            self.assertEqual(client.chat_calls, 1)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.approved = self.workspace / "approved.txt"
        self.approved.write_text("base", encoding="utf-8")
        self.session = self.root / "session" / "history.json"
        self.session.parent.mkdir()
        self.session_text = '{"turns":[{"role":"user","content":"preserve local work"}]}'
        self.session.write_text(self.session_text, encoding="utf-8")
        self.db = self.root / "outage.sqlite"
        self.env = {OPT_IN_ENV: "1"}

    def recovery(self):
        return OutageRecovery(self.db, environ=self.env)

    def _dispatch_during_stream(self, recovery, request_id, body, client=None):
        client = client or _FakeClient()
        recovery.prepare(request_id, client=client, body=body)
        client.chat_error = _FakeClientError("synthetic interruption")
        report = recovery.resume(request_id, client)
        self.assertEqual(
            (report.work, report.next_action, report.route_status),
            ("uncertain", "reconcile", "authenticated"),
        )
        self.assertEqual((client.chat_calls, client.stream_calls), (1, 0))
        return report

    def test_gateway_stream_and_outage_paths_select_cli_regressions(self):
        for path in (
            "gateway/gateway_stream.py",
            "gateway/test_gateway_stream.py",
            "gateway/outage_recovery.py",
            "gateway/test_outage_recovery.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))
        self.assertFalse(affects_cli("docs/outage_recovery.md"))

    def test_opt_in_is_required_and_journal_is_private(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "OPENCODE_OUTAGE_RECOVERY=1"):
                OutageRecovery(self.db)
        with self.assertRaisesRegex(ValueError, "OPENCODE_OUTAGE_RECOVERY=1"):
            OutageRecovery(self.db, enabled=False, environ=self.env)
        with patch.dict(os.environ, {OPT_IN_ENV: "1"}, clear=True):
            with OutageRecovery(self.db) as recovery:
                self.assertEqual(recovery.pending(), [])
        self.assertEqual(self.db.stat().st_mode & 0o077, 0)

    def test_disconnect_stages_report_state_and_preserve_local_work(self):
        client = _FakeClient()
        body = {"model": "auto", "messages": [{"role": "user", "content": "work"}]}
        with self.recovery() as recovery:
            recovery.prepare("before", client=client, body=body)
            before = recovery.resume(
                "before", client, disconnect_before_dispatch=True
            )
            self.assertEqual(
                (
                    before.work, before.acknowledgement, before.next_action,
                    before.attempts,
                ),
                ("unsent", "not_sent", "resume", 0),
            )
            self.assertEqual((client.model_calls, client.chat_calls), (0, 0))
            completed = recovery.resume("before", client)
            self.assertEqual(
                (completed.work, completed.acknowledgement, completed.attempts),
                ("completed", "confirmed", 1),
            )
            self.assertEqual(client.chat_calls, 1)
            with self.assertRaises(OutageConflict):
                recovery.resume("before", client)
            self.assertEqual(client.chat_calls, 1)
            self.assertEqual(
                recovery.prepare("before", client=client, body=body).state,
                "completed",
            )
            with self.assertRaises(OutageConflict):
                recovery.prepare(
                    "before",
                    client=client,
                    body={
                        "model": "auto",
                        "messages": [{"role": "user", "content": "different"}],
                    },
                )

            stream_body = {
                "model": "auto",
                "stream": True,
                "messages": [{"role": "user", "content": "stream"}],
            }
            client.stream_iter_error = _FakeClientError(
                "synthetic stream interruption", code="stream_failed"
            )
            recovery.prepare("stream", client=client, body=stream_body)
            streamed = recovery.resume("stream", client)
            self.assertEqual(
                (
                    streamed.work, streamed.acknowledgement, streamed.stage,
                    streamed.state, streamed.next_action,
                ),
                (
                    "uncertain", "not_sent", "during_stream", "uncertain",
                    "reconcile",
                ),
            )
            self.assertEqual(client.stream_calls, 1)
            with self.assertRaises(OutageConflict):
                recovery.resume("stream", client)
            self.assertEqual(client.stream_calls, 1)
            active_stream = _FakeStream([])
            cancelled = recovery.cancel("stream", stream=active_stream)
            self.assertTrue(active_stream.cancelled)
            self.assertEqual(cancelled.state, "cancelled")
            client.stream_iter_error = None

            recovery.prepare("tool", client=client, body=body)
            pending_ack = recovery.resume(
                "tool", client, disconnect_after_response=True
            )
            self.assertEqual(
                (pending_ack.work, pending_ack.acknowledgement, pending_ack.next_action),
                ("completed", "pending", "acknowledge"),
            )
            recovery.begin_tool_action("write-1", "tool", digest="edit-digest")
            self.approved.write_text(
                "local edit after tool action", encoding="utf-8"
            )
            action = recovery.complete_tool_action(
                "write-1", applied=True, digest="edit-digest"
            )
            self.assertEqual(action.state, "applied")
            after_tool = recovery.disconnect("tool", "after_tool_action")
            self.assertEqual(
                (
                    after_tool.work, after_tool.acknowledgement, after_tool.stage,
                    after_tool.next_action,
                ),
                ("completed", "pending", "after_tool_action", "acknowledge"),
            )
            with self.assertRaises(OutageConflict):
                recovery.resume("tool", client)
            with self.assertRaises(OutageConflict):
                recovery.begin_tool_action(
                    "write-1", "tool", digest="edit-digest"
                )
            reconciled = recovery.acknowledge("tool")
            self.assertEqual(
                (reconciled.work, reconciled.acknowledgement),
                ("completed", "confirmed"),
            )

            recovery.prepare("ack", client=client, body=body)
            before_ack = recovery.resume(
                "ack", client, disconnect_after_response=True
            )
            self.assertEqual(
                (before_ack.work, before_ack.acknowledgement, before_ack.next_action),
                ("completed", "pending", "acknowledge"),
            )
            with self.assertRaises(OutageConflict):
                recovery.resume("ack", client)
            reconnected = recovery.reconnect("ack", client)
            self.assertEqual(reconnected.route_status, "authenticated")
            final = recovery.acknowledge("ack")
            self.assertEqual(
                (final.work, final.acknowledgement, final.attempts),
                ("completed", "confirmed", 1),
            )
            self.assertEqual(client.chat_calls, 3)
            self.assertEqual(
                self.approved.read_text(encoding="utf-8"),
                "local edit after tool action",
            )
            self.assertEqual(
                self.session.read_text(encoding="utf-8"), self.session_text
            )

    def test_client_entrypoint_reconciles_existing_journal_without_replay_for_both_clients(self):
        missing = self.root / "missing.sqlite"
        with self.assertRaises(FileNotFoundError):
            reconcile_existing(
                missing, "absent", _FakeClient(surface="terminal"), environ=self.env
            )
        self.assertFalse(missing.exists())

        for surface in ("terminal", "desktop"):
            with self.subTest(surface=surface):
                request_id = f"interrupted-{surface}"
                client = _FakeClient(surface=surface)
                body = {
                    "model": "auto",
                    "messages": [{"role": "user", "content": "preserve me"}],
                }
                with self.recovery() as recovery:
                    recovery.prepare(request_id, client=client, body=body)
                    recovery.disconnect(request_id, "before_dispatch")
                action = reconcile_existing(
                    self.db, request_id, client, environ=self.env
                )
                self.assertEqual(action.next_action, "resume")
                self.assertEqual((client.model_calls, client.chat_calls), (1, 0))

                with self.recovery() as recovery:
                    recovery.prepare(
                        f"ack-{surface}", client=client, body=body
                    )
                    recovery.resume(
                        f"ack-{surface}", client, disconnect_after_response=True
                    )
                acknowledged = reconcile_existing(
                    self.db, f"ack-{surface}", client, environ=self.env
                )
                self.assertEqual(acknowledged.next_action, "acknowledge")
                self.assertEqual(client.chat_calls, 1)

        uncertain_original = _FakeClient()
        with self.recovery() as recovery:
            self._dispatch_during_stream(
                recovery, "uncertain", body, client=uncertain_original
            )
        uncertain_client = _FakeClient(surface=uncertain_original.surface)
        uncertain = reconcile_existing(
            self.db, "uncertain", uncertain_client, environ=self.env
        )
        self.assertEqual(uncertain.next_action, "reconcile")
        self.assertEqual(
            (uncertain_client.model_calls, uncertain_client.chat_calls), (1, 0)
        )

    def test_dispatched_state_conflict_guards_stay_intact_during_dispatch(self):
        client = _FakeClient(surface="terminal")
        body = {
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "work"}],
        }
        with self.recovery() as recovery:
            recovery.prepare("guarded", client=client, body=body)
            with self.assertRaisesRegex(
                OutageConflict,
                "only dispatched or streaming work can be interrupted",
            ):
                recovery.disconnect("guarded", "during_stream")
            report = recovery.report("guarded")
            self.assertEqual((report.work, report.attempts), ("unsent", 0))

            observed = []

            def on_event(_event):
                with self.assertRaisesRegex(
                    OutageConflict, "only unsent work can resume"
                ):
                    recovery.resume("guarded", _FakeClient())
                with self.assertRaisesRegex(
                    OutageConflict,
                    "dispatched work cannot be reported as unsent",
                ):
                    recovery.disconnect("guarded", "before_dispatch")
                in_flight = recovery.report("guarded")
                observed.append((in_flight.work, in_flight.attempts))

            final = recovery.resume("guarded", client, on_event=on_event)
            self.assertEqual(observed, [("uncertain", 1)])
            self.assertEqual(
                (final.work, final.acknowledgement, final.attempts),
                ("completed", "confirmed", 1),
            )
            self.assertEqual(
                (client.model_calls, client.stream_calls), (1, 1)
            )
            with self.assertRaisesRegex(
                OutageConflict, "terminal work cannot record a new disconnect"
            ):
                recovery.disconnect("guarded", "during_stream")

    def test_client_entrypoint_fails_closed_on_auth_and_destination_changes(self):
        body = {"model": "auto", "messages": [{"role": "user", "content": "work"}]}
        original = _FakeClient(surface="terminal")
        with self.recovery() as recovery:
            self._dispatch_during_stream(recovery, "changed", body, client=original)
        changed = _FakeClient(surface="desktop")
        with self.assertRaises(PermissionError):
            reconcile_existing(self.db, "changed", changed, environ=self.env)
        self.assertEqual((changed.model_calls, changed.chat_calls), (0, 0))
        with self.recovery() as recovery:
            report = recovery.report("changed")
        self.assertEqual(
            (report.route_status, report.reason), ("denied", "destination_changed")
        )
        still_changed = _FakeClient(surface="terminal")
        with self.assertRaises(PermissionError):
            reconcile_existing(self.db, "changed", still_changed, environ=self.env)
        self.assertEqual(still_changed.model_calls, 0)

        for surface in ("terminal", "desktop"):
            with self.subTest(surface=surface):
                request_id = f"auth-{surface}"
                client = _FakeClient(surface=surface)
                with self.recovery() as recovery:
                    self._dispatch_during_stream(
                        recovery, request_id, body, client=client
                    )
                calls_before = client.model_calls, client.chat_calls
                client.models_error = _FakeClientError(
                    "synthetic revoked credential", status=401, code="invalid_credentials"
                )
                with self.assertRaises(PermissionError):
                    reconcile_existing(self.db, request_id, client, environ=self.env)
                self.assertEqual((client.model_calls, client.chat_calls),
                                 (calls_before[0] + 1, calls_before[1]))
                with self.recovery() as recovery:
                    report = recovery.report(request_id)
                self.assertEqual(
                    (report.route_status, report.reason),
                    ("denied", "invalid_credentials"),
                )
                retry = _FakeClient(surface=surface)
                with self.assertRaises(PermissionError):
                    reconcile_existing(self.db, request_id, retry, environ=self.env)
                self.assertEqual(retry.model_calls, 0)

    def test_uncertain_writes_are_not_replayed_and_local_work_is_preserved(self):
        with self.recovery() as recovery:
            prepared = recovery.prepare(
                "write-work",
                kind="write",
                target="approved.txt",
                content_digest="base-digest",
            )
            self.assertEqual((prepared.work, prepared.next_action), ("unsent", "resume"))
            recovery.begin_tool_action(
                "action-1", "write-work", digest="changed-digest", kind="edit"
            )
            self.approved.write_text("edited during outage", encoding="utf-8")
            recovery.complete_tool_action("action-1", applied=True)
            report = recovery.disconnect("write-work", "after_tool_action")
            self.assertEqual(
                (report.work, report.acknowledgement, report.next_action),
                ("completed", "pending", "acknowledge"),
            )
            with self.assertRaises(OutageConflict):
                recovery.begin_tool_action(
                    "action-1", "write-work", digest="changed-digest", kind="edit"
                )
            with self.assertRaises(OutageConflict):
                recovery.complete_tool_action("action-1", applied=False)
            with self.assertRaises(OutageConflict):
                recovery.resume("write-work", _FakeClient())
            cancelled = recovery.cancel("write-work")
            self.assertEqual((cancelled.state, cancelled.work), ("cancelled", "completed"))

            recovery.prepare(
                "write-uncertain",
                kind="write",
                target="approved.txt",
                content_digest="base-digest",
            )
            recovery.begin_tool_action(
                "action-u", "write-uncertain", digest="maybe-digest"
            )
            uncertain_action = recovery.complete_tool_action(
                "action-u", applied=False
            )
            self.assertEqual(uncertain_action.state, "uncertain")
            with self.assertRaises(OutageConflict):
                recovery.begin_tool_action(
                    "action-u", "write-uncertain", digest="maybe-digest"
                )
            with self.assertRaises(OutageConflict):
                recovery.complete_tool_action("action-u", applied=True)
            uncertain_report = recovery.disconnect(
                "write-uncertain", "after_tool_action"
            )
            self.assertEqual(
                (uncertain_report.work, uncertain_report.next_action),
                ("uncertain", "reconcile"),
            )
            self.assertEqual(
                self.approved.read_text(encoding="utf-8"),
                "edited during outage",
            )
            self.assertEqual(
                self.session.read_text(encoding="utf-8"), self.session_text
            )

    def test_reconnect_denies_changed_destination_or_authorization(self):
        body = {"model": "auto", "messages": [{"role": "user", "content": "work"}]}
        client = _FakeClient(surface="terminal")
        with self.recovery() as recovery:
            recovery.prepare(
                "request",
                client=client,
                body=body,
                account="account-a",
                provider="fixture-provider",
            )
            recovery.disconnect("request", "before_dispatch")
            wrong_cases = (
                (_FakeClient(surface="desktop"), "account-a", "fixture-provider"),
                (_FakeClient(endpoint="http://127.0.0.1:4499/v1"), "account-a", "fixture-provider"),
                (_FakeClient(identity="other-gateway"), "account-a", "fixture-provider"),
                (client, "account-b", "fixture-provider"),
                (client, "account-a", "other-provider"),
            )
            for wrong, account, provider in wrong_cases:
                with self.subTest(
                    endpoint=wrong.endpoint,
                    identity=wrong.expected_identity,
                    surface=wrong.surface,
                    account=account,
                    provider=provider,
                ):
                    with self.assertRaises(PermissionError):
                        recovery.reconnect(
                            "request", wrong, account=account, provider=provider
                        )
                    if wrong is not client:
                        self.assertEqual((wrong.model_calls, wrong.chat_calls), (0, 0))
            with self.assertRaises(PermissionError):
                recovery.resume(
                    "request",
                    _FakeClient(surface="desktop"),
                    account="account-a",
                    provider="fixture-provider",
                )

            client.models_error = _FakeClientError(
                "synthetic revoked", status=401, code="revoked_credentials"
            )
            with self.assertRaises(PermissionError):
                recovery.reconnect(
                    "request", client, account="account-a", provider="fixture-provider"
                )
            denied = recovery.report("request")
            self.assertEqual(
                (denied.work, denied.route_status, denied.next_action),
                ("unsent", "denied", "cancel"),
            )
            with self.assertRaises(PermissionError):
                recovery.resume(
                    "request", client, account="account-a", provider="fixture-provider"
                )
            self.assertEqual(client.chat_calls, 0)

            client.models_error = None
            client.models_list = ("work",)
            with self.assertRaises(PermissionError):
                recovery.reconnect(
                    "request", client, account="account-a", provider="fixture-provider"
                )
            self.assertEqual(recovery.report("request").route_status, "denied")
            self.assertEqual(client.chat_calls, 0)

            client.models_list = ("auto", "work")
            reconnected = recovery.reconnect(
                "request", client, account="account-a", provider="fixture-provider"
            )
            self.assertEqual(reconnected.route_status, "authenticated")
            resumed = recovery.resume(
                "request", client, account="account-a", provider="fixture-provider"
            )
            self.assertEqual(
                (resumed.work, resumed.acknowledgement, resumed.attempts),
                ("completed", "confirmed", 1),
            )
            self.assertEqual(client.chat_calls, 1)

            recovery.prepare("offline", client=client, body=body)
            recovery.disconnect("offline", "before_dispatch")
            client.models_error = _FakeClientError("offline", code="unreachable")
            with self.assertRaises(ConnectionError):
                recovery.reconnect("offline", client)
            offline = recovery.report("offline")
            self.assertEqual(
                (offline.work, offline.route_status, offline.next_action),
                ("unsent", "unreachable", "resume"),
            )
            self.assertEqual(client.chat_calls, 1)
            client.models_error = None
            recovered = recovery.resume("offline", client)
            self.assertEqual(
                (recovered.work, recovered.acknowledgement, recovered.attempts),
                ("completed", "confirmed", 1),
            )
            self.assertEqual(client.chat_calls, 2)

    def test_local_only_recovery_operations_need_no_network_socket(self):
        with patch(
            "socket.socket",
            side_effect=AssertionError("unexpected network socket"),
        ), patch(
            "socket.create_connection",
            side_effect=AssertionError("unexpected network connection"),
        ):
            with self.recovery() as recovery:
                prepared = recovery.prepare(
                    "local",
                    kind="local",
                    target="approved.txt",
                    content_digest="digest",
                )
                self.assertEqual(
                    (prepared.work, prepared.next_action), ("unsent", "resume")
                )
                self.assertEqual(recovery.report("local").work, "unsent")
                recovery.prepare(
                    "local-cancel",
                    kind="local",
                    target="approved.txt",
                    content_digest="other-digest",
                )
                cancelled = recovery.cancel("local-cancel")
                self.assertEqual(
                    (cancelled.state, cancelled.work, cancelled.acknowledgement),
                    ("cancelled", "unsent", "cancelled"),
                )
                recovery.begin_tool_action(
                    "local-write", "local", digest="digest-2", kind="local"
                )
                self.approved.write_text("offline local edit", encoding="utf-8")
                recovery.complete_tool_action("local-write", applied=True)
                report = recovery.disconnect("local", "after_tool_action")
                self.assertEqual(
                    (report.work, report.acknowledgement),
                    ("completed", "pending"),
                )
                final = recovery.acknowledge("local")
                self.assertEqual((final.state, final.work), ("completed", "completed"))
                self.assertEqual(
                    self.approved.read_text(encoding="utf-8"),
                    "offline local edit",
                )
                self.assertEqual(
                    self.session.read_text(encoding="utf-8"), self.session_text
                )


class OutageGatewayStreamTests(unittest.TestCase):
    def test_terminal_and_desktop_reconnect_cancel_resume_with_simulated_gateway(self):
        identity = "outage-fixture"
        body = {"model": "auto", "messages": [{"role": "user", "content": "ok"}]}
        stream_body = {
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "interrupt"}],
        }
        for surface in ("terminal", "desktop"):
            with self.subTest(surface=surface), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                workspace = root / "workspace"
                workspace.mkdir()
                approved = workspace / "approved.txt"
                approved.write_text("base", encoding="utf-8")
                session = root / "session" / "history.json"
                session.parent.mkdir()
                session_text = '{"turns":[]}'
                session.write_text(session_text, encoding="utf-8")
                transport = _ManualTransport()
                adapter = gateway_stream.GatewayAdapter(
                    transport, identity=identity, upstream_timeout=1.0
                ).start()
                try:
                    credential = adapter.issue("lead", surface)
                    client = gateway_stream.GatewayClient(
                        adapter.endpoint,
                        credential.token,
                        expected_identity=identity,
                        surface=surface,
                    )
                    with OutageRecovery(
                        root / "outage.sqlite",
                        environ={OPT_IN_ENV: "1"},
                    ) as recovery:
                        recovery.prepare("before", client=client, body=body)
                        before = recovery.disconnect("before", "before_dispatch")
                        self.assertEqual(
                            (before.work, before.acknowledgement, before.next_action),
                            ("unsent", "not_sent", "resume"),
                        )
                        self.assertEqual(transport.dispatches, 0)
                        resumed = recovery.resume("before", client)
                        self.assertEqual(
                            (resumed.work, resumed.acknowledgement, resumed.attempts),
                            ("completed", "confirmed", 1),
                        )
                        self.assertEqual(transport.dispatches, 1)

                        recovery.prepare("ack", client=client, body=body)
                        pending = recovery.resume(
                            "ack", client, disconnect_after_response=True
                        )
                        self.assertEqual(
                            (pending.work, pending.acknowledgement, pending.next_action),
                            ("completed", "pending", "acknowledge"),
                        )
                        self.assertEqual(transport.dispatches, 2)
                        with self.assertRaises(OutageConflict):
                            recovery.resume("ack", client)
                        self.assertEqual(transport.dispatches, 2)
                        reconnected = recovery.reconnect("ack", client)
                        self.assertEqual(reconnected.route_status, "authenticated")
                        acknowledged = recovery.acknowledge("ack")
                        self.assertEqual(
                            (acknowledged.work, acknowledged.acknowledgement),
                            ("completed", "confirmed"),
                        )
                        self.assertEqual(transport.dispatches, 2)

                        recovery.prepare("stream", client=client, body=stream_body)
                        interrupted = recovery.resume("stream", client)
                        self.assertEqual(
                            (
                                interrupted.work, interrupted.acknowledgement,
                                interrupted.stage, interrupted.next_action,
                            ),
                            ("uncertain", "not_sent", "during_stream", "reconcile"),
                        )
                        self.assertEqual(transport.dispatches, 3)
                        self.assertEqual(
                            [row["status"] for row in adapter.ledger.rows()],
                            ["completed", "completed", "ambiguous"],
                        )
                        reconnected = recovery.reconnect("stream", client)
                        self.assertEqual(reconnected.route_status, "authenticated")
                        with self.assertRaises(OutageConflict):
                            recovery.resume("stream", client)
                        self.assertEqual(transport.dispatches, 3)
                        cancelled = recovery.cancel("stream")
                        self.assertEqual(
                            (cancelled.state, cancelled.acknowledgement),
                            ("cancelled", "cancelled"),
                        )
                        self.assertNotIn(
                            credential.token.encode("utf-8"),
                            (root / "outage.sqlite").read_bytes(),
                        )

                        recovery.prepare("denied", client=client, body=body)
                        recovery.disconnect("denied", "before_dispatch")
                        adapter.store.revoke(credential.id)
                        with self.assertRaises(PermissionError):
                            recovery.resume("denied", client)
                        denied = recovery.report("denied")
                        self.assertEqual(
                            (denied.work, denied.route_status, denied.next_action),
                            ("unsent", "denied", "cancel"),
                        )
                        self.assertEqual(transport.dispatches, 3)
                        self.assertEqual(
                            [row["status"] for row in adapter.ledger.rows()],
                            ["completed", "completed", "ambiguous"],
                        )
                        self.assertEqual(
                            approved.read_text(encoding="utf-8"), "base"
                        )
                        self.assertEqual(
                            session.read_text(encoding="utf-8"), session_text
                        )
                finally:
                    adapter.stop()

    def test_adapter_restart_reconnect_preserves_unsent_and_pending_acknowledgement(self):
        identity = "outage-fixture"
        body = {"model": "auto", "messages": [{"role": "user", "content": "ok"}]}
        for surface in ("terminal", "desktop"):
            with self.subTest(surface=surface), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                workspace = root / "workspace"
                workspace.mkdir()
                approved = workspace / "approved.txt"
                approved.write_text("base", encoding="utf-8")
                session = root / "session" / "history.json"
                session.parent.mkdir()
                session_text = '{"turns":[{"role":"user","content":"keep"}]}'
                session.write_text(session_text, encoding="utf-8")
                transport = _ManualTransport()
                adapter = gateway_stream.GatewayAdapter(
                    transport, identity=identity, upstream_timeout=1.0
                ).start()
                try:
                    credential = adapter.issue("lead", surface)
                    client = gateway_stream.GatewayClient(
                        adapter.endpoint,
                        credential.token,
                        expected_identity=identity,
                        surface=surface,
                    )
                    with OutageRecovery(
                        root / "outage.sqlite", environ={OPT_IN_ENV: "1"}
                    ) as recovery:
                        recovery.prepare("offline", client=client, body=body)
                        recovery.disconnect("offline", "before_dispatch")
                        adapter.stop()
                        with self.assertRaises(ConnectionError):
                            recovery.reconnect("offline", client)
                        unavailable = recovery.report("offline")
                        self.assertEqual(
                            (
                                unavailable.work,
                                unavailable.route_status,
                                unavailable.next_action,
                                unavailable.attempts,
                            ),
                            ("unsent", "unreachable", "resume", 0),
                        )
                        self.assertEqual(transport.dispatches, 0)
                        adapter.start()
                        self.assertEqual(
                            recovery.reconnect("offline", client).route_status,
                            "authenticated",
                        )
                        resumed = recovery.resume("offline", client)
                        self.assertEqual(
                            (resumed.work, resumed.acknowledgement, resumed.attempts),
                            ("completed", "confirmed", 1),
                        )
                        self.assertEqual(transport.dispatches, 1)

                        recovery.prepare("pending", client=client, body=body)
                        pending = recovery.resume(
                            "pending", client, disconnect_after_response=True
                        )
                        self.assertEqual(
                            (pending.work, pending.acknowledgement, pending.next_action),
                            ("completed", "pending", "acknowledge"),
                        )
                        self.assertEqual(transport.dispatches, 2)
                        adapter.stop()
                        with self.assertRaises(ConnectionError):
                            recovery.reconnect("pending", client)
                        unreachable_ack = recovery.report("pending")
                        self.assertEqual(
                            (
                                unreachable_ack.state,
                                unreachable_ack.work,
                                unreachable_ack.acknowledgement,
                                unreachable_ack.route_status,
                                unreachable_ack.next_action,
                            ),
                            (
                                "awaiting_ack", "completed", "pending",
                                "unreachable", "acknowledge",
                            ),
                        )
                        adapter.start()
                        self.assertEqual(
                            recovery.reconnect("pending", client).route_status,
                            "authenticated",
                        )
                        acknowledged = recovery.acknowledge("pending")
                        self.assertEqual(
                            (
                                acknowledged.work,
                                acknowledged.acknowledgement,
                                acknowledged.attempts,
                            ),
                            ("completed", "confirmed", 1),
                        )
                        self.assertEqual(transport.dispatches, 2)
                        self.assertEqual(
                            [row["status"] for row in adapter.ledger.rows()],
                            ["completed", "completed"],
                        )
                        self.assertNotIn(
                            credential.token.encode("utf-8"),
                            (root / "outage.sqlite").read_bytes(),
                        )
                        self.assertEqual(
                            approved.read_text(encoding="utf-8"), "base"
                        )
                        self.assertEqual(
                            session.read_text(encoding="utf-8"), session_text
                        )
                finally:
                    adapter.stop()

    def test_real_adapter_denies_changed_identity_and_reduced_grant_on_reconnect(self):
        identity = "outage-fixture"
        body = {"model": "auto", "messages": [{"role": "user", "content": "ok"}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            transport = _ManualTransport()
            adapter = gateway_stream.GatewayAdapter(
                transport, identity=identity, upstream_timeout=1.0
            ).start()
            replacement = None
            try:
                credential = adapter.issue("lead", "terminal")
                client = gateway_stream.GatewayClient(
                    adapter.endpoint,
                    credential.token,
                    expected_identity=identity,
                    surface="terminal",
                )
                with OutageRecovery(
                    root / "outage.sqlite", environ={OPT_IN_ENV: "1"}
                ) as recovery:
                    recovery.prepare("identity", client=client, body=body)
                    recovery.disconnect("identity", "before_dispatch")
                    port = adapter.port
                    adapter.stop()
                    other_transport = _ManualTransport()
                    replacement = gateway_stream.GatewayAdapter(
                        other_transport,
                        identity="other-outage-fixture",
                        port=port,
                        upstream_timeout=1.0,
                    ).start()
                    with self.assertRaises(PermissionError):
                        recovery.reconnect("identity", client)
                    denied = recovery.report("identity")
                    self.assertEqual(
                        (
                            denied.work,
                            denied.route_status,
                            denied.next_action,
                            denied.reason,
                        ),
                        ("unsent", "denied", "cancel", "identity_mismatch"),
                    )
                    self.assertEqual(other_transport.dispatches, 0)
                    self.assertEqual(replacement.ledger.rows(), [])
                    replacement.stop()
                    replacement = None
                    adapter.start()
                    self.assertEqual(
                        recovery.reconnect("identity", client).route_status,
                        "authenticated",
                    )
                    resumed = recovery.resume("identity", client)
                    self.assertEqual(
                        (resumed.work, resumed.acknowledgement, resumed.attempts),
                        ("completed", "confirmed", 1),
                    )
                    self.assertEqual(transport.dispatches, 1)

                    recovery.prepare("downgraded", client=client, body=body)
                    recovery.disconnect("downgraded", "before_dispatch")
                    worker = adapter.issue("worker", "terminal")
                    worker_client = gateway_stream.GatewayClient(
                        adapter.endpoint,
                        worker.token,
                        expected_identity=identity,
                        surface="terminal",
                    )
                    with self.assertRaises(PermissionError):
                        recovery.reconnect("downgraded", worker_client)
                    downgraded = recovery.report("downgraded")
                    self.assertEqual(
                        (
                            downgraded.work,
                            downgraded.route_status,
                            downgraded.next_action,
                            downgraded.reason,
                        ),
                        (
                            "unsent", "denied", "cancel", "model_not_granted",
                        ),
                    )
                    with self.assertRaises(PermissionError):
                        recovery.resume("downgraded", worker_client)
                    self.assertEqual(transport.dispatches, 1)
                    self.assertEqual(
                        recovery.reconnect("downgraded", client).route_status,
                        "authenticated",
                    )
                    resumed = recovery.resume("downgraded", client)
                    self.assertEqual(
                        (resumed.work, resumed.acknowledgement),
                        ("completed", "confirmed"),
                    )
                    self.assertEqual(transport.dispatches, 2)
            finally:
                if replacement is not None:
                    replacement.stop()
                adapter.stop()

    def test_real_adapter_interrupted_nonstream_dispatch_is_uncertain_and_not_replayed(self):
        identity = "outage-fixture"
        body = {
            "model": "auto",
            "messages": [{"role": "user", "content": "interrupt-json"}],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            approved = workspace / "approved.txt"
            approved.write_text("base", encoding="utf-8")
            session = root / "session" / "history.json"
            session.parent.mkdir()
            session_text = '{"turns":[]}'
            session.write_text(session_text, encoding="utf-8")
            transport = _ManualTransport()
            adapter = gateway_stream.GatewayAdapter(
                transport, identity=identity, upstream_timeout=1.0
            ).start()
            try:
                credential = adapter.issue("lead", "terminal")
                client = gateway_stream.GatewayClient(
                    adapter.endpoint,
                    credential.token,
                    expected_identity=identity,
                    surface="terminal",
                )
                with OutageRecovery(
                    root / "outage.sqlite", environ={OPT_IN_ENV: "1"}
                ) as recovery:
                    recovery.prepare("uncertain", client=client, body=body)
                    interrupted = recovery.resume("uncertain", client)
                    self.assertEqual(
                        (
                            interrupted.work,
                            interrupted.acknowledgement,
                            interrupted.stage,
                            interrupted.state,
                            interrupted.next_action,
                            interrupted.attempts,
                            interrupted.reason,
                        ),
                        (
                            "uncertain", "not_sent", "during_stream", "uncertain",
                            "reconcile", 1, "upstream_response_interrupted",
                        ),
                    )
                    self.assertEqual(transport.dispatches, 1)
                    self.assertEqual(
                        [row["status"] for row in adapter.ledger.rows()],
                        ["ambiguous"],
                    )
                    with self.assertRaises(OutageConflict):
                        recovery.resume("uncertain", client)
                    self.assertEqual(transport.dispatches, 1)
                    reconnected = recovery.reconnect("uncertain", client)
                    self.assertEqual(reconnected.route_status, "authenticated")
                    cancelled = recovery.cancel("uncertain")
                    self.assertEqual(
                        (cancelled.state, cancelled.acknowledgement),
                        ("cancelled", "cancelled"),
                    )
                    self.assertEqual(transport.dispatches, 1)
                    self.assertEqual(
                        approved.read_text(encoding="utf-8"), "base"
                    )
                    self.assertEqual(
                        session.read_text(encoding="utf-8"), session_text
                    )
            finally:
                adapter.stop()


class LocalOnlyIndependenceTests(unittest.TestCase):
    def test_local_journal_usage_and_budget_operations_need_no_network_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "approved.txt").write_text("base", encoding="utf-8")
            paths = ["approved.txt"]
            assignment = str(uuid.uuid4())
            journal = Journal(root / "journal.sqlite")
            journal.register_pending(assignment, "owner", workspace, paths)
            context = dict(
                owner="owner",
                authorized=True,
                root=workspace,
                approved_paths=paths,
            )
            with patch(
                "socket.socket",
                side_effect=AssertionError("unexpected network socket"),
            ), patch(
                "socket.create_connection",
                side_effect=AssertionError("unexpected network connection"),
            ):
                token = journal.claim_once(assignment, **context)
                (workspace / "approved.txt").write_text(
                    "local edit during remote outage", encoding="utf-8"
                )
                completed = journal.record_completion(
                    assignment,
                    token,
                    resulting_revision=derive_revision_digest(workspace, paths),
                    **context,
                )
                self.assertEqual(completed.state, "completed")
                self.assertEqual(
                    journal.recovery_action(assignment, **context),
                    "ready_for_verification",
                )
                usage = usage_report(usage_payload(usage_snapshot()))
                self.assertEqual(usage["meters"][0]["account_remaining"], 30)
                budget = PaidBudget(root / "budget.sqlite", 100)
                self.assertTrue(budget.reserve(50, now=DATE))


if __name__ == "__main__":
    unittest.main()
