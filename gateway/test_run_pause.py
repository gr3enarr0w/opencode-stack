import unittest

from gateway.run_pause import (
    ACTIVE, CANCELLED, COMPLETED, PAUSED, PAUSE_REQUESTED, TIMED_OUT, UNCERTAIN,
    RunBudget, RunSupervisor,
)


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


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


if __name__ == "__main__":
    unittest.main()
