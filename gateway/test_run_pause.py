import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from gateway.run_pause import (
    ACTIVE, CANCELLED, COMPLETED, PAUSED, PAUSE_REQUESTED, TIMED_OUT, UNCERTAIN,
    RunBudget, RunSupervisor, OwnedProcess, ScopePaused,
)


def bind_remote_fixture(supervisor, run_id, remote_send=None):
    from unittest.mock import patch
    if remote_send is None:
        remote_send = lambda action, *_: action == "resume"
    from unittest.mock import Mock
    state = "stopped"

    def send(action, *args):
        nonlocal state
        ack = remote_send(action, *args)
        if ack is True:
            state = "stopped" if action == "pause" else "running"
        return ack

    with patch.object(OwnedProcess, "_identity", return_value="recorded"):
        process = OwnedProcess(4321, 4321, expected_start="recorded", owner_id="alice",
                               remote_send=send, remote_status=lambda *_: state)
    process.stop = Mock(return_value=True)
    process.observed = Mock(return_value=True)
    process.resume = Mock(return_value=True)
    supervisor.bind_process("alice", "p", run_id, process)


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class OwnedScopeHoldTests(unittest.TestCase):
    def test_empty_all_owned_hold_survives_restart_until_authorized_release(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory:
            def supervisor():
                return RunSupervisor(clock, lambda _: False, checkpoint_directory=directory,
                                     hold_scope_on_pause=True)

            owned = supervisor()
            self.assertEqual(owned.pause("alice", "p"), {})
            hold = owned.control_summary("alice", "p")["hold"]
            self.assertTrue(hold["held"])
            self.assertEqual(hold["pending"], [])

            restored = supervisor()
            self.assertEqual(restored.load_checkpoint(directory, "alice", "p"), [])
            with self.assertRaises(ScopePaused):
                restored.add("alice", "p", RunBudget(10, clock, 80))
            restored.add("bob", "p", RunBudget(10, clock, 80))
            self.assertFalse(restored.resume_scope("bob", "p", hold["revision"], authorized=True))
            self.assertFalse(restored.resume_scope("alice", "p", hold["revision"], authorized=False))
            self.assertFalse(restored.resume_scope("alice", "p", hold["revision"] - 1, authorized=True))
            self.assertTrue(restored.resume_scope("alice", "p", hold["revision"], authorized=True))
            self.assertFalse(restored.resume_scope("alice", "p", hold["revision"], authorized=True))
            restored.add("alice", "p", RunBudget(10, clock, 80))

    def test_uncertain_terminal_run_does_not_release_an_all_owned_hold(self):
        clock = Clock()
        supervisor = RunSupervisor(clock, lambda _: True, hold_scope_on_pause=True)
        run = supervisor.add("alice", "p", RunBudget(10, clock, 80), remote=True)
        self.assertEqual(supervisor.pause("alice", "p"), {run: UNCERTAIN})
        revision = supervisor.control_summary("alice", "p")["hold"]["revision"]
        self.assertFalse(supervisor.resume_scope("alice", "p", revision, authorized=True))
        clock.advance(20)
        self.assertEqual(supervisor.observe("alice", "p", run)[0], TIMED_OUT)
        with self.assertRaises(ScopePaused):
            supervisor.add("alice", "p", RunBudget(10, clock, 80))
        self.assertTrue(supervisor.resume_scope("alice", "p", revision, authorized=True))
        supervisor.add("alice", "p", RunBudget(10, clock, 80))


class NativeBudgetCheckpointTests(unittest.TestCase):
    def test_restart_charges_unknown_active_time_but_keeps_confirmed_pause_frozen(self):
        metadata = {"operation": "a" * 32, "claim": "b" * 64, "slot": 0,
                    "authority": "c" * 64, "paths": [], "result_files": None, "result_output": None}
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed), tempfile.TemporaryDirectory() as directory:
                clock = Clock(now=10)
                original = RunSupervisor(clock, lambda _: True, checkpoint_directory=directory)
                budget = RunBudget(100, clock, 1000)
                run = original.add("alice", "p", budget, remote=True,
                                   phase="worker", native=metadata)
                clock.advance(20)
                if confirmed:
                    budget.request_pause()
                    budget.stop_ack()
                original.save_checkpoint(directory, "alice", "p")
                clock.advance(25)
                restored = RunSupervisor(clock, lambda _: True, checkpoint_directory=directory)
                restored.load_checkpoint(directory, "alice", "p")
                state, remaining, expires = restored.observe("alice", "p", run)
                self.assertEqual(state, PAUSED if confirmed else UNCERTAIN)
                self.assertEqual(remaining, 80 if confirmed else 55)
                self.assertEqual(expires, 1000)
                self.assertEqual(restored._get("alice", "p", run).native, metadata)

    def test_elapsed_active_budget_cannot_revive_an_interrupted_native_run(self):
        metadata = {"operation": "a" * 32, "claim": "b" * 64, "slot": 0,
                    "authority": "c" * 64, "paths": [], "result_files": None, "result_output": None}
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory:
            supervisor = RunSupervisor(clock, lambda _: True, checkpoint_directory=directory)
            run = supervisor.add("alice", "p", RunBudget(10, clock, 100), remote=True,
                                 phase="verification", native=metadata)
            clock.advance(11)
            restored = RunSupervisor(clock, lambda _: True)
            restored.load_checkpoint(directory, "alice", "p")
            self.assertEqual(restored.observe("alice", "p", run)[:2], (TIMED_OUT, 0))
            self.assertFalse(restored.reconcile("alice", "p", run))
            self.assertFalse(restored.resume("alice", "p", run, 1, (), 1, 100))


