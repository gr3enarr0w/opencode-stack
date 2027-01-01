"""Regression for the stack CLI interactive-session entrypoint."""

from contextlib import nullcontext
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import opencode_stack
from managed_session import _selected_assets, protected_gateway, protected_session_data, read_profile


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
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.base_env = {"PATH": "", "HOME": str(self.home)}

    def test_hangup_unwinds_launcher_cleanup(self):
        script = """\
import os
import runpy
import signal
import sys
import tempfile

launcher, scratch = sys.argv[1:]
sys.argv = [launcher, "--version"]

def fake_binary(*args):
    with tempfile.TemporaryDirectory(dir=scratch):
        print("ready", flush=True)
        signal.pause()

os.execvpe = fake_binary
runpy.run_path(launcher, run_name="__main__")
"""
        scratch = self.root / "scratch"
        scratch.mkdir()
        env = {**self.base_env, "OPENCODE_STACK_OPENCODE_BINARY": "/usr/bin/true"}
        with subprocess.Popen([sys.executable, "-B", "-c", script,
                               str(HERE / "opencode_stack.py"), str(scratch)],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                self.assertEqual(child.stdout.readline(), b"ready\n")
                self.assertEqual(len(list(scratch.iterdir())), 1)
                child.send_signal(signal.SIGHUP)
                self.assertEqual(child.wait(timeout=5), 128 + signal.SIGHUP)
                self.assertEqual(list(scratch.iterdir()), [])
            finally:
                if child.poll() is None:
                    child.kill()

    def test_protected_session_store_is_private_and_worktree_bound(self):
        sibling = self.root / "sibling"
        sibling.mkdir()
        with protected_session_data(self.base_env, self.project) as path:
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            (path / "history").write_text("protected fixture")
            with self.assertRaisesRegex(ValueError, "another protected session"):
                with protected_session_data(self.base_env, self.project):
                    self.fail("a second same-worktree writer obtained the store")
            with protected_session_data(self.base_env, sibling) as separate:
                self.assertNotEqual(path, separate)
                self.assertFalse((separate / "history").exists())
        with protected_session_data(self.base_env, self.project) as reopened:
            self.assertEqual(reopened, path)
            self.assertEqual((reopened / "history").read_text(), "protected fixture")

    def test_protected_session_arguments_validate_exact_selection(self):
        parse = opencode_stack._protected_arguments
        self.assertEqual(parse(["run", "--session=ses_exact", "hello"])[1], "ses_exact")
        self.assertEqual(parse(["-s", "ses_exact"])[1], "ses_exact")
        self.assertEqual(parse(["run", "-c", "hello"])[1], "latest")
        self.assertIsNone(parse(["run", "--", "--session", "prompt"])[1])
        for args in (["run", "-s", "../foreign"], ["run", "--session"],
                     ["--continue", "--session", "ses_exact"]):
            with self.assertRaisesRegex(ValueError, "protected session"):
                parse(args)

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

    def test_explicit_inplace_fixture_edits_project_and_denies_sibling(self):
        gateway = HERE.parent
        sys.path.insert(0, str(gateway))
        try:
            import containment
        finally:
            sys.path.remove(str(gateway))
        if not containment.sandbox_exec_available():
            self.skipTest("macOS sandbox-exec unavailable")
        with tempfile.TemporaryDirectory(dir="/private/tmp") as temporary:
            root = Path(temporary).resolve()
            project, state, sibling = root / "project", root / "state", root / "sibling"
            for directory in (project, state, sibling):
                directory.mkdir(mode=0o700)
            (sibling / "outside.txt").write_text("fixture-secret")
            binary = root / "fixture-opencode"
            binary.write_text("#!/bin/sh\nif [ -n \"$FAKE_SECRET\" ]; then exit 23; fi\nprintf '%s' \"$PWD\" > cwd.txt\nprintf changed > edit.txt\n"
                              "if cat \"$1/outside.txt\" >/dev/null 2>&1; then exit 21; fi\n"
                              "if printf changed > \"$1/outside.txt\" 2>/dev/null; then exit 22; fi\n")
            binary.chmod(0o700)
            env = {"PATH": "/usr/bin:/bin", "HOME": str(root),
                   opencode_stack.BINARY_ENV: str(binary), "FAKE_SECRET": "do-not-forward"}
            result = subprocess.run([sys.executable, "-B", str(HERE / "opencode_stack.py"),
                                     "--protected-inplace-fixture", "--state-dir", str(state),
                                     "--", str(sibling)], cwd=project, env=env,
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Protected disposable fixture", result.stdout)
            self.assertEqual((project / "cwd.txt").read_text(), str(project))
            self.assertEqual((project / "edit.txt").read_text(), "changed")
            self.assertEqual((sibling / "outside.txt").read_text(), "fixture-secret")
            self.assertFalse((state / "project").exists())

    def test_inplace_fixture_rejects_directory_override(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(opencode_stack.main(["--protected-inplace-fixture", "--state-dir", "/tmp/state", "--", "--cwd", "/tmp"], env=self.base_env, stdout=io.StringIO()), 2)

    def test_unrecognized_managed_invocation_never_resolves_a_binary(self):
        for args in ([], ["--directory", str(self.project)], ["--version", "run"],
                     ["run", "--server", "http://127.0.0.1:1234", "hello"]):
            with self.subTest(args=args), \
                 mock.patch.object(opencode_stack, "resolve_binary") as resolve, \
                 mock.patch.object(opencode_stack.os, "execvpe") as execute, \
                 mock.patch("sys.stderr", new_callable=io.StringIO):
                result = opencode_stack.main(
                    args, env=self.base_env, stdin=io.StringIO(), stdout=io.StringIO(),
                )
                self.assertEqual(result, 2)
                resolve.assert_not_called()
                execute.assert_not_called()

    def test_protected_argument_filters_only_options(self):
        args = ["run", "--standalone", "--title", "--standalone", "--", "--server", "--auto"]
        self.assertEqual(opencode_stack._protected_arguments(args)[0], [
            "run", "--title", "--standalone", "--", "--server", "--auto",
        ])
        with self.assertRaisesRegex(ValueError, "fixes the project"):
            opencode_stack._protected_arguments(["run", "--server=http://127.0.0.1:1234", "prompt"])

    def test_protected_profile_refuses_a_key_inside_the_worktree(self):
        key = self.home / ".config/rex/gateway-private/opencode-key"
        key.parent.mkdir(parents=True)
        key.write_text("fixture-private-scoped-key")
        key.chmod(0o600)
        self.write_global({"providers": {"local-gateway": {
            "package": "@opencode/ai/providers/openai-compatible",
            "models": {"auto": {}},
            "settings": {"baseURL": "http://127.0.0.1:4412/v1", "apiKey": "{file:" + str(key) + "}"},
        }}})
        with self.assertRaisesRegex(ValueError, "overlap the selected worktree"):
            read_profile(self.base_env, project=key.parent)

    def test_project_configuration_is_never_silently_dropped(self):
        (self.project / ".git").touch()
        (self.project / "opencode.json").write_text('{"permissions":[]}')
        with mock.patch.object(Path, "cwd", return_value=self.project), \
             mock.patch.object(opencode_stack, "resolve_binary") as resolve, \
             mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            status = opencode_stack.main(["run", "continue"], env=self.base_env,
                                         stdin=io.StringIO(), stdout=io.StringIO())
        self.assertEqual(status, 1)
        self.assertIn("could not apply the project's OpenCode configuration", stderr.getvalue())
        resolve.assert_not_called()

    def test_protected_gateway_preserves_typed_responses_and_dispatch_metadata(self):
        protected_key = "fixture-scoped-gateway-key"
        seen = []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.headers["Authorization"], self.headers["X-Local-Dispatch"], body["model"]))
                self.send_response(424)
                self.send_header("Content-Type", "application/json")
                self.send_header("Retry-After", "3")
                self.send_header("X-Local-Outcome-Ack", "receipt-01")
                self.end_headers()
                self.wfile.write(json.dumps({"error": {"type": "outage",
                                                        "message": protected_key}}).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as gateway:
            thread = threading.Thread(target=gateway.serve_forever, daemon=True)
            thread.start()
            try:
                config = self.write_global({"providers": {"local-gateway": {
                    "package": "@opencode/ai/providers/openai-compatible",
                    "models": {"auto": {}},
                    "settings": {
                        "baseURL": f"http://127.0.0.1:{gateway.server_port}/v1",
                        "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
                    },
                }}})
                config.chmod(0o600)
                env = {**self.base_env, "OPENCODE_GATEWAY_KEY": protected_key}
                with protected_gateway(env) as (profile, port, assets):
                    self.assertEqual(assets, {})
                    token = profile["providers"]["local-gateway"]["settings"]["apiKey"]
                    self.assertNotEqual(token, protected_key)
                    for bearer, model, expected in (
                        ("wrong", "auto", 401), (token, "undeclared", 403), (token, "auto", 424),
                    ):
                        with self.subTest(status=expected):
                            connection = HTTPConnection("127.0.0.1", port, timeout=5)
                            try:
                                connection.request(
                                    "POST", "/v1/chat/completions", json.dumps({"model": model}),
                                    {"Authorization": "Bearer " + bearer,
                                     "Content-Type": "application/json", "X-Local-Dispatch": "dispatch-01"},
                                )
                                with connection.getresponse() as result:
                                    self.assertEqual(result.status, expected)
                                    data = result.read()
                                    if expected == 424:
                                        self.assertEqual(result.getheader("Retry-After"), "3")
                                        self.assertEqual(result.getheader("X-Local-Outcome-Ack"), "receipt-01")
                                        self.assertEqual(json.loads(data)["error"], {
                                            "type": "outage", "message": "[redacted]",
                                        })
                            finally:
                                connection.close()
                    self.assertEqual(seen, [("Bearer " + protected_key, "dispatch-01", "auto")])
            finally:
                gateway.shutdown()
                thread.join()

    def test_protected_profile_refuses_unmanaged_credential_file(self):
        secret = self.home / "unmanaged-secret"
        secret.write_text("fixture-unrelated-secret")
        secret.chmod(0o600)
        self.write_global({"providers": {"local-gateway": {
            "package": "@opencode/ai/providers/openai-compatible",
            "models": {"auto": {}},
            "settings": {"baseURL": "http://127.0.0.1:4412/v1",
                         "apiKey": "{file:" + str(secret) + "}"},
        }}})
        with self.assertRaisesRegex(ValueError, "outside managed storage"):
            read_profile(self.base_env)

    def test_protected_launcher_refuses_approved_gsd_plan_until_dispatch_is_packaged(self):
        # This is the same valid plan shape accepted by the GSD wave adapter.
        # A protected launch must fail before starting a worker while it lacks
        # the dispatcher and its recovery state inside the sandbox.
        config = self.ordinary_config()
        config["providers"] = {}
        config["plugins"][0]["options"]["approvedPhasedPlan"] = {
            "objective": "Execute the approved phased GSD plan",
            "approved": ["src/app.py"],
            "plan": {
                "requirements": [{"id": "R1", "text": "fix the app"}],
                "phases": [{"id": "one", "tasks": [{
                    "id": "fix", "objective": "fix the app",
                    "requirements": ["R1"], "reads": [],
                    "writes": ["src/app.py"], "checks": ["app is fixed"],
                }]}],
            },
        }
        sys.path.insert(0, str(HERE.parent))
        try:
            import gsd_waves
            approved = config["plugins"][0]["options"]["approvedPhasedPlan"]
            self.assertEqual(len(gsd_waves.translate_plan(approved["plan"], set(approved["approved"]))), 1)
        finally:
            sys.path.remove(str(HERE.parent))
        with self.assertRaisesRegex(ValueError, "unsupported protected local routing options"):
            _selected_assets(config, self.home / "opencode.json", str(self.home))

        del config["plugins"][0]["options"]["approvedPhasedPlan"]
        assets = _selected_assets(config, self.home / "opencode.json", str(self.home))
        self.assertIn("plugins/local-routing/index.ts", assets)
        self.assertNotIn("dispatch.py", assets)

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

    def test_default_tui_disables_project_loading_and_uses_only_normal_profile(self):
        _, env = opencode_stack.build_invocation(
            ["--prompt", "hello"], attached=True,
            env={**self.base_env, "OPENCODE_DISABLE_PROJECT_CONFIG": "0",
                 "OPENCODE_CONFIG": "opencode.json",
                 "OPENCODE_CONFIG_DIR": ".opencode",
                 "OPENCODE_CONFIG_CONTENT": '{"commands": {}}'},
        )
        self.assertEqual(env["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")
        for key in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT"):
            self.assertNotIn(key, env)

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
                expected = ["--standalone", *args] if args in ([], ["--prompt", "hello"]) else args
                self.assertEqual(forwarded, expected)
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
        (self.project / ".git").touch()

        def run_main(args, *, input_text, env_updates=None, attached=True):
            env = {**self.base_env, **(env_updates or {})}
            captured = {}
            stdin = TTYInput(input_text) if attached else io.StringIO(input_text)
            stdout = TTYOutput() if attached else io.StringIO()

            def run_managed(forwarded, *, interactive, resume=None):
                captured["args"] = forwarded
                captured["interactive"] = interactive
                return SimpleNamespace(returncode=0)

            def workspace(project, state, binary, profile, port, *, assets, session_data,
                          terminal_marker, terminal_device):
                self.assertEqual(project, self.project.resolve())
                self.assertEqual(binary, "/fake/opencode")
                captured["marker"] = terminal_marker
                return nullcontext(SimpleNamespace(run_managed=run_managed))

            module = SimpleNamespace(managed_workspace=workspace)
            with mock.patch.object(Path, "cwd", return_value=self.project), \
                 mock.patch.object(opencode_stack, "resolve_binary", return_value="/fake/opencode"), \
                 mock.patch.object(opencode_stack, "_containment_module", return_value=module), \
                 mock.patch("managed_session.protected_gateway", return_value=nullcontext(({}, 1234, {}))), \
                 mock.patch.object(opencode_stack.os, "execvpe") as raw_exec, \
                 mock.patch("sys.stderr", new_callable=io.StringIO):
                status = opencode_stack.main(args, env=env, stdin=stdin, stdout=stdout)
                raw_exec.assert_not_called()
            return status, captured, stdout.getvalue()

        self.write_global(self.ordinary_config())
        status, captured, output = run_main(
            ["--prompt", "PROMPT_SECRET_CONTENT"], input_text="use\n")
        self.assertEqual(status, 0)
        self.assertEqual(captured["args"], [
            "--prompt", "PROMPT_SECRET_CONTENT",
        ])
        self.assertEqual(captured["marker"],
                         opencode_stack.INTERACTIVE_SCOPE_MARKER_VALUE)
        self.assertIn("Auto scoped workflow and configured permissions", output)
        self.assertNotIn("PROMPT_SECRET_CONTENT", output)
        self.assertNotIn("approved-secret.txt", output)

        status, captured, output = run_main(
            ["--prompt", "hello"], input_text="keep-native\n")
        self.assertEqual(status, 0)
        self.assertEqual(captured["args"], ["--prompt", "hello"])
        self.assertEqual(captured["marker"],
                         opencode_stack.INTERACTIVE_SCOPE_NATIVE_VALUE)

        status, captured, output = run_main(
            ["run", "hello"], input_text="")
        self.assertEqual(status, 0)
        self.assertEqual(captured["args"], ["run", "hello"])
        self.assertIsNone(captured["marker"])
        self.assertEqual(output, "")

        status, captured, output = run_main(
            ["--agent", "plan"], input_text="")
        self.assertEqual(status, 0)
        self.assertEqual(captured["args"], ["--agent", "plan"])
        self.assertNotIn("Auto scoped workflow", output)
        self.assertNotIn("Choice", output)

        status, captured, output = run_main(
            [], input_text="", env_updates={"OPENCODE_DISABLE_PROJECT_CONFIG": "1"})
        self.assertEqual(status, 0)
        self.assertEqual(captured["args"], [])
        self.assertEqual(output, "")

        malformed = self.ordinary_config()
        malformed["permissions"] = "not-a-list"
        self.write_global(malformed)
        status, captured, output = run_main([], input_text="")
        self.assertEqual(status, 0)
        self.assertEqual(output, "")
        self.assertEqual(captured["marker"],
                         opencode_stack.INTERACTIVE_SCOPE_MARKER_VALUE)

        status, captured, output = run_main(
            ["--prompt", "hello"], input_text="", attached=False)
        self.assertEqual(status, 2)
        self.assertEqual(captured, {})
        self.assertEqual(output, "")

    def write_binary(self, path, *, executable=True, supports_project_config=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "if sys.argv[1:] == ['--standalone', 'debug', 'config']:\n"
            "    paths = [pathlib.Path(os.environ['XDG_CONFIG_HOME']) / 'opencode/opencode.json']\n"
            f"    if not {supports_project_config!r} or os.environ['OPENCODE_DISABLE_PROJECT_CONFIG'] == '0':\n"
            "        paths.append(pathlib.Path.cwd() / 'opencode.json')\n"
            "    print(json.dumps([{'path': str(path)} for path in paths if path.is_file()]))\n"
            "    sys.exit(0)\n"
            f"with open({str(self.root / 'output.json')!r}, 'w') as stream:\n"
            "    json.dump({'args': sys.argv[1:], 'marker': os.environ.get("
            "'OPENCODE_STACK_INTERACTIVE_SCOPE'), 'disable': os.environ.get("
            "'OPENCODE_DISABLE_PROJECT_CONFIG')}, stream)\n"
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

    def test_version_and_help_forward_without_scope_marker(self):
        for flag in ("--help", "--version"):
            with self.subTest(flag=flag), \
                 mock.patch.object(opencode_stack, "resolve_binary", return_value="/fake/opencode"), \
                 mock.patch.object(opencode_stack.os, "execvpe") as execute:
                env = {**self.base_env, opencode_stack.INTERACTIVE_SCOPE_MARKER: "stale"}
                self.assertEqual(opencode_stack.main([flag], env=env), 0)
                binary, args, child_env = execute.call_args.args
                self.assertEqual((binary, args), ("/fake/opencode", ["/fake/opencode", flag]))
                self.assertNotIn(opencode_stack.INTERACTIVE_SCOPE_MARKER, child_env)

    def run_entrypoint(self, *args, attached, env_updates=None, supported=True, expected=0):
        bin_dir = self.root / "bin"
        fake = self.write_binary(bin_dir / "opencode", supports_project_config=supported)
        output = self.root / "output.json"
        env = {
            "PATH": str(bin_dir),
            "HOME": str(self.home),
        }
        if env_updates is not None:
            env.update(env_updates)
        mode = [] if args and args[0] == "--trust-project" else ["--native"]
        command = [sys.executable, "-B", str(HERE / "opencode_stack.py"), *mode, *args]
        if attached:
            import pty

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
        self.assertEqual(return_code, expected)
        self.assertTrue(fake.is_file())
        if expected:
            self.assertFalse(output.exists())
            return None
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

        detached = self.run_entrypoint("--prompt", "hi", attached=False)
        self.assertEqual(detached["args"], ["--standalone", "--prompt", "hi"])
        self.assertIsNone(detached["marker"])
        self.assertEqual(detached["disable"], "1")

    def test_tui_refuses_unverified_project_config_control_before_launch(self):
        self.run_entrypoint(attached=True, supported=False, expected=2)

    def test_tui_refuses_external_server_before_launch(self):
        self.run_entrypoint("--server", "http://127.0.0.1:1", attached=True, expected=2)

    def test_native_tui_refuses_project_owned_global_profile(self):
        worktree = self.root / "project"
        (worktree / ".git").mkdir(parents=True)
        (worktree / "src").mkdir()
        config = worktree / "profile"
        config.mkdir()
        (config / "opencode").mkdir()
        external_link = self.root / "config-link"
        external_link.symlink_to(config, target_is_directory=True)

        for config_location in (config, external_link):
            with self.subTest(config_location=config_location):
                self.run_entrypoint("./project/src", attached=True, expected=2,
                                    env_updates={"XDG_CONFIG_HOME": str(config_location)})

    def test_tui_positional_directory_and_explicit_project_trust(self):
        result = self.run_entrypoint("./project", attached=True)
        self.assertEqual(result["args"], ["--standalone", "./project"])
        self.assertEqual(result["disable"], "1")

        result = self.run_entrypoint("--trust-project", "./project", attached=True,
                                     supported=False)
        self.assertEqual(result["args"], ["--standalone", "./project"])
        self.assertIsNone(result["disable"])


if __name__ == "__main__":
    unittest.main()
