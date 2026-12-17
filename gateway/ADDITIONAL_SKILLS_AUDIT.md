# Additional upstream skills audit

Pinned December 16, 2026. The [complete skill index](ADDITIONAL_SKILLS_INDEX.csv) contains a row for every tracked definition in scope. It links to the exact file and records what was checked, overlap evidence, a disposition, and its rationale.

| Repository | Pinned revision | Definitions | Scope |
| --- | --- | ---: | --- |
| [affaan-m/ECC](https://github.com/affaan-m/ECC/tree/bf100d562a6643406a67a0ec3c63a6b68058112f) | `bf100d562a66` | **328** | Canonical skills/ only. Translations and compatibility copies are outside this count. |
| [sickn33/agentic-awesome-skills](https://github.com/sickn33/agentic-awesome-skills/tree/2c1b87b3dadfb3812e0b2b2f3d61d88e0a066b72) | `2c1b87b3dadf` | **3,825** | 3,720 top-level and 105 nested canonical definitions. Plugin packaging paths are counted separately. |
| [ComposioHQ/awesome-claude-skills](https://github.com/ComposioHQ/awesome-claude-skills/tree/be2a406907dbc61b73e6827ded415c96139d13a2) | `be2a406907db` | **864** | 832 connector definitions, 31 other workflows, and one template. |
| [wshobson/agents](https://github.com/wshobson/agents/tree/ec7a90c03fcb6a453bf79e14de611b23d04c1c53) | `ec7a90c03fcb` | **186** | Definitions under plugins/. Agents and commands are separate. |
| [mattpocock/skills](https://github.com/mattpocock/skills/tree/0cf239c83ccd814b53e8d526dd7bef0e9a49aca3) | `0cf239c83ccd` | **39** | Engineering, productivity, misc, and in-progress skills. |
| [VoltAgent/claude-code-skills](https://github.com/VoltAgent/claude-code-skills/tree/5bf3e6921d9067e6245488203f15d9c342c04844) | `5bf3e6921d90` | **0** | Publisher directory. No hosted skill definitions. |
| **Total** | | **5,242** | Five repositories that ship skill definitions, plus the VoltAgent directory. |

## What to try first

| Skill | Suggested action | Reason |
| --- | --- | --- |
| [screen-reader-testing](https://github.com/wshobson/agents/blob/ec7a90c03fcb6a453bf79e14de611b23d04c1c53/plugins/accessibility-compliance/skills/screen-reader-testing/SKILL.md) | Pilot | Adds manual VoiceOver and NVDA coverage beyond the existing browser smoke tests. Requires the target platform and an actual assistive-technology pass. |
| [slo-implementation](https://github.com/wshobson/agents/blob/ec7a90c03fcb6a453bf79e14de611b23d04c1c53/plugins/observability-monitoring/skills/slo-implementation/SKILL.md) | Pilot | Adds measurable SLIs, error budgets, and burn-rate alerts to the existing incident and rollout workflows. Keep proposed targets separate from approved targets. |
| [mcp-dependency-review](https://github.com/affaan-m/ECC/blob/bf100d562a6643406a67a0ec3c63a6b68058112f/skills/mcp-dependency-review/SKILL.md) | Pilot | Adds a static intake check for mutable MCP packages and repositories. Map its file inventory to OpenCode and keep verification read-only. |
| [pptx-quality-gates](https://github.com/wshobson/agents/blob/ec7a90c03fcb6a453bf79e14de611b23d04c1c53/plugins/pptx-deck-creation/skills/pptx-quality-gates/SKILL.md) | Adapt before pilot | Adds slide geometry, editability, and accessibility checks. Keep or replace the sibling package-validation dependency. |
| [domain-modeling](https://github.com/mattpocock/skills/blob/0cf239c83ccd814b53e8d526dd7bef0e9a49aca3/skills/engineering/domain-modeling/SKILL.md) | Pilot | Captures agreed domain terms and checks them against code. Complements technical specs and ADRs. Scope glossary edits to the user's request. |
| [skill-security-audit](https://github.com/sickn33/agentic-awesome-skills/blob/2c1b87b3dadfb3812e0b2b2f3d61d88e0a066b72/skills/skill-security-audit/SKILL.md) | Pilot | Adds a read-only intake audit for third-party skills and integrations, including credential and data-flow review and an isolated verification plan. |
| [pre-release-review](https://github.com/sickn33/agentic-awesome-skills/blob/2c1b87b3dadfb3812e0b2b2f3d61d88e0a066b72/skills/pre-release-review/SKILL.md) | Pilot | A release-diff gate covering schema, queue, configuration, and contract changes. Complements deployment planning. Keep it read-only. |
| [instructree](https://github.com/sickn33/agentic-awesome-skills/blob/2c1b87b3dadfb3812e0b2b2f3d61d88e0a066b72/skills/instructree/SKILL.md) | Adapt before pilot | Adds instruction scope and import graph inspection. Pin the runner and check OpenCode scope rules on a small fixture. |
| [improve-codebase-architecture](https://github.com/mattpocock/skills/blob/0cf239c83ccd814b53e8d526dd7bef0e9a49aca3/skills/engineering/improve-codebase-architecture/SKILL.md) | Adapt before pilot | Distinct seam and module-depth review. Adapt the subagent handoff, local browser preview, and requested documentation edits to OpenCode. |
| [agent-architecture-audit](https://github.com/affaan-m/ECC/blob/bf100d562a6643406a67a0ec3c63a6b68058112f/skills/agent-architecture-audit/SKILL.md) | Adapt before pilot | Separates host, model, tool, context, and recovery problems. Use as an explicit diagnostic and narrow the automatic trigger. |
| [langsmith-fetch](https://github.com/ComposioHQ/awesome-claude-skills/blob/be2a406907dbc61b73e6827ded415c96139d13a2/langsmith-fetch/SKILL.md) | Adapt before use | Uses a dependency and a setup path that can expose a credential. Scope trace reads to authorized inputs, keep secrets out of output, and inspect export contents. |

## Overlap and distribution

- Compared primary instructions with the 59 installed OpenCode skills and the pinned definitions from the first audit. Found 18 entries with an installed identifier, 2 with byte-identical installed instructions, and 6 exact matches against the first audit. These count occurrences. A byte match covers the instruction file, while support files may differ.
- Found 0 exact-content groups and 171 repeated IDs within the additional collections. A repeated ID signals a comparison to make. It does not establish equivalent behavior.
- ECC tracks 764 additional SKILL.md files outside skills/, including translated docs and host-specific adaptations. At least 145 of those match a canonical definition byte for byte. The per-skill index covers the 328 canonical definitions.
- Agentic Awesome Skills tracks 8,273 additional plugin definitions. An independent Git-blob comparison found 7,483 identical to the matching canonical path, 782 different, and 8 with no same-relative canonical file. Those packaging paths are outside the per-skill index. Review imported skills against their individual source and terms. VoltAgent serves as a directory for locating originals.
- All 832 Composio connector guides are integration candidates. Check the chosen connector and its action permissions before making it available.

## Review method and limits

- Statically read every primary instruction, checked metadata and references into the pinned tree, counted supporting paths, and compared IDs and exact content. 36 definitions have targeted manual findings recorded in the index.
- External URLs, supporting scripts, runtime behavior, authorization, and redistribution terms were not verified for every definition. The cue columns describe what the text mentions. A flagged cue is a reason to inspect the workflow before adopting it.
- No upstream scripts were executed. The installed catalog, configuration, and permissions were left untouched.

## Dispositions

| Disposition | Definitions |
| --- | ---: |
| Explicit use only | 1,958 |
| Project candidate | 1,919 |
| Integration only | 833 |
| Check references | 217 |
| Reference only | 130 |
| Keep with parent | 105 |
| Adapt for OpenCode | 32 |
| Compare overlap | 20 |
| Project only | 7 |
| Pilot | 6 |
| Adapt before pilot | 4 |
| Adapt before use | 3 |
| Use prior review | 3 |
| Keep installed alternative | 2 |
| Keep installed copy | 2 |
| Template only | 1 |
