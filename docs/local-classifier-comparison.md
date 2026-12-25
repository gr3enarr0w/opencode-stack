# Local classifier comparison

Run `python3 gateway/compare_local_classifiers.py --model strands-decider:2b-nvfp4 --model OTHER_LOCAL_MODEL` against a running SystemOne-compatible local server. Use `--endpoint http://127.0.0.1:PORT/v1/systemone` to choose a different loopback server. Requests are restricted to loopback, do not follow redirects, and do not use proxy settings. This command makes inference calls only when explicitly invoked. It does not change routing, configuration, or memory.

An unscored readiness request checks the choice protocol before sending any evaluation prompts. A failed probe skips that candidate. Two existing calibration prompts provide examples of multistep reasoning (`reversal-dedup`) and a settled implementation (`visible-adjustments`, labeled medium). Their answer keys are excluded.

The small synthetic development set labels greetings simple, short summaries and settled multi-file implementations medium, difficult interactions complex, and proofs or unresolved architectural decisions reasoning. Spreadsheet creation selects the spreadsheet skill, greetings select none. Explicit future rules are persistent preferences while one-response instructions are temporary. Matched rule pairs also cover duplicate, contradictory, and narrower exception relationships. These labels are illustrative judgments, not a representative benchmark. Accuracy and coverage apply only to this set and do not establish production quality. Failures are counted separately from abstentions and cause a nonzero exit. Latency includes request failures. Memory is reported as unavailable because the protocol does not expose process memory. Models must implement the existing SystemOne `state`, `questions`, and `answers` protocol. No local models are installed or started by this command.

## Select a local classifier

Pass the path to an existing dynamic profile JSON file and the bare local model name (without the `strands_decider/` prefix):

```sh
python3 gateway/select_classifier.py path/to/profile.json --select strands-decider:2b-nvfp4
python3 gateway/select_classifier.py path/to/profile.json --rollback
```

Selection requires a regular profile file with one hard link (not a symlink) and an enabled `strands_decider/` classifier route on a connected, unpaid profile. The endpoint must be an HTTP loopback server root; the command appends `/v1/systemone` and runs the same comparison with an 18-second per-request timeout. Selection prints the candidate's results and writes the file only if there are no comparison errors and the candidate answers at least one case. There is no minimum accuracy threshold or comparison against the current model. The command changes only the classifier route's model value, though it reformats the JSON. It does not start a server, install a model, or reload a running gateway.

## Rollback and recovery

Before replacing the profile, selection creates `<profile>.classifier-rollback` beside it. The backup holds the entire previous profile and a digest of the selected file. Keep it private, especially if the profile contains credentials. There is one rollback slot; the command refuses another selection while the backup exists.

Rollback makes no inference requests. It requires a regular backup owned by the invoking user, with one hard link and no group or other write permissions. It also checks that the selected profile is byte-for-byte unchanged (even whitespace edits count) and that the saved profile differs only in the classifier model, apart from formatting. On success it restores the exact original bytes and removes the backup.

If rollback refuses, keep copies of both files before doing anything else. For a profile edited after selection, restore the exact selected bytes from a trusted copy and retry, or manually revert just the classifier model to preserve unrelated edits. If the backup is missing, malformed, untrusted, or left behind by an interrupted selection or rollback, recover the profile from a trusted copy or version history. Do not bypass the checks by changing permissions on an untrusted backup. Once you have verified the recovered profile and preserved any needed evidence, move a stale backup out of the way before selecting again. Use a directory you control and avoid concurrent profile edits; replacing the profile and updating the backup are separate operations.
