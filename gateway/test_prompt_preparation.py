"""Offline checks for the isolated prompt-preparation candidate integration."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "prompt_preparation_fixture.py"
PLUGIN_TEST = HERE / "opencode/plugins/prompt-preparation/index.test.ts"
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

    def test_cli_fixture_is_runnable_and_documented(self):
        script = HERE / "prompt_preparation_cli.py"
        done = subprocess.run(
            [str(Path(sys.executable).resolve()), str(script), "--help"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Observable OpenCode CLI fixture", done.stdout)

    def test_acceptance_record_keeps_manual_evidence_separate_and_redacted(self):
        document = (HERE.parent / "docs/prompt-preparation-acceptance.md").read_text()
        for phrase in (
            "actual graph", "OpenCode", "redacted", "preparation", "interruptions",
            "completion", "without raw content", "private reasoning",
            "Disable and verify", "ordinary execution",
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
            "gateway/prompt_preparation_cli.py",
            "gateway/prompt_preparation_fixture.py",
            "gateway/test_prompt_preparation.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))


if __name__ == "__main__":
    unittest.main()
