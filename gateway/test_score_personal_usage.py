import unittest
from score_personal_usage import compare


class PersonalUsageCopyTests(unittest.TestCase):
    def setUp(self):
        self.evidence = {
            "intelligence": {"opencode-go-example": {"index": 41, "variant": "Example (Max)"}},
            "go_plus": {"opencode-go-example": {"estimated_requests_per_5h": 3160}},
            "chatgpt_subscription_aliases": ["gpt-codex-example"],
            "other_costs": {"claude-example": {"input": "3", "output": "15", "source": "publisher"}},
        }

    def test_only_go_uses_monthly_usage(self):
        r = compare({"data": [{"id": "opencode-go-example"}, {"id": "gpt-codex-example"},
                              {"id": "claude-example"}]}, self.evidence, {"input": 1000, "output": 200})
        by = {r["alias"]: r for r in r["models"]}
        go = by["opencode-go-example"]
        self.assertEqual(go["quality"]["index"], 41)
        self.assertEqual(go["economics"]["estimated_monthly_requests"], 15800)
        self.assertNotIn("additional_usd_per_request", go["economics"])
        self.assertEqual(by["gpt-codex-example"]["economics"]["additional_usd_per_request"], 0)
        claude = by["claude-example"]["economics"]
        self.assertIsNone(claude["additional_usd_per_request"])
        self.assertEqual(claude["estimated_api_list_usd_per_request"], 0.006)

    def test_unknown_rows_stay_visible(self):
        rows = compare(["gpt-not-covered", "opencode-go-not-listed"], self.evidence)["models"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["quality"] is None for r in rows))
        by = {r["alias"]: r["economics"] for r in rows}
        self.assertIsNone(by["gpt-not-covered"]["additional_usd_per_request"])
        self.assertIsNone(by["opencode-go-not-listed"]["estimated_monthly_requests"])

    def test_no_api_list_estimate_without_user_token_mix(self):
        result = compare(["claude-example"], self.evidence)
        self.assertIsNone(result["models"][0]["economics"]["estimated_api_list_usd_per_request"])
        with self.assertRaises(ValueError):
            compare(["claude-example"], self.evidence, {"input": 100})

    def test_long_input_rate_is_per_request(self):
        self.evidence["other_costs"]["haiku"] = {
            "input": 0.1, "output": 0.5, "above_input_tokens": 100000,
            "above_rates": {"input": 0.5, "output": 2.5}, "source": "publisher",
        }
        def estimate(n):
            return compare(["haiku"], self.evidence, {"input": n, "output": 1000})["models"][0]["economics"]["estimated_api_list_usd_per_request"]
        self.assertAlmostEqual(estimate(100000), 0.0105)
        self.assertAlmostEqual(estimate(100001), 0.0525005)
