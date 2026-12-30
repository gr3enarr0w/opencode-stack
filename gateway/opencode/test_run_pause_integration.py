"""Isolated process-group supervision checks; no live OpenCode or network."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gateway.run_pause import (  # noqa: E402
    PAUSED, UNCERTAIN, OwnedProcess, RunBudget, RunSupervisor,
)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class OwnedProcessIntegrationTests(unittest.TestCase):
    def spawn(self):
        code = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(60)'])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        self.addCleanup(self.cleanup, proc)
        descendant = int(proc.stdout.readline())
        return proc, descendant

    @staticmethod
    def cleanup(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
        proc.stdout.close()

    def test_bound_process_resumed_without_redundant_callback(self):
        clock = Clock()
        managed = RunSupervisor(clock, lambda _: False)
        run_id = managed.add("owner", "project", RunBudget(100, clock, 500))
        proc, descendant = self.spawn()
        managed.bind_process("owner", "project", run_id, OwnedProcess(proc.pid, proc.pid))
        self.assertEqual(managed.pause("owner", "project"), {run_id: PAUSED})
        rev = managed.revision("owner", "project", run_id)
        self.assertTrue(managed.resume("owner", "project", run_id, rev, (), 1, 600))
        self.assertEqual(OwnedProcess._state(descendant, proc.pid), "running")

    def test_supervisor_starts_binds_pauses_resumes_and_closes_child_group(self):
        clock = Clock()
        managed = RunSupervisor(clock, lambda _: False)
        run_id = managed.add("owner", "project", RunBudget(100, clock, 500))
        code = (
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(60)'])\n"
            "time.sleep(60)\n"
        )
        handle = managed.start_process(
            "owner", "project", run_id,
            [sys.executable, "-c", code], stdin=subprocess.DEVNULL,
        )
        try:
            time.sleep(0.1)
            self.assertEqual(
                managed.pause("owner", "project"), {run_id: PAUSED})
            self.assertEqual(OwnedProcess._state(handle.pid, handle.pid), "stopped")
            rev = managed.revision("owner", "project", run_id)
            self.assertTrue(managed.resume(
                "owner", "project", run_id, rev, (), 1, 600))
            self.assertEqual(OwnedProcess._state(handle.pid, handle.pid), "running")
            with self.assertRaises(ValueError):
                managed.start_process("owner", "project", run_id, ["fixture"])
        finally:
            self.assertTrue(managed.close_process("owner", "project", run_id))
        self.assertIsNotNone(handle.poll())
        self.assertFalse(managed.close_process("owner", "project", run_id))

    def test_verified_group_descendants_and_restart(self):
        proc, descendant = self.spawn()
        owned = OwnedProcess(proc.pid, proc.pid)
        self.assertEqual(owned.stop(), True)
        self.assertEqual(OwnedProcess._state(proc.pid, proc.pid), "stopped")
        self.assertEqual(OwnedProcess._state(descendant, proc.pid), "stopped")
        reopened = OwnedProcess(proc.pid, proc.pid, expected_start=owned.expected_start)
        self.assertEqual(reopened.resume(), True)
        self.assertEqual(OwnedProcess._state(descendant, proc.pid), "running")
        with self.assertRaises(ValueError):
            OwnedProcess(proc.pid, proc.pid, expected_start="not-the-recorded-start")

    def test_supervisor_requires_bound_acknowledgment_and_persists_handler_need(self):
        clock = Clock()
        managed = RunSupervisor(clock, lambda _: False, local_resume=lambda _: False)
        run_id = managed.add("owner", "project", RunBudget(100, clock, 500))
        proc, _ = self.spawn()
        managed.bind_process("owner", "project", run_id, OwnedProcess(proc.pid, proc.pid))
        self.assertEqual(managed.pause("owner", "project"), {run_id: PAUSED})
        with tempfile.TemporaryDirectory() as directory:
            managed.save_checkpoint(directory, "owner", "project")
            restored = RunSupervisor(clock, lambda _: False)
            restored.load_checkpoint(directory, "owner", "project")
            restored.reconcile("owner", "project", run_id)
            revision = restored.revision("owner", "project", run_id)
            self.assertFalse(restored.resume(
                "owner", "project", run_id, revision, (), 1, 600))
            self.assertEqual(
                restored.summary("owner", "project")["runs"][0]["state"], PAUSED)

    def test_remote_pause_and_resume_require_explicit_acknowledgment(self):
        clock = Clock()
        calls = []

        def send(action, pid, start, owner):
            calls.append((action, pid, start, owner))
            return action == "pause"

        proc, _ = self.spawn()
        remote = OwnedProcess(
            proc.pid, proc.pid, owner_id="owner", remote_send=send)
        supervisor = RunSupervisor(clock, lambda _: False)
        run_id = supervisor.add(
            "owner", "project", RunBudget(100, clock, 500), (), remote=True)
        supervisor.bind_process("owner", "project", run_id, remote)
        self.assertEqual(
            supervisor.pause("owner", "project"), {run_id: PAUSED})
        self.assertEqual(
            supervisor.pause("owner", "project"), {run_id: PAUSED})
        self.assertEqual(
            calls, [("pause", proc.pid, remote.expected_start, "owner")])
        self.assertEqual(
            supervisor.summary("owner", "project")["runs"][0]["state"], PAUSED)
        rev = supervisor.revision("owner", "project", run_id)
        # Pause was acknowledged, but resume is not: never send it twice and
        # treat the run as uncertain until reconciliation.
        self.assertFalse(supervisor.resume(
            "owner", "project", run_id, rev, (), 1, 600))
        self.assertEqual(
            calls[1:], [("resume", proc.pid, remote.expected_start, "owner")])
        self.assertEqual(
            supervisor.summary("owner", "project")["runs"][0]["state"], UNCERTAIN)
        self.assertFalse(supervisor.resume(
            "owner", "project", run_id,
            supervisor.revision("owner", "project", run_id), (), 2, 700))
        self.assertEqual(len(calls), 2)

    def test_missing_remote_acknowledgment_is_uncertain_without_replay(self):
        calls = []

        def send(action, pid, start, owner):
            calls.append((action, pid, start, owner))
            return False

        proc, _ = self.spawn()
        remote = OwnedProcess(proc.pid, proc.pid, owner_id="owner", remote_send=send)
        self.assertFalse(remote.send_remote("pause", "owner"))
        self.assertEqual(len(calls), 1)
        self.assertFalse(remote.send_remote("resume", "other"))
        self.assertEqual(len(calls), 1)
        clock = Clock()
        supervisor = RunSupervisor(clock, lambda _: True)
        run_id = supervisor.add(
            "owner", "project", RunBudget(100, clock, 500), (), remote=True)
        self.assertEqual(supervisor.pause("owner", "project"), {run_id: UNCERTAIN})
        self.assertEqual(supervisor.pause("owner", "project"), {run_id: UNCERTAIN})
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
