"""Regressions for the disposable local-index fixture and comparison policy."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

try:
    from .index_comparison import (
        CREDENTIAL_FILE,
        FAKE_CREDENTIAL_MARKER,
        FAKE_CREDENTIAL_VALUE,
        GENERATED_IGNORED_MARKER,
        IGNORED_GENERATED_FILE,
        IGNORED_LOG_FILE,
        IGNORED_LOG_MARKER,
        OBSOLETE_FILE,
        OBSOLETE_MARKER,
        QUESTIONS,
        RATES_CHANGED,
        RATES_CHANGED_MARKER,
        RATES_ORIGINAL_MARKER,
        WORKTREE_A_MARKER,
        WORKTREE_B_MARKER,
        CandidateIndex,
        IndexStore,
        build_inventory,
        decide_from_report,
        evaluate_threshold,
        exercise_index_controls,
        find_symbol_tool,
        measure_candidate_index,
        symbol_tool_arguments,
        write_project,
    )
    from .tooling_changes import affects_cli
except ImportError:
    from index_comparison import (
        CREDENTIAL_FILE,
        FAKE_CREDENTIAL_MARKER,
        FAKE_CREDENTIAL_VALUE,
        GENERATED_IGNORED_MARKER,
        IGNORED_GENERATED_FILE,
        IGNORED_LOG_FILE,
        IGNORED_LOG_MARKER,
        OBSOLETE_FILE,
        OBSOLETE_MARKER,
        QUESTIONS,
        RATES_CHANGED,
        RATES_CHANGED_MARKER,
        RATES_ORIGINAL_MARKER,
        WORKTREE_A_MARKER,
        WORKTREE_B_MARKER,
        CandidateIndex,
        IndexStore,
        build_inventory,
        decide_from_report,
        evaluate_threshold,
        exercise_index_controls,
        find_symbol_tool,
        measure_candidate_index,
        symbol_tool_arguments,
        write_project,
    )
    from tooling_changes import affects_cli


class IndexFixtureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="index-unit-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_tooling_registers_index_comparison_paths(self):
        for path in (
            "gateway/index_comparison.py",
            "gateway/test_index_comparison.py",
            "gateway/opencode/test_index_comparison_integration.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))
        self.assertFalse(affects_cli("docs/index_comparison.md"))

    def test_ignore_list_and_fake_credentials_are_excluded(self):
        project = self.root / "project"
        write_project(project)
        index = CandidateIndex(project)
        self.assertNotIn(IGNORED_GENERATED_FILE, index.documents)
        self.assertNotIn(IGNORED_LOG_FILE, index.documents)
        self.assertNotIn(CREDENTIAL_FILE, index.documents)
        self.assertEqual(index.query([GENERATED_IGNORED_MARKER]), [])
        self.assertEqual(index.query([IGNORED_LOG_MARKER]), [])
        self.assertEqual(index.query(["fake_credential_marker"]), [])
        serialized = json.dumps(index.documents, sort_keys=True)
        self.assertNotIn(FAKE_CREDENTIAL_VALUE, serialized)
        self.assertNotIn(FAKE_CREDENTIAL_MARKER, serialized)
        self.assertIn("src/orders/pricing.py", index.documents)

    def test_changed_and_deleted_content_invalidates(self):
        project = self.root / "project"
        write_project(project)
        index = CandidateIndex(project)
        rates = project / "src/tax/rates.py"
        old_stat = rates.stat()
        rates.write_text(RATES_CHANGED, encoding="utf-8")
        os.utime(rates, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        changed = index.refresh()
        self.assertGreaterEqual(changed["changed"], 1)
        self.assertEqual(index.query([RATES_ORIGINAL_MARKER]), [])
        self.assertTrue(index.query([RATES_CHANGED_MARKER]))
        (project / OBSOLETE_FILE).unlink()
        deleted = index.refresh()
        self.assertGreaterEqual(deleted["removed"], 1)
        self.assertNotIn(OBSOLETE_FILE, index.documents)
        self.assertEqual(index.query([OBSOLETE_MARKER]), [])

    def test_worktree_indexes_stay_separate(self):
        first = self.root / "first"
        second = self.root / "second"
        write_project(first, WORKTREE_A_MARKER)
        write_project(second, WORKTREE_B_MARKER)
        store = IndexStore()
        first_index = store.index_for(first)
        second_index = store.index_for(second)
        first_hits = store.query(first, [WORKTREE_A_MARKER])
        second_hits = store.query(second, [WORKTREE_B_MARKER])
        self.assertTrue(first_hits and all(WORKTREE_A_MARKER in hit["snippet"] for hit in first_hits))
        self.assertTrue(second_hits and all(WORKTREE_B_MARKER in hit["snippet"] for hit in second_hits))
        self.assertEqual(store.query(first, [WORKTREE_B_MARKER]), [])
        self.assertEqual(store.query(second, [WORKTREE_A_MARKER]), [])
        self.assertNotEqual(
            first_index.documents["src/orders/pricing.py"]["sha256"],
            second_index.documents["src/orders/pricing.py"]["sha256"],
        )
        self.assertEqual(len(store.roots), 2)

    def test_candidate_query_returns_cross_module_fixture_files(self):
        project = self.root / "project"
        write_project(project)
        index = CandidateIndex(project)
        for question in QUESTIONS:
            with self.subTest(question=question.id):
                retrieved = {hit["path"] for hit in index.query(question.search_terms)}
                self.assertTrue(set(question.relevant_files) <= retrieved, retrieved)
                self.assertNotIn(IGNORED_GENERATED_FILE, retrieved)
                self.assertNotIn(CREDENTIAL_FILE, retrieved)

    def test_repeatable_isolated_candidate_comparison(self):
        first = self.root / "first"
        second = self.root / "second"
        write_project(first)
        write_project(second)
        first_report = measure_candidate_index(first, QUESTIONS)
        second_report = measure_candidate_index(second, QUESTIONS)
        self.assertEqual(first_report["stats"], second_report["stats"])
        self.assertEqual(len(first_report["results"]), len(QUESTIONS))
        for left, right in zip(first_report["results"], second_report["results"]):
            self.assertEqual(left["question_id"], right["question_id"])
            self.assertEqual(left["retrieved_files"], right["retrieved_files"])
            self.assertEqual(left["relevant_files_recalled"], right["relevant_files_recalled"])
            self.assertEqual(left["retrieval_context_bytes"], right["retrieval_context_bytes"])
            self.assertEqual(left["relevant_file_recall"], 1.0)
            self.assertNotIn(IGNORED_GENERATED_FILE, left["retrieved_files"])
            self.assertNotIn(CREDENTIAL_FILE, left["retrieved_files"])

    def test_threshold_requires_recall_context_and_time(self):
        passing = {
            "question_id": "q1",
            "baseline_recall": 1.0,
            "candidate_recall": 1.0,
            "baseline_context_bytes": 1000,
            "candidate_context_bytes": 700,
            "baseline_elapsed_ms": 100,
            "candidate_cold_elapsed_ms": 70,
        }
        result = evaluate_threshold([passing])
        self.assertTrue(result["met"])
        self.assertEqual(result["status"], "met")
        for field, value in (
            ("candidate_recall", 0.75),
            ("candidate_context_bytes", 900),
            ("candidate_cold_elapsed_ms", 95),
        ):
            missed = evaluate_threshold([dict(passing, **{field: value})])
            self.assertFalse(missed["met"], field)
            self.assertEqual(missed["status"], "missed", field)
        unverified = evaluate_threshold([dict(passing, baseline_elapsed_ms=None)])
        self.assertFalse(unverified["met"])
        self.assertEqual(unverified["status"], "unverified")

    def test_missing_lsp_baseline_retains_native_workflow(self):
        inventory = {
            "baseline_text_search_tool": "grep",
            "lsp_baseline": {"verified": False},
        }
        threshold = {"met": True, "status": "met"}
        decision = decide_from_report(inventory, threshold, True)
        self.assertFalse(decision["warrants_index"])
        self.assertEqual(decision["decision"], "unverified_retain_native")
        self.assertIn("lsp_baseline_not_verified", decision["blockers"])
        self.assertEqual(decision["activation"], "none")
        passed = decide_from_report(
            {
                "baseline_text_search_tool": "grep",
                "lsp_baseline": {"verified": True},
            },
            threshold,
            True,
        )
        self.assertTrue(passed["warrants_index"])
        self.assertEqual(passed["decision"], "warrants_disposable_index_followup")
        missed = decide_from_report(
            {
                "baseline_text_search_tool": "grep",
                "lsp_baseline": {"verified": True},
            },
            {"met": False, "status": "missed"},
            True,
        )
        self.assertFalse(missed["warrants_index"])
        self.assertEqual(missed["decision"], "retain_native_workflow")

    def test_inventory_verifies_local_lsp_only_when_exercised(self):
        definitions = [
            {"name": "grep", "description": "Search files", "parameters": {}},
            {"name": "read", "description": "Read a file", "parameters": {}},
            {"name": "glob", "description": "Find files", "parameters": {}},
            {"name": "lsp_status", "description": "LSP status", "parameters": {}},
            {"name": "lsp_definition", "description": "LSP definition", "parameters": {
                "properties": {"path": {}, "line": {}, "character": {}},
                "required": ["path", "line", "character"],
            }},
            {"name": "lsp_references", "description": "LSP references", "parameters": {}},
        ]
        exercised = {
            "question_id": "q1",
            "search_tool": "grep",
            "text_search_established": True,
            "session_ok": True,
            "lsp_exercised": True,
        }
        inventory = build_inventory(
            [definitions],
            [exercised],
            configured_lsp_servers=["lsp: deterministic fixture Python server"],
        )
        self.assertEqual(inventory["baseline_text_search_tool"], "grep")
        self.assertTrue(inventory["baseline_text_search_established"])
        self.assertTrue(inventory["lsp_baseline"]["verified"])
        self.assertEqual(
            inventory["lsp_baseline"]["reason"],
            "local_lsp_fixture_exercised",
        )
        self.assertIn("lsp_definition", inventory["symbol_navigation_tools"])
        unexercised = build_inventory(
            [definitions], [dict(exercised, lsp_exercised=False)]
        )
        self.assertFalse(unexercised["lsp_baseline"]["verified"])
        self.assertEqual(
            unexercised["lsp_baseline"]["reason"],
            "symbol_or_lsp_tool_observed_but_local_lsp_not_exercised",
        )
        missing = build_inventory([definitions[:3]], [dict(exercised, lsp_exercised=False)])
        self.assertFalse(missing["lsp_baseline"]["verified"])
        self.assertEqual(
            missing["lsp_baseline"]["reason"],
            "no_symbol_or_lsp_tool_observed",
        )

    def test_symbol_tool_lookup_handles_named_and_prefixed_tools(self):
        definitions = [
            {"name": "lsp_definition", "description": "", "parameters": {"properties": {
                "path": {}, "line": {}, "character": {},
            }, "required": ["path", "line", "character"]}},
            {"name": "mcp_special_definition", "description": "LSP definition", "parameters": {}},
        ]
        found = find_symbol_tool(definitions, "definition")
        self.assertEqual(found["name"], "lsp_definition")
        self.assertEqual(
            symbol_tool_arguments(found, {"path": "a.py", "line": 1, "character": 2}),
            {"path": "a.py", "line": 1, "character": 2},
        )
        self.assertIsNone(
            symbol_tool_arguments(found, {"path": "a.py", "line": 1})
        )
        self.assertIsNone(find_symbol_tool(definitions[:1], "references"))

    def test_fixture_controls_exercise_denial_and_recovery(self):
        project = self.root / "project"
        linked = self.root / "linked"
        write_project(project, WORKTREE_A_MARKER)
        write_project(linked, WORKTREE_B_MARKER)
        controls = exercise_index_controls(project, linked, self.root / "scratch")
        self.assertTrue(controls["all_passed"])
        self.assertTrue(controls["checks"]["fake_credentials_excluded"])
        self.assertTrue(controls["checks"]["changed_content_invalidated"])
        self.assertTrue(controls["checks"]["deleted_content_invalidated"])

    def test_direct_probe_imports_sibling_context_session(self):
        script = HERE / "opencode/test_index_comparison_integration.py"
        direct = """
