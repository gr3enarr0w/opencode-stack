import copy
import unittest

from context_budget import apply


def make_config(models=None, compaction=None):
    if models is None:
        models = {
            "Auto": {
                "name": "Auto",
                "limit": {"context": 256000, "output": 64000},
                "variants": {"fast": {"limit": {"output": 1000}}},
                "extra": True,
            },
            "work": {"name": "Work"},
            "direct": {
                "name": "Direct",
                "limit": {"context": 300000, "input": 300000, "output": 50000},
            },
            "helper": {
                "name": "Helper",
                "limit": {"context": 200000, "input": 150000, "output": 24000},
                "variants": {"low": {"reasoning": False}},
            },
        }
    return {
        "providers": {
            "local-gateway": {
                "name": "Local",
                "options": {"baseURL": "http://localhost"},
                "models": models,
            },
            "other": {"models": {"x": {"limit": {"context": 1, "output": 1}}}},
        },
        "model": "local-gateway/Auto",
        "compaction": compaction
        if compaction is not None
        else {"auto": False, "buffer": "10%", "keep": {"tokens": 2000}, "prune": True},
        "unrelated": {"a": 1},
    }


MAIN_LIMITS = {
    "Auto": [
        {"context": 256000, "input": 200000, "output": 32000},
        {"context": 256000, "input": 210000, "output": 64000},
    ],
    "work": [{"context": 256000, "input": 256000, "output": 64000}],
    "direct": [{"context": 300000, "output": 100000}],
    "helper": [{"context": 256000, "input": 160000, "output": 48000}],
}


class ContextBudgetTests(unittest.TestCase):
    def test_apply_auto_mock_config_preserves_unrelated(self):
        original = make_config()
        before = copy.deepcopy(original)
        out = apply(original, MAIN_LIMITS)
        self.assertEqual(original, before)
        self.assertEqual(out["providers"]["other"], before["providers"]["other"])
        self.assertEqual(out["unrelated"], before["unrelated"])
        self.assertEqual(out["model"], before["model"])
        auto = out["providers"]["local-gateway"]["models"]["Auto"]
        self.assertEqual(
            auto["limit"], {"context": 256000, "input": 200000, "output": 32000}
        )
        self.assertEqual(
            auto["variants"],
            before["providers"]["local-gateway"]["models"]["Auto"]["variants"],
        )
        self.assertTrue(auto["extra"])
        self.assertEqual(out["compaction"]["keep"], {"tokens": 2000})
        self.assertTrue(out["compaction"]["prune"])
        self.assertTrue(out["compaction"]["auto"])
        self.assertEqual(out["compaction"]["buffer"], "40%")

    def test_work_alias_and_direct_missing_input(self):
        out = apply(make_config(), MAIN_LIMITS)
        models = out["providers"]["local-gateway"]["models"]
        self.assertEqual(
            models["work"]["limit"],
            {"context": 256000, "input": 256000, "output": 32000},
        )
        self.assertEqual(
            models["direct"]["limit"],
            {"context": 256000, "input": 256000, "output": 32000},
        )

    def test_helper_preserves_stricter_limit_and_variants(self):
        before = make_config()
        out = apply(before, MAIN_LIMITS)
        helper = out["providers"]["local-gateway"]["models"]["helper"]
        self.assertEqual(
            helper["limit"], {"context": 200000, "input": 150000, "output": 24000}
        )
        self.assertEqual(
            helper["variants"],
            before["providers"]["local-gateway"]["models"]["helper"]["variants"],
        )

    def test_fallback_128k_lowers_limits_and_uses_40_percent(self):
        cfg = make_config(models={"Auto": {"name": "Auto"}})
        limits = {
            "Auto": [
                {"context": 256000, "input": 256000, "output": 64000},
                {"context": 128000, "input": 128000, "output": 32000},
            ]
        }
        out = apply(cfg, limits)
        auto = out["providers"]["local-gateway"]["models"]["Auto"]
        self.assertEqual(
            auto["limit"], {"context": 128000, "input": 128000, "output": 32000}
        )
        self.assertEqual(out["compaction"]["buffer"], "40%")

    def test_default_buffer_is_30_percent_without_small_input(self):
        cfg = make_config(models={"Auto": {"name": "Auto"}})
        limits = {"Auto": [{"context": 256000, "input": 180000, "output": 32000}]}
        out = apply(cfg, limits)
        self.assertEqual(out["compaction"]["buffer"], "30%")

    def test_idempotency_and_no_mutation(self):
        cfg = make_config()
        snapshot = copy.deepcopy(cfg)
        once = apply(cfg, MAIN_LIMITS)
        self.assertEqual(cfg, snapshot)
        twice = apply(once, MAIN_LIMITS)
        self.assertEqual(once, twice)
        self.assertIsNot(once, cfg)
        self.assertIsNot(once["providers"], cfg["providers"])

    def test_missing_alias_fails(self):
        limits = copy.deepcopy(MAIN_LIMITS)
        del limits["helper"]
        with self.assertRaises(ValueError):
            apply(make_config(), limits)

    def test_malformed_limits_fail(self):
        cfg = make_config(models={"Auto": {"name": "Auto"}})
        bad_values = [
            None,
            {},
            {"Auto": []},
            {"Auto": [None]},
            {"Auto": [{}]},
            {"Auto": [{"context": 100000, "output": 32000, "input": 0}]},
            {"Auto": [{"context": 0, "output": 32000}]},
            {"Auto": [{"context": -1, "output": 32000}]},
            {"Auto": [{"context": True, "output": 32000}]},
            {"Auto": [{"context": 100000.0, "output": 32000}]},
            {"Auto": [{"context": "100000", "output": 32000}]},
            {"Auto": [{"context": 100000}]},
            {"Auto": [{"context": 100000, "output": 0}]},
            {"Auto": [{"context": 100000, "output": True}]},
            {"Auto": [{"context": 100000, "output": 32000, "input": False}]},
        ]
        for limits in bad_values:
            with self.subTest(limits=limits):
                with self.assertRaises(ValueError):
                    apply(cfg, limits)

    def test_small_route_reserves_only_its_supported_output(self):
        cfg = make_config(models={"Auto": {}})
        limits = {"Auto": [{"context": 32000, "output": 4096}]}
        out = apply(cfg, limits)
        self.assertEqual(out["compaction"]["buffer"], "40%")
        self.assertEqual(
            out["providers"]["local-gateway"]["models"]["Auto"]["limit"]["output"], 4096
        )

    def test_too_small_route_fails_explicitly(self):
        cfg = make_config(models={"Auto": {"name": "Auto"}})
        limits = {"Auto": [{"context": 32000, "input": 32000, "output": 32000}]}
        with self.assertRaises(ValueError):
            apply(cfg, limits)


if __name__ == "__main__":
    unittest.main()
