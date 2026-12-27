# OpenCode development roadmap

[Issue #19](https://github.com/gr3enarr0w/opencode-stack/issues/19) tracks acceptance. Current main is `72c27d9` after PR #387. PRs #371 through #377 are merged and installed. Issues #10 and #53 are closed. Review the [setup checklist](../gateway/CHECKLIST.md) and [verification matrix](reference/verification.md) before closing issues.

## Acceptance snapshot

| Issue | PR | Verified | Remaining |
| --- | --- | --- | --- |
| #10 Skill selection | [#372](https://github.com/gr3enarr0w/opencode-stack/pull/372) | Receipt replay verified text outcomes of 5/6 for Strands, 5/6 for literal, and 4/6 for SkillRouter. Original miss retained. | No remaining evaluation checks recorded |
| #13 Mac setup | [#376](https://github.com/gr3enarr0w/opencode-stack/pull/376) | 84 isolated-home checks, positive and negative checks against a real gateway, and disposable `launchctl` checks | Full provisioning and fresh-device setup remain open; candidate #395 (2026-12-27) records 12 isolated tests and real security CRUD repeat cleanup passed, production wrapper syntax/references only |
| #42 Upgrade and uninstall | [#371](https://github.com/gr3enarr0w/opencode-stack/pull/371) | 20 real `launchctl` checks, including recovery after interruption, rollback, and uninstall | Existing-production upgrade and broader artifact ownership remain pending; candidate #396 (2026-12-27) passed 38 focused checks and real `launchctl` disposable upgrade, recovery, downgrade, uninstall, actual production not touched |
| #43 Isolated trials | [#377](https://github.com/gr3enarr0w/opencode-stack/pull/377) | Real trial on the installed build passed managed gateway, adoption, discard, rollback, and original-history checks with a fixture upstream | Isolated trial gateway provisioning and fresh Mac end-to-end checks remain pending; candidate #394 (2026-12-27) records actual Engram readback and quarantine plus fixture managed trials |
| #53 Development roles | [#373](https://github.com/gr3enarr0w/opencode-stack/pull/373) | Four hosted role controls passed, along with symlink refusal and cleanup | Merged permission tests passed with a working MCP control. New paths outside the offer require reconfiguration. |
| #91 GitHub reconciliation | [#374](https://github.com/gr3enarr0w/opencode-stack/pull/374) | Native reconciliation preview and recovery passed on the installed build. Private tracker replay passed | Checklist and roadmap updates remain manual. Automatic writes remain disabled |
| #163 Delivery comparison | [#375](https://github.com/gr3enarr0w/opencode-stack/pull/375) | 15/16 primary and 16/16 held-out checks. The follow-up fixed two parser false negatives and replay passed | A fresh pair passed 2/2 on both checks. Latency by role remains unknown in merged evidence. |

Open issues [#379](https://github.com/gr3enarr0w/opencode-stack/issues/379), [#383](https://github.com/gr3enarr0w/opencode-stack/issues/383), [#384](https://github.com/gr3enarr0w/opencode-stack/issues/384), and [#385](https://github.com/gr3enarr0w/opencode-stack/issues/385) remain pending in their linked issues; this reconciliation records no completion claim for them. Candidate evidence dated 2026-12-27 is recorded separately below and makes no merge, acceptance, or issue-closure claim.

## Pending candidate evidence dated 2026-12-27

These candidates are dated 2026-12-27 and separate from merged `72c27d9`; they record no merge, acceptance, or issue-closure claim. Parent runs checks.

| Issue | Candidate PR | Candidate evidence | Remaining |
| --- | --- | --- | --- |
| #43 Isolated trials | [#394](https://github.com/gr3enarr0w/opencode-stack/pull/394) | Actual Engram readback and quarantine passed, plus fixture managed trials | Isolated trial gateway provisioning and fresh Mac end-to-end checks remain pending |
| #13 Mac setup | [#395](https://github.com/gr3enarr0w/opencode-stack/pull/395) | 12 isolated tests and real security CRUD repeat cleanup passed; production wrapper syntax/references only | Full provisioning and fresh-device installation remain open |
| #42 Upgrade and uninstall | [#396](https://github.com/gr3enarr0w/opencode-stack/pull/396) | 38 focused checks and real `launchctl` disposable upgrade, recovery, downgrade, and uninstall passed; actual production not touched | Fresh-device installation and existing production upgrade remain pending |
| #91 GitHub reconciliation | [#388](https://github.com/gr3enarr0w/opencode-stack/pull/388) | Private synthetic GitHub checklist/roadmap replay passed, archived, opt-in only | Checklist and roadmap updates remain manual; automatic writes remain disabled |
| #163 Delivery comparison | [#389](https://github.com/gr3enarr0w/opencode-stack/pull/389) | Two live pairs correct with tier breakdown; third incomplete | Third pair remains incomplete |
| #379 | [#390](https://github.com/gr3enarr0w/opencode-stack/pull/390) | 29 migration tests passed | Fresh install remains open |
| #383 | [#391](https://github.com/gr3enarr0w/opencode-stack/pull/391) | Native delegation plus five hosted scenarios passed, including denial, advice, resume, worker, and interim pending text | Acceptance remains tracked in #383 |
| #384 | [#392](https://github.com/gr3enarr0w/opencode-stack/pull/392) | Contract only | Acceptance remains pending |
| #385 | [#393](https://github.com/gr3enarr0w/opencode-stack/pull/393) | 40 hosted synthetic text requests existing; structured 9/12 and bounded 10/12; no adapter justified | Acceptance remains pending |

Separately, [#13](https://github.com/gr3enarr0w/opencode-stack/issues/13) fresh-device setup and [#42](https://github.com/gr3enarr0w/opencode-stack/issues/42) existing-production upgrade remain pending.

## Dependencies

- #185 and #186 wait on PERS-593. The 4,985-scenario release is available. First-family generation uses 95 development scenarios. Generation alone cannot select a framework.
- #209 is tracked in PERS-679 and depends on the independently trained decision model and verified within-tier selection.

Update #19 as each remaining acceptance check is completed.
