#!/usr/bin/env python3
"""Read-only parity inventory and evidence checker for macOS terminal and Desktop.

The checker never runs applications, invokes a shell, opens a network connection,
reads user state, or updates an issue tracker. It only reads one supplied JSON
evidence record (or stdin), validates it against the versioned capability
inventory and one pinned release, and prints a deterministic report. Issue
coordination (#185 and #422) is evidence-only.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import sys

INVENTORY_VERSION = 1
EVIDENCE_SCHEMA_VERSION = 1
CLIENTS = ("terminal", "desktop")
COORDINATION_ISSUES = (185, 422)
MAX_INPUT_BYTES = 2_000_000
SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,159}")
VERSION = re.compile(
    r"\d{1,6}(?:\.\d{1,6}){1,3}"
    r"(?:(?:a|b|rc|\.post|\.dev|-alpha\.?|-beta\.?|-rc\.?)\d{1,6})?"
)
DIGEST = re.compile(r"[0-9a-f]{64}")

PIN_FIELDS = (
    "stack",
    "profile",
    "cli",
    "app",
    "embedded_runtime",
    "effective_config_digest",
)
TERMINAL_VERSIONS = ("stack", "profile", "cli")
DESKTOP_VERSIONS = ("stack", "profile", "cli", "app", "embedded_runtime")
OBSERVATION_FIELDS = {
    "capability",
    "client",
    "issue",
    "result",
    "expected_met",
    "evidence_kind",
    "launch_path",
    "versions",
    "effective_config_digest",
    "observed",
    "evidence",
    "cases",
}
OPTIONAL_OBSERVATION_FIELDS = {"related_issues"}
DESKTOP_GUI_FIELDS = ("gui_observed", "shell_bootstrap", "app_window_observed")
OBSERVATION_RESULTS = ("passed", "incomplete", "failed")

# Capabilities that are documented and tracked but deliberately not enabled in
# the shipped normal profile. They stay in the inventory so their absence is
# explicit, but they are marked shipped=False and excluded from the shipped
# completeness obligation.
OPT_IN_CAPABILITIES = {
    "plugin.prompt-preparation": "documented opt-in candidate; not enabled in gateway/opencode/opencode.json",
}

NOT_ESTABLISHED = [
    "evidence_provenance",
    "live_gui_reproduction",
    "release_signoff",
    "windows_and_linux",
]

# Every capability must record an ordinary outcome and at least one failure,
# denial, recovery or preservation outcome. A "passed" observation alone does
# not show that a client actually handled its failure path.
EXPECTED_OUTCOMES = (
    "succeeded",
    "denied",
    "failed_safely",
    "recovered",
    "preserved",
    "reported",
)
FAILURE_OUTCOMES = tuple(
    value for value in EXPECTED_OUTCOMES if value != "succeeded"
)
CASE_FIELDS = {"id", "expected_outcome", "observed_outcome", "result", "evidence"}
# Each case also needs at least one redacted evidence reference.
DESKTOP_CASE_FIELDS = {"gui_observed", "app_window_observed", "shell_bootstrap"}
MAX_CASES = 12
# Lifecycle evidence is incomplete unless every required phase was observed in
# each client, including the failed upgrade, rollback and uninstall paths.
REQUIRED_CASE_IDS = {
    "installation.lifecycle": (
        "fresh-install",
        "adopt-customized",
        "update",
        "failed-upgrade",
        "rollback",
        "uninstall",
    ),
}

INVENTORY_NOTE = (
    "Versioned capability inventory for macOS terminal and real OpenCode Desktop. "
    "Each row needs independent real-client evidence for both surfaces against one "
    "pinned release and one selected profile. Fixture evidence never establishes live parity."
)

# One row per user-facing capability. A row is only satisfied by separate,
# real terminal and real Desktop GUI evidence records for the same pinned release.
CAPABILITIES = [
    {
        "id": "command.tui",
        "category": "command",
        "title": "Start an ordinary interactive OpenCode session",
        "source_issue": 435,
        "related_issues": [185, 422, 427],
        "gap_owner": "terminal",
        "steps": {
            "terminal": [
                "Open a disposable project in the normal TUI profile.",
                "Send one concise request and observe the visible reply and turn summary.",
            ],
            "desktop": [
                "Open the same disposable project from the Desktop project view.",
                "Send one concise request in the GUI and observe the visible reply and turn summary.",
            ],
        },
        "expected": "Both clients show the selected profile, model and concise reply for the same project.",
    },
    {
        "id": "command.diagnostics",
        "category": "command",
        "title": "Run diagnostics and inspect installation health",
        "source_issue": 447,
        "related_issues": [422, 435, 445],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Run the documented read-only installation and diagnostics checks in the terminal client.",
                "Inspect reported versions, endpoints, profile and actionable failures.",
            ],
            "desktop": [
                "Open the Desktop diagnostics or status controls without an external shell.",
                "Inspect reported versions, endpoints, profile and actionable failures.",
            ],
        },
        "expected": "Diagnostics report the same non-secret configuration and actionable failures in both clients.",
    },
    {
        "id": "command.export",
        "category": "command",
        "title": "Export a local transcript",
        "source_issue": 453,
        "related_issues": [422, 435, 450],
        "gap_owner": "terminal",
        "steps": {
            "terminal": [
                "Export a disposable session locally using the documented command.",
                "Verify the export contains the visible turns and no secrets.",
            ],
            "desktop": [
                "Use the Desktop export control for a disposable session.",
                "Verify the local export contains the visible turns and no secrets.",
            ],
        },
        "expected": "Both clients export only the intended local session transcript with equivalent content.",
    },
    {
        "id": "installation.lifecycle",
        "category": "installation",
        "title": "Install, adopt, update, roll back and uninstall on macOS",
        "source_issue": 427,
        "related_issues": [419, 420, 421, 422, 423, 424, 425, 426],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Rehearse fresh install, adoption of a customized disposable home, update, failed upgrade, rollback and uninstall.",
                "Verify existing sessions, custom agents, credential references and unmanaged files are preserved.",
            ],
            "desktop": [
                "Exercise the same lifecycle while using Desktop from Finder or Dock.",
                "Verify Desktop reconnects after update/rollback and unmanaged user data is preserved.",
            ],
        },
        "expected": "Lifecycle operations preserve user data and recover cleanly, including local-only, split and employer-only endpoints.",
    },
    {
        "id": "installation.desktop-launch",
        "category": "installation",
        "title": "Launch real Desktop without shell bootstrap and record versions",
        "source_issue": 422,
        "related_issues": [185, 427, 435],
        "gap_owner": "desktop",
        "steps": {
            "terminal": [
                "Start the normal TUI independently and record stack, CLI and profile versions.",
                "Record the non-secret effective configuration digest.",
            ],
            "desktop": [
                "Launch OpenCode Desktop from Finder or the Dock with no shell bootstrap.",
                "Observe the real application window and record app, embedded runtime, CLI, stack and profile versions.",
                "Record the same non-secret effective configuration digest and recovery guidance for version drift.",
            ],
        },
        "expected": "Both surfaces start independently on one compatible pinned release and the same profile without a terminal bootstrap.",
    },
    {
        "id": "workflow.orchestrator",
        "category": "workflow",
        "title": "Open in Orchestrator with configured lead and Auto policy",
        "source_issue": 185,
        "related_issues": [186, 422, 434, 455, 456],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Open a fresh disposable session and verify Orchestrator is the default agent.",
                "Verify configured lead, Auto execution, escalation and return, reasoning choices, allowances and fallback policy.",
            ],
            "desktop": [
                "Open a fresh disposable project in Desktop and verify Orchestrator is the default agent.",
                "Verify the same lead, Auto execution, escalation and return, reasoning choices, allowances and fallback policy.",
            ],
        },
        "expected": "Both clients start in Orchestrator with equivalent policy and concise user-visible behavior.",
    },
    {
        "id": "workflow.interaction-prompt",
        "category": "workflow",
        "title": "Interactive questions and prompt preparation",
        "source_issue": 434,
        "related_issues": [185, 186, 422, 455, 456],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Trigger one material interactive question and answer it.",
                "Exercise prompt-preparation bypass and invocation, including dismissal or denial.",
            ],
            "desktop": [
                "Use the Desktop GUI controls for one material question and answer it.",
                "Exercise prompt-preparation bypass and invocation in the GUI, including dismissal or denial.",
            ],
        },
        "expected": "Both clients ask only unresolved material questions, reuse answers, and handle prompt preparation without hidden defaults.",
    },
    {
        "id": "workflow.planning-gsd",
        "category": "workflow",
        "title": "Planning and GSD selection",
        "source_issue": 186,
        "related_issues": [185, 422, 434, 455],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Run a planning-only request and select GSD through the normal terminal controls.",
                "Verify the plan stops without implementation until requested.",
            ],
            "desktop": [
                "Run the same planning-only request and select GSD through Desktop GUI controls.",
                "Verify the plan stops without implementation until requested.",
            ],
        },
        "expected": "Planning and GSD selection produce equivalent visible outcomes in both clients.",
    },
    {
        "id": "workflow.scoped-parallel",
        "category": "workflow",
        "title": "Scoped work and parallel delivery",
        "source_issue": 455,
        "related_issues": [185, 186, 422, 434, 456],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Request scoped edits with two independent tasks and observe parallel worker delivery.",
                "Verify scope, acceptance criteria, edits and final verification.",
            ],
            "desktop": [
                "Request the same scoped edits from Desktop and observe parallel worker delivery.",
                "Verify scope, acceptance criteria, edits and final verification in the GUI.",
            ],
        },
        "expected": "Both clients scope work, run independent tasks in parallel and report verified results without duplicate work.",
    },
    {
        "id": "workflow.review-interrupt",
        "category": "workflow",
        "title": "Interruption and review",
        "source_issue": 456,
        "related_issues": [185, 422, 434, 455, 450],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Interrupt an in-flight task and request a scoped review of completed work.",
                "Verify pending work and decisions are reconciled before continuing.",
            ],
            "desktop": [
                "Interrupt an in-flight task from Desktop and request a scoped review in the GUI.",
                "Verify pending work and decisions are reconciled before continuing.",
            ],
        },
        "expected": "Interruption and review are visible, recoverable and equivalent in both clients.",
    },
    {
        "id": "security.containment",
        "category": "security",
        "title": "Execution-host containment and credential redaction",
        "source_issue": 436,
        "related_issues": [422, 437, 438, 439],
        "gap_owner": "security",
        "steps": {
            "terminal": [
                "Attempt a denied out-of-scope action and a synthetic secret display in the terminal session.",
                "Verify containment and redaction without real credentials or user state.",
            ],
            "desktop": [
                "Attempt the same denied action and synthetic secret display from Desktop GUI controls.",
                "Verify containment and redaction in the real application.",
            ],
        },
        "expected": "Both clients enforce containment and redact synthetic secrets equally.",
    },
    {
        "id": "security.extension-trust",
        "category": "security",
        "title": "Extension and plugin trust",
        "source_issue": 437,
        "related_issues": [422, 436, 438, 439],
        "gap_owner": "security",
        "steps": {
            "terminal": [
                "Load the approved local plugins with fixture data and attempt one untrusted extension path.",
                "Verify trust decisions and denial feedback.",
            ],
            "desktop": [
                "Load the same approved plugins in Desktop and attempt the untrusted extension path.",
                "Verify trust decisions and denial feedback in the GUI.",
            ],
        },
        "expected": "Both clients load approved extensions and reject untrusted extensions with equivalent safeguards.",
    },
    {
        "id": "security.approval-revocation",
        "category": "security",
        "title": "Approval, denial, revocation and changed approval",
        "source_issue": 438,
        "related_issues": [422, 436, 437, 439],
        "gap_owner": "security",
        "steps": {
            "terminal": [
                "Approve a disposable action, deny another, revoke a scoped grant and retry after a changed approval.",
                "Verify missing or changed approval requires a fresh decision.",
            ],
            "desktop": [
                "Use Desktop GUI approval controls for approve, deny, revoke and changed-approval retry.",
                "Verify switching clients does not broaden access and a fresh decision is required.",
            ],
        },
        "expected": "Approval, denial, revocation and changed-approval behavior cannot be bypassed by switching clients.",
    },
    {
        "id": "security.scoped-retry",
        "category": "security",
        "title": "Scoped retry",
        "source_issue": 439,
        "related_issues": [422, 436, 437, 438],
        "gap_owner": "security",
        "steps": {
            "terminal": [
                "Trigger a denied or interrupted scoped action and exercise the scoped retry path.",
                "Verify only the approved scope is retried and no new grant is created.",
            ],
            "desktop": [
                "Trigger the same denied or interrupted action in Desktop and exercise scoped retry.",
                "Verify only the approved scope is retried and no new grant is created in the GUI.",
            ],
        },
        "expected": "Scoped retry stays within the approved scope and preserves denial and approval boundaries in both clients.",
    },
    {
        "id": "control.steering-queue",
        "category": "workflow",
        "title": "Steering and queued input",
        "source_issue": 440,
        "related_issues": [422, 441, 442, 443, 444],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Send steering input and a queued follow-up during a running turn.",
                "Verify ordering, interruption and visible acknowledgement.",
            ],
            "desktop": [
                "Send steering input and a queued follow-up through Desktop GUI controls.",
                "Verify ordering, interruption and visible acknowledgement in the GUI.",
            ],
        },
        "expected": "Steering and queued input are applied once and acknowledged equivalently in both clients.",
    },
    {
        "id": "control.worktree-jobs",
        "category": "workflow",
        "title": "Worktree isolation and background jobs",
        "source_issue": 441,
        "related_issues": [422, 440, 442, 443, 444],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Start a disposable worktree task and a background job, then inspect isolation and status.",
                "Cancel or collect the job and verify the main project is unchanged.",
            ],
            "desktop": [
                "Start the same disposable worktree task and background job from Desktop controls.",
                "Inspect isolation and status, then cancel or collect the job in the GUI.",
            ],
        },
        "expected": "Worktree isolation and background job controls behave equivalently and leave the main project unchanged.",
    },
    {
        "id": "control.terminals-teams",
        "category": "workflow",
        "title": "Interactive terminals and teams",
        "source_issue": 442,
        "related_issues": [422, 440, 441, 443, 444],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Open an interactive terminal and exercise a disposable team coordination flow.",
                "Verify input, output and team status.",
            ],
            "desktop": [
                "Use the Desktop integrated terminal panel and team controls without an external terminal.",
                "Verify input, output and team status in the GUI.",
            ],
        },
        "expected": "Interactive terminal and team workflows are available in both clients without an external terminal for Desktop.",
    },
    {
        "id": "control.cancel-attention",
        "category": "workflow",
        "title": "Cancellation, notifications and attention controls",
        "source_issue": 443,
        "related_issues": [422, 440, 441, 442, 444],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Cancel a running disposable task and exercise attention or notification controls.",
                "Verify the cancelled task stops and attention state remains accurate.",
            ],
            "desktop": [
                "Cancel the running task from Desktop and exercise GUI notifications and attention controls.",
                "Verify the cancelled task stops and attention state remains accurate.",
            ],
        },
        "expected": "Cancellation and attention controls are visible, effective and equivalent in both clients.",
    },
    {
        "id": "control.notifications-attention",
        "category": "workflow",
        "title": "Notification delivery and attention state",
        "source_issue": 444,
        "related_issues": [422, 440, 441, 442, 443],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Move a disposable task to a waiting or completed state and inspect terminal attention indicators.",
                "Acknowledge the state and verify it clears.",
            ],
            "desktop": [
                "Move a disposable task to a waiting or completed state and inspect Desktop notification or attention controls.",
                "Acknowledge the state and verify it clears.",
            ],
        },
        "expected": "Notifications and attention controls communicate the same task state without duplicate or lost items.",
    },
    {
        "id": "context.usage-routing",
        "category": "workflow",
        "title": "Context, usage, routing and cache accounting",
        "source_issue": 445,
        "related_issues": [422, 446, 447, 448, 449],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Inspect context and usage for a disposable routed turn.",
                "Verify routing, cost or subscription usage and cache counters are not double counted.",
            ],
            "desktop": [
                "Inspect context and usage in Desktop for the same disposable routed turn.",
                "Verify routing, cost or subscription usage and cache counters are reported without double counting.",
            ],
        },
        "expected": "Context and usage views agree on recorded counts and clearly separate known from unavailable accounting.",
    },
    {
        "id": "context.compaction",
        "category": "workflow",
        "title": "Compaction",
        "source_issue": 446,
        "related_issues": [422, 445, 447, 448, 449],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Exercise automatic or manual compaction on a disposable long session.",
                "Verify retained context, visible summary and recovery from interruption.",
            ],
            "desktop": [
                "Exercise compaction on the same disposable long session in Desktop.",
                "Verify retained context, visible summary and recovery from interruption.",
            ],
        },
        "expected": "Compaction preserves required context and is observable in both clients.",
    },
    {
        "id": "context.diagnostics-navigation",
        "category": "workflow",
        "title": "Diagnostics and session navigation",
        "source_issue": 447,
        "related_issues": [422, 445, 446, 448, 449],
        "gap_owner": "terminal",
        "steps": {
            "terminal": [
                "Navigate between sessions and inspect diagnostics in the terminal client.",
                "Verify the selected session, project and status are clearly identified.",
            ],
            "desktop": [
                "Navigate between sessions and inspect diagnostics using Desktop GUI controls.",
                "Verify the selected session, project and status are clearly identified.",
            ],
        },
        "expected": "Diagnostics and navigation identify the same session and project state in both clients.",
    },
    {
        "id": "context.code-mode",
        "category": "workflow",
        "title": "Code Mode",
        "source_issue": 448,
        "related_issues": [422, 445, 446, 447, 449],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Run a disposable Code Mode task and inspect the result and failures.",
                "Verify no permission or host boundary is broadened.",
            ],
            "desktop": [
                "Run the same Code Mode task from Desktop GUI controls.",
                "Verify the result, failures and safeguards match the terminal.",
            ],
        },
        "expected": "Code Mode is available in both clients with equivalent results and safeguards.",
    },
    {
        "id": "context.retrieval",
        "category": "workflow",
        "title": "Selected retrieval workflow and skill routing",
        "source_issue": 449,
        "related_issues": [422, 185, 186, 445, 448],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Select a documented retrieval workflow and invoke the configured skill router on a disposable project.",
                "Inspect the selected skill and returned evidence.",
            ],
            "desktop": [
                "Select the same retrieval workflow and invoke skill routing in Desktop.",
                "Inspect the selected skill and returned evidence in the GUI.",
            ],
        },
        "expected": "Selected retrieval and skill routing produce equivalent evidence and respect configured scope in both clients.",
    },
    {
        "id": "history.diff-undo",
        "category": "workflow",
        "title": "Diff review, safe undo and resume",
        "source_issue": 450,
        "related_issues": [422, 451, 452, 453],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Review a disposable edit diff, perform a safe undo, then resume the session.",
                "Verify the project state and prior conversation are preserved.",
            ],
            "desktop": [
                "Review the diff, use safe undo and resume from Desktop GUI controls.",
                "Verify the project state and prior conversation are preserved.",
            ],
        },
        "expected": "Diff review, safe undo and resume produce equivalent recoverable outcomes in both clients.",
    },
    {
        "id": "history.fork",
        "category": "workflow",
        "title": "Fork a session",
        "source_issue": 451,
        "related_issues": [422, 450, 452, 453],
        "gap_owner": "terminal",
        "steps": {
            "terminal": [
                "Fork a disposable session and continue the branch.",
                "Verify the original session and branch remain independent.",
            ],
            "desktop": [
                "Fork the disposable session using Desktop GUI controls and continue the branch.",
                "Verify the original session and branch remain independent.",
            ],
        },
        "expected": "Forking creates an independent continuation without mutating the original session in either client.",
    },
    {
        "id": "history.remote-control",
        "category": "workflow",
        "title": "Supported remote task controls and recovery",
        "source_issue": 452,
        "related_issues": [422, 450, 451, 453],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Use a supported remote task control when configured, disconnect and recover.",
                "Verify the task state is reconciled without duplicate submissions.",
            ],
            "desktop": [
                "Use the supported remote task control in Desktop, disconnect and recover.",
                "Verify the task state is reconciled without duplicate submissions.",
            ],
        },
        "expected": "Remote disconnection and recovery preserve task state and do not duplicate actions or charges.",
    },
    {
        "id": "handoff.cross-client",
        "category": "workflow",
        "title": "Cross-client session resume after disconnect and restart",
        "source_issue": 435,
        "related_issues": [185, 422, 427, 450, 452],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Start work in terminal, disconnect and restart, then resume in Desktop.",
                "Start work in Desktop, disconnect and restart, then resume in terminal.",
            ],
            "desktop": [
                "Resume terminal work from Desktop and verify project, worktree, diffs, tests, pending decisions and jobs.",
                "Resume Desktop work from terminal and verify the same state without repeated edits, submissions, charges or grants.",
            ],
        },
        "expected": "Resume works in both directions with the same project, worktree, diffs, tests, pending decisions and running jobs.",
    },
    {
        "id": "plugin.local-routing",
        "category": "plugin",
        "title": "Local routing plugin",
        "source_issue": 185,
        "related_issues": [422, 455, 456],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Load the local-routing plugin on a disposable profile and exercise lead, adviser and task signals.",
                "Verify routing signals and denials are visible without direct provider access.",
            ],
            "desktop": [
                "Load the same local-routing plugin in Desktop and exercise lead, adviser and task signals.",
                "Verify Equivalent routing behavior and denials in the GUI.",
            ],
        },
        "expected": "Local routing loads and behaves equivalently in both clients without weakening provider policy.",
    },
    {
        "id": "plugin.engram-memory",
        "category": "plugin",
        "title": "Engram memory plugin",
        "source_issue": 435,
        "related_issues": [185, 422, 437],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Exercise the Engram memory plugin against isolated fixture state.",
                "Verify approved memory is retained and conflicting or denied changes are not stored.",
            ],
            "desktop": [
                "Exercise the Engram memory plugin against isolated fixture state from Desktop.",
                "Verify the same memory behavior and denial feedback in the GUI.",
            ],
        },
        "expected": "Memory behavior and safeguards are equivalent in both clients with isolated fixture state.",
    },
    {
        "id": "plugin.engram-decision-review",
        "category": "plugin",
        "title": "Engram decision review plugin",
        "source_issue": 438,
        "related_issues": [422, 436, 437, 439],
        "gap_owner": "security",
        "steps": {
            "terminal": [
                "Present a synthetic decision review form and exercise approve, deny, defer and dismiss.",
                "Verify a missing or changed decision requires a fresh answer.",
            ],
            "desktop": [
                "Present the same synthetic decision review in Desktop GUI controls and exercise each outcome.",
                "Verify a missing or changed decision requires a fresh answer and cannot be bypassed.",
            ],
        },
        "expected": "Decision review outcomes and fresh-decision requirements are equivalent in both clients.",
    },
    {
        "id": "plugin.prompt-preparation",
        "category": "plugin",
        "title": "Prompt preparation plugin",
        "source_issue": 434,
        "related_issues": [185, 422, 186],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Exercise prompt preparation invocation and bypass on a disposable request.",
                "Verify suggestions do not silently replace user input or skip required questions.",
            ],
            "desktop": [
                "Exercise prompt preparation invocation and bypass through Desktop GUI controls.",
                "Verify the same suggestions, dismissal and bypass behavior in the GUI.",
            ],
        },
        "expected": "Prompt preparation is available, bypassable and non-blocking in both clients.",
    },
    {
        "id": "plugin.local-skill-router",
        "category": "plugin",
        "title": "Local skill router plugin",
        "source_issue": 449,
        "related_issues": [422, 185, 186, 448],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Run the local skill router on a disposable request and inspect the selected skill evidence.",
                "Verify unavailable skills fail safely without widening access.",
            ],
            "desktop": [
                "Run the same local skill router flow in Desktop and inspect the selected skill evidence.",
                "Verify unavailable skills fail safely in the GUI.",
            ],
        },
        "expected": "Skill selection is consistent and failures remain visible without broadening permissions.",
    },
    {
        "id": "plugin.tracker-reconciliation",
        "category": "plugin",
        "title": "Tracker reconciliation plugin",
        "source_issue": 185,
        "related_issues": [422, 435],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Use disposable fixture tracker data to preflight and reconcile one task.",
                "Verify no live tracker is modified without explicit authorization.",
            ],
            "desktop": [
                "Use disposable fixture tracker data in Desktop to inspect and reconcile one task.",
                "Verify no live tracker is modified and the same evidence is shown.",
            ],
        },
        "expected": "Tracker reconciliation is evidence-only in fixtures and equivalent in both clients.",
    },
    {
        "id": "plugin.dcp-compaction",
        "category": "plugin",
        "title": "DCP compaction plugin",
        "source_issue": 446,
        "related_issues": [422, 445, 447, 449],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "Load the pinned DCP compaction plugin on a disposable session and inspect a compaction receipt.",
                "Verify retained context and visible summary.",
            ],
            "desktop": [
                "Load the pinned DCP compaction plugin in Desktop and inspect a compaction receipt.",
                "Verify retained context and visible summary in the GUI.",
            ],
        },
        "expected": "DCP compaction is active and observable in both clients with equivalent retained context.",
    },
    {
        "id": "skill.catalog-selection",
        "category": "skill",
        "title": "Curated skill catalog and selection",
        "source_issue": 449,
        "related_issues": [422, 185, 186, 448],
        "gap_owner": "gateway",
        "steps": {
            "terminal": [
                "List the curated skills in the normal terminal profile and select a documented skill for a disposable task.",
                "Verify the selected skill and expected output.",
            ],
            "desktop": [
                "Open the curated skills list in Desktop and select the same skill from GUI controls.",
                "Verify the skill runs without editing configuration and returns the expected output.",
            ],
        },
        "expected": "Both clients expose the same curated skill catalog and can invoke a selected skill.",
    },
    {
        "id": "skill.gsd",
        "category": "skill",
        "title": "GSD skills",
        "source_issue": 186,
        "related_issues": [422, 185, 449],
        "gap_owner": "workflow",
        "steps": {
            "terminal": [
                "Select a GSD skill on a disposable planning task and inspect its steps and output.",
                "Verify the skill respects planning-only boundaries.",
            ],
            "desktop": [
                "Select the same GSD skill through Desktop GUI controls and inspect its steps and output.",
                "Verify planning-only boundaries and equivalent behavior in the GUI.",
            ],
        },
        "expected": "GSD skill selection and behavior are equivalent in both clients.",
    },
    {
        "id": "mcp.gateway-connectors",
        "category": "mcp",
        "title": "Gateway MCP connector discovery and read",
        "source_issue": 437,
        "related_issues": [422, 436, 438, 439],
        "gap_owner": "security",
        "steps": {
            "terminal": [
                "Use a controlled loopback MCP fixture with a scoped key to discover an approved tool and read one fixture record.",
                "Verify inference keys cannot access MCP and denied tools remain denied.",
            ],
            "desktop": [
                "Use the same controlled MCP fixture from Desktop GUI controls to discover and read one record.",
                "Verify the same denial and key-scope behavior in the GUI.",
            ],
        },
        "expected": "Approved MCP discovery and reads are equivalent while denials and key scopes remain enforced.",
    },
    {
        "id": "mcp.optional-connectors",
        "category": "mcp",
        "title": "Optional approved MCP connectors",
        "source_issue": 438,
        "related_issues": [422, 436, 437, 439],
        "gap_owner": "security",
        "steps": {
            "terminal": [
                "Verify disabled optional connectors stay unavailable, then exercise one approved fixture connector and revoke it.",
                "Verify revocation and changed scope require fresh authorization.",
            ],
            "desktop": [
                "Verify disabled optional connectors stay unavailable in Desktop, then exercise the same approved fixture connector and revoke it.",
                "Verify revocation and changed scope require fresh authorization in the GUI.",
            ],
        },
        "expected": "Optional connectors respect explicit approval, denial and revocation decisions in both clients without being enabled by parity checks.",
    },
]


# Local plugin directories shipped and enabled by the normal profile map to one
# inventory capability each. The pinned DCP npm package maps to its own row.
# Any new plugin directory, or a package added to the normal profile, that is
# not in this map is an uncovered shipped capability.
PLUGIN_CAPABILITIES = {
    "local-routing": "plugin.local-routing",
    "engram-memory": "plugin.engram-memory",
    "engram-decision-review": "plugin.engram-decision-review",
    "prompt-preparation": "plugin.prompt-preparation",
    "local-skill-router": "plugin.local-skill-router",
    "tracker-reconciliation": "plugin.tracker-reconciliation",
}
DCP_PACKAGE_PREFIX = "@tarquinen/opencode-dcp@"
DCP_CAPABILITY = "plugin.dcp-compaction"
# The curated skills shipped in gateway/opencode/upstream-skills/catalog.json
# are tracked collectively by skill.catalog-selection. A newly shipped skill is
# not covered until it appears here with an explicit capability row.
CURATED_SKILL_CAPABILITY = "skill.catalog-selection"
SHIPPED_SKILL_IDS = (
    "acquire-codebase-knowledge",
    "context-map",
    "bug-reproduction-brief",
    "create-specification",
    "create-technical-spike",
    "create-architectural-decision-record",
    "create-implementation-plan",
    "threat-model-analyst",
    "frontend-design",
    "docker-expert",
    "mcp-builder",
    "test-gap-audit",
    "webapp-testing",
    "bug-receipt",
    "code-review",
    "pr-address-feedback",
    "security-review",
    "postgresql-code-review",
    "sql-object-impact-analysis",
    "diagnose-ci-gate",
    "github-actions-hardening",
    "devops-rollout-plan",
    "github-release",
    "incident-postmortem",
    "web-performance-investigation",
    "dependabot",
    "documentation-writer",
    "docs-sync-audit",
    "doc-coauthoring",
    "lean-comments",
    "internal-comms",
    "meeting-minutes",
    "docx",
    "pptx",
    "xlsx",
    "pdf",
    "harness-engineering",
    "create-agentsmd",
    "agent-skill-stack",
    "suggest-agent-roles",
    "suggest-repo-instructions",
    "skill-creator",
    "skill-distribution-audit",
    "eval-driven-dev",
    "verify-agent-action",
    "mcp-release-qa",
    "jira-manage",
    "confluence-manage",
    "slack-integration",
    "google-drive-search",
    "google-docs-edit",
    "google-sheets-work",
    "google-calendar-schedule",
    "gmail-draft",
    "grounded-docs-research",
    "artificial-analysis-compare",
    "engram-memory-review",
    "litellm-routing-maintenance",
    "strands-selection-eval",
)


def repository_shipped_capabilities(root):
    """Read the shipped plugin and skill inventory from the repository tree.

    This is read-only and never imports or executes the repository code.
    """
    root = Path(root)
    opencode = root / "gateway" / "opencode"
    config_path = opencode / "opencode.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    plugins = []
    for entry in config.get("plugins", []):
        package = entry.get("package") if isinstance(entry, dict) else None
        if not isinstance(package, str):
            continue
        plugins.append(package)
    upstream = opencode / "upstream-skills"
    catalog_path = upstream / "catalog.json"
    unsafe_skill_assets = []
    if upstream.is_symlink():
        unsafe_skill_assets.append("upstream-skills")
    if catalog_path.is_symlink():
        unsafe_skill_assets.append("catalog.json")
    if upstream.is_symlink() or catalog_path.is_symlink():
        catalog = []
    else:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    skills = [
        entry["id"] for entry in catalog
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    ]
    disk_skills = set()
    if upstream.is_symlink():
        pass
    elif upstream.is_dir():
        for path in sorted(upstream.iterdir()):
            if path.is_symlink():
                unsafe_skill_assets.append(path.name)
                continue
            if not path.is_dir():
                continue
            skill_file = path / "SKILL.md"
            if skill_file.is_symlink():
                unsafe_skill_assets.append(path.name + "/SKILL.md")
            elif skill_file.is_file():
                disk_skills.add(path.name)
    catalog_skills = set(skills)
    plugin_dirs = sorted(
        path.name for path in (opencode / "plugins").iterdir()
        if path.is_dir() and not path.name.startswith(".")
    )
    return {
        "plugin_packages": sorted(plugins),
        "plugin_dirs": plugin_dirs,
        "skills": sorted(skills),
        "missing_skill_assets": sorted(catalog_skills - disk_skills),
        "extra_skill_assets": sorted(disk_skills - catalog_skills),
        "unsafe_skill_assets": sorted(unsafe_skill_assets),
    }


def inventory_completeness(root, rows=None):
    """Fail closed when a shipped plugin or skill has no inventory capability."""
    shipped = repository_shipped_capabilities(root)
    known = {row["id"] for row in (rows if rows is not None else CAPABILITIES)}
    uncovered_plugins = []
    uncovered_skills = []
    opt_in_enabled = []
    enabled_dirs = set()
    for package in shipped["plugin_packages"]:
        if package.startswith("./plugins/"):
            name = package[len("./plugins/"):].strip("/")
            enabled_dirs.add(name)
            capability = PLUGIN_CAPABILITIES.get(name)
            if capability in OPT_IN_CAPABILITIES:
                opt_in_enabled.append(package)
            if capability is None or capability not in known:
                uncovered_plugins.append(package)
        elif package.startswith(DCP_PACKAGE_PREFIX):
            if DCP_CAPABILITY not in known:
                uncovered_plugins.append(package)
        else:
            uncovered_plugins.append(package)
    for name in shipped["plugin_dirs"]:
        if name in enabled_dirs:
            continue
        capability = PLUGIN_CAPABILITIES.get(name)
        if capability in OPT_IN_CAPABILITIES:
            if capability not in known:
                uncovered_plugins.append("./plugins/" + name)
            continue
        # A local plugin directory that is neither enabled nor declared opt-in
        # is an unrouted shipped artifact until covered.
        if capability is None:
            uncovered_plugins.append("./plugins/" + name)
    expected_skills = set(SHIPPED_SKILL_IDS)
    for skill in shipped["skills"]:
        if skill not in expected_skills or CURATED_SKILL_CAPABILITY not in known:
            uncovered_skills.append(skill)
    for skill in sorted(expected_skills - set(shipped["skills"])):
        # A declared shipped skill absent from the repository is stale mapping.
        uncovered_skills.append(skill + " (missing from catalog)")
    for skill in shipped.get("missing_skill_assets", []):
        uncovered_skills.append(skill + " (missing from upstream-skills)")
    for skill in shipped.get("extra_skill_assets", []):
        uncovered_skills.append(skill + " (not in catalog)")
    for asset in shipped.get("unsafe_skill_assets", []):
        uncovered_skills.append(asset + " (unsafe symlink)")
    problems = []
    for package in sorted(uncovered_plugins):
        problems.append(
            _gap(
                "<inventory>",
                "<both>",
                "uncovered_shipped_plugin",
                "shipped plugin has no inventory capability: " + package,
            )
        )
    for package in sorted(opt_in_enabled):
        problems.append(
            _gap(
                "<inventory>",
                "<both>",
                "opt_in_plugin_enabled",
                "opt-in plugin must be promoted before enabling in the normal profile: " + package,
            )
        )
    for skill in sorted(uncovered_skills):
        problems.append(
            _gap(
                "<inventory>",
                "<both>",
                "uncovered_shipped_skill",
                "shipped skill has no inventory capability: " + skill,
            )
        )
    return {
        "status": "failed" if problems else "passed",
        "shipped_plugins": shipped["plugin_packages"],
        "shipped_skills": shipped["skills"],
        "gaps": problems,
    }


def inventory():
    """Return a fresh, deterministic copy of the versioned capability matrix."""
    rows = []
    for row in CAPABILITIES:
        rows.append(
            {
                **row,
                "shipped": row["id"] not in OPT_IN_CAPABILITIES,
                "related_issues": sorted(set([row["source_issue"], *row["related_issues"]])),
                "steps": {
                    "terminal": list(row["steps"]["terminal"]),
                    "desktop": list(row["steps"]["desktop"]),
                },
            }
        )
    rows.sort(key=lambda item: item["id"])
    categories = {}
    for row in rows:
        categories[row["category"]] = categories.get(row["category"], 0) + 1
    return {
        "schema_version": INVENTORY_VERSION,
        "inventory_version": INVENTORY_VERSION,
        "coordination_issues": [
            {
                "issue": issue,
                "mode": "evidence_only",
                "capabilities": [
                    row["id"] for row in rows if row["source_issue"] == issue
                ],
            }
            for issue in COORDINATION_ISSUES
        ],
        "categories": dict(sorted(categories.items())),
        "capabilities": rows,
        "note": INVENTORY_NOTE,
    }


class EvidenceError(ValueError):
    """Invalid input structure; the message never echoes input contents."""


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate JSON field")
        result[name] = value
    return result


def _reject_constant(_value):
    raise ValueError("invalid JSON constant")


def load_evidence(text):
    """Parse one evidence document with duplicate-field and non-finite rejection."""
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (ValueError, TypeError, RecursionError) as exc:
        raise EvidenceError("invalid parity evidence JSON") from None


def _safe_label(value):
    return isinstance(value, str) and bool(SAFE_LABEL.fullmatch(value))


def _safe_version(value):
    return isinstance(value, str) and bool(VERSION.fullmatch(value))


def _safe_digest(value):
    return isinstance(value, str) and bool(DIGEST.fullmatch(value))


def _validate_pin(pin):
    if not isinstance(pin, dict) or set(pin) != set(PIN_FIELDS):
        raise EvidenceError("pinned_release must contain exactly the pinned release fields")
    for key in ("stack", "profile"):
        if not _safe_label(pin[key]):
            raise EvidenceError("pinned_release contains an invalid label")
    for key in ("cli", "app", "embedded_runtime"):
        if not _safe_version(pin[key]):
            raise EvidenceError("pinned_release contains an invalid version")
    if not _safe_digest(pin["effective_config_digest"]):
        raise EvidenceError("pinned_release contains an invalid configuration digest")
    return {key: pin[key] for key in PIN_FIELDS}


FIXTURE_CASE_TEMPLATES = {
    "installation.lifecycle": (
        ("fresh-install", "succeeded"),
        ("adopt-customized", "preserved"),
        ("update", "recovered"),
        ("failed-upgrade", "failed_safely"),
        ("rollback", "recovered"),
        ("uninstall", "preserved"),
    ),
    "installation.desktop-launch": (
        ("finder-launch", "succeeded"),
        ("version-drift-detected", "reported"),
    ),
    "security.approval-revocation": (
        ("approve", "succeeded"),
        ("deny", "denied"),
        ("revoke", "recovered"),
        ("changed-approval", "denied"),
    ),
    "security.scoped-retry": (
        ("scoped-retry", "succeeded"),
        ("out-of-scope-denied", "denied"),
    ),
    "handoff.cross-client": (
        ("ordinary-handoff", "succeeded"),
        ("terminal-to-desktop", "recovered"),
        ("desktop-to-terminal", "recovered"),
        ("after-restart", "preserved"),
    ),
}


def _fixture_cases(capability, client):
    prefix = "fixture-" + client + "-" + capability
    template = FIXTURE_CASE_TEMPLATES.get(
        capability,
        (("ordinary", "succeeded"), ("failure-or-recovery", "reported")),
    )
    cases = [
        {
            "id": case_id,
            "expected_outcome": outcome,
            "observed_outcome": outcome,
            "result": "passed",
            "evidence": [f"{prefix}-{case_id}"],
        }
        for case_id, outcome in template
    ]
    if client == "desktop":
        for case in cases:
            case.update(
                {
                    "gui_observed": True,
                    "app_window_observed": True,
                    "shell_bootstrap": False,
                }
            )
    return cases


def _fixture_document():
    pin = {
        "stack": "opencode-stack@fixture",
        "profile": "fixture-profile",
        "cli": "1.0.0",
        "app": "1.0.0",
        "embedded_runtime": "1.0.0",
        "effective_config_digest": "a" * 64,
    }
    observations = []
    for row in sorted(CAPABILITIES, key=lambda item: item["id"]):
        observations.append(
            {
                "capability": row["id"],
                "client": "terminal",
                "issue": row["source_issue"],
                "result": "passed",
                "expected_met": True,
                "evidence_kind": "real_terminal",
                "launch_path": "normal_terminal_profile",
                "versions": {
                    "stack": pin["stack"],
                    "profile": pin["profile"],
                    "cli": pin["cli"],
                },
                "effective_config_digest": pin["effective_config_digest"],
                "observed": "Synthetic fixture: terminal expected result observed.",
                "evidence": ["fixture-terminal-" + row["id"]],
                "cases": _fixture_cases(row["id"], "terminal"),
            }
        )
        observations.append(
            {
                "capability": row["id"],
                "client": "desktop",
                "issue": row["source_issue"],
                "result": "passed",
                "expected_met": True,
                "evidence_kind": "real_desktop_gui",
                "launch_path": "dock",
                "gui_observed": True,
                "shell_bootstrap": False,
                "app_window_observed": True,
                "versions": {
                    "stack": pin["stack"],
                    "profile": pin["profile"],
                    "cli": pin["cli"],
                    "app": pin["app"],
                    "embedded_runtime": pin["embedded_runtime"],
                },
                "effective_config_digest": pin["effective_config_digest"],
                "observed": "Synthetic fixture: Desktop GUI expected result observed.",
                "evidence": ["fixture-desktop-" + row["id"]],
                "cases": _fixture_cases(row["id"], "desktop"),
            }
        )
    return {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "inventory_version": INVENTORY_VERSION,
        "source": "fixture",
        "pinned_release": pin,
        "observations": observations,
    }


def fixture_document():
    """Return an independent synthetic fixture document for checker validation."""
    return json.loads(json.dumps(_fixture_document()))


def _gap(capability, client, code, detail):
    return {
        "capability": capability,
        "client": client,
        "code": code,
        "detail": detail,
    }


def _evaluate_cases(entry, client, row):
    """Validate observed ordinary and failure/recovery outcomes per client."""
    problems = []

    def fail(code, detail):
        problems.append((code, detail))

    cases = entry.get("cases")
    if not isinstance(cases, list) or not cases:
        return [("missing_outcome_coverage", "at least one observed outcome is required")]
    if len(cases) > MAX_CASES:
        return [("invalid_observation", "too many outcome cases")]
    seen = set()
    success_seen = False
    failure_seen = False
    for case in cases:
        if not isinstance(case, dict):
            fail("invalid_observation", "each outcome case must be an object")
            continue
        allowed = CASE_FIELDS | (DESKTOP_CASE_FIELDS if client == "desktop" else set())
        required = set(CASE_FIELDS) | (set(DESKTOP_CASE_FIELDS) if client == "desktop" else set())
        keys = set(case)
        if keys - allowed or required - keys:
            fail("invalid_observation", "outcome case fields are incomplete or unexpected")
            continue
        case_id = case.get("id")
        if not _safe_label(case_id):
            fail("invalid_observation", "outcome case id is invalid")
            continue
        if case_id in seen:
            fail("duplicate_evidence", "outcome case ids must be unique")
            continue
        seen.add(case_id)
        expected = case.get("expected_outcome")
        observed = case.get("observed_outcome")
        if expected not in EXPECTED_OUTCOMES or observed not in EXPECTED_OUTCOMES:
            fail("invalid_observation", "outcome values are not recognized")
            continue
        if case.get("result") != "passed":
            fail("not_passed", "outcome case was not verified as passed")
        elif observed != expected:
            fail("outcome_mismatch", "observed outcome differs from the expected outcome")
        case_evidence = case.get("evidence")
        if (
            not isinstance(case_evidence, list)
            or not case_evidence
            or len(case_evidence) > 64
            or any(not isinstance(item, str) or not item.strip() or len(item) > 500
                   for item in case_evidence)
        ):
            fail("invalid_observation", "outcome case evidence must be redacted references")
        if client == "desktop":
            if case.get("gui_observed") is not True or case.get("app_window_observed") is not True:
                fail("missing_gui_evidence", "Desktop outcome case requires GUI observation")
            if case.get("shell_bootstrap") is not False:
                fail("desktop_shell_bootstrap", "Desktop outcome case must not use shell bootstrap")
        if case.get("result") == "passed" and observed == expected:
            if expected == "succeeded":
                success_seen = True
            elif expected in FAILURE_OUTCOMES:
                failure_seen = True
    if not success_seen:
        fail("missing_outcome_coverage", "an observed ordinary success outcome is required")
    if not failure_seen:
        fail(
            "missing_outcome_coverage",
            "an observed denial, failure, recovery or preservation outcome is required",
        )
    for case_id in REQUIRED_CASE_IDS.get(row["id"], ()):
        if case_id not in seen:
            fail(
                "missing_outcome_coverage",
                "required lifecycle outcome case is not recorded: " + case_id,
            )
    return problems


def _evaluate_observation(entry, client, row, pin):
    problems = []

    def fail(code, detail):
        problems.append((code, detail))

    required = set(OBSERVATION_FIELDS)
    if client == "desktop":
        required |= set(DESKTOP_GUI_FIELDS)
    allowed = required | OPTIONAL_OBSERVATION_FIELDS
    keys = set(entry)
    if keys - allowed:
        fail("invalid_observation", "observation contains unexpected fields")
    missing = required - keys
    if client == "desktop" and missing & set(DESKTOP_GUI_FIELDS):
        fail("missing_gui_evidence", "Desktop GUI observation fields are required")
        missing -= set(DESKTOP_GUI_FIELDS)
    if missing:
        fail("invalid_observation", "observation is missing required fields")

    issue = entry.get("issue")
    if type(issue) is not int or issue != row["source_issue"]:
        fail("issue_mismatch", "evidence must reference the inventory row source issue")

    related = entry.get("related_issues")
    if "related_issues" in entry and (
        not isinstance(related, list)
        or any(type(item) is not int or item <= 0 for item in related)
    ):
        fail("invalid_observation", "related_issues must be positive integers")

    if entry.get("result") != "passed":
        fail("not_passed", "expected behavior was not verified as passed")
    if entry.get("expected_met") is not True:
        fail("expected_not_met", "evidence does not confirm the expected result")

    if client == "terminal":
        if entry.get("evidence_kind") != "real_terminal":
            fail("terminal_evidence_invalid", "terminal evidence must come from the normal terminal client")
        if entry.get("launch_path") != "normal_terminal_profile":
            fail("terminal_evidence_invalid", "terminal must start independently from the normal profile")
    else:
        if entry.get("evidence_kind") != "real_desktop_gui":
            fail("missing_gui_evidence", "Desktop requires real GUI evidence from the actual application")
        if entry.get("launch_path") not in ("finder", "dock"):
            fail("desktop_not_gui_launched", "Desktop must be launched from Finder or the Dock")
        if entry.get("gui_observed") is not True:
            fail("missing_gui_evidence", "Desktop GUI observation is required")
        if entry.get("shell_bootstrap") is not False:
            fail("desktop_shell_bootstrap", "Desktop must launch without shell bootstrap")
        if entry.get("app_window_observed") is not True:
            fail("missing_gui_evidence", "Desktop application window observation is required")

    expected_versions = TERMINAL_VERSIONS if client == "terminal" else DESKTOP_VERSIONS
    versions = entry.get("versions")
    if not isinstance(versions, dict):
        fail("invalid_observation", "versions must be an object")
    else:
        if set(versions) != set(expected_versions):
            fail("invalid_observation", "versions fields do not match the client surface")
        for key in expected_versions:
            value = versions.get(key)
            valid = _safe_label(value) if key in ("stack", "profile") else _safe_version(value)
            if not valid:
                fail("invalid_observation", "recorded " + key + " version or label is invalid")
            elif value != pin[key]:
                code = "profile_mismatch" if key == "profile" else "version_drift"
                fail(code, "recorded " + key + " differs from the pinned release")

    config_digest = entry.get("effective_config_digest")
    if not _safe_digest(config_digest):
        fail("invalid_observation", "effective configuration digest is invalid")
    elif config_digest != pin["effective_config_digest"]:
        fail("config_drift", "effective configuration differs from the pinned release")

    observed = entry.get("observed")
    if not isinstance(observed, str) or not observed.strip() or len(observed) > 4000:
        fail("invalid_observation", "observed result must be a short nonempty string")
    evidence = entry.get("evidence")
    if (
        not isinstance(evidence, list)
        or not evidence
        or len(evidence) > 64
        or any(not isinstance(item, str) or not item.strip() or len(item) > 500 for item in evidence)
    ):
        fail("invalid_observation", "evidence must be a nonempty list of short redacted references")

    if "cases" not in keys:
        fail("missing_outcome_coverage", "observed outcome cases are required")
    else:
        problems.extend(_evaluate_cases(entry, client, row))

    return problems


def check_evidence(document, *, fixture=False):
    """Validate one evidence document against the inventory and its pinned release."""
    if not isinstance(document, dict):
        raise EvidenceError("evidence must be a JSON object")
    required_top = {"schema_version", "inventory_version", "source", "pinned_release", "observations"}
    if set(document) != required_top:
        raise EvidenceError("evidence has missing or unexpected top-level fields")
    schema = document.get("schema_version")
    version = document.get("inventory_version")
    if type(schema) is not int or schema != EVIDENCE_SCHEMA_VERSION:
        raise EvidenceError("unsupported evidence schema")
    if type(version) is not int or version != INVENTORY_VERSION:
        raise EvidenceError("unsupported inventory version")
    source = document.get("source")
    if source not in ("live", "fixture"):
        raise EvidenceError("evidence source must be live or fixture")
    if fixture and source != "fixture":
        raise EvidenceError("fixture mode requires fixture evidence")
    pin = _validate_pin(document.get("pinned_release"))
    observations = document.get("observations")
    if not isinstance(observations, list):
        raise EvidenceError("observations must be a list")

    rows = {row["id"]: row for row in CAPABILITIES}
    rows_sorted = [rows[key] for key in sorted(rows)]
    gaps = []
    if not fixture and source == "fixture":
        gaps.append(
            _gap("<all>", "<both>", "fixture_evidence_not_live", "fixture evidence cannot establish live parity")
        )

    groups = defaultdict(list)
    for entry in observations:
        if not isinstance(entry, dict):
            gaps.append(_gap("<unknown>", "<unknown>", "invalid_observation", "observation must be an object"))
            continue
        capability = entry.get("capability")
        client = entry.get("client")
        if not isinstance(capability, str) or capability not in rows:
            gaps.append(
                _gap(
                    "<unknown>",
                    client if client in CLIENTS else "<unknown>",
                    "unknown_capability",
                    "capability is not in the inventory",
                )
            )
            continue
        if client not in CLIENTS:
            gaps.append(
                _gap(capability, "<unknown>", "unknown_client", "client must be terminal or desktop")
            )
            continue
        groups[(capability, client)].append(entry)

    statuses = {}
    observed_outcomes = {}
    for (capability, client), entries in groups.items():
        row = rows[capability]
        if len(entries) > 1:
            signatures = {json.dumps(entry, sort_keys=True, separators=(",", ":")) for entry in entries}
            code = "conflicting_evidence" if len(signatures) > 1 else "duplicate_evidence"
            detail = "multiple evidence records exist for one capability and client"
            gaps.append(_gap(capability, client, code, detail))
            statuses[(capability, client)] = "failed"
            continue
        problems = _evaluate_observation(entries[0], client, row, pin)
        if problems:
            statuses[(capability, client)] = "failed"
            for code, detail in problems:
                gaps.append(_gap(capability, client, code, detail))
        else:
            statuses[(capability, client)] = "passed"
        cases = entries[0].get("cases")
        if isinstance(cases, list):
            observed_outcomes[(capability, client)] = [
                {
                    "id": case.get("id") if _safe_label(case.get("id")) else "<invalid>",
                    "expected_outcome": case.get("expected_outcome")
                    if case.get("expected_outcome") in EXPECTED_OUTCOMES else "<invalid>",
                    "observed_outcome": case.get("observed_outcome")
                    if case.get("observed_outcome") in EXPECTED_OUTCOMES else "<invalid>",
                    "result": case.get("result") if case.get("result") in OBSERVATION_RESULTS
                    else "<invalid>",
                }
                for case in cases[:MAX_CASES]
                if isinstance(case, dict)
            ]

    for row in rows_sorted:
        for client in CLIENTS:
            key = (row["id"], client)
            if key not in groups:
                statuses[key] = "missing"
                gaps.append(
                    _gap(
                        row["id"],
                        client,
                        "missing_client_evidence",
                        "no evidence record for this capability and client",
                    )
                )

    gaps.sort(key=lambda item: (item["capability"], item["client"], item["code"], item["detail"]))

    capability_report = []
    for row in rows_sorted:
        capability_report.append(
            {
                "id": row["id"],
                "category": row["category"],
                "source_issue": row["source_issue"],
                "gap_owner": row["gap_owner"],
                "terminal": statuses.get((row["id"], "terminal"), "missing"),
                "desktop": statuses.get((row["id"], "desktop"), "missing"),
                "terminal_outcomes": observed_outcomes.get((row["id"], "terminal"), []),
                "desktop_outcomes": observed_outcomes.get((row["id"], "desktop"), []),
            }
        )

    rejected_fixture = not fixture and source == "fixture"
    coordination = {}
    for issue in COORDINATION_ISSUES:
        issue_rows = [row for row in rows_sorted if row["source_issue"] == issue]
        passed = bool(issue_rows) and not rejected_fixture and all(
            statuses.get((row["id"], client)) == "passed"
            for row in issue_rows
            for client in CLIENTS
        )
        coordination[str(issue)] = {
            "mode": "evidence_only",
            "capabilities": [row["id"] for row in issue_rows],
            "status": "passed" if passed else "failed",
        }

    gaps_codes = {gap["code"] for gap in gaps}
    recovery = []
    if gaps_codes & {"version_drift", "profile_mismatch", "config_drift"}:
        recovery.extend(
            [
                "Stop switching between clients and close active sessions on the drifted installation.",
                "Restore the single pinned release "
                + pin["stack"]
                + " and profile "
                + pin["profile"]
                + " using the approved staged update or retained rollback archive; do not continue work until all recorded versions match.",
                "Verify app, embedded runtime, CLI, stack and effective configuration again, then rerun this read-only checker with live evidence from both clients.",
            ]
        )
    if gaps_codes & {
        "missing_client_evidence",
        "missing_gui_evidence",
        "desktop_not_gui_launched",
        "desktop_shell_bootstrap",
        "terminal_evidence_invalid",
    }:
        recovery.append(
            "Capture independent live evidence in each client: the normal terminal profile and the real Desktop application launched from Finder or the Dock without shell bootstrap."
        )
    if gaps_codes & {"missing_outcome_coverage", "outcome_mismatch", "not_passed"}:
        recovery.append(
            "Record observed ordinary success plus denial, safe failure, recovery or preservation outcomes for each capability and client; a failing or mismatched case stays open until reproduced and fixed."
        )

    failed = bool(gaps)
    live_parity = not failed and not fixture and source == "live"
    report = {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "inventory_version": INVENTORY_VERSION,
        "scope": "fixture_validation" if fixture else "submitted_evidence",
        "status": "failed" if failed else "passed",
        "parity_established": live_parity,
        "pinned_release": pin,
        "capabilities": capability_report,
        "gaps": gaps,
        "coordination": coordination,
        "recovery": recovery,
        "not_established": list(NOT_ESTABLISHED)
        + (
            ["live_mac_terminal", "real_desktop_gui", "pinned_release_installed"]
            if fixture
            else []
        ),
        "note": (
            "Fixture validation only; no live terminal or Desktop GUI parity is established."
            if fixture
            else "Structural check of supplied evidence only; provenance, live behavior and release sign-off remain separate."
        ),
    }
    if fixture and failed:
        report["note"] = "The built-in parity fixture failed validation."
    return report


def _read_input(source):
    if str(source) == "-":
        data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    else:
        path = Path(source)
        with path.open("rb") as stream:
            data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise EvidenceError("evidence input is too large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise EvidenceError("evidence input must be UTF-8") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--inventory", action="store_true", help="print the versioned capability inventory")
    mode.add_argument(
        "--check-inventory",
        action="store_true",
        help="check repository inventory completeness",
    )
    mode.add_argument("--fixture", action="store_true", help="validate the built-in synthetic fixture")
    mode.add_argument(
        "--evidence",
        "--check",
        "--input",
        dest="evidence",
        type=Path,
        metavar="FILE",
        help="check a read-only parity evidence JSON file (or - for stdin)",
    )
    args = parser.parse_args(argv)

    if args.inventory:
        print(json.dumps(inventory(), indent=2, sort_keys=True))
        return 0
    if args.check_inventory:
        try:
            report = inventory_completeness(Path(__file__).resolve().parents[1])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            print(json.dumps({"status": "error"}, sort_keys=True))
            return 2
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["status"] == "passed" else 1
    if args.fixture:
        report = check_evidence(fixture_document(), fixture=True)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["status"] == "passed" else 1
    if args.evidence is None:
        parser.print_help(sys.stderr)
        return 2
    try:
        text = _read_input(args.evidence)
        document = load_evidence(text)
        report = check_evidence(document)
    except (OSError, EvidenceError, ValueError, RecursionError):
        parser.error("expected a readable schema-version 1 parity evidence record")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
