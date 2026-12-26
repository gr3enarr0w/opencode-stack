"""Deterministic concurrency feedback for native dispatch waves."""
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dispatch

TIMEOUT = 5.0


def brief(ident, *, reads=(), writes=(), depends_on=()):
    return {
        "id": ident,
        "objective": f"complete {ident}",
        "decisions": ["use the isolated fixture"],
        "evidence": ["prior fixture state"],
        "criteria": ["expected result is observable"],
        "reads": list(reads),
        "writes": list(writes),
        "depends_on": list(depends_on),
        "prerequisites": [],
        "expected_result": f"{ident} matches expected result",
    }


class DispatchConcurrencyFeedbackTest(unittest.TestCase):
    def test_independent_assignments_run_together(self):
        plan = [
            brief("alpha", writes=["alpha.txt"]),
            brief("beta", writes=["beta.txt"]),
        ]
        approved = {"alpha.txt", "beta.txt"}
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        started = []
        delivered = []
        accepted_events = []

        def deliver(project, item, gateway_alias, approved_paths):
            with lock:
                started.append(item["id"])
            barrier.wait(timeout=TIMEOUT)
            with lock:
                delivered.append(item["id"])
            return item["id"] + " done"

        def accept(project, item, raw, gateway_alias, approved_paths, gate, plan_arg, accepted_arg):
            with lock:
                accepted_events.append(item["id"])

        with patch.object(dispatch, "_deliver", new=deliver), \
                patch.object(dispatch, "_accept", new=accept):
            accepted = dispatch._dispatch(Path("."), plan, approved, None, None)

        self.assertEqual(accepted, {"alpha", "beta"})
        self.assertEqual(sorted(started), ["alpha", "beta"])
        self.assertEqual(sorted(delivered), ["alpha", "beta"])
        self.assertEqual(sorted(accepted_events), ["alpha", "beta"])

    def test_dependent_assignment_waits_for_producer_acceptance(self):
        plan = [
            brief("producer-one", writes=["one.txt"]),
            brief("producer-two", writes=["two.txt"]),
            brief("check", reads=["one.txt", "two.txt"],
                  depends_on=["producer-one", "producer-two"]),
        ]
        approved = {"one.txt", "two.txt"}
        lock = threading.Lock()
        delivered = []
        accepted_ids = []
        producers_accepted = threading.Event()

        def deliver(project, item, gateway_alias, approved_paths):
            if item["id"] == "check":
                self.assertTrue(
                    producers_accepted.wait(timeout=TIMEOUT),
                    "dependent assignment ran before producers were accepted",
                )
            with lock:
                delivered.append(item["id"])
            return item["id"] + " done"

        def accept(project, item, raw, gateway_alias, approved_paths, gate, plan_arg, accepted_arg):
            with lock:
                accepted_ids.append(item["id"])
                if {"producer-one", "producer-two"} <= set(accepted_ids):
                    producers_accepted.set()

        with patch.object(dispatch, "_deliver", new=deliver), \
                patch.object(dispatch, "_accept", new=accept):
            accepted = dispatch._dispatch(Path("."), plan, approved, None, None)

        self.assertEqual(accepted, {"producer-one", "producer-two", "check"})
        self.assertEqual(delivered[-1], "check")
        self.assertEqual(sorted(delivered[:2]), ["producer-one", "producer-two"])
        self.assertEqual(accepted_ids[-1], "check")
        self.assertEqual(sorted(accepted_ids[:2]), ["producer-one", "producer-two"])

    def test_conflicting_assignments_wait_and_reject_without_premature_calls(self):
        plan = [
            brief("first-write", writes=["shared.txt"]),
            brief("second-write", writes=["shared.txt"]),
            brief("reader", reads=["shared.txt"]),
        ]
        approved = {"shared.txt"}
        lock = threading.Lock()
        delivered = []
        accepted_ids = []
        accepted_events = {
            ident: threading.Event() for ident in ("first-write", "second-write")
        }

        def deliver(project, item, gateway_alias, approved_paths):
            ident = item["id"]
            if ident == "second-write":
                self.assertTrue(
                    accepted_events["first-write"].wait(timeout=TIMEOUT),
                    "conflicting writer started before first writer was accepted",
                )
            elif ident == "reader":
                self.assertTrue(
                    accepted_events["second-write"].wait(timeout=TIMEOUT),
                    "conflicting reader started before conflicting writers were accepted",
                )
            with lock:
                delivered.append(ident)
            return ident + " done"

        def accept(project, item, raw, gateway_alias, approved_paths, gate, plan_arg, accepted_arg):
            ident = item["id"]
            with lock:
                accepted_ids.append(ident)
            event = accepted_events.get(ident)
            if event is not None:
                event.set()

        with patch.object(dispatch, "_deliver", new=deliver), \
                patch.object(dispatch, "_accept", new=accept):
            accepted = dispatch._dispatch(Path("."), plan, approved, None, None)

        self.assertEqual(accepted, {"first-write", "second-write", "reader"})
        self.assertEqual(delivered, ["first-write", "second-write", "reader"])
        self.assertEqual(accepted_ids, ["first-write", "second-write", "reader"])

        attempts = []

        def unexpected(project, item, gateway_alias, approved_paths):
            attempts.append(item["id"])
            return "unexpected"

        with patch.object(dispatch, "_deliver", new=unexpected):
            for item in plan[1:]:
                with self.subTest(item=item["id"]):
                    with self.assertRaisesRegex(
                        ValueError, "delivery must match a ready assignment"
                    ):
                        dispatch._execute(Path("."), item, plan, approved, set(), None)
        self.assertEqual(attempts, [])

    def test_unsatisfiable_dependency_rejects_before_any_worker(self):
        plan = [
            brief("one", writes=["one.txt"], depends_on=["two"]),
            brief("two", writes=["two.txt"], depends_on=["one"]),
        ]
        attempts = []

        def deliver(project, item, gateway_alias, approved_paths):
            attempts.append(item["id"])
            return "unexpected"

        with patch.object(dispatch, "_deliver", new=deliver), \
                patch.object(dispatch, "_accept", new=lambda *args: None):
            with self.assertRaisesRegex(ValueError, "dependency cycle"):
                dispatch._dispatch(Path("."), plan, {"one.txt", "two.txt"}, None, None)
        self.assertEqual(attempts, [])


if __name__ == "__main__":
    unittest.main()
