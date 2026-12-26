import copy
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

import yaml

from provider_profiles import generate
from subscription_routes import filter_config


SCRIPT = Path(__file__).with_name("subscription_routes.py")
GENERATOR = Path(__file__).with_name("provider_profiles.py")
SECRET = "fixture-secret-do-not-print"


def fixture_config():
    route_params = {"model": "openai/personal", "api_base": "http://127.0.0.1:11434/v1",
                    "api_key": "os.environ/PROVIDER_KEY"}
    rows = [
        {"model_name": "personal-simple", "litellm_params": dict(route_params)},
        {"model_name": "personal-complex", "litellm_params": dict(route_params)},
        {"model_name": "personal-reasoning", "litellm_params": dict(route_params)},
        {"model_name": "backup", "litellm_params": dict(route_params)},
        {"model_name": "claude-haiku-5-5",
         "litellm_params": {"model": "anthropic/claude-haiku-5-5",
                            "api_base": "https://api.anthropic.com"}},
        {"model_name": "claude-sonnet-5-5",
         "litellm_params": {"model": "anthropic/claude-sonnet-5-5",
                            "api_base": "https://api.anthropic.com"}},
        {"model_name": "claude-opus-5-5",
         "litellm_params": {"model": "anthropic/claude-opus-5-5",
                            "api_base": "https://api.anthropic.com"}},
        {"model_name": "auto",
         "litellm_params": {
             "model": "auto_router/complexity_router",
             "complexity_router_default_model": "personal-simple",
             "complexity_router_config": {
                 "tiers": {"SIMPLE": ["personal-simple"], "MEDIUM": ["personal-complex"],
                           "COMPLEX": ["personal-complex"], "REASONING": ["personal-reasoning"]},
                 "classification_mode": "every_request",
             },
         },
         "model_info": {"mode": "chat"}},
    ]
    return {
        "model_list": rows,
        "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY",
                             "database_url": "os.environ/DATABASE_URL"},
        "litellm_settings": {"callbacks": ["fixture.callback"], "fixture_secret": SECRET},
        "router_settings": {
            "fallbacks": [
                {"personal-complex": ["claude-sonnet-5-5"]},
                {"personal-reasoning": ["claude-opus-5-5", "backup"]},
                {"backup": ["claude-haiku-5-5", "personal-simple"]},
                {"personal-simple": []},
                {"claude-sonnet-5-5": ["backup"]},
            ],
            "context_window_fallbacks": [
                {"personal-complex": ["claude-sonnet-5-5", "anthropic/claude-direct"]},
            ],
            "content_policy_fallbacks": [
                {"personal-complex": ["claude-opus-5-5"]},
            ],
            "model_group_alias": {"work": "auto"},
            "num_retries": 0,
        },
    }


def expected_filtered():
    return {
        "model_list": copy.deepcopy(fixture_config()["model_list"]),
        "general_settings": copy.deepcopy(fixture_config()["general_settings"]),
        "litellm_settings": copy.deepcopy(fixture_config()["litellm_settings"]),
        "router_settings": {
            "fallbacks": [
                {"personal-reasoning": ["backup"]},
                {"backup": ["personal-simple"]},
                {"personal-simple": []},
                {"claude-sonnet-5-5": ["backup"]},
            ],
            "context_window_fallbacks": [],
            "content_policy_fallbacks": [],
            "model_group_alias": {"work": "auto"},
            "num_retries": 0,
        },
    }


class SubscriptionRoutesUnitTests(unittest.TestCase):
    def test_filter_preserves_rows_auto_settings_and_other_fallbacks(self):
        config = fixture_config()
        original = copy.deepcopy(config)
        filtered = filter_config(config)
        self.assertEqual(config, original)
        self.assertEqual(filtered, expected_filtered())
        # The direct Claude rows stay registered for separate native use.
        names = [row["model_name"] for row in filtered["model_list"]]
        self.assertEqual(names, [row["model_name"] for row in original["model_list"]])
        self.assertNotIn("api_key", filtered["model_list"][4]["litellm_params"])
        # Auto settings and unrelated fields are byte-for-byte equivalent values.
        auto = next(row for row in filtered["model_list"] if row["model_name"] == "auto")
        original_auto = next(row for row in original["model_list"] if row["model_name"] == "auto")
        self.assertEqual(auto, original_auto)
        self.assertEqual(filtered["general_settings"], original["general_settings"])
        self.assertEqual(filtered["litellm_settings"], original["litellm_settings"])
        # Filtering again is idempotent.
        self.assertEqual(filter_config(filtered), filtered)
        self.assertEqual(filter_config(filter_config(filtered)), filtered)


