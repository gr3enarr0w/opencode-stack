# Compare migration policy

Use `python3 gateway/migration_parity.py expected.json observed.json` on two private snapshots. The tool prints changed categories only. Exit 0 means equal, 1 means drift, and 2 means invalid input. Keep snapshots outside the repository. Omit private settings and credentials before saving.

Each document contains a `client` object with the public OpenCode model settings and a `gateway` object with the effective tier assignments, one-hop fallback map, Medium provider target, effort choices, worker and lead grants and reply ceilings. See the synthetic example in `gateway/test_migration_parity.py`. Use the approved policy for the particular installation as the reference. During a deployment, read observed limits and compaction from the active client, compare grants to authenticated discovery and collect the remaining fields from the running release's route definitions. The comparison does not contact servers or exercise inference.

## Acceptance evidence

The December 30 migration audit detected the synthetic 8,192 output cap and empty fallback map. The restored Mac and Forge snapshots matched the sample policy. Authenticated discovery returned Auto for workers and Sol and Astra for leads. Direct requests for internal fallback targets were denied.

The separate Forge gateway repository at revision 61cd55a ran 70 offline checks on both hosts. Its test_failover, test_parity, test_disconnect and test_output_budget modules exercise the four mappings, disconnection after stream completion, tool continuation, cancellation, account isolation and recovery, cache counters and unknown billing. These fixture checks require that gateway checkout. They must not make provider calls. Claude is limited to text consultations. The OpenCode Go fallback inherits the Medium account billing policy.

A live OpenCode worker completed multiple tool turns after activation. Genuine provider outages, revoked production credentials, balance consumption and a sustained 32,000-token response were not tested. Keep those distinctions in the two-host acceptance record.