class RunBudgetTests(unittest.TestCase):
    def test_13h_pause_does_not_charge_active_time(self):
        clock = Clock()
        budget = RunBudget(3600, clock, lease_expires=50000)
        clock.advance(600)
        self.assertEqual(budget.request_pause(), PAUSE_REQUESTED)
        self.assertTrue(budget.stop_ack())
        clock.advance(13 * 3600)
        self.assertEqual(budget.elapsed(), 600)
        self.assertTrue(budget.resume(1, clock() + 60))
        clock.advance(30)
        self.assertEqual(budget.elapsed(), 630)

    def test_duplicate_calls_are_safe(self):
        clock = Clock()
        budget = RunBudget(100, clock, lease_expires=50)
        self.assertEqual(budget.request_pause(), PAUSE_REQUESTED)
        self.assertEqual(budget.request_pause(), PAUSE_REQUESTED)
        self.assertTrue(budget.stop_ack())
        self.assertFalse(budget.stop_ack())
        self.assertTrue(budget.resume(1, 50))
        self.assertTrue(budget.resume(0, -1))
        self.assertEqual(budget.state, ACTIVE)

    def test_checkpoint_restore_requires_reconciliation_when_paused(self):
        clock = Clock()
        budget = RunBudget(100, clock, lease_expires=50)
        clock.advance(25)
        budget.request_pause()
        budget.stop_ack()
        saved = budget.save()
        clock.advance(10)
        restored = RunBudget.restore(saved, clock)
        self.assertEqual(restored.state, PAUSED)
        self.assertEqual(restored.elapsed(), 25)
        self.assertFalse(restored.resume(1, 50))
        self.assertTrue(restored.reconcile())
        self.assertTrue(restored.resume(1, 50))

    def test_stale_authorization_or_expired_lease_rejected(self):
        clock = Clock()
        budget = RunBudget(100, clock, lease_expires=50)
        budget.request_pause()
        budget.stop_ack()
        clock.advance(20)
        self.assertFalse(budget.resume(0, 50))
        self.assertFalse(budget.resume(-1, 50))
        self.assertFalse(budget.resume(1, 20))
        self.assertEqual(budget.state, PAUSED)
        self.assertTrue(budget.resume(1, 21))

    def test_resume_rejects_non_finite_values_without_changing_state(self):
        clock = Clock()
        budget = RunBudget(100, clock, lease_expires=50)
        budget.request_pause()
        budget.stop_ack()
        clock.advance(10)
        for authorization, lease in (
            (float("nan"), 100),
            (float("inf"), 100),
            (1, float("nan")),
            (1, float("inf")),
        ):
            self.assertFalse(budget.resume(authorization, lease))
        self.assertEqual(budget.state, PAUSED)
        self.assertTrue(budget.resume(1, 100))

    def test_in_flight_stop_is_uncertain_until_reconciled(self):
        clock = Clock()
        budget = RunBudget(100, clock, lease_expires=50)
        budget.request_pause()
        self.assertTrue(budget.mark_in_flight())
        self.assertEqual(budget.state, UNCERTAIN)
        self.assertFalse(budget.resume(1, 50))
        self.assertTrue(budget.reconcile())
        self.assertEqual(budget.state, PAUSED)
        self.assertTrue(budget.resume(1, 50))

    def test_active_timeout_is_final(self):
        clock = Clock()
        budget = RunBudget(2, clock, lease_expires=50)
        clock.advance(1)
        self.assertEqual(budget.elapsed(), 1)
        clock.advance(1)
        self.assertEqual(budget.elapsed(), 2)
        self.assertEqual(budget.state, TIMED_OUT)
        self.assertEqual(budget.cancel(), TIMED_OUT)
        self.assertEqual(budget.complete(), TIMED_OUT)
        self.assertFalse(budget.resume(10, 100))

    def test_cancel_is_final(self):
        clock = Clock()
        budget = RunBudget(100, clock, lease_expires=50)
        budget.request_pause()
        self.assertEqual(budget.cancel(), CANCELLED)
        self.assertFalse(budget.stop_ack())
        self.assertFalse(budget.resume(1, 50))

    def test_completed_is_distinct_from_timeout(self):
        clock = Clock()
        budget = RunBudget(10, clock, lease_expires=50)
        clock.advance(2)
        self.assertEqual(budget.complete(), COMPLETED)
        self.assertEqual(budget.save()["state"], COMPLETED)

    def test_restore_preserves_terminal_uncertain_and_authorization(self):
        clock = Clock()
        for finish, state in (
            (lambda b: b.cancel(), CANCELLED),
            (lambda b: b.complete(), COMPLETED),
        ):
            budget = RunBudget(10, clock, lease_expires=50)
            finish(budget)
            restored = RunBudget.restore(budget.save(), clock)
            self.assertEqual(restored.state, state)
            self.assertFalse(restored.resume(100, 1000))
        budget = RunBudget(10, clock, lease_expires=50, authorization=3)
        budget.request_pause()
        budget.mark_in_flight()
        restored = RunBudget.restore(budget.save(), clock)
        self.assertEqual(restored.state, UNCERTAIN)
        self.assertFalse(restored.resume(100, 1000))
        self.assertTrue(restored.reconcile())
        self.assertFalse(restored.resume(3, 1000))
        self.assertTrue(restored.resume(4, 1000))

    def test_restore_active_does_not_replenish_and_rejects_expired_lease(self):
        clock = Clock()
        budget = RunBudget(10, clock, lease_expires=50)
        clock.advance(4)
        restored = RunBudget.restore(budget.save(), clock)
        self.assertEqual(restored.state, ACTIVE)
        self.assertEqual(restored.elapsed(), 4)
        clock.advance(1)
        self.assertEqual(restored.elapsed(), 5)
        clock.advance(6)
        self.assertEqual(restored.elapsed(), 10)
        self.assertEqual(restored.state, TIMED_OUT)
        expired = RunBudget.restore(
            {"limit": 10, "used": 4, "lease_expires": 0, "state": ACTIVE,
             "authorization": 0}, clock,
        )
        self.assertFalse(expired.resume(1, clock()))
        self.assertFalse(expired.resume(1, clock() + 1))

    def test_restore_rejects_invalid_fields(self):
        clock = Clock()
        base = {"limit": 10, "used": 4, "lease_expires": 50,
                "state": PAUSED, "authorization": 1}
        for changes in (
            {"state": "bogus"}, {"state": None}, {"used": -1},
            {"used": 11}, {"used": float("nan")}, {"used": float("inf")},
            {"limit": 0}, {"limit": -1}, {"limit": float("nan")},
            {"limit": float("inf")}, {"authorization": -1},
            {"authorization": float("inf")}, {"lease_expires": float("nan")},
        ):
            checkpoint = dict(base, **changes)
            with self.assertRaises(ValueError):
                RunBudget.restore(checkpoint, clock)
        with self.assertRaises(ValueError):
            RunBudget.restore({"limit": 10, "used": 4}, clock)