class SubscriptionRoutesCLI(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "podman-models-native.yaml"
        self.source.write_text(yaml.safe_dump(fixture_config(), sort_keys=False), encoding="utf-8")
        self.input_bytes = self.source.read_bytes()

    def run_cli(self, *arguments, status=0):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *map(str, arguments)],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        return result

    def test_inspect_reports_safe_counts_and_native_guidance_without_writing(self):
        for command in (("inspect", self.source), (self.source, "--inspect"), (self.source,)):
            with self.subTest(command=command):
                result = self.run_cli(*command)
                self.assertIn("Registered direct anthropic/claude-* model rows kept: 3", result.stdout)
                self.assertIn("Fallback lists inspected: 3", result.stdout)
                self.assertIn("Fallback targets inspected: 9", result.stdout)
                self.assertIn("Subscription-only fallback targets removed: 6", result.stdout)
                self.assertIn("Newly empty fallback entries dropped: 3", result.stdout)
                self.assertIn("Remaining fallback targets: 3", result.stdout)
                self.assertIn("Policy change required: yes", result.stdout)
                self.assertIn("Idempotent filter: yes", result.stdout)
                self.assertIn("claude auth status", result.stdout)
                self.assertIn("claude auth login", result.stdout)
                self.assertIn("claude", result.stdout)
                self.assertEqual(self.source.read_bytes(), self.input_bytes)
                self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_filter_creates_new_private_file_and_is_idempotent(self):
        output = self.root / "filtered.yaml"
        result = self.run_cli("filter", self.source, output)
        self.assertIn("Subscription-only fallback targets removed: 6", result.stdout)
        self.assertIn("Newly empty fallback entries dropped: 3", result.stdout)
        self.assertEqual(self.source.read_bytes(), self.input_bytes)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        parsed = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(parsed, expected_filtered())
        self.assertEqual(len(parsed["model_list"]), 8)
        for field_name in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks"):
            self.assertNotIn("anthropic/claude-direct", str(parsed["router_settings"][field_name]))

        second = self.root / "filtered-again.yaml"
        result = self.run_cli("--input", output, "--output", second)
        self.assertIn("Subscription-only fallback targets removed: 0", result.stdout)
        self.assertIn("Newly empty fallback entries dropped: 0", result.stdout)
        self.assertIn("Policy change required: no", result.stdout)
        self.assertEqual(stat.S_IMODE(second.stat().st_mode), 0o600)
        self.assertEqual(second.read_bytes(), output.read_bytes())

    def test_filter_accepts_positional_output_and_input_flag(self):
        output = self.root / "positional.yaml"
        self.run_cli(self.source, "--output", output)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        self.assertEqual(yaml.safe_load(output.read_text()), expected_filtered())
        output2 = self.root / "flag.yaml"
        self.run_cli("--input", self.source, "--output", output2)
        self.assertEqual(output2.read_bytes(), output.read_bytes())

    def test_rejects_existing_output_and_in_place_paths_without_changes(self):
        existing = self.root / "existing.yaml"
        existing.write_text("keep me", encoding="utf-8")
        result = self.run_cli("filter", self.source, existing, status=1)
        self.assertIn("Output already exists", result.stderr)
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep me")
        self.assertEqual(self.source.read_bytes(), self.input_bytes)

        result = self.run_cli("filter", self.source, self.source, status=1)
        self.assertIn("separate new file", result.stderr)
        self.assertEqual(self.source.read_bytes(), self.input_bytes)

        alias = self.root / "source-alias.yaml"
        alias.symlink_to(self.source)
        result = self.run_cli("filter", self.source, alias, status=1)
        self.assertIn("separate new file", result.stderr)
        self.assertEqual(self.source.read_bytes(), self.input_bytes)

    def test_rejects_malformed_yaml_and_invalid_fallback_shapes_without_writing(self):
        cases = {
            "duplicate.yaml": "model_list: []\nmodel_list: []\n",
            "list.yaml": "- not\n- a\n- mapping\n",
            "missing-models.yaml": "general_settings: {}\n",
            "bad-fallback.yaml": yaml.safe_dump({
                "model_list": [{"model_name": "primary",
                                "litellm_params": {"model": "anthropic/claude-sonnet-5-5"}}],
                "router_settings": {"fallbacks": [{"primary": "not-a-list"}]},
            }),
            "secret-syntax.yaml": "model_list: [unterminated-secret-" + SECRET + "\n",
        }
        for name, content in cases.items():
            with self.subTest(name=name):
                source = self.root / name
                source.write_text(content, encoding="utf-8")
                output = self.root / ("out-" + name)
                result = self.run_cli("filter", source, output, status=1)
                self.assertTrue(result.stderr.strip())
                self.assertNotIn(SECRET, result.stdout + result.stderr)
                self.assertFalse(output.exists())

    def test_rejects_ambiguous_arguments(self):
        output = self.root / "out.yaml"
        self.run_cli("inspect", self.source, "--output", output, status=2)
        self.run_cli("filter", self.source, status=2)
        self.assertFalse(output.exists())
        self.run_cli("--output", output, status=2)
        self.assertFalse(output.exists())

    def test_cannot_replace_existing_symlink_output(self):
        victim = self.root / "victim.yaml"
        victim.write_text("unchanged", encoding="utf-8")
        output = self.root / "symlink.yaml"
        output.symlink_to(victim)
        result = self.run_cli("filter", self.source, output, status=1)
        self.assertIn("Output already exists", result.stderr)
        self.assertEqual(victim.read_text(encoding="utf-8"), "unchanged")
        self.assertEqual(self.source.read_bytes(), self.input_bytes)


class ProviderProfilesSubscriptionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.profiles = [
            {"id": "local", "connected": True, "operator": "local", "account": "personal",
             "endpoint": "http://127.0.0.1:11434/v1"},
            {"id": "claude", "connected": True, "operator": "anthropic", "account": "personal",
             "endpoint": "https://api.anthropic.com/v1", "paid": False},
        ]
        self.routes = [
            {"alias": "primary", "profile": "local", "model": "openai/primary",
             "fallbacks": ["backup", "claude-sonnet", "claude-opus"]},
            {"alias": "backup", "profile": "local", "model": "openai/backup"},
            {"alias": "claude-sonnet", "profile": "claude", "model": "anthropic/claude-sonnet-5-5"},
            {"alias": "claude-opus", "profile": "claude", "model": "anthropic/claude-opus-5-5"},
        ]
        self.helpers = {"text": ["primary", "claude-sonnet"]}

    def targets(self, gateway):
        values = []
        for field, entries in gateway["router_settings"].items():
            if field == "fallbacks" or field.endswith("_fallbacks"):
                for entry in entries:
                    values.extend((source, target) for source, targets in entry.items() for target in targets)
        return values

    def test_policy_filters_regenerated_fallbacks_but_keeps_direct_rows(self):
        default, default_client = generate(self.profiles, self.routes, self.helpers, environ={},
                                           allow_paid=False)
        self.assertIn(("primary", "claude-sonnet"), self.targets(default))
        filtered, client = generate(self.profiles, self.routes, self.helpers, environ={},
                                    allow_paid=False, subscription_only=True)
        self.assertIn(("primary", "backup"), self.targets(filtered))
        self.assertTrue(all(not target.startswith("claude-") for _, target in self.targets(filtered)))
        rows = {row["model_name"]: row for row in filtered["model_list"]}
        self.assertEqual(rows["claude-sonnet"]["litellm_params"]["model"], "anthropic/claude-sonnet-5-5")
        self.assertEqual(rows["claude-opus"]["litellm_params"]["model"], "anthropic/claude-opus-5-5")
        self.assertNotIn("api_key", rows["claude-sonnet"]["litellm_params"])
        self.assertIn("auto", rows)
        self.assertEqual(client["model"], "local-gateway/auto")
        self.assertEqual(default_client["model"], "local-gateway/auto")

    def test_subscription_only_skips_preflight_for_removed_subscription_edges(self):
        routes = [
            {"alias": "primary", "profile": "local", "model": "openai/primary",
             "name": "Primary display", "effort": "high",
             "capabilities": {"image": True, "tools": True},
             "fallbacks": ["claude-sonnet", "backup"]},
            {"alias": "backup", "profile": "local", "model": "openai/backup",
             "capabilities": {"image": True, "tools": True}},
            {"alias": "claude-sonnet", "profile": "claude", "model": "anthropic/claude-sonnet-5-5",
             "capabilities": {"image": False, "tools": False},
             "fallbacks": ["primary"]},
        ]
        helpers = {"image": ["primary", "claude-sonnet"]}
        with self.assertRaisesRegex(ValueError, "fallback claude-sonnet lacks image capability"):
            generate(self.profiles, routes, helpers, environ={}, allow_paid=False)
        gateway, client = generate(self.profiles, routes, helpers, environ={},
                                   allow_paid=False, subscription_only=True)
        fallbacks = gateway["router_settings"]["fallbacks"]
        self.assertIn({"primary": ["backup"]}, fallbacks)
        self.assertIn({"claude-sonnet": ["primary"]}, fallbacks)
        self.assertFalse(any("image-helper" in entry for entry in fallbacks))
        self.assertTrue(all(not target.startswith("claude-") for _, target in self.targets(gateway)))
        rows = {row["model_name"]: row for row in gateway["model_list"]}
        self.assertEqual(rows["claude-sonnet"]["litellm_params"]["model"], "anthropic/claude-sonnet-5-5")
        self.assertNotIn("api_key", rows["claude-sonnet"]["litellm_params"])
        self.assertEqual(rows["primary"]["litellm_params"]["reasoning_effort"], "high")
        self.assertEqual(client["providers"]["local-gateway"]["models"]["primary"]["name"],
                         "Primary display")

    def test_subscription_only_rejects_auto_routing_to_subscription_rows(self):
        fixed = [
            {"alias": "claude-sonnet", "profile": "claude", "model": "anthropic/claude-sonnet-5-5"},
            {"alias": "backup", "profile": "local", "model": "openai/backup"},
        ]
        with self.assertRaisesRegex(
                ValueError, r"subscription-only Auto cannot use anthropic/claude-\* route work"):
            generate(self.profiles, fixed, environ={}, allow_paid=False, subscription_only=True)
        dynamic = [
            {"alias": "backup", "profile": "local", "model": "openai/backup"},
            {"alias": "claude-sonnet", "profile": "claude", "model": "anthropic/claude-sonnet-5-5"},
            {"alias": "classifier", "profile": "local",
             "model": "strands_decider/strands-decider:2b-nvfp4"},
        ]
        routing = {
            "classifier": "classifier",
            "default": "backup",
            "tiers": {"SIMPLE": ["backup"], "MEDIUM": ["backup"],
                      "COMPLEX": ["backup"], "REASONING": ["claude-sonnet"]},
        }
        with self.assertRaisesRegex(
                ValueError,
                r"subscription-only Auto cannot use anthropic/claude-\* route claude-sonnet"):
            generate(self.profiles, dynamic, environ={}, allow_paid=False,
                     routing=routing, subscription_only=True)

    def test_invalid_boolean_policy_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "subscription_only must be a boolean"):
            generate(self.profiles, self.routes, environ={}, allow_paid=False, subscription_only="yes")

    def test_cli_offers_explicit_subscription_only_policy(self):
        base = {
            "profiles": self.profiles,
            "routes": self.routes,
            "helpers": self.helpers,
        }
        variants = (
            ("flag", base, ["--subscription-only"]),
            ("field", {**base, "subscription_only": True}, []),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, payload, extra in variants:
                with self.subTest(name=name):
                    source = root / (name + ".json")
                    source.write_text(json.dumps(payload), encoding="utf-8")
                    output = root / name
                    result = subprocess.run(
                        [sys.executable, "-B", str(GENERATOR), str(source), str(output),
                         "--no-paid", *extra],
                        capture_output=True, text=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    gateway = json.loads((output / "litellm.json").read_text())
                    self.assertTrue(all(not target.startswith("claude-")
                                        for _, target in self.targets(gateway)))
                    models = {row["model_name"] for row in gateway["model_list"]}
                    self.assertIn("claude-sonnet", models)
                    self.assertIn("claude-opus", models)

            bad_source = root / "bad.json"
            bad_source.write_text(json.dumps({**base, "subscription_only": "yes"}), encoding="utf-8")
            output = root / "bad"
            result = subprocess.run(
                [sys.executable, "-B", str(GENERATOR), str(bad_source), str(output), "--no-paid"],
                capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
