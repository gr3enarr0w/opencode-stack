"""Regression for the stack CLI interactive-session entrypoint."""

import io
import json
import os
from pathlib import Path
import pty
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import opencode_stack


class TTYInput(io.StringIO):
    def isatty(self):
        return True


class TTYOutput(io.StringIO):
    def isatty(self):
        return True


class OpenCodeStackFeedbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.base_env = {"PATH": "", "HOME": str(self.home)}

    def write_global(self, data):
        path = self.home / ".config/opencode/opencode.json"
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
            ],
        }

    def test_attached_tui_sets_marker_and_forces_standalone(self):
        args, env = opencode_stack.build_invocation(
            ["--agent", "plan", "--model", "local-gateway/work", "--prompt", "hello"],
            attached=True,
            env={**self.base_env, opencode_stack.INTERACTIVE_SCOPE_MARKER: "old"},
        )
        self.assertEqual(args, [
            "--standalone", "--agent", "plan", "--model", "local-gateway/work",
            "--prompt", "hello",
        ])
        self.assertEqual(env[opencode_stack.INTERACTIVE_SCOPE_MARKER], "standalone")

    def test_native_choice_marks_attached_tui_for_standalone_opt_out(self):
        args, env = opencode_stack.build_invocation(
            ["--prompt", "hello"], attached=True, env=self.base_env,
            scope_decision=opencode_stack.SCOPE_DECISION_KEEP_NATIVE,
        )
        self.assertEqual(args, ["--standalone", "--prompt", "hello"])
        self.assertEqual(
            env[opencode_stack.INTERACTIVE_SCOPE_MARKER],
            opencode_stack.INTERACTIVE_SCOPE_NATIVE_VALUE,
        )
        use_args, use_env = opencode_stack.build_invocation(
            ["--prompt", "hello"], attached=True, env=self.base_env,
            scope_decision=opencode_stack.SCOPE_DECISION_USE,
        )
        self.assertEqual(use_args, ["--standalone", "--prompt", "hello"])
        self.assertEqual(
            use_env[opencode_stack.INTERACTIVE_SCOPE_MARKER],
            opencode_stack.INTERACTIVE_SCOPE_MARKER_VALUE,
        )

    def test_existing_standalone_is_not_duplicated_and_choices_survive(self):
        original = ["--prompt", "hello", "--standalone", "--agent", "build",
                    "--model", "local-gateway/auto"]
        args, env = opencode_stack.build_invocation(
            original, attached=True, env=self.base_env)
        self.assertEqual(args, original)
        self.assertEqual(env[opencode_stack.INTERACTIVE_SCOPE_MARKER], "standalone")

    def test_headless_commands_are_unchanged_and_do_not_inherit_marker(self):
        for command in (
            ["run", "--standalone", "--agent", "stack-orchestrator"],
            ["mini", "--standalone", "--prompt", "hello"],
            ["serve", "--hostname", "127.0.0.1"],
            ["attach", "http://127.0.0.1:4096"],
            ["web"],
            ["acp"],
            ["--model", "local-gateway/auto", "run", "hello"],
        ):
            with self.subTest(command=command):
                args, env = opencode_stack.build_invocation(
                    command,
                    attached=True,
                    env={**self.base_env, opencode_stack.INTERACTIVE_SCOPE_MARKER: "standalone"},
                    scope_decision=opencode_stack.SCOPE_DECISION_KEEP_NATIVE,
                )
                self.assertEqual(args, command)
                self.assertNotIn(opencode_stack.INTERACTIVE_SCOPE_MARKER, env)

    def test_non_terminal_and_no_op_invocations_do_not_mark(self):
        for args in ([], ["--prompt", "hello"], ["--version"], ["--help"]):
            with self.subTest(args=args):
                forwarded, env = opencode_stack.build_invocation(
                    args,
                    attached=False,
                    env={**self.base_env, opencode_stack.INTERACTIVE_SCOPE_MARKER: "standalone"},
                    scope_decision=opencode_stack.SCOPE_DECISION_KEEP_NATIVE,
                )
                self.assertEqual(forwarded, args)
                self.assertNotIn(opencode_stack.INTERACTIVE_SCOPE_MARKER, env)
        for args in (["--version"], ["--help"], ["--standalone", "--version"]):
            with self.subTest(tty_no_op=args):
                forwarded, env = opencode_stack.build_invocation(
                    args, attached=True, env=self.base_env)
                self.assertEqual(forwarded, args)
                self.assertNotIn(opencode_stack.INTERACTIVE_SCOPE_MARKER, env)

    def test_flag_value_resembling_command_is_not_a_subcommand(self):
        args, env = opencode_stack.build_invocation(
            ["--prompt", "run", "--title", "serve"],
            attached=True,
            env=self.base_env,
        )
        self.assertEqual(args, ["--standalone", "--prompt", "run", "--title", "serve"])
        self.assertEqual(env[opencode_stack.INTERACTIVE_SCOPE_MARKER], "standalone")

    def test_scope_offer_requires_verified_ordinary_auto_and_safe_surface(self):
        self.write_global(self.ordinary_config())
        report = opencode_stack.scope_report_for_offer(
            ["--prompt", "PROMPT_SECRET_CONTENT"], self.base_env,
            attached=True, base=self.project,
        )
        self.assertIsNotNone(report)
        self.assertEqual(report["ordinary_auto"]["status"], "verified")
        self.assertEqual(report["project_configuration"], "enabled")

        for args in (
            ["run", "hello"],
            ["mini", "--standalone"],
            ["serve", "--stdio"],
            ["attach", "http://127.0.0.1:4096"],
            ["web"],
            ["acp"],
            ["--agent", "plan"],
            ["--model", "local-gateway/auto"],
            ["--agent=build"],
            ["-m", "local-gateway/auto"],
            ["--help"],
            ["--version"],
        ):
            with self.subTest(args=args):
                self.assertIsNone(opencode_stack.scope_report_for_offer(
                    args, self.base_env, attached=True, base=self.project))
        self.assertIsNone(opencode_stack.scope_report_for_offer(
            [], self.base_env, attached=False, base=self.project))
        self.assertIsNone(opencode_stack.scope_report_for_offer(
            [], self.base_env, attached=True, base=self.root / "missing-project"))
        link = self.root / "linked-project"
        link.symlink_to(self.project)
        self.assertIsNone(opencode_stack.scope_report_for_offer(
            [], self.base_env, attached=True, base=link))
        self.assertEqual(opencode_stack._project_directory(
            ["--directory", "sub", "--prompt", "--model"], self.root),
            self.root / "sub")
        self.assertIsNotNone(opencode_stack.scope_report_for_offer(
            ["--prompt", "--model"], self.base_env, attached=True, base=self.project),
            "flag-looking prompt text is not an explicit model choice")

    def test_unknown_or_untrusted_scope_is_not_offered(self):
        self.write_global(self.ordinary_config())
        for disabled in ("1", "true", "sometimes"):
            with self.subTest(disabled=disabled):
                env = {**self.base_env, "OPENCODE_DISABLE_PROJECT_CONFIG": disabled}
                self.assertIsNone(opencode_stack.scope_report_for_offer(
                    [], env, attached=True, base=self.project))

        malformed = self.ordinary_config()
        malformed["permissions"] = [
            {"action": "edit", "resource": "private-secret.txt", "effect": "grant"},
        ]
        self.write_global(malformed)
        report = opencode_stack.scope_report_for_offer(
            [], self.base_env, attached=True, base=self.project)
        self.assertIsNone(report, "incomplete configured permissions are not offered")

        for change in (
            {"adaptiveDelivery": False},
            {"routingSignals": False},
        ):
            config = self.ordinary_config()
            config["plugins"][0]["options"].update(change)
            self.write_global(config)
            with self.subTest(change=change):
                self.assertIsNone(opencode_stack.scope_report_for_offer(
                    [], self.base_env, attached=True, base=self.project))

        config = self.ordinary_config()
        config["plugins"] = []
        self.write_global(config)
        self.assertIsNone(opencode_stack.scope_report_for_offer(
            [], self.base_env, attached=True, base=self.project))

        config = self.ordinary_config()
        config["model"] = "local-gateway/work"
        self.write_global(config)
        self.assertIsNone(opencode_stack.scope_report_for_offer(
            [], self.base_env, attached=True, base=self.project))

    def test_fixed_lead_and_non_auto_workers_suppress_scope_offer(self):
        fixed = self.ordinary_config()
        fixed["default_agent"] = "orchestrator"
        fixed["plugins"][0]["options"].update({
            "routingSignals": True,
            "leadModel": "local-gateway/sol",
            "adviserModel": "local-gateway/adviser",
        })
        fixed["agents"] = {
            "orchestrator": {
                "model": "local-gateway/sol",
                "permissions": [
                    {"action": "edit", "resource": "lead-secret.txt", "effect": "allow"},
                ],
            },
            "general": {"mode": "subagent", "model": "local-gateway/auto"},
            "explore": {"mode": "subagent", "model": "local-gateway/auto"},
        }
        self.write_global(fixed)
        report = opencode_stack.auto_scope.inspect(self.project, self.base_env)
        self.assertEqual(report["ordinary_auto"]["status"], "not_configured")
        self.assertEqual(report["model"], "local-gateway/sol")
        self.assertIsNone(opencode_stack.scope_report_for_offer(
            [], self.base_env, attached=True, base=self.project))

        worker = self.ordinary_config()
        worker["agents"] = {
            "build": {
                "permissions": [
                    {"action": "read", "resource": "build-secret.txt", "effect": "allow"},
                ],
            },
            "general": {"mode": "subagent", "model": "local-gateway/work"},
            "explore": {"mode": "subagent", "model": "local-gateway/auto"},
        }
        self.write_global(worker)
        report = opencode_stack.auto_scope.inspect(self.project, self.base_env)
        self.assertEqual(report["workers"]["general"]["model"], "local-gateway/work")
        self.assertEqual(report["ordinary_auto"]["status"], "not_configured")
        self.assertIsNone(opencode_stack.scope_report_for_offer(
            [], self.base_env, attached=True, base=self.project))

    def test_present_scope_choice_both_tty_choices_and_invalid_input(self):
        self.write_global(self.ordinary_config())
        report = opencode_stack.scope_report_for_offer(
            [], self.base_env, attached=True, base=self.project)
        self.assertIsNotNone(report)
        for text, expected in (("use\n", "use"),
                               ("keep-native\n", "keep-native"),
                               ("invalid\nuse\n", "use"),
                               ("\nkeep-native\n", "keep-native")):
            with self.subTest(text=text):
                output = TTYOutput()
                choice = opencode_stack.present_scope_choice(
                    report, TTYInput(text), output)
                self.assertEqual(choice, expected)
                self.assertIn("Auto scoped workflow and configured permissions",
                              output.getvalue())
                self.assertIn("does not grant, change, or widen permissions",
                              output.getvalue())
                self.assertIn("- allow edit <redacted resource> (configured allow)",
                              output.getvalue())
                self.assertIn("not a runtime user denial", output.getvalue())
                self.assertIn("native default permissions", output.getvalue())
                self.assertIn('Choice ("use" or "keep-native")', output.getvalue())
                serialized = output.getvalue()
                for private_value in (
                    "approved-secret.txt", "denied-secret.txt",
                    "run-private-command", str(self.root),
                ):
                    self.assertNotIn(private_value, serialized)
        output = TTYOutput()
        self.assertIsNone(opencode_stack.present_scope_choice(
            report, TTYInput(""), output))
        invalid_output = TTYOutput()
        self.assertEqual(opencode_stack.present_scope_choice(
            report, TTYInput("nope\nuse\n"), invalid_output), "use")
        self.assertIn("Please type", invalid_output.getvalue())
        self.assertEqual(
            opencode_stack._safe_display("Authorization: Bearer supersecret123"),
            "[credential omitted]",
        )

    def test_scope_offer_report_does_not_expose_prompt_content(self):
        self.write_global(self.ordinary_config())
        report = opencode_stack.scope_report_for_offer(
            ["--prompt", "PROMPT_SECRET_CONTENT"], self.base_env,
            attached=True, base=self.project,
        )
        output = TTYOutput()
        opencode_stack.present_scope_choice(report, TTYInput("use\n"), output)
        self.assertNotIn("PROMPT_SECRET_CONTENT", output.getvalue())
        self.assertNotIn("approved-secret.txt", output.getvalue())

    def test_scope_offer_accepts_orchestrator_and_displays_reported_agent(self):
        def report_for(agent):
            return {
                "mode": "auto-scope-preflight",
                "read_only": True,
                "prompts": False,
                "permissions_changed": False,
                "project_configuration": "enabled",
                "configured_permissions_complete": True,
                "ordinary_auto": {
                    "agent": agent,
                    "model": "local-gateway/auto",
                    "status": "verified",
                },
                "configured_permissions": [{
                    "source": "global:dir-json",
                    "scope": "all-agents",
                    "action": "edit",
                    "resource": "<redacted resource>",
                    "effect": "allow",
                    "meaning": "configured allow",
                }],
                "unknown": [],
            }

        self.assertTrue(opencode_stack._valid_scope_report(report_for("build")))
        orchestrator = report_for("orchestrator")
        self.assertTrue(opencode_stack._valid_scope_report(orchestrator))
        offer = opencode_stack.format_scope_offer(orchestrator)
        self.assertIn("Agent: orchestrator; model: local-gateway/auto", offer)
        self.assertNotIn("Agent: build", offer)
        self.assertIn("does not grant, change, or widen permissions", offer)
        build_offer = opencode_stack.format_scope_offer(report_for("build"))
        self.assertIn("Agent: build; model: local-gateway/auto", build_offer)
        for agent in ("plan", "stack-orchestrator", "orchestrator-other", None):
            with self.subTest(agent=agent):
                self.assertFalse(
                    opencode_stack._valid_scope_report(report_for(agent)))

        fixed_model = report_for("orchestrator")
        fixed_model["model"] = "local-gateway/sol"
        self.assertFalse(opencode_stack._valid_scope_report(fixed_model))
        fixed_lead = report_for("orchestrator")
        fixed_lead["lead_model"] = "local-gateway/sol"
        self.assertFalse(opencode_stack._valid_scope_report(fixed_lead))
        non_auto_worker = report_for("orchestrator")
        non_auto_worker["workers"] = {
            "general": {"model": "local-gateway/work", "status": "different"},
            "explore": {"model": "local-gateway/auto", "status": "matches"},
        }
        self.assertFalse(opencode_stack._valid_scope_report(non_auto_worker))
        auto_scope_report = report_for("orchestrator")
        auto_scope_report["model"] = "local-gateway/auto"
        auto_scope_report["lead_model"] = "local-gateway/auto"
        auto_scope_report["workers"] = {
            "general": {"model": "local-gateway/auto", "status": "matches"},
            "explore": {"model": "local-gateway/auto", "status": "matches"},
        }
        self.assertTrue(opencode_stack._valid_scope_report(auto_scope_report))

    def test_main_terminal_choices_headless_and_unknown(self):
        def run_main(args, *, input_text, env_updates=None, attached=True):
            entries = {}
            env = dict(self.base_env)
            if env_updates:
                env.update(env_updates)
            captured = {}

            def capture_exec(path, argv, child_env):
                captured.update(path=path, argv=argv, env=child_env)

            stdin = TTYInput(input_text) if attached else io.StringIO(input_text)
            stdout = TTYOutput() if attached else io.StringIO()
            with mock.patch.object(opencode_stack, "_project_directory",
                                   return_value=self.project), \
                 mock.patch.object(opencode_stack, "resolve_binary",
                                   return_value="/fake/opencode"), \
                 mock.patch.object(opencode_stack.os, "execvpe",
                                   side_effect=capture_exec):
                status = opencode_stack.main(
                    args, env=env, stdin=stdin, stdout=stdout)
            return status, captured, stdout.getvalue()

        self.write_global(self.ordinary_config())
        status, captured, output = run_main(
            ["--prompt", "PROMPT_SECRET_CONTENT"], input_text="use\n")
        self.assertEqual(status, 0)
        self.assertEqual(captured["argv"], [
            "/fake/opencode", "--standalone", "--prompt", "PROMPT_SECRET_CONTENT",
        ])
        self.assertEqual(captured["env"][opencode_stack.INTERACTIVE_SCOPE_MARKER],
                         opencode_stack.INTERACTIVE_SCOPE_MARKER_VALUE)
        self.assertIn("Auto scoped workflow and configured permissions", output)
        self.assertNotIn("PROMPT_SECRET_CONTENT", output)
        self.assertNotIn("approved-secret.txt", output)

        status, captured, output = run_main(
            ["--prompt", "hello"], input_text="keep-native\n")
        self.assertEqual(status, 0)
        self.assertEqual(captured["argv"], ["/fake/opencode", "--standalone", "--prompt", "hello"])
        self.assertEqual(captured["env"][opencode_stack.INTERACTIVE_SCOPE_MARKER],
                         opencode_stack.INTERACTIVE_SCOPE_NATIVE_VALUE)

        status, captured, output = run_main(
            ["run", "hello"], input_text="")
        self.assertEqual(status, 0)
        self.assertEqual(captured["argv"], ["/fake/opencode", "run", "hello"])
        self.assertNotIn(opencode_stack.INTERACTIVE_SCOPE_MARKER, captured["env"])
        self.assertEqual(output, "")

        status, captured, output = run_main(
            ["--agent", "plan"], input_text="")
        self.assertEqual(status, 0)
        self.assertEqual(captured["argv"], ["/fake/opencode", "--standalone", "--agent", "plan"])
        self.assertNotIn("Auto scoped workflow", output)
        self.assertNotIn("Choice", output)

        status, captured, output = run_main(
            [], input_text="", env_updates={"OPENCODE_DISABLE_PROJECT_CONFIG": "1"})
        self.assertEqual(status, 0)
        self.assertEqual(captured["argv"], ["/fake/opencode", "--standalone"])
        self.assertEqual(output, "")

        malformed = self.ordinary_config()
        malformed["permissions"] = "not-a-list"
        self.write_global(malformed)
        status, captured, output = run_main([], input_text="")
        self.assertEqual(status, 0)
        self.assertEqual(output, "")
        self.assertEqual(captured["env"][opencode_stack.INTERACTIVE_SCOPE_MARKER],
                         opencode_stack.INTERACTIVE_SCOPE_MARKER_VALUE)

        status, captured, output = run_main(
            ["--prompt", "hello"], input_text="", attached=False)
        self.assertEqual(status, 0)
        self.assertEqual(captured["argv"], ["/fake/opencode", "--prompt", "hello"])
        self.assertNotIn(opencode_stack.INTERACTIVE_SCOPE_MARKER, captured["env"])
        self.assertEqual(output, "")

    def write_binary(self, path, *, executable=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['FAKE_OUTPUT'], 'w') as stream:\n"
            "    json.dump({'args': sys.argv[1:], 'marker': os.environ.get("
            "'OPENCODE_STACK_INTERACTIVE_SCOPE')}, stream)\n"
        )
        if executable:
            path.chmod(0o755)
        return path

    def test_binary_resolution_skips_self_and_uses_override(self):
        wrapper = self.write_binary(self.root / "bin" / "opencode")
        real_dir = self.root / "real"
        real = self.write_binary(real_dir / "opencode")
        env = {**self.base_env, "PATH": os.pathsep.join([
            str(wrapper.parent), str(real_dir),
        ])}
        self.assertEqual(opencode_stack.resolve_binary(env, wrapper), str(real))
        override_env = {**env, opencode_stack.BINARY_ENV: str(real)}
        self.assertEqual(opencode_stack.resolve_binary(override_env, wrapper), str(real))
        with self.assertRaises(ValueError):
            opencode_stack.resolve_binary(
                {**env, opencode_stack.BINARY_ENV: str(wrapper)}, wrapper)

    def test_binary_resolution_falls_back_to_managed_binary(self):
        managed = self.write_binary(
            self.home / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode")
        wrapper = self.root / "opencode-stack.py"
        wrapper.write_text("# placeholder\n")
        self.assertEqual(
            opencode_stack.resolve_binary({
                "PATH": str(self.root / "missing-path"),
                "HOME": str(self.home),
            }, wrapper),
            str(managed),
        )

    def run_entrypoint(self, *args, attached, env_updates=None):
        bin_dir = self.root / "bin"
        fake = self.write_binary(bin_dir / "opencode")
        output = self.root / "output.json"
        env = {
            "PATH": str(bin_dir),
            "HOME": str(self.home),
            "FAKE_OUTPUT": str(output),
        }
        if env_updates is not None:
            env.update(env_updates)
        command = [sys.executable, "-B", str(HERE / "opencode_stack.py"), *args]
        if attached:
            master, slave = pty.openpty()
            try:
                proc = subprocess.Popen(
                    command, stdin=slave, stdout=slave, stderr=slave, env=env,
                    cwd=self.root)
                os.close(slave)
                slave = None
                return_code = proc.wait(timeout=10)
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
        else:
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=env, timeout=10, cwd=self.root)
            return_code = result.returncode
        self.assertEqual(return_code, 0)
        self.assertTrue(fake.is_file())
        return json.loads(output.read_text())

    def test_entrypoint_executes_with_marker_only_for_attached_tui(self):
        result = self.run_entrypoint(
            "--agent", "plan", "--model", "local-gateway/work", "--prompt", "hi",
            attached=True,
            env_updates={opencode_stack.INTERACTIVE_SCOPE_MARKER: "stale"},
        )
        self.assertEqual(result["args"], [
            "--standalone", "--agent", "plan", "--model", "local-gateway/work",
            "--prompt", "hi",
        ])
        self.assertEqual(result["marker"], "standalone")

        headless = self.run_entrypoint(
            "run", "--standalone", "--model", "local-gateway/auto", "hi",
            attached=True,
            env_updates={opencode_stack.INTERACTIVE_SCOPE_MARKER: "standalone"},
        )
        self.assertEqual(headless["args"], [
            "run", "--standalone", "--model", "local-gateway/auto", "hi",
        ])
        self.assertIsNone(headless["marker"])

        detached = self.run_entrypoint("--prompt", "hi", attached=False)
        self.assertEqual(detached["args"], ["--prompt", "hi"])
        self.assertIsNone(detached["marker"])


if __name__ == "__main__":
    unittest.main()