class RunSupervisorTests(unittest.TestCase):
    def test_supervisor_13_hour_pause_preserves_both_active_limits(self):
        active, wall = Clock(), Clock()
        supervisor = RunSupervisor(active, lambda _: True)
        limits = (1500, 4200)
        ids = [supervisor.add("alice", "p", RunBudget(
            limit, active, 1000, expiry_clock=wall)) for limit in limits]
        active.advance(100)
        wall.advance(100)
        self.assertEqual(supervisor.pause("alice", "p"), dict.fromkeys(ids, PAUSED))
        active.advance(13 * 3600)
        wall.advance(13 * 3600)
        self.assertEqual([r["remaining"] for r in supervisor.summary("alice", "p")["runs"]],
                         [1400, 4100])
        for run_id in ids:
            rev = supervisor.revision("alice", "p", run_id)
            self.assertFalse(supervisor.resume("alice", "p", run_id, rev, (), 1, 1000))
            self.assertTrue(supervisor.resume("alice", "p", run_id, rev, (), 1, wall() + 5000))
        active.advance(1400)
        self.assertEqual(supervisor.summary("alice", "p")["runs"][0]["state"], TIMED_OUT)

    def setUp(self):
        self.clock = Clock()
        self.calls = []
        self.ack = True

        def stop(run_id):
            self.calls.append(run_id)
            return self.ack

        self.supervisor = RunSupervisor(self.clock, stop)

    def add(self, owner="alice", project="p", remote=False, permissions=("read",)):
        budget = RunBudget(100, self.clock, lease_expires=500)
        return self.supervisor.add(owner, project, budget, permissions, remote)

    def test_pause_is_scoped_owned_and_acked(self):
        mine = self.add()
        other_owner = self.add(owner="bob")
        other_project = self.add(project="q")
        paused = self.supervisor.pause("alice", "p")
        self.assertEqual(paused, {mine: PAUSED})
        self.assertEqual(self.calls, [mine])
        self.assertEqual(self.supervisor.pause("alice", "p", mine), {mine: PAUSED})
        self.assertEqual(self.calls, [mine])
        self.assertEqual(self.supervisor.pause("alice", "p", other_owner), {})
        self.assertFalse(self.supervisor.resume(
            "alice", "p", other_project, 1, ("read",), 1, 600
        ))

    def test_local_resume_callback_required_and_acked_after_validation(self):
        resumed = []

        def resume(run_id):
            resumed.append(run_id)
            return True

        supervisor = RunSupervisor(
            self.clock, lambda run_id: self.calls.append(run_id) or True,
            local_resume=resume,
        )
        run_id = supervisor.add(
            "alice", "p", RunBudget(100, self.clock, lease_expires=500), ("read",)
        )
        self.assertEqual(supervisor.pause("alice", "p"), {run_id: PAUSED})
        rev = supervisor.revision("alice", "p", run_id)
        self.assertFalse(supervisor.resume(
            "alice", "p", run_id, rev + 1, ("read",), 1, 600
        ))
        self.assertFalse(supervisor.resume(
            "alice", "p", run_id, rev, ("write",), 1, 600
        ))
        self.assertFalse(supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 0, 600
        ))
        self.assertFalse(supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, self.clock()
        ))
        self.assertEqual(resumed, [])
        self.assertTrue(supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertEqual(resumed, [run_id])
        self.assertEqual(supervisor.summary("alice", "p")["runs"][0]["state"], ACTIVE)

    def test_budget_only_local_caller_remains_compatible(self):
        run_id = self.add()
        self.supervisor.pause("alice", "p")
        rev = self.supervisor.revision("alice", "p", run_id)
        self.assertTrue(self.supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))

    def test_stopped_process_requires_resume_handler_after_restart(self):
        managed = RunSupervisor(self.clock, lambda _: True, local_resume=lambda _: True)
        run_id = managed.add("alice", "p", RunBudget(100, self.clock, 500))
        managed.pause("alice", "p")
        with tempfile.TemporaryDirectory() as root:
            managed.save_checkpoint(root, "alice", "p")
            restored = RunSupervisor(self.clock, lambda _: True)
            restored.load_checkpoint(root, "alice", "p")
            restored.reconcile("alice", "p", run_id)
            revision = restored.revision("alice", "p", run_id)
            self.assertFalse(restored.resume(
                "alice", "p", run_id, revision, (), 1, 600))
            self.assertEqual(restored.summary("alice", "p")["runs"][0]["state"], PAUSED)

    def test_failed_local_resume_ack_is_uncertain_and_needs_reconcile(self):
        for resume in (lambda run_id: False, lambda run_id: "yes"):
            with self.subTest(resume=resume):
                supervisor = RunSupervisor(
                    self.clock, lambda run_id: True, local_resume=resume
                )
                run_id = supervisor.add(
                    "alice", "p", RunBudget(100, self.clock, lease_expires=500),
                    ("read",),
                )
                supervisor.pause("alice", "p")
                rev = supervisor.revision("alice", "p", run_id)
                self.assertFalse(supervisor.resume(
                    "alice", "p", run_id, rev, ("read",), 1, 600
                ))
                self.assertEqual(
                    supervisor.summary("alice", "p")["runs"][0]["state"], UNCERTAIN
                )
                rev = supervisor.revision("alice", "p", run_id)
                self.assertFalse(supervisor.resume(
                    "alice", "p", run_id, rev, ("read",), 2, 700
                ))
                self.assertTrue(supervisor.reconcile("alice", "p", run_id))
                rev = supervisor.revision("alice", "p", run_id)
                self.assertFalse(supervisor.resume(
                    "alice", "p", run_id, rev, ("read",), 2, 700
                ))

    def test_failed_local_resume_exception_is_uncertain(self):
        def resume(run_id):
            raise RuntimeError("failed")

        supervisor = RunSupervisor(
            self.clock, lambda run_id: True, local_resume=resume
        )
        run_id = supervisor.add(
            "alice", "p", RunBudget(100, self.clock, lease_expires=500), ("read",)
        )
        supervisor.pause("alice", "p")
        rev = supervisor.revision("alice", "p", run_id)
        self.assertFalse(supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertEqual(
            supervisor.summary("alice", "p")["runs"][0]["state"], UNCERTAIN
        )

    def test_remote_resume_never_replays_local_resume_callback(self):
        resumed, sent = [], []
        supervisor = RunSupervisor(
            self.clock, lambda run_id: True,
            local_resume=lambda run_id: resumed.append(run_id) or True,
        )
        run_id = supervisor.add(
            "alice", "p", RunBudget(100, self.clock, lease_expires=500),
            ("read",), remote=True,
        )
        bind_remote_fixture(supervisor, run_id, lambda *args: sent.append(args) or True)
        supervisor.pause("alice", "p")
        supervisor.reconcile("alice", "p", run_id)
        rev = supervisor.revision("alice", "p", run_id)
        self.assertTrue(supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertEqual(sent, [
            ("pause", 4321, "recorded", "alice"),
            ("resume", 4321, "recorded", "alice"),
        ])
        self.assertEqual(resumed, [])

    def test_remote_resume_requires_bound_ack_without_speculation_or_retry(self):
        from unittest.mock import patch
        for reply in (False, None, "yes", RuntimeError("boom")):
            with self.subTest(reply=reply):
                sent = []

                def send(*args):
                    sent.append(args)
                    if args[0] == "pause":
                        return True
                    if isinstance(reply, Exception):
                        raise reply
                    return reply

                with patch.object(OwnedProcess, "_identity", return_value="recorded"):
                    process = OwnedProcess(
                        4321, 4321, expected_start="recorded", owner_id="alice",
                        remote_send=send)
                supervisor = RunSupervisor(
                    self.clock, lambda run_id: True,
                    local_resume=lambda run_id: True,
                )
                run_id = supervisor.add(
                    "alice", "p", RunBudget(100, self.clock, lease_expires=500),
                    ("read",), remote=True,
                )
                bind_remote_fixture(supervisor, run_id, send)
                supervisor.pause("alice", "p")
                supervisor.reconcile("alice", "p", run_id)
                rev = supervisor.revision("alice", "p", run_id)
                self.assertFalse(supervisor.resume(
                    "alice", "p", run_id, rev, ("read",), 1, 600
                ))
                self.assertEqual(sent, [
                    ("pause", 4321, "recorded", "alice"),
                    ("resume", 4321, "recorded", "alice"),
                ])
                new_rev = supervisor.revision("alice", "p", run_id)
                self.assertNotEqual(new_rev, rev)
                self.assertFalse(supervisor.resume(
                    "alice", "p", run_id, new_rev, ("read",), 2, 700
                ))
                self.assertEqual(len(sent), 2)
                self.assertEqual(
                    supervisor.summary("alice", "p")["runs"][0]["state"], UNCERTAIN)

        unsent = []
        supervisor = RunSupervisor(self.clock, lambda run_id: True)
        run_id = supervisor.add(
            "alice", "p", RunBudget(100, self.clock, lease_expires=500),
            ("read",), remote=True,
        )
        supervisor.pause("alice", "p")
        supervisor.reconcile("alice", "p", run_id)
        rev = supervisor.revision("alice", "p", run_id)
        self.assertFalse(supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertEqual(unsent, [])
        self.assertEqual(
            supervisor.summary("alice", "p")["runs"][0]["state"], UNCERTAIN)

    def test_unacked_local_stop_stays_pause_requested(self):
        self.ack = False
        run_id = self.add()
        self.assertEqual(self.supervisor.pause("alice", "p"), {run_id: PAUSE_REQUESTED})
        self.assertEqual(self.calls, [run_id])
        self.supervisor.pause("alice", "p")
        self.assertEqual(self.calls, [run_id])
        self.assertFalse(self.supervisor.resume(
            "alice", "p", run_id, 2, ("read",), 1, 600
        ))

    def test_remote_pause_requires_exact_ack_and_is_never_replayed(self):
        from unittest.mock import patch
        for reply, expected in (
            (True, PAUSED),
            (False, UNCERTAIN),
            (None, UNCERTAIN),
            ("yes", UNCERTAIN),
            (RuntimeError("lost"), UNCERTAIN),
        ):
            with self.subTest(reply=reply):
                sent = []

                def send(*args, reply=reply):
                    sent.append(args)
                    if isinstance(reply, Exception):
                        raise reply
                    return reply

                with patch.object(OwnedProcess, "_identity", return_value="recorded"):
                    process = OwnedProcess(
                        4321, 4321, expected_start="recorded", owner_id="alice",
                        remote_send=send,
                    )
                supervisor = RunSupervisor(self.clock, lambda _: True)
                run_id = supervisor.add(
                    "alice", "p", RunBudget(100, self.clock, lease_expires=500),
                    ("read",), remote=True,
                )
                bind_remote_fixture(supervisor, run_id, send)
                self.assertEqual(
                    supervisor.pause("alice", "p"), {run_id: expected}
                )
                self.assertEqual(sent, [("pause", 4321, "recorded", "alice")])
                self.assertEqual(
                    supervisor.pause("alice", "p"), {run_id: expected}
                )
                self.assertEqual(len(sent), 1)

    def test_acknowledged_remote_pause_round_trips_through_checkpoint(self):
        from unittest.mock import patch
        sent = []
        with patch.object(OwnedProcess, "_identity", return_value="recorded"):
            process = OwnedProcess(
                4321, 4321, expected_start="recorded", owner_id="alice",
                remote_send=lambda *args: sent.append(args) or True,
            )
        supervisor = RunSupervisor(self.clock, lambda _: True)
        run_id = supervisor.add(
            "alice", "p", RunBudget(100, self.clock, lease_expires=500),
            ("read",), remote=True,
        )
        bind_remote_fixture(supervisor, run_id, lambda *args: sent.append(args) or True)
        self.assertEqual(supervisor.pause("alice", "p"), {run_id: PAUSED})
        self.assertEqual(sent, [("pause", 4321, "recorded", "alice")])
        with tempfile.TemporaryDirectory() as root:
            supervisor.save_checkpoint(root, "alice", "p")
            restored = RunSupervisor(self.clock, lambda _: True)
            restored.load_checkpoint(root, "alice", "p")
            self.assertEqual(
                restored.summary("alice", "p")["runs"][0]["state"], PAUSED
            )
            self.assertFalse(restored.reconcile("alice", "p", run_id))
            bind_remote_fixture(
                restored, run_id,
                remote_send=lambda *args: sent.append(args) or True,
            )
            self.assertTrue(restored.reconcile("alice", "p", run_id))
            rev = restored.revision("alice", "p", run_id)
            self.assertTrue(restored.resume(
                "alice", "p", run_id, rev, ("read",), 1, 600
            ))
            self.assertEqual(sent[1:], [("resume", 4321, "recorded", "alice")])

    def test_remote_in_flight_is_uncertain_and_never_resent(self):
        run_id = self.add(remote=True)
        self.assertEqual(self.supervisor.pause("alice", "p"), {run_id: UNCERTAIN})
        self.assertEqual(self.calls, [])
        self.supervisor.pause("alice", "p")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.supervisor.pause("alice", "p"), {run_id: UNCERTAIN})
        rev = self.supervisor.revision("alice", "p", run_id)
        self.assertFalse(self.supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertFalse(self.supervisor.reconcile("alice", "p", run_id))
        rev = self.supervisor.revision("alice", "p", run_id)
        self.assertFalse(self.supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        bind_remote_fixture(self.supervisor, run_id)
        self.assertTrue(self.supervisor.reconcile("alice", "p", run_id))
        rev = self.supervisor.revision("alice", "p", run_id)
        self.assertTrue(self.supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))

    def test_resume_requires_bound_revision_permissions_and_ack(self):
        run_id = self.add()
        self.supervisor.pause("alice", "p")
        rev = self.supervisor.revision("alice", "p", run_id)
        self.assertFalse(self.supervisor.resume(
            "alice", "p", run_id, rev + 1, ("read",), 1, 600
        ))
        self.assertFalse(self.supervisor.resume(
            "alice", "p", run_id, rev, ("write",), 1, 600
        ))
        self.assertFalse(self.supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 0, 600
        ))
        self.assertTrue(self.supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertFalse(self.supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 2, 700
        ))
        new_rev = self.supervisor.revision("alice", "p", run_id)
        self.assertNotEqual(new_rev, rev)

    def test_expired_active_budget_rejects_step_and_summary_syncs(self):
        run_id = self.add()
        ran = []
        self.clock.advance(100)
        with self.assertRaisesRegex(ValueError, "not active"):
            self.supervisor.run_step(
                "alice", "p", run_id, "late", lambda: ran.append("late")
            )
        self.assertEqual(ran, [])
        row = self.supervisor.summary("alice", "p")["runs"][0]
        self.assertEqual(row["state"], TIMED_OUT)
        self.assertEqual(row["remaining"], 0.0)

    def test_expired_or_invalid_lease_and_clock_reject_step(self):
        run_id = self.supervisor.add(
            "alice", "p", RunBudget(1000, self.clock, lease_expires=500)
        )
        ran = []
        self.clock.advance(500)
        with self.assertRaisesRegex(ValueError, "lease expired"):
            self.supervisor.run_step(
                "alice", "p", run_id, "late", lambda: ran.append("late")
            )
        other = self.add()
        self.clock.now = float("inf")
        with self.assertRaisesRegex(ValueError, "finite"):
            self.supervisor.run_step(
                "alice", "p", other, "bad", lambda: ran.append("bad")
            )
        self.assertEqual(ran, [])

    def test_stop_ack_requires_exact_true(self):
        self.ack = "yes"
        run_id = self.add()
        self.assertEqual(self.supervisor.pause("alice", "p"), {run_id: PAUSE_REQUESTED})

    def test_resume_rejects_non_finite_authorization_or_lease(self):
        run_id = self.add()
        self.supervisor.pause("alice", "p")
        rev = self.supervisor.revision("alice", "p", run_id)
        for auth, lease in (
            (float("nan"), 600),
            (float("inf"), 600),
            (1, float("nan")),
            (1, float("inf")),
        ):
            self.assertFalse(self.supervisor.resume(
                "alice", "p", run_id, rev, ("read",), auth, lease
            ))
        self.assertEqual(
            self.supervisor.summary("alice", "p")["runs"][0]["state"], PAUSED
        )

    def test_completed_checkpoint_steps_are_skipped(self):
        run_id = self.add()
        ran = []
        self.assertTrue(self.supervisor.run_step(
            "alice", "p", run_id, "one", lambda: ran.append("one")
        ))
        self.supervisor.pause("alice", "p")
        rev = self.supervisor.revision("alice", "p", run_id)
        self.assertTrue(self.supervisor.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertFalse(self.supervisor.run_step(
            "alice", "p", run_id, "one", lambda: ran.append("one")
        ))
        self.assertTrue(self.supervisor.run_step(
            "alice", "p", run_id, "two", lambda: ran.append("two")
        ))
        self.assertEqual(ran, ["one", "two"])

    def test_summary_is_scoped_and_allowlisted(self):
        mine = self.add()
        other = self.add(owner="bob")
        self.supervisor.pause("alice", "p", mine)
        summary = self.supervisor.summary("alice", "p")
        self.assertEqual(set(summary), {"runs", "counts"})
        self.assertEqual(len(summary["runs"]), 1)
        row = summary["runs"][0]
        self.assertEqual(
            set(row), {"run_id", "state", "remaining", "revision", "completed_steps"}
        )
        self.assertEqual(row["run_id"], mine)
        self.assertEqual(row["state"], PAUSED)
        self.assertEqual(row["remaining"], 100.0)
        self.assertEqual(summary["counts"], {PAUSED: 1})
        self.assertNotIn(other, [r["run_id"] for r in summary["runs"]])
        self.assertNotIn("owner", row)
        self.assertNotIn("permissions", row)


class RunCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.supervisor = RunSupervisor(self.clock, lambda run_id: True)

    def add(self, owner="alice", project="p", remote=False,
            permissions=("read",), limit=100):
        return self.supervisor.add(
            owner, project,
            RunBudget(limit, self.clock, lease_expires=500),
            permissions, remote,
        )

    def reload(self, supervisor, expected=None, owner="alice", project="p"):
        restored = RunSupervisor(self.clock, lambda run_id: True)
        restored.load_checkpoint(self.tmp.name, owner, project, expected)
        return restored

    def test_paused_checkpoint_round_trip_requires_reconcile_before_dispatch(self):
        run_id = self.add()
        ran = []
        self.assertTrue(self.supervisor.run_step(
            "alice", "p", run_id, "one", lambda: ran.append("one")
        ))
        self.clock.advance(25)
        self.supervisor.pause("alice", "p")
        rev = self.supervisor.revision("alice", "p", run_id)
        expected = {run_id: rev}
        self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")
        other = self.add(owner="bob", project="q")
        self.supervisor.save_checkpoint(self.tmp.name, "bob", "q")
        self.clock.advance(1000)
        restored = self.reload(self.supervisor, expected)
        self.assertIsNone(restored.revision("bob", "q", other))
        self.assertEqual(
            restored.summary("alice", "p")["runs"][0]["state"], PAUSED
        )
        self.assertEqual(
            restored.summary("alice", "p")["runs"][0]["remaining"], 75.0
        )
        with self.assertRaises(ValueError):
            restored.run_step("alice", "p", run_id, "two", lambda: ran.append("two"))
        self.assertFalse(restored.resume(
            "alice", "p", run_id, rev, ("read",), 1, 1200
        ))
        self.assertTrue(restored.reconcile("alice", "p", run_id))
        rev = restored.revision("alice", "p", run_id)
        self.assertFalse(restored.resume(
            "alice", "p", run_id, rev, ("write",), 1, 1200
        ))
        self.assertTrue(restored.resume(
            "alice", "p", run_id, rev, ("read",), 1, 1200
        ))
        self.assertFalse(restored.run_step(
            "alice", "p", run_id, "one", lambda: ran.append("one")
        ))
        self.assertTrue(restored.run_step(
            "alice", "p", run_id, "two", lambda: ran.append("two")
        ))
        self.assertEqual(ran, ["one", "two"])

    def test_checkpoint_restored_active_requires_reconcile_and_fresh_authorization(self):
        run_id = self.add()
        self.supervisor.run_step("alice", "p", run_id, "one", lambda: None)
        self.clock.advance(10)
        self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")
        restored = self.reload(self.supervisor)
        self.assertEqual(
            restored.summary("alice", "p")["runs"][0]["state"], UNCERTAIN
        )
        self.assertEqual(
            restored.summary("alice", "p")["runs"][0]["remaining"], 90.0
        )
        ran = []
        with self.assertRaisesRegex(ValueError, "not active"):
            restored.run_step("alice", "p", run_id, "two", lambda: ran.append("two"))
        self.assertEqual(ran, [])
        rev = restored.revision("alice", "p", run_id)
        self.assertFalse(restored.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertTrue(restored.reconcile("alice", "p", run_id))
        rev = restored.revision("alice", "p", run_id)
        self.assertFalse(restored.resume(
            "alice", "p", run_id, rev, ("read",), 0, 600
        ))
        self.assertTrue(restored.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertTrue(restored.run_step(
            "alice", "p", run_id, "two", lambda: ran.append("two")
        ))
        self.assertEqual(ran, ["two"])

    def test_checkpoint_restored_pause_requested_becomes_uncertain(self):
        run_id = self.add()
        self.supervisor._runs[run_id].budget.request_pause()
        rev = self.supervisor.revision("alice", "p", run_id)
        self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")
        restored = self.reload(self.supervisor, {run_id: rev})
        self.assertEqual(
            restored.summary("alice", "p")["runs"][0]["state"], UNCERTAIN
        )
        ran = []
        with self.assertRaisesRegex(ValueError, "not active"):
            restored.run_step("alice", "p", run_id, "step", lambda: ran.append("step"))
        self.assertEqual(ran, [])
        self.assertFalse(restored.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))
        self.assertTrue(restored.reconcile("alice", "p", run_id))
        rev = restored.revision("alice", "p", run_id)
        self.assertFalse(restored.resume(
            "alice", "p", run_id, rev, ("read",), 0, 600
        ))
        self.assertTrue(restored.resume(
            "alice", "p", run_id, rev, ("read",), 1, 600
        ))

    def test_checkpoint_preserves_uncertain_remote_ownership_and_cancel(self):
        run_id = self.add(remote=True, permissions=("read", "write"))
        self.supervisor.pause("alice", "p")
        self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")
        restored = self.reload(self.supervisor)
        self.assertEqual(
            restored.summary("alice", "p")["runs"][0]["state"], UNCERTAIN
        )
        rev = restored.revision("alice", "p", run_id)
        self.assertFalse(restored.resume(
            "alice", "p", run_id, rev, ("read", "write"), 1, 600
        ))
        self.assertFalse(restored.reconcile("bob", "p", run_id))
        self.assertFalse(restored.reconcile("alice", "q", run_id))
        self.assertFalse(restored.reconcile("alice", "p", run_id))
        self.assertEqual(
            restored.resume("alice", "p", run_id, 1, ("read", "write"),
                            1, 600),
            False,
        )
        rev = restored.revision("alice", "p", run_id)
        self.assertFalse(restored.resume(
            "alice", "p", run_id, rev, ("read", "write"), 1, 600
        ))
        bind_remote_fixture(restored, run_id)
        self.assertTrue(restored.reconcile("alice", "p", run_id))
        rev = restored.revision("alice", "p", run_id)
        self.assertTrue(restored.resume(
            "alice", "p", run_id, rev, ("read", "write"), 1, 600
        ))
        restored._runs[run_id].budget.cancel()
        restored.save_checkpoint(self.tmp.name, "alice", "p")
        again = self.reload(self.supervisor)
        self.assertEqual(
            again.summary("alice", "p")["runs"][0]["state"], CANCELLED
        )
        self.assertFalse(again.resume(
            "alice", "p", run_id, again.revision("alice", "p", run_id),
            ("read", "write"), 2, 700,
        ))

    def test_checkpoint_rejects_stale_tampered_and_unsafe_state(self):
        run_id = self.add()
        self.supervisor.pause("alice", "p")
        rev = self.supervisor.revision("alice", "p", run_id)
        path = self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")
        self.assertEqual(os.stat(path).st_mode & 0o077, 0)
        for expected in ({run_id: rev + 1}, {}):
            with self.assertRaises(ValueError):
                self.reload(self.supervisor, expected)
        with self.assertRaises(ValueError):
            self.reload(self.supervisor, owner="bob")
        with open(path, "rb") as handle:
            raw = handle.read()
        for data in (
            raw.replace(b'"version":1', b'"version":2'),
            raw.replace(b'"owner":"alice"', b'"owner":"bob"'),
            raw.replace(b'"permissions":["read"]', b'"command":"rm -rf"'),
            raw.replace(b'"permissions":["read"]', b'"permissions":[1]'),
            raw + b" token",
        ):
            if data == raw:
                continue
            with open(path, "wb") as handle:
                handle.write(data)
            os.chmod(path, 0o600)
            with self.assertRaises((ValueError, UnicodeDecodeError)):
                self.reload(self.supervisor)
        os.chmod(path, 0o644)
        with self.assertRaises(ValueError):
            self.reload(self.supervisor)
        os.chmod(path, 0o600)
        target = os.path.join(self.tmp.name, "target.json")
        with open(path, "rb") as source, open(target, "wb") as dest:
            dest.write(source.read())
        os.unlink(path)
        os.symlink(target, path)
        with self.assertRaises(ValueError):
            self.reload(self.supervisor, owner="alice", project="p")

    def test_checkpoint_rejects_missing_and_omitted_expected_revisions(self):
        run_id = self.add()
        self.supervisor.pause("alice", "p")
        rev = self.supervisor.revision("alice", "p", run_id)
        self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")
        with self.assertRaises(ValueError):
            self.reload(self.supervisor, owner="bob")
        with self.assertRaises(ValueError):
            self.reload(self.supervisor, {})
        self.add(owner="alice", project="p")
        second_id = sorted(self.supervisor._runs)[-1]
        rev2 = self.supervisor.revision("alice", "p", second_id)
        self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")
        with self.assertRaises(ValueError):
            self.reload(self.supervisor, {run_id: rev})
        self.reload(self.supervisor, {run_id: rev, second_id: rev2})

    def test_checkpoint_directory_is_not_modified_or_chmodded(self):
        run_id = self.add()
        self.supervisor.pause("alice", "p")
        broad = os.path.join(self.tmp.name, "broad")
        os.mkdir(broad, 0o755)
        os.chmod(broad, 0o755)
        with self.assertRaises(ValueError):
            self.supervisor.save_checkpoint(broad, "alice", "p")
        self.assertEqual(os.stat(broad).st_mode & 0o777, 0o755)
        self.assertEqual(os.listdir(broad), [])
        real = os.path.join(self.tmp.name, "real")
        os.mkdir(real, 0o700)
        link = os.path.join(self.tmp.name, "link")
        os.symlink(real, link)
        with self.assertRaises(ValueError):
            self.supervisor.save_checkpoint(link, "alice", "p")
        self.assertEqual(os.stat(real).st_mode & 0o777, 0o700)
        self.assertEqual(os.listdir(real), [])
        with self.assertRaises(ValueError):
            self.supervisor.load_checkpoint(broad, "alice", "p")
        fresh = os.path.join(self.tmp.name, "fresh")
        path = self.supervisor.save_checkpoint(fresh, "alice", "p")
        self.assertEqual(os.stat(fresh).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_checkpoint_contains_only_allowlisted_data_and_private_atomic_file(self):
        run_id = self.add(permissions=("read",))
        self.supervisor.run_step("alice", "p", run_id, "step-one", lambda: None)
        path = self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")
        self.assertEqual(os.stat(self.tmp.name).st_mode & 0o077, 0)
        self.assertEqual(os.stat(path).st_mode & 0o077, 0)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        for forbidden in ("token", "command", "argv", "secret", "token-value"):
            self.assertNotIn(forbidden, text.lower())
        leftovers = [name for name in os.listdir(self.tmp.name) if name.startswith(".")]
        self.assertEqual(leftovers, [])


class OwnedProcessTests(unittest.TestCase):
    def setUp(self):
        from gateway.run_pause import OwnedProcess
        self.OwnedProcess = OwnedProcess
        self.clock = Clock()

    def test_requires_verified_group_and_acknowledges_descendant_state(self):
        code = (
            "import os, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "print(os.getpid(), child.pid, flush=True)\n"
            "time.sleep(30)\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            leader, descendant = map(int, process.stdout.readline().split())
            owned = self.OwnedProcess(leader, leader)
            self.assertTrue(owned.stop())
            self.assertEqual(
                self.OwnedProcess._state(leader, leader), "stopped")
            self.assertEqual(
                self.OwnedProcess._state(descendant, leader), "stopped")
            self.assertTrue(owned.resume())
            self.assertEqual(
                self.OwnedProcess._state(descendant, leader), "running")
        finally:
            # This fixture starts a new session, so its PID is the isolated
            # process-group ID. Kill the whole group before reaping its leader.
            import os
            import signal
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
            process.stdout.close()
        self.assertFalse(owned.stop())
        with self.assertRaises(ValueError):
            self.OwnedProcess(leader + 1, leader)
        with self.assertRaises(ValueError):
            self.OwnedProcess(1, 1)
        for pid, pgid in ((True, 1), ("1", 1), (2, True)):
            with self.assertRaises(ValueError):
                self.OwnedProcess(pid, pgid)

    def test_restart_refuses_stale_identity_and_never_signals_unowned_group(self):
        import signal
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            supervisor = RunSupervisor(self.clock, lambda _: True)
            run_id = supervisor.add(
                "alice", "p", RunBudget(100, self.clock, 500), remote=True)
            supervisor.save_checkpoint(root, "alice", "p")
            restored = RunSupervisor(self.clock, lambda _: True, local_resume=lambda _: True)
            restored.load_checkpoint(root, "alice", "p")
            self.assertFalse(restored.pause("alice", "p") == {run_id: PAUSED})
            with patch("gateway.run_pause.os.killpg") as killpg:
                self.assertFalse(restored.resume(
                    "alice", "p", run_id, restored.revision("alice", "p", run_id),
                    (), 1, 600))
                killpg.assert_not_called()
        rows = {4321: (4321, "S", 4242)}
        with patch.object(self.OwnedProcess, "_identity", return_value="recorded"), \
                patch.object(self.OwnedProcess, "_rows", return_value=rows), \
                patch("gateway.run_pause.os.geteuid", return_value=4242), \
                patch("gateway.run_pause.os.killpg", side_effect=PermissionError) as killpg:
            self.assertFalse(self.OwnedProcess(4321, 4321).stop())
            killpg.assert_called_once_with(4321, signal.SIGSTOP)

    def test_missing_remote_ack_is_uncertain_without_replay(self):
        from unittest.mock import patch
        sent = []
        with patch.object(self.OwnedProcess, "_identity", return_value="recorded"):
            remote = self.OwnedProcess(
                10, 10, owner_id="alice",
                remote_send=lambda *args: sent.append(args) and False)
        supervisor = RunSupervisor(self.clock, lambda _: True)
        run_id = supervisor.add(
            "alice", "p", RunBudget(100, self.clock, 500), (), remote=True)
        self.assertEqual(remote.send_remote("pause", "alice"), False)
        self.assertEqual(sent, [("pause", 10, "recorded", "alice")])
        self.assertEqual(supervisor.pause("alice", "p"), {run_id: UNCERTAIN})
        self.assertEqual(supervisor.pause("alice", "p"), {run_id: UNCERTAIN})
        self.assertFalse(supervisor.resume(
            "alice", "p", run_id, supervisor.revision("alice", "p", run_id),
            (), 1, 600))
        self.assertEqual(remote.send_remote("pause", "bob"), False)
        self.assertEqual(len(sent), 1)

    def test_start_process_binds_child_requires_ack_and_closes_group(self):
        from unittest.mock import patch
        stopped, resumed = [], []
        with patch.object(self.OwnedProcess, "_identity", return_value="recorded"):
            owned = self.OwnedProcess(4321, 4321, expected_start="recorded")
        owned.stop = lambda: stopped.append(True) or True
        owned.resume = lambda: resumed.append(True) or True
        supervisor = RunSupervisor(self.clock, lambda _: False)
        run_id = supervisor.add("alice", "p", RunBudget(100, self.clock, 500))
        closed = []
        owned.drained = lambda: True

        class Handle:
            returncode = None

            def poll(self):
                raise AssertionError("the group leader must remain unreaped until the group drains")
            def wait(self, timeout=None):
                closed.append(timeout)
        with patch.object(
            self.OwnedProcess, "start_group",
            return_value=(Handle(), owned),
        ) as start:
            handle = supervisor.start_process("alice", "p", run_id, ["fixture"])
            with self.assertRaises(ValueError):
                supervisor.start_process("alice", "p", run_id, ["fixture"])
            with self.assertRaises(ValueError):
                supervisor.start_process("bob", "p", run_id, ["fixture"])
            with self.assertRaises(ValueError):
                supervisor.bind_process("bob", "p", run_id, owned)
            start.assert_called_once_with(
                ["fixture"], remote_send=None, owner_id=None, cwd=None,
                env=None, stdin=None, stdout=None, stderr=None,
            )
            self.assertEqual(supervisor.pause("alice", "p"), {run_id: PAUSED})
            rev = supervisor.revision("alice", "p", run_id)
            self.assertTrue(supervisor.resume(
                "alice", "p", run_id, rev, (), 1, 600))
            self.assertEqual(stopped, [True])
            self.assertEqual(resumed, [True])
            self.assertFalse(supervisor.close_process("alice", "q", run_id))
            self.assertTrue(supervisor.close_process("alice", "p", run_id))
            self.assertFalse(supervisor.close_process("alice", "p", run_id))
            self.assertIsNotNone(handle)
            self.assertEqual(closed, [5])
        with self.assertRaises(ValueError):
            self.OwnedProcess.start_group(["fixture"], stdout=subprocess.PIPE)

    def test_start_process_rejects_arbitrary_pid_inputs_and_remote_owner(self):
        from unittest.mock import patch
        supervisor = RunSupervisor(self.clock, lambda _: True)
        run_id = supervisor.add(
            "alice", "p", RunBudget(100, self.clock, 500), (), remote=True)
        with patch.object(self.OwnedProcess, "_identity", return_value="recorded"):
            wrong_owner = self.OwnedProcess(4321, 4321, owner_id="bob")
        with self.assertRaises(ValueError):
            supervisor.bind_process("alice", "p", run_id, wrong_owner)
        with self.assertRaises(ValueError):
            supervisor.bind_process("alice", "q", run_id, wrong_owner)
        self.assertFalse(supervisor.close_process("alice", "p", run_id))
        for command in (None, [], ["fixture", ""], ["fixture", 1], "fixture"):
            with self.assertRaises(ValueError):
                self.OwnedProcess.start_group(command)

    def test_bound_owned_process_requires_ack_and_resume_handler(self):
        from unittest.mock import patch
        stopped, resumed = [], []
        with patch.object(self.OwnedProcess, "_identity", return_value="recorded"):
            process = self.OwnedProcess(
                4321, 4321, expected_start="recorded", remote_send=None)
        process.stop = lambda: stopped.append(True) or True
        process.resume = lambda: resumed.append(True) or False
        supervisor = RunSupervisor(
            self.clock, lambda _: False,
            local_resume=lambda _: True,
        )
        run_id = supervisor.add("alice", "p", RunBudget(100, self.clock, 500))
        with self.assertRaises(ValueError):
            supervisor.bind_process("bob", "p", run_id, process)
        supervisor.bind_process("alice", "p", run_id, process)
        self.assertEqual(supervisor.pause("alice", "p"), {run_id: PAUSED})
        rev = supervisor.revision("alice", "p", run_id)
        self.assertFalse(supervisor.resume(
            "alice", "p", run_id, rev, (), 1, 600))
        self.assertEqual(stopped, [True])
        self.assertEqual(resumed, [True])
        self.assertEqual(
            supervisor.summary("alice", "p")["runs"][0]["state"], UNCERTAIN)


class RunPauseCliTests(unittest.TestCase):
    def setUp(self):
        from gateway.run_pause import run_cli
        self.run_cli = run_cli
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock(now=100.0)
        self.acks = []
        self.ack = False

        def stop(run_id):
            self.acks.append(run_id)
            return self.ack

        self.supervisor = RunSupervisor(self.clock, stop)
        self.run_id = self.supervisor.add(
            "alice", "p", RunBudget(100, self.clock, lease_expires=500),
            ("read",), remote=False,
        )
        self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")

    def invoke(self, *args):
        import io
        out, err = io.StringIO(), io.StringIO()
        argv = [
            "--directory", self.tmp.name, "--owner", "alice",
            "--project", "p", *args,
        ]
        code = self.run_cli(
            argv, clock=self.clock, local_stop=lambda run_id: (
                self.acks.append(run_id) or self.ack
            ), stdout=out, stderr=err,
        )
        return code, out.getvalue(), err.getvalue()

    def test_cli_status_and_unacked_pause_are_safe_control(self):
        code, out, err = self.invoke("status")
        self.assertEqual(code, 0, err)
        self.assertIn('"state": "active"', out)
        code, out, err = self.invoke("pause")
        self.assertEqual(code, 0, err)
        self.assertIn('"pause_requested"', out)
        self.assertEqual(self.acks, [self.run_id])
        code, out, err = self.invoke("status")
        self.assertEqual(code, 0, err)
        self.assertIn('"state": "pause_requested"', out)

    def test_cli_resume_requires_revision_permissions_and_fresh_lease(self):
        self.ack = True
        self.assertEqual(self.invoke("pause")[0], 0)
        rev = RunSupervisor(self.clock, lambda run_id: True)
        rev.load_checkpoint(self.tmp.name, "alice", "p")
        expected_rev = rev.revision("alice", "p", self.run_id)
        code, _, err = self.invoke(
            "resume", "--run-id", self.run_id, "--revision", str(expected_rev),
            "--permissions", "write", "--authorization", "1",
            "--lease-expires", "600", "--reconcile",
        )
        self.assertEqual(code, 1)
        self.assertIn("resume rejected", err)
        code, out, err = self.invoke(
            "resume", "--run-id", self.run_id, "--revision", str(expected_rev),
            "--permissions", "read", "--authorization", "1",
            "--lease-expires", "600", "--reconcile",
        )
        self.assertEqual(code, 0, err)
        self.assertIn('"state": "active"', out)
        code, _, _ = self.invoke(
            "resume", "--run-id", self.run_id, "--revision", str(expected_rev),
            "--permissions", "read", "--authorization", "2",
            "--lease-expires", "700", "--reconcile",
        )
        self.assertEqual(code, 1)

    def test_cli_rejects_ownership_mismatch_and_raw_signal_inputs(self):
        import io
        out, err = io.StringIO(), io.StringIO()
        code = self.run_cli(
            ["--directory", self.tmp.name, "--owner", "bob", "--project", "p",
             "status"], clock=self.clock, local_stop=lambda run_id: True,
            stdout=out, stderr=err,
        )
        self.assertEqual(code, 1, err.getvalue())
        self.assertEqual(out.getvalue(), "")
        out, err = io.StringIO(), io.StringIO()
        code = self.run_cli(
            ["--directory", self.tmp.name, "--owner", "alice", "--project", "p",
             "pause", "--run-id", "run-999"],
            clock=self.clock, local_stop=lambda run_id: True,
            stdout=out, stderr=err,
        )
        self.assertEqual(code, 1, err.getvalue())
        self.assertIn("run ownership mismatch", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        code, out_text, err_text = self.invoke(
            "pause", "--pid", "123",
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(out_text, "")
        self.assertIn("unrecognized arguments", err_text)
        for option in ("--pid", "--signal", "--kill"):
            out, err = io.StringIO(), io.StringIO()
            code = self.run_cli(
                ["--directory", self.tmp.name, "--owner", "alice",
                 "--project", "p", "pause", option, "123"],
                clock=self.clock, local_stop=lambda run_id: True,
                stdout=out, stderr=err,
            )
            self.assertNotEqual(code, 0, err.getvalue())
            self.assertEqual(out.getvalue(), "")
            self.assertIn("unrecognized arguments", err.getvalue())
        self.assertEqual(self.acks, [])

    def test_cli_cross_client_replay_leaves_uncertain_remote_request_for_reconcile(self):
        import io
        import json
        from unittest.mock import patch
        remote = RunSupervisor(self.clock, lambda run_id: True)
        remote_run = remote.add(
            "alice", "p", RunBudget(100, self.clock, lease_expires=500),
            ("read",), remote=True,
        )
        remote.save_checkpoint(self.tmp.name, "alice", "p")
        # Client A pauses the remote run without an acknowledgment transport.
        code, out, err = self.invoke("pause", "--run-id", remote_run)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {remote_run: UNCERTAIN})
        # Client B reloads the checkpoint and must reconcile before resume.
        code, out, err = self.invoke("status")
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        row = next(r for r in summary["runs"] if r["run_id"] == remote_run)
        self.assertEqual(row["state"], UNCERTAIN)
        self.assertEqual(row["remaining"], 100.0)
        rev = row["revision"]
        code, _, err = self.invoke(
            "resume", "--run-id", remote_run, "--revision", str(rev),
            "--permissions", "read", "--authorization", "1",
            "--lease-expires", "600",
        )
        self.assertEqual(code, 1)
        self.assertIn("resume rejected", err)
        code, out, err = self.invoke("reconcile", "--run-id", remote_run)
        self.assertEqual(code, 1, err)
        self.assertEqual(json.loads(out), {"reconciled": False})
        # Client B cannot resume a remote run without a bound process.
        code, out, err = self.invoke("status")
        rev = next(
            r for r in json.loads(out)["runs"] if r["run_id"] == remote_run
        )["revision"]
        code, _, err = self.invoke(
            "resume", "--run-id", remote_run, "--revision", str(rev),
            "--permissions", "read", "--authorization", "1",
            "--lease-expires", "600",
        )
        self.assertEqual(code, 1)
        # A client that owns the remote transport can resume from the
        # reconciled checkpoint and sends exactly one ownership-bound request.
        sent = []
        with patch.object(OwnedProcess, "_identity", return_value="recorded"):
            process = OwnedProcess(
                4321, 4321, expected_start="recorded", owner_id="alice",
                remote_send=lambda *args: sent.append(args) or True,
            )
        client = RunSupervisor(self.clock, lambda run_id: True)
        client.load_checkpoint(self.tmp.name, "alice", "p")
        self.assertFalse(client.reconcile("alice", "p", remote_run))
        bind_remote_fixture(client, remote_run, lambda *args: sent.append(args) or True)
        self.assertTrue(client.reconcile("alice", "p", remote_run))
        revision = client.revision("alice", "p", remote_run)
        self.assertTrue(client.resume(
            "alice", "p", remote_run, revision, ("read",), 1, 600
        ))
        self.assertEqual(sent, [("resume", 4321, "recorded", "alice")])
        client.save_checkpoint(self.tmp.name, "alice", "p")
        out, err = io.StringIO(), io.StringIO()
        code = self.run_cli(
            ["--directory", self.tmp.name, "--owner", "alice", "--project", "p",
             "status"], clock=self.clock, stdout=out, stderr=err,
        )
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn('"state": "uncertain"', out.getvalue())

    def test_cli_never_reports_paused_on_unacked_or_claimed_stop(self):
        import io
        import json
        for claim in (1, "yes", False, object()):
            out, err = io.StringIO(), io.StringIO()
            code = self.run_cli(
                ["--directory", self.tmp.name, "--owner", "alice",
                 "--project", "p", "pause"],
                clock=self.clock, local_stop=lambda run_id, c=claim: c,
                stdout=out, stderr=err,
            )
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(json.loads(out.getvalue()), {self.run_id: "pause_requested"})
            # A new supervisor per call: reloading sees pause_requested.
            out, err = io.StringIO(), io.StringIO()
            code = self.run_cli(
                ["--directory", self.tmp.name, "--owner", "alice",
                 "--project", "p", "status"],
                clock=self.clock, local_stop=lambda run_id: True,
                stdout=out, stderr=err,
            )
            self.assertEqual(code, 0, err.getvalue())
            self.assertIn('"state": "pause_requested"', out.getvalue())
            # Reset to active for the next claim by reloading a fresh run.
            self.supervisor = RunSupervisor(self.clock, lambda run_id: True)
            self.supervisor.load_checkpoint(
                self.tmp.name, "alice", "p", preserve_running_states=True
            )
            run = self.supervisor._get("alice", "p", self.run_id)
            run.budget.state = "active"
            self.supervisor.save_checkpoint(self.tmp.name, "alice", "p")
        out, err = io.StringIO(), io.StringIO()
        code = self.run_cli(
            ["--directory", self.tmp.name, "--owner", "alice",
             "--project", "p", "pause"],
            clock=self.clock, stdout=out, stderr=err,
        )
        self.assertEqual(code, 0, err.getvalue())
        self.assertNotIn('"state": "paused"', out.getvalue())


if __name__ == "__main__":
    unittest.main()
