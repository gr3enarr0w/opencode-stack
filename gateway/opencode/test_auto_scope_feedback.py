"""Regression for the read-only ordinary Auto permission scope preflight."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import auto_scope


class AutoScopeFeedbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.config_dir = self.root / "config" / "opencode"
        for directory in (self.home, self.project, self.config_dir):
            directory.mkdir(parents=True)
        self.env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.root / "config"),
        }

    def write_global(self, data):
        path = self.config_dir / "opencode.json"
        path.write_text(json.dumps(data))
        return path

    def write_project(self, data, relative=".opencode/opencode.json"):
        path = self.project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return path

    def ordinary_config(self):
        return {
            "model": "local-gateway/auto",
            "plugins": [{
                "package": "./plugins/local-routing",
                "options": {"routingSignals": True},
            }],
            "permissions": [
                {"action": "edit", "resource": "approved-secret.txt", "effect": "allow"},
                {"action": "edit", "resource": "denied-secret.txt", "effect": "deny"},
                {"action": "bash", "resource": "run-private-command", "effect": "ask"},
                {"action": "edit", "resource": "src/*.secret.py", "effect": "allow"},
            ],
            "agents": {
                "build": {
                    "permissions": [
                        {"action": "read", "resource": "/Users/alice/private-file.txt", "effect": "allow"},
                    ],
                },
            },
        }

    def generated_lead_config(self):
        config = self.ordinary_config()
        config["default_agent"] = "orchestrator"
        config["plugins"][0]["options"].update({
            "leadModel": "local-gateway/sol",
            "adviserModel": "local-gateway/adviser",
        })
        config["agents"] = {
            "orchestrator": {
                "model": "local-gateway/sol",
                "permissions": [
                    {"action": "edit", "resource": "lead-secret.txt", "effect": "allow"},
                ],
            },
            "general": {"mode": "subagent", "model": "local-gateway/auto"},
            "explore": {"mode": "subagent", "model": "local-gateway/auto"},
        }
        return config

    def inspect(self, **overrides):
        env = {**self.env, **overrides}
        return auto_scope.inspect(self.project, env)

    def test_reports_only_explicit_redacted_ordinary_auto_rules(self):
        self.write_global(self.ordinary_config())
        report = self.inspect()

        self.assertEqual(report["mode"], "auto-scope-preflight")
        self.assertTrue(report["read_only"])
        self.assertFalse(report["prompts"])
        self.assertFalse(report["permissions_changed"])
        self.assertEqual(report["agent"], "build")
        self.assertIsNone(report["configured_default_agent"])
        self.assertEqual(report["model"], "local-gateway/auto")
        self.assertIsNone(report["lead_model"])
        self.assertIsNone(report["adviser_model"])
        self.assertEqual(report["workers"], {
            "general": {"model": "local-gateway/auto", "status": "matches"},
            "explore": {"model": "local-gateway/auto", "status": "matches"},
        })
        self.assertEqual(report["routing_signals"], "enabled")
        self.assertEqual(report["adaptive_delivery"], "enabled")
        self.assertEqual(report["project_configuration"], "enabled")
        self.assertEqual(report["ordinary_auto"], {
            "agent": "build",
            "model": "local-gateway/auto",
            "status": "verified",
            "conditions": {
                "default_agent": "matches",
                "model": "matches",
                "lead_model": "matches",
                "workers": "matches",
                "routing_signals": "enabled",
                "adaptive_delivery": "enabled",
            },
        })
        self.assertEqual(report["sources"], [{
            "source": "global:dir-json",
            "scope": "global",
            "status": "loaded",
        }])
        self.assertTrue(report["configured_permissions_complete"])

        rules = report["configured_permissions"]
        self.assertEqual(len(rules), 5)
        self.assertEqual([rule["effect"] for rule in rules],
                         ["allow", "deny", "ask", "allow", "allow"])
        self.assertEqual([rule["scope"] for rule in rules],
                         ["all-agents"] * 4 + ["agent:build"])
        self.assertEqual([rule["action"] for rule in rules],
                         ["edit", "edit", "bash", "edit", "read"])
        self.assertTrue(all(rule["resource"].startswith("<redacted") for rule in rules))
        self.assertIn("configured deny", rules[1]["meaning"])
        self.assertIn("not a runtime user denial", rules[1]["meaning"])
        self.assertIn("user decision", rules[2]["meaning"])
        self.assertEqual(report["user_denials"], "unknown")
        self.assertIn("Configured deny rules are configuration denials", report["user_denial_explanation"])

        serialized = json.dumps({key: value for key, value in report.items() if key != "unknown"})
        for private_value in (
            "approved-secret.txt", "denied-secret.txt", "run-private-command",
            "src/*.secret.py", "/Users/alice", "private-file.txt",
            str(self.root), str(self.config_dir),
        ):
            self.assertNotIn(private_value, serialized)
        self.assertNotIn("effective_permissions", report)
        self.assertNotIn("tool_grants", report)
        joined_unknown = "\n".join(report["unknown"])
        for phrase in (
            "native default permissions",
            "wildcard matching",
            "tool visibility",
            "runtime user denials",
            "pending or saved",
        ):
            self.assertIn(phrase, joined_unknown)

    def test_configured_deny_and_ask_are_not_runtime_user_denials(self):
        self.write_global(self.ordinary_config())
        rules = self.inspect()["configured_permissions"]
        deny = [rule for rule in rules if rule["effect"] == "deny"]
        ask = [rule for rule in rules if rule["effect"] == "ask"]
        self.assertEqual(len(deny), 1)
        self.assertEqual(len(ask), 1)
        self.assertEqual(deny[0]["meaning"], "configured deny (not a runtime user denial)")
        self.assertIn("may be denied at runtime", ask[0]["meaning"])

    def test_project_configuration_can_be_disabled_without_reading_project_rules(self):
        self.write_global({
            "model": "local-gateway/auto",
            "plugins": [{
                "package": "./plugins/local-routing",
                "options": {"routingSignals": True},
            }],
            "permissions": [
                {"action": "edit", "resource": "global-rule.txt", "effect": "allow"},
            ],
        })
        project = self.ordinary_config()
        project["permissions"] = [
            {"action": "edit", "resource": "project-secret-rule.txt", "effect": "deny"},
        ]
        project["agents"] = {
            "build": {"permissions": [
                {"action": "read", "resource": "project-build-secret.txt", "effect": "allow"},
            ]},
        }
        self.write_project(project)

        for value in ("1", "true", "TRUE", " yes "):
            with self.subTest(value=value):
                report = self.inspect(OPENCODE_DISABLE_PROJECT_CONFIG=value)
                self.assertEqual(report["project_configuration"], "disabled")
                self.assertEqual(report["ordinary_auto"]["status"], "verified")
                self.assertEqual(
                    [(rule["source"], rule["scope"], rule["effect"])
                     for rule in report["configured_permissions"]],
                    [("global:dir-json", "all-agents", "allow")],
                )
                serialized = json.dumps(report)
                self.assertNotIn("project-secret-rule.txt", serialized)
                self.assertNotIn("project-build-secret.txt", serialized)
                self.assertEqual(
                    [source["source"] for source in report["sources"]],
                    ["global:dir-json"],
                )

        report = self.inspect(OPENCODE_DISABLE_PROJECT_CONFIG="0")
        self.assertEqual(report["project_configuration"], "enabled")
        self.assertNotIn("project-secret-rule.txt", json.dumps(report))
        self.assertEqual(
            [source["source"] for source in report["sources"]],
            ["global:dir-json", "project:.opencode-json"],
        )
        self.assertIn("native merge order across multiple configuration sources",
                      "\n".join(report["unknown"]))

        unknown_state = self.inspect(OPENCODE_DISABLE_PROJECT_CONFIG="sometimes")
        self.assertEqual(unknown_state["project_configuration"], "unknown")
        self.assertEqual(unknown_state["ordinary_auto"]["status"], "unknown")
        self.assertIn("OPENCODE_DISABLE_PROJECT_CONFIG has an unrecognized value",
                      "\n".join(unknown_state["unknown"]))

    def test_installed_roles_and_non_auto_models_are_not_ordinary_auto(self):
        config = self.ordinary_config()
        config["default_agent"] = "stack-auto"
        config["agents"]["stack-auto"] = {
            "permissions": [
                {"action": "stackonly", "resource": "stack-secret.txt", "effect": "allow"},
            ],
        }
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["agent"], "build")
        self.assertEqual(report["configured_default_agent"], "stack-auto")
        self.assertEqual(report["ordinary_auto"]["status"], "not_configured")
        self.assertEqual(report["ordinary_auto"]["conditions"]["default_agent"], "different")
        self.assertNotIn("stackonly", [rule["action"] for rule in report["configured_permissions"]])
        self.assertNotIn("agent:stack-auto", [rule["scope"] for rule in report["configured_permissions"]])
        self.assertNotIn("stack-secret.txt", json.dumps(report))

        config = self.ordinary_config()
        config["model"] = "local-gateway/work"
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["model"], "local-gateway/work")
        self.assertEqual(report["ordinary_auto"]["status"], "not_configured")
        self.assertEqual(report["ordinary_auto"]["conditions"]["model"], "different")

        config = self.ordinary_config()
        config["plugins"][0]["options"]["adaptiveDelivery"] = False
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["adaptive_delivery"], "disabled")
        self.assertEqual(report["ordinary_auto"]["status"], "not_configured")
        self.assertEqual(report["ordinary_auto"]["conditions"]["adaptive_delivery"], "disabled")

        config = self.ordinary_config()
        del config["plugins"][0]["options"]["routingSignals"]
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["routing_signals"], "disabled")
        self.assertEqual(report["ordinary_auto"]["status"], "not_configured")

    def test_orchestrator_default_matches_and_uses_orchestrator_permissions(self):
        config = self.ordinary_config()
        config["default_agent"] = "orchestrator"
        config["agents"] = {
            "orchestrator": {
                "permissions": [
                    {"action": "edit", "resource": "orchestrator-approved-secret.txt", "effect": "allow"},
                    {"action": "subagent", "resource": "orchestrator-subagent-secret.txt", "effect": "allow"},
                ],
            },
            "build": {
                "permissions": [
                    {"action": "read", "resource": "build-denied-secret.txt", "effect": "deny"},
                ],
            },
        }
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["agent"], "orchestrator")
        self.assertEqual(report["configured_default_agent"], "orchestrator")
        self.assertEqual(report["ordinary_auto"]["agent"], "orchestrator")
        self.assertEqual(report["ordinary_auto"]["status"], "verified")
        self.assertEqual(report["ordinary_auto"]["conditions"]["default_agent"], "matches")
        self.assertEqual(
            [(rule["scope"], rule["action"], rule["effect"])
             for rule in report["configured_permissions"]],
            [
                ("all-agents", "edit", "allow"),
                ("all-agents", "edit", "deny"),
                ("all-agents", "bash", "ask"),
                ("all-agents", "edit", "allow"),
                ("agent:orchestrator", "edit", "allow"),
                ("agent:orchestrator", "subagent", "allow"),
            ],
        )
        self.assertTrue(report["configured_permissions_complete"])
        serialized = json.dumps(report)
        for private_value in (
            "orchestrator-approved-secret.txt", "orchestrator-subagent-secret.txt",
            "build-denied-secret.txt",
        ):
            self.assertNotIn(private_value, serialized)

    def test_fixed_lead_reports_applicable_model_and_is_not_ordinary_auto(self):
        self.write_global(self.generated_lead_config())
        report = self.inspect()
        self.assertEqual(report["agent"], "orchestrator")
        self.assertEqual(report["model"], "local-gateway/sol")
        self.assertEqual(report["lead_model"], "local-gateway/sol")
        self.assertEqual(report["adviser_model"], "local-gateway/adviser")
        self.assertEqual(report["workers"], {
            "general": {"model": "local-gateway/auto", "status": "matches"},
            "explore": {"model": "local-gateway/auto", "status": "matches"},
        })
        self.assertEqual(report["ordinary_auto"]["agent"], "orchestrator")
        self.assertEqual(report["ordinary_auto"]["status"], "not_configured")
        self.assertEqual(report["ordinary_auto"]["conditions"]["model"], "different")
        self.assertEqual(report["ordinary_auto"]["conditions"]["lead_model"], "different")
        self.assertEqual(report["ordinary_auto"]["conditions"]["workers"], "matches")
        self.assertNotIn("multiple configured models", "\n".join(report["unknown"]))

    def test_plugin_lead_model_fixed_suppresses_ordinary_auto_without_agent_model(self):
        config = self.ordinary_config()
        config["default_agent"] = "orchestrator"
        config["plugins"][0]["options"]["leadModel"] = "local-gateway/sol"
        config["agents"] = {
            "orchestrator": {"permissions": [
                {"action": "read", "resource": "lead-secret.txt", "effect": "allow"},
            ]},
            "general": {"model": "local-gateway/auto"},
            "explore": {"model": "local-gateway/auto"},
        }
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["model"], "local-gateway/auto")
        self.assertEqual(report["lead_model"], "local-gateway/sol")
        self.assertEqual(report["ordinary_auto"]["status"], "not_configured")
        self.assertEqual(report["ordinary_auto"]["conditions"]["model"], "matches")
        self.assertEqual(report["ordinary_auto"]["conditions"]["lead_model"], "different")

    def test_non_auto_workers_report_applicable_model_and_suppress_ordinary_auto(self):
        for worker, model in (("general", "local-gateway/work"),
                              ("explore", "local-gateway/sol")):
            with self.subTest(worker=worker, model=model):
                config = self.ordinary_config()
                config["agents"]["general"] = {
                    "mode": "subagent", "model": "local-gateway/auto",
                }
                config["agents"]["explore"] = {
                    "mode": "subagent", "model": "local-gateway/auto",
                }
                config["agents"][worker] = {"mode": "subagent", "model": model}
                self.write_global(config)
                report = self.inspect()
                self.assertEqual(report["model"], "local-gateway/auto")
                self.assertEqual(report["workers"][worker], {
                    "model": model, "status": "different",
                })
                other = "explore" if worker == "general" else "general"
                self.assertEqual(report["workers"][other], {
                    "model": "local-gateway/auto", "status": "matches",
                })
                self.assertEqual(report["ordinary_auto"]["status"], "not_configured")
                self.assertEqual(report["ordinary_auto"]["conditions"]["model"], "matches")
                self.assertEqual(report["ordinary_auto"]["conditions"]["workers"], "different")

    def test_unverifiable_worker_or_plugin_models_are_unknown_without_leaking_values(self):
        config = self.ordinary_config()
        config["agents"]["general"] = {"model": "../private-worker"}
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["workers"]["general"]["model"], "unknown")
        self.assertEqual(report["workers"]["general"]["status"], "unknown")
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertNotIn("private-worker", json.dumps(report))

        config = self.ordinary_config()
        config["plugins"][0]["options"]["leadModel"] = "../private-lead"
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["lead_model"], "unknown")
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertNotIn("private-lead", json.dumps(report))

    def test_unsupported_plugin_and_model_values_become_unknown(self):
        config = self.ordinary_config()
        config["plugins"] = [{
            "package": "./plugins/local-routing",
            "options": {"routingSignals": "yes", "adaptiveDelivery": 0},
        }]
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["routing_signals"], "unknown")
        self.assertEqual(report["adaptive_delivery"], "unknown")
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertIn("local-routing routingSignals value is not verifiable",
                      "\n".join(report["unknown"]))
        self.assertIn("local-routing adaptiveDelivery value is not verifiable",
                      "\n".join(report["unknown"]))

        config = self.ordinary_config()
        del config["plugins"]
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["routing_signals"], "unknown")
        self.assertEqual(report["adaptive_delivery"], "unknown")
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertIn("local-routing plugin options are not present",
                      "\n".join(report["unknown"]))

        config = self.ordinary_config()
        config["plugins"] = [
            {"package": "./plugins/local-routing", "options": {"routingSignals": True}},
            {"package": "local-routing", "options": {"routingSignals": False}},
        ]
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["routing_signals"], "unknown")
        self.assertIn("disagree on routingSignals", "\n".join(report["unknown"]))

        config = self.ordinary_config()
        config["model"] = "/Users/alice/private/model"
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["model"], "unknown")
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertNotIn("/Users/alice", json.dumps(report))

        config = self.ordinary_config()
        config["model"] = "../private/model"
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["model"], "unknown")
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertNotIn("../private/model", json.dumps(report))

        config = self.ordinary_config()
        config["default_agent"] = "../private-agent"
        self.write_global(config)
        report = self.inspect()
        self.assertEqual(report["configured_default_agent"], "unknown")
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertNotIn("../private-agent", json.dumps(report))

    def test_multiple_configuration_sources_keep_explicit_rules_but_mark_merge_unknown(self):
        self.write_global({
            "model": "local-gateway/auto",
            "permissions": [
                {"action": "read", "resource": "global-secret.txt", "effect": "allow"},
            ],
        })
        self.write_project({
            "model": "local-gateway/auto",
            "permissions": [
                {"action": "edit", "resource": "project-secret.txt", "effect": "deny"},
            ],
        })
        report = self.inspect()
        self.assertEqual(
            [source["source"] for source in report["sources"]],
            ["global:dir-json", "project:.opencode-json"],
        )
        self.assertEqual(report["model"], "unknown")
        self.assertEqual(report["configured_default_agent"], "unknown")
        self.assertEqual(report["routing_signals"], "unknown")
        self.assertEqual(report["adaptive_delivery"], "unknown")
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertFalse(report["configured_permissions_complete"])
        self.assertIn("native merge order across multiple configuration sources",
                      "\n".join(report["unknown"]))
        self.assertEqual(
            [(rule["source"], rule["scope"], rule["action"], rule["effect"])
             for rule in report["configured_permissions"]],
            [
                ("global:dir-json", "all-agents", "read", "allow"),
                ("project:.opencode-json", "all-agents", "edit", "deny"),
            ],
        )
        serialized = json.dumps(report)
        self.assertNotIn("global-secret.txt", serialized)
        self.assertNotIn("project-secret.txt", serialized)

    def test_inline_and_explicit_config_sources_are_read_without_exposing_paths(self):
        inline = self.ordinary_config()
        report = self.inspect(OPENCODE_CONFIG_CONTENT=json.dumps(inline))
        self.assertEqual(report["ordinary_auto"]["status"], "verified")
        self.assertEqual(report["sources"][0]["source"], "global:content")
        self.assertEqual(len(report["configured_permissions"]), 5)

        explicit_path = self.root / "private-dir" / "hidden-config.json"
        explicit_path.parent.mkdir()
        explicit_path.write_text(json.dumps(self.ordinary_config()))
        report = self.inspect(OPENCODE_CONFIG=str(explicit_path))
        self.assertEqual(report["ordinary_auto"]["status"], "verified")
        self.assertEqual(report["sources"][0]["source"], "global:OPENCODE_CONFIG")
        self.assertNotIn(str(explicit_path), json.dumps(report))
        self.assertNotIn("private-dir", json.dumps(report))

        report = self.inspect(OPENCODE_CONFIG=str(self.root / "missing-secret-config.json"))
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertIn("OPENCODE_CONFIG is set but no configuration file is present",
                      "\n".join(report["unknown"]))
        self.assertNotIn("missing-secret-config.json", json.dumps(report))

    def test_malformed_config_rules_are_unknown_and_never_reported_as_grants(self):
        config = self.ordinary_config()
        config["permissions"] = [
            {"action": "edit", "resource": "valid-secret.txt", "effect": "allow"},
            {"action": "edit", "resource": "bad-effect-secret.txt", "effect": "grant"},
            {"action": "edit", "resource": "missing-field-secret.txt"},
            "bad-rule-secret",
        ]
        config["agents"] = {}
        self.write_global(config)
        self.write_project({
            "model": "local-gateway/auto",
            "permissions": "not-a-list",
        })
        report = self.inspect()
        self.assertEqual(len(report["configured_permissions"]), 1)
        self.assertEqual(report["configured_permissions"][0]["effect"], "allow")
        self.assertFalse(report["configured_permissions_complete"])
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        joined = "\n".join(report["unknown"])
        for phrase in (
            "native merge order",
            "unsupported permission rule",
            "unsupported permission rule value",
            "permissions for all-agents are not a list",
        ):
            self.assertIn(phrase, joined)
        serialized = json.dumps(report)
        for private_value in (
            "valid-secret.txt", "bad-effect-secret.txt", "missing-field-secret.txt",
            "bad-rule-secret", "not-a-list",
        ):
            self.assertNotIn(private_value, serialized)

    def test_jsonc_duplicate_keys_and_symlinks_are_unsupported(self):
        jsonc = self.project / "opencode.jsonc"
        jsonc.write_text('// private-comment-secret\n{"model": "local-gateway/auto",}\n')
        report = self.inspect()
        self.assertEqual(report["sources"], [{
            "source": "project:root-jsonc",
            "scope": "project",
            "status": "unsupported",
            "reason": "JSONC configuration is not parsed by this read-only preflight",
        }])
        self.assertEqual(report["model"], "unknown")
        self.assertEqual(report["ordinary_auto"]["status"], "unknown")
        self.assertIn("JSONC configuration is not parsed", "\n".join(report["unknown"]))
        self.assertNotIn("private-comment-secret", json.dumps(report))
        jsonc.unlink()

        duplicate = self.project / "opencode.json"
        duplicate.write_text(
            '{"model":"local-gateway/auto","model":"local-gateway/work",'
            '"secret":"duplicate-secret-value"}'
        )
        report = self.inspect()
        self.assertEqual(report["sources"][0]["status"], "unsupported")
        self.assertEqual(report["sources"][0]["reason"],
                         "configuration could not be parsed as JSON")
        self.assertEqual(report["model"], "unknown")
        self.assertNotIn("duplicate-secret-value", json.dumps(report))
        duplicate.unlink()

        target = self.root / "secret-target.json"
        target.write_text(json.dumps(self.ordinary_config()))
        link = self.project / ".opencode" / "opencode.json"
        link.parent.mkdir()
        link.symlink_to(target)
        report = self.inspect()
        self.assertEqual(report["sources"], [{
            "source": "project:.opencode-json",
            "scope": "project",
            "status": "unsupported",
            "reason": "symbolic link configuration is not followed",
        }])
        self.assertEqual(report["configured_permissions"], [])
        self.assertFalse(report["configured_permissions_complete"])
        self.assertNotIn(str(target), json.dumps(report))
        self.assertNotIn("secret-target.json", json.dumps(report))

    def test_metadata_only_output_cannot_leak_paths_in_unknowns_or_wildcards(self):
        config = self.ordinary_config()
        config["permissions"] = [
            {"action": "../weird action", "resource": "C:\\Users\\alice\\secret.txt", "effect": "allow"},
            {"action": "edit", "resource": "**/*secret*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "ask"},
        ]
        config["agents"] = {"build": "not-an-object"}
        self.write_global(config)
        report = self.inspect()
        serialized = json.dumps(report)
        for private_value in (
            "../weird action", "C:\\Users\\alice", "secret.txt", "**/*secret*",
            "not-an-object",
        ):
            self.assertNotIn(private_value, serialized)
        resources = [rule["resource"] for rule in report["configured_permissions"]]
        self.assertEqual(resources, ["<redacted resource>", "<redacted pattern>", "*"])
        self.assertEqual([rule["action"] for rule in report["configured_permissions"]],
                         ["<redacted>", "edit", "read"])
        self.assertFalse(report["configured_permissions_complete"])
        self.assertIn("agent build configuration is not an object",
                      "\n".join(report["unknown"]))

    def test_cli_is_read_only_reports_exit_status_and_rejects_bad_projects(self):
        self.write_global(self.ordinary_config())
        self.write_project({
            "model": "local-gateway/work",
            "permissions": [
                {"action": "edit", "resource": "project-unread-secret.txt", "effect": "allow"},
            ],
        })
        env = {**self.env, "OPENCODE_DISABLE_PROJECT_CONFIG": "true"}

        def snapshot():
            result = {}
            for path in sorted(self.root.rglob("*")):
                relative = str(path.relative_to(self.root))
                if path.is_symlink():
                    result[relative] = ("link", os.readlink(path))
                elif path.is_dir():
                    result[relative] = ("dir", path.stat().st_mode & 0o777)
                else:
                    result[relative] = (
                        "file", path.stat().st_mode & 0o777,
                        path.stat().st_mtime_ns, path.read_bytes(),
                    )
            return result

        before = snapshot()
        stdout = io.StringIO()
        with patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(stdout):
            status = auto_scope.main(["--project", str(self.project)])
        self.assertEqual(status, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["project_configuration"], "disabled")
        self.assertEqual(report["ordinary_auto"]["status"], "verified")
        self.assertNotIn("project-unread-secret.txt", stdout.getvalue())
        for private_value in (
            str(self.root), str(self.project), "approved-secret.txt", "project-unread-secret.txt",
        ):
            self.assertNotIn(private_value, stdout.getvalue())
        self.assertEqual(snapshot(), before)

        result = subprocess.run(
            [sys.executable, "-B", str(HERE / "auto_scope.py"),
             "--project", str(self.project)],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout)["project_configuration"], "disabled")
        self.assertNotIn(str(self.root), result.stdout)
        self.assertNotIn("project-unread-secret.txt", result.stdout)
        self.assertEqual(snapshot(), before)

        missing = self.root / "missing-private-project"
        result = subprocess.run(
            [sys.executable, "-B", str(HERE / "auto_scope.py"),
             "--project", str(missing)],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("project must be an existing directory", result.stderr)
        self.assertNotIn("missing-private-project", result.stderr)

        link = self.root / "linked-project"
        link.symlink_to(self.project)
        result = subprocess.run(
            [sys.executable, "-B", str(HERE / "auto_scope.py"),
             "--project", str(link)],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("project must be an existing directory", result.stderr)
        self.assertNotIn("linked-project", result.stderr)
        link.unlink()
        self.assertEqual(snapshot(), before)


if __name__ == "__main__":
    unittest.main()
