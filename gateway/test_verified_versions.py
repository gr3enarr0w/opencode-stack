"""Focused regression tests for the shared verified OpenCode versions."""

import unittest

if __package__:
    from .opencode.verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from opencode.verified_versions import SUPPORTED_VERSIONS, canonical_version


class VerifiedVersionsTests(unittest.TestCase):
    def test_supported_versions_are_exact_native_tuple(self):
        self.assertIsInstance(SUPPORTED_VERSIONS, tuple)
        self.assertEqual(SUPPORTED_VERSIONS, ("2.6.7", "2.7.0"))

    def test_canonical_version_accepts_only_known_banner_prefixes(self):
        for raw, expected in (
            ("2.6.7", "2.6.7"),
            ("2.7.0", "2.7.0"),
            ("opencode 2.6.7", "2.6.7"),
            ("opencode 2.7.0", "2.7.0"),
            ("v2.6.7", "2.6.7"),
            ("v2.7.0", "2.7.0"),
            ("opencode v2.7.0\n", "2.7.0"),
        ):
            with self.subTest(raw=raw):
                self.assertIn(canonical_version(raw), SUPPORTED_VERSIONS)
                self.assertEqual(canonical_version(raw), expected)

    def test_unknown_or_inexact_versions_are_not_supported(self):
        for raw in (
            "opencode v2.6.70",
            "opencode v2.6.7-beta",
            "opencode v2.6.7.1",
            "opencode v2.7.00",
            "opencode v2.7.0-beta",
            "opencode 12.7.0",
            "opencode v2.7.1",
            "opencode 2.6",
            "opencode xv2.7.0",
            "no version output",
            "",
        ):
            with self.subTest(raw=raw):
                self.assertNotIn(canonical_version(raw), SUPPORTED_VERSIONS)


if __name__ == "__main__":
    unittest.main()
