import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("migrate_profile.py")


class ProfileMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.target = self.home / ".config/opencode/opencode.json"
        self.state = self.target.parent / ".opencode-stack-migration.json"
        self.profile = self.home / "generated.json"
        self.profile.write_text(
            json.dumps(
                {
                    "model": "local-gateway/auto",
                    "providers": {
                        "local-gateway": {
                            "models": {
                                "auto": {
                                    "name": "Auto",
                                    "variants": [
                                        {"id": "low", "body": {"reasoning_effort": "low"}},
                                        {"id": "high", "body": {"reasoning_effort": "high"}},
                                    ],
                                },
                                "work": {
                                    "name": "Work",
                                    "variants": [
                                        {"id": "low", "body": {"reasoning_effort": "low"}},
                                        {"id": "high", "body": {"reasoning_effort": "high"}},
                                    ],
                                },
                            },
                            "settings": {
                                "baseURL": "http://127.0.0.1:4412/v1",
                                "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
                            },
                        }
                    },
                }
            )
        )

    def run_tool(self, action, expected=0):
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                action,
                "--home",
                str(self.home),
                "--profile",
                str(self.profile),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        return result

    def write_generated_profile(self):
        defaults = json.loads(self.profile.read_text())
        models = defaults["providers"]["local-gateway"]["models"]
        models["sol"] = {"name": "Sol"}
        models["adviser"] = {"name": "Adviser"}
        defaults["default_agent"] = "orchestrator"
        defaults["plugins"] = [{
            "package": "./plugins/local-routing",
            "options": {
                "routingSignals": True,
                "leadModel": "local-gateway/sol",
                "adviserModel": "local-gateway/adviser",
            },
        }]
        defaults["agents"] = {
            "orchestrator": {
                "mode": "primary",
                "model": "local-gateway/sol",
                "system": "Lead coordinates.",
            },
            "general": {"mode": "subagent", "model": "local-gateway/auto"},
            "explore": {"mode": "subagent", "model": "local-gateway/auto"},
        }
        self.profile.write_text(json.dumps(defaults))
        return defaults

    def test_inaccessible_gateway_never_changes_profile(self):
        self.target.parent.mkdir(parents=True)
        for existing in (
            {"enabled_providers": ["other"]},
            {"enabled_providers": []},
            {"enabled_providers": "local-gateway"},
            {"disabled_providers": ["local-gateway"]},
            {"disabled_providers": None},
            {"providers": {"local-gateway": {"models": {"auto": None}}}},
            {"providers": {"local-gateway": {"models": {"work": False}}}},
            {"providers": {"local-gateway": {"models": {"auto": {"name": None}}}}},
            {"providers": {"local-gateway": {"models": {"work": {"name": False}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {"capabilities": None}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {"capabilities": {"tools": "no"}}}}}},
            {"providers": {"local-gateway": {"models": {"work": {"capabilities": {"input": [None]}}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {"variants": None}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {"variants": "low"}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {"variants": [None]}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {"variants": [{"id": "low"}]}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {"variants": [{"id": "low", "body": []}]}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {"variants": [{"id": "low", "body": {}}]}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {
                "variants": [{"id": "low", "body": {}, "extra": True}]}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {
                "variants": [{"id": "turbo", "body": {}}]}}}}},
            {"providers": {"local-gateway": {"models": {"auto": {
                "variants": [{"id": "low", "body": {}}, {"id": "low", "body": {}}]}}}}},
            {"providers": {"local-gateway": {"models": {"work": {"variants": [{"id": "huge", "body": {}}]}}}}},
        ):
            original = json.dumps(existing)
            self.target.write_text(original)
            for action in ("preview", "apply"):
                with self.subTest(action=action, existing=existing):
                    self.run_tool(action, 1)
                    self.assertEqual(self.target.read_text(), original)
                    self.assertFalse(self.state.exists())

    def test_direct_model_variants_are_validated(self):
        self.target.parent.mkdir(parents=True)
        for variants in (
            None,
            "low",
            [None],
            [{"id": "low"}],
            [{"id": "low", "body": []}],
            [{"id": "low", "body": {}}],
            [{"id": "turbo", "body": {"reasoning_effort": "low"}}],
            [{"id": "low", "body": {"reasoning_effort": "high"}}],
            [{"id": "low", "body": {"apiKey": "skip"}}],
            [{"id": "low", "body": {"reasoning_effort": "low"}},
             {"id": "low", "body": {"reasoning_effort": "low"}}],
        ):
            existing = {"providers": {"local-gateway": {"models": {
                "auto": {"name": "Auto"},
                "work": {"name": "Work"},
                "light": {"name": "Light", "variants": variants},
            }}}}
            original = json.dumps(existing)
            self.target.write_text(original)
            for action in ("preview", "apply"):
                with self.subTest(action=action, variants=variants):
                    result = self.run_tool(action, 1)
                    self.assertIn("variants", result.stderr)
                    self.assertEqual(self.target.read_text(), original)
                    self.assertFalse(self.state.exists())

    def test_generated_profile_direct_model_variants_are_validated(self):
        for variants in (
            [{"id": "turbo", "body": {"reasoning_effort": "low"}}],
            [{"id": "low", "body": {"reasoning_effort": "high"}}],
            [{"id": "low", "body": {"baseURL": "https://invalid.example"}}],
        ):
            defaults = json.loads(self.profile.read_text())
            defaults["providers"]["local-gateway"]["models"]["light"] = {
                "name": "Light",
                "variants": variants,
            }
            self.profile.write_text(json.dumps(defaults))
            for action in ("preview", "apply"):
                with self.subTest(action=action, variants=variants):
                    result = self.run_tool(action, 1)
                    self.assertIn("variants", result.stderr)
                    self.assertFalse(self.target.exists())
                    self.assertFalse(self.state.exists())

    def test_preserved_variants_must_match_generated_support(self):
        self.target.parent.mkdir(parents=True)
        for alias in ("auto", "work"):
            existing = {"providers": {"local-gateway": {"models": {
                "auto": {"name": "Auto"},
                "work": {"name": "Work"},
                alias: {
                    "name": alias.title(),
                    "variants": [{"id": "none", "body": {"reasoning_effort": "none"}}],
                },
            }}}}
            original = json.dumps(existing)
            self.target.write_text(original)
            for action in ("preview", "apply"):
                with self.subTest(action=action, alias=alias):
                    result = self.run_tool(action, 1)
                    self.assertIn("variants", result.stderr)
                    self.assertEqual(self.target.read_text(), original)
                    self.assertFalse(self.state.exists())
        defaults = json.loads(self.profile.read_text())
        for alias in ("auto", "work"):
            defaults["providers"]["local-gateway"]["models"][alias].pop("variants")
        self.profile.write_text(json.dumps(defaults))
        existing = {"providers": {"local-gateway": {"models": {
            "auto": {"name": "Auto", "variants": [
                {"id": "low", "body": {"reasoning_effort": "low"}}]},
            "work": {"name": "Work"},
        }}}}
        original = json.dumps(existing)
        self.target.write_text(original)
        for action in ("preview", "apply"):
            with self.subTest(action=action, generated_without_variants=True):
                result = self.run_tool(action, 1)
                self.assertIn("variants", result.stderr)
                self.assertEqual(self.target.read_text(), original)
                self.assertFalse(self.state.exists())

    def test_extra_existing_model_variants_are_preserved_and_validated(self):
        self.target.parent.mkdir(parents=True)
        original = {
            "providers": {"local-gateway": {"models": {
                "auto": {"name": "Auto"},
                "work": {"name": "Work"},
                "custom": {
                    "name": "Custom",
                    "variants": [{"id": "low", "body": {"reasoning_effort": "low"}}],
                },
            }}}
        }
        self.target.write_text(json.dumps(original))
        self.run_tool("apply")
        result = json.loads(self.target.read_text())
        models = result["providers"]["local-gateway"]["models"]
        self.assertEqual(models["custom"]["variants"], original["providers"]["local-gateway"]["models"]["custom"]["variants"])
        self.assertEqual([v["id"] for v in models["auto"]["variants"]], ["low", "high"])
        self.run_tool("rollback")
        self.assertEqual(json.loads(self.target.read_text()), original)

    def test_toggle_variants_are_validated_and_preserved(self):
        disabled = {
            "thinking": {"type": "disabled"},
            "allowed_openai_params": ["thinking"],
        }
        enabled = {
            "thinking": {"type": "enabled"},
            "allowed_openai_params": ["thinking"],
        }
        defaults = json.loads(self.profile.read_text())
        for alias in ("auto", "work"):
            defaults["providers"]["local-gateway"]["models"][alias]["variants"] = [
                {"id": "off", "body": disabled},
                {"id": "on", "body": enabled},
                {"id": "none", "body": disabled},
            ]
        self.profile.write_text(json.dumps(defaults))
        self.target.parent.mkdir(parents=True)
        existing = [{"id": "on", "body": enabled}]
        original = {
            "providers": {"local-gateway": {"models": {
                "auto": {"name": "Auto", "variants": existing},
                "work": {"name": "Work"},
            }}}
        }
        self.target.write_text(json.dumps(original))
        self.run_tool("apply")
        models = json.loads(self.target.read_text())["providers"]["local-gateway"]["models"]
        self.assertEqual(models["auto"]["variants"], existing)
        self.assertEqual([v["id"] for v in models["work"]["variants"]], ["off", "on", "none"])
        self.run_tool("rollback")
        self.assertEqual(json.loads(self.target.read_text()), original)

    def test_go_effort_variants_with_scoped_allowlist_are_validated(self):
        allow = {'reasoning_effort': 'low',
                 'allowed_openai_params': ['reasoning_effort']}
        defaults = json.loads(self.profile.read_text())
        for alias in ("auto", "work"):
            defaults["providers"]["local-gateway"]["models"][alias]["variants"] = [
                {"id": "low", "body": allow},
            ]
        self.profile.write_text(json.dumps(defaults))
        self.target.parent.mkdir(parents=True)
        self.run_tool("apply")
        models = json.loads(self.target.read_text())["providers"]["local-gateway"]["models"]
        self.assertEqual(models["auto"]["variants"], [{"id": "low", "body": allow}])
        self.run_tool("rollback")

        for bad in (
            {'reasoning_effort': 'low', 'allowed_openai_params': ['thinking']},
            {'reasoning_effort': 'low', 'allowed_openai_params': ['reasoning_effort', 'x']},
            {'reasoning_effort': 'low', 'allowed_openai_params': 'reasoning_effort'},
        ):
            defaults["providers"]["local-gateway"]["models"]["auto"]["variants"] = [
                {"id": "low", "body": bad},
            ]
            self.profile.write_text(json.dumps(defaults))
            with self.subTest(bad=bad):
                result = self.run_tool("apply", 1)
                self.assertIn("variants", result.stderr)

    def test_preserves_compatible_provider_lists_and_model_customizations(self):
        self.target.parent.mkdir(parents=True)
        original = {
            "enabled_providers": ["other", "local-gateway"],
            "disabled_providers": ["third"],
            "providers": {"local-gateway": {"models": {"auto": {"name": "Personal"}}}},
        }
        self.target.write_text(json.dumps(original))
        self.run_tool("apply")
        result = json.loads(self.target.read_text())
        self.assertEqual(result["enabled_providers"], original["enabled_providers"])
        self.assertEqual(result["disabled_providers"], original["disabled_providers"])
        self.assertEqual(result["providers"]["local-gateway"]["models"]["auto"]["name"], "Personal")
        self.assertEqual(
            [variant["id"] for variant in result["providers"]["local-gateway"]["models"]["auto"]["variants"]],
            ["low", "high"],
        )
        self.run_tool("rollback")
        self.assertEqual(json.loads(self.target.read_text()), original)

    def test_supported_variants_preserve_existing_and_rollback(self):
        self.target.parent.mkdir(parents=True)
        existing = [{"id": "high", "body": {"reasoning_effort": "high"}}]
        original = {
            "providers": {
                "local-gateway": {
                    "models": {
                        "auto": {"name": "Personal", "variants": existing},
                        "work": {"name": "Work"},
                    }
                }
            }
        }
        self.target.write_text(json.dumps(original))
        self.run_tool("apply")
        models = json.loads(self.target.read_text())["providers"]["local-gateway"]["models"]
        self.assertEqual(models["auto"]["variants"], existing)
        self.assertEqual([variant["id"] for variant in models["work"]["variants"]], ["low", "high"])
        self.run_tool("apply")
        self.run_tool("rollback")
        self.assertEqual(json.loads(self.target.read_text()), original)

    def test_fresh_preview_apply_rollback(self):
        preview = self.run_tool("preview").stdout
        self.assertIn("Add model", preview)
        self.assertFalse(self.target.parent.exists())
        self.run_tool("apply")
        applied = json.loads(self.target.read_text())
        self.assertEqual(applied["model"], "local-gateway/auto")
        for alias in ("auto", "work"):
            self.assertEqual(
                [variant["id"] for variant in applied["providers"]["local-gateway"]["models"][alias]["variants"]],
                ["low", "high"],
            )
        self.run_tool("apply")
        self.run_tool("rollback")
        self.assertFalse(self.target.exists())
        self.run_tool("apply")

    def test_refuses_incompatible_permissions_and_malformed_providers(self):
        from provider_profiles import generate

        _, client = generate(
            [
                dict(
                    id="local",
                    operator="local",
                    account="test",
                    connected=True,
                    endpoint="http://127.0.0.1:1234/v1",
                )
            ],
            [dict(alias="chat", profile="local", model="openai/chat")],
            connectors=[dict(name="docs", url="https://example.org/mcp", tools=["read"])],
        )
        self.profile.write_text(json.dumps(client))
        self.target.parent.mkdir(parents=True)
        for existing in (
            {"permissions": [{"action": "*", "resource": "*", "effect": "allow"}]},
            {"providers": None},
            {"providers": {"local-gateway": {"settings": None}}},
        ):
            original = json.dumps(existing)
            self.target.write_text(original)
            self.run_tool("apply", 1)
            self.assertFalse(self.state.exists())
            self.assertEqual(self.target.read_text(), original)
        self.target.write_text("{}")
        self.run_tool("apply")
        self.assertEqual(json.loads(self.target.read_text())["permissions"], client["permissions"])

    def test_wrong_endpoint_and_new_profile_are_rejected(self):
        self.target.parent.mkdir(parents=True)
        original = b'{"providers":{"local-gateway":{"settings":{"baseURL":"https://example.org"}}}}'
        self.target.write_bytes(original)
        self.run_tool("apply", 1)
        self.assertEqual(self.target.read_bytes(), original)
        self.assertFalse(self.state.exists())
        self.target.unlink()
        self.run_tool("apply")
        self.profile.write_text("{}")
        self.run_tool("apply", 1)
        self.run_tool("rollback")

    def test_existing_drift_and_interrupted_recovery(self):
        self.target.parent.mkdir(parents=True, exist_ok=True)
        original = b'{"model":"mine", "custom":{"memory":"keep"}}\n'
        self.target.write_bytes(original)
        self.run_tool("apply")
        self.assertEqual(json.loads(self.target.read_text())["model"], "mine")
        self.assertEqual(json.loads(self.target.read_text())["custom"]["memory"], "keep")
        self.target.write_text("{}")
        self.run_tool("rollback", 1)
        self.assertTrue(self.state.exists())
        self.target.write_bytes(original)  # interruption before profile replacement
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)
        self.assertFalse(self.state.exists())

    def test_inconsistent_backup_blocks_reapply_and_rollback(self):
        self.target.parent.mkdir(parents=True)
        original = b'{ "model": "mine" }\n'
        self.target.write_bytes(original)
        self.run_tool("apply")
        installed = self.target.read_bytes()
        valid = self.state.read_bytes()
        record = json.loads(valid)
        for changes in ({"existed": False}, {"before": record["before"] + "!"}, {"before": "W10="},
                        {"profile": "invalid"}, {"extra": True}):
            damaged = json.dumps(dict(record, **changes)).encode()
            self.state.write_bytes(damaged)
            for action in ("apply", "rollback"):
                with self.subTest(action=action, changes=changes):
                    self.run_tool(action, 1)
                    self.assertEqual(self.target.read_bytes(), installed)
                    self.assertEqual(self.state.read_bytes(), damaged)
        self.state.write_bytes(valid)
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)

    def test_untrusted_files_do_not_allow_rollback(self):
        self.run_tool("apply")
        installed = self.target.read_bytes()
        backup = self.state.read_bytes()
        for path in (self.target, self.state):
            path.chmod(0o620)
            self.run_tool("rollback", 1)
            path.chmod(0o600)
            link = self.home / "alias"
            link.hardlink_to(path)
            self.run_tool("rollback", 1)
            link.unlink()
            self.assertEqual(self.target.read_bytes(), installed)
            self.assertEqual(self.state.read_bytes(), backup)
        self.run_tool("rollback")
        self.assertFalse(self.target.exists())

    def test_existing_budget_conflicts_are_reported_and_preserved(self):
        defaults = json.loads(self.profile.read_text())
        defaults["compaction"] = {"auto": True, "buffer": "30%"}
        limits = {"context": 256000, "input": 256000, "output": 32000}
        for alias in ("auto", "work"):
            defaults["providers"]["local-gateway"]["models"][alias]["limit"] = dict(limits)
        self.profile.write_text(json.dumps(defaults))
        self.target.parent.mkdir(parents=True)
        existing = {
            "custom": {"keep": True},
            "compaction": {"auto": False, "buffer": "20%", "keep": {"tokens": 1234}},
            "providers": {"local-gateway": {"models": {
                "auto": {"name": "Personal", "limit": {"context": 999999}},
                "work": {"name": "Work"},
            }}},
        }
        original = json.dumps(existing).encode()
        self.target.write_bytes(original)
        for action in ("preview", "apply"):
            result = self.run_tool(action)
            for path in ("compaction.auto", "compaction.buffer",
                         "providers.local-gateway.models.auto.limit.context"):
                self.assertIn(f"Conflict retained: {path}", result.stdout)
            self.assertIn("999999", result.stdout)
            if action == "preview":
                self.assertEqual(self.target.read_bytes(), original)
        migrated = json.loads(self.target.read_text())
        self.assertEqual(migrated["custom"], {"keep": True})
        self.assertIs(migrated["compaction"]["auto"], False)
        self.assertEqual(migrated["compaction"]["buffer"], "20%")
        self.assertEqual(migrated["compaction"]["keep"], {"tokens": 1234})
        self.assertEqual(migrated["providers"]["local-gateway"]["models"]["auto"]["name"], "Personal")
        self.assertEqual(
            migrated["providers"]["local-gateway"]["models"]["auto"]["limit"],
            {"context": 999999, "input": 256000, "output": 32000},
        )
        self.assertEqual(
            migrated["providers"]["local-gateway"]["models"]["work"]["limit"],
            {"context": 256000, "input": 256000, "output": 32000},
        )
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)

    def test_orchestrator_default_upgrade_preserves_explicit_agent_choices(self):
        from provider_profiles import ORCHESTRATOR_DECISION_GUIDANCE, generate

        _, client = generate(
            [dict(id="local", operator="local", account="test", connected=True,
                  endpoint="http://127.0.0.1:1234/v1")],
            [dict(alias="chat", profile="local", model="openai/chat")],
            allow_paid=False,
        )
        self.assertEqual(client["default_agent"], "orchestrator")
        self.profile.write_text(json.dumps(client))
        self.target.parent.mkdir(parents=True)
        cases = (
            ("old profile without default", {
                "model": "local-gateway/other",
                "agents": {
                    "free-repo-reader": {"mode": "subagent", "model": "custom/model"},
                },
            }),
            ("explicit default and orchestrator override", {
                "default_agent": "build",
                "model": "local-gateway/other",
                "agents": {
                    "orchestrator": {
                        "model": "local-gateway/other",
                        "system": "custom system",
                    },
                    "free-repo-reader": {"mode": "subagent", "model": "custom/model"},
                },
            }),
        )
        for label, existing in cases:
            with self.subTest(case=label):
                original = json.dumps(existing).encode()
                self.target.write_bytes(original)
                self.run_tool("apply")
                migrated = json.loads(self.target.read_text())
                self.assertEqual(migrated["model"], "local-gateway/other")
                self.assertEqual(migrated["agents"]["free-repo-reader"],
                                 existing["agents"]["free-repo-reader"])
                self.assertEqual(migrated["agents"]["orchestrator"]["mode"], "primary")
                if "default_agent" in existing:
                    self.assertEqual(migrated["default_agent"], "build")
                    self.assertEqual(migrated["agents"]["orchestrator"]["model"],
                                     "local-gateway/other")
                    self.assertEqual(migrated["agents"]["orchestrator"]["system"], "custom system")
                else:
                    self.assertEqual(migrated["default_agent"], "orchestrator")
                    expected_orchestrator = dict(client["agents"]["orchestrator"])
                    expected_orchestrator.pop("model", None)
                    self.assertEqual(migrated["agents"]["orchestrator"], expected_orchestrator)
                    self.assertEqual(
                        migrated["agents"]["orchestrator"].get("model", migrated["model"]),
                        "local-gateway/other",
                    )
                self.run_tool("rollback")
                self.assertEqual(self.target.read_bytes(), original)
        current = client["agents"]["orchestrator"]["system"]
        previous = current.replace(
            ORCHESTRATOR_DECISION_GUIDANCE,
            "Use the native question tool for unresolved material choices, "
            "with short distinct options plus free entry; ask once and remember "
            "answers across resume. Skip questions already answered or answerable "
            "from context, continue routine choices without asking, and never "
            "silently choose a default. Keep privileged operations under native "
            "authorization; if the client cannot render forms, ask briefly in plain "
            "text, and leave dependent actions pending after dismissal or denial. "
            "Do not convert arbitrary text into choice cards.",
        )
        self.assertNotEqual(previous, current)
        earlier = previous.replace(
            "if a response is required while waiting for the worker, "
            "give one brief visible progress update rather than an empty reply; "
            "never poll, repeat assignments, or report completion until the worker returns.",
            "wait silently for its final result before giving the final response.",
        )
        self.assertNotEqual(earlier, previous)
        old = earlier.split(" Use the native question tool", 1)[0]
        self.assertNotEqual(old, earlier)
        deny = [{"action": "question", "resource": "*", "effect": "deny"}]
        for prior in (old, earlier, previous):
            with self.subTest(prior=prior):
                existing = {"agents": {"orchestrator": {"system": prior, "permissions": deny}}}
                original = json.dumps(existing).encode()
                self.target.write_bytes(original)
                self.run_tool("apply")
                migrated = json.loads(self.target.read_text())
                self.assertEqual(migrated["agents"]["orchestrator"]["system"], current)
                self.assertEqual(migrated["agents"]["orchestrator"]["permissions"], deny)
                self.run_tool("rollback")
                self.assertEqual(self.target.read_bytes(), original)
        custom = current.replace("never silently choose a default", "never choose defaults")
        custom_prior = previous.replace("never silently choose a default", "never choose defaults")
        self.assertNotEqual(custom, current)
        self.assertNotEqual(custom_prior, previous)
        defaults = json.loads(self.profile.read_text())
        for profile_system, existing_system, expected in (
            (current, custom, custom),
            (current, custom_prior, custom_prior),
            (current, old, current),
            (current, earlier, current),
            (current, previous, current),
            ("different generated default", old, old),
            ("different generated default", earlier, earlier),
            ("different generated default", previous, previous),
        ):
            defaults["agents"]["orchestrator"]["system"] = profile_system
            self.profile.write_text(json.dumps(defaults))
            existing = {"agents": {"orchestrator": {"system": existing_system}}}
            original = json.dumps(existing).encode()
            self.target.write_bytes(original)
            with self.subTest(profile_system=profile_system, existing_system=existing_system):
                self.run_tool("apply")
                self.assertEqual(
                    json.loads(self.target.read_text())["agents"]["orchestrator"]["system"],
                    expected,
                )
                self.run_tool("rollback")
                self.assertEqual(self.target.read_bytes(), original)

    def test_new_generated_defaults_migrate_and_rollback(self):
        defaults = self.write_generated_profile()
        preview = self.run_tool("preview").stdout
        self.assertIn("Add agents", preview)
        self.assertIn("Add plugins", preview)
        self.run_tool("apply")
        applied = json.loads(self.target.read_text())
        self.assertEqual(applied["agents"]["orchestrator"], defaults["agents"]["orchestrator"])
        self.assertEqual(applied["agents"]["general"], defaults["agents"]["general"])
        self.assertEqual(applied["agents"]["explore"], defaults["agents"]["explore"])
        self.assertEqual(applied["plugins"], defaults["plugins"])
        self.run_tool("rollback")
        self.assertFalse(self.target.exists())

    def test_new_default_migration_preserves_explicit_overrides_and_exact_rollback(self):
        self.write_generated_profile()
        existing = {
            "model": "local-gateway/custom",
            "default_agent": "build",
            "enabled_providers": ["local-gateway"],
            "plugins": [{
                "package": "./plugins/local-routing",
                "options": {"routingSignals": False, "leadModel": "local-gateway/custom"},
            }],
            "agents": {
                "orchestrator": {"model": "local-gateway/custom", "system": "custom"},
                "general": {
                    "model": "local-gateway/work",
                    "permissions": [
                        {"action": "edit", "resource": "*", "effect": "deny"},
                    ],
                },
                "explore": {"model": "local-gateway/work", "mode": "subagent"},
            },
        }
        original = (json.dumps(existing, indent=4) + "\n\n").encode()
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(original)
        self.run_tool("apply")
        migrated = json.loads(self.target.read_text())
        self.assertEqual(migrated["model"], "local-gateway/custom")
        self.assertEqual(migrated["default_agent"], "build")
        self.assertEqual(migrated["enabled_providers"], ["local-gateway"])
        self.assertEqual(migrated["plugins"], existing["plugins"])
        for name in ("orchestrator", "general", "explore"):
            self.assertEqual(migrated["agents"][name]["model"],
                             existing["agents"][name]["model"])
        self.assertEqual(migrated["agents"]["general"]["permissions"],
                         existing["agents"]["general"]["permissions"])
        self.assertEqual(migrated["agents"]["orchestrator"]["system"], "custom")
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)

    def test_migration_preserves_effective_choices_for_explicit_global_model(self):
        self.write_generated_profile()
        existing = {
            "model": "local-gateway/custom",
            "custom": {"keep": True},
        }
        original = json.dumps(existing).encode()
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(original)
        self.run_tool("apply")
        migrated = json.loads(self.target.read_text())
        self.assertEqual(migrated["model"], "local-gateway/custom")
        for name in ("orchestrator", "general", "explore"):
            self.assertNotIn("model", migrated["agents"][name])
            self.assertEqual(
                migrated["agents"][name].get("model", migrated["model"]),
                "local-gateway/custom",
            )
        options = migrated["plugins"][0]["options"]
        self.assertNotIn("leadModel", options)
        self.assertNotIn("adviserModel", options)
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)

    def test_migration_applies_generated_lead_and_auto_workers_with_default_global(self):
        defaults = self.write_generated_profile()
        self.target.parent.mkdir(parents=True)
        original = json.dumps({"model": "local-gateway/auto"}).encode()
        self.target.write_bytes(original)
        self.run_tool("apply")
        migrated = json.loads(self.target.read_text())
        self.assertEqual(migrated["model"], "local-gateway/auto")
        self.assertEqual(migrated["agents"]["orchestrator"]["model"], "local-gateway/sol")
        self.assertEqual(migrated["agents"]["general"]["model"], "local-gateway/auto")
        self.assertEqual(migrated["agents"]["explore"]["model"], "local-gateway/auto")
        self.assertEqual(migrated["plugins"], defaults["plugins"])
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)

        override = {
            "model": "local-gateway/auto",
            "agents": {"orchestrator": {"model": "local-gateway/custom"}},
        }
        self.target.write_bytes(json.dumps(override).encode())
        self.run_tool("apply")
        migrated = json.loads(self.target.read_text())
        self.assertEqual(migrated["agents"]["orchestrator"]["model"], "local-gateway/custom")
        self.assertNotIn("leadModel", migrated["plugins"][0]["options"])
        self.assertNotIn("adviserModel", migrated["plugins"][0]["options"])
        self.assertEqual(migrated["agents"]["general"]["model"], "local-gateway/auto")
        self.assertEqual(migrated["agents"]["explore"]["model"], "local-gateway/auto")

    def write_separate_generated_profile(self):
        from provider_profiles import generate

        limit = {"context": 256000, "input": 256000, "output": 32000}
        profiles = [
            {"id": "alpha", "connected": True, "operator": "operator",
             "account": "account", "endpoint": "https://api.alpha.com/v1",
             "api_key_env": "ALPHA", "paid": False},
            {"id": "beta", "connected": True, "operator": "operator",
             "account": "account", "endpoint": "https://api.beta.com/v1",
             "api_key_env": "BETA", "paid": False},
        ]
        routes = [
            {"alias": "sol", "profile": "alpha", "model": "openai/gpt-6.2-sol",
             "effort": "medium",
             "capabilities": {"image": False, "tools": True, "reasoning": "effort",
                              "efforts": ["low", "medium", "high"],
                              "limit": dict(limit)}},
            {"alias": "astra", "profile": "beta", "model": "openai/gpt-6.3-astra",
             "effort": "high",
             "capabilities": {"image": False, "tools": True, "reasoning": "effort",
                              "efforts": ["low", "high"], "limit": dict(limit)}},
        ]
        _, client = generate(
            profiles,
            routes,
            environ={"ALPHA": "secret-a", "BETA": "secret-b"},
            allow_paid=False,
            lead_policy={"scoped_models": ["auto", "work", "sol", "astra"],
                         "lead": "sol", "separate_provider": True},
        )
        self.profile.write_text(json.dumps(client))
        return client

    def test_separate_provider_fresh_migration_and_rollback(self):
        defaults = self.write_separate_generated_profile()
        self.target.parent.mkdir(parents=True)
        preview = self.run_tool("preview").stdout
        self.assertIn("Add providers", preview)
        self.run_tool("apply")
        applied = json.loads(self.target.read_text())
        self.assertEqual(set(applied["providers"]),
                         {"local-gateway", "local-orchestrator"})
        self.assertEqual(set(applied["providers"]["local-gateway"]["models"]),
                         {"auto", "work"})
        self.assertEqual(
            set(applied["providers"]["local-orchestrator"]["models"]),
            {"sol", "astra"},
        )
        orchestrator = applied["providers"]["local-orchestrator"]
        self.assertEqual(orchestrator["settings"], {
            "baseURL": "http://127.0.0.1:4412/v1",
            "apiKey": "{env:OPENCODE_ORCHESTRATOR_KEY}",
        })
        self.assertEqual(orchestrator["env"], ["OPENCODE_ORCHESTRATOR_KEY"])
        self.assertEqual(applied["model"], "local-gateway/auto")
        self.assertEqual(applied["agents"]["orchestrator"]["model"],
                         "local-orchestrator/sol")
        self.assertEqual(applied["agents"]["general"]["model"], "local-gateway/auto")
        self.assertEqual(applied["agents"]["explore"]["model"], "local-gateway/auto")
        self.assertEqual(applied["plugins"], defaults["plugins"])
        self.assertIn(
            {"action": "provider.use", "resource": "local-orchestrator",
             "effect": "allow"},
            applied["policies"],
        )
        self.run_tool("rollback")
        self.assertFalse(self.target.exists())

    def test_separate_provider_validation_requires_worker_bindings(self):
        defaults = self.write_separate_generated_profile()
        self.target.parent.mkdir(parents=True)
        for name in ("general", "explore"):
            for remove_agent in (False, True):
                profile = json.loads(json.dumps(defaults))
                if remove_agent:
                    del profile["agents"][name]
                else:
                    profile["agents"][name].pop("model")
                self.profile.write_text(json.dumps(profile))
                for action in ("preview", "apply"):
                    with self.subTest(action=action, name=name, remove_agent=remove_agent):
                        result = self.run_tool(action, 1)
                        self.assertIn(f"{name} worker model", result.stderr)
                        self.assertFalse(self.target.exists())
                        self.assertFalse(self.state.exists())

    def test_dynamic_loopback_endpoint_must_match_gateway(self):
        from migrate_profile import validate_access

        defaults = self.write_separate_generated_profile()
        endpoint = "http://127.0.0.1:54321/v1"
        defaults["providers"]["local-gateway"]["settings"]["baseURL"] = endpoint
        defaults["providers"]["local-orchestrator"]["settings"]["baseURL"] = endpoint
        validate_access(defaults)
        for bad in (
            "http://127.0.0.1:0/v1",
            "http://127.0.0.1:65536/v1",
            "http://127.0.0.1:54321/v1/",
            "http://127.0.0.2:54321/v1",
            "https://127.0.0.1:54321/v1",
        ):
            invalid = json.loads(json.dumps(defaults))
            invalid["providers"]["local-gateway"]["settings"]["baseURL"] = bad
            invalid["providers"]["local-orchestrator"]["settings"]["baseURL"] = bad
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_access(invalid)
        mismatch = json.loads(json.dumps(defaults))
        mismatch["providers"]["local-orchestrator"]["settings"]["baseURL"] = (
            "http://127.0.0.1:54322/v1"
        )
        with self.assertRaises(ValueError):
            validate_access(mismatch)

    def test_separate_provider_migration_preserves_explicit_global_model_bindings(self):
        self.write_separate_generated_profile()
        self.target.parent.mkdir(parents=True)
        existing = {"model": "local-gateway/custom"}
        original = json.dumps(existing).encode()
        self.target.write_bytes(original)
        self.run_tool("apply")
        migrated = json.loads(self.target.read_text())
        self.assertEqual(migrated["model"], "local-gateway/custom")
        for name in ("general", "explore"):
            self.assertEqual(migrated["agents"][name]["model"], "local-gateway/custom")
        self.assertNotIn("model", migrated["agents"]["orchestrator"])
        self.assertNotIn("leadModel", migrated["plugins"][0]["options"])
        self.assertNotIn("adviserModel", migrated["plugins"][0]["options"])
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)

    def test_separate_provider_migration_rejects_blocked_provider_use(self):
        self.write_separate_generated_profile()
        self.target.parent.mkdir(parents=True)
        cases = (
            {"enabled_providers": ["local-gateway"]},
            {"disabled_providers": ["local-orchestrator"]},
            {"policies": [{"action": "provider.use",
                           "resource": "local-orchestrator", "effect": "deny"}]},
            {"policies": [{"action": "provider.use", "resource": "*",
                           "effect": "deny"}]},
        )
        for existing in cases:
            original = json.dumps(existing).encode()
            self.target.write_bytes(original)
            for action in ("preview", "apply"):
                with self.subTest(action=action, existing=existing):
                    result = self.run_tool(action, 1)
                    self.assertIn("excluded", result.stderr)
                    self.assertEqual(self.target.read_bytes(), original)
                    self.assertFalse(self.state.exists())

    def test_separate_provider_migration_moves_aliases_and_preserves_overrides(self):
        defaults = self.write_separate_generated_profile()
        self.target.parent.mkdir(parents=True)
        existing = {
            "model": "local-gateway/auto",
            "providers": {"local-gateway": {
                "models": {
                    "auto": {"name": "Auto"},
                    "work": {"name": "Work"},
                    "sol": {"name": "Personal Sol"},
                    "astra": {"name": "Personal Adviser"},
                },
                "settings": dict(defaults["providers"]["local-gateway"]["settings"]),
            }},
            "policies": [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
            ],
            "plugins": [{
                "package": "./plugins/local-routing",
                "options": {"routingSignals": True,
                            "leadModel": "local-gateway/sol",
                            "adviserModel": "local-gateway/astra"},
            }],
            "agents": {
                "orchestrator": {"model": "local-gateway/sol", "system": "custom"},
                "general": {"model": "local-gateway/auto"},
                "explore": {"model": "local-gateway/auto"},
            },
        }
        original = (json.dumps(existing, indent=2) + "\n").encode()
        self.target.write_bytes(original)
        self.run_tool("apply")
        migrated = json.loads(self.target.read_text())
        self.assertEqual(set(migrated["providers"]["local-gateway"]["models"]),
                         {"auto", "work"})
        orchestrator = migrated["providers"]["local-orchestrator"]
        self.assertEqual(set(orchestrator["models"]), {"sol", "astra"})
        self.assertEqual(orchestrator["models"]["sol"]["name"], "Personal Sol")
        self.assertEqual(orchestrator["models"]["astra"]["name"], "Personal Adviser")
        self.assertEqual(migrated["plugins"][0]["options"]["leadModel"],
                         "local-orchestrator/sol")
        self.assertEqual(migrated["plugins"][0]["options"]["adviserModel"],
                         "local-orchestrator/astra")
        self.assertEqual(migrated["agents"]["orchestrator"]["model"],
                         "local-orchestrator/sol")
        self.assertEqual(migrated["agents"]["orchestrator"]["system"], "custom")
        self.assertEqual(migrated["agents"]["general"]["model"], "local-gateway/auto")
        self.assertEqual(migrated["agents"]["explore"]["model"], "local-gateway/auto")
        self.assertEqual(migrated["model"], "local-gateway/auto")
        self.assertIn(
            {"action": "provider.use", "resource": "local-orchestrator",
             "effect": "allow"},
            migrated["policies"],
        )
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)

        custom_existing = {
            "model": "local-gateway/custom",
            "default_agent": "build",
            "plugins": [{
                "package": "./plugins/local-routing",
                "options": {"routingSignals": False,
                            "leadModel": "local-gateway/custom"},
            }],
            "agents": {
                "orchestrator": {"model": "local-gateway/custom", "system": "custom"},
                "general": {"model": "local-gateway/work"},
                "explore": {"model": "local-gateway/work"},
            },
        }
        original = json.dumps(custom_existing).encode()
        self.target.write_bytes(original)
        self.run_tool("apply")
        migrated = json.loads(self.target.read_text())
        self.assertEqual(migrated["model"], "local-gateway/custom")
        self.assertEqual(migrated["default_agent"], "build")
        self.assertEqual(migrated["plugins"], custom_existing["plugins"])
        self.assertEqual(migrated["agents"]["orchestrator"]["model"],
                         "local-gateway/custom")
        self.assertEqual(migrated["agents"]["orchestrator"]["system"], "custom")
        self.assertEqual(migrated["agents"]["general"]["model"], "local-gateway/work")
        self.assertEqual(migrated["agents"]["explore"]["model"], "local-gateway/work")
        self.assertEqual(set(migrated["providers"]["local-gateway"]["models"]),
                         {"auto", "work"})
        self.assertEqual(
            set(migrated["providers"]["local-orchestrator"]["models"]),
            {"sol", "astra"},
        )
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)

    def test_separate_provider_migration_preserves_overrides_and_role_visibility(self):
        defaults = self.write_separate_generated_profile()
        scoped = {"stack-developer", "stack-tester", "stack-reviewer"}
        for name in scoped:
            self.assertNotIn(name, defaults["agents"])
        native = {
            "build": {"mode": "primary"},
            "plan": {"mode": "primary"},
        }
        scoped_roles = {
            "stack-developer": {
                "mode": "primary",
                "model": "local-gateway/work",
                "system": "custom developer",
                "hidden": False,
                "disable": False,
                "permissions": [
                    {"action": "edit", "resource": "*", "effect": "deny"},
                ],
            },
            "stack-tester": {
                "mode": "subagent",
                "model": "local-gateway/work",
                "hidden": False,
                "disable": False,
            },
            "stack-reviewer": {
                "mode": "subagent",
                "model": "local-gateway/work",
                "hidden": False,
                "disable": False,
            },
        }
        overrides = {
            "orchestrator": {
                "model": "local-gateway/custom",
                "system": "custom lead",
            },
            "general": {"model": "local-gateway/work", "mode": "subagent"},
            "explore": {"model": "local-gateway/work"},
            **scoped_roles,
        }
        existing = {
            "model": "local-gateway/auto",
            "default_agent": "build",
            "agents": {**native, **overrides},
        }
        original = (json.dumps(existing, indent=4) + "\n").encode()
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(original)
        self.run_tool("apply")
        migrated = json.loads(self.target.read_text())
        self.assertEqual(migrated["default_agent"], "build")
        for name, explicit in {**native, **overrides}.items():
            for key, value in explicit.items():
                self.assertEqual(migrated["agents"][name][key], value)
        for name in set(native) | scoped:
            self.assertIsNot(migrated["agents"][name].get("disable"), True)
            self.assertIsNot(migrated["agents"][name].get("hidden"), True)
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)

    def test_existing_rollback_restores_exact_bytes(self):
        self.target.parent.mkdir(parents=True, exist_ok=True)
        original = b'{ "model": "mine" }\n'
        self.target.write_bytes(original)
        self.run_tool("apply")
        self.run_tool("rollback")
        self.assertEqual(self.target.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
