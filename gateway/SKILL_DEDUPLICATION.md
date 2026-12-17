# Developer skills deduplication

The catalog review uses the [developer workflow map](DEVELOPER_WORKFLOW_RESEARCH.md) and the full pinned inventories. The original estimate of about 4,300 relevant definitions was a sampling range. The review starts with the full inventory so relevant entries outside the sample can still be found.

## Duplicate groups

[Confirmed groups](SKILL_DEDUP_GROUPS.csv) contains 70 retained workflow routes and 75 source aliases or package variants. Each row names the retained source, the alternate source, and the evidence. The route view keeps alternate names available for search and records distinct supporting files separately. The review does not install packages or change the live catalog.

- **Documentation.** Keep Anthropic's doc-coauthoring workflow for collaborative drafting and reader testing. Its aggregate copy adds an example around the same workflow. Keep OpenAPI authoring separate because it produces a machine-readable contract. Within that duplicate group, retain the dedicated OpenAPI workflow with schema structure, design-first and code-first patterns, and worked examples. [OpenAPI specification](https://spec.openapis.org/oas/latest.html)
- **Accessibility.** Keep the dedicated WCAG 2.2 audit workflow with explicit conformance levels, manual widget checks, and remediation examples. Screen-reader testing and accessible implementation remain separate routes because they deliver different evidence or changes. [WCAG 2.2](https://www.w3.org/TR/WCAG22/)
- **Product work.** Consolidate the two product-marketing context writers. The retained version recognizes the former context filename and requires source evidence for claims.

## Review evidence

| File | Contents |
| --- | --- |
| [Catalog review](SKILL_CATALOG_REVIEW.csv) | 5,821 inventory entries with capability, source, and review status. This includes 832 service connectors, 59 installed entries, and three standalone examples. |
| [Deduplication evidence](SKILL_DEDUPLICATION.csv) | Full-body comparisons, support-file matches, publisher aliases, and leads for functional equivalence. 4,879 eligible full definitions were compared. |
| [Local Strands results](SKILL_STRANDS_REVIEW.csv) | Model decisions about whether two skills produce the same result with the same inputs and prerequisites. Candidate generation uses names, descriptions and shared passages. A possible match needs source evidence before consolidation. |
| [Focused workflow comparisons](SKILL_OVERLAP_DECISIONS.csv) | Luna-assisted comparisons identifying overlapping purposes and explaining when specialists should remain available. |

Identity checks compare full workflow bodies and tracked support files. Near-duplicate comparisons use local Strands. For proposed merges, the pair is presented in both orders and the workflow and package evidence remains available. An applicable industry-standard workflow only determines which source to retain when the skills are genuinely equivalent. A standard name in a description alone does not establish that the skill follows it.

## Local Strands comparison

Strands Decider 2B ran through the local Ollama endpoint. It passed four positive and negative controls in both input orders in each run. Across 291 candidate pairs it judged 187 as possible equivalents, 80 as different workflows, and 24 as unclear. Candidate pairs were drawn from title, description, shared text, and Luna review evidence. Possible equivalents remain review leads unless the confirmed groups document body identity, publisher aliasing, declared mirror provenance with agreement in both orders, or substantive source comparison.

## Scope still under review

The review has 3,958 entries with a provisional subcategory. Of these, 951 have competing or weak category cues. Another 967 workflow definitions need a category judgment. These flags preserve candidates whose purpose cannot be decided reliably from their current indexing cues. They should not be interpreted as exclusions. The Strands comparisons cover identified candidate pairs and do not prove that all semantic duplicates in the inventory have been found.

## Full per-skill Strands pass

[Per-skill decisions](SKILL_STRANDS_PER_SKILL.csv) contains one successful local Strands Decider 2B judgment for each of the 4,807 remaining candidates. Each question gave Strands the focal skill and five plausible peers from the inventory. Names, workflow descriptions and capability cues retrieved the shortlist. Strands made the similarity choice.

| Result | Skills |
| --- | ---: |
| Possible match | 436 |
| No match among the five candidates checked | 4,332 |
| Unclear | 39 |
| Total | 4,807 |

The 436 possible matches represent 402 distinct pairs. In 34 pairs, each skill independently nominated the other. These are leads for the duplicate groups. The scan compared each focal skill with a shortlist and did not test every possible pair. No live skill installation or removal was performed.

## Unclear and possible-duplicate follow-up

The [proposed catalog](SKILL_PROPOSED_CATALOG.csv) had 4,731 entries before applying tool preferences. This pass removed 70 redundant routes and moved six independently listed skills to their existing parent packages as linked resources. The [removal ledger](SKILL_CATALOG_REMOVALS.csv) names the retained workflow for each of the 76 affected entries. Source packages and the live catalog remain available.

The [39 unclear entry decisions](SKILL_UNCLEAR_DECISIONS.csv) distinguish duplicate workflows from different programming languages, outputs, tooling and acceptance checks. The [402 possible-pair decisions](SKILL_DUPLICATE_DECISIONS.csv) include the explicit local Strands comparison, source evidence, and the resulting disposition. Sixty-four pairs converge on a common route, 306 remain distinct, and Strands abstained on the remaining 32. Sixty of the 75 affirmative Strands verdicts result in consolidation. The other 15 name distinct prerequisites, outputs or platforms. Affirmative verdicts establish equivalence without a second manual evidence threshold. One removed route can resolve more than one pair.

- **Terraform.** ECC's consolidated generic workflow covers Terraform and OpenTofu, module structure, remote state, provider pins, and a gated plan/apply. Provider, migration, and reusable module specialists remain available. [Terraform module practices](https://developer.hashicorp.com/terraform/language/modules/develop)
- **Review.** Keep the dedicated PR review that checks design, behavior, and tests. The overlapping aggregate variant can supply reporting examples. [Google engineering review practices](https://google.github.io/eng-practices/review/reviewer/looking-for.html)
- **Reference resources.** The design parent already links the five UI styles. The Qdrant scaling package already links the tenant-isolation child. Both routes retain access to the original resource files. [Agent Skills package structure](https://agentskills.io/specification)

## Tool scope

The proposed catalog had **4,379 entries** after applying the preferences in [the tool scope](SKILL_CATALOG_TOOL_SCOPE.json). The [exclusion ledger](SKILL_CATALOG_TOOL_EXCLUSIONS.csv) records 201 entries tied by name to unused tools and 151 other Azure and Google Cloud entries. The three Azure App Configuration SDK skills remain in the proposal. The pinned inventory yielded no dedicated Google Firebase Remote Config counterpart. AWS, OpenShift, shared Kubernetes tooling, and Google Workspace are outside these exclusions.

The domain review excludes another **238 distinct entries** from the seven named groups. Group counts overlap. The same exclusion ledger records the affected sources and groups. The proposed catalog now contains **4,141 entries**.

The ledger marks the 102 SEO, outreach, and growth entries as deferred for another catalog. Their source identifiers remain available for reuse.

The next scope review removed 157 distinct entries, including 25 geospatial, weather and scientific data skills deferred for reuse. Two of those geospatial entries also matched specialized file-format checks. It kept OpenClaw and the existing OpenCode route, Google Workspace, Ollama, Hugging Face, all 17 other hosting entries, and the 13 non-geospatial file-format checks in the review group. The local proposal now has **3,984 entries**.

## Complete review group list

The [group summary](SKILL_CATALOG_REVIEW_GROUPS.md) and [per-skill table](SKILL_CATALOG_REVIEW_GROUPS.csv) reconcile all 3,984 proposed entries across 103 primary groups. The per-skill table retains the original workflow labels and earlier review tags. Local Strands reviewed pinned source excerpts where the original labels and descriptions were insufficient.