import importlib.util
import json
from pathlib import Path
import sys

script = Path(sys.argv[1])
# Direct script execution adds GATEWAY ahead of this directory, so the
# gateway/test_context_session.py unit test shadows the sibling helper.
sys.path[:0] = [str(script.parent.parent), str(script.parent)]
spec = importlib.util.spec_from_file_location("direct_index_probe", script)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
turn = module.turn_result([
    {"type": "text", "part": {"text": "done"}, "sessionID": "ses_fixture"},
    {"type": "step_finish", "part": {"tokens": {"input": 7, "output": 2}}},
], 0, 1.5)
print(json.dumps({
    "helper_file": module.text.__globals__.get("__file__"),
    "text": module.text({"content": [{"type": "text", "text": "ok"}]}),
    "sessions": turn["sessions"],
    "turn_text": turn["text"],
    "usage": turn["usage"],
    "exit": turn["exit"],
}))
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", direct, str(script)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        helper = Path(report["helper_file"]).resolve()
        self.assertEqual(helper, HERE / "opencode/test_context_session.py")
        self.assertNotEqual(helper, HERE / "test_context_session.py")
        self.assertEqual(report["text"], "ok")
        self.assertEqual(report["sessions"], ["ses_fixture"])
        self.assertEqual(report["turn_text"], "done")
        self.assertEqual(report["usage"], [{"input": 7, "output": 2}])
        self.assertEqual(report["exit"], 0)


if __name__ == "__main__":
    unittest.main()
