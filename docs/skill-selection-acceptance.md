# Skill-selection acceptance record ([#10](https://github.com/gr3enarr0w/opencode-stack/issues/10))

**Scope:** This record collects the observed evidence for local skill selection. It covers the six synthetic, catalog-aligned cases defined by the Node evaluator, not the exported `held-out` split. It does not estimate general effectiveness, and it does not replace the detailed method and provenance in [Build the skill dataset](how-to/skill-dataset.md).

**Status:** The recorded six-case checks passed for portions of the selections, with one missing hosted response and a separate long-allowance diagnostic. Native OpenCode loading, denial, stage reassessment and abstention evidence uses simulated upstreams.

## Recorded evidence

| Evidence | Observed result | Boundary |
| --- | --- | --- |
| Full changed and CLI suites | Passed with fixture providers; one Python skip | Recorded result for `./test.sh --changed main` and `./test.sh --cli`. The default suite skips the native context-session test without OPENCODE_CONTEXT_TEST_BINARY. It passed separately with OpenCode 2.6.7 and the local LiteLLM fixture. |
| Live local selection | Strands selected 3/6 exact sets; SkillRouter selected 1/6; literal-trigger baseline 1/6 retained | Local services on an isolated listener. Both SkillRouter weight pins were verified for this run. These are relevance-label results, not task outcomes. |
| Independent text checks through hosted Auto | Strands selections passed 5/6; literal-trigger selections passed 5/6; SkillRouter selections passed 4/6 | Same six catalog tasks. Each distinct query and ordered selection was executed once. One request produced no usable answer and is not counted as a pass. The new evidence exporter verified all receipts. |
| Separate diagnostic only | The missing response failed after a further 180-second retry, then passed separately with a 360-second allowance and 20,815 text bytes | Not part of the 5/6, 5/6 and 4/6 counts and not part of the once-per-selection main execution. The follow-up cannot establish the cause of the earlier failure. |

The original controls are retained: the literal-trigger baseline and the separate SkillRouter and Strands selection results remain in the record alongside the hosted text checks.

## Regression gaps

- **Synthetic size and scope.** Six cases are a regression set. The hosted results are text checks with an independent check, not a broad measurement of coding-task success, statistical uncertainty or performance on the exported `held-out` split.
- **Separated execution paths.** Native OpenCode loading, permission denial, stage reassessment, manual mention suppression, abstention and classifier outage recovery are exercised with fixture providers. The hosted Auto checks cover the six task outcomes separately and do not repeat those native permission and workflow assertions against hosted responses.
- **Missing response and timeouts.** One hosted request gave no usable answer. A further 180-second retry did not produce the result; a separate 360-second run passed. The automatic fixture suites do not cover this hosted latency allowance or assert recovery at that duration. The diagnostic pass does not change the main denominators.
- **Measurement detail.** No numeric prompt-size or latency observations for the hosted text checks are supplied in this record, and task success is not reported as a paired verified-success summary. Live selection is reported separately from hosted task checks.
- **Live dependencies.** Live local selection requires the local Strands listener and the SkillRouter service with both pinned weight files; the fixture-selector run checks selection plumbing instead. Receipt/export verification checks consistency and digests, not remote model identity.
- **Native test.** Set OPENCODE_CONTEXT_TEST_BINARY to a local OpenCode executable to include the context-session regression.

## Commands for review

Run from the repository root. The first two are the parent-run suite commands; the focused checks isolate the selection and evidence paths. None of these commands sends hosted inference.

```sh
./test.sh --changed main
./test.sh --cli
node --test gateway/opencode/plugins/local-skill-router/selector.test.mjs
node gateway/opencode/plugins/local-skill-router/evaluate.mjs --held-out --fixture
python3 -B -m unittest discover -s gateway -p test_skill_dataset.py
python3 -B -m unittest discover -s gateway -p test_score_skill_dataset.py
python3 -B -m unittest discover -s gateway -p test_compare_skill_selection.py
python3 -B gateway/opencode/test_skill_router_integration.py
```

`test_skill_router_integration.py` uses an installed OpenCode binary (`OPENCODE_TEST_BINARY`, defaulting to `~/.local/bin/opencode`), a fixture classifier and a simulated provider on loopback. The Node fixture command checks compound, hidden, unapproved, no-match and selection-metric behavior without a live classifier.

For a separately authorized live local comparison, with the local Strands and SkillRouter listeners available:

```sh
node gateway/opencode/plugins/local-skill-router/evaluate.mjs --held-out --skill-router
```

For pinned receipts and offline export verification, follow [Export and replay a pinned SkillRouter vs Strands evaluation](how-to/skill-dataset.md#export-and-replay-a-pinned-skillrouter-vs-strands-evaluation). The six-case live results above are not inputs to that exported-split replay. Hosted Auto task checks require separate authorization and are not part of the automatic suites.
