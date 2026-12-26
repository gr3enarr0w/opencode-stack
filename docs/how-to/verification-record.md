# Record a comprehensive verification run

Run this command manually from the repository root. It uses the existing
[verification suites](../reference/verification.md#comprehensive-verification-for-tooling-changes)
and does not change `test.sh` or the updater. Use a clean checkout for release
evidence and write the record outside the checkout so it does not make the
tested tree dirty.

```sh
python3 -B gateway/verification_record.py > /path/outside/repo/verification.json
```

The recorder runs `./test.sh` once, the CLI regression runner (including its
four TUI and two Mini sessions running concurrently), and the standalone live
Engram/Strands form check. It does not substitute fixtures or serial retries
for a failed live or concurrent check. Set up the pinned LiteLLM environment,
Node, OpenCode, Engram, and the local System One endpoint with
`strands-decider:2b-nvfp4` as described in the verification matrix. The existing
`OPENCODE_STACK_TEST_PYTHON`, `OPENCODE_TEST_BINARY`, and `ENGRAM_TEST_BINARY`
overrides apply; use absolute paths for explicit binaries.

The immediate-start TUI uses `--standalone --prompt <first prompt>`; the
interactive TUI uses `--standalone` and waits for the configured model to
appear before submitting the first prompt. Both use the configured profile
model rather than `--model`, which OpenCode 2.6.6 rejects in the TUI. Both
require two visible replies and retained conversation context.

## Record an overlap run for [issue #27](https://github.com/gr3enarr0w/opencode-stack/issues/27)

```sh
python3 -B gateway/verification_record.py --overlap-suites > /path/outside/repo/overlap.json
```

This local-only mode runs the existing `diagnose_mini.py --overlap-suites`
command once against the selected OpenCode binary. It starts two parallel CLI
suites together, with a separate temporary working directory, home, XDG state,
and loopback gateway for each suite. Each suite runs four interactive TUI
sessions and two Mini sessions. This is not a comprehensive verification run:
there is no offline or live Engram/Strands stage, and `--hosted` cannot be
combined with `--overlap-suites`. Use the pinned LiteLLM test Python and an
OpenCode binary that can run with the isolated environment.

The `cli_overlap` stage retains both suite outcomes, including the peer if one
suite fails, with elapsed time, exit codes, and per-session evidence. It requires
all six distinct session results from each suite, with zero exits and the
existing fixture's successful verification of both visible replies and retained
context. Missing, duplicate, skipped, or unverified results fail the stage even
if the diagnostic exits zero. Mini frame counts, bounded numeric read timing,
and missing-reply or missing-summary flags help distinguish terminal failures
without retaining any terminal text. `first_failed_suite` identifies the first failed suite in suite
number order, not completion order. There is no automatic retry or serial
fallback. The final Git check cannot replace a recorded overlap failure.

### Check a saved overlap record offline

```sh
python3 -B gateway/verification_record.py --check-overlap-record /path/outside/repo/overlap.json
```

The check reads the saved record without starting any suites, querying Git,
contacting services, or filling in missing metadata. Exit `0` means the record
contains matching clean Git snapshots, an OpenCode version, and both diagnostic
suite outcomes with all 12 session results verified. Exit `1` reports evidence
gaps as JSON; exit `2` means the input is unreadable or not a supported record.
This is a check of the supplied evidence, not authentication of its source.

Even without gaps, the record does not establish full CLI and live integration
suite overlap, hosted provider coverage, the cause of the intermittent Mini
failure, or release signoff. Keep those results separate. In particular,
`./test.sh --changed BASE_REF` can exit zero without selecting the CLI suite,
and one exact hosted Auto reply covers only that probe.

## Authorize the hosted stage separately

Only with spending approval, export `OPENCODE_TEST_GATEWAY` (base URL including
`/v1`), `OPENCODE_TEST_MODEL` (a single inexpensive hosted alias without local
fallback), and `OPENCODE_TEST_KEY` (a scoped key supplied privately). Use HTTPS
for a remote gateway. Then run:

```sh
python3 -B gateway/verification_record.py --hosted > /path/outside/repo/verification.json
```

Credentials alone do not authorize a probe. The recorder removes these three
settings from local child environments and passes the key only to the hosted
probe. The probe runs at most once, after the local stages pass. Do not also
run `./test.sh --comprehensive` to record the same check: it includes its own
hosted request. The existing probe guard permits at most one forwarded request;
gateway retries, route attribution, and billing are outside the recorder's scope.

## Read the record

- Standard output is one versioned JSON object. It contains the start and end
  Git commit and committed tree IDs, dirty flags, available local version
  strings, the required Strands model, and per-stage status, elapsed time,
  and child exit code where applicable. A missing version is `null`; the
  configured model name is not a Strands server version.
- `first_failure` names the first failing or blocked-by-dependency stage.
  An identifiable missing prerequisite is `missing_dependency` (exit `2`);
  a launched suite returning nonzero is `failed` and preserves its exit code
  (with signal deaths mapped to `128 + signal`). A service unavailable within
  a launched suite is reported as that suite's failure. Local failures block
  later checks. An unrequested hosted check is `skipped`, not a pass.
- The final Git check still runs after a stage fails, when a baseline exists.
  It cannot override the first failure. A dirty tree is not identified by its
  committed tree ID, and the snapshots do not detect in-run changes that are
  reverted or edits between two already-dirty snapshots.
- The report omits child output, paths, filenames, command lines, hosted
  endpoint/alias/key, and service responses. For details on a failed local
  stage, run its underlying command separately. Do not automatically rerun a
  hosted failure. A hosted pass applies only to the selected route and does
  not prove deployment attribution or hosted concurrency.

The recorder regression tests use disposable commands and a stand-in suite to
check the diagnostic's worker isolation and overlap. They do not run a native
OpenCode binary or contact hosted services:

```sh
python3 -B -m unittest discover -s gateway -p 'test_verification_record.py'
```
