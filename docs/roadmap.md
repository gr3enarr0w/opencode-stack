# OpenCode development roadmap

[Issue #19](https://github.com/gr3enarr0w/opencode-stack/issues/19) tracks the remaining acceptance work as of 2026-12-26. All seven implementation PRs below are drafts. Review each issue against the [setup checklist](../gateway/CHECKLIST.md) and [verification matrix](reference/verification.md) before closure.

## Acceptance in progress

| Issue | PR | Verified | Remaining |
| --- | --- | --- | --- |
| #10 Skill selection | [#372](https://github.com/gr3enarr0w/opencode-stack/pull/372) | Six catalog tasks, with independent text checks and retained failures | Review selection evidence separately from a larger held-out evaluation |
| #13 Mac setup | [#376](https://github.com/gr3enarr0w/opencode-stack/pull/376) | Isolated fresh home, seven templates, provisioning and rollback | Verify actual service startup and Keychain access on a clean installation |
| #42 Upgrade and uninstall | [#371](https://github.com/gr3enarr0w/opencode-stack/pull/371) | Real launchd recovery, rollback and replacement with disposable jobs | Confirm upgrade behavior with a working installation |
| #43 Isolated trials | [#377](https://github.com/gr3enarr0w/opencode-stack/pull/377) | Native OpenCode and a disposable LiteLLM gateway with fixture upstream | Verify interrupted staging and adoption after cleanup changes |
| #53 Development roles | [#373](https://github.com/gr3enarr0w/opencode-stack/pull/373) | Four hosted controls in a copy of an existing checkout and path substitution refusal | Review scope and permission regressions |
| #91 GitHub reconciliation | [#374](https://github.com/gr3enarr0w/opencode-stack/pull/374) | Private tracker, verified closure, replay and preservation of an unrelated issue | Verify recovery from API denial and rate limits. Automatic writes remain disabled |
| #163 Delivery comparison | [#375](https://github.com/gr3enarr0w/opencode-stack/pull/375) | Eight matched task pairs, with 16/16 held-out checks and 9/16 primary checks passing originally | Validate alternative implementations and account for missing tier evidence |

## Dependencies

- #185 and #186 depend on methodology evidence from PERS-593. The 4,985-scenario release is available. First-family generation uses 95 development scenarios. Generation alone cannot select a framework.
- #209 depends on the independently trained decision model and verified within-tier selection.

Update #19 after the individual PRs land and outstanding acceptance decisions are recorded. Keep outstanding checks visible when a PR merges.
