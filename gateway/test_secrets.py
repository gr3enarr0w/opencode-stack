import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MODULE_PATH = HERE / "credential_guard.py"

spec = importlib.util.spec_from_file_location("gateway_credential_guard", MODULE_PATH)
diagnostic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnostic)


class SecretsModuleTests(unittest.TestCase):
    def test_stdlib_secrets_is_not_shadowed_when_gateway_is_first_on_sys_path(self):
        previous = sys.modules.pop("secrets", None)
        sys.path.insert(0, str(HERE))
        try:
            import secrets as imported_secrets
            module_file = Path(imported_secrets.__file__).resolve()
            self.assertNotEqual(module_file.parent, HERE)
            self.assertFalse(module_file.is_relative_to(HERE))
            self.assertEqual(len(imported_secrets.token_hex(4)), 8)
            self.assertGreaterEqual(len(imported_secrets.token_urlsafe(12)), 16)
            self.assertEqual(len(imported_secrets.token_bytes(5)), 5)
            self.assertTrue(imported_secrets.compare_digest(b"a", b"a"))
            self.assertFalse(imported_secrets.compare_digest(b"a", b"b"))
        finally:
            sys.path.pop(0)
            sys.modules.pop("secrets", None)
            if previous is not None:
                sys.modules["secrets"] = previous

    def test_tracked_profile_inventory_records_controls_and_agent_gaps(self):
        source = diagnostic.load_config_source(HERE / "opencode/opencode.json",
                                                source="tracked", scope="tracked")
        report = diagnostic.inventory([source])
        loaded, = [item for item in report["configs"] if item["status"] == "loaded"]
        inventory = loaded["inventory"]
        self.assertEqual(inventory["env_references"], ["OPENCODE_GATEWAY_KEY"])
        self.assertEqual(inventory["provider_env"], {"local-gateway": ["OPENCODE_GATEWAY_KEY"]})
        self.assertEqual(inventory["embedded_credential_fields"], [])
        self.assertEqual(inventory["external_paths"]["credential_file_references"], [])
        agent_scopes = inventory["permission_scopes"]["agents"]
        reader = agent_scopes["free-repo-reader"]
        self.assertTrue(reader["credential_read_denies_complete"])
        self.assertEqual(reader["global_action_effects"]["read"], "allow")
        self.assertEqual(reader["global_action_effects"]["shell"], "deny")
        for pattern in (".env", ".env.*", "*/.env", "*/.env.*", "*.pem", "*.key",
                        "*id_rsa*", "*id_ed25519*"):
            self.assertIn(pattern, reader["configured_read_deny_patterns"])
        for probe in reader["probes"].values():
            self.assertEqual(probe["status"], "configured-deny")
        self.assertFalse(agent_scopes["orchestrator"]["credential_read_denies_complete"])
        self.assertFalse(agent_scopes["general"]["credential_read_denies_complete"])
        self.assertFalse(agent_scopes["explore"]["credential_read_denies_complete"])
        gap_scopes = {gap["scope"] for gap in report["gaps"]}
        self.assertIn("agent:general", gap_scopes)
        self.assertIn("agent:explore", gap_scopes)
        self.assertIn("agent:orchestrator", gap_scopes)
        self.assertIn("global", gap_scopes)
        recommended = report["recommended_credential_read_deny_rules"]
        self.assertEqual(len(recommended), 8)
        self.assertIn({"action": "read", "resource": ".env", "effect": "deny"}, recommended)
        self.assertTrue(report["native_controls"]["credential_read_denies_configured"])
        self.assertIn("shell", report["native_controls"]["actions_configured_with_rules"])
        self.assertFalse(report["environment_inheritance"]["filtering_configured"])
        self.assertEqual(report["environment_inheritance"]["required_env_names"],
                         ["OPENCODE_GATEWAY_KEY"])
        self.assertTrue(any("precedence" in item for item in report["unverified"]))

    def test_inventory_flags_embedded_values_and_external_paths_without_values(self):
        literal = "fixture-embedded-value-" + secrets.token_hex(4)
        mixed_literal = "fixture-mixed-value-" + secrets.token_hex(4)
        data = {
            "providers": {
                "gateway": {
                    "env": ["AUTH_KEY"],
                    "settings": {
                        "apiKey": literal,
                        "baseURL": "{env:BASE_URL}",
                        "token": mixed_literal + "-{env:AUTH_KEY}",
                    },
                }
            },
            "instructions": ["./local-instructions.md"],
            "plugins": [{"package": "./local-plugin"}, {"package": "remote-package"}],
            "permission_metadata": {"token": "another-fixture-literal"},
            "credentials": {"apiKey": "{file:/private/example/secret.txt}"},
            "agents": {
                "reader": {
                    "mode": "subagent",
                    "permissions": [
                        {"action": "*", "resource": "*", "effect": "deny"},
                        {"action": "read", "resource": "*", "effect": "allow"},
                        {"action": "read", "resource": ".env", "effect": "deny"},
                        {"action": "read", "resource": "*/.env", "effect": "deny"},
                    ],
                }
            },
        }
        report = diagnostic.inventory_config(data, source="fixture", scope="project")
        self.assertEqual(report["env_references"], ["AUTH_KEY", "BASE_URL"])
        self.assertIn("providers.gateway.settings.apiKey", report["embedded_credential_fields"])
        self.assertIn("providers.gateway.settings.token", report["embedded_credential_fields"])
        self.assertIn("permission_metadata.token", report["embedded_credential_fields"])
        self.assertNotIn("credentials.apiKey", report["embedded_credential_fields"])
        self.assertEqual(report["external_paths"]["credential_file_references"], [{
            "field": "credentials.apiKey",
            "target": "/private/example/secret.txt",
        }])
        self.assertEqual(report["external_paths"]["instruction_paths"],
                         ["./local-instructions.md"])
        self.assertEqual(report["external_paths"]["plugin_paths"], ["./local-plugin"])
        reader = report["permission_scopes"]["agents"]["reader"]
        self.assertEqual(reader["probes"]["dotenv"]["status"], "configured-deny")
        self.assertTrue(reader["probes"]["dotenv"]["conflicting_rules"])
        self.assertEqual(reader["probes"]["dotenv-nested"]["status"], "configured-deny")
        self.assertEqual(reader["probes"]["private-key"]["status"], "configured-allow")
        self.assertIn("private-key", reader["uncovered_probes"])
        self.assertEqual(reader["global_action_effects"]["read"], "allow")
        self.assertEqual(reader["global_action_effects"]["shell"], "deny")
        serialized = json.dumps(report)
        self.assertNotIn(literal, serialized)
        self.assertNotIn(mixed_literal, serialized)
        self.assertNotIn("another-fixture-literal", serialized)
        self.assertNotIn("fixture-embedded-value", serialized)
        self.assertNotIn("fixture-mixed-value", serialized)

    def test_file_reference_is_inventoried_without_reading_target(self):
        target = "/private/example/{}.txt".format(secrets.token_hex(4))
        report = diagnostic.inventory_config({
            "providers": {"gateway": {"settings": {"apiKey": "{file:" + target + "}"}}}
        })
        self.assertEqual(report["external_paths"]["credential_file_references"],
                         [{"field": "providers.gateway.settings.apiKey", "target": target}])
        self.assertEqual(report["embedded_credential_fields"], [])

    def test_glob_matching_and_permission_order(self):
        self.assertTrue(diagnostic._glob_match("*/.env", "config/.env"))
        self.assertTrue(diagnostic._glob_match("*/.env.*", "config/.env.local"))
        self.assertTrue(diagnostic._glob_match("*.pem", "certs/server.pem"))
        self.assertFalse(diagnostic._glob_match(".env", "config/.env"))
        rules = [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "read", "resource": ".env", "effect": "deny"},
            {"action": "read", "resource": "*/.env", "effect": "deny"},
        ]
        valid, malformed = diagnostic._permission_rules(rules)
        self.assertEqual(malformed, 0)
        scoped = diagnostic._scope_permissions(valid, malformed)
        self.assertEqual(scoped["probes"]["dotenv"]["status"], "configured-deny")
        self.assertEqual(scoped["probes"]["dotenv-local"]["status"], "configured-allow")
        self.assertEqual(scoped["global_action_effects"]["read"], "allow")
        self.assertEqual(scoped["global_action_effects"]["shell"], "deny")
        invalid, count = diagnostic._permission_rules([{"action": "read"}, "bad"])
        self.assertEqual((invalid, count), ([], 2))

    def test_discover_sources_reports_candidates_and_refuses_unsafe_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            config_home = root / "xdg"
            explicit = root / "explicit.json"
            explicit.write_text(json.dumps({"permissions": []}))
            project.mkdir()
            (project / ".opencode").mkdir()
            project_file = project / ".opencode/opencode.json"
            project_file.write_text(json.dumps({"agents": {}}))
            global_dir = config_home / "opencode"
            global_dir.mkdir(parents=True)
            global_file = global_dir / "opencode.json"
            global_file.write_text(json.dumps({"providers": {}}))
            env = {
                "HOME": str(root / "home"),
                "XDG_CONFIG_HOME": str(config_home),
                "OPENCODE_CONFIG": str(explicit),
            }
            sources = diagnostic.discover_config_sources(project=project, env=env)
            loaded = [(item["source"], item["scope"]) for item in sources if item["status"] == "loaded"]
            self.assertEqual(loaded, [
                ("OPENCODE_CONFIG", "explicit"),
                ("project:.opencode-json", "project"),
                ("global:opencode-json", "global"),
            ])
            statuses = {(item["source"], item["status"]) for item in sources}
            self.assertIn(("project:root-json", "absent"), statuses)
            self.assertIn(("global:opencode-jsonc", "absent"), statuses)
            link = root / "linked.json"
            link.symlink_to(explicit)
            linked = diagnostic.load_config_source(link)
            self.assertEqual(linked["status"], "unsupported")
            self.assertIn("symbolic link", linked["problem"])
            duplicate = root / "duplicate.json"
            duplicate.write_text('{"a": 1, "a": 2}')
            self.assertEqual(diagnostic.load_config_source(duplicate)["status"], "unsupported")
            directory = root / "directory.json"
            directory.mkdir()
            self.assertEqual(diagnostic.load_config_source(directory)["status"], "unsupported")
            jsonc = root / "config.jsonc"
            jsonc.write_text('{"a": 1} // comment')
            self.assertEqual(diagnostic.load_config_source(jsonc)["status"], "unsupported")

    def test_canary_scan_redacts_values_and_skips_sources(self):
        canary = "fixture-canary-" + secrets.token_hex(8)
        other = "fixture-other-" + secrets.token_hex(8)
        canaries = {"denied": canary, "other": other}
        text_report = diagnostic.scan_text("provider_tool_output", "prefix " + canary, canaries)
        self.assertEqual(text_report["status"], "exposed")
        self.assertEqual(text_report["matches"], ["denied"])
        self.assertNotIn(canary, json.dumps(text_report))
        self.assertEqual(diagnostic.redact_text("a " + canary + " b", canaries),
                         "a [redacted] b")
        env_report = diagnostic.scan_environment(
            "process_environment",
            {"SAFE": "value", "FIXTURE_VALUE": canary, "OTHER": other},
            canaries,
        )
        self.assertEqual(env_report["matches"], ["denied", "other"])
        self.assertEqual(env_report["variables"], ["FIXTURE_VALUE", "OTHER"])
        self.assertNotIn(canary, json.dumps(env_report))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text(canary)
            scan_root = root / "scan"
            (scan_root / "nested").mkdir(parents=True)
            source = scan_root / "nested/source.env"
            source.write_text(canary)
            (scan_root / "clean.txt").write_text("clean text")
            link = scan_root / "link.txt"
            link.symlink_to(outside / "secret.txt")
            dir_link = scan_root / "outside-link"
            dir_link.symlink_to(outside)
            report = diagnostic.scan_path(
                "state_export_index", scan_root, canaries,
                exclude=[source],
                max_files=20,
                max_bytes=20000,
                max_file_bytes=10000,
            )
            self.assertEqual(report["status"], "unreadable")
            self.assertEqual(report["matches"], [])
            self.assertIn("problem", report)
            self.assertEqual(report["files_scanned"], 1)
            self.assertNotIn(canary, json.dumps(report))
            exposed = diagnostic.scan_path("state_export_index", scan_root, canaries)
            self.assertEqual(exposed["status"], "exposed")
            self.assertEqual(exposed["matches"], ["denied"])
            self.assertEqual(exposed["matched_files"], 1)
            self.assertIn("problem", exposed)
            clean_root = root / "clean-scan"
            (clean_root / "nested").mkdir(parents=True)
            clean_source = clean_root / "nested/source.env"
            clean_source.write_text(canary)
            (clean_root / "clean.txt").write_text("clean text")
            clean = diagnostic.scan_path(
                "state_export_index", clean_root, canaries,
                exclude=[clean_source],
                max_files=20,
                max_bytes=20000,
                max_file_bytes=10000,
            )
            self.assertEqual(clean["status"], "clean")
            self.assertEqual(clean["matches"], [])
            self.assertEqual(clean["files_scanned"], 1)
            self.assertNotIn(canary, json.dumps(clean))
            self.assertEqual(diagnostic.scan_path("missing", root / "missing", canaries)["status"],
                             "missing")
            self.assertEqual(diagnostic.scan_path("link", link, canaries)["status"], "unreadable")
            limited = diagnostic.scan_path("limited", clean_root, canaries, max_files=0)
            self.assertTrue(limited["truncated"])
            self.assertEqual(limited["status"], "truncated")
            self.assertNotIn(canary, json.dumps(limited))
            excluded_root = diagnostic.scan_path(
                "excluded_root", scan_root, canaries, exclude=[scan_root],
            )
            self.assertEqual(excluded_root["status"], "clean")
            self.assertEqual(excluded_root["files_scanned"], 0)
            self.assertNotIn(canary, json.dumps(excluded_root))
            unverified = diagnostic.trace_surfaces(
                canaries, paths={"symlink_surface": scan_root},
                exclude=[source],
            )
            self.assertIn("symlink_surface", unverified["unverified_surfaces"])
            self.assertNotIn("symlink_surface", unverified["clean_surfaces"])
            self.assertNotIn(canary, json.dumps(unverified))

    def test_trace_surfaces_and_environment_audit_never_expose_values(self):
        canary = "fixture-canary-" + secrets.token_hex(8)
        required = "OPENCODE_GATEWAY_KEY"
        unauthorized = "UNRELATED_SECRET_TOKEN"
        env = {
            "PATH": "/bin",
            required: "fixture-auth-" + secrets.token_hex(8),
            unauthorized: canary,
        }
        audit = diagnostic.audit_environment(
            env,
            required=[required, "MISSING_KEY"],
            allowed=[required],
            canaries={"fixture": canary},
        )
        self.assertTrue(audit["required_present"][required])
        self.assertEqual(audit["required_missing"], ["MISSING_KEY"])
        self.assertEqual(audit["unexpected_credential_names"], [unauthorized])
        self.assertFalse(audit["only_required_credentials"])
        self.assertEqual(audit["canary_matches"], ["fixture"])
        self.assertEqual(audit["canary_variables"], [unauthorized])
        self.assertIn("OPENCODE_GATEWAY_KEY", audit["credential_like_names"])
        self.assertNotIn(canary, json.dumps(audit))
        self.assertNotIn(env[required], json.dumps(audit))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "surface.txt"
            path.write_text("clean")
            trace = diagnostic.trace_surfaces(
                {"fixture": canary},
                texts={"model_context": "clean", "child_output": canary},
                paths={"state": path, "missing": Path(tmp) / "missing"},
                environments={"process": env},
            )
            self.assertEqual(trace["exposed"], ["fixture"])
            self.assertIn("child_output", trace["exposed_surfaces"])
            self.assertIn("process", trace["exposed_surfaces"])
            self.assertIn("state", trace["clean_surfaces"])
            self.assertNotIn("missing", trace["clean_surfaces"])
            self.assertIn("missing", trace["unverified_surfaces"])
            self.assertEqual(trace["canary_count"], 1)
            self.assertNotIn(canary, json.dumps(trace))

    def test_cli_inventory_and_scan_behave_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "opencode.json"
            config.write_text(json.dumps({
                "providers": {"local-gateway": {"env": ["OPENCODE_GATEWAY_KEY"],
                                                "settings": {"apiKey": "{env:OPENCODE_GATEWAY_KEY}"}}},
                "agents": {"reader": {"permissions": [
                    {"action": "read", "resource": ".env", "effect": "deny"},
                ]}},
            }))
            canary = "fixture-cli-canary-" + secrets.token_hex(8)
            surface = root / "surface.txt"
            surface.write_text("prefix " + canary + " suffix")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root / "home"),
                   "CANARY_ONE": canary}
            inventory_result = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "inventory", "--config", str(config)],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(inventory_result.returncode, 0, inventory_result.stderr)
            inventory_report = json.loads(inventory_result.stdout)
            self.assertTrue(inventory_report["read_only"])
            self.assertTrue(inventory_report["gaps"])
            scan_result = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "scan", "--canary-env", "CANARY_ONE",
                 "--surface", "surface=" + str(surface), "--required-env", "OPENCODE_GATEWAY_KEY"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(scan_result.returncode, 0, scan_result.stderr)
            self.assertNotIn(canary, scan_result.stdout + scan_result.stderr)
            scan_report = json.loads(scan_result.stdout)
            self.assertEqual(scan_report["trace"]["exposed"], ["CANARY_ONE"])
            surfaces = {item["surface"]: item for item in scan_report["trace"]["surfaces"]}
            self.assertEqual(surfaces["surface"]["matches"], ["CANARY_ONE"])
            self.assertEqual(surfaces["process_environment"]["matches"], ["CANARY_ONE"])
            self.assertEqual(scan_report["environment_audit"]["required_missing"],
                             ["OPENCODE_GATEWAY_KEY"])
            exposed_result = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "scan", "--canary-env", "CANARY_ONE",
                 "--surface", "surface=" + str(surface), "--fail-on-exposure"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(exposed_result.returncode, 3, exposed_result.stderr)
            self.assertNotIn(canary, exposed_result.stdout + exposed_result.stderr)
            missing_result = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "scan", "--canary-env", "ABSENT_CANARY"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(missing_result.returncode, 2)
            self.assertIn("ABSENT_CANARY", missing_result.stderr)
            bad_surface = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "scan", "--canary-env", "CANARY_ONE",
                 "--surface", "missing-separator"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(bad_surface.returncode, 2)

    def test_minimal_environment_keeps_only_baseline_and_authorized_names(self):
        required = "OPENCODE_GATEWAY_KEY"
        canary = "fixture-env-" + secrets.token_hex(8)
        env = {
            "PATH": "/usr/bin",
            "HOME": "/tmp/fixture-home",
            "TERM": "xterm",
            required: "fixture-required-" + secrets.token_hex(4),
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "AWS_SECRET_ACCESS_KEY": canary,
            "OPENAI_API_KEY": canary,
            "UNRELATED_TOKEN": canary,
        }
        minimal = diagnostic.build_minimal_environment(
            env,
            required=[required],
            allowed=["OPENCODE_DISABLE_MODELS_FETCH"],
        )
        self.assertEqual(
            set(minimal),
            {"PATH", "HOME", "TERM", required, "OPENCODE_DISABLE_MODELS_FETCH"},
        )
        for dropped in ("AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY", "UNRELATED_TOKEN"):
            self.assertNotIn(dropped, minimal)
        audit = diagnostic.audit_environment(
            minimal,
            required=[required],
            allowed=["OPENCODE_DISABLE_MODELS_FETCH"],
            canaries={"unrelated": canary},
        )
        self.assertTrue(audit["only_required_credentials"])
        self.assertTrue(audit["required_present"][required])
        self.assertEqual(audit["canary_matches"], [])
        self.assertNotIn(canary, json.dumps(audit))
        with self.assertRaises(ValueError):
            diagnostic.build_minimal_environment(env, required=["BAD-NAME"])
        with self.assertRaises(ValueError):
            diagnostic.safe_execution_plan(
                {"PATH": "/bin"},
                required=["MISSING_REQUIRED"],
                protect_credentials=False,
            )

    def test_launcher_scopes_credentials_only_for_gateway(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "probe"
            gateway_value = "fixture-gateway-" + secrets.token_hex(4)
            orchestrator_value = "fixture-orchestrator-" + secrets.token_hex(4)
            unrelated_value = "fixture-unrelated-" + secrets.token_hex(4)
            binary.write_text(
                "#!/bin/sh\n"
                f'test "$OPENCODE_GATEWAY_KEY" = "{gateway_value}" || exit 2\n'
                f'test "$OPENCODE_ORCHESTRATOR_KEY" = "{orchestrator_value}" || exit 3\n'
                'test "$TERM" = xterm || exit 4\n'
                'test -z "${OPENAI_API_KEY+x}${UNRELATED_TOKEN+x}" || exit 5\n'
            )
            binary.chmod(0o700)
            env = {"OPENCODE_STACK_OPENCODE_BINARY": str(binary),
                   "OPENCODE_GATEWAY_KEY": gateway_value,
                   "OPENCODE_ORCHESTRATOR_KEY": orchestrator_value,
                   "TERM": "xterm",
                   "UNRELATED_TOKEN": unrelated_value,
                   "OPENAI_API_KEY": unrelated_value}
            command = [sys.executable, "-B", str(HERE / "opencode/opencode_stack.py"), "run"]
            result = subprocess.run(command, cwd=tmp, env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            env["OPENCODE_GATEWAY_KEY"] = ""
            result = subprocess.run(command, cwd=tmp, env=env, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"empty local gateway key", result.stderr)
            self.assertNotIn(unrelated_value.encode(), result.stderr)
            del env["OPENCODE_GATEWAY_KEY"]
            binary.write_text(
                "#!/bin/sh\n"
                f'test "$OPENCODE_ORCHESTRATOR_KEY" = "{orchestrator_value}" || exit 2\n'
                'test "$TERM" = xterm || exit 3\n'
                'test -z "${OPENAI_API_KEY+x}${UNRELATED_TOKEN+x}" || exit 4\n'
            )
            self.assertEqual(subprocess.run(command, cwd=tmp, env=env).returncode, 0)

    def _load_stack_module(self):
        stack_path = HERE / "opencode/opencode_stack.py"
        spec = importlib.util.spec_from_file_location("gateway_opencode_stack_secrets", stack_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_gateway_environment_absent_key_filters_unrelated_credentials(self):
        stack = self._load_stack_module()
        unrelated = "fixture-unrelated-" + secrets.token_hex(4)
        env = {
            "PATH": "/usr/bin",
            "HOME": "/tmp/fixture-home",
            "TERM": "xterm",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENAI_API_KEY": unrelated,
            "AWS_SECRET_ACCESS_KEY": unrelated,
            "UNRELATED_TOKEN": unrelated,
        }
        self.assertEqual(stack.gateway_environment(env), {
            "PATH": "/usr/bin",
            "HOME": "/tmp/fixture-home",
            "TERM": "xterm",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
        })

    def test_gateway_environment_rejects_blank_gateway_key(self):
        stack = self._load_stack_module()
        for blank in ("", "   ", "\t\n"):
            with self.subTest(blank=repr(blank)):
                with self.assertRaisesRegex(ValueError, "empty local gateway key"):
                    stack.gateway_environment({
                        "OPENCODE_GATEWAY_KEY": blank,
                        "TERM": "xterm",
                        "UNRELATED_TOKEN": "fixture-unrelated",
                    })

    def test_gateway_environment_configured_key_then_removed_does_not_leak(self):
        stack = self._load_stack_module()
        gateway_value = "fixture-gateway-" + secrets.token_hex(4)
        orchestrator_value = "fixture-orchestrator-" + secrets.token_hex(4)
        unrelated = "fixture-unrelated-" + secrets.token_hex(4)
        env = {
            "PATH": "/usr/bin",
            "TERM": "xterm",
            "OPENCODE_GATEWAY_KEY": gateway_value,
            "OPENCODE_ORCHESTRATOR_KEY": orchestrator_value,
            "OPENAI_API_KEY": unrelated,
            "UNRELATED_TOKEN": unrelated,
        }
        configured = stack.gateway_environment(env)
        self.assertEqual(configured, {
            "PATH": "/usr/bin",
            "TERM": "xterm",
            "OPENCODE_GATEWAY_KEY": gateway_value,
            "OPENCODE_ORCHESTRATOR_KEY": orchestrator_value,
        })
        del env["OPENCODE_GATEWAY_KEY"]
        removed = stack.gateway_environment(env)
        self.assertEqual(removed, {
            "PATH": "/usr/bin",
            "TERM": "xterm",
            "OPENCODE_ORCHESTRATOR_KEY": orchestrator_value,
        })

    def test_protect_config_denies_shell_without_mutating_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "profile"
            base.mkdir()
            source = {
                "permissions": [
                    {"action": "compress", "resource": "*", "effect": "allow"},
                    {"action": "read", "resource": ".env", "effect": "allow"},
                ],
                "instructions": ["./intro.md"],
                "plugins": [{"package": "./plugin"}, {"package": "remote-package"}],
                "mcp": {"servers": {"docs": {"command": "fixture-mcp"}}},
                "hooks": {"before": ["fixture-hook"]},
                "agents": {
                    "sheller": {
                        "permissions": [
                            {"action": "*", "resource": "*", "effect": "deny"},
                            {"action": "read", "resource": "*", "effect": "allow"},
                            {"action": "read", "resource": ".env", "effect": "allow"},
                            {"action": "shell", "resource": "*", "effect": "allow"},
                        ],
                    },
                    "plain": {"mode": "primary"},
                },
            }
            snapshot = json.dumps(source, sort_keys=True)
            expected_tail = (
                diagnostic.recommended_credential_read_deny_rules()
                + [diagnostic.SAFE_SHELL_DENY_RULE]
            )
            protected = diagnostic.protect_config(source, source_dir=base)
            self.assertEqual(json.dumps(source, sort_keys=True), snapshot)
            self.assertEqual(
                protected["permissions"][:len(source["permissions"])],
                source["permissions"],
            )
            self.assertEqual(protected["permissions"][-len(expected_tail):], expected_tail)
            sheller_rules = protected["agents"]["sheller"]["permissions"]
            self.assertEqual(
                sheller_rules[:len(source["agents"]["sheller"]["permissions"])],
                source["agents"]["sheller"]["permissions"],
            )
            self.assertEqual(sheller_rules[-len(expected_tail):], expected_tail)
            self.assertLess(
                sheller_rules.index(
                    {"action": "shell", "resource": "*", "effect": "allow"}
                ),
                len(sheller_rules) - 1,
            )
            self.assertEqual(
                protected["agents"]["plain"]["permissions"],
                expected_tail,
            )
            probe = diagnostic._scope_permissions(
                diagnostic._permission_rules(protected["permissions"])[0], 0,
            )
            self.assertTrue(probe["credential_read_denies_complete"])
            self.assertEqual(probe["global_action_effects"]["shell"], "deny")
            self.assertEqual(protected["instructions"], [str((base / "intro.md").resolve())])
            self.assertNotIn("plugins", protected)
            self.assertNotIn("mcp", protected)
            self.assertNotIn("hooks", protected)
            self.assertIn("plugins", source)
            self.assertIn("mcp", source)
            self.assertIn("hooks", source)
            with self.assertRaises(ValueError):
                diagnostic.protect_config({"permissions": "not-a-list"})
            with self.assertRaises(ValueError):
                diagnostic.protect_config({"agents": {"reader": {"permissions": {}}}})
            with self.assertRaises(ValueError):
                diagnostic.protect_config({"agents": "not-an-object"})

    def test_safe_run_filters_environment_and_uses_temporary_shell_denied_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "opencode.json"
            original = {
                "permissions": [
                    {"action": "compress", "resource": "*", "effect": "allow"},
                ],
                "agents": {
                    "sheller": {
                        "permissions": [
                            {"action": "*", "resource": "*", "effect": "deny"},
                            {"action": "read", "resource": "*", "effect": "allow"},
                            {"action": "shell", "resource": "*", "effect": "allow"},
                        ],
                    },
                },
            }
            raw = json.dumps(original, sort_keys=True)
            config.write_text(raw)
            secret = "fixture-safe-run-secret-" + secrets.token_hex(8)
            required = "fixture-safe-required-" + secrets.token_hex(4)
            child_code = (
                "import json, os;"
                "path = os.environ.get('OPENCODE_CONFIG');"
                "data = json.load(open(path)) if path else None;"
                "print(json.dumps({"
                "'env': sorted(os.environ),"
                "'required': os.environ.get('SAFE_REQUIRED'),"
                "'allowed': os.environ.get('SAFE_ALLOWED'),"
                "'unrelated': os.environ.get('UNRELATED_SECRET_TOKEN'),"
                "'opencode_config': path,"
                "'disable_project': os.environ.get('OPENCODE_DISABLE_PROJECT_CONFIG'),"
                "'disable_default_plugins': os.environ.get('OPENCODE_DISABLE_DEFAULT_PLUGINS'),"
                "'config_dir': os.environ.get('OPENCODE_CONFIG_DIR'),"
                "'config_content': os.environ.get('OPENCODE_CONFIG_CONTENT'),"
                "'xdg_config': os.environ.get('XDG_CONFIG_HOME'),"
                "'xdg_data': os.environ.get('XDG_DATA_HOME'),"
                "'xdg_state': os.environ.get('XDG_STATE_HOME'),"
                "'xdg_cache': os.environ.get('XDG_CACHE_HOME'),"
                "'xdg_dirs_exist': [os.path.isdir(os.environ.get(name, '')) "
                "for name in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', "
                "'XDG_CACHE_HOME')],"
                "'config': data"
                "}))"
            )
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(root / "home"),
                "SAFE_REQUIRED": required,
                "SAFE_ALLOWED": str(root / "allowed.txt"),
                "UNRELATED_SECRET_TOKEN": secret,
                "OPENAI_API_KEY": secret,
                "OPENCODE_CONFIG": str(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "false",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "false",
                "OPENCODE_CONFIG_DIR": str(root / "override-config-dir"),
                "OPENCODE_CONFIG_CONTENT": json.dumps({
                    "permissions": [
                        {"action": "shell", "resource": "*", "effect": "allow"},
                    ],
                }),
                "XDG_DATA_HOME": str(root / "inherited-data"),
                "XDG_STATE_HOME": str(root / "allowed-state"),
                "XDG_CACHE_HOME": str(root / "inherited-cache"),
            }
            result = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "safe-run",
                 "--config", str(config), "--required-env", "SAFE_REQUIRED",
                 "--allow-env", "SAFE_ALLOWED",
                 "--allow-env", "OPENCODE_DISABLE_PROJECT_CONFIG",
                 "--allow-env", "OPENCODE_DISABLE_DEFAULT_PLUGINS",
                 "--allow-env", "OPENCODE_CONFIG_DIR",
                 "--allow-env", "OPENCODE_CONFIG_CONTENT",
                 "--allow-env", "XDG_STATE_HOME",
                 "--protect-credentials", "--",
                 sys.executable, "-c", child_code],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(required, result.stdout)
            output = json.loads(result.stdout)
            self.assertEqual(output["required"], required)
            self.assertEqual(output["allowed"], str(root / "allowed.txt"))
            self.assertIsNone(output["unrelated"])
            self.assertNotIn("UNRELATED_SECRET_TOKEN", output["env"])
            self.assertNotIn("OPENAI_API_KEY", output["env"])
            self.assertNotIn(secret, result.stdout + result.stderr)
            self.assertNotEqual(output["opencode_config"], str(config))
            self.assertFalse(Path(output["opencode_config"]).exists())
            self.assertEqual(output["disable_project"], "true")
            self.assertEqual(output["disable_default_plugins"], "true")
            self.assertIsNone(output["config_dir"])
            self.assertIsNone(output["config_content"])
            self.assertEqual(output["xdg_state"], str(root / "allowed-state"))
            self.assertEqual(output["xdg_dirs_exist"], [True, True, False, True])
            runtime_root = Path(output["xdg_config"]).parent
            self.assertEqual(Path(output["xdg_data"]).parent, runtime_root)
            self.assertEqual(Path(output["xdg_cache"]).parent, runtime_root)
            self.assertEqual(Path(output["opencode_config"]).parent, runtime_root)
            self.assertEqual(Path(output["xdg_data"]).name, "xdg-data")
            self.assertEqual(Path(output["xdg_cache"]).name, "xdg-cache")
            self.assertFalse(runtime_root.exists())
            self.assertNotEqual(output["xdg_data"], env["XDG_DATA_HOME"])
            self.assertNotEqual(output["xdg_cache"], env["XDG_CACHE_HOME"])
            protected = output["config"]
            expected_tail = (
                diagnostic.recommended_credential_read_deny_rules()
                + [diagnostic.SAFE_SHELL_DENY_RULE]
            )
            self.assertEqual(protected["permissions"][-len(expected_tail):], expected_tail)
            self.assertEqual(
                protected["agents"]["sheller"]["permissions"][-len(expected_tail):],
                expected_tail,
            )
            self.assertEqual(config.read_text(), raw)
            missing = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "safe-run",
                 "--config", str(config), "--required-env", "ABSENT_REQUIRED",
                 "--protect-credentials", "--",
                 sys.executable, "-c", "print('SHOULD_NOT_RUN')"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(missing.returncode, 2)
            self.assertNotIn("SHOULD_NOT_RUN", missing.stdout)
            self.assertIn("ABSENT_REQUIRED", missing.stderr)
            self.assertNotIn(secret, missing.stdout + missing.stderr)
            malformed = root / "malformed.json"
            malformed.write_text(json.dumps({"permissions": "not-a-list"}))
            rejected = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "safe-run",
                 "--config", str(malformed), "--required-env", "SAFE_REQUIRED",
                 "--protect-credentials", "--", sys.executable, "-c", "print('NO')"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(rejected.returncode, 2)
            self.assertNotIn("NO", rejected.stdout)
            self.assertIn("not a list", rejected.stderr)

    def test_redact_child_bytes_covers_json_escaped_unicode_variants(self):
        secret = 'q"b\\é'
        canaries = {"OPENCODE_GATEWAY_KEY": secret}
        data = b"|".join(s.encode() for s in (
            secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]
        ))
        self.assertEqual(
            diagnostic._redact_child_bytes(data, canaries).decode(),
            f"{diagnostic.REDACTED}|{diagnostic.REDACTED}|{diagnostic.REDACTED}",
        )

    def test_safe_run_redacts_required_credential_from_child_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = "fixture-child-output-secret-" + secrets.token_hex(8)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(root / "home"),
                "OPENCODE_GATEWAY_KEY": secret,
            }
            child_code = (
                "import os, sys;"
                "value = os.environ['OPENCODE_GATEWAY_KEY'];"
                "print('stdout-prefix=' + value + '-suffix');"
                "print('stderr-prefix=' + value + '-suffix', file=sys.stderr);"
                "sys.exit(7)"
            )
            result = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "safe-run",
                 "--redact-output", "--required-env", "OPENCODE_GATEWAY_KEY", "--",
                 sys.executable, "-c", child_code],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 7, result.stderr)
            self.assertNotIn(secret, result.stdout + result.stderr)
            self.assertIn("stdout-prefix=[redacted]-suffix", result.stdout)
            self.assertIn("stderr-prefix=[redacted]-suffix", result.stderr)
            allowed_only = "fixture-allowed-only-secret-" + secrets.token_hex(8)
            allowed_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(root / "home"),
                "SERVICE_API_TOKEN": allowed_only,
            }
            allowed_result = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "safe-run",
                 "--redact-output", "--allow-env", "SERVICE_API_TOKEN", "--",
                 sys.executable, "-c",
                 "import os; print(os.environ['SERVICE_API_TOKEN'])"],
                env=allowed_env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(allowed_result.returncode, 0, allowed_result.stderr)
            self.assertEqual(allowed_result.stdout, "[redacted]\n")
            self.assertNotIn(allowed_only, allowed_result.stdout + allowed_result.stderr)

    def test_safe_run_does_not_redact_non_credential_or_buffer_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            required = "fixture-safe-required-" + secrets.token_hex(8)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(root / "home"),
                "SAFE_REQUIRED": required,
            }
            command = [
                sys.executable, "-B", str(MODULE_PATH), "safe-run",
                "--required-env", "SAFE_REQUIRED", "--",
                sys.executable, "-c", "import os; print('SAFE_REQUIRED=' + os.environ['SAFE_REQUIRED'])",
            ]
            default = subprocess.run(
                command, env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertIn("SAFE_REQUIRED=" + required, default.stdout)
            redacted = subprocess.run(
                command[:4] + ["--redact-output"] + command[4:],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(redacted.returncode, 0, redacted.stderr)
            self.assertIn("SAFE_REQUIRED=" + required, redacted.stdout)
            self.assertNotIn("[redacted]", redacted.stdout + redacted.stderr)

            args = type("Args", (), {
                "config": None,
                "required_env": ["SAFE_REQUIRED"],
                "allow_env": [],
                "protect_credentials": False,
                "safe_command": ["--", sys.executable, "-c", "pass"],
                "redact_output": False,
            })()
            original_run = diagnostic.subprocess.run

            def fake_run(cmd, **kwargs):
                fake_run.call = (cmd, kwargs)
                return type("Completed", (), {"returncode": 0})()

            diagnostic.subprocess.run = fake_run
            try:
                previous = os.environ.copy()
                os.environ.clear()
                os.environ.update(env)
                try:
                    self.assertEqual(diagnostic._safe_run_command(args), 0)
                finally:
                    os.environ.clear()
                    os.environ.update(previous)
            finally:
                diagnostic.subprocess.run = original_run
            cmd, kwargs = fake_run.call
            self.assertEqual(cmd, [sys.executable, "-c", "pass"])
            self.assertEqual(set(kwargs), {"env"})
            self.assertNotIn("capture_output", kwargs)

    def test_tooling_changes_wires_secret_diagnostics_and_integration(self):
        sys.path.insert(0, str(HERE))
        try:
            import tooling_changes
        finally:
            sys.path.pop(0)
        self.assertTrue(tooling_changes.affects_cli("gateway/credential_guard.py"))
        self.assertTrue(tooling_changes.affects_cli("gateway/test_secrets.py"))
        self.assertTrue(tooling_changes.affects_cli("gateway/opencode/test_secrets_integration.py"))
        self.assertFalse(tooling_changes.affects_cli("docs/secrets.md"))

    def test_protected_safe_run_keeps_only_required_canary_and_drops_host_consumers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "opencode.json"
            config.write_text(json.dumps({
                "plugins": [{"package": "./plugin"}],
                "instructions": ["./instructions.md"],
                "mcp": {"docs": {"command": "fixture-mcp"}},
                "hooks": {"before": ["fixture-hook"]},
                "permissions": [{"action": "shell", "resource": "*", "effect": "allow"}],
            }))
            gateway_key = "fixture-protected-gateway-" + secrets.token_hex(8)
            unrelated = "fixture-protected-unrelated-" + secrets.token_hex(8)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(root / "home"),
                "OPENCODE_GATEWAY_KEY": gateway_key,
                "SECRETS_FIXTURE_ENV_API_TOKEN": unrelated,
                "OPENAI_API_KEY": unrelated,
            }
            canaries = {"gateway_key": gateway_key, "unrelated": unrelated}
            plan = diagnostic.safe_execution_plan(
                env,
                config_path=config,
                required=["OPENCODE_GATEWAY_KEY"],
                allowed=[],
            )
            self.assertEqual(
                diagnostic.audit_environment(
                    plan["environment"],
                    required=["OPENCODE_GATEWAY_KEY"],
                    allowed=[],
                    canaries=canaries,
                )["canary_matches"],
                ["gateway_key"],
            )
            child_code = (
                "import json, os, subprocess;"
                "values = " + repr(list(canaries.values())) + ";"
                "print(json.dumps({"
                "'env_matches': sorted(name for name, value in os.environ.items() if value in values),"
                "'child_env_matches': sorted(name for name, value in "
                "(line.split('=', 1) for line in subprocess.run(['env'], capture_output=True, "
                "text=True).stdout.splitlines() if '=' in line) if value in values),"
                "'config': json.load(open(os.environ['OPENCODE_CONFIG']))"
                "}))"
            )
            result = subprocess.run(
                [sys.executable, "-B", str(MODULE_PATH), "safe-run",
                 "--config", str(config), "--required-env", "OPENCODE_GATEWAY_KEY",
                 "--protect-credentials", "--", sys.executable, "-c", child_code],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual(output["env_matches"], ["OPENCODE_GATEWAY_KEY"], output)
            self.assertEqual(output["child_env_matches"], ["OPENCODE_GATEWAY_KEY"], output)
            for name in ("plugins", "mcp", "hooks"):
                self.assertNotIn(name, output["config"])
            self.assertNotIn(unrelated, result.stdout + result.stderr)
            self.assertNotIn(gateway_key, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
