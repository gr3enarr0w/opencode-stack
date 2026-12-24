"""Feedback regressions for user Claude route selection policy."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import claude_routes
import claude_sdk

SONNET = claude_sdk.MODELS["COMPLEX"]
OPUS = claude_sdk.MODELS["REASONING"]


class ClaudeRoutesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()
        self.root = self.home / ".config/rex"
        self.private = self.root / "gateway-private"
        self.private.mkdir(parents=True)
        self.routes = self.private / "claude-routes.json"
        env = patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        key_patch = patch.object(claude_sdk, "key_present", return_value=True)
        self.key_present = key_patch.start()
        self.addCleanup(key_patch.stop)

    def write_routes(self, document, mode=0o600):
        self.routes.write_text(json.dumps(document))
        self.routes.chmod(mode)

    def choose(self, alias, stage, tier=None, *, fallback=False, key=True):
        self.key_present.return_value = key
        return claude_routes.choose(alias, stage, tier, fallback=fallback)

    def test_config_path_is_under_isolated_home(self):
        self.assertEqual(claude_routes._config_path(), self.routes)

    def test_explicit_approved_models_select_immediately_and_skip_config(self):
        self.routes.write_text("{broken")
        for model in (SONNET, OPUS):
            for stage in claude_routes.STAGES:
                for fallback in (False, True):
                    self.assertEqual(
                        self.choose(model, stage, "NEW", fallback=fallback), model)

    def test_explicit_unknown_claude_names_reject_and_other_aliases_pass_through(self):
        self.write_routes({"stages": {stage: [OPUS] for stage in claude_routes.STAGES}})
        for name in ("claude-haiku-5-5", "claude-sonnet-4-5", "claude-", "claude-anything"):
            with self.subTest(name=name), self.assertRaises(ValueError) as raised:
                self.choose(name, "plan", fallback=True)
            self.assertNotIn(name, str(raised.exception))
        for alias in ("work", "other", "", "local-gateway/auto"):
            for stage in claude_routes.STAGES:
                for fallback in (False, True):
                    self.assertIsNone(self.choose(alias, stage, "COMPLEX", fallback=fallback))
        with self.assertRaises(ValueError):
            self.choose("auto", "deliver")

    def test_auto_without_override_has_no_sdk_primary(self):
        for alias in (None, "auto"):
            for stage in claude_routes.STAGES:
                self.assertIsNone(self.choose(alias, stage, "COMPLEX"))
                self.assertIsNone(self.choose(alias, stage, "COMPLEX", key=False))
        self.key_present.reset_mock()
        self.key_present.return_value = True
        self.assertIsNone(claude_routes.choose(None, "plan", fallback=False))
        self.assertIsNone(claude_routes.choose("auto", "review", fallback=False))
        self.key_present.assert_not_called()

    def test_auto_fallback_defaults_keep_consult_mapping_and_gate_other_stages(self):
        for tier, expected in (("COMPLEX", SONNET), ("REASONING", OPUS),
                               ("SIMPLE", None), (None, None), ("NEW", None)):
            for alias in (None, "auto"):
                self.assertEqual(
                    self.choose(alias, "consult", tier, fallback=True, key=False), expected)
        for stage, expected in (("plan", SONNET), ("review", OPUS), ("verify", OPUS)):
            self.assertEqual(self.choose("auto", stage, fallback=True, key=True), expected)
            self.assertIsNone(self.choose("auto", stage, fallback=True, key=False))
            self.assertIsNone(self.choose(None, stage, fallback=False, key=True))

    def test_stage_overrides_support_disable_fallback_and_explicit_primary(self):
        self.write_routes({"stages": {
            "plan": ["auto", OPUS],
            "consult": ["auto"],
            "review": [SONNET],
            "verify": ["auto", SONNET],
        }})
        self.assertIsNone(self.choose("auto", "plan", fallback=False, key=False))
        self.assertEqual(self.choose("auto", "plan", fallback=True, key=False), OPUS)
        self.assertIsNone(self.choose("auto", "consult", "COMPLEX", fallback=True))
        self.assertEqual(self.choose(None, "review", "COMPLEX", fallback=False, key=False), SONNET)
        self.assertEqual(self.choose("auto", "verify", fallback=True, key=False), SONNET)
        self.assertIsNone(self.choose("auto", "verify", fallback=False, key=True))

    def test_absent_stages_use_defaults_and_direct_stage_mapping_is_supported(self):
        self.write_routes({"plan": [SONNET]})
        self.assertEqual(self.choose("auto", "plan", fallback=False, key=False), SONNET)
        self.assertIsNone(self.choose("auto", "review", fallback=True, key=False))
        self.assertEqual(self.choose("auto", "review", fallback=True, key=True), OPUS)
        self.assertEqual(self.choose("auto", "consult", "REASONING", fallback=True), OPUS)

    def test_malformed_duplicate_and_unknown_config_values_reject_safely(self):
        sentinel = "SENTINEL_ROUTE_SECRET"
        cases = (
            "{not json " + sentinel,
            "[]",
            "null",
            json.dumps({"stages": []}),
            json.dumps({"stages": {}, "extra": []}),
            json.dumps({"stages": {"unknown": ["auto"]}}),
            json.dumps({"stages": {"plan": []}}),
            json.dumps({"stages": {"plan": ["auto", "auto"]}}),
            json.dumps({"stages": {"plan": [sentinel]}}),
            json.dumps({"stages": {"plan": ["claude-haiku-5-5"]}}),
            json.dumps({"stages": {"plan": [OPUS, "auto"]}}),
            json.dumps({"stages": {"plan": [SONNET, OPUS]}}),
            json.dumps({"stages": {"plan": ["auto", SONNET, OPUS]}}),
            json.dumps({"stages": {"plan": [1]}}),
            json.dumps({"stages": {"plan": [None]}}),
            '{"stages":{"plan":["auto"],"plan":["auto"]}}',
            '{"stages":{"plan":["auto"],"consult":NaN}}',
            json.dumps({"unknown": ["auto"]}),
        )
        for content in cases:
            self.routes.write_text(content)
            self.routes.chmod(0o600)
            with self.subTest(content=content), self.assertRaises(ValueError) as raised:
                self.choose("auto", "plan", fallback=True)
            text = str(raised.exception)
            self.assertIn("Claude routes configuration", text)
            self.assertNotIn(sentinel, text)
            self.assertNotIn("claude-haiku", text)
            self.assertNotIn("NaN", text)

    def test_unsafe_config_files_reject_without_leaking_values(self):
        self.routes.write_text(json.dumps({"plan": [SONNET]}))
        self.routes.chmod(0o644)
        with self.assertRaises(ValueError) as raised:
            self.choose("auto", "plan", fallback=True)
        self.assertNotIn(SONNET, str(raised.exception))
        self.routes.unlink()

        target = self.private / "target.json"
        target.write_text(json.dumps({"plan": ["SENTINEL_SYMLINK"]}))
        target.chmod(0o600)
        self.routes.symlink_to(target)
        with self.assertRaises(ValueError) as raised:
            self.choose("auto", "plan", fallback=True)
        self.assertNotIn("SENTINEL_SYMLINK", str(raised.exception))
        self.routes.unlink()
        target.unlink()

        self.routes.mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            self.choose("auto", "plan", fallback=True)
        self.routes.rmdir()

        self.assertIsNone(self.choose("auto", "plan", fallback=True, key=False))
        self.assertEqual(self.choose("auto", "plan", fallback=True, key=True), SONNET)


if __name__ == "__main__":
    unittest.main()
