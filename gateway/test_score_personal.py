import unittest

from score_personal import make_report


class PersonalPublishedScoresTest(unittest.TestCase):
    def setUp(self):
        self.sample = {
            "slug": "a-1", "model": "A 1", "aa_variant": "A 1 (Max)", "published_effort": "Max",
            "coding": {"terminalbench_v4_1": 0.5, "frontiercode_v2_0": 0.6},
        }
        self.panel = {"as_of": "2026-12-14", "reference_slugs": ["a-1"], "models": [self.sample]}

    def test_keeps_unscored_alias_and_separates_smoke_tests(self):
        local = {"cases": ["demo"], "scope": "screen", "results": [
            {"alias": "b", "case": "demo", "status": 200, "passed": True},
            {"alias": "c", "case": "demo", "status": 403, "passed": False},
        ]}
        r = make_report({"data": [{"id": "opencode-go-a.1"}, {"id": "b"}, {"id": "c"}]},
                        self.panel, {}, [local])
        self.assertEqual((r["registered"], r["scored_from_publisher"], r["with_complete_local_score"]), (3, 1, 1))
        by = {m["alias"]: m for m in r["models"]}
        self.assertEqual(by["opencode-go-a.1"]["published"]["available_mean"], 55.0)
        self.assertIsNone(by["b"]["published"])
        self.assertTrue(by["b"]["local_calibrations"][0]["complete_score"])
        self.assertFalse(by["c"]["local_calibrations"][0]["complete_score"])
        self.assertIsNone(r["tier_assignments"])

    def test_rejects_ambiguous_identity_and_different_effort(self):
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            make_report(["a.1", "opencode-go-a.1"], self.panel, {}, [])
        extra = {"models": [{**self.sample, "published_effort": "High"}]}
        with self.assertRaisesRegex(ValueError, "Mismatched benchmark variant"):
            make_report(["opencode-go-a.1"], self.panel, extra, [])

    def test_keeps_retest_as_separate_record(self):
        first = {"scope": "screen", "cases": ["x"], "results": [
            {"alias": "a.1", "case": "x", "status": 200, "passed": False},
        ]}
        retry = {**first, "scope": "targeted-high-recheck", "results": [
            {"alias": "a.1", "case": "x", "status": 200, "passed": True},
        ]}
        r = make_report(["a.1"], self.panel, {}, [first, retry])
        self.assertEqual([x["passed"] for x in r["models"][0]["local_calibrations"]], [0, 1])
