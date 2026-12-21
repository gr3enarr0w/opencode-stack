import subprocess
import tempfile
import unittest
from pathlib import Path

from handoff_verification import snapshot, verify_changes, verify_parent_calls


class VerificationTests(unittest.TestCase):
    def test_detects_git_metadata_and_rejects_git_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            metadata = root / ".git"
            metadata.mkdir()
            before = snapshot(root)
            (metadata / "config").write_text("unexpected")
            (root / "marker").write_bytes(b"ok")
            with self.assertRaises(ValueError):
                verify_changes(before, snapshot(root), {"marker": b"ok"})
            metadata.rename(root / "metadata")
            metadata.symlink_to("metadata", target_is_directory=True)
            with self.assertRaises(ValueError):
                snapshot(root)

    def test_independent_checkouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            roots = [Path(tmp) / "a", Path(tmp) / "b"]
            for root in roots:
                root.mkdir()
                subprocess.run(["git", "init", "-q", str(root)], check=True)
                (root / ".gitignore").write_text("ignored\n")
                (root / "ignored").write_text("old")
            before = [snapshot(root) for root in roots]
            for root, marker in zip(roots, (b"alpha", b"beta")):
                (root / "marker").write_bytes(marker)
            after = [snapshot(root) for root in roots]
            verify_changes(before[0], after[0], {"marker": b"alpha"})
            verify_changes(before[1], after[1], {"marker": b"beta"})
            for old, new, expected in [
                (before[0], after[0], {"marker": b"beta"}),
                (before[0], before[0], {"marker": b"alpha"}),
                (before[0], after[0], {}),
            ]:
                with self.assertRaises(ValueError):
                    verify_changes(old, new, expected)
            (roots[0] / "ignored").write_text("changed")
            with self.assertRaises(ValueError):
                verify_changes(before[0], snapshot(roots[0]), {"marker": b"alpha"})
            (roots[0] / "link").symlink_to("marker")
            with self.assertRaises(ValueError):
                snapshot(roots[0])

    def test_denies_silent_success_deletion_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                verify_changes({}, {}, {})
            file = root / "assigned"
            file.write_text("initial")
            initial = snapshot(root)
            file.write_text("edited")
            file.chmod(0o755)
            for before in (initial, {}):
                with self.assertRaises(ValueError):
                    verify_changes(before, snapshot(root), {"assigned": b"edited"})
            file.unlink()
            with self.assertRaises(ValueError):
                verify_changes(initial, snapshot(root), {"assigned": b""})
            with self.assertRaises(ValueError):
                snapshot(root / "missing")


def tool_part(tool, **args):
    return {"type": "tool", "tool": tool, "state": {"status": "completed", "input": args}}


class VerifyParentCallsTests(unittest.TestCase):
    def test_accepts_dispatch_with_optional_reads(self):
        dispatch = tool_part("subagent", agent="reviewer")
        verify_parent_calls([dispatch], "reviewer", {"src.py"})
        verify_parent_calls(
            [dispatch, tool_part("read", path="src.py")], "reviewer", {"src.py"}
        )

    def test_rejects_invalid_sequences(self):
        dispatch = tool_part("subagent", agent="reviewer")
        read = tool_part("read", path="src.py")
        for calls in ([], [read, dispatch], [dispatch, dispatch],
                      [dispatch, tool_part("read", path="secret.py")],
                      [dispatch, {"type": "tool", "tool": "read", "state": None}]):
            with self.subTest(calls=calls), self.assertRaises(ValueError):
                verify_parent_calls(calls, "reviewer", {"src.py"})
