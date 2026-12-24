import os
import tempfile
import unittest
from pathlib import Path

from delivery_evidence import (
    Candidate,
    CriterionEvidence,
    Gap,
    ReviewEvidence,
)
from delivery_revision import (
    RevisionBindingError,
    check_delivery_acceptance,
    derive_revision_digest,
    derive_scope_digest,
)


class DeliveryRevisionTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.approved = ["src/untracked.py", "docs/readme.md"]
        self._write("src/untracked.py", "print('v1')\n")
        self._write("docs/readme.md", "readme\n")
        self.scope = derive_scope_digest(self.root, self.approved)
        self.revision = derive_revision_digest(self.root, self.approved)

    def _write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _acceptance(
        self,
        scope,
        revision,
        *,
        candidate_scope=None,
        candidate_revision=None,
    ):
        candidate = Candidate(
            assignment="assignment-1",
            owner="owner",
            approved_scope_digest=(
                scope if candidate_scope is None else candidate_scope
            ),
            current_revision_digest=(
                revision if candidate_revision is None else candidate_revision
            ),
            criteria=("tests",),
            requires_review=True,
        )
        evidence = (
            CriterionEvidence(
                criterion="tests",
                assignment="assignment-1",
                owner="owner",
                scope_digest=scope,
                revision_digest=revision,
                status="passed",
            ),
        )
        review = ReviewEvidence(
            assignment="assignment-1",
            owner="owner",
            scope_digest=scope,
            revision_digest=revision,
            reviewer="reviewer",
            status="approved",
        )
        return check_delivery_acceptance(
            self.root, self.approved, candidate, evidence, review
        )

    def test_untracked_edit_invalidates_stale_acceptance(self):
        self.assertRegex(self.scope, r"^[0-9a-f]{64}$")
        self.assertRegex(self.revision, r"^[0-9a-f]{64}$")
        self.assertTrue(self._acceptance(self.scope, self.revision).accepted)

        # There is no git metadata; every approved file is untracked content.
        self._write("src/untracked.py", "print('v2')\n")

        stale = self._acceptance(self.scope, self.revision)
        self.assertEqual(stale.status, "blocked")
        self.assertIn(Gap("criterion:tests", "stale-revision"), stale.gaps)
        self.assertIn(Gap("review", "stale-revision"), stale.gaps)

        fresh_scope = derive_scope_digest(self.root, self.approved)
        fresh_revision = derive_revision_digest(self.root, self.approved)
        self.assertEqual(fresh_scope, self.scope)
        self.assertNotEqual(fresh_revision, self.revision)

        # Candidate-supplied digests are ignored in favour of current ones.
        fresh = self._acceptance(
            fresh_scope,
            fresh_revision,
            candidate_scope="0" * 64,
            candidate_revision="f" * 64,
        )
        self.assertTrue(fresh.accepted)

    def test_missing_paths_deletions_and_permissions_change_revision(self):
        approved = [*self.approved, "optional/missing.txt"]
        src = self.root / "src/untracked.py"
        docs = self.root / "docs/readme.md"
        os.chmod(src, 0o644)
        os.chmod(docs, 0o644)

        scope = derive_scope_digest(self.root, approved)
        initial = derive_revision_digest(self.root, approved)
        self.assertEqual(initial, derive_revision_digest(self.root, approved))
        self.assertEqual(
            scope,
            derive_scope_digest(self.root, list(reversed(approved))),
        )

        os.chmod(src, 0o600)
        after_chmod = derive_revision_digest(self.root, approved)
        self.assertNotEqual(after_chmod, initial)
        self.assertEqual(scope, derive_scope_digest(self.root, approved))

        docs.unlink()
        after_delete = derive_revision_digest(self.root, approved)
        self.assertNotEqual(after_delete, after_chmod)
        self.assertEqual(scope, derive_scope_digest(self.root, approved))

        self._write("optional/missing.txt", "now present\n")
        after_create = derive_revision_digest(self.root, approved)
        self.assertNotEqual(after_create, after_delete)
        self.assertEqual(scope, derive_scope_digest(self.root, approved))

    def test_unsafe_paths_fail_closed(self):
        regular = self._write("unsafe/regular.txt", "regular\n")
        target = self._write("unsafe/target.txt", "target\n")
        link_file = self.root / "unsafe/link.txt"
        link_file.symlink_to(target)
        real_dir = self.root / "unsafe/real"
        self._write("unsafe/real/inside.txt", "inside\n")
        link_dir = self.root / "unsafe/linkdir"
        link_dir.symlink_to(real_dir, target_is_directory=True)
        hard_source = self._write("unsafe/hard-source.txt", "hard\n")
        hard_link = self.root / "unsafe/hard-link.txt"
        os.link(hard_source, hard_link)
        fifo = self.root / "unsafe/fifo"
        os.mkfifo(fifo)

        bad_lists = [
            ("empty", []),
            ("duplicate", ["unsafe/regular.txt", "unsafe/regular.txt"]),
            ("drive", ["C:/private/file"]),
            ("tilde", ["~/file"]),
            ("case alias", ["Absent", "absent"]),
            ("dot", ["unsafe/./regular.txt"]),
            ("double slash", ["unsafe//regular.txt"]),
            ("traversal", ["unsafe/../unsafe/regular.txt"]),
            ("escape", ["../outside.txt"]),
            ("absolute", [str(regular)]),
            ("backslash", ["unsafe\\regular.txt"]),
            ("git directory", [".git/config"]),
            ("nested git directory", ["nested/.git/config"]),
            ("symlink file", ["unsafe/link.txt"]),
            ("symlink parent", ["unsafe/linkdir/inside.txt"]),
            ("hardlink", ["unsafe/hard-link.txt"]),
            ("hardlinked source", ["unsafe/hard-source.txt"]),
            ("special file", ["unsafe/fifo"]),
            ("directory", ["unsafe/real"]),
        ]
        for name, paths in bad_lists:
            with self.subTest(name=name):
                with self.assertRaises(RevisionBindingError):
                    derive_scope_digest(self.root, paths)
                with self.assertRaises(RevisionBindingError):
                    derive_revision_digest(self.root, paths)

    def test_unsafe_roots_fail_closed(self):
        root_link = self.root / "root-link"
        root_link.symlink_to(self.root, target_is_directory=True)
        not_dir = self._write("not-dir.txt", "not a directory\n")
        git_root = self.root / ".git"
        git_root.mkdir()
        bad_roots = [
            ("symlink", root_link),
            ("file", not_dir),
            ("relative", "relative-root"),
            ("missing", self.root / "missing-root"),
            ("noncanonical", str(self.root) + "/."),
            ("filesystem root", Path("/")),
            ("git root", git_root),
        ]
        for name, root in bad_roots:
            with self.subTest(name=name):
                with self.assertRaises(RevisionBindingError):
                    derive_scope_digest(root, self.approved)
                with self.assertRaises(RevisionBindingError):
                    derive_revision_digest(root, self.approved)


if __name__ == "__main__":
    unittest.main()
