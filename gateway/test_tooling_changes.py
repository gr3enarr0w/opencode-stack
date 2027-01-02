import unittest
from tooling_changes import affects_cli


class ToolingChangeTests(unittest.TestCase):

    def test_gsd_recovery_and_handoff_select_cli_regressions(self):
        for path in ("gateway/opencode/gsd_session.py", "gateway/opencode/gsd_handoff.py",
                     "gateway/opencode/test_gsd_handoff_feedback.py", "gateway/tooling_changes.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_tracked_acceptance_selects_cli_regressions(self):
        for path in (
            "gateway/acceptance_checklist.py", "gateway/test_acceptance_checklist.py",
            "gateway/opencode/acceptance_checklist_cli.py",
            "gateway/opencode/test_acceptance_checklist_integration.py",
        ):
            self.assertTrue(affects_cli(path), path)

    def test_remote_update_selects_cli_regressions(self):
        for path in ("gateway/installer_ssh.py", "gateway/remote_linux_runtime.py",
                     "gateway/test_remote_linux_runtime.py",
                     "gateway/opencode/test_update_journal_integration.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_forge_relay_selects_cli_regressions(self):
        for name in ("subscription_routes.py", "scoped_auto.py", "test_attempt_scope.py"):
            self.assertTrue(affects_cli("gateway/forge/" + name))

    def test_desktop_parity_selects_cli_regressions(self):
        for name in ("desktop_parity.py", "test_desktop_parity.py"):
            self.assertTrue(affects_cli("gateway/" + name))

    def test_run_pause_selects_cli_regressions(self):
        for name in (
            "run_pause.py", "test_run_pause.py", "owned_provider.py", "test_owned_provider.py",
            "opencode/managed_native.py", "opencode/owned_native_acceptance.py",
            "opencode/plugins/local-routing/index.ts", "opencode/test_run_pause_integration.py",
            "opencode/test_owned_provider_integration.py",
        ):
            self.assertTrue(affects_cli("gateway/" + name))

    def test_tool_and_runtime_changes_select_cli_regressions(self):
        for path in ["test.sh", "gateway/account_recovery.py", "gateway/recover_account.py", "gateway/recovery_evidence.py", "gateway/handoff_verification.py", "gateway/delivery_revision.py", "gateway/development_agents.py", "gateway/install_development_agents.py", "gateway/trial.py", "gateway/resolve-python.sh", "gateway/stage_launchagents.py", "gateway/resolve-postgres.sh", "gateway/run-catalog.sh", "gateway/opencode/plugins/new-tool/index.ts", "gateway/opencode/opencode.json",
                     "gateway/opencode/upstream-skills/example/SKILL.md", "gateway/litellm.json",
                     "gateway/context_matrix.py", "gateway/opencode/test_auto_cache_recovery_integration.py",
                     "gateway/deployments.json", "gateway/ranking-policy.json", "gateway/rankings.py",
                     "gateway/broker.py", "gateway/versions.json", "gateway/work_routing.py", "gateway/provider_profiles.py", "gateway/subscription_routes.py", "gateway/mcp_profile.py", "gateway/check_install.py", "gateway/install_inventory.py", "gateway/preview_install.py", "gateway/migrate_profile.py", "gateway/migrate_auto.py"]:
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_allowance_changes_select_cli_regressions(self):
        for path in ("gateway/account_allowance.py", "gateway/allowance_admission.py", "gateway/allowance_profile.py",
                     "gateway/paid_fallback.py", "gateway/opencode/test_paid_fallback_integration.py",
                     "gateway/go_allowance.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_classifier_changes_select_cli_regressions(self):
        for path in ("gateway/assignment_classifier.py", "gateway/assignment_rubric.py",
                     "gateway/effort_decision.py",
                     "gateway/select_classifier.py", "gateway/compare_local_classifiers.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_planning_dependency_changes_select_cli_regressions(self):
        for path in ("gateway/plan_readiness.py", "gateway/planning_decisions.py",
                     "gateway/planning_dispatch.py", "gateway/planning_comparison.py", "gateway/child_brief.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_claude_fallback_dependencies_select_cli_regressions(self):
        for path in ("gateway/personal_calibration.py", "gateway/claude_session.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_operational_tool_changes_select_cli_regressions(self):
        for path in ("gateway/service_lifecycle.py", "gateway/setup_mac.py",
                     "gateway/setup_service.py",
                     "gateway/managed_jobs.py", "gateway/refresh_tiers.py",
                     "gateway/refresh_routing.py", "gateway/replay_tiers.py",
                     "gateway/review_after_merge.py", "gateway/verification_record.py",
                     "gateway/check_merge_queue.py", "gateway/tracker_updates.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_keychain_changes_select_cli_regressions(self):
        for path in ("gateway/keychain_provision.py", "gateway/keychain_live_acceptance.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_evidence_and_accounting_changes_select_cli_regressions(self):
        for path in ("gateway/audit_task_evidence.py", "gateway/delivery_accounting.py",
                     "gateway/account_usage.py", "gateway/delivery_recovery.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_accounting_and_admission_tests_select_cli_regressions(self):
        for path in ("gateway/test_allowance_admission.py", "gateway/test_work_routing.py",
                     "gateway/test_delivery_accounting.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_quota_and_effort_changes_select_cli_regressions(self):
        for path in ("gateway/claude_quota.py", "gateway/codex_quota.py",
                     "gateway/go_quota.py", "gateway/effort_comparison.py"):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))

    def test_unrelated_changes_do_not_launch_opencode(self):
        for path in ["docs/how-to/update-opencode.md", "README.md", "gateway/skill_dataset.py",
                     "gateway/score_personal_usage.py", "gateway/README.md"]:
            with self.subTest(path=path):
                self.assertFalse(affects_cli(path))


class CandidateChecks(unittest.TestCase):
    def test_missing_profile_generator_stops_before_launch(self):
        from pathlib import Path
        from unittest.mock import patch
        from opencode import cli_regressions

        with patch.object(Path, "is_file", return_value=False), patch("subprocess.run") as launch:
            with self.assertRaisesRegex(FileNotFoundError, "provider_profiles.py"):
                cli_regressions.run(Path("/fixture/opencode"))
            launch.assert_not_called()

    def test_review_failure_stops_the_candidate_and_uses_one_binary(self):
        from contextlib import nullcontext
        from pathlib import Path
        import subprocess
        from unittest.mock import patch
        from opencode import cli_regressions

        candidate = Path("/fixture/new-opencode")
        commands = []

        def check(command, **kwargs):
            commands.append(command)
            self.assertTrue(kwargs["check"])
            self.assertEqual(kwargs["env"]["OPENCODE_TEST_BINARY"], str(candidate))
            if command[2].name in ("test_cli_ux.py", "test_parallel_cli.py"):
                self.assertEqual(kwargs["env"]["OPENCODE_FIXTURE_GATEWAY"], "fixture-url")
            else:
                self.assertNotEqual(kwargs["env"].get("OPENCODE_FIXTURE_GATEWAY"), "fixture-url")
            if "--binary" in command:
                self.assertEqual(command[command.index("--binary") + 1], candidate)
            if command[2].name == "test_decision_review_integration.py":
                raise subprocess.CalledProcessError(1, command)

        with patch.object(cli_regressions, "gateway_session", return_value=nullcontext({"OPENCODE_FIXTURE_GATEWAY": "fixture-url"})), \
             patch.object(subprocess, "run", side_effect=check), self.assertRaises(subprocess.CalledProcessError):
            cli_regressions.run(candidate)
        self.assertEqual(commands[-1][2].name, "test_decision_review_integration.py")
        self.assertIn("test_development_agents_integration.py", [args[2].name for args in commands])
        self.assertIn("test_delegation_integration.py", [args[2].name for args in commands])
        self.assertIn("test_trial_integration.py", [args[2].name for args in commands])
        # The forced outage trips the shared proxy's circuit breaker. No
        # later routing assertion may depend on its wall-clock cooldown.
        fixture = [args for args in commands if args[2].name in ("test_cli_ux.py", "test_parallel_cli.py")]
        self.assertEqual(len([args for args in fixture
                              if args[2].name == "test_cli_ux.py" and "--effort-routing" in args]), 1)
        # The opt-in classifier has a separate proxy and its own outage probe.
        self.assertEqual(sum("probe" in args for args in fixture), 2)
        self.assertIn("probe", fixture[-3])
        self.assertIn("run", fixture[-2])
        self.assertIn("probe", fixture[-1])
        scenarios = [args[2].name for args in commands]
        self.assertIn("test_mcp_integration.py", scenarios)
        start = scenarios.index("test_mcp_integration.py")
        self.assertEqual(scenarios[start + 1:start + 3],
                         ["test_allowance_integration.py", "test_paid_fallback_integration.py"])
        self.assertIn("test_recovery_integration.py", [args[2].name for args in commands])
        self.assertIn("test_routing_integration.py", [args[2].name for args in commands])
        self.assertIn("test_tier_refresh_integration.py", scenarios)
        self.assertIn("test_auto_cache_recovery_integration.py", scenarios)
        auto_cache = next(args for args in commands
                          if args[2].name == "test_auto_cache_recovery_integration.py")
        self.assertIn("--binary", auto_cache)
        self.assertEqual(auto_cache[auto_cache.index("--binary") + 1], candidate)
