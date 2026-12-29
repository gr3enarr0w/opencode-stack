"""Offline checks for the isolated prompt-preparation candidate integration."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "prompt_preparation_fixture.py"
PLUGIN_TEST = HERE / "opencode/plugins/prompt-preparation/index.test.ts"
SCRIPT = HERE / "prompt_preparation_cli.py"
BRIDGE = HERE / "prompt_preparation_bridge.py"
PLUGIN = HERE / "opencode/plugins/prompt-preparation"
ORIGINAL = (
    "Fix the broken link in README.md. Change only that file. "
    "The link must resolve locally."
)
OVERRIDES = ["Use relative links."]
REQUEST = {"id": "task-7-r1", "user_text": ORIGINAL, "project_overrides": OVERRIDES}


class ExecutableFixtureTest(unittest.TestCase):
    def invoke(self, behavior=None):
        with tempfile.TemporaryDirectory(prefix="prompt-preparation-fixture-") as temp:
            root = Path(temp)
            log = root / "calls.jsonl"
            config = root / "behavior.json"
            config.write_text(json.dumps({"log": str(log), **(behavior or {})}))
            done = subprocess.run(
                [str(Path(sys.executable).resolve()), str(FIXTURE), "--behavior", str(config)],
                input=json.dumps(REQUEST), text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            calls = [json.loads(line) for line in log.read_text().splitlines() if line]
            return done.stdout, calls

    def test_normal_request_and_result_follow_the_documented_contract(self):
        output, calls = self.invoke()
        result = json.loads(output)
        self.assertEqual(result, {
            "id": "task-7-r1",
            "intent": "Fix the broken link in README.md.",
            "material_missing_information": [],
            "constraints": ["Use relative links."],
            "assumptions": [],
            "task_boundaries": ["Change only that file."],
            "acceptance_criteria": ["The link must resolve locally."],
        })
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["request"], REQUEST)

    def test_modes_produce_controlled_invalid_clarification_and_contradiction(self):
        clarify, _ = self.invoke({"mode": "clarify"})
        self.assertEqual(json.loads(clarify)["material_missing_information"],
                         ["Which link in README.md is broken?"])
        contradiction, _ = self.invoke({"mode": "contradictory"})
        self.assertIn("You may also update CHANGELOG.md.",
                      json.loads(contradiction)["task_boundaries"])
        conflict, _ = self.invoke({"mode": "conflicting-assumption"})
        self.assertEqual(json.loads(conflict)["assumptions"],
                         ["Do not use relative links."])
        invalid, _ = self.invoke({"mode": "invalid"})
        with self.assertRaises(ValueError):
            json.loads(invalid)


class PluginContractTest(unittest.TestCase):
    def test_node_plugin_contract(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is required by the offline OpenCode plugin tests")
        done = subprocess.run(
            [node, "--test", str(PLUGIN_TEST)],
            cwd=HERE.parent, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class ManualWorkspaceHelperTest(unittest.TestCase):
    @staticmethod
    def helper(*args):
        return subprocess.run(
            [str(Path(sys.executable).resolve()), "-B", str(SCRIPT), *map(str, args)],
            capture_output=True, text=True, timeout=15,
        )

    def test_manual_workspace_creates_synthetic_project_without_profile_or_inference(self):
        profile = HERE / "opencode/opencode.json"
        before = profile.read_bytes()
        profile_config = json.loads(before)
        with tempfile.TemporaryDirectory(prefix="prompt-prep-manual-") as temp:
            root = Path(temp) / "workspace"
            done = self.helper(
                "--manual-workspace", root,
                "--graph-python", Path(sys.executable).resolve(),
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            manifest = json.loads(done.stdout)
            config_path = Path(manifest["config"])
            config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(config["instructions"], [])
            self.assertNotIn("mcp", config)
            self.assertEqual(config["model"], profile_config["model"])
            self.assertEqual(config["agents"], profile_config["agents"])
            self.assertEqual(len(config["plugins"]), 1)
            entry = config["plugins"][0]
            self.assertEqual(entry["package"], str(PLUGIN.resolve()))
            self.assertEqual(entry["options"]["executable"],
                             str(Path(sys.executable).resolve()))
            self.assertEqual(entry["options"]["arguments"],
                             ["-I", str(BRIDGE.resolve())])
            self.assertEqual(entry["options"]["timeoutMs"], 120000)
            self.assertTrue(entry["options"]["stateDir"].startswith(str(root.resolve())))
            self.assertTrue((root / "runtime").is_dir())
            cancel_config = json.loads(
                Path(manifest["cancel_config"]).read_text(encoding="utf-8"))
            cancel_options = cancel_config["plugins"][0]["options"]
            self.assertEqual(cancel_options["executable"],
                             str(Path(sys.executable).resolve()))
            wrapper = Path(cancel_options["arguments"][1])
            self.assertTrue(wrapper.is_file())
            wrapper_text = wrapper.read_text(encoding="utf-8")
            self.assertIn("pause-preparation", wrapper_text)
            self.assertIn("os.execv", wrapper_text)
            self.assertIn(str(BRIDGE.resolve()), wrapper_text)
            project = Path(manifest["project"])
            self.assertEqual((project / "README.md").read_text(),
                             "[guide](missing.md)\n")
            self.assertEqual((project / "prompting-guide.md").read_text(), "guide\n")
            for name, marker in (
                ("check.sh", "CHECK_PASSED"),
                ("ordinary-check.sh", "ORDINARY_PASSED"),
            ):
                script = project / name
                self.assertTrue(script.is_file())
                self.assertTrue(os.access(script, os.X_OK))
                self.assertIn(marker, script.read_text(encoding="utf-8"))
            baseline = json.loads(
                (root / "manual-baseline.json").read_text(encoding="utf-8"))
            expected = json.loads(json.dumps(config))
            expected["plugins"] = []
            self.assertEqual(baseline, expected)
            self.assertFalse((root / "state/prompt-preparation").exists())
            (project / "README.md").write_text("sentinel\n", encoding="utf-8")
            second = self.helper(
                "--manual-workspace", root,
                "--graph-python", Path(sys.executable).resolve(),
            )
            self.assertNotEqual(second.returncode, 0)
            self.assertEqual((project / "README.md").read_text(encoding="utf-8"),
                             "sentinel\n")
        self.assertEqual(profile.read_bytes(), before)

    def test_manual_workspace_preserves_selected_venv_executable_symlink(self):
        import venv
        with tempfile.TemporaryDirectory(prefix="prompt-prep-manual-venv-") as temp:
            base = Path(temp)
            environment = base / "graph-venv"
            venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
            selected = environment / "bin/python"
            self.assertTrue(selected.is_symlink())
            target = selected.resolve()
            self.assertNotEqual(target, selected)
            located = subprocess.run(
                [str(selected), "-I", "-c",
                 "import sysconfig; print(sysconfig.get_path('purelib'))"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(located.returncode, 0, located.stderr)
            package = Path(located.stdout.strip()) / "agent_prompt"
            package.mkdir(parents=True, exist_ok=True)
            (package / "__init__.py").write_text(
                "MARKER = 'disposable-venv-agent-prompt'\n", encoding="utf-8")
            imported = subprocess.run(
                [str(selected), "-I", "-c",
                 "import agent_prompt; print(agent_prompt.MARKER)"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(imported.returncode, 0, imported.stderr)
            self.assertEqual(imported.stdout.strip(),
                             "disposable-venv-agent-prompt")

            root = base / "workspace"
            done = self.helper(
                "--manual-workspace", root, "--graph-python", selected,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            manifest = json.loads(done.stdout)
            config = json.loads(
                Path(manifest["config"]).read_text(encoding="utf-8"))
            cancel_config = json.loads(
                Path(manifest["cancel_config"]).read_text(encoding="utf-8"))
            entry = config["plugins"][0]["options"]
            cancel_entry = cancel_config["plugins"][0]["options"]
            self.assertEqual(entry["executable"], str(selected))
            self.assertEqual(cancel_entry["executable"], str(selected))
            self.assertNotEqual(entry["executable"], str(target))
            marker = json.loads(
                (root / ".prompt-preparation-manual.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(marker["graph_python"], str(selected))
            wrapper_text = Path(cancel_entry["arguments"][1]).read_text(
                encoding="utf-8")
            self.assertIn(repr(str(selected)), wrapper_text)
            self.assertNotIn(repr(str(target)), wrapper_text)

    def test_manual_workspace_preserves_explicit_base_config_without_modifying_source(self):
        with tempfile.TemporaryDirectory(prefix="prompt-prep-manual-base-") as temp:
            source = Path(temp) / "isolated-profile.json"
            base = {
                "model": "fixture/model",
                "plugins": [{"package": "existing-plugin", "options": {"x": 1}}],
                "permissions": [
                    {"action": "read", "resource": "*", "effect": "allow"}
                ],
            }
            source.write_text(json.dumps(base), encoding="utf-8")
            before = source.read_bytes()
            root = Path(temp) / "workspace"
            done = self.helper(
                "--manual-workspace", root,
                "--graph-python", Path(sys.executable).resolve(),
                "--base-config", source,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(source.read_bytes(), before)
            manifest = json.loads(done.stdout)
            config = json.loads(
                Path(manifest["config"]).read_text(encoding="utf-8"))
            self.assertEqual(config["model"], "fixture/model")
            self.assertEqual(config["permissions"], base["permissions"])
            self.assertEqual(len(config["plugins"]), 2)
            self.assertEqual(config["plugins"][0]["package"], "existing-plugin")
            self.assertEqual(config["plugins"][1]["package"], str(PLUGIN.resolve()))
            baseline = json.loads(
                (root / "manual-baseline.json").read_text(encoding="utf-8"))
            self.assertEqual(baseline["plugins"], [base["plugins"][0]])

    def test_manual_disable_and_report_keep_workspace_scope_and_redact_content(self):
        with tempfile.TemporaryDirectory(prefix="prompt-prep-manual-report-") as temp:
            root = Path(temp) / "workspace"
            done = self.helper(
                "--manual-workspace", root,
                "--graph-python", Path(sys.executable).resolve(),
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            manifest = json.loads(done.stdout)
            project = Path(manifest["project"])
            state = root / "state/prompt-preparation"
            state.mkdir(parents=True)
            receipts = [
                {
                    "id": "task-a", "status": "terminal", "terminal": True,
                    "outcome": "draft",
                    "advice": {"intent": "SECRET_RAW_ADVICE"},
                    "structured_guidance": {"goal": "SECRET_GUIDANCE"},
                },
                {
                    "id": "task-b", "status": "pending", "terminal": False,
                    "reason": "SECRET_REASON",
                },
                {
                    "id": "task-c", "status": "terminal", "terminal": True,
                    "outcome": "cancelled", "reason": "cancelled",
                },
                {
                    "id": "task-d", "status": "terminal", "terminal": True,
                    "outcome": "clarify", "advice": {},
                },
            ]
            for index, row in enumerate(receipts):
                (state / f"receipt-{index}.json").write_text(
                    json.dumps(row), encoding="utf-8")
            (root / "state/manual-check-results.jsonl").write_text(
                '{"result":"failed"}\n{"result":"passed"}\n', encoding="utf-8")
            (root / "state/manual-ordinary-results.jsonl").write_text(
                '{"result":"passed"}\n', encoding="utf-8")
            (project / "README.md").write_text(
                "[Prompting Guide](prompting-guide.md)\n", encoding="utf-8")
            (project / "ordinary.txt").write_text(
                "ordinary edit complete", encoding="utf-8")
            report_run = self.helper("--report-manual-workspace", root)
            self.assertEqual(report_run.returncode, 0, report_run.stderr)
            report = json.loads(report_run.stdout)
            self.assertTrue(report["redacted"])
            self.assertTrue(report["offline"])
            self.assertEqual(report["preparation"]["records"], 4)
            self.assertEqual(report["preparation"]["outcomes"], {
                "draft": 1, "clarify": 1, "fallback-original": 0, "cancelled": 1,
            })
            self.assertEqual(report["preparation"]["pending"], 1)
            self.assertEqual(report["preparation"]["guidance_records"], 1)
            self.assertEqual(report["interruptions"]["cancelled"], 1)
            self.assertEqual(report["interruptions"]["reconcile"], 1)
            self.assertTrue(report["interruptions"]["denied_target_absent"])
            self.assertEqual(report["completion"]["failed_checks"], 1)
            self.assertEqual(report["completion"]["corrections"], 1)
            self.assertEqual(report["completion"]["verifications"], 1)
            self.assertTrue(report["completion"]["completed"])
            self.assertTrue(report["completion"]["ordinary_after_disable"])
            self.assertFalse(report["disable"]["plugin_absent"])
            self.assertTrue(report["disable"]["preserved_settings"])
            self.assertIsNone(report["disable"]["state_unchanged_since_disable"])
            encoded = json.dumps(report)
            for forbidden in (
                "SECRET_RAW_ADVICE", "SECRET_GUIDANCE", "SECRET_REASON",
                "prompting-guide.md", "ordinary edit complete", str(root),
            ):
                self.assertNotIn(forbidden, encoded)
            disable_run = self.helper("--disable-manual-workspace", root)
            self.assertEqual(disable_run.returncode, 0, disable_run.stderr)
            result = json.loads(disable_run.stdout)
            self.assertTrue(result["candidate_absent"])
            self.assertTrue(result["candidate_entry_removed"])
            self.assertTrue(result["preserved_settings"])
            baseline = json.loads(
                (root / "manual-baseline.json").read_text(encoding="utf-8"))
            current = json.loads(
                (root / "config/opencode/opencode.json").read_text(encoding="utf-8"))
            self.assertEqual(current, baseline)
            self.assertTrue((root / "manual-disable-snapshot.json").is_file())
            after_run = self.helper("--report-manual-workspace", root)
            self.assertEqual(after_run.returncode, 0, after_run.stderr)
            after = json.loads(after_run.stdout)
            self.assertTrue(after["disable"]["plugin_absent"])
            self.assertTrue(after["disable"]["preserved_settings"])
            self.assertTrue(after["disable"]["state_unchanged_since_disable"])
            (state / "late.json").write_text(
                json.dumps(receipts[0]), encoding="utf-8")
            changed_run = self.helper("--report-manual-workspace", root)
            self.assertEqual(changed_run.returncode, 0, changed_run.stderr)
            changed = json.loads(changed_run.stdout)
            self.assertFalse(
                changed["disable"]["state_unchanged_since_disable"])

    def test_manual_report_detects_empty_state_created_after_disable(self):
        with tempfile.TemporaryDirectory(prefix="prompt-prep-manual-state-") as temp:
            root = Path(temp) / "workspace"
            done = self.helper(
                "--manual-workspace", root,
                "--graph-python", Path(sys.executable).resolve(),
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            disable_run = self.helper("--disable-manual-workspace", root)
            self.assertEqual(disable_run.returncode, 0, disable_run.stderr)
            before = json.loads(
                self.helper("--report-manual-workspace", root).stdout)
            self.assertTrue(before["disable"]["state_unchanged_since_disable"])
            state = root / "state/prompt-preparation"
            state.mkdir(parents=True)
            after = json.loads(
                self.helper("--report-manual-workspace", root).stdout)
            self.assertFalse(after["disable"]["state_unchanged_since_disable"])
            second_disable = self.helper("--disable-manual-workspace", root)
            self.assertEqual(second_disable.returncode, 0, second_disable.stderr)
            result = json.loads(second_disable.stdout)
            self.assertTrue(result["candidate_absent"])
            self.assertFalse(result["candidate_entry_removed"])
            snapshot = json.loads((root / "manual-disable-snapshot.json").read_text())
            self.assertFalse(snapshot["exists"])
            still_after = json.loads(
                self.helper("--report-manual-workspace", root).stdout)
            self.assertFalse(
                still_after["disable"]["state_unchanged_since_disable"])

    def test_manual_workspace_requires_absolute_existing_graph_python(self):
        with tempfile.TemporaryDirectory(prefix="prompt-prep-manual-python-") as temp:
            root = Path(temp) / "workspace"
            for value in ("relative-python", Path(temp) / "missing-python"):
                done = self.helper(
                    "--manual-workspace", root, "--graph-python", value)
                self.assertNotEqual(done.returncode, 0)
                self.assertFalse(root.exists())
            missing = self.helper("--manual-workspace", root)
            self.assertNotEqual(missing.returncode, 0)
            self.assertFalse(root.exists())

    def test_manual_disable_refuses_changed_non_plugin_settings(self):
        with tempfile.TemporaryDirectory(prefix="prompt-prep-manual-drift-") as temp:
            root = Path(temp) / "workspace"
            done = self.helper(
                "--manual-workspace", root,
                "--graph-python", Path(sys.executable).resolve(),
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            config_path = root / "config/opencode/opencode.json"
            changed = json.loads(config_path.read_text(encoding="utf-8"))
            changed["model"] = "changed/model"
            config_path.write_text(json.dumps(changed), encoding="utf-8")
            refused = self.helper("--disable-manual-workspace", root)
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(json.loads(config_path.read_text(encoding="utf-8")),
                             changed)
            self.assertFalse((root / "manual-disable-snapshot.json").exists())

    def test_manual_helpers_refuse_non_workspace_directories(self):
        with tempfile.TemporaryDirectory(prefix="prompt-prep-manual-refuse-") as temp:
            target = Path(temp) / "not-workspace"
            target.mkdir()
            (target / "keep.txt").write_text("keep\n", encoding="utf-8")
            for flag in ("--disable-manual-workspace", "--report-manual-workspace"):
                done = self.helper(flag, target)
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual((target / "keep.txt").read_text(encoding="utf-8"),
                                 "keep\n")
                self.assertEqual(sorted(path.name for path in target.iterdir()),
                                 ["keep.txt"])


class CandidateBoundaryTest(unittest.TestCase):
    def test_ordinary_profile_does_not_load_or_expose_preparation(self):
        profile = json.loads((HERE / "opencode/opencode.json").read_text())
        packages = [row.get("package", "") for row in profile.get("plugins", [])]
        self.assertFalse(any("prompt-preparation" in package for package in packages),
                         packages)
        self.assertNotIn("prepare_prompt", json.dumps(profile))

    def test_candidate_tool_description_makes_bypass_conditional_and_explicit(self):
        source = (HERE / "opencode/plugins/prompt-preparation/index.ts").read_text()
        for phrase in (
            "Optional preparation advice",
            "without another request or separate inference call",
            "clear edit", "already supplied", "incidentally", "skip preparation",
            'length or the word \\"prompt\\" alone',
            "Never call it automatically",
            "unavailable, denied or not offered",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, source)

    def test_full_sequence_integration_is_runnable_and_registered(self):
        integration = HERE / "opencode/test_prompt_preparation_integration.py"
        self.assertTrue(integration.is_file())
        done = subprocess.run(
            [str(Path(sys.executable).resolve()), "-B", str(integration), "--help"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("--binary", done.stdout)
        runner = (HERE / "opencode/cli_regressions.py").read_text(encoding="utf-8")
        self.assertIn('"prompt_preparation"', runner)
        self.assertIn("ordinary lead", integration.read_text(encoding="utf-8").lower())

    def test_cli_fixture_is_runnable_and_documented(self):
        script = HERE / "prompt_preparation_cli.py"
        done = subprocess.run(
            [str(Path(sys.executable).resolve()), str(script), "--help"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Observable OpenCode CLI fixture", done.stdout)
        for phrase in (
            "--manual-workspace", "--disable-manual-workspace",
            "--report-manual-workspace",
        ):
            self.assertIn(phrase, done.stdout)

    def test_cli_interrupted_scenario_cancels_then_waits_before_cleanup_escalation(self):
        source = (HERE / "prompt_preparation_cli.py").read_text()
        scenario = source.split('interrupted = base / "interrupted"', 1)[1]
        scenario = scenario.split("def cancelled_outcome", 1)[0]
        cancel = scenario.index("os.kill(first.pid, signal.SIGINT)")
        wait = scenario.index("wait_for_receipt", cancel)
        escalation = scenario.index("os.killpg(first.pid, signal.SIGKILL)", wait)
        self.assertLess(cancel, wait)
        self.assertLess(wait, escalation)

    def test_acceptance_record_keeps_manual_evidence_separate_and_redacted(self):
        document = (HERE.parent / "docs/prompt-preparation-acceptance.md").read_text()
        for phrase in (
            "actual graph", "OpenCode", "redacted", "preparation", "interruptions",
            "completion", "without raw content", "private reasoning",
            "Disable and verify", "ordinary execution", "--manual-workspace",
            "--disable-manual-workspace", "--report-manual-workspace",
            "pause-preparation", "check.sh", "ordinary-check.sh",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, document)

    def test_prompt_preparation_paths_select_cli_regressions(self):
        sys.path.insert(0, str(HERE))
        from tooling_changes import affects_cli
        for path in (
            "gateway/opencode/plugins/prompt-preparation/index.ts",
            "gateway/opencode/plugins/prompt-preparation/index.test.ts",
            "gateway/opencode/test_question_integration.py",
            "gateway/opencode/test_prompt_preparation_feedback.py",
            "gateway/opencode/test_prompt_preparation_integration.py",
            "gateway/prompt_preparation_cli.py",
            "gateway/prompt_preparation_fixture.py",
            "gateway/test_prompt_preparation.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))


if __name__ == "__main__":
    unittest.main()
