"""Synthetic regressions for the read-only terminal/Desktop parity checker."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import desktop_parity
from desktop_parity import (
    CAPABILITIES,
    COORDINATION_ISSUES,
    EvidenceError,
    check_evidence,
    fixture_document,
    inventory,
    load_evidence,
)

SCRIPT = Path(__file__).with_name("desktop_parity.py")


def live_document():
    document = fixture_document()
    document["source"] = "live"
    for record in document["observations"]:
        record["observed"] = "Redacted synthetic observation of the expected result."
        record["evidence"] = ["redacted-synthetic-evidence-" + record["capability"]]
    return document


def observations(document, *, capability=None, client=None):
    result = []
    for record in document["observations"]:
        if capability is not None and record["capability"] != capability:
            continue
        if client is not None and record["client"] != client:
            continue
        result.append(record)
    return result


def gap_codes(report):
    return {(gap["capability"], gap["client"], gap["code"]) for gap in report["gaps"]}


class ParityInventoryTest(unittest.TestCase):
    def test_inventory_is_versioned_complete_and_coordinated(self):
        first = inventory()
        second = inventory()
        self.assertEqual(first, second)
        self.assertEqual(first["schema_version"], 1)
        self.assertEqual(first["inventory_version"], 1)
        ids = [row["id"] for row in first["capabilities"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(ids), len(CAPABILITIES))
        self.assertTrue({"command", "plugin", "skill", "mcp", "workflow", "security"} <= set(first["categories"]))
        plugin_ids = {row["id"] for row in first["capabilities"] if row["category"] == "plugin"}
        self.assertTrue(
            {
                "plugin.local-routing",
                "plugin.engram-memory",
                "plugin.engram-decision-review",
                "plugin.prompt-preparation",
                "plugin.local-skill-router",
                "plugin.tracker-reconciliation",
                "plugin.dcp-compaction",
            }
            <= plugin_ids
        )
        issues = {row["source_issue"] for row in first["capabilities"]}
        self.assertTrue({185, 422, 427, 435} <= issues)
        for row in first["capabilities"]:
            self.assertIsInstance(row["source_issue"], int)
            self.assertTrue(row["gap_owner"].strip())
            self.assertTrue(row["expected"].strip())
            self.assertTrue(row["steps"]["terminal"])
            self.assertTrue(row["steps"]["desktop"])
            self.assertNotEqual(row["steps"]["terminal"], row["steps"]["desktop"])
        coordination = {item["issue"]: item for item in first["coordination_issues"]}
        self.assertEqual(tuple(coordination), COORDINATION_ISSUES)
        for issue in (185, 422):
            self.assertEqual(coordination[issue]["mode"], "evidence_only")
            self.assertTrue(coordination[issue]["capabilities"])

    def test_inventory_mutation_does_not_affect_future_calls(self):
        first = inventory()
        first["capabilities"][0]["steps"]["terminal"].append("mutated")
        self.assertNotIn("mutated", inventory()["capabilities"][0]["steps"]["terminal"])


class ParityEvidenceTest(unittest.TestCase):
    def test_fixture_passes_structural_validation_without_claiming_live_parity(self):
        report = check_evidence(fixture_document(), fixture=True)
        self.assertEqual(report["status"], "passed", report["gaps"])
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["scope"], "fixture_validation")
        self.assertFalse(report["parity_established"])
        self.assertIn("real_desktop_gui", report["not_established"])
        self.assertTrue(all(row["terminal"] == "passed" and row["desktop"] == "passed"
                            for row in report["capabilities"]))
        self.assertEqual(report["coordination"]["185"]["status"], "passed")
        self.assertEqual(report["coordination"]["422"]["status"], "passed")

    def test_fixture_document_cannot_pass_as_live_evidence(self):
        report = check_evidence(fixture_document())
        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["parity_established"])
        self.assertIn(("fixture_evidence_not_live",), {
            (gap["code"],) for gap in report["gaps"]
        })
        self.assertEqual(report["coordination"]["185"]["status"], "failed")
        self.assertEqual(report["coordination"]["422"]["status"], "failed")

    def test_live_evidence_passes_only_with_both_independent_clients(self):
        report = check_evidence(live_document())
        self.assertEqual(report["status"], "passed", report["gaps"])
        self.assertEqual(report["gaps"], [])
        self.assertTrue(report["parity_established"])
        self.assertEqual(report["scope"], "submitted_evidence")
        self.assertEqual(report["coordination"]["185"]["status"], "passed")
        self.assertEqual(report["coordination"]["422"]["status"], "passed")
        self.assertEqual(len(report["capabilities"]), len(CAPABILITIES))

    def test_missing_gui_evidence_and_desktop_only_patterns_fail(self):
        cases = [
            ("evidence_kind", "cli_workaround", "missing_gui_evidence"),
            ("evidence_kind", "terminal_only", "missing_gui_evidence"),
            ("evidence_kind", "simulated_desktop_request", "missing_gui_evidence"),
            ("evidence_kind", "shared_backend_response", "missing_gui_evidence"),
            ("evidence_kind", "fixture", "missing_gui_evidence"),
            ("launch_path", "shell", "desktop_not_gui_launched"),
            ("launch_path", "terminal", "desktop_not_gui_launched"),
            ("shell_bootstrap", True, "desktop_shell_bootstrap"),
            ("gui_observed", False, "missing_gui_evidence"),
            ("app_window_observed", False, "missing_gui_evidence"),
        ]
        for field, value, code in cases:
            with self.subTest(field=field, value=value):
                document = live_document()
                record = observations(document, client="desktop")[0]
                record[field] = value
                report = check_evidence(document)
                self.assertEqual(report["status"], "failed")
                self.assertFalse(report["parity_established"])
                self.assertIn((record["capability"], "desktop", code), gap_codes(report))
                self.assertTrue(report["recovery"])

        for field in ("gui_observed", "shell_bootstrap", "app_window_observed"):
            with self.subTest(missing=field):
                document = live_document()
                record = observations(document, client="desktop")[0]
                del record[field]
                report = check_evidence(document)
                self.assertEqual(report["status"], "failed")
                self.assertIn((record["capability"], "desktop", "missing_gui_evidence"), gap_codes(report))

        document = live_document()
        record = observations(document, capability="installation.desktop-launch", client="desktop")[0]
        document["observations"].remove(record)
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn(
            ("installation.desktop-launch", "desktop", "missing_client_evidence"),
            gap_codes(report),
        )
        self.assertFalse(report["parity_established"])
        self.assertEqual(report["coordination"]["422"]["status"], "failed")

    def test_terminal_evidence_cannot_be_cli_workaround_or_wrong_launch(self):
        for field, value in (
            ("evidence_kind", "cli_workaround"),
            ("evidence_kind", "real_desktop_gui"),
            ("launch_path", "shell"),
        ):
            with self.subTest(field=field, value=value):
                document = live_document()
                record = observations(document, client="terminal")[0]
                record[field] = value
                report = check_evidence(document)
                self.assertEqual(report["status"], "failed")
                self.assertIn(
                    (record["capability"], "terminal", "terminal_evidence_invalid"),
                    gap_codes(report),
                )

    def test_version_release_profile_and_config_drift_fail_with_recovery(self):
        cases = [
            ("terminal", "versions", "cli", "9.9.9", "version_drift"),
            ("terminal", "versions", "stack", "opencode-stack@other", "version_drift"),
            ("terminal", "versions", "profile", "other-profile", "profile_mismatch"),
            ("desktop", "versions", "cli", "9.9.9", "version_drift"),
            ("desktop", "versions", "stack", "opencode-stack@other", "version_drift"),
            ("desktop", "versions", "app", "9.9.9", "version_drift"),
            ("desktop", "versions", "embedded_runtime", "9.9.9", "version_drift"),
            ("desktop", "versions", "profile", "other-profile", "profile_mismatch"),
        ]
        for client, field, name, value, code in cases:
            with self.subTest(client=client, name=name):
                document = live_document()
                record = observations(document, client=client)[0]
                record[field][name] = value
                report = check_evidence(document)
                self.assertEqual(report["status"], "failed")
                self.assertFalse(report["parity_established"])
                self.assertIn((record["capability"], client, code), gap_codes(report))
                self.assertGreaterEqual(len(report["recovery"]), 3)
                self.assertTrue(any("pinned release" in item for item in report["recovery"]))

        document = live_document()
        record = observations(document, capability="command.tui", client="desktop")[0]
        record["effective_config_digest"] = "b" * 64
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn(("command.tui", "desktop", "config_drift"), gap_codes(report))
        self.assertFalse(report["parity_established"])

    def test_failed_result_and_missing_expected_confirmation_do_not_pass(self):
        for field, value, code in (
            ("result", "failed", "not_passed"),
            ("result", "blocked", "not_passed"),
            ("result", "denied", "not_passed"),
            ("expected_met", False, "expected_not_met"),
        ):
            with self.subTest(field=field, value=value):
                document = live_document()
                record = observations(document, client="desktop")[0]
                record[field] = value
                report = check_evidence(document)
                self.assertEqual(report["status"], "failed")
                self.assertFalse(report["parity_established"])
                self.assertIn((record["capability"], "desktop", code), gap_codes(report))

    def test_duplicate_conflicting_unknown_and_mismatched_evidence_fail_closed(self):
        document = live_document()
        duplicate = deepcopy(observations(document, client="desktop")[0])
        document["observations"].append(duplicate)
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn(
            (duplicate["capability"], "desktop", "duplicate_evidence"),
            gap_codes(report),
        )

        document = live_document()
        conflicting = deepcopy(observations(document, client="desktop")[0])
        conflicting["observed"] = "Different conflicting observation."
        document["observations"].append(conflicting)
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn(
            (conflicting["capability"], "desktop", "conflicting_evidence"),
            gap_codes(report),
        )

        document = live_document()
        unknown = deepcopy(observations(document, client="desktop")[0])
        unknown["capability"] = "plugin.unknown"
        document["observations"].append(unknown)
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn(("<unknown>", "desktop", "unknown_capability"), gap_codes(report))
        self.assertNotIn("plugin.unknown", json.dumps(report))

        document = live_document()
        record = observations(document, client="desktop")[0]
        record["issue"] = 999999
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn((record["capability"], "desktop", "issue_mismatch"), gap_codes(report))

        document = live_document()
        record = observations(document, client="desktop")[0]
        record["evidence"] = []
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn((record["capability"], "desktop", "invalid_observation"), gap_codes(report))

        document = live_document()
        record = observations(document, client="desktop")[0]
        record["unexpected"] = "value"
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn((record["capability"], "desktop", "invalid_observation"), gap_codes(report))

    def test_evidence_requires_observed_ordinary_and_failure_outcomes(self):
        for client in ("terminal", "desktop"):
            with self.subTest(client=client, missing="cases"):
                document = live_document()
                record = observations(document, client=client)[0]
                del record["cases"]
                report = check_evidence(document)
                self.assertEqual(report["status"], "failed")
                self.assertIn(
                    (record["capability"], client, "missing_outcome_coverage"),
                    gap_codes(report),
                )

            with self.subTest(client=client, missing="failure"):
                document = live_document()
                record = observations(document, client=client)[0]
                record["cases"] = [record["cases"][0]]
                report = check_evidence(document)
                self.assertEqual(report["status"], "failed")
                self.assertIn(
                    (record["capability"], client, "missing_outcome_coverage"),
                    gap_codes(report),
                )

            with self.subTest(client=client, missing="success"):
                document = live_document()
                record = observations(document, client=client)[0]
                record["cases"] = [record["cases"][1]]
                report = check_evidence(document)
                self.assertEqual(report["status"], "failed")
                self.assertIn(
                    (record["capability"], client, "missing_outcome_coverage"),
                    gap_codes(report),
                )

    def test_outcome_mismatch_failed_case_and_bad_desktop_case_fail(self):
        document = live_document()
        record = observations(document, client="desktop")[0]
        record["cases"][1]["observed_outcome"] = "succeeded"
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn((record["capability"], "desktop", "outcome_mismatch"), gap_codes(report))

        document = live_document()
        record = observations(document, client="terminal")[0]
        record["cases"][1]["result"] = "failed"
        report = check_evidence(document)
        self.assertEqual(report["status"], "failed")
        self.assertIn((record["capability"], "terminal", "not_passed"), gap_codes(report))

        for field, value, code in (
            ("gui_observed", False, "missing_gui_evidence"),
            ("app_window_observed", False, "missing_gui_evidence"),
            ("shell_bootstrap", True, "desktop_shell_bootstrap"),
        ):
            with self.subTest(field=field):
                document = live_document()
                record = observations(document, client="desktop")[0]
                record["cases"][1][field] = value
                report = check_evidence(document)
                self.assertEqual(report["status"], "failed")
                self.assertIn((record["capability"], "desktop", code), gap_codes(report))

    def test_lifecycle_and_failure_cases_are_explicit_and_reported(self):
        report = check_evidence(live_document())
        rows = {row["id"]: row for row in report["capabilities"]}
        lifecycle = rows["installation.lifecycle"]
        for client in ("terminal_outcomes", "desktop_outcomes"):
            ids = [case["id"] for case in lifecycle[client]]
            self.assertEqual(
                ids,
                ["fresh-install", "adopt-customized", "update", "failed-upgrade", "rollback", "uninstall"],
            )
            outcomes = {case["id"]: case["observed_outcome"] for case in lifecycle[client]}
            self.assertEqual(outcomes["failed-upgrade"], "failed_safely")
            self.assertEqual(outcomes["rollback"], "recovered")
            self.assertEqual(outcomes["uninstall"], "preserved")
        self.assertIn("failed_safely", {case["observed_outcome"]
                                         for case in lifecycle["desktop_outcomes"]})
        self.assertTrue(all(
            row["terminal_outcomes"] and row["desktop_outcomes"]
            for row in report["capabilities"]
        ))

    def test_fixture_demonstrates_success_and_recovery_for_both_clients(self):
        document = fixture_document()
        report = check_evidence(document, fixture=True)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["scope"], "fixture_validation")

        handoff = {}
        for observation in document["observations"]:
            outcomes = {case["observed_outcome"] for case in observation["cases"]}
            self.assertIn("succeeded", outcomes)
            self.assertTrue(outcomes & set(desktop_parity.FAILURE_OUTCOMES))
            if observation["capability"] == "handoff.cross-client":
                handoff[observation["client"]] = observation["cases"]
        self.assertEqual(set(handoff), {"terminal", "desktop"})
        for client in ("terminal", "desktop"):
            self.assertEqual(
                [case["id"] for case in handoff[client]],
                ["ordinary-handoff", "terminal-to-desktop", "desktop-to-terminal", "after-restart"],
            )

        for client in ("terminal", "desktop"):
            with self.subTest(client=client, missing="success"):
                document = fixture_document()
                record = next(
                    item for item in document["observations"]
                    if item["capability"] == "handoff.cross-client" and item["client"] == client
                )
                record["cases"] = [
                    case for case in record["cases"] if case["observed_outcome"] != "succeeded"
                ]
                report = check_evidence(document, fixture=True)
                self.assertEqual(report["status"], "failed")
                self.assertIn(
                    ("handoff.cross-client", client, "missing_outcome_coverage"),
                    gap_codes(report),
                )

    def test_structural_errors_never_echo_input(self):
        with self.assertRaises(EvidenceError):
            load_evidence('{"secret":"SYNTHETIC_MARKER","secret":"again"}')
        with self.assertRaises(EvidenceError):
            load_evidence('{"value":NaN}')
        good = live_document()
        for mutate in (
            lambda doc: doc.update(schema_version=2),
            lambda doc: doc.update(inventory_version=2),
            lambda doc: doc.update(source="unknown"),
            lambda doc: doc.update(pinned_release=[]),
            lambda doc: doc.update(observations={}),
            lambda doc: doc.pop("pinned_release"),
            lambda doc: doc["pinned_release"].update(cli="latest"),
        ):
            document = deepcopy(good)
            mutate(document)
            with self.assertRaises(EvidenceError):
                check_evidence(document)


class ParityCliTest(unittest.TestCase):
    def test_check_inventory_repository_root_passes(self):
        root = SCRIPT.resolve().parents[1]
        report = desktop_parity.inventory_completeness(root)
        self.assertEqual(report["status"], "passed")

    def test_enabled_opt_in_plugin_fails_inventory_when_unmapped(self):
        from unittest import mock

        shipped = {
            "plugin_packages": [],
            "plugin_dirs": ["prompt-preparation"],
            "skills": [],
        }
        with mock.patch.object(
            desktop_parity, "repository_shipped_capabilities", return_value=shipped
        ), mock.patch.object(desktop_parity, "PLUGIN_CAPABILITIES", {}):
            report = desktop_parity.inventory_completeness(".")
        self.assertEqual(report["status"], "failed")
        self.assertTrue(
            any(gap["code"] == "uncovered_shipped_plugin" for gap in report["gaps"])
        )

    def test_inventory_compares_upstream_skill_assets_to_catalog(self):
        import json
        import tempfile
        from pathlib import Path

        listed = sorted(desktop_parity.SHIPPED_SKILL_IDS)[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            opencode = root / "gateway" / "opencode"
            (opencode / "plugins").mkdir(parents=True)
            upstream = opencode / "upstream-skills"
            (upstream / "unknown-new").mkdir(parents=True)
            (upstream / "unknown-new" / "SKILL.md").write_text(
                "content-must-not-appear", encoding="utf-8"
            )
            (opencode / "opencode.json").write_text(
                '{"plugins": []}', encoding="utf-8"
            )
            (upstream / "catalog.json").write_text(
                json.dumps([{"id": listed}]), encoding="utf-8"
            )
            report = desktop_parity.inventory_completeness(root)
        self.assertEqual(report["status"], "failed")
        messages = [gap["detail"] for gap in report["gaps"]]
        self.assertTrue(
            any("unknown-new (not in catalog)" in message for message in messages)
        )
        self.assertTrue(
            any(
                listed + " (missing from upstream-skills)" in message
                for message in messages
            )
        )
        self.assertFalse(any("content-must-not-appear" in m for m in messages))

    def test_symlinked_catalog_refuses_reads(self):
        marker = "SYMLINKED_CATALOG_MUST_NOT_BE_READ"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            opencode = root / "gateway" / "opencode"
            (opencode / "plugins").mkdir(parents=True)
            upstream = opencode / "upstream-skills"
            upstream.mkdir()
            (opencode / "opencode.json").write_text(
                '{"plugins": []}', encoding="utf-8"
            )
            target = root / "target-catalog.json"
            target.write_text(
                json.dumps([{"id": marker}]), encoding="utf-8"
            )
            (upstream / "catalog.json").symlink_to(target)
            shipped = desktop_parity.repository_shipped_capabilities(root)
            report = desktop_parity.inventory_completeness(root)
        self.assertIn("catalog.json", shipped["unsafe_skill_assets"])
        self.assertEqual(shipped["skills"], [])
        self.assertEqual(report["status"], "failed")
        messages = [gap["detail"] for gap in report["gaps"]]
        self.assertTrue(
            any("catalog.json (unsafe symlink)" in message for message in messages)
        )
        self.assertNotIn(marker, json.dumps(shipped))
        self.assertNotIn(marker, json.dumps(report))

    def test_unknown_external_plugin_fails_inventory(self):
        from unittest import mock

        shipped = {
            "plugin_packages": ["unknown-external-package"],
            "plugin_dirs": [],
            "skills": [],
        }
        with mock.patch.object(
            desktop_parity, "repository_shipped_capabilities", return_value=shipped
        ):
            report = desktop_parity.inventory_completeness(".")
        self.assertEqual(report["status"], "failed")
        self.assertTrue(
            any(gap["code"] == "uncovered_shipped_plugin" for gap in report["gaps"])
        )

    def run_cli(self, *args, payload=None):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *map(str, args)],
            input=payload,
            capture_output=True,
            timeout=10,
            check=False,
        )

    def test_cli_inventory_and_fixture_are_read_only(self):
        with tempfile.TemporaryDirectory() as folder:
            before = sorted(Path(folder).iterdir())
            result = self.run_cli("--inventory")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["inventory_version"], 1)
            result = self.run_cli("--fixture")
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "passed")
            self.assertFalse(report["parity_established"])
            self.assertEqual(sorted(Path(folder).iterdir()), before)

    def test_cli_pass_missing_gui_and_drift_exit_codes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "evidence.json"
            path.write_text(json.dumps(live_document()), encoding="utf-8")
            before_bytes = path.read_bytes()
            before_entries = sorted(item.name for item in Path(folder).iterdir())
            result = self.run_cli("--evidence", path)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "passed")
            self.assertTrue(report["parity_established"])
            self.assertEqual(path.read_bytes(), before_bytes)
            self.assertEqual(sorted(item.name for item in Path(folder).iterdir()), before_entries)

            document = live_document()
            del observations(document, capability="installation.desktop-launch", client="desktop")[0]["gui_observed"]
            path.write_text(json.dumps(document), encoding="utf-8")
            result = self.run_cli("--evidence", path)
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["parity_established"])
            self.assertIn(
                ("installation.desktop-launch", "desktop", "missing_gui_evidence"),
                gap_codes(report),
            )

            document = live_document()
            observations(document, client="desktop")[0]["versions"]["embedded_runtime"] = "2.0.0"
            path.write_text(json.dumps(document), encoding="utf-8")
            result = self.run_cli("--evidence", path)
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "failed")
            self.assertTrue(any(gap["code"] == "version_drift" for gap in report["gaps"]))
            self.assertFalse(report["parity_established"])

    def test_cli_stdin_and_invalid_input_refusal(self):
        marker = "SYNTHETIC_INPUT_MARKER_DO_NOT_ECHO"
        result = self.run_cli(
            "--evidence", "-", payload=json.dumps(live_document()).encode("utf-8")
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["parity_established"])

        for payload in (
            b'{"note":"' + marker.encode("ascii") + b'"}',
            b'{"note":"' + marker.encode("ascii") + b'","note":"duplicate"}',
            ('{"note":"' + marker + '","value":NaN}').encode("utf-8"),
            b"not json",
        ):
            result = self.run_cli("--evidence", "-", payload=payload)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")
            self.assertNotIn(marker, result.stderr.decode("utf-8", "replace"))
            self.assertNotIn(b"Traceback", result.stderr)

        result = self.run_cli("--evidence", "/nonexistent/parity-evidence.json")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(b"Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
