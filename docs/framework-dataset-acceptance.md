# Framework-agnostic dataset acceptance record

**Status:** grouped-v1 dataset checks passed on Forge (2026-12-25). The 250-scenario pilot has **not** been selected or accepted. This record distinguishes verified grouped-v1 evidence from work still required before pilot acceptance.

**Scope:** Framework-agnostic software development evaluation dataset. Verification here concerns dataset integrity and protocol controls. It does not evaluate or select a development methodology, framework, or orchestration strategy.

## Verified evidence

The grouped export was rerun offline in a private temporary directory on Forge, then checked with `check_groups.py`. The manifest, input scenarios, organizer events, and splits were byte-identical to `grouped-v1`. This establishes deterministic grouped export only; it does not establish deterministic source authoring.

| Area | Evidence |
|---|---|
| Group validator | `check_groups.py` for `grouped-v1` passed all hash checks. |
| Join integrity | Same-UID join verified across 4,985 input records, split, and organizer events. |
| Group structure | 997 five-step projects across 50 templates; 2,472 previous links verified. |
| Cross-group duplication | Zero cross-group exact normalized request/fact duplicates. |
| Data origin | Synthetic only. |
| Skipped projects | IDs 61, 561, and 701. |

### Artifact hashes

| Artifact | SHA-256 |
|---|---|
| Grouped manifest | `67ab508754f6b1b44086246ef628b9c0c09a191a464d6940ca7ca2d6bea0b24b` |
| Source `blind.jsonl` | `80520607e68b9173ef8302d0a2bd63e09142ecee74a89d62b0092ddb4b0f496f` |
| `pilot.py` | `51891723829ca8ceda0e9cb27e9fd67816f77d9ed41485aa1719350c5bb5878c` |

### Partition labels and intended meaning

| Label | Recorded status |
|---|---|
| 2,990 "training" label | Calibration folds only; this is **not** training permission. |
| 495 development | Development partition. |
| 500 held-out | Held-out evaluation partition. |
| 500 future | Future evaluation partition. |
| 500 unseen-domain | Unseen-domain evaluation partition. |

### Evaluation and isolation controls

- Future scoring uses only the fifth step, with the four previous steps as context.
- A participant receives only one assigned `input/scenarios.jsonl` row per turn in isolation.
- Organizer events are revealed only according to protocol.
- `blind.jsonl` contains proof keys and must never be exposed.
- Prior reviewers saw source samples.

## Gaps and non-claims

The verified checks do **not** establish the following:

- **No 250-scenario pilot selected.** No pilot selection, frozen protocol, or pilot manifest is established by this record.
- **No external redistribution rights established.** Legal/licensing basis for external redistribution of source or derived material has not been demonstrated.
- **No final pilot acceptance or independent review outcome.** Prior reviewers seeing source samples is exposure history, not pilot review approval.
- **No demonstrated alternative-outcome validation.** Acceptance of multiple valid outcomes is not evidenced here.
- **No documented invalid-state-transition detection.** Transition validity checks beyond verified links are not evidenced.
- **No leaked-answer detection result.** Beyond proof-key handling requirements, leaked-answer testing is not evidenced.
- **Duplicate coverage is limited.** Only zero cross-group exact normalized request/fact duplicates is verified; near-duplicate, semantic-similarity, and related-example partition-crossing checks are not evidenced.
- **No deterministic regeneration run recorded here.** Artifact hashes and `pilot.py` hash are recorded, but a verified regeneration comparison is not reported.
- **No statistical quality, difficulty calibration, bias, distribution, or contamination analysis reported here.**
- **No production scale decision.** Plans or estimates for 10,000+ / 100,000+ scenarios are not established.

## Pilot acceptance checklist

Complete and record evidence for each item before accepting the 250-scenario pilot.

- [ ] Freeze the evaluation, scoring, event-revelation, and participant-isolation protocol **before** selecting the 250 scenarios.
- [ ] Once the protocol is frozen, choose the closest justified pilot size to 250 while keeping families/templates/related scenarios intact; do not split families merely to reach exactly 250.
- [ ] Preserve partition semantics: calibration-only (2,990 "training" label), 495 development, 500 held-out future, 500 held-out unseen-domain. Do not treat the calibration folds as training permission.
- [ ] Record the selected pilot manifest and hashes; use pilot-specific checks for the selection. `check_groups.py` hardcodes 4,985 records and applies only to the full corpus.
- [ ] Confirm future scoring uses only the fifth step with the four previous steps as context.
- [ ] Demonstrate deterministic regeneration from recorded artifacts/utilities and compare outputs by hash.
- [ ] Demonstrate acceptable alternative valid outcomes and detection of invalid state transitions.
- [ ] Demonstrate detection of leaked answers, proof keys, organizer-only events, and related examples crossing partitions. Never expose `blind.jsonl` proof keys.
- [ ] Complete near-duplicate, semantic-similarity, leakage, source-contamination, bias, distribution, difficulty, and quality analyses; record unresolved cases.
- [ ] Resolve redistribution rights and document limitations from prior reviewer exposure to source samples; keep restricted data, identifiers, and evaluation answers out of public artifacts.
- [ ] Maintain synthetic-only provenance and distinguish original, transformed, augmented, and fully synthetic records.
- [ ] Record independent validation review findings and sign-off, including any unresolved ambiguities.
- [ ] Defer production generation and the scale decision until the pilot passes validation.
