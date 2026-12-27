# OpenCode development roadmap

[Issue #19](https://github.com/gr3enarr0w/opencode-stack/issues/19) tracks acceptance. PRs #371 through #377 are merged and installed. Issues #10 and #53 are closed. Review the [setup checklist](../gateway/CHECKLIST.md) and [verification matrix](reference/verification.md) before closing issues.

## Acceptance snapshot

| Issue | PR | Verified | Remaining |
| --- | --- | --- | --- |
| #10 Skill selection | [#372](https://github.com/gr3enarr0w/opencode-stack/pull/372) | Receipt replay verified text outcomes of 5/6 for Strands, 5/6 for literal, and 4/6 for SkillRouter. Original miss retained. | No remaining evaluation checks recorded |
| #13 Mac setup | [#376](https://github.com/gr3enarr0w/opencode-stack/pull/376) | 84 isolated-home checks, positive and negative checks against a real gateway, and disposable `launchctl` checks | Fresh Keychain and full provisioning |
| #42 Upgrade and uninstall | [#371](https://github.com/gr3enarr0w/opencode-stack/pull/371) | 20 real `launchctl` checks, including recovery after interruption, rollback, and uninstall | Full production service upgrade and broader artifact ownership |
| #43 Isolated trials | [#377](https://github.com/gr3enarr0w/opencode-stack/pull/377) | Real trial on the installed build passed managed gateway, adoption, discard, rollback, and original-history checks with a fixture upstream | Separate fresh Engram not provisioned |
| #53 Development roles | [#373](https://github.com/gr3enarr0w/opencode-stack/pull/373) | Four hosted role controls passed, along with symlink refusal and cleanup | Merged permission tests passed with a working MCP control. New paths outside the offer require reconfiguration. |
| #91 GitHub reconciliation | [#374](https://github.com/gr3enarr0w/opencode-stack/pull/374) | Native reconciliation preview and recovery passed on the installed build. Private tracker replay passed | Checklist and roadmap updates remain manual. Automatic writes remain disabled |
| #163 Delivery comparison | [#375](https://github.com/gr3enarr0w/opencode-stack/pull/375) | 15/16 primary and 16/16 held-out checks. The follow-up fixed two parser false negatives and replay passed | A fresh pair passed 2/2 on both checks. Tier usage and latency by role remain unknown. |

## Dependencies

- #185 and #186 depend on methodology evidence from PERS-593. The 4,985-scenario release is available. First-family generation uses 95 development scenarios. Generation alone cannot select a framework.
- #209 depends on the independently trained decision model and verified within-tier selection.

Update #19 as each remaining acceptance check is completed.
