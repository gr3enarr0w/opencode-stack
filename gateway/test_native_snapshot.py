import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if __package__:
    from . import delivery_revision
    from .delivery_revision import (
        RevisionBindingError,
        approved_text_snapshot,
        derive_revision_digest,
    )
else:
    import delivery_revision
    from delivery_revision import (
        RevisionBindingError,
        approved_text_snapshot,
        derive_revision_digest,
    )


class ApprovedTextSnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def test_returns_canonical_plain_utf8_text_and_optional_missing(self):
        self._write("src/z.py", "print('ok')\n")
        self._write("docs/readme.md", "héllo\r\n")
        paths = ["src/z.py", "docs/readme.md", "missing/plan.md"]

        with self.assertRaises(RevisionBindingError):
            approved_text_snapshot(self.root, paths)

        before = derive_revision_digest(self.root, ["src/z.py", "docs/readme.md"])
        snapshot = approved_text_snapshot(self.root, paths, allow_missing=True)
        after = derive_revision_digest(self.root, ["src/z.py", "docs/readme.md"])

        self.assertEqual(before, after)
        self.assertEqual(
            snapshot,
            {
                "docs/readme.md": "héllo\r\n",
                "missing/plan.md": None,
                "src/z.py": "print('ok')\n",
            },
        )
        self.assertEqual(list(snapshot), sorted(snapshot))

    def test_aggregate_bound_allows_exact_total_and_rejects_before_reads(self):
        self._write("a.txt", "12345")
        self._write("b.txt", "67890")
        self.assertEqual(
            approved_text_snapshot(self.root, ["b.txt", "a.txt"], max_bytes=10),
            {"a.txt": "12345", "b.txt": "67890"},
        )

        with mock.patch.object(
            delivery_revision.os, "read", side_effect=AssertionError("read called")
        ) as read:
            with self.assertRaisesRegex(RevisionBindingError, "size limit"):
                approved_text_snapshot(self.root, ["a.txt", "b.txt"], max_bytes=9)
        read.assert_not_called()

    def test_bound_is_enforced_during_reading(self):
        self._write("a.txt", "abc")
        with mock.patch.object(
            delivery_revision.os, "read", side_effect=[b"abcd", b""]
        ):
            with self.assertRaisesRegex(RevisionBindingError, "size limit"):
                approved_text_snapshot(self.root, ["a.txt"], max_bytes=3)

    def test_invalid_bounds_and_missing_mode_fail_closed(self):
        self._write("a.txt", "a")
        for value in (-1, True, 1.5, "10", None):
            with self.subTest(max_bytes=value):
                with self.assertRaises(RevisionBindingError):
                    approved_text_snapshot(self.root, ["a.txt"], max_bytes=value)
        with self.assertRaises(RevisionBindingError):
            approved_text_snapshot(self.root, ["a.txt"], allow_missing=1)

    def test_rejects_symlinks_hardlinks_and_special_files(self):
        target = self._write("target.txt", "secret-target")
        link = self.root / "link.txt"
        link.symlink_to(target)
        real_dir = self.root / "real"
        inside = self._write("real/inside.txt", "secret-inside")
        link_dir = self.root / "linkdir"
        link_dir.symlink_to(real_dir, target_is_directory=True)
        hard = self.root / "hard.txt"
        os.link(target, hard)
        fifo = self.root / "fifo"
        os.mkfifo(fifo)

        for name, paths in (
            ("symlink file", ["link.txt"]),
            ("symlink parent", ["linkdir/inside.txt"]),
            ("hardlink", ["hard.txt"]),
            ("hardlinked source", ["target.txt"]),
            ("fifo", ["fifo"]),
            ("directory", ["real"]),
        ):
            with self.subTest(name=name):
                with self.assertRaises(RevisionBindingError) as caught:
                    approved_text_snapshot(self.root, paths)
                self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(inside.read_text(encoding="utf-8"), "secret-inside")

    def test_rejects_nul_binary_and_invalid_utf8_without_leaking_contents(self):
        payloads = (
            ("nul", b"secret\x00value"),
            ("invalid", b"secret\xff\xfe"),
            ("truncated", b"secret\xe2\x82"),
        )
        for name, payload in payloads:
            with self.subTest(name=name):
                self._write("bad.dat", payload)
                with self.assertRaises(RevisionBindingError) as caught:
                    approved_text_snapshot(self.root, ["bad.dat"])
                self.assertNotIn("secret", repr(caught.exception))
                self.assertIsNone(caught.exception.__cause__)


if __name__ == "__main__":
    unittest.main()
