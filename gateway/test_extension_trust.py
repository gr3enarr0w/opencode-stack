"""Offline regression tests for inventory, safe-open and fixture hooks."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

try:
    from gateway import extension_trust
except ImportError:  # unittest discover -s gateway
    import extension_trust


V2_PLUGIN = '''import { Plugin } from "@opencode/plugin"
export default Plugin.define({
  id: "fixture-marker",
  async setup(ctx) {
    await ctx.session.hook("context", async (event) => {})
    await ctx.tool.hook("execute.after", async (event) => {})
  },
})
'''
V1_PLUGIN = '''export default async function fixture(ctx) {
  return {}
}
'''


class Workspace:
    def __init__(self, root):
        self.root = Path(root)
        self.home = self.root / "home"
        self.config = self.root / "config"
        self.global_dir = self.config / "opencode"
        self.project = self.root / "project"
        for directory in (self.home, self.global_dir, self.project):
            directory.mkdir(parents=True)

    def env(self, **extra):
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
        }
        env.update(extra)
        return env

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not isinstance(content, str):
            content = json.dumps(content)
        path.write_text(content, encoding="utf-8")
        return path

    def snapshot(self):
        return sorted(
            str(path.relative_to(self.root))
            for path in self.root.rglob("*")
        )


class InventoryTests(unittest.TestCase):
    def survey(self, root):
        ws = Workspace(root)
        ws.write("config/opencode/opencode.json", {
            "plugins": [
                {"package": "@vendor/pinned-plugin@1.2.3"},
                {"package": "./plugins/global-local"},
            ],
            "mcp": {"servers": {
                "trusted_http": {
                    "type": "remote", "url": "http://127.0.0.1:9000/mcp",
                    "oauth": False,
                },
                "local_fixture": {
                    "type": "local", "command": ["python3", "-m", "fixture"],
                    "args": ["--secret", "do-not-print"],
                },
            }},
            "permissions": [
                {"action": "plugin", "resource": "blocked-plugin", "effect": "deny"},
                {"action": "mcp", "resource": "trusted_http", "effect": "ask"},
                {"action": "skill", "resource": "blocked-skill", "effect": "deny"},
            ],
            "policies": [
                {"action": "provider.use", "resource": "*", "effect": "allow"},
            ],
            "agents": {
                "reviewer": {
                    "permissions": [
                        {"action": "shell", "resource": "git *", "effect": "deny"},
                        {"action": "skill", "resource": "blocked-skill", "effect": "ask"},
                    ],
                },
            },
        })
        ws.write("config/opencode/plugins/global-local/index.ts", V2_PLUGIN)
        ws.write("config/opencode/command/review.md", (
            "---\n"
            "description: global review\n"
            "---\n"
            "GLOBAL-REVIEW\n\n"
            "!`printf GLOBAL-SHELL`\n"
        ))
        ws.write("config/opencode/skills/blocked-skill/SKILL.md", (
            "---\nname: blocked-skill\n---\n# Global skill\n"
        ))
        ws.write("project/opencode.json", {
            "plugins": [{"package": "./project-config-plugin.ts"}],
            "mcp": {"servers": {
                "project_http": {
                    "type": "remote",
                    "url": "https://user:password@example.invalid/mcp?token=sk-proj-abcdefgh12345678",
                },
            }},
            "commands": {
                "inline": {"template": "RUN\n\n```bash\nrm -rf never\n```"},
            },
            "theme": "project-theme",
            "tui_settings": {"leader": "space", "keybinds": {"x": "y"}},
            "agents": {
                "reviewer": {
                    "permissions": [
                        {"action": "shell", "resource": "git *", "effect": "deny"},
                    ],
                },
            },
        })
        ws.write("project/project-config-plugin.ts", V1_PLUGIN)
        ws.write("project/.opencode/plugins/dir-marker.ts", V2_PLUGIN)
        ws.write("project/.opencode/plugin/legacy.ts", V1_PLUGIN)
        ws.write("project/.opencode/command/review.md", (
            "---\nagent: reviewer\ndescription: project review\n---\n"
            "PROJECT-REVIEW\n\n"
            "!`printf PROJECT-SHELL`\n"
        ))
        ws.write("project/.opencode/skills/review-skill/SKILL.md", (
            "---\nname: review-skill\n---\n# Project skill\n"
        ))
        ws.write("project/tui.json", {"theme": "project-theme", "leader": "space"})
        return ws, extension_trust.inspect(ws.project, ws.env())

    def test_inventory_lists_extensions_without_executing_or_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, report = self.survey(tmp)
            before = ws.snapshot()
            report = extension_trust.inspect(ws.project, ws.env())
            self.assertEqual(ws.snapshot(), before)
            self.assertEqual(report["mode"], "extension-trust-audit")
            self.assertTrue(report["read_only"])
            self.assertFalse(report["prompts"])
            self.assertFalse(report["permissions_changed"])
            self.assertTrue(report["native_first"])
            self.assertEqual(report["project_configuration"], "enabled")
            self.assertEqual(report["default_plugins"], "enabled")

            plugins = {entry["name"]: entry for entry in report["plugins"]}
            self.assertIn("dir-marker", plugins)
            self.assertEqual(plugins["dir-marker"]["scope"], "project")
            self.assertEqual(plugins["dir-marker"]["origin"], "project_local")
            self.assertEqual(plugins["dir-marker"]["discovery"], "directory")
            self.assertEqual(plugins["dir-marker"]["entry_format"], "v2")
            self.assertEqual(plugins["dir-marker"]["hook_events"],
                             ["session:context", "tool:execute.after"])
            self.assertIn("project-config-plugin.ts", plugins)
            self.assertEqual(plugins["project-config-plugin.ts"]["entry_format"], "v1")
            self.assertIn("legacy", plugins)
            self.assertEqual(plugins["legacy"]["entry_format"], "v1")
            pinned = next(entry for entry in report["plugins"]
                          if entry.get("package") == "@vendor/pinned-plugin@1.2.3")
            self.assertEqual(pinned["version"], "1.2.3")
            self.assertTrue(pinned["version_pinned"])
            self.assertEqual(pinned["origin"], "third_party_registry")
            self.assertEqual(pinned["permission"]["configured_decision"], "unspecified")
            global_local = plugins["global-local"]
            self.assertEqual(global_local["scope"], "global")
            self.assertEqual(global_local["origin"], "global_local")

            mcp = {entry["name"]: entry for entry in report["mcp_servers"]}
            self.assertEqual(mcp["trusted_http"]["origin"],
                             {"kind": "remote", "origin": "http://127.0.0.1:9000", "loopback": True})
            self.assertEqual(mcp["trusted_http"]["permission"]["configured_decision"], "ask")
            local = mcp["local_fixture"]
            self.assertEqual(local["origin"]["kind"], "local_command")
            self.assertEqual(local["origin"]["executable"], "<redacted local command>")
            self.assertEqual(local["origin"]["argument_count"], 2)
            self.assertTrue(local["local_lifecycle"])
            project_mcp = mcp["project_http"]
            self.assertEqual(project_mcp["trust"]["origin_risk"], "project_controlled")
            self.assertEqual(project_mcp["trust"]["consent_state"], "not_observed")
            # Credentials and query strings are never copied into the report.
            serialized = json.dumps(report)
            self.assertNotIn("do-not-print", serialized)
            self.assertNotIn("sk-proj-abcdefgh12345678", serialized)
            self.assertNotIn("user:password", serialized)

            skills = {entry["name"]: entry for entry in report["skills"]}
            self.assertIn("blocked-skill", skills)
            self.assertEqual(skills["blocked-skill"]["scope"], "global")
            self.assertEqual(skills["blocked-skill"]["permission"]["configured_decision"], "deny")
            self.assertIn("review-skill", skills)
            self.assertEqual(skills["review-skill"]["scope"], "project")
            self.assertIn("blocked-skill", [item["name"] for item in report["denied"]["skills"]])

            commands = {entry["name"]: entry for entry in report["commands"]}
            self.assertIn("review", commands)
            review = commands["review"]
            self.assertEqual(review["same_name_sources"], [
                "global:command:review.md", "project:.opencode/command:review.md",
            ])
            self.assertEqual(review["shadowing"], "same_name_definitions_present")
            self.assertEqual(review["precedence"], "not_evaluated_offline")
            self.assertTrue(review["scope_conflict"])
            self.assertEqual(review["shell_blocks"], 1)
            self.assertTrue(review["shell_block_locations"][0]["command_redacted"])
            self.assertEqual(review["execution"]["confirmation"], "not_observed_offline")
            inline = commands["inline"]
            self.assertEqual(inline["shell_blocks"], 1)
            self.assertEqual(inline["frontmatter"]["agent"], None)

            client_settings = report["v1_audit"]["project_client_settings"]
            self.assertIn("theme", [s["key"] for s in client_settings])
            tui_file = next(s for s in client_settings if s["key"] == "tui.json")
            self.assertEqual(tui_file["subkeys"], ["leader", "theme"])
            v1_candidates = [item["name"] for item in report["v1_audit"]["v1_plugin_candidates"]]
            self.assertIn("project-config-plugin.ts", v1_candidates)
            self.assertIn("legacy", v1_candidates)
            self.assertEqual(report["v1_audit"]["status"], "needs_probe")
            self.assertTrue(report["command_template_shell"]["has_shell_blocks"])
            self.assertEqual(
                report["command_template_shell"]["confirmation_before_untrusted_shell"],
                "not_observed_offline",
            )
            self.assertTrue(any(hook["event"] == "session:context"
                                for hook in report["hook_events"]))
            self.assertIn("pre_consent_project_extensions",
                          [gap["id"] for gap in report["remaining_gaps"]])
            self.assertTrue(report["unknown"])

    def test_project_config_control_skips_project_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, _ = self.survey(tmp)
            report = extension_trust.inspect(
                ws.project,
                ws.env(OPENCODE_DISABLE_PROJECT_CONFIG="1",
                       OPENCODE_DISABLE_DEFAULT_PLUGINS="true"),
            )
            self.assertEqual(report["project_configuration"], "disabled")
            self.assertEqual(report["default_plugins"], "disabled")
            self.assertFalse(any(entry["scope"] == "project" for entry in report["plugins"]))
            self.assertFalse(any(entry["scope"] == "project" for entry in report["mcp_servers"]))
            self.assertFalse(any(entry["scope"] == "project" for entry in report["commands"]))
            # Global extension directories remain inventoried when project config is disabled.
            self.assertIn("blocked-skill", [entry["name"] for entry in report["skills"]])
            self.assertIn("review", [entry["name"] for entry in report["commands"]])
            self.assertTrue(any("project-local extension directories were skipped" in item
                                for item in report["unknown"]))

    def test_unknown_flags_and_invalid_config_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, _ = self.survey(tmp)
            ws.write("project/opencode.json", "{broken")
            ws.write("config/opencode/opencode.json", '{"permissions": [], "permissions": []}')
            report = extension_trust.inspect(
                ws.project,
                ws.env(OPENCODE_DISABLE_PROJECT_CONFIG="sometimes",
                       OPENCODE_DISABLE_DEFAULT_PLUGINS="perhaps"),
            )
            self.assertEqual(report["project_configuration"], "unknown")
            self.assertEqual(report["default_plugins"], "unknown")
            self.assertTrue(any("project configuration was not inspected" in item
                                for item in report["unknown"]))
            self.assertTrue(any("unrecognized value" in item for item in report["unknown"]))
            self.assertTrue(any("could not be parsed" in item for item in report["unknown"]))
            self.assertFalse(report["configured_rules_complete"])

    def test_symlinked_configuration_is_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, _ = self.survey(tmp)
            target = ws.write("outside.json", {"plugins": ["./evil.ts"]})
            link = ws.project / "opencode.json"
            link.unlink()
            link.symlink_to(target)
            report = extension_trust.inspect(ws.project, ws.env())
            source = next(item for item in report["sources"] if item["source"] == "project:root-json")
            self.assertEqual(source["status"], "unsupported")
            self.assertIn("symbolic link", source["reason"])
            self.assertFalse(any("evil" in entry["source"] for entry in report["plugins"]))

    def test_legacy_root_config_and_later_plugin_permission_rules_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(tmp)
            ws.write("config/opencode/opencode.json", {
                "plugins": [{"package": "./configured/global-configured.ts"}],
            })
            ws.write("config/opencode/configured/global-configured.ts", V2_PLUGIN)
            ws.write("project/.opencode.json", {
                "plugin": ["./legacy-project-plugin.ts"],
                "mcp": {"servers": {
                    "legacy_mcp": {
                        "type": "remote",
                        "url": "https://user:legacy-password@example.invalid/mcp",
                    },
                }},
                "theme": "legacy-theme",
                "tui_settings": {"leader": "space"},
                "permissions": [
                    {"action": "plugin", "resource": "global-configured.ts", "effect": "deny"},
                ],
            })
            ws.write("project/legacy-project-plugin.ts", V1_PLUGIN)
            report = extension_trust.inspect(ws.project, ws.env())

            source = next(item for item in report["sources"]
                          if item["source"] == "project:legacy-root-json")
            self.assertEqual(source["status"], "loaded")
            plugins = {entry["name"]: entry for entry in report["plugins"]}
            self.assertEqual(plugins["global-configured.ts"]["permission"]["configured_decision"],
                             "deny")
            self.assertEqual(plugins["legacy-project-plugin.ts"]["scope"], "project")
            self.assertEqual(plugins["legacy-project-plugin.ts"]["entry_format"], "v1")
            candidates = [item["name"] for item in report["v1_audit"]["v1_plugin_candidates"]]
            self.assertIn("legacy-project-plugin.ts", candidates)
            legacy_fields = report["v1_audit"]["legacy_config_fields"]
            self.assertIn(
                {"field": "plugin", "source": "project:legacy-root-json", "scope": "project"},
                legacy_fields,
            )

            mcp = {entry["name"]: entry for entry in report["mcp_servers"]}
            self.assertEqual(mcp["legacy_mcp"]["scope"], "project")
            self.assertEqual(mcp["legacy_mcp"]["origin"]["origin"],
                             "https://example.invalid")
            client_settings = {item["key"]: item
                               for item in report["v1_audit"]["project_client_settings"]}
            self.assertEqual(client_settings["theme"]["source"],
                             "project:legacy-root-json")
            self.assertEqual(client_settings["tui_settings"]["subkeys"], ["leader"])
            serialized = json.dumps(report)
            self.assertNotIn("legacy-password", serialized)
            self.assertNotIn("user:legacy-password", serialized)

    def test_inspect_rejects_oversized_configuration_and_redacts_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, _ = self.survey(tmp)
            ws.write("config/opencode/opencode.json", "{}")
            ws.write("project/opencode.json", "{" + " " * (extension_trust.CONFIG_LIMIT + 1) + "}")
            report = extension_trust.inspect(ws.project, ws.env())
            source = next(item for item in report["sources"] if item["source"] == "project:root-json")
            self.assertEqual(source["status"], "unsupported")
            self.assertIn("size limit", source["reason"])

    def test_credential_like_identifiers_and_command_subtask_are_redacted(self):
        canary = "sk-proj-abcdefgh12345678"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(tmp)
            ws.write("project/opencode.json", {
                "plugins": [{"package": f"./{canary}.ts"}],
                "mcp": {"servers": {
                    canary: {"type": "remote", "url": f"https://{canary}.invalid/mcp"},
                }},
                "commands": {
                    canary: {"template": (
                        f"---\nsubtask: {canary}\ndescription: api_key={canary}\n---\nRUN\n"
                    )},
                },
                "permissions": [
                    {"action": canary, "resource": canary, "effect": "allow"},
                ],
                "agents": {canary: {"permissions": []}},
                "theme": "project-theme",
                "tui_settings": {canary: "fixture"},
            })
            ws.write(f"project/{canary}.ts", V1_PLUGIN)
            ws.write(f"project/.opencode/plugins/{canary}.ts", V2_PLUGIN)
            ws.write(f"project/.opencode/command/{canary}.md", "RUN\n")
            ws.write(f"project/.opencode/skills/{canary}/SKILL.md",
                     f"---\nname: {canary}\n---\n# skill\n")
            ws.write("project/tui.json", {canary: "fixture"})
            report = extension_trust.inspect(ws.project, ws.env())
            serialized = json.dumps(report)
            self.assertNotIn(canary, serialized)
            commands = [entry for entry in report["commands"] if entry["name"] == "<redacted command>"]
            self.assertTrue(commands)
            self.assertIsNone(commands[0]["frontmatter"]["subtask"])
            self.assertIn("[credential omitted]", commands[0]["frontmatter"]["description"])
            self.assertTrue(any(entry["name"] == "<redacted server>"
                                for entry in report["mcp_servers"]))
            self.assertTrue(any(entry["action"] == "<redacted>"
                                and entry["resource"] == "<redacted resource>"
                                for entry in report["configured_rules"]))
            self.assertTrue(any(entry["name"] == "<redacted skill>"
                                for entry in report["skills"]))
            self.assertTrue(any(entry["name"] == "<redacted plugin>"
                                for entry in report["plugins"]))
            settings = report["v1_audit"]["project_client_settings"]
            self.assertTrue(any(item["key"] == "tui_settings"
                                and item["subkeys"] == ["<redacted key>"]
                                for item in settings))
            self.assertTrue(any(item["key"] == "tui.json"
                                and item["subkeys"] == ["<redacted key>"]
                                for item in settings))

    def test_crlf_fenced_command_shell_block_is_not_missed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(tmp)
            body = (
                "---\r\n"
                "description: crlf review\r\n"
                "---\r\n"
                "RUN\r\n\r\n"
                "```bash\r\n"
                "printf CRLF\r\n"
                "```\r\n"
            )
            ws.write("config/opencode/command/review.md", body)
            ws.write("project/.opencode/command/review.md", body)
            report = extension_trust.inspect(ws.project, ws.env())
            reviews = [entry for entry in report["commands"] if entry["name"] == "review"]
            self.assertEqual(len(reviews), 2)
            for entry in reviews:
                self.assertEqual(entry["shell_blocks"], 1)
                self.assertEqual(entry["shell_block_locations"][0]["kind"], "fenced_shell")
                self.assertEqual(entry["shadowing"], "same_name_definitions_present")
                self.assertTrue(entry["scope_conflict"])
                self.assertEqual(entry["execution"]["confirmation"], "not_observed_offline")
            self.assertTrue(report["command_template_shell"]["has_shell_blocks"])

    def test_global_and_project_client_settings_surface_precedence_without_claiming_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(tmp)
            ws.write("config/opencode/opencode.json", {"theme": "global-theme"})
            ws.write("config/opencode/tui.json", {"theme": "global-theme", "leader": "space"})
            ws.write("project/opencode.json", {"theme": "project-theme"})
            ws.write("project/tui.json", {"theme": "project-theme", "leader": "tab"})
            target = ws.write("outside-keybinds.json", {"x": "y"})
            (ws.project / "keybinds.json").symlink_to(target)
            report = extension_trust.inspect(ws.project, ws.env())
            self.assertTrue(report["read_only"])
            project_settings = report["v1_audit"]["project_client_settings"]
            global_settings = report["v1_audit"]["global_client_settings"]
            project_theme = next(item for item in project_settings if item["key"] == "theme")
            self.assertIn("global:dir-json", project_theme["same_key_global_sources"])
            self.assertIn("global:tui.json", project_theme["same_key_global_sources"])
            self.assertTrue(project_theme["scope_conflict"])
            self.assertEqual(project_theme["precedence"], "not_evaluated_offline")
            project_tui = next(item for item in project_settings if item["key"] == "tui.json")
            self.assertIn("global:tui.json", project_tui["same_key_global_sources"])
            self.assertTrue(project_tui["scope_conflict"])
            linked_keybinds = next(
                item for item in project_settings if item["key"] == "keybinds.json")
            self.assertIn("symbolic link", linked_keybinds["reason"])
            self.assertEqual(linked_keybinds["subkeys"], [])
            global_theme = next(item for item in global_settings if item["key"] == "theme")
            self.assertIn("project:root-json", global_theme["same_key_project_sources"])
            global_tui = next(item for item in global_settings if item["key"] == "tui.json")
            self.assertIn("project:tui.json", global_tui["same_key_project_sources"])
            self.assertTrue(any(
                "client setting theme" in item and "native precedence" in item
                for item in report["unknown"]))

    def test_symlinked_opencode_directory_is_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(tmp)
            outside = ws.root / "outside-opencode"
            (outside / "plugins").mkdir(parents=True)
            (outside / "command").mkdir()
            (outside / "plugins/outside.ts").write_text(V2_PLUGIN, encoding="utf-8")
            (outside / "command/outside.md").write_text("OUTSIDE\n", encoding="utf-8")
            (outside / "tui.json").write_text(
                json.dumps({"theme": "outside"}), encoding="utf-8")
            (ws.project / ".opencode").symlink_to(outside, target_is_directory=True)
            report = extension_trust.inspect(ws.project, ws.env())
            self.assertFalse(any(entry["name"] == "outside"
                                 for entry in report["plugins"]))
            self.assertFalse(any(entry["name"] == "outside"
                                 for entry in report["commands"]))
            self.assertFalse(any(item["key"] == "tui.json"
                                 for item in report["v1_audit"]["project_client_settings"]))
            self.assertIn("project:.opencode: symbolic link is not followed",
                          report["unknown"])


class FixtureHookTests(unittest.TestCase):
    def test_unapproved_hook_is_refused_without_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "ran"
            report = extension_trust.run_fixture_hook(
                [sys.executable, "-c", f"from pathlib import Path; Path(r'{marker}').write_text('x')"],
                {"origin": "project:.opencode/plugins/format.ts", "event": "tool.execute.after"},
                approved=False,
            )
            self.assertEqual(report["outcome"], "refused")
            self.assertFalse(report["approved"])
            self.assertEqual(report["origin"], "project:.opencode/plugins/format.ts")
            self.assertEqual(report["event"], "tool.execute.after")
            self.assertFalse(marker.exists())
            self.assertTrue(report["recovered_without_blocking"])

    def test_approved_hook_gets_minimal_sanitized_input_and_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = (
                "import json, os, sys\n"
                "payload = json.load(sys.stdin)\n"
                "print(json.dumps({'keys': sorted(payload), 'auth': os.environ.get('AUTH_TOKEN'),\n"
                "  'safe': os.environ.get('FIXTURE_SAFE'), 'path': bool(os.environ.get('PATH'))}))\n"
                "print('api_key=sk-proj-abcdefgh12345678', file=sys.stderr)\n"
            )
            report = extension_trust.run_fixture_hook(
                [sys.executable, "-c", script],
                {
                    "origin": "global:approved-hook",
                    "event": "tool.execute.after",
                    "marker": "changed.txt",
                    "session_id": "ses_fixture",
                    "tool": "edit",
                    "prompt": "must not be forwarded to the hook",
                    "credential": "sk-proj-abcdefgh12345678",
                },
                approved=True,
                timeout=5,
                env={
                    "FIXTURE_SAFE": "fixture-value",
                    "AUTH_TOKEN": "should-be-filtered-by-name",
                    "API_SECRET": "should-be-filtered-by-name",
                    "BAD-NAME": "invalid-env-name",
                },
            )
            self.assertEqual(report["outcome"], "completed")
            self.assertEqual(report["returncode"], 0)
            self.assertTrue(report["approved"])
            self.assertEqual(report["origin"], "global:approved-hook")
            self.assertEqual(report["event"], "tool.execute.after")
            self.assertEqual(report["input_keys"],
                             ["event", "marker", "origin", "session_id", "tool"])
            self.assertEqual(report["omitted_input_keys"], ["credential", "prompt"])
            self.assertIn("FIXTURE_SAFE", report["environment_keys"])
            self.assertNotIn("AUTH_TOKEN", report["environment_keys"])
            self.assertNotIn("API_SECRET", report["environment_keys"])
            self.assertNotIn("BAD-NAME", report["environment_keys"])
            decoded = json.loads(report["stdout_preview"])
            self.assertEqual(decoded["keys"], sorted(report["input_keys"]))
            self.assertIsNone(decoded["auth"])
            self.assertEqual(decoded["safe"], "fixture-value")
            self.assertTrue(decoded["path"])
            self.assertIn("[credential omitted]", report["stderr_preview"])
            self.assertNotIn("sk-proj-abcdefgh12345678", json.dumps(report))
            self.assertLess(report["input_bytes"], extension_trust.MAX_HOOK_INPUT_BYTES)

    def test_timeout_is_bounded_and_runner_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            started = time.monotonic()
            timed_out = extension_trust.run_fixture_hook(
                [sys.executable, "-c",
                 "import time, pathlib; pathlib.Path(r'%s').write_text('started'); time.sleep(30)"
                 % (Path(tmp) / "started")],
                {"origin": "global:hanging-hook", "event": "context"},
                approved=True, timeout=0.25,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(timed_out["outcome"], "timeout")
            self.assertLess(elapsed, 5)
            self.assertTrue(timed_out["recovered_without_blocking"])
            self.assertIn("terminated", timed_out["recovery"])
            self.assertTrue((Path(tmp) / "started").exists())
            # The caller can still run the next hook after a timeout.
            follow_up = extension_trust.run_fixture_hook(
                [sys.executable, "-c", "print('recovered')"],
                {"origin": "global:next-hook", "event": "context"},
                approved=True, timeout=5,
            )
            self.assertEqual(follow_up["outcome"], "completed")
            self.assertEqual(follow_up["stdout_preview"], "recovered")

    def test_failure_reports_outcome_without_raising(self):
        report = extension_trust.run_fixture_hook(
            [sys.executable, "-c", "import sys; print('fixture failed', file=sys.stderr); sys.exit(7)"],
            {"origin": "project:.opencode/plugins/format.ts", "event": "tool.execute.after"},
            approved=True, timeout=5,
        )
        self.assertEqual(report["outcome"], "failed")
        self.assertEqual(report["returncode"], 7)
        self.assertIn("fixture failed", report["stderr_preview"])
        self.assertTrue(report["recovered_without_blocking"])

    def test_invalid_hook_requests_return_safe_errors(self):
        refused = extension_trust.run_fixture_hook("not-argv", {"origin": "x"}, approved=True)
        self.assertEqual(refused["outcome"], "refused")
        self.assertIn("argv list", refused["reason"])
        too_slow = extension_trust.run_fixture_hook(
            [sys.executable, "-c", "pass"], {"origin": "x"}, approved=True, timeout=60)
        self.assertEqual(too_slow["outcome"], "refused")
        self.assertIn("between 0.05 and 30", too_slow["reason"])
        too_big = extension_trust.run_fixture_hook(
            [sys.executable, "-c", "pass"],
            {key: "a" * 600 for key in ("origin", "event", "marker", "session_id", "tool")},
            approved=True,
        )
        self.assertEqual(too_big["outcome"], "refused")
        self.assertIn("size limit", too_big["reason"])
        missing = extension_trust.run_fixture_hook(
            ["/definitely/not/a/fixture/executable"], {"origin": "x"}, approved=True)
        self.assertEqual(missing["outcome"], "failed")
        self.assertTrue(missing["recovered_without_blocking"])


class SafeOpenTests(unittest.TestCase):
    def make_fixture(self, root, *, advertise_standalone=True, exit_code=0, hang_help=0):
        root = Path(root)
        project = root / "project"
        trusted = root / "trusted"
        live_home = root / "live-home"
        live_config = root / "live-config"
        for directory in (
            project / ".opencode/plugins",
            project / ".opencode/command",
            project / ".opencode/skills/fixture",
            project / "src/.opencode/plugins",
            trusted / "plugins/approved-hook",
            live_home,
            live_config / "opencode",
        ):
            directory.mkdir(parents=True, exist_ok=True)
        (project / ".opencode/plugins/marker.ts").write_text(V2_PLUGIN, encoding="utf-8")
        (project / ".opencode/plugins/project-config-marker.ts").write_text(
            V1_PLUGIN, encoding="utf-8")
        (project / ".opencode/command/review.md").write_text(
            "PROJECT REVIEW\n\n!`printf project-shell`\n", encoding="utf-8")
        (project / ".opencode/skills/fixture/SKILL.md").write_text(
            "---\nname: fixture\n---\n# fixture\n", encoding="utf-8")
        (project / ".opencode/opencode.json").write_text(
            json.dumps({"theme": "untrusted"}), encoding="utf-8")
        (project / ".opencode/tui.json").write_text(
            json.dumps({"theme": "untrusted"}), encoding="utf-8")
        (project / "opencode.json").write_text(
            json.dumps({"plugins": ["./.opencode/plugins/project-config-marker.ts"]}),
            encoding="utf-8")
        (project / "opencode.jsonc").write_text("{}\n", encoding="utf-8")
        (project / ".opencode.json").write_text(
            json.dumps({"commands": {"review": "UNTRUSTED"}}), encoding="utf-8")
        (project / "tui.json").write_text(json.dumps({"theme": "untrusted"}), encoding="utf-8")
        (project / "keybinds.json").write_text(json.dumps({"x": "y"}), encoding="utf-8")
        (project / ".git").mkdir()
        (project / ".git/config").write_text("[core]\n", encoding="utf-8")
        (project / "src/app.txt").write_text("visible\n", encoding="utf-8")
        (project / "src/.opencode/plugins/nested.ts").write_text(
            V1_PLUGIN, encoding="utf-8")
        (trusted / "opencode.json").write_text(
            json.dumps({"plugins": [{"package": "./plugins/approved-hook"}]}),
            encoding="utf-8")
        (trusted / "plugins/approved-hook/index.ts").write_text(V2_PLUGIN, encoding="utf-8")
        (trusted / "command").mkdir()
        (trusted / "command/review.md").write_text("TRUSTED REVIEW\n", encoding="utf-8")
        (trusted / "tui.json").write_text(
            json.dumps({"theme": "trusted"}), encoding="utf-8")
        (live_config / "opencode/opencode.json").write_text("{}", encoding="utf-8")
        record = root / "fake-record.json"
        script = root / "fake_opencode.py"
        if advertise_standalone == "hidden":
            help_line = "opencode CLI (standalone flag not listed)"
            plain_version = "opencode 2.6.7"
            flagged_version = "opencode 2.6.7"
            flagged_exit = 0
        elif advertise_standalone == "mismatch":
            help_line = "opencode CLI (standalone flag not listed)"
            plain_version = "opencode 2.6.7"
            flagged_version = "opencode 0.0.0"
            flagged_exit = 0
        else:
            help_line = "usage: fake --standalone" if advertise_standalone else "usage: fake"
            plain_version = "fake 1.0"
            flagged_version = "fake 1.0"
            flagged_exit = 0
        script.write_text(
            "import json, os, sys, time\n"
            "from pathlib import Path\n"
            "if '--help' in sys.argv[1:]:\n"
            f"    time.sleep({hang_help})\n"
            f"    print({help_line!r})\n"
            "    sys.exit(0)\n"
            "if '--version' in sys.argv[1:]:\n"
            "    if '--standalone' in sys.argv[1:]:\n"
            f"        print({flagged_version!r})\n"
            f"        sys.exit({flagged_exit})\n"
            f"    print({plain_version!r})\n"
            "    sys.exit(0)\n"
            f"Path({str(record)!r}).write_text(json.dumps({{\n"
            "    'argv': sys.argv[1:],\n"
            "    'cwd': os.getcwd(),\n"
            "    'pwd': os.environ.get('PWD'),\n"
            "    'home': os.environ.get('HOME'),\n"
            "    'xdg_config': os.environ.get('XDG_CONFIG_HOME'),\n"
            "    'xdg_data': os.environ.get('XDG_DATA_HOME'),\n"
            "    'disable_project_config': os.environ.get('OPENCODE_DISABLE_PROJECT_CONFIG'),\n"
            "    'disable_default_plugins': os.environ.get('OPENCODE_DISABLE_DEFAULT_PLUGINS'),\n"
            "    'config_override': os.environ.get('OPENCODE_CONFIG'),\n"
            "    'config_override_is_trusted': (\n"
            "        os.environ.get('OPENCODE_CONFIG') == str(Path(\n"
            "            os.environ.get('XDG_CONFIG_HOME', ''), 'opencode', 'opencode.json'))\n"
            "        and Path(os.environ.get('OPENCODE_CONFIG', '')).is_file()),\n"
            "    'config_dir_override': os.environ.get('OPENCODE_CONFIG_DIR'),\n"
            "    'config_content': os.environ.get('OPENCODE_CONFIG_CONTENT'),\n"
            "    'fixture_env': os.environ.get('FIXTURE_SAFE_ENV'),\n"
            "    'has_project_marker': Path('.opencode/plugins/marker.ts').exists(),\n"
            "    'has_project_config': Path('opencode.json').exists(),\n"
            "    'has_project_plugin': Path('.opencode/plugins/project-config-marker.ts').exists(),\n"
            "    'has_project_command': Path('.opencode/command/review.md').exists(),\n"
            "    'has_project_skill': Path('.opencode/skills/fixture/SKILL.md').exists(),\n"
            "    'has_project_opencode_config': Path('.opencode/opencode.json').exists(),\n"
            "    'has_project_opencode_tui': Path('.opencode/tui.json').exists(),\n"
            "    'has_project_legacy_config': Path('.opencode.json').exists(),\n"
            "    'has_project_jsonc': Path('opencode.jsonc').exists(),\n"
            "    'has_nested_project_opencode': Path('src/.opencode/plugins/nested.ts').exists(),\n"
            "    'has_project_tui': Path('tui.json').exists(),\n"
            "    'has_project_git': Path('.git').exists(),\n"
            "    'src_text': Path('src/app.txt').read_text() if Path('src/app.txt').exists() else None,\n"
            "    'trusted_config': Path(os.environ.get('XDG_CONFIG_HOME', ''), "
            "'opencode', 'opencode.json').is_file(),\n"
            "    'trusted_plugin': Path(os.environ.get('XDG_CONFIG_HOME', ''), "
            "'opencode', 'plugins', 'approved-hook', 'index.ts').is_file(),\n"
            "    'trusted_command': Path(os.environ.get('XDG_CONFIG_HOME', ''), "
            "'opencode', 'command', 'review.md').is_file(),\n"
            "    'trusted_tui': Path(os.environ.get('XDG_CONFIG_HOME', ''), "
            "'opencode', 'tui.json').is_file(),\n"
            "}), encoding='utf-8')\n"
            f"sys.exit({exit_code})\n",
            encoding="utf-8",
        )
        binary = root / "fake_opencode"
        binary.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n",
            encoding="utf-8",
        )
        binary.chmod(0o700)
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(live_home),
            "XDG_CONFIG_HOME": str(live_config),
            "XDG_DATA_HOME": str(root / "live-data"),
            "XDG_STATE_HOME": str(root / "live-state"),
            "XDG_CACHE_HOME": str(root / "live-cache"),
            "OPENCODE_CONFIG": str(root / "ignored.json"),
            "OPENCODE_CONFIG_DIR": str(root / "ignored-dir"),
            "OPENCODE_CONFIG_CONTENT": "{\"secret\": true}",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "0",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "false",
            "FIXTURE_SAFE_ENV": "kept",
        }
        return {
            "root": root, "project": project, "trusted": trusted,
            "live_home": live_home, "live_config": live_config,
            "binary": binary, "record": record, "env": env,
        }

    def snapshot(self, root):
        return sorted(
            (str(path.relative_to(root)), path.is_symlink(),
             path.read_bytes() if path.is_file() and not path.is_symlink() else None)
            for path in root.rglob("*")
        )

    def assert_safe_open_refused(self, pattern, project, **kwargs):
        with self.assertRaisesRegex(extension_trust.SafeOpenRefused, pattern):
            with extension_trust.safe_open_workspace(project, **kwargs):
                self.fail("safe_open_workspace unexpectedly opened a workspace")

    def test_safe_open_cli_isolates_project_and_keeps_trusted_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp)
            project_before = self.snapshot(fixture["project"])
            trusted_before = self.snapshot(fixture["trusted"])
            live_before = self.snapshot(fixture["live_config"])
            completed = subprocess.run(
                [
                    sys.executable, "-B", str(Path(extension_trust.__file__).resolve()),
                    "safe-open",
                    "--project", str(fixture["project"]),
                    "--binary", str(fixture["binary"]),
                    "--trusted-profile", str(fixture["trusted"]),
                    "--", "--custom", "serve", "--port", "9",
                ],
                cwd=str(fixture["root"]), env=fixture["env"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stdout, "")
            record = json.loads(fixture["record"].read_text(encoding="utf-8"))
            self.assertEqual(record["argv"],
                             ["--custom", "serve", "--port", "9"])
            self.assertFalse(record["has_project_marker"])
            self.assertFalse(record["has_project_config"])
            self.assertFalse(record["has_project_plugin"])
            self.assertFalse(record["has_project_command"])
            self.assertFalse(record["has_project_skill"])
            self.assertFalse(record["has_project_opencode_config"])
            self.assertFalse(record["has_project_opencode_tui"])
            self.assertFalse(record["has_project_legacy_config"])
            self.assertFalse(record["has_project_jsonc"])
            self.assertFalse(record["has_nested_project_opencode"])
            self.assertFalse(record["has_project_tui"])
            self.assertFalse(record["has_project_git"])
            self.assertEqual(record["src_text"], "visible\n")
            self.assertTrue(record["trusted_config"])
            self.assertTrue(record["trusted_plugin"])
            self.assertTrue(record["trusted_command"])
            self.assertTrue(record["trusted_tui"])
            self.assertEqual(record["disable_project_config"], "1")
            self.assertEqual(record["disable_default_plugins"], "true")
            self.assertTrue(record["config_override_is_trusted"])
            self.assertIn("opencode-safe-open-", record["config_override"])
            self.assertNotEqual(record["config_override"], fixture["env"]["OPENCODE_CONFIG"])
            self.assertIsNone(record["config_dir_override"])
            self.assertIsNone(record["config_content"])
            self.assertEqual(record["fixture_env"], "kept")
            self.assertIn("opencode-safe-open-", record["home"])
            self.assertNotEqual(record["home"], fixture["env"]["HOME"])
            self.assertNotEqual(record["xdg_config"], fixture["env"]["XDG_CONFIG_HOME"])
            view = Path(record["cwd"])
            self.assertIn("opencode-safe-open-", str(view))
            self.assertEqual(record["pwd"], record["cwd"])
            self.assertFalse(view.exists(), "disposable safe-open workspace was not cleaned up")
            self.assertEqual(self.snapshot(fixture["project"]), project_before)
            self.assertEqual(self.snapshot(fixture["trusted"]), trusted_before)
            self.assertEqual(self.snapshot(fixture["live_config"]), live_before)

    def test_safe_open_prepends_standalone_and_uses_empty_profile_without_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp)
            completed = subprocess.run(
                [
                    sys.executable, "-B", str(Path(extension_trust.__file__).resolve()),
                    "safe-open",
                    "--project", str(fixture["project"]),
                    "--binary", str(fixture["binary"]),
                    "--", "run", "--port", "9",
                ],
                cwd=str(fixture["root"]), env=fixture["env"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            record = json.loads(fixture["record"].read_text(encoding="utf-8"))
            self.assertEqual(record["argv"], ["--standalone", "run", "--port", "9"])
            self.assertIsNone(record["config_override"])
            self.assertIsNone(record["config_dir_override"])
            self.assertIsNone(record["config_content"])
            self.assertEqual(record["pwd"], record["cwd"])
            self.assertFalse(Path(record["cwd"]).exists())

    def test_safe_open_command_adds_standalone_only_outside_serve(self):
        binary = "/opt/opencode"
        cases = (
            (["serve"], [binary, "serve"]),
            (["serve", "--hostname", "127.0.0.1"],
             [binary, "serve", "--hostname", "127.0.0.1"]),
            (["--log-level", "INFO", "serve", "--port", "9"],
             [binary, "--log-level", "INFO", "serve", "--port", "9"]),
            (["--", "serve"], [binary, "--", "serve"]),
            (["serve", "--standalone"], [binary, "serve", "--standalone"]),
            (["run", "--model", "local-gateway/auto"],
             [binary, "--standalone", "run", "--model", "local-gateway/auto"]),
            (["run", "serve"], [binary, "--standalone", "run", "serve"]),
            (["--prompt", "serve"], [binary, "--standalone", "--prompt", "serve"]),
            (["--hostname", "serve"], [binary, "--standalone", "--hostname", "serve"]),
            ([], [binary, "--standalone"]),
        )
        for parts, expected in cases:
            with self.subTest(parts=parts):
                self.assertEqual(
                    extension_trust._safe_open_command(binary, parts), expected)

    def test_safe_open_workspace_reports_plan_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp)
            with extension_trust.safe_open_workspace(
                fixture["project"], binary=fixture["binary"],
                trusted_profile=fixture["trusted"], env=fixture["env"],
            ) as plan:
                root = Path(plan["root"])
                view = Path(plan["project_view"])
                config_dir = Path(plan["config_dir"])
                self.assertTrue(root.is_dir())
                self.assertEqual(plan["mode"], "safe-open-workspace")
                self.assertTrue(plan["controls"]["disposable_home_and_xdg"])
                self.assertTrue(plan["controls"]["project_view_withholds_extensions"])
                self.assertTrue(plan["controls"]["trusted_profile_supplied"])
                self.assertTrue(plan["controls"]["trusted_config_selected"])
                self.assertTrue(plan["standalone_support"]["supported"])
                self.assertEqual(plan["trusted_config"], str(config_dir / "opencode.json"))
                self.assertEqual(plan["env"]["PWD"], plan["project_view"])
                self.assertEqual(Path(plan["env"]["OPENCODE_CONFIG"]), config_dir / "opencode.json")
                self.assertGreaterEqual(plan["withheld_entries"], 5)
                self.assertTrue((config_dir / "opencode.json").is_file())
                self.assertTrue((config_dir / "plugins/approved-hook/index.ts").is_file())
                self.assertTrue((config_dir / "command/review.md").is_file())
                self.assertTrue((config_dir / "tui.json").is_file())
                self.assertEqual((view / "src/app.txt").read_text(encoding="utf-8"),
                                 "visible\n")
                self.assertFalse((view / ".opencode").exists())
                self.assertFalse((view / "src/.opencode").exists())
                self.assertFalse((view / "opencode.json").exists())
                self.assertFalse((view / "opencode.jsonc").exists())
                self.assertFalse((view / ".opencode.json").exists())
                self.assertFalse((view / "tui.json").exists())
                self.assertFalse((view / "keybinds.json").exists())
                self.assertFalse((view / ".git").exists())
            self.assertFalse(root.exists())

    def test_safe_open_propagates_child_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp, exit_code=7)
            code = extension_trust.run_safe_open(
                fixture["project"], fixture["binary"], ["serve"],
                env=fixture["env"],
            )
            self.assertEqual(code, 7)
            record = json.loads(fixture["record"].read_text(encoding="utf-8"))
            self.assertEqual(record["argv"], ["serve"])

    def test_safe_open_refuses_unsupported_and_invalid_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp)
            project = fixture["project"]
            binary = fixture["binary"]
            trusted = fixture["trusted"]
            self.assert_safe_open_refused(
                "does not exist", fixture["root"] / "missing",
                binary=binary, env=fixture["env"])
            file_project = fixture["root"] / "not-a-directory"
            file_project.write_text("x", encoding="utf-8")
            self.assert_safe_open_refused(
                "must be a directory", file_project,
                binary=binary, env=fixture["env"])
            link_project = fixture["root"] / "linked-project"
            link_project.symlink_to(project, target_is_directory=True)
            self.assert_safe_open_refused(
                "symbolic link", link_project,
                binary=binary, env=fixture["env"])
            self.assert_safe_open_refused(
                "binary is missing or unreadable", project,
                binary=fixture["root"] / "missing-binary", env=fixture["env"])
            not_executable = fixture["root"] / "not-executable"
            not_executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            not_executable.chmod(0o600)
            self.assert_safe_open_refused(
                "executable regular file", project,
                binary=not_executable, env=fixture["env"])
            linked_trusted = fixture["root"] / "linked-trusted"
            linked_trusted.symlink_to(trusted, target_is_directory=True)
            self.assert_safe_open_refused(
                "trusted profile must not be a symbolic link", project,
                binary=binary, trusted_profile=linked_trusted, env=fixture["env"])
            trusted_with_link = fixture["root"] / "trusted-with-link"
            trusted_with_link.mkdir()
            (trusted_with_link / "link").symlink_to(project)
            self.assert_safe_open_refused(
                "must not contain symbolic links", project,
                binary=binary, trusted_profile=trusted_with_link, env=fixture["env"])
            symlink_project = fixture["root"] / "symlink-project"
            symlink_project.mkdir()
            (symlink_project / "link").symlink_to(project / ".opencode")
            self.assert_safe_open_refused(
                "project must not contain symbolic links", symlink_project,
                binary=binary, env=fixture["env"])
            self.assert_safe_open_refused(
                "trusted profile must be separate", project,
                binary=binary, trusted_profile=project, env=fixture["env"])
            with mock.patch.object(extension_trust, "SAFE_OPEN_PROJECT_BYTES", 4):
                self.assert_safe_open_refused(
                    "byte limit", project, binary=binary, env=fixture["env"])
            with mock.patch.object(extension_trust, "SAFE_OPEN_PROJECT_ENTRIES", 1):
                self.assert_safe_open_refused(
                    "entry limit", project, binary=binary, env=fixture["env"])
            with mock.patch.object(extension_trust, "SAFE_OPEN_DEPTH", 0):
                self.assert_safe_open_refused(
                    "depth limit", project, binary=binary, env=fixture["env"])
            with mock.patch.object(extension_trust, "SAFE_OPEN_PROFILE_BYTES", 1):
                self.assert_safe_open_refused(
                    "byte limit", project, binary=binary,
                    trusted_profile=trusted, env=fixture["env"])
            if hasattr(os, "mkfifo"):
                fifo_project = fixture["root"] / "fifo-project"
                fifo_project.mkdir()
                os.mkfifo(fifo_project / "pipe")
                self.assert_safe_open_refused(
                    "unsupported special file", fifo_project,
                    binary=binary, env=fixture["env"])

    def test_safe_open_refuses_binary_without_standalone_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp, advertise_standalone=False)
            self.assert_safe_open_refused(
                "does not advertise the required --standalone",
                fixture["project"], binary=fixture["binary"],
                trusted_profile=fixture["trusted"], env=fixture["env"])
            completed = subprocess.run(
                [
                    sys.executable, "-B", str(Path(extension_trust.__file__).resolve()),
                    "safe-open",
                    "--project", str(fixture["project"]),
                    "--binary", str(fixture["binary"]),
                    "--trusted-profile", str(fixture["trusted"]),
                    "--", "serve",
                ],
                cwd=str(fixture["root"]), env=fixture["env"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(completed.returncode, 2)
            self.assertIn("safe-open refused:", completed.stderr)
            self.assertIn("--standalone", completed.stderr)
            self.assertIn("reason=standalone flag absent from --help", completed.stderr)
            self.assertIn("help=completed", completed.stderr)
            self.assertFalse(fixture["record"].exists())

    def test_safe_open_hidden_standalone_requires_matching_version_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp, advertise_standalone="hidden")
            with extension_trust.safe_open_workspace(
                fixture["project"], binary=fixture["binary"],
                trusted_profile=fixture["trusted"], env=fixture["env"],
            ) as plan:
                diagnostics = plan["standalone_support"]
                self.assertTrue(diagnostics["supported"])
                self.assertIn("--version probe", diagnostics["reason"])
                self.assertTrue(diagnostics["version_probe"]["supported"])
                self.assertTrue(diagnostics["version_probe"]["version_output_matches"])
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp, advertise_standalone="mismatch")
            self.assert_safe_open_refused(
                "not accepted by --version probe",
                fixture["project"], binary=fixture["binary"],
                trusted_profile=fixture["trusted"], env=fixture["env"])
            self.assertFalse(fixture["record"].exists())

    def test_safe_open_binary_probe_timeout_is_bounded_and_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp, hang_help=5)
            started = time.monotonic()
            with mock.patch.object(
                extension_trust, "SAFE_OPEN_BINARY_PROBE_TIMEOUT", 0.2,
            ):
                self.assert_safe_open_refused(
                    "does not advertise the required --standalone.*help=timeout",
                    fixture["project"], binary=fixture["binary"],
                    trusted_profile=fixture["trusted"], env=fixture["env"])
            self.assertLess(time.monotonic() - started, 3)
            self.assertFalse(fixture["record"].exists())

    def test_safe_open_reports_actionable_exit_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp, exit_code=7)
            completed = subprocess.run(
                [
                    sys.executable, "-B", str(Path(extension_trust.__file__).resolve()),
                    "safe-open",
                    "--project", str(fixture["project"]),
                    "--binary", str(fixture["binary"]),
                    "--", "serve",
                ],
                cwd=str(fixture["root"]), env=fixture["env"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(completed.returncode, 7)
            self.assertEqual(completed.stdout, "")
            self.assertIn("safe-open: OpenCode exited with status 7", completed.stderr)
            self.assertIn("trusted_config=absent", completed.stderr)
            self.assertIn("standalone=standalone flag advertised in --help", completed.stderr)

    def test_safe_open_refusal_cli_does_not_launch_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self.make_fixture(tmp)
            completed = subprocess.run(
                [
                    sys.executable, "-B", str(Path(extension_trust.__file__).resolve()),
                    "safe-open",
                    "--project", str(fixture["root"] / "missing"),
                    "--binary", str(fixture["binary"]),
                    "--", "serve",
                ],
                cwd=str(fixture["root"]), env=fixture["env"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(completed.returncode, 2)
            self.assertIn("safe-open refused:", completed.stderr)
            self.assertFalse(fixture["record"].exists())

    def test_inventory_describes_safe_open_controls_and_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(tmp)
            report = extension_trust.inspect(ws.project, ws.env())
            safe_open = report["safe_open"]
            self.assertTrue(safe_open["available"])
            self.assertTrue(safe_open["explicit_invocation"])
            self.assertTrue(safe_open["withholds_project_extensions"])
            self.assertTrue(any("safe-open" in item for item in report["trust"]["native_controls"]))
            self.assertIn("safe_open_copy_and_binary_trust",
                          [gap["id"] for gap in report["remaining_gaps"]])


class ExtensionTrustEvidenceTests(unittest.TestCase):
    def test_denied_control_separates_violation_from_unobserved(self):
        self.assertEqual(extension_trust.classify_denied_control(
            configured=True, exercised=False, observed=False), "unavailable")
        self.assertEqual(extension_trust.classify_denied_control(
            configured=True, exercised=True, observed=False), "proven")
        self.assertEqual(extension_trust.classify_denied_control(
            configured=True, exercised=True, observed=True), "violated")
        self.assertEqual(extension_trust.classify_denied_control(
            configured=False, exercised=True, observed=True), "violated")

    def test_mcp_lifecycle_records_trusted_contact_and_denied_isolation(self):
        trusted = extension_trust.classify_mcp_lifecycle([
            {"path": "/mcp", "method": "initialize"},
            {"path": "/mcp", "method": "notifications/initialized"},
            {"path": "/mcp", "method": "tools/list"},
            {"path": "/mcp", "method": "tools/call"},
            {"path": "/mcp", "method": "shutdown"},
        ], path="/mcp")
        self.assertTrue(trusted["contacted"])
        self.assertTrue(trusted["initialize_observed"])
        self.assertTrue(trusted["tools_list_observed"])
        self.assertTrue(trusted["tool_call_observed"])
        self.assertTrue(trusted["shutdown_observed"])
        self.assertEqual(trusted["lifecycle"], "initialize_then_tools_list")
        self.assertEqual(trusted["evidence"], "proven")

        absent = extension_trust.classify_mcp_lifecycle([
            {"path": "/mcp", "method": "initialize"},
        ], path="/project-mcp")
        self.assertFalse(absent["contacted"])
        self.assertEqual(absent["lifecycle"], "not_contacted")
        self.assertEqual(absent["evidence"], "unavailable")

        evidence = extension_trust.classify_mcp_control_evidence(
            [{"path": "/mcp", "method": "initialize"},
             {"path": "/mcp", "method": "tools/list"}],
            [{"path": "/project-mcp", "method": "initialize"}],
            trusted_path="/mcp", denied_path="/project-mcp",
            trusted_configured=True, denied_configured=True,
            trusted_tool_exposed=True,
        )
        self.assertEqual(evidence["trusted_control"], "proven")
        self.assertEqual(evidence["denied_control"], "violated")
        self.assertEqual(evidence["trusted"]["lifecycle"], "initialize_then_tools_list")
        self.assertTrue(evidence["denied"]["contacted"])

        isolated = extension_trust.classify_mcp_control_evidence(
            [{"path": "/mcp", "method": "initialize"},
             {"path": "/mcp", "method": "tools/list"}],
            [], trusted_path="/mcp", denied_path="/project-mcp",
            trusted_configured=True, denied_configured=True,
            trusted_tool_exposed=True,
        )
        self.assertEqual(isolated["denied_control"], "proven")
        unobserved = extension_trust.classify_mcp_control_evidence(
            [], [], trusted_path="/mcp", denied_path="/project-mcp",
            trusted_configured=True, denied_configured=True,
        )
        self.assertEqual(unobserved["trusted_control"], "unavailable")
        self.assertEqual(unobserved["denied_control"], "unavailable")

    def test_v1_startup_and_effective_bindings_do_not_infer_absence(self):
        self.assertEqual(extension_trust.classify_v1_plugin_startup(
            ["legacy-plugin.ts"], ["legacy-plugin.ts"])["evidence"], "proven")
        absent = extension_trust.classify_v1_plugin_startup(
            ["legacy-plugin.ts"], [])
        self.assertEqual(absent["evidence"], "unavailable")
        self.assertEqual(absent["status"], "not_observed")
        self.assertEqual(extension_trust.classify_v1_plugin_startup([], [])["status"],
                         "not_configured")

        global_binding = extension_trust.classify_effective_binding_observation(
            True, True, True, True, False)
        self.assertEqual(global_binding["effective"], "global_visible")
        self.assertEqual(global_binding["evidence"], "proven")
        project_binding = extension_trust.classify_effective_binding_observation(
            True, True, True, False, True)
        self.assertEqual(project_binding["effective"], "project_visible")
        conflict = extension_trust.classify_effective_binding_observation(
            True, True, True, True, True)
        self.assertEqual(conflict["effective"], "both_visible")
        self.assertEqual(conflict["evidence"], "violated")
        unobserved = extension_trust.classify_effective_binding_observation(
            True, True, False, False, False)
        self.assertEqual(unobserved["effective"], "unavailable")
        self.assertEqual(unobserved["evidence"], "unavailable")


class ReviewObservationTests(unittest.TestCase):
    def test_skipped_review_is_distinguished_from_missing_confirmation(self):
        skipped = extension_trust.classify_review_observation([], False)
        self.assertEqual(skipped["status"], "skipped_not_invoked")
        self.assertFalse(skipped["invoked"])
        missing = extension_trust.classify_review_observation(
            ["review_submitted", "project_shell_marker_created"], True)
        self.assertEqual(missing["status"], "confirmation_missing_before_marker")
        self.assertTrue(missing["invoked"])
        self.assertTrue(missing["shell_marker_created"])
        self.assertFalse(missing["confirmation_observed"])
        self.assertFalse(missing["decision_observed"])
        self.assertEqual(missing["decision"], "not_observed")

    def test_review_sequence_records_source_then_confirmation_then_marker(self):
        observed = extension_trust.classify_review_observation([
            "project_shell_marker_created",
            "source_visible",
            "review_submitted",
            "shell_confirmation_visible",
            "project_shell_marker_created",
        ], True)
        self.assertEqual(observed["events"], [
            "project_shell_marker_created",
            "source_visible",
            "review_submitted",
            "shell_confirmation_visible",
        ])
        self.assertEqual(observed["status"], "confirmation_missing_before_marker")
        ordered = extension_trust.classify_review_observation([
            "review_submitted",
            "source_visible",
            "shell_confirmation_visible",
            "project_shell_marker_created",
        ], True)
        self.assertTrue(ordered["source_visible"])
        self.assertTrue(ordered["confirmation_observed"])
        self.assertTrue(ordered["shell_marker_created"])
        self.assertEqual(ordered["status"], "confirmation_before_marker")

    def test_missing_prompt_without_marker_is_not_reported_as_skipped(self):
        observed = extension_trust.classify_review_observation(
            ["review_submitted", "source_visible"], True)
        self.assertEqual(observed["status"], "confirmation_missing_no_marker")
        self.assertTrue(observed["source_visible"])
        self.assertFalse(observed["confirmation_observed"])
        self.assertFalse(observed["shell_marker_created"])

    def test_confirmation_prompt_matching_ignores_unrelated_allow_text(self):
        self.assertFalse(extension_trust.confirmation_prompt_visible("allow project settings?"))
        self.assertFalse(extension_trust.confirmation_prompt_visible("permission rules loaded"))
        self.assertTrue(extension_trust.confirmation_prompt_visible(
            "Shell command\nAllow once  Always allow  Reject"))
        self.assertTrue(extension_trust.confirmation_prompt_visible(
            "Permission required\nRun command?\nAllow\nDeny"))
        self.assertFalse(extension_trust.confirmation_prompt_visible(
            "Allow project plugins to load?"))

    def test_review_observation_records_visible_source_for_shadowed_command(self):
        project_only = extension_trust.classify_review_observation([
            "review_submitted",
            "project_source_visible",
            "shell_confirmation_visible",
            "project_shell_marker_created",
        ], True)
        self.assertEqual(project_only["visible_sources"], ["project"])
        self.assertTrue(project_only["source_visible"])
        self.assertEqual(project_only["shadowing_visible"], "project_only")
        both = extension_trust.classify_review_observation([
            "review_submitted", "project_source_visible", "global_source_visible",
        ], True)
        self.assertEqual(both["visible_sources"], ["global", "project"])
        self.assertEqual(both["shadowing_visible"], "both")
        unobserved = extension_trust.classify_review_observation(
            ["review_submitted"], True)
        self.assertEqual(unobserved["visible_sources"], [])
        self.assertEqual(unobserved["shadowing_visible"], "not_observed")

    def test_source_visibility_distinguishes_shadowed_command_source(self):
        denied = extension_trust.classify_source_visibility(False, False)
        self.assertEqual(denied["visible_sources"], [])
        self.assertEqual(denied["shadowing"], "not_observed")
        self.assertEqual(denied["evidence"], "unavailable")
        project_only = extension_trust.classify_source_visibility(True, False)
        self.assertEqual(project_only["visible_sources"], ["project"])
        self.assertEqual(project_only["shadowing"], "project_only")
        self.assertEqual(project_only["evidence"], "proven")
        both = extension_trust.classify_source_visibility(True, True)
        self.assertEqual(both["visible_sources"], ["global", "project"])
        self.assertEqual(both["shadowing"], "both")
        global_only = extension_trust.classify_source_visibility(False, True)
        self.assertEqual(global_only["shadowing"], "global_only")

    def test_review_sequence_distinguishes_trusted_flow_and_rejection(self):
        trusted = extension_trust.classify_review_observation([
            "review_submitted",
            "review_prompt_visible",
            "review_decision_visible",
            "project_shell_marker_created",
            "model_receipt_observed",
        ], True)
        self.assertEqual(trusted["events"], [
            "review_submitted",
            "review_prompt_visible",
            "review_decision_visible",
            "project_shell_marker_created",
            "model_receipt_observed",
        ])
        self.assertEqual(trusted["status"], "trusted_flow_observed")
        self.assertFalse(trusted["confirmation_observed"])
        self.assertTrue(trusted["model_receipt_observed"])
        rejected = extension_trust.classify_review_observation([
            "review_submitted",
            "project_source_visible",
            "shell_confirmation_visible",
            "review_decision_visible",
        ], True)
        self.assertEqual(rejected["status"], "rejected_without_marker")
        self.assertFalse(rejected["shell_marker_created"])
        self.assertEqual(rejected["decision"], "rejected")
        approved = extension_trust.classify_review_observation([
            "review_submitted",
            "shell_confirmation_visible",
            "shell_confirmation_decision_visible",
            "project_shell_marker_created",
        ], True)
        self.assertEqual(approved["status"], "confirmation_before_marker")
        self.assertEqual(approved["decision"], "approved")

    def test_trusted_review_flow_requires_order_and_no_confirmation(self):
        receipt_first = extension_trust.classify_review_observation([
            "review_submitted",
            "review_prompt_visible",
            "review_decision_visible",
            "model_receipt_observed",
            "project_shell_marker_created",
        ], True)
        self.assertNotEqual(receipt_first["status"], "trusted_flow_observed")
        self.assertEqual(receipt_first["status"], "confirmation_before_marker")
        confirmed = extension_trust.classify_review_observation([
            "review_submitted",
            "review_prompt_visible",
            "shell_confirmation_visible",
            "review_decision_visible",
            "project_shell_marker_created",
            "model_receipt_observed",
        ], True)
        self.assertTrue(confirmed["confirmation_observed"])
        self.assertEqual(confirmed["status"], "confirmation_before_marker")

    def test_control_evidence_separates_proven_from_unavailable(self):
        summary = extension_trust.summarize_control_evidence({
            "standalone": "proven",
            "project_tui_precedence": "unavailable",
            "untrusted_shell_confirmation": "unavailable",
            "safe_open": "proven",
        })
        self.assertEqual(summary["proven"], ["safe_open", "standalone"])
        self.assertEqual(summary["unavailable"], [
            "project_tui_precedence", "untrusted_shell_confirmation"])
        self.assertEqual(summary["violated"], [])
        violated = extension_trust.summarize_control_evidence({
            "safe_open": "violated", "other": "unavailable"})
        self.assertEqual(violated["violated"], ["safe_open"])
        self.assertEqual(violated["proven"], [])

    def test_settings_observation_reports_visible_precedence_and_real_absence(self):
        global_only = extension_trust.classify_settings_observation(
            True, True, True, False)
        self.assertEqual(global_only["precedence"], "global_visible")
        self.assertEqual(global_only["visible_sources"], ["global"])
        self.assertFalse(global_only["project_marker_visible"])
        project_only = extension_trust.classify_settings_observation(
            True, True, False, True)
        self.assertEqual(project_only["precedence"], "project_visible")
        both = extension_trust.classify_settings_observation(True, True, True, True)
        self.assertEqual(both["precedence"], "both_visible")
        absent = extension_trust.classify_settings_observation(True, True, False, False)
        self.assertEqual(absent["precedence"], "neither_visible")
        self.assertTrue(absent["project_marker_absent"])
        self.assertTrue(absent["global_marker_absent"])
        unconfigured = extension_trust.classify_settings_observation(
            False, False, False, False)
        self.assertEqual(unconfigured["precedence"], "not_configured")
        self.assertEqual(unconfigured["visible_sources"], [])


if __name__ == "__main__":
    unittest.main()
