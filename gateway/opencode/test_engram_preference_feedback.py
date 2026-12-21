"""Exercise durable review labels using a temporary Engram policy database."""

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parent / "plugins" / "engram-memory" / "memory.py"
spec = importlib.util.spec_from_file_location("engram_policy", SCRIPT)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


class PreferenceFeedbackTests(unittest.TestCase):
    def setUp(self):
        # Unit tests model offline recall unless they supply explicit semantic answers.
        classifier = patch.object(policy, "strands", return_value={})
        classifier.start()
        self.addCleanup(classifier.stop)
        temp = tempfile.TemporaryDirectory(prefix="engram-feedback-test-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "project"
        self.root.mkdir()
        self.directory = self.home / ".engram" / "opencode-policy"
        self.candidate = {
            "kind": "preference",
            "category": "testing",
            "topic": "testing/unit-command",
            "text": "Use a local fixture for repeatable tests.",
            "evidence": "The user chose this as a standing testing rule.",
            "source": "",
        }

    def open_memory(self):
        memory = policy.Memory(self.root, self.directory)
        self.addCleanup(memory.db.close)
        return memory

    def submit(self, memory, review, candidate=None):
        candidate = candidate or self.candidate
        plan = memory.prepare(candidate, "preference")
        return memory.commit(candidate, "ses_fixture", "preference", plan, review)

    def test_approval_is_bound_to_the_exact_proposal(self):
        memory = self.open_memory()
        plan = memory.prepare(self.candidate, "preference")
        for field, value in (("text", "Use a remote service."), ("evidence", "New evidence"),
                             ("category", "workflow"), ("scope", "global"), ("topic", "testing/other")):
            with self.subTest(field=field), patch.object(memory, "engram") as save:
                with self.assertRaisesRegex(ValueError, "changed during review"):
                    memory.commit({**self.candidate, field: value}, "ses", "preference", plan, "approve")
                save.assert_not_called()
        self.assertEqual(memory.db.execute("SELECT count(*) FROM preference_feedback").fetchone()[0], 0)
        self.assertEqual(memory.preferences(), [])

    def test_explicit_deferral_records_label_without_saving(self):
        memory = self.open_memory()
        with patch.object(memory, "engram") as save:
            self.assertEqual(self.submit(memory, "defer"), {"action": "deferred"})
        save.assert_not_called()
        self.assertEqual(memory.recall("local fixture"), [])
        row = memory.db.execute("SELECT review, review_type, model_choice FROM preference_feedback").fetchone()
        self.assertEqual(tuple(row), ("defer", "review", "preference"))

    def test_global_and_project_preferences_are_scoped(self):
        memory = self.open_memory()
        other_root = self.home / "other"
        other_root.mkdir()
        other = policy.Memory(other_root, self.directory)
        self.addCleanup(other.db.close)
        global_candidate = {**self.candidate, "scope": "global", "topic": "testing/global"}
        with patch.object(memory, "engram"), patch.object(policy, "relationship", return_value="unrelated"):
            self.submit(memory, "approve", global_candidate)
            self.submit(memory, "approve")
        self.assertEqual([row["scope"] for row in memory.recall("fixture")], ["project", "global"])
        self.assertEqual([row["scope"] for row in other.recall("fixture")], ["global"])

    def test_preferences_survive_reopening_with_project_isolation(self):
        memory = self.open_memory()
        global_rule = {**self.candidate, "scope": "global", "topic": "testing/global"}
        with patch.object(memory, "engram"), patch.object(policy, "relationship", return_value="unrelated"):
            self.submit(memory, "approve", global_rule)
            self.submit(memory, "approve")
        memory.db.close()
        # A fresh interpreter opens only the temporary policy store; no classifier service is used.
        code = """import importlib.util, json, sys
from pathlib import Path
from unittest.mock import patch
spec = importlib.util.spec_from_file_location('policy', sys.argv[1])
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)
with patch.object(policy, 'strands', return_value={}):
    db = policy.Memory(Path(sys.argv[2]), Path(sys.argv[3]))
    print(json.dumps(db.recall('fixture')))
    db.db.close()
"""
        other_root = self.home / "other-after-restart"
        other_root.mkdir()
        def recalled(root):
            result = subprocess.run([sys.executable, "-B", "-c", code, str(SCRIPT), str(root),
                                     str(self.directory)], check=True, capture_output=True, text=True)
            return json.loads(result.stdout)
        self.assertEqual([row["scope"] for row in recalled(self.root)], ["project", "global"])
        self.assertEqual([row["scope"] for row in recalled(other_root)], ["global"])

    def test_uncertain_relationship_preserves_existing_memory(self):
        memory = self.open_memory()
        with patch.object(memory, "engram"), patch.object(policy, "relationship", return_value="uncertain"):
            self.submit(memory, "approve")
            candidate = {**self.candidate, "topic": "testing/another", "text": "Avoid shared fixtures."}
            self.assertEqual(memory.prepare(candidate, "preference")["action"], "skip")
        self.assertEqual(memory.recall("fixture")[0]["text"], self.candidate["text"])

    def test_dismissal_timeout_or_missing_selection_never_records_label(self):
        memory = self.open_memory()
        with patch.object(memory, "engram") as save:
            for review in ("cancelled", "timed_out", None):
                self.assertEqual(self.submit(memory, review), {"action": "cancelled"})
        save.assert_not_called()
        self.assertEqual(memory.db.execute("SELECT count(*) FROM preference_feedback").fetchone()[0], 0)

    def test_deferring_replacement_preserves_current_preference_and_records_intent(self):
        memory = self.open_memory()
        with patch.object(memory, "engram") as save, patch.object(policy, "relationship", return_value="contradiction"):
            self.assertEqual(self.submit(memory, "approve")["action"], "saved")
            replacement = {**self.candidate, "text": "Use a shared fixture for repeatable tests."}
            self.assertEqual(self.submit(memory, "defer", replacement)["action"], "deferred")
        save.assert_called_once()
        self.assertEqual(memory.recall("fixture")[0]["text"], self.candidate["text"])
        labels = memory.db.execute("SELECT review, review_type FROM preference_feedback ORDER BY id")
        self.assertEqual([tuple(row) for row in labels], [("approve", "review"), ("defer", "conflict_defer")])

    def test_paraphrase_is_detected_during_review_and_recalled_semantically(self):
        memory = self.open_memory()
        with patch.object(memory, "engram") as save:
            self.assertEqual(self.submit(memory, "approve")["action"], "saved")
            paraphrase = {**self.candidate, "topic": "review/stability", "category": "review",
                          "text": "Keep test inputs on the machine so runs are reproducible."}
            with patch.object(policy, "relationship", return_value="duplicate") as compare:
                self.assertEqual(memory.prepare(paraphrase, "preference"), {"action": "duplicate"})
                compare.assert_called_once_with(paraphrase["text"], self.candidate["text"])
        save.assert_called_once()
        with patch.object(policy, "strands", return_value={"0": "related"}) as rank:
            self.assertEqual(memory.recall("reproducibility")[0]["text"], self.candidate["text"])
        self.assertEqual(rank.call_args.args[0], "reproducibility")

    def test_opposite_preferences_can_be_kept_or_replaced_across_topics(self):
        memory = self.open_memory()
        replacement = {**self.candidate, "topic": "testing/shared", "text": "Use a shared fixture."}
        with patch.object(memory, "engram") as save, patch.object(policy, "relationship", return_value="contradiction"):
            self.submit(memory, "approve")
            plan = memory.prepare(replacement, "preference")
            self.assertEqual(plan["options"], ["keep", "replace", "defer"])
            self.assertEqual(plan["related"][0]["text"], self.candidate["text"])
            self.assertEqual(self.submit(memory, "keep", replacement), {"action": "kept"})
            self.assertEqual(self.submit(memory, None, replacement), {"action": "cancelled"})
            self.assertEqual(memory.recall("fixture")[0]["text"], self.candidate["text"])
            self.assertEqual(self.submit(memory, "replace", replacement)["action"], "saved")
        self.assertEqual(save.call_count, 2)
        self.assertEqual([row["text"] for row in memory.recall("fixture")], [replacement["text"]])
        self.assertEqual(memory.db.execute("SELECT count(*) FROM notes").fetchone()[0], 2)

    def test_recall_falls_back_when_the_classifier_is_unavailable(self):
        memory = self.open_memory()
        with patch.object(memory, "engram"):
            self.submit(memory, "approve")
        self.assertEqual([row["text"] for row in memory.recall("unmatched")], [self.candidate["text"]])
        with patch.object(policy, "strands", return_value={"0": "unrelated"}):
            self.assertEqual(memory.recall("unmatched"), [])

    def test_narrowing_keeps_the_global_default_and_applies_in_this_project(self):
        memory = self.open_memory()
        global_rule = {**self.candidate, "scope": "global"}
        exception = {**global_rule, "topic": "testing/integration", "text": "Share integration fixtures."}
        with patch.object(memory, "engram"), patch.object(policy, "relationship", return_value="exception"):
            self.submit(memory, "approve", global_rule)
            plan = memory.prepare(exception, "preference")
            self.assertIn("narrow", plan["options"])
            self.assertEqual(self.submit(memory, "narrow", exception)["action"], "saved")
        self.assertEqual([row["scope"] for row in memory.recall("fixture")], ["project", "global"])
        other_root = self.home / "other"
        other_root.mkdir()
        other = policy.Memory(other_root, self.directory)
        self.addCleanup(other.db.close)
        self.assertEqual([row["text"] for row in other.recall("fixture")], [global_rule["text"]])
        instructions = SCRIPT.with_name("instructions.md").read_text()
        self.assertIn("latest explicit user instruction takes precedence over project preferences, "
                      "which take precedence over global preferences", instructions)

    def test_narrower_rule_can_coexist_in_the_same_scope(self):
        memory = self.open_memory()
        exception = {**self.candidate, "topic": "testing/integration", "text": "Share integration fixtures."}
        with patch.object(memory, "engram"), patch.object(policy, "relationship", return_value="exception"):
            self.submit(memory, "approve")
            self.assertEqual(self.submit(memory, "narrow", exception)["action"], "saved")
        with patch.object(policy, "strands", return_value={"0": "related", "1": "related"}):
            self.assertEqual({row["text"] for row in memory.recall("fixture")},
                             {self.candidate["text"], exception["text"]})

    def test_review_is_invalidated_when_another_session_saves_a_rule(self):
        memory = self.open_memory()
        plan = memory.prepare(self.candidate, "preference")
        concurrent = self.open_memory()
        with patch.object(concurrent, "engram"):
            self.submit(concurrent, "approve", {**self.candidate, "topic": "testing/other"})
        with patch.object(memory, "engram") as save:
            with self.assertRaisesRegex(ValueError, "changed during review"):
                memory.commit(self.candidate, "session", "preference", plan, "approve")
        save.assert_not_called()

    def test_secret_is_rejected_before_screening(self):
        candidate = {**self.candidate, "evidence": "api_key: example-secret-value"}
        with patch.object(policy, "Memory", return_value=self.open_memory()), patch.object(policy, "strands") as classify:
            with self.assertRaisesRegex(ValueError, "Possible credential"):
                policy.run({"root": str(self.root), "operation": "prepare", "candidate": candidate})
        classify.assert_not_called()

    def test_combined_export_works_before_any_preferences_are_saved(self):
        decision_path = SCRIPT.with_name("decision_feedback.py")
        decision_spec = importlib.util.spec_from_file_location("engram_decision_feedback", decision_path)
        decisions = importlib.util.module_from_spec(decision_spec)
        decision_spec.loader.exec_module(decisions)
        payload = {
            "root": str(self.root), "kind": "tool", "task": "d679d09b-9b32-4a31-8309-6cfe8fd2abf6",
            "task_class": "testing", "choice": "read", "outcome": "succeeded", "operation": "prepare",
        }
        prepared = decisions.run(payload, self.directory)
        result = decisions.run({**payload, "operation": "commit", "receipt": prepared["receipt"],
                                "review": "approve"}, self.directory)
        self.assertEqual(result["status"], "recorded")
        destination = self.home / "combined.jsonl"
        subprocess.run([sys.executable, "-B", str(SCRIPT), "export-feedback", str(destination)],
                       env={**os.environ, "HOME": str(self.home)}, check=True, capture_output=True)
        rows = [json.loads(line) for line in destination.read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision_task"], "tool_review")
        self.assertEqual(rows[0]["review"], "approve")
        self.assertNotIn("task", rows[0])
        self.assertFalse((self.directory / "policy.sqlite3").exists())

    def test_legacy_db_is_migrated_without_rewriting_ids_or_timestamps(self):
        self.directory.mkdir(parents=True)
        legacy = sqlite3.connect(self.directory / "policy.sqlite3")
        legacy.execute(policy.FEEDBACK_SCHEMA.replace(", 'defer'", ""))
        legacy.execute(
            "INSERT INTO preference_feedback(id, project, category, proposal, context, review, "
            "review_type, model_choice, recorded) VALUES(?,?,?,?,?,?,?,?,?)",
            (42, "project-hash", "testing", "old proposal", "old context", "reject",
             "review", "preference", "2025-01-02 03:04:05"),
        )
        legacy.commit()
        legacy.close()

        memory = self.open_memory()
        self.submit(memory, "defer")
        self.assertEqual(
            tuple(memory.db.execute("SELECT id, review, recorded FROM preference_feedback ORDER BY id").fetchone()),
            (42, "reject", "2025-01-02 03:04:05"),
        )
        self.open_memory()

        destination = self.home / "preferences.jsonl"
        env = {**os.environ, "HOME": str(self.home)}
        command = [sys.executable, "-B", str(SCRIPT), "export-feedback", str(destination)]
        subprocess.run(command, env=env, check=True, capture_output=True, text=True)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        rows = [json.loads(line) for line in destination.read_text().splitlines()]
        self.assertEqual([(row["review"], row["schema_version"]) for row in rows], [("reject", 1), ("defer", 2)])
        before = destination.read_bytes()
        self.assertNotEqual(subprocess.run(command, env=env, capture_output=True).returncode, 0)
        self.assertEqual(destination.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
