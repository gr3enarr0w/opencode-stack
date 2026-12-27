# Hosted delivery acceptance for #163

The manual driver uses OpenCode with the installed Auto gateway. Each task gets a separate project and client state for direct and orchestrated delivery. The task checks parse Python syntax or compare trusted fixtures. They never execute model-generated Python.

The manual run uses provider access and may consume credits. Set OPENCODE_GATEWAY_KEY through the local credential mechanism and use a private output directory. Keep the key out of command arguments.

```sh
python3 -B gateway/opencode/hosted_delivery_adapter.py --opt-in-live --timeout 180 --output "$OUTPUT/new-report.json"
```

Run the offline adapter regressions without a gateway or credentials.

```sh
python3 -B -m unittest discover -s gateway/opencode -p test_hosted_delivery_adapter_feedback.py
```

## Observations on 2026-12-26

For the manual comparison, the operator ran each matched pair through HostedAutoRunner and run_comparison with OpenCode 2.6.7. Up to three tasks ran concurrently. The adapter's CLI runs the same task catalog.

| Run | Primary checks | Held-out checks |
| --- | --- | --- |
| Initial hosted comparison | 9/16 | 16/16 |
| Separate saved syntax samples from four follow-up pairs, checked offline after refinement | 8/8 | 8/8 |
| Fresh hosted comparison after refinement | 15/16 | 16/16 |

In the fresh run all eight direct executions reported unused delegation and all eight orchestrated executions reported completed delegation. Direct delivery passed 8/8 primary checks and orchestration passed 7/8. The orchestrated flags parser missed the flags-ast criterion. No source was retained from that run, so the cause remains undetermined. Do not infer that a rejected implementation was incorrect solely from its syntax.

The checks recognize selected equivalent implementations and retain known defect controls. They cannot establish semantic equivalence in general. The runs used different generated responses, so the change in totals cannot be attributed solely to the checks. Scenario names identify task fixtures. They do not establish that an actual escalation, approval denial or recovery occurred. Tier, latency by responsibility and cost remain unsupported without matched usage records.

## Parser follow-up

A separate manual hosted pair reproduced two false negatives. One parser checked the length and first element of a split list. The other checked the separator, name and remaining value after partitioning. Both met the task requirements. The revised syntax check accepted both saved examples and the eight earlier samples. The negative controls still rejected incomplete validation.

A fresh hosted pair then passed 2/2 primary and 2/2 held-out checks. The direct run stayed direct and the orchestrated run completed delegation. These are separate observations. The original 15/16 result stands because the original missed response was unavailable for replay.
