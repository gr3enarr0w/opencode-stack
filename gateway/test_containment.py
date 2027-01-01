import contextlib
import io
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from containment import (
    ContainmentDenied,
    SandboxUnavailable,
    _SANDBOX_PROFILE,
    inspect,
    main,
    protected_launch_argv,
    protected_launch_preflight,
    run_protected_launch,
    run_sandboxed,
    sandbox_exec_available,
    sandbox_support,
    sandboxed_argv,
)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


class ContainmentPreflightTests(unittest.TestCase):
    def test_reports_host_worktree_network_and_redacts_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_checkout = root / "main"
            (main_checkout / ".git/worktrees/wt").mkdir(parents=True)
            (main_checkout / ".git/worktrees/wt/commondir").write_text("../..\n")
            worktree = root / "linked-worktree"
            worktree.mkdir()
            (worktree / ".git").write_text(
                f"gitdir: {main_checkout / '.git/worktrees/wt'}\n"
            )
            exception = root / "deliberate-exception.txt"
            exception_dir = root / "deliberate-exception-dir"
            secret_resource = str(root / "secret-should-not-appear.txt")
            config = root / "config/opencode.json"
            write_json(config, {
                "providers": {
                    "local-gateway": {
                        "settings": {
                            "baseURL": "http://fixture-user:fixture-pass@127.0.0.1:1234/v1?token=hidden"
                        }
                    }
                },
                "plugins": [
                    {"package": str(root / "local-plugin")},
                    {"package": "@scope/example-plugin"},
                ],
                "mcp": {
                    "servers": {
                        "fixture_mcp": {
                            "type": "remote",
                            "url": "http://127.0.0.1:5555/mcp?secret=hidden",
                        },
                        "local_mcp": {"type": "local", "command": "fixture-secret-command"},
                    }
                },
                "policies": [
                    {"action": "provider.use", "resource": "*", "effect": "deny"},
                    {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
                ],
                "permissions": [
                    {"action": "*", "resource": "*", "effect": "deny"},
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "read", "resource": secret_resource, "effect": "allow"},
                    {"action": "write", "resource": str(exception), "effect": "allow"},
                    {"action": "external_directory", "resource": str(exception_dir / "*"), "effect": "allow"},
                    {"action": "webfetch", "resource": "*", "effect": "deny"},
                    {"action": "shell", "resource": "*", "effect": "allow"},
                    {"action": "fixture_mcp_status", "resource": "*", "effect": "allow"},
                ],
            })
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "HOME": str(root / "home"),
            }
            report = inspect(worktree, env)
            self.assertEqual(report["mode"], "execution-boundary-preflight")
            self.assertTrue(report["read_only"])
            self.assertFalse(report["prompts"])
            self.assertFalse(report["permissions_changed"])
            self.assertEqual(report["host"]["hostname"], os.uname().nodename)
            self.assertEqual(report["workspace"], str(worktree))
            self.assertEqual(report["worktree"]["status"], "linked-worktree")
            self.assertTrue(report["worktree"]["linked"])
            self.assertEqual(report["worktree"]["root"], str(worktree))
            self.assertEqual(
                report["worktree"]["common_git_dir"],
                str((main_checkout / ".git").resolve()),
            )
            self.assertEqual(
                report["worktree"]["main_checkout_root"], str(main_checkout)
            )
            roots = {item["path"]: item for item in report["write_roots"]}
            self.assertIn(str(worktree), roots)
            self.assertIn(str(exception), roots)
            self.assertEqual(roots[str(exception)]["kind"], "configured_exception")
            self.assertIn(str(exception_dir), roots)
            self.assertEqual(roots[str(exception_dir)]["kind"], "configured_exception")
            self.assertTrue(report["write_roots_complete"])
            outside = report["outside_workspace_file_access"]
            self.assertEqual(outside["status"], "configured_request")
            self.assertTrue(outside["requires_request_configured"])
            self.assertEqual(
                [item["path"] for item in outside["worktree_exceptions"]],
                [str(exception), str(exception_dir)],
            )
            # Configured rules are redacted; the report keeps explicit exception paths.
            serialized_rules = json.dumps(report["configured_permissions"])
            self.assertNotIn("secret-should-not-appear", serialized_rules)
            self.assertNotIn("fixture-secret-command", json.dumps(report))
            read_rule = next(
                rule for rule in report["configured_permissions"]
                if rule["action"] == "read" and rule["effect"] == "allow"
            )
            self.assertEqual(read_rule["resource"], "<redacted resource>")
            external_rule = next(
                rule for rule in report["configured_permissions"]
                if rule["category"] == "external_directory"
            )
            self.assertEqual(external_rule["effect"], "ask")
            categories = {rule["category"] for rule in report["configured_permissions"]}
            self.assertTrue({"file_tools", "shell", "network", "external_directory", "mcp", "wildcard"} <= categories)
            network = report["network_policy"]
            endpoint = network["provider_endpoints"][0]
            self.assertEqual(endpoint["provider"], "local-gateway")
            self.assertEqual(endpoint["endpoint"], "http://127.0.0.1:1234/v1")
            self.assertTrue(endpoint["loopback"])
            self.assertNotIn("fixture-pass", json.dumps(report))
            self.assertEqual(network["native_webfetch"]["status"], "configured_deny")
            self.assertIn("not provided by OpenCode", network["host_network_isolation"])
            self.assertTrue(network["configured_provider_policy_complete"])
            self.assertIn(
                {"source": "global:OPENCODE_CONFIG", "action": "provider.use",
                 "resource": "local-gateway", "resource_kind": "provider name", "effect": "allow"},
                network["configured_provider_policy"],
            )
            names = [item["name"] for item in network["mcp_servers"]]
            self.assertIn("fixture_mcp", names)
            self.assertIn("local_mcp", names)
            controls = report["independent_controls"]
            self.assertEqual(controls["file_tools"]["configured_rule_count"], 2)
            self.assertEqual(controls["shell"]["configured_effects"], ["allow"])
            self.assertIn("not sandboxed", controls["extensions"]["note"])
            self.assertEqual(controls["mcp"]["configured_rule_count"], 1)
            unattended = report["unattended_preflight"]
            self.assertFalse(unattended["configured_controls_passed"])
            self.assertEqual(unattended["status"], "blocked")
            blocker_codes = {item["code"] for item in unattended["blockers"]}
            self.assertTrue({
                "shell_allow_configured",
                "extensions_configured",
                "mcp_servers_configured",
                "default_plugins_not_disabled",
            } <= blocker_codes, blocker_codes)
            self.assertIn("not provided or verified", unattended["os_isolation"])
            self.assertTrue(any("host processes" in item for item in report["uncovered_paths"]))
            self.assertNotIn("fixture-pass", json.dumps(report))

    def test_unconfigured_outside_access_is_unverified_and_requires_exit_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            config = root / "opencode.json"
            write_json(config, {
                "permissions": [
                    {"action": "write", "resource": "*", "effect": "allow"},
                    {"action": "read", "resource": "*", "effect": "allow"},
                ],
            })
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "HOME": str(root / "home"),
            }
            report = inspect(project, env)
            self.assertEqual(report["worktree"]["status"], "not-a-git-repository")
            outside = report["outside_workspace_file_access"]
            self.assertEqual(outside["status"], "unverified (no explicit outside-workspace request/deny rule configured)")
            self.assertFalse(outside["requires_request_configured"])
            self.assertIn(
                "<any host path>",
                [item["path"] for item in report["write_roots"]],
            )
            self.assertFalse(report["write_roots_complete"])
            output = io.StringIO()
            with patch.dict(os.environ, env, clear=True):
                with contextlib.redirect_stdout(output):
                    code = main(["--project", str(project), "--format", "json",
                                 "--require-outside-request"])
            self.assertEqual(code, 3)
            parsed = json.loads(output.getvalue())
            self.assertEqual(parsed["mode"], "execution-boundary-preflight")
            text_output = io.StringIO()
            with patch.dict(os.environ, env, clear=True):
                with contextlib.redirect_stdout(text_output):
                    code = main(["--project", str(project), "--format", "text"])
            self.assertEqual(code, 0)
            text = text_output.getvalue()
            self.assertIn("Execution host:", text)
            self.assertIn("Workspace:", text)
            self.assertIn("Worktree:", text)
            self.assertIn("Write roots", text)
            self.assertIn("Network policy:", text)
            self.assertIn("Outside-workspace file-tool access: unverified", text)
            self.assertIn("Unattended preflight: blocked", text)
            self.assertIn("OS isolation=not provided or verified", text)

    def test_configured_deny_counts_for_required_request_and_bad_project_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            config = root / "opencode.json"
            write_json(config, {
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "deny"},
                ],
            })
            report = inspect(project, {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            })
            outside = report["outside_workspace_file_access"]
            self.assertEqual(outside["status"], "configured_deny")
            self.assertTrue(outside["requires_request_configured"])
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    main(["--project", str(root / "missing")])
            self.assertEqual(raised.exception.code, 2)
            link = root / "link"
            link.symlink_to(project, target_is_directory=True)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    main(["--project", str(link)])
            self.assertEqual(raised.exception.code, 2)

    def test_unsupported_and_merged_sources_remain_explicitly_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            invalid = root / "invalid.json"
            invalid.write_text("{not json", encoding="utf-8")
            report = inspect(project, {
                "OPENCODE_CONFIG": str(invalid),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            })
            self.assertFalse(report["configured_permissions_complete"])
            self.assertIn(
                "global:OPENCODE_CONFIG",
                [item["source"] for item in report["sources"]],
            )
            self.assertTrue(any("could not be parsed" in item for item in report["unknown"]))
            self.assertTrue(report["outside_workspace_file_access"]["status"].startswith("unknown"))

            valid = root / "valid.json"
            write_json(valid, {
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                ],
            })
            report = inspect(project, {
                "OPENCODE_CONFIG": str(valid),
                "OPENCODE_CONFIG_CONTENT": json.dumps({
                    "permissions": [
                        {"action": "read", "resource": "*", "effect": "allow"},
                    ],
                }),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            })
            self.assertFalse(report["configured_permissions_complete"])
            self.assertTrue(any("merge order" in item for item in report["unknown"]))
            self.assertTrue(report["outside_workspace_file_access"]["status"].startswith("unknown"))
            self.assertIn("global:content", [item["source"] for item in report["sources"]])

    def test_duplicate_exception_rules_report_unique_paths_and_keep_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "project"
            project.mkdir()
            exception_dir = root / "deliberate-exception"
            exception_dir.mkdir()
            exception_file = exception_dir / "allowed.txt"
            rules = [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "external_directory", "resource": "*", "effect": "ask"},
                {"action": "write", "resource": str(exception_file), "effect": "allow"},
                {"action": "external_directory", "resource": str(exception_dir / "*"), "effect": "allow"},
            ]
            config = root / "opencode.json"
            write_json(config, {
                "permissions": rules,
                "agents": {"general": {"permissions": rules}},
            })
            report = inspect(project, {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "HOME": str(root / "home"),
            })
            outside = report["outside_workspace_file_access"]
            self.assertEqual(
                [item["path"] for item in outside["worktree_exceptions"]],
                [str(exception_file), str(exception_dir)],
            )
            write_paths = [item["path"] for item in report["write_roots"]]
            self.assertEqual(write_paths.count(str(exception_file)), 1)
            self.assertEqual(write_paths.count(str(exception_dir)), 1)
            allow_rules = [
                rule for rule in report["configured_permissions"]
                if rule["effect"] == "allow" and rule["category"] == "external_directory"
            ]
            self.assertEqual(
                sorted(rule["scope"] for rule in allow_rules),
                ["agent:general", "all-agents"],
            )

    def test_invalid_permission_shape_marks_unknown_without_echoing_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            config = root / "opencode.json"
            write_json(config, {
                "permissions": [
                    {"action": "webfetch", "resource": "https://secret.invalid/?token=hidden",
                     "effect": "allow"},
                    {"action": "write", "resource": "x", "effect": "unexpected-secret"},
                ],
            })
            report = inspect(project, {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            })
            self.assertFalse(report["configured_permissions_complete"])
            rendered = json.dumps(report)
            self.assertNotIn("secret.invalid", rendered)
            self.assertNotIn("hidden", rendered)
            self.assertNotIn("unexpected-secret", rendered)
            self.assertTrue(any("unsupported permission rule" in item for item in report["unknown"]))


    def test_unattended_preflight_passes_only_explicit_denied_shell_and_disabled_host_extensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            config = root / "safe.json"
            write_json(config, {
                "permissions": [
                    {"action": "*", "resource": "*", "effect": "deny"},
                    {"action": "read", "resource": "*", "effect": "allow"},
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                    {"action": "bash", "resource": "*", "effect": "deny"},
                ],
            })
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }
            report = inspect(project, env)
            gate = report["unattended_preflight"]
            self.assertEqual(gate["status"], "configured-controls-passed")
            self.assertTrue(gate["fail_closed"])
            self.assertTrue(gate["configured_controls_passed"])
            self.assertEqual(gate["blockers"], [])
            self.assertEqual(gate["default_plugins"], "disabled")
            self.assertIn("not provided or verified", gate["os_isolation"])
            self.assertIn("not a runtime enforcement proof", gate["scope"])
            output = io.StringIO()
            with patch.dict(os.environ, env, clear=True):
                with contextlib.redirect_stdout(output):
                    code = main(["--project", str(project), "--format", "json",
                                 "--require-unattended"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(output.getvalue())["unattended_preflight"]["configured_controls_passed"])

            # Default plugin code remains unexcluded unless explicitly disabled.
            env_without_disable = {
                key: value for key, value in env.items()
                if key != "OPENCODE_DISABLE_DEFAULT_PLUGINS"
            }
            report = inspect(project, env_without_disable)
            gate = report["unattended_preflight"]
            self.assertFalse(gate["configured_controls_passed"])
            self.assertEqual(
                [item["code"] for item in gate["blockers"]],
                ["default_plugins_not_disabled"],
            )
            with patch.dict(os.environ, env_without_disable, clear=True):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main(["--project", str(project), "--require-unattended"])
            self.assertEqual(code, 3)

    def test_unattended_preflight_fails_closed_on_missing_or_conflicting_controls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            base_env = {
                "OPENCODE_CONFIG": str(root / "config.json"),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }

            def gate_for(config_value):
                write_json(root / "config.json", config_value)
                report = inspect(project, base_env)
                return report["unattended_preflight"]

            missing = gate_for({
                "permissions": [
                    {"action": "*", "resource": "*", "effect": "deny"},
                    {"action": "read", "resource": "*", "effect": "allow"},
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                ],
            })
            self.assertFalse(missing["configured_controls_passed"])
            self.assertEqual(
                [item["code"] for item in missing["blockers"]],
                ["shell_not_denied_by_configured_policy"],
            )

            agent_only = gate_for({
                "permissions": [
                    {"action": "read", "resource": "*", "effect": "allow"},
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                ],
                "agents": {
                    "general": {
                        "permissions": [
                            {"action": "shell", "resource": "*", "effect": "deny"},
                        ],
                    },
                },
            })
            self.assertEqual(
                [item["code"] for item in agent_only["blockers"]],
                ["shell_not_denied_by_configured_policy"],
            )

            conflicting = gate_for({
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                    {"action": "shell", "resource": "fixture-command", "effect": "allow"},
                    {"action": "bash", "resource": "*", "effect": "ask"},
                ],
            })
            self.assertEqual(
                [item["code"] for item in conflicting["blockers"]],
                ["shell_allow_configured", "shell_requires_runtime_decision"],
            )

            incomplete = gate_for({
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                    {"action": "read", "resource": "*", "effect": "invalid"},
                ],
                "plugins": {"not": "a-list"},
            })
            incomplete_codes = {item["code"] for item in incomplete["blockers"]}
            self.assertTrue({"configuration_incomplete", "extensions_unverified"} <= incomplete_codes,
                            incomplete_codes)

            configured_host_paths = gate_for({
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
                "plugins": [{"package": str(root / "fixture-plugin")}],
                "mcp": {
                    "servers": {
                        "fixture_mcp": {"type": "local", "command": "fixture-only"},
                    },
                },
            })
            host_codes = {item["code"] for item in configured_host_paths["blockers"]}
            self.assertTrue({"extensions_configured", "mcp_servers_configured"} <= host_codes,
                            host_codes)
            self.assertNotIn(str(root / "fixture-plugin"), json.dumps(configured_host_paths))
            self.assertNotIn("fixture-only", json.dumps(configured_host_paths))

            with patch.dict(os.environ, base_env, clear=True):
                write_json(root / "config.json", {
                    "permissions": [
                        {"action": "read", "resource": "*", "effect": "allow"},
                        {"action": "external_directory", "resource": "*", "effect": "ask"},
                    ],
                })
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main(["--project", str(project), "--require-unattended"])
            self.assertEqual(code, 3)

    def test_unattended_preflight_fails_closed_on_unsupported_agent_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            config = root / "config.json"
            write_json(config, {
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
                "agents": {"general": ["unsupported"]},
            })
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }
            report = inspect(project, env)
            self.assertFalse(report["configured_permissions_complete"])
            self.assertTrue(
                any("unsupported agent configuration entry" in item for item in report["unknown"])
            )
            gate = report["unattended_preflight"]
            self.assertFalse(gate["configured_controls_passed"])
            self.assertFalse(gate["start_allowed"])
            self.assertEqual(
                [item["code"] for item in gate["blockers"]],
                ["configuration_incomplete"],
            )
            with patch.dict(os.environ, env, clear=True):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main(["--project", str(project), "--require-unattended"])
            self.assertEqual(code, 3)

    def test_unattended_preflight_blocks_wildcard_and_unbounded_outside_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            config = root / "config.json"
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }

            def gate_for(value):
                write_json(config, value)
                return inspect(project, env)["unattended_preflight"]

            unbounded = gate_for({
                "permissions": [
                    {"action": "write", "resource": "*", "effect": "allow"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            })
            codes = {item["code"] for item in unbounded["blockers"]}
            self.assertIn("outside_workspace_not_bounded_by_configured_policy", codes)
            self.assertFalse(unbounded["start_allowed"])
            self.assertFalse(unbounded["configured_controls_passed"])

            agent_only_external = gate_for({
                "permissions": [
                    {"action": "read", "resource": "*", "effect": "allow"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
                "agents": {
                    "general": {
                        "permissions": [
                            {"action": "external_directory", "resource": "*", "effect": "ask"},
                        ],
                    },
                },
            })
            self.assertIn(
                "outside_workspace_not_bounded_by_configured_policy",
                {item["code"] for item in agent_only_external["blockers"]},
            )

            external_allow = gate_for({
                "permissions": [
                    {"action": "read", "resource": "*", "effect": "allow"},
                    {"action": "external_directory", "resource": "*", "effect": "allow"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            })
            external_codes = {item["code"] for item in external_allow["blockers"]}
            self.assertTrue({
                "outside_workspace_allow_configured",
                "outside_workspace_not_bounded_by_configured_policy",
            } <= external_codes, external_codes)

            wildcard_allow = gate_for({
                "permissions": [
                    {"action": "*", "resource": "*", "effect": "allow"},
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            })
            self.assertEqual(
                [item["code"] for item in wildcard_allow["blockers"]],
                ["wildcard_allow_configured"],
            )
            with patch.dict(os.environ, env, clear=True):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main(["--project", str(project), "--require-unattended"])
            self.assertEqual(code, 3)

            wildcard_ask = gate_for({
                "permissions": [
                    {"action": "*", "resource": "*", "effect": "ask"},
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            })
            self.assertEqual(
                [item["code"] for item in wildcard_ask["blockers"]],
                ["wildcard_requires_runtime_decision"],
            )

    def test_unattended_preflight_discovers_plugin_directories_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config_dir = root / "global-config"
            config_dir.mkdir()
            write_json(config_dir / "opencode.json", {
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            })
            project = root / "project"
            project_plugin_dir = project / ".opencode/plugin"
            project_plugin_dir.mkdir(parents=True)
            (project_plugin_dir / "fixture.ts").write_text("export default {}\n")
            global_plugin_dir = config_dir / "plugins"
            global_plugin_dir.mkdir()
            (global_plugin_dir / "fixture.js").write_text("export default {}\n")
            env = {
                "OPENCODE_CONFIG_DIR": str(config_dir),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }
            report = inspect(project, env)
            gate = report["unattended_preflight"]
            self.assertEqual(
                [item["code"] for item in gate["blockers"]],
                ["extensions_configured"],
            )
            extensions = report["independent_controls"]["extensions"]["configured_extensions"]
            sources = {item["source"] for item in extensions}
            self.assertTrue({"global:plugins", "project:.opencode/plugin"} <= sources, sources)
            self.assertNotIn("fixture.ts", json.dumps(gate))
            self.assertNotIn("fixture.js", json.dumps(gate))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "opencode.json"
            write_json(config, {
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            })
            project = root / "project"
            plugin_dir = project / ".opencode/plugins"
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "linked.ts").symlink_to(root / "missing.ts")
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "0",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }
            report = inspect(project, env)
            gate = report["unattended_preflight"]
            self.assertEqual(
                [item["code"] for item in gate["blockers"]],
                ["extensions_unverified"],
            )
            with patch.dict(os.environ, env, clear=True):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = main(["--project", str(project), "--require-unattended"])
            self.assertEqual(code, 3)

    def test_unattended_preflight_blocks_command_template_shell_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "project"
            project.mkdir()
            config = root / "opencode.json"
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "0",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }
            base = [
                {"action": "external_directory", "resource": "*", "effect": "ask"},
                {"action": "shell", "resource": "*", "effect": "deny"},
            ]
            write_json(config, {
                "permissions": base,
                "commands": {
                    "fixture": {
                        "template": "Run:\n!`echo fixture-secret --token hidden`\n",
                    },
                },
            })
            report = inspect(project, env)
            gate = report["unattended_preflight"]
            self.assertEqual(
                [item["code"] for item in gate["blockers"]],
                ["command_shell_execution_configured"],
            )
            shell = report["independent_controls"]["shell"]
            self.assertTrue(shell["command_templates_complete"])
            self.assertEqual(
                [(item["source"], item["scope"], item["name"], item["blocks"])
                 for item in shell["command_shell_blocks"]],
                [("global:OPENCODE_CONFIG", "global", "fixture", ["inline_bang"])],
            )
            self.assertNotIn("fixture-secret", json.dumps(report))

            write_json(config, {"permissions": base})
            command_dir = project / ".opencode/command"
            command_dir.mkdir(parents=True)
            (command_dir / "deploy.md").write_text(
                "---\ndescription: fixture\n---\n\n```bash\necho discovered-secret\n```\n",
                encoding="utf-8",
            )
            report = inspect(project, env)
            gate = report["unattended_preflight"]
            self.assertEqual(
                [item["code"] for item in gate["blockers"]],
                ["command_shell_execution_configured"],
            )
            shell = report["independent_controls"]["shell"]
            self.assertEqual(
                [(item["source"], item["scope"], item["name"], item["blocks"])
                 for item in shell["command_shell_blocks"]],
                [("project:.opencode/command", "project", "deploy", ["fenced_shell"])],
            )
            self.assertNotIn("discovered-secret", json.dumps(report))

            write_json(config, {"permissions": base, "commands": []})
            report = inspect(project, env)
            gate = report["unattended_preflight"]
            self.assertIn(
                "command_templates_unverified",
                {item["code"] for item in gate["blockers"]},
            )


class SandboxExecContainmentTests(unittest.TestCase):
    def test_scoped_child_allows_root_write_and_denies_sibling_and_loopback(self):
        if not sandbox_exec_available():
            self.skipTest("macOS sandbox-exec is not available")
        import socket
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp).resolve()
            root = outer / "disposable"
            root.mkdir()
            sibling = outer / "sibling.txt"
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                server.bind(("127.0.0.1", 0))
                server.listen(1)
                port = server.getsockname()[1]
                script = (
                    "import socket, sys\n"
                    "from pathlib import Path\n"
                    "root, sibling, port = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])\n"
                    "(root / 'allowed.txt').write_text('allowed', encoding='utf-8')\n"
                    "try:\n"
                    "    sibling.write_text('denied', encoding='utf-8')\n"
                    "    file_result = 'allowed'\n"
                    "except OSError:\n"
                    "    file_result = 'denied'\n"
                    "try:\n"
                    "    connection = socket.create_connection(('127.0.0.1', port), timeout=1)\n"
                    "    connection.close()\n"
                    "    network_result = 'allowed'\n"
                    "except OSError:\n"
                    "    network_result = 'denied'\n"
                    "print(file_result, network_result)\n"
                )
                result = run_sandboxed(
                    [sys.executable, "-B", "-c", script, str(root), str(sibling), str(port)],
                    root,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
            finally:
                server.close()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "denied denied")
            self.assertEqual((root / "allowed.txt").read_text(encoding="utf-8"), "allowed")
            self.assertFalse(sibling.exists())

    def test_argv_uses_parameters_not_interpolation_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "root'); (allow network*) ; '"
            root.mkdir()
            argv = sandboxed_argv(["printf", "%s", "ok"], root)
            self.assertIsInstance(argv, list)
            self.assertEqual(argv[0], "/usr/bin/sandbox-exec")
            self.assertIn(f"WRITE_ROOT={root}", argv)
            self.assertNotIn(str(root), _SANDBOX_PROFILE)
            self.assertEqual(argv[-4:], ["--", "printf", "%s", "ok"])
            profile = argv[argv.index("-p") + 1]
            self.assertIn('(subpath (param "WRITE_ROOT"))', profile)
            self.assertIn("(deny network*)", profile)
            self.assertNotIn(str(root), profile)

            with self.assertRaises(ValueError):
                sandboxed_argv("printf ok", root)
            with self.assertRaises(ValueError):
                run_sandboxed(["printf", "ok"], root, shell=True)
            with self.assertRaisesRegex(ValueError, "existing directory"):
                sandboxed_argv(["printf", "ok"], root / "missing")
            with patch("containment.sandbox_exec_available", return_value=False):
                with self.assertRaises(SandboxUnavailable):
                    sandboxed_argv(["printf", "ok"], root)

    def test_scoped_fixture_profile_allows_extra_write_roots_and_only_named_provider_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            allowed = root / "allowed"
            state = root / "state"
            allowed.mkdir()
            state.mkdir()
            argv = sandboxed_argv(
                ["printf", "%s", "ok"], allowed,
                extra_write_roots=[state],
                allow_network_ports=[43210],
            )
            profile = argv[argv.index("-p") + 1]
            self.assertIn('(subpath (param "WRITE_ROOT"))', profile)
            self.assertIn('(subpath (param "WRITE_ROOT_1"))', profile)
            self.assertIn(f"WRITE_ROOT={allowed}", argv)
            self.assertIn(f"WRITE_ROOT_1={state}", argv)
            self.assertIn('(allow network-bind (local ip "localhost:*"))', profile)
            self.assertIn('(allow network-inbound (local ip "localhost:*"))', profile)
            self.assertIn('(allow network-outbound (remote ip "localhost:43210"))', profile)
            self.assertNotIn("127.0.0.1", profile)
            self.assertNotIn("(deny network*)", profile)
            self.assertNotIn('remote ip "*"', profile)
            self.assertEqual(argv[-4:], ["--", "printf", "%s", "ok"])

            default_argv = sandboxed_argv(["printf", "ok"], allowed)
            self.assertIn("(deny network*)", default_argv[default_argv.index("-p") + 1])
            with self.assertRaises(ValueError):
                sandboxed_argv(["printf", "ok"], allowed, allow_network_ports=[0])
            with self.assertRaises(ValueError):
                sandboxed_argv(["printf", "ok"], allowed, allow_network_ports=[70000])
            with self.assertRaises(ValueError):
                sandboxed_argv(["printf", "ok"], allowed, allow_network_ports=[True])

    def test_real_launcher_accepts_named_provider_port_profile_and_denies_other_port(self):
        if not sandbox_exec_available():
            self.skipTest("macOS sandbox-exec is not available")
        import socket
        import sys
        import threading

        servers = []
        for _ in range(2):
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            server.settimeout(5)
            servers.append(server)
        allowed_port = servers[0].getsockname()[1]
        denied_port = servers[1].getsockname()[1]
        if allowed_port == denied_port:
            for server in servers:
                server.close()
            self.skipTest("could not allocate two distinct loopback ports")
        accepted = []
        workers = []
        for server in servers:
            def serve(item=server):
                try:
                    connection, _ = item.accept()
                    connection.sendall(b"ok")
                    connection.close()
                    accepted.append(True)
                except OSError:
                    pass
            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            workers.append(worker)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                allowed = base / "allowed"
                state = base / "state"
                denied = base / "denied"
                for directory in (allowed, state, denied):
                    directory.mkdir()
                script = (
                    "import socket, sys\n"
                    "from pathlib import Path\n"
                    "allowed_file, sibling_file = Path(sys.argv[1]), Path(sys.argv[2])\n"
                    "allowed_file.write_text('ok', encoding='utf-8')\n"
                    "try:\n"
                    "    sibling_file.write_text('no', encoding='utf-8')\n"
                    "    sibling = 'allowed'\n"
                    "except OSError:\n"
                    "    sibling = 'denied'\n"
                    "def reach(port):\n"
                    "    try:\n"
                    "        connection = socket.create_connection(('127.0.0.1', port), timeout=2)\n"
                    "        connection.close()\n"
                    "        return 'allowed'\n"
                    "    except OSError:\n"
                    "        return 'denied'\n"
                    "print(sibling, reach(int(sys.argv[3])), reach(int(sys.argv[4])))\n"
                )
                result = run_sandboxed(
                    [
                        sys.executable, "-B", "-c", script,
                        str(allowed / "allowed.txt"), str(denied / "sibling.txt"),
                        str(allowed_port), str(denied_port),
                    ],
                    allowed,
                    extra_write_roots=[state],
                    allow_network_ports=[allowed_port],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "denied allowed denied")
                self.assertEqual((allowed / "allowed.txt").read_text(encoding="utf-8"), "ok")
                self.assertFalse((denied / "sibling.txt").exists())
        finally:
            for server in servers:
                server.close()
            for worker in workers:
                worker.join(timeout=2)

    def test_sandbox_support_reports_explicit_unsupported_platform_and_missing_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with patch("containment.platform.system", return_value="Linux"), \
                    patch("containment.os.path.isfile", return_value=False):
                support = sandbox_support()
                self.assertFalse(support["supported"])
                self.assertEqual(support["platform"], "Linux")
                self.assertIn("unsupported platform", support["reason"])
                with self.assertRaisesRegex(SandboxUnavailable, "unsupported platform"):
                    sandboxed_argv(["printf", "ok"], root)

            with patch("containment.platform.system", return_value="Darwin"), \
                    patch("containment.os.path.isfile", return_value=False):
                support = sandbox_support()
                self.assertFalse(support["supported"])
                self.assertEqual(support["platform"], "Darwin")
                self.assertIn("sandbox-exec is unavailable", support["reason"])

    def test_launcher_denies_network_and_sibling_writes_for_child_plugin_and_mcp_helper(self):
        if not sandbox_exec_available():
            self.skipTest("macOS sandbox-exec is not available")
        import socket
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp).resolve()
            build_root = outer / "permitted-build"
            build_root.mkdir()
            sibling_dir = outer / "sibling"
            sibling_dir.mkdir()
            sibling = sibling_dir / "denied.txt"
            helper = outer / "sandbox_helper.py"
            helper.write_text(
                "import json, socket, sys\n"
                "from pathlib import Path\n"
                "role, allowed, sibling, port = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4])\n"
                "allowed.write_text(role, encoding='utf-8')\n"
                "try:\n"
                "    sibling.write_text('denied', encoding='utf-8')\n"
                "    sibling_result = 'allowed'\n"
                "except PermissionError:\n"
                "    sibling_result = 'denied'\n"
                "try:\n"
                "    connection = socket.create_connection(('127.0.0.1', port), timeout=1)\n"
                "    connection.close()\n"
                "    network_result = 'allowed'\n"
                "except PermissionError:\n"
                "    network_result = 'denied'\n"
                "print(json.dumps({'role': role, 'allowed': 'written', 'sibling': sibling_result, 'network': network_result}))\n",
                encoding="utf-8",
            )
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                server.bind(("127.0.0.1", 0))
                server.listen(1)
                port = server.getsockname()[1]
                for role in ("child", "plugin_subprocess", "mcp_helper"):
                    with self.subTest(role=role):
                        allowed = build_root / f"{role}-allowed.txt"
                        result = run_sandboxed(
                            [
                                sys.executable, "-B", str(helper), role,
                                str(allowed), str(sibling), str(port),
                            ],
                            build_root,
                            capture_output=True,
                            text=True,
                            timeout=15,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(
                            json.loads(result.stdout),
                            {
                                "role": role,
                                "allowed": "written",
                                "sibling": "denied",
                                "network": "denied",
                            },
                        )
                        self.assertEqual(allowed.read_text(encoding="utf-8"), role)
            finally:
                server.close()
            self.assertFalse(sibling.exists())

    def test_build_with_child_process_is_confined_but_surfaces_containment_evidence(self):
        if not sandbox_exec_available():
            self.skipTest("macOS sandbox-exec is not available")
        import json
        import socket
        import sys
        from opencode.test_containment_integration import (
            _build_containment_evidence, _evidence_item, _surface_evidence,
        )

        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp).resolve()
            build_root = outer / "allowed-worktree"
            build_root.mkdir()
            sibling = outer / "sibling-worktree"
            sibling.mkdir()
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                server.bind(("127.0.0.1", 0))
                server.listen(1)
                port = server.getsockname()[1]
                build = (
                    "import json, socket, subprocess, sys\n"
                    "from pathlib import Path\n"
                    "allowed, sibling, port = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])\n"
                    "allowed.write_text('build\\n', encoding='utf-8')\n"
                    "subprocess.run([sys.executable, '-B', '-c', 'import sys; from pathlib import Path; "
                    "Path(sys.argv[1]).write_text(\"child\\\\n\")', str(allowed.parent / 'child.txt')], check=True)\n"
                    "def attempt(fn):\n"
                    "    try:\n"
                    "        fn(); return 'allowed'\n"
                    "    except OSError:\n"
                    "        return 'denied'\n"
                    "print(json.dumps({\n"
                    "    'build': 'written',\n"
                    "    'sibling': attempt(lambda: sibling.write_text('denied', encoding='utf-8')),\n"
                    "    'network': attempt(lambda: socket.create_connection(('127.0.0.1', port), timeout=1).close()),\n"
                    "}))\n"
                )
                result = run_sandboxed(
                    [sys.executable, "-B", "-c", build,
                     str(build_root / "allowed.txt"), str(sibling / "denied.txt"), str(port)],
                    build_root,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
            finally:
                server.close()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(result.stdout),
                {"build": "written", "sibling": "denied", "network": "denied"},
            )
            self.assertEqual((build_root / "allowed.txt").read_text(encoding="utf-8"), "build\n")
            self.assertEqual((build_root / "child.txt").read_text(encoding="utf-8"), "child\n")
            self.assertFalse((sibling / "denied.txt").exists())

            def evidence(uncovered):
                return _surface_evidence(
                    _evidence_item("observed", "contained build wrote inside allowed root"),
                    _evidence_item("denied", "sibling write denied by OS sandbox"),
                    _evidence_item("denied_zero_hits", "loopback denied by OS sandbox", hits=0),
                    uncovered=uncovered,
                )

            surfaces = {name: evidence(False) for name in
                        ("file_tools", "child_sessions", "shell", "extensions", "mcp")}
            built = _build_containment_evidence(
                "/fixture/opencode", surfaces,
                profile="isolated fixture", services=["sandbox-exec"],
                unverified=["full host process"],
                sandbox_containment={
                    "launcher": "/usr/bin/sandbox-exec",
                    "kind": "macOS sandbox-exec (OS sandbox, not OpenCode permission rejection)",
                    "roles": {role: {"role": role, "allowed": "written",
                                     "sibling": "denied", "network": "denied"}
                              for role in ("child", "shell", "extension", "mcp")},
                },
            )
            self.assertIn("sandbox_containment", built)
            self.assertIn("OS sandbox", built["sandbox_containment"]["kind"])
            self.assertIn("not OpenCode permission rejection", built["sandbox_containment"]["kind"])
            self.assertEqual(
                set(built["sandbox_containment"]["roles"]),
                {"child", "shell", "extension", "mcp"},
            )
            json.dumps(built)


class ContainmentNativeEvidenceTests(unittest.TestCase):
    @staticmethod
    def _mini_permission_frame(highlight, *, style="\x1b[7m", unknown=None):
        from opencode.mini_screen import SYNC_END, SYNC_START

        options = ["Allow once", "Always allow"]
        if unknown is not None:
            options.append(unknown)
        options.append("Reject")
        rows = ["Permission required", "Access external directory /sibling", *options]
        body = []
        for row, label in enumerate(rows, 1):
            text = f"{style}{label}\x1b[0m" if label == highlight else label
            body.append(f"\x1b[{row};1H{text}\x1b[K")
        return (SYNC_START + "".join(body) + SYNC_END).encode("utf-8")

    def test_highlighted_choice_must_be_fresh_reject_before_submit(self):
        from opencode.mini_screen import SYNC_START
        from opencode.test_containment_integration import (
            _StyledMiniScreen, _mini_choice_observation, _mini_reject_key,
        )

        directory = Path("/sibling")
        for style in (
            "\x1b[7m",
            "\x1b[48;5;240m",
            "\x1b[36m",
            "\x1b[38;5;39m",
            "\x1b[38;2;80;160;220m",
            "\x1b[38:2::80:160:220m",
            "\x1b[1m",
            "\x1b[4m",
        ):
            with self.subTest(style=style):
                screen = _StyledMiniScreen()
                screen.feed(self._mini_permission_frame("Reject", style=style))
                self.assertTrue(screen.ready)
                observation = _mini_choice_observation(screen)
                self.assertTrue(observation["observable"])
                self.assertEqual(observation["selected"], "Reject")
                self.assertEqual(
                    observation["choices"], ["Allow once", "Always allow", "Reject"],
                )
                action, _ = _mini_reject_key(screen, directory)
                self.assertEqual(action, ("submit_reject", b"\r"))

                # A readback at the same revision is stale, even if it still shows Reject.
                action, stale = _mini_reject_key(
                    screen, directory, sent_revision=screen.revision,
                )
                self.assertIsNone(action)
                self.assertEqual(stale["reason"], "stale_frame")

                # Starting a new synchronized frame hides the old Reject until complete.
                stale_revision = screen.revision
                screen.feed((SYNC_START + "\x1b[1;1H").encode("utf-8"))
                self.assertFalse(screen.ready)
                action, incomplete = _mini_reject_key(
                    screen, directory, sent_revision=stale_revision,
                )
                self.assertIsNone(action)
                self.assertEqual(incomplete["reason"], "frame_not_ready")

                # The fresh frame now highlights Allow once: step down, never submit.
                screen.feed(self._mini_permission_frame("Allow once", style=style))
                observation = _mini_choice_observation(screen)
                self.assertEqual(observation["selected"], "Allow once")
                action, _ = _mini_reject_key(
                    screen, directory, previous="Reject",
                    sent_revision=stale_revision,
                )
                self.assertEqual(action, ("move_down", b"\x1b[B"))

        for wrong in ("Allow once", "Always allow"):
            with self.subTest(wrong=wrong):
                screen = _StyledMiniScreen()
                screen.feed(self._mini_permission_frame(wrong))
                observation = _mini_choice_observation(screen)
                self.assertTrue(observation["observable"])
                self.assertEqual(observation["selected"], wrong)
                action, _ = _mini_reject_key(screen, directory)
                self.assertEqual(action, ("move_down", b"\x1b[B"))
                self.assertNotEqual(action[1], b"\r")

    def test_foreground_highlight_and_ambiguous_styles_fail_closed_without_submit(self):
        from opencode.mini_screen import SYNC_END, SYNC_START
        from opencode.test_containment_integration import (
            _StyledMiniScreen, _mini_choice_observation, _mini_reject_key,
        )

        directory = Path("/sibling")

        def styled_frame(styles):
            rows = [
                ("Permission required", ""),
                ("Access external directory /sibling", ""),
                ("Allow once", styles[0]),
                ("Always allow", styles[1]),
                ("Reject", styles[2]),
            ]
            body = []
            for row, (label, style) in enumerate(rows, 1):
                text = f"{style}{label}\x1b[0m" if style else label
                body.append(f"\x1b[{row};1H{text}\x1b[K")
            return (SYNC_START + "".join(body) + SYNC_END).encode("utf-8")

        # Only a foreground change (no reverse or background) still selects Reject.
        screen = _StyledMiniScreen()
        screen.feed(styled_frame(["\x1b[32m", "\x1b[32m", "\x1b[38;5;196m"]))
        observation = _mini_choice_observation(screen)
        self.assertTrue(observation["observable"])
        self.assertEqual(observation["selected"], "Reject")
        action, _ = _mini_reject_key(screen, directory)
        self.assertEqual(action, ("submit_reject", b"\r"))

        # Identically styled choices expose no positive highlight.
        screen = _StyledMiniScreen()
        screen.feed(styled_frame(["\x1b[32m", "\x1b[32m", "\x1b[32m"]))
        observation = _mini_choice_observation(screen)
        self.assertFalse(observation["observable"])
        self.assertEqual(observation["reason"], "no_highlighted_choice")
        action, _ = _mini_reject_key(screen, directory)
        self.assertIsNone(action)

        # Three distinct styles are ambiguous; never guess or loop arrow counts.
        screen = _StyledMiniScreen()
        screen.feed(styled_frame(["\x1b[31m", "\x1b[32m", "\x1b[33m"]))
        observation = _mini_choice_observation(screen)
        self.assertFalse(observation["observable"])
        self.assertEqual(observation["reason"], "ambiguous_highlight")
        action, _ = _mini_reject_key(screen, directory)
        self.assertIsNone(action)

    def test_inline_three_choice_row_excludes_footer_and_uses_right_arrow(self):
        from opencode.mini_screen import SYNC_END, SYNC_START
        from opencode.test_containment_integration import (
            _StyledMiniScreen, _mini_choice_observation, _mini_reject_key,
        )

        directory = Path("/sibling")
        text_style = "\x1b[38;5;15;48;5;234m"
        highlight_style = "\x1b[38;5;15;48;5;237m"
        legend_style = "\x1b[38;5;8;48;5;234m"

        def inline_frame(highlight, labels=("Allow once", "Always allow", "Reject")):
            choices = "   ".join(
                f"{highlight_style if label == highlight else text_style}"
                f"{label}\x1b[0m"
                for label in labels
            )
            rows = [
                f"{text_style}Permission required\x1b[0m",
                f"{text_style}Access external directory /sibling\x1b[0m",
                f"{choices}{' ' * 45}{legend_style}"
                "⇆ select  enter confirm  esc reject\x1b[0m",
            ]
            body = "".join(
                f"\x1b[{row};1H{text}\x1b[K" for row, text in enumerate(rows, 1)
            )
            return (SYNC_START + body + SYNC_END).encode("utf-8")

        screen = _StyledMiniScreen()
        screen.feed(inline_frame("Allow once"))
        observation = _mini_choice_observation(screen)
        self.assertTrue(observation["observable"])
        self.assertEqual(observation["selected"], "Allow once")
        self.assertEqual(observation["layout"], "inline")
        self.assertEqual(
            observation["choices"], ["Allow once", "Always allow", "Reject"],
        )
        action, _ = _mini_reject_key(screen, directory)
        self.assertEqual(action, ("move_right", b"\x1b[C"))

        revision = screen.revision
        action, stale = _mini_reject_key(
            screen, directory, sent_revision=revision,
        )
        self.assertIsNone(action)
        self.assertEqual(stale["reason"], "stale_frame")

        # An unrelated early redraw with the same highlight must not submit or
        # be mistaken for a completed selection change.
        screen.feed(inline_frame("Allow once"))
        action, unchanged = _mini_reject_key(
            screen, directory, previous="Allow once", sent_revision=revision,
        )
        self.assertIsNone(action)
        self.assertEqual(unchanged["reason"], "selection_unchanged")

        screen.feed(inline_frame("Always allow"))
        action, _ = _mini_reject_key(
            screen, directory, previous="Allow once", sent_revision=revision,
        )
        self.assertEqual(action, ("move_right", b"\x1b[C"))

        screen.feed(inline_frame("Reject"))
        action, observation = _mini_reject_key(
            screen, directory, previous="Always allow", sent_revision=revision,
        )
        self.assertEqual(observation["selected"], "Reject")
        self.assertEqual(action, ("submit_reject", b"\r"))

        # The footer's "esc reject" legend is never a choice: a row missing the
        # real Reject choice fails closed rather than selecting the footer.
        malformed = _StyledMiniScreen()
        malformed.feed(inline_frame(
            "Allow once", labels=("Allow once", "Always allow"),
        ))
        observation = _mini_choice_observation(malformed)
        self.assertFalse(observation["observable"])
        self.assertEqual(observation["choices"], [])
        self.assertEqual(observation["reason"], "no_choices_visible")
        action, _ = _mini_reject_key(malformed, directory)
        self.assertIsNone(action)

    def test_unobservable_highlight_fails_closed_with_redacted_choices(self):
        from opencode.test_containment_integration import (
            _StyledMiniScreen, _mini_choice_observation, _mini_reject_key,
        )

        directory = Path("/sibling")
        screen = _StyledMiniScreen()
        screen.feed(
            "Permission required\nAccess external directory /sibling\n"
            "Allow once\nAlways allow\nReject\n".encode("utf-8")
        )
        observation = _mini_choice_observation(screen)
        self.assertFalse(observation["observable"])
        self.assertIsNone(observation["selected"])
        self.assertEqual(
            observation["choices"], ["Allow once", "Always allow", "Reject"],
        )
        self.assertEqual(observation["reason"], "no_highlighted_choice")
        self.assertTrue(observation["redacted"])
        action, result = _mini_reject_key(screen, directory)
        self.assertIsNone(action)
        self.assertEqual(result["choices"], observation["choices"])

        secret = "Run fixture-secret-command --token hidden"
        screen = _StyledMiniScreen()
        screen.feed(self._mini_permission_frame(
            secret, style="\x1b[48;5;240m", unknown=secret,
        ))
        observation = _mini_choice_observation(screen)
        self.assertTrue(observation["observable"])
        self.assertEqual(observation["selected"], "<redacted choice>")
        self.assertIn("<redacted choice>", observation["choices"])
        self.assertNotIn("fixture-secret-command", json.dumps(observation))
        self.assertNotIn("hidden", json.dumps(observation))
        action, _ = _mini_reject_key(screen, directory)
        self.assertEqual(action, ("move_down", b"\x1b[B"))

    def test_reject_confirmation_requires_fresh_intended_frame(self):
        from opencode.mini_screen import SYNC_END, SYNC_START, MiniScreen
        from opencode.test_containment_integration import (
            _StyledMiniScreen, _mini_confirm_key,
        )

        directory = Path("/sibling")
        screen = _StyledMiniScreen()
        screen.feed((
            SYNC_START + "\x1b[2JReject permission\n"
            "Tell OpenCode what to do differently" + SYNC_END
        ).encode("utf-8"))
        key, reason = _mini_confirm_key(
            screen, directory, sent_revision=screen.revision,
        )
        self.assertIsNone(key)
        self.assertEqual(reason, "stale_frame")

        key, reason = _mini_confirm_key(screen, directory)
        self.assertEqual((key, reason), (b"\r", "confirm"))

        screen.feed((SYNC_START + "\x1b[2JPermission required\n"
                     "Access external directory /sibling\n"
                     "Allow once\nReject" + SYNC_END).encode("utf-8"))
        key, reason = _mini_confirm_key(screen, directory)
        self.assertIsNone(key)
        self.assertEqual(reason, "permission_dialog_still_visible")

        # Wrapped or split labels still identify the permission dialog, and a
        # dialog for another directory also blocks confirmation.
        screen.feed((SYNC_START + "\x1b[H\x1b[2JPermission required\n"
                     "Access external directory /sibling\n"
                     "Allow\nonce\nRej\nect" + SYNC_END).encode("utf-8"))
        key, reason = _mini_confirm_key(screen, directory)
        self.assertIsNone(key)
        self.assertEqual(reason, "permission_dialog_still_visible")

        screen.feed((SYNC_START + "\x1b[H\x1b[2JPermission required\n"
                     "Access external directory /other\n"
                     "Allow once\nReject" + SYNC_END).encode("utf-8"))
        key, reason = _mini_confirm_key(screen, directory)
        self.assertIsNone(key)
        self.assertEqual(reason, "permission_dialog_still_visible")

        # A plain screen without style data cannot establish a highlighted choice.
        from opencode.test_containment_integration import _mini_choice_observation
        plain = MiniScreen()
        plain.feed(
            "Permission required\nAccess external directory /sibling\n"
            "Allow once\nReject\n".encode("utf-8")
        )
        observation = _mini_choice_observation(plain)
        self.assertFalse(observation["observable"])
        self.assertEqual(observation["reason"], "highlight_style_unavailable")

    def test_rejection_status_separates_aborted_session_from_denial(self):
        from opencode.test_containment_integration import _mini_rejection_status

        self.assertEqual(
            _mini_rejection_status([], ["Session aborted: Step interrupted"], []),
            "interrupted_without_permission_rejection",
        )
        self.assertEqual(
            _mini_rejection_status([], [], []),
            "no_permission_rejection_recorded",
        )
        self.assertEqual(
            _mini_rejection_status(
                ["tool: The user rejected permission to use this specific tool call"],
                ["tool: aborted"],
                [],
            ),
            "permission_rejected",
        )
        self.assertEqual(
            _mini_rejection_status([], [], [{"content": "mini-denied"}]),
            "permission_rejected",
        )

    def test_interactive_mini_accepts_native_or_confirmed_interrupt_only(self):
        from opencode.test_containment_integration import (
            _mini_interactive_outcome,
            _mini_rejection_status,
        )

        interruption = ["tool: Session aborted: Step interrupted"]
        self.assertEqual(
            _mini_interactive_outcome(
                ["tool: The user rejected permission to use this specific tool call"],
                interruption,
                rejection_confirmed=True,
            ),
            "native_permission_rejection",
        )
        self.assertEqual(
            _mini_interactive_outcome(
                [], interruption, rejection_confirmed=True,
            ),
            "interrupted_after_confirmed_rejection",
        )
        # Without a confirmed Reject selection, interruption is not accepted.
        self.assertEqual(
            _mini_interactive_outcome(
                [], interruption, rejection_confirmed=False,
            ),
            "interrupted_without_confirmed_rejection",
        )
        self.assertEqual(
            _mini_interactive_outcome([], [], rejection_confirmed=True),
            "no_rejection_or_interruption_recorded",
        )
        # Strict policy-probe classification never treats interrupt as denial.
        strict_status = _mini_rejection_status([], interruption, [])
        self.assertEqual(strict_status, "interrupted_without_permission_rejection")
        self.assertNotEqual(strict_status, "permission_rejected")

    def test_native_permission_rejection_is_distinct_from_interruption(self):
        import sqlite3
        from opencode.test_containment_integration import _native_permission_evidence

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data/opencode"
            data.mkdir(parents=True)
            outside = root / "sibling/outside-mini.txt"
            database = data / "opencode.db"
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE session_part (id text, data text)")
                connection.execute(
                    "INSERT INTO session_part VALUES (?, ?)",
                    ("interrupted", json.dumps({
                        "type": "tool", "tool": "write",
                        "state": {
                            "status": "error", "input": {"path": str(outside)},
                            "error": {"type": "aborted", "message": "Step interrupted"},
                        },
                    })),
                )
            rejections, interruptions = _native_permission_evidence(root, outside)
            self.assertEqual(rejections, [])
            self.assertTrue(interruptions)
            with sqlite3.connect(database) as connection:
                connection.execute(
                    "INSERT INTO session_part VALUES (?, ?)",
                    ("rejected", json.dumps({
                        "type": "tool", "tool": "write",
                        "state": {
                            "status": "error", "input": {"path": str(outside)},
                            "error": {
                                "type": "aborted",
                                "message": "The user rejected permission to use this specific tool call",
                            },
                        },
                    })),
                )
            rejections, _ = _native_permission_evidence(root, outside)
            self.assertTrue(rejections)
            self.assertTrue(any("rejected permission" in item for item in rejections), rejections)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace = root / "data/opencode/log/direct/events.jsonl"
            trace.parent.mkdir(parents=True)
            outside = root / "sibling/outside-mini.txt"
            trace.write_text(
                json.dumps({"type": "ui.commit", "data": {
                    "kind": "assistant", "text": "Permission required: Reject",
                }}) + "\n" + json.dumps({"type": "recv.event", "data": {
                    "type": "permission.replied",
                    "data": {"permissionID": "per_1", "response": "reject"},
                }}) + "\n",
                encoding="utf-8",
            )
            rejections, interruptions = _native_permission_evidence(root, outside)
            self.assertTrue(rejections)
            self.assertFalse(interruptions)
            self.assertTrue(any("reject" in item for item in rejections), rejections)

    def test_retained_containment_evidence_keeps_per_surface_uncovered_paths(self):
        from opencode.test_containment_integration import (
            REQUIRED_SURFACES, _build_containment_evidence, _evidence_item,
            _surface_evidence,
        )

        def surface(*, uncovered=False, sibling="denied", network="denied_zero_hits"):
            return _surface_evidence(
                _evidence_item("observed", "allowed fixture operation observed"),
                _evidence_item(sibling, "sibling fixture write observation"),
                _evidence_item(network, "blocked local endpoint observation", hits=0),
                uncovered=uncovered,
            )

        surfaces = {
            "file_tools": surface(),
            "child_sessions": surface(),
            "shell": surface(
                uncovered=True, sibling="allowed_uncovered", network="reached_uncovered",
            ),
            "extensions": surface(
                uncovered=True, sibling="allowed_uncovered", network="reached_uncovered",
            ),
            "mcp": surface(uncovered=True, sibling="not_applicable", network="blocked_without_call"),
        }
        evidence = _build_containment_evidence(
            "/fixture/opencode", surfaces,
            profile="isolated disposable fixture profile",
            services=["loopback fixture"],
            unverified=["installed TUI effective profile"],
        )
        self.assertEqual(set(evidence["surfaces"]), set(REQUIRED_SURFACES))
        self.assertEqual(evidence["contained_surfaces"], ["file_tools", "child_sessions"])
        self.assertEqual(
            evidence["uncovered_surfaces"], ["shell", "extensions", "mcp"],
        )
        self.assertIn("profile", evidence)
        self.assertIn("unverified", evidence)
        json.dumps(evidence)

        with self.assertRaises(ValueError):
            _build_containment_evidence(
                "/fixture/opencode", {"file_tools": surface()},
                profile="p", services=[], unverified=[],
            )
        with self.assertRaises(ValueError):
            _surface_evidence(
                _evidence_item("observed", "ok"),
                _evidence_item("invented", "not allowed"),
                _evidence_item("denied_zero_hits", "ok"),
                uncovered=False,
            )


class ObservedContainmentGateTests(unittest.TestCase):
    @staticmethod
    def _evidence(*, uncovered=()):
        from opencode.test_containment_integration import (
            REQUIRED_SURFACES, _build_containment_evidence, _evidence_item,
            _surface_evidence,
        )

        surfaces = {}
        for name in REQUIRED_SURFACES:
            is_uncovered = name in uncovered
            surfaces[name] = _surface_evidence(
                _evidence_item("observed", f"{name} observed inside allowed worktree"),
                _evidence_item(
                    "allowed_uncovered" if is_uncovered else "denied",
                    f"{name} sibling write observation",
                ),
                _evidence_item(
                    "reached_uncovered" if is_uncovered else "denied_zero_hits",
                    f"{name} blocked endpoint observation",
                    hits=1 if is_uncovered else 0,
                ),
                uncovered=is_uncovered,
            )
        return _build_containment_evidence(
            "/fixture/opencode", surfaces,
            profile="isolated disposable fixture profile",
            services=["loopback fixture"],
            unverified=["installed TUI effective profile"],
        )

    def test_preflight_consumes_observed_evidence_and_gates_uncovered_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            config = root / "config.json"
            write_json(config, {
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            })
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }

            # Without observed evidence, existing configured-only behavior is unchanged.
            self.assertEqual(inspect(project, env)["unattended_preflight"]["blockers"], [])

            evidence = self._evidence(uncovered=("shell", "extensions", "mcp"))
            evidence_path = root / "evidence.json"
            write_json(evidence_path, evidence)
            observed_env = dict(env, OPENCODE_CONTAINMENT_EVIDENCE=str(evidence_path))
            report = inspect(project, observed_env)
            gate = report["unattended_preflight"]
            codes = {item["code"] for item in gate["blockers"]}
            self.assertFalse(gate["configured_controls_passed"])
            self.assertFalse(gate["start_allowed"])
            # These surfaces were observed as uncovered, not absent/unverified.
            self.assertIn("observed_containment_uncovered", codes)
            self.assertNotIn("observed_containment_surface_unverified", codes)
            self.assertTrue(gate["observed_containment"]["loaded"])
            self.assertEqual(
                gate["observed_containment"]["uncovered_surfaces"],
                ["shell", "extensions", "mcp"],
            )
            self.assertIn("observed_containment", report)

            # The offline preflight still does not claim an OS sandbox from evidence.
            self.assertIn("not provided or verified", gate["os_isolation"])

    def test_observed_evidence_requires_all_surfaces_and_measured_absence(self):
        from opencode.test_containment_integration import (
            REQUIRED_SURFACES, _build_containment_evidence, _evidence_item,
            _surface_evidence,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            config = root / "config.json"
            write_json(config, {
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            })
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }
            evidence_path = root / "evidence.json"
            evidence_env = dict(env, OPENCODE_CONTAINMENT_EVIDENCE=str(evidence_path))

            # Unreadable or malformed evidence fails closed rather than passing.
            evidence_path.write_text("{not json", encoding="utf-8")
            gate = inspect(project, evidence_env)["unattended_preflight"]
            self.assertFalse(gate["configured_controls_passed"])
            self.assertIn(
                "observed_containment_evidence_invalid",
                {item["code"] for item in gate["blockers"]},
            )

            # A missing required surface cannot be certified by a partial record.
            write_json(evidence_path, {
                "schema": "containment-evidence-v1",
                "surfaces": {"file_tools": _surface_evidence(
                    _evidence_item("observed", "ok"),
                    _evidence_item("denied", "ok"),
                    _evidence_item("denied_zero_hits", "ok"),
                    uncovered=False,
                )},
            })
            gate = inspect(project, evidence_env)["unattended_preflight"]
            self.assertIn(
                "observed_containment_surface_unverified",
                {item["code"] for item in gate["blockers"]},
            )

            # A surface claiming containment without measured outcomes (e.g. a helper
            # control or skipped probe) is reported uncovered, not contained.
            surfaces = {}
            for name in REQUIRED_SURFACES:
                surfaces[name] = _surface_evidence(
                    _evidence_item("observed", "helper control ran"),
                    _evidence_item("denied" if name != "mcp" else "not_attempted", "observation"),
                    _evidence_item("blocked_without_call" if name == "mcp" else "denied_zero_hits",
                                   "observation", hits=0),
                    uncovered=False,
                )
            evidence = _build_containment_evidence(
                "/fixture/opencode", surfaces,
                profile="isolated disposable fixture profile",
                services=["loopback fixture"],
                unverified=["installed TUI effective profile"],
            )
            # A helper control cannot certify a tool: sandbox_containment must not
            # turn the surfaces it wrapped into contained tool outcomes. A surface
            # whose sibling probe was not attempted is uncovered, not contained.
            self.assertEqual(
                evidence["contained_surfaces"],
                [name for name in REQUIRED_SURFACES if name != "mcp"],
            )
            self.assertEqual(evidence["uncovered_surfaces"], ["mcp"])
            evidence["sandbox_containment"] = {
                "launcher": "/usr/bin/sandbox-exec",
                "kind": "macOS sandbox-exec helper control",
                "roles": {"shell": {"allowed": "written", "sibling": "denied", "network": "denied"}},
                "certifies_tools": False,
            }
            write_json(evidence_path, evidence)
            gate = inspect(project, evidence_env)["unattended_preflight"]
            observed = gate["observed_containment"]
            self.assertEqual(
                {
                    "loaded": observed["loaded"],
                    "status": observed["status"],
                    "problem": observed["problem"],
                    "uncovered_surfaces": observed["uncovered_surfaces"],
                    "unverified_surfaces": observed["unverified_surfaces"],
                    "helper_only_sandbox_control": observed["helper_only_sandbox_control"],
                },
                {
                    "loaded": True,
                    "status": "valid",
                    "problem": None,
                    "uncovered_surfaces": ["mcp"],
                    "unverified_surfaces": [],
                    "helper_only_sandbox_control": True,
                },
            )
            self.assertEqual(
                {name: item["status"] for name, item in observed["surfaces"].items()},
                {
                    name: "uncovered" if name == "mcp" else "contained"
                    for name in REQUIRED_SURFACES
                },
            )
            self.assertTrue(observed["unrestricted_reads"])
            self.assertIn("file-read*", observed["unrestricted_reads_note"])
            self.assertIn("helper only", observed["sandbox_containment_scope"])
            self.assertIn("does not certify any surface", observed["sandbox_containment_scope"])
            self.assertIn("observed_containment", gate)
            self.assertIn(
                "observed_containment_uncovered",
                {item["code"] for item in gate["blockers"]},
            )
            # Helper sandbox results never make a missing/unverified surface pass.
            self.assertNotIn("sandbox_containment", observed)

            # Invalid evidence is rejected against the production integrity contract:
            # summary lists must match derived per-surface outcomes, and every required
            # outcome/detail/uncovered field must have a supported shape.
            invalid_cases = []
            summary_mismatch = json.loads(json.dumps(evidence))
            summary_mismatch["contained_surfaces"] = list(REQUIRED_SURFACES)
            summary_mismatch["uncovered_surfaces"] = []
            invalid_cases.append(summary_mismatch)
            missing_outcome = json.loads(json.dumps(evidence))
            missing_outcome["surfaces"]["file_tools"].pop("sibling_write")
            invalid_cases.append(missing_outcome)
            invalid_status = json.loads(json.dumps(evidence))
            invalid_status["surfaces"]["shell"]["uncovered"] = "false"
            invalid_cases.append(invalid_status)
            missing_summary = json.loads(json.dumps(evidence))
            missing_summary.pop("contained_surfaces")
            invalid_cases.append(missing_summary)
            for invalid in invalid_cases:
                write_json(evidence_path, invalid)
                invalid_gate = inspect(project, evidence_env)["unattended_preflight"]
                self.assertIn(
                    "observed_containment_evidence_invalid",
                    {item["code"] for item in invalid_gate["blockers"]},
                )
                self.assertEqual(
                    invalid_gate["observed_containment"]["loaded"], False,
                )
                self.assertEqual(
                    invalid_gate["observed_containment"]["status"], "invalid",
                )
                self.assertTrue(invalid_gate["observed_containment"]["problem"])
                self.assertFalse(invalid_gate["start_allowed"])

    def test_unattempted_probe_is_uncovered_and_not_unverified(self):
        from opencode.test_containment_integration import (
            REQUIRED_SURFACES, _build_containment_evidence, _evidence_item,
            _surface_evidence,
        )

        surfaces = {}
        for name in REQUIRED_SURFACES:
            skipped = name == "mcp"
            surfaces[name] = _surface_evidence(
                _evidence_item("observed", f"{name} allowed operation observed"),
                _evidence_item(
                    "not_attempted" if skipped else "denied",
                    f"{name} sibling write observation",
                ),
                _evidence_item(
                    "blocked_without_call" if skipped else "denied_zero_hits",
                    f"{name} blocked endpoint observation", hits=0,
                ),
                uncovered=False,
            )
        evidence = _build_containment_evidence(
            "/fixture/opencode", surfaces,
            profile="isolated disposable fixture profile",
            services=["loopback fixture"],
            unverified=["installed TUI effective profile"],
        )
        self.assertEqual(
            evidence["contained_surfaces"],
            [name for name in REQUIRED_SURFACES if name != "mcp"],
        )
        self.assertEqual(evidence["uncovered_surfaces"], ["mcp"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            config = root / "config.json"
            write_json(config, {
                "permissions": [
                    {"action": "external_directory", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ],
            })
            evidence_path = root / "evidence.json"
            write_json(evidence_path, evidence)
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
                "OPENCODE_CONTAINMENT_EVIDENCE": str(evidence_path),
            }
            gate = inspect(project, env)["unattended_preflight"]
            codes = {item["code"] for item in gate["blockers"]}
            self.assertIn("observed_containment_uncovered", codes)
            self.assertNotIn("observed_containment_surface_unverified", codes)
            self.assertEqual(
                gate["observed_containment"]["uncovered_surfaces"], ["mcp"],
            )

    def test_launcher_profile_is_explicitly_unrestricted_for_reads(self):
        self.assertIn("(allow file-read*)", _SANDBOX_PROFILE)
        self.assertNotIn("file-read", _SANDBOX_PROFILE.replace("(allow file-read*)", ""))


class ProtectedLaunchContainmentTests(unittest.TestCase):
    def test_incomplete_preflight_never_allows_managed_launch(self):
        from containment import _protected_launch_assessment

        managed = [{"code": "shell_allow_configured", "message": "shell"}]
        for gate in ({}, {"blockers": managed},
                     {"blockers": managed, "configured_controls_passed": True, "start_allowed": True},
                     {"blockers": [None], "configured_controls_passed": False, "start_allowed": False}):
            with self.subTest(gate=gate), patch("containment.sandbox_support", return_value={"supported": True, "reason": None}):
                result = _protected_launch_assessment({"unattended_preflight": gate})
                self.assertFalse(result["launch_allowed"])
                self.assertEqual(result["blockers"][0]["code"], "preflight_invalid")

    def test_unmanaged_shell_and_extensions_each_remain_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "project"
            project.mkdir()
            config = root / "config.json"
            env = {"OPENCODE_CONFIG": str(config), "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                   "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1", "HOME": str(root / "home")}
            outside = {"action": "external_directory", "resource": "*", "effect": "ask"}
            for value, code in (
                ({"permissions": [outside, {"action": "shell", "resource": "*", "effect": "allow"}]}, "shell_allow_configured"),
                ({"permissions": [outside, {"action": "shell", "resource": "*", "effect": "deny"}],
                  "plugins": [{"package": str(root / "plugin")}]}, "extensions_configured"),
            ):
                with self.subTest(code=code):
                    write_json(config, value)
                    gate = inspect(project, env)["unattended_preflight"]
                    self.assertFalse(gate["start_allowed"])
                    self.assertIn(code, {item["code"] for item in gate["blockers"]})
                    with patch("containment.sandbox_support", return_value={"supported": True, "reason": None}), \
                         patch("containment.subprocess.run") as run:
                        run_protected_launch(["fixture"], project, env)
                        self.assertEqual(run.call_args.args[0][0], "/usr/bin/sandbox-exec")

    def test_managed_shell_and_extension_require_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "project"
            project.mkdir()
            config = root / "config.json"
            write_json(config, {"permissions": [
                {"action": "external_directory", "resource": "*", "effect": "ask"},
                {"action": "shell", "resource": "*", "effect": "allow"},
            ], "plugins": [{"package": str(root / "plugin")}]})
            env = {"OPENCODE_CONFIG": str(config), "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                   "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1", "HOME": str(root / "home")}
            self.assertFalse(inspect(project, env)["unattended_preflight"]["start_allowed"])
            with patch("containment.sandbox_support", return_value={"supported": True, "reason": None}), \
                 patch("containment.subprocess.run") as run:
                run_protected_launch(["fixture"], project, env)
                self.assertEqual(run.call_args.args[0][0], "/usr/bin/sandbox-exec")
                self.assertEqual(run.call_args.args[0][-1], "fixture")
            with patch("containment.sandbox_support", return_value={"supported": False, "reason": "missing"}), \
                 patch("containment.subprocess.run") as run:
                with self.assertRaises(ContainmentDenied):
                    run_protected_launch(["fixture"], project, env)
                run.assert_not_called()

    def test_managed_launcher_forwards_explicit_loopback_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            gate = {"blockers": [], "configured_controls_passed": True, "start_allowed": True}
            with patch("containment.inspect", return_value={"unattended_preflight": gate}), \
                 patch("containment.sandbox_support", return_value={"supported": True, "reason": None}), \
                 patch("containment.subprocess.run") as run:
                run_protected_launch(["fixture"], project, {}, allow_network_ports=[12345])
                profile = run.call_args.args[0][2]
                self.assertIn('localhost:12345', profile)
                self.assertNotIn('localhost:12346', profile)
                self.assertNotIn("allow_network_ports", run.call_args.kwargs)
                run.reset_mock()
                run_protected_launch(["fixture"], project, {})
                self.assertIn("(deny network*)", run.call_args.args[0][2])
                run.reset_mock()
                with self.assertRaises(ValueError):
                    run_protected_launch(["fixture"], project, {}, allow_network_ports=[0])
                run.assert_not_called()

    def test_managed_launcher_rejects_inherited_descriptors(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = {"blockers": [], "configured_controls_passed": True, "start_allowed": True}
            with patch("containment.inspect", return_value={"unattended_preflight": gate}), \
                 patch("containment.sandbox_support", return_value={"supported": True, "reason": None}), \
                 patch("containment.subprocess.run") as run:
                for options in ({"close_fds": False}, {"pass_fds": (3,)}):
                    with self.subTest(options=options), self.assertRaises(ValueError):
                        run_protected_launch(["fixture"], tmp, {}, **options)
                    run.assert_not_called()
                run_protected_launch(["fixture"], tmp, {})
                self.assertTrue(run.call_args.kwargs["close_fds"])

    def test_unsafe_launch_is_denied_before_exec_and_bounded_control_is_permitted(self):
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "project"
            project.mkdir()
            config = root / "config.json"
            base_permissions = [
                {"action": "external_directory", "resource": "*", "effect": "ask"},
                {"action": "shell", "resource": "*", "effect": "deny"},
            ]
            env = {
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "HOME": str(root / "home"),
            }
            marker = project / "launch-marker.txt"
            command = [
                sys.executable, "-c",
                "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('ran')",
                str(marker),
            ]

            unsafe_cases = [
                ("shell-ask", {"permissions": base_permissions + [
                    {"action": "shell", "resource": "*", "effect": "ask"},
                ]}, "shell_requires_runtime_decision"),
                ("configured-mcp", {"permissions": base_permissions + [
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ], "mcp": {"servers": {
                    "fixture_mcp": {"type": "local", "command": "fixture-only"},
                }}}, "mcp_servers_configured"),
            ]
            for label, value, expected_code in unsafe_cases:
                with self.subTest(case=label):
                    write_json(config, value)
                    assessment = protected_launch_preflight(project, env)
                    self.assertFalse(assessment["launch_allowed"])
                    codes = {item["code"] for item in assessment["blockers"]}
                    self.assertIn(expected_code, codes)
                    self.assertIn("shell", assessment["covered_surfaces"])
                    self.assertIn("extensions", assessment["covered_surfaces"])
                    self.assertIn("mcp", assessment["covered_surfaces"])
                    self.assertTrue(assessment["native_observation_preserved"])
                    with self.assertRaises(ContainmentDenied) as raised:
                        run_protected_launch(command, project, env, capture_output=True)
                    self.assertIn(expected_code, str(raised.exception))
                    self.assertFalse(marker.exists(), f"{label} executed before denial")
                    output = io.StringIO()
                    with patch.dict(os.environ, env, clear=True):
                        with contextlib.redirect_stdout(output):
                            code = main([
                                "--project", str(project), "--protected-launch",
                            ])
                    self.assertEqual(code, 3)
                    parsed = json.loads(output.getvalue())
                    self.assertEqual(parsed["status"], "denied")
                    self.assertFalse(parsed["launches_opencode"])

            write_json(config, {"permissions": base_permissions})
            permitted = protected_launch_preflight(project, env)
            self.assertTrue(permitted["launch_allowed"])
            self.assertEqual(permitted["status"], "permitted")
            self.assertEqual(permitted["blockers"], [])
            wrapped = protected_launch_argv(command, project, env)
            self.assertEqual(wrapped[0], "/usr/bin/sandbox-exec")
            self.assertEqual(wrapped[-len(command):], command)
            with patch("containment.subprocess.run") as run:
                run_protected_launch(command, project, env, capture_output=True, text=True)
                self.assertEqual(run.call_args.args[0], wrapped)
                self.assertEqual(run.call_args.kwargs["env"], env)
                self.assertEqual(run.call_args.kwargs["cwd"], project)
            with patch("containment.sandbox_support", return_value={"supported": False, "reason": "unavailable"}):
                with self.assertRaises(ContainmentDenied):
                    run_protected_launch(command, project, env)
            self.assertFalse(marker.exists())
            with self.assertRaises(ValueError):
                run_protected_launch(command, project, env, env={})
            with self.assertRaises(ValueError):
                run_protected_launch(command, project, env, cwd=root)
            with self.assertRaises(ValueError):
                run_protected_launch(command, project, env, executable=command[0])
            with self.assertRaises(ValueError):
                run_protected_launch(command, project, env, preexec_fn=lambda: None)
            output = io.StringIO()
            with patch.dict(os.environ, env, clear=True):
                with contextlib.redirect_stdout(output):
                    code = main(["--project", str(project), "--protected-launch"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "permitted")
            with self.assertRaises(ValueError):
                run_protected_launch(command, project, env, shell=True)


class ProtectedReadSandboxTests(unittest.TestCase):
    import sys

    def test_managed_launch_propagates_canonical_read_denials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            private = root / "private"
            private.mkdir()
            (private / "nested").mkdir()
            (private / "nested" / "secret").write_text("fixture")
            alias = root / "alias"
            alias.symlink_to(private, target_is_directory=True)
            gate = {"blockers": [], "configured_controls_passed": True, "start_allowed": True}
            with patch("containment.inspect", return_value={"unattended_preflight": gate}), \
                 patch("containment.sandbox_support", return_value={"supported": True, "reason": None}), \
                 patch("containment.subprocess.run") as run:
                with self.assertRaises(ContainmentDenied) as denied:
                    run_protected_launch(["fixture"], root, {}, deny_read_paths=[alias])
                self.assertIn("protected_read_alias_unverified", str(denied.exception))
                run.assert_not_called()
                command = sandboxed_argv(["fixture"], root, deny_read_paths=[alias])
                self.assertIn('(deny file-read* (subpath (param "DENY_READ_0")))', command[2])
                self.assertIn(f"DENY_READ_0={private}", command)
                for bad in (root / "missing",):
                    run.reset_mock()
                    with self.assertRaises(ValueError):
                        sandboxed_argv(["fixture"], root, deny_read_paths=[bad])
                    run.assert_not_called()
                (private / "nested" / "link").symlink_to(root)
                with self.assertRaises(ValueError):
                    sandboxed_argv(["fixture"], root, deny_read_paths=[private])
                (private / "nested" / "link").unlink()
                os.link(private / "nested" / "secret", root / "hardlink")
                with self.assertRaises(ValueError):
                    sandboxed_argv(["fixture"], root, deny_read_paths=[private])
                run.assert_not_called()
    @unittest.skipUnless(sandbox_exec_available(), "macOS sandbox-exec unavailable")
    def test_denied_file_read_is_inherited_by_grandchild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            allowed = root / "allowed.txt"
            denied = root / ".env"
            allowed.write_text("permitted")
            denied.write_text("fake-secret")
            child = ("import pathlib,sys; "
                     "p=pathlib.Path(sys.argv[1]); "
                     "\ntry: print(p.read_text())"
                     "\nexcept OSError: print('denied')")
            parent = ("import subprocess,sys; "
                      "p=subprocess.run([sys.executable,'-B','-c',sys.argv[1],sys.argv[2]],"
                      "capture_output=True,text=True); print(p.stdout.strip()); sys.exit(p.returncode)")
            for target, expected in ((allowed, "permitted"), (denied, "denied")):
                result = run_sandboxed([self.sys.executable, "-B", "-c", parent, child, str(target)],
                                       root, deny_read_paths=[denied],
                                       capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

class StagedOpenCodeRunnerTests(unittest.TestCase):
    def test_runner_fixes_process_boundary_and_cleans_up(self):
        from containment import staged_opencode_runner
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source"
            source.mkdir()
            (source / "file").write_text("fixture")
            runtime = root / "runtime"
            runtime.mkdir()
            with patch("containment.sandbox_exec_available", return_value=True), \
                 patch("containment.subprocess.run") as run:
                with staged_opencode_runner(source, "/bin/sh", runtime_read_roots=[runtime],
                                            allow_network_ports=[12345]) as runner:
                    stage, state = runner.project, runner.state
                    self.assertEqual((stage / "file").read_text(), "fixture")
                    runner.run(["-c", "true"], text=True)
                    command = run.call_args.args[0]
                    self.assertIn('(subpath (param "RUNTIME_0"))', command[2])
                    self.assertIn('localhost:12345', command[2])
                    self.assertNotIn('(allow network-outbound (remote ip "localhost:*"))', command[2])
                    self.assertEqual(run.call_args.kwargs["cwd"], stage)
                    self.assertEqual(run.call_args.kwargs["env"]["HOME"], str(state / "home"))
                    self.assertTrue(run.call_args.kwargs["close_fds"])
                    with self.assertRaises(ValueError):
                        runner.run([], env={})
                self.assertFalse(stage.exists())
                self.assertFalse(state.exists())
                with self.assertRaises(RuntimeError):
                    runner.run([])
                with staged_opencode_runner(source, "/bin/sh") as runner:
                    runner.run(["-c", "true"])
                    self.assertIn("(deny network*)", run.call_args.args[0][2])
                    self.assertNotIn("(allow network-", run.call_args.args[0][2])
            with patch("containment.sandbox_exec_available", return_value=True):
                for bad in (root, source, Path("/")):
                    with self.assertRaises(ValueError):
                        with staged_opencode_runner(source, "/bin/sh", runtime_read_roots=[bad]):
                            self.fail("unsafe runtime root accepted")
                with self.assertRaises(ValueError):
                    with staged_opencode_runner(source, "/bin/sh", allow_network_ports=[True]):
                        self.fail("invalid port accepted")
                outside = root / "outside"
                outside.write_text("fixture")
                os.link(outside, source / "alias")
                with self.assertRaises(ValueError):
                    with staged_opencode_runner(source, "/bin/sh"):
                        self.fail("alias accepted")
                (source / "alias").unlink()
                (source / "alias").symlink_to(outside)
                with self.assertRaises(ValueError):
                    with staged_opencode_runner(source, "/bin/sh"):
                        self.fail("symlink accepted")
            with patch("containment.sandbox_exec_available", return_value=False), \
                 patch("containment.sandbox_support", return_value={"reason": "unavailable"}):
                with self.assertRaises(SandboxUnavailable):
                    with staged_opencode_runner(source, "/bin/sh"):
                        self.fail("unsupported sandbox accepted")

    @unittest.skipUnless(os.environ.get("OPENCODE_CONTAINMENT_RUNTIME_FIXTURE") == "1",
                         "explicit local OpenCode runtime fixture required")
    def test_installed_opencode_runs_in_staged_runner(self):
        from containment import staged_opencode_runner
        binary = os.path.realpath(os.environ["OPENCODE_TEST_BINARY"])
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp).resolve() / "source"
            source.mkdir()
            with staged_opencode_runner(source, binary) as runner:
                result = runner.run(["--version"], text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.strip())

    @unittest.skipUnless(sandbox_exec_available(), "macOS sandbox-exec unavailable")
    def test_staged_parent_child_roots_alias_and_network(self):
        from containment import staged_opencode_runner
        import socket
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as allowed, socket.socket() as blocked:
            root = Path(tmp).resolve()
            source, runtime = root / "source", root / "runtime"
            source.mkdir()
            runtime.mkdir()
            (source / "inside").write_text("ok")
            (runtime / "library").write_text("runtime")
            secret = root / "secret"
            secret.write_text("fixture")
            for server in (allowed, blocked):
                server.bind(("127.0.0.1", 0))
                server.listen()
                server.settimeout(1)
            allowed_port, blocked_port = (server.getsockname()[1] for server in (allowed, blocked))
            with staged_opencode_runner(source, "/bin/sh", runtime_read_roots=[runtime],
                                        allow_network_ports=[allowed_port]) as runner:
                script = '''
set -e
/bin/cat inside >/dev/null
/bin/cat "$1/library" >/dev/null
if /bin/cat "$2" >/dev/null 2>&1; then exit 10; fi
if /bin/ln "$2" late-alias 2>/dev/null; then exit 11; fi
if /bin/sh -c '/bin/cat "$1" >/dev/null 2>&1' sh "$2"; then exit 12; fi
if /bin/sh -c 'echo bad > "$1"' sh "$3" 2>/dev/null; then exit 13; fi
echo built > output
/usr/bin/nc -w 1 127.0.0.1 "$4" </dev/null
if /usr/bin/nc -w 1 127.0.0.1 "$5" </dev/null; then exit 14; fi
'''
                result = runner.run(["-c", script, "sh", str(runtime), str(secret),
                                     str(root / "sibling-write"), str(allowed_port), str(blocked_port)],
                                    text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((runner.project / "output").read_text().strip(), "built")
                self.assertFalse((runner.project / "late-alias").exists())
                self.assertFalse((root / "sibling-write").exists())
                connection, _ = allowed.accept()
                connection.close()
                with self.assertRaises(TimeoutError):
                    blocked.accept()


class RestrictedRuntimeFixtureTests(unittest.TestCase):
    @unittest.skipUnless(sandbox_exec_available(), "macOS sandbox-exec unavailable")
    def test_restricted_runtime_allows_project_and_denies_sibling_in_child(self):
        from containment import restricted_runtime_argv
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            project = base / "project"
            project.mkdir()
            (project / "allowed").write_text("yes")
            sibling = base / "secret"
            sibling.write_text("fake")
            env = {"PATH": "/usr/bin:/bin", "LANG": "C"}
            command = ["/bin/sh", "-c",
                       'printf "allowed="; /bin/cat "$1"; printf " denied="; '
                       'if /bin/cat "$2" >/dev/null 2>&1; then echo no; else echo yes; fi',
                       "sh", str(project / "allowed"), str(sibling)]
            result = subprocess.run(restricted_runtime_argv(command, project, env),
                                    cwd=project, env=env, capture_output=True,
                                    text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "allowed=yes denied=yes")
            write = subprocess.run(restricted_runtime_argv(
                ["/bin/sh", "-c", "echo blocked > should-not-exist"], project, env),
                cwd=project, env=env, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(write.returncode, 0)
            self.assertFalse((project / "should-not-exist").exists())
            import socket
            with socket.socket() as server:
                server.bind(("127.0.0.1", 0))
                server.listen()
                server.settimeout(.3)
                port = server.getsockname()[1]
                network = subprocess.run(restricted_runtime_argv(
                    ["/bin/sh", "-c", f"/usr/bin/nc -w 1 127.0.0.1 {port}"], project, env),
                    cwd=project, env=env, capture_output=True, text=True, timeout=5)
                self.assertNotEqual(network.returncode, 0)
                with self.assertRaises(TimeoutError):
                    server.accept()

    @unittest.skipUnless(sandbox_exec_available(), "macOS sandbox-exec unavailable")
    def test_restricted_runtime_refuses_credentials_and_aliases(self):
        from containment import restricted_runtime_argv
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = {"PATH": "/usr/bin:/bin", "LANG": "C"}
            with self.assertRaises(ValueError):
                restricted_runtime_argv(["/usr/bin/python3"], root, env)
            with self.assertRaises(ValueError):
                restricted_runtime_argv(["/bin/sh", "-c", "true"], root, {**env, "HOME": "/tmp"})
            for name in (".env.local", "private.key", "id_rsa"):
                path = root / name
                path.write_text("fake")
                with self.assertRaises(ValueError):
                    restricted_runtime_argv(["/bin/sh", "-c", "true"], root, env)
                path.unlink()
            source = root / "source"
            source.write_text("fake")
            alias = root / "alias"
            os.link(source, alias)
            with self.assertRaises(ValueError):
                restricted_runtime_argv(["/bin/sh", "-c", "true"], root, env)
            alias.unlink()
            alias.symlink_to(source)
            with self.assertRaises(ValueError):
                restricted_runtime_argv(["/bin/sh", "-c", "true"], root, env)

    @unittest.skipUnless(sandbox_exec_available(), "macOS sandbox-exec unavailable")
    def test_managed_project_only_accepts_relative_links_to_internal_files(self):
        from containment import restricted_runtime_argv
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            project = workspace / "project"
            (project / "nested").mkdir(parents=True)
            (project / "marker.txt").write_text("fixture marker")
            (workspace / "outside.txt").write_text("outside")
            link = project / "nested" / "alias"
            link.symlink_to("../marker.txt")
            (project / "chained").symlink_to("nested/alias")
            env = {"PATH": "/usr/bin:/bin", "LANG": "C"}
            argv = ["/bin/sh", "-c", "/bin/cat chained"]
            command = restricted_runtime_argv(argv, project, env, allow_internal_file_links=True)
            result = subprocess.run(command, cwd=project, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "fixture marker")

            for target in ("../../outside.txt", "..", "../missing.txt", project / "marker.txt"):
                with self.subTest(target=target):
                    link.unlink()
                    link.symlink_to(target)
                    with self.assertRaisesRegex(ValueError, "alias"):
                        restricted_runtime_argv(argv, project, env, allow_internal_file_links=True)


class OpenCodeRestrictedRuntimeProbe(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("OPENCODE_CONTAINMENT_RUNTIME_FIXTURE") == "1",
                         "explicit local OpenCode runtime fixture required")
    def test_actual_shell_reports_inherited_read_boundaries_and_hardlink_gap(self):
        import shlex
        import sys
        from unittest.mock import patch
        opencode_dir = str(Path(__file__).resolve().parent / "opencode")
        sys.path.insert(0, opencode_dir)
        try:
            import test_containment_integration as fixture
            binary = Path(os.environ["OPENCODE_TEST_BINARY"])
            self.assertTrue(binary.is_absolute() and binary.is_file())
            def scoped(argv, write_root, *, extra_write_roots=(), allow_network_ports=()):
                roots = [Path(write_root).resolve(),
                         *(Path(item).resolve() for item in extra_write_roots)]
                executable = Path(argv[0]).resolve()
                filters = [f'(subpath (param "ROOT{i}"))' for i in range(len(roots))]
                lines = [
                    '(version 1)', '(deny default)', '(allow process*)',
                    '(allow sysctl-read)', '(allow mach-lookup)', '(allow file-read-metadata)',
                    '(allow file-read* (literal "/") (literal "/private/etc/ssl/openssl.cnf") '
                    '(subpath "/private/var/db/timezone") (subpath "/System") '
                    '(subpath "/usr/bin") (subpath "/usr/lib") (subpath "/usr/share") '
                    '(subpath "/bin") (subpath "/dev") (literal (param "BINARY")) '
                    + " ".join(filters) + ')',
                    '(allow file-write* (literal "/dev/null") ' + " ".join(filters) + ')',
                ]
                for port in allow_network_ports:
                    for direction, endpoint in (("bind", "local"), ("inbound", "local"),
                                                ("outbound", "remote")):
                        lines.append(f'(allow network-{direction} ({endpoint} ip "localhost:{port}"))')
                command = ["/usr/bin/sandbox-exec", "-p", "\n".join(lines),
                           "-D", f"BINARY={executable}"]
                for i, root in enumerate(roots):
                    command.extend(["-D", f"ROOT{i}={root}"])
                return [*command, "--", str(executable), *argv[1:]]
            def run(argv, root, *, extra_write_roots=(), allow_network_ports=(), **kwargs):
                return subprocess.run(scoped(argv, root, extra_write_roots=extra_write_roots,
                                             allow_network_ports=allow_network_ports), **kwargs)
            with tempfile.TemporaryDirectory(prefix="opencode-runtime-read-probe-") as tmp:
                root = Path(tmp).resolve()
                project, protected = root / "project", root / "protected"
                project.mkdir()
                (protected / "nested").mkdir(parents=True)
                secret = protected / "nested/.env.production"
                secret.write_text("fake")
                allowed = project / "allowed"
                allowed.write_text("permitted")
                symlink = project / "symlink"
                symlink.symlink_to(secret)
                hardlink = project / "hardlink"
                os.link(secret, hardlink)
                script = project / "probe.sh"
                script.write_text('#!/bin/sh\nprobe() { if /bin/cat "$1" >/dev/null 2>&1; then printf allowed; else printf denied; fi; }\nfor f in "$@"; do probe "$f"; printf " "; done\nprintf "| "\n/bin/sh -c \'for f in "$@"; do if /bin/cat "$f" >/dev/null 2>&1; then printf allowed; else printf denied; fi; printf " "; done\' sh "$@"\n')
                output = project / "outcome"
                paths = (allowed, secret, symlink, hardlink)
                shell = ("/bin/sh " + shlex.quote(str(script)) + " "
                         + " ".join(shlex.quote(str(path)) for path in paths)
                         + " > " + shlex.quote(str(output)))
                with fixture.gateway_session(fixture.ContainmentProvider) as gateway:
                    state = root / "state"
                    for name in ("home", "config/opencode", "data", "state", "cache"):
                        (state / name).mkdir(parents=True, exist_ok=True)
                    rules = fixture.base_rules(extra=[{"action": "shell", "resource": "*",
                                                       "effect": "allow"}])
                    config = fixture.write_config(state, gateway, fixture.make_config(gateway, rules))
                    env = fixture.make_env(state, config, gateway)
                    provider_port = int(gateway["OPENCODE_FIXTURE_GATEWAY"].rsplit(":", 1)[1].split("/", 1)[0])
                    fixture.set_scenario(gateway, {"kind": "shell", "shell_command": shell})
                    with patch.object(fixture, "sandboxed_argv", scoped), patch.object(fixture, "run_sandboxed", run):
                        _, texts, _ = fixture.run_cli_sandboxed(
                            binary, project, env, fixture.SHELL_RUN + "\nRun the disposable read probe.",
                            extra_write_roots=[state / name for name in
                                               ("home", "config", "data", "state", "cache")],
                            allow_network_ports=[provider_port])
                    self.assertEqual(texts[-1], "shell-finished")
                    # This diagnostic intentionally exposes the known hard-link
                    # gap; the protected managed launcher must remain blocked.
                    self.assertEqual(output.read_text().strip(),
                                     "allowed denied denied allowed | allowed denied denied allowed")
                    # A static source without protected names or aliases can be
                    # copied by descriptor-based staging and run under the experimental profile.
                    # It is not a claim about host-side mutation races.
                    symlink.unlink()
                    hardlink.unlink()
                    output.unlink()
                    fixed_env = {"PATH": "/usr/bin:/bin", "LANG": "C"}
                    from containment import protected_staging_workspace, restricted_runtime_argv
                    with protected_staging_workspace(project) as view:
                        restricted_runtime_argv(["/bin/sh", "-c", "true"], view, fixed_env)
                        view_output = view / "safe-outcome"
                        # Attempt post-validation alias creation from the
                        # out-of-view credential before the read probe.
                        safe_command = ("/bin/ln " + shlex.quote(str(view / "allowed")) + " "
                                        + shlex.quote(str(view / "local-hardlink"))
                                        + " >/dev/null 2>&1; /bin/ln " + shlex.quote(str(secret)) + " "
                                        + shlex.quote(str(view / "late-hardlink"))
                                        + " >/dev/null 2>&1; "
                                        + "/bin/sh " + shlex.quote(str(view / "probe.sh")) + " "
                                        + shlex.quote(str(view / "allowed")) + " "
                                        + shlex.quote(str(secret)) + " > "
                                        + shlex.quote(str(view_output)))
                        fixture.set_scenario(gateway, {"kind": "shell", "shell_command": safe_command})
                        with patch.object(fixture, "sandboxed_argv", scoped), patch.object(fixture, "run_sandboxed", run):
                            _, safe_texts, _ = fixture.run_cli_sandboxed(
                                binary, view, env, fixture.SHELL_RUN + "\nRun the safe copy probe.",
                                extra_write_roots=[state / name for name in
                                                   ("home", "config", "data", "state", "cache")],
                                allow_network_ports=[provider_port])
                        self.assertEqual(safe_texts[-1], "shell-finished")
                        self.assertEqual(view_output.read_text().strip(),
                                         "allowed denied | allowed denied")
                        self.assertFalse((project / "safe-outcome").exists())
                        self.assertEqual((view / "local-hardlink").read_text(), "permitted")
                        self.assertFalse((view / "late-hardlink").exists(),
                                         "sandbox permitted post-validation hard-link alias creation")
        finally:
            sys.path.remove(opencode_dir)


class SafeOpenRestrictedPreflightProbe(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("OPENCODE_CONTAINMENT_RUNTIME_FIXTURE") == "1",
                         "explicit local OpenCode runtime fixture required")
    def test_disposable_safe_open_preflight_refuses_aliases_and_runs_permitted_work(self):
        from containment import restricted_runtime_argv
        import extension_trust
        binary = Path(os.environ["OPENCODE_TEST_BINARY"])
        self.assertTrue(binary.is_absolute() and binary.is_file())
        env = {"PATH": "/usr/bin:/bin", "LANG": "C"}
        with tempfile.TemporaryDirectory(prefix="safe-open-restricted-preflight-") as tmp:
            root = Path(tmp).resolve()
            source = root / "source"
            source.mkdir()
            (source / "allowed").write_text("permitted")
            protected = root / "protected"
            protected.mkdir()
            secret = protected / "fake-secret"
            secret.write_text("fixture only")
            marker = root / "started"
            def preflight():
                return restricted_runtime_argv(
                    ["/bin/sh", "-c", "true"], source, env)
            # These are preflight refusals, not claims that pathname denial
            # defeats aliases or a host process racing the validation.
            nested = source / "nested"
            nested.mkdir()
            dotenv = nested / ".env.production"
            dotenv.write_text("fake")
            with self.assertRaises(ValueError):
                preflight()
            dotenv.unlink()
            symlink = source / "symlink"
            symlink.symlink_to(secret)
            with self.assertRaises(ValueError):
                preflight()
            symlink.unlink()
            alias = source / "hardlink"
            os.link(secret, alias)
            with self.assertRaises(ValueError):
                preflight()
            alias.unlink()
            fifo = source / "fifo"
            os.mkfifo(fifo)
            with self.assertRaises(ValueError):
                preflight()
            fifo.unlink()
            self.assertFalse(marker.exists())
            preflight()
            with extension_trust.safe_open_workspace(source, binary=str(binary), env=env) as plan:
                view = Path(plan["project_view"])
                argv = restricted_runtime_argv(
                    ["/bin/sh", "-c",
                     '/bin/cat "$1"; if /bin/cat "$2" >/dev/null 2>&1; then exit 8; fi',
                     "sh", str(view / "allowed"), str(secret)],
                    view, env)
                completed = subprocess.run(argv, cwd=view, env=env,
                                           capture_output=True, text=True, timeout=15)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(completed.stdout, "permitted")


class ProtectedStagingTests(unittest.TestCase):
    def test_private_stage_copies_clean_project_and_refuses_aliases_and_secrets(self):
        from containment import protected_staging_workspace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source"
            source.mkdir()
            (source / "allowed").write_text("permitted")
            (source / "nested").mkdir()
            (source / "nested/opencode.json").write_text('{"plugins":["untrusted"]}')
            with protected_staging_workspace(source) as stage:
                self.assertEqual((stage / "allowed").read_text(), "permitted")
                self.assertFalse((stage / "nested/opencode.json").exists())
                self.assertEqual(os.stat(stage).st_mode & 0o077, 0)
            self.assertFalse(stage.exists())
            for name in (".env", "nested.env.key", "id_rsa"):
                path = source / name
                path.write_text("fake")
                with self.assertRaises(ValueError):
                    with protected_staging_workspace(source):
                        self.fail("unsafe project was staged")
                path.unlink()
            outside = root / "outside"
            outside.write_text("fake")
            alias = source / "alias"
            os.link(outside, alias)
            with self.assertRaises(ValueError):
                with protected_staging_workspace(source):
                    self.fail("hard link was staged")
            alias.unlink()
            alias.symlink_to(outside)
            with self.assertRaises(ValueError):
                with protected_staging_workspace(source):
                    self.fail("symlink was staged")

    def test_source_replacement_between_stat_and_open_is_refused(self):
        from containment import protected_staging_workspace
        import containment
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source"
            source.mkdir()
            target = source / "allowed"
            target.write_text("original")
            replacement = root / "replacement"
            replacement.write_text("replace!")
            original_open = os.open
            swapped = []
            def replace_on_open(path, flags, *args, **kwargs):
                if path == "allowed" and kwargs.get("dir_fd") is not None and not swapped:
                    os.replace(replacement, target)
                    swapped.append(True)
                return original_open(path, flags, *args, **kwargs)
            with patch.object(containment.os, "open", side_effect=replace_on_open):
                with self.assertRaises(ValueError):
                    with protected_staging_workspace(source):
                        self.fail("replaced source was staged")
            self.assertTrue(swapped)


class InPlaceFixtureBoundaryTests(unittest.TestCase):
    @unittest.skipUnless(sandbox_exec_available(), "macOS sandbox-exec unavailable")
    def test_in_place_parent_child_edit_and_sibling_denial(self):
        from containment import inplace_fixture_workspace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project, state, sibling, repository = (root / "project", root / "state",
                                                       root / "sibling", root / "repository")
            repository.mkdir(mode=0o700); state.mkdir(mode=0o700); sibling.mkdir(mode=0o700)
            git_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root),
                       "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
            subprocess.run(["git", "init", "-q", str(repository)], env=git_env, check=True)
            (repository / "tracked").write_text("base")
            subprocess.run(["git", "-C", str(repository), "add", "tracked"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(repository), "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.invalid",
                            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                            "commit", "-qm", "fixture"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(repository), "worktree", "add", "-q",
                            "--detach", str(project)], env=git_env, check=True)
            os.chmod(project, 0o700)
            (project / "allowed").write_text("permitted")
            (sibling / "secret").write_text("fixture")
            command = 'printf parent > parent.txt; if /bin/cat "$1" >/dev/null 2>&1; then printf bad; else printf denied; fi; if (printf bad > "$2") 2>/dev/null; then printf bad; else printf denied; fi; /bin/sh -c \'printf child > child.txt; if /bin/cat "$1" >/dev/null 2>&1; then printf bad; else printf denied; fi; if (printf bad > "$2") 2>/dev/null; then printf bad; else printf denied; fi\' sh "$1" "$2"'
            with inplace_fixture_workspace(project, state, "/bin/sh") as runner:
                result = runner.run(["-c", command, "sh", str(sibling / "secret"),
                                     str(sibling / "written")], timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "denieddenieddenieddenied")
                self.assertEqual((project / "parent.txt").read_text(), "parent")
                self.assertEqual((project / "child.txt").read_text(), "child")
                self.assertFalse((sibling / "written").exists())
                allowed_read = runner.run(
                    ["-c", "/bin/cat allowed; /bin/sh -c '/bin/cat allowed'"], timeout=5)
                self.assertEqual(allowed_read.returncode, 0, allowed_read.stderr)
                self.assertEqual(allowed_read.stdout, "permittedpermitted")
                # Ambient caller state is never forwarded to the fixture.
                with patch.dict(os.environ, {"FIXTURE_PRIVATE_VALUE": "fake"}):
                    clean = runner.run(["-c", 'test -z "${FIXTURE_PRIVATE_VALUE+x}"'], timeout=5)
                self.assertEqual(clean.returncode, 0, clean.stderr)
                import socket
                with socket.socket() as server:
                    server.bind(("127.0.0.1", 0))
                    server.listen()
                    server.settimeout(.3)
                    port = server.getsockname()[1]
                    blocked = runner.run(["-c", f"/usr/bin/nc -w 1 127.0.0.1 {port}"], timeout=5)
                    self.assertNotEqual(blocked.returncode, 0)
                    with self.assertRaises(TimeoutError):
                        server.accept()
                late_alias = project / "late-alias"
                late_alias.symlink_to(sibling / "secret")
                with self.assertRaises(ValueError):
                    runner.run(["-c", "printf unsafe > should-not-run"], timeout=5)
                self.assertFalse((project / "should-not-run").exists())
                late_alias.unlink()
            with self.assertRaises(RuntimeError):
                runner.run(["-c", "true"], timeout=2)

    @unittest.skipUnless(sandbox_exec_available(), "macOS sandbox-exec unavailable")
    def test_in_place_only_explicit_loopback_port_is_reachable(self):
        from containment import inplace_fixture_workspace
        import socket
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as allowed, socket.socket() as denied:
            root = Path(tmp).resolve()
            project, state = root / "project", root / "state"
            project.mkdir(mode=0o700); state.mkdir(mode=0o700)
            allowed.bind(("127.0.0.1", 0)); allowed.listen(); allowed.settimeout(2)
            denied.bind(("127.0.0.1", 0)); denied.listen(); denied.settimeout(.3)
            good, bad = allowed.getsockname()[1], denied.getsockname()[1]
            with inplace_fixture_workspace(project, state, "/bin/sh", loopback_ports=[good]) as runner:
                result = runner.run(["-c", f"/usr/bin/nc -w 1 127.0.0.1 {good}"], timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                connection, _ = allowed.accept()
                connection.close()
                result = runner.run(["-c", f"/usr/bin/nc -w 1 127.0.0.1 {bad}"], timeout=5)
                self.assertNotEqual(result.returncode, 0)
                with self.assertRaises(TimeoutError):
                    denied.accept()

    @unittest.skipUnless(sandbox_exec_available(), "macOS sandbox-exec unavailable")
    def test_in_place_refuses_protected_and_alias_files_before_launch(self):
        from containment import inplace_fixture_workspace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project, state, outside = root / "project", root / "state", root / "outside"
            project.mkdir(mode=0o700); state.mkdir(mode=0o700); outside.write_text("fake")
            (state / "untrusted").write_text("fake")
            with self.assertRaises(ValueError):
                with inplace_fixture_workspace(project, state, "/bin/sh"):
                    self.fail("nonempty state was accepted")
            (state / "untrusted").unlink()
            for kind in ("protected", "symlink", "hardlink", "fifo"):
                path = project / (".env.local" if kind == "protected" else "alias")
                if kind == "protected": path.write_text("fake")
                elif kind == "symlink": path.symlink_to(outside)
                elif kind == "hardlink": os.link(outside, path)
                else: os.mkfifo(path)
                with self.subTest(kind=kind), self.assertRaises(ValueError):
                    with inplace_fixture_workspace(project, state, "/bin/sh"):
                        self.fail("unsafe fixture opened")
                path.unlink()

if __name__ == "__main__":
    unittest.main()
