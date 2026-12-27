# OpenCode development roadmap

[Issue #19](https://github.com/gr3enarr0w/opencode-stack/issues/19) tracks acceptance. Snapshot at `c28ddf0` after PR #411. PRs #388–#397 and #404–#411 are merged. Draft PR #311 is not an issue. Issue #398 is complete: its real, unmodified agent-prompt graph generated text but did not edit the synthetic repository; see [orchestration PR #303](https://github.com/gr3enarr0w/orchestration/pull/303), merged into `track-f/intent-reviewer-milestone`. Review the [setup checklist](../gateway/CHECKLIST.md) and [verification matrix](reference/verification.md) before closing issues.

For merged #388–#397, all three combined suites passed on OpenCode 2.6.7 with 1,636 automated checks plus CLI scenarios. Separate live checks covered Strands, disposable Engram, disposable `launchctl` services, isolated Keychain operations and the installed worker handoff. The live provider comparison in #163 stopped before pair three completed; #407 later recorded eight matched hosted pairs for #163.

## Open issues

Open issues:

| Issue | Scope |
| --- | --- |
| [#13](https://github.com/gr3enarr0w/opencode-stack/issues/13) | Provide a one-command macOS setup and reversible OpenCode migration |
| [#19](https://github.com/gr3enarr0w/opencode-stack/issues/19) | Development roadmap for the personal OpenCode stack |
| [#43](https://github.com/gr3enarr0w/opencode-stack/issues/43) | Let users try the stack before replacing an existing OpenCode installation on macOS |
| [#91](https://github.com/gr3enarr0w/opencode-stack/issues/91) | Reconcile the full issue tracker in OpenCode after every PR merge and before new work |
| [#185](https://github.com/gr3enarr0w/opencode-stack/issues/185) | Local development 1 — Make BMAD and OpenSpec available in a clean OpenCode checkout |
| [#186](https://github.com/gr3enarr0w/opencode-stack/issues/186) | Local development 2 — Check OpenSpec first and use BMAD to resolve unclear requirements |
| [#383](https://github.com/gr3enarr0w/opencode-stack/issues/383) | Orchestrator — Distinguish routine delegation from escalation and recovery |
| [#384](https://github.com/gr3enarr0w/opencode-stack/issues/384) | Orchestrator — Define a preparation-only integration with agent-prompt |
| [#385](https://github.com/gr3enarr0w/opencode-stack/issues/385) | Orchestrator — Evaluate prompt improvements independently of model changes |
| [#399](https://github.com/gr3enarr0w/opencode-stack/issues/399) | Expose real preparation without dispatch |
| [#400](https://github.com/gr3enarr0w/opencode-stack/issues/400) | Let Orchestrator decide whether to use agent-prompt |
| [#402](https://github.com/gr3enarr0w/opencode-stack/issues/402) | Run matched real systems with resumable evidence |
| [#403](https://github.com/gr3enarr0w/opencode-stack/issues/403) | Size and score autonomous delivery independently |

## Merged evidence

Merged evidence and issue status:

| Issue | Merged PRs | Verified | Remaining |
| --- | --- | --- | --- |
| #13 Mac setup | #376, #395, #410 | 84 isolated-home checks, real gateway checks, disposable `launchctl` checks, 12 isolated tests, real security CRUD repeat cleanup, and the generated login Keychain wrapper in a disposable Mac account | Full provisioning and fresh-device setup remain open |
| #42 Upgrade and uninstall (closed) | #371, #396, #404 | 20 real `launchctl` checks, 38 focused checks, real disposable upgrade, recovery, downgrade, uninstall and retained artifacts; actual production not touched | Live production upgrade is not claimed |
| #43 Isolated trials (open) | #377, #394, #405 | Managed gateway, adoption, discard, rollback and original-history checks; actual Engram readback and quarantine; fixture managed trials; managed isolated trials exposed in the macOS setup preview | Isolated trial gateway provisioning, fresh Mac end-to-end checks and the automatic installer handoff remain open |
| #91 GitHub reconciliation | #374, #388, #406 | Native preview and recovery; private synthetic checklist/roadmap replay; consecutive merges and replay exercised | Wider merge sequence remains; checklist and roadmap updates remain manual and automatic writes remain disabled |
| #163 Delivery comparison (closed) | #375, #389, #407 | 15/16 primary and 16/16 held-out checks; two live pairs with tier breakdown; #407 completed eight matched hosted pairs at 8/8 per mode first-pass and held-out, only Simple/Medium, direct 4298 vs orchestration output 15836 | Per-role times are in the PR; no savings claim |
| #379 Orchestrator acceptance (closed) | #390 | 29 migration tests; hosted direct and delegated checks recorded in [orchestrator acceptance](reference/orchestrator-acceptance.md) |
| #383 (open) | #391, #408 | Both policies requested advice only for conflicting evidence. No demonstrated improvement. Broader role and tier coverage is missing. |
| #384 | #392 | Contract only | Acceptance remains pending; the next prompt evaluation must exercise actual agent-prompt with #384 and #385 |
| #385 | #393 | 40 hosted synthetic text requests; structured 9/12 and bounded 10/12; no adapter justified | The previous text pilot did not test the integration; the next evaluation must exercise actual agent-prompt |

#401 is closed; its blind task setup merged as #409. Merged #411 verified direct and delegated work in one Orchestrator session. #379 is closed, as are #42 and #163.

## Dependencies

#383 remains open. Both policies requested advice only for conflicting evidence, with no demonstrated improvement and insufficient broader role/tier coverage.

- #185 and #186 wait on PERS-593. Seed 593 covers 50 families and 250 scenarios in the first round, with adaptive stopping over the 4,985-scenario dataset. Generation alone cannot select a framework.

Update #19 as each remaining acceptance check is completed.
