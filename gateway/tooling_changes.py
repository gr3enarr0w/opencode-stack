"""Select CLI regressions for changes to OpenCode and its integration boundaries."""
from pathlib import Path
import subprocess
import sys

GATEWAY_FILES = {
    "tooling_changes.py", "test_tooling_changes.py",
    "test_parallel_signoff.py",
    "outage_recovery.py", "opencode/test_outage_recovery_integration.py",
    "desktop_parity.py", "test_desktop_parity.py",
    "run_pause.py", "test_run_pause.py",
    "owned_provider.py", "owned_provider_binding.py", "test_owned_provider.py",
    "acceptance_checklist.py", "test_acceptance_checklist.py",
    "test_verified_versions.py",
    "test_compaction.py",
    "test_containment.py",
    "test_update_journal.py",
    "test_upgrade_rollback.py",
    "update_journal.py",
    "upgrade_rollback.py",
    "test_outage_recovery.py",
    "team_dispatch.py",
    "test_team_dispatch.py",
    "remote_tasks.py",
    "test_remote_tasks.py",
    "gsd_recovery.py",
    "gsd_waves.py",
    "test_gsd_recovery.py",
    "test_gsd_waves.py",
    "session_handoff.py", "test_session_handoff.py",
    "approvals.py", "test_approvals.py",
    "gateway_accounts.py", "test_gateway_accounts.py",
    "gateway_stream.py", "test_gateway_stream.py", "test_desktop_stream_launcher.py",
    "prompt_selection.py", "test_prompt_selection.py",
    "test_transcript_export.py", "transcript_export.py",
    "index_comparison.py", "test_index_comparison.py",
    "test_worktree_isolation.py", "worktree_isolation.py",
    "attention.py", "test_attention.py",
    "linux_services.py", "test_linux_services.py",
    "ssh_stage.py", "test_ssh_stage.py",
    "installer_ssh.py", "remote_linux_runtime.py", "test_remote_linux_runtime.py",
    "forge_system_service.py", "test_forge_system_service.py",
    "test_provision_mac.py", "opencode/test_update_journal_integration.py",
    "code_mode.py", "test_code_mode.py",
    "compaction.py",
    "background_jobs.py", "test_background_jobs.py",
    "native_job_controls.py", "test_native_job_controls.py",
    "steering.py", "test_steering.py",
    "credential_guard.py", "test_secrets.py",
    "extension_trust.py", "opencode/test_extension_trust_integration.py", "test_extension_trust.py",
    "gsd_install.py", "test_gsd_install.py",
    "gsd_intake.py", "gsd_intake_cli.py", "test_gsd_intake.py",
    "rollback.py", "test_rollback.py",
    "lsp.py", "test_lsp.py",
    "deployments.json", "ranking-policy.json", "rankings.py", "broker.py",
    "account_allowance.py", "allowance_admission.py", "allowance_profile.py", "paid_fallback.py",
    "attachment_routing.py", "work_routing.py", "paid_admission.py", "policy.py",
    "check_install.py", "install_plan.py", "install_inventory.py", "preview_install.py", "test_install_plan.py", "migrate_profile.py", "account_recovery.py", "recover_account.py", "recovery_evidence.py", "handoff_verification.py", "delivery_revision.py", "development_agents.py", "install_development_agents.py", "trial.py", "personal_calibration.py", "claude_session.py", "resolve-python.sh", "run-catalog.sh",
    "migration_parity.py", "test_migration_parity.py", "context_budget.py", "context_matrix.py", "provider_profiles.py", "mcp_profile.py", "migrate_auto.py", "routing_entrypoints.py", "update_opencode.py",
    "subscription_routes.py",
    "versions.json", "litellm.json", "litellm-enmaas.json", "routes.json",
    "run-service.sh", "prepare-local.sh", "stage_launchagents.py", "resolve-postgres.sh", "skill-router-local.py", "codex-mcp.toml",
    "local.opencodestack.cli-update.plist", "local.opencodestack.litellm.plist",
    "assignment_classifier.py", "assignment_rubric.py", "effort_decision.py", "select_classifier.py", "compare_local_classifiers.py",
    "plan_readiness.py", "planning_decisions.py", "planning_dispatch.py", "planning_comparison.py", "child_brief.py",
    "service_lifecycle.py", "setup_mac.py", "setup_service.py", "managed_jobs.py", "refresh_tiers.py",
    "provision_mac.py", "provision_runtime.py", "test_provision_mac.py", "test_provision_runtime.py",
    "keychain_provision.py", "keychain_live_acceptance.py",
    "refresh_routing.py", "replay_tiers.py",
    "review_after_merge.py", "verification_record.py", "check_merge_queue.py", "reconcile_tracker.py",
    "tracker_updates.py",
    "test_review_after_merge.py",  # Shared disposable tracker transport used by the native CLI scenario.
    "containment.py",
    "test_allowance_admission.py", "test_work_routing.py", "test_delivery_accounting.py",
    "audit_task_evidence.py", "delivery_accounting.py", "account_usage.py", "delivery_recovery.py",
    "claude_quota.py", "codex_quota.py", "go_quota.py", "effort_comparison.py",
    "go_allowance.py",
    "prompt_preparation_bridge.py", "prompt_preparation_cli.py", "prompt_preparation_fixture.py",
    "test_prompt_preparation.py", "test_prompt_preparation_bridge.py",
    "context_usage.py", "test_context_usage.py",
}


def affects_cli(path):
    return (path in {"docs/run_pause.md", "docs/background_jobs.md", "docs/extension_trust.md", "docs/gsd-install.md", "docs/gsd_recovery.md", "docs/prompt_selection.md", "docs/remote_tasks.md", "docs/session_handoff.md", "docs/team_dispatch.md", "docs/transcript_export.md", "docs/worktree_isolation.md", "test.sh"} or path.startswith("gateway/opencode/") or
            path.startswith("gateway/forge/") or path.startswith("gateway/SkillRouter/") or
            (path.startswith("gateway/") and path[8:] in GATEWAY_FILES))


def changed_paths(base):
    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip("\0\n")
    commit = git("rev-parse", "--verify", "--end-of-options", base + "^{commit}")
    common = git("merge-base", commit, "HEAD")
    tracked = git("diff", "--name-only", "--no-renames", "-z", common, "--")
    new = git("ls-files", "--others", "--exclude-standard", "-z")
    return sorted(set(tracked.split("\0") + new.split("\0")) - {""})


if __name__ == "__main__":
    paths = [p for p in changed_paths(sys.argv[1]) if affects_cli(p)]
    if paths:
        print("Running CLI regressions for", ", ".join(paths[:5]), flush=True)
        subprocess.run([sys.executable, "-B", Path(__file__).parent / "opencode/cli_regressions.py"],
                       check=True)
    else:
        print("No OpenCode integration paths changed. Skipping live CLI checks.")
